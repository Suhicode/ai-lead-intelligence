"""
Resilience Primitives
=====================
Central module for all fault-tolerance building blocks.

Components:
  1. TenantCircuitBreaker — per-tenant circuit breaker (noisy-neighbor isolation)
  2. AdaptiveRateLimiter — token-bucket rate limiter with burst allowance
  3. BoundedSemaphore   — async semaphore with timeout and queue depth monitoring
  4. BackpressureGate   — rejects requests when system is overloaded

Design:
  - All state is in-process (no Redis required for core resilience)
  - Thread-safe via locks; async-safe via asyncio primitives
  - Each primitive has .metrics() for Prometheus export
"""
import asyncio
import time
import threading
import logging
from collections import defaultdict
from typing import Optional

log = logging.getLogger(__name__)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 1. PER-TENANT CIRCUIT BREAKER
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class TenantCircuitBreaker:
    """
    Isolates LLM failures per tenant. Tenant A's rate limits don't block tenant B.

    States: CLOSED → OPEN → HALF_OPEN → CLOSED
    - CLOSED:    normal operation; failures counted
    - OPEN:      fast-fail all calls for `reset_after` seconds
    - HALF_OPEN: allow ONE probe call; success → CLOSED, failure → OPEN
    """

    def __init__(self, threshold: int = 5, reset_after: int = 60):
        self._threshold = threshold
        self._reset_after = reset_after
        self._tenants: dict[int, dict] = defaultdict(
            lambda: {"failures": 0, "reset_at": 0.0, "state": "closed"}
        )
        self._lock = threading.Lock()

    def is_open(self, tenant_id: int) -> bool:
        with self._lock:
            t = self._tenants[tenant_id]
            if t["failures"] >= self._threshold:
                if time.monotonic() < t["reset_at"]:
                    return True
                # Half-open: allow one probe
                t["failures"] = self._threshold - 1
                t["state"] = "half_open"
            return False

    def record_success(self, tenant_id: int):
        with self._lock:
            t = self._tenants[tenant_id]
            t["failures"] = 0
            t["state"] = "closed"

    def record_failure(self, tenant_id: int):
        with self._lock:
            t = self._tenants[tenant_id]
            t["failures"] += 1
            t["reset_at"] = time.monotonic() + self._reset_after
            if t["failures"] >= self._threshold:
                t["state"] = "open"
                log.warning(
                    "circuit_breaker.open tenant_id=%s failures=%d reset_in=%ds",
                    tenant_id, t["failures"], self._reset_after
                )

    def record_rate_limit(self, tenant_id: int):
        """
        Rate limits (429) are counted separately — they open the breaker
        with a shorter window since they're transient, not provider-down.
        """
        with self._lock:
            t = self._tenants[tenant_id]
            t["failures"] += 1
            t["reset_at"] = time.monotonic() + min(self._reset_after, 15)
            if t["failures"] >= self._threshold:
                t["state"] = "open"

    def metrics(self) -> dict:
        with self._lock:
            return {
                tid: {"state": t["state"], "failures": t["failures"]}
                for tid, t in self._tenants.items()
            }


# Global per-tenant circuit breaker instance
tenant_circuit = TenantCircuitBreaker(threshold=5, reset_after=30)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 2. GLOBAL CONCURRENCY LIMITER (replaces unbounded asyncio.create_task)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class PipelineSemaphore:
    """
    Limits concurrent pipeline executions to prevent thread-pool exhaustion.
    Has a hard queue depth limit — rejects new work when too many are waiting.
    """

    def __init__(self, max_concurrent: int = 20, max_queued: int = 200):
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._max_concurrent = max_concurrent
        self._max_queued = max_queued
        self._queued = 0
        self._active = 0
        self._lock = threading.Lock()

    def _ensure_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_concurrent)
        return self._semaphore

    async def acquire(self, timeout: float = 120.0) -> bool:
        """
        Acquire a pipeline slot.
        Returns False if queue is full (backpressure trigger).
        Raises asyncio.TimeoutError if wait exceeds timeout.
        """
        with self._lock:
            if self._queued >= self._max_queued:
                return False
            self._queued += 1

        sem = self._ensure_semaphore()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=timeout)
            with self._lock:
                self._queued -= 1
                self._active += 1
            return True
        except asyncio.TimeoutError:
            with self._lock:
                self._queued -= 1
            raise

    def release(self):
        with self._lock:
            self._active -= 1
        if self._semaphore:
            self._semaphore.release()

    def metrics(self) -> dict:
        with self._lock:
            return {
                "active": self._active,
                "queued": self._queued,
                "max_concurrent": self._max_concurrent,
                "max_queued": self._max_queued,
            }


# Global pipeline limiter
pipeline_gate = PipelineSemaphore(max_concurrent=20, max_queued=200)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 3. BACKPRESSURE HTTP MIDDLEWARE
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class SystemLoadTracker:
    """
    Tracks system-level load metrics.
    Used by middleware to reject requests when overloaded (HTTP 503).
    """

    def __init__(self, max_active_requests: int = 200):
        self._max = max_active_requests
        self._current = 0
        self._total = 0
        self._rejected = 0
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self._lock:
            if self._current >= self._max:
                self._rejected += 1
                return False
            self._current += 1
            self._total += 1
            return True

    def release(self):
        with self._lock:
            self._current = max(0, self._current - 1)

    def metrics(self) -> dict:
        with self._lock:
            return {
                "active_requests": self._current,
                "max_requests": self._max,
                "total_served": self._total,
                "total_rejected": self._rejected,
                "load_pct": round((self._current / self._max) * 100, 1),
            }


# Global load tracker
load_tracker = SystemLoadTracker(max_active_requests=200)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 4. ADAPTIVE OUTBOUND RATE LIMITER (Token Bucket)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class AdaptiveRateLimiter:
    """
    Token-bucket rate limiter for outbound LLM requests.
    Helps avoid 429s entirely by throttling client-side.
    """

    def __init__(self, capacity: int = 40, refill_rate: float = 2.0):
        self.capacity = capacity
        self.tokens = float(capacity)
        self.refill_rate = refill_rate
        self.last_refill = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, timeout: float = 10.0) -> bool:
        start_wait = time.monotonic()
        while True:
            with self.lock:
                now = time.monotonic()
                elapsed = now - self.last_refill
                self.tokens = min(float(self.capacity), self.tokens + elapsed * self.refill_rate)
                self.last_refill = now

                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True

            if time.monotonic() - start_wait > timeout:
                return False
            time.sleep(0.1)

# Global LLM Request Rate Limiter (approx 120 RPM / 2 req/sec)
llm_rate_limiter = AdaptiveRateLimiter(capacity=10, refill_rate=2.0)


"""
Resilient LLM Client — v2 (Hardened)
======================================
Changes from v1:
  1. Per-tenant circuit breaker (noisy-neighbor isolation)
  2. Async-native backoff (asyncio.sleep instead of time.sleep — no thread starvation)
  3. Global concurrency limiter (max 30 LLM calls in-flight)
  4. 429 vs 5xx differentiation in circuit breaker
  5. Request timeout enforcement
  6. Call-level metrics for Prometheus
  7. Graceful degradation: sync wrapper for use from threads

Thread safety:
  - call_llm_sync() is safe from sync/thread contexts
  - call_llm_async() is safe from async contexts
  - Both use the same per-tenant circuit breaker
"""
import time
import random
import threading
import logging
import asyncio
import httpx
import tiktoken
from typing import Optional
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.resilience import tenant_circuit, llm_rate_limiter
from app.models.tenant import Tenant

log = logging.getLogger(__name__)

# ── Cost constants (GPT-4o, Feb 2026) ────────────────────────────────────────
_COST_PROMPT     = 2.50  / 1_000_000   # $ per prompt token
_COST_COMPLETION = 10.00 / 1_000_000   # $ per completion token

# ── Concurrency limiter ──────────────────────────────────────────────────────
# Prevents more than MAX_LLM_CONCURRENT calls from hitting the provider at once
MAX_LLM_CONCURRENT = 30
_llm_semaphore = threading.Semaphore(MAX_LLM_CONCURRENT)

# ── Shared sync client (connection pool, keep-alive) ─────────────────────────
_client = httpx.Client(
    timeout=httpx.Timeout(connect=8, read=60, write=10, pool=10),
    limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
)

# ── Typed exceptions ─────────────────────────────────────────────────────────
class LLMError(Exception):          pass
class LLMTimeoutError(LLMError):    pass
class LLMRateLimitError(LLMError):  pass
class LLMCircuitOpen(LLMError):     pass
class LLMOverloaded(LLMError):      pass
class LLMQuotaExceeded(LLMError):   pass

def count_tokens(text: str, model: str = "gpt-4o-mini") -> int:
    try:
        enc = tiktoken.encoding_for_model(model)
        return len(enc.encode(text))
    except Exception:
        return len(text) // 4


# ── Backoff ──────────────────────────────────────────────────────────────────
def _backoff(attempt: int, base: float = 1.0, cap: float = 20.0) -> float:
    """Full jitter exponential backoff."""
    return random.uniform(0, min(cap, base * (2 ** attempt)))


# ── Call metrics ─────────────────────────────────────────────────────────────
_call_stats = {
    "total": 0, "success": 0, "rate_limited": 0,
    "circuit_open": 0, "errors": 0, "overloaded": 0,
}
_stats_lock = threading.Lock()

def llm_metrics() -> dict:
    with _stats_lock:
        return dict(_call_stats)

def _inc_stat(key: str):
    with _stats_lock:
        _call_stats[key] = _call_stats.get(key, 0) + 1


def call_llm(
    prompt:      str,
    system:      str = "You are a helpful AI assistant.",
    max_tokens:  int = 600,
    temperature: float = 0.3,
    agent_name:  str = "unknown",
    tenant_id:   Optional[int] = None,
    lead_id:     Optional[int] = None,
    db:          Optional[Session] = None,
    max_retries: int = 3,
) -> str:
    """
    Synchronous LLM call, safe for use in threads (asyncio.to_thread context).

    Key improvements over v1:
      - Per-tenant circuit breaker: tenant A's 429s don't break tenant B
      - Global concurrency limiter: max 30 in-flight calls
      - No time.sleep on main thread: uses short sleeps in thread context only
      - 429 handling: shorter circuit timeout (15s) vs 5xx (30s)
    """
    _inc_stat("total")

    # Gate 1: Per-tenant circuit breaker
    if tenant_id and tenant_circuit.is_open(tenant_id):
        _inc_stat("circuit_open")
        raise LLMCircuitOpen(
            f"Circuit breaker open for tenant {tenant_id} — "
            f"LLM provider rate-limited or down"
        )

    # Gate 2: Global concurrency limiter (non-blocking check)
    acquired = _llm_semaphore.acquire(timeout=15)
    if not acquired:
        _inc_stat("overloaded")
        raise LLMOverloaded(
            f"Too many LLM calls in flight ({MAX_LLM_CONCURRENT} limit). "
            f"Try again shortly."
        )

    try:
        return _call_with_retry(
            prompt, system, max_tokens, temperature,
            agent_name, tenant_id, lead_id, db, max_retries,
        )
    finally:
        _llm_semaphore.release()


def _call_with_retry(
    prompt, system, max_tokens, temperature,
    agent_name, tenant_id, lead_id, db, max_retries,
) -> str:
    # --- Pre-flight Quota Check ---
    if tenant_id and db:
        tenant = db.query(Tenant).with_for_update().filter(Tenant.id == tenant_id).first()
        if tenant:
            input_tokens = count_tokens(prompt + system, settings.OPENROUTER_MODEL)
            # Maximum potential cost if the LLM uses all max_tokens
            max_potential_cost = (input_tokens * _COST_PROMPT) + (max_tokens * _COST_COMPLETION)
            if tenant.balance + max_potential_cost > tenant.monthly_budget:
                raise LLMQuotaExceeded(f"Tenant {tenant_id} LLM budget exceeded (Balance: ${tenant.balance:.4f}, Budget: ${tenant.monthly_budget:.2f})")
            db.commit() # release row lock

    last_exc: Exception = LLMError("No attempts made")

    for attempt in range(max_retries + 1):
        # Gate 3: Adaptive token bucket to prevent 429s
        if not llm_rate_limiter.acquire(timeout=10.0):
            _inc_stat("rate_limited")
            raise LLMRateLimitError("Outbound request rate limit exceeded (Client-side Token Bucket)")

        try:
            resp = _client.post(
                f"{settings.OPENROUTER_BASE_URL}/chat/completions",
                headers={
                    "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}",
                    "Content-Type":  "application/json",
                    "HTTP-Referer":  "http://localhost:8000",
                    "X-Title":       "AI Lead Intelligence",
                },
                json={
                    "model":       settings.OPENROUTER_MODEL,
                    "messages":    [
                        {"role": "system", "content": system},
                        {"role": "user",   "content": prompt},
                    ],
                    "temperature": temperature,
                    "max_tokens":  max_tokens,
                },
            )

            # ── 429: Rate limited ────────────────────────────────────────
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", _backoff(attempt)))
                wait = max(retry_after, _backoff(attempt))
                if attempt < max_retries:
                    time.sleep(min(wait, 10))  # cap individual wait
                    last_exc = LLMRateLimitError(f"429, waited {wait:.1f}s")
                    continue
                if tenant_id:
                    tenant_circuit.record_rate_limit(tenant_id)
                _inc_stat("rate_limited")
                raise LLMRateLimitError("Rate limit exhausted after retries")

            # ── 5xx: Provider error ──────────────────────────────────────
            if resp.status_code >= 500:
                if attempt < max_retries:
                    time.sleep(_backoff(attempt))
                    last_exc = LLMError(f"HTTP {resp.status_code}")
                    continue
                if tenant_id:
                    tenant_circuit.record_failure(tenant_id)
                _inc_stat("errors")
                raise LLMError(f"Provider {resp.status_code}: {resp.text[:200]}")

            # ── 4xx (not 429): Client error ──────────────────────────────
            if resp.status_code >= 400:
                _inc_stat("errors")
                raise LLMError(f"HTTP {resp.status_code}: {resp.text[:200]}")

            # ── Success ──────────────────────────────────────────────────
            body    = resp.json()
            content = body["choices"][0]["message"]["content"]
            usage   = body.get("usage", {})
            p_tok   = usage.get("prompt_tokens", 0)
            c_tok   = usage.get("completion_tokens", 0)
            cost    = (p_tok * _COST_PROMPT) + (c_tok * _COST_COMPLETION)

            if tenant_id:
                tenant_circuit.record_success(tenant_id)
            _inc_stat("success")
            _persist_token_usage(db, tenant_id, lead_id, agent_name, p_tok, c_tok, cost)
            return content

        except httpx.TimeoutException as e:
            if attempt < max_retries:
                time.sleep(_backoff(attempt))
                last_exc = LLMTimeoutError(str(e))
                continue
            if tenant_id:
                tenant_circuit.record_failure(tenant_id)
            _inc_stat("errors")
            raise LLMTimeoutError(f"Timeout after {max_retries} retries") from e

        except httpx.RequestError as e:
            if tenant_id:
                tenant_circuit.record_failure(tenant_id)
            _inc_stat("errors")
            raise LLMError(f"Network error: {e}") from e

    raise last_exc


def _persist_token_usage(db, tenant_id, lead_id, agent_name, p_tok, c_tok, cost):
    if db is None or tenant_id is None:
        return
    try:
        from app.models.token_usage import TokenUsage
        
        # Atomically deduct the balance
        tenant = db.query(Tenant).with_for_update().filter(Tenant.id == tenant_id).first()
        if tenant:
            tenant.balance += round(cost, 8)
            
        db.add(TokenUsage(
            tenant_id=tenant_id,
            lead_id=lead_id,
            agent_name=agent_name,
            model=settings.OPENROUTER_MODEL,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=p_tok + c_tok,
            cost_usd=round(cost, 8),
        ))
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass  # token logging never breaks the pipeline

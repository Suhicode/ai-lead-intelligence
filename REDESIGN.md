# System Redesign — Surviving Catastrophic Load

## What Changed and Why

This document maps each of the 6 failure scenarios to the exact code changes that fix them.

---

## Architecture Before vs After

```
BEFORE (collapses in ~90 seconds):
┌─────────────┐    ┌──────────┐    ┌──────────────┐
│  FastAPI     │───→│  SQLite   │    │  In-Process   │
│  (no limits) │    │  (1 write)│    │  Dict Cache   │
│              │    └──────────┘    └──────────────┘
│  asyncio.    │
│  create_task │─→ LLM (no limit) ──→ Global Circuit Breaker
│  (fire+forget│
│   no error   │
│   handling)  │
└─────────────┘

AFTER (survives all 6 scenarios):
┌─────────────────────────────────────────────────────────────────────┐
│                     BACKPRESSURE LAYER                              │
│  SystemLoadTracker: max 200 active requests → 503 if exceeded      │
├─────────────────────────────────────────────────────────────────────┤
│                     API LAYER (FastAPI)                              │
│  • Idempotency keys on /leads                                       │
│  • 30s timeout on /scrape                                           │
│  • 120s timeout on /process                                         │
├──────────┬───────────────────────┬──────────────────────────────────┤
│          │                       │                                  │
│  ┌───────▼──────────┐  ┌────────▼──────────┐  ┌────────────────┐  │
│  │ PipelineSemaphore│  │  PlaywrightScraper│  │  Health Check  │  │
│  │ max_concurrent=20│  │  global_sem=8     │  │  DB: SELECT 1  │  │
│  │ max_queued=200   │  │  domain_sem=2     │  │  → 503 if dead │  │
│  │ → reject if full │  │  LRU domain map   │  └────────────────┘  │
│  └───────┬──────────┘  │  double-check lock│                       │
│          │             └───────────────────┘                       │
│  ┌───────▼──────────────────────────────────────────────────────┐  │
│  │                    LLM CLIENT                                │  │
│  │  Per-Tenant Circuit Breaker (tenant A ≠ tenant B)            │  │
│  │  Global Concurrency Limiter: max 30 in-flight                │  │
│  │  429 → shorter circuit (15s) vs 5xx → longer (30s)           │  │
│  │  Backoff caps: max 10s per wait (prevents thread starvation) │  │
│  └──────────────────────────────────────────────────────────────┘  │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │                    ICP AGENT                                 │  │
│  │  LRU-bounded cache: max 5000 entries                         │  │
│  │  Per-tenant lock: 10 requests → 1 LLM call, 9 wait          │  │
│  │  Double-check after lock acquisition                         │  │
│  └──────────────────────────────────────────────────────────────┘  │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │                    ORCHESTRATOR                              │  │
│  │  Outreach fingerprinting: skip duplicate LLM calls           │  │
│  │  Single atomic commit (was 2 separate commits)               │  │
│  │  Failed lead recovery with max retry count                   │  │
│  └──────────────────────────────────────────────────────────────┘  │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │                    RECOVERY LOOP                             │  │
│  │  Runs every 5 minutes (actually wired up, not dead code)     │  │
│  │  Resets stuck 'processing' leads → 'new'                     │  │
│  │  Retries 'failed' leads up to 3 times                        │  │
│  └──────────────────────────────────────────────────────────────┘  │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │                    DATABASE                                  │  │
│  │  SQLite: WAL mode + busy_timeout=5000ms + pool_pre_ping      │  │
│  │  Postgres: pool_size=20, max_overflow=40, pool_recycle=1800  │  │
│  │  Health: check_db_health() → SELECT 1                        │  │
│  └──────────────────────────────────────────────────────────────┘  │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │                    OBSERVABILITY                             │  │
│  │  GET /metrics → pipeline + load + llm + scraper + cache      │  │
│  │  GET /health  → DB connectivity + system state               │  │
│  │  Structured logging: severity + context in every log line    │  │
│  └──────────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────────┘
```

---

## File-by-File Change Map

### New Files

| File | Purpose |
|------|---------|
| `app/core/resilience.py` | Central resilience primitives: TenantCircuitBreaker, PipelineSemaphore, SystemLoadTracker, BackpressureMiddleware |
| `CHAOS_AUDIT.md` | Detailed failure analysis for all 6 scenarios |
| `chaos_test.py` | Full-scale chaos test suite (replaces stress_test.py) |

### Modified Files

| File | Key Changes |
|------|-------------|
| `app/core/database.py` | WAL mode, busy_timeout, Postgres pool config, check_db_health() |
| `app/main.py` | BackpressureMiddleware, recovery loop, /metrics, real /health |
| `app/api/lead.py` | PipelineSemaphore, idempotency check, request timeouts, error logging |
| `app/services/llm_client.py` | Per-tenant circuit breaker, concurrency limiter, call metrics |
| `app/agents/icp_agent.py` | LRU cache, per-tenant lock, thundering herd prevention |
| `app/agents/orchestrator.py` | Outreach fingerprinting, atomic commit, failed lead recovery |
| `app/services/scraper/playwright_scraper.py` | Thread-safe init, LRU domain map, scrape metrics |

---

## How Each Scenario is Survived

### Scenario 1: 500 Concurrent Scraping Jobs

| Layer | Protection | Mechanism |
|-------|-----------|-----------|
| HTTP | BackpressureMiddleware | Rejects at 200 active requests → 503 |
| API | asyncio.wait_for(30s) | 504 instead of hanging forever |
| Scraper | Semaphore(8) | Max 8 Chromium instances |
| Scraper | domain_sem(2) | Max 2 per domain (anti-ban) |
| DB | WAL mode + busy_timeout | Concurrent reads during write, 5s wait on lock |

**Result**: 8 scrapes run, ~192 queue behind semaphore, ~300 get 503 backpressure. Zero OOM. Zero crashes.

### Scenario 2: 1000 LLM Calls Per Minute

| Layer | Protection | Mechanism |
|-------|-----------|-----------|
| LLM | Concurrency limiter | Max 30 in-flight LLM calls |
| LLM | Per-tenant circuit breaker | Tenant A's 429s don't block tenant B |
| LLM | Backoff cap: 10s | time.sleep(min(wait, 10)) prevents thread starvation |
| Pipeline | PipelineSemaphore | Max 20 concurrent pipelines |
| Pipeline | Queue depth limit: 200 | Rejects new work when queue is full |

**Result**: 20 pipelines run concurrently, 30 LLM calls max in-flight. Excess requests queue or get 503. Thread pool never exhausted.

### Scenario 3: Database Failover

| Layer | Protection | Mechanism |
|-------|-----------|-----------|
| Health | check_db_health() | SELECT 1 against DB → 503 if unreachable |
| Engine | pool_pre_ping | Validates connections before use |
| Engine | pool_recycle=1800 | Refreshes connections every 30 min |
| SQLite | busy_timeout=5000 | 5-second wait before "database is locked" |
| Recovery | recover_stuck_leads() | Resets leads stuck in 'processing' |

**Result**: /health returns 503, load balancer drains traffic. Stuck leads auto-recovered after DB comes back.

### Scenario 4: Worker Restart Mid-Pipeline

| Layer | Protection | Mechanism |
|-------|-----------|-----------|
| Pipeline | _run_pipeline_bounded() | Catches all exceptions, marks lead 'failed' |
| Recovery | _recovery_loop() | Every 5 min: stuck 'processing' → 'new' |
| Recovery | recover_failed_leads() | Every 5 min: 'failed' → 'new' (up to 3 retries) |
| API | Idempotency check | Duplicate lead create returns existing |

**Result**: Lead stays 'processing' for max 10 minutes, then auto-recovered. Max 3 retry attempts.

### Scenario 5: Redis Eviction (In-Process Cache)

| Layer | Protection | Mechanism |
|-------|-----------|-----------|
| ICP | LRU cache, max 5000 | Evicts oldest entries when full |
| ICP | Per-tenant lock | 10 cold-start requests → 1 LLM call |
| ICP | Double-check after lock | No duplicate calls even under contention |
| ICP | TTL=3600, checked proactively | Expired entries cleaned on access |

**Result**: Cold restart → 50 tenants hit ICP → 50 LLM calls (not 200), no thundering herd.

### Scenario 6: LLM Rate Limit Spike

| Layer | Protection | Mechanism |
|-------|-----------|-----------|
| Circuit | Per-tenant isolation | Tenant A's rate limits don't affect tenant B |
| Circuit | 429 → 15s timeout | Shorter than 5xx (30s) since 429 is transient |
| Fallback | ICP fallback quality | Generic but functional ICP when LLM unavailable |
| Fallback | Qualifier math formula | Deterministic scoring without LLM |
| Outreach | Skip on LLM error | Template email only for qualified leads |

**Result**: One tenant's spike opens their circuit breaker only. Other tenants unaffected. Fallback scoring produces reasonable (not perfect) results.

---

## Running the Chaos Test

```bash
# Start the server
uvicorn app.main:app --port 8000

# In another terminal — run full chaos suite
.venv\Scripts\python chaos_test.py
```

### Expected Output

```
✅  Backpressure & Metrics
✅  DB Health Check
✅  LLM Rate Spike (200)
✅  Cache Thundering Herd (50)
✅  Worker Restart Recovery
✅  Scraper Flood (500)

Score: 6/6 scenarios passed
🏆  ALL SCENARIOS PASSED — System is resilient under chaos
```

---

## Remaining Work (Not in This PR)

| Item | Why Not Now | Effort |
|------|-----------|--------|
| Redis cache (replace in-process dict) | Requires Redis deployment | 2h |
| Celery task queue (replace asyncio.create_task) | Requires Redis + worker process | 4h |
| Postgres migration | Requires infra change | 2h |
| Prometheus metrics exporter | Current /metrics is JSON, needs prometheus_client | 1h |
| OpenTelemetry tracing | Requires collector setup | 2h |
| JWT auth + tenant isolation | Requires auth service | 4h |
| Per-tenant rate limiting (slowapi) | Requires Redis for shared state | 1h |
| Alembic migrations | Should be done with Postgres migration | 1h |

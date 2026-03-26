# Chaos Engineering Audit — AI Lead Intelligence Platform
## What Fails First, Why, and the Cascade

**Auditor**: Cloud Security & Distributed Systems Performance Engineer
**Date**: 2026-02-22
**Scope**: Full system under 6 catastrophic load scenarios

---

## Executive Summary

Under the specified load (500 concurrent scrape jobs, 1000 LLM calls/min, DB failover, worker restart, Redis eviction, LLM rate spike), **this system collapses in under 90 seconds**. The first domino is SQLite — a single-writer database cannot handle 500 concurrent pipeline writes. Every other failure cascades from there.

**Kill order** (what fails first → last):

| # | Component | Time to Failure | Severity |
|---|-----------|----------------|----------|
| 1 | SQLite write lock | ~2 seconds | ☠️ FATAL |
| 2 | Process memory (Playwright OOM) | ~8 seconds | ☠️ FATAL |
| 3 | asyncio event loop starvation | ~15 seconds | ☠️ FATAL |
| 4 | LLM rate limit cascade | ~30 seconds | 🔴 CRITICAL |
| 5 | In-process ICP cache uselessness | Immediate | 🔴 CRITICAL |
| 6 | Thread pool exhaustion | ~45 seconds | 🔴 CRITICAL |
| 7 | Orphaned leads (worker restart) | Permanent | 🟠 HIGH |
| 8 | Token usage data loss | Continuous | 🟠 HIGH |
| 9 | Zero backpressure on API | Immediate | 🟠 HIGH |
| 10 | No tenant isolation enforcement | Immediate | 🔴 SECURITY |

---

## SCENARIO 1: 500 Concurrent Scraping Jobs

### What happens

```
Request flow:
  POST /leads/{id}/scrape ×500
    → LeadScraperService(db).scrape_lead_website(lead)
      → playwright_scraper.scrape(url)
        → global_sem (8) + domain_sem (2)
          → _scrape_one() → Playwright chromium.launch()
```

### Failure Chain

**Step 1: Semaphore queuing works — BUT the caller doesn't**

The `PlaywrightScraper` correctly limits to 8 concurrent browsers via `asyncio.Semaphore(MAX_CONCURRENT_BROWSERS)`. This prevents OOM. However:

**Problem 1 — 492 requests block the event loop** (`app/api/lead.py:104-125`)

```python
# lead.py line 104 — this is an async endpoint
async def scrape_lead_website(lead_id: int, db: Session = Depends(get_db)):
    result = await LeadScraperService(db).scrape_lead_website(lead)
    # ↑ Each request holds a DB session open for 25+ seconds waiting for semaphore
```

With 500 concurrent requests, 492 are waiting behind the semaphore. Each holds:
- 1 SQLAlchemy Session (from `get_db`)
- 1 asyncio Task slot
- Memory for the FastAPI request context (~2-5KB each)

The sessions are held for **up to `(500/8) × 25s = ~26 minutes**. SQLite will timeout and lock-error most of these.

**Problem 2 — SQLite write contention** (`app/services/scraper/lead_scraper.py:42`)

```python
# lead_scraper.py line 42
self.db.commit()  # 492 threads all trying to write scrape results
```

SQLite allows ONE writer at a time. With `check_same_thread=False` and no `busy_timeout`, the 2nd through 500th `commit()` calls will throw:
```
sqlalchemy.exc.OperationalError: database is locked
```

**Problem 3 — Per-domain semaphore dict leaks** (`playwright_scraper.py:28-42`)

```python
_domain_semaphores: dict = defaultdict(lambda: None)  # grows forever
```

If 500 requests target 500 unique domains, this dict grows unbounded. After months of operation: memory leak.

**Problem 4 — Lazy semaphore init is not thread-safe** (`playwright_scraper.py:31-35`)

```python
def _get_global_sem() -> asyncio.Semaphore:
    global _global_semaphore
    if _global_semaphore is None:             # TOCTOU race
        _global_semaphore = asyncio.Semaphore(MAX_CONCURRENT_BROWSERS)
    return _global_semaphore
```

With multiple Uvicorn workers (gunicorn -w 4), each worker creates its own semaphore. 4 workers × 8 browsers = 32 Chromium processes, not 8.

### What fails first

**SQLite `database is locked` on the 2nd concurrent `commit()` — within 2 seconds.**

---

## SCENARIO 2: 1000 LLM Calls Per Minute

### What happens

Each lead pipeline fires 2-3 LLM calls:
1. ICP extraction (unless cached)
2. Lead qualification
3. Outreach generation (if score ≥ 0.35)

1000 calls/minute = ~334 leads/minute = ~5.6 leads/second.

### Failure Chain

**Step 1: Circuit breaker is too aggressive** (`llm_client.py:76`)

```python
_circuit = _CircuitBreaker(threshold=5, reset_after=60)
```

5 consecutive failures → circuit opens for 60 seconds. At 1000 calls/min, 5 429s happen in the first ~3 seconds. Then all remaining 997 calls get:
```
LLMCircuitOpen: LLM circuit breaker open — provider may be down
```

This is a **false positive circuit break**. The LLM provider is fine — we're just hitting rate limits. The circuit breaker doesn't distinguish between "provider is down" and "we're sending too fast."

**Step 2: `time.sleep()` inside `call_llm` blocks the thread pool** (`llm_client.py:134`)

```python
time.sleep(wait)  # blocks the thread for up to 30 seconds
```

The default `asyncio.to_thread` uses Python's `ThreadPoolExecutor` with a default pool size of `min(32, os.cpu_count() + 4)` = ~12 threads on a 8-core machine. If 12 LLM calls are all sleeping on backoff, **the entire thread pool is exhausted**. No new pipeline tasks can start.

**Step 3: ICP cache miss thundering herd** (`icp_agent.py:16`)

```python
_ICP_CACHE: Dict[int, Tuple[dict, float]] = {}  # in-process only
```

With 4 Uvicorn workers, each worker has its own cache. For 100 tenants, worst case: 4 × 100 = 400 ICP LLM calls instead of 100.

**Step 4: No request-level rate limiting**

No `slowapi` or equivalent is installed. The API happily accepts 1000 requests/second. There's zero backpressure — the system just queues infinitely and dies.

**Step 5: Token usage writes fail silently** (`llm_client.py:197-198`)

```python
except Exception:
    db.rollback()  # token logging never breaks the pipeline
```

Under SQLite write lock contention, `_persist_token_usage` will fail on nearly every call. You lose billing data, silently.

### What fails first

**Thread pool exhaustion from `time.sleep()` in backoff — within 30 seconds. All pipelines freeze.**

---

## SCENARIO 3: Database Failover

### What happens

Simulate: DB goes down (e.g., file locked, Postgres restarted, connection pool drained).

### Failure Chain

**Step 1: No connection pool resilience** (`database.py:12`)

```python
engine = create_engine(url, connect_args=connect_args)
# No pool_pre_ping, no pool_recycle, no pool_size
```

SQLAlchemy defaults for SQLite: `StaticPool` (single connection, shared across all requests). For Postgres: `QueuePool` with `pool_size=5, max_overflow=10`. Under 500 concurrent requests, max 15 connections → 485 requests get `TimeoutError` waiting for a pool slot.

**Step 2: No health-check endpoint that verifies DB** (`main.py:87-88`)

```python
@app.get("/health")
def health():
    return {"status": "ok", "embedding_provider": settings.EMBEDDING_PROVIDER}
    # ↑ Always returns OK even if DB is completely dead
```

Load balancers continue routing traffic to a server with a dead database connection.

**Step 3: `_run_pipeline_in_own_session` doesn't handle connection failure** (`lead.py:24`)

```python
with SessionLocal() as db:
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    # ↑ If DB is down, throws unhandled exception
    # asyncio.create_task swallows it — lead stays 'processing' forever
```

**Step 4: Recovery job can't run either** (`orchestrator.py:226-240`)

If the DB is down, `recover_stuck_leads()` itself fails. No external monitoring knows about stuck leads.

### What fails first

**`SessionLocal()` throws on every connection attempt. Every create_lead returns 500. Health check still says "ok" — load balancer keeps sending traffic.**

---

## SCENARIO 4: Worker Restart Mid-Pipeline

### What happens

A lead is in `status='processing'`. Server process killed (SIGKILL, OOM, deploy).

### Failure Chain

**Step 1: `asyncio.create_task` is fire-and-forget** (`lead.py:62-64`)

```python
asyncio.create_task(
    asyncio.to_thread(_run_pipeline_in_own_session, lead_id, tenant_id, "professional")
)
```

If the process dies, this task is gone. No message queue. No persistence. The lead stays `status='processing'` forever.

**Step 2: No `pipeline_started_at` timestamp** (`models/lead.py`)

The Lead model has `created_at` but no `pipeline_started_at`. The recovery job uses `created_at` as a proxy:

```python
Lead.created_at < cutoff  # orchestrator.py:229
```

This is wrong. A lead created 11 minutes ago that started processing 2 minutes ago will be incorrectly recovered (reset to 'new'), causing a duplicate pipeline run. A lead created 1 minute ago that's been stuck for 1 minute won't be recovered for another 9 minutes.

**Step 3: Recovery job is never scheduled**

`recover_stuck_leads()` exists but is never called. There's no APScheduler, no cron, no background loop. It's dead code.

```python
# orchestrator.py:218 - docstring says "Call this from a cron / APScheduler job"
# But neither exists anywhere in the codebase
```

**Step 4: No idempotency key — recovery causes duplicates**

If a lead is reset to 'new' and reprocessed, a second `OutreachMessage` is created with identical content. No fingerprint check exists on outreach generation.

### What fails first

**Leads stuck in 'processing' state forever. No recovery mechanism is actually wired up. Manual database intervention required.**

---

## SCENARIO 5: Redis Eviction

### What happens

This system **doesn't use Redis at all**. The ARCHITECTURE.md recommends it, but zero Redis code is implemented. So the "Redis eviction" scenario maps to: **in-process ICP cache eviction**.

### Failure Chain

**Step 1: LRU eviction doesn't exist** (`icp_agent.py:16`)

```python
_ICP_CACHE: Dict[int, Tuple[dict, float]] = {}
```

This is a plain dict. It grows forever. No size limit. No LRU. With 10,000 tenants, each caching a ~2KB ICP dict: 20MB permanently in process memory. Not catastrophic, but:

**Step 2: TTL-based eviction is lazy** (`icp_agent.py:28-30`)

```python
if time.time() - ts < _ICP_TTL:
    return icp
_ICP_CACHE.pop(tenant_id, None)  # only evicts on next access
```

Expired entries are only removed when someone reads them. If a tenant stops using the platform, their cache entry stays forever.

**Step 3: Cache invalidation only works for the calling process** (`knowledge.py:66`)

```python
invalidate_icp_cache(payload.tenant_id)  # only clears THIS process's cache
```

With `gunicorn -w 4`, adding knowledge on worker 1 busts cache on worker 1. Workers 2-4 still serve stale ICP profiles for up to 1 hour.

**Step 4: Thundering herd on cold start**

If the process restarts (deploy, crash), ALL tenants' ICP caches are wiped. The first request for each tenant fires an LLM call. With 100 tenants hitting the system simultaneously after a restart: 100 concurrent LLM calls → 429 rate limits → circuit breaker opens → all ICP calls fail → all leads get fallback ICP.

### What fails first

**Process restart → 100 simultaneous LLM calls → circuit breaker false positive → all tenants get garbage fallback ICP for 60 seconds.**

---

## SCENARIO 6: LLM Rate Limit Spike

### What happens

OpenRouter returns 429 for a sustained period.

### Failure Chain

**Step 1: 5 failures → 60-second blackout** (`llm_client.py:76`)

Circuit breaker opens after 5 consecutive 429s. For the next 60 seconds, every LLM call instantly throws `LLMCircuitOpen`. This affects ALL tenants, not just the one causing the spike.

**Step 2: Fallback quality is terrible** (`icp_agent.py:38-46`)

```python
def _fallback_icp(state):
    return {
        "target_industry": state.get("industry", "Technology"),
        "pain_points": ["manual processes", "lack of automation"],
        # ↑ Generic garbage — useless for qualification + outreach
    }
```

**Step 3: Qualification cascades incorrectly** (`lead_qualifier_agent.py:72-79`)

```python
# Fallback: similarity * 0.6 + industry_bonus + 0.2
state["qualification_score"] = round(
    min((similarity * 0.6) + industry_bonus + 0.2, 1.0), 4
)
```

With a garbage ICP and fallback qualifier, most leads score ~0.40 (barely above the 0.35 outreach threshold). The system generates outreach for leads that should be disqualified.

**Step 4: Outreach itself hits the circuit breaker too**

If the qualifier uses fallback, the outreach agent still tries an LLM call. It gets `LLMCircuitOpen` and falls back to a template email:

```python
state["outreach_body"] = _fallback_body(state, icp)
# ↑ "I noticed {company} is active in the {industry} space..."
# Sent to ALL leads — including ones that shouldn't receive outreach
```

**Step 5: No per-tenant circuit breaker**

One tenant's spam triggers the circuit breaker for ALL tenants. This is a classic noisy-neighbor problem.

### What fails first

**Circuit breaker opens in 3 seconds → 60-second total LLM blackout → mass incorrect qualification → spam outreach sent to bad leads → reputation damage.**

---

## CROSS-CUTTING SYSTEMIC FAILURES

### F1: SQLite is a Single Point of Failure for Everything

Every operation (create, read, pipeline write, token tracking, scrape result, agent run, outreach) goes through a single SQLite file. Under concurrent load:

```
Writer 1: BEGIN → Lock file → COMMIT → UNLOCK
Writer 2: BEGIN → WAIT → "database is locked" after 5s → EXCEPTION
```

SQLite default `busy_timeout` is 0. The second writer fails instantly.

### F2: No Backpressure Anywhere

```
User → FastAPI → (no rate limit) → DB write → (no queue) → LLM call → (no semaphore)
```

The system accepts infinite requests and crashes trying to service them all.

### F3: asyncio.create_task Swallows All Pipeline Errors

```python
asyncio.create_task(
    asyncio.to_thread(_run_pipeline_in_own_session, ...)
)
# Return value: None. Exception handling: None. Monitoring: None.
```

If the pipeline crashes, the only evidence is a log message (if logging is configured). No alerting, no retry, no status update.

### F4: Embedding Provider Under Load

```python
_model_instance = None  # module-level singleton

class LocalEmbeddingProvider(BaseEmbeddingProvider):
    def generate_embedding(self, text: str) -> List[float]:
        model = _get_model()
        embedding = model.encode(text, convert_to_numpy=True)
        return embedding.tolist()
```

`SentenceTransformer.encode()` is CPU-bound. At 500 concurrent requests, each embedding takes ~50ms. With 12 threads, throughput is ~240 embeddings/second. At 500 requests/second, the embedding queue grows by 260/second. Memory grows until OOM.

### F5: No Request Timeout on API Endpoints

```python
@router.post("/{lead_id}/process")
async def reprocess_lead(lead_id, tone, db):
    state = await asyncio.to_thread(
        _run_pipeline_in_own_session, lead.id, lead.tenant_id, tone
    )
    # ↑ No timeout. Pipeline has 3 LLM calls × 60s timeout each = 3+ minutes
```

A single `/process` request can take 3+ minutes. With no client timeout and no server timeout, connections are held indefinitely.

---

## FAILURE CASCADE DIAGRAM

```
500 concurrent requests hit the API
          │
          ├─→ SQLite locks after 1st write (2s)
          │     └─→ All DB commits fail → leads stuck in 'processing'
          │
          ├─→ 8 Playwright browsers launch, 492 queue behind semaphore
          │     └─→ 492 DB sessions held for 25+ min → connection starvation
          │
          ├─→ Thread pool fills (12 threads × backoff sleep)
          │     └─→ No new asyncio.to_thread() calls can start
          │         └─→ Pipeline tasks queue indefinitely → memory grows
          │
          ├─→ LLM: 5 × 429 in 3s → Circuit opens
          │     └─→ All LLM calls fail for 60s
          │         └─→ Fallback qualifier scores junk → spam outreach
          │
          ├─→ ICP cache miss (all workers cold)
          │     └─→ 4 workers × 100 tenants = 400 LLM calls
          │         └─→ Accelerates rate limit → circuit opens faster
          │
          └─→ Health check says "ok" → load balancer keeps routing
                └─→ More traffic to a dying server → full collapse
```

**Total time to complete system failure: ~90 seconds.**

---

## PRIORITY MATRIX — What to Fix First

| Priority | Fix | Effort | Impact |
|----------|-----|--------|--------|
| P0 | Replace SQLite with Postgres + connection pool | 2h | Eliminates 80% of failures |
| P0 | Add Celery/Redis task queue (replace asyncio.create_task) | 4h | Eliminates fire-and-forget |
| P0 | Add API rate limiting (slowapi) | 1h | Prevents overload |
| P1 | Fix circuit breaker (per-tenant, 429-aware) | 2h | Stops false positives |
| P1 | Add DB health to /health endpoint | 30m | Enables LB draining |
| P1 | Wire up recovery job (APScheduler) | 1h | Fixes stuck leads |
| P1 | Replace in-process cache with Redis | 2h | Fixes multi-worker cache |
| P2 | Add pipeline_started_at to Lead model | 30m | Accurate recovery |
| P2 | Add outreach fingerprinting | 1h | Prevents duplicate spam |
| P2 | Add request timeouts | 30m | Prevents connection hoarding |
| P2 | Bounded domain semaphore dict | 30m | Fixes memory leak |
| P3 | Prometheus metrics | 2h | Observability |
| P3 | OpenTelemetry tracing | 2h | Debugging under load |

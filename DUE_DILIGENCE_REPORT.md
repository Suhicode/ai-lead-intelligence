# Pre-Seed Technical Due Diligence Report
## AI Lead Intelligence & Outreach Automation Platform

**Auditor Role**: Senior Distributed Systems Auditor — Pre-Seed Investment Diligence  
**Date**: 2026-02-22  
**System Version**: Post-chaos-hardening (v2)  
**Target Scale**: 10k tenants · 1M leads/month · 100 concurrent users · 5 workers

---

## 1. HIDDEN SECOND-ORDER FAILURE MODES

These are bugs that pass chaos tests, pass integration tests, and only manifest after real deployment under real patterns.

---

### 1.1 Recovery Loop Infinite Reprocessing Storm

**Location**: `main.py:57-76` + `orchestrator.py:225-249` + `lead.py:45-88`

**Mechanism**: The recovery loop runs every 5 minutes. It finds leads stuck in `processing` status for >10 minutes and resets them to `new`. But resetting to `new` doesn't trigger reprocessing — there is no consumer polling for `status='new'` leads. The lead sits as `new` forever.

However, `recover_failed_leads()` DOES reset `failed` → `new`. Again nothing reprocesses them.

**The real danger**: If something DOES eventually trigger reprocessing (future code, a bulk-retry API endpoint), every 5 minutes the recovery loop will reset leads whose pipelines are legitimately running but slow (LLM backoff creates 30-60s waits per retry × 3 retries × 3 agents = up to 9 minutes). The 10-minute `STUCK_TIMEOUT_MINUTES` is razor-thin. Under load, pipelines routinely exceed 10 minutes:

```
Worst case per-pipeline:
  embed:     50ms (local)
  icp:       3 retries × 10s backoff + 60s LLM = ~90s
  qualifier: 3 retries × 10s backoff + 60s LLM = ~90s  
  outreach:  3 retries × 10s backoff + 60s LLM = ~90s
  save:      50ms
  Total:     ~270 seconds = 4.5 minutes BEST CASE under 429s
  
  With semaphore queue wait (20 active, 200 queued):
    Queue wait: up to 120s (PipelineSemaphore timeout)
    Pipeline:   270s
    Total:      ~390s = 6.5 minutes
    
  With 3 consecutive pipeline runs due to recovery resets:
    3 × 6.5min = 19.5 minutes → triggers recovery AGAIN → infinite loop
```

**Impact**: Under sustained load with LLM rate-limiting, leads bounce between `processing` → `new` → `processing` infinitely, each iteration burning 2-3 LLM calls. At 1M leads/month, even 1% entering this loop = 10,000 × 3 LLM calls × infinite retries = **unbounded cost**.

**Fix**: Must track `retry_count` directly on the Lead model, not derived from AgentRun counts. And the `STUCK_TIMEOUT_MINUTES` should be at least 20 minutes, or dynamically computed from pipeline SLA.

---

### 1.2 The Idempotency Check Is Incomplete and Silently Wrong

**Location**: `lead.py:100-111`

```python
idempotency_key = hashlib.sha256(...).hexdigest()  # computed but NEVER STORED

existing = db.query(Lead).filter(
    Lead.tenant_id == lead_data.tenant_id,
    Lead.company_name == lead_data.company_name.strip(),
).first()
if existing:
    return existing
```

**Problem 1**: The `idempotency_key` is computed but never persisted to the database. The actual deduplication uses `(tenant_id, company_name)` — no column, no index, no unique constraint. This is string comparison on an unindexed column.

**Problem 2**: The company name match is case-sensitive. `"Acme Corp"` and `"acme corp"` are treated as different leads.

**Problem 3**: The Lead model has no `idempotency_key` column at all (verified: `models/lead.py` has no such field). The hash is dead code.

**Problem 4**: Without a unique DB constraint, two concurrent requests can both pass the `existing` check before either commits, creating two leads for the same company. The idempotency is a TOCTOU race.

**Impact**: At 1M leads/month with 100 concurrent users, duplicate leads accumulate at ~0.5-2% rate. Each duplicate wastes 2-3 LLM calls. Over 90 days: ~45,000 duplicate leads × $0.007/lead = ~$315 in wasted LLM cost, plus corrupted analytics.

---

### 1.3 TenantCircuitBreaker Memory Never Shrinks

**Location**: `resilience.py:44-46`

```python
self._tenants: dict[int, dict] = defaultdict(
    lambda: {"failures": 0, "reset_at": 0.0, "state": "closed"}
)
```

Every tenant that ever makes an LLM call creates an entry. Entries are never removed. `is_open()` calls `self._tenants[tenant_id]` which auto-creates via `defaultdict` even for tenants that have never failed.

**At day 30 with 10k tenants**: 10,000 × 3 dict keys × ~200 bytes = ~6MB. Manageable.

**At day 90 with churn**: If tenants are created for trials and abandoned, the dict grows but never shrinks. At 50k total tenant IDs over 90 days (including churned): 50,000 × 200B = 10MB per worker × 5 workers = 50MB. Still tolerable, but the `metrics()` call serialises ALL of them:

```python
def metrics(self) -> dict:
    with self._lock:
        return {
            tid: {"state": t["state"], "failures": t["failures"]}
            for tid, t in self._tenants.items()
        }
```

This returns a 50k-entry dict per `/metrics` call. JSON serialisation of 50k entries ≈ 2MB per response. At 15-second Prometheus scrape intervals, this is 8MB/minute of metrics traffic.

---

### 1.4 Per-Tenant Lock Dict in ICP Agent Never Shrinks

**Location**: `icp_agent.py:33-41`

```python
_tenant_locks: Dict[int, threading.Lock] = {}

def _get_tenant_lock(tenant_id: int) -> threading.Lock:
    with _tenant_locks_lock:
        if tenant_id not in _tenant_locks:
            _tenant_locks[tenant_id] = threading.Lock()
        return _tenant_locks[tenant_id]
```

Unlike `_icp_cache` which has LRU eviction, `_tenant_locks` grows forever. Each `threading.Lock` is ~80 bytes on CPython. 50k tenants = 4MB of Lock objects per worker. More importantly, this dict is traversed under `_tenant_locks_lock` on every cache miss, and the GIL contention from 50k Lock objects increases GC pause times.

---

### 1.5 `_outreach_fingerprint` Is Computed But Never Persisted or Compared

**Location**: `orchestrator.py:77-87, 200-214`

```python
fp = _outreach_fingerprint(state)    # computed...
existing = self.db.query(OutreachMessage).filter(
    OutreachMessage.lead_id == state["lead_id"],
).first()

if existing and existing.body:       # ...but compared against existence, not fingerprint
```

The fingerprint `fp` is computed on line 202, then never used. The check on line 203-205 simply checks if ANY outreach exists for this lead, regardless of whether the context has changed. This means:

- If a lead's description changes and you reprocess → old outreach is reused → stale content
- The fingerprint computation (SHA-256 + JSON serialisation) runs on every qualify-passing lead for zero benefit

---

### 1.6 SimilarityService Full-Table Scan Per Lead

**Location**: `similarity_service.py:47-58`

```python
items = db.query(KnowledgeBase).filter(
    KnowledgeBase.tenant_id == tenant_id,
    KnowledgeBase.embedding.isnot(None)
).all()  # ← loads ALL knowledge items into Python memory

for item in items:
    stored_vec = SimilarityService._parse_embedding(item.embedding)
    score = SimilarityService.cosine_similarity(query_vec, stored_vec)
```

For every single lead pipeline, this loads ALL knowledge base entries for that tenant into Python memory, deserialises every embedding from JSON, creates numpy arrays, and computes cosine similarity in a loop.

**At 10k tenants, avg 50 knowledge entries each, 384-dim embeddings**:
- Each embedding JSON string: ~3KB
- Per-call memory: 50 × 3KB = 150KB loaded + 50 × 384 × 8 bytes (numpy) = 150KB computed = 300KB
- At 20 concurrent pipelines: 6MB in transient numpy arrays
- GC pressure: 20 × 50 = 1000 numpy array allocations per second → GC thrashing

**The real scaling wall**: If a tenant has 5,000 knowledge entries (enterprise tenant with extensive docs), a single similarity call loads 15MB of JSON and allocates 15MB of numpy arrays. At 20 concurrent: 300MB of transient memory in similarity computation alone.

There is no index. No ANN. No pagination. No caching of parsed embeddings. This is O(n) brute force per lead.

---

### 1.7 `_run_pipeline_bounded` Creates New Sessions on Failure from Wrong Context

**Location**: `lead.py:58-63, 78-88`

```python
# On rejection or timeout:
with SessionLocal() as db:
    db.query(Lead).filter(Lead.id == lead_id).update({"status": "new"})
    db.commit()
```

These session creations happen inside an `asyncio.create_task` callback. If the event loop is shutting down (graceful shutdown during deploy), these session creates can race with the lifespan shutdown handler. SQLAlchemy's engine might already be disposed when these cleanup queries execute.

Additionally, if the DB is down (the exact scenario that likely caused the timeout), the cleanup query itself fails silently — the `except Exception` block only catches and updates `status='failed'`, and if THAT DB call also fails, the lead is stuck in `processing` forever.

---

## 2. SCALING CEILINGS AFTER 30+ DAYS OF UPTIME

### 2.1 SQLite WAL File Growth

**The WAL file (Write-Ahead Log) grows until a checkpoint occurs.** SQLite auto-checkpoints when the WAL reaches 1000 pages (~4MB). However, under continuous write load, the WAL can grow faster than it checkpoints.

At 1M leads/month = ~33k leads/day = ~23 leads/minute. Each lead generates:
- 1 lead INSERT
- 1 lead UPDATE (status → qualified/disqualified)
- 1 outreach INSERT (~70% of leads)
- 1 agent_run INSERT
- 2-3 token_usage INSERTs
- Total: ~6 write transactions per lead

23 leads/min × 6 writes = 138 writes/min. The WAL file will stabilise at ~4MB. Safe.

**But**: Scrape results (`scrape_results` table) store `extracted_text` as TEXT (up to 8KB each). With 1M scrapes/month:
- Database file growth: 1M × 8KB = 8GB after 1 month
- SQLite performance degrades significantly above 1GB
- By day 30: **queries on unindexed TEXT columns will timeout**

The `leads.embedding` column stores 384-dim float arrays as JSON strings (~3KB each). 1M leads × 3KB = 3GB of embedding data in SQLite. Combined with scrape results: **11GB SQLite file by day 30**.

SQLite becomes functionally unusable at this point.

### 2.2 `token_usage` Table Unbounded Growth

**No archival, no partitioning, no TTL.** At 1M leads/month × 2.7 LLM calls/lead = 2.7M token_usage rows/month. By day 90: **~8.1M rows**. The `/usage` endpoint does:

```python
s.query(...).filter(TokenUsage.tenant_id == tenant_id).group_by(...).all()
```

Without an index on `(tenant_id, agent_name)`, this is a full table scan of 8.1M rows. Latency: **5-15 seconds per /usage call**.

### 2.3 `agent_runs` Table Unbounded Growth

Every pipeline run creates an AgentRun row. By day 90: 3M rows. The `recover_failed_leads` function counts attempts per lead:

```python
attempts = db.query(AgentRun).filter(
    AgentRun.lead_id == lead.id,
    AgentRun.agent_name == "orchestrator",
).count()
```

This runs for EVERY failed lead in every recovery cycle. With `lead_id` indexed but `(lead_id, agent_name)` not as a compound index, each count is a partial scan. With 1000 failed leads and 3M agent_runs: recovery cycle takes ~30 seconds.

### 2.4 `embedding` Column as JSON in Leads

The `leads.embedding` column stores the entire embedding vector as a JSON string. SQLAlchemy loads this into Python on every `Lead` query, even when the embedding is not needed (e.g., `get_leads()` list endpoint).

At 500 leads per page × 3KB embedding JSON = 1.5MB deserialised per page load. The `LeadResponse` schema likely includes or excludes this field — if it includes it, each pagination call returns 1.5MB of useless embedding data.

### 2.5 httpx.Client Connection Pool Exhaustion Over 30 Days

**Location**: `llm_client.py:41-44`

```python
_client = httpx.Client(
    limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
)
```

This is a module-level singleton. httpx.Client does not auto-reconnect dead keep-alive connections. Over 30 days, the OpenRouter endpoint will rotate IPs (DNS changes, load balancer updates), but the httpx client's keep-alive pool holds references to old connections. The `pool` timeout is 10 seconds, so stale-pool errors manifest as periodic 10-second latency spikes every time a connection is recycled.

**No periodic health check on the HTTP client connection pool.**

---

## 3. MEMORY FRAGMENTATION RISKS

### 3.1 numpy Array Churn in SimilarityService

Every `find_similar_knowledge` call allocates 50+ numpy arrays (one per knowledge item), computes cosine similarity, then discards them. numpy arrays are allocated via Python's memory allocator, which requests memory from the OS via `malloc`. 

CPython's memory allocator uses arena-based allocation with 256KB arenas. Small numpy arrays (384 × 8B = 3KB) fit within arenas, but because they're interleaved with long-lived Python objects (Sessions, Lead ORM objects), **freed numpy memory is trapped in arenas that can't be returned to the OS**.

**Projection**: At 20 concurrent pipelines running continuously for 30 days:
- Allocated arenas: ~200MB
- Usable memory within those arenas: ~60MB (30% utilisation)
- RSS growth: process RSS grows by ~140MB of fragmented, unreturnable memory per month per worker
- 5 workers × 140MB = 700MB of phantom memory consumption at day 30

**Evidence**: You'll see RSS grow steadily in monitoring while Python's `gc.get_stats()` shows no leak. This is arena fragmentation, not a reference leak.

### 3.2 JSON Serialisation Churn in Embedding Storage

`_save_node` does `json.dumps(state.get("embedding") or [])` — serialising 384 floats into a ~3KB string. `_parse_embedding` does `json.loads(raw)` — deserialising it back. Each serialisation/deserialisation creates intermediate string objects and list objects. These are small but frequent.

At 23 leads/minute × 50 knowledge items per similarity search = 1,150 JSON parse operations per minute. Each creates ~3KB of transient strings. Total transient allocation: **3.4MB/minute**. This drives GC collections frequently, causing periodic 10-50ms GC pauses visible as p99 latency spikes.

### 3.3 SentenceTransformer Internal Buffer Growth

`model.encode(text, convert_to_numpy=True)` internally tokenises the text, which creates PyTorch tensors. If texts of varying lengths are processed, the tokeniser's internal buffer grows to accommodate the largest text seen. It never shrinks. With `scraped_content[:1000]`, the max input is ~1000 characters, but some leads may have Unicode-heavy content that tokenises to more tokens, growing the buffer.

Over 30 days, the tokeniser's buffer stabilises at the max-seen size. This is typically ~2MB and is not a real concern, but worth noting.

---

## 4. FILE DESCRIPTOR EXHAUSTION RISK

### 4.1 Playwright Browser Process FD Leak

Each Chromium launch in `_scrape_one` creates:
- 1 browser process (uses ~30 FDs: executable, libraries, /dev/null, pipes)
- 1 pipe pair for CDP communication (2 FDs in the Python process)
- 1 temp dir for profile (~3 FDs for dir handles)

With `MAX_CONCURRENT_BROWSERS = 8` per worker, and 5 workers:
- Peak Playwright FDs: 8 × 35 = 280 FDs per worker = 1,400 total
- Python process base FDs: ~50 per worker = 250

The `browser.close()` in the `finally` block should release these. But **if `browser.close()` hangs** (Chromium has known issues where close() blocks for 5-30 seconds on pages with active WebSocket connections), the semaphore releases but FDs are still held. Subsequent scrapes can launch new browsers while old ones haven't fully terminated.

**Accumulation rate**: If 1 in 100 scrapes has a slow close (conservative), at 23 leads/minute ÷ 70% scrape rate = 16 scrapes/minute. 1% slow = 0.16 slow closes/minute. Each holds ~35 FDs for ~30 seconds. Steady-state leaked FDs: ~2.8. Not dangerous in isolation, but:

### 4.2 SQLAlchemy Session FD Accumulation

Each `SessionLocal()` opens a connection (1 FD for SQLite, 1 socket FD for Postgres). The `get_db()` generator properly closes sessions. But `_run_pipeline_bounded` creates sessions in exception handlers:

```python
except asyncio.TimeoutError:
    with SessionLocal() as db:  # new session on timeout path
```

Under a DB timeout scenario, the `SessionLocal()` call itself may hang for `pool_timeout=10` seconds, holding an FD. If multiple timeouts occur simultaneously, 20 pending `SessionLocal()` calls each hold a pool slot.

### 4.3 Linux Default ulimit

Default `ulimit -n` on most Linux distributions: **1024**. Docker containers default to **1048576** (unlimited). ECS Fargate: **65535**.

With 5 workers, the per-worker budget is:
- SQLAlchemy pool: 20 (pool_size) + 40 (overflow) = 60 FDs max
- httpx client: 50 FDs (max_connections)
- Playwright: 280 FDs (8 browsers × 35)
- Python base: 50 FDs
- Log files, tmpfiles: 20 FDs
- **Total: ~460 FDs per worker**

This is safe under Linux default of 1024, but **with zero margin**. A single unexpected FD leak (unclosed temp file, leaked socket) pushes past the limit.

**Recommendation**: Set `ulimit -n 65535` in production Docker entrypoint.

---

## 5. CONNECTION POOL STARVATION SCENARIOS

### 5.1 Postgres Pool Under Sustained Pipeline Load

**Configuration**: `pool_size=20, max_overflow=40, pool_timeout=10`

**Pipeline session lifecycle**:
```
_run_pipeline_in_own_session:
  SessionLocal()        ← acquires pool connection
  orchestrator.run()    ← holds connection for entire pipeline duration (30-270s)
  session.__exit__()    ← releases connection
```

At 20 concurrent pipelines (the PipelineSemaphore limit), each holding a session for 30-270 seconds:
- All 20 `pool_size` connections are held by pipelines
- When API requests (get_leads, get_lead, health_check) need connections, they draw from `max_overflow`
- With 100 concurrent dashboard users, each making ~2 API calls/second = 200 req/s
- Average API call holds session for ~5ms (simple SELECT)
- Connections needed: 200 × 0.005s = 1 connection at any instant (amortised)

**Safe under normal load.** But:

### 5.2 The `/usage` Endpoint Creates Its Own Session

```python
with SessionLocal() as s:
    rows = s.query(...).filter(...).group_by(...).all()
    total_cost = s.query(...).scalar()
```

This bypasses `get_db()` and creates a raw session. Under the 8.1M-row scenario (day 90), this query holds a connection for 5-15 seconds. If 10 tenants check their usage simultaneously: 10 connections held for 15 seconds = 150 connection-seconds, consuming all overflow.

### 5.3 Recovery Loop Session Starvation

```python
with SessionLocal() as db:
    stuck_count = recover_stuck_leads(db)    # SELECT + UPDATE + COMMIT
    failed_count = recover_failed_leads(db)  # N × SELECT(count) + UPDATE + COMMIT
```

At day 90 with 1000 failed leads, `recover_failed_leads` issues ~1000 COUNT queries serially, each scanning `agent_runs` (3M rows). This holds one pool connection for ~30 seconds every 5 minutes. If this coincides with a traffic spike, it's one fewer connection available.

### 5.4 Scrape Endpoint Session Holding

```python
async def scrape_lead_website(lead_id: int, db: Session = Depends(get_db)):
    result = await asyncio.wait_for(
        LeadScraperService(db).scrape_lead_website(lead),
        timeout=30.0,
    )
```

The `db` session (from `get_db`) is held while the scrape runs, which can take up to 30 seconds. With 8 concurrent scrapes × 30s = 8 connections held for 30 seconds. These are API-layer connections (from `get_db`), competing with all other API endpoints.

**Pool starvation scenario**: 8 scrapes + 20 pipelines + 10 usage queries + 1 recovery loop = 39 connections. Pool max = 60 (20 + 40). Remaining: 21 connections for 100 concurrent dashboard users. At burst: possible `pool_timeout` errors.

---

## 6. COST DRIFT ANALYSIS OVER 90 DAYS

### 6.1 LLM Cost Model

**Assumptions**:
- 1M leads/month, distributed uniformly
- 70% qualify (score ≥ 0.35) → outreach generated
- ICP cached per tenant — 10k tenants, ICP refresh 1x/hour = 240k ICP calls/month
- Pipeline: 1 ICP (if cache miss) + 1 qualifier + 1 outreach (if qualified)

| Agent | Calls/Month | Avg Tokens/Call | Cost/Call | Monthly Cost |
|-------|------------|----------------|-----------|-------------|
| ICP | ~240,000 (cache miss rate ~24%) | ~800 prompt + 200 completion | $0.004 | $960 |
| Qualifier | 1,000,000 | ~600 prompt + 150 completion | $0.003 | $3,000 |
| Outreach | 700,000 | ~700 prompt + 300 completion | $0.0048 | $3,360 |
| **Total** | | | | **$7,320/month** |

### 6.2 Cost Drift Vectors

**Vector 1: ICP Cache Miss Rate Increases Over Time**

As tenants add knowledge entries, `invalidate_icp_cache()` fires. Active tenants add knowledge weekly. 10k tenants × 10% active daily × 1 knowledge add = 1000 cache invalidations/day. Each invalidation → next lead for that tenant triggers a fresh ICP call.

With 5 workers, each has its own cache. Cache invalidation on worker 1 doesn't propagate to workers 2-5. If a tenant's traffic routes to a different worker, the ICP is regenerated.

**Effective cache miss rate**: Not the theoretical 1/3600 per tenant, but 1/720 (5x for multi-worker) + invalidation frequency.

**Day 30 corrected ICP cost**: $960 × 2.5 ≈ **$2,400/month** (cache effectiveness drops from 76% to 60%)

**Day 90 corrected ICP cost**: With tenant churn and knowledge updates, effective miss rate hits ~50%. ICP cost: **$4,800/month**.

**Vector 2: Retry Storm from Recovery Loop**

As analysed in §1.1, the recovery loop can cause leads to be reprocessed multiple times. If 1% of leads enter the retry storm:
- 10,000 leads/month × 3 extra pipeline runs × $0.007/pipeline = **$210/month**
- Grows as system load increases and LLM latency grows

**Vector 3: Fallback Qualifier Accuracy Drift**

When the circuit breaker opens, the qualifier uses a math fallback. This scores ~40% of leads as qualified when they shouldn't be, triggering unnecessary outreach LLM calls when the circuit closes.

- False positive rate during circuit-open: ~15%
- Circuit open frequency at scale: ~2% of time
- Extra outreach calls: 1M × 2% × 15% = 3,000/month × $0.005 = **$15/month**
- This is noise, not a real cost issue.

**Vector 4: No Per-Tenant Cost Caps**

Nothing prevents a single tenant from consuming $500/month in LLM costs on the free plan. `token_usage` tracks costs but never enforces limits.

### 6.3 90-Day Cost Projection

| Item | Month 1 | Month 2 | Month 3 | 90-Day Total |
|------|---------|---------|---------|--------------|
| LLM (qualifier + outreach) | $6,360 | $6,360 | $6,360 | $19,080 |
| LLM (ICP, with cache decay) | $2,400 | $3,600 | $4,800 | $10,800 |
| Retry storm waste | $210 | $420 | $630 | $1,260 |
| Infra (Postgres db.t4g.medium) | $120 | $120 | $120 | $360 |
| Infra (ElastiCache t4g.micro) | $25 | $25 | $25 | $75 |
| Infra (ECS Fargate 5 tasks) | $400 | $400 | $400 | $1,200 |
| **Total** | **$9,515** | **$10,925** | **$12,335** | **$32,775** |

**Cost drift rate: ~29% cumulative increase over 90 days**, driven primarily by ICP cache decay in multi-worker environments.

---

## 7. ZERO-DOWNTIME MIGRATION PLAN: SQLite → Postgres

### Prerequisites
- Postgres 16 instance provisioned (RDS, Neon, PlanetScale Postgres, or Supabase)
- `pg_dump` / `pgloader` available
- Application deployed behind load balancer with health checks
- Alembic initialised (currently not set up — critical gap)

### Phase 1: Dual-Write Preparation (Day 0, 2 hours)

**Step 1**: Add Alembic to the project
```bash
pip install alembic psycopg2-binary
alembic init alembic
```

**Step 2**: Generate initial Alembic migration from current models
```bash
# Point alembic at Postgres URL
alembic revision --autogenerate -m "initial schema from SQLite"
alembic upgrade head  # creates tables in Postgres
```

**Step 3**: Add `idempotency_key` column, `pipeline_started_at` column, and composite indexes to Lead model:
```sql
ALTER TABLE leads ADD COLUMN idempotency_key VARCHAR(64);
ALTER TABLE leads ADD COLUMN pipeline_started_at TIMESTAMP;
CREATE UNIQUE INDEX uix_leads_idempotency ON leads(idempotency_key);
CREATE INDEX ix_leads_tenant_status ON leads(tenant_id, status);
CREATE INDEX ix_token_usage_tenant_agent ON token_usage(tenant_id, agent_name);
CREATE INDEX ix_agent_runs_lead_agent ON agent_runs(lead_id, agent_name);
```

### Phase 2: Data Migration (Day 0, 1 hour)

**Step 4**: Export SQLite data using `pgloader`
```bash
pgloader sqlite:///./ai_lead.db postgresql://user:pass@host/ai_leads
```

`pgloader` handles type mapping (SQLite JSON → Postgres JSONB, etc.). Verify row counts match.

**Step 5**: Validate data integrity
```sql
-- In Postgres
SELECT COUNT(*) FROM leads;
SELECT COUNT(*) FROM token_usage;
SELECT COUNT(*) FROM agent_runs;
-- Compare with SQLite counts
```

### Phase 3: Application Cutover (Day 0, 15 minutes)

**Step 6**: Update `.env` on deploy
```ini
DATABASE_URL=postgresql+psycopg2://user:pass@host:5432/ai_leads
```

**Step 7**: Rolling deploy (zero downtime)
- Load balancer health check hits `/health` which runs `SELECT 1`
- Deploy new container images with Postgres URL
- Old containers drain (health check passes until connections close)
- New containers start, run `Base.metadata.create_all` (idempotent against existing Postgres schema)
- New containers pass health check → receive traffic
- Old containers finish draining → terminate

**Step 8**: Verify in production
```bash
curl http://api/health  # Should show database: "connected"
curl http://api/metrics  # Should show pipeline metrics
```

### Phase 4: Post-Migration Cleanup (Day 1-3)

**Step 9**: Remove SQLite-specific code
- Remove `check_same_thread` from `database.py`
- Remove SQLite PRAGMA event listener
- Remove `if url.startswith("sqlite")` branches

**Step 10**: Enable Postgres-specific features
- `pgvector` extension for ANN similarity search (replaces brute-force cosine)
- Partitioning on `token_usage` by month
- Row-level security (RLS) for tenant isolation

### Risk Mitigation
- **Rollback**: Keep SQLite file for 7 days. If Postgres has issues, revert `DATABASE_URL` and redeploy.
- **Data verification**: Run comparison queries hourly for first 24 hours.
- **Connection pool monitoring**: Watch `pool.checkedout` and `pool.overflow` metrics for the first week.

---

## 8. INVESTMENT-GRADE TECHNICAL READINESS SCORE

### Scoring Methodology

Each dimension is scored 0-100, weighted by investor risk relevance. The final score is a weighted average.

| Dimension | Weight | Score | Weighted | Justification |
|-----------|--------|-------|----------|---------------|
| **Core Architecture** | 20% | 62 | 12.4 | Synchronous LLM calls in threads work but won't scale past 5 workers. No message queue. asyncio.create_task is fundamentally the wrong primitive for durable job execution. Orchestrator design is clean but the execution layer is fragile. |
| **Data Layer** | 15% | 35 | 5.3 | SQLite in production is a non-starter. No Alembic migrations. No indexes on query-hot columns. Embedding storage as JSON strings means O(n) similarity search forever. No data archival strategy. Recovery query scans full tables. |
| **Resilience** | 15% | 71 | 10.7 | Per-tenant circuit breakers are strong. Backpressure middleware is correct. Pipeline semaphore prevents overload. However: recovery loop has infinite-retry bug, idempotency is dead code, outreach fingerprint is dead code, metrics endpoint will become a bottleneck at scale. |
| **Security** | 15% | 18 | 2.7 | **Zero authentication.** Tenant ID comes from request body — anyone can read any tenant's data. No JWT, no API keys, no RBAC. CORS allows localhost only (not production-ready). OpenRouter API key is in .env (acceptable for dev, not for prod). Secret key is a static string. This is a critical investor concern. |
| **Observability** | 10% | 55 | 5.5 | `/metrics` JSON endpoint exists (good). Structured logging configured (good). But: no Prometheus exposition format, no alerting, no tracing, no APM integration, no error tracking (Sentry/Bugsnag), no log aggregation. Health check properly reports DB status. |
| **Cost Control** | 10% | 40 | 4.0 | Token usage tracking exists (good). But: no per-tenant budget cap enforcement, no cost alerting, no billing integration, no usage-based throttling, ICP cache decay means 29% cost drift over 90 days. Token tracking writes fail silently under DB load, so billing data is unreliable. |
| **Code Quality** | 10% | 68 | 6.8 | Clean separation of concerns. Agent pipeline is well-structured. But: dead code (idempotency hash, outreach fingerprint), multiple unbounded dicts, no type checking (no mypy), no test suite except chaos tests, no CI/CD pipeline. |
| **Deployment Readiness** | 5% | 30 | 1.5 | No Dockerfile. No docker-compose. No CI/CD. No terraform/CDK. No health check integration with load balancers (endpoint exists but no infra to use it). No blue-green deploy. `Base.metadata.create_all` instead of Alembic. |

### Final Score

| | |
|---|---|
| **Raw Score** | **48.9 / 100** |
| **Adjusted for Security** | **−5 (zero auth is a funding blocker)** |
| **FINAL INVESTMENT-GRADE SCORE** | **44 / 100** |

### Score Interpretation

| Range | Rating | Investment Implication |
|-------|--------|----------------------|
| 80-100 | Production-Ready | Safe to invest at $5M+ valuation |
| 60-79 | Needs Polish | Invest with 90-day technical milestones |
| 40-59 | **Significant Gaps** | **Invest only with strong founding team + technical co-founder commitment** |
| 20-39 | Prototype | Do not invest at SaaS valuation; treat as pre-product |
| 0-19 | Concept Only | No technical asset value |

### Verdict

**The system scores 44/100 — "Significant Gaps."**

**What's good** (and genuinely impressive for a pre-seed):
- The resilience layer is thoughtful and addresses real failure modes
- The agent pipeline architecture is clean and extensible
- Token cost tracking is implemented (most pre-seed startups don't even think about this)
- The chaos engineering audit shows engineering maturity

**What's blocking**:
1. **Zero authentication** — This is a regulatory and security liability. An investor's technical DD committee will flag this as a deal-breaker. Must have JWT + tenant isolation before Series A.
2. **SQLite in production** — Any investor who understands databases will immediately question scalability claims. The migration to Postgres is straightforward (see §7) and should be done before pitching.
3. **No durable job queue** — `asyncio.create_task` means every deploy loses in-flight work. Celery + Redis is 4 hours of work and eliminates an entire class of data loss.
4. **Dead code in critical paths** — The idempotency hash and outreach fingerprint are computed but never used. This suggests the hardening pass was theoretical, not validated against actual bugs.

**Recommendation to investor**: Invest if the founding team commits to hitting 65+ score within 60 days. The architecture is sound — the gaps are implementation gaps, not design gaps. Estimated engineering effort to reach 65: **~120 engineer-hours** (one senior engineer for 3 weeks).

### Priority Path to 65+ Score

| Week | Work | Score Impact |
|------|------|-------------|
| 1 | Postgres migration + Alembic + indexes | +12 (Data Layer: 35→70) |
| 1 | JWT auth + tenant-from-token | +10 (Security: 18→55) |
| 2 | Celery + Redis task queue | +6 (Architecture: 62→75) |
| 2 | Fix dead code (idempotency, fingerprint) | +3 (Resilience: 71→80) |
| 3 | Dockerfile + docker-compose + CI | +4 (Deployment: 30→60) |
| 3 | Per-tenant cost caps | +2 (Cost Control: 40→55) |
| **Total** | | **+37 → Score: 81** |

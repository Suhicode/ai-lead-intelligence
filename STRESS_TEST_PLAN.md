# Stress-Testing Plan — AI Lead Intelligence SaaS
## Production Resilience Verification Suite

**Author**: Platform Engineering  
**Date**: 2026-02-23  
**Stack**: FastAPI · Celery · PostgreSQL (pgvector) · Redis · Docker Compose  
**Existing baseline**: `chaos_test.py`, `stress_test.py`, `CHAOS_AUDIT.md`

---

## 0. Prerequisites & Toolchain

### Recommended Tools

| Tool | Purpose | Install |
|------|---------|---------|
| **Locust** | HTTP load generation, ramp profiles, real-time UI | `pip install locust` |
| **k6** | Scriptable load tests, threshold assertions | `choco install k6` |
| **Celery Flower** | Celery worker saturation monitoring | `pip install flower` |
| **Vegeta** | Constant-rate HTTP attack | `choco install vegeta` |
| **pgbench** | PostgreSQL connection/query stress | bundled with PostgreSQL |
| **redis-cli** | Redis memory pressure + `DEBUG SLEEP` | bundled with Redis |
| **toxiproxy** | Network fault injection (latency, partition) | `docker pull shopify/toxiproxy` |
| **pytest-httpx** | FastAPI unit-level load assertions | `pip install pytest-httpx` |
| **Prometheus + Grafana** | Metrics collection during tests | see `docker-compose.yml` extension |
| **wrk / wrk2** | Low-overhead HTTP benchmarking | WSL2 recommended on Windows |

### Environment Setup

```bash
# 1. Bring up the full stack
docker compose up -d

# 2. Start Celery Flower dashboard (http://localhost:5555)
celery -A app.workers.celery_app flower --port=5555

# 3. Verify baseline health
curl http://localhost:8000/health
curl http://localhost:8000/metrics
```

---

## 1. FastAPI Load Testing Strategy

### Goal
Verify the API gateway survives sustained and burst HTTP traffic without unhandled 5xx, connection leaks, or event-loop starvation.

### Key Limits to Probe (from `resilience.py`)
- `SystemLoadTracker.max_active_requests = 200` → should emit 503 at limit
- `PipelineSemaphore.max_concurrent = 20` → queue depth = 200 before rejection
- `AdaptiveRateLimiter` — 10 token burst, 2 req/s refill

### Test Scenarios

#### 1A — Baseline Throughput (Locust)
```python
# locustfile.py
from locust import HttpUser, task, between

class APIUser(HttpUser):
    wait_time = between(0.1, 0.5)

    @task(3)
    def create_lead(self):
        self.client.post("/leads", json={
            "company_name": "LoadCo",
            "industry": "SaaS",
            "description": "Load test lead",
            "tenant_id": 1,
        })

    @task(1)
    def health_check(self):
        self.client.get("/health")

    @task(1)
    def list_leads(self):
        self.client.get("/leads?tenant_id=1")
```

```bash
# Ramp: 0 → 50 users over 60s, hold 120s
locust -f locustfile.py --headless -u 50 -r 1 --run-time 3m \
       --host http://localhost:8000 \
       --html report_baseline.html
```

#### 1B — Spike Test (k6)
```javascript
// spike.js
import http from 'k6/http';
import { check } from 'k6';

export const options = {
  stages: [
    { duration: '10s', target: 10 },   // warm-up
    { duration: '5s',  target: 300 },  // sudden spike → triggers backpressure
    { duration: '30s', target: 300 },  // hold
    { duration: '10s', target: 10 },   // drain
  ],
  thresholds: {
    http_req_failed:   ['rate<0.05'],   // <5% total failures
    http_req_duration: ['p99<3000'],    // p99 < 3s
  },
};

export default function () {
  const res = http.post('http://localhost:8000/leads', JSON.stringify({
    company_name: `SpikeCo_${__VU}_${__ITER}`,
    industry: 'SaaS',
    description: 'Spike test',
    tenant_id: 1,
  }), { headers: { 'Content-Type': 'application/json' } });
  check(res, { '200 or 503': (r) => [200, 503].includes(r.status) });
}
```

```bash
k6 run spike.js
```

#### 1C — Sustained Soak (Vegeta, 30 minutes)
```bash
echo 'POST http://localhost:8000/leads' | vegeta attack \
  -rate=20/s -duration=30m \
  -header='Content-Type: application/json' \
  -body=lead_payload.json | vegeta report -type=text
```

### Expected Metrics

| Metric | Green | Yellow | Red |
|--------|-------|--------|-----|
| p99 latency | < 500ms | 500ms–2s | > 2s |
| Error rate | < 1% | 1–5% | > 5% |
| 503 (backpressure) | expected under spike | — | 0% at low load |
| Unhandled 5xx | 0 | — | any |
| Active DB connections | < 15 | 15–18 | > 20 (pool max) |

### Failure Detection Signals
- `active_requests` in `/metrics` → trending toward 200 cap
- `total_rejected` counter climbing → load_tracker.metrics()
- Uvicorn worker proc memory > 500MB → `docker stats ailead_api`
- `asyncio` event loop lag > 100ms → add `uvicorn --loop uvloop`

---

## 2. Celery Worker Saturation Testing

### Goal
Fill all Celery worker slots, observe queue depth growth, verify task retries and TTL, confirm no silent task drops.

### Current Config (from `docker-compose.yml`)
```yaml
command: celery -A app.workers.celery_app worker \
         -Q orchestrator_queue --concurrency=2
```
**Concurrency = 2**. Saturation occurs at > 2 simultaneous tasks.

### Test Scenarios

#### 2A — Queue Saturation via Rapid Lead Enqueue
```python
# celery_flood.py
import asyncio, httpx, time

BASE = "http://localhost:8000"

async def flood_celery(n: int = 100):
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as client:
        # Create tenant
        r = await client.post("/tenants?name=CeleryFloodTest")
        tid = r.json()["tenant_id"]

        # Enqueue N leads simultaneously
        t0 = time.perf_counter()
        tasks = [
            client.post("/leads", json={
                "company_name": f"CeleryFlood_{i}",
                "industry": "SaaS",
                "description": "Celery saturation test",
                "tenant_id": tid,
            })
            for i in range(n)
        ]
        results = await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - t0

        codes = [r.status_code for r in results]
        print(f"Enqueued {n} tasks in {elapsed:.1f}s")
        print(f"  200: {codes.count(200)}  503: {codes.count(503)}  other: {sum(1 for c in codes if c not in (200,503))}")

asyncio.run(flood_celery(100))
```

#### 2B — Flower Dashboard Saturation Observation
```bash
# Watch queue depth in real-time
watch -n2 "curl -s http://localhost:5555/api/queues | python -m json.tool | grep -A3 orchestrator_queue"
```

#### 2C — Worker Restart Under Load
```bash
# Step 1: flood with 50 tasks
python celery_flood.py &

# Step 2: kill worker mid-execution
docker restart ailead_worker

# Step 3: verify no tasks are permanently lost
celery -A app.workers.celery_app inspect reserved
celery -A app.workers.celery_app inspect active
```

#### 2D — Task Timeout Enforcement
Inject a deliberately slow task and confirm the `soft_time_limit` / `time_limit` fires:
```python
# In a test task — verify Celery raises SoftTimeLimitExceeded
from celery.exceptions import SoftTimeLimitExceeded

@celery_app.task(soft_time_limit=10, time_limit=15)
def slow_pipeline_task():
    import time; time.sleep(30)  # should be killed at 15s
```

### Expected Metrics

| Metric | Green | Red |
|--------|-------|-----|
| Queue depth (Flower) | < 50 tasks | > 200 tasks |
| Task retry rate | < 10% | > 30% |
| Task success rate | > 95% | < 85% |
| Worker memory (docker stats) | < 300MB | > 500MB |
| Tasks lost after restart | 0 (ACK after completion) | any |

### Failure Detection Signals
- Flower `/api/tasks?state=STARTED` count exceeds `concurrency × workers`
- Redis `LLEN celery` grows monotonically and never drains
- `celery inspect stats` shows `pool.max-concurrency` pinned
- Tasks in `RETRY` state with no progress after 3 attempts → dead letter queue

---

## 3. PostgreSQL Connection Exhaustion Testing

### Goal
Exhaust the SQLAlchemy connection pool (`pool_size=5, max_overflow=10` = 15 max) and verify the API degrades gracefully (503, not 500) and recovers automatically.

### Test Scenarios

#### 3A — pgbench Baseline
```bash
# Connect to the Postgres container
docker exec -it ailead_postgres psql -U user -d ai_lead_db

# Run pgbench initialization then load
pgbench -U user -d ai_lead_db -i -s 10
pgbench -U user -d ai_lead_db -c 20 -j 4 -T 60
# -c 20 = 20 clients (exceeds pool of 15 → tests overflow behavior)
```

#### 3B — Pool Exhaustion via Long-Running Queries
```python
# pool_exhaust.py — hold 15 connections open simultaneously
import threading, psycopg2, time

DB_URL = "postgresql://user:password@localhost:5432/ai_lead_db"

def hold_connection(idx):
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute("SELECT pg_sleep(30)")  # hold for 30s
    conn.close()
    print(f"Connection {idx} released")

threads = [threading.Thread(target=hold_connection, args=(i,)) for i in range(20)]
for t in threads: t.start()

# While threads are holding connections, hit the API
import httpx
r = httpx.post("http://localhost:8000/leads", json={
    "company_name": "PoolExhaustCo",
    "industry": "SaaS",
    "description": "test",
    "tenant_id": 1,
})
print(f"API response under pool exhaustion: {r.status_code}")
# EXPECTED: 503 (graceful) not 500 (crash)
```

#### 3C — Monitor pg_stat_activity
```sql
-- Run inside postgres container
SELECT count(*), state, wait_event_type
FROM pg_stat_activity
WHERE datname = 'ai_lead_db'
GROUP BY state, wait_event_type;
```

#### 3D — Connection Leak Detection
```bash
# Check for idle connections that never close (session leak)
docker exec ailead_postgres psql -U user -d ai_lead_db -c \
  "SELECT pid, state, query_start, now()-query_start AS age, left(query,60)
   FROM pg_stat_activity
   WHERE state='idle' AND datname='ai_lead_db'
   ORDER BY age DESC LIMIT 10;"
```

### Expected Metrics

| Metric | Green | Red |
|--------|-------|-----|
| Active connections (pg_stat_activity) | ≤ 15 | > 20 |
| API response under pool pressure | 503 | 500 / connection error |
| Idle connections > 60s | 0 | any |
| `pool_pre_ping` reconnect time | < 200ms | > 1s |

### Failure Detection Signals
- `sqlalchemy.exc.TimeoutError: QueuePool limit reached` in logs
- `pg_stat_activity` count grows beyond `pool_size + max_overflow`
- API 500s with `OperationalError: server closed the connection unexpectedly`
- Health endpoint `/health` reporting `database: error`

### Required Config Hardening (if not already present)
```python
# database.py
engine = create_engine(
    settings.DATABASE_URL,
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True,       # detect stale connections
    pool_recycle=300,         # recycle connections every 5 min
    pool_timeout=10,          # raise after 10s wait, not forever
)
```

---

## 4. Redis Memory Pressure Testing

### Goal
Fill Redis memory to `maxmemory` limit, verify eviction policy doesn't corrupt Celery task state, and confirm cache fallback is graceful.

### Test Scenarios

#### 4A — Set Redis maxmemory Cap
```bash
# Configure Redis with a tight memory cap for testing
docker exec ailead_redis redis-cli CONFIG SET maxmemory 50mb
docker exec ailead_redis redis-cli CONFIG SET maxmemory-policy allkeys-lru
```

#### 4B — Memory Flood with Dummy Keys
```python
# redis_flood.py
import redis, time

r = redis.Redis(host='localhost', port=6379, db=0)

print("Flooding Redis with large values...")
for i in range(10000):
    # Simulate large cached entries (ICP profiles, embeddings)
    r.setex(f"icp_cache:tenant:{i}", 3600, "x" * 5000)  # 5KB each
    if i % 1000 == 0:
        info = r.info("memory")
        print(f"  Keys: {i} | Memory: {info['used_memory_human']}")

print("Flood complete. Checking eviction...")
print(f"  Evicted keys: {r.info('stats')['evicted_keys']}")
```

#### 4C — Celery Broker Stability Under Memory Pressure
While running 4B, simultaneously enqueue tasks and verify none are lost:
```bash
# Terminal 1: flood Redis
python redis_flood.py

# Terminal 2: enqueue tasks continuously
python celery_flood.py 50

# Terminal 3: monitor Celery task completion
celery -A app.workers.celery_app inspect reserved
```

#### 4D — Key Space Monitoring
```bash
# Watch key counts and memory in real-time
watch -n1 "docker exec ailead_redis redis-cli info memory | grep -E 'used_memory_human|maxmemory_human|evicted'"
```

#### 4E — Simulate Redis Restart (persistence test)
```bash
# Kill Redis mid-operation
docker stop ailead_redis
sleep 5
docker start ailead_redis

# Verify Celery reconnects automatically
celery -A app.workers.celery_app inspect ping
```

### Expected Metrics

| Metric | Green | Red |
|--------|-------|-----|
| Redis memory usage | < 80% of maxmemory | > 95% |
| Evicted keys type | cache keys only (not Celery tasks) | Celery `celery-task-meta-*` |
| Task loss after eviction | 0 | any |
| Redis reconnect time after restart | < 5s | > 30s |

### Failure Detection Signals
- `redis.exceptions.ConnectionError` in worker logs
- Celery tasks disappearing from Flower without completing
- `OBJECT ENCODING celery` → `ziplist` (compressed, memory-efficient)
- `redis-cli MONITOR` showing unexpected key deletions in Celery namespace

### Recommended Redis Config for Production
```bash
# In docker-compose.yml, add to redis service:
command: >
  redis-server
  --maxmemory 512mb
  --maxmemory-policy allkeys-lru
  --save 60 1
  --appendonly yes
```

---

## 5. Rate-Limit Breach Simulation

### Goal
Verify `AdaptiveRateLimiter` (token bucket: 10 burst, 2 req/s) and `TenantCircuitBreaker` (threshold=5, reset=30s) behave correctly under both legitimate spike and adversarial abuse.

### Current Implementation Reference
```python
# resilience.py
llm_rate_limiter = AdaptiveRateLimiter(capacity=10, refill_rate=2.0)
tenant_circuit   = TenantCircuitBreaker(threshold=5, reset_after=30)
```

### Test Scenarios

#### 5A — Token Bucket Exhaustion
```python
# rate_limit_breach.py
import asyncio, httpx, time

BASE = "http://localhost:8000"

async def burst_test():
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as client:
        # Create tenant
        r = await client.post("/tenants?name=RateLimitTest")
        tid = r.json()["tenant_id"]

        # Fire 50 requests in 1 second (burst capacity = 10)
        t0 = time.perf_counter()
        tasks = [
            client.post("/leads", json={
                "company_name": f"RateCo_{i}",
                "industry": "SaaS",
                "description": "rate limit test",
                "tenant_id": tid,
            })
            for i in range(50)
        ]
        results = await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - t0

        codes = [r.status_code for r in results]
        accepted = codes.count(200)
        rate_limited = codes.count(429)
        backpressured = codes.count(503)

        print(f"Burst 50 in {elapsed:.2f}s:")
        print(f"  Accepted (200): {accepted}")
        print(f"  Rate-limited (429): {rate_limited}")
        print(f"  Backpressured (503): {backpressured}")
        print(f"  PASS: 429+503 gates excess load" if rate_limited + backpressured > 0 else "  FAIL: No rate limiting observed")

asyncio.run(burst_test())
```

#### 5B — Per-Tenant Circuit Breaker Isolation
```python
# circuit_isolation_test.py
# Verify tenant A's circuit opening doesn't affect tenant B

import asyncio, httpx

BASE = "http://localhost:8000"

async def isolation_test():
    async with httpx.AsyncClient(base_url=BASE, timeout=60) as client:
        # Setup two tenants
        r_a = await client.post("/tenants?name=TenantA_CircuitTest")
        r_b = await client.post("/tenants?name=TenantB_CircuitTest")
        tid_a = r_a.json()["tenant_id"]
        tid_b = r_b.json()["tenant_id"]

        # Spam tenant A to open its circuit (5 fast failures needed)
        for i in range(10):
            await client.post("/leads", json={
                "company_name": f"SpamCo_{i}",
                "industry": "SaaS",
                "description": "circuit breaker trigger",
                "tenant_id": tid_a,
            })

        # Tenant B should still work
        r = await client.post("/leads", json={
            "company_name": "GoodCo",
            "industry": "FinTech",
            "description": "Isolated tenant should still work",
            "tenant_id": tid_b,
        })
        print(f"Tenant B after Tenant A circuit open: {r.status_code}")
        print("PASS: Tenant isolation working" if r.status_code == 200 else "FAIL: Noisy neighbor contamination")

asyncio.run(isolation_test())
```

#### 5C — External Rate Limit (slowapi / middleware)
If using `slowapi`, verify endpoint-level limits with k6:
```javascript
// rate_limit_k6.js
import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  vus: 1,
  iterations: 50,
  thresholds: {
    'http_req_duration{status:429}': ['count>0'], // must see 429s
  },
};

export default function () {
  const res = http.get('http://localhost:8000/leads?tenant_id=1');
  check(res, { 'rate limited eventually': (r) => [200, 429].includes(r.status) });
  sleep(0);  // no sleep = max pressure
}
```

#### 5D — Circuit Breaker Half-Open Recovery
```python
# Verify circuit resets after reset_after=30s
import time, asyncio, httpx

async def verify_recovery():
    async with httpx.AsyncClient(base_url="http://localhost:8000", timeout=60) as client:
        print("Waiting 35s for circuit reset_after=30s to expire...")
        await asyncio.sleep(35)
        r = await client.post("/leads", json={
            "company_name": "RecoveryCo",
            "industry": "SaaS",
            "description": "post-circuit recovery",
            "tenant_id": 1,
        })
        print(f"Post-reset response: {r.status_code}")
        print("PASS: Circuit self-healed" if r.status_code == 200 else f"FAIL: Still open ({r.status_code})")

asyncio.run(verify_recovery())
```

### Expected Metrics

| Metric | Green | Red |
|--------|-------|-----|
| 429 seen during burst > 10 req/s | yes | no (no rate limiting) |
| Tenant A circuit open → Tenant B affected | no | yes (noisy neighbor) |
| Circuit reset_after respected | ±2s accuracy | > 5s drift |
| LLM calls after circuit opens | 0 (fast-fail) | any (over-calling LLM) |

### Failure Detection Signals
- LLM invoices showing unexpected 429 volume from provider
- `circuit_breakers` in `/metrics` showing all tenants open simultaneously
- `/metrics` → `llm.rate_limited_count` climbing without circuit opening
- All new leads scoring with fallback ICP (score ~0.40) → circuit false positive

---

## 6. Circuit Breaker Failure Simulation

### Goal
Force `TenantCircuitBreaker` to OPEN state via injected LLM failures, verify HALF_OPEN probe works, confirm state transitions are correct, and ensure the system returns to CLOSED cleanly.

### State Machine Reference
```
CLOSED → (5 failures) → OPEN → (30s elapsed) → HALF_OPEN → (1 success) → CLOSED
                                                            → (1 failure) → OPEN
```

### Test Scenarios

#### 6A — Toxiproxy LLM Fault Injection
```bash
# Run toxiproxy (network fault injector)
docker run -d --name toxiproxy \
  --network host \
  shopify/toxiproxy

# Add proxy for OpenRouter API
curl -X POST http://localhost:8474/proxies -d '{
  "name": "openrouter",
  "listen": "localhost:9000",
  "upstream": "openrouter.ai:443"
}'

# Inject 100% connection reset (simulates provider outage)
curl -X POST http://localhost:8474/proxies/openrouter/toxics -d '{
  "name": "reset_peer",
  "type": "reset_peer",
  "stream": "upstream",
  "attributes": {"timeout": 0}
}'

# Set OPENROUTER_BASE_URL=http://localhost:9000/api/v1 in .env
# Now all LLM calls will fail → circuit should open after 5 failures
```

#### 6B — Programmatic Circuit State Inspection
```python
# circuit_state_test.py
import httpx, asyncio, time

BASE = "http://localhost:8000"

async def circuit_breaker_lifecycle():
    async with httpx.AsyncClient(base_url=BASE, timeout=60) as client:

        # Phase 1: Trigger failures (toxiproxy must be active)
        print("Phase 1: Triggering circuit breaker (5 LLM failures needed)...")
        for i in range(8):  # extra margin
            await client.post("/leads", json={
                "company_name": f"FailCo_{i}",
                "industry": "SaaS",
                "description": "circuit trigger",
                "tenant_id": 1,
            })

        # Phase 2: Verify circuit is OPEN
        m = await client.get("/metrics")
        circuit_state = m.json().get("circuit_breakers", {}).get("1", {}).get("state")
        print(f"Phase 2: Circuit state = {circuit_state}")
        assert circuit_state == "open", f"Expected open, got {circuit_state}"

        # Phase 3: All requests fail-fast (no LLM calls)
        t0 = time.perf_counter()
        r = await client.post("/leads", json={
            "company_name": "FastFailCo",
            "industry": "SaaS",
            "description": "should fast-fail",
            "tenant_id": 1,
        })
        latency = time.perf_counter() - t0
        print(f"Phase 3: Open circuit response in {latency*1000:.0f}ms (should be <50ms fast-fail)")

        # Phase 4: Remove toxiproxy fault, wait for reset_after (30s)
        print("Phase 4: Restoring LLM connectivity, waiting 35s for HALF_OPEN...")
        await asyncio.sleep(35)

        # Phase 5: Half-open probe
        r = await client.post("/leads", json={
            "company_name": "ProbeCo",
            "industry": "SaaS",
            "description": "half-open probe",
            "tenant_id": 1,
        })
        print(f"Phase 5: Probe response = {r.status_code}")

        # Phase 6: Verify circuit CLOSED
        await asyncio.sleep(2)
        m = await client.get("/metrics")
        final_state = m.json().get("circuit_breakers", {}).get("1", {}).get("state")
        print(f"Phase 6: Final circuit state = {final_state}")
        print("PASS" if final_state == "closed" else "FAIL: Circuit did not self-heal")

asyncio.run(circuit_breaker_lifecycle())
```

#### 6C — Cascading Failure Prevention
```python
# Verify circuit open doesn't crash the API — should return a structured error
async def verify_graceful_open():
    async with httpx.AsyncClient(base_url="http://localhost:8000", timeout=10) as client:
        r = await client.post("/leads", json={
            "company_name": "GracefulFail",
            "industry": "SaaS",
            "description": "test",
            "tenant_id": 1
        })
        body = r.json()
        # Must not be 500 — either 200 (queued) or 503 (explicit rejection)
        assert r.status_code in (200, 503), f"Unexpected status: {r.status_code}"
        print(f"Circuit open returns {r.status_code}: {body}")
```

### Expected Metrics

| Metric | Green | Red |
|--------|-------|-----|
| Time from 5th failure to OPEN | < 1ms | > 100ms |
| Fast-fail latency while OPEN | < 50ms | > 200ms (calling LLM) |
| Half-open: 1 success → CLOSED | yes | stuck OPEN |
| Half-open: 1 failure → OPEN | yes | stuck HALF_OPEN |
| API status code while circuit OPEN | 200 or 503 | 500 |

### Failure Detection Signals
- `/metrics` showing `circuit_breakers.state = open` for all tenants simultaneously → global false positive
- `failures` counter not resetting after `record_success()` call
- p99 latency spikes to > 200ms while circuit is OPEN (LLM still being called)
- Fallback ICP being used for all leads even after circuit restores → stale state bug

---

## 7. Combined Chaos Scenario — Full System Under Fire

Run all six failure modes simultaneously to observe cascade behavior:

```bash
# Terminal 1: HTTP load (Locust, 100 users)
locust -f locustfile.py --headless -u 100 -r 2 --run-time 5m \
       --host http://localhost:8000

# Terminal 2: Celery saturation
python celery_flood.py 200

# Terminal 3: Redis memory pressure
python redis_flood.py

# Terminal 4: PostgreSQL connection hold
python pool_exhaust.py    # hold 15 connections

# Terminal 5: LLM fault injection via toxiproxy
# (activate toxiproxy reset_peer toxic)

# Terminal 6: Observe everything
watch -n2 "curl -s http://localhost:8000/metrics | python -m json.tool"
```

### Full-System Pass Criteria

| Signal | Expected |
|--------|----------|
| API 5xx rate | < 1% (backpressure emits 503, not 500) |
| DB connections | Never exceeds pool_size + max_overflow |
| Redis eviction | Cache keys only; Celery task keys preserved |
| Celery tasks | Zero permanent loss (ACK after success) |
| Circuit breaker | Opens per-tenant; recovers within reset_after |
| Health endpoint | Returns `status: degraded` not `status: ok` when DB pressured |

---

## 8. Observability Checklist During Tests

Run all tests with these monitors active:

```bash
# 1. Real-time API metrics
watch -n1 "curl -s localhost:8000/metrics | python -m json.tool"

# 2. Celery Flower
open http://localhost:5555

# 3. PostgreSQL connections
watch -n2 "docker exec ailead_postgres psql -U user -d ai_lead_db -c \
  \"SELECT count(*), state FROM pg_stat_activity GROUP BY state\""

# 4. Redis memory
watch -n1 "docker exec ailead_redis redis-cli info memory | grep used_memory_human"

# 5. Container resources
docker stats --no-stream ailead_api ailead_worker ailead_postgres ailead_redis

# 6. Application logs (structured JSON)
docker logs ailead_api --follow 2>&1 | grep -E "ERROR|WARN|circuit|backpressure"
docker logs ailead_worker --follow 2>&1 | grep -E "ERROR|Retry|FAILURE"
```

---

## 9. Test Execution Order

Run in this sequence to avoid cross-test contamination:

1. `python chaos_test.py` — baseline pass/fail (existing)
2. **1A** Locust baseline → establish p99 before stress
3. **3A** pgbench → verify DB handles baseline queries
4. **4A–4B** Redis maxmemory + flood → verify eviction policy
5. **2A–2C** Celery saturation → queue depth and restart
6. **5A–5B** Rate limit breach + tenant isolation
7. **6A–6C** Circuit breaker lifecycle (requires toxiproxy)
8. **1B** k6 spike → validate backpressure under real burst
9. **1C** Vegeta 30-min soak → steady-state leak detection
10. **Section 7** Full combined chaos → final gate

---

## 10. Known Gaps to Address Before Production

Based on `CHAOS_AUDIT.md` findings still relevant after Celery migration:

| Gap | Risk | Fix |
|-----|------|-----|
| No `slowapi` rate limiting on API endpoints | Unlimited inbound rate | Add `slowapi` middleware |
| `pool_pre_ping` not confirmed in `database.py` | Stale connections crash | Add to `create_engine()` |
| Redis `maxmemory-policy` not set | Celery task eviction | Set `allkeys-lru` in compose |
| Circuit breaker state not in `/health` | LB doesn't drain degraded nodes | Add to health response |
| No dead-letter queue for Celery failures | Silent task loss | Configure `CELERY_TASK_REJECT_ON_WORKER_LOST` |
| Toxiproxy not in docker-compose | No repeatable fault injection | Add as dev-only service |

---

*This plan supersedes the scenarios in `stress_test.py` and `chaos_test.py`. Run those first as smoke tests, then escalate to the full plan above.*

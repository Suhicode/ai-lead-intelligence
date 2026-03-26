# Production Architecture Audit — AI Lead Intelligence Platform

## 1. CONCURRENCY & RACE CONDITIONS

### 1.1 asyncio.to_thread + SQLAlchemy Session
**Risk: CRITICAL**
```
Current: asyncio.to_thread(_run_pipeline_sync, lead_id, ..., db)
```
The `db` (Session) object is created in the async handler on the main thread and passed into a worker thread. SQLAlchemy sessions are **not thread-safe**. Under load, two concurrent requests sharing the same session pool will corrupt query state.

**Fix:**
```python
# WRONG — passes session across thread boundary
await asyncio.to_thread(_run_pipeline_sync, lead_id, tenant_id, tone, db)

# CORRECT — create a fresh session inside the thread
async def create_lead(...):
    new_lead = Lead(...)
    db.add(new_lead); db.commit(); db.refresh(new_lead)
    lead_id = new_lead.id  # capture scalar, not ORM object
    asyncio.create_task(_run_pipeline_background(lead_id, tenant_id, tone))
    return new_lead  # return immediately, pipeline runs in background

async def _run_pipeline_background(lead_id, tenant_id, tone):
    with SessionLocal() as thread_db:  # own session
        await asyncio.to_thread(_run_pipeline_sync, lead_id, tenant_id, tone, thread_db)
```

### 1.2 In-Process ICP Cache at Scale
**Risk: HIGH**
```python
_ICP_CACHE: Dict[int, Tuple[dict, float]] = {}  # module-level dict
```
- With Uvicorn workers > 1 (gunicorn -w 4), each process has its own dict
- Cache invalidation on process A doesn't propagate to process B
- 4 workers = 4 independent caches = 4x LLM calls for same tenant ICP

**Fix: Redis with per-tenant TTL**
```python
import redis, json
r = redis.Redis(host=REDIS_HOST, decode_responses=True)

def get_cached_icp(tenant_id: int) -> dict | None:
    raw = r.get(f"icp:{tenant_id}")
    return json.loads(raw) if raw else None

def cache_icp(tenant_id: int, icp: dict, ttl: int = 3600):
    r.setex(f"icp:{tenant_id}", ttl, json.dumps(icp))

def invalidate_icp(tenant_id: int):
    r.delete(f"icp:{tenant_id}")
```

### 1.3 Duplicate Lead Processing Race
**Risk: MEDIUM**
User rapidly clicks "Add & Process" twice. Two requests both insert the lead and fire the pipeline before either completes. Result: duplicate leads + wasted LLM tokens.

**Fix: Idempotency key + DB unique constraint**
```sql
ALTER TABLE leads ADD COLUMN idempotency_key VARCHAR(64) UNIQUE;
```
```python
import hashlib
key = hashlib.sha256(f"{tenant_id}:{company_name}:{website}".encode()).hexdigest()
existing = db.query(Lead).filter(Lead.idempotency_key == key).first()
if existing:
    return existing  # return existing instead of creating duplicate
```

---

## 2. MULTI-TENANT DATA LEAKAGE

### 2.1 No Tenant Isolation in Similarity Search
**Risk: CRITICAL**
```python
# SimilarityService filters by tenant_id — CORRECT
items = db.query(KnowledgeBase).filter(KnowledgeBase.tenant_id == tenant_id)
```
This is correct but **relies on every caller passing the right tenant_id**. There is no middleware-level enforcement. A malformed request with `tenant_id=1` from a different authenticated user can read tenant 1's data.

**Fix: Tenant extracted from JWT, never from request body**
```python
# middleware/auth.py
async def get_current_tenant(token: str = Depends(oauth2_scheme)) -> int:
    payload = jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    return payload["tenant_id"]  # authoritative source

# API endpoint
@router.get("/leads")
def get_leads(tenant_id: int = Depends(get_current_tenant), db=Depends(get_db)):
    ...  # tenant_id can't be spoofed
```

### 2.2 Embedding Crosstalk
**Risk: MEDIUM**
Knowledge base query already filters by `tenant_id`. But if `tenant_id` is missing from a row (NULL FK), those rows are excluded — silent data gap, not a security issue. Safe as-is.

---

## 3. LLM COST EXPLOSION RISKS

### 3.1 ICP Prompt Size
**Current:** Up to `{knowledge_text[:4000]}` chars sent per ICP call.
**At scale:** If a tenant adds 100 knowledge docs × 2000 chars = 200K chars total → 4000 char truncation is safe, but truncation strategy matters.

**Better: Summarise-then-ICP pipeline**
```python
# Step 1: embed all knowledge, cluster into 3-5 representative chunks
# Step 2: send only cluster centroids to ICP prompt (~800 tokens instead of 4000)
# Saves ~60% token cost on ICP extraction
```

### 3.2 Outreach on Every Reprocess
**Current:** Every call to `/leads/{id}/process` generates a new OutreachMessage row.
**At scale:** 1000 reprocesses = 1000 LLM calls = ~$5-15 wasted.

**Fix: fingerprint before generating**
```python
fingerprint = hashlib.sha256(
    f"{lead.description}:{icp_profile}:{scraped_content[:200]}".encode()
).hexdigest()
existing_msg = db.query(OutreachMessage).filter(
    OutreachMessage.lead_id == lead_id,
    OutreachMessage.content_fingerprint == fingerprint
).first()
if existing_msg:
    return  # skip LLM call, identical context
```

### 3.3 Token Usage Tracking
**Not implemented.** Cannot bill tenants without this.

**Required model:**
```python
class TokenUsage(Base):
    __tablename__ = "token_usage"
    id          = Column(Integer, primary_key=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"), nullable=True)
    agent_name  = Column(String(50))   # icp, qualifier, outreach
    model       = Column(String(100))  # openai/gpt-4o
    prompt_tokens    = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    total_tokens     = Column(Integer, default=0)
    cost_usd         = Column(Float, default=0.0)  # computed at insert
    created_at  = Column(DateTime, default=datetime.utcnow)
```

**Capture from OpenRouter response:**
```python
resp_json = resp.json()
usage = resp_json.get("usage", {})
TokenUsage(
    tenant_id=tenant_id,
    prompt_tokens=usage.get("prompt_tokens", 0),
    completion_tokens=usage.get("completion_tokens", 0),
    cost_usd=usage.get("prompt_tokens", 0) * 0.0000025  # GPT-4o pricing
)
```

---

## 4. SQLITE → POSTGRES MIGRATION BLOCKERS

| Blocker | Severity | Detail |
|---------|----------|--------|
| `JSON` column type | LOW | SQLAlchemy JSON is compatible, but pgvector would replace it for true ANN search |
| `check_same_thread` | RESOLVED | Engine factory already handles this |
| No Alembic | CRITICAL | `create_all` is idempotent but dumb — can't track version, can't rollback |
| SQLite-specific `ALTER TABLE` in migrate_db.py | MEDIUM | `ADD COLUMN` syntax differs in MSSQL |
| AUTOINCREMENT | LOW | SQLite uses it; Postgres uses SERIAL/IDENTITY — SQLAlchemy abstracts this |
| No connection pool config | HIGH | Default SQLite pool is StaticPool; Postgres needs QueuePool with pool_size=10 |

**Postgres engine config for production:**
```python
engine = create_engine(
    DATABASE_URL,
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,   # validate connections before use
    pool_recycle=3600,    # recycle connections every hour
    echo=False
)
```

---

## 5. BACKGROUND JOB SYSTEM COMPARISON

### Option A: FastAPI BackgroundTasks
```python
@router.post("/leads")
async def create_lead(bg: BackgroundTasks, ...):
    bg.add_task(run_pipeline, lead_id)
    return new_lead
```
- ✅ Zero dependencies
- ✅ Simple
- ❌ Runs in same process — worker crash = lost job
- ❌ No retry logic
- ❌ No job visibility / dashboard
- ❌ Blocks process capacity under load
- **Verdict: Dev/MVP only. Not production.**

### Option B: Celery + Redis
```python
@celery.task(bind=True, max_retries=3, default_retry_delay=60)
def process_lead_task(self, lead_id: int, tenant_id: int, tone: str):
    with SessionLocal() as db:
        try:
            orchestrator = LeadOrchestrator(db)
            lead = db.query(Lead).get(lead_id)
            orchestrator.run(lead, tone=tone)
        except Exception as exc:
            raise self.retry(exc=exc)
```
- ✅ Persistent job queue (survives crashes)
- ✅ Retry with exponential backoff
- ✅ Flower dashboard for monitoring
- ✅ Horizontal scaling (add workers without touching API)
- ✅ Priority queues (scrape queue, LLM queue, bulk queue)
- ❌ Redis dependency
- ❌ More ops overhead
- **Verdict: Production standard. Use this.**

### Option C: RQ (Redis Queue)
- Simpler than Celery, same Redis dep
- No complex configuration
- Less ecosystem / fewer features
- **Verdict: Good middle ground if Celery seems heavyweight.**

### Recommended Queue Architecture:
```
queues:
  - high:    scrape jobs (time-sensitive, user-triggered)
  - default: lead pipeline (async, background)
  - low:     bulk import, batch reprocess
  - dead:    failed jobs after 3 retries → alert + store for manual retry
```

---

## 6. ALEMBIC SETUP (Migration Strategy)

```bash
pip install alembic
alembic init alembic
```

`alembic/env.py`:
```python
from app.core.database import engine
from app.models.base import Base
# import all models to register them
from app.models import lead, knowledge, tenant, outreach, campaign, agent_run, scrape_result

target_metadata = Base.metadata
```

`alembic.ini`:
```ini
sqlalchemy.url = %(DATABASE_URL)s  # reads from env
```

**Workflow:**
```bash
alembic revision --autogenerate -m "add contact_email to leads"
alembic upgrade head      # apply
alembic downgrade -1      # rollback one version
alembic history           # audit trail
```

**CI/CD integration:**
```yaml
# github-actions
- name: Run DB migrations
  run: alembic upgrade head
  env:
    DATABASE_URL: ${{ secrets.DATABASE_URL }}
```

---

## 7. RATE LIMITING

**Use: `slowapi` (ASGI-native, Redis-backed)**
```python
pip install slowapi
```

```python
from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(
    key_func=get_current_tenant,  # per-tenant, not per-IP
    storage_uri=REDIS_URL          # shared across workers
)

@router.post("/leads")
@limiter.limit("20/minute")        # 20 lead creates per tenant per minute
@limiter.limit("500/day")          # 500 per day on free tier
async def create_lead(...): ...

@router.post("/leads/{id}/scrape")
@limiter.limit("10/minute")        # scraping is expensive
async def scrape_lead(...): ...
```

---

## 8. OBSERVABILITY STACK

### Logging
```python
import structlog
log = structlog.get_logger()

log.info("pipeline.started",
    lead_id=lead_id,
    tenant_id=tenant_id,
    company=company_name
)
log.info("pipeline.completed",
    lead_id=lead_id,
    qualification_score=score,
    duration_ms=elapsed,
    tokens_used=total_tokens
)
```
Ship logs to **Loki** (self-hosted) or **Datadog** / **CloudWatch**.

### Metrics (Prometheus + Grafana)
```python
from prometheus_client import Counter, Histogram, Gauge

leads_processed = Counter("leads_processed_total", ["tenant_id", "status"])
pipeline_duration = Histogram("pipeline_duration_seconds", ["agent"])
active_tenants = Gauge("active_tenants_total")

# Record in orchestrator
with pipeline_duration.labels(agent="full").time():
    state = orchestrator.run(lead)
leads_processed.labels(tenant_id=tenant_id, status=state["step_completed"]).inc()
```

### Tracing (OpenTelemetry)
```python
from opentelemetry import trace
tracer = trace.get_tracer(__name__)

with tracer.start_as_current_span("icp_agent") as span:
    span.set_attribute("tenant_id", tenant_id)
    span.set_attribute("cache_hit", bool(cached))
    state = icp_agent_node(state, db)
```
Export to **Jaeger** (self-hosted) or **AWS X-Ray**.

---

## 9. SYSTEM ARCHITECTURE DIAGRAM

```
┌─────────────────────────────────────────────────────────────────────┐
│                        CLIENT LAYER                                  │
│    Browser Dashboard (/dashboard)   ·   External API Consumers       │
└────────────────────────┬────────────────────────────────────────────┘
                         │ HTTPS
┌────────────────────────▼────────────────────────────────────────────┐
│                    GATEWAY LAYER                                      │
│         Nginx / AWS ALB · TLS Termination · Rate Limiting            │
└────────────────────────┬────────────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────────────┐
│                    API LAYER (FastAPI)                                │
│   Worker 1 ── Worker 2 ── Worker 3 ── Worker 4  (gunicorn -w 4)     │
│   Endpoints: /leads  /knowledge  /campaigns  /scrape  /outreach      │
│   Auth: JWT · Tenant isolation · Input validation · Rate limit       │
└──────┬───────────────────┬──────────────────────┬───────────────────┘
       │                   │                      │
       ▼                   ▼                      ▼
┌──────────┐    ┌─────────────────┐    ┌──────────────────────────────┐
│  SQLite  │    │     Redis       │    │      Celery Workers           │
│  (dev)   │    │  ICP Cache      │    │  Queue: high / default / low  │
│  or      │    │  Rate Limits    │    │  ┌──────────────────────────┐ │
│ Postgres │    │  Session Store  │    │  │  LangGraph Orchestrator  │ │
│  (prod)  │    │  Job Results    │    │  │  ┌──────┐ ┌──────────┐  │ │
└──────────┘    └─────────────────┘    │  │  │  ICP │→│ Qualify  │  │ │
                                       │  │  └──────┘ └────┬─────┘  │ │
                                       │  │               │         │ │
                                       │  │         ┌─────▼──────┐  │ │
                                       │  │         │  Outreach  │  │ │
                                       │  │         └────────────┘  │ │
                                       │  └──────────────────────────┘ │
                                       │                               │
                                       │  Playwright Workers (separate) │
                                       │  Scrape Queue → Chromium pool  │
                                       └───────────────────────────────┘
                                                      │
                                       ┌──────────────▼───────────────┐
                                       │    External Services          │
                                       │  OpenRouter LLM API           │
                                       │  sentence-transformers (local)│
                                       └──────────────────────────────┘
```

---

## 10. DEPLOYMENT BLUEPRINT

### Docker Compose (Dev/Staging)
```yaml
version: "3.9"
services:
  api:
    build: .
    command: uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4
    env_file: .env
    depends_on: [db, redis]
    ports: ["8000:8000"]

  worker:
    build: .
    command: celery -A app.celery_app worker -Q high,default,low -c 4
    env_file: .env
    depends_on: [db, redis]

  scraper-worker:
    build: .
    command: celery -A app.celery_app worker -Q scrape -c 2 --concurrency 2
    env_file: .env

  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_DB: ai_leads
      POSTGRES_USER: leads
      POSTGRES_PASSWORD: ${DB_PASSWORD}
    volumes: ["pgdata:/var/lib/postgresql/data"]

  redis:
    image: redis:7-alpine
    command: redis-server --maxmemory 512mb --maxmemory-policy allkeys-lru

  flower:
    image: mher/flower
    command: celery flower --broker=${REDIS_URL}
    ports: ["5555:5555"]

volumes:
  pgdata:
```

### AWS Production Blueprint
```
Route53 → ALB → ECS Fargate (API, 2-4 tasks, auto-scale on CPU)
                           ↓
              ECS Fargate (Celery workers, auto-scale on queue depth)
                           ↓
              RDS Postgres (Multi-AZ, db.t4g.medium)
              ElastiCache Redis (cache.t4g.micro, cluster mode)
              S3 (scraped HTML archival)
              CloudWatch (logs + metrics)
              X-Ray (tracing)
```

---

## 11. COST ESTIMATION (per 1,000 leads processed)

| Item | Unit Cost | Per 1000 Leads | Notes |
|------|-----------|----------------|-------|
| ICP extraction (LLM) | $0.005/call | $0.50 | Cached per tenant — 1 call per tenant, not per lead |
| Lead qualification (LLM) | $0.003/call | $3.00 | 1 call per lead |
| Outreach generation (LLM) | $0.005/call | $3.50 | ~70% qualify (score≥0.35) |
| Embedding (local) | $0 | $0 | sentence-transformers runs locally |
| Playwright scraping | compute | $0.20 | ~0.5 vCPU-sec per scrape × $0.04/vCPU-hr |
| DB storage | $0.115/GB/mo | $0.02 | ~1MB per 1000 leads |
| Redis | flat | $0.10 | amortised over volume |
| **Total** | | **~$7.32 / 1000 leads** | |

**Revenue target for margin:** Price at $0.05–0.10/lead → 85%+ gross margin above $0.05.

---

## 12. MVP → PRODUCTION → ENTERPRISE GAP ANALYSIS

| Dimension | MVP (Current) | Production-Ready | Enterprise-Ready |
|-----------|---------------|-----------------|-----------------|
| **Database** | SQLite, create_all | Postgres + Alembic migrations | Postgres Multi-AZ + read replicas |
| **Caching** | In-process dict | Redis + TTL per tenant | Redis Cluster, tiered cache (L1 local + L2 Redis) |
| **Job Queue** | asyncio.to_thread | Celery + Redis, 3 queues | Celery + SQS, dead-letter queue, job observability |
| **Auth** | None / tenant from request | JWT + tenant from token | SSO (SAML/OIDC), RBAC, API key management |
| **Rate Limiting** | None | slowapi + Redis (per-tenant) | Per-plan limits, burst allowance, quota dashboard |
| **Token Tracking** | None | token_usage table, per agent | Per-tenant billing dashboard, usage alerts, plan enforcement |
| **Scraping** | Single Playwright instance | Playwright pool (2 workers) | Distributed scraper fleet, proxy rotation, JS challenge handling |
| **Observability** | uvicorn logs to stdout | structlog + Prometheus + Grafana | OpenTelemetry + Jaeger tracing + PagerDuty alerts |
| **Migrations** | Manual migrate_db.py | Alembic, run in CI/CD | Alembic + blue-green deploy, zero-downtime migrations |
| **Multi-tenancy** | tenant_id in body (spoofable) | JWT-enforced tenant isolation | Row-level security in Postgres, schema-per-tenant option |
| **Embedding** | Local singleton | Local + async batch queue | GPU-accelerated embedding service (HuggingFace Inference Endpoints) |
| **ICP Pipeline** | Sync LLM call in request | Cached + async Celery | Versioned ICP snapshots, A/B ICP testing |
| **Outreach** | Single template | Tone variants (3) | Multi-language, A/B testing, deliverability scoring |
| **Horizontal Scale** | Single process | Gunicorn 4 workers | Kubernetes HPA, ECS Fargate auto-scale |
| **Cost Control** | None | Token tracking | Per-tenant LLM budget cap, fallback-to-local on overrun |
| **DR / Backup** | None | Daily RDS snapshots | Point-in-time recovery, cross-region replica |
| **Idempotency** | None (duplicate leads) | SHA-256 idempotency key on leads | Distributed idempotency with Redis lock |
| **Security** | No auth | HTTPS + JWT | WAF, secrets manager, audit log, GDPR data deletion |
| **SaaS Billing** | None | Usage-based (token_usage) | Stripe integration, plan enforcement, invoice generation |

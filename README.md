# AI-Powered Lead Intelligence & Outreach Automation Platform

> A production-grade, distributed AI SaaS platform designed to scale to 10,000+ concurrent multi-tenant users. It replaces generic mass-email blasts with hyper-personalized lead intelligence powered by LLM agents, RAG, Celery, and enterprise-grade safety layers including RLS, cost quotas, GDPR deletion, and event-driven webhooks.

---

## 🏗️ Architecture

```text
[ Frontend / Clients ]
       │ HTTP (JWT Auth / X-Tenant-ID)
       │
       ▼
[ FastAPI (API Gateway) ]
   ├── RLSMiddleware          (Extracts tenant context from headers → ContextVar)
   ├── BackpressureMiddleware (HTTP 503 on overload)
   ├── NotificationRouter     (Real-time event notifications)
   ├── CORS + Rate-Limiting
   │
   │ (Sync DB writes → Enqueue Jobs)
   ▼
[ Redis (Celery Broker & Result Backend) ]
       │
       │ Pulls Jobs
       ▼
[ Celery Worker Fleet ] (Parallel Swarm)
     ├── Embed Node             (Generates vectors & establishes RAG metrics)
     ├── ICP Agent              (Extracts Ideal Customer Profile)
     ├── Website Intel Agent    (Crawls site, extracts stack & intent signals)
     ├── Company Intel Service  (Multi-source research: LinkedIn, Playwright, Clearbit)
     ├── Decision Maker Engine  (Discovers & ranks top technical leaders via MCP)
     ├── Reasoning Graph        (Fuses signals into structured 6-point scorecard)
     ├── Memory Summarizer      (Condenses historical lead conversations)
     └── Outreach Agent         (Hyper-personalized email via dynamic prompt hooks)

[ APScheduler / Recovery ]
     ├── Follow-up Scheduler    (Automated multi-stage email chains)
     └── Recovery Loop          (Self-healing for stuck/failed tasks)

[ SQLite (Dev) / PostgreSQL + pgvector (Prod) ]
   ├── Strict Row-Level Security (tenant_id scoped via SQLAlchemy ORM events)
   ├── Encrypted Secrets (Fernet envelope encryption on Tenant secrets)
   └── Atomic Cost Ledger (balance / monthly_budget per tenant)
```

---

## 🚀 Key Production Features

### Security & Multi-Tenancy
- **Row-Level Security (RLS):** `ContextVar` middleware + `do_orm_execute` SQLAlchemy event hook automatically injects `tenant_id` on every SELECT. No query can accidentally cross tenant boundaries.
- **Encrypted Secrets at Rest:** Tenant OpenAI API keys and LinkedIn cookies are stored as Fernet-encrypted ciphertext via `SecurityManager` with transparent property get/set on the `Tenant` model.
- **Event-Driven Webhooks:** Tenants register webhook endpoints (`POST /webhooks`). Celery dispatches signed payloads asynchronously on events like `lead.enriched` and `campaign.completed`.

### Campaign & Memory
- **Saga-Based Campaign Orchestration:** Campaigns progress through explicit states (`QUEUED → ENRICHING → DRAFTING → SENDING → COMPLETED`) managed by `CampaignSaga` with row-locking to prevent race conditions.
- **Automated Follow-ups:** A centralized `FollowUpScheduler` (APScheduler) handles multi-day drip campaigns and automatically kills sequences when a lead replies.
- **Lead Conversation Memory:** All interactions (AI outreach, replies, LinkedIn DMs) are stored chronologically in `lead_conversations`. The `MemorySummarizer` agent condenses older history into summary bullets.

### Real-Time Notifications & CRM
- **Event Notification System:** Built-in table-driven notifications for system events (Campaign Activated, Lead Enriched, Quota Warnings).
- **CRM Synchronization:** One-way sync of qualified leads to **HubSpot**, **Salesforce**, and **Pipedrive** with idempotency checks.
- **Tenant Inbox:** API endpoints for fetching and marking notifications as read, enabling real-time dashboard alerts.

### Cost Controls & Observability
- **Pre-flight Token Budgeting:** `tiktoken` estimates cost *before* calling the provider. If it exceeds `Tenant.monthly_budget`, it raises `LLMQuotaExceeded`.
- **Atomic Balance Deduction:** Real-time cost tracking with `SELECT FOR UPDATE` to prevent concurrent overdrafts.
- **Usage Mirror API:** Detailed per-tenant breakdown of token usage, agent performance, and cost distribution (`GET /usage?tenant_id=...`).
- **Structured Observability:** Every log line carries `tenant_id`, `lead_id`, `agent_name`, and `correlation_id`.

---

## 🤖 Autonomous Lead Intelligence Engine

### Phase 1: Website Intelligence Agent
- Deep Playwright MCP crawl detecting company stack (React, AWS, etc.) and hiring velocity via intent signals.

### Phase 2: Company Intelligence Service
- Multi-source research "waterfall":
  1. **LinkedIn MCP** for rich structured firmographics.
  2. **Playwright** for scraping the public website for pain signals.
  3. **Clearbit/Crunchbase** (optional) for headcount and funding data.

### Phase 3: Decision Maker Discovery
- Ranked search for technical leadership (CTO, VP Eng). Formulas weight role priority, recent social activity, and company intent signals.

### Phase 4: Reasoning Graph & Scorecard
- Fuses all signals into a structured 6-point `scorecard` (0-100) with LLM-backed reasoning summaries and confidence probabilities.

### Phase 5: Multi-Modal Knowledge Hub
- Recursive chunking (800 tokens) for PDF, DOCX, CSV, and HTML.
- **MMR Diversity Reranking:** Ensures RAG results are diverse and relevant using seeded deterministic randomness.

---

## ⚡ Quick Start (Local Development)

### 1. Requirements
- Python 3.11+
- Redis (running locally on port 6379)
- Playwright (`python -m playwright install chromium`)

### 2. Configure `.env`
```env
DATABASE_URL=sqlite:///./ai_lead.db
REDIS_URL=redis://localhost:6379/0
OPENROUTER_API_KEY=your_key
AUTH_MODE=dev
```

### 3. Start the Platform
```powershell
# One-command startup (starts FastAPI + Celery + Scheduler)
.\start.ps1
```

### 4. Entry Points
- **Dashboard UI:** `http://localhost:8000/dashboard`
- **Swagger Docs:** `http://localhost:8000/docs`
- **Health Check:** `http://localhost:8000/health`

---

## 🛣️ Core API Endpoints

### Leads
| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/leads` | Submit a lead for processing (returns Job ID) |
| `GET` | `/leads?tenant_id=X` | List leads (paginated) |
| `GET` | `/leads/jobs/{job_id}` | Poll Celery job status |
| `GET` | `/leads/{id}/intelligence` | Get structured 6-point scorecard |
| `POST` | `/leads/{id}/process` | Manually (re)run the orchestrator |
| `POST` | `/leads/{id}/mark-sent` | Mark outreach as sent + schedule Follow-up |
| `POST` | `/leads/{id}/mark-replied` | Stop follow-up sequence |

### Campaigns
| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/campaigns` | Create a campaign |
| `PUT`  | `/campaigns/{id}` | Update settings (template, rules, limit) |
| `POST` | `/campaigns/{id}/activate` | Activate Campaign Saga |
| `POST` | `/campaigns/{id}/pause` | Pause Campaign Saga |

### Knowledge / Ingestion
| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/ingest/file` | Upload PDF/DOCX/CSV/TXT |
| `POST` | `/ingest/crawl` | Crawl a URL into knowledge base |
| `GET`  | `/ingest/status` | List all ingested sources for a tenant |
| `DELETE`| `/ingest/source` | Purge a specific source |

### Notifications & Usage
| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET`  | `/notifications` | Recent tenant alerts |
| `PATCH`| `/notifications/{id}/read` | Mark alert as read |
| `GET`  | `/usage?tenant_id=X` | Cost/Token usage breakdown |
| `GET`  | `/metrics` | Global system health & metrics |

---

## 📂 Project Structure

```text
app/
├── agents/               # LLM Agent Swarm (ICP, Website, Graph, Outreach)
├── api/                  # FastAPI Routers (Lead, Campaign, Notification, Ingest)
├── core/                 # Shared Infrastructure (RLS, Database, Security, Resilience)
├── db/                   # Session Management
├── domain/orchestration/ # Campaign Saga & State Machines
├── models/               # SQLAlchemy Models (Tenant, Lead, Campaign, Notification, etc.)
├── repositories/         # Data Access Layer (FollowUp, Outreach)
├── schemas/              # Pydantic Schemas
├── services/             # Business Logic
│   ├── company/          # Multi-source company research (LinkedIn, Playwright, Clearbit)
│   ├── crm/              # CRM Sync Service (HubSpot, Salesforce, Pipedrive)
│   ├── email/            # Email Dispatch Service
│   ├── ingestion/        # File & Web Ingestion
│   ├── linkedin/         # LinkedIn MCP Integration
│   ├── outreach/         # Prompt Building & Email Dispatch
│   └── followup_scheduler.py # APScheduler background worker
├── workers/              # Celery Tasks (Agent Swarm & Webhooks)
└── main.py              # FastAPI Application Entry
```

---

## ⚙️ K8s Scaling & Resilience

The platform uses **KEDA** for autoscaling based on Redis queue depth and **SystemLoadTracker** for backpressure.
- **Circuit Breakers:** Per-tenant isolation; failures in one tenant don't affect others.
- **Recovery Scheduler:** Automatically handles worker restarts by identifying and resetting "stuck" leads.
- **Alembic Migrations:** Production-safe schema changes with multi-dialect support.

---

## 🔒 Security & Compliance

- **GDPR Deletion:** `DELETE /gdpr/forget/{email}` cascades through all tables (embeddings, conversations, intel).
- **HMAC Signatures:** Outbound webhooks are signed with a per-tenant secret.
- **Symmetric Encryption:** All API keys and LinkedIn cookies are Fernet-encrypted at rest.

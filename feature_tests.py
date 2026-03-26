"""
feature_tests.py — Comprehensive Feature Test Suite
====================================================
Tests every feature of the AI Lead Intelligence Platform:

  Group A: System & Health
    A1  GET /           → root info
    A2  GET /health     → DB connectivity
    A3  GET /metrics    → all sub-metrics present
    A4  GET /dashboard  → frontend served

  Group B: Tenants
    B1  POST /tenants   → create tenant
    B2  GET  /tenants   → list includes new tenant
    B3  POST /tenants   → duplicate name allowed (multi-tenant)

  Group C: Knowledge Base
    C1  POST /knowledge     → add document, embedding generated
    C2  GET  /knowledge     → list for tenant
    C3  POST /knowledge/search → semantic search returns ranked results
    C4  GET  /usage         → cost tracking starts at zero for new tenant
    C5  DELETE /knowledge/{id} → delete, ICP cache busted

  Group D: Leads — CRUD
    D1  POST /leads     → create lead, status=processing
    D2  GET  /leads     → list for tenant, lead present
    D3  GET  /leads/{id} → single lead fetch
    D4  POST /leads     → idempotency: same company returns existing
    D5  GET  /leads?status=qualified → status filter works
    D6  GET  /leads?limit=1 → pagination
    D7  DELETE /leads/{id} → delete lead

  Group E: AI Pipeline (end-to-end, ~10-15s, needs LLM)
    E1  Pipeline completes: status moves processing→qualified/disqualified
    E2  Similarity score populated (0.0-1.0)
    E3  Qualification score populated
    E4  Qualification reason populated
    E5  Outreach generated for qualified leads (outreach_status=drafted)
    E6  GET /leads/{id}/outreach → at least 1 message with subject+body
    E7  GET /usage → LLM cost tracked after pipeline

  Group F: Leads — Actions
    F1  POST /leads/{id}/process → reprocess works, returns scores
    F2  POST /leads/{id}/scrape  → scrape endpoint (404 or success)

  Group G: Campaigns
    G1  POST /campaigns      → create campaign
    G2  GET  /campaigns      → list for tenant
    G3  GET  /campaigns/{id} → single fetch
    G4  PUT  /campaigns/{id} → update status
    G5  DELETE /campaigns/{id} → delete

  Group H: Resilience
    H1  Backpressure exempt: /health always 200
    H2  Backpressure exempt: /metrics always 200
    H3  Bad tenant ID → leads list returns empty (not 500)
    H4  Missing required field → 422 validation error
    H5  Unknown endpoint → 404

Run with: .venv\\Scripts\\python feature_tests.py
Requires: server running at http://localhost:8000
"""
import sys
import time
import httpx

BASE = "http://localhost:8000"
TIMEOUT = 90  # seconds to wait for pipeline to complete

# ── Colour helpers ────────────────────────────────────────────────────────────
GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
RESET  = "\033[0m"

passed = 0
failed = 0
skipped = 0
_results = []


def _label(code: str, name: str) -> str:
    return f"{CYAN}{BOLD}{code}{RESET} {name}"


def ok(code, name, detail=""):
    global passed
    passed += 1
    detail_str = f" {DIM}({detail}){RESET}" if detail else ""
    print(f"  {GREEN}PASS{RESET} {_label(code, name)}{detail_str}")
    _results.append(("PASS", code, name, detail))


def fail(code, name, reason=""):
    global failed
    failed += 1
    print(f"  {RED}FAIL{RESET} {_label(code, name)}  {RED}{reason}{RESET}")
    _results.append(("FAIL", code, name, reason))


def skip(code, name, reason=""):
    global skipped
    skipped += 1
    print(f"  {YELLOW}SKIP{RESET} {_label(code, name)}  {DIM}{reason}{RESET}")
    _results.append(("SKIP", code, name, reason))


def section(title: str):
    print(f"\n{BOLD}{CYAN}{'─'*55}{RESET}")
    print(f"{BOLD}  {title}{RESET}")
    print(f"{BOLD}{CYAN}{'─'*55}{RESET}")


def check(code, name, condition: bool, detail="", reason=""):
    if condition:
        ok(code, name, detail)
    else:
        fail(code, name, reason or f"condition was False: {detail!r}")


# ── HTTP client ───────────────────────────────────────────────────────────────
c = httpx.Client(base_url=BASE, timeout=120)  # 120s handles cold-start model load

# ── State shared across tests ─────────────────────────────────────────────────
tid = None          # tenant_id
kb_id1 = None       # first knowledge entry id
kb_id2 = None       # second knowledge entry id
lead_id = None      # pipeline test lead
lead_del_id = None  # lead for delete test
camp_id = None      # campaign id


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP A — SYSTEM & HEALTH
# ══════════════════════════════════════════════════════════════════════════════
section("Group A — System & Health")

try:
    r = c.get("/")
    data = r.json()
    check("A1", "GET /  →  root info", r.status_code == 200,
          detail=data.get("message"),
          reason=f"status={r.status_code}")
    check("A1b", "Root has version field", "version" in data,
          detail=data.get("version"))
    check("A1c", "Root has docs field", data.get("docs") == "/docs")
except Exception as e:
    fail("A1", "GET /  →  root info", str(e))

try:
    r = c.get("/health")
    data = r.json()
    check("A2", "GET /health  →  200 + status ok", r.status_code == 200,
          detail=f"db={data.get('database')}",
          reason=f"status={r.status_code} body={data}")
    check("A2b", "Health has pipeline key", "pipeline" in data)
    check("A2c", "Health has load key", "load" in data)
    check("A2d", "Health database=connected", data.get("database") == "connected",
          reason=f"got '{data.get('database')}'")
except Exception as e:
    fail("A2", "GET /health", str(e))

try:
    r = c.get("/metrics")
    data = r.json()
    check("A3", "GET /metrics  →  200", r.status_code == 200)
    for key in ["pipeline", "load", "llm", "scraper", "icp_cache", "circuit_breakers"]:
        check(f"A3.{key}", f"Metrics has '{key}' key", key in data)
except Exception as e:
    fail("A3", "GET /metrics", str(e))

try:
    r = c.get("/dashboard")
    check("A4", "GET /dashboard  →  HTML served",
          r.status_code == 200 and "text/html" in r.headers.get("content-type", ""),
          detail=f"content-type={r.headers.get('content-type')}",
          reason=f"status={r.status_code}")
except Exception as e:
    fail("A4", "GET /dashboard", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP B — TENANTS
# ══════════════════════════════════════════════════════════════════════════════
section("Group B — Tenants")

TENANT_NAME = f"FeatureTest-{int(time.time())}"

try:
    r = c.post(f"/tenants?name={TENANT_NAME}")
    data = r.json()
    check("B1", "POST /tenants  →  create tenant", r.status_code == 200,
          detail=f"id={data.get('tenant_id')} name={data.get('name')}",
          reason=f"status={r.status_code} body={data}")
    if r.status_code == 200:
        tid = data["tenant_id"]
except Exception as e:
    fail("B1", "POST /tenants", str(e))

try:
    r = c.get("/tenants")
    tenants = r.json()
    check("B2", "GET /tenants  →  list includes new tenant",
          r.status_code == 200 and any(t["id"] == tid for t in tenants),
          detail=f"{len(tenants)} tenants total",
          reason="tenant not found in list")
except Exception as e:
    fail("B2", "GET /tenants", str(e))

try:
    r = c.post(f"/tenants?name={TENANT_NAME}-2")
    check("B3", "POST /tenants  →  second tenant with similar name allowed",
          r.status_code == 200,
          detail=f"id={r.json().get('tenant_id')}")
except Exception as e:
    fail("B3", "POST /tenants duplicate", str(e))

try:
    r = c.post("/tenants?name=")
    check("B4", "POST /tenants empty name  →  422 validation",
          r.status_code == 422,
          reason=f"expected 422, got {r.status_code}")
except Exception as e:
    fail("B4", "POST /tenants empty name", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP C — KNOWLEDGE BASE
# ══════════════════════════════════════════════════════════════════════════════
section("Group C — Knowledge Base")

if tid is None:
    skip("C1-C5", "Knowledge Base tests", "no tenant_id from B1")
else:
    try:
        r = c.post("/knowledge", json={
            "title": "Our SaaS Product",
            "content": (
                "We build AI-powered B2B sales automation for SaaS companies. "
                "Our platform qualifies leads, personalises outreach using LLMs, "
                "and integrates with CRMs. Target clients: 50-500 employee B2B SaaS companies "
                "struggling with manual lead qualification and low cold-email response rates."
            ),
            "tenant_id": tid,
        })
        data = r.json()
        check("C1", "POST /knowledge  →  add document + embed",
              r.status_code == 200 and "id" in data,
              detail=f"id={data.get('id')} msg={data.get('message')}",
              reason=f"status={r.status_code} body={data}")
        if r.status_code == 200:
            kb_id1 = data["id"]
    except Exception as e:
        fail("C1", "POST /knowledge", str(e))

    try:
        r = c.post("/knowledge", json={
            "title": "Case Study: FinTech Client",
            "content": (
                "Helped a 200-person FinTech company increase outbound demo bookings by 40% "
                "using our AI lead scoring. Their SDRs were spending 6hrs/day on manual research. "
                "Our ICP extraction reduced that to 30 minutes by automating account qualification."
            ),
            "tenant_id": tid,
        })
        data = r.json()
        check("C1b", "POST /knowledge  →  second document added",
              r.status_code == 200,
              detail=f"id={data.get('id')}")
        if r.status_code == 200:
            kb_id2 = data["id"]
    except Exception as e:
        fail("C1b", "POST /knowledge (2nd)", str(e))

    try:
        r = c.get(f"/knowledge?tenant_id={tid}")
        items = r.json()
        check("C2", "GET /knowledge  →  list for tenant",
              r.status_code == 200 and len(items) >= 2,
              detail=f"{len(items)} items",
              reason=f"expected ≥2, got {len(items)}")
    except Exception as e:
        fail("C2", "GET /knowledge", str(e))

    try:
        r = c.post(f"/knowledge/search?query=B2B+SaaS+lead+qualification&tenant_id={tid}")
        results = r.json()
        check("C3", "POST /knowledge/search  →  semantic search returns results",
              r.status_code == 200 and len(results) > 0,
              detail=f"{len(results)} results, top score={results[0].get('similarity_score') if results else 'N/A'}",
              reason=f"status={r.status_code} count={len(results)}")
        if results:
            check("C3b", "Search result has similarity_score",
                  "similarity_score" in results[0],
                  detail=str(results[0].get("similarity_score")))
            check("C3c", "Search result has title",
                  "title" in results[0])
    except Exception as e:
        fail("C3", "POST /knowledge/search", str(e))

    try:
        r = c.get(f"/usage?tenant_id={tid}")
        data = r.json()
        check("C4", "GET /usage  →  cost tracking structure",
              r.status_code == 200 and "total_cost_usd" in data,
              detail=f"total=${data.get('total_cost_usd')}",
              reason=f"status={r.status_code}")
        check("C4b", "Usage has by_agent list",
              "by_agent" in data)
    except Exception as e:
        fail("C4", "GET /usage", str(e))

    try:
        r = c.post("/knowledge", json={"title": "", "content": "test", "tenant_id": tid})
        check("C5a", "POST /knowledge empty title  →  422",
              r.status_code == 422,
              reason=f"expected 422, got {r.status_code}")
    except Exception as e:
        fail("C5a", "POST /knowledge validation", str(e))

    if kb_id2:
        try:
            r = c.delete(f"/knowledge/{kb_id2}")
            check("C5b", "DELETE /knowledge/{id}  →  delete document",
                  r.status_code == 200,
                  detail=str(r.json()),
                  reason=f"status={r.status_code}")
            # Verify it's gone
            r2 = c.get(f"/knowledge?tenant_id={tid}")
            remaining = [k for k in r2.json() if k["id"] == kb_id2]
            check("C5c", "Deleted document no longer in list",
                  len(remaining) == 0,
                  reason="document still found after delete")
        except Exception as e:
            fail("C5b", "DELETE /knowledge", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP D — LEADS (CRUD)
# ══════════════════════════════════════════════════════════════════════════════
section("Group D — Leads (CRUD)")

if tid is None:
    skip("D1-D7", "Lead CRUD tests", "no tenant_id from B1")
else:
    # Create main pipeline test lead
    try:
        r = c.post("/leads", json={
            "company_name": "AlphaStream SaaS",
            "website": "https://example.com",
            "industry": "B2B SaaS",
            "description": (
                "AlphaStream builds revenue intelligence software for B2B SaaS companies. "
                "They automate CRM hygiene and pipeline forecasting for 100-800 employee companies."
            ),
            "contact_email": "cto@alphastream.io",
            "tenant_id": tid,
        })
        data = r.json()
        check("D1", "POST /leads  →  create lead, status=processing",
              r.status_code == 200 and data.get("status") == "processing",
              detail=f"id={data.get('id')} status={data.get('status')}",
              reason=f"status={r.status_code} lead_status={data.get('status')}")
        if r.status_code == 200:
            lead_id = data["id"]
    except Exception as e:
        fail("D1", "POST /leads", str(e))

    # Create a second lead for delete test
    try:
        r = c.post("/leads", json={
            "company_name": "DeleteMe Corp",
            "industry": "Testing",
            "description": "Temporary lead for delete test.",
            "tenant_id": tid,
        })
        if r.status_code == 200:
            lead_del_id = r.json()["id"]
    except Exception:
        pass

    try:
        r = c.get(f"/leads?tenant_id={tid}")
        leads = r.json()
        found = any(l["id"] == lead_id for l in leads)
        check("D2", "GET /leads  →  list for tenant contains new lead",
              r.status_code == 200 and found,
              detail=f"{len(leads)} leads total",
              reason="lead not found in list")
    except Exception as e:
        fail("D2", "GET /leads", str(e))

    try:
        if lead_id:
            r = c.get(f"/leads/{lead_id}")
            data = r.json()
            check("D3", "GET /leads/{id}  →  single lead fetch",
                  r.status_code == 200 and data.get("id") == lead_id,
                  detail=f"company={data.get('company_name')}")
    except Exception as e:
        fail("D3", "GET /leads/{id}", str(e))

    try:
        # Same company_name + tenant_id should return the existing lead
        r = c.post("/leads", json={
            "company_name": "AlphaStream SaaS",
            "industry": "B2B SaaS",
            "tenant_id": tid,
        })
        data = r.json()
        check("D4", "POST /leads  →  idempotency returns existing lead",
              r.status_code == 200 and data.get("id") == lead_id,
              detail=f"returned id={data.get('id')} expected={lead_id}",
              reason=f"returned id={data.get('id')} expected={lead_id}")
    except Exception as e:
        fail("D4", "POST /leads idempotency", str(e))

    try:
        r = c.get(f"/leads?tenant_id={tid}&status=processing")
        check("D5", "GET /leads?status=filter  →  works",
              r.status_code == 200 and isinstance(r.json(), list),
              detail=f"{len(r.json())} processing leads")
    except Exception as e:
        fail("D5", "GET /leads?status=processing", str(e))

    try:
        r = c.get(f"/leads?tenant_id={tid}&limit=1&offset=0")
        leads = r.json()
        check("D6", "GET /leads?limit=1  →  pagination works",
              r.status_code == 200 and len(leads) <= 1,
              detail=f"returned {len(leads)} leads")
    except Exception as e:
        fail("D6", "GET /leads?limit=1", str(e))

    try:
        r = c.post("/leads", json={"company_name": "", "tenant_id": tid})
        check("D6b", "POST /leads empty company_name  →  422",
              r.status_code == 422,
              reason=f"expected 422, got {r.status_code}")
    except Exception as e:
        fail("D6b", "POST /leads validation", str(e))

    if lead_del_id:
        try:
            r = c.delete(f"/leads/{lead_del_id}")
            check("D7", "DELETE /leads/{id}  →  lead deleted",
                  r.status_code == 200,
                  detail=str(r.json()))
            r2 = c.get(f"/leads/{lead_del_id}")
            check("D7b", "Deleted lead returns 404",
                  r2.status_code == 404,
                  reason=f"expected 404, got {r2.status_code}")
        except Exception as e:
            fail("D7", "DELETE /leads/{id}", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP E — AI PIPELINE (end-to-end)
# ══════════════════════════════════════════════════════════════════════════════
section("Group E — AI Pipeline (end-to-end, please wait…)")

if lead_id is None:
    skip("E1-E7", "AI Pipeline tests", "no lead_id from D1")
else:
    print(f"  {DIM}Polling every 3s up to {TIMEOUT}s for pipeline completion…{RESET}")
    final_lead = None
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        try:
            r = c.get(f"/leads/{lead_id}")
            ld = r.json()
            status = ld.get("status")
            elapsed = int(TIMEOUT - (deadline - time.time()))
            print(f"    {DIM}[{elapsed:>3}s] status={status} qual={ld.get('qualification_score')}{RESET}")
            if status not in ("processing", "new"):
                final_lead = ld
                break
        except Exception:
            pass

    if final_lead is None:
        fail("E1", "Pipeline completes within timeout", f"still processing after {TIMEOUT}s")
        for code in ["E2","E3","E4","E5","E6","E7"]:
            skip(code, f"Pipeline sub-test {code}", "pipeline did not complete")
    else:
        check("E1", "Pipeline completed  →  status not 'processing'",
              final_lead.get("status") in ("qualified", "disqualified"),
              detail=f"status={final_lead.get('status')}",
              reason=f"unexpected status: {final_lead.get('status')}")

        sim = final_lead.get("similarity_score")
        check("E2", "Similarity score populated (0.0–1.0)",
              sim is not None and 0.0 <= sim <= 1.0,
              detail=f"similarity={sim}",
              reason=f"got {sim!r}")

        qual = final_lead.get("qualification_score")
        check("E3", "Qualification score populated (0.0–1.0)",
              qual is not None and 0.0 <= qual <= 1.0,
              detail=f"qual={qual}",
              reason=f"got {qual!r}")

        reason_text = final_lead.get("qualification_reason")
        check("E4", "Qualification reason is a non-empty string",
              isinstance(reason_text, str) and len(reason_text) > 10,
              detail=f"{str(reason_text)[:60]}…",
              reason=f"got {reason_text!r}")

        if final_lead.get("status") == "qualified":
            check("E5", "Qualified lead has outreach_status=drafted",
                  final_lead.get("outreach_status") == "drafted",
                  detail=f"outreach_status={final_lead.get('outreach_status')}",
                  reason=f"got '{final_lead.get('outreach_status')}'")

            try:
                r = c.get(f"/leads/{lead_id}/outreach")
                msgs = r.json()
                check("E6", "GET /outreach  →  at least 1 message",
                      r.status_code == 200 and len(msgs) >= 1,
                      detail=f"{len(msgs)} message(s)",
                      reason=f"status={r.status_code} count={len(msgs)}")
                if msgs:
                    m = msgs[0]
                    check("E6b", "Outreach message has subject",
                          bool(m.get("subject")),
                          detail=m.get("subject"))
                    check("E6c", "Outreach message has body (>50 chars)",
                          isinstance(m.get("body"), str) and len(m["body"]) > 50,
                          detail=f"{len(m.get('body',''))} chars")
                    check("E6d", "Outreach message has tone",
                          bool(m.get("tone")))
            except Exception as e:
                fail("E6", "GET /outreach", str(e))
        else:
            skip("E5", "Outreach check", "lead was disqualified (score<0.35)")
            skip("E6", "GET /outreach", "lead was disqualified")

        try:
            r = c.get(f"/usage?tenant_id={tid}")
            data = r.json()
            cost = data.get("total_cost_usd", 0)
            agents = [a["agent"] for a in data.get("by_agent", [])]
            check("E7", "GET /usage  →  LLM cost tracked after pipeline",
                  cost > 0 and len(agents) >= 1,
                  detail=f"total=${cost:.6f} agents={agents}",
                  reason=f"cost={cost} agents={agents}")
        except Exception as e:
            fail("E7", "GET /usage after pipeline", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP F — LEAD ACTIONS
# ══════════════════════════════════════════════════════════════════════════════
section("Group F — Lead Actions")

if lead_id is None:
    skip("F1-F2", "Lead Action tests", "no lead_id from D1")
else:
    try:
        r = c.post(f"/leads/{lead_id}/process?tone=casual", timeout=130)
        data = r.json()
        check("F1", "POST /leads/{id}/process  →  reprocess returns scores",
              r.status_code == 200 and "qualification_score" in data,
              detail=f"qual={data.get('qualification_score')} errors={data.get('errors',[])}",
              reason=f"status={r.status_code} body={data}")
        check("F1b", "Reprocess returns similarity_score",
              "similarity_score" in data,
              detail=str(data.get("similarity_score")))
    except Exception as e:
        fail("F1", "POST /leads/{id}/process", str(e))

    try:
        r = c.post(f"/leads/999999/scrape")
        check("F2", "POST /leads/999999/scrape  →  404 for missing lead",
              r.status_code == 404,
              reason=f"expected 404, got {r.status_code}")
    except Exception as e:
        fail("F2", "POST /leads/999999/scrape → 404", str(e))

    try:
        r = c.get(f"/leads/{lead_id}/outreach")
        check("F3", "GET /leads/{id}/outreach  →  200 list",
              r.status_code == 200 and isinstance(r.json(), list),
              detail=f"{len(r.json())} messages")
    except Exception as e:
        fail("F3", "GET /leads/{id}/outreach", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP G — CAMPAIGNS
# ══════════════════════════════════════════════════════════════════════════════
section("Group G — Campaigns")

if tid is None:
    skip("G1-G5", "Campaign tests", "no tenant_id from B1")
else:
    try:
        r = c.post("/campaigns", json={"name": "Q1 SaaS Outreach 2026", "tenant_id": tid})
        data = r.json()
        check("G1", "POST /campaigns  →  create campaign",
              r.status_code == 200 and "id" in data,
              detail=f"id={data.get('id')} name={data.get('name')}",
              reason=f"status={r.status_code}")
        if r.status_code == 200:
            camp_id = data["id"]
    except Exception as e:
        fail("G1", "POST /campaigns", str(e))

    try:
        r = c.get(f"/campaigns?tenant_id={tid}")
        camps = r.json()
        check("G2", "GET /campaigns  →  list for tenant",
              r.status_code == 200 and any(c2["id"] == camp_id for c2 in camps),
              detail=f"{len(camps)} campaigns",
              reason="campaign not found in list")
    except Exception as e:
        fail("G2", "GET /campaigns", str(e))

    if camp_id:
        try:
            r = c.get(f"/campaigns/{camp_id}")
            data = r.json()
            check("G3", "GET /campaigns/{id}  →  single fetch",
                  r.status_code == 200 and data.get("id") == camp_id,
                  detail=f"name={data.get('name')} status={data.get('status')}")
        except Exception as e:
            fail("G3", "GET /campaigns/{id}", str(e))

        try:
            r = c.put(f"/campaigns/{camp_id}", json={"status": "active"})
            data = r.json()
            check("G4", "PUT /campaigns/{id}  →  update status to active",
                  r.status_code == 200 and data.get("status") == "active",
                  detail=f"status={data.get('status')}",
                  reason=f"status={r.status_code} body_status={data.get('status')}")
        except Exception as e:
            fail("G4", "PUT /campaigns/{id}", str(e))

        try:
            r = c.put(f"/campaigns/{camp_id}", json={"name": "Q1 Updated"})
            data = r.json()
            check("G4b", "PUT /campaigns/{id}  →  update name",
                  r.status_code == 200 and data.get("name") == "Q1 Updated",
                  detail=f"name={data.get('name')}")
        except Exception as e:
            fail("G4b", "PUT /campaigns name update", str(e))

        try:
            r = c.delete(f"/campaigns/{camp_id}")
            check("G5", "DELETE /campaigns/{id}  →  deleted",
                  r.status_code == 200,
                  detail=str(r.json()))
            r2 = c.get(f"/campaigns/{camp_id}")
            check("G5b", "Deleted campaign returns 404",
                  r2.status_code == 404,
                  reason=f"expected 404, got {r2.status_code}")
        except Exception as e:
            fail("G5", "DELETE /campaigns/{id}", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  GROUP H — RESILIENCE & EDGE CASES
# ══════════════════════════════════════════════════════════════════════════════
section("Group H — Resilience & Edge Cases")

try:
    r = c.get("/health")
    check("H1", "/health always 200 (backpressure exempt)",
          r.status_code == 200,
          reason=f"got {r.status_code}")
except Exception as e:
    fail("H1", "/health backpressure exempt", str(e))

try:
    r = c.get("/metrics")
    check("H2", "/metrics always 200 (backpressure exempt)",
          r.status_code == 200,
          reason=f"got {r.status_code}")
except Exception as e:
    fail("H2", "/metrics backpressure exempt", str(e))

try:
    r = c.get("/leads?tenant_id=999999999")
    data = r.json()
    check("H3", "GET /leads bad tenant_id  →  200 empty list (not 500)",
          r.status_code == 200 and data == [],
          detail=f"status={r.status_code} body={data}",
          reason=f"status={r.status_code}")
except Exception as e:
    fail("H3", "GET /leads bad tenant_id", str(e))

try:
    r = c.post("/leads", json={"tenant_id": 1})  # missing company_name
    check("H4", "POST /leads missing required field  →  422",
          r.status_code == 422,
          reason=f"expected 422, got {r.status_code}")
except Exception as e:
    fail("H4", "POST /leads missing field → 422", str(e))

try:
    r = c.get("/this-endpoint-does-not-exist")
    check("H5", "Unknown endpoint  →  404",
          r.status_code == 404,
          reason=f"expected 404, got {r.status_code}")
except Exception as e:
    fail("H5", "Unknown endpoint → 404", str(e))

try:
    r = c.get("/leads/999999999")
    check("H6", "GET /leads/unknown-id  →  404",
          r.status_code == 404,
          reason=f"expected 404, got {r.status_code}")
except Exception as e:
    fail("H6", "GET /leads/unknown-id → 404", str(e))

try:
    r = c.get("/campaigns/999999999")
    check("H7", "GET /campaigns/unknown-id  →  404",
          r.status_code == 404,
          reason=f"expected 404, got {r.status_code}")
except Exception as e:
    fail("H7", "GET /campaigns/unknown-id → 404", str(e))

try:
    r = c.post("/knowledge", json={
        "title": "Valid", "content": "Valid content", "tenant_id": 999999999
    })
    check("H8", "POST /knowledge bad tenant_id  →  404",
          r.status_code == 404,
          reason=f"expected 404, got {r.status_code}")
except Exception as e:
    fail("H8", "POST /knowledge bad tenant → 404", str(e))


# ══════════════════════════════════════════════════════════════════════════════
#  FINAL SUMMARY
# ══════════════════════════════════════════════════════════════════════════════
total = passed + failed + skipped
print(f"\n{BOLD}{'═'*55}{RESET}")
print(f"{BOLD}  RESULTS{RESET}")
print(f"{BOLD}{'═'*55}{RESET}")
print(f"  {GREEN}PASSED{RESET}  {BOLD}{passed:>3}{RESET}")
print(f"  {RED}FAILED{RESET}  {BOLD}{failed:>3}{RESET}")
print(f"  {YELLOW}SKIPPED{RESET} {BOLD}{skipped:>3}{RESET}")
print(f"  {'─'*20}")
print(f"  TOTAL   {BOLD}{total:>3}{RESET}")
print(f"{BOLD}{'═'*55}{RESET}")

if failed:
    print(f"\n{RED}{BOLD}Failed tests:{RESET}")
    for status, code, name, detail in _results:
        if status == "FAIL":
            print(f"  {RED}✗ {code} — {name}{RESET}")
            if detail:
                print(f"      {DIM}{detail}{RESET}")

score_pct = int(passed / max(passed + failed, 1) * 100)
if failed == 0:
    verdict = f"{GREEN}{BOLD}ALL TESTS PASSED ✓{RESET}"
elif score_pct >= 80:
    verdict = f"{YELLOW}{BOLD}MOSTLY PASSING ({score_pct}%) — minor issues{RESET}"
else:
    verdict = f"{RED}{BOLD}ISSUES FOUND ({score_pct}%) — check failures above{RESET}"

print(f"\n  {verdict}\n")
sys.exit(0 if failed == 0 else 1)

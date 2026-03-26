"""
run_demo.py — Full end-to-end demo of AI Lead Intelligence Platform
====================================================================
Run with: .venv\Scripts\python run_demo.py
Requires the server to be running: uvicorn app.main:app --port 8000
"""
import httpx
import time
import json

BASE = "http://localhost:8000"
c = httpx.Client(base_url=BASE, timeout=60)

print("=" * 60)
print("  AI Lead Intelligence — Full E2E Walkthrough")
print("=" * 60)

# 1. Create Tenant
print("\n[1] Creating tenant...")
r = c.post("/tenants?name=Acme%20Corp")
print(f"    Status: {r.status_code}")
tenant = r.json()
print(f"    Tenant: {json.dumps(tenant, indent=2)}")
tid = tenant["tenant_id"]

# 2. Add Knowledge Base
print("\n[2] Adding knowledge base entries...")
r = c.post("/knowledge", json={
    "title": "Company Overview",
    "content": (
        "Acme Corp builds AI-powered sales automation tools for B2B SaaS "
        "companies. We specialize in lead qualification, outreach personalization, "
        "and pipeline optimization using machine learning and natural language processing."
    ),
    "tenant_id": tid,
})
print(f"    Entry 1: {r.status_code} — {r.json()}")

r = c.post("/knowledge", json={
    "title": "Ideal Customer",
    "content": (
        "Our ideal customers are B2B SaaS companies with 50-500 employees, "
        "selling into enterprise accounts. They struggle with manual lead "
        "qualification, low response rates on cold outreach, and lack of "
        "data-driven pipeline prioritization."
    ),
    "tenant_id": tid,
})
print(f"    Entry 2: {r.status_code} — {r.json()}")

# 3. Create a Lead (pipeline fires automatically)
print("\n[3] Creating lead (AI pipeline starts automatically in background)...")
r = c.post("/leads", json={
    "company_name": "TechFlow AI",
    "website": "https://example.com",
    "industry": "SaaS",
    "description": (
        "TechFlow AI provides enterprise workflow automation using generative AI. "
        "They serve mid-market companies with 200-1000 employees."
    ),
    "contact_email": "hello@techflow.ai",
    "tenant_id": tid,
})
print(f"    Status: {r.status_code}")
lead = r.json()
lead_id = lead["id"]
print(f"    Lead ID: {lead_id}")
print(f"    Initial Status: {lead.get('status')}")

# 4. Wait for pipeline to complete
print("\n[4] Waiting for AI pipeline (embed → ICP → qualify → outreach → save)...")
for i in range(30):
    time.sleep(2)
    r = c.get(f"/leads/{lead_id}")
    status = r.json().get("status")
    score = r.json().get("qualification_score")
    marker = "⏳" if status in ("processing", "new") else "✅"
    print(f"    {marker} [{i*2:>2}s] status={status}  qual_score={score}")
    if status not in ("processing", "new"):
        break

# 5. Get final lead state
print("\n[5] Final lead state:")
r = c.get(f"/leads/{lead_id}")
final = r.json()
for k in ["company_name", "status", "similarity_score", "qualification_score",
           "qualification_reason", "outreach_status"]:
    print(f"    {k}: {final.get(k)}")

# 6. Get outreach messages
print("\n[6] Generated outreach messages:")
r = c.get(f"/leads/{lead_id}/outreach")
msgs = r.json()
if msgs:
    for m in msgs:
        print(f"    Subject: {m.get('subject')}")
        body = (m.get("body") or "")[:400]
        print(f"    Body:\n      {body}...")
else:
    print("    (No outreach — lead may be disqualified or LLM unavailable)")

# 7. Check system metrics
print("\n[7] System metrics after pipeline run:")
r = c.get("/metrics")
m = r.json()
print(f"    Pipeline:    {m['pipeline']}")
print(f"    LLM calls:   {m['llm']}")
print(f"    ICP Cache:   {m['icp_cache']}")
print(f"    Scraper:     {m['scraper']}")
print(f"    Load:        {m['load']}")

# 8. Check token usage / cost
print("\n[8] Token usage & cost tracking:")
r = c.get(f"/usage?tenant_id={tid}")
usage = r.json()
print(f"    Total cost: ${usage.get('total_cost_usd', 0):.6f}")
for agent in usage.get("by_agent", []):
    print(f"      {agent['agent']}: {agent['calls']} calls, "
          f"{agent['tokens']} tokens, ${agent['cost_usd']:.6f}")

# 9. Health check
print("\n[9] System health:")
r = c.get("/health")
h = r.json()
print(f"    Overall: {h['status']}")
print(f"    Database: {h['database']}")
print(f"    Pipeline: {h['pipeline']}")

print("\n" + "=" * 60)
print("  E2E Demo Complete!")
print("=" * 60)

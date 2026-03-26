---
description: Auto Follow-Up Automation — operator workflow and system behaviour
---

# Auto Follow-Up Automation Workflow

## Overview

You trigger actions via API calls.
The system handles scheduling, LLM generation, and state transitions automatically.

---

## Phase 1 — Setup (one-time)

### Step 1: Install dependency + migrate DB

```powershell
d:\pp\ai-lead-intelligence\.venv\Scripts\python.exe -m pip install apscheduler
d:\pp\ai-lead-intelligence\.venv\Scripts\python.exe -m alembic upgrade head
```

**What it does:**
- Installs APScheduler (3.11.x)
- Adds 4 columns to `leads` table: `follow_up_count`, `last_outreach_sent_at`, `replied_at`, `next_followup_at`
- Adds 3 columns to `outreach_messages` table: `message_type`, `sent_at`, `parent_message_id`
- Creates index on `next_followup_at` for fast scheduler sweeps

---

### Step 2: Configure follow-up timing (optional)

Edit `.env` or set environment variables:

```env
FOLLOWUP_DAY_1=3          # Days after initial email before Follow-up #1 is sent
FOLLOWUP_DAY_2=7          # Days after Follow-up #1 before Follow-up #2 is sent
MAX_FOLLOWUPS=2           # Max follow-ups per lead (hard ceiling)
SCHEDULER_INTERVAL_SECONDS=900  # How often the sweep job runs (default: 15 min)
```

**What it does:**
- Overrides default timing without code changes
- FOLLOWUP_DAY_1=3 means: if you mark sent on Monday, FU#1 generates on Thursday
- FOLLOWUP_DAY_2=7 means: 7 days after FU#1 is sent, FU#2 generates

---

### Step 3: Start the server

```powershell
d:\pp\ai-lead-intelligence\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

**What it does:**
- Starts FastAPI server
- Starts APScheduler in the background (sweeps every 15 min by default)
- Logs: `[OK] FollowUpScheduler started — sweep every 900s`

---

## Phase 2 — Normal Lead Lifecycle

### Step 4: Create a lead (existing flow — no change)

```http
POST /leads
{
  "company_name": "Acme Corp",
  "website": "https://acme.com",
  "tenant_id": 1
}
```

**What it does:**
- Creates the lead in DB
- Fires AI pipeline in background (embed → qualify → outreach)
- Generates initial outreach email, saves it with `message_type="initial"`, `status="draft"`
- Lead `outreach_status` = `"drafted"`

---

### Step 5: YOU send the email (manual or via Sendgrid/SMTP)

You send the drafted email to the prospect yourself (or via your email tool).

---

### Step 6: YOU call mark-sent after dispatching

```http
POST /leads/{lead_id}/mark-sent
```

**What it does:**
- Sets `outreach_status = "sent"`
- Sets `last_outreach_sent_at = now`
- Sets `next_followup_at = now + FOLLOWUP_DAY_1 days`
- Marks the `OutreachMessage` as `status="sent"`, `sent_at=now`
- Returns: `{ "next_followup_at": "2026-02-25T..." }`

> ⚠️ This is the trigger that arms the follow-up sequence.
> Without calling this, no follow-ups are ever scheduled.

---

## Phase 3 — Automatic Follow-Up Sequence

### Step 7: Scheduler sweeps (automatic — you do nothing)

Every 15 minutes the scheduler runs `_run_followup_sweep()`.

**What it does:**
- Queries: `WHERE outreach_status='sent' AND replied_at IS NULL AND next_followup_at <= now AND follow_up_count < MAX_FOLLOWUPS`
- For each due lead:
  1. Checks circuit breaker for that tenant — skips if open
  2. Checks idempotency — if FU already generated, skips LLM call
  3. Calls LLM to generate a short follow-up email referencing the original
  4. Saves new `OutreachMessage` with `message_type="followup_1"` (or `followup_2`)
  5. Increments `follow_up_count`
  6. Sets `next_followup_at = now + FOLLOWUP_DAY_2` (or clears it if MAX reached)
  7. Tracks token usage identically to main pipeline

**Logs you'll see:**
```
followup.sweep_start leads_due=3
followup.generated lead_id=5 fu_type=followup_1 outreach_msg_id=12
followup.sweep_done leads=3 success=3 skipped=0 errors=0
```

---

### Step 8: YOU send the follow-up email

The follow-up `OutreachMessage` (tagged `followup_1`) is now `status="draft"`.
You retrieve it and send it:

```http
GET /leads/{lead_id}/outreach
```

Returns all messages in the chain: initial + followup_1 + followup_2 (as they're generated).

Then call mark-sent again for the follow-up:

```http
POST /leads/{lead_id}/mark-sent?outreach_id={followup_message_id}
```

**What it does:**
- Arms FU#2 window: `next_followup_at = now + FOLLOWUP_DAY_2`

---

### Step 9: FU#2 generates automatically (same as Step 7)

Scheduler detects `follow_up_count=1` and `next_followup_at <= now` → generates FU#2.
After FU#2 is recorded: `follow_up_count=2`, `next_followup_at=NULL` → sequence complete.

---

## Phase 4 — When a Lead Replies

### Step 10: YOU call mark-replied

```http
POST /leads/{lead_id}/mark-replied
```

**What it does:**
- Sets `replied_at = now`
- Sets `next_followup_at = NULL`
- Response: `{ "follow_up_sequence": "stopped" }`
- Idempotent: calling twice does nothing extra

> After this, the scheduler will NEVER generate another follow-up for this lead.
> The query filter `replied_at IS NULL` excludes it permanently.

---

## Monitoring & Dashboard

### Check follow-up status for any lead

```http
GET /leads/{lead_id}/followup-status
```

Returns:
```json
{
  "stage": "awaiting_reply",       // or followup_1_sent, followup_2_sent, replied, sequence_complete
  "follow_up_count": 0,
  "next_followup_at": "2026-02-25T18:42:00",
  "replied_at": null,
  "messages": [
    { "message_type": "initial",    "status": "sent",  "sent_at": "..." },
    { "message_type": "followup_1", "status": "draft", "sent_at": null  }
  ]
}
```

### Force an immediate sweep (testing / ops)

```http
POST /admin/followup/run-sweep
```

Returns:
```json
{
  "status": "sweep_complete",
  "summary": { "leads_processed": 2, "success": 2, "skipped": 0, "errors": 0 }
}
```

### Check follow-up stage in lead list

```http
GET /leads?tenant_id=1
```

Each lead now includes:
```json
{
  "follow_up_stage": "awaiting_reply",
  "follow_up_count": 0,
  "next_followup_at": "2026-02-25T18:42:00",
  "replied_at": null
}
```

---

## Stage Reference

| `follow_up_stage` | Meaning |
|---|---|
| `not_sent` | Outreach drafted but not yet marked sent |
| `awaiting_reply` | Initial email sent, waiting, no FU generated yet |
| `followup_1_sent` | FU#1 was generated and sent, waiting for FU#2 window |
| `followup_2_sent` | FU#2 generated, waiting (edge case only) |
| `sequence_complete` | All follow-ups sent, no more will be generated |
| `replied` | Lead replied — sequence permanently stopped |

---

## Full Timeline Example

```
Day 0:  POST /leads              → Lead created, pipeline runs
Day 0:  POST /leads/5/mark-sent  → Outreach sent, FU#1 scheduled for Day 3
Day 3:  Scheduler fires          → FU#1 email generated (message_type=followup_1)
Day 3:  POST /leads/5/mark-sent?outreach_id=12  → FU#1 sent, FU#2 scheduled for Day 10
Day 10: Scheduler fires          → FU#2 email generated (message_type=followup_2)
Day 10: POST /leads/5/mark-sent?outreach_id=15  → FU#2 sent, sequence complete
Day 11: Lead replies             → POST /leads/5/mark-replied → Done
```

---

## What You Never Have to Do

- ❌ Write cron jobs
- ❌ Manage scheduling state manually
- ❌ Write follow-up prompts — LLM handles brevity, tone, and context
- ❌ Worry about duplicate emails — idempotency is built-in
- ❌ Handle concurrent workers — row-level locking handles it

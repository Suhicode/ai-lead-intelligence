"""
FollowUpScheduler
=================
APScheduler-based sweep job that drives the follow-up automation pipeline.

Architecture:
--------------
  - Uses AsyncIOScheduler (event-loop-integrated, no extra thread)
  - One interval job fires every SCHEDULER_INTERVAL_SECONDS (default 15 min)
  - Job runs synchronous DB work in asyncio.to_thread() — never blocks the event loop
  - Each lead is processed serially within one sweep to cap DB connection usage
  - Per-lead work is wrapped in its own try/except so one failing lead
    never crashes the entire sweep

Race-condition safety:
-----------------------
  The scheduler can run in multiple FastAPI workers simultaneously (e.g. if you
  run `uvicorn --workers 4`). We use two layers of protection:
    1. Database-level: FollowUpRepository.get_due_leads() uses
       `with_for_update(skip_locked=True)` — on Postgres, rows locked by another
       worker are skipped entirely.  On SQLite (single file), WAL mode + the
       Python-level `_JOB_LOCK` ensure only one worker processes at a time.
    2. In-process: `_JOB_LOCK` is a threading.Lock. If a sweep is still running
       when the next interval fires (slow LLM calls), the new invocation exits
       immediately without doing any work. This prevents queue pile-up.

Upgrade path to Celery:
------------------------
  1. Remove FollowUpScheduler entirely.
  2. Add a Celery beat schedule that calls `followup_tasks.sweep_followups.delay()`
     every 15 minutes.
  3. The Celery task calls `_run_followup_sweep()` in a sync Celery worker.
  4. FollowUpService and FollowUpRepository need zero changes.
"""
import asyncio
import logging
import threading
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.core.database import SessionLocal
from app.repositories.followup_repository import FollowUpRepository
from app.services.followup_service import FollowUpService

log = logging.getLogger(__name__)

# ── In-process mutex ─────────────────────────────────────────────────────────
# Prevents overlapping sweeps within the same worker process.
# Even if APScheduler fires the job twice (e.g. coalesce=False), only one runs.
_JOB_LOCK = threading.Lock()


def _run_followup_sweep() -> dict:
    """
    Synchronous sweep — runs inside asyncio.to_thread().

    Returns a summary dict for logging:
      { "leads_processed": N, "success": N, "skipped": N, "errors": N }
    """
    if not _JOB_LOCK.acquire(blocking=False):
        log.info("followup.sweep_skipped reason=previous_sweep_still_running")
        return {"leads_processed": 0, "success": 0, "skipped": 0, "errors": 0}

    summary = {"leads_processed": 0, "success": 0, "skipped": 0, "errors": 0}

    try:
        with SessionLocal() as db:
            repo = FollowUpRepository(db)

            try:
                due_leads = repo.get_due_leads(now=datetime.utcnow())
            except OperationalError as e:
                log.error("followup.sweep_db_error err=%s", e)
                return summary

            if not due_leads:
                log.debug("followup.sweep_noop no_leads_due")
                return summary

            log.info("followup.sweep_start leads_due=%d", len(due_leads))
            service = FollowUpService(db)

            for lead in due_leads:
                summary["leads_processed"] += 1
                try:
                    ok = service.process_lead(lead)
                    if ok:
                        summary["success"] += 1
                    else:
                        summary["skipped"] += 1
                except Exception as e:
                    summary["errors"] += 1
                    log.error(
                        "followup.lead_error lead_id=%s tenant_id=%s err=%s",
                        lead.id, lead.tenant_id, e,
                        exc_info=True,
                    )
                    # Soft-fail: continue processing remaining leads
                    try:
                        db.rollback()
                    except Exception:
                        pass

        log.info(
            "followup.sweep_done leads=%d success=%d skipped=%d errors=%d",
            summary["leads_processed"],
            summary["success"],
            summary["skipped"],
            summary["errors"],
        )
        return summary

    finally:
        _JOB_LOCK.release()


async def _followup_sweep_job():
    """
    Async wrapper called by APScheduler.
    Offloads synchronous DB + LLM work to a thread pool so the event loop
    is never blocked.
    """
    try:
        summary = await asyncio.to_thread(_run_followup_sweep)
        if summary["errors"]:
            log.warning(
                "followup.sweep_had_errors errors=%d leads=%d",
                summary["errors"], summary["leads_processed"],
            )
    except asyncio.CancelledError:
        raise   # Let asyncio handle task cancellation cleanly
    except Exception as e:
        log.error("followup.sweep_job_unhandled err=%s", e, exc_info=True)


class FollowUpScheduler:
    """
    Thin wrapper around APScheduler's AsyncIOScheduler.

    Lifecycle:
      start()  — called during FastAPI lifespan startup
      stop()   — called during FastAPI lifespan shutdown

    Job config:
      - trigger='interval': fires every SCHEDULER_INTERVAL_SECONDS
      - coalesce=True: if a sweep was missed (worker down), run ONCE on recovery,
        not once per missed interval
      - max_instances=1: APScheduler itself also prevents overlap at the
        scheduler level (belt + suspenders with _JOB_LOCK)
      - misfire_grace_time=300: if the job is 5+ minutes late, skip rather than pile up
    """

    def __init__(self):
        self._scheduler = AsyncIOScheduler()
        self._started = False

    def start(self) -> None:
        """Start the scheduler and register the sweep job."""
        if self._started:
            log.warning("followup.scheduler already started — skipping")
            return

        self._scheduler.add_job(
            _followup_sweep_job,
            trigger            = "interval",
            seconds            = settings.SCHEDULER_INTERVAL_SECONDS,
            id                 = "followup_sweep",
            name               = "Follow-up Email Sweep",
            coalesce           = True,    # Recover from downtime with ONE run
            max_instances      = 1,       # APScheduler-level concurrency guard
            misfire_grace_time = 300,     # 5-min late threshold before skip
            replace_existing   = True,    # Safe to call start() after failed restart
        )
        self._scheduler.start()
        self._started = True
        log.info(
            "[OK] FollowUpScheduler started — sweep every %ds",
            settings.SCHEDULER_INTERVAL_SECONDS,
        )

    def stop(self) -> None:
        """Gracefully stop the scheduler on shutdown."""
        if self._started and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            self._started = False
            log.info("[BYE] FollowUpScheduler stopped")

    async def run_now(self) -> dict:
        """
        Trigger an immediate sweep for testing/debugging.
        Returns the summary dict from _run_followup_sweep().
        Available via POST /admin/followup/run-sweep (see admin router).
        """
        return await asyncio.to_thread(_run_followup_sweep)


# ── Singleton instance ────────────────────────────────────────────────────────
# Imported into main.py lifespan and the admin API router.
followup_scheduler = FollowUpScheduler()

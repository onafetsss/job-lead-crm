"""In-process job scheduler for the Job Lead CRM (APScheduler).

Replaces n8n for the simple cron jobs this project actually needs. Each job
shells out to the existing CLI script via subprocess — cleanest isolation,
zero refactoring required, easy to swap to in-process function calls later.

Jobs are *only* started when the SCHEDULER_ENABLED env var is "true". On
local dev it stays off by default so you don't drain API tokens / spam Gmail
while iterating. On the VPS it's set in the docker-compose env block.

Each job's last-run status is tracked in the `scheduler_runs` table so the
/admin/jobs page can show whether the system is alive.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import Column, DateTime, Integer, String, Text

from src.queue.models import Base

log = structlog.get_logger()

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_PYTHON = sys.executable  # the uv-managed venv's python


# ----------------------------------------------------------------------------
# Run-history table (lightweight; one row per job invocation)
# ----------------------------------------------------------------------------


class SchedulerRun(Base):
    """One row per scheduled job invocation — drives the /admin/jobs UI."""

    __tablename__ = "scheduler_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String, nullable=False, index=True)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    finished_at = Column(DateTime)
    status = Column(String, nullable=False, default="running")  # running | success | error
    duration_ms = Column(Integer)
    output_tail = Column(Text)  # last ~600 chars of stdout/stderr for quick debugging
    error_message = Column(Text)


# ----------------------------------------------------------------------------
# Job runner — uniform wrapper that handles logging + persistence
# ----------------------------------------------------------------------------


async def _run_script(job_id: str, cmd: list[str], timeout_sec: int = 1800) -> None:
    """Run a script via subprocess, record the result in scheduler_runs.

    Each scheduled job calls this with its argv. Stdout/stderr is captured and
    the last 600 chars are persisted for the /admin/jobs page so failures are
    diagnosable without SSHing into the box.
    """
    from src.queue.db import get_session_factory

    db_path = os.environ.get("DB_PATH", "data/jobs.db")
    session_factory = get_session_factory(db_path)

    started = datetime.utcnow()
    run_row = SchedulerRun(job_id=job_id, started_at=started, status="running")

    async with session_factory() as session:
        async with session.begin():
            session.add(run_row)

    run_id = run_row.id
    log.info("scheduler_job_start", job_id=job_id, run_id=run_id, cmd=cmd[:3])

    status = "success"
    err: str | None = None
    output_tail: str | None = None

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(_PROJECT_ROOT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"job_timeout after {timeout_sec}s")

        output_tail = (stdout_b or b"").decode("utf-8", errors="replace")[-600:]
        if proc.returncode != 0:
            status = "error"
            err = f"exit_code={proc.returncode}"
    except Exception as exc:
        status = "error"
        err = str(exc)

    finished = datetime.utcnow()
    duration_ms = int((finished - started).total_seconds() * 1000)

    # Update the run row
    async with session_factory() as session:
        async with session.begin():
            from sqlalchemy import select as _select

            row = (
                await session.execute(_select(SchedulerRun).where(SchedulerRun.id == run_id))
            ).scalar_one()
            row.finished_at = finished
            row.status = status
            row.duration_ms = duration_ms
            row.output_tail = output_tail
            row.error_message = err

    log.info(
        "scheduler_job_done",
        job_id=job_id,
        run_id=run_id,
        status=status,
        duration_ms=duration_ms,
        error=err,
    )


# ----------------------------------------------------------------------------
# Job definitions — one async function per scheduled task
# ----------------------------------------------------------------------------


async def poll_gmail_linkedin() -> None:
    """Pull recent LinkedIn job-alert emails. Idempotent — only fetches new ones."""
    await _run_script(
        "poll_gmail_linkedin",
        [_PYTHON, "scripts/import_gmail_history.py", "--preset", "linkedin", "--months", "1"],
    )


async def poll_gmail_indeed() -> None:
    """Pull recent Indeed job-alert emails. Idempotent — only fetches new ones."""
    await _run_script(
        "poll_gmail_indeed",
        [_PYTHON, "scripts/import_gmail_history.py", "--preset", "indeed", "--months", "1"],
    )


async def scan_inbox_status() -> None:
    """Scan Gmail for application status updates (confirmations, interviews, rejections)."""
    await _run_script(
        "scan_inbox_status",
        [_PYTHON, "scripts/scan_inbox_for_applications.py", "--months", "1"],
    )


async def scrape_kalibrr() -> None:
    """Scrape Kalibrr for fresh Philippines BD/Growth/Sales jobs."""
    await _run_script(
        "scrape_kalibrr",
        [_PYTHON, "scripts/scrape_now.py", "--skip-jobspy", "--kalibrr-pages", "2"],
    )


async def send_daily_digest() -> None:
    """Send the morning Telegram digest of fresh leads since yesterday's run.

    Selects QUEUED leads posted in the last 24 hours, ranks by relevance,
    and sends the top N as individual Telegram cards (each with Apply/Save/
    Skip buttons), preceded by a one-line summary message. Each lead row is
    audited via AuditEvent.NOTIFIED so subsequent digests + the instant-ping
    path skip already-notified leads.
    """
    import json as _json
    from datetime import timedelta as _td

    from sqlalchemy import select as _select

    from src.audit_log import AuditEvent, AuditLogEntry
    from src.notify import (
        format_lead_card,
        inline_keyboard_for_lead,
        send_telegram,
    )
    from src.queue.db import get_session_factory
    from src.queue.models import Job, JobStatus
    from src.scoring import compute_relevance

    db_path = os.environ.get("DB_PATH", "data/jobs.db")
    dashboard_url = os.environ.get("DASHBOARD_URL", "")
    digest_top_n = int(os.environ.get("DIGEST_TOP_N", "5"))
    digest_window_hours = int(os.environ.get("DIGEST_WINDOW_HOURS", "24"))

    session_factory = get_session_factory(db_path)
    cutoff = datetime.utcnow() - _td(hours=digest_window_hours)

    async with session_factory() as session:
        async with session.begin():
            rows = (
                await session.execute(
                    _select(Job)
                    .where(Job.status == JobStatus.QUEUED.value)
                    .where(Job.created_at >= cutoff)
                )
            ).scalars().all()

            # Drop any leads that have already been notified (instant ping or earlier digest)
            already_ids = {
                r.job_id for r in (
                    await session.execute(
                        _select(AuditLogEntry.job_id).where(
                            AuditLogEntry.event == AuditEvent.NOTIFIED.value
                        )
                    )
                ).all()
            }
            candidates = [r for r in rows if str(r.id) not in already_ids]

    if not candidates:
        log.info("digest_empty", window_hours=digest_window_hours)
        # Send a one-line "nothing new" message so the user knows the bot is alive.
        await send_telegram(
            f"☕ <b>Morning digest</b>\nNo new high-quality leads in the last "
            f"{digest_window_hours}h. Check back later — the importer runs every 5 min."
        )
        return

    # Score + rank
    scored = [
        (compute_relevance(str(j.title), str(j.location) if j.location else None, j.created_at), j)
        for j in candidates
    ]
    scored.sort(key=lambda t: -t[0])
    top = scored[:digest_top_n]

    # 1) Summary message
    summary = (
        f"☕ <b>Morning digest</b> · {len(candidates)} new lead{'s' if len(candidates) != 1 else ''} "
        f"in the last {digest_window_hours}h\n"
        f"Top {len(top)} below — tap a button to act, or open the dashboard."
    )
    if dashboard_url:
        summary += f'\n<a href="{dashboard_url}/crm/inbox">Open Inbox →</a>'
    await send_telegram(summary)

    # 2) One card per top lead + claim each in audit_log
    async with session_factory() as session:
        async with session.begin():
            for score, job in top:
                audit = AuditLogEntry(
                    job_id=str(job.id),
                    source="digest",
                    event=AuditEvent.NOTIFIED.value,
                    reason="daily_digest",
                    details=_json.dumps({"score": score, "channel": "telegram"}),
                )
                session.add(audit)

    for score, job in top:
        card = format_lead_card(
            title=str(job.title),
            company=str(job.company),
            location=str(job.location) if job.location else None,
            source=str(job.source),
            score=score,
            url=str(job.url),
            posted_at=job.created_at.isoformat() if job.created_at else None,  # type: ignore[union-attr]
            jd_excerpt=str(job.clean_jd) if job.clean_jd else None,
        )
        reply_markup = inline_keyboard_for_lead(
            str(job.id), dashboard_url=dashboard_url or None
        )
        await send_telegram(card, reply_markup=reply_markup)

    log.info("digest_sent", lead_count=len(top), total_candidates=len(candidates))


async def heartbeat() -> None:
    """Log a heartbeat row so /admin/jobs can confirm the scheduler is alive."""
    log.info("scheduler_heartbeat", at=datetime.utcnow().isoformat())


# ----------------------------------------------------------------------------
# Scheduler setup
# ----------------------------------------------------------------------------


_scheduler: AsyncIOScheduler | None = None


def is_enabled() -> bool:
    """Whether the scheduler should start. Off by default in local dev."""
    return os.environ.get("SCHEDULER_ENABLED", "false").lower() in ("true", "1", "yes")


def build_scheduler(db_path: str) -> AsyncIOScheduler:
    """Construct (but don't start) the scheduler.

    We use the default in-memory job store rather than SQLAlchemyJobStore on
    SQLite. Two reasons:
      1. APScheduler's SQLAlchemyJobStore uses a SYNC engine; combining it
         with the app's ASYNC engine on the same SQLite file caused silent
         dispatch failure in production (jobs registered, never fired).
      2. We re-register every job at startup with `replace_existing=True`, so
         persistence buys us nothing — schedules are code, not data.

    The downside: a job in flight when the container restarts is cancelled
    mid-run. For our cron-style jobs this is fine — they'll fire on the next
    interval. Per-run history is still durably recorded in `scheduler_runs`.
    """
    scheduler = AsyncIOScheduler(timezone="UTC")
    # `db_path` is unused now but kept in the signature so callers don't break.
    _ = db_path

    # Register jobs. `replace_existing=True` is essential — without it,
    # restarts that change the cron expression are ignored because the
    # SQLAlchemy job store has the old entry pinned.
    scheduler.add_job(
        poll_gmail_linkedin, trigger="interval", minutes=5,
        id="poll_gmail_linkedin", name="Gmail · LinkedIn alerts",
        max_instances=1, coalesce=True, replace_existing=True,
    )
    scheduler.add_job(
        poll_gmail_indeed, trigger="interval", minutes=5,
        id="poll_gmail_indeed", name="Gmail · Indeed alerts",
        max_instances=1, coalesce=True, replace_existing=True,
    )
    scheduler.add_job(
        scan_inbox_status, trigger="interval", minutes=30,
        id="scan_inbox_status", name="Gmail · application status scan",
        max_instances=1, coalesce=True, replace_existing=True,
    )
    scheduler.add_job(
        scrape_kalibrr, trigger="interval", hours=12,
        id="scrape_kalibrr", name="Kalibrr · web scrape",
        max_instances=1, coalesce=True, replace_existing=True,
    )
    scheduler.add_job(
        send_daily_digest, trigger="cron", hour=8, minute=0,
        id="send_daily_digest", name="Telegram · daily digest",
        max_instances=1, coalesce=True, replace_existing=True,
    )
    scheduler.add_job(
        heartbeat, trigger="interval", minutes=30,
        id="heartbeat", name="System · heartbeat",
        max_instances=1, coalesce=True, replace_existing=True,
    )

    return scheduler


def start_scheduler(db_path: str) -> AsyncIOScheduler:
    """Build + start the scheduler. Returns the running instance."""
    global _scheduler
    _scheduler = build_scheduler(db_path)
    _scheduler.start()
    log.info(
        "scheduler_started",
        jobs=[
            {"id": j.id, "name": j.name, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
            for j in _scheduler.get_jobs()
        ],
    )
    return _scheduler


def shutdown_scheduler() -> None:
    """Shut down the scheduler cleanly on app shutdown."""
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        log.info("scheduler_shutdown")


def get_scheduler() -> AsyncIOScheduler | None:
    """Expose the running scheduler so /admin/jobs can query job metadata."""
    return _scheduler

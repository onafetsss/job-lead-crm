"""Admin routes — operational visibility for the scheduler.

GET /admin/jobs renders the job schedule + last-run history so the user can
see at a glance whether the system is alive and what's been happening.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.app import get_session
from src.scheduler import SchedulerRun, get_scheduler, is_enabled

log = structlog.get_logger()

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

router = APIRouter()


@router.get("/jobs", response_class=HTMLResponse)
async def jobs_dashboard(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    """List scheduled jobs + recent run history."""
    scheduler = get_scheduler()
    enabled = is_enabled()

    jobs_view: list[dict] = []
    if scheduler is not None:
        for job in scheduler.get_jobs():
            jobs_view.append({
                "id": job.id,
                "name": job.name,
                "trigger": str(job.trigger),
                "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                "max_instances": job.max_instances,
            })

    # Last 50 runs across all jobs
    async with session.begin():
        rows = (
            await session.execute(
                select(SchedulerRun).order_by(desc(SchedulerRun.started_at)).limit(50)
            )
        ).scalars().all()

    runs = [
        {
            "id": r.id,
            "job_id": r.job_id,
            "started_at": r.started_at.isoformat() if r.started_at is not None else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at is not None else None,
            "status": str(r.status),
            "duration_ms": int(r.duration_ms) if r.duration_ms is not None else None,
            "output_tail": str(r.output_tail) if r.output_tail is not None else None,
            "error_message": str(r.error_message) if r.error_message is not None else None,
        }
        for r in rows
    ]

    # Aggregate per-job: last status + last finished_at
    last_by_job: dict[str, dict] = {}
    for r in runs:
        jid = r["job_id"]
        if jid not in last_by_job:
            last_by_job[jid] = r

    return templates.TemplateResponse(
        request,
        "admin_jobs.html",
        {
            "enabled": enabled,
            "jobs": jobs_view,
            "runs": runs,
            "last_by_job": last_by_job,
        },
    )

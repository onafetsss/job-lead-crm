"""CRM API routes — lead listing, status transitions, stats summary.

Surface for the Phase 2 dashboard. All routes operate on the existing `jobs`
table; status transitions are validated against `is_legal_crm_transition` and
audited via `AuditEvent.STATUS_TRANSITION`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.app import get_session
from src.api.schemas import (
    CrmStatsOut,
    LeadListOut,
    LeadView,
    StatusTransitionIn,
)
from src.audit_log import AuditEvent, AuditLogEntry, write_audit
from src.queue.models import (
    CRM_FORWARD_TRANSITIONS,
    Job,
    JobStatus,
    is_legal_crm_transition,
)
from src.scoring import compute_relevance as _compute_relevance

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# Status order shown in the dashboard header (left-to-right pipeline progression)
_STATUS_ORDER = [
    JobStatus.QUEUED.value,
    JobStatus.SAVED.value,
    JobStatus.APPLIED.value,
    JobStatus.INTERVIEW.value,
    JobStatus.OFFER.value,
    JobStatus.DECLINED.value,
    JobStatus.REJECTED_BY_ME.value,
    JobStatus.REJECTED.value,
]
_ALL_STATUSES = [s.value for s in JobStatus]
# Pre-build a string→list[str] map of legal transitions for the template
_TRANSITIONS_STR: dict[str, list[str]] = {
    k.value: sorted(v.value for v in vs) for k, vs in CRM_FORWARD_TRANSITIONS.items()
}

# Statuses shown in the Pipeline view (anything past Inbox)
_PIPELINE_STATUSES = [
    JobStatus.SAVED.value,
    JobStatus.APPLIED.value,
    JobStatus.INTERVIEW.value,
    JobStatus.OFFER.value,
    JobStatus.DECLINED.value,
    JobStatus.REJECTED_BY_THEM.value,
    JobStatus.REJECTED_BY_ME.value,
]

# Relevance scoring lives in src.scoring (so /ingest-lead can reuse it for
# the notify gate). Re-imported at the top of this module.


async def _compute_pipeline_analytics(
    session: AsyncSession,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
) -> dict:
    """Roll up counts + funnel rates + recent activity for the top-of-dashboard widget.

    Args:
        session: DB session.
        start_date: When set, restrict pipeline counts (status strip, funnel,
            top companies) to leads with ``updated_at >= start_date``.
        end_date: When set, restrict to leads with ``updated_at < end_date``
            (callers should pass end_of_day + 1, i.e. midnight of the day
            AFTER the inclusive end date, so the last day's events are
            included).

    The Inbox count and scheduler-health block always reflect live state —
    "Inbox: 1" is a present-tense fact ("you have 1 queued lead right now"),
    not "1 was queued in the date range".

    Returns a dict with everything the ``_analytics.html`` partial renders.
    """
    from datetime import timedelta

    def _scope(q):
        if start_date is not None:
            q = q.where(Job.updated_at >= start_date)
        if end_date is not None:
            q = q.where(Job.updated_at < end_date)
        return q

    has_range = start_date is not None or end_date is not None

    # --- Pipeline counts (range-filtered when set) ---
    pipeline_query = _scope(select(Job.status, func.count())).group_by(Job.status)
    pipeline_rows = (await session.execute(pipeline_query)).all()
    by_status = {str(s): int(c) for s, c in pipeline_rows}

    applied = by_status.get(JobStatus.APPLIED.value, 0)
    interview = by_status.get(JobStatus.INTERVIEW.value, 0)
    offer = by_status.get(JobStatus.OFFER.value, 0)
    declined = by_status.get(JobStatus.DECLINED.value, 0)
    rejected_them = by_status.get(JobStatus.REJECTED_BY_THEM.value, 0)
    rejected_me = by_status.get(JobStatus.REJECTED_BY_ME.value, 0)

    total_applied = applied + interview + offer + declined + rejected_them

    # --- Inbox count is always live, never windowed ---
    inbox_count = (
        await session.execute(
            select(func.count())
            .select_from(Job)
            .where(Job.status == JobStatus.QUEUED.value)
        )
    ).scalar_one()

    # --- Conversion rates ---
    def pct(n: int, base: int) -> int:
        return int(round(100 * n / base)) if base else 0

    # "ever interviewed" = currently in INTERVIEW + anyone who moved past it.
    # OFFER/DECLINED imply the lead reached interview at some point.
    ever_interviewed = interview + offer + declined
    ever_offered = offer + declined

    # Response rate = the company moved the lead past APPLIED in some way.
    # Anyone still in APPLIED has not heard back. Rejected counts as a response
    # (they replied — just with a no).
    responded = ever_interviewed + rejected_them
    waiting_for_response = applied  # still in APPLIED, no reply yet

    interview_rate = pct(ever_interviewed, total_applied)
    offer_rate = pct(ever_offered, total_applied)
    response_rate = pct(responded, total_applied)

    # --- Applications-submitted in the chosen range (true count from audit log) ---
    # Only meaningful when has_range. The audit log captures every transition
    # to APPLIED with its timestamp — that's the source of truth for "I sent
    # an application on this day", regardless of what status the lead is in
    # right now. Counts unique job_ids so multiple audit rows for the same
    # job don't double-count (e.g. STATUS_TRANSITION followed by a later
    # INBOX_DETECTED both touching the same job).
    apps_submitted_in_range: int | None = None
    if has_range:
        # SQLite has no native JSON contains, but the details TEXT column is
        # raw JSON — a LIKE on the serialized substring is good enough and
        # avoids a JSON1 dependency. The two patterns cover the two events
        # that record transitions into APPLIED.
        manual = (
            (AuditLogEntry.event == AuditEvent.STATUS_TRANSITION.value)
            & (AuditLogEntry.details.like('%"to": "APPLIED"%'))
        )
        auto = (
            (AuditLogEntry.event == AuditEvent.INBOX_DETECTED.value)
            & (AuditLogEntry.details.like('%"to_status": "APPLIED"%'))
        )
        apps_q = (
            select(func.count(func.distinct(AuditLogEntry.job_id)))
            .where(AuditLogEntry.job_id.is_not(None))
            .where(manual | auto)
        )
        if start_date is not None:
            apps_q = apps_q.where(AuditLogEntry.timestamp >= start_date)
        if end_date is not None:
            apps_q = apps_q.where(AuditLogEntry.timestamp < end_date)
        apps_submitted_in_range = int(
            (await session.execute(apps_q)).scalar_one()
        )

    funnel = {
        "applied": total_applied,
        "interview": ever_interviewed,
        "offer": ever_offered,
        "rate_app_to_interview": interview_rate,
        "rate_interview_to_offer": pct(ever_offered, ever_interviewed),
        "rejected_them": rejected_them,
        "ghosted_or_pending": max(0, applied - 0),
    }

    # --- Recent activity counter ---
    # When a date range is set, count rows updated inside the range. With no
    # range, default to the last 7d so the funnel-card-meta still has a
    # useful "what's been moving recently" number.
    if has_range:
        recent_count = (
            await session.execute(_scope(select(func.count()).select_from(Job)))
        ).scalar_one()
        # Human-readable span — used in the template subtitle.
        recent_days = (
            (end_date - start_date).days
            if start_date and end_date
            else None
        )
    else:
        recent_cutoff = datetime.utcnow() - timedelta(days=7)
        recent_count = (
            await session.execute(
                select(func.count()).select_from(Job).where(Job.updated_at >= recent_cutoff)
            )
        ).scalar_one()
        recent_days = 7

    # --- Top companies (range-filtered) ---
    top_query = _scope(
        select(Job.company, func.count())
        .where(Job.status.in_([
            JobStatus.APPLIED.value, JobStatus.INTERVIEW.value,
            JobStatus.OFFER.value, JobStatus.DECLINED.value,
            JobStatus.REJECTED_BY_THEM.value,
        ]))
    )
    top_query = top_query.group_by(Job.company).order_by(func.count().desc()).limit(5)
    top_companies = (await session.execute(top_query)).all()

    # Counts per source for the sidebar
    by_source_rows = (
        await session.execute(
            select(Job.source, func.count()).group_by(Job.source).order_by(Job.source)
        )
    ).all()
    by_source = {str(s): int(c) for s, c in by_source_rows if s}

    # Scheduler health — most recent successful Gmail-poll run. If it's been
    # more than 15 minutes since the last green run, the dashboard surfaces a
    # banner so a silent scheduler crash doesn't get mistaken for "no leads".
    from src.scheduler import SchedulerRun

    last_poll_row = (
        await session.execute(
            select(SchedulerRun)
            .where(SchedulerRun.job_id.in_(["poll_gmail_linkedin", "poll_gmail_indeed"]))
            .where(SchedulerRun.status == "success")
            .order_by(SchedulerRun.finished_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    scheduler_health = {
        "last_poll_at": last_poll_row.finished_at.isoformat() if last_poll_row and last_poll_row.finished_at else None,
        "minutes_since": None,
        "is_stale": False,
    }
    if last_poll_row is not None and last_poll_row.finished_at is not None:
        delta = datetime.utcnow() - last_poll_row.finished_at  # type: ignore[operator]
        scheduler_health["minutes_since"] = int(delta.total_seconds() // 60)
        # Gmail poll runs every 5 min; 15 min without a successful run = something is wrong
        scheduler_health["is_stale"] = delta.total_seconds() > 15 * 60

    # --- Daily application activity (fixed 14-day window) ---
    # Always shows last 14 days regardless of the strip's date range —
    # this is the "recent momentum" widget, not a filterable cell. Source
    # of truth: audit_log transitions to APPLIED (same as apps_submitted).
    import math as _math

    daily_apps = await _daily_applications(session, days=14)
    daily_total = sum(d["count"] for d in daily_apps)
    daily_avg = round(daily_total / 14, 1) if daily_apps else 0.0
    daily_max = max((d["count"] for d in daily_apps), default=0)
    # Y-axis ceiling: rounded up to the next 5 so axis labels are clean.
    # Always ≥ goal so the goal line is visible even on quiet weeks.
    daily_goal = 5
    daily_y_max = max(5, _math.ceil(max(daily_goal, daily_max) / 5) * 5)

    return {
        "by_status": by_status,
        "inbox_count": inbox_count,
        "total_applied": total_applied,  # alias kept for backwards-compat callers
        "total_apps": total_applied,
        "ever_interviewed": ever_interviewed,
        "ever_offered": ever_offered,
        "responded": responded,
        "waiting_for_response": waiting_for_response,
        "interview_rate": interview_rate,
        "offer_rate": offer_rate,
        "response_rate": response_rate,
        "apps_submitted_in_range": apps_submitted_in_range,
        # Activity widget — 14-day series + summary stats
        "daily_apps": daily_apps,
        "daily_total": daily_total,
        "daily_avg": daily_avg,
        "daily_max": daily_max,
        "daily_goal": daily_goal,
        "daily_y_max": daily_y_max,
        "funnel": funnel,
        "recent_count": recent_count,
        "recent_days": recent_days,
        "top_companies": [(str(c), int(n)) for c, n in top_companies],
        "rejected_me_count": rejected_me,
        "by_source": by_source,
        "scheduler_health": scheduler_health,
        "has_range": has_range,
        "range_start": start_date.date().isoformat() if start_date else None,
        "range_end": (
            (end_date - timedelta(days=1)).date().isoformat() if end_date else None
        ),
    }


async def _daily_applications(session: AsyncSession, days: int = 14) -> list[dict]:
    """Return the per-day APPLIED-transition count for the last ``days`` days.

    Output is a chronologically-ordered list of ``{date, count}`` dicts, one
    per calendar day in the window (gaps filled with 0). Source of truth is
    the audit log — same query shape as the apps-submitted-in-range cell,
    but grouped by ``DATE(timestamp)`` and bucketed back to a dense series.

    Counts unique job_ids per day so a STATUS_TRANSITION followed later by
    an INBOX_DETECTED on the same job doesn't double-count.

    Used by the "Application activity" bar chart widget on the dashboard.
    """
    from datetime import timedelta as _td

    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    end_excl = today + _td(days=1)
    start = end_excl - _td(days=days)

    manual = (
        (AuditLogEntry.event == AuditEvent.STATUS_TRANSITION.value)
        & (AuditLogEntry.details.like('%"to": "APPLIED"%'))
    )
    auto = (
        (AuditLogEntry.event == AuditEvent.INBOX_DETECTED.value)
        & (AuditLogEntry.details.like('%"to_status": "APPLIED"%'))
    )

    # SQLite's date() truncates a timestamp to YYYY-MM-DD; SQLAlchemy maps
    # func.date() to the right backend function on both SQLite and Postgres.
    day_col = func.date(AuditLogEntry.timestamp).label("day")
    q = (
        select(day_col, func.count(func.distinct(AuditLogEntry.job_id)))
        .where(AuditLogEntry.job_id.is_not(None))
        .where(manual | auto)
        .where(AuditLogEntry.timestamp >= start)
        .where(AuditLogEntry.timestamp < end_excl)
        .group_by(day_col)
    )
    rows = (await session.execute(q)).all()
    counts_by_day = {str(day): int(c) for day, c in rows}

    # Densify — emit one entry per calendar day in [start, today], gaps as 0
    series: list[dict] = []
    cursor = start.date()
    end_day = today.date()
    while cursor <= end_day:
        iso = cursor.isoformat()
        series.append({"date": iso, "count": counts_by_day.get(iso, 0)})
        cursor += _td(days=1)
    return series


def _parse_date_range(
    start_date: str | None, end_date: str | None
) -> tuple[datetime | None, datetime | None]:
    """Parse user-supplied YYYY-MM-DD strings into datetime range bounds.

    ``end_date`` is shifted to midnight of the next day so a user who picks
    "2026-06-04 → 2026-06-04" still sees that whole day's events
    (Job.updated_at < (end + 1 day)).

    Returns (start, end_exclusive). Invalid input is silently dropped — the
    user picked it from a date input so it's ~always valid, and dropping a
    bad value is friendlier than 422-ing the page render.
    """
    from datetime import timedelta as _td

    start_dt: datetime | None = None
    end_dt: datetime | None = None
    if start_date:
        try:
            start_dt = datetime.fromisoformat(start_date)
        except ValueError:
            pass
    if end_date:
        try:
            end_dt = datetime.fromisoformat(end_date) + _td(days=1)
        except ValueError:
            pass
    return (start_dt, end_dt)


# Relevance scoring moved to src.scoring (shared with notify pipeline).

log = structlog.get_logger()

router = APIRouter()


def _row_to_view(job: Job) -> LeadView:
    """ORM row → Pydantic view, isolating the ISO format conversion."""
    return LeadView(
        id=str(job.id),
        url=str(job.url),
        title=str(job.title),
        company=str(job.company),
        location=str(job.location) if job.location is not None else None,
        source=str(job.source),
        apply_type=str(job.apply_type) if job.apply_type is not None else None,
        status=str(job.status),
        rejection_reason=(
            str(job.rejection_reason) if job.rejection_reason is not None else None
        ),
        created_at=(
            job.created_at.isoformat()  # type: ignore[union-attr]
            if job.created_at is not None
            else ""
        ),
        posted_at=(
            job.posted_at.isoformat()  # type: ignore[union-attr]
            if job.posted_at is not None
            else None
        ),
    )


@router.get("/leads", response_model=LeadListOut)
async def list_leads(
    session: Annotated[AsyncSession, Depends(get_session)],
    status: str | None = Query(default=None, description="Filter by JobStatus value"),
    source: str | None = Query(default=None, description="Filter by source"),
    search: str | None = Query(
        default=None, description="Substring match on company or title (case-insensitive)"
    ),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> LeadListOut:
    """Paginated lead listing with optional filters.

    Default sort: newest first by `created_at`. Designed to be the single
    endpoint the dashboard hits on page load and after each filter change.
    """
    base = select(Job)
    if status:
        base = base.where(Job.status == status)
    if source:
        base = base.where(Job.source == source)
    if search:
        like = f"%{search.lower()}%"
        base = base.where(
            or_(
                func.lower(Job.company).like(like),
                func.lower(Job.title).like(like),
            )
        )

    # Total (pre-pagination) for "showing X of N" headers
    total_q = select(func.count()).select_from(base.subquery())
    async with session.begin():
        total = (await session.execute(total_q)).scalar_one()
        rows_q = base.order_by(Job.created_at.desc()).limit(limit).offset(offset)
        rows = (await session.execute(rows_q)).scalars().all()

    leads = [_row_to_view(j) for j in rows]
    log.info(
        "crm_list_leads",
        total=total,
        returned=len(leads),
        status=status,
        source=source,
        search=search,
    )
    return LeadListOut(leads=leads, total=total, limit=limit, offset=offset)


@router.get("/stats", response_model=CrmStatsOut)
async def crm_stats(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CrmStatsOut:
    """Counts by status + total + most-recent lead timestamp.

    Used by the dashboard header to show pipeline state at a glance.
    """
    async with session.begin():
        rows = (
            await session.execute(
                select(Job.status, func.count()).group_by(Job.status)
            )
        ).all()
        by_status = {str(s): int(c) for s, c in rows}
        total = sum(by_status.values())
        last_ts = (
            await session.execute(select(func.max(Job.created_at)))
        ).scalar_one_or_none()

    return CrmStatsOut(
        by_status=by_status,
        total=total,
        last_lead_at=last_ts.isoformat() if last_ts is not None else None,
    )


@router.patch("/leads/{lead_id}/status")
async def transition_status(
    lead_id: str,
    payload: StatusTransitionIn,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JSONResponse:
    """Transition a lead's status. Validates the transition is legal per the CRM lifecycle."""
    # Validate target status string is a real enum value
    try:
        target = JobStatus(payload.status)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"unknown_status: {payload.status}"
        ) from None

    async with session.begin():
        result = await session.execute(select(Job).where(Job.id == lead_id))
        job = result.scalar_one_or_none()
        if job is None:
            return JSONResponse(status_code=404, content={"detail": "lead_not_found"})

        # Validate the transition against the lifecycle graph
        try:
            current = JobStatus(str(job.status))
        except ValueError:
            # Unknown legacy status in DB — allow the move so the user isn't stuck
            log.warning("crm_unknown_current_status", lead_id=lead_id, status=str(job.status))
            current = JobStatus.QUEUED  # safe default for the transition check

        if not is_legal_crm_transition(current, target):
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "illegal_transition",
                    "from": current.value,
                    "to": target.value,
                },
            )

        # Apply
        job.status = target.value  # type: ignore[assignment]
        job.updated_at = datetime.utcnow()  # type: ignore[assignment]

        await write_audit(
            session,
            source="crm",
            event=AuditEvent.STATUS_TRANSITION,
            job_id=lead_id,
            reason=payload.note,
            details=f'{{"from": "{current.value}", "to": "{target.value}"}}',
        )

    log.info("crm_status_transition", lead_id=lead_id, from_=current.value, to=target.value)
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "lead_id": lead_id, "new_status": target.value},
    )


# ---------------------------------------------------------------------------
# Dashboard (HTMX-rendered HTML)
# ---------------------------------------------------------------------------


async def _fetch_dashboard_context(
    session: AsyncSession,
    status: str | None,
    source: str | None,
    search: str | None,
    limit: int,
    offset: int,
) -> dict:
    """Run the same query as /crm/leads + /crm/stats and assemble template context."""
    base = select(Job)
    if status:
        base = base.where(Job.status == status)
    if source:
        base = base.where(Job.source == source)
    if search:
        like = f"%{search.lower()}%"
        base = base.where(
            or_(
                func.lower(Job.company).like(like),
                func.lower(Job.title).like(like),
            )
        )

    async with session.begin():
        total = (
            await session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        rows = (
            await session.execute(
                base.order_by(Job.created_at.desc()).limit(limit).offset(offset)
            )
        ).scalars().all()
        stats_rows = (
            await session.execute(
                select(Job.status, func.count()).group_by(Job.status)
            )
        ).all()
        source_rows = (
            await session.execute(
                select(Job.source).distinct().order_by(Job.source)
            )
        ).all()
        last_ts = (
            await session.execute(select(func.max(Job.created_at)))
        ).scalar_one_or_none()

    leads = [_row_to_view(j) for j in rows]
    by_status = {str(s): int(c) for s, c in stats_rows}

    return {
        "leads": leads,
        "total": total,
        "limit": limit,
        "offset": offset,
        "by_status": by_status,
        "status_order": _STATUS_ORDER,
        "all_statuses": _ALL_STATUSES,
        "lead_status_options": _ALL_STATUSES,
        "transitions": _TRANSITIONS_STR,
        "sources": [s[0] for s in source_rows if s[0]],
        "status": status,
        "source": source,
        "search": search,
        "last_lead_at": last_ts.isoformat() if last_ts is not None else None,
    }


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    status: str | None = Query(default=None),
    source: str | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> HTMLResponse:
    """Server-rendered CRM dashboard. The daily-use surface."""
    ctx = await _fetch_dashboard_context(
        session, status=status, source=source, search=search, limit=limit, offset=offset
    )
    return templates.TemplateResponse(request, "dashboard.html", ctx)


@router.get("/inbox", response_class=HTMLResponse)
async def inbox(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    source: str | None = Query(default=None),
    search: str | None = Query(default=None),
    days: int = Query(default=14, ge=0, le=365, description="Freshness window in days; 0 = no filter (show all)"),
    start_date: str | None = Query(default=None, description="Analytics range start (YYYY-MM-DD)"),
    end_date: str | None = Query(default=None, description="Analytics range end inclusive (YYYY-MM-DD)"),
) -> HTMLResponse:
    """Inbox view — fresh QUEUED leads only, sorted by relevance score.

    Filters to leads posted within the last `days` days (default 14) so the
    Inbox doesn't get flooded with stale 6-month-old job postings (LinkedIn
    expires postings aggressively). Leads with NULL posted_at (no posting-date
    info) are excluded from Inbox by default since they're most likely old
    backfill rows; pass `days=0` to disable the freshness filter.

    Click "Open & Apply" on a row to open the job in a new tab and auto-
    transition the lead to APPLIED.
    """
    from datetime import timedelta

    base = select(Job).where(Job.status == JobStatus.QUEUED.value)

    if days > 0:
        cutoff = datetime.utcnow() - timedelta(days=days)
        # Only show rows we KNOW are fresh — NULL posted_at is treated as old
        # so the backfill rows fall out until the importer re-fills them.
        base = base.where(Job.posted_at.is_not(None)).where(Job.posted_at >= cutoff)

    if source:
        base = base.where(Job.source == source)
    if search:
        like = f"%{search.lower()}%"
        base = base.where(
            or_(
                func.lower(Job.company).like(like),
                func.lower(Job.title).like(like),
            )
        )

    async with session.begin():
        rows = (await session.execute(base)).scalars().all()
        source_rows = (
            await session.execute(
                select(Job.source).distinct().order_by(Job.source)
            )
        ).all()
        start_dt, end_dt = _parse_date_range(start_date, end_date)
        analytics = await _compute_pipeline_analytics(
            session, start_date=start_dt, end_date=end_dt
        )

    # Score + sort in Python (small N; avoids storing score column)
    scored = [(_compute_relevance(str(j.title), str(j.location) if j.location else None, j.created_at), j) for j in rows]  # type: ignore[arg-type]
    scored.sort(key=lambda t: (-t[0], -(t[1].created_at.timestamp() if t[1].created_at else 0)))  # type: ignore[union-attr]

    leads: list[LeadView] = []
    for score, job in scored:
        view = _row_to_view(job)
        view.score = score
        leads.append(view)

    pipeline_count = sum(analytics["by_status"].get(s, 0) for s in _PIPELINE_STATUSES)

    ctx = {
        "leads": leads,
        "inbox_count": analytics["inbox_count"],
        "pipeline_count": pipeline_count,
        "by_status": analytics["by_status"],
        "pipeline_statuses": _PIPELINE_STATUSES,
        "sources": [s[0] for s in source_rows if s[0]],
        "source": source,
        "search": search,
        "days": days,
        "start_date": start_date or "",
        "end_date": end_date or "",
        "fresh_count": len(leads),
        "analytics": analytics,
    }
    return templates.TemplateResponse(request, "inbox.html", ctx)


@router.get("/pipeline", response_class=HTMLResponse)
async def pipeline(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    status: str | None = Query(default=None, description="Filter to one pipeline stage"),
    search: str | None = Query(default=None),
    start_date: str | None = Query(default=None, description="Analytics range start (YYYY-MM-DD)"),
    end_date: str | None = Query(default=None, description="Analytics range end inclusive (YYYY-MM-DD)"),
) -> HTMLResponse:
    """Pipeline view — leads you've acted on (SAVED through OFFER/DECLINED).

    Grouped by status by default so you can see "where am I with what" at a
    glance. Each row has the same status dropdown so you can advance the lead
    further (e.g. APPLIED → INTERVIEW after a recruiter calls).
    """
    if status:
        base = select(Job).where(Job.status == status)
    else:
        base = select(Job).where(Job.status.in_(_PIPELINE_STATUSES))

    if search:
        like = f"%{search.lower()}%"
        base = base.where(
            or_(
                func.lower(Job.company).like(like),
                func.lower(Job.title).like(like),
            )
        )

    async with session.begin():
        rows = (
            await session.execute(base.order_by(Job.updated_at.desc()))
        ).scalars().all()
        start_dt, end_dt = _parse_date_range(start_date, end_date)
        analytics = await _compute_pipeline_analytics(
            session, start_date=start_dt, end_date=end_dt
        )

    leads = [_row_to_view(j) for j in rows]

    # Group by status for the sections of the pipeline view
    grouped: dict[str, list[LeadView]] = {s: [] for s in _PIPELINE_STATUSES}
    for lead in leads:
        if lead.status in grouped:
            grouped[lead.status].append(lead)

    pipeline_count = sum(analytics["by_status"].get(s, 0) for s in _PIPELINE_STATUSES)

    return templates.TemplateResponse(
        request,
        "pipeline.html",
        {
            "leads": leads,
            "grouped": grouped,
            "inbox_count": analytics["inbox_count"],
            "pipeline_count": pipeline_count,
            "by_status": analytics["by_status"],
            "pipeline_statuses": _PIPELINE_STATUSES,
            "status_filter": status,
            "search": search,
            "start_date": start_date or "",
            "end_date": end_date or "",
            "lead_status_options": _ALL_STATUSES,
            "transitions": _TRANSITIONS_STR,
            "analytics": analytics,
        },
    )


@router.post("/leads/manual", response_class=JSONResponse)
async def add_manual_lead(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    title: Annotated[str, Form()],
    company: Annotated[str, Form()],
    url: Annotated[str, Form()] = "",
    location: Annotated[str, Form()] = "",
    initial_status: Annotated[str, Form()] = "APPLIED",
) -> JSONResponse:
    """Create a lead manually from the dashboard "Add lead" modal.

    Unlike POST /ingest-lead (which is the universal scraper entry point
    and lands rows in QUEUED), this endpoint:
      - Skips the eligibility filter — user already decided to apply.
      - Lands the row directly in ``initial_status`` (defaults to APPLIED).
      - Writes the STATUS_TRANSITION audit row so the activity chart
        + Apps Submitted cell pick it up immediately.
      - Tags ``source = "manual"`` so the dashboard sidebar can count it
        separately.

    Dedup: still URL-hashed (so re-submitting the same posting returns
    the existing lead). Empty URL is allowed — generates a synthetic
    ``manual:<uuid>`` URL so the URL column stays NOT NULL without
    blocking the "I just applied via [some weird channel]" use case.
    """
    from src.filter.dedup import hash_url

    title_clean = (title or "").strip()
    company_clean = (company or "").strip()
    if not title_clean or not company_clean:
        return JSONResponse(
            status_code=422,
            content={"detail": "title and company are required"},
        )

    # Validate initial_status — only allow statuses that make sense for
    # "I'm adding a lead I already applied to". SAVED / QUEUED are skipped
    # because the user can already create those via the normal ingest path.
    allowed = {
        JobStatus.APPLIED.value,
        JobStatus.INTERVIEW.value,
        JobStatus.OFFER.value,
        JobStatus.REJECTED_BY_THEM.value,
    }
    if initial_status not in allowed:
        return JSONResponse(
            status_code=422,
            content={"detail": f"initial_status must be one of {sorted(allowed)}"},
        )

    url_clean = (url or "").strip()
    if not url_clean:
        # Synthetic URL keeps the NOT NULL + unique constraints happy while
        # making it obvious in the DB which leads were typed in by hand.
        url_clean = f"manual:{uuid.uuid4()}"
    url_hash_val = hash_url(url_clean)

    async with session.begin():
        # Dedup: if this URL was already imported, return the existing row
        # instead of erroring on the UNIQUE constraint.
        existing = (
            await session.execute(select(Job).where(Job.url_hash == url_hash_val))
        ).scalar_one_or_none()
        if existing is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "lead_id": str(existing.id),
                    "status": "duplicate",
                    "current_status": str(existing.status),
                },
            )

        lead_id = str(uuid.uuid4())
        now = datetime.utcnow()
        location_clean = (location or "").strip() or None
        job = Job(
            id=lead_id,
            url=url_clean,
            url_hash=url_hash_val,
            title=title_clean,
            title_normalized=title_clean.lower().strip(),
            company=company_clean,
            company_normalized=company_clean.lower().strip(),
            location=location_clean,
            location_normalized=(location_clean.lower() if location_clean else None),
            source="manual",
            status=initial_status,
            created_at=now,
            updated_at=now,
        )
        session.add(job)

        # Audit row so the activity chart / apps-submitted cell counts it.
        # Use "MANUAL" as the synthetic from-state so it's distinguishable
        # from an apply-button transition (which uses "QUEUED" → "APPLIED").
        await write_audit(
            session,
            source="manual",
            event=AuditEvent.STATUS_TRANSITION,
            job_id=lead_id,
            details=(
                f'{{"from": "MANUAL", "to": "{initial_status}", '
                f'"trigger": "manual_add"}}'
            ),
        )

    log.info("manual_lead_added", lead_id=lead_id, status=initial_status)
    return JSONResponse(
        status_code=200,
        content={
            "lead_id": lead_id,
            "status": "created",
            "current_status": initial_status,
        },
    )


@router.post("/leads/{lead_id}/apply", response_class=JSONResponse)
async def apply_to_lead(
    lead_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JSONResponse:
    """Atomic "I'm applying to this" action — mark APPLIED + return the URL to open.

    Called when the user clicks the "Apply" button on an Inbox row. The
    frontend then opens the returned `url` in a new tab. This is the
    one-click path from Inbox → Pipeline.

    Returns 200 with `{url, lead_id, new_status: "APPLIED"}` on success.
    """
    async with session.begin():
        job = (
            await session.execute(select(Job).where(Job.id == lead_id))
        ).scalar_one_or_none()
        if job is None:
            return JSONResponse(status_code=404, content={"detail": "lead_not_found"})

        try:
            current = JobStatus(str(job.status))
        except ValueError:
            current = JobStatus.QUEUED

        if current == JobStatus.QUEUED or current == JobStatus.SAVED:
            job.status = JobStatus.APPLIED.value  # type: ignore[assignment]
            job.updated_at = datetime.utcnow()  # type: ignore[assignment]
            await write_audit(
                session,
                source="crm",
                event=AuditEvent.STATUS_TRANSITION,
                job_id=lead_id,
                details=f'{{"from": "{current.value}", "to": "APPLIED", "trigger": "apply_button"}}',
            )

        return JSONResponse(
            status_code=200,
            content={
                "lead_id": lead_id,
                "url": str(job.url),
                "new_status": str(job.status),
            },
        )


@router.patch("/leads/{lead_id}/status-form", response_class=HTMLResponse)
async def transition_status_htmx(
    request: Request,
    lead_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    status: Annotated[str, Form()],
) -> HTMLResponse:
    """HTMX-friendly variant of the status transition — accepts form data and
    returns an HTML row partial so the table updates in place after the change.

    Falls through to the same validation + audit path as the JSON PATCH route.
    """
    try:
        target = JobStatus(status)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"unknown_status: {status}") from None

    async with session.begin():
        job = (
            await session.execute(select(Job).where(Job.id == lead_id))
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=404, detail="lead_not_found")

        try:
            current = JobStatus(str(job.status))
        except ValueError:
            current = JobStatus.QUEUED

        if not is_legal_crm_transition(current, target):
            # On illegal transition, just re-render the current row unchanged so the
            # dropdown snaps back. The user sees no flash error but no mutation either.
            log.warning(
                "crm_illegal_transition_form", lead_id=lead_id, from_=current.value, to=target.value
            )
            view = _row_to_view(job)
        else:
            job.status = target.value  # type: ignore[assignment]
            job.updated_at = datetime.utcnow()  # type: ignore[assignment]
            await write_audit(
                session,
                source="crm",
                event=AuditEvent.STATUS_TRANSITION,
                job_id=lead_id,
                details=f'{{"from": "{current.value}", "to": "{target.value}"}}',
            )
            view = _row_to_view(job)

    return templates.TemplateResponse(
        request,
        "_lead_row.html",
        {
            "lead": view,
            "lead_status_options": _ALL_STATUSES,
            "transitions": _TRANSITIONS_STR,
        },
    )

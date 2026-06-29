"""POST /ingest-lead — universal entry point for all lead sources (D-01, D-02).

n8n calls this endpoint for every lead regardless of source (Gmail, JobSpy, Kalibrr).
Pipeline: dedup → eligibility → audit → DB insert per main.py lines 174–274.
"""

import json
import os
import uuid
from datetime import datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.app import get_session, verify_api_key
from src.api.schemas import LeadIn, LeadOut
from src.audit_log import AuditEvent, AuditLogEntry, write_audit
from src.filter.dedup import hash_url, is_duplicate
from src.filter.eligibility import check_eligibility
from src.notify import format_lead_card, inline_keyboard_for_lead, send_telegram
from src.queue.models import Job, JobStatus
from src.scoring import compute_relevance


def _parse_posted_at(value: str | None) -> datetime | None:
    """Parse the caller-supplied posted_at — ISO 8601 string or None."""
    if not value:
        return None
    try:
        # Accept both "2025-12-01T10:00:00" and "2025-12-01T10:00:00+00:00"
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _classify_apply_type_from_url(url: str) -> str | None:
    """Conservative URL-based fallback when the caller didn't set apply_type.

    Only auto-classifies LinkedIn URLs (so the LinkedIn Easy Apply workflow can
    pick them up). Returns None for non-LinkedIn URLs — Indeed/Kalibrr/etc. stay
    unclassified rather than being mis-routed to the email apply path, which
    would fail downstream because those leads have no contact email.
    """
    return "linkedin_easy_apply" if "linkedin.com" in (url or "").lower() else None

log = structlog.get_logger()

router = APIRouter()


@router.post("/ingest-lead", dependencies=[Depends(verify_api_key)])
async def ingest_lead(
    payload: LeadIn,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LeadOut:
    """Ingest a job lead — dedup + eligibility + audit in one transaction.

    Returns:
        LeadOut with status "queued", "rejected", or "duplicate".
    """
    try:
        # Pydantic's `str` type accepts empty strings; reject them here so the
        # dashboard doesn't end up with empty-company / empty-title rows.
        if not (payload.title or "").strip() or not (payload.company or "").strip():
            raise HTTPException(
                status_code=422,
                detail={"status": "invalid", "detail": "title and company are required"},
            )

        url_hash = hash_url(payload.url)
        eligibility_config = request.app.state.eligibility_config

        posted_at_dt = _parse_posted_at(payload.posted_at)

        async with session.begin():
            # --- Dedup check (fast path: exact URL hash) ---
            dup = await is_duplicate(
                session,
                company=payload.company,
                title=payload.title,
                location=payload.location,
                url_hash=url_hash,
            )
            if dup:
                # Backfill posted_at on existing rows when the new payload has one
                # and the existing row's posted_at is NULL. Lets the Gmail importer
                # be re-run after schema changes to fill the field for old rows.
                if posted_at_dt is not None:
                    existing = (
                        await session.execute(
                            select(Job).where(Job.url_hash == url_hash)
                        )
                    ).scalar_one_or_none()
                    if existing is not None and existing.posted_at is None:
                        existing.posted_at = posted_at_dt  # type: ignore[assignment]
                        log.info(
                            "ingest_posted_at_backfilled",
                            url=payload.url,
                            posted_at=posted_at_dt.isoformat(),
                        )
                await write_audit(
                    session,
                    source=payload.source,
                    event=AuditEvent.DEDUP_SKIP,
                    job_id=None,
                    reason=None,
                )
                log.info(
                    "ingest_duplicate",
                    url=payload.url,
                    title=payload.title,
                    company=payload.company,
                )
                return LeadOut(status="duplicate", job_id=None)

            # --- Eligibility check ---
            result = check_eligibility(
                title=payload.title,
                location=payload.location,
                jd_text=payload.clean_jd,
                config=eligibility_config,
            )

            # --- Determine status ---
            status = JobStatus.QUEUED if result.passed else JobStatus.REJECTED

            # --- Create Job row (T-02-02: ORM parameterized queries — no raw SQL) ---
            job_id = str(uuid.uuid4())
            job = Job(
                id=job_id,
                url=payload.url,
                url_hash=url_hash,
                title=payload.title,
                title_normalized=payload.title.lower().strip(),
                company=payload.company,
                company_normalized=payload.company.lower().strip(),
                location=payload.location,
                location_normalized=(payload.location or "").lower().strip(),
                source=payload.source,
                clean_jd=payload.clean_jd,
                # Fallback when the caller didn't classify (e.g. JobSpy/Kalibrr
                # scrape workflows): URL-based default for LinkedIn only, so the
                # LinkedIn Easy Apply workflow can pick them up instead of them
                # landing as NULL and being invisible to all apply workflows.
                apply_type=payload.apply_type or _classify_apply_type_from_url(payload.url),
                status=status,
                rejection_reason=result.reason,
                posted_at=posted_at_dt,
            )
            session.add(job)

            # --- Audit ---
            audit_event = AuditEvent.QUEUED if result.passed else AuditEvent.FILTERED_REJECT
            await write_audit(
                session,
                source=payload.source,
                event=audit_event,
                job_id=job_id,
                reason=result.reason,
            )

            # --- Capture fields needed for post-commit notification ---
            notify_payload: dict | None = None
            if result.passed:
                lead_score = compute_relevance(
                    title=payload.title,
                    location=payload.location,
                    created_at=posted_at_dt or datetime.utcnow(),
                )
                threshold = int(os.environ.get("NOTIFY_SCORE_THRESHOLD", "80"))
                if lead_score >= threshold:
                    notify_payload = {
                        "job_id": job_id,
                        "title": payload.title,
                        "company": payload.company,
                        "location": payload.location,
                        "source": payload.source,
                        "score": lead_score,
                        "url": payload.url,
                        "posted_at": posted_at_dt.isoformat() if posted_at_dt else None,
                        "jd_excerpt": payload.clean_jd,
                    }

            log.info(
                "ingest_lead",
                status=status.value,
                job_id=job_id,
                title=payload.title,
                company=payload.company,
                source=payload.source,
                will_notify=notify_payload is not None,
            )

        # --- Post-commit: send Telegram notification for high-score new leads ---
        # Outside the `async with session.begin()` so the DB write is durable
        # before we ping (and so a Telegram failure can't roll back the lead).
        if notify_payload is not None:
            await _notify_high_score_lead(session, notify_payload)

        # API contract: return lowercase status ("queued"|"rejected") per LeadOut schema
        return LeadOut(status=status.value.lower(), job_id=job_id)

    except HTTPException:
        raise
    except Exception as exc:
        log.error("ingest_lead_error", error=str(exc), url=payload.url)
        raise HTTPException(
            status_code=500,
            detail={"status": "error", "detail": str(exc)},
        ) from exc


async def _notify_high_score_lead(session: AsyncSession, payload: dict) -> None:
    """Send a Telegram ping for a high-score new lead, with action buttons.

    Idempotent — uses an AuditEvent.NOTIFIED row keyed by job_id to skip leads
    that have already been notified. The check + insert happen atomically in
    a fresh transaction so concurrent ingests can't double-notify.

    Never raises — Telegram failures must not break the parent /ingest-lead
    request (the lead is already persisted at this point).
    """
    from sqlalchemy.exc import IntegrityError

    job_id = payload["job_id"]
    try:
        # Atomic claim — insert the NOTIFIED audit row; the partial unique
        # index on audit_log(job_id) WHERE event='NOTIFIED' guarantees only
        # one concurrent ingest of the same lead can succeed. Losers catch
        # IntegrityError and return without sending.
        try:
            async with session.begin():
                audit = AuditLogEntry(
                    job_id=job_id,
                    source="ingest",
                    event=AuditEvent.NOTIFIED.value,
                    reason="high_score_inbox",
                    details=json.dumps({
                        "score": payload["score"],
                        "channel": "telegram",
                    }),
                )
                session.add(audit)
        except IntegrityError:
            # Another ingest just claimed this lead — they'll send the ping.
            log.info("notify_skipped_dedup", job_id=job_id)
            return

        dashboard_url = os.environ.get("DASHBOARD_URL", "")
        text = format_lead_card(
            header="🟢 New high-relevance lead",
            title=payload["title"],
            company=payload["company"],
            location=payload["location"],
            source=payload["source"],
            score=payload["score"],
            url=payload["url"],
            posted_at=payload["posted_at"],
            jd_excerpt=payload["jd_excerpt"],
        )
        reply_markup = inline_keyboard_for_lead(job_id, dashboard_url=dashboard_url or None)

        await send_telegram(text, reply_markup=reply_markup)

        log.info("notify_sent", job_id=job_id, score=payload["score"])
    except Exception as exc:
        log.warning("notify_failed", job_id=job_id, error=str(exc))

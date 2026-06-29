"""Scan Gmail inbox for application-related emails and update the CRM accordingly.

Companion to import_gmail_history.py — that script ingests *job alert digests*
(announcements of new openings), this script ingests *application activity*
(confirmations, recruiter follow-ups, rejections, offers) so the CRM pipeline
reflects reality, not just what the user remembered to mark.

How it works:

1. Pulls non-LinkedIn-alert emails from Gmail matching a broad
   application-related query (subject + sender keywords).
2. For each message: send the body to Claude Haiku with a classification
   prompt that returns structured JSON (company, role, status_signal,
   confidence).
3. For each high-confidence event:
   - Fuzzy-match against existing leads in the DB by company (+ optional title).
   - If matched: write an `INBOX_DETECTED` audit row and transition the lead's
     status forward to the inferred state (only forward — never demote).
   - If unmatched: create a new Job row tagged `source='gmail_inbox'` with
     the inferred company + title + status.
4. Idempotency: every processed `message_id` is recorded in the `audit_log`
   table under `event='INBOX_DETECTED'` with `details.message_id`. Re-runs
   skip already-processed messages.

Cost: ~$1-3 for a 6-month window depending on inbox volume.

Usage:
    # API must be running (writes go directly to DB; no API calls)
    DB_PATH=data/jobs.db uv run python scripts/scan_inbox_for_applications.py --months 12
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import httpx  # noqa: E402
import structlog  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from rapidfuzz import fuzz  # noqa: E402
from sqlalchemy import select  # noqa: E402

from src.audit_log import AuditEvent, AuditLogEntry  # noqa: E402
from src.filter.dedup import hash_url  # noqa: E402
from src.ingestion.gmail_client import fetch_message_body, get_gmail_service  # noqa: E402
from src.queue.db import get_session_factory, init_db  # noqa: E402
from src.queue.models import Job, JobStatus  # noqa: E402

load_dotenv()
log = structlog.get_logger()

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-haiku-4-5"

# Map detected signals to JobStatus values. Keep this small and conservative
# so the classifier has a clear vocabulary to choose from.
_SIGNAL_TO_STATUS: dict[str, JobStatus] = {
    "APPLIED": JobStatus.APPLIED,           # confirmation, "we received your application"
    "INTERVIEW": JobStatus.INTERVIEW,       # phone screen, interview scheduled, next step
    "OFFER": JobStatus.OFFER,               # offer letter, terms discussion
    "REJECTED": JobStatus.REJECTED_BY_THEM, # "unfortunately we decided not to move forward"
}

# Forward-only — never move a lead backwards. (OFFER row should not get demoted to APPLIED
# by an older confirmation email that arrives later in our scan.)
_STATUS_RANK: dict[JobStatus, int] = {
    JobStatus.QUEUED: 0,
    JobStatus.SAVED: 1,
    JobStatus.APPLIED: 2,
    JobStatus.INTERVIEW: 3,
    JobStatus.OFFER: 4,
    JobStatus.DECLINED: 5,
    JobStatus.REJECTED_BY_THEM: 5,
    JobStatus.REJECTED_BY_ME: 5,
}

SYSTEM_PROMPT = """You are classifying personal Gmail messages to detect job-application activity.

For the message you receive, decide:
  1. Is this email about a SPECIFIC job application the user submitted (or a
     specific role they're being recruited for)?
  2. If yes, extract: company name, role title, and the status signal.

Status signals (pick exactly one):
  APPLIED   — confirmation that the user's application was received
  INTERVIEW — scheduling or holding an interview / phone screen / take-home
  OFFER     — offer letter or terms discussion
  REJECTED  — employer declined to move forward
  NONE      — not application activity (job alert digest, newsletter, marketing, etc.)

Return ONLY a JSON object with this exact shape (no prose, no markdown):

{
  "is_application_activity": true | false,
  "company": "Acme Corp" | null,
  "role": "Senior Business Development Manager" | null,
  "signal": "APPLIED" | "INTERVIEW" | "OFFER" | "REJECTED" | "NONE",
  "confidence": 0.0-1.0
}

Be conservative: prefer is_application_activity=false + signal=NONE when in doubt."""

# Query terms that catch most application activity without flooding the inbox.
# Each line is one OR-clause inside Gmail's q syntax.
GMAIL_QUERY_TERMS = [
    'subject:"thank you for applying"',
    'subject:"application received"',
    'subject:"your application"',
    'subject:"we received your application"',
    'subject:"received your application"',
    'subject:"application to"',
    'subject:"applied to"',
    'subject:"next steps"',
    'subject:"next step"',
    'subject:"interview"',
    'subject:"your interview"',
    'subject:"invitation"',
    'subject:"calendar invite"',
    'subject:"video interview"',
    'subject:"final interview"',
    'subject:"phone screen"',
    'subject:"chat with"',
    'subject:"connect with"',
    'subject:"schedule a"',
    'subject:"introduce you to"',
    'subject:"recruiter"',
    'subject:"reaching out"',
    'subject:"opportunity at"',
    'subject:"offer"',
    'subject:"unfortunately"',
    'subject:"will not be moving forward"',
    'subject:"position"',
    '"we have received your application"',
    '"thanks for applying"',
    '"thank you for your interest"',
]
EXCLUDE_SENDERS = [
    "jobalerts-noreply@linkedin.com",   # those are alerts, not application activity
    "noreply@kalibrr.com",
    "no-reply@kalibrr.com",
]


def build_gmail_query(since: datetime) -> str:
    """Build the Gmail q parameter — application-related terms OR'd, with date + sender filters."""
    or_clauses = " OR ".join(f"({t})" for t in GMAIL_QUERY_TERMS)
    excludes = " ".join(f"-from:{s}" for s in EXCLUDE_SENDERS)
    return f"({or_clauses}) after:{since.strftime('%Y/%m/%d')} {excludes}"


def list_messages(service: Any, query: str) -> list[str]:
    """Paginated Gmail messages.list. Returns message IDs only."""
    ids: list[str] = []
    page_token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"userId": "me", "q": query, "maxResults": 500}
        if page_token:
            kwargs["pageToken"] = page_token
        result = service.users().messages().list(**kwargs).execute()
        for m in result.get("messages", []):
            ids.append(m["id"])
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return ids


def classify_email(api_key: str, subject: str, body_text: str, sender: str | None) -> dict | None:
    """Classify an email via the LLM router (Anthropic or Groq). Returns parsed dict or None.

    `api_key` is kept for signature compatibility but ignored — the LLM router
    in src.llm reads its own provider key from env (ANTHROPIC_API_KEY or
    GROQ_API_KEY, whichever is set).
    """
    from src.llm import call_llm

    # Compose a compact "email card" for the model so token usage stays predictable.
    card = (
        f"From: {sender or 'unknown'}\n"
        f"Subject: {subject or '(no subject)'}\n\n"
        f"{(body_text or '').strip()[:8000]}"
    )
    # purpose=classification routes to LLM_PROVIDER_CLASSIFICATION when set.
    # Lets the scanner stay on local Ollama (small per-email cost, 30-min
    # cadence) while the importer offloads to a cloud API.
    text = call_llm(SYSTEM_PROMPT, card, max_tokens=512, purpose="classification")
    if text is None:
        return None
    try:
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.rstrip().endswith("```"):
                text = text.rsplit("```", 1)[0]
            text = text.strip()
        return json.loads(text)
    except Exception as exc:
        log.warning("classify_failed", error=str(exc))
        return None


# ----------------------------------------------------------------------------
# DB helpers — direct sync SQLAlchemy session (script-level, not via the API)
# ----------------------------------------------------------------------------


def _normalize(s: str) -> str:
    """Lowercase + strip + remove common corp suffixes for fuzzy matching."""
    s = (s or "").lower().strip()
    for suf in (" inc", " inc.", " llc", " ltd", " ltd.", " pte", " pte.", " corp", " corp.", " gmbh", " sa", ", inc", ", llc"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    return s.strip()


async def find_lead_match(session, company: str, role: str | None) -> Job | None:
    """Fuzzy-match a (company, role) pair against existing leads.

    Returns the best matching Job row when:
      - company normalized-equals OR company fuzz.ratio >= 85
      - role substring-overlaps (or role is None)

    Tie-breaker: most recent created_at.
    """
    if not company:
        return None
    company_n = _normalize(company)

    rows = (await session.execute(select(Job).order_by(Job.created_at.desc()))).scalars().all()
    candidates: list[tuple[int, Job]] = []
    for j in rows:
        j_company_n = _normalize(str(j.company or ""))
        if not j_company_n:
            continue
        if j_company_n == company_n:
            score = 100
        else:
            score = fuzz.ratio(company_n, j_company_n)
        if score < 85:
            continue
        if role:
            role_n = _normalize(role)
            title_n = _normalize(str(j.title or ""))
            # Soft role match — overlap in either direction, otherwise skip
            if role_n not in title_n and title_n not in role_n and fuzz.partial_ratio(role_n, title_n) < 70:
                continue
        candidates.append((score, j))

    if not candidates:
        return None
    candidates.sort(key=lambda t: (-t[0], -(t[1].created_at.timestamp() if t[1].created_at else 0)))  # type: ignore[union-attr]
    return candidates[0][1]


async def already_processed(session, message_id: str) -> bool:
    """Idempotency check — has this Gmail message_id already produced an INBOX_DETECTED row?"""
    res = await session.execute(
        select(AuditLogEntry).where(
            AuditLogEntry.event == AuditEvent.INBOX_DETECTED.value,
            AuditLogEntry.details.like(f'%"message_id": "{message_id}"%'),
        )
    )
    return res.scalar_one_or_none() is not None


async def apply_event_to_lead(
    session,
    *,
    job: Job,
    target: JobStatus,
    message_id: str,
    company: str,
    role: str | None,
    confidence: float,
) -> str:
    """Update job.status if target is strictly forward of current; always audit.

    Returns one of: 'transitioned', 'no_change' (already at-or-past target),
    'audited_only' (status not updated for some reason but event recorded).
    """
    try:
        current = JobStatus(str(job.status))
    except ValueError:
        current = JobStatus.QUEUED

    target_rank = _STATUS_RANK.get(target, 0)
    current_rank = _STATUS_RANK.get(current, 0)

    details_payload = {
        "message_id": message_id,
        "from_status": current.value,
        "to_status": target.value,
        "detected_company": company,
        "detected_role": role,
        "confidence": confidence,
    }

    if target_rank > current_rank:
        job.status = target.value  # type: ignore[assignment]
        job.updated_at = datetime.utcnow()  # type: ignore[assignment]
        outcome = "transitioned"
    else:
        outcome = "no_change"

    audit = AuditLogEntry(
        job_id=str(job.id),
        source="gmail_inbox",
        event=AuditEvent.INBOX_DETECTED.value,
        reason=outcome,
        details=json.dumps(details_payload),
    )
    session.add(audit)
    return outcome


async def create_lead_from_event(
    session,
    *,
    target: JobStatus,
    message_id: str,
    company: str,
    role: str | None,
    confidence: float,
    posted_at: datetime | None = None,
) -> str:
    """Create a new Job row when no existing lead matches. Returns the new job_id.

    `posted_at` is the email's internalDate — used as a proxy for when the
    application activity happened, so the row shows up in the Inbox freshness
    filter rather than being hidden as "unknown date".
    """
    job_id = str(uuid.uuid4())
    url = f"mailto:gmail-inbox:{message_id}"  # placeholder URL; uniqueness via hash
    job = Job(
        id=job_id,
        url=url,
        url_hash=hash_url(url),
        title=(role or "Unknown role").strip(),
        title_normalized=_normalize(role or "unknown"),
        company=company.strip(),
        company_normalized=_normalize(company),
        location=None,
        location_normalized=None,
        source="gmail_inbox",
        apply_type=None,
        clean_jd=None,
        status=target.value,
        rejection_reason=None,
        posted_at=posted_at,
    )
    session.add(job)

    details_payload = {
        "message_id": message_id,
        "from_status": "(new)",
        "to_status": target.value,
        "detected_company": company,
        "detected_role": role,
        "confidence": confidence,
    }
    audit = AuditLogEntry(
        job_id=job_id,
        source="gmail_inbox",
        event=AuditEvent.INBOX_DETECTED.value,
        reason="created",
        details=json.dumps(details_payload),
    )
    session.add(audit)
    return job_id


async def run_scan(*, months: int, limit: int, dry_run: bool, db_path: str) -> dict:
    import asyncio  # noqa: F401 (kept for symmetry with async DB API)

    # Either provider works — pick whichever key is set.
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    groq_key = os.environ.get("GROQ_API_KEY", "")
    if not anthropic_key and not groq_key:
        print("ERROR: neither ANTHROPIC_API_KEY nor GROQ_API_KEY is set.", file=sys.stderr)
        return {"error": "no_api_key"}

    token_path = os.environ.get("GOOGLE_TOKEN_PATH", ".google_token.json")
    if not os.path.exists(token_path):
        print(f"ERROR: Gmail token not found at {token_path}.", file=sys.stderr)
        return {"error": "no_gmail_token"}

    since = datetime.utcnow() - timedelta(days=months * 31)
    print("=== Inbox scanner ===")
    print(f"  Window:  last {months} months (since {since.date()})")
    print(f"  DB:      {db_path}")
    print(f"  Dry run: {dry_run}")
    print()

    await init_db(db_path)
    session_factory = get_session_factory(db_path)

    service = get_gmail_service(token_path)
    query = build_gmail_query(since)
    print(f"Gmail query (truncated): {query[:120]}…\n")
    message_ids = list_messages(service, query)
    print(f"Found {len(message_ids)} candidate messages.\n")

    if limit and limit < len(message_ids):
        print(f"Limiting to first {limit} for this run.\n")
        message_ids = message_ids[:limit]

    stats: dict[str, int] = {
        "examined": 0, "skipped_already_processed": 0, "not_application": 0,
        "transitioned": 0, "no_change": 0, "created": 0, "low_confidence": 0,
        "errors": 0,
    }

    for i, msg_id in enumerate(message_ids, start=1):
        stats["examined"] += 1

        # 1. Idempotency check
        async with session_factory() as session:
            async with session.begin():
                if await already_processed(session, msg_id):
                    stats["skipped_already_processed"] += 1
                    continue

        # 2. Fetch body + subject + sender
        try:
            body = fetch_message_body(service, msg_id)
        except Exception as exc:
            log.warning("fetch_failed", message_id=msg_id, error=str(exc))
            stats["errors"] += 1
            continue

        # Email internal date → used as posted_at for new leads we create
        internal_ms = body.get("internal_date_ms")
        email_posted_at: datetime | None = None
        if internal_ms:
            try:
                email_posted_at = datetime.utcfromtimestamp(internal_ms / 1000)
            except (OverflowError, OSError, ValueError):
                email_posted_at = None

        # 3. Classify via Claude
        clf = classify_email(
            anthropic_key,
            subject=body.get("subject", "") or "",
            body_text=body.get("body_text", "") or "",
            sender=body.get("sender"),
        )
        if not clf:
            stats["errors"] += 1
            continue

        if not clf.get("is_application_activity"):
            stats["not_application"] += 1
            continue

        signal = str(clf.get("signal", "NONE")).upper()
        if signal == "NONE" or signal not in _SIGNAL_TO_STATUS:
            stats["not_application"] += 1
            continue

        confidence = float(clf.get("confidence", 0.0) or 0.0)
        if confidence < 0.55:
            stats["low_confidence"] += 1
            continue

        company = (clf.get("company") or "").strip()
        role = (clf.get("role") or "").strip() or None
        target = _SIGNAL_TO_STATUS[signal]

        # 4. Apply (or dry-run preview)
        if dry_run:
            print(
                f"  [dry] msg={msg_id[:12]} signal={signal} conf={confidence:.2f} "
                f"company={company!r} role={role!r}"
            )
            continue

        # Notification payload — built up during the DB write and sent AFTER
        # session.begin() exits so a Telegram failure can't rollback the
        # transition. Stays None if the lead has no company (nothing to ping).
        notify_payload: dict | None = None
        email_subject = (body.get("subject") or "").strip()

        async with session_factory() as session:
            async with session.begin():
                lead = await find_lead_match(session, company=company, role=role)
                if lead is not None:
                    # Capture old status BEFORE apply_event_to_lead mutates it
                    old_status_str = str(lead.status)
                    outcome = await apply_event_to_lead(
                        session,
                        job=lead,
                        target=target,
                        message_id=msg_id,
                        company=company,
                        role=role,
                        confidence=confidence,
                    )
                    stats[outcome] = stats.get(outcome, 0) + 1
                    # Ping for the matched event regardless of whether the
                    # status itself moved — every email is a step ("Final
                    # round invite", "Video interview complete", etc.) and
                    # the user wants to see each one.
                    notify_payload = {
                        "signal": signal,
                        "company": str(lead.company),
                        "role": str(lead.title) if lead.title else role,
                        "email_subject": email_subject,
                        "from_status": old_status_str if outcome == "transitioned" else None,
                        "new_status": str(lead.status),
                        "lead_url": (
                            str(lead.url)
                            if lead.url and not str(lead.url).startswith("mailto:")
                            else None
                        ),
                    }
                elif company:
                    await create_lead_from_event(
                        session,
                        target=target,
                        message_id=msg_id,
                        company=company,
                        role=role,
                        confidence=confidence,
                        posted_at=email_posted_at,
                    )
                    stats["created"] += 1
                    notify_payload = {
                        "signal": signal,
                        "company": company,
                        "role": role,
                        "email_subject": email_subject,
                        "from_status": "(new)",
                        "new_status": target.value,
                        "lead_url": None,
                    }
                else:
                    # Application activity with no company — skip rather than guess
                    stats["low_confidence"] += 1

        # 5. Telegram notification — after the session commits, so a send
        # failure can't rollback the transition. send_telegram is best-effort
        # (catches all exceptions internally), so this can't break the scan.
        if notify_payload is not None:
            try:
                from src.notify import (
                    format_inbox_event_card,
                    inline_keyboard_for_inbox_event,
                    send_telegram,
                )
                dashboard_url = os.environ.get("DASHBOARD_URL")
                card = format_inbox_event_card(
                    dashboard_url=dashboard_url,
                    **notify_payload,
                )
                markup = inline_keyboard_for_inbox_event(
                    lead_url=notify_payload.get("lead_url"),
                    dashboard_url=dashboard_url,
                )
                await send_telegram(card, reply_markup=markup)
            except Exception as exc:
                log.warning("notify_send_failed", error=str(exc))

        if i % 25 == 0 or i == len(message_ids):
            print(f"  [{i}/{len(message_ids)}] stats={stats}")
        time.sleep(0.2)

    print("\n=== Scan complete ===")
    print(f"  Stats: {stats}")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--months", type=int, default=12, help="History window (default 12)")
    parser.add_argument(
        "--limit", type=int, default=0, help="Max messages to process (0 = unlimited)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be updated without writing"
    )
    parser.add_argument(
        "--db-path", default=os.environ.get("DB_PATH", "data/jobs.db"), help="SQLite DB path"
    )
    args = parser.parse_args()

    import asyncio as _asyncio

    return 0 if _asyncio.run(
        run_scan(months=args.months, limit=args.limit, dry_run=args.dry_run, db_path=args.db_path)
    ) is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())

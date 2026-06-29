"""Telegram webhook receiver — handles button taps from lead notification messages.

Telegram posts to ``/telegram/webhook`` whenever the user taps an inline-keyboard
button. The callback_data string ("apply:<lead_id>", "save:<lead_id>",
"skip:<lead_id>") drives a forward-only status transition on the lead and edits
the original Telegram message to confirm the action.

Security: the webhook is publicly reachable (Telegram can't pass basic auth
headers), so we verify a shared secret token Telegram includes in the
``X-Telegram-Bot-Api-Secret-Token`` header. Set ``TELEGRAM_WEBHOOK_SECRET`` in
the env and pass the same value when calling Telegram's ``setWebhook`` API.
"""

from __future__ import annotations

import hmac
import json
import os
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.app import get_session
from src.audit_log import AuditEvent, write_audit
from src.notify import (
    answer_callback_query,
    edit_telegram_message,
    parse_callback_data,
)
from src.queue.models import Job, JobStatus, is_legal_crm_transition

log = structlog.get_logger()

router = APIRouter()


# verb → target status
_VERB_TO_STATUS: dict[str, JobStatus] = {
    "apply": JobStatus.APPLIED,
    "save":  JobStatus.SAVED,
    "skip":  JobStatus.REJECTED_BY_ME,
}


async def _verify_secret(x_telegram_bot_api_secret_token: str | None) -> None:
    """Reject calls that don't include the configured secret token.

    If TELEGRAM_WEBHOOK_SECRET is unset we skip verification (useful for local
    smoke testing). On a production deploy you should always set it.
    """
    expected = os.environ.get("TELEGRAM_WEBHOOK_SECRET")
    if not expected:
        return
    # Timing-safe comparison so a third party can't recover the secret by
    # measuring response latency. hmac.compare_digest is constant-time on
    # equal-length inputs.
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", expected):
        log.warning("telegram_webhook_bad_secret")
        raise HTTPException(status_code=403, detail="bad secret")


@router.post("/webhook")
async def telegram_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Telegram → here. Handles inline-button callback queries on lead cards."""
    await _verify_secret(x_telegram_bot_api_secret_token)

    update: dict[str, Any] = await request.json()

    # We only care about callback_query updates (button taps). Other update
    # types (messages, edits, etc.) are ignored with 200 so Telegram doesn't
    # keep retrying.
    cb = update.get("callback_query")
    if not cb:
        return JSONResponse(status_code=200, content={"status": "ignored"})

    callback_id = cb.get("id", "")
    data = cb.get("data", "") or ""
    message = cb.get("message", {}) or {}
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")

    verb, lead_id = parse_callback_data(data)
    target = _VERB_TO_STATUS.get(verb)

    if target is None or not lead_id:
        log.warning("telegram_bad_callback", data=data[:50])
        await answer_callback_query(callback_id, text="Unknown action")
        return JSONResponse(status_code=200, content={"status": "bad_callback"})

    # Find the lead + apply the transition (forward-only)
    async with session.begin():
        job = (
            await session.execute(select(Job).where(Job.id == lead_id))
        ).scalar_one_or_none()
        if job is None:
            await answer_callback_query(callback_id, text="Lead not found")
            return JSONResponse(status_code=200, content={"status": "not_found"})

        try:
            current = JobStatus(str(job.status))
        except ValueError:
            current = JobStatus.QUEUED

        if not is_legal_crm_transition(current, target):
            await answer_callback_query(
                callback_id,
                text=f"Can't move from {current.value} → {target.value}",
            )
            return JSONResponse(status_code=200, content={"status": "illegal"})

        # Apply
        job.status = target.value  # type: ignore[assignment]
        job.updated_at = datetime.utcnow()  # type: ignore[assignment]
        await write_audit(
            session,
            source="telegram",
            event=AuditEvent.STATUS_TRANSITION,
            job_id=lead_id,
            details=json.dumps({
                "from": current.value, "to": target.value, "trigger": "telegram_button",
            }),
        )

        # Capture fields we'll need outside the session
        job_title = str(job.title)
        job_company = str(job.company)
        job_url = str(job.url)

    # Confirmation toast + edit the original message
    toast = {
        "apply": "🚀 Marked Applied",
        "save":  "💾 Saved",
        "skip":  "⏭ Skipped",
    }[verb]
    await answer_callback_query(callback_id, text=toast)

    if chat_id is not None and message_id is not None:
        # Replace the card with a one-line confirmation; for "apply" include
        # the job URL so the user can still open it from history.
        if verb == "apply":
            new_text = (
                f"✅ <b>Applied</b> · {_html_escape(job_title)} @ {_html_escape(job_company)}\n"
                f'<a href="{_html_escape(job_url)}">Open job page →</a>'
            )
        elif verb == "save":
            new_text = (
                f"💾 <b>Saved</b> · {_html_escape(job_title)} @ {_html_escape(job_company)}"
            )
        else:
            new_text = (
                f"⏭ <b>Skipped</b> · {_html_escape(job_title)} @ {_html_escape(job_company)}"
            )

        await edit_telegram_message(chat_id, message_id, new_text)

    log.info(
        "telegram_callback_handled",
        lead_id=lead_id, verb=verb, from_=current.value, to=target.value,
    )
    return JSONResponse(status_code=200, content={"status": "ok"})


def _html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

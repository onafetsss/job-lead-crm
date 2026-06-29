"""Thin Telegram notification helpers — best-effort outbound alerts.

Sends messages to Stefano's chat (or a group) via the Telegram Bot API using
``httpx`` (already pinned in pyproject — no SDK dep). Reads the bot token and
chat id from the environment; when either is absent the call is a no-op so
callers (apply route, ingest route, scheduler) never fail because of a missing
alert.

This module also supports inline keyboards for action buttons (Apply / Save /
Skip on a lead) and editing previously sent messages — used by the
``/telegram/webhook`` handler when a button is tapped.

Security: bot token + chat id are read from env and only appear in the request;
structlog events log event name + HTTP status only, never the token, chat id,
or message text.
"""

from __future__ import annotations

import json
import os
from typing import Any, Final

import httpx
import structlog

log = structlog.get_logger()

_TELEGRAM_TIMEOUT: Final[float] = 10.0


def _api_base() -> str | None:
    """Return the bot API base URL, or None if env is missing."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    return f"https://api.telegram.org/bot{token}"


async def send_telegram(text: str, reply_markup: dict | None = None) -> dict | None:
    """Send a plain (or button-enriched) Telegram message. Best-effort, never raises.

    Args:
        text: Message body (HTML parse_mode).
        reply_markup: Optional Telegram reply markup dict. Use
            ``inline_keyboard_for_lead()`` to construct one for a lead row.

    Returns:
        The Telegram API response JSON on success (so callers can grab the
        ``message_id`` for later editing), or ``None`` on any failure.
    """
    api_base = _api_base()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not api_base or not chat_id:
        log.warning("telegram_env_missing")
        return None

    body: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        body["reply_markup"] = reply_markup

    try:
        async with httpx.AsyncClient(timeout=_TELEGRAM_TIMEOUT) as client:
            resp = await client.post(f"{api_base}/sendMessage", json=body)
        if 200 <= resp.status_code < 300:
            log.info("telegram_sent")
            return resp.json()
        log.warning("telegram_send_failed", status_code=resp.status_code)
    except Exception:
        log.warning("telegram_send_failed", status_code=None)
    return None


async def edit_telegram_message(
    chat_id: int | str,
    message_id: int,
    text: str,
    reply_markup: dict | None = None,
) -> bool:
    """Edit a previously sent Telegram message in place.

    Used by the webhook handler after a button is tapped — replaces the
    original lead card with a confirmation ("✅ Applied at <url>") and drops
    the action buttons.

    Returns True on success.
    """
    api_base = _api_base()
    if not api_base:
        return False
    body: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        body["reply_markup"] = reply_markup
    elif reply_markup is None:
        # explicit empty keyboard removes any buttons on edit
        body["reply_markup"] = {"inline_keyboard": []}
    try:
        async with httpx.AsyncClient(timeout=_TELEGRAM_TIMEOUT) as client:
            resp = await client.post(f"{api_base}/editMessageText", json=body)
        return 200 <= resp.status_code < 300
    except Exception:
        log.warning("telegram_edit_failed")
        return False


async def answer_callback_query(callback_query_id: str, text: str | None = None) -> bool:
    """Dismiss the loading spinner Telegram shows after a button tap.

    Required for good UX — without this, the user sees an indefinite spinner
    on the button. ``text`` is an optional toast shown briefly (no more than
    ~200 chars).
    """
    api_base = _api_base()
    if not api_base:
        return False
    body: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        body["text"] = text
    try:
        async with httpx.AsyncClient(timeout=_TELEGRAM_TIMEOUT) as client:
            resp = await client.post(f"{api_base}/answerCallbackQuery", json=body)
        return 200 <= resp.status_code < 300
    except Exception:
        log.warning("telegram_callback_answer_failed")
        return False


def inline_keyboard_for_lead(lead_id: str, dashboard_url: str | None = None) -> dict:
    """Build a 3-row inline keyboard for a lead notification:

      Row 1: Apply now (opens job URL via the existing /crm/leads/{id}/apply path,
             but we use a callback so the API can both open and mark APPLIED).
      Row 2: Save / Skip
      Row 3: Open in dashboard (optional, only when dashboard_url is set)

    Callback data is short ("apply:<id>", "save:<id>", "skip:<id>") to stay
    well within Telegram's 64-byte callback_data limit.
    """
    rows: list[list[dict]] = [
        [{"text": "🚀 Apply now", "callback_data": f"apply:{lead_id}"}],
        [
            {"text": "💾 Save",  "callback_data": f"save:{lead_id}"},
            {"text": "⏭ Skip",  "callback_data": f"skip:{lead_id}"},
        ],
    ]
    if dashboard_url:
        rows.append([{"text": "📊 Open in dashboard", "url": f"{dashboard_url}/crm/pipeline"}])
    return {"inline_keyboard": rows}


def format_lead_card(
    *,
    title: str,
    company: str,
    location: str | None,
    source: str,
    score: int,
    url: str,
    posted_at: str | None = None,
    jd_excerpt: str | None = None,
    header: str | None = None,
) -> str:
    """Format a single lead as an HTML Telegram message body.

    Used for instant pings (with ``header='🟢 New high-relevance lead'``) and
    inside the daily digest (no header, since the digest provides one).
    """
    parts: list[str] = []
    if header:
        parts.append(f"<b>{_escape(header)}</b> · score <b>{score}</b>")
        parts.append("")
    parts.append(f"<b>{_escape(title)}</b>")
    parts.append(_escape(f"{company}{' · ' + location if location else ''}"))
    meta_bits: list[str] = []
    if source:
        meta_bits.append(source.replace("gmail_", "").replace("_", " "))
    if posted_at:
        meta_bits.append(f"posted {posted_at[:10]}")
    if meta_bits:
        parts.append(f"<i>{_escape(' · '.join(meta_bits))}</i>")
    if jd_excerpt:
        parts.append("")
        parts.append(_escape(jd_excerpt[:200].strip() + ("…" if len(jd_excerpt) > 200 else "")))
    parts.append("")
    parts.append(f'<a href="{_escape(url)}">Open job page →</a>')
    return "\n".join(parts)


def _escape(s: str) -> str:
    """HTML-escape a string for Telegram's HTML parse_mode."""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_inbox_event_card(
    *,
    signal: str,
    company: str,
    role: str | None,
    email_subject: str | None,
    from_status: str | None,
    new_status: str,
    lead_url: str | None = None,
    dashboard_url: str | None = None,
) -> str:
    """Format an inbox-detected event card for Telegram.

    One card per Gmail message classified as application activity, so
    multi-round interview processes get a notification per email.

    Layout (tight, scannable in a notification stack):

        🟢 Interview · Acme
        Business Strategist
        Applied → Interview        ← only when both sides are real
        ┃ Email subject line       ← blockquote, supported since Bot API 7.0

    Open-job / Pipeline are surfaced as inline_keyboard URL buttons by the
    caller — they look cleaner than inline HTML links and give a clear tap
    target on mobile.
    """
    headline = {
        "INTERVIEW":        f"🟢 Interview · {company}",
        "OFFER":            f"🎉 Offer · {company}",
        "REJECTED":         f"🔴 Passed · {company}",
        "REJECTED_BY_THEM": f"🔴 Passed · {company}",
        "APPLIED":          f"📨 Applied · {company}",
    }.get(signal, f"🔔 {signal.replace('_', ' ').title()} · {company}")

    parts: list[str] = [f"<b>{_escape(headline)}</b>"]

    if role:
        parts.append(_escape(role))

    # Skip "(new)" pseudo-status — it's the create-from-inbox sentinel, not
    # a real prior status. Only show the transition when both sides are real.
    if (
        from_status
        and from_status.strip().lower() not in ("(new)", "new", "")
        and new_status
        and from_status.strip().lower() != new_status.strip().lower()
    ):
        from_label = from_status.replace("_", " ").title()
        to_label = new_status.replace("_", " ").title()
        parts.append(f"<i>{_escape(from_label)} → <b>{_escape(to_label)}</b></i>")

    if email_subject:
        parts.append(f"<blockquote>{_escape(email_subject[:200])}</blockquote>")

    return "\n".join(parts)


def inline_keyboard_for_inbox_event(
    lead_url: str | None = None,
    dashboard_url: str | None = None,
) -> dict | None:
    """Build a single-row URL button group for an inbox-event card.

    Returns None when neither URL is available, so callers can pass the
    result straight to send_telegram(reply_markup=...) without branching.
    """
    row: list[dict] = []
    if lead_url:
        row.append({"text": "🔗 Open job", "url": lead_url})
    if dashboard_url:
        row.append({"text": "📋 Pipeline", "url": f"{dashboard_url}/crm/pipeline"})
    if not row:
        return None
    return {"inline_keyboard": [row]}


def format_transition_card(
    *,
    title: str,
    company: str,
    location: str | None,
    from_status: str,
    to_status: str,
    url: str,
) -> str:
    """Format a status-transition card for Telegram (auto-detected from inbox).

    Used by scan_inbox_for_applications when a lead's status changes from an
    inbox-detected event (interview scheduled, offer received, etc.). The
    message says what changed and why, so the user can react fast.
    """
    headline = {
        "INTERVIEW":         f"🟢 Interview at {company}!",
        "OFFER":             f"🎉 Offer from {company}!",
        "REJECTED_BY_THEM":  f"❌ {company} passed",
        "DECLINED":          f"↩️ Declined {company}",
        "APPLIED":           f"📨 Application logged · {company}",
    }.get(to_status, f"🔔 Status update · {company}")

    from_label = from_status.replace("_", " ").title()
    to_label = to_status.replace("_", " ").title()

    parts = [
        f"<b>{_escape(headline)}</b>",
        "",
        f"<b>{_escape(title)}</b>",
        f"{_escape(from_label)} → <b>{_escape(to_label)}</b>",
    ]
    if location:
        parts.append(f"<i>{_escape(location)}</i>")
    parts.append("")
    parts.append(f'<a href="{_escape(url)}">Open job page →</a>')
    return "\n".join(parts)


def parse_callback_data(data: str) -> tuple[str, str]:
    """Parse a Telegram callback_data string ("verb:id") into (verb, lead_id)."""
    if ":" not in data:
        return ("", "")
    verb, _, lead_id = data.partition(":")
    return (verb, lead_id)

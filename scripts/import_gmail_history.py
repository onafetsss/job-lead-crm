"""One-shot Gmail history importer for the Job Lead CRM.

Pulls LinkedIn job-alert emails from the last N months, parses each via Claude
Haiku (same prompt as the n8n gmail-ingest workflow), and POSTs each extracted
lead to the local `/ingest/ingest-lead` endpoint. Idempotent — re-running adds
zero new rows because /ingest-lead dedupes on URL hash.

Usage:
    # Make sure the API is running:
    #   uv run uvicorn src.api.app:app --port 8000
    # Then:
    uv run python scripts/import_gmail_history.py --months 6

Requires:
    GOOGLE_TOKEN_PATH (default: .google_token.json) — Gmail OAuth token
    ANTHROPIC_API_KEY — Claude API key (~$1-2 for full 6-month import)
    API_BASE (default: http://localhost:8000) — local CRM API base URL
    API_KEY (optional) — only if the API has API_KEY set in its env
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# Make `src.` imports work when this script is run directly via `uv run python scripts/...`
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import httpx
import structlog
from dotenv import load_dotenv

from src.ingestion.gmail_client import (  # noqa: E402
    fetch_message_body,
    get_gmail_service,
)

load_dotenv()
log = structlog.get_logger()

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-haiku-4-5"
SYSTEM_PROMPT = (
    "Extract job listings from this email. Return a JSON object with a jobs "
    "array. Each job must have: title (string), company (string), location "
    "(string or null), url (string). Return only valid JSON, no other text."
)

# Built-in alert source presets. Each entry: (sender filter for Gmail's
# `from:`, source label written to the jobs.source column). The default
# preset name on the CLI is LinkedIn; pass --preset indeed for Indeed digests
# or `--sender ... --source ...` for anything custom.
ALERT_PRESETS: dict[str, tuple[str, str]] = {
    "linkedin": ("jobalerts-noreply@linkedin.com", "gmail_linkedin"),
    "indeed":   ("donotreply@match.indeed.com",    "gmail_indeed"),
}
LINKEDIN_SENDER = ALERT_PRESETS["linkedin"][0]

# Gmail message-id processing cache — avoids paying the LLM-extraction cost
# every poll cycle for messages we've already classified. Stored on the
# volume-mounted /data dir so it survives container rebuilds. Keyed per
# preset since LinkedIn + Indeed live in separate caches (no cross-contamination
# if Gmail filter rules change).
_DEFAULT_CACHE_DIR = Path(os.environ.get("GMAIL_PROCESSED_CACHE_DIR", "/data"))


def _cache_path_for(preset: str) -> Path:
    return _DEFAULT_CACHE_DIR / f".gmail_processed_{preset}.json"


def _load_processed_cache(preset: str) -> set[str]:
    """Load the set of already-processed Gmail message_ids for this preset."""
    path = _cache_path_for(preset)
    try:
        if path.exists():
            data = json.loads(path.read_text())
            return set(data) if isinstance(data, list) else set()
    except Exception as exc:  # noqa: BLE001 — cache load is best-effort
        log.warning("processed_cache_load_failed", preset=preset, error=str(exc))
    return set()


def _save_processed_cache(preset: str, cache: set[str]) -> None:
    """Persist the processed-message_ids set. Best-effort; never raises."""
    path = _cache_path_for(preset)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # sort so diffs are reviewable when debugging
        path.write_text(json.dumps(sorted(cache)))
    except Exception as exc:  # noqa: BLE001
        log.warning("processed_cache_save_failed", preset=preset, error=str(exc))


def extract_jobs_via_claude(api_key: str, body_text: str) -> list[dict[str, Any]]:
    """Parse a LinkedIn / Indeed alert email body into job objects via the LLM router.

    Despite the historical name, this now routes through src.llm.call_llm which
    picks between Anthropic and Groq based on env config. The api_key argument
    is kept for backward compatibility but is ignored — providers read their
    own env var.

    Returns an empty list on any parse failure.
    """
    from src.llm import call_llm

    if not body_text or not body_text.strip():
        return []

    # purpose=extraction lets ops pin a high-throughput provider (Groq /
    # Anthropic) for the importer via LLM_PROVIDER_EXTRACTION, independent
    # of the global LLM_PROVIDER. Critical when LLM_PROVIDER=ollama and the
    # local 2-core CPU can't keep up with 4096-token extractions.
    text = call_llm(SYSTEM_PROMPT, body_text, max_tokens=4096, purpose="extraction")
    if text is None:
        # call_llm already logged the provider/error
        return []

    # Strip ```json / ``` markdown code fences if present (Anthropic sometimes wraps)
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rsplit("```", 1)[0]
        cleaned = cleaned.strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as je:
        # Substring fallback — sometimes the model wraps JSON in prose
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1:
            log.warning("llm_no_json_in_output", excerpt=cleaned[:200])
            return []
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            log.warning(
                "llm_extract_failed",
                error=str(je),
                excerpt=cleaned[max(0, je.pos - 60) : je.pos + 60],
            )
            return []
    return parsed.get("jobs", []) or []


def post_lead(
    api_base: str,
    api_key: str | None,
    job: dict[str, Any],
    posted_at_iso: str | None = None,
    source: str = "gmail",
) -> str:
    """POST one extracted lead to /ingest/ingest-lead. Returns the response status string."""
    payload = {
        "url": job.get("url", "") or "",
        "title": job.get("title", "") or "",
        # Claude occasionally returns `null` for company on weird emails; the
        # schema requires a string, so coerce to empty rather than 422 the row.
        "company": job.get("company") or "",
        "location": job.get("location"),
        "source": source,
        "clean_jd": None,
        "apply_type": None,  # server-side fallback classifies LinkedIn URLs
        "posted_at": posted_at_iso,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key

    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{api_base}/ingest/ingest-lead", json=payload, headers=headers
            )
        if resp.status_code >= 400:
            log.warning("ingest_failed", status=resp.status_code, body=resp.text[:200])
            return "error"
        return str(resp.json().get("status", "unknown"))
    except Exception as exc:
        log.warning("ingest_exception", error=str(exc))
        return "error"


def list_messages_in_range(service: Any, sender: str, since: datetime) -> list[str]:
    """List all Gmail message IDs from `sender` since `since` date (paginated)."""
    since_str = since.strftime("%Y/%m/%d")
    query = f"from:{sender} after:{since_str}"
    log.info("gmail_query_start", query=query)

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
    log.info("gmail_query_done", message_count=len(ids))
    return ids


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--months", type=int, default=6, help="History window (default 6)")
    parser.add_argument(
        "--token-path",
        default=os.environ.get("GOOGLE_TOKEN_PATH", ".google_token.json"),
        help="Gmail OAuth token JSON path",
    )
    parser.add_argument(
        "--api-base",
        default=os.environ.get("API_BASE", "http://localhost:8000"),
        help="CRM API base URL",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max messages to process (0 = unlimited; useful for smoke testing)",
    )
    parser.add_argument(
        "--preset",
        choices=sorted(ALERT_PRESETS.keys()),
        default="linkedin",
        help="Built-in alert source preset (default linkedin). Sets --sender + --source.",
    )
    parser.add_argument(
        "--sender",
        default=None,
        help="Override the preset's Gmail `from:` sender filter (advanced).",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Override the preset's source label written to jobs.source (advanced).",
    )
    args = parser.parse_args()

    # Resolve preset → sender + source, with --sender / --source overrides
    preset_sender, preset_source = ALERT_PRESETS[args.preset]
    sender = args.sender or preset_sender
    source_label = args.source or preset_source

    # Either provider works — pick whichever key is set.
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    groq_key = os.environ.get("GROQ_API_KEY", "")
    if not anthropic_key and not groq_key:
        print("ERROR: neither ANTHROPIC_API_KEY nor GROQ_API_KEY is set.", file=sys.stderr)
        return 2

    if not os.path.exists(args.token_path):
        print(f"ERROR: Gmail token not found at {args.token_path}", file=sys.stderr)
        print("Run scripts/gmail_oauth.py to create one.", file=sys.stderr)
        return 2

    api_key = os.environ.get("API_KEY")  # optional
    since = datetime.utcnow() - timedelta(days=args.months * 31)

    print(f"=== Gmail history import ===")
    print(f"  Preset: {args.preset}")
    print(f"  Sender: {sender}")
    print(f"  Source label: {source_label}")
    print(f"  Window: last {args.months} months (since {since.date()})")
    print(f"  API:    {args.api_base}")
    print()

    service = get_gmail_service(args.token_path)
    all_message_ids = list_messages_in_range(service, sender, since)
    print(f"Found {len(all_message_ids)} matching messages in window.")

    # Skip Gmail message_ids we've already LLM-classified. This makes the
    # scheduled 5-min polls truly incremental: only NEW emails since the
    # previous run get an LLM call. Critical for Ollama (slow CPU inference)
    # where re-LLM-classifying the whole window each poll would burn hours.
    processed = _load_processed_cache(args.preset)
    new_message_ids = [m for m in all_message_ids if m not in processed]
    skipped_cached = len(all_message_ids) - len(new_message_ids)
    if skipped_cached:
        print(f"Skipping {skipped_cached} already-processed messages (cache hit).")
    if not new_message_ids:
        print("Nothing new to process. Done.")
        return 0
    message_ids = new_message_ids
    print(f"Processing {len(message_ids)} new messages.\n")

    if args.limit and args.limit < len(message_ids):
        print(f"Limiting to first {args.limit} messages for this run.\n")
        message_ids = message_ids[: args.limit]

    stats = {"queued": 0, "duplicate": 0, "rejected": 0, "error": 0, "skipped": 0}
    jobs_extracted = 0

    for i, msg_id in enumerate(message_ids, start=1):
        try:
            body = fetch_message_body(service, msg_id)
            body_text = body.get("body_text", "")
            internal_ms = body.get("internal_date_ms")
        except Exception as exc:
            log.warning("fetch_body_failed", message_id=msg_id, error=str(exc))
            stats["error"] += 1
            # Still mark as processed — a fetch error here is permanent for
            # this message; retrying every poll wastes Gmail quota.
            processed.add(msg_id)
            continue

        # Convert Gmail internalDate (ms since epoch) -> ISO 8601 for the API
        if internal_ms:
            try:
                posted_at_iso = datetime.utcfromtimestamp(internal_ms / 1000).isoformat()
            except (OverflowError, OSError, ValueError):
                posted_at_iso = None
        else:
            posted_at_iso = None

        jobs = extract_jobs_via_claude(anthropic_key, body_text)
        if not jobs:
            stats["skipped"] += 1
        else:
            jobs_extracted += len(jobs)
            for job in jobs:
                if not job.get("url"):
                    continue
                status = post_lead(
                    args.api_base, api_key, job,
                    posted_at_iso=posted_at_iso,
                    source=source_label,
                )
                stats[status] = stats.get(status, 0) + 1

        # Mark as processed AFTER attempting — even on LLM failure (no jobs
        # extracted) we don't want to re-pay the LLM cost on the next poll.
        # A bad email body won't suddenly parse on retry.
        processed.add(msg_id)

        if i % 10 == 0 or i == len(message_ids):
            print(
                f"  [{i}/{len(message_ids)}] extracted={jobs_extracted} "
                f"queued={stats['queued']} dup={stats['duplicate']} "
                f"rejected={stats['rejected']} err={stats['error']}"
            )
            # Checkpoint the cache periodically so a killed run doesn't
            # lose progress.
            _save_processed_cache(args.preset, processed)

        # Light rate-limit safety — avoid hammering Anthropic/Gmail
        time.sleep(0.3)

    # Final flush
    _save_processed_cache(args.preset, processed)

    print(f"\n=== Import complete ===")
    print(f"  Messages processed: {len(message_ids)} new (+ {skipped_cached} cached)")
    print(f"  Jobs extracted:     {jobs_extracted}")
    print(f"  Stats:              {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

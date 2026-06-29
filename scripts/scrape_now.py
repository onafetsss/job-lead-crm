"""One-shot scrape trigger — fires JobSpy (Indeed) + Kalibrr scrapers and
forwards every result to /ingest-lead.

Companion to scripts/import_gmail_history.py. The Gmail importer covers the
LinkedIn-alert side; this script covers the "other API / Kalibrr / direct
website" side of the goal. Both are designed to be re-runnable: /ingest-lead
dedupes on URL hash so re-running adds zero rows unless new postings appeared.

Usage:
    # API must be running at API_BASE (default http://localhost:8000)
    uv run python scripts/scrape_now.py

    # Customise:
    uv run python scripts/scrape_now.py --searches "Business Development" "Growth Marketing" \
        --jobspy-sites indeed --kalibrr-pages 3 --location "Manila, Philippines"
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import httpx  # noqa: E402
import structlog  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
log = structlog.get_logger()


def post_lead(client: httpx.Client, api_base: str, api_key: str | None, job: dict[str, Any], source: str) -> str:
    # Scraper-sourced leads use scrape time as posted_at — without this, the
    # Inbox freshness filter (default 14 days) hides them as "unknown date".
    payload = {
        "url": job.get("url", "") or "",
        "title": job.get("title", "") or "",
        "company": job.get("company") or "",
        "location": job.get("location"),
        "source": source,
        "clean_jd": job.get("description") or job.get("clean_jd") or None,
        "apply_type": None,
        "posted_at": datetime.utcnow().isoformat(),
    }
    if not payload["url"] or not payload["title"]:
        return "skipped"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    try:
        resp = client.post(f"{api_base}/ingest/ingest-lead", json=payload, headers=headers, timeout=15.0)
        if resp.status_code >= 400:
            log.warning("ingest_failed", status=resp.status_code, body=resp.text[:200])
            return "error"
        return str(resp.json().get("status", "unknown"))
    except Exception as exc:
        log.warning("ingest_exception", error=str(exc))
        return "error"


def run_jobspy_search(
    client: httpx.Client,
    api_base: str,
    api_key: str | None,
    search_term: str,
    location: str,
    sites: list[str],
    hours_old: int,
    results_wanted: int,
) -> dict[str, int]:
    """Call /scrape/scrape-jobspy then ingest each result. Returns ingest status counts."""
    print(f"\n→ JobSpy: '{search_term}' in '{location}' across {sites}")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    try:
        resp = client.post(
            f"{api_base}/scrape/scrape-jobspy",
            json={
                "search_term": search_term,
                "location": location,
                "results_wanted": results_wanted,
                "hours_old": hours_old,
                "site_names": sites,
            },
            headers=headers,
            timeout=120.0,
        )
        resp.raise_for_status()
    except Exception as exc:
        print(f"  ERROR: {exc}")
        return {"error": 1}

    data = resp.json()
    jobs = data.get("jobs", [])
    print(f"  scraped {len(jobs)} jobs")

    stats: dict[str, int] = {}
    for job in jobs:
        status = post_lead(client, api_base, api_key, job, source="indeed")
        stats[status] = stats.get(status, 0) + 1
    print(f"  ingest stats: {stats}")
    return stats


def run_kalibrr_search(
    client: httpx.Client,
    api_base: str,
    api_key: str | None,
    search_term: str,
    max_pages: int,
) -> dict[str, int]:
    """Call /scrape/scrape-kalibrr then ingest each result."""
    print(f"\n→ Kalibrr: '{search_term}' (up to {max_pages} pages)")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    try:
        resp = client.post(
            f"{api_base}/scrape/scrape-kalibrr",
            json={"search_term": search_term, "max_pages": max_pages},
            headers=headers,
            timeout=120.0,
        )
        resp.raise_for_status()
    except Exception as exc:
        print(f"  ERROR: {exc}")
        return {"error": 1}

    data = resp.json()
    jobs = data.get("jobs", [])
    print(f"  scraped {len(jobs)} jobs")

    stats: dict[str, int] = {}
    for job in jobs:
        status = post_lead(client, api_base, api_key, job, source="kalibrr")
        stats[status] = stats.get(status, 0) + 1
    print(f"  ingest stats: {stats}")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--searches",
        nargs="+",
        default=[
            "Business Development",
            "Growth Marketing",
            "Account Executive",
            "Sales Manager",
        ],
        help="Search terms to run (one scrape per source per term)",
    )
    parser.add_argument("--location", default="Philippines", help="JobSpy location")
    parser.add_argument(
        "--jobspy-sites",
        nargs="+",
        default=["indeed"],
        help="JobSpy site_names (indeed, linkedin, glassdoor, zip_recruiter)",
    )
    parser.add_argument("--results-wanted", type=int, default=25)
    parser.add_argument("--hours-old", type=int, default=720, help="Default 30 days")
    parser.add_argument("--kalibrr-pages", type=int, default=3)
    parser.add_argument(
        "--api-base",
        default=os.environ.get("API_BASE", "http://localhost:8000"),
    )
    parser.add_argument("--skip-jobspy", action="store_true")
    parser.add_argument("--skip-kalibrr", action="store_true")
    args = parser.parse_args()

    api_key = os.environ.get("API_KEY")

    print(f"=== Multi-source scrape ===")
    print(f"  API:       {args.api_base}")
    print(f"  Searches:  {args.searches}")
    print(f"  Location:  {args.location}")
    print(f"  JobSpy:    {'skip' if args.skip_jobspy else args.jobspy_sites}")
    print(f"  Kalibrr:   {'skip' if args.skip_kalibrr else f'up to {args.kalibrr_pages} pages'}")

    totals: dict[str, int] = {}
    with httpx.Client() as client:
        for term in args.searches:
            if not args.skip_jobspy:
                stats = run_jobspy_search(
                    client,
                    args.api_base,
                    api_key,
                    term,
                    args.location,
                    args.jobspy_sites,
                    args.hours_old,
                    args.results_wanted,
                )
                for k, v in stats.items():
                    totals[k] = totals.get(k, 0) + v
                # Be polite to scraping targets
                time.sleep(2.0)

            if not args.skip_kalibrr:
                stats = run_kalibrr_search(client, args.api_base, api_key, term, args.kalibrr_pages)
                for k, v in stats.items():
                    totals[k] = totals.get(k, 0) + v
                time.sleep(2.0)

    print(f"\n=== Combined totals ===")
    print(f"  {totals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

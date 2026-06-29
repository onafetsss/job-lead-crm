"""Relevance scoring for leads — shared between the CRM dashboard and the
ingest-time notification gate.

Pure-Python, no DB access. Score is 0-100ish; weights live here so changes
don't require migrations or schema awareness in callers.
"""

from __future__ import annotations

from datetime import datetime

# Priority-tier title fragments (case-insensitive substring match).
# Stefano's bread-and-butter roles get the highest title weight.
_PRIORITY_TITLES: list[str] = [
    "head of growth",
    "growth manager",
    "growth marketing",
    "business development",
    "account executive",
]
_STANDARD_TITLES: list[str] = [
    "b2b sales",
    "sales manager",
    "commercial manager",
    "partnerships manager",
    "revenue manager",
]


def compute_relevance(
    title: str,
    location: str | None,
    created_at: datetime | None,
) -> int:
    """Return a 0–100ish relevance score for a lead.

    Title match drives most of the score (priority > standard), with smaller
    bumps for seniority signals, preferred locations, and recency. Tunable by
    editing the constants above — no migrations or DB awareness needed.
    """
    score = 0
    title_lc = (title or "").lower()

    # Title tier — first matching tier wins
    if any(t in title_lc for t in _PRIORITY_TITLES):
        score += 50
    elif any(t in title_lc for t in _STANDARD_TITLES):
        score += 30
    else:
        score += 10  # passed eligibility but no priority hit

    # Seniority bump — matches Stefano's level
    if any(k in title_lc for k in ("head ", "vp ", "vice president", "director", "senior", "lead")):
        score += 10

    # Location — Manila/Philippines is the strongest signal
    loc_lc = (location or "").lower()
    if "manila" in loc_lc or "philippines" in loc_lc:
        score += 20
    elif "remote" in loc_lc or "worldwide" in loc_lc or "anywhere" in loc_lc:
        score += 15
    elif "apac" in loc_lc or "asia" in loc_lc or "singapore" in loc_lc:
        score += 10

    # Recency — taper from +20 (today) to 0 (30+ days old)
    if created_at is not None:
        days_old = max(0, (datetime.utcnow() - created_at).days)
        score += max(0, 20 - days_old)

    return score

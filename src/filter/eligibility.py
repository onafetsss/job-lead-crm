"""Pure eligibility filter function — no I/O, no database access."""

from dataclasses import dataclass

from src.filter.config_loader import EligibilityConfig


@dataclass
class FilterResult:
    passed: bool
    reason: str | None = None  # populated only when passed=False; matches CONTEXT.md D-03 format


def _normalize(text: str) -> str:
    """Lowercase and strip for consistent matching."""
    return text.lower().strip()


def check_eligibility(
    title: str,
    location: str | None,
    jd_text: str | None,
    config: EligibilityConfig,
) -> FilterResult:
    """Apply eligibility rules in order. First failing rule short-circuits.

    Rules applied in priority order:
      1. Title include check — must match at least one allowed pattern
      2. Title exclude check — reject if any excluded keyword is present
      3. JD keyword blocklist — reject if any blocked phrase in job description
      4a. Location blocked phrases in JD — reject if location-restricting language found
          (runs unconditionally — applies even when location is None)
      4b. Location allowlist — reject if not remote-eligible and location not in allowed list
          (only runs when location is not None — allowlist matching requires a location string)

    Returns:
        FilterResult(passed=True) if all rules pass.
        FilterResult(passed=False, reason=<underscore_code>) for first failing rule.
        Reason strings: "title_mismatch" | "location_mismatch" | "keyword_blocklist"
    """
    title_lower = _normalize(title)
    jd_lower = _normalize(jd_text or "")

    # 1. Title include check — must match at least one allowed pattern
    if not any(_normalize(kw) in title_lower for kw in config.roles.include):
        return FilterResult(passed=False, reason="title_mismatch")

    # 2. Title exclude check — reject if any excluded keyword is present
    for kw in config.roles.exclude:
        if _normalize(kw) in title_lower:
            return FilterResult(passed=False, reason="title_mismatch")

    # 3. JD keyword blocklist — reject if any blocked phrase in job description
    for phrase in config.keywords.blocklist:
        if _normalize(phrase) in jd_lower:
            return FilterResult(passed=False, reason="keyword_blocklist")

    # 4a. Location blocked phrases in JD — unconditional scan regardless of location field
    # Protects against US work-auth requirements even when the scraper omits the location field.
    for phrase in config.location.blocked_phrases:
        if _normalize(phrase) in jd_lower:
            return FilterResult(passed=False, reason="location_mismatch")

    # 4b. Location allowlist check — only meaningful when a location string is available
    if location is not None:
        location_lower = _normalize(location)

        # Many LinkedIn alerts trim the "(Remote)" qualifier when Claude
        # extracts the country, leaving e.g. "Taiwan" instead of "Taiwan (Remote)".
        # Recover the remote signal by scanning the TITLE for remote/APAC hints —
        # if the title says "(Remote)", "(APAC)", "(Asia)", or "Remote -", the
        # role is remote-eligible even if the location field doesn't say so.
        _TITLE_REMOTE_HINTS = (
            "(remote)", "(remote -", "remote -",
            "(apac)", "(asia)", "(asia pacific)",
            "(global)", "(worldwide)", "(anywhere)",
        )
        title_signals_remote = any(hint in title_lower for hint in _TITLE_REMOTE_HINTS)

        location_signals_remote = "remote" in location_lower
        treat_as_remote = config.location.allow_remote and (
            location_signals_remote or title_signals_remote
        )

        if not treat_as_remote:
            if not any(
                _normalize(loc) in location_lower for loc in config.location.allowed_locations
            ):
                return FilterResult(passed=False, reason="location_mismatch")

    return FilterResult(passed=True)

"""Provider-agnostic LLM helper — routes to Anthropic, Groq, or local Ollama.

All three providers support a "system prompt + user message → text" shape,
and all three can produce reliable JSON output for the scanner + importer
scripts. This module hides the provider details behind a single
``call_llm()`` function so callers don't care which one is configured.

Selection (highest precedence first):
  - ``LLM_PROVIDER=anthropic|groq|ollama`` explicit override always wins.
  - ``OLLAMA_URL`` set → ollama (local inference, no key needed).
  - ``GROQ_API_KEY`` set → groq.
  - ``ANTHROPIC_API_KEY`` set → anthropic.
  - Nothing set → ``call_llm`` logs ``llm_no_key`` and returns None.

Provider trade-offs at a glance:
  - Anthropic: best accuracy, paid per token, sub-second latency.
  - Groq: free tier (~14k req/day on llama-3.1-8b-instant), sub-second
    latency, 30 RPM ceiling so bursts need backoff.
  - Ollama: free, no rate limits, runs on the box. CPU inference is slow
    (~15-30s per call on 2 cores) but reliable for daily-driver use.
"""

from __future__ import annotations

import os
import time

import httpx
import structlog

log = structlog.get_logger()

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Default to llama-3.1-8b-instant: free tier gives 14,400 req/day (vs 1,000
# for llama-3.3-70b-versatile) and ~30 RPM. The CRM's classification job
# (one short JSON output per email) is well below the 8b model's capability
# bar, and the 70b model's daily cap is too tight for a daily-driver inbox
# scanner. Override via GROQ_MODEL env if you want the bigger model back.
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")

# Free-tier RPM limits are ~30. Retry transparently on 429 (rate limited)
# instead of failing the whole batch on the first burst.
_GROQ_MAX_RETRIES = 5

# Ollama runs on the box (or in the same docker network). Default URL
# assumes a sibling container named ``stack-ollama`` on the n8n-net network.
# Override via OLLAMA_URL when the deployment differs (e.g. running on the
# host: ``http://host.docker.internal:11434/v1/chat/completions`` with
# extra_hosts mapping in compose).
OLLAMA_URL = os.environ.get(
    "OLLAMA_URL",
    "http://stack-ollama:11434/v1/chat/completions",
)
# llama3.2:3b is the recommended small model — fits comfortably in 4 GB
# RAM, ~15-30s per call on a 2-core CPU, plenty smart for email
# classification. ``phi3:mini`` or ``qwen2.5:3b`` are good alternatives.
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")


def _pick_provider(purpose: str | None = None) -> str:
    """Decide which provider to call based on env vars.

    A ``purpose`` lets specific scripts pin a provider regardless of the
    global default — used so the heavyweight Gmail importer routes to a
    cloud API (no local CPU) while the lightweight inbox classifier can
    stay on local Ollama. Resolution order:

      1. LLM_PROVIDER_<PURPOSE>  (e.g. LLM_PROVIDER_EXTRACTION=groq)
      2. LLM_PROVIDER            (global default)
      3. Auto-detect: ollama → groq → anthropic, whichever has credentials

    purpose is conventionally one of: ``extraction`` (Gmail/job importer)
    or ``classification`` (inbox scanner).
    """
    if purpose:
        per_purpose = os.environ.get(
            f"LLM_PROVIDER_{purpose.upper()}", ""
        ).lower().strip()
        if per_purpose in ("anthropic", "groq", "ollama"):
            return per_purpose

    explicit = os.environ.get("LLM_PROVIDER", "").lower().strip()
    if explicit in ("anthropic", "groq", "ollama"):
        return explicit
    # No explicit override — auto-detect by which credentials/URL is set.
    # Order chosen so the cheapest/most-local option wins when configured.
    if os.environ.get("OLLAMA_URL") and os.environ.get("OLLAMA_URL") != "":
        return "ollama"
    if os.environ.get("GROQ_API_KEY"):
        return "groq"
    return "anthropic"


def call_llm(
    system: str,
    user: str,
    max_tokens: int = 1024,
    purpose: str | None = None,
) -> str | None:
    """Call the configured LLM provider; return the raw text response or None on error.

    Synchronous (uses httpx.Client) because the existing scanner + importer
    scripts call it from non-async contexts. Ollama local inference is
    slower (~15-30s on CPU) but Anthropic/Groq are sub-second.

    Args:
        system: System / instruction prompt.
        user: User message (typically the email body or job-listing text).
        max_tokens: Output budget. Bump higher when the response will include
            many extracted items (e.g. 4096 for the LinkedIn-digest importer).
        purpose: Optional task tag (``extraction`` or ``classification``) that
            lets ops pin a specific provider per task via env vars. Without
            it, the global ``LLM_PROVIDER`` decides.

    Returns:
        The raw text from the LLM (caller parses JSON), or None on any error.
    """
    provider = _pick_provider(purpose)
    if provider == "ollama":
        return _call_ollama(system, user, max_tokens)
    if provider == "groq":
        return _call_groq(system, user, max_tokens)
    return _call_anthropic(system, user, max_tokens)


def _call_anthropic(system: str, user: str, max_tokens: int) -> str | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        log.warning("llm_no_key", provider="anthropic")
        return None
    try:
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(
                ANTHROPIC_URL,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": ANTHROPIC_MODEL,
                    "max_tokens": max_tokens,
                    "system": system,
                    "messages": [{"role": "user", "content": user[:30000]}],
                },
            )
        resp.raise_for_status()
        data = resp.json()
        return str(data["content"][0]["text"])
    except Exception as exc:
        log.warning("llm_call_failed", provider="anthropic", error=str(exc))
        return None


def _call_groq(system: str, user: str, max_tokens: int) -> str | None:
    api_key = os.environ.get("GROQ_API_KEY", "")
    if not api_key:
        log.warning("llm_no_key", provider="groq")
        return None

    payload = {
        "model": GROQ_MODEL,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user[:30000]},
        ],
        # JSON mode — guarantees valid JSON output (both our prompts ask for it).
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    last_error: str | None = None
    for attempt in range(_GROQ_MAX_RETRIES):
        try:
            with httpx.Client(timeout=60.0) as client:
                resp = client.post(GROQ_URL, headers=headers, json=payload)

            # Rate limit — honor Retry-After (Groq sends it in seconds). Cap
            # the wait so a misbehaving header doesn't stall the batch.
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                # Bound waits: 2s minimum to dodge instant retry storms,
                # 30s cap so worst-case a stuck batch finishes in ~2.5min.
                wait = max(2.0, min(retry_after, 30.0))
                if attempt < _GROQ_MAX_RETRIES - 1:
                    log.info(
                        "llm_rate_limited",
                        provider="groq",
                        wait_seconds=round(wait, 1),
                        attempt=attempt + 1,
                    )
                    time.sleep(wait)
                    continue
                log.warning("llm_rate_limit_exhausted", provider="groq")
                return None

            resp.raise_for_status()
            data = resp.json()
            return str(data["choices"][0]["message"]["content"])
        except Exception as exc:
            last_error = str(exc)
            # On non-429 transient errors, retry with linear backoff.
            if attempt < _GROQ_MAX_RETRIES - 1:
                time.sleep(1.0 * (attempt + 1))
                continue
            log.warning("llm_call_failed", provider="groq", error=last_error)
            return None
    return None


def _parse_retry_after(value: str | None) -> float:
    """Parse Groq's Retry-After header (seconds, possibly fractional)."""
    if not value:
        return 5.0
    try:
        return float(value)
    except ValueError:
        return 5.0


def _call_ollama(system: str, user: str, max_tokens: int) -> str | None:
    """Call a local Ollama server via its OpenAI-compatible /v1 endpoint.

    Ollama exposes ``/v1/chat/completions`` with the same shape as OpenAI's
    API (and by extension Groq's) since v0.1.30, so the payload is
    near-identical to the Groq path. No API key — Ollama trusts whatever
    can reach the socket. Bind it to the docker network or localhost only;
    never expose 11434 to the public internet.

    Timeout is long (180s) because CPU inference can take 15-60s per
    request on a 2-core box. Caller is synchronous so we accept the wait.

    Returns the raw text content, or None on any error.
    """
    payload = {
        "model": OLLAMA_MODEL,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user[:30000]},
        ],
        # Both Ollama (via the OpenAI-compat layer) and most modern instruct
        # models honor this hint. If the model produces non-JSON anyway,
        # the import_gmail_history substring-fallback rescues it.
        "response_format": {"type": "json_object"},
        # Deterministic-ish output for classification tasks — we want
        # consistent JSON keys, not creative variation.
        "temperature": 0,
    }
    try:
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(OLLAMA_URL, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return str(data["choices"][0]["message"]["content"])
    except Exception as exc:
        log.warning("llm_call_failed", provider="ollama", error=str(exc))
        return None

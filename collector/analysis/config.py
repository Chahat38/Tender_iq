"""Settings for the on-demand analysis path.

Every knob is an environment variable with a safe default. The feature
flag ``TENDERSCOUT_ANALYSIS_ENABLED`` is OFF unless set to ``1``/``true``;
the API checks it before any work starts.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

#: Shown to the user whenever no source states a value.
NOT_FOUND = "Not found in accessible source documents."


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class AnalysisSettings:
    """Limits and switches for one analysis run."""

    #: Feature flag; the API refuses the endpoints while this is False.
    enabled: bool = False
    #: Largest document body we fetch, in bytes (default 25 MB).
    max_document_bytes: int = 25 * 1024 * 1024
    #: Request timeout for page and document fetches, in seconds.
    fetch_timeout: float = 30.0
    #: Highest number of documents fetched for one tender.
    max_documents: int = 20
    #: Pages read from one document.
    max_pages: int = 1000
    #: Characters of source page text kept (the page itself, not files).
    max_page_chars: int = 60_000
    #: Characters of one document's text sent to the model.
    max_document_chars: int = 120_000
    #: Characters of extracted source text sent to the analysis model.
    max_prompt_chars: int = 1_000_000
    #: Optional Playwright fallback (never in the scheduled crawl).
    playwright_fallback: bool = False
    #: A running job older than this is treated as stale and may be claimed.
    lock_seconds: int = 900
    #: Hosts always allowed besides the tender's own source family.
    extra_allowed_hosts: tuple[str, ...] = ()
    #: Ephemeral research session lifetime after the last activity.
    session_ttl_seconds: int = 3600
    #: Maximum Gemini tool-calling rounds for one tender research run.
    research_steps: int = 4
    #: Maximum extra relevant HTML pages fetched by the research agent.
    research_pages: int = 5
    #: Resolve every fetched host and reject private addresses. Real HTTP
    #: clients only; offline test doubles are never DNS-resolved.
    ssrf_dns_checks: bool = True
    #: Turn on the controlled tool-calling research loop. The API enables
    #: this by default; direct pipeline callers can keep the deterministic
    #: discovery path for offline compatibility.
    research_agent: bool = False
    #: Maximum characters of one tool result returned to the model.
    research_tool_chars: int = 12_000
    #: Maximum tool calls executed per model turn, a cost/runaway guard.
    research_max_calls_per_step: int = 4

    @classmethod
    def from_env(cls) -> AnalysisSettings:
        """Build settings from the environment."""
        extra = os.environ.get("TENDERSCOUT_ANALYSIS_ALLOWED_HOSTS", "")
        return cls(
            enabled=_env_bool("TENDERSCOUT_ANALYSIS_ENABLED", False),
            max_document_bytes=_env_int(
                "TENDERSCOUT_ANALYSIS_MAX_DOC_BYTES", 25 * 1024 * 1024
            ),
            fetch_timeout=float(
                os.environ.get("TENDERSCOUT_ANALYSIS_TIMEOUT", "30") or 30
            ),
            max_documents=_env_int("TENDERSCOUT_ANALYSIS_MAX_DOCS", 20),
            max_pages=_env_int("TENDERSCOUT_ANALYSIS_MAX_PAGES", 1000),
            max_prompt_chars=_env_int(
                "TENDERSCOUT_ANALYSIS_MAX_PROMPT_CHARS", 1_000_000
            ),
            playwright_fallback=_env_bool(
                "TENDERSCOUT_ANALYSIS_PLAYWRIGHT", False
            ),
            lock_seconds=_env_int("TENDERSCOUT_ANALYSIS_LOCK_SECONDS", 900),
            extra_allowed_hosts=tuple(
                host.strip().lower() for host in extra.split(",") if host.strip()
            ),
            session_ttl_seconds=max(
                60, _env_int("TENDERSCOUT_SESSION_TTL_SECONDS", 3600)
            ),
            research_steps=max(
                1, min(8, _env_int("TENDERSCOUT_RESEARCH_STEPS", 4))
            ),
            research_pages=max(
                0, min(20, _env_int("TENDERSCOUT_RESEARCH_PAGES", 5))
            ),
            ssrf_dns_checks=_env_bool("TENDERSCOUT_ANALYSIS_DNS_CHECK", True),
            research_agent=_env_bool("TENDERSCOUT_RESEARCH_AGENT", False),
            research_tool_chars=max(
                1_000, _env_int("TENDERSCOUT_RESEARCH_TOOL_CHARS", 12_000)
            ),
            research_max_calls_per_step=max(
                1, min(12, _env_int("TENDERSCOUT_RESEARCH_MAX_CALLS", 4))
            ),
        )

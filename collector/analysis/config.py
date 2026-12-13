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
    max_documents: int = 12
    #: Pages read from one document.
    max_pages: int = 120
    #: Characters of source page text kept (the page itself, not files).
    max_page_chars: int = 60_000
    #: Characters of one document's text sent to the model.
    max_document_chars: int = 120_000
    #: Optional Playwright fallback (never in the scheduled crawl).
    playwright_fallback: bool = False
    #: Hosts always allowed besides the tender's own source family.
    extra_allowed_hosts: tuple[str, ...] = ()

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
            max_documents=_env_int("TENDERSCOUT_ANALYSIS_MAX_DOCS", 12),
            max_pages=_env_int("TENDERSCOUT_ANALYSIS_MAX_PAGES", 120),
            playwright_fallback=_env_bool(
                "TENDERSCOUT_ANALYSIS_PLAYWRIGHT", False
            ),
            extra_allowed_hosts=tuple(
                host.strip().lower() for host in extra.split(",") if host.strip()
            ),
        )

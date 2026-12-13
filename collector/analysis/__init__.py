"""On-demand tender analysis: one tender, its page, its documents.

Nothing here runs in the scheduled crawl. A user opens one tender and
asks for an analysis; this package fetches that tender's ``source_url``,
finds its document links, reads them, extracts structured fields with
page-level evidence and answers questions from that material only.
"""

from __future__ import annotations

from .config import AnalysisSettings
from .pipeline import analyze_opportunity, tender_chat

__all__ = ["AnalysisSettings", "analyze_opportunity", "tender_chat"]

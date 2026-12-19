"""Source-relevance scoring for the on-demand research agent.

The collector visits a tender's own source, not the whole website. This
module keeps that rule explicit: links are scored against procurement
terms and the tender's own title, unrelated navigation is dropped, and
document candidates are sorted before any fetch happens. It is a filter,
not an AI decision maker; Gemini can still ask for a specific page later.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .discover import DocumentCandidate
from .fetch_docs import host_allowed

_RELEVANT_TERMS = (
    "tender",
    "bid",
    "procurement",
    "notice",
    "advertisement",
    "document",
    "download",
    "attachment",
    "sbd",
    "boq",
    "rfp",
    "rft",
    "specification",
    "eligib",
    "qualification",
    "addendum",
    "addenda",
    "amend",
    "corrigend",
    "clarif",
    "submission",
    "schedule",
    "annexure",
    "annex",
    "evaluation",
    "award",
    "terms of reference",
    "scope of work",
)

_IRRELEVANT_TERMS = (
    "login",
    "logout",
    "sign in",
    "sign up",
    "register",
    "home",
    "contact us",
    "about us",
    "privacy",
    "sitemap",
    "advertisement policy",
    "facebook",
    "twitter",
    "linkedin",
    "youtube",
    "newsletter",
    "career",
    "gallery",
)

_DOCUMENT_EXTENSIONS = (
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".csv",
    ".txt",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class RelevantPage:
    """A non-document page worth fetching during research."""

    url: str
    label: str | None
    score: int


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def relevance_score(
    url: str,
    *,
    label: str | None = None,
    context: str = "",
    title: str = "",
) -> int:
    """Higher means more likely to be about this tender. Never negative."""
    combined = " ".join(
        part for part in (url, label or "", context) if part
    ).lower()
    lowered = combined
    title_terms = {term for term in _tokens(title) if len(term) > 4}
    score = 0
    for term in _RELEVANT_TERMS:
        if term in lowered:
            score += 3
    for term in _IRRELEVANT_TERMS:
        if term in lowered:
            score -= 4
    if any(extension in lowered for extension in _DOCUMENT_EXTENSIONS):
        score += 5
    if title_terms:
        hits = len(title_terms & _tokens(combined))
        score += min(6, hits * 2)
    if urlsplit(url).scheme not in ("http", "https"):
        return 0
    return max(0, score)


def relevant_links(
    html: str,
    base_url: str,
    *,
    allowed_hosts: set[str],
    title: str = "",
    max_links: int = 10,
) -> list[RelevantPage]:
    """Relevant, same-source HTML links from one page, best first.

    Document-looking anchors are excluded here: those are handled by the
    document discovery engine. Tracking, navigation and external links
    never enter the research queue.
    """
    soup = BeautifulSoup(html or "", "lxml")
    found: list[RelevantPage] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        lowered_href = href.lower()
        if lowered_href.startswith(("javascript:", "mailto:", "tel:", "data:")):
            continue
        absolute = urljoin(base_url, href)
        if absolute in seen or not host_allowed(absolute, allowed_hosts):
            continue
        seen.add(absolute)
        if any(extension in absolute.lower() for extension in _DOCUMENT_EXTENSIONS):
            continue
        label = anchor.get_text(" ", strip=True) or None
        score = relevance_score(absolute, label=label, title=title)
        if score < 3:
            continue
        found.append(RelevantPage(absolute, label, score))
    found.sort(key=lambda item: item.score, reverse=True)
    return found[:max_links]


def prioritize_documents(
    candidates: list[DocumentCandidate],
    *,
    title: str = "",
    page_text: str = "",
) -> list[DocumentCandidate]:
    """Stable relevance ordering; obvious noise goes last, not away."""
    scored: list[tuple[int, int, DocumentCandidate]] = []
    for index, candidate in enumerate(candidates):
        score = relevance_score(
            candidate.url,
            label=candidate.label,
            context=f"{candidate.reason} {page_text[:2000]}",
            title=title,
        )
        scored.append((score, index, candidate))
    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    # Documents with no relevant signal at all stay available but last:
    # an adapter may know more than the URL text does.
    return [candidate for _score, _index, candidate in scored]

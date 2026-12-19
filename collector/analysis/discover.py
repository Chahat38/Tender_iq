"""Stage 1: read the tender's own page and list its document candidates.

The URL always comes from the stored opportunity row; the caller passes
an id, never a URL. Fetching goes through the adapter (and therefore
through :class:`~http_client.PoliteClient`), so robots.txt stays final.

Output of this stage:

* ``text``: the page's readable text (for the chat corpus);
* ``fields``: label/value pairs the page states (untrusted, unparsed);
* ``candidates``: document links with the label shown on the page, a
  kind (``pdf``/``download endpoint``/``embedded viewer``) and the reason
  the link matched.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from adapters.detail_generic import (
    DOWNLOAD_TEXT_RE,
    embedded_ignored,
    looks_like_document,
)
from bs4 import BeautifulSoup
from http_client import RobotsDisallowedError, RobotsUnavailableError
from models import RawListing

from .config import AnalysisSettings

logger = logging.getLogger(__name__)

#: Tags whose text is never page content.
_SKIP_TAGS = ("script", "style", "noscript", "nav", "footer", "header", "aside")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_BLANKS_RE = re.compile(r"\n{3,}")


class DiscoveryError(RuntimeError):
    """The tender page could not be read (robots refusal or empty page)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class DocumentCandidate:
    """One document link found on the tender page."""

    url: str
    label: str | None
    kind: str
    reason: str


@dataclass
class Discovery:
    """Everything stage 1 read from one tender page."""

    source_url: str
    final_url: str
    text: str
    html: str = ""
    fields: list[tuple[str, str]] = field(default_factory=list)
    candidates: list[DocumentCandidate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    access_status: str | None = None
    access_reason: str | None = None


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = _SPACE_RE.sub(" ", str(value)).strip()
    return text or None


def html_text(html: str, *, cap: int = 60_000) -> str:
    """Return readable text of a page, tags and boilerplate removed."""
    soup = BeautifulSoup(html or "", "lxml")
    for tag in soup.find_all(_SKIP_TAGS):
        tag.decompose()
    raw = soup.get_text("\n", strip=True)
    text = _BLANKS_RE.sub("\n\n", raw)
    return text[:cap]


def label_value_fields(html: str, *, cap: int = 200) -> list[tuple[str, str]]:
    """Collect label/value pairs the page states.

    Sources: ``<dl><dt>``/``<dd>`` pairs, table header cells with the
    sibling cell on the same row, and ``<th>`` followed by ``<td>``. The
    values are raw page text; nothing is interpreted.
    """
    soup = BeautifulSoup(html or "", "lxml")
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(label: object, value: object) -> None:
        label_text, value_text = _clean(label), _clean(value)
        if not label_text or not value_text or len(label_text) > 60:
            return
        if len(label_text.split()) > 6 or len(value_text) > 600:
            return
        key = (label_text.lower().rstrip(":"), value_text)
        if key in seen:
            return
        seen.add(key)
        pairs.append(key)

    for dt in soup.find_all("dt"):
        sibling = dt.find_next_sibling("dd")
        if sibling is not None:
            add(dt.get_text(" ", strip=True), sibling.get_text(" ", strip=True))

    for row in soup.find_all("tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) >= 2 and cells[0].name == "th":
            add(
                cells[0].get_text(" ", strip=True),
                cells[1].get_text(" ", strip=True),
            )
        for index, cell in enumerate(cells[:-1]):
            if cell.name == "th" and cells[index + 1].name == "td":
                add(
                    cell.get_text(" ", strip=True),
                    cells[index + 1].get_text(" ", strip=True),
                )

    for heading in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "strong"]):
        text = _clean(heading.get_text(" ", strip=True))
        if not text or len(text) > 60 or not text.endswith(":"):
            continue
        sibling = heading.find_next_sibling()
        if sibling is not None:
            add(text, sibling.get_text(" ", strip=True))

    # PPRA EPMS and similar card layouts: span.detail-label + value sibling.
    for label in soup.select(".detail-label"):
        sibling = label.find_next_sibling()
        if sibling is not None:
            add(label.get_text(" ", strip=True), sibling.get_text(" ", strip=True))

    return pairs[:cap]


def _kind(url: str) -> str:
    lowered = url.lower()
    if any(ext in lowered for ext in (".pdf", ".doc", ".docx", ".xls", ".xlsx")):
        return "file"
    if "?" in url:
        return "download endpoint"
    return "embedded viewer"


def _candidates(html: str, base_url: str) -> list[DocumentCandidate]:
    """Anchors that look like documents, then iframe/embed/object sources.

    Mirrors :func:`adapters.detail_generic.extract_document_urls` but keeps
    the label a user sees on the page, which the API returns.
    """
    soup = BeautifulSoup(html or "", "lxml")
    found: list[DocumentCandidate] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        absolute = urljoin(base_url, href)
        if urlsplit(absolute).scheme not in ("http", "https"):
            continue
        label = _clean(anchor.get_text(" ", strip=True))
        if not looks_like_document(absolute) and not (
            DOWNLOAD_TEXT_RE.search(label or "")
            and not absolute.rstrip("/") == base_url.rstrip("/")
        ):
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        found.append(
            DocumentCandidate(
                absolute,
                label,
                _kind(absolute),
                "link URL looks like a document",
            )
        )

    for tag in soup.find_all(["iframe", "embed", "object"]):
        raw = tag.get("data") if tag.name == "object" else tag.get("src")
        href = str(raw or "").strip()
        if not href or href.startswith("#"):
            continue
        absolute = urljoin(base_url, href)
        if urlsplit(absolute).scheme not in ("http", "https"):
            continue
        if embedded_ignored(absolute) or absolute in seen:
            continue
        seen.add(absolute)
        label = _clean(tag.get("title") or "") or "Embedded document viewer"
        found.append(
            DocumentCandidate(
                absolute,
                label,
                _kind(absolute),
                f"{tag.name} embeds a document viewer",
            )
        )

    return found


def linked_documents(html: str, base_url: str) -> list[DocumentCandidate]:
    """Document links inside an HTML viewer page (EPADS SBD download)."""
    soup = BeautifulSoup(html or "", "lxml")
    found: list[DocumentCandidate] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        absolute = urljoin(base_url, href)
        if urlsplit(absolute).scheme not in ("http", "https"):
            continue
        if not looks_like_document(absolute) or absolute in seen:
            continue
        seen.add(absolute)
        label = _clean(anchor.get_text(" ", strip=True))
        found.append(
            DocumentCandidate(
                absolute,
                label,
                _kind(absolute),
                "link inside the viewer page looks like a document",
            )
        )
    return found


def discover(
    opportunity: dict,
    *,
    adapter: object | None = None,
    client: object | None = None,
    settings: AnalysisSettings | None = None,
) -> Discovery:
    """Read one tender page.

    ``adapter`` is the source adapter when it has its own detail parser
    (PPRA EPMS, PTCL, PIA); its parsed document links are merged first.
    The HTML is fetched once through the same client either way, so the
    chat corpus also covers pages whose parser only returns links.
    """
    settings = settings or AnalysisSettings.from_env()
    source_url = str(opportunity.get("source_url") or "")
    if not source_url:
        raise DiscoveryError("the tender row has no source_url")

    http = client
    if http is None:
        from http_client import PoliteClient

        http = (getattr(adapter, "http", None) if adapter else None) or PoliteClient()

    from http_client import PoliteClient as _PoliteClient

    from .fetch_docs import source_family, validate_target_url

    try:
        validate_target_url(
            source_url,
            source_family(source_url, getattr(adapter, "base_url", None)),
            resolve_dns=isinstance(http, _PoliteClient),
        )
    except ValueError as exc:
        raise DiscoveryError(f"unsafe source URL: {exc}") from exc

    try:
        response = http.get(source_url)
    except (RobotsDisallowedError, RobotsUnavailableError) as exc:
        raise DiscoveryError(f"blocked by robots.txt: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - network failure is reported
        raise DiscoveryError(f"page fetch failed: {type(exc).__name__}: {exc}") from exc

    status = int(getattr(response, "status_code", 0) or 0)
    if status >= 400:
        raise DiscoveryError(f"page returned HTTP {status}")

    html = getattr(response, "text", "") or ""
    final_url = str(getattr(response, "url", source_url) or source_url)
    candidates = _candidates(html, final_url)

    notes: list[str] = []
    if adapter is not None and getattr(adapter, "supports_detail_enrichment", None):
        try:
            if adapter.supports_detail_enrichment():
                # Prefer an HTML-only parser: the page is already in hand,
                # so a second fetch (through a different client, bypassing
                # the injected test/policy client) is unnecessary and can
                # duplicate candidates. Adapters that need their own
                # detail URL still use enrich_listing() as before.
                html_parser = getattr(adapter, "document_urls_from_html", None)
                if callable(html_parser):
                    urls = list(html_parser(html, final_url) or [])
                else:
                    detail = adapter.enrich_listing(
                        RawListing(
                            external_id=str(opportunity.get("external_id") or ""),
                            url=source_url,
                        )
                    )
                    urls = list(getattr(detail, "document_urls", []) or [])
                known = {candidate.url for candidate in candidates}
                for url in urls:
                    if url in known:
                        continue
                    known.add(url)
                    candidates.append(
                        DocumentCandidate(
                            url,
                            None,
                            _kind(url),
                            "the source's own detail parser found this link",
                        )
                    )
                if urls:
                    notes.append(f"adapter parser returned {len(urls)} document link(s)")
        except Exception as exc:  # noqa: BLE001 - parser is a bonus
            logger.warning("adapter detail parser failed: %s", exc, exc_info=True)
            notes.append(f"adapter parser failed: {type(exc).__name__}")

    text = html_text(html, cap=settings.max_page_chars)
    from .fetch_docs import page_gate

    gate = page_gate(html)
    if not text and gate is None:
        raise DiscoveryError("the page has no readable text")

    return Discovery(
        source_url=source_url,
        final_url=final_url,
        text=text,
        html=html,
        fields=label_value_fields(html),
        candidates=candidates[: settings.max_documents * 3],
        notes=notes,
        access_status=gate[0] if gate else None,
        access_reason=gate[1] if gate else None,
    )

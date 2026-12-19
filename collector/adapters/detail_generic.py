"""Generic detail-page extractor for adapters without their own parser.

Opt-in (`--generic-detail`, default off). It is used **only** for adapters
that do not override :meth:`~base.SourceAdapter.fetch_opportunity`; PPRA
EPMS and PTCL keep their hand-written detail parsers.

Rules this module keeps:

* several listings sharing one URL usually means a listing page, not a
  detail page -> no fetch;
* a URL that points at a document (``.pdf`` and friends) -> no fetch;
* the site root -> no fetch;
* offline mode -> no network at all;
* values are read from the page, never invented. Dates, organization and
  location stay ``None`` here; only PPRA/PTCL parsers and the listing
  already state them, and a generic page is not trustworthy for them.

The merged result is produced by
:meth:`~base.SourceAdapter.merge_listing_with_detail`, which fills gaps
only: a non-empty listing value always wins, and the document lists are
unioned.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Iterable
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from models import NormalizedOpportunity, RawListing

#: A meta description shorter than this is a tagline, not a description.
MIN_META_DESCRIPTION = 25

#: A paragraph shorter than this is navigation, a label or a caption.
MIN_PARAGRAPH_DESCRIPTION = 60

#: Containers that usually hold the page's own content.
CONTENT_SELECTORS = ("main", "article", "[role='main']", "#content", ".content")

#: Elements whose text is never page content.
IGNORED_ANCESTORS = frozenset(
    {"nav", "header", "footer", "aside", "form", "script", "style", "noscript"}
)

#: File extensions that mean "this URL is the document, not a page".
DOCUMENT_RE = re.compile(
    r"\.(pdf|docx?|xlsx?|pptx?|zip|rar|7z|csv|odt|ods)(?:$|[?#])",
    re.IGNORECASE,
)

#: Download endpoints that carry the file in a query string instead of a
#: name, e.g. PPRA's ``/pdf?file=<base64>``. Without this the real
#: tender-document links would be missed.
DOWNLOAD_RE = re.compile(
    r"/(pdf|download|downloads|file|files|attachment|attachments|document|"
    r"documents)(?:/|\?)",
    re.IGNORECASE,
)

#: Anchor text that means "this link is a document" even when the URL has
#: no extension (for example "/getfile/123").
DOWNLOAD_TEXT_RE = re.compile(
    r"\b(download|attachment|attached|view\s+document|open\s+document)\b",
    re.IGNORECASE,
)

#: URL schemes that are never fetched.
_NON_HTTP_SCHEMES = frozenset({"mailto", "tel", "javascript", "data"})


def _clean(value: object) -> str | None:
    """Strip whitespace; return None for empty results."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def looks_like_document(url: str) -> bool:
    """Return True when the URL itself is a document, not a page."""
    return bool(DOCUMENT_RE.search(url) or DOWNLOAD_RE.search(url))


def shared_urls(listings: Iterable[RawListing]) -> frozenset[str]:
    """Return the URLs used by more than one listing.

    Several listings pointing at one URL is the signature of a listing or
    paging page. Fetching it once per row would repeat the same request
    and could store the wrong page as a tender detail.
    """
    counts = Counter(raw.url for raw in listings if raw.url)
    return frozenset(url for url, count in counts.items() if count > 1)


def generic_skip_reason(
    url: str | None,
    shared: frozenset[str] = frozenset(),
    *,
    offline: bool = False,
) -> str | None:
    """Return why a URL must not be fetched, or None when it may be.

    The reason is a short string for the debug log; it is not an error.
    """
    if offline:
        return "offline mode"
    if not url:
        return "listing has no URL"
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        return f"unsupported scheme {parsed.scheme!r}"
    if parsed.scheme in _NON_HTTP_SCHEMES:  # pragma: no cover - defensive
        return f"unsupported scheme {parsed.scheme!r}"
    if not parsed.netloc:
        return "URL has no host"
    if not parsed.path.strip("/"):
        return "site root"
    if looks_like_document(url):
        return "URL is a document, not a page"
    if url in shared:
        return "URL is shared by several listings (listing page)"
    return None


def _meta_description(soup: BeautifulSoup) -> str | None:
    """Read the page's own description meta tags, shortest path first."""
    for attrs in (
        {"property": "og:description"},
        {"name": "description"},
        {"name": "twitter:description"},
    ):
        tag = soup.find("meta", attrs=attrs)
        if tag is None:
            continue
        text = _clean(tag.get("content"))
        if text and len(text) >= MIN_META_DESCRIPTION:
            return text
    return None


def _paragraph_description(soup: BeautifulSoup) -> str | None:
    """Return the longest real paragraph on the page, or None."""
    root = None
    for selector in CONTENT_SELECTORS:
        root = soup.select_one(selector)
        if root is not None:
            break
    if root is None:
        root = soup
    best: str | None = None
    for paragraph in root.find_all("p"):
        if any(
            parent.name in IGNORED_ANCESTORS for parent in paragraph.parents
        ):
            continue
        text = _clean(paragraph.get_text(" ", strip=True))
        if text is None or len(text) < MIN_PARAGRAPH_DESCRIPTION:
            continue
        if best is None or len(text) > len(best):
            best = text
    return best


#: Elements that can carry a "Description" label.
LABEL_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6", "th", "dt", "legend")

#: A label longer than this is prose, not a field name.
MAX_LABEL_CHARS = 40


def _is_description_label(text: str) -> bool:
    """Whether an element's text is a field label for a description."""
    cleaned = text.strip().rstrip(":").strip().lower()
    return bool(cleaned) and len(cleaned) <= MAX_LABEL_CHARS and (
        cleaned == "description" or cleaned.endswith(" description")
    )


def _labelled_description(soup: BeautifulSoup) -> tuple[bool, str | None]:
    """Return ``(label found, value)`` for a labelled Description field.

    Verified on two real sites:

    * PPRA EPMS: ``<h6>Description</h6>`` followed by the text div;
    * GB PPRA: ``<th>Procurment Description</th><td>...</td>``.

    The label wins over meta tags. GB PPRA's ``<meta name="description">``
    is the site boilerplate ("Public Procurement Regulatory Authority"),
    so using it would store a wrong description for every tender.
    An empty labelled value is authoritative: the page states nothing.
    """
    for tag in soup.find_all(LABEL_TAGS):
        label_text = tag.get_text(" ", strip=True)
        if not _is_description_label(label_text):
            continue
        sibling = tag.find_next_sibling()
        if sibling is not None:
            text = _clean(sibling.get_text(" ", strip=True))
            return True, text
        parent = tag.parent
        if parent is not None:
            text = _clean(
                parent.get_text(" ", strip=True).replace(label_text, "", 1)
            )
            return True, text
        return True, None
    return False, None


def extract_description(html: str) -> str | None:
    """Return the page description, or None when the page states none.

    Order: a labelled Description field, then the longest real
    paragraph. The ``<meta description>`` / ``og:description`` tags are
    NOT used: on real pages (EPADS, PIA, PTCL) they hold the site's
    tagline ("Public Procurement Regulatory Authority", "Find your
    flights and exclusive deals"), not the tender.
    """
    soup = BeautifulSoup(html or "", "lxml")
    found, value = _labelled_description(soup)
    if found:
        return value
    return _paragraph_description(soup)


#: Embedded viewers on these hosts are tracking/ads/social widgets, never
#: a tender document.
_EMBED_IGNORED_HOSTS = (
    "googletagmanager.com", "google-analytics.com", "doubleclick.net",
    "youtube.com", "youtu.be", "facebook.com", "twitter.com", "google.com",
)


def _is_ignored_embed(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _EMBED_IGNORED_HOSTS)


def embedded_ignored(url: str) -> bool:
    """Public form of :func:`_is_ignored_embed` for other modules."""
    return _is_ignored_embed(url)


def extract_document_urls(html: str, base_url: str) -> list[str]:
    """Return absolute document links found in the page, in page order.

    ``<a href>`` links count when the URL looks like a document. An
    ``<iframe>``/``<embed>``/``<object>`` source counts on its own: a
    portal that embeds a viewer for the bidding document (EPADS puts
    ``pa.epads.gov.pk/.../sbd`` in an iframe) has no file extension to
    recognise, but the embed *is* the document. Tracking and social
    widgets are ignored.
    """
    soup = BeautifulSoup(html or "", "lxml")
    urls: list[str] = []
    for tag in soup.find_all(["a", "iframe", "embed", "object"]):
        if tag.name == "a":
            raw = tag.get("href")
        elif tag.name == "object":
            raw = tag.get("data")
        else:
            raw = tag.get("src")
        href = str(raw or "").strip()
        if not href or href.startswith("#"):
            continue
        parsed = urlsplit(href)
        if parsed.scheme in _NON_HTTP_SCHEMES:
            continue
        absolute = urljoin(base_url, href)
        if urlsplit(absolute).scheme not in ("http", "https"):
            continue
        if tag.name == "a":
            label = tag.get_text(" ", strip=True)
            if not looks_like_document(absolute) and not (
                DOWNLOAD_TEXT_RE.search(label or "")
                and not urlsplit(absolute).path.strip("/")
                == urlsplit(base_url).path.strip("/")
            ):
                continue
        elif _is_ignored_embed(absolute):
            continue
        urls.append(absolute)
    return list(dict.fromkeys(urls))


def normalize_generic_detail(
    html: str,
    *,
    source_url: str,
    source_name: str,
    external_id: str,
    title: str,
) -> NormalizedOpportunity:
    """Build the detail variant of one listing from a generic HTML page.

    Identity fields and the title come from the listing, so
    :meth:`~base.SourceAdapter.merge_listing_with_detail` accepts the
    result. Only the description and document links are read from the
    page; every other field stays ``None`` because a generic page cannot
    state it reliably.
    """
    return NormalizedOpportunity(
        title=title,
        organization=None,
        description=extract_description(html),
        source_url=source_url,
        source_name=source_name,
        published_at=None,
        deadline=None,
        location=None,
        province=None,
        sector=None,
        department=None,
        category=None,
        procurement_type=None,
        reference_number=None,
        document_urls=extract_document_urls(html, source_url),
        external_id=external_id,
    )

"""Label/value details read from a tender's own source page.

The source page is the authority for its details. Values are kept as
plain text exactly as the page states them; nothing is guessed. The
result is stored in ``opportunity_detail_fields`` and returned as
``fetched_details`` by ``GET /opportunities/{id}``.

Only a small allowlist of main columns is ever copied from these details
to the opportunity row, and only when the page value is clearer or newer.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from dateutil.tz import gettz

from .discover import label_value_fields

_SPACE_RE = re.compile(r"\s+")
_KARACHI_TZ = gettz("Asia/Karachi") or timezone.utc

#: Page labels -> canonical detail labels shown in the UI table.
_LABEL_MAP: dict[str, str] = {
    "organization name": "Organization",
    "organization": "Organization",
    "procuring agency": "Organization",
    "procurement authority": "Organization",
    "department": "Organization",
    "office name": "Office",
    "office": "Office",
    "office address": "Address",
    "address": "Address",
    "city": "City",
    "province": "Province",
    "location": "Location",
    "description": "Description",
    "procurement description": "Description",
    "procurment description": "Description",
    "detail": "Description",
    "procurement type": "Procurement Type",
    "procurment type": "Procurement Type",
    "tender type": "Procurement Type",
    "procurement category": "Category",
    "category": "Category",
    "sector": "Category",
    "procurement number": "Reference No.",
    "tender no": "Reference No.",
    "tender no / reference no / tender inquiry no": "Reference No.",
    "tender id": "Reference No.",
    "search engine #": "Reference No.",
    "reference number": "Reference No.",
    "reference no": "Reference No.",
    "procurment title": "Title",
    "procurement title": "Title",
    "tender title": "Title",
    "advertisement date": "Published Date",
    "publish date": "Published Date",
    "published date": "Published Date",
    "published": "Published Date",
    "closing date & time": "Closing Date & Time",
    "closing date": "Closing Date & Time",
    "closing date & time ": "Closing Date & Time",
    "opening time": "Opening Date & Time",
    "opening date": "Opening Date & Time",
    "opening date & time": "Opening Date & Time",
    "bid security": "Bid Security",
    "earnest money": "Bid Security",
    "document fee": "Document Fee",
    "tender document cost": "Document Fee",
    "tender document fee": "Document Fee",
    "document cost": "Document Fee",
    "tender fee": "Document Fee",
    "estimated cost": "Estimated Cost",
    "estimated value": "Estimated Cost",
    "estimated amount": "Estimated Cost",
    "budget": "Estimated Cost",
    "funding": "Funding",
    "funding source": "Funding",
    "contact person": "Contact",
    "contact email": "Contact Email",
    "contact phone": "Contact Phone",
    "contact": "Contact",
    "corrigendum": "Corrigendum",
    "corrigendum notes": "Corrigendum",
    "addendum": "Corrigendum",
    "procurement procedure": "Procurement Method",
    "method": "Procurement Method",
    "bid validity": "Bid Validity",
    "tender nature": "Tender Nature",
    "workflow type": "Workflow Type",
}

#: Canonical detail label -> opportunity column. Only these are copied.
_DETAIL_COLUMNS: dict[str, str] = {
    "Organization": "organization",
    "Title": "title",
    "Description": "description",
    "Procurement Type": "procurement_type",
    "Category": "category",
    "Published Date": "published_at",
    "Closing Date & Time": "deadline",
    "Location": "location",
    "City": "location",
    "Province": "province",
    "Reference No.": "reference_number",
}

_DATE_COLUMNS = frozenset({"published_at", "deadline"})

#: Fallback patterns for values published as prose rather than pairs.
_FALLBACKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Bid Security",
        re.compile(
            r"bid\s+security\s*[:\-]?\s*((?:rs\.?|pkr)?\s*[\d,]+(?:\.\d+)?"
            r"(?:\s*%\s*[^.\n]{0,60})?)",
            re.IGNORECASE,
        ),
    ),
    (
        "Document Fee",
        re.compile(
            r"(?:tender\s+document\s+(?:cost|fee|price)|document\s+fee|"
            r"tender\s+fee)\s*[:\-]?\s*((?:rs\.?|pkr)?\s*[\d,]+(?:\.\d+)?)",
            re.IGNORECASE,
        ),
    ),
    (
        "Estimated Cost",
        re.compile(
            r"(?:estimated\s+(?:cost|value|amount)|budget)\s*[:\-]?\s*"
            r"((?:rs\.?|pkr)?\s*[\d,]+(?:\.\d+)?(?:\s*(?:million|billion|lakh|crore))?)",
            re.IGNORECASE,
        ),
    ),
    (
        "Funding",
        re.compile(r"funding(?:\s+source)?\s*[:\-]\s*([^\n]{2,160})", re.IGNORECASE),
    ),
    (
        "Corrigendum",
        re.compile(
            r"(?:corrigendum|addendum)(?:\s+(?:no\.?|note|details))?\s*[:\-]\s*([^\n]{4,300})",
            re.IGNORECASE,
        ),
    ),
)


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = _SPACE_RE.sub(" ", str(value)).strip()
    return text or None


def _canonical_label(raw: str) -> str:
    key = _clean(raw) or ""
    key = key.rstrip(":").strip().lower()
    key = re.sub(r"\s+", " ", key)
    mapped = _LABEL_MAP.get(key)
    if mapped:
        return mapped
    # Keep an unknown but readable label, title-cased for the table.
    return key[:1].upper() + key[1:] if key else "Detail"


def _add(
    rows: list[dict[str, Any]],
    seen: set[str],
    label: str,
    value: str,
    source_url: str,
    fetched_at: str,
) -> None:
    if label in seen:
        return
    seen.add(label)
    rows.append(
        {
            "label": label,
            "value": value,
            "source_url": source_url,
            "fetched_at": fetched_at,
        }
    )


def _detail_label_pairs(html: str) -> list[tuple[str, str]]:
    """Read ``.detail-label`` / sibling value pairs (PPRA EPMS cards)."""
    soup = BeautifulSoup(html or "", "lxml")
    pairs: list[tuple[str, str]] = []
    for label_el in soup.select(".detail-label"):
        label = _clean(label_el.get_text(" ", strip=True))
        sibling = label_el.find_next_sibling()
        if not label or sibling is None:
            continue
        value = _clean(sibling.get_text(" ", strip=True))
        if value:
            pairs.append((label, value))
    return pairs


def extract_detail_fields(
    html: str,
    source_url: str,
    *,
    fetched_at: str | None = None,
) -> list[dict[str, Any]]:
    """Extract readable label/value details from one source page.

    Returns rows shaped for ``opportunity_detail_fields``. Unknown labels
    are kept as read; known labels use one canonical spelling so the UI
    table stays stable across sources.
    """
    stamp = fetched_at or datetime.now(timezone.utc).isoformat()
    raw_pairs: list[tuple[str, str]] = []
    raw_pairs.extend(_detail_label_pairs(html))
    raw_pairs.extend(label_value_fields(html))

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    contact_parts: list[str] = []
    for raw_label, raw_value in raw_pairs:
        label = _canonical_label(raw_label)
        value = _clean(raw_value)
        if not value or len(value) > 1200:
            continue
        if label in ("Contact", "Contact Email", "Contact Phone"):
            if value not in contact_parts:
                contact_parts.append(value)
            continue
        # A pure "Download" value is a link label, not a detail.
        if value.lower() in {"download", "view", "open"}:
            continue
        _add(rows, seen, label, value, source_url, stamp)
    if contact_parts:
        _add(rows, seen, "Contact", " · ".join(contact_parts[:4]), source_url, stamp)

    # Prose fallbacks only fill a label that no pair stated.
    text = BeautifulSoup(html or "", "lxml").get_text("\n", strip=True)
    for label, pattern in _FALLBACKS:
        if label in seen:
            continue
        match = pattern.search(text)
        if not match:
            continue
        value = _clean(match.group(1))
        if value:
            _add(rows, seen, label, value, source_url, stamp)
    return rows[:80]


def _parse_dt(value: Any) -> datetime | None:
    text = _clean(value)
    if not text:
        return None
    try:
        parsed = date_parser.parse(text, fuzzy=False)
    except (ValueError, OverflowError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_KARACHI_TZ)
    return parsed


def _normalize_date(value: str) -> str:
    parsed = _parse_dt(value)
    if parsed is None:
        return value
    return parsed.astimezone(timezone.utc).isoformat()


def plan_opportunity_changes(
    opportunity: dict[str, Any],
    details: list[dict[str, Any]],
) -> dict[str, tuple[Any, Any]]:
    """Decide which main columns a fetched details table may update.

    A gap is always filled. A date column only moves to a newer value
    (deadline) or a different, parseable page value (published date). A
    text column only changes when the page value is longer and contains
    the old one (clearer), so a shorter page snippet never wipes a fuller
    stored description.
    """
    changes: dict[str, tuple[Any, Any]] = {}
    for row in details:
        column = _DETAIL_COLUMNS.get(str(row.get("label") or ""))
        if not column:
            continue
        new_raw = _clean(row.get("value"))
        if not new_raw:
            continue
        old = opportunity.get(column)
        old_text = _clean(old)
        new_value: str = new_raw
        if column in _DATE_COLUMNS:
            new_dt = _parse_dt(new_raw)
            if new_dt is None:
                continue
            old_dt = _parse_dt(old_text)
            if old_dt is not None:
                if column == "deadline" and new_dt <= old_dt:
                    continue
                if column == "published_at" and new_dt == old_dt:
                    continue
            new_value = _normalize_date(new_raw)
            if old_text and old_text == new_value:
                continue
            changes[column] = (old, new_value)
            continue
        if not old_text:
            changes[column] = (old, new_value)
            continue
        if old_text == new_value:
            continue
        if len(new_value) >= len(old_text) and old_text.lower() in new_value.lower():
            changes[column] = (old, new_value)
    return changes


def source_link(url: str | None) -> str | None:
    """Return a safe http(s) source link (never a script/data URL)."""
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    return url

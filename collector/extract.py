"""Deterministic field extraction from tender document text.

Rules only: every value comes from a sentence the notice actually prints,
and every value keeps its page, source sentence, method and confidence.
Nothing is guessed. A field the text does not state is simply absent.

The rules are data at the top of this module so a correction is a
one-line change and the tests read like the tender text they cover.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

#: Reference number: the buyer's full tender number, never digits only.
_REFERENCE_RULES = (
    re.compile(
        r"(?:tender|bid|enquiry|ifb|rfp|reference|ref)\s*(?:no\.?|number|#)"
        r"\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/.\- #]{2,60})",
        re.IGNORECASE,
    ),
)

#: Closing date, with an optional time. The raw text is kept; the parsed
#: date/time is stored only when the notice states it.
_CLOSING_RULES = (
    re.compile(
        r"(?:closing|submission|deadline|bid opening|last date)"
        r"[^.\n]{0,80}?(?:on|by|before|is)?\s*"
        r"(\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}\s+[A-Za-z]+\s+\d{4})"
        r"(?:[^.\n]{0,40}?(?:at|,)\s*(\d{1,2}[:.]\d{2}\s*(?:am|pm)?))?",
        re.IGNORECASE,
    ),
)

_BID_SECURITY_RULES = (
    re.compile(
        r"(?:bid security|earnest money|emd)\b[^.\n]{0,80}?"
        r"((?:rs\.?|pkr)\s?[\d,]+(?:\.\d+)?|\d[\d,]{3,})",
        re.IGNORECASE,
    ),
)

_DOCUMENT_FEE_RULES = (
    re.compile(
        r"(?:document fee|tender fee|cost of (?:bidding )?documents?|"
        r"bid document(?:s)? (?:fee|cost))\b[^.\n]{0,60}?"
        r"((?:rs\.?|pkr)\s?[\d,]+(?:\.\d+)?)",
        re.IGNORECASE,
    ),
)

_FUNDING_RULES = (
    re.compile(
        r"\b(world bank|asian development bank|adb|undp|"
        r"government of pakistan|gop)\b",
        re.IGNORECASE,
    ),
)

_SUBMISSION_WORDS = re.compile(
    r"\b(submit|submission)\b", re.IGNORECASE
)
_SUBMISSION_METHODS = re.compile(
    r"\b(email|e-mail|online|sealed|envelope|courier|by hand|"
    r"registered post|portal)\b",
    re.IGNORECASE,
)

_ELIGIBILITY_WORDS = re.compile(
    r"\b(eligible|eligibility|qualification|qualified|experience)\b",
    re.IGNORECASE,
)

#: Fields this module can produce, in display order.
FIELD_ORDER = (
    "reference_number",
    "closing_date",
    "closing_time",
    "bid_security",
    "document_fee",
    "funding_source",
    "submission_method",
    "eligibility",
)


@dataclass(frozen=True)
class ExtractedField:
    """One value with the evidence that produced it."""

    field: str
    value: str
    page: int
    sentence: str
    method: str = "rule"
    confidence: float = 0.8


def _sentences(text: str) -> list[str]:
    """Split text into line-like units.

    Lines, not full stops, are the unit: tender text is full of
    abbreviations ("Tender No.", "Rs.") that a naive sentence splitter
    would cut in half and lose the value after them.
    """
    parts = re.split(r"\n+|(?<=;)\s+", text)
    return [part.strip() for part in parts if part.strip()]


def _clean_reference(value: str) -> str:
    """Trim a captured reference to the printed token.

    Letters, digits, slashes, dashes, dots, spaces and ``#`` are kept;
    a trailing punctuation mark or a following word such as "dated" is
    not part of the number.
    """
    token = value.strip().strip(",;:")
    token = re.split(
        r"\s+(?:dated|date|closing|submission)\b", token, maxsplit=1
    )[0]
    return token.strip(" ,;:")


def _parse_date(raw: str) -> str | None:
    """Return YYYY-MM-DD for a stated date, or None when unclear."""
    raw = raw.strip().replace(".", "/").replace("-", "/")
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", raw)
    if match:
        day, month, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000
        if 1 <= day <= 31 and 1 <= month <= 12:
            return f"{year:04d}-{month:02d}-{day:02d}"
        return None
    match = re.fullmatch(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", raw)
    if match:
        day, month_name, year = match.groups()
        months = {
            name: index
            for index, name in enumerate(
                (
                    "january", "february", "march", "april", "may", "june",
                    "july", "august", "september", "october", "november",
                    "december",
                ),
                start=1,
            )
        }
        month = months.get(month_name.lower())
        if month:
            return f"{int(year):04d}-{month:02d}-{int(day):02d}"
    return None


def _parse_time(raw: str | None) -> str | None:
    """Return HH:MM (24-hour) for a stated time, or None."""
    if not raw:
        return None
    match = re.search(r"(\d{1,2})[:.](\d{2})\s*(am|pm)?", raw, re.IGNORECASE)
    if not match:
        return None
    hour, minute, suffix = match.groups()
    hour_i = int(hour)
    if suffix:
        suffix = suffix.lower()
        if suffix == "pm" and hour_i < 12:
            hour_i += 12
        if suffix == "am" and hour_i == 12:
            hour_i = 0
    if 0 <= hour_i <= 23 and 0 <= int(minute) <= 59:
        return f"{hour_i:02d}:{minute}"
    return None


def extract_from_pages(
    pages: Iterable[dict[str, Any] | tuple[int, str]],
) -> dict[str, ExtractedField]:
    """Extract the supported fields from page-level text.

    ``pages`` is a list of ``{"page": n, "text": "..."}`` dicts (the
    shape stored in ``opportunity_documents.page_texts``) or
    ``(page_number, text)`` tuples. The first match per field wins.
    """
    found: dict[str, ExtractedField] = {}
    for item in pages:
        if isinstance(item, tuple):
            page_number, text = item
        else:
            page_number = int(item.get("page") or 1)
            text = str(item.get("text") or "")
        if not text.strip():
            continue
        for sentence in _sentences(text):
            for rule in _REFERENCE_RULES:
                match = rule.search(sentence)
                if match and "reference_number" not in found:
                    value = _clean_reference(match.group(1))
                    if value:
                        found["reference_number"] = ExtractedField(
                            "reference_number", value, page_number, sentence
                        )
            for rule in _CLOSING_RULES:
                match = rule.search(sentence)
                if not match:
                    continue
                date_value = _parse_date(match.group(1))
                if date_value and "closing_date" not in found:
                    found["closing_date"] = ExtractedField(
                        "closing_date", date_value, page_number, sentence
                    )
                time_value = _parse_time(match.group(2))
                if time_value and "closing_time" not in found:
                    found["closing_time"] = ExtractedField(
                        "closing_time", time_value, page_number, sentence
                    )
            for rule in _BID_SECURITY_RULES:
                match = rule.search(sentence)
                if match and "bid_security" not in found:
                    found["bid_security"] = ExtractedField(
                        "bid_security", match.group(1).strip(), page_number, sentence
                    )
            for rule in _DOCUMENT_FEE_RULES:
                match = rule.search(sentence)
                if match and "document_fee" not in found:
                    found["document_fee"] = ExtractedField(
                        "document_fee", match.group(1).strip(), page_number, sentence
                    )
            for rule in _FUNDING_RULES:
                match = rule.search(sentence)
                if match and "funding_source" not in found:
                    found["funding_source"] = ExtractedField(
                        "funding_source", match.group(1), page_number, sentence
                    )
            if (
                "submission_method" not in found
                and _SUBMISSION_WORDS.search(sentence)
                and _SUBMISSION_METHODS.search(sentence)
            ):
                found["submission_method"] = ExtractedField(
                    "submission_method", sentence, page_number, sentence
                )
            if "eligibility" not in found and _ELIGIBILITY_WORDS.search(sentence):
                found["eligibility"] = ExtractedField(
                    "eligibility", sentence, page_number, sentence
                )
    return found


def extract_from_document_row(row: dict[str, Any]) -> dict[str, ExtractedField]:
    """Extract from one ``opportunity_documents`` row's stored page text."""
    raw = row.get("page_texts")
    if not raw:
        return {}
    try:
        pages = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(pages, list):
        return {}
    return extract_from_pages(pages)

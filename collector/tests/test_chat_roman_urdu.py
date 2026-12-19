"""Chat retrieval must work for Roman Urdu questions and noisy PDF text."""

from __future__ import annotations

import json

import pytest
from analysis.analyze import validate_quote
from analysis.chat import _select_hits, answer_question, build_chunks
from analysis.config import NOT_FOUND
from analysis.textmatch import quote_in_text

PAGE_1 = (
    "Bid Security: 2% of the estimated cost in the form of CDR in favour of "
    "the Director Colleges. Document Fee: Rs. 5,000 non-refundable, to be "
    "deposited through treasury challan. Closing Date: 15 January 2027 at "
    "11:00 AM."
)
PAGE_2 = (
    "ELIGIBILITY CRITERIA. Bidders must be on the Active Taxpayers List of "
    "FBR and hold a valid NTN. Delivery Schedule: all laptops must be "
    "delivered within 45 days of the supply order. Payment Terms: 100% "
    "payment within 30 days after delivery."
)
PAGES = [("Bidding Document", 1, PAGE_1), ("Bidding Document", 2, PAGE_2)]


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch):
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("question", "page"),
    [
        ("bid security kitni hai?", 1),
        ("zamanat ki raqam kitni hai", 1),
        ("document fee kitni hai", 1),
        ("tender kab band hoga", 1),
        ("bid kholne ki tareekh", 1),
        ("kaun log apply kar sakte hain", 2),
        ("kya NTN zaroori hai", 2),
        ("delivery kitne din mein karni hai", 2),
        ("payment kab milegi", 2),
        ("How much is the bid security?", 1),
    ],
)
def test_roman_urdu_and_english_questions_find_the_right_page(question, page):
    hits = _select_hits(build_chunks(PAGES, chunk_words=40), question, None)
    assert hits, question
    assert hits[0].page == page


@pytest.mark.parametrize(
    "question",
    ["what is the weather in Tokyo", "cricket match score kya tha", "kya hai"],
)
def test_off_topic_or_empty_questions_still_find_nothing(question):
    assert _select_hits(build_chunks(PAGES, chunk_words=40), question, None) == []


def test_quote_matching_ignores_pdf_layout_noise():
    noisy = "The bid secu-\nrity is \u201c2%\u201d of the  estimated cost\u00a0of the tender."
    assert quote_in_text('The bid security is "2%" of the estimated cost', noisy)
    assert not quote_in_text("The bid security is 5% of the estimated cost", noisy)
    assert not quote_in_text("short", "short quote")


def test_field_evidence_accepts_smart_quotes_and_hyphenation():
    sources = [("a.pdf", 3, "Bid Secu-\nrity: \u201c2%\u201d of estimated cost.")]
    assert validate_quote('Bid Security: "2%" of estimated cost.', "a.pdf", 3, sources)
    assert not validate_quote("Bid Security: 9% of estimated cost.", "a.pdf", 3, sources)


class _Transport:
    """Fake Gemini that quotes the passage with typographic differences."""

    def __init__(self, quote: str) -> None:
        self.quote = quote

    def post(self, url, **kwargs):
        payload = {"answer": "Bid security is 2% (CDR).",
                   "citations": [{"document": "Bidding Document", "page": 1,
                                  "quote": self.quote}]}

        class _Response:
            def raise_for_status(self):
                return None

            def json(self_inner):
                return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}

        return _Response()


def test_a_model_quote_with_different_punctuation_is_still_verified(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    result = answer_question(
        "bid security kitni hai?",
        PAGES,
        transport=_Transport("Bid Security 2% of the estimated cost in the form of CDR"),
    )
    assert result["answer"] != NOT_FOUND
    assert result["citations"][0]["verified"] is True


def test_an_invented_quote_is_still_rejected(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    result = answer_question(
        "bid security kitni hai?",
        PAGES,
        transport=_Transport("Bid security is 10% payable in cash on the same day"),
    )
    assert result["answer"] == NOT_FOUND
    assert result["citations"] == []

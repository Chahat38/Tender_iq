"""Offline tests for deterministic field extraction (B3)."""

from __future__ import annotations

from extract import extract_from_document_row, extract_from_pages

PAGE_ONE = """
Pakistan Telecommunication Company Limited
Tender No. SSGC/LP/EPADS2/PT/2210385 dated 05/01/2026
Closing Date: 20/01/2026 at 11:30 AM
Bid Security: Rs. 500,000
Tender document fee: Rs. 2,000
Funding source: World Bank
Bidders must submit sealed envelopes to the office by hand.
"""

PAGE_TWO = """
Eligibility: the bidder must have five years of relevant experience.
"""


class TestExtraction:
    def test_reference_number_keeps_letters_and_slashes(self) -> None:
        fields = extract_from_pages([(1, PAGE_ONE)])
        assert fields["reference_number"].value == "SSGC/LP/EPADS2/PT/2210385"
        assert fields["reference_number"].page == 1
        assert "Tender No." in fields["reference_number"].sentence

    def test_closing_date_and_time(self) -> None:
        fields = extract_from_pages([(1, PAGE_ONE)])
        assert fields["closing_date"].value == "2026-01-20"
        assert fields["closing_time"].value == "11:30"

    def test_date_only_stays_date_only(self) -> None:
        fields = extract_from_pages(
            [(1, "Closing date: 20 January 2026. Documents are available.")]
        )
        assert fields["closing_date"].value == "2026-01-20"
        assert "closing_time" not in fields

    def test_bid_security_and_fee(self) -> None:
        fields = extract_from_pages([(1, PAGE_ONE)])
        assert fields["bid_security"].value == "Rs. 500,000"
        assert fields["document_fee"].value == "Rs. 2,000"

    def test_funding_and_submission_method(self) -> None:
        fields = extract_from_pages([(1, PAGE_ONE)])
        assert fields["funding_source"].value == "World Bank"
        assert "sealed envelopes" in fields["submission_method"].value

    def test_eligibility_keeps_page_and_sentence(self) -> None:
        fields = extract_from_pages([(1, PAGE_ONE), (2, PAGE_TWO)])
        assert fields["eligibility"].page == 2
        assert "five years" in fields["eligibility"].value

    def test_absent_fields_are_not_invented(self) -> None:
        fields = extract_from_pages([(1, "Supply of office chairs.")])
        assert fields == {}

    def test_document_row_page_texts(self) -> None:
        row = {
            "page_texts": (
                '[{"page": 1, "text": "Tender No. FCS/LKI/TE/047/26", '
                '"method": "text", "confidence": null}]'
            )
        }
        fields = extract_from_document_row(row)
        assert fields["reference_number"].value == "FCS/LKI/TE/047/26"

    def test_broken_page_texts_are_ignored(self) -> None:
        assert extract_from_document_row({"page_texts": "not json"}) == {}
        assert extract_from_document_row({"page_texts": None}) == {}

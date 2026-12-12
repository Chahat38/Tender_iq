"""Offline tests for page-level PDF extraction and the OCR fallback."""

from __future__ import annotations

from documents import extract_document, extract_pdf_pages


class FakePage:
    def __init__(self, text: str) -> None:
        self._text = text

    def extract_text(self) -> str:
        return self._text


class FakeReader:
    is_encrypted = False

    def __init__(self, pages: list[FakePage]) -> None:
        self.pages = pages


def install_reader(monkeypatch, pages: list[FakePage]) -> None:
    monkeypatch.setattr("pypdf.PdfReader", lambda _stream: FakeReader(pages))


LONG = "Tender No. FCS/LKI/TE/047/26 closing on 20 January 2026 at 11:00 hours."


class TestPageExtraction:
    def test_text_layer_is_used_first(self, monkeypatch) -> None:
        install_reader(monkeypatch, [FakePage(LONG)])
        calls: list[int] = []

        def ocr(_data: bytes, page: int) -> tuple[str, float | None]:
            calls.append(page)
            return "ocr text", 90.0

        pages = extract_pdf_pages(b"%PDF-1.4", ocr=ocr)
        assert calls == []
        assert pages[0].method == "text"
        assert pages[0].text == LONG

    def test_scanned_page_uses_ocr(self, monkeypatch) -> None:
        install_reader(monkeypatch, [FakePage("")])

        def ocr(_data: bytes, page: int) -> tuple[str, float | None]:
            assert page == 1
            return "Scanned tender notice", 82.5

        pages = extract_pdf_pages(b"%PDF-1.4", ocr=ocr)
        assert pages[0].method == "ocr"
        assert pages[0].confidence == 82.5

    def test_ocr_failure_keeps_the_page(self, monkeypatch) -> None:
        install_reader(monkeypatch, [FakePage("")])

        def ocr(_data: bytes, _page: int) -> tuple[str, float | None]:
            raise RuntimeError("tesseract missing")

        pages = extract_pdf_pages(b"%PDF-1.4", ocr=ocr)
        assert pages[0].method == "text"
        assert pages[0].text == ""

    def test_no_ocr_means_text_only(self, monkeypatch) -> None:
        install_reader(monkeypatch, [FakePage("")])
        pages = extract_pdf_pages(b"%PDF-1.4", ocr=None)
        assert pages[0].method == "text"

    def test_corrupt_pdf_is_reported_not_raised(self) -> None:
        result = extract_document(b"not a pdf at all", "application/pdf")
        assert result.status.startswith("failed")
        assert result.text is None

    def test_password_pdf_is_reported(self, monkeypatch) -> None:
        class Locked(FakeReader):
            is_encrypted = True

        monkeypatch.setattr("pypdf.PdfReader", lambda _stream: Locked([]))
        result = extract_document(b"%PDF-1.4 locked", "application/pdf")
        assert result.status == "failed: password protected PDF"

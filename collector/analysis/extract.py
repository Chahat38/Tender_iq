"""Stage 3: text and page numbers from the fetched documents.

Readers: pypdf (always available), pdfplumber for tables when installed,
Tesseract OCR for scanned pages (eng+urd), python-docx for DOCX,
openpyxl for XLSX and the page text itself for an HTML viewer.

Each page keeps its number and the method that read it, so every later
claim can cite ``document name, page N``.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field

from documents import PageText, extract_pdf_pages, ocr_pdf_page

from .config import AnalysisSettings
from .discover import html_text

logger = logging.getLogger(__name__)

#: A page with fewer characters than this is treated as scanned.
MIN_TEXT_CHARS = 40


def _pdf_page_count(data: bytes) -> int | None:
    """Best-effort total page count, used only to report truncation."""
    try:
        from pypdf import PdfReader

        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:  # noqa: BLE001 - reporting only, never fatal
        try:
            import pdfplumber

            with pdfplumber.open(io.BytesIO(data)) as pdf:
                return len(pdf.pages)
        except Exception:  # noqa: BLE001
            return None


@dataclass
class ExtractedDocument:
    """Text read from one fetched document."""

    pages: list[PageText] = field(default_factory=list)
    method: str | None = None
    status: str = "ok"
    reason: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(page.text for page in self.pages).strip()


def _pdfplumber_pages(data: bytes, *, max_pages: int) -> list[PageText]:
    """Table text per page via pdfplumber, best effort, no exception escapes."""
    try:
        import pdfplumber
    except ImportError:  # optional dependency
        return []
    pages: list[PageText] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for number, page in enumerate(pdf.pages[:max_pages], start=1):
                tables = page.extract_tables() or []
                if not tables:
                    continue
                lines: list[str] = []
                for table in tables:
                    for row in table:
                        cells = [(cell or "").strip() for cell in row if cell]
                        if cells:
                            lines.append(" | ".join(cells))
                if lines:
                    pages.append(PageText(number, "\n".join(lines), "table"))
    except Exception:  # noqa: BLE001 - tables are a bonus, never fatal
        logger.warning("pdfplumber table pass failed", exc_info=True)
        return []
    return pages


def _pdfplumber_text_pages(
    data: bytes,
    *,
    max_pages: int,
    ocr: object | None,
) -> list[PageText] | None:
    """Fast per-page text via pdfplumber (pdfminer), or None if unavailable.

    The same dependency already reads table rows. Falling back to pypdf
    keeps the stage working when pdfplumber is missing or the PDF fails
    to open in pdfminer.
    """
    try:
        import pdfplumber
    except ImportError:  # optional dependency
        return None
    pages: list[PageText] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for number, page in enumerate(pdf.pages[:max_pages], start=1):
                try:
                    text = (page.extract_text() or "").strip()
                except Exception:  # noqa: BLE001 - one unreadable page only
                    text = ""
                if len(text) >= MIN_TEXT_CHARS or ocr is None:
                    pages.append(PageText(number, text, "text"))
                    continue
                try:
                    ocr_text, confidence = ocr(data, number)
                except Exception:  # noqa: BLE001 - OCR failure is reported
                    logger.warning("OCR failed on page %d", number, exc_info=True)
                    pages.append(PageText(number, text, "text"))
                    continue
                pages.append(PageText(number, ocr_text.strip(), "ocr", confidence))
    except Exception:  # noqa: BLE001 - pdfminer cannot open it; try pypdf
        logger.info("pdfplumber text pass failed; falling back to pypdf")
        return None
    return pages


def _merge_tables(pages: list[PageText], tables: list[PageText]) -> list[PageText]:
    """Append table text to the same page number (no duplicates)."""
    if not tables:
        return pages
    by_number = {page.page_number: page for page in pages}
    for table in tables:
        page = by_number.get(table.page_number)
        if page is None:
            pages.append(table)
            continue
        if table.text and table.text not in page.text:
            by_number[table.page_number] = PageText(
                page.page_number,
                f"{page.text}\n{table.text}".strip(),
                page.method,
                page.confidence,
            )
    merged = list(by_number.values())
    merged.sort(key=lambda page: page.page_number)
    return merged


def _excel_pages(
    data: bytes, *, max_pages: int, settings: AnalysisSettings | None = None
) -> ExtractedDocument:
    try:
        import openpyxl
    except ImportError:  # optional dependency
        return ExtractedDocument(status="unsupported", reason="openpyxl is not installed")
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - unreadable workbook
        return ExtractedDocument(status="failed", reason=f"unreadable XLSX: {exc}")
    pages: list[PageText] = []
    for number, sheet in enumerate(book.worksheets[:max_pages], start=1):
        lines: list[str] = []
        for row in sheet.iter_rows(values_only=True):
            cells = [str(value).strip() for value in row if value not in (None, "")]
            if cells:
                lines.append(" | ".join(cells))
        body = "\n".join(lines)
        pages.append(
            PageText(
                number,
                f"SHEET: {sheet.title}\n{body}" if body else f"SHEET: {sheet.title}",
                "text",
            )
        )
    warnings: list[str] = []
    if len(book.worksheets) > settings.max_pages:
        warnings.append(
            f"Only {settings.max_pages} of {len(book.worksheets)} sheets were read; "
            "the rest were left unprocessed by the configured page cap."
        )
    return ExtractedDocument(pages=pages, method="text", warnings=warnings)


def extract_document(
    data: bytes,
    mime_type: str | None,
    *,
    settings: AnalysisSettings | None = None,
    ocr: object | None = None,
    use_ocr: bool = True,
) -> ExtractedDocument:
    """Read one fetched document into pages.

    ``ocr`` is injected in tests (same signature as
    :func:`documents.ocr_pdf_page`). Production uses the real OCR.
    """
    settings = settings or AnalysisSettings.from_env()
    if mime_type is None:
        return ExtractedDocument(status="unsupported", reason="unknown content type")

    if mime_type == "application/pdf":
        reader_ocr = (ocr if ocr is not None else ocr_pdf_page) if use_ocr else None
        pages = _pdfplumber_text_pages(
            data, max_pages=settings.max_pages, ocr=reader_ocr
        )
        if pages is None:
            try:
                pages = extract_pdf_pages(data, ocr=reader_ocr)
            except ValueError as exc:
                return ExtractedDocument(status="failed", reason=str(exc))
        warnings: list[str] = []
        total = _pdf_page_count(data)
        if total is not None and total > settings.max_pages:
            warnings.append(
                f"Only {settings.max_pages} of {total} pages were processed; "
                f"{total - settings.max_pages} pages were left unprocessed by the "
                "configured page cap."
            )
        pages = pages[: settings.max_pages]
        pages = _merge_tables(pages, _pdfplumber_pages(data, max_pages=settings.max_pages))
        method = "ocr" if any(page.method == "ocr" for page in pages) else "text"
        return ExtractedDocument(pages=pages, method=method, warnings=warnings)

    if mime_type in ("application/vnd.ms-excel",) or "spreadsheetml" in mime_type:
        return _excel_pages(
            data, max_pages=settings.max_pages, settings=settings
        )

    if "wordprocessingml" in mime_type or mime_type == "application/msword":
        try:
            import docx

            document = docx.Document(io.BytesIO(data))
            paragraphs = "\n".join(
                paragraph.text for paragraph in document.paragraphs
            ).strip()
            table_lines: list[str] = []
            for table in document.tables:
                for row in table.rows:
                    cells = [
                        cell.text.strip()
                        for cell in row.cells
                        if cell.text.strip()
                    ]
                    if cells:
                        table_lines.append(" | ".join(cells))
            text = "\n".join(
                part for part in (paragraphs, "\n".join(table_lines)) if part
            ).strip()
        except ImportError:
            return ExtractedDocument(status="unsupported", reason="python-docx missing")
        except Exception as exc:  # noqa: BLE001 - not every zip is a docx
            return ExtractedDocument(status="failed", reason=f"unreadable DOCX: {exc}")
        return ExtractedDocument(pages=[PageText(1, text, "text")], method="text")

    if mime_type.startswith(("text/html", "application/xhtml")):
        raw_html = data.decode("utf-8", errors="replace")
        text = html_text(raw_html, cap=settings.max_document_chars)
        warnings: list[str] = []
        if len(raw_html) > settings.max_document_chars:
            warnings.append(
                "The HTML page exceeded the configured character cap; the "
                "unprocessed remainder was not silently treated as evidence."
            )
        return ExtractedDocument(
            pages=[PageText(1, text, "text")], method="html", warnings=warnings
        )

    return ExtractedDocument(status="unsupported", reason=f"no reader for {mime_type}")

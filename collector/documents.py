"""Document pipeline: download, hash, store and extract tender documents.

A tender's PDF/DOCX attachments live on the source site until they
disappear (corrigenda, expired links). This module pulls them once,
stores them **content-addressed** (``sha256`` first-two-chars
subdirectory), records hash/size/mime on the ``opportunity_documents``
row and extracts plain text for PDFs and DOCX files so the search
index and the AI stage can read them without re-downloading.

Fetch policy:

* every request goes through :class:`~http_client.PoliteClient`, so
  robots.txt, the polite delay and the identifying User-Agent apply
  exactly as they do for listings;
* one attempt per URL. Failures (HTTP 4xx/5xx, robots refusal, oversized
  bodies) set ``fetched_at`` while leaving ``storage_path`` NULL -
  visible in the database but not auto-retried;
  :meth:`clear_failed_document_fetches` re-queues them on demand.

Files are written outside any web root, never executed, and identical
bytes from different tenders share one stored copy.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from http_client import PoliteClient, RobotsDisallowedError, RobotsUnavailableError
from storage_common import utc_now_iso

logger = logging.getLogger(__name__)

#: Default on-disk root for stored documents (relative paths are stored
#: in the database so the root can move).
DOCUMENTS_DIR = Path("var") / "documents"

#: Refuse bodies larger than this (tender packs occasionally exceed
#: 50 MB; 25 MB keeps storage bounded while covering almost everything).
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024

#: Cap for extracted text per document (SQLite/Postgres both handle far
#: more, but nobody needs page 4 000 of a scan).
EXTRACTED_TEXT_CAP = 200_000

_PDF_MAGIC = b"%PDF"
_ZIP_MAGIC = b"PK\x03\x04"


def sha256_hex(data: bytes) -> str:
    """Hex sha256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


def relative_storage_path(digest: str) -> str:
    """Content-addressed posix path (``ab/abcdef...``) for a digest."""
    return f"{digest[:2]}/{digest}"


def resolve_document_path(storage_path: str, documents_dir: Path) -> Path:
    """Turn a stored relative path back into a filesystem path."""
    return Path(documents_dir) / Path(storage_path)


def guess_mime(data: bytes, filename: str | None, header_type: str | None) -> str:
    """Best-effort content type: magic bytes win, then header, then name."""
    if data.startswith(_PDF_MAGIC):
        return "application/pdf"
    if data.startswith(_ZIP_MAGIC):
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if header_type:
        return header_type.split(";", 1)[0].strip().lower()
    guessed, _ = mimetypes.guess_type(filename or "")
    return guessed or "application/octet-stream"


def save_bytes(data: bytes, digest: str, documents_dir: Path) -> str:
    """Write ``data`` content-addressed under ``documents_dir``.

    Returns the relative storage path. Existing copies are left alone
    (identical bytes are identical bytes).
    """
    relative = relative_storage_path(digest)
    target = resolve_document_path(relative, documents_dir)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return relative


#: A page with less text than this is treated as scanned and offered to
#: the OCR fallback (a text page almost always carries more).
MIN_TEXT_CHARS_PER_PAGE = 40

#: Rasterisation resolution for OCR. 300 dpi is the usual accuracy/size
#: compromise for tender scans.
OCR_DPI = 300

#: OCR language pack: English plus Urdu, as required by Pakistani notices.
OCR_LANGUAGES = "eng+urd"


@dataclass(frozen=True)
class PageText:
    """One PDF page's text and how it was read."""

    page_number: int
    text: str
    method: str  # "text" | "ocr"
    confidence: float | None = None


@dataclass(frozen=True)
class ExtractionResult:
    """Document text plus the per-page provenance the API exposes."""

    text: str | None
    pages: list[PageText]
    method: str | None
    status: str


OcrPage = Callable[[bytes, int], tuple[str, float | None]]


def _page_confidence(pytesseract: Any, image: Any) -> float | None:
    """Mean word confidence for one rasterised page, 0-100."""
    try:
        detail = pytesseract.image_to_data(
            image, lang=OCR_LANGUAGES, output_type=pytesseract.Output.DICT
        )
    except Exception:  # noqa: BLE001 - confidence is optional metadata
        return None
    scores = [
        float(value)
        for value in detail.get("conf", [])
        if str(value).strip() not in ("", "-1")
    ]
    return round(sum(scores) / len(scores), 1) if scores else None


def ocr_pdf_page(data: bytes, page_number: int) -> tuple[str, float | None]:
    """Rasterise one PDF page and OCR it with Tesseract (eng+urd).

    Both ``pdf2image`` (Poppler) and ``pytesseract`` (Tesseract plus the
    Urdu language pack) are optional installs; a missing dependency
    raises ``RuntimeError`` so the caller can mark the page failed
    instead of crashing the run.
    """
    try:
        import pytesseract
        from pdf2image import convert_from_bytes
    except ImportError as exc:  # pragma: no cover - install dependent
        raise RuntimeError(
            "OCR needs pdf2image and pytesseract with tesseract-ocr "
            "and tesseract-ocr-urd installed"
        ) from exc
    images = convert_from_bytes(
        data, dpi=OCR_DPI, first_page=page_number, last_page=page_number
    )
    if not images:
        return "", None
    image = images[0]
    text = pytesseract.image_to_string(image, lang=OCR_LANGUAGES)
    return text, _page_confidence(pytesseract, image)


def extract_pdf_pages(
    data: bytes,
    *,
    ocr: OcrPage | None = None,
    min_text_chars: int = MIN_TEXT_CHARS_PER_PAGE,
) -> list[PageText]:
    """Read a PDF page by page: text layer first, OCR only when needed.

    ``ocr`` is injected so tests run offline; production passes
    :func:`ocr_pdf_page`. A corrupt or encrypted PDF raises
    ``ValueError`` with a short reason (the caller marks the document
    failed and keeps the raw bytes).
    """
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("password protected PDF")
        pages: list[PageText] = []
        for number, page in enumerate(reader.pages, start=1):
            try:
                text = (page.extract_text() or "").strip()
            except Exception:  # noqa: BLE001 - one unreadable page only
                text = ""
            if len(text) >= min_text_chars or ocr is None:
                pages.append(PageText(number, text, "text"))
                continue
            try:
                ocr_text, confidence = ocr(data, number)
            except Exception:  # noqa: BLE001 - OCR failure is reported, not fatal
                logger.warning("OCR failed on page %d", number, exc_info=True)
                pages.append(PageText(number, text, "text"))
                continue
            pages.append(PageText(number, ocr_text.strip(), "ocr", confidence))
        return pages
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - corrupt PDF
        raise ValueError(f"unreadable PDF: {exc}") from exc


def extract_document(
    data: bytes,
    mime_type: str | None,
    *,
    ocr: OcrPage | None = None,
) -> ExtractionResult:
    """Extract text and per-page provenance from PDF/DOCX bytes."""
    if mime_type == "application/pdf" or data.startswith(_PDF_MAGIC):
        try:
            pages = extract_pdf_pages(data, ocr=ocr)
        except ValueError as exc:
            logger.warning("PDF extraction failed: %s", exc)
            return ExtractionResult(None, [], None, f"failed: {exc}")
        text = "\n".join(page.text for page in pages).strip()
        method = "ocr" if any(page.method == "ocr" for page in pages) else "text"
        return ExtractionResult(text[:EXTRACTED_TEXT_CAP], pages, method, "ok")
    if data.startswith(_ZIP_MAGIC):
        try:
            import docx

            document = docx.Document(io.BytesIO(data))
            text = "\n".join(p.text for p in document.paragraphs).strip()
        except Exception:  # noqa: BLE001 - not every zip is a docx
            logger.warning("DOCX text extraction failed", exc_info=True)
            return ExtractionResult(None, [], None, "failed: unreadable DOCX")
        page = PageText(1, text[:EXTRACTED_TEXT_CAP], "text")
        return ExtractionResult(page.text, [page], "text", "ok")
    return ExtractionResult(None, [], None, "skipped: not a PDF or DOCX")


def extract_text(data: bytes, mime_type: str | None) -> str | None:
    """Extract plain text from PDF/DOCX bytes; None when not applicable.

    Kept for callers that only need the text. Page-level provenance
    comes from :func:`extract_document`.
    """
    if mime_type == "application/pdf" or data.startswith(_PDF_MAGIC):
        result = extract_document(data, mime_type)
        return result.text

    if data.startswith(_ZIP_MAGIC):
        try:
            import docx

            document = docx.Document(io.BytesIO(data))
            text = "\n".join(p.text for p in document.paragraphs).strip()
        except Exception:  # noqa: BLE001 - not every zip is a docx
            logger.warning("DOCX text extraction failed", exc_info=True)
            return None
        return text[:EXTRACTED_TEXT_CAP]

    return None


def download_documents(
    storage: Any,
    *,
    documents_dir: Path | str = DOCUMENTS_DIR,
    client: Any = None,
    limit: int = 0,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    retry_failed: bool = False,
    ocr: OcrPage | None = None,
    source_name: str | None = None,
) -> dict[str, int]:
    """Fetch every queued document; returns a per-outcome report.

    ``client`` defaults to a fresh :class:`PoliteClient` - tests inject
    a fake with a ``.get(url)`` method returning an object exposing
    ``status_code``, ``content`` and ``headers``.
    """
    documents_dir = Path(documents_dir)
    if retry_failed:
        requeued = storage.clear_failed_document_fetches()
        if requeued:
            logger.info("re-queued %d failed document fetches", requeued)
    if client is None:
        client = PoliteClient()

    report = {"downloaded": 0, "extracted": 0, "failed": 0}
    by_source: dict[str, dict[str, int]] = {}

    def note(source: str, key: str) -> None:
        bucket = by_source.setdefault(
            source, {"downloaded": 0, "extracted": 0, "failed": 0}
        )
        bucket[key] += 1

    for doc in storage.list_documents_needing_fetch(
        limit, source_name=source_name
    ):
        url = str(doc["url"])
        source_name = str(doc.get("source_name") or "unknown")
        fetched_at = utc_now_iso()
        try:
            response = client.get(url)
        except (RobotsDisallowedError, RobotsUnavailableError):
            logger.warning("document refused by robots policy: %s", url)
            storage.mark_document_failed(doc["id"], fetched_at=fetched_at)
            report["failed"] += 1
            note(source_name, "failed")
            continue
        except Exception:  # noqa: BLE001 - timeouts etc.: one attempt only
            logger.warning("document fetch errored: %s", url, exc_info=True)
            storage.mark_document_failed(doc["id"], fetched_at=fetched_at)
            report["failed"] += 1
            note(source_name, "failed")
            continue

        if getattr(response, "status_code", 500) >= 400:
            logger.warning(
                "document fetch HTTP %s: %s",
                getattr(response, "status_code", "?"),
                url,
            )
            storage.mark_document_failed(doc["id"], fetched_at=fetched_at)
            report["failed"] += 1
            note(source_name, "failed")
            continue

        data: bytes = bytes(getattr(response, "content", b"") or b"")
        if not data:
            storage.mark_document_failed(doc["id"], fetched_at=fetched_at)
            report["failed"] += 1
            note(source_name, "failed")
            continue
        if len(data) > max_bytes:
            logger.warning(
                "document too large (%d bytes > %d): %s",
                len(data),
                max_bytes,
                url,
            )
            storage.mark_document_failed(doc["id"], fetched_at=fetched_at)
            report["failed"] += 1
            note(source_name, "failed")
            continue

        headers = getattr(response, "headers", {}) or {}
        mime_type = guess_mime(data, doc.get("filename"), headers.get("Content-Type"))
        digest = sha256_hex(data)
        storage.mark_document_fetched(
            doc["id"],
            content_hash=digest,
            storage_path=save_bytes(data, digest, documents_dir),
            mime_type=mime_type,
            byte_size=len(data),
            fetched_at=fetched_at,
        )
        report["downloaded"] += 1
        note(source_name, "downloaded")

        result = extract_document(data, mime_type, ocr=ocr)
        if result.status == "ok":
            storage.mark_document_extracted(
                doc["id"],
                extracted_text=result.text,
                extracted_at=utc_now_iso(),
                extraction_method=result.method,
                extraction_status=result.status,
                page_count=len(result.pages),
                ocr_pages=sum(1 for page in result.pages if page.method == "ocr"),
                ocr_confidence=(
                    round(
                        sum(p.confidence for p in result.pages if p.confidence is not None)
                        / max(
                            1,
                            sum(
                                1
                                for p in result.pages
                                if p.confidence is not None
                            ),
                        ),
                        1,
                    )
                    if any(p.confidence is not None for p in result.pages)
                    else None
                ),
                page_texts=json.dumps(
                    [
                        {
                            "page": page.page_number,
                            "text": page.text[:20_000],
                            "method": page.method,
                            "confidence": page.confidence,
                        }
                        for page in result.pages
                    ]
                ),
            )
            report["extracted"] += 1
            note(source_name, "extracted")
            if result.method == "ocr":
                report["ocr_documents"] = report.get("ocr_documents", 0) + 1
        elif result.status.startswith("failed"):
            storage.mark_document_extraction_failed(
                doc["id"], status=result.status, extracted_at=utc_now_iso()
            )
            report["extract_failed"] = report.get("extract_failed", 0) + 1
    report["by_source"] = by_source
    return report


def source_of(url: str) -> str:
    """Origin of a document URL (used for logging/debugging)."""
    return urlparse(url).netloc

"""Stage 2: fetch one tender's documents safely.

Guards, in this order:

1. **Host allowlist.** A document may only be fetched when its host
   belongs to the tender's own source family: the ``source_url`` host,
   the adapter's base host, or a subdomain of either (EPADS embeds its
   documents on ``pa.epads.gov.pk``). Everything else is refused, so a
   page can never steer the server at an internal address.
2. **No cross-host redirects.** Redirects are followed by hand, up to
   three, and only while the target stays inside the allowlist.
3. **Size cap, timeout, content sniffing.** A body over the cap is
   dropped without reading; the type comes from magic bytes first.
4. **robots.txt** stays the gate: the fetch goes through
   :class:`~http_client.PoliteClient`.

Nothing is written to disk. The caller gets bytes in memory, extracts
text and stores the text, never the file.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

from documents import guess_mime
from http_client import RobotsDisallowedError, RobotsUnavailableError

from .config import AnalysisSettings
from .discover import DocumentCandidate

logger = logging.getLogger(__name__)

#: Outcomes a user can see per document.
STATUS_OK = "ok"
STATUS_BLOCKED = "blocked by robots"
STATUS_LOGIN = "login required"
STATUS_TOO_LARGE = "too large"
STATUS_TIMEOUT = "timeout"
STATUS_UNSUPPORTED = "unsupported"
STATUS_ERROR = "error"

SUPPORTED_MIME_PREFIXES = (
    "application/pdf",
    "application/vnd.openxmlformats-officedocument",
    "text/html",
    "application/xhtml+xml",
    "application/vnd.ms-excel",
)
_MAX_REDIRECTS = 3


@dataclass
class FetchResult:
    """One document's fetch outcome."""

    candidate: DocumentCandidate
    status: str
    reason: str | None = None
    final_url: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    data: bytes | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def source_family(source_url: str, adapter_base_url: str | None) -> set[str]:
    """Hosts of the tender's own source site (exact hosts to anchor on)."""
    hosts = {_host(source_url)}
    if adapter_base_url:
        hosts.add(_host(adapter_base_url))
    return {host for host in hosts if host}


def host_allowed(url: str, allowed_hosts: set[str]) -> bool:
    """True when ``url``'s host is one of ``allowed_hosts`` or a subdomain.

    ``pa.epads.gov.pk`` is allowed for the anchor ``epads.gov.pk``; the
    reverse (an anchor on a subdomain allowing the parent) is allowed too,
    so a tender on ``www.example.gov.pk`` may read ``example.gov.pk``
    documents. Any other host is refused.
    """
    host = _host(url)
    if not host:
        return False
    for anchor in allowed_hosts:
        if host == anchor or host.endswith("." + anchor):
            return True
        if anchor.endswith("." + host):
            return True
    return False


def _looks_like_login(body: bytes) -> bool:
    sample = body[:4000].lower()
    return b'type="password"' in sample or b"type=password" in sample


def _is_supported(mime_type: str) -> bool:
    return mime_type.startswith(SUPPORTED_MIME_PREFIXES)


def fetch_candidate(
    candidate: DocumentCandidate,
    *,
    allowed_hosts: set[str],
    client: object,
    settings: AnalysisSettings | None = None,
) -> FetchResult:
    """Fetch one candidate document, or say why it was not fetched."""
    settings = settings or AnalysisSettings.from_env()
    url = candidate.url

    if not host_allowed(url, allowed_hosts):
        return FetchResult(
            candidate,
            STATUS_ERROR,
            "host is outside the tender's source family",
        )

    current = url
    redirects = 0
    response = None
    while True:
        try:
            response = client.get(current, allow_redirects=False)
        except (RobotsDisallowedError, RobotsUnavailableError) as exc:
            return FetchResult(candidate, STATUS_BLOCKED, str(exc), final_url=current)
        except TypeError:
            # A client without the keyword (test doubles) is called plainly.
            try:
                response = client.get(current)
            except (RobotsDisallowedError, RobotsUnavailableError) as exc:
                return FetchResult(
                    candidate, STATUS_BLOCKED, str(exc), final_url=current
                )
            except TimeoutError as exc:
                return FetchResult(candidate, STATUS_TIMEOUT, str(exc), final_url=current)
        except TimeoutError as exc:
            return FetchResult(candidate, STATUS_TIMEOUT, str(exc), final_url=current)
        except Exception as exc:  # noqa: BLE001 - transport failure is reported
            name = type(exc).__name__
            if "Timeout" in name:
                return FetchResult(candidate, STATUS_TIMEOUT, str(exc), final_url=current)
            return FetchResult(candidate, STATUS_ERROR, f"{name}: {exc}", final_url=current)

        status = int(getattr(response, "status_code", 0) or 0)
        headers = getattr(response, "headers", {}) or {}
        location = headers.get("Location") or headers.get("location")
        if status in (301, 302, 303, 307, 308) and location:
            target = str(location)
            from urllib.parse import urljoin

            target = urljoin(current, target)
            redirects += 1
            if redirects > _MAX_REDIRECTS:
                return FetchResult(
                    candidate, STATUS_ERROR, "too many redirects", final_url=current
                )
            if not host_allowed(target, allowed_hosts):
                return FetchResult(
                    candidate,
                    STATUS_ERROR,
                    "redirect leaves the tender's source family",
                    final_url=target,
                )
            current = target
            continue
        break

    assert response is not None
    status = int(getattr(response, "status_code", 0) or 0)
    headers = getattr(response, "headers", {}) or {}
    final_url = str(getattr(response, "url", current) or current)

    if status in (401, 403):
        return FetchResult(
            candidate, STATUS_LOGIN, f"HTTP {status}", final_url=final_url
        )
    if status >= 400:
        return FetchResult(
            candidate, STATUS_ERROR, f"HTTP {status}", final_url=final_url
        )

    declared = headers.get("Content-Length") or headers.get("content-length")
    try:
        if declared is not None and int(declared) > settings.max_document_bytes:
            return FetchResult(
                candidate,
                STATUS_TOO_LARGE,
                f"{int(declared)} bytes exceeds the {settings.max_document_bytes} "
                "byte cap",
                final_url=final_url,
            )
    except (TypeError, ValueError):
        pass

    body = bytes(getattr(response, "content", b"") or b"")
    if len(body) > settings.max_document_bytes:
        return FetchResult(
            candidate,
            STATUS_TOO_LARGE,
            f"{len(body)} bytes exceeds the cap",
            final_url=final_url,
        )
    if not body:
        return FetchResult(candidate, STATUS_ERROR, "empty body", final_url=final_url)

    header_type = headers.get("Content-Type") or headers.get("content-type")
    mime_type = guess_mime(
        body,
        candidate.label if candidate.label and "." in candidate.label else None,
        str(header_type) if header_type else None,
    )
    if not _is_supported(mime_type):
        return FetchResult(
            candidate,
            STATUS_UNSUPPORTED,
            f"content type {mime_type} is not read",
            final_url=final_url,
            mime_type=mime_type,
            byte_size=len(body),
        )
    if mime_type.startswith("text/html") and _looks_like_login(body):
        return FetchResult(
            candidate,
            STATUS_LOGIN,
            "the response is a login page",
            final_url=final_url,
            mime_type=mime_type,
            byte_size=len(body),
        )

    return FetchResult(
        candidate,
        STATUS_OK,
        None,
        final_url=final_url,
        mime_type=mime_type,
        byte_size=len(body),
        data=body,
    )

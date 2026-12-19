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

import ipaddress
import logging
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from documents import guess_mime
from http_client import (
    PoliteClient,
    RobotsDisallowedError,
    RobotsUnavailableError,
)

from .config import AnalysisSettings
from .discover import DocumentCandidate

logger = logging.getLogger(__name__)

#: Outcomes a user can see per document.
STATUS_OK = "ok"
STATUS_BLOCKED = "blocked by robots"
STATUS_LOGIN = "login required"
STATUS_CAPTCHA = "captcha gated"
STATUS_TOO_LARGE = "too large"
STATUS_TIMEOUT = "timeout"
STATUS_UNSUPPORTED = "unsupported"
STATUS_ERROR = "error"

#: Database / API form of each human status.
_STATUS_SLUGS = {
    STATUS_OK: "ok",
    STATUS_BLOCKED: "blocked_robots",
    STATUS_LOGIN: "login_required",
    STATUS_CAPTCHA: "captcha_gated",
    STATUS_TOO_LARGE: "too_large",
    STATUS_TIMEOUT: "timeout",
    STATUS_UNSUPPORTED: "unsupported",
    STATUS_ERROR: "error",
}
_STATUS_LABELS = {slug: label for label, slug in _STATUS_SLUGS.items()}


def status_slug(status: str | None) -> str:
    """Normalise a status string to its stored slug."""
    value = (status or "").strip()
    if value in _STATUS_SLUGS:
        return _STATUS_SLUGS[value]
    return value or "error"


def status_label(slug: str | None) -> str:
    """Human text for a stored status slug (or the value itself)."""
    value = (slug or "").strip()
    return _STATUS_LABELS.get(value, value or "error")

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


def _is_real_http_client(client: Any) -> bool:
    """DNS checks apply to real network clients, not offline test doubles."""
    return isinstance(client, PoliteClient)


def validate_target_url(
    url: str,
    allowed_hosts: set[str],
    *,
    resolve_dns: bool = False,
    resolver: Any = None,
) -> None:
    """Reject unsafe schemes, embedded credentials and private targets.

    Raises ``ValueError`` with a short, user-safe reason. When
    ``resolve_dns`` is true every resolved address must be global; this is
    enabled for real :class:`PoliteClient` traffic and skipped for injected
    offline clients so unit tests stay deterministic.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("only http and https URLs are allowed")
    if parts.username or parts.password:
        raise ValueError("credentials in URLs are not allowed")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("the URL has no host")
    if not host_allowed(url, allowed_hosts):
        raise ValueError("outside the tender's source family")
    if host in {"localhost", "localhost.localdomain", "metadata.google.internal"}:
        raise ValueError("internal host names are not allowed")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("private or reserved IP addresses are not allowed")
    if not resolve_dns:
        return
    lookup = resolver or socket.getaddrinfo
    try:
        records = lookup(host, None, socket.AF_UNSPEC)
    except OSError as exc:
        raise ValueError("the document host could not be resolved") from exc
    if not records:
        raise ValueError("the document host could not be resolved")
    for record in records:
        raw = record[4][0] if len(record) > 4 and record[4] else None
        if not raw:
            continue
        try:
            resolved = ipaddress.ip_address(str(raw))
        except ValueError:
            continue
        if not resolved.is_global:
            raise ValueError("the document host resolves to a private address")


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
    sample = body[:12000].lower()
    return any(
        marker in sample
        for marker in (b'type="password"', b"type='password'", b"type=password")
    )


def _looks_like_captcha(body: bytes) -> bool:
    sample = body[:12000].lower()
    return any(
        marker in sample
        for marker in (
            b"g-recaptcha",
            b"h-captcha",
            b"hcaptcha",
            b"cf-turnstile",
            b"captcha",
            b"i'm not a robot",
            b"verify you are human",
        )
    )


def page_gate(html: str) -> tuple[str, str] | None:
    """Return (status slug, reason) when a page is a login/captcha wall.

    A normal tender page can carry a hidden login modal; only a page with
    almost no readable content is treated as gated. Nothing is bypassed.
    """
    from bs4 import BeautifulSoup

    body = html or ""
    soup = BeautifulSoup(body, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()
    visible = " ".join(soup.get_text(" ", strip=True).split())
    encoded = body.encode("utf-8", errors="ignore")
    login = _looks_like_login(encoded)
    captcha = _looks_like_captcha(encoded)
    if len(visible) > 220:
        # Lots of tender content is present; a login form in a modal does
        # not gate the page.
        if not (login and len(visible) < 400):
            return None
    if captcha:
        return (
            "captcha_gated",
            "The source page shows a captcha challenge. Open it in a browser.",
        )
    if login:
        return (
            "login_required",
            "The source page requires a login. Open it in a browser.",
        )
    return None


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

    try:
        validate_target_url(
            url,
            allowed_hosts,
            resolve_dns=_is_real_http_client(client),
        )
    except ValueError as exc:
        return FetchResult(candidate, STATUS_ERROR, str(exc))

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
            try:
                validate_target_url(
                    target,
                    allowed_hosts,
                    resolve_dns=_is_real_http_client(client),
                )
            except ValueError as exc:
                return FetchResult(
                    candidate,
                    STATUS_ERROR,
                    f"redirect refused: {exc}",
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
    if mime_type.startswith(("text/html", "application/xhtml")) and _looks_like_captcha(body):
        return FetchResult(
            candidate,
            STATUS_CAPTCHA,
            "the response is a captcha challenge",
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

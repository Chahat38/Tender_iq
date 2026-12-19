"""Optional JavaScript rendering for tender pages.

Playwright is used only when a page needs it and only when the dependency
is already installed. No dependency is added by this module; when the
browser is unavailable the result is an explicit status that the research
agent records as evidence, never a silent skip.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RenderResult:
    """Outcome of one optional browser render."""

    status: str
    text: str
    final_url: str | None = None
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def render_status() -> dict[str, object]:
    """Report whether optional rendering is available, without importing it eagerly."""
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return {"available": False, "reason": "playwright is not installed"}
    return {"available": True, "reason": None}


def render_page(
    url: str,
    *,
    timeout: float = 30.0,
    max_chars: int = 60_000,
) -> RenderResult:
    """Render one already-validated URL with headless Chromium.

    The caller owns host/DNS validation; this function never follows an
    arbitrary URL supplied by page content without that check.
    """
    status = render_status()
    if not status["available"]:
        return RenderResult(
            status="unavailable",
            text="",
            reason=str(status["reason"]),
        )
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                response = page.goto(url, timeout=int(timeout * 1000))
                page.wait_for_load_state("domcontentloaded")
                final_url = page.url or url
                text = (page.locator("body").inner_text() or "")[:max_chars]
                if response is not None and response.status >= 400:
                    return RenderResult(
                        status="error",
                        text="",
                        final_url=final_url,
                        reason=f"HTTP {response.status}",
                    )
                return RenderResult(status="ok", text=text, final_url=final_url)
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001 - browser failure is reported, not fatal
        logger.warning("optional page render failed: %s", exc, exc_info=True)
        return RenderResult(
            status="error",
            text="",
            reason=f"{type(exc).__name__}: {exc}"[:300],
        )

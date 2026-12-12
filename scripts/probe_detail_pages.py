"""Probe real tender detail pages and report where their documents live.

Read-only diagnostic. It never writes to the tenders database (opened with
SQLite ``mode=ro``) and it fetches pages only through ``PoliteClient`` so
robots.txt, delay and the identifying User-Agent still apply. Output goes to
``var/probe/``: one ``report.txt`` plus a copy of each fetched page.

Usage (from the project root, CONTACT_EMAIL must be set)::

    python scripts/probe_detail_pages.py
    python scripts/probe_detail_pages.py --per-source 3 --source EPADS
    python scripts/probe_detail_pages.py --html collector/fixtures/ptcl_detail_4634.html

Send ``var/probe/report.txt`` back; it says, per source, whether document
links are plain <a href> files (PLAIN_LINKS), only download-ish links
without a file extension (HINT_ONLY), script/postback driven (SCRIPT_LINKS),
in iframes (EMBEDDED), reachable through a JSON endpoint (JS_DRIVEN), absent
entirely (NO_DOC_LINK), or the page carried no document signal at all
(NONE_FOUND).
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "collector"))

FILE_EXTS = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar", ".7z",
    ".csv", ".odt", ".ods", ".ppt", ".pptx", ".jpg", ".jpeg", ".png",
)
# Only real download intent. Bare words like "bid", "tor", "notice", "file",
# "document" are everywhere in navigation and would flood the report.
DOWNLOAD_HINT = re.compile(
    r"download|attachment|\battach|pdf\?|download\?|file=",
    re.IGNORECASE,
)
# Link text/href that marks a javascript:/postback link as document-bearing.
SCRIPT_DOC_HINT = re.compile(
    r"download|attach|document|file",
    re.IGNORECASE,
)
# javascript: calls that are page furniture, never documents.
SCRIPT_NOISE = re.compile(
    r"^(?:void\s*\(\s*0\s*\)|share\s*\(|print\s*\(|toggle\w*\s*\(|dropdown|"
    r"#|$)",
    re.IGNORECASE,
)
# Navigation links that carry download-ish words but are not documents.
NAV_PATH = re.compile(
    r"/(?:tenders?-history|public-?notices?|downloads?)"
    r"(?:\.aspx)?(?:[/?#]|$)",
    re.IGNORECASE,
)
SCRIPT_URL_HINT = re.compile(
    r"""["']([^"']+(?:\.pdf|\.docx?|\.xlsx?|\.zip|/download[^"']*|/api/[^"']*))["']""",
    re.IGNORECASE,
)
MAX_LIST = 15


def _is_noise_script(href: str, onclick: str) -> bool:
    """True for javascript: calls that never fetch a document."""
    candidates = [
        re.sub(r"^javascript:\s*", "", part, flags=re.IGNORECASE).strip()
        for part in (href, onclick)
        if part
    ]
    payload = next((c for c in candidates if c and c != "#"), "")
    return bool(SCRIPT_NOISE.match(payload))


def _is_nav_link(absolute: str) -> bool:
    """True for site navigation masquerading as a download link."""
    return bool(NAV_PATH.search(urlparse(absolute).path))


def _is_file_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(FILE_EXTS)


def analyze_html(html: str, base_url: str = "") -> dict:
    """Classify how a detail page exposes its documents."""
    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.find_all("a")
    file_links: list[str] = []
    hint_links: list[str] = []
    script_links: list[str] = []
    for tag in anchors:
        href = (tag.get("href") or "").strip()
        text = tag.get_text(" ", strip=True)
        onclick = tag.get("onclick") or ""
        if href.lower().startswith("javascript:") or "doPostBack" in (
            href + onclick
        ):
            # Keep only links whose own text/href says download/attach/document.
            # share(), void(0), print, toggle*, dropdown are page furniture.
            if _is_noise_script(href, onclick):
                continue
            if not SCRIPT_DOC_HINT.search(f"{text} {href} {onclick}"):
                continue
            script_links.append(f"{text[:50]!r} -> {(href or onclick)[:90]}")
            continue
        if not href or href.startswith("#") or href.lower().startswith("mailto:"):
            continue
        absolute = urljoin(base_url, href) if base_url else href
        if _is_file_url(absolute):
            file_links.append(absolute)
        elif _is_nav_link(absolute):
            continue
        elif DOWNLOAD_HINT.search(href) or DOWNLOAD_HINT.search(text):
            hint_links.append(f"{text[:50]!r} -> {absolute}")

    embedded = [
        (tag.get("src") or tag.get("data") or "")
        for tag in soup.find_all(["iframe", "embed", "object"])
    ]
    embedded = [urljoin(base_url, e) if base_url else e for e in embedded if e]

    script_text = " ".join(s.get_text(" ") for s in soup.find_all("script"))
    script_hits = sorted(set(SCRIPT_URL_HINT.findall(script_text)))[:MAX_LIST]
    has_api_hint = bool(
        re.search(r"fetch\(|XMLHttpRequest|axios|\$\.ajax|__NEXT_DATA__", script_text)
    )

    body_text = soup.get_text(" ", strip=True)
    if file_links:
        verdict = "PLAIN_LINKS: documents are ordinary <a href> files"
    elif embedded:
        verdict = "EMBEDDED: documents sit in iframe/embed/object"
    elif script_links:
        verdict = "SCRIPT_LINKS: javascript:/postback links, needs the form or API"
    elif script_hits or has_api_hint:
        verdict = "JS_DRIVEN: links come from scripts/API, look in Network tab"
    elif hint_links:
        verdict = "HINT_ONLY: download-like links without file extensions"
    elif body_text and not script_links and not embedded:
        verdict = "NO_DOC_LINK: page has no document link at all"
    else:
        verdict = "NONE_FOUND: no document signal in this HTML"
    return {
        "verdict": verdict,
        "anchors": len(anchors),
        "text_len": len(body_text),
        "file_links": sorted(set(file_links))[:MAX_LIST],
        "hint_links": hint_links[:MAX_LIST],
        "script_links": script_links[:MAX_LIST],
        "embedded": embedded[:MAX_LIST],
        "script_url_hits": script_hits,
        "has_api_hint": has_api_hint,
    }


def _format(label: str, url: str, status: str, result: dict | None) -> str:
    lines = [f"--- {label}", f"url: {url}", f"fetch: {status}"]
    if result:
        lines.append(f"verdict: {result['verdict']}")
        lines.append(
            f"anchors={result['anchors']} text_chars={result['text_len']} "
            f"api_hint={result['has_api_hint']}"
        )
        for key in (
            "file_links", "hint_links", "script_links", "embedded",
            "script_url_hits",
        ):
            if result[key]:
                lines.append(f"{key}:")
                lines.extend(f"    {item}" for item in result[key])
    return "\n".join(lines)


def _sample_rows(db: str, per_source: int, only: str | None):
    uri = f"file:{Path(db).resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sources = conn.execute(
            "SELECT id, name FROM sources ORDER BY name"
        ).fetchall()
        for src in sources:
            if only and only.lower() not in src["name"].lower():
                continue
            rows = conn.execute(
                "SELECT id, source_url FROM opportunities "
                "WHERE source_id = ? AND source_url IS NOT NULL "
                "AND source_url != '' ORDER BY id DESC LIMIT ?",
                (src["id"], per_source),
            ).fetchall()
            yield src["name"], rows
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="var/tenderscout.db")
    parser.add_argument("--per-source", type=int, default=2)
    parser.add_argument("--source", help="substring of a source name")
    parser.add_argument("--out", default="var/probe")
    parser.add_argument("--html", help="analyze a local HTML file instead")
    args = parser.parse_args(argv)

    if args.html:
        html = Path(args.html).read_text(encoding="utf-8", errors="replace")
        print(_format(args.html, "(local file)", "n/a", analyze_html(html)))
        return 0

    from http_client import PoliteClient, RobotsError  # noqa: E402

    client = PoliteClient()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for name, rows in _sample_rows(args.db, args.per_source, args.source):
        if not rows:
            blocks.append(f"--- {name}\n(no rows with a source_url)")
            continue
        for index, row in enumerate(rows, start=1):
            url = row["source_url"]
            label = f"{name} #{index}"
            try:
                response = client.get(url)
            except RobotsError as exc:
                blocks.append(_format(label, url, f"REFUSED by robots: {exc}", None))
                continue
            except Exception as exc:  # noqa: BLE001 - diagnostic must go on
                blocks.append(_format(label, url, f"ERROR {type(exc).__name__}: {exc}", None))
                continue
            safe = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
            (out / f"{safe}_{index}.html").write_text(
                response.text, encoding="utf-8"
            )
            blocks.append(
                _format(
                    label, url, f"HTTP {response.status_code}",
                    analyze_html(response.text, url),
                )
            )
            print(blocks[-1].splitlines()[3] if len(blocks[-1].splitlines()) > 3 else label)
    report = "\n\n".join(blocks) + "\n"
    (out / "report.txt").write_text(report, encoding="utf-8")
    print(f"\nWrote {out / 'report.txt'} and page copies in {out}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

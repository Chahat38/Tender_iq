"""Offline tests for the opt-in generic detail extractor.

Only saved fixtures and fake HTTP clients are used: no test touches the
network, and every database is a temporary file.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from adapters.base import FIXTURES_DIR, RunResult, SourceAdapter
from adapters.detail_generic import (
    extract_description,
    extract_document_urls,
    generic_skip_reason,
    looks_like_document,
    shared_urls,
)
from http_client import RobotsDisallowedError
from models import NormalizedOpportunity, RawListing
from ops import run_source
from registry import SourceSpec
from storage import Storage

#: A real server-rendered detail page captured from the live PPRA site.
DETAIL_HTML = (FIXTURES_DIR / "ppra_detail_description.html").read_text(
    encoding="utf-8"
)
DESCRIPTION_START = "CCTV CAMERAS SYSTEM WITH COMPLETE ALLIED EQUIPMENTS"

#: A real GB PPRA detail page: its meta description is site boilerplate and
#: its "Procurment Description" cell is empty for this tender.
GB_HTML = (FIXTURES_DIR / "gb_detail_3357.html").read_text(encoding="utf-8")


class FakeHttp:
    """Minimal PoliteClient stand-in: records calls, returns canned pages."""

    def __init__(self, pages: dict[str, object]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: object) -> SimpleNamespace:
        self.calls.append(url)
        value = self.pages.get(url)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise AssertionError(f"unexpected fetch: {url}")
        return SimpleNamespace(text=value, status_code=200, headers={})


class ListingOnlyAdapter(SourceAdapter):
    """An adapter with no detail parser of its own (the generic target)."""

    source_name = "Listing Only"
    base_url = "https://fake.example"

    def __init__(
        self,
        raws: list[RawListing],
        *,
        http_client: FakeHttp | None = None,
        offline: bool = False,
    ) -> None:
        super().__init__(http_client=http_client, offline=offline)
        self._raws = list(raws)

    def fetch_listings(self, since=None) -> list[RawListing]:  # noqa: ANN001
        return list(self._raws)

    def normalize(self, raw: RawListing) -> NormalizedOpportunity:
        data = raw.raw_data or {}
        return NormalizedOpportunity(
            title=data["title"],
            description=data.get("description"),
            source_url=raw.url,
            source_name=self.source_name,
            external_id=raw.external_id,
            document_urls=list(data.get("documents", [])),
        )

    def extract_documents(self, raw: RawListing) -> list[str]:
        return list((raw.raw_data or {}).get("documents", []))


class OwnParserAdapter(ListingOnlyAdapter):
    """Has a real detail parser; the generic extractor must not run."""

    def fetch_opportunity(self, ref: str) -> RawListing:
        raise AssertionError("own parser must not be replaced by the generic one")


def make_raw(
    external_id: str = "1",
    url: str = "https://fake.example/tender/1",
    title: str = "Supply of CCTV cameras",
    description: str | None = None,
    documents: tuple[str, ...] = (),
) -> RawListing:
    return RawListing(
        external_id=external_id,
        url=url,
        raw_data={
            "title": title,
            "description": description,
            "documents": list(documents),
        },
    )


@pytest.fixture()
def storage(tmp_path):
    store = Storage(tmp_path / "generic.db")
    try:
        yield store
    finally:
        store.close()


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


def test_extract_description_reads_the_real_page() -> None:
    assert extract_description(DETAIL_HTML).startswith(DESCRIPTION_START)


def test_extract_description_is_none_for_an_empty_page() -> None:
    assert extract_description("<html><body><p>Short.</p></body></html>") is None


def test_labelled_table_description_is_used() -> None:
    html = (
        "<table><tr><th>Procurment Description</th>"
        "<td>Channelization of the river</td></tr></table>"
    )
    assert extract_description(html) == "Channelization of the river"


def test_empty_labelled_description_beats_site_boilerplate() -> None:
    """GB PPRA: meta says "Public Procurement Regulatory Authority".

    The page's own Description field is empty, so the honest answer is
    None, not the site's boilerplate tagline.
    """
    assert extract_description(GB_HTML) is None


def test_labelled_heading_is_preferred_over_meta() -> None:
    assert extract_description(DETAIL_HTML).startswith(DESCRIPTION_START)


def test_extract_document_urls_is_absolute_and_deduplicated() -> None:
    html = (
        '<a href="/files/a.pdf">a</a>'
        '<a href="/files/a.pdf">a again</a>'
        '<a href="/tenders/2">page</a>'
        '<a href="mailto:x@example.com">mail</a>'
    )
    urls = extract_document_urls(html, "https://fake.example/tenders/1")
    assert urls == ["https://fake.example/files/a.pdf"]


def test_looks_like_document() -> None:
    assert looks_like_document("https://x.example/a/b.PDF")
    assert looks_like_document("https://x.example/download?f=notice.pdf")
    # PPRA serves documents as /pdf?file=<base64> with no extension.
    assert looks_like_document("https://epms.ppra.gov.pk/pdf?file=abc==")
    assert not looks_like_document("https://x.example/tenders/1")
    assert not looks_like_document("https://x.example/tenders?page=2")


def test_shared_urls_finds_pages_used_twice() -> None:
    raws = [
        make_raw("1", "https://fake.example/list"),
        make_raw("2", "https://fake.example/list"),
        make_raw("3", "https://fake.example/tender/3"),
    ]
    assert shared_urls(raws) == frozenset({"https://fake.example/list"})


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://fake.example/", "site root"),
        ("https://fake.example/tender/1.pdf", "URL is a document, not a page"),
        ("https://fake.example/list", "URL is shared by several listings"),
    ],
)
def test_skip_reasons(url: str, expected: str) -> None:
    shared = frozenset({"https://fake.example/list"})
    assert generic_skip_reason(url, shared).startswith(expected)


def test_offline_is_always_skipped() -> None:
    assert generic_skip_reason(
        "https://fake.example/tender/1", frozenset(), offline=True
    ) == "offline mode"


# ---------------------------------------------------------------------------
# run() integration: happy path, gaps only, document union
# ---------------------------------------------------------------------------


def test_generic_detail_fills_description_and_documents(storage) -> None:
    raw = make_raw()
    http = FakeHttp({raw.url: DETAIL_HTML})
    adapter = ListingOnlyAdapter([raw], http_client=http)

    result = adapter.run(storage, generic_detail=True)

    assert result.found == 1
    assert result.created == 1
    assert result.failed == 0
    assert result.detail_failures == 0
    assert result.enriched == 1
    assert http.calls == [raw.url]
    row = storage.get_opportunity(1)
    assert row["description"].startswith(DESCRIPTION_START)
    # The page links are relative (/pdf?file=...), so they resolve
    # against the URL the page was fetched from.
    assert storage._stored_document_urls(1) == [
        f"https://fake.example/pdf?file={name}"
        for name in (
            "dGVuZGVyX2F0dGFjaG1lbnRzL1NCRF8wMTAtMjYucGRm",
            "YWR2ZXJ0aXNlbWVudF9kb2NzL1B1YmxpY19Ob3RpZmljYXRpb25fZS1QYWtf"
            "QWNxdWlzaXRpb25fYW5kX0Rpc3Bvc2FsX1N5c3RlbV9FUEFEU18xLnBkZg==",
        )
    ]


def test_listing_snippet_is_never_overwritten(storage) -> None:
    raw = make_raw(description="Listing snippet.")
    http = FakeHttp({raw.url: DETAIL_HTML})
    adapter = ListingOnlyAdapter([raw], http_client=http)

    adapter.run(storage, generic_detail=True)

    assert storage.get_opportunity(1)["description"] == "Listing snippet."


def test_documents_are_unioned(storage) -> None:
    listing_doc = "https://fake.example/files/listing.pdf"
    raw = make_raw(documents=(listing_doc,))
    http = FakeHttp({raw.url: DETAIL_HTML})
    adapter = ListingOnlyAdapter([raw], http_client=http)

    adapter.run(storage, generic_detail=True)

    urls = storage._stored_document_urls(1)
    assert urls[0] == listing_doc
    assert len(urls) == 3
    assert len(set(urls)) == 3


# ---------------------------------------------------------------------------
# guards: no fetch for listing pages, documents, site root, offline
# ---------------------------------------------------------------------------


def test_shared_url_is_not_fetched(storage) -> None:
    raws = [
        make_raw("1", "https://fake.example/list"),
        make_raw("2", "https://fake.example/list"),
    ]
    http = FakeHttp({})
    adapter = ListingOnlyAdapter(raws, http_client=http)

    result = adapter.run(storage, generic_detail=True)

    assert http.calls == []
    assert result.found == 2
    assert result.detail_failures == 0


def test_direct_document_url_is_not_fetched(storage) -> None:
    http = FakeHttp({})
    adapter = ListingOnlyAdapter(
        [make_raw(url="https://fake.example/files/nit.pdf")], http_client=http
    )

    result = adapter.run(storage, generic_detail=True)

    assert http.calls == []
    assert result.detail_failures == 0


def test_site_root_is_not_fetched(storage) -> None:
    http = FakeHttp({})
    adapter = ListingOnlyAdapter([make_raw(url="https://fake.example/")],
                                 http_client=http)

    result = adapter.run(storage, generic_detail=True)

    assert http.calls == []
    assert result.found == 1
    assert result.created == 1


def test_offline_mode_makes_no_request(tmp_path) -> None:
    http = FakeHttp({})
    raw = make_raw()
    adapter = ListingOnlyAdapter([raw], http_client=http, offline=True)
    store = Storage(tmp_path / "offline.db")
    try:
        result = adapter.run(store, generic_detail=True)
        assert store.get_opportunity(1)["description"] is None
    finally:
        store.close()
    assert http.calls == []
    assert result.found == 1
    assert result.failed == 0
    assert result.detail_failures == 0


# ---------------------------------------------------------------------------
# limits and failure isolation
# ---------------------------------------------------------------------------


def test_enrich_limit_is_shared_and_respected(storage) -> None:
    raws = [
        make_raw("1", "https://fake.example/tender/1"),
        make_raw("2", "https://fake.example/tender/2"),
        make_raw("3", "https://fake.example/tender/3"),
    ]
    http = FakeHttp({raw.url: DETAIL_HTML for raw in raws})
    adapter = ListingOnlyAdapter(raws, http_client=http)

    result = adapter.run(storage, generic_detail=True, enrich_limit=2)

    assert len(http.calls) == 2
    assert result.enriched == 2
    assert result.created == 3


def test_one_failed_detail_does_not_stop_the_run(storage) -> None:
    broken = make_raw("1", "https://fake.example/tender/1")
    good = make_raw("2", "https://fake.example/tender/2")
    http = FakeHttp({broken.url: RuntimeError("boom"), good.url: DETAIL_HTML})
    adapter = ListingOnlyAdapter([broken, good], http_client=http)

    result = adapter.run(storage, generic_detail=True)

    assert result.found == 2
    assert result.created == 2
    assert result.failed == 0
    assert result.detail_failures == 1
    assert "boom" in result.errors[0]
    assert storage.get_opportunity(2)["description"].startswith(DESCRIPTION_START)


def test_robots_refusal_is_a_counted_failure(storage) -> None:
    raw = make_raw()
    http = FakeHttp({raw.url: RobotsDisallowedError("robots.txt says no")})
    adapter = ListingOnlyAdapter([raw], http_client=http)

    result = adapter.run(storage, generic_detail=True)

    assert http.calls == [raw.url]  # one attempt, never a bypass or retry
    assert result.detail_failures == 1
    assert result.failed == 0
    assert result.created == 1
    assert "RobotsDisallowedError" in result.errors[0]


def test_own_parser_is_left_alone(storage) -> None:
    http = FakeHttp({})
    adapter = OwnParserAdapter([make_raw()], http_client=http)

    result = adapter.run(storage, generic_detail=True)

    assert adapter.supports_detail_enrichment() is True
    assert http.calls == []
    assert result.detail_failures == 0


def test_generic_flag_off_makes_no_detail_request(storage) -> None:
    http = FakeHttp({})
    adapter = ListingOnlyAdapter([make_raw()], http_client=http)

    result = adapter.run(storage)

    assert http.calls == []
    assert result.enriched == 0


# ---------------------------------------------------------------------------
# ops.run_source: the flag is passed only when True
# ---------------------------------------------------------------------------


class RecordingAdapter:
    """Accepts the new keyword and records it."""

    source_name = "Recorder"

    def __init__(self) -> None:
        self.seen: dict[str, object] = {}

    def run(
        self,
        storage=None,  # noqa: ANN001
        since=None,  # noqa: ANN001
        enrich_details: bool = False,
        enrich_limit: int | None = None,
        **kwargs: object,
    ) -> RunResult:
        self.seen = dict(kwargs)
        return RunResult(found=0, created=0)


class StrictAdapter:
    """Old-style signature with no ``generic_detail`` parameter."""

    source_name = "Strict"

    def run(
        self,
        storage=None,  # noqa: ANN001
        since=None,  # noqa: ANN001
        enrich_details: bool = False,
        enrich_limit: int | None = None,
    ) -> RunResult:
        return RunResult(found=0, created=0)


def _spec(name: str) -> SourceSpec:
    return SourceSpec(
        key="fake",
        source_name=name,
        base_url="https://fake.example",
        adapter_type="FakeAdapter",
        terms_checked=True,
    )


def test_ops_omits_the_flag_when_off(storage) -> None:
    run_source(storage, StrictAdapter(), "fake", registry_spec=_spec("Strict"))


def test_ops_passes_the_flag_when_on(storage) -> None:
    adapter = RecordingAdapter()
    run_source(
        storage,
        adapter,
        "fake",
        registry_spec=_spec("Recorder"),
        generic_detail=True,
    )
    assert adapter.seen == {"generic_detail": True}


# ----------------------------------------------------------------------
# embedded document viewers and boilerplate meta tags (real-page findings)
# ----------------------------------------------------------------------

EPADS_BASE = "https://epads.gov.pk/opportunities/federal/procurements/233733"


class TestEmbeddedDocumentsAndMeta:
    def test_iframe_viewer_is_a_document_link(self) -> None:
        # EPADS embeds the bidding document: no extension, no download hint.
        html = (
            '<div><iframe class="iframe-content" '
            'src="https://pa.epads.gov.pk/procurement/goods/224366/sbd">'
            "</iframe></div>"
        )
        assert extract_document_urls(html, EPADS_BASE) == [
            "https://pa.epads.gov.pk/procurement/goods/224366/sbd"
        ]

    def test_embed_and_object_sources_count_and_stay_in_page_order(self) -> None:
        html = (
            '<a href="/files/a.pdf">a</a>'
            '<embed src="/viewer/b">'
            '<object data="https://host.example/c"></object>'
        )
        assert extract_document_urls(html, EPADS_BASE) == [
            "https://epads.gov.pk/files/a.pdf",
            "https://epads.gov.pk/viewer/b",
            "https://host.example/c",
        ]

    def test_tracking_iframes_are_never_documents(self) -> None:
        html = (
            '<iframe src="https://www.googletagmanager.com/ns.html?id=GTM-X"></iframe>'
            '<iframe src="https://www.youtube.com/embed/abc"></iframe>'
            '<iframe src="javascript:void(0)"></iframe>'
            '<iframe src="#frame"></iframe>'
        )
        assert extract_document_urls(html, EPADS_BASE) == []

    def test_duplicate_embed_and_link_collapse(self) -> None:
        html = (
            '<a href="https://x.example/doc.pdf">x</a>'
            '<iframe src="https://x.example/doc.pdf"></iframe>'
        )
        assert extract_document_urls(html, EPADS_BASE) == ["https://x.example/doc.pdf"]

    @pytest.mark.parametrize(
        "tagline",
        [
            "Public Procurement Regulatory Authority",
            "Find your flights and exclusive deals. Discover, book and travel with us.",
        ],
    )
    def test_site_tagline_in_meta_is_not_a_description(self, tagline: str) -> None:
        html = (
            f'<html><head><meta name="description" content="{tagline}">'
            f'<meta property="og:description" content="{tagline}"></head>'
            "<body><div>Tender page</div></body></html>"
        )
        assert extract_description(html) is None

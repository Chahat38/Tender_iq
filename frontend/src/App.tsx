import { useEffect, useMemo, useState } from "react";
import {
  ApiError,
  getFacets,
  isAbortError,
  listLocations,
  listOpportunities,
  listSources,
  searchOpportunities,
} from "./api";
import type { ListParams } from "./api";
import type { Opportunity, SearchHit, Source } from "./types";
import { OpportunityDetail } from "./components/OpportunityDetail";
import { OpportunityTable, type TableRow } from "./components/OpportunityTable";
import { Pagination } from "./components/Pagination";
import { SearchBar } from "./components/SearchBar";
import { FilterBar, type FilterValues } from "./components/FilterBar";
import {
  filtersAreDefault,
  filtersFromQuery,
  filtersToQuery,
} from "./components/FilterBar";
import { NavBar, type PageName } from "./components/NavBar";
import { NotificationsPage } from "./pages/NotificationsPage";
import { SourcesPage } from "./pages/SourcesPage";

const PAGE_SIZE = 20;

type Route =
  | { page: "tenders" }
  | { page: "detail"; id: number }
  | { page: "notifications" }
  | { page: "sources" };

/** Hash-based routing: #/tenders, #/tender/:id, #/notifications, #/sources. */
function parseHash(hash: string): Route {
  const path = hash.replace(/^#/, "") || "/";
  if (path === "/tenders" || path === "/") {
    return { page: "tenders" };
  }
  const detailMatch = path.match(/^\/tender\/(\d+)$/);
  if (detailMatch) {
    return { page: "detail", id: Number(detailMatch[1]) };
  }
  if (path.startsWith("/notifications")) {
    return { page: "notifications" };
  }
  if (path.startsWith("/sources")) {
    return { page: "sources" };
  }
  return { page: "tenders" };
}

function pageName(route: Route): PageName {
  if (route.page === "notifications") {
    return "notifications";
  }
  if (route.page === "sources") {
    return "sources";
  }
  return "home";
}

/** Footer credit listing every registered source, so new sources need no edit. */
function sourceFootnote(sources: Source[]): string {
  // Only portals that actually hold tenders are named in the footer.
  const names = sources
    .filter((source) => source.opportunity_count > 0)
    .map((source) => source.name);
  if (names.length === 0) {
    return "Pakistan's public procurement portals.";
  }
  if (names.length === 1) {
    return `${names[0]} pages.`;
  }
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]} pages.`;
}

function toRow(opportunity: Opportunity): TableRow {
  return {
    id: opportunity.id,
    title: opportunity.title,
    organization: opportunity.organization,
    referenceNumber: opportunity.reference_number,
    deadline: opportunity.deadline,
    externalId: opportunity.external_id,
    snippet: null,
    sourceUrl: opportunity.source_url,
    documents: opportunity.documents ?? [],
    documentCount: opportunity.document_count ?? 0,
  };
}

function hitToRow(hit: SearchHit): TableRow {
  return {
    id: hit.opportunity_id,
    title: hit.title,
    organization: hit.organization,
    referenceNumber: hit.reference_number,
    deadline: hit.deadline,
    externalId: hit.external_id,
    snippet: hit.snippet,
    sourceUrl: hit.source_url,
    documents: [],
    documentCount: 0,
  };
}

/**
 * Multi-page read-only UI over the TenderScout API. Hash routes keep the
 * tenders list, its filters and pagination alive while the user peeks at a
 * detail page, the notification feeds or the sources list and then comes
 * back. A non-empty search query switches the list to FTS5 results; the
 * active filters travel with the keyword, so search narrows inside the
 * current city / category / source / deadline selection.
 */
export default function App() {
  const [route, setRoute] = useState<Route>(() => parseHash(window.location.hash));
  const [sources, setSources] = useState<Source[]>([]);
  const [locations, setLocations] = useState<string[]>([]);
  const [categories, setCategories] = useState<string[]>([]);
  const [sectors, setSectors] = useState<string[]>([]);
  const [departments, setDepartments] = useState<string[]>([]);
  const [procurementTypes, setProcurementTypes] = useState<string[]>([]);
  /** Portals with tenders for the active keyword; unset while browsing. */
  const [sourceFacetIds, setSourceFacetIds] = useState<number[] | undefined>(
    undefined,
  );
  const initialParams = new URLSearchParams(
    window.location.hash.includes("?")
      ? window.location.hash.split("?", 2)[1]
      : "",
  );
  const [filters, setFilters] = useState<FilterValues>(() =>
    filtersFromQuery(initialParams.toString()),
  );
  const [searchInput, setSearchInput] = useState(
    () => initialParams.get("q") ?? "",
  );
  const [searchQuery, setSearchQuery] = useState(
    () => initialParams.get("q") ?? "",
  );
  const [offset, setOffset] = useState(0);
  const [rows, setRows] = useState<TableRow[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const onHashChange = () => {
      setRoute(parseHash(window.location.hash));
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  function navigate(hash: string) {
    if (window.location.hash === hash) {
      window.scrollTo(0, 0);
      return;
    }
    window.location.hash = hash;
  }

  function openDetail(id: number) {
    navigate(`#/tender/${id}`);
  }

  // Sources load once and every registered portal stays selectable in the
  // merged Source dropdown (including ones with no IT tender right now).
  useEffect(() => {
    const controller = new AbortController();
    listSources(controller.signal)
      .then(setSources)
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) {
          return;
        }
        setSources([]);
      });
    return () => controller.abort();
  }, []);

  // While browsing, cities use the complete canonical list, not the
  // tender-scoped facets, so the city dropdown never looks half empty. A
  // keyword search replaces it with the facets of its own matches (see the
  // facet effect below).
  useEffect(() => {
    if (searchQuery) {
      return;
    }
    const controller = new AbortController();
    listLocations(controller.signal)
      .then(setLocations)
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) {
          return;
        }
        setLocations([]);
      });
    return () => controller.abort();
  }, [searchQuery]);

  // Every dropdown follows the live facets, so each option leads to at
  // least one tender; each facet ignores its own filter, keeping the
  // current choice valid. Industry, category and department list only the
  // values the tenders carry, and a keyword search narrows them all to
  // its own matches, so no option is offered that the results lack.
  useEffect(() => {
    const controller = new AbortController();
    getFacets(
      {
        q: searchQuery || undefined,
        sourceKinds:
          filters.sourceKinds.length === 0 ? undefined : filters.sourceKinds,
        sourceIds:
          filters.sourceIds.length > 0 ? filters.sourceIds : undefined,
        location: filters.location || undefined,
        category: filters.category || undefined,
        sector: filters.sector || undefined,
        department: filters.department || undefined,
        procurementType: filters.procurementType || undefined,
        buyer: filters.buyer || undefined,
        status: filters.status || undefined,
        exclude:
          filters.excludeWords.length > 0 ? filters.excludeWords : undefined,
        deadlineFrom: filters.deadlineFrom || undefined,
        deadlineTo: filters.deadlineTo || undefined,
        includeDuplicates: filters.includeDuplicates || undefined,
      },
      controller.signal,
    )
      .then((next) => {
        const keywordScope = searchQuery.trim() !== "";
        setCategories(next.categories);
        setSectors(next.sectors);
        setDepartments(next.departments);
        setProcurementTypes(next.procurement_types);
        setSourceFacetIds(keywordScope ? next.source_ids : undefined);
        if (keywordScope) {
          setLocations(next.locations);
        }
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) {
          return;
        }
        // Keep the options already on screen: a failed facet refresh must
        // not empty every dropdown.
      });
    return () => controller.abort();
  }, [
    searchQuery,
    filters.sourceKinds,
    filters.sourceIds,
    filters.location,
    filters.category,
    filters.sector,
    filters.department,
    filters.procurementType,
    filters.buyer,
    filters.status,
    filters.excludeWords,
    filters.deadlineFrom,
    filters.deadlineTo,
    filters.includeDuplicates,
  ]);

  useEffect(() => {
    if (route.page !== "tenders") {
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const params = { limit: PAGE_SIZE, offset };
    // The same filter selection is sent to /search, so a keyword narrows
    // inside the chosen filters instead of pausing them.
    const filterParams: ListParams = {
      sourceKinds:
        filters.sourceKinds.length === 0 ? undefined : filters.sourceKinds,
      sourceIds: filters.sourceIds.length > 0 ? filters.sourceIds : undefined,
      location: filters.location || undefined,
      category: filters.category || undefined,
      sector: filters.sector || undefined,
      department: filters.department || undefined,
      procurementType: filters.procurementType || undefined,
      buyer: filters.buyer || undefined,
      status: filters.status || undefined,
      exclude:
        filters.excludeWords.length > 0 ? filters.excludeWords : undefined,
      includeDuplicates: filters.includeDuplicates || undefined,
      deadlineFrom: filters.deadlineFrom || undefined,
      deadlineTo: filters.deadlineTo || undefined,
    };
    const load = searchQuery
      ? searchOpportunities(
          searchQuery,
          { ...params, ...filterParams },
          controller.signal,
        ).then((page) => {
          setRows(page.results.map(hitToRow));
          setTotal(page.total);
        })
      : listOpportunities(
          { ...params, ...filterParams, sort: filters.sort },
          controller.signal,
        ).then((page) => {
          setRows(page.opportunities.map(toRow));
          setTotal(page.total);
        });
    load
      .catch((err: unknown) => {
        if (controller.signal.aborted || isAbortError(err)) {
          return;
        }
        setRows([]);
        setTotal(0);
        if (err instanceof ApiError && err.status === 503) {
          setError(
            "Full-text search is unavailable on this server (SQLite build without FTS5).",
          );
        } else if (err instanceof ApiError) {
          setError(`API error ${err.status}: ${err.detail}`);
        } else {
          setError(String(err));
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [route.page, searchQuery, offset, filters]);

  // Keep the filter state in the URL, so a view can be shared and the
  // back button restores it. Only the tenders page owns the query string.
  useEffect(() => {
    if (route.page !== "tenders") {
      return;
    }
    const params = new URLSearchParams(filtersToQuery(filters));
    if (searchQuery.trim()) {
      params.set("q", searchQuery.trim());
    }
    const query = params.toString();
    const next = `#/tenders${query ? `?${query}` : ""}`;
    if (window.location.hash !== next) {
      window.history.replaceState(null, "", next);
    }
  }, [filters, searchQuery, route.page]);

  function handleFiltersChange(next: FilterValues) {
    setFilters(next);
    setOffset(0);
  }

  function handleSubmitSearch(query: string) {
    setSearchInput(query);
    setSearchQuery(query);
    setOffset(0);
  }

  function handleClearSearch() {
    setSearchInput("");
    setSearchQuery("");
    setOffset(0);
  }

  // The vocabulary the search box predicts from: every browse facet plus
  // the source names, de-duplicated. Built once per facet load so typing
  // stays cheap.
  const searchSuggestions = useMemo(
    () =>
      Array.from(
        new Set([
          ...sectors,
          ...categories,
          ...departments,
          ...locations,
          ...procurementTypes,
          ...sources.map((source) => source.name),
        ]),
      ),
    [
      sectors,
      categories,
      departments,
      locations,
      procurementTypes,
      sources,
    ],
  );

  return (
    <div className="flex min-h-screen flex-col overflow-x-hidden bg-slate-950 text-slate-100">
      <NavBar page={pageName(route)} onNavigate={navigate} />
      <main className="mx-auto w-full max-w-6xl flex-1 px-6 py-8">
        {route.page === "detail" ? (
          <OpportunityDetail
            id={route.id}
            onBack={() => navigate("#/tenders")}
          />
        ) : route.page === "notifications" ? (
          <NotificationsPage onSelectTender={openDetail} />
        ) : route.page === "sources" ? (
          <SourcesPage />
        ) : (
          <>
            <section className="relative overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/70 p-4 sm:p-8">
              <div
                aria-hidden="true"
                className="pointer-events-none absolute -right-24 -top-24 h-64 w-64 rounded-full bg-gradient-to-br from-sky-500/20 to-indigo-500/10 blur-2xl"
              />
              <div className="relative">
                <span className="inline-flex items-center gap-1.5 rounded-full border border-sky-500/30 bg-sky-500/10 px-2.5 py-1 text-[11px] font-semibold uppercase tracking-wider text-sky-300">
                  <span className="h-1.5 w-1.5 rounded-full bg-sky-400" />
                  Live public tender tracker
                </span>
                <h1 className="mt-2 text-xl font-bold tracking-tight text-slate-50 sm:mt-4 sm:text-3xl">
                  Public tenders, one clear list
                </h1>
                <p className="mt-3 hidden max-w-2xl text-sm leading-relaxed text-slate-400 sm:block sm:text-base">
                  TenderScout AI pulls verified public procurement notices from
                  Pakistan&apos;s official portals, collapses duplicates onto one
                  record, and watches deadlines for you. Search, filter, and
                  draft bid documents from a tender&apos;s detail page.
                </p>
                <div className="mt-6 hidden flex-wrap items-center gap-3 sm:flex">
                  <button
                    type="button"
                    onClick={() => navigate("#/notifications")}
                    className="rounded-xl bg-gradient-to-r from-sky-500 to-indigo-500 px-5 py-2.5 text-sm font-semibold text-white shadow-md shadow-sky-500/25 transition hover:from-sky-400 hover:to-indigo-400 active:scale-[0.99]"
                  >
                    View notifications
                  </button>
                  <button
                    type="button"
                    onClick={() => navigate("#/sources")}
                    className="rounded-xl border border-slate-700 px-5 py-2.5 text-sm font-medium text-slate-300 transition hover:border-slate-600 hover:bg-slate-800"
                  >
                    See sources
                  </button>
                </div>
                <div className="mt-6 flex flex-wrap gap-2">
                  <span className="inline-flex items-center gap-1.5 rounded-full border border-slate-700 bg-slate-900/80 px-3 py-1.5 text-xs text-slate-300">
                    <span className="font-mono font-semibold text-sky-300">
                      {sources.length}
                    </span>
                    verified sources
                  </span>
                  <span className="inline-flex items-center gap-1.5 rounded-full border border-slate-700 bg-slate-900/80 px-3 py-1.5 text-xs text-slate-300">
                    <span className="font-mono font-semibold text-sky-300">
                      {total.toLocaleString("en-US")}
                    </span>
                    {searchQuery || !filtersAreDefault(filters)
                      ? "matching tenders"
                      : "live tenders"}
                  </span>
                </div>
              </div>
            </section>

            <div className="mt-6">
              <SearchBar
                value={searchInput}
                active={searchQuery !== ""}
                suggestions={searchSuggestions}
                onValueChange={setSearchInput}
                onSubmit={handleSubmitSearch}
                onClear={handleClearSearch}
              />
            </div>

            <div className="mt-4">
              <FilterBar
                values={filters}
                sources={sources}
                locations={locations}
                categories={categories}
                sectors={sectors}
                departments={departments}
                procurementTypes={procurementTypes}
                visibleSourceIds={sourceFacetIds}
                disabled={false}
                onChange={handleFiltersChange}
              />
            </div>

            {searchQuery ? (
              <p className="mt-4 text-sm text-slate-400">
                Search results for{" "}
                <span className="font-medium text-slate-200">
                  “{searchQuery}”
                </span>{" "}
                · within your filters
              </p>
            ) : null}
            {!filters.includeDuplicates && !error ? (
              <p className="mt-4 text-xs text-slate-500">
                {total.toLocaleString("en-US")} tenders match. Showing{" "}
                {Math.min(PAGE_SIZE, Math.max(total - offset, 0)).toLocaleString(
                  "en-US",
                )}{" "}
                on this page. Duplicates are collapsed — tick “Show mirror
                listings” to see every portal&apos;s copy.
              </p>
            ) : null}

            {error !== null ? (
              <div
                role="alert"
                className="mt-4 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-200"
              >
                {error}
              </div>
            ) : (
              <div className="mt-4">
                <OpportunityTable
                  rows={rows}
                  loading={loading}
                  onSelect={openDetail}
                />
                <Pagination
                  offset={offset}
                  limit={PAGE_SIZE}
                  total={total}
                  onPage={setOffset}
                />
              </div>
            )}
          </>
        )}
      </main>
      <footer className="border-t border-slate-800/70 px-6 py-6">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 text-xs text-slate-600">
          <p>
            Data from public {sourceFootnote(sources)}
          </p>
          <p>TenderScoutBot/0.1 · read-only API · insights that matter.</p>
        </div>
      </footer>
    </div>
  );
}
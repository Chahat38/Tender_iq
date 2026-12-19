import { useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  getFacets,
  isAbortError,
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
  EMPTY_FILTERS,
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
    firstSeenAt: opportunity.first_seen_at,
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
  const [facetCounts, setFacetCounts] = useState<
    Record<string, Record<string, number>>
  >({});
  const [notices, setNotices] = useState<string[]>([]);
  const loadSeq = useRef(0);
  const facetSeq = useRef(0);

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

  // Every dropdown ALWAYS comes from /facets, scoped to the other active
  // filters and keyword, with counts ("Lahore (24)"). Zero-result options
  // are never offered. After each facet refresh every selected value is
  // re-validated; invalid selections are cleared with a visible notice.
  useEffect(() => {
    const controller = new AbortController();
    const seq = ++facetSeq.current;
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
        includeDuplicates: filters.includeDuplicates || undefined,
      },
      controller.signal,
    )
      .then((next) => {
        if (seq !== facetSeq.current || controller.signal.aborted) {
          return;
        }
        setCategories(next.categories);
        setSectors(next.sectors);
        setDepartments(next.departments);
        setProcurementTypes(next.procurement_types);
        setLocations(next.locations);
        setSourceFacetIds(next.source_ids);
        setFacetCounts(next.counts ?? {});

        const cleared: string[] = [];
        const nextFilters: FilterValues = { ...filters };
        const checks: {
          key: "location" | "sector" | "category" | "department" | "procurementType";
          label: string;
          offered: string[];
        }[] = [
          { key: "location", label: "City", offered: next.locations },
          { key: "sector", label: "Industry", offered: next.sectors },
          { key: "category", label: "Category", offered: next.categories },
          { key: "department", label: "Department", offered: next.departments },
          {
            key: "procurementType",
            label: "Type",
            offered: next.procurement_types,
          },
        ];
        for (const check of checks) {
          const value = nextFilters[check.key];
          if (
            value &&
            !check.offered.some(
              (option) => option.toLowerCase() === value.toLowerCase(),
            )
          ) {
            nextFilters[check.key] = "";
            cleared.push(
              `${check.label} '${value}' cleared: no matching tenders`,
            );
          }
        }
        const offeredSources = new Set(next.source_ids);
        const keptSources = nextFilters.sourceIds.filter((id) =>
          offeredSources.has(id),
        );
        if (keptSources.length !== nextFilters.sourceIds.length) {
          for (const id of nextFilters.sourceIds) {
            if (!offeredSources.has(id)) {
              const name = sources.find((s) => s.id === id)?.name ?? String(id);
              cleared.push(
                `Source '${name}' cleared: no matching tenders`,
              );
            }
          }
          nextFilters.sourceIds = keptSources;
        }
        if (cleared.length > 0) {
          setFilters(nextFilters);
          setOffset(0);
          setNotices((prev) => Array.from(new Set([...prev, ...cleared])));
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
    sources,
    filters.sourceKinds,
    filters.sourceIds,
    filters.location,
    filters.category,
    filters.sector,
    filters.department,
    filters.procurementType,
    filters.includeDuplicates,
  ]);

  useEffect(() => {
    if (route.page !== "tenders") {
      return;
    }
    const controller = new AbortController();
    const seq = ++loadSeq.current;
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
      includeDuplicates: filters.includeDuplicates || undefined,
    };
    const load = searchQuery
      ? searchOpportunities(
          searchQuery,
          { ...params, ...filterParams },
          controller.signal,
        ).then((page) => {
          if (seq !== loadSeq.current) return;
          setRows(page.results.map(hitToRow));
          setTotal(page.total);
        })
      : listOpportunities(
          { ...params, ...filterParams, sort: filters.sort },
          controller.signal,
        ).then((page) => {
          if (seq !== loadSeq.current) return;
          setRows(page.opportunities.map(toRow));
          setTotal(page.total);
        });
    load
      .catch((err: unknown) => {
        if (
          controller.signal.aborted ||
          isAbortError(err) ||
          seq !== loadSeq.current
        ) {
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
        // Only the newest request may hide the spinner: an aborted
        // request finishing late must never clear a newer one's loading.
        if (seq === loadSeq.current) {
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
    setNotices([]);
    setFilters(next);
    setOffset(0);
  }

  type Chip = { key: string; label: string; remove: () => void };
  const activeChips: Chip[] = [];
  const sourceNameById = new Map(sources.map((s) => [s.id, s.name]));
  if (searchQuery.trim()) {
    activeChips.push({
      key: "search",
      label: `Search: ${searchQuery.trim()}`,
      remove: handleClearSearch,
    });
  }
  for (const id of filters.sourceIds) {
    activeChips.push({
      key: `source:${id}`,
      label: `Source: ${sourceNameById.get(id) ?? id}`,
      remove: () =>
        handleFiltersChange({
          ...filters,
          sourceIds: filters.sourceIds.filter((item) => item !== id),
        }),
    });
  }
  if (filters.location) {
    activeChips.push({
      key: "location",
      label: `City: ${filters.location}`,
      remove: () => handleFiltersChange({ ...filters, location: "" }),
    });
  }
  if (filters.sector) {
    activeChips.push({
      key: "sector",
      label: `Industry: ${filters.sector}`,
      remove: () => handleFiltersChange({ ...filters, sector: "" }),
    });
  }
  if (filters.category) {
    activeChips.push({
      key: "category",
      label: `Category: ${filters.category}`,
      remove: () => handleFiltersChange({ ...filters, category: "" }),
    });
  }
  if (filters.department) {
    activeChips.push({
      key: "department",
      label: `Department: ${filters.department}`,
      remove: () => handleFiltersChange({ ...filters, department: "" }),
    });
  }
  if (filters.procurementType) {
    activeChips.push({
      key: "procurementType",
      label: `Type: ${filters.procurementType}`,
      remove: () => handleFiltersChange({ ...filters, procurementType: "" }),
    });
  }
  if (filters.sort !== "closing") {
    activeChips.push({
      key: "sort",
      label: `Sort: ${filters.sort === "newest" ? "Newest first" : filters.sort}`,
      remove: () => handleFiltersChange({ ...filters, sort: "closing" }),
    });
  }
  if (filters.includeDuplicates) {
    activeChips.push({
      key: "includeDuplicates",
      label: "Mirror listings",
      remove: () =>
        handleFiltersChange({ ...filters, includeDuplicates: false }),
    });
  }
  const hasNonDefaultSourceKinds =
    filters.sourceKinds.length > 0 &&
    !(
      filters.sourceKinds.length === 2 &&
      filters.sourceKinds.includes("government") &&
      filters.sourceKinds.includes("corporate")
    );
  if (hasNonDefaultSourceKinds) {
    activeChips.push({
      key: "sourceKinds",
      label: `Source type: ${filters.sourceKinds.join(", ")}`,
      remove: () =>
        handleFiltersChange({
          ...filters,
          sourceKinds: [...EMPTY_FILTERS.sourceKinds],
          sourceIds: [],
        }),
    });
  }
  function clearAll() {
    setSearchInput("");
    setSearchQuery("");
    handleFiltersChange({ ...EMPTY_FILTERS });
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
                  open a tender&apos;s page to fetch its details, documents and
                  answers from those files.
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
                counts={facetCounts}
                visibleSourceIds={sourceFacetIds}
                disabled={false}
                onChange={handleFiltersChange}
              />
            </div>

            {notices.length > 0 ? (
              <div
                role="status"
                className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-sm text-amber-200"
              >
                <div className="space-y-0.5">
                  {notices.map((notice) => (
                    <p key={notice}>{notice}</p>
                  ))}
                </div>
                <button
                  type="button"
                  onClick={() => setNotices([])}
                  className="rounded border border-amber-500/40 px-2 py-1 text-xs font-medium transition hover:bg-amber-500/20"
                >
                  Dismiss
                </button>
              </div>
            ) : null}

            {activeChips.length > 0 ? (
              <div className="mt-4 flex flex-wrap items-center gap-2">
                {activeChips.map((chip) => (
                  <span
                    key={chip.key}
                    className="inline-flex items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/10 py-1 pl-3 pr-1 text-xs text-sky-200"
                  >
                    {chip.label}
                    <button
                      type="button"
                      aria-label={`Remove ${chip.label}`}
                      title={`Remove ${chip.label}`}
                      onClick={chip.remove}
                      className="inline-flex h-5 w-5 items-center justify-center rounded-full transition hover:bg-sky-500/30"
                    >
                      ×
                    </button>
                  </span>
                ))}
                <button
                  type="button"
                  onClick={clearAll}
                  className="rounded-lg border border-slate-700 px-2.5 py-1 text-xs font-medium text-slate-300 transition hover:border-slate-600 hover:bg-slate-800"
                >
                  Clear all
                </button>
              </div>
            ) : null}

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
                  emptyState={
                    <div className="space-y-3">
                      <p className="text-base font-semibold text-slate-200">
                        No tenders match
                      </p>
                      {searchQuery.trim() ? (
                        <p className="text-sm text-slate-400">
                          Try fewer words or remove a filter.
                        </p>
                      ) : null}
                      {activeChips.length > 0 ? (
                        <div className="flex flex-wrap items-center justify-center gap-2">
                          {activeChips.map((chip) => (
                            <button
                              key={chip.key}
                              type="button"
                              onClick={chip.remove}
                              className="rounded-lg border border-slate-700 px-2.5 py-1 text-xs text-slate-300 transition hover:border-sky-500/50 hover:bg-slate-800"
                            >
                              Remove {chip.label}
                            </button>
                          ))}
                        </div>
                      ) : null}
                      <div>
                        <button
                          type="button"
                          onClick={clearAll}
                          className="rounded-lg bg-gradient-to-r from-sky-500 to-indigo-500 px-4 py-2 text-sm font-semibold text-white transition hover:from-sky-400 hover:to-indigo-400"
                        >
                          Clear all
                        </button>
                      </div>
                    </div>
                  }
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
/**
 * Typed read-only client for the TenderScout API (Stage 6/9 endpoints).
 *
 * The client is read-only except ``correctSector``: the product spec
 * requires one user-submitted industry correction. Every other path is
 * a GET.
 */

import type {
  DuplicateLink,
  NotificationsPage,
  OpportunityDetail,
  OpportunityPage,
  SearchPage,
  Source,
  SourceCoverage,
  TenderAnalysisRun,
  TenderChatResponse,
  TenderFetchDocument,
  TenderFetchFinish,
  TenderFetchStart,
} from "./types";

/**
 * Base URL of the API. Under the Vite dev server this is same-origin
 * "/api", which vite.config.ts proxies to the FastAPI process.
 * Override with VITE_API_BASE when the built app is served elsewhere.
 */
const API_BASE: string = import.meta.env.VITE_API_BASE ?? "/api";

/**
 * Optional shared token for the on-demand analysis endpoints. It is
 * empty in normal builds, where the server flag keeps those routes off.
 */
const ANALYSIS_TOKEN: string = import.meta.env.VITE_ANALYSIS_TOKEN ?? "";

function analysisHeaders(): Record<string, string> {
  return ANALYSIS_TOKEN ? { "X-Analysis-Token": ANALYSIS_TOKEN } : {};
}

/** Error raised for any non-2xx API response. */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(`API error ${status}: ${detail}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

/**
 * True when a request was cancelled (the effect unmounted or its inputs
 * changed) rather than failing. Cancellations are routine in React's dev
 * double-mount and on every filter change, so callers must not surface
 * them as API errors.
 */
export function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

async function requestJson<T>(
  path: string,
  signal?: AbortSignal,
  extraHeaders: Record<string, string> = {},
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    headers: { Accept: "application/json", ...extraHeaders },
    signal,
  });
  if (!response.ok) {
    throw new ApiError(response.status, await extractDetail(response));
  }
  return (await response.json()) as T;
}

async function requestJsonPost<T>(
  path: string,
  body: unknown,
  signal?: AbortSignal,
  extraHeaders: Record<string, string> = {},
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      ...extraHeaders,
    },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.ok) {
    throw new ApiError(response.status, await extractDetail(response));
  }
  return (await response.json()) as T;
}

async function requestJsonPut<T>(
  path: string,
  body: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: "PUT",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.ok) {
    throw new ApiError(response.status, await extractDetail(response));
  }
  return (await response.json()) as T;
}

/** Best-effort extraction of FastAPI's {"detail": ...} error body. */
async function extractDetail(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (body !== null && typeof body === "object" && "detail" in body) {
      const detail = (body as { detail: unknown }).detail;
      if (typeof detail === "string") {
        return detail;
      }
    }
    return JSON.stringify(body);
  } catch {
    return response.statusText || `HTTP ${response.status}`;
  }
}

function queryString(
  params: Record<string, string | number | boolean | undefined>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") {
      search.set(key, String(value));
    }
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

/** Tender source family shown in the Source filter. */
export type SourceKind = "government" | "corporate";

export interface ListParams {
  limit?: number;
  offset?: number;
  /** Restrict to these registered sources (browse mode only). */
  sourceIds?: number[];
  /** Restrict to source kinds: government portals and/or corporate
   * (state-owned enterprises publishing their own tenders). */
  sourceKinds?: SourceKind[];
  /** Keep rows whose location contains this text (city filter). */
  location?: string;
  /** Exact stored category, case-insensitive (facet value). */
  category?: string;
  /** Exact stored sector, case-insensitive (facet value). */
  sector?: string;
  /** Exact stored department, case-insensitive (facet value). */
  department?: string;
  /** Exact stored procurement type, case-insensitive (facet value). */
  procurementType?: string;
  /** Keyword whose tenders a facet call should be scoped to. */
  q?: string;
  /** Show every duplicate listing instead of one row per notice. */
  includeDuplicates?: boolean;
  /** Buyer typeahead: substring on the organisation name. */
  buyer?: string;
  /** open / closing (next 7 days) / closed. */
  status?: "open" | "closing" | "closed";
  /** Words to hide (comma-joined by this client); max 10. */
  exclude?: string[];
  /** newest = first seen/newest first; closing = soonest deadline first. */
  sort?: "newest" | "closing";
  /** Only deadlines strictly before this ISO datetime. */
  deadlineBefore?: string;
  /** Only deadlines strictly after this ISO datetime. */
  deadlineAfter?: string;
  /** Inclusive lower bound on the deadline's date (YYYY-MM-DD). */
  deadlineFrom?: string;
  /** Inclusive upper bound on the deadline's date (YYYY-MM-DD). */
  deadlineTo?: string;
}

/**
 * Query string for the browse filters, shared by the list and the
 * keyword search so both narrow by exactly the same selection.
 */
function filtersQuery(params: ListParams): string {
  const query = queryString({
    limit: params.limit,
    offset: params.offset,
    location: params.location,
    category: params.category,
    sector: params.sector,
    department: params.department,
    procurement_type: params.procurementType,
    buyer: params.buyer,
    status: params.status,
    exclude:
      params.exclude && params.exclude.length > 0
        ? params.exclude.join(",")
        : undefined,
    sort: params.sort,
    include_duplicates: params.includeDuplicates,
    deadline_before: params.deadlineBefore,
    deadline_after: params.deadlineAfter,
    deadline_from: params.deadlineFrom,
    deadline_to: params.deadlineTo,
  });
  // Repeated params: source_id=1&source_id=2 and
  // source_kind=government&source_kind=corporate.
  const sourceIds = (params.sourceIds ?? [])
    .map((sourceId) => `source_id=${sourceId}`)
    .join("&");
  const kinds = (params.sourceKinds ?? [])
    .map((kind) => `source_kind=${encodeURIComponent(kind)}`)
    .join("&");
  const search = [query.replace(/^\?/, ""), sourceIds, kinds]
    .filter(Boolean)
    .join("&");
  return search ? `?${search}` : "";
}

/** Newest-first page of opportunities. */
export function listOpportunities(
  params: ListParams = {},
  signal?: AbortSignal,
): Promise<OpportunityPage> {
  return requestJson<OpportunityPage>(
    `/opportunities${filtersQuery(params)}`,
    signal,
  );
}

/** One opportunity with its documents and update history. */
export function getOpportunity(
  id: number,
  signal?: AbortSignal,
): Promise<OpportunityDetail> {
  return requestJson<OpportunityDetail>(`/opportunities/${id}`, signal);
}

/** Other sources carrying the same notice (siblings of one duplicate group). */
export function getDuplicates(
  id: number,
  signal?: AbortSignal,
): Promise<DuplicateLink[]> {
  return requestJson<DuplicateLink[]>(`/opportunities/${id}/duplicates`, signal);
}

/**
 * FTS5 full-text search (bm25-ranked; lower rank = better).
 *
 * The active browse filters travel with the keyword, so search results
 * stay inside the chosen city / category / source / deadline
 * selection instead of ignoring it.
 */
export function searchOpportunities(
  query: string,
  params: ListParams = {},
  signal?: AbortSignal,
): Promise<SearchPage> {
  const keyword = queryString({ q: query }).replace(/^\?/, "");
  const filters = filtersQuery(params).replace(/^\?/, "");
  const search = [keyword, filters].filter(Boolean).join("&");
  return requestJson<SearchPage>(
    `/search${search ? `?${search}` : ""}`,
    signal,
  );
}

/** "New tenders" and "closing soon" buckets for the notifications UI. */
export function getNotifications(
  windowDays: number,
  limit = 50,
  signal?: AbortSignal,
  since?: string,
): Promise<NotificationsPage> {
  return requestJson<NotificationsPage>(
    `/notifications${queryString({ window_days: windowDays, limit, since })}`,
    signal,
  );
}

/** All registered procurement sources. */
export function listSources(signal?: AbortSignal): Promise<Source[]> {
  return requestJson<Source[]>("/sources", signal);
}

/** Requested-source coverage, including blocked/login-only entries. */
export function listCoverage(signal?: AbortSignal): Promise<SourceCoverage[]> {
  return requestJson<SourceCoverage[]>("/coverage", signal);
}

/**
 * City filter facet: distinct stored locations merged with the canonical
 * Pakistani city list, so every city is selectable even before a source
 * has supplied a location string.
 */
export function listLocations(signal?: AbortSignal): Promise<string[]> {
  return requestJson<string[]>("/locations?include_all=true", signal);
}

/** Distinct stored categories (category filter facet). */
export function listCategories(signal?: AbortSignal): Promise<string[]> {
  return requestJson<string[]>("/categories", signal);
}

/** Distinct stored sectors (sector filter facet). */
export function listSectors(signal?: AbortSignal): Promise<string[]> {
  return requestJson<string[]>("/sectors", signal);
}

/** URL of the stored copy of a document (only when `stored` is true). */
export function documentFileUrl(id: number): string {
  return `${API_BASE}/documents/${id}/file`;
}

/** Result of a "wrong industry" correction (POST). */
export interface SectorCorrection {
  opportunity_id: number;
  old_sector: string | null;
  sector: string;
  sector_source: string;
}

/**
 * Anonymous device id, created on first use. The app has no sign-in yet,
 * so the correction row records which device submitted it.
 */
function deviceUserId(): string {
  const key = "tenderscout_user_id";
  const existing = localStorage.getItem(key);
  if (existing) {
    return existing;
  }
  const uuid =
    typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const id = `device-${uuid}`;
  localStorage.setItem(key, id);
  return id;
}

/** Saved filters returned by GET/PUT /profiles/{id}/preferences. */
export interface SavedPreferences {
  user_id: string;
  sectors: string[];
  source_ids: number[];
  buyers: string[];
  updated_at: string | null;
}

/**
 * Save the browse filters that the alert worker must also apply.
 * An empty list clears that preference; it does not mean "match nothing".
 */
export function savePreferences(input: {
  sectors: string[];
  source_ids: number[];
  buyers: string[];
}): Promise<SavedPreferences> {
  return requestJsonPut<SavedPreferences>(
    `/profiles/${deviceUserId()}/preferences`,
    input,
  );
}

/** Report a wrong industry for one tender; applies at once. */
export function correctSector(
  id: number,
  sector: string,
  signal?: AbortSignal,
): Promise<SectorCorrection> {
  return requestJsonPost<SectorCorrection>(
    `/opportunities/${id}/sector-correction`,
    { user_id: deviceUserId(), sector },
    signal,
  );
}

/** Distinct stored departments (department filter facet). */
export function listDepartments(signal?: AbortSignal): Promise<string[]> {
  return requestJson<string[]>("/departments", signal);
}

/** Distinct stored procurement types (procurement_type filter facet). */
export function listProcurementTypes(signal?: AbortSignal): Promise<string[]> {
  return requestJson<string[]>("/procurement_types", signal);
}

/**
 * Filter options that still have matches under the other active filters.
 * Each list leaves its own filter out, so the current choice stays
 * selectable while every other dropdown only offers values that can
 * combine with it. With ``q`` set, every list is scoped to the keyword's
 * matches, so a dropdown never offers a value the search results lack.
 */
export interface Facets {
  provinces: string[];
  locations: string[];
  categories: string[];
  sectors: string[];
  departments: string[];
  procurement_types: string[];
  source_ids: number[];
  /** Value -> matching tender count per facet (locations keyed by city). */
  counts?: Record<string, Record<string, number>>;
}

/** Facet options for the given filters (GET /facets). */
export function getFacets(
  params: ListParams = {},
  signal?: AbortSignal,
): Promise<Facets> {
  const query = queryString({
    location: params.location,
    category: params.category,
    sector: params.sector,
    department: params.department,
    procurement_type: params.procurementType,
    buyer: params.buyer,
    status: params.status,
    exclude:
      params.exclude && params.exclude.length > 0
        ? params.exclude.join(",")
        : undefined,
    q: params.q,
    deadline_from: params.deadlineFrom,
    deadline_to: params.deadlineTo,
    include_duplicates: params.includeDuplicates,
  });
  const sourceIds = (params.sourceIds ?? [])
    .map((sourceId) => `source_id=${sourceId}`)
    .join("&");
  const kinds = (params.sourceKinds ?? [])
    .map((kind) => `source_kind=${encodeURIComponent(kind)}`)
    .join("&");
  const search = [query.replace(/^\?/, ""), sourceIds, kinds]
    .filter(Boolean)
    .join("&");
  return requestJson<Facets>(`/facets${search ? `?${search}` : ""}`, signal);
}

/** Stage 1: read the source page, save details and list candidates. */
export function startTenderFetch(
  opportunityId: number,
  force = false,
  signal?: AbortSignal,
): Promise<TenderFetchStart> {
  return requestJsonPost(
    `/opportunities/${opportunityId}/fetch/start`,
    { force },
    signal,
    analysisHeaders(),
  );
}

/** Stage 2: download, extract and store one candidate file. */
export function fetchTenderDocument(
  opportunityId: number,
  runId: string,
  candidateIndex: number,
  signal?: AbortSignal,
): Promise<TenderFetchDocument> {
  return requestJsonPost(
    `/opportunities/${opportunityId}/fetch/document`,
    { run_id: runId, candidate_index: candidateIndex },
    signal,
    analysisHeaders(),
  );
}

/** Stage 3: index stored pages for chat and save the analysis. */
export function finishTenderFetch(
  opportunityId: number,
  runId: string,
  signal?: AbortSignal,
): Promise<TenderFetchFinish> {
  return requestJsonPost(
    `/opportunities/${opportunityId}/fetch/finish`,
    { run_id: runId },
    signal,
    analysisHeaders(),
  );
}

/** Start reading this tender's page and documents (server flag required). */
export function startTenderAnalysis(
  opportunityId: number,
  force = false,
  signal?: AbortSignal,
): Promise<{ opportunity_id: number; status: string; started: boolean }> {
  return requestJsonPost(
    `/opportunities/${opportunityId}/analysis`,
    { force },
    signal,
    analysisHeaders(),
  );
}

/** Progress and stored result for one selected-tender analysis. */
export function getTenderAnalysis(
  opportunityId: number,
  signal?: AbortSignal,
): Promise<TenderAnalysisRun> {
  return requestJson(
    `/opportunities/${opportunityId}/analysis/run`,
    signal,
    analysisHeaders(),
  );
}

/** Request cooperative cancellation of the active analysis job. */
export function cancelTenderAnalysis(
  opportunityId: number,
  signal?: AbortSignal,
): Promise<{ opportunity_id: number; cancelled: boolean; status: string }> {
  return requestJsonPost(
    `/opportunities/${opportunityId}/analysis/cancel`,
    {},
    signal,
    analysisHeaders(),
  );
}

/** Ask one question from the tender's stored pages only. */
export function askTenderQuestion(
  opportunityId: number,
  question: string,
  signal?: AbortSignal,
): Promise<TenderChatResponse> {
  return requestJsonPost(
    `/opportunities/${opportunityId}/chat`,
    { question, user_id: deviceUserId() },
    signal,
    analysisHeaders(),
  );
}


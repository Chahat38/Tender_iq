/**
 * TypeScript mirrors of the Stage 6 API response models
 * (collector/api.py). Field names and nullability match the JSON
 * exactly; scraped text is untrusted and is only ever rendered as
 * plain text by the UI.
 */

/** One registered procurement source (SourceOut). */
export interface Source {
  id: number;
  name: string;
  adapter_type: string;
  source_kind: string | null;
  active: number;
  robots_allowed: number | null;
  terms_checked: number | null;
  requires_authentication: number | null;
  crawl_frequency: string | null;
  last_crawled_at: string | null;
  last_success_at: string | null;
  base_url: string | null;
  last_status: string | null;
  consecutive_failures: number | null;
  opportunity_count: number;
  open_count?: number;
  expired_count?: number;
  last_found?: number | null;
  last_new?: number | null;
  last_updated?: number | null;
  last_error: string | null;
}

/** One requested source in the coverage matrix (CoverageOut). */
export interface SourceCoverage {
  key: string;
  requested_name: string;
  source_name: string | null;
  status: string;
  url: string | null;
  note: string;
  source_id: number | null;
  last_crawled_at: string | null;
  last_success_at: string | null;
  opportunity_count: number | null;
  last_error: string | null;
}

/** One document link shown in the list row (DocumentPreviewOut). */
export interface DocumentPreview {
  url: string;
  filename: string | null;
}

/** One opportunity, source-recorded fields (OpportunityOut). */
export interface Opportunity {
  id: number;
  source_id: number;
  external_id: string;
  reference_number: string | null;
  title: string | null;
  organization: string | null;
  description: string | null;
  source_url: string;
  published_at: string | null;
  deadline: string | null;
  location: string | null;
  province: string | null;
  category: string | null;
  sector: string | null;
  secondary_sector?: string | null;
  sector_source?: string | null;
  sector_confidence?: number | null;
  department: string | null;
  procurement_type: string | null;
  content_hash: string;
  first_seen_at: string;
  last_seen_at: string;
  last_verified_at: string;
  /** First few document links (API sends up to 3). Absent on old responses. */
  documents?: DocumentPreview[];
  /** Total documents on the tender, may exceed `documents.length`. */
  document_count?: number;
}

/** One document attached to an opportunity (DocumentOut). */
export interface DocumentLink {
  id: number;
  url: string;
  filename: string | null;
  mime_type?: string | null;
  byte_size?: number | null;
  content_hash?: string | null;
  fetched_at?: string | null;
  /** "ok" or "failed: <reason>" once the collector read the file. */
  extraction_status?: string | null;
  /** "text" or "ocr" when extraction ran. */
  extraction_method?: string | null;
  page_count?: number | null;
  ocr_pages?: number | null;
  ocr_confidence?: number | null;
  access_status?: string | null;
  access_reason?: string | null;
  warnings?: string[];
  duplicate_of?: string | null;
  /** True when the collector holds a local copy the API can serve. */
  stored?: boolean;
}

/** One label/value detail read from the tender's source page. */
export interface FetchedDetail {
  label: string;
  value: string;
  source_url: string | null;
  fetched_at: string;
}

/** One recorded field change (UpdateOut). */
export interface FieldUpdate {
  id: number;
  field: string;
  old_value: string | null;
  new_value: string | null;
  detected_at: string;
  update_type: string;
}

/** One opportunity plus documents and update history (OpportunityDetailOut). */
export interface ExtractedField {
  field_name: string;
  value: string | null;
  page: number | null;
  source_sentence: string | null;
  method: string;
  confidence: number | null;
}

export interface OpportunityDetail extends Opportunity {
  documents: DocumentLink[];
  updates: FieldUpdate[];
  extracted_fields?: ExtractedField[];
  fetched_details?: FetchedDetail[];
}

/** One page of opportunities (OpportunityPage). */
export interface OpportunityPage {
  total: number;
  limit: number;
  offset: number;
  opportunities: Opportunity[];
}

/** One ranked full-text search hit (SearchHitOut; lower rank = better). */
export interface SearchHit {
  opportunity_id: number;
  external_id: string;
  source_id: number;
  title: string | null;
  organization: string | null;
  snippet: string | null;
  deadline: string | null;
  location: string | null;
  category: string | null;
  procurement_type: string | null;
  reference_number: string | null;
  source_url: string;
  rank: number;
}

/** One page of search hits (SearchPage). */
export interface SearchPage {
  query: string;
  total: number;
  limit: number;
  offset: number;
  results: SearchHit[];
}

/** A sibling listing of the same notice on another source (DuplicateOut). */
export interface DuplicateLink {
  id: number;
  source_id: number;
  source_name: string | null;
  title: string | null;
  organization: string | null;
  deadline: string | null;
  source_url: string | null;
  is_primary: boolean;
}

/** "New tenders" + "closing soon" buckets (NotificationsOut). */
export interface NotificationsPage {
  generated_at: string;
  window_days: number;
  new_tenders: Opportunity[];
  new_total: number;
  closing_soon: Opportunity[];
  closing_total: number;
}

/** One candidate document listed by the staged fetch API. */
export interface FetchCandidate {
  index: number;
  url: string;
  label: string | null;
  kind?: string | null;
  reason?: string | null;
}

/** POST /opportunities/{id}/fetch/start response. */
export interface TenderFetchStart {
  run_id: string;
  opportunity_id?: number;
  cached: boolean;
  candidates: FetchCandidate[];
  details: FetchedDetail[];
  documents: DocumentLink[];
  last_fetched_at?: string | null;
  access_status?: string | null;
  access_reason?: string | null;
}

/** POST /opportunities/{id}/fetch/document response. */
export interface TenderFetchDocument {
  run_id: string;
  candidate_index: number;
  status: string;
  status_label?: string;
  status_reason?: string | null;
  mime_type?: string | null;
  byte_size?: number | null;
  content_hash?: string | null;
  page_count?: number | null;
  extraction_method?: string | null;
  extraction_status?: string | null;
  warnings?: string[];
  duplicate_of?: string | null;
  document_id?: number | null;
  cached?: boolean;
  total_candidates?: number;
  candidates?: FetchCandidate[];
  document?: DocumentLink;
}

/** POST /opportunities/{id}/fetch/finish response. */
export interface TenderFetchFinish {
  run_id: string;
  status: string;
  cached?: boolean;
  details: FetchedDetail[];
  documents: DocumentLink[];
  last_fetched_at?: string | null;
  access_status?: string | null;
  access_reason?: string | null;
  analysis_status?: string | null;
  summary?: string;
}

/** One field extracted from a tender's own page or documents. */
export interface TenderAnalysisField {
  value: string;
  evidence_quote: string | null;
  document: string | null;
  page: number | null;
  source_url?: string | null;
  verified: boolean;
  status: "verified" | "unverified" | "not_found";
}

/** One document the on-demand analysis tried to read. */
export interface TenderAnalysisDocument {
  url: string;
  label: string | null;
  name: string;
  kind: string;
  status: string;
  status_reason: string | null;
  mime_type: string | null;
  byte_size: number | null;
  extraction_status?: string | null;
  extraction_reason?: string | null;
  reused?: boolean | null;
  chunks?: number | null;
  embedded?: boolean | null;
}

/** Research progress reported by the temporary research session. */
export interface TenderResearchProgress {
  stage?: string | null;
  status?: string | null;
  pages_discovered?: number;
  documents_discovered?: number;
  documents_processed?: number;
  tables_extracted?: number;
  tool_calls?: number;
  chunks_ready?: number;
  errors?: string[];
  warnings?: string[];
}

/** GET /opportunities/{id}/analysis/run response. */
export interface TenderAnalysisRun {
  opportunity_id: number;
  status:
    | "not_started"
    | "pending"
    | "queued"
    | "running"
    | "ready"
    | "failed"
    | "expired"
    | "cancelled";
  stage: string | null;
  error: string | null;
  summary: string | null;
  fields: Record<string, TenderAnalysisField>;
  notes: string[];
  documents: TenderAnalysisDocument[];
  provider?: string | null;
  model?: string | null;
  source_url?: string | null;
  updated_at?: string | null;
  running?: boolean;
  session_id?: string | null;
  session_expires_at?: string | null;
  research?: TenderResearchProgress | null;
}

/** POST /opportunities/{id}/chat response. */
export interface TenderChatCitation {
  document: string;
  page: number;
  source_url?: string | null;
  document_id?: number | null;
  quote: string;
  verified: boolean;
}

export interface TenderChatResponse {
  answer: string;
  citations: TenderChatCitation[];
  retrieved: {
    document: string;
    page: number;
    source_url?: string | null;
    text: string;
  }[];
}


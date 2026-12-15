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
  /** "ok" or "failed: <reason>" once the collector read the file. */
  extraction_status?: string | null;
  /** "text" or "ocr" when extraction ran. */
  extraction_method?: string | null;
  page_count?: number | null;
  ocr_pages?: number | null;
  ocr_confidence?: number | null;
  /** True when the collector holds a local copy the API can serve. */
  stored?: boolean;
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

/** POST /ai/analyze/{id} response. */
export interface AiAnalysis {
  opportunity_id: number;
  llm_available: boolean;
  provider: string;
  model: string | null;
  prompt_version: string;
  category: string | null;
  subcategory: string | null;
  keywords: string[];
  procurement_type: string | null;
  requirements: string[];
  date_conflicts: string[];
  summary: string;
  fit_hints: string[];
  red_flags: string[];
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

/** GET /opportunities/{id}/analysis/run response. */
export interface TenderAnalysisRun {
  opportunity_id: number;
  status: "not_started" | "pending" | "queued" | "running" | "ready" | "failed";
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
}

/** POST /opportunities/{id}/chat response. */
export interface TenderChatCitation {
  document: string;
  page: number;
  source_url?: string | null;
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

/** POST /ai/dedup response. */
export interface AiDedupResult {
  llm_available: boolean;
  same_tender: boolean;
  confidence: number;
  reason: string;
  canonical: {
    title: string;
    organization: string;
    deadline: string;
    source_url: string;
  };
  listings: {
    opportunity_id: number;
    source_name: string | null;
    reference_number: string | null;
    title: string | null;
    organization: string | null;
    deadline: string | null;
    source_url: string | null;
  }[];
}

/** POST /ai/rfp response (draft only, bidder stays responsible). */
export interface AiRfpDraft {
  document_title: string;
  introduction: string;
  eligibility: string[];
  technical_approach: string[];
  pricing_note: string;
  submission_checklist: string[];
  coverage_disclaimer: string;
  provider: string;
  model: string | null;
}

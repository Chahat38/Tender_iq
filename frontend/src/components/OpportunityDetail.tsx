import { useEffect, useState } from "react";
import {
  ApiError,
  documentFileUrl,
  getDuplicates,
  getOpportunity,
} from "../api";
import type {
  DocumentLink,
  DuplicateLink,
  OpportunityDetail as OpportunityDetailData,
} from "../types";
import {
  cleanBuyerName,
  daysUntil,
  documentFormat,
  documentStatusLabel,
  formatBytes,
  formatDateTime,
} from "../utils/format";
import { TenderFilePanel } from "./TenderFilePanel";
import { StatusBadge } from "./StatusBadge";

interface OpportunityDetailProps {
  id: number;
  onBack: () => void;
}

function Field({
  label,
  value,
}: {
  label: string;
  value: string | null | undefined;
}) {
  const shown =
    value !== null && value !== undefined && value.trim() ? value : "—";
  return (
    <div
      className={
        "rounded-lg border border-slate-800 bg-slate-950/40 px-3 py-2.5"
      }
    >
      <dt className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
        {label}
      </dt>
      <dd className="mt-0.5 text-sm break-words text-slate-200">{shown}</dd>
    </div>
  );
}

/** Documents first: the tender's files matter more than its portal page. */
function DocumentsPanel({
  documents,
  sourceUrl,
}: {
  documents: DocumentLink[];
  sourceUrl: string | null;
}) {
  const gated = documents.some(
    (document) =>
      document.access_status === "captcha_gated" ||
      document.access_status === "login_required",
  );
  return (
    <div className="mt-6 rounded-xl border border-slate-800 bg-slate-950/40 p-4">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-400">
        Documents ({documents.length})
      </h3>
      {gated ? (
        <p className="mt-2 text-sm text-amber-300">
          Captcha/login on the source - open it manually
        </p>
      ) : null}
      {documents.length === 0 ? (
        <div className="mt-2.5 space-y-2">
          <p className="text-sm text-slate-400">
            No documents published by the source
          </p>
          {sourceUrl ? (
            <a
              href={sourceUrl}
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-h-11 items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/40 px-3 py-2 text-sm font-medium text-sky-400 transition hover:border-sky-500/40 hover:bg-slate-900"
            >
              <svg
                viewBox="0 0 24 24"
                className="h-4 w-4 shrink-0"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
                <path d="M15 3h6v6" />
                <path d="M10 14 21 3" />
              </svg>
              Open on source
            </a>
          ) : null}
        </div>
      ) : (
        <ul className="mt-2.5 space-y-2">
          {documents.map((document) => {
            const status = document.access_status ?? document.extraction_status;
            return (
              <li
                key={document.id}
                className="rounded-lg border border-slate-800 bg-slate-950/40 p-3"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <a
                    href={document.url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex min-h-11 items-center gap-2 text-sm break-all text-sky-400 transition hover:underline"
                  >
                    <svg
                      viewBox="0 0 24 24"
                      className="h-4 w-4 shrink-0"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      aria-hidden="true"
                    >
                      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                      <path d="M14 2v6h6" />
                    </svg>
                    {document.filename ?? document.url}
                  </a>
                  {status ? (
                    <span className="rounded-full border border-slate-700 px-2 py-0.5 text-[11px] text-slate-300">
                      {documentStatusLabel(status)}
                    </span>
                  ) : null}
                </div>
                <p className="mt-1 text-[11px] text-slate-500">
                  {documentFormat(document.mime_type, document.filename)} ·{" "}
                  {document.page_count != null
                    ? `${document.page_count} page(s)`
                    : "pages unknown"}{" "}
                  · {formatBytes(document.byte_size)}
                  {document.extraction_status === "ok" &&
                  document.extraction_method
                    ? ` · read by ${
                        document.extraction_method === "ocr" ? "OCR" : "text"
                      }${
                        document.ocr_confidence != null
                          ? ` (${document.ocr_confidence}% confidence)`
                          : ""
                      }`
                    : ""}
                </p>
                {document.content_hash ? (
                  <p className="mt-1 font-mono text-[10px] text-slate-600">
                    sha256 {document.content_hash.slice(0, 16)}…
                  </p>
                ) : null}
                {document.access_reason ? (
                  <p className="mt-1 text-xs text-amber-300">
                    {document.access_reason}
                  </p>
                ) : null}
                {document.duplicate_of ? (
                  <p className="mt-1 text-xs text-slate-400">
                    Duplicate bytes of {document.duplicate_of}
                  </p>
                ) : null}
                {(document.warnings ?? []).map((warning, index) => (
                  <p key={index} className="mt-1 text-xs text-amber-300">
                    Warning: {warning}
                  </p>
                ))}
                <div className="mt-2 flex flex-wrap gap-2">
                  <a
                    href={document.url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex min-h-11 items-center rounded-lg border border-slate-700 px-3 py-2 text-xs text-slate-300 hover:bg-slate-800"
                  >
                    Open on source
                  </a>
                  {document.stored ? (
                    <a
                      href={documentFileUrl(document.id)}
                      download
                      className="inline-flex min-h-11 items-center rounded-lg border border-emerald-700/60 px-3 py-2 text-xs font-semibold text-emerald-300 transition hover:border-emerald-600 hover:bg-emerald-900/20"
                    >
                      Download stored copy
                    </a>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

/** Full record view: normalized fields, documents, duplicate listings and update history. */
export function OpportunityDetail({ id, onBack }: OpportunityDetailProps) {
  const [detail, setDetail] = useState<OpportunityDetailData | null>(null);
  const [duplicates, setDuplicates] = useState<DuplicateLink[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  useEffect(() => {
    setDetail(null);
    setDuplicates([]);
  }, [id]);

  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    getOpportunity(id, controller.signal)
      .then(setDetail)
      .catch((err: unknown) => {
        if (controller.signal.aborted) {
          return;
        }
        setError(err instanceof ApiError ? err.detail : String(err));
      });
    getDuplicates(id, controller.signal)
      .then(setDuplicates)
      .catch(() => {
        if (!controller.signal.aborted) {
          setDuplicates([]);
        }
      });
    return () => controller.abort();
  }, [id, refreshTick]);

  if (error !== null) {
    return (
      <section
        role="alert"
        className="rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-200"
      >
        Failed to load opportunity: {error}
        <button
          type="button"
          onClick={onBack}
          className="ml-3 rounded border border-rose-500/40 px-2 py-0.5 hover:bg-rose-500/20"
        >
          Back
        </button>
      </section>
    );
  }
  if (detail === null) {
    return <p className="py-16 text-center text-sm text-slate-400">Loading…</p>;
  }
  const remainingDays = daysUntil(detail?.deadline ?? null);
  const countdownLabel =
    remainingDays === null
      ? null
      : remainingDays === 0
        ? "Deadline passed"
        : `${remainingDays} day${remainingDays === 1 ? "" : "s"} remaining`;

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-[minmax(0,1fr)_340px]">
      <section className="rounded-2xl border border-slate-800 bg-slate-900/60 p-6 shadow-lg shadow-slate-950/30">
        <button
          type="button"
          onClick={onBack}
          className="mb-4 inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-slate-700 px-3 py-1.5 text-sm text-slate-300 transition hover:border-slate-600 hover:bg-slate-800"
        >
          <svg
            viewBox="0 0 24 24"
            className="h-3.5 w-3.5"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="m15 18-6-6 6-6" />
          </svg>
          Back to list
        </button>

        <h2 className="text-xl font-bold tracking-tight text-slate-50">
          {detail.title ?? "(untitled)"}
        </h2>
        <p className="mt-1.5 text-sm text-slate-400">
          {cleanBuyerName(detail.organization)} ·{" "}
          <span className="font-mono">{detail.external_id}</span>
        </p>
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <StatusBadge deadline={detail.deadline} />
          {countdownLabel !== null ? (
            <span className="text-xs text-slate-500">{countdownLabel}</span>
          ) : null}
          <a
            href={detail.source_url}
            target="_blank"
            rel="noreferrer"
            className="text-xs text-slate-500 underline decoration-slate-700 underline-offset-2 transition hover:text-slate-300"
          >
            Tender page ↗
          </a>
        </div>

        <DocumentsPanel documents={detail.documents} sourceUrl={detail.source_url} />

        <dl className="mt-6 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <Field label="Reference no." value={detail.reference_number} />
          <Field
            label="Deadline"
            value={
              detail.deadline
                ? formatDateTime(detail.deadline)
                : "Deadline not specified"
            }
          />
          <Field label="Published" value={formatDateTime(detail.published_at)} />
          <Field label="Location" value={detail.location} />
          <Field label="Category" value={detail.category} />
          <Field
            label="Procurement type"
            value={detail.procurement_type}
          />
          <Field label="First seen" value={formatDateTime(detail.first_seen_at)} />
          <Field label="Last seen" value={formatDateTime(detail.last_seen_at)} />
          <Field
            label="Last verified"
            value={formatDateTime(detail.last_verified_at)}
          />
        </dl>

        {duplicates.length >= 2 ? (
          <div className="mt-6 rounded-xl border border-amber-500/30 bg-amber-500/5 p-4">
            <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-amber-300">
              Also listed on {duplicates.length} other portals
            </h3>
            <ul className="mt-2.5 space-y-1">
              {duplicates.map((duplicate) => (
                <li key={duplicate.id} className="text-sm text-slate-300">
                  <a
                    href={duplicate.source_url ?? undefined}
                    target="_blank"
                    rel="noreferrer"
                    className={
                      duplicate.source_url
                        ? "text-sky-400 hover:underline"
                        : undefined
                    }
                  >
                    {duplicate.source_name ?? "Unknown source"}
                  </a>
                </li>
              ))}
            </ul>
            <p className="mt-2 text-xs text-slate-500">
              This is one notice published by several portals.
            </p>
          </div>
        ) : null}

        {detail.description ? (
          <div className="mt-6">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
              Description
            </h3>
            <p className="mt-2.5 whitespace-pre-wrap text-sm leading-relaxed text-slate-300">
              {detail.description}
            </p>
          </div>
        ) : null}

        {detail.extracted_fields && detail.extracted_fields.length > 0 ? (
          <div className="mt-6">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
              Read from documents ({detail.extracted_fields.length})
            </h3>
            <dl className="mt-2.5 space-y-2">
              {detail.extracted_fields.map((field) => (
                <div
                  key={field.field_name}
                  className="rounded-lg border border-slate-800 bg-slate-950/40 p-3"
                >
                  <dt className="text-[11px] uppercase tracking-wide text-slate-500">
                    {field.field_name.replace(/_/g, " ")}
                  </dt>
                  <dd className="mt-0.5 text-sm text-slate-200 break-words">
                    {field.value}
                  </dd>
                  {field.source_sentence ? (
                    <p className="mt-1 text-[11px] text-slate-500">
                      Page {field.page ?? "?"}: “{field.source_sentence}”
                    </p>
                  ) : null}
                </div>
              ))}
            </dl>
          </div>
        ) : null}

        <div className="mt-6">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
            Update history ({detail.updates.length})
          </h3>
          {detail.updates.length === 0 ? (
            <p className="mt-2.5 text-sm text-slate-400">
              No changes recorded since first collection.
            </p>
          ) : (
            <ul className="mt-2.5 space-y-2">
              {detail.updates.map((update) => (
                <li
                  key={update.id}
                  className="rounded-lg border border-slate-800 bg-slate-950/40 p-3 text-sm"
                >
                  <span className="font-medium text-slate-200">
                    {update.field}
                  </span>{" "}
                  <span className="text-slate-500">({update.update_type})</span>
                  <div className="mt-1 text-slate-400">
                    <span className="line-through">
                      {update.old_value ?? "—"}
                    </span>
                    {" → "}
                    <span className="text-slate-200">
                      {update.new_value ?? "—"}
                    </span>
                  </div>
                  <div className="mt-1 text-xs text-slate-500">
                    {formatDateTime(update.detected_at)}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>
      </section>

      <aside className="space-y-6">
        <TenderFilePanel
          opportunityId={detail.id}
          detail={detail}
          onUpdated={() => setRefreshTick((tick) => tick + 1)}
        />
      </aside>
    </div>
  );
}
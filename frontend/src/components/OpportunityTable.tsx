import type { ReactNode } from "react";
import type { DocumentPreview } from "../types";
import { cleanBuyerName, formatDateTime } from "../utils/format";
import { StatusBadge } from "./StatusBadge";

/**
 * One display row. Works for both browse results (Opportunity) and
 * search hits (SearchHit) — App maps both into this view model.
 */
export interface TableRow {
  id: number;
  title: string | null;
  organization: string | null;
  referenceNumber: string | null;
  deadline: string | null;
  externalId: string;
  /** FTS5 snippet; only set for search hits. */
  snippet?: string | null;
  /** The tender's page on the source portal (fallback link). */
  sourceUrl?: string | null;
  /** Up to three document links from the list API. */
  documents?: DocumentPreview[];
  /** Total documents; may be larger than `documents.length`. */
  documentCount?: number;
  /** First collected timestamp; a recent one shows the "New" badge. */
  firstSeenAt?: string | null;
}

interface OpportunityTableProps {
  rows: TableRow[];
  loading: boolean;
  onSelect: (id: number) => void;
  /** Custom empty state (chips, Clear all, "Try fewer words"). */
  emptyState?: ReactNode;
}

/** True when first seen within the last 24 hours. */
export function isNewTender(firstSeenAt?: string | null): boolean {
  if (!firstSeenAt) return false;
  const seen = Date.parse(firstSeenAt);
  if (Number.isNaN(seen)) return false;
  const age = Date.now() - seen;
  return age >= -5 * 60 * 1000 && age <= 24 * 60 * 60 * 1000;
}

/** Render a search snippet where [word] marks a matched keyword. */
function HighlightedSnippet({ text }: { text: string }) {
  const parts = text.split(/(\[[^\]]+\])/g);
  return (
    <>
      {parts.map((part, index) =>
        part.startsWith("[") && part.endsWith("]") ? (
          <mark
            key={index}
            className="rounded bg-sky-500/25 px-0.5 text-sky-100"
          >
            {part.slice(1, -1)}
          </mark>
        ) : (
          <span key={index}>{part}</span>
        ),
      )}
    </>
  );
}

/** Short button caption: the file's basename, capped so a row stays readable. */
export function documentLabel(
  document: DocumentPreview,
  index: number,
): string {
  const name = (document.filename ?? "").trim();
  const base = name.split(/[\\/]/).pop() ?? "";
  const cleaned = base.replace(/\s+/g, " ").trim();
  if (!cleaned) {
    return `Document ${index + 1}`;
  }
  return cleaned.length > 26 ? `${cleaned.slice(0, 24)}…` : cleaned;
}

/** The tender's own page on the source portal. Always rendered when known. */
function SourceLink({ row }: { row: TableRow }) {
  if (!row.sourceUrl) {
    return null;
  }
  return (
    <a
      href={row.sourceUrl}
      target="_blank"
      rel="noreferrer"
      onClick={(event) => event.stopPropagation()}
      title={row.sourceUrl}
      className="inline-flex min-h-8 items-center gap-1 rounded-lg border border-slate-700 px-2.5 py-1 text-xs font-medium whitespace-nowrap text-slate-300 transition hover:border-sky-500/50 hover:bg-slate-800 hover:text-sky-300"
    >
      Tender page ↗
    </a>
  );
}

/**
 * Documents column: the source link always comes first, then one button
 * per document. Documents never replace the source link — a row with
 * files shows both, a row without files shows only the source link.
 */
function RowDocuments({
  row,
  onSelect,
}: {
  row: TableRow;
  onSelect: (id: number) => void;
}) {
  const documents = row.documents ?? [];
  const total = Math.max(row.documentCount ?? 0, documents.length);
  if (documents.length === 0) {
    return row.sourceUrl ? (
      <SourceLink row={row} />
    ) : (
      <span className="text-xs text-slate-500">—</span>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <SourceLink row={row} />
      {documents.map((document, index) => (
        <a
          key={`${document.url}-${index}`}
          href={document.url}
          target="_blank"
          rel="noreferrer"
          onClick={(event) => event.stopPropagation()}
          title={document.filename ?? document.url}
          className="inline-flex min-h-8 max-w-[190px] items-center gap-1 rounded-lg border border-slate-700 bg-slate-950/40 px-2.5 py-1 text-xs font-medium text-sky-300 transition hover:border-sky-500/50 hover:bg-slate-800 hover:text-sky-200"
        >
          <svg
            viewBox="0 0 24 24"
            className="h-3.5 w-3.5 shrink-0"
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
          <span className="truncate">{documentLabel(document, index)}</span>
        </a>
      ))}
      {total > documents.length ? (
        <button
          type="button"
          onClick={(event) => {
            event.stopPropagation();
            onSelect(row.id);
          }}
          className="inline-flex min-h-8 items-center rounded-lg border border-slate-700 px-2.5 py-1 text-xs font-medium text-slate-400 transition hover:border-sky-500/50 hover:bg-slate-800 hover:text-sky-300"
        >
          +{total - documents.length} more
        </button>
      ) : null}
    </div>
  );
}

function SkeletonRows() {
  return (
    <div className="space-y-3 p-4" aria-hidden="true">
      {Array.from({ length: 6 }).map((_, index) => (
        <div key={index} className="flex items-center gap-4">
          <div className="ts-skeleton h-4 w-2/3 rounded" />
          <div className="ts-skeleton h-4 w-1/6 rounded" />
          <div className="ts-skeleton h-4 w-24 rounded" />
        </div>
      ))}
    </div>
  );
}

/** Read-only tender list; clicking a row opens the detail view. */
export function OpportunityTable({
  rows,
  loading,
  onSelect,
  emptyState,
}: OpportunityTableProps) {
  if (loading) {
    return (
      <div className="rounded-2xl border border-slate-800 bg-slate-900/60">
        <SkeletonRows />
        <p className="sr-only">Loading…</p>
      </div>
    );
  }
  if (rows.length === 0) {
    return (
      <div className="rounded-2xl border border-slate-800 bg-slate-900/60 px-6 py-16 text-center">
        {emptyState ?? (
          <p className="text-sm text-slate-400">
            No tenders match. Remove a filter or clear all.
          </p>
        )}
      </div>
    );
  }
  return (
    <div className="overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/60 shadow-lg shadow-slate-950/30">
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead>
            <tr className="border-b border-slate-800 bg-slate-900/90 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
              <th scope="col" className="px-5 py-3">
                Tender
              </th>
              <th scope="col" className="hidden px-4 py-3 md:table-cell">
                Organization
              </th>
              <th scope="col" className="px-5 py-3 text-right">
                Deadline
              </th>
              <th scope="col" className="px-4 py-3">
                Source &amp; documents
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr
                key={row.id}
                onClick={() => onSelect(row.id)}
                className="group cursor-pointer border-b border-slate-800/60 transition last:border-b-0 hover:bg-slate-800/40"
              >
                <td className="px-5 py-4">
                  <div className="flex flex-wrap items-center gap-2 font-medium text-slate-100 transition group-hover:text-sky-200">
                    {isNewTender(row.firstSeenAt) ? (
                      <span className="rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-300">
                        New
                      </span>
                    ) : null}
                    <span>{row.title ?? "(untitled)"}</span>
                  </div>
                  <div className="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-slate-500">
                    <span className="font-mono">{row.externalId}</span>
                    {row.referenceNumber ? (
                      <span className="hidden sm:inline">
                        · ref {row.referenceNumber}
                      </span>
                    ) : null}
                  </div>
                  {row.snippet ? (
                    <div className="mt-1.5 line-clamp-2 max-w-xl text-xs leading-relaxed text-slate-400">
                      <HighlightedSnippet text={row.snippet} />
                    </div>
                  ) : null}
                </td>
                <td className="hidden px-4 py-4 align-top text-slate-300 md:table-cell">
                  {cleanBuyerName(row.organization)}
                </td>
                <td className="px-5 py-4 text-right">
                  <div className="text-slate-300">
                    {row.deadline
                      ? formatDateTime(row.deadline)
                      : "Deadline not specified"}
                  </div>
                  <div className="mt-1.5 inline-flex">
                    <StatusBadge deadline={row.deadline} />
                  </div>
                </td>
                <td className="px-4 py-4 align-top">
                  <RowDocuments row={row} onSelect={onSelect} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
/**
 * Small pure formatting helpers shared by the UI. Kept dependency-free
 * so they are trivially unit-testable.
 */

export type DeadlineTone = "danger" | "warn" | "ok" | "muted";

export interface DeadlineStatus {
  label: string;
  tone: DeadlineTone;
}

const DAY_MS = 24 * 60 * 60 * 1000;

function nameKey(value: string): string {
  return value.toLowerCase().replace(/[^a-z0-9]/g, "");
}

/**
 * Split "Name (bracket)" at the bracket that opens the final group. A
 * plain regex cannot do this when the bracket itself contains brackets,
 * as in "Name (NBP) (Name (NBP))".
 */
function splitTrailingGroup(value: string): [string, string] | null {
  let depth = 0;
  for (let index = value.length - 1; index >= 0; index -= 1) {
    const char = value[index];
    if (char === ")") {
      depth += 1;
    } else if (char === "(") {
      depth -= 1;
      if (depth === 0) {
        return [
          value.slice(0, index).trim(),
          value.slice(index + 1, -1).trim(),
        ];
      }
    }
  }
  return null;
}

/**
 * Display form of a buyer name. Portals often repeat the name inside a
 * trailing bracket ("HEC (HEC)") or pad it with extra spaces. The two
 * halves are compared ignoring case and punctuation, so "Pakistan
 * Railways (PAKISTAN RAILWAYS)" also collapses. The stored value is not
 * changed; only the text on screen is.
 */
export function cleanBuyerName(value: string | null | undefined): string {
  if (value === null || value === undefined) {
    return "—";
  }
  let name = value.replace(/\s+/g, " ").trim();
  for (;;) {
    const split = splitTrailingGroup(name);
    if (!split) {
      break;
    }
    const [prefix, inner] = split;
    if (!prefix || !nameKey(prefix) || nameKey(prefix) !== nameKey(inner)) {
      break;
    }
    name = prefix;
  }
  return name || "—";
}

/**
 * Format a stored datetime for display.
 *
 * Stored values keep the source's own offset (PKT, +05:00 for PPRA);
 * the wall time is shown as published rather than re-expressed in the
 * viewer's timezone. ``null``/empty renders as an em dash, and a value
 * that does not parse is returned untouched instead of guessed at.
 */
export function formatDateTime(iso: string | null | undefined): string {
  if (iso === null || iso === undefined) {
    return "—";
  }
  const trimmed = iso.trim();
  if (!trimmed) {
    return "—";
  }
  if (Number.isNaN(Date.parse(trimmed))) {
    return trimmed;
  }
  return trimmed
    .replace("T", " ")
    .replace(/(Z|[+-]\d{2}:?\d{2})$/, "")
    .trim();
}

/** Milliseconds from ``now`` until ``deadline``; null if unusable. */
function millisUntil(
  deadline: string | null | undefined,
  now: Date,
): number | null {
  if (deadline === null || deadline === undefined || !deadline.trim()) {
    return null;
  }
  const at = Date.parse(deadline);
  if (Number.isNaN(at)) {
    return null;
  }
  return at - now.getTime();
}

/**
 * The one day-count rule for a deadline: whole 24-hour periods left,
 * rounded up, so 1.4 days left counts as 2 days. This is the only place
 * the rounding happens — ``deadlineStatus``, ``daysUntil`` and the
 * countdown line in the detail view all read their number from here, so
 * the badge can never say "2 days left" while the text says "1 day
 * remaining".
 *
 * Returns null for a missing/unparseable date, 0 once the deadline has
 * passed (a past deadline is reported separately by ``deadlineStatus``)
 * and a positive count for a future one.
 */
export function daysLeft(
  deadline: string | null | undefined,
  now: Date = new Date(),
): number | null {
  const diffMs = millisUntil(deadline, now);
  if (diffMs === null) {
    return null;
  }
  return Math.max(0, Math.ceil(diffMs / DAY_MS));
}

/** True when the deadline is still in the future (0 ms left is "closed"). */
function isOpen(diffMs: number): boolean {
  return diffMs > 0;
}

/**
 * Classify a deadline relative to ``now`` (defaults to the real clock;
 * tests pass a fixed date). Missing or unparseable deadlines are
 * "muted", never inferred. The day count comes from ``daysLeft``.
 */
export function deadlineStatus(
  deadline: string | null | undefined,
  now: Date = new Date(),
): DeadlineStatus {
  const diffMs = millisUntil(deadline, now);
  if (diffMs === null) {
    return { label: "Deadline not specified", tone: "muted" };
  }
  if (!isOpen(diffMs)) {
    return { label: "Closed", tone: "danger" };
  }
  const days = daysLeft(deadline, now) ?? 0;
  const unit = days === 1 ? "1 day" : `${days} days`;
  return {
    label: `${unit} left`,
    tone: days <= 7 ? "warn" : "ok",
  };
}

/**
 * The same day count as ``deadlineStatus``, exposed for the countdown
 * text. 1.4 days away is 2, "later today" is 1 (not 0), and a deadline
 * that has passed is 0 — negative days are never reported, the badge
 * says "Closed" instead.
 */
export function daysUntil(
  deadline: string | null | undefined,
  now: Date = new Date(),
): number | null {
  return daysLeft(deadline, now);
}

/** Human-readable file size for a document row. */
export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) {
    return "—";
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Short file format label from a MIME type or filename. */
export function documentFormat(
  mimeType: string | null | undefined,
  filename?: string | null,
): string {
  const mime = (mimeType ?? "").toLowerCase();
  if (mime.includes("pdf")) return "PDF";
  if (mime.includes("spreadsheetml") || mime.includes("ms-excel")) return "XLSX";
  if (mime.includes("wordprocessingml") || mime.includes("msword")) return "DOCX";
  if (mime.includes("html")) return "HTML";
  const name = (filename ?? "").toLowerCase();
  if (name.endsWith(".pdf")) return "PDF";
  if (name.endsWith(".xlsx") || name.endsWith(".xls")) return "XLSX";
  if (name.endsWith(".docx") || name.endsWith(".doc")) return "DOCX";
  return mime ? mime.split("/").pop()?.toUpperCase() || "FILE" : "FILE";
}

/** Human label for a stored document status. */
export function documentStatusLabel(status: string | null | undefined): string {
  switch (status) {
    case "ok":
      return "ok";
    case "blocked_robots":
      return "Blocked by robots";
    case "login_required":
      return "Login required";
    case "captcha_gated":
      return "Captcha gated";
    case "too_large":
      return "Too large";
    case "timeout":
      return "Timeout";
    case "unsupported":
      return "Unsupported";
    case "error":
      return "Error";
    case "failed":
      return "Extraction failed";
    default:
      return status || "pending";
  }
}

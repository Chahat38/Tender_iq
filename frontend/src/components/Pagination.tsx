interface PaginationProps {
  offset: number;
  limit: number;
  total: number;
  onPage: (offset: number) => void;
}

const pageCount = (total: number, limit: number): number =>
  Math.max(1, Math.ceil(total / limit));

function visiblePages(current: number, totalPages: number): (number | "...")[] {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, i) => i + 1);
  }
  const pages: (number | "...")[] = [1];
  const start = Math.max(2, current - 1);
  const end = Math.min(totalPages - 1, current + 1);
  if (start > 2) pages.push("...");
  for (let page = start; page <= end; page += 1) pages.push(page);
  if (end < totalPages - 1) pages.push("...");
  pages.push(totalPages);
  return pages;
}

/** Prev/Next pager over limit/offset pages. */
export function Pagination({ offset, limit, total, onPage }: PaginationProps) {
  if (total === 0) {
    return null;
  }
  const first = offset + 1;
  const last = Math.min(offset + limit, total);
  const hasPrev = offset > 0;
  const hasNext = offset + limit < total;
  const pages = pageCount(total, limit);
  const currentPage = Math.floor(offset / limit) + 1;

  const jump =
    (page: number) =>
    () =>
      onPage((page - 1) * limit);

  return (
    <nav
      aria-label="Pagination"
      className="flex flex-wrap items-center justify-between gap-3 px-1 py-4 text-sm text-slate-400"
    >
      <span>
        Showing {first.toLocaleString("en-US")}–
        {last.toLocaleString("en-US")} of {total.toLocaleString("en-US")}
      </span>

      <div className="flex items-center gap-1.5">
        <button
          type="button"
          disabled={!hasPrev}
          onClick={() => onPage(Math.max(0, offset - limit))}
          aria-label="Previous page"
          className="rounded-lg border border-slate-700 px-3 py-1.5 font-medium transition enabled:cursor-pointer enabled:text-slate-200 enabled:hover:border-slate-600 enabled:hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-40"
        >
          ← Prev
        </button>
        <span className="hidden items-center gap-1 px-1 sm:flex" aria-hidden="true">
          {visiblePages(currentPage, pages).map((item, index) => {
            if (item === "...") {
              return (
                <span key={`ellipsis-${index}`} className="px-1 text-slate-500">
                  …
                </span>
              );
            }
            const active = item === currentPage;
            return (
              <button
                key={item}
                type="button"
                onClick={jump(item)}
                aria-label={`Page ${item}`}
                className={`h-8 w-8 rounded-lg text-xs font-medium transition ${
                  active
                    ? "bg-gradient-to-r from-sky-500 to-indigo-500 text-white shadow-md shadow-sky-500/25"
                    : "text-slate-400 hover:bg-slate-800 hover:text-slate-200"
                }`}
              >
                {item}
              </button>
            );
          })}
        </span>
        <button
          type="button"
          disabled={!hasNext}
          onClick={() => onPage(offset + limit)}
          aria-label="Next page"
          className="rounded-lg border border-slate-700 px-3 py-1.5 font-medium transition enabled:cursor-pointer enabled:text-slate-200 enabled:hover:border-slate-600 enabled:hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-40"
        >
          Next →
        </button>
      </div>
    </nav>
  );
}
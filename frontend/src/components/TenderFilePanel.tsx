import { useEffect, useState, type FormEvent } from "react";
import {
  ApiError,
  askTenderQuestion,
  documentFileUrl,
  fetchTenderDocument,
  finishTenderFetch,
  getTenderAnalysis,
  startTenderFetch,
} from "../api";
import type {
  DocumentLink,
  FetchedDetail,
  OpportunityDetail as OpportunityDetailData,
  TenderChatResponse,
} from "../types";
import { formatDateTime } from "../utils/format";

interface TenderFilePanelProps {
  opportunityId: number;
  detail: OpportunityDetailData;
  onUpdated: () => void;
}

const QUICK_QUESTIONS: { label: string; question: string }[] = [
  { label: "Bid security", question: "What is the bid security?" },
  { label: "Document fee", question: "What is the document fee?" },
  { label: "Deadline", question: "What is the closing date and time?" },
  { label: "Eligibility", question: "What are the eligibility criteria?" },
  {
    label: "Documents to submit",
    question: "What documents must be submitted?",
  },
  { label: "Summary", question: "Give a summary of this tender." },
];

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 404) {
      return "Analysis is not enabled on this server";
    }
    return `API error ${err.status}: ${err.detail}`;
  }
  return String(err);
}

/** One tender as a "tender file": fetch details/docs, then chat. */
export function TenderFilePanel({
  opportunityId,
  detail,
  onUpdated,
}: TenderFilePanelProps) {
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState<string | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [localDetails, setLocalDetails] = useState<FetchedDetail[] | null>(
    null,
  );
  const [localDocuments, setLocalDocuments] = useState<DocumentLink[] | null>(
    null,
  );
  const [lastFetched, setLastFetched] = useState<string | null>(null);
  const [gate, setGate] = useState<{ status: string; reason: string } | null>(
    null,
  );

  const [question, setQuestion] = useState("");
  const [chatTurns, setChatTurns] = useState<
    { question: string; response: TenderChatResponse }[]
  >([]);
  const [chatting, setChatting] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);

  useEffect(() => {
    setProgress(null);
    setFetchError(null);
    setLocalDetails(null);
    setLocalDocuments(null);
    setLastFetched(null);
    setGate(null);
    setChatTurns([]);
    setQuestion("");
    setChatError(null);
    setUnavailable(false);
    const controller = new AbortController();
    Promise.resolve(getTenderAnalysis(opportunityId, controller.signal)).catch(
      (err: unknown) => {
        if (controller.signal.aborted) return;
        if (err instanceof ApiError && err.status === 404) {
          setUnavailable(true);
        }
      },
    );
    return () => controller.abort();
  }, [opportunityId]);

  const details = localDetails ?? detail.fetched_details ?? [];
  const documents = localDocuments ?? detail.documents;
  const fetchedAt =
    lastFetched ?? details[0]?.fetched_at ?? detail.documents[0]?.fetched_at ?? null;
  const hasFetched = details.length > 0 || documents.length > 0 || fetchedAt !== null;

  async function runFetch(force: boolean) {
    if (busy) {
      return;
    }
    setBusy(true);
    setFetchError(null);
    setGate(null);
    setProgress("Reading the source page and its details");
    try {
      const started = await startTenderFetch(opportunityId, force);
      let candidates = [...started.candidates];
      setLocalDetails(started.details);
      setLocalDocuments(started.documents);
      if (started.last_fetched_at) {
        setLastFetched(started.last_fetched_at);
      }
      if (started.access_status) {
        setGate({
          status: started.access_status,
          reason: started.access_reason ?? "",
        });
      }
      if (started.cached) {
        setProgress("Loaded the saved result from the last 10 minutes");
        onUpdated();
        return;
      }
      for (let index = 0; index < candidates.length; index += 1) {
        setProgress(`Document ${index + 1} of ${candidates.length}`);
        const result = await fetchTenderDocument(
          opportunityId,
          started.run_id,
          candidates[index].index,
        );
        if (result.candidates && result.candidates.length > candidates.length) {
          candidates = [...result.candidates];
        }
      }
      setProgress("Indexing documents and reading the tender");
      const finished = await finishTenderFetch(opportunityId, started.run_id);
      setLocalDetails(finished.details);
      setLocalDocuments(finished.documents);
      setLastFetched(finished.last_fetched_at ?? new Date().toISOString());
      if (finished.access_status) {
        setGate({
          status: finished.access_status,
          reason: finished.access_reason ?? "",
        });
      }
      setProgress("Fetch complete");
      onUpdated();
    } catch (err: unknown) {
      if (err instanceof ApiError && err.status === 404) {
        setUnavailable(true);
        setProgress(null);
      } else {
        setFetchError(errorText(err));
      }
    } finally {
      setBusy(false);
    }
  }

  async function ask(text: string) {
    const cleaned = text.trim();
    if (cleaned.length < 2 || chatting) {
      return;
    }
    setChatting(true);
    setChatError(null);
    try {
      const response = await askTenderQuestion(opportunityId, cleaned);
      setChatTurns((turns) => [
        ...turns,
        { question: cleaned, response },
      ]);
      setQuestion("");
    } catch (err: unknown) {
      if (err instanceof ApiError && err.status === 404) {
        setUnavailable(true);
      } else {
        setChatError(errorText(err));
      }
    } finally {
      setChatting(false);
    }
  }

  function handleAsk(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void ask(question);
  }

  const gateStatus = gate?.status ?? null;

  return (
    <section className="rounded-2xl border border-slate-800 bg-slate-950/50 p-5">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-sky-300">
        Tender File
      </h3>

      {unavailable ? (
        <p className="mt-3 text-sm text-amber-300">
          Analysis is not enabled on this server
        </p>
      ) : (
        <>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void runFetch(false)}
              disabled={busy}
              className="min-h-11 rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-2 text-sm font-medium text-sky-200 transition enabled:hover:bg-sky-500/20 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {busy ? "Fetching…" : "Fetch documents & details"}
            </button>
            {hasFetched ? (
              <button
                type="button"
                onClick={() => void runFetch(true)}
                disabled={busy}
                className="min-h-11 rounded-lg border border-slate-700 px-3 py-2 text-sm text-slate-300 hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
              >
                Refresh
              </button>
            ) : null}
          </div>

          {progress !== null ? (
            <p
              role="status"
              aria-live="polite"
              className="mt-2 text-sm text-slate-300"
            >
              {progress}
              {busy ? "…" : ""}
            </p>
          ) : null}
          {fetchedAt ? (
            <p className="mt-1 text-xs text-slate-500">
              Last fetched: {formatDateTime(fetchedAt)}
            </p>
          ) : null}
          {fetchError !== null ? (
            <p role="alert" className="mt-2 text-sm text-rose-300">
              {fetchError}
            </p>
          ) : null}

          <div className="mt-5">
            <h4 className="text-sm font-medium text-slate-200">
              Details found on the tender page
            </h4>
            {details.length === 0 ? (
              <p className="mt-2 text-sm text-slate-400">
                No details found on the source page yet. Click Fetch documents
                &amp; details.
              </p>
            ) : (
              <div className="mt-2 overflow-x-auto">
                <table className="w-full min-w-[280px] border-collapse text-left text-sm">
                  <thead>
                    <tr className="border-b border-slate-800 text-[11px] uppercase tracking-wide text-slate-500">
                      <th className="py-2 pr-2 font-semibold">Label</th>
                      <th className="py-2 pr-2 font-semibold">Value</th>
                      <th className="py-2 font-semibold">Source</th>
                    </tr>
                  </thead>
                  <tbody>
                    {details.map((row, index) => (
                      <tr
                        key={`${row.label}-${index}`}
                        className="border-b border-slate-800/70 align-top"
                      >
                        <th
                          scope="row"
                          className="py-2 pr-2 font-medium text-slate-400"
                        >
                          {row.label}
                        </th>
                        <td className="py-2 pr-2 break-words text-slate-200">
                          {row.value}
                        </td>
                        <td className="py-2">
                          {row.source_url ? (
                            <a
                              href={row.source_url}
                              target="_blank"
                              rel="noreferrer"
                              className="inline-flex min-h-11 items-center text-sky-400 hover:underline"
                            >
                              source ↗
                            </a>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="mt-5">
            <h4 className="text-sm font-medium text-slate-200">
              Document fetch
            </h4>
            <p className="mt-1 text-xs text-slate-400">
              {documents.length === 1
                ? "1 document stored for this tender."
                : `${documents.length} documents stored for this tender.`}
              {" "}
              See the Documents list on the left for files, pages, status and
              downloads.
            </p>
            {gateStatus === "captcha_gated" ||
            gateStatus === "login_required" ? (
              <p className="mt-1 text-xs text-amber-300">
                Captcha/login on the source - open it manually.
              </p>
            ) : null}
            {gate?.reason ? (
              <p className="mt-1 text-xs text-amber-300">{gate.reason}</p>
            ) : null}
          </div>

          <div className="mt-5 border-t border-slate-800 pt-4">
            <h4 className="text-sm font-medium text-slate-200">
              Ask about this tender
            </h4>
            <div className="mt-2 flex flex-wrap gap-2">
              {QUICK_QUESTIONS.map((item) => (
                <button
                  key={item.label}
                  type="button"
                  onClick={() => void ask(item.question)}
                  disabled={chatting}
                  className="min-h-11 rounded-full border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {item.label}
                </button>
              ))}
            </div>
            <form onSubmit={handleAsk} className="mt-3 space-y-2">
              <label
                htmlFor={`tender-question-${opportunityId}`}
                className="text-xs font-medium text-slate-400"
              >
                Your question
              </label>
              <div className="flex flex-wrap gap-2 sm:flex-nowrap">
                <input
                  id={`tender-question-${opportunityId}`}
                  type="text"
                  value={question}
                  onChange={(event) => setQuestion(event.target.value)}
                  maxLength={2000}
                  placeholder="What is the bid security?"
                  className="min-h-11 min-w-0 flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-200 placeholder:text-slate-500 focus:border-sky-500 focus:outline-none"
                />
                <button
                  type="submit"
                  disabled={chatting || question.trim().length < 2}
                  className="min-h-11 rounded-lg bg-slate-800 px-3 py-2 text-sm text-slate-200 enabled:hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {chatting ? "Asking…" : "Ask"}
                </button>
              </div>
            </form>
            {chatError !== null ? (
              <p role="alert" className="mt-2 text-sm text-rose-300">
                {chatError}
              </p>
            ) : null}
            {chatTurns.length > 0 ? (
              <div className="mt-3 space-y-2">
                {chatTurns.map((turn, turnIndex) => (
                  <div
                    key={turnIndex}
                    className="rounded-lg border border-slate-700 bg-slate-900/60 p-3"
                  >
                    <p className="text-xs font-medium text-slate-400">
                      {turn.question}
                    </p>
                    <p className="mt-1 whitespace-pre-line text-sm text-slate-200">
                      {turn.response.answer}
                    </p>
                    {(turn.response.citations ?? []).map(
                      (citation, index) => (
                        <p
                          key={index}
                          className="mt-1 text-[11px] text-slate-500"
                        >
                          “{citation.quote}” — {citation.document} p.
                          {citation.page}{" "}
                          {citation.document_id ? (
                            <a
                              href={documentFileUrl(citation.document_id)}
                              target="_blank"
                              rel="noreferrer"
                              className="text-sky-400 hover:underline"
                            >
                              stored file ↗
                            </a>
                          ) : null}
                          {citation.source_url ? (
                            <>
                              {" "}
                              <a
                                href={citation.source_url}
                                target="_blank"
                                rel="noreferrer"
                                className="text-sky-400 hover:underline"
                              >
                                source ↗
                              </a>
                            </>
                          ) : null}
                        </p>
                      ),
                    )}
                    {turn.response.citations.length === 0 &&
                    turn.response.retrieved.length > 0 ? (
                      <ul className="mt-2 space-y-1">
                        {turn.response.retrieved.slice(0, 4).map((item, i) => (
                          <li key={i} className="text-xs text-slate-400">
                            {item.document} p.{item.page}: {item.text}
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        </>
      )}
    </section>
  );
}

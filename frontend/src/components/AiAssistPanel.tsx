import { useEffect, useState, type FormEvent } from "react";
import {
  aiAnalyze,
  aiDedup,
  aiGenerateRfp,
  ApiError,
  askTenderQuestion,
  getTenderAnalysis,
  startTenderAnalysis,
} from "../api";
import type {
  AiAnalysis,
  AiDedupResult,
  AiRfpDraft,
  DuplicateLink,
  TenderAnalysisRun,
  TenderChatResponse,
} from "../types";

interface AiAssistPanelProps {
  opportunityId: number;
  duplicates: DuplicateLink[];
}

function SectionList({ items }: { items: string[] }) {
  if (items.length === 0) {
    return <p className="text-sm text-slate-500">None detected.</p>;
  }
  return (
    <ul className="list-inside list-disc space-y-1">
      {items.map((item, index) => (
        <li key={index} className="text-sm text-slate-300">
          {item}
        </li>
      ))}
    </ul>
  );
}

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    return `API error ${err.status}: ${err.detail}`;
  }
  return String(err);
}

function isUnavailable(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

const RUNNING_STATUSES = new Set(["queued", "pending", "running"]);

const STAGE_LABELS: Record<string, string> = {
  queued: "queued",
  discovering: "scraping the source page",
  fetching_documents: "downloading documents",
  reading_documents: "extracting document text and page numbers",
  embedding_documents: "building embeddings",
  analyzing: "analyzing with the model",
  done: "complete",
};

function stageText(stage: string | null): string | null {
  if (!stage) {
    return null;
  }
  return STAGE_LABELS[stage] ?? stage.replace(/_/g, " ");
}

/** AI assistant for one tender, shown beside the record in a copilot column. */
export function AiAssistPanel({ opportunityId, duplicates }: AiAssistPanelProps) {
  const [analysis, setAnalysis] = useState<AiAnalysis | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [analysisError, setAnalysisError] = useState<string | null>(null);

  const [dedup, setDedup] = useState<AiDedupResult | null>(null);
  const [checkingDuplicates, setCheckingDuplicates] = useState(false);
  const [dedupError, setDedupError] = useState<string | null>(null);

  const [companyName, setCompanyName] = useState("");
  const [capabilities, setCapabilities] = useState("");
  const [draft, setDraft] = useState<AiRfpDraft | null>(null);
  const [drafting, setDrafting] = useState(false);
  const [draftError, setDraftError] = useState<string | null>(null);

  const [deep, setDeep] = useState<TenderAnalysisRun | null>(null);
  const [deepUnavailable, setDeepUnavailable] = useState(false);
  const [deepError, setDeepError] = useState<string | null>(null);
  const [deepStarting, setDeepStarting] = useState(false);
  const [question, setQuestion] = useState("");
  const [chatTurns, setChatTurns] = useState<
    { question: string; response: TenderChatResponse }[]
  >([]);
  const [chatting, setChatting] = useState(false);

  const duplicateIds = duplicates.map((duplicate) => duplicate.id);
  const deepRunning =
    deepStarting ||
    (deep !== null &&
      (deep.running === true || RUNNING_STATUSES.has(deep.status)));

  useEffect(() => {
    setChatTurns([]);
    setQuestion("");
  }, [opportunityId]);

  useEffect(() => {
    const controller = new AbortController();
    getTenderAnalysis(opportunityId, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) {
          setDeep(result);
        }
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || isUnavailable(err)) {
          if (!controller.signal.aborted) {
            setDeepUnavailable(true);
          }
          return;
        }
        setDeepError(errorText(err));
      });
    return () => controller.abort();
  }, [opportunityId]);

  useEffect(() => {
    if (!deepRunning) {
      return;
    }
    const controller = new AbortController();
    const timer = window.setInterval(() => {
      getTenderAnalysis(opportunityId, controller.signal)
        .then((result) => {
          if (!controller.signal.aborted) {
            setDeep(result);
          }
        })
        .catch((err: unknown) => {
          if (!controller.signal.aborted) {
            setDeepError(errorText(err));
          }
        });
    }, 2500);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [opportunityId, deepRunning]);

  function handleAnalyze() {
    setAnalyzing(true);
    setAnalysisError(null);
    aiAnalyze(opportunityId)
      .then(setAnalysis)
      .catch((err: unknown) => setAnalysisError(errorText(err)))
      .finally(() => setAnalyzing(false));
  }

  function handleCheckDuplicates() {
    if (duplicateIds.length < 2) {
      return;
    }
    setCheckingDuplicates(true);
    setDedupError(null);
    aiDedup(duplicateIds)
      .then(setDedup)
      .catch((err: unknown) => setDedupError(errorText(err)))
      .finally(() => setCheckingDuplicates(false));
  }

  function handleDeepAnalyze(force = false) {
    setDeepStarting(true);
    setDeepError(null);
    startTenderAnalysis(opportunityId, force)
      .then((started) => {
        setDeep({
          opportunity_id: opportunityId,
          status: started.status === "running" ? "running" : "queued",
          stage: null,
          error: null,
          summary: null,
          fields: {},
          notes: [],
          documents: [],
          running: true,
        });
      })
      .catch((err: unknown) => setDeepError(errorText(err)))
      .finally(() => setDeepStarting(false));
  }

  function handleAsk(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = question.trim();
    if (!text || chatting) {
      return;
    }
    setChatting(true);
    setDeepError(null);
    askTenderQuestion(opportunityId, text)
      .then((result) => {
        setChatTurns((turns) => [...turns, { question: text, response: result }]);
        setQuestion("");
      })
      .catch((err: unknown) => setDeepError(errorText(err)))
      .finally(() => setChatting(false));
  }

  function handleDraft() {
    setDrafting(true);
    setDraftError(null);
    aiGenerateRfp(
      opportunityId,
      companyName.trim(),
      capabilities.trim().split(/\n+/).filter(Boolean),
    )
      .then(setDraft)
      .catch((err: unknown) => setDraftError(errorText(err)))
      .finally(() => setDrafting(false));
  }

  return (
    <section className="rounded-2xl border border-violet-500/25 bg-gradient-to-b from-violet-500/[0.08] to-transparent p-5">
      <h3 className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-violet-300">
        <svg
          viewBox="0 0 24 24"
          className="h-4 w-4"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M12 3l1.9 5.7a2 2 0 0 0 1.3 1.3L21 12l-5.8 1.9a2 2 0 0 0-1.3 1.3L12 21l-1.9-5.8a2 2 0 0 0-1.3-1.3L3 12l5.8-1.9a2 2 0 0 0 1.3-1.3L12 3z" />
        </svg>
        AI Assist
      </h3>

      <div className="mt-3 flex flex-wrap gap-2">
        <button
          type="button"
          onClick={handleAnalyze}
          disabled={analyzing}
          className="rounded-lg border border-violet-500/40 bg-violet-500/10 px-3 py-2 text-sm font-medium text-violet-200 transition enabled:hover:bg-violet-500/20 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {analyzing ? "Analyzing…" : "Analyze this tender"}
        </button>
        {duplicates.length >= 2 ? (
          <button
            type="button"
            onClick={handleCheckDuplicates}
            disabled={checkingDuplicates}
            className="rounded-lg border border-violet-500/40 bg-violet-500/10 px-3 py-2 text-sm font-medium text-violet-200 transition enabled:hover:bg-violet-500/20 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {checkingDuplicates
              ? "Checking…"
              : "Verify these are the same tender"}
          </button>
        ) : null}
      </div>

      {analysisError !== null ? (
        <p role="alert" className="mt-3 text-sm text-rose-300">
          {analysisError}
        </p>
      ) : null}

      {analysis !== null ? (
        <div className="mt-4 space-y-3">
          <p className="text-sm leading-relaxed text-slate-200">
            {analysis.summary}
          </p>
          <div className="grid grid-cols-1 gap-3">
            <div>
              <h4 className="text-xs font-medium text-slate-400">
                Requirements
              </h4>
              <SectionList items={analysis.requirements} />
            </div>
            <div>
              <h4 className="text-xs font-medium text-slate-400">Fit hints</h4>
              <SectionList items={analysis.fit_hints} />
            </div>
            <div>
              <h4 className="text-xs font-medium text-slate-400">Keywords</h4>
              <SectionList items={analysis.keywords} />
            </div>
            <div>
              <h4 className="text-xs font-medium text-slate-400">Red flags</h4>
              <SectionList items={analysis.red_flags} />
            </div>
          </div>
          {analysis.llm_available ? (
            <p className="text-xs text-slate-500">
              Prose summary by {analysis.provider} ({analysis.model}).
            </p>
          ) : (
            <p className="text-xs text-slate-500">
              Deterministic analysis only — add a Grok API key server-side to
              enable the LLM summary.
            </p>
          )}
        </div>
      ) : null}

      {deepUnavailable ? null : (
        <div className="mt-5 border-t border-violet-500/20 pt-4">
          <h4 className="text-sm font-medium text-slate-200">
            Read the tender documents
          </h4>
          <p className="mt-1 text-xs text-slate-500">
            Opens the tender&apos;s own page and documents. Every value keeps
            its page evidence.
          </p>
          {deep === null || deep.status === "not_started" ? (
            <button
              type="button"
              onClick={() => handleDeepAnalyze()}
              disabled={deepStarting}
              className="mt-2 rounded-lg border border-violet-500/40 bg-violet-500/10 px-3 py-2 text-sm font-medium text-violet-200 transition enabled:hover:bg-violet-500/20 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {deepStarting ? "Starting…" : "Read source documents"}
            </button>
          ) : null}
          {deepRunning ? (
            <p role="status" className="mt-3 text-sm text-slate-300">
              {stageText(deep?.stage ?? null)
                ? `Working: ${stageText(deep?.stage ?? null)}…`
                : "Starting the document read…"}
            </p>
          ) : null}
          {deep?.status === "failed" ? (
            <div className="mt-3 space-y-2">
              <p role="alert" className="text-sm text-rose-300">
                {deep.error ?? "The analysis failed."}
              </p>
              <button
                type="button"
                onClick={() => handleDeepAnalyze(true)}
                className="rounded-lg border border-violet-500/40 px-3 py-1.5 text-sm text-violet-200 hover:bg-violet-500/10"
              >
                Try again
              </button>
            </div>
          ) : null}
          {deep?.status === "ready" ? (
            <div className="mt-3 space-y-3">
              <p className="text-sm leading-relaxed text-slate-200">
                {deep.summary}
              </p>
              <dl className="space-y-2">
                {Object.entries(deep.fields)
                  .filter(([name]) => name !== "summary")
                  .map(([name, field]) => (
                    <div
                      key={name}
                      className="rounded-lg border border-slate-800 bg-slate-950/40 p-2.5"
                    >
                      <dt className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                        {name.replace(/_/g, " ")}
                      </dt>
                      <dd className="mt-0.5 text-sm break-words text-slate-200">
                        {field.value}
                      </dd>
                      {field.verified && field.evidence_quote ? (
                        <p className="mt-1 text-[11px] text-slate-500">
                          “{field.evidence_quote}” — {field.document} p.
                          {field.page}
                          {field.source_url ? (
                            <>
                              {" "}
                              <a
                                href={field.source_url}
                                target="_blank"
                                rel="noreferrer"
                                className="text-sky-400 hover:underline"
                              >
                                source ↗
                              </a>
                            </>
                          ) : null}
                        </p>
                      ) : field.status === "unverified" ? (
                        <p className="mt-1 text-[11px] text-amber-400">
                          Evidence could not be checked.
                        </p>
                      ) : null}
                    </div>
                  ))}
              </dl>
              {deep.documents.length > 0 ? (
                <div>
                  <h5 className="text-xs font-medium text-slate-400">
                    Documents ({deep.documents.length})
                  </h5>
                  <ul className="mt-2 space-y-1">
                    {deep.documents.map((document) => (
                      <li key={document.url} className="text-xs text-slate-400">
                        <a
                          href={document.url}
                          target="_blank"
                          rel="noreferrer"
                          className="text-sky-400 hover:underline"
                        >
                          {document.label ?? document.name}
                        </a>{" "}
                        <span>[{document.status}]</span>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              <form onSubmit={handleAsk} className="space-y-2">
                <label
                  htmlFor={`tender-question-${opportunityId}`}
                  className="text-xs font-medium text-slate-400"
                >
                  Ask about this tender
                </label>
                <div className="flex gap-2">
                  <input
                    id={`tender-question-${opportunityId}`}
                    type="text"
                    value={question}
                    onChange={(event) => setQuestion(event.target.value)}
                    maxLength={2000}
                    placeholder="What is the bid security?"
                    className="min-w-0 flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-200 placeholder:text-slate-500 focus:border-sky-500 focus:outline-none"
                  />
                  <button
                    type="submit"
                    disabled={chatting || question.trim().length < 2}
                    className="rounded-lg bg-slate-800 px-3 py-2 text-sm text-slate-200 enabled:hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {chatting ? "Asking…" : "Ask"}
                  </button>
                </div>
              </form>
              {chatTurns.length > 0 ? (
                <div className="space-y-2">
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
                      {turn.response.citations.map((citation, index) => (
                        <p
                          key={index}
                          className="mt-1 text-[11px] text-slate-500"
                        >
                          “{citation.quote}” — {citation.document} p.
                          {citation.page}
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
                      ))}
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
          {deepError !== null ? (
            <p role="alert" className="mt-2 text-sm text-rose-300">
              {deepError}
            </p>
          ) : null}
        </div>
      )}

      {dedupError !== null ? (
        <p role="alert" className="mt-3 text-sm text-rose-300">
          {dedupError}
        </p>
      ) : null}

      {dedup !== null ? (
        <div className="mt-4 rounded-lg border border-slate-700 bg-slate-900/60 p-3 text-sm">
          <p className="font-medium text-slate-100">
            {dedup.same_tender
              ? `Same tender — ${Math.round(dedup.confidence * 100)}% confidence.`
              : `Different tenders — ${Math.round(dedup.confidence * 100)}% confidence.`}
          </p>
          <p className="mt-1 text-slate-300">{dedup.reason}</p>
          {dedup.same_tender ? (
            <p className="mt-1 text-xs text-slate-400">
              Canonical deadline: {dedup.canonical.deadline} ·{" "}
              <a
                href={dedup.canonical.source_url}
                target="_blank"
                rel="noreferrer"
                className="text-sky-400 hover:underline"
              >
                official source ↗
              </a>
            </p>
          ) : null}
        </div>
      ) : null}

      <div className="mt-5 border-t border-violet-500/20 pt-4">
        <h4 className="text-sm font-medium text-slate-200">
          Draft a bid document
        </h4>
        <div className="mt-2 grid grid-cols-1 gap-2">
          <input
            type="text"
            value={companyName}
            onChange={(event) => setCompanyName(event.target.value)}
            placeholder="Your company name"
            aria-label="Company name"
            maxLength={120}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-200 placeholder:text-slate-500 focus:border-sky-500 focus:outline-none"
          />
          <textarea
            value={capabilities}
            onChange={(event) => setCapabilities(event.target.value)}
            placeholder="Capabilities, one per line (e.g. Electrical works)"
            aria-label="Company capabilities"
            rows={3}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-200 placeholder:text-slate-500 focus:border-sky-500 focus:outline-none"
          />
        </div>
        <button
          type="button"
          onClick={handleDraft}
          disabled={drafting || !companyName.trim()}
          className="mt-2 rounded-lg bg-gradient-to-r from-violet-600 to-indigo-600 px-4 py-2 text-sm font-medium text-white transition enabled:hover:from-violet-500 enabled:hover:to-indigo-500 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {drafting ? "Drafting…" : "Draft document"}
        </button>
        {draftError !== null ? (
          <p role="alert" className="mt-2 text-sm text-rose-300">
            {draftError}
          </p>
        ) : null}
        {draft !== null ? (
          <div className="mt-3 space-y-3 rounded-lg border border-slate-700 bg-slate-900/60 p-4">
            <p className="font-medium text-slate-100">{draft.document_title}</p>
            <p className="text-sm leading-relaxed text-slate-300">
              {draft.introduction}
            </p>
            <div>
              <h5 className="text-xs font-medium text-slate-400">
                Eligibility
              </h5>
              <SectionList items={draft.eligibility} />
            </div>
            <div>
              <h5 className="text-xs font-medium text-slate-400">
                Technical approach
              </h5>
              <SectionList items={draft.technical_approach} />
            </div>
            <p className="text-sm text-slate-300">{draft.pricing_note}</p>
            <div>
              <h5 className="text-xs font-medium text-slate-400">
                Submission checklist
              </h5>
              <SectionList items={draft.submission_checklist} />
            </div>
            <p className="text-xs text-slate-500">
              {draft.coverage_disclaimer}
            </p>
          </div>
        ) : null}
      </div>
    </section>
  );
}
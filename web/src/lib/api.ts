// One place where the workspace reads its data. Every call prefers the server's own JSON routes and
// falls back to the bundled sample corpus when the backend is not there, saying which one answered so
// the page can mark sample records rather than passing them off as retrieved authority.

import { DEMO_RESULT, DEMO_RESULTS, DEMO_SAVED } from "./demo";
import type { RunResult } from "./citations";
import { readJson, toRuns, type SavedRun } from "./runs";

/** Where an answer came from: the server, or the sample corpus bundled with the app. */
export type Source = "live" | "sample";

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

let probe: Promise<Source> | null = null;

/**
 * Whether this build can reach the research backend. Asked once and remembered: the answer does not
 * change while the page is open, and every page would otherwise ask again.
 */
export function probeSource(): Promise<Source> {
  if (!probe) {
    probe = readJson("/api/stack").then(
      () => "live" as Source,
      () => "sample" as Source,
    );
  }
  return probe;
}

const warmed = new Set<"load" | "focus">();

/**
 * Ask the server to start the retrieval engine loading (it sleeps when idle and takes a minute or two to
 * wake). Sent once on page load and once on the first focus of the question box; an idle tab sends nothing
 * more, so the engine can go back to sleep. The server wakes it at most once per 5 minutes for everyone.
 */
export function warmEngine(trigger: "load" | "focus"): void {
  if (warmed.has(trigger)) return;
  warmed.add(trigger);
  void fetch("/api/engine/warm", { method: "POST", keepalive: true }).catch(() => undefined);
}

export async function loadRuns(): Promise<{ runs: SavedRun[]; source: Source }> {
  try {
    return { runs: toRuns(await readJson("/api/runs")), source: "live" };
  } catch {
    return { runs: DEMO_SAVED, source: "sample" };
  }
}

/** The whole result behind a saved run, which the map and the chat both need. */
export async function loadRunResult(runId: string): Promise<{ result: RunResult | null; source: Source }> {
  try {
    const raw = await readJson(`/api/run/${encodeURIComponent(runId)}`);
    const root = raw && typeof raw === "object" ? (raw as { result?: unknown }) : {};
    const result = root.result && typeof root.result === "object" ? (root.result as RunResult) : null;
    return { result, source: "live" };
  } catch {
    return { result: DEMO_RESULTS.find((entry) => entry.run_id === runId) ?? DEMO_RESULT, source: "sample" };
  }
}

// ------------------------------------------------------------------ asking

export const STAGE_PLAN = ["planner", "retriever", "answer", "safeguard"] as const;
export type StageName = (typeof STAGE_PLAN)[number];
export type StageState = "waiting" | "running" | "done";
export type StageTick = { name: StageName; state: StageState; message: string };

/** What each agent's step is called while the run is working. */
export const STAGE_WORDS: Record<StageName, string> = {
  planner: "Planning the run",
  retriever: "Retrieving authorities",
  answer: "Writing the answer",
  safeguard: "Checking the citations",
};

/** One report from a run in progress: the stage it reached, and the answer as it is being written. */
export type AskTick = { stage: string; detail: string; draft: string; stages: StageTick[] };

/** The server refused the question for a reason the reader needs to see — a rate limit, say. */
export class AskRefused extends Error {}

// A question asked while the retrieval engine sleeps waits for it to load (a minute or two) before the
// four agents even start, so the page must outwait that. Giving up at 90 s threw away answers that arrived at 100.
const RUN_TIMEOUT_MS = 240_000;
/** After this long with no answer, the page says why instead of looking stuck. */
const WAKING_NOTICE_MS = 15_000;
const WAKING_NOTICE = "Waking the retrieval engine. The first question after a quiet spell can take a minute or two.";
const POLL_MS = 1000;

/** The stage the pipeline has reached, from the events the run endpoint reports. */
export function stageOf(events: unknown): { stage: string; detail: string } {
  const list = Array.isArray(events)
    ? events.filter((event): event is Record<string, unknown> => !!event && typeof event === "object")
    : [];
  const last = list[list.length - 1];
  const agent = typeof last?.agent === "string" ? last.agent.trim().toLowerCase() : "";
  const kind = typeof last?.kind === "string" ? last.kind.trim() : "";
  const msg = typeof last?.msg === "string" ? last.msg.trim() : "";
  const stage = STAGE_WORDS[agent as StageName] || (agent ? `${agent}${kind ? ` · ${kind}` : ""}` : STAGE_WORDS.planner);
  return { stage, detail: msg };
}

/**
 * The pipeline as the run's own events report it: a stage is running from its first event and done
 * once a later stage starts, or once it reports itself finished. A stage that never reported is not
 * listed — the page shows what the run did, not what it might have done.
 */
export function pipelineFrom(events: unknown): StageTick[] {
  const list = Array.isArray(events)
    ? events.filter((event): event is Record<string, unknown> => !!event && typeof event === "object")
    : [];
  const stages: StageTick[] = [];
  for (const event of list) {
    const name = String(event.agent || "").trim().toLowerCase();
    if (!(STAGE_PLAN as readonly string[]).includes(name)) continue;
    const kind = String(event.kind || "").trim();
    const message = typeof event.msg === "string" ? event.msg.trim() : "";
    let stage = stages.find((entry) => entry.name === name);
    if (!stage) {
      for (const earlier of stages) if (earlier.state === "running") earlier.state = "done";
      stage = { name: name as StageName, state: "running", message };
      stages.push(stage);
    } else if (message) {
      stage.message = message;
    }
    if (/^(done|release|pass|complete|finished)$/i.test(kind)) stage.state = "done";
  }
  return stages;
}

/** One report from a run's events and draft, with the "engine is waking" line once it has been quiet for a while. */
function tickFor(events: unknown, partial: string | null | undefined, startedAt: number): AskTick {
  const tick = { ...stageOf(events), draft: partial || "", stages: pipelineFrom(events) };
  if (!tick.draft && Date.now() - startedAt > WAKING_NOTICE_MS && /^(planning|retrieving)/i.test(tick.stage)) {
    tick.detail = WAKING_NOTICE;
  }
  return tick;
}

/**
 * Follow a run over server-sent events: each stage and each piece of the draft arrives as it happens. Resolves with
 * the result when the run finishes, and with `undefined` when the stream cannot be used (no EventSource, the server
 * closed it, the cap was reached), so the caller falls back to polling for whatever is left.
 */
export function streamRun(runId: string, onTick?: (tick: AskTick) => void): Promise<RunResult | null | undefined> {
  if (typeof EventSource === "undefined") return Promise.resolve(undefined);
  const startedAt = Date.now();
  return new Promise((resolve) => {
    const source = new EventSource(`/api/run/${encodeURIComponent(runId)}/stream`);
    let settled = false;
    let last: { events: unknown; partial: string | null } = { events: [], partial: null };
    // Say why it is slow even when nothing new arrives to trigger a report.
    const waking = window.setTimeout(() => !settled && onTick?.(tickFor(last.events, last.partial, startedAt)), WAKING_NOTICE_MS + 500);
    const end = (value: RunResult | null | undefined) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(waking);
      source.close();
      resolve(value);
    };
    source.addEventListener("tick", (event) => {
      try {
        const data = JSON.parse((event as MessageEvent).data) as { events?: unknown; partial?: string | null };
        last = { events: data.events, partial: data.partial ?? null };
        onTick?.(tickFor(data.events, data.partial, startedAt));
      } catch {
        // A malformed frame is skipped; the next one carries the whole state.
      }
    });
    source.addEventListener("done", (event) => {
      try {
        const data = JSON.parse((event as MessageEvent).data) as { events?: unknown; result?: RunResult };
        onTick?.(tickFor(data.events, "", startedAt));
        end(data.result ?? null);
      } catch {
        end(undefined);
      }
    });
    source.addEventListener("timeout", () => end(undefined));
    source.onerror = () => end(undefined);
  });
}

export async function pollRun(runId: string, onTick?: (tick: AskTick) => void): Promise<RunResult | null> {
  const startedAt = Date.now();
  const deadline = startedAt + RUN_TIMEOUT_MS;
  for (;;) {
    let data: { events?: unknown[]; result?: RunResult | null; partial?: string | null } | null = null;
    try {
      const response = await fetch(`/api/run/${encodeURIComponent(runId)}`, { cache: "no-store" });
      if (response.ok) data = (await response.json()) as typeof data;
    } catch {
      // A blip mid-run must not lose an answer the agents are still writing: fall through and retry.
    }
    if (data) {
      const tick = { ...stageOf(data.events), draft: data.partial || "", stages: pipelineFrom(data.events) };
      if (!tick.draft && Date.now() - startedAt > WAKING_NOTICE_MS && /^(planning|retrieving)/i.test(tick.stage)) {
        tick.detail = WAKING_NOTICE;
      }
      onTick?.(tick);
      if (data.result) return data.result;
    }
    if (Date.now() >= deadline) return null;
    await sleep(POLL_MS);
  }
}

/**
 * The sample run for a question, or null when the bundled sample has nothing on its subject. The sample
 * holds a few homestead records only, so a question about anything else gets no answer rather than a
 * memo about something it did not ask.
 */
function sampleResultFor(question: string): RunResult | null {
  const q = question.toLowerCase();
  if (!/homestead|mineral|exempt|savings|proceed|reinvest|bankrupt|petition/.test(q)) return null;
  const pick =
    (/proceed|savings|reinvest/.test(q) && DEMO_RESULTS[1]) ||
    (/bankrupt|estate|petition/.test(q) && DEMO_RESULTS[2]) ||
    DEMO_RESULT;
  return { ...pick, question };
}

/**
 * Ask the four agents. The server starts a run and answers with its id at once, so the result is
 * polled for and every tick is reported; without a server the same stages are played against the
 * sample corpus, so the workspace behaves the same way in a preview.
 */
export type IntakeDocumentInput = {
  doc_id: string;
  source_tier: string;
  format?: string;
  declared_jurisdiction?: string | null;
  expected_identifier?: string | null;
  effective_from?: string | null;
  effective_to?: string | null;
  topic_key?: string | null;
  rule_value?: string | null;
  text: string;
  quoted_spans?: Array<{ char_start: number; char_end: number; raw_quote: string }>;
};

export type IntakeCheckReport = {
  as_of: string | null;
  summary: {
    total: number;
    accepted: number;
    quarantined: number;
    governing: number;
    superseded: number;
    conflicts: number;
  };
  accepted: Array<{
    doc_id: string;
    source_tier: string;
    authority_rank: number;
    declared_jurisdiction?: string | null;
    effective_from?: string | null;
    effective_to?: string | null;
    topic_key?: string | null;
    rule_value?: string | null;
    preview: string;
  }>;
  quarantined: Array<{
    doc_id: string;
    source_tier: string;
    reasons: string[];
    preview: string;
  }>;
  governing: Array<{
    topic_key: string;
    doc_id: string;
    source_tier: string;
    authority_rank: number;
    effective_from?: string | null;
    effective_to?: string | null;
    rule_value?: string | null;
    preview: string;
  }>;
  superseded: Array<{
    topic_key: string;
    superseded_id: string;
    superseded_by: string;
  }>;
  conflicts: Array<{
    topic_key: string;
    official_id: string;
    conflicting_id: string;
    official_value: string;
    conflicting_value: string;
    reason: string;
  }>;
};

export type SampleIntakeBundle = {
  bundle_id?: string;
  description?: string;
  documents: IntakeDocumentInput[];
};

export async function checkIntakeBundle(payload: {
  documents: IntakeDocumentInput[];
  as_of?: string | null;
  declared_jurisdiction?: string | null;
  expected_identifier?: string | null;
}): Promise<IntakeCheckReport> {
  const response = await fetch("/api/intake/check", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = (await response.json().catch(() => null)) as (IntakeCheckReport & { error?: string }) | null;
  if (!response.ok || !data) {
    throw new Error(data?.error?.trim() || "Could not check those files right now. Please try again.");
  }
  return data;
}

export async function loadSampleIntakeBundle(): Promise<SampleIntakeBundle> {
  const response = await fetch("/api/intake/sample-bundle", { cache: "no-store" });
  const data = (await response.json().catch(() => null)) as (SampleIntakeBundle & { error?: string }) | null;
  if (!response.ok || !data?.documents?.length) {
    throw new Error(data?.error?.trim() || "Sample pack is unavailable right now.");
  }
  return data;
}

let jurCountsCache: Record<string, number> | null = null;

/** Live authority counts per jurisdiction from `/api/stack`, cached for the session. */
export async function loadJurisdictionCounts(): Promise<Record<string, number>> {
  if (jurCountsCache) return jurCountsCache;
  try {
    const raw = (await readJson("/api/stack")) as { octo?: { jurisdictions?: Record<string, unknown> } } | null;
    const rawMap = raw?.octo?.jurisdictions;
    if (!rawMap || typeof rawMap !== "object") return {};
    const out: Record<string, number> = {};
    for (const [k, v] of Object.entries(rawMap)) {
      if (typeof v === "number" && Number.isFinite(v)) out[k] = v;
    }
    jurCountsCache = out;
    return out;
  } catch {
    return {};
  }
}

export async function ask(
  question: string,
  options: {
    prevRunId?: string | null;
    jurisdiction?: string | null;
    county?: string | null;
    onTick?: (tick: AskTick) => void;
  } = {},
): Promise<{ runId: string; result: RunResult; source: Source }> {
  const source = await probeSource();
  if (source === "sample") return sampleAsk(question, options);

  const body: Record<string, string> = { question };
  if (options.prevRunId) body.prev_run_id = options.prevRunId;
  if (options.jurisdiction && options.jurisdiction !== "auto") body.jurisdiction = options.jurisdiction;
  if (options.county && options.jurisdiction && options.jurisdiction !== "auto" && options.jurisdiction !== "us") {
    body.county = options.county;
  }
  const started = await fetch("/api/ask", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = (await started.json().catch(() => null)) as { run_id?: string; error?: string } | null;
  if (!started.ok) {
    throw new AskRefused(data?.error?.trim() || "The server refused that question. Please try again.");
  }
  if (!data?.run_id) throw new Error("The server did not start a run.");
  // Stream first; whatever the stream could not finish (or a browser without it) is polled for.
  const streamed = await streamRun(data.run_id, options.onTick);
  const result = streamed ?? (await pollRun(data.run_id, options.onTick));
  if (!result) throw new Error("That run is taking longer than expected. Please try again.");
  return { runId: data.run_id, result, source: "live" };
}

/** The sample pipeline: the same four stages, played in order against the bundled corpus. */
async function sampleAsk(
  question: string,
  options: { prevRunId?: string | null; onTick?: (tick: AskTick) => void },
): Promise<{ runId: string; result: RunResult; source: Source }> {
  const result = sampleResultFor(question);
  if (!result) {
    throw new AskRefused(
      "The server cannot be reached, so this offline demo can only answer its homestead examples. Try one of those, or reload when you are online.",
    );
  }
  const runId = `sample-${Date.now().toString(36)}`;
  const stages: StageTick[] = STAGE_PLAN.map((name) => ({ name, state: "waiting", message: "" }));
  const report = (name: StageName, detail: string, draft = "") => {
    const index = STAGE_PLAN.indexOf(name);
    stages.forEach((stage, i) => {
      stage.state = i < index ? "done" : i === index ? "running" : "waiting";
    });
    options.onTick?.({ stage: STAGE_WORDS[name], detail, draft, stages: stages.map((stage) => ({ ...stage })) });
  };

  report("planner", "Reading the question and choosing a retrieval path");
  await sleep(320);
  report("retriever", "24 passages → 8 authorities across 4 jurisdictions");
  await sleep(420);
  const answer = result.answer || "";
  report("answer", "Writing the memo from the retrieved passages", answer.slice(0, Math.round(answer.length * 0.35)));
  await sleep(520);
  report("answer", "Writing the memo from the retrieved passages", answer.slice(0, Math.round(answer.length * 0.75)));
  await sleep(360);
  report("safeguard", `Checking ${result.citations?.length ?? 0} references against the record`);
  await sleep(300);
  stages.forEach((stage) => {
    stage.state = "done";
  });
  options.onTick?.({
    stage: "Answer ready",
    detail: `${result.citations?.length ?? 0} authorities checked`,
    draft: answer,
    stages: stages.map((stage) => ({ ...stage })),
  });
  return { runId, result: { ...result, run_id: runId }, source: "sample" };
}

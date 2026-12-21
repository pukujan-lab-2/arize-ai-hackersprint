// Multi-file document pack checker drawer: upload multiple files (or load the built-in 8-file sample pack),
// pick an optional as-of date and expected model/document ID, and see a plain-English accept/quarantine report
// showing which official rules govern and which lower-trust AI leads were blocked from overriding them.

import { useRef, useState } from "react";
import { AlertTriangle, ArrowRight, Clock, FileCheck2, Loader2, ShieldAlert, ShieldCheck, Sparkles, Trash2, Upload } from "lucide-react";
import DetailDrawer from "@/components/DetailDrawer";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  checkIntakeBundle,
  loadSampleIntakeBundle,
  type IntakeCheckReport,
  type IntakeDocumentInput,
} from "@/lib/api";
import { jurisdictionLabel } from "@/lib/jurisdictions";
import { cn } from "@/lib/utils";

const TIER_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "official_statute", label: "Official statute" },
  { value: "official_regulation", label: "Official regulation" },
  { value: "supreme_court", label: "Supreme court" },
  { value: "appellate_court", label: "Appellate court" },
  { value: "user_upload", label: "User upload" },
  { value: "ai_discovered_lead", label: "AI lead" },
  { value: "web_unverified", label: "Web page" },
];

const TIER_LABELS: Record<string, string> = Object.fromEntries(TIER_OPTIONS.map((o) => [o.value, o.label]));

const REASON_LABELS: Record<string, string> = {
  corrupted_payload: "Corrupted or unreadable file",
  poisoned_prompt_injection: "Hidden instruction-override text",
  noisy_boilerplate: "Noisy web or cookie clutter",
  jurisdiction_mismatch: "Wrong state or jurisdiction",
  identifier_mismatch: "Wrong model or document ID",
  ungrounded_span: "Quote does not match source text",
};

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

function questionForGoverning(docId: string, topicKey: string, ruleValue?: string | null): string {
  if (topicKey === "co_homestead_cap") {
    return "Can creditors take my house in Colorado and what is the homestead exemption cap?";
  }
  if (topicKey === "co_homestead_mineral") {
    return "Does a severed mineral estate keep the Colorado homestead exemption?";
  }
  const cleanName = docId.replace(/\.[a-z0-9]+$/i, "").replace(/[_-]+/g, " ");
  return ruleValue ? `Explain the rule in ${cleanName} (value: ${ruleValue}).` : `Explain what ${cleanName} establishes.`;
}

export default function IntakeDrawer({
  open,
  onOpenChange,
  jurisdiction,
  onAsk,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  jurisdiction: string;
  onAsk: (question: string) => void;
}) {
  const [docs, setDocs] = useState<IntakeDocumentInput[]>([]);
  const [asOf, setAsOf] = useState<string>(todayIso());
  const [expectedId, setExpectedId] = useState("");
  const [sampleLoaded, setSampleLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [report, setReport] = useState<IntakeCheckReport | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const runCheck = async (targetDocs: IntakeDocumentInput[], targetAsOf: string, targetExpectedId: string) => {
    if (!targetDocs.length) {
      setError("Add at least one file or load the sample 8-file pack first.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await checkIntakeBundle({
        documents: targetDocs,
        as_of: targetAsOf || null,
        declared_jurisdiction: jurisdiction !== "auto" && jurisdiction !== "us" ? jurisdiction : null,
        expected_identifier: targetExpectedId.trim() || null,
      });
      setReport(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not check those files right now.");
    } finally {
      setBusy(false);
    }
  };

  const ingestFiles = async (fileList: FileList | null) => {
    if (!fileList || !fileList.length) return;
    setError(null);
    setSampleLoaded(false);
    const next: IntakeDocumentInput[] = [];
    for (const file of Array.from(fileList).slice(0, 25)) {
      const text = await file.text();
      const isXml = file.name.toLowerCase().endsWith(".xml");
      next.push({
        doc_id: file.name,
        source_tier: "user_upload",
        format: isXml ? "xml" : "text",
        declared_jurisdiction: jurisdiction !== "auto" && jurisdiction !== "us" ? jurisdiction : null,
        text,
      });
    }
    const merged = [...docs, ...next].slice(0, 25);
    setDocs(merged);
    setReport(null);
  };

  const handleLoadSample = async () => {
    setBusy(true);
    setError(null);
    try {
      const bundle = await loadSampleIntakeBundle();
      setDocs(bundle.documents);
      setSampleLoaded(true);
      const date = "2026-12-20";
      setAsOf(date);
      setExpectedId("");
      await runCheck(bundle.documents, date, "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load the sample pack.");
      setBusy(false);
    }
  };

  const applySampleDate = (date: string) => {
    setAsOf(date);
    if (docs.length) void runCheck(docs, date, expectedId);
  };

  return (
    <DetailDrawer
      open={open}
      onOpenChange={onOpenChange}
      title="Check document pack"
      description="Upload multiple files to screen out corrupted, mismatched, or poisoned text and verify which official rule governs on a given date."
      className="sm:max-w-xl"
    >
      <div className="space-y-4">
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            void ingestFiles(e.dataTransfer.files);
          }}
          className={cn(
            "rounded-2xl border border-dashed p-4 text-center transition-colors",
            dragging ? "border-foreground bg-accent/60" : "border-border bg-card",
          )}
        >
          <Upload className="mx-auto h-5 w-5 text-muted-foreground" />
          <p className="mt-2 text-sm font-medium">Drop multiple files here</p>
          <p className="mt-0.5 text-xs text-muted-foreground">Text, Markdown, XML, HTML, JSON, or logs (up to 25 files, checked in memory)</p>
          <div className="mt-3 flex flex-wrap items-center justify-center gap-2">
            <Button type="button" variant="outline" size="sm" onClick={() => fileInputRef.current?.click()}>
              <Upload className="mr-1.5 h-3.5 w-3.5" />
              Choose files
            </Button>
            <Button type="button" variant="secondary" size="sm" disabled={busy} onClick={() => void handleLoadSample()}>
              <Sparkles className="mr-1.5 h-3.5 w-3.5" />
              Try sample 8-file pack
            </Button>
          </div>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept=".txt,.md,.xml,.html,.htm,.json,.csv,.log"
            className="sr-only"
            onChange={(e) => {
              void ingestFiles(e.target.files);
              e.target.value = "";
            }}
          />
        </div>

        <div className="grid gap-3 sm:grid-cols-2">
          <label className="block space-y-1">
            <span className="flex items-center gap-1 text-xs font-medium text-muted-foreground">
              <Clock className="h-3 w-3" />
              Rule date (as of)
            </span>
            <input
              type="date"
              value={asOf}
              onChange={(e) => setAsOf(e.target.value)}
              className="h-9 w-full rounded-lg border border-border bg-background px-2.5 text-xs text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-xs font-medium text-muted-foreground">Expected model / ID (optional)</span>
            <input
              type="text"
              value={expectedId}
              onChange={(e) => setExpectedId(e.target.value)}
              placeholder="e.g. CERT-MOD-400"
              className="h-9 w-full rounded-lg border border-border bg-background px-2.5 text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
            />
          </label>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>
            State scope: <strong className="font-medium text-foreground">{jurisdictionLabel(jurisdiction)}</strong>
          </span>
          {sampleLoaded && (
            <div className="flex items-center gap-1.5">
              <span>Compare date:</span>
              <button
                type="button"
                onClick={() => applySampleDate("2023-06-15")}
                className={cn(
                  "rounded-full border px-2 py-0.5 text-[11px] transition-colors hover:bg-accent",
                  asOf === "2023-06-15" ? "border-foreground bg-foreground text-background" : "border-border text-foreground",
                )}
              >
                June 2023
              </button>
              <button
                type="button"
                onClick={() => applySampleDate("2026-12-20")}
                className={cn(
                  "rounded-full border px-2 py-0.5 text-[11px] transition-colors hover:bg-accent",
                  asOf === "2026-12-20" ? "border-foreground bg-foreground text-background" : "border-border text-foreground",
                )}
              >
                Today
              </button>
            </div>
          )}
        </div>

        {docs.length > 0 && (
          <div className="space-y-2 rounded-xl border border-border bg-card/60 p-3">
            <div className="flex items-center justify-between gap-2">
              <p className="text-xs font-medium text-foreground">
                {docs.length} {docs.length === 1 ? "file" : "files"} staged
              </p>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs text-muted-foreground"
                onClick={() => {
                  setDocs([]);
                  setReport(null);
                  setSampleLoaded(false);
                  setError(null);
                }}
              >
                <Trash2 className="mr-1 h-3 w-3" />
                Clear all
              </Button>
            </div>
            <ul className="max-h-40 space-y-1.5 overflow-y-auto pr-1">
              {docs.map((doc, idx) => (
                <li key={`${doc.doc_id}-${idx}`} className="flex items-center gap-2 text-xs">
                  <FileCheck2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 flex-1 truncate font-medium">{doc.doc_id}</span>
                  <select
                    aria-label={`Authority level for ${doc.doc_id}`}
                    value={doc.source_tier}
                    onChange={(e) => {
                      const next = [...docs];
                      next[idx] = { ...doc, source_tier: e.target.value };
                      setDocs(next);
                      setReport(null);
                    }}
                    className="h-6 rounded border border-border bg-background px-1.5 text-[11px] text-foreground"
                  >
                    {TIER_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    aria-label={`Remove ${doc.doc_id}`}
                    onClick={() => {
                      const next = docs.filter((_, i) => i !== idx);
                      setDocs(next);
                      setReport(null);
                    }}
                    className="text-muted-foreground hover:text-foreground"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </li>
              ))}
            </ul>
            <Button type="button" size="sm" className="w-full" disabled={busy} onClick={() => void runCheck(docs, asOf, expectedId)}>
              {busy ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />}
              Check pack
            </Button>
          </div>
        )}

        {error && (
          <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-foreground">
            {error}
          </div>
        )}

        {report && (
          <div className="space-y-4 border-t border-border pt-4">
            <div className="flex flex-wrap gap-1.5">
              <Badge variant="outline" className="border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300">
                {report.summary.accepted} accepted
              </Badge>
              <Badge variant="outline" className="border-destructive/40 bg-destructive/10 text-destructive">
                {report.summary.quarantined} quarantined
              </Badge>
              <Badge variant="outline">
                {report.summary.governing} governing
              </Badge>
              {report.summary.conflicts > 0 && (
                <Badge variant="outline" className="border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300">
                  {report.summary.conflicts} conflict blocked
                </Badge>
              )}
              {report.summary.superseded > 0 && (
                <Badge variant="outline" className="text-muted-foreground">
                  {report.summary.superseded} superseded
                </Badge>
              )}
            </div>

            {report.quarantined.length > 0 && (
              <section className="space-y-2">
                <h3 className="flex items-center gap-1.5 text-xs font-semibold text-destructive">
                  <ShieldAlert className="h-3.5 w-3.5" />
                  Quarantined files ({report.quarantined.length})
                </h3>
                <ul className="space-y-2">
                  {report.quarantined.map((item) => (
                    <li key={item.doc_id} className="rounded-xl border border-destructive/30 bg-destructive/5 p-3 text-xs">
                      <p className="font-medium text-foreground">{item.doc_id}</p>
                      <div className="mt-1.5 flex flex-wrap gap-1">
                        {item.reasons.map((r) => (
                          <span key={r} className="rounded-full bg-destructive/15 px-2 py-0.5 text-[11px] font-medium text-destructive">
                            {REASON_LABELS[r] || r}
                          </span>
                        ))}
                      </div>
                      {item.preview && <p className="mt-1.5 line-clamp-2 text-[11px] text-muted-foreground">{item.preview}</p>}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {report.governing.length > 0 && (
              <section className="space-y-2">
                <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                  <ShieldCheck className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                  Governing rules{report.as_of ? ` as of ${report.as_of}` : ""}
                </h3>
                <ul className="space-y-2">
                  {report.governing.map((item) => (
                    <li key={`${item.topic_key}-${item.doc_id}`} className="rounded-xl border border-border bg-card p-3 text-xs">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-medium text-foreground">{item.doc_id}</span>
                        <div className="flex items-center gap-1.5">
                          <Badge variant="secondary" className="text-[10px]">
                            {TIER_LABELS[item.source_tier] || item.source_tier}
                          </Badge>
                          {item.rule_value && (
                            <Badge variant="outline" className="text-[10px] font-semibold">
                              {item.rule_value}
                            </Badge>
                          )}
                        </div>
                      </div>
                      {item.effective_from && (
                        <p className="mt-1 text-[11px] text-muted-foreground">
                          Effective {item.effective_from}
                          {item.effective_to ? ` to ${item.effective_to}` : " onward"}
                        </p>
                      )}
                      {item.preview && <p className="mt-1.5 line-clamp-2 text-[11px] text-muted-foreground">{item.preview}</p>}
                      <button
                        type="button"
                        onClick={() => onAsk(questionForGoverning(item.doc_id, item.topic_key, item.rule_value))}
                        className="mt-2 inline-flex items-center gap-1 text-[11px] font-medium text-foreground hover:underline"
                      >
                        Ask in chat
                        <ArrowRight className="h-3 w-3" />
                      </button>
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {report.conflicts.length > 0 && (
              <section className="space-y-2">
                <h3 className="flex items-center gap-1.5 text-xs font-semibold text-amber-700 dark:text-amber-300">
                  <AlertTriangle className="h-3.5 w-3.5" />
                  Conflicting AI leads blocked ({report.conflicts.length})
                </h3>
                <ul className="space-y-1.5">
                  {report.conflicts.map((c) => (
                    <li key={`${c.topic_key}-${c.conflicting_id}`} className="rounded-xl border border-amber-500/30 bg-amber-500/5 p-2.5 text-xs">
                      <span className="font-medium text-foreground">{c.conflicting_id}</span> claimed{" "}
                      <strong>{c.conflicting_value}</strong>, blocked because official rule{" "}
                      <span className="font-medium text-foreground">{c.official_id}</span> governs with{" "}
                      <strong>{c.official_value}</strong>.
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {report.superseded.length > 0 && (
              <section className="space-y-1.5">
                <h3 className="text-xs font-semibold text-muted-foreground">Older versions replaced ({report.superseded.length})</h3>
                <ul className="space-y-1 text-xs text-muted-foreground">
                  {report.superseded.map((s) => (
                    <li key={`${s.topic_key}-${s.superseded_id}`}>
                      {s.superseded_id} replaced by <span className="font-medium text-foreground">{s.superseded_by}</span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </div>
        )}
      </div>
    </DetailDrawer>
  );
}

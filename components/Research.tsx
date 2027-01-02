"use client";
import { useEffect, useRef, useState } from "react";
import { useAuth } from "@/components/AuthProvider";
import { authFetch } from "@/lib/auth-fetch";
import ReportView from "@/components/report/ReportView";
import ReportSkeleton from "@/components/report/ReportSkeleton";

type Status = { version: string; engines: string[]; ai_ready: boolean; scrape_ready: boolean };
type Report = { title: string; markdown: string; html: string; assessment?: unknown };
type Step = { text: string; done: boolean };
type Mode = "light" | "medium" | "deep";

const MODES: { id: Mode; name: string; desc: string; time: string; queries: string }[] = [
  { id: "light", name: "Light", desc: "Identity check, key reviews, main complaints, basic credibility.", time: "under 5 min", queries: "3 searches" },
  { id: "medium", name: "Medium", desc: "Everything in Light, plus community discussion and claims vs reality.", time: "under 10 min", queries: "4 searches" },
  { id: "deep", name: "Deep", desc: "Everything in Medium, plus safety, warranty, testing and alternatives.", time: "under 15 min", queries: "5 searches" },
];

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function api(path: string, init: RequestInit = {}) {
  const { res, body, error } = await authFetch(path, init);
  if (error || !res) {
    throw new Error(error || "API request failed");
  }
  return { res, body };
}

export default function Research() {
  const { user } = useAuth();
  const [url, setUrl] = useState("");
  const [keywords, setKeywords] = useState("");
  const [focus, setFocus] = useState("");
  const [engine, setEngine] = useState("yahoo");
  const [render, setRender] = useState(false);
  const [noAi, setNoAi] = useState(false);
  const [mode, setMode] = useState<Mode>("light");
  const [status, setStatus] = useState<Status | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [steps, setSteps] = useState<Step[]>([]);
  const [report, setReport] = useState<Report | null>(null);
  const [copied, setCopied] = useState<"" | "ok" | "fail">("");
  const alive = useRef(true);
  const reportRef = useRef<HTMLDivElement>(null);
  const urlRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    // Only clear stale errors on the very first mount, not on every auth
    // state change (e.g. a mid-research session refresh), which would
    // otherwise wipe a real failure message and make the scan look like it
    // silently returned to the dashboard.
    setError("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    alive.current = true;
    try {
      const pending = sessionStorage.getItem("verdict:pending-url");
      if (pending) { setUrl(pending); sessionStorage.removeItem("verdict:pending-url"); }
    } catch {}
    void (async () => {
      try {
        const { res, body } = await api("/api/research/status");
        if (alive.current && res.ok) setStatus(body);
      } catch {}
    })();
    return () => { alive.current = false; };
  }, []);

  useEffect(() => {
    if (report) reportRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [report]);

  const addStep = (text: string) =>
    setSteps((s) => [...s.map((x) => ({ ...x, done: true })), { text, done: false }]);

  async function poll(id: string): Promise<Report> {
    let seen = 0, failures = 0, backoff = 1200;
    const maxFailures = 15;
    for (;;) {
      await sleep(backoff);
      if (!alive.current) throw new Error("cancelled");
      const { res, body } = await api(`/api/research/jobs/${id}?since=${seen}`);
      if (!res) {
        if (++failures >= maxFailures) throw new Error("Lost connection to the server. The research may still be running; check back later.");
        backoff = Math.min(backoff * 1.5, 10000);
        continue;
      }
      if (res.status === 404) throw new Error("This job expired. Please run it again.");
      if (res.status === 401) throw new Error("Your session expired. Please log in again.");
      if (!res.ok && res.status >= 500) {
        if (++failures >= maxFailures) throw new Error(body?.error || "Lost connection to the server.");
        backoff = Math.min(backoff * 1.5, 10000);
        continue;
      }
      failures = 0;
      backoff = 1200;
      (body.steps || []).forEach((t: string) => addStep(t));
      seen = body.step_count ?? seen;
      if (body.status === "done") return body;
      if (body.status === "error") throw new Error(body.error || "Research failed.");
    }
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setError(""); setReport(null); setSteps([]); setBusy(true);
    addStep("Starting");
    try {
      const { res, body } = await api("/api/research", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: url, keywords, focus, engine, render, no_ai: noAi, mode }),
      });
      if (!res.ok) throw new Error(body.error || "Could not start research.");
      const data = await poll(body.id);
      if (!alive.current) return;
      setSteps((s) => s.map((x) => ({ ...x, done: true })));
      setReport(data);
    } catch (err: any) {
      if (!alive.current) return;
      setSteps([]);
      setError(err?.message || "Something went wrong.");
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  async function copy() {
    try { await navigator.clipboard.writeText(report?.markdown ?? ""); setCopied("ok"); }
    catch { setCopied("fail"); }
    setTimeout(() => setCopied(""), 1500);
  }

  function download() {
    const slug = (report?.title || "report").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60) || "report";
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([report?.markdown ?? ""], { type: "text/markdown" }));
    a.download = `${slug}.md`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  function again() {
    setReport(null); setSteps([]); setUrl("");
    window.scrollTo({ top: 0, behavior: "smooth" });
    urlRef.current?.focus();
  }

  function deep() {
    setMode("deep");
    setReport(null);
    setSteps([]);
    window.scrollTo({ top: 0, behavior: "smooth" });
    setTimeout(() => urlRef.current?.focus(), 350);
  }

  const engines = status?.engines?.length ? status.engines : ["yahoo"];

  return (
    <div className="rs">
      {status && !status.scrape_ready && (
        <div className="rs-banner err">OXYLABS_API_KEY isn’t set on the research server, so scraping won’t work. Add it to backend/.env and restart.</div>
      )}
      {status && status.scrape_ready && !status.ai_ready && (
        <div className="rs-banner warn">No AI key is set on the research server (NVIDIA, Gemini or OpenRouter). Reports will contain extracted text only, without AI summaries.</div>
      )}

      <form className="rs-card" onSubmit={submit} autoComplete="off">
        <p className="mono small" style={{ marginBottom: 10 }}>01 — Choose research depth</p>
        <div className="modes" role="radiogroup" aria-label="Research depth">
          {MODES.map((m) => (
            <button
              key={m.id} type="button" role="radio" aria-checked={mode === m.id}
              className={`mode${mode === m.id ? " on" : ""}`}
              onClick={() => setMode(m.id)}
              disabled={busy}
            >
              <span className="name">{m.name}</span>
              <span className="meta">{m.time} · {m.queries}</span>
              <span className="desc">{m.desc}</span>
            </button>
          ))}
        </div>

        <p className="mono small" style={{ margin: "22px 0 10px" }}>02 — Paste the product</p>
        <div className="rs-row">
          <label className="input rs-url">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M10 14a4 4 0 005.7 0l3-3a4 4 0 00-5.7-5.7l-1 1M14 10a4 4 0 00-5.7 0l-3 3a4 4 0 005.7 5.7l1-1" /></svg>
            <span className="sr">Product URL</span>
            <input ref={urlRef} type="text" inputMode="url" spellCheck={false} required value={url} onChange={(e) => setUrl(e.target.value)} placeholder="Paste a product link…" />
          </label>
          <button className="btn dark" type="submit" disabled={busy}>
            {busy ? "Researching…" : "Get your Verdict"}
          </button>
        </div>
        <p className="mono note left">Reads the product page, finds independent reviews and complaints across the web, then scores it from 0 to 100.</p>

        <details className="rs-opts">
          <summary className="mono">Options</summary>
          <div className="rs-grid">
            <label className="rs-field full"><span>Search keywords (optional)</span>
              <input type="text" value={keywords} onChange={(e) => setKeywords(e.target.value)} placeholder="e.g. Sony WH-1000XM5 — leave blank to let the AI choose" /></label>
            <label className="rs-field"><span>Focus (optional)</span>
              <input type="text" value={focus} onChange={(e) => setFocus(e.target.value)} placeholder="e.g. durability, returns, sizing" /></label>
            <label className="rs-field"><span>Search engine</span>
              <select value={engine} onChange={(e) => setEngine(e.target.value)}>
                {engines.map((x) => <option key={x} value={x}>{x[0].toUpperCase() + x.slice(1)}</option>)}
              </select></label>
            <label className="rs-check"><input type="checkbox" checked={render} onChange={(e) => setRender(e.target.checked)} /> Render JavaScript (slower)</label>
            <label className="rs-check"><input type="checkbox" checked={noAi} onChange={(e) => setNoAi(e.target.checked)} /> Extract only, skip AI</label>
          </div>
        </details>
      </form>

      {error && <div className="rs-banner err" role="alert">{error}</div>}

      {busy && !report && <ReportSkeleton steps={steps.map((step) => step.text)} />}

      {report && (
        <div ref={reportRef}>
          <ReportView
            markdown={report.markdown}
            assessment={report.assessment}
            title={report.title || "Verdict research report"}
            copied={copied}
            onCopy={copy}
            onDownload={download}
            onNewResearch={again}
            onDeep={deep}
          />
        </div>
      )}
    </div>
  );
}

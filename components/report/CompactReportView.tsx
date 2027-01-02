"use client";

import type { CompactReport } from "@/lib/report/compactReport";
import InlineText from "./InlineText";

export default function CompactReportView({
  report, onCitation, highlighted, copied, onCopy, onDownload, onNewResearch,
}: {
  report: CompactReport;
  onCitation: (number: number) => void;
  highlighted: number | null;
  copied: "" | "ok" | "fail";
  onCopy: () => void;
  onDownload: () => void;
  onNewResearch: () => void;
}) {
  const sections = ["Product Overview", "What We Discovered", "Positive Signals", "Warning Signs", "Evidence Check", "Final Recommendation"];
  return (
    <div className="space-y-7">
      <section aria-labelledby="compact-snapshot" className="rounded-2xl border border-verdict-line bg-verdict-card p-5 shadow-card sm:p-8">
        <p className="font-mono text-xs uppercase tracking-widest text-verdict-muted">Verdict Snapshot</p>
        <div className="mt-3 flex flex-wrap items-end gap-x-6 gap-y-2">
          <h1 id="compact-snapshot" className="font-serif text-4xl text-verdict-ink dark:text-verdict-cream">
            {report.score == null ? "Score unavailable" : <>{report.score}<span className="text-xl text-verdict-muted"> / 100</span></>}
          </h1>
          <span className={`rounded-full px-3 py-1 text-sm font-medium ${/avoid|not recommended/i.test(report.recommendation) ? "bg-verdict-rose text-verdict-red" : /inconclusive|caution|questionable|reservations/i.test(report.recommendation) ? "bg-verdict-sand text-verdict-amber" : "bg-verdict-mint text-verdict-forest"}`}>{report.recommendation}</span>
          <span className="text-sm text-verdict-muted">Confidence · {report.confidence}</span>
        </div>
        <p className="mt-4 text-base leading-relaxed text-verdict-ink dark:text-verdict-cream">
          <InlineText text={report.summary} onCitation={onCitation} />
        </p>
        <details className="mt-5 border-t border-verdict-line pt-4">
          <summary className="cursor-pointer text-sm font-medium text-verdict-forest">{report.judgmentStyle ? "Why this verdict" : "How the score is calculated"}</summary>
          <p className="mt-3 text-sm leading-relaxed text-verdict-muted"><InlineText text={report.explanation} onCitation={onCitation} /></p>
          {report.details.length > 0 && (
            <ul className="mt-3 space-y-2 text-sm leading-relaxed text-verdict-muted">
              {report.details.map((detail, index) => <li key={index}><InlineText text={detail.replace(/\*\*/g, "")} onCitation={onCitation} /></li>)}
            </ul>
          )}
        </details>
      </section>
      <div className="grid gap-4 md:grid-cols-2">
        {sections.map((heading) => report.sections[heading] && (
          <section key={heading} className="rounded-2xl border border-verdict-line bg-verdict-card p-5 sm:p-6">
            <h2 className="mb-3 font-serif text-2xl text-verdict-ink dark:text-verdict-cream">{heading}</h2>
            <ul className="space-y-3 text-sm leading-relaxed text-verdict-muted">
              {report.sections[heading].map((line, index) => (
                <li key={index} className="flex gap-2">
                  <span aria-hidden="true" className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-verdict-forest" />
                  <InlineText text={line} onCitation={onCitation} />
                </li>
              ))}
            </ul>
            {heading === "Evidence Check" && report.claimDetails.length > 0 && (
              <details className="mt-4 border-t border-verdict-line pt-3">
                <summary className="cursor-pointer text-sm font-medium text-verdict-forest">Claim evidence</summary>
                <ul className="mt-3 space-y-2 text-sm text-verdict-muted">
                  {report.claimDetails.map((line, index) => (
                    <li key={index}><InlineText text={line} onCitation={onCitation} /></li>
                  ))}
                </ul>
              </details>
            )}
          </section>
        ))}
      </div>
      <details id="compact-sources" className="rounded-2xl border border-verdict-line bg-verdict-card p-5 sm:p-6">
        <summary className="cursor-pointer font-serif text-2xl text-verdict-ink dark:text-verdict-cream">
          Sources <span className="font-sans text-sm text-verdict-muted">({report.sources.length})</span>
        </summary>
        <ol className="mt-4 space-y-3">
          {report.sources.map((source) => (
            <li key={source.number} id={`source-${source.number}`} className={`scroll-mt-24 rounded-xl border p-3 ${highlighted === source.number ? "border-verdict-gold bg-verdict-sand/50" : "border-verdict-line"}`}>
              <a href={source.url} target="_blank" rel="noopener noreferrer nofollow" className="text-sm font-medium text-verdict-forest underline">
                [{source.number}] {source.title}
              </a>
              <p className="mt-1 break-all text-xs text-verdict-muted">{source.url}</p>
              <p className="mt-1 text-sm leading-relaxed text-verdict-muted">{source.note}</p>
            </li>
          ))}
        </ol>
      </details>
      <div className="rv-print-hide flex flex-wrap gap-3">
        <button type="button" onClick={onCopy} className="rounded-full border border-verdict-line px-4 py-2 text-sm">
          {copied === "ok" ? "Copied" : copied === "fail" ? "Copy failed" : "Copy report"}
        </button>
        <button type="button" onClick={onDownload} className="rounded-full border border-verdict-line px-4 py-2 text-sm">Download report</button>
        <button type="button" onClick={onNewResearch} className="rounded-full border border-verdict-line px-4 py-2 text-sm">New research</button>
        <button type="button" onClick={() => window.print()} className="rounded-full border border-verdict-line px-4 py-2 text-sm">Print</button>
      </div>
    </div>
  );
}

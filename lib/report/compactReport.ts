export interface CompactSource {
  number: number;
  title: string;
  url: string;
  note: string;
}

export interface CompactReport {
  score: number | null;
  recommendation: string;
  confidence: string;
  summary: string;
  explanation: string;
  details: string[];
  claimDetails: string[];
  judgmentStyle: boolean;
  sections: Record<string, string[]>;
  sources: CompactSource[];
}

export function parseCompactReport(markdown: string, assessment?: unknown): CompactReport | null {
  if (!markdown.trimStart().startsWith("# Verdict Snapshot")) return null;
  const blocks: Record<string, string[]> = {};
  let current = "snapshot";
  blocks[current] = [];
  for (const line of markdown.trim().split("\n").slice(1)) {
    const heading = line.match(/^## (.+)$/);
    if (heading) {
      current = heading[1].trim();
      blocks[current] = [];
    } else {
      blocks[current].push(line.trim());
    }
  }
  const snapshot = blocks.snapshot.join("\n");
  const score = snapshot.match(/Verdict Score:\s*(\d+)\/100/i);
  const recommendation = snapshot.match(/Recommendation:\s*([^\n*]+)/i)?.[1]?.trim() ?? "Inconclusive";
  const confidence = snapshot.match(/Confidence:\s*([^\n*]+)/i)?.[1]?.trim() ?? "Low";
  const judgmentStyle = snapshot.includes("### Assessment rationale");
  const [intro, explanation = "", details = ""] = snapshot.split(/### (?:Score explanation|Scoring details|Assessment rationale)\s*/);
  const judgment = isVerdictAssessment(assessment) ? assessment : null;
  const summary = intro.split("\n").filter((line) =>
    line && !/^\*\*(?:Verdict Score|Recommendation|Confidence):/i.test(line),
  ).join(" ");
  const sections: Record<string, string[]> = {};
  const evidenceParts = (blocks["Evidence Check"] ?? []).join("\n").split(/### Claim evidence\s*/);
  const claimDetails = (evidenceParts[1] ?? "").split("\n").filter(Boolean)
    .map((line) => line.replace(/^-\s+/, ""));
  for (const [heading, lines] of Object.entries(blocks)) {
    if (heading !== "snapshot" && heading !== "Sources") {
      const visible = heading === "Evidence Check" ? evidenceParts[0].split("\n") : lines;
      sections[heading] = visible.filter(Boolean).map((line) => line.replace(/^-\s+/, ""));
    }
  }
  const sources = (blocks.Sources ?? []).flatMap((line): CompactSource[] => {
    const match = line.match(/^(\d+)\. \[([^\]]+)\]\(<([^>]+)>\)\s*[—-]?\s*(.*)$/);
    if (!match || !/^https?:\/\//i.test(match[3])) return [];
    return [{ number: Number(match[1]), title: match[2], url: match[3], note: match[4] }];
  });
  return {
    score: judgment ? judgment.score : score ? Math.max(0, Math.min(100, Number(score[1]))) : null,
    recommendation: judgment?.recommendation ?? recommendation,
    confidence: judgment?.confidence ?? confidence, summary,
    explanation: explanation.split("\n").filter(Boolean).join(" "),
    details: details.split("\n").filter((line) => line.startsWith("- ")).map((line) => line.slice(2)),
    sections, sources, claimDetails, judgmentStyle: Boolean(judgment) || judgmentStyle,
  };
}
import type { VerdictAssessment } from "./assessment";

function isVerdictAssessment(value: unknown): value is VerdictAssessment {
  if (!value || typeof value !== "object") return false;
  const a = value as Partial<VerdictAssessment>;
  return a.version === 2 &&
    ["Recommended", "Recommended with Reservations", "Not Recommended", "Inconclusive"].includes(a.recommendation ?? "") &&
    ["Low", "Medium", "High"].includes(a.confidence ?? "") &&
    (a.recommendation === "Inconclusive" ? a.score === null :
      typeof a.score === "number" && Number.isInteger(a.score) && a.score >= 0 && a.score <= 100) &&
    Array.isArray(a.rationale) && Array.isArray(a.limitations) && typeof a.confidence_reason === "string";
}

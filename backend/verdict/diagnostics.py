"""Redacted, admin-safe diagnostics for research investigations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class InvestigationDiagnostics:
    research_id: str = ""
    mode: str = ""
    generated_queries: list[str] = field(default_factory=list)
    query_categories: dict[str, list[str]] = field(default_factory=dict)
    search_providers: list[dict[str, Any]] = field(default_factory=list)
    results_returned: int = 0
    unique_relevant_sources: int = 0
    successful_extractions: int = 0
    failed_extractions: int = 0
    duplicates_removed: int = 0
    evidence_categories: list[str] = field(default_factory=list)
    evidence_counts: dict[str, int] = field(default_factory=dict)
    ai_status: str = "ok"
    duration_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stage_timings: dict[str, float] = field(default_factory=dict)
    score_summary: dict[str, Any] = field(default_factory=dict)
    source_accounting: dict[str, Any] = field(default_factory=dict)
    source_ledger: list[dict] = field(default_factory=list)
    claim_evidence: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """Return a copy containing only operational metrics (no keys or PII)."""

        return {
            "research_id": self.research_id,
            "mode": self.mode,
            "generated_queries": list(self.generated_queries),
            "query_categories": {
                key: list(value) for key, value in self.query_categories.items()
            },
            "search_providers": [dict(item) for item in self.search_providers],
            "results_returned": self.results_returned,
            "unique_relevant_sources": self.unique_relevant_sources,
            "successful_extractions": self.successful_extractions,
            "failed_extractions": self.failed_extractions,
            "duplicates_removed": self.duplicates_removed,
            "evidence_categories": list(self.evidence_categories),
            "evidence_counts": dict(self.evidence_counts),
            "ai_status": self.ai_status,
            "duration_seconds": round(self.duration_seconds, 2),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "stage_timings": dict(self.stage_timings),
            "score_summary": dict(self.score_summary),
            "source_accounting": dict(self.source_accounting),
            "source_ledger": list(self.source_ledger),
            "claim_evidence": list(self.claim_evidence),
        }

"""Quote-checked claim relationships and deterministic, evidence-aware scoring."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

from .source_accounting import INDEPENDENT, MATCHED, SourceLedger, domain, normalized

DIMENSIONS = {"performance": 40, "reliability": 25, "usability": 20, "build": 15}
IMPACT = {"positive": 100, "mixed": 50, "negative": 0}
SECTIONS = {"overview", "discovered", "positive", "warning", "consider", "avoid", "before"}
RELATIONS = {"supports", "contradicts", "partial", "unrelated"}
CLASSIFICATIONS = {
    "expert": {"independent_observation", "manufacturer_claim"},
    "customer": {"customer_experience"},
    "community": {"customer_experience"},
    "news": {"news_report", "manufacturer_claim"},
    "manufacturer": {"manufacturer_claim"},
    "retailer": {"retailer_claim", "manufacturer_claim"},
}
INDEPENDENT_CLASSES = {"independent_observation", "customer_experience", "news_report"}


@dataclass
class ClaimLink:
    source_id: int
    source_type: str
    quote: str
    relation: str
    match: str
    classification: str = "unknown"


@dataclass
class Claim:
    id: int
    text: str
    section: str
    dimension: str
    kind: str = "fact"
    impact: str = "unknown"
    links: list[ClaimLink] = field(default_factory=list)

    @property
    def disputed(self) -> bool:
        relations = {link.relation for link in self.links}
        return bool(relations & {"supports", "partial"}) and "contradicts" in relations

    def public(self) -> dict:
        return asdict(self)


def json_object(text: str) -> dict | None:
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text or ""):
        try:
            value, _ = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def candidate_claims(payload: dict | None, ledger: SourceLedger) -> list[Claim]:
    """Require verbatim source text before asking for semantic verification."""
    records = {r.id: r for r in ledger.records if r.analyzed and r.match in MATCHED
               and r.duplicate_of is None and r.source_type != "unknown"}
    claims: list[Claim] = []
    seen: set[str] = set()
    items = (payload or {}).get("claims")
    for item in (items if isinstance(items, list) else [])[:16]:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text", "")).split())[:360]
        if (not text or normalized(text) in seen or not isinstance(item.get("section"), str)
                or item["section"] not in SECTIONS):
            continue
        seen.add(normalized(text))
        dimension = item.get("dimension")
        kind = item.get("kind")
        kind = kind if isinstance(kind, str) and kind in {"fact", "reported", "seller", "inference"} else "fact"
        if item["section"] in {"consider", "avoid", "before"}:
            kind = "inference"
        claim = Claim(len(claims) + 1, text, item["section"],
                      dimension if isinstance(dimension, str) and dimension in DIMENSIONS else "", kind)
        links = item.get("sources")
        for link in (links if isinstance(links, list) else [])[:5]:
            if not isinstance(link, dict) or type(link.get("source_id")) is not int:
                continue
            record = records.get(link["source_id"])
            quote = str(link.get("quote") or "").strip()
            if (not record or not 20 <= len(quote) <= 350
                    or normalized(quote) not in normalized(record.text)):
                continue
            if any(x.source_id == record.id for x in claim.links):
                continue
            claim.links.append(ClaimLink(record.id, record.source_type, quote, "unrelated", "uncertain"))
        claims.append(claim)
    return claims


def apply_verification(claims: list[Claim], payload: dict | None, ledger: SourceLedger) -> None:
    """Only an explicit second-pass judgment can make a quoted link usable."""
    judgments = {}
    rows = (payload or {}).get("judgments")
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and type(row.get("claim_id")) is int and type(row.get("source_id")) is int:
            judgments[(row["claim_id"], row["source_id"])] = row
    records = {r.id: r for r in ledger.records}
    for claim in claims:
        impacts = set()
        for link in claim.links:
            row = judgments.get((claim.id, link.source_id), {})
            match = row.get("match") if isinstance(row.get("match"), str) else "uncertain"
            record = records[link.source_id]
            # Configuration-specific claims require a configuration match.
            specific = bool(re.search(r"\b\d+\s*(?:gb|tb)\b|nano.texture|\b\d{2}[ -]inch\b", claim.text, re.I))
            valid_match = match in MATCHED and record.match in MATCHED
            if specific and (match != "exact" or record.match != "exact"):
                valid_match = False
            link.match = match if match in {"exact", "product", "family", "uncertain", "mismatch"} else "uncertain"
            classification = row.get("classification") if isinstance(row.get("classification"), str) else "unknown"
            if classification not in CLASSIFICATIONS.get(record.source_type, set()):
                valid_match = False
                classification = "unknown"
            link.classification = classification
            relation = row.get("relation") if isinstance(row.get("relation"), str) else "unrelated"
            impact = row.get("impact") if isinstance(row.get("impact"), str) else "unknown"
            link.relation = relation if valid_match and relation in RELATIONS else "unrelated"
            if (link.relation == "supports" and impact in IMPACT
                    and classification in {"independent_observation", "customer_experience"}):
                impacts.add(impact)
        claim.impact = next(iter(impacts)) if len(impacts) == 1 else "unknown"
    for record in ledger.records:
        record.usable = any(link.source_id == record.id and link.relation in
                            {"supports", "contradicts", "partial"} for c in claims for link in c.links)
        record.independent_evidence = any(
            link.source_id == record.id and link.relation in {"supports", "contradicts", "partial"}
            and link.classification in INDEPENDENT_CLASSES and c.kind != "inference"
            for c in claims for link in c.links)


def score_claims(claims: list[Claim], ledger: SourceLedger) -> dict:
    """All rounding is half-up. Missing dimensions never receive zero points."""
    counts = ledger.counts()
    records = {r.id: r for r in ledger.records}
    covered = 0.0
    factual_count = 0
    values: dict[str, list[int]] = {key: [] for key in DIMENSIONS}
    inputs: dict[str, list[dict]] = {key: [] for key in DIMENSIONS}
    for claim in claims:
        if claim.kind == "inference":
            continue
        factual_count += 1
        links = [l for l in claim.links if l.relation != "unrelated"
                 and records[l.source_id].usable and l.source_type in INDEPENDENT
                 and l.classification in INDEPENDENT_CLASSES
                 and not records[l.source_id].primary]
        relations = {l.relation for l in links}
        covered += 1 if relations & {"supports", "contradicts"} else .5 if "partial" in relations else 0
        support = [l for l in links if l.relation == "supports"]
        expert = any(l.source_type == "expert" and l.classification == "independent_observation" for l in support)
        corroborated = len({domain(records[l.source_id].fetched_url or records[l.source_id].url)
                            for l in support if l.source_type in {"customer", "community"}}) >= 2
        if (claim.dimension in values and claim.impact in IMPACT and not claim.disputed
                and "contradicts" not in relations and (expert or corroborated)):
            values[claim.dimension].append(IMPACT[claim.impact])
            inputs[claim.dimension].append({"claim_id": claim.id, "impact": claim.impact,
                                            "value": IMPACT[claim.impact]})
    expert_points = 40 * min(counts["expert_domains"] / 3, 1)
    independent_points = 20 * min(counts["independent_domains"] / 4, 1)
    claim_points = 40 * covered / factual_count if factual_count else 0
    raw_evidence = int(expert_points + independent_points + claim_points + .5)
    n = counts["independent_domains"]
    cap = 24 if n == 0 else 49 if n == 1 else 74 if n == 2 else 100
    evidence = min(raw_evidence, cap)
    dimensions = {key: int(sum(v) / len(v) + .5) for key, v in values.items() if v}
    denominator = sum(DIMENSIONS[key] for key in dimensions)
    quality = None
    if "performance" in dimensions and len(dimensions) >= 2:
        quality = int(sum(DIMENSIONS[k] * v for k, v in dimensions.items()) / denominator + .5)
    # Medium-confidence evidence cannot support a strong (80+) verdict.
    verdict_cap = min(cap, 79 if evidence < 80 else 100)
    verdict = min(quality, verdict_cap) if quality is not None and evidence >= 50 else None
    return {"quality": quality, "evidence": evidence, "verdict": verdict,
            "confidence": "High" if evidence >= 80 else "Medium" if evidence >= 50 else "Low",
            "dimension_scores": dimensions, "dimension_weights": DIMENSIONS, "dimension_inputs": inputs,
            "quality_denominator": denominator, "evidence_raw": raw_evidence,
            "evidence_cap": cap, "verdict_cap": verdict_cap, "expert_points": expert_points,
            "independent_points": independent_points, "claim_points": claim_points,
            "covered_claim_weight": covered, "claim_count": factual_count}

"""Quote-checked claim relationships and evidence provenance."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

from .source_accounting import INDEPENDENT, MATCHED, SourceLedger, normalized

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
    rejection_reason: str = ""


@dataclass
class Claim:
    id: int
    text: str
    section: str
    kind: str = "fact"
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
        kind = item.get("kind")
        kind = kind if isinstance(kind, str) and kind in {"fact", "reported", "seller", "inference"} else "fact"
        if item["section"] in {"consider", "avoid", "before"}:
            kind = "inference"
        claim = Claim(len(claims) + 1, text, item["section"], kind)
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
        for link in claim.links:
            row = judgments.get((claim.id, link.source_id), {})
            link.rejection_reason = ""
            match = row.get("match") if isinstance(row.get("match"), str) else "uncertain"
            record = records[link.source_id]
            # Configuration-specific claims require a configuration match.
            specific = bool(re.search(r"\b\d+\s*(?:gb|tb)\b|nano.texture|\b\d{2}[ -]inch\b", claim.text, re.I))
            valid_match = match in MATCHED and record.match in MATCHED
            if specific and (match != "exact" or record.match != "exact"):
                valid_match = False
                link.rejection_reason = "configuration_not_exact"
            if not valid_match and not link.rejection_reason:
                link.rejection_reason = "product_match_rejected"
            link.match = match if match in {"exact", "product", "family", "uncertain", "mismatch"} else "uncertain"
            classification = row.get("classification") if isinstance(row.get("classification"), str) else "unknown"
            if classification not in CLASSIFICATIONS.get(record.source_type, set()):
                valid_match = False
                classification = "unknown"
                link.rejection_reason = "source_classification_rejected"
            link.classification = classification
            relation = row.get("relation") if isinstance(row.get("relation"), str) else "unrelated"
            link.relation = relation if valid_match and relation in RELATIONS else "unrelated"
            if (claim.kind == "inference" and claim.section in {"consider", "avoid", "before"}
                    and row.get("advice_alignment") != "aligned"):
                link.relation = "unrelated"
                link.rejection_reason = "advice_section_mismatch"
            if not row:
                link.rejection_reason = "missing_judgment"
            elif valid_match and link.relation == "unrelated":
                link.rejection_reason = "source_does_not_support_claim"
    for record in ledger.records:
        record.usable = any(link.source_id == record.id and link.relation in
                            {"supports", "contradicts", "partial"} for c in claims for link in c.links)
        record.independent_evidence = any(
            link.source_id == record.id and link.relation in {"supports", "contradicts", "partial"}
            and link.classification in INDEPENDENT_CLASSES and c.kind != "inference"
            for c in claims for link in c.links)

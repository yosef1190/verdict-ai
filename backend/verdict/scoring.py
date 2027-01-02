"""Read score labels from historical reports. New scores use judgment.py."""

import re

_SCORE = re.compile(r"Verdict\s+Score\s*:?\s*\**\s*(\d{1,3})(?:\.\d+)?\s*\**\s*/\s*100", re.I)
_CREDIBILITY = re.compile(r"Product\s+Credibility\s*:?\s*\**\s*(\d{1,3})(?:\.\d+)?\s*\**\s*/\s*100", re.I)
_EVIDENCE = re.compile(r"Evidence\s+Strength\s*:?\s*\**\s*(\d{1,3})(?:\.\d+)?\s*\**\s*/\s*100", re.I)
_PURCHASE_CONFIDENCE = re.compile(
    r"Purchasing\s+Confidence\s*:?\s*\**\s*(\d{1,3})(?:\.\d+)?\s*\**\s*/\s*100", re.I
)


def find_score(markdown: str) -> int | None:
    match = _SCORE.search(markdown)
    if not match:
        return None
    return max(0, min(100, int(match.group(1))))


def find_product_credibility(markdown: str) -> int | None:
    match = _CREDIBILITY.search(markdown)
    if not match:
        return None
    return max(0, min(100, int(match.group(1))))


def find_evidence_strength(markdown: str) -> int | None:
    match = _EVIDENCE.search(markdown)
    if not match:
        return None
    return max(0, min(100, int(match.group(1))))


def find_purchasing_confidence(markdown: str) -> int | None:
    match = _PURCHASE_CONFIDENCE.search(markdown)
    if not match:
        return None
    return max(0, min(100, int(match.group(1))))


def extract_scores(markdown: str) -> dict[str, int | None]:
    """Return the four scores found in a report (None when absent)."""

    return {
        "verdict": find_score(markdown),
        "product_credibility": find_product_credibility(markdown),
        "evidence_strength": find_evidence_strength(markdown),
        "purchasing_confidence": find_purchasing_confidence(markdown),
    }

"""Historical report score extraction remains available for validation."""
from verdict.scoring import extract_scores, find_score


def test_historical_score_labels():
    assert find_score("**Verdict Score: 78/100**") == 78
    assert find_score("Verdict Score: **64** / 100") == 64
    assert find_score("Verdict Score: Unavailable") is None
    assert extract_scores("**Product Credibility: 70/100**")["product_credibility"] == 70

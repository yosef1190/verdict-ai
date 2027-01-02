# Research accounting and scoring audit

The scoring section below describes the previous implementation. The current
assessment design is documented in [Product judgment](product-judgment.md).

## Findings

The previous website path in `backend/verdict/pipeline.py:run_review` summarized
pages, computed a separate coverage object, and passed it to
`summarizer.py:build_product_report`. In `evidence.py:evidence_coverage`,
the displayed class counts counted pages while the independent count counted
domains after additional exclusions. Several report sections could therefore
describe different populations. `classify_candidate` also inferred roles from
the product host, including pages that could be retailer listings.

`compact_report.py:_finding` checked whether a citation number existed and
whether its source had a suitable category. It did not check the passage
against the claim. `scoring.py:compute_score_totals` equally averaged three
model-supplied totals. `calibrate_scores` subsequently applied several caps,
including a credibility ceiling for missing customer evidence and a
confidence ceiling based on evidence strength. This mixed missing evidence
with product quality. The CLI in `backend/app.py:run_review_flow` had its own
report handling.

## Current product research path

Light, Medium and Deep use the same `SourceLedger` and scoring functions.
Their search and scrape budgets remain different. The web path is
`pipeline.py:run_review`. The CLI path is `app.py:run_review_flow`.
`product.py:identified_product` retains a model returned separately by the
planning provider. Existing search, scraping and model providers remain in use.

`source_accounting.py` records unique discovered URLs, the known accessibility
state, retrieval, successful page analysis, source role, match, duplicate
origin and extraction or analysis errors. An unknown accessibility state is
not a failed accessibility check. Retrieval can succeed while extraction
fails. A metadata-only fallback cannot become analyzed evidence.
`extract.py:extract_page` preserves comments and explicitly marked structured
review bodies on supported experience pages. A retail listing remains a
retailer source even if it contains reviews.

After analysis, duplicate URLs and near-identical article text are excluded
from claim use. Near-duplicate detection uses five-word shingles and
Jaccard or containment similarity. Multiple pages on one domain can be usable
but count as one independent domain. The domain grouping handles common
multi-part suffixes and is not a complete public-suffix database.

Source roles are conservative host and page-title hints. The recognized roles
are manufacturer, retailer, expert, customer, community, news and unknown.
Unknown roles and family-only, uncertain or mismatched products are excluded
from claim evidence. A model match without the requested configuration is
marked as a product match. Configuration-specific claims require an exact
match. The product matching heuristics are deliberately conservative, and
may exclude a valid article.

`audited_report.py:analyze_claims` asks the configured model to extract
decision-relevant claims and verbatim passages, then to assess each passage
against its claim and surrounding text. `claim_evidence.py:candidate_claims`
checks that the passage occurs in the retrieved text.
`apply_verification` rejects invalid roles, classifications, relationships
and matches. It records supports, contradicts, partial or unrelated and the
evidence classification. A source is usable only when it has at least one
accepted relationship. An independent domain requires an accepted independent
observation, customer experience or news report from a non-primary source.
AI inferences and buying guidance are labeled and excluded from independent
coverage and quality calculations.
Seller claims remain seller claims. Firsthand accounts do not imply verified
purchase or a representative customer consensus.

The report, returned source records and diagnostics all use the ledger.
`source_accounting.by_type` counts usable pages, while `independent_domains`
and `expert_domains` count distinct domains. `customer_community` and
`exact_matches` count usable sources. The detailed ledger and claim links are
in diagnostics. The report exposes claim passages and score calculations in
collapsible sections.

## Scoring

All scores use half-up rounding. The model assigns positive, mixed, negative
or unknown impact to a claim after checking its evidence. Only independently
observed supported claims, or matching firsthand accounts from at least two
distinct customer/community domains, can contribute quality points. Disputed
claims, contradicted claims and unknown impacts contribute no quality points.
Positive, mixed and negative contribute 100, 50 and 0 respectively. Each
dimension is the rounded mean of its eligible claims.

Quality is the weighted mean of the known dimensions, with performance 40,
reliability 25, usability 20 and build 15. Unknown dimensions are excluded
from the denominator. Performance and at least one other dimension are
required. This quality estimate does not fall when customer reviews are
missing. Confirmed adverse findings can lower a dimension.

Raw evidence strength is the rounded sum of three terms.

- Expert coverage is 40 × min(expert domains / 3, 1).
- Independent coverage is 20 × min(independent domains / 4, 1).
- Claim coverage is 40 × covered claim weight / proposed claim count.
  A supported or contradicted independent claim contributes 1, a partial
  independent claim contributes 0.5, and an unsupported claim contributes 0.

The domain ceiling is 24, 49, 74 or 100 for zero, one, two or at least three
independent domains. Evidence strength is the lower of raw evidence and that
ceiling. Confidence is low below 50, medium from 50 to 79 and high from 80.
The verdict ceiling is the lower of the domain ceiling and 79 when evidence
strength is below 80. Otherwise it is the domain ceiling. The verdict is
withheld unless evidence strength is at least 50 and quality is available.
When available it is min(quality, verdict ceiling). Ceilings never modify
quality. The recommendation band follows the final verdict.

For example, a quality estimate of 100 with two independent domains and
evidence strength of 70 produces a verdict of 74. This is a coverage-limited
buying assessment, not a claim that the product itself has quality 74.
Seller and pricing concerns are reported when supported, and only evidenced
product-dimension impacts enter the quality formula.

The model still performs semantic classification and impact assessment.
Quotation checks and deterministic arithmetic do not prove that its judgment
is correct. Source-role lists and product matching need periodic review.
Sparse or conflicting evidence can legitimately result in no verdict.

## Verification and live comparison

Run the offline checks with `cd backend && python3 -m pytest -q`, then
`npm run test:report` and `npx tsc --noEmit` from the repository root.
The fixtures test source roles, stage counts, duplicate detection,
configuration matching, unsupported quotations, conflicting claims, missing
evidence, score ceilings and report parsing. They are synthetic and do not
establish facts about the MacBook Pro M6.

The live M6 attempt returned Oxylabs HTTP 401 before the product page could
be retrieved. The configured Supabase URL is also a placeholder, so the
previous report could not be obtained from the investigation store. No
live source counts, claims, score or generated report are available for
comparison. The selected Apple configuration is a 14-inch M6, 32GB, 1TB
model with nano-texture display. It may differ from the original report.

With working provider credentials and the original exported report, run

```sh
python3 backend/scripts/compare_macbook_pro_m6.py \
  --url 'EXACT_ORIGINAL_PRODUCT_URL' \
  --old-report /path/to/old-report.md \
  --output-dir /path/to/writable/comparison
```

The runner writes the new report, full diagnostics and a unified diff after
a successful live run. Omit `--url` to use the selected Apple configuration,
or omit `--old-report` to run without a diff. The diagnostics contain the
source counts and roles, claim passages and relationships, scoring inputs and
ceilings, and contradictions. No credentials are written to the output.

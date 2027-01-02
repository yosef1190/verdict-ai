# Product research audit and changes

## Findings

The previous product prompt requested 900–1,300 words across 15 rendered
headings, including separate sections for strengths, customer voices, claims,
value, risks, seller trust and buyer fit. The example repeated the same points
across several sections. The pipeline also appended an evidence section after
the model's own evidence section.

Search queries were appended with “review” even when looking for complaints.
AI queries could fill the Light budget before customer searches ran. Ranking
favored a small set of publication domains and concurrent scrape completion
could change the selected sources. Search snippets from failed fetches could
occupy successful source slots. Retailer pages with “review” in the title were
classified as verified purchases without checking their contents.

The existing rubric had three 100-point components with equal weighting.
The model supplied category points, and application code applied coverage
limits. The previous calibration averaged the capped verdict with product
credibility, which could raise the result after the evidence limit. Category
points, cap reasons and the final calculation were largely hidden from readers.

## Research and report changes

Light, Medium and Deep retain their existing query and scrape budgets and
provider chain. The first four searches cover independent reviews, testing,
owner complaints and community experience. Remaining searches use the plan
and claim-specific queries. The scrape queue reserves a place for a promising
customer or community result, preserves rank order, backfills failed fetches
and deduplicates resolved URLs. Partial pages remain available as limitations.

Fetched content is classified separately from search hints. A retailer listing
cannot verify product performance. A separate review page needs firsthand
content, and purchase verification is reported only when explicitly present.
Product matching excludes uncertain configurations from evidence coverage.
MacBook family, chip and size receive additional checks. Source classifications
and matching are conservative heuristics, not independent proof of authenticity.
Unknown domains, inaccessible pages and missing evidence remain visible.

The model returns structured findings and category scores. The application
renders the eight requested sections, checks citation ranges and source roles,
limits section lengths and labels seller claims, reported experiences and
inferences. Unsupported findings are omitted or replaced by an evidence-gap
notice. The report requests cross-checks and conflicting results. Source
descriptions identify the findings they were used to discuss. The web view
collapses score details and sources, and opens sources when a citation is
selected. Saved legacy reports remain readable.

## Scoring

The existing category weights in `backend/verdict/scoring.py` remain in use
for all modes. The model estimates category points from the collected evidence.
These estimates involve judgment and are not measurements of product quality.
Purchasing confidence includes available evidence, unresolved risks,
contradictions, missing critical information and confidence in the recommendation.
Higher risk-category points mean fewer unresolved risks.

Coverage limits are deterministic. The evidence and purchasing ceilings start
at 25, 38, 50, 74 or 88 for zero, one, two, three to five, or at least six
independent domains respectively. Fewer than three domains limits the ceiling
to 45. No professional source limits it to 62, and no customer or community
source limits it to 72. Purchasing confidence is also limited to evidence
strength plus 10. Credibility is capped at 60, 70, 80, 85 or 100 for zero, one,
two, three to five, or at least six independent domains, with additional ceilings of 70 without
professional evidence and 90 without customer or community evidence.

The verdict is the rounded equal-weight average of the three adjusted
components, limited to evidence strength plus 25 and the verdict ceiling.
For limited coverage, missing professional evidence or missing customer
evidence, the verdict ceiling is the lower of the evidence ceiling and 70.
Otherwise it is the evidence ceiling plus 15, up to 100. Evidence strength
below 50 makes the recommendation inconclusive. Confidence is high only when
evidence and purchasing confidence are at least 75, with at least three
independent domains and customer or community evidence. Otherwise it is medium
when evidence strength is at least 50, and low below that threshold.

Incomplete score objects are retried once and then displayed as unavailable.
The report exposes adjusted totals, the applied limits, model category estimates
and available evidence-linked reasons. These rules reduce overconfidence
without treating an unverified claim as disproven.

## Verification

The offline MacBook comparison is documented in
[the comparison](research-comparison/README.md). The backend tests, report
parser tests, TypeScript check and production build cover the changed paths.
No payment, wallet or Stripe functionality was modified.

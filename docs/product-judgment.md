# Product judgment

## Audit

The former production path in `claim_evidence.py:score_claims` converted
positive, mixed and negative claim impacts into 100, 50 and 0, averaged them
by dimension, and weighted performance, reliability, usability and build at
40, 25, 20 and 15. It required performance and another dimension. Evidence
strength combined expert domains, independent domains and claim coverage
with weights 40, 20 and 40. Domain ceilings were 24, 49, 74 and 100.
Evidence below 50 withheld the verdict and evidence below 80 imposed an
additional verdict ceiling of 79. These rules let correlated specifications
and trade-offs drive quality points and could withhold a decision despite
useful evidence.

An older, unused compact-report path also averaged product credibility,
evidence strength and purchasing confidence, then applied coverage caps.
That generation path and its scoring calculations have been removed.
Historical score-label extraction remains for older reports.

## Current path

`judgment.py:assess_product` receives the source ledger and quote-checked
claims from `audited_report.py`. It supplies supported facts, attributed
source passages and unresolved evidence to the model. Unsupported claims and
buying inferences are excluded from the scoring facts. Partial or conflicting
claims provide only checked passages as uncertainty.

The model returns a score, recommendation, confidence, cited rationale,
limitations and a confidence explanation. The prompt provides qualitative
calibration examples across the score range. There is no arithmetic
aggregation, domain cap, minimum evidence score or numeric recommendation
threshold. A separate model pass checks the reasoning and judgment against
the evidence. Invalid or rejected responses are retried once. If a verified
assessment cannot be produced, the result is Inconclusive with a null score.

The application validates the score range and enum values and requires
supported claim references for scored rationales. Source quotations and
relationships are checked before judgment. Model review is still fallible,
and comparable judgments can vary between model runs.

Light, Medium and Deep use the same judgment prompt and validation. Their
search and scrape budgets differ. Missing customer reviews can limit
confidence when relevant and never automatically reduce the product score.

## Storage and display

The API returns `assessment` with version 2, `score`, `recommendation`,
`confidence`, `rationale`, `limitations` and `confidence_reason`.
Each rationale or limitation carries claim and source IDs. The report
Markdown is rendered from the same assessment. The frontend uses the
structured result when available and can still display older reports.

Apply `backend/database/migrations/20260102_product_assessment.sql` to the
Supabase database to persist the assessment on research jobs and
investigations. The backend preserves the Markdown report if the column is
temporarily missing. Existing records remain readable.

## Verification

Run backend tests with `cd backend && python3 -m pytest -q`, and frontend
checks with `npm run test:report` and `npx tsc --noEmit` from the root.
The offline tier tests use a fictional desk lamp and synthetic provider
responses to exercise validation and persistence.

The live MacBook Pro M6 test can be run with
`python3 backend/scripts/compare_macbook_pro_m6.py --mode all --output-dir /path/to/output`.
Pass `--url` for the original product configuration and `--old-report` for
a saved comparison. With the supplied backend configuration, Oxylabs search
and page retrieval returned HTTP 200. The configured NVIDIA model returned
HTTP 410 and Gemini returned HTTP 429. OpenRouter completed a direct claim
verification test. A subsequent run using a temporary OpenRouter model
override produced Inconclusive Light and Medium reports. Light had one usable
expert source and no customer evidence. OpenRouter then reported its daily
free-model quota was exhausted, so Deep was stopped. No live numeric score
has been verified. The client now stops retrying other free models when this
account-wide quota is exhausted and preserves explicitly configured paid
fallbacks.

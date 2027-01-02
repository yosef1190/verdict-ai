export type VerdictRecommendation =
  | "Recommended"
  | "Recommended with Reservations"
  | "Not Recommended"
  | "Inconclusive";
export type VerdictConfidence = "Low" | "Medium" | "High";
export interface AssessmentReason {
  text: string;
  claim_ids: number[];
  source_ids: number[];
}
export interface VerdictAssessment {
  version: 2;
  score: number | null;
  recommendation: VerdictRecommendation;
  confidence: VerdictConfidence;
  rationale: AssessmentReason[];
  limitations: AssessmentReason[];
  confidence_reason: string;
}

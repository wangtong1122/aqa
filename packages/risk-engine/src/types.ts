import type { GenerationStrategy } from '@aqa/shared-types';

/**
 * Qualitative severity tier derived from the 0–100 composite risk score:
 * - `CRITICAL`: `>= 75`
 * - `HIGH`: `50 – 74.99`
 * - `MEDIUM`: `25 – 49.99`
 * - `LOW`: `< 25`
 */
export type RiskLevel = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';

/**
 * Target artifact granularity scored by {@link RiskEngine}.
 */
export type RiskItemKind = 'FEATURE' | 'API_ENDPOINT' | 'BUSINESS_ENTITY';

/**
 * Normalized `[0, 1]` sub-scores feeding the 7-factor weighted risk formula.
 *
 * Weights sum to `1.00`:
 * - `financialSensitivity`: 0.24
 * - `rbacSensitivity`: 0.20
 * - `changeImpact`: 0.20
 * - `defectHistory`: 0.16
 * - `unverifiedRules`: 0.10
 * - `driftPenalty`: 0.06
 * - `coverageGap`: 0.04
 */
export interface RiskFactorBreakdown {
  /** Monetary, ledger, pricing, revenue, cost, or accounting sensitivity (`0..1`). */
  financialSensitivity: number;
  /** RBAC guard, multi-tenant isolation, privileged write, or AI-read-tool sensitivity (`0..1`). */
  rbacSensitivity: number;
  /** Proximity to recent Git diff changes in the Knowledge Graph (`1.0` at depth 0, decaying by hop). */
  changeImpact: number;
  /** Severity-weighted score from open and historical non-ignored defects (`0..1`). */
  defectHistory: number;
  /** Ratio of linked business rules not yet approved or still pending confirmation (`0..1`). */
  unverifiedRules: number;
  /** Ratio of linked business rules exhibiting Expected-vs-Actual drift (`0..1`). */
  driftPenalty: number;
  /** Inverse coverage proxy (`1.0` when zero passing tests exist; decays with passing test count). */
  coverageGap: number;
}

/**
 * Ranked risk hotspot entry returned inside {@link ProjectRiskReport}.
 *
 * Exposes both canonical internal fields (`kind`, `score`, `level`) and API/Cockpit-friendly
 * aliases (`entityType`, `riskScore`, `riskLevel`, `recommendedAction`) so REST endpoints
 * like `GET /api/v1/projects/:id/risks` can stream hotspots directly without remapping.
 */
export interface RankedRiskItem {
  /** Underlying Prisma entity or KnowledgeNode identifier. */
  id: string;
  /** Artifact category (`FEATURE`, `API_ENDPOINT`, or `BUSINESS_ENTITY`). */
  kind: RiskItemKind;
  /** Canonical alias of {@link kind} consumed by the Cockpit Risk Hotspots API. */
  entityType: RiskItemKind;
  /** Human-readable display name of the risky feature, endpoint, or entity. */
  name: string;
  /** Stable lookup key (feature slug, `METHOD:/path`, or table/entity name). */
  key: string;
  /** Composite risk score on a `[0, 100]` scale. */
  score: number;
  /** Canonical alias of {@link score} (`0..100`) consumed by the Cockpit Risk Hotspots API. */
  riskScore: number;
  /** Qualitative severity level derived from {@link score}. */
  level: RiskLevel;
  /** Canonical alias of {@link level} consumed by the Cockpit Risk Hotspots API. */
  riskLevel: RiskLevel;
  /** Per-factor `[0, 1]` breakdown explaining why this artifact ranked high. */
  factors: RiskFactorBreakdown;
  /** Ordered list of human-readable risk drivers. */
  reasons: string[];
  /** Repository-relative source files associated with this risk item. */
  filePaths: string[];
  /** `true` when reachable within `maxImpactDepth` of the current diff's `changedPaths`. */
  impactedByDiff: boolean;
  /** Systematic test-generation strategies recommended to mitigate this risk. */
  recommendedStrategies: GenerationStrategy[];
  /** Concise, actionable next step tailored to the item's dominant risk drivers. */
  recommendedAction: string;
}

/**
 * Full project risk assessment report partitioned by artifact granularity and
 * accompanied by the top 20 prioritized hotspots.
 */
export interface ProjectRiskReport {
  projectId: string;
  /** Mean score of up to the top 10 highest-risk items (`0..100`). */
  overallRiskScore: number;
  overallRiskLevel: RiskLevel;
  /** Changed repository paths used to compute Knowledge Graph change impact. */
  changedPaths: string[];
  /** Total Knowledge Graph nodes inside the computed BFS impact radius. */
  impactedNodeCount: number;
  /** All scored artifacts sorted descending by risk score. */
  rankedItems: RankedRiskItem[];
  /** Scored domain features sorted descending by risk score. */
  features: RankedRiskItem[];
  /** Scored API endpoints sorted descending by risk score. */
  apis: RankedRiskItem[];
  /** Scored business entities sorted descending by risk score. */
  entities: RankedRiskItem[];
  /** Top 20 highest-risk hotspots ready for Cockpit Risk Hotspots visualization. */
  topRisks: RankedRiskItem[];
  /** ISO-8601 timestamp when the risk report was computed. */
  generatedAt: string;
}

/**
 * Optional execution knobs for {@link RiskEngine.scoreProjectRisks}.
 */
export interface RiskScoringOptions {
  /** Maximum Knowledge Graph BFS hop depth for change-impact propagation (default `3`). */
  maxImpactDepth?: number;
  /** When `true`, writes normalized `[0, 1]` feature risk scores back to `Feature.riskScore`. */
  persistFeatureScores?: boolean;
}

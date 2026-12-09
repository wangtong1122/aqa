/**
 * `@aqa/risk-engine` — Deterministic 7-factor QA risk prioritization engine.
 *
 * Ranks features, API endpoints, and business entities by combining financial/accounting
 * sensitivity, RBAC/multi-tenant exposure, Knowledge Graph diff impact radius, defect
 * history, unverified/drifted business rules, and coverage gaps.
 */
export const PACKAGE_NAME = '@aqa/risk-engine' as const;

export { RiskEngine, scoreRiskFromData, type RiskInputData } from './engine';

export type {
  ProjectRiskReport,
  RankedRiskItem,
  RiskFactorBreakdown,
  RiskItemKind,
  RiskLevel,
  RiskScoringOptions,
} from './types';

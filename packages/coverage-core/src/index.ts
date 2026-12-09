/**
 * `@aqa/coverage-core` — 14-dimension honest QA coverage engine.
 *
 * Computes deterministic, non-inflated coverage across requirements, business rules,
 * UI routes/actions, API endpoints, state machines, RBAC policies, graph-propagated
 * code modules (`API_ENDPOINT -> CONTROLLER -> SERVICE -> FILE` and `ROUTE -> PAGE -> FILE`),
 * autonomous exploration feedback, mutation scores, and historical defect regressions.
 */
export const PACKAGE_NAME = '@aqa/coverage-core' as const;

export {
  CoverageCalculator,
  computeCoverageFromData,
  type CoverageInputData,
  type ExploratoryRunCoverageSource,
} from './calculator';

export {
  COVERAGE_DIMENSION_KEYS,
  DIMENSION_LABELS_EN,
  DIMENSION_LABELS_ZH,
  getCoverageDimensionCatalog,
  type CoverageBlindSpot,
  type CoverageCalculationResult,
  type CoverageDimensionCatalogItem,
  type CoverageDimensionKey,
  type CoverageDimensions14,
  type DimensionCoverage,
  type DimensionStatus,
  type FeatureHealthEntry,
  type FeatureHealthState,
} from './types';

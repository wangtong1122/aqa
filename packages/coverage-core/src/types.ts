import type { CoverageSnapshot } from '@aqa/database';
import type { CoverageMetricKey, CoverageMetrics } from '@aqa/shared-types';

/**
 * Canonical ordered tuple of the 14 semantic QA coverage dimensions evaluated by
 * {@link CoverageCalculator}.
 *
 * Every dimension obeys the **Honest Denominator Invariant**: when zero target artifacts
 * are discovered for a dimension (`total === 0`), its percentage MUST remain `0` with
 * status `'NOT_DISCOVERED'` — never an inflated `100%`.
 */
export const COVERAGE_DIMENSION_KEYS = [
  'requirement',
  'feature',
  'page',
  'action',
  'api',
  'state',
  'stateTransition',
  'businessRule',
  'permission',
  'parameterCombination',
  'businessException',
  'codeBranch',
  'mutationScore',
  'historicalDefectRegression',
] as const;

/** Union of the 14 canonical semantic coverage dimension identifiers. */
export type CoverageDimensionKey = (typeof COVERAGE_DIMENSION_KEYS)[number];

/**
 * Canonical Chinese display labels for all 14 coverage dimensions.
 * Shared across backend APIs, report exporters, and Console Web dashboards
 * so dimension naming stays 100% consistent end-to-end.
 */
export const DIMENSION_LABELS_ZH: Record<CoverageDimensionKey, string> = {
  requirement: '需求覆盖率',
  feature: '功能特性覆盖率',
  page: 'UI 页面与路由覆盖率',
  action: 'UI 交互操作覆盖率',
  api: 'API 接口覆盖率',
  state: '业务状态覆盖率',
  stateTransition: '状态迁移覆盖率',
  businessRule: '业务规则覆盖率',
  permission: '权限与 RBAC 覆盖率',
  parameterCombination: '参数组合与边界覆盖率',
  businessException: '业务异常与错误路径覆盖率',
  codeBranch: '代码模块与变更追踪覆盖率',
  mutationScore: '业务变异测试得分',
  historicalDefectRegression: '历史缺陷回归覆盖率',
};

/**
 * Canonical English display labels for all 14 coverage dimensions.
 */
export const DIMENSION_LABELS_EN: Record<CoverageDimensionKey, string> = {
  requirement: 'Requirement Coverage',
  feature: 'Feature Coverage',
  page: 'UI Page / Route Coverage',
  action: 'UI Interaction / Action Coverage',
  api: 'API Endpoint Coverage',
  state: 'State Coverage',
  stateTransition: 'State Transition Coverage',
  businessRule: 'Business Rule Coverage',
  permission: 'Permission & RBAC Coverage',
  parameterCombination: 'Parameter Combination & Boundary Coverage',
  businessException: 'Business Exception & Error Path Coverage',
  codeBranch: 'Code Branch & Module Coverage',
  mutationScore: 'Business Mutation Score',
  historicalDefectRegression: 'Historical Defect Regression Coverage',
};

/**
 * Catalog descriptor aligning each of the 14 semantic coverage dimensions with
 * bilingual labels, its corresponding persisted {@link CoverageMetrics} column
 * (when a direct 1:1 column exists on `CoverageSnapshot`), and calculation rules.
 */
export interface CoverageDimensionCatalogItem {
  /** Stable machine-readable dimension key. */
  key: CoverageDimensionKey;
  /** Default display label (English). */
  label: string;
  /** Explicit English display label. */
  labelEn: string;
  /** Canonical Chinese display label for UI & reports. */
  labelZh: string;
  /** Corresponding persisted `CoverageSnapshot` column, or `null` if stored in `detailsJson`. */
  metricKey: CoverageMetricKey | null;
  /** Human-readable explanation of numerator, denominator, and verification evidence. */
  description: string;
}

const DIMENSION_CATALOG: readonly CoverageDimensionCatalogItem[] = [
  {
    key: 'requirement',
    label: DIMENSION_LABELS_EN.requirement,
    labelEn: DIMENSION_LABELS_EN.requirement,
    labelZh: DIMENSION_LABELS_ZH.requirement,
    metricKey: 'requirementCoverage',
    description: 'Percentage of discovered requirements verified by at least one PASSED test execution.',
  },
  {
    key: 'feature',
    label: DIMENSION_LABELS_EN.feature,
    labelEn: DIMENSION_LABELS_EN.feature,
    labelZh: DIMENSION_LABELS_ZH.feature,
    metricKey: 'entityCoverage',
    description: 'Percentage of domain features with passing execution or exploratory route verification.',
  },
  {
    key: 'page',
    label: DIMENSION_LABELS_EN.page,
    labelEn: DIMENSION_LABELS_EN.page,
    labelZh: DIMENSION_LABELS_ZH.page,
    metricKey: 'uiRouteCoverage',
    description: 'Percentage of discovered UI routes/pages verified by PASSED tests or completed autonomous exploration.',
  },
  {
    key: 'action',
    label: DIMENSION_LABELS_EN.action,
    labelEn: DIMENSION_LABELS_EN.action,
    labelZh: DIMENSION_LABELS_ZH.action,
    metricKey: 'uiInteractionCoverage',
    description: 'Percentage of discovered UI controls/actions exercised by PASSED tests or exploratory transitions.',
  },
  {
    key: 'api',
    label: DIMENSION_LABELS_EN.api,
    labelEn: DIMENSION_LABELS_EN.api,
    labelZh: DIMENSION_LABELS_ZH.api,
    metricKey: 'apiEndpointCoverage',
    description: 'Percentage of discovered API endpoints verified by a PASSED execution.',
  },
  {
    key: 'state',
    label: DIMENSION_LABELS_EN.state,
    labelEn: DIMENSION_LABELS_EN.state,
    labelZh: DIMENSION_LABELS_ZH.state,
    metricKey: null,
    description: 'Percentage of entity lifecycle states exercised by passing state-machine or workflow tests.',
  },
  {
    key: 'stateTransition',
    label: DIMENSION_LABELS_EN.stateTransition,
    labelEn: DIMENSION_LABELS_EN.stateTransition,
    labelZh: DIMENSION_LABELS_ZH.stateTransition,
    metricKey: 'stateTransitionCoverage',
    description: 'Percentage of modeled state transitions verified by passing state-transition tests.',
  },
  {
    key: 'businessRule',
    label: DIMENSION_LABELS_EN.businessRule,
    labelEn: DIMENSION_LABELS_EN.businessRule,
    labelZh: DIMENSION_LABELS_ZH.businessRule,
    metricKey: 'businessRuleCoverage',
    description: 'Percentage of discovered EXPECTED/ACTUAL business rules backed by a passing oracle assertion.',
  },
  {
    key: 'permission',
    label: DIMENSION_LABELS_EN.permission,
    labelEn: DIMENSION_LABELS_EN.permission,
    labelZh: DIMENSION_LABELS_ZH.permission,
    metricKey: 'permissionPolicyCoverage',
    description: 'Percentage of RBAC & tenant isolation policies verified by SECURITY_PERMISSION / SECURITY_ABUSE checks.',
  },
  {
    key: 'parameterCombination',
    label: DIMENSION_LABELS_EN.parameterCombination,
    labelEn: DIMENSION_LABELS_EN.parameterCombination,
    labelZh: DIMENSION_LABELS_ZH.parameterCombination,
    metricKey: 'dataBoundaryCoverage',
    description: 'Boundary, pairwise, decision-table, and property-based verification density across APIs and entities.',
  },
  {
    key: 'businessException',
    label: DIMENSION_LABELS_EN.businessException,
    labelEn: DIMENSION_LABELS_EN.businessException,
    labelZh: DIMENSION_LABELS_ZH.businessException,
    metricKey: 'errorPathCoverage',
    description: 'Negative, invalid-input, and error-status verification density across mutating APIs and rules.',
  },
  {
    key: 'codeBranch',
    label: DIMENSION_LABELS_EN.codeBranch,
    labelEn: DIMENSION_LABELS_EN.codeBranch,
    labelZh: DIMENSION_LABELS_ZH.codeBranch,
    metricKey: 'codeChangeImpactCoverage',
    description: 'Graph-propagated coverage of CONTROLLER, SERVICE, and FILE nodes linked to verified APIs, routes, or pages.',
  },
  {
    key: 'mutationScore',
    label: DIMENSION_LABELS_EN.mutationScore,
    labelEn: DIMENSION_LABELS_EN.mutationScore,
    labelZh: DIMENSION_LABELS_ZH.mutationScore,
    metricKey: 'mutationScore',
    description: 'Killed-over-effective-mutants ratio from business-semantic mutation self-evaluation.',
  },
  {
    key: 'historicalDefectRegression',
    label: DIMENSION_LABELS_EN.historicalDefectRegression,
    labelEn: DIMENSION_LABELS_EN.historicalDefectRegression,
    labelZh: DIMENSION_LABELS_ZH.historicalDefectRegression,
    metricKey: null,
    description: 'Percentage of active historical defects locked down with a PASSED permanent regression test case.',
  },
];

/**
 * Returns a fresh copy of the canonical 14-dimension coverage catalog in display order.
 *
 * Consumers (NestJS controllers, report generators, Console Web charts) should call this
 * instead of hardcoding dimension labels or metric mappings.
 */
export function getCoverageDimensionCatalog(): CoverageDimensionCatalogItem[] {
  return DIMENSION_CATALOG.map((item) => ({ ...item }));
}

/**
 * Qualitative health classification for a single coverage dimension:
 * - `COVERED`: `>= 80%` verified
 * - `PARTIAL`: `> 0%` and `< 80%` verified
 * - `BLIND_SPOT`: discovered scope exists (`total > 0`) but `0%` verified
 * - `NOT_DISCOVERED`: zero discovered scope (`total === 0`); percentage is honestly `0`
 */
export type DimensionStatus = 'COVERED' | 'PARTIAL' | 'BLIND_SPOT' | 'NOT_DISCOVERED';

/**
 * Quantitative and qualitative breakdown for a single coverage dimension.
 */
export interface DimensionCoverage {
  /** Dimension key from {@link COVERAGE_DIMENSION_KEYS}. */
  key: CoverageDimensionKey;
  /** Canonical English display label. */
  label: string;
  /** Canonical Chinese display label from {@link DIMENSION_LABELS_ZH}. */
  labelZh?: string;
  /** Number of target items with passing verification (or exploratory confirmation). */
  covered: number;
  /** Number of target items with at least one planned/authored test case (`>= covered`). */
  planned: number;
  /** Total discovered denominator for this dimension (`0` => `NOT_DISCOVERED`). */
  total: number;
  /** Honest coverage percentage clamped to `[0, 100]` rounded to 2 decimal places. */
  percentage: number;
  /** Qualitative dimension status derived from `total` and `percentage`. */
  status: DimensionStatus;
}

/** Map of all 14 semantic coverage dimensions keyed by {@link CoverageDimensionKey}. */
export type CoverageDimensions14 = Record<CoverageDimensionKey, DimensionCoverage>;

/**
 * Prioritized uncovered target or drifted rule surfaced for blind-spot remediation
 * and automated test generation (`generateForBlindSpots`).
 */
export interface CoverageBlindSpot {
  /** Stable deterministic blind-spot identifier (e.g. `bs-api-<nodeId>`). */
  id: string;
  /** Coverage dimension where the gap was detected. */
  dimension: CoverageDimensionKey;
  /** Remediation priority based on criticality, mutation risk, or rule drift. */
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';
  /** Underlying artifact kind (`Requirement`, `BusinessRule`, `API_ENDPOINT`, `ROUTE`, `Feature`, etc.). */
  entityType: string;
  /** Database identifier of the uncovered artifact. */
  entityId: string;
  /** Short human-readable summary of what is missing or drifted. */
  title: string;
  /** Diagnostic explanation distinguishing unauthored vs. unexecuted vs. drifted items. */
  reason: string;
  /** Concrete next action for engineers or the autonomous test generator. */
  recommendation: string;
}

/**
 * Aggregated health badge assigned to each discovered domain feature in the Feature Health Map:
 * - `HAS_DEFECTS`: open defects or failed executions linked to the feature
 * - `UNCONFIRMED_RULE`: drifted or unapproved business rules linked to the feature
 * - `VERIFIED`: passing verification covering at least 50% of the feature's endpoints/routes
 * - `BLIND_SPOT`: insufficient or zero passing verification
 */
export type FeatureHealthState =
  | 'VERIFIED'
  | 'BLIND_SPOT'
  | 'HAS_DEFECTS'
  | 'UNCONFIRMED_RULE';

/**
 * Per-feature health rollup linking test executions, open defects, rule trust/drift,
 * and discovered UI/API/DB surface area for Cockpit visualization.
 */
export interface FeatureHealthEntry {
  featureId: string;
  slug: string;
  name: string;
  health: FeatureHealthState;
  criticality: string;
  riskScore: number;
  coveragePercent: number;
  testCaseCount: number;
  passedExecutionCount: number;
  failedExecutionCount: number;
  openDefectCount: number;
  unconfirmedRuleCount: number;
  driftRuleCount: number;
  linkedPages: string[];
  linkedApis: string[];
  linkedTables: string[];
}

/**
 * Complete output produced by {@link CoverageCalculator.computeAndPersistSnapshot},
 * pairing the persisted Prisma `CoverageSnapshot` row with its rich 14-dimension breakdown,
 * prioritized blind spots, and Feature Health Map.
 */
export interface CoverageCalculationResult {
  snapshot: CoverageSnapshot;
  metrics: CoverageMetrics;
  dimensions: CoverageDimensions14;
  overallScore: number;
  blindSpots: CoverageBlindSpot[];
  featureHealthMap: Record<string, FeatureHealthEntry>;
}

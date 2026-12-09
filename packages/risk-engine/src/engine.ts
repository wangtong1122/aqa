/**
 * @module @aqa/risk-engine/engine
 *
 * Deterministic 7-factor risk scoring engine ranking Features, API Endpoints, and
 * Business Entities for QA prioritization and Cockpit Risk Hotspots (`GET /projects/:id/risks`).
 *
 * Scoring architecture:
 * - Weighted sum of 7 normalized `[0, 1]` factors (`financialSensitivity`, `rbacSensitivity`,
 *   `changeImpact` via Knowledge Graph BFS depth decay, `defectHistory`, `unverifiedRules`,
 *   `driftPenalty`, `coverageGap`).
 * - Compounding synergy boosts when multiple high-severity signals co-occur (e.g. financial
 *   code touched in a recent Git diff, or RBAC endpoints with active defect history).
 * - Tailored `recommendedStrategies` and human-readable `recommendedAction` directives.
 */
import {
  prisma,
  type BusinessEntity,
  type BusinessRule,
  type Defect,
  type Feature,
  type KnowledgeNode,
  type PermissionPolicy,
  type PrismaClient,
  type TestCase,
  type TestExecution,
} from '@aqa/database';
import { KnowledgeGraphService, type ImpactRadiusResult } from '@aqa/knowledge-graph';
import type { GenerationStrategy } from '@aqa/shared-types';
import type {
  ProjectRiskReport,
  RankedRiskItem,
  RiskFactorBreakdown,
  RiskItemKind,
  RiskLevel,
  RiskScoringOptions,
} from './types';

/**
 * Bilingual domain lexicon used to detect monetary, ledger, pricing, and accounting
 * sensitivity across features, APIs, and database tables.
 */
const FINANCIAL_KEYWORDS = [
  'revenue',
  'cost',
  'caliber',
  'rate',
  'labor',
  'payment',
  'refund',
  'invoice',
  'billing',
  'contract',
  'budget',
  'kpi',
  'finance',
  'finops',
  'ledger',
  'dispute',
  'profit',
  'margin',
  'salary',
  'tax',
  'settlement',
  'expense',
  'amount',
  'price',
  'quota',
  '收入',
  '成本',
  '利润',
  '核算',
  '口径',
  '财务',
  '合同',
  '单价',
  '预算',
  '分摊',
  '核减',
  '毛利',
  '异议',
  '台账',
];

/**
 * Bilingual security lexicon capturing authentication, RBAC guards, multi-tenant
 * isolation boundaries, export/delete operations, and AI safe-view exposure.
 */
const RBAC_SECURITY_KEYWORDS = [
  'auth',
  'login',
  'rbac',
  'role',
  'permission',
  'admin',
  'tenant',
  'company',
  'export',
  'import',
  'delete',
  'token',
  'secret',
  'audit',
  'sql',
  'proxy',
  'requirepermission',
  'luireadtool',
  'v_ai_',
  'mask',
  'raw',
  '权限',
  '角色',
  '隔离',
  '多租户',
  '导出',
  '脱敏',
  '安全视图',
  '删除',
  '审计',
];

/**
 * Linear base weights for the 7 risk dimensions (sum === 1.00).
 * Financial and RBAC sensitivity carry the highest static priors, while change impact
 * and defect history dynamically elevate hot areas during active iterations.
 */
const WEIGHTS = {
  financialSensitivity: 0.24,
  rbacSensitivity: 0.2,
  changeImpact: 0.2,
  defectHistory: 0.16,
  unverifiedRules: 0.1,
  driftPenalty: 0.06,
  coverageGap: 0.04,
} as const;

/**
 * Pure in-memory data bundle consumed by {@link scoreRiskFromData}.
 * Separating data loading from scoring enables deterministic, DB-free unit testing.
 */
export interface RiskInputData {
  projectId: string;
  changedPaths: string[];
  features: Feature[];
  entities: BusinessEntity[];
  rules: BusinessRule[];
  permissionPolicies: PermissionPolicy[];
  knowledgeNodes: KnowledgeNode[];
  defects: Defect[];
  testCases: TestCase[];
  executions: TestExecution[];
  impactRadius: ImpactRadiusResult | null;
}

/** Clamps a finite numeric signal to `[0, 1]` rounded to 4 decimal places. */
function clamp01(val: number): number {
  if (!Number.isFinite(val)) return 0;
  return Number(Math.max(0, Math.min(1, val)).toFixed(4));
}

/** Maps a `0..100` composite risk score into its canonical {@link RiskLevel} tier. */
function toRiskLevel(score: number): RiskLevel {
  if (score >= 75) return 'CRITICAL';
  if (score >= 50) return 'HIGH';
  if (score >= 25) return 'MEDIUM';
  return 'LOW';
}

/**
 * Computes a saturating step-function score (`0 -> 0.55 -> 0.80 -> 1.00`) based on
 * how many distinct domain keywords appear in the target's searchable metadata.
 */
function keywordScore(text: string, keywords: readonly string[]): number {
  const lower = text.toLowerCase();
  let hits = 0;
  for (const kw of keywords) {
    if (lower.includes(kw)) {
      hits += 1;
    }
  }
  if (hits === 0) return 0;
  if (hits === 1) return 0.55;
  if (hits === 2) return 0.8;
  return 1.0;
}

/** Safely narrows an unknown JSON value into a string array. */
function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === 'string');
}

/** Serializes an arbitrary JSON payload into a searchable text string without throwing. */
function safeJsonText(value: unknown): string {
  if (!value) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value);
  } catch {
    return '';
  }
}

/**
 * Aggregates historical and active defects into a `[0, 1]` risk factor.
 * Open defects carry full severity weight; fixed defects still contribute a 45%
 * regression-proneness prior, while `FALSE_POSITIVE` and `DUPLICATE` rows are ignored.
 */
function computeDefectScore(matchingDefects: Defect[]): number {
  let acc = 0;
  for (const defect of matchingDefects) {
    if (defect.status === 'FALSE_POSITIVE' || defect.status === 'DUPLICATE') continue;
    const isOpen = defect.status !== 'FIXED' && defect.status !== 'WONT_FIX';
    const openMultiplier = isOpen ? 1.0 : 0.45;
    switch (defect.severity) {
      case 'CRITICAL':
        acc += 0.5 * openMultiplier;
        break;
      case 'HIGH':
        acc += 0.35 * openMultiplier;
        break;
      case 'MEDIUM':
        acc += 0.18 * openMultiplier;
        break;
      default:
        acc += 0.08 * openMultiplier;
        break;
    }
  }
  return clamp01(acc);
}

/**
 * Maps dominant risk factors to systematic test-generation strategies from the
 * 9-strategy platform taxonomy.
 */
function recommendStrategies(factors: RiskFactorBreakdown, isWriteOp: boolean): GenerationStrategy[] {
  const strategies = new Set<GenerationStrategy>();
  if (factors.financialSensitivity >= 0.5) {
    strategies.add('EQUIVALENCE_BOUNDARY');
    strategies.add('PROPERTY_BASED');
    strategies.add('DECISION_TABLE');
  }
  if (factors.rbacSensitivity >= 0.5) {
    strategies.add('SECURITY_ABUSE');
  }
  if (isWriteOp) {
    strategies.add('STATE_TRANSITION');
    strategies.add('CONCURRENCY_CHAOS');
  }
  if (factors.driftPenalty > 0 || factors.unverifiedRules > 0.3) {
    strategies.add('CONTRACT_SCHEMA');
  }
  if (strategies.size === 0) {
    strategies.add('WORKFLOW_JOURNEY');
  }
  return Array.from(strategies);
}

/**
 * Produces a concise, actionable remediation directive tailored to an artifact's
 * strongest risk drivers for display in Cockpit Risk Hotspots and QA reports.
 */
function buildRecommendedAction(
  kind: RiskItemKind,
  name: string,
  factors: RiskFactorBreakdown,
  strategies: GenerationStrategy[],
  isWriteOp: boolean,
): string {
  if (factors.driftPenalty > 0) {
    return `Resolve Expected-vs-Actual rule drift on "${name}", approve the authoritative specification, and lock a CONTRACT_SCHEMA regression check.`;
  }
  if (factors.defectHistory >= 0.3) {
    return `Prioritize regression re-verification and homologous defect scanning for "${name}" (${strategies.slice(0, 2).join(', ')}).`;
  }
  if (factors.financialSensitivity >= 0.5 && factors.changeImpact >= 0.5) {
    return `Run P0 financial boundary, decision-table, and accounting invariant checks on diff-impacted ${kind.toLowerCase()} "${name}".`;
  }
  if (factors.rbacSensitivity >= 0.5) {
    return `Execute cross-role RBAC & multi-tenant isolation SECURITY_ABUSE tests for "${name}".`;
  }
  if (factors.changeImpact >= 0.5) {
    return `Execute change-impact regression tests targeting "${name}" and its directly linked endpoints.`;
  }
  if (factors.financialSensitivity >= 0.5) {
    return `Add P0 EQUIVALENCE_BOUNDARY and PROPERTY_BASED accounting invariants covering "${name}".`;
  }
  if (isWriteOp && factors.coverageGap >= 0.8) {
    return `Generate STATE_TRANSITION and CONCURRENCY_CHAOS tests to close coverage gap on mutating ${kind.toLowerCase()} "${name}".`;
  }
  if (factors.unverifiedRules >= 0.5) {
    return `Review and approve pending business rules for "${name}", then add executable oracle assertions.`;
  }
  return `Generate ${strategies.slice(0, 2).join(' & ')} tests to raise verified coverage on "${name}".`;
}

/**
 * Combines the 7 normalized risk factors with compounding synergy boosts (e.g.
 * financial code touched in a diff, or RBAC surface with active defects) into a
 * final {@link RankedRiskItem}.
 */
function finalizeItem(
  base: Omit<
    RankedRiskItem,
    | 'entityType'
    | 'score'
    | 'riskScore'
    | 'level'
    | 'riskLevel'
    | 'reasons'
    | 'recommendedStrategies'
    | 'recommendedAction'
  >,
  isWriteOp: boolean,
  extraReasons: string[],
): RankedRiskItem {
  const f = base.factors;
  const raw =
    f.financialSensitivity * WEIGHTS.financialSensitivity +
    f.rbacSensitivity * WEIGHTS.rbacSensitivity +
    f.changeImpact * WEIGHTS.changeImpact +
    f.defectHistory * WEIGHTS.defectHistory +
    f.unverifiedRules * WEIGHTS.unverifiedRules +
    f.driftPenalty * WEIGHTS.driftPenalty +
    f.coverageGap * WEIGHTS.coverageGap;

  // Synergy boosts: compounding risks are materially more dangerous than linear sums
  let boost = 0;
  if (f.financialSensitivity >= 0.5 && f.changeImpact >= 0.5) boost += 0.12;
  if (f.rbacSensitivity >= 0.5 && f.defectHistory >= 0.3) boost += 0.1;
  if (f.driftPenalty >= 0.5) boost += 0.08;

  const score = Number((Math.min(1, raw + boost) * 100).toFixed(2));
  const level = toRiskLevel(score);
  const reasons = [...extraReasons];

  if (f.financialSensitivity >= 0.5) {
    reasons.push('High financial/accounting calculation sensitivity');
  }
  if (f.rbacSensitivity >= 0.5) {
    reasons.push('RBAC, multi-tenant isolation, or privileged operation sensitivity');
  }
  if (f.changeImpact >= 0.75) {
    reasons.push('Directly impacted by recent code changes');
  } else if (f.changeImpact > 0) {
    reasons.push('Transitively impacted via Knowledge Graph dependencies');
  }
  if (f.defectHistory >= 0.3) {
    reasons.push('Active or recurring defect history');
  }
  if (f.driftPenalty > 0) {
    reasons.push('Expected-vs-Actual business rule drift detected');
  }
  if (f.unverifiedRules >= 0.5) {
    reasons.push('Contains unapproved or unverified business rules');
  }
  if (f.coverageGap >= 0.8) {
    reasons.push('No passing verification coverage recorded yet');
  }

  const strategies = recommendStrategies(f, isWriteOp);
  const recommendedAction = buildRecommendedAction(base.kind, base.name, f, strategies, isWriteOp);

  return {
    ...base,
    entityType: base.kind,
    score,
    riskScore: score,
    level,
    riskLevel: level,
    reasons,
    recommendedStrategies: strategies,
    recommendedAction,
  };
}

/**
 * Pure deterministic risk ranker across Features, API Endpoints, and Business Entities.
 *
 * Uses Knowledge Graph BFS impact depth (`depth 0 -> 1.0`, `depth 1 -> 0.75`,
 * `depth 2 -> 0.50`, `depth >= 3 -> 0.25`) together with domain heuristics, defect
 * severity history, rule drift status, and passing execution density.
 */
export function scoreRiskFromData(input: RiskInputData): ProjectRiskReport {
  const depthByNodeId = new Map<string, number>();
  const depthByKey = new Map<string, number>();
  if (input.impactRadius) {
    for (const entry of input.impactRadius.impactedNodes) {
      depthByNodeId.set(entry.node.id, entry.depth);
      depthByKey.set(entry.node.key.toLowerCase(), entry.depth);
    }
  }

  // Exponential-style hop decay from changed source files across the Knowledge Graph
  const impactScoreForDepth = (depth: number | undefined): number => {
    if (depth === undefined) return 0;
    if (depth === 0) return 1.0;
    if (depth === 1) return 0.75;
    if (depth === 2) return 0.5;
    return 0.25;
  };

  // Pre-index passing test cases so each artifact's coverageGap decays as more tests pass
  const passedTestCaseIds = new Set(
    input.executions.filter((e) => e.verdict === 'PASSED').map((e) => e.testCaseId),
  );
  const passedCaseCorpora = input.testCases
    .filter((tc) => passedTestCaseIds.has(tc.id))
    .map((tc) => ({
      featureId: tc.featureId,
      corpus: `${tc.code} ${tc.name} ${tc.dslYaml} ${safeJsonText(tc.rulesJson)}`.toLowerCase(),
    }));

  // 1. Score Domain Features
  // Evaluates each feature's financial/RBAC exposure, closest BFS diff depth across
  // its linked endpoints, active defect weight, rule drift ratio, and passing test density.
  const featureItems: RankedRiskItem[] = input.features.map((feature) => {
    const routes = asStringArray(feature.routesJson);
    const endpoints = asStringArray(feature.endpointsJson);
    const searchText = `${feature.name} ${feature.slug} ${feature.description ?? ''} ${routes.join(' ')} ${endpoints.join(' ')}`;
    const slugLower = feature.slug.toLowerCase();

    // Link rules, defects, and RBAC policies via feature slug or normalized endpoint path
    const matchedRules = input.rules.filter((r) => {
      const text = `${r.code} ${r.name} ${r.description ?? ''} ${safeJsonText(r.metadataJson)}`.toLowerCase();
      return (
        text.includes(slugLower) ||
        endpoints.some((ep) => text.includes(ep.replace(/^[A-Z]+:/, '').toLowerCase()))
      );
    });

    const unverifiedCount = matchedRules.filter(
      (r) => r.approvalStatus !== 'APPROVED' || r.trustLevel === 'PENDING_CONFIRMATION',
    ).length;
    const driftCount = matchedRules.filter((r) => r.driftStatus !== 'IN_SYNC').length;

    const matchedDefects = input.defects.filter((d) => {
      const text = `${d.title} ${d.description ?? ''} ${safeJsonText(d.apiTraceJson)} ${safeJsonText(d.suspectedCodeJson)}`.toLowerCase();
      return (
        text.includes(slugLower) ||
        endpoints.some((ep) => text.includes(ep.replace(/^[A-Z]+:/, '').toLowerCase()))
      );
    });

    const matchedPolicies = input.permissionPolicies.filter((p) => {
      const text = `${p.name} ${p.resource} ${p.role}`.toLowerCase();
      return text.includes(slugLower) || endpoints.some((ep) => text.includes(ep.toLowerCase()));
    });

    // Determine shortest Knowledge Graph hop distance from modified files to this feature
    const relatedNodes = input.knowledgeNodes.filter(
      (n) =>
        (n.nodeType === 'FEATURE' && n.key.toLowerCase() === slugLower) ||
        endpoints.some((ep) => n.key.toLowerCase() === ep.toLowerCase()),
    );
    let minDepth: number | undefined = depthByKey.get(slugLower);
    const filePaths = new Set<string>();
    for (const node of relatedNodes) {
      if (node.filePath) filePaths.add(node.filePath);
      const d = depthByNodeId.get(node.id);
      if (d !== undefined && (minDepth === undefined || d < minDepth)) {
        minDepth = d;
      }
    }

    // Coverage gap starts at 1.0 (unverified) and decays smoothly as `1 / (1 + passedMatches)`
    const passedMatches = passedCaseCorpora.filter(
      (c) =>
        c.featureId === feature.id ||
        c.corpus.includes(slugLower) ||
        endpoints.some((ep) => c.corpus.includes(ep.replace(/^[A-Z]+:/, '').toLowerCase())),
    ).length;

    // P0 features receive a 0.65 financial/business floor; mutating endpoints boost RBAC risk
    const isWriteOp = endpoints.some((ep) => /^(POST|PUT|PATCH|DELETE):/i.test(ep));
    const finScore = Math.max(
      keywordScore(searchText, FINANCIAL_KEYWORDS),
      feature.criticality === 'P0' ? 0.65 : 0,
    );
    const rbacScore = clamp01(
      keywordScore(searchText, RBAC_SECURITY_KEYWORDS) +
        (matchedPolicies.length > 0 ? 0.25 : 0) +
        (isWriteOp ? 0.15 : 0),
    );
    const changeImpact = impactScoreForDepth(minDepth);
    const defectHistory = computeDefectScore(matchedDefects);
    const unverifiedRules =
      matchedRules.length > 0 ? clamp01(unverifiedCount / matchedRules.length) : 0.25;
    const driftPenalty = matchedRules.length > 0 ? clamp01(driftCount / matchedRules.length) : 0;
    const coverageGap = passedMatches === 0 ? 1.0 : clamp01(1 / (1 + passedMatches));

    return finalizeItem(
      {
        id: feature.id,
        kind: 'FEATURE',
        name: feature.name,
        key: feature.slug,
        factors: {
          financialSensitivity: finScore,
          rbacSensitivity: rbacScore,
          changeImpact,
          defectHistory,
          unverifiedRules,
          driftPenalty,
          coverageGap,
        },
        filePaths: Array.from(filePaths),
        impactedByDiff: changeImpact > 0,
      },
      isWriteOp,
      feature.criticality === 'P0' ? ['Marked P0 business-critical feature'] : [],
    );
  });

  // 2. Score Discovered API Endpoints
  // Mutating HTTP verbs (POST/PUT/PATCH/DELETE), explicit RBAC annotations, and `@LuiReadTool`
  // AI read-tool surfaces receive elevated RBAC & unverified-rule priors.
  const apiNodes = input.knowledgeNodes.filter((n) => n.nodeType === 'API_ENDPOINT');
  const apiItems: RankedRiskItem[] = apiNodes.map((api) => {
    const props =
      api.propertiesJson && typeof api.propertiesJson === 'object' && !Array.isArray(api.propertiesJson)
        ? (api.propertiesJson as Record<string, unknown>)
        : {};
    const method =
      typeof props.httpMethod === 'string'
        ? props.httpMethod.toUpperCase()
        : api.key.split(':')[0] ?? 'GET';
    const routePath = typeof props.path === 'string' ? props.path : api.key.replace(/^[A-Z]+:/, '');
    const permissions = asStringArray(props.permissions);
    const isLuiReadTool = Boolean(props.luiReadTool);
    const isWriteOp = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method);
    const searchText = `${api.key} ${api.label} ${api.summary ?? ''} ${routePath} ${permissions.join(' ')}`;
    const pathLower = routePath.toLowerCase();

    const matchedDefects = input.defects.filter((d) =>
      `${d.title} ${safeJsonText(d.apiTraceJson)}`.toLowerCase().includes(pathLower),
    );
    const matchedRules = input.rules.filter((r) =>
      `${r.name} ${r.description ?? ''} ${safeJsonText(r.metadataJson)}`.toLowerCase().includes(pathLower),
    );
    const driftCount = matchedRules.filter((r) => r.driftStatus !== 'IN_SYNC').length;
    const unverifiedCount = matchedRules.filter((r) => r.approvalStatus !== 'APPROVED').length;
    const passedMatches = passedCaseCorpora.filter((c) => c.corpus.includes(pathLower)).length;

    const finScore = keywordScore(searchText, FINANCIAL_KEYWORDS);
    const rbacScore = clamp01(
      keywordScore(searchText, RBAC_SECURITY_KEYWORDS) +
        (permissions.length > 0 ? 0.3 : 0) +
        (isLuiReadTool ? 0.25 : 0) +
        (isWriteOp ? 0.2 : 0),
    );
    const changeImpact = impactScoreForDepth(depthByNodeId.get(api.id));
    const defectHistory = computeDefectScore(matchedDefects);
    const unverifiedRules =
      matchedRules.length > 0 ? clamp01(unverifiedCount / matchedRules.length) : isWriteOp ? 0.35 : 0.15;
    const driftPenalty = matchedRules.length > 0 ? clamp01(driftCount / matchedRules.length) : 0;
    const coverageGap = passedMatches === 0 ? 1.0 : clamp01(1 / (1 + passedMatches));

    const extraReasons: string[] = [];
    if (isWriteOp) extraReasons.push(`Mutating ${method} endpoint`);
    if (isLuiReadTool) extraReasons.push('Exposed as controlled AI read tool');

    return finalizeItem(
      {
        id: api.id,
        kind: 'API_ENDPOINT',
        name: api.label,
        key: api.key,
        factors: {
          financialSensitivity: finScore,
          rbacSensitivity: rbacScore,
          changeImpact,
          defectHistory,
          unverifiedRules,
          driftPenalty,
          coverageGap,
        },
        filePaths: api.filePath ? [api.filePath] : [],
        impactedByDiff: changeImpact > 0,
      },
      isWriteOp,
      extraReasons,
    );
  });

  // 3. Score Business Entities (SQL Tables, AI Views, Prisma Models)
  // Treats entities as stateful write surfaces (`isWriteOp = true`) so state-transition
  // and concurrency strategies are recommended when financial or tenant invariants exist.
  const entityItems: RankedRiskItem[] = input.entities.map((entity) => {
    const nameLower = entity.name.toLowerCase();
    const searchText = `${entity.name} ${entity.description ?? ''} ${safeJsonText(entity.schemaJson)} ${safeJsonText(entity.invariantsJson)}`;
    const matchedRules = input.rules.filter(
      (r) =>
        r.entityId === entity.id ||
        `${r.name} ${r.description ?? ''}`.toLowerCase().includes(nameLower),
    );
    const matchedDefects = input.defects.filter((d) =>
      `${d.title} ${safeJsonText(d.dbDiffJson)}`.toLowerCase().includes(nameLower),
    );
    const matchedNodes = input.knowledgeNodes.filter(
      (n) =>
        (n.nodeType === 'TABLE' || n.nodeType === 'VIEW' || n.nodeType === 'ENTITY') &&
        n.key.toLowerCase() === nameLower,
    );

    let minDepth: number | undefined;
    const filePaths = new Set<string>();
    for (const node of matchedNodes) {
      if (node.filePath) filePaths.add(node.filePath);
      const d = depthByNodeId.get(node.id);
      if (d !== undefined && (minDepth === undefined || d < minDepth)) {
        minDepth = d;
      }
    }

    const passedMatches = passedCaseCorpora.filter((c) => c.corpus.includes(nameLower)).length;
    const driftCount = matchedRules.filter((r) => r.driftStatus !== 'IN_SYNC').length;
    const unverifiedCount = matchedRules.filter((r) => r.approvalStatus !== 'APPROVED').length;

    const finScore = keywordScore(searchText, FINANCIAL_KEYWORDS);
    const rbacScore = keywordScore(searchText, RBAC_SECURITY_KEYWORDS);
    const changeImpact = impactScoreForDepth(minDepth);
    const defectHistory = computeDefectScore(matchedDefects);
    const unverifiedRules =
      matchedRules.length > 0 ? clamp01(unverifiedCount / matchedRules.length) : 0.2;
    const driftPenalty = matchedRules.length > 0 ? clamp01(driftCount / matchedRules.length) : 0;
    const coverageGap = passedMatches === 0 ? 1.0 : clamp01(1 / (1 + passedMatches));

    return finalizeItem(
      {
        id: entity.id,
        kind: 'BUSINESS_ENTITY',
        name: entity.name,
        key: entity.name,
        factors: {
          financialSensitivity: finScore,
          rbacSensitivity: rbacScore,
          changeImpact,
          defectHistory,
          unverifiedRules,
          driftPenalty,
          coverageGap,
        },
        filePaths: Array.from(filePaths),
        impactedByDiff: changeImpact > 0,
      },
      true,
      [],
    );
  });

  // Deterministic tie-breaking by descending score, then lexicographical key
  const byScoreDesc = (a: RankedRiskItem, b: RankedRiskItem): number =>
    b.score - a.score || a.key.localeCompare(b.key);

  featureItems.sort(byScoreDesc);
  apiItems.sort(byScoreDesc);
  entityItems.sort(byScoreDesc);

  const rankedItems = [...featureItems, ...apiItems, ...entityItems].sort(byScoreDesc);
  const topRisks = rankedItems.slice(0, 20);
  // Overall project risk averages the top 10 hotspots so large low-risk catalogs don't dilute critical spikes
  const overallRiskScore =
    topRisks.length > 0
      ? Number(
          (
            topRisks.slice(0, 10).reduce((acc, item) => acc + item.score, 0) /
            Math.min(10, topRisks.length)
          ).toFixed(2),
        )
      : 0;

  return {
    projectId: input.projectId,
    overallRiskScore,
    overallRiskLevel: toRiskLevel(overallRiskScore),
    changedPaths: input.changedPaths,
    impactedNodeCount: input.impactRadius?.nodes.length ?? 0,
    rankedItems,
    features: featureItems,
    apis: apiItems,
    entities: entityItems,
    topRisks,
    generatedAt: new Date().toISOString(),
  };
}

/**
 * Database-backed facade for scoring project risk hotspots and optionally persisting
 * normalized feature risk scores back to PostgreSQL.
 */
export class RiskEngine {
  constructor(
    private readonly db: PrismaClient = prisma,
    private readonly graphService: KnowledgeGraphService = new KnowledgeGraphService(db),
  ) {}

  /**
   * Loads project models, Knowledge Graph impact radius, defects, and execution history,
   * then computes a ranked {@link ProjectRiskReport} ready for `GET /api/v1/projects/:id/risks`.
   */
  async scoreProjectRisks(
    projectId: string,
    changedPaths: string[] = [],
    options: RiskScoringOptions = {},
  ): Promise<ProjectRiskReport> {
    const [
      features,
      entities,
      rules,
      permissionPolicies,
      knowledgeNodes,
      defects,
      testCases,
      executions,
      impactRadius,
    ] = await Promise.all([
      this.db.feature.findMany({ where: { projectId } }),
      this.db.businessEntity.findMany({ where: { projectId } }),
      this.db.businessRule.findMany({ where: { projectId } }),
      this.db.permissionPolicy.findMany({ where: { projectId } }),
      this.db.knowledgeNode.findMany({ where: { projectId } }),
      this.db.defect.findMany({ where: { projectId } }),
      this.db.testCase.findMany({ where: { projectId } }),
      this.db.testExecution.findMany({ where: { testRun: { projectId } } }),
      changedPaths.length > 0
        ? this.graphService.findImpactRadius(projectId, changedPaths, options.maxImpactDepth ?? 3)
        : Promise.resolve(null),
    ]);

    const report = scoreRiskFromData({
      projectId,
      changedPaths,
      features,
      entities,
      rules,
      permissionPolicies,
      knowledgeNodes,
      defects,
      testCases,
      executions,
      impactRadius,
    });

    // Optional write-back: normalize 0..100 score onto 0..1 scale stored on `Feature.riskScore`
    // so downstream coverage health maps and test generators share live risk rankings.
    if (options.persistFeatureScores && report.features.length > 0) {
      await Promise.all(
        report.features.map((item) =>
          this.db.feature.update({
            where: { id: item.id },
            data: { riskScore: Number((item.score / 100).toFixed(4)) },
          }),
        ),
      );
    }

    return report;
  }
}

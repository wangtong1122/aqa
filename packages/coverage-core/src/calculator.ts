/**
 * @module @aqa/coverage-core/calculator
 *
 * Implements the 14-dimension honest QA coverage engine and PostgreSQL snapshot
 * persistence facade.
 *
 * Key architectural invariants:
 * 1. **Honest Denominator Rule**: Dimensions with zero discovered artifacts (`total === 0`)
 *    always report `0%` and `'NOT_DISCOVERED'` — never an inflated `100%`.
 * 2. **Graph-Propagated Code Coverage**: Verified `API_ENDPOINT`, `ROUTE`, and `PAGE`
 *    vertices honestly propagate credit along `KnowledgeEdge` chains
 *    (`API_ENDPOINT -> CONTROLLER -> SERVICE -> FILE` and `ROUTE -> PAGE -> FILE`),
 *    leaving every unverified sibling controller/service/file at `0%`.
 * 3. **Shared Exploration Coverage Map (§3.4)**: Completed `EXPLORATORY` `TestRun`
 *    `summaryJson.states` and `summaryJson.transitions` directly credit discovered UI
 *    routes (`page`), clicked UI controls (`action`), feature route coverage, and linked
 *    Vue component files (`codeBranch`).
 */
import {
  prisma,
  type BusinessEntity,
  type BusinessRule,
  type CoverageSnapshot,
  type Defect,
  type Feature,
  type KnowledgeEdge,
  type KnowledgeNode,
  type MutationRun,
  type PermissionPolicy,
  type Prisma,
  type PrismaClient,
  type ProjectVersion,
  type Requirement,
  type StateMachine,
  type StepExecution,
  type TestAssertion,
  type TestCase,
  type TestExecution,
  type TestRun,
} from '@aqa/database';
import { COVERAGE_METRIC_KEYS, type CoverageMetrics } from '@aqa/shared-types';
import {
  DIMENSION_LABELS_EN,
  DIMENSION_LABELS_ZH,
  type CoverageBlindSpot,
  type CoverageCalculationResult,
  type CoverageDimensionKey,
  type CoverageDimensions14,
  type DimensionCoverage,
  type FeatureHealthEntry,
  type FeatureHealthState,
} from './types';

/**
 * Minimal slice of an `EXPLORATORY` {@link TestRun} record needed to feed autonomous
 * browser exploration state/transition discoveries back into the shared 14-dimension
 * coverage map (§3.4 shared coverage feedback loop).
 */
export type ExploratoryRunCoverageSource = Pick<
  TestRun,
  'id' | 'mode' | 'status' | 'summaryJson'
>;

/**
 * Complete in-memory input bundle required by the pure {@link computeCoverageFromData}
 * function. Passing all Prisma records explicitly enables deterministic unit testing
 * without database side effects.
 */
export interface CoverageInputData {
  projectId: string;
  testRunId?: string | null;
  projectVersion?: ProjectVersion | null;
  requirements: Requirement[];
  features: Feature[];
  knowledgeNodes: KnowledgeNode[];
  /**
   * Optional Knowledge Graph edges enabling honest graph-propagated code coverage along
   * `API_ENDPOINT -> CONTROLLER -> SERVICE -> FILE` and `ROUTE -> PAGE -> FILE`.
   */
  knowledgeEdges?: KnowledgeEdge[];
  entities: BusinessEntity[];
  rules: BusinessRule[];
  stateMachines: StateMachine[];
  permissionPolicies: PermissionPolicy[];
  testCases: Array<TestCase & { assertions: TestAssertion[] }>;
  executions: Array<TestExecution & { stepExecutions: StepExecution[] }>;
  defects: Defect[];
  mutationRun: MutationRun | null;
  /**
   * Optional completed `EXPLORATORY` runs whose `summaryJson.states` and
   * `summaryJson.transitions` feed visited UI routes and clicked controls back
   * into `page`, `action`, feature route, and graph-traced `codeBranch` coverage.
   */
  exploratoryRuns?: ExploratoryRunCoverageSource[];
}

/** Defect statuses considered resolved or closed for feature-health alerting. */
const CLOSED_DEFECT_STATUSES = new Set([
  'FIXED',
  'WONT_FIX',
  'FALSE_POSITIVE',
  'DUPLICATE',
]);

/** Defect statuses excluded from the historical defect regression denominator. */
const IGNORED_DEFECT_STATUSES = new Set(['FALSE_POSITIVE', 'DUPLICATE']);

/** Clamps any finite percentage to `[0, 100]` rounded to two decimal places. */
function round2(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Number(Math.max(0, Math.min(100, value)).toFixed(2));
}

/**
 * Constructs a single {@link DimensionCoverage} entry while enforcing the platform's
 * **Honest Denominator Rule**: undiscovered dimensions (`total === 0`) always report
 * `0%` and `'NOT_DISCOVERED'` instead of artificially inflating the score to `100%`.
 */
function makeDimension(
  key: CoverageDimensionKey,
  label: string,
  covered: number,
  total: number,
  planned = covered,
): DimensionCoverage {
  const safeTotal = Math.max(0, total);
  const safeCovered = Math.min(Math.max(0, covered), safeTotal);
  const safePlanned = Math.min(Math.max(safeCovered, planned), safeTotal);
  // Honesty rule: never count unknown/undiscovered scope as covered!
  const percentage = safeTotal > 0 ? round2((safeCovered / safeTotal) * 100) : 0;

  let status: DimensionCoverage['status'];
  if (safeTotal === 0) {
    status = 'NOT_DISCOVERED';
  } else if (percentage >= 80) {
    status = 'COVERED';
  } else if (percentage > 0) {
    status = 'PARTIAL';
  } else {
    status = 'BLIND_SPOT';
  }

  return {
    key,
    label,
    labelZh: DIMENSION_LABELS_ZH[key],
    covered: safeCovered,
    planned: safePlanned,
    total: safeTotal,
    percentage,
    status,
  };
}

/** Safely narrows an arbitrary Prisma `JsonValue` into a non-empty string array. */
function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0);
}

/** Safely narrows an arbitrary Prisma `JsonValue` into a plain key-value record. */
function asRecord(value: unknown): Record<string, unknown> {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return {};
}

/**
 * Normalizes API endpoints and SPA UI routes into a canonical lowercase path for
 * reliable cross-artifact matching.
 *
 * Key normalizations:
 * 1. Strips leading HTTP method prefixes (`GET:/api/...` -> `/api/...`) and origins.
 * 2. Unwraps Vue/Element-Plus hash-SPA routes (`/#/projectpilot/report?t=1` -> `/projectpilot/report`)
 *    so exploratory browser URLs match Vue Router route declarations cleanly.
 * 3. Collapses `{id}` and `:id` parameter templates into `:param` and removes trailing slashes.
 */
function normalizeEndpointPath(raw: string): string {
  let trimmed = raw
    .trim()
    .replace(/^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|ALL):/i, '')
    .replace(/^https?:\/\/[^/]+/i, '');

  // Unwrap hash-mode SPA routes (e.g. "/#/projectpilot/report?tab=1" -> "/projectpilot/report")
  const hashRouteIdx = trimmed.indexOf('#/');
  if (hashRouteIdx >= 0) {
    trimmed = trimmed.slice(hashRouteIdx + 1);
  } else {
    const hashIdx = trimmed.indexOf('#');
    if (hashIdx >= 0) {
      trimmed = trimmed.slice(0, hashIdx);
    }
  }

  const withoutQuery = trimmed.split('?')[0] ?? '';
  const normalized = withoutQuery
    .replace(/\{[^}]+\}/g, ':param')
    .replace(/:[a-zA-Z0-9_]+/g, ':param')
    .replace(/\/+/g, '/')
    .replace(/\/$/, '')
    .toLowerCase();

  if (!normalized && withoutQuery.startsWith('/')) {
    return '/';
  }
  return normalized;
}

/** Normalizes repository-relative file paths for OS-independent diff matching. */
function normalizeFilePath(raw: string): string {
  return raw
    .trim()
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/^\/+/, '')
    .toLowerCase();
}

/** Checks whether two normalized repository file paths refer to the same file. */
function filePathsMatch(a: string | null | undefined, b: string | null | undefined): boolean {
  if (!a || !b) return false;
  const normA = normalizeFilePath(a);
  const normB = normalizeFilePath(b);
  if (!normA || !normB) return false;
  return normA === normB || normA.endsWith(`/${normB}`) || normB.endsWith(`/${normA}`);
}

/** Serializes arbitrary JSON/primitive values into a searchable text corpus. */
function extractTextCorpus(value: unknown): string {
  if (typeof value === 'string') return value;
  if (value === null || value === undefined) return '';
  try {
    return JSON.stringify(value);
  } catch {
    return '';
  }
}

interface StateEntry {
  name: string;
}

interface TransitionEntry {
  key: string;
  from: string;
  to: string;
  event?: string;
}

/** Parses modeled lifecycle state names from a Prisma {@link StateMachine} row. */
function parseStates(sm: StateMachine): StateEntry[] {
  const raw = sm.statesJson;
  const states: StateEntry[] = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (typeof item === 'string') {
        states.push({ name: item });
      } else if (item && typeof item === 'object' && 'name' in item && typeof item.name === 'string') {
        states.push({ name: item.name });
      }
    }
  }
  if (states.length === 0 && sm.initialState) {
    states.push({ name: sm.initialState });
  }
  return states;
}

/** Parses modeled lifecycle transitions (`from -> to`) from a {@link StateMachine} row. */
function parseTransitions(sm: StateMachine): TransitionEntry[] {
  const raw = sm.transitionsJson;
  const transitions: TransitionEntry[] = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (item && typeof item === 'object') {
        const rec = item as Record<string, unknown>;
        const from = typeof rec.from === 'string' ? rec.from : '';
        const to = typeof rec.to === 'string' ? rec.to : '';
        const event =
          typeof rec.event === 'string'
            ? rec.event
            : typeof rec.action === 'string'
              ? rec.action
              : undefined;
        if (from && to) {
          transitions.push({
            key: `${sm.name}:${from}->${to}`,
            from,
            to,
            event,
          });
        }
      }
    }
  }
  return transitions;
}

/** Pre-indexed verification signals extracted from one {@link TestCase} and its executions. */
interface TestCaseSignals {
  testCase: TestCase & { assertions: TestAssertion[] };
  passed: boolean;
  failed: boolean;
  corpusLower: string;
  requirementRefs: Set<string>;
  ruleRefs: Set<string>;
  normalizedUrls: Set<string>;
  actionsUsed: Set<string>;
  assertionLayers: Set<string>;
  expectsError: boolean;
}

/** Aggregated coverage evidence harvested from completed autonomous exploration runs. */
interface ExplorationCoverageSignals {
  runsCount: number;
  normalizedRoutes: Set<string>;
  pageTitlesLower: Set<string>;
  actionTokensLower: Set<string>;
}

/**
 * Extracts verified routes, page titles, and clicked UI action labels/selectors from
 * completed `EXPLORATORY` runs (`summaryJson.states` and `summaryJson.transitions`).
 *
 * This closes the §3.4 shared coverage loop so autonomous browser exploration directly
 * enriches UI route (`page`), UI interaction (`action`), feature route, and
 * `ROUTE -> PAGE -> FILE` code traceability coverage.
 */
function extractExplorationSignals(
  exploratoryRuns: ExploratoryRunCoverageSource[] = [],
): ExplorationCoverageSignals {
  const normalizedRoutes = new Set<string>();
  const pageTitlesLower = new Set<string>();
  const actionTokensLower = new Set<string>();
  let runsCount = 0;

  for (const run of exploratoryRuns) {
    if (run.mode !== 'EXPLORATORY') continue;
    if (run.status === 'FAILED' || run.status === 'CANCELLED') continue;
    const summary = asRecord(run.summaryJson);
    const states = Array.isArray(summary.states) ? summary.states : [];
    const transitions = Array.isArray(summary.transitions) ? summary.transitions : [];
    if (states.length === 0 && transitions.length === 0) continue;

    runsCount += 1;

    // Collect every visited canonical route, raw URL, and rendered page title
    for (const rawState of states) {
      const state = asRecord(rawState);
      if (typeof state.canonicalRoute === 'string' && state.canonicalRoute.trim()) {
        const norm = normalizeEndpointPath(state.canonicalRoute);
        if (norm) normalizedRoutes.add(norm);
      }
      if (typeof state.url === 'string' && state.url.trim()) {
        const norm = normalizeEndpointPath(state.url);
        if (norm) normalizedRoutes.add(norm);
      }
      if (typeof state.title === 'string' && state.title.trim().length >= 2) {
        pageTitlesLower.add(state.title.trim().toLowerCase());
      }
    }

    // Collect every actually executed control label / selector along explored transitions.
    // Supports both `actionLabel` and `targetLabel` so exploration engines and schema
    // variants feed clicked controls into `action` / `uiInteractionCoverage` seamlessly.
    for (const rawTransition of transitions) {
      const transition = asRecord(rawTransition);
      if (transition.success === false) continue;
      if (typeof transition.actionLabel === 'string' && transition.actionLabel.trim().length >= 2) {
        actionTokensLower.add(transition.actionLabel.trim().toLowerCase());
      }
      if (typeof transition.targetLabel === 'string' && transition.targetLabel.trim().length >= 2) {
        actionTokensLower.add(transition.targetLabel.trim().toLowerCase());
      }
      if (typeof transition.selector === 'string' && transition.selector.trim().length >= 2) {
        actionTokensLower.add(transition.selector.trim().toLowerCase());
      }
    }
  }

  return {
    runsCount,
    normalizedRoutes,
    pageTitlesLower,
    actionTokensLower,
  };
}

/** Checks whether a normalized route path matches any route visited during exploration. */
function routeMatchesExplored(routePath: string, exploredRoutes: Set<string>): boolean {
  const norm = normalizeEndpointPath(routePath);
  if (!norm || norm === '/') {
    return norm === '/' && exploredRoutes.has('/');
  }
  if (exploredRoutes.has(norm)) return true;
  for (const visited of exploredRoutes) {
    if (visited === '/' || visited.length < 4) continue;
    if (visited.endsWith(norm) || norm.endsWith(visited)) {
      if (Math.min(visited.length, norm.length) >= 4) return true;
    }
  }
  return false;
}

/** Checks whether a discovered UI `ACTION` node was exercised by an exploratory transition. */
function actionMatchesExplored(
  actionNode: KnowledgeNode,
  exploredActionTokens: Set<string>,
): boolean {
  if (exploredActionTokens.size === 0) return false;
  const labelLower = actionNode.label.trim().toLowerCase();
  const keyLower = actionNode.key.trim().toLowerCase();
  const props = asRecord(actionNode.propertiesJson);
  const handlerLower = typeof props.handler === 'string' ? props.handler.trim().toLowerCase() : '';

  for (const token of exploredActionTokens) {
    if (labelLower.length >= 2 && (token === labelLower || token.includes(labelLower) || labelLower.includes(token))) {
      return true;
    }
    if (keyLower.length >= 4 && token.includes(keyLower)) {
      return true;
    }
    if (handlerLower.length >= 3 && token.includes(handlerLower)) {
      return true;
    }
  }
  return false;
}

/**
 * Indexes all authored {@link TestCase} definitions and their runtime {@link TestExecution}
 * records into normalized lookup sets for fast multi-dimensional matching.
 */
function buildTestCaseSignals(
  testCases: Array<TestCase & { assertions: TestAssertion[] }>,
  executions: Array<TestExecution & { stepExecutions: StepExecution[] }>,
): TestCaseSignals[] {
  const execsByCase = new Map<string, Array<TestExecution & { stepExecutions: StepExecution[] }>>();
  for (const exec of executions) {
    const list = execsByCase.get(exec.testCaseId) ?? [];
    list.push(exec);
    execsByCase.set(exec.testCaseId, list);
  }

  return testCases.map((tc) => {
    const caseExecs = execsByCase.get(tc.id) ?? [];
    const passed = caseExecs.some((e) => e.verdict === 'PASSED');
    const failed = caseExecs.some((e) => e.verdict === 'FAILED');

    const requirementRefs = new Set<string>(asStringArray(tc.requirementsJson));
    const ruleRefs = new Set<string>(asStringArray(tc.rulesJson));
    const tags = asStringArray(tc.tagsJson);
    const assertionLayers = new Set<string>();
    let expectsError = false;

    for (const assertion of tc.assertions) {
      if (assertion.requirementId) requirementRefs.add(assertion.requirementId);
      if (assertion.ruleId) ruleRefs.add(assertion.ruleId);
      assertionLayers.add(assertion.layer);

      const expectedStr = extractTextCorpus(assertion.expectedJson).toLowerCase();
      const targetStr = assertion.target.toLowerCase();
      if (
        (targetStr.includes('status') && /\b(4\d\d|5\d\d)\b/.test(expectedStr)) ||
        targetStr.includes('error') ||
        targetStr.includes('exception') ||
        expectedStr.includes('forbidden') ||
        expectedStr.includes('unauthorized') ||
        expectedStr.includes('rejected')
      ) {
        expectsError = true;
      }
    }

    const dslText = `${tc.name} ${tc.code} ${tc.description ?? ''} ${tc.dslYaml} ${extractTextCorpus(tc.dslJson)} ${tags.join(' ')}`;
    const stepTexts: string[] = [];
    const actionsUsed = new Set<string>();
    const normalizedUrls = new Set<string>();

    const collectUrlsFromText = (text: string): void => {
      // Match both regular URL paths and hash-SPA routes (`/#/path/to/view`)
      const matches = text.match(/(?:\/#)?\/[a-zA-Z0-9_/:{}.-]+/g) ?? [];
      for (const m of matches) {
        if (m.length > 1) {
          const norm = normalizeEndpointPath(m);
          if (norm) normalizedUrls.add(norm);
        }
      }
    };

    collectUrlsFromText(dslText);

    // Extract step actions and target URLs directly from parsed DSL JSON
    if (tc.dslJson && typeof tc.dslJson === 'object' && !Array.isArray(tc.dslJson)) {
      const steps = (tc.dslJson as Record<string, unknown>).steps;
      if (Array.isArray(steps)) {
        for (const step of steps) {
          if (step && typeof step === 'object') {
            const rec = step as Record<string, unknown>;
            if (typeof rec.action === 'string') actionsUsed.add(rec.action.toLowerCase());
            if (typeof rec.url === 'string') {
              const norm = normalizeEndpointPath(rec.url);
              if (norm) normalizedUrls.add(norm);
            }
            if (typeof rec.path === 'string') {
              const norm = normalizeEndpointPath(rec.path);
              if (norm) normalizedUrls.add(norm);
            }
          }
        }
      }
    }

    for (const exec of caseExecs) {
      for (const step of exec.stepExecutions) {
        actionsUsed.add(step.action.toLowerCase());
        const stepStr = `${step.action} ${extractTextCorpus(step.inputJson)} ${extractTextCorpus(step.outputJson)}`;
        stepTexts.push(stepStr);
        collectUrlsFromText(stepStr);
      }
    }

    const corpusLower = `${dslText} ${stepTexts.join(' ')}`.toLowerCase();
    if (
      corpusLower.includes('negative') ||
      corpusLower.includes('invalid') ||
      corpusLower.includes('exception') ||
      corpusLower.includes('error') ||
      corpusLower.includes('forbidden') ||
      corpusLower.includes('400') ||
      corpusLower.includes('403')
    ) {
      expectsError = true;
    }

    return {
      testCase: tc,
      passed,
      failed,
      corpusLower,
      requirementRefs,
      ruleRefs,
      normalizedUrls,
      actionsUsed,
      assertionLayers,
      expectsError,
    };
  });
}

/**
 * Determines whether an API endpoint or UI route matches a test case's normalized
 * URLs or DSL/step execution corpus.
 */
function endpointMatchesSignal(endpointKey: string, endpointPath: string, signal: TestCaseSignals): boolean {
  const norm = normalizeEndpointPath(endpointPath);
  if (!norm || norm === '/') return false;
  if (signal.normalizedUrls.has(norm)) return true;
  if (signal.corpusLower.includes(norm)) return true;
  if (signal.corpusLower.includes(endpointKey.toLowerCase())) return true;
  for (const url of signal.normalizedUrls) {
    if (url.endsWith(norm) || norm.endsWith(url)) {
      if (Math.min(url.length, norm.length) >= 4) return true;
    }
  }
  return false;
}

/**
 * Checks whether a Vue `ROUTE` node's `propertiesJson.component` declaration points
 * to a given `PAGE` node (fallback when an explicit `ROUTE -> PAGE` edge is absent).
 */
function routeComponentMatchesPage(routeNode: KnowledgeNode, pageNode: KnowledgeNode): boolean {
  const props = asRecord(routeNode.propertiesJson);
  const compRaw = typeof props.component === 'string' ? props.component.trim().toLowerCase() : '';
  if (!compRaw) return false;

  const symbolLower = (pageNode.symbolName ?? '').trim().toLowerCase();
  if (symbolLower.length >= 3 && compRaw.includes(symbolLower)) {
    return true;
  }
  const filePathNorm = normalizeFilePath(pageNode.filePath ?? pageNode.key);
  const fileBase = filePathNorm.split('/').pop() ?? '';
  if (fileBase.length >= 4 && compRaw.includes(fileBase.replace(/\.vue$/i, ''))) {
    return true;
  }
  return false;
}

/**
 * Honest graph-propagated traceability traversal over the Knowledge Graph.
 *
 * Given a set of directly verified (or planned) `API_ENDPOINT`, `ROUTE`, `PAGE`,
 * and directly matched code nodes, this function propagates credit strictly along
 * structural implementation chains:
 *   1. `API_ENDPOINT -> CONTROLLER -> SERVICE -> FILE`
 *   2. `ROUTE -> PAGE -> FILE`
 *
 * Notice what it intentionally does NOT traverse: `FEATURE`, `TABLE`, `REQUIREMENT`,
 * or unrelated sibling controllers/services. That preserves strict honesty — every
 * unverified endpoint's controller, service, and source file remains `0%` covered.
 */
function propagateTraceableCodeCoverage(
  nodes: KnowledgeNode[],
  edges: KnowledgeEdge[],
  seedApiIds: Set<string>,
  seedRouteIds: Set<string>,
  seedPageIds: Set<string>,
  directCodeNodeIds: Set<string>,
): {
  creditedCodeNodeIds: Set<string>;
  creditedPageNodeIds: Set<string>;
  allCreditedNodeIds: Set<string>;
} {
  const nodeById = new Map<string, KnowledgeNode>(nodes.map((n) => [n.id, n]));
  const fileNodes = nodes.filter((n) => n.nodeType === 'FILE');
  const pageNodes = nodes.filter((n) => n.nodeType === 'PAGE');

  // Build undirected adjacency index so both `CONTROLLER --EXPOSES--> API_ENDPOINT`
  // and `FILE --CONTAINS--> CONTROLLER` can be followed deterministically.
  const neighborsById = new Map<string, Set<string>>();
  const addNeighbor = (a: string, b: string): void => {
    let set = neighborsById.get(a);
    if (!set) {
      set = new Set<string>();
      neighborsById.set(a, set);
    }
    set.add(b);
  };
  for (const edge of edges) {
    if (!nodeById.has(edge.fromNodeId) || !nodeById.has(edge.toNodeId)) continue;
    addNeighbor(edge.fromNodeId, edge.toNodeId);
    addNeighbor(edge.toNodeId, edge.fromNodeId);
  }

  // Helper to resolve the owning FILE node(s) via graph edges or matching filePath
  const creditOwningFiles = (sourceNode: KnowledgeNode, targetSet: Set<string>): void => {
    const adj = neighborsById.get(sourceNode.id);
    if (adj) {
      for (const nId of adj) {
        const neighbor = nodeById.get(nId);
        if (neighbor?.nodeType === 'FILE') {
          targetSet.add(neighbor.id);
        }
      }
    }
    if (sourceNode.filePath) {
      for (const fileNode of fileNodes) {
        if (
          filePathsMatch(sourceNode.filePath, fileNode.filePath) ||
          filePathsMatch(sourceNode.filePath, fileNode.key)
        ) {
          targetSet.add(fileNode.id);
        }
      }
    }
  };

  const creditedControllers = new Set<string>();
  const creditedServices = new Set<string>();
  const creditedFiles = new Set<string>();
  const creditedPages = new Set<string>(seedPageIds);

  // Seed directly matched code nodes (verbatim symbol/path match in tests)
  for (const id of directCodeNodeIds) {
    const node = nodeById.get(id);
    if (!node) continue;
    if (node.nodeType === 'CONTROLLER') creditedControllers.add(node.id);
    else if (node.nodeType === 'SERVICE') creditedServices.add(node.id);
    else if (node.nodeType === 'FILE') creditedFiles.add(node.id);
  }

  // Chain 1: API_ENDPOINT -> CONTROLLER & SERVICE -> FILE
  for (const apiId of seedApiIds) {
    const apiNode = nodeById.get(apiId);
    if (!apiNode) continue;
    creditOwningFiles(apiNode, creditedFiles);

    const adj = neighborsById.get(apiId);
    if (adj) {
      for (const nId of adj) {
        const neighbor = nodeById.get(nId);
        if (!neighbor) continue;
        if (neighbor.nodeType === 'CONTROLLER') {
          creditedControllers.add(neighbor.id);
        } else if (neighbor.nodeType === 'SERVICE') {
          creditedServices.add(neighbor.id);
        }
      }
    }
  }

  // Propagate CONTROLLER -> SERVICE & FILE
  for (const ctrlId of creditedControllers) {
    const ctrlNode = nodeById.get(ctrlId);
    if (!ctrlNode) continue;
    creditOwningFiles(ctrlNode, creditedFiles);

    const adj = neighborsById.get(ctrlId);
    if (adj) {
      for (const nId of adj) {
        const neighbor = nodeById.get(nId);
        if (neighbor?.nodeType === 'SERVICE') {
          creditedServices.add(neighbor.id);
        }
      }
    }
  }

  // Propagate SERVICE -> FILE
  for (const svcId of creditedServices) {
    const svcNode = nodeById.get(svcId);
    if (!svcNode) continue;
    creditOwningFiles(svcNode, creditedFiles);
  }

  // Chain 2: ROUTE -> PAGE -> FILE
  for (const routeId of seedRouteIds) {
    const routeNode = nodeById.get(routeId);
    if (!routeNode) continue;
    creditOwningFiles(routeNode, creditedFiles);

    const adj = neighborsById.get(routeId);
    if (adj) {
      for (const nId of adj) {
        const neighbor = nodeById.get(nId);
        if (neighbor?.nodeType === 'PAGE') {
          creditedPages.add(neighbor.id);
        }
      }
    }

    // Fallback: match route.propertiesJson.component against discovered PAGE nodes
    for (const pageNode of pageNodes) {
      if (routeComponentMatchesPage(routeNode, pageNode)) {
        creditedPages.add(pageNode.id);
      }
    }
  }

  // Propagate PAGE -> FILE
  for (const pageId of creditedPages) {
    const pageNode = nodeById.get(pageId);
    if (!pageNode) continue;
    creditOwningFiles(pageNode, creditedFiles);
  }

  const creditedCodeNodeIds = new Set<string>([
    ...creditedControllers,
    ...creditedServices,
    ...creditedFiles,
  ]);
  const allCreditedNodeIds = new Set<string>([
    ...seedApiIds,
    ...seedRouteIds,
    ...creditedPages,
    ...creditedCodeNodeIds,
  ]);

  return {
    creditedCodeNodeIds,
    creditedPageNodeIds: creditedPages,
    allCreditedNodeIds,
  };
}

/**
 * Pure deterministic calculation of all 14 semantic Coverage Dimensions, 14 persisted
 * {@link CoverageMetrics}, prioritized {@link CoverageBlindSpot}s, and the
 * {@link FeatureHealthEntry} map.
 *
 * Incorporates:
 * - **Honest denominator enforcement**: undiscovered dimensions stay at `0%`.
 * - **Exploration feedback loop**: completed `EXPLORATORY` runs credit visited UI routes
 *   and clicked controls toward `page`, `action`, and linked feature/code coverage.
 * - **Graph-propagated code coverage**: verified `API_ENDPOINT`, `ROUTE`, and `PAGE`
 *   nodes trace honestly through `KnowledgeEdge`s to linked `CONTROLLER`, `SERVICE`,
 *   and `FILE` nodes, and credit matching `diffFiles` in `codeChangeImpactCoverage`.
 */
export function computeCoverageFromData(input: CoverageInputData): Omit<CoverageCalculationResult, 'snapshot'> {
  const signals = buildTestCaseSignals(input.testCases, input.executions);
  const passedSignals = signals.filter((s) => s.passed);
  const exploration = extractExplorationSignals(input.exploratoryRuns ?? []);
  const edges = input.knowledgeEdges ?? [];

  const blindSpots: CoverageBlindSpot[] = [];

  // -------------------------------------------------------------------------
  // Dimension 1: Requirement Coverage
  // Denominator = all discovered Requirements; numerator = those linked to >= 1 PASSED test.
  // Uncovered P0 requirements surface as CRITICAL blind spots.
  // -------------------------------------------------------------------------
  let reqCovered = 0;
  let reqPlanned = 0;
  for (const req of input.requirements) {
    const matches = (s: TestCaseSignals): boolean =>
      s.requirementRefs.has(req.id) ||
      s.requirementRefs.has(req.code) ||
      s.corpusLower.includes(req.code.toLowerCase());
    const isCovered = passedSignals.some(matches);
    const isPlanned = signals.some(matches);
    if (isCovered) reqCovered += 1;
    if (isPlanned) reqPlanned += 1;
    if (!isCovered) {
      blindSpots.push({
        id: `bs-req-${req.id}`,
        dimension: 'requirement',
        severity: req.priority === 'P0' ? 'CRITICAL' : 'HIGH',
        entityType: 'Requirement',
        entityId: req.id,
        title: `Uncovered requirement: ${req.code} (${req.title})`,
        reason: isPlanned
          ? 'Requirement has test case(s) planned but no PASSED execution verified.'
          : 'No test case linked to this discovered requirement.',
        recommendation: `Generate and verify acceptance tests covering ${req.code}.`,
      });
    }
  }
  const dimRequirement = makeDimension(
    'requirement',
    DIMENSION_LABELS_EN.requirement,
    reqCovered,
    input.requirements.length,
    reqPlanned,
  );

  // -------------------------------------------------------------------------
  // Dimension 2: Business Rule Coverage
  // Denominator = all EXPECTED & ACTUAL BusinessRules; drifted rules always emit
  // CRITICAL blind spots even when a test references the rule code so drift is never masked.
  // -------------------------------------------------------------------------
  let ruleCovered = 0;
  let rulePlanned = 0;
  for (const rule of input.rules) {
    const matches = (s: TestCaseSignals): boolean =>
      s.ruleRefs.has(rule.id) ||
      s.ruleRefs.has(rule.code) ||
      s.corpusLower.includes(rule.code.toLowerCase());
    const isCovered = passedSignals.some(matches);
    const isPlanned = signals.some(matches);
    if (isCovered) ruleCovered += 1;
    if (isPlanned) rulePlanned += 1;
    if (!isCovered || rule.driftStatus !== 'IN_SYNC') {
      blindSpots.push({
        id: `bs-rule-${rule.id}`,
        dimension: 'businessRule',
        severity:
          rule.driftStatus !== 'IN_SYNC' || rule.trustLevel === 'AUTHORITATIVE' || rule.trustLevel === 'HIGH'
            ? 'CRITICAL'
            : 'MEDIUM',
        entityType: 'BusinessRule',
        entityId: rule.id,
        title:
          rule.driftStatus !== 'IN_SYNC'
            ? `Rule drift detected: ${rule.code} (${rule.name})`
            : `Unverified business rule: ${rule.code} (${rule.name})`,
        reason:
          rule.driftStatus !== 'IN_SYNC'
            ? `Expected vs Actual drift (${rule.driftStatus}); rule requires confirmation and regression oracle.`
            : isPlanned
              ? 'Rule has planned assertions but no PASSED verification run.'
              : 'Discovered business rule has no executable oracle assertion.',
        recommendation: `Confirm rule ${rule.code} and add a P0 BUSINESS_INVARIANT assertion.`,
      });
    }
  }
  const dimBusinessRule = makeDimension(
    'businessRule',
    DIMENSION_LABELS_EN.businessRule,
    ruleCovered,
    input.rules.length,
    rulePlanned,
  );

  // -------------------------------------------------------------------------
  // Dimension 3: API Endpoint Coverage
  // Matches normalized paths & keys across DSL steps and step execution I/O.
  // Verified endpoint IDs seed the `API_ENDPOINT -> CONTROLLER -> SERVICE -> FILE` trace.
  // -------------------------------------------------------------------------
  const apiNodes = input.knowledgeNodes.filter((n) => n.nodeType === 'API_ENDPOINT');
  let apiCovered = 0;
  let apiPlanned = 0;
  const coveredApiIds = new Set<string>();
  const plannedApiIds = new Set<string>();
  for (const api of apiNodes) {
    const props = asRecord(api.propertiesJson);
    const pathStr = typeof props.path === 'string' ? props.path : api.key.replace(/^[A-Z]+:/, '');
    const isCovered = passedSignals.some((s) => endpointMatchesSignal(api.key, pathStr, s));
    const isPlanned = signals.some((s) => endpointMatchesSignal(api.key, pathStr, s));
    if (isCovered) {
      apiCovered += 1;
      coveredApiIds.add(api.id);
    }
    if (isPlanned) {
      apiPlanned += 1;
      plannedApiIds.add(api.id);
    }
    if (!isCovered) {
      blindSpots.push({
        id: `bs-api-${api.id}`,
        dimension: 'api',
        severity: api.key.startsWith('POST:') || api.key.startsWith('DELETE:') ? 'HIGH' : 'MEDIUM',
        entityType: 'API_ENDPOINT',
        entityId: api.id,
        title: `Uncovered API endpoint: ${api.key}`,
        reason: 'Discovered API endpoint has not been verified by a passing test execution.',
        recommendation: `Add contract and functional API test for ${api.key}.`,
      });
    }
  }
  const dimApi = makeDimension('api', DIMENSION_LABELS_EN.api, apiCovered, apiNodes.length, apiPlanned);

  // -------------------------------------------------------------------------
  // Dimension 4: UI Page / Route Coverage (Shared Coverage Loop §3.4)
  // Combines PASSED browser executions with visited canonical routes & page titles
  // from completed `EXPLORATORY` runs, then propagates verified ROUTEs to linked PAGEs.
  // -------------------------------------------------------------------------
  const pageNodes = input.knowledgeNodes.filter(
    (n) => n.nodeType === 'PAGE' || n.nodeType === 'ROUTE',
  );
  const directCoveredRouteIds = new Set<string>();
  const directPlannedRouteIds = new Set<string>();
  const directCoveredPageIds = new Set<string>();
  const directPlannedPageIds = new Set<string>();

  for (const page of pageNodes) {
    const props = asRecord(page.propertiesJson);
    const routePath = typeof props.path === 'string' ? props.path : page.key;
    const labelLower = page.label.trim().toLowerCase();

    const matchedPassedTest = passedSignals.some(
      (s) =>
        endpointMatchesSignal(page.key, routePath, s) ||
        (labelLower.length >= 2 && s.corpusLower.includes(labelLower)),
    );
    const matchedPlannedTest = signals.some(
      (s) =>
        endpointMatchesSignal(page.key, routePath, s) ||
        (labelLower.length >= 2 && s.corpusLower.includes(labelLower)),
    );
    const matchedExploration =
      routeMatchesExplored(routePath, exploration.normalizedRoutes) ||
      routeMatchesExplored(page.key, exploration.normalizedRoutes) ||
      (labelLower.length >= 2 && exploration.pageTitlesLower.has(labelLower));

    const isCovered = matchedPassedTest || matchedExploration;
    const isPlanned = matchedPlannedTest || matchedExploration;

    if (page.nodeType === 'ROUTE') {
      if (isCovered) directCoveredRouteIds.add(page.id);
      if (isPlanned) directPlannedRouteIds.add(page.id);
    } else {
      if (isCovered) directCoveredPageIds.add(page.id);
      if (isPlanned) directPlannedPageIds.add(page.id);
    }
  }

  // Precompute graph traceability so verified ROUTEs also credit their rendered PAGE components
  const codeNodes = input.knowledgeNodes.filter(
    (n) => n.nodeType === 'CONTROLLER' || n.nodeType === 'SERVICE' || n.nodeType === 'FILE',
  );
  const directCoveredCodeIds = new Set<string>();
  const directPlannedCodeIds = new Set<string>();
  for (const codeNode of codeNodes) {
    const symLower = (codeNode.symbolName ?? codeNode.label).toLowerCase();
    const pathLower = (codeNode.filePath ?? codeNode.key).toLowerCase();
    const matches = (s: TestCaseSignals): boolean =>
      (symLower.length >= 3 && s.corpusLower.includes(symLower)) ||
      (pathLower.length >= 4 && s.corpusLower.includes(pathLower));
    if (passedSignals.some(matches)) directCoveredCodeIds.add(codeNode.id);
    if (signals.some(matches)) directPlannedCodeIds.add(codeNode.id);
  }

  const coveredTrace = propagateTraceableCodeCoverage(
    input.knowledgeNodes,
    edges,
    coveredApiIds,
    directCoveredRouteIds,
    directCoveredPageIds,
    directCoveredCodeIds,
  );
  const plannedTrace = propagateTraceableCodeCoverage(
    input.knowledgeNodes,
    edges,
    plannedApiIds,
    directPlannedRouteIds,
    directPlannedPageIds,
    directPlannedCodeIds,
  );

  let pageCovered = 0;
  let pagePlanned = 0;
  for (const page of pageNodes) {
    const props = asRecord(page.propertiesJson);
    const routePath = typeof props.path === 'string' ? props.path : page.key;
    const isCovered =
      page.nodeType === 'ROUTE'
        ? directCoveredRouteIds.has(page.id)
        : coveredTrace.creditedPageNodeIds.has(page.id);
    const isPlanned =
      page.nodeType === 'ROUTE'
        ? directPlannedRouteIds.has(page.id)
        : plannedTrace.creditedPageNodeIds.has(page.id);

    if (isCovered) pageCovered += 1;
    if (isPlanned) pagePlanned += 1;
    if (!isCovered) {
      blindSpots.push({
        id: `bs-page-${page.id}`,
        dimension: 'page',
        severity: 'MEDIUM',
        entityType: page.nodeType,
        entityId: page.id,
        title: `Uncovered UI page/route: ${page.label} (${routePath})`,
        reason: 'UI route has no verified browser navigation/rendering check.',
        recommendation: `Include ${routePath} in browser journey or autonomous UI exploration.`,
      });
    }
  }
  const dimPage = makeDimension('page', DIMENSION_LABELS_EN.page, pageCovered, pageNodes.length, pagePlanned);

  // -------------------------------------------------------------------------
  // Dimension 5: UI Action / Interaction Coverage
  // Credits discovered Vue UI controls when exercised by PASSED tests OR clicked
  // during autonomous browser exploration transitions (`summaryJson.transitions`).
  // -------------------------------------------------------------------------
  const actionNodes = input.knowledgeNodes.filter((n) => n.nodeType === 'ACTION');
  let actionCovered = 0;
  let actionPlanned = 0;
  for (const action of actionNodes) {
    const labelLower = action.label.toLowerCase();
    const keyLower = action.key.toLowerCase();
    const matchesTest = (s: TestCaseSignals): boolean =>
      s.corpusLower.includes(keyLower) ||
      (labelLower.length >= 2 && s.corpusLower.includes(labelLower));
    const matchedExplored = actionMatchesExplored(action, exploration.actionTokensLower);
    if (passedSignals.some(matchesTest) || matchedExplored) actionCovered += 1;
    if (signals.some(matchesTest) || matchedExplored) actionPlanned += 1;
  }
  const dimAction = makeDimension(
    'action',
    DIMENSION_LABELS_EN.action,
    actionCovered,
    actionNodes.length,
    actionPlanned,
  );

  // -------------------------------------------------------------------------
  // Dimensions 6 & 7: State & State Transition Coverage
  // Flattens all modeled lifecycle StateMachines into state and `(from -> to)` transition
  // targets; requires explicit state-machine context to prevent coincidental text matches.
  // -------------------------------------------------------------------------
  const allStates: Array<{ sm: StateMachine; state: StateEntry }> = [];
  const allTransitions: Array<{ sm: StateMachine; transition: TransitionEntry }> = [];
  for (const sm of input.stateMachines) {
    for (const state of parseStates(sm)) {
      allStates.push({ sm, state });
    }
    for (const transition of parseTransitions(sm)) {
      allTransitions.push({ sm, transition });
    }
  }

  let stateCovered = 0;
  let statePlanned = 0;
  for (const { sm, state } of allStates) {
    const stateLower = state.name.toLowerCase();
    const smLower = sm.name.toLowerCase();
    const matches = (s: TestCaseSignals): boolean =>
      s.corpusLower.includes(stateLower) &&
      (s.testCase.strategy === 'STATE_TRANSITION' || s.corpusLower.includes(smLower));
    if (passedSignals.some(matches)) stateCovered += 1;
    if (signals.some(matches)) statePlanned += 1;
  }
  const dimState = makeDimension('state', DIMENSION_LABELS_EN.state, stateCovered, allStates.length, statePlanned);

  let transCovered = 0;
  let transPlanned = 0;
  for (const { sm, transition } of allTransitions) {
    const fromLower = transition.from.toLowerCase();
    const toLower = transition.to.toLowerCase();
    const eventLower = transition.event?.toLowerCase();
    const matches = (s: TestCaseSignals): boolean =>
      (s.corpusLower.includes(fromLower) && s.corpusLower.includes(toLower)) ||
      (Boolean(eventLower) && s.corpusLower.includes(eventLower!) && s.corpusLower.includes(sm.name.toLowerCase()));
    const isCovered = passedSignals.some(matches);
    const isPlanned = signals.some(matches);
    if (isCovered) transCovered += 1;
    if (isPlanned) transPlanned += 1;
    if (!isCovered) {
      blindSpots.push({
        id: `bs-st-${sm.id}-${transition.from}-${transition.to}`,
        dimension: 'stateTransition',
        severity: 'HIGH',
        entityType: 'StateTransition',
        entityId: sm.id,
        title: `Uncovered state transition: ${sm.name} (${transition.from} -> ${transition.to})`,
        reason: 'Lifecycle transition has not been verified by a passing state-transition test.',
        recommendation: `Add state transition test for ${sm.name}: ${transition.from} -> ${transition.to}.`,
      });
    }
  }
  const dimStateTransition = makeDimension(
    'stateTransition',
    DIMENSION_LABELS_EN.stateTransition,
    transCovered,
    allTransitions.length,
    transPlanned,
  );

  // -------------------------------------------------------------------------
  // Dimension 8: Permission & RBAC Coverage
  // Requires explicit SECURITY_PERMISSION assertions or SECURITY_ABUSE strategy tests
  // so normal happy-path functional tests never falsely claim RBAC boundary coverage.
  // -------------------------------------------------------------------------
  let permCovered = 0;
  let permPlanned = 0;
  for (const policy of input.permissionPolicies) {
    const roleLower = policy.role.toLowerCase();
    const resLower = policy.resource.toLowerCase();
    const nameLower = policy.name.toLowerCase();
    const matches = (s: TestCaseSignals): boolean =>
      (s.assertionLayers.has('SECURITY_PERMISSION') || s.testCase.strategy === 'SECURITY_ABUSE') &&
      (s.corpusLower.includes(resLower) ||
        s.corpusLower.includes(roleLower) ||
        s.corpusLower.includes(nameLower));
    const isCovered = passedSignals.some(matches);
    const isPlanned = signals.some(matches);
    if (isCovered) permCovered += 1;
    if (isPlanned) permPlanned += 1;
    if (!isCovered) {
      blindSpots.push({
        id: `bs-perm-${policy.id}`,
        dimension: 'permission',
        severity: 'HIGH',
        entityType: 'PermissionPolicy',
        entityId: policy.id,
        title: `Uncovered permission policy: ${policy.role} -> ${policy.resource}`,
        reason: 'RBAC / tenant boundary policy lacks a passing SECURITY_PERMISSION verification.',
        recommendation: `Verify both ALLOW and DENY paths for ${policy.role} accessing ${policy.resource}.`,
      });
    }
  }
  const dimPermission = makeDimension(
    'permission',
    DIMENSION_LABELS_EN.permission,
    permCovered,
    input.permissionPolicies.length,
    permPlanned,
  );

  // -------------------------------------------------------------------------
  // Dimension 9: Feature Coverage & Feature Health Map
  // Aggregates endpoint/route verification, open defects, rule drift, and unconfirmed
  // rules into a 4-state health badge (`HAS_DEFECTS` > `UNCONFIRMED_RULE` > `VERIFIED` > `BLIND_SPOT`).
  // -------------------------------------------------------------------------
  const featureHealthMap: Record<string, FeatureHealthEntry> = {};
  let featureCovered = 0;
  let featurePlanned = 0;

  for (const feature of input.features) {
    const featureRoutes = asStringArray(feature.routesJson);
    const featureEndpoints = asStringArray(feature.endpointsJson);
    const slugLower = feature.slug.toLowerCase();
    const nameLower = feature.name.toLowerCase();

    // 9a. Correlate tests, open defects, business rules, and DB tables to this feature
    // via explicit `featureId`, slug/name match, or normalized endpoint/route overlap.
    const matchingSignals = signals.filter(
      (s) =>
        s.testCase.featureId === feature.id ||
        featureEndpoints.some((ep) => endpointMatchesSignal(ep, ep, s)) ||
        featureRoutes.some((rt) => endpointMatchesSignal(rt, rt, s)) ||
        s.corpusLower.includes(slugLower),
    );
    const matchingPassed = matchingSignals.filter((s) => s.passed);
    const matchingFailed = matchingSignals.filter((s) => s.failed);

    // Count active (non-closed) defects mentioning this feature or any of its endpoints
    const openDefectsForFeature = input.defects.filter((d) => {
      if (CLOSED_DEFECT_STATUSES.has(d.status)) return false;
      const text = `${d.title} ${d.description ?? ''} ${extractTextCorpus(d.apiTraceJson)} ${extractTextCorpus(d.suspectedCodeJson)}`.toLowerCase();
      return (
        text.includes(slugLower) ||
        text.includes(nameLower) ||
        featureEndpoints.some((ep) => text.includes(normalizeEndpointPath(ep)))
      );
    });

    // Separate unconfirmed ACTUAL rules and drifted rules so Cockpit highlights governance gaps
    const relatedRules = input.rules.filter((r) => {
      const text = `${r.code} ${r.name} ${r.description ?? ''} ${extractTextCorpus(r.metadataJson)}`.toLowerCase();
      return (
        text.includes(slugLower) ||
        text.includes(nameLower) ||
        featureEndpoints.some((ep) => text.includes(normalizeEndpointPath(ep)))
      );
    });
    const unconfirmedRules = relatedRules.filter(
      (r) =>
        r.approvalStatus !== 'APPROVED' &&
        (r.modelSide === 'ACTUAL' || r.trustLevel === 'PENDING_CONFIRMATION' || r.trustLevel === 'UNVERIFIED'),
    );
    const driftRules = relatedRules.filter((r) => r.driftStatus !== 'IN_SYNC');

    // Collect backing SQL tables/views linked to this feature slug for health card drilldown
    const linkedTables = input.knowledgeNodes
      .filter(
        (n) =>
          (n.nodeType === 'TABLE' || n.nodeType === 'VIEW') &&
          (n.key.toLowerCase().includes(slugLower) ||
            (n.summary ?? '').toLowerCase().includes(slugLower)),
      )
      .map((n) => n.key);

    // 9b. Feature coverage combines verified endpoints + verified/explored routes.
    // Falls back to 100% only when a feature has no enumerated endpoints/routes yet has passing tests.
    const scopeItems = featureEndpoints.length + featureRoutes.length;
    let featureCovPercent = 0;
    let exploredFeatureRouteCount = 0;
    if (scopeItems > 0) {
      const coveredEndpoints = featureEndpoints.filter((ep) =>
        matchingPassed.some((s) => endpointMatchesSignal(ep, ep, s)),
      ).length;
      const coveredRoutes = featureRoutes.filter((rt) => {
        const byTest = matchingPassed.some((s) => endpointMatchesSignal(rt, rt, s));
        const byExplore = routeMatchesExplored(rt, exploration.normalizedRoutes);
        if (byExplore) exploredFeatureRouteCount += 1;
        return byTest || byExplore;
      }).length;
      featureCovPercent = round2(((coveredEndpoints + coveredRoutes) / scopeItems) * 100);
    } else if (matchingPassed.length > 0) {
      featureCovPercent = 100;
    }

    const isFeatureVerified =
      (matchingPassed.length > 0 || exploredFeatureRouteCount > 0) &&
      (scopeItems === 0 || featureCovPercent > 0);
    if (isFeatureVerified) featureCovered += 1;
    if (matchingSignals.length > 0 || exploredFeatureRouteCount > 0) featurePlanned += 1;

    // 9c. Derive deterministic Feature Health badge by strict severity precedence:
    // HAS_DEFECTS > UNCONFIRMED_RULE > VERIFIED (>=50% verified) > BLIND_SPOT.
    let health: FeatureHealthState;
    if (openDefectsForFeature.length > 0 || matchingFailed.length > 0) {
      health = 'HAS_DEFECTS';
    } else if (driftRules.length > 0 || unconfirmedRules.length > 0) {
      health = 'UNCONFIRMED_RULE';
    } else if (isFeatureVerified && featureCovPercent >= 50) {
      health = 'VERIFIED';
    } else {
      health = 'BLIND_SPOT';
    }

    featureHealthMap[feature.slug] = {
      featureId: feature.id,
      slug: feature.slug,
      name: feature.name,
      health,
      criticality: feature.criticality,
      riskScore: feature.riskScore,
      coveragePercent: featureCovPercent,
      testCaseCount: matchingSignals.length,
      passedExecutionCount: matchingPassed.length,
      failedExecutionCount: matchingFailed.length,
      openDefectCount: openDefectsForFeature.length,
      unconfirmedRuleCount: unconfirmedRules.length,
      driftRuleCount: driftRules.length,
      linkedPages: featureRoutes,
      linkedApis: featureEndpoints,
      linkedTables,
    };

    if (health === 'BLIND_SPOT') {
      blindSpots.push({
        id: `bs-feat-${feature.id}`,
        dimension: 'feature',
        severity: feature.criticality === 'P0' ? 'CRITICAL' : 'HIGH',
        entityType: 'Feature',
        entityId: feature.id,
        title: `Feature blind spot: ${feature.name} (${feature.slug})`,
        reason: `Feature has ${featureCovPercent}% verified coverage across ${featureEndpoints.length} APIs and ${featureRoutes.length} routes.`,
        recommendation: `Generate workflow and boundary tests targeting feature ${feature.slug}.`,
      });
    }
  }
  const dimFeature = makeDimension(
    'feature',
    DIMENSION_LABELS_EN.feature,
    featureCovered,
    input.features.length,
    featurePlanned,
  );

  // -------------------------------------------------------------------------
  // Dimension 10–12: Entity, Parameter Combination / Boundary, and Business Exception Coverage
  // Tracks data-layer reference coverage, systematic boundary/decision/property strategies,
  // and negative error-handling verification (4xx/5xx/forbidden/rejected assertions).
  // -------------------------------------------------------------------------
  let entityCovered = 0;
  for (const entity of input.entities) {
    const entityLower = entity.name.toLowerCase();
    if (passedSignals.some((s) => s.corpusLower.includes(entityLower))) {
      entityCovered += 1;
    }
  }
  const entityCoveragePct =
    input.entities.length > 0
      ? round2((entityCovered / input.entities.length) * 100)
      : dimFeature.percentage;

  // 11. Parameter Combination / Data Boundary coverage
  const paramTargets = apiNodes.length + input.entities.length;
  const boundaryPassed = passedSignals.filter(
    (s) =>
      s.testCase.strategy === 'EQUIVALENCE_BOUNDARY' ||
      s.testCase.strategy === 'DECISION_TABLE' ||
      s.testCase.strategy === 'PROPERTY_BASED' ||
      s.corpusLower.includes('boundary') ||
      s.corpusLower.includes('pairwise') ||
      s.corpusLower.includes('combinatorial'),
  );
  const boundaryPlanned = signals.filter(
    (s) =>
      s.testCase.strategy === 'EQUIVALENCE_BOUNDARY' ||
      s.testCase.strategy === 'DECISION_TABLE' ||
      s.testCase.strategy === 'PROPERTY_BASED',
  );
  const dimParameterCombination = makeDimension(
    'parameterCombination',
    DIMENSION_LABELS_EN.parameterCombination,
    Math.min(paramTargets, boundaryPassed.length),
    paramTargets,
    Math.min(paramTargets, boundaryPlanned.length),
  );

  // 12. Business Exception / Error Path coverage
  const exceptionTargets = Math.max(
    input.rules.length,
    apiNodes.filter((a) => !a.key.startsWith('GET:')).length + allTransitions.length,
  );
  const exceptionPassed = passedSignals.filter((s) => s.expectsError);
  const exceptionPlanned = signals.filter((s) => s.expectsError);
  const dimBusinessException = makeDimension(
    'businessException',
    DIMENSION_LABELS_EN.businessException,
    Math.min(exceptionTargets, exceptionPassed.length),
    exceptionTargets,
    Math.min(exceptionTargets, exceptionPlanned.length),
  );

  // -------------------------------------------------------------------------
  // Dimension 13: Graph-Propagated Code Branch & Change-Impact Coverage
  // Credits directly matched code nodes PLUS CONTROLLER/SERVICE/FILE vertices honestly
  // reachable via KnowledgeGraph edges from verified APIs, ROUTEs, and PAGEs.
  // Unverified sibling controllers, services, and files strictly remain 0%.
  // -------------------------------------------------------------------------
  const codeCovered = codeNodes.filter((n) => coveredTrace.creditedCodeNodeIds.has(n.id)).length;
  const codePlanned = codeNodes.filter((n) => plannedTrace.creditedCodeNodeIds.has(n.id)).length;
  const dimCodeBranch = makeDimension(
    'codeBranch',
    DIMENSION_LABELS_EN.codeBranch,
    codeCovered,
    codeNodes.length,
    codePlanned,
  );

  // Diff-impact coverage for Prisma `codeChangeImpactCoverage` column:
  // Credits a changed file when mentioned verbatim in a passing test OR when any
  // verified node (including graph-traced CONTROLLER/SERVICE/FILE/PAGE nodes) belongs to it.
  const verifiedNodePaths: string[] = [];
  for (const node of input.knowledgeNodes) {
    if (!coveredTrace.allCreditedNodeIds.has(node.id)) continue;
    if (node.filePath) verifiedNodePaths.push(node.filePath);
    if (node.nodeType === 'FILE' && node.key) verifiedNodePaths.push(node.key);
  }

  const diffFiles = asStringArray(input.projectVersion?.diffFilesJson);
  let codeChangeImpactCoverage = dimCodeBranch.percentage;
  if (diffFiles.length > 0) {
    const coveredDiffFiles = diffFiles.filter((file) => {
      const norm = normalizeFilePath(file);
      if (passedSignals.some((s) => s.corpusLower.includes(norm))) {
        return true;
      }
      return verifiedNodePaths.some((nodePath) => filePathsMatch(nodePath, norm));
    }).length;
    codeChangeImpactCoverage = round2((coveredDiffFiles / diffFiles.length) * 100);
  }

  // Concurrency scenario coverage for Prisma concurrencyScenarioCoverage column
  const writeApis = apiNodes.filter(
    (n) =>
      n.key.startsWith('POST:') ||
      n.key.startsWith('PUT:') ||
      n.key.startsWith('PATCH:') ||
      n.key.startsWith('DELETE:'),
  );
  const concurrencyTargets = writeApis.length;
  const concurrencyPassed = passedSignals.filter(
    (s) =>
      s.testCase.strategy === 'CONCURRENCY_CHAOS' ||
      s.corpusLower.includes('parallel') ||
      s.corpusLower.includes('concurrent') ||
      s.corpusLower.includes('idempotency'),
  ).length;
  const concurrencyScenarioCoverage =
    concurrencyTargets > 0 ? round2((Math.min(concurrencyTargets, concurrencyPassed) / concurrencyTargets) * 100) : 0;

  // Security check coverage for Prisma securityCheckCoverage column
  const securityTargets = input.permissionPolicies.length + writeApis.length;
  const securityPassed = passedSignals.filter(
    (s) =>
      s.testCase.strategy === 'SECURITY_ABUSE' ||
      s.assertionLayers.has('SECURITY_PERMISSION'),
  ).length;
  const securityCheckCoverage =
    securityTargets > 0 ? round2((Math.min(securityTargets, securityPassed) / securityTargets) * 100) : 0;

  // -------------------------------------------------------------------------
  // Dimension 14 & 15: Business Mutation Score & Historical Defect Regression Coverage
  // Mutation score divides killed mutants by non-equivalent mutants (`total - equivalent`).
  // Historical defect regression verifies that every non-ignored defect is locked down
  // by a permanent regression TestCase with a PASSED execution in scope.
  // -------------------------------------------------------------------------
  let mutationCovered = 0;
  let mutationTotal = 0;
  let mutationPct = 0;
  if (input.mutationRun) {
    const effectiveTotal = Math.max(
      0,
      input.mutationRun.totalMutants - input.mutationRun.equivalentMutants,
    );
    mutationTotal = effectiveTotal;
    mutationCovered = Math.min(effectiveTotal, input.mutationRun.killedMutants);
    if (effectiveTotal > 0) {
      mutationPct = round2((mutationCovered / effectiveTotal) * 100);
    } else if (input.mutationRun.mutationScore > 0) {
      mutationPct = round2(input.mutationRun.mutationScore);
    }
  }
  const dimMutation: DimensionCoverage = {
    key: 'mutationScore',
    label: DIMENSION_LABELS_EN.mutationScore,
    labelZh: DIMENSION_LABELS_ZH.mutationScore,
    covered: mutationCovered,
    planned: mutationTotal,
    total: mutationTotal,
    percentage: mutationPct,
    status:
      mutationTotal === 0
        ? 'NOT_DISCOVERED'
        : mutationPct >= 80
          ? 'COVERED'
          : mutationPct > 0
            ? 'PARTIAL'
            : 'BLIND_SPOT',
  };

  // 15. Historical Defect Regression coverage (stored in 14-dim breakdown)
  const activeDefects = input.defects.filter((d) => !IGNORED_DEFECT_STATUSES.has(d.status));
  const passedCaseIdSet = new Set(passedSignals.map((s) => s.testCase.id));
  let defectRegCovered = 0;
  let defectRegPlanned = 0;
  for (const defect of activeDefects) {
    const hasRegCase = Boolean(defect.regressionTestCaseId);
    const isVerified =
      Boolean(defect.regressionTestCaseId && passedCaseIdSet.has(defect.regressionTestCaseId));
    if (isVerified) defectRegCovered += 1;
    if (hasRegCase) defectRegPlanned += 1;
    if (!isVerified) {
      blindSpots.push({
        id: `bs-defect-${defect.id}`,
        dimension: 'historicalDefectRegression',
        severity: defect.severity === 'CRITICAL' ? 'CRITICAL' : 'HIGH',
        entityType: 'Defect',
        entityId: defect.id,
        title: `Missing verified regression test for defect: ${defect.title}`,
        reason: hasRegCase
          ? 'Regression test case exists but has no PASSED execution in scope.'
          : 'Historical defect has not been converted into a permanent regression test case.',
        recommendation: `Create and verify a permanent regression test case for defect ${defect.id}.`,
      });
    }
  }
  const dimHistoricalDefect = makeDimension(
    'historicalDefectRegression',
    DIMENSION_LABELS_EN.historicalDefectRegression,
    defectRegCovered,
    activeDefects.length,
    defectRegPlanned,
  );

  // Assemble the 14 canonical semantic dimensions
  const dimensions: CoverageDimensions14 = {
    requirement: dimRequirement,
    feature: dimFeature,
    page: dimPage,
    action: dimAction,
    api: dimApi,
    state: dimState,
    stateTransition: dimStateTransition,
    businessRule: dimBusinessRule,
    permission: dimPermission,
    parameterCombination: dimParameterCombination,
    businessException: dimBusinessException,
    codeBranch: dimCodeBranch,
    mutationScore: dimMutation,
    historicalDefectRegression: dimHistoricalDefect,
  };

  // Assemble the 14 persisted numeric columns aligned with `CoverageSnapshot`
  const metrics: CoverageMetrics = {
    requirementCoverage: dimRequirement.percentage,
    businessRuleCoverage: dimBusinessRule.percentage,
    entityCoverage: entityCoveragePct,
    stateTransitionCoverage: dimStateTransition.percentage,
    permissionPolicyCoverage: dimPermission.percentage,
    apiEndpointCoverage: dimApi.percentage,
    uiRouteCoverage: dimPage.percentage,
    uiInteractionCoverage: dimAction.percentage,
    dataBoundaryCoverage: dimParameterCombination.percentage,
    errorPathCoverage: dimBusinessException.percentage,
    concurrencyScenarioCoverage,
    securityCheckCoverage,
    codeChangeImpactCoverage,
    mutationScore: dimMutation.percentage,
  };

  // Compute overallScore strictly over the 14 canonical metrics (undiscovered=0, never fake 100%)
  const sumMetrics = COVERAGE_METRIC_KEYS.reduce((acc, key) => acc + metrics[key], 0);
  const overallScore = round2(sumMetrics / COVERAGE_METRIC_KEYS.length);

  // Prioritize blind spots by severity (CRITICAL -> HIGH -> MEDIUM -> LOW)
  const severityRank: Record<CoverageBlindSpot['severity'], number> = {
    CRITICAL: 0,
    HIGH: 1,
    MEDIUM: 2,
    LOW: 3,
  };
  blindSpots.sort((a, b) => severityRank[a.severity] - severityRank[b.severity]);

  return {
    metrics,
    dimensions,
    overallScore,
    blindSpots: blindSpots.slice(0, 200),
    featureHealthMap,
  };
}

/**
 * Run modes that represent incremental or non-execution QA passes (`EXPLORATORY`,
 * `CHANGE_IMPACT`, `MUTATION`). When computing a snapshot for one of these runs,
 * `CoverageCalculator` unions its discoveries with cumulative project `TestExecution`s
 * and the latest `MutationRun` so incremental runs enrich — rather than wipe — 14-dim coverage.
 */
const CUMULATIVE_RUN_MODES = new Set(['EXPLORATORY', 'CHANGE_IMPACT', 'MUTATION']);

/**
 * Stateful persistence facade over {@link computeCoverageFromData} that loads all
 * discovered project artifacts, Knowledge Graph edges, test executions, mutation runs,
 * and completed exploratory runs from PostgreSQL, then writes a timestamped
 * `CoverageSnapshot`.
 */
export class CoverageCalculator {
  constructor(private readonly db: PrismaClient = prisma) {}

  /**
   * Loads the full artifact + execution + exploration dataset for a project.
   *
   * Scoping invariant:
   * - For a `FULL` run with executions, uses that run's `TestExecution`s (fresh ground truth)
   *   plus any completed `EXPLORATORY` runs and the run's or project's latest `MutationRun`.
   * - For `EXPLORATORY`, `CHANGE_IMPACT`, or `MUTATION` runs — or any run with zero
   *   `TestExecution` rows — unions the run with completed project-wide `TestExecution`s
   *   and the latest project `MutationRun` so incremental passes add to cumulative coverage
   *   instead of resetting API/Requirement/Rule/Mutation metrics to `0%`.
   */
  async loadCoverageInputData(projectId: string, testRunId?: string): Promise<CoverageInputData> {
    const targetRun = testRunId
      ? await this.db.testRun.findUnique({
          where: { id: testRunId },
          select: { id: true, mode: true, status: true },
        })
      : null;

    const useCumulativeExecutions =
      !testRunId || (targetRun !== null && CUMULATIVE_RUN_MODES.has(targetRun.mode));

    const [
      latestVersion,
      requirements,
      features,
      knowledgeNodes,
      knowledgeEdges,
      entities,
      rules,
      stateMachines,
      permissionPolicies,
      testCases,
      initialExecutions,
      defects,
      scopedMutationRun,
      latestProjectMutationRun,
      exploratoryRuns,
    ] = await Promise.all([
      this.db.projectVersion.findFirst({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
      }),
      this.db.requirement.findMany({ where: { projectId } }),
      this.db.feature.findMany({ where: { projectId } }),
      this.db.knowledgeNode.findMany({ where: { projectId } }),
      this.db.knowledgeEdge.findMany({ where: { projectId } }),
      this.db.businessEntity.findMany({ where: { projectId } }),
      this.db.businessRule.findMany({ where: { projectId } }),
      this.db.stateMachine.findMany({ where: { projectId } }),
      this.db.permissionPolicy.findMany({ where: { projectId } }),
      this.db.testCase.findMany({
        where: { projectId, status: { not: 'DEPRECATED' } },
        include: { assertions: true },
      }),
      this.db.testExecution.findMany({
        where: useCumulativeExecutions
          ? testRunId
            ? {
                OR: [
                  { testRunId },
                  {
                    testRun: {
                      projectId,
                      status: { in: ['COMPLETED', 'PASSED', 'FAILED', 'PARTIAL'] },
                    },
                  },
                ],
              }
            : {
                testRun: {
                  projectId,
                  status: { notIn: ['CANCELLED', 'ERROR'] },
                },
              }
          : { testRunId },
        include: { stepExecutions: true },
      }),
      this.db.defect.findMany({ where: { projectId } }),
      testRunId
        ? this.db.mutationRun.findFirst({
            where: { projectId, testRunId },
            orderBy: { createdAt: 'desc' },
          })
        : Promise.resolve(null),
      this.db.mutationRun.findFirst({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
      }),
      // Load completed EXPLORATORY runs (plus the active run if triggered directly at end of exploration)
      this.db.testRun.findMany({
        where: {
          projectId,
          mode: 'EXPLORATORY',
          OR: testRunId
            ? [
                { status: 'COMPLETED' },
                { id: testRunId, status: { notIn: ['FAILED', 'CANCELLED'] } },
              ]
            : [{ status: 'COMPLETED' }],
        },
        select: {
          id: true,
          mode: true,
          status: true,
          summaryJson: true,
        },
        orderBy: { createdAt: 'desc' },
        take: 25,
      }),
    ]);

    // Safety fallback: if a scoped run had 0 TestExecution rows (e.g. exploration or empty trigger),
    // union with completed project-wide executions so cumulative verified coverage is never wiped.
    const executions =
      !useCumulativeExecutions && initialExecutions.length === 0
        ? await this.db.testExecution.findMany({
            where: {
              testRun: {
                projectId,
                status: { in: ['COMPLETED', 'PASSED', 'FAILED', 'PARTIAL'] },
              },
            },
            include: { stepExecutions: true },
          })
        : initialExecutions;

    const mutationRun = scopedMutationRun ?? latestProjectMutationRun;

    return {
      projectId,
      testRunId: testRunId ?? null,
      projectVersion: latestVersion,
      requirements,
      features,
      knowledgeNodes,
      knowledgeEdges,
      entities,
      rules,
      stateMachines,
      permissionPolicies,
      testCases,
      executions,
      defects,
      mutationRun,
      exploratoryRuns,
    };
  }

  /**
   * Computes the 14-dimension coverage result without persisting a `CoverageSnapshot`.
   */
  async calculateCoverage(
    projectId: string,
    testRunId?: string,
  ): Promise<Omit<CoverageCalculationResult, 'snapshot'>> {
    const input = await this.loadCoverageInputData(projectId, testRunId);
    return computeCoverageFromData(input);
  }

  /**
   * Computes all 14 coverage dimensions (including graph-propagated code coverage and
   * autonomous exploration feedback) and persists a new `CoverageSnapshot` row.
   */
  async computeAndPersistSnapshot(
    projectId: string,
    testRunId?: string,
  ): Promise<CoverageCalculationResult> {
    const input = await this.loadCoverageInputData(projectId, testRunId);
    const computed = computeCoverageFromData(input);
    const exploration = extractExplorationSignals(input.exploratoryRuns ?? []);

    const snapshot: CoverageSnapshot = await this.db.coverageSnapshot.create({
      data: {
        projectId,
        projectVersionId: input.projectVersion?.id ?? null,
        testRunId: testRunId ?? null,
        ...computed.metrics,
        overallScore: computed.overallScore,
        blindSpotsJson: computed.blindSpots as unknown as Prisma.InputJsonValue,
        detailsJson: {
          dimensions: computed.dimensions,
          featureHealthMap: computed.featureHealthMap,
          explorationFeedback: {
            exploratoryRunsConsidered: exploration.runsCount,
            exploredRoutesCount: exploration.normalizedRoutes.size,
            exploredActionsCount: exploration.actionTokensLower.size,
          },
          discoveredScopeCounts: {
            requirements: input.requirements.length,
            features: input.features.length,
            entities: input.entities.length,
            rules: input.rules.length,
            stateMachines: input.stateMachines.length,
            permissionPolicies: input.permissionPolicies.length,
            knowledgeEdges: (input.knowledgeEdges ?? []).length,
            testCases: input.testCases.length,
            executions: input.executions.length,
            defects: input.defects.length,
          },
        } as unknown as Prisma.InputJsonValue,
      },
    });

    return {
      snapshot,
      ...computed,
    };
  }

  /**
   * Fetches the most recently persisted {@link CoverageSnapshot} for a project, or `null`
   * if coverage has never been computed yet.
   */
  async getLatestSnapshot(projectId: string): Promise<CoverageSnapshot | null> {
    return this.db.coverageSnapshot.findFirst({
      where: { projectId },
      orderBy: { createdAt: 'desc' },
    });
  }
}

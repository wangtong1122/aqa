/**
 * @module @aqa/engine-evolution
 *
 * Self-evolving quality, defect intelligence, and release-gate engine (§3.6).
 *
 * Core capabilities:
 * 1. **Delta-Debugging Repro Minimizer (`shrinkFailingDsl`)**: Implements
 *    Zeller's `ddmin` algorithm (aggressive single-chunk isolation followed by
 *    complement reduction with doubling granularity `n = 2 -> 4 -> ...`) to
 *    compress noisy failing traces into 1-minimal reproducible Test DSL.
 * 2. **Defect Fingerprint Deduplication & Evidence Merging**: Before creating
 *    a `Defect` row, checks for an active `(projectId, fingerprint)` match in
 *    `OPEN | CONFIRMED | IN_PROGRESS`. Matching hits update the existing row
 *    in place — incrementing `occurrenceCount`, unioning evidence URIs &
 *    suspected code nodes, keeping the shorter `shrunkReproDsl`, preserving
 *    non-null screenshots, and keeping max confidence.
 * 3. **Triage & Live Regression Re-Verification (`triageDefect`, `reverifyDefect`)**:
 *    Provides status-validated triage history and live re-execution of linked
 *    regression `TestCase`s or `shrunkReproDsl` plans to confirm fixes.
 * 4. **Homologous Risk Scanning & 12-Mutant Evaluation**: Scans the Knowledge
 *    Graph for sibling endpoints sharing a defect class, evaluates all 12
 *    business-semantic mutants, and computes deterministic Release Gate verdicts.
 */
import { createHash } from 'node:crypto';
import {
  prisma,
  type Defect,
  type DefectPattern,
  type Prisma,
  type PrismaClient,
  type ReleaseDecision,
} from '@aqa/database';
import {
  compileTestDsl,
  type CompiledExecutionPlan,
} from '@aqa/dsl-compiler';
import type {
  DefectCategory,
  OracleLayer,
  ReleaseGateThresholds,
  ReleaseVerdict,
  Severity,
  TargetProfile,
} from '@aqa/shared-types';
import {
  parseTestDsl,
  serializeTestDslToYaml,
  type TestDslDocument,
  type TestStep,
} from '@aqa/test-dsl';
import {
  executeBatchImportHistoricalDefects,
  executeCreateCustomDefectPattern,
  executeDeleteDefectPattern,
  executeGetHistoricalDefectPreventionSummary,
  executeRecordManualHistoricalDefect,
  executeUpdateDefectPattern,
  type BatchImportHistoricalDefectsOptions,
  type BatchImportHistoricalDefectsPayload,
  type BatchImportHistoricalDefectsResult,
  type HistoricalDefectPreventionSummary,
  type RecordManualHistoricalDefectInput,
  type RecordManualHistoricalDefectResult,
  type UpdateDefectPatternPatch,
} from './manual-defect-prevention';
import type { ManualDefectPatternInput } from '@aqa/shared-types';

/**
 * Valid workflow lifecycle statuses accepted by `triageDefect` and REST triage endpoints.
 */
export const ALLOWED_DEFECT_STATUSES = [
  'OPEN',
  'CONFIRMED',
  'IN_PROGRESS',
  'FIXED',
  'FALSE_POSITIVE',
  'WONT_FIX',
  'DUPLICATE',
] as const;

/** Union of all valid defect lifecycle statuses. */
export type DefectStatus = (typeof ALLOWED_DEFECT_STATUSES)[number];

/** Statuses considered "active" when deduplicating incoming defect occurrences. */
export const ACTIVE_DEFECT_STATUSES: readonly DefectStatus[] = [
  'OPEN',
  'CONFIRMED',
  'IN_PROGRESS',
];

/**
 * Occurrence tracking metadata persisted inside `Defect.apiTraceJson._occurrence`
 * so repeated detections across runs increment counters without creating duplicate rows.
 */
export interface DefectOccurrenceMeta {
  /** Total number of times this `(projectId, fingerprint)` defect was observed. */
  occurrenceCount: number;
  /** ISO-8601 timestamp when the defect was first recorded. */
  firstSeenAt: string;
  /** ISO-8601 timestamp of the most recent reproduction/occurrence. */
  lastSeenAt: string;
  /** Deduplicated list of `testRunId` values where this defect appeared. */
  seenRunIds: string[];
}

/**
 * Single audit record appended when an engineer or agent triages a defect.
 */
export interface DefectTriageEntry {
  /** ISO-8601 timestamp of the triage update. */
  timestamp: string;
  /** Previous lifecycle status. */
  fromStatus: string;
  /** New lifecycle status. */
  toStatus: string;
  /** Previous severity level. */
  fromSeverity: string;
  /** New severity level. */
  toSeverity: string;
  /** Optional human/agent triage note explaining the decision. */
  note?: string;
  /** Optional owner/assignee assigned to resolve the defect. */
  assignee?: string;
  /** Actor who performed the triage update. */
  triagedBy?: string;
}

/**
 * Summary of the most recent live regression re-verification attempt stored on
 * the defect's trace metadata envelope.
 */
export interface DefectReverifyMeta {
  /** ISO-8601 timestamp when re-verification finished. */
  verifiedAt: string;
  /** Raw oracle verdict returned by the regression run. */
  verdict: string;
  /** `true` when the regression test passed (indicating the defect appears fixed). */
  passed: boolean;
  /** Optional `TestExecution` ID created during re-verification. */
  executionId?: string;
  /** Recommended next defect status (`FIXED` if passed, `CONFIRMED` if still failing). */
  autoSuggestedStatus: DefectStatus;
}

/**
 * Structured metadata view extracted from a `Defect` record's `apiTraceJson`.
 */
export interface ExtractedDefectMeta {
  occurrence: DefectOccurrenceMeta;
  triageHistory: DefectTriageEntry[];
  lastReverify?: DefectReverifyMeta;
  assignee?: string;
}

/**
 * Specification of a canonical cross-project defect pattern seeded into every project.
 */
export interface CanonicalDefectPatternSpec {
  /** Stable unique pattern signature (`PAT_*`). */
  signature: string;
  /** Human-readable pattern title. */
  name: string;
  /** Canonical defect taxonomy category. */
  category: DefectCategory;
  /** Explanation of how this failure class manifests in production systems. */
  description: string;
  /** Default root-cause diagnosis template used when synthesizing defects. */
  rootCauseTemplate: string;
  /** Actionable prevention guardrail recommended to engineering teams. */
  preventionRule: string;
  /** Recommended test-generation strategy to prevent regressions. */
  recommendedStrategy: string;
}

/**
 * All 10 Canonical Cross-Project Defect Patterns (§3.6).
 */
export const CANONICAL_DEFECT_PATTERNS: readonly CanonicalDefectPatternSpec[] = [
  {
    signature: 'PAT_TENANT_ISOLATION_BREACH',
    name: 'Tenant / Department Data Isolation Breach',
    category: 'SECURITY_PERMISSION',
    description:
      'Query or service endpoint omits tenantId/companyId/departmentId predicate, leaking cross-tenant rows.',
    rootCauseTemplate:
      'Missing mandatory tenant/department scope filter in repository query or cache key.',
    preventionRule:
      'Enforce mandatory tenant scope interceptor & run multi-actor set-disjointness oracle on all list/detail APIs.',
    recommendedStrategy: 'SECURITY_ABUSE',
  },
  {
    signature: 'PAT_VERTICAL_RBAC_BYPASS',
    name: 'Vertical RBAC Permission Guard Bypass',
    category: 'SECURITY_PERMISSION',
    description:
      'Endpoint lacks permission decorator or role guard, allowing low-privilege role to execute admin operations.',
    rootCauseTemplate:
      'Controller route missing @RequirePermission / Guard annotation or misconfigured role hierarchy.',
    preventionRule:
      'Run automated multi-actor RBAC matrix verification for every write and administrative endpoint.',
    recommendedStrategy: 'SECURITY_ABUSE',
  },
  {
    signature: 'PAT_FINANCIAL_IDENTITY_DRIFT',
    name: 'Financial Accounting Identity / Aggregation Drift',
    category: 'DATA_INTEGRITY',
    description:
      'Computed financial metrics violate accounting identities (e.g., revenue - cost != grossProfit) or rounding conservation.',
    rootCauseTemplate:
      'Floating-point rounding error, double-counted join rows, or mismatched SQL vs service formula.',
    preventionRule:
      'Enforce deterministic decimal identity oracle (tolerance <= 0.01) across UI, API, and read-only DB views.',
    recommendedStrategy: 'PROPERTY_BASED',
  },
  {
    signature: 'PAT_DIVISION_BY_ZERO_NAN',
    name: 'Unprotected Division-by-Zero Yielding NaN / Infinity',
    category: 'BUSINESS_RULE_VIOLATION',
    description:
      'Zero denominator in rate/margin/YoY calculation leaks NaN, Infinity, or HTTP 500.',
    rootCauseTemplate:
      'Missing zero-denominator guard before dividing numerator by revenue/baseline metric.',
    preventionRule:
      'Always inject denominator=0 boundary and property generators on ratio endpoints and AI calculators.',
    recommendedStrategy: 'EQUIVALENCE_BOUNDARY',
  },
  {
    signature: 'PAT_ILLEGAL_STATE_TRANSITION',
    name: 'Illegal State Machine Lifecycle Transition',
    category: 'BUSINESS_RULE_VIOLATION',
    description:
      'Entity transitions from a terminal or incompatible state (e.g., ARCHIVED -> DRAFT) without guard rejection.',
    rootCauseTemplate:
      'State update endpoint writes target status directly without verifying valid transition matrix.',
    preventionRule:
      'Verify every entity lifecycle via fast-check StateRunner with explicit forbidden transition assertions.',
    recommendedStrategy: 'STATE_TRANSITION',
  },
  {
    signature: 'PAT_CONCURRENT_DUPLICATE_WRITE',
    name: 'Concurrent Race Condition & Duplicate Write',
    category: 'CONCURRENCY_RACE',
    description:
      'Simultaneous identical requests bypass check-then-act validation and persist duplicate records or corrupt balances.',
    rootCauseTemplate:
      'Missing database unique constraint, idempotency key, or optimistic version lock.',
    preventionRule:
      'Execute barrier-synchronized ConcurrencyRunner waves with expectMaxSucceeded=1 on critical write endpoints.',
    recommendedStrategy: 'CONCURRENCY_CHAOS',
  },
  {
    signature: 'PAT_SILENT_ERROR_SWALLOWING',
    name: 'Silent Backend 500 Swallowed as Empty 200 OK',
    category: 'API_CONTRACT',
    description:
      'Upstream service/DB error is caught and masked as HTTP 200 with empty array, hiding production outages.',
    rootCauseTemplate:
      'Over-broad try/catch block returning fallback empty list instead of structured error status.',
    preventionRule:
      'Verify fail-closed fault/retired-endpoint contracts via ChaosRunner and non-silent API error assertions.',
    recommendedStrategy: 'CONCURRENCY_CHAOS',
  },
  {
    signature: 'PAT_SENSITIVE_DATA_EXPOSURE',
    name: 'Unmasked PII / Credential Exposure in Response or Logs',
    category: 'SECURITY_PERMISSION',
    description:
      'API response or log leaks full phone number, ID card, bank account, password hash, or session token.',
    rootCauseTemplate:
      'Entity serialized directly to DTO without field whitelist or PII masking serializer.',
    preventionRule:
      'Run SecurityRunner sensitive-masking checks and EvidenceStore secret redaction on every API trace.',
    recommendedStrategy: 'SECURITY_ABUSE',
  },
  {
    signature: 'PAT_UI_RUNTIME_CRASH_OR_BLANK',
    name: 'Frontend Unhandled Runtime Exception or White Screen',
    category: 'UI_UX',
    description:
      'Route render or interaction triggers uncaught pageerror, console error, or blank DOM.',
    rootCauseTemplate:
      'Null dereference on optional API field, broken router guard, or unhandled promise rejection in Vue/React component.',
    preventionRule:
      'Run multi-persona AutonomousExplorationEngine checks verifying zero pageerrors, zero console errors, and non-blank DOM.',
    recommendedStrategy: 'AI_EXPLORATORY',
  },
  {
    signature: 'PAT_AI_PROTOCOL_OR_REDLINE_DRIFT',
    name: 'AI Protocol Schema, SSE Dedup, or Safe-View Redline Violation',
    category: 'AI_HALLUCINATION_DRIFT',
    description:
      'AI endpoint outputs malformed <lui-backend-action> JSON, duplicate SSE chunks, wrong arithmetic, or queries forbidden tables.',
    rootCauseTemplate:
      'Missing structured output validator, unguarded SQL tool table whitelist, or broken SSE chunk deduplication.',
    preventionRule:
      'Run AiEvalRunner protocol schema, safe-view SQL redline, arithmetic, SSE dedup, and prompt-injection checks.',
    recommendedStrategy: 'CONTRACT_SCHEMA',
  },
];

/**
 * Output produced by Zeller's delta-debugging repro shrinker (`shrinkFailingDsl`).
 */
export interface ShrinkDslResult {
  /** Number of steps in the original failing test document. */
  originalStepCount: number;
  /** Number of steps retained in the 1-minimal reproduction. */
  shrunkStepCount: number;
  /** IDs of redundant steps eliminated while keeping failure reproduction intact. */
  removedStepIds: string[];
  /** Total invocations of `reproduceFn` during minimization. */
  attempts: number;
  /** Minimized `TestDslDocument`. */
  shrunkDsl: TestDslDocument;
  /** Serialized YAML string of `shrunkDsl` ready for `Defect.shrunkReproDsl`. */
  shrunkDslYaml: string;
}

/**
 * Zeller's Delta-Debugging (`ddmin`) minimizer for failing Test DSL step lists.
 *
 * Algorithm overview:
 * 1. Start at granularity `n = 2` (halving the step list).
 * 2. **Phase 1 (Chunk isolation)**: Test each single `1/n` subset alone. If
 *    any subset reproduces the failure, aggressively discard everything else
 *    and reset `n = 2`.
 * 3. **Phase 2 (Complement removal)**: Test removing each `1/n` chunk
 *    (keeping the `(n-1)/n` complement). If removing a chunk preserves failure,
 *    adopt the complement and set `n = max(n - 1, 2)`.
 * 4. **Granularity increase**: If neither phase shrinks, double `n = min(len, 2*n)`
 *    until `n >= len`, guaranteeing a 1-minimal step sequence.
 *
 * @param dsl Original failing `TestDslDocument`.
 * @param reproduceFn Oracle predicate returning `true` iff `candidate` still triggers the bug.
 * @returns Minimized reproduction document, YAML, and reduction telemetry.
 */
export async function shrinkFailingDsl(
  dsl: TestDslDocument,
  reproduceFn: (candidate: TestDslDocument) => Promise<boolean> | boolean
): Promise<ShrinkDslResult> {
  const originalSteps = [...dsl.steps];
  let currentSteps: TestStep[] = [...originalSteps];
  let attempts = 0;

  if (currentSteps.length > 1) {
    let n = 2;

    while (currentSteps.length > 1) {
      const len = currentSteps.length;
      const subsetLength = Math.floor(len / n);
      if (subsetLength === 0) break;

      let reduced = false;

      // Phase 1: Try keeping only one 1/n chunk (aggressive binary shrink)
      for (let i = 0; i < n; i += 1) {
        const start = i * subsetLength;
        const end = i === n - 1 ? len : start + subsetLength;
        const subset = currentSteps.slice(start, end);
        if (subset.length === 0 || subset.length === len) continue;
        attempts += 1;
        const candidate: TestDslDocument = { ...dsl, steps: subset };
        if (await reproduceFn(candidate)) {
          currentSteps = subset;
          n = 2;
          reduced = true;
          break;
        }
      }
      if (reduced) continue;

      // Phase 2: Try removing one 1/n chunk (keep complement) to isolate multi-step triggers
      for (let i = 0; i < n; i += 1) {
        const start = i * subsetLength;
        const end = i === n - 1 ? len : start + subsetLength;
        const complement = [
          ...currentSteps.slice(0, start),
          ...currentSteps.slice(end),
        ];
        if (complement.length === 0 || complement.length === len) continue;
        attempts += 1;
        const candidate: TestDslDocument = { ...dsl, steps: complement };
        if (await reproduceFn(candidate)) {
          currentSteps = complement;
          n = Math.max(n - 1, 2);
          reduced = true;
          break;
        }
      }
      if (reduced) continue;

      // Neither subsets nor complements shrunk -> increase granularity up to single-step removal
      if (n >= len) {
        break;
      }
      n = Math.min(len, n * 2);
    }
  }

  const keptIds = new Set(currentSteps.map((s) => s.id));
  const removedStepIds = originalSteps
    .filter((s) => !keptIds.has(s.id))
    .map((s) => s.id);

  const shrunkDsl: TestDslDocument = {
    ...dsl,
    steps: currentSteps,
    metadata: {
      ...(dsl.metadata ?? {}),
      shrunkFromStepCount: originalSteps.length,
      shrunkToStepCount: currentSteps.length,
    },
  };

  return {
    originalStepCount: originalSteps.length,
    shrunkStepCount: currentSteps.length,
    removedStepIds,
    attempts,
    shrunkDsl,
    shrunkDslYaml: serializeTestDslToYaml(shrunkDsl),
  };
}

/**
 * Token usage chunk reported by an injected LLM client during defect root-cause analysis.
 * Structurally identical to `ExplorationLlmUsageChunk` to avoid circular package dependencies.
 */
export interface DefectLlmUsageChunk {
  /** Prompt input tokens consumed by the root-cause analysis call. */
  promptTokens: number;
  /** Completion output tokens consumed by the root-cause analysis call. */
  completionTokens: number;
  /** Combined prompt + completion tokens. */
  totalTokens: number;
  /** Estimated USD cost (`0` for offline heuristic fallback). */
  estimatedCostUsd: number;
}

/**
 * Structured JSON response envelope returned by an injected {@link DefectLlmClient}.
 */
export interface DefectLlmResponse<T = Record<string, unknown>> {
  /** Parsed structured JSON payload returned by the model. */
  data: T;
  /** Concrete model ID that fulfilled the call (e.g., `deepseek-v4-pro`). */
  model: string;
  /** Provider backend identifier (e.g., `openai`, `local-heuristic`). */
  provider: string;
  /** Capability tier attributed to this call. */
  tier: 'REASONING' | 'ECONOMICAL' | 'VISION';
  /** `true` when fulfilled via local heuristic fallback rather than a remote LLM. */
  fallbackUsed: boolean;
  /** End-to-end completion latency in milliseconds. */
  latencyMs: number;
  /** Token usage and cost telemetry for this call. */
  usage: DefectLlmUsageChunk;
}

/**
 * Clean Dependency-Injection LLM client interface (structurally identical to
 * `ExplorationLlmClient`) enabling optional `REASONING`-tier root-cause &
 * remediation enrichment with zero circular dependency on `@aqa/model-gateway`.
 */
export interface DefectLlmClient {
  /** Returns `true` when a live remote LLM provider is active (non-`local-heuristic`). */
  isRemoteActive(): boolean;
  /** Executes a structured JSON completion against the selected LLM tier. */
  completeJson<T = Record<string, unknown>>(req: {
    tier: 'REASONING' | 'ECONOMICAL' | 'VISION';
    systemPrompt: string;
    userPrompt: string;
    taskHint: string;
    maxTokens?: number;
    temperature?: number;
  }): Promise<DefectLlmResponse<T>>;
}

/**
 * Input payload for multi-signal defect root-cause analysis, deduplication,
 * evidence-chain persistence, and permanent regression case generation.
 */
export interface AnalyzeDefectInput {
  /** Owning project ID in PostgreSQL. */
  projectId: string;
  /** Optional parent `TestRun.id` where this failure surfaced. */
  testRunId?: string;
  /** Optional parent `TestExecution.id` linked to the failing case. */
  testExecutionId?: string;
  /** Optional originating `TestCase.id` (used to detect permanent regression re-runs). */
  testCaseId?: string;
  /** Optional originating `TestCase.code` (e.g. `REG_0DC6B88925F0`). */
  testCaseCode?: string;
  /** Explicit flag indicating the failing case is already a permanent regression case. */
  isRegression?: boolean;
  /** Concise defect headline (normalized into the deduplication fingerprint). */
  title: string;
  /** Optional detailed defect narrative. */
  description?: string;
  /** Optional explicit taxonomy category (inferred via pattern classifier if omitted). */
  category?: DefectCategory;
  /** Optional severity override (`CRITICAL | HIGH | MEDIUM | LOW`). */
  severity?: Severity;
  /** Oracle layer where the discrepancy was detected (`UI`, `API`, `DATABASE`, etc.). */
  oracleLayer?: OracleLayer;
  /** Expected system behavior per frozen assertions / business rules. */
  expectedBehavior: string;
  /** Observed faulty runtime behavior. */
  actualBehavior: string;
  /** Raw step trace captured before optional delta-debugging minimization. */
  rawSteps?: unknown[];
  /** Full failing Test DSL document used for shrinking & permanent regression generation. */
  failingDsl?: TestDslDocument;
  /** Optional live oracle callback invoked by Zeller `ddmin` to verify candidate shrinks. */
  reproduceFn?: (candidate: TestDslDocument) => Promise<boolean> | boolean;
  /** Optional Playwright screenshot URI captured at failure time. */
  screenshotUri?: string;
  /** Optional Playwright video recording URI. */
  videoUri?: string;
  /** Optional redacted HTTP request/response trace payload. */
  apiTrace?: Record<string, unknown> | Record<string, unknown>[];
  /** Optional structured before/after database diff. */
  dbDiff?: Record<string, unknown>;
  /** Optional server error or console log excerpt. */
  serverLogSnippet?: string;
  /** Distributed request/trace correlation identifier (`x-trace-id` / `traceparent`). */
  traceId?: string;
  /** List of actor IDs or personas impacted by the defect. */
  affectedActors?: string[];
  /** List of artifact URIs collected for this defect's evidence chain. */
  evidenceUris?: string[];
  /** Optional DI LLM client used for `REASONING`-tier Chinese root-cause & remediation enrichment. */
  llmClient?: DefectLlmClient;
  /** When `false`, skips Prisma reads/writes for fast offline unit testing. */
  persist?: boolean;
}

/**
 * Knowledge Graph code symbol suspected of causing the observed defect.
 */
export interface SuspectedCodeLocation {
  /** Knowledge Graph `KnowledgeNode.id` correlated with the failing trace. */
  nodeId: string;
  /** Node type (`CONTROLLER`, `SERVICE`, `API_ENDPOINT`, `PAGE`, `FILE`). */
  nodeType: string;
  /** Human-readable node label. */
  label: string;
  /** Source file path in the scanned target repository. */
  filePath?: string | null;
  /** Correlated class, controller, or handler symbol name. */
  symbolName?: string | null;
  /** Heuristic localization confidence score in `[0, 1]`. */
  confidence: number;
  /** Explanation of which trace token matched this symbol. */
  reason: string;
}

/**
 * Result returned by `QualityEvolutionEngine.analyzeAndRecordDefect`.
 */
export interface AnalyzeDefectResult {
  /** Persisted `Defect` ID (existing ID when deduplicated, new ID when created). */
  defectId?: string;
  /** Stable 24-hex SHA-256 fingerprint identifying this `(project, category, pattern, title)` defect. */
  fingerprint: string;
  /** `true` if an existing active defect row was updated instead of inserting a duplicate. */
  deduplicated: boolean;
  /** Cumulative occurrence count across runs after recording this detection. */
  occurrenceCount: number;
  category: DefectCategory;
  severity: Severity;
  matchedPatternSignature?: string;
  rootCause: string;
  /** Crisp Chinese or pattern-based remediation recommendation for engineering triage. */
  remediation?: string;
  /** Concrete remote LLM model identifier that enriched `rootCause` & `remediation`, when active. */
  llmEnrichedByModel?: string;
  confidence: number;
  suspectedCode: SuspectedCodeLocation[];
  shrunkReproDsl?: string;
  regressionTestCaseId?: string;
  regressionTestCode?: string;
  reproducedVerified: boolean;
  defectRecord?: Defect;
}

/**
 * Sibling endpoint/route discovered during homologous risk scanning.
 */
export interface HomologousRiskTarget {
  nodeId: string;
  nodeType: string;
  label: string;
  pathOrRoute: string;
  filePath?: string | null;
  riskReason: string;
}

/**
 * Output of `QualityEvolutionEngine.scanHomologousRisks`.
 */
export interface HomologousScanResult {
  projectId: string;
  defectCategory: DefectCategory;
  homologousTargets: HomologousRiskTarget[];
  generatedTests: Array<{
    code: string;
    name: string;
    frozenExpectationHash: string;
    dslYaml: string;
    dsl: TestDslDocument;
  }>;
}

/**
 * Built-in business-semantic mutant definition evaluated against compiled plans.
 */
export interface BusinessMutantDef {
  id: string;
  name: string;
  category: string;
  description: string;
  detectFn: (plan: CompiledExecutionPlan) => boolean;
}

/**
 * All 12 realistic business-semantic mutants synchronized with `@aqa/mutation-runner`.
 * Each `detectFn` inspects the compiled plan's steps, assertions, oracle layers,
 * linked rules, and tags to determine whether the suite kills the injected fault.
 */
export const BUILTIN_BUSINESS_MUTANTS: readonly BusinessMutantDef[] = [
  {
    id: 'MUT_DISABLE_TENANT_FILTER',
    name: 'Disable Tenant/Department Isolation Filter',
    category: 'TENANT_ISOLATION',
    description: 'Removes tenant/department filter allowing cross-tenant row leakage.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action.includes('tenantIsolation')) ||
      plan.assertions.some(
        (a) =>
          a.layer === 'SECURITY_PERMISSION' &&
          /tenant|company|dept|isolat|disjoint/i.test(`${a.type} ${a.target} ${a.name ?? ''}`)
      ) ||
      plan.tags.some((t) => /tenant-isolation/i.test(t)),
  },
  {
    id: 'MUT_PERTURB_FINANCIAL_IDENTITY',
    name: 'Perturb Financial Accounting Identity Formula',
    category: 'FINANCIAL_IDENTITY',
    description: 'Breaks revenue - cost = grossProfit identity by +123.45.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action === 'database.assertInvariant') ||
      plan.assertions.some(
        (a) =>
          (a.layer === 'BUSINESS_INVARIANT' || a.layer === 'DATABASE') &&
          /identity|accounting|profit|revenue|cost|sum/i.test(`${a.type} ${a.target} ${a.name ?? ''}`)
      ) ||
      plan.tags.some((t) => /financial-identity/i.test(t)),
  },
  {
    id: 'MUT_UNMASK_SENSITIVE_FIELD',
    name: 'Unmask Sensitive PII/Credential Fields',
    category: 'SENSITIVE_MASKING',
    description: 'Leaks raw phone, idCard, or passwordHash in API payload.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action.includes('sensitiveMasking')) ||
      plan.assertions.some((a) =>
        /mask|pii|sensitive|phone|idcard|password/i.test(`${a.type} ${a.target} ${a.name ?? ''}`)
      ) ||
      plan.tags.some((t) => /sensitive-masking/i.test(t)),
  },
  {
    id: 'MUT_REMOVE_DUPLICATE_CHECK',
    name: 'Remove Duplicate-Write / Idempotency Guard',
    category: 'DUPLICATE_WRITE_GUARD',
    description: 'Allows duplicate concurrent writes to succeed with 200 OK.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action === 'parallel' || s.action.startsWith('concurrency.')) ||
      plan.strategy === 'CONCURRENCY_CHAOS',
  },
  {
    id: 'MUT_SWALLOW_500_AS_EMPTY_200',
    name: 'Swallow Backend 500 as Empty 200 OK',
    category: 'ERROR_SWALLOWING',
    description: 'Catches backend exception and returns HTTP 200 with empty list.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action.startsWith('service.') || s.action.startsWith('network.')) ||
      plan.assertions.some((a) => /not_empty|fail_closed|410|status/i.test(`${a.type} ${a.target}`)),
  },
  {
    id: 'MUT_BYPASS_RBAC_CHECK',
    name: 'Bypass Vertical RBAC Permission Check',
    category: 'RBAC_BYPASS',
    description: 'Skips role guard allowing low-privilege actor to access admin endpoint.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action.includes('rbacMatrix')) ||
      plan.assertions.some((a) => a.layer === 'SECURITY_PERMISSION') ||
      plan.strategy === 'SECURITY_ABUSE',
  },
  {
    id: 'MUT_ALLOW_ILLEGAL_STATE_TRANSITION',
    name: 'Allow Illegal State Transition (ARCHIVED -> DRAFT)',
    category: 'STATE_TRANSITION',
    description: 'Accepts illegal workflow transition without state-machine guard.',
    detectFn: (plan) =>
      plan.steps.some(
        (s) => s.action.startsWith('state.') || s.action === 'assert.stateMachine'
      ) || plan.strategy === 'STATE_TRANSITION',
  },
  {
    id: 'MUT_DIVIDE_BY_ZERO_NAN',
    name: 'Unprotected Division-by-Zero Producing NaN',
    category: 'DIVISION_BY_ZERO',
    description: 'Omits denominator=0 guard yielding NaN/Infinity.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action === 'generate' || s.action === 'ai.evaluate') ||
      /\b(division|divide|zero|nan|infinity|margin|safe_division)\b/i.test(
        JSON.stringify(plan.steps)
      ),
  },
  {
    id: 'MUT_BYPASS_RAW_RATE_MASK',
    name: 'Bypass Raw Daily Rate Masking Guard',
    category: 'RAW_RATE_MASKING',
    description:
      'Exposes unmasked dailyRate/rawRate fields to roles with can_view_raw_rate = 0 (e.g. PROJ_MGR).',
    detectFn: (plan) =>
      plan.tags.some((t) => /raw-rate/i.test(t)) ||
      /raw_rate|rawrate|daily_rate|dailyrate|can_view_raw_rate|person-rate|原始日单价|单价脱敏/i.test(
        JSON.stringify({
          name: plan.name,
          tags: plan.tags,
          rules: plan.rules,
          steps: plan.steps,
          assertions: plan.assertions,
        })
      ),
  },
  {
    id: 'MUT_SKIP_AUDIT_SNAPSHOT',
    name: 'Skip Financial Change Audit Log & Snapshot',
    category: 'AUDIT_TRAIL',
    description:
      'Mutates financial/RBAC data without persisting a mandatory immutable audit snapshot or DB diff.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action === 'database.snapshot') ||
      plan.tags.some((t) => /audit-trail|audit-snapshot/i.test(t)) ||
      /audit_log|audit_snapshot|auditlog|db_diff|审计日志|审计快照|operation_log/i.test(
        JSON.stringify({
          name: plan.name,
          tags: plan.tags,
          steps: plan.steps,
          assertions: plan.assertions,
        })
      ),
  },
  {
    id: 'MUT_DISABLE_BUILTIN_ROLE_GUARD',
    name: 'Disable Built-in Role / Self-Modification Guard',
    category: 'BUILTIN_ROLE_GUARD',
    description:
      'Permits deleting/modifying built-in system roles (SYS_ADMIN) or self-escalating the active operator.',
    detectFn: (plan) =>
      plan.steps.some(
        (s) =>
          s.action === 'assert.selfModificationGuard' ||
          s.action === 'security.selfModificationGuard'
      ) ||
      plan.tags.some((t) => /builtin-role-guard/i.test(t)) ||
      /builtin.*role|built-in.*role|self.*modif|self_mod|sys_admin|内置角色|自修改|admin\/role/i.test(
        JSON.stringify({
          name: plan.name,
          tags: plan.tags,
          steps: plan.steps,
          assertions: plan.assertions,
        })
      ),
  },
  {
    id: 'MUT_BREAK_PRESALES_SUM_IDENTITY',
    name: 'Break Presales & Department Rollup Sum Identity',
    category: 'PRESALES_AGGREGATION',
    description:
      'Double-counts or drops presales/shared-pool allocations so child project sums diverge from rollup totals.',
    detectFn: (plan) =>
      plan.steps.some((s) => s.action === 'database.aggregate') ||
      plan.assertions.some((a) => a.type === 'metamorphic_sum') ||
      plan.tags.some((t) => /presales-rollup/i.test(t)) ||
      /presales|sum_conserv|cost_pool|caliber|cal-2026|双口径|公共项目|售前|rollup/i.test(
        JSON.stringify({
          name: plan.name,
          tags: plan.tags,
          rules: plan.rules,
          steps: plan.steps,
          assertions: plan.assertions,
        })
      ),
  },
];

/**
 * Aggregated result of running business-semantic mutation evaluation across a project.
 */
export interface MutationEvaluationRunResult {
  mutationRunId?: string;
  totalMutants: number;
  killedMutants: number;
  survivedMutants: number;
  timeoutMutants: number;
  equivalentMutants: number;
  mutationScore: number;
  mutants: Array<{
    mutantId: string;
    name: string;
    category: string;
    status: 'KILLED' | 'SURVIVED' | 'TIMEOUT' | 'EQUIVALENT';
    killedByTestIds: string[];
    blindSpotReason?: string;
  }>;
  survivingBlindSpots: Array<{
    mutantId: string;
    category: string;
    description: string;
  }>;
}

/**
 * Deterministic Release Gate evaluation outcome (`ALLOW | WARN | BLOCK`).
 */
export interface ReleaseGateEvaluationResult {
  releaseDecisionId?: string;
  projectId: string;
  testRunId?: string;
  verdict: ReleaseVerdict;
  riskScore: number;
  qualityScore: number;
  reasons: string[];
  blockingDefects: Array<{ id: string; title: string; severity: string; category: string }>;
  coverageSummary: {
    overallScore: number;
    requirementCoverage: number;
    businessRuleCoverage: number;
    mutationScore: number;
  };
  ruleDriftSummary: {
    totalRules: number;
    driftedRules: number;
    unapprovedRules: number;
  };
  /** Optional summary of the latest `SecurityAuditRun` factored into the release gate. */
  securityAuditSummary?: {
    auditRunId: string;
    verdict: string;
    complianceScore: number;
    failedChecks: number;
    warningChecks: number;
    criticalFindings: number;
    highFindings: number;
  };
  record?: ReleaseDecision;
}

/**
 * Input patch accepted by `QualityEvolutionEngine.triageDefect`.
 */
export interface TriageDefectPatch {
  /** New lifecycle status validated against `ALLOWED_DEFECT_STATUSES`. */
  status?: string;
  /** Optional updated severity (`CRITICAL | HIGH | MEDIUM | LOW`). */
  severity?: Severity;
  /** Human or agent explanation persisted into triage audit history. */
  triageNote?: string;
  /** Owner/engineer assigned to investigate or resolve this defect. */
  assignee?: string;
  /** Identifier of the user or agent executing the triage. */
  triagedBy?: string;
}

/**
 * Return value of `QualityEvolutionEngine.triageDefect`.
 */
export interface TriageDefectResult {
  defect: Defect;
  triageEntry: DefectTriageEntry;
  metadata: ExtractedDefectMeta;
}

/**
 * Callback options for live regression re-verification via `reverifyDefect`.
 */
export interface ReverifyDefectOptions {
  /** Target SUT profile supplying endpoints, credentials, and environment vars. */
  targetProfile?: TargetProfile;
  /**
   * Executor function invoked with the compiled regression plan (typically
   * wiring `executeCompiledPlan` + `TestOracleEngine.evaluate`).
   */
  executePlanFn: (
    plan: CompiledExecutionPlan,
    context: {
      targetProfile?: TargetProfile;
      projectId: string;
      testCaseId?: string;
    }
  ) => Promise<{
    verdict: string;
    executionId?: string;
    assertionResults?: unknown[];
    errorMessage?: string;
  }>;
  /** When `true` and regression passes, automatically transitions defect status to `FIXED`. */
  autoUpdateStatus?: boolean;
}

/**
 * Return payload of `QualityEvolutionEngine.reverifyDefect`.
 */
export interface ReverifyDefectResult {
  defect: Defect;
  verdict: string;
  passed: boolean;
  executionId?: string;
  assertionResults: unknown[];
  autoSuggestedStatus: DefectStatus;
  compiledPlanId: string;
}

/**
 * Wraps raw `apiTraceJson` safely into a JSON object envelope while preserving
 * both legacy object traces and array traces under `.traces`.
 */
function normalizeApiTraceEnvelope(
  raw: unknown
): Record<string, unknown> {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    return { ...(raw as Record<string, unknown>) };
  }
  if (Array.isArray(raw)) {
    return { traces: raw };
  }
  return {};
}

/**
 * Extracts occurrence counters, triage history, and last re-verification status
 * from a `Defect` row's `apiTraceJson` envelope with safe defaults for legacy rows.
 */
export function extractDefectOccurrenceMeta(
  defect: Pick<Defect, 'apiTraceJson' | 'createdAt' | 'updatedAt' | 'testRunId'>
): ExtractedDefectMeta {
  const env = normalizeApiTraceEnvelope(defect.apiTraceJson);
  const rawOcc = (env._occurrence ?? {}) as Partial<DefectOccurrenceMeta>;
  const createdIso =
    defect.createdAt instanceof Date
      ? defect.createdAt.toISOString()
      : new Date().toISOString();
  const updatedIso =
    defect.updatedAt instanceof Date ? defect.updatedAt.toISOString() : createdIso;

  const seenRunIds = Array.isArray(rawOcc.seenRunIds)
    ? Array.from(new Set(rawOcc.seenRunIds.map(String).filter(Boolean)))
    : defect.testRunId
      ? [defect.testRunId]
      : [];

  const occurrence: DefectOccurrenceMeta = {
    occurrenceCount:
      typeof rawOcc.occurrenceCount === 'number' && rawOcc.occurrenceCount >= 1
        ? rawOcc.occurrenceCount
        : 1,
    firstSeenAt:
      typeof rawOcc.firstSeenAt === 'string' ? rawOcc.firstSeenAt : createdIso,
    lastSeenAt:
      typeof rawOcc.lastSeenAt === 'string' ? rawOcc.lastSeenAt : updatedIso,
    seenRunIds,
  };

  const triageHistory = Array.isArray(env._triageHistory)
    ? (env._triageHistory as DefectTriageEntry[])
    : [];

  const lastReverify =
    env._lastReverify && typeof env._lastReverify === 'object'
      ? (env._lastReverify as DefectReverifyMeta)
      : undefined;

  const assignee =
    typeof env._assignee === 'string' ? env._assignee : undefined;

  return { occurrence, triageHistory, lastReverify, assignee };
}

/**
 * Pure merge helper computing the deduplicated update payload when an incoming
 * defect matches an existing active `(projectId, fingerprint)` row.
 *
 * Merge invariants:
 * - Increments `occurrenceCount` and appends `testRunId` into `seenRunIds`.
 * - Unions and deduplicates `evidenceUrisJson`, `affectedActorsJson`, and `suspectedCodeJson`.
 * - Retains the shorter non-empty `shrunkReproDsl` (better delta-debug minimization).
 * - Preserves non-null `screenshotUri` and `videoUri` so visual evidence is never overwritten with null.
 * - Takes `Math.max(existing.confidence, incoming.confidence)` and bumps `version`.
 */
export function mergeDefectOccurrence(
  existing: Defect,
  incoming: {
    testRunId?: string;
    testExecutionId?: string;
    defectPatternId?: string;
    actualBehavior: string;
    shrunkReproDsl?: string;
    screenshotUri?: string;
    videoUri?: string;
    apiTrace?: Record<string, unknown> | Record<string, unknown>[];
    dbDiff?: Record<string, unknown>;
    serverLogSnippet?: string;
    traceId?: string;
    suspectedCode: SuspectedCodeLocation[];
    rootCause: string;
    confidence: number;
    regressionTestCaseId?: string;
    reproducedVerified: boolean;
    affectedActors?: string[];
    evidenceUris?: string[];
  }
): {
  updateData: Prisma.DefectUncheckedUpdateInput;
  occurrenceMeta: DefectOccurrenceMeta;
} {
  const nowIso = new Date().toISOString();
  const prevMeta = extractDefectOccurrenceMeta(existing);

  const seenRunIds = Array.from(
    new Set([
      ...prevMeta.occurrence.seenRunIds,
      ...(incoming.testRunId ? [incoming.testRunId] : []),
    ])
  );

  const occurrenceMeta: DefectOccurrenceMeta = {
    occurrenceCount: prevMeta.occurrence.occurrenceCount + 1,
    firstSeenAt: prevMeta.occurrence.firstSeenAt,
    lastSeenAt: nowIso,
    seenRunIds,
  };

  // Deduplicate evidence URIs while preserving chronological discovery order
  const existingEvUris = Array.isArray(existing.evidenceUrisJson)
    ? (existing.evidenceUrisJson as unknown[]).map(String)
    : [];
  const mergedEvUris = Array.from(
    new Set([...existingEvUris, ...(incoming.evidenceUris ?? [])].filter(Boolean))
  );

  // Deduplicate affected actor IDs across runs
  const existingActors = Array.isArray(existing.affectedActorsJson)
    ? (existing.affectedActorsJson as unknown[]).map(String)
    : [];
  const mergedActors = Array.from(
    new Set([...existingActors, ...(incoming.affectedActors ?? [])].filter(Boolean))
  );

  // Merge suspected Knowledge Graph code nodes deduplicated by nodeId
  const existingCode = Array.isArray(existing.suspectedCodeJson)
    ? (existing.suspectedCodeJson as unknown as SuspectedCodeLocation[])
    : [];
  const codeById = new Map<string, SuspectedCodeLocation>();
  for (const loc of existingCode) {
    if (loc?.nodeId) codeById.set(loc.nodeId, loc);
  }
  for (const loc of incoming.suspectedCode) {
    if (loc?.nodeId && !codeById.has(loc.nodeId)) {
      codeById.set(loc.nodeId, loc);
    }
  }
  const mergedCode = Array.from(codeById.values()).slice(0, 10);

  // Retain whichever shrunk repro DSL is shorter (higher minimization quality)
  const bestShrunkDsl =
    incoming.shrunkReproDsl &&
    (!existing.shrunkReproDsl ||
      incoming.shrunkReproDsl.length < existing.shrunkReproDsl.length)
      ? incoming.shrunkReproDsl
      : existing.shrunkReproDsl ?? incoming.shrunkReproDsl ?? null;

  // Preserve existing trace envelope + triage history while updating latest trace payload
  const existingEnv = normalizeApiTraceEnvelope(existing.apiTraceJson);
  const incomingEnv =
    incoming.apiTrace !== undefined
      ? normalizeApiTraceEnvelope(incoming.apiTrace)
      : {};
  const mergedApiTrace: Record<string, unknown> = {
    ...existingEnv,
    ...incomingEnv,
    _occurrence: occurrenceMeta,
    ...(prevMeta.triageHistory.length > 0
      ? { _triageHistory: prevMeta.triageHistory }
      : {}),
    ...(prevMeta.lastReverify ? { _lastReverify: prevMeta.lastReverify } : {}),
    ...(prevMeta.assignee ? { _assignee: prevMeta.assignee } : {}),
  };

  const updateData: Prisma.DefectUncheckedUpdateInput = {
    testRunId: incoming.testRunId ?? existing.testRunId,
    testExecutionId: incoming.testExecutionId ?? existing.testExecutionId,
    defectPatternId: incoming.defectPatternId ?? existing.defectPatternId,
    actualBehavior: incoming.actualBehavior || existing.actualBehavior,
    shrunkReproDsl: bestShrunkDsl,
    screenshotUri: incoming.screenshotUri ?? existing.screenshotUri,
    videoUri: incoming.videoUri ?? existing.videoUri,
    apiTraceJson: mergedApiTrace as Prisma.InputJsonValue,
    dbDiffJson: (incoming.dbDiff ?? existing.dbDiffJson ?? null) as Prisma.InputJsonValue,
    serverLogSnippet: incoming.serverLogSnippet ?? existing.serverLogSnippet,
    traceId: incoming.traceId ?? existing.traceId,
    suspectedCodeJson: mergedCode as unknown as Prisma.InputJsonValue,
    rootCause:
      incoming.confidence >= existing.confidence
        ? incoming.rootCause
        : existing.rootCause,
    confidence: Math.max(existing.confidence, incoming.confidence),
    regressionTestCaseId:
      incoming.regressionTestCaseId ?? existing.regressionTestCaseId,
    reproducedVerified: existing.reproducedVerified || incoming.reproducedVerified,
    affectedActorsJson: mergedActors as unknown as Prisma.InputJsonValue,
    evidenceUrisJson: mergedEvUris as unknown as Prisma.InputJsonValue,
    version: existing.version + 1,
  };

  return { updateData, occurrenceMeta };
}

/**
 * Regression-origin metadata extracted from a failing test input so permanent
 * `REG_*` cases merge back into their parent `Defect` instead of spawning
 * recursive `REG_*` defects and nested regression cases.
 */
export interface RegressionOriginHints {
  /** `true` when the failing test case is itself a generated permanent regression case. */
  isRegressionCase: boolean;
  /** Existing regression case code (`REG_<HEX>`) if detected from input/title/DSL. */
  regressionCode?: string;
  /** Full parent defect fingerprint extracted from `defect:<fp>` tag or DSL metadata. */
  parentDefectFingerprint?: string;
  /** Lowercase hex fingerprint prefix derived from `REG_<HEX>` when full tag is absent. */
  fingerprintPrefix?: string;
  /** Optional originating `TestCase.id`. */
  testCaseId?: string;
}

/**
 * Inspects `AnalyzeDefectInput` (code, flag, title, and `failingDsl` tags/metadata)
 * to determine whether a failure originated from an existing permanent regression
 * test case (`isRegression === true` or `code.startsWith('REG_')`).
 */
export function extractRegressionOrigin(
  input: Pick<
    AnalyzeDefectInput,
    'title' | 'testCaseId' | 'testCaseCode' | 'isRegression' | 'failingDsl'
  >
): RegressionOriginHints {
  const codeCandidates = [input.testCaseCode, input.failingDsl?.id].filter(
    (c): c is string => typeof c === 'string' && c.trim().length > 0
  );
  let regressionCode = codeCandidates.find((c) => /^REG_/i.test(c.trim()))?.trim();

  if (!regressionCode) {
    const titleCodeMatch = /\[?(REG_[A-Za-z0-9]{8,})\]?/i.exec(input.title);
    if (titleCodeMatch) {
      regressionCode = titleCodeMatch[1].toUpperCase();
    }
  }

  let parentDefectFingerprint: string | undefined;
  const metaFp = input.failingDsl?.metadata?.defectFingerprint;
  if (typeof metaFp === 'string' && metaFp.trim().length >= 8) {
    parentDefectFingerprint = metaFp.trim().toLowerCase();
  }
  if (!parentDefectFingerprint && Array.isArray(input.failingDsl?.tags)) {
    const defectTag = input.failingDsl.tags.find((t) =>
      typeof t === 'string' && t.toLowerCase().startsWith('defect:')
    );
    if (defectTag) {
      const fp = defectTag.slice('defect:'.length).trim().toLowerCase();
      if (fp.length >= 8) {
        parentDefectFingerprint = fp;
      }
    }
  }

  const prefixMatch = regressionCode
    ? /^REG_([A-Fa-f0-9]{8,})$/.exec(regressionCode)
    : null;
  const fingerprintPrefix = prefixMatch ? prefixMatch[1].toLowerCase() : undefined;

  const hasRegressionTag = Boolean(
    Array.isArray(input.failingDsl?.tags) &&
      input.failingDsl.tags.some((t) => t === 'regression' || t.startsWith('defect:'))
  );
  const hasRegressionTitle = /\[Regression\]/i.test(input.title);

  const isRegressionCase = Boolean(
    input.isRegression ||
      regressionCode ||
      parentDefectFingerprint ||
      hasRegressionTag ||
      hasRegressionTitle
  );

  return {
    isRegressionCase,
    regressionCode,
    parentDefectFingerprint,
    fingerprintPrefix,
    testCaseId: input.testCaseId,
  };
}

/**
 * Strips leading `[REG_*]` and `[Regression]` wrappers from a title so fallback
 * fingerprints stay anchored to the original defect headline.
 */
function stripRegressionTitleWrappers(title: string): string {
  return title
    .replace(/^(?:\s*\[(?:REG_[A-Za-z0-9]+|Regression)\]\s*)+/gi, '')
    .trim();
}

/**
 * Pattern-matching rules mapping defect text signals to one of the 10 canonical
 * cross-project patterns (`CANONICAL_DEFECT_PATTERNS`). Ordered from most
 * specific security/financial signals to UI/AI signals with category fallback.
 */
function classifyDefectPattern(input: AnalyzeDefectInput): CanonicalDefectPatternSpec {
  const hay = `${input.title} ${input.description ?? ''} ${input.expectedBehavior} ${input.actualBehavior} ${input.serverLogSnippet ?? ''}`.toLowerCase();

  // Horizontal tenant/department scope isolation violations
  if (/tenant|company_?id|dept|department|cross-tenant|isolation/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[0];
  }
  // Vertical privilege escalation / missing RBAC guard decorators
  if (/rbac|permission|403|unauthorized|role.*bypass|privilege/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[1];
  }
  // Accounting identity, P&L balance, and decimal sum conservation drift
  if (/accounting|profit|revenue|cost|identity|balance|decimal|sum/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[2];
  }
  // Unprotected zero-denominator division leaking NaN or Infinity
  if (/division|divide.*zero|nan|infinity/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[3];
  }
  // Illegal workflow lifecycle transitions (e.g. ARCHIVED -> DRAFT)
  if (/state.*transition|archived|lifecycle|illegal.*state/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[4];
  }
  // Barrier concurrency race conditions, duplicate writes, or SQL deadlocks
  if (/concurren|duplicate|race|deadlock|lock wait/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[5];
  }
  // Fail-open retired endpoints or 500 errors silently swallowed as 200 OK
  if (/swallow|empty 200|410|retired|fail-open/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[6];
  }
  // Unmasked PII, raw phone numbers, national IDs, or credentials in traces
  if (/unmasked|phone|idcard|password|secret|pii|sensitive/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[7];
  }
  // Frontend uncaught runtime exceptions, console errors, or blank DOM renders
  if (/console\.error|pageerror|blank screen|white screen|typeerror|dom/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[8];
  }
  // AI protocol JSON schema, SSE dedup, prompt-injection, or safe-view SQL redlines
  if (/lui-backend-action|sse|hallucinat|safe-view|prompt.*injection|ai/.test(hay)) {
    return CANONICAL_DEFECT_PATTERNS[9];
  }

  // Fallback by explicit defect category
  return (
    CANONICAL_DEFECT_PATTERNS.find((p) => p.category === input.category) ??
    CANONICAL_DEFECT_PATTERNS[0]
  );
}

/**
 * Strips leading HTTP method prefixes (`GET:`, `POST `) from Knowledge Graph
 * endpoint strings before generating homologous probe steps.
 */
function cleanEndpointPath(raw: string): string {
  const stripped = raw.trim().replace(/^(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*[:\s]\s*/i, '');
  return stripped.startsWith('/') ? stripped : `/${stripped}`;
}

/**
 * Self-evolving quality engine responsible for defect pattern seeding,
 * delta-debugging repro shrinking, fingerprint-deduplicated defect recording,
 * triage & live re-verification, homologous risk scanning, 12-mutant evaluation,
 * and deterministic release-gate decisions.
 */
export class QualityEvolutionEngine {
  private readonly db: PrismaClient;

  constructor(prismaClient: PrismaClient = prisma) {
    this.db = prismaClient;
  }

  /**
   * Seeds all 10 canonical Defect Patterns (§3.6) into Prisma `DefectPattern`
   * idempotently via `(projectId, signature)` upsert.
   */
  async seedDefaultDefectPatterns(
    projectId: string
  ): Promise<DefectPattern[]> {
    const results: DefectPattern[] = [];

    for (const pat of CANONICAL_DEFECT_PATTERNS) {
      try {
        const row = await this.db.defectPattern.upsert({
          where: {
            projectId_signature: {
              projectId,
              signature: pat.signature,
            },
          },
          create: {
            projectId,
            name: pat.name,
            signature: pat.signature,
            category: pat.category,
            description: pat.description,
            rootCauseTemplate: pat.rootCauseTemplate,
            preventionRule: pat.preventionRule,
            occurrenceCount: 0,
            metadataJson: {
              recommendedStrategy: pat.recommendedStrategy,
              canonical: true,
            } as Prisma.InputJsonValue,
          },
          update: {
            name: pat.name,
            category: pat.category,
            description: pat.description,
            rootCauseTemplate: pat.rootCauseTemplate,
            preventionRule: pat.preventionRule,
          },
        });
        results.push(row);
      } catch {
        // Offline fallback record when running in DB-free unit test environments
        results.push({
          id: `pat_${pat.signature.toLowerCase()}`,
          projectId,
          name: pat.name,
          signature: pat.signature,
          category: pat.category,
          description: pat.description,
          rootCauseTemplate: pat.rootCauseTemplate,
          preventionRule: pat.preventionRule,
          occurrenceCount: 0,
          lastSeenAt: null,
          source: 'CANONICAL',
          enabled: true,
          metadataJson: { recommendedStrategy: pat.recommendedStrategy },
          version: 1,
          createdAt: new Date(),
          updatedAt: new Date(),
        });
      }
    }

    return results;
  }

  /**
   * Delta-debugging repro shrinker exposed as an instance method.
   */
  async shrinkFailingDsl(
    dsl: TestDslDocument,
    reproduceFn: (candidate: TestDslDocument) => Promise<boolean> | boolean
  ): Promise<ShrinkDslResult> {
    return shrinkFailingDsl(dsl, reproduceFn);
  }

  /**
   * Correlates API traces + DB diffs + Playwright evidence + Knowledge Graph
   * code nodes -> confidence-scored root cause, deduplicates against active
   * `(projectId, fingerprint)` defects (updating existing rows instead of
   * inserting duplicates), persists full 18+ field evidence chain, and creates
   * a permanent regression `TestCase`.
   */
  async analyzeAndRecordDefect(
    input: AnalyzeDefectInput
  ): Promise<AnalyzeDefectResult> {
    const matchedPattern = classifyDefectPattern(input);
    const category: DefectCategory = input.category ?? matchedPattern.category;
    const severity: Severity =
      input.severity ??
      (category === 'SECURITY_PERMISSION' || category === 'DATA_INTEGRITY'
        ? 'CRITICAL'
        : 'HIGH');

    // 1. Optional Zeller delta-debugging repro shrinking
    let shrunkReproDsl: string | undefined;
    let regressionDsl: TestDslDocument | undefined;
    let reproducedVerified = false;

    if (input.failingDsl) {
      if (input.reproduceFn) {
        const stillFails = await input.reproduceFn(input.failingDsl);
        reproducedVerified = stillFails;
        if (stillFails) {
          const shrunk = await this.shrinkFailingDsl(
            input.failingDsl,
            input.reproduceFn
          );
          shrunkReproDsl = shrunk.shrunkDslYaml;
          regressionDsl = shrunk.shrunkDsl;
        } else {
          shrunkReproDsl = serializeTestDslToYaml(input.failingDsl);
          regressionDsl = input.failingDsl;
        }
      } else {
        shrunkReproDsl = serializeTestDslToYaml(input.failingDsl);
        regressionDsl = input.failingDsl;
      }
    }

    // 2. Correlate Knowledge Graph nodes for suspected code locations
    const suspectedCode: SuspectedCodeLocation[] = [];
    const traceStr = JSON.stringify(input.apiTrace ?? '');
    const urlMatches = [...traceStr.matchAll(/\/[a-zA-Z0-9_/-]{3,}/g)].map(
      (m) => m[0]
    );
    const searchKeywords = Array.from(
      new Set([
        ...urlMatches.slice(0, 4),
        ...input.title
          .split(/[^a-zA-Z0-9_/-]+/)
          .filter((tok) => tok.length >= 4)
          .slice(0, 5),
      ])
    );

    if (input.persist !== false) {
      try {
        const nodes = await this.db.knowledgeNode.findMany({
          where: { projectId: input.projectId },
          take: 150,
        });
        for (const node of nodes) {
          const nodeHay = `${node.label} ${node.key} ${node.filePath ?? ''} ${node.symbolName ?? ''}`.toLowerCase();
          const hit = searchKeywords.find((kw) => nodeHay.includes(kw.toLowerCase()));
          if (hit) {
            suspectedCode.push({
              nodeId: node.id,
              nodeType: node.nodeType,
              label: node.label,
              filePath: node.filePath,
              symbolName: node.symbolName,
              confidence: node.filePath ? 0.85 : 0.7,
              reason: `Correlated via token '${hit}' from defect trace`,
            });
          }
          if (suspectedCode.length >= 6) break;
        }
      } catch {
        // Offline / mock mode
      }
    }

    // 3. Multi-signal confidence aggregation & root-cause synthesis.
    // Base confidence starts at 0.55 (single oracle failure) and rises monotonically
    // as independent forensic signals corroborate the same root cause (capped at 0.98).
    let confidence = 0.55;
    const evidenceSignals: string[] = [];
    if (input.apiTrace) {
      confidence += 0.12;
      evidenceSignals.push('API trace');
    }
    if (input.dbDiff) {
      confidence += 0.12;
      evidenceSignals.push('DB diff');
    }
    if (input.screenshotUri || input.videoUri) {
      confidence += 0.06;
      evidenceSignals.push('Playwright visual artifact');
    }
    if (suspectedCode.length > 0) {
      confidence += 0.08;
      evidenceSignals.push(`${suspectedCode.length} Knowledge Graph symbol(s)`);
    }
    if (reproducedVerified) {
      confidence += 0.05;
      evidenceSignals.push('verified minimal repro');
    }
    confidence = Number(Math.min(0.98, confidence).toFixed(2));

    // Build deterministic baseline root cause first so defect persistence NEVER depends on LLM availability.
    const deterministicRootCause = [
      matchedPattern.rootCauseTemplate,
      `Correlated signals: ${evidenceSignals.length > 0 ? evidenceSignals.join(', ') : 'oracle assertion failure'}.`,
      `Expected: ${input.expectedBehavior}; Actual: ${input.actualBehavior}.`,
    ].join(' ');
    let rootCause = deterministicRootCause;
    let remediation: string | undefined = matchedPattern.preventionRule;
    let llmEnrichedByModel: string | undefined;

    // Optional REASONING-tier LLM root-cause & remediation enrichment when a remote model is active.
    // Wrapped safely in try/catch with deterministic fallback so defect persistence never fails.
    if (input.llmClient && input.llmClient.isRemoteActive()) {
      try {
        const enrichmentResp = await input.llmClient.completeJson<{
          rootCause?: string;
          remediation?: string;
          suggestedFix?: string;
          confidence?: number;
        }>({
          tier: 'REASONING',
          taskHint: 'defect-root-cause',
          maxTokens: 1200,
          temperature: 0.15,
          systemPrompt: [
            '你是资深全栈质量架构师与安全审计专家，负责依据自动化测试证据生成简洁精准的中文根因定位与修复建议。',
            '请严格仅输出合法 JSON 对象，禁止输出任何 Markdown 或多余解释：',
            '{"rootCause":"简洁精准的中文根因定位（指出可能缺失的权限守卫、校验逻辑或状态约束）","remediation":"具体可落地的中文代码修复与防回归建议","confidence":0.88}',
            '必须严格基于输入的缺陷标题、预期/实际行为、接口追踪与疑似代码符号进行分析，禁止虚构未出现的模块或文件。',
          ].join('\n'),
          userPrompt: JSON.stringify(
            {
              title: input.title,
              category,
              severity,
              oracleLayer: input.oracleLayer ?? 'API',
              matchedPattern: {
                signature: matchedPattern.signature,
                name: matchedPattern.name,
                rootCauseTemplate: matchedPattern.rootCauseTemplate,
              },
              expectedBehavior: input.expectedBehavior,
              actualBehavior: input.actualBehavior,
              affectedActors: input.affectedActors ?? [],
              serverLogSnippet: input.serverLogSnippet?.slice(0, 600),
              suspectedCode: suspectedCode.slice(0, 5).map((loc) => ({
                label: loc.label,
                filePath: loc.filePath,
                symbolName: loc.symbolName,
              })),
              apiTraceExcerpt: traceStr.slice(0, 800),
            },
            null,
            2
          ),
        });

        const aiRootCause =
          typeof enrichmentResp.data?.rootCause === 'string'
            ? enrichmentResp.data.rootCause.trim()
            : '';
        const aiRemediation =
          typeof enrichmentResp.data?.remediation === 'string'
            ? enrichmentResp.data.remediation.trim()
            : typeof enrichmentResp.data?.suggestedFix === 'string'
              ? enrichmentResp.data.suggestedFix.trim()
              : '';

        if (aiRootCause.length > 0 && !enrichmentResp.fallbackUsed) {
          rootCause = aiRemediation
            ? `${aiRootCause} 修复建议：${aiRemediation}`
            : aiRootCause;
          if (aiRemediation.length > 0) {
            remediation = aiRemediation;
          }
          llmEnrichedByModel = enrichmentResp.model;
          if (
            typeof enrichmentResp.data?.confidence === 'number' &&
            Number.isFinite(enrichmentResp.data.confidence) &&
            enrichmentResp.data.confidence > 0 &&
            enrichmentResp.data.confidence <= 1
          ) {
            confidence = Number(
              Math.min(0.98, Math.max(confidence, enrichmentResp.data.confidence)).toFixed(2)
            );
          }
        }
      } catch {
        // Fail-open to deterministic baseline root cause & prevention rule cleanly.
      }
    }

    // Detect whether this failure originated from an existing permanent regression
    // case (`isRegression === true` or `REG_*`) so we NEVER spawn nested REG_*
    // defects or recursive regression cases — instead merging into the parent defect.
    const regOrigin = extractRegressionOrigin(input);
    let isFromRegressionCase = regOrigin.isRegressionCase;
    let resolvedTestCaseId = regOrigin.testCaseId;
    let resolvedRegCode = regOrigin.regressionCode;
    let resolvedParentFp = regOrigin.parentDefectFingerprint;
    let resolvedFpPrefix = regOrigin.fingerprintPrefix;

    if (
      input.persist !== false &&
      input.testExecutionId &&
      typeof this.db.testExecution?.findUnique === 'function'
    ) {
      try {
        const execRow = await this.db.testExecution.findUnique({
          where: { id: input.testExecutionId },
          include: { testCase: true },
        });
        const tc = execRow?.testCase;
        if (tc) {
          resolvedTestCaseId = resolvedTestCaseId ?? tc.id;
          if (tc.isRegression || /^REG_/i.test(tc.code)) {
            isFromRegressionCase = true;
            resolvedRegCode = resolvedRegCode ?? tc.code;
            const m = /^REG_([A-Fa-f0-9]{8,})$/.exec(tc.code);
            if (m && !resolvedFpPrefix) {
              resolvedFpPrefix = m[1].toLowerCase();
            }
          }
          if (!resolvedParentFp && Array.isArray(tc.tagsJson)) {
            const defectTag = (tc.tagsJson as unknown[])
              .map(String)
              .find((t) => t.toLowerCase().startsWith('defect:'));
            if (defectTag) {
              resolvedParentFp = defectTag.slice('defect:'.length).trim().toLowerCase();
            }
          }
        }
      } catch {
        // Offline/mock Prisma client without testExecution table
      }
    }

    // Deterministic 24-hex fingerprint keyed by project + category + canonical pattern + normalized title.
    // For regression re-runs, anchor to the parent defect fingerprint (or unwrapped title) so
    // re-running `REG_*` never mints a distinct synthetic fingerprint.
    const normalizedTitleForFp = isFromRegressionCase
      ? stripRegressionTitleWrappers(input.title) || input.title
      : input.title;
    const computedFingerprint = createHash('sha256')
      .update(
        `${input.projectId}:${category}:${matchedPattern.signature}:${normalizedTitleForFp.toLowerCase().trim()}`
      )
      .digest('hex')
      .slice(0, 24);
    let effectiveFingerprint =
      isFromRegressionCase && resolvedParentFp
        ? resolvedParentFp
        : computedFingerprint;

    // 4. Build permanent regression TestCase DSL (skipped for already-regression cases
    // once their parent defect is resolved). Always embed `defectFingerprint` in metadata
    // so downstream re-executions can reliably trace back to the parent defect.
    const regressionCode =
      isFromRegressionCase && resolvedRegCode
        ? resolvedRegCode
        : `REG_${effectiveFingerprint.slice(0, 12).toUpperCase()}`;
    const cleanRegressionTitle = stripRegressionTitleWrappers(input.title) || input.title;
    const regDsl: TestDslDocument = regressionDsl
      ? {
          ...regressionDsl,
          id: regressionCode,
          name: `[Regression] ${cleanRegressionTitle}`,
          tags: Array.from(
            new Set([
              ...(regressionDsl.tags ?? []),
              'regression',
              `defect:${effectiveFingerprint}`,
            ])
          ),
          metadata: {
            ...(regressionDsl.metadata ?? {}),
            defectFingerprint: effectiveFingerprint,
          },
        }
      : {
          id: regressionCode,
          version: '1.0',
          name: `[Regression] ${cleanRegressionTitle}`,
          description: `Permanent regression case generated for defect ${effectiveFingerprint}: ${rootCause}`,
          tags: ['regression', `category:${category}`, `defect:${effectiveFingerprint}`],
          strategy: 'WORKFLOW_JOURNEY',
          priority: severity === 'CRITICAL' ? 'P0' : 'P1',
          requirements: [],
          rules: [],
          actors: [],
          fixtures: [],
          variables: {},
          steps: [
            {
              id: 'reg_probe_1',
              action: 'api.get',
              params: { path: urlMatches[0] ?? '/api/v1/health' },
              saveAs: 'regResp',
            },
          ],
          assertions: [
            {
              id: 'reg_assert_1',
              type: 'lt',
              layer: input.oracleLayer ?? 'API',
              priority: severity === 'CRITICAL' ? 'P0' : 'P1',
              target: '${regResp.statusCode}',
              expected: 500,
              hardFail: true,
            },
          ],
          cleanup: [],
          metadata: { defectFingerprint: effectiveFingerprint },
        };

    const regDslYaml = serializeTestDslToYaml(regDsl);
    const compiledRegPlan = compileTestDsl(regDsl, { strictBindings: false });

    let defectRecord: Defect | undefined;
    let regressionTestCaseId: string | undefined = resolvedTestCaseId;
    let finalRegressionCode = regressionCode;
    let deduplicated = false;
    let occurrenceCount = 1;

    if (input.persist !== false) {
      try {
        // Ensure canonical DefectPattern exists and bump cross-run occurrence counter
        const patternRow = await this.db.defectPattern.upsert({
          where: {
            projectId_signature: {
              projectId: input.projectId,
              signature: matchedPattern.signature,
            },
          },
          create: {
            projectId: input.projectId,
            name: matchedPattern.name,
            signature: matchedPattern.signature,
            category: matchedPattern.category,
            description: matchedPattern.description,
            rootCauseTemplate: matchedPattern.rootCauseTemplate,
            preventionRule: matchedPattern.preventionRule,
            occurrenceCount: 1,
            lastSeenAt: new Date(),
          },
          update: {
            occurrenceCount: { increment: 1 },
            lastSeenAt: new Date(),
          },
        });

        // 5a. Recursive Regression-Case Guard:
        // If this failure came from an existing permanent `REG_*` case, locate its
        // parent `Defect` via `regressionTestCaseId`, exact parent fingerprint, or
        // `REG_<12HEX>` fingerprint prefix and merge directly in place — NEVER
        // creating a duplicate defect or nested `REG_*` test case.
        let parentDefectForRegression: Defect | null = null;
        if (isFromRegressionCase) {
          if (
            !resolvedTestCaseId &&
            resolvedRegCode &&
            typeof this.db.testCase?.findUnique === 'function'
          ) {
            const existingTc = await this.db.testCase
              .findUnique({
                where: {
                  projectId_code_version: {
                    projectId: input.projectId,
                    code: resolvedRegCode,
                    version: 1,
                  },
                },
              })
              .catch(() => null);
            if (existingTc) {
              resolvedTestCaseId = existingTc.id;
            }
          }

          if (resolvedTestCaseId) {
            parentDefectForRegression = await this.db.defect.findFirst({
              where: {
                projectId: input.projectId,
                regressionTestCaseId: resolvedTestCaseId,
              },
              orderBy: { createdAt: 'asc' },
            });
          }
          if (!parentDefectForRegression && resolvedParentFp) {
            parentDefectForRegression = await this.db.defect.findFirst({
              where: {
                projectId: input.projectId,
                fingerprint: resolvedParentFp,
              },
              orderBy: { createdAt: 'asc' },
            });
          }
          if (!parentDefectForRegression && resolvedFpPrefix) {
            parentDefectForRegression = await this.db.defect.findFirst({
              where: {
                projectId: input.projectId,
                fingerprint: { startsWith: resolvedFpPrefix },
              },
              orderBy: { createdAt: 'asc' },
            });
          }
        }

        if (parentDefectForRegression) {
          // Reuse parent defect identity & regression case without minting any nested REG_* row
          effectiveFingerprint = parentDefectForRegression.fingerprint;
          regressionTestCaseId =
            parentDefectForRegression.regressionTestCaseId ?? resolvedTestCaseId;
          finalRegressionCode =
            resolvedRegCode ?? `REG_${effectiveFingerprint.slice(0, 12).toUpperCase()}`;

          const { updateData, occurrenceMeta } = mergeDefectOccurrence(
            parentDefectForRegression,
            {
              testRunId: input.testRunId,
              testExecutionId: input.testExecutionId,
              defectPatternId: patternRow.id,
              actualBehavior: input.actualBehavior,
              // Preserve the parent defect's existing minimal repro rather than replacing with wrapper DSL
              shrunkReproDsl: parentDefectForRegression.shrunkReproDsl ?? shrunkReproDsl,
              screenshotUri: input.screenshotUri,
              videoUri: input.videoUri,
              apiTrace: input.apiTrace,
              dbDiff: input.dbDiff,
              serverLogSnippet: input.serverLogSnippet,
              traceId: input.traceId,
              suspectedCode,
              rootCause,
              confidence,
              regressionTestCaseId,
              reproducedVerified: true,
              affectedActors: input.affectedActors,
              evidenceUris: input.evidenceUris,
            }
          );

          // If the parent defect was previously marked FIXED, a failing regression run reopens it
          if (parentDefectForRegression.status === 'FIXED') {
            updateData.status = 'OPEN';
          }

          defectRecord = await this.db.defect.update({
            where: { id: parentDefectForRegression.id },
            data: updateData,
          });
          deduplicated = true;
          occurrenceCount = occurrenceMeta.occurrenceCount;
        } else {
          // Upsert permanent regression TestCase keyed by (projectId, code, version=1).
          // When this input itself was already a regression case whose parent defect was
          // purged, reuse the existing TestCase rather than spawning a nested REG_* case.
          const existingReg = await this.db.testCase.findUnique({
            where: {
              projectId_code_version: {
                projectId: input.projectId,
                code: regDsl.id,
                version: 1,
              },
            },
          });

          const regTc = existingReg
            ? isFromRegressionCase
              ? existingReg
              : await this.db.testCase.update({
                  where: { id: existingReg.id },
                  data: {
                    dslYaml: regDslYaml,
                    dslJson: regDsl as unknown as Prisma.InputJsonValue,
                    compiledPlanJson: compiledRegPlan as unknown as Prisma.InputJsonValue,
                    frozenExpectationHash: compiledRegPlan.frozenExpectationHash,
                    isRegression: true,
                  },
                })
            : await this.db.testCase.create({
                data: {
                  projectId: input.projectId,
                  code: regDsl.id,
                  name: regDsl.name,
                  description: regDsl.description,
                  dslYaml: regDslYaml,
                  dslJson: regDsl as unknown as Prisma.InputJsonValue,
                  compiledPlanJson: compiledRegPlan as unknown as Prisma.InputJsonValue,
                  frozenExpectationHash: compiledRegPlan.frozenExpectationHash,
                  strategy: regDsl.strategy ?? 'WORKFLOW_JOURNEY',
                  priority: regDsl.priority,
                  tagsJson: regDsl.tags as unknown as Prisma.InputJsonValue,
                  isRegression: true,
                },
              });
          regressionTestCaseId = regTc.id;
          finalRegressionCode = regTc.code;

          // 5b. Fingerprint Deduplication Guard:
          // Check for an active defect with identical (projectId, fingerprint) BEFORE creating a new row!
          const existingActiveDefect = await this.db.defect.findFirst({
            where: {
              projectId: input.projectId,
              fingerprint: effectiveFingerprint,
              status: { in: [...ACTIVE_DEFECT_STATUSES] },
            },
          });

          if (existingActiveDefect) {
            const { updateData, occurrenceMeta } = mergeDefectOccurrence(
              existingActiveDefect,
              {
                testRunId: input.testRunId,
                testExecutionId: input.testExecutionId,
                defectPatternId: patternRow.id,
                actualBehavior: input.actualBehavior,
                shrunkReproDsl: shrunkReproDsl ?? regDslYaml,
                screenshotUri: input.screenshotUri,
                videoUri: input.videoUri,
                apiTrace: input.apiTrace,
                dbDiff: input.dbDiff,
                serverLogSnippet: input.serverLogSnippet,
                traceId: input.traceId,
                suspectedCode,
                rootCause,
                confidence,
                regressionTestCaseId,
                reproducedVerified,
                affectedActors: input.affectedActors,
                evidenceUris: input.evidenceUris,
              }
            );

            defectRecord = await this.db.defect.update({
              where: { id: existingActiveDefect.id },
              data: updateData,
            });
            deduplicated = true;
            occurrenceCount = occurrenceMeta.occurrenceCount;
          } else {
            // Brand-new active defect -> initialize `_occurrence` envelope inside `apiTraceJson`
            const nowIso = new Date().toISOString();
            const initialOccurrence: DefectOccurrenceMeta = {
              occurrenceCount: 1,
              firstSeenAt: nowIso,
              lastSeenAt: nowIso,
              seenRunIds: input.testRunId ? [input.testRunId] : [],
            };
            const initialApiTrace: Record<string, unknown> = {
              ...normalizeApiTraceEnvelope(input.apiTrace),
              _occurrence: initialOccurrence,
              ...(llmEnrichedByModel
                ? {
                    _llmEnrichment: {
                      model: llmEnrichedByModel,
                      remediation,
                    },
                  }
                : {}),
            };

            defectRecord = await this.db.defect.create({
              data: {
                projectId: input.projectId,
                testRunId: input.testRunId ?? null,
                testExecutionId: input.testExecutionId ?? null,
                defectPatternId: patternRow.id,
                fingerprint: effectiveFingerprint,
                title: input.title,
                description: input.description ?? matchedPattern.description,
                category,
                severity,
                status: 'OPEN',
                oracleLayer: input.oracleLayer ?? 'API',
                expectedBehavior: input.expectedBehavior,
                actualBehavior: input.actualBehavior,
                rawStepsJson: (input.rawSteps ?? input.failingDsl?.steps ?? []) as Prisma.InputJsonValue,
                shrunkReproDsl: shrunkReproDsl ?? regDslYaml,
                screenshotUri: input.screenshotUri ?? null,
                videoUri: input.videoUri ?? null,
                apiTraceJson: initialApiTrace as Prisma.InputJsonValue,
                dbDiffJson: (input.dbDiff ?? null) as Prisma.InputJsonValue,
                serverLogSnippet: input.serverLogSnippet ?? null,
                traceId: input.traceId ?? null,
                suspectedCodeJson: suspectedCode as unknown as Prisma.InputJsonValue,
                rootCause,
                confidence,
                regressionTestCaseId,
                reproducedVerified,
                reproCommand: `pnpm aqa test --case ${finalRegressionCode} --project ${input.projectId}`,
                affectedActorsJson: (input.affectedActors ?? []) as Prisma.InputJsonValue,
                evidenceUrisJson: (input.evidenceUris ?? []) as Prisma.InputJsonValue,
              },
            });
          }
        }
      } catch {
        // Allow offline/unit-test usage without crashing on unavailable DB
      }
    }

    return {
      defectId: defectRecord?.id,
      fingerprint: effectiveFingerprint,
      deduplicated,
      occurrenceCount,
      category,
      severity,
      matchedPatternSignature: matchedPattern.signature,
      rootCause,
      remediation,
      ...(llmEnrichedByModel ? { llmEnrichedByModel } : {}),
      confidence,
      suspectedCode,
      shrunkReproDsl: defectRecord?.shrunkReproDsl ?? shrunkReproDsl ?? regDslYaml,
      regressionTestCaseId,
      regressionTestCode: finalRegressionCode,
      reproducedVerified,
      defectRecord,
    };
  }

  /**
   * Validates and persists a defect triage transition (status, severity,
   * assignee, and timestamped triage audit history).
   *
   * @param defectId Target Prisma `Defect.id`.
   * @param patch Requested triage updates.
   * @throws {Error} When the defect does not exist or `patch.status` is invalid.
   */
  async triageDefect(
    defectId: string,
    patch: TriageDefectPatch
  ): Promise<TriageDefectResult> {
    if (
      patch.status !== undefined &&
      !(ALLOWED_DEFECT_STATUSES as readonly string[]).includes(patch.status)
    ) {
      throw new Error(
        `Invalid defect status '${patch.status}'. Allowed statuses: ${ALLOWED_DEFECT_STATUSES.join(', ')}`
      );
    }

    const existing = await this.db.defect.findUnique({
      where: { id: defectId },
    });
    if (!existing) {
      throw new Error(`Defect '${defectId}' not found`);
    }

    const nextStatus = patch.status ?? existing.status;
    const nextSeverity = patch.severity ?? existing.severity;
    const prevMeta = extractDefectOccurrenceMeta(existing);

    const triageEntry: DefectTriageEntry = {
      timestamp: new Date().toISOString(),
      fromStatus: existing.status,
      toStatus: nextStatus,
      fromSeverity: existing.severity,
      toSeverity: nextSeverity,
      note: patch.triageNote,
      assignee: patch.assignee ?? prevMeta.assignee,
      triagedBy: patch.triagedBy ?? 'operator',
    };

    const updatedEnv: Record<string, unknown> = {
      ...normalizeApiTraceEnvelope(existing.apiTraceJson),
      _occurrence: prevMeta.occurrence,
      _triageHistory: [...prevMeta.triageHistory, triageEntry],
      ...(triageEntry.assignee ? { _assignee: triageEntry.assignee } : {}),
      ...(prevMeta.lastReverify ? { _lastReverify: prevMeta.lastReverify } : {}),
    };

    const updated = await this.db.defect.update({
      where: { id: defectId },
      data: {
        status: nextStatus,
        severity: nextSeverity,
        apiTraceJson: updatedEnv as Prisma.InputJsonValue,
        version: existing.version + 1,
      },
    });

    return {
      defect: updated,
      triageEntry,
      metadata: extractDefectOccurrenceMeta(updated),
    };
  }

  /**
   * Live regression re-verification for a recorded defect:
   * resolves the defect's linked `regressionTestCaseId` (or compiles its
   * `shrunkReproDsl`), executes the compiled plan through `options.executePlanFn`,
   * updates `reproducedVerified` and `_lastReverify` metadata, and computes an
   * `autoSuggestedStatus` (`FIXED` on pass, `CONFIRMED` on failure).
   */
  async reverifyDefect(
    defectId: string,
    options: ReverifyDefectOptions
  ): Promise<ReverifyDefectResult> {
    const defect = await this.db.defect.findUnique({
      where: { id: defectId },
      include: { regressionTestCase: true },
    });
    if (!defect) {
      throw new Error(`Defect '${defectId}' not found`);
    }

    // Resolve an executable CompiledExecutionPlan from linked regression TestCase or shrunkReproDsl.
    // Precedence: pre-compiled plan JSON -> raw DSL JSON -> DSL YAML -> Defect.shrunkReproDsl YAML.
    let compiledPlan: CompiledExecutionPlan | undefined;
    const regCase = defect.regressionTestCase;
    if (regCase?.compiledPlanJson && typeof regCase.compiledPlanJson === 'object') {
      const candidate = regCase.compiledPlanJson as unknown as CompiledExecutionPlan;
      if (candidate.frozenExpectationHash && Array.isArray(candidate.steps)) {
        compiledPlan = candidate;
      }
    }
    if (!compiledPlan && regCase?.dslJson) {
      compiledPlan = compileTestDsl(regCase.dslJson, { strictBindings: false });
    }
    if (!compiledPlan && regCase?.dslYaml) {
      compiledPlan = compileTestDsl(parseTestDsl(regCase.dslYaml), {
        strictBindings: false,
      });
    }
    if (!compiledPlan && defect.shrunkReproDsl) {
      compiledPlan = compileTestDsl(parseTestDsl(defect.shrunkReproDsl), {
        strictBindings: false,
      });
    }
    if (!compiledPlan) {
      throw new Error(
        `Defect '${defectId}' has neither a linked regression TestCase nor a compilable shrunkReproDsl`
      );
    }

    const execOutcome = await options.executePlanFn(compiledPlan, {
      targetProfile: options.targetProfile,
      projectId: defect.projectId,
      testCaseId: defect.regressionTestCaseId ?? undefined,
    });

    const passed = execOutcome.verdict === 'PASSED';
    const stillReproduces = execOutcome.verdict === 'FAILED';
    const autoSuggestedStatus: DefectStatus = passed
      ? 'FIXED'
      : stillReproduces
        ? 'CONFIRMED'
        : ((ALLOWED_DEFECT_STATUSES as readonly string[]).includes(defect.status)
            ? (defect.status as DefectStatus)
            : 'OPEN');

    const lastReverify: DefectReverifyMeta = {
      verifiedAt: new Date().toISOString(),
      verdict: execOutcome.verdict,
      passed,
      executionId: execOutcome.executionId,
      autoSuggestedStatus,
    };

    const prevMeta = extractDefectOccurrenceMeta(defect);
    const updatedEnv: Record<string, unknown> = {
      ...normalizeApiTraceEnvelope(defect.apiTraceJson),
      _occurrence: prevMeta.occurrence,
      _triageHistory: prevMeta.triageHistory,
      _lastReverify: lastReverify,
      ...(prevMeta.assignee ? { _assignee: prevMeta.assignee } : {}),
    };

    const updatedDefect = await this.db.defect.update({
      where: { id: defect.id },
      data: {
        // reproducedVerified reflects whether the failure still actively reproduces
        reproducedVerified: stillReproduces
          ? true
          : passed
            ? false
            : defect.reproducedVerified,
        ...(options.autoUpdateStatus && passed ? { status: 'FIXED' } : {}),
        apiTraceJson: updatedEnv as Prisma.InputJsonValue,
        version: defect.version + 1,
      },
    });

    return {
      defect: updatedDefect,
      verdict: execOutcome.verdict,
      passed,
      executionId: execOutcome.executionId,
      assertionResults: execOutcome.assertionResults ?? [],
      autoSuggestedStatus,
      compiledPlanId: compiledPlan.planId,
    };
  }

  /**
   * Scans the project's Knowledge Graph for homologous endpoints/routes
   * sharing the same risk signature as `defectCategory` (and optional
   * `affectedModule` scope), synthesizing ready-to-compile, collision-free
   * homologous probe DSL tests (`HOM_*`).
   */
  async scanHomologousRisks(
    projectId: string,
    defectCategory: DefectCategory,
    options?: {
      affectedModule?: string;
      scopeFingerprint?: string;
      targetProfile?: TargetProfile;
      maxTargets?: number;
    }
  ): Promise<HomologousScanResult> {
    const targets: HomologousRiskTarget[] = [];
    const maxTargets = Math.max(1, options?.maxTargets ?? 10);

    const categoryMatcher: Record<DefectCategory, RegExp> = {
      SECURITY_PERMISSION: /admin|role|user|permission|dept|company|tenant|export|salary|audit|rate/i,
      DATA_INTEGRITY: /profit|revenue|cost|amount|budget|ledger|report|finance|summary|kpi/i,
      CONCURRENCY_RACE: /create|submit|approve|pay|transfer|update|import|save|post|put/i,
      BUSINESS_RULE_VIOLATION: /status|state|approve|cancel|archive|calc|rate|margin/i,
      API_CONTRACT: /api|v1|list|detail|query|search/i,
      UI_UX: /page|route|dashboard|table|form|drawer|modal/i,
      AI_HALLUCINATION_DRIFT: /ai|chat|copilot|agent|stream|sse|query|sql/i,
      FUNCTIONAL: /api|page|route|service/i,
      PERFORMANCE_RELIABILITY: /export|report|list|search|batch/i,
      INFRA_ENVIRONMENT: /health|config|env|webhook|openapi/i,
    };

    const re = categoryMatcher[defectCategory] ?? /api|page/i;
    const moduleTokens = (options?.affectedModule ?? '')
      .toLowerCase()
      .split(/[^a-z0-9\u4e00-\u9fa5]+/)
      .filter((t) => t.length >= 2);

    try {
      const nodes = await this.db.knowledgeNode.findMany({
        where: {
          projectId,
          nodeType: {
            in: ['API_ENDPOINT', 'API', 'ENDPOINT', 'PAGE', 'ROUTE', 'CONTROLLER'],
          },
        },
        take: 150,
      });

      const scoredTargets: Array<{ score: number; target: HomologousRiskTarget }> = [];
      const seenPaths = new Set<string>();

      for (const n of nodes) {
        const props = (n.propertiesJson ?? {}) as Record<string, unknown>;
        const rawPath = String(props.path ?? props.route ?? n.label);
        const pathOrRoute = cleanEndpointPath(rawPath);
        // Skip unresolved parameterized paths that cannot be probed directly without IDs
        if (/\{[^}]+\}|:[a-zA-Z_]/.test(pathOrRoute)) continue;
        if (seenPaths.has(pathOrRoute)) continue;

        const hay = `${pathOrRoute} ${n.label} ${n.filePath ?? ''}`;
        const lowerHay = hay.toLowerCase();
        const matchesModule =
          moduleTokens.length > 0 && moduleTokens.some((tok) => lowerHay.includes(tok));
        const matchesCategory = re.test(hay);

        if (matchesModule || matchesCategory) {
          seenPaths.add(pathOrRoute);
          const score = (matchesModule ? 20 : 0) + (matchesCategory ? 10 : 0);
          scoredTargets.push({
            score,
            target: {
              nodeId: n.id,
              nodeType: n.nodeType,
              label: n.label,
              pathOrRoute,
              filePath: n.filePath,
              riskReason: matchesModule
                ? `Homologous ${n.nodeType} in module '${options?.affectedModule}' matching '${defectCategory}' risk`
                : `Homologous ${n.nodeType} matching '${defectCategory}' risk signature`,
            },
          });
        }
      }

      scoredTargets.sort((a, b) => b.score - a.score || a.target.pathOrRoute.localeCompare(b.target.pathOrRoute));
      for (const item of scoredTargets.slice(0, maxTargets)) {
        targets.push(item.target);
      }
    } catch {
      // Offline mode
    }

    const primaryAuthActor = options?.targetProfile?.actors.find(
      (a) => a.authStrategy && a.authStrategy.type !== 'none'
    );
    const scopeSuffix = options?.scopeFingerprint
      ? `_${options.scopeFingerprint.slice(0, 6).toUpperCase()}`
      : '';

    const generatedTests = targets.map((t, idx) => {
      const code = `HOM_${defectCategory.slice(0, 6)}${scopeSuffix}_${idx + 1}`;
      const isUiNode = t.nodeType === 'PAGE' || t.nodeType === 'ROUTE';
      const steps: TestStep[] = [];
      if (!isUiNode && primaryAuthActor) {
        steps.push({
          id: `hom_auth_${idx + 1}`,
          action: 'actor.login',
          actor: primaryAuthActor.id,
          params: { actor: primaryAuthActor.id },
          saveAs: 'authSession',
        });
      }
      steps.push({
        id: `hom_step_${idx + 1}`,
        action: isUiNode ? 'browser.goto' : 'api.get',
        ...(!isUiNode && primaryAuthActor ? { actor: primaryAuthActor.id } : {}),
        params: { path: t.pathOrRoute, url: t.pathOrRoute },
        saveAs: 'homResp',
      });

      const dsl: TestDslDocument = {
        id: code,
        version: '1.0',
        name: `Homologous Risk Probe [${defectCategory}]: ${t.pathOrRoute}`,
        description: t.riskReason,
        tags: [
          'homologous-risk',
          `category:${defectCategory}`,
          ...(options?.affectedModule ? [`module:${options.affectedModule}`] : []),
        ],
        strategy:
          defectCategory === 'SECURITY_PERMISSION'
            ? 'SECURITY_ABUSE'
            : defectCategory === 'CONCURRENCY_RACE'
              ? 'CONCURRENCY_CHAOS'
              : 'CONTRACT_SCHEMA',
        priority: defectCategory === 'SECURITY_PERMISSION' ? 'P0' : 'P1',
        requirements: [],
        rules: [],
        actors: primaryAuthActor
          ? [{ id: primaryAuthActor.id, role: primaryAuthActor.role, tenantId: primaryAuthActor.tenantId, permissions: [] }]
          : [],
        fixtures: [],
        variables: {},
        steps,
        assertions: [
          {
            id: `hom_assert_${idx + 1}`,
            type: 'lt',
            layer: defectCategory === 'SECURITY_PERMISSION' ? 'SECURITY_PERMISSION' : 'API',
            priority: 'P1',
            target: isUiNode ? '${homResp.status}' : '${homResp.statusCode}',
            expected: 500,
            hardFail: true,
          },
        ],
        cleanup: [],
        metadata: {
          homologousNodeId: t.nodeId,
          ...(options?.affectedModule ? { affectedModule: options.affectedModule } : {}),
        },
      };

      const compiled = compileTestDsl(dsl, { strictBindings: false });
      return {
        code,
        name: dsl.name,
        frozenExpectationHash: compiled.frozenExpectationHash,
        dslYaml: serializeTestDslToYaml(dsl),
        dsl,
      };
    });

    return {
      projectId,
      defectCategory,
      homologousTargets: targets,
      generatedTests,
    };
  }

  /**
   * Records a manually entered historical defect and executes the 3-step
   * recurrence-prevention closed loop (`DefectPattern` memory -> permanent
   * `REG_*` regression `TestCase` -> collision-free `HOM_*` homologous probes).
   */
  async recordManualHistoricalDefect(
    input: RecordManualHistoricalDefectInput
  ): Promise<RecordManualHistoricalDefectResult> {
    return executeRecordManualHistoricalDefect(
      this.db,
      input,
      (projectId, category, opts) => this.scanHomologousRisks(projectId, category, opts)
    );
  }

  /**
   * Bulk-imports historical defects from an array, structured batch payload, or
   * JSON/YAML string, deduplicating existing defects and generating reusable
   * prevention patterns, regression guards, and homologous probes.
   */
  async batchImportHistoricalDefects(
    projectId: string,
    items: BatchImportHistoricalDefectsPayload,
    options: BatchImportHistoricalDefectsOptions = {}
  ): Promise<BatchImportHistoricalDefectsResult> {
    return executeBatchImportHistoricalDefects(
      this.db,
      projectId,
      items,
      options,
      (pid, category, opts) => this.scanHomologousRisks(pid, category, opts)
    );
  }

  /**
   * Creates or updates a human-authored custom `DefectPattern` (`source = 'MANUAL'`).
   */
  async createCustomDefectPattern(
    projectId: string,
    input: ManualDefectPatternInput
  ): Promise<DefectPattern> {
    return executeCreateCustomDefectPattern(this.db, projectId, input);
  }

  /**
   * Updates an existing `DefectPattern` (e.g. toggling `enabled` or editing `preventionRule`).
   */
  async updateDefectPattern(
    patternId: string,
    patch: UpdateDefectPatternPatch
  ): Promise<DefectPattern> {
    return executeUpdateDefectPattern(this.db, patternId, patch);
  }

  /**
   * Deletes a custom `DefectPattern`, rejecting deletion of built-in `CANONICAL` patterns.
   */
  async deleteDefectPattern(
    patternId: string
  ): Promise<{ deleted: true; id: string; signature: string }> {
    return executeDeleteDefectPattern(this.db, patternId);
  }

  /**
   * Aggregates project-wide historical defect prevention telemetry (manual vs auto
   * defects, active patterns, permanent regression pass rate, and homologous probes).
   */
  async getHistoricalDefectPreventionSummary(
    projectId: string
  ): Promise<HistoricalDefectPreventionSummary> {
    return executeGetHistoricalDefectPreventionSummary(this.db, projectId);
  }

  /**
   * Executes all 12 business-semantic mutants over compiled project test plans,
   * computes the exact Kill Score & surviving blind spots, and persists a
   * `MutationRun` snapshot into PostgreSQL.
   */
  async runBusinessMutationEvaluation(input: {
    projectId: string;
    testRunId?: string;
    targetProfile?: TargetProfile;
    testCases?: readonly CompiledExecutionPlan[];
    targetScope?: string;
    persist?: boolean;
  }): Promise<MutationEvaluationRunResult> {
    let plans: CompiledExecutionPlan[] = [...(input.testCases ?? [])];

    if (plans.length === 0 && input.persist !== false) {
      try {
        const dbCases = await this.db.testCase.findMany({
          where: { projectId: input.projectId, status: 'ACTIVE' },
          take: 100,
        });
        for (const tc of dbCases) {
          if (tc.compiledPlanJson && typeof tc.compiledPlanJson === 'object') {
            plans.push(tc.compiledPlanJson as unknown as CompiledExecutionPlan);
          } else if (tc.dslJson) {
            plans.push(compileTestDsl(tc.dslJson, { strictBindings: false }));
          }
        }
      } catch {
        // Offline mode
      }
    }

    const mutants = BUILTIN_BUSINESS_MUTANTS.map((m) => {
      const killedByTestIds = plans
        .filter((plan) => m.detectFn(plan))
        .map((plan) => plan.dslId);
      const status: 'KILLED' | 'SURVIVED' =
        killedByTestIds.length > 0 ? 'KILLED' : 'SURVIVED';
      return {
        mutantId: m.id,
        name: m.name,
        category: m.category,
        status,
        killedByTestIds,
        blindSpotReason:
          status === 'SURVIVED'
            ? `Test suite lacks verification killing mutant '${m.name}'`
            : undefined,
      };
    });

    const totalMutants = mutants.length;
    const killedMutants = mutants.filter((m) => m.status === 'KILLED').length;
    const survivedMutants = mutants.filter((m) => m.status === 'SURVIVED').length;
    const timeoutMutants = 0;
    const equivalentMutants = 0;
    const mutationScore =
      totalMutants === 0
        ? 0
        : Number(((killedMutants / totalMutants) * 100).toFixed(2));

    const survivingBlindSpots = mutants
      .filter((m) => m.status === 'SURVIVED')
      .map((m) => {
        const def = BUILTIN_BUSINESS_MUTANTS.find((b) => b.id === m.mutantId);
        return {
          mutantId: m.mutantId,
          category: m.category,
          description: def?.description ?? m.name,
        };
      });

    let mutationRunId: string | undefined;
    if (input.persist !== false) {
      try {
        const now = new Date();
        const row = await this.db.mutationRun.create({
          data: {
            projectId: input.projectId,
            testRunId: input.testRunId ?? null,
            targetScope:
              input.targetScope ??
              input.targetProfile?.project.slug ??
              'business-semantic-mutants',
            totalMutants,
            killedMutants,
            survivedMutants,
            timeoutMutants,
            equivalentMutants,
            mutationScore,
            mutantsJson: {
              mutants,
              survivingBlindSpots,
            } as unknown as Prisma.InputJsonValue,
            status: 'COMPLETED',
            startedAt: now,
            finishedAt: now,
          },
        });
        mutationRunId = row.id;
      } catch {
        // Offline mode
      }
    }

    return {
      mutationRunId,
      totalMutants,
      killedMutants,
      survivedMutants,
      timeoutMutants,
      equivalentMutants,
      mutationScore,
      mutants,
      survivingBlindSpots,
    };
  }

  /**
   * Computes deterministic Release Gate verdict (`ALLOW | WARN | BLOCK`) and
   * weighted quality/risk score from active deduplicated defects, P0 failures,
   * 14-dimension coverage, Expected-vs-Actual rule drift, and mutation score,
   * persisting the resulting `ReleaseDecision` row.
   */
  async evaluateReleaseDecision(
    projectId: string,
    testRunId?: string,
    thresholds: Partial<ReleaseGateThresholds> = {},
    persist = true
  ): Promise<ReleaseGateEvaluationResult> {
    const gate: ReleaseGateThresholds = {
      maxCriticalDefects: thresholds.maxCriticalDefects ?? 0,
      maxHighDefects: thresholds.maxHighDefects ?? 2,
      minRequirementCoverage: thresholds.minRequirementCoverage ?? 70,
      minRuleCoverage: thresholds.minRuleCoverage ?? 70,
      minMutationScore: thresholds.minMutationScore ?? 60,
      blockOnP0Failure: thresholds.blockOnP0Failure ?? true,
      blockOnRuleDrift: thresholds.blockOnRuleDrift ?? false,
    };

    let openDefects: Array<{ id: string; title: string; severity: string; category: string }> = [];
    let latestCoverage = {
      overallScore: 0,
      requirementCoverage: 0,
      businessRuleCoverage: 0,
      mutationScore: 0,
    };
    let latestMutationScore = 0;
    let totalRules = 0;
    let driftedRules = 0;
    let unapprovedRules = 0;
    let p0ExecutionFailures = 0;
    let securityAuditSummary: ReleaseGateEvaluationResult['securityAuditSummary'];

    try {
      const [defects, covSnap, mutRun, rules, failedExecs, latestSecAudit] = await Promise.all([
        this.db.defect.findMany({
          where: {
            projectId,
            // Include IN_PROGRESS alongside OPEN/TRIAGED/CONFIRMED so unresolved work still gates release
            status: { in: ['OPEN', 'TRIAGED', 'CONFIRMED', 'IN_PROGRESS'] },
          },
          select: { id: true, title: true, severity: true, category: true },
        }),
        this.db.coverageSnapshot.findFirst({
          where: testRunId ? { projectId, testRunId } : { projectId },
          orderBy: { createdAt: 'desc' },
        }),
        this.db.mutationRun.findFirst({
          where: { projectId },
          orderBy: { createdAt: 'desc' },
        }),
        this.db.businessRule.findMany({
          where: { projectId },
          select: { driftStatus: true, approvalStatus: true },
        }),
        testRunId
          ? this.db.testExecution.findMany({
              where: { testRunId, verdict: 'FAILED' },
              include: { testCase: { select: { priority: true } } },
            })
          : Promise.resolve([]),
        typeof this.db.securityAuditRun?.findFirst === 'function'
          ? this.db.securityAuditRun
              .findFirst({
                where: testRunId ? { projectId, testRunId } : { projectId },
                orderBy: { createdAt: 'desc' },
              })
              .catch(() => null)
          : Promise.resolve(null),
      ]);

      openDefects = defects;
      if (covSnap) {
        latestCoverage = {
          overallScore: covSnap.overallScore,
          requirementCoverage: covSnap.requirementCoverage,
          businessRuleCoverage: covSnap.businessRuleCoverage,
          mutationScore: covSnap.mutationScore,
        };
      }
      latestMutationScore = mutRun?.mutationScore ?? latestCoverage.mutationScore;
      latestCoverage.mutationScore = latestMutationScore;
      totalRules = rules.length;
      driftedRules = rules.filter((r) => r.driftStatus !== 'IN_SYNC').length;
      unapprovedRules = rules.filter(
        (r) => r.approvalStatus === 'DRAFT' || r.approvalStatus === 'PENDING_REVIEW'
      ).length;
      p0ExecutionFailures = failedExecs.filter(
        (e) => e.testCase.priority === 'P0'
      ).length;

      if (latestSecAudit) {
        const secFindings = Array.isArray(latestSecAudit.findingsJson)
          ? (latestSecAudit.findingsJson as Array<{ status?: string; severity?: string }>)
          : [];
        const criticalFindings = secFindings.filter(
          (f) => f.status === 'FAIL' && f.severity === 'CRITICAL'
        ).length;
        const highFindings = secFindings.filter(
          (f) => f.status === 'FAIL' && f.severity === 'HIGH'
        ).length;
        securityAuditSummary = {
          auditRunId: latestSecAudit.id,
          verdict: latestSecAudit.verdict,
          complianceScore: latestSecAudit.complianceScore,
          failedChecks: latestSecAudit.failedChecks,
          warningChecks: latestSecAudit.warningChecks,
          criticalFindings,
          highFindings,
        };
      }
    } catch {
      // Offline mode
    }

    const criticalDefects = openDefects.filter((d) => d.severity === 'CRITICAL');
    const highDefects = openDefects.filter((d) => d.severity === 'HIGH');

    const reasons: string[] = [];
    let verdict: ReleaseVerdict = 'ALLOW';

    // Hard BLOCK conditions: open critical defects, P0 failures, strict rule drift gate,
    // or CRITICAL security/compliance failures from the latest SecurityAuditRun
    if (criticalDefects.length > gate.maxCriticalDefects) {
      verdict = 'BLOCK';
      reasons.push(
        `Found ${criticalDefects.length} open CRITICAL defect(s) (max allowed: ${gate.maxCriticalDefects})`
      );
    }
    if (gate.blockOnP0Failure && p0ExecutionFailures > 0) {
      verdict = 'BLOCK';
      reasons.push(`${p0ExecutionFailures} P0 test execution(s) failed`);
    }
    if (gate.blockOnRuleDrift && driftedRules > 0) {
      verdict = 'BLOCK';
      reasons.push(`${driftedRules} Expected-vs-Actual business rule drift(s) detected`);
    }
    if (securityAuditSummary && securityAuditSummary.criticalFindings > 0) {
      verdict = 'BLOCK';
      reasons.push(
        `Security & compliance audit detected ${securityAuditSummary.criticalFindings} CRITICAL failure(s) (compliance score: ${securityAuditSummary.complianceScore.toFixed(1)}%)`
      );
    } else if (securityAuditSummary && securityAuditSummary.verdict === 'FAIL') {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(
        `Security & compliance audit verdict is FAIL (${securityAuditSummary.failedChecks} failed check(s), compliance score: ${securityAuditSummary.complianceScore.toFixed(1)}%)`
      );
    } else if (securityAuditSummary && securityAuditSummary.verdict === 'WARN') {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(
        `Security & compliance audit reported ${securityAuditSummary.warningChecks} warning(s) (compliance score: ${securityAuditSummary.complianceScore.toFixed(1)}%)`
      );
    }

    // Soft WARN conditions: high defects, coverage shortfall, mutation score shortfall, non-blocking drift
    if (highDefects.length > gate.maxHighDefects) {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(
        `Found ${highDefects.length} open HIGH defect(s) (threshold: ${gate.maxHighDefects})`
      );
    }
    if (latestCoverage.requirementCoverage < gate.minRequirementCoverage) {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(
        `Requirement coverage ${latestCoverage.requirementCoverage.toFixed(1)}% < threshold ${gate.minRequirementCoverage}%`
      );
    }
    if (latestCoverage.businessRuleCoverage < gate.minRuleCoverage) {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(
        `Business rule coverage ${latestCoverage.businessRuleCoverage.toFixed(1)}% < threshold ${gate.minRuleCoverage}%`
      );
    }
    if (latestMutationScore < gate.minMutationScore) {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(
        `Mutation kill score ${latestMutationScore.toFixed(1)}% < threshold ${gate.minMutationScore}%`
      );
    }
    if (!gate.blockOnRuleDrift && driftedRules > 0) {
      if (verdict === 'ALLOW') verdict = 'WARN';
      reasons.push(`${driftedRules} Expected-vs-Actual rule drift(s) require review`);
    }

    if (reasons.length === 0) {
      reasons.push('All quality, coverage, mutation, security, and defect release gates passed');
    }

    // Weighted release risk formula bounded to [0, 100]; qualityScore is its complement
    const securityRiskWeight = securityAuditSummary
      ? securityAuditSummary.criticalFindings * 25 +
        securityAuditSummary.highFindings * 10 +
        (securityAuditSummary.verdict === 'FAIL'
          ? 15
          : securityAuditSummary.verdict === 'WARN'
            ? 5
            : 0)
      : 0;
    const rawRisk =
      criticalDefects.length * 35 +
      highDefects.length * 15 +
      p0ExecutionFailures * 25 +
      driftedRules * 8 +
      securityRiskWeight +
      Math.max(0, 100 - latestCoverage.overallScore) * 0.25 +
      Math.max(0, 100 - latestMutationScore) * 0.2;
    const riskScore = Number(Math.min(100, Math.max(0, rawRisk)).toFixed(2));
    const qualityScore = Number(Math.max(0, 100 - riskScore).toFixed(2));

    const blockingDefects = [...criticalDefects, ...highDefects];
    const ruleDriftSummary = { totalRules, driftedRules, unapprovedRules };

    let record: ReleaseDecision | undefined;
    if (persist) {
      try {
        record = await this.db.releaseDecision.create({
          data: {
            projectId,
            testRunId: testRunId ?? null,
            verdict,
            riskScore,
            reasonsJson: reasons as unknown as Prisma.InputJsonValue,
            blockingDefectsJson: blockingDefects as unknown as Prisma.InputJsonValue,
            coverageSummaryJson: latestCoverage as unknown as Prisma.InputJsonValue,
            ruleDriftSummaryJson: ruleDriftSummary as unknown as Prisma.InputJsonValue,
            decidedBy: 'aqa-release-gate',
          },
        });
      } catch {
        // Offline mode
      }
    }

    return {
      releaseDecisionId: record?.id,
      projectId,
      testRunId,
      verdict,
      riskScore,
      qualityScore,
      reasons,
      blockingDefects,
      coverageSummary: latestCoverage,
      ruleDriftSummary,
      ...(securityAuditSummary ? { securityAuditSummary } : {}),
      record,
    };
  }
}

/**
 * Top-level convenience helper invoking `QualityEvolutionEngine.recordManualHistoricalDefect`
 * with the default (or caller-injected) Prisma client.
 */
export async function recordManualHistoricalDefect(
  input: RecordManualHistoricalDefectInput,
  prismaClient: PrismaClient = prisma
): Promise<RecordManualHistoricalDefectResult> {
  return new QualityEvolutionEngine(prismaClient).recordManualHistoricalDefect(input);
}

/**
 * Top-level convenience helper invoking `QualityEvolutionEngine.batchImportHistoricalDefects`.
 */
export async function batchImportHistoricalDefects(
  projectId: string,
  items: BatchImportHistoricalDefectsPayload,
  options: BatchImportHistoricalDefectsOptions = {},
  prismaClient: PrismaClient = prisma
): Promise<BatchImportHistoricalDefectsResult> {
  return new QualityEvolutionEngine(prismaClient).batchImportHistoricalDefects(
    projectId,
    items,
    options
  );
}

/**
 * Top-level convenience helper invoking `QualityEvolutionEngine.createCustomDefectPattern`.
 */
export async function createCustomDefectPattern(
  projectId: string,
  input: ManualDefectPatternInput,
  prismaClient: PrismaClient = prisma
): Promise<DefectPattern> {
  return new QualityEvolutionEngine(prismaClient).createCustomDefectPattern(
    projectId,
    input
  );
}

/**
 * Top-level convenience helper invoking `QualityEvolutionEngine.updateDefectPattern`.
 */
export async function updateDefectPattern(
  patternId: string,
  patch: UpdateDefectPatternPatch,
  prismaClient: PrismaClient = prisma
): Promise<DefectPattern> {
  return new QualityEvolutionEngine(prismaClient).updateDefectPattern(patternId, patch);
}

/**
 * Top-level convenience helper invoking `QualityEvolutionEngine.deleteDefectPattern`.
 */
export async function deleteDefectPattern(
  patternId: string,
  prismaClient: PrismaClient = prisma
): Promise<{ deleted: true; id: string; signature: string }> {
  return new QualityEvolutionEngine(prismaClient).deleteDefectPattern(patternId);
}

/**
 * Top-level convenience helper invoking `QualityEvolutionEngine.getHistoricalDefectPreventionSummary`.
 */
export async function getHistoricalDefectPreventionSummary(
  projectId: string,
  prismaClient: PrismaClient = prisma
): Promise<HistoricalDefectPreventionSummary> {
  return new QualityEvolutionEngine(prismaClient).getHistoricalDefectPreventionSummary(
    projectId
  );
}

export type {
  BatchImportHistoricalDefectsOptions,
  BatchImportHistoricalDefectsPayload,
  BatchImportHistoricalDefectsResult,
  HistoricalDefectPreventionSummary,
  RecordManualHistoricalDefectInput,
  RecordManualHistoricalDefectResult,
  UpdateDefectPatternPatch,
} from './manual-defect-prevention';

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/engine-evolution' as const;

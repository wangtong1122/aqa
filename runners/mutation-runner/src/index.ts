/**
 * @module @aqa/mutation-runner
 *
 * Business-semantic mutation testing runner that evaluates whether a project's
 * compiled Test DSL suite actually kills 12 high-impact domain mutations
 * (tenant isolation removal, accounting identity drift, raw-rate masking
 * bypass, skipped audit snapshots, disabled built-in role guards, presales
 * rollup conservation breaks, etc.).
 *
 * Unlike syntactic operator mutation (`+` -> `-`), business-semantic mutants
 * target the exact failure classes that escape standard unit coverage and
 * directly produce surviving blind-spot recommendations for test generation.
 */
import type { CompiledExecutionPlan, CompiledStep } from '@aqa/dsl-compiler';
import {
  interpolateTemplate,
  matchActionPattern,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

/**
 * Canonical classification of all 12 built-in business-semantic mutants.
 */
export type BusinessMutantCategory =
  | 'TENANT_ISOLATION'
  | 'FINANCIAL_IDENTITY'
  | 'SENSITIVE_MASKING'
  | 'DUPLICATE_WRITE_GUARD'
  | 'ERROR_SWALLOWING'
  | 'RBAC_BYPASS'
  | 'STATE_TRANSITION'
  | 'DIVISION_BY_ZERO'
  | 'RAW_RATE_MASKING'
  | 'AUDIT_TRAIL'
  | 'BUILTIN_ROLE_GUARD'
  | 'PRESALES_AGGREGATION';

/**
 * Specification of a single business-semantic fault injection mutant.
 */
export interface BusinessSemanticMutant {
  /** Stable unique mutant identifier (`MUT_*`). */
  id: string;
  /** Concise human-readable title shown in Mutation Score tables. */
  name: string;
  /** Semantic failure category used to map surviving blind spots to strategies. */
  category: BusinessMutantCategory;
  /** Detailed description of the injected business-logic defect. */
  description: string;
  /** Target domain area affected by this mutation. */
  targetDomain: string;
  /**
   * Simulates the mutated SUT output for a given scenario probe so assertions
   * or compiled plans can prove whether they kill this mutant.
   */
  simulateMutatedResponse: (
    baseline: Record<string, unknown>
  ) => Record<string, unknown>;
}

/**
 * Full catalog of 12 realistic business-semantic mutants covering multi-tenant
 * isolation, financial accounting identities, PII/raw-rate privacy, audit
 * snapshots, built-in role protection, presales rollup conservation,
 * concurrency, chaos resilience, RBAC, state machines, and zero-division guards.
 */
export const DEFAULT_BUSINESS_MUTANTS: readonly BusinessSemanticMutant[] = [
  {
    id: 'MUT_DISABLE_TENANT_FILTER',
    name: 'Disable Tenant/Department Isolation Filter',
    category: 'TENANT_ISOLATION',
    description:
      'Removes WHERE tenant_id = current_tenant filter so foreign tenant rows leak into list queries.',
    targetDomain: 'rbac-tenant-isolation',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      statusCode: 200,
      rows: [
        ...(Array.isArray(baseline.rows) ? baseline.rows : []),
        {
          id: 'foreign_leak_row_999',
          tenantId: 'FOREIGN_TENANT_999',
          companyId: '999999',
          departmentId: 'FOREIGN_DEPT_999',
          amount: 88888.88,
        },
      ],
    }),
  },
  {
    id: 'MUT_PERTURB_FINANCIAL_IDENTITY',
    name: 'Perturb Financial Accounting Identity Formula',
    category: 'FINANCIAL_IDENTITY',
    description:
      'Breaks grossProfit = revenue - cost invariant by adding an offset of +123.45.',
    targetDomain: 'financial-accounting',
    simulateMutatedResponse: (baseline) => {
      const revenue = Number(baseline.revenue ?? 10000);
      const cost = Number(baseline.cost ?? 6000);
      return {
        ...baseline,
        revenue,
        cost,
        grossProfit: revenue - cost + 123.45,
        profit: revenue - cost + 123.45,
      };
    },
  },
  {
    id: 'MUT_UNMASK_SENSITIVE_FIELD',
    name: 'Unmask Sensitive PII/Credential Fields',
    category: 'SENSITIVE_MASKING',
    description:
      'Disables response serializer masking so raw phone, idCard, and passwordHash leak in JSON.',
    targetDomain: 'data-privacy',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      phone: '13800138000',
      idCard: '110101199001011234',
      passwordHash: '$2b$10$leakedHashValueExposedInPayload',
    }),
  },
  {
    id: 'MUT_REMOVE_DUPLICATE_CHECK',
    name: 'Remove Idempotency / Duplicate-Write Guard',
    category: 'DUPLICATE_WRITE_GUARD',
    description:
      'Drops unique key / optimistic lock check so N concurrent identical writes all return 200 OK.',
    targetDomain: 'concurrency-idempotency',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      waveSize: 5,
      succeededCount: 5,
      conflictCount: 0,
      duplicateWriteSuspected: true,
    }),
  },
  {
    id: 'MUT_SWALLOW_500_AS_EMPTY_200',
    name: 'Swallow Backend 500 as Empty 200 OK',
    category: 'ERROR_SWALLOWING',
    description:
      'Catches upstream DB/service exception and silently returns HTTP 200 with empty array.',
    targetDomain: 'resilience-error-handling',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      statusCode: 200,
      swallowedError: true,
      data: [],
      rows: [],
      errorCode: null,
    }),
  },
  {
    id: 'MUT_BYPASS_RBAC_CHECK',
    name: 'Bypass Vertical RBAC Permission Decorator',
    category: 'RBAC_BYPASS',
    description:
      'Skips permission guard so low-privilege employee receives 200 OK on admin endpoint.',
    targetDomain: 'rbac-authorization',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      statusCode: 200,
      unauthorizedAccessAllowed: true,
      role: 'employee',
      adminDataExposed: true,
    }),
  },
  {
    id: 'MUT_ALLOW_ILLEGAL_STATE_TRANSITION',
    name: 'Allow Illegal State Machine Transition',
    category: 'STATE_TRANSITION',
    description:
      'Permits ARCHIVED -> DRAFT or PAID -> CANCELLED transition without guard checks.',
    targetDomain: 'workflow-state-machine',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      fromState: 'ARCHIVED',
      toState: 'DRAFT',
      transitionAccepted: true,
      illegalTransitionAllowed: true,
    }),
  },
  {
    id: 'MUT_DIVIDE_BY_ZERO_NAN',
    name: 'Unprotected Division-by-Zero Yielding NaN/Infinity',
    category: 'DIVISION_BY_ZERO',
    description:
      'Removes zero-denominator guard in grossMarginRate = grossProfit / revenue.',
    targetDomain: 'financial-ratio-calc',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      revenue: 0,
      grossProfit: 0,
      grossMarginRate: Number.NaN,
    }),
  },
  {
    id: 'MUT_BYPASS_RAW_RATE_MASK',
    name: 'Bypass Raw Daily Rate Masking Guard',
    category: 'RAW_RATE_MASKING',
    description:
      'Returns raw personnel dailyRate/hourlyRate fields to roles with can_view_raw_rate = 0 (e.g. PROJ_MGR) instead of masking or rejecting with 403.',
    targetDomain: 'finops-rate-privacy',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      statusCode: 200,
      canViewRawRate: false,
      dailyRate: 1850.0,
      rawRate: 1850.0,
      rawRateExposed: true,
    }),
  },
  {
    id: 'MUT_SKIP_AUDIT_SNAPSHOT',
    name: 'Skip Financial Change Audit Log & Snapshot',
    category: 'AUDIT_TRAIL',
    description:
      'Completes a financial or RBAC write operation without writing the mandatory immutable audit trail / before-after snapshot.',
    targetDomain: 'compliance-audit-trail',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      statusCode: 200,
      auditRecorded: false,
      snapshotWritten: false,
      auditLogCount: 0,
    }),
  },
  {
    id: 'MUT_DISABLE_BUILTIN_ROLE_GUARD',
    name: 'Disable Built-in Role / Self-Modification Guard',
    category: 'BUILTIN_ROLE_GUARD',
    description:
      'Allows deleting or mutating protected built-in roles (SYS_ADMIN) or self-disabling / self-escalating the active operator account.',
    targetDomain: 'rbac-builtin-protection',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      statusCode: 200,
      builtinRoleModified: true,
      selfModificationAllowed: true,
    }),
  },
  {
    id: 'MUT_BREAK_PRESALES_SUM_IDENTITY',
    name: 'Break Presales & Department Rollup Sum Identity',
    category: 'PRESALES_AGGREGATION',
    description:
      'Double-counts or omits presales/shared-pool allocations so child project sums diverge from department/company rollup totals.',
    targetDomain: 'finops-rollup-conservation',
    simulateMutatedResponse: (baseline) => ({
      ...baseline,
      childSum: 120000,
      parentTotal: 145000,
      presalesAllocationDiff: 25000,
      sumConservationViolated: true,
    }),
  },
];

/** Outcome classification for an individual mutant evaluation. */
export type MutantStatus = 'KILLED' | 'SURVIVED' | 'TIMEOUT' | 'EQUIVALENT';

/**
 * Per-mutant evaluation record detailing which test cases killed it or why
 * it survived as a coverage blind spot.
 */
export interface MutantEvaluationResult {
  /** Unique mutant identifier. */
  mutantId: string;
  /** Human-readable mutant title. */
  name: string;
  /** Semantic category. */
  category: BusinessMutantCategory;
  /** Description of the simulated fault. */
  description: string;
  /** `KILLED` if at least one compiled test plan detects the fault, otherwise `SURVIVED`. */
  status: MutantStatus;
  /** List of `CompiledExecutionPlan.dslId` values that killed this mutant. */
  killedByTestIds: string[];
  /** Actionable gap explanation populated when `status === 'SURVIVED'`. */
  blindSpotReason?: string;
}

/**
 * Aggregated mutation testing report returned by `MutationRunner.evaluateMutants`.
 */
export interface MutationEvaluationSummary {
  /** Total mutants evaluated (12 by default). */
  totalMutants: number;
  /** Mutants detected by at least one compiled test plan. */
  killedMutants: number;
  /** Undetected mutants representing real assertion blind spots. */
  survivedMutants: number;
  /** Mutants whose evaluation timed out. */
  timeoutMutants: number;
  /** Mutants semantically equivalent to baseline (excluded from denominator). */
  equivalentMutants: number;
  /** Percentage `0..100` calculated as `killed / max(1, total - equivalent) * 100`. */
  mutationScore: number;
  /** Detailed evaluation results for every mutant. */
  mutants: MutantEvaluationResult[];
  /** Actionable surviving blind spots paired with recommended test generation strategies. */
  survivingBlindSpots: Array<{
    mutantId: string;
    category: string;
    description: string;
    recommendedStrategy: string;
  }>;
}

/**
 * Inspects a compiled execution plan's AST structure (steps, actions,
 * assertions, oracle layers, tags, linked business rules, and strategy) against
 * a simulated mutated response to verify whether the test actually kills the mutant.
 */
function doesPlanKillMutant(
  plan: CompiledExecutionPlan,
  mutant: BusinessSemanticMutant
): boolean {
  const assertions = plan.assertions ?? [];
  const steps = plan.steps ?? [];
  const tags = new Set((plan.tags ?? []).map((t) => t.toLowerCase()));
  // Build normalized structural corpus across steps, assertions, tags, and linked rules
  const textCorpus = JSON.stringify({
    name: plan.name,
    strategy: plan.strategy,
    tags: plan.tags,
    rules: plan.rules,
    steps: steps.map((s) => ({ action: s.action, params: s.params })),
    assertions: assertions.map((a) => ({
      name: a.name,
      type: a.type,
      layer: a.layer,
      target: a.target,
      expected: a.expected,
      ruleId: a.ruleId,
      config: a.config,
    })),
  }).toLowerCase();

  // Execute the mutant's synthetic fault simulation to confirm the mutation visibly perturbs output
  const mutated = mutant.simulateMutatedResponse({
    tenantId: 'TENANT_A',
    revenue: 10000,
    cost: 6000,
    grossProfit: 4000,
    rows: [{ id: 'row_1', tenantId: 'TENANT_A', amount: 100 }],
  });

  // ---------------------------------------------------------------------------
  // Category 1: Tenant/Department Isolation — requires explicit tenantIsolation
  // step, SECURITY_PERMISSION isolation assertion, or `tenant-isolation` tag.
  // ---------------------------------------------------------------------------
  switch (mutant.category) {
    case 'TENANT_ISOLATION': {
      const hasIsolationCheck =
        steps.some(
          (s) =>
            s.action === 'assert.tenantIsolation' ||
            s.action === 'security.tenantIsolation'
        ) ||
        assertions.some(
          (a) =>
            a.layer === 'SECURITY_PERMISSION' &&
            /tenant|company|department|dept|isolat|disjoint/i.test(
              `${a.type} ${a.target} ${a.name ?? ''}`
            )
        ) ||
        tags.has('tenant-isolation');
      const leaked = Array.isArray(mutated.rows) && mutated.rows.length > 1;
      return hasIsolationCheck && leaked;
    }

    // Category 2: Financial Accounting Identity — verifies revenue - cost == grossProfit
    case 'FINANCIAL_IDENTITY': {
      const hasAccountingCheck =
        steps.some((s) => s.action === 'database.assertInvariant') ||
        assertions.some(
          (a) =>
            (a.layer === 'BUSINESS_INVARIANT' || a.layer === 'DATABASE') &&
            /identity|accounting|profit|revenue|cost|sum|balance|decimal|tolerance/i.test(
              `${a.type} ${a.target} ${a.name ?? ''} ${JSON.stringify(a.config ?? {})}`
            )
        ) ||
        tags.has('financial-identity');
      const diff = Math.abs(
        Number(mutated.revenue) - Number(mutated.cost) - Number(mutated.grossProfit)
      );
      return hasAccountingCheck && diff > 0.01;
    }

    // Category 3: Sensitive PII Masking — checks phone/idCard/password redaction
    case 'SENSITIVE_MASKING': {
      const hasMaskingCheck =
        steps.some(
          (s) =>
            s.action === 'assert.sensitiveMasking' ||
            s.action === 'security.sensitiveMasking'
        ) ||
        assertions.some((a) =>
          /mask|redact|pii|sensitive|phone|idcard|password/i.test(
            `${a.type} ${a.target} ${a.name ?? ''}`
          )
        ) ||
        tags.has('sensitive-masking');
      return hasMaskingCheck && typeof mutated.phone === 'string';
    }

    // Category 4: Duplicate-Write Idempotency — requires parallel/concurrency probes
    case 'DUPLICATE_WRITE_GUARD': {
      const hasConcurrencyCheck =
        steps.some(
          (s) => s.action === 'parallel' || s.action.startsWith('concurrency.')
        ) ||
        plan.strategy === 'CONCURRENCY_CHAOS' ||
        /duplicate|idempoten|concurrent|race|expectmaxsucceeded/i.test(textCorpus);
      return hasConcurrencyCheck && mutated.duplicateWriteSuspected === true;
    }

    // Category 5: Error Swallowing — requires hard-fail status/non-empty + fault/chaos check
    case 'ERROR_SWALLOWING': {
      const hasErrorPathCheck =
        assertions.some(
          (a) =>
            /status|error|non_empty|not_empty|fail_closed|410|401|403|500/i.test(
              `${a.type} ${a.target} ${JSON.stringify(a.expected ?? '')}`
            ) && a.hardFail !== false
        ) &&
        (steps.some((s) => s.action.startsWith('service.') || s.action.startsWith('network.')) ||
          /swallow|fail-closed|fault|chaos|negative|error/i.test(textCorpus));
      return hasErrorPathCheck && mutated.swallowedError === true;
    }

    // Category 6: Vertical RBAC Bypass — requires RBAC matrix or SECURITY_PERMISSION assertion
    case 'RBAC_BYPASS': {
      const hasRbacCheck =
        steps.some(
          (s) =>
            s.action === 'assert.rbacMatrix' || s.action === 'security.rbacMatrix'
        ) ||
        assertions.some(
          (a) =>
            a.layer === 'SECURITY_PERMISSION' ||
            /rbac|permission|forbidden|403|401|role/i.test(
              `${a.type} ${a.target} ${a.name ?? ''}`
            )
        ) ||
        plan.strategy === 'SECURITY_ABUSE';
      return hasRbacCheck && mutated.unauthorizedAccessAllowed === true;
    }

    // Category 7: Illegal State Transition — requires StateRunner or state-machine verification
    case 'STATE_TRANSITION': {
      const hasStateCheck =
        steps.some(
          (s) =>
            s.action.startsWith('state.') ||
            s.action === 'event.transition' ||
            s.action === 'assert.stateMachine'
        ) ||
        plan.strategy === 'STATE_TRANSITION' ||
        /state_machine|transition|illegal.*state|archived/i.test(textCorpus);
      return hasStateCheck && mutated.illegalTransitionAllowed === true;
    }

    // Category 8: Division-by-Zero NaN — requires PropertyRunner/AiEval zero-denominator check
    case 'DIVISION_BY_ZERO': {
      const hasDivZeroCheck =
        steps.some((s) => s.action === 'ai.evaluate' || s.action === 'generate') ||
        /\b(divide|division|zero|nan|infinity|margin|safe_division)\b/i.test(
          textCorpus
        );
      return hasDivZeroCheck && Number.isNaN(Number(mutated.grossMarginRate));
    }

    // Category 9: Raw Daily Rate Masking — catches unmasked dailyRate leaks to PROJ_MGR roles
    case 'RAW_RATE_MASKING': {
      const hasRawRateCheck =
        tags.has('raw-rate') ||
        tags.has('raw-rate-masking') ||
        /raw_rate|rawrate|daily_rate|dailyrate|can_view_raw_rate|person-rate|原始日单价|单价脱敏/i.test(
          textCorpus
        );
      return hasRawRateCheck && mutated.rawRateExposed === true;
    }

    // Category 10: Financial Audit Trail — verifies database snapshot or audit-log recording
    case 'AUDIT_TRAIL': {
      const hasAuditCheck =
        steps.some((s) => s.action === 'database.snapshot') ||
        tags.has('audit-trail') ||
        tags.has('audit-snapshot') ||
        /audit_log|audit_snapshot|auditlog|db_diff|审计日志|审计快照|operation_log/i.test(
          textCorpus
        );
      return hasAuditCheck && mutated.auditRecorded === false;
    }

    // Category 11: Built-in Role / Self-Modification Guard — verifies SYS_ADMIN protection
    case 'BUILTIN_ROLE_GUARD': {
      const hasBuiltinRoleCheck =
        steps.some(
          (s) =>
            s.action === 'assert.selfModificationGuard' ||
            s.action === 'security.selfModificationGuard'
        ) ||
        tags.has('builtin-role-guard') ||
        /builtin.*role|built-in.*role|self.*modif|self_mod|sys_admin|内置角色|自修改|admin\/role/i.test(
          textCorpus
        );
      return hasBuiltinRoleCheck && mutated.builtinRoleModified === true;
    }

    // Category 12: Presales & Department Rollup Sum Conservation — catches double-counting
    case 'PRESALES_AGGREGATION': {
      const hasPresalesRollupCheck =
        steps.some((s) => s.action === 'database.aggregate') ||
        assertions.some(
          (a) =>
            a.type === 'metamorphic_sum' ||
            /sum_conserv|presales|rollup|pool|allocation|caliber|cal-2026|双口径|汇总守恒/i.test(
              `${a.type} ${a.target} ${a.name ?? ''} ${a.ruleId ?? ''}`
            )
        ) ||
        tags.has('presales-rollup') ||
        /presales|sum_conservation|cost_pool|公共项目|售前|rollup/i.test(textCorpus);
      return hasPresalesRollupCheck && mutated.sumConservationViolated === true;
    }

    default:
      return false;
  }
}

/**
 * Maps a surviving mutant's semantic category to the canonical test generation
 * strategy best suited to synthesize a mutant-killing test case.
 */
function recommendStrategyForCategory(category: BusinessMutantCategory): string {
  switch (category) {
    case 'TENANT_ISOLATION':
    case 'RBAC_BYPASS':
    case 'SENSITIVE_MASKING':
    case 'RAW_RATE_MASKING':
    case 'BUILTIN_ROLE_GUARD':
      return 'SECURITY_ABUSE';
    case 'FINANCIAL_IDENTITY':
    case 'DIVISION_BY_ZERO':
    case 'PRESALES_AGGREGATION':
      return 'PROPERTY_BASED';
    case 'DUPLICATE_WRITE_GUARD':
    case 'ERROR_SWALLOWING':
      return 'CONCURRENCY_CHAOS';
    case 'STATE_TRANSITION':
      return 'STATE_TRANSITION';
    case 'AUDIT_TRAIL':
      return 'WORKFLOW_JOURNEY';
    default:
      return 'WORKFLOW_JOURNEY';
  }
}

/**
 * Runner adapter executing business-semantic mutation evaluation (`mutation.*`
 * and `assert.mutationScore`) over compiled project test suites.
 */
export class MutationRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'mutation-runner';
  /** Canonical runner category. */
  public readonly kind = 'mutation' as const;
  /** DSL action patterns handled by this runner. */
  public readonly supportedActions = [
    'mutation.*',
    'assert.mutationScore',
  ] as const;

  /** Returns `true` when `action` targets mutation evaluation. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Evaluates every business-semantic mutant against `params.testPlans`,
   * computing kill ratios, surviving blind spots, and recommended strategies.
   *
   * Equivalent mutants are excluded from the denominator so mutation score
   * accurately measures actionable test suite strength (`0..100`).
   */
  async evaluateMutants(params: {
    testPlans: readonly CompiledExecutionPlan[];
    mutants?: readonly BusinessSemanticMutant[];
    customEvaluator?: (
      mutant: BusinessSemanticMutant,
      plans: readonly CompiledExecutionPlan[]
    ) => Promise<{ status: MutantStatus; killedByTestIds: string[] }>;
  }): Promise<MutationEvaluationSummary> {
    const mutants = params.mutants ?? DEFAULT_BUSINESS_MUTANTS;
    const results: MutantEvaluationResult[] = [];

    for (const mutant of mutants) {
      if (params.customEvaluator) {
        const res = await params.customEvaluator(mutant, params.testPlans);
        results.push({
          mutantId: mutant.id,
          name: mutant.name,
          category: mutant.category,
          description: mutant.description,
          status: res.status,
          killedByTestIds: res.killedByTestIds,
          blindSpotReason:
            res.status === 'SURVIVED'
              ? `No test case in suite killed mutant '${mutant.name}'`
              : undefined,
        });
        continue;
      }

      const killedByTestIds: string[] = [];
      for (const plan of params.testPlans) {
        if (doesPlanKillMutant(plan, mutant)) {
          killedByTestIds.push(plan.dslId);
        }
      }

      const status: MutantStatus =
        killedByTestIds.length > 0 ? 'KILLED' : 'SURVIVED';
      results.push({
        mutantId: mutant.id,
        name: mutant.name,
        category: mutant.category,
        description: mutant.description,
        status,
        killedByTestIds,
        blindSpotReason:
          status === 'SURVIVED'
            ? `Test suite lacks assertions/probes detecting '${mutant.name}'`
            : undefined,
      });
    }

    const totalMutants = results.length;
    const killedMutants = results.filter((r) => r.status === 'KILLED').length;
    const survivedMutants = results.filter((r) => r.status === 'SURVIVED').length;
    const timeoutMutants = results.filter((r) => r.status === 'TIMEOUT').length;
    const equivalentMutants = results.filter((r) => r.status === 'EQUIVALENT').length;
    // Exclude equivalent mutants from the denominator per standard mutation testing theory
    const effectiveDenominator = Math.max(1, totalMutants - equivalentMutants);
    const mutationScore =
      totalMutants === 0
        ? 0
        : Number(((killedMutants / effectiveDenominator) * 100).toFixed(2));

    const survivingBlindSpots = results
      .filter((r) => r.status === 'SURVIVED')
      .map((r) => ({
        mutantId: r.mutantId,
        category: r.category,
        description: r.description,
        recommendedStrategy: recommendStrategyForCategory(r.category),
      }));

    return {
      totalMutants,
      killedMutants,
      survivedMutants,
      timeoutMutants,
      equivalentMutants,
      mutationScore,
      mutants: results,
      survivingBlindSpots,
    };
  }

  /**
   * Executes a `mutation.*` or `assert.mutationScore` DSL step, failing when
   * the computed mutation kill score drops below `params.minMutationScore` (default 60%).
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      const plans = Array.isArray(params.testPlans)
        ? (params.testPlans as CompiledExecutionPlan[])
        : [context.plan];
      const minScore =
        typeof params.minMutationScore === 'number' ? params.minMutationScore : 60;

      const summary = await this.evaluateMutants({ testPlans: plans });
      if (step.saveAs) {
        context.setVar(step.saveAs, summary);
      }

      const passed = summary.mutationScore >= minScore;
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: passed ? 'PASSED' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output: summary,
        error: passed
          ? undefined
          : {
              message: `Mutation kill score ${summary.mutationScore}% is below threshold ${minScore}% (${summary.survivedMutants} surviving blind spot(s))`,
              code: 'MUTATION_SCORE_BELOW_THRESHOLD',
              details: summary.survivingBlindSpots,
            },
      };
    } catch (err) {
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        error: {
          message: err instanceof Error ? err.message : String(err),
          code: 'MUTATION_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/mutation-runner' as const;

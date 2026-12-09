/**
 * Reusable `ModelGateway` -> `ExplorationLlmClient` adapter, DB/profile-driven
 * exploration context builders, and active gateway hydration for `@aqa/workflow-worker`.
 *
 * Architectural invariants:
 * - Wraps the shared `defaultModelGateway` singleton so standalone Temporal / CLI
 *   workflows and in-process API runs share identical token accounting and routing.
 * - Never hardcodes target-application domain strings; all business rules and
 *   RBAC role expectations are synthesized purely from Prisma (`BusinessRule`,
 *   `PermissionPolicy`) and `TargetProfile` metadata/actors.
 * - Uses resilient JSON extraction (`<think>` stripping, fenced block parsing,
 *   trailing-comma cleanup) so reasoning models never crash exploration loops.
 */
import { createHash } from 'node:crypto';
import { prisma } from '@aqa/database';
import type { AnalyzeDefectInput } from '@aqa/engine-evolution';
import type {
  ExplorationAnomaly,
  ExplorationBusinessRuleContext,
  ExplorationLlmClient,
  ExplorationLlmResponse,
  ExplorationLlmUsageChunk,
  ExplorationLlmUsageSummary,
} from '@aqa/engine-exploration';
import {
  MODEL_PROVIDER_KINDS,
  decryptModelSecret,
  defaultModelGateway,
  type ModelGateway,
  type ModelProviderKind,
  type ModelTier,
  type TokenUsageSummary,
} from '@aqa/model-gateway';
import type {
  DefectCategory,
  OracleLayer,
  Severity,
  TargetActor,
  TargetProfile,
} from '@aqa/shared-types';
import { parseTestDsl, type TestDslDocument } from '@aqa/test-dsl';

/** Re-exported canonical exploration LLM client & usage contracts. */
export type GatewayLlmUsageChunk = ExplorationLlmUsageChunk;
export type GatewayLlmResponse<T = Record<string, unknown>> = ExplorationLlmResponse<T>;
export type GatewayLlmClient = ExplorationLlmClient;
export type ExplorationBusinessRuleContextItem = ExplorationBusinessRuleContext;
export type RunLlmUsageSummary = ExplorationLlmUsageSummary;

/**
 * Exploration anomaly shape accepted by Defect Center promotion helpers,
 * compatible with `@aqa/engine-exploration` `ExplorationAnomaly` plus optional URL.
 */
export type PromotableExplorationAnomaly = Pick<
  ExplorationAnomaly,
  | 'kind'
  | 'severity'
  | 'route'
  | 'message'
  | 'title'
  | 'remediation'
  | 'llmModel'
  | 'confidence'
  | 'actorRole'
  | 'ruleCode'
  | 'screenshotPath'
  | 'evidenceId'
> & {
  persona?: string;
  url?: string;
};

/**
 * Minimal PermissionPolicy projection required to synthesize role expectations
 * and business rule context summaries.
 */
export interface ExpectedPermissionPolicySlice {
  name: string;
  role: string;
  resource: string;
  actionsJson: unknown;
  effect: string;
}

/** High-signal business/RBAC/finance keywords used to prioritize expected rules. */
const PRIORITY_RULE_KEYWORD_REGEX =
  /rbac|越权|权限|隔离|租户|单价|财务|金额|利润|成本|审批|状态|角色|安全|禁止|严禁|必须|critical|high|sec-|audit|dispute|rate/i;

/** Boilerplate doc prefixes down-weighted so concrete domain rules surface first. */
const NOISY_RULE_PREFIX_REGEX = /^(?:干啥用|测试性质|验证方式|执行步骤|前置条件)/;

/** Generic write/mutation permission token detector (target-agnostic). */
const WRITE_PERMISSION_REGEX =
  /(?:^|[:._-])(write|create|update|delete|remove|edit|submit|approve|reject|resolve|import|manage)(?:$|[:._-])/i;

/** Generic admin/system management permission token detector (target-agnostic). */
const ADMIN_PERMISSION_REGEX =
  /(?:^|[:._-])(system|admin|role|department|dept|user|audit|model:manage|rbac)(?:$|[:._-])/i;

/** Generic sensitive raw-pricing/rate permission token detector. */
const RAW_RATE_PERMISSION_REGEX = /view_raw|raw_rate|raw_price|salary|cost_rate/i;

/**
 * Collapses repeated whitespace and safely truncates long text snippets so LLM
 * prompt budgets stay predictable across large repositories.
 */
function normalizeSnippet(raw: string | null | undefined, maxLen: number): string {
  const cleaned = (raw ?? '').replace(/\s+/g, ' ').trim();
  if (cleaned.length <= maxLen) return cleaned;
  return `${cleaned.slice(0, Math.max(0, maxLen - 1)).trimEnd()}…`;
}

/**
 * Extracts a JSON object or array from raw LLM text output, gracefully handling
 * DeepSeek `<think>...</think>` reasoning blocks, markdown code fences, prose
 * wrappers, and trailing commas without throwing on partial model responses.
 */
export function extractFlexibleJsonObject(raw: string): {
  ok: boolean;
  value: Record<string, unknown>;
} {
  // Strip DeepSeek/reasoning <think>...</think> tags before scanning for JSON delimiters
  const withoutThink = raw
    .replace(/<think>[\s\S]*?<\/think>/gi, '')
    .trim();

  if (!withoutThink) {
    return { ok: false, value: {} };
  }

  // Prefer explicit ```json fenced blocks before falling back to outer delimiters
  const fenced = withoutThink.match(/```(?:json)?\s*([\s\S]*?)```/i);
  let candidate = fenced?.[1]?.trim() ?? '';

  if (!candidate) {
    // Locate outermost JSON object `{...}` first, then fall back to array `[...]`
    // so conversational preambles or postscripts never break strict JSON parsing.
    const firstBrace = withoutThink.indexOf('{');
    const lastBrace = withoutThink.lastIndexOf('}');
    if (firstBrace >= 0 && lastBrace > firstBrace) {
      candidate = withoutThink.slice(firstBrace, lastBrace + 1);
    } else {
      const firstBracket = withoutThink.indexOf('[');
      const lastBracket = withoutThink.lastIndexOf(']');
      if (firstBracket >= 0 && lastBracket > firstBracket) {
        candidate = withoutThink.slice(firstBracket, lastBracket + 1);
      } else {
        candidate = withoutThink;
      }
    }
  }

  // Retry once after stripping trailing commas before `}` or `]` (common LLM quirk)
  const attempts = [candidate, candidate.replace(/,\s*([}\]])/g, '$1')];
  for (const text of attempts) {
    try {
      const parsed: unknown = JSON.parse(text);
      if (parsed && typeof parsed === 'object') {
        if (Array.isArray(parsed)) {
          // Wrap bare arrays into a uniform object envelope for predictable callers
          return { ok: true, value: { items: parsed } };
        }
        return { ok: true, value: parsed as Record<string, unknown> };
      }
    } catch {
      // Try next cleanup candidate before degrading cleanly
    }
  }

  return { ok: false, value: {} };
}

/**
 * Hydrates `defaultModelGateway` from PostgreSQL's active `ModelProviderConfig`
 * row when `workflow-worker` executes outside NestJS `ModelConfigService`.
 *
 * Safe no-op when a remote provider is already active in memory or no active
 * enabled database configuration exists.
 */
export async function hydrateActiveModelGatewayFromDb(
  gateway: ModelGateway = defaultModelGateway
): Promise<boolean> {
  if (gateway.resolveProvider().kind !== 'local-heuristic') {
    return true;
  }

  try {
    // Load the single active enabled ModelProviderConfig row persisted by Console Web
    const activeRow = await prisma.modelProviderConfig.findFirst({
      where: { isActive: true, enabled: true },
      orderBy: { updatedAt: 'desc' },
    });
    if (!activeRow) {
      return false;
    }

    // Validate stored protocol discriminator against canonical MODEL_PROVIDER_KINDS
    const providerKind: ModelProviderKind = (
      MODEL_PROVIDER_KINDS as readonly string[]
    ).includes(activeRow.providerKind)
      ? (activeRow.providerKind as ModelProviderKind)
      : 'openai';

    // Decrypt AES-256-GCM API key strictly in memory (never logged or returned)
    const apiKey = activeRow.apiKeyEncrypted
      ? decryptModelSecret(activeRow.apiKeyEncrypted)
      : '';

    // Sanitize optional custom HTTP headers stored as Prisma JSON
    const extraHeaders =
      activeRow.extraHeadersJson &&
      typeof activeRow.extraHeadersJson === 'object' &&
      !Array.isArray(activeRow.extraHeadersJson)
        ? Object.fromEntries(
            Object.entries(activeRow.extraHeadersJson as Record<string, unknown>).filter(
              ([k, v]) => typeof v === 'string' && k.trim().length > 0 && v.trim().length > 0
            ) as Array<[string, string]>
          )
        : undefined;

    // Hot-reload the shared defaultModelGateway singleton in place
    gateway.applyRuntimeConfig({
      configId: activeRow.id,
      name: activeRow.name,
      providerKind,
      baseUrl: activeRow.baseUrl,
      apiKey,
      models: {
        REASONING: activeRow.reasoningModel,
        ECONOMICAL: activeRow.economicalModel,
        VISION: activeRow.visionModel,
      },
      extraHeaders,
      timeoutMs: activeRow.timeoutMs,
      maxTotalTokens: activeRow.maxTotalTokens,
      fallbackToLocal: activeRow.fallbackToLocal,
    });
    return true;
  } catch {
    // Never break deterministic offline execution if DB hydration fails transiently
    return false;
  }
}

/**
 * Wraps a `ModelGateway` (defaulting to the process-wide `defaultModelGateway`
 * singleton) into a clean `ExplorationLlmClient` / `EvolutionLlmClient` adapter.
 *
 * Every invocation routes through `gateway.complete(...)`, which automatically
 * increments `defaultModelGateway.getUsageSummary()` (`totalRequests`,
 * `promptTokens`, `completionTokens`, `totalTokens`, `byTier`, `byProvider`).
 */
export function createGatewayLlmClient(
  gateway: ModelGateway = defaultModelGateway
): GatewayLlmClient {
  return {
    isRemoteActive(): boolean {
      return gateway.resolveProvider().kind !== 'local-heuristic';
    },

    async completeJson<T = Record<string, unknown>>(req: {
      tier: ModelTier;
      systemPrompt: string;
      userPrompt: string;
      taskHint: string;
      maxTokens?: number;
      temperature?: number;
    }): Promise<GatewayLlmResponse<T>> {
      const response = await gateway.complete({
        tier: req.tier,
        messages: [
          { role: 'system', content: req.systemPrompt },
          { role: 'user', content: req.userPrompt },
        ],
        taskHint: req.taskHint,
        maxTokens: req.maxTokens ?? 900,
        temperature: req.temperature ?? 0.2,
        responseFormat: 'json',
      });

      // Safely extract structured JSON even when reasoning models emit prose or <think> tags
      const parsed = extractFlexibleJsonObject(response.content);

      return {
        data: parsed.value as T,
        model: response.model,
        provider: response.provider,
        tier: response.tier,
        fallbackUsed: response.fallbackUsed || !parsed.ok,
        latencyMs: response.latencyMs,
        usage: {
          promptTokens: response.usage.promptTokens,
          completionTokens: response.usage.completionTokens,
          totalTokens: response.usage.totalTokens,
          estimatedCostUsd: response.usage.estimatedCostUsd,
        },
      };
    },
  };
}

/**
 * Computes a bounded `maxLlmCalls` cap from exploration step and token budgets.
 * Baseline scales between `[6, 16]` at `floor(maxSteps / 2)` and respects hard
 * `budget.maxTokens` caps (~2,500 tokens estimated per exploration LLM call).
 */
export function computeExplorationMaxLlmCalls(
  maxSteps: number,
  maxTokens?: number
): number {
  const safeSteps = Number.isFinite(maxSteps) && maxSteps > 0 ? maxSteps : 12;
  const baseCalls = Math.min(16, Math.max(6, Math.floor(safeSteps / 2)));

  if (maxTokens === undefined || !Number.isFinite(maxTokens)) {
    return baseCalls;
  }
  if (maxTokens <= 0) {
    return 0;
  }
  const tokenBoundedCalls = Math.max(1, Math.floor(maxTokens / 2_500));
  return Math.min(baseCalls, tokenBoundedCalls);
}

/**
 * Extracts string action identifiers from a Prisma `PermissionPolicy.actionsJson` field.
 */
function readPolicyActions(actionsJson: unknown): string[] {
  if (!Array.isArray(actionsJson)) return [];
  return actionsJson
    .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    .map((item) => item.trim());
}

/**
 * Safely inspects an optional free-form `metadata` map attached to a `TargetActor`.
 */
function readActorMetadata(actor: TargetActor): Record<string, unknown> {
  const raw = (actor as unknown as { metadata?: unknown }).metadata;
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};
}

/**
 * Derives per-role natural-language RBAC expectations purely from `TargetProfile.actors`
 * (permissions, credentials, and optional metadata) and Prisma `PermissionPolicy` rows.
 *
 * Zero target-specific domain hardcoding: contrasts each role's granted permissions
 * against the union of permissions across all project roles.
 */
export function buildRoleExpectations(
  targetProfile: TargetProfile,
  permissionPolicies: readonly ExpectedPermissionPolicySlice[] = []
): Record<string, string> {
  const roleGroups = new Map<
    string,
    {
      names: Set<string>;
      descriptions: Set<string>;
      allowedPermissions: Set<string>;
      deniedRules: Set<string>;
      scopeModes: Set<string>;
      deptIds: Set<string>;
      tenantIds: Set<string>;
      canViewRawRates: Set<string>;
    }
  >();

  const ensureGroup = (role: string) => {
    let group = roleGroups.get(role);
    if (!group) {
      group = {
        names: new Set(),
        descriptions: new Set(),
        allowedPermissions: new Set(),
        deniedRules: new Set(),
        scopeModes: new Set(),
        deptIds: new Set(),
        tenantIds: new Set(),
        canViewRawRates: new Set(),
      };
      roleGroups.set(role, group);
    }
    return group;
  };

  // Build the cross-role permission universe so missing capabilities can be derived generically
  const permissionUniverse = new Set<string>();

  for (const actor of targetProfile.actors) {
    const role = actor.role.trim();
    if (!role) continue;
    const group = ensureGroup(role);
    if (actor.name) group.names.add(actor.name);
    if (actor.tenantId) group.tenantIds.add(actor.tenantId);

    // Collect every declared actor permission into both role bucket and global universe
    for (const perm of actor.permissions ?? []) {
      const cleaned = perm.trim();
      if (cleaned) {
        group.allowedPermissions.add(cleaned);
        permissionUniverse.add(cleaned);
      }
    }

    const meta = readActorMetadata(actor);
    const creds = actor.credentials ?? {};

    // Read profile-provided role descriptions, scope modes, and sensitive-rate flags
    // without hardcoding any domain-specific role names or product terminology.
    const description =
      typeof meta.description === 'string' && meta.description.trim()
        ? meta.description.trim()
        : '';
    if (description) group.descriptions.add(description);

    const scopeMode =
      typeof meta.scopeMode === 'string' && meta.scopeMode.trim()
        ? meta.scopeMode.trim()
        : typeof creds.scopeMode === 'string' && creds.scopeMode.trim()
          ? creds.scopeMode.trim()
          : '';
    if (scopeMode) group.scopeModes.add(scopeMode);

    // Record raw-rate visibility constraints (`0` / `false` strictly forbids raw rates)
    const rawRateVal = meta.canViewRawRate ?? creds.canViewRawRate;
    if (rawRateVal !== undefined && rawRateVal !== null && String(rawRateVal).trim() !== '') {
      group.canViewRawRates.add(String(rawRateVal).trim().toLowerCase());
    }

    if (typeof creds.deptId === 'string' && creds.deptId.trim()) {
      group.deptIds.add(creds.deptId.trim());
    }
  }

  // Merge database-backed EXPECTED PermissionPolicy rows into per-role allow/deny sets
  for (const policy of permissionPolicies) {
    const role = policy.role.trim();
    // Skip composite pipe-delimited API guard expressions when building per-role profiles
    if (!role || role.includes('|')) continue;
    const group = ensureGroup(role);
    const actions = readPolicyActions(policy.actionsJson);
    const effect = policy.effect.toUpperCase();

    if (effect === 'DENY') {
      group.deniedRules.add(
        `${policy.resource}${actions.length > 0 ? `(${actions.join(',')})` : ''}`
      );
    } else {
      for (const action of actions) {
        group.allowedPermissions.add(action);
        permissionUniverse.add(action);
      }
    }
  }

  // Classify universe capability classes to infer objective read-only/admin boundaries
  const universeList = Array.from(permissionUniverse);
  const universeHasWrite = universeList.some((p) => WRITE_PERMISSION_REGEX.test(p));
  const universeHasAdmin = universeList.some((p) => ADMIN_PERMISSION_REGEX.test(p));
  const universeHasNonAdmin = universeList.some((p) => !ADMIN_PERMISSION_REGEX.test(p));
  const universeHasRawRate = universeList.some((p) => RAW_RATE_PERMISSION_REGEX.test(p));

  const expectations: Record<string, string> = {};

  for (const [role, group] of roleGroups.entries()) {
    const allowed = Array.from(group.allowedPermissions);
    const lacked = universeList.filter((p) => !group.allowedPermissions.has(p));
    const parts: string[] = [];

    const namePart =
      group.names.size > 0 ? `（示例账号：${Array.from(group.names).slice(0, 3).join('、')}）` : '';
    const descPart =
      group.descriptions.size > 0 ? `定位：${Array.from(group.descriptions).join('；')}。` : '';
    parts.push(`角色 ${role}${namePart}。${descPart}`);

    if (allowed.length > 0) {
      parts.push(`已授权权限：[${allowed.slice(0, 16).join(', ')}]。`);
    }

    const roleHasWrite = allowed.some((p) => WRITE_PERMISSION_REGEX.test(p));
    const roleHasAdmin = allowed.some((p) => ADMIN_PERMISSION_REGEX.test(p));
    const roleHasNonAdmin = allowed.some((p) => !ADMIN_PERMISSION_REGEX.test(p));
    const roleHasRawRate = allowed.some((p) => RAW_RATE_PERMISSION_REGEX.test(p));

    // Synthesize generic capability boundaries purely from cross-role permission contrasts
    if (universeHasWrite && !roleHasWrite && allowed.length > 0) {
      parts.push(
        '该角色不含任何写权限，属于只读角色，严禁看到或操作数据填报、新增、编辑、删除、驳回等写操作入口。'
      );
    }
    if (universeHasAdmin && !roleHasAdmin) {
      parts.push(
        '该角色无系统管理权限，严禁访问系统管理、用户/角色/部门管理及模型配置等管理员菜单或页面。'
      );
    }
    if (roleHasAdmin && universeHasNonAdmin && !roleHasNonAdmin) {
      parts.push(
        '该角色仅拥有系统管理类权限，严禁访问普通业务台账、经营报表、业务填报或未授权的业务/AI 功能菜单与数据。'
      );
    }

    // Surface explicit sensitive rate/attribute restrictions declared on the profile
    const explicitlyForbidsRawRate =
      group.canViewRawRates.has('0') || group.canViewRawRates.has('false');
    if (explicitlyForbidsRawRate || (universeHasRawRate && !roleHasRawRate && roleHasNonAdmin)) {
      parts.push('严禁查看或暴露原始单价/敏感费率明文数据（canViewRawRate=0）。');
    }

    // Attach tenant, department, and explicit scope isolation directives
    if (group.scopeModes.size > 0) {
      parts.push(`数据范围策略：${Array.from(group.scopeModes).join('、')}。`);
    }
    if (group.tenantIds.size > 0 || group.deptIds.size > 0) {
      const scopeTags: string[] = [];
      if (group.tenantIds.size > 0) {
        scopeTags.push(`tenantId=${Array.from(group.tenantIds).join('/')}`);
      }
      if (group.deptIds.size > 0) {
        scopeTags.push(`deptId=${Array.from(group.deptIds).join('/')}`);
      }
      parts.push(`数据隔离边界（${scopeTags.join('，')}）：严禁越权查看跨租户或未授权部门数据。`);
    }

    if (group.deniedRules.size > 0) {
      parts.push(
        `明确禁止策略：${Array.from(group.deniedRules).slice(0, 8).join('；')}。`
      );
    }

    // Enumerate ungranted permissions so LLM semantic audits have concrete RBAC evidence
    if (lacked.length > 0) {
      parts.push(
        `未授予权限（若页面菜单、操作按钮或数据接口暴露对应能力即属越权）：${lacked.slice(0, 12).join(', ')}。`
      );
    }

    expectations[role] = parts.join(' ').replace(/\s+/g, ' ').trim();
  }

  return expectations;
}

/**
 * Loads up to 25 top high-trust expected `BusinessRule` entries plus `PermissionPolicy`
 * summaries from PostgreSQL and builds profile/DB-driven `roleExpectations`.
 */
export async function loadExplorationLlmContext(
  projectId: string,
  targetProfile: TargetProfile
): Promise<{
  businessRulesContext: ExplorationBusinessRuleContextItem[];
  roleExpectations: Record<string, string>;
}> {
  const [rawRules, rawPolicies] = await Promise.all([
    prisma.businessRule.findMany({
      where: { projectId, modelSide: 'EXPECTED' },
      select: {
        code: true,
        name: true,
        description: true,
        trustLevel: true,
        approvalStatus: true,
        confidence: true,
      },
      orderBy: [{ updatedAt: 'desc' }],
      take: 150,
    }),
    prisma.permissionPolicy.findMany({
      where: { projectId, modelSide: 'EXPECTED' },
      select: {
        name: true,
        role: true,
        resource: true,
        actionsJson: true,
        effect: true,
      },
      orderBy: [{ updatedAt: 'desc' }],
      take: 80,
    }),
  ]);

  // Deduplicate rules by normalized text and prioritize CRITICAL/HIGH/APPROVED/RBAC rules
  const seenNormalizedText = new Set<string>();
  const scoredRules: Array<{ score: number; item: ExplorationBusinessRuleContextItem }> = [];

  for (const rule of rawRules) {
    const cleanName = normalizeSnippet(rule.name, 140);
    const cleanDesc = rule.description ? normalizeSnippet(rule.description, 240) : null;
    const dedupKey = (cleanDesc || cleanName).toLowerCase();
    if (!dedupKey || seenNormalizedText.has(dedupKey)) {
      continue;
    }
    seenNormalizedText.add(dedupKey);

    let score = 0;
    const trust = (rule.trustLevel ?? 'MEDIUM').toUpperCase();
    // Weight higher-trust ground-truth rules strongly above inferred draft rules
    if (trust === 'CRITICAL') score += 50;
    else if (trust === 'HIGH') score += 30;
    else if (trust === 'MEDIUM') score += 15;
    else score += 5;

    if ((rule.approvalStatus ?? '').toUpperCase() === 'APPROVED') score += 25;
    if (PRIORITY_RULE_KEYWORD_REGEX.test(`${rule.code} ${cleanName} ${cleanDesc ?? ''}`)) {
      score += 20;
    }
    if (NOISY_RULE_PREFIX_REGEX.test(cleanName)) {
      score -= 8;
    }
    score += Math.round((rule.confidence ?? 0.5) * 10);

    scoredRules.push({
      score,
      item: {
        code: rule.code,
        name: cleanName,
        description: cleanDesc,
        trustLevel: rule.trustLevel,
      },
    });
  }

  scoredRules.sort((a, b) => b.score - a.score);

  // Summarize EXPECTED PermissionPolicy rows by (role, effect) so RBAC boundaries
  // always accompany domain business rules within the 25-item LLM prompt budget.
  const policySummaries: ExplorationBusinessRuleContextItem[] = [];
  const policyGroups = new Map<string, { role: string; effect: string; resources: Set<string>; actions: Set<string> }>();
  for (const policy of rawPolicies) {
    const role = policy.role.trim();
    if (!role || role.includes('|')) continue;
    const effect = policy.effect.toUpperCase();
    const key = `${role}:${effect}`;
    let grp = policyGroups.get(key);
    if (!grp) {
      grp = { role, effect, resources: new Set(), actions: new Set() };
      policyGroups.set(key, grp);
    }
    if (policy.resource) grp.resources.add(policy.resource);
    for (const action of readPolicyActions(policy.actionsJson)) {
      grp.actions.add(action);
    }
  }

  // Reserve up to 6 concise per-role RBAC policy summaries and fill remaining slots with top rules
  for (const grp of policyGroups.values()) {
    const actionsList = Array.from(grp.actions).slice(0, 14).join(', ');
    const resourcesList = Array.from(grp.resources).slice(0, 6).join(', ');
    policySummaries.push({
      code: `RBAC-${grp.role}-${grp.effect}`,
      name: `角色 ${grp.role} ${grp.effect === 'DENY' ? '禁止' : '预期允许'}权限策略`,
      description: normalizeSnippet(
        `资源范围：${resourcesList || '全局'}；权限动作：${actionsList || '无'}`,
        240
      ),
      trustLevel: 'HIGH',
    });
    if (policySummaries.length >= 6) break;
  }

  // Merge prioritized business rules with RBAC policy summaries capped cleanly at 25 items
  const maxRuleSlots = Math.max(0, 25 - policySummaries.length);
  const businessRulesContext = [
    ...scoredRules.slice(0, maxRuleSlots).map((entry) => entry.item),
    ...policySummaries,
  ].slice(0, 25);

  const roleExpectations = buildRoleExpectations(targetProfile, rawPolicies);

  return { businessRulesContext, roleExpectations };
}

/**
 * Returns `true` when an exploration anomaly meets the Defect Center auto-promotion
 * severity bar (`CRITICAL` or `HIGH`).
 */
export function isHighPriorityExplorationAnomaly(
  anomaly: Pick<PromotableExplorationAnomaly, 'severity'>
): boolean {
  return anomaly.severity === 'CRITICAL' || anomaly.severity === 'HIGH';
}

/**
 * Maps an autonomous exploration anomaly kind onto the canonical AQA `DefectCategory`.
 */
export function mapExplorationAnomalyCategory(kind: string): DefectCategory {
  switch (kind) {
    case 'RBAC_VIOLATION':
      return 'SECURITY_PERMISSION';
    case 'BUSINESS_RULE_VIOLATION':
      return 'BUSINESS_RULE_VIOLATION';
    case 'LLM_SEMANTIC_DEFECT':
      return 'FUNCTIONAL';
    case 'HTTP_5XX':
      return 'PERFORMANCE_RELIABILITY';
    case 'HTTP_4XX_ERROR':
      return 'API_CONTRACT';
    default:
      return 'UI_UX';
  }
}

/**
 * Builds a minimal reproducible Playwright `TestDslDocument` for an exploration
 * anomaly (`actor.login` + `browser.goto` to the offending actor+route).
 */
export function buildExplorationReproDsl(
  anomaly: PromotableExplorationAnomaly,
  targetProfile: TargetProfile,
  stateUrl?: string
): TestDslDocument {
  const matchedActor =
    (anomaly.actorRole
      ? targetProfile.actors.find(
          (a) => a.role.toLowerCase() === anomaly.actorRole?.toLowerCase()
        )
      : undefined) ??
    targetProfile.actors.find((a) => a.authStrategy.type !== 'none');

  const webBase =
    targetProfile.endpoints.find((e) => e.kind === 'web')?.baseUrl ??
    targetProfile.environments[0]?.baseUrl ??
    'http://127.0.0.1:8080';

  const normalizedRoute = anomaly.route.startsWith('/')
    ? anomaly.route
    : `/${anomaly.route}`;
  const candidateUrl = anomaly.url ?? stateUrl;
  const targetUrl =
    candidateUrl && /^https?:\/\//i.test(candidateUrl)
      ? candidateUrl
      : `${webBase.replace(/\/$/, '')}${normalizedRoute}`;

  const hash8 = createHash('sha256')
    .update(`${anomaly.actorRole ?? anomaly.persona ?? 'anon'}|${anomaly.kind}|${normalizedRoute}`)
    .digest('hex')
    .slice(0, 8)
    .toUpperCase();

  const steps: TestDslDocument['steps'] = [];
  if (matchedActor && matchedActor.authStrategy.type !== 'none') {
    steps.push({
      id: 'login_actor',
      action: 'actor.login',
      actor: matchedActor.id,
      params: {},
    });
  }
  steps.push({
    id: 'open_anomaly_route',
    action: 'browser.goto',
    ...(matchedActor ? { actor: matchedActor.id } : {}),
    params: { url: targetUrl },
    saveAs: 'reproPage',
  });

  const assertionLayer: OracleLayer =
    anomaly.kind === 'RBAC_VIOLATION'
      ? 'SECURITY_PERMISSION'
      : anomaly.kind === 'BUSINESS_RULE_VIOLATION'
        ? 'BUSINESS_INVARIANT'
        : 'UI';

  return parseTestDsl({
    id: `REPRO_EXP_${hash8}`,
    version: '1.0',
    name: normalizeSnippet(
      anomaly.title || `[Exploration] ${anomaly.kind} at ${normalizedRoute}`,
      120
    ),
    description: normalizeSnippet(anomaly.message, 300),
    strategy: anomaly.kind === 'RBAC_VIOLATION' ? 'SECURITY_ABUSE' : 'AI_EXPLORATORY',
    priority: anomaly.severity === 'CRITICAL' ? 'P0' : 'P1',
    tags: [
      'exploration-repro',
      `kind:${anomaly.kind.toLowerCase()}`,
      ...(anomaly.actorRole ? [`role:${anomaly.actorRole}`] : []),
    ],
    steps,
    assertions: [
      {
        id: 'assert_no_exploration_anomaly',
        name: `Verify zero ${anomaly.kind} at ${normalizedRoute}`,
        type: 'not_empty',
        layer: assertionLayer,
        priority: anomaly.severity === 'CRITICAL' ? 'P0' : 'P1',
        target: '${reproPage.url}',
      },
    ],
  });
}

/**
 * Constructs a complete `AnalyzeDefectInput` payload for promoting a `CRITICAL`
 * or `HIGH` exploration anomaly into `QualityEvolutionEngine.analyzeAndRecordDefect`.
 */
export function buildExplorationAnomalyDefectInput(params: {
  projectId: string;
  testRunId: string;
  anomaly: PromotableExplorationAnomaly;
  stateUrl?: string;
  targetProfile: TargetProfile;
  roleExpectations: Record<string, string>;
  llmClient: ExplorationLlmClient;
}): AnalyzeDefectInput {
  const { anomaly, targetProfile, roleExpectations } = params;
  const actorLabel = anomaly.actorRole || anomaly.persona || 'anonymous';
  const category = mapExplorationAnomalyCategory(anomaly.kind);

  const title = anomaly.title
    ? `[AI探索:${actorLabel}] ${normalizeSnippet(anomaly.title, 110)}`
    : `[Exploration:${actorLabel}] ${anomaly.kind} at ${anomaly.route}`;

  const descParts = [anomaly.message];
  if (anomaly.ruleCode) descParts.push(`关联规则：${anomaly.ruleCode}`);
  if (anomaly.llmModel) descParts.push(`检出模型：${anomaly.llmModel}`);
  if (anomaly.remediation) descParts.push(`修复建议：${anomaly.remediation}`);

  const roleExpectation = anomaly.actorRole ? roleExpectations[anomaly.actorRole] : undefined;
  const expectedBehavior =
    anomaly.kind === 'RBAC_VIOLATION' && roleExpectation
      ? roleExpectation
      : anomaly.kind === 'BUSINESS_RULE_VIOLATION' && anomaly.ruleCode
        ? `路由 ${anomaly.route} 必须严格满足业务规则 ${anomaly.ruleCode}，不得出现规则违例`
        : `角色 ${actorLabel} 访问路由 ${anomaly.route} 时不应出现 ${anomaly.kind} 异常`;

  const evidenceUris: string[] = [];
  if (anomaly.screenshotPath) evidenceUris.push(anomaly.screenshotPath);
  if (anomaly.evidenceId) evidenceUris.push(`/api/v1/evidences/${anomaly.evidenceId}/file`);

  return {
    projectId: params.projectId,
    testRunId: params.testRunId,
    title,
    description: descParts.join('\n'),
    category,
    severity: anomaly.severity,
    oracleLayer: 'UI',
    expectedBehavior,
    actualBehavior: anomaly.remediation
      ? `${anomaly.message}（建议：${anomaly.remediation}）`
      : anomaly.message,
    screenshotUri: anomaly.screenshotPath,
    evidenceUris,
    affectedActors: anomaly.actorRole ? [anomaly.actorRole] : [],
    failingDsl: buildExplorationReproDsl(anomaly, targetProfile, params.stateUrl),
    llmClient: params.llmClient,
    persist: true,
  };
}

/**
 * Computes an incremental {@link RunLlmUsageSummary} between two snapshots of
 * `defaultModelGateway.getUsageSummary()` for `PROMPT_DRIVEN` / `FULL` runs.
 */
export function computeGatewayUsageDelta(
  before: TokenUsageSummary,
  after: TokenUsageSummary,
  activeModel: string
): RunLlmUsageSummary {
  const calls = Math.max(0, after.totalRequests - before.totalRequests);
  const fallbackCalls = Math.max(
    0,
    (after.byProvider['local-heuristic']?.requests ?? 0) -
      (before.byProvider['local-heuristic']?.requests ?? 0)
  );
  const remoteCalls = Math.max(0, calls - fallbackCalls);
  const promptTokens = Math.max(0, after.promptTokens - before.promptTokens);
  const completionTokens = Math.max(0, after.completionTokens - before.completionTokens);
  const totalTokens = Math.max(0, after.totalTokens - before.totalTokens);
  const estimatedCostUsd = Number(
    Math.max(0, after.estimatedCostUsd - before.estimatedCostUsd).toFixed(6)
  );

  const byTier: Record<string, { calls: number; totalTokens: number }> = {};
  for (const tier of ['REASONING', 'ECONOMICAL', 'VISION'] as const) {
    const tierCalls = Math.max(
      0,
      (after.byTier[tier]?.requests ?? 0) - (before.byTier[tier]?.requests ?? 0)
    );
    const tierTokens = Math.max(
      0,
      (after.byTier[tier]?.totalTokens ?? 0) - (before.byTier[tier]?.totalTokens ?? 0)
    );
    if (tierCalls > 0 || tierTokens > 0) {
      byTier[tier] = { calls: tierCalls, totalTokens: tierTokens };
    }
  }

  const byModel: Record<string, { calls: number; totalTokens: number }> =
    calls > 0 ? { [activeModel]: { calls, totalTokens } } : {};

  return {
    enabled: calls > 0,
    calls,
    remoteCalls,
    fallbackCalls,
    promptTokens,
    completionTokens,
    totalTokens,
    estimatedCostUsd,
    byModel,
    byTier,
  };
}

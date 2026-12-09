/**
 * @module @aqa/engine-exploration
 *
 * Multi-persona, value-guided Autonomous Browser Exploration Engine (§3.4).
 *
 * Key architectural features:
 * 1. **Automatic Authenticated SPA Bootstrapping**: Supports both API cookie
 *    bootstrap (`finops-aes-sms` AES-128-ECB + `Set-Cookie` injection, generic
 *    `cookie` auth) and full Playwright UI login (`#/login-sms`, `#/login`) so
 *    both HttpOnly session cookies AND Vue `localStorage` (`user_info`,
 *    `company_id`, `team_id`, `menus`, `permission`) match a real user session.
 * 2. **Knowledge Graph Route Seeding**: Accepts explicit `seedRoutes` and
 *    automatically queries safe non-parameterized `ROUTE` nodes from Prisma
 *    `KnowledgeNode`, expanding the frontier across authenticated SPA views.
 * 3. **Safe Element-Plus / Vant SPA Control Exploration**: Expands collapsed
 *    `.el-sub-menu__title` groups, discovers `.el-menu-item`, `[role="tab"]`,
 *    `.el-tabs__item`, `.van-tabbar-item`, and safe links/buttons, while
 *    strictly blocking any destructive or mutating control.
 * 4. **State Fingerprint Deduplication & Value Scoring**: Normalizes dynamic
 *    UUIDs, timestamps, and numeric IDs before SHA-256 fingerprinting and
 *    ranks frontier actions using the exact 7-term weighted exploration value
 *    formula (`0.30*novelty + 0.25*businessRisk + 0.20*ruleCoverage +
 *    0.15*diffRelevance + 0.10*defectRelevance - repeatPenalty - costPenalty`).
 */
import { createCipheriv, createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { prisma, type PrismaClient } from '@aqa/database';
import { EvidenceStore } from '@aqa/evidence-sdk';
import { PolicyEngine } from '@aqa/policy-engine';
import {
  EXPLORATION_PERSONAS,
  type ExplorationPersona,
  type TargetActor,
  type TargetProfile,
} from '@aqa/shared-types';

/** Search strategy governing how the exploration engine pops items from its frontier. */
export type ExplorationStrategy =
  | 'BFS'
  | 'DFS'
  | 'COVERAGE_GUIDED'
  | 'RISK_GUIDED'
  | 'BEAM_SEARCH';

/**
 * Interactive UI control extracted from a rendered page DOM.
 */
export interface InteractiveControlDescriptor {
  /** Lowercased HTML tag name (`a`, `button`, `li`, `div`, etc.). */
  tag: string;
  /** Optional ARIA role (`tab`, `menuitem`, `button`, etc.). */
  role?: string;
  /** Visible trimmed text, `aria-label`, `title`, or `placeholder`. */
  label: string;
  /** Resilient Playwright selector targeting this control. */
  selector: string;
  /** Resolved `href` when the element is an anchor link. */
  href?: string;
  /** HTML `type` attribute or synthetic SPA category (`el-menu-item`, `el-tab`, `van-tabbar`). */
  controlType?: string;
  /** CSS class snapshot aiding SPA navigation classification. */
  className?: string;
}

/**
 * Structural DOM snapshot hashed by `computeStateFingerprint` to deduplicate
 * equivalent SPA states across exploration steps.
 */
export interface PageStateSnapshot {
  route: string;
  actorRole: string;
  controls: ReadonlyArray<{
    tag: string;
    role?: string;
    label?: string;
    controlType?: string;
  }>;
  modals: readonly string[];
  keyDataShape: {
    tableHeaders?: readonly string[];
    rowBucket?: 'empty' | 'single' | 'list';
    kpiLabels?: readonly string[];
    formFields?: readonly string[];
  };
}

/**
 * Output of `computeStateFingerprint` containing the 32-hex SHA-256 digest and
 * canonicalized route string.
 */
export interface StateFingerprintResult {
  fingerprint: string;
  canonicalRoute: string;
  canonicalSignature: string;
}

/** Default AES-128-ECB key used by the FinOps gateway SMS login endpoint. */
const DEFAULT_FINOPS_AES_KEY = 'TJngXa4Y6BSWIw==';

/** Matches RFC-4122 UUIDs so record-specific URLs normalize to `:uuid`. */
const UUID_REGEX =
  /\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b/gi;
/** Matches ISO-8601 dates/timestamps so clock drift does not fracture state fingerprints. */
const ISO_TIMESTAMP_REGEX =
  /\b\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?Z?)?\b/g;
/** Matches 4+ digit numeric identifiers embedded in dynamic labels/query values. */
const LONG_NUMERIC_ID_REGEX = /\b\d{4,}\b/g;
/** Volatile cache-buster and tracing query parameters excluded from canonical routes. */
const DYNAMIC_QUERY_PARAMS = new Set([
  't',
  '_t',
  'ts',
  '_ts',
  'timestamp',
  'nonce',
  'requestid',
  'traceid',
  'token',
  'rand',
]);

/**
 * Strict safety pattern blocking destructive, write-mutating, or session-ending
 * controls during autonomous exploration (both Chinese & English enterprise UI).
 */
export const DESTRUCTIVE_CONTROL_PATTERN =
  /删除|停用|禁用|注销|退出|重置|保存|提交|确认|新增|创建|导入|导出|清空|驳回|作废|归档|delete|remove|disable|deactivate|logout|sign\s*out|log\s*out|save|submit|confirm|create|add\s*new|import|export|reset|clear|purge|destroy/i;

/**
 * Pattern identifying non-navigable, authentication-only, or error-page routes
 * that should never be seeded into the authenticated exploration frontier.
 */
const UNSAFE_OR_NON_NAVIGABLE_ROUTE_PATTERN =
  /(?:^|\/)(login(?:-sms)?|logout|register|404|403|500|error|forbidden|unauthorized|not-found|redirect)(?:$|\/|\?)/i;

/**
 * H5-only mobile route prefixes excluded by default when exploring a PC Web
 * endpoint so the frontier focuses on real desktop views instead of 404 stubs.
 */
export const H5_ONLY_ROUTE_PATTERN =
  /^\/(ledger|mine|overview|push|ai-entry)(\/|$)/i;

/**
 * High-risk business and administrative route segments prioritized for
 * `REASONING`-tier semantic RBAC & business-rule auditing.
 */
const HIGH_RISK_AUDIT_ROUTE_PATTERN =
  /\/(report|data-maintenance|administration|personnel|portfolio|cost-disputes|reminders|admin|role|permission|finance|budget|contract|rate)/i;

/**
 * Determines whether a target web URL or endpoint descriptor belongs to a
 * mobile H5 application rather than a PC Web portal.
 */
function isH5WebEndpoint(baseUrl?: string): boolean {
  if (!baseUrl) return false;
  const lower = baseUrl.toLowerCase();
  // Explicit PC portal prefixes (e.g. `#/projectpilot`) are never treated as H5.
  if (lower.includes('/projectpilot')) return false;
  return /\/h5(?:\/|$|#)|:5175\b|\bh5\b|mobile/.test(lower);
}

/**
 * Returns `true` when an interactive control's label, selector, or `href`
 * indicates a destructive, mutating, or logout action that autonomous
 * exploration MUST NEVER click.
 */
export function isDestructiveControl(
  label: string,
  selector = '',
  href = ''
): boolean {
  return DESTRUCTIVE_CONTROL_PATTERN.test(`${label} ${selector} ${href}`);
}

/**
 * Filters a list of discovered DOM controls down to safe, read-only navigation
 * targets (same-origin links, Element-Plus menu items/tabs, Vant tabbar items,
 * and non-destructive buttons), strictly excluding destructive actions and
 * external-origin links.
 */
export function filterSafeInteractiveControls(
  controls: readonly InteractiveControlDescriptor[],
  options: {
    originHosts?: ReadonlySet<string>;
    visitedKeys?: ReadonlySet<string>;
  } = {}
): InteractiveControlDescriptor[] {
  const safe: InteractiveControlDescriptor[] = [];
  const seenInBatch = new Set<string>();

  for (const ctrl of controls) {
    // 1. Hard safety barrier: never click destructive, write, export, or logout controls
    if (isDestructiveControl(ctrl.label, ctrl.selector, ctrl.href ?? '')) {
      continue;
    }

    // 2. Validate same-origin constraint when an explicit HTTP(S) href is present
    if (ctrl.href && /^https?:\/\//i.test(ctrl.href)) {
      if (options.originHosts && options.originHosts.size > 0) {
        try {
          const host = new URL(ctrl.href).hostname;
          if (!options.originHosts.has(host)) continue;
        } catch {
          continue;
        }
      }
    }

    // 3. Require either a valid href OR a recognized SPA navigation/tab control with label/selector
    const isSpaNavControl =
      /el-menu-item|el-sub-menu__title|el-tabs__item|van-tabbar-item|van-tab/i.test(
        `${ctrl.controlType ?? ''} ${ctrl.className ?? ''} ${ctrl.selector}`
      ) ||
      ctrl.role === 'tab' ||
      ctrl.role === 'menuitem' ||
      Boolean(ctrl.href && (/^https?:\/\//i.test(ctrl.href) || ctrl.href.startsWith('#')));

    const isSafeReadButton =
      (ctrl.tag === 'button' || ctrl.role === 'button') &&
      ctrl.label.trim().length > 0 &&
      /查看|详情|切换|筛选|展开|总览|报表|台账|实际经营|kpi|tab|view|detail|switch|overview|report/i.test(
        ctrl.label
      );

    if (!isSpaNavControl && !isSafeReadButton) {
      continue;
    }

    const dedupKey = ctrl.href
      ? `href:${ctrl.href}`
      : `click:${ctrl.selector}|${ctrl.label.toLowerCase()}`;
    if (seenInBatch.has(dedupKey) || options.visitedKeys?.has(dedupKey)) {
      continue;
    }
    seenInBatch.add(dedupKey);
    safe.push(ctrl);
  }

  return safe;
}

/**
 * Options controlling endpoint-aware filtering in {@link filterSafeSeedRoutes}.
 */
export interface FilterSeedRoutesOptions {
  /** Target entry URL used to distinguish PC Web portals from H5 mobile apps. */
  baseUrl?: string;
  /** Explicitly retain H5-only routes (`/ledger`, `/mine`, etc.) even on PC Web endpoints. */
  includeH5Routes?: boolean;
}

/**
 * Filters raw Knowledge Graph / profile route paths down to navigable,
 * non-parameterized, non-login SPA routes suitable for seeding exploration.
 * When `options.baseUrl` points to a PC Web endpoint (non-H5 or `#/projectpilot`),
 * H5-only route prefixes are filtered out unless `options.includeH5Routes` is `true`.
 */
export function filterSafeSeedRoutes(
  rawRoutes: readonly string[],
  options: FilterSeedRoutesOptions = {}
): string[] {
  const result: string[] = [];
  const seen = new Set<string>();
  // Exclude mobile H5 routes when targeting a PC Web portal unless explicitly opted in.
  const shouldFilterH5 =
    options.includeH5Routes !== true &&
    Boolean(options.baseUrl) &&
    !isH5WebEndpoint(options.baseUrl);

  for (const raw of rawRoutes) {
    if (!raw || typeof raw !== 'string') continue;
    const trimmed = raw.trim();
    if (!trimmed) continue;
    // Strip leading hash if caller passed `/#/foo` or `#/foo`
    const normalizedPath = trimmed.replace(/^\/?#/, '');
    if (!normalizedPath.startsWith('/') || normalizedPath === '/') continue;
    // Skip dynamic parameterized routes (`/projects/:id`, `/items/{id}`, wildcard `/*`)
    if (/[:{*}]/.test(normalizedPath)) continue;
    // Skip login, logout, and error routes
    if (UNSAFE_OR_NON_NAVIGABLE_ROUTE_PATTERN.test(normalizedPath)) continue;
    // Skip destructive/mutating route patterns
    if (isDestructiveControl(normalizedPath)) continue;
    // Skip H5-only mobile routes on PC Web portals to avoid avoidable 404 landing pages
    if (shouldFilterH5 && H5_ONLY_ROUTE_PATTERN.test(normalizedPath)) continue;

    if (!seen.has(normalizedPath)) {
      seen.add(normalizedPath);
      result.push(normalizedPath);
    }
  }

  return result;
}

/**
 * Encrypts plaintext with AES-128-ECB + PKCS7 padding using Node's native
 * `node:crypto` module (byte-for-byte compatible with FinOps gateway auth).
 */
function encryptFinopsAesEcbNative(
  plain: string,
  key: string = DEFAULT_FINOPS_AES_KEY
): string {
  const cipher = createCipheriv('aes-128-ecb', Buffer.from(key, 'utf8'), null);
  cipher.setAutoPadding(true);
  return Buffer.concat([cipher.update(plain, 'utf8'), cipher.final()]).toString(
    'base64'
  );
}

/**
 * Parses `Set-Cookie` headers from an HTTP login response into Playwright
 * `addCookies` objects bound to the target web origin.
 */
function parseSetCookiesForPlaywright(
  setCookieHeaders: readonly string[],
  targetOrigin: string
): Array<{
  name: string;
  value: string;
  url?: string;
  domain?: string;
  path?: string;
  httpOnly?: boolean;
  secure?: boolean;
}> {
  const parsedOrigin = new URL(targetOrigin);
  const out: Array<{
    name: string;
    value: string;
    domain: string;
    path: string;
    httpOnly?: boolean;
    secure?: boolean;
  }> = [];

  for (const raw of setCookieHeaders) {
    const parts = raw.split(';').map((p) => p.trim());
    if (parts.length === 0) continue;
    const eqIdx = parts[0].indexOf('=');
    if (eqIdx <= 0) continue;
    const name = parts[0].slice(0, eqIdx).trim();
    const value = parts[0].slice(eqIdx + 1).trim();
    const cookie: {
      name: string;
      value: string;
      domain: string;
      path: string;
      httpOnly?: boolean;
      secure?: boolean;
    } = {
      name,
      value,
      domain: parsedOrigin.hostname,
      path: '/',
    };
    for (const attr of parts.slice(1)) {
      const [ak, av] = attr.split('=').map((s) => s.trim());
      const lower = ak.toLowerCase();
      if (lower === 'path' && av) cookie.path = av;
      else if (lower === 'httponly') cookie.httpOnly = true;
      else if (lower === 'secure') cookie.secure = true;
    }
    out.push(cookie);
  }

  return out;
}

/**
 * Strips dynamic timestamps, UUIDs, numeric path IDs, and cache-buster query
 * parameters from a URL/route so equivalent UI states normalize identically.
 */
export function normalizeRouteForFingerprint(rawRoute: string): string {
  try {
    const parsed = /^https?:\/\//i.test(rawRoute)
      ? new URL(rawRoute)
      : new URL(rawRoute.startsWith('/') ? rawRoute : `/${rawRoute}`, 'http://local.aqa');
    const normPath =
      parsed.pathname
        .replace(UUID_REGEX, ':uuid')
        .replace(/\/\d+(?=\/|$)/g, '/:id')
        .replace(ISO_TIMESTAMP_REGEX, ':ts')
        .replace(/\/+$/, '') || '/';

    const stableParams: string[] = [];
    for (const [k, v] of parsed.searchParams.entries()) {
      if (DYNAMIC_QUERY_PARAMS.has(k.toLowerCase())) continue;
      const normV = v
        .replace(UUID_REGEX, ':uuid')
        .replace(ISO_TIMESTAMP_REGEX, ':ts')
        .replace(LONG_NUMERIC_ID_REGEX, ':num');
      stableParams.push(`${k}=${normV}`);
    }
    stableParams.sort();
    const hashPath = parsed.hash
      ? parsed.hash
          .replace(UUID_REGEX, ':uuid')
          .replace(/\/\d+(?=\/|$)/g, '/:id')
          .replace(ISO_TIMESTAMP_REGEX, ':ts')
      : '';

    return `${normPath}${stableParams.length > 0 ? `?${stableParams.join('&')}` : ''}${hashPath}`;
  } catch {
    return rawRoute
      .replace(UUID_REGEX, ':uuid')
      .replace(ISO_TIMESTAMP_REGEX, ':ts')
      .replace(LONG_NUMERIC_ID_REGEX, ':num');
  }
}

/** Normalizes volatile numeric/date tokens out of UI control labels and modal titles. */
function normalizeDynamicText(text: string): string {
  return text
    .replace(UUID_REGEX, ':uuid')
    .replace(ISO_TIMESTAMP_REGEX, ':ts')
    .replace(LONG_NUMERIC_ID_REGEX, ':num')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
}

/**
 * Computes canonical State Fingerprint:
 * `sha256(route + actorRole + interactiveControlsSignature + modalState + keyDataShape)`
 * stripping dynamic timestamps, UUIDs, and volatile record IDs so identical
 * page states collapse while distinct roles/modals produce distinct states.
 */
export function computeStateFingerprint(
  snapshot: PageStateSnapshot
): StateFingerprintResult {
  const canonicalRoute = normalizeRouteForFingerprint(snapshot.route);
  const actorRole = snapshot.actorRole.trim().toUpperCase();

  const controlTokens = Array.from(
    new Set(
      snapshot.controls.map(
        (c) =>
          `${c.tag.toLowerCase()}|${(c.role ?? '').toLowerCase()}|${(c.controlType ?? '').toLowerCase()}|${normalizeDynamicText(c.label ?? '')}`
      )
    )
  ).sort();

  const modalTokens = Array.from(
    new Set(snapshot.modals.map((m) => normalizeDynamicText(m)).filter(Boolean))
  ).sort();

  const shapePayload = {
    tableHeaders: [...(snapshot.keyDataShape.tableHeaders ?? [])]
      .map(normalizeDynamicText)
      .sort(),
    rowBucket: snapshot.keyDataShape.rowBucket ?? 'empty',
    kpiLabels: [...(snapshot.keyDataShape.kpiLabels ?? [])]
      .map(normalizeDynamicText)
      .sort(),
    formFields: [...(snapshot.keyDataShape.formFields ?? [])]
      .map(normalizeDynamicText)
      .sort(),
  };

  const canonicalSignature = JSON.stringify({
    route: canonicalRoute,
    actorRole,
    controls: controlTokens,
    modalState: modalTokens.length > 0 ? modalTokens : ['none'],
    keyDataShape: shapePayload,
  });

  const fingerprint = createHash('sha256')
    .update(canonicalSignature, 'utf8')
    .digest('hex')
    .slice(0, 32);

  return { fingerprint, canonicalRoute, canonicalSignature };
}

/**
 * Input factors feeding the canonical 7-term exploration action value scorer.
 */
export interface ExplorationValueFactors {
  /** Novelty weight (0..1): unvisited state/route scores 1.0. */
  novelty: number;
  /** Domain business risk weight (0..1): finance/RBAC/tenant routes score high. */
  businessRisk: number;
  /** Business rule / persona coverage alignment weight (0..1). */
  ruleCoverage: number;
  /** Relevance to git diff impacted modules (0..1). */
  diffRelevance: number;
  /** Proximity to historical or active defects (0..1). */
  defectRelevance: number;
  /** Penalty applied to repeatedly visited states/actions. */
  repeatPenalty?: number;
  /** Depth/latency cost penalty keeping search focused. */
  costPenalty?: number;
}

/**
 * Exact Autonomous Exploration Value Scorer (§3.4):
 * `0.30*novelty + 0.25*businessRisk + 0.20*ruleCoverage + 0.15*diffRelevance
 *  + 0.10*defectRelevance - repeatPenalty - costPenalty`
 */
export function scoreExplorationAction(
  factors: ExplorationValueFactors
): number {
  const score =
    0.3 * factors.novelty +
    0.25 * factors.businessRisk +
    0.2 * factors.ruleCoverage +
    0.15 * factors.diffRelevance +
    0.1 * factors.defectRelevance -
    (factors.repeatPenalty ?? 0) -
    (factors.costPenalty ?? 0);
  return Number(score.toFixed(4));
}

/**
 * Token usage chunk reported by an injected {@link ExplorationLlmClient} call.
 * Mirrors `@aqa/model-gateway` `TokenUsage` without introducing a package dependency.
 */
export interface ExplorationLlmUsageChunk {
  /** Input prompt tokens billed for this LLM completion. */
  promptTokens: number;
  /** Output completion tokens billed for this LLM completion. */
  completionTokens: number;
  /** Combined prompt + completion tokens. */
  totalTokens: number;
  /** Estimated USD cost (`0` for offline heuristic fallback). */
  estimatedCostUsd: number;
}

/**
 * Structured JSON completion envelope returned by {@link ExplorationLlmClient.completeJson}.
 */
export interface ExplorationLlmResponse<T = Record<string, unknown>> {
  /** Parsed structured JSON object produced by the LLM. */
  data: T;
  /** Concrete model identifier that fulfilled the request (e.g., `deepseek-v4-pro`). */
  model: string;
  /** Provider backend identifier (e.g., `openai`, `local-heuristic`). */
  provider: string;
  /** Capability tier attributed to this call (`REASONING`, `ECONOMICAL`, `VISION`). */
  tier: 'REASONING' | 'ECONOMICAL' | 'VISION';
  /** `true` when fulfilled via local heuristic fallback rather than a remote LLM. */
  fallbackUsed: boolean;
  /** End-to-end inference latency in milliseconds. */
  latencyMs: number;
  /** Exact or estimated token consumption for this request. */
  usage: ExplorationLlmUsageChunk;
}

/**
 * Clean Dependency-Injection LLM client contract consumed by
 * {@link AutonomousExplorationEngine} for `ECONOMICAL` action planning and
 * `REASONING` semantic RBAC/business-rule bug auditing (zero circular dependency
 * on `@aqa/model-gateway`).
 */
export interface ExplorationLlmClient {
  /** Returns `true` when a remote LLM provider (non-`local-heuristic`) is currently active. */
  isRemoteActive(): boolean;
  /** Executes a structured JSON completion against the configured LLM tier. */
  completeJson<T = Record<string, unknown>>(req: {
    tier: 'REASONING' | 'ECONOMICAL' | 'VISION';
    systemPrompt: string;
    userPrompt: string;
    taskHint: string;
    maxTokens?: number;
    temperature?: number;
  }): Promise<ExplorationLlmResponse<T>>;
}

/**
 * Compact business rule descriptor supplied to the semantic bug auditor prompt.
 */
export interface ExplorationBusinessRuleContext {
  /** Canonical business rule code (e.g., `BR_RBAC_001`). */
  code: string;
  /** Human-readable business rule name. */
  name: string;
  /** Optional detailed rule predicate or constraint description. */
  description?: string | null;
  /** Optional verification trust level (`CONFIRMED`, `HIGH`, `MEDIUM`, etc.). */
  trustLevel?: string;
}

/**
 * Individual LLM decision or semantic page audit insight recorded during exploration
 * and rendered in Console Web's Real-Time Execution Center.
 */
export interface ExplorationLlmInsight {
  /** 1-based exploration step index when this LLM call occurred. */
  step?: number;
  /** Distinguishes `ECONOMICAL` path planning from `REASONING` semantic bug auditing. */
  kind: 'PLANNING' | 'SEMANTIC_AUDIT';
  /** Canonical SPA route inspected during this LLM call. */
  route: string;
  /** Authenticated actor role active during this step. */
  actorRole: string;
  /** Concrete model ID invoked (e.g., `deepseek-v4-flash`, `deepseek-v4-pro`). */
  model: string;
  /** Provider backend identifier (e.g., `openai`, `local-heuristic`). */
  provider?: string;
  /** Indicates whether local heuristic fallback answered instead of a remote LLM. */
  fallbackUsed?: boolean;
  /** Inference latency in milliseconds. */
  latencyMs: number;
  /** Input prompt tokens consumed by this call. */
  promptTokens?: number;
  /** Output completion tokens consumed by this call. */
  completionTokens?: number;
  /** Total tokens consumed by this call. */
  totalTokens: number;
  /** Concise Chinese summary of the LLM planning rationale or audit conclusion. */
  summary: string;
  /** Count of accepted defect findings (`confidence >= 0.7`) for `SEMANTIC_AUDIT` calls. */
  findingsCount?: number;
  /** ISO-8601 timestamp when the insight was recorded. */
  timestamp: string;
}

/**
 * Cumulative LLM call, token, cost, model, and tier usage telemetry persisted into
 * `ExplorationSummary.llmUsage` and `TestRun.summaryJson`.
 */
export interface ExplorationLlmUsageSummary {
  /** `true` when an `llmClient` was wired into this exploration session. */
  enabled: boolean;
  /** Total LLM invocations attempted (remote + fallback). */
  calls: number;
  /** Count of completions served by a live remote LLM provider. */
  remoteCalls: number;
  /** Count of completions served via local heuristic fallback. */
  fallbackCalls: number;
  /** Cumulative prompt tokens across all exploration LLM calls. */
  promptTokens: number;
  /** Cumulative completion tokens across all exploration LLM calls. */
  completionTokens: number;
  /** Cumulative total tokens across all exploration LLM calls. */
  totalTokens: number;
  /** Cumulative estimated USD spend rounded to 6 decimal places. */
  estimatedCostUsd: number;
  /** Per-model call count and token totals (e.g., `deepseek-v4-pro`, `deepseek-v4-flash`). */
  byModel: Record<string, { calls: number; totalTokens: number }>;
  /** Per-tier call count and token totals (`REASONING`, `ECONOMICAL`, `VISION`). */
  byTier: Record<string, { calls: number; totalTokens: number }>;
}

/**
 * Runtime UI/HTTP and AI-audited business/RBAC anomaly automatically detected
 * during autonomous exploration.
 */
export interface ExplorationAnomaly {
  /** Deterministic anomaly ID correlated with the state fingerprint. */
  id: string;
  /** Persona active when the anomaly was observed. */
  persona: ExplorationPersona;
  /** Canonical SHA-256 state fingerprint where the anomaly occurred. */
  stateFingerprint: string;
  /** Normalized route path where the anomaly occurred. */
  route: string;
  /** Anomaly taxonomy discriminator covering runtime faults and AI semantic defects. */
  kind:
    | 'CONSOLE_ERROR'
    | 'PAGE_ERROR'
    | 'HTTP_5XX'
    | 'BLANK_SCREEN'
    | 'UI_NAN_OR_UNDEFINED'
    | 'UI_ERROR_OVERLAY'
    | 'RBAC_VIOLATION'
    | 'BUSINESS_RULE_VIOLATION'
    | 'ROUTE_NOT_FOUND'
    | 'HTTP_4XX_ERROR'
    | 'LLM_SEMANTIC_DEFECT';
  /** Severity ranking fed directly into `QualityEvolutionEngine.analyzeAndRecordDefect`. */
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM';
  /** Optional concise Chinese defect headline suitable for Defect Center promotion. */
  title?: string;
  /** Human-readable diagnostic error message or concrete observed evidence. */
  message: string;
  /** Optional actionable remediation guidance recommended for this anomaly. */
  remediation?: string;
  /** Concrete LLM model ID that identified this defect (when AI-audited). */
  llmModel?: string;
  /** AI semantic detection confidence in `[0, 1]` (only `>= 0.7` findings are recorded). */
  confidence?: number;
  /** Active authenticated actor role when the anomaly was observed. */
  actorRole?: string;
  /** Optional violated `BusinessRule.code` referenced by the semantic auditor. */
  ruleCode?: string;
  /** Optional local path or URI of the captured state screenshot. */
  screenshotPath?: string;
  /** Optional `Evidence.id` persisted in PostgreSQL. */
  evidenceId?: string;
  /** ISO-8601 detection timestamp. */
  timestamp: string;
}

/**
 * Unique discovered application state node rendered in Console Web's ECharts
 * State Transition Graph and credited in CoverageCalculator's exploration loop.
 */
export interface ExploredStateNode {
  /** Canonical 32-hex SHA-256 state fingerprint. */
  fingerprint: string;
  /** Dynamic-token-normalized route path. */
  canonicalRoute: string;
  /** Raw browser URL observed when this state was first discovered. */
  url: string;
  /** Document `<title>` captured on arrival. */
  title: string;
  /** Authenticated actor role (`EXEC_LEADER`, `PROJ_MGR`, `EXPLORER`, etc.). */
  actorRole: string;
  /** First persona that reached this state. */
  discoveredByPersona: ExplorationPersona;
  /** Shortest graph distance from an entry URL. */
  depth: number;
  /** Count of visible interactive controls present on the state. */
  controlCount: number;
  /** Optional screenshot URI persisted in `EvidenceStore`. */
  screenshotPath?: string;
  /** Optional Prisma `Evidence.id` for the screenshot artifact. */
  evidenceId?: string;
  /** Total visits across all personas (used to detect loops/hotspots). */
  visitedCount: number;
}

/**
 * Directed transition edge connecting two explored UI states via a route jump
 * (`navigate`) or safe interactive SPA control interaction (`click`).
 */
export interface ExploredTransitionEdge {
  /** SHA-256 fingerprint of the originating UI state. */
  fromFingerprint: string;
  /** SHA-256 fingerprint of the destination UI state reached after the action. */
  toFingerprint: string;
  /** Canonical transition kind (`navigate` for seed/link route jumps, `click` for interactive UI controls). */
  action: 'navigate' | 'click';
  /** Human-readable label of the clicked control or destination route target. */
  targetLabel: string;
  /** Canonical edge label consumed by Console Web ECharts graphs & CoverageCalculator. */
  actionLabel: string;
  /** Resilient Playwright selector (or synthetic `route:<path>` marker for direct navigations). */
  selector: string;
  /** `true` when the transition completed without throwing a navigation/click error. */
  success: boolean;
  /** Persona that executed this state transition. */
  persona: ExplorationPersona;
  /** Exploration action value score that prioritized this transition. */
  score: number;
}

/** Alias preserving the canonical domain name for exploration state transitions. */
export type ExplorationTransition = ExploredTransitionEdge;

/**
 * Pure builder creating a normalized `ExploredTransitionEdge` linking two
 * distinct explored UI state fingerprints.
 */
export function buildExplorationTransition(params: {
  fromFingerprint: string;
  toFingerprint: string;
  action: 'navigate' | 'click';
  targetLabel: string;
  selector?: string;
  destinationRoute?: string;
  success?: boolean;
  persona: ExplorationPersona;
  score: number;
}): ExploredTransitionEdge {
  const cleanLabel = params.targetLabel.trim() || params.destinationRoute || params.action;
  const normalizedSelector =
    params.selector && params.selector.trim().length > 0
      ? params.selector.trim()
      : params.destinationRoute
        ? `route:${params.destinationRoute}`
        : `action:${params.action}`;
  return {
    fromFingerprint: params.fromFingerprint,
    toFingerprint: params.toFingerprint,
    action: params.action,
    targetLabel: cleanLabel,
    actionLabel: cleanLabel,
    selector: normalizedSelector,
    success: params.success !== false,
    persona: params.persona,
    score: params.score,
  };
}

/**
 * Streaming telemetry event emitted throughout an autonomous exploration run.
 */
export interface ExplorationEvent {
  eventType:
    | 'EXPLORATION_STARTED'
    | 'STATE_DISCOVERED'
    | 'ACTION_TAKEN'
    | 'ANOMALY_DETECTED'
    | 'LLM_DECISION'
    | 'LLM_SEMANTIC_AUDIT'
    | 'EXPLORATION_COMPLETED';
  persona?: ExplorationPersona;
  message: string;
  payload?: Record<string, unknown>;
  timestamp: string;
}

/**
 * Options configuring an `AutonomousExplorationEngine.explore` session.
 */
export interface ExploreOptions {
  projectId: string;
  testRunId?: string;
  targetProfile?: TargetProfile;
  entryUrls?: string[];
  /** Explicit safe SPA routes to seed into the exploration frontier (e.g. `['/projectpilot/report']`). */
  seedRoutes?: string[];
  /** Explicitly retain H5-only seed routes even when targeting a PC Web endpoint. */
  includeH5Routes?: boolean;
  /** Automatically query Prisma `KnowledgeNode(nodeType='ROUTE')` for extra seed routes (default `true`). */
  autoSeedFromKnowledgeGraph?: boolean;
  /** Optional Prisma client override for querying Knowledge Graph routes. */
  prismaClient?: PrismaClient;
  personas?: readonly ExplorationPersona[];
  strategy?: ExplorationStrategy;
  maxSteps?: number;
  maxDurationMs?: number;
  beamWidth?: number;
  screenshotDir?: string;
  evidenceStore?: EvidenceStore;
  policyEngine?: PolicyEngine;
  headless?: boolean;
  actorRole?: string;
  extraHeaders?: Record<string, string>;
  /** Optional DI LLM client enabling `ECONOMICAL` action planning and `REASONING` semantic bug auditing. */
  llmClient?: ExplorationLlmClient;
  /** Optional confirmed business rules forwarded to the `REASONING` semantic auditor. */
  businessRulesContext?: ExplorationBusinessRuleContext[];
  /** Optional map of `actorRole -> permission expectation` used to catch RBAC menu/action leaks. */
  roleExpectations?: Record<string, string>;
  /** Maximum total LLM calls (`ECONOMICAL` + `REASONING`) allowed during this exploration session (default `14`). */
  maxLlmCalls?: number;
  onEvent?: (event: ExplorationEvent) => void | Promise<void>;
}

/**
 * Complete exploration summary persisted into `TestRun.summaryJson` for both
 * Console Web's ECharts State Transition Graph and CoverageCalculator feedback.
 */
export interface ExplorationSummary {
  projectId: string;
  testRunId?: string;
  strategy: ExplorationStrategy;
  personasUsed: ExplorationPersona[];
  stepsExecuted: number;
  uniqueStatesDiscovered: number;
  transitionsExplored: number;
  anomaliesDetected: number;
  durationMs: number;
  /** Safe non-parameterized SPA routes seeded into this exploration session. */
  seedRoutesUsed: string[];
  states: ExploredStateNode[];
  transitions: ExploredTransitionEdge[];
  anomalies: ExplorationAnomaly[];
  /** Aggregated LLM call counts, token consumption, cost, and model/tier breakdown. */
  llmUsage: ExplorationLlmUsageSummary;
  /** Chronological trace of LLM planning decisions and semantic page audit conclusions. */
  llmInsights: ExplorationLlmInsight[];
}

/**
 * Priority-queue frontier action supporting both direct URL/route navigation
 * (`goto`) and in-page safe SPA control clicks (`click`).
 */
interface FrontierItem {
  actionKind: 'goto' | 'click';
  url: string;
  sourceUrl?: string;
  fromFingerprint?: string;
  actionLabel: string;
  selector: string;
  depth: number;
  score: number;
  persona: ExplorationPersona;
}

/** Persona-specific viewport, risk bias, and semantic affinity rules. */
interface PersonaConfig {
  viewport: { width: number; height: number };
  riskBias: number;
  noveltyBias: number;
  keywords: RegExp;
}

/**
 * Behavioral profiles for all 8 Autonomous Exploration Personas (§3.4).
 * Each persona tunes viewport geometry, risk vs novelty bias, and domain
 * keyword affinity so multi-persona runs complement rather than duplicate effort.
 */
const PERSONA_PROFILES: Record<ExplorationPersona, PersonaConfig> = {
  // Desktop first-time user prioritizing overview/dashboard onboarding flows
  FIRST_TIME_USER: {
    viewport: { width: 1440, height: 900 },
    riskBias: 0.4,
    noveltyBias: 1.0,
    keywords: /home|dashboard|guide|overview|report|概览|首页|驾驶舱|经营总览/i,
  },
  // Experienced operator exploring detailed reports, filters, and ledger views
  POWER_USER: {
    viewport: { width: 1440, height: 900 },
    riskBias: 0.7,
    noveltyBias: 0.85,
    keywords: /filter|batch|report|portfolio|contract|personnel|明细|报表|筛选|台账|项目/i,
  },
  // Fast-clicking user stressing tab switches, search queries, and rapid transitions
  IMPATIENT_USER: {
    viewport: { width: 1440, height: 900 },
    riskBias: 0.65,
    noveltyBias: 0.75,
    keywords: /search|query|refresh|tab|switch|查询|刷新|切换|看板/i,
  },
  // Exploratory resilience persona probing modals, drawers, and cancel/close paths
  CHAOS_MONKEY: {
    viewport: { width: 1280, height: 800 },
    riskBias: 0.85,
    noveltyBias: 0.9,
    keywords: /cancel|close|modal|drawer|tab|panel|取消|抽屉|弹窗/i,
  },
  // High-risk RBAC persona targeting role, permission, rate, and dispute views
  SECURITY_TESTER: {
    viewport: { width: 1440, height: 900 },
    riskBias: 1.0,
    noveltyBias: 0.8,
    keywords: /role|permission|admin|user|setting|auth|dispute|rate|权限|角色|管理|系统|异议/i,
  },
  // Multi-tenant isolation persona probing company, department, and personnel tables
  TENANT_BOUNDARY_PROBE: {
    viewport: { width: 1440, height: 900 },
    riskBias: 1.0,
    noveltyBias: 0.85,
    keywords: /company|tenant|dept|department|org|team|personnel|公司|部门|组织|人员/i,
  },
  // Multi-tab operator targeting schedules, reminders, and shared cost pools
  CONCURRENT_OPERATOR: {
    viewport: { width: 1440, height: 900 },
    riskBias: 0.85,
    noveltyBias: 0.7,
    keywords: /plan|reminder|approve|ledger|pool|计划|提醒|台账|公共项目/i,
  },
  // Mobile 390x844 viewport persona tailored to H5 Vant tabbars and compact lists
  MOBILE_DEGRADED_USER: {
    viewport: { width: 390, height: 844 },
    riskBias: 0.55,
    noveltyBias: 0.8,
    keywords: /menu|nav|tab|list|detail|overview|ledger|push|mine|菜单|详情|总览|我的/i,
  },
};

/**
 * Selects the next frontier item according to the configured search strategy
 * (`BFS`, `DFS`, `BEAM_SEARCH`, `COVERAGE_GUIDED`, or `RISK_GUIDED`).
 */
function selectNextFrontierItem(
  frontier: FrontierItem[],
  strategy: ExplorationStrategy,
  beamWidth: number
): FrontierItem | undefined {
  if (frontier.length === 0) return undefined;
  switch (strategy) {
    case 'BFS':
      return frontier.shift();
    case 'DFS':
      return frontier.pop();
    case 'BEAM_SEARCH': {
      frontier.sort((a, b) => b.score - a.score);
      if (frontier.length > beamWidth * 3) {
        frontier.length = beamWidth * 3;
      }
      return frontier.shift();
    }
    case 'COVERAGE_GUIDED':
    case 'RISK_GUIDED':
    default: {
      let bestIdx = 0;
      for (let i = 1; i < frontier.length; i += 1) {
        if (frontier[i].score > frontier[bestIdx].score) {
          bestIdx = i;
        }
      }
      return frontier.splice(bestIdx, 1)[0];
    }
  }
}

/**
 * Selects a matching authenticated `TargetActor` for a given exploration
 * persona while avoiding duplicate actor assignments so ALL active profile
 * actors (e.g., `EXEC_LEADER`, `PROJ_MGR`, `SYS_ADMIN`) are balanced across
 * multi-persona sessions.
 */
function pickActorForPersona(
  persona: ExplorationPersona,
  personaIdx: number,
  targetProfile?: TargetProfile,
  usedActorIds?: Set<string>
): TargetActor | undefined {
  const authActors = (targetProfile?.actors ?? []).filter(
    (a) => a.authStrategy && a.authStrategy.type !== 'none'
  );
  if (authActors.length === 0) return undefined;

  // Prefer actors not yet assigned to an earlier persona so no RBAC role is starved.
  const unassigned = usedActorIds
    ? authActors.filter((a) => !usedActorIds.has(a.id))
    : authActors;
  const pool = unassigned.length > 0 ? unassigned : authActors;

  let chosen: TargetActor | undefined;
  if (persona === 'SECURITY_TESTER' || persona === 'TENANT_BOUNDARY_PROBE') {
    // Match low-privilege / project-scoped roles first to test RBAC & tenant boundaries.
    chosen = pool.find((a) => /proj_mgr|employee|member|pm/i.test(`${a.role} ${a.id}`));
  } else if (persona === 'POWER_USER') {
    // Match administrative or power-operator roles when unassigned to cover admin menus.
    chosen = pool.find((a) => /sys_admin|admin|operator|finance/i.test(`${a.role} ${a.id}`));
  } else if (persona === 'FIRST_TIME_USER') {
    // Match executive / read-only viewer roles first for onboarding & read-only checks.
    chosen = pool.find((a) => /exec_leader|leader|viewer|read/i.test(`${a.role} ${a.id}`));
  }

  const selected = chosen ?? pool[personaIdx % pool.length];
  usedActorIds?.add(selected.id);
  return selected;
}

/**
 * Creates a fresh zero-initialized {@link ExplorationLlmUsageSummary} envelope.
 */
function createEmptyLlmUsageSummary(enabled: boolean): ExplorationLlmUsageSummary {
  return {
    enabled,
    calls: 0,
    remoteCalls: 0,
    fallbackCalls: 0,
    promptTokens: 0,
    completionTokens: 0,
    totalTokens: 0,
    estimatedCostUsd: 0,
    byModel: {},
    byTier: {},
  };
}

/**
 * Accumulates a single {@link ExplorationLlmResponse} into the session's
 * {@link ExplorationLlmUsageSummary} counters, rounding USD spend to 6 decimals.
 */
function recordLlmUsageResponse(
  summary: ExplorationLlmUsageSummary,
  resp: ExplorationLlmResponse<unknown>
): void {
  const promptTokens = Math.max(0, resp.usage?.promptTokens ?? 0);
  const completionTokens = Math.max(0, resp.usage?.completionTokens ?? 0);
  const totalTokens = Math.max(
    promptTokens + completionTokens,
    resp.usage?.totalTokens ?? 0
  );
  const costUsd = Math.max(0, resp.usage?.estimatedCostUsd ?? 0);
  const isFallback = Boolean(resp.fallbackUsed) || resp.provider === 'local-heuristic';

  summary.calls += 1;
  if (isFallback) {
    summary.fallbackCalls += 1;
  } else {
    summary.remoteCalls += 1;
  }
  summary.promptTokens += promptTokens;
  summary.completionTokens += completionTokens;
  summary.totalTokens += totalTokens;
  summary.estimatedCostUsd = Number((summary.estimatedCostUsd + costUsd).toFixed(6));

  const modelKey = resp.model || 'unknown';
  const modelEntry = summary.byModel[modelKey] ?? { calls: 0, totalTokens: 0 };
  modelEntry.calls += 1;
  modelEntry.totalTokens += totalTokens;
  summary.byModel[modelKey] = modelEntry;

  const tierKey = resp.tier || 'ECONOMICAL';
  const tierEntry = summary.byTier[tierKey] ?? { calls: 0, totalTokens: 0 };
  tierEntry.calls += 1;
  tierEntry.totalTokens += totalTokens;
  summary.byTier[tierKey] = tierEntry;
}

/**
 * Looks up the permission expectation string for `actorRole` (exact or case-insensitive).
 */
function resolveRoleExpectation(
  actorRole: string,
  roleExpectations?: Record<string, string>
): string | undefined {
  if (!roleExpectations) return undefined;
  if (roleExpectations[actorRole]) return roleExpectations[actorRole];
  const upper = actorRole.trim().toUpperCase();
  for (const [key, value] of Object.entries(roleExpectations)) {
    if (key.trim().toUpperCase() === upper) {
      return value;
    }
  }
  return undefined;
}

/**
 * Ranks and selects up to `limit` most relevant confirmed business rules for
 * the current `(actorRole, canonicalRoute)` page so semantic audit prompts stay
 * focused and token-efficient.
 */
function selectRelevantBusinessRules(
  rules: readonly ExplorationBusinessRuleContext[] | undefined,
  actorRole: string,
  canonicalRoute: string,
  limit = 12
): ExplorationBusinessRuleContext[] {
  if (!rules || rules.length === 0) return [];
  const routeTokens = canonicalRoute
    .toLowerCase()
    .split(/[^a-z0-9\u4e00-\u9fa5]+/)
    .filter((tok) => tok.length >= 2);
  const roleUpper = actorRole.toUpperCase();

  return [...rules]
    .map((rule) => {
      const hay = `${rule.code} ${rule.name} ${rule.description ?? ''}`.toLowerCase();
      let weight = 0;
      if ((rule.trustLevel ?? '').toUpperCase() === 'CONFIRMED') weight += 3;
      if (hay.includes(roleUpper.toLowerCase())) weight += 4;
      if (/rbac|权限|角色|越权|只读|管理员|单价|脱敏|隔离|菜单/.test(hay)) weight += 2;
      for (const tok of routeTokens) {
        if (hay.includes(tok)) weight += 2;
      }
      return { rule, weight };
    })
    .sort((a, b) => b.weight - a.weight)
    .slice(0, limit)
    .map((entry) => entry.rule);
}

/** Allowed semantic anomaly kinds produced by the `REASONING` bug auditor. */
const ALLOWED_SEMANTIC_ANOMALY_KINDS = new Set<ExplorationAnomaly['kind']>([
  'RBAC_VIOLATION',
  'BUSINESS_RULE_VIOLATION',
  'ROUTE_NOT_FOUND',
  'HTTP_4XX_ERROR',
  'LLM_SEMANTIC_DEFECT',
]);

/** Allowed severity tiers accepted from LLM semantic audit findings. */
const ALLOWED_ANOMALY_SEVERITIES = new Set<ExplorationAnomaly['severity']>([
  'CRITICAL',
  'HIGH',
  'MEDIUM',
]);

/** Structured JSON payload expected from `ECONOMICAL` action planning. */
interface LlmActionPlanPayload {
  selectedIndices?: unknown[];
  reason?: string;
  summary?: string;
}

/** Individual finding entry expected inside `REASONING` semantic audit output. */
interface LlmSemanticFindingRaw {
  kind?: string;
  severity?: string;
  title?: string;
  evidence?: string;
  remediation?: string;
  ruleCode?: string;
  confidence?: number;
}

/** Structured JSON payload expected from `REASONING` semantic page auditing. */
interface LlmSemanticAuditPayload {
  summary?: string;
  findings?: LlmSemanticFindingRaw[];
}

/**
 * Extracts the top-level SPA route prefix (e.g. `/projectpilot/`) from a raw
 * landing URL (supporting both hash `#/projectpilot/report` and history routing)
 * so seed routes belonging to the active web app are prioritized over sibling apps.
 */
function extractTopLevelRoutePrefix(rawUrl: string): string | undefined {
  try {
    const parsed = new URL(rawUrl);
    const routePath = parsed.hash && parsed.hash.startsWith('#/')
      ? parsed.hash.slice(1)
      : parsed.pathname;
    const firstSeg = routePath.split('/').filter(Boolean)[0];
    return firstSeg ? `/${firstSeg.toLowerCase()}/` : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Converts a relative SPA route into a full navigable URL matching the entry
 * site's routing mode (hash routing `/#/route` vs history routing `/route`).
 */
function buildRouteUrl(
  baseUrl: string,
  route: string,
  useHashRouting: boolean
): string {
  if (/^https?:\/\//i.test(route)) return route;
  const origin = new URL(baseUrl).origin;
  const cleanRoute = route.replace(/^\/?#/, '');
  const withSlash = cleanRoute.startsWith('/') ? cleanRoute : `/${cleanRoute}`;
  return useHashRouting ? `${origin}/#${withSlash}` : `${origin}${withSlash}`;
}

/**
 * Autonomous multi-persona browser exploration engine capable of authenticating
 * against real Vue/Element-Plus/Vant SPAs, seeding routes from the Knowledge
 * Graph, safely clicking sidebar menus and tabs without triggering destructive
 * mutations, and recording full state-transition evidence into `EvidenceStore`.
 */
export class AutonomousExplorationEngine {
  private readonly policyEngine: PolicyEngine;
  private readonly db: PrismaClient;

  constructor(options: { policyEngine?: PolicyEngine; prismaClient?: PrismaClient } = {}) {
    this.policyEngine = options.policyEngine ?? new PolicyEngine();
    this.db = options.prismaClient ?? prisma;
  }

  /**
   * Authenticates a fresh Playwright `BrowserContext` + `Page` using the target
   * actor's strategy. Performs BOTH API cookie bootstrap (when configured) and
   * real SPA UI login so HttpOnly cookies AND Vue `localStorage` (`user_info`,
   * `company_id`, `team_id`, `menus`, `permission`) are hydrated identically
   * to a real user session.
   */
  private async authenticateBrowserContext(params: {
    browserCtx: BrowserContext;
    page: Page;
    actor: TargetActor;
    entryUrl: string;
    targetProfile?: TargetProfile;
  }): Promise<{ authenticated: boolean; landingUrl: string }> {
    const { browserCtx, page, actor, entryUrl, targetProfile } = params;
    const strategy = actor.authStrategy;
    const webOrigin = new URL(entryUrl).origin;
    let cookieBootstrapped = false;

    // Step A: Headless API cookie bootstrap (finops-aes-sms or generic cookie auth)
    if (strategy && strategy.type === 'finops-aes-sms') {
      try {
        const phone =
          strategy.phone || String(actor.credentials?.phone ?? actor.credentials?.username ?? '');
        const code =
          strategy.fixedSmsCode ||
          String(actor.credentials?.smsCode ?? actor.credentials?.code ?? '123456');
        const aesKey = strategy.aesKey || DEFAULT_FINOPS_AES_KEY;
        const apiBase =
          targetProfile?.endpoints.find((e) => e.kind === 'api')?.baseUrl ??
          targetProfile?.environments[0]?.apiBaseUrl ??
          webOrigin;
        const loginUrl = /^https?:\/\//i.test(strategy.loginUrl)
          ? strategy.loginUrl
          : `${apiBase.replace(/\/$/, '')}/${strategy.loginUrl.replace(/^\//, '')}`;

        if (phone) {
          const resp = await fetch(loginUrl, {
            method: 'POST',
            headers: {
              'content-type': 'application/json',
              'x-web-platform': 'pc-emp',
              ...(strategy.extraHeaders ?? {}),
            },
            body: JSON.stringify({
              ...(strategy.extraBody ?? {}),
              phone: encryptFinopsAesEcbNative(phone, aesKey),
              code: encryptFinopsAesEcbNative(code, aesKey),
            }),
          });
          if (resp.ok) {
            const setCookies =
              typeof resp.headers.getSetCookie === 'function'
                ? resp.headers.getSetCookie()
                : resp.headers.get('set-cookie')
                  ? [resp.headers.get('set-cookie')!]
                  : [];
            const pwCookies = parseSetCookiesForPlaywright(setCookies, webOrigin);
            if (pwCookies.length > 0) {
              await browserCtx.addCookies(pwCookies);
              cookieBootstrapped = true;
            }
          }
        }
      } catch {
        // Proceed to UI login fallback below
      }
    } else if (strategy && strategy.type === 'cookie') {
      try {
        const apiBase =
          targetProfile?.endpoints.find((e) => e.kind === 'api')?.baseUrl ?? webOrigin;
        const loginUrl = /^https?:\/\//i.test(strategy.loginUrl)
          ? strategy.loginUrl
          : `${apiBase.replace(/\/$/, '')}/${strategy.loginUrl.replace(/^\//, '')}`;
        const resp = await fetch(loginUrl, {
          method: strategy.method ?? 'POST',
          headers: { 'content-type': 'application/json', ...(strategy.headers ?? {}) },
          body: strategy.bodyTemplate ? JSON.stringify(strategy.bodyTemplate) : undefined,
        });
        if (resp.ok) {
          const setCookies =
            typeof resp.headers.getSetCookie === 'function'
              ? resp.headers.getSetCookie()
              : resp.headers.get('set-cookie')
                ? [resp.headers.get('set-cookie')!]
                : [];
          const pwCookies = parseSetCookiesForPlaywright(setCookies, webOrigin);
          if (pwCookies.length > 0) {
            await browserCtx.addCookies(pwCookies);
            cookieBootstrapped = true;
          }
        }
      } catch {
        // Proceed to UI login fallback below
      }
    }

    // Step B: Clean Playwright UI login so SPA localStorage (menus, permissions, user_info) hydrates
    try {
      const webEp = targetProfile?.endpoints.find((e) => e.kind === 'web');
      const loginProbeUrl =
        webEp?.healthPath && /login/i.test(webEp.healthPath)
          ? `${webOrigin}${webEp.healthPath.startsWith('/') ? '' : '/'}${webEp.healthPath}`
          : entryUrl;

      await page.goto(loginProbeUrl, {
        waitUntil: 'domcontentloaded',
        timeout: 12_000,
      });
      await page.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => undefined);
      await page.waitForTimeout(250);

      const currentUrl = page.url();
      const phone =
        (strategy && 'phone' in strategy && strategy.phone) ||
        String(actor.credentials?.phone ?? actor.credentials?.username ?? '');
      const code =
        (strategy && 'fixedSmsCode' in strategy && strategy.fixedSmsCode) ||
        String(
          actor.credentials?.smsCode ??
            actor.credentials?.code ??
            actor.credentials?.password ??
            '123456'
        );

      // Check whether the current view renders a login form (Element-Plus PC or Vant H5)
      const phoneInput = page
        .locator(
          'input[placeholder*="手机号"], input[name="phone"], input[name="username"], input[type="tel"]'
        )
        .first();
      const isLoginFormVisible = await phoneInput
        .isVisible({ timeout: 2_500 })
        .catch(() => false);

      if (isLoginFormVisible && phone) {
        await phoneInput.fill(phone, { timeout: 5_000 });
        const codeInput = page
          .locator(
            'input[placeholder*="验证码"], input[name="code"], input[name="password"], input[type="password"]'
          )
          .first();
        if (await codeInput.isVisible({ timeout: 2_000 }).catch(() => false)) {
          await codeInput.fill(code, { timeout: 5_000 });
        }

        // Tick agreement checkbox if required by PC Web (Element-Plus) or H5 (Vant)
        const elCheckbox = page.locator('.el-checkbox:not(.is-checked)').first();
        if (await elCheckbox.isVisible({ timeout: 800 }).catch(() => false)) {
          await elCheckbox.click({ timeout: 3_000 }).catch(() => undefined);
        } else {
          const vanCheckbox = page.locator('.van-checkbox__icon').first();
          if (await vanCheckbox.isVisible({ timeout: 800 }).catch(() => false)) {
            await vanCheckbox.click({ timeout: 3_000 }).catch(() => undefined);
          }
        }

        const submitBtn = page
          .locator(
            'button.login-submit, button[type="submit"], button:has-text("登录"), button:has-text("Login")'
          )
          .first();
        if (await submitBtn.isVisible({ timeout: 2_000 }).catch(() => false)) {
          await submitBtn.click({ timeout: 5_000 });
          // Wait for router transition out of login view or navigation shell mount.
          // Passed as a string expression so Node-only tsconfig compiles without DOM lib.
          await page
            .waitForFunction(
              `!/\\/login(?:-sms)?\\b/i.test(window.location.href) || Boolean(document.querySelector('.el-menu, .van-tabbar, main'))`,
              undefined,
              { timeout: 8_000 }
            )
            .catch(() => undefined);
          await page.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => undefined);
          await page.waitForTimeout(300);
          return {
            authenticated: !/\/login(?:-sms)?\b/i.test(page.url()) || cookieBootstrapped,
            landingUrl: page.url(),
          };
        }
      }

      return {
        authenticated: cookieBootstrapped || !/\/login(?:-sms)?\b/i.test(currentUrl),
        landingUrl: page.url(),
      };
    } catch {
      return {
        authenticated: cookieBootstrapped,
        landingUrl: entryUrl,
      };
    }
  }

  /**
   * Queries safe, non-parameterized `ROUTE` nodes from Prisma `KnowledgeNode`
   * to seed the exploration frontier alongside caller-supplied `seedRoutes`,
   * applying endpoint-aware filtering (excluding H5-only routes on PC Web runs).
   */
  private async discoverSeedRoutes(
    options: ExploreOptions,
    baseUrl?: string
  ): Promise<string[]> {
    const rawRoutes: string[] = [...(options.seedRoutes ?? [])];

    if (options.autoSeedFromKnowledgeGraph !== false) {
      const dbClient = options.prismaClient ?? this.db;
      try {
        const routeNodes = await dbClient.knowledgeNode.findMany({
          where: {
            projectId: options.projectId,
            nodeType: 'ROUTE',
          },
          take: 100,
        });
        for (const node of routeNodes) {
          const props = (node.propertiesJson ?? {}) as Record<string, unknown>;
          const candidate =
            typeof props.path === 'string'
              ? props.path
              : typeof props.route === 'string'
                ? props.route
                : node.key;
          if (candidate) rawRoutes.push(candidate);
        }
      } catch {
        // Offline / unit-test fallback: proceed with explicit seedRoutes only
      }
    }

    return filterSafeSeedRoutes(rawRoutes, {
      baseUrl,
      includeH5Routes: options.includeH5Routes,
    });
  }

  /**
   * Safely expands collapsed Element-Plus sidebar submenus (`.el-sub-menu:not(.is-opened)`)
   * before extracting DOM controls so nested navigation items become visible.
   */
  private async expandCollapsedSubmenus(page: Page): Promise<void> {
    try {
      const headers = page.locator('.el-sub-menu:not(.is-opened) > .el-sub-menu__title');
      const count = Math.min(await headers.count(), 8);
      for (let i = 0; i < count; i += 1) {
        const header = headers.nth(i);
        const label = ((await header.innerText().catch(() => '')) || '').trim();
        if (isDestructiveControl(label)) continue;
        if (await header.isVisible().catch(() => false)) {
          await header.click({ timeout: 2_000 }).catch(() => undefined);
        }
      }
      if (count > 0) {
        await page.waitForTimeout(200);
      }
    } catch {
      // Best-effort submenu expansion; ignore on non-Element-Plus pages
    }
  }

  /**
   * Inspects the currently rendered page DOM to collect interactive controls
   * (links, buttons, Element-Plus menu items/tabs, Vant tabbar items), visible
   * navigation menus, page headings, normalized text excerpt, 404/access-denied
   * signals, active modals, table/form data shapes, and runtime error indicators.
   */
  private async inspectPageDom(
    page: Page,
    actorRole: string
  ): Promise<{
    snapshot: PageStateSnapshot;
    controls: InteractiveControlDescriptor[];
    visibleMenuItems: string[];
    headings: string[];
    pageTextExcerpt: string;
    isNotFoundPage: boolean;
    bodyTextLength: number;
    hasNanOrUndefined: boolean;
    hasErrorOverlay: boolean;
    title: string;
  }> {
    // Expand collapsed Element-Plus navigation groups first so nested routes are visible
    await this.expandCollapsedSubmenus(page);

    const domData = (await page.evaluate(`(() => {
      const clickable = Array.from(
        document.querySelectorAll(
          'a[href], button, [role="button"], [role="menuitem"], [role="tab"], input[type="submit"], .el-menu-item, .el-sub-menu__title, .el-tabs__item, .van-tabbar-item, .van-tab'
        )
      ).slice(0, 100);

      const escapeQuote = (s) => s.replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '\\\\"');

      const controls = clickable
        .map((el, idx) => {
          const rect = el.getBoundingClientRect();
          if (rect.width === 0 && rect.height === 0) return null;
          const label = (
            el.innerText ||
            el.getAttribute('aria-label') ||
            el.getAttribute('title') ||
            el.placeholder ||
            ''
          )
            .replace(/\\s+/g, ' ')
            .trim()
            .slice(0, 60);
          const tag = el.tagName.toLowerCase();
          const role = el.getAttribute('role') || undefined;
          const className = typeof el.className === 'string' ? el.className : '';
          const href = tag === 'a' ? el.href : undefined;
          const testId = el.getAttribute('data-testid');
          const id = el.id;

          let controlType = el.getAttribute('type') || undefined;
          if (el.classList.contains('el-menu-item')) controlType = 'el-menu-item';
          else if (el.classList.contains('el-sub-menu__title')) controlType = 'el-sub-menu__title';
          else if (el.classList.contains('el-tabs__item')) controlType = 'el-tabs__item';
          else if (el.classList.contains('van-tabbar-item')) controlType = 'van-tabbar-item';
          else if (el.classList.contains('van-tab')) controlType = 'van-tab';

          // Build resilient Playwright selectors favoring test-id, id, text-qualified SPA classes, or href
          let selector;
          if (testId) {
            selector = '[data-testid="' + escapeQuote(testId) + '"]';
          } else if (id) {
            selector = '#' + id;
          } else if (controlType && label && (
            controlType === 'el-menu-item' ||
            controlType === 'el-tabs__item' ||
            controlType === 'van-tabbar-item' ||
            controlType === 'van-tab'
          )) {
            selector = '.' + controlType + ':has-text("' + escapeQuote(label) + '")';
          } else if (role === 'tab' && label) {
            selector = '[role="tab"]:has-text("' + escapeQuote(label) + '")';
          } else if (href && el.getAttribute('href')) {
            selector = 'a[href="' + escapeQuote(el.getAttribute('href')) + '"]';
          } else if (label && (tag === 'button' || role === 'button' || role === 'menuitem')) {
            selector = tag + ':has-text("' + escapeQuote(label) + '")';
          } else {
            selector = tag + ':nth-of-type(' + (idx + 1) + ')';
          }

          return {
            tag,
            role,
            label,
            selector,
            href,
            controlType,
            className: className.slice(0, 120),
          };
        })
        .filter((x) => x !== null);

      // Extract visible navigation menu items across Element-Plus, Vant, and semantic nav bars.
      const visibleMenuItems = Array.from(
        new Set(
          Array.from(
            document.querySelectorAll(
              '.el-menu-item, .el-sub-menu__title, .van-tabbar-item, nav a, [role="menuitem"]'
            )
          )
            .filter((el) => {
              const r = el.getBoundingClientRect();
              return r.width > 0 || r.height > 0;
            })
            .map((el) => (el.innerText || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim())
            .filter((txt) => txt.length > 0 && txt.length <= 60)
        )
      ).slice(0, 40);

      // Extract visible section headings and breadcrumbs to ground LLM semantic page audits.
      const headings = Array.from(
        new Set(
          Array.from(
            document.querySelectorAll('h1, h2, h3, .el-breadcrumb, .page-title')
          )
            .filter((el) => {
              const r = el.getBoundingClientRect();
              return r.width > 0 || r.height > 0;
            })
            .map((el) => (el.innerText || '').replace(/\\s+/g, ' ').trim())
            .filter((txt) => txt.length > 0 && txt.length <= 120)
        )
      ).slice(0, 15);

      const modals = Array.from(
        document.querySelectorAll(
          '[role="dialog"], .el-dialog__title, .el-drawer__title, .modal-title'
        )
      )
        .map((el) => (el.innerText || '').trim())
        .filter(Boolean);

      const tableHeaders = Array.from(
        document.querySelectorAll('table th, .el-table__header th')
      )
        .map((th) => (th.innerText || '').trim())
        .filter(Boolean)
        .slice(0, 20);

      const rowCount = document.querySelectorAll(
        'table tbody tr, .el-table__body tr'
      ).length;
      const rowBucket = rowCount === 0 ? 'empty' : rowCount === 1 ? 'single' : 'list';

      const formFields = Array.from(
        document.querySelectorAll('input[name], select[name], textarea[name]')
      )
        .map((f) => f.getAttribute('name') || '')
        .filter(Boolean)
        .slice(0, 20);

      const bodyText = (document.body && document.body.innerText ? document.body.innerText : '').trim();
      const normalizedBodyText = bodyText.replace(/\\s+/g, ' ').trim();
      const pageTextExcerpt = normalizedBodyText.slice(0, 1000);
      const hasNanOrUndefined = /\\b(NaN|Infinity|undefined)\\b/.test(bodyText);
      const hasErrorOverlay =
        /500 Internal Server Error|Unhandled Runtime Error|TypeError:|Cannot read properties of/i.test(
          bodyText
        );

      // Detect genuine 404 / Not Found / Access Denied screens while avoiding false positives
      // from numeric table IDs like "404" embedded inside long business tables.
      const notFoundStrictRe = /页面不存在|找不到页面|404\\s*(?:Not Found|错误|页面)|Not Found|无权访问|Access Denied/i;
      const notFoundHeaderRe = /页面不存在|\\b404\\b|Not Found|无权访问|Access Denied/i;
      const isNotFoundPage =
        notFoundHeaderRe.test(document.title || '') ||
        headings.some((h) => notFoundHeaderRe.test(h)) ||
        notFoundStrictRe.test(normalizedBodyText.slice(0, 600)) ||
        (normalizedBodyText.length > 0 && normalizedBodyText.length < 300 && /\\b404\\b/.test(normalizedBodyText));

      return {
        controls,
        visibleMenuItems,
        headings,
        pageTextExcerpt,
        isNotFoundPage,
        modals,
        tableHeaders,
        rowBucket,
        formFields,
        bodyTextLength: bodyText.length,
        hasNanOrUndefined,
        hasErrorOverlay,
        title: document.title || '',
      };
    })()`)) as {
      controls: InteractiveControlDescriptor[];
      visibleMenuItems: string[];
      headings: string[];
      pageTextExcerpt: string;
      isNotFoundPage: boolean;
      modals: string[];
      tableHeaders: string[];
      rowBucket: 'empty' | 'single' | 'list';
      formFields: string[];
      bodyTextLength: number;
      hasNanOrUndefined: boolean;
      hasErrorOverlay: boolean;
      title: string;
    };

    const snapshot: PageStateSnapshot = {
      route: page.url(),
      actorRole,
      controls: domData.controls,
      modals: domData.modals,
      keyDataShape: {
        tableHeaders: domData.tableHeaders,
        rowBucket: domData.rowBucket,
        formFields: domData.formFields,
      },
    };

    return {
      snapshot,
      controls: domData.controls,
      visibleMenuItems: domData.visibleMenuItems,
      headings: domData.headings,
      pageTextExcerpt: domData.pageTextExcerpt,
      isNotFoundPage: domData.isNotFoundPage,
      bodyTextLength: domData.bodyTextLength,
      hasNanOrUndefined: domData.hasNanOrUndefined,
      hasErrorOverlay: domData.hasErrorOverlay,
      title: domData.title,
    };
  }

  /**
   * Executes a multi-persona autonomous exploration session across the target
   * web application:
   * - Authenticates each persona automatically against `targetProfile.actors`
   *   (API cookie bootstrap + real SPA UI login).
   * - Seeds safe non-parameterized routes from `seedRoutes` and Prisma
   *   `KnowledgeNode(nodeType='ROUTE')`.
   * - Explores both route jumps and safe interactive SPA controls
   *   (`.el-menu-item`, `[role="tab"]`, `.el-tabs__item`, `.van-tabbar-item`)
   *   while strictly skipping destructive controls.
   * - Captures a screenshot for every unique discovered state into
   *   `EvidenceStore` (`<qaqRoot>/.artifacts/evidences`) and records full
   *   `states`, `transitions`, and `anomalies`.
   */
  async explore(options: ExploreOptions): Promise<ExplorationSummary> {
    const startedAt = Date.now();
    const strategy: ExplorationStrategy = options.strategy ?? 'RISK_GUIDED';
    const maxSteps = options.maxSteps ?? 20;
    const maxDurationMs = options.maxDurationMs ?? 60_000;
    const beamWidth = options.beamWidth ?? 4;
    const personasUsed: ExplorationPersona[] =
      options.personas && options.personas.length > 0
        ? [...options.personas]
        : ['FIRST_TIME_USER', 'SECURITY_TESTER'];
    const defaultActorRole = options.actorRole ?? 'EXPLORER';

    const entryUrls: string[] = [];
    if (options.entryUrls && options.entryUrls.length > 0) {
      entryUrls.push(...options.entryUrls);
    } else if (options.targetProfile) {
      const webEp = options.targetProfile.endpoints.find((e) => e.kind === 'web');
      if (webEp?.baseUrl) entryUrls.push(webEp.baseUrl);
      else if (options.targetProfile.environments[0]?.baseUrl) {
        entryUrls.push(options.targetProfile.environments[0].baseUrl);
      }
    }

    const emit = async (
      eventType: ExplorationEvent['eventType'],
      message: string,
      persona?: ExplorationPersona,
      payload?: Record<string, unknown>
    ) => {
      if (!options.onEvent) return;
      await options.onEvent({
        eventType,
        persona,
        message,
        payload,
        timestamp: new Date().toISOString(),
      });
    };

    await emit(
      'EXPLORATION_STARTED',
      `Starting autonomous exploration (${strategy}) with ${personasUsed.length} persona(s), maxSteps=${maxSteps}`,
      undefined,
      { strategy, personas: personasUsed, entryUrls }
    );

    // Shared cross-persona state coverage, LLM telemetry, and deduplication maps
    const visitedStates = new Map<string, ExploredStateNode>();
    const visitedActionKeys = new Set<string>();
    const transitions: ExploredTransitionEdge[] = [];
    const anomalies: ExplorationAnomaly[] = [];
    const recordedAnomalyKeys = new Set<string>();
    const auditedRoleRoutes = new Set<string>();
    const usedActorIds = new Set<string>();
    const llmUsage = createEmptyLlmUsageSummary(Boolean(options.llmClient));
    const llmInsights: ExplorationLlmInsight[] = [];
    const maxLlmCalls = Math.max(0, options.maxLlmCalls ?? 14);
    let llmCalls = 0;
    let stepsExecuted = 0;

    if (entryUrls.length === 0) {
      return {
        projectId: options.projectId,
        testRunId: options.testRunId,
        strategy,
        personasUsed,
        stepsExecuted: 0,
        uniqueStatesDiscovered: 0,
        transitionsExplored: 0,
        anomaliesDetected: 0,
        durationMs: Date.now() - startedAt,
        seedRoutesUsed: [],
        states: [],
        transitions: [],
        anomalies: [],
        llmUsage,
        llmInsights,
      };
    }

    // Use provided EvidenceStore, or default canonical store (`<qaqRoot>/.artifacts/evidences`) when bound to a run
    const evidenceStore =
      options.evidenceStore ??
      (options.testRunId ? new EvidenceStore() : undefined);

    const allowedHosts = options.targetProfile?.policies?.allowedHosts ?? [];
    const originHosts = new Set<string>();
    for (const u of entryUrls) {
      try {
        originHosts.add(new URL(u).hostname);
      } catch {
        // ignore invalid url
      }
    }

    // Discover safe Knowledge Graph & caller-supplied seed routes before opening browsers,
    // filtering H5-only mobile routes out when targeting a PC Web endpoint.
    const safeSeedRoutes = await this.discoverSeedRoutes(options, entryUrls[0]);
    // Backfill an empty mutable caller array so legacy callers persisting `seedRoutesUsed: seedRoutes`
    // alongside `...summary` also record the KG-discovered routes accurately.
    if (
      Array.isArray(options.seedRoutes) &&
      options.seedRoutes.length === 0 &&
      safeSeedRoutes.length > 0 &&
      !Object.isFrozen(options.seedRoutes)
    ) {
      try {
        options.seedRoutes.push(...safeSeedRoutes);
      } catch {
        // Ignore read-only caller arrays cleanly
      }
    }

    if (options.screenshotDir) {
      await fs.mkdir(options.screenshotDir, { recursive: true });
    }

    let browser: Browser | undefined;
    try {
      browser = await chromium.launch({ headless: options.headless ?? true });

      for (let personaIdx = 0; personaIdx < personasUsed.length; personaIdx += 1) {
        const persona = personasUsed[personaIdx];
        if (stepsExecuted >= maxSteps || Date.now() - startedAt >= maxDurationMs) {
          break;
        }
        // Dynamically balance remaining step & LLM budgets across all remaining personas
        // so early personas never starve later actors (e.g., SYS_ADMIN / PROJ_MGR).
        const remainingPersonas = Math.max(1, personasUsed.length - personaIdx);
        const remainingSteps = Math.max(0, maxSteps - stepsExecuted);
        const stepsPerPersona = Math.max(
          1,
          Math.ceil(remainingSteps / remainingPersonas)
        );
        const remainingLlmBudget = Math.max(0, maxLlmCalls - llmCalls);
        const personaLlmBudget =
          options.llmClient && remainingLlmBudget > 0
            ? Math.max(1, Math.ceil(remainingLlmBudget / remainingPersonas))
            : 0;
        const personaPlanningCap =
          personaLlmBudget > 1 ? Math.max(1, Math.floor(personaLlmBudget * 0.4)) : 0;
        let personaLlmCalls = 0;
        let personaPlanningCalls = 0;

        const pCfg = PERSONA_PROFILES[persona] ?? PERSONA_PROFILES.FIRST_TIME_USER;
        const selectedActor = pickActorForPersona(
          persona,
          personaIdx,
          options.targetProfile,
          usedActorIds
        );
        const actorRole = selectedActor?.role ?? defaultActorRole;

        const browserCtx = await browser.newContext({
          viewport: pCfg.viewport,
          extraHTTPHeaders: options.extraHeaders,
        });
        const page = await browserCtx.newPage();
        page.setDefaultTimeout(12_000);

        const consoleErrors: string[] = [];
        const pageErrors: string[] = [];
        const http5xx: Array<{ url: string; status: number }> = [];
        const http4xx: Array<{ url: string; status: number; method?: string }> = [];

        page.on('console', (msg) => {
          if (msg.type() === 'error') consoleErrors.push(msg.text());
        });
        page.on('pageerror', (err) => {
          pageErrors.push(err.message);
        });
        page.on('response', (res) => {
          const status = res.status();
          const resUrl = res.url();
          if (status >= 500) {
            http5xx.push({ url: resUrl, status });
          } else if (
            (status === 400 || status === 404 || status === 405 || status === 422) &&
            /\/(?:company-api|api)\//i.test(resUrl) &&
            !/\/(?:login|logout|sms|captcha|auth\/check|session\/check)\b/i.test(resUrl)
          ) {
            // Capture unexpected backend API 4xx contract/route errors while excluding login probes.
            http4xx.push({
              url: resUrl,
              status,
              method: res.request().method(),
            });
          }
        });

        // Authenticate automatically when TargetProfile supplies credentials/authStrategy
        let authenticatedLandingUrl = entryUrls[0];
        if (selectedActor) {
          const authRes = await this.authenticateBrowserContext({
            browserCtx,
            page,
            actor: selectedActor,
            entryUrl: entryUrls[0],
            targetProfile: options.targetProfile,
          });
          if (authRes.landingUrl) {
            authenticatedLandingUrl = authRes.landingUrl;
          }
        }

        // Detect whether the target SPA uses hash routing (`/#/route`) and extract
        // the authenticated landing route's top-level prefix (e.g. `/projectpilot/`)
        // so same-app routes rank ahead of sibling micro-frontend routes.
        const webEp = options.targetProfile?.endpoints.find((e) => e.kind === 'web');
        const usesHashRouting = Boolean(
          authenticatedLandingUrl.includes('#/') ||
            entryUrls.some((u) => u.includes('#/')) ||
            webEp?.healthPath?.includes('#/')
        );
        const landingPrefix = extractTopLevelRoutePrefix(authenticatedLandingUrl);

        const frontier: FrontierItem[] = [];
        const enqueuedUrls = new Set<string>();
        const pushGotoFrontier = (
          url: string,
          label: string,
          depth: number,
          optionsScore: {
            bonusRisk?: number;
            ruleCoverage?: number;
            costPenalty?: number;
          } = {}
        ) => {
          if (enqueuedUrls.has(url)) return;
          enqueuedUrls.add(url);
          frontier.push({
            actionKind: 'goto',
            url,
            actionLabel: label,
            selector: label.startsWith('route:') ? label : '',
            depth,
            score: scoreExplorationAction({
              novelty: pCfg.noveltyBias,
              businessRisk: Math.min(1, pCfg.riskBias + (optionsScore.bonusRisk ?? 0)),
              ruleCoverage: optionsScore.ruleCoverage ?? 0.78,
              diffRelevance: 0.45,
              defectRelevance: 0.4,
              costPenalty: optionsScore.costPenalty ?? 0,
            }),
            persona,
          });
        };

        // Seed entry URL(s) — prioritize post-login authenticated landing URL as root state (depth 0)
        pushGotoFrontier(authenticatedLandingUrl, 'authenticated-entry', 0, {
          bonusRisk: 0.35,
          ruleCoverage: 1.0,
        });
        for (const u of entryUrls) {
          if (!UNSAFE_OR_NON_NAVIGABLE_ROUTE_PATTERN.test(u)) {
            pushGotoFrontier(u, 'entry', 0, { bonusRisk: 0.05, ruleCoverage: 0.7 });
          }
        }

        // Seed Knowledge Graph / profile SPA routes, prioritizing routes sharing the active app's prefix
        for (const route of safeSeedRoutes) {
          const targetUrl = buildRouteUrl(entryUrls[0], route, usesHashRouting);
          const matchesPersona = pCfg.keywords.test(route);
          const matchesLandingApp = Boolean(
            landingPrefix && `${route.toLowerCase()}/`.startsWith(landingPrefix)
          );
          pushGotoFrontier(targetUrl, `route:${route}`, 1, {
            bonusRisk: (matchesPersona ? 0.15 : 0.05) + (matchesLandingApp ? 0.15 : 0),
            ruleCoverage: matchesLandingApp ? 0.85 : 0.6,
            costPenalty: matchesLandingApp ? 0.02 : 0.14,
          });
        }

        let personaSteps = 0;
        let currentFingerprint: string | undefined;
        const recordedTransitionKeys = new Set<string>();

        try {
          while (
            frontier.length > 0 &&
            personaSteps < stepsPerPersona &&
            stepsExecuted < maxSteps
          ) {
            this.policyEngine.assertBudgetWithinLimit(
              { durationMs: Date.now() - startedAt, steps: stepsExecuted },
              { maxDurationMs, maxSteps }
            );

            const item = selectNextFrontierItem(frontier, strategy, beamWidth);
            if (!item) break;

            // Host policy guard
            if (allowedHosts.length > 0) {
              try {
                this.policyEngine.assertAllowedHost(item.url, allowedHosts);
              } catch {
                continue;
              }
            }

            const errBase = consoleErrors.length;
            const pageErrBase = pageErrors.length;
            const http5xxBase = http5xx.length;
            const http4xxBase = http4xx.length;
            const previousFingerprint = currentFingerprint;

            try {
              if (item.actionKind === 'click' && item.selector) {
                // Re-enforce destructive-control guard immediately prior to clicking
                if (isDestructiveControl(item.actionLabel, item.selector, item.url)) {
                  continue;
                }
                if (item.sourceUrl && page.url() !== item.sourceUrl) {
                  await page.goto(item.sourceUrl, {
                    waitUntil: 'domcontentloaded',
                    timeout: 10_000,
                  });
                  await page.waitForLoadState('networkidle', { timeout: 2_000 }).catch(() => undefined);
                  await this.expandCollapsedSubmenus(page);
                }
                const loc = page.locator(item.selector).first();
                await loc.waitFor({ state: 'visible', timeout: 4_000 });
                await loc.click({ timeout: 4_000 });
                await page.waitForLoadState('networkidle', { timeout: 2_000 }).catch(() => undefined);
                await page.waitForTimeout(350);
              } else {
                await page.goto(item.url, {
                  waitUntil: 'domcontentloaded',
                  timeout: 12_000,
                });
                await page.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => undefined);
                await page.waitForTimeout(350);
              }
            } catch {
              continue;
            }

            stepsExecuted += 1;
            personaSteps += 1;
            visitedActionKeys.add(`href:${page.url()}`);
            if (item.actionKind === 'click') {
              visitedActionKeys.add(`click:${item.selector}|${item.actionLabel.toLowerCase()}`);
            }

            const inspected = await this.inspectPageDom(page, actorRole);
            const fp = computeStateFingerprint(inspected.snapshot);
            const isNewState = !visitedStates.has(fp.fingerprint);

            let screenshotPath: string | undefined;
            let evidenceId: string | undefined;

            if (isNewState) {
              try {
                const pngBuf = await page.screenshot({ fullPage: false });
                const filename = `explore_${persona.toLowerCase()}_${fp.fingerprint.slice(0, 10)}.png`;
                if (options.screenshotDir) {
                  screenshotPath = path.join(options.screenshotDir, filename);
                  await fs.writeFile(screenshotPath, pngBuf);
                }
                if (evidenceStore) {
                  const ev = await evidenceStore.saveArtifact({
                    projectId: options.projectId,
                    testRunId: options.testRunId,
                    kind: 'SCREENSHOT',
                    filename,
                    content: pngBuf,
                    mimeType: 'image/png',
                    summary: `[${persona}/${actorRole}] Explored state ${fp.canonicalRoute}`,
                    metadata: {
                      persona,
                      actorRole,
                      fingerprint: fp.fingerprint,
                      route: fp.canonicalRoute,
                    },
                  });
                  evidenceId = ev.id;
                  screenshotPath = ev.uri ?? screenshotPath;
                }
              } catch {
                // Best effort screenshot capture
              }

              visitedStates.set(fp.fingerprint, {
                fingerprint: fp.fingerprint,
                canonicalRoute: fp.canonicalRoute,
                url: page.url(),
                title: inspected.title,
                actorRole,
                discoveredByPersona: persona,
                depth: item.depth,
                controlCount: inspected.controls.length,
                screenshotPath,
                evidenceId,
                visitedCount: 1,
              });

              await emit(
                'STATE_DISCOVERED',
                `[${persona}/${actorRole}] Discovered new state ${fp.canonicalRoute} (${inspected.controls.length} controls)`,
                persona,
                {
                  fingerprint: fp.fingerprint,
                  route: fp.canonicalRoute,
                  actorRole,
                  evidenceId,
                }
              );
            } else {
              const existingNode = visitedStates.get(fp.fingerprint)!;
              existingNode.visitedCount += 1;
              screenshotPath = existingNode.screenshotPath;
              evidenceId = existingNode.evidenceId;
            }

            // Record directed transition edge for BOTH interactive clicks (`click`)
            // and seed-route / link navigations (`navigate`) whenever moving between
            // distinct states within this persona session.
            const sourceFingerprint = item.fromFingerprint ?? previousFingerprint;
            if (sourceFingerprint && sourceFingerprint !== fp.fingerprint) {
              const transitionAction: 'navigate' | 'click' =
                item.actionKind === 'click' ? 'click' : 'navigate';
              const targetLabel =
                item.actionLabel && item.actionLabel !== 'entry'
                  ? item.actionLabel
                  : `route:${fp.canonicalRoute}`;
              const edgeKey = `${sourceFingerprint}->${fp.fingerprint}|${transitionAction}|${targetLabel}`;
              if (!recordedTransitionKeys.has(edgeKey)) {
                recordedTransitionKeys.add(edgeKey);
                transitions.push(
                  buildExplorationTransition({
                    fromFingerprint: sourceFingerprint,
                    toFingerprint: fp.fingerprint,
                    action: transitionAction,
                    targetLabel,
                    selector: item.selector,
                    destinationRoute: fp.canonicalRoute,
                    success: true,
                    persona,
                    score: item.score,
                  })
                );
              }
            }
            // Advance the persona's active state pointer for subsequent route navigations
            currentFingerprint = fp.fingerprint;

            // -----------------------------------------------------------------
            // Runtime Invariant Checks executed at EVERY discovered state:
            // - Browser `console.error` events -> HIGH `CONSOLE_ERROR`
            // - Uncaught JS `pageerror` exceptions -> CRITICAL `PAGE_ERROR`
            // - Background HTTP >= 500 API responses -> CRITICAL `HTTP_5XX`
            // - Unexpected API 400/404/405/422 responses -> MEDIUM `HTTP_4XX_ERROR`
            // - 404 / Not Found / Access Denied screen -> MEDIUM `ROUTE_NOT_FOUND`
            // - Empty rendered body text -> CRITICAL `BLANK_SCREEN`
            // - Unhandled error overlays -> CRITICAL `UI_ERROR_OVERLAY`
            // - Raw `NaN`/`Infinity`/`undefined` text -> MEDIUM `UI_NAN_OR_UNDEFINED`
            // -----------------------------------------------------------------
            const recordAnomaly = async (
              kind: ExplorationAnomaly['kind'],
              severity: ExplorationAnomaly['severity'],
              message: string,
              extra: Partial<
                Pick<
                  ExplorationAnomaly,
                  'title' | 'remediation' | 'llmModel' | 'confidence' | 'actorRole' | 'ruleCode'
                >
              > = {}
            ) => {
              const dedupKey = `${fp.fingerprint}|${kind}|${(extra.title ?? message).slice(0, 120).toLowerCase()}`;
              if (recordedAnomalyKeys.has(dedupKey)) return;
              recordedAnomalyKeys.add(dedupKey);

              const anomaly: ExplorationAnomaly = {
                id: `anom_${anomalies.length + 1}_${fp.fingerprint.slice(0, 8)}`,
                persona,
                stateFingerprint: fp.fingerprint,
                route: fp.canonicalRoute,
                kind,
                severity,
                ...(extra.title ? { title: extra.title } : {}),
                message,
                ...(extra.remediation ? { remediation: extra.remediation } : {}),
                ...(extra.llmModel ? { llmModel: extra.llmModel } : {}),
                ...(extra.confidence !== undefined ? { confidence: extra.confidence } : {}),
                actorRole: extra.actorRole ?? actorRole,
                ...(extra.ruleCode ? { ruleCode: extra.ruleCode } : {}),
                screenshotPath,
                evidenceId,
                timestamp: new Date().toISOString(),
              };
              anomalies.push(anomaly);
              await emit(
                'ANOMALY_DETECTED',
                `[${kind}] ${extra.title ? `${extra.title} - ` : ''}${message}`,
                persona,
                { anomaly }
              );
            };

            const stepHttp5xx = http5xx.slice(http5xxBase);
            const stepHttp4xx = http4xx.slice(http4xxBase);

            for (const cErr of consoleErrors.slice(errBase)) {
              await recordAnomaly('CONSOLE_ERROR', 'HIGH', cErr);
            }
            for (const pErr of pageErrors.slice(pageErrBase)) {
              await recordAnomaly('PAGE_ERROR', 'CRITICAL', pErr);
            }
            for (const resp of stepHttp5xx) {
              await recordAnomaly(
                'HTTP_5XX',
                'CRITICAL',
                `HTTP ${resp.status} on ${resp.url}`
              );
            }
            for (const resp of stepHttp4xx) {
              await recordAnomaly(
                'HTTP_4XX_ERROR',
                'MEDIUM',
                `HTTP ${resp.status} ${resp.method ?? 'GET'} on ${resp.url}`,
                {
                  title: `接口返回 HTTP ${resp.status} (${fp.canonicalRoute})`,
                  remediation: '排查前后端接口路径、请求参数校验或路由网关映射是否存在不一致。',
                }
              );
            }
            if (inspected.bodyTextLength === 0) {
              await recordAnomaly(
                'BLANK_SCREEN',
                'CRITICAL',
                `Blank/empty screen rendered at ${fp.canonicalRoute}`
              );
            }
            if (inspected.hasErrorOverlay) {
              await recordAnomaly(
                'UI_ERROR_OVERLAY',
                'CRITICAL',
                `Unhandled error overlay rendered at ${fp.canonicalRoute}`
              );
            }
            if (inspected.hasNanOrUndefined) {
              await recordAnomaly(
                'UI_NAN_OR_UNDEFINED',
                'MEDIUM',
                `Rendered raw NaN/Infinity/undefined token at ${fp.canonicalRoute}`
              );
            }
            if (inspected.isNotFoundPage) {
              await recordAnomaly(
                'ROUTE_NOT_FOUND',
                'MEDIUM',
                `Rendered 404 / Not Found / Access Denied screen at ${fp.canonicalRoute}`,
                {
                  title: `页面路由 404 或不可访问 (${fp.canonicalRoute})`,
                  remediation: '检查前端路由表、侧边栏菜单目标地址及当前角色的页面访问权限配置。',
                }
              );
            }

            // -----------------------------------------------------------------
            // AI Business & RBAC Semantic Bug Auditor (REASONING tier):
            // Audits every distinct `(actorRole, canonicalRoute)` non-login page
            // against role expectations, visible menus/buttons, page content,
            // API 4xx/5xx failures, and confirmed business rules.
            // -----------------------------------------------------------------
            const isLoginRoute = /\/login(?:-sms)?\b/i.test(fp.canonicalRoute);
            const auditKey = `${actorRole}::${fp.canonicalRoute}`;
            const isHighRiskRoute = HIGH_RISK_AUDIT_ROUTE_PATTERN.test(fp.canonicalRoute);
            const remainingAuditSlotsForPersona = Math.max(
              0,
              personaLlmBudget - personaLlmCalls
            );
            const remainingPersonaSteps = Math.max(0, stepsPerPersona - personaSteps);
            const shouldPrioritizeAudit =
              isHighRiskRoute ||
              stepHttp5xx.length > 0 ||
              stepHttp4xx.length > 0 ||
              inspected.isNotFoundPage ||
              remainingAuditSlotsForPersona >= 2 ||
              remainingPersonaSteps < remainingAuditSlotsForPersona;

            if (
              options.llmClient &&
              !isLoginRoute &&
              !auditedRoleRoutes.has(auditKey) &&
              llmCalls < maxLlmCalls &&
              personaLlmCalls < personaLlmBudget &&
              shouldPrioritizeAudit
            ) {
              auditedRoleRoutes.add(auditKey);
              llmCalls += 1;
              personaLlmCalls += 1;
              try {
                const roleExpectation =
                  resolveRoleExpectation(actorRole, options.roleExpectations) ??
                  '未提供显式角色限制，请重点检查业务规则一致性、异常接口报错及明显界面缺陷';
                const interactiveButtons = Array.from(
                  new Set(
                    inspected.controls
                      .filter(
                        (c) =>
                          c.label.trim().length > 0 &&
                          (c.tag === 'button' ||
                            c.role === 'button' ||
                            c.role === 'tab' ||
                            c.controlType === 'submit' ||
                            c.controlType === 'el-tabs__item')
                      )
                      .map((c) => c.label.trim())
                  )
                ).slice(0, 25);
                const relevantRules = selectRelevantBusinessRules(
                  options.businessRulesContext,
                  actorRole,
                  fp.canonicalRoute,
                  12
                );
                const apiFailures = [
                  ...stepHttp5xx.map((r) => `HTTP ${r.status} ${r.url}`),
                  ...stepHttp4xx.map((r) => `HTTP ${r.status} ${r.method ?? 'GET'} ${r.url}`),
                ].slice(0, 10);

                const auditSystemPrompt = [
                  '你是企业级全栈安全与业务语义审计专家（Autonomous QA Semantic Auditor）。',
                  '请基于当前页面真实观测到的登录角色、角色权限边界、可见菜单、可见交互按钮、页面文本摘要、接口报错及已确认业务规则，严格审查是否存在可证实的真实缺陷。',
                  '请仅输出严格合法的 JSON 对象，禁止输出任何 Markdown 解释文字：',
                  '{"summary":"用简洁中文总结本页审查结论（不超过80字）","findings":[{"kind":"RBAC_VIOLATION|BUSINESS_RULE_VIOLATION|ROUTE_NOT_FOUND|HTTP_4XX_ERROR|LLM_SEMANTIC_DEFECT","severity":"CRITICAL|HIGH|MEDIUM","title":"简洁中文缺陷标题","evidence":"直接引用上方可见菜单/按钮/正文/报错中的确凿证据","remediation":"具体可落地的中文修复建议","ruleCode":"可选关联规则编码","confidence":0.85}]}',
                  '严禁编造或猜测未在输入中出现的缺陷：仅当能从输入的角色权限预期、可见菜单/按钮、页面文本或接口 4xx/5xx 报错中直接举证时才报告；若页面完全符合角色与业务规则，必须返回 "findings": []！',
                ].join('\n');

                const auditUserPrompt = JSON.stringify(
                  {
                    actorRole,
                    roleExpectation,
                    persona,
                    currentUrl: page.url(),
                    canonicalRoute: fp.canonicalRoute,
                    pageTitle: inspected.title,
                    headings: inspected.headings,
                    visibleMenuItems: inspected.visibleMenuItems,
                    interactiveButtons,
                    pageTextExcerpt: inspected.pageTextExcerpt,
                    isNotFoundPage: inspected.isNotFoundPage,
                    apiFailures,
                    businessRules: relevantRules.map((r) => ({
                      code: r.code,
                      name: r.name,
                      description: (r.description ?? '').slice(0, 160),
                      trustLevel: r.trustLevel ?? 'CONFIRMED',
                    })),
                  },
                  null,
                  2
                );

                const auditResp =
                  await options.llmClient.completeJson<LlmSemanticAuditPayload>({
                    tier: 'REASONING',
                    taskHint: 'explore-semantic-audit',
                    systemPrompt: auditSystemPrompt,
                    userPrompt: auditUserPrompt,
                    maxTokens: 2048,
                    temperature: 0.15,
                  });

                recordLlmUsageResponse(llmUsage, auditResp);

                const rawFindings = Array.isArray(auditResp.data?.findings)
                  ? auditResp.data.findings
                  : [];
                let acceptedFindingsCount = 0;

                for (const finding of rawFindings) {
                  if (!finding || typeof finding !== 'object') continue;
                  const conf =
                    typeof finding.confidence === 'number' &&
                    Number.isFinite(finding.confidence)
                      ? finding.confidence
                      : 0;
                  // Strict evidence bar: ignore low-confidence speculative findings (< 0.7).
                  if (conf < 0.7) continue;

                  const rawKind = String(finding.kind ?? '').trim().toUpperCase();
                  const kind: ExplorationAnomaly['kind'] =
                    ALLOWED_SEMANTIC_ANOMALY_KINDS.has(
                      rawKind as ExplorationAnomaly['kind']
                    )
                      ? (rawKind as ExplorationAnomaly['kind'])
                      : 'LLM_SEMANTIC_DEFECT';

                  const rawSev = String(finding.severity ?? '').trim().toUpperCase();
                  const severity: ExplorationAnomaly['severity'] =
                    ALLOWED_ANOMALY_SEVERITIES.has(
                      rawSev as ExplorationAnomaly['severity']
                    )
                      ? (rawSev as ExplorationAnomaly['severity'])
                      : 'MEDIUM';

                  const title =
                    typeof finding.title === 'string' ? finding.title.trim() : '';
                  const evidence =
                    typeof finding.evidence === 'string' ? finding.evidence.trim() : '';
                  const remediation =
                    typeof finding.remediation === 'string'
                      ? finding.remediation.trim()
                      : undefined;
                  const ruleCode =
                    typeof finding.ruleCode === 'string' && finding.ruleCode.trim().length > 0
                      ? finding.ruleCode.trim()
                      : undefined;

                  if (!title && !evidence) continue;
                  acceptedFindingsCount += 1;

                  await recordAnomaly(kind, severity, evidence || title, {
                    title: title || `[${kind}] ${fp.canonicalRoute}`,
                    remediation,
                    llmModel: auditResp.model,
                    confidence: Number(Math.min(1, conf).toFixed(2)),
                    actorRole,
                    ruleCode,
                  });
                }

                const auditSummary =
                  typeof auditResp.data?.summary === 'string' &&
                  auditResp.data.summary.trim().length > 0
                    ? auditResp.data.summary.trim()
                    : acceptedFindingsCount > 0
                      ? `检出 ${acceptedFindingsCount} 项高置信度业务/权限缺陷`
                      : '页面符合当前角色权限与业务规则预期，未发现明显异常';

                llmInsights.push({
                  step: stepsExecuted,
                  kind: 'SEMANTIC_AUDIT',
                  route: fp.canonicalRoute,
                  actorRole,
                  model: auditResp.model,
                  provider: auditResp.provider,
                  fallbackUsed: auditResp.fallbackUsed,
                  latencyMs: auditResp.latencyMs,
                  promptTokens: auditResp.usage.promptTokens,
                  completionTokens: auditResp.usage.completionTokens,
                  totalTokens: auditResp.usage.totalTokens,
                  summary: auditSummary,
                  findingsCount: acceptedFindingsCount,
                  timestamp: new Date().toISOString(),
                });

                await emit(
                  'LLM_SEMANTIC_AUDIT',
                  `[${actorRole}] AI 语义审页 ${fp.canonicalRoute} (${auditResp.model}, ${auditResp.usage.totalTokens} tokens, 发现 ${acceptedFindingsCount} 项问题): ${auditSummary}`,
                  persona,
                  {
                    model: auditResp.model,
                    provider: auditResp.provider,
                    tier: auditResp.tier,
                    fallbackUsed: auditResp.fallbackUsed,
                    latencyMs: auditResp.latencyMs,
                    promptTokens: auditResp.usage.promptTokens,
                    completionTokens: auditResp.usage.completionTokens,
                    totalTokens: auditResp.usage.totalTokens,
                    route: fp.canonicalRoute,
                    actorRole,
                    summary: auditSummary,
                    findingsCount: acceptedFindingsCount,
                  }
                );
              } catch {
                // Fail-open on LLM transport/parsing errors so browser exploration never aborts.
              }
            }

            // -----------------------------------------------------------------
            // Frontier Expansion: filter controls through the destructive-action
            // safety barrier, score each candidate with the 7-term exploration
            // value formula, and enqueue either direct `goto` links or safe
            // in-page `click` interactions (Element-Plus menus, tabs, Vant tabs).
            // -----------------------------------------------------------------
            const safeControls = filterSafeInteractiveControls(inspected.controls, {
              originHosts,
              visitedKeys: visitedActionKeys,
            });

            const currentUrlNow = page.url();
            const enqueuedClickKeys = new Set<string>();
            let clickControlsQueued = 0;
            for (const ctrl of safeControls.slice(0, 20)) {
              const isLink = Boolean(ctrl.href && /^https?:\/\//i.test(ctrl.href));
              const isSpaNav = /el-menu-item|el-tabs__item|van-tabbar-item|van-tab/i.test(
                `${ctrl.controlType ?? ''} ${ctrl.className ?? ''}`
              ) || ctrl.role === 'tab' || ctrl.role === 'menuitem';
              const matchesPersona = pCfg.keywords.test(
                `${ctrl.label} ${ctrl.href ?? ''}`
              );
              const isHighRisk =
                /admin|role|permission|finance|profit|cost|budget|company|dept|rate|dispute|caliber|考核|权限|费用|台账|报表/i.test(
                  `${ctrl.label} ${ctrl.href ?? ''}`
                );
              // Give live in-page SPA navigation/tab controls strong priority so exploration
              // interleaves real interactive clicks alongside KG seed-route navigations.
              const score = scoreExplorationAction({
                novelty: 1.0,
                businessRisk: isHighRisk
                  ? 0.95
                  : isSpaNav
                    ? Math.min(1, pCfg.riskBias + 0.25)
                    : pCfg.riskBias,
                ruleCoverage: matchesPersona ? 0.95 : isSpaNav ? 0.88 : 0.6,
                diffRelevance: isSpaNav ? 0.55 : 0.4,
                defectRelevance: anomalies.length > 0 ? 0.7 : isSpaNav ? 0.45 : 0.3,
                repeatPenalty: 0,
                costPenalty: Math.min(0.18, (item.depth + 1) * 0.025),
              });

              if (isLink && ctrl.href) {
                if (enqueuedUrls.has(ctrl.href)) continue;
                enqueuedUrls.add(ctrl.href);
                frontier.push({
                  actionKind: 'goto',
                  url: ctrl.href,
                  fromFingerprint: fp.fingerprint,
                  actionLabel: ctrl.label || ctrl.href,
                  selector: ctrl.selector,
                  depth: item.depth + 1,
                  score,
                  persona,
                });
              } else if (ctrl.selector && clickControlsQueued < 8) {
                const clickKey = `${ctrl.selector}|${ctrl.label.toLowerCase()}`;
                if (enqueuedClickKeys.has(clickKey)) continue;
                enqueuedClickKeys.add(clickKey);
                clickControlsQueued += 1;
                frontier.push({
                  actionKind: 'click',
                  url: currentUrlNow,
                  sourceUrl: currentUrlNow,
                  fromFingerprint: fp.fingerprint,
                  actionLabel: ctrl.label || ctrl.selector,
                  selector: ctrl.selector,
                  depth: item.depth + 1,
                  score,
                  persona,
                });
              }
            }

            // -----------------------------------------------------------------
            // LLM-Guided Action Planning (ECONOMICAL tier):
            // On key new states with >= 3 frontier candidates, ask the economical
            // LLM to select the highest-value next exploration targets and boost
            // their frontier scores by +0.35.
            // -----------------------------------------------------------------
            const planningCandidates = [...frontier]
              .sort((a, b) => b.score - a.score)
              .slice(0, 10);

            if (
              options.llmClient &&
              isNewState &&
              !isLoginRoute &&
              planningCandidates.length >= 3 &&
              personaSteps < stepsPerPersona &&
              stepsExecuted < maxSteps &&
              llmCalls < maxLlmCalls &&
              personaLlmCalls < personaLlmBudget &&
              personaPlanningCalls < personaPlanningCap
            ) {
              llmCalls += 1;
              personaLlmCalls += 1;
              personaPlanningCalls += 1;
              try {
                const roleExpectation = resolveRoleExpectation(
                  actorRole,
                  options.roleExpectations
                );
                const planSystemPrompt = [
                  '你是自动化探索测试路径规划专家（Autonomous Exploration Planner）。',
                  '请根据当前登录角色、页面菜单和候选下一步操作列表，挑选最有可能发现权限越权、业务规则违例或核心业务异常的 1~3 个候选动作索引（从 0 开始）。',
                  '请仅输出严格合法的 JSON 对象，禁止输出额外说明：',
                  '{"selectedIndices":[0,2],"reason":"用简洁中文说明为何优先探索这些动作（不超过60字）"}',
                ].join('\n');

                const planUserPrompt = JSON.stringify(
                  {
                    actorRole,
                    ...(roleExpectation ? { roleExpectation } : {}),
                    persona,
                    canonicalRoute: fp.canonicalRoute,
                    visibleMenuItems: inspected.visibleMenuItems.slice(0, 25),
                    candidates: planningCandidates.map((cand, idx) => ({
                      index: idx,
                      actionKind: cand.actionKind,
                      label: cand.actionLabel,
                      target: cand.actionKind === 'goto' ? cand.url : cand.selector,
                      heuristicScore: cand.score,
                    })),
                  },
                  null,
                  2
                );

                const planResp =
                  await options.llmClient.completeJson<LlmActionPlanPayload>({
                    tier: 'ECONOMICAL',
                    taskHint: 'explore-next-action',
                    systemPrompt: planSystemPrompt,
                    userPrompt: planUserPrompt,
                    maxTokens: 1024,
                    temperature: 0.2,
                  });

                recordLlmUsageResponse(llmUsage, planResp);

                const rawIndices = Array.isArray(planResp.data?.selectedIndices)
                  ? planResp.data.selectedIndices
                  : [];
                const validIndices = Array.from(
                  new Set(
                    rawIndices
                      .map((v) => Number(v))
                      .filter(
                        (n) =>
                          Number.isInteger(n) &&
                          n >= 0 &&
                          n < planningCandidates.length
                      )
                  )
                ).slice(0, 4);

                // Boost LLM-recommended frontier items by +0.35 so priority selection picks them next.
                for (const idx of validIndices) {
                  planningCandidates[idx].score = Number(
                    (planningCandidates[idx].score + 0.35).toFixed(4)
                  );
                }

                const reason =
                  typeof planResp.data?.reason === 'string' &&
                  planResp.data.reason.trim().length > 0
                    ? planResp.data.reason.trim()
                    : typeof planResp.data?.summary === 'string' &&
                        planResp.data.summary.trim().length > 0
                      ? planResp.data.summary.trim()
                      : 'AI 规划器已提升高价值业务与权限探测动作优先级';

                llmInsights.push({
                  step: stepsExecuted,
                  kind: 'PLANNING',
                  route: fp.canonicalRoute,
                  actorRole,
                  model: planResp.model,
                  provider: planResp.provider,
                  fallbackUsed: planResp.fallbackUsed,
                  latencyMs: planResp.latencyMs,
                  promptTokens: planResp.usage.promptTokens,
                  completionTokens: planResp.usage.completionTokens,
                  totalTokens: planResp.usage.totalTokens,
                  summary: reason,
                  findingsCount: 0,
                  timestamp: new Date().toISOString(),
                });

                await emit(
                  'LLM_DECISION',
                  `[${actorRole}] AI 路径决策 (${planResp.model}, ${planResp.usage.totalTokens} tokens, ${planResp.latencyMs}ms): ${reason}`,
                  persona,
                  {
                    model: planResp.model,
                    provider: planResp.provider,
                    tier: planResp.tier,
                    fallbackUsed: planResp.fallbackUsed,
                    latencyMs: planResp.latencyMs,
                    promptTokens: planResp.usage.promptTokens,
                    completionTokens: planResp.usage.completionTokens,
                    totalTokens: planResp.usage.totalTokens,
                    selectedIndices: validIndices,
                    selectedActions: validIndices.map(
                      (i) => planningCandidates[i].actionLabel
                    ),
                    reason,
                    route: fp.canonicalRoute,
                    actorRole,
                  }
                );
              } catch {
                // Fail-open to heuristic frontier scores when planning LLM call fails.
              }
            }
          }
        } catch {
          // Budget reached or page navigation closed cleanly
        } finally {
          await browserCtx.close().catch(() => undefined);
        }
      }
    } finally {
      if (browser) {
        await browser.close().catch(() => undefined);
      }
    }

    const summary: ExplorationSummary = {
      projectId: options.projectId,
      testRunId: options.testRunId,
      strategy,
      personasUsed,
      stepsExecuted,
      uniqueStatesDiscovered: visitedStates.size,
      transitionsExplored: transitions.length,
      anomaliesDetected: anomalies.length,
      durationMs: Date.now() - startedAt,
      seedRoutesUsed: safeSeedRoutes,
      states: Array.from(visitedStates.values()),
      transitions,
      anomalies,
      llmUsage,
      llmInsights,
    };

    await emit(
      'EXPLORATION_COMPLETED',
      `Exploration finished: ${summary.uniqueStatesDiscovered} unique states, ${summary.transitionsExplored} transitions, ${summary.anomaliesDetected} anomalies, ${summary.llmUsage.calls} LLM calls (${summary.llmUsage.totalTokens} tokens) in ${summary.durationMs}ms`,
      undefined,
      {
        uniqueStatesDiscovered: summary.uniqueStatesDiscovered,
        transitionsExplored: summary.transitionsExplored,
        anomaliesDetected: summary.anomaliesDetected,
        stepsExecuted: summary.stepsExecuted,
        llmUsage: summary.llmUsage,
      }
    );

    return summary;
  }
}

export { EXPLORATION_PERSONAS };
/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/engine-exploration' as const;

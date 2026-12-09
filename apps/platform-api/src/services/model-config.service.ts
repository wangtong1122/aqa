import {
  BadRequestException,
  Injectable,
  Logger,
  NotFoundException,
  type OnModuleInit,
} from '@nestjs/common';
import { prisma, Prisma, type ModelProviderConfig } from '@aqa/database';
import {
  MODEL_PROVIDER_KINDS,
  MODEL_TIERS,
  OPENAI_COMPATIBLE_PRESETS,
  decryptModelSecret,
  defaultModelGateway,
  encryptModelSecret,
  maskApiKey,
  normalizeOpenAIBaseUrl,
  testOpenAICompatibleConnection,
  type ModelGatewayRuntimeMeta,
  type ModelProviderKind,
  type ModelTier,
  type OpenAICompatibleConnectionTestResult,
  type OpenAICompatiblePreset,
} from '@aqa/model-gateway';

/**
 * Sanitized public DTO for a persisted `ModelProviderConfig` row.
 *
 * Security invariant: NEVER includes `apiKeyEncrypted` or plaintext secrets —
 * external REST clients only ever observe `apiKeyMasked` and `hasApiKey`.
 */
export interface PublicModelProviderConfig {
  id: string;
  name: string;
  providerKind: ModelProviderKind;
  baseUrl: string;
  apiKeyMasked: string;
  hasApiKey: boolean;
  reasoningModel: string;
  economicalModel: string;
  visionModel: string;
  extraHeadersJson: Record<string, string> | null;
  timeoutMs: number;
  maxTotalTokens: number;
  fallbackToLocal: boolean;
  enabled: boolean;
  isActive: boolean;
  lastTestedAt: Date | null;
  lastTestStatus: string | null;
  lastTestLatencyMs: number | null;
  lastTestMessage: string | null;
  createdAt: Date;
  updatedAt: Date;
}

/**
 * Request payload accepted by `POST /api/v1/system/model-configs` when
 * onboarding a new OpenAI-compatible or vendor LLM gateway profile.
 */
export interface CreateModelConfigDto {
  name?: string;
  providerKind?: string;
  baseUrl?: string;
  apiKey?: string | null;
  reasoningModel?: string;
  economicalModel?: string;
  visionModel?: string;
  extraHeadersJson?: Record<string, string> | string | null;
  extraHeaders?: Record<string, string> | string | null;
  timeoutMs?: number;
  maxTotalTokens?: number;
  fallbackToLocal?: boolean;
  enabled?: boolean;
  isActive?: boolean;
}

/**
 * Request payload accepted by `PUT /api/v1/system/model-configs/:id`.
 * Omitting or leaving `apiKey` empty preserves the existing AES-256-GCM
 * encrypted key in PostgreSQL without requiring operators to re-enter secrets.
 */
export interface UpdateModelConfigDto extends CreateModelConfigDto {
  /** Optional explicit flag to clear a previously stored encrypted API key. */
  clearApiKey?: boolean;
}

/**
 * Request payload accepted by `POST /api/v1/system/model-configs/test` for
 * live OpenAI-compatible `/chat/completions` connectivity probing.
 */
export interface TestModelConfigConnectionDto {
  configId?: string;
  tier?: string;
  baseUrl?: string;
  apiKey?: string;
  model?: string;
  extraHeaders?: Record<string, string> | string | null;
  extraHeadersJson?: Record<string, string> | string | null;
  timeoutMs?: number;
}

/**
 * Aggregate response returned by `GET /api/v1/system/model-configs`.
 */
export interface ModelConfigListResult {
  configs: PublicModelProviderConfig[];
  presets: OpenAICompatiblePreset[];
  activeConfigId: string | null;
  activeRuntime: ModelGatewayRuntimeMeta;
}

/**
 * Response returned by `POST /api/v1/system/model-configs/deactivate-remote`.
 */
export interface DeactivateRemoteResult {
  mode: 'local-heuristic';
  activeModeLabel: string;
  message: string;
  activeRuntime: ModelGatewayRuntimeMeta;
}

/**
 * Lightweight database summary consumed by `GET /api/v1/system/models`.
 */
export interface ModelConfigSummaryMeta {
  savedConfigsCount: number;
  activeConfig: PublicModelProviderConfig | null;
}

/** Minimum and maximum accepted HTTP request timeout bounds (ms). */
const MIN_TIMEOUT_MS = 1_000;
const MAX_TIMEOUT_MS = 300_000;
const DEFAULT_TIMEOUT_MS = 30_000;

/** Minimum and maximum accepted per-session Token budget bounds. */
const MIN_TOTAL_TOKENS = 1_000;
const MAX_TOTAL_TOKENS = 50_000_000;
const DEFAULT_MAX_TOTAL_TOKENS = 200_000;

/**
 * Normalizes and validates a provider backend discriminator against the
 * canonical {@link MODEL_PROVIDER_KINDS} registry.
 */
function parseProviderKind(
  raw: string | undefined,
  fallback: ModelProviderKind = 'openai'
): ModelProviderKind {
  const candidate = (raw ?? fallback).trim().toLowerCase();
  if ((MODEL_PROVIDER_KINDS as readonly string[]).includes(candidate)) {
    return candidate as ModelProviderKind;
  }
  throw new BadRequestException(
    `不支持的模型协议类型「${raw}」，可选值：${MODEL_PROVIDER_KINDS.join(' / ')}`
  );
}

/**
 * Validates that a required text field is non-empty and within safe length limits.
 */
function requireNonEmptyText(
  raw: string | undefined,
  label: string,
  maxLength = 160
): string {
  const trimmed = typeof raw === 'string' ? raw.trim() : '';
  if (!trimmed) {
    throw new BadRequestException(`${label}不能为空`);
  }
  if (trimmed.length > maxLength) {
    throw new BadRequestException(`${label}长度不能超过 ${maxLength} 个字符`);
  }
  return trimmed;
}

/**
 * Validates an HTTP/HTTPS gateway Base URL and normalizes trailing slashes
 * (and accidental `/chat/completions` suffixes on OpenAI-compatible endpoints).
 */
function validateAndNormalizeBaseUrl(
  raw: string | undefined,
  providerKind: ModelProviderKind
): string {
  const trimmed = typeof raw === 'string' ? raw.trim() : '';
  if (!trimmed) {
    throw new BadRequestException('接口地址（Base URL）不能为空');
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new BadRequestException('接口地址（Base URL）格式无效，请填写合法的 http:// 或 https:// 地址');
  }

  // Strictly restrict to http/https schemes so file:// or other protocols cannot be stored
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new BadRequestException('接口地址（Base URL）仅支持 http:// 或 https:// 协议');
  }

  if (providerKind === 'openai') {
    const normalized = normalizeOpenAIBaseUrl(trimmed).baseUrl;
    if (!normalized) {
      throw new BadRequestException('OpenAI 兼容接口 Base URL 不能为空');
    }
    return normalized;
  }

  return trimmed.replace(/\/+$/, '');
}

/**
 * Validates and bounds an integer configuration parameter (timeout or token budget).
 */
function parseBoundedInt(
  raw: number | undefined,
  label: string,
  min: number,
  max: number,
  fallback: number
): number {
  if (raw === undefined || raw === null) {
    return fallback;
  }
  const num = Number(raw);
  if (!Number.isFinite(num) || !Number.isInteger(num)) {
    throw new BadRequestException(`${label}必须为有效整数`);
  }
  if (num < min || num > max) {
    throw new BadRequestException(`${label}必须在 ${min} 到 ${max} 之间`);
  }
  return num;
}

/**
 * Parses and sanitizes optional custom HTTP headers supplied either as a plain
 * key-value map or as a JSON-encoded string from Console Web forms.
 */
function parseExtraHeadersInput(
  raw: Record<string, string> | string | null | undefined
): Record<string, string> | null {
  if (raw === undefined || raw === null) {
    return null;
  }

  let parsedObj: unknown = raw;
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    if (!trimmed) {
      return null;
    }
    try {
      parsedObj = JSON.parse(trimmed);
    } catch {
      throw new BadRequestException('自定义 HTTP 请求头必须是合法的 JSON 对象格式');
    }
  }

  if (
    typeof parsedObj !== 'object' ||
    parsedObj === null ||
    Array.isArray(parsedObj)
  ) {
    throw new BadRequestException('自定义 HTTP 请求头必须为键值对 JSON 对象（例如 {"X-Workspace":"qa"}）');
  }

  const sanitized: Record<string, string> = {};
  for (const [rawKey, rawVal] of Object.entries(parsedObj as Record<string, unknown>)) {
    const key = rawKey.trim();
    if (!key) {
      continue;
    }
    if (typeof rawVal !== 'string' && typeof rawVal !== 'number' && typeof rawVal !== 'boolean') {
      throw new BadRequestException(`自定义请求头「${key}」的值必须为字符串`);
    }
    // Strip CR/LF control characters to prevent HTTP header injection
    const val = String(rawVal).replace(/[\r\n]+/g, '').trim();
    if (val.length > 0) {
      sanitized[key] = val;
    }
  }

  return Object.keys(sanitized).length > 0 ? sanitized : null;
}

/**
 * Safely converts a persisted Prisma `Json` value back into a clean string map.
 */
function readStoredExtraHeaders(
  value: Prisma.JsonValue | null | undefined
): Record<string, string> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const result: Record<string, string> = {};
  for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
    if (typeof v === 'string' && k.trim().length > 0 && v.trim().length > 0) {
      result[k.trim()] = v.trim();
    }
  }
  return Object.keys(result).length > 0 ? result : null;
}

/**
 * Validates an optional routing tier selector (`REASONING` | `ECONOMICAL` | `VISION`).
 */
function parseModelTier(raw?: string): ModelTier {
  if (!raw || !raw.trim()) {
    return 'ECONOMICAL';
  }
  const upper = raw.trim().toUpperCase();
  if ((MODEL_TIERS as readonly string[]).includes(upper)) {
    return upper as ModelTier;
  }
  throw new BadRequestException(
    `不支持的模型档位「${raw}」，可选值：${MODEL_TIERS.join(' / ')}`
  );
}

/**
 * Persistent, AES-256-GCM encrypted, zero-restart hot-reloadable Model
 * Configuration Center service backed by PostgreSQL (`ModelProviderConfig`).
 *
 * Lifecycle guarantees:
 * - On NestJS module bootstrap (`onModuleInit`), automatically restores the
 *   active enabled configuration from PostgreSQL into `defaultModelGateway` so
 *   custom OpenAI-compatible gateways survive service restarts seamlessly.
 * - Atomically enforces at most one `isActive: true` record in PostgreSQL via
 *   transactions whenever configs are created, updated, or activated.
 * - Strictly redacts `apiKeyEncrypted` in every public response via
 *   {@link toPublicConfig}.
 */
@Injectable()
export class ModelConfigService implements OnModuleInit {
  private readonly logger = new Logger(ModelConfigService.name);

  /**
   * Returns the shared process-wide `defaultModelGateway` singleton mutated by
   * `onModuleInit`, `createConfig`, `updateConfig`, `activateConfig`, and
   * `deactivateRemote` so callers share the exact same live gateway instance.
   */
  public getModelGateway() {
    return defaultModelGateway;
  }

  /**
   * Restores the active persisted model configuration into `defaultModelGateway`
   * during Platform API startup so saved remote providers survive restarts.
   */
  public async onModuleInit(): Promise<void> {
    try {
      const activeConfig = await prisma.modelProviderConfig.findFirst({
        where: { isActive: true, enabled: true },
        orderBy: { updatedAt: 'desc' },
      });

      if (!activeConfig) {
        return;
      }

      this.applyRowToGateway(activeConfig);
      this.logger.log(
        `Restored active model gateway profile "${activeConfig.name}" (${activeConfig.providerKind} @ ${activeConfig.baseUrl})`
      );
    } catch (error) {
      // Never block NestJS boot if stored ciphertext key changed or DB is transiently warming up
      this.logger.warn(
        `Failed to restore active ModelProviderConfig on startup: ${error instanceof Error ? error.message : String(error)}`
      );
    }
  }

  /**
   * Projects a raw Prisma `ModelProviderConfig` row into a secret-safe public DTO.
   * Explicitly enumerates allowed properties so `apiKeyEncrypted` can never leak
   * into HTTP responses, OpenAPI payloads, or browser telemetry.
   */
  public toPublicConfig(row: ModelProviderConfig): PublicModelProviderConfig {
    const hasApiKey = Boolean(
      row.apiKeyEncrypted && row.apiKeyEncrypted.trim().length > 0
    );
    const providerKind = (MODEL_PROVIDER_KINDS as readonly string[]).includes(
      row.providerKind
    )
      ? (row.providerKind as ModelProviderKind)
      : 'openai';

    return {
      id: row.id,
      name: row.name,
      providerKind,
      baseUrl: row.baseUrl,
      apiKeyMasked: row.apiKeyMasked ?? '',
      hasApiKey,
      reasoningModel: row.reasoningModel,
      economicalModel: row.economicalModel,
      visionModel: row.visionModel,
      extraHeadersJson: readStoredExtraHeaders(row.extraHeadersJson),
      timeoutMs: row.timeoutMs,
      maxTotalTokens: row.maxTotalTokens,
      fallbackToLocal: row.fallbackToLocal,
      enabled: row.enabled,
      isActive: row.isActive,
      lastTestedAt: row.lastTestedAt,
      lastTestStatus: row.lastTestStatus,
      lastTestLatencyMs: row.lastTestLatencyMs,
      lastTestMessage: row.lastTestMessage,
      createdAt: row.createdAt,
      updatedAt: row.updatedAt,
    };
  }

  /**
   * Lists all persisted model configurations (active profile first), built-in
   * 7-vendor OpenAI-compatible presets, active config ID, and live gateway metadata.
   */
  public async listConfigs(): Promise<ModelConfigListResult> {
    const rows = await prisma.modelProviderConfig.findMany({
      orderBy: [{ isActive: 'desc' }, { updatedAt: 'desc' }],
    });

    const activeRow = rows.find((row) => row.isActive && row.enabled) ?? null;

    return {
      configs: rows.map((row) => this.toPublicConfig(row)),
      presets: [...OPENAI_COMPATIBLE_PRESETS],
      activeConfigId: activeRow?.id ?? null,
      activeRuntime: defaultModelGateway.getActiveRuntimeMeta(),
    };
  }

  /**
   * Returns lightweight database counts and the active profile summary for
   * enrichment of `GET /api/v1/system/models`.
   */
  public async getSummaryMeta(): Promise<ModelConfigSummaryMeta> {
    const [savedConfigsCount, activeRow] = await Promise.all([
      prisma.modelProviderConfig.count(),
      prisma.modelProviderConfig.findFirst({
        where: { isActive: true, enabled: true },
        orderBy: { updatedAt: 'desc' },
      }),
    ]);

    return {
      savedConfigsCount,
      activeConfig: activeRow ? this.toPublicConfig(activeRow) : null,
    };
  }

  /**
   * Validates and persists a new model provider configuration with AES-256-GCM
   * encrypted API key storage. When `isActive === true`, atomically deactivates
   * all other rows and immediately hot-reloads `defaultModelGateway`.
   */
  public async createConfig(
    input: CreateModelConfigDto
  ): Promise<PublicModelProviderConfig> {
    const providerKind = parseProviderKind(input.providerKind, 'openai');
    const name = requireNonEmptyText(input.name, '配置名称', 120);
    const baseUrl = validateAndNormalizeBaseUrl(input.baseUrl, providerKind);
    const reasoningModel = requireNonEmptyText(
      input.reasoningModel,
      '强推理层模型（REASONING）',
      160
    );
    const economicalModel = requireNonEmptyText(
      input.economicalModel,
      '经济快速层模型（ECONOMICAL）',
      160
    );
    const visionModel = requireNonEmptyText(
      input.visionModel,
      '视觉多模态层模型（VISION）',
      160
    );

    const timeoutMs = parseBoundedInt(
      input.timeoutMs,
      '请求超时时间（ms）',
      MIN_TIMEOUT_MS,
      MAX_TIMEOUT_MS,
      DEFAULT_TIMEOUT_MS
    );
    const maxTotalTokens = parseBoundedInt(
      input.maxTotalTokens,
      '单任务 Token 预算上限',
      MIN_TOTAL_TOKENS,
      MAX_TOTAL_TOKENS,
      DEFAULT_MAX_TOTAL_TOKENS
    );
    const extraHeaders = parseExtraHeadersInput(
      input.extraHeadersJson !== undefined
        ? input.extraHeadersJson
        : input.extraHeaders
    );

    const fallbackToLocal =
      typeof input.fallbackToLocal === 'boolean' ? input.fallbackToLocal : true;
    const isActive = input.isActive === true;
    // Activating a configuration automatically ensures it is enabled
    const enabled = isActive
      ? true
      : typeof input.enabled === 'boolean'
        ? input.enabled
        : true;

    const rawApiKey = typeof input.apiKey === 'string' ? input.apiKey.trim() : '';
    const apiKeyEncrypted = rawApiKey ? encryptModelSecret(rawApiKey) : null;
    const apiKeyMasked = rawApiKey ? maskApiKey(rawApiKey) : null;

    // Atomically flip previously active rows off before inserting the new active config
    const created = await prisma.$transaction(async (tx) => {
      if (isActive) {
        await tx.modelProviderConfig.updateMany({
          where: { isActive: true },
          data: { isActive: false },
        });
      }

      return tx.modelProviderConfig.create({
        data: {
          name,
          providerKind,
          baseUrl,
          apiKeyEncrypted,
          apiKeyMasked,
          reasoningModel,
          economicalModel,
          visionModel,
          extraHeadersJson: extraHeaders
            ? (extraHeaders as Prisma.InputJsonValue)
            : Prisma.DbNull,
          timeoutMs,
          maxTotalTokens,
          fallbackToLocal,
          enabled,
          isActive,
        },
      });
    });

    if (created.isActive && created.enabled) {
      this.applyRowToGateway(created, rawApiKey);
    }

    return this.toPublicConfig(created);
  }

  /**
   * Updates an existing model configuration in place.
   *
   * Key preservation rule:
   * - If `input.apiKey` is provided and non-empty, re-encrypts with a fresh
   *   12-byte random IV and updates `apiKeyMasked`.
   * - If `input.apiKey` is omitted or blank, preserves the existing encrypted
   *   secret and mask intact unless `input.clearApiKey === true`.
   * - Automatically hot-reloads `defaultModelGateway` when activating or editing
   *   the active profile, and resets to local heuristic if deactivated.
   */
  public async updateConfig(
    id: string,
    input: UpdateModelConfigDto
  ): Promise<PublicModelProviderConfig> {
    const existing = await prisma.modelProviderConfig.findUnique({
      where: { id },
    });
    if (!existing) {
      throw new NotFoundException(`未找到 ID 为「${id}」的模型配置`);
    }

    const providerKind = parseProviderKind(
      input.providerKind,
      parseProviderKind(existing.providerKind, 'openai')
    );
    const name =
      input.name !== undefined
        ? requireNonEmptyText(input.name, '配置名称', 120)
        : existing.name;
    const baseUrl =
      input.baseUrl !== undefined
        ? validateAndNormalizeBaseUrl(input.baseUrl, providerKind)
        : validateAndNormalizeBaseUrl(existing.baseUrl, providerKind);
    const reasoningModel =
      input.reasoningModel !== undefined
        ? requireNonEmptyText(input.reasoningModel, '强推理层模型（REASONING）', 160)
        : existing.reasoningModel;
    const economicalModel =
      input.economicalModel !== undefined
        ? requireNonEmptyText(input.economicalModel, '经济快速层模型（ECONOMICAL）', 160)
        : existing.economicalModel;
    const visionModel =
      input.visionModel !== undefined
        ? requireNonEmptyText(input.visionModel, '视觉多模态层模型（VISION）', 160)
        : existing.visionModel;

    const timeoutMs = parseBoundedInt(
      input.timeoutMs,
      '请求超时时间（ms）',
      MIN_TIMEOUT_MS,
      MAX_TIMEOUT_MS,
      existing.timeoutMs
    );
    const maxTotalTokens = parseBoundedInt(
      input.maxTotalTokens,
      '单任务 Token 预算上限',
      MIN_TOTAL_TOKENS,
      MAX_TOTAL_TOKENS,
      existing.maxTotalTokens
    );

    const hasHeaderInput =
      input.extraHeadersJson !== undefined || input.extraHeaders !== undefined;
    const nextExtraHeaders = hasHeaderInput
      ? parseExtraHeadersInput(
          input.extraHeadersJson !== undefined
            ? input.extraHeadersJson
            : input.extraHeaders
        )
      : readStoredExtraHeaders(existing.extraHeadersJson);

    const fallbackToLocal =
      typeof input.fallbackToLocal === 'boolean'
        ? input.fallbackToLocal
        : existing.fallbackToLocal;

    let nextIsActive =
      typeof input.isActive === 'boolean' ? input.isActive : existing.isActive;
    let nextEnabled =
      typeof input.enabled === 'boolean' ? input.enabled : existing.enabled;

    if (input.isActive === true) {
      nextEnabled = true;
    } else if (nextEnabled === false) {
      // A disabled profile cannot remain active in the live model gateway
      nextIsActive = false;
    }

    // Preserve stored encrypted key when `input.apiKey` is omitted or empty
    let apiKeyEncrypted = existing.apiKeyEncrypted;
    let apiKeyMasked = existing.apiKeyMasked;
    let overridePlainKey: string | undefined;

    if (typeof input.apiKey === 'string' && input.apiKey.trim().length > 0) {
      const trimmedKey = input.apiKey.trim();
      apiKeyEncrypted = encryptModelSecret(trimmedKey);
      apiKeyMasked = maskApiKey(trimmedKey);
      overridePlainKey = trimmedKey;
    } else if (input.clearApiKey === true) {
      apiKeyEncrypted = null;
      apiKeyMasked = null;
      overridePlainKey = '';
    }

    const updated = await prisma.$transaction(async (tx) => {
      if (nextIsActive) {
        await tx.modelProviderConfig.updateMany({
          where: { id: { not: id }, isActive: true },
          data: { isActive: false },
        });
      }

      return tx.modelProviderConfig.update({
        where: { id },
        data: {
          name,
          providerKind,
          baseUrl,
          apiKeyEncrypted,
          apiKeyMasked,
          reasoningModel,
          economicalModel,
          visionModel,
          extraHeadersJson: nextExtraHeaders
            ? (nextExtraHeaders as Prisma.InputJsonValue)
            : Prisma.DbNull,
          timeoutMs,
          maxTotalTokens,
          fallbackToLocal,
          enabled: nextEnabled,
          isActive: nextIsActive,
        },
      });
    });

    if (updated.isActive && updated.enabled) {
      this.applyRowToGateway(updated, overridePlainKey);
    } else if (existing.isActive) {
      defaultModelGateway.resetToLocalHeuristic();
    }

    return this.toPublicConfig(updated);
  }

  /**
   * Deletes a saved model configuration. If the deleted configuration was active,
   * immediately resets `defaultModelGateway` back to deterministic local heuristics.
   */
  public async deleteConfig(id: string): Promise<{ deleted: true; id: string }> {
    const existing = await prisma.modelProviderConfig.findUnique({
      where: { id },
    });
    if (!existing) {
      throw new NotFoundException(`未找到 ID 为「${id}」的模型配置`);
    }

    await prisma.modelProviderConfig.delete({ where: { id } });

    if (existing.isActive) {
      defaultModelGateway.resetToLocalHeuristic();
    }

    return { deleted: true, id };
  }

  /**
   * Activates a persisted model configuration atomically (deactivating all other
   * rows), decrypts its stored API key in memory, and hot-reloads `defaultModelGateway`.
   */
  public async activateConfig(id: string): Promise<PublicModelProviderConfig> {
    const existing = await prisma.modelProviderConfig.findUnique({
      where: { id },
    });
    if (!existing) {
      throw new NotFoundException(`未找到 ID 为「${id}」的模型配置`);
    }

    const activated = await prisma.$transaction(async (tx) => {
      await tx.modelProviderConfig.updateMany({
        where: { id: { not: id }, isActive: true },
        data: { isActive: false },
      });

      return tx.modelProviderConfig.update({
        where: { id },
        data: {
          enabled: true,
          isActive: true,
        },
      });
    });

    this.applyRowToGateway(activated);
    return this.toPublicConfig(activated);
  }

  /**
   * Deactivates all persisted remote configurations and restores the zero-cost
   * deterministic local heuristic engine on `defaultModelGateway`.
   */
  public async deactivateRemote(): Promise<DeactivateRemoteResult> {
    await prisma.modelProviderConfig.updateMany({
      where: { isActive: true },
      data: { isActive: false },
    });

    defaultModelGateway.resetToLocalHeuristic();

    return {
      mode: 'local-heuristic',
      activeModeLabel: '本地确定性启发式引擎',
      message: '已切换回本地确定性启发式引擎',
      activeRuntime: defaultModelGateway.getActiveRuntimeMeta(),
    };
  }

  /**
   * Executes a live connectivity probe against an OpenAI-compatible
   * `/chat/completions` endpoint.
   *
   * When `configId` is provided:
   * - Loads missing `baseUrl`, `extraHeaders`, `timeoutMs`, and tier-specific
   *   model name from the persisted `ModelProviderConfig` row.
   * - Decrypts the stored `apiKeyEncrypted` automatically when `input.apiKey`
   *   is omitted or empty so operators can re-test saved configs safely.
   * - Persists `lastTestedAt`, `lastTestStatus`, `lastTestLatencyMs`, and
   *   `lastTestMessage` back onto the configuration row for auditability.
   */
  public async testConnection(
    input: TestModelConfigConnectionDto
  ): Promise<OpenAICompatibleConnectionTestResult> {
    let existing: ModelProviderConfig | null = null;
    if (input.configId && input.configId.trim().length > 0) {
      existing = await prisma.modelProviderConfig.findUnique({
        where: { id: input.configId.trim() },
      });
      if (!existing) {
        throw new NotFoundException(`未找到 ID 为「${input.configId}」的模型配置`);
      }
    }

    const tier = parseModelTier(input.tier);
    const baseUrl = (input.baseUrl?.trim() || existing?.baseUrl || '').trim();

    // Pick explicit model override first, otherwise resolve the selected tier model from DB
    const tierModel = existing
      ? tier === 'REASONING'
        ? existing.reasoningModel
        : tier === 'VISION'
          ? existing.visionModel
          : existing.economicalModel
      : '';
    const model = (input.model?.trim() || tierModel).trim();

    // Prefer explicit form API key if entered; otherwise decrypt saved DB ciphertext
    let apiKey = '';
    if (typeof input.apiKey === 'string' && input.apiKey.trim().length > 0) {
      apiKey = input.apiKey.trim();
    } else if (existing?.apiKeyEncrypted) {
      apiKey = decryptModelSecret(existing.apiKeyEncrypted);
    }

    const hasExplicitHeaders =
      input.extraHeaders !== undefined || input.extraHeadersJson !== undefined;
    const extraHeaders = hasExplicitHeaders
      ? (parseExtraHeadersInput(
          input.extraHeaders !== undefined
            ? input.extraHeaders
            : input.extraHeadersJson
        ) ?? undefined)
      : (readStoredExtraHeaders(existing?.extraHeadersJson) ?? undefined);

    const timeoutMs =
      input.timeoutMs !== undefined
        ? parseBoundedInt(
            input.timeoutMs,
            '连接测试超时时间（ms）',
            MIN_TIMEOUT_MS,
            MAX_TIMEOUT_MS,
            15_000
          )
        : (existing?.timeoutMs ?? 15_000);

    const result = await testOpenAICompatibleConnection({
      baseUrl,
      apiKey,
      model,
      extraHeaders,
      timeoutMs,
    });

    // Persist connectivity telemetry on the backing row when testing a saved config
    if (existing) {
      await prisma.modelProviderConfig.update({
        where: { id: existing.id },
        data: {
          lastTestedAt: new Date(),
          lastTestStatus: result.ok ? 'SUCCESS' : 'FAILED',
          lastTestLatencyMs: result.latencyMs,
          lastTestMessage: result.message,
        },
      });
    }

    return result;
  }

  /**
   * Decrypts a persisted `ModelProviderConfig` row and hot-reloads
   * `defaultModelGateway` with its endpoint, tier models, headers, and budget.
   */
  private applyRowToGateway(
    row: ModelProviderConfig,
    plaintextKeyOverride?: string
  ): void {
    const providerKind = parseProviderKind(row.providerKind, 'openai');
    const apiKey =
      plaintextKeyOverride !== undefined
        ? plaintextKeyOverride
        : row.apiKeyEncrypted
          ? decryptModelSecret(row.apiKeyEncrypted)
          : '';
    const extraHeaders = readStoredExtraHeaders(row.extraHeadersJson) ?? undefined;

    defaultModelGateway.applyRuntimeConfig({
      configId: row.id,
      name: row.name,
      providerKind,
      baseUrl: row.baseUrl,
      apiKey,
      models: {
        REASONING: row.reasoningModel,
        ECONOMICAL: row.economicalModel,
        VISION: row.visionModel,
      },
      extraHeaders,
      timeoutMs: row.timeoutMs,
      maxTotalTokens: row.maxTotalTokens,
      fallbackToLocal: row.fallbackToLocal,
    });
  }
}

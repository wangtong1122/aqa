/**
 * @fileoverview AQA 管理控制台领域模型与前后端契约类型定义
 * Domain Models & Platform API Contract Types for AQA Console Web.
 *
 * 与后端 `@aqa/platform-api` REST 响应及 Prisma 30 表模型保持强类型对齐，
 * 涵盖项目纳管、业务知识图谱、双轨业务规则、Unified Test DSL、8 层独立验证 Oracle、
 * 自主探索状态图、18 字段缺陷证据链、历史缺陷防复发记忆库、安全与公司合规引擎、
 * 14 维覆盖率、质量进化、风险热点、多智能体网关及 OpenAI 兼容模型配置中心。
 */

/**
 * 标准平台 API 统一响应信封结构。
 * Standard API response envelope returned by all JSON endpoints of `@aqa/platform-api`.
 */
export interface ApiEnvelope<T = unknown> {
  /** 请求是否成功执行 */
  success: boolean;
  /** 成功时返回的业务载荷 */
  data?: T;
  /** 失败时返回的可读错误信息 */
  error?: string;
  /** 可选的分页或追踪元数据 */
  meta?: Record<string, unknown>;
}

/**
 * 6 态严格测试判定枚举（禁止缺失数据时静默返回 PASSED）。
 * Strict 6-state Test Verdict enum enforced by Independent Test Oracle Engine.
 */
export type TestVerdict =
  | 'PASSED'
  | 'FAILED'
  | 'INCONCLUSIVE'
  | 'BLOCKED'
  | 'INFRA_ERROR'
  | 'FLAKY';

/**
 * 发布门禁三态裁决枚举。
 * Three-state Release Gate verdict produced by `aqa release-check`.
 */
export type ReleaseVerdict = 'ALLOW' | 'WARN' | 'BLOCK';

/**
 * 缺陷严重等级枚举（P0 CRITICAL -> INFO）。
 * Defect severity level enum.
 */
export type Severity = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | 'INFO';

/**
 * 缺陷生命周期与分诊流转状态枚举。
 * Defect triage & workflow lifecycle statuses supported by `PATCH /api/v1/defects/:defectId`.
 */
export type DefectStatus =
  | 'OPEN'
  | 'TRIAGED'
  | 'CONFIRMED'
  | 'IN_PROGRESS'
  | 'FIXED'
  | 'REGRESSION_ADDED'
  | 'FALSE_POSITIVE'
  | 'WONT_FIX'
  | 'DUPLICATE';

/**
 * 缺陷来源枚举（区分自主测试发现、人工录入历史故障与批量导入）。
 * Provenance source enum for persisted Defect records.
 */
export type DefectSource = 'AUTO' | 'MANUAL' | 'IMPORTED';

/**
 * 缺陷模式来源枚举（区分内置 10 大模式、人工沉淀自定义模式与缺陷自动习得模式）。
 * Provenance source enum for DefectPattern records.
 */
export type DefectPatternSource = 'CANONICAL' | 'MANUAL' | 'LEARNED';

/**
 * 安全与企业合规六大审计领域枚举。
 * Six enterprise security and corporate compliance audit domains.
 */
export type SecurityDomain =
  | 'PRIVILEGE_ESCALATION'
  | 'CRYPTO_STANDARD'
  | 'DATA_PRIVACY'
  | 'CORPORATE_GOVERNANCE'
  | 'API_SECURITY'
  | 'AI_SECURITY';

/**
 * 安全合规规则可执行检测引擎类型枚举。
 * Eight executable check mechanisms supported by SecurityComplianceRule.
 */
export type SecurityCheckKind =
  | 'RBAC_MATRIX'
  | 'CRYPTO_STATIC'
  | 'CRYPTO_RUNTIME'
  | 'PII_SCAN'
  | 'SQL_SCHEMA'
  | 'HTTP_HEADER_RUNTIME'
  | 'CODE_REGEX'
  | 'CUSTOM';

/**
 * 安全与合规单项及整批次三态裁决枚举。
 * Three-state security audit verdict (`PASS | WARN | FAIL`).
 */
export type SecurityAuditVerdict = 'PASS' | 'WARN' | 'FAIL';

/**
 * 安全合规规则四级严重度枚举。
 * Four-tier actionable severity level for security rules and findings.
 */
export type SecuritySeverity = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';

/**
 * 风险评估等级枚举。
 * Risk level classification returned by `RiskEngine`.
 */
export type RiskLevel = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';

/**
 * 业务功能节点质量健康四态枚举。
 * Four-state Feature Health enum displayed in Business Map quality tree.
 */
export type FeatureHealth =
  | 'VERIFIED'
  | 'BLIND_SPOT'
  | 'HAS_DEFECTS'
  | 'UNCONFIRMED_RULE';

/**
 * 自主测试批次执行模式枚举。
 * Supported autonomous test execution modes.
 */
export type RunMode =
  | 'FULL'
  | 'SMOKE'
  | 'REGRESSION'
  | 'EXPLORATORY'
  | 'PR_GATE'
  | 'CHANGE_IMPACT'
  | 'SECURITY'
  | 'CHAOS'
  | 'MUTATION'
  | 'AI_EVAL'
  | 'PROMPT_DRIVEN';

/**
 * 8 大自主探索用户画像枚举。
 * Eight autonomous UI/API exploration personas.
 */
export type ExplorationPersona =
  | 'FIRST_TIME_USER'
  | 'POWER_USER'
  | 'IMPATIENT_USER'
  | 'CHAOS_MONKEY'
  | 'SECURITY_TESTER'
  | 'TENANT_BOUNDARY_PROBE'
  | 'CONCURRENT_OPERATOR'
  | 'MOBILE_DEGRADED_USER';

/**
 * 8 层独立验证 Oracle 层级枚举。
 * Canonical 8 layers of the Independent Test Oracle Engine.
 */
export type OracleLayer =
  | 'UI'
  | 'API'
  | 'CONTRACT'
  | 'DATABASE'
  | 'EVENT_CACHE'
  | 'BUSINESS_INVARIANT'
  | 'SECURITY_PERMISSION'
  | 'AI_SEMANTIC';

/**
 * 模型网关三级路由层级枚举。
 * Three-tier Model Gateway routing tiers.
 */
export type ModelTier = 'REASONING' | 'ECONOMICAL' | 'VISION';

/**
 * 平台健康检查响应载荷 (`GET /api/v1/health`)。
 * Platform API health status including PostgreSQL & Redis connectivity.
 */
export interface HealthData {
  status: string;
  db?: string;
  redis?: string;
  timestamp?: string;
}

/**
 * 被测项目关联代码仓库实体。
 * Connected source code repository metadata.
 */
export interface RepositoryItem {
  id: string;
  projectId: string;
  name: string;
  localPath: string;
  remoteUrl?: string | null;
  branch: string;
  language?: string | null;
  framework?: string | null;
  scanPathsJson?: string[] | null;
  excludePathsJson?: string[] | null;
  lastScannedAt?: string | null;
  lastCommitSha?: string | null;
  version?: number;
}

/**
 * 被测项目运行环境配置实体。
 * Target runtime environment configuration (Web URL, API Base URL, read-only guard, DB Oracle).
 */
export interface EnvironmentItem {
  id: string;
  projectId: string;
  name: string;
  description?: string | null;
  baseUrl?: string | null;
  apiBaseUrl?: string | null;
  readOnly: boolean;
  headersJson?: Record<string, unknown> | null;
  variablesJson?: Record<string, unknown> | null;
  authConfigJson?: Record<string, unknown> | null;
  dbConfigJson?: Record<string, unknown> | null;
  isActive: boolean;
}

/**
 * 被测业务系统项目实体。
 * Onboarded target system project record.
 */
export interface ProjectItem {
  /** 项目主键 ID (cuid) */
  id: string;
  /** 唯一短标识 Slug（用于 CLI `--project` 与报告文件名） */
  slug: string;
  /** 项目展示名称 */
  name: string;
  /** 业务背景与测试目标说明 */
  description?: string | null;
  /** 所属业务领域（如 `finops`、`erp`、`crm`） */
  domain?: string | null;
  /** 原始 Target Profile YAML 文本 */
  profileYaml?: string | null;
  /** 解析后的 Target Profile JSON 对象（含 actors、databases 等） */
  profileJson?: Record<string, unknown> | null;
  /** 项目分类标签 */
  tagsJson?: string[] | null;
  /** 配置乐观锁版本号 */
  version: number;
  /** 创建时间 ISO 字符串 */
  createdAt: string;
  /** 最近更新时间 ISO 字符串 */
  updatedAt: string;
  /** 关联代码仓库列表 */
  repositories?: RepositoryItem[];
  /** 关联运行环境列表 */
  environments?: EnvironmentItem[];
  /** Prisma 聚合计数（仓库/环境/规则/用例数） */
  _count?: Record<string, number>;
}

/**
 * 质量驾驶舱核心统计计数。
 * Aggregated quality counters shown on the Cockpit KPI strip.
 */
export interface CockpitCounts {
  /** 已建模业务功能模块数 */
  features: number;
  /** 双轨业务规则总数 */
  rules: number;
  /** 已通过人工审批确认的规则数 */
  confirmedRules: number;
  /** 检出 EXPECTED vs ACTUAL 偏差的规则数 */
  driftCount: number;
  /** 已持久化并冻结哈希的 DSL 用例数 */
  testCases: number;
  /** 累计自主/回归执行批次数 */
  runs: number;
  /** 当前未关闭缺陷数 */
  openDefects: number;
  /** 当前 P0 致命级别未关闭缺陷数 */
  criticalDefects: number;
}

/**
 * 缺陷严重级别按批次/日期的趋势数据点。
 * Trend data point for defect severity distribution chart.
 */
export interface DefectTrendPoint {
  date?: string;
  label?: string;
  critical?: number;
  high?: number;
  medium?: number;
  low?: number;
  info?: number;
  total?: number;
  count?: number;
}

/**
 * 质量驾驶舱安全与合规态势概览摘要 (`cockpit.securityOverview`)。
 * Compact latest SecurityAuditRun overview embedded inside CockpitSummary.
 */
export interface CockpitSecurityOverview {
  /** 最新安全审计运行批次 ID */
  latestRunId?: string | null;
  /** 兼容别名：批次 ID */
  runId?: string | null;
  /** 兼容别名：主键 ID */
  id?: string | null;
  /** 最新综合安全合规得分 (0..100) */
  complianceScore?: number | null;
  /** 最新审计三态裁决 (`PASS | WARN | FAIL`) */
  verdict?: SecurityAuditVerdict | string | null;
  /** 总检查项数 */
  totalChecks?: number;
  /** 通过检查项数 */
  passedChecks?: number;
  /** 失败检查项数 */
  failedChecks?: number;
  /** 告警检查项数 */
  warningChecks?: number;
  /** 严重/高危失败发现数 */
  criticalFindings?: number;
  /** 最近一次安全审计时间戳 */
  auditedAt?: string | null;
  /** 兼容别名：记录创建时间 */
  createdAt?: string | null;
}

/**
 * 质量驾驶舱聚合响应载荷 (`GET /api/v1/cockpit/summary`)。
 * Cockpit overview payload aggregating score, release gate, counts, recent runs, coverage, and security overview.
 */
export interface CockpitSummary {
  project: ProjectItem | null;
  qualityScore: number;
  releaseVerdict: ReleaseVerdict;
  counts: CockpitCounts;
  recentRuns: TestRunItem[];
  defectTrend: DefectTrendPoint[];
  defectSeverityCounts?: Record<string, number>;
  coverageOverview: CoverageSnapshotItem | Record<string, number> | null;
  /** 最新安全与企业合规态势概览（无扫描记录时为 null） */
  securityOverview?: CockpitSecurityOverview | null;
  /** 累计历史缺陷记忆数（含人工录入与批量导入） */
  historicalDefectCount?: number;
}

/**
 * 风险因子多维拆解结构。
 * Multi-factor risk score breakdown produced by `@aqa/risk-engine`.
 */
export interface RiskFactorBreakdown {
  financialSensitivity?: number;
  rbacSensitivity?: number;
  changeImpact?: number;
  defectHistory?: number;
  unverifiedRules?: number;
  driftPenalty?: number;
  coverageGap?: number;
  [key: string]: number | undefined;
}

/**
 * 单条排序后的业务风险热点项。
 * Single ranked business risk hotspot item (Feature / API Endpoint / Business Entity).
 */
export interface RankedRiskItem {
  /** 目标节点/功能主键 ID */
  id: string;
  /** 风险对象类别（功能 / API 接口 / 业务实体） */
  kind: 'FEATURE' | 'API_ENDPOINT' | 'BUSINESS_ENTITY' | string;
  /** 风险对象可读名称 */
  name: string;
  /** 知识图谱唯一键或路由路径 */
  key: string;
  /** 综合风险评分 (0..100) */
  score: number;
  /** 风险等级分类 (`CRITICAL` | `HIGH` | `MEDIUM` | `LOW`) */
  level: RiskLevel | string;
  /** 多维风险因子分值拆解 */
  factors?: RiskFactorBreakdown;
  /** 人类可读的风险成因列表 */
  reasons?: string[];
  /** 关联源码文件路径集合 */
  filePaths?: string[];
  /** 是否受最近一次 Git Diff 代码变更直接或间接影响 */
  impactedByDiff?: boolean;
  /** 风险引擎推荐优先启用的测试生成策略 */
  recommendedStrategies?: string[];
  /** 可选的推荐验证行动建议文案 */
  recommendedAction?: string;
}

/**
 * 项目高风险业务热点分析报告 (`GET /api/v1/projects/:id/risks`)。
 * Project-level risk report returning overall risk score and ranked top hotspots.
 */
export interface ProjectRiskReport {
  /** 项目主键 ID */
  projectId: string;
  /** 项目整体聚合风险分 (0..100) */
  overallRiskScore: number;
  /** 项目整体风险等级 */
  overallRiskLevel: RiskLevel | string;
  /** 本次参与风险计算的 Git Diff 变更文件路径 */
  changedPaths?: string[];
  /** 知识图谱 BFS 传播命中的受影响节点总数 */
  impactedNodeCount?: number;
  /** 全量按风险分降序排列的风险项列表 */
  rankedItems: RankedRiskItem[];
  /** 业务功能维度风险子集 */
  features?: RankedRiskItem[];
  /** API 接口维度风险子集 */
  apis?: RankedRiskItem[];
  /** 领域实体维度风险子集 */
  entities?: RankedRiskItem[];
  /** 驾驶舱展示的 Top 10 最高风险热点列表 */
  topRisks: RankedRiskItem[];
  /** 风险报告生成时间戳 */
  generatedAt?: string;
}

/**
 * 模型网关供应商协议类型枚举。
 * Supported Model Gateway provider backend discriminators.
 */
export type ModelProviderKind = 'openai' | 'anthropic' | 'gemini' | 'local-heuristic';

/**
 * 模型网关实时运行态脱敏摘要（由后端 `defaultModelGateway.getActiveRuntimeMeta()` 返回）。
 * Sanitized runtime metadata for the currently active Model Gateway backend (never exposes keys).
 */
export interface ModelGatewayRuntimeMeta {
  /** 当前生效持久化配置的主键 ID（本地启发式模式时为空） */
  configId?: string | null;
  /** 当前生效持久化配置的展示名称 */
  configName?: string | null;
  /** 当前远程模型接口 Base URL */
  baseUrl?: string | null;
  /** 内存中是否已加载可用 API Key 凭据 */
  hasApiKey: boolean;
  /** 远程调用异常时是否自动回退到本地确定性启发式引擎 */
  fallbackToLocal: boolean;
  /** 当前激活的底层协议供应商类型 */
  providerKind: ModelProviderKind | string;
}

/**
 * 模型网关单层路由配置项。
 * Routing entry for a single Model Gateway tier (`REASONING` / `ECONOMICAL` / `VISION`).
 */
export interface ModelTierConfigItem {
  /** 模型能力档位枚举 (`REASONING` | `ECONOMICAL` | `VISION`) */
  tier: ModelTier | string;
  /** 后端返回的中文档位名称（如 强推理层 / 经济快速层 / 视觉多模态层） */
  label?: string;
  /** 当前档位生效的具体模型标识 */
  model: string;
  /** 所属底层协议供应商标识 */
  provider?: string;
  /** 当前路由模式 (`remote` | `local-heuristic`) */
  mode?: string;
  /** 可选回退模型名称 */
  fallbackModel?: string;
  /** 后端返回的中文能力定位说明 */
  purpose?: string;
  /** 兼容别名：档位职责说明 */
  description?: string;
  /** 按档位聚合的实时调用量与 Token 统计 */
  usage?: {
    requests?: number;
    totalTokens?: number;
    estimatedCostUsd?: number;
  };
}

/**
 * 模型网关 Provider 状态信息。
 * Provider configuration status inside `GET /api/v1/system/models`.
 */
export interface ModelProviderStatusItem {
  /** 协议类型键名 (`openai` | `anthropic` | `gemini` | `local-heuristic`) */
  kind?: string;
  /** 兼容主键别名 */
  id?: string;
  /** 供应商中文展示名称 */
  name: string;
  /** 是否已完成凭据或本地运行就绪配置 */
  configured: boolean;
  /** 当前是否处于激活路由状态 */
  active?: boolean;
  /** 运行模式 (`remote` | `local-heuristic`) */
  mode?: string;
  /** 当前生效接口基础地址（若已配置） */
  baseUrl?: string;
  /** 累计请求与 Token 用量统计 */
  usage?: {
    requests?: number;
    totalTokens?: number;
  };
}

/**
 * 模型网关 Token 预算与用量结构。
 * Token & cost budget meter state for Model Gateway.
 */
export interface ModelBudgetInfo {
  maxTotalTokens?: number;
  usedTokens?: number;
  totalTokens?: number;
  remainingTokens?: number;
  promptTokens?: number;
  completionTokens?: number;
  totalRequests?: number;
  maxRequests?: number;
  estimatedCostUsd?: number;
  maxCostUsd?: number;
  byTier?: Record<string, { requests?: number; totalTokens?: number; estimatedCostUsd?: number }>;
  [key: string]: unknown;
}

/**
 * 系统模型路由与预算内省响应 (`GET /api/v1/system/models`)。
 * System Model Gateway introspection payload with localized Chinese labels and runtime metadata.
 */
export interface SystemModelsInfo {
  /** 当前网关运行模式 (`remote` | `local-heuristic`) */
  mode?: string;
  /** 默认供应商协议键名 */
  defaultProvider?: string;
  /** 当前激活供应商协议键名 */
  activeProvider?: string;
  /** 当前激活供应商展示名称 */
  activeProviderName?: string;
  /** 兼容别名：当前运行模式 */
  activeMode?: string;
  /** 中文运行模式文案（如 远程大模型接口 / 本地确定性启发式引擎） */
  activeModeLabel?: string;
  /** 当前激活持久化模型配置主键 ID */
  activeConfigId?: string | null;
  /** 当前激活持久化模型配置名称 */
  activeConfigName?: string | null;
  /** 当前激活远程模型接口 Base URL */
  activeBaseUrl?: string | null;
  /** 当前激活远程模型脱敏 API Key */
  activeApiKeyMasked?: string | null;
  /** 脱敏后的实时运行态元数据 */
  activeRuntime?: ModelGatewayRuntimeMeta;
  /** 数据库中已保存的外部模型配置总数 */
  savedConfigsCount?: number;
  /** 失败是否自动回退到本地确定性启发式引擎 */
  fallbackToLocal?: boolean;
  /** 三档能力模型映射列表 */
  tiers: Record<string, ModelTierConfigItem | string | Record<string, unknown>> | ModelTierConfigItem[];
  /** 四大供应商就绪状态列表 */
  providers: ModelProviderStatusItem[] | Record<string, unknown>;
  /** Token 与成本预算监控状态 */
  budget: ModelBudgetInfo;
}

/**
 * 持久化 OpenAI 兼容模型配置记录（脱敏 DTO，绝不含明文或密文密钥字段）。
 * Public ModelProviderConfig DTO returned by `/api/v1/system/model-configs`.
 */
export interface ModelProviderConfigRecord {
  /** 配置记录主键 ID */
  id: string;
  /** 面向运维与测试人员的配置展示名称 */
  name: string;
  /** 底层协议类型 (`openai` | `anthropic` | `gemini`) */
  providerKind: ModelProviderKind | string;
  /** 模型网关基础地址 Base URL */
  baseUrl: string;
  /** 脱敏展示后的 API Key（如 sk-****1234） */
  apiKeyMasked?: string | null;
  /** 是否已在服务端 AES-256-GCM 加密持久化 API Key */
  hasApiKey: boolean;
  /** 强推理档位模型标识 (`REASONING`) */
  reasoningModel: string;
  /** 经济快速档位模型标识 (`ECONOMICAL`) */
  economicalModel: string;
  /** 视觉多模态档位模型标识 (`VISION`) */
  visionModel: string;
  /** 可选自定义 HTTP 请求头 JSON 键值对 */
  extraHeadersJson?: Record<string, string> | null;
  /** 单次请求超时时间（毫秒） */
  timeoutMs: number;
  /** 单任务 Token 预算上限 */
  maxTotalTokens: number;
  /** 远程调用失败时是否自动回退本地启发式引擎 */
  fallbackToLocal: boolean;
  /** 配置是否处于启用状态 */
  enabled: boolean;
  /** 是否为当前全局生效的模型配置 */
  isActive: boolean;
  /** 最近一次连通性探针执行时间 */
  lastTestedAt?: string | null;
  /** 最近一次连通性探针结果 (`SUCCESS` | `FAILED`) */
  lastTestStatus?: string | null;
  /** 最近一次连通性探针耗时（毫秒） */
  lastTestLatencyMs?: number | null;
  /** 最近一次连通性探针中文诊断摘要 */
  lastTestMessage?: string | null;
  /** 记录创建时间 */
  createdAt?: string;
  /** 记录最近更新时间 */
  updatedAt?: string;
}

/**
 * OpenAI 兼容网关一键预设模板。
 * Curated OpenAI-compatible gateway quick-fill preset returned by backend.
 */
export interface OpenAiPreset {
  /** 预设唯一标识 */
  id: string;
  /** 预设中文展示名称 */
  name: string;
  /** 默认协议类型 */
  providerKind: ModelProviderKind | string;
  /** 预设适用场景中文说明 */
  description: string;
  /** 推荐默认 Base URL */
  baseUrl: string;
  /** 推荐强推理档位模型名 */
  reasoningModel: string;
  /** 推荐经济快速档位模型名 */
  economicalModel: string;
  /** 推荐视觉多模态档位模型名 */
  visionModel: string;
  /** 是否通常需要提供 API Key（如 Ollama 本地为 false） */
  requiresApiKey: boolean;
  /** 推荐请求超时时间（毫秒） */
  timeoutMs: number;
  /** 推荐单任务 Token 预算上限 */
  maxTotalTokens: number;
}

/**
 * 模型配置列表与一键预设查询响应 (`GET /api/v1/system/model-configs`)。
 * Response payload containing saved configs, 7 Chinese presets, and active runtime info.
 */
export interface ModelConfigsListResponse {
  /** 已保存的模型配置列表 */
  configs: ModelProviderConfigRecord[];
  /** 7 套常用 OpenAI 兼容网关中文一键预设 */
  presets: OpenAiPreset[];
  /** 当前激活配置的 ID（本地启发式模式时为 null） */
  activeConfigId: string | null;
  /** 当前实时运行态脱敏元数据 */
  activeRuntime?: ModelGatewayRuntimeMeta;
}

/**
 * 新建或更新 OpenAI 兼容模型配置请求载荷 (`POST` / `PUT /api/v1/system/model-configs`)。
 * Create or update payload for ModelProviderConfig.
 */
export interface ModelProviderConfigPayload {
  /** 配置展示名称 */
  name: string;
  /** 协议类型（默认 openai） */
  providerKind?: ModelProviderKind | string;
  /** 模型接口基础地址 Base URL */
  baseUrl: string;
  /** 明文 API Key（编辑态留空或不传时服务端保留原加密密钥） */
  apiKey?: string;
  /** 强推理档位模型名 */
  reasoningModel: string;
  /** 经济快速档位模型名 */
  economicalModel: string;
  /** 视觉多模态档位模型名 */
  visionModel: string;
  /** 可选自定义 HTTP 请求头字典 */
  extraHeadersJson?: Record<string, string> | null;
  /** 请求超时毫秒数 */
  timeoutMs?: number;
  /** 单任务 Token 预算上限 */
  maxTotalTokens?: number;
  /** 失败是否自动回退本地启发式引擎 */
  fallbackToLocal?: boolean;
  /** 是否启用 */
  enabled?: boolean;
  /** 保存后是否立即热切换激活 */
  isActive?: boolean;
}

/**
 * 模型网关连通性实时探针请求载荷 (`POST /api/v1/system/model-configs/test`)。
 * Request body for live OpenAI-compatible endpoint connectivity probing.
 */
export interface ModelConnectionTestPayload {
  /** 已保存配置 ID（提供时可复用服务端解密密钥与默认参数） */
  configId?: string;
  /** 期望探测的模型能力档位 (`REASONING` | `ECONOMICAL` | `VISION`) */
  tier?: ModelTier | string;
  /** 待探测接口基础地址 Base URL */
  baseUrl?: string;
  /** 待探测临时 API Key（不传则优先使用 configId 已存加密密钥） */
  apiKey?: string;
  /** 指定探测的具体模型标识 */
  model?: string;
  /** 可选自定义 HTTP 请求头 */
  extraHeaders?: Record<string, string>;
  /** 探针超时毫秒数 */
  timeoutMs?: number;
}

/**
 * 模型网关连通性探针响应结果。
 * Structured Chinese diagnostic response from `/api/v1/system/model-configs/test`.
 */
export interface ModelConnectionTestResult {
  /** 探针是否成功收到合法的 Chat Completions 响应 */
  ok: boolean;
  /** 上游返回的 HTTP 状态码（网络层失败时为空） */
  statusCode?: number;
  /** 端到端往返耗时（毫秒） */
  latencyMs: number;
  /** 实际探测的模型名称 */
  model: string;
  /** 实际发起请求的完整接口地址 */
  endpoint: string;
  /** 探测成功时截取的模型回复预览 */
  replyPreview?: string;
  /** 面向控制台展示的中文成功或错误诊断文案 */
  message: string;
}

/**
 * 切换回本地确定性启发式模式响应 (`POST /api/v1/system/model-configs/deactivate-remote`)。
 * Response returned when reverting Model Gateway back to local deterministic heuristics.
 */
export interface DeactivateRemoteModelResult {
  /** 切换后的网关运行模式 (`local-heuristic`) */
  mode: string;
  /** 中文状态确认提示 */
  message: string;
}

/**
 * 逻辑智能体角色元数据 (`GET /api/v1/system/agents`)。
 * Logical agent role metadata with localized Chinese labels, read/write boundary, and frozen-expectation lock.
 */
export interface SystemAgentRoleInfo {
  id: string;
  role: string;
  displayName?: string;
  description?: string;
  tier: ModelTier | string;
  defaultTier?: ModelTier | string;
  /** 后端返回的所属档位中文标签 */
  tierLabel?: string;
  permissions: string[];
  /** 后端返回的授权权限中文标签列表 */
  permissionLabels?: string[];
  allowedPermissions?: string[];
  forbiddenPermissions?: string[];
  /** 后端返回的禁止权限中文标签列表 */
  forbiddenPermissionLabels?: string[];
  readOnly: boolean;
  independentExecution?: boolean;
  defaultSkills?: string[];
  frozenExpectationLocked?: boolean;
}

/**
 * 测试技能清单元数据 (`GET /api/v1/system/agents`)。
 * Testing skill manifest entry loaded from `qaq/skills/`.
 */
export interface SystemSkillInfo {
  id: string;
  name: string;
  description: string;
  version?: string;
  applicableRoles?: string[];
  /** 后端返回的适用智能体中文名称列表 */
  applicableRoleLabels?: string[];
  strategies?: string[];
  oracleLayers?: string[];
  checklist?: string[];
  tags?: string[];
  /** 后端返回的中文技能标签列表 */
  tagLabels?: string[];
}

/**
 * 多智能体与技能内省响应 (`GET /api/v1/system/agents`)。
 * Multi-agent role matrix and testing skills payload.
 */
export interface SystemAgentsInfo {
  agents: SystemAgentRoleInfo[];
  skills: SystemSkillInfo[];
  summary?: {
    totalAgents?: number;
    totalSkills?: number;
    allFrozenExpectationLocked?: boolean;
  };
}

/**
 * 业务地图树形功能节点。
 * Hierarchical feature/module quality tree node.
 */
export interface FeatureMapNode {
  id: string;
  name: string;
  slug?: string;
  type?: string;
  description?: string | null;
  owner?: string | null;
  health: FeatureHealth | string;
  riskScore: number;
  criticality?: string;
  pagesCount?: number;
  apisCount?: number;
  tablesCount?: number;
  rulesCount?: number;
  defectsCount?: number;
  routes?: string[];
  endpoints?: string[];
  linkedNodeIds?: string[];
  children?: FeatureMapNode[];
}

/**
 * 知识图谱节点实体。
 * Knowledge Graph node representing module, page, API, service, table, rule, or entity.
 */
export interface KnowledgeNodeItem {
  id: string;
  projectId?: string;
  nodeType: string;
  key: string;
  label: string;
  summary?: string | null;
  filePath?: string | null;
  symbolName?: string | null;
  propertiesJson?: Record<string, unknown> | null;
}

/**
 * 知识图谱有向依赖边实体。
 * Directed dependency edge inside the Knowledge Graph.
 */
export interface KnowledgeEdgeItem {
  id: string;
  fromNodeId: string;
  toNodeId: string;
  edgeType: string;
  weight?: number;
  propertiesJson?: Record<string, unknown> | null;
}

/**
 * 业务地图完整载荷 (`GET /api/v1/projects/:id/business-map`)。
 * Business Map payload combining feature quality tree and knowledge graph topology.
 */
export interface BusinessMapPayload {
  tree: FeatureMapNode[];
  nodes: KnowledgeNodeItem[];
  edges: KnowledgeEdgeItem[];
  summary: {
    totalFeatures?: number;
    verifiedCount?: number;
    blindSpotCount?: number;
    hasDefectsCount?: number;
    unconfirmedRuleCount?: number;
    nodeCount?: number;
    edgeCount?: number;
    [key: string]: unknown;
  };
}

/**
 * 双轨业务规则实体（EXPECTED 预期规格 vs ACTUAL 实际实现）。
 * Dual-track business rule record with drift and approval status.
 */
export interface BusinessRuleItem {
  id: string;
  projectId: string;
  requirementId?: string | null;
  entityId?: string | null;
  code: string;
  name: string;
  description?: string | null;
  expression?: string | null;
  sourceType: string;
  trustLevel: string;
  modelSide: 'EXPECTED' | 'ACTUAL' | string;
  approvalStatus: string;
  driftStatus: string;
  counterpartRuleId?: string | null;
  counterpartRule?: BusinessRuleItem | null;
  confidence: number;
  metadataJson?: Record<string, unknown> | null;
  version: number;
  createdAt?: string;
  updatedAt?: string;
}

/**
 * 业务实体模型记录。
 * Domain Business Entity model with schema and invariants.
 */
export interface BusinessEntityItem {
  id: string;
  name: string;
  description?: string | null;
  schemaJson?: Record<string, unknown> | unknown[] | null;
  invariantsJson?: unknown[] | null;
  sourceType: string;
  modelSide: string;
  version: number;
}

/**
 * 业务状态机模型记录。
 * Canonical State Machine model with states and allowed transitions.
 */
export interface StateMachineItem {
  id: string;
  name: string;
  description?: string | null;
  initialState: string;
  statesJson: unknown[];
  transitionsJson: unknown[];
  invariantsJson?: unknown[] | null;
  modelSide: string;
  version: number;
}

/**
 * RBAC 与多租户权限策略记录。
 * Permission policy model defining role, resource, actions, effect, and tenant scope.
 */
export interface PermissionPolicyItem {
  id: string;
  name: string;
  role: string;
  resource: string;
  actionsJson: string[] | unknown;
  effect: string;
  conditionsJson?: Record<string, unknown> | null;
  tenantScoped: boolean;
  modelSide: string;
  version: number;
}

/**
 * 业务功能域记录。
 * Domain Feature definition with criticality and mapped routes/endpoints.
 */
export interface FeatureItem {
  id: string;
  name: string;
  slug: string;
  description?: string | null;
  owner?: string | null;
  riskScore: number;
  criticality: string;
  routesJson?: string[] | null;
  endpointsJson?: string[] | null;
  version: number;
}

/**
 * 7 大业务模型聚合载荷 (`GET /api/v1/projects/:id/business-models`)。
 * Aggregated business models payload.
 */
export interface BusinessModelsPayload {
  entities: BusinessEntityItem[];
  stateMachines: StateMachineItem[];
  permissionPolicies: PermissionPolicyItem[];
  features: FeatureItem[];
}

/**
 * 测试用例结构化冻结断言项。
 * Structured frozen assertion attached to a TestCase.
 */
export interface TestAssertionItem {
  id: string;
  assertionKey: string;
  name?: string | null;
  type: string;
  priority: string;
  layer: string;
  target: string;
  expectedJson?: unknown;
  ruleId?: string | null;
  requirementId?: string | null;
  hardFail: boolean;
  configJson?: Record<string, unknown> | null;
}

/**
 * Unified Test DSL 测试用例实体。
 * Unified Test DSL case with compiled plan and SHA-256 frozen expectation hash.
 */
export interface TestCaseItem {
  /** 测试用例主键 ID */
  id: string;
  /** 所属项目 ID */
  projectId: string;
  /** 关联业务功能 ID */
  featureId?: string | null;
  /** 关联测试场景 ID */
  scenarioId?: string | null;
  /** 唯一用例业务编码（如 `TC_FINOPS_001` / `REG_...`） */
  code: string;
  /** 用例可读名称 */
  name: string;
  /** 用例测试目的与覆盖范围说明 */
  description?: string | null;
  /** Unified Test DSL 原始 YAML 文本 */
  dslYaml: string;
  /** 解析后的 Unified Test DSL JSON 对象 */
  dslJson: Record<string, unknown>;
  /** DSL 编译器产出的可执行计划结构 */
  compiledPlanJson?: Record<string, unknown> | null;
  /** 不可篡改的 SHA-256 冻结期望摘要（执行期由 Oracle 强制校验） */
  frozenExpectationHash: string;
  /** 所属 9 大测试生成策略枚举 */
  strategy: string;
  /** 用例优先级 (`P0` | `P1` | `P2`) */
  priority: string;
  /** 检索标签集合 */
  tagsJson?: string[] | null;
  /** 关联需求编码集合 */
  requirementsJson?: string[] | null;
  /** 关联业务规则编码集合 */
  rulesJson?: string[] | null;
  /** 是否为历史缺陷沉淀的永久回归用例 */
  isRegression: boolean;
  /** 资产启用状态 (`ACTIVE` | `ARCHIVED`) */
  status: string;
  /** 每次 PUT 更新自动递增的用例版本号 */
  version: number;
  /** 创建时间 */
  createdAt?: string;
  /** 最近更新时间 */
  updatedAt?: string;
  /** 结构化冻结断言清单 */
  assertions?: TestAssertionItem[];
  /** 关联功能域对象 */
  feature?: FeatureItem | null;
}

/**
 * 新建 DSL 测试用例请求载荷 (`POST /api/v1/projects/:id/test-cases`)。
 * Request body for creating a new DSL test case.
 */
export interface CreateTestCasePayload {
  dslYaml: string;
  code?: string;
  name?: string;
  description?: string;
}

/**
 * 更新 DSL 测试用例请求载荷 (`PUT /api/v1/test-cases/:caseId`)。
 * Request body for updating a DSL test case (bumps version & recalculates frozen hash).
 */
export interface UpdateTestCasePayload {
  dslYaml: string;
  name?: string;
  description?: string;
}

/**
 * DSL 语法与 Schema 校验结果 (`POST /api/v1/dsl/validate`)。
 * DSL validation response.
 */
export interface DslValidateResult {
  valid: boolean;
  errors?: Array<{ path?: string; message: string } | string>;
  warnings?: string[];
  parsed?: Record<string, unknown>;
  stepCount?: number;
  assertionCount?: number;
}

/**
 * DSL 编译产物与冻结期望摘要 (`POST /api/v1/dsl/compile`)。
 * DSL compilation response including deterministic SHA-256 frozen expectation hash.
 */
export interface DslCompileResult {
  compiledPlan?: Record<string, unknown>;
  plan?: Record<string, unknown>;
  frozenExpectationHash: string;
  stepCount?: number;
  assertionCount?: number;
  warnings?: string[];
}

/**
 * 单条冻结断言评估结果明细。
 * Individual frozen assertion evaluation detail produced by `TestOracleEngine`.
 */
export interface OracleAssertionResult {
  assertionId?: string;
  assertionKey?: string;
  name?: string;
  type?: string;
  layer: OracleLayer | string;
  priority: 'P0' | 'P1' | 'P2' | string;
  passed: boolean;
  verdict: TestVerdict | string;
  actual?: unknown;
  expected?: unknown;
  message?: string;
  ruleId?: string;
  requirementId?: string;
}

/**
 * 单个 Oracle 验证层的聚合结果统计。
 * Per-layer breakdown summary inside `oracleSummaryJson`.
 */
export interface OracleLayerBreakdownItem {
  layer: OracleLayer | string;
  total: number;
  passed: number;
  failed: number;
  inconclusive: number;
  verdict: TestVerdict | string;
}

/**
 * 8 层独立验证 Oracle 汇总结果 (`oracleSummaryJson`)。
 * Full 8-layer Oracle evaluation summary stored on `TestExecution`.
 */
export interface OracleSummary {
  /** 8 层综合聚合后的 6 态最终测试判定 */
  verdict?: TestVerdict | string;
  /** 通过断言总数 */
  passedCount?: number;
  /** 失败断言总数 */
  failedCount?: number;
  /** 因数据缺失或前置未产出导致的待定断言数 */
  inconclusiveCount?: number;
  /** P0 核心阻塞断言失败数 */
  p0FailedCount?: number;
  /** P1 重要断言失败数 */
  p1FailedCount?: number;
  /** P2 常规断言失败数 */
  p2FailedCount?: number;
  /** 执行期 SHA-256 冻结期望完整性校验是否通过 */
  frozenHashVerified?: boolean;
  /** Oracle 评估完成时间 */
  evaluatedAt?: string;
  /** 按 8 层验证通道汇总的通过/失败拆解列表 */
  layerBreakdown?: OracleLayerBreakdownItem[];
  /** 逐条冻结断言的预期 vs 实际比对明细 */
  assertionResults?: OracleAssertionResult[];
  [key: string]: unknown;
}

/**
 * 单条用例实时试跑结果 (`POST /api/v1/test-cases/:caseId/run`)。
 * Live single test case execution result returned by `runTestCase`.
 */
export interface SingleTestCaseRunResult {
  runId: string;
  execution?: TestExecutionItem | null;
  verdict: TestVerdict | string;
  stepExecutions: StepExecutionItem[];
  oracleSummary?: OracleSummary | null;
  evidenceUrls?: string[];
  durationMs?: number;
  errorMessage?: string;
}

/**
 * 证据产物实体（截图、录屏、Trace、日志等）。
 * Evidence artifact record linked to runs, executions, steps, or defects.
 */
export interface EvidenceItem {
  id: string;
  projectId?: string;
  testRunId?: string | null;
  testExecutionId?: string | null;
  stepExecutionId?: string | null;
  defectId?: string | null;
  kind: string;
  uri?: string | null;
  mimeType?: string | null;
  sha256?: string | null;
  sizeBytes?: number | null;
  summary?: string | null;
  contentJson?: Record<string, unknown> | null;
  createdAt?: string;
}

/**
 * 单步测试执行明细实体。
 * Step-level execution telemetry inside a TestExecution.
 */
export interface StepExecutionItem {
  id: string;
  testExecutionId?: string;
  stepIndex: number;
  stepId: string;
  action: string;
  runnerName?: string | null;
  verdict: TestVerdict | string;
  inputJson?: Record<string, unknown> | null;
  outputJson?: Record<string, unknown> | null;
  errorJson?: Record<string, unknown> | null;
  durationMs?: number | null;
  startedAt?: string | null;
  finishedAt?: string | null;
  evidences?: EvidenceItem[];
}

/**
 * 单条测试用例执行记录实体。
 * Test case execution record including steps, evidences, and 8-layer Oracle summary.
 */
export interface TestExecutionItem {
  id: string;
  testRunId: string;
  testCaseId: string;
  verdict: TestVerdict | string;
  runnerName?: string | null;
  frozenExpectationHash?: string | null;
  frozenHashVerified: boolean;
  durationMs?: number | null;
  retries: number;
  variablesJson?: Record<string, unknown> | null;
  oracleSummaryJson?: OracleSummary | Record<string, unknown> | null;
  errorMessage?: string | null;
  startedAt?: string | null;
  finishedAt?: string | null;
  testCase?: {
    id: string;
    code: string;
    name: string;
    strategy?: string;
    priority?: string;
  } | null;
  stepExecutions?: StepExecutionItem[];
  evidences?: EvidenceItem[];
}

/**
 * 自主探索发现的 UI/业务状态指纹节点。
 * Explored state fingerprint node captured by `AutonomousExplorationEngine`.
 */
export interface ExploredStateNode {
  fingerprint: string;
  canonicalRoute: string;
  url?: string;
  title?: string;
  actorRole?: string;
  discoveredByPersona?: ExplorationPersona | string;
  depth?: number;
  controlCount?: number;
  screenshotPath?: string;
  evidenceId?: string;
  visitedCount?: number;
}

/**
 * 自主探索状态转移有向边。
 * Directed state transition edge produced when an explorer executes a UI action.
 */
export interface ExploredTransitionEdge {
  fromFingerprint: string;
  toFingerprint: string;
  actionLabel: string;
  selector?: string;
  persona?: ExplorationPersona | string;
  score?: number;
}

/**
 * 自主探索捕获异常的标准分类枚举（覆盖权限越权、业务规则、路由、接口、AI 语义与前端运行时故障）。
 * Canonical anomaly kinds detected by autonomous exploration probes and LLM semantic auditors.
 */
export type ExplorationAnomalyKind =
  | 'RBAC_VIOLATION'
  | 'BUSINESS_RULE_VIOLATION'
  | 'ROUTE_NOT_FOUND'
  | 'HTTP_4XX_ERROR'
  | 'LLM_SEMANTIC_DEFECT'
  | 'CONSOLE_ERROR'
  | 'PAGE_ERROR'
  | 'HTTP_5XX'
  | 'BLANK_SCREEN'
  | 'UI_ERROR_OVERLAY'
  | 'UI_NAN_OR_UNDEFINED';

/**
 * 单模型或单档位的 LLM 调用与 Token 消耗分项统计。
 * Per-model or per-tier LLM invocation and token consumption metrics.
 */
export interface RunLlmUsageBucket {
  /** 累计调用次数 */
  calls: number;
  /** 累计消耗总 Token 数 */
  totalTokens: number;
  /** 可选输入提示词 Token 数 */
  promptTokens?: number;
  /** 可选输出补全 Token 数 */
  completionTokens?: number;
  /** 可选估算费用（美元） */
  estimatedCostUsd?: number;
}

/**
 * 单次测试执行批次的大模型驱动与 Token 消耗汇总（`runDetail.llmUsage` 或 `summaryJson.llmUsage`）。
 * Run-level LLM gateway telemetry summarizing remote calls, local fallbacks, tokens, and breakdowns.
 */
export interface RunLlmUsageSummary {
  /** 当前批次是否启用大模型驱动能力 */
  enabled: boolean;
  /** 大模型决策与审页总调用次数（含远程与兜底） */
  calls: number;
  /** 实际命中远程大模型网关的成功调用次数 */
  remoteCalls: number;
  /** 远程异常或未配置时回退至本地启发式引擎的次数 */
  fallbackCalls: number;
  /** 累计 Prompt 输入 Token 数 */
  promptTokens: number;
  /** 累计 Completion 输出 Token 数 */
  completionTokens: number;
  /** 累计总 Token 消耗量 */
  totalTokens: number;
  /** 可选累计估算费用（美元） */
  estimatedCostUsd?: number;
  /** 按具体模型标识（如 deepseek-v4-pro / deepseek-v4-flash）拆分的用量字典 */
  byModel?: Record<string, RunLlmUsageBucket>;
  /** 按网关三档路由（REASONING / ECONOMICAL / VISION）拆分的用量字典 */
  byTier?: Record<string, RunLlmUsageBucket>;
}

/**
 * 自主探索单步 AI 推理决策或页面语义审页洞察类型枚举。
 * Discriminator for LLM exploration insight records (`PLANNING` vs `SEMANTIC_AUDIT`).
 */
export type ExplorationLlmInsightKind = 'PLANNING' | 'SEMANTIC_AUDIT';

/**
 * 自主探索单步 AI 规划决策或语义审页记录（`runDetail.llmInsights` 或 `summaryJson.llmInsights`）。
 * Structured record capturing one LLM planning decision or semantic page audit step.
 */
export interface ExplorationLlmInsight {
  /** 可选探索步骤序号（从 1 开始） */
  step?: number;
  /** 洞察记录类型：规划决策 (`PLANNING`) 或语义审页 (`SEMANTIC_AUDIT`) */
  kind: ExplorationLlmInsightKind | string;
  /** 执行该决策或审页时的前端规范路由 */
  route: string;
  /** 当前浏览器会话对应的测试登录角色 */
  actorRole: string;
  /** 实际调用的模型标识（如 deepseek-v4-pro / deepseek-v4-flash） */
  model: string;
  /** 可选底层模型供应商标识 */
  provider?: string;
  /** 本次调用是否降级回退至本地启发式引擎 */
  fallbackUsed?: boolean;
  /** 本次模型推理往返耗时（毫秒） */
  latencyMs: number;
  /** 可选本次输入 Prompt Token 数 */
  promptTokens?: number;
  /** 可选本次输出 Completion Token 数 */
  completionTokens?: number;
  /** 本次调用总 Token 消耗 */
  totalTokens: number;
  /** AI 推理结论、路径选择理由或页面语义审计摘要 */
  summary: string;
  /** 语义审页本次检出的缺陷/异常条数 */
  findingsCount?: number;
  /** 记录产生时间戳（ISO 字符串） */
  timestamp?: string;
}

/**
 * 自主探索过程捕获的运行时与 AI 语义异常明细。
 * Runtime and LLM-audited anomaly detected during autonomous UI/API exploration.
 */
export interface ExplorationAnomalyItem {
  /** 可选异常唯一标识 */
  id?: string;
  /** 捕获该异常的探索用户画像 */
  persona?: ExplorationPersona | string;
  /** 异常发生页面的状态指纹 */
  stateFingerprint?: string;
  /** 异常发生的前端页面路由或接口路径 */
  route?: string;
  /** 异常分类枚举（涵盖权限越权、业务规则、404/4xx/5xx、AI 语义缺陷与前端运行时异常） */
  kind: ExplorationAnomalyKind | string;
  /** 严重度等级 (`CRITICAL`..`INFO`) */
  severity: Severity | string;
  /** 可选异常简明标题（常见于 AI 语义审计或越权违规发现） */
  title?: string;
  /** 异常详细现象描述 */
  message: string;
  /** 触发该异常时的登录账号角色标识 */
  actorRole?: string;
  /** 检出该异常的大模型标识（非空时表明由 LLM 语义审页或协同发现） */
  llmModel?: string;
  /** AI 或规则探针给出的修复建议 */
  remediation?: string;
  /** 异常判定置信度（0..1 或 0..100） */
  confidence?: number;
  /** 命中的业务规则或安全规范编码 */
  ruleCode?: string;
  /** 已同步落库到缺陷中心的缺陷主键 ID（若已自动入库） */
  defectId?: string;
  /** 标记该异常是否已自动晋升为缺陷中心记录 */
  promotedToDefect?: boolean;
  /** 关联失败截图本地路径 */
  screenshotPath?: string;
  /** 关联持久化证据产物 ID */
  evidenceId?: string;
  /** 捕获时间戳 */
  timestamp?: string;
}

/**
 * 自主探索状态图结构 (`TestRunItem.explorationGraph`)。
 * Autonomous exploration state graph persisted on `EXPLORATORY` test runs.
 */
export interface ExplorationGraph {
  /** 已遍历去重的状态指纹节点列表 */
  states: ExploredStateNode[];
  /** 状态间的有向交互转移边列表 */
  transitions: ExploredTransitionEdge[];
  /** 探索期间捕获的运行时与 AI 语义异常列表 */
  anomalies: ExplorationAnomalyItem[];
}

/**
 * 与执行批次关联的已入库缺陷摘要条目（由 `GET /api/v1/test-runs/:runId` 返回）。
 * Compact defect summary linked to a test run for quick Defect Center navigation.
 */
export interface TestRunLinkedDefect {
  /** 缺陷主键 ID */
  id: string;
  /** 缺陷摘要标题 */
  title: string;
  /** 严重等级 */
  severity: Severity | string;
  /** 缺陷分类 */
  category: string;
  /** 分诊状态 */
  status: DefectStatus | string;
}

/**
 * 实时执行事件流条目（通过 SSE 或历史查询获取，支持 `LLM_DECISION` 与 `LLM_SEMANTIC_AUDIT`）。
 * Execution event record streamed over SSE (`/api/v1/test-runs/:runId/stream`).
 */
export interface ExecutionEventItem {
  id: string;
  testRunId: string;
  testExecutionId?: string | null;
  eventType: string;
  source: string;
  level: string;
  message: string;
  payloadJson?: Record<string, unknown> | null;
  timestamp: string;
}

/**
 * 测试执行批次基础实体（列表与详情共用基类）。
 * Test run aggregate with executions, live events, evidences, optional exploration graph, and LLM telemetry.
 */
export interface TestRunItem {
  id: string;
  projectId: string;
  mode: string;
  prompt?: string | null;
  budgetJson?: Record<string, unknown> | null;
  status: string;
  summaryJson?: Record<string, unknown> | null;
  explorationGraph?: ExplorationGraph | null;
  /** 顶层便捷字段：当前批次的大模型驱动与 Token 消耗汇总 */
  llmUsage?: RunLlmUsageSummary | null;
  /** 顶层便捷字段：当前批次的 AI 探索规划决策与语义审页记录列表 */
  llmInsights?: ExplorationLlmInsight[] | null;
  /** 当前批次自动归档至缺陷中心的关联缺陷摘要列表 */
  defects?: TestRunLinkedDefect[];
  triggeredBy?: string | null;
  startedAt?: string | null;
  finishedAt?: string | null;
  createdAt: string;
  updatedAt?: string;
  executions?: TestExecutionItem[];
  events?: ExecutionEventItem[];
  evidences?: EvidenceItem[];
  _count?: Record<string, number>;
}

/**
 * 单个测试执行批次完整详情实体 (`GET /api/v1/test-runs/:runId`)。
 * Full test run detail payload returned by `GET /api/v1/test-runs/:runId`.
 */
export interface TestRunDetail extends TestRunItem {
  /** 顶层便捷字段：大模型调用与 Token 消耗统计 */
  llmUsage?: RunLlmUsageSummary | null;
  /** 顶层便捷字段：AI 规划决策与语义审页逐条记录 */
  llmInsights?: ExplorationLlmInsight[] | null;
  /** 本批次已入库缺陷列表 */
  defects?: TestRunLinkedDefect[];
}

/**
 * 缺陷分诊历史记录项。
 * Single triage audit entry recorded on defect status/severity transitions.
 */
export interface DefectTriageHistoryEntry {
  status?: string;
  severity?: string;
  triageNote?: string;
  assignee?: string;
  updatedAt?: string;
  updatedBy?: string;
}

/**
 * 缺陷分诊更新请求载荷 (`PATCH /api/v1/defects/:defectId`)。
 * Request body for updating defect triage workflow status, severity, assignee, and note.
 */
export interface DefectTriagePayload {
  status?: DefectStatus | string;
  severity?: Severity | string;
  triageNote?: string;
  assignee?: string;
}

/**
 * 缺陷一键复现与回归验证结果 (`POST /api/v1/defects/:defectId/reverify`)。
 * Live defect reproduction / regression verification response.
 */
export interface DefectReverifyResult {
  defect?: DefectItem;
  verdict: TestVerdict | string;
  passed: boolean;
  executionId?: string;
  assertionResults?: OracleAssertionResult[];
  autoSuggestedStatus?: DefectStatus | string;
  message?: string;
}

/**
 * 同类缺陷全项目风险扫描目标项。
 * Discovered homologous risk target returned by `scanHomologousDefects`.
 */
export interface HomologousRiskTarget {
  id?: string;
  name?: string;
  key?: string;
  type?: string;
  nodeType?: string;
  filePath?: string;
  reason?: string;
  riskScore?: number;
  category?: string;
}

/**
 * 全项目同类风险扫描结果 (`POST /api/v1/projects/:id/defects/homologous-scan`)。
 * Homologous risk scan result including discovered targets and generated DSL risk probes.
 */
export interface HomologousScanResult {
  targets: Array<HomologousRiskTarget | string>;
  generatedCount: number;
  testCases: TestCaseItem[];
}

/**
 * 18 字段端到端缺陷证据链实体。
 * 18-field defect evidence chain record with deduplication & triage metadata.
 */
export interface DefectItem {
  /** 缺陷主键 ID */
  id: string;
  /** 所属项目 ID */
  projectId: string;
  /** 首次或最近一次触发该缺陷的测试批次 ID */
  testRunId?: string | null;
  /** 关联单条用例执行记录 ID */
  testExecutionId?: string | null;
  /** 归类匹配到的跨项目缺陷模式 ID */
  defectPatternId?: string | null;
  /** 确定性去重指纹 SHA-256（相同指纹触发去重合并与计数递增） */
  fingerprint: string;
  /** 缺陷摘要标题 */
  title: string;
  /** 缺陷详细现象描述 */
  description?: string | null;
  /** 10 类平台标准缺陷分类枚举 */
  category: string;
  /** 缺陷严重级别 (`CRITICAL`..`INFO`) */
  severity: Severity | string;
  /** 缺陷当前分诊与流转状态 */
  status: DefectStatus | string;
  /** 捕获该缺陷的 8 层 Oracle 验证层级 */
  oracleLayer?: string | null;
  /** 证据字段 1：冻结期望所定义的预期行为 */
  expectedBehavior?: string | null;
  /** 证据字段 2：运行时观测到的实际异常行为 */
  actualBehavior?: string | null;
  /** 证据字段 3：缩减前的原始失败步骤轨迹 */
  rawStepsJson?: unknown[] | Record<string, unknown> | null;
  /** 证据字段 4：Delta-Debugging 缩减后的最小复现 DSL YAML */
  shrunkReproDsl?: string | null;
  /** 证据字段 5：失败现场主截图 URI */
  screenshotUri?: string | null;
  /** 证据字段 6：失败现场录屏 URI */
  videoUri?: string | null;
  /** 证据字段 7：关联 API 请求/响应链路 Trace */
  apiTraceJson?: unknown;
  /** 证据字段 8：只读 DB Oracle 捕获的变更前后行级 Diff */
  dbDiffJson?: unknown;
  /** 证据字段 9：关联服务端异常堆栈日志片段 */
  serverLogSnippet?: string | null;
  /** 证据字段 10：全链路分布式 Trace ID */
  traceId?: string | null;
  /** 证据字段 11：知识图谱匹配出的疑似源码文件与符号列表 */
  suspectedCodeJson?: unknown;
  /** 证据字段 12：自动化根因诊断结论 */
  rootCause?: string | null;
  /** 证据字段 13：根因定位置信度 (0..1 或 0..100) */
  confidence: number;
  /** 证据字段 14：自动沉淀的永久回归用例 ID */
  regressionTestCaseId?: string | null;
  /** 关联永久回归用例摘要 */
  regressionTestCase?: {
    id: string;
    code: string;
    name: string;
  } | null;
  /** 关联跨项目缺陷模式摘要 */
  defectPattern?: {
    id: string;
    name?: string;
    occurrenceCount?: number;
  } | null;
  /** 去重合并后的累计发生次数（> 1 时在台账与抽屉高亮徽章） */
  occurrenceCount?: number;
  /** 最近一次人工分诊备注 */
  triageNote?: string | null;
  /** 缺陷责任指派人 */
  assignee?: string | null;
  /** 持久化分诊流转历史记录 */
  triageHistory?: DefectTriageHistoryEntry[];
  /** 证据字段 15：是否已经过独立复现/回归重跑验证 */
  reproducedVerified: boolean;
  /** 证据字段 16：本地一键复现 CLI 命令 (`aqa test --case ...`) */
  reproCommand?: string | null;
  /** 证据字段 17：受影响的测试角色与租户集合 */
  affectedActorsJson?: unknown;
  /** 证据字段 18：扩展证据 URI 与去重/分诊元数据载荷 */
  evidenceUrisJson?: unknown;
  /** 缺陷来源 (`AUTO` | `MANUAL` | `IMPORTED`) */
  source?: DefectSource | string;
  /** 历史缺陷报告人或提报工程师 */
  reportedBy?: string | null;
  /** 沉淀的防复发约束规则或检查护栏 */
  preventionRule?: string | null;
  /** 受影响的业务模块、微服务或路由域 */
  affectedModule?: string | null;
  /** 历史缺陷实际发生时间（ISO 时间戳或日期） */
  occurredAt?: string | null;
  /** 可选结构化扩展元数据 */
  metadataJson?: Record<string, unknown> | null;
  /** 关联证据产物实体列表 */
  evidences?: EvidenceItem[];
  /** 缺陷记录版本号 */
  version?: number;
  /** 首次发现时间戳 */
  createdAt: string;
  /** 最近更新时间戳 */
  updatedAt?: string;
}

/**
 * 14 维业务覆盖率快照实体。
 * 14-dimension coverage snapshot persisted in Postgres (`CoverageSnapshot`).
 */
export interface CoverageSnapshotItem {
  /** 覆盖快照主键 ID */
  id?: string;
  /** 所属项目 ID */
  projectId?: string;
  /** 触发该快照的测试批次 ID */
  testRunId?: string | null;
  /** 维度 1：需求覆盖率 */
  requirementCoverage?: number;
  /** 维度 2：业务规则覆盖率 */
  businessRuleCoverage?: number;
  /** 维度 3：业务实体/功能覆盖率 */
  entityCoverage?: number;
  /** 维度 4：状态机转换覆盖率 */
  stateTransitionCoverage?: number;
  /** 维度 5：权限策略与租户隔离覆盖率 */
  permissionPolicyCoverage?: number;
  /** 维度 6：API 接口契约覆盖率 */
  apiEndpointCoverage?: number;
  /** 维度 7：前端 UI 路由页面覆盖率 */
  uiRouteCoverage?: number;
  /** 维度 8：前端 UI 交互动作覆盖率 */
  uiInteractionCoverage?: number;
  /** 维度 9：数据边界与参数组合覆盖率 */
  dataBoundaryCoverage?: number;
  /** 维度 10：业务异常与错误路径覆盖率 */
  errorPathCoverage?: number;
  /** 维度 11：状态与并发竞态覆盖率 */
  concurrencyScenarioCoverage?: number;
  /** 维度 12：安全基线与历史缺陷回归覆盖率 */
  securityCheckCoverage?: number;
  /** 维度 13：代码分支与 Diff 变更影响覆盖率 */
  codeChangeImpactCoverage?: number;
  /** 维度 14：业务语义变异击杀得分 */
  mutationScore?: number;
  /** 14 维加权综合覆盖率总分 */
  overallScore?: number;
  /** 识别出的高优测试盲区明细列表 */
  blindSpotsJson?: BlindSpotItem[] | null;
  /** 含精确分母 (`covered` / `total`) 与 `dimensions` 字典的扩展详情 */
  detailsJson?: Record<string, unknown> | null;
  /** 快照生成时间 */
  createdAt?: string;
  [key: string]: unknown;
}

/**
 * 测试盲区条目实体。
 * Actionable testing blind spot identified by `CoverageCalculator`.
 */
export interface BlindSpotItem {
  id?: string;
  dimension?: string;
  category?: string;
  entityType?: string;
  entityId?: string;
  target?: string;
  name?: string;
  title?: string;
  priority?: string;
  severity?: string;
  riskScore?: number;
  reason?: string;
  description?: string;
  suggestedAction?: string;
  recommendation?: string;
}

/**
 * 覆盖率分析聚合载荷 (`GET /api/v1/projects/:id/coverage`)。
 * Coverage center payload with latest snapshot, historical trend, and blind spot list.
 */
export interface CoveragePayload {
  latest: CoverageSnapshotItem | null;
  history: CoverageSnapshotItem[];
  blindSpots: BlindSpotItem[];
}

/**
 * 一键补测盲区响应结果 (`POST /api/v1/projects/:id/coverage/fill-blind-spots`)。
 * Response payload after auto-generating targeted DSL cases for coverage blind spots.
 */
export interface FillBlindSpotsResult {
  generatedCount: number;
  testCases: TestCaseItem[];
  message?: string;
}

/**
 * 跨项目缺陷模式库实体。
 * Reusable cross-project defect pattern record (built-in canonical, manual, or learned).
 */
export interface DefectPatternItem {
  /** 模式主键 ID */
  id: string;
  /** 所属项目 ID */
  projectId?: string;
  /** 模式可读名称 */
  name: string;
  /** 唯一模式签名标识 */
  signature: string;
  /** 所属 10 类缺陷分类枚举 */
  category: string;
  /** 失效机制与触发前置条件描述 */
  description?: string | null;
  /** 根因定位复用模板 */
  rootCauseTemplate?: string | null;
  /** 防复发工程规范与测试护栏 */
  preventionRule?: string | null;
  /** 累计命中次数 */
  occurrenceCount: number;
  /** 最近一次命中时间 */
  lastSeenAt?: string | null;
  /** 模式来源 (`CANONICAL` 内置 | `MANUAL` 人工沉淀 | `LEARNED` 缺陷习得) */
  source?: DefectPatternSource | string;
  /** 是否启用参与缺陷分类、同类扫描与用例生成 */
  enabled?: boolean;
  /** 乐观锁版本号 */
  version?: number;
  /** 创建时间 */
  createdAt?: string;
  /** 更新时间 */
  updatedAt?: string;
  /** 扩展元数据（关键词、受影响模块、回归模板等） */
  metadataJson?: Record<string, unknown> | null;
}

/**
 * 单条语义变异体记录。
 * Individual business-semantic mutant evaluation entry.
 */
export interface MutantRecord {
  id?: string;
  mutantId?: string;
  name?: string;
  category?: string;
  operator?: string;
  type?: string;
  target?: string;
  location?: string;
  status?: 'KILLED' | 'SURVIVED' | 'TIMEOUT' | 'EQUIVALENT' | string;
  killedBy?: string;
  killedByTestIds?: string[];
  blindSpotReason?: string;
  reason?: string;
  description?: string;
}

/**
 * 变异自评运行批次实体 (`MutationRun`)。
 * Mutation self-evaluation run record.
 */
export interface MutationRunItem {
  id: string;
  projectId: string;
  testRunId?: string | null;
  targetScope: string;
  totalMutants: number;
  killedMutants: number;
  survivedMutants: number;
  timeoutMutants: number;
  equivalentMutants: number;
  mutationScore: number;
  mutantsJson?: MutantRecord[] | null;
  status: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  createdAt: string;
}

/**
 * 基准测试单类缺陷评测得分明细。
 * Per-category score entry inside `BenchmarkRun.metricsJson.categoryBreakdown`.
 */
export interface BenchmarkCategoryScore {
  category: string;
  seededCount: number;
  detectedCount: number;
  detectionRate: number;
  localizationHits?: number;
}

/**
 * 10 类植入缺陷基准评测指标结构 (`BenchmarkRun.metricsJson`)。
 * Structured metrics produced by `evaluateBenchmarkSuite` in `qaq/benchmark/`.
 */
export interface BenchmarkMetrics {
  /** 基准套件内植入的标准缺陷总数 */
  totalSeeded?: number;
  /** 成功匹配检出的真阳性植入缺陷数 (TP) */
  truePositives?: number;
  /** 未命中任何植入缺陷的误报数 (FP) */
  falsePositives?: number;
  /** 未被检出的漏报植入缺陷数 (FN) */
  falseNegatives?: number;
  /** 缺陷检出率 (`TP / totalSeeded * 100%`) */
  detectionRate?: number;
  /** 检出精确率 (`TP / (TP + FP) * 100%`) */
  precision?: number;
  /** 误报率 (`FP / (TP + FP) * 100%`) */
  falsePositiveRate?: number;
  /** 根因疑似源码模块命中准确率 */
  localizationAccuracy?: number;
  /** Delta-Debugging 最小复现步骤压缩得分 */
  reproMinimizationScore?: number;
  /** 复现验证通过率（兼容别名） */
  reproductionRate?: number;
  /** 加权基准综合得分 (`0.4*检测 + 0.25*精确 + 0.2*定位 + 0.15*复现`) */
  overallScore?: number;
  /** 10 类缺陷各自的分项检出率拆解 */
  categoryBreakdown?: BenchmarkCategoryScore[];
  [key: string]: unknown;
}

/**
 * 基准测试运行记录实体 (`BenchmarkRun`)。
 * Persisted seeded-defect benchmark evaluation run.
 */
export interface BenchmarkRunItem {
  id: string;
  projectId: string;
  name: string;
  suite: string;
  baselineScore?: number | null;
  currentScore: number;
  metricsJson?: BenchmarkMetrics | Record<string, unknown> | null;
  passed: boolean;
  notes?: string | null;
  createdAt: string;
}

/**
 * 质量进化中心聚合载荷 (`GET /api/v1/projects/:id/evolution`)。
 * Evolution center payload bundling defect patterns, mutation runs, and benchmark runs.
 */
export interface EvolutionPayload {
  defectPatterns: DefectPatternItem[];
  mutationRuns: MutationRunItem[];
  benchmarkRuns: BenchmarkRunItem[];
}

/**
 * 发布门禁决策记录实体 (`ReleaseDecision`)。
 * Release gate verdict record produced by `POST /api/v1/projects/:id/release-check`.
 */
export interface ReleaseDecisionItem {
  id: string;
  projectId: string;
  testRunId?: string | null;
  verdict: ReleaseVerdict | string;
  riskScore: number;
  reasonsJson?: unknown;
  blockingDefectsJson?: unknown;
  coverageSummaryJson?: Record<string, unknown> | null;
  ruleDriftSummaryJson?: Record<string, unknown> | null;
  decidedBy: string;
  decidedAt: string;
  createdAt?: string;
}

// -----------------------------------------------------------------------------
// 历史缺陷人工录入、批量导入与防复发闭环契约 (Historical Defect Memory Contracts)
// -----------------------------------------------------------------------------

/**
 * 人工录入历史缺陷请求载荷 (`POST /api/v1/projects/:id/defects`)。
 * Request payload for recording a historical defect into the recurrence-prevention closed loop.
 */
export interface ManualHistoricalDefectPayload {
  /** 历史缺陷标题 */
  title: string;
  /** 所属 10 类缺陷分类 */
  category: string;
  /** 严重级别 (`CRITICAL`..`INFO`) */
  severity: Severity | string;
  /** 历史缺陷状态（常见默认 `FIXED` 或 `OPEN`） */
  status?: DefectStatus | string;
  /** 来源标记（单条录入默认 `MANUAL`） */
  source?: DefectSource | string;
  /** 受影响业务模块 */
  affectedModule?: string;
  /** 受影响接口路径（如 `POST /api/v1/contracts`） */
  affectedEndpoint?: string;
  /** 兼容 shared-types 字段别名：受影响接口路径 */
  apiEndpoint?: string;
  /** 预期行为 */
  expectedBehavior: string;
  /** 实际故障现象 */
  actualBehavior: string;
  /** 根因复盘结论 */
  rootCause: string;
  /** 防复发规则与工程护栏 */
  preventionRule: string;
  /** 缺陷报告人 */
  reportedBy?: string;
  /** 历史发生时间（ISO 字符串或 YYYY-MM-DD） */
  occurredAt?: string;
  /** 可选自定义最小复现 DSL YAML */
  reproDslYaml?: string;
  /** 兼容 shared-types 字段别名：最小复现 DSL YAML */
  shrunkReproDsl?: string;
  /** 是否自动编译并沉淀永久回归用例 (`REG_*`) */
  autoGenerateRegression?: boolean;
  /** 是否自动沉淀为防复发缺陷模式 (`DefectPattern`) */
  autoCreatePattern?: boolean;
  /** 兼容 shared-types 字段别名：是否自动习得缺陷模式 */
  autoLearnPattern?: boolean;
  /** 是否自动触发全项目同类风险扫描 (`HOM_*`) */
  autoHomologousScan?: boolean;
}

/**
 * 人工录入历史缺陷闭环响应 (`POST /api/v1/projects/:id/defects`)。
 * Closed-loop response returning the persisted defect, pattern, regression case, and homologous probes.
 */
export interface ManualHistoricalDefectResult {
  /** 持久化或去重命中的缺陷实体 */
  defect: DefectItem;
  /** 自动沉淀或匹配到的防复发缺陷模式 */
  defectPattern?: DefectPatternItem | null;
  /** 自动编译生成的永久回归用例 (`REG_*`) */
  regressionTestCase?: TestCaseItem | null;
  /** 全项目同类风险扫描生成的探测用例 (`HOM_*`) */
  homologousCases?: TestCaseItem[];
  /** 是否命中已有指纹去重 */
  deduplicated?: boolean;
}

/**
 * 批量导入历史缺陷请求载荷 (`POST /api/v1/projects/:id/defects/import`)。
 * Supports either raw JSON/YAML text content or a structured array of manual defect items.
 */
export interface BatchImportDefectsPayload {
  /** 导入文本格式 (`json` | `yaml`) */
  format?: 'json' | 'yaml';
  /** JSON 或 YAML 原始文本内容 */
  content?: string;
  /** 结构化历史缺陷数组（与 `content` 二选一） */
  items?: ManualHistoricalDefectPayload[];
  /** 默认报告人 */
  defaultReportedBy?: string;
}

/**
 * 批量导入历史缺陷统计结果 (`POST /api/v1/projects/:id/defects/import`)。
 * Summary counts returned after bulk-importing historical defects.
 */
export interface BatchImportDefectsResult {
  /** 提交导入总条数 */
  total: number;
  /** 成功新增导入条数 */
  imported: number;
  /** 命中指纹去重条数 */
  deduplicated: number;
  /** 新增或更新的防复发模式数 */
  patternsCreated: number;
  /** 新编译生成的永久回归用例数 */
  regressionCasesGenerated: number;
  /** 新生成的同类风险探测用例数 */
  homologousCasesGenerated: number;
  /** 处理后的缺陷列表 */
  defects?: DefectItem[];
}

/**
 * 历史缺陷防复发闭环统计概览 (`GET /api/v1/projects/:id/defects/prevention-summary`)。
 * Aggregated recurrence-prevention telemetry strip displayed in DefectsView.
 */
export interface HistoricalDefectPreventionSummary {
  /** 历史缺陷总数（AI + 人工 + 导入） */
  totalHistoricalDefects: number;
  /** AI 自主测试发现的缺陷数 */
  autoDefects: number;
  /** 人工录入的历史缺陷数 */
  manualDefects: number;
  /** 批量导入的历史缺陷数 */
  importedDefects: number;
  /** 当前启用的防复发模式总数 */
  activePatterns: number;
  /** 人工沉淀的自定义防复发模式数 */
  manualPatterns: number;
  /** 已沉淀永久回归守护用例数 (`REG_*`) */
  regressionCasesCount: number;
  /** 永久回归用例验证通过率 (0..100 或 0..1) */
  regressionVerifiedPassRate: number;
  /** 全项目同类风险探测用例数 (`HOM_*`) */
  homologousCasesCount: number;
  /** 最近人工录入的历史缺陷摘要列表 */
  recentManualDefects: DefectItem[];
}

/**
 * 创建自定义防复发缺陷模式请求载荷 (`POST /api/v1/projects/:id/defect-patterns`)。
 * Request body for authoring a custom DefectPattern.
 */
export interface CustomDefectPatternPayload {
  /** 模式名称 */
  name: string;
  /** 可选唯一模式签名（省略时由后端自动派生） */
  signature?: string;
  /** 所属 10 类缺陷分类 */
  category: string;
  /** 模式机制说明 */
  description?: string;
  /** 根因分析模板 */
  rootCauseTemplate?: string;
  /** 防复发工程与测试规则 */
  preventionRule?: string;
  /** 是否立即启用 */
  enabled?: boolean;
  /** 关键词匹配提示 */
  keywords?: string[];
  /** 受影响模块提示 */
  affectedModules?: string[];
}

/**
 * 更新缺陷模式请求载荷 (`PATCH /api/v1/defect-patterns/:patternId`)。
 * Partial patch payload for toggling or editing an existing DefectPattern.
 */
export interface UpdateDefectPatternPayload {
  name?: string;
  category?: string;
  description?: string;
  rootCauseTemplate?: string;
  preventionRule?: string;
  enabled?: boolean;
}

// -----------------------------------------------------------------------------
// 安全与公司内部合规中心契约 (Security & Corporate Compliance Contracts)
// -----------------------------------------------------------------------------

/**
 * 可扩展安全与公司内部合规规范实体 (`SecurityComplianceRule`)。
 * Extensible corporate security & compliance rule persisted per project.
 */
export interface SecurityComplianceRuleRecord {
  /** 规范记录主键 ID */
  id: string;
  /** 所属项目 ID */
  projectId: string;
  /** 项目内唯一规则编码（如 `SEC-PRIV-001`、`CORP-CRYPTO-001`） */
  code: string;
  /** 规范中文名称 */
  name: string;
  /** 所属六大安全合规领域 */
  domain: SecurityDomain | string;
  /** 可执行检测引擎类型 */
  checkKind: SecurityCheckKind | string;
  /** 严重度等级 (`CRITICAL | HIGH | MEDIUM | LOW`) */
  severity: SecuritySeverity | string;
  /** 企业或行业规范条款出处（如 `公司数据安全加解密规范 §3.2`） */
  standardRef?: string | null;
  /** 详细合规要求与风险说明 */
  description?: string | null;
  /** 检测引擎专用配置 JSON（正则、弱算法清单、响应头断言、RBAC 规则等） */
  configJson: Record<string, unknown>;
  /** 面向研发的修复建议 */
  remediation?: string | null;
  /** 是否为系统内置 14 条基线规范（内置规范不可删除，仅可停用） */
  builtIn: boolean;
  /** 当前是否启用 */
  enabled: boolean;
  /** 规范配置版本号 */
  version: number;
  /** 创建时间 */
  createdAt?: string;
  /** 更新时间 */
  updatedAt?: string;
}

/**
 * 新建公司内部规范请求载荷 (`POST /api/v1/projects/:id/security/rules`)。
 * Request body for creating a custom corporate compliance rule.
 */
export interface SecurityComplianceRulePayload {
  code: string;
  name: string;
  domain: SecurityDomain | string;
  checkKind: SecurityCheckKind | string;
  severity: SecuritySeverity | string;
  standardRef?: string;
  description?: string;
  configJson: Record<string, unknown>;
  remediation?: string;
  enabled?: boolean;
}

/**
 * 更新公司内部规范请求载荷 (`PATCH /api/v1/security/rules/:ruleId`)。
 * Partial patch payload for updating or toggling a SecurityComplianceRule.
 */
export interface UpdateSecurityComplianceRulePayload {
  name?: string;
  domain?: SecurityDomain | string;
  checkKind?: SecurityCheckKind | string;
  severity?: SecuritySeverity | string;
  standardRef?: string;
  description?: string;
  configJson?: Record<string, unknown>;
  remediation?: string;
  enabled?: boolean;
}

/**
 * 单条安全与合规审计发现项 (`SecurityAuditRun.findingsJson[]`)。
 * Single check finding emitted by the Corporate Security & Compliance Engine.
 */
export interface SecurityFindingRecord {
  /** 发现记录唯一 ID */
  id?: string;
  /** 对应规范数据库 ID */
  ruleId?: string;
  /** 规范编码（如 `SEC-CRYPTO-001`） */
  ruleCode: string;
  /** 规范名称 */
  ruleName: string;
  /** 所属安全合规领域 */
  domain: SecurityDomain | string;
  /** 检测引擎类型 */
  checkKind: SecurityCheckKind | string;
  /** 严重度等级 */
  severity: SecuritySeverity | string;
  /** 单项审计结论 (`PASS | WARN | FAIL`) */
  status: SecurityAuditVerdict | string;
  /** 企业/行业规范条款出处 */
  standardRef?: string;
  /** 发现摘要标题 */
  title: string;
  /** 详细诊断说明 */
  description?: string;
  /** 实测证据或脱敏代码/响应片段 */
  evidence?: string;
  /** 统一文件/行号或接口位置摘要（兼容引擎 `location` 字段） */
  location?: string;
  /** 受检目标资源标识 */
  target?: string;
  /** 静态扫描命中的源码相对路径 */
  filePath?: string;
  /** 静态扫描命中的 1-based 行号 */
  lineNumber?: number;
  /** 兼容别名：行号 */
  line?: number;
  /** 工程修复建议 */
  remediation?: string;
  /** 运行时探测使用的角色/账号标识 */
  actorRole?: string;
  /** 运行时探测的 HTTP 方法与路径 */
  endpoint?: string;
  /** 运行时观测到的 HTTP 状态码 */
  httpStatus?: number;
  /** 扩展结构化诊断载荷 */
  metadata?: Record<string, unknown>;
}

/**
 * 分领域合规汇总条目 (`domainSummaries` / `domainBreakdown`)。
 * Per-domain compliance scorecard row.
 */
export interface SecurityDomainSummaryItem {
  domain: SecurityDomain | string;
  totalChecks: number;
  passedChecks: number;
  warningChecks: number;
  failedChecks: number;
  complianceScore: number;
  verdict: SecurityAuditVerdict | string;
}

/**
 * 越权测试矩阵单行单元格记录 (`角色 × 接口`)。
 * Single role-by-endpoint privilege escalation probe result in Tab 2 matrix.
 */
export interface SecurityRbacMatrixRow {
  /** 被测角色或账号 ID */
  actorId?: string;
  /** 兼容别名：角色名 */
  actorRole?: string;
  /** 兼容别名：角色标识 */
  role?: string;
  /** HTTP 请求方法 */
  method?: string;
  /** 目标接口路径 */
  url?: string;
  /** 兼容别名：接口路径 */
  endpoint?: string;
  /** 攻击类型（垂直越权 / 水平隔离 / 参数篡改 / 未鉴权） */
  attackType?: string;
  /** 预期 HTTP 状态码或期望拒绝策略 */
  expectedStatus?: string | number | number[];
  /** 预期是否应当拒绝 */
  expectedDenied?: boolean;
  /** 实测 HTTP 状态码 */
  actualStatus?: number | string;
  /** 兼容别名：实测状态码 */
  statusCode?: number;
  /** 兼容别名：HTTP 状态码 */
  httpStatus?: number;
  /** 是否拦截生效（通过为 true） */
  passed?: boolean;
  /** 判定状态 (`PASS | WARN | FAIL`) */
  status?: SecurityAuditVerdict | string;
  /** 关联规则编码 */
  ruleCode?: string;
  /** 实测证据或原因说明 */
  reason?: string;
  /** 证据详情 */
  evidence?: string;
}

/**
 * 静态加密/硬编码密钥扫描单条命中记录。
 * Weak crypto algorithm or hardcoded secret hit entry for Tab 3.
 */
export interface SecurityCryptoHit {
  filePath?: string;
  file?: string;
  line?: number;
  lineNumber?: number;
  algorithm?: string;
  kind?: string;
  type?: string;
  pattern?: string;
  severity?: SecuritySeverity | string;
  ruleCode?: string;
  snippet?: string;
  evidence?: string;
}

/**
 * 运行时敏感个人信息 (PII) 或原始单价泄露扫描条目。
 * Runtime PII / unmasked sensitive field exposure finding for Tab 3.
 */
export interface SecurityPiiLeakItem {
  endpoint?: string;
  url?: string;
  actorRole?: string;
  actorId?: string;
  field?: string;
  fieldType?: string;
  piiType?: string;
  kind?: string;
  severity?: SecuritySeverity | string;
  status?: SecurityAuditVerdict | string;
  snippet?: string;
  sample?: string;
  evidence?: string;
}

/**
 * 登录 Cookie `HttpOnly` / `Secure` 安全属性检测条目。
 * Runtime login cookie security flag verification entry.
 */
export interface SecurityCookieCheckItem {
  endpoint?: string;
  url?: string;
  cookieName?: string;
  name?: string;
  httpOnly?: boolean;
  secure?: boolean;
  sameSite?: string;
  passed?: boolean;
  status?: SecurityAuditVerdict | string;
  evidence?: string;
}

/**
 * 只读数据库口令摘要合规检测结果。
 * Read-only DB password-hash compliance verification summary.
 */
export interface SecurityDbPasswordCheck {
  checked?: boolean;
  table?: string;
  column?: string;
  sampleSize?: number;
  totalChecked?: number;
  plaintextCount?: number;
  weakMd5Count?: number;
  strongHashCount?: number;
  algorithmsDetected?: string[];
  passed?: boolean;
  status?: SecurityAuditVerdict | string;
  detail?: string;
  evidence?: string;
}

/**
 * 数据加解密与脱敏专项汇总结构 (`summaryJson.cryptoSummary`)。
 * Structured crypto & data privacy audit summary displayed in Tab 3.
 */
export interface SecurityCryptoSummary {
  /** 正向识别出的合规加密算法（如 SM4 / PBKDF2 / HMAC-SHA256 / BouncyCastle） */
  compliantAlgorithmsFound?: Array<
    string | { algorithm?: string; name?: string; filePath?: string; count?: number; evidence?: string }
  >;
  /** 检出的弱对称加密或弱哈希命中列表 */
  weakCryptoHits?: SecurityCryptoHit[];
  /** 检出的硬编码密钥/AKSK/私钥命中列表 */
  hardcodedSecretHits?: SecurityCryptoHit[];
  /** 运行时 API 响应 PII / 敏感单价暴露命中列表 */
  piiLeaks?: SecurityPiiLeakItem[];
  /** 登录态 Cookie HttpOnly 检查列表 */
  cookieHttpOnlyChecks?: SecurityCookieCheckItem[];
  /** 只读库用户口令摘要格式合规检查 */
  dbPasswordHashCheck?: SecurityDbPasswordCheck | SecurityDbPasswordCheck[] | null;
}

/**
 * 安全审计汇总载荷 (`SecurityAuditRun.summaryJson`)。
 * Flexible summary payload supporting both `domainSummaries` and `domainBreakdown`.
 */
export interface SecurityAuditSummaryPayload {
  verdict?: SecurityAuditVerdict | string;
  complianceScore?: number;
  totalChecks?: number;
  passedChecks?: number;
  warningChecks?: number;
  failedChecks?: number;
  severityBreakdown?: Record<string, number>;
  domainSummaries?: SecurityDomainSummaryItem[];
  domainBreakdown?: SecurityDomainSummaryItem[];
  auditedDomains?: string[];
  matrix?: SecurityRbacMatrixRow[];
  cryptoSummary?: SecurityCryptoSummary | null;
  topRisks?: string[];
  durationMs?: number;
  [key: string]: unknown;
}

/**
 * 安全与合规审计运行批次实体 (`SecurityAuditRun`)。
 * Persisted security & corporate compliance audit run snapshot.
 */
export interface SecurityAuditRunRecord {
  /** 审计批次主键 ID */
  id: string;
  /** 所属项目 ID */
  projectId: string;
  /** 可选关联的测试批次 ID */
  testRunId?: string | null;
  /** 本次审计涵盖的安全领域数组 */
  domainsJson: string[];
  /** 总检查规则/探测项数 */
  totalChecks: number;
  /** 通过项数 */
  passedChecks: number;
  /** 失败项数 */
  failedChecks: number;
  /** 告警项数 */
  warningChecks: number;
  /** 综合合规分 (0..100) */
  complianceScore: number;
  /** 整批次三态裁决 (`PASS | WARN | FAIL`) */
  verdict: SecurityAuditVerdict | string;
  /** 逐条审计发现列表 */
  findingsJson: SecurityFindingRecord[];
  /** 分领域汇总、越权矩阵与加解密专项报告 */
  summaryJson?: SecurityAuditSummaryPayload | null;
  /** 审计开始时间 */
  startedAt: string;
  /** 审计结束时间 */
  finishedAt?: string | null;
  /** 记录创建时间 */
  createdAt: string;
}

/**
 * 触发安全与合规扫描请求载荷 (`POST /api/v1/projects/:id/security/audit`)。
 * Request body for starting an on-demand corporate security audit.
 */
export interface TriggerSecurityAuditPayload {
  /** 可选要执行的安全合规领域子集 */
  domains?: SecurityDomain[];
  /** 是否在发现 CRITICAL 违规时自动转为去重缺陷 */
  createDefectsOnCritical?: boolean;
  /** 兼容 shared-types 别名 */
  syncDefects?: boolean;
}

/**
 * 安全发现一键转缺陷响应 (`POST /api/v1/security/runs/:runId/findings/:ruleCode/create-defect`)。
 * Result returned after converting a security finding into a deduplicated Defect record.
 */
export interface CreateSecurityFindingDefectResult {
  defect: DefectItem;
  deduplicated?: boolean;
}

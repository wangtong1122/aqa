/**
 * @fileoverview AQA 平台 REST API 统一客户端封装
 * Unified Platform REST API Client for AQA Console Web.
 *
 * 所有方法与 `@aqa/platform-api` 控制器路由一一对应：
 * - 健康、系统内省与模型配置中心：`/api/v1/health`, `/api/v1/system/models`, `/api/v1/system/agents`, `/api/v1/system/model-configs*`
 * - 驾驶舱与风险报告：`/api/v1/cockpit/summary`, `/api/v1/projects/:id/risks`, `/api/v1/projects/:id/report/export`
 * - 项目与认知建模：`/api/v1/projects/*`, `/api/v1/business-rules/:ruleId/approve`
 * - 测试资产与试跑：`/api/v1/projects/:id/test-cases`, `/api/v1/test-cases/:caseId/*`, `/api/v1/dsl/*`
 * - 实时执行与 SSE：`/api/v1/projects/:id/test-runs`, `/api/v1/test-runs/:runId`, `/api/v1/test-runs/:runId/stream`
 * - 缺陷分诊、历史记忆录入与模式管理：`/api/v1/projects/:id/defects`, `/import`, `/prevention-summary`, `/defect-patterns`
 * - 安全与公司内部合规中心：`/api/v1/projects/:id/security/{rules,audit,runs}`, `/api/v1/security/{rules,runs}/*`
 * - 覆盖率、变异、基准与发布门禁：`/coverage/*`, `/evolution`, `/mutation-runs`, `/benchmark-runs`, `/release-check`
 */

import { downloadBlobFile, requestEnvelope, unwrapList } from '@/api/http';
import type {
  BatchImportDefectsPayload,
  BatchImportDefectsResult,
  BenchmarkRunItem,
  BusinessMapPayload,
  BusinessModelsPayload,
  BusinessRuleItem,
  CockpitSummary,
  CoveragePayload,
  CreateSecurityFindingDefectResult,
  CreateTestCasePayload,
  CustomDefectPatternPayload,
  DeactivateRemoteModelResult,
  DefectItem,
  DefectPatternItem,
  DefectReverifyResult,
  DefectTriagePayload,
  DslCompileResult,
  DslValidateResult,
  EvolutionPayload,
  FillBlindSpotsResult,
  HealthData,
  HistoricalDefectPreventionSummary,
  HomologousScanResult,
  ManualHistoricalDefectPayload,
  ManualHistoricalDefectResult,
  ModelConfigsListResponse,
  ModelConnectionTestPayload,
  ModelConnectionTestResult,
  ModelProviderConfigPayload,
  ModelProviderConfigRecord,
  MutationRunItem,
  ProjectItem,
  ProjectRiskReport,
  ReleaseDecisionItem,
  SecurityAuditRunRecord,
  SecurityComplianceRulePayload,
  SecurityComplianceRuleRecord,
  SingleTestCaseRunResult,
  SystemAgentsInfo,
  SystemModelsInfo,
  TestCaseItem,
  TestRunDetail,
  TestRunItem,
  TriggerSecurityAuditPayload,
  UpdateDefectPatternPayload,
  UpdateSecurityComplianceRulePayload,
  UpdateTestCasePayload,
} from '@/types/domain';

export const api = {
  // ---------------------------------------------------------------------------
  // 1. 平台健康与系统内省 (Health & Multi-Agent / Model Gateway Introspection)
  // ---------------------------------------------------------------------------

  /**
   * 获取后端 API、PostgreSQL 与 Redis 健康状态。
   * Fetches API service, PostgreSQL, and Redis connectivity health status.
   */
  getHealth(): Promise<HealthData> {
    return requestEnvelope<HealthData>({
      method: 'GET',
      url: '/api/v1/health',
    });
  },

  /**
   * 获取模型网关 3 级路由（REASONING / ECONOMICAL / VISION）、Provider 状态及 Token 预算。
   * Retrieves Model Gateway 3-tier routing configuration, active providers, and token budget usage.
   */
  getSystemModels(): Promise<SystemModelsInfo> {
    return requestEnvelope<SystemModelsInfo>({
      method: 'GET',
      url: '/api/v1/system/models',
    });
  },

  /**
   * 获取 13 个逻辑智能体角色权限矩阵与 7 大测试技能清单。
   * Retrieves all 13 logical Agent Roles (with read/write permissions) and 7 testing skills.
   */
  getSystemAgents(): Promise<SystemAgentsInfo> {
    return requestEnvelope<SystemAgentsInfo>({
      method: 'GET',
      url: '/api/v1/system/agents',
    });
  },

  /**
   * 查询已保存的 OpenAI 兼容模型配置列表、7 套中文一键预设与实时运行态元数据。
   * Lists persisted model provider configs, curated presets, and active runtime metadata.
   */
  listModelConfigs(): Promise<ModelConfigsListResponse> {
    return requestEnvelope<ModelConfigsListResponse>({
      method: 'GET',
      url: '/api/v1/system/model-configs',
    });
  },

  /**
   * 创建一套新的 OpenAI 兼容模型网关配置（API Key 由服务端使用 AES-256-GCM 加密存储）。
   * Creates a new persisted model provider configuration and optionally activates it live.
   */
  createModelConfig(payload: ModelProviderConfigPayload): Promise<ModelProviderConfigRecord> {
    return requestEnvelope<ModelProviderConfigRecord>({
      method: 'POST',
      url: '/api/v1/system/model-configs',
      data: payload,
    });
  },

  /**
   * 更新已有模型网关配置（apiKey 留空或不传时保留服务端已加密存储的密钥）。
   * Updates an existing model provider configuration while preserving encrypted key if omitted.
   */
  updateModelConfig(
    id: string,
    payload: ModelProviderConfigPayload
  ): Promise<ModelProviderConfigRecord> {
    return requestEnvelope<ModelProviderConfigRecord>({
      method: 'PUT',
      url: `/api/v1/system/model-configs/${encodeURIComponent(id)}`,
      data: payload,
    });
  },

  /**
   * 删除指定模型配置（若删除的是当前激活配置，后端将自动回退到本地确定性启发式引擎）。
   * Deletes a saved model provider configuration by ID.
   */
  deleteModelConfig(id: string): Promise<{ deleted: boolean }> {
    return requestEnvelope<{ deleted: boolean }>({
      method: 'DELETE',
      url: `/api/v1/system/model-configs/${encodeURIComponent(id)}`,
    });
  },

  /**
   * 立即热切换启用指定的模型网关配置，无需重启平台服务。
   * Hot-activates a persisted model provider configuration on the live Model Gateway.
   */
  activateModelConfig(id: string): Promise<ModelProviderConfigRecord> {
    return requestEnvelope<ModelProviderConfigRecord>({
      method: 'POST',
      url: `/api/v1/system/model-configs/${encodeURIComponent(id)}/activate`,
    });
  },

  /**
   * 停用所有远程外部模型配置并立即切回零费用本地确定性启发式引擎。
   * Deactivates remote LLM configs and resets Model Gateway back to local deterministic heuristics.
   */
  deactivateRemoteModel(): Promise<DeactivateRemoteModelResult> {
    return requestEnvelope<DeactivateRemoteModelResult>({
      method: 'POST',
      url: '/api/v1/system/model-configs/deactivate-remote',
    });
  },

  /**
   * 实时发起轻量级 OpenAI 兼容接口连通性探测，返回延迟、状态码、回复预览与中文诊断。
   * Executes a live connectivity probe against a saved or unsaved OpenAI-compatible gateway.
   */
  testModelConfig(payload: ModelConnectionTestPayload): Promise<ModelConnectionTestResult> {
    const reqTimeout = Math.max(45000, (payload.timeoutMs ?? 30000) + 10000);
    return requestEnvelope<ModelConnectionTestResult>({
      method: 'POST',
      url: '/api/v1/system/model-configs/test',
      data: payload,
      timeout: reqTimeout,
    });
  },

  // ---------------------------------------------------------------------------
  // 2. 质量驾驶舱、风险热点与报告导出 (Cockpit, Risk Hotspots & Report Export)
  // ---------------------------------------------------------------------------

  /**
   * 获取质量驾驶舱汇总数据（综合分、发布门禁、关键计数、近期批次、14 维覆盖概览）。
   * Fetches aggregated quality cockpit summary for the selected project.
   */
  getCockpitSummary(projectId?: string): Promise<CockpitSummary> {
    return requestEnvelope<CockpitSummary>({
      method: 'GET',
      url: '/api/v1/cockpit/summary',
      params: projectId ? { projectId } : undefined,
    });
  },

  /**
   * 获取项目高风险业务热点排名报告（`RiskEngine.scoreProjectRisks`）。
   * Retrieves ranked business risk hotspots (Features, APIs, Entities) for a project.
   */
  getProjectRisks(id: string): Promise<ProjectRiskReport> {
    return requestEnvelope<ProjectRiskReport>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/risks`,
    });
  },

  /**
   * 构造项目质量与发布评估报告导出链接（支持 `markdown` 与 `html`）。
   * Builds the direct download URL for project quality & release gate reports.
   */
  getReportExportUrl(id: string, format: 'markdown' | 'html'): string {
    return `/api/v1/projects/${encodeURIComponent(id)}/report/export?format=${encodeURIComponent(format)}`;
  },

  /**
   * 触发浏览器下载项目质量与发布评估报告（HTML 或 Markdown）。
   * Downloads a standalone HTML or Markdown quality & release assessment report as a file attachment.
   */
  exportProjectReport(
    id: string,
    format: 'markdown' | 'html',
    projectSlug?: string
  ): Promise<{ filename: string; contentType: string; sizeBytes: number }> {
    const ext = format === 'html' ? 'html' : 'md';
    const safeSlug = (projectSlug || id).replace(/[^a-zA-Z0-9-_]+/g, '-');
    const fallbackFilename = `aqa-quality-report-${safeSlug}.${ext}`;
    return downloadBlobFile(this.getReportExportUrl(id, format), fallbackFilename);
  },

  // ---------------------------------------------------------------------------
  // 3. 项目管理与认知建模 (Projects, Business Map & Dual-Track Rules)
  // ---------------------------------------------------------------------------

  /**
   * 查询所有已接入的被测项目列表。
   * Lists all onboarded target projects.
   */
  async listProjects(): Promise<ProjectItem[]> {
    const data = await requestEnvelope<ProjectItem[] | { items?: ProjectItem[] }>({
      method: 'GET',
      url: '/api/v1/projects',
    });
    return unwrapList(data);
  },

  /**
   * 创建新的被测项目接入配置（表单或 Target Profile YAML）。
   * Creates a new project onboarding record with repositories, environments, and profile.
   */
  createProject(payload: Record<string, unknown>): Promise<ProjectItem> {
    return requestEnvelope<ProjectItem>({
      method: 'POST',
      url: '/api/v1/projects',
      data: payload,
    });
  },

  /**
   * 获取单个项目的完整接入配置详情。
   * Fetches complete configuration details for a single project.
   */
  getProject(id: string): Promise<ProjectItem> {
    return requestEnvelope<ProjectItem>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}`,
    });
  },

  /**
   * 触发全量项目智能扫描与业务知识图谱建模 (`aqa analyze --full`)。
   * Triggers full repository & specification analysis to build Knowledge Graph and 7 Business Models.
   */
  analyzeProject(id: string, payload?: Record<string, unknown>): Promise<Record<string, unknown>> {
    return requestEnvelope<Record<string, unknown>>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/analyze`,
      data: payload ?? { full: true },
    });
  },

  /**
   * 获取项目业务地图（功能质量树 + 知识图谱节点/依赖边）。
   * Fetches the Business Map containing the hierarchical feature quality tree and knowledge graph.
   */
  getBusinessMap(id: string): Promise<BusinessMapPayload> {
    return requestEnvelope<BusinessMapPayload>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/business-map`,
    });
  },

  /**
   * 获取项目 7 大业务模型明细（实体、状态机、权限策略、功能与动作）。
   * Retrieves canonical business models (entities, state machines, permissions, features).
   */
  getBusinessModels(id: string): Promise<BusinessModelsPayload> {
    return requestEnvelope<BusinessModelsPayload>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/business-models`,
    });
  },

  /**
   * 查询项目双轨业务规则台账（支持按侧别、可信度、偏差筛选）。
   * Lists EXPECTED and ACTUAL business rules for a project.
   */
  async listBusinessRules(
    id: string,
    params?: Record<string, string | undefined>
  ): Promise<BusinessRuleItem[]> {
    const data = await requestEnvelope<BusinessRuleItem[] | { items?: BusinessRuleItem[] }>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/business-rules`,
      params,
    });
    return unwrapList(data);
  },

  /**
   * 人工审批确认业务规则，提升可信度并锁定口径版本。
   * Approves a business rule to elevate its trust level and lock its specification version.
   */
  approveBusinessRule(
    ruleId: string,
    payload?: { approvedBy?: string; note?: string }
  ): Promise<BusinessRuleItem> {
    return requestEnvelope<BusinessRuleItem>({
      method: 'PATCH',
      url: `/api/v1/business-rules/${encodeURIComponent(ruleId)}/approve`,
      data: payload ?? { approvedBy: 'console-operator' },
    });
  },

  // ---------------------------------------------------------------------------
  // 4. 测试资产 CRUD、DSL 编译与单条试跑 (Test Assets, DSL & Live Dry-Run)
  // ---------------------------------------------------------------------------

  /**
   * 查询项目下的所有 Unified Test DSL 测试用例。
   * Lists all Unified Test DSL cases belonging to a project.
   */
  async listTestCases(
    id: string,
    params?: Record<string, string | undefined>
  ): Promise<TestCaseItem[]> {
    const data = await requestEnvelope<TestCaseItem[] | { items?: TestCaseItem[] }>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/test-cases`,
      params,
    });
    return unwrapList(data);
  },

  /**
   * 新建一条 Unified Test DSL 测试用例（后端自动解析、编译并计算 SHA-256 冻结期望哈希）。
   * Creates and persists a new DSL test case with compiled plan and frozen expectation hash.
   */
  createTestCase(id: string, payload: CreateTestCasePayload): Promise<TestCaseItem> {
    return requestEnvelope<TestCaseItem>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/test-cases`,
      data: payload,
    });
  },

  /**
   * 更新已有测试用例的 DSL YAML（后端自动递增版本号并重新计算 SHA-256 冻结期望哈希）。
   * Updates an existing test case, bumping its version and recomputing the frozen expectation hash.
   */
  updateTestCase(caseId: string, payload: UpdateTestCasePayload): Promise<TestCaseItem> {
    return requestEnvelope<TestCaseItem>({
      method: 'PUT',
      url: `/api/v1/test-cases/${encodeURIComponent(caseId)}`,
      data: payload,
    });
  },

  /**
   * 删除指定测试用例及其关联结构化断言。
   * Safely deletes a test case by ID.
   */
  deleteTestCase(caseId: string): Promise<{ deleted: boolean }> {
    return requestEnvelope<{ deleted: boolean }>({
      method: 'DELETE',
      url: `/api/v1/test-cases/${encodeURIComponent(caseId)}`,
    });
  },

  /**
   * 实时单条试跑指定测试用例，返回步骤耗时、6 态判定、8 层 Oracle 明细与证据链接。
   * Runs a single test case live and returns step executions, 8-layer Oracle summary, and evidence URLs.
   */
  runTestCase(caseId: string): Promise<SingleTestCaseRunResult> {
    return requestEnvelope<SingleTestCaseRunResult>({
      method: 'POST',
      url: `/api/v1/test-cases/${encodeURIComponent(caseId)}/run`,
    });
  },

  /**
   * 按选定测试策略批量自动生成测试用例。
   * Generates systematic DSL test cases across selected testing strategies.
   */
  generateTestCases(
    id: string,
    payload?: { strategies?: string[]; prompt?: string }
  ): Promise<Record<string, unknown>> {
    return requestEnvelope<Record<string, unknown>>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/test-cases/generate`,
      data: payload ?? {},
    });
  },

  /**
   * 在线校验 Unified Test DSL 语法与 Zod Schema 合法性。
   * Validates Unified Test DSL YAML/JSON syntax and schema compliance.
   */
  validateDsl(payload: { dslYaml?: string; dsl?: unknown; content?: string }): Promise<DslValidateResult> {
    return requestEnvelope<DslValidateResult>({
      method: 'POST',
      url: '/api/v1/dsl/validate',
      data: payload,
    });
  },

  /**
   * 在线编译 Unified Test DSL 并计算不可篡改的 SHA-256 冻结期望摘要。
   * Compiles Unified Test DSL into an executable plan with a SHA-256 frozen expectation hash.
   */
  compileDsl(payload: { dslYaml?: string; dsl?: unknown; content?: string }): Promise<DslCompileResult> {
    return requestEnvelope<DslCompileResult>({
      method: 'POST',
      url: '/api/v1/dsl/compile',
      data: payload,
    });
  },

  // ---------------------------------------------------------------------------
  // 5. 实时执行批次、探索状态图与 SSE 流 (Test Runs, Exploration Graph & SSE)
  // ---------------------------------------------------------------------------

  /**
   * 查询项目历史与运行中的测试执行批次列表。
   * Lists test runs for a project in reverse chronological order.
   */
  async listTestRuns(id: string): Promise<TestRunItem[]> {
    const data = await requestEnvelope<TestRunItem[] | { items?: TestRunItem[] }>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/test-runs`,
    });
    return unwrapList(data);
  },

  /**
   * 发起新的自主测试或专项测试执行批次。
   * Starts a new autonomous, regression, diff-impact, or exploratory test run.
   */
  createTestRun(id: string, payload: Record<string, unknown>): Promise<TestRunItem> {
    return requestEnvelope<TestRunItem>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/test-runs`,
      data: payload,
    });
  },

  /**
   * 获取单个测试批次详情（含步骤执行、8 层 `oracleSummaryJson`、自主探索 `explorationGraph`、LLM 用量与 AI 审页洞察）。
   * Retrieves full test run detail including step executions, Oracle summaries, exploration graph, and LLM telemetry.
   */
  getTestRun(runId: string): Promise<TestRunDetail> {
    return requestEnvelope<TestRunDetail>({
      method: 'GET',
      url: `/api/v1/test-runs/${encodeURIComponent(runId)}`,
    });
  },

  /**
   * 构造测试批次 SSE 实时事件流地址。
   * Returns the Server-Sent Events (SSE) stream URL for a test run.
   */
  getTestRunStreamUrl(runId: string): string {
    return `/api/v1/test-runs/${encodeURIComponent(runId)}/stream`;
  },

  // ---------------------------------------------------------------------------
  // 6. 缺陷证据链、分诊流转、一键复现与同类扫描 (Defects Triage & Re-Verify)
  // ---------------------------------------------------------------------------

  /**
   * 查询项目所有已归档与去重的缺陷列表。
   * Lists deduplicated defects for a project with optional filters.
   */
  async listDefects(
    id: string,
    params?: Record<string, string | undefined>
  ): Promise<DefectItem[]> {
    const data = await requestEnvelope<DefectItem[] | { items?: DefectItem[] }>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/defects`,
      params,
    });
    return unwrapList(data);
  },

  /**
   * 获取单条缺陷的完整 18 字段证据链。
   * Retrieves the full 18-field evidence chain for a single defect.
   */
  getDefect(defectId: string): Promise<DefectItem> {
    return requestEnvelope<DefectItem>({
      method: 'GET',
      url: `/api/v1/defects/${encodeURIComponent(defectId)}`,
    });
  },

  /**
   * 更新缺陷分诊状态、严重等级、指派人与分诊备注并持久化分诊历史。
   * Updates defect triage status, severity, assignee, and triage note (`PATCH /api/v1/defects/:defectId`).
   */
  updateDefect(defectId: string, payload: DefectTriagePayload): Promise<DefectItem> {
    return requestEnvelope<DefectItem>({
      method: 'PATCH',
      url: `/api/v1/defects/${encodeURIComponent(defectId)}`,
      data: payload,
    });
  },

  /**
   * 对指定缺陷执行一键复现 / 回归验证（实时重跑关联回归用例或最小复现 DSL）。
   * Re-runs the defect's regression case or shrunk repro DSL live and returns assertion verdicts.
   */
  reverifyDefect(defectId: string): Promise<DefectReverifyResult> {
    return requestEnvelope<DefectReverifyResult>({
      method: 'POST',
      url: `/api/v1/defects/${encodeURIComponent(defectId)}/reverify`,
    });
  },

  /**
   * 基于缺陷分类触发全项目同类风险扫描，定位相似薄弱节点并自动生成探测用例。
   * Runs a project-wide homologous risk scan for a defect category and persists risk probe cases.
   */
  scanHomologousDefects(
    projectId: string,
    payload: { category: string }
  ): Promise<HomologousScanResult> {
    return requestEnvelope<HomologousScanResult>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/defects/homologous-scan`,
      data: payload,
    });
  },

  /**
   * 人工录入单条历史缺陷并触发防复发三步闭环（缺陷模式沉淀 + 永久回归用例 + 同类风险扫描）。
   * Records a historical defect manually and triggers pattern, regression, and homologous scan automation.
   */
  createManualDefect(
    projectId: string,
    payload: ManualHistoricalDefectPayload
  ): Promise<ManualHistoricalDefectResult> {
    return requestEnvelope<ManualHistoricalDefectResult>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/defects`,
      data: payload,
    });
  },

  /**
   * 批量导入历史缺陷（支持 JSON / YAML 原文或结构化数组）。
   * Bulk-imports historical defects from JSON/YAML text or an item array into the prevention loop.
   */
  importHistoricalDefects(
    projectId: string,
    payload: BatchImportDefectsPayload
  ): Promise<BatchImportDefectsResult> {
    return requestEnvelope<BatchImportDefectsResult>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/defects/import`,
      data: payload,
    });
  },

  /**
   * 获取项目历史缺陷防复发闭环统计概览（AI vs 人工录入、回归守护用例、活跃模式、同类探测）。
   * Fetches aggregated historical defect recurrence-prevention telemetry for the active project.
   */
  getDefectPreventionSummary(projectId: string): Promise<HistoricalDefectPreventionSummary> {
    return requestEnvelope<HistoricalDefectPreventionSummary>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/defects/prevention-summary`,
    });
  },

  /**
   * 创建自定义防复发缺陷模式 (`POST /api/v1/projects/:id/defect-patterns`)。
   * Authors a new manual/custom DefectPattern for the project.
   */
  createDefectPattern(
    projectId: string,
    payload: CustomDefectPatternPayload
  ): Promise<DefectPatternItem> {
    return requestEnvelope<DefectPatternItem>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/defect-patterns`,
      data: payload,
    });
  },

  /**
   * 更新防复发缺陷模式内容或启停开关 (`PATCH /api/v1/defect-patterns/:patternId`)。
   * Updates fields or toggles `enabled` on an existing DefectPattern.
   */
  updateDefectPattern(
    patternId: string,
    payload: UpdateDefectPatternPayload
  ): Promise<DefectPatternItem> {
    return requestEnvelope<DefectPatternItem>({
      method: 'PATCH',
      url: `/api/v1/defect-patterns/${encodeURIComponent(patternId)}`,
      data: payload,
    });
  },

  /**
   * 删除人工沉淀的自定义缺陷模式（内置 CANONICAL 模式由服务端拒绝删除）。
   * Deletes a non-canonical custom DefectPattern record.
   */
  deleteDefectPattern(patternId: string): Promise<{ deleted: boolean }> {
    return requestEnvelope<{ deleted: boolean }>({
      method: 'DELETE',
      url: `/api/v1/defect-patterns/${encodeURIComponent(patternId)}`,
    });
  },

  /**
   * 构造证据文件（Playwright 截图、日志、Trace）直链 URL。
   * Returns the file streaming URL for a stored evidence artifact.
   */
  getEvidenceFileUrl(evidenceId: string): string {
    return `/api/v1/evidences/${encodeURIComponent(evidenceId)}/file`;
  },

  // ---------------------------------------------------------------------------
  // 7. 14 维覆盖分析、盲区补测、变异自评、基准评测与发布门禁 (Coverage & Evolution)
  // ---------------------------------------------------------------------------

  /**
   * 获取项目最新 14 维覆盖率快照、历史趋势与测试盲区列表。
   * Fetches latest 14-dimension coverage snapshot, historical snapshots, and prioritized blind spots.
   */
  getCoverage(id: string): Promise<CoveragePayload> {
    return requestEnvelope<CoveragePayload>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/coverage`,
    });
  },

  /**
   * 针对当前测试盲区一键自动生成定向补测 DSL 用例。
   * Auto-generates targeted Unified Test DSL cases for top uncovered coverage blind spots.
   */
  fillCoverageBlindSpots(id: string): Promise<FillBlindSpotsResult> {
    return requestEnvelope<FillBlindSpotsResult>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/coverage/fill-blind-spots`,
    });
  },

  /**
   * 获取质量进化中心数据（10 类缺陷模式库、变异自评历史、基准测试记录）。
   * Retrieves defect patterns, mutation self-evaluation runs, and benchmark runs.
   */
  getEvolution(id: string): Promise<EvolutionPayload> {
    return requestEnvelope<EvolutionPayload>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/evolution`,
    });
  },

  /**
   * 触发业务语义变异自评 (`aqa mutation`)。
   * Triggers a new business-semantic mutation self-evaluation run.
   */
  triggerMutationRun(id: string, payload?: Record<string, unknown>): Promise<MutationRunItem> {
    return requestEnvelope<MutationRunItem>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/mutation-runs`,
      data: payload ?? {},
    });
  },

  /**
   * 执行 10 类植入缺陷基准测试并持久化 `BenchmarkRun` 记录 (`aqa benchmark`)。
   * Executes the 10-category seeded-defect benchmark suite and persists a `BenchmarkRun` record.
   */
  triggerBenchmarkRun(id: string, payload?: Record<string, unknown>): Promise<BenchmarkRunItem> {
    return requestEnvelope<BenchmarkRunItem>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/benchmark-runs`,
      data: payload ?? {},
    });
  },

  /**
   * 查询项目历史发布门禁裁决列表。
   * Lists historical release gate decisions for a project.
   */
  async listReleaseDecisions(id: string): Promise<ReleaseDecisionItem[]> {
    const data = await requestEnvelope<ReleaseDecisionItem[] | { items?: ReleaseDecisionItem[] }>({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(id)}/release-decisions`,
    });
    return unwrapList(data);
  },

  /**
   * 触发新一轮发布门禁评估 (`aqa release-check`)。
   * Triggers a fresh release readiness evaluation and persists the gate decision.
   */
  triggerReleaseCheck(id: string, payload?: Record<string, unknown>): Promise<ReleaseDecisionItem> {
    return requestEnvelope<ReleaseDecisionItem>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(id)}/release-check`,
      data: payload ?? {},
    });
  },

  // ---------------------------------------------------------------------------
  // 8. 安全与公司内部合规中心 (Security & Corporate Compliance Engine)
  // ---------------------------------------------------------------------------

  /**
   * 获取项目安全与公司内部合规规范库（首次访问由后端自动初始化 14 条内置企业基线规范）。
   * Lists all built-in and custom corporate security compliance rules for a project.
   */
  async listSecurityRules(projectId: string): Promise<SecurityComplianceRuleRecord[]> {
    const data = await requestEnvelope<
      SecurityComplianceRuleRecord[] | { items?: SecurityComplianceRuleRecord[] }
    >({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/security/rules`,
    });
    return unwrapList(data);
  },

  /**
   * 新增一条可执行的公司内部安全/合规规范 (`POST /api/v1/projects/:id/security/rules`)。
   * Creates a new custom corporate security/compliance rule.
   */
  createSecurityRule(
    projectId: string,
    payload: SecurityComplianceRulePayload
  ): Promise<SecurityComplianceRuleRecord> {
    return requestEnvelope<SecurityComplianceRuleRecord>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/security/rules`,
      data: payload,
    });
  },

  /**
   * 更新安全规范详情或切换启停状态 (`PATCH /api/v1/security/rules/:ruleId`)。
   * Updates metadata/config or toggles `enabled` on a security compliance rule.
   */
  updateSecurityRule(
    ruleId: string,
    payload: UpdateSecurityComplianceRulePayload
  ): Promise<SecurityComplianceRuleRecord> {
    return requestEnvelope<SecurityComplianceRuleRecord>({
      method: 'PATCH',
      url: `/api/v1/security/rules/${encodeURIComponent(ruleId)}`,
      data: payload,
    });
  },

  /**
   * 删除自定义公司内部安全规范（系统内置基线规范禁止删除）。
   * Deletes a non-built-in custom security compliance rule.
   */
  deleteSecurityRule(ruleId: string): Promise<{ deleted: boolean }> {
    return requestEnvelope<{ deleted: boolean }>({
      method: 'DELETE',
      url: `/api/v1/security/rules/${encodeURIComponent(ruleId)}`,
    });
  },

  /**
   * 立即执行安全与公司内部合规全量或分领域扫描 (`POST /api/v1/projects/:id/security/audit`)。
   * Runs a live security & corporate compliance audit across selected domains (static + runtime + DB).
   */
  runSecurityAudit(
    projectId: string,
    payload?: TriggerSecurityAuditPayload
  ): Promise<SecurityAuditRunRecord> {
    return requestEnvelope<SecurityAuditRunRecord>({
      method: 'POST',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/security/audit`,
      data: payload ?? {},
      // 安全审计包含静态仓库扫描、多角色实时越权矩阵与只读库口令校验，放宽超时至 120s
      timeout: 120000,
    });
  },

  /**
   * 获取项目历史安全与合规审计运行记录列表（按时间倒序）。
   * Lists persisted SecurityAuditRun snapshots for a project.
   */
  async listSecurityRuns(projectId: string): Promise<SecurityAuditRunRecord[]> {
    const data = await requestEnvelope<
      SecurityAuditRunRecord[] | { items?: SecurityAuditRunRecord[] }
    >({
      method: 'GET',
      url: `/api/v1/projects/${encodeURIComponent(projectId)}/security/runs`,
    });
    return unwrapList(data);
  },

  /**
   * 获取单次安全审计批次完整详情（含 `findingsJson` 与 `summaryJson` 矩阵/加解密明细）。
   * Retrieves complete findings, RBAC matrix, and crypto/privacy summary for one SecurityAuditRun.
   */
  getSecurityRun(runId: string): Promise<SecurityAuditRunRecord> {
    return requestEnvelope<SecurityAuditRunRecord>({
      method: 'GET',
      url: `/api/v1/security/runs/${encodeURIComponent(runId)}`,
    });
  },

  /**
   * 将安全审计中的违规/告警发现项一键转为去重缺陷记录。
   * Converts a specific failing/warning security finding into a deduplicated Defect record.
   */
  createDefectFromSecurityFinding(
    runId: string,
    ruleCode: string
  ): Promise<CreateSecurityFindingDefectResult> {
    return requestEnvelope<CreateSecurityFindingDefectResult>({
      method: 'POST',
      url: `/api/v1/security/runs/${encodeURIComponent(runId)}/findings/${encodeURIComponent(ruleCode)}/create-defect`,
    });
  },
};

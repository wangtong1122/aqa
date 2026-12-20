import { downloadFile, getStoredToken, postDownload, request, uploadForm } from './client'
import type {
  AgentTaskItem,
  AppSurface,
  AuthConfigDto,
  AutopilotPreviewResp,
  AutopilotTriggerPayload,
  AutopilotTriggerResp,
  BusinessRule,
  CaseDimension,
  CaseExpectation,
  CasePriority,
  ChecklistItemDef,
  CockpitData,
  DefectEvidenceSummary,
  DefectItem,
  DefectListItem,
  DefectObservationsResp,
  DefectSeverity,
  DefectStatus,
  DefectVerificationItem,
  DiffSelectResp,
  EvolutionData,
  ExplorationCharterSuggestion,
  ExplorationPersona,
  ExplorationSessionItem,
  KnowledgeDoc,
  LayeredCoverageResp,
  LegacyCaseImportGeneratePayload,
  LegacyCaseImportGenerateResp,
  LegacyCaseImportPreviewResp,
  LoginResp,
  ModelPingResp,
  ModelsConfigResp,
  ProjectAccount,
  ProjectContextStatus,
  ProjectDatabase,
  ProjectDetail,
  ProjectRepo,
  ProjectSummary,
  ProjectVersion,
  ReportTemplate,
  RequirementFile,
  RequirementItem,
  ReviewChecklist,
  RunCheck,
  CaseRunEntry,
  RunHistoryItem,
  RuntimeStatusResp,
  SkillItem,
  SurfaceContract,
  TaskScope,
  TestCaseItem,
  CaseListItem,
  CaseIndexItem,
  TestReportItem,
  TestReviewRecord,
  TestRunDetail,
  TestRunSummary,
  TraceInfoResp,
  UserInfo,
} from '@/types/api'

export const authApi = {
  login: (username: string, password: string) =>
    request<LoginResp>('/auth/login', { method: 'POST', body: { username, password } }),
  logout: () => request<{ ok: boolean }>('/auth/logout', { method: 'POST' }),
  me: () => request<UserInfo>('/auth/me'),
  listUsers: () => request<UserInfo[]>('/auth/users'),
  createUser: (payload: {
    username: string
    display_name: string
    password: string
    role: string
    project_ids: string[]
  }) => request<UserInfo>('/auth/users', { method: 'POST', body: payload }),
  updateUser: (
    userId: string,
    payload: {
      display_name?: string
      role?: string
      is_active?: boolean
      password?: string
      project_ids?: string[]
    }
  ) => request<UserInfo>(`/auth/users/${userId}`, { method: 'PATCH', body: payload }),
}

export const projectsApi = {
  list: () => request<ProjectSummary[]>('/projects'),
  get: (projectId: string) => request<ProjectDetail>(`/projects/${projectId}`),
  create: (payload: {
    id: string
    code: string
    name: string
    description?: string
    data_prefix?: string
    default_auth?: AuthConfigDto
    default_headers?: Record<string, string>
    allowed_hosts?: string[]
    timeout_s?: number
    auto_confirm_repro_defect?: boolean
    record_video_on_failure?: boolean
  }) => request<ProjectSummary>('/projects', { method: 'POST', body: payload }),
  update: (
    projectId: string,
    payload: {
      name?: string
      description?: string
      data_prefix?: string
      default_auth?: AuthConfigDto
      default_headers?: Record<string, string>
      allowed_hosts?: string[]
      timeout_s?: number
      auto_confirm_repro_defect?: boolean
      record_video_on_failure?: boolean
    }
  ) => request<ProjectDetail>(`/projects/${projectId}`, { method: 'PUT', body: payload }),
  remove: (projectId: string) => request<{ deleted: string }>(`/projects/${projectId}`, { method: 'DELETE' }),

  // 多端配置
  createSurface: (projectId: string, payload: Omit<AppSurface, 'id'>) =>
    request<AppSurface>(`/projects/${projectId}/surfaces`, { method: 'POST', body: payload }),
  updateSurface: (projectId: string, surfaceId: string, payload: Omit<AppSurface, 'id'>) =>
    request<AppSurface>(`/projects/${projectId}/surfaces/${surfaceId}`, { method: 'PUT', body: payload }),
  deleteSurface: (projectId: string, surfaceId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/surfaces/${surfaceId}`, { method: 'DELETE' }),

  // 多代码库配置
  createRepo: (projectId: string, payload: Omit<ProjectRepo, 'id'>) =>
    request<ProjectRepo>(`/projects/${projectId}/repos`, { method: 'POST', body: payload }),
  updateRepo: (projectId: string, repoId: string, payload: Omit<ProjectRepo, 'id'>) =>
    request<ProjectRepo>(`/projects/${projectId}/repos/${repoId}`, { method: 'PUT', body: payload }),
  deleteRepo: (projectId: string, repoId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/repos/${repoId}`, { method: 'DELETE' }),

  // 多账号
  createAccount: (
    projectId: string,
    payload: {
      alias: string
      role: string
      surface_code: string
      description: string
      auth_override: AuthConfigDto | null
      attributes: Record<string, unknown>
      credentials: Record<string, string>
    }
  ) => request<ProjectAccount>(`/projects/${projectId}/accounts`, { method: 'POST', body: payload }),
  updateAccount: (
    projectId: string,
    accountId: string,
    payload: {
      alias: string
      role: string
      surface_code: string
      description: string
      auth_override: AuthConfigDto | null
      attributes: Record<string, unknown>
      credentials: Record<string, string>
    }
  ) => request<ProjectAccount>(`/projects/${projectId}/accounts/${accountId}`, { method: 'PUT', body: payload }),
  deleteAccount: (projectId: string, accountId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/accounts/${accountId}`, { method: 'DELETE' }),

  // 只读数据库（支持结构化地址/端口/库名/用户名/密码 + 兼容旧 DSN/环境变量）
  createDatabase: (
    projectId: string,
    payload: {
      name: string
      db_type: 'mysql'
      host: string
      port: number
      database: string
      username: string
      password: string
      dsn?: string
      dsn_env?: string
      description: string
      max_rows: number
    }
  ) => request<ProjectDatabase>(`/projects/${projectId}/databases`, { method: 'POST', body: payload }),
  updateDatabase: (
    projectId: string,
    dbId: string,
    payload: {
      name: string
      db_type: 'mysql'
      host: string
      port: number
      database: string
      username: string
      password: string
      dsn?: string
      dsn_env?: string
      description: string
      max_rows: number
    }
  ) => request<ProjectDatabase>(`/projects/${projectId}/databases/${dbId}`, { method: 'PUT', body: payload }),
  deleteDatabase: (projectId: string, dbId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/databases/${dbId}`, { method: 'DELETE' }),
  testDatabase: (projectId: string, dbId: string) =>
    request<{ ok: boolean; sample?: unknown; error?: string }>(`/projects/${projectId}/databases/${dbId}/test`, {
      method: 'POST',
    }),

  // 端间契约
  createContract: (projectId: string, payload: Omit<SurfaceContract, 'id'>) =>
    request<SurfaceContract>(`/projects/${projectId}/contracts`, { method: 'POST', body: payload }),
  updateContract: (projectId: string, contractId: string, payload: Omit<SurfaceContract, 'id'>) =>
    request<SurfaceContract>(`/projects/${projectId}/contracts/${contractId}`, { method: 'PUT', body: payload }),
  deleteContract: (projectId: string, contractId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/contracts/${contractId}`, { method: 'DELETE' }),

  // 版本目录
  listVersions: (projectId: string) => request<ProjectVersion[]>(`/projects/${projectId}/versions`),
  createVersion: (projectId: string, payload: { name: string; description: string; status: string }) =>
    request<ProjectVersion>(`/projects/${projectId}/versions`, { method: 'POST', body: payload }),
  updateVersion: (projectId: string, versionId: string, payload: { name: string; description: string; status: string }) =>
    request<ProjectVersion>(`/projects/${projectId}/versions/${versionId}`, { method: 'PUT', body: payload }),
  deleteVersion: (projectId: string, versionId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/versions/${versionId}`, { method: 'DELETE' }),

  // 智能体原生挂载上下文状态与缓存刷新 (.aqa-context/)
  contextStatus: (projectId: string, version_id?: string) =>
    request<ProjectContextStatus>(`/projects/${projectId}/context-status`, { query: { version_id } }),
  refreshContext: (
    projectId: string,
    payload?: { version_id?: string; db_names?: string[]; refresh_code_map?: boolean }
  ) =>
    request<ProjectContextStatus>(`/projects/${projectId}/context-refresh`, {
      method: 'POST',
      body: payload ?? {},
    }),

  // 一键全自动 AI 测试（7 阶段全智能体串联）
  previewAutopilot: (projectId: string, payload?: AutopilotTriggerPayload) =>
    request<AutopilotPreviewResp>(`/projects/${projectId}/autopilot/preview`, {
      method: 'POST',
      body: payload ?? {},
    }),
  startAutopilot: (projectId: string, payload?: AutopilotTriggerPayload) =>
    request<AutopilotTriggerResp>(`/projects/${projectId}/autopilot`, {
      method: 'POST',
      body: payload ?? {},
    }),
}

export const rulesApi = {
  list: (projectId: string, params?: { category?: string; status?: string }) =>
    request<BusinessRule[]>(`/projects/${projectId}/rules`, { query: params }),
  create: (
    projectId: string,
    payload: {
      title: string
      module: string
      surface_code: string
      category: string
      content: string
      trace?: Record<string, unknown>
      status: 'active' | 'disabled'
    }
  ) => request<BusinessRule>(`/projects/${projectId}/rules`, { method: 'POST', body: payload }),
  update: (
    projectId: string,
    ruleId: string,
    payload: {
      title: string
      module: string
      surface_code: string
      category: string
      content: string
      trace?: Record<string, unknown>
      status: 'active' | 'disabled'
    }
  ) => request<BusinessRule>(`/projects/${projectId}/rules/${ruleId}`, { method: 'PUT', body: payload }),
  remove: (projectId: string, ruleId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/rules/${ruleId}`, { method: 'DELETE' }),
}

export const knowledgeApi = {
  list: (projectId: string) => request<KnowledgeDoc[]>(`/projects/${projectId}/knowledge`),
  create: (projectId: string, payload: { title: string; category: string; content_md: string }) =>
    request<KnowledgeDoc>(`/projects/${projectId}/knowledge`, { method: 'POST', body: payload }),
  update: (projectId: string, docId: string, payload: { title: string; category: string; content_md: string }) =>
    request<KnowledgeDoc>(`/projects/${projectId}/knowledge/${docId}`, { method: 'PUT', body: payload }),
  remove: (projectId: string, docId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/knowledge/${docId}`, { method: 'DELETE' }),
  importFiles: (projectId: string, category: string, files: File[]) => {
    const form = new FormData()
    form.append('category', category)
    for (const f of files) {
      form.append('files', f)
    }
    return uploadForm<{ imported: KnowledgeDoc[] }>(`/projects/${projectId}/knowledge/import-files`, form)
  },
  coldStart: (projectId: string, payload: { version_id?: string | null; knowledge_doc_ids: string[]; scan_repos: boolean; model?: string | null }) =>
    request<{ task_id: string; status: string }>(`/projects/${projectId}/knowledge/cold-start`, {
      method: 'POST',
      body: payload,
    }),
}

export const requirementsApi = {
  list: (projectId: string, versionId: string) =>
    request<RequirementItem[]>(`/projects/${projectId}/versions/${versionId}/requirements`),
  get: (projectId: string, versionId: string, reqId: string) =>
    request<RequirementItem>(`/projects/${projectId}/versions/${versionId}/requirements/${reqId}`),
  create: (
    projectId: string,
    versionId: string,
    payload: {
      title: string
      summary: string
      acceptance_criteria_md: string
      repo_doc_paths: string[]
      status: 'draft' | 'active' | 'archived'
    }
  ) => request<RequirementItem>(`/projects/${projectId}/versions/${versionId}/requirements`, { method: 'POST', body: payload }),
  update: (
    projectId: string,
    versionId: string,
    reqId: string,
    payload: {
      title: string
      summary: string
      acceptance_criteria_md: string
      repo_doc_paths: string[]
      status: 'draft' | 'active' | 'archived'
    }
  ) =>
    request<RequirementItem>(`/projects/${projectId}/versions/${versionId}/requirements/${reqId}`, {
      method: 'PUT',
      body: payload,
    }),
  remove: (projectId: string, versionId: string, reqId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/versions/${versionId}/requirements/${reqId}`, { method: 'DELETE' }),
  importFiles: (projectId: string, versionId: string, payload: { title: string; file_role: string; files: File[] }) => {
    const form = new FormData()
    form.append('title', payload.title)
    form.append('file_role', payload.file_role)
    for (const f of payload.files) {
      form.append('files', f)
    }
    return uploadForm<RequirementItem>(`/projects/${projectId}/versions/${versionId}/requirements/import`, form)
  },
  uploadFiles: (projectId: string, versionId: string, reqId: string, fileRole: string, files: File[]) => {
    const form = new FormData()
    form.append('file_role', fileRole)
    for (const f of files) {
      form.append('files', f)
    }
    return uploadForm<{ added: RequirementFile[] }>(
      `/projects/${projectId}/versions/${versionId}/requirements/${reqId}/files`,
      form
    )
  },
  reparseFile: (projectId: string, versionId: string, reqId: string, fileId: string) =>
    request<RequirementFile>(`/projects/${projectId}/versions/${versionId}/requirements/${reqId}/files/${fileId}/reparse`, {
      method: 'POST',
    }),
  downloadFile: (projectId: string, versionId: string, reqId: string, fileId: string, filename: string) =>
    downloadFile(`/projects/${projectId}/versions/${versionId}/requirements/${reqId}/files/${fileId}/download`, filename),
}

export interface ExportColumnOption {
  key: string
  label: string
  default: boolean
}

export interface ExportOptionsResp {
  kind: string
  columns: ExportColumnOption[]
  default_columns: string[]
}

export interface TestCaseExportPayload {
  case_ids: string[]
  requirement_id?: string | null
  dimension?: string | null
  priority?: string | null
  status?: string | null
  keyword?: string
  columns?: string[]
  filename?: string
}

export interface DefectExportPayload {
  defect_ids: string[]
  severity?: string | null
  defect_type?: string | null
  status?: string | null
  keyword?: string
  columns?: string[]
  filename?: string
}

export interface TestCasePayload {
  requirement_id: string | null
  title: string
  module: string
  dimension: CaseDimension
  priority: CasePriority
  kinds: string[]
  surfaces: string[]
  actor: string
  actors: string[]
  preconditions: string[]
  setup_steps: string[]
  steps: string[]
  teardown_steps: string[]
  expectations: CaseExpectation[]
  rule_ids: string[]
  trace?: Record<string, unknown>
  rationale: string
  regression_kind: 'api' | 'ui'
}

export const testCasesApi = {
  modules: (projectId: string) => request<string[]>(`/projects/${projectId}/case-modules`),
  assignModule: (projectId: string, versionId: string, caseIds: string[], module: string) =>
    request<{ updated: number; module: string }>(`/projects/${projectId}/versions/${versionId}/test-cases/module`, {
      method: 'PATCH', body: { case_ids: caseIds, module },
    }),
  exportOptions: (projectId: string, versionId: string) =>
    request<ExportOptionsResp>(`/projects/${projectId}/versions/${versionId}/test-cases/export-options`),
  exportXlsx: (projectId: string, versionId: string, payload: TestCaseExportPayload, filename: string) =>
    postDownload(`/projects/${projectId}/versions/${versionId}/test-cases/export`, payload, filename),
  listChecklists: (projectId: string) => request<ReviewChecklist[]>(`/projects/${projectId}/checklists`),
  createChecklist: (
    projectId: string,
    payload: {
      name: string
      description: string
      prompt_instructions: string
      items: ChecklistItemDef[]
      is_default: boolean
    }
  ) => request<{ id: string; name: string }>(`/projects/${projectId}/checklists`, { method: 'POST', body: payload }),
  updateChecklist: (
    projectId: string,
    checklistId: string,
    payload: {
      name: string
      description: string
      prompt_instructions: string
      items: ChecklistItemDef[]
      is_default: boolean
    }
  ) =>
    request<{ id: string; name: string }>(`/projects/${projectId}/checklists/${checklistId}`, {
      method: 'PUT',
      body: payload,
    }),

  // 用例索引用于筛选与跨页选择。当前页按 ID 取摘要，打开抽屉才加载完整步骤和脚本。
  index: (
    projectId: string,
    versionId: string,
    params?: {
      requirement_id?: string
      status?: string
      priority?: string
      dimension?: string
      has_defect?: boolean
      in_regression?: boolean
      limit?: number
      offset?: number
    }
  ) => request<CaseIndexItem[]>(`/projects/${projectId}/versions/${versionId}/test-cases`, {
    query: { ...params, index_only: true },
  }),
  page: (projectId: string, versionId: string, ids: string[]) => {
    // 空页直接返回。若省略 ids 发出请求，后端会按普通列表查询，反而返回其他用例。
    if (!ids.length) return Promise.resolve([])
    const params = new URLSearchParams({ summary: 'true', limit: String(ids.length) })
    ids.forEach(id => params.append('ids', id))
    return request<CaseListItem[]>(`/projects/${projectId}/versions/${versionId}/test-cases?${params}`)
  },
  detail: (projectId: string, versionId: string, caseId: string) =>
    request<TestCaseItem>(`/projects/${projectId}/versions/${versionId}/test-cases/${caseId}`),
  create: (projectId: string, versionId: string, payload: TestCasePayload) =>
    request<TestCaseItem>(`/projects/${projectId}/versions/${versionId}/test-cases`, { method: 'POST', body: payload }),
  update: (projectId: string, versionId: string, caseId: string, payload: TestCasePayload) =>
    request<TestCaseItem>(`/projects/${projectId}/versions/${versionId}/test-cases/${caseId}`, {
      method: 'PUT',
      body: payload,
    }),
  remove: (projectId: string, versionId: string, caseId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/versions/${versionId}/test-cases/${caseId}`, { method: 'DELETE' }),

  generate: (
    projectId: string,
    versionId: string,
    payload: {
      requirement_id?: string | null
      custom_prompt?: string
      dimensions: CaseDimension[]
      target?: number
      defer_review?: boolean
      model?: string | null
    }
  ) =>
    request<{ task_id: string; status: string }>(`/projects/${projectId}/versions/${versionId}/test-cases/generate`, {
      method: 'POST',
      body: payload,
    }),

  importPreview: (projectId: string, versionId: string, files: File[]) => {
    const form = new FormData()
    for (const f of files) {
      form.append('files', f)
    }
    return uploadForm<LegacyCaseImportPreviewResp>(
      `/projects/${projectId}/versions/${versionId}/test-cases/import-preview`,
      form
    )
  },

  importGenerate: (projectId: string, versionId: string, payload: LegacyCaseImportGeneratePayload) =>
    request<LegacyCaseImportGenerateResp>(
      `/projects/${projectId}/versions/${versionId}/test-cases/import-generate`,
      {
        method: 'POST',
        body: payload,
      }
    ),

  review: (
    projectId: string,
    versionId: string,
    payload: {
      requirement_id?: string | null
      case_ids?: string[]
      checklist_id?: string | null
      auto_fix: boolean
      model?: string | null
    }
  ) =>
    request<{ task_id: string; status: string }>(`/projects/${projectId}/versions/${versionId}/test-cases/review`, {
      method: 'POST',
      body: payload,
    }),

  listReviews: (projectId: string, versionId: string, requirementId?: string) =>
    request<TestReviewRecord[]>(`/projects/${projectId}/versions/${versionId}/reviews`, {
      query: { requirement_id: requirementId },
    }),

  approve: (projectId: string, versionId: string, payload: { case_ids: string[]; note?: string }) =>
    request<{ approved: string[]; added_to_regression: string[] }>(
      `/projects/${projectId}/versions/${versionId}/test-cases/approve`,
      { method: 'POST', body: payload }
    ),

  inheritRegression: (projectId: string, versionId: string, fromVersionId: string) =>
    request<{ inherited: string[]; count: number }>(`/projects/${projectId}/versions/${versionId}/regression/inherit`, {
      method: 'POST',
      body: { from_version_id: fromVersionId },
    }),

  baselineRegression: (projectId: string) =>
    request<{
      baseline_version: { id: string; name: string }
      items: CaseListItem[]
      candidates: CaseListItem[]
    }>(`/projects/${projectId}/baseline-regression`, { query: { summary: true } }),

  toggleBaselineRegression: (projectId: string, caseId: string, enabled: boolean) =>
    request<TestCaseItem>(`/projects/${projectId}/baseline-regression/${caseId}`, {
      method: 'PATCH',
      body: { enabled },
    }),

  generateBaselineRegression: (
    projectId: string,
    payload: { version_id?: string | null; requirement_id?: string | null; custom_prompt?: string; model?: string | null }
  ) =>
    request<{ task_id: string; status: string; version_id: string; version_name: string; baseline_version_id: string }>(
      `/projects/${projectId}/baseline-regression/generate`,
      { method: 'POST', body: payload }
    ),

  toggleRegression: (
    projectId: string,
    versionId: string,
    caseId: string,
    payload: { in_regression: boolean; regression_kind?: 'api' | 'ui' }
  ) =>
    request<TestCaseItem>(`/projects/${projectId}/versions/${versionId}/test-cases/${caseId}/regression`, {
      method: 'PATCH',
      body: payload,
    }),

  selectRegressionByDiff: (
    projectId: string,
    versionId: string,
    payload: { source_version_id?: string; strategy?:string; base_ref?: string; base_commit?: string; changed_files?: string[]; include_p0?: boolean }
  ) =>
    request<DiffSelectResp>(`/projects/${projectId}/versions/${versionId}/regression/select-by-diff`, {
      method: 'POST',
      body: payload,
    }),

  generatingCases: (projectId: string) =>
    request<string[]>(`/projects/${projectId}/scripts/generating`),

  generateScripts: (
    projectId: string,
    versionId: string,
    payload: { case_ids: string[]; kind: 'executable' | 'regression_api'; model?: string | null }
  ) =>
    request<{ task_id: string; status: string }>(`/projects/${projectId}/versions/${versionId}/scripts/generate`, {
      method: 'POST',
      body: payload,
    }),

  saveScript: (
    projectId: string,
    versionId: string,
    caseId: string,
    payload: { filename: string; source_code: string; kind: 'executable' | 'regression_api'; change_reason: string }
  ) =>
    request<{ id: string; version: number; assertions: Array<Record<string, unknown>> }>(
      `/projects/${projectId}/versions/${versionId}/test-cases/${caseId}/script`,
      { method: 'PUT', body: payload }
    ),
}

export const runsApi = {
  history: (projectId: string, versionId: string, page: number, pageSize: number) =>
    request<{ items: RunHistoryItem[]; total: number }>(`/projects/${projectId}/run-history`, {
      query: { version_id: versionId, page, page_size: pageSize },
    }),
  caseHistory: (projectId: string, versionId: string, caseId: string, page: number, pageSize: number) =>
    request<{ items: CaseRunEntry[]; total: number }>(`/projects/${projectId}/versions/${versionId}/test-cases/${caseId}/runs`, {
      query: { page, page_size: pageSize },
    }),
  check: (projectId: string, versionId: string, scope: { case_ids: string[] } | { requirement_ids: string[] }, signal: AbortSignal) =>
    request<RunCheck>(`/projects/${projectId}/versions/${versionId}/runs/check`, { method: 'POST', body: scope, signal }),
  list: (projectId: string, versionId: string, kind?: 'requirement' | 'regression') =>
    request<TestRunSummary[]>(`/projects/${projectId}/versions/${versionId}/runs`, { query: { kind } }),
  trigger: (
    projectId: string,
    versionId: string,
    payload: {
      kind: 'requirement' | 'regression'
      requirement_ids?: string[]
      case_ids?: string[]
      include_regression?: boolean
      build_id?: string
      environment?: string
      manifest_id?: string | null
      auto_diagnose?: boolean
      model?: string | null
    }
  ) =>
    request<{
      run_id: string
      task_id: string
      manifest_id?: string
      scope_id?: string
      case_count: number
      planned_count?: number
      skipped_count?: number
      missing_scripts?: Array<Record<string, unknown>>
      stale_scripts?: Array<Record<string, unknown>>
      status: string
    }>(
      `/projects/${projectId}/versions/${versionId}/runs`,
      { method: 'POST', body: payload }
    ),
  detail: (projectId: string, versionId: string, runId: string) =>
    request<TestRunDetail>(`/projects/${projectId}/versions/${versionId}/runs/${runId}`),
  triggerBaselineRegression: (
    projectId: string,
    payload: { case_ids?: string[]; auto_diagnose?: boolean; model?: string | null }
  ) =>
    request<{ run_id: string; task_id: string; case_count: number; baseline_version_id: string; status: string }>(
      `/projects/${projectId}/baseline-regression/run`,
      { method: 'POST', body: payload }
    ),
}

export const defectsApi = {
  exportOptions: (projectId: string, versionId: string) =>
    request<ExportOptionsResp>(`/projects/${projectId}/versions/${versionId}/defects/export-options`),
  exportXlsx: (projectId: string, versionId: string, payload: DefectExportPayload, filename: string) =>
    postDownload(`/projects/${projectId}/versions/${versionId}/defects/export`, payload, filename),
  list: (
    projectId: string,
    versionId: string,
    params?: { severity?: string; defect_type?: string; status?: string; limit?: number; offset?: number }
  ) =>
    request<{ items: DefectListItem[]; defect_types: string[] }>(`/projects/${projectId}/versions/${versionId}/defects`, {
      query: { ...params, summary: true },
    }),
  detail: (projectId: string, versionId: string, defectId: string) =>
    request<DefectItem>(`/projects/${projectId}/versions/${versionId}/defects/${defectId}`),
  create: (
    projectId: string,
    versionId: string,
    payload: {
      requirement_id?: string | null
      test_case_id?: string | null
      title: string
      severity: DefectSeverity
      defect_type: string
      steps: string[]
      expected: string
      actual: string
      root_cause: string
    }
  ) => request<DefectItem>(`/projects/${projectId}/versions/${versionId}/defects`, { method: 'POST', body: payload }),
  patch: (
    projectId: string,
    versionId: string,
    defectId: string,
    payload: {
      status: DefectStatus
      severity?: DefectSeverity
      defect_type?: string
      root_cause?: string
      review_note?: string
      close_reason?: string
      record_pattern?: boolean
    }
  ) =>
    request<DefectItem>(`/projects/${projectId}/versions/${versionId}/defects/${defectId}`, {
      method: 'PATCH',
      body: payload,
    }),
  observations: (projectId: string, versionId: string, defectId: string) =>
    request<DefectObservationsResp>(`/projects/${projectId}/versions/${versionId}/defects/${defectId}/observations`),
  split: (projectId: string, versionId: string, defectId: string, payload: { observation_ids: string[]; title?: string }) =>
    request<{ source_defect: DefectItem; new_defect: DefectItem }>(
      `/projects/${projectId}/versions/${versionId}/defects/${defectId}/split`,
      { method: 'POST', body: payload }
    ),
  unmerge: (
    projectId: string,
    versionId: string,
    defectId: string,
    payload?: { observation_ids?: string[]; source_defect_id?: string }
  ) =>
    request<{ source_defect: DefectItem; restored_defects: DefectItem[] }>(
      `/projects/${projectId}/versions/${versionId}/defects/${defectId}/unmerge`,
      { method: 'POST', body: payload ?? {} }
    ),
  verifyFix: (
    projectId: string,
    versionId: string,
    defectId: string,
    payload: { fix_build_id: string; environment?: string; include_related_regression?: boolean; model?: string | null }
  ) =>
    request<{
      verification: DefectVerificationItem
      defect: DefectItem
      run_id: string | null
      task_id: string | null
      manifest_id: string | null
      status: string
      missing_scripts?: Array<Record<string, unknown>>
      stale_scripts?: Array<Record<string, unknown>>
    }>(`/projects/${projectId}/versions/${versionId}/defects/${defectId}/verify-fix`, {
      method: 'POST',
      body: payload,
    }),
  verifications: (projectId: string, versionId: string, defectId: string) =>
    request<{ defect_id: string; defect_code: string; verification_status: string; items: DefectVerificationItem[] }>(
      `/projects/${projectId}/versions/${versionId}/defects/${defectId}/verifications`
    ),
  evidenceSummary: (projectId: string, versionId: string, defectId: string) =>
    request<DefectEvidenceSummary>(
      `/projects/${projectId}/versions/${versionId}/defects/${defectId}/evidence-summary`
    ),
  reproduce: (
    projectId: string,
    versionId: string,
    defectId: string,
    payload?: { build_id?: string; environment?: string; auto_diagnose?: boolean; model?: string | null }
  ) =>
    request<{ defect_id: string; run_id: string; task_id: string; manifest_id: string; status: string }>(
      `/projects/${projectId}/versions/${versionId}/defects/${defectId}/reproduce`,
      { method: 'POST', body: payload ?? {} }
    ),
}

export const artifactsApi = {
  withToken: (url: string) => {
    if (!url) return ''
    const tok = getStoredToken()
    if (!tok) return url
    const sep = url.includes('?') ? '&' : '?'
    return `${url}${sep}token=${encodeURIComponent(tok)}`
  },
  runFileUrl: (projectId: string, execRunId: string, relPath: string) =>
    artifactsApi.withToken(
      `/api/v1/projects/${encodeURIComponent(projectId)}/artifacts/run/${encodeURIComponent(execRunId)}/${relPath
        .split('/')
        .map(encodeURIComponent)
        .join('/')}`
    ),
  traceInfoByUrl: (traceInfoUrl: string) => request<TraceInfoResp>(traceInfoUrl),
  traceInfo: (projectId: string, execRunId: string, relPath: string) =>
    request<TraceInfoResp>(
      `/projects/${encodeURIComponent(projectId)}/artifacts/trace-info/${encodeURIComponent(execRunId)}/${relPath
        .split('/')
        .map(encodeURIComponent)
        .join('/')}`
    ),
}

export const cockpitApi = {
  get: (projectId: string, versionId?: string) =>
    request<CockpitData>(`/projects/${projectId}/cockpit`, { query: { version_id: versionId } }),
  coverage: (projectId: string, versionId: string, params?: { manifest_id?: string; build_id?: string; environment?: string }) =>
    request<LayeredCoverageResp>(`/projects/${projectId}/versions/${versionId}/coverage`, { query: params }),
}

export const evolutionApi = {
  get: (projectId: string, versionId?: string) =>
    request<EvolutionData>(`/projects/${projectId}/evolution`, { query: { version_id: versionId } }),
  createPattern: (
    projectId: string,
    payload: {
      title: string
      defect_type: string
      severity: DefectSeverity
      symptom: string
      root_cause_pattern: string
      prevention_rule: string
    }
  ) => request<{ id: string; title: string }>(`/projects/${projectId}/evolution/patterns`, { method: 'POST', body: payload }),
  promotePattern: (projectId: string, patternId: string, target: 'rule' | 'checklist') =>
    request<Record<string, unknown>>(`/projects/${projectId}/evolution/patterns/${patternId}/promote`, {
      method: 'POST',
      body: { target },
    }),
  recordReleaseCheck: (projectId: string, payload: { version_id: string; summary: string; evidence_hash?: string; manifest_id?: string | null; build_id?: string; environment?: string }) =>
    request<{ id: string; decision: string; quality_score: number | null; scope_level?: string; manifest_id?: string | null; summary: string }>(
      `/projects/${projectId}/evolution/release-check`,
      { method: 'POST', body: payload }
    ),
}

export const reportsApi = {
  listTemplates: (projectId: string) => request<ReportTemplate[]>(`/projects/${projectId}/report-templates`),
  createTemplate: (
    projectId: string,
    payload: { name: string; description: string; template_md: string; is_default: boolean }
  ) => request<{ id: string; name: string }>(`/projects/${projectId}/report-templates`, { method: 'POST', body: payload }),
  updateTemplate: (
    projectId: string,
    tplId: string,
    payload: { name: string; description: string; template_md: string; is_default: boolean }
  ) =>
    request<{ id: string; name: string }>(`/projects/${projectId}/report-templates/${tplId}`, {
      method: 'PUT',
      body: payload,
    }),
  list: (projectId: string, versionId: string) =>
    request<TestReportItem[]>(`/projects/${projectId}/versions/${versionId}/reports`),
  generate: (projectId: string, versionId: string, payload: { template_id?: string | null; title?: string }) =>
    request<TestReportItem>(`/projects/${projectId}/versions/${versionId}/reports/generate`, {
      method: 'POST',
      body: payload,
    }),
  exportReport: (projectId: string, versionId: string, reportId: string, format: 'html' | 'md' | 'docx', filename: string) =>
    downloadFile(`/projects/${projectId}/versions/${versionId}/reports/${reportId}/export?format=${format}`, filename),
}

export const modelsApi = {
  get: () => request<ModelsConfigResp>('/models'),
  update: (payload: {
    routes: Record<string, string>
    models?: Record<string, Record<string, unknown>>
  }) => request<{ ok: boolean; routes: Record<string, string> }>('/models', { method: 'PUT', body: payload }),
  testConnection: (modelAlias: string) =>
    request<ModelPingResp>('/models/test', { method: 'POST', body: { model_alias: modelAlias } }),
}

export const skillsApi = {
  list: () => request<SkillItem[]>('/skills'),
  update: (skillId: string, content: string) =>
    request<{ id: string; name: string; saved: boolean; length: number }>(`/skills/${skillId}`, {
      method: 'PUT',
      body: { content },
    }),
}

export const runtimeApi = {
  status: () => request<RuntimeStatusResp>('/runtime/status'),
}

export type TaskListQuery = {
  project_id?: string
  version_id?: string
  workflow?: string
  scope?: TaskScope
  limit?: number
}

export const tasksApi = {
  list: (params?: string | TaskListQuery) => {
    const query = typeof params === 'string' ? { project_id: params } : { ...(params || {}) }
    return request<AgentTaskItem[]>('/tasks', { query })
  },
  get: (taskId: string) => request<AgentTaskItem>(`/tasks/${taskId}`),
  cancel: (taskId: string) =>
    request<{ cancelled: boolean; task_id: string; container_ref: string }>(`/tasks/${taskId}/cancel`, {
      method: 'POST',
    }),
  remove: (taskId: string) => request<{ deleted: string }>(`/tasks/${taskId}`, { method: 'DELETE' }),
  cleanup: (body: {
    task_ids: string[]
    project_id: string
    version_id?: string | null
    scope?: TaskScope
  }) => request<{ deleted_count: number }>('/tasks/cleanup-selected', { method: 'POST', body }),
}


export const explorationsApi = {
  list: (projectId: string, versionId: string) =>
    request<{ items: ExplorationSessionItem[]; personas: ExplorationPersona[] }>(
      `/projects/${projectId}/versions/${versionId}/explorations`
    ),
  suggestCharters: (projectId: string, versionId: string) =>
    request<ExplorationCharterSuggestion[]>(
      `/projects/${projectId}/versions/${versionId}/explorations/suggest-charters`,
      { method: 'POST' }
    ),
  start: (
    projectId: string,
    versionId: string,
    payload: {
      title: string
      charter: string
      persona: string
      surface_code: string
      actor: string
      requirement_id?: string | null
      start_path: string
      max_steps: number
      allow_destructive: boolean
      model?: string | null
    }
  ) =>
    request<{ session_id: string; task_id: string; status: string }>(
      `/projects/${projectId}/versions/${versionId}/explorations`,
      { method: 'POST', body: payload }
    ),
  detail: (projectId: string, versionId: string, sessionId: string) =>
    request<ExplorationSessionItem>(`/projects/${projectId}/versions/${versionId}/explorations/${sessionId}`),
  remove: (projectId: string, versionId: string, sessionId: string) =>
    request<{ deleted: string }>(`/projects/${projectId}/versions/${versionId}/explorations/${sessionId}`, {
      method: 'DELETE',
    }),
  screenshotUrl: (projectId: string, versionId: string, sessionId: string, filename: string) =>
    `/api/v1/projects/${projectId}/versions/${versionId}/explorations/${sessionId}/screenshots/${encodeURIComponent(filename)}`,
}

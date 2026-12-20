// AQA v2 后端 API 类型定义（与 src/aqa/api/routers/ 严格对齐）

export type UserRole = 'admin' | 'qa' | 'viewer'

export interface UserInfo {
  id: string
  username: string
  display_name: string
  role: UserRole
  is_active: boolean
  project_ids?: string[]
}

export interface SkillItem {
  id: string
  name: string
  desc: string
  content: string
  exists: boolean
}

export interface ModelPingResp {
  ok: boolean
  status_code: number
  latency_ms: number
  preview: string
  error: string
}

export interface DiffSelectResp {
  impact: { apis: string[]; rules: string[]; cases: { code: string; title: string }[]; counts: Record<string, number> }
  changed_files: string[]
  matched_case_ids: string[]
  items: Array<{
    case_id: string
    code: string
    title: string
    priority: string
    reasons: string[]
  }>
  total_regression: number
  repo_notes: string[]
}

export interface LoginResp {
  access_token: string
  token_type: string
  user: UserInfo
}

export type AuthStrategy = 'ai_auto' | 'phone_test_mode' | 'phone_sms' | 'static_token' | 'custom_plugin' | 'json_login'

export interface AuthConfigDto {
  strategy: AuthStrategy
  plugin?: string | null
  options: Record<string, unknown>
}

export interface VersionSummary {
  id: string
  project_id?: string
  name: string
  description?: string
  status?: 'active' | 'released' | 'archived'
  is_baseline?: boolean
  created_at?: string
}

export interface ProjectSummary {
  id: string
  code: string
  name: string
  description: string
  data_prefix: string
  default_auth: AuthConfigDto
  default_headers: Record<string, string>
  allowed_hosts: string[]
  timeout_s: number
  auto_confirm_repro_defect: boolean
  record_video_on_failure?: boolean
  surface_count: number
  repo_count?: number
  account_count: number
  database_count?: number
  version_count: number
  latest_version: { id: string; name: string } | null
  updated_at: string | null
}

export interface AppSurface {
  id: string
  code: string
  name: string
  kind: 'web' | 'h5' | 'api' | 'miniapp'
  base_url: string
  repo_name: string
  repo_path: string
  repo_git_url: string
  repo_branch: string
  docs_dir: string
  default_auth: AuthConfigDto | null
}

export interface ProjectAccount {
  id: string
  alias: string
  role: string
  surface_code: string
  description: string
  auth_override: AuthConfigDto | null
  attributes: Record<string, unknown>
  credentials_masked: Record<string, string>
}

export type RepoType = 'backend' | 'frontend' | 'fullstack' | 'docs' | 'other'

export interface ProjectRepo {
  id: string
  name: string
  repo_type: RepoType
  local_path: string
  git_url: string
  branch: string
  docs_dir: string
  surface_code: string
  description: string
}

export interface ProjectDatabase {
  id: string
  name: string
  db_type: 'mysql'
  host: string
  port: number
  database: string
  username: string
  has_password: boolean
  dsn_env: string
  has_dsn: boolean
  description: string
  max_rows: number
}

export interface SurfaceContract {
  id: string
  name: string
  source_surface: string
  target_surface: string
  shared_apis: string[]
  shared_tables: string[]
  description: string
}

export interface ProjectVersion {
  source_names?: string[]
  id: string
  project_id: string
  name: string
  description: string
  status: 'active' | 'released' | 'archived'
  is_baseline: boolean
  created_at: string
}

export interface ProjectDetail extends ProjectSummary {
  surfaces: AppSurface[]
  repos: ProjectRepo[]
  accounts: ProjectAccount[]
  databases: ProjectDatabase[]
  contracts: SurfaceContract[]
  versions: ProjectVersion[]
}

// ---- 项目原生挂载上下文状态与清单 (.aqa-context/)

export interface RepoGitStatus {
  snapshot_id?: string
  name?: string
  repo_type?: RepoType | string
  local_path?: string
  path?: string
  exists?: boolean
  is_git?: boolean
  is_git_repo?: boolean
  branch?: string
  head?: string
  head_sha?: string
  head_short?: string
  commit?: string
  commit_message?: string
  head_subject?: string
  author?: string
  head_author?: string
  committed_at?: string
  commit_time?: string
  head_date?: string
  dirty?: boolean
  is_dirty?: boolean
  dirty_count?: number
  changed_files_count?: number
  modified_files_count?: number
  untracked_files_count?: number
  changed_files?: number | string[]
  uncommitted_count?: number
  status?: string
  error?: string
  note?: string
  [k: string]: unknown
}

export interface CodeMapStatus {
  cached?: boolean
  from_cache?: boolean
  cache_hits?: number
  files_scanned?: number
  scanned_files?: number
  backend_apis?: number | Array<Record<string, unknown>>
  backend_apis_count?: number
  backend_api_count?: number
  apis_count?: number
  frontend_routes?: number | Array<Record<string, unknown>>
  frontend_routes_count?: number
  frontend_route_count?: number
  routes_count?: number
  openapi_surfaces?: string[] | number
  openapi_count?: number
  openapi_specs?: Array<Record<string, unknown> | string>
  openapi_probes?: Array<Record<string, unknown>>
  openapi_files?: string[]
  openapi?: Record<string, unknown> | Array<Record<string, unknown>> | string[]
  repos?: Array<{
    name?: string
    head_sha?: string
    cached?: boolean
    cache_hit?: boolean
    files_scanned?: number
    backend_apis?: number
    backend_apis_count?: number
    backend_api_count?: number
    frontend_routes?: number
    frontend_routes_count?: number
    frontend_route_count?: number
    tech_stacks?: string[]
    cached_at?: string
    error?: string
    [k: string]: unknown
  }>
  cached_at?: string
  generated_at?: string
  updated_at?: string
  error?: string
  [k: string]: unknown
}

export interface DbSchemaCacheStatus {
  name?: string
  db_name?: string
  db_type?: 'mysql' | string
  dialect?: string
  description?: string
  cached?: boolean
  cache_hit?: boolean
  exists?: boolean
  stale?: boolean
  expired?: boolean
  status?: string
  table_count?: number
  tables_count?: number
  tables?: number | string[]
  view_count?: number
  views_count?: number
  dictionary_count?: number
  dictionaries_count?: number
  dict_tables_count?: number
  dict_count?: number
  dictionaries?: number | string[]
  has_account_data_map?: boolean
  account_data_mapped?: boolean
  account_matches_count?: number
  account_data_count?: number
  dirty_rows_total?: number
  dirty_rows?: number
  dirty_rows_count?: number
  dirty_data_count?: number
  dirty_count?: number
  dirty_records?: number
  dirty_tables?: number | Array<string | Record<string, unknown>> | Record<string, number>
  cached_at?: string
  collected_at?: string
  generated_at?: string
  updated_at?: string
  ttl_s?: number
  ttl_seconds?: number
  age_s?: number
  age_seconds?: number | null
  error?: string
  warnings?: string[]
  [k: string]: unknown
}

export interface ProjectContextStatus {
  project_id?: string
  repos?: RepoGitStatus[]
  code_map?: CodeMapStatus
  databases?: DbSchemaCacheStatus[]
  assets?: Record<string, number | undefined>
  counts?: Record<string, number | undefined>
  total_files?: number
  total_bytes?: number
  checked_at?: string
  generated_at?: string
  [k: string]: unknown
}

export interface ContextManifestSummary {
  context_dir?: string
  repos?: Array<RepoGitStatus | string>
  code_map?: CodeMapStatus
  databases?: Array<DbSchemaCacheStatus | string>
  valid_db_tables?: string[]
  assets?: Record<string, number | undefined>
  counts?: Record<string, number | undefined>
  total_files?: number
  total_bytes?: number
  checked_at?: string
  generated_at?: string
  extra_read_roots?: string[]
  [k: string]: unknown
}

// ---- 业务规则与知识库

export interface BusinessRule {
  id: string
  code: string
  title: string
  module: string
  surface_code: string
  category: string
  content: string
  trace: Record<string, unknown>
  status: 'active' | 'disabled'
  source: string
  version: number
  updated_by: string
  updated_at: string | null
  impacted_test_cases?: string[]
}

export interface KnowledgeDoc {
  id: string
  title: string
  category: string
  content_md: string
  source_file: string
  updated_by: string
  updated_at: string | null
  parse_status?: string
  parse_error?: string
}

// ---- 需求文档

export interface RequirementFile {
  id: string
  filename: string
  file_role: string
  ext: string
  size_bytes: number
  parse_status: string
  parse_error: string
  parsed_md: string
  created_at: string
}

export interface RequirementItem {
  id: string
  code: string
  project_id: string
  version_id: string
  title: string
  summary: string
  acceptance_criteria_md: string
  repo_doc_paths: string[]
  status: 'draft' | 'active' | 'archived'
  created_by: string
  file_count: number
  case_count: number
  approved_case_count: number
  created_at: string
  updated_at: string | null
  files?: RequirementFile[]
}

// ---- 测试用例、评审清单、脚本

export type CaseDimension = 'functional' | 'ux' | 'unit' | 'security' | 'integration'
export type CasePriority = 'P0' | 'P1' | 'P2' | 'P3'
export type CaseStatus = 'draft' | 'in_review' | 'approved' | 'rule_changed' | 'rejected'
export type ScriptVerificationStatus = 'passed' | 'product_defect' | 'unverified'

export interface CaseExpectation {
  id: string
  check: string
  text: string
  key_values?: string[]
}

export interface TestScriptSummary {
  created_at: string
  id: string
  version: number
  kind: 'executable' | 'regression_api'
  filename: string
  source_code: string
  assertions: Array<{ expectation_id?: string; op?: string; expected?: string }>
  change_reason?: string
  verification_status?: ScriptVerificationStatus
  verification_note?: string
}

export interface TestCaseItem {
  id: string
  code: string
  project_id: string
  version_id: string
  requirement_id: string | null
  title: string
  module: string
  defect_count: number
  linked_defects: RelatedDefectBrief[]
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
  status: CaseStatus
  in_regression: boolean
  baseline_regression: boolean
  regression_kind: 'api' | 'ui'
  version: number
  locked_hash: string | null
  review_feedback: Record<string, unknown> | null
  reviewed_by: string | null
  reviewed_at: string | null
  latest_run: (ResultContext & { started_at: string; script_version: number }) | null
  latest_script: TestScriptSummary | null
  created_at: string
}

export type CaseIndexItem = Pick<TestCaseItem, 'id' | 'code' | 'title' | 'module' | 'requirement_id'>

export type CaseListItem = Pick<TestCaseItem,
  'id' | 'code' | 'project_id' | 'version_id' | 'requirement_id' | 'title' | 'module' |
  'dimension' | 'priority' | 'trace' | 'status' | 'in_regression' | 'baseline_regression' |
  'regression_kind' | 'version' | 'defect_count' | 'latest_run'
> & {
  baseline_readiness?: BaselineReadiness
  latest_script: Pick<TestScriptSummary, 'id' | 'version' | 'created_at' | 'verification_status' | 'verification_note'> | null
}

export interface BaselineReadiness {
  runnable: boolean
  status: 'ready' | 'product_defect' | 'missing' | 'stale' | 'unverified' | 'unapproved' | 'not_p0'
  reason: string
  script_version: number | null
}

export type BaselineCase = CaseListItem & { baseline_readiness: BaselineReadiness }

export interface ChecklistItemDef {
  id: string
  title: string
  rule: string
  severity: 'blocking' | 'advisory'
  enabled: boolean
}

export interface ReviewChecklist {
  id: string
  project_id: string | null
  name: string
  description: string
  prompt_instructions: string
  items: ChecklistItemDef[]
  is_default: boolean
}

export interface RunCheck {
  total: number
  unapproved: number
  missing: number
  stale: number
  ready: number
  unverified: number
}

export interface ReviewCaseVerdict {
  case_code?: string
  test_case_code?: string
  test_case_id?: string
  verdict?: 'pass' | 'needs_revision' | 'reject' | string
  issues?: string[]
  suggestion?: string
  suggestions?: string[] | string
  revised?: boolean
}

export interface TestReviewRecord {
  id: string
  requirement_id: string | null
  checklist_id: string | null
  model: string
  summary: string
  items: ReviewCaseVerdict[]
  missing_scenarios: Array<string | { title?: string; description?: string; dimension?: string }>
  created_at: string
}

export type CaseImportGenerationMode = 'strict_1to1' | 'transform_and_enhance' | 'expand_from_seeds'

export interface LegacyCaseStepPair {
  step: string
  expected: string
}

export interface LegacyCasePreviewItem {
  index: number
  ref_key: string
  source_file: string
  sheet_name: string
  legacy_code: string
  title: string
  module: string
  directory: string
  raw_type: string
  dimension_hint: CaseDimension | string
  raw_priority: string
  priority_hint: CasePriority | string
  req_code: string
  req_title: string
  description: string
  preconditions: string[]
  step_pairs: LegacyCaseStepPair[]
  tags: string[]
}

export interface DetectedLegacyRequirement {
  code: string
  title: string
  case_count: number
}

export interface LegacyCaseImportFileInfo {
  filename: string
  ext: string
  status: 'parsed' | 'partial' | 'failed' | string
  case_count: number
  format_detected: string
  error: string
}

export interface LegacyCaseImportPreviewResp {
  batch_id: string
  files: LegacyCaseImportFileInfo[]
  total_cases: number
  unstructured_doc_count: number
  stats: {
    total_cases: number
    by_dimension: Record<string, number>
    by_priority: Record<string, number>
    by_module: Record<string, number>
  }
  detected_requirements: DetectedLegacyRequirement[]
  cases_preview: LegacyCasePreviewItem[]
}

export interface LegacyCaseImportGeneratePayload {
  batch_id: string
  selected_indices?: number[] | null
  generation_mode: CaseImportGenerationMode
  requirement_id?: string | null
  auto_match_requirements: boolean
  save_to_knowledge: boolean
  custom_prompt?: string
  dimensions: CaseDimension[]
  target?: number | null
  model?: string | null
}

export interface LegacyCaseImportGenerateResp {
  task_id: string
  status: string
  batch_id: string
  imported_count: number
  target: number
  synced_requirements: Array<{
    id: string
    code: string
    title: string
    created: boolean
    case_count: number
  }>
}

// ---- 执行记录与缺陷中心

export interface RecordingMeta {
  video_enabled?: boolean
  videos?: Array<{ name: string; clip?: number; rel_path?: string; status: string; size_bytes?: number; nodeid?: string }>
  save_errors?: string[]
}

export interface TestRunSummary {
  source?: string | null
  artifacts_meta?: RecordingMeta
  id: string
  project_id: string
  version_id: string
  manifest_id?: string | null
  build_id?: string
  environment?: string
  kind: 'requirement' | 'regression' | 'trial' | 'repro'
  scope: Record<string, unknown>
  status: string
  model: string
  summary: {
    total?: number
    passed?: number
    failed?: number
    error?: number
    errors?: number
    skipped?: number
    [k: string]: unknown
  }
  triggered_by: string
  started_at: string
  finished_at: string | null
}

export type RunHistoryItem = Pick<TestRunSummary,
  'id' | 'version_id' | 'kind' | 'source' | 'status' | 'summary' | 'triggered_by' | 'started_at'>

export interface CaseRunEntry {
  kind: TestRunSummary['kind']
  started_at: string
  result: TestResultDetail
}

export interface ExpectationResultItem {
  id?: string
  note?: string
  expectation_id?: string
  op?: string
  expected?: string
  actual?: string
  passed?: boolean
}

export interface CleanupResultItem {
  label?: string
  name?: string
  ok?: boolean
  status?: string
  error?: string
  detail?: string
}

export interface ResultContext {
  purpose?: string
  target_code?: string | null
  defect_code?: string
  defect_status?: DefectStatus
  verification_status?: string | null
  diagnosis_category: string | null
  healed_script_version: number | null
  // 原始执行结果和门禁证据独立于界面结论。
  outcome: string
  is_valid_for_gate?: boolean
}

export interface TestResultDetail extends ResultContext {
  test_case_title?: string
  artifacts?: Array<{ source: string; path: string }>
  id: string
  test_case_id: string | null
  test_case_code: string
  test_case_version?: number | null
  locked_hash?: string
  script_version?: number
  script_hash?: string
  param_key?: string
  manifest_item_id?: string | null
  duration_s: number
  expectation_results: ExpectationResultItem[]
  cleanup_results: CleanupResultItem[]
  evidence: Array<string | Record<string, unknown>>
  error_message: string
  diagnosis_reasoning: string | null
}

export interface TestRunDetail extends TestRunSummary {
  results: TestResultDetail[]
}

export type DefectSeverity = 'critical' | 'major' | 'minor' | 'trivial'
export type DefectStatus = 'pending_confirm' | 'open' | 'closed' | 'rejected_fp'

export interface RelatedDefectBrief {
  id: string
  code: string
  title: string
  status: DefectStatus | string
  severity: DefectSeverity | string
}

export interface DefectObservationItem {
  id: string
  defect_id: string
  attempt_id: string
  test_case_id: string | null
  test_case_code: string
  run_id: string | null
  build_id: string
  surface: string
  source_kind: string
  outcome: 'failed' | 'passed' | 'error' | 'timeout' | 'skipped' | 'different_assertion' | string
  assertion_id: string
  diff_type: string
  fingerprint: string
  is_independent_repro: boolean
  is_verified: boolean
  matched_primary: boolean
  title: string
  defect_type: string
  actual: string
  evidence: string[]
  merged_from_defect_id: string | null
  created_at: string | null
}

export interface LinkedTestCase {
  test_case_id: string
  code: string
  title: string
}

export interface DefectObservationsResp {
  defect_id: string
  defect_code: string
  items: DefectObservationItem[]
  linked_cases: Array<LinkedTestCase & { relation: string }>
}

export interface DefectVerificationItem {
  id: string
  defect_id: string
  project_id: string
  version_id: string
  run_id: string | null
  manifest_id: string | null
  fix_build_id: string
  baseline_build_id: string
  environment: string
  status: 'running' | 'passed' | 'failed' | 'blocked' | string
  original_assertion_id: string
  retest_case_ids: string[]
  regression_case_ids: string[]
  summary: string
  evidence: Record<string, unknown>
  triggered_by: string
  created_at: string | null
  finished_at: string | null
}

export interface DefectArtifactItem {
  kind: 'screenshot' | 'video' | 'trace' | 'dom' | 'http_log' | 'db_log' | 'other' | string
  source: string
  name: string
  rel_path?: string
  status: 'available' | 'missing' | 'pruned' | 'save_failed' | 'disabled' | string
  url: string
  trace_info_url?: string
  size_bytes?: number | null
  sha256?: string | null
  reason?: string
}

export interface DefectEvidenceSource {
  source: string
  kind: string
  started_at: string | null
  outcome: string
}

export interface DefectEvidenceSummary {
  defect_id: string
  defect_code: string
  headline: string
  severity: string
  status: string
  verification_status: string
  first_failed_assertion: { id: string; description: string; expected: string; actual: string } | null
  last_passed_assertion: { id: string; description: string } | null
  business_context: Record<string, string>
  suspected_root_cause: string
  root_cause_is_speculative: boolean
  save_errors: string[]
  missing_evidence: string[]
  sources?: DefectEvidenceSource[]
  artifacts: DefectArtifactItem[]
  timeline: Array<{ kind: string; ts: string; title: string; detail: string; level: string }>
}

export interface TraceEventItem {
  index: number
  api_name: string
  selector: string
  params: Record<string, unknown>
  duration_ms: number | null
  error: string
  logs: string[]
}

export interface TraceInfoResp {
  ok: boolean
  name: string
  size_bytes: number
  download_url: string
  events: TraceEventItem[]
  event_count: number
  failed_action: Record<string, unknown> | null
  network_count: number
  error_count: number
  console_errors: Array<Record<string, unknown>>
  page_errors: Array<Record<string, unknown>>
  failed_requests: Array<Record<string, unknown>>
  business_errors: Array<Record<string, unknown>>
  dom_alerts: Record<string, unknown>
  triage_hint: string
  truncated: boolean
}

export interface LayeredCoverageResp {
  version_id: string
  manifest_id: string | null
  build_id: string
  environment: string
  code_map_loaded: boolean
  is_unbounded_scope: boolean
  unknown_scope_note: string
  api: {
    total: number
    design_mentioned: number
    runtime_visited: number
    assertion_hit: number
    assertion_passed: number
    design_pct: number
    runtime_pct: number
    assertion_hit_pct: number
    assertion_passed_pct: number
  }
  frontend: {
    total: number
    visited: number
    pct: number
  }
  requirements: Array<{
    id: string
    title: string
    cases_count: number
    api_count: number
    runtime_visited: number
    assertion_passed: number
  }>
}

export interface DefectItem {
  id: string
  code: string
  project_id: string
  version_id: string
  requirement_id: string | null
  test_case_id: string | null
  test_case_code: string
  test_case_title: string
  linked_cases: LinkedTestCase[]
  linked_case_ids?: string[]
  observation_count?: number
  fingerprint?: string
  build_id?: string
  fix_build_id?: string
  verified_build_id?: string
  verification_status?: string
  close_reason?: string
  reopen_count?: number
  related_defect_ids?: string[]
  related_defects?: RelatedDefectBrief[]
  source_run_id: string | null
  title: string
  severity: DefectSeverity
  defect_type: string
  status: DefectStatus
  steps: string[]
  expected: string
  actual: string
  root_cause: string
  evidence: Array<string | Record<string, unknown>>
  repro_count: number
  repro_total: number
  source_kind: string
  confirmed_by: string | null
  closed_by: string | null
  review_note: string
  created_at: string
  updated_at: string | null
}

export type DefectListItem = Pick<DefectItem,
  'id' | 'code' | 'project_id' | 'version_id' | 'test_case_id' | 'test_case_code' | 'test_case_title' |
  'title' | 'severity' | 'defect_type' | 'status' | 'root_cause' | 'verification_status' |
  'source_kind' | 'linked_cases' | 'created_at' | 'updated_at'
>

// ---- 驾驶舱、进化中心、报告、模型与任务

export type GateDecision = 'ALLOW' | 'WARN' | 'BLOCK' | 'UNASSESSED'

export interface GateChecklistItem {
  key: string
  label: string
  severity?: 'block' | 'warn' | 'info' | string
  passed: boolean
  detail: string
}

export interface GateCaseBrief {
  id: string
  code: string
  title: string
  priority: string
  status: string
  version: number
  reason_code: string
  detail: string
}

export interface GateReasonItem {
  code: string
  label: string
  count?: number
  cases?: string[]
}

export interface GateP0Summary {
  total: number
  executed: number
  passed: number
  unexecuted_count: number
  stale_count: number
  failed_count: number
  unexecuted_ids: string[]
  stale_ids: string[]
  failed_ids: string[]
}

export interface ReleaseGate {
  build_id?: string
  environment?: string
  approval_issue?: string
  // 归档时原样回传预览摘要，让服务端检测预览之后发生的证据变动。
  evidence_hash?: string
  decision: GateDecision
  decision_cn?: string
  scope_level?: 'full' | 'partial'
  manifest_id?: string | null
  // 证据不足时为 null，图表和趋势计算需与真实的零分区分。
  quality_score: number | null
  evidence_sufficient?: boolean
  checklist: GateChecklistItem[]
  blocking_reasons?: GateReasonItem[]
  warning_reasons?: GateReasonItem[]
  blocking_defect_ids: string[]
  p0_summary?: GateP0Summary
  unexecuted_p0?: GateCaseBrief[]
  stale_p0?: GateCaseBrief[]
  failed_p0?: GateCaseBrief[]
  counts?: Record<string, number>
  summary: string
}

export interface VersionStats {
  requirements: number
  active_rules: number
  cases_total: number
  cases_approved: number
  cases_in_review: number
  cases_rule_changed: number
  regression_total: number
  exec_executed?: number
  exec_passed?: number
  exec_total?: number
  exec_stale?: number
  exec_coverage?: string
  exec_pass_rate: string
  reg_executed?: number
  reg_passed?: number
  reg_total?: number
  reg_stale?: number
  reg_coverage?: string
  reg_pass_rate: string
  exec_pass_rate_num: number | null
  reg_pass_rate_num: number | null
  p0_summary?: GateP0Summary
  counts?: Record<string, number>
  scope_level?: 'full' | 'partial'
  manifest_id?: string | null
  build_id?: string
  environment?: string
  defects_total: number
  defects_open: number
  defects_closed: number
  defects_pending: number
  fp_rate: string
  fp_rate_num: number | null
  sev: Record<DefectSeverity, number>
  open_sev: Record<DefectSeverity, number>
  by_type: Record<string, number>
}

export interface RadarPoint {
  dimension: CaseDimension
  label: string
  total: number
  approved: number
  passed: number
  score: number
}

export interface RiskHotspot {
  module: string
  cases: number
  failed: number
  rule_changed: number
  open_defects: number
  score: number
  level: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW'
}

export interface VersionTrendPoint {
  version_id: string
  version_name: string
  quality_score: number | null
  decision: GateDecision
  defects_total: number
  defects_open: number
  critical: number
  major: number
  reg_pass_rate: number | null
}

export interface UsageAggregate {
  requests: number
  input_tokens: number
  output_tokens: number
  by_model: Record<string, { requests: number; input_tokens: number; output_tokens: number }>
}

export interface CockpitData {
  project: { id: string; code?: string; name: string }
  version: { id: string; name: string; status: string } | null
  versions: Array<{ id: string; name: string; status: string }>
  stats?: VersionStats
  gate?: ReleaseGate
  layered_coverage?: LayeredCoverageResp | null
  radar?: RadarPoint[]
  top_risks?: RiskHotspot[]
  version_trend?: VersionTrendPoint[]
  recent_runs?: Array<{
    source?: string | null
    id: string
    kind: string
    status: string
    summary: Record<string, unknown>
    triggered_by: string
    started_at: string
  }>
  usage?: UsageAggregate
}

export interface DefectPattern {
  id: string
  title: string
  defect_type: string
  severity: DefectSeverity
  symptom: string
  root_cause_pattern: string
  prevention_rule: string
  occurrence_count: number
  linked_defect_ids: string[]
}

export interface ReleaseDecisionRecord {
  id: string
  version_id: string
  version_name: string
  manifest_id?: string | null
  scope_level?: 'full' | 'partial'
  decision: GateDecision
  quality_score: number | null
  checklist: GateChecklistItem[]
  blocking_defect_ids: string[]
  summary: string
  created_by: string
  created_at: string
}

export interface EvolutionTrendPoint {
  version_name: string
  quality_score: number | null
  defects_total: number
  fp_rate: number | null
  cases_approved: number
  regression_total: number
}

export interface EvolutionData {
  patterns: DefectPattern[]
  current_gate: ReleaseGate | null
  decisions: ReleaseDecisionRecord[]
  trend: EvolutionTrendPoint[]
}

export interface ReportTemplate {
  id: string
  project_id: string | null
  name: string
  description: string
  template_md: string
  is_default: boolean
}

export interface TestReportItem {
  id: string
  title: string
  template_id: string | null
  stats: { stats?: VersionStats; gate?: ReleaseGate }
  content_md: string
  created_by: string
  created_at: string
}

export interface ProviderSummary {
  type: string
}

export interface ModelDef {
  provider: string
  protocol: string
  upstream_url: string
  upstream_model: string
  enable_thinking?: boolean
  supports_vision?: boolean
  api_key_env?: string
  has_api_key?: boolean
  api_key_masked?: string
  [k: string]: unknown
}

export interface ModelsConfigResp {
  proxy_url: string
  proxy_healthy: boolean
  providers: Record<string, ProviderSummary>
  models: Record<string, ModelDef>
  routes: Record<string, string>
  usage: UsageAggregate
}

export interface TaskEventItem {
  type: string
  message?: string
  status?: string
  data?: Record<string, unknown>
  ts?: string
}

export interface RuntimeStatusResp {
  mode: 'docker' | 'kubernetes' | string
  healthy: boolean
  image: string
  image_ready?: boolean
  docker_daemon_ok?: boolean
  docker_version?: string
  namespace?: string
  active_tasks?: number
  active_containers?: number
  active_jobs?: number
  memory_limit?: string
  cpu_limit?: string
  timeout_s?: number
  note?: string
  error?: string
}

export type TaskScope = 'rules' | 'test_cases' | 'regression' | 'exploration' | 'autopilot'

export type AutopilotStageStatus = 'pending' | 'running' | 'completed' | 'skipped' | 'warning' | 'failed'

export interface AutopilotStageItem {
  key: string
  label: string
  status: AutopilotStageStatus
  child_task_id?: string | null
  summary?: string
  metrics?: Record<string, unknown>
}

export interface AutopilotTriggerPayload {
  version_id?: string | null
  requirement_ids?: string[]
  include_regression?: boolean
  build_id?: string
  environment?: string
  dimensions?: CaseDimension[]
  target_cases?: number
  custom_prompt?: string
  script_kind?: 'executable' | 'regression_api'
  run_rule_extraction?: boolean
  run_case_review?: boolean
  defer_review?: boolean
  run_script_and_execute?: boolean
  run_exploration?: boolean
  exploration_personas?: string[]
  exploration_max_steps?: number
  generate_report?: boolean
  force_refresh_context?: boolean
  req_concurrency?: number
  case_design_concurrency?: number
  exploration_concurrency?: number
  budget_minutes?: number | null
  run_smoke_first?: boolean
  model?: string | null
  force?: boolean
}

export interface AutopilotTriggerResp {
  task_id: string
  project_id: string
  version_id: string
  version_name: string
  status: string
}

export interface AutopilotPreviewItem {
  test_case_id: string
  code: string
  title: string
  priority: string
  status: string
  version: number
  requirement_id: string | null
  requirement_title: string
  origin: 'scope' | 'regression' | string
  is_mandatory: boolean
  script_status: 'ready' | 'product_defect' | 'unverified' | 'missing' | 'stale' | string
  script_version: number | null
  reason_code: string
  reason_detail: string
}

export interface AutopilotPreviewResp {
  valid: boolean
  invalid_requirement_ids: string[]
  version_id: string
  version_name: string
  scope_type: string
  scope_level: 'full' | 'partial'
  build_id: string
  environment: string
  requirement_ids: string[]
  requirements: Array<{ id: string; code: string; title: string }>
  include_regression: boolean
  counts: {
    total: number
    scope_cases: number
    regression_extra: number
    approved: number
    pending_review: number
    p0_total: number
    script_ready: number
    script_unverified: number
    script_missing: number
    script_stale: number
  }
  missing_scripts: Array<Record<string, unknown>>
  stale_scripts: Array<Record<string, unknown>>
  items: AutopilotPreviewItem[]
}

export interface SubAgentTelemetry {
  label: string
  status: string
  num_turns: number
  duration_ms: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
  tool_calls: Record<string, number>
  summary?: string
}

export interface AgentTelemetry {
  model_alias: string
  upstream_model?: string
  provider?: string
  protocol?: string
  total_turns: number
  duration_ms: number
  duration_api_ms?: number
  total_cost_usd?: number | null
  input_tokens: number
  output_tokens: number
  cache_read_tokens?: number
  cache_creation_tokens?: number
  total_tokens: number
  tool_calls: Record<string, number>
  total_tool_calls?: number
  guard_denials_count?: number
  skills?: string[]
  final_summary?: string
  sub_agents?: SubAgentTelemetry[]
  context_manifest?: ContextManifestSummary
}

export interface AgentTaskItem {
  // 详情响应携带的最后一条持久化事件 ID，作为 SSE 续传起点。列表摘要可能没有游标。
  event_cursor?: string
  id: string
  project_id: string
  version_id: string | null
  workflow: string
  status: 'running' | 'completed' | 'failed' | 'cancelled' | string
  model: string
  execution_mode?: 'docker' | 'kubernetes' | string
  container_ref?: string
  payload?: Record<string, unknown>
  result: Record<string, unknown> & {
    agent_telemetry?: AgentTelemetry
    stages?: AutopilotStageItem[]
    counts?: Record<string, number>
    run_id?: string
    report_id?: string
    exploration_session_ids?: string[]
    child_task_ids?: string[]
    gate_decision?: string
    quality_score?: number | null
    scope_level?: 'full' | 'partial' | string
    scope_completion?: { planned: number; executed: number; passed: number; failed: number; blocked: number; skipped?: number; pending?: number }
    ttfr_ms?: number | null
    budget_exhausted?: boolean
    smoke_run_id?: string | null
  }
  error: string | null
  events: TaskEventItem[]
  event_count?: number
  created_by: string
  started_at: string
  finished_at: string | null
}


export interface ExplorationPersona {
  id: string
  label: string
  desc: string
}

export interface ExplorationStepLog {
  video_clip?: number | null
  video_offset_s?: number | null
  ui_anomalies?: Array<Record<string, unknown>>
  review?: { purpose: string; expected: string; observation: string; advice: string; has_anomaly: boolean }
  timings_ms?: { total?: number }
  step: number
  action: string
  target: string
  url: string
  title: string
  screenshot?: string
  state_hash?: string
  revisited: boolean
  console_errors: string[]
  failed_requests: Array<{ status: number; method: string; url: string; body?: string }>
  business_errors?: Array<Record<string, unknown>>
  note?: string
  ts: string
}

export interface ExplorationSessionItem {
  artifacts_meta?: RecordingMeta
  id: string
  project_id: string
  version_id: string
  requirement_id: string | null
  title: string
  charter: string
  persona: string
  surface_code: string
  actor: string
  start_path: string
  max_steps: number
  allow_destructive: boolean
  status: 'running' | 'completed' | 'failed'
  model: string
  task_id: string
  steps_executed: number
  pages_visited_count: number
  findings_count: number
  cases_proposed_count: number
  summary: string
  error: string
  created_by: string
  started_at: string
  finished_at: string | null
  pages_visited?: string[]
  step_logs?: ExplorationStepLog[]
  defects?: Array<{ id: string; code: string; title: string; severity: DefectSeverity; defect_type: string; status: string }>
  proposed_cases?: Array<{ id: string; code: string; title: string; priority: CasePriority; dimension: CaseDimension; status: string }>
}

export interface ExplorationCharterSuggestion {
  title: string
  persona: string
  surface_code: string
  actor: string
  requirement_id?: string | null
  start_path: string
  max_steps: number
  charter: string
  source: string
}

export interface ProjectModelUsage {
  totals: { model: string; runs: number; tokens: number; cost: number | null; priced: number }[]
  runs: {
    id: string
    task_id: string
    workflow: string
    model: string
    versions: Record<string, string>
    tokens: number
    duration_ms: number
    status: string
  }[]
}

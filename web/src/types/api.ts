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
  db_type: 'mysql' | 'postgres'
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
  id: string
  project_id: string
  name: string
  description: string
  status: 'active' | 'released' | 'archived'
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
export type CaseStatus = 'draft' | 'in_review' | 'approved' | 'rule_changed'

export interface CaseExpectation {
  id: string
  check: string
  text: string
  key_values?: string[]
}

export interface TestScriptSummary {
  id: string
  version: number
  kind: 'executable' | 'regression_api'
  filename: string
  source_code: string
  assertions: Array<{ expectation_id?: string; op?: string; expected?: string }>
  change_reason?: string
}

export interface TestCaseItem {
  id: string
  code: string
  project_id: string
  version_id: string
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
  rationale: string
  status: CaseStatus
  in_regression: boolean
  regression_kind: 'api' | 'ui'
  version: number
  locked_hash: string | null
  review_feedback: Record<string, unknown> | null
  reviewed_by: string | null
  reviewed_at: string | null
  latest_script: TestScriptSummary | null
  created_at: string
}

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

export interface ReviewCaseVerdict {
  case_code?: string
  test_case_code?: string
  test_case_id?: string
  verdict?: 'pass' | 'needs_revision' | 'reject' | string
  issues?: string[]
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

// ---- 执行记录与缺陷中心

export interface TestRunSummary {
  id: string
  project_id: string
  version_id: string
  kind: 'requirement' | 'regression'
  scope: Record<string, unknown>
  status: string
  model: string
  summary: {
    total?: number
    passed?: number
    failed?: number
    errors?: number
    skipped?: number
    [k: string]: unknown
  }
  triggered_by: string
  started_at: string
  finished_at: string | null
}

export interface ExpectationResultItem {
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

export interface TestResultDetail {
  id: string
  test_case_id: string | null
  test_case_code: string
  script_version?: number
  outcome: 'passed' | 'failed' | 'error' | 'skipped' | string
  duration_s: number
  expectation_results: ExpectationResultItem[]
  cleanup_results: CleanupResultItem[]
  evidence: Array<string | Record<string, unknown>>
  error_message: string
  diagnosis_category: string | null
  diagnosis_reasoning: string | null
  healed_script_version: number | null
}

export interface TestRunDetail extends TestRunSummary {
  results: TestResultDetail[]
}

export type DefectSeverity = 'critical' | 'major' | 'minor' | 'trivial'
export type DefectStatus = 'pending_confirm' | 'open' | 'closed' | 'rejected_fp'

export interface DefectItem {
  id: string
  code: string
  project_id: string
  version_id: string
  requirement_id: string | null
  test_case_id: string | null
  test_case_code: string
  test_case_title: string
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

// ---- 驾驶舱、进化中心、报告、模型与任务

export interface GateChecklistItem {
  key: string
  label: string
  passed: boolean
  detail: string
}

export interface ReleaseGate {
  decision: 'ALLOW' | 'WARN' | 'BLOCK'
  quality_score: number
  checklist: GateChecklistItem[]
  blocking_defect_ids: string[]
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
  exec_pass_rate: string
  reg_pass_rate: string
  exec_pass_rate_num: number | null
  reg_pass_rate_num: number | null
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
  quality_score: number
  decision: 'ALLOW' | 'WARN' | 'BLOCK'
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
  radar?: RadarPoint[]
  top_risks?: RiskHotspot[]
  version_trend?: VersionTrendPoint[]
  recent_runs?: Array<{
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
  decision: 'ALLOW' | 'WARN' | 'BLOCK'
  quality_score: number
  checklist: GateChecklistItem[]
  blocking_defect_ids: string[]
  summary: string
  created_by: string
  created_at: string
}

export interface EvolutionTrendPoint {
  version_name: string
  quality_score: number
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
  key_env?: string
  has_inline_key?: boolean
  has_env_key?: boolean
  has_key?: boolean
  key_masked?: string
}

export interface ModelDef {
  provider: string
  protocol: string
  upstream_url: string
  upstream_model: string
  enable_thinking?: boolean
  api_key_env?: string
  has_api_key?: boolean
  has_env_key?: boolean
  api_key_masked?: string
  provider_has_key?: boolean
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
  mode: 'local' | 'docker' | 'kubernetes' | string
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

export type TaskScope = 'rules' | 'test_cases' | 'regression' | 'exploration'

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
}

export interface AgentTaskItem {
  id: string
  project_id: string
  version_id: string | null
  workflow: string
  status: 'running' | 'completed' | 'failed' | 'cancelled' | string
  model: string
  execution_mode?: 'local' | 'docker' | 'kubernetes' | string
  container_ref?: string
  payload?: Record<string, unknown>
  result: Record<string, unknown> & { agent_telemetry?: AgentTelemetry }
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
  note?: string
  ts: string
}

export interface ExplorationSessionItem {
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

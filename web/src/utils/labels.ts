// 全站中文标签映射、格式化工具与枚举常量

export const AUTH_STRATEGY_OPTIONS = [
  {
    value: 'ai_auto',
    label: 'AI 自动看页面登录（推荐，免填接口和密钥）',
    shortLabel: 'AI 自动登录',
    desc: '只需在测试账号里填手机号/用户名、密码或验证码（或直接填 Token），AI 会识别登录页面并自动登录。',
  },
  {
    value: 'phone_test_mode',
    label: '手动配置：测试模式手机号直登',
    shortLabel: '测试模式直登',
    desc: '手动指定测试模式登录接口与字段，适合跳过页面直接调接口登录。',
  },
  {
    value: 'phone_sms',
    label: '手动配置：手机号 + 固定验证码接口',
    shortLabel: '手机号+验证码',
    desc: '手动指定验证码登录接口路径与加密方式，适合跳过页面直接调接口登录。',
  },
  {
    value: 'static_token',
    label: '固定登录令牌（直接填 Token）',
    shortLabel: '固定 Token',
    desc: '无需走登录流程，直接把配置好的 Token 放到请求头或浏览器里。',
  },
  {
    value: 'custom_plugin',
    label: '手动配置：自定义登录脚本',
    shortLabel: '自定义脚本',
    desc: '加载项目级 Python 登录脚本，适合需要特殊多步加密协议的场景。',
  },
] as const

export const SURFACE_KIND_OPTIONS = [
  { value: 'web', label: 'PC Web' },
  { value: 'h5', label: 'H5 移动端' },
  { value: 'api', label: '后端接口 API' },
  { value: 'miniapp', label: '小程序' },
] as const

// 只替换系统默认显示名，保留接口原值和用户自定义的名称。
export function versionLabel(version: { name: string; is_baseline?: boolean }): string {
  return version.is_baseline && version.name === 'develop_基线版本' ? '全部版本' : version.name
}

export function versionDescription(version: { description: string; is_baseline?: boolean }): string {
  if (version.is_baseline && version.description === '项目基线版本：聚合所有子版本的需求、用例、缺陷与测试结果') {
    return '在这里查看所有子版本的需求、用例、缺陷和测试结果。'
  }
  return version.description
}

export const VERSION_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  active: { label: '进行中', pill: 'pill-primary' },
  released: { label: '已发布', pill: 'pill-success' },
  archived: { label: '已归档', pill: 'pill-muted' },
}

export const RULE_CATEGORY_OPTIONS = [
  { value: 'business', label: '通用业务规则' },
  { value: 'permission', label: '权限与数据范围' },
  { value: 'calc', label: '金额与计算口径' },
  { value: 'state', label: '状态流转规则' },
  { value: 'validation', label: '参数与表单校验' },
  { value: 'integration', label: '跨端联动规则' },
  { value: 'security', label: '安全规范' },
] as const

export const KNOWLEDGE_CATEGORY_OPTIONS = [
  { value: 'history_req', label: '历史需求文档' },
  { value: 'prototype', label: '原型图' },
  { value: 'design', label: '设计文档' },
  { value: 'history_case', label: '历史测试用例' },
  { value: 'history_defect', label: '缺陷清单' },
  { value: 'domain', label: '领域知识' },
  { value: 'code_scan', label: '代码库扫描' },
] as const

export const REQUIREMENT_FILE_ROLES = [
  { value: 'prd', label: '需求文档 (PRD)' },
  { value: 'prototype', label: '原型图 / 界面稿' },
  { value: 'design', label: '技术设计文档' },
  { value: 'api_spec', label: '接口说明文档' },
] as const

export const DIMENSION_OPTIONS = [
  { value: 'functional', label: '功能测试' },
  { value: 'ux', label: '交互体验' },
  { value: 'unit', label: '规则/单元' },
  { value: 'security', label: '安全与权限' },
  { value: 'integration', label: '多端集成' },
] as const

export const DIMENSION_LABELS: Record<string, string> = Object.fromEntries(
  DIMENSION_OPTIONS.map((item) => [item.value, item.label]),
)

export const PRIORITY_OPTIONS = ['P0', 'P1', 'P2', 'P3'] as const

export const CASE_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  draft: { label: '草稿', pill: 'pill-muted' },
  in_review: { label: '待评审', pill: 'pill-primary' },
  approved: { label: '已生效', pill: 'pill-success' },
  rule_changed: { label: '需重新核对', pill: 'pill-warning' },
  rejected: { label: '已淘汰', pill: 'pill-muted' },
}

export const SCRIPT_VERIFICATION_MAP: Record<string, { label: string; pill: string }> = {
  passed: { label: '两次运行均通过', pill: 'pill-success' },
  product_defect: { label: '运行时发现缺陷', pill: 'pill-warning' },
  unverified: { label: '未经实跑验证', pill: 'pill-danger' },
}

export const SEVERITY_MAP: Record<string, { label: string; pill: string; color: string }> = {
  critical: { label: '致命', pill: 'pill-danger', color: '#c4322b' },
  major: { label: '严重', pill: 'pill-warning', color: '#b54708' },
  minor: { label: '一般', pill: 'pill-primary', color: '#165dff' },
  trivial: { label: '提示', pill: 'pill-muted', color: '#667085' },
}

export const DEFECT_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  pending_confirm: { label: '待确认', pill: 'pill-warning' },
  open: { label: '未修复', pill: 'pill-danger' },
  closed: { label: '已关闭', pill: 'pill-success' },
  rejected_fp: { label: '误报驳回', pill: 'pill-muted' },
}

export const VERIFICATION_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  pending_retest: { label: '复测中', pill: 'pill-primary' },
  verified: { label: '复测通过', pill: 'pill-success' },
  reopened: { label: '复测失败重开', pill: 'pill-danger' },
  blocked: { label: '复测受阻', pill: 'pill-warning' },
  exception_closed: { label: '例外关闭', pill: 'pill-muted' },
}

export const DEFECT_SOURCE_LABELS: Record<string, string> = {
  requirement: '可执行用例',
  executable: '可执行用例',
  regression: '回归用例',
  exploration: 'AI 自主探索',
  spec_conflict: '需求/源码冲突审计',
  auth_replay: '权限回放',
  fix_verify: '修复复测',
  manual: '人工录入',
}

export function defectOrigin(kind: string) {
  if (kind === 'manual') return 'manual'
  return Object.hasOwn(DEFECT_SOURCE_LABELS, kind) ? 'ai' : 'unknown'
}

export function normalizeWorkflow(workflow?: string | null): string {
  return (workflow || '').trim()
}

export const WORKFLOW_LABELS: Record<string, string> = {
  rule_extraction: '从历史资料与代码提炼规则',
  case_design: 'AI 生成测试用例',
  case_import: '导入旧用例 AI 生成',
  case_review: 'AI 辅助评审用例',
  script_generation: 'AI 生成自动化脚本',
  test_execution: '执行测试并分析失败原因',
  failure_triage: '分析失败原因并尝试修复脚本',
  exploration: 'AI 自主逛页面找问题',
  full_auto: '一键全自动 AI 测试（全智能体串联）',
}

export const DIAGNOSIS_LABELS: Record<string, { label: string; pill: string }> = {
  product_defect: { label: '产品 Bug', pill: 'pill-danger' },
  script_issue: { label: '脚本需修复（AI 自动重修）', pill: 'pill-primary' },
  env_issue: { label: '测试环境异常', pill: 'pill-warning' },
  expectation_outdated: { label: '预期标准可能已过期', pill: 'pill-warning' },
}

export const GATE_DECISION_MAP: Record<string, { label: string; pill: string; boxClass: string }> = {
  ALLOW: { label: '建议放行', pill: 'pill-success', boxClass: 'callout-success' },
  WARN: { label: '有风险需确认', pill: 'pill-warning', boxClass: 'callout-warning' },
  BLOCK: { label: '暂不建议上线', pill: 'pill-danger', boxClass: 'callout-danger' },
  UNASSESSED: { label: '未评估', pill: 'pill-muted', boxClass: 'callout-info' },
}

export const OBSERVATION_OUTCOME_MAP: Record<string, { label: string; pill: string }> = {
  failed: { label: '检查未通过', pill: 'pill-danger' },
  passed: { label: '已通过', pill: 'pill-success' },
  error: { label: '执行异常', pill: 'pill-warning' },
  timeout: { label: '超时', pill: 'pill-warning' },
  skipped: { label: '已跳过', pill: 'pill-muted' },
  different_assertion: { label: '其他检查项失败', pill: 'pill-primary' },
}

export const SCRIPT_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  ready: { label: '就绪', pill: 'pill-success' },
  product_defect: { label: '已知缺陷脚本', pill: 'pill-warning' },
  unverified: { label: '待验证试跑', pill: 'pill-primary' },
  missing: { label: '缺失脚本', pill: 'pill-danger' },
  stale: { label: '版本/哈希过期', pill: 'pill-danger' },
}

export const ROUTE_KEY_LABELS: Record<string, { label: string; desc: string }> = {
  default: { label: '全局默认', desc: '下面未单独指定的环节，统一默认使用这个模型' },
  rule_extraction: { label: '规则提炼', desc: '扫描本地代码库、整理历史资料并提炼项目业务规则' },
  case_design: { label: '用例生成', desc: '参考需求、业务规则和代码，从不同角度设计测试用例' },
  case_review: { label: '用例评审', desc: '按照检查清单和业务规则找出用例中的错误和遗漏，并自动修改' },
  script_generation: { label: '脚本编写', desc: '根据已生效的用例生成自动化测试脚本或接口回归脚本' },
  failure_triage: { label: '失败分析与修复', desc: '判断失败是因为产品缺陷、脚本错误、环境不稳定，还是预期结果需要更新' },
  exploration: { label: '自主探索', desc: '操作浏览器，检查页面报错、服务器错误和访问权限问题' },
  ai_login: { label: '自动登录', desc: '识别登录页控件结构并规划自动登录步骤（仅看结构，不碰密码）' },
  vision: { label: '原型图识别', desc: '上传 png/jpg 原型图或设计稿时，用来自动看懂页面布局与按钮' },
}

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return '-'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function formatNumber(n: number | null | undefined): string {
  if (n === null || n === undefined) return '0'
  return new Intl.NumberFormat('zh-CN').format(n)
}

export function formatBytes(bytes: number): string {
  if (!bytes) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export function authStrategyLabel(strategy?: string): string {
  const found = AUTH_STRATEGY_OPTIONS.find((item) => item.value === strategy)
  return found ? found.shortLabel : strategy || '默认登录'
}

export function ruleCategoryLabel(cat?: string): string {
  const found = RULE_CATEGORY_OPTIONS.find((item) => item.value === cat)
  return found ? found.label : cat || '通用'
}

export function knowledgeCategoryLabel(cat?: string): string {
  const found = KNOWLEDGE_CATEGORY_OPTIONS.find((item) => item.value === cat)
  return found ? found.label : cat || '其他'
}

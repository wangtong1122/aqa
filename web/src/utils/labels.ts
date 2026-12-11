// 全站中文标签映射、格式化工具与枚举常量

export const AUTH_STRATEGY_OPTIONS = [
  {
    value: 'phone_test_mode',
    label: '全媒体测试模式（选择测试模式 + 手机号直登）',
    shortLabel: '测试模式直登',
    desc: '页面选择测试模式并输入手机号直接登录；接口按配置 POST 手机号。',
  },
  {
    value: 'phone_sms',
    label: '手机号 + 固定验证码（支持明文 / AES-ECB）',
    shortLabel: '手机号+验证码',
    desc: '适用于工作号、智慧审计、全球通 H5 等手机号加固定测试验证码登录方式。',
  },
  {
    value: 'static_token',
    label: '静态 Authorization Token（免握手直传）',
    shortLabel: '静态 Token',
    desc: '直接配置静态请求头与前缀，同时支持 API 请求头和浏览器页面注入。',
  },
  {
    value: 'custom_plugin',
    label: '自定义 Python 鉴权插件（复杂握手协议）',
    shortLabel: '自定义插件',
    desc: '加载项目级 Python 插件（api_login / ui_login），用于 FinOps 两步握手等复杂协议。',
  },
] as const

export const SURFACE_KIND_OPTIONS = [
  { value: 'web', label: 'PC Web' },
  { value: 'h5', label: 'H5 移动端' },
  { value: 'api', label: '后端接口 API' },
  { value: 'miniapp', label: '小程序' },
] as const

export const VERSION_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  active: { label: '进行中', pill: 'pill-primary' },
  released: { label: '已发布', pill: 'pill-success' },
  archived: { label: '已归档', pill: 'pill-muted' },
}

export const RULE_CATEGORY_OPTIONS = [
  { value: 'business', label: '通用业务规则' },
  { value: 'permission', label: '权限与数据红线' },
  { value: 'calc', label: '计算口径与对账' },
  { value: 'state', label: '状态流转约束' },
  { value: 'validation', label: '参数与表单校验' },
  { value: 'integration', label: '跨端协同契约' },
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

export const DIMENSION_LABELS: Record<string, string> = {
  functional: '功能测试',
  ux: '交互体验',
  unit: '规则/单元',
  security: '安全与权限',
  integration: '多端集成',
}

export const PRIORITY_OPTIONS = ['P0', 'P1', 'P2', 'P3'] as const

export const CASE_STATUS_MAP: Record<string, { label: string; pill: string }> = {
  draft: { label: '草稿', pill: 'pill-muted' },
  in_review: { label: '待评审', pill: 'pill-primary' },
  approved: { label: '已锁定', pill: 'pill-success' },
  rule_changed: { label: '规则变更待复审', pill: 'pill-warning' },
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
  closed: { label: '关闭', pill: 'pill-success' },
  rejected_fp: { label: '误报驳回', pill: 'pill-muted' },
}

export const DEFECT_SOURCE_LABELS: Record<string, string> = {
  requirement: '可执行用例',
  executable: '可执行用例',
  regression: '回归用例',
  exploration: 'AI 自主探索',
  manual: '手动录入',
}

export const WORKFLOW_LABELS: Record<string, string> = {
  w0_import: 'W0 历史资产与代码扫描',
  w1_design: 'W1 多维度用例生成',
  w15_review: 'W1.5 AI 用例评审',
  w2_script: 'W2 自动化脚本生成',
  w3_run: 'W3 测试执行与根因诊断',
  w4_exploration: 'W4 AI 自主探索逛页面',
}

export const DIAGNOSIS_LABELS: Record<string, { label: string; pill: string }> = {
  product_defect: { label: '产品缺陷', pill: 'pill-danger' },
  script_issue: { label: '脚本问题（可自愈）', pill: 'pill-primary' },
  env_issue: { label: '环境异常', pill: 'pill-warning' },
  spec_outdated: { label: '预期疑似过期', pill: 'pill-warning' },
}

export const GATE_DECISION_MAP: Record<string, { label: string; pill: string; boxClass: string }> = {
  ALLOW: { label: '建议放行 (ALLOW)', pill: 'pill-success', boxClass: 'callout-success' },
  WARN: { label: '风险提示 (WARN)', pill: 'pill-warning', boxClass: 'callout-warning' },
  BLOCK: { label: '阻断发布 (BLOCK)', pill: 'pill-danger', boxClass: 'callout-danger' },
}

export const ROUTE_KEY_LABELS: Record<string, { label: string; desc: string }> = {
  default: { label: '默认兜底模型', desc: '未单独指定路由的工作流默认使用的模型别名' },
  w1_design: { label: 'W1 用例设计模型', desc: '负责多维度测试用例生成与业务规则分析（建议主力推理模型）' },
  w2_script: { label: 'W2 脚本编写模型', desc: '负责编写与自愈 pytest 接口/UI 自动化脚本（建议代码能力强模型）' },
  w3_triage: { label: 'W3 根因诊断模型', desc: '负责执行失败分诊、缺陷归类与根因定位' },
  vision: { label: '视觉识图模型 (VL)', desc: '用于解析原型图（png/jpg）与文档内嵌截图的多模态模型' },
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

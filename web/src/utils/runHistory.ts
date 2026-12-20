import { ref, shallowRef, watch } from 'vue'
import type { ResultContext } from '@/types/api'
import { DIAGNOSIS_LABELS } from './labels'
import { useLatestRequest } from './useLatestRequest'

export const runKinds: Record<string, string> = {
  requirement: '需求测试', regression: '回归测试', repro: '缺陷复现', fix_verify: '修复验证', trial: '脚本试跑',
}
export const runStates: Record<string, string> = {
  running: '执行中', queued: '排队中', completed: '已完成', failed: '执行失败', cancelled: '已取消',
}
export const outcomes: Record<string, { label: string; pill: string }> = {
  passed: { label: '通过', pill: 'pill-success' },
  failed: { label: '未通过', pill: 'pill-danger' },
  error: { label: '异常', pill: 'pill-warning' },
  skipped: { label: '跳过', pill: 'pill-muted' },
}

export function runKindLabel(run: { kind: string; source?: string | null }) {
  return run.source === 'fix_verify' ? runKinds.fix_verify : runKinds[run.kind] || run.kind
}

export const verificationLabels: Record<string, string> = {
  passed: '验证通过', failed: '验证未通过', blocked: '验证受阻', running: '验证中',
}

function status(label: string, pill: string, note = '') {
  return { label, pill, note }
}

// 未开启诊断时，系统也可能默认归类为产品问题。避免把推测显示成已确认的 Bug。
export function diagnosisLabel(result: ResultContext) {
  const cause = result.diagnosis_category
  if (!cause) return
  if (cause === 'product_defect' && !['open', 'closed'].includes(result.defect_status || '')) {
    return { label: '疑似产品问题', pill: 'pill-warning' }
  }
  return DIAGNOSIS_LABELS[cause] || { label: cause, pill: 'pill-muted' }
}

// outcome 保留给检查统计和筛选。复现必须命中目标缺陷，修复验证只采用这一次的正式结论。
export function resultStatus(result: ResultContext, kind?: string) {
  const { outcome, diagnosis_category: cause, defect_status: defect, verification_status: verification } = result
  const purpose = result.purpose || kind
  if (outcome === 'skipped') return status('已跳过', 'pill-muted')
  if (outcome === 'timeout') return status('执行超时', 'pill-warning')
  if (outcome === 'error' || outcome === 'failed') {
    if (cause === 'script_issue' || result.healed_script_version) {
      return status('脚本异常', 'pill-warning', result.healed_script_version ? '脚本已更新，需要重新执行用例。' : '')
    }
    if (cause === 'env_issue') return status('环境异常', 'pill-warning')
    if (cause === 'expectation_outdated') return status('预期待核对', 'pill-warning')
    if (outcome === 'error') return status('执行异常', 'pill-warning')
  }
  if (outcome !== 'passed' && outcome !== 'failed') return status('结果待确认', 'pill-muted')

  if (purpose === 'fix_verify') {
    if (verification === 'blocked' || result.healed_script_version) {
      return status('验证受阻', 'pill-warning', '本次验证无法确认修复，请查看修复复测记录。')
    }
    if (verification === 'running') return status('验证中', 'pill-primary')
    if (verification === 'failed') {
      return status('验证未通过', 'pill-danger', outcome === 'passed' ? '当前用例通过，但本次修复验证仍有其他检查未通过。' : '')
    }
    if (verification === 'passed' && outcome === 'passed' && result.is_valid_for_gate !== false) {
      return status('验证通过', 'pill-success')
    }
    return status('验证待确认', 'pill-warning', '暂无可核实的修复验证结论。')
  }

  if (outcome === 'passed' && result.is_valid_for_gate === false) {
    return status('证据不足', 'pill-warning', '本次结果不满足门禁要求，请核对脚本和检查点。')
  }
  if (defect === 'rejected_fp') return status('已判误报', 'pill-muted')
  if (purpose === 'repro') {
    if (outcome === 'passed' && result.is_valid_for_gate === true && result.target_code) {
      return status('缺陷未复现', 'pill-success', '本次用例未触发原问题，仍需修复验证才能确认缺陷已修复。')
    }
    if (outcome === 'failed' && result.defect_code) {
      return status('缺陷已复现', 'pill-warning', '本次用例再次触发了目标缺陷。')
    }
    return status('复现待确认', 'pill-warning', '当前证据不足，无法判断是否复现了原问题。')
  }
  if (outcome === 'passed') return status('测试通过', 'pill-success')
  if (result.defect_code && (defect === 'open' || defect === 'closed')) return status('发现缺陷', 'pill-danger')
  if (defect === 'pending_confirm') return status('缺陷待确认', 'pill-warning', '已登记缺陷，尚待确认。')
  if (cause === 'product_defect') return status('疑似缺陷', 'pill-warning', '仅有原因分类，尚无本次执行对应的已确认缺陷。')
  return status('检查未通过', 'pill-danger', '原因尚未确定，请查看检查点和执行日志。')
}

export function useRunHistory<T>(fetchPage: (page: number, size: number) => Promise<{ items: T[]; total: number }>) {
  const page = ref(1)
  const pageSize = 10
  const total = ref(0)
  const items = shallowRef<T[]>([])
  const error = ref('')
  const loading = ref(false)
  const begin = useLatestRequest()

  async function load() {
    const current = begin()
    loading.value = true
    error.value = ''
    try {
      const data = await fetchPage(page.value, pageSize)
      if (!current()) return
      items.value = data.items
      total.value = data.total
      page.value = Math.min(page.value, Math.max(1, Math.ceil(data.total / pageSize)))
    } catch (e) {
      if (current()) error.value = e instanceof Error ? e.message : '加载执行记录失败'
    } finally {
      if (current()) loading.value = false
    }
  }
  watch(page, load, { immediate: true })
  return { page, pageSize, items, total, loading, error, load }
}

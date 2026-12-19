import { WORKFLOW_LABELS } from '@/utils/labels'

const workflows: Record<string, string> = {
  ...WORKFLOW_LABELS,
  rule_extraction: '业务规则提炼',
  case_design: '测试用例生成',
  case_import: '旧用例导入',
  case_review: '测试用例评审',
  script_generation: '自动化脚本生成',
  test_execution: '测试执行',
  failure_triage: '失败原因分析',
  exploration: 'AI 自主探索',
  full_auto: '全自动 AI 测试',
  benchmark: '模型效果评测',
  source_index: '源码索引',
  report: '测试报告生成',
}

const statuses: Record<string, string> = {
  completed: '已完成', failed: '失败', cancelled: '已取消', running: '进行中', queued: '已排队',
}

// 已存通知只有纯文本，只拆分已知格式，其余消息原样显示。
export function describeNotice(message: string) {
  const task = message.match(/^([\w-]+) · ([\w-]{1,8}) · (completed|failed|cancelled|running|queued)$/)
  if (task) {
    const [, workflow, id, status] = task
    return {
      kind: status,
      title: (workflows[workflow] || workflow) + statuses[status],
      detail: '',
      taskId: id,
    }
  }
  const report = message.match(/^报告已生成 · (.+)$/s)
  if (report) return { kind: 'report', title: '报告已生成', detail: report[1] }
  const assignment = message.match(/^(.+?) 指派了 (\S+) · (.+)$/s)
  if (assignment) return { kind: 'assignment', title: assignment[1] + ' 指派了缺陷 ' + assignment[2], detail: assignment[3] }
  const review = message.match(/^发布检查 (\S+) 已由 (.+) (批准|退回)$/)
  if (review) {
    return {
      kind: review[3] === '批准' ? 'completed' : 'returned',
      title: '发布检查已' + review[3],
      detail: `审批人 ${review[2]} · 检查编号 ${review[1]}`,
    }
  }
  return { kind: 'message', title: message, detail: '' }
}

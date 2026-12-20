import assert from 'node:assert/strict'
import { test } from 'node:test'
import { loadModule } from './app-environment.mjs'

const { diagnosisLabel, resultStatus, runKindLabel } = await loadModule('/src/utils/runHistory.ts')
const failed = { outcome: 'failed', diagnosis_category: 'product_defect', is_valid_for_gate: true }
const confirmed = { ...failed, defect_code: 'D-1', defect_status: 'open' }
const label = result => resultStatus(Object.freeze(result)).label

test('confirmed defects, provisional diagnoses and technical failures have separate conclusions', () => {
  assert.equal(label(confirmed), '发现缺陷')
  assert.equal(label(failed), '疑似缺陷')
  assert.equal(diagnosisLabel(failed).label, '疑似产品问题')
  assert.equal(diagnosisLabel(confirmed).label, '产品 Bug')
  assert.equal(label({ ...confirmed, defect_status: 'pending_confirm' }), '缺陷待确认')
  assert.equal(label({ ...confirmed, defect_status: 'rejected_fp' }), '已判误报')
  assert.equal(label({ outcome: 'failed' }), '检查未通过')
  assert.equal(label({ ...failed, outcome: 'error' }), '执行异常')
  assert.equal(label({ ...confirmed, outcome: 'skipped' }), '已跳过')
  assert.equal(label({ ...failed, diagnosis_category: 'script_issue' }), '脚本异常')
  assert.equal(label({ ...failed, diagnosis_category: 'env_issue' }), '环境异常')
  assert.equal(label({ ...failed, diagnosis_category: 'expectation_outdated' }), '预期待核对')
  assert.equal(label({ outcome: 'passed' }), '测试通过')
})

test('non-reproduction requires a valid pass and does not imply repair', () => {
  const repro = { ...confirmed, purpose: 'repro', target_code: 'D-1' }
  assert.equal(label(repro), '缺陷已复现')
  assert.equal(label({ ...failed, purpose: 'repro' }), '复现待确认')
  assert.equal(label({ ...repro, outcome: 'passed' }), '缺陷未复现')
  assert.equal(label({ outcome: 'passed', is_valid_for_gate: true, purpose: 'repro' }), '复现待确认')
  assert.equal(label({ ...repro, outcome: 'passed', is_valid_for_gate: false }), '证据不足')
  assert.equal(label({ ...repro, diagnosis_category: 'env_issue' }), '环境异常')
})

test('fix verification uses the recorded decision, not an individual assertion or script repair', () => {
  assert.equal(runKindLabel({ kind: 'repro', source: 'fix_verify' }), '修复验证')
  const fix = { purpose: 'fix_verify', outcome: 'passed', is_valid_for_gate: true }
  assert.equal(label(fix), '验证待确认')
  assert.equal(label({ ...fix, verification_status: 'running' }), '验证中')
  assert.equal(label({ ...fix, verification_status: 'passed' }), '验证通过')
  assert.equal(label({ ...fix, verification_status: 'blocked' }), '验证受阻')
  assert.equal(label({ ...fix, verification_status: 'failed', outcome: 'failed' }), '验证未通过')
  assert.equal(label({ ...fix, verification_status: 'passed', healed_script_version: 2 }), '验证受阻')
  assert.equal(resultStatus({ outcome: 'passed', purpose: 'regression' }, 'repro').label, '测试通过')
})

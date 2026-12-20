import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { loadModule } from './app-environment.mjs'

const { caseLines, stepParts } = await loadModule('/src/utils/caseSteps.ts')
const { default: CaseStepSection } = await loadModule('/src/components/CaseStepSection.vue')

test('preview and save keep the order and punctuation of pasted case steps', () => {
  const first = '请求 GET /checkout?subtotal=10&shipping=3，核对 #payable。'
  const second = '打开 https://example.test/path#detail；检查 #order-list'
  const lines = caseLines(`  ${first}\r\n  \r\n${second}\n${first}\n`)
  assert.deepEqual(lines, [first, second, first])
  assert.deepEqual(caseLines(' \n\t'), [])
  for (const line of lines) {
    assert.equal(stepParts(line).map(part => part.text).join(''), line)
  }
  assert.deepEqual(stepParts(first).filter(part => part.code).map(part => part.text),
    ['GET /checkout?subtotal=10&shipping=3', '#payable'])
})

test('read-only case sections show numbered steps as plain text without edit controls', async () => {
  const app = createSSRApp(CaseStepSection, {
    title: '测试操作步骤', numbered: true, editable: false, startEditing: false, placeholder: '',
    modelValue: '读取 #subtotal\n\n检查 <strong>提示</strong>',
  })
  app.component('ElButton', { template: '<button />' })
  app.component('ElInput', { template: '<textarea />' })
  const html = await renderToString(app)
  assert.match(html, /<ol\b/)
  assert.equal(html.match(/<li\b/g)?.length, 2)
  assert.match(html, /<code[^>]*>#subtotal<\/code>/)
  assert.match(html, /&lt;strong&gt;提示&lt;\/strong&gt;/)
  assert.doesNotMatch(html, /<(button|textarea)\b/)
})

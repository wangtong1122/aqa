import assert from 'node:assert/strict'
import { test } from 'node:test'
import DOMPurify from 'dompurify'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { loadModule } from './app-environment.mjs'

const { default: MarkdownViewer } = await loadModule('/src/components/MarkdownViewer.vue')

// Node 下没有浏览器 DOM。检查交给清洗器的结构，并确认页面只使用清洗后的结果。
async function render(t, props) {
  const sanitize = t.mock.fn(() => '已清洗')
  DOMPurify.sanitize = sanitize
  t.after(() => { delete DOMPurify.sanitize })
  const html = await renderToString(createSSRApp(MarkdownViewer, props))
  assert.equal(sanitize.mock.callCount(), 1)
  assert.match(html, />已清洗<\//)
  return sanitize.mock.calls[0].arguments[0]
}

test('AI summaries keep headings, GFM tables, lists, line breaks and code', async t => {
  const content = [
    '## 探索总结', '', '| 编号 | 结果 |', '|---|---|', '| **DEF-1** | `/docs`<br>白屏 |',
    '', '- 核对请求', '', '第一行', '第二行', '', '```js', 'a < b', '```',
  ].join('\n')
  const raw = await render(t, { ai: true, content })
  assert.match(raw, /<h2>探索总结<\/h2>/)
  assert.match(raw, /<table>[\s\S]*<td><strong>DEF-1<\/strong><\/td>[\s\S]*<td><code>\/docs<\/code><br>白屏<\/td>/)
  assert.match(raw, /<li>核对请求<\/li>/)
  assert.match(raw, /第一行<br>\s*第二行/)
  assert.match(raw, /<pre><code[^>]*>a &lt; b/)
})

test('AI step text renders inline and keeps quoted HTML and image URLs inert', async t => {
  const raw = await render(t, { ai: true, inline: true, content: '**检查** <input> ![截图](/shot.png)' })
  assert.match(raw, /<strong>检查<\/strong> &lt;input&gt; <a href="\/shot.png">截图<\/a>/)
  assert.doesNotMatch(raw, /<(p|input|img)\b/)
})

test('document previews retain their existing image rendering', async t => {
  const raw = await render(t, { content: '![截图](/shot.png)' })
  assert.match(raw, /<img src="\/shot.png" alt="截图"/)
})

<script lang="ts">
import { Marked } from 'marked'
import DOMPurify from 'dompurify'

const options = { gfm: true, breaks: true }
const documentMarkdown = new Marked(options)
const aiMarkdown = new Marked({
  ...options,
  renderer: {
    // AI 经常引用被测页面的标签。按原文展示，保留表格内的换行。
    html({ raw, text }) {
      if (/^<br\s*\/?>$/i.test(text)) return '<br>'
      return this.text({ type: 'text', raw, text })
    },
    // 打开结果时不自动请求模型给出的图片地址。
    image(token) {
      const tokens = token.tokens.length ? token.tokens : [{ type: 'text', raw: '图片', text: '图片' }]
      return this.link({ ...token, type: 'link', tokens })
    },
  },
})
</script>

<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    content: string
    emptyText?: string
    ai?: boolean
    inline?: boolean
  }>(),
  {
    emptyText: '暂无文档内容',
  }
)

const renderedHtml = computed(() => {
  if (!props.content?.trim()) return ''
  // Markdown 可能包含原始 HTML，先渲染再清洗最终交给 v-html 的内容。
  const parser = props.ai ? aiMarkdown : documentMarkdown
  const raw = props.inline
    ? parser.parseInline(props.content, { async: false })
    : parser.parse(props.content, { async: false })
  return DOMPurify.sanitize(raw)
})
</script>

<template>
  <span v-if="inline" class="md-prose md-inline" v-html="renderedHtml" />
  <div v-else-if="renderedHtml" class="md-prose" v-html="renderedHtml" />
  <div v-else-if="!ai" class="md-empty">{{ emptyText }}</div>
</template>

<style scoped>
.md-empty {
  padding: 20px;
  text-align: center;
  color: var(--text-muted);
  font-size: 13px;
  background: var(--bg-hover);
  border: 1px dashed var(--border);
  border-radius: var(--radius-md);
}
</style>

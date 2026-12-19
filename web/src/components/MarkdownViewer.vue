<script setup lang="ts">
import { computed } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

const props = withDefaults(
  defineProps<{
    content: string
    emptyText?: string
  }>(),
  {
    emptyText: '暂无文档内容',
  }
)

marked.setOptions({
  gfm: true,
  breaks: true,
})

const renderedHtml = computed(() => {
  if (!props.content || !props.content.trim()) return ''
  // Markdown 可能包含原始 HTML，先渲染再清洗最终交给 v-html 的内容。
  const raw = marked.parse(props.content, { async: false }) as string
  return DOMPurify.sanitize(raw)
})
</script>

<template>
  <div v-if="renderedHtml" class="md-prose" v-html="renderedHtml" />
  <div v-else class="md-empty">{{ emptyText }}</div>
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

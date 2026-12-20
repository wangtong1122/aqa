<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { EditPen, List, Plus } from '@element-plus/icons-vue'
import type { InputInstance } from 'element-plus'
import { caseLines, stepParts } from '@/utils/caseSteps'

const props = defineProps<{
  title: string
  placeholder: string
  numbered?: boolean
  editable: boolean
  startEditing: boolean
}>()
const text = defineModel<string>({ required: true })
const lines = computed(() => caseLines(text.value))
const editing = ref(props.startEditing)
const input = ref<InputInstance>()

async function toggleEdit() {
  editing.value = !editing.value
  if (editing.value) {
    await nextTick()
    input.value?.focus()
  }
}
</script>

<template>
  <section class="case-section" :aria-label="title">
    <header>
      <h3><span v-if="numbered" class="required" aria-hidden="true">*</span>{{ title }}</h3>
      <span v-if="lines.length" class="count">{{ lines.length }} {{ numbered ? '步' : '条' }}</span>
      <el-button
        v-if="editable" text type="primary" size="small"
        :icon="editing ? List : lines.length ? EditPen : Plus"
        :aria-label="editing ? '预览' + title : (lines.length ? '编辑' : '添加') + title"
        @click="toggleEdit"
      >{{ editing ? '预览' : lines.length ? '编辑' : '添加' }}</el-button>
    </header>
    <div v-if="editable && editing" class="editor">
      <el-input
        ref="input" v-model="text" type="textarea" :autosize="{ minRows: numbered ? 3 : 1 }"
        resize="none" :aria-label="title" :aria-required="numbered" :placeholder="placeholder"
      />
      <span class="hint">每行一条，可粘贴多行</span>
    </div>
    <component :is="numbered ? 'ol' : 'ul'" v-else-if="lines.length" class="entries">
      <li v-for="(line, index) in lines" :key="index">
        <span v-if="numbered" class="number" aria-hidden="true">{{ index + 1 }}</span>
        <span class="entry-text">
          <template v-for="(part, i) in stepParts(line)" :key="i">
            <code v-if="part.code">{{ part.text }}</code>
            <template v-else>{{ part.text }}</template>
          </template>
        </span>
      </li>
    </component>
    <p v-else class="empty">未填写</p>
  </section>
</template>

<style scoped>
.case-section { padding: 12px 16px; }
.case-section + .case-section { border-top: 1px solid var(--border); }
header { display: flex; align-items: center; gap: 8px; min-height: 24px; }
header .el-button { margin-left: auto; }
h3 { margin: 0; font-size: 14px; color: var(--text-strong); }
.required { color: var(--danger); margin-right: 4px; }
.count, .hint, .empty { color: var(--text-muted); font-size: 12px; }
.editor, .empty { margin: 6px 0 0; }
.hint { display: block; margin-top: 4px; }
.entries { padding: 0; margin: 6px 0 0; list-style: none; }
li { display: flex; align-items: flex-start; gap: 10px; line-height: 24px; font-size: 14px; }
ul > li::before {
  content: '';
  flex: none;
  width: 6px;
  height: 6px;
  margin: 9px 3px 0;
  border-radius: 50%;
  background: var(--text-subtle);
}
ul > li + li { margin-top: 4px; }
ol > li + li { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--border-subtle); }
.number {
  flex: none;
  min-width: 24px;
  padding: 0 4px;
  border-radius: 12px;
  text-align: center;
  font-size: 13px;
  font-weight: 600;
  color: var(--primary);
  background: var(--bg-active);
}
.entry-text { min-width: 0; overflow-wrap: anywhere; white-space: pre-wrap; text-wrap: pretty; color: var(--text); }
code {
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--primary-soft);
  color: var(--primary);
  font: 13px/1.6 ui-monospace, Menlo, Consolas, monospace;
}
@media (max-width: 600px) {
  .case-section { padding: 10px 12px; }
  header .el-button { min-height: 32px; }
}
</style>

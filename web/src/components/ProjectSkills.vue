<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Upload } from '@element-plus/icons-vue'
import { request } from '@/api/client'

const labels = {
  rule_extraction: '规则提炼', case_design: '用例生成', case_import: '历史用例导入',
  case_review: '用例评审', script_generation: '脚本生成', exploration: '自主探索', failure_triage: '失败分析',
}
type Workflow = keyof typeof labels
interface Skill {
  name: string
  workflows: Workflow[]
  content: string
  enabled: boolean
}
interface Config { skills: Skill[]; revision: string }

const props = defineProps<{ project: string; writable: boolean }>()
const path = `/projects/${props.project}/skills`
const config = ref<Config>({ skills: [], revision: '' })
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const editing = ref(-1)
const dialog = ref(false)
const draft = ref<Skill>({ name: '', workflows: [], content: '', enabled: true })
const input = ref<HTMLInputElement>()
const enabledCount = computed(() => config.value.skills.filter(s => s.enabled).length)

async function load() {
  loading.value = true
  error.value = ''
  try {
    config.value = await request<Config>(path)
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function edit(index = -1) {
  const existing = config.value.skills[index]
  editing.value = index
  draft.value = existing
    ? { ...existing, workflows: [...existing.workflows] }
    : { name: '', workflows: ['case_design'], content: '', enabled: true }
  dialog.value = true
}

async function importMarkdown() {
  const file = input.value?.files?.[0]
  if (!file || !input.value) return
  input.value.value = ''
  if (!/\.md$/i.test(file.name) || file.size > 32768) {
    ElMessage.warning('请选择不超过 32 KiB 的 Markdown 文件')
    return
  }
  try {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
    // 仅导入正文。技能名称、作用范围和目录均由平台控制。
    const content = text.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '').trim()
    if (!content || content.length > 6000 || content.includes('\0')) {
      ElMessage.warning('正文应为 1 至 6000 字的纯文本，文件未导入')
      return
    }
    edit()
    draft.value.name = file.name.replace(/\.md$/i, '').slice(0, 60)
    draft.value.content = content
  } catch {
    ElMessage.error('读取失败，请使用 UTF-8 编码的 Markdown 文件')
  }
}

async function save(skills: Skill[]) {
  if (!props.writable || saving.value) return
  // 正文额度按实际挂载的工作流分别计算，同一技能在每个勾选的环节都占用额度。
  for (const stage of Object.keys(labels) as Workflow[]) {
    const chars = skills.reduce((sum, s) => sum + (s.enabled && s.workflows.includes(stage) ? s.content.length : 0), 0)
    if (chars > 8000) {
      ElMessage.warning(`${labels[stage]}的技能正文合计超过 8000 字，请精简内容或停用部分技能`)
      return
    }
  }
  saving.value = true
  try {
    // 每次保存会替换整组技能，带上读取时的修订号，防止覆盖他人刚提交的修改。
    config.value = await request<Config>(path, { method: 'PUT', body: { skills, revision: config.value.revision } })
    dialog.value = false
    ElMessage.success('项目技能已更新，新任务将采用此配置')
  } catch (e) {
    ElMessage.error((e as Error).message)
  } finally {
    saving.value = false
  }
}

function submit() {
  const skill = { ...draft.value, name: draft.value.name.trim(), content: draft.value.content.trim() }
  if (!skill.name || !skill.content || !skill.workflows.length) {
    ElMessage.warning('请填写名称、正文并选择至少一个生效环节')
    return
  }
  const skills = [...config.value.skills]
  if (skills.some((s, i) => i !== editing.value && s.name.toLowerCase() === skill.name.toLowerCase())) {
    ElMessage.warning('项目内已有同名技能，请更换名称')
    return
  }
  if (editing.value < 0) skills.push(skill)
  else skills[editing.value] = skill
  void save(skills)
}

async function remove(index: number) {
  const item = config.value.skills[index]
  try {
    await ElMessageBox.confirm(`确定删除「${item.name}」？如需暂时停用，可关闭开关保留内容。`, '删除项目技能', { type: 'warning' })
  } catch { return }
  await save(config.value.skills.filter(s => s !== item))
}

function toggle(index: number) {
  void save(config.value.skills.map((s, i) => i === index ? { ...s, enabled: !s.enabled } : s))
}

const revisions=ref<{id:string;replaced_by:string;created_at:string;skills:Skill[]}[]>([])
const historyOpen=ref(false)
async function showHistory(){
  try{
    revisions.value=await request<typeof revisions.value>(path+'/history')
    historyOpen.value=true
  } catch(e){ElMessage.error((e as Error).message)}
}
async function restore(skills:Skill[]){
  try {await ElMessageBox.confirm('恢复后将替换当前全部项目技能，当前配置会自动留档。','恢复历史版本')} catch{return}
  await save(skills)
  historyOpen.value=false
}
onMounted(load)
</script>

<template>
  <section v-loading="loading" class="project-skills">
    <header>
      <div class="summary">
        <h3>项目技能 <span>已启用 {{ enabledCount }} 个 · 已创建 {{ config.skills.length }} 个，最多 12 个</span></h3>
        <p>把团队的测试经验写成技能，告诉 AI 要重点测什么、怎么判断结果。启用后，AI 会在本项目新任务的指定环节参考这些要求。</p>
      </div>
      <div class="actions">
        <el-button link @click="showHistory">版本历史</el-button>
        <el-button link :disabled="loading || saving" @click="load">重新加载</el-button>
        <template v-if="writable && config.revision">
          <input ref="input" hidden type="file" accept=".md" @change="importMarkdown" />
          <el-button :icon="Upload" :disabled="saving || config.skills.length >= 12" @click="input?.click()">导入 Markdown</el-button>
          <el-button type="primary" :icon="Plus" :disabled="saving || config.skills.length >= 12" @click="edit()">新增技能</el-button>
        </template>
      </div>
    </header>
    <el-dialog v-model="historyOpen" title="最近 20 次替换前的技能配置" width="var(--dialog-form)" append-to-body>
      <el-empty v-if="!revisions.length" description="暂无旧版本"/>
      <details v-for="rev in revisions" :key="rev.id">
        <summary>{{ new Date(rev.created_at).toLocaleString() }} · {{ rev.replaced_by }} 更新前 · {{ rev.skills.length }} 项</summary>
        <div v-for="skill in rev.skills" :key="skill.name"><b>{{ skill.name }}</b><p style="white-space:pre-wrap">{{ skill.content }}</p></div>
        <el-button v-if="writable" :loading="saving" @click="restore(rev.skills)">恢复此版本</el-button>
      </details>
    </el-dialog>
    <el-alert v-if="error" type="error" :title="error" :closable="false" />
    <el-empty v-else-if="!config.skills.length && !loading" :image-size="68" description="还没有项目技能，AI 会按平台默认规范测试">
      <p>例如，给「用例生成」加一条要求：遇到满 100 元减 10 元的活动，要分别测试 99.99 元、100 元和 100.01 元。</p>
    </el-empty>
    <article v-for="(item, index) in config.skills" :key="item.name">
      <div class="summary">
        <strong>{{ item.name }}</strong>
        <div class="tags">
          <el-tag v-for="stage in item.workflows" :key="stage" size="small" type="info">{{ labels[stage] }}</el-tag>
        </div>
        <p>{{ item.content }}</p>
      </div>
      <div class="actions">
        <el-switch :model-value="item.enabled" :aria-label="`启用${item.name}`" :disabled="!writable || saving" @change="toggle(index)" />
        <el-button link type="primary" :disabled="saving" @click="edit(index)">{{ writable ? '编辑' : '查看' }}</el-button>
        <el-button v-if="writable" link type="danger" :disabled="saving" @click="remove(index)">删除</el-button>
      </div>
    </article>

    <el-dialog v-model="dialog" append-to-body width="var(--dialog-wide)" :close-on-click-modal="false"
      :title="editing < 0 ? '新增项目技能' : writable ? '编辑项目技能' : '查看项目技能'">
      <el-form label-position="top" :disabled="!writable || saving">
        <el-form-item label="技能名称" required>
          <el-input v-model="draft.name" maxlength="60" placeholder="例如 订单金额校验" />
        </el-form-item>
        <el-form-item label="在哪些环节使用（可多选）" required>
          <el-checkbox-group v-model="draft.workflows">
            <el-checkbox v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</el-checkbox>
          </el-checkbox-group>
        </el-form-item>
        <el-form-item label="希望 AI 怎么测试（可直接写，也支持 Markdown）" required>
          <el-input v-model="draft.content" type="textarea" :rows="9" maxlength="6000" show-word-limit
            placeholder="例如，满 100 元减 10 元时，检查 99.99 元不减，100 元和 100.01 元都减 10 元。" />
        </el-form-item>
        <el-switch v-model="draft.enabled" active-text="启用技能" />
        <p>同一环节启用的技能合计最多 8000 字。内容会发送给 AI，请勿填写真实账号、密钥或客户信息。</p>
      </el-form>
      <template #footer>
        <el-button :disabled="saving" @click="dialog = false">{{ writable ? '取消' : '关闭' }}</el-button>
        <el-button v-if="writable" type="primary" :loading="saving" @click="submit">保存技能</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
header, article, .actions, .tags { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
header, article { justify-content: space-between; padding: 16px 0; border-bottom: 1px solid var(--el-border-color-lighter); }
h3 { font-size: 16px; margin: 0; }
h3 span, p { font-size: 13px; font-weight: 400; color: var(--el-text-color-secondary); }
p { margin: 6px 0 0; line-height: 1.6; }
.summary { flex: 1; min-width: min(260px, 100%); overflow-wrap: anywhere; }
.summary p { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.tags { margin-top: 6px; gap: 6px; }
.actions .el-button { margin: 0; }
</style>

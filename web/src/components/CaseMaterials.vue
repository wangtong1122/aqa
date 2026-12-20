<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Download, Refresh, Upload } from '@element-plus/icons-vue'
import { request, uploadForm, downloadFile } from '@/api/client'
import { useAppStore } from '@/stores/app'

const store = useAppStore()

interface Revision {
  id: string
  filename: string
  size: number
  digest: string
  note: string
  created_by: string
  created_at: string
  retired_at: string | null
}
interface Receipt {
  id: string
  execution_id: string
  status: string
  created_at: string
  received_at: string | null
}

const emit = defineEmits<{ changed: [] }>()
const props = defineProps<{ project: string; version: string; caseId: string }>()
const root = `/projects/${props.project}/versions/${props.version}/test-cases/${props.caseId}`
const files = ref<Revision[]>([])
const events = ref<Receipt[]>([])
const enabled = ref(false)
const busy = ref(false)
const history = ref(false)
const note = ref('')
const input = ref<HTMLInputElement>()
// 接口同时返回历史修订。判断同名替换和是否启用回调时，只看当前生效的文件。
const active = computed(() => files.value.filter(f => !f.retired_at))
const callback = computed(() => active.value.find(f => f.filename === 'callback.json'))
const statuses: Record<string, string> = { waiting: '等待中', received: '已收到', consumed: '脚本已读取', closed: '已关闭', expired: '已超时' }
const editor = ref('')
const content = ref('')
const local = (value: string) => new Date(value).toLocaleString()

async function refresh() {
  const [versions, state] = await Promise.all([
    request<Revision[]>(root + '/materials'),
    request<{ enabled: boolean; events: Receipt[] }>(root + '/callbacks'),
  ])
  files.value = versions
  enabled.value = state.enabled
  events.value = state.events
}

async function perform(action: () => Promise<void>) {
  busy.value = true
  try {
    await action()
  } catch (err) {
    if (err instanceof Error) ElMessage.error(err.message)
  } finally {
    busy.value = false
  }
}

async function save(file: File, description: string) {
  if (file.size > 8 * 1024 * 1024) throw new Error('单个文件不能超过 8 MiB')
  if (active.value.some(f => f.filename.toLowerCase() === file.name.toLowerCase())) {
    await ElMessageBox.confirm(`替换 ${file.name} 后保留历史版本，需要重新执行用例。确认替换？`, '更新测试文件')
  }
  const body = new FormData()
  body.append('file', file)
  body.append('note', description)
  await uploadForm(root + '/materials', body)
  emit('changed')
  editor.value = ''
  note.value = ''
  await refresh()
  ElMessage.success('测试文件已保存。如脚本尚未使用该文件，请重新生成脚本。')
}

function choose() {
  const file = input.value?.files?.[0]
  if (input.value) input.value.value = ''
  if (file) perform(() => save(file, note.value))
}

function edit(name: string) {
  perform(async () => {
    const current = active.value.find(f => f.filename === name)
    content.value = current
      ? await request<string>(root + '/materials/' + current.id)
      : JSON.stringify(name === 'data.json' ? { name: '测试订单-{{unique}}', batch: '{{run_id}}' } :
          { timeout_s: 30, expected: { status: 'SUCCESS' } }, null, 2)
    editor.value = name
  })
}

function saveConfig() {
  // 在线编辑的配置也按物料上传，沿用文件替换、历史修订和执行快照机制。
  const file = new File([content.value], editor.value)
  perform(() => save(file, editor.value === 'data.json' ? '独立测试数据' : '必须核对外部通知'))
}

function remove(row: Revision) {
  perform(async () => {
    const extra = row.filename === 'callback.json' ? '此操作将取消回调检查。' : ''
    await ElMessageBox.confirm(`${extra}移除 ${row.filename} 后需要重新执行用例，历史记录仍可下载。`, '移除测试文件')
    await request(root + '/materials/' + row.id, { method: 'DELETE' })
    emit('changed')
    await refresh()
  })
}

onMounted(() => perform(refresh))
</script>

<template>
  <section v-loading="busy" class="materials">
    <header><strong>使用中的测试文件 · {{ active.length }} / 16</strong>
      <el-checkbox v-model="history">显示历史修订</el-checkbox>
      <el-button :icon="Refresh" @click="perform(refresh)">刷新</el-button>
    </header>
    <p>支持表格、文档、图片、音视频、JSON 和 ZIP 等。单份最多 8 MiB，合计 32 MiB。同名上传将保留旧版。请先移除或替换敏感信息。AI 会看到文件名和说明。</p>
    <div v-if="store.canEdit" class="actions">
      <el-input v-model="note" maxlength="500" placeholder="测试文件用途，例如用于订单批量导入，第二行应报错" />
      <input ref="input" type="file" hidden @change="choose">
      <el-button type="primary" :icon="Upload" @click="input?.click()">上传文件</el-button>
    </div>
    <el-table :data="history ? files : active" empty-text="尚未上传测试文件" :max-height="330">
      <el-table-column label="文件与用途" min-width="175">
        <template #default="{ row }">
          <strong>{{ row.filename }}</strong>
          <el-tag v-if="row.retired_at" type="info" size="small">历史</el-tag>
          <small>{{ row.note }}</small>
        </template>
      </el-table-column>
      <el-table-column label="修订" min-width="156">
        <template #default="{ row }">
          {{ row.created_by }} · {{ (row.size / 1024).toFixed(1) }} KiB
          <small :title="row.digest">{{ local(row.created_at) }} · {{ row.digest.slice(0, 8) }}</small>
        </template>
      </el-table-column>
      <el-table-column width="130" label="操作">
        <template #default="{ row }">
          <el-button link type="primary" :icon="Download" @click="perform(() => downloadFile(root + '/materials/' + row.id, row.filename))">下载</el-button>
          <el-button v-if="store.canEdit && !row.retired_at" link type="danger" @click="remove(row)">移除</el-button>
        </template>
      </el-table-column>
    </el-table>
    <header><strong>数据模板与外部回调</strong>
      <el-button v-if="store.canEdit" @click="edit('data.json')">编辑数据模板</el-button>
      <el-button v-if="store.canEdit" @click="edit('callback.json')">{{ callback ? '修改回调' : '添加回调' }}</el-button>
    </header>
    <p>每组参数会生成一份测试数据。添加回调后，每次测试都要收到外部系统的通知并核对内容。首次启用后请重新生成脚本。</p>
    <el-alert v-if="!enabled" type="warning" :closable="false" title="平台还缺少回调地址或密钥。可以先保存，但需要回调的测试暂时无法通过。" />
    <template v-if="editor">
      <strong>{{ editor }}</strong>
      <p v-if="editor === 'data.json'"><span v-pre>{{unique}} 生成唯一值，{{run_id}} 填入运行编号。只替换 JSON 字符串值中的占位符。</span></p>
      <p v-else>用 timeout_s 设置等候时间（1～300 秒）。在 expected 中至少填写一个通知最外层的字段及其预期值，实际值必须完全一致。脚本会另行核对业务单号。</p>
      <el-input v-model="content" type="textarea" :autosize="{ minRows: 5, maxRows: 12 }" />
      <div>
        <el-button type="primary" @click="saveConfig">保存配置</el-button>
        <el-button @click="editor = ''">取消</el-button>
      </div>
    </template>
    <template v-if="callback || events.length">
      <strong>最近 30 次回调</strong>
      <p>「脚本已读取」表示脚本收到了通知。通知内容是否符合预期，请查看执行记录。</p>
      <el-table :data="events" empty-text="尚未登记回调地址" max-height="280">
        <el-table-column prop="execution_id" label="运行编号" min-width="158" show-overflow-tooltip />
        <el-table-column label="状态" width="92"><template #default="{ row }">{{ statuses[row.status] }}</template></el-table-column>
        <el-table-column label="登记时间" min-width="155"><template #default="{ row }">{{ local(row.created_at) }}</template></el-table-column>
        <el-table-column label="接收时间" min-width="155"><template #default="{ row }">{{ row.received_at ? local(row.received_at) : '—' }}</template></el-table-column>
      </el-table>
    </template>
  </section>
</template>

<style scoped>
.materials { display: grid; gap: 12px; grid-template-columns: minmax(0, 1fr); }
header, .actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
header strong { margin-right: auto; }
.actions .el-input { flex: 1; min-width: 200px; }
header .el-button { margin-left: 0; }
small, p { display: block; margin: 0; color: var(--el-text-color-secondary); line-height: 1.7; overflow-wrap: anywhere; }
</style>

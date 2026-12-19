<script setup lang="ts">
import SourceHistory from './SourceHistory.vue'
import { computed, ref, watch } from 'vue'
import { UploadFilled } from '@element-plus/icons-vue'
import { request, uploadForm } from '@/api/client'
import type { ProjectVersion } from '@/types/api'
import { formatBytes, formatTime } from '@/utils/labels'

interface Snapshot {
  id: string
  name: string
  filename: string
  created_at: string
  created_by: string
  file_count: number
  comparison: { history?:string; base_version: string | null; added: number; modified: number; deleted: number }
}

const props = defineProps<{ project: string; version: ProjectVersion; writable: boolean }>()
const emit = defineEmits<{ start: [id: string]; uploaded: [] }>()
const endpoint = computed(() => `/projects/${props.project}/versions/${props.version.id}/sources`)
const sources = ref<Snapshot[]>([])
const loading = ref(false)
const uploading = ref(false)
const error = ref('')
const file = ref<File>()
const name = ref('')
const picker = ref<HTMLInputElement>()
const duplicate = computed(() => sources.value.some(s => s.name.toLowerCase() === name.value.toLowerCase()))

watch(endpoint, async (path, _, onCleanup) => {
  // 切换版本会让上一次加载失效。旧请求的成功、异常和收尾都不能改动新版本的列表状态。
  let active = true
  onCleanup(() => { active = false })
  loading.value = true
  error.value = ''
  sources.value = []
  try {
    const result = await request<Snapshot[]>(path)
    if (active) sources.value = result
  } catch (e) {
    if (active) error.value = e instanceof Error ? e.message : '加载失败，请重新打开'
  } finally {
    if (active) loading.value = false
  }
}, { immediate: true })

function selectFile() {
  error.value = ''
  file.value = picker.value?.files?.[0]
  if (!file.value) return
  if (!file.value.name.toLowerCase().endsWith('.zip') || file.value.size > 100 * 1024 ** 2) {
    error.value = '请选择不超过 100 MiB 的 ZIP 文件'
    file.value = undefined
  }
}

async function upload() {
  if (!file.value || uploading.value) return
  if (!/^[a-zA-Z0-9一-龥][a-zA-Z0-9一-龥_.-]{0,63}$/.test(name.value)) {
    error.value = '仓库名限 1 至 64 位，使用中文、字母、数字或 . _ -，以文字或数字开头'
    return
  }
  const body = new FormData()
  body.set('name', name.value)
  body.set('file', file.value)
  uploading.value = true
  error.value = ''
  try {
    sources.value.push(await uploadForm<Snapshot>(endpoint.value, body))
    file.value = undefined
    name.value = ''
    if (picker.value) picker.value.value = ''
    emit('uploaded')
  } catch (e) {
    error.value = e instanceof Error ? e.message : '上传失败，请重试'
  } finally {
    uploading.value = false
  }
}
</script>

<template>
  <section v-loading="loading" class="sources">
    <p>本版本的每个代码库只能上传一次。请保持与上一版本相同的库名和文件夹结构，方便 AI 优先读取本版本的代码并比较变化。</p>
    <form v-if="writable && version.status === 'active'" @submit.prevent="upload">
      <label>仓库名
        <el-input v-model.trim="name" placeholder="例如 order-service" :disabled="uploading" maxlength="64" />
      </label>
      <div class="file-row">
        <input ref="picker" type="file" hidden accept=".zip" @change="selectFile" />
        <el-button :icon="UploadFilled" :disabled="uploading" @click="picker?.click()">选择 ZIP</el-button>
        <span>{{ file ? file.name + ' · ' + formatBytes(file.size) : '最大 100 MiB' }}</span>
        <el-button type="primary" native-type="submit" :loading="uploading" :disabled="!file || !name || duplicate">
          {{ uploading ? '正在上传和比对' : '上传源码' }}
        </el-button>
      </div>
      <small>请先移除密钥和敏感配置，再从代码库最外层目录打包。如果包含 .git 或改名后的 .gjt，系统会整理最近 200 次提交。AI 可以读取代码和近期提交摘要。</small>
      <el-progress v-if="uploading" :percentage="100" indeterminate :show-text="false" />
    </form>
    <el-alert v-if="duplicate || error" type="error" :closable="false" :title="duplicate ? '同名包已存在，请在新版本上传修订版' : error" />
    <div aria-live="polite">
      <p v-if="!loading && !sources.length && !error">本版本还没有源码包。测试时将使用项目配置的仓库。</p>
      <article v-for="s in sources" :key="s.id">
        <strong>{{ s.name }}</strong> · {{ s.file_count }} 个文件
        <p>{{ s.filename }} · {{ s.created_by }} · {{ formatTime(s.created_at) }}</p>
        <span v-if="s.comparison.base_version">对比 {{ s.comparison.base_version }} · 新增 {{ s.comparison.added }} · 修改 {{ s.comparison.modified }} · 删除 {{ s.comparison.deleted }}</span>
        <span v-else>首次导入，作为后续版本的比较起点</span>
      <SourceHistory v-if="s.comparison.history" :endpoint="`${endpoint}/${s.id}/history`" />
      </article>
    </div>
    <el-button v-if="sources.length && writable && version.status === 'active'" type="primary" :disabled="uploading" @click="emit('start', version.id)">用此版本启动全自动 AI 测试</el-button>
  </section>
</template>

<style scoped>
.sources { display: grid; gap: 16px; line-height: 1.6; overflow-wrap: anywhere; }
p { margin: 0; color: var(--el-text-color-regular); }
form, article { border: 1px solid var(--el-border-color); border-radius: 8px; padding: 16px; }
form { display: grid; gap: 12px; background: var(--el-fill-color-light); }
article + article { margin-top: 8px; }
.file-row { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
.file-row span { flex: 1; min-width: 110px; }
</style>

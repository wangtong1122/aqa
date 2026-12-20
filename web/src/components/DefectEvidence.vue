<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { artifactsApi } from '@/api'
import type { DefectArtifactItem, DefectEvidenceSource, DefectEvidenceSummary, DefectItem, TraceInfoResp } from '@/types/api'
import { formatBytes, formatTime, OBSERVATION_OUTCOME_MAP } from '@/utils/labels'

const props = defineProps<{ summary: DefectEvidenceSummary; raw: DefectItem['evidence'] }>()
const tab = ref('screenshot')
const selectedSource = ref('')
const historyOpen = ref(false)
const kinds: Record<string, string> = {
  script_trial: '脚本试跑', trial: '试跑', repro: '独立复现', requirement: '需求测试',
  regression: '回归测试', exploration: '自主探索', run: '测试执行',
}
const statuses: Record<string, string> = {
  pruned: '已清理（通过批次）', disabled: '未开启录屏', save_failed: '保存失败', missing: '文件缺失',
}
function sourceLabel(item: DefectEvidenceSource) {
  const time = item.started_at ? formatTime(item.started_at) + ':' + String(new Date(item.started_at).getSeconds()).padStart(2, '0') : item.source
  return (kinds[item.kind] || '测试执行') + ' · ' + time
}

// 接口按执行时间倒序。旧接口只有文件清单时仍按来源分组。
const sources = computed(() => {
  if (props.summary.sources?.length) return props.summary.sources
  const ids = new Set(props.summary.artifacts.map(a => a.source).filter(s => /^(run|exploration):/.test(s)))
  return Array.from(ids, source => ({ source, kind: source.split(':')[0], started_at: null, outcome: '' }))
})
const primary = computed(() => sources.value.find(s => s.outcome === 'failed') || sources.value[0])
const history = computed(() => sources.value.filter(s => s !== primary.value))
const current = computed(() => sources.value.find(s => s.source === selectedSource.value) || primary.value)

function selectSource(source = '') {
  selectedSource.value = source
  historyOpen.value = false
  if (tab.value === 'timeline' || tab.value === 'raw') tab.value = 'screenshot'
}

const mediaTabs = [
  { kind: 'screenshot', label: '截图', empty: '本次暂无可用截图' },
  { kind: 'video', label: '视频', empty: '本次暂无录屏' },
  { kind: 'trace', label: '离线 Trace', empty: '本次暂无 Playwright Trace 文件' },
] as const
type MediaKind = typeof mediaTabs[number]['kind']
const selectedIndex = ref(0)
watch([tab, () => current.value?.source], () => { selectedIndex.value = 0 }, { flush: 'sync' })

// 相同画面共用一份预览，各次执行仍保留自己的原件链接。
const previews = computed(() => {
  const groups = new Map<string, { url: string; sources: Set<string> }>()
  for (const art of props.summary.artifacts) {
    if (art.kind !== 'screenshot' || art.status !== 'available' || !art.sha256) continue
    const group = groups.get(art.sha256) || { url: art.url, sources: new Set<string>() }
    if (art.source === primary.value?.source && !group.sources.has(art.source)) group.url = art.url
    group.sources.add(art.source)
    groups.set(art.sha256, group)
  }
  return groups
})
const media = computed(() => {
  const items: Record<MediaKind, DefectArtifactItem[]> = { screenshot: [], video: [], trace: [] }
  const seen = new Set<string>()
  for (const art of props.summary.artifacts) {
    if (art.source !== current.value?.source && !['config', 'runtime'].includes(art.source)) continue
    if (art.kind === 'screenshot' && art.status === 'available') {
      const id = art.sha256 || art.url
      if (!seen.has(id)) items.screenshot.push(art)
      seen.add(id)
    } else if (art.kind === 'video' || art.kind === 'trace') {
      items[art.kind].push(art)
    }
  }
  for (const list of [items.video, items.trace]) {
    list.sort((a, b) => Number(b.status === 'available') - Number(a.status === 'available'))
  }
  return items
})
const activeMedia = computed(() => media.value[tab.value as MediaKind] || [])
const file = computed(() => activeMedia.value[selectedIndex.value] || activeMedia.value[0])
const preview = computed(() => previews.value.get(file.value?.sha256 || ''))

const traceInfo = ref<TraceInfoResp | null>(null)
const traceError = ref('')
const traceLoading = ref(false)
const retry = ref(0)
watch([() => file.value?.trace_info_url, retry], async ([url], _, onCleanup) => {
  let cancelled = false
  onCleanup(() => { cancelled = true })
  traceInfo.value = null
  traceError.value = ''
  traceLoading.value = !!url
  if (!url) return
  try {
    const info = await artifactsApi.traceInfoByUrl(url)
    if (!cancelled) traceInfo.value = info
  } catch (err) {
    if (!cancelled) traceError.value = err instanceof Error ? err.message : '离线解析 Trace 失败'
  } finally {
    if (!cancelled) traceLoading.value = false
  }
})
</script>

<template>
  <div class="evidence-head">
    <strong>现场证据与离线 Trace</strong>
    <el-button v-if="current !== primary" type="primary" link @click="selectSource()">
      返回{{ primary?.outcome === 'failed' ? '最近失败' : '最新记录' }}
    </el-button>
  </div>
  <div v-if="current" class="source-line" aria-live="polite">
    <el-tag size="small" effect="plain" :type="current === primary ? 'primary' : 'info'">
      {{ current === primary ? (current.outcome === 'failed' ? '最近失败' : '最新记录') : '历史记录' }}
    </el-tag>
    <span class="num" :title="current.source">{{ sourceLabel(current) }}</span>
    <span v-if="current !== primary">{{ OBSERVATION_OUTCOME_MAP[current.outcome]?.label }}</span>
  </div>
  <details v-if="history.length" :open="historyOpen" @toggle="historyOpen = ($event.target as HTMLDetailsElement).open">
    <summary>历史复现证据（{{ history.length }}）</summary>
    <div class="history">
      <button v-for="entry in history" :key="entry.source" type="button" :aria-pressed="current === entry"
        :title="entry.source" @click="selectSource(entry.source)">
        <span class="num">{{ sourceLabel(entry) }}</span>
        <span>{{ OBSERVATION_OUTCOME_MAP[entry.outcome]?.label || '查看证据' }}</span>
      </button>
    </div>
  </details>
  <el-tabs v-model="tab">
    <el-tab-pane v-for="item in mediaTabs" :key="item.kind" :name="item.kind"
      :label="item.label + ' (' + media[item.kind].length + ')'">
      <template v-if="tab === item.kind">
        <div v-if="!file" class="note">{{ item.empty }}</div>
        <template v-else>
          <div class="file-line">
            <el-select v-if="activeMedia.length > 1" v-model="selectedIndex" size="small"
              :aria-label="'选择' + item.label" style="max-width: 300px">
              <el-option v-for="(art, index) in activeMedia" :key="art.url || art.rel_path || art.name"
                :value="index" :label="(index + 1) + ' · ' + art.name" />
            </el-select>
            <span v-else class="mono">{{ file.name }}</span>
            <span v-if="file.size_bytes">{{ formatBytes(file.size_bytes) }}</span>
            <span v-if="preview && preview.sources.size > 1">{{ preview.sources.size }} 次执行截图相同</span>
            <a v-if="file.url && tab !== 'video'" :href="artifactsApi.withToken(file.url)" download>
              {{ tab === 'trace' ? '下载 Trace' : '下载本次原图' }}
            </a>
          </div>
          <div v-if="file.status !== 'available' || !file.url" class="note">
            {{ statuses[file.status] || '文件不可用' }} {{ file.reason }}
          </div>
          <el-image v-else-if="tab === 'screenshot'" class="shot" :src="artifactsApi.withToken(preview?.url || file.url)"
            :alt="file.name" fit="contain" preview-teleported :preview-src-list="[artifactsApi.withToken(file.url)]" />
          <video v-else-if="tab === 'video'" :key="file.url" :src="artifactsApi.withToken(file.url)" controls preload="metadata" />
          <div v-else v-loading="traceLoading" class="trace">
            <div v-if="traceError" role="alert" class="note">
              {{ traceError }} <el-button link type="primary" @click="retry++">重试</el-button>
            </div>
            <template v-if="traceInfo">
              <div class="note num">动作 {{ traceInfo.event_count }} · 网络 {{ traceInfo.network_count }} · 异常 {{ traceInfo.error_count }}</div>
              <el-table :data="traceInfo.events" size="small" border max-height="240">
                <el-table-column prop="index" label="#" width="44" align="center" />
                <el-table-column prop="api_name" label="动作" width="150" show-overflow-tooltip />
                <el-table-column prop="selector" label="选择器" min-width="160" show-overflow-tooltip />
                <el-table-column label="耗时(ms)" width="80" align="right">
                  <template #default="{ row }">{{ row.duration_ms ?? '-' }}</template>
                </el-table-column>
                <el-table-column prop="error" label="错误" min-width="140" show-overflow-tooltip />
              </el-table>
            </template>
          </div>
        </template>
      </template>
    </el-tab-pane>
    <el-tab-pane :label="'综合时间线 (' + summary.timeline.length + ')'" name="timeline">
      <div v-if="summary.timeline.length" class="timeline">
        <div v-for="(ev, idx) in summary.timeline" :key="idx">
          <div class="file-line">
            <el-tag size="small" :type="ev.level === 'error' ? 'danger' : ev.level === 'warning' ? 'warning' : 'info'" effect="plain">{{ ev.kind }}</el-tag>
            <strong>{{ ev.title }}</strong>
            <span class="mono">{{ formatTime(ev.ts) }}</span>
          </div>
          <div v-if="ev.detail" class="note">{{ ev.detail }}</div>
        </div>
      </div>
      <div v-else class="note">暂无时间线事件</div>
    </el-tab-pane>
    <el-tab-pane :label="'原始 JSON (' + (raw?.length || 0) + ')'" name="raw">
      <pre v-if="raw?.length">{{ JSON.stringify(raw, null, 2) }}</pre>
      <div v-else class="note">暂无原始证据引用</div>
    </el-tab-pane>
  </el-tabs>
</template>

<style scoped>
.evidence-head, .file-line, .source-line, .history button {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.evidence-head, .history button { justify-content: space-between; }
.evidence-head { font-size: 15px; color: var(--text-strong); }
.source-line, .file-line, .note, details { font-size: 12px; color: var(--text-muted); }
.source-line { margin: 10px 0 4px; }
summary, a { color: var(--primary); font-weight: 600; cursor: pointer; }
summary { padding: 6px 0; width: fit-content; }
.history, .timeline { max-height: 220px; overflow-y: auto; }
.history button {
  width: 100%;
  color: var(--text);
  font-size: 13px;
  padding: 9px 10px;
  border: none;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
  cursor: pointer;
}
.history button + button { margin-top: 4px; }
.history button:hover { background: var(--bg-hover); }
.history button[aria-pressed=true] { background: var(--bg-active); font-weight: 600; }
.history button:focus-visible { outline: 2px solid var(--primary); outline-offset: -2px; }
.file-line, .note { margin-bottom: 8px; }
.file-line a { margin-left: auto; }
.shot, video { display: block; width: 100%; border-radius: var(--radius-sm); background: var(--bg-subtle); }
.shot { height: 280px; }
video { max-height: 320px; background: var(--text-strong); }
.trace { min-height: 60px; }
.timeline > div, pre { padding: 8px; border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); }
.timeline > div + div { margin-top: 6px; }
pre { overflow: auto; background: var(--bg-subtle); font-size: 12px; }
</style>

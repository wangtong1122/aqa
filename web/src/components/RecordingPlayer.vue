<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import type { RecordingMeta } from '@/types/api'
import { formatBytes } from '@/utils/labels'

const props = defineProps<{ meta?: RecordingMeta; project: string; kind: 'exploration' | 'run'; source: string }>()
const clips = computed(() => (props.meta?.videos || [])
  .filter(v => v.status === 'available' && v.rel_path)
  .sort((a, b) => (a.clip || 0) - (b.clip || 0)))
const player = ref<HTMLVideoElement | null>(null)
const index = ref(0)
const failed = ref(false)
const url = computed(() => {
  // 同源 Cookie 鉴权，保留浏览器原生 Range 拖动播放能力。
  const path = clips.value[index.value]?.rel_path
  return path ? `/api/v1/projects/${props.project}/artifacts/${props.kind}/${props.source}/${path.split('/').map(encodeURIComponent).join('/')}` : ''
})
watch(url, () => { failed.value = false })
// 视频时钟以每个页面为起点。提前一秒，便于核对操作前的页面状态。
async function replay(clip: number, offset: number) {
  const position = clips.value.findIndex(v => v.clip === clip)
  if (position < 0) return
  index.value = position
  await nextTick()
  const video = player.value
  if (!video) return
  video.scrollIntoView({ block: 'center' })
  video.currentTime = Math.max(0, offset - 1)
  // 受浏览器自动播放策略限制时，仍可在定位后手动播放。
  await video.play().catch(() => video.focus())
}
defineExpose({ replay })

const reason = computed(() => {
  if (props.meta?.video_enabled === false) return '录屏未开启'
  if (props.meta?.save_errors?.length) return '录像保存异常，请检查任务日志和磁盘空间'
  if (props.meta?.videos?.some(v => v.status === 'pruned')) return '已按保留策略清理录像'
  return '本次没有可播放的录像'
})
</script>

<template>
  <section class="recording">
    <div class="bar">
      <strong>操作录屏</strong>
      <el-select v-if="clips.length > 1" v-model="index" aria-label="选择录像片段" style="max-width: 260px">
        <el-option v-for="(clip, i) in clips" :key="clip.name" :value="i" :label="`片段 ${i + 1} · ${clip.nodeid || formatBytes(clip.size_bytes || 0)}`" />
      </el-select>
      <a v-if="url" :href="url" download>下载 WebM</a>
      <span v-else>{{ reason }}</span>
    </div>
    <video v-if="url" ref="player" :key="url" :src="url" controls playsinline preload="metadata" aria-label="浏览器操作录屏" @error="failed = true" />
    <p v-if="failed" role="alert">无法播放，请检查登录状态和录像文件，或下载后查看。</p>
  </section>
</template>

<style scoped>
.recording { padding: 12px; border: 1px solid var(--el-border-color); border-radius: 8px; margin: 12px 0; }
.bar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
a { margin-left: auto; color: var(--el-color-primary); }
video { display: block; width: 100%; max-height: 50vh; margin-top: 12px; background: var(--text); border-radius: 6px; }
</style>

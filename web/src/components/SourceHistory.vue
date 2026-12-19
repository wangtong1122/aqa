<script setup lang="ts">
import { ref, onUnmounted, onMounted } from 'vue'
import { request } from '@/api/client'
import { formatTime } from '@/utils/labels'

interface Commit { sha:string; subject:string; author:string; time:string; files:string[]; truncated:boolean }
interface History {
  root:string; error?:string; branch:string; head:string; commits:Commit[]; refs:Record<string,string>
  partial:boolean; workspace:Record<string,string[]>; base?:string; base_found:boolean
}
const props=defineProps<{ endpoint:string }>()
const repos=ref<History[]>([])
const state=ref('pending')
const search=ref('')
let timer:number|undefined
let closed=false
async function load(){
  try {
    const data=await request<{state:string;repos:History[]}>(props.endpoint)
    repos.value=data.repos
    state.value=data.state
    // 索引在上传后异步生成，只有 pending 需要继续查询。组件卸载后返回的请求也不能重启轮询。
    if(!closed && state.value==='pending') timer=window.setTimeout(load,3000)
  } catch { state.value='failed' }
}
function filtered(commits:Commit[]){
  const q=search.value.trim().toLowerCase()
  return commits.filter(c=>[c.author,c.subject,c.sha,...c.files].join(' ').toLowerCase().includes(q))
}
onMounted(load)
onUnmounted(()=>{closed=true;window.clearTimeout(timer)})
</script>
<template>
  <p v-if="state==='pending'">已可查看本版本的代码，正在整理历史提交</p>
  <p v-if="state==='failed'">历史解析失败，已保留源码差异。</p>
  <details v-for="repo in repos" :key="repo.root">
    <summary>{{ repo.root || '仓库根目录' }} · {{ repo.error || repo.branch }} · {{ repo.head?.slice(0,10) }}</summary>
    <template v-if="!repo.error">
      <p>已整理 {{ repo.commits.length }} 次提交{{ repo.partial ? '（部分历史）' : '' }} · {{ repo.base_found ? '已找到上一版本的提交记录' : '直接比较两个版本的代码' }}</p>
      <p v-for="(sha,label) in repo.refs" :key="label">{{ label }} · <code>{{ sha.slice(0,10) }}</code></p>
      <details><summary>工作区与 HEAD 的源码差异</summary>
        <div v-for="(files,key) in repo.workspace" :key="key">{{ key }} ({{ files.length }}) {{ files.join('、') }}</div>
      </details>
      <el-input v-model="search" clearable placeholder="搜索提交、作者、文件名或 SHA" />
      <el-table :data="filtered(repo.commits)" max-height="360" size="small">
        <el-table-column type="expand"><template #default="{row}">{{ row.sha }}<br/>{{ row.files.join('、') }}{{ row.truncated ? '（仅展示前 100 项）' : '' }}</template></el-table-column>
        <el-table-column label="提交" min-width="165" prop="subject"/>
        <el-table-column label="作者" width="100" prop="author"/>
        <el-table-column label="时间" width="164"><template #default="{row}">{{ formatTime(row.time) }}</template></el-table-column>
      </el-table>
    </template>
  </details>
</template>
<style scoped>
details {padding:8px 0;overflow-wrap:anywhere}
summary {cursor:pointer;color:var(--el-color-primary);font-weight:600}
p {margin:4px 0;line-height:1.6}
</style>

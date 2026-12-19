<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessageBox, ElMessage } from 'element-plus'
import { request } from '@/api/client'
import type { ProjectDetail } from '@/types/api'
import { useAppStore } from '@/stores/app'
import { formatTime } from '@/utils/labels'

interface Member { id:string; name:string; role:string }
interface Matrix {
  requirements:{title:string;cases:{code:string;rules:number;script:boolean;tested:boolean;defects:string[]}[]}[]
  defects:{id:string;code:string;title:string;history:{assignee:string;author:string;comment:string}[]}[]
  decisions:{id:string;manifest_id?:string;approval_issue:string;decision:string;summary:string;time:string;approval?:{approved:boolean;reviewer:string;comment:string}}[]
}
const props=defineProps<{project:ProjectDetail}>()
const base='/projects/'+props.project.id
const store=useAppStore()
const versions=props.project.versions.filter(v=>!v.is_baseline)
const version=ref(versions.find(v => v.id === store.activeVersionId)?.id || versions[0]?.id || '')
const data=ref<Matrix>()
const activeTab=ref('coverage')
const members=ref<Member[]>([])
const role=computed(()=>store.user?.role==='admin'?'owner':store.user?.role==='qa'?members.value.find(m=>m.id===store.user?.id)?.role:'viewer')
const missing=computed(()=>data.value?.requirements.filter(r=>!r.cases.length).length||0)
const assignee=ref('')
const error=ref('')
let seq=0
async function load(){
  const id=++seq
  data.value=undefined
  error.value=''
  if(!version.value)return
  try{
    const matrix=await request<Matrix>(base+'/versions/'+version.value+'/quality')
    const users=await request<Member[]>(base+'/members')
    // 矩阵与可指派成员要一起展示。两次请求期间可能已经切换版本，提交到界面前再核对序号。
    if(seq===id){data.value=matrix;members.value=users}
  }catch(e){if(seq===id) error.value=(e as Error).message}
}
async function record(path:string,title:string,fields:object){
  try{
    const {value}=await ElMessageBox.prompt('记录本次处理意见',title,{inputType:'textarea',inputValidator:v=>!!v?.trim()&&v.length<=500||'请输入 1 至 500 字'})
    await request(base+path,{method:'POST',body:{...fields,comment:value}})
    await load()
  }catch(e){if(e instanceof Error) ElMessage.error(e.message)}
}
watch(version,load,{immediate:true})
</script>
<template>
<section>
  <el-empty v-if="!versions.length" description="创建子版本后查看质量进度"/>
  <template v-else>
    <header><el-select v-model="version" style="width:200px"><el-option v-for="v in versions" :key="v.id" :value="v.id" :label="v.name"/></el-select>
      <el-button link type="primary" @click="load">刷新</el-button></header>
    <el-alert v-if="error" type="error" :title="error"/>
    <el-tabs v-if="data" v-model="activeTab">
      <el-tab-pane name="coverage" label="需求和用例对照">
        <p>共 {{ data.requirements.length }} 条有效需求，{{ missing }} 条未关联用例。历史记录仅供参考。判断当前版本能否发布，请查看本次上线检查结果。</p>
        <el-table :data="data.requirements">
          <el-table-column label="需求" prop="title" min-width="170"/>
          <el-table-column label="用例 · 规则 · 脚本 · 证据 · 关联缺陷" min-width="320"><template #default="{row}">
            <el-tag v-if="!row.cases.length" type="warning">待补用例</el-tag>
            <p v-for="c in row.cases" :key="c.code">{{ c.code }} · {{ c.rules }} 条规则 · {{ c.script?'有脚本':'待编写' }} · {{ c.tested?'有执行证据':'未验证' }} {{ c.defects.join('、') }}</p>
          </template></el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane name="defects" label="缺陷跟进">
        <el-select v-if="role && role!=='viewer'" v-model="assignee" placeholder="选择跟进人" style="width:200px"><el-option v-for="m in members" :key="m.id" :value="m.id" :label="m.name"/></el-select>
        <article v-for="d in data.defects" :key="d.id"><strong>{{ d.code }} · {{ d.title }}</strong>
          <el-button v-if="assignee" link type="primary" @click="record('/defects/'+d.id+'/followups',d.code,{user_id:assignee})">指派并留言</el-button>
          <p v-for="(h,i) in d.history" :key="i">{{ h.author }} → {{ h.assignee }} · {{ h.comment }}</p>
        </article>
        <el-empty v-if="!data.defects.length" description="暂无待跟进缺陷"/>
      </el-tab-pane>
      <el-tab-pane name="release" label="发布审批">
        <p>先在「历史避坑与复盘」中记录发布检查。只有检查范围完整、结果符合要求且证明材料仍然有效时，负责人才能在这里批准发布。</p>
        <el-empty v-if="!data.decisions.length" description="当前版本还没有发布检查记录" />
        <article v-for="d in data.decisions" :key="d.id">
          <strong>{{ d.decision }} · {{ formatTime(d.time) }}</strong>
          <span v-if="d.manifest_id">执行清单 {{ d.manifest_id.slice(0,8) }}</span>
          <p>{{ d.summary }}</p>
          <el-tag v-if="!d.approval && d.approval_issue" type="warning">{{ d.approval_issue }}</el-tag>
          <p v-if="d.approval">{{ d.approval.approved?'已批准':'已退回' }} · {{ d.approval.reviewer }} · {{ d.approval.comment }}</p>
          <template v-else-if="role==='owner'">
            <el-button :disabled="!!d.approval_issue" type="primary" @click="record('/decisions/'+d.id+'/sign','确认放行',{approved:true})">批准发布</el-button>
            <el-button @click="record('/decisions/'+d.id+'/sign','退回检查',{approved:false})">退回</el-button>
          </template>
        </article>
      </el-tab-pane>
    </el-tabs>
  </template>
</section>
</template>
<style scoped>
header,article {padding:12px 0;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
article {border-bottom:1px solid var(--el-border-color)}
p {margin:4px 0;color:var(--el-text-color-regular);line-height:1.6;width:100%}
</style>

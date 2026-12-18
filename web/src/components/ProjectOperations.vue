<script setup lang="ts">
import BlindComparison from '@/components/BlindComparison.vue'
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { request } from '@/api/client'
import { formatTime } from '@/utils/labels'
import { useAppStore } from '@/stores/app'
import type { ProjectDetail } from '@/types/api'

type Member = {id:string; name:string; role:string; platform:string}
type Task = {id:string; name:string; status:string; state:string; owner:string; timestamp:string; note:string}
type Plan = {id:string; version_id:string; cron:string; next_run:string; enabled:boolean; note:string}
type Ops = {role:string; mode:string; capacity:number; global:number; tasks:Task[]; schedules:Plan[]}
type Audit = {actor:string; action:string; status:number; created_at:string}
type Usage = {totals:{model:string;runs:number;tokens:number;cost:number|null;priced:number}[];
  runs:{id:string;task_id:string;workflow:string;model:string;versions:Record<string,string>;tokens:number;duration_ms:number;status:string}[]}

const props=defineProps<{project:ProjectDetail}>()
const store=useAppStore()
const base='/projects/'+props.project.id
const ops=ref<Ops>()
const usage=ref<Usage>()
const members=ref<Member[]>([])
type Notice={id:string;seen:boolean;message:string;created_at:string}
type Evaluation={sample:Record<string,string[]>;rows:{time:string;run:Usage['runs'][number];metrics:{mutant_detection_rate:number;clean_false_positives:number;precision:number|null}}[]}
const messages=ref<Notice[]>([])
const evaluations=ref<Evaluation>()
const selected=ref('')
const findings=ref('')
const unread=computed(()=>messages.value.filter(m=>!m.seen))
async function markRead(){
  try{
    await request(base+'/inbox/read',{method:'POST',body:unread.value.map(m=>m.id)})
    await load()
  }catch(e){ElMessage.error((e as Error).message)}
}
async function score(){
  try{
    await request(base+'/evaluations/'+selected.value,{method:'POST',body:JSON.parse(findings.value)})
    findings.value=''
    await load()
    ElMessage.success('评分已保存')
  }catch(e){ElMessage.error((e as Error).message)}
}
const audit=ref<Audit[]>([])
const error=ref('')
const loading=ref(false)
const cron=ref('0 9 * * 1-5')
const versions=computed(()=>props.project.versions.filter(v=>v.status==='active'&&!v.is_baseline))
const version=ref(versions.value[0]?.id||'')
const owner=computed(()=>ops.value?.role==='owner')
const roles:Record<string,string>={owner:'负责人',qa:'测试',viewer:'只读',admin:'管理员'}
const states:Record<string,string>={dead:'投递异常',pending:'等待调度',sent:'等待领取',leased:'已领取',sending:'投递中',done:'已结束'}
async function load(){
  loading.value=true
  error.value=''
  try {
    ops.value=await request<Ops>(base+'/operations')
    members.value=await request<Member[]>(base+'/members')
    ;[usage.value,messages.value,evaluations.value]=await Promise.all([
      request<Usage>(base+'/agent-usage'), request<Notice[]>(base+'/inbox'), request<Evaluation>(base+'/evaluations')
    ])
    if(owner.value) audit.value=await request<Audit[]>('/audit',{query:{project_id:props.project.id}})
  } catch(e){error.value=(e as Error).message}
  finally{loading.value=false}
}
async function change(path:string,method:string,query:Record<string,string|number|boolean>,title:string){
  try {
    await ElMessageBox.confirm(title,'确认操作')
    await request(path,{method,query})
    ElMessage.success('操作已完成')
    await load()
  }catch(e){if(e instanceof Error) ElMessage.error(e.message)}
}
onMounted(load)
</script>
<template>
<section v-loading="loading">
  <el-alert v-if="error" type="error" :title="error"/>
  <template v-if="ops">
    <header><strong>任务与资源</strong><el-tag>{{ ops.mode }}</el-tag>
      <span>平台并发 {{ ops.global }} · 项目并发 {{ ops.capacity }}</span>
      <el-button link type="primary" @click="load">刷新</el-button>
    </header>
    <div v-if="store.user?.role==='admin'" class="controls">
      项目并发上限 <el-input-number v-model="ops.capacity" :min="1" :max="32" size="small"/>
      <el-button size="small" @click="change('/quotas','PUT',{scope:'project:'+project.id,capacity:ops.capacity},'更新项目并发上限？')">保存额度</el-button>
    </div>
    <el-tabs>
      <el-tab-pane label="调度队列">
        <p v-if="ops.mode==='local'">本地模式下任务直接执行。启用独立 Worker 后，可在此查看排队与投递情况。</p>
        <el-table :data="ops.tasks" max-height="420" empty-text="暂无调度记录">
          <el-table-column label="工作流" prop="name" min-width="143"/>
          <el-table-column label="发起人" prop="owner"/>
          <el-table-column label="状态" min-width="115"><template #default="{row}">{{ row.status==='queued'?states[row.state]:row.status }}</template></el-table-column>
          <el-table-column label="时间" width="162"><template #default="{row}">{{ formatTime(row.timestamp) }}</template></el-table-column>
          <el-table-column label="说明" min-width="135"><template #default="{row}">{{ row.note }}
            <el-button v-if="owner && row.state==='dead' && row.status==='queued'" link type="primary" @click="change(base+'/redeliver/'+row.id,'POST',{},'重新投递该任务？')">重新投递</el-button>
          </template></el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane :label="'我的消息 · '+unread.length">
        <el-button size="small" :disabled="!unread.length" @click="markRead">本页全部已读</el-button>
        <p v-for="m in messages" :key="m.id"><el-tag v-if="!m.seen" size="small">未读</el-tag> {{ formatTime(m.created_at) }} · {{ m.message }}</p>
        <el-empty v-if="!messages.length" description="暂无项目消息"/>
      </el-tab-pane>
      <el-tab-pane label="定时测试">
        <p>按北京时间执行全自动测试，项目已有活动流水线时跳过。默认每周一至周五上午 9 点执行。</p>
        <div v-if="owner" class="controls">
          <el-select v-model="version" placeholder="进行中的版本" style="width:180px"><el-option v-for="v in versions" :key="v.id" :value="v.id" :label="v.name"/></el-select>
          <el-input v-model="cron" aria-label="Cron" style="width:180px"/>
          <el-button type="primary" :disabled="!version||ops.mode==='local'" @click="change(base+'/schedules','POST',{version_id:version,cron},'启用定时全自动测试？每次执行将使用模型和沙箱资源。')">添加计划</el-button>
        </div>
        <el-table :data="ops.schedules">
          <el-table-column label="版本"><template #default="{row}">{{ project.versions.find(v=>v.id===row.version_id)?.name }}</template></el-table-column>
          <el-table-column label="Cron" prop="cron"/>
          <el-table-column label="下一次" width="164"><template #default="{row}">{{ row.enabled?formatTime(row.next_run):'已暂停' }}</template></el-table-column>
          <el-table-column label="最近调度" prop="note"/>
          <el-table-column v-if="owner"><template #default="{row}"><el-button link type="primary" @click="change(base+'/schedules/'+row.id,'PATCH',{enabled:!row.enabled},'变更定时测试计划？')">{{ row.enabled?'暂停':'启用' }}</el-button></template></el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane label="模型用量">
        <p>项目累计用量。成本按 SDK 返回的美元金额汇总，未报价的会话单独计数。</p>
        <el-table :data="usage?.totals">
          <el-table-column label="模型" prop="model"/><el-table-column label="会话" prop="runs"/><el-table-column label="Token" prop="tokens"/>
          <el-table-column label="已知成本"><template #default="{row}">{{ row.cost==null?'—':'$'+row.cost.toFixed(4) }}</template></el-table-column>
          <el-table-column label="未报价"><template #default="{row}">{{ row.runs-row.priced }}</template></el-table-column>
        </el-table>
        <h4>最近 100 次会话 · 展开核对提示与技能版本</h4>
        <el-table :data="usage?.runs" max-height="360">
          <el-table-column type="expand"><template #default="{row}">{{ row.task_id }}<p v-for="(hash,label) in row.versions" :key="label">{{ label }} · {{ hash }}</p></template></el-table-column>
          <el-table-column label="环节" prop="workflow"/><el-table-column label="模型" prop="model"/>
          <el-table-column label="耗时 (ms)" prop="duration_ms"/><el-table-column label="Token" prop="tokens"/><el-table-column label="状态" prop="status"/>
        </el-table>
      </el-tab-pane>
      <el-tab-pane label="效果评测" lazy>
        <BlindComparison :key="project.id" :project-id="project.id" :writable="ops.role !== 'viewer'" />
        <el-divider content-position="left">手工提交评测结果</el-divider>
        <p>使用同一套固定样本。选择对应的会话，再粘贴实际执行的 evaluated 清单与 findings 发现记录。评分关联该次模型、提示和技能版本。</p>
        <details><summary>查看必测样本与输入格式</summary>
          <p v-for="(vs,flow) in evaluations?.sample" :key="flow">{{ flow }} · {{ vs.join('、') }}</p>
          <code>{"evaluated":[["流程","样本"]],"findings":[{"flow":"流程","variant":"样本","assertion_id":"断言","symptom_class":"现象","repro_hits":2}]}</code>
        </details>
        <div v-if="ops.role!=='viewer'" class="controls">
          <el-select v-model="selected" placeholder="选择被评测的智能体会话">
            <el-option v-for="run in usage?.runs" :key="run.id" :value="run.id" :label="run.workflow+' · '+run.model+' · '+run.task_id+' · '+run.id.slice(0,6)"/>
          </el-select>
          <el-input v-model="findings" type="textarea" placeholder="粘贴评测 JSON"/>
          <el-button type="primary" :disabled="!selected||!findings" @click="score">校验并评分</el-button>
        </div>
        <el-table :data="evaluations?.rows" max-height="400">
          <el-table-column type="expand"><template #default="{row}">{{ row.run.task_id }}<p v-for="(hash,label) in row.run.versions" :key="label">{{ label }} · {{ hash }}</p></template></el-table-column>
          <el-table-column label="模型" prop="run.model"/>
          <el-table-column label="检出率 % " prop="metrics.mutant_detection_rate"/>
          <el-table-column label="误报数" prop="metrics.clean_false_positives"/>
          <el-table-column label="精确率 %"><template #default="{row}">{{ row.metrics.precision??'未评估' }}</template></el-table-column>
          <el-table-column label="Token" prop="run.tokens"/>
        </el-table>
      </el-tab-pane>
      <el-tab-pane label="成员权限">
        <el-table :data="members"><el-table-column label="成员" prop="name"/>
          <el-table-column label="项目权限"><template #default="{row}">
            <el-select v-if="owner && row.platform==='qa' && row.id!==store.user?.id" :model-value="row.role" @change="(role:string)=>change(base+'/members/'+row.id,'PUT',{role},'更新该成员的项目权限？')">
              <el-option v-for="role in ['owner','qa','viewer']" :key="role" :label="roles[role]" :value="role"/>
            </el-select><span v-else>{{ roles[row.platform==='qa'?row.role:row.platform] }}</span>
          </template></el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane v-if="owner" label="审计记录">
        <el-table :data="audit" max-height="440"><el-table-column label="时间" width="170"><template #default="{row}">{{ formatTime(row.created_at) }}</template></el-table-column><el-table-column label="账号" prop="actor"/><el-table-column label="操作" prop="action" min-width="180"/><el-table-column label="响应码" prop="status"/></el-table>
      </el-tab-pane>
    </el-tabs>
  </template>
</section>
</template>
<style scoped>
header,.controls { display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin:12px 0 }
header strong {font-size:18px}
header .el-button {margin-left:auto}
p,header span {color:var(--el-text-color-secondary);line-height:1.7}
</style>

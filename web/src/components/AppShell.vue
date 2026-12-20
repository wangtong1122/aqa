<script setup lang="ts">
import { computed, nextTick, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import type { InputInstance } from 'element-plus'
import { Plus, SwitchButton } from '@element-plus/icons-vue'
import { LayoutDashboard, Folder, BookOpen, FileText, ListChecks, RotateCcw, CalendarCheck,
  Compass, Bug, History, ChartNoAxesCombined, Settings,
  CircleHelp, GitBranch, ChevronDown } from '@lucide/vue'
import { useMedia } from '@/utils/useMedia'
import PersonalInbox from '@/components/PersonalInbox.vue'
import { projectsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import { VERSION_STATUS_MAP, versionLabel } from '@/utils/labels'

const route = useRoute()
const router = useRouter()
const store = useAppStore()

// 顶栏最多显示六个常用入口，其余统一放在「更多」。
const desktop = useMedia('(min-width: 960px)')
const navItems = [
  { path: '/cockpit', label: '概览', icon: LayoutDashboard, group: '概览', visible: desktop },
  { path: '/projects', label: '项目管理', icon: Folder, group: '项目', visible: desktop },
  { path: '/rules', label: '业务规则', icon: BookOpen, group: '项目', visible: desktop },
  { path: '/requirements', label: '需求文档', icon: FileText, group: '项目' },
  { path: '/test-cases', label: '测试用例', icon: ListChecks, group: '测试', visible: desktop },
  { path: '/regression', label: '核心回归', icon: RotateCcw, group: '测试' },
  { path: '/tasks', label: '任务管理', icon: CalendarCheck, group: '测试', visible: useMedia('(min-width: 1120px)') },
  { path: '/exploration', label: 'AI 探索', icon: Compass, group: '测试' },
  { path: '/defects', label: '缺陷', icon: Bug, group: '复盘', visible: desktop },
  { path: '/reports', label: '版本报告', icon: ChartNoAxesCombined, group: '复盘' },
  { path: '/evolution', label: '历史避坑与复盘', icon: History, group: '复盘' },
  { path: '/models', label: '设置', icon: Settings, group: '系统' },
]
const primaryNav = computed(() => navItems.filter(item => item.visible?.value))
const moreItems = computed(() => navItems.filter(item => !item.visible?.value))
const currentMore = computed(() => moreItems.value.find(item => item.path === route.path))

// ---- 快速新建版本弹窗
const versionDialogOpen = ref(false)
const creatingVersion = ref(false)
const versionError = ref('')
const versionNameInputRef = ref<InputInstance | null>(null)
const versionForm = reactive({
  name: '',
  description: '',
  status: 'active',
})

function openCreateVersion() {
  if (!store.canEdit) {
    ElMessage.info('只读账号无法新建版本，请联系项目负责人。')
    return
  }
  if (!store.activeProjectId) {
    ElMessage.warning('请先创建并选择一个项目')
    return
  }
  versionForm.name = ''
  versionForm.description = ''
  versionForm.status = 'active'
  versionError.value = ''
  versionDialogOpen.value = true
}

function focusVersionInput() {
  versionNameInputRef.value?.focus()
}

function clearVersionError() {
  if (versionError.value) versionError.value = ''
}

function onVersionFormKeydown(e: KeyboardEvent) {
  // 遵循 IME 组合输入规范，避免输入法回车选词误提交
  if (e.isComposing || e.keyCode === 229) return
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    void submitCreateVersion()
  }
}

async function submitCreateVersion() {
  if (creatingVersion.value) return
  versionError.value = ''
  if (!versionForm.name.trim()) {
    versionError.value = '请输入版本名称，例如 v1.2.0'
    void nextTick(() => versionNameInputRef.value?.focus())
    return
  }
  creatingVersion.value = true
  try {
    const created = await projectsApi.createVersion(store.activeProjectId, {
      name: versionForm.name.trim(),
      description: versionForm.description.trim(),
      status: versionForm.status,
    })
    // 创建已经成功。单独处理列表刷新失败，避免用户误以为需要再次创建同名版本。
    versionDialogOpen.value = false
    try {
      await store.refreshVersions(created.id)
    } catch {
      ElMessage.warning(`版本「${created.name}」已创建，请重新加载版本列表。`)
      return
    }
    ElMessage.success(`已创建并切换至版本 ${created.name}`)
  } catch (err) {
    versionError.value = err instanceof Error ? err.message : '创建版本失败'
  } finally {
    creatingVersion.value = false
  }
}

async function handleLogout() {
  await store.logout()
  void router.replace('/login')
}

const roleLabel = computed(() => {
  const r = store.user?.role
  if (r === 'admin') return '管理员'
  if (r === 'qa') return '测试工程师'
  return '只读成员'
})
</script>

<template>
  <div class="shell-root">
    <a href="#main-content" class="skip-link">跳至主内容</a>
    <div class="shell-main">
      <header class="shell-topbar">
        <div class="topbar-left">
          <router-link to="/cockpit" class="brand-header" aria-label="AQA AI 质量保障平台首页" title="AQA · AI Quality Assurance（AI 质量保障）">
            <img class="brand-mark" src="@/assets/aqa.svg" alt="" />AQA
          </router-link>
          <div class="topbar-context">
            <div class="selector-wrap">
              <el-select
                :model-value="store.activeProjectId"
                placeholder="选择项目"
                class="project-select"
                :title="store.activeProject && store.activeProject.name + ' (' + store.activeProject.code + ')'"
                filterable
                :loading="store.loadingContext"
                aria-label="切换当前项目"
                @update:model-value="store.switchProject"
              >
                <template #prefix><Folder :size="16" /></template>
                <el-option v-for="p in store.projects" :key="p.id" :label="`${p.name} (${p.code})`" :value="p.id" />
              </el-select>
            </div>

            <div class="selector-wrap">
              <el-select
                :model-value="store.activeVersionId"
                placeholder="选择版本"
                class="version-select"
                :title="store.activeVersionLabel"
                :disabled="!store.activeProjectId"
                aria-label="切换当前版本"
                @update:model-value="store.selectVersion"
              >
                <template #prefix><GitBranch :size="16" /></template>
                <el-option v-for="v in store.versions" :key="v.id" :label="versionLabel(v)" :value="v.id">
                  <div class="ver-option-row">
                    <span>{{ versionLabel(v) }}</span>
                    <el-tag v-if="v.is_baseline" size="small" type="info" effect="plain">汇总</el-tag>
                    <span v-else class="status-pill" :class="VERSION_STATUS_MAP[v.status]?.pill || 'pill-muted'">
                      {{ VERSION_STATUS_MAP[v.status]?.label || v.status }}
                    </span>
                  </div>
                </el-option>
              </el-select>
              <el-tooltip content="在当前项目下快速新建子版本" placement="bottom">
                <el-button :disabled="!store.activeProjectId || !store.canEdit" aria-label="新建版本" class="new-version" :icon="Plus" @click="openCreateVersion" />
              </el-tooltip>
              <span class="selector-label">
                <el-tooltip placement="bottom" :trigger="['hover', 'focus']">
                  <template #content>
                    <div class="version-help-text">
                      <strong>全部版本</strong>汇总整个项目的需求、用例、缺陷和执行记录。<br />
                      <strong>子版本</strong>用于新增需求、用例和缺陷，以及运行需求测试和 AI 自主探索。
                    </div>
                  </template>
                  <button type="button" class="version-help" aria-label="查看全部版本和子版本说明">
                    <CircleHelp :size="16" />
                  </button>
                </el-tooltip>
              </span>
            </div>
          </div>
        </div>

        <nav aria-label="主导航" class="main-nav">
          <router-link
            v-for="link in primaryNav" :key="link.path"
            :to="link.path" class="nav-link"
          >{{ link.label }}</router-link>
          <el-dropdown trigger="click" @command="router.push($event)">
            <button type="button" class="nav-link" :class="{ 'router-link-active': currentMore }" aria-label="更多功能">
              {{ desktop ? '更多' : currentMore?.label || '菜单' }} <ChevronDown :size="14" />
            </button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item
                  v-for="(item, i) in moreItems" :key="item.path" :command="item.path"
                  :divided="i > 0 && moreItems[i - 1].group !== item.group"
                  :class="{ 'current-link': route.path === item.path }"
                >
                  <component :is="item.icon" :size="16" />{{ item.label }}
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </nav>

        <div class="topbar-actions">
          <PersonalInbox />
          <el-dropdown trigger="click">
            <button type="button" class="user-menu-btn" aria-label="用户账号菜单">
              <img class="user-avatar" src="@/assets/mint/avatar.webp" alt="" />
            </button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item disabled>{{ store.user?.display_name }} ({{ store.user?.username }}) · {{ roleLabel }}</el-dropdown-item>
                <el-dropdown-item divided :icon="SwitchButton" @click="handleLogout">退出登录</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </header>

      <main id="main-content" tabindex="-1" class="shell-content">
        <div v-if="store.contextError" class="callout-box callout-warning" role="alert">
          {{ store.contextError }}
          <el-button link type="primary" :loading="store.loadingContext" @click="store.switchProject()">重新加载</el-button>
        </div>
        <router-view v-slot="{ Component }">
          <transition name="page-fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </main>
    </div>

    <!-- 快速新建版本对话框 -->
    <el-dialog
      v-model="versionDialogOpen"
      title="新建项目版本"
      width="var(--dialog-compact)"
      destroy-on-close
      @opened="focusVersionInput"
    >
      <el-form label-position="top" @submit.prevent="submitCreateVersion">
        <el-form-item label="版本名称" required :error="versionError">
          <el-input
            ref="versionNameInputRef"
            v-model="versionForm.name"
            placeholder="例如 v1.2.0 或 12 月迭代"
            maxlength="64"
            @input="clearVersionError"
            @keydown="onVersionFormKeydown"
          />
        </el-form-item>
        <el-form-item label="版本状态">
          <el-select v-model="versionForm.status" style="width: 100%">
            <el-option label="进行中" value="active" />
            <el-option label="已发布" value="released" />
            <el-option label="已归档" value="archived" />
          </el-select>
        </el-form-item>
        <el-form-item label="版本说明">
          <el-input v-model="versionForm.description" type="textarea" :rows="3" placeholder="这个版本改了什么？哪些功能需要重点测试？" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="versionDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="creatingVersion" @click="submitCreateVersion">创建并切换</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.shell-root {
  --pad: clamp(22px, 3.6vw, 68px);
  --header-height: 56px;
}
.brand-header {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 19px;
  font-weight: 750;
  color: var(--text-strong);
  text-decoration: none;
}
.brand-mark { width: 27px; }
.main-nav {
  display: flex;
  align-items: stretch;
  gap: clamp(14px, calc(4vw - 32px), 32px);
  align-self: stretch;
  white-space: nowrap;
}
.main-nav :deep(.el-dropdown) { align-items: stretch; }
.main-nav .nav-link, .shell-topbar .main-nav button.nav-link {
  display: inline-flex;
  gap: 4px;
  align-items: center;
  font: inherit;
  font-weight: 500;
  line-height: 1.5;
  padding: 2px 0 0;
  color: var(--text);
  text-decoration: none;
  border-bottom: 2px solid transparent;
  border-radius: 0;
}
.main-nav .nav-link:hover, .current-link, .shell-topbar .main-nav .router-link-active,
.shell-topbar .main-nav button.router-link-active {
  color: var(--primary);
  border-bottom-color: currentColor;
}
.current-link { background: var(--primary-soft); }
.shell-topbar, .topbar-left, .topbar-context, .selector-wrap, .topbar-actions, .ver-option-row {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 12px;
}
.shell-topbar {
  position: sticky;
  top: 0;
  z-index: 40;
  justify-content: space-between;
  min-height: var(--header-height);
  padding-inline: clamp(16px, 2vw, 36px);
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
}
.shell-content { max-width: 1660px; margin: auto; padding: 8px var(--pad) 32px; outline: none; }
.shell-topbar button:where(:not(.el-button)) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-muted);
  cursor: pointer;
}
.shell-topbar button:not(.el-button):hover { color: var(--primary); background: var(--bg-hover); }
.topbar-left { gap: 10px; }
.version-help { width: 26px; height: 32px; }
.topbar-context { gap: 2px; }
.topbar-context::before { content: ''; height: 18px; border-left: 1px solid var(--border); margin-right: 4px; }
.selector-wrap { gap: 2px; }
.project-select { width: clamp(192px,13vw,224px); }
.version-select { width: clamp(128px,10vw,196px); }
.selector-wrap :deep(.el-select__wrapper), .new-version {
  min-height: 34px;
  height: 34px;
  border-radius: var(--radius-sm);
  border: 0;
  box-shadow: none;
  font-size: 14px;
  font-weight: 500;
}
.selector-wrap :deep(.el-select__wrapper:hover), .new-version:hover { box-shadow: inset 0 0 0 1px var(--border-strong); }
.selector-wrap :deep(.el-select__wrapper.is-focused) { box-shadow: inset 0 0 0 1px var(--primary); }
.selector-wrap :deep(.el-select__prefix) { color: var(--primary-hover); }
.new-version { width: 28px; flex: none; font-size: 16px; padding: 0; }
.version-help-text { max-width: min(340px,80vw); line-height: 1.8; }
.selector-label { display: flex; }
.ver-option-row { justify-content: space-between; }
.topbar-actions { gap: 14px; flex: none; }
.topbar-actions > :deep(.el-dropdown) { border-left: 1px solid var(--border); padding-left: 16px; }
.user-avatar { width: 32px; height: 32px; border-radius: 50%; }

@media (max-width: 1280px) {
  .shell-root { --pad: 20px; }
  .topbar-actions, .topbar-left { gap: 6px; }
}
@media (max-width: 1120px) {
  .main-nav { gap: 13px; }
  .selector-wrap :deep(.el-select__prefix) { display: none; }
  .selector-wrap :deep(.el-select__wrapper) { padding-inline: 6px; }
  .topbar-context::before { display: none; }
}
@media (max-width: 800px) {
  .shell-topbar { flex-wrap: wrap; gap: 8px; padding-block: 8px; }
  .topbar-left { display: contents; }
  .topbar-context { order: 1; flex-basis: 100%; }
  .selector-wrap { flex: 1; }
  .selector-wrap :deep(.el-select) { width: 100%; }
}
</style>

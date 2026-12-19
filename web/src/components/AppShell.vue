<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import type { InputInstance } from 'element-plus'
import {
  Bell,
  Box,
  Calendar,
  Compass,
  Cpu,
  DataAnalysis,
  Document,
  Expand,
  Files,
  Fold,
  FolderOpened,
  List,
  MagicStick,
  Menu,
  Notebook,
  Plus,
  QuestionFilled,
  RefreshRight,
  Search,
  SwitchButton,
  TrendCharts,
  User,
  UserFilled,
  WarningFilled,
} from '@element-plus/icons-vue'
import PersonalInbox from '@/components/PersonalInbox.vue'
import { projectsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import { VERSION_STATUS_MAP } from '@/utils/labels'

const inbox = ref<InstanceType<typeof PersonalInbox>>()
const route = useRoute()
const router = useRouter()
const store = useAppStore()

interface NavItem {
  path: string
  label: string
  icon: unknown
  keywords: string
}

interface NavGroup {
  title: string
  items: NavItem[]
}

interface CommandEntry {
  id: string
  label: string
  group: string
  icon: unknown
  keywords: string
  type: 'route' | 'action'
  path?: string
  action?: () => void
}

const navGroups: NavGroup[] = [
  {
    title: '质量概览',
    items: [{ path: '/cockpit', label: '质量驾驶舱', icon: DataAnalysis, keywords: '驾驶舱 上线评估 雷达 指标 总览' }],
  },
  {
    title: '项目与规则',
    items: [
      { path: '/projects', label: '项目管理', icon: FolderOpened, keywords: '项目 系统入口 仓库 登录 账号 数据库 版本' },
      { path: '/rules', label: '业务规则与知识库', icon: Notebook, keywords: '业务规则 知识库 历史资料 扫描' },
    ],
  },
  {
    title: '测试设计与执行',
    items: [
      { path: '/requirements', label: '需求文档', icon: Document, keywords: '需求 原型 导入 解析' },
      { path: '/test-cases', label: '测试用例', icon: List, keywords: '用例 生成 评审 脚本 执行' },
      { path: '/regression', label: '核心回归测试', icon: RefreshRight, keywords: '回归 P0 P1 沿用 改动 接口自动化' },
      { path: '/tasks', label: '任务管理', icon: Calendar, keywords: '任务 调度队列 并发上限' },
      { path: '/exploration', label: 'AI 自主探索', icon: Compass, keywords: '探索 自主 逛页面 截图 巡检' },
    ],
  },
  {
    title: '缺陷与复盘',
    items: [
      { path: '/defects', label: '缺陷中心', icon: WarningFilled, keywords: '缺陷 Bug 致命 严重 误报 原因' },
      { path: '/evolution', label: '历史避坑与复盘', icon: TrendCharts, keywords: '复盘 避坑 错题 上线评估 趋势' },
      { path: '/reports', label: '版本测试报告', icon: Files, keywords: '报告 模板 导出 Word PDF HTML Markdown' },
    ],
  },
  {
    title: '系统设置',
    items: [{ path: '/models', label: 'AI 模型与系统设置', icon: Cpu, keywords: '模型 测试规范 提示词 容器 账号 权限' }],
  },
]

const allNavItems = navGroups.flatMap((g) => g.items.map((item) => ({ ...item, group: g.title })))

// ---- 响应式侧边栏折叠与移动端抽屉
const SIDEBAR_STORAGE_KEY = 'aqa_sidebar_collapsed'
const sidebarCollapsed = ref(localStorage.getItem(SIDEBAR_STORAGE_KEY) === '1')
const mobileNavOpen = ref(false)

function toggleSidebarCollapsed() {
  sidebarCollapsed.value = !sidebarCollapsed.value
  localStorage.setItem(SIDEBAR_STORAGE_KEY, sidebarCollapsed.value ? '1' : '0')
}

watch(
  () => route.fullPath,
  () => {
    mobileNavOpen.value = false
  }
)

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
  versionError.value = ''
  if (!versionForm.name.trim()) {
    versionError.value = '请输入版本名称，例如 v1.1.0 或 2026Q4-Sprint1'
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
    await store.refreshVersions(created.id)
    versionDialogOpen.value = false
    ElMessage.success(`已创建并切换至版本 ${created.name}`)
  } catch (err) {
    versionError.value = err instanceof Error ? err.message : '创建版本失败'
  } finally {
    creatingVersion.value = false
  }
}

// ---- 全局快捷跳转面板 (Cmd/Ctrl + K)
const isMac = typeof navigator !== 'undefined' && /mac|iphone|ipad/i.test(navigator.platform || navigator.userAgent)
const shortcutLabel = isMac ? '⌘K' : 'Ctrl+K'

const cmdOpen = ref(false)
const cmdKeyword = ref('')
const activeCmdIndex = ref(0)
const cmdInputRef = ref<InputInstance | null>(null)
const cmdListRef = ref<HTMLElement | null>(null)

const allCommands = computed<CommandEntry[]>(() => {
  const navCmds: CommandEntry[] = allNavItems.map((item) => ({
    id: `nav:${item.path}`,
    label: item.label,
    group: item.group,
    icon: item.icon,
    keywords: item.keywords,
    type: 'route',
    path: item.path,
  }))
  const actionCmds: CommandEntry[] = [
    {
      id: 'tab:schedules', label: '定时测试', group: '任务管理', icon: Calendar,
      keywords: '计划 cron 调度', type: 'route', path: '/tasks?tab=schedules',
    },
    {
      id: 'tab:permissions', label: '权限与审计', group: '项目管理', icon: UserFilled,
      keywords: '成员权限 审计记录 项目角色', type: 'route', path: '/projects?tab=permissions',
    },
    {
      id: 'tab:usage', label: '模型用量', group: 'AI 模型与系统设置', icon: TrendCharts,
      keywords: '用量 费用 成本 token', type: 'route', path: '/models?tab=usage',
    },
    {
      id: 'tab:evaluations', label: '效果评测', group: 'AI 模型与系统设置', icon: DataAnalysis,
      keywords: '模型评测 盲测 手工评分', type: 'route', path: '/models?tab=evaluations',
    },
    {
      id: 'act:inbox',
      label: '我的消息',
      group: '快捷操作',
      icon: Bell,
      keywords: '消息 通知 收件箱 未读',
      type: 'action',
      action: () => inbox.value?.open(),
    },
    {
      id: 'act:autopilot',
      label: '一键启动项目全自动 AI 测试',
      group: '快捷操作',
      icon: MagicStick,
      keywords: '全自动 一键测试 autopilot full_auto 智能体 流水线 ai 测试',
      type: 'route',
      path: '/projects?autopilot=1',
    },
    {
      id: 'act:new-version',
      label: '新建项目版本',
      group: '快捷操作',
      icon: Plus,
      keywords: '新建 版本 create version',
      type: 'action',
      action: openCreateVersion,
    },
    {
      id: 'act:toggle-sidebar',
      label: sidebarCollapsed.value ? '展开左侧导航栏' : '收起左侧导航栏',
      group: '快捷操作',
      icon: sidebarCollapsed.value ? Expand : Fold,
      keywords: '侧边栏 折叠 展开 sidebar',
      type: 'action',
      action: toggleSidebarCollapsed,
    },
  ]
  return [...navCmds, ...actionCmds]
})

const filteredCommands = computed(() => {
  const kw = cmdKeyword.value.trim().toLowerCase()
  if (!kw) return allCommands.value
  return allCommands.value.filter(
    (item) => item.label.toLowerCase().includes(kw) || item.keywords.toLowerCase().includes(kw) || item.group.toLowerCase().includes(kw)
  )
})

watch(filteredCommands, (list) => {
  if (!list.length) {
    activeCmdIndex.value = -1
  } else if (activeCmdIndex.value < 0 || activeCmdIndex.value >= list.length) {
    activeCmdIndex.value = 0
  }
})

function openCommandPalette() {
  cmdKeyword.value = ''
  activeCmdIndex.value = 0
  cmdOpen.value = true
}

function focusCmdInput() {
  cmdInputRef.value?.focus()
}

function executeCommand(entry: CommandEntry) {
  cmdOpen.value = false
  if (entry.type === 'route' && entry.path) {
    void router.push(entry.path)
  } else if (entry.type === 'action' && entry.action) {
    entry.action()
  }
}

function scrollActiveCmdIntoView() {
  void nextTick(() => {
    const el = cmdListRef.value?.querySelector<HTMLElement>(`[data-cmd-index="${activeCmdIndex.value}"]`)
    el?.scrollIntoView({ block: 'nearest' })
  })
}

function onCmdKeydown(e: KeyboardEvent) {
  // 遵循 IME 组合输入保护规则，避免中文输入法回车选词误触发跳转
  if (e.isComposing || e.keyCode === 229) return
  const list = filteredCommands.value
  if (!list.length) return

  if (e.key === 'ArrowDown') {
    e.preventDefault()
    activeCmdIndex.value = (activeCmdIndex.value + 1) % list.length
    scrollActiveCmdIntoView()
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    activeCmdIndex.value = (activeCmdIndex.value - 1 + list.length) % list.length
    scrollActiveCmdIntoView()
  } else if (e.key === 'Home') {
    e.preventDefault()
    activeCmdIndex.value = 0
    scrollActiveCmdIntoView()
  } else if (e.key === 'End') {
    e.preventDefault()
    activeCmdIndex.value = list.length - 1
    scrollActiveCmdIntoView()
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const target = list[activeCmdIndex.value] || list[0]
    if (target) executeCommand(target)
  }
}

function handleGlobalKeydown(e: KeyboardEvent) {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    if (cmdOpen.value) {
      cmdOpen.value = false
    } else {
      openCommandPalette()
    }
  } else if (e.key === 'Escape' && mobileNavOpen.value) {
    mobileNavOpen.value = false
  }
}

async function onProjectChange(pid: string) {
  await store.selectProject(pid)
}

function onVersionChange(vid: string) {
  store.selectVersion(vid)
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

onMounted(() => {
  window.addEventListener('keydown', handleGlobalKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
})
</script>

<template>
  <div class="shell-root">
    <!-- 无障碍跳转主内容链接 -->
    <a href="#main-content" class="skip-link">跳至主内容</a>

    <!-- 移动端抽屉遮罩 -->
    <div v-if="mobileNavOpen" class="mobile-backdrop" aria-hidden="true" @click="mobileNavOpen = false" />

    <!-- 左侧固定导航栏（支持桌面折叠与移动端滑出） -->
    <aside
      class="shell-sidebar"
      :class="{ collapsed: sidebarCollapsed, 'mobile-open': mobileNavOpen }"
      aria-label="应用侧边栏"
    >
      <router-link to="/cockpit" class="brand-header" :title="sidebarCollapsed ? 'AQA 智测平台' : undefined">
        <div class="brand-mark">
          <el-icon :size="18"><Box /></el-icon>
        </div>
        <div v-show="!sidebarCollapsed || mobileNavOpen" class="brand-info">
          <div class="brand-name">AQA 智测平台</div>
          <div class="brand-sub">AI 驱动质量保障 v2</div>
        </div>
      </router-link>

      <nav class="sidebar-nav" aria-label="主导航">
        <div v-for="group in navGroups" :key="group.title" class="nav-group">
          <div v-show="!sidebarCollapsed || mobileNavOpen" class="nav-group-title">{{ group.title }}</div>
          <el-tooltip
            v-for="item in group.items"
            :key="item.path"
            :content="item.label"
            placement="right"
            :disabled="!sidebarCollapsed || mobileNavOpen"
            :show-after="200"
          >
            <router-link
              :to="item.path"
              class="nav-item"
              :class="{ active: route.path === item.path }"
              :aria-current="route.path === item.path ? 'page' : undefined"
              :aria-label="item.label"
            >
              <el-icon class="nav-icon"><component :is="item.icon" /></el-icon>
              <span v-show="!sidebarCollapsed || mobileNavOpen" class="nav-label">{{ item.label }}</span>
            </router-link>
          </el-tooltip>
        </div>
      </nav>

      <div class="sidebar-footer">
        <el-tooltip
          :content="`快速跳转 (${shortcutLabel})`"
          placement="right"
          :disabled="!sidebarCollapsed || mobileNavOpen"
        >
          <button
            type="button"
            class="cmd-trigger"
            aria-label="快速跳转页面与操作"
            @click="openCommandPalette"
          >
            <el-icon><Search /></el-icon>
            <span v-show="!sidebarCollapsed || mobileNavOpen">快速跳转页面</span>
            <kbd v-show="!sidebarCollapsed || mobileNavOpen" class="kbd-chip">{{ shortcutLabel }}</kbd>
          </button>
        </el-tooltip>

        <button
          type="button"
          class="collapse-btn"
          :aria-label="sidebarCollapsed ? '展开导航栏' : '收起导航栏'"
          :title="sidebarCollapsed ? '展开导航栏' : '收起导航栏'"
          @click="toggleSidebarCollapsed"
        >
          <el-icon>
            <Expand v-if="sidebarCollapsed" />
            <Fold v-else />
          </el-icon>
        </button>
      </div>
    </aside>

    <!-- 右侧主工作区 -->
    <div class="shell-main">
      <header class="shell-topbar">
        <div class="topbar-left">
          <button
            type="button"
            class="mobile-menu-btn"
            aria-label="打开导航菜单"
            :aria-expanded="mobileNavOpen"
            @click="mobileNavOpen = !mobileNavOpen"
          >
            <el-icon :size="18"><Menu /></el-icon>
          </button>

          <div class="topbar-context">
            <div class="selector-wrap">
              <span class="selector-label">项目</span>
              <el-select
                :model-value="store.activeProjectId"
                placeholder="选择项目"
                class="project-select"
                filterable
                :loading="store.loadingContext"
                aria-label="切换当前项目"
                @update:model-value="onProjectChange"
              >
                <el-option v-for="p in store.projects" :key="p.id" :label="`${p.name} (${p.code})`" :value="p.id" />
              </el-select>
            </div>

            <div class="selector-wrap">
              <span class="selector-label">
                版本
                <el-tooltip placement="bottom" :trigger="['hover', 'focus']">
                  <template #content>
                    <div class="version-help-text">
                      <strong>基线版本</strong>汇总所有子版本的需求、用例、缺陷和执行记录，也可以管理和运行核心回归测试。<br />
                      <strong>子版本</strong>用于新增需求、用例和缺陷，以及运行需求测试和 AI 自主探索。
                    </div>
                  </template>
                  <button type="button" class="version-help" aria-label="查看基线版本和子版本说明">
                    <el-icon><QuestionFilled /></el-icon>
                  </button>
                </el-tooltip>
              </span>
              <el-select
                :model-value="store.activeVersionId"
                placeholder="选择版本"
                class="version-select"
                :disabled="!store.activeProjectId"
                aria-label="切换当前版本"
                @update:model-value="onVersionChange"
              >
                <el-option v-for="v in store.versions" :key="v.id" :label="v.name" :value="v.id">
                  <div class="ver-option-row">
                    <span>{{ v.name }}</span>
                    <el-tag v-if="v.is_baseline" size="small" type="info" effect="plain">基线</el-tag>
                    <span class="status-pill" :class="VERSION_STATUS_MAP[v.status]?.pill || 'pill-muted'">
                      {{ VERSION_STATUS_MAP[v.status]?.label || v.status }}
                    </span>
                  </div>
                </el-option>
              </el-select>
              <el-tooltip content="在当前项目下快速新建子版本" placement="bottom">
                <el-button size="small" :icon="Plus" @click="openCreateVersion">新建版本</el-button>
              </el-tooltip>
            </div>
          </div>
        </div>

        <div class="topbar-actions">
          <el-tooltip :content="`快速跳转 (${shortcutLabel})`" placement="bottom">
            <button
              type="button"
              class="topbar-cmd-btn"
              aria-label="打开快速跳转面板"
              @click="openCommandPalette"
            >
              <el-icon><Search /></el-icon>
              <span class="topbar-cmd-text">跳转</span>
              <kbd class="kbd-chip">{{ shortcutLabel }}</kbd>
            </button>
          </el-tooltip>

          <PersonalInbox ref="inbox" />
          <el-dropdown trigger="click">
            <button type="button" class="user-menu-btn" aria-label="用户账号菜单">
              <span class="user-avatar">
                <el-icon><User /></el-icon>
              </span>
              <span class="user-meta">
                <span class="user-name">{{ store.user?.display_name || store.user?.username }}</span>
                <span class="user-role">{{ roleLabel }}</span>
              </span>
            </button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item disabled>账号：{{ store.user?.username }}</el-dropdown-item>
                <el-dropdown-item divided :icon="SwitchButton" @click="handleLogout">退出登录</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </header>

      <main id="main-content" tabindex="-1" class="shell-content">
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
      width="440px"
      destroy-on-close
      @opened="focusVersionInput"
    >
      <el-form label-position="top" @submit.prevent="submitCreateVersion">
        <el-form-item label="版本名称" required :error="versionError">
          <el-input
            ref="versionNameInputRef"
            v-model="versionForm.name"
            placeholder="例如 S.2.40.1 或 20261216迭代"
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

    <!-- Cmd/Ctrl + K 快速跳转面板 -->
    <el-dialog
      v-model="cmdOpen"
      title="快速跳转与操作"
      width="500px"
      destroy-on-close
      @opened="focusCmdInput"
    >
      <el-input
        ref="cmdInputRef"
        v-model="cmdKeyword"
        :prefix-icon="Search"
        placeholder="输入模块或操作关键词（↑↓ 选择，Enter 跳转）"
        clearable
        aria-label="搜索平台模块与操作"
        @keydown="onCmdKeydown"
      />
      <div
        ref="cmdListRef"
        class="cmd-list"
        role="listbox"
        aria-label="可跳转页面与操作列表"
      >
        <button
          v-for="(item, idx) in filteredCommands"
          :key="item.id"
          type="button"
          role="option"
          :aria-selected="idx === activeCmdIndex"
          :data-cmd-index="idx"
          class="cmd-item"
          :class="{ active: idx === activeCmdIndex }"
          @mouseenter="activeCmdIndex = idx"
          @click="executeCommand(item)"
        >
          <span class="cmd-item-left">
            <el-icon><component :is="item.icon" /></el-icon>
            <span>{{ item.label }}</span>
          </span>
          <span class="cmd-group">{{ item.group }}</span>
        </button>
        <div v-if="!filteredCommands.length" class="cmd-empty">未匹配到对应模块或操作</div>
      </div>
      <div class="cmd-footer-hint">
        <span><kbd class="kbd-mini">↑</kbd><kbd class="kbd-mini">↓</kbd> 切换</span>
        <span><kbd class="kbd-mini">Enter</kbd> 确认</span>
        <span><kbd class="kbd-mini">Esc</kbd> 关闭</span>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.shell-root {
  display: flex;
  min-height: 100vh;
  background: var(--bg-canvas);
}

.mobile-backdrop {
  display: none;
}

.shell-sidebar {
  width: 236px;
  flex-shrink: 0;
  background: var(--bg-surface);
  border-right: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  position: sticky;
  top: 0;
  height: 100vh;
  transition: width var(--transition-base);
  z-index: 30;
}

.shell-sidebar.collapsed {
  width: 68px;
}

.brand-header {
  height: 56px;
  padding: 0 16px;
  display: flex;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid var(--border-subtle);
  text-decoration: none;
  cursor: pointer;
  transition: background-color var(--transition-fast);
}

.shell-sidebar.collapsed .brand-header {
  justify-content: center;
  padding: 0 10px;
}

.brand-header:hover {
  background: var(--bg-hover);
}

.brand-mark {
  width: 32px;
  height: 32px;
  border-radius: var(--radius-md);
  background: var(--primary);
  color: #ffffff;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.brand-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-strong);
  line-height: 1.25;
  white-space: nowrap;
}

.brand-sub {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.25;
  white-space: nowrap;
}

.sidebar-nav {
  flex: 1;
  overflow-y: auto;
  padding: 12px 10px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.nav-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.nav-group-title {
  padding: 4px 10px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-muted);
  white-space: nowrap;
}

.nav-item {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 8px 10px;
  border-radius: var(--radius-md);
  color: var(--text);
  text-decoration: none;
  font-size: 13px;
  font-weight: 500;
  transition:
    background-color var(--transition-fast),
    color var(--transition-fast);
  white-space: nowrap;
}

.shell-sidebar.collapsed .nav-item {
  justify-content: center;
  padding: 9px;
}

.nav-item:hover {
  background: var(--bg-hover);
  color: var(--text-strong);
}

.nav-item.active {
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 600;
}

.nav-icon {
  font-size: 16px;
  flex-shrink: 0;
}

.nav-label {
  overflow: hidden;
  text-overflow: ellipsis;
}

.sidebar-footer {
  padding: 10px 10px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  gap: 6px;
}

.shell-sidebar.collapsed .sidebar-footer {
  flex-direction: column;
}

.cmd-trigger {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-hover);
  color: var(--text-muted);
  font-size: 12px;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    color var(--transition-fast),
    background-color var(--transition-fast);
}

.shell-sidebar.collapsed .cmd-trigger {
  width: 100%;
  justify-content: center;
  padding: 8px;
}

.cmd-trigger:hover {
  border-color: var(--border-strong);
  color: var(--text-strong);
  background: var(--bg-surface);
}

.collapse-btn {
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text-muted);
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    color var(--transition-fast),
    background-color var(--transition-fast);
}

.shell-sidebar.collapsed .collapse-btn {
  width: 100%;
}

.collapse-btn:hover {
  border-color: var(--primary-border);
  color: var(--primary);
  background: var(--primary-soft);
}

.kbd-chip {
  margin-left: auto;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--bg-surface);
  font-size: 12px;
  font-family: inherit;
  color: var(--text-muted);
  white-space: nowrap;
}

.shell-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.shell-topbar {
  min-height: 56px;
  height: auto;
  padding: 8px 22px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  flex-wrap: wrap;
  position: sticky;
  top: 0;
  z-index: 20;
}

.topbar-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex-wrap: wrap;
}

.mobile-menu-btn {
  display: none;
  width: 34px;
  height: 34px;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text-strong);
  cursor: pointer;
}

.topbar-context {
  display: flex;
  align-items: center;
  gap: 12px 14px;
  flex-wrap: wrap;
}

.selector-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.selector-label {
  display: inline-flex;
  align-items: center;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
  white-space: nowrap;
}

.version-help {
  display: inline-flex;
  padding: 5px;
  margin-right: -4px;
  border: 0;
  background: transparent;
  color: inherit;
  font-size: 14px;
  cursor: help;
}

.version-help:hover,
.version-help:focus-visible {
  color: var(--primary);
}

.version-help-text {
  max-width: min(320px, 80vw);
  line-height: 1.7;
}

.project-select {
  width: 220px;
}

.version-select {
  width: 176px;
}

.ver-option-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
}

.topbar-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-left: auto;
}

.topbar-cmd-btn {
  display: none;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-hover);
  color: var(--text-muted);
  font-size: 12px;
  cursor: pointer;
}

.topbar-cmd-btn:hover {
  border-color: var(--border-strong);
  color: var(--text-strong);
}

.user-menu-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 8px;
  border-radius: var(--radius-md);
  border: 1px solid transparent;
  background: transparent;
  cursor: pointer;
  transition:
    background-color var(--transition-fast),
    border-color var(--transition-fast);
}

.user-menu-btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-subtle);
}

.user-avatar {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  background: var(--primary-soft);
  color: var(--primary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.user-meta {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  line-height: 1.25;
}

.user-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.user-role {
  font-size: 12px;
  color: var(--text-muted);
}

.shell-content {
  flex: 1;
  padding: 20px 24px 28px;
  max-width: 1600px;
  width: 100%;
  margin: 0 auto;
  outline: none;
}

.cmd-list {
  margin-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 340px;
  overflow-y: auto;
}

.cmd-item {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 9px 12px;
  border-radius: var(--radius-md);
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-strong);
  font-size: 13px;
  cursor: pointer;
  transition:
    background-color var(--transition-fast),
    color var(--transition-fast),
    border-color var(--transition-fast);
}

.cmd-item:hover,
.cmd-item.active {
  background: var(--primary-soft);
  border-color: var(--primary-border);
  color: var(--primary);
}

.cmd-item-left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-weight: 500;
}

.cmd-group {
  font-size: 12px;
  color: var(--text-muted);
}

.cmd-empty {
  padding: 20px;
  text-align: center;
  color: var(--text-muted);
  font-size: 13px;
}

.cmd-footer-hint {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: 12px;
  color: var(--text-muted);
}

.kbd-mini {
  display: inline-block;
  padding: 1px 5px;
  margin-right: 3px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--bg-hover);
  font-family: inherit;
  font-size: 12px;
  color: var(--text);
}

@media (max-width: 960px) {
  .mobile-menu-btn,
  .topbar-cmd-btn {
    display: inline-flex;
  }

  .mobile-backdrop {
    display: block;
    position: fixed;
    inset: 0;
    background: rgba(16, 24, 40, 0.36);
    z-index: 39;
  }

  .shell-sidebar {
    position: fixed;
    left: 0;
    top: 0;
    bottom: 0;
    width: 248px !important;
    transform: translateX(-100%);
    transition: transform var(--transition-base);
    z-index: 40;
    box-shadow: var(--shadow-md);
  }

  .shell-sidebar.mobile-open {
    transform: translateX(0);
  }

  .collapse-btn {
    display: none;
  }

  .shell-topbar {
    padding: 8px 14px;
  }

  .shell-content {
    padding: 14px 14px 22px;
  }
}

@media (max-width: 640px) {
  .topbar-left {
    display: contents;
  }

  .topbar-context {
    order: 1;
    width: 100%;
    gap: 8px;
  }

  .topbar-context .selector-wrap {
    flex-wrap: wrap;
  }

  .project-select {
    width: 170px;
  }

  .version-select {
    width: min(170px, 44vw);
  }

  .topbar-cmd-text,
  .topbar-cmd-btn .kbd-chip,
  .user-meta {
    display: none;
  }
}
</style>

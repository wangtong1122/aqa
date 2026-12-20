<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import type { InputInstance } from 'element-plus'
import {
  Bell,
  Calendar,
  DataAnalysis,
  Expand,
  Fold,
  MagicStick,
  Menu,
  Plus,
  Search,
  SwitchButton,
  TrendCharts,
  UserFilled,
} from '@element-plus/icons-vue'
import { LayoutDashboard, Folder, BookOpen, FileText, ListChecks, RotateCcw, CalendarCheck,
  Compass, Bug, History, ChartNoAxesCombined, Settings, Search as SearchIcon,
  CircleHelp, GitBranch, PanelLeftClose, PanelLeftOpen } from '@lucide/vue'
import { useMedia } from '@/utils/useMedia'
import PersonalInbox from '@/components/PersonalInbox.vue'
import { projectsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import { VERSION_STATUS_MAP, versionLabel } from '@/utils/labels'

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
    items: [{ path: '/cockpit', label: '质量驾驶舱', icon: LayoutDashboard, keywords: '驾驶舱 上线评估 雷达 指标 总览' }],
  },
  {
    title: '项目与规则',
    items: [
      { path: '/projects', label: '项目管理', icon: Folder, keywords: '项目 系统入口 仓库 登录 账号 数据库 版本' },
      { path: '/rules', label: '业务规则与知识库', icon: BookOpen, keywords: '业务规则 知识库 历史资料 扫描' },
    ],
  },
  {
    title: '测试设计与执行',
    items: [
      { path: '/requirements', label: '需求文档', icon: FileText, keywords: '需求 原型 导入 解析' },
      { path: '/test-cases', label: '测试用例', icon: ListChecks, keywords: '用例 生成 评审 脚本 执行' },
      { path: '/regression', label: '核心回归测试', icon: RotateCcw, keywords: '回归 P0 P1 沿用 改动 接口自动化' },
      { path: '/tasks', label: '任务管理', icon: CalendarCheck, keywords: '任务 调度队列 并发上限' },
      { path: '/exploration', label: 'AI 自主探索', icon: Compass, keywords: '探索 自主 逛页面 截图 巡检' },
    ],
  },
  {
    title: '缺陷与复盘',
    items: [
      { path: '/defects', label: '缺陷中心', icon: Bug, keywords: '缺陷 Bug 致命 严重 误报 原因' },
      { path: '/evolution', label: '历史避坑与复盘', icon: History, keywords: '复盘 避坑 错题 上线评估 趋势' },
      { path: '/reports', label: '版本测试报告', icon: ChartNoAxesCombined, keywords: '报告 模板 导出 Word PDF HTML Markdown' },
    ],
  },
  {
    title: '系统设置',
    items: [{ path: '/models', label: '设置', icon: Settings, keywords: 'AI 模型与系统设置 测试规范 提示词 容器 账号 权限' }],
  },
]

const allNavItems = navGroups.flatMap((g) => g.items.map((item) => ({ ...item, group: g.title })))

// ---- 响应式侧边栏折叠与移动端抽屉
const SIDEBAR_STORAGE_KEY = 'aqa_sidebar_collapsed'
const compact = useMedia('(max-width: 1199px)')
const mobile = useMedia('(max-width: 959px)')
const savedCollapsed = () => compact.value || localStorage.getItem(SIDEBAR_STORAGE_KEY) === '1'
const sidebarCollapsed = ref(savedCollapsed())
watch(compact, () => { sidebarCollapsed.value = savedCollapsed() })
const mobileNavOpen = ref(false)
watch(mobile, () => { mobileNavOpen.value = false })

function toggleSidebarCollapsed() {
  sidebarCollapsed.value = !sidebarCollapsed.value
  if (!compact.value) localStorage.setItem(SIDEBAR_STORAGE_KEY, sidebarCollapsed.value ? '1' : '0')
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
      id: 'tab:runs', label: '执行记录', group: '任务管理', icon: History,
      keywords: '测试批次 用例结果 执行历史', type: 'route', path: '/tasks?tab=runs',
    },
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
  <div class="shell-root" :class="{ compact: sidebarCollapsed }">
    <!-- 无障碍跳转主内容链接 -->
    <a href="#main-content" class="skip-link">跳至主内容</a>

    <!-- 移动端抽屉遮罩 -->
    <div v-if="mobileNavOpen" class="mobile-backdrop" aria-hidden="true" @click="mobileNavOpen = false" />

    <!-- 左侧固定导航栏（支持桌面折叠与移动端滑出） -->
    <aside
      class="shell-sidebar" :inert="mobile && !mobileNavOpen"
      :class="{ collapsed: sidebarCollapsed, 'mobile-open': mobileNavOpen }"
      aria-label="应用侧边栏"
    >
      <router-link to="/cockpit" class="brand-header" aria-label="AQA 智测平台首页" @click="mobileNavOpen = false" :title="sidebarCollapsed ? 'AQA 智测平台' : undefined">
        <img class="brand-mark" src="@/assets/mint/mark.webp" alt="AQA" />
        <div v-show="!sidebarCollapsed || mobileNavOpen" class="brand-info">
          <div class="brand-name">AQA 智测平台</div>
        </div>
      </router-link>

      <nav class="sidebar-nav" aria-label="主导航">
        <div v-for="group in navGroups" :key="group.title" class="nav-group">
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
              class="nav-item" @click="mobileNavOpen = false"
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

    </aside>

    <!-- 右侧主工作区 -->
    <div class="shell-main" :inert="mobile && mobileNavOpen">
      <header class="shell-topbar">
        <div class="topbar-left">
          <button
            type="button"
            class="collapse-btn"
            :aria-label="sidebarCollapsed ? '展开导航栏' : '收起导航栏'"
            :title="sidebarCollapsed ? '展开导航栏' : '收起导航栏'"
            @click="toggleSidebarCollapsed"
          >
            <PanelLeftOpen v-if="sidebarCollapsed" :size="18" />
            <PanelLeftClose v-else :size="18" />
          </button>
          <button
            type="button"
            class="mobile-menu-btn"
            aria-label="打开导航菜单"
            :aria-expanded="mobileNavOpen"
            @click="mobileNavOpen = !mobileNavOpen"
          >
            <el-icon :size="18"><Menu /></el-icon>
          </button>

          <span class="mobile-brand">AQA 智测平台</span>
          <div class="topbar-context">
            <div class="selector-wrap">
              <el-select
                :model-value="store.activeProjectId"
                placeholder="选择项目"
                class="project-select"
                :title="store.activeProject?.name"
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

        <div class="topbar-actions">
          <el-tooltip :content="`快速跳转 (${shortcutLabel})`" placement="bottom">
            <button
              type="button"
              class="topbar-cmd-btn"
              aria-label="打开快速跳转面板"
              @click="openCommandPalette"
            >
              <SearchIcon :size="16" />
              <span>快速跳转</span>
              <kbd>{{ shortcutLabel }}</kbd>
            </button>
          </el-tooltip>

          <PersonalInbox ref="inbox" />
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

    <!-- Cmd/Ctrl + K 快速跳转面板 -->
    <el-dialog
      v-model="cmdOpen"
      title="快速跳转与操作"
      width="var(--dialog-short)"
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
  --rail: 212px;
  --pad: clamp(18px, 1.65vw, 28px);
  --header-height: 60px;
}
.shell-root.compact { --rail: 64px; }
.shell-sidebar {
  position: fixed;
  inset: 0 auto 0 0;
  z-index: 40;
  width: var(--rail);
  display: flex;
  flex-direction: column;
  background: var(--bg-surface);
  border-right: 1px solid var(--border);
}
.brand-header, .nav-item {
  display: flex;
  align-items: center;
  gap: 12px;
  color: var(--text);
  text-decoration: none;
  white-space: nowrap;
}
.brand-header {
  min-height: var(--header-height);
  padding-inline: 20px;
  gap: 9px;
  border-bottom: 1px solid var(--border);
}
.brand-mark { width: 31px; }
.brand-name { font-size: 17px; font-weight: 700; color: var(--text-strong); }
.sidebar-nav {
  display: flex;
  flex-direction: column;
  flex: 1;
  overflow-y: auto;
  scrollbar-width: thin;
  padding: 14px 10px 10px;
}
.nav-group:last-child { margin-top: auto; padding-top: 10px; border-top: 1px solid var(--border-subtle); }
.nav-item {
  height: 40px;
  padding-inline: 14px;
  border-radius: 9px;
  font-size: 14px;
  font-weight: 500;
  margin-bottom: 4px;
}
.nav-icon { font-size: 18px; color: var(--text-muted); }
.nav-item:hover { background: var(--bg-hover); }
.nav-item.active { background: var(--bg-active); color: var(--primary); font-weight: 600; }
.nav-item.active .nav-icon { color: inherit; }
.collapsed:not(.mobile-open) :is(.brand-header,.nav-item) { justify-content: center; padding: 0; }
.shell-main { margin-left: var(--rail); }
.shell-topbar, .topbar-left, .topbar-context, .selector-wrap, .topbar-actions, .ver-option-row {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 12px;
}
.shell-topbar {
  justify-content: space-between;
  min-height: var(--header-height);
  padding-inline: var(--pad);
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
}
.shell-content { padding: 20px var(--pad) 32px; outline: none; }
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
.collapse-btn, .mobile-menu-btn, .version-help { width: 32px; height: 34px; }
.collapse-btn, .mobile-menu-btn { margin-left: -6px; }
.shell-topbar .mobile-menu-btn, .mobile-brand { display: none; }
.topbar-context { gap: 10px; }
.topbar-context::before { content: ''; height: 18px; border-left: 1px solid var(--border); margin-right: 4px; }
.selector-wrap { gap: 6px; }
.project-select { width: clamp(180px,16vw,256px); }
.version-select { width: clamp(194px,14vw,234px); }
.selector-wrap :deep(.el-select__wrapper), .new-version {
  min-height: 34px;
  height: 34px;
  border-radius: var(--radius-sm);
  border: 0;
  box-shadow: inset 0 0 0 1px var(--border);
  font-size: 13px;
  font-weight: 500;
}
.selector-wrap :deep(.el-select__wrapper:hover), .new-version:hover { box-shadow: inset 0 0 0 1px var(--border-strong); }
.selector-wrap :deep(.el-select__wrapper.is-focused) { box-shadow: inset 0 0 0 1px var(--primary); }
.selector-wrap :deep(.el-select__prefix) { color: var(--primary-hover); }
.new-version { width: 34px; flex: none; font-size: 16px; padding: 0; }
.version-help-text { max-width: min(340px,80vw); line-height: 1.8; }
.selector-label { display: flex; }
.ver-option-row { justify-content: space-between; }
.topbar-actions { gap: 14px; }
.shell-topbar .topbar-cmd-btn {
  height: 34px;
  padding: 0 8px 0 11px;
  background: var(--bg-subtle);
  gap: 8px;
  font-size: 13px;
}
.topbar-cmd-btn kbd {
  margin-left: 16px;
  padding: 1px 5px;
  font: inherit; font-size: 12px; line-height: 18px;
  background: var(--bg-surface);
  box-shadow: inset 0 0 0 1px var(--border);
  border-radius: 5px;
}
.topbar-actions > :deep(.el-dropdown) { border-left: 1px solid var(--border); padding-left: 16px; }
.user-avatar { width: 32px; height: 32px; border-radius: 50%; }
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

@media (max-width: 1120px) {
  .topbar-cmd-btn span, .topbar-cmd-btn kbd { display: none; }
  .shell-topbar .topbar-cmd-btn { width: 34px; background: transparent; padding: 0; }
}
@media (max-width: 959px) {
  .shell-root { --pad: 14px; --header-height: 54px; }
  .shell-main { margin: 0; }
  .shell-content { padding-top: 16px; }
  .shell-topbar .mobile-menu-btn { display: inline-flex; }
  .mobile-backdrop { position: fixed; inset: 0; z-index: 39; background: rgb(6 46 35 / 30%); }
  .shell-sidebar { display: none; width: 224px; }
  .shell-sidebar.mobile-open { display: flex; }
  .shell-topbar .collapse-btn { display: none; }
  .topbar-actions { gap: 8px; }
}
@media (max-width: 720px) {
  .shell-topbar { display: grid; grid-template-columns: auto 1fr auto; gap: 6px; padding-block: 9px 12px; }
  .topbar-left { display: contents; }
  .mobile-brand { display: block; font-weight: 650; font-size: 15px; }
  .topbar-context { grid-row: 2; grid-column: 1 / -1; gap: 6px; margin-top: 3px; }
  .topbar-context::before, .selector-wrap :deep(.el-select__prefix) { display: none; }
  .selector-wrap { flex: 1; gap: 4px; }
  .selector-wrap:last-child { flex: 1.45; }
  .selector-wrap :deep(.el-select) { width: 100%; min-width: 0; }
  .selector-wrap :deep(.el-select__wrapper) { padding-inline: 8px; gap: 3px; }
  .version-help { width: 24px; }
  .topbar-actions > :deep(.el-dropdown) { padding-left: 10px; }
}
</style>

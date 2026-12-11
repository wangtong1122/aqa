<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  Bell,
  Box,
  Compass,
  Cpu,
  DataAnalysis,
  Document,
  Files,
  FolderOpened,
  List,
  Notebook,
  Plus,
  RefreshRight,
  Search,
  SwitchButton,
  TrendCharts,
  User,
  WarningFilled,
} from '@element-plus/icons-vue'
import { projectsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import TaskDrawer from './TaskDrawer.vue'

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

const navGroups: NavGroup[] = [
  {
    title: '全局总览',
    items: [{ path: '/cockpit', label: '质量驾驶舱', icon: DataAnalysis, keywords: '驾驶舱 门禁 雷达 指标 总览' }],
  },
  {
    title: '项目与规则',
    items: [
      { path: '/projects', label: '项目管理', icon: FolderOpened, keywords: '项目 多端 仓库 认证 账号 数据库 版本' },
      { path: '/rules', label: '业务规则与知识库', icon: Notebook, keywords: '业务规则 知识库 冷启动 导入 W0' },
    ],
  },
  {
    title: '测试资产与执行',
    items: [
      { path: '/requirements', label: '需求文档', icon: Document, keywords: '需求 原型 导入 解析' },
      { path: '/test-cases', label: '测试用例', icon: List, keywords: '用例 生成 评审 锁定 脚本 执行 W1 W1.5 W2 W3' },
      { path: '/regression', label: '回归测试用例', icon: RefreshRight, keywords: '回归 P0 P1 继承 接口自动化' },
      { path: '/exploration', label: 'AI 自主探索', icon: Compass, keywords: '探索 自主 逛页面 截图 章程 W4' },
    ],
  },
  {
    title: '缺陷与质量',
    items: [
      { path: '/defects', label: '缺陷中心', icon: WarningFilled, keywords: '缺陷 Bug 致命 严重 误报 根因' },
      { path: '/evolution', label: '质量进化中心', icon: TrendCharts, keywords: '进化 模式 错题 门禁 决策 趋势' },
      { path: '/reports', label: '测试报告', icon: Files, keywords: '报告 模板 导出 HTML Markdown' },
    ],
  },
  {
    title: '系统配置',
    items: [{ path: '/models', label: '模型与技能配置', icon: Cpu, keywords: '模型 路由 Proxy Token 用量' }],
  },
]

const allNavItems = navGroups.flatMap((g) => g.items.map((item) => ({ ...item, group: g.title })))

// ---- 快速新建版本弹窗
const versionDialogOpen = ref(false)
const creatingVersion = ref(false)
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
  versionDialogOpen.value = true
}

async function submitCreateVersion() {
  if (!versionForm.name.trim()) {
    ElMessage.warning('请输入版本名称，例如 v1.1.0')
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
    ElMessage.error(err instanceof Error ? err.message : '创建版本失败')
  } finally {
    creatingVersion.value = false
  }
}

// ---- 全局快捷跳转面板 (Cmd/Ctrl + K)
const cmdOpen = ref(false)
const cmdKeyword = ref('')
const filteredCommands = computed(() => {
  const kw = cmdKeyword.value.trim().toLowerCase()
  if (!kw) return allNavItems
  return allNavItems.filter(
    (item) => item.label.toLowerCase().includes(kw) || item.keywords.toLowerCase().includes(kw) || item.group.toLowerCase().includes(kw)
  )
})

function handleKeydown(e: KeyboardEvent) {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    cmdKeyword.value = ''
    cmdOpen.value = !cmdOpen.value
  }
}

function jumpTo(path: string) {
  cmdOpen.value = false
  void router.push(path)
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
  if (r === 'qa') return '质量工程师'
  return '只读成员'
})

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <div class="shell-root">
    <!-- 左侧固定导航栏 -->
    <aside class="shell-sidebar">
      <div class="brand-header" @click="router.push('/cockpit')">
        <div class="brand-mark">
          <el-icon :size="18"><Box /></el-icon>
        </div>
        <div class="brand-info">
          <div class="brand-name">AQA 智测平台</div>
          <div class="brand-sub">AI 驱动质量保障 v2</div>
        </div>
      </div>

      <nav class="sidebar-nav" aria-label="主导航">
        <div v-for="group in navGroups" :key="group.title" class="nav-group">
          <div class="nav-group-title">{{ group.title }}</div>
          <router-link
            v-for="item in group.items"
            :key="item.path"
            :to="item.path"
            class="nav-item"
            :class="{ active: route.path === item.path }"
          >
            <el-icon class="nav-icon"><component :is="item.icon" /></el-icon>
            <span>{{ item.label }}</span>
          </router-link>
        </div>
      </nav>

      <div class="sidebar-footer">
        <button type="button" class="cmd-trigger" @click="cmdOpen = true">
          <el-icon><Search /></el-icon>
          <span>快速跳转页面</span>
          <kbd class="kbd-chip">Cmd/Ctrl+K</kbd>
        </button>
      </div>
    </aside>

    <!-- 右侧主工作区 -->
    <div class="shell-main">
      <header class="shell-topbar">
        <div class="topbar-context">
          <div class="selector-wrap">
            <span class="selector-label">项目</span>
            <el-select
              :model-value="store.activeProjectId"
              placeholder="选择项目"
              style="width: 220px"
              filterable
              :loading="store.loadingContext"
              @update:model-value="onProjectChange"
            >
              <el-option v-for="p in store.projects" :key="p.id" :label="`${p.name} (${p.code})`" :value="p.id" />
            </el-select>
          </div>

          <div class="selector-wrap">
            <span class="selector-label">版本</span>
            <el-select
              :model-value="store.activeVersionId"
              placeholder="选择版本"
              style="width: 156px"
              :disabled="!store.activeProjectId"
              @update:model-value="onVersionChange"
            >
              <el-option v-for="v in store.versions" :key="v.id" :label="v.name" :value="v.id" />
            </el-select>
            <el-tooltip content="在当前项目下快速新建版本" placement="bottom">
              <el-button size="small" :icon="Plus" @click="openCreateVersion">新建版本</el-button>
            </el-tooltip>
          </div>
        </div>

        <div class="topbar-actions">
          <el-badge :value="store.runningTaskCount" :hidden="store.runningTaskCount === 0" type="primary">
            <el-button size="small" :icon="Bell" @click="store.openTaskList()">
              AI 任务流
            </el-button>
          </el-badge>

          <el-dropdown trigger="click">
            <button type="button" class="user-menu-btn">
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

      <main class="shell-content">
        <router-view />
      </main>
    </div>

    <!-- AI 实时任务流抽屉 -->
    <TaskDrawer />

    <!-- 快速新建版本对话框 -->
    <el-dialog v-model="versionDialogOpen" title="新建项目版本" width="440px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="版本名称" required>
          <el-input v-model="versionForm.name" placeholder="例如 v1.1.0 或 2026Q4-Sprint1" />
        </el-form-item>
        <el-form-item label="版本状态">
          <el-select v-model="versionForm.status" style="width: 100%">
            <el-option label="进行中 (active)" value="active" />
            <el-option label="已发布 (released)" value="released" />
            <el-option label="已归档 (archived)" value="archived" />
          </el-select>
        </el-form-item>
        <el-form-item label="版本说明">
          <el-input v-model="versionForm.description" type="textarea" :rows="3" placeholder="简述本版本迭代目标与核心范围" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="versionDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="creatingVersion" @click="submitCreateVersion">创建并切换</el-button>
      </template>
    </el-dialog>

    <!-- Cmd/Ctrl + K 快速跳转面板 -->
    <el-dialog v-model="cmdOpen" title="快速跳转模块" width="480px" destroy-on-close>
      <el-input v-model="cmdKeyword" :prefix-icon="Search" placeholder="输入模块名称或关键词（如 回归、评审、门禁）" clearable autofocus />
      <div class="cmd-list">
        <button v-for="item in filteredCommands" :key="item.path" type="button" class="cmd-item" @click="jumpTo(item.path)">
          <span class="cmd-item-left">
            <el-icon><component :is="item.icon" /></el-icon>
            <span>{{ item.label }}</span>
          </span>
          <span class="cmd-group">{{ item.group }}</span>
        </button>
        <div v-if="!filteredCommands.length" class="cmd-empty">未匹配到对应模块</div>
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

.shell-sidebar {
  width: 232px;
  flex-shrink: 0;
  background: var(--bg-surface);
  border-right: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  position: sticky;
  top: 0;
  height: 100vh;
}

.brand-header {
  height: 56px;
  padding: 0 16px;
  display: flex;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid var(--border-subtle);
  cursor: pointer;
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
}

.brand-sub {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.25;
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
  transition: background-color 0.14s, color 0.14s;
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
  font-size: 15px;
  flex-shrink: 0;
}

.sidebar-footer {
  padding: 10px 12px;
  border-top: 1px solid var(--border-subtle);
}

.cmd-trigger {
  width: 100%;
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
}

.cmd-trigger:hover {
  border-color: var(--border-strong);
  color: var(--text-strong);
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
}

.shell-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.shell-topbar {
  height: 56px;
  padding: 0 22px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  position: sticky;
  top: 0;
  z-index: 20;
}

.topbar-context {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}

.selector-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.selector-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
}

.topbar-actions {
  display: flex;
  align-items: center;
  gap: 12px;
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
}

.cmd-item:hover {
  background: var(--primary-soft);
  color: var(--primary);
}

.cmd-item-left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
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
</style>

<script setup lang="ts">
/**
 * @fileoverview 控制台持久化应用外壳组件 (Sidebar + Topbar + RouterView)
 * Persistent Application Shell Component (`AppShell`).
 *
 * 承担全局导航与公共上下文管理：
 * 1. 左侧深色分组导航栏（支持折叠/展开，覆盖 12 大业务模块）；
 * 2. 顶部面包屑、当前激活被测项目下拉选择器、平台健康心跳指示灯（每 30 秒轮询 `/api/v1/health`）；
 * 3. 快捷「发起自主测试」入口按钮与主内容滚动视口。
 */

import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import {
  Cpu,
  DataAnalysis,
  DocumentChecked,
  Expand,
  Files,
  Fold,
  FolderOpened,
  Lock,
  MapLocation,
  Monitor,
  Odometer,
  PieChart,
  Refresh,
  Setting,
  TrendCharts,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { Component } from 'vue';
import { useProjectStore } from '@/stores/project';

/** 侧边导航单项配置契约 */
interface NavItem {
  /** 路由绝对路径 */
  path: string;
  /** 侧边栏中文名称 */
  label: string;
  /** Element Plus 矢量图标组件 */
  icon: Component;
  /** 所属业务域分组名称 */
  group: string;
}

/** 12 大功能模块按 4 大业务域组织的侧边导航树 */
const navGroups: Array<{ title: string; items: NavItem[] }> = [
  {
    title: '全局总览',
    items: [
      { path: '/cockpit', label: '质量驾驶舱', icon: Odometer, group: '全局总览' },
      { path: '/projects', label: '项目管理', icon: FolderOpened, group: '全局总览' },
      { path: '/model-config', label: '模型配置中心', icon: Setting, group: '全局总览' },
    ],
  },
  {
    title: '认知与建模',
    items: [
      { path: '/business-map', label: '业务地图', icon: MapLocation, group: '认知与建模' },
      { path: '/business-rules', label: '业务规则中心', icon: DocumentChecked, group: '认知与建模' },
    ],
  },
  {
    title: '资产与执行',
    items: [
      { path: '/test-assets', label: '测试资产中心', icon: Files, group: '资产与执行' },
      { path: '/autonomous-testing', label: '自主测试中心', icon: Cpu, group: '资产与执行' },
      { path: '/executions', label: '实时执行中心', icon: Monitor, group: '资产与执行' },
    ],
  },
  {
    title: '质量与进化',
    items: [
      { path: '/defects', label: '缺陷中心', icon: WarningFilled, group: '质量与进化' },
      { path: '/coverage', label: '覆盖分析中心', icon: PieChart, group: '质量与进化' },
      { path: '/evolution', label: '质量进化中心', icon: TrendCharts, group: '质量与进化' },
      { path: '/security-compliance', label: '安全与合规中心', icon: Lock, group: '质量与进化' },
    ],
  },
];

// -----------------------------------------------------------------------------
// 1. Reactive State & Health Polling Timer (侧边栏状态与健康检查定时器)
// -----------------------------------------------------------------------------

const route = useRoute();
const router = useRouter();
const projectStore = useProjectStore();

/** 侧边栏折叠状态（true 时仅展示图标，宽度收缩至 68px） */
const collapsed = ref(false);
/** 定时轮询后端健康接口的浏览器定时器句柄 */
let healthTimer: number | null = null;

// -----------------------------------------------------------------------------
// 2. Computed Breadcrumb & Health Pill State (面包屑与服务在线状态)
// -----------------------------------------------------------------------------

/** 当前页面中文标题（来自路由 meta） */
const currentTitle = computed(() => {
  return typeof route.meta.title === 'string' ? route.meta.title : '质量驾驶舱';
});

/** 当前页面所属业务域分组名 */
const currentGroup = computed(() => {
  return typeof route.meta.group === 'string' ? route.meta.group : 'AQA 控制台';
});

/** 顶部平台健康状态胶囊样式类 */
const healthStatusClass = computed(() => {
  if (projectStore.healthError) return 'aqa-pill--danger';
  if (projectStore.health?.status === 'ok') return 'aqa-pill--success';
  return 'aqa-pill--neutral';
});

/** 顶部平台健康状态文案（展示 PG 与 Redis 连接就绪度） */
const healthStatusLabel = computed(() => {
  if (projectStore.healthError) return 'API 未连接';
  if (projectStore.health?.status === 'ok') {
    const db = projectStore.health.db === 'up' ? 'PG' : 'PG?';
    const redis = projectStore.health.redis === 'up' ? 'Redis' : 'Redis?';
    return `平台在线 · ${db} / ${redis}`;
  }
  return '检测服务中...';
});

// -----------------------------------------------------------------------------
// 3. Global Actions & Lifecycle Hooks (项目切换、全局刷新与卸载清理)
// -----------------------------------------------------------------------------

/** 切换顶部激活项目并同步持久化至 Pinia / localStorage */
function handleProjectChange(projectId: string) {
  projectStore.setCurrentProjectId(projectId);
}

/** 并行刷新项目列表与平台健康状态 */
async function refreshGlobalState() {
  await Promise.all([projectStore.fetchProjects(), projectStore.fetchHealth()]);
}

onMounted(() => {
  void refreshGlobalState();
  // 每 30 秒后台探测一次平台 API / PG / Redis 存活状态
  healthTimer = window.setInterval(() => {
    void projectStore.fetchHealth();
  }, 30000);
});

onBeforeUnmount(() => {
  if (healthTimer !== null) {
    window.clearInterval(healthTimer);
    healthTimer = null;
  }
});
</script>

<template>
  <div class="shell-root" :class="{ 'is-collapsed': collapsed }">
    <!-- 左侧持久化深色分组侧边导航栏（12 大模块，支持收起为 68px 图标列） -->
    <aside class="shell-sidebar">
      <!-- 顶部品牌标识区：点击一键回到质量驾驶舱首页 -->
      <div class="sidebar-brand" @click="router.push('/cockpit')">
        <div class="brand-mark">
          <el-icon :size="20"><DataAnalysis /></el-icon>
        </div>
        <div v-if="!collapsed" class="brand-copy">
          <span class="brand-title">AQA Platform</span>
          <span class="brand-sub">自主质量测试中枢</span>
        </div>
      </div>

      <!-- 4 大业务域分组菜单（全局总览 / 认知与建模 / 资产与执行 / 质量与进化） -->
      <nav class="sidebar-nav" aria-label="控制台主导航">
        <div v-for="group in navGroups" :key="group.title" class="nav-group">
          <div v-if="!collapsed" class="nav-group-label">{{ group.title }}</div>
          <router-link
            v-for="item in group.items"
            :key="item.path"
            :to="item.path"
            class="nav-item"
            :class="{ 'is-active': route.path === item.path }"
            :title="collapsed ? item.label : undefined"
          >
            <el-icon class="nav-icon" :size="17">
              <component :is="item.icon" />
            </el-icon>
            <span v-if="!collapsed" class="nav-label">{{ item.label }}</span>
          </router-link>
        </div>
      </nav>

      <!-- 底部侧栏展开/收起切换按钮 -->
      <div class="sidebar-footer">
        <button
          type="button"
          class="collapse-btn"
          :title="collapsed ? '展开导航栏' : '收起导航栏'"
          @click="collapsed = !collapsed"
        >
          <el-icon :size="16">
            <Expand v-if="collapsed" />
            <Fold v-else />
          </el-icon>
          <span v-if="!collapsed">收起侧边栏</span>
        </button>
      </div>
    </aside>

    <!-- 右侧主内容外壳：固定 58px 顶栏 + 独立滚动子路由视口 -->
    <div class="shell-main">
      <!-- 顶部全局工具栏：面包屑、项目上下文切换、健康心跳与快捷发起入口 -->
      <header class="shell-header">
        <!-- 当前路由所属业务域与页面标题面包屑 -->
        <div class="header-left">
          <span class="crumb-group">{{ currentGroup }}</span>
          <span class="crumb-sep">/</span>
          <span class="crumb-current">{{ currentTitle }}</span>
        </div>

        <!-- 全局被测项目选择器、手动刷新、服务健康状态胶囊与自主测试快捷按钮 -->
        <div class="header-right">
          <div class="project-selector">
            <span class="selector-label">当前项目</span>
            <el-select
              :model-value="projectStore.currentProjectId"
              placeholder="选择被测项目"
              style="width: 240px"
              filterable
              :loading="projectStore.loading"
              @update:model-value="handleProjectChange"
            >
              <el-option
                v-for="proj in projectStore.projects"
                :key="proj.id"
                :label="proj.name"
                :value="proj.id"
              >
                <div class="project-option">
                  <span class="project-option-name">{{ proj.name }}</span>
                  <span class="project-option-slug mono-text">{{ proj.slug }}</span>
                </div>
              </el-option>
            </el-select>
          </div>

          <!-- 手动立即刷新项目清单与后端 PG/Redis 健康状态 -->
          <el-tooltip content="刷新项目与健康状态" placement="bottom">
            <el-button :icon="Refresh" circle size="default" @click="refreshGlobalState" />
          </el-tooltip>

          <!-- 后端 API / PostgreSQL / Redis 在线心跳指示胶囊 -->
          <span class="aqa-pill" :class="healthStatusClass">
            <span class="health-dot" />
            {{ healthStatusLabel }}
          </span>

          <!-- 全局快捷入口：直达自主测试中心 -->
          <el-button
            type="primary"
            :icon="Cpu"
            @click="router.push('/autonomous-testing')"
          >
            发起自主测试
          </el-button>
        </div>
      </header>

      <!-- 主路由视图独立滚动容器 -->
      <main class="shell-content">
        <router-view />
      </main>
    </div>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 外壳整体 Flex 布局与左侧深色侧边栏                                         */
/* -------------------------------------------------------------------------- */

/* 全屏固定视口布局，内部主内容区独立滚动 */
.shell-root {
  display: flex;
  width: 100%;
  height: 100vh;
  overflow: hidden;
  background: var(--aqa-bg-canvas);
}

/* 左侧 236px 深色导航侧栏 */
.shell-sidebar {
  width: 236px;
  flex-shrink: 0;
  background: var(--aqa-bg-sidebar);
  color: var(--aqa-ink-sidebar);
  display: flex;
  flex-direction: column;
  transition: width 0.2s ease;
  border-right: 1px solid #1e293b;
}

/* 折叠态侧栏宽度收缩为 68px 图标列 */
.shell-root.is-collapsed .shell-sidebar {
  width: 68px;
}

/* 顶部品牌标识区 */
.sidebar-brand {
  height: 58px;
  padding: 0 16px;
  display: flex;
  align-items: center;
  gap: 12px;
  border-bottom: 1px solid #1e293b;
  cursor: pointer;
  flex-shrink: 0;
}

.brand-mark {
  width: 34px;
  height: 34px;
  border-radius: 8px;
  background: linear-gradient(135deg, #2563eb, #1d4ed8);
  color: #ffffff;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.brand-copy {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.brand-title {
  font-size: 14px;
  font-weight: 700;
  color: #f8fafc;
  letter-spacing: 0.01em;
  line-height: 1.2;
}

.brand-sub {
  font-size: 12px;
  color: var(--aqa-ink-sidebar-muted);
  white-space: nowrap;
}

/* 侧栏分组菜单滚动区 */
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
  gap: 3px;
}

.nav-group-label {
  padding: 4px 10px;
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-sidebar-muted);
  letter-spacing: 0.03em;
}

/* 单条导航链接样式 */
.nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 8px;
  color: var(--aqa-ink-sidebar);
  text-decoration: none;
  font-size: 13px;
  font-weight: 500;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.shell-root.is-collapsed .nav-item {
  justify-content: center;
  padding: 10px;
}

.nav-item:hover {
  background: var(--aqa-bg-sidebar-hover);
  color: #ffffff;
}

/* 当前激活路由高亮态 */
.nav-item.is-active {
  background: var(--aqa-bg-sidebar-active);
  color: #ffffff;
}

.nav-icon {
  flex-shrink: 0;
}

.nav-label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 侧栏底部折叠开关区域 */
.sidebar-footer {
  padding: 10px;
  border-top: 1px solid #1e293b;
}

.collapse-btn {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  height: 36px;
  border: 1px solid #334155;
  border-radius: 8px;
  background: transparent;
  color: var(--aqa-ink-sidebar);
  font-size: 12px;
  cursor: pointer;
  transition: background-color 0.15s ease;
}

.collapse-btn:hover {
  background: var(--aqa-bg-sidebar-hover);
  color: #ffffff;
}

/* -------------------------------------------------------------------------- */
/* 2. 右侧主内容区顶部工具栏与滚动视口                                           */
/* -------------------------------------------------------------------------- */

/* 右侧主区域纵向弹性容器 */
.shell-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* 58px 顶部全局上下文工具栏 */
.shell-header {
  height: 58px;
  flex-shrink: 0;
  background: var(--aqa-bg-surface);
  border-bottom: 1px solid var(--aqa-border);
  padding: 0 22px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

/* 左侧分组与当前视图面包屑 */
.header-left {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  white-space: nowrap;
}

.crumb-group {
  color: var(--aqa-ink-muted);
}

.crumb-sep {
  color: var(--aqa-border-strong);
}

.crumb-current {
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* 右侧项目选择器、健康指示与快捷操作组 */
.header-right {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: nowrap;
}

.project-selector {
  display: flex;
  align-items: center;
  gap: 8px;
}

.selector-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
  white-space: nowrap;
}

.project-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.project-option-name {
  font-weight: 500;
  color: var(--aqa-ink-primary);
}

.project-option-slug {
  color: var(--aqa-ink-muted);
}

/* 健康状态圆点指示器 */
.health-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}

/* 子路由页面主滚动内容区 */
.shell-content {
  flex: 1;
  overflow-y: auto;
  padding: 20px 24px 28px;
}
</style>

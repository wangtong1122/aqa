/**
 * @fileoverview AQA 控制台 12 大功能模块路由表配置
 * Vue Router 4 Route Registry for the 12-Module AQA Management Console.
 *
 * 按四大业务域组织路由分组，采用按需动态导入 (`import()`) 实现路由级代码分割，
 * 并在 `afterEach` 守卫中自动同步浏览器标签页标题。
 */

import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';

/**
 * 12 大核心功能模块路由定义：
 * - 总览：质量驾驶舱 (`/cockpit`)、项目管理 (`/projects`)、模型配置中心 (`/model-config`)
 * - 认知与建模：业务地图 (`/business-map`)、业务规则中心 (`/business-rules`)
 * - 资产与执行：测试资产中心 (`/test-assets`)、自主测试中心 (`/autonomous-testing`)、实时执行中心 (`/executions`)
 * - 质量与进化：缺陷中心 (`/defects`)、覆盖分析中心 (`/coverage`)、质量进化中心 (`/evolution`)、安全与合规中心 (`/security-compliance`)
 */
export const routes: RouteRecordRaw[] = [
  {
    path: '/',
    redirect: '/cockpit',
  },
  {
    path: '/cockpit',
    name: 'cockpit',
    component: () => import('@/views/CockpitView.vue'),
    meta: { title: '质量驾驶舱', group: '总览' },
  },
  {
    path: '/projects',
    name: 'projects',
    component: () => import('@/views/ProjectsView.vue'),
    meta: { title: '项目管理', group: '总览' },
  },
  {
    path: '/model-config',
    name: 'model-config',
    component: () => import('@/views/ModelConfigView.vue'),
    meta: { title: '模型配置中心', group: '总览' },
  },
  {
    path: '/business-map',
    name: 'business-map',
    component: () => import('@/views/BusinessMapView.vue'),
    meta: { title: '业务地图', group: '认知与建模' },
  },
  {
    path: '/business-rules',
    name: 'business-rules',
    component: () => import('@/views/BusinessRulesView.vue'),
    meta: { title: '业务规则中心', group: '认知与建模' },
  },
  {
    path: '/test-assets',
    name: 'test-assets',
    component: () => import('@/views/TestAssetsView.vue'),
    meta: { title: '测试资产中心', group: '资产与执行' },
  },
  {
    path: '/autonomous-testing',
    name: 'autonomous-testing',
    component: () => import('@/views/AutonomousTestingView.vue'),
    meta: { title: '自主测试中心', group: '资产与执行' },
  },
  {
    path: '/executions',
    name: 'executions',
    component: () => import('@/views/ExecutionsView.vue'),
    meta: { title: '实时执行中心', group: '资产与执行' },
  },
  {
    path: '/defects',
    name: 'defects',
    component: () => import('@/views/DefectsView.vue'),
    meta: { title: '缺陷中心', group: '质量与进化' },
  },
  {
    path: '/coverage',
    name: 'coverage',
    component: () => import('@/views/CoverageView.vue'),
    meta: { title: '覆盖分析中心', group: '质量与进化' },
  },
  {
    path: '/evolution',
    name: 'evolution',
    component: () => import('@/views/EvolutionView.vue'),
    meta: { title: '质量进化中心', group: '质量与进化' },
  },
  {
    path: '/security-compliance',
    name: 'security-compliance',
    component: () => import('@/views/SecurityComplianceView.vue'),
    meta: { title: '安全与合规中心', group: '质量与进化' },
  },
  {
    // 兜底重定向至质量驾驶舱，防止未匹配路径出现空白页
    path: '/:pathMatch(.*)*',
    redirect: '/cockpit',
  },
];

/** HTML5 History 模式路由实例 */
export const router = createRouter({
  history: createWebHistory(),
  routes,
});

// 路由切换完成后更新页面标题（便于多标签排查）
router.afterEach((to) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : '管理控制台';
  document.title = `${title} · AQA 自主质量测试平台`;
});

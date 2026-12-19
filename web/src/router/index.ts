import { createRouter, createWebHistory } from 'vue-router'
import { useAppStore } from '@/stores/app'
import AppShell from '@/components/AppShell.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: () => import('@/views/LoginView.vue'),
      meta: { public: true, title: '登录' },
    },
    {
      path: '/',
      component: AppShell,
      redirect: '/cockpit',
      children: [
        {
          path: 'cockpit',
          name: 'cockpit',
          component: () => import('@/views/CockpitView.vue'),
          meta: { title: '质量驾驶舱' },
        },
        {
          path: 'projects',
          name: 'projects',
          component: () => import('@/views/ProjectsView.vue'),
          meta: { title: '项目管理' },
        },
        {
          path: 'rules',
          name: 'rules',
          component: () => import('@/views/RulesKnowledgeView.vue'),
          meta: { title: '业务规则与知识库' },
        },
        {
          path: 'requirements',
          name: 'requirements',
          component: () => import('@/views/RequirementsView.vue'),
          meta: { title: '需求文档' },
        },
        {
          path: 'test-cases',
          name: 'test-cases',
          component: () => import('@/views/TestCasesView.vue'),
          meta: { title: '测试用例' },
        },
        {
          path: 'regression',
          name: 'regression',
          component: () => import('@/views/RegressionView.vue'),
          meta: { title: '核心回归测试' },
        },
        {
          path: 'exploration',
          name: 'exploration',
          component: () => import('@/views/ExplorationView.vue'),
          meta: { title: 'AI 自主探索' },
        },
        {
          path: 'tasks',
          name: 'tasks',
          component: () => import('@/views/TasksView.vue'),
          meta: { title: '任务管理' },
        },
        {
          path: 'defects',
          name: 'defects',
          component: () => import('@/views/DefectsView.vue'),
          meta: { title: '缺陷中心' },
        },
        {
          path: 'evolution',
          name: 'evolution',
          component: () => import('@/views/EvolutionView.vue'),
          meta: { title: '历史避坑与复盘' },
        },
        {
          path: 'reports',
          name: 'reports',
          component: () => import('@/views/ReportsView.vue'),
          meta: { title: '版本测试报告' },
        },
        {
          path: 'models',
          name: 'models',
          component: () => import('@/views/ModelsView.vue'),
          meta: { title: 'AI 模型与系统设置' },
        },
      ],
    },
    {
      path: '/:pathMatch(.*)*',
      redirect: '/cockpit',
    },
  ],
})

let projectsBootstrapped = false

router.beforeEach(async (to) => {
  const store = useAppStore()
  if (!store.authReady) {
    await store.initAuth()
  }

  if (to.meta.title) {
    document.title = `${String(to.meta.title)} · AQA 智能质量保障平台`
  }

  if (to.meta.public) {
    if (store.isAuthenticated) {
      return { path: '/cockpit' }
    }
    return true
  }

  if (!store.isAuthenticated) {
    projectsBootstrapped = false
    return { path: '/login', query: { redirect: to.fullPath } }
  }

  if (!projectsBootstrapped || !store.projects.length) {
    projectsBootstrapped = true
    try {
      await store.loadProjects()
    } catch {
      // 忽略首次加载异常，由页面提示
    }
  }
  return true
})

export default router

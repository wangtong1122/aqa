/**
 * @fileoverview 全局被测项目切换与平台服务健康状态 Pinia Store
 * Global Project Selection & Platform Health Pinia Store (`useProjectStore`).
 *
 * 负责维护：
 * 1. 已接入的被测项目清单及持久化选中状态（`localStorage`）；
 * 2. 顶部导航栏展示的后端 API / PostgreSQL / Redis 在线健康度；
 * 3. 全局视图联动刷新所需的响应式 `currentProjectId` 与 `currentProject`。
 */

import { computed, ref } from 'vue';
import { defineStore } from 'pinia';
import { api } from '@/api/client';
import type { HealthData, ProjectItem } from '@/types/domain';

/** 本地存储当前选中项目 ID 的持久化键名 */
const STORAGE_KEY = 'aqa.console.currentProjectId';

/**
 * 项目与健康状态全局 Store。
 * Manages active target project selection and platform API health polling state.
 */
export const useProjectStore = defineStore('project', () => {
  // ---------------------------------------------------------------------------
  // Reactive State (响应式状态)
  // ---------------------------------------------------------------------------

  /** 已接入项目列表 */
  const projects = ref<ProjectItem[]>([]);
  /** 当前激活项目 ID（刷新页面后自动恢复） */
  const currentProjectId = ref<string>(localStorage.getItem(STORAGE_KEY) || '');
  /** 项目列表加载中状态 */
  const loading = ref(false);
  /** 项目列表最近一次加载错误 */
  const error = ref<string | null>(null);
  /** 后端平台健康快照（API / PG / Redis） */
  const health = ref<HealthData | null>(null);
  /** 健康接口是否处于失联状态 */
  const healthError = ref(false);

  // ---------------------------------------------------------------------------
  // Computed Getters (派生计算属性)
  // ---------------------------------------------------------------------------

  /**
   * 当前激活项目完整对象；若存储的 ID 已失效则自动回退到列表首项。
   * Returns the active project object, falling back to the first project if stale.
   */
  const currentProject = computed<ProjectItem | null>(() => {
    if (!projects.value.length) return null;
    return (
      projects.value.find((p) => p.id === currentProjectId.value) ??
      projects.value[0] ??
      null
    );
  });

  // ---------------------------------------------------------------------------
  // Actions (业务动作)
  // ---------------------------------------------------------------------------

  /**
   * 切换当前选中项目并同步至 `localStorage`。
   * Sets the active project ID and persists it to browser `localStorage`.
   */
  function setCurrentProjectId(id: string) {
    currentProjectId.value = id;
    if (id) {
      localStorage.setItem(STORAGE_KEY, id);
    } else {
      localStorage.removeItem(STORAGE_KEY);
    }
  }

  /**
   * 拉取全部接入项目；支持指定优先切换的目标项目 ID（如新建项目后立即激活）。
   * Fetches all onboarded projects and reconciles active selection with optional `preferredId`.
   */
  async function fetchProjects(preferredId?: string) {
    loading.value = true;
    error.value = null;
    try {
      const list = await api.listProjects();
      projects.value = list;
      if (preferredId && list.some((p) => p.id === preferredId)) {
        setCurrentProjectId(preferredId);
      } else if (!currentProjectId.value || !list.some((p) => p.id === currentProjectId.value)) {
        setCurrentProjectId(list[0]?.id ?? '');
      }
    } catch (err: unknown) {
      error.value = err instanceof Error ? err.message : '加载项目列表失败';
    } finally {
      loading.value = false;
    }
  }

  /**
   * 探测平台 API、PostgreSQL 与 Redis 健康状态。
   * Probes `/api/v1/health` and updates global connectivity badges.
   */
  async function fetchHealth() {
    try {
      health.value = await api.getHealth();
      healthError.value = false;
    } catch {
      health.value = null;
      healthError.value = true;
    }
  }

  return {
    projects,
    currentProjectId,
    currentProject,
    loading,
    error,
    health,
    healthError,
    setCurrentProjectId,
    fetchProjects,
    fetchHealth,
  };
});

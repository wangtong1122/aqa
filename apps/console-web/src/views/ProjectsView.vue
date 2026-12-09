<script setup lang="ts">
/**
 * @fileoverview 项目接入与环境治理视图 (Module 2: Project Onboarding & Target Profile Management)
 * Project Onboarding, Target Profile Editor, Repository & Read-Only DB Oracle Management View.
 *
 * 负责统一纳管所有被测业务系统：
 * 1. 支持卡片/表格双视图浏览项目规模、仓库数、认证角色数与只读数据库 Oracle；
 * 2. 支持结构化表单与原始 Target Profile YAML 两种方式创建新接入项目；
 * 3. 支持在线触发全量代码扫描与业务知识图谱建模 (`POST /api/v1/projects/:id/analyze`)；
 * 4. 侧边配置详情抽屉展示仓库、环境、多角色认证策略与只读 DB 安全锁状态。
 */

import { computed, onMounted, reactive, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { parse as parseYaml } from 'yaml';
import {
  Check,
  Connection,
  FolderOpened,
  Grid,
  Key,
  List,
  Lock,
  Plus,
  Refresh,
  Search,
  Setting,
} from '@element-plus/icons-vue';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import type { ProjectItem } from '@/types/domain';
import { formatDateTime } from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Parsed Target Profile View Models (Target Profile 解析展示类型)
// -----------------------------------------------------------------------------

/** 从 Target Profile 提取的测试角色与认证方式 */
interface ParsedActor {
  id: string;
  name: string;
  role: string;
  tenantId?: string;
  authType: string;
}

/** 从 Target Profile 提取的只读数据库 Oracle 连接元数据 */
interface ParsedDbOracle {
  id: string;
  name: string;
  dialect: string;
  target: string;
  readOnly: boolean;
  allowedTables: string[];
}

// -----------------------------------------------------------------------------
// 2. Reactive State: View Mode, Detail Drawer & Project Creation Form
//    (列表视图模式、详情抽屉与新建项目表单/YAML 草稿状态)
// -----------------------------------------------------------------------------

const projectStore = useProjectStore();

const viewMode = ref<'cards' | 'table'>('cards');
const loading = ref(false);
const scanningId = ref<string | null>(null);
const detailDrawerOpen = ref(false);
const detailLoading = ref(false);
const selectedProject = ref<ProjectItem | null>(null);

const createDialogOpen = ref(false);
const createMode = ref<'form' | 'yaml'>('form');
const creating = ref(false);

const createForm = reactive({
  name: '',
  slug: '',
  domain: 'enterprise-saas',
  description: '',
  repoName: 'main-repo',
  repoLocalPath: '',
  repoBranch: 'main',
  envName: 'local-staging',
  baseUrl: 'http://127.0.0.1:5174',
  apiBaseUrl: 'http://127.0.0.1:9000',
  authStrategyType: 'finops-aes-sms',
  actorRole: 'admin',
  authLoginUrl: 'http://127.0.0.1:9000/company-api/anonymous/pc/login',
  authAccount: '13800138000',
  authSecret: 'TJngXa4Y6BSWIw==',
  dbDialect: 'mysql',
  dbHost: '127.0.0.1',
  dbPort: 3306,
  dbName: '',
});

/**
 * 根据表单填写的认证策略参数生成标准 `authStrategy` 字典对象，
 * 兼容 FinOps AES-ECB 短信登录、Cookie、Bearer、Basic、API Key 及自定义 Handler。
 * Builds the normalized `authStrategy` payload matching `@aqa/adapter-auth` strategies.
 */
function buildAuthStrategy(): Record<string, unknown> {
  const apiBase = createForm.apiBaseUrl.trim() || 'http://127.0.0.1:9000';
  const loginUrl = createForm.authLoginUrl.trim() || `${apiBase.replace(/\/$/, '')}/api/login`;
  const account = createForm.authAccount.trim() || 'admin';
  const secret = createForm.authSecret.trim() || 'changeme';

  switch (createForm.authStrategyType) {
    // 经营分析平台 FinOps 专用 AES-ECB 加密短信登录策略
    case 'finops-aes-sms':
      return {
        type: 'finops-aes-sms',
        loginUrl,
        phone: account,
        aesKey: secret,
        aesMode: 'ECB',
        cookieMode: true,
      };
    // 标准会话 Cookie 登录策略
    case 'cookie':
      return {
        type: 'cookie',
        loginUrl,
        method: 'POST',
      };
    // JWT / OAuth2 Bearer Token 认证策略
    case 'bearer':
      return {
        type: 'bearer',
        tokenUrl: loginUrl,
        method: 'POST',
      };
    // HTTP Basic 账密认证
    case 'basic':
      return {
        type: 'basic',
        username: account,
        password: secret,
      };
    // 固定请求头 API Key 认证
    case 'api-key':
      return {
        type: 'api-key',
        headerName: 'X-API-Key',
        key: secret,
      };
    // 自定义插件认证处理器
    case 'custom':
      return {
        type: 'custom',
        handler: account || 'default-auth-handler',
        config: {},
      };
    // 匿名公开接口访问
    case 'none':
    default:
      return { type: 'none' };
  }
}

/** 新建项目「Target Profile YAML」模式的默认示例模板 */
const yamlDraft = ref(`version: "1.0"
project:
  name: "示例业务系统"
  slug: "demo-system"
  domain: "finops"
  description: "通过 Target Profile YAML 接入被测系统"
repositories:
  - name: "main"
    localPath: "/path/to/repo"
    branch: "main"
environments:
  - name: "staging"
    baseUrl: "http://127.0.0.1:5174"
    apiBaseUrl: "http://127.0.0.1:9000"
    readOnly: false
actors:
  - id: "admin"
    name: "系统管理员"
    role: "ADMIN"
    authStrategy:
      type: "cookie"
      loginUrl: "http://127.0.0.1:9000/api/login"
databases:
  - id: "readonly-oracle"
    name: "只读业务库 Oracle"
    dialect: "mysql"
    host: "127.0.0.1"
    port: 3306
    database: "app_db"
    readOnly: true
`);

// -----------------------------------------------------------------------------
// 3. Target Profile Extractors (解析项目 YAML / JSON 中的角色与只读 DB 配置)
// -----------------------------------------------------------------------------

/**
 * 优先读取 `profileJson`，缺失时解析 `profileYaml` 返回结构化配置对象。
 * Extracts a structured Target Profile object from either `profileJson` or `profileYaml`.
 */
function parseProfileObject(project: ProjectItem): Record<string, unknown> {
  if (project.profileJson && typeof project.profileJson === 'object') {
    return project.profileJson;
  }
  if (project.profileYaml) {
    try {
      const parsed = parseYaml(project.profileYaml);
      if (parsed && typeof parsed === 'object') return parsed as Record<string, unknown>;
    } catch {
      return {};
    }
  }
  return {};
}

/** 提取项目声明的多角色认证配置列表（兼容环境级 `authConfigJson` 回退） */
function extractActors(project: ProjectItem): ParsedActor[] {
  const profile = parseProfileObject(project);
  const rawActors = Array.isArray(profile.actors) ? profile.actors : [];
  if (rawActors.length > 0) {
    return rawActors.map((a, idx) => {
      const item = a as Record<string, unknown>;
      const auth = (item.authStrategy as Record<string, unknown> | undefined) ?? {};
      return {
        id: String(item.id || `actor-${idx + 1}`),
        name: String(item.name || item.role || `角色 ${idx + 1}`),
        role: String(item.role || 'USER'),
        tenantId: item.tenantId ? String(item.tenantId) : undefined,
        authType: String(auth.type || 'none'),
      };
    });
  }

  const envActors: ParsedActor[] = [];
  for (const env of project.environments ?? []) {
    if (env.authConfigJson && typeof env.authConfigJson === 'object') {
      const cfg = env.authConfigJson as Record<string, unknown>;
      envActors.push({
        id: env.id,
        name: `${env.name} 默认认证`,
        role: String(cfg.role || 'DEFAULT'),
        authType: String(cfg.type || cfg.strategy || 'custom'),
      });
    }
  }
  return envActors;
}

/** 提取项目声明的只读数据库 Oracle 列表（严格标注 `READ_ONLY` 安全锁） */
function extractDatabases(project: ProjectItem): ParsedDbOracle[] {
  const profile = parseProfileObject(project);
  const rawDbs = Array.isArray(profile.databases) ? profile.databases : [];
  if (rawDbs.length > 0) {
    return rawDbs.map((db, idx) => {
      const item = db as Record<string, unknown>;
      const host = item.host ? `${item.host}:${item.port ?? ''}` : String(item.connectionUri || '-');
      return {
        id: String(item.id || `db-${idx + 1}`),
        name: String(item.name || item.database || `只读库 ${idx + 1}`),
        dialect: String(item.dialect || 'postgres').toUpperCase(),
        target: `${host}/${item.database ?? ''}`.replace(/\/$/, ''),
        readOnly: item.readOnly !== false,
        allowedTables: Array.isArray(item.allowedTables) ? item.allowedTables.map(String) : [],
      };
    });
  }

  const envDbs: ParsedDbOracle[] = [];
  for (const env of project.environments ?? []) {
    if (env.dbConfigJson && typeof env.dbConfigJson === 'object') {
      const cfg = env.dbConfigJson as Record<string, unknown>;
      envDbs.push({
        id: env.id,
        name: `${env.name} DB Oracle`,
        dialect: String(cfg.dialect || 'MYSQL').toUpperCase(),
        target: String(cfg.database || cfg.host || cfg.connectionUri || '已配置'),
        readOnly: cfg.readOnly !== false,
        allowedTables: Array.isArray(cfg.allowedTables) ? cfg.allowedTables.map(String) : [],
      });
    }
  }
  return envDbs;
}

/** 当前详情抽屉中项目的测试角色与认证列表 */
const detailActors = computed(() =>
  selectedProject.value ? extractActors(selectedProject.value) : []
);

/** 当前详情抽屉中项目的只读数据库 Oracle 列表 */
const detailDatabases = computed(() =>
  selectedProject.value ? extractDatabases(selectedProject.value) : []
);

// -----------------------------------------------------------------------------
// 4. Data Loaders & Onboarding Actions (项目拉取、详情抽屉、全量扫描与创建提交)
// -----------------------------------------------------------------------------

/** 刷新全局已接入项目列表 */
async function loadProjects() {
  loading.value = true;
  try {
    await projectStore.fetchProjects();
  } finally {
    loading.value = false;
  }
}

/** 打开右侧项目配置详情抽屉并向后端拉取最新仓库/环境元数据 */
async function openProjectDetail(project: ProjectItem) {
  selectedProject.value = project;
  detailDrawerOpen.value = true;
  detailLoading.value = true;
  try {
    selectedProject.value = await api.getProject(project.id);
  } catch (err: unknown) {
    ElMessage.warning(err instanceof Error ? err.message : '拉取项目详情失败，展示缓存信息');
  } finally {
    detailLoading.value = false;
  }
}

/** 触发全量代码扫描、知识图谱构建与 7 大业务模型抽取 (`aqa analyze --full`) */
async function triggerFullAnalyze(project: ProjectItem) {
  scanningId.value = project.id;
  try {
    await api.analyzeProject(project.id, { full: true });
    ElMessage.success(`项目「${project.name}」全量扫描与业务建模完成`);
    await projectStore.fetchProjects(project.id);
    if (selectedProject.value?.id === project.id) {
      selectedProject.value = await api.getProject(project.id);
    }
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '触发全量项目扫描失败');
  } finally {
    scanningId.value = null;
  }
}

/** 提交结构化表单或 Target Profile YAML 创建新项目并自动切换为当前激活项目 */
async function submitCreateProject() {
  creating.value = true;
  try {
    let payload: Record<string, unknown>;
    if (createMode.value === 'yaml') {
      const parsed = parseYaml(yamlDraft.value) as Record<string, unknown> | null;
      if (!parsed || typeof parsed !== 'object') {
        throw new Error('YAML 解析结果为空，请检查格式');
      }
      const proj = (parsed.project as Record<string, unknown> | undefined) ?? {};
      if (!proj.name || !proj.slug) {
        throw new Error('YAML 中 project.name 与 project.slug 为必填项');
      }
      payload = {
        name: String(proj.name),
        slug: String(proj.slug),
        domain: proj.domain ? String(proj.domain) : undefined,
        description: proj.description ? String(proj.description) : undefined,
        profileYaml: yamlDraft.value,
        profileJson: parsed,
        repositories: Array.isArray(parsed.repositories) ? parsed.repositories : [],
        environments: Array.isArray(parsed.environments) ? parsed.environments : [],
      };
    } else {
      if (!createForm.name.trim() || !createForm.slug.trim()) {
        throw new Error('请填写项目名称和唯一标识 Slug');
      }
      const normalizedSlug = createForm.slug
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9-_]+/g, '-')
        .replace(/^-+|-+$/g, '');
      if (!normalizedSlug) {
        throw new Error('唯一标识 Slug 需包含小写字母或数字');
      }
      const profileJson: Record<string, unknown> = {
        version: '1.0',
        project: {
          name: createForm.name.trim(),
          slug: normalizedSlug,
          domain: createForm.domain.trim() || undefined,
          description: createForm.description.trim() || undefined,
        },
        repositories: createForm.repoLocalPath.trim()
          ? [
              {
                name: createForm.repoName.trim() || 'main',
                localPath: createForm.repoLocalPath.trim(),
                branch: createForm.repoBranch.trim() || 'main',
              },
            ]
          : [],
        environments: [
          {
            name: createForm.envName.trim() || 'default',
            baseUrl: createForm.baseUrl.trim() || undefined,
            apiBaseUrl: createForm.apiBaseUrl.trim() || undefined,
            readOnly: false,
          },
        ],
        actors: [
          {
            id: createForm.actorRole.trim().toLowerCase() || 'admin',
            name: `${createForm.actorRole.trim() || 'admin'} 账号`,
            role: createForm.actorRole.trim() || 'admin',
            authStrategy: buildAuthStrategy(),
          },
        ],
        databases: createForm.dbName.trim()
          ? [
              {
                id: 'readonly-db',
                name: '只读数据库 Oracle',
                dialect: createForm.dbDialect,
                host: createForm.dbHost.trim(),
                port: createForm.dbPort,
                database: createForm.dbName.trim(),
                readOnly: true,
              },
            ]
          : [],
      };
      payload = {
        name: createForm.name.trim(),
        slug: normalizedSlug,
        domain: createForm.domain.trim() || undefined,
        description: createForm.description.trim() || undefined,
        profileJson,
        repositories: profileJson.repositories,
        environments: profileJson.environments,
      };
    }

    const created = await api.createProject(payload);
    ElMessage.success(`项目「${created.name}」接入成功`);
    createDialogOpen.value = false;
    await projectStore.fetchProjects(created.id);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '创建接入项目失败');
  } finally {
    creating.value = false;
  }
}

onMounted(() => {
  void loadProjects();
});
</script>

<template>
  <div class="aqa-page">
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">项目管理</h1>
        <p class="aqa-page-subtitle">
          统一纳管被测业务系统、代码仓库、运行环境、多角色认证策略与只读数据库 Oracle 配置
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-radio-group v-model="viewMode" size="default">
          <el-radio-button value="cards">
            <el-icon><Grid /></el-icon>
            卡片
          </el-radio-button>
          <el-radio-button value="table">
            <el-icon><List /></el-icon>
            列表
          </el-radio-button>
        </el-radio-group>
        <el-button :icon="Refresh" :loading="loading" @click="loadProjects">
          刷新
        </el-button>
        <el-button type="primary" :icon="Plus" @click="createDialogOpen = true">
          新建接入项目
        </el-button>
      </div>
    </div>

    <div v-loading="loading">
      <el-empty
        v-if="projectStore.projects.length === 0"
        description="暂未接入任何被测项目，请点击右上角「新建接入项目」或通过 CLI 执行 aqa init"
      >
        <el-button type="primary" :icon="Plus" @click="createDialogOpen = true">
          新建接入项目
        </el-button>
      </el-empty>

      <!-- Cards View -->
      <div v-else-if="viewMode === 'cards'" class="project-card-grid">
        <div
          v-for="proj in projectStore.projects"
          :key="proj.id"
          class="aqa-card project-card"
          :class="{ 'is-selected': proj.id === projectStore.currentProjectId }"
        >
          <div class="project-card-top">
            <div>
              <div class="project-name-row">
                <el-icon :size="17" color="#2563eb"><FolderOpened /></el-icon>
                <h3 class="project-name">{{ proj.name }}</h3>
                <span v-if="proj.id === projectStore.currentProjectId" class="aqa-pill aqa-pill--info">
                  当前激活
                </span>
              </div>
              <div class="project-slug-row">
                <span class="mono-text">{{ proj.slug }}</span>
                <span v-if="proj.domain" class="domain-tag">{{ proj.domain }}</span>
                <span class="tabular-nums version-tag">v{{ proj.version }}</span>
              </div>
            </div>
            <el-button size="small" text type="primary" @click="openProjectDetail(proj)">
              配置详情
            </el-button>
          </div>

          <p class="project-desc">
            {{ proj.description || '未填写系统业务描述' }}
          </p>

          <div class="project-meta-strip">
            <div class="meta-item">
              <span class="meta-label">代码仓库</span>
              <strong class="tabular-nums">{{ proj.repositories?.length ?? proj._count?.repositories ?? 0 }}</strong>
            </div>
            <div class="meta-item">
              <span class="meta-label">目标环境</span>
              <strong class="tabular-nums">{{ proj.environments?.length ?? proj._count?.environments ?? 0 }}</strong>
            </div>
            <div class="meta-item">
              <span class="meta-label">业务规则</span>
              <strong class="tabular-nums">{{ proj._count?.businessRules ?? 0 }}</strong>
            </div>
            <div class="meta-item">
              <span class="meta-label">测试用例</span>
              <strong class="tabular-nums">{{ proj._count?.testCases ?? 0 }}</strong>
            </div>
          </div>

          <div class="project-badges">
            <span class="aqa-pill aqa-pill--neutral">
              <el-icon :size="13"><Key /></el-icon>
              认证角色 {{ extractActors(proj).length }}
            </span>
            <span class="aqa-pill aqa-pill--success">
              <el-icon :size="13"><Lock /></el-icon>
              只读 DB Oracle {{ extractDatabases(proj).length }}
            </span>
          </div>

          <div class="project-card-actions">
            <el-button
              size="small"
              :type="proj.id === projectStore.currentProjectId ? 'success' : 'default'"
              plain
              :icon="Check"
              @click="projectStore.setCurrentProjectId(proj.id)"
            >
              {{ proj.id === projectStore.currentProjectId ? '已选中' : '切换至此项目' }}
            </el-button>
            <el-button
              size="small"
              type="primary"
              :icon="Search"
              :loading="scanningId === proj.id"
              @click="triggerFullAnalyze(proj)"
            >
              全量项目扫描 (aqa analyze --full)
            </el-button>
          </div>
        </div>
      </div>

      <!-- Table View -->
      <div v-else class="aqa-card">
        <el-table :data="projectStore.projects" stripe style="width: 100%">
          <el-table-column prop="name" label="项目名称" min-width="180">
            <template #default="{ row }">
              <div class="table-name-cell">
                <strong>{{ row.name }}</strong>
                <span class="mono-text text-muted">{{ row.slug }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column prop="domain" label="业务域" width="130">
            <template #default="{ row }">{{ row.domain || '-' }}</template>
          </el-table-column>
          <el-table-column label="仓库 / 环境" width="130">
            <template #default="{ row }">
              <span class="tabular-nums">
                {{ row.repositories?.length ?? row._count?.repositories ?? 0 }} 仓 /
                {{ row.environments?.length ?? row._count?.environments ?? 0 }} 环境
              </span>
            </template>
          </el-table-column>
          <el-table-column label="认证 / DB Oracle" width="150">
            <template #default="{ row }">
              <span class="tabular-nums">
                {{ extractActors(row).length }} 角色 · {{ extractDatabases(row).length }} 库
              </span>
            </template>
          </el-table-column>
          <el-table-column label="更新时间" width="175">
            <template #default="{ row }">
              <span class="tabular-nums">{{ formatDateTime(row.updatedAt) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="290" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" @click="projectStore.setCurrentProjectId(row.id)">
                设为当前
              </el-button>
              <el-button link type="primary" @click="openProjectDetail(row)">
                配置详情
              </el-button>
              <el-button
                link
                type="success"
                :loading="scanningId === row.id"
                @click="triggerFullAnalyze(row)"
              >
                全量扫描
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- Detail Drawer -->
    <el-drawer
      v-model="detailDrawerOpen"
      :title="selectedProject ? `${selectedProject.name} · 接入配置` : '项目接入配置'"
      size="620px"
    >
      <div v-if="selectedProject" v-loading="detailLoading" class="drawer-stack">
        <div class="drawer-action-bar">
          <span class="mono-text">Slug: {{ selectedProject.slug }} · v{{ selectedProject.version }}</span>
          <el-button
            type="primary"
            size="small"
            :icon="Search"
            :loading="scanningId === selectedProject.id"
            @click="triggerFullAnalyze(selectedProject)"
          >
            触发全量扫描 (aqa analyze --full)
          </el-button>
        </div>

        <div class="section-block">
          <h4 class="section-title">
            <el-icon><FolderOpened /></el-icon>
            关联代码仓库 ({{ selectedProject.repositories?.length ?? 0 }})
          </h4>
          <el-table
            v-if="(selectedProject.repositories?.length ?? 0) > 0"
            :data="selectedProject.repositories"
            size="small"
            border
          >
            <el-table-column prop="name" label="名称" width="110" />
            <el-table-column prop="localPath" label="本地路径" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono-text">{{ row.localPath }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="branch" label="分支" width="90" />
            <el-table-column label="最近扫描" width="150">
              <template #default="{ row }">
                <span class="tabular-nums">{{ formatDateTime(row.lastScannedAt) }}</span>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-else :image-size="48" description="暂未绑定代码仓库" />
        </div>

        <div class="section-block">
          <h4 class="section-title">
            <el-icon><Connection /></el-icon>
            目标运行环境 ({{ selectedProject.environments?.length ?? 0 }})
          </h4>
          <el-table
            v-if="(selectedProject.environments?.length ?? 0) > 0"
            :data="selectedProject.environments"
            size="small"
            border
          >
            <el-table-column prop="name" label="环境名" width="110" />
            <el-table-column prop="baseUrl" label="Web URL" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono-text">{{ row.baseUrl || '-' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="apiBaseUrl" label="API Base URL" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono-text">{{ row.apiBaseUrl || '-' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="只读保护" width="90">
              <template #default="{ row }">
                <span class="aqa-pill" :class="row.readOnly ? 'aqa-pill--success' : 'aqa-pill--neutral'">
                  {{ row.readOnly ? '只读' : '可测' }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-else :image-size="48" description="暂未配置运行环境" />
        </div>

        <div class="section-block">
          <h4 class="section-title">
            <el-icon><Key /></el-icon>
            测试角色与认证策略 ({{ detailActors.length }})
          </h4>
          <el-table v-if="detailActors.length > 0" :data="detailActors" size="small" border>
            <el-table-column prop="name" label="角色名称" min-width="130" />
            <el-table-column prop="role" label="权限角色" width="110" />
            <el-table-column label="认证策略" width="150">
              <template #default="{ row }">
                <span class="aqa-pill aqa-pill--info mono-text">{{ row.authType }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="tenantId" label="租户/公司 ID" width="110">
              <template #default="{ row }">{{ row.tenantId || '-' }}</template>
            </el-table-column>
          </el-table>
          <el-empty v-else :image-size="48" description="暂未在 Profile 中声明测试账号角色" />
        </div>

        <div class="section-block">
          <h4 class="section-title">
            <el-icon><Lock /></el-icon>
            只读数据库 Oracle 配置 ({{ detailDatabases.length }})
          </h4>
          <el-table v-if="detailDatabases.length > 0" :data="detailDatabases" size="small" border>
            <el-table-column prop="name" label="数据源" min-width="130" />
            <el-table-column prop="dialect" label="方言" width="90" />
            <el-table-column prop="target" label="连接目标" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono-text">{{ row.target }}</span>
              </template>
            </el-table-column>
            <el-table-column label="安全锁" width="100">
              <template #default="{ row }">
                <span class="aqa-pill" :class="row.readOnly ? 'aqa-pill--success' : 'aqa-pill--danger'">
                  {{ row.readOnly ? 'READ_ONLY' : '读写' }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-else :image-size="48" description="暂未配置只读数据库 Oracle" />
        </div>

        <div v-if="selectedProject.profileYaml" class="section-block">
          <h4 class="section-title">
            <el-icon><Setting /></el-icon>
            Target Profile YAML
          </h4>
          <pre class="aqa-code-block">{{ selectedProject.profileYaml }}</pre>
        </div>
      </div>
    </el-drawer>

    <!-- Create Project Dialog -->
    <el-dialog
      v-model="createDialogOpen"
      title="新建接入项目"
      width="680px"
      destroy-on-close
    >
      <el-tabs v-model="createMode">
        <el-tab-pane label="结构化表单接入" name="form">
          <el-form label-position="top" :model="createForm">
            <div class="aqa-grid-2">
              <el-form-item label="项目名称" required>
                <el-input v-model="createForm.name" placeholder="例如：经营分析平台 FinOps" />
              </el-form-item>
              <el-form-item label="唯一标识 Slug" required>
                <el-input v-model="createForm.slug" placeholder="例如：finops-bi" />
              </el-form-item>
            </div>
            <div class="aqa-grid-2">
              <el-form-item label="业务域">
                <el-input v-model="createForm.domain" placeholder="finops / erp / crm" />
              </el-form-item>
              <el-form-item label="仓库本地绝对路径">
                <el-input v-model="createForm.repoLocalPath" placeholder="/Users/.../project" />
              </el-form-item>
            </div>
            <el-form-item label="系统描述">
              <el-input v-model="createForm.description" type="textarea" :rows="2" />
            </el-form-item>
            <div class="aqa-grid-2">
              <el-form-item label="前端 Web 地址 (baseUrl)">
                <el-input v-model="createForm.baseUrl" placeholder="http://127.0.0.1:5174" />
              </el-form-item>
              <el-form-item label="后端 API 网关 (apiBaseUrl)">
                <el-input v-model="createForm.apiBaseUrl" placeholder="http://127.0.0.1:9000" />
              </el-form-item>
            </div>
            <div class="aqa-grid-2">
              <el-form-item label="默认认证策略">
                <el-select v-model="createForm.authStrategyType" style="width: 100%">
                  <el-option label="finops-aes-sms (AES-ECB 短信登录)" value="finops-aes-sms" />
                  <el-option label="cookie (Session Cookie)" value="cookie" />
                  <el-option label="bearer (JWT / OAuth2 Bearer)" value="bearer" />
                  <el-option label="api-key (API Key)" value="api-key" />
                  <el-option label="basic (Basic Auth)" value="basic" />
                  <el-option label="custom (自定义 Handler)" value="custom" />
                  <el-option label="none (匿名访问)" value="none" />
                </el-select>
              </el-form-item>
              <el-form-item label="只读 DB Oracle 库名（可选）">
                <el-input v-model="createForm.dbName" placeholder="例如：finops_prod_ro" />
              </el-form-item>
            </div>
            <div v-if="createForm.authStrategyType !== 'none'" class="aqa-grid-2">
              <el-form-item
                v-if="['finops-aes-sms', 'cookie', 'bearer'].includes(createForm.authStrategyType)"
                label="认证登录地址 (loginUrl / tokenUrl)"
              >
                <el-input v-model="createForm.authLoginUrl" placeholder="http://127.0.0.1:9000/api/login" />
              </el-form-item>
              <el-form-item
                v-if="['finops-aes-sms', 'basic', 'custom'].includes(createForm.authStrategyType)"
                :label="
                  createForm.authStrategyType === 'finops-aes-sms'
                    ? '登录手机号 (phone)'
                    : createForm.authStrategyType === 'custom'
                      ? '自定义处理器名 (handler)'
                      : '用户名 (username)'
                "
              >
                <el-input v-model="createForm.authAccount" />
              </el-form-item>
              <el-form-item
                v-if="['finops-aes-sms', 'basic', 'api-key'].includes(createForm.authStrategyType)"
                :label="
                  createForm.authStrategyType === 'finops-aes-sms'
                    ? 'AES Key'
                    : createForm.authStrategyType === 'api-key'
                      ? 'API Key'
                      : '密码 (password)'
                "
              >
                <el-input v-model="createForm.authSecret" show-password />
              </el-form-item>
            </div>
          </el-form>
        </el-tab-pane>

        <el-tab-pane label="Target Profile YAML" name="yaml">
          <el-input
            v-model="yamlDraft"
            type="textarea"
            :rows="16"
            class="yaml-textarea"
          />
        </el-tab-pane>
      </el-tabs>

      <template #footer>
        <el-button @click="createDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreateProject">
          确认接入并保存
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 项目卡片网格与状态高亮样式                                                 */
/* -------------------------------------------------------------------------- */

/* 卡片模式自适应多列网格 */
.project-card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(380px, 1fr));
  gap: 16px;
}

/* 单个项目纳管卡片 */
.project-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

/* 当前激活项目使用品牌主色边框高亮 */
.project-card.is-selected {
  border-color: var(--aqa-primary);
  box-shadow: 0 0 0 1px rgba(37, 99, 235, 0.2), var(--aqa-shadow-md);
}

/* 卡片头部：项目名、激活徽章与配置详情入口 */
.project-card-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.project-name-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.project-name {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* Slug、业务域与版本号元信息行 */
.project-slug-row {
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

.domain-tag {
  padding: 1px 7px;
  border-radius: 4px;
  background: var(--aqa-bg-muted);
  color: var(--aqa-ink-secondary);
}

.version-tag {
  color: var(--aqa-ink-muted);
}

.project-desc {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
  min-height: 38px;
}

/* 仓库 / 环境 / 规则 / 用例四格规模汇总条 */
.project-meta-strip {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
}

.meta-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.meta-label {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

.meta-item strong {
  font-size: 16px;
  color: var(--aqa-ink-primary);
}

/* 认证角色与只读 DB 安全锁徽章组 */
.project-badges {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 卡片底部切换与全量扫描操作行 */
.project-card-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--aqa-border);
  flex-wrap: wrap;
}

.table-name-cell {
  display: flex;
  flex-direction: column;
}

.text-muted {
  color: var(--aqa-ink-muted);
}

/* -------------------------------------------------------------------------- */
/* 2. 配置详情抽屉与 Target Profile YAML 编辑器样式                               */
/* -------------------------------------------------------------------------- */

/* 详情抽屉垂直分区容器 */
.drawer-stack {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

/* 抽屉顶部标识与全量扫描快捷按钮条 */
.drawer-action-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-sm);
}

.section-block {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.section-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

/* Target Profile YAML 等宽编辑域 */
.yaml-textarea :deep(textarea) {
  font-family: var(--aqa-font-mono);
  font-size: 12px;
}
</style>

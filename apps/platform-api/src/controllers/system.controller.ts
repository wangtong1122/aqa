import {
  BadRequestException,
  Body,
  Controller,
  Delete,
  Get,
  Inject,
  Param,
  Post,
  Put,
  Query,
  Res,
} from '@nestjs/common';
import {
  AGENT_ROLES,
  ROLE_POLICIES,
  loadAllSkills,
  type AgentRole,
} from '@aqa/agent-sdk';
import {
  MODEL_PROVIDER_KINDS,
  MODEL_TIERS,
  defaultModelGateway,
  type ModelProviderKind,
  type ModelTier,
} from '@aqa/model-gateway';
import { RiskEngine } from '@aqa/risk-engine';
import { createSuccessEnvelope, type ApiEnvelope } from '@aqa/shared-types';
import type { Response } from 'express';
import {
  ModelConfigService,
  type CreateModelConfigDto,
  type TestModelConfigConnectionDto,
  type UpdateModelConfigDto,
} from '../services/model-config.service';
import { ProjectProfileService } from '../services/project-profile.service';
import { ReportService } from '../services/report.service';

/**
 * Chinese display labels for the 3 Model Gateway routing tiers.
 */
const TIER_LABELS: Record<ModelTier, string> = {
  REASONING: '强推理层',
  ECONOMICAL: '经济快速层',
  VISION: '视觉多模态层',
};

/**
 * Chinese role descriptions for the 3 Model Gateway routing tiers surfaced in
 * `/api/v1/system/models` and the Console Web Model Configuration Center.
 */
const TIER_PURPOSES: Record<ModelTier, string> = {
  REASONING: '深度意图拆解、业务领域建模、缺陷根因诊断与变更风险评估',
  ECONOMICAL: '高吞吐静态代码分析、覆盖率审计、用例批量生成与常规探索',
  VISION: '多模态页面状态识别、视觉布局异常检测与截图回归核验',
};

/**
 * Chinese display names for all 4 Model Gateway provider backends.
 */
const PROVIDER_DISPLAY_NAMES: Record<ModelProviderKind, string> = {
  openai: 'OpenAI 兼容接口',
  anthropic: 'Anthropic Claude 接口',
  gemini: 'Google Gemini 接口',
  'local-heuristic': '本地确定性启发式引擎',
};

/**
 * Chinese localization catalog for all 13 logical Agent Roles in `@aqa/agent-sdk`.
 * Preserves technical `role`/`id` keys while presenting crisp Chinese display names
 * and responsibility summaries in `/api/v1/system/agents`.
 */
const AGENT_ROLE_LOCALIZATIONS: Record<
  AgentRole,
  { displayName: string; description: string }
> = {
  // Orchestration tier: interprets natural-language QA intents and governs release verdicts
  'qa-supervisor': {
    displayName: 'QA 总控编排官',
    description:
      '解析自然语言测试意图，统筹规划多阶段质量保障流水线，调度各专业智能体协同作业并签发发布评估结论。',
  },
  // Cognitive analysis & domain modeling tier: read-only source/spec scans and rule drift detection
  'requirement-analyst': {
    displayName: '需求与规范分析师',
    description:
      '从需求文档、验收标准与接口规范中提取结构化预期业务规则，建立可追溯的预期基线模型。',
  },
  'code-analyst': {
    displayName: '源码与架构分析师',
    description:
      '静态扫描多语言代码仓库、AST 抽象语法树、数据表结构与 Git 变更差异，构建项目级知识图谱。',
  },
  'business-modeler': {
    displayName: '业务领域建模师',
    description:
      '构建七大核心业务领域模型，自动比对预期规范与代码实际实现并识别业务规则漂移。',
  },
  'risk-analyst': {
    displayName: '变更影响与风险分析师',
    description:
      '结合业务关键度、代码变更影响半径与历史缺陷密度，对功能模块、接口与核心实体进行风险分级排序。',
  },
  // Test synthesis tier: authors Unified Test DSL drafts prior to SHA-256 expectation freezing
  'test-designer': {
    displayName: '测试策略与 DSL 设计师',
    description:
      '围绕九大系统化测试设计策略编排统一测试 DSL 用例草案，交由编译器生成 SHA-256 冻结预期锁。',
  },
  // Active exploration & adversarial probing tier: executes UI, workflow, and security checks
  'ui-explorer': {
    displayName: 'UI 自主探索员',
    description:
      '基于视觉多模态识别与页面状态指纹去重机制，自主导航前端界面并实时巡检页面不变量与交互异常。',
  },
  'scenario-explorer': {
    displayName: '复杂业务场景探索员',
    description:
      '跨角色、跨界面与 API 链路执行端到端复杂业务旅程，验证多步骤流程状态流转与上下文连贯性。',
  },
  'adversarial-tester': {
    displayName: '对抗安全与混沌测试员',
    description:
      '主动探测 RBAC 越权与多租户隔离边界、畸形模糊输入、高并发竞态条件及异常容错恢复能力。',
  },
  // Independent verification, root-cause diagnosis & evolution tier (`independentExecution: true`)
  'test-verifier': {
    displayName: '独立结果验证官',
    description:
      '在独立隔离环境中按八层 Test Oracle 严格核验 SHA-256 冻结预期，客观出具六态裁决且杜绝确认偏差。',
  },
  'bug-investigator': {
    displayName: '缺陷定位与根因调查员',
    description:
      '通过差分调试收缩最小复现步骤，关联链路日志、数据库差异与代码节点定位根因并沉淀永久回归用例。',
  },
  'coverage-auditor': {
    displayName: '14 维覆盖率审计官',
    description:
      '严格基于已发现项目作用域审计 14 维业务覆盖率，精准暴露测试盲区并驱动针对性补测闭环。',
  },
  'evolution-agent': {
    displayName: '质量进化与变异自评师',
    description:
      '执行业务语义变异自评估检验断言杀伤率，开展全项目同类风险扫描、缺陷模式学习与发布门禁评估。',
  },
};

/**
 * Chinese labels for every fine-grained Agent permission code (covering all 13
 * canonical `AGENT_PERMISSIONS` plus auxiliary read/evaluation permission aliases).
 */
const AGENT_PERMISSION_LABELS: Record<string, string> = {
  // Governance, orchestration, and read-only analysis capabilities
  ORCHESTRATE_AGENTS: '编排调度智能体',
  ISSUE_RELEASE_VERDICT: '签发发布门禁裁决',
  AUDIT_COVERAGE: '审计 14 维覆盖率',
  ANALYZE_SOURCE: '读取源码与知识图谱',
  // Scoped authoring, execution, and defect/mutation tracking capabilities
  MUTATE_BUSINESS_MODELS: '维护业务模型',
  AUTHOR_NEW_DSL: '编写测试 DSL',
  EXECUTE_TESTS: '执行测试任务',
  RECORD_DEFECTS: '登记缺陷',
  RUN_MUTATION_TESTS: '运行变异自评',
  APPROVE_RULES: '审批确认业务规则',
  // Permanently prohibited safety boundaries across all 13 logical Agent roles
  MUTATE_FROZEN_EXPECTATIONS: '篡改冻结预期（严禁）',
  MODIFY_TARGET_CODE: '修改被测目标代码（严禁）',
  RUN_DESTRUCTIVE_DB: '执行破坏性数据库写入（严禁）',
  // Auxiliary read and independent evaluation permission labels
  READ_SOURCE_CODE: '读取源码',
  READ_REQUIREMENTS: '读取需求文档',
  READ_KNOWLEDGE_GRAPH: '查询知识图谱',
  READ_EXECUTION_EVIDENCE: '查阅执行证据',
  EVALUATE_ORACLE: '独立断言验证',
};

/**
 * Chinese localization dictionary for all 7 declarative QA Testing Skills
 * loaded dynamically from `qaq/skills/<skillId>/manifest.json`.
 */
const SKILL_LOCALIZATIONS: Record<
  string,
  { name: string; description: string; checklist: string[] }
> = {
  // Core functional E2E, boundary partitioning, and pairwise verification playbook
  'functional-testing': {
    name: '功能测试技能',
    description:
      '围绕等价类划分、边界值分析、成对组合与端到端业务流程，跨界面、接口与数据库层验证核心功能正确性。',
    checklist: [
      '覆盖常规合法输入、最小/最大边界值、空值及畸形类型参数',
      '校验接口 HTTP 状态码、JSON Schema 契约与业务语义返回值',
      '验证界面渲染无控制台报错、未捕获异常及失败的 4xx/5xx 请求',
      '结合只读数据库快照交叉核验持久化数据状态',
      '执行前通过 SHA-256 冻结全部预期断言以杜绝执行期弱化',
    ],
  },
  // Finite state machine legal/illegal transition and idempotency verification playbook
  'state-machine-testing': {
    name: '状态机测试技能',
    description:
      '覆盖业务实体的全部合法状态流转路径、非法越级操作拦截、终态不可变性与重复提交幂等保护。',
    checklist: [
      '覆盖业务状态机中每一条合法跃迁边（全迁移覆盖）',
      '构造非法越级跃迁与终态篡改请求并验证严格拒绝',
      '验证重复提交同一状态流转请求保持幂等性',
      '在接口返回值与只读数据库快照双侧核验状态不变量',
    ],
  },
  // RBAC, vertical privilege escalation, and cross-tenant IDOR isolation playbook
  'permission-testing': {
    name: '越权与权限测试技能',
    description:
      '系统验证基于角色的访问控制、垂直提权阻断、水平跨租户越权（IDOR）防护与未认证匿名访问拦截。',
    checklist: [
      '验证匿名及未认证请求访问受保护路由一律返回 401/403',
      '验证低权限角色无法调用管理员或高危写接口（防垂直越权）',
      '验证租户 A 账号无法读取或篡改租户 B 业务资源（防水平 IDOR）',
      '核验前端界面隐藏未授权控件且后端强制执行同等鉴权拦截',
    ],
  },
  // Cross-layer UI/API/DB parity, accounting identity, and rule-drift verification playbook
  'consistency-testing': {
    name: '数据一致性测试技能',
    description:
      '核验预期规范与实际实现的一致性漂移、界面/接口/数据库三端数值对齐、财务核算恒等式与蜕变查询不变量。',
    checklist: [
      '比对需求预期规则与代码/数据库实际实现并标记漂移项',
      '校验财务与经营核算恒等式在高精度小数容差范围内严格成立',
      '验证蜕变查询不变量（筛选子集不大于全集、排序不改变记录总数）',
      '交叉比对界面展示 KPI 指标、接口汇总载荷与只读数据库聚合结果',
    ],
  },
  // Resilience, timeout degradation, circuit breaking, and concurrency race playbook
  'fault-injection': {
    name: '故障注入与混沌测试技能',
    description:
      '模拟接口超时、网络降级、熔断重试与并发重复提交等极端故障场景，验证系统容错韧性与防重保护。',
    checklist: [
      '验证高并发重复提交不会造成重复扣款、脏写或状态错乱',
      '验证依赖超时与 5xx 异常下的优雅降级与清晰业务提示',
      '注入混沌故障前通过策略引擎确认目标环境与动作授权',
      '确认故障恢复过程中无原始堆栈泄漏或未捕获进程崩溃',
    ],
  },
  // Business-semantic mutation injection and Oracle kill-score self-evaluation playbook
  'mutation-testing': {
    name: '变异自评测试技能',
    description:
      '向关键接口与业务规则植入语义变异体，在不修改冻结预期的前提下量化测试集断言杀伤率并暴露检测盲区。',
    checklist: [
      '围绕高风险接口与核心业务规则生成业务语义变异体',
      '在不篡改冻结断言的前提下运行现有编译测试集检验杀伤效果',
      '按有效非等价变异体计算测试集变异杀伤率（Mutation Kill Score）',
      '将存活变异体自动转化为高优覆盖盲区并生成新回归用例',
    ],
  },
  // Delta-debugging repro shrinking, 18-field evidence correlation, and homologous scan playbook
  'defect-investigation': {
    name: '缺陷根因调查技能',
    description:
      '利用差分调试自动收缩最小复现步骤，关联 18 字段全链路证据定位根因，并生成永久回归用例与全项目同类扫描。',
    checklist: [
      '运行差分调试收缩算法提取最小可复现 DSL 步骤序列',
      '采集完整 18 字段证据链（预期/实际行为、截图、接口追踪、库差异、日志）',
      '关联项目知识图谱定位可疑源码节点与缺陷根因',
      '沉淀永久回归用例并绑定至缺陷防复发闭环',
      '基于缺陷模式在全项目知识图谱开展同类风险接口扫描',
    ],
  },
};

/**
 * Chinese display labels for Test DSL generation strategies and 8-layer Oracle names.
 */
const SKILL_TAG_LABELS: Record<string, string> = {
  functional: '功能验证',
  e2e: '端到端链路',
  boundary: '边界值分析',
  pairwise: '成对组合',
  'state-machine': '状态机',
  workflow: '业务流程',
  lifecycle: '生命周期',
  idempotency: '幂等性',
  rbac: 'RBAC 权限',
  security: '安全合规',
  'tenant-isolation': '多租户隔离',
  idor: '防水平越权',
  consistency: '多端一致',
  accounting: '财务恒等式',
  metamorphic: '蜕变测试',
  drift: '规则漂移',
  chaos: '混沌工程',
  'fault-injection': '故障注入',
  concurrency: '并发竞态',
  resilience: '容错韧性',
  mutation: '变异自评',
  'self-evaluation': '测试集自检',
  'oracle-strength': '断言强度',
  'blind-spots': '盲区发现',
  defect: '缺陷治理',
  triage: '分诊归因',
  'delta-debugging': '差分收缩',
  'root-cause': '根因定位',
  regression: '防复发回归',
};

/**
 * Chinese display labels for Test DSL generation strategies surfaced inside skill cards.
 */
const STRATEGY_LABELS: Record<string, string> = {
  EQUIVALENCE_BOUNDARY: '等价类与边界值',
  DECISION_TABLE: '判定表组合',
  WORKFLOW_JOURNEY: '端到端业务旅程',
  CONTRACT_SCHEMA: '接口契约校验',
  STATE_TRANSITION: '状态机跃迁',
  PROPERTY_BASED: '性质与随机测试',
  SECURITY_ABUSE: '安全与越权对抗',
  CONCURRENCY_CHAOS: '并发与混沌注入',
  AI_EXPLORATORY: 'AI 探索式验证',
};

/**
 * Chinese display labels for the 8 Independent Test Oracle verification layers.
 */
const ORACLE_LAYER_LABELS: Record<string, string> = {
  UI: '界面渲染层',
  API: '接口响应层',
  CONTRACT: '契约结构层',
  DATABASE: '只读数据库层',
  EVENT_CACHE: '事件与缓存层',
  BUSINESS_INVARIANT: '业务不变量层',
  SECURITY_PERMISSION: '安全权限层',
  AI_SEMANTIC: 'AI 语义红线层',
};

/**
 * Read-only permissions set used to determine whether an Agent Role operates
 * strictly without mutating test assets, business models, or defect records.
 */
const MUTATING_AGENT_PERMISSIONS = new Set([
  'AUTHOR_NEW_DSL',
  'MUTATE_BUSINESS_MODELS',
  'RECORD_DEFECTS',
  'EXECUTE_TESTS',
  'RUN_MUTATION_TESTS',
]);

/**
 * Builds the canonical OpenAPI 3.0.3 document covering every REST and SSE
 * route exposed by `@aqa/platform-api`.
 *
 * Design notes:
 * - Served raw (without `{ success, data }` wrapping) at `GET /api/v1/docs/openapi.json`
 *   so standard Swagger UI, Redoc, Postman, and OpenAPI schema validators work out of the box.
 * - All JSON domain endpoints documented inside `paths` return the shared
 *   `#/components/schemas/ApiEnvelope` structure (`{ success, data, error, meta }`).
 * - Binary/streaming endpoints (`/evidences/:id/file`, `/report/export`,
 *   `/test-runs/:runId/stream`) declare their exact native MIME media types.
 */
export function buildOpenApiSpec() {
  // Reusable OpenAPI schema references and response factories to keep route declarations DRY
  const envelopeRef = { $ref: '#/components/schemas/ApiEnvelope' };
  const okJson = (description: string) => ({
    '200': {
      description,
      content: { 'application/json': { schema: envelopeRef } },
    },
  });
  const createdJson = (description: string) => ({
    '201': {
      description,
      content: { 'application/json': { schema: envelopeRef } },
    },
  });
  // Shared path parameter descriptor accepting either a CUID project ID or URL slug
  const projectParam = {
    name: 'id',
    in: 'path',
    required: true,
    schema: { type: 'string' },
    description: 'Project ID or slug',
  };

  return {
    openapi: '3.0.3',
    info: {
      title: 'Autonomous QA Platform (AQA) API',
      version: '0.1.0',
      description:
        'Project-agnostic Autonomous QA Platform REST & SSE API covering Knowledge Graph intelligence, 7 Business Models, Unified Test DSL compilation (SHA-256 frozen expectations), 11 Runners, 8-Layer Independent Oracle, 14-Dim Coverage, Defect Evolution, Benchmark, Report Export, and Multi-Agent introspection.',
    },
    servers: [{ url: '/api/v1', description: 'Local Platform API (default :4800)' }],
    // Logical API domains mirrored across the 12-module Console Web navigation bar
    tags: [
      { name: 'Health', description: 'Infrastructure liveness & readiness' },
      { name: 'Cockpit', description: 'Executive quality cockpit KPIs' },
      { name: 'Projects', description: 'Project onboarding, analysis, business maps & models' },
      { name: 'TestAssets', description: 'Unified Test DSL CRUD, validation, compilation & single-case runs' },
      { name: 'TestRuns', description: 'Autonomous execution pipelines & SSE live event streams' },
      { name: 'Defects', description: '18-field defect evidence chains, manual historical entry, batch import, prevention summary, triage, re-verification & homologous scans' },
      { name: 'CoverageEvolution', description: '14-dim coverage, blind-spot autofill, custom defect patterns, mutation, benchmark & release gates' },
      { name: 'SecurityCompliance', description: 'Corporate security & compliance rules, privilege escalation matrix, crypto/privacy standards & audit runs' },
      { name: 'System', description: 'Model Gateway routing, encrypted OpenAI-compatible Model Configuration Center, 13 Agent roles, 7 Skills & report export' },
    ],
    // --------------------------------------------------------------------
    // Health, Executive Cockpit, Project Onboarding & 7 Business Models
    // Covers project profile registration, static/semantic intelligence scans,
    // Business Map topology, dual-track rule approval, risk ranking & reports.
    // --------------------------------------------------------------------
    paths: {
      '/health': {
        get: { tags: ['Health'], summary: 'Health check for Postgres & Redis', responses: okJson('Service health') },
      },
      '/cockpit/summary': {
        get: {
          tags: ['Cockpit'],
          summary: 'Get executive quality cockpit summary',
          parameters: [{ name: 'projectId', in: 'query', schema: { type: 'string' } }],
          responses: okJson('Cockpit summary'),
        },
      },
      '/projects': {
        get: { tags: ['Projects'], summary: 'List onboarded projects', responses: okJson('Project list') },
        post: { tags: ['Projects'], summary: 'Create or upsert project from TargetProfile YAML/JSON', responses: createdJson('Created project') },
      },
      '/projects/{id}': {
        get: { tags: ['Projects'], summary: 'Get project detail', parameters: [projectParam], responses: okJson('Project detail') },
      },
      '/projects/{id}/analyze': {
        post: { tags: ['Projects'], summary: 'Run Engine ① Intelligence + Engine ② Business Models + Risk + Coverage', parameters: [projectParam], responses: createdJson('Analysis summary') },
      },
      '/projects/{id}/business-map': {
        get: { tags: ['Projects'], summary: 'Get feature health tree & Knowledge Graph', parameters: [projectParam], responses: okJson('Business map') },
      },
      '/projects/{id}/business-models': {
        get: { tags: ['Projects'], summary: 'Get 7 business models (entities, state machines, permissions, features)', parameters: [projectParam], responses: okJson('Business models') },
      },
      '/projects/{id}/business-rules': {
        get: { tags: ['Projects'], summary: 'List Expected & Actual business rules with drift status', parameters: [projectParam], responses: okJson('Business rules') },
      },
      '/business-rules/{ruleId}/approve': {
        patch: {
          tags: ['Projects'],
          summary: 'Approve a draft/drifted business rule as human-confirmed ground truth',
          parameters: [{ name: 'ruleId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Approved business rule'),
        },
      },
      '/projects/{id}/risks': {
        get: { tags: ['Projects'], summary: 'Score & rank top business risk hotspots', parameters: [projectParam], responses: okJson('ProjectRiskReport') },
      },
      '/projects/{id}/report/export': {
        get: {
          tags: ['System'],
          summary: 'Export downloadable QA & Release Gate report (Markdown or standalone HTML)',
          parameters: [
            projectParam,
            { name: 'format', in: 'query', schema: { type: 'string', enum: ['markdown', 'html'], default: 'markdown' } },
          ],
          responses: {
            '200': {
              description: 'Downloadable report attachment',
              content: {
                'text/markdown': { schema: { type: 'string' } },
                'text/html': { schema: { type: 'string' } },
              },
            },
          },
        },
      },
      // --------------------------------------------------------------------
      // Unified Test DSL Validation, SHA-256 Compilation & TestCase CRUD
      // --------------------------------------------------------------------
      '/dsl/validate': {
        post: { tags: ['TestAssets'], summary: 'Validate Unified Test DSL v1.0 YAML/JSON', responses: createdJson('Validation result') },
      },
      '/dsl/compile': {
        post: { tags: ['TestAssets'], summary: 'Compile Test DSL and lock SHA-256 frozenExpectationHash', responses: createdJson('Compiled plan') },
      },
      '/projects/{id}/test-cases': {
        get: { tags: ['TestAssets'], summary: 'List frozen test cases', parameters: [projectParam], responses: okJson('Test cases') },
        post: { tags: ['TestAssets'], summary: 'Create/upsert a frozen TestCase from DSL YAML', parameters: [projectParam], responses: createdJson('Created test case') },
      },
      '/projects/{id}/test-cases/generate': {
        post: { tags: ['TestAssets'], summary: 'Generate Test DSL cases via Engine ③ 9 strategies', parameters: [projectParam], responses: createdJson('Generation result') },
      },
      '/test-cases/{caseId}': {
        put: {
          tags: ['TestAssets'],
          summary: 'Update TestCase DSL, recompile SHA-256 frozen hash, and bump version',
          parameters: [{ name: 'caseId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Updated test case'),
        },
        delete: {
          tags: ['TestAssets'],
          summary: 'Delete a test case safely',
          parameters: [{ name: 'caseId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Delete confirmation'),
        },
      },
      '/test-cases/{caseId}/run': {
        post: {
          tags: ['TestAssets'],
          summary: 'Execute a single test case live through runners + 8-layer Oracle',
          parameters: [{ name: 'caseId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: createdJson('Single-case execution & Oracle breakdown'),
        },
      },
      // --------------------------------------------------------------------
      // Autonomous Test Runs, Exploration Graph & Live SSE Streaming
      // --------------------------------------------------------------------
      '/projects/{id}/test-runs': {
        get: { tags: ['TestRuns'], summary: 'List test runs for a project', parameters: [projectParam], responses: okJson('Test runs') },
        post: { tags: ['TestRuns'], summary: 'Launch an autonomous test/exploration/mutation/prompt-driven run', parameters: [projectParam], responses: createdJson('Launched test run') },
      },
      '/test-runs/{runId}': {
        get: {
          tags: ['TestRuns'],
          summary: 'Get detailed test run with executions, 8-layer Oracle breakdown, and explorationGraph',
          parameters: [{ name: 'runId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Test run detail'),
        },
      },
      '/test-runs/{runId}/stream': {
        get: {
          tags: ['TestRuns'],
          summary: 'Server-Sent Events (SSE) live stream of execution-event and run-complete frames',
          parameters: [{ name: 'runId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: { '200': { description: 'SSE event stream', content: { 'text/event-stream': { schema: { type: 'string' } } } } },
        },
      },
      // --------------------------------------------------------------------
      // Defect Evidence Chains, Manual Historical Memory, Triage & Homologous Scan
      // Supports AI-discovered (`AUTO`), manually authored (`MANUAL`), and bulk-
      // imported (`IMPORTED`) defects, recurrence-prevention summaries, custom
      // DefectPattern CRUD, live regression re-verification, and evidence streaming.
      // --------------------------------------------------------------------
      '/projects/{id}/defects': {
        get: {
          tags: ['Defects'],
          summary: 'List deduplicated defects with source/severity/status/category filters, occurrenceCount & evidence URLs',
          parameters: [
            projectParam,
            { name: 'source', in: 'query', schema: { type: 'string', enum: ['AUTO', 'MANUAL', 'IMPORTED'] } },
            { name: 'severity', in: 'query', schema: { type: 'string' } },
            { name: 'status', in: 'query', schema: { type: 'string' } },
            { name: 'category', in: 'query', schema: { type: 'string' } },
          ],
          responses: okJson('Defect list'),
        },
        post: {
          tags: ['Defects'],
          summary: 'Record a manual historical defect and trigger pattern learning, regression DSL synthesis, and homologous scanning',
          parameters: [projectParam],
          responses: createdJson('Recorded manual historical defect closed-loop result'),
        },
      },
      '/projects/{id}/defects/import': {
        post: {
          tags: ['Defects'],
          summary: 'Batch import historical defects via JSON/YAML payload or items array',
          parameters: [projectParam],
          responses: createdJson('Batch historical defect import result'),
        },
      },
      '/projects/{id}/defects/prevention-summary': {
        get: {
          tags: ['Defects'],
          summary: 'Get historical defect recurrence-prevention closed-loop metrics',
          parameters: [projectParam],
          responses: okJson('Historical defect prevention summary'),
        },
      },
      '/projects/{id}/defect-patterns': {
        post: {
          tags: ['CoverageEvolution'],
          summary: 'Create a custom defect prevention pattern',
          parameters: [projectParam],
          responses: createdJson('Created custom DefectPattern'),
        },
      },
      '/defect-patterns/{patternId}': {
        patch: {
          tags: ['CoverageEvolution'],
          summary: 'Update or enable/disable an existing DefectPattern',
          parameters: [{ name: 'patternId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Updated DefectPattern'),
        },
        delete: {
          tags: ['CoverageEvolution'],
          summary: 'Delete a non-built-in custom DefectPattern (returns 400 for CANONICAL patterns)',
          parameters: [{ name: 'patternId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Delete confirmation'),
        },
      },
      '/defects/{defectId}': {
        get: {
          tags: ['Defects'],
          summary: 'Get 18-field defect evidence chain',
          parameters: [{ name: 'defectId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Defect detail'),
        },
        patch: {
          tags: ['Defects'],
          summary: 'Triage defect status, severity, assignee & audit note',
          parameters: [{ name: 'defectId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Updated defect'),
        },
      },
      '/defects/{defectId}/reverify': {
        post: {
          tags: ['Defects'],
          summary: 'Re-run defect regression DSL live against target SUT to verify fix or confirm repro',
          parameters: [{ name: 'defectId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: createdJson('Re-verification result'),
        },
      },
      '/projects/{id}/defects/homologous-scan': {
        post: {
          tags: ['Defects'],
          summary: 'Scan Knowledge Graph for homologous risk targets and persist targeted risk probes',
          parameters: [projectParam],
          responses: createdJson('Homologous scan result'),
        },
      },
      '/evidences/{evidenceId}/file': {
        get: {
          tags: ['Defects'],
          summary: 'Stream stored screenshot, video, trace, or JSON evidence artifact',
          parameters: [{ name: 'evidenceId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: { '200': { description: 'Binary or JSON evidence stream' } },
        },
      },
      // --------------------------------------------------------------------
      // 14-Dim Coverage, Blind-Spot Autofill, Mutation, Benchmark & Gate
      // --------------------------------------------------------------------
      '/projects/{id}/coverage': {
        get: { tags: ['CoverageEvolution'], summary: 'Get latest 14-dimension coverage snapshot, history & blind spots', parameters: [projectParam], responses: okJson('Coverage snapshot') },
      },
      '/projects/{id}/coverage/fill-blind-spots': {
        post: { tags: ['CoverageEvolution'], summary: 'Auto-generate targeted DSL test cases to cover top blind spots', parameters: [projectParam], responses: createdJson('Blind-spot fill result') },
      },
      '/projects/{id}/evolution': {
        get: { tags: ['CoverageEvolution'], summary: 'List defect patterns, mutation runs, and benchmark runs', parameters: [projectParam], responses: okJson('Evolution data') },
      },
      '/projects/{id}/mutation-runs': {
        post: { tags: ['CoverageEvolution'], summary: 'Trigger business-semantic mutation self-evaluation', parameters: [projectParam], responses: createdJson('Mutation run') },
      },
      '/projects/{id}/benchmark-runs': {
        post: { tags: ['CoverageEvolution'], summary: 'Run 10-category seeded-defect benchmark and persist BenchmarkRun', parameters: [projectParam], responses: createdJson('Persisted BenchmarkRun') },
      },
      '/projects/{id}/release-decisions': {
        get: { tags: ['CoverageEvolution'], summary: 'List historical release gate decisions', parameters: [projectParam], responses: okJson('Release decisions') },
      },
      '/projects/{id}/release-check': {
        post: { tags: ['CoverageEvolution'], summary: 'Evaluate & persist formal release readiness verdict (ALLOW | WARN | BLOCK)', parameters: [projectParam], responses: createdJson('Release decision') },
      },
      // --------------------------------------------------------------------
      // Security & Corporate Compliance Module (3 Pillars + Extensible Rules)
      // Covers built-in 14-rule catalog auto-seeding, custom rule CRUD, live
      // 3-pillar audit execution (RBAC matrix, crypto/PII, corporate SQL/code
      // governance & AI safety), audit run history, and 1-click finding-to-defect.
      // --------------------------------------------------------------------
      '/projects/{id}/security/rules': {
        get: {
          tags: ['SecurityCompliance'],
          summary: 'List all security & corporate compliance rules (auto-seeding 14 built-in rules on first access)',
          parameters: [projectParam],
          responses: okJson('Security compliance rule catalog'),
        },
        post: {
          tags: ['SecurityCompliance'],
          summary: 'Create a custom extensible corporate security & compliance rule',
          parameters: [projectParam],
          responses: createdJson('Created SecurityComplianceRule'),
        },
      },
      '/security/rules/{ruleId}': {
        patch: {
          tags: ['SecurityCompliance'],
          summary: 'Update rule configuration, remediation, severity, or enabled toggle and bump version',
          parameters: [{ name: 'ruleId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Updated SecurityComplianceRule'),
        },
        delete: {
          tags: ['SecurityCompliance'],
          summary: 'Delete a custom security compliance rule (built-in rules cannot be deleted)',
          parameters: [{ name: 'ruleId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('Delete confirmation'),
        },
      },
      '/projects/{id}/security/audit': {
        post: {
          tags: ['SecurityCompliance'],
          summary: 'Execute 3-pillar corporate security & compliance audit (RBAC matrix, crypto/privacy, corporate rules) and persist SecurityAuditRun',
          parameters: [projectParam],
          responses: createdJson('Persisted SecurityAuditRun'),
        },
      },
      '/projects/{id}/security/runs': {
        get: {
          tags: ['SecurityCompliance'],
          summary: 'List persisted SecurityAuditRun records ordered newest first',
          parameters: [projectParam],
          responses: okJson('Security audit run list'),
        },
      },
      '/security/runs/{runId}': {
        get: {
          tags: ['SecurityCompliance'],
          summary: 'Get full SecurityAuditRun detail with findings, RBAC matrix, and crypto/privacy summary',
          parameters: [{ name: 'runId', in: 'path', required: true, schema: { type: 'string' } }],
          responses: okJson('SecurityAuditRun detail'),
        },
      },
      '/security/runs/{runId}/findings/{ruleCode}/create-defect': {
        post: {
          tags: ['SecurityCompliance'],
          summary: 'Convert a failing or warning security finding into a deduplicated Defect record',
          parameters: [
            { name: 'runId', in: 'path', required: true, schema: { type: 'string' } },
            { name: 'ruleCode', in: 'path', required: true, schema: { type: 'string' } },
          ],
          responses: createdJson('Created or deduplicated Defect from security finding'),
        },
      },
      // --------------------------------------------------------------------
      // Model Gateway, Persistent Model Configuration Center, 13-Agent Role
      // Matrix, 7 Skills & OpenAPI Introspection
      // --------------------------------------------------------------------
      '/system/models': {
        get: { tags: ['System'], summary: 'Inspect Chinese-localized Model Gateway 3-tier routing, active provider mode, runtime config, and token budget usage', responses: okJson('Model gateway status') },
      },
      '/system/model-configs': {
        get: { tags: ['System'], summary: 'List encrypted ModelProviderConfig profiles (masked keys only), 7 OpenAI-compatible presets, and live runtime metadata', responses: okJson('Model provider configurations & presets') },
        post: { tags: ['System'], summary: 'Create a persistent AES-256-GCM encrypted OpenAI-compatible model configuration (optionally activating live immediately)', responses: createdJson('Created public model configuration') },
      },
      '/system/model-configs/{id}': {
        put: {
          tags: ['System'],
          summary: 'Update a saved model configuration (omitting apiKey preserves stored ciphertext) and hot-reload if active',
          parameters: [{ name: 'id', in: 'path', required: true, schema: { type: 'string' }, description: 'ModelProviderConfig ID' }],
          responses: okJson('Updated public model configuration'),
        },
        delete: {
          tags: ['System'],
          summary: 'Delete a saved model configuration and restore local-heuristic fallback if it was active',
          parameters: [{ name: 'id', in: 'path', required: true, schema: { type: 'string' }, description: 'ModelProviderConfig ID' }],
          responses: okJson('Delete confirmation'),
        },
      },
      '/system/model-configs/{id}/activate': {
        post: {
          tags: ['System'],
          summary: 'Atomically activate a persisted model configuration and hot-reload defaultModelGateway without restarting',
          parameters: [{ name: 'id', in: 'path', required: true, schema: { type: 'string' }, description: 'ModelProviderConfig ID' }],
          responses: createdJson('Activated public model configuration'),
        },
      },
      '/system/model-configs/deactivate-remote': {
        post: {
          tags: ['System'],
          summary: 'Deactivate all remote model configurations and switch defaultModelGateway back to deterministic local-heuristic mode',
          responses: createdJson('Local heuristic restoration status'),
        },
      },
      '/system/model-configs/test': {
        post: {
          tags: ['System'],
          summary: 'Run a live OpenAI-compatible /chat/completions connectivity probe (by configId or ad-hoc form payload) and persist telemetry when configId is set',
          responses: createdJson('Connectivity test diagnostic result'),
        },
      },
      '/system/agents': {
        get: { tags: ['System'], summary: 'Inspect all 13 Chinese-localized logical Agent Roles (permission matrix) and 7 loaded Testing Skills', responses: okJson('Agents & skills registry') },
      },
      '/docs/openapi.json': {
        get: { tags: ['System'], summary: 'OpenAPI 3.0.3 machine-readable API specification', responses: { '200': { description: 'OpenAPI JSON document' } } },
      },
    },
    // Shared OpenAPI component schemas describing the unified JSON response envelope
    // returned by every REST controller (and error responses from ApiExceptionFilter).
    components: {
      schemas: {
        ApiEnvelope: {
          type: 'object',
          description: 'Standard AQA Platform REST JSON response envelope',
          properties: {
            success: { type: 'boolean', description: 'True when request succeeded without error' },
            data: { description: 'Endpoint-specific response payload' },
            error: { type: 'string', nullable: true, description: 'Human-readable error reason on failure' },
            meta: { type: 'object', additionalProperties: true, description: 'Optional pagination or timing metadata' },
          },
          required: ['success'],
        },
      },
    },
  };
}

/**
 * Exposes platform-wide introspection, persistent OpenAI-compatible Model
 * Configuration Center APIs, Risk Hotspots, Report Export, and OpenAPI 3.0.3
 * documentation endpoints.
 *
 * Uses explicit `@Inject(...)` decorators on constructor parameters so NestJS
 * DI works reliably both under `tsc` and `tsx`/`esbuild` without relying on
 * `emitDecoratorMetadata` alone.
 */
@Controller()
export class SystemController {
  private readonly riskEngine = new RiskEngine();

  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(ReportService)
    private readonly reportService: ReportService,
    @Inject(ModelConfigService)
    private readonly modelConfigService: ModelConfigService
  ) {}

  /**
   * Exports a comprehensive downloadable QA & Release Gate Report in either
   * Markdown (`format=markdown`) or standalone styled HTML (`format=html`).
   *
   * Includes Knowledge Graph, 7 Business Models & Drifts, 14-Dim Coverage,
   * Mutation & Benchmark scores, Risk Hotspots, Defect Evidence Chains,
   * Security & Corporate Compliance 3-pillar audit results, Historical Defect
   * Prevention closed-loop metrics, and the formal Release Gate verdict.
   */
  @Get('projects/:id/report/export')
  public async exportProjectReport(
    @Param('id') id: string,
    @Query('format') format: string | undefined,
    @Res() res: Response
  ): Promise<void> {
    const project = await this.projectService.resolveProject(id);
    const data = await this.reportService.buildProjectReportData(project.id);
    const normalizedFormat = (format ?? 'markdown').toLowerCase().trim();
    const dateStamp = new Date().toISOString().slice(0, 10);

    // Route HTML vs Markdown rendering based on normalized `?format` query flag
    // and attach a dated `Content-Disposition` filename for one-click downloads.
    if (normalizedFormat === 'html') {
      const html = this.reportService.renderHtmlReport(data);
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader(
        'Content-Disposition',
        `attachment; filename="aqa-report-${project.slug}-${dateStamp}.html"`
      );
      res.send(html);
      return;
    }

    // Default to GitHub-Flavored Markdown suitable for PR comments and CI artifacts
    const markdown = this.reportService.renderMarkdownReport(data);
    res.setHeader('Content-Type', 'text/markdown; charset=utf-8');
    res.setHeader(
      'Content-Disposition',
      `attachment; filename="aqa-report-${project.slug}-${dateStamp}.md"`
    );
    res.send(markdown);
  }

  /**
   * Computes and returns ranked risk hotspots (`ProjectRiskReport`) for the
   * Cockpit Risk Hotspots panel.
   */
  @Get('projects/:id/risks')
  public async getProjectRisks(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const report = await this.riskEngine.scoreProjectRisks(project.id);
    return createSuccessEnvelope(report);
  }

  /**
   * Returns Chinese-localized live Model Gateway routing configuration across all
   * 3 tiers (`REASONING`, `ECONOMICAL`, `VISION`), provider status, active saved
   * configuration metadata, and cumulative token budget usage.
   *
   * Reports `mode: "local-heuristic"` whenever no external LLM provider is active
   * so Console operators can confirm deterministic offline operation.
   */
  @Get('system/models')
  public async getSystemModels(): Promise<ApiEnvelope<unknown>> {
    const activeProvider = defaultModelGateway.resolveProvider();
    const configuredKinds = new Set(defaultModelGateway.getConfiguredProviders());
    const usage = defaultModelGateway.getUsageSummary();
    const limits = defaultModelGateway.getBudget();
    const activeRuntime = defaultModelGateway.getActiveRuntimeMeta();
    const summaryMeta = await this.modelConfigService.getSummaryMeta();

    const mode = activeProvider.kind === 'local-heuristic' ? 'local-heuristic' : 'remote';
    const activeModeLabel =
      mode === 'remote' ? '远程大模型接口' : '本地确定性启发式引擎';
    const activeProviderName =
      PROVIDER_DISPLAY_NAMES[activeProvider.kind] ?? activeProvider.name;

    // Map each routing tier to its Chinese label, purpose, resolved model ID, and live usage
    const tiers = MODEL_TIERS.map((tier) => ({
      tier,
      label: TIER_LABELS[tier],
      model: defaultModelGateway.resolveModelForTier(activeProvider, tier),
      provider: activeProvider.kind,
      providerName: activeProviderName,
      mode,
      modeLabel: activeModeLabel,
      purpose: TIER_PURPOSES[tier],
      description: TIER_PURPOSES[tier],
      usage: usage.byTier[tier],
    }));

    // Report all 4 provider backends with localized Chinese display names
    const providers = MODEL_PROVIDER_KINDS.map((kind) => {
      const providerMode = kind === 'local-heuristic' ? 'local-heuristic' : 'remote';
      return {
        id: kind,
        kind,
        name: PROVIDER_DISPLAY_NAMES[kind] ?? kind,
        configured: configuredKinds.has(kind),
        active: activeProvider.kind === kind,
        mode: providerMode,
        modeLabel:
          providerMode === 'remote' ? '远程大模型接口' : '本地确定性启发式引擎',
        usage: usage.byProvider[kind],
      };
    });

    // Compute remaining token budget defensively (clamped at >= 0) so UI progress
    // bars never display negative headroom when remote usage slightly exceeds soft caps.
    const maxTotalTokens = limits.maxTotalTokens ?? 200_000;
    const remainingTokens = Math.max(0, maxTotalTokens - usage.totalTokens);

    // Expose active saved config details only while remote mode is live so
    // switching back to local heuristic immediately clears stale endpoint badges.
    const activeConfigId =
      mode === 'remote'
        ? (activeRuntime.configId ?? summaryMeta.activeConfig?.id ?? null)
        : null;
    const activeConfigName =
      mode === 'remote'
        ? (activeRuntime.configName ?? summaryMeta.activeConfig?.name ?? null)
        : null;
    const activeBaseUrl =
      mode === 'remote'
        ? (activeRuntime.baseUrl ?? summaryMeta.activeConfig?.baseUrl ?? null)
        : null;
    const activeApiKeyMasked =
      mode === 'remote' ? (summaryMeta.activeConfig?.apiKeyMasked ?? '') : '';

    // Expose both primary and legacy field aliases (`mode`/`activeMode`,
    // `defaultProvider`/`activeProvider`) for backwards-compatible Console bindings.
    return createSuccessEnvelope({
      mode,
      activeMode: mode,
      activeModeLabel,
      defaultProvider: activeProvider.kind,
      activeProvider: activeProvider.kind,
      activeProviderName,
      activeRuntime,
      activeConfigId,
      activeConfigName,
      activeBaseUrl,
      activeApiKeyMasked,
      savedConfigsCount: summaryMeta.savedConfigsCount,
      fallbackToLocal: activeRuntime.fallbackToLocal,
      tiers,
      providers,
      budget: {
        limits,
        usage,
        maxTotalTokens,
        usedTokens: usage.totalTokens,
        remainingTokens,
        totalRequests: usage.totalRequests,
        maxRequests: limits.maxRequests,
        promptTokens: usage.promptTokens,
        completionTokens: usage.completionTokens,
        totalTokens: usage.totalTokens,
        estimatedCostUsd: usage.estimatedCostUsd,
        maxCostUsd: limits.maxCostUsd,
        byTier: usage.byTier,
      },
    });
  }

  /**
   * Lists all saved OpenAI-compatible and vendor model configurations (secret-safe
   * DTOs without `apiKeyEncrypted`), 7 built-in Chinese presets, active config ID,
   * and live gateway runtime metadata.
   */
  @Get('system/model-configs')
  public async listModelConfigs(): Promise<ApiEnvelope<unknown>> {
    const data = await this.modelConfigService.listConfigs();
    return createSuccessEnvelope(data);
  }

  /**
   * Creates a new persistent model configuration with AES-256-GCM encrypted API
   * key storage and optional immediate live activation on `defaultModelGateway`.
   */
  @Post('system/model-configs')
  public async createModelConfig(
    @Body() body?: CreateModelConfigDto
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('模型配置请求体不能为空');
    }
    const created = await this.modelConfigService.createConfig(body);
    return createSuccessEnvelope(created);
  }

  /**
   * Deactivates all persisted remote model configurations and switches
   * `defaultModelGateway` back to the zero-cost deterministic local heuristic engine.
   * Registered before parameterized `:id` routes so Express matches cleanly.
   */
  @Post('system/model-configs/deactivate-remote')
  public async deactivateRemoteModels(): Promise<ApiEnvelope<unknown>> {
    const result = await this.modelConfigService.deactivateRemote();
    return createSuccessEnvelope(result);
  }

  /**
   * Executes a live OpenAI-compatible `/chat/completions` connectivity probe
   * using either a saved `configId` (decrypting stored key automatically) or
   * ad-hoc form credentials, returning structured Chinese diagnostics.
   */
  @Post('system/model-configs/test')
  public async testModelConfigConnection(
    @Body() body?: TestModelConfigConnectionDto
  ): Promise<ApiEnvelope<unknown>> {
    const result = await this.modelConfigService.testConnection(body ?? {});
    return createSuccessEnvelope(result);
  }

  /**
   * Updates an existing saved model configuration. Leaving `apiKey` omitted or
   * empty preserves the previously encrypted credential in PostgreSQL.
   */
  @Put('system/model-configs/:id')
  public async updateModelConfig(
    @Param('id') id: string,
    @Body() body?: UpdateModelConfigDto
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('模型配置更新请求体不能为空');
    }
    const updated = await this.modelConfigService.updateConfig(id, body);
    return createSuccessEnvelope(updated);
  }

  /**
   * Deletes a saved model configuration and restores local deterministic heuristics
   * if the deleted configuration was currently active.
   */
  @Delete('system/model-configs/:id')
  public async deleteModelConfig(
    @Param('id') id: string
  ): Promise<ApiEnvelope<unknown>> {
    const result = await this.modelConfigService.deleteConfig(id);
    return createSuccessEnvelope(result);
  }

  /**
   * Atomically activates a saved model configuration (deactivating all others)
   * and hot-reloads `defaultModelGateway` without restarting Platform API.
   */
  @Post('system/model-configs/:id/activate')
  public async activateModelConfig(
    @Param('id') id: string
  ): Promise<ApiEnvelope<unknown>> {
    const activated = await this.modelConfigService.activateConfig(id);
    return createSuccessEnvelope(activated);
  }

  /**
   * Returns all 13 Chinese-localized logical Agent Roles (with permission
   * boundaries, Chinese permission/tier labels, and frozen expectation locks)
   * plus all 7 localized Skill manifests loaded from `qaq/skills/`.
   *
   * Security invariant surfaced to the UI: `frozenExpectationLocked` verifies
   * that NO agent role holds `MUTATE_FROZEN_EXPECTATIONS` and `readOnly` marks
   * roles restricted to pure analysis/auditing.
   */
  @Get('system/agents')
  public getSystemAgents(): ApiEnvelope<unknown> {
    const agents = AGENT_ROLES.map((role) => {
      const policy = ROLE_POLICIES[role];
      const localized = AGENT_ROLE_LOCALIZATIONS[role];
      // A role is classified read-only if none of its allowed permissions mutate models/tests/defects
      const readOnly = !policy.allowedPermissions.some((perm) =>
        MUTATING_AGENT_PERMISSIONS.has(perm)
      );
      const allowedPermissions = [...policy.allowedPermissions];
      const forbiddenPermissions = [...policy.forbiddenPermissions];
      const permissionLabels = allowedPermissions.map(
        (perm) => AGENT_PERMISSION_LABELS[perm] ?? perm
      );
      const forbiddenPermissionLabels = forbiddenPermissions.map(
        (perm) => AGENT_PERMISSION_LABELS[perm] ?? perm
      );
      const defaultSkillLabels = policy.defaultSkills.map(
        (skillId) => SKILL_LOCALIZATIONS[skillId]?.name ?? skillId
      );

      return {
        id: role,
        role,
        displayName: localized?.displayName ?? policy.displayName,
        description: localized?.description ?? policy.description,
        tier: policy.defaultTier,
        defaultTier: policy.defaultTier,
        tierLabel: TIER_LABELS[policy.defaultTier],
        permissions: allowedPermissions,
        allowedPermissions,
        permissionLabels,
        forbiddenPermissions,
        forbiddenPermissionLabels,
        readOnly,
        independentExecution: policy.independentExecution,
        frozenExpectationLocked: policy.forbiddenPermissions.includes(
          'MUTATE_FROZEN_EXPECTATIONS'
        ),
        defaultSkills: [...policy.defaultSkills],
        defaultSkillLabels,
      };
    });

    // Load all 7 declarative skill bundles dynamically from qaq/skills/*/manifest.json
    // and overlay canonical Chinese names, descriptions, checklists, and role labels.
    const skills = loadAllSkills().map((skill) => {
      const localized = SKILL_LOCALIZATIONS[skill.id];
      return {
        id: skill.id,
        name: localized?.name ?? skill.name,
        version: skill.version,
        description: localized?.description ?? skill.description,
        applicableRoles: skill.applicableRoles,
        applicableRoleLabels: skill.applicableRoles.map(
          (role) => AGENT_ROLE_LOCALIZATIONS[role]?.displayName ?? role
        ),
        strategies: skill.strategies,
        strategyLabels: skill.strategies.map((s) => STRATEGY_LABELS[s] ?? s),
        oracleLayers: skill.oracleLayers,
        oracleLayerLabels: skill.oracleLayers.map(
          (layer) => ORACLE_LAYER_LABELS[layer] ?? layer
        ),
        checklist: localized?.checklist ?? skill.checklist,
        tags: skill.tags,
        tagLabels: skill.tags.map((tag) => SKILL_TAG_LABELS[tag] ?? tag),
      };
    });

    return createSuccessEnvelope({
      agents,
      skills,
      summary: {
        totalAgents: agents.length,
        totalSkills: skills.length,
        allFrozenExpectationLocked: agents.every((a) => a.frozenExpectationLocked),
      },
    });
  }

  /**
   * Serves the raw OpenAPI 3.0.3 JSON document directly (unwrapped so Swagger UI,
   * Postman, and OpenAPI validators can ingest `/api/v1/docs/openapi.json` natively).
   */
  @Get('docs/openapi.json')
  public getOpenApiSpec() {
    return buildOpenApiSpec();
  }
}

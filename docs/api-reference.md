# AQA 平台 REST & SSE API 完整参考手册

> **Base URL**：`http://127.0.0.1:4800/api/v1`（通过 Console Web 代理时亦可访问 `http://127.0.0.1:4801/api/v1`）  
> **框架实现**：NestJS 10 (`apps/platform-api`) · **机器可读规范**：`GET /api/v1/docs/openapi.json`（OpenAPI 3.0.3）  
> 返回首页：[README.md](../README.md) · 相关参考：[架构与引擎设计](./architecture.md) · [安全合规与历史缺陷防复发](./security-and-historical-defects.md) · [Test DSL 参考](./test-dsl-reference.md) · [CLI 手册](./cli-guide.md)

---

## 目录

- [1. 统一响应信封、错误码、CORS 与 OpenAPI](#1-统一响应信封错误码cors-与-openapi)
- [2. 端点总览速查表](#2-端点总览速查表)
- [3. 健康检查与质量驾驶舱（Health & Cockpit）](#3-健康检查与质量驾驶舱health--cockpit)
- [4. 项目接入与认知分析（Projects & Analysis）](#4-项目接入与认知分析projects--analysis)
- [5. 业务地图、7 大模型与规则审阅（Business Map & Rules）](#5-业务地图7-大模型与规则审阅business-map--rules)
- [6. Unified Test DSL 校验、编译与测试资产管理（Test Assets & DSL）](#6-unified-test-dsl-校验编译与测试资产管理test-assets--dsl)
- [7. 自主测试执行与实时 SSE 事件流（Test Runs & SSE）](#7-自主测试执行与实时-sse-事件流test-runs--sse)
- [8. 历史缺陷记忆库、人工录入/导入、分诊复现、模式管理与证据流（Defects & Patterns）](#8-历史缺陷记忆库人工录入导入分诊复现模式管理与证据流defects--patterns)
- [9. 安全与企业内部合规测试中心（Security & Corporate Compliance）](#9-安全与企业内部合规测试中心security--corporate-compliance)
- [10. 14 维覆盖分析与一键盲区补测（Coverage）](#10-14-维覆盖分析与一键盲区补测coverage)
- [11. 质量进化、变异自评、基准评测与发布门禁（Evolution & Release Gate）](#11-质量进化变异自评基准评测与发布门禁evolution--release-gate)
- [12. 报告导出、风险热点与系统自省（Report, Risks & System）](#12-报告导出风险热点与系统自省report-risks--system)

---

## 1. 统一响应信封、错误码、CORS 与 OpenAPI

### 1.1 标准 JSON 响应信封（`ApiEnvelope<T>`）

除以下 3 类原生媒体/规范端点外，Platform API **所有 JSON 端点** 均返回统一信封（定义于 `packages/shared-types/src/envelope.ts`）：

```json
// 成功响应 (HTTP 200 / 201)
{
  "success": true,
  "data": { "...": "..." }
}

// 异常响应 (由全局 ApiExceptionFilter 统一捕获)
{
  "success": false,
  "error": "Project 'unknown-slug' not found"
}
```

**三类非信封直出端点**：
- `GET /api/v1/test-runs/:runId/stream`：`text/event-stream; charset=utf-8`（SSE 事件流）
- `GET /api/v1/evidences/:evidenceId/file`：原始二进制/文本流（`image/png`、`video/webm`、`application/json` 等）
- `GET /api/v1/projects/:id/report/export`：可下载文件附件（`text/markdown` 或 `text/html`，带 `Content-Disposition: attachment`）
- `GET /api/v1/docs/openapi.json`：原生未包裹的 OpenAPI 3.0.3 JSON 文档（供 Swagger UI / Postman / 代码生成器直接导入）

### 1.2 HTTP 状态码与错误处理

| HTTP 状态码 | 含义 | 典型触发场景 |
| :---: | :--- | :--- |
| `200` / `201` | 成功 | 查询、编译、触发执行、分诊保存、报告导出 |
| `400` | 请求参数或 DSL 编译失败 | `DslValidationError`、`DslCompileError`（含 12 类诊断码）、非法分诊状态值 |
| `404` | 资源不存在 | 未知 `projectId`/`slug`、`runId`、`defectId`、`caseId` 或缺失的证据文件 |
| `409` | 规则或状态冲突 | 冻结预期哈希篡改、唯一键冲突 |
| `500` | 平台内部异常 | 数据库断开或未捕获运行时错误（由 `ApiExceptionFilter` 统一包装为 `{ success: false, error }`） |

### 1.3 CORS 策略与参数约定

- 默认放行源：`http://127.0.0.1:4801`、`http://localhost:4801`，以及环境变量 `AQA_CORS_ORIGINS`（逗号分隔）；允许方法 `GET, POST, PUT, PATCH, DELETE, OPTIONS` 与 `credentials: true`。
- **`:id` 参数兼容**：所有 `/api/v1/projects/:id/...` 路由均同时支持传入数据库主键 **Project ID**（如 `cmxexgqfx0000d24t839j20bv`）或可读 **Project Slug**（如 `projectpilot-finops`）。

---

## 2. 端点总览速查表

| 领域 | Method | 路径（前缀 `/api/v1`） | 功能简述 |
| :--- | :---: | :--- | :--- |
| Health | `GET` | `/health` | 检查 PostgreSQL (`:5438`) 与 Redis (`:6388`) 连通性与延迟 |
| Cockpit | `GET` | `/cockpit/summary` | 获取质量驾驶舱总览 KPI、最新门禁与雷达摘要 |
| Projects | `GET` | `/projects` | 列出全部已接入被测项目及聚合计数 |
| Projects | `POST` | `/projects` | 通过 `TargetProfile` YAML/JSON 创建或更新项目 |
| Projects | `GET` | `/projects/:id` | 获取单个项目详情与知识图谱/规则/用例/缺陷计数 |
| Projects | `POST` | `/projects/:id/analyze` | 触发 Engine ① 认知扫描 + Engine ② 7 大业务建模 + 覆盖基线 |
| Business | `GET` | `/projects/:id/business-map` | 获取知识图谱节点/边与功能健康地图 |
| Business | `GET` | `/projects/:id/business-models` | 获取实体、状态机、权限策略与功能域 4 组模型集合 |
| Rules | `GET` | `/projects/:id/business-rules` | 按 `modelSide`/`approvalStatus`/`driftStatus`/`trustLevel` 筛选规则 |
| Rules | `PATCH` | `/business-rules/:ruleId/approve` | 人工审批确认业务规则或处置规则漂移 |
| DSL | `POST` | `/dsl/validate` | 校验 Unified Test DSL 语法与 Zod Schema |
| DSL | `POST` | `/dsl/compile` | 编译 DSL 生成执行计划与 SHA-256 `frozenExpectationHash` |
| Assets | `GET` | `/projects/:id/test-cases` | 列出项目下全部测试用例及冻结断言 |
| Assets | `POST` | `/projects/:id/test-cases/generate` | 调用 Engine ③ 按 9 大策略或 Prompt 批量生成用例 |
| Assets | `POST` | `/projects/:id/test-cases` | 创建/导入单条自定义 DSL 用例并冻结哈希 |
| Assets | `PUT` | `/test-cases/:caseId` | 更新用例 YAML、递增 `version` 并重算冻结哈希 |
| Assets | `DELETE` | `/test-cases/:caseId` | 安全删除指定测试用例 |
| Assets | `POST` | `/test-cases/:caseId/run` | 单条用例实时试跑（含 8 层 Oracle 明细与证据链接） |
| Runs | `GET` | `/projects/:id/test-runs` | 获取项目近期测试运行历史（最多 50 条） |
| Runs | `POST` | `/projects/:id/test-runs` | 发起自主测试（`FULL`/`CHANGE_IMPACT`/`EXPLORATORY`/`PROMPT_DRIVEN` 等） |
| Runs | `GET` | `/test-runs/:runId` | 获取运行详情、步骤结果、8 层 Oracle 与自主探索状态图 |
| Runs | `GET` | `/test-runs/:runId/stream` | **SSE 实时事件流**（`execution-event` + `run-complete`） |
| Defects | `GET` | `/projects/:id/defects` | 按来源（`AUTO`/`MANUAL`/`IMPORTED`）、严重度、状态、分类查询项目缺陷列表 |
| Defects | `POST` | `/projects/:id/defects` | 人工录入单条历史缺陷并自动触发 `DefectPattern` / `REG_*` / `HOM_*` 防复发闭环 |
| Defects | `POST` | `/projects/:id/defects/import` | JSON/YAML 批量导入历史缺陷并去重生成回归与同源探针 |
| Defects | `GET` | `/projects/:id/defects/prevention-summary` | 获取历史缺陷防复发闭环汇总 KPI（来源分布、回归守护数、通过率与模式统计） |
| Defects | `GET` | `/defects/:defectId` | 获取单个缺陷完整 18 字段证据链、历史防复发字段与证据下载链接 |
| Defects | `PATCH` | `/defects/:defectId` | 分诊流转（更新 `status`/`severity`/`triageNote`/`assignee`） |
| Defects | `POST` | `/defects/:defectId/reverify` | 一键复现/回归验证并建议最新分诊状态 |
| Defects | `POST` | `/projects/:id/defects/homologous-scan` | 全项目同类风险扫描并自动生成同源风险探针 |
| Patterns | `POST` | `/projects/:id/defect-patterns` | 创建企业自定义防复发缺陷模式（`source: MANUAL`） |
| Patterns | `PATCH` | `/defect-patterns/:patternId` | 更新缺陷模式规则、描述、根因模板或切换 `enabled` 开关 |
| Patterns | `DELETE` | `/defect-patterns/:patternId` | 删除自定义缺陷模式（内置 `CANONICAL` 10 大模式受保护返回 `400`） |
| Security | `GET` | `/projects/:id/security/rules` | 列出项目安全与企业合规规则（首次访问自动幂等播种 14 条内置基线） |
| Security | `POST` | `/projects/:id/security/rules` | 新增自定义公司内部合规规范（`CODE_REGEX`/`SQL_SCHEMA`/`HTTP_HEADER_RUNTIME`/`PII_SCAN`/`RBAC_MATRIX` 等） |
| Security | `PATCH` | `/security/rules/:ruleId` | 更新安全合规规范配置、严重度、条款引用或启停开关（递增 `version`） |
| Security | `DELETE` | `/security/rules/:ruleId` | 删除自定义安全合规规范（内置 `builtIn: true` 规则受保护返回 `400`） |
| Security | `POST` | `/projects/:id/security/audit` | 触发混合安全与公司内部合规审计（越权矩阵 + 加解密脱敏 + 企业规范），持久化 `SecurityAuditRun` |
| Security | `GET` | `/projects/:id/security/runs` | 列出项目历史安全与合规审计运行记录（按时间倒序） |
| Security | `GET` | `/security/runs/:runId` | 获取单次 `SecurityAuditRun` 全量发现、越权矩阵、加解密摘要与分域得分 |
| Security | `POST` | `/security/runs/:runId/findings/:ruleCode/create-defect` | 将指定失败/告警安全发现一键去重转化为 `Defect` 并接入防复发闭环 |
| Evidence | `GET` | `/evidences/:evidenceId/file` | 流式读取截图 PNG、录屏 WebM 或 JSON 证据文件 |
| Coverage | `GET` | `/projects/:id/coverage` | 获取最新 14 维覆盖快照、趋势历史与盲区清单 |
| Coverage | `POST` | `/projects/:id/coverage/fill-blind-spots` | 针对覆盖盲区一键生成并编译补测 DSL 用例 |
| Evolution | `GET` | `/projects/:id/evolution` | 获取缺陷模式库、变异评测与基准评测历史 |
| Evolution | `POST` | `/projects/:id/mutation-runs` | 触发业务语义变异自评估 |
| Evolution | `POST` | `/projects/:id/benchmark-runs` | 触发 10 类植入缺陷基准评测并持久化 |
| Gate | `GET` | `/projects/:id/release-decisions` | 查询历史发布门禁裁决记录 |
| Gate | `POST` | `/projects/:id/release-check` | 实时执行发布门禁评估（`ALLOW`/`WARN`/`BLOCK`） |
| Report | `GET` | `/projects/:id/report/export` | 导出自包含质量与门禁评估报告（`markdown` 或 `html`） |
| Risks | `GET` | `/projects/:id/risks` | 获取 `RiskEngine` 排序后的高风险业务热点 Top 榜单 |
| System | `GET` | `/system/models` | 查询中文化 Model Gateway 三层路由状态、当前激活配置、Provider 与 Token 预算用量 |
| System | `GET` | `/system/model-configs` | 列出所有持久化模型配置（仅返回脱敏密钥）、7 大 OpenAI 兼容预设与实时运行态 |
| System | `POST` | `/system/model-configs` | 新增 AES-256-GCM 加密的 OpenAI 兼容模型配置（可选 `isActive: true` 立即热生效） |
| System | `PUT` | `/system/model-configs/:id` | 更新模型配置（留空 `apiKey` 自动保留已加密密钥），若处于激活态则立即热刷新网关 |
| System | `DELETE` | `/system/model-configs/:id` | 删除指定模型配置；若删除当前激活配置则自动切回本地确定性启发式引擎 |
| System | `POST` | `/system/model-configs/:id/activate` | 原子启用指定模型配置并零重启热加载至 `defaultModelGateway` |
| System | `POST` | `/system/model-configs/deactivate-remote` | 停用所有远程模型配置并一键切换回本地确定性启发式引擎 |
| System | `POST` | `/system/model-configs/test` | 实时探测 OpenAI 兼容 `/chat/completions` 连通性与延迟（支持按 `configId` 或表单临时测试） |
| System | `GET` | `/system/agents` | 查询全部 13 逻辑 Agent 角色中文权限矩阵与 7 套中文化 Testing Skills 清单 |
| Docs | `GET` | `/docs/openapi.json` | 获取原生 OpenAPI 3.0.3 规范 JSON |

---

## 3. 健康检查与质量驾驶舱（Health & Cockpit）

### `GET /api/v1/health`

```bash
curl -s http://127.0.0.1:4800/api/v1/health | jq .
```

```json
{
  "success": true,
  "data": {
    "status": "ok",
    "db": "up",
    "redis": "up",
    "dbLatencyMs": 4,
    "redisLatencyMs": 1,
    "timestamp": "2026-12-09T01:45:00.000Z"
  }
}
```

### `GET /api/v1/cockpit/summary?projectId=<id-or-slug>`

返回质量驾驶舱聚合视图（项目概览、最新发布门禁、缺陷严重度分布、14 维覆盖最新快照、近期测试运行、规则漂移数、**`securityOverview` 最新安全合规得分/裁决/失败项统计**以及 **`historicalDefectCount` 历史缺陷总数**）。

```bash
curl -s "http://127.0.0.1:4800/api/v1/cockpit/summary?projectId=projectpilot-finops" | jq .
```

---

## 4. 项目接入与认知分析（Projects & Analysis）

### `GET /api/v1/projects` / `GET /api/v1/projects/:id`

列出所有项目或查看指定项目详情及 `_count`（`features`、`businessRules`、`testCases`、`testRuns`、`defects`、`knowledgeNodes`）。

### `POST /api/v1/projects`

通过 `profileYaml` 或 `profileJson` 注册/更新被测项目及其 `repositories`、`environments`。

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects \
  -H "Content-Type: application/json" \
  -d '{
    "profileYaml": "version: \"1.0\"\nproject:\n  name: \"Demo App\"\n  slug: \"demo-app\"\nendpoints:\n  - id: \"web\"\n    name: \"Web\"\n    kind: \"web\"\n    baseUrl: \"http://127.0.0.1:3000\"\n"
  }' | jq .
```

### `POST /api/v1/projects/:id/analyze`

触发全量多语言静态/语义扫描（Engine ①）+ 7 大业务建模与漂移检测（Engine ②）+ 风险评分 + 初始 14 维覆盖快照。

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/analyze \
  -H "Content-Type: application/json" \
  -d '{ "full": true, "gitBaseRef": "HEAD~1" }' | jq .
```

---

## 5. 业务地图、7 大模型与规则审阅（Business Map & Rules）

### `GET /api/v1/projects/:id/business-map`

返回知识图谱（分页节点/边）与功能健康地图（`VERIFIED | HAS_DEFECTS | UNCONFIRMED_RULE | BLIND_SPOT`）。

### `GET /api/v1/projects/:id/business-models`

返回 `{ entities, stateMachines, permissionPolicies, features }` 四大业务模型明细。

### `GET /api/v1/projects/:id/business-rules`

支持查询过滤参数：
- `modelSide`: `EXPECTED` | `ACTUAL`
- `approvalStatus`: `DRAFT` | `PENDING_REVIEW` | `APPROVED` | `REJECTED` | `DEPRECATED`
- `driftStatus`: `IN_SYNC` | `DRIFT_DETECTED` | `DRIFTED` | `CONFLICT`
- `trustLevel`: `AUTHORITATIVE` | `HIGH` | `MEDIUM` | `LOW` | `UNVERIFIED`

```bash
curl -s "http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/business-rules?driftStatus=DRIFT_DETECTED" | jq .
```

### `PATCH /api/v1/business-rules/:ruleId/approve`

人工审阅确认规则：

```bash
curl -s -X PATCH http://127.0.0.1:4800/api/v1/business-rules/<ruleId>/approve \
  -H "Content-Type: application/json" \
  -d '{ "approvedBy": "qa-lead", "note": "已与需求手册核对确认" }' | jq .
```

---

## 6. Unified Test DSL 校验、编译与测试资产管理（Test Assets & DSL）

### `POST /api/v1/dsl/validate` 与 `POST /api/v1/dsl/compile`

请求体兼容 `{ dslYaml }`, `{ dsl }`, `{ dslJson }`, `{ content }`；`/compile` 额外支持 `options`（`strictBindings`、`policy`、`maxBudget`）。

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/dsl/compile \
  -H "Content-Type: application/json" \
  -d '{
    "dslYaml": "id: \"SMOKE-01\"\nversion: \"1.0\"\nname: \"Health Check\"\npriority: \"P0\"\nsteps:\n  - id: \"s1\"\n    action: \"api.get\"\n    params:\n      path: \"/actuator/health\"\n    saveAs: \"res\"\nassertions:\n  - id: \"a1\"\n    type: \"equals\"\n    layer: \"API\"\n    priority: \"P0\"\n    target: \"${res.statusCode}\"\n    expected: 200\n"
  }' | jq '{ compiled: .data.compiled, hash: .data.frozenExpectationHash, runners: .data.requiredRunners }'
```

### 测试用例 CRUD、自动生成与单条试跑

| 端点 | 请求体 / 查询参数 | 响应摘要 |
| :--- | :--- | :--- |
| `GET /api/v1/projects/:id/test-cases` | `?strategy=&priority=&status=` | 用例数组（含 `assertions` 与 `feature`） |
| `POST /api/v1/projects/:id/test-cases/generate` | `{ strategies?, prompt?, diffBaseRef? }` | 生成数量与编译落库用例清单 |
| `POST /api/v1/projects/:id/test-cases` | `{ dslYaml, code?, name?, description? }` | 编译计算 SHA-256 并创建/Upsert `TestCase` + `TestAssertion` |
| `PUT /api/v1/test-cases/:caseId` | `{ dslYaml, name?, description? }` | 重新编译、递增 `version`、刷新 `frozenExpectationHash` |
| `DELETE /api/v1/test-cases/:caseId` | — | `{ deleted: true }` |
| `POST /api/v1/test-cases/:caseId/run` | 可选 `{ environment? }` | 实时运行单条用例，返回 `{ runId, execution, verdict, stepExecutions, oracleSummary, evidenceUrls }` |

```bash
# 单条用例实时试跑（适合在控制台编辑器修改 YAML 后立刻验证）
curl -s -X POST http://127.0.0.1:4800/api/v1/test-cases/<caseId>/run | jq '.data | { verdict, runId, passedCount: .oracleSummary.passedCount }'
```

---

## 7. 自主测试执行与实时 SSE 事件流（Test Runs & SSE）

### `GET /api/v1/projects/:id/test-runs` & `POST /api/v1/projects/:id/test-runs`

发起一次自主测试运行（支持 `FULL`、`SMOKE`、`REGRESSION`、`EXPLORATORY`、`CHANGE_IMPACT`、`SECURITY`、`CHAOS`、`AI_EVAL`、`PROMPT_DRIVEN`）：

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/test-runs \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "PROMPT_DRIVEN",
    "prompt": "重点验证双口径核算一致性与权限隔离",
    "maxCases": 15
  }' | jq .
```

### `GET /api/v1/test-runs/:runId`

返回完整运行详情：`executions[]`（含 `stepExecutions`、8 层 `oracleSummaryJson`、`frozenHashVerified`）、`events[]`、`evidences[]`、`defects[]`；对于自主探索运行，同时返回 `explorationGraph: { states, transitions, anomalies }` 供控制台渲染 ECharts 探索状态图。

### `GET /api/v1/test-runs/:runId/stream`（Server-Sent Events）

连接后自动回放历史 `ExecutionEvent`，并持续通过 Redis Pub/Sub 推送实时进度与 15 秒心跳：

```bash
curl -N -H "Accept: text/event-stream" \
  http://127.0.0.1:4800/api/v1/test-runs/<runId>/stream
```

事件格式示例：

```text
event: execution-event
data: {"id":"evt_01","testRunId":"run_xxx","eventType":"STEP_COMPLETED","source":"api-runner","level":"INFO","message":"GET /company-api/finops/report/summary -> 200 (18ms)","timestamp":"2026-12-09T01:46:10.120Z"}

: heartbeat 1765244785000

event: run-complete
data: {"runId":"run_xxx","status":"COMPLETED"}
```

---

## 8. 历史缺陷记忆库、人工录入/导入、分诊复现、模式管理与证据流（Defects & Patterns）

### `GET /api/v1/projects/:id/defects?source=&severity=&status=&category=`

查询项目缺陷列表（附带 `evidenceUrls[]`、`regressionTestCase`、去重计数 `occurrenceCount` 以及历史缺陷字段 `source`/`reportedBy`/`affectedModule`/`preventionRule`/`occurredAt`）。支持新增来源过滤参数 `source=AUTO|MANUAL|IMPORTED`。

### `POST /api/v1/projects/:id/defects`（人工录入历史缺陷 + 三步防复发闭环）

录入单条历史缺陷复盘或人工发现的问题，并按开关自动触发 **① 沉淀 `DefectPattern` → ② 编译永久回归用例 `REG_*`（SHA-256 冻结哈希 + `isRegression: true`）→ ③ 全项目同类风险扫描 `HOM_*`**。

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/defects \
  -H "Content-Type: application/json" \
  -d '{
    "title": "合同跨部门重复创建同编号漏洞（Core V28 历史缺陷防复发）",
    "category": "DATA_INTEGRITY",
    "severity": "HIGH",
    "status": "FIXED",
    "source": "MANUAL",
    "reportedBy": "qa-lead",
    "affectedModule": "contract-management",
    "affectedEndpoint": "/company-api/finops/contracts/list",
    "occurredAt": "2026-11-18",
    "expectedBehavior": "同一公司下合同编号全局唯一，跨部门重复创建应返回冲突拒绝",
    "actualBehavior": "历史版本仅在单部门查重导致跨部门重复写入",
    "rootCause": "查重误带入 deptId 且缺少公司维度唯一约束",
    "preventionRule": "公司级业务编码必须在公司维度唯一并保持只读回归断言",
    "autoCreatePattern": true,
    "autoGenerateRegression": true,
    "autoHomologousScan": true
  }' | jq '.data | { deduplicated, defectId: .defect.id, pattern: .defectPattern.signature, regressionCode: .regressionTestCase.code, homologousCount: (.homologousCases | length) }'
```

响应 `data` 结构：`{ defect, defectPattern, regressionTestCase, homologousCases, deduplicated }`。

### `POST /api/v1/projects/:id/defects/import`（历史缺陷批量导入）

支持直接传入 `{ items: ManualDefectInput[], defaultSource?, defaultReportedBy? }` 或 `{ format: "json" | "yaml", content: string }`，对每条记录自动执行指纹去重与防复发闭环，返回 `{ total, imported, deduplicated, patternsCreated, regressionCasesGenerated, homologousCasesGenerated, defects }`：

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/defects/import \
  -H "Content-Type: application/json" \
  -d '{
    "format": "json",
    "content": "[{\"title\":\"毛利率分母为零溢出500\",\"category\":\"BUSINESS_RULE_VIOLATION\",\"severity\":\"HIGH\",\"status\":\"FIXED\",\"affectedModule\":\"profit-report\",\"preventionRule\":\"所有财务比率必须具备分母为0回归保护\"}]"
  }' | jq '.data | { total, imported, deduplicated, patternsCreated, regressionCasesGenerated }'
```

### `GET /api/v1/projects/:id/defects/prevention-summary`（历史缺陷防复发闭环统计）

返回当前项目防复发闭环聚合指标：
`{ totalHistoricalDefects, autoDefects, manualDefects, importedDefects, activePatterns, manualPatterns, regressionCasesCount, regressionVerifiedPassRate, homologousCasesCount, recentManualDefects }`。

```bash
curl -s http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/defects/prevention-summary | jq '.data'
```

### `GET /api/v1/defects/:defectId`

返回完整的 **18 字段证据链**（`evidenceChain`: `expectedBehavior`、`actualBehavior`、`rawSteps`、`shrunkReproDsl`、`screenshotUri`、`videoUri`、`apiTrace`、`dbDiff`、`serverLogSnippet`、`traceId`、`suspectedCode`、`rootCause`、`confidence`、`regressionTestCaseId`、`reproducedVerified`、`reproCommand`、`affectedActors`、`evidenceUris`）、历史防复发字段（`source`、`reportedBy`、`affectedModule`、`preventionRule`、`occurredAt`）与可下载 `evidenceLinks[]`。

### `PATCH /api/v1/defects/:defectId`（缺陷分诊流转）

合法 `status`：`OPEN` | `CONFIRMED` | `IN_PROGRESS` | `FIXED` | `FALSE_POSITIVE` | `WONT_FIX` | `DUPLICATE`。

```bash
curl -s -X PATCH http://127.0.0.1:4800/api/v1/defects/<defectId> \
  -H "Content-Type: application/json" \
  -d '{
    "status": "CONFIRMED",
    "severity": "CRITICAL",
    "assignee": "finops-rbac-owner",
    "triageNote": "已确认 t_sys_role id=4 授予了多余写权限，排期修复"
  }' | jq .
```

### `POST /api/v1/defects/:defectId/reverify`（一键复现 / 回归验证）

自动执行缺陷关联的 `regressionTestCaseId`（或即时编译 `shrunkReproDsl`）针对真实目标环境重跑，更新 `reproducedVerified` 并返回 `{ defect, verdict, passed, executionId, assertionResults, autoSuggestedStatus }`。

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/defects/<defectId>/reverify | jq '.data | { verdict, passed, autoSuggestedStatus }'
```

### `POST /api/v1/projects/:id/defects/homologous-scan`（全项目同类风险扫描）

基于指定 `category`（如 `SECURITY_PERMISSION`、`DATA_INTEGRITY`）扫描知识图谱同类高危端点并批量生成防漏测探针用例：

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/defects/homologous-scan \
  -H "Content-Type: application/json" \
  -d '{ "category": "SECURITY_PERMISSION" }' | jq '.data | { targetsCount: (.targets | length), generatedCount }'
```

### 防复发缺陷模式库 CRUD（`POST/PATCH/DELETE /defect-patterns`）

| 端点 | 请求体 | 行为与约束说明 |
| :--- | :--- | :--- |
| `POST /api/v1/projects/:id/defect-patterns` | `{ name, signature?, category, description?, rootCauseTemplate?, preventionRule?, enabled?, keywords?, affectedModules?, severityDefault? }` | 创建自定义防复发缺陷模式（默认 `source: "MANUAL"`, `enabled: true`） |
| `PATCH /api/v1/defect-patterns/:patternId` | `{ name?, description?, rootCauseTemplate?, preventionRule?, enabled?, metadata? }` | 编辑防复发规则或切换启停状态，自动递增 `version` |
| `DELETE /api/v1/defect-patterns/:patternId` | — | 删除自定义模式并返回 `{ deleted: true }`；若目标为内置 `source === "CANONICAL"` 模式则返回 HTTP `400` 保护 |

```bash
# 新增自定义防复发缺陷模式
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/defect-patterns \
  -H "Content-Type: application/json" \
  -d '{
    "name": "跨部门合同编号唯一性缺失模式",
    "signature": "PAT_MANUAL_CONTRACT_NO_UNIQUE",
    "category": "DATA_INTEGRITY",
    "rootCauseTemplate": "业务单据查重误限定于子部门作用域",
    "preventionRule": "所有公司级唯一单据必须校验公司维度唯一索引与并发防重"
  }' | jq '.data | { id, signature, source, enabled }'

# 启停或修改模式
curl -s -X PATCH http://127.0.0.1:4800/api/v1/defect-patterns/<patternId> \
  -H "Content-Type: application/json" \
  -d '{ "enabled": false }' | jq '.data | { id, enabled, version }'

# 删除自定义模式（内置 CANONICAL 模式禁止删除）
curl -s -X DELETE http://127.0.0.1:4800/api/v1/defect-patterns/<patternId> | jq .
```

### `GET /api/v1/evidences/:evidenceId/file`（证据文件流）

按真实 MIME（`image/png`、`video/webm`、`application/json` 等）流式输出截图与追踪文件，自动附带 `Cache-Control: public, max-age=60`：

```bash
curl -sI http://127.0.0.1:4800/api/v1/evidences/<evidenceId>/file
```

---

## 9. 安全与企业内部合规测试中心（Security & Corporate Compliance）

> 完整原理、14 条内置基线条款、三大支柱与自定义规则 JSON 模板请参见 [安全合规与历史缺陷防复发指南](./security-and-historical-defects.md)。

### `GET /api/v1/projects/:id/security/rules`（查询规范库 / 自动播种 14 条内置基线）

返回项目下全部安全与企业合规规范（按 `builtIn DESC, domain ASC, code ASC` 排序）。若项目尚无规范记录，首次请求将**自动幂等播种全部 14 条内置规范**（`SEC-PRIV-001..004`、`SEC-CRYPTO-001..003`、`SEC-PRIVACY-001`、`SEC-CORP-001..005`、`SEC-AI-001`）。

```bash
curl -s http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/security/rules | jq '.data | length'
# 输出: 14 (及之后新增的自定义规范总数)
```

### `POST /api/v1/projects/:id/security/rules`（新增自定义公司内部规范）

按 `SecurityComplianceRuleInputSchema` 校验并落库自定义规范（`builtIn: false`, `enabled: true`）。支持 `domain`（`PRIVILEGE_ESCALATION | CRYPTO_STANDARD | DATA_PRIVACY | CORPORATE_GOVERNANCE | API_SECURITY | AI_SECURITY`）与 `checkKind`（`RBAC_MATRIX | CRYPTO_STATIC | CRYPTO_RUNTIME | PII_SCAN | SQL_SCHEMA | HTTP_HEADER_RUNTIME | CODE_REGEX | CUSTOM`）。

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/security/rules \
  -H "Content-Type: application/json" \
  -d '{
    "code": "CORP-CODE-101",
    "name": "禁止生产代码直接调用 printStackTrace 输出原始堆栈",
    "domain": "CORPORATE_GOVERNANCE",
    "checkKind": "CODE_REGEX",
    "severity": "MEDIUM",
    "standardRef": "公司后端安全研发规范 §4.2",
    "description": "避免异常堆栈绕过脱敏日志框架直接输出敏感字段",
    "configJson": {
      "pattern": "\\be\\.printStackTrace\\(",
      "fileExtensions": [".java"],
      "maxAllowedMatches": 0
    },
    "remediation": "统一改用 SLF4J 结构化脱敏日志输出"
  }' | jq '.data | { id, code, builtIn, enabled }'
```

### `PATCH /api/v1/security/rules/:ruleId` 与 `DELETE /api/v1/security/rules/:ruleId`

- `PATCH`：支持更新 `name`、`domain`、`checkKind`、`severity`、`standardRef`、`description`、`configJson`、`remediation`、`enabled`，每次修改自动递增 `version`。
- `DELETE`：删除自定义规范并返回 `{ deleted: true }`；**若目标为 `builtIn: true` 的 14 条内置基线规范，返回 HTTP `400`**（内置规范不可删除，可通过 `PATCH { "enabled": false }` 停用）。

```bash
# 停用或修改某条规范
curl -s -X PATCH http://127.0.0.1:4800/api/v1/security/rules/<ruleId> \
  -H "Content-Type: application/json" \
  -d '{ "enabled": false }' | jq '.data | { id, code, enabled, version }'

# 删除自定义规范
curl -s -X DELETE http://127.0.0.1:4800/api/v1/security/rules/<ruleId> | jq .
```

### `POST /api/v1/projects/:id/security/audit`（执行混合安全与公司内部合规审计）

加载项目 `TargetProfile`、代码仓库路径与全部 `enabled: true` 规范，自动完成多角色登录态认证、静态代码/SQL 规范扫描、实时越权矩阵与 PII/Cookie 探测以及只读数据库口令格式抽样，最终持久化并返回完整的 `SecurityAuditRun` 记录。

请求体参数（均可选）：
- `domains?: SecurityDomain[]` — 限定本次审计的合规域（省略则执行全部已启用域）
- `createDefectsOnCritical?: boolean` — 默认 `false`；设为 `true` 时自动为 `CRITICAL` 级失败发现创建去重 `Defect`

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/security/audit \
  -H "Content-Type: application/json" \
  -d '{
    "domains": ["PRIVILEGE_ESCALATION", "CRYPTO_STANDARD", "DATA_PRIVACY", "CORPORATE_GOVERNANCE", "API_SECURITY", "AI_SECURITY"],
    "createDefectsOnCritical": false
  }' | jq '.data | { id, verdict, complianceScore, totalChecks, passedChecks, warningChecks, failedChecks }'
```

### `GET /api/v1/projects/:id/security/runs` 与 `GET /api/v1/security/runs/:runId`

- `GET /projects/:id/security/runs`：按时间倒序列出该项目历史 `SecurityAuditRun` 列表。
- `GET /security/runs/:runId`：获取单次审计完整详情，包含 `findingsJson`（逐条规则证据、文件行号、接口状态码与修复建议）以及 `summaryJson`（`domainSummaries`、`matrix` 越权矩阵单元格列表、`cryptoSummary` 合规算法/弱加密/硬编码/Cookie/只读库口令摘要）。

```bash
curl -s http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/security/runs | jq '.data[0] | { id, verdict, complianceScore, createdAt }'
curl -s http://127.0.0.1:4800/api/v1/security/runs/<runId> | jq '.data | { verdict, complianceScore, findingsCount: (.findingsJson | length) }'
```

### `POST /api/v1/security/runs/:runId/findings/:ruleCode/create-defect`（安全发现一键转缺陷）

将某次 `SecurityAuditRun` 中指定 `ruleCode` 的失败或告警发现一键去重转化为持久化 `Defect`（`category: "SECURITY_PERMISSION"`、`source: "AUTO"`，附带完整脱敏证据、定位路径与修复建议），便于进入分诊、复验与防复发回归闭环：

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/security/runs/<runId>/findings/SEC-PRIV-001/create-defect | jq '.data.defect | { id, title, severity, status, category }'
```

---

## 10. 14 维覆盖分析与一键盲区补测（Coverage）

### `GET /api/v1/projects/:id/coverage`

返回 `{ latest, history, blindSpots }`，其中 `latest` 包含全部 14 个覆盖指标、`overallScore`、`blindSpotsJson` 与 `detailsJson`（含功能健康地图）。

### `POST /api/v1/projects/:id/coverage/fill-blind-spots`

读取当前最新覆盖快照的优先盲区列表，调用 `TestGenerationEngine.generateForBlindSpots` 自动生成并编译针对性认证 DSL 用例：

```bash
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/coverage/fill-blind-spots \
  -H "Content-Type: application/json" \
  -d '{ "maxCases": 6 }' | jq '.data | { generatedCount, codes: [.testCases[].code] }'
```

---

## 11. 质量进化、变异自评、基准评测与发布门禁（Evolution & Release Gate）

| 端点 | 说明与示例 |
| :--- | :--- |
| `GET /api/v1/projects/:id/evolution` | 返回 `{ defectPatterns, mutationRuns, benchmarkRuns }` |
| `POST /api/v1/projects/:id/mutation-runs` | 触发业务语义变异自评估，请求体可选 `{ targetScope }` |
| `POST /api/v1/projects/:id/benchmark-runs` | 运行 10 类植入缺陷基准评测（`qaq/benchmark/`）并持久化 `BenchmarkRun` |
| `GET /api/v1/projects/:id/release-decisions` | 获取近期发布门禁历史（最多 30 条） |
| `POST /api/v1/projects/:id/release-check` | 实时计算 `ALLOW` / `WARN` / `BLOCK` 决策并落库，可选 `{ testRunId }` |

```bash
# 触发变异自评 + 10 类基准评测 + 发布门禁裁决
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/mutation-runs | jq '.data.mutationScore'
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/benchmark-runs | jq '.data | { currentScore, passed }'
curl -s -X POST http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/release-check | jq '.data | { verdict, qualityScore, riskScore, reasons }'
```

---

## 12. 报告导出、风险热点与系统自省（Report, Risks & System）

### `GET /api/v1/projects/:id/report/export?format=markdown|html`

生成包含 KPI、知识图谱规模、7 大业务模型与漂移、运行汇总、14 维覆盖表、变异得分、基准结果、去重缺陷证据链（含最小复现 DSL）、**安全与企业合规评估（最新 `SecurityAuditRun` 三支柱得分与严重发现）**、**历史缺陷防复发统计**及最终门禁裁决的自包含报告附件：

```bash
# 导出独立可离线打开的 HTML 质量报告
curl -sL "http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/report/export?format=html" \
  -o aqa-report-finops.html

# 导出 Markdown 报告（适合直接贴入 PR/发布评审文档）
curl -sL "http://127.0.0.1:4800/api/v1/projects/projectpilot-finops/report/export?format=markdown" \
  -o aqa-report-finops.md
```

### `GET /api/v1/projects/:id/risks`

调用 `RiskEngine.scoreProjectRisks(project.id)`，返回 `{ overallRiskScore, overallRiskLevel, topRisks, rankedItems }`。

### `GET /api/v1/system/models`

实时查看全中文化的 Model Gateway 3 层模型路由（`强推理层 REASONING` / `经济快速层 ECONOMICAL` / `视觉多模态层 VISION`）、4 大供应商中文名称、当前激活模式与配置元数据（`activeModeLabel`、`activeConfigName`、`activeBaseUrl`、`activeRuntime`、`savedConfigsCount`）以及 Token 预算统计：

```bash
curl -s http://127.0.0.1:4800/api/v1/system/models | jq '.data | { mode, activeModeLabel, activeConfigName, savedConfigsCount, tiers: [.tiers[] | { tier, label, model }] }'
```

### 模型配置中心（OpenAI 兼容模型持久化与零重启热切换）

基于 PostgreSQL 第 30 张表 `ModelProviderConfig` 与 Node 原生 **AES-256-GCM** 加密存储 API Key，所有公开接口**绝不回传 `apiKeyEncrypted` 或明文密钥**（仅暴露 `apiKeyMasked` 与 `hasApiKey`），服务重启后自动在 `onModuleInit` 恢复已激活配置：

| 端点 | 请求体 / 说明 | 响应摘要 |
| :--- | :--- | :--- |
| `GET /api/v1/system/model-configs` | — | `{ configs, presets (7 套中文预设), activeConfigId, activeRuntime }` |
| `POST /api/v1/system/model-configs` | `{ name, providerKind?, baseUrl, apiKey?, reasoningModel, economicalModel, visionModel, extraHeadersJson?, timeoutMs?, maxTotalTokens?, fallbackToLocal?, enabled?, isActive? }` | 创建并加密保存配置；`isActive: true` 时原子停用其他配置并立即热加载 |
| `PUT /api/v1/system/model-configs/:id` | 同创建字段（`apiKey` 省略或留空时自动保留已加密密钥） | 更新配置，若当前为激活配置则立即热刷新 `defaultModelGateway` |
| `DELETE /api/v1/system/model-configs/:id` | — | `{ deleted: true, id }`；删除当前激活配置时自动回退至本地启发式引擎 |
| `POST /api/v1/system/model-configs/:id/activate` | — | 原子启用指定配置并热重载网关，返回脱敏配置 DTO |
| `POST /api/v1/system/model-configs/deactivate-remote` | — | 停用全部远程配置并切回本地确定性启发式引擎 |
| `POST /api/v1/system/model-configs/test` | `{ configId?, tier?, baseUrl?, apiKey?, model?, extraHeaders?, timeoutMs? }` | 轻量探测 `/chat/completions`，返回 `{ ok, statusCode?, latencyMs, model, endpoint, replyPreview?, message }`；传入 `configId` 时自动持久化最近测试结果 |

```bash
# 1. 查询预设模板与已保存配置
curl -s http://127.0.0.1:4800/api/v1/system/model-configs | jq '.data | { activeConfigId, presetCount: (.presets | length) }'

# 2. 创建并立即热启用 DeepSeek OpenAI 兼容配置
curl -s -X POST http://127.0.0.1:4800/api/v1/system/model-configs \
  -H "Content-Type: application/json" \
  -d '{
    "name": "DeepSeek 生产网关",
    "providerKind": "openai",
    "baseUrl": "https://api.deepseek.com/v1",
    "apiKey": "sk-your-key-here",
    "reasoningModel": "deepseek-reasoner",
    "economicalModel": "deepseek-chat",
    "visionModel": "deepseek-chat",
    "isActive": true
  }' | jq '.data | { id, name, apiKeyMasked, hasApiKey, isActive }'

# 3. 连通性实时测试（自动复用已加密密钥）
curl -s -X POST http://127.0.0.1:4800/api/v1/system/model-configs/test \
  -H "Content-Type: application/json" \
  -d '{ "configId": "<configId>", "tier": "ECONOMICAL" }' | jq '.data'

# 4. 一键切回本地确定性启发式引擎
curl -s -X POST http://127.0.0.1:4800/api/v1/system/model-configs/deactivate-remote | jq '.data'
```

### `GET /api/v1/system/agents`

实时查看全部 **13 逻辑 Agent 角色**的完整中文化元数据（`displayName`、`description`、`tierLabel`、`permissionLabels`、`forbiddenPermissionLabels`、`readOnly`、`independentExecution`、`frozenExpectationLocked`）及从 `qaq/skills/` 加载的 **7 套中文化 Testing Skills**（含中文 `name`、`description`、`applicableRoleLabels`）：

```bash
curl -s http://127.0.0.1:4800/api/v1/system/agents | jq '.data.summary'
# 输出示例: { "totalAgents": 13, "totalSkills": 7, "allFrozenExpectationLocked": true }
```

### `GET /api/v1/docs/openapi.json`

获取原生未包裹的 OpenAPI 3.0.3 JSON 规范：

```bash
curl -s http://127.0.0.1:4800/api/v1/docs/openapi.json | jq '{ openapi, title: .info.title, pathCount: (.paths | keys | length) }'
```

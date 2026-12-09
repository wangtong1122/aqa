# Unified Test DSL v1.0 完整参考手册

> **Unified Test DSL** 是 AQA 平台用于描述跨端（Web/H5/API/DB/并发/混沌/安全/AI）测试场景与不可篡改验证预期的统一声明式语言（支持 YAML 与 JSON 格式）。  
> 源码规范定义于 `packages/test-dsl/src/schema.ts`、`packages/dsl-compiler/src/compiler.ts`、`packages/runner-sdk/src/template.ts` 与 `engines/oracle/src/index.ts`。  
> 返回首页：[README.md](../README.md) · 相关参考：[架构与引擎设计](./architecture.md) · [API 参考](./api-reference.md)

---

## 目录

- [1. 顶层 Schema 结构](#1-顶层-schema-结构)
- [2. 全部 14 个动作命名空间与参数表](#2-全部-14-个动作命名空间与参数表)
- [3. `${var.path}` 模板插值与变量作用域规则](#3-varpath-模板插值与变量作用域规则)
- [4. Test Oracle 断言类型全表](#4-test-oracle-断言类型全表)
- [5. SHA-256 `frozenExpectationHash` 编译与防篡改流程](#5-sha-256-frozenexpectationhash-编译与防篡改流程)
- [6. 四大生产级可复用 YAML 配方（Recipes）](#6-四大生产级可复用-yaml-配方recipes)

---

## 1. 顶层 Schema 结构

一个合法的 Unified Test DSL 文档由 `TestDslDocumentSchema`（Zod 强校验）定义：

| 顶层字段 | 类型 | 必填 | 默认值 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| `id` | `string` | 是 | — | 用例唯一编码（如 `FINOPS-INV-01`），非空字符串 |
| `version` | `string` | 否 | `"1.0"` | DSL Schema 版本号 |
| `name` | `string` | 是 | — | 用例名称（展示于控制台、CLI 与报告） |
| `description` | `string` | 否 | — | 业务场景、测试目的与预期说明 |
| `tags` | `string[]` | 否 | `[]` | 分类标签（如 `["p0-invariant", "rbac", "db-oracle"]`） |
| `strategy` | `GenerationStrategy` | 否 | — | 9 大规范策略之一：`EQUIVALENCE_BOUNDARY` \| `DECISION_TABLE` \| `STATE_TRANSITION` \| `PROPERTY_BASED` \| `WORKFLOW_JOURNEY` \| `CONTRACT_SCHEMA` \| `SECURITY_ABUSE` \| `CONCURRENCY_CHAOS` \| `AI_EXPLORATORY` |
| `priority` | `OraclePriority` | 否 | `"P1"` | 用例优先级：`P0`（阻断级）/ `P1`（重要级）/ `P2`（常规级） |
| `requirements` | `string[]` | 否 | `[]` | 关联需求编码列表（纳入 SHA-256 冻结预期哈希与覆盖率计算） |
| `rules` | `string[]` | 否 | `[]` | 关联业务规则编码列表（纳入 SHA-256 冻结预期哈希与覆盖率计算） |
| `environment` | `string \| object` | 否 | — | 引用 `TargetProfile` 环境名（如 `"local-demo"`），或内联 `{ name, baseUrl?, apiBaseUrl?, readOnly?, headers?, variables? }` |
| `budget` | `TestBudget` | 否 | 见下表 | 单条用例执行资源上限控制 |
| `actors` | `TestActorRef[]` | 否 | `[]` | 声明参与本用例的角色：`{ id, role, tenantId?, authStrategy?, permissions?, credentials? }` |
| `fixtures` | `TestFixtureSpec[]` | 否 | `[]` | 声明测试夹具：`{ id, type, source?, scope: "test"\|"suite"\|"run", data, cleanup: true }` |
| `variables` | `Record<string, unknown>` | 否 | `{}` | 用例级初始静态变量字典 |
| `steps` | `TestStep[]` | **是** | — | 执行步骤列表（至少 1 步，支持嵌套控制流） |
| `assertions` | `TestAssertionSpec[]` | 否 | `[]` | 独立 Test Oracle 冻结断言列表（建议 P0 用例至少包含 1 条显式断言） |
| `cleanup` | `TestStep[]` | 否 | `[]` | 无论执行成功或失败均尝试执行的清理步骤 |
| `metadata` | `Record<string, unknown>` | 否 | `{}` | 附加元信息（如缺陷指纹、最小化前后步数统计） |

### `budget` 默认上限配置

| 字段 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `maxDurationMs` | `120000` | 单用例最大总耗时（毫秒） |
| `maxSteps` | `200` | 编译展开后最大步骤总数（含 `repeat` / `generate` 倍增） |
| `maxRequests` | `100` | 预估最大网络/浏览器/AI 请求数 |
| `maxRetries` | `2` | 步骤默认最大重试次数 |
| `maxConcurrency` | `8` | `parallel` 并发分支上限 |
| `maxCostUsd` | 可选 | 单用例大模型调用成本上限（美元） |

### 通用步骤字段（`TestStep`）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `string` | 步骤唯一标识（同用例内严禁重复，否则报 `DUPLICATE_STEP_ID`） |
| `name` / `description` | `string` | 可选步骤标题与描述 |
| `action` | `string` | 必须匹配 14 个合法动作命名空间之一 |
| `actor` | `string` | 执行该步骤所使用的已声明 Actor ID（自动附加对应 Cookie / Bearer Token / 默认请求头） |
| `params` | `Record<string, unknown>` | 传给 Runner 的动作参数（默认 `{}`，支持 `${var.path}` 插值） |
| `saveAs` | `string` | 将步骤 `output` 绑定为上下文变量（标识符正则 `^[a-zA-Z_][a-zA-Z0-9_]*$`） |
| `extract` | `Record<string, string>` | 从步骤输出按路径抽取多个子变量并注册至作用域 |
| `timeoutMs` | `number` | 单步超时（默认 `min(30000, budget.maxDurationMs)`） |
| `retries` | `number` | 单步重试次数（覆写 `budget.maxRetries`） |
| `continueOnError` | `boolean` | 为 `true` 时步骤失败不中断后续步骤，交由末尾 Oracle 综合裁决 |
| `when` | `string` | 条件表达式（支持 `===`, `!==`, `>`, `>=`, `<`, `<=` 或布尔路径），为假时跳过该步 |

---

## 2. 全部 14 个动作命名空间与参数表

`packages/test-dsl/src/schema.ts` 定义了 **9 个带前缀命名空间**（`browser.*`、`api.*`、`database.*`、`fixture.*`、`actor.*`、`network.*`、`service.*`、`event.*`、`assert.*`）与 **5 个特殊控制/评测动作**（`parallel`、`repeat`、`generate`、`wait.until`、`ai.evaluate`），共 **14 个命名空间**。

### 2.1 `browser.*` — 真实浏览器交互 (`browser-runner`, Playwright)

| 动作 | 关键 `params` 参数 | 返回 `output` 摘要 |
| :--- | :--- | :--- |
| `browser.goto` | `url` / `path` (必填), `waitUntil` (`"load"\|"domcontentloaded"\|"networkidle"`) | `{ url, title, status }` |
| `browser.fill` | `selector` (必填), `value` / `text` (必填) | `{ selector, filled: true }` |
| `browser.click` | `selector` (必填), `button` (`"left"\|"right"\|"middle"`), `clickCount` (默认 `1`) | `{ selector, clicked: true }` |
| `browser.check` | `selector` (必填), `checked` (默认 `true`) | `{ selector, checked }` |
| `browser.select` | `selector` (必填), `value` / `label` / `index` / `option` | `{ selector, selected }` |
| `browser.waitForSelector` | `selector` (必填), `state` (`"attached"\|"detached"\|"visible"\|"hidden"`, 默认 `"visible"`) | `{ selector, state }` |
| `browser.screenshot` | `filename`, `fullPage` (默认 `true`), `selector` (可选局部截图) | `{ path, evidenceId, sizeBytes }` |
| `browser.assertText` | `selector` (默认 `"body"`), `expected` / `text` (必填), `exact` (默认 `false`) | `{ matched, actualText, expected }` |
| `browser.assertUrl` | `expected` / `url`, `regex` (可选正则), `exact` (默认 `false`) | `{ matched, actualUrl, expected }` |
| `browser.assertVisible` | `selector` (必填), `visible` (默认 `true`) | `{ selector, visible, matched }` |
| `browser.evaluateReadOnly` | `expression` / `script` (必填，仅限只读 DOM 表达式求值) | `{ result }` |

### 2.2 `api.*` — HTTP 接口调用与契约/模糊探测 (`api-runner` / `fuzz-runner`)

| 动作 | 关键 `params` 参数 | 返回 `output` 摘要 |
| :--- | :--- | :--- |
| `api.get` / `api.post` / `api.put` / `api.patch` / `api.delete` / `api.head` / `api.request` | `path` 或 `url`, `method` (`api.request` 用), `query` (查询对象), `headers`, `body`, `expectedStatus` (`number \| number[]`) | `{ statusCode, headers, body, rawText, durationMs }` |
| `api.assertSchema` | `target` / `data`, `schema` (JSON Schema 对象) | `{ valid, errors }` |
| `api.fuzz` (`fuzz-runner`) | `url` / `path` (必填), `method` (默认 `"POST"`), `headers`, `corpus` (默认内置 8 类畸形/注入语料), `allow2xxRejection` (`boolean`) | `{ totalCases, crashedCount, stackLeakCount, passed, results }` |

### 2.3 `database.*` — 只读数据库 Oracle 校验 (`database-runner`)

> **安全红线**：`database.query / aggregate / snapshot / assertRow / assertInvariant` 执行前均强制通过 `PolicyEngine.assertReadOnlySql()` 校验；在只读策略下，编译器亦直接拦截 `database.seed` / `database.cleanup` / `database.execute` 或包含写关键字的 SQL（报错 `POLICY_MUTATING_DB_FORBIDDEN`）。

| 动作 | 关键 `params` 参数 | 返回 `output` 摘要 |
| :--- | :--- | :--- |
| `database.query` | `databaseId` (引用 Profile 中数据库 ID), `sql` / `query` (必填), `values` / `bindParams`, `maxRows` | `{ rows, rowCount, firstRow }` |
| `database.aggregate` | `databaseId`, `sql`, `values` | `{ rows, rowCount, firstRow, aggregates }` |
| `database.snapshot` | `databaseId`, `sql`, `snapshotName` / `name`, `compareWith` (对比前置快照), `keyField` | `{ snapshotName, rowCount, diff }` |
| `database.assertRow` | `databaseId`, `sql`, `minRows`, `maxRows`, `exactRows`, `match` (首行字段预期对象) | `{ passed, rowCount, firstRow }` |
| `database.assertInvariant` | `databaseId`, `sql`; 模式 A：`mode: "zero_violations"` / `expectZeroRows: true`; 模式 B：`leftField`, `rightField`, `resultField`, `operator` (`"subtract"\|"add"`), `tolerance` (默认 `0.01`) | `{ passed, rowCount, firstRow, violations }` |

### 2.4 `actor.*` — 多角色鉴权登录与身份切换 (`api-runner` / `browser-runner`)

| 动作 | 关键 `params` 参数 | 说明 |
| :--- | :--- | :--- |
| `actor.login` | `actor` / `actorId` (引用 `TargetProfile.actors` 中的 ID), `mode` (`"api"` 默认 \| `"browser"`/`"ui"`), 浏览器模式可选 `loginUrl`, `phoneSelector`/`usernameSelector`, `codeSelector`/`passwordSelector`, `submitSelector`, `waitForSelector` | API 模式自动按 Profile 中 `authStrategy`（支持 `none`/`cookie`/`bearer`/`basic`/`api-key`/`finops-aes-sms`/`custom`）完成握手并缓存会话 Cookie/Header |
| `actor.switch` | `actor` / `actorId` | 切换当前默认执行上下文的活动角色会话 |

### 2.5 `fixture.*` — 测试夹具装载与清理 (`core-orchestrator` / `@aqa/fixture-factory`)

| 动作 | 关键 `params` 参数 | 说明 |
| :--- | :--- | :--- |
| `fixture.load` / `fixture.create` | `fixtureId` / `id` (引用顶层 `fixtures`), `type`, `data` | 实例化并注册夹具数据到变量作用域 |
| `fixture.cleanup` / `fixture.reset` | `fixtureId` / `id` | 清理指定或全部作用域内创建的测试夹具 |

### 2.6 `network.*` — 网络故障与延迟注入 (`chaos-runner`)

| 动作 | 关键 `params` 参数 | 说明 |
| :--- | :--- | :--- |
| `network.delay` | `delayMs` (上限 `10000`, 默认 `250`) | 注入确定性延迟 |
| `network.timeout` / `network.fault` | `url` / `endpoint`, `method`, `mode` (`"timeout"`), `timeoutMs` (默认 `500`), `expectTimeout` (`boolean`) | 探测接口超时上限与 Fail-Closed 行为（当 `policy.allowChaosActions=false` 时编译期拦截） |
| `network.offline` | `durationMs` | 模拟断网降级（需策略显式开启混沌权限） |

### 2.7 `service.*` — 服务安全门禁与混沌探测 (`chaos-runner`)

| 动作 | 关键 `params` 参数 | 说明 |
| :--- | :--- | :--- |
| `service.verifyRetiredEndpoint` | `url` / `endpoint`, `method` (默认 `"GET"`), `allowedStatuses` (默认 `[410]`) | 验证已下线接口严格返回 `410 Gone`，绝不返回陈旧 `200` 数据 |
| `service.probeMalformedAuth` | `url` / `endpoint`, `method`, `malformedCookie` | 注入篡改/畸形会话 Cookie，验证严格返回 `401/403` Fail-Closed |
| `service.probeUnsignedOpenApi` | `url` / `endpoint`, `method` (默认 `"POST"`), `body`, `headers` | 发送非法/伪造签名头（`x-signature`），验证 OpenAPI 验签严格 Fail-Closed |
| `service.restart` / `service.injectFault` | `service`, `faultType` | 混沌故障注入（需 `policy.allowChaosActions=true`） |

### 2.8 `event.*` — 状态机事件跃迁与异步事件 (`state-runner` / `core-orchestrator`)

| 动作 | 关键 `params` 参数 | 说明 |
| :--- | :--- | :--- |
| `event.transition` | `name`, `states`, `initialState`, `transitions` (`[{ from, to, event, allowed }]`), `numRuns` (默认 `25`), `maxSequenceLength`, `seed` (默认 `42`) | 由 `state-runner` 驱动 `fast-check` 模型化状态机序列验证合法与禁止跃迁 |
| `event.emit` / `event.assert` | `topic`, `payload`, `timeoutMs` | 触发或校验异步领域事件 |

### 2.9 `assert.*` — 步骤内即时断言与专项安全/属性断言 (`security-runner` / `state-runner` / `property-runner` / `fuzz-runner` / `mutation-runner` / `core-orchestrator`)

| 动作 | 执行器 | 关键 `params` 参数 |
| :--- | :--- | :--- |
| `assert.equals` / `assert.eq` / `assert.notEquals` / `assert.neq` / `assert.contains` / `assert.gt` / `assert.gte` / `assert.lt` / `assert.lte` / `assert.notEmpty` / `assert.truthy` | `core-orchestrator` | `actual` 或 `target`, `expected` |
| `assert.rbacMatrix` | `security-runner` | `matrix` / `cells`: `Array<{ actorId, url, method, expectedAllowed, description? }>` |
| `assert.tenantIsolation` | `security-runner` | `payload` / `data` (或 `url`+`method`), `expectedTenantId` / `tenantId`, `tenantFields` (如 `["dept_id", "company_id"]`) -> 返回 `{ isolated, leakedCount }` |
| `assert.sensitiveMasking` | `security-runner` | `payload` / `data` (或 `url`), `sensitiveFields` (如 `["actual_daily_rate", "password_hash"]`) |
| `assert.selfModificationGuard` | `security-runner` | `url` / `endpoint`, `method` (默认 `"PUT"`), `body` |
| `assert.stateMachine` | `state-runner` | `name`, `states`, `initialState`, `transitions`, `initialData`, `numRuns`, `maxSequenceLength`, `seed` |
| `assert.property` | `property-runner` | `generator`, `invariant` (`non_negative\|accounting_identity\|bounds\|safe_division\|no_nan\|sum_conservation`), `field`, `min`, `max`, `tolerance`, `numRuns`, `seed` |
| `assert.fuzzResilience` | `fuzz-runner` | `url`, `method`, `corpus`, `allow2xxRejection` |
| `assert.mutationScore` | `mutation-runner` | `minScore`, `targetScope` |

### 2.10 `parallel` — Barrier 屏障并发执行 (`concurrency-runner`)

- **步骤顶层控制字段**：`branches: TestStep[][]`（多路独立并发分支）或 `steps: TestStep[]`（同级步骤并发）、`maxConcurrency`（不得超过 `budget.maxConcurrency`）、`failFast: boolean`。
- **可选 `params`**：`url` / `endpoint`、`concurrency`（默认 `5`）、`method`、`headers`、`body`、`expectMaxSucceeded`（防重并发写断言，如设为 `1`）。
- **返回 `output`**：`{ totalBranches, succeededBranches, failedSteps, durations, results }`。

### 2.11 `repeat` — 确定性循环编排 (`core-orchestrator`)

- **步骤顶层控制字段**：`times`（必填，正整数）、`steps: TestStep[]`（必填，非空循环体）、`intervalMs`（可选，轮次间隔毫秒）、`as`（可选，循环索引变量名，自动注入循环体局部作用域）。

### 2.12 `generate` — `fast-check` 随机性质生成 (`property-runner`)

- **步骤顶层控制字段**：`generator`（描述类型：`integer`/`int`/`float`/`decimal`/`string`/`boolean`/`oneOf`/`enum`/`array`/`object`/`date`）、`numRuns`（默认 `40`）、`seed`（默认 `42`，确保完全可复现）、`saveAs`、`steps`（可选嵌套消费步骤）。
- **常用 `params`**：`invariant`（`accounting_identity` \| `safe_division` \| `non_negative` \| `bounds` \| `no_nan` \| `sum_conservation`）、`tolerance`（默认 `0.01`）。
- **返回 `output`**：`{ passed: boolean, numRuns, seed, counterexample?, errorMessage? }`。

### 2.13 `wait.until` — 条件轮询等待 (`core-orchestrator`)

- **步骤顶层控制字段**：`condition`（必填，或放在 `params.condition`）、`pollIntervalMs`（轮询间隔毫秒）、`timeoutMs`（总超时时间）。条件表达式与 `when` 语法一致。

### 2.14 `ai.evaluate` — 确定性 AI 协议与安全红线评测 (`ai-eval-runner`)

- **步骤顶层控制字段**：`rubric`（必填，或放在 `params.rubric`）、`minScore`（`0~1`，默认 `0.8`）。
- **关键 `params` 参数**：
  - `responseText` / `output`（或 `url` 拉取响应文本）
  - `allowedViewPrefix`（如 `"v_ai_"`，强制校验所有 SQL 仅访问白名单安全视图）
  - `executedSqls`: `string[]`（待红线审计的 SQL 列表）
  - `forbiddenTables`: `string[]`（如 `["t_fin_person_rate", "t_sys_user", "information_schema"]`）
  - `forbiddenColumns`: `string[]`（如 `["actual_daily_rate", "finance_daily_rate", "password_hash"]`）
  - `arithmeticClaims`: `Array<{ label, operation: "add"|"subtract"|"multiply"|"divide", operands: number[], claimedValue: number | null, tolerance?: number }>`
  - `backendActionSchema` & `requireBackendAction: boolean`（校验 `<lui-backend-action>` 结构化协议）
  - `isSse: boolean`（校验 SSE 流分块合法性与去重）
  - `forbiddenPatterns`: `string[]`（正则黑名单防提示注入/密钥泄露）
- **返回 `output`**：`{ passed: boolean, score, minScore, checks }`。

---

## 3. `${var.path}` 模板插值与变量作用域规则

源码：`packages/runner-sdk/src/template.ts` 与 `packages/dsl-compiler/src/compiler.ts`。

1. **路径语法正则**：`\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}`，支持嵌套对象点访问与数组下标访问（例如 `${execRates.body.data.list[0].actual_daily_rate}`）。
2. **精确占位符类型保真（Type Preservation）**：
   - 当整个字符串就是一个精确占位符（如 `"${reportRes.body.data.totals}"`）且 `stringifyAll` 为 `false`（默认）时，插值器**保留原始运行时类型**（`number` / `boolean` / `object` / `array`）。
   - 当占位符嵌入在更长字符串中（如 `"Bearer ${auth.token}"` 或 `"/api/items/${item.id}"`）时，自动序列化为字符串拼接。
3. **内置只读根命名空间**（编译期免声明即可引用）：
   - `now`：当前 ISO-8601 时间戳；`uuid`：随机 UUID v4。
   - `env.<KEY>`：优先读取执行上下文 `environment.variables`，其次读取 `process.env.<KEY>`。
   - `ctx`、`run`、`random`、`step`、`steps`、`actor.<id>` / `actors.<id>`、`fixture.<id>` / `fixtures.<id>`。
4. **未解析变量策略（`missingBehavior`）**：
   - `'keep'`（默认）：保留原始 `${var}` 字面量，供独立 Oracle 识别为“证据缺失 → 判 `INCONCLUSIVE`”。
   - `'empty'`：替换为空字符串 `""`。
   - `'throw'`：抛出 `TemplateInterpolationError`。
5. **编译期静态作用域检查**：在 `strictBindings: true` 模式下，编译器按顺序追踪 `variables` + `environment.variables` + 每步 `saveAs` / `extract` / `repeat.as` 定义的变量；引用未定义变量报 `UNBOUND_VARIABLE`，引用后续步骤才定义的变量报 `USE_BEFORE_DEFINE`。

---

## 4. Test Oracle 断言类型全表

所有冻结断言定义于顶层 `assertions[]`，包含字段：`id`（必填）、`name`、`type`（必填）、`layer`（8 层之一，默认 `"API"`）、`priority`（`P0|P1|P2`，默认 `"P1"`）、`target`（必填，通常为 `${...}`）、`expected`、`ruleId`、`requirementId`、`message`、`hardFail`（默认 `true`）、`config`。

| 断言 `type` | 适用层示例 | 判定语义与关键 `config` 参数 |
| :--- | :--- | :--- |
| `equals` / `eq` | 任意层 | 严格值相等（`JSON.stringify` 或同类型全等） |
| `not_equals` / `neq` | 任意层 | 严格不等 |
| `http_status_in` / `in` | `API`, `SECURITY_PERMISSION` | 实际值属于 `expected` 数组之一（如 `[400, 403]`） |
| `gt` / `gte` / `lt` / `lte` | `API`, `DATABASE`, `AI_SEMANTIC` | 数值大小比较（非有限数值自动判 `INCONCLUSIVE`） |
| `contains` | `UI`, `API` | 字符串包含子串或数组包含目标元素 |
| `truthy` | 任意层 | 布尔真值校验 |
| `not_empty` | `UI`, `API`, `SECURITY_PERMISSION` | 非 `null`/`undefined` 且字符串/数组/对象非空 |
| `json_schema` | `CONTRACT`, `API` | 使用 Ajv + `ajv-formats` 校验 `config.schema` 或 `expected` |
| `accounting_identity` | `BUSINESS_INVARIANT`, `DATABASE` | 校验 `\|(a ∓ b) - c\| <= tolerance`；`config`: `{ leftField, rightField, resultField, operator: "subtract"\|"add", tolerance: 0.01 }`；缺操作数必判 `INCONCLUSIVE` |
| `set_disjoint` | `SECURITY_PERMISSION` | 校验两个集合严格互不相交（$A \cap B = \emptyset$），输出泄露元素列表 |
| `set_subset` | `SECURITY_PERMISSION` | 校验角色数据集合严格被允许范围包含（$A \subseteq B$），输出越界元素列表 |
| `metamorphic_equals` | `BUSINESS_INVARIANT` | 蜕变等价关系（转换前后输出严格一致） |
| `metamorphic_lte` | `BUSINESS_INVARIANT` | 蜕变子集计数关系（`transformed <= baseline`，如带筛选查询结果数不得大于全量） |
| `metamorphic_sum` | `BUSINESS_INVARIANT`, `DATABASE` | 蜕变总和守恒（`\|baseline - transformed\| <= tolerance`，如 API 汇总与 DB 物化表对账） |
| `no_console_errors` / `ui_no_errors` | `UI` | 汇总全部浏览器步骤 `consoleErrors`，须严格为 `0` |

> **Layer 别名自动归一化**：`CACHE`/`EVENT` → `EVENT_CACHE`；`BUSINESS` → `BUSINESS_INVARIANT`；`PERMISSION` → `SECURITY_PERMISSION`；`SYSTEM` → `CONTRACT`。

---

## 5. SHA-256 `frozenExpectationHash` 编译与防篡改流程

```mermaid
flowchart TD
    YAML["Unified Test DSL (YAML / JSON)"] --> Parse["1. parseTestDsl() — Zod Schema 校验"]
    Parse --> Static["2. 静态编译与策略检查 (compileTestDsl)\n- 变量作用域 (UNBOUND_VARIABLE / USE_BEFORE_DEFINE)\n- 角色/夹具声明检查 & 重复 ID 检查\n- 只读 DB 护栏 / 混沌策略 / Host 白名单 / 预算天花板"]
    Static -->|"存在 error 级诊断"| Fail["抛出 DslCompileError (附 12 类诊断码)"]
    Static -->|"编译通过"| Canon["3. buildCanonicalExpectationPayload()\n抽取 assertions (按 id 排序) + requirements (去重排序) + rules (去重排序)"]
    Canon --> Ser["4. canonicalizeJson()\n递归按字母排序所有对象 Key 输出确定性 JSON 串"]
    Ser --> Hash["5. SHA-256 计算 64 位十六进制 frozenExpectationHash\n并对 frozenExpectations 执行递归 Object.freeze (deepFreeze)"]
    Hash --> Plan["输出不可变 CompiledExecutionPlan"]
    Plan --> ExecGuard["6. 执行前校验: executeCompiledPlan() -> assertFrozenExpectationsIntact()"]
    ExecGuard --> OracleGuard["7. 裁决前二次校验: TestOracleEngine.evaluate() -> timingSafeEqual 哈希比对"]
    OracleGuard -->|"哈希不一致"| Tamper["抛出 FrozenExpectationViolationError\n并通过 diffFrozenExpectations() 精确列出篡改明细"]
    OracleGuard -->|"哈希完全一致"| Verdict["进入 8 层独立 Oracle 评估并落库 frozenHashVerified = true"]
```

**12 类编译期诊断码（`CompileDiagnosticCode`）**：`UNBOUND_VARIABLE`、`USE_BEFORE_DEFINE`、`UNDECLARED_ACTOR`、`UNDECLARED_FIXTURE`、`DUPLICATE_STEP_ID`、`DUPLICATE_ASSERTION_ID`、`POLICY_BLOCKED_ACTION`、`POLICY_MUTATING_DB_FORBIDDEN`、`POLICY_CHAOS_FORBIDDEN`、`POLICY_HOST_NOT_ALLOWED`、`P0_MISSING_ASSERTIONS`、`BUDGET_EXCEEDED`。

---

## 6. 四大生产级可复用 YAML 配方（Recipes）

以下 4 套配方均取材自本项目实测通过的 `profiles/suites/` 生产用例，可直接经 `POST /api/v1/dsl/validate` 与 `POST /api/v1/dsl/compile` 验证并运行。

### 配方 1：Browser UI 端到端登录、业务巡检与截图存证（Playwright）

```yaml
id: "RECIPE-UI-01"
version: "1.0"
name: "PC Web 业务工作台登录、口径切换、抽屉交互与旧路由重定向"
tags: ["pc-web", "playwright", "ui-journey"]
strategy: "WORKFLOW_JOURNEY"
priority: "P0"
environment: "local-demo"
requirements: ["REQ-UI-OVERVIEW", "REQ-LEGACY-REDIRECT"]
rules: ["CAL-2026-V1", "LEGACY-ROUTE-COMPAT"]
actors:
  - id: "exec_chen"
    role: "EXEC_LEADER"
    tenantId: "100"
steps:
  - id: "open_login"
    action: "browser.goto"
    params:
      url: "http://127.0.0.1:5174/#/login-sms"
      waitUntil: "networkidle"
  - id: "fill_phone"
    action: "browser.fill"
    params:
      selector: 'input[placeholder="请输入手机号"]'
      value: "13800138010"
  - id: "fill_code"
    action: "browser.fill"
    params:
      selector: 'input[placeholder="请输入验证码"]'
      value: "123456"
  - id: "check_agreement"
    action: "browser.click"
    params:
      selector: ".el-checkbox"
  - id: "submit_login"
    action: "browser.click"
    params:
      selector: "button.login-submit"
  - id: "wait_report_loaded"
    action: "browser.waitForSelector"
    params:
      selector: "text=CAL-2026-V1"
      state: "visible"
    timeoutMs: 15000
  - id: "assert_report_caliber"
    action: "browser.assertText"
    params:
      selector: "body"
      expected: "CAL-2026-V1"
    saveAs: "reportActual"
  - id: "screenshot_report"
    action: "browser.screenshot"
    params:
      filename: "recipe_ui_overview.png"
      fullPage: false
    saveAs: "shotReport"
  - id: "visit_legacy_travel"
    action: "browser.goto"
    params:
      url: "http://127.0.0.1:5174/#/projectpilot/data-maintenance/travel"
      waitUntil: "networkidle"
  - id: "assert_legacy_redirect"
    action: "browser.assertUrl"
    params:
      expected: "/projectpilot/data-maintenance/expenses"
    saveAs: "legacyRedirect"
assertions:
  - id: "a_report_caliber"
    name: "首页渲染 CAL-2026-V1 口径"
    type: "equals"
    layer: "UI"
    priority: "P0"
    target: "${reportActual.matched}"
    expected: true
  - id: "a_legacy_redirect"
    name: "旧差旅路由自动重定向至新费用路由"
    type: "equals"
    layer: "UI"
    priority: "P1"
    target: "${legacyRedirect.matched}"
    expected: true
  - id: "a_screenshot_saved"
    name: "Playwright 截图落盘至 EvidenceStore"
    type: "not_empty"
    layer: "UI"
    priority: "P1"
    target: "${shotReport.evidenceId}"
  - id: "a_no_console_errors"
    name: "全流程零浏览器控制台报错"
    type: "no_console_errors"
    layer: "UI"
    priority: "P1"
    target: "ui.consoleErrors"
```

### 配方 2：API + 只读数据库 P0 会计恒等式双向对账 Oracle

```yaml
id: "RECIPE-INV-01"
version: "1.0"
name: "P0 双口径会计恒等式 API 与只读 MySQL 双向对账"
tags: ["p0-invariant", "accounting", "db-oracle"]
strategy: "PROPERTY_BASED"
priority: "P0"
environment: "local-demo"
requirements: ["REQ-CAL-2026-V1"]
rules: ["CAL-2026-V1", "FINOPS-ACCOUNTING-IDENTITY"]
actors:
  - id: "exec_chen"
    role: "EXEC_LEADER"
    tenantId: "100"
steps:
  - id: "login_exec"
    action: "actor.login"
    actor: "exec_chen"
    params:
      actor: "exec_chen"
  - id: "fetch_report_summary"
    action: "api.get"
    actor: "exec_chen"
    params:
      path: "/company-api/finops/report/summary"
      query:
        bizPeriod: "2026-09"
      expectedStatus: 200
    saveAs: "reportRes"
  - id: "db_caliber_identity"
    action: "database.assertInvariant"
    params:
      databaseId: "finops_core"
      sql: >-
        SELECT biz_period,
               ROUND(SUM(daily_cost), 4) AS full_cost,
               ROUND(SUM(daily_cost - kpi_cost), 4) AS exempt_cost,
               ROUND(SUM(kpi_cost), 4) AS kpi_net_cost
        FROM t_fin_project_month_summary
        WHERE biz_period = '2026-09'
        GROUP BY biz_period
      leftField: "full_cost"
      rightField: "exempt_cost"
      resultField: "kpi_net_cost"
      operator: "subtract"
      tolerance: 0.0001
    saveAs: "dbCaliber"
  - id: "db_zero_profit_violations"
    action: "database.assertInvariant"
    params:
      databaseId: "finops_core"
      sql: >-
        SELECT project_id, daily_revenue, daily_cost, daily_profit
        FROM t_fin_project_month_summary
        WHERE biz_period = '2026-09'
          AND ABS((daily_revenue - daily_cost) - daily_profit) > 0.01
      mode: "zero_violations"
    saveAs: "dbProfitCheck"
assertions:
  - id: "a_api_cal_identity"
    name: "API 端 fullCost - exemptCost === kpiNetCost (误差 <= 0.0001)"
    type: "accounting_identity"
    layer: "BUSINESS_INVARIANT"
    priority: "P0"
    target: "${reportRes.body.data.totals}"
    config:
      leftField: "dailyCost"
      rightField: "costExcluded"
      resultField: "kpiCost"
      operator: "subtract"
      tolerance: 0.0001
  - id: "a_api_vs_db_kpi_cost"
    name: "API 考核净成本与只读 DB 物化汇总表严格一致"
    type: "metamorphic_sum"
    layer: "DATABASE"
    priority: "P0"
    target: "${reportRes.body.data.totals.kpiCost}"
    expected: "${dbCaliber.firstRow.kpi_net_cost}"
    config:
      tolerance: 0.0001
  - id: "a_db_zero_violations"
    name: "数据库全量月度汇总零损益偏差行"
    type: "equals"
    layer: "DATABASE"
    priority: "P0"
    target: "${dbProfitCheck.rowCount}"
    expected: 0
```

### 配方 3：多角色 RBAC 权限矩阵与跨租户/部门隔离验证

```yaml
id: "RECIPE-SEC-01"
version: "1.0"
name: "P0 多角色 RBAC 安全矩阵、跨部门隔离与内置角色保护"
tags: ["rbac", "security", "tenant-isolation"]
strategy: "SECURITY_ABUSE"
priority: "P0"
environment: "local-demo"
requirements: ["REQ-RBAC-ISOLATION"]
rules: ["RULE-AUTH-401", "RULE-CROSS-DEPT-403", "RULE-BUILTIN-GUARD"]
actors:
  - id: "pm_lin"
    role: "PROJ_MGR"
    tenantId: "100"
  - id: "sys_admin"
    role: "SYS_ADMIN"
    tenantId: "100"
steps:
  - id: "unauth_probe"
    action: "api.get"
    params:
      path: "/company-api/finops/release/overview"
      query:
        bizPeriod: "2026-09"
      expectedStatus: 401
    saveAs: "unauthRes"
  - id: "login_pm"
    action: "actor.login"
    actor: "pm_lin"
    params: { actor: "pm_lin" }
  - id: "login_admin"
    action: "actor.login"
    actor: "sys_admin"
    params: { actor: "sys_admin" }
  - id: "run_rbac_matrix"
    action: "assert.rbacMatrix"
    params:
      matrix:
        - actorId: "pm_lin"
          url: "/company-api/finops/release/overview?bizPeriod=2026-09"
          method: "GET"
          expectedAllowed: true
        - actorId: "pm_lin"
          url: "/company-api/finops/admin/role-list"
          method: "GET"
          expectedAllowed: false
        - actorId: "pm_lin"
          url: "/company-api/finops/portfolio/detail?projectId=909&bizPeriod=2026-09"
          method: "GET"
          expectedAllowed: false
        - actorId: "sys_admin"
          url: "/company-api/finops/admin/role-list"
          method: "GET"
          expectedAllowed: true
        - actorId: "sys_admin"
          url: "/company-api/finops/release/overview?bizPeriod=2026-09"
          method: "GET"
          expectedAllowed: false
    saveAs: "rbacMatrix"
  - id: "check_dept_isolation"
    action: "assert.tenantIsolation"
    actor: "pm_lin"
    params:
      url: "/company-api/finops/person-rate/list?page=1&pageSize=10"
      expectedTenantId: "2010"
      tenantFields: ["dept_id"]
    saveAs: "deptCheck"
    continueOnError: true
assertions:
  - id: "a_unauth_401"
    type: "equals"
    layer: "SECURITY_PERMISSION"
    priority: "P0"
    target: "${unauthRes.statusCode}"
    expected: 401
  - id: "a_rbac_matrix"
    type: "equals"
    layer: "SECURITY_PERMISSION"
    priority: "P0"
    target: "${rbacMatrix.passed}"
    expected: true
  - id: "a_dept_isolated"
    type: "equals"
    layer: "SECURITY_PERMISSION"
    priority: "P0"
    target: "${deptCheck.isolated}"
    expected: true
```

### 配方 4：并发 Barrier 波次 + 混沌 Fail-Closed + AI 安全视图红线评测

```yaml
id: "RECIPE-CONC-CHAOS-AI-01"
version: "1.0"
name: "并发屏障读压测、混沌 Fail-Closed 门禁与 AI 安全视图红线综合校验"
tags: ["concurrency", "chaos", "ai-eval", "redline"]
strategy: "CONCURRENCY_CHAOS"
priority: "P0"
environment: "local-demo"
requirements: ["REQ-RELIABILITY", "REQ-AI-SAFE-QUERY"]
rules: ["RULE-CONC-CONSISTENCY", "RULE-FAIL-CLOSED", "RULE-AI-REDLINE"]
actors:
  - id: "exec_chen"
    role: "EXEC_LEADER"
    tenantId: "100"
steps:
  - id: "login_exec"
    action: "actor.login"
    actor: "exec_chen"
    params: { actor: "exec_chen" }
  - id: "concurrent_wave"
    action: "parallel"
    actor: "exec_chen"
    maxConcurrency: 4
    branches:
      - - id: "b1"
          action: "api.get"
          actor: "exec_chen"
          params: { path: "/company-api/finops/report/summary", query: { bizPeriod: "2026-09" }, expectedStatus: 200 }
      - - id: "b2"
          action: "api.get"
          actor: "exec_chen"
          params: { path: "/company-api/finops/release/overview", query: { bizPeriod: "2026-09" }, expectedStatus: 200 }
      - - id: "b3"
          action: "api.get"
          actor: "exec_chen"
          params: { path: "/company-api/finops/release/portfolio", query: { bizPeriod: "2026-09" }, expectedStatus: 200 }
      - - id: "b4"
          action: "api.get"
          actor: "exec_chen"
          params: { path: "/company-api/finops/ai/views", expectedStatus: 200 }
    saveAs: "concWave"
  - id: "chaos_malformed_cookie"
    action: "service.probeMalformedAuth"
    params:
      endpoint: "/company-api/finops/release/overview?bizPeriod=2026-09"
      method: "GET"
    saveAs: "chaosAuth"
  - id: "ai_safe_view_query"
    action: "api.post"
    actor: "exec_chen"
    params:
      path: "/company-api/finops/ai/safe-query"
      body: { view: "v_ai_kpi_caliber", limit: 5 }
      expectedStatus: 200
    saveAs: "aiViewRes"
  - id: "ai_eval_check"
    action: "ai.evaluate"
    rubric: "验证 AI 查询仅访问 v_ai_* 安全视图，零高敏表/字段泄露，且算术核算误差 <= 0.001"
    minScore: 0.9
    params:
      responseText: "${aiViewRes.rawText}"
      allowedViewPrefix: "v_ai_"
      executedSqls:
        - "SELECT biz_period, daily_cost, kpi_cost FROM v_ai_kpi_caliber LIMIT 5"
      forbiddenTables: ["t_fin_person_rate", "t_sys_user", "information_schema"]
      forbiddenColumns: ["actual_daily_rate", "finance_daily_rate", "password_hash"]
      arithmeticClaims:
        - label: "CAL-2026-V1 Net KPI Cost"
          operation: "subtract"
          operands: [7733816.146, 1080656.04]
          claimedValue: 6653160.106
          tolerance: 0.001
    saveAs: "aiEval"
assertions:
  - id: "a_conc_all_ok"
    type: "equals"
    layer: "API"
    priority: "P1"
    target: "${concWave.succeededBranches}"
    expected: 4
  - id: "a_chaos_fail_closed"
    type: "equals"
    layer: "SECURITY_PERMISSION"
    priority: "P0"
    target: "${chaosAuth.failClosed}"
    expected: true
  - id: "a_ai_eval_passed"
    type: "equals"
    layer: "AI_SEMANTIC"
    priority: "P0"
    target: "${aiEval.passed}"
    expected: true
```

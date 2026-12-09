# 外部系统零耦合接入指南与 ProjectPilot FinOps 实战评测报告

> 本文档前半部分系统介绍如何通过声明式 `profiles/<target>.yaml` 零代码侵入地接入任意外部被测系统（SUT）；后半部分完整记录 AQA 平台对 **ProjectPilot 经营分析平台（FinOps）** 开展真实全生命周期自主测试的接入配置、13 套核心验证套件、实测质量指标、捕获的真实 P0 级缺陷根因证据链及发布门禁裁决。  
> 返回首页：[README.md](../README.md) · 相关参考：[Unified Test DSL 参考](./test-dsl-reference.md) · [CLI 手册](./cli-guide.md)

---

## 目录

- [1. 外部系统零耦合接入指南（`profiles/<target>.yaml`）](#1-外部系统零耦合接入指南profilestargetyaml)
  - [1.1 零侵入接入拓扑](#11-零侵入接入拓扑)
  - [1.2 `TargetProfile` 配置块详解](#12-targetprofile-配置块详解)
  - [1.3 7 种可插拔鉴权策略（含 `finops-aes-sms` 详解）](#13-7-种可插拔鉴权策略含-finops-aes-sms-详解)
  - [1.4 只读数据库 Oracle 与源码扫描排除规范](#14-只读数据库-oracle-与源码扫描排除规范)
- [2. ProjectPilot FinOps 实战接入档案](#2-projectpilot-finops-实战接入档案)
  - [2.1 被测端点与只读数据库 Oracle](#21-被测端点与只读数据库-oracle)
  - [2.2 6 大演示角色与权限边界矩阵](#22-6-大演示角色与权限边界矩阵)
  - [2.3 13 套 FinOps Unified Test DSL 端到端验证套件](#23-13-套-finops-unified-test-dsl-端到端验证套件)
- [3. ProjectPilot FinOps 真实自主测试战役结果与缺陷报告](#3-projectpilot-finops-真实自主测试战役结果与缺陷报告)

---

## 1. 外部系统零耦合接入指南（`profiles/<target>.yaml`）

### 1.1 零侵入接入拓扑

```mermaid
flowchart LR
    subgraph AQA["AQA 独立平台 (qaq/, 端口 :4800/:4801/:5438/:6388)"]
        Profile["profiles/{target}.yaml\n声明式 TargetProfile"]
        Engines["六大核心引擎 + 11 大执行器"]
        Policy["PolicyEngine\nHost 白名单 + 只读 SQL 护栏"]
    end

    subgraph Target["外部被测系统 SUT (零源码改动 / 零脏数据)"]
        Web["PC Web / H5 前端"]
        API["业务网关 / REST / AI API"]
        DB[("只读业务数据库 Oracle\nSELECT-Only")]
        Repo["目标只读代码仓库 & 文档"]
    end

    Profile --> Engines
    Engines --> Policy
    Policy -->|"Playwright / Undici + 可插拔 Auth"| Web & API
    Policy -->|"仅限 SELECT/SHOW/EXPLAIN"| DB
    Engines -->|"静态 AST/SQL/MD 扫描 (排除 qaq/)"| Repo
```

接入一个新系统**无需修改 AQA 一行 TypeScript 源码，也无需改动被测系统代码**，只需 3 步：
1. 在 `qaq/profiles/` 下创建 `<target-slug>.yaml`；
2. 执行 `pnpm aqa init --profile ./profiles/<target-slug>.yaml`；
3. 执行 `pnpm aqa analyze --full --project <target-slug>` 与 `pnpm aqa test --full --project <target-slug>`。

---

### 1.2 `TargetProfile` 配置块详解

`packages/shared-types/src/target-profile.ts` 定义了严格的 Zod 校验模型：

| 顶层配置块 | 作用与核心字段 |
| :--- | :--- |
| `project` | `name`、`slug`（小写字母/数字/短横线）、`description`、`domain`、`tags[]` |
| `environments[]` | 环境名（如 `local-demo`、`staging`）、`baseUrl`、`apiBaseUrl`、`readOnly`、`headers`、`variables` |
| `endpoints[]` | 服务端点列表：`id`、`name`、`kind`（`web\|api\|graphql\|grpc\|ws\|health`）、`baseUrl`、`healthPath`、`openApiSpec`、`timeoutMs` |
| `actors[]` | 多角色账号清单：`id`、`name`、`role`、`tenantId`、`permissions[]`、`credentials`、`authStrategy`、`defaultHeaders` |
| `databases[]` | 只读数据库 Oracle 列表：`id`、`name`、`dialect`（`mysql\|postgres\|sqlite\|redis`）、`connectionUri`、`readOnly: true`、`allowedSchemas`、`allowedTables`、`maxRows`（默认 `500`） |
| `repositories[]` | 待认知扫描的源码与文档仓库：`name`、`localPath`、`branch`、`language`、`framework`、`scanPaths[]`、`excludePaths[]`、`docPaths[]`、`openApiPaths[]` |
| `policies` | 运行安全策略：`allowMutations`（默认 `false`）、`allowChaos`（默认 `false`）、`allowedHosts[]`、`blockedPaths[]`、`maxConcurrency`、`maxDurationSec`、`piiRedactionPatterns[]` |
| `releaseGates` | 发布门禁阈值：`maxCriticalDefects`、`maxHighDefects`、`minRequirementCoverage`、`minRuleCoverage`、`minMutationScore`、`blockOnP0Failure`、`blockOnRuleDrift` |
| `metadata` | 自定义业务元数据（如 `companyId`、`caliberProfile`、`departments`） |

---

### 1.3 7 种可插拔鉴权策略（含 `finops-aes-sms` 详解）

`AuthStrategySchema` 支持 7 种标准与可插拔鉴权策略，均由 `@aqa/api-runner` 自动完成登录态管理与会话缓存：

| `authStrategy.type` | 适用场景 | 关键配置字段 |
| :--- | :--- | :--- |
| `none` | 公开接口或无需鉴权服务 | — |
| `cookie` | 表单/JSON 登录下发 HttpOnly Cookie 与 CSRF | `loginUrl`, `method`, `bodyTemplate`, `cookieNames`, `csrfHeader`, `csrfCookie` |
| `bearer` | OAuth2 / JWT Token 换取或静态令牌 | `tokenUrl` 或 `staticToken`, `tokenPath` (默认 `data.token`), `headerName` (`Authorization`), `prefix` (`Bearer `) |
| `basic` | HTTP Basic Auth | `username`, `password` |
| `api-key` | 网关 API Key 请求头或查询参数 | `headerName` 或 `queryParam`, `key` |
| `finops-aes-sms` | **AES-ECB/CBC 加密手机号 + 短信验证码 + Cookie/Bearer 握手** | `loginUrl`, `phone`, `aesKey`, `aesMode` (`ECB\|CBC`), `fixedSmsCode`, `cookieMode`, `extraBody`, `extraHeaders` |
| `custom` | 自定义企业 SSO / 签名插件 | `handler`, `config` |

**`finops-aes-sms` 握手流程说明**：`ApiRunner` 自动使用配置的 `aesKey`（支持 `ECB` 或 `CBC` 模式）对手机号进行加密，携带 `fixedSmsCode` 向 `loginUrl`（如 `/company-api/anonymous/pc/login`）发起登录请求；当 `cookieMode: true` 时提取 `Set-Cookie`（`finops_session`）并自动补齐租户/公司上下文，供后续所有 `api.*`、`assert.rbacMatrix`、`parallel` 与自主探索步骤透明复用。

---

### 1.4 只读数据库 Oracle 与源码扫描排除规范

- **只读数据库安全保证**：在 `databases[]` 中始终设置 `readOnly: true` 与 `maxRows: 500`。即使测试脚本意外传入写 SQL，`DatabaseRunner` 与 `PolicyEngine.assertReadOnlySql()` 会在发送至数据库前物理阻断，确保被测库**零脏数据写入**。
- **源码扫描排除规范（防止自扫描与构建噪音）**：若将 AQA 放置于目标仓库子目录（如 `qaq/`），务必在 `repositories[].excludePaths` 中包含 `qaq`、`.codegraph`、`node_modules`、`.git`、`dist`、`target`、`.runtime`、`logs`，确保认知引擎只分析纯粹的目标业务代码。

---

## 2. ProjectPilot FinOps 实战接入档案

实战配置文件位于 [profiles/projectpilot-finops.yaml](../profiles/projectpilot-finops.yaml)，目标系统为**中移互联网 ProjectPilot / Data-Agent 经营分析平台**（`companyId=100`，`2026-01~2026-09` 基准账期，考核口径 `CAL-2026-V1`）。

### 2.1 被测端点与只读数据库 Oracle

| 类型 | ID | 名称 | 目标地址 / 连接 | 健康检查 / 安全策略 |
| :--- | :--- | :--- | :--- | :--- |
| Web | `web-pc` | PC Web 工作台 | `http://127.0.0.1:5174` | `/#/login-sms` (`timeoutMs: 20000`) |
| Web | `web-h5` | H5 移动端工作台 | `http://127.0.0.1:5175` | `/#/login` (`timeoutMs: 20000`) |
| API | `gateway-api` | FinOps Gateway API | `http://127.0.0.1:9000` | `/actuator/health` (`timeoutMs: 15000`) |
| API | `ai-api` | Data-Agent AI 平台 API | `http://127.0.0.1:3002` | `/data-agent-api/health` (`timeoutMs: 20000`) |
| DB Oracle | `finops_core` | 核心经营账本库（MySQL） | `127.0.0.1:3310/finops_core` | `readOnly: true`, `maxRows: 500` |
| DB Oracle | `finops_system` | RBAC 权限治理库（MySQL） | `127.0.0.1:3310/finops_system` | `readOnly: true`, `maxRows: 500` |
| DB Oracle | `data_agent` | AI 问数平台库（MySQL） | `127.0.0.1:3308/data_agent` | `readOnly: true`, `maxRows: 500` |

### 2.2 6 大演示角色与权限边界矩阵

| Actor ID | 角色名 | 逻辑角色 | 手机号 | 部门 ID | 原始日单价 (`canViewRawRate`) | 权威规格预期权限边界 |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| `exec_chen` | 陈公司领导 | `EXEC_LEADER` | `13800138010` | `100`（公司级） | `1`（可见） | 全公司只读经营视图 + 导出 + AI 问数；**禁止业务写入与系统管理** |
| `leader_zhang` | 张部门领导 | `EXEC_LEADER` | `13800138001` | `2010`（能力应用中心） | `1`（可见） | 本部门（2010）只读经营视图 + 导出 + AI 问数；**禁止跨 2020 部门、禁止业务写入与系统管理** |
| `pm_lin` | 林项目经理 | `PROJ_MGR` | `13800138002` | `2010`（能力应用中心） | `0`（**脱敏禁止**） | 本部门项目/合同/人力/费用/异议读写 + AI 问数；**禁止查看原始日单价、禁止跨 2020 部门、禁止系统管理** |
| `dept_zhao` | 赵部门领导 | `EXEC_LEADER` | `13800138009` | `2020`（用户运营中心） | `1`（可见） | 本部门（2020）只读经营视图；与 `leader_zhang(2010)` 项目集合严格互不相交 |
| `dept_zhou` | 周项目经理 | `PROJ_MGR` | `13800138008` | `2020`（用户运营中心） | `0`（**脱敏禁止**） | 本部门（2020）业务填报读写；禁止查看原始日单价与跨部门访问 |
| `sys_admin` | 系统管理员 | `SYS_ADMIN` | `13800138003` | `100` | `0`（隔离） | 仅限 6 大系统管理治理菜单（用户/角色/部门/日志/同步/推送）；**物理隔离业务账本与 AI 问数，禁删内置角色与自改权限** |

### 2.3 13 套 FinOps Unified Test DSL 端到端验证套件

全部位于 `qaq/profiles/suites/`，均经 `POST /api/v1/dsl/compile` 编译锁定 SHA-256 `frozenExpectationHash`：

| 序号 | 用例 ID | 套件文件 | 策略 / 优先级 | 核心验证目标 |
| :---: | :--- | :--- | :---: | :--- |
| 1 | `FINOPS-UI-01` | `01-pc-web-exec-dual-caliber-and-portfolio.yaml` | `WORKFLOW_JOURNEY` / P0 | `exec_chen` PC Web 双口径切换、4 经营台账子栏、详情抽屉、原始日单价可见及 `/travel -> /expenses` 重定向 |
| 2 | `FINOPS-UI-02` | `02-pc-web-pm-rate-masking.yaml` | `WORKFLOW_JOURNEY` / P0 | `pm_lin` PC Web 人员原始日单价脱敏隐藏、业务页可见且无系统管理菜单 |
| 3 | `FINOPS-UI-03` | `03-pc-web-sysadmin-isolation.yaml` | `SECURITY_ABUSE` / P0 | `sys_admin` 6 大治理菜单巡检 + 直访经营总览强制重定向隔离 |
| 4 | `FINOPS-H5-01` | `04-h5-mobile-workstation.yaml` | `WORKFLOW_JOURNEY` / P1 | H5 移动端 (`:5175`) 短信登录与 `#/overview`、`#/ledger`、`#/push`、`#/mine` 四大 Tab 巡检 |
| 5 | `FINOPS-INV-01` | `05-p0-accounting-cal2026-api-db-oracle.yaml` | `PROPERTY_BASED` / P0 | `CAL-2026-V1` 会计恒等式（全量成本 - 豁免 === 考核净成本，误差 `0.00`）与 API ↔ `finops_core` 双向对账 |
| 6 | `FINOPS-INV-02` | `06-p0-opportunity-and-contract-db-invariants.yaml` | `PROPERTY_BASED` / P0 | 商机售前双项加总、终态 (`L5_SIGNED`/`L0_LOST`) 停滞归零与合同 `uk_contract_code_global` 零重复 |
| 7 | `FINOPS-META-01` | `07-metamorphic-dept-isolation-and-rollup.yaml` | `PROPERTY_BASED` / P0 | 蜕变关系：`leader_zhang(2010) ∩ dept_zhao(2020) = ∅`、并集等于公司总量 `71 + 1 === 72`、分页/筛选不变性 |
| 8 | `FINOPS-SEC-01` | `08-rbac-security-core-matrix.yaml` | `SECURITY_ABUSE` / P0 | 未鉴权 `401`、`pm_lin` 跨部门 `909` 拦截、`sys_admin` 业务/AI 隔离、禁删 `built_in=1` 角色与自改权限拦截 |
| 9 | `FINOPS-SEC-02` | `09-rbac-exec-leader-readonly-drift.yaml` | `SECURITY_ABUSE` / P0 | 核查 `EXEC_LEADER` 业务只读与系统管理隔离冻结预期（捕获线上角色权限漂移） |
| 10 | `FINOPS-SEC-03` | `10-rbac-person-rate-scope-and-gate.yaml` | `SECURITY_ABUSE` / P0 | 核查 `/person-rate/list` 原始单价双重门禁与部门数据范围隔离（捕获越权与跨部门泄露） |
| 11 | `FINOPS-CONC-01` | `11-concurrency-barrier-wave.yaml` | `CONCURRENCY_CHAOS` / P1 | 6 路 Barrier 同步高并发报表与台账压测，验证零 5xx 与零死锁 |
| 12 | `FINOPS-FUZZ-CHAOS-01` | `12-fuzz-and-chaos-fail-closed.yaml` | `CONCURRENCY_CHAOS` / P1 | 8 类模糊注入语料零 500 堆栈泄露 + 下线接口 `410` + 未验签 OpenAPI / 畸形 Cookie 严格 `401` |
| 13 | `FINOPS-AI-01` | `13-ai-health-and-safe-query-redlines.yaml` | `AI_EXPLORATORY` / P0 | AI `/data-agent-api/health`、`5` 张 `v_ai_*` 白名单视图、禁查红线物理拦截与除零 `400` 评测 |

---

## 3. ProjectPilot FinOps 真实自主测试战役结果与缺陷报告

> 下方标记区间包含经独立端到端验证的真实全生命周期实测数据；后续回归战役（Batch 2 `live-campaign`）将直接刷新该区块以反映最新优化与复测指标。

<!-- LIVE_METRICS_START -->
### 3.1 项目认知扫描与 7 大业务建模实测指标（`projectpilot-finops` · Batch 2 升级复测）

| 指标项 | 实测值 | 说明 |
| :--- | :---: | :--- |
| **项目标识** | `projectpilot-finops` | Project ID: `cmxf1l44x0000d2ttf314a4sy` |
| **扫描源码与文档文件数** | **1,051** | 自动排除 `qaq/`、`.codegraph/`、`node_modules/`、`dist/`、`target/` |
| **识别前端页面 / 后端 API / 数据表视图** | **149 / 245 / 58** | 含 5 张 `v_ai_*` AI 只读安全视图与规范化控制器元数据 |
| **知识图谱规模（节点 / 关系边）** | **2,960 / 2,957** | 新增 `CONTROLLER -> SERVICE` 与 `ROUTE -> PAGE` 关系边，全量持久化于 `aqa-postgres` (`:5438`) |
| **7 大业务模型规模** | **413 需求 · 82 功能 · 128 实体 · 26 状态机 · 171 权限策略** | 自动推断实体不变量与状态机终态回退约束；风险引擎整体风险分 **`58.0 (HIGH)`**（Top 热点：`Person Rate` `71.2`、`Ai` `66.3`、`Person` `62.9`） |
| **双侧业务规则与漂移检测** | **612 条规则**（416 `EXPECTED` / 196 `ACTUAL`） | 精准检出 **16 条持久化 `DRIFT_DETECTED` 规则漂移**（69 处文档/代码差异，含中英双语可操作漂移原因） |
| **已编译测试资产与防篡改校验** | **39 条 DSL 用例**（18 套 `FINOPS-*` + 9 套自动策略 + 2 条永久回归 `REG_*` + 10 条同源风险探针 `HOM_*`） | **39/39（100%）** 通过 64 位 SHA-256 `frozenExpectationHash` 完整性锁定；已通过 `POST /coverage/fill-blind-spots` 生成 6 条盲区补全用例 |

### 3.2 升级后全生命周期执行结果汇总（0 误报 FLAKY · 0 INCONCLUSIVE）

- **权威全量运行（`FULL` Run `cmxf1ljik0001d22ab4z1jhoj`）**：执行 `27` 条用例（**`18`** 套 FinOps 专项套件 + **`9`** 套引擎自动生成策略用例）→ **`25 PASSED`**、**`2 FAILED`**、**`0 FLAKY`**、**`0 INCONCLUSIVE`**、`0 BLOCKED`、`0 INFRA_ERROR`；落盘 **`240` 份真实证据**（总计 `359` 份真实证据文件存于规范路径 `.artifacts/evidences/`，历史 `.aqa-evidence` 残留目录已彻底清除）。
  - **关键修复验证**：`FINOPS-UI-01`（4/4）、`FINOPS-UI-02`（4/4）、`FINOPS-UI-03`（4/4）与 `FINOPS-H5-01`（5/5）全部 **`PASSED`（`0` 误报 `FLAKY`）**；`TC_PROPERTY_*`（2/2）与 `TC_EQUIVALENCE_*`（2/2，直击真实网关 `GET /company-api/finops/audit/summary`）全部 **`PASSED`（`0` `INCONCLUSIVE`、`0` 假 404 噪音）**。
- **扩展至 18 套 FinOps 专项验证套件（新增 5 套全部 `PASSED`）**：
  - 原有 13 套中 11 套全绿（`CAL-2026-V1` 会计恒等式误差 `0.0000`、商机/合同不变量、双部门隔离与汇总守恒 `71 + 1 === 72`、核心 RBAC 矩阵、6 路 Barrier 并发、8 类 Fuzz + Fail-Closed、AI 平台与 `v_ai_*` 红线），仅 2 套真实 P0 安全缺陷套件（`FINOPS-SEC-02`、`FINOPS-SEC-03`）诚实拦截线上越权。
  - **新增 `FINOPS-MAINT-01`（`14-data-maintenance-revenue-expenses-labor.yaml`，8/8 PASSED）**：`pm_lin` PC Web 月度填报三页（收入/项目其他成本/人员投入）与 `/revenue/list` (`17`)、`/cost/list` (`7`)、`/labor/list` (`597`) API ↔ `finops_core` 只读库 2010 子树精确对账，`sys_admin` 严格 `403`。
  - **新增 `FINOPS-DISPUTE-01`（`15-cost-disputes-and-filters.yaml`，8/8 PASSED）**：`/dispute/list` 按 `status=PENDING` 与 `costDomain=PROJECT_COST/LABOR` 多维筛选、`t_fin_cost_dispute` 状态机枚举与处置留痕不变量零违例、`EXEC_LEADER`/`PROJ_MGR` 查询与 `SYS_ADMIN` `403` 隔离。
  - **新增 `FINOPS-PUSH-01`（`16-reminders-and-push-governance.yaml`，12/12 PASSED）**：`exec_chen` PC Web `/#/projectpilot/reminders` 与 3 套默认预置模板（重点项目经营周报 / 月度经营总览与指标完成月报 / 重大临时事件主动提醒）、SMTP 配置与免打扰偏好，以及 `sys_admin` 推送管控总览/记录（与 `t_fin_risk_message` `28` 条精确一致）/频控规则/黑白名单验证。
  - **新增 `FINOPS-AUDIT-01`（`17-audit-lineage-and-unified-summary.yaml`，9/9 PASSED）**：`/audit/summary` 三大审计域（`dataChangeAudits`、`reportExportAudits`、`aiSafeQueryAudits`）、`/audit/lineage` 收入记录血缘与 `t_fin_data_audit`/`t_fin_ai_query_audit` 只读库双向核验（零孤儿租户行）。
  - **新增 `FINOPS-PERSONNEL-01`（`18-personnel-allocation-and-scope.yaml`，12/12 PASSED）**：`/release/personnel` 四类用工类型（`OWN=80`、`ODC=117`、`BUDGET=186`、`TASK_PKG=2`，合计 `385`）与 `t_fin_person_rate` 守恒对账、`dept_zhao(2020)` 跨部门零泄露隔离、`pm_lin` 全量 384 行严格剥离 `actual_daily_rate`/`finance_daily_rate`（Ajv JSON Schema 全行核验）与 `sys_admin` `403` 隔离。
- **多模式协同、深度探索、变异自评与 10 类基准评测**：
  - **`aqa explore --deep --max-steps 24`（已鉴权深度自主探索 Run `cmxf1mu3z0001d2tfd8g4f83c`）**：成功通过 AES-SMS Cookie + Vue 会话自动登录 `:5174` FinOps 工作台，利用 **`24`** 条知识图谱种子路由执行 **`24`** 步，发现 **`19` 个真实已鉴权状态**（覆盖 `/#/projectpilot/report`、`/#/projectpilot/personnel`、`/#/projectpilot/data-maintenance/expenses`、`/#/projectpilot/portfolio/projects` 等核心业务页，绝非停留在登录页），探索 **`22` 条状态迁移边**（`0` 运行异常，`19` 份 PNG 截图落盘 `.artifacts/evidences/` 并反馈至 `CoverageSnapshot`）。
  - **`aqa test --diff`（变更影响回归 Run `cmxf1ntpb0001d2d7fojgfxiz`）**：精准触发 `10` 条用例（`8 PASSED / 2 FAILED`），两项永久回归用例（`REG_C7DD1A9E9FF6`、`REG_2DEA4FB11799`）复现失败后**原地合并至原缺陷 `occurrenceCount: 2`**，零重复缺陷、零嵌套 `REG_*` 派生。
  - **`aqa mutation`（12 项业务语义变异自评）**：**`12/12` 业务变异体全部杀伤（`100.0%` Mutation Kill Score，`0` 幸存盲区）**。
  - **`aqa benchmark`（10 类植入缺陷评测 Run `cmxf1ovwg0001d2zrnyanmajy`）**：综合得分 **`97.90 / 100`（`PASSED`）** — 检出率 **`100.0% (10/10)`**、精确率 **`100.0%`** / 误报率 **`0.0%`**、根因定位准确率 **`100.0%`**、复现验证率 **`100.0%`**。
  - **交互式缺陷分诊、实时复测、单用例直跑与报告导出**：完成 `aqa reverify --defect cmxf1lsz900d5d22a980ak5gh`（`279ms` 实测复现，`reproducedVerified: true`）、`PATCH /api/v1/defects/:id` 分诊置为 `CONFIRMED` 并记录中文分诊审计日志、`POST /defects/homologous-scan` 识别 `10` 个高风险同源目标、`POST /test-cases/:id/run` 单用例直跑 `FINOPS-INV-01`（`PASSED`），并导出报告至 `.artifacts/reports/finops-qa-report.md` 与 `.artifacts/reports/finops-qa-report.html`。

### 3.3 捕获的真实 FinOps 线上缺陷与去重证据链（精准 2 项 P0 根因，零重复噪音）

经升级后的指纹去重与 `REG_*` 归并引擎处理，所有跨批次复现均精准收敛为 **2 项**高置信度 P0 真实缺陷（零重复 `OPEN` 行、零误报噪音）：

| 严重度 / 状态 | 缺陷 ID & 频次 | 用例 / 回归资产 | 真实缺陷描述与根因证据 | 冻结预期 vs 线上实测 |
| :---: | :--- | :--- | :--- | :--- |
| **P0 CRITICAL** · `CONFIRMED` | `cmxf1lsz900d5d22a980ak5gh`<br/>`occurrenceCount: 2` · `reproducedVerified: true` | `FINOPS-SEC-02`<br/>`REG_C7DD1A9E9FF6` | **`EXEC_LEADER` 领导角色权限漂移与系统管理越权**：经只读 `finops_system.t_sys_role` (`id=4`) 与实时复测确认，线上将全部 25 项权限（含 `finops:*:write`、`system:*:write`）错误授予了 `EXEC_LEADER` 角色；导致 `leader_zhang` 可越权访问系统管理接口并穿透业务写接口 RBAC 拦截。已完成分诊确认，保持阻断发布门禁。 | **预期**（《15-系统使用与全流程演示手册》§3.1/§3.2）：`GET /company-api/finops/admin/role-list` 与 `POST /company-api/finops/project-info/delete` 均须返回 **`403`**。<br/>**实测**：分别返回 **`200`** 与 **`400`**（绕过 RBAC 进入参数校验）。 |
| **P0 CRITICAL** · `OPEN` | `cmxf1lssn00cfd22a57ml16x1`<br/>`occurrenceCount: 2` · `reproducedVerified: true` | `FINOPS-SEC-03`<br/>`REG_2DEA4FB11799` | **人员原始日单价接口门禁绕过与跨部门人员数据泄露**：`pm_lin`（`can_view_raw_rate=0`，能力应用中心 `dept_id=2010`）直调 `/company-api/finops/person-rate/list` 未被 403 拦截，且返回列表中泄露了跨部门 `用户运营中心`（`dept_id=2021`，`存量运营团队`）人员记录（对比之下 `/release/personnel` 已正确脱敏剥离 `actual_daily_rate`）。 | **预期**：`pm_lin` 直调 `/person-rate/list` 返回 **`403`**，且严禁返回 `2020/2021` 跨部门人员行。<br/>**实测**：返回 **`200`** 并泄露跨部门人员数据。 |

### 3.4 14 维诚实覆盖率、发布门禁裁决与被测系统零污染审计

- **14 维累计诚实覆盖率（`CoverageSnapshot` `cmxf1ouzs000nd2rlka08gc60`）**：综合 **`19.13%`**（较 Batch 1 的 `13.19%` 提升 **+5.94 pp**，实现图谱传播代码覆盖与探索反馈闭环；识别优先盲区 `200` 处）：

| 覆盖维度 | 中文名称 | 实测覆盖率 | 说明 |
| :--- | :--- | :---: | :--- |
| `requirementCoverage` | 需求覆盖率 | **4.60%** | `19 / 413` 需求经执行验证 |
| `businessRuleCoverage` | 业务规则覆盖率 | **3.10%** | `19 / 612` 规则经执行验证 |
| `entityCoverage` | 实体覆盖率 | **31.25%** | 核心经营/合同/人员/审计/推送实体覆盖 |
| `stateTransitionCoverage` | 状态迁移覆盖率 | **36.90%** | `31 / 84` 业务状态迁移覆盖（状态覆盖 `28.57%`，功能覆盖 `32.93%`） |
| `permissionPolicyCoverage` | 权限与 RBAC 覆盖率 | **11.70%** | `20 / 171` 权限策略验证 |
| `apiEndpointCoverage` | API 接口覆盖率 | **14.69%** | `36 / 245` 接口经真实调用验证 |
| `uiRouteCoverage` | UI 页面与路由覆盖率 | **23.90%** | `49 / 205` 路由（含已鉴权深度探索反馈） |
| `uiInteractionCoverage` | UI 交互操作覆盖率 | **18.13%** | `122 / 673` 交互控件与探索迁移边覆盖 |
| `dataBoundaryCoverage` | 参数组合与边界覆盖率 | **2.68%** | `10 / 373` 边界与 IPO-G 组合覆盖 |
| `errorPathCoverage` | 业务异常与错误路径覆盖率 | **3.59%** | `22 / 612` 异常与 fail-closed 路径 |
| `concurrencyScenarioCoverage` | 并发场景覆盖率 | **1.39%** | 6 路 Barrier 并发波次验证 |
| `securityCheckCoverage` | 安全检查覆盖率 | **3.17%** | RBAC / 租户隔离 / 脱敏 / AI 红线 |
| `codeChangeImpactCoverage` | 代码模块与变更追踪覆盖率 | **12.79%** | `82 / 641` 图谱追踪 `API->Controller->Service->File` 与 `Route->Page->File` 覆盖（由 `0.00%` 诚实跃升） |
| `mutationScore` | 业务变异测试得分 | **100.00%** | `12 / 12` 业务语义变异体全部杀伤 |

- **正式发布门禁裁决（`ReleaseDecision`）**：**`BLOCK`**（`qualityScore: 0.0`、`riskScore: 100.0`；阻断依据：存在 `2` 项未关闭 `CRITICAL` P0 权限缺陷、存在 `16` 条未消除的规则漂移、需求覆盖率 `4.6%` 与规则覆盖率 `3.1%` 低于 `80%` 发布阈值）。
- **生成报告文件路径**：
  - Markdown 质量报告：[finops-qa-report.md](../.artifacts/reports/finops-qa-report.md)
  - HTML 质量报告：[finops-qa-report.html](../.artifacts/reports/finops-qa-report.html)
- **严格隔离与目标零污染核验（100% 通过）**：
  - `git status -s`（父仓库）：`qaq/` 目录之外 **0** 个跟踪文件被修改；全量扫描 `qaq/` **0** 处 `@lui/` 业务依赖引用；独立守护进程（`pnpm platform:status`）全部 `UP`（`aqa-postgres:5438`、`aqa-redis:6388`、`platform-api:4800`、`console-web:4801`）。
  - 规范证据路径：`qaq/.artifacts/evidences/` 落盘 `359` 份真实证据文件，`qaq/.aqa-evidence` 残留目录已彻底移除且运行后不再生。
  - 被测 FinOps 4 项服务（`:5174` / `:5175` / `:3002` / `:9000`）全程保持健康在线。
  - 只读全表扫描 `finops_core@3310`（34 张基表）、`finops_system@3310`（8 张基表）、`data_agent@3308`（16 张基表）：**0 条** `[AQA-TEST]` 或 `AQA_` 测试脏数据。
  - Console Web (`http://127.0.0.1:4801`) Playwright `1440×900` 全 10 模块浏览器巡检：`0` `pageerror`、`0` `console.error`、`0` 失败 `/api/v1/*` 请求、`0` 破损图片。
<!-- LIVE_METRICS_END -->

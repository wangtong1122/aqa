# AQA 深度架构与六大核心引擎设计（Architecture & Six Core Engines）

> 本文档面向平台架构师、测试研发与贡献者，完整阐述 **Autonomous QA Platform (AQA)** 的分层架构、六大核心引擎内部算法、安全合规与历史缺陷防复发闭环、14 维诚实覆盖模型、13 角色多智能体隔离运行时、三层模型网关、持久化工作流编排、29 表 Prisma 数据模型及 K8s/gVisor 安全沙箱架构。  
> 返回首页：[README.md](../README.md) · 相关参考：[安全合规与历史缺陷防复发指南](./security-and-historical-defects.md) · [Unified Test DSL 参考](./test-dsl-reference.md) · [API 参考](./api-reference.md) · [开发与部署手册](./development-and-deployment.md)

---

## 目录

- [1. 设计哲学与核心架构不变量](#1-设计哲学与核心架构不变量)
- [2. 六大核心引擎深度设计](#2-六大核心引擎深度设计)
  - [2.1 Engine ① 项目认知与知识图谱引擎 (`@aqa/engine-intelligence`)](#21-engine-①-项目认知与知识图谱引擎-aqaengine-intelligence)
  - [2.2 Engine ② 业务建模与漂移检测引擎 (`@aqa/engine-business-model`)](#22-engine-②-业务建模与漂移检测引擎-aqaengine-business-model)
  - [2.3 Engine ③ 系统化测试生成引擎 (`@aqa/engine-test-generation`)](#23-engine-③-系统化测试生成引擎-aqaengine-test-generation)
  - [2.4 Engine ④ 有状态自主探索引擎 (`@aqa/engine-exploration`)](#24-engine-④-有状态自主探索引擎-aqaengine-exploration)
  - [2.5 Engine ⑤ 独立 8 层 Test Oracle 裁决引擎 (`@aqa/engine-oracle`)](#25-engine-⑤-独立-8-层-test-oracle-裁决引擎-aqaengine-oracle)
  - [2.6 Engine ⑥ 质量进化与发布门禁引擎 (`@aqa/engine-evolution`)](#26-engine-⑥-质量进化与发布门禁引擎-aqaengine-evolution)
  - [2.7 安全合规混合审计与历史缺陷防复发闭环](#27-安全合规混合审计与历史缺陷防复发闭环)
- [3. 14 维诚实覆盖与风险评分体系](#3-14-维诚实覆盖与风险评分体系)
- [4. Multi-Agent Runtime（13 逻辑角色与权限隔离）](#4-multi-agent-runtime13-逻辑角色与权限隔离)
- [5. Model Gateway 三层路由与离线确定性回退](#5-model-gateway-三层路由与离线确定性回退)
- [6. Durable Workflow Orchestrator 与实时事件流](#6-durable-workflow-orchestrator-与实时事件流)
- [7. 29 表 Prisma 核心数据模型（ER 总览）](#7-29-表-prisma-核心数据模型er-总览)
- [8. 安全隔离与 K8s/gVisor 运行沙箱架构](#8-安全隔离与-k8sgvisor-运行沙箱架构)

---

## 1. 设计哲学与核心架构不变量

AQA 在架构层面确立了 **6 条不可违背的工程不变量（Architectural Invariants）**：

1. **零业务耦合（Strict Target Decoupling）**：平台源码严禁 `import` 任何被测系统代码或硬编码业务路径；被测系统仅通过 `profiles/<target>.yaml`（`TargetProfileSchema`）声明端点、角色鉴权、只读 DB 与代码扫描范围。
2. **预期冻结不可篡改（SHA-256 Frozen Expectations）**：所有 Unified Test DSL 在编译期（`@aqa/dsl-compiler`）将 `assertions`、`requirements`、`rules` 规范化序列化后计算 SHA-256 `frozenExpectationHash`。执行前与 Oracle 裁决前强制使用 `timingSafeEqual` 双重校验，任何执行器或 Agent 均无法弱化、删除或改写预期。
3. **双侧建模与漂移显性化（Expected vs Actual）**：区分权威规格（`EXPECTED`，源自需求文档/OpenAPI/人工规则）与代码/库现状（`ACTUAL`，源自静态扫描与运行时观测），绝不将线上错误实现默认为“正确标准”。
4. **独立 8 层裁决与 6 态诚实语义（6-State Honest Verdict）**：Oracle 独立于执行器运行，返回 `PASSED | FAILED | INCONCLUSIVE | BLOCKED | INFRA_ERROR | FLAKY`。只要所需证据变量缺失或未定义，严格判为 `INCONCLUSIVE`，绝不静默通过。
5. **只读目标安全红线（Read-Only Target Safety）**：`PolicyEngine.assertReadOnlySql` 经词法脱壳（剥离注释/字面量、暴露 MySQL 条件注释 `/*!...*/`、拦截多语句分号与 37 个 DML/DDL/DCL 关键字）后，仅允许 `SELECT / SHOW / EXPLAIN / DESCRIBE / WITH...SELECT` 查询被测库。
6. **零 Key 确定性可用（Deterministic Offline Fallback）**：未配置 OpenAI / Anthropic / Gemini API Key 时，`ModelGateway` 自动路由至 `LocalHeuristicProvider`，所有编译、执行、8 层 Oracle、IPO-G、`ddmin` 收缩、14 维覆盖与门禁裁决 100% 离线确定性运行。

---

## 2. 六大核心引擎深度设计

```mermaid
flowchart LR
    Repo["目标代码库 + 文档 + OpenAPI + Git Diff"] --> E1["Engine ①\nProject Intelligence"]
    E1 --> KG[("Knowledge Graph\nNodes / Edges / Vectors")]
    KG --> E2["Engine ②\nBusiness Modeling"]
    E2 --> BM[("7 大业务模型\nExpected vs Actual + Drifts")]
    BM --> E3["Engine ③\nTest Generation (9 策略)"]
    BM --> E4["Engine ④\nAutonomous Exploration"]
    E3 --> DSL["DSL Compiler\nSHA-256 Frozen Hash"]
    DSL --> Run["11 大 Runners 执行"]
    E4 --> Run
    Run --> E5["Engine ⑤\nIndependent 8-Layer Oracle"]
    E5 -->|"PASSED / FAILED / INCONCLUSIVE / FLAKY"| E6["Engine ⑥\nQuality Evolution"]
    E6 -->|"REG_* 永久回归 + 同类风险探针"| DSL
    E6 -->|"14 维覆盖 + 变异杀伤率"| Gate["Release Decision\nALLOW / WARN / BLOCK"]
```

---

### 2.1 Engine ① 项目认知与知识图谱引擎 (`@aqa/engine-intelligence`)

源码位置：`engines/intelligence/src/` 与 `packages/knowledge-graph/src/`。

#### 多语言与多模态解析管线

`ProjectIntelligenceEngine.analyzeProject()` 通过 `scanRepositoryFiles` 扫描目标仓库（严格遵守 `excludePaths` 排除 `node_modules`、`.git`、`dist`、`target`、`qaq`、`.codegraph` 等），并将文件分发至 **8 个专用解析器**：

| 解析器模块 | 目标文件类型 | 提取的知识节点与语义 |
| :--- | :--- | :--- |
| `file-scanner.ts` | 全仓库目录 | 文件分类、扫描白名单与排除规则执行 |
| `ts-nestjs-analyzer.ts` | `.ts` / `.tsx` / `.prisma` | NestJS `@Controller` / `@Get` / `@Post` 路由、Service 类、Enum 枚举、前端 API 调用、Prisma Model/Field/Unique 约束 |
| `vue-analyzer.ts` | `.vue` / Vue Router `.ts` | Vue 3 SFC 页面组件、交互按钮/表单/事件 (`ACTION`)、Router 路由表 (`ROUTE`)、菜单与重定向规则 |
| `java-spring-analyzer.ts` | `.java` | Spring `@RestController` / `@RequestMapping` / `@GetMapping` / `@PostMapping`、`@PreAuthorize` 权限注解、Service、`@TableName` 实体映射、Java Enum |
| `sql-analyzer.ts` | `.sql` | `CREATE TABLE` 字段/主键/唯一键/外键约束、`CREATE VIEW`（特别是 `v_ai_*` 安全视图） |
| `openapi-analyzer.ts` | `.yaml` / `.json` / 远程 URL | OpenAPI 3.x 路径、HTTP Method、参数/响应 Schema |
| `markdown-analyzer.ts` | `.md` 需求与设计文档 | 标题大纲、需求条目、规则候选、引用的 API/表/视图及“已下线/废弃 (`markedRetired`)”标记 |
| `git-diff-analyzer.ts` | Git 历史提交 | 只读 `git diff` 变更文件列表，驱动知识图谱 BFS 影响半径计算 |

#### 知识图谱与影响半径算法

`@aqa/knowledge-graph` 将解析结果持久化到 `KnowledgeNode`（含 `Float[]` 语义向量）和 `KnowledgeEdge`：
- **核心节点类型**：`FILE`、`MODULE`、`PAGE`、`ROUTE`、`ACTION`、`CONTROLLER`、`SERVICE`、`API_ENDPOINT`（`propertiesJson` 携带 `httpMethod` 与 `hasPathParams` 元数据）、`TABLE`、`VIEW`、`REQUIREMENT`、`PERMISSION`。
- **核心关系边**：`CONTAINS`、`RENDERS`、`CALLS`、`HANDLES`、`QUERIES`、`REQUIRES_PERMISSION`、`IMPLEMENTS`。
- **变更影响半径（`analyzeGitDiffImpact`）**：以变更 `FILE` 节点为起点，在知识图谱上执行广度优先搜索（BFS），沿调用/依赖边反向与正向传播至受影响的 `API_ENDPOINT`、`ROUTE`、`Feature` 与 `TestCase`，为 `aqa test --diff` 提供精准增量测试集。

---

### 2.2 Engine ② 业务建模与漂移检测引擎 (`@aqa/engine-business-model`)

源码位置：`engines/business-model/src/engine.ts`、`drift-detector.ts`。

#### 7 大规范化业务模型

| 编号 | 模型名称 | 对应 Prisma 表 / 存储 | 构建来源与核心不变量 |
| :---: | :--- | :--- | :--- |
| **1** | **业务实体模型 (BusinessEntity)** | `BusinessEntity` | 合并 SQL 表、视图、Prisma 模型与文档提及实体；自动推断多租户隔离（`company_id`/`tenant_id`）、唯一键、财务数值精度、软删除（`delete_flag`）及 `v_ai_*` 只读视图不变量 |
| **2** | **业务规则模型 (BusinessRule)** | `BusinessRule` | 双侧存储（`modelSide: EXPECTED \| ACTUAL`），维护 `trustLevel`、`approvalStatus`、`driftStatus` 与 `counterpartRuleId` 双向关联 |
| **3** | **状态机模型 (StateMachine)** | `StateMachine` | 从代码枚举与文档状态说明构建初始态（`DRAFT`/`OPEN`/`INIT` 等）、正向跃迁链及终态不可回退负向不变量（如 `CLOSED`/`ARCHIVED` 禁止回退到初态） |
| **4** | **权限策略模型 (PermissionPolicy)** | `PermissionPolicy` | 融合 `TargetProfile.actors` 权限声明与控制器 `@PreAuthorize`/角色守卫注解，形成 `(role, resource, actions, effect, tenantScoped)` 策略集 |
| **5** | **功能域模型 (Feature)** | `Feature` | 按语义路径聚合页面路由、API 端点与关联表，自动推断关键等级（`P0`/`P1`/`P2`）与风险评分 |
| **6** | **需求规格模型 (Requirement)** | `Requirement` | 结构化抽取文档需求编号、验收标准与关联实体/接口引用 |
| **7** | **用户动作目录 (Action Catalog)** | `KnowledgeNode (ACTION)` | 归纳页面可交互控件、提交动作与触发接口的映射 |

#### Expected vs Actual 可信度层级与漂移检测

```mermaid
flowchart TD
    Docs["需求文档 / OpenAPI / TargetProfile / 人工规则"] -->|"modelSide = EXPECTED"| Trust["可信度分级\nAUTHORITATIVE > HIGH > MEDIUM"]
    Code["源码静态扫描 / SQL Schema / 运行时观测"] -->|"modelSide = ACTUAL"| LowTrust["参考级\nLOW / UNVERIFIED"]
    Trust --> Detector["Drift Detector (detectExpectedVsActualDrift)"]
    LowTrust --> Detector
    Detector --> Sync["IN_SYNC (规范与实现一致)"]
    Detector --> Drift["DRIFT_DETECTED (触发门禁与规则审阅)"]
    Drift --> D1["MISSING_ENDPOINT_IN_ACTUAL (文档有、代码缺)"]
    Drift --> D2["RETIRED_ENDPOINT_STILL_EXPOSED (已声明下线、仍暴露)"]
    Drift --> D3["MISSING_VIEW_IN_ACTUAL / RETIRED_ENTITY_REFERENCED"]
    Drift --> D4["MISSING_TABLE_IN_ACTUAL"]
```

当 `EXPECTED` 规格与 `ACTUAL` 实现存在冲突（例如权限矩阵中某角色按手册应严格只读，但数据库角色表授予了全量写权限），规则标记为 `DRIFT_DETECTED` 并在 `metadataJson` 中记录可读的中英文 `driftReason`，需在控制台「业务规则中心」经人工确认后方可用于发布放行。

---

### 2.3 Engine ③ 系统化测试生成引擎 (`@aqa/engine-test-generation`)

源码位置：`engines/test-generation/src/index.ts`。

#### 9 大系统化测试生成策略

| 细粒度生成策略 | 规范化策略枚举 (`GenerationStrategy`) | 核心生成逻辑与目标 |
| :--- | :--- | :--- |
| `EQUIVALENCE` | `EQUIVALENCE_BOUNDARY` | 面向真实 `ACTUAL` 存活 `GET` 端点自动注入 `actor.login` 并构造等价类正向校验 |
| `BOUNDARY` | `EQUIVALENCE_BOUNDARY` | 针对数值/分页/日期参数构造零值、负值、极值与空值边界用例 |
| `COMBINATORIAL` | `DECISION_TABLE` | 调用内置 **IPO-G ($t=2$)** 算法生成最小完备成对参数组合覆盖阵 |
| `STATE_MACHINE` | `STATE_TRANSITION` | 基于 `StateMachine` 模型同时覆盖合法正向跃迁与终态非法回退拦截 |
| `PROPERTY` | `PROPERTY_BASED` | 结合 `PropertyRunner` (`fast-check`) 随机生成大样本验证会计恒等式与除零保护 |
| `FUZZ` | `CONTRACT_SCHEMA` | 调用 `FuzzRunner` 8 类畸形/注入/边界语料探测接口防崩溃与零 500 堆栈泄露 |
| `METAMORPHIC` | `PROPERTY_BASED` | 构造无需先验真值的蜕变关系（分页守恒、筛选子集单调性、跨部门并集守恒） |
| `CONCURRENCY` | `CONCURRENCY_CHAOS` | 使用 `parallel` + Barrier 同步波次探测并发读一致与写防重 |
| `MUTATION` | `SECURITY_ABUSE` | 面向多角色权限策略生成越权访问与跨租户隔离对抗测试 |

#### 纯 TypeScript IPO-G 成对组合算法

`generatePairwiseCoveringArray(parameters)` 实现标准的 **In-Parameter-Order-General ($t=2$)** 算法：
1. **域大小降序排序**：按各参数取值集合大小降序排列。
2. **前两参笛卡尔积**：构造前两个参数的完整组合矩阵作为基础行集。
3. **水平扩展（Horizontal Growth）**：依次引入第 $k$ 个参数，为每个已有行选择能覆盖最多未覆盖数对（$\Pi$）的取值。
4. **垂直扩展（Vertical Growth）**：对仍未覆盖的数对，优先填入存在 `DONTCARE` 空槽的新行，否则追加新行，最后贪心填充剩余 `DONTCARE` 槽位。
5. **完备性自检**：`verifyPairwiseCoverage` 校验生成的覆盖阵对全部参数两两组合达成 **100%** 覆盖。

#### 覆盖盲区闭环补测（`generateForBlindSpots`）

接收 `CoverageCalculator` 产出的优先级盲区列表（未覆盖 API、UI 路由、权限策略、核心功能），自动筛选有效端点、补齐多角色 `actor.login` 鉴权步骤并编译生成带 SHA-256 冻结哈希的针对性 DSL 用例，实现“**覆盖分析 → 一键补测 → 执行验证 → 覆盖率爬升**”的自动化闭环。

---

### 2.4 Engine ④ 有状态自主探索引擎 (`@aqa/engine-exploration`)

源码位置：`engines/exploration/src/index.ts`。

#### 状态指纹归一化（State Fingerprinting）

为避免时间戳、UUID、随机主键或缓存刷新参数导致 SPA 页面状态爆炸，`computeStateFingerprint()` 按如下确定性公式生成 32 位十六进制指纹：

$$\text{Fingerprint} = \text{SHA256}\Big(\text{canonicalRoute} + \text{actorRole} + \text{sortedControlsSig} + \text{modalState} + \text{keyDataShape}\Big)_{0..32}$$

- **路由归一化 (`normalizeRouteForFingerprint`)**：将路径与 Hash 中的 UUID 替换为 `:uuid`、数字 ID 替换为 `:id`、ISO 时间戳替换为 `:ts`，并剔除 `t/_t/ts/timestamp/nonce/requestid/traceid/token/rand` 等动态参数。
- **数据结构形状 (`keyDataShape`)**：提取表头列名、行数分桶（`empty | single | list`）、表单字段名与弹窗标题，使“同一业务页面不同记录”聚合成同一语义状态，而“弹窗展开 / 空态 / 列表态 / 不同角色视角”精确区分。

#### 加权探索价值打分公式（Exploration Value Scorer）

每个候选探索动作（路由跳转或安全控件点击）均由 `scoreExplorationAction` 实时打分：

$$\text{Score} = 0.30 \cdot \text{novelty} + 0.25 \cdot \text{businessRisk} + 0.20 \cdot \text{ruleCoverage} + 0.15 \cdot \text{diffRelevance} + 0.10 \cdot \text{defectRelevance} - \text{repeatPenalty} - \text{costPenalty}$$

支持 **5 种前沿队列调度策略**：`BFS`、`DFS`、`COVERAGE_GUIDED`、`RISK_GUIDED`、`BEAM_SEARCH`。

#### 8 类自主探索测试画像（Exploration Personas）

| 画像枚举 | 视口规格 | 风险偏置 | 新颖偏置 | 偏好探索焦点 |
| :--- | :---: | :---: | :---: | :--- |
| `FIRST_TIME_USER` | `1440×900` | `0.40` | `1.00` | 首页、概览、驾驶舱、引导页 |
| `POWER_USER` | `1440×900` | `0.70` | `0.85` | 报表、明细、导出、高级筛选与配置 |
| `IMPATIENT_USER` | `1440×900` | `0.65` | `0.75` | 快速查询、频繁切换、连续刷新 |
| `CHAOS_MONKEY` | `1280×800` | `0.85` | `0.90` | 弹窗、抽屉、关闭与取消边界交互 |
| `SECURITY_TESTER` | `1440×900` | `1.00` | `0.80` | 角色、权限、用户管理、系统设置 |
| `TENANT_BOUNDARY_PROBE` | `1440×900` | `1.00` | `0.85` | 公司、租户、部门树、组织切换 |
| `CONCURRENT_OPERATOR` | `1440×900` | `0.85` | `0.70` | 审批流、多标签页并发业务操作 |
| `MOBILE_DEGRADED_USER` | `390×844` | `0.55` | `0.80` | 移动端菜单、底部 Tab、列表与详情 |

#### 认证 SPA 安全探索与不变量实时守卫

- **自动认证与多路由播种**：支持依据 `TargetProfile.actors` 自动完成 Cookie/AES-SMS 鉴权或登录态注入，并从知识图谱 `ROUTE` 节点播种非参数化安全路由。
- **Element Plus / SPA 控件发现与破坏性操作拦截**：自动展开 `.el-sub-menu__title` 并发现 `.el-menu-item`、`[role="tab"]`、`.el-tabs__item`、`.van-tabbar-item` 等控件；严格拦截包含“删除/停用/禁用/注销/退出/重置/保存/提交/确认/新增/创建/导入/导出/delete/remove/logout/reset”等破坏性关键词的控件，保障只读探索安全。
- **6 类实时异常守卫**：每个状态自动校验 `CONSOLE_ERROR`、`PAGE_ERROR`、`HTTP_5XX`、`BLANK_SCREEN`、`UI_NAN_OR_UNDEFINED`（检测页面泄露 `NaN`/`Infinity`/`undefined`）、`UI_ERROR_OVERLAY`，每个新发现状态自动全页截图落盘至 `EvidenceStore` 并输出状态跃迁图（`states` + `transitions`）。

---

### 2.5 Engine ⑤ 独立 8 层 Test Oracle 裁决引擎 (`@aqa/engine-oracle`)

源码位置：`engines/oracle/src/index.ts`。

```mermaid
sequenceDiagram
    participant Runner as 11 大执行器集群
    participant Policy as PolicyEngine (防篡改校验)
    participant Oracle as Engine ⑤ TestOracleEngine
    participant DB as PostgreSQL (TestExecution)

    Runner->>Oracle: 提交 CompiledPlan + PlanExecutionResult (variables & stepResults)
    Oracle->>Policy: assertFrozenExpectationsIntact(plan, assertions, requirements, rules)
    alt 哈希不匹配 (任何增删改弱化)
        Policy-->>Oracle: 抛出 FrozenExpectationViolationError
    else SHA-256 timingSafeEqual 校验通过
        Oracle->>Oracle: 按 P0 -> P1 -> P2 严格排序断言
        Oracle->>Oracle: 逐层评估 8 层断言 (缺失目标变量 => INCONCLUSIVE)
        Oracle->>Oracle: 按 6 态优先级聚合最终 Verdict
        Oracle->>DB: 持久化 verdict / frozenHashVerified / oracleSummaryJson (layerBreakdown)
    end
```

#### 8 层验证体系与优先级

| 层级枚举 (`OracleLayer`) | 验证关注点 | 典型断言类型 |
| :--- | :--- | :--- |
| `UI` | 前端渲染、路由重定向、零控制台报错、截图证据 | `no_console_errors`, `equals`, `not_empty` |
| `API` | HTTP 状态码、响应结构、错误码契约 | `equals`, `http_status_in`, `contains`, `gt/gte/lt/lte` |
| `CONTRACT` | JSON Schema 强契约、字段类型与格式 | `json_schema` (Ajv + ajv-formats) |
| `DATABASE` | 只读 MySQL/PG 账本实查、行级零违例、API-DB 对账 | `metamorphic_sum`, `equals`, `accounting_identity` |
| `EVENT_CACHE` | 缓存/事件异步最终一致性与状态传播 | `equals`, `not_empty`, `truthy` |
| `BUSINESS_INVARIANT` | 会计恒等式、金额守恒、蜕变关系、状态机不变量 | `accounting_identity`, `metamorphic_equals/lte/sum` |
| `SECURITY_PERMISSION` | 401/403 门禁、多租户集合不相交/子集包含、PII 脱敏 | `set_disjoint`, `set_subset`, `equals`, `http_status_in` |
| `AI_SEMANTIC` | AI 安全视图红线、算术精确度、SSE 去重、评分阈值 | `equals`, `gte`, `contains` |

- **优先级分级**：断言严格按 `P0`（阻断级核心业务/资金/安全不变量）→ `P1`（重要功能与体验）→ `P2`（辅助提示）顺序评估，并分别统计 `p0FailedCount`、`p1FailedCount`、`p2FailedCount`。
- **6 态诚实裁决优先级（由高到低）**：
  1. `INFRA_ERROR`：执行器或被测基础设施故障（网络不可达、DB 断开等）。
  2. `BLOCKED`：触发策略护栏或预算耗尽阻断。
  3. `FAILED`：任一断言失败或执行步骤失败。
  4. `INCONCLUSIVE`：任一断言因目标变量缺失/非有限数值无法判定，或用例未定义任何冻结断言。
  5. `FLAKY`：所有断言通过，但存在步骤首次失败经重试后才通过（`retriesUsed > 0`）。
  6. `PASSED`：SHA-256 校验通过、零失败、零不确定、零重试波动，全部冻结断言一次通过。

---

### 2.6 Engine ⑥ 质量进化与发布门禁引擎 (`@aqa/engine-evolution`)

源码位置：`engines/evolution/src/index.ts`。

#### 1. 10 大跨项目规范缺陷模式（Canonical Defect Patterns）

| 模式签名 | 分类 (`DefectCategory`) | 典型根因与防复发规则 |
| :--- | :--- | :--- |
| `PAT_TENANT_ISOLATION_BREACH` | `SECURITY_PERMISSION` | 查询缺失 `companyId/tenantId/deptId` 过滤；强制多角色 `set_disjoint` 校验 |
| `PAT_VERTICAL_RBAC_BYPASS` | `SECURITY_PERMISSION` | 接口缺失权限守卫或角色授权越界；全量写/管理接口跑 RBAC 矩阵 |
| `PAT_FINANCIAL_IDENTITY_DRIFT` | `DATA_INTEGRITY` | 浮点舍入、重复 Join 或公式不一致；强制 API+DB 恒等式误差 `<= 0.01` |
| `PAT_DIVISION_BY_ZERO_NAN` | `BUSINESS_RULE_VIOLATION` | 比率/毛利率分母为 0 溢出 `NaN`/`Infinity`/500；注入分母 0 性质测试 |
| `PAT_ILLEGAL_STATE_TRANSITION` | `BUSINESS_RULE_VIOLATION` | 终态非法回退未受守卫拦截；使用 `StateRunner` 验证禁止跃迁表 |
| `PAT_CONCURRENT_DUPLICATE_WRITE` | `CONCURRENCY_RACE` | 缺唯一索引/幂等键导致并发双写；Barrier 波次校验 `expectMaxSucceeded=1` |
| `PAT_SILENT_ERROR_SWALLOWING` | `API_CONTRACT` | 宽泛 `try/catch` 吞掉 500 返回空 200；Chaos 探测下线接口 410 与 Fail-Closed |
| `PAT_SENSITIVE_DATA_EXPOSURE` | `SECURITY_PERMISSION` | 响应或日志泄露明文手机号、身份证、密码哈希或单价；强制字段白名单与脱敏 |
| `PAT_UI_RUNTIME_CRASH_OR_BLANK` | `UI_UX` | 空指针或路由异常致白屏/`pageerror`；多画像自主探索持续巡检 |
| `PAT_AI_PROTOCOL_OR_REDLINE_DRIFT` | `AI_HALLUCINATION_DRIFT` | AI 协议格式错、SSE 重复块、算术幻觉或越权查敏感表；`AiEvalRunner` 红线评测 |

#### 2. 指纹去重、Zeller `ddmin` 最小复现与 18 字段证据链

- **缺陷指纹去重**：计算 `SHA256(projectId : category : patternSignature : normalizedTitle).slice(0, 24)` 作为唯一 `fingerprint`。当同一项目下已存在处于 `OPEN | CONFIRMED | IN_PROGRESS` 状态的同指纹缺陷时，自动合并更新而非重复建单，累加 `occurrenceCount`、合并去重 `evidenceUrisJson`、保留更短的最小复现 DSL 与更高置信度。
- **Zeller Delta-Debugging (`shrinkFailingDsl`)**：对失败的 DSL 步骤序列执行经典双阶段 `ddmin` 算法：
  - *Phase 1（激进块保留）*：将步骤划分为 $n$ 块（初始 $n=2$），测试仅保留其中 1 块能否稳定复现失败；若能则直接收缩并重置 $n=2$。
  - *Phase 2（补集剔除）*：若单块无法复现，测试剔除其中 1 块后的补集能否复现；若能则收缩并令 $n = \max(n-1, 2)$。
  - 若均未收缩则加倍粒度 $n = \min(\text{len}, 2n)$，直至产出 **1-minimal** 最小复现 DSL YAML，并自动生成带 SHA-256 锁定的永久回归用例 `REG_<FINGERPRINT>`！
- **18 字段完整证据链**：`expectedBehavior`、`actualBehavior`、`rawSteps`、`shrunkReproDsl`、`screenshotUri`、`videoUri`、`apiTrace`、`dbDiff`、`serverLogSnippet`、`traceId`、`suspectedCode`（关联知识图谱文件与符号）、`rootCause`、`confidence`（多信号融合置信度最高 `0.98`）、`regressionTestCaseId`、`reproducedVerified`、`reproCommand`（可直接执行 `pnpm aqa test --case REG_...`）、`affectedActors`、`evidenceUris`。

#### 3. 同类风险扫描、业务变异自评估与发布门禁

- **同类风险扫描 (`scanHomologousRisks`)**：发现某类缺陷（如权限绕过或数据隔离漏洞）后，基于知识图谱检索同类型、同模块的未测兄弟端点/页面，自动生成批量安全与不变量探针用例。
- **业务变异自评估 (`runBusinessMutationEvaluation`)**：将业务语义变异体（覆盖租户隔离失效、会计公式扰动、敏感字段未脱敏、并发防重移除、500 吞错、RBAC 绕过、非法状态跃迁、除零未保护、原始单价脱敏绕过、审计快照跳过、内置角色保护失效、商机售前加总破坏等）投入当前已编译测试集，计算 **Mutation Kill Score** 并曝光幸存变异体对应的测试盲区。
- **发布门禁裁决 (`evaluateReleaseDecision`)**：依据 `TargetProfile.releaseGates` 阈值综合评估 Open CRITICAL/HIGH 缺陷数、P0 失败数、规则漂移数、需求/规则覆盖率、变异杀伤率以及**最新一次 `SecurityAuditRun` 合规裁决与严重安全发现**，输出 `ALLOW`、`WARN` 或 `BLOCK` 决策及详细阻断原因清单。

---

### 2.7 安全合规混合审计与历史缺陷防复发闭环

源码位置：`runners/security-runner/src/corporate-compliance.ts`、`engines/evolution/src/index.ts`、`apps/platform-api/src/services/security-compliance.service.ts`、`apps/workflow-worker/src/`。完整实践指南参见 [历史缺陷防复发记忆库与安全合规测试完整指南](./security-and-historical-defects.md)。

```mermaid
flowchart LR
    subgraph Hist["人工历史缺陷防复发闭环"]
        Manual["人工录入 / JSON·YAML 批量导入\nDefect (source = MANUAL | IMPORTED)"]
        Pat["沉淀 DefectPattern\n(source = MANUAL / LEARNED)"]
        Reg["编译永久回归用例 REG_*\n(isRegression = true + SHA-256 锁)"]
        Hom["全项目同类风险扫描 HOM_*\n(基于 KnowledgeGraph 兄弟节点)"]
        WF["WorkflowWorker 强制回归\nFULL / CHANGE_IMPACT 自动合并 REG_*"]
    end

    subgraph Sec["安全与公司内部合规混合审计闭环"]
        Rules["SecurityComplianceRule (Model 28)\n14 条内置基线 + 自定义企业规范"]
        Audit["runCorporateSecurityAudit()\n越权矩阵 + 加解密脱敏 + 静态/SQL/只读DB"]
        AuditRun["SecurityAuditRun (Model 29)\ncomplianceScore + verdict + findingsJson"]
        ToDefect["一键转缺陷 -> Defect\n(SECURITY_PERMISSION)"]
    end

    Manual --> Pat & Reg & Hom
    Reg --> WF
    Hom --> WF
    Rules --> Audit --> AuditRun
    AuditRun --> ToDefect --> Manual
    AuditRun -->|"FAIL / CRITICAL 加权"| Gate["ReleaseDecision 发布门禁"]
    WF -->|"REG_* 失败即阻断"| Gate
```

- **人工历史缺陷防复发闭环**：`QualityEvolutionEngine.recordManualHistoricalDefect` / `batchImportHistoricalDefects` 校验输入并计算确定性指纹去重后，一条指令同步完成 ① 关联/沉淀 `DefectPattern`（供 `TestGenerationEngine.loadActivePreventionPatterns` 自动引用）、② 编译或合成带 SHA-256 冻结哈希的 `REG_*` 永久回归用例、③ 触发全项目同类端点/页面扫描并落库 `HOM_*` 探针用例。后续所有 `FULL` 与 `CHANGE_IMPACT`（`--diff`）工作流均强制纳入活跃 `isRegression: true` 用例，从架构上杜绝历史问题静默复发。
- **安全与公司内部合规混合审计闭环**：以 **Model 28 `SecurityComplianceRule`** 与 **Model 29 `SecurityAuditRun`** 为持久化底座，支持 6 大合规域（`PRIVILEGE_ESCALATION`、`CRYPTO_STANDARD`、`DATA_PRIVACY`、`CORPORATE_GOVERNANCE`、`API_SECURITY`、`AI_SECURITY`）与 8 种检查机制（`RBAC_MATRIX`、`CRYPTO_STATIC`、`CRYPTO_RUNTIME`、`PII_SCAN`、`SQL_SCHEMA`、`HTTP_HEADER_RUNTIME`、`CODE_REGEX`、`CUSTOM`）。静态扫描严格排除 `qaq/` 与依赖目录并自动脱敏密钥证据，运行时审计通过可插拔鉴权获取真实多角色 `ActorSession` 并经 `PolicyEngine.assertReadOnlySql` 护栏执行只读数据库口令摘要核验；审计发现既可直接联动 `ReleaseDecision` 发布门禁，也可通过「一键转缺陷」回流至历史缺陷防复发闭环。

---

## 3. 14 维诚实覆盖与风险评分体系

源码位置：`packages/coverage-core/src/calculator.ts` 与 `packages/risk-engine/src/`。

AQA 遵循 **“诚实作用域原则（Honest Scope Denominator）”**：任何维度的分母严格等于当前项目已发现的实体总量，未发现域记为 `NOT_DISCOVERED`（`0%`），绝不凭空编造 100% 覆盖率。

| # | 覆盖维度 (`CoverageSnapshot` 列 / 维度键) | 计算来源与增强机制 |
| :---: | :--- | :--- |
| 1 | **需求覆盖** (`requirementCoverage` / `requirement`) | 关联需求编码且至少存在一条 `PASSED` 执行记录 |
| 2 | **业务规则覆盖** (`businessRuleCoverage` / `businessRule`) | 关联规则编码且通过冻结断言验证（漂移规则同步上报盲区） |
| 3 | **业务实体覆盖** (`entityCoverage` / `feature` 映射) | 已发现表/视图/实体在通过用例中被真实校验 |
| 4 | **状态与状态跃迁覆盖** (`stateTransitionCoverage` / `state`, `stateTransition`) | 状态机各状态及 `(from -> to)` 跃迁被 `STATE_TRANSITION` 用例通过覆盖 |
| 5 | **权限策略覆盖** (`permissionPolicyCoverage` / `permission`) | 角色-资源策略被 `SECURITY_PERMISSION` 断言或 `SECURITY_ABUSE` 用例验证 |
| 6 | **API 端点覆盖** (`apiEndpointCoverage` / `api`) | 归一化 URL 匹配已发现 `API_ENDPOINT` 且执行通过 |
| 7 | **UI 路由/页面覆盖** (`uiRouteCoverage` / `page`) | 结合浏览器 DSL 用例 **+ 自主探索 (`EXPLORATORY`) 访问的 `canonicalRoute` 闭环回流** |
| 8 | **UI 交互动作覆盖** (`uiInteractionCoverage` / `action`) | 结合 UI 用例步骤 **+ 自主探索点击的控件与状态跃迁回流** |
| 9 | **参数组合与数据边界覆盖** (`dataBoundaryCoverage` / `parameterCombination`) | 等价类、边界值、IPO-G 组合与性质测试通过量对比 API+实体基数 |
| 10 | **业务异常与错误路径覆盖** (`errorPathCoverage` / `businessException`) | 预期 4xx/5xx/拒绝/异常分支的负向用例通过量 |
| 11 | **并发与竞态场景覆盖** (`concurrencyScenarioCoverage`) | `CONCURRENCY_CHAOS` / `parallel` Barrier 并发场景通过率 |
| 12 | **安全检查覆盖** (`securityCheckCoverage`) | RBAC 矩阵、租户隔离、脱敏、自改权限防护等安全断言通过率 |
| 13 | **代码分支与变更影响覆盖** (`codeChangeImpactCoverage` / `codeBranch`) | **知识图谱传播追踪**：当 `API_ENDPOINT` 或 `ROUTE/PAGE` 验证通过时，沿 `KnowledgeEdge` 传播至直接关联的 `CONTROLLER -> SERVICE -> FILE` 与 `diffFiles`（未验证节点仍保持 0%） |
| 14 | **变异杀伤得分** (`mutationScore`) | 最新一次 `MutationRun` 的业务变异体杀伤百分比 |

同时，Coverage Engine 为每个 `Feature` 计算 4 态健康地图（`VERIFIED | HAS_DEFECTS | UNCONFIRMED_RULE | BLIND_SPOT`），`RiskEngine` 则融合业务关键度、变更影响、规则漂移、覆盖缺口与历史缺陷频次输出 `GET /api/v1/projects/:id/risks` 高风险热点 Top 榜单。

---

## 4. Multi-Agent Runtime（13 逻辑角色与权限隔离）

源码位置：`packages/agent-sdk/src/roles.ts`、`apps/agent-runtime/src/`、`agents/*`、`skills/*`。

### 3 条绝对权限安全红线（写死于 `ROLE_POLICIES` 校验层）
- **零角色拥有 `MUTATE_FROZEN_EXPECTATIONS`**：任何 Agent 均无法篡改或弱化编译期锁定的测试预期。
- **零角色拥有 `MODIFY_TARGET_CODE`**：AQA 严禁越界修改被测系统源码。
- **零角色拥有 `RUN_DESTRUCTIVE_DB`**：任何 Agent 均无法向被测数据库执行写/删/改 DDL/DML。

### 13 逻辑 Agent 角色权限矩阵

| # | 逻辑角色 (`AgentRole`) | 默认模型层 | 独立执行 | 允许权限 (`allowedPermissions`) | 关键禁止权限 (`forbiddenPermissions`) | 默认技能 (`Skills`) |
| :-: | :--- | :---: | :---: | :--- | :--- | :--- |
| 1 | `qa-supervisor` | `REASONING` | 否 | `ORCHESTRATE_AGENTS`, `ISSUE_RELEASE_VERDICT`, `AUDIT_COVERAGE` | 冻结预期/改目标代码/写库 | `functional-testing`, `defect-investigation` |
| 2 | `requirement-analyst` | `REASONING` | 否 | `ANALYZE_SOURCE`, `MUTATE_BUSINESS_MODELS` | 冻结预期/**执行测试**/改代码/写库 | `functional-testing`, `consistency-testing` |
| 3 | `code-analyst` | `ECONOMICAL` | 否 | `ANALYZE_SOURCE` | 冻结预期/**执行测试**/改代码/写库 | `consistency-testing` |
| 4 | `business-modeler` | `REASONING` | 否 | `ANALYZE_SOURCE`, `MUTATE_BUSINESS_MODELS` | 冻结预期/**执行测试**/改代码/写库 | `state-machine-testing`, `permission-testing`, `consistency-testing` |
| 5 | `risk-analyst` | `REASONING` | 否 | `ANALYZE_SOURCE`, `AUDIT_COVERAGE` | 冻结预期/**执行测试**/改代码/写库 | `permission-testing`, `fault-injection` |
| 6 | `test-designer` | `REASONING` | 否 | `AUTHOR_NEW_DSL`, `ANALYZE_SOURCE` | 冻结预期/**执行测试**/改代码/写库 | `functional-testing`, `state-machine-testing`, `permission-testing`, `consistency-testing` |
| 7 | `ui-explorer` | `VISION` | 否 | `EXECUTE_TESTS` | 冻结预期/**编写 DSL**/**审批规则**/改代码/写库 | `functional-testing`, `state-machine-testing` |
| 8 | `scenario-explorer` | `ECONOMICAL` | 否 | `EXECUTE_TESTS` | 冻结预期/**编写 DSL**/**审批规则**/改代码/写库 | `functional-testing`, `state-machine-testing`, `consistency-testing` |
| 9 | `adversarial-tester` | `REASONING` | 否 | `EXECUTE_TESTS` | 冻结预期/**编写 DSL**/**审批规则**/改代码/写库 | `permission-testing`, `fault-injection` |
| 10 | `test-verifier` | `REASONING` | **是** | `EXECUTE_TESTS`, `RECORD_DEFECTS` | 冻结预期/**编写 DSL**/**审批规则**/**改业务模型**/改代码/写库 | `consistency-testing`, `defect-investigation` |
| 11 | `bug-investigator` | `REASONING` | **是** | `RECORD_DEFECTS`, `ANALYZE_SOURCE`, `AUTHOR_NEW_DSL` | 冻结预期/**审批规则**/改代码/写库 | `defect-investigation`, `consistency-testing` |
| 12 | `coverage-auditor` | `ECONOMICAL` | **是** | `AUDIT_COVERAGE`, `ANALYZE_SOURCE` | 冻结预期/**执行测试**/改代码/写库 | `functional-testing`, `mutation-testing` |
| 13 | `evolution-agent` | `REASONING` | **是** | `RUN_MUTATION_TESTS`, `AUDIT_COVERAGE`, `ISSUE_RELEASE_VERDICT`, `AUTHOR_NEW_DSL` | 冻结预期/改代码/写库 | `mutation-testing`, `defect-investigation` |

> **7 套标准化 Testing Skills**（位于 `qaq/skills/`，每个包均包含 `manifest.json`、`SKILL.md` 及 `templates/sample-case.yaml`）：`functional-testing`、`state-machine-testing`、`permission-testing`、`consistency-testing`、`fault-injection`、`defect-investigation`、`mutation-testing`。

---

## 5. Model Gateway 三层路由与离线确定性回退

源码位置：`packages/model-gateway/src/`。

```mermaid
flowchart LR
    Agent["13 Agent Roles / AI-Eval"] --> GW["ModelGateway"]
    GW --> Budget["TokenBudgetTracker\nToken / 请求数 / USD 预算检查"]
    Budget --> Tier{"模型能力分层 (ModelTier)"}
    Tier -->|"复杂推理 / 根因 / 规则建模"| R["REASONING\n(AQA_MODEL_REASONING)"]
    Tier -->|"代码扫描 / 常规执行 / 覆盖审计"| E["ECONOMICAL\n(AQA_MODEL_ECONOMICAL)"]
    Tier -->|"UI 截图视觉理解与布局巡检"| V["VISION\n(AQA_MODEL_VISION)"]
    R & E & V --> Selector{"Provider 路由选择\nAQA_MODEL_PROVIDER"}
    Selector -->|"Key 已配置"| Remote["OpenAI / Anthropic / Gemini"]
    Selector -->|"无 Key / mock / 远程超时异常"| Local["LocalHeuristicProvider\n(确定性本地启发式回退)"]
    Remote -.->|"fallbackToLocal=true"| Local
    Local --> Schema["completeJson() + Zod 强校验"]
    Remote --> Schema
```

- **配置灵活性**：支持 `AQA_MODEL_PROVIDER=auto|openai|anthropic|gemini|mock|local-heuristic`，默认 `fallbackToLocal: true`。
- **预算防护**：每次请求前由 `TokenBudgetTracker.assertCanMakeRequest()` 预估 Token 并拦截超额调用（抛出 `TokenBudgetExceededError`），并在控制台「质量驾驶舱 → 多智能体与模型路由」实时可视化各 Tier 用量。

---

## 6. Durable Workflow Orchestrator 与实时事件流

源码位置：`apps/workflow-worker/src/`、`apps/platform-api/src/controllers/test-runs.controller.ts`。

- **双模持久化编排**：
  - **Temporal 原生模式**（`infrastructure/temporal/docker-compose.temporal.yml`）：支持长耗时、可断点续跑、带幂等重试的测试与深度探索工作流（Temporal `:7238` + Temporal UI `:8238`）。
  - **Postgres + Redis 轻量持久化模式（默认开箱即用）**：每个阶段状态落库 `TestRun` / `TestExecution` / `StepExecution` / `ExecutionEvent`，即使未启动独立 Temporal 集群亦可保证完整状态追踪与任务恢复。
- **实时 SSE 事件流架构**：
  1. 执行引擎将 `PLAN_STARTED`、`STEP_STARTED`、`STEP_COMPLETED`、`STATE_DISCOVERED`、`ANOMALY_DETECTED`、`RUN_COMPLETED` 等事件写入 PostgreSQL `ExecutionEvent` 表，并同时 `PUBLISH` 到 Redis 频道。
  2. `GET /api/v1/test-runs/:runId/stream` 建立 SSE 长连接：先回放历史事件（通过 `seenIds` 去重），再订阅 Redis 频道实时推送 `event: execution-event`，每 15 秒发送 `: heartbeat` 保活；收到终态事件时下发 `event: run-complete` 并优雅关闭连接。

---

## 7. 29 表 Prisma 核心数据模型（ER 总览）

完整 Schema 定义于 [packages/database/prisma/schema.prisma](../packages/database/prisma/schema.prisma)（运行于独立 PostgreSQL 16 + `pgvector` 实例 `:5438`）。

```mermaid
erDiagram
    Project ||--o{ ProjectVersion : "tracks"
    Project ||--o{ Repository : "scans"
    Project ||--o{ Environment : "targets"
    Project ||--o{ Requirement : "extracts"
    Project ||--o{ KnowledgeNode : "indexes"
    Project ||--o{ KnowledgeEdge : "links"
    KnowledgeNode ||--o{ KnowledgeEdge : "from/to"

    Project ||--o{ BusinessEntity : "models"
    Project ||--o{ BusinessRule : "defines"
    Project ||--o{ StateMachine : "models"
    Project ||--o{ PermissionPolicy : "guards"
    Project ||--o{ Feature : "groups"
    Requirement ||--o{ BusinessRule : "derives"
    BusinessEntity ||--o{ BusinessRule : "constrains"
    BusinessEntity ||--o{ StateMachine : "lifecycles"

    Feature ||--o{ TestScenario : "covers"
    Feature ||--o{ TestCase : "verifies"
    TestScenario ||--o{ TestCase : "instantiates"
    TestCase ||--o{ TestAssertion : "freezes"

    Project ||--o{ TestPlan : "schedules"
    TestPlan ||--o{ TestRun : "triggers"
    TestRun ||--o{ TestExecution : "runs"
    TestCase ||--o{ TestExecution : "executes"
    TestExecution ||--o{ StepExecution : "records"
    TestRun ||--o{ ExecutionEvent : "streams"
    TestRun ||--o{ Evidence : "collects"

    TestRun ||--o{ CoverageSnapshot : "measures"
    TestRun ||--o{ Defect : "discovers"
    DefectPattern ||--o{ Defect : "classifies"
    TestCase ||--o{ Defect : "regression_case"
    Project ||--o{ MutationRun : "self_evaluates"
    Project ||--o{ BenchmarkRun : "benchmarks"
    Project ||--o{ ReleaseDecision : "gates"
    Project ||--o{ SecurityComplianceRule : "governs"
    Project ||--o{ SecurityAuditRun : "audits"
```

#### 29 张核心数据表分组一览

| 分组 | 包含数据表（共 29 张） | 关键字段与设计亮点 |
| :--- | :--- | :--- |
| **项目与环境（4 表）** | `Project`, `ProjectVersion`, `Repository`, `Environment` | 存储规范化 `profileYaml`/`profileJson`、Git Diff 变更文件列表、扫描白名单/排除路径、目标鉴权与只读 DB 配置 |
| **认知与图谱（3 表）** | `Requirement`, `KnowledgeNode`, `KnowledgeEdge` | `KnowledgeNode.embedding Float[]` 支持语义向量检索，唯一索引 `(projectId, nodeType, key)` 防重复 |
| **业务建模（5 表）** | `BusinessEntity`, `BusinessRule`, `StateMachine`, `PermissionPolicy`, `Feature` | `BusinessRule` 通过 `modelSide (EXPECTED\|ACTUAL)`、`trustLevel`、`driftStatus` 与自引用 `counterpartRuleId` 实现双侧对照 |
| **测试资产（4 表）** | `TestScenario`, `TestCase`, `TestAssertion`, `TestPlan` | `TestCase.frozenExpectationHash` 持久化 SHA-256 冻结锁；`TestAssertion` 独立存储 P0/P1/P2 与 8 层归属 |
| **执行与证据（5 表）** | `TestRun`, `TestExecution`, `StepExecution`, `ExecutionEvent`, `Evidence` | `TestExecution.frozenHashVerified` 记录防篡改校验结果；`Evidence` 记录文件 URI、MIME、SHA-256 与大小 |
| **覆盖、历史缺陷与进化（6 表）** | `CoverageSnapshot`, `Defect`, `DefectPattern`, `MutationRun`, `BenchmarkRun`, `ReleaseDecision` | `CoverageSnapshot` 持久化全部 14 维浮点指标；`Defect` 在 18+ 证据链外增量支持 `source (AUTO\|MANUAL\|IMPORTED)`、`reportedBy`、`preventionRule`、`affectedModule`、`occurredAt`；`DefectPattern` 支持 `source (CANONICAL\|MANUAL\|LEARNED)` 与 `enabled` 开关 |
| **安全与企业合规（2 表，Model 28–29）** | `SecurityComplianceRule`, `SecurityAuditRun` | **Model 28 `SecurityComplianceRule`**：按 `(projectId, code)` 唯一索引存储 14 条内置基线（`builtIn: true`）与企业自由扩展规则（`domain`、`checkKind`、`severity`、`standardRef`、`configJson`、`remediation`、`enabled`）；**Model 29 `SecurityAuditRun`**：持久化每次混合安全审计的 `domainsJson`、`complianceScore`、`verdict (PASS\|WARN\|FAIL)`、全量 `findingsJson` 与结构化 `summaryJson`（含越权矩阵与加解密合规摘要） |

---

## 8. 安全隔离与 K8s/gVisor 运行沙箱架构

源码位置：`infrastructure/kubernetes/`、`packages/policy-engine/`、`packages/evidence-sdk/`。

```mermaid
flowchart TB
    subgraph Sandbox["Kubernetes Namespace: aqa-platform (ResourceQuota 限额)"]
        subgraph Pod["Isolated Runner Pod (aqa-run-template.yaml)"]
            Runtime["runtimeClassName: gvisor (用户态内核强隔离)"]
            SecCtx["runAsNonRoot: true (UID 10001)\nreadOnlyRootFilesystem: true\nallowPrivilegeEscalation: false\ncapabilities.drop: ALL\nautomountServiceAccountToken: false"]
            Mounts["仅挂载有限容量 emptyDir:\n/tmp/aqa-evidence (1Gi)\n/tmp/pw-cache (512Mi)"]
        end
        NetPol["NetworkPolicy: aqa-runner-egress-isolation\nIngress: 全部拒绝 (ingress: [])\nEgress: 仅放行 DNS(53) / AQA内部(4800,5432,6379) / 标注 target-sut=true 的 SUT 命名空间"]
    end

    subgraph RuntimeGuards["应用层四重运行时安全护栏"]
        G1["PolicyEngine.assertReadOnlySql()\n词法脱壳 + 37 个写关键字拦截 + 禁止堆叠多语句 + 禁止 FOR UPDATE / INTO OUTFILE"]
        G2["PolicyEngine.assertAllowedHost()\n严格校验 Host/端口白名单，防止 SSRF 与越界访问外网"]
        G3["PolicyEngine.assertBudgetWithinLimit()\n硬性约束耗时/步数/请求数/并发数/Token/费用上限"]
        G4["EvidenceStore Secret Redaction\n自动脱敏 Authorization / Cookie / Token / Password / 敏感手机号与密钥"]
    end

    Pod --> NetPol
    Pod --> RuntimeGuards
```

- **物理与内核隔离**：`infrastructure/kubernetes/aqa-run-template.yaml` 为所有 Runner Pod 配置 `runtimeClassName: gvisor`、`seccompProfile: RuntimeDefault`、`activeDeadlineSeconds: 600`、`readOnlyRootFilesystem: true`，彻底消除容器逃逸与宿主机污染风险。
- **网络出口收敛**：`infrastructure/kubernetes/network-policy.yaml` 默认禁止一切入站流量，出站仅允许 DNS（53）、AQA 平台服务（`4800/5432/6379`）以及显式打标 `aqa.io/target-sut: "true"` 的目标测试环境，杜绝误连生产环境。

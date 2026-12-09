# 历史缺陷防复发记忆库与安全合规测试完整指南

> 本文档面向质量负责人、安全架构师、测试工程师与研发团队，系统介绍 **Autonomous QA Platform (AQA)** 的两大企业级核心能力：  
> 1. **历史缺陷记忆库、人工录入 / 批量导入与防同类复发三步闭环**（`Defect` + `DefectPattern` + `REG_*` 永久回归 + `HOM_*` 同类风险扫描）  
> 2. **安全与公司内部合规测试模块**（越权测试矩阵 + 公司内部数据加解密与脱敏规范 + 可扩展企业内部规范库）  
>
> 返回首页：[README.md](../README.md) · 相关参考：[架构与引擎设计](./architecture.md) · [REST & SSE API 参考](./api-reference.md) · [`aqa` CLI 手册](./cli-guide.md)

---

## 目录

- [第一部分：历史缺陷记忆库与防同类复发闭环](#第一部分历史缺陷记忆库与防同类复发闭环)
  - [1.1 设计目标：从“事后救火”到“历史缺陷零复发”](#11-设计目标从事后救火到历史缺陷零复发)
  - [1.2 历史缺陷防复发三步闭环架构（Mermaid 工作流）](#12-历史缺陷防复发三步闭环架构mermaid-工作流)
  - [1.3 三种缺陷来源与数据模型增强](#13-三种缺陷来源与数据模型增强)
  - [1.4 人工录入单条历史缺陷与闭环开关详解](#14-人工录入单条历史缺陷与闭环开关详解)
  - [1.5 历史缺陷批量导入（JSON / YAML 模板）](#15-历史缺陷批量导入json--yaml-模板)
  - [1.6 自定义防复发缺陷模式库管理（DefectPattern）](#16-自定义防复发缺陷模式库管理defectpattern)
  - [1.7 全量 / Diff 强制回归与防复发效果度量](#17-全量--diff-强制回归与防复发效果度量)
- [第二部分：安全与公司内部合规测试模块](#第二部分安全与公司内部合规测试模块)
  - [2.1 三大安全合规支柱与混合审计架构](#21-三大安全合规支柱与混合审计架构)
  - [2.2 支柱一：越权测试矩阵（水平 + 垂直 + 参数篡改 + 匿名拦截）](#22-支柱一越权测试矩阵水平--垂直--参数篡改--匿名拦截)
  - [2.3 支柱二：公司内部数据加解密与脱敏规范](#23-支柱二公司内部数据加解密与脱敏规范)
  - [2.4 支柱三：可扩展企业内部规范库（14 条内置基线）](#24-支柱三可扩展企业内部规范库14-条内置基线)
  - [2.5 自定义公司内部规范配置模板与实战示例](#25-自定义公司内部规范配置模板与实战示例)
  - [2.6 合规评分、发布门禁联动与“一键转缺陷”闭环](#26-合规评分发布门禁联动与一键转缺陷闭环)
  - [2.7 控制台、API 与 CLI 端到端实战操作](#27-控制台api-与-cli-端到端实战操作)

---

# 第一部分：历史缺陷记忆库与防同类复发闭环

## 1.1 设计目标：从“事后救火”到“历史缺陷零复发”

在真实企业研发实践中，大量线上 P0/P1 故障并非全新未知问题，而是**曾经在其他模块、其他迭代或其他项目发生过的同类缺陷再次复发**（例如：新增接口漏加租户/部门隔离、财务比率除零溢出 `NaN`、并发提交未加幂等锁、合同编号跨部门重复创建、低权限角色越权调用写接口等）。

传统缺陷管理系统（Jira / TAPD / 禅道）只把历史 Bug 当作“已关闭工单”归档，既无法自动转化为可执行回归测试，也无法主动排查同一代码库中潜伏的同类风险点。

AQA 将**历史缺陷记忆库**升级为可执行的自动化质量护城河：
- **双轨汇聚**：同时沉淀 AI 自主测试发现的缺陷（`AUTO`）、研发/QA 人工录入的线上复盘历史故障（`MANUAL`），以及从外部工单系统批量导入的历史缺陷资产（`IMPORTED`）。
- **指纹去重**：沿用 `SHA256(projectId : category : patternSignature : normalizedTitle)` 确定性指纹，防止重复建单，自动累加复发频次与证据链。
- **三步自动防复发闭环**：每一次历史缺陷录入或导入，平台均自动完成 **① 沉淀防复发模式 (`DefectPattern`) → ② 编译不可篡改永久回归用例 (`REG_*`) → ③ 全项目知识图谱同类风险扫描 (`HOM_*`)**，并在后续每一次全量（`FULL`）或增量变更（`CHANGE_IMPACT` / `--diff`）测试中强制回归执行。

---

## 1.2 历史缺陷防复发三步闭环架构（Mermaid 工作流）

```mermaid
flowchart TB
    subgraph Intake["1. 历史缺陷多渠道汇聚 (Defect Memory Intake)"]
        Auto["AI 自主测试发现\nsource = AUTO"]
        Manual["控制台 / API / CLI 人工录入\nsource = MANUAL\n(线上故障复盘与历史 Bug)"]
        Import["JSON / YAML 批量导入\nsource = IMPORTED\n(Jira / TAPD / 复盘清单)"]
    end

    subgraph Dedup["2. 指纹归一化与记忆落库"]
        FP["SHA-256 缺陷指纹去重\n写入 PostgreSQL Defect 表\n含 reportedBy / affectedModule / preventionRule / occurredAt"]
    end

    subgraph Loop["3. 防同类复发三步自动化闭环 (Engine ⑥ QualityEvolutionEngine)"]
        Step1["闭环步骤 ①：自动沉淀 DefectPattern\nsource = MANUAL / LEARNED\n固化 rootCauseTemplate + preventionRule"]
        Step2["闭环步骤 ②：自动编译永久回归用例 REG_*\nUnified Test DSL + 自动注入 actor.login\nisRegression = true + SHA-256 frozenExpectationHash"]
        Step3["闭环步骤 ③：全项目同类风险扫描 HOM_*\n沿 KnowledgeGraph 检索同模块/同分类兄弟接口与页面\n批量生成防漏测探针用例并编译冻结"]
    end

    subgraph Guard["4. 持续回归防复发守护 (Continuous Recurrence Guard)"]
        Gen["Engine ③ 测试生成\n自动引用活跃 MANUAL/LEARNED DefectPattern"]
        Exec["FULL / CHANGE_IMPACT (--diff) 测试运行\n强制拉起全部 ACTIVE 的 REG_* 永久回归用例"]
        Oracle["Engine ⑤ 独立 8 层 Oracle 裁决\n校验 frozenExpectationHash 防篡改"]
        Summary["防复发闭环仪表盘与发布门禁\nGET /defects/prevention-summary\n任一 REG_* 失败即刻阻断发布 (BLOCK)"]
    end

    Auto & Manual & Import --> FP
    FP -->|"autoCreatePattern = true"| Step1
    FP -->|"autoGenerateRegression = true"| Step2
    FP -->|"autoHomologousScan = true"| Step3
    Step1 --> Gen
    Step2 --> Exec
    Step3 --> Exec
    Gen --> Exec
    Exec --> Oracle
    Oracle --> Summary
    Oracle -.->|"若历史缺陷再次复发\n累加 occurrenceCount 并告警"| FP
```

---

## 1.3 三种缺陷来源与数据模型增强

Prisma Schema（[schema.prisma](../packages/database/prisma/schema.prisma)）对 `Defect` 与 `DefectPattern` 进行了 100% 向前兼容的增量扩展：

### `Defect` 新增历史记忆字段

| 字段 | 类型 | 默认值 / 枚举 | 业务含义 |
| :--- | :--- | :--- | :--- |
| `source` | `String` | `"AUTO"`（`AUTO` \| `MANUAL` \| `IMPORTED`） | 区分 AI 自主测试发现、人工录入历史故障与外部批量导入 |
| `reportedBy` | `String?` | — | 录入人/复盘责任人（姓名、工号或邮箱） |
| `preventionRule` | `String?` (`@db.Text`) | — | 结构化防复发规则或工程红线（直接同步至模式库与测试元数据） |
| `affectedModule` | `String?` | — | 受影响业务模块、微服务名或路由前缀（用于定向缩小同类扫描范围） |
| `occurredAt` | `DateTime?` | — | 历史缺陷实际发生时间（支持 ISO-8601 或 `YYYY-MM-DD`） |

### `DefectPattern` 新增治理字段

| 字段 | 类型 | 默认值 / 枚举 | 业务含义 |
| :--- | :--- | :--- | :--- |
| `source` | `String` | `"CANONICAL"`（`CANONICAL` \| `MANUAL` \| `LEARNED`） | 区分平台内置 10 大规范模式、人工沉淀自定义模式与历史缺陷自动习得模式 |
| `enabled` | `Boolean` | `true` | 控制该防复发模式是否参与缺陷分类、测试生成引用与同类风险扫描 |

> **安全保护约定**：平台内置的 10 大 `CANONICAL` 模式不允许被物理删除（`DELETE /api/v1/defect-patterns/:patternId` 将返回 `400`），仅支持通过 `enabled: false` 停用或编辑说明；人工创建的 `MANUAL` / `LEARNED` 模式支持完整增删改与启停。

---

## 1.4 人工录入单条历史缺陷与闭环开关详解

支持通过 **控制台「缺陷中心 → + 录入历史缺陷」**、**REST API (`POST /api/v1/projects/:id/defects`)** 或 **CLI (`pnpm aqa defect-add`)** 三种方式录入历史故障。

### 核心输入字段与三步闭环开关

| 字段 | 必填 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `title` | 是 | — | 历史缺陷标题（例如：`合同跨部门重复创建同编号漏洞`） |
| `category` | 否 | `FUNCTIONAL` | 10 大标准分类：`FUNCTIONAL` / `BUSINESS_RULE_VIOLATION` / `DATA_INTEGRITY` / `API_CONTRACT` / `UI_UX` / `SECURITY_PERMISSION` / `CONCURRENCY_RACE` / `PERFORMANCE_RELIABILITY` / `INFRA_ENVIRONMENT` / `AI_HALLUCINATION_DRIFT` |
| `severity` | 否 | `HIGH` | `CRITICAL` \| `HIGH` \| `MEDIUM` \| `LOW` \| `INFO` |
| `status` | 否 | `FIXED`（历史复盘场景）或 `OPEN` | 若录入已修复的线上历史故障用于防复发，建议填 `FIXED`；若录入当前待修复问题可填 `OPEN` / `CONFIRMED` |
| `affectedModule` | 否 | — | 受影响模块（如 `contract-management`、`finops-rbac`） |
| `affectedEndpoint` / `apiEndpoint` | 否 | — | 触发故障的接口路径（如 `GET /company-api/finops/contracts/list`），供自动合成 `REG_*` 回归用例使用 |
| `expectedBehavior` / `actualBehavior` | 否 | — | 期望行为 vs 历史实际故障现象 |
| `rootCause` | 否 | — | 根因复盘结论（沉淀至 `DefectPattern.rootCauseTemplate`） |
| `preventionRule` | 否 | — | 防复发规范红线（沉淀至 `DefectPattern.preventionRule`） |
| `reportedBy` / `occurredAt` | 否 | — | 复盘人及历史发生日期 |
| `reproDslYaml` / `shrunkReproDsl` | 否 | 自动合成 | 可选：直接提供自定义 Unified Test DSL YAML；若省略，引擎会自动基于 `affectedEndpoint`、`TargetProfile` 鉴权策略与断言规则合成可执行 `REG_*` 回归 DSL |
| `autoCreatePattern` (`autoLearnPattern`) | 否 | `true` | **闭环开关 ①**：自动创建/关联 `DefectPattern`（`source: MANUAL`） |
| `autoGenerateRegression` | 否 | `true` | **闭环开关 ②**：自动编译带 SHA-256 冻结哈希的永久回归用例 `REG_*`（`isRegression: true`）并绑定 `defect.regressionTestCaseId` |
| `autoHomologousScan` | 否 | `true` | **闭环开关 ③**：沿知识图谱扫描同模块/同分类兄弟接口或页面，自动生成并编译落库 `HOM_*` 同源风险探针用例 |

### 单条录入示例（`curl`）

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
    "expectedBehavior": "同一公司下合同编号全局唯一，跨部门重复编号创建必须返回业务冲突错误并拒绝落库",
    "actualBehavior": "历史版本仅在当前部门维度做查重，导致跨部门写入两条相同合同编号记录并污染核算台账",
    "rootCause": "数据库缺少 (company_id, contract_no, delete_flag) 复合唯一约束，且服务层查重误带入 deptId 过滤条件",
    "preventionRule": "所有公司级唯一业务单据（合同/发票/项目编码）必须在公司维度判重并保留只读 SQL 唯一性回归断言",
    "autoCreatePattern": true,
    "autoGenerateRegression": true,
    "autoHomologousScan": true
  }' | jq '.data | { defectId: .defect.id, source: .defect.source, pattern: .defectPattern.signature, regressionCase: .regressionTestCase.code, homologousCount: (.homologousCases | length) }'
```

---

## 1.5 历史缺陷批量导入（JSON / YAML 模板）

当团队需要把历史线上故障库（Jira / TAPD / 复盘文档）一次性沉淀进 AQA 记忆库时，可使用 `POST /api/v1/projects/:id/defects/import`、控制台「缺陷中心 → 批量导入历史缺陷」弹窗或 `pnpm aqa defect-add --file <path>`。

支持两种请求形态：
1. 结构化数组：`{ "items": [ ... ], "defaultSource": "IMPORTED", "defaultReportedBy": "qa-team" }`
2. 原文粘贴导入：`{ "format": "json" | "yaml", "content": "<JSON或YAML文本>" }`

### 可直接复用的 YAML 批量导入模板（`historical-defects.yaml`）

```yaml
- title: "毛利率分母为零导致经营看板接口抛出 500 异常"
  category: "BUSINESS_RULE_VIOLATION"
  severity: "HIGH"
  status: "FIXED"
  reportedBy: "finops-qa"
  affectedModule: "profit-report"
  affectedEndpoint: "/company-api/finops/report/summary"
  occurredAt: "2026-10-12"
  expectedBehavior: "收入为 0 时毛利率安全降级返回 0 或 null，HTTP 保持 200 且不泄露堆栈"
  actualBehavior: "新立项无收入项目触发 BigDecimal divide-by-zero，接口返回 HTTP 500"
  rootCause: "报表聚合层未对分母 revenue == 0 做零值守卫"
  preventionRule: "所有财务比率计算必须接入分母零值性质测试与断言"

- title: "只读审计角色接口缺失写权限拦截导致可提交配置变更"
  category: "SECURITY_PERMISSION"
  severity: "CRITICAL"
  status: "FIXED"
  reportedBy: "sec-team"
  affectedModule: "sys-role"
  affectedEndpoint: "/company-api/system/role/update"
  occurredAt: "2026-11-05"
  expectedBehavior: "只读角色调用任何 POST/PUT/DELETE 变更接口均严格返回 HTTP 403"
  actualBehavior: "部分管理接口仅做登录态拦截，未校验功能权限编码"
  rootCause: "Controller 缺失 @PreAuthorize 权限注解且角色初始化脚本授权过宽"
  preventionRule: "所有写操作接口必须纳入越权测试矩阵 SEC-PRIV-001 强制扫描"
```

---

## 1.6 自定义防复发缺陷模式库管理（DefectPattern）

在 **控制台「质量进化中心 → 缺陷模式库」** 或通过 REST API，团队可以沉淀企业专属缺陷模式，作为跨迭代防复发规则库：
- **新增自定义模式**：`POST /api/v1/projects/:id/defect-patterns`（指定 `name`、`signature`、`category`、`rootCauseTemplate`、`preventionRule`、`keywords`、`affectedModules`、`severityDefault`）。
- **启停与编辑**：`PATCH /api/v1/defect-patterns/:patternId` 支持切换 `enabled` 开关或迭代更新 `preventionRule` / `rootCauseTemplate`。
- **安全删除**：`DELETE /api/v1/defect-patterns/:patternId` 允许删除自定义 `MANUAL` / `LEARNED` 模式，内置 10 大 `CANONICAL` 模式受保护不可删除。
- **自动赋能测试生成**：`TestGenerationEngine`（`@aqa/engine-test-generation`）在生成新用例时会调用 `loadActivePreventionPatterns(projectId)`，自动加载所有 `enabled: true` 的 `MANUAL` / `LEARNED` 模式，将其关联标签与防复发追踪信息注入生成用例的 `metadata`/`tags` 中。

---

## 1.7 全量 / Diff 强制回归与防复发效果度量

历史缺陷录入后如何保证**永远不会在后续版本静默复发**？

1. **Workflow 强制注入永久回归用例**：`apps/workflow-worker` 在执行 `FULL`（全量测试）和 `CHANGE_IMPACT`（`aqa test --diff` 变更影响测试）时，会自动合并当前项目全部 `isRegression: true` 且 `status: 'ACTIVE'` 的回归用例（包括由人工历史缺陷生成的 `REG_*`），即使业务代码改动路径较隐蔽也会强制复测。
2. **随时精准复验**：可随时通过 `pnpm aqa reverify --defect <defectId>` 或 `pnpm aqa test --case REG_XXXXXXXXXXXX` 对单条历史缺陷执行 8 层 Oracle 回归核验。
3. **防复发闭环统计看板**：`GET /api/v1/projects/:id/defects/prevention-summary` 实时聚合以下闭环 KPI（并在控制台「缺陷中心」顶部统计条与 HTML/Markdown 质量报告中展示）：
   - `totalHistoricalDefects`：历史缺陷记忆总数
   - `autoDefects` / `manualDefects` / `importedDefects`：三大来源分布
   - `activePatterns` / `manualPatterns`：活跃防复发模式数与人工沉淀模式数
   - `regressionCasesCount` / `regressionVerifiedPassRate`：永久回归守护用例数与回归验证通过率
   - `homologousCasesCount`：由历史缺陷触发生成的全项目同源风险探针用例数

---

# 第二部分：安全与公司内部合规测试模块

## 2.1 三大安全合规支柱与混合审计架构

传统测试工具往往只关注功能是否跑通，而将安全渗透与企业研发规范留给上线前人工抽查。AQA 内置了独立的 **安全与公司内部合规测试模块**，覆盖 **模型层（Model 28 `SecurityComplianceRule` + Model 29 `SecurityAuditRun`）→ 混合审计引擎（`@aqa/security-runner`）→ 平台 API & CLI → 11 号控制台模块「安全与合规中心 (`/security-compliance`)」→ 发布门禁** 完整链路。

```mermaid
flowchart TB
    subgraph Rules["可扩展规范资产层 (Model 28: SecurityComplianceRule)"]
        BuiltIn["14 条内置安全与企业规范基线\n(首次查询自动幂等播种，builtIn = true)"]
        Custom["人工自定义公司内部规范\nCODE_REGEX / SQL_SCHEMA / HTTP_HEADER_RUNTIME\nPII_SCAN / CRYPTO_STATIC / RBAC_MATRIX / CUSTOM"]
    end

    subgraph Engine["混合安全合规审计引擎 (@aqa/security-runner: runCorporateSecurityAudit)"]
        direction LR
        P1["支柱一：越权测试矩阵\n垂直 / 水平 / 参数篡改 / 匿名 401\n(Live HTTP + 多角色 ActorSession)"]
        P2["支柱二：数据加解密与脱敏规范\n静态弱加密与硬编码扫描 + 合规 SM4/PBKDF2 识别\n+ Cookie HttpOnly + PII 扫描 + 只读库口令摘要"]
        P3["支柱三：企业内部规范与 AI 安全\nMySQL 零外键 / 金额 DECIMAL / MyBatis ${}\nOpenAPI 防重放与防堆栈泄露 / AI 安全视图红线"]
    end

    subgraph Safety["零侵入安全护栏"]
        RO["PolicyEngine.assertReadOnlySql()\n仅限只读 SELECT 抽样校验"]
        Redact["EvidenceStore 脱敏器\n命中密钥/PII 自动打码，绝不落盘明文"]
        Exclude["源码静态扫描安全排除\n排除 qaq / node_modules / .git / dist / target"]
    end

    subgraph Output["审计产物与治理闭环 (Model 29: SecurityAuditRun)"]
        Run["SecurityAuditRun 持久化快照\ncomplianceScore (0-100) + verdict (PASS/WARN/FAIL)\nfindingsJson + domainSummaries + matrix + cryptoSummary"]
        UI["11 号控制台模块：安全与合规中心\n(/security-compliance 4 大企业级 Tab)"]
        Defect["一键转缺陷闭环\nPOST /security/runs/:runId/findings/:ruleCode/create-defect\n去重写入 Defect 并可触发 REG_* 回归"]
        Gate["发布门禁联动 (ReleaseDecision)\nverdict = FAIL 或 CRITICAL 发现触发阻断/风险加权"]
    end

    BuiltIn & Custom --> Engine
    RO & Redact & Exclude -.-> Engine
    P1 & P2 & P3 --> Run
    Run --> UI
    Run --> Defect
    Run --> Gate
```

### 6 大合规域（`SecurityDomain`）与 8 种可执行检查机制（`SecurityCheckKind`）

| 合规域 (`SecurityDomain`) | 对应支柱 | 说明 |
| :--- | :--- | :--- |
| `PRIVILEGE_ESCALATION` | 支柱一：越权测试矩阵 | 垂直越权、水平跨部门/跨租户隔离、请求头/参数篡改、匿名未鉴权 Fail-Closed |
| `CRYPTO_STANDARD` | 支柱二：数据加解密规范 | 弱对称加密（ECB/DES/RC4）、弱口令哈希（MD5/SHA1）、硬编码密钥、合规国密 SM4/PBKDF2 识别、Cookie `HttpOnly` 与只读库口令格式校验 |
| `DATA_PRIVACY` | 支柱二：敏感数据脱敏 | API 响应明文手机号、身份证号、银行卡号、密码/密钥字段及无权限原始日单价泄露拦截 |
| `CORPORATE_GOVERNANCE` | 支柱三：企业研发规范 | MySQL 零物理外键、财务金额禁止 `FLOAT`/`DOUBLE`、MyBatis `${}` SQL 注入拼接、敏感 DTO 防日志泄露等可自由扩展的企业规范 |
| `API_SECURITY` | 支柱三：API 安全基线 | OpenAPI 签名防重放 Fail-Closed、异常响应防内部堆栈/SQL 报错泄露 |
| `AI_SECURITY` | 支柱三：AI 安全红线 | AI 只读安全视图白名单校验（阻断敏感基表直查）与 Prompt Injection 防护 |

| 检查机制 (`SecurityCheckKind`) | 执行层级 | 核心能力 |
| :--- | :---: | :--- |
| `RBAC_MATRIX` | 运行时 HTTP | 基于 `TargetProfile.actors` 实时多角色认证，逐格执行 `角色 × 接口` 矩阵比对 |
| `CRYPTO_STATIC` | 静态源码 | 安全遍历目标仓库源码，识别违规加密算法/硬编码凭据，同时正向标注 `SM4`/`PBKDF2` 等合规实现 |
| `CRYPTO_RUNTIME` | 运行时 + 只读 DB | 检测登录响应 `Set-Cookie` 的 `HttpOnly` 标记，并通过只读 `SELECT` 抽样核验用户口令摘要格式 |
| `PII_SCAN` | 运行时 HTTP | 递归扫描真实 API 响应 JSON，捕获未脱敏 PII、密钥与未授权敏感商业字段 |
| `SQL_SCHEMA` | 静态 SQL DDL | 解析目标仓库 `.sql` 建表与迁移脚本，校验外键约束、金额字段精度、命名规范等 |
| `HTTP_HEADER_RUNTIME` | 运行时 HTTP | 主动构造篡改请求头/匿名请求/恶意负载，核验 `401`/`403` Fail-Closed、安全响应头与防堆栈泄露 |
| `CODE_REGEX` | 静态源码 | 企业通用正则规则引擎：支持自定义 `includeExtensions`、`pattern`、`excludePattern`、`maxAllowedMatches` 等 |
| `CUSTOM` | 混合/自定义 | 供企业扩展特定复合合规检查与配置化声明 |

---

## 2.2 支柱一：越权测试矩阵（水平 + 垂直 + 参数篡改 + 匿名拦截）

越权测试通过 `TargetProfile.actors` 定义的多角色账号与可插拔鉴权策略（如 `finops-aes-sms`、`cookie`、`bearer` 等），在运行时自动获取真实 `ActorSession[]`，对目标系统的四大越权攻击面进行自动化矩阵探测：

| 越权测试类型 | 对应内置规则 | 探测逻辑与裁决标准 |
| :--- | :---: | :--- |
| **垂直越权（Vertical Privilege Escalation）** | `SEC-PRIV-001` | 使用只读角色或低权限业务角色向系统管理接口（角色/用户/权限变更）及写操作端点发起 `POST`/`PUT`/`DELETE` 探针，**必须返回 `401` 或 `403`**；若返回 `2xx` 立即判定 `CRITICAL FAIL` |
| **水平越权（Horizontal / Cross-Tenant Isolation）** | `SEC-PRIV-002` | 对比不同归属部门或不同租户账号访问列表与详情接口返回的数据集合，深度校验 `companyId`/`tenantId`/`deptId` 隔离边界，防止跨部门/跨租户越权查看或越权操作他人资源 |
| **请求头与查询参数篡改（Header & Param Tampering）** | `SEC-PRIV-003` | 主动伪造或篡改 `x-company-id`、`x-current-department`、`X-Lui-Signature`、`deptId` 等上下文头与查询参数，验证后端是否严格依据服务端会话鉴权而非信任客户端入参（Fail-Closed） |
| **匿名未鉴权与伪造 Cookie（Unauthenticated Access）** | `SEC-PRIV-004` | 剥离认证凭据或注入伪造/失效的 Session Cookie 请求受保护业务端点，验证是否严格返回 `401`（或明确鉴权拒绝）且不泄露业务数据 |

在控制台 **「安全与合规中心 → Tab 2 越权测试矩阵」** 中，每一次矩阵单元格结果均结构化呈现：`actorId`、`method`、`url`、攻击类型、预期策略 vs 实测 HTTP 状态码，以及直观的 **拦截生效** / **越权告警** 判定标签。

---

## 2.3 支柱二：公司内部数据加解密与脱敏规范

围绕企业数据安全规范中“**算法合规、密钥不硬编码、传输防窃取、落盘无明文、出参强脱敏**”五大要求，AQA 采用 **静态源码 + 运行时传输 + 只读数据库** 三层立体校验：

1. **静态不安全对称加密拦截（`SEC-CRYPTO-001`）**
   - 安全遍历目标仓库源码（自动排除 `qaq/`、`node_modules/`、`.git/`、`dist/`、`target/`、`.codegraph/`、单测与压缩产物）。
   - 精准检出 `AES/ECB`、`CryptoJS.mode.ECB`、`DES`、`3DES`（`DESede`）、`RC4` 等弱加密模式，报告精确到 `filePath` 与 `lineNumber`，建议升级为国密 `SM4-CBC/GCM` 或 `AES-256-GCM`。
2. **弱哈希 / 硬编码静态密钥扫描 + 合规算法正向识别（`SEC-CRYPTO-002`）**
   - 拦截将 `MD5` / `SHA1` 用于口令或敏感凭据哈希的违规实现，扫描代码中硬编码的静态密钥、AK/SK、Private Key（证据片段经脱敏器处理，**绝不输出明文密钥**）。
   - **正向识别合规密码学实践**：同时识别并展示代码库中已落地的合规算法（`SM4`、`PBKDF2`、`HMAC-SHA256`、`Argon2`、`BouncyCastle`），在控制台 **Tab 3「数据加解密与脱敏规范」** 以正向合规徽章呈现，避免“只报坏消息、看不到安全基线”。
3. **运行时传输与只读数据库口令合规（`SEC-CRYPTO-003`）**
   - **Cookie 安全属性检查**：核验登录响应 `Set-Cookie` 是否正确设置 `HttpOnly`（防止 XSS 窃取会话凭据）。
   - **只读数据库口令摘要抽样检查**：当目标 `TargetProfile` 配置了只读数据库 Oracle 时，通过 `PolicyEngine.assertReadOnlySql()` 严格护栏执行 `SELECT` 抽样（例如检查用户表 `password_hash` 列），验证口令摘要格式是否符合加盐强哈希规范，检出明文口令或裸 32 位 MD5 哈希（**零写操作、零明文导出**）。
4. **API 响应 PII 与敏感商业字段脱敏扫描（`SEC-PRIVACY-001`）**
   - 对已认证角色的真实 API 响应体执行深度递归扫描，拦截：
     - 11 位未脱敏手机号（期望 `138****1234`）
     - 15/18 位未脱敏身份证号、12~19 位银行卡号
     - 响应中意外返回的 `password` / `passwordHash` / `secret` / `privateKey` / `accessKeySecret`
     - 无授权角色接口返回的原始日单价等高敏业务字段

---

## 2.4 支柱三：可扩展企业内部规范库（14 条内置基线）

当任意项目首次访问 `GET /api/v1/projects/:id/security/rules` 或触发首次安全审计时，平台自动幂等播种全部 **14 条内置企业安全与合规规范**（`builtIn: true`，默认全部启用，支持按项目需要单独停用，但不可物理删除）：

| # | 规则编码 | 合规域 (`domain`) | 检查机制 (`checkKind`) | 严重度 | 规范名称与核心检查要点 |
| :-: | :--- | :--- | :--- | :-: | :--- |
| 1 | `SEC-PRIV-001` | `PRIVILEGE_ESCALATION` | `RBAC_MATRIX` | `CRITICAL` | **垂直越权矩阵检测**：只读/低权限角色调用写操作与系统管理接口必须被 `401`/`403` 拦截 |
| 2 | `SEC-PRIV-002` | `PRIVILEGE_ESCALATION` | `RBAC_MATRIX` | `CRITICAL` | **水平越权与跨部门/跨租户数据隔离**：对比不同部门/租户账号列表与详情响应隔离边界 |
| 3 | `SEC-PRIV-003` | `PRIVILEGE_ESCALATION` | `HTTP_HEADER_RUNTIME` | `CRITICAL` | **请求头与查询参数篡改越权 Fail-Closed**：伪造 `x-company-id`/`x-current-department`/`X-Lui-Signature`/`deptId` 校验 |
| 4 | `SEC-PRIV-004` | `PRIVILEGE_ESCALATION` | `HTTP_HEADER_RUNTIME` | `CRITICAL` | **未鉴权匿名请求与伪造 Cookie Fail-Closed**：无凭据或伪造 Session 访问受保护接口必须返回 `401` |
| 5 | `SEC-CRYPTO-001` | `CRYPTO_STANDARD` | `CRYPTO_STATIC` | `HIGH` | **禁止不安全对称加密模式**：静态检出 `AES/ECB`、`CryptoJS.mode.ECB`、`DES`、`3DES`、`RC4`，建议升级 SM4/AES-GCM |
| 6 | `SEC-CRYPTO-002` | `CRYPTO_STANDARD` | `CRYPTO_STATIC` | `HIGH` | **禁止弱密码哈希与硬编码静态密钥**：拦截弱 `MD5`/`SHA1`、硬编码密钥/AKSK/私钥，并正向识别 `SM4`/`PBKDF2`/`HMAC-SHA256`/`Argon2`/`BouncyCastle` |
| 7 | `SEC-CRYPTO-003` | `CRYPTO_STANDARD` | `CRYPTO_RUNTIME` | `HIGH` | **凭据传输与落盘合规**：校验登录 Cookie `HttpOnly` 属性，并经只读 DB 抽样核验用户口令摘要非明文/非裸 32 位 MD5 |
| 8 | `SEC-PRIVACY-001` | `DATA_PRIVACY` | `PII_SCAN` | `CRITICAL` | **API 响应敏感 PII 与原始单价脱敏红线**：扫描明文手机号、身份证、银行卡、`passwordHash` 及无权访问的敏感商业单价 |
| 9 | `SEC-CORP-001` | `CORPORATE_GOVERNANCE` | `SQL_SCHEMA` | `MEDIUM` | **企业 MySQL 零物理外键规范**：扫描目标仓库 `.sql` 建表与迁移文件，检出违规 `FOREIGN KEY` 定义 |
| 10 | `SEC-CORP-002` | `CORPORATE_GOVERNANCE` | `SQL_SCHEMA` | `HIGH` | **财务/金额字段禁止浮点类型规范**：扫描 `.sql` 中 `amount\|cost\|revenue\|price\|profit\|budget\|fee\|salary\|rate` 列使用 `FLOAT`/`DOUBLE`，要求统一 `DECIMAL` |
| 11 | `SEC-CORP-003` | `CORPORATE_GOVERNANCE` | `CODE_REGEX` | `CRITICAL` | **SQL 注入高危拼接规范**：扫描 MyBatis XML 非白名单 `${...}` 动态拼接及原始 SQL 字符串拼接风险 |
| 12 | `SEC-CORP-004` | `API_SECURITY` | `HTTP_HEADER_RUNTIME` | `HIGH` | **OpenAPI 防重放与防内部堆栈泄露**：校验无签名 OpenAPI 请求 Fail-Closed，检测错误响应是否泄露 `stackTrace`/`SQLException`/`NullPointerException`/`at com.` |
| 13 | `SEC-CORP-005` | `CORPORATE_GOVERNANCE` | `CODE_REGEX` | `MEDIUM` | **安全响应头与敏感 DTO 防日志泄露规范**：校验 `@ToString.Exclude`/`@JsonIgnore` 注解防护与 `X-Content-Type-Options`/`HttpOnly` 等安全头配置 |
| 14 | `SEC-AI-001` | `AI_SECURITY` | `HTTP_HEADER_RUNTIME` | `CRITICAL` | **AI 应用安全红线规范**：校验 AI 查询严格限定在安全视图白名单，阻断 `t_fin_person_rate`/`password_hash`/`information_schema` 越权查询与 Prompt Injection |

---

## 2.5 自定义公司内部规范配置模板与实战示例

企业可根据自身研发规约、等保/合规条款或架构红线，在 **控制台「安全与合规中心 → Tab 4 公司内部规范库 → + 新增公司内部规范」** 或调用 `POST /api/v1/projects/:id/security/rules` 自由新增规则。引擎会在下一次安全审计中**自动加载并真实执行所有 `enabled: true` 的自定义规则**。

以下提供 5 类最常用自定义规范的完整可复制 JSON 配置模板：

### 模板 1：`CODE_REGEX` — 源码正则扫描规范（如禁止在生产代码中明文打印凭据或调用 `printStackTrace`）

```json
{
  "code": "CORP-CODE-101",
  "name": "禁止后端生产代码使用 e.printStackTrace() 或明文打印敏感凭据",
  "domain": "CORPORATE_GOVERNANCE",
  "checkKind": "CODE_REGEX",
  "severity": "MEDIUM",
  "standardRef": "公司 Java/TS 后端安全研发规范 §4.2",
  "description": "直接调用 printStackTrace() 或 console.log/System.out 打印 password/secret/token 会绕过统一日志脱敏框架并泄露敏感业务与凭据信息。",
  "configJson": {
    "pattern": "(e\\.printStackTrace\\(|(console\\.log|System\\.out\\.println)\\s*\\([^)]*(password|secret|token))",
    "fileExtensions": [".java", ".ts", ".tsx", ".vue", ".js"],
    "mode": "FORBID_MATCH",
    "maxAllowedMatches": 0
  },
  "remediation": "统一使用脱敏日志框架输出结构化日志，并在敏感 DTO 字段上添加 @ToString.Exclude 与 @JsonIgnore。"
}
```

### 模板 2：`SQL_SCHEMA` — 数据库 DDL 规范扫描（如禁止 `FLOAT`/`DOUBLE` 财务列或违规字符集）

```json
{
  "code": "CORP-SQL-102",
  "name": "禁止在 MySQL 建表 DDL 中使用 UTF8MB3 或 Latin1 字符集",
  "domain": "CORPORATE_GOVERNANCE",
  "checkKind": "SQL_SCHEMA",
  "severity": "MEDIUM",
  "standardRef": "公司数据库建模规范 §2.1",
  "description": "所有新建表与迁移脚本必须使用 utf8mb4 字符集，避免四字节字符截断或隐式编码转换引发索引失效。",
  "configJson": {
    "forbiddenPattern": "CHARSET\\s*=\\s*(latin1|utf8\\b(?!mb4))",
    "fileExtensions": [".sql"],
    "maxAllowedMatches": 0
  },
  "remediation": "将表定义字符集统一修改为 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci。"
}
```

### 模板 3：`HTTP_HEADER_RUNTIME` — 接口运行时安全响应头与防堆栈泄露断言

```json
{
  "code": "CORP-HTTP-103",
  "name": "核心网关接口必须下发 X-Content-Type-Options 且禁止泄露内部异常堆栈",
  "domain": "API_SECURITY",
  "checkKind": "HTTP_HEADER_RUNTIME",
  "severity": "HIGH",
  "standardRef": "公司 Web 与 API 安全基线 §5.1",
  "description": "防止浏览器 MIME 嗅探攻击，同时校验接口响应体绝不暴露 Java/Node 内部堆栈与 SQL 错误详情。",
  "configJson": {
    "method": "GET",
    "endpoint": "/actuator/health",
    "expectedStatuses": [200, 401, 403],
    "requiredHeaders": ["X-Content-Type-Options"],
    "forbiddenBodyPattern": "SQLException|NullPointerException|stackTrace|at com\\."
  },
  "remediation": "在网关/Nginx 或全局异常处理器中强制注入 X-Content-Type-Options: nosniff 并屏蔽内部异常堆栈细节。"
}
```

### 模板 4：`PII_SCAN` — 业务自定义敏感字段脱敏红线

```json
{
  "code": "CORP-PII-104",
  "name": "禁止非授权角色接口返回明文手机号、身份证号或员工原始单价字段",
  "domain": "DATA_PRIVACY",
  "checkKind": "PII_SCAN",
  "severity": "CRITICAL",
  "standardRef": "公司数据分级分类与脱敏规范 §6.3",
  "description": "检测普通只读角色调用业务接口时，响应 JSON 中是否泄露未脱敏 PII 或原始成本单价/薪资字段。",
  "configJson": {
    "sensitiveFields": ["baseSalary", "rawDailyRate", "internalCostRate", "phone", "idCard"],
    "detectPlainPhone": true,
    "detectIdCard": true,
    "detectBankCard": true,
    "endpoints": ["/company-api/finops/report/summary"]
  },
  "remediation": "在 VO/DTO 序列化层对非授权角色剔除或掩码处理敏感 PII 与人事单价字段。"
}
```

### 模板 5：`RBAC_MATRIX` — 自定义业务角色越权矩阵规则

```json
{
  "code": "CORP-RBAC-105",
  "name": "财务只读角色与部门角色严禁调用系统级角色/用户写接口",
  "domain": "PRIVILEGE_ESCALATION",
  "checkKind": "RBAC_MATRIX",
  "severity": "CRITICAL",
  "standardRef": "公司最小权限与职责分离规范 §3.4",
  "description": "验证低权限或只读审计角色对敏感管理接口发起写请求时，服务端严格返回 401/403。",
  "configJson": {
    "restrictedRoles": ["readonly-auditor", "dept-manager"],
    "endpoints": [
      "/company-api/system/role/save",
      "/company-api/system/user/delete"
    ],
    "expectedDenyStatuses": [401, 403]
  },
  "remediation": "在对应 Controller 方法补充严格的角色与权限编码注解，并收紧默认内置角色授权清单。"
}
```

---

## 2.6 合规评分、发布门禁联动与“一键转缺陷”闭环

1. **合规评分与三态裁决**：每次审计结束后，引擎按各领域通过率与严重度计算 `complianceScore`（`0 ~ 100`），输出总体裁决 `PASS` / `WARN` / `FAIL`，并持久化完整的 `SecurityAuditRun` 快照（包含逐条 `findingsJson`、`domainSummaries`、`matrix`、`cryptoSummary`），支持按历史运行记录随时回溯对比。
2. **发布门禁自动联动**：`QualityEvolutionEngine.evaluateReleaseDecision()` 在计算版本发布门禁（`ALLOW` / `WARN` / `BLOCK`）时，会自动读取最新一次 `SecurityAuditRun`；若最新安全审计结果为 `FAIL` 或存在 `CRITICAL` 级违规发现，将直接计入发布风险权重并给出明确阻断/告警理由。
3. **安全发现“一键转缺陷”闭环**：
   - 在审计触发时可传入 `"createDefectsOnCritical": true` 自动将严重安全违规落入缺陷池；
   - 更推荐在控制台 **「安全与合规中心 → Tab 1 安全合规总览与发现」** 核实实测证据后，点击单条发现右侧的 **「一键转缺陷」**（调用 `POST /api/v1/security/runs/:runId/findings/:ruleCode/create-defect`），将其去重转化为带完整证据链与修复建议的 `Defect`（`category: 'SECURITY_PERMISSION'`），无缝接入缺陷分诊、修复复验与防复发闭环！

---

## 2.7 控制台、API 与 CLI 端到端实战操作

### 方式一：Console Web 管理控制台（`http://127.0.0.1:4801`）

1. **安全与合规中心（`/security-compliance`，11 号导航模块）**
   - 勾选三大合规支柱（越权测试 / 数据加解密与脱敏规范 / 企业内部规范与 AI 安全），点击 **「立即执行安全与合规扫描」**。
   - 在 **Tab 1（总览与发现）** 查看 4 大 KPI、ECharts 合规评分图与可筛选发现明细，对确认问题点击 **「一键转缺陷」**。
   - 在 **Tab 2（越权测试矩阵）** 审查 `角色 × 接口` 实时拦截矩阵。
   - 在 **Tab 3（数据加解密与脱敏规范）** 核对正向合规算法徽章（`SM4`、`PBKDF2` 等）、弱加密/硬编码告警、Cookie `HttpOnly` 与只读库口令摘要结果。
   - 在 **Tab 4（公司内部规范库）** 浏览全部 14 条内置基线，随时启用/停用或点击 **「+ 新增公司内部规范」** 扩展企业专属规则。
2. **缺陷中心（`/defects`）与质量进化中心（`/evolution`）**
   - 在 `/defects` 查看顶部 **历史缺陷防复发闭环统计条**，按来源筛选 `AI 自动发现 / 人工录入 / 批量导入`，通过 **「+ 录入历史缺陷」** 或 **「批量导入历史缺陷」** 沉淀故障资产。
   - 在 `/evolution` 管理全部内置与自定义 `DefectPattern`，启停防复发规则。
   - 在 `/cockpit` 质量驾驶舱一目了然查看最新 **安全与合规评分** 卡片并直达合规详情。

### 方式二：CLI 终端快捷实战（`qaq/` 目录）

```bash
# 1. 运行全量三支柱安全与企业合规审计（自动播种 14 条内置规范并持久化 SecurityAuditRun）
pnpm aqa security --project projectpilot-finops

# 2. 仅运行指定安全域（越权 + 加解密脱敏）
pnpm aqa security --project projectpilot-finops --domains privilege,crypto

# 3. 人工录入单条历史缺陷并自动触发三步防复发闭环（Pattern + REG_* + HOM_*）
pnpm aqa defect-add \
  --project projectpilot-finops \
  --title "合同跨部门重复创建同编号漏洞" \
  --category DATA_INTEGRITY \
  --severity HIGH \
  --module contract-management \
  --endpoint "/company-api/finops/contracts/list" \
  --prevention "公司维度唯一编号约束 + 只读数据库唯一性回归断言"

# 4. 批量导入 JSON/YAML 历史缺陷清单
pnpm aqa defect-add --project projectpilot-finops --file ./historical-defects.yaml

# 5. 运行变更影响回归测试（自动强制纳入所有活跃 REG_* 历史缺陷回归用例）
pnpm aqa test --diff --base HEAD~1 --project projectpilot-finops

# 6. 发布门禁终审（自动联动最新安全合规审计与历史缺陷回归状态）
pnpm aqa release-check --project projectpilot-finops
```

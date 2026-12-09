# `aqa` CLI 与平台服务进程管理完整手册

> 本文档完整介绍 **Autonomous QA Platform (AQA)** 的命令行工具 `aqa`（`@aqa/cli`）全部子命令、选项、退出码与典型工程工作流，以及基于独立会话（`setsid`）的后台服务守护脚本 `scripts/platform-ctl.sh`。  
> 所有命令默认在 `/Users/sunset/Work/projects/aiagent/data-agent/qaq` 目录执行（通过 `pnpm aqa <command>` 调用）。  
> 返回首页：[README.md](../README.md) · 相关参考：[安全合规与历史缺陷防复发](./security-and-historical-defects.md) · [API 参考](./api-reference.md) · [外部系统接入与评测报告](./finops-onboarding-and-qa-report.md)

---

## 目录

- [1. `aqa` 子命令速查总表](#1-aqa-子命令速查总表)
- [2. 全部子命令与选项详解](#2-全部子命令与选项详解)
  - [2.1 `aqa init` — 目标项目零耦合接入](#21-aqa-init--目标项目零耦合接入)
  - [2.2 `aqa analyze` — 多语言认知扫描与 7 大业务建模](#22-aqa-analyze--多语言认知扫描与-7-大业务建模)
  - [2.3 `aqa test` — 系统化 / 变更影响 / 单用例执行](#23-aqa-test--系统化--变更影响--单用例执行)
  - [2.4 `aqa explore` — 多画像有状态自主探索](#24-aqa-explore--多画像有状态自主探索)
  - [2.5 `aqa security` — 安全与公司内部合规专项审计](#25-aqa-security--安全与公司内部合规专项审计)
  - [2.6 `aqa defect-add` — 人工录入 / 批量导入历史缺陷](#26-aqa-defect-add--人工录入--批量导入历史缺陷)
  - [2.7 `aqa mutation` — 业务语义变异自评估](#27-aqa-mutation--业务语义变异自评估)
  - [2.8 `aqa benchmark` — 10 类植入缺陷基准评测](#28-aqa-benchmark--10-类植入缺陷基准评测)
  - [2.9 `aqa defects` — 缺陷列表与证据链查询](#29-aqa-defects--缺陷列表与证据链查询)
  - [2.10 `aqa reverify` — 缺陷一键复现与回归验证](#210-aqa-reverify--缺陷一键复现与回归验证)
  - [2.11 `aqa release-check` — 发布就绪门禁裁决](#211-aqa-release-check--发布就绪门禁裁决)
  - [2.12 `aqa report` — 导出 Markdown / HTML 质量报告](#212-aqa-report--导出-markdown--html-质量报告)
  - [2.13 `aqa run` — 自然语言任务总控编排](#213-aqa-run--自然语言任务总控编排)
  - [2.14 `aqa status` — 平台全链路健康与项目概览](#214-aqa-status--平台全链路健康与项目概览)
- [3. 退出码约定（CI/CD 门禁集成）](#3-退出码约定cicd-门禁集成)
- [4. 五大典型终端实战工作流](#4-五大典型终端实战工作流)
- [5. 后台服务进程管理（`pnpm platform:*` / `scripts/platform-ctl.sh`）](#5-后台服务进程管理pnpm-platform--scriptsplatform-ctlsh)

---

## 1. `aqa` 子命令速查总表

执行 `pnpm aqa --help` 可随时查看所有已注册子命令：

| 子命令 | 核心职责 | 常用示例 |
| :--- | :--- | :--- |
| `init` | 解析 `TargetProfile` YAML 并注册/更新被测项目、仓库、环境与默认缺陷模式 | `pnpm aqa init --profile ./profiles/projectpilot-finops.yaml` |
| `analyze` | 运行 Engine ① 项目认知 + Engine ② 7 大业务模型/漂移检测 + 风险评分 + 14 维覆盖基线 | `pnpm aqa analyze --full --project projectpilot-finops` |
| `test` | 编译（SHA-256 冻结）、执行测试集并由 8 层 Oracle 裁决（支持全量/Diff/单条用例） | `pnpm aqa test --full --project projectpilot-finops` |
| `explore` | 启动多画像 Playwright 状态指纹自主探索并自动回流 14 维覆盖率 | `pnpm aqa explore --deep --project projectpilot-finops --max-steps 25` |
| `security` | 运行三大支柱安全与企业内部合规审计（越权矩阵 / 加解密脱敏 / 14 条内置及自定义规范）并持久化 `SecurityAuditRun` | `pnpm aqa security --project projectpilot-finops` |
| `defect-add` | 人工录入单条历史缺陷或从 JSON/YAML 批量导入，自动沉淀 `DefectPattern`、`REG_*` 永久回归与 `HOM_*` 同类风险探针 | `pnpm aqa defect-add --project projectpilot-finops --title "合同重复编号" --category DATA_INTEGRITY --severity HIGH` |
| `mutation` | 运行业务语义变异自评估，计算变异杀伤率并暴露 Oracle 盲区 | `pnpm aqa mutation --project projectpilot-finops` |
| `benchmark` | 运行 10 类植入缺陷基准评测并将 `BenchmarkRun` 持久化入库 | `pnpm aqa benchmark --project projectpilot-finops` |
| `defects` | 按状态/严重度查看项目缺陷清单、发生次数与一键复现命令 | `pnpm aqa defects --project projectpilot-finops --status OPEN` |
| `reverify` | 实时执行指定缺陷的回归用例或最小复现 DSL，核验修复状态 | `pnpm aqa reverify --defect <defectId>` |
| `release-check` | 执行发布就绪门禁评估（`ALLOW` / `WARN` / `BLOCK`） | `pnpm aqa release-check --project projectpilot-finops` |
| `report` | 导出离线自包含的 Markdown 或 HTML 综合质量与门禁评估报告 | `pnpm aqa report --project projectpilot-finops --format html --out ./report.html` |
| `run <prompt>` | 由 `QA Supervisor` 将自然语言指令规划为多阶段自主测试流水线并端到端执行 | `pnpm aqa run "检查权限隔离与核心财务恒等式" --project projectpilot-finops` |
| `status` | 巡检 Postgres `:5438`、Redis `:6388`、API `:4800`、Web `:4801` 及活跃项目最新门禁状态 | `pnpm aqa status` |

> **提示**：除 `init` 与 `status` 外，若省略 `--project <id-or-slug>`，CLI 会自动选择 PostgreSQL 中最近更新的已接入项目。

---

## 2. 全部子命令与选项详解

### 2.1 `aqa init` — 目标项目零耦合接入

```bash
pnpm aqa init --profile <path-to-target-profile.yaml>
```

| 选项 | 简写 | 必填 | 默认值 | 说明 |
| :--- | :---: | :---: | :---: | :--- |
| `--profile <path>` | `-p` | 是 | — | `TargetProfile` YAML 清单文件路径 |

**执行动作**：经 `TargetProfileSchema` 校验后，在 PostgreSQL 中 Upsert `Project`、`Repository`、`Environment`（含角色鉴权策略与只读 DB 配置），并自动播种 10 大跨项目规范缺陷模式（`DefectPattern`）。

---

### 2.2 `aqa analyze` — 多语言认知扫描与 7 大业务建模

```bash
pnpm aqa analyze --full [--project <id-or-slug>] [--repo <path>]
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--full` | `true` | 运行全量多语言静态与语义分析（TS/Vue/Java/SQL/Prisma/OpenAPI/Markdown） |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--repo <path>` | Profile 配置路径 | 临时覆写目标仓库本地路径 |

**输出指标**：扫描文件数、页面/API/数据表数量、知识图谱节点与边数、Feature/Entity/StateMachine 数量、Expected vs Actual 规则数与 `DRIFT_DETECTED` 漂移数、整体风险评分及 14 维初始覆盖基线。

---

### 2.3 `aqa test` — 系统化 / 变更影响 / 单用例执行

```bash
# 1. 全量生成并执行
pnpm aqa test --full [--project <id>] [--max-cases <n>]

# 2. 仅针对 Git Diff 变更影响半径增量测试
pnpm aqa test --diff [--base <ref>] [--project <id>] [--max-cases <n>]

# 3. 精准执行单条用例或永久回归用例 (REG_*) — 与 Defect.reproCommand 完全对齐！
pnpm aqa test --case <caseCode> [--project <id>]
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--full` | — | 基于已发现业务模型运行系统化全量测试（`mode: FULL`） |
| `--diff` | — | 基于 `git diff` 与知识图谱 BFS 影响半径运行变更影响测试（`mode: CHANGE_IMPACT`） |
| `--base <ref>` | `HEAD~1` | `--diff` 模式下的基准 Git Ref（如 `origin/main`、`HEAD~3`） |
| `--case <code>` | — | 按用例编码精准运行单条用例（如 `FINOPS-INV-01` 或自动生成的 `REG_A1B2C3D4E5F6`） |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--max-cases <n>` | `10` | 单次运行最多执行的用例数上限 |

---

### 2.4 `aqa explore` — 多画像有状态自主探索

```bash
pnpm aqa explore --deep [--project <id>] [--max-steps <n>] [--strategy <name>]
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--deep` | `true` | 开启深度状态指纹探索（自动注入角色登录态并播种知识图谱安全路由） |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--max-steps <n>` | `15` | 最大探索步数上限 |
| `--strategy <name>` | `COVERAGE_GUIDED` | 搜索策略：`BFS` \| `DFS` \| `COVERAGE_GUIDED` \| `RISK_GUIDED` \| `BEAM_SEARCH` |

**闭环效果**：每个新状态自动全页截图落盘至 `.artifacts/evidences`，状态图（`states` + `transitions` + `anomalies`）持久化至 `TestRun.summaryJson`，并自动触发 `CoverageCalculator` 回写页面与交互覆盖率。

---

### 2.5 `aqa security` — 安全与公司内部合规专项审计

```bash
# 运行全量三支柱安全与企业内部合规审计（首次运行自动播种 14 条内置规范）
pnpm aqa security [--project <id-or-slug>] [--domains <domains>]
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--domains <list>` | 全部已启用域 | 逗号分隔的审计域简写或全称，如 `privilege,crypto,corporate`（对应 `PRIVILEGE_ESCALATION`、`CRYPTO_STANDARD`、`DATA_PRIVACY`、`CORPORATE_GOVERNANCE`、`API_SECURITY`、`AI_SECURITY`） |

**执行与输出**：
1. 自动加载项目 `TargetProfile`、源码仓库与 PostgreSQL 中所有 `enabled: true` 的 `SecurityComplianceRule`（若为空则幂等播种 14 条内置规范）。
2. 自动对 `TargetProfile.actors` 完成真实登录认证获取 `ActorSession`，联合只读数据库查询护栏（`PolicyEngine.assertReadOnlySql`）与静态源码扫描器执行 `runCorporateSecurityAudit()`。
3. 持久化 `SecurityAuditRun` 并在终端打印三支柱综合合规分、总体裁决（`PASS` / `WARN` / `FAIL`）、各域通过率表格以及失败/告警规则的文件行号、接口状态码与修复建议。

```bash
# 示例 1：对 ProjectPilot FinOps 运行全量安全合规审计
pnpm aqa security --project projectpilot-finops

# 示例 2：仅专项核查越权矩阵与加解密/PII 脱敏规范
pnpm aqa security --project projectpilot-finops --domains privilege,crypto
```

---

### 2.6 `aqa defect-add` — 人工录入 / 批量导入历史缺陷

```bash
# 方式 1：人工录入单条历史缺陷并触发三步防复发闭环
pnpm aqa defect-add [--project <id-or-slug>] \
  --title "<缺陷标题>" \
  [--category <DefectCategory>] \
  [--severity <Severity>] \
  [--endpoint "<API 路径>"] \
  [--module "<受影响模块>"] \
  [--prevention "<防复发规则>"]

# 方式 2：从 JSON / YAML 文件批量导入历史缺陷清单
pnpm aqa defect-add [--project <id-or-slug>] --file <path-to-json-or-yaml>
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--title <text>` | 单条录入必填 | 历史缺陷标题 |
| `--category <cat>` | `FUNCTIONAL` | 10 大缺陷分类（如 `DATA_INTEGRITY`、`SECURITY_PERMISSION`、`BUSINESS_RULE_VIOLATION` 等） |
| `--severity <sev>` | `HIGH` | 严重级别：`CRITICAL` \| `HIGH` \| `MEDIUM` \| `LOW` \| `INFO` |
| `--endpoint <path>` | — | 故障关联的接口路径，用于自动编译 `REG_*` 永久回归用例 |
| `--module <name>` | — | 受影响业务模块名，用于定向缩小全项目同类风险扫描（`HOM_*`）范围 |
| `--prevention <rule>` | — | 结构化防复发规则，同步沉淀至 `Defect.preventionRule` 与 `DefectPattern.preventionRule` |
| `--file <path>` | — | 批量导入模式：读取 `.json` / `.yaml` / `.yml` 历史缺陷数组文件（每条标记 `source: IMPORTED`） |

**闭环效果**：录入后立即完成指纹去重、沉淀 `DefectPattern`（`source: MANUAL`）、编译带 SHA-256 冻结哈希的永久回归用例 `REG_*`（`isRegression: true`）并执行全项目同类风险扫描（`HOM_*`）；后续每一次 `aqa test --full` 与 `aqa test --diff` 都会自动强制回归验证该历史缺陷。

```bash
# 示例 1：录入线上复盘历史缺陷
pnpm aqa defect-add \
  --project projectpilot-finops \
  --title "合同跨部门重复创建同编号漏洞（Core V28 历史缺陷防复发）" \
  --category DATA_INTEGRITY \
  --severity HIGH \
  --module contract-management \
  --endpoint "/company-api/finops/contracts/list" \
  --prevention "合同编号必须在公司维度唯一并保持只读回归断言"

# 示例 2：从 YAML 清单批量导入历史故障库
pnpm aqa defect-add --project projectpilot-finops --file ./historical-defects.yaml
```

---

### 2.7 `aqa mutation` — 业务语义变异自评估

```bash
pnpm aqa mutation [--project <id>]
```

向当前项目全部已编译 `TestCase` 注入业务语义变异体，输出总变异体数、杀伤数、幸存数、**Mutation Kill Score（%）** 及幸存测试盲区清单，并刷新 `CoverageSnapshot.mutationScore`。

---

### 2.8 `aqa benchmark` — 10 类植入缺陷基准评测

```bash
pnpm aqa benchmark [--project <id>]
```

执行 `qaq/benchmark/` 中的 10 类标准植入缺陷评测套件（覆盖检出率 40%、精确率 25%、根因定位准确率 20%、最小复现收缩得分 15%），将结果写入 PostgreSQL `BenchmarkRun` 表并在终端打印分维度评分。

---

### 2.9 `aqa defects` — 缺陷列表与证据链查询

```bash
pnpm aqa defects [--project <id>] [--status <status>] [--severity <severity>]
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--status <status>` | 全部 | 按状态过滤（如 `OPEN`、`CONFIRMED`、`IN_PROGRESS`、`FIXED`） |
| `--severity <severity>` | 全部 | 按严重度过滤（`CRITICAL` \| `HIGH` \| `MEDIUM` \| `LOW`） |

输出缺陷 ID、严重度、状态、分类、指纹去重后的发生次数（`occurrenceCount`）、置信度及可直接粘贴执行的 `reproCommand`。

---

### 2.10 `aqa reverify` — 缺陷一键复现与回归验证

```bash
pnpm aqa reverify --defect <defectId> [--project <id>]
```

实时调用该缺陷关联的 `regressionTestCaseId`（或即时编译其 `shrunkReproDsl`）对目标系统重新执行与 8 层 Oracle 裁决：
- 若回归用例仍失败（`FAILED`）：确认问题尚未修复，保持 `reproducedVerified = true` 并展示最新失败断言。
- 若回归用例通过（`PASSED`）：提示缺陷已修复并给出建议状态 `FIXED`。

---

### 2.11 `aqa release-check` — 发布就绪门禁裁决

```bash
pnpm aqa release-check [--project <id>]
```

严格对照 `TargetProfile.releaseGates` 阈值评估：
- `maxCriticalDefects`（默认 `0`）、`maxHighDefects`（默认 `0`）
- `minRequirementCoverage`（默认 `80%`）、`minRuleCoverage`（默认 `80%`）、`minMutationScore`（默认 `60%`）
- `blockOnP0Failure`（默认 `true`）、`blockOnRuleDrift`（默认 `false`，可在 Profile 中设为 `true`）

输出 `ALLOW`、`WARN` 或 `BLOCK` 裁决、质量分、风险分与逐条阻断依据，并落库 `ReleaseDecision`。

---

### 2.12 `aqa report` — 导出 Markdown / HTML 质量报告

```bash
pnpm aqa report [--project <id>] [--format markdown|html] [--out <path>]
```

| 选项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--project <id>` | 最近项目 | 目标项目 ID 或 slug |
| `--format <fmt>` | `markdown` | 导出格式：`markdown`（适合 PR/评审）或 `html`（独立样式化离线报告） |
| `--out <path>` | stdout / 默认路径 | 写入目标文件路径（如 `./.artifacts/qa-report.html`） |

---

### 2.13 `aqa run` — 自然语言任务总控编排

```bash
pnpm aqa run "<自然语言测试目标>" [--project <id>]
```

`QA Supervisor` Agent 解析自然语言指令中的业务域、安全/一致性/探索意图，自动编排阶段计划（`analyze -> test-diff / test-full -> explore -> mutation -> release-check`），分配专业子 Agent 角色并顺序执行全流程。

---

### 2.14 `aqa status` — 平台全链路健康与项目概览

```bash
pnpm aqa status
```

一站式检查 `aqa-postgres:5438`、`aqa-redis:6388`、`platform-api:4800`、`console-web:4801` 实时连通状态，并汇总已接入项目数量、用例数、Open 缺陷数及最新一次发布门禁结论。

---

## 3. 退出码约定（CI/CD 门禁集成）

| 退出码 | 语义 | 触发条件 |
| :---: | :--- | :--- |
| `0` | 执行成功 / 门禁放行或告警 | 命令正常完成；`release-check` 为 `ALLOW` 或 `WARN`；`status` 全部 4 项服务均为 `UP` |
| `1` | 异常失败或门禁阻断 | 参数错误、目标 Profile/项目不存在、DSL 编译报错、运行时未捕获异常、`release-check` 判定 `BLOCK`（CI 阻断）、或 `status` 检测到核心服务 `DOWN` |

---

## 4. 五大典型终端实战工作流

### 场景 A：新项目首次接入与全量质量摸底

```bash
cd /Users/sunset/Work/projects/aiagent/data-agent/qaq
pnpm platform:start
pnpm aqa init --profile ./profiles/projectpilot-finops.yaml
pnpm aqa analyze --full --project projectpilot-finops
pnpm aqa test --full --project projectpilot-finops --max-cases 25
pnpm aqa defects --project projectpilot-finops --status OPEN
```

### 场景 B：PR / MR 提交前增量变更门禁（Git Diff Gate）

```bash
# 仅测变更文件沿知识图谱传播的受影响接口与页面，耗时短、精准度高
pnpm aqa test --diff --base origin/main --project projectpilot-finops --max-cases 15
pnpm aqa release-check --project projectpilot-finops
```

### 场景 C：夜间深度自主探索与缺陷回归复验

```bash
# 多画像 Playwright 深度状态探索，自动捕捉白屏 / NaN / 5xx 并将新路径回流覆盖率
pnpm aqa explore --deep --project projectpilot-finops --max-steps 40 --strategy RISK_GUIDED

# 研发修复缺陷后，针对单条回归用例或缺陷 ID 精准复验
pnpm aqa reverify --defect <defectId>
# 或直接执行缺陷证据链中的 reproCommand：
pnpm aqa test --case REG_XXXXXXXXXXXX --project projectpilot-finops
```

### 场景 D：安全合规审计与历史缺陷防复发沉淀

```bash
# 1. 运行三支柱安全与企业内部合规审计（越权矩阵 + 加解密脱敏 + 企业规范）
pnpm aqa security --project projectpilot-finops

# 2. 沉淀一条历史线上缺陷复盘，自动生成 DefectPattern + REG_* 回归 + HOM_* 同类探针
pnpm aqa defect-add \
  --project projectpilot-finops \
  --title "历史财务单据跨部门重复创建漏洞" \
  --category DATA_INTEGRITY \
  --severity HIGH \
  --module contract-management \
  --endpoint "/company-api/finops/contracts/list" \
  --prevention "公司维度唯一编码约束与只读回归校验"

# 3. 增量回归验证（自动强制拉起所有活跃历史 REG_* 用例）
pnpm aqa test --diff --base HEAD~1 --project projectpilot-finops
```

### 场景 E：版本发布前终审与离线报告归档

```bash
pnpm aqa security --project projectpilot-finops
pnpm aqa mutation --project projectpilot-finops
pnpm aqa benchmark --project projectpilot-finops
pnpm aqa release-check --project projectpilot-finops
pnpm aqa report --project projectpilot-finops --format html --out ./.artifacts/release-gate-report.html
pnpm aqa report --project projectpilot-finops --format markdown --out ./.artifacts/release-gate-report.md
```

---

## 5. 后台服务进程管理（`pnpm platform:*` / `scripts/platform-ctl.sh`）

### 为什么不使用 `nohup ... &`？

在 macOS 与自动化代理/CI 子 Shell 环境中，`nohup cmd &` 仍将子进程保留在当前会话进程组内，父终端退出时会发送 `SIGHUP`/`SIGTERM` 导致 `:4800` 与 `:4801` 意外终止。

`qaq/scripts/platform-ctl.sh` 通过 **Node.js `child_process.spawn(..., { detached: true, stdio: ['ignore', out, out] })` + `child.unref()`** 调用内核 `setsid()`，使 `platform-api` 与 `console-web` 运行在完全独立的 OS 会话进程组中，彻底免疫父 Shell 退出；停止时按负进程组号 `kill -TERM -- -<PGID>` 干净回收整个进程树，且**绝不触碰任何被测系统端口**。

### 根脚本快捷命令（`qaq/package.json`）

| 命令 | 底层调用 | 行为说明 |
| :--- | :--- | :--- |
| `pnpm platform:start` | `bash scripts/platform-ctl.sh start` | ① 检测并自动拉起 Docker `aqa-postgres:5438` & `aqa-redis:6388`；② 若 `dist/main.js` 缺失自动构建 `@aqa/platform-api`；③ 幂等检测 `:4800`/`:4801`，未健康时以 `setsid` 脱离会话启动；④ 最多等待 25s 直至双端均返回 HTTP `200`，最后打印健康状态表 |
| `pnpm platform:stop` | `bash scripts/platform-ctl.sh stop` | 读取 `.artifacts/pids/{platform-api,console-web}.pid`，优雅发送 `SIGTERM`（超时后 `SIGKILL`）回收独立进程组并清理 PID 文件 |
| `pnpm platform:restart` | `bash scripts/platform-ctl.sh restart` | 先执行 `stop`，间隔 1 秒后执行 `start` |
| `pnpm platform:status` | `bash scripts/platform-ctl.sh status` | 打印 4 大服务实时端口、状态（`UP`/`DOWN`）与 PID 表格；全部 UP 退出码 `0`，任一 DOWN 退出码 `1` |
| `bash scripts/platform-ctl.sh logs [service] [lines]` | 直接调用脚本 | 查看最近日志尾部，`service` 支持 `platform-api` (`api`)、`console-web` (`web`)、`all`（默认 `all`，默认 `80` 行） |

### 运行时产物路径

- **PID 文件**：`qaq/.artifacts/pids/platform-api.pid`、`qaq/.artifacts/pids/console-web.pid`
- **日志文件**：`qaq/.artifacts/logs/platform-api.log`、`qaq/.artifacts/logs/console-web.log`
- **证据产物**：`qaq/.artifacts/evidences/`（截图 PNG、API Trace、AI 评测报告等统一落盘目录）

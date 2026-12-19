# AQA v2 系统 AI 功能实现全览指南

> 本文基于仓库当前最新源码逐行核查整理，系统梳理 AQA v2 中 AI 的整体运行架构、四大底层机制、8 大核心智能体工作流、嵌入式轻量 AI 能力、以及刻意保留为纯确定性逻辑的能力边界。
> 相关文档：[架构与功能设计](./architecture.md) · [仓库首页 README](../README.md)

---

## 一、总体架构：AI 如何贯穿整个系统

AQA v2 是一套以 **“强 Agent 多轮工具推理 + 全量原生上下文物化 + 确定性引擎与硬守卫兜底 + 统一模型协议代理”** 为核心的 AI 原生测试平台。

```mermaid
flowchart TB
    subgraph Entry["1. 触发入口层"]
        Web["Web 控制台 (Vue 3 / 11 页)<br/>实时 SSE 任务工作台与遥测"]
        Hook["CI 提测 Webhook / CLI"]
    end

    subgraph Dispatch["2. 调度与隔离层 (dispatcher.py)"]
        Orch["dispatch_task 统一派发<br/>local | docker (--rm --read-only) | k8s Job"]
    end

    subgraph Exec["3. 双轨 AI 执行层"]
        Agent["重度多轮智能体 (ClaudeSDKClient / runner.py)<br/>8 大核心工作流 + Task 受控子智能体并行深挖<br/>挂载 CLAUDE.md + 5 套 Skills + 进程内 MCP"]
        DirectLLM["轻量直调 LLM (HTTP /v1/messages)<br/>原型图/内嵌图识图 (vision)<br/>AI 自动看页面登录 (ai_login) / inspect_image / 测连通"]
        DetEngine["确定性专项引擎 (不调 LLM，协同/赋能 AI)<br/>ContextHub 物化 | ui_perception 哨兵<br/>trace_dissector 解剖 | diff_replay 越权 | race_burst 并发"]
    end

    subgraph Guard["4. 四层确定性硬守卫 & 运行时"]
        MCP["进程内 MCP Server (mcp__aqa__*)<br/>凭证/DSN 留控制侧，AI 永不见明文"]
        Guards["PreToolUse 路径命令锁 | sqlglot 只读 AST<br/>Python 断言防削弱 AST + 运行期双跑幂等<br/>出口域名白名单 + 托管账号零破坏拦截"]
    end

    subgraph Model["5. 统一模型通道 (provider-proxy)"]
        Proxy["Provider Proxy (:8790)<br/>aqa1 任务 Token 验签 | Anthropic ⇄ OpenAI 互转<br/>苍穹动态 csid 签名 | 加密 Key 热重载 | 用量统计"]
        LLM["上游大模型 (按环节独立路由)<br/>主力推理 / 快速登录 / 专用多模态 VL"]
    end

    Entry --> Orch --> Exec
    DetEngine <--> Agent
    Agent <--> MCP --> Guards
    Agent -->|"仅持短效 aqa1 Token"| Proxy
    DirectLLM -->|"仅持短效 aqa1 Token"| Proxy
    Proxy --> LLM
```

---

## 二、支撑 AI 干活的四大底层机制

### 1. 两种 AI 调用模式与分环节模型路由

- **模式 A：重度多轮智能体（[runner.py](../src/aqa/agent/runner.py)）**  
  基于 `claude_agent_sdk`（`ClaudeSDKClient`），每次任务构建独立会话工作目录：
  - 自动写入 `CLAUDE.md`（包含项目地图、`.aqa-context/` 导航、真值优先级铁律、`Task` 并行深挖规范与 4 条安全底线）；
  - 复制当前工作流用到的测试规范到 `.claude/skills/`（支持控制台在线编辑 5 套 [skills/](../skills/)：`test-design`、`case-review`、`pytest-script`、`triage`、`exploration`）；
  - 通过环境变量白名单清空父进程多余变量，并挂载进程内 MCP Server（前缀 `mcp__aqa__`）；
  - 开放 `ALL_BUILTIN_TOOLS`（`Read` / `Grep` / `Glob` / `Bash` / `Write` / `Edit` / `Task`，其中 **`Task` 已放开支持受控只读子智能体并行深挖**），全局禁用 `WebFetch` / `WebSearch` / `NotebookEdit` / `KillShell` / `BashOutput`；
  - 所有思考块、工具调用、守卫拦截、Token 与耗时实时写入 `transcript.jsonl` 并通过 `@@AQA_EVENT@@` + SSE 推送至前端任务工作台。

- **模式 B：轻量单次直调 LLM（HTTP `POST /v1/messages`）**  
  不走 Agent SDK 多轮循环，由平台或工具代码直接向 Provider Proxy 发送单次 Anthropic Messages 请求，适用于：
  1. 多格式文档/原型图与内嵌大图的多模态视觉解析（`routes.vision`）；
  2. `ai_auto` AI 自动看页面登录步骤规划（`routes.ai_login`）；
  3. Agent 主动调用 `mcp__aqa__inspect_image` 看图或双图比对；
  4. 控制台一键模型连通性探测（`POST /api/v1/models/test`）。

- **统一模型协议代理（[proxy.ts](../services/provider-proxy/src/proxy.ts) · [anthropic-chat-translator.ts](../services/provider-proxy/src/translator/anthropic-chat-translator.ts)）**  
  - **密钥不出代理**：Agent 子进程与业务请求不持上游真实 API Key，仅持由 [secrets.py](../src/aqa/secrets.py) 签发的短效 HMAC-SHA256 令牌 `aqa1.<payload>.<sig>`。
  - **协议互转与苍穹签名**：验证令牌并解析别名路由后，透明完成 **Anthropic ⇄ OpenAI** 互转（覆盖非流式与流式 SSE 状态机、`thinking`/`reasoning_content`、`tool_calls`、以及按模型 `supports_vision` 开关分流 `tool_result` 图片）；对苍穹平台动态生成 `csid` 与 Base64 数据回流头。
  - **密文热重载与用量追踪**：支持 `enc:v1:`（AES-256-GCM）加密模型独立 Key 与平台共享 Key 实时解密、每次请求前从 MySQL 的 `model_configs` 表读取配置、旁路记录脱敏 Token 用量至 `.aqa/usage/usage.jsonl`。
  - **分环节独立模型路由（[config.py](../src/aqa/config.py)）**：支持 `default`、`rule_extraction`、`case_design`、`case_import`、`case_review`、`script_generation`、`failure_triage`、`exploration`、`ai_login`、`vision`、`full_auto`，单次发起任务时亦可临时覆盖模型。

### 2. AI 的“眼睛”：ContextHub 全量原生上下文物化（`.aqa-context/`）

由 [hub.py](../src/aqa/context/hub.py) 在任务启动前通过**短事务一次性快照**（避免长时间占用数据库连接）将外部项目与平台资产**无截断**物化至 `work/.aqa-context/`，并生成全景地图 `INDEX.md` 与机器清单 `MANIFEST.json`：

| 子目录 / 文件 | 采集器 / 实现 | 物化内容与缓存策略 |
| :--- | :--- | :--- |
| `project.json` | [hub.py](../src/aqa/context/hub.py) | 项目概况、多端入口 `surfaces`、多仓元数据、公开账号属性（不含凭证）、只读库清单（不含 DSN） |
| `repos/<slug>` | [hub.py](../src/aqa/context/hub.py) | 指向各被测代码仓的只读软链（Docker 模式下以同路径 `:ro` 只读挂载） |
| `code_map/` | [code_map_collector.py](../src/aqa/context/code_map_collector.py) | 无文件数上限扫描全仓：解析 4 大后端栈（FastAPI/Flask/Django、Spring Boot、Go Gin/Echo、NestJS/Express/Koa）路由/鉴权注解/DTO 校验；解析 Vue/Angular/React 前端路由、按钮权限指令与 API 调用；白名单内自动探测在线 OpenAPI/Swagger；静态扫描 4 类灰盒高危线索（`code_risk_hints`：漏鉴权、原始 SQL 拼接、无过滤批量赋值、未校验跳转/读文件）。按 Git SHA 或目录指纹持久化缓存。 |
| `code_map/coverage_ledger.{json,md}` | [hub.py](../src/aqa/context/hub.py) | 接口归一化分模块未覆盖统计、高优未访问前端路由排序，以及结合外键拓扑自动合成的 **4 类跨接口长链路交易与对账蓝图（`stateful_flows`）**：结算支付对账、会员提权校验、跨角色归属矩阵、评价/上传/并发竞态状态机。 |
| `db/<db_name>/` | [db_schema_collector.py](../src/aqa/context/db_schema_collector.py) | MySQL 深层只读画像（单测支持显式 SQLite URL，默认 1800s TTL 缓存）：全局表清单与外键拓扑、单表 DDL 与脱敏样例、枚举/状态列 `DISTINCT` 分布、字典/权限小表全量快照、**测试账号数据归属与跨账号 IDOR 越权靶标（`account_data_map`）**、`[AQA-TEST]` 残留脏数据报告。 |
| `git/<slug>/` | [git_collector.py](../src/aqa/context/git_collector.py) | 严格只读 Git 快照：`info.json`、近 40 次提交日志、近 100 次提交高频热点文件 Top 50、`recent_diff.patch`（上限 512KB）。 |
| `rules/` & `contracts/` | [hub.py](../src/aqa/context/hub.py) | 全量启用业务规则（总表 + 按分类拆分，含溯源 `trace`）与多端交互契约表。 |
| `knowledge/` & `requirements/` | [hub.py](../src/aqa/context/hub.py) | 无截断知识库文档、当前与全版本需求正文、多格式解析附件及原型图/内嵌图软链。 |
| `assets/` & `evidence/` | [hub.py](../src/aqa/context/hub.py) | 全量未废弃测试用例、最多 40 份双跑通过的参考脚本、历史缺陷、缺陷避坑模式、评审清单与试跑/失败完整运行证据。 |

### 3. AI 的“手脚”：进程内 MCP 工具箱与 4 大确定性专项引擎

- **12 个全员标配 MCP 工具（[tools.py](../src/aqa/agent/tools.py) `unified_context_tools`）**  
  全部运行在平台控制侧进程内，测试账号密文、数据库 DSN 与模型令牌不进入 Agent 上下文：
  - **只读情报与查库**：`list_accounts`、`list_databases`、`describe_db_schema`、`query_readonly_db`、`git_inspect`、`search_project_assets`；
  - **实时灰盒探测与视觉**：
    - `probe_api`：受域名白名单、托管账号防污染护栏、按 `(project, actor)` 维度账号会话互斥锁（防 SSO 互踢）保护，自动注入登录态并对响应体脱敏、识别 HTTP 200 软业务报错；
    - `probe_ui_page`：无头 Playwright 只读渲染目标页面，输出弹窗优先分层 DOM、ARIA 树、隐性异常、网络/业务错，并落盘原图与 SoM 编号标注图；
    - `inspect_image`：按读边界校验后调用视觉模型精读或双图比对 1~4 张原型图/截图；
  - **冲突直报与专项分析**：`report_spec_conflict`（直报需求-源码冲突或静态隐患单至缺陷中心）、`dissect_playwright_trace`、`scan_cross_actor_auth`。

- **4 大确定性专项引擎（自身不调 LLM，为 AI 提供高信噪比结构化现场或自动兜底落库）**：
  1. **UI 感知与多维哨兵（[ui_perception.py](../src/aqa/runtime/ui_perception.py)）**：提供弹窗优先分层 DOM 快照（递归穿透 Shadow DOM 与同源 iframe）、ARIA 树、Set-of-Mark（SoM）编号标注图、被动观测器（监听 `pageerror`、Console 错、请求失败、脱敏 `http.jsonl`、HTTP 200 软错及 >10s 卡死 Loading），以及 Tier-1 功能渲染哨兵（破图、卡片隐藏图、空交互控件、脏占位符/`i18n` 键泄漏、白屏、移动端 `390x844` 溢出与控件碰撞）和可选 Tier-2 WCAG 无障碍哨兵。
  2. **Playwright Trace 解剖器（[trace_dissector.py](../src/aqa/runtime/trace_dissector.py)）**：零第三方依赖安全解析 `trace-*.zip`（带 Zip Bomb 防护与凭证脱敏），重建失败前操作链、提取 DOM 弹窗/表单报错、网络/200 业务错与 2 帧关键帧，产出初步四分类建议喂给分诊 Agent。
  3. **零配置跨账号差分越权引擎（[diff_replay.py](../src/aqa/security/diff_replay.py)）**：从实测 `http.jsonl` 自动筛选高优只读接口，以匿名及互补低权/跨部门账号重放，经 **5 层防误报差分判定 + 连续 3 次复现门禁** 检出未鉴权、BFLA、BOLA/IDOR 与 BOPLA 敏感泄露；既在测试执行/自主探索结束后自动直报缺陷，也可由 Agent 通过 `scan_cross_actor_auth` 主动触发。
  4. **栅栏同步并发竞态引擎（[race.py](../src/aqa/runtime/race.py)）**：通过 `threading.Barrier` 实现 2~30 并发毫秒级同步齐射，以 pytest `race_burst` fixture（[plugin.py](../src/aqa/runtime/plugin.py)）暴露给 AI 生成的并发脚本调用并断言。

### 4. AI 的“紧箍咒”：方法论引导 + 四层确定性硬守卫

- **思想钢印（[prompts.py](../src/aqa/agent/prompts.py) + [skills/](../skills/)）**：所有工作流动态融合 **“全栈业务与用户体验缺陷猎手（Full-Stack Business & UX Bug Hunter）”** 准则——严守真值优先级（严防白盒顺从洗白 Bug）、UI ↔ API ↔ DB 三角对账预言机、三幕纵深有状态与双标签陈旧态并发协议、灰盒 API 搭桥穿透上游阻断、访客/已登录双漏斗、业务优先与一洞一单精准路由标题。
- **四层确定性硬守卫**：
  1. **`PreToolUse` 路径与命令守卫（[hooks.py](../src/aqa/guard/hooks.py)）**：阻断访问 `.env`/密钥/`config/models.yaml`；被测代码仓严格只读（含 Bash 词法级检测输出重定向、`sed -i`/`rm`/`mv`/`cp` 及修改类 `git`）；禁止直接运行 `pytest`、数据库客户端、`curl`/`wget`、`docker`/`kubectl` 等；
  2. **`sqlglot` 只读 SQL AST 守卫（[sql.py](../src/aqa/guard/sql.py)）**：解析完整 SQL 语法树，拒绝多语句、任何写/删/改节点与危险函数，自动强制追加 `LIMIT`，叠加数据库会话级只读事务；
  3. **Python AST 断言防削弱与运行期核验（[assertions.py](../src/aqa/guard/assertions.py)）**：强制脚本中每条锁定预期 `E1..En` 均有 `check()`/`check_ui()` 断言、覆盖 `key_values`、禁止 `skip`/`xfail`/吞异常/硬编码常量/永真断言/0 执行假通过，且自愈前后断言集合必须 **100% 一致**；
  4. **运行时护栏与一次性容器隔离（[plugin.py](../src/aqa/runtime/plugin.py) · [auth.py](../src/aqa/runtime/auth.py) · [dispatcher.py](../src/aqa/sandbox_driver/dispatcher.py)）**：出口域名白名单、**托管账号零破坏拦截**（`check_managed_account_mutation`，自动阻断对共享账号改密/重置/注销/改敏）、LIFO `finally` 测试数据清理、Docker/K8s 非 root（`10000:10000`）只读根文件系统一次性容器（跑完即毁、支持一键强制销毁）。

---

## 三、逐功能拆解：各项业务功能中 AI 如何工作

### 第一类：8 大核心 AI 智能体工作流（编排位于 [src/aqa/workflows/](../src/aqa/workflows/__init__.py)）

#### 1. 业务规则与多端契约提炼（`rule_extraction`）
- **触发入口**：`POST /api/v1/projects/{project_id}/knowledge/cold-start`（[rules_knowledge.py](../src/aqa/api/routers/rules_knowledge.py)）
- **执行流程**：先确定性扫描所有关联本地代码仓并生成/更新代码摘要文档；随后启动 Agent 挂载完整 `.aqa-context/`（历史知识文档、代码仓软链、`code_map` 与库表画像），调用 `save_business_rules` / `create_business_rule` 与 `save_surface_contracts` 落库。
- **质量机制**：强制校验每条规则 `trace` 中的 `code_refs` 与 `db_tables` 真实存在；按编号或 `(module, title)` 自动增量更新递增版本并去重。

#### 2. 多维度测试用例设计（`case_design`）
- **触发入口**：`POST /api/v1/projects/{project_id}/versions/{version_id}/test-cases/generate`（[test_cases.py](../src/aqa/api/routers/test_cases.py)）
- **双阶段红蓝对抗闭环**：
  - **阶段一（主设计 Agent）**：加载 `test-design` 技能，融合需求文档/原型图、启用业务规则、多端契约、历史避坑库、`code_map` 与只读库画像，设计五维用例（功能 / 交互体验 / 单元 / 安全 / 集成）。当项目存在活跃 Web/H5 端时，强制注入 **45%~50%+ 浏览器 UI E2E 配比要求**。通过 `save_test_cases` 落库（自动修复规范化 `E1..En`、强校验 `trace`、解析规则关联 ID）。
  - **阶段二（内嵌独立 Critic 评审 Agent）**：阶段一产出用例后自动启动 `{task_id}-critic`，路由切换至 `case_review` 模型并加载 `case-review` 技能，结合启用评审检查清单逐条审查、通过 `submit_review(auto_fix=True)` 直接修订未锁定草稿、驳回无效用例，并自动实例化 `missing_scenarios` 补漏。

#### 3. 历史测试用例导入 AI 转化（`case_import`）
- **触发入口**：`POST /api/v1/projects/{project_id}/versions/{version_id}/test-cases/import-generate`（[test_cases.py](../src/aqa/api/routers/test_cases.py)）
- **双模式智能转化**（支持 `strict_1to1` / `transform_and_enhance` / `expand_from_seeds`）：
  - 先由 [legacy_cases.py](../src/aqa/ingest/legacy_cases.py) 纯确定性解析 `xlsx/csv/json/xmind/md/docx/doc`（支持 CodeArts 234 列宽表、深度目录与禅道续行还原）；
  - **`<= 25` 条（单分片完整闭环）**：挂载全量 `.aqa-context/` + `imported_cases/legacy_cases.md`，完成标准转化（把手工操作转为托管账号可执行步骤、补齐非破坏性数据生命周期与客观断言、绑定 `source_legacy_codes` 血缘），并走阶段二红蓝对抗 Critic 复审；
  - **`> 25` 条（多分片并发极速模式）**：按需求/模块切分为约 10 条/片的高内聚分片，以 **4 并发**运行受控轻量 Agent（关闭内置文件工具、`max_turns=6`，改由平台提前按中英文词干匹配提取候选路由/API/库表速查摘要直灌 Prompt）；每片跑完若检测到未覆盖源用例，立即追加定向缺口补漏子 Agent（`max_turns=4`），确保大批量导入高效且零遗漏。

#### 4. AI 用例评审与自动修订（`case_review`）
- **触发入口**：`POST /api/v1/projects/{project_id}/versions/{version_id}/test-cases/review`（[test_cases.py](../src/aqa/api/routers/test_cases.py)）
- **执行流程**：加载团队自定义评审检查清单 + 源码/库表全量上下文，独立 Critic Agent 加载 `case-review` 技能逐条审计用例边界、预期可判定性、Web/API 均衡度与三幕纵深场景，通过 `submit_review` 提交评审报告；开启 `auto_fix=True` 时自动修订草稿并补齐漏测场景。
- **人工关卡 ①**：QA 确认生效后，系统计算预期字段 SHA-256 锁定（`locked_hash`），**P0/P1 用例自动纳入版本核心回归池**。

#### 5. 自动化脚本生成（`script_generation`）
- **触发入口**：`POST /api/v1/projects/{project_id}/versions/{version_id}/scripts/generate`（[test_cases.py](../src/aqa/api/routers/test_cases.py)）
- **执行流程**：逐条已锁定用例拆分为独立子任务，**6 并发**执行。Agent 加载 `pytest-script` 技能，利用 `probe_api` / `probe_ui_page` 实测接口和真实 DOM（UI 用例严禁偷换为纯接口脚本），编写包含 `aqa.unique()`、`aqa.register_cleanup()` 与 UI↔API↔DB 三角对账的 pytest 脚本，循环调用 `run_tests` 沙箱调试，最终通过 `save_verified_script` 闯过**三态硬门禁**：
  1. **静态 AST 断言守卫**：所有锁定预期必须有对应 `check()`/`check_ui()` 且包含 `key_values`；
  2. **`verdict="passed"` 双跑幂等门禁**：强制连续通过 **2 轮独立沙箱运行**（`script_idempotency_runs=2`），每轮均需 `verify_runtime_execution` 确认每条预期真实命中 ≥1 次且清理回调全部成功；
  3. **`verdict="product_defect"` 缺陷直报门禁**：核实为真实断言失败（非脚本语法/收集错误）后，平台强制执行 2 次隔离重跑复现（共 3 次），直接经跨阶段去重写入缺陷中心；
  4. **`verdict="unverified"`**：仅环境不可达时降级落库（仍需先过 AST 守卫）。

#### 6. 测试执行、失败分诊与受控自愈（`test_execution` / `failure_triage`）
- **触发入口**：`POST /api/v1/projects/{project_id}/versions/{version_id}/runs`（[runs_defects.py](../src/aqa/api/routers/runs_defects.py)）及 `POST /api/v1/webhooks/trigger`（[cockpit_evolution.py](../src/aqa/api/routers/cockpit_evolution.py)）
- **四段式执行与诊断链路**：
  1. **确定性沙箱执行（不调 AI）**：[execution.py](../src/aqa/execution.py) 在隔离进程批量跑 `pytest`（加账号会话锁防 SSO 互踢），记录 `http.jsonl`、`db.jsonl`、`trace-*.zip`、失败截图/DOM 与 `frontend_invariants.jsonl`。
  2. **仅失败用例进入分诊（6 并发）**：若脚本在生成阶段已确认 `verification_status="product_defect"` 且本次仍为干净断言失败，走**免重审快通道**直接关联缺陷；其余失败用例自动隔离复现 2 次，并用 `trace_dissector` 预解剖 `trace-*.zip` 连同前端不变量写入 `failure_context.json`。
  3. **AI 根因诊断与受控自愈**：分诊 Agent 加载 `triage` + `pytest-script` 技能，通过 `submit_diagnosis` 精准归类：
     - `product_defect` → 经跨阶段 3-in-1 根因去重落库，进入**人工关卡 ②** 缺陷确认；
     - `script_issue` → 若提交自愈脚本，必须依次通过 **AST 守卫 + `compare_for_heal` 断言零修改锁 + 双跑幂等门禁** 才保存新脚本版本；
     - `expectation_outdated` → 自动将用例标为 `rule_changed` 退回重审；
     - `env_issue` → 标记环境波动，不污染缺陷库。
  4. **零配置越权复扫**：执行收尾自动基于本批 `http.jsonl` 运行 `diff_replay` 跨账号差分越权扫描，检出漏洞自动去重落库为 `越权放行` 缺陷。

#### 7. AI 深度灰盒自主探索（`exploration`）
- **触发入口**：`POST /api/v1/projects/{project_id}/versions/{version_id}/explorations`（[explorations.py](../src/aqa/api/routers/explorations.py)）
- **核心机制（[exploration.py](../src/aqa/exploration.py) + [workflows/exploration.py](../src/aqa/workflows/exploration.py)）**：
  - 支持 **5 种测试人设**（`flow_walker` / `boundary_breaker` / `ux_inspector` / `security_auditor` / `cross_surface`），启动前自动注入覆盖率账本未访问路由地图制导。
  - 挂载 **33 个 MCP 工具**（12 个通用 + **18 个 `browser_*` 工具**：快照、跳转、点击/坐标点击、填表、下拉、悬停、弹窗预置、工作区文件上传、XHR 日志检索、按键、滚动、后退、切账号/端、**3 标签页并发切换不刷新 `open_second_tab`/`switch_tab`/`close_tab`**、移动端 `390x844` 响应式布局检测 + `run_tests` / `report_finding` / `propose_test_case`）。
  - **交互教练与防误删**：内置 `Interaction Coach` 监测连续 `goto` 观光行为并实时纠偏；默认开启 `DANGEROUS_CLICK_RE` 拦截删除/清空/注销等高危点击（含坐标点击 DOM 反查）。
  - **当场实证与双重确定性兜底**：Agent 可当场 `run_tests` 验证最小复现脚本并用 `propose_test_case` 沉淀用例与脚本；探索结束后平台自动执行 **① 高确信度 DOM 硬哨兵缺陷兜底持久化**（补录因步数耗尽未上报的破图/空控件/脏占位符/严重移动端重叠）与 **② `diff_replay` 跨账号越权自动复扫**。

#### 8. 一键项目全自动 AI 测试（`full_auto` / Autopilot 7 阶段主控）
- **触发入口**：`POST /api/v1/projects/{project_id}/autopilot`（[projects.py](../src/aqa/api/routers/projects.py)）
- **7 阶段自动化串联与容错机制**：
  1. **Stage 1 · `context_warmup`**：确定性强制刷新全仓 `code_map` 与只读数据库画像；
  2. **Stage 2 · `rule_extraction`**：调用规则提炼子任务沉淀业务规则与多端契约；
  3. **Stage 3 · `case_design`**：有活跃需求时按需求串行设计；**无需求时基于覆盖率账本按未覆盖模块分片 4 并发设计**，并向各分片注入匹配的高危代码线索、未访问前端路由与 `stateful_flows` 长链路对账蓝图；
  4. **Stage 4 · `case_review_and_lock`**：全版本待审用例综合评审修订，随后自动 SHA-256 锁定预期并将 P0/P1 纳入回归池（唯一硬终止门禁：若累计生效用例为 0 则提前结束）；
  5. **Stage 5 · `script_generation`**：增量挑选尚未生成当前版本脚本的已锁定用例，6 并发生成并通过双跑幂等门禁；
  6. **Stage 6 · `test_execution`**：全量沙箱执行 + 失败分诊自愈 + 跨账号越权扫描；
  7. **Stage 7 · `exploration_and_report`**：
     - 先逐一做账号登录体检构建健康账号集；
     - 调用实测种子路由爬虫 `discover_live_ui_routes` 抓真实存活页面与实体种子 ID，结合静态前端路由划分互不重叠的功能域；
     - 按 0~4 级权限打分智能匹配测试账号（特权管理域优先配管理员，普通/越权域优先配标准用户）；
     - 规划互不重叠的多人设探索任务并发执行（2~4 并发，`deep_mode` 自动提升步数与会话数上限）；
     - 最终渲染并保存版本测试报告。

---

### 第二类：嵌入式轻量 AI 能力（直调大模型，非 Agent）

| 能力 | 核心文件 | 路由模型 | 运行机制与降级策略 |
| :--- | :--- | :---: | :--- |
| **AI 自动看页面登录（`ai_auto`）** | [auth.py](../src/aqa/runtime/auth.py) | `ai_login` | 提取登录页最多 60 个可见控件的**脱敏快照**（仅传 `value_len`，绝不传 `value`）与**凭证键名**，最多 2 轮规划 JSON 登录步骤（第 1 轮切模式/关弹窗，第 2 轮填表提交），本地注入解密后的真实凭证；全程抓包提取 `Authorization`/租户头/响应 Token/Cookie/Storage 并缓存供 UI 与 API 复用。未配模型或失败时无缝降级零硬编码正则启发式规划。 |
| **多模态原型图与内嵌图识图** | [parser.py](../src/aqa/ingest/parser.py) | `vision` | 支持 14 种格式文档解析；对独立图片（`png/jpg/webp`）及 `.docx`/`.doc`/`.pdf` 内嵌大图（≥80×80px，单文档最多 8 张）直调视觉模型提取结构化页面元素、字段校验与状态流转 Markdown。未配视觉模型时存图降级 `partial`，配好后可一键「重新解析」；Agent 运行期亦可通过 `mcp__aqa__inspect_image` 按需看图或双图比对。 |

---

### 第三类：能力边界——刻意保持为纯确定性的“智能”功能（不调大模型）

为控制成本、响应延迟与误报率，以下能力完全采用确定性算法/规则实现，**不调用大模型**：

| 功能模块 | 实现位置 | 确定性实现原理 |
| :--- | :--- | :--- |
| **需求上传自动生成名称/概要/验收要点** | [parser.py](../src/aqa/ingest/parser.py) `synthesize_requirement_summary` | 对解析后 Markdown 的标题、章节与列表做正则提取 |
| **自主探索章程“智能推荐”** | [explorations.py](../src/aqa/api/routers/explorations.py) `suggest_charters` | 查库聚合版本需求、权限规则、多端契约与避坑库，按模板组装建议章程 |
| **Git Diff 回归范围圈选（含 CI Webhook）** | [test_cases.py](../src/aqa/api/routers/test_cases.py) `select_regression_by_diff` | 执行 `git diff`，优先按用例与规则的 `trace`（源码/接口/库表）精确命中，叠加 P0 必跑与关键词回退（*圈选后若执行失败才会触发 AI 分诊*） |
| **质量驾驶舱评分、发布门禁与版本报告** | [reports.py](../src/aqa/reports.py) · [cockpit_evolution.py](../src/aqa/api/routers/cockpit_evolution.py) | SQL 聚合统计 + 扣分公式计算质量分与 `ALLOW`/`WARN`/`BLOCK` 门禁 + Jinja2 渲染 MD/HTML/Word（`.docx`） |
| **历史避坑模式沉淀与晋升规则/清单** | [runs_defects.py](../src/aqa/api/routers/runs_defects.py) · [cockpit_evolution.py](../src/aqa/api/routers/cockpit_evolution.py) | 缺陷确认后按缺陷类型归集至 `DefectPatternRow`，一键转为规则/评审项采用模板映射 |
| **历史用例导入解析预览与自动关联需求** | [legacy_cases.py](../src/aqa/ingest/legacy_cases.py) · [test_cases.py](../src/aqa/api/routers/test_cases.py) | 表头评分、宽表步骤配对、XMind 树展开与正则归并（仅在发起转化生成后才进入 `case_import` Agent） |
| **跨阶段 3-in-1 缺陷去重与归并** | [workflows/defects.py](../src/aqa/workflows/defects.py) `_find_cross_stage_duplicate_defect` | 标准化 API/路由/源码锚点 + 6 类互斥症状域 + 根因桶确定性匹配，支持静态冲突升级合并动态证据并防止不同页面/症状误合并 |

---

## 四、全系统 AI 工作流配置矩阵速查表

> `ALL_BUILTIN_TOOLS` = `["Read", "Grep", "Glob", "Bash", "Write", "Edit", "Task"]`（7 个）；`unified_12` = `unified_context_tools` 提供的 12 个全员标配进程内 MCP 工具。

| 工作流 / 能力 | 调用方式 | 模型路由键 | 内置工具 | 挂载 Skills | 默认轮次 / 并发 | 专属 MCP / 核心门禁 |
| :--- | :---: | :---: | :--- | :--- | :---: | :--- |
| **业务规则提炼** (`rule_extraction`) | Agent SDK | `rule_extraction` | `ALL_BUILTIN_TOOLS` | 无 | `240` 轮 / 单任务 | `unified_12` + `save_business_rules` / `create_business_rule` / `save_surface_contracts` |
| **用例设计** (`case_design` 阶段一) | Agent SDK | `case_design` | `ALL_BUILTIN_TOOLS` | `test-design` | `260` 轮 / 单任务 | `unified_12` + `save_test_cases`（强 `trace` 校验） |
| **用例设计内嵌 Critic** (阶段二) | Agent SDK | `case_review` | `ALL_BUILTIN_TOOLS` | `case-review` | `200` 轮 / 串联 | `unified_12` + `submit_review`（自动修订+补漏实例化） |
| **历史用例转化 ≤25 条** (`case_import`) | Agent SDK | `case_import` | `ALL_BUILTIN_TOOLS` | `test-design` → `case-review` | `260` + `200` 轮 | `unified_12` + `save_test_cases` → Critic `submit_review` |
| **历史用例转化 >25 条** (分片极速模式) | Agent SDK | `case_import` | **无（`[]`）** | 无 | `6` 轮（补漏 `4` 轮） / **4 并发** | 仅 `report_spec_conflict` + `save_test_cases`（速查摘要直灌） |
| **独立 AI 用例评审** (`case_review`) | Agent SDK | `case_review` | `ALL_BUILTIN_TOOLS` | `case-review` | `200` 轮 / 单任务 | `unified_12` + `submit_review` |
| **自动化脚本生成** (`script_generation`) | Agent SDK | `script_generation` | `ALL_BUILTIN_TOOLS` | `pytest-script` | `220` 轮/用例 / **6 并发** | `unified_12` + `run_tests` + `save_verified_script`（AST + 双跑幂等） |
| **失败分诊与自愈** (`failure_triage`) | Agent SDK | `failure_triage` | `ALL_BUILTIN_TOOLS` | `triage`, `pytest-script` | `180` 轮/用例 / **6 并发** | `unified_12` + `run_tests` + `submit_diagnosis`（断言锁 + 双跑幂等） |
| **AI 自主探索** (`exploration`) | Agent SDK | `exploration` | `ALL_BUILTIN_TOOLS` | `exploration` | `max(320, max_steps×3)` / 单会话 | `unified_12` + 18 个 `browser_*` + `run_tests` / `report_finding` / `propose_test_case` |
| **一键全自动** (`full_auto`) | 7 阶段主控 | `full_auto` + 各阶段路由 | 复用子阶段配置 | 聚合子阶段 | 阶段 3 四并发 / 5,6 六并发 / 7 二~四并发 | 覆盖率账本分片 + 实时爬虫功能域 + 跨阶段去重 + 报告 |
| **AI 自动登录** (`ai_auto`) | 直调 Proxy | `ai_login` | — | — | 最多 2 轮 | 脱敏 DOM + 凭证键名 → 启发式兜底 + 会话缓存 |
| **文档/原型图识图** | 直调 Proxy | `vision` | — | — | 单图 1 次（内嵌图上限 8 张） | Base64 多模态解析 → 失败降级 `partial` 可重解析 |

---

## 五、核心代码速查索引

| 关注维度 | 关键代码路径 |
| :--- | :--- |
| **Agent 运行器、环境变量隔离与遥测采集** | [src/aqa/agent/runner.py](../src/aqa/agent/runner.py) |
| **全栈质量猎手 Prompt 与系统提示词** | [src/aqa/agent/prompts.py](../src/aqa/agent/prompts.py) · [skills/](../skills/) |
| **12 个全员标配进程内 MCP 工具** | [src/aqa/agent/tools.py](../src/aqa/agent/tools.py) |
| **8 大核心工作流与 7 阶段 Autopilot 编排** | [src/aqa/workflows/](../src/aqa/workflows/__init__.py)（`runtime_bridge` / `defects` / `rules` / `design` / `case_import` / `review` / `scripting` / `execution` / `exploration` / `autopilot`） |
| **原生上下文物化、代码图谱、库表画像与 Git 快照** | [hub.py](../src/aqa/context/hub.py) · [code_map_collector.py](../src/aqa/context/code_map_collector.py) · [db_schema_collector.py](../src/aqa/context/db_schema_collector.py) · [git_collector.py](../src/aqa/context/git_collector.py) |
| **AI 自动登录与托管账号零破坏护栏** | [src/aqa/runtime/auth.py](../src/aqa/runtime/auth.py) |
| **多格式文档/原型图识图与历史用例解析** | [parser.py](../src/aqa/ingest/parser.py) · [legacy_cases.py](../src/aqa/ingest/legacy_cases.py) |
| **浏览器探索引擎、双标签管理与 UI 感知哨兵** | [exploration.py](../src/aqa/exploration.py) · [ui_perception.py](../src/aqa/runtime/ui_perception.py) |
| **三大确定性专项引擎（Trace / 并发 / 越权）** | [trace_dissector.py](../src/aqa/runtime/trace_dissector.py) · [race.py](../src/aqa/runtime/race.py) · [diff_replay.py](../src/aqa/security/diff_replay.py) |
| **确定性硬守卫（Hooks / SQL AST / 断言锁）** | [hooks.py](../src/aqa/guard/hooks.py) · [sql.py](../src/aqa/guard/sql.py) · [assertions.py](../src/aqa/guard/assertions.py) |
| **一次性容器调度与 pytest 运行时插件** | [dispatcher.py](../src/aqa/sandbox_driver/dispatcher.py) · [plugin.py](../src/aqa/runtime/plugin.py) · [execution.py](../src/aqa/execution.py) |
| **模型协议代理、苍穹签名与加密热重载** | [proxy.ts](../services/provider-proxy/src/proxy.ts) · [anthropic-chat-translator.ts](../services/provider-proxy/src/translator/anthropic-chat-translator.ts) · [cangqiong-auth.ts](../services/provider-proxy/src/cangqiong-auth.ts) |

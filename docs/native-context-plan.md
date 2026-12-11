# 工作流智能体原生上下文挂载与深度闭环升级方案

> 本文整理自 `/grill-me` 访谈共识，旨在彻底解决当前 `aqa-v2` 智能体测试过程中的“信息饥饿”与“盲写失真”问题，在不计较 Token 消耗、以极致测试效果为核心目标的前提下，为现有 6 条工作流智能体构建全量项目上下文原生挂载底座与实跑验证闭环。

> [!IMPORTANT]
> **状态：待实施**（核对日期 2026-12-11）。本文中的 `src/aqa/context/`、`describe_db_schema` / `git_inspect` / `probe_api` / `search_project_assets` 工具、`verification_status` 字段、`context-status` / `context-refresh` 接口、`AQA_MAX_TURNS_CASE_REVIEW` / `AQA_MAX_TURNS_EXPLORATION` 等均**尚未落地**；§1「现状诊断」与当前代码一致。当前已实现的行为请以 [system-guide.md](system-guide.md) 为准。

---

## 1. 背景与现状诊断

通过对 `aqa-v2` 当前代码库的梳理，明确了以下两类现状与短板：

1. **角色范围对齐**：当前系统运行 **6 条核心工作流智能体**（`rule_extraction` 规则提炼、`case_design` 多维用例设计、`case_review` 用例评审、`script_generation` 脚本生成、`failure_triage` 失败诊断与自愈、`exploration` 自主探索含 5 种测试人设）以及 2 个单轮辅助能力（`ai_login` / `vision`）。本次改造聚焦这 **6 条工作流智能体**，不新增冗余角色，先把全量项目信息彻底挂满、做出极致效果。
2. **当前上下文挂载的真实短板**：
   - **资产重度截断**：`src/aqa/workflows_db.py` 与 `src/aqa/agent/runner.py` 中对需求文档（`[:8000]` / `[:4000]`）、知识库（`[:4500]` / `[:3000]` / `[:20000]`）、业务规则（`[:40]` / `[:25]`）、缺陷模式（`[:15]`）存在大量截断与数量上限。
   - **能力与工具不均**：所有工作流均未开放 `Bash`，无法直接执行只读 `git log / git diff / git blame`；规则提炼 / 用例评审 / 失败诊断未挂载 `query_readonly_db`；脚本生成在数据库驱动工作流中仅有 `save_verified_script` 静态检查，未挂载 `run_tests` 实跑闭环。
   - **缺失 Git 变更与全库 Schema 视图**：无各本地代码仓的 Git 分支、HEAD、提交历史、修改热点与近期 Diff 快照；无数据库全表 DDL Schema 与样例预挂载；且 `local` 模式下库凭证环境变量 `extra_env` 未线程安全地注入只读查询。
   - **Prompt 保守限制过多**：Prompt 与 Skills 中存在“控制在 10~15 次文件读取内”“控制代码抽查轮次”“最多修改 3 轮”等省 Token 约束，限制了智能体深度交叉验证的能力。

---

## 2. 已对齐的核心设计决策总表

| 维度 | 最终决策 |
| :--- | :--- |
| **目标范围** | 聚焦现有的 **6 条工作流智能体**（`rule_extraction` / `case_design` / `case_review` / `script_generation` / `failure_triage` / `exploration` 含 5 种人设），不新增角色 |
| **四大原生数据源** | ① **多仓源码**（纯本地 `local_path` 只读挂载，不做远程 `git clone/pull` 与 Git 凭证托管，严禁修改宿主机分支与工作区）<br>② **Git 历史与变更**（任务前只读提取分支、HEAD、近期提交、热点文件与 Diff；任务中支持只读 `git` 命令与 Git MCP 工具）<br>③ **只读数据库全量上下文**（自动采集全库表/视图 DDL、列注释、主外键索引、近似行数 + 每表前 3~5 行自动脱敏样例，30 分钟项目级缓存 + 一键刷新）<br>④ **平台全量业务与测试资产**（无截断需求原文与原图路径、全部知识库与代码扫描、全部业务规则、多端契约、已有用例、已通过参考脚本、历史缺陷与缺陷模式、完整运行证据） |
| **原生挂载架构** | **纯原生文件挂载 + 极简 Prompt**：全部信息无截断物化到工作区 `.aqa-context/` 并生成 `MANIFEST.json` 与 `INDEX.md`；`CLAUDE.md` 提供全景导航；Prompt 只保留任务目标、范围与目录索引，彻底移除所有截断与“少读文件/控轮次”指令 |
| **工具与安全边界** | **全员不限制工具种类**（统一标配 `Read / Grep / Glob / Bash / Write / Edit` + 全套平台 MCP 工具），死守 **4 条安全底线**：① 被测代码仓只读；② 数据库只读；③ 测试账号凭证与系统密钥对 Agent 不可见；④ 禁止提权/容器逃逸命令 |
| **脚本实跑闭环** | 脚本生成（`script_generation`）强制接入 `run_tests` 实跑自修闭环，采用**三态落库**：`passed`（实跑通过）、`product_defect`（真 Bug 落库并自动写入缺陷中心 `pending_confirm`）、`unverified`（环境不可达时降级落库并在前端标红提示“未经实跑验证”） |
| **诊断 / 探索与轮次** | 放宽轮次上限（80~150 轮可配置）并重写 5 套 Skills；失败诊断（`failure_triage`）挂载完整运行证据目录 + Git Commit/代码行精准归因 + 自愈脚本必实跑通过；自主探索（`exploration`）升级为“源码路由 + 权限注解 + Git 变更 + DB 对账”驱动的灰盒探索 |
| **运行态与前端** | 同步适配 `local` 与 `docker` 沙箱模式；前端补齐：① 项目管理页本地仓 Git 状态与只读库 Schema 缓存状态 + 一键刷新按钮；② 任务工作台展示 `.aqa-context/` 挂载清单与文件统计；③ 用例/回归页对 `unverified` 脚本显式标红 |

---

## 3. 总体架构与 `.aqa-context/` 目录规范

### 3.1 数据挂载与执行架构

```mermaid
flowchart TB
    subgraph Sources["四大原生信息源"]
        Repos["本地多仓源码 (local_path, 只读)"]
        Git["本地 Git 历史 / 热点 / Diff (只读)"]
        DB["只读业务库 (MySQL / PostgreSQL)"]
        Assets["平台 DB 全量资产 (规则/需求/知识库/用例/脚本/缺陷/证据)"]
    end

    subgraph Hub["统一上下文引擎 (aqa.context)"]
        GitCol["git_collector.py<br/>safe.directory=* 只读快照"]
        DBCol["db_schema_collector.py<br/>全库 DDL + 脱敏样例 + 30min 缓存"]
        CtxHub["ProjectContextHub<br/>无截断物化 .aqa-context/ + MANIFEST.json"]
    end

    subgraph Runtime["Agent 运行时与安全护栏 (runner.py + guard/hooks.py)"]
        Workdir["会话工作区 work/<br/>CLAUDE.md 全景导航 + .aqa-context/"]
        Tools["全员统一工具集<br/>Read/Grep/Glob/Bash/Write/Edit + MCP 工具"]
        Guard["PreToolUse 护栏<br/>代码仓只读 / DB 只读 / 凭证不可见 / 禁提权"]
    end

    subgraph Workflows["六大工作流深度闭环"]
        RuleExt["业务规则深度提炼<br/>(rule_extraction)"]
        CaseDes["五维用例深度设计<br/>(case_design)"]
        CaseRev["源码+真库级用例评审<br/>(case_review)"]
        ScriptGen["run_tests 实跑三态闭环<br/>(script_generation)"]
        Triage["完整证据+Git 归因+自愈实跑<br/>(failure_triage)"]
        Explore["源码+DB+Git 灰盒探索<br/>(exploration)"]
    end

    Repos --> GitCol --> CtxHub
    Git --> GitCol
    DB --> DBCol --> CtxHub
    Assets --> CtxHub
    CtxHub --> Workdir --> Workflows
    Tools --> Workflows
    Guard -.->|"实时拦截越界写与提权"| Tools
```

### 3.2 工作区 `.aqa-context/` 标准目录结构

每次任务启动前，由 `ProjectContextHub` 在 `<session_dir>/work/.aqa-context/` 物化以下完整结构：

- `.aqa-context/INDEX.md`：全量上下文导航表（目录说明、条目统计、文件清单）
- `.aqa-context/MANIFEST.json`：结构化挂载清单，同时回传给 `agent_init` 事件与任务遥测（供前端工作台渲染）
- `.aqa-context/project.json`：项目信息、多端入口 `surfaces`、多端契约、公开测试账号属性（不含凭证）
- `.aqa-context/repos/README.md` 与 `<repo_name>` 只读目录软链（目标落于 `read_roots`，天然只读）
- `.aqa-context/git/<repo_name>/`：
  - `info.json`（分支、HEAD Commit、作者、日期、未提交变更统计）
  - `recent_log.md`（最近 40 次提交日志与 `--stat`）
  - `hotspots.md`（近 100 次提交高频变更文件 TOP 50）
  - `recent_diff.patch`（工作区相对 HEAD 与最近 10 次提交的只读补丁，单仓上限 512KB 防二进制膨胀）
- `.aqa-context/db/<db_name>/`：
  - `README.md`（全库总览导航）
  - `meta.json`（方言、采集时间戳、TTL、表/视图数量、错误/告警）
  - `SUMMARY.md`（全库表/视图清单、类型、近似行数、注释、外键关系）
  - `tables/<table_name>.md`（完整字段定义、外键、`SHOW CREATE TABLE` / 结构化 DDL、前 3~5 行自动脱敏样例）
- `.aqa-context/rules/`：`all_rules.md` 与按分类拆分的 `<category>.md`（全量启用业务规则，不截断）
- `.aqa-context/contracts/contracts.md`（全量多端交互契约）
- `.aqa-context/knowledge/`：`INDEX.md` + 每份知识库/代码扫描文档全文（不截断）
- `.aqa-context/requirements/`：`index.md`、`CURRENT_REQUIREMENT.md`（若指定需求）、各需求 `<slug>/requirement.md` 与 `files/<filename>.md`（完整 `parsed_md` 及原始附件/原型图存储路径）
- `.aqa-context/assets/`：
  - `test_cases.md` 与 `test_cases.json`（版本/项目内全部未废弃用例）
  - `reference_scripts/`（同项目近期最多 15 个已通过 `verification_status == "passed"` 的高质量脚本范例）
  - `defects.md` 与 `defect_patterns.md`（历史有效缺陷与缺陷模式库）
- `.aqa-context/evidence/<run_id>/`（脚本试跑与测试执行的运行证据目录，包含 `http.jsonl`、`db.jsonl`、`dom-*.html`、`screenshot-*.png`、`stdout.txt`、`stderr.txt`、`outcomes.json`）

---

## 4. 分步详细实施方案

### Step 1：数据库 Schema 轻量升级（支持脚本实跑三态验证状态）
- **`src/aqa/db/tables.py`**
  - 在 `TestScriptRow` 新增字段：
    - `verification_status: Mapped[str] = mapped_column(String(24), default="passed")`（可选值：`passed` | `product_defect` | `unverified`）
    - `verification_note: Mapped[str] = mapped_column(Text, default="")`
- **`src/aqa/db/session.py`**
  - 在 `init_db()` 的轻量列补齐逻辑中检查 `test_scripts` 表，自动 `ALTER TABLE test_scripts ADD COLUMN ...`（默认值 `'passed'` / `''`），保证现有 SQLite 与 PostgreSQL 库平滑升级。
- **`src/aqa/api/routers/test_cases.py`**
  - `_case_view()` 返回的 `latest_script` 中补充 `verification_status` 与 `verification_note`；继承脚本与手动保存脚本保持兼容默认值。

### Step 2：新增统一项目上下文引擎 `src/aqa/context/`
1. **`src/aqa/context/git_collector.py`**：
   - 所有命令显式使用 `git -c safe.directory=* -C <repo_path>`，只读执行且超时受控（`timeout=15`）。
   - 提供 `inspect_repo_git(repo_path)`（供项目管理页状态查询）与 `collect_repo_git_snapshot(...)`（落盘 `info.json`、`recent_log.md`、`hotspots.md`、`recent_diff.patch`）。
   - 对路径不存在或非 Git 仓库平稳降级写入状态说明，不阻断任务。
2. **`src/aqa/context/db_schema_collector.py`**：
   - 缓存路径：`workspace_root() / "context_cache" / <project_id> / "db" / <db_name>/`，默认 TTL `1800` 秒（可通过 `AQA_DB_SCHEMA_CACHE_TTL_S` 配置）。
   - 敏感列名正则自动脱敏：匹配 `password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|salt|cookie|session|credential|id_?card|identity|bank_?card|cvv|mobile|phone|email`（大小写不敏感）的非空列值统一掩码为 `"***MASKED***"`。
   - 兼容 MySQL 与 PostgreSQL，统一通过线程安全的 `ReadonlyDB(cfg, dsn_overrides=extra_env)` 采集全库表/视图、字段注释、主外键、完整 DDL 与每表前 3~5 行脱敏样例。
   - 提供 `collect_database_schema`、`collect_project_db_schemas`、`get_db_cache_status`。
3. **`src/aqa/context/hub.py`** & **`src/aqa/context/__init__.py`**：
   - `_snapshot_project_assets`：在短事务 `with session_scope() as db:` 内一次性将全部数据库记录快照为纯 Python 字典并立即关闭连接，避免后续文件/网络 I/O 持有 SQLite 锁。
   - `ProjectContextHub.materialize_task_context(...)`：生成完整 `.aqa-context/` 目录树、`INDEX.md`、`MANIFEST.json` 并返回摘要与 `extra_read_roots`（涵盖存储目录如原型图原图）。
   - `ProjectContextHub.inspect_project_context_status(db, project_id)`：返回各仓 Git 状态、各库缓存状态及平台资产总量。

### Step 3：修复 `ReadonlyDB` 并发注入、统一全员工具集与升级安全护栏
1. **`src/aqa/runtime/db.py`**
   - 给 `ReadonlyDB.__init__(self, project: ProjectConfig, dsn_overrides: dict[str, str] | None = None)` 增加 `dsn_overrides` 参数，优先读取传入的已解密 DSN，回退 `os.environ`，彻底修复 `local` 模式下库凭证未注入环境的问题，并避免并发协程篡改全局 `os.environ`。
2. **`src/aqa/agent/tools.py`**
   - 新增统一只读工具工厂 `unified_context_tools(...)`，供全部 6 条工作流标配挂载：
     - `list_accounts`：查看测试账号别名与公开业务属性（无凭证）
     - `list_databases`：查看只读库清单
     - `describe_db_schema`：按库名/表名关键字快速查阅 `.aqa-context/db/` 中的表清单或单表完整 DDL 与脱敏样例
     - `query_readonly_db`：带 `dsn_overrides` 与 `check_readonly_sql` 守卫的只读 SQL 查询
     - `git_inspect`：受控只读 Git 查询（`log` / `diff` / `show` / `blame` / `status`），严格限定在项目已配本地仓库内执行
     - `probe_api`：白名单域名内的受控接口探测工具，内部复用 `api_login` 用测试账号别名鉴权，仅返回状态码、脱敏响应头与响应体预览，绝不向 Agent 暴露密码、Token 或 `Authorization` 原文
     - `search_project_assets`：按关键字快速检索规则、用例、缺陷、知识库摘要
3. **`src/aqa/guard/hooks.py`**
   - 保留既有命令与路径拦截规则（`curl`、`pytest`、`mysql`、`printenv`、`git push`、`.env`、`/etc/passwd` 等），确保既有守卫单元测试全数兼容。
   - 增强 **Bash 只读仓保护**：当 Bash 命令含写/删/改文件操作（`>`、`>>`、`tee`、`cp`、`mv`、`rm`、`touch`、`mkdir`、`sed -i`、`perl -i`、`chmod`、`chown`）且引用路径解析落在 `read_roots`（非 `write_roots`）内时直接拦截拒绝。
   - 放行针对 `read_roots` 的只读 `git -C <repo> log/diff/show/blame/status`、`rg`、`jq`、`wc`、`head` 及工作目录内的分析脚本。

### Step 4：升级 `AgentTask`、运行器与轮次配置
1. **`src/aqa/config.py`**
   - `RuntimeSettings` 放宽并补齐全部 6 条工作流轮次上限（支持环境变量覆写）：
     - `max_turns_rule_extraction = 100` (`AQA_MAX_TURNS_RULE_EXTRACTION`)
     - `max_turns_case_design = 120` (`AQA_MAX_TURNS_CASE_DESIGN`)
     - `max_turns_case_review = 80` (`AQA_MAX_TURNS_CASE_REVIEW`)
     - `max_turns_script_generation = 100` (`AQA_MAX_TURNS_SCRIPT_GENERATION`)
     - `max_turns_failure_triage = 80` (`AQA_MAX_TURNS_FAILURE_TRIAGE`)
     - `max_turns_exploration = 120` (`AQA_MAX_TURNS_EXPLORATION`)
     - `script_max_rounds = 5` (`AQA_SCRIPT_MAX_ROUNDS`)
2. **`src/aqa/agent/runner.py`**
   - `AgentTask` 新增 `context_manifest` 与 `prepare_workdir_hook: Callable[[Path], dict[str, Any] | None] | None`。
   - `run_agent()` 创建 `work` 目录后先执行 `prepare_workdir_hook(work)` 完成 `.aqa-context/` 物化，并将返回的 `extra_read_roots` 合并进 `read_roots` 与 `add_dirs`。
   - 重写 `render_claude_md(project, workflow, context_manifest=None)`：输出 `.aqa-context/` 全景导航、本地源码仓/Git/数据库摘要、工具使用规范与 4 条安全底线，移除原 `[:20000]` 截断内联知识库逻辑。
   - 更新 `_summarize_tool_call()` 补充新工具中文摘要；将 `context_manifest` 写入 `agent_init` 事件与 `summary.json`。

### Step 5：全面改造 6 条工作流与 5 套 Skills
1. **统一工作流配置（`src/aqa/workflows_db.py`）**：
   - 全员统一内置工具：`ALL_BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "Edit"]`。
   - `_build_agent_telemetry(..., context_manifest=...)` 持久化挂载清单到 `agent_tasks.result.agent_telemetry.context_manifest`。
   - **业务规则提炼 (`run_rule_extraction`)**：全量挂载 `.aqa-context/` 与全套工具，取消“10~15 次文件读取”与“8~15 条”限制，引导深入多仓源码、库表结构与知识库提炼完备业务规则。
   - **测试用例设计 (`run_case_design`)**：改为极简导航 Prompt + `.aqa-context/` 全量文件，强制结合源码、库表、近期 Git 变更、多端契约与历史缺陷模式交叉验证后设计高价值用例。
   - **测试用例评审 (`run_case_review`)**：将待审用例与检查清单写入 `.aqa-context/review_input.json`，引导评审专家直查源码接口/权限逻辑与只读库真实数据实证每条用例与预期，识别遗漏场景。
   - **自动化脚本生成 (`run_script_generation`)**：
     - 挂载 `mcp__aqa__run_tests`：在工作区实际运行脚本，并将 `run_dir` 全部证据复制进工作区 `evidence/<run_id>/` 方便 `Read` 排查。
     - 升级 `mcp__aqa__save_verified_script`：支持三态提交：
       1. `verdict="passed"`：强制要求最近一次 `run_tests` 全部通过且过 AST 守卫；
       2. `verdict="product_defect"`：确认脚本正确且在断言处失败（非语法/收集错），落库脚本（`verification_status="product_defect"`）并自动在 `DefectRow` 建缺陷单；
       3. `verdict="unverified"`：环境不可达/连接失败时降级落库（`verification_status="unverified"`，记录 `verification_note`），不阻断资产沉淀。
   - **失败诊断与自愈 (`_ai_diagnose_failure`)**：
     - 挂载失败运行完整证据目录 `.aqa-context/evidence/<run_id>/` 及全量项目上下文。
     - 挂载 `run_tests` 与 `submit_diagnosis`；判定 `script_issue` 提交 `healed_source_code` 时，除过断言防篡改守卫外，强制要求自愈脚本在 `run_tests` 实跑全绿后才允许落库；鼓励用 `git_inspect` 将 `product_defect` 精准归因到 Commit 与代码行。
   - **AI 自主探索 (`run_exploration`)**：
     - 升级为**灰盒自主探索**：先读取 `.aqa-context/repos/` 路由表与权限注解、`.aqa-context/git/recent_log.md` 近期变动与 `.aqa-context/db/` 库表结构制定狩猎清单，再操控真实浏览器配合 `query_readonly_db` 对账与 `browser_switch_actor` 越权对比。
2. **重写 5 套 Skills（`skills/*/SKILL.md`）**：
   - 同步更新 `test-design`、`case-review`、`pytest-script`、`triage`、`exploration` 五份手册，加入 `.aqa-context/` 标准阅读路径、源码/Git/DB 交叉验证规范、脚本实跑三态流程、失败诊断的证据与 Commit 归因流程及灰盒探索守则，全面移除省步数/截断引导。

### Step 6：Docker 沙箱驱动适配 (`src/aqa/sandbox_driver/docker_driver.py`)
- 保持 `workspace`、 `storage` 与所有 `spec.repo_paths` 只读同路径挂载。
- 在容器启动环境变量中注入 `GIT_CONFIG_COUNT=1`、`GIT_CONFIG_KEY_0=safe.directory`、`GIT_CONFIG_VALUE_0=*`，解决容器 uid `10000` 读取宿主机挂载 `.git` 目录触发 `dubious ownership` 的权限拒斥问题。

### Step 7：后端 API 与 Vue 3 前端可观测性补齐
1. **后端接口 (`src/aqa/api/routers/projects.py`)**：
   - `GET /projects/{project_id}/context-status`：返回本地代码仓 Git 状态、只读库 Schema 缓存状态、平台资产统计。
   - `POST /projects/{project_id}/context-refresh`：支持指定库或全库强制刷新 Schema 与脱敏样例缓存。
2. **前端类型与接口 (`web/src/types/api.ts`, `web/src/api/index.ts`)**：
   - 新增 `ContextManifestSummary`、`ProjectContextStatus`、`RepoGitStatus`、`DbSchemaCacheStatus` 类型及 `projectsApi.contextStatus` / `projectsApi.refreshContext`；扩展 `TestScriptSummary` 与 `AgentTelemetry`。
3. **前端页面**：
   - `web/src/views/ProjectsView.vue`：在项目详情中增加“智能体原生挂载上下文状态”展示（代码库 Git 分支/HEAD/本地路径状态、数据库 Schema 缓存表数/采集时间/过期状态与“一键刷新 Schema 缓存”按钮、平台资产总量概览）。
   - `web/src/components/PageTaskWorkbench.vue`：在“上下文与提示词 (Prompt)”页签新增“原生挂载项目上下文（`.aqa-context/`）”可视化卡片，展示每次任务实际挂载的仓/Git/DB/规则/知识库/需求/参考脚本/缺陷/证据明细与总文件体积。
   - `web/src/views/TestCasesView.vue` & `web/src/views/RegressionView.vue`：根据 `latest_script.verification_status` 区分展示状态标签（`unverified` 使用醒目红色 `pill-danger` 提示“未经实跑验证”并展示原因说明，`product_defect` 使用 `pill-warning`，`passed` 保持绿色 `pill-success`）。

### Step 8：自动化测试与验收标准
1. **新增单测 `tests/test_context_hub_and_workflows.py`**：覆盖 Git 只读采集与不改工作区验证、DB Schema 采集与敏感字段自动脱敏及 30 分钟缓存/强制刷新、`ProjectContextHub` 无截断物化与软链/证据映射、`GuardPolicy` 只读 git 放行与 Bash 写代码仓拦截、`ReadonlyDB` `dsn_overrides` 与 `git_inspect` / `probe_api` 工具行为、脚本实跑三态落库、项目上下文 API 与 Docker `safe.directory` 环境变量检查。
2. **验收标准**：
   - `uv run pytest -q` 全量测试 100% 通过。
   - `cd web && npm run typecheck && npm run build` 0 类型错误且生产构建通过。

---

## 5. 关键避坑清单

1. **Docker 容器 Git 属主冲突**：非 root uid `10000` 访问宿主机只读挂载的 `.git` 必须带 `safe.directory=*`（命令行参数 + 容器环境变量双保险）。
2. **`ReadonlyDB` 并发环境变量竞态**：必须通过 `dsn_overrides` 传参实现协程安全，禁止在异步任务中直接覆写全局 `os.environ`。
3. **脚本试跑/失败诊断证据目录读取权限**：`run_pytest` 默认输出在 `workspace/<project>/runs/<run_id>/`，`run_tests` 工具需同步将证据复制到 `workdir/evidence/<run_id>/`，确保容器/本地模式下 Agent 都能直接 `Read` 截图与 `http.jsonl`。
4. **守卫回归兼容**：白名单接口探测通过 MCP 工具 `probe_api` 实现，保留 `GuardPolicy` 对 Bash 侧 `curl`、`pytest`、`mysql`、`printenv`、`git push` 的拦截，确保原有守卫测试不变红。
5. **SQLite 并发短事务**：在 `ProjectContextHub` 中先用短事务快照平台资产后立即释放 DB session，再执行 Git/外部数据库采样与写文件操作，防止与异步工作流事件写入产生锁冲突。

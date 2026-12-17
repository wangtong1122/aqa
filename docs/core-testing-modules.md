# AQA v2 核心测试模块功能、流程与智能体指南

> **代码基线**：分支 `v2` @ `1cbc6ad`（2026-12-17）｜**API 全局前缀**：`/api/v1`（`src/aqa/api/app.py:62-65`）  
> **编写依据**：全部结论核自仓库实际源码与 `skills/` 定义，未读取或输出 `.env` 与 `config/models.yaml` 中的任何密钥；文内路径均为仓库相对路径并附精确行号。

## 目录

1. [文档定位与代码基线](#1-文档定位与代码基线)
2. [核心测试模块全景总览](#2-核心测试模块全景总览)
3. [智能体运行时底座、工具与三道硬守卫](#3-智能体运行时底座工具与三道硬守卫)
4. [分模块功能文档与执行流程](#4-分模块功能文档与执行流程)
5. [智能体、直连 LLM 与确定性环节全景对照表](#5-智能体直连-llm-与确定性环节全景对照表)
6. [源码核查发现的边界与已知差异汇总](#6-源码核查发现的边界与已知差异汇总)

---

## 1. 文档定位与代码基线

### 1.1 `v2` @ `1cbc6ad` 关键运行时基线

| 维度 | 当前实现 | 源码依据 |
| --- | --- | --- |
| **沙箱执行模式** | 仅支持 `docker`（默认）与 `kubernetes`；`LocalSandboxDriver` 及 `local` 模式已删除，传入非法值直接抛 `ValueError`（仅保留对历史 `local` 任务的安全取消） | `src/aqa/sandbox_driver/base.py:21,40,59-65`、`dispatcher.py:113-130` |
| **数据库迁移（`init_db`）** | 已移除 FastAPI 启动、容器 `worker-exec` 与懒加载 session 的自动 `init_db()` 调用；启动仅执行 `get_engine()`、幂等写入默认账号与基线版本。DDL 迁移须离线导出 SQL 后由运维手动执行 | `src/aqa/api/app.py:30-38`、`src/aqa/cli.py:65-73`、`src/aqa/db/session.py:191` |
| **精简 CLI（4 命令）** | `aqa worker-exec --task-id <id>`（容器内入口）、`aqa serve`（默认 `127.0.0.1:4810`）、`aqa db sql [revision]`（离线导出 Alembic MySQL DDL）、`aqa secret encrypt <plain>`（AES-GCM `enc:v1:...`）；主回调执行 `load_dotenv(..., override=False)` | `src/aqa/cli.py:29-73`、`pyproject.toml:43` |
| **主库与版本模型** | MySQL 8.0 唯一主库（单测可显式传 SQLite URL）；以「项目 → 版本 → 需求」为主轴，区分可写子版本与只读聚合基线版本 | `README.md:31`、`src/aqa/api/version_scope.py:86-95` |

### 1.2 与姊妹手册的分工

- **本文档（`docs/core-testing-modules.md`）**：面向研发与测试团队，阐述运行时底座、沙箱与模型路由、工具与硬守卫、11 组核心测试模块的 API 入口、端到端流程、智能体/超参/并发、落库产物以及源码级边界差异。
- **姊妹手册**：[核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md)——聚焦 5 套内置技能（含 `test-design/references/` 3 份参考文件）的全文要点、加载与在线编辑机制、提示词分层组装流水线，以及全仓所有 System / User / Persona / Direct LLM 提示词原文摘录与 Schema 清单。

---

## 2. 核心测试模块全景总览

### 2.1 模块与触发入口汇总表

> 所有异步任务均经 13 个同步 `def` HTTP 路由（共 14 处 `bg.add_task(asyncio.run, dispatch_task(...))` 调用）派发至 `execute_task_in_process` 对应的 **8 个** `agent_tasks.workflow`。下表省略统一前缀 `/api/v1`。

| 模块 | 核心定位 | `workflow` | 触发 HTTP API（主要入口） | 执行形态 | 模型 Route Key（回退链） | 启用技能 | 关键并发 / 超时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **4.1 上下文与解析** | 物化 `.aqa-context/` 与多格式文档/历史用例解析 | 无（同步） | `GET /projects/{pid}/context-status`、`POST /projects/{pid}/context-refresh`、`POST .../requirements/import`、`POST .../knowledge/import-files`、`POST .../test-cases/import-preview` | 确定性为主 + 可选直连 LLM（识图） | `vision`（不回退） | 无 | 串行；识图 `60s`、LibreOffice `60s`、Git `15s`、OpenAPI `4s` |
| **4.2 规则提炼** | 代码库扫描 + 提炼/更新业务规则与多端契约 | `rule_extraction` | `POST /projects/{pid}/knowledge/cold-start` | SDK Agent | `rule_extraction` → `case_design` → `default` | 无 | 单任务或 KB 分片（`≥12` 份，`Semaphore(4)`）；`max_turns=240` |
| **4.3 用例设计** | 五维用例生成 + 内嵌红蓝对抗 Critic + 覆盖率补漏 | `case_design` | `POST .../versions/{vid}/test-cases/generate`、`POST .../baseline-regression/generate` | SDK Agent（双阶段 / 分片） | `case_design`；Critic 用 `case_review` → `case_design` | `test-design`、`case-review` | 单任务或 KB 分片（`≥12` 份，`Semaphore(4)`）；`260` / `200` 轮 |
| **4.4 历史用例导入** | 历史用例转化/增强/扩写并建立血缘溯源 | `case_import` | `POST .../versions/{vid}/test-cases/import-generate` | SDK Agent（单分片 / 极速分片） | `case_import` → `case_design`；Critic 用 `case_review` | 单分片：`test-design`、`case-review`；多分片：无 | `>25` 条按 10 条/片 `Semaphore(4)`；`6/4` 轮或 `260/200` 轮 |
| **4.5 用例评审** | 独立 AI 对抗评审、可选自动修订/淘汰/补漏 | `case_review` | `POST .../versions/{vid}/test-cases/review` | SDK Agent | `case_review` → `case_design` → `default` | `case-review` | 单任务；`max_turns=200` |
| **4.6 脚本生成** | 生成 pytest 脚本并通过 AST + 三态门禁入库 | `script_generation` | `POST .../versions/{vid}/scripts/generate` | SDK Agent | `script_generation` → `default` | `pytest-script` | 用例并发 `Semaphore(6)`；`max_turns=220`；pytest `900s` |
| **4.7 执行与自愈** | 隔离运行 pytest、多次复现、AI 4 分类归因与受控自愈 | `test_execution` | `POST .../versions/{vid}/runs`、`POST .../baseline-regression/run` | 确定性执行 + SDK Agent 归因 + 可选直连 `ai_login` | 归因 `failure_triage`；登录 `ai_login` → `failure_triage` | 归因：`triage`、`pytest-script` | 归因并发 `Semaphore(6)`；`max_turns=180`；pytest `900s` |
| **4.8 缺陷复现/验证** | 跨阶段去重、隔离复现与修复验证关单/重开 | 复用 `test_execution` | `POST .../defects/{did}/verify-fix`、`POST .../defects/{did}/reproduce` | 确定性治理 + 复用 `test_execution` | 同 `test_execution`（仅失败且 `auto_diagnose`） | 同上 | 同上（`reproduce` 默认 `auto_diagnose=False`） |
| **4.9 自主探索** | 真实浏览器灰盒交互狩猎、哨兵兜底与越权复扫 | `exploration` | `POST .../versions/{vid}/explorations` | SDK Agent（单会话） | `exploration` → `case_design` → `default` | `exploration` | Playwright 单线程；`max_turns=max(320, max_steps*3)` |
| **4.10 Autopilot** | 单容器内串行 7 阶段 + 前置冒烟全自动编排 | `full_auto` | `POST /projects/{pid}/autopilot`（预览：`/autopilot/preview`） | 确定性编排器（驱动子工作流） | `full_auto` → `case_design`（仅元信息） | 自身无；聚合子阶段技能 | 需求 `1..4`、分片 `4`、探索 `1..4`；Docker `7200s` / K8s `1800s` |
| **4.11 评估与支撑** | 4 层覆盖率、质量门禁、测试报告、Webhook、变异基线 | 同步（Webhook 触发 `test_execution`） | `GET .../coverage`、`GET .../cockpit`、`POST .../release-check`、`POST .../reports/generate`、`POST /webhooks/trigger` | 纯确定性（`models/test` 直连 LLM） | 无 | 无 | 同步计算；Webhook 异步派发 `test_execution` |

> 注：非 `full_auto` 任务的默认沙箱超时 `AQA_SANDBOX_TIMEOUT_S=1800s`（`src/aqa/sandbox_driver/base.py:44`）。所有 SDK Agent 均无独立 wall-clock 总超时，依赖 `max_turns` 与外层沙箱超时兜底。

### 2.2 全局端到端测试闭环流程图

```mermaid
flowchart LR
    IN["需求文档 / 原型图\n知识库 / 历史用例\n多仓源码 / 只读库"] --> ING["4.1 解析与上下文中心\nparser / legacy_cases\n.aqa-context/ 物化"]
    ING --> RUL["4.2 规则提炼\nrule_extraction\n业务规则 + 多端契约"]
    ING --> DES["4.3 用例设计\ncase_design\n主设计 + Critic + 补漏"]
    ING --> IMP["4.4 历史用例导入\ncase_import\n单分片 / 极速分片"]
    RUL --> DES
    DES --> REV["4.5 用例评审\ncase_review\n修订 / 淘汰 / 补漏"]
    IMP --> REV
    REV -->|"人工审批锁定\nlocked_hash + P0/P1 入回归池"| SCR["4.6 脚本生成\nscript_generation\nAST + 三态/双跑门禁"]
    SCR --> EXE["4.7 测试执行与自愈\ntest_execution\npytest + 复现 + 4 分类归因"]
    EXE -->|"跨账号只读差分"| SEC["安全越权回放\ndiff_replay.py"]
    EXE -->|"失败/自愈脚本"| DEF["4.8 缺陷治理与复测\n3-in-1 去重\nreproduce / verify-fix"]
    DEF -->|"verify-fix 重跑"| EXE
    ING --> EXP["4.9 AI 自主探索\nexploration\n5 人设 + UI 感知 + 哨兵"]
    EXP -->|"report_finding / 哨兵兜底"| DEF
    EXP -->|"propose_test_case"| REV
    SEC --> DEF
    EXE --> QG["4.11 覆盖率 / 门禁 / 报告\n4 层覆盖率 + 4 态裁决\nHTML / MD / DOCX"]
    DEF --> QG
    DEF -.->|"缺陷模式升级"| RUL
    AUTO["4.10 Autopilot\nfull_auto 一键编排"] -.->|"单容器驱动 Stage 1-7"| IN
```

---

## 3. 智能体运行时底座、工具与三道硬守卫

### 3.1 `ClaudeSDKClient` 底座与核心超参

- **SDK 调用模式**（`src/aqa/agent/runner.py:49-89, 521-740`）：基于 `claude-agent-sdk>=0.1.0`（`pyproject.toml:10`，仓库 `.venv` 实装 `0.2.190`），使用有状态会话 `async with ClaudeSDKClient(options) as client:` → `client.query(task.prompt)` → `client.receive_response()`（而非无状态 `query()`）。每条消息实时追加至 `<session_dir>/transcript.jsonl`，结束写入 `summary.json`。
- **核心 `ClaudeAgentOptions`**（`runner.py:521-544`）：
  - `system_prompt`：`{"type": "preset", "preset": "claude_code", "append": task.system_append}`（在 Claude Code 预设后追加）。
  - `permission_mode="bypassPermissions"`（跳过交互弹窗，实际权限由 `PreToolUse` Hook 与容器沙箱保障）。
  - `mcp_servers={"aqa": create_sdk_mcp_server(...)}`：进程内 MCP Server，运行在平台 Python 进程（非 CLI 子进程），工具名前缀 `mcp__aqa__`。
  - `setting_sources=["project"]` + `skills=task.skills`：仅读取工作区 `CLAUDE.md` 与 `.claude/skills/`，不读宿主机/用户级配置。
- **会话目录与读写边界**（`src/aqa/store.py:38-68`、`runner.py:441-504`）：
  - 根目录 `<workspace_root>/<project_id>/sessions/<task_id>/`（含 `work/`、`.claude-config/home/`、`cli-stderr.log`、`transcript.jsonl`、`summary.json`）。
  - 启动顺序：`_prepare_workdir` 拷贝 `skills/<name>` 到 `work/.claude/skills/<name>` → `prepare_workdir_hook` 物化 `.aqa-context/` → 合并 `extra_read_roots` → 写入 `render_claude_md` 生成的 `work/CLAUDE.md`。
  - `read_roots` = 项目代码仓 + `extra_read_roots` + `manifest.extra_read_roots`；`write_roots` = 仅 `work/`（全部 16 处调用均未传 `extra_write_roots`）。
- **子智能体与会话锁**：
  - `ALL_BUILTIN_TOOLS` 开放内置 `Task` 工具，未传自定义 `agents` 字典，Python 层未限制 `Task` 数量、并发或嵌套深度；子智能体天然继承 5 档模型锁定与 `PreToolUse` Hook（`runner.py:6, 428-430`）。
  - `actor_session_lock(project_id, actor_alias)`（`src/aqa/runtime/db.py:24-41`）：进程内可重入 `threading.RLock`，按账号串行化登录与操作，防 SSO 并发互踢。
- **`RuntimeSettings` 默认运行参数**（`src/aqa/config.py:250-266`，前缀 `AQA_`）：
  - 轮数上限：`rule_extraction=240`、`case_design=260`、`case_review=200`、`script_generation=220`、`failure_triage=180`、`exploration=320`（实际 `max(320, max_steps * 3)`）。
  - 验证参数：`script_idempotency_runs=2`（连续双跑幂等）、`repro_times=2`（追加隔离复现次数，总计 `1 + repro_times`）、`script_max_rounds=8`（**保留声明，当前 `src/` 无调用方**）。
  - 关键超时：`run_agent` 无独立超时；Bash `120s`（硬编码 `runner.py:359`）；Proxy 上游 `600s`（`AQA_PROXY_UPSTREAM_TIMEOUT_MS`）；`run_pytest` `900s`；`inspect_image` `90s`；`ai_login` `35s`；`models/test` `25s`；`probe_api` `20s`；`probe_ui_page` 跳转 `15s` / `networkidle` `4s`；`git_inspect` `15s`；`ReadonlyDB` 连接 `10s` / 读取 `30s`。

### 3.2 沙箱派发与 `aqa worker-exec`

控制面 13 个同步 `def` 路由写入 `AgentTaskRow(status="running")` 后，通过 `BackgroundTasks` 调用 `asyncio.run(dispatch_task(task.id))`（`src/aqa/sandbox_driver/dispatcher.py:77-110`）。`_build_launch_spec`（`dispatcher.py:46-74`）收集 `repo_paths`、`proxy_url` 与 `secret_env`（`AQA_TASK_TOKEN_SECRET`、`AQA_SECRET_KEY`、`*_DSN` 及 `default_auth.options` 中 `*_env` 指向的变量），写入 `execution_mode` 与 `container_ref` 后启动一次性容器执行 `aqa worker-exec --task-id <id>`，容器内调用 `execute_task_in_process`（`dispatcher.py:133-197`）分发到 8 个工作流。

| 维度 | `DockerSandboxDriver`（`docker_driver.py`） | `KubernetesSandboxDriver`（`k8s_driver.py`） |
| --- | --- | --- |
| **调用与镜像** | 本机 `docker` CLI；默认镜像 `aqa-v2-sandbox:latest` | 直接 `httpx` 调 K8s REST API；默认命名空间 `aqa-sandbox` |
| **安全加固** | `--rm`、`--user 10000:10000`、`--read-only`、`--cap-drop=ALL`、`no-new-privileges` | `automountServiceAccountToken: false`、`runAsNonRoot`、`10000:10000`、`seccompProfile: RuntimeDefault`、只读根、`drop: [ALL]` |
| **资源配额** | `--memory 2g`、`--cpus 2`、`--shm-size 1g` | `req 250m/512Mi`、`lim 2/2Gi`、临时存储 `2Gi`、`/dev/shm` `emptyDir(1Gi)` |
| **卷挂载** | `config/skills/src(可选)/repo_paths` 均为 `:ro`；`workspace/storage` 为 `:rw`；`/tmp` tmpfs `1g` | `ConfigMap` → `config:ro`；可选 PVC → `storage`；`workspace` 为 `emptyDir(2Gi)`；**不挂 `skills/`、`src/`、`repo_paths`** |
| **密钥与时区** | `docker run -e` 传入；自动将回环改写为 `host.docker.internal`；`TZ=Asia/Shanghai` | 临时 Opaque Secret `<job>-env`（`finally` 删除）；不改写回环；`TZ=UTC` |
| **超时与取消** | `1800s`；**`full_auto` 提升至 `max(timeout_s, 7200s)`**；超时/取消执行 `docker rm -f` | `activeDeadlineSeconds=1800s`（**无 `full_auto` 提升**），`backoffLimit: 0`，`TTL=120s`；删除 Job + Secret |
| **事件转发** | 异步逐行读 `stdout`（合并 `stderr`）解析 `@@AQA_EVENT@@` | 每 `1.5s` 轮询全量 `pods/{pod}/log` 按 `seen_lines` 切片解析 |

- **沙箱镜像基线**（`sandbox/Dockerfile:7-65`）：`python:3.12-slim-bookworm`，安装 `bash`/`git`/`ripgrep`/`fonts-wqy-zenhei`/`playwright chromium`（`/opt/playwright-browsers`），**卸载 `curl` 与 `wget`**，非 root 用户 `runtime`（`10000:10000`），`ENTRYPOINT ["aqa"]`。

### 3.3 环境变量白名单与 `provider-proxy` 模型路由

- **CLI 环境隔离**（`src/aqa/agent/runner.py:45, 336-362`）：仅保留 `AGENT_ENV_ALLOWLIST`（`PATH`、`LANG`、`LC_ALL`、`TZ`、`TERM`、`NODE_EXTRA_CA_CERTS`、`SSL_CERT_FILE`、`TMPDIR`），其余父进程键全部显式覆写为 `""`（清空 `AQA_SECRET_KEY`、`*_DSN` 等）。注入 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY`（均为短效任务 token）、禁用遥测与自动更新标志，并把 **5 档模型变量**（`ANTHROPIC_MODEL`、`SMALL_FAST`、`DEFAULT_HAIKU/SONNET/OPUS`）全部锁死为同一解析别名，防止后台或子智能体私自切模型。
- **模型路由解析**（`src/aqa/config.py:192-232`）：`ModelsConfig.model_for(workflow, override)` 按 **5 级优先级**解析：
  `显式 override` ＞ `routes[wf]` ＞ `_ROUTE_FALLBACKS[wf]` ＞ `routes["default"]` ＞ `models` 首个键。

| Route Key | `models.example.yaml` 默认值 | `_ROUTE_FALLBACKS` 回退链 | 主要调用方 / 解析方式 |
| --- | --- | --- | --- |
| `default` | `glm-5.2` | — | 全局兜底（`model_for`） |
| `rule_extraction` | `glm-5.2` | `("case_design",)` | `rules.py:110`（`model_for`） |
| `case_design` | `glm-5.2` | 无 | `design.py:100`（`model_for`） |
| `case_review` | `glm-5.2` | `("case_design",)` | `review.py:519`、`design.py:367`、`case_import.py:1110`、`kb_sharding.py:1965` |
| `script_generation` | `glm-5.2` | 无 | `scripting.py:71`（`model_for`） |
| `failure_triage` | `glm-5.2` | 无 | `execution.py:826`（`model_for`） |
| `exploration` | `glm-5.2` | `("case_design",)` | `exploration.py:648`（`model_for`） |
| `ai_login` | `deepseek-v4-flash` | `("failure_triage",)` | `runtime/auth.py:381`（无 override） |
| `vision` | `qwen3.8-flash` | 无（不走 `model_for`） | `resolve_vision_route`（`common.py:305-344`）：`inspect_image` 允许回退首个 `supports_vision=true`；文档导入**不回退** |
| `case_import` / `full_auto`（未在 yaml 列出） | 走回退 | `("case_design",)` | `case_import.py:395` / `autopilot.py:2092` |

- **`services/provider-proxy` 机制**（默认 `:8790`）：
  - **任务令牌**：Python `sign_task_token`（`src/aqa/secrets.py:76-87`）与 TS `verifyTaskToken` 共用 `AQA_TASK_TOKEN_SECRET`（≥32 字符），签发 `aqa1.<b64url(payload)>.<b64url(HMAC_SHA256)>`（含 `tid/prj/wf/exp/mdl?`，默认 TTL `4h`）。`NODE_ENV=production` 禁止 `allow_unauthenticated=true` 及回退 `models.example.yaml`。
  - **协议转换与适配**：暴露 `/health`、`/v1/models`、`/v1/messages`、`/v1/messages/count_tokens`、`/v1/chat/completions`。请求 `model` 为空或以 `claude` 开头时自动回退至 token 的 `mdl`。`openai_chat` 模式执行 Anthropic ⇄ OpenAI 请求/SSE 实时翻译；`anthropic_messages` 模式原样透传。支持苍穹网关 `csid` 动态签名与 `data_return_headers` Base64 编码；`enable_thinking` 注入 `chat_template_kwargs`；`supports_vision=false` 时自动将 `tool_result` 内图片替换为引导调用 `mcp__aqa__inspect_image` 的占位文本。
  - **在线编辑与热重载**：`GET/PUT /api/v1/models`、`POST /api/v1/models/test`（`cockpit_evolution.py:786-912`）支持 AES-256-GCM 加密写盘 `config/models.yaml` 并清理 `load_models` 缓存；Proxy 每次请求对比文件 `mtimeMs` 自动热重载，并记账至 `.aqa/usage/usage.jsonl`。

### 3.4 工具体系分类统计（内置 + 自定义 MCP）

- **Claude Code 内置工具**：
  - **启用 7 个**（`ALL_BUILTIN_TOOLS`，`src/aqa/workflows/runtime_bridge.py:52`）：`Read`、`Grep`、`Glob`、`Bash`、`Write`、`Edit`、`Task`（特例：`case_import` 多分片极速模式置空 `[]`）。
  - **按需自动注入 1 个**：`Skill`（`task.skills` 非空时 SDK 自动追加 `Skill(<name>)`）。
  - **硬禁用 5 个**（`DISABLED_TOOLS`，`runner.py:46, 531`）：`WebFetch`、`WebSearch`、`NotebookEdit`、`KillShell`、`BashOutput`。
- **自定义 MCP 工具统计（`mcp__aqa__*`）**：全仓 `src/` 共计 **48 处 `@tool` 装饰器定义**，对应 **41 个去重工具名**（12 个全员通用 + 29 个去重工作流专属名 / 36 处定义）：
  - **全员通用 `unified_context_tools`（12 个，`src/aqa/agent/tools.py:129-1000`）**：
    - 资产与库表查询：`list_accounts`（无凭证）、`list_databases`（无 DSN）、`describe_db_schema`（优先读 `.aqa-context/db/`，30K 截断）、`query_readonly_db`（只读上限 100 行，脱敏）、`git_inspect`（`status/log/diff/show/blame`，`15s`）、`search_project_assets`（检索 `.aqa-context/`）。
    - 探测与视觉：`probe_api`（白名单 + 托管登录 + 托管账号守卫 + 脱敏）、`probe_ui_page`（无头 Playwright 渲染 + DOM/ARIA/哨兵 + 截图与 SoM 图）、`inspect_image`（1~4 张图，`vision` 路由，`90s`）。
    - 证据、安全与冲突上报：`dissect_playwright_trace`（纯 Python 解剖 `.zip`）、`scan_cross_actor_auth`（只读跨账号差分越权回放）、`report_spec_conflict`（直报需求-源码冲突，写 `pending_confirm` 缺陷）。
  - **工作流专属 MCP 工具（36 处定义 / 29 个去重名）**：

| 所属模块 | 工具名（均带 `mcp__aqa__` 前缀） | 定义数 / 关键约束 |
| --- | --- | --- |
| 规则提炼（`rules.py`、`kb_sharding.py`） | `save_business_rules`、`create_business_rule`、`save_surface_contracts` | 6 处定义（两文件各 3；规则补漏不挂 `save_surface_contracts`） |
| 用例设计/导入（`design.py`、`kb_sharding.py`、`case_import.py`） | `save_test_cases` | 3 处定义（单批上限分别为 `15` / `30` / `30`） |
| 用例评审（`review.py`） | `submit_review` | 1 处定义（4 处复用：独立评审 + 3 处内嵌 Critic） |
| 脚本生成（`scripting.py`） | `run_tests`、`save_verified_script` | 2 处定义（AST + 三态门禁） |
| 失败诊断（`execution.py`） | `run_tests`、`submit_diagnosis` | 2 处定义（AST + `compare_for_heal` + 双跑幂等） |
| 自主探索（`exploration.py`） | 感知/导航 6（`browser_snapshot`/`goto`/`back`/`scroll`/`network_log`/`check_responsive_layout`）、交互 8（`click`/`click_xy`/`fill`/`select`/`hover`/`press`/`upload`/`handle_dialog`）、批量 1（`browser_run_steps`）、身份/多标签 4（`switch_actor`/`open_second_tab`/`switch_tab`/`close_tab`）、实证沉淀 3（`run_tests`/`report_finding`/`propose_test_case`） | 22 处定义（其中 `run_tests` 与上文同名） |

### 3.5 三道硬守卫与运行时辅助护栏

1. **守卫一：工具权限与路径/命令 Hook**（`src/aqa/guard/hooks.py`，挂载于 `PreToolUse` `matcher=None`）：
   - **6 条受保护路径正则**（`hooks.py:23-30`）：`.env*`、`.ssh/.aws/.gnupg/.kube/.docker/.claude/.codex`、私钥证书后缀（`.pem/.key/.p12` 等）、`id_(rsa|ed25519|ecdsa)`、`^/(proc|sys|dev|run|etc)`、`config/(models.ya?ml|projects)`。
   - **文件类工具边界**：消解软链后，`WRITE_TOOLS` 仅限 `write_roots`（`work/`），`READ_TOOLS` 仅限 `read_roots + write_roots`。
   - **11 条 Bash 禁用正则**（`hooks.py:32-44`）：禁提权/容器（`sudo/kubectl/docker`）、主动联网（`curl/wget/ssh/nc`）、环境探测（`printenv/env/set/export` 与敏感变量名）、直接跑 `pytest`、DB 客户端、装包（`pip/uv/npm install`）、`playwright install/codegen`、修改类 `git`、危险 `rm -rf`、`/proc/` 与 `/etc/passwd|shadow`。
   - **Bash 词法级写保护**（`hooks.py:75-504`）：自实现 `_lex_shell` 追踪引号/重定向/跨段 `cd`；拦截 29 个修改类 `git` 子命令及 `git branch` 写参数；提取 14 类修改命令（`tee/rm/rmdir/touch/mkdir/truncate/mv/cp/ln/chmod/chown/sed -i/perl -i/dd`）目标路径；对 `/` 或 `~` 开头 token 校验读写边界。
2. **守卫二：SQL 只读守卫**（`src/aqa/guard/sql.py:15-108` + `src/aqa/runtime/db.py:57-125`）：
   - 经 `ReadonlyDB.query` 强制触发：禁引号外多语句分号；须以 `SELECT/WITH/SHOW/DESCRIBE/DESC/EXPLAIN/(` 开头；拦截 16 类危险函数/子句（`sleep`/`benchmark`/`load_file`/`outfile`/`pg_sleep` 等）；兼容 MySQL `%s`/`%(name)s` 占位符后用 `sqlglot` AST 强制单语句、根节点为查询/集合/子查询、拒绝 22 类写/DDL/管理节点；自动补齐 `LIMIT`（默认 200，`query_readonly_db` 为 100）。
   - 纵深防御：MySQL 下发 `SET SESSION TRANSACTION READ ONLY`；单测 SQLite 以 `mode=ro` 打开并设 `PRAGMA query_only = ON`。
3. **守卫三：断言防篡改与运行期核验守卫**（`src/aqa/guard/assertions.py:24-495`）：
   - 白名单：20 个 `CHECK_OPS`（`== != < <= > >= in not_in contains not_contains matches is_true is_false is_none is_not_none len== len>= len<= subset_of disjoint_from`）与 9 个 `UI_STATES`（`visible hidden text contains_text count enabled disabled value url_contains`）。
   - `analyze_script`（静态 AST）：校验存在 `test*` 函数；禁 `skip/xfail/skipif`；禁未重新 `raise` 的 `try/except` 包裹 `check`/`check_ui`；预期 ID 须为字面量且覆盖 `tp.expectations` 全部条目；反常量 `actual` 与反永真断言；校验 `key_values` 锚点（含 `db.query/scalar` 动态对账豁免）；当 `key_values` 含 `4xx/500` 且不含 `200` 时，禁 `in` 容器混入 `200`。
   - `compare_for_heal`：自愈前后每条 `expectation_id` 的 `(op, normalized_expected)` 集合必须完全一致。
   - `verify_runtime_execution`：要求 `outcomes` 非空、`exit_code` 为 `0` 或 `None`、全 `passed`、每条预期至少命中 1 次且 `passed=True` 无失败（防空循环 0 执行假通过）、所有 `cleanup_results` 均 `ok=True`。
   - 4 处触发点：`scripting.py`（`run_tests` + `save_verified_script`）、`execution.py`（`run_tests` + `submit_diagnosis`）、`exploration.py`（`propose_test_case` 附带脚本）、`test_cases.py:1321`（人工 `PUT .../script`，失败返 422）。
- **运行时辅助护栏**：`check_managed_account_mutation`（`src/aqa/runtime/auth.py:124-337`，防改密/重置/注销托管账号，`AQA_ALLOW_MANAGED_CRED_MUTATION=1` 可豁免）；`is_host_allowed`（`src/aqa/common.py:74-106`，出口主机白名单，支持 `localhost`/`127.0.0.1` 互认与子域后缀匹配）。

### 3.6 `EventBus`、SSE 事件回传与遥测聚合

- **三路广播**（`src/aqa/workflows/runtime_bridge.py:147-197`）：`emit_task_event` 同时写入 ① 内存 `EventBus`（`asyncio.Queue(maxsize=200)`，满时静默丢弃）、② 当 `AQA_WORKER_STDOUT_EVENTS=="1"` 且未在 `_SUPPRESSED_STDOUT_TASK_IDS` 中时输出 `@@AQA_EVENT@@<json>` 到 stdout（`autopilot` 用抑制集合防子任务 `done` 提前关闭前端 SSE）、③ MySQL `agent_tasks.events` JSON 列（仅保留最近 **500** 条）。
- **SSE 端点**：`GET /api/v1/events/tasks/{task_id}`（`cockpit_evolution.py:1296-1332`）先短事务回放历史快照（已终态直接补发 `done`），否则订阅 `event_bus` 流式推送（`ping=20s`）。
- **7 类运行事件**（`runner.py:509-731`）：`agent_init`、`llm_thinking`、`tool_call`、`tool_result`、`llm_text`、`guard_denied`、`agent_summary`（字段经 `_compact_value` 裁剪）。
- **遥测聚合**（`_build_agent_telemetry`，`runtime_bridge.py:209-292`）：累加多轮/多子任务 `total_turns`、`duration_ms`、`duration_api_ms`、`total_cost_usd`、4 类 Token（`input/output/cache_read/cache_creation`）、`tool_calls`、`guard_denials_count` 与 `sub_agents` 明细。

---

## 4. 分模块功能文档与执行流程

### 4.1 上下文中心与文档/历史用例解析

**1. 功能定位与触发入口**
- 统一将项目多仓源码、语义图谱、Git 快照、只读库画像与无截断业务资产物化至 `<workdir>/.aqa-context/`，并提供多格式需求文档/原型图与历史用例解析（均无 `agent_tasks.workflow`）。
- 同步 API：
  - 上下文：`GET /api/v1/projects/{pid}/context-status`（`projects.py:338`）、`POST /api/v1/projects/{pid}/context-refresh`（`projects.py:349`，固定 `force_refresh=True`）。
  - 需求与附件（`requirements.py`，前缀 `/projects/{pid}/versions/{vid}/requirements`）：`GET/POST ""`、`POST /import`、`GET/PUT/DELETE /{req_id}`、`POST /{req_id}/files`、`POST /{req_id}/files/{fid}/reparse`、`GET .../download`。
  - 知识库导入：`POST /api/v1/projects/{pid}/knowledge/import-files`（`rules_knowledge.py:169`）。
  - 历史用例预览：`POST /api/v1/projects/{pid}/versions/{vid}/test-cases/import-preview`（`test_cases.py:507`）。

**2. 端到端执行流程**
- **上下文 15 步物化**（`ProjectContextHub.materialize_task_context`，`src/aqa/context/hub.py:1261-1832`）：先短事务快照（剥离账号凭证与 DB DSN）→ 写 `project.json` → 挂 `repos/<slug>` 软链与 `git/<slug>/` 快照 → 生成 `code_map/` → 生成 `db/<db>/` → 写 `rules/`、`contracts/`、`knowledge/`（含 `NNN_<slug>.md` 与图片软链）、`requirements/`（含 `CURRENT_REQUIREMENT.md`）、`assets/`（用例、近期最多 40 份 `passed` 参考脚本、缺陷、缺陷模式、检查清单）→ 拷贝 `evidence/` → 写 `extra_files` → 生成 `code_map/coverage_ledger.{json,md}`（4 层接口账本 + 最多 4 条 `synthesize_stateful_flows` 长链路蓝图）→ 写 `INDEX.md` 与 `MANIFEST.json`。
- **三大采集器与缓存**：
  - `code_map_collector.py`：全仓扫描 Python/Java/Kotlin/Go/Node 后端与 Vue/React/Angular 前端（单文件上限 `2MB`）+ 在线 OpenAPI 探测（`/openapi.json`、`/v3/api-docs`、`/swagger.json`，`4s`）+ 4 类静态风险线索（上限 300）。按 `<repo>_<head_sha>[_dirty_<fp[:8]>]` 或 `<repo>_nogit_<sha256[:12]>` 缓存（无 TTL）；OpenAPI 与风险线索每次重跑。
  - `db_schema_collector.py`：仅支持 MySQL 与单测 SQLite；采集 DDL、主外键、每表最多 10 行脱敏样例、状态枚举分布、字典小表（`≤1000` 行）、`account_data_map`（IDOR 靶标）与 `[AQA-TEST]` 脏数据报告（深度扫描前 500 表）。缓存 TTL 默认 `1800s`（`AQA_DB_SCHEMA_CACHE_TTL_S`）。
  - `git_collector.py`：采集分支/HEAD、近 40 次提交、近 100 次热点 Top 50 与 `recent_diff.patch`（上限 `512KB`），**无缓存**，超时 `15s`。
- **多格式文档解析**（`src/aqa/ingest/parser.py`）：支持 14 种后缀（`.md/.markdown/.txt/.doc/.docx/.xlsx/.csv/.pdf/.html/.htm/.png/.jpg/.jpeg/.webp`）。`.doc` 优先调 LibreOffice（`60s`）转 `.docx`；`.xlsx`/`.csv` 上限 500 行；`.docx`/`.doc`/`.pdf` 内嵌图按 SHA-256 去重存至 `<stem>_assets/`，仅宽高 `≥80px` 的前 **8** 张调用 `_parse_image`；`synthesize_requirement_summary` 纯确定性提取标题与前 15 条列表项（**不调 LLM**）。
- **历史用例解析**（`src/aqa/ingest/legacy_cases.py`）：支持 9 种后缀（`.xlsx/.csv/.json/.xmind/.md/.markdown/.txt/.docx/.doc`，不含 PDF/图片）；Excel 每 sheet 上限 5000 行；支持 CodeArts `Depth` 层级、禅道/TestRail 续行拼接、XMind（`content.json`/`defusedxml`）、Word/Markdown 表格；**绝不调用识图模型**。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- 仅 `parser.py` `_parse_image`（`L484-545`）为单轮无工具直连 `/v1/messages` 调用：route `routes.vision`（`allow_fallback_to_supported=False`，不回退），`max_tokens=2048`，超时 `60s`，串行无重试。其余全部为纯确定性代码。

**4. 启用技能与提示词索引**
- 启用技能：**无**。
- 提示词：`_parse_image` 内联视觉提取提示（`src/aqa/ingest/parser.py:507-510`），详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 5.3 节。

**5. 落库与产物**
- 落库：`KnowledgeDocRow`、`RequirementRow`、`RequirementFileRow`。
- 磁盘：`workspace/context_cache/<pid>/`（`code_map/<key>/`、`_latest/`、`_latest_meta.json`、`db/<db>/`）、`<workdir>/.aqa-context/`、`storage/<pid>/<vid>/requirements/`、`storage/<pid>/imported_cases/<batch_id>/`。

---

### 4.2 规则提炼（`rule_extraction`）

**1. 功能定位与触发入口**
- 扫描本地代码库摘要，结合知识库、代码语义图谱、只读库画像与已有规则，提炼/增量更新业务规则与多端交互契约（`src/aqa/workflows/rules.py:50`）。
- 异步触发：`POST /api/v1/projects/{pid}/knowledge/cold-start`（`rules_knowledge.py:200`，入参 `knowledge_doc_ids`、`scan_repos=True`、`model`）→ `workflow="rule_extraction"`。
- 同步 CRUD：`GET/POST/PUT/DELETE /projects/{pid}/rules[/{rid}]`、`GET/POST/PUT/DELETE /projects/{pid}/knowledge[/{did}]`。人工 `PUT /rules/{rid}` 变更 `content`/`status` 时会将关联 `approved` 用例标为 `rule_changed`（`rules_knowledge.py:98-110`）。

**2. 端到端执行流程**
1. 若 `scan_repos=True`，调用 `scan_local_repo_summary`（上限 5000 文件）按 `(project_id, "code_scan", source_file)` 幂等 upsert `KnowledgeDocRow`。
2. 对知识库文档按 `updated_at.desc()` 编号对齐 `.aqa-context/knowledge/`；确定 `docs_scope`（显式 ID ∪ 扫描文档，否则全量）。
3. **无密钥降级**（`rules.py:109`）：若 `task_token_secret` 为空，跳过 AI 提炼直接 `completed`。
4. **分片路由**：当 `len(docs_scope) >= 12` 时委托 `kb_sharding._run_kb_sharded_rule_extraction`（按每片目标 10 份、`≥48` 份至少 6 片、上限 10 片，按 `category` 轮询打散；`Semaphore(4)` 并发提炼 + 最多 2 轮 `anchor_mode="doc_required"` 自动补漏，单轮无增长提前退出）。
5. **单分片落库**：通过 `save_business_rules`（单分片无 `maxItems` 上限；分片版 `30`）/ `create_business_rule` 校验非空 `trace`（任一失败打回整批），按 `code` 或 `(module.lower(), title.lower())` 去重 upsert（单分片直接覆盖 `trace`，分片版做并集合并；**不触发**关联用例 `rule_changed`）；`save_surface_contracts` 按 `name` 或 `(source_surface, target_surface)` 去重 upsert。
6. 终态：`completed` 或（`max_turns` 且产出 ≥1 条规则/契约）记 `completed`，否则 `failed`。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- 单分片：`业务规则与契约提炼智能体`（`rules.py:345`），route `rule_extraction`（回退 `case_design`），`ALL_BUILTIN_TOOLS` + 12 通用 MCP + 3 专属工具，`max_turns=240`，并发 `1`。
- KB 分片：`业务规则分片{i}/{N}`（`max_turns=clamp(cfg,40,90)`）与 `规则补漏·R{r}·批次{b}`（`clamp(cfg,20,60)`，**无** `save_surface_contracts`），并发 `Semaphore(4)`，无重试。

**4. 启用技能与提示词索引**
- 启用技能：**无**（`skills=[]`）。
- 提示词：`rules.py:323-355`、`kb_sharding.py:516-542, 705-728`（追加 `FULLSTACK_QA_PHILOSOPHY`），详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 5.4 节。

**5. 落库与产物**
- 落库：`KnowledgeDocRow`（`code_scan`）、`BusinessRuleRow`（`BR-NNNN`，7 类 `category`）、`SurfaceContractRow`、`DefectRow`（`spec_conflict`）。任务结果含 `rules_created/updated`、`contracts_saved`、`coverage`、`sharding`、`agent_telemetry`。

---

### 4.3 用例设计（`case_design`）

**1. 功能定位与触发入口**
- 面向指定需求或项目自主全量，执行「阶段一主设计 + 阶段二内嵌红蓝对抗 Critic + 覆盖率补漏」闭环，生成 `in_review` 状态五维测试用例（`src/aqa/workflows/design.py:56`）。
- 异步触发（均 → `workflow="case_design"`）：
  - 版本用例生成：`POST /api/v1/projects/{pid}/versions/{vid}/test-cases/generate`（`test_cases.py:439`，`assert_writable_version`，`dispatcher.py:164` 默认 `enable_kb_sharding=True`）。
  - **基线核心回归用例生成**：`POST /api/v1/projects/{pid}/baseline-regression/generate`（`test_cases.py:1104`，校验存在基线版本，目标 `version_id` 须为非基线可写子版本，未传则取最新 `active` 子版本；拼接内置 P0 `regression_prompt` 且 `target=0`；无 `requirement_id` 且知识库 `≥12` 份时同样触发 KB 分片）。
- 关联同步路由（`test_cases.py`）：`GET/POST/PUT/DELETE .../test-cases`（编辑 `approved` 自动 `version+=1`、回退 `in_review`、清 `locked_hash`）；`POST .../approve`（写 `locked_hash`，**仅 `P0/P1` 自动置 `in_regression=True`**）；`GET /baseline-regression`、`PATCH /baseline-regression/{cid}`（**仅 `approved` 且 `P0` 可手动加入跨子版本 `baseline_regression`**）；`POST .../export`（xlsx）。

**2. 端到端执行流程**
- **路由判定**（`design.py:107-132`）：`enable_kb_sharding and not requirement_id and len(docs_catalog) >= 12` 时走 **KB 分片模式**；否则走 **单分片模式**。
- **单分片模式**：
  1. 阶段一主设计：`save_test_cases`（`maxItems=15`）校验 `trace`（任一失败打回整批），生成 `TP-<project_code>` 序列号、归一化预期 ID 为 `E1..En`、推导默认 `kinds` 与 `regression_kind`（**不做自动标题/内容去重**）。
  2. 阶段二内嵌 Critic（`created_ids > 0` 触发）：写 `review_input.json` 复用 `review._make_submit_review_tool(auto_fix=True, allow_missing_instantiation=True)`（未传 `allowed_case_ids`）直接修订/淘汰/补漏。
  3. 终态：**仅取决于阶段一**（阶段二失败不导致主任务 `failed`）。
- **KB 分片模式**（`src/aqa/workflows/kb_sharding.py:1723-2388`）：
  1. 预加载当前版本非 `rejected/deprecated` 用例的标题归一化键（去空白与标点）与内容 SHA-1 键（`module|steps|check:text:key_values`）。
  2. 阶段一并发分片设计（`Semaphore(4)`，`save_test_cases` `maxItems=30`，`anchor_mode="doc"` 强校验至少引用本片 1 份文档）。**去重合并**：命中**本次任务新生成**用例则合并追加 `doc_refs` 与 `rule_ids`（`merged`）；命中**库内已有**用例则直接跳过（`skipped`，不合并）。
  3. 阶段二逐分片 Critic（`Semaphore(4)` + `asyncio.Lock` 保护 `submit_review` 落库）。
  4. 阶段三最多 2 轮自动补漏（未覆盖文档 10 份/批与未覆盖规则 15 条/批 zip 配对，`Semaphore(4)`，`anchor_mode="doc_or_rule"`，单轮无增长提前退出）。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- 单分片：`多维度测试设计智能体`（`case_design`，`260` 轮）→ `红蓝对抗评审与补漏智能体`（`case_review`，`200` 轮），均挂载 `ALL_BUILTIN_TOOLS` + 12 通用 MCP + 各自提交工具，串行。
- KB 分片：`知识库分片{i}/{N}`（`clamp(cfg,40,90)`）、`红蓝对抗评审·分片{i}/{N}`（`clamp(cfg,30,80)`）、`覆盖率补漏·R{r}·批次{b}`（`clamp(cfg,20,60)`），并发均为 `Semaphore(4)`。存在活跃 Web/H5 端时注入 `_build_web_ui_e2e_design_mandate`（45%–50%+ UI E2E 配比）。

**4. 启用技能与提示词索引**
- 启用技能：设计/补漏 `["test-design"]`；Critic `["case-review"]`。
- 提示词：`design.py:252-305, 407-430`、`kb_sharding.py:1680-1708, 1846-1879, 2234-2265`、`test_cases.py:1146-1154`（`regression_prompt`）、`CASE_REVIEW_SYSTEM`。注：阶段一**未传** `preferred_attr="CASE_DESIGN_SYSTEM"`。详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 3、5.2、5.4 节。

**5. 落库与产物**
- 落库：`TestCaseRow`（`in_review`）、`TestReviewRow`、`DefectRow`（`spec_conflict`）。结果含 `stage1/supplemented/gap_fill_case_ids`、`critic_review`、`coverage`、`sharding.dedupe`、`agent_telemetry`。

---

### 4.4 历史用例导入增强（`case_import`）

**1. 功能定位与触发入口**
- 将外部历史测试用例转化为平台五维可执行用例，并建立 `source_legacy_codes` / `legacy:<ref>` 血缘溯源与需求关联（`src/aqa/workflows/case_import.py:317`）。
- 两阶段 HTTP API（`test_cases.py`，`require_qa` + 可写版本）：
  1. 同步预览：`POST /api/v1/projects/{pid}/versions/{vid}/test-cases/import-preview`（`L507`），落盘 `raw/`、`parsed_report.json`、`legacy_cases.md`，返回最多 5000 条预览与 `batch_id`。
  2. 异步触发：`POST /api/v1/projects/{pid}/versions/{vid}/test-cases/import-generate`（`L572`）→ `workflow="case_import"`。支持 3 种 `generation_mode`：`strict_1to1`、`transform_and_enhance`（默认）、`expand_from_seeds`；可选 `save_to_knowledge=True` 归档为 `history_case`；可选 `auto_match_requirements=True` 自动匹配/新建需求；`target` 上限 `2500`。

**2. 端到端执行流程：单分片 vs 多分片极速模式**
- 共享 `save_test_cases`（`maxItems=30`，`threading.Lock`）自动注入 `legacy:<sc>` 与 `imported_cases/legacy_cases.md`，并在 `_validate_trace_if_needed` **之前静默剔除**无效 `code_refs`/`db_tables`/`api_endpoints`（防单条笔误打回整批）。
- 切分阈值：`_IMPORT_SHARD_THRESHOLD = 25`（`case_import.py:95-97`）；`>25` 条按需求/模块聚类切分，`_IMPORT_SHARD_SIZE = 10`（容忍上限 `12`，超 12 硬切）。

| 维度 | 多分片极速模式（`> 25` 条，`L708-988`） | 单分片闭环模式（`≤ 25` 条，`L990-1235`） |
| --- | --- | --- |
| **上下文注入** | 先 `warmup_hook` 预热缓存，每片用 `_build_shard_code_digest`（50 组中英词干表）抽取候选前端路由（≤25）、后端接口（≤50）、DB 表（≤40）**直接内嵌**提示词 | 挂载完整 `.aqa-context/` 与 `imported_cases/legacy_cases.{json,md}`，由 Agent 自主查阅 |
| **工具与技能** | 内置 `[]`；MCP 仅 `report_spec_conflict` + `save_test_cases`；`skills=[]` | `ALL_BUILTIN_TOOLS` + 12 通用 MCP + `save_test_cases`/`submit_review`；启用 `test-design` / `case-review` |
| **补漏 / Critic** | **无阶段二 Critic**；有未覆盖用例时在同信号量内触发 **1 轮**定向补漏（`max_turns=4`） | **有阶段二 Critic**；`strict_1to1` 仅在存在遗漏时允许实例化 `missing_scenarios`；仅 `expand_from_seeds` 注入 Web UI 强制块 |
| **终态判定** | `len(all_created_ids) > 0` 即 `completed` | 同 `case_design`（取决于阶段一） |

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- 多分片：`历史用例转化·分片{i}/{N}`（`max_turns=6` 硬编码）与 `历史用例补漏·分片{i}/{N}`（`max_turns=4` 硬编码），route `case_import`（回退 `case_design`），并发 `Semaphore(4)`。
- 单分片：`历史用例 AI 转化设计智能体`（`260` 轮）→ `导入用例转化对抗评审智能体`（`case_review`，`200` 轮），串行。

**4. 启用技能与提示词索引**
- 启用技能：单分片 `["test-design"]` / `["case-review"]`；多分片 **无**（注：`L984` 遥测误报 `["test-design"]`）。
- 提示词：多分片 `_SHARD_SYSTEM_APPEND`（`case_import.py:758-767`，不含 `FULLSTACK_QA_PHILOSOPHY`，要求思考链 ≤15 行）、`s_prompt`/`gap_prompt`；单分片 `CASE_IMPORT_DESIGN_SYSTEM` + `CASE_REVIEW_SYSTEM`。详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 5.4 节。

**5. 落库与产物**
- 落库：`TestCaseRow`（带 `trace.legacy_codes`）、可选 `KnowledgeDocRow(history_case)`、可选新建 `RequirementRow`、`TestReviewRow`。磁盘：`storage/<pid>/imported_cases/<batch_id>/selected_report.json` 等。

---

### 4.5 用例评审（`case_review`）

**1. 功能定位与触发入口**
- 独立 AI 红蓝对抗用例评审工作流，并向 `case_design`、`kb_sharding`、`case_import` 提供可复用的 `submit_review` 工具工厂（`src/aqa/workflows/review.py:54, 407`）。
- 异步触发：`POST /api/v1/projects/{pid}/versions/{vid}/test-cases/review`（`test_cases.py:758`，入参 `requirement_id`、`case_ids`、`checklist_id`、`auto_fix=False`、`model`）→ `workflow="case_review"`。
- 同步路由：`GET .../reviews`（支持基线聚合）、`GET/POST/PUT /projects/{pid}/checklists[/{cid}]`。

**2. 端到端执行流程**
1. 加载检查清单（优先项目默认，仅保留 `enabled != False`）；圈选用例优先级：`case_ids` ＞ `requirement_id` ＞ 待审状态（`in_review/draft/rule_changed`） ＞ 同版本全部非 `deprecated`。损坏用例隔离跳过，空范围直接 `completed`。
2. 写 `review_input.json`，锁定 `allowed_case_ids`（`effective_allowed` 优先 `allowed_case_ids` 否则 `case_ids`）。
3. `submit_review` 落库：
   - 仅当 `auto_fix=True` 时校验非空 `trace`（允许省略，填写必真实，失败打回整次调用）。
   - 写 `TestReviewRow`；无论是否 `auto_fix`，均写入 `tc.review_feedback`。越出 `allowed_set` 计入 `ignored_out_of_scope`。
   - **已锁定保护**（`review.py:229`）：仅当 `auto_fix=True` 且 `tc.status != "approved"` 时，`reject` 置 `rejected`；`revised` 按 16 字段白名单 `_MUTABLE_CASE_FIELDS` 更新（**不改 `status`、不递增 `version`**）。对 `pass` 与成功修订用例记录 `reviewed_hashes`。
   - 漏测实例化：`auto_fix and allow_missing_instantiation` 时将 `missing_scenarios` 写入新 `TestCaseRow(status="in_review")`。
4. 终态：`completed` 或（`max_turns` 且 `review_saved` 非空）记 `completed`。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- `用例评审智能体`（`review.py:594`），route `case_review`（回退 `case_design`），`ALL_BUILTIN_TOOLS` + 12 通用 MCP + `submit_review`，`max_turns=200`，并发 `1`，无重试。

**4. 启用技能与提示词索引**
- 启用技能：`["case-review"]`。
- 提示词：`CASE_REVIEW_SYSTEM`（经 `preferred_attr` 替换 `base_system`）、`review.py:572-592`、`_build_web_ui_e2e_design_mandate`。详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 3、5.4 节。

**5. 落库与产物**
- 落库：`TestReviewRow`、更新 `TestCaseRow`（`review_feedback` 及可选修订）、可选新建补漏 `TestCaseRow`、`DefectRow`（`spec_conflict`）。任务结果含 `reviewed/passed/revised/needs_revision/rejected/supplemented_case_ids`、`reviewed_hashes`、`agent_telemetry`。

---

### 4.6 脚本生成（`script_generation`）

**1. 功能定位与触发入口**
- 将测试用例编写为可重放、双跑幂等、断言防篡改的 pytest 脚本，经 AST + 运行期三态门禁入库（`src/aqa/workflows/scripting.py:57`）。
- 异步触发：`POST /api/v1/projects/{pid}/versions/{vid}/scripts/generate`（`test_cases.py:1291`，基线版本仅接受 `baseline_regression=True`；`kind` 为 `executable` 或 `regression_api`）→ `workflow="script_generation"`。
- 人工编辑：`PUT /api/v1/projects/{pid}/versions/{vid}/test-cases/{cid}/script`（`test_cases.py:1321`，仅跑 `analyze_script`，失败返 422，**不实跑**，存为 `verification_status="unverified"`）。

**2. 端到端执行流程**
1. 按 `asyncio.Semaphore(6)`（`scripting.py:79`）并发处理用例，单条异常隔离为 `skipped_invalid`。
2. 写入 `target_case.json`，脚本命名 `test_{tp.id.lower().replace('-', '_')}.py`。若 `script_kind != "regression_api"` 且 `_is_web_ui_e2e_case` 为真，注入 `_build_web_ui_e2e_script_mandate`（禁纯 `api()` 偷换 UI）。
3. 私有 `run_tests` 在 `actor_session_lock` 下跑隔离 pytest（`script_trial`），按源码哈希缓存 `RunRecord` 并拷贝证据到 `workdir/evidence/<run_id>/`。
4. **三态门禁 `save_verified_script`**（`scripting.py:237-567`，所有分支均先过 `analyze_script` AST 校验）：
   - `passed`：要求连续 `script_idempotency_runs`（默认 2）次通过 `verify_runtime_execution`（第 1 轮可复用同哈希缓存，第 2 轮强制独立重跑），失败清缓存打回。
   - `product_defect`：校验首轮为真实断言失败（非 `passed`/纯 `error`），再追加 `repro_times`（默认 2）次隔离重跑；不同断言 ID/差异类型记 `different_assertion` 不计入 `repro_count`；入库脚本并调用 `_upsert_case_defect` 提单（默认 `P0→critical`、`P1→major`、其余 `minor`）。
   - `unverified`：通过 AST 后直接落库（不实跑，仅限环境不可达）。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- `[idx/N] <code>`（`scripting.py:589`），route `script_generation`（无专属回退），`ALL_BUILTIN_TOOLS` + 12 通用 MCP + `run_tests` + `save_verified_script`，`max_turns=220`，单次 pytest `900s`，并发 `Semaphore(6)`。

**4. 启用技能与提示词索引**
- 启用技能：`["pytest-script"]`。
- 提示词：`scripting.py:574-598`（未传 `preferred_attr="SCRIPT_GENERATION_SYSTEM"`，实际为内联单句 + `FULLSTACK_QA_PHILOSOPHY`）与 `_build_web_ui_e2e_script_mandate`。详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 3、5.2、5.5 节。

**5. 落库与产物**
- 落库：`TestScriptRow`（递增 `version`、`expected_hash`、`script_hash`、`assertions`、`verification_status`）、可选 `DefectRow`。磁盘：`runs/<run_id>/` 试跑证据。

---

### 4.7 测试执行、失败归因与受控自愈（`test_execution`）

**1. 功能定位与触发入口**
- 批量隔离执行 pytest、对账冻结必测清单、失败多次隔离复现、AI 4 分类根因诊断与受控自愈、执行后自动跨账号越权扫描及缺陷复测收口（`src/aqa/workflows/execution.py:79`）。
- 6 处触发入口（均 → `workflow="test_execution"`）：`POST .../versions/{vid}/runs`（`runs_defects.py:207`）、`POST .../baseline-regression/run`（`test_cases.py:1182`）、`POST .../defects/{did}/verify-fix`（`runs_defects.py:723`）、`POST .../defects/{did}/reproduce`（`runs_defects.py:1234`）、`POST /webhooks/trigger`（`cockpit_evolution.py:964`）及 Autopilot 内部调用。
- 关联回归路由：`POST .../regression/inherit`（`test_cases.py:830`）、`PATCH .../test-cases/{cid}/regression`（`L886`）、`POST .../regression/select-by-diff`（`L904`，按 `trace` ＞ `P0` ＞ 端面/关键词三级圈选；基线版本查 `baseline_regression`，子版本查 `in_regression`）。

**2. 端到端执行流程与关键运行时机制**
1. **统一脚本选版与清单对账**：`select_executable_scripts`（`src/aqa/quality_gates.py:257-339`，`regression` 优先 `regression_api`）严禁回退旧版本或预期哈希不匹配脚本；缺失/过期标 `blocked`；无可执行脚本直接 `failed` 并调用 `finalize_defect_verification` 收口。
2. **隔离 pytest 执行**（`src/aqa/execution.py:18-110`）：对涉及 `actor` 排序后依次获取 `actor_session_lock` 防死锁；白名单 `PASS_THROUGH_ENV` 启动 `python -m pytest -p aqa.runtime.plugin ... --browser chromium`（默认 `900s`）。*注：未透传 `AQA_PROXY_URL` 与 `AQA_TASK_TOKEN_SECRET`。*
3. **运行时鉴权与 `ai_auto` 自动登录**（`src/aqa/runtime/auth.py:369-814, 1070-1169`）：默认 `ai_auto`（兼容 `custom_plugin`/`json_login`/`static_token`/`phone_test_mode`/`phone_sms`（支持 AES-ECB）/ 声明式 `ui_login_steps`）。纯 Token 仅设请求头/Storage；否则无头 Chromium 打开登录页，挂载网络监听抓 Token 与租户头，关闭常见弹窗，执行最多 2 轮「`_LOGIN_SNAPSHOT_JS`（最多 60 控件，不含真实值）→ 仅传凭证键名给规划器（无明文外泄）→ 本地解密填充执行」。LLM 走 `ai_login`（`35s`），不可用时自动回退 `_plan_login_heuristic`；API 侧在独立单线程 `ThreadPoolExecutor(1)` 中复用 `_ai_auto_ui_login`。
4. **插件夹具、并发与清理顺序**（`src/aqa/runtime/plugin.py:86-468`、`context.py:78-102`、`race.py:247-389`）：
   - 提供 `aqa`、`api()`（`max_connections=50`）、`page_as()`（H5 `390x844` / Web `1440x900`，自动开 `tracing` 与可选录屏）、`db`（只读）、`race_burst`（`threading.Barrier` 并发 `2..30`）。
   - **回收顺序**：失败时 `makereport` 截全页 PNG 与 DOM（≤500KB）→ `page_as` teardown 采 `frontend_invariants.jsonl`、存 `trace-*.zip` + `artifacts_meta.json`、通过用例剪枝 `.webm` 录屏 → `pytest_runtest_teardown` 无论成败 **LIFO 逆序执行** `RunContext.run_cleanups()` 写 `cleanup.jsonl` → 写回 `outcomes.json`。
5. **结果落库与失败处置**（`workflows/execution.py:228-755`）：按 `(test_case_id, param_key)` 落库，检测 `NOT_COLLECTED` 并调 `check_result_assertions_complete`。
   - **已验证缺陷快通道**（位于 `triage_sem` 外）：`verification_status=="product_defect"` 且干净 `failed` 时跳过重跑与 LLM，写入单条 `repro_count=1` 观察记录。
   - **隔离复现 + AI 4 分类诊断**（`Semaphore(6)`，追加 `repro_times=2` 次重跑）：预用 `trace_dissector.py`（纯 Python 有界 ZIP 解剖：单包 ≤150MB、提取 `pre_failure.jpg`/`at_failure.jpg`、生成 `_compute_triage_hint`）写 `failure_context.json`。`submit_diagnosis` 4 分类：`product_defect`（提缺陷）、`script_issue`（带 `healed_source_code` 时须过 `analyze_script` + `compare_for_heal` + 连续双跑幂等，存新版本 `passed`）、`env_issue`（仅记诊断）、`expectation_outdated`（用例置 `rule_changed`）。
6. **自动越权扫描与复测收口**：扫描 `http.jsonl` 调用 `_auto_record_auth_replay_defects`（`max_endpoints=25`）；基于 `src/aqa/security/diff_replay.py` 的 **5 层防误报引擎**（仅只读方法 → 始终先匿名 + 最多 2 已登录挑战者 → 剥噪点解信封 → 判定 `unauthenticated_access`/`bfla_privilege_escalation`/`bola_idor`（含公开读抑制）/`bopla_sensitive_exposure` → 连续 `1 + repro_times` 次全命中）。最后调用 `finalize_defect_verification`。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- `根因诊断 <code>`（`workflows/execution.py:1087`）：仅 `auto_diagnose and settings.task_token_secret` 时触发；route `failure_triage`，`ALL_BUILTIN_TOOLS` + 12 通用 MCP + `run_tests` + `submit_diagnosis`，`max_turns=180`，并发 `Semaphore(6)`。
- `ai_auto` 登录规划：直连 `/v1/messages`，route `ai_login`（回退 `failure_triage`），`max_tokens=2048`，`35s`，最多 2 轮，受 `actor_session_lock` 串行保护。

**4. 启用技能与提示词索引**
- 启用技能：失败诊断 `["triage", "pytest-script"]`；登录规划无。
- 提示词：`workflows/execution.py:1068-1096`（未传 `preferred_attr="FAILURE_TRIAGE_SYSTEM"`）、`runtime/auth.py:383-398`。详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 3、5.2、5.5、5.6 节。

**5. 落库与产物**
- 落库：`TestRunRow`、`RunManifestRow/ItemRow`、`TestResultRow`、可选 `DefectRow` / 自愈 `TestScriptRow` / `DefectVerificationRow`。
- 磁盘：`runs/<exec_run_id>/`（`outcomes.json`、`junit.xml`、`artifacts_meta.json`、`evidence/<nodeid>/{http,db,cleanup,frontend_invariants}.jsonl`、`screenshot-*.png`、`dom-*.html`、`trace-*.zip`、`videos/*.webm`）。

---

### 4.8 缺陷修复验证与隔离复现（`verify-fix` / `reproduce`）

**1. 功能定位与触发入口**
- 提供跨阶段缺陷 3-in-1 根因归并、观察记录幂等计数与自动确认、误合并拆分/撤销、需求-源码冲突直报、隔离复现与修复验证关单/重开闭环（`src/aqa/workflows/defects.py`）。**无独立复现/验证 Agent**，复用 `test_execution`。
- 路由（`runs_defects.py`，前缀 `/api/v1/projects/{pid}/versions/{vid}`）：`GET/POST /defects`、`PATCH /defects/{did}`、`GET/POST /defects/export-options|export`、`GET /defects/{did}/observations`、`POST /defects/{did}/split|unmerge`、`GET /defects/{did}/evidence-summary`、`POST /defects/{did}/verify-fix`（`L723`）、`GET /defects/{did}/verifications`、`POST /defects/{did}/reproduce`（`L1234`）。

**2. 端到端执行流程**
- **3-in-1 跨阶段去重与自动确认**（`defects.py:723-1664`）：提取标准化端点/源码锚点与 6 类根因桶；**6 个互斥症状域硬否决**（`a11y_contrast_or_label`/`broken_image`/`responsive_layout`/`typo_or_copy`/`auth_security`/`functional_logic`，跨域绝不合并）；计算 40 位 SHA-256 指纹；输出 `strong`（合并入未关闭缺陷）、`weak`（建独立单并双向关联 `related_defect_ids`）或 `none`（独立）。`record_defect_observation` 按 `attempt_id` 幂等落库；**自动转 `open` 硬条件**（`L1643-1646`）：`auto_confirm=True` 且 `status=="pending_confirm"` 且 `verified_hits >= 3` 且 `indep_hits >= 2`（置 `confirmed_by="auto_repro"`；拆分后计数回落自动退回 `pending_confirm`）。`split_defect` 至少保留 1 条观察记录。
- **修复验证 `verify-fix`**（`start_defect_verification` `L2441` + `finalize_defect_verification` `L2670`）：
  - 必填 `fix_build_id`，可选 `include_related_regression=True`（纳入同需求或同模块 `approved & in_regression` 用例）。无关联用例（`NO_LINKED_CASES`）或任一主用例脚本缺/过期（`PRIMARY_SCRIPT_UNAVAILABLE`）→ 写 `blocked` **不关单、不启动任务**。否则冻结 `scope_type="fix_verify"` 清单并派发 `test_execution`（`auto_diagnose=True`）。
  - **5 分支关单/重开硬规则（严格优先级，`L2790-2847`）**：
    1. 存在未自愈主用例失败 → **自动重开**（`verification_status="reopened"`、`reopen_count += 1`、`status="open"`，写入 `fix_verify` 观察记录）。
    2. 主用例触发脚本自愈 → **阻塞不关单**（`blocked`，脚本自愈不得视为业务修复）。
    3. 主用例阻塞/异常/未收集/缺断言 → **阻塞不关单**（`blocked`）。
    4. 相邻回归失败或阻塞 → **阻塞不关单**（`blocked`）。
    5. 全部通过 → **自动关单**（`status="closed"`、`verified_build_id=fix_build_id`、`closed_by="auto_verify_fix"`），并将 `approved` 主用例自动置 `in_regression=True`。
  - **手动例外关单**（`runs_defects.py:543-551`）：未 `verified` 手动置 `closed` 须填 `close_reason`/`review_note`（否则 400），置 `exception_closed`。
- **隔离复现 `reproduce`**（`runs_defects.py:1234-1333`）：校验存在可执行脚本（否则 400），冻结 `scope_type="repro"` 清单，派发 `test_execution`（**默认 `auto_diagnose=False`**）；不创建 `DefectVerificationRow`，不触发关单/重开。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- `defects.py` 本身**纯确定性，无 LLM**；仅复用 `test_execution` 在失败且 `auto_diagnose=True` 时走 `failure_triage`。

**4. 启用技能与提示词索引**
- 本模块无独立技能与提示词；失败诊断沿用 `triage` 与 `pytest-script`，见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 3 节。

**5. 落库与产物**
- 落库：`DefectRow`、`DefectObservationRow`、`DefectCaseLinkRow`、`DefectVerificationRow`、关联 `RunManifestRow`/`TestRunRow`。首屏证据经 `GET .../evidence-summary` 聚合返回带状态产物清单。

---

### 4.9 AI 自主探索测试（`exploration`）

**1. 功能定位与触发入口**
- 通过「单线程同步 Playwright 浏览器引擎 + 22 个探索 MCP 工具 + 单智能体多轮决策 + 结束哨兵兜底/越权复扫」，按章程与角色视角对 Web/H5/Miniapp 进行真实交互式缺陷狩猎（`src/aqa/workflows/exploration.py`、`src/aqa/exploration.py`、`src/aqa/runtime/ui_perception.py`）。
- 异步触发：`POST /api/v1/projects/{pid}/versions/{vid}/explorations`（`explorations.py:189`，`max_steps` 默认 45，范围 `3..500`，`allow_destructive=False`）→ `workflow="exploration"`。
- 同步路由：`GET .../explorations`（附 `PERSONA_META`）、`POST .../explorations/suggest-charters`（**纯规则，无 LLM**，生成 1~5 条建议）、`GET/DELETE .../explorations/{sid}`、`GET .../screenshots/{filename}`（固定 `image/png`）。产物推荐走 `GET /projects/{pid}/artifacts/exploration/{sid}/{rel_path}` 与 `exploration-trace-info`。

**2. 端到端执行流程与单步感知-执行-沉淀图**

```mermaid
flowchart TD
    S["启动 run_exploration\n创建单线程 ThreadPoolExecutor(1)"] --> INIT["加锁登录 start_path\n首步快照 + 路由地图制导"]
    INIT --> LOOP["Agent 调用 mcp__aqa__browser_*"]
    LOOP --> CHK{"交互动作?\n校验 max_steps 预算"}
    CHK --> LOC["精准定位 _resolve_locator\n校验 snapshot_version + 严格消歧\n危险点击/托管账号守卫"]
    LOC --> ACT["执行动作 + 确定性短等待\n(或 batch 1-25 步 browser_run_steps)"]
    ACT --> RESP["首次访问非 H5 路由\n自动 390x844 响应式探针并恢复"]
    RESP --> SNAP["ENHANCED_SNAPSHOT_JS + aria_snapshot\n截图 PNG + SoM JPG + state_hash"]
    SNAP --> SEN["DOM/A11y/响应式哨兵聚合去重\n+ Interaction Coach 反空转提示"]
    SEN --> DELTA["delta / full 快照打包\n同步 DB 与 SSE step 事件"]
    DELTA -->|"继续决策 / report_finding /\npropose_test_case"| LOOP
    DELTA -->|"探索结束或达 max_turns"| END_FB["硬哨兵兜底落库(上限12)\n+ 跨账号差分越权复扫"]
    END_FB --> FIN["close(keep_video) 归档 Trace/Video\n回写 artifacts_meta 与终态"]
```

- **UI 感知与精准浏览**（`ui_perception.py`）：`ENHANCED_SNAPSHOT_JS` 穿透 Shadow DOM 与同源 iframe（深 8，最多 350 节点）；默认 `delta` 增量快照（变化率 `>0.6` 等回退 `full`）；`strict=True` 多候选抛 `AmbiguousLocatorError`（附最多 10 条候选）；`render_som_overlay` 输出 JPEG 标注图（弹窗橙红框、外部青蓝框）；`PassivePageObserver` 抓 XHR/Fetch/JSON 脱敏落盘 `http.jsonl` 并拦截控制台/页面/业务错误。
- **哨兵检测矩阵**：功能类（`broken_image`/隐藏卡片图、`empty_interactive_control`、`dirty_placeholder`、`dirty_select_option`、`stuck_loading >10s`、`h5_horizontal_overflow`、`blank_screen`）、响应式（`responsive_horizontal_overflow`、`responsive_element_overlap >20%`、`responsive_text_truncation`）、A11y（`a11y_missing_img_alt`、`a11y_missing_form_label`、`a11y_ungrouped_check_radio`、`a11y_low_contrast <4.5:1`，仅 `include_a11y_audit=True` 时透出与兜底）。
- **多标签与批量执行**：最多 3 标签页（Tab 0 受保护）；同账号共享 `BrowserContext`，异账号建独立隔离 Context；`switch_tab` 不刷新保留陈旧 DOM。`browser_run_steps` 支持 11 种白名单动作、最多 25 步、遇错即停且不重试写操作。
- **5 类角色人设（`PERSONA_PROMPTS`）**：`flow_walker`（主流程体验）、`boundary_breaker`（表单边界破坏）、`ux_inspector`（交互/文案/视觉/响应式）、`security_auditor`（权限隔离与 BOLA/BOPLA）、`cross_surface`（多端协同）。
- **缺陷沉淀、安全回放与录屏/Trace**：`report_finding` 与结束兜底 `_auto_persist_hard_sentinel_defects`（5 类高确信度异常，上限 12）**均强制** `pending_confirm`、`repro_count=1`、`is_verified=False`（忽略 LLM 自报与 `auto_confirm`）。`propose_test_case` 可附带 `verified_script_code`（过 `analyze_script` + 单次 `verify_runtime_execution`）。结束后若 `http.jsonl` 存在则调 `_auto_record_auth_replay_defects`（此步使用 `auto_confirm`）。Trace 默认开启；无缺陷且无 `console_errors`/`failed_requests`/`business_errors` 时剪枝 `.webm` 视频。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- `自主探索智能体 ({persona})`（`workflows/exploration.py:1516`），route `exploration`（回退 `case_design`），7 内置 + 34 MCP（12 通用 + 22 专属），`max_turns = max(320, max_steps * 3)`；单会话 Playwright 绑定 `ThreadPoolExecutor(1)` 串行。`suggest-charters` 为纯确定性函数。

**4. 启用技能与提示词索引**
- 启用技能：`["exploration"]`。
- 提示词：`EXPLORATION_SYSTEM`、`workflows/exploration.py:1490-1515`、`PERSONA_PROMPTS`、`CORE_QA_ORACLES_GUIDE`、`_update_action_coaching`、`format_sentinel_block`。详述见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 3、5.7 节。

**5. 落库与产物**
- 落库：`ExplorationSessionRow`（`steps_executed`、`pages_visited`、`step_logs`、`artifacts_meta`）、`DefectRow`、`TestCaseRow`（可选 `TestScriptRow`）。
- 磁盘：`storage/<pid>/<vid>/explorations/<sid>/`（`step-NNN.png`、`step-NNN-som.jpg`、`http.jsonl`、`traces/trace-<actor>-<seq>.zip`、`videos/*.webm`、`artifacts_meta.json`）。

---

### 4.10 全自动 Autopilot 编排（`full_auto`）

**1. 功能定位与触发入口**
- 在**单个沙箱容器内**串行编排 7 个阶段 + 前置冒烟（`run_full_auto_pipeline`，`src/aqa/workflows/autopilot.py:1834`），经 `_run_child_stage` 在同进程内驱动子工作流协程，抑制子任务 stdout 并聚合事件、资产计数与遥测到主任务。
- 触发入口（`projects.py`）：
  - `POST /api/v1/projects/{pid}/autopilot/preview`（`L369`）：只读预览范围、必测用例与脚本就绪度（`preview_execution_scope`）。
  - `POST /api/v1/projects/{pid}/autopilot`（`L418`）→ `workflow="full_auto"`。前置校验：至少 1 项项目上下文；可写子版本（未传取最新 `active` 非基线，缺则 400）；`requirement_ids` 归属当前版本；单项目同跑互斥（`force=False` 返 409）。
- 核心入参 `AutopilotTriggerReq`（`projects.py:143-179`）：`version_id`、`requirement_ids`、`include_regression`、`build_id`/`environment`、`dimensions`、`target_cases(0..300)`、`max_shards(6)`、`custom_prompt`、`script_kind`、阶段开关（`run_rule_extraction`/`run_case_review`/`run_script_and_execute`/`run_exploration`/`generate_report`/`run_smoke_first`，均默认 `True`）、`exploration_personas`（默认 4 人设，**不含 `cross_surface`**）、`exploration_max_steps(45)`、`exploration_max_sessions(10)`、`enable_area_exploration(True)`、`deep_mode(False)`、`include_a11y_audit(False)`、`req_concurrency(2, 1..4)`、`budget_minutes(1..240)`、`model`、`force`。

**2. 端到端阶段编排图与策略**

```mermaid
flowchart TD
    S0["初始化\n解析版本 + 校验需求 + 冻结 Manifest"] --> S1["Stage 1: context_warmup\nrefresh_project_context (不截断)"]
    S1 --> SM{"前置冒烟?\n开关 + 未超预算 + 有 ready"}
    SM -->|"是"| SMR["冒烟执行(最多20条, 无诊断)\n记录 ttfr_ms"]
    SM -->|"否"| S2
    SMR --> S2["Stage 2: rule_extraction\nscan_repos=True (不截断)"]
    S2 --> S3{"Stage 3: case_design\n(不截断)"}
    S3 -->|"有 active 需求"| S3A["多需求并发 Semaphore(1..4)"]
    S3 -->|"无需求 & 无 custom_prompt &\ntotal_apis>=20 & uncovered>=2"| S3B["覆盖率模块分片 Semaphore(4)\nenable_kb_sharding=False"]
    S3 -->|"其他(无 req_filter)"| S3C["单任务自主全量"]
    S3A --> S4["Stage 4: case_review_and_lock\nauto_fix=True + 受控自动锁定"]
    S3B --> S4
    S3C --> S4
    S4 --> G4{"total_approved == 0?"}
    G4 -->|"是"| FAIL["主任务 failed 硬终止"]
    G4 -->|"否"| S5["Stage 5: script_generation\n仅 missing+stale (受预算截断)"]
    S5 --> S6["Stage 6: test_execution\nauto_diagnose=True (受预算截断)"]
    S6 --> S7A["Stage 7a: 浏览器探索\n区域规划 + Semaphore(1..4) (入口截断)"]
    S7A --> S7B["Stage 7b: 版本测试报告\nrender_version_report (不截断)"]
    S7B --> FIN["刷新 Manifest + 聚合遥测 → completed"]
```

- **Stage 4 受控自动锁定**：仅 `review_enabled` 且评审 `completed` 时，对 `(passed | revised) - supplemented` 逐条校验非损坏、预期非空、`reviewed_hashes` 一致后锁为 `approved`（`P0/P1` 入 `in_regression`）；补漏用例不自动锁定。
- **Stage 7a 区域探索规划**（`_discover_functional_areas` + `_plan_exploration_missions`，`autopilot.py:690-1410`）：三路发现（实测爬虫 `25s` + `code_map` 前端路由 + 知识库显式 UI 入口）；支持实体子标签与容器切分、严格入口去重；`<3` 个域退回按人设 1:1 从 `/` 起步；按权限等级（0~4，剥离 `non-admin` 等否定词）从体检健康账号中绑定（特权域高权、标准/安全域低权）；结算/购物车域自动追加双轨访客漏斗。
- **并发与时间预算**：探索并发 `deep_mode=True` 为 `clamp(max(3, conc or 3), 1, 4)`（且 `max_steps≥70`、`max_sessions≥12`），否则 `clamp(conc or (3 if missions>4 else 2), 1, 4)`。`budget_minutes` **仅在**前置冒烟、Stage 5、Stage 6、Stage 7a 入口截断（不中断运行中子任务，不截断 Stage 2/3/4/7b）。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- 主控**纯确定性，不直接调 LLM**；解析 `full_auto` → `case_design` 仅作元信息。内部复用各子工作流智能体并透传全局 `model` 覆盖。容器超时：Docker `7200s`、K8s `1800s`。

**4. 启用技能与提示词索引**
- 自身**无**技能；聚合子阶段 `test-design`、`case-review`、`pytest-script`、`triage`、`exploration`。提示词片段（分片 `shard_prompt`、`_format_stateful_flows_block`、区域探索章程模板等）见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 5.7 节。

**5. 落库与产物**
- 落库：主 `AgentTaskRow`（含 `manifest_id`、`scope_completion`、`stages`、`child_task_ids`、`live_progress`、`smoke_run_id`、`ttfr_ms`、`timings_ms`、`budget_exhausted`、`report_id`、`quality_score`、`gate_decision`、`agent_telemetry`）+ 各子任务与子阶段产物。

---

### 4.11 质量评估与支撑能力

**1. 功能定位与触发入口**
- 提供 4 层接口覆盖率、不可变清单与质量门禁、版本测试报告导出、质量驾驶舱/进化中心、CI Webhook 及本地变异测试基线（`reports.py`、`quality_gates.py`、`cockpit_evolution.py`、`benchmark/*`）。
- 同步 API（`cockpit_evolution.py`）：`GET /projects/{pid}/manifests/{mid}`、`GET /projects/{pid}/versions/{vid}/coverage`、`GET /projects/{pid}/cockpit`、`GET /projects/{pid}/evolution`、`POST .../evolution/patterns[/{pat_id}/promote]`（一键升为业务规则或评审清单）、`POST .../evolution/release-check`、`GET/POST/PUT .../report-templates[/{tid}]`、`GET/POST .../versions/{vid}/reports[/generate]`、`GET .../reports/{rid}/export?format=html|md|docx`、`GET .../artifacts/{run|exploration|trace-info|exploration-trace-info}/...`。
- CI Webhook：`POST /api/v1/webhooks/trigger`（`L964`，Header `X-AQA-Webhook-Token` 常量时间比对 `AQA_WEBHOOK_TOKEN`，未配返 503、错返 401）。
- 变异测试基线：`src/aqa/benchmark/`，**无 HTTP API 或 CLI**，仅 Python 包供 `tests/test_benchmark_mutation.py` 调用。

**2. 端到端执行流程与口径规则**
- **分层覆盖率 4 层口径**（`collect_layered_coverage`，`src/aqa/reports.py:180-402`）：分母取 `workspace/context_cache/<pid>/code_map/_latest/backend_apis.json` 并补并范围用例 `trace.api_endpoints`，按 `(METHOD, normalized_path)` 去重（无需求标 `is_unbounded_scope=True`）：
  1. `design_mentioned`：用例 `trace.api_endpoints` 声明命中。
  2. `runtime_visited`：运行期与探索会话 `http.jsonl` 真实访问命中。
  3. `assertion_hit`：存在未过期、非空 `expectation_results` 且 `outcome in ("passed","failed")` 的结果，计入其关联用例 `trace.api_endpoints`。
  4. `assertion_passed`：在 `assertion_hit` 基础上，同时满足 `outcome=="passed"`、`is_valid_for_gate==True` 且预期全通过。
- **质量门禁**（`evaluate_release_gate`，`src/aqa/quality_gates.py:767-1244`）：多参数用例按严重度 `failed > error > stale > missing_assertions > unverified > skipped > unexecuted > passed` 聚合。
  - **四态裁决（严格顺序）**：空范围 → `UNASSESSED` ＞ 任一阻断（`CRITICAL_OPEN_DEFECTS` 含 `pending_confirm`、`P0_FAILED`、`P0_UNEXECUTED`、`P0_STALE`、`REG_PASS_RATE_LOW <85%`）→ `BLOCK` ＞ 无有效执行且无未修缺陷 → `UNASSESSED` ＞ 任一告警（`MAJOR_OPEN_DEFECTS`、`RULE_CHANGED_PENDING`、`REG_INCOMPLETE`、`85%≤REG<95%`、`CLEANUP_FAILED`、`MISSING_ASSERTIONS`、`UNVERIFIED_SCRIPTS`）→ `WARN` ＞ `ALLOW`。
  - **质量评分**：空范围/无有效证据/P0 或回归不完整时不给分（`None`）；否则从 `100.0` 起扣（`critical×35`、`major×15`、`minor×4`、`rule_changed×3`，以及 `(1-reg_pass_rate)×40` 或 `(1-exec_pass_rate)×20`），钳制 `[0, 100]`。
  - **6 项检查清单**：含误报率 `fp_rate = rejected_fp / (open + closed + rejected_fp) < 20%`。
- **测试报告**：`DEFAULT_REPORT_TEMPLATE`（5 节）经 `jinja2.sandbox.SandboxedEnvironment(autoescape=False)` 渲染 Markdown → HTML；DOCX 经 `markdown-it-py` + `python-docx` 导出。
- **CI Webhook**：缺省取最新 `active` 非基线子版本；支持 `verify_defect_ids`（必填 `build_id`，逐个调 `start_defect_verification`）与 `changed_files` 差异圈选（先 `match_case_trace`（不含 `rule.trace`），未命中取 `P0` 或分词 `≥3`，仍空则全量；不读本地 `git diff`）→ `test_execution`（`auto_diagnose=True`）。
- **变异测试基线**（`src/aqa/benchmark/`）：本地 `ThreadingHTTPServer` 模拟 3 条流程（`work_order`/`billing_checkout`/`subnumber_binding`）×（1 clean + 4 单故障变异体）= 15 变体；故障开关私有不泄露；评分器要求 `status`、`assertion_id`、`symptom_class` 与 `repro_hits ≥ 2` 全匹配方计击杀。

**3. 智能体/LLM/阶段角色、工具、超参与并发**
- 全部核心评估能力为**纯确定性，无 LLM**（Webhook 间接触发 `test_execution`；`POST /api/v1/models/test` 为 1 处直连 `/v1/messages` 探活，`workflow="ping"`、`max_tokens=16`、`25s`）。

**4. 启用技能与提示词索引**
- 无技能。无 LLM 提示词（`DEFAULT_REPORT_TEMPLATE` 为 Jinja2 模板；`models/test` 仅发送 `"请回复 OK"`，见 [核心测试技能（Skills）与提示词设计手册](core-testing-skills-and-prompts.md) 第 5.6 节）。

**5. 落库与产物**
- 落库：`ReleaseDecisionRow`、`TestReportRow`、`ReportTemplateRow`、`DefectPatternRow`。导出：`html`/`md`/`docx` 文件流。

---

## 5. 智能体、直连 LLM 与确定性环节全景对照表

### 5.1 SDK 智能体（全部 16 处 `AgentTask` 调用点，均走 `ClaudeSDKClient`）

| 源码位置 | `workflow` | 角色 `label`（摘要） | 启用 `skills` | `builtin_tools` | `max_turns` |
| --- | --- | --- | --- | --- | --- |
| `rules.py:345-363` | `rule_extraction` | 业务规则与契约提炼智能体 | `[]` | 7 内置 | `240` |
| `kb_sharding.py:533-552` | `rule_extraction` | 业务规则分片 | `[]` | 7 内置 | `clamp(cfg,40,90)` |
| `kb_sharding.py:719-736` | `rule_extraction` | 规则补漏 | `[]` | 7 内置 | `clamp(cfg,20,60)` |
| `design.py:296-313` | `case_design` | 多维度测试设计智能体 | `["test-design"]` | 7 内置 | `260` |
| `design.py:420-438` | `case_review` | 红蓝对抗评审与补漏智能体 | `["case-review"]` | 7 内置 | `200` |
| `kb_sharding.py:1870-1889` | `case_design` | 知识库分片 | `["test-design"]` | 7 内置 | `clamp(cfg,40,90)` |
| `kb_sharding.py:1698-1718` | `case_review` | 红蓝对抗评审·分片 | `["case-review"]` | 7 内置 | `clamp(cfg,30,80)` |
| `kb_sharding.py:2256-2273` | `case_design` | 覆盖率补漏 | `["test-design"]` | 7 内置 | `clamp(cfg,20,60)` |
| `case_import.py:1033-1051` | `case_import` | 历史用例 AI 转化设计（单分片） | `["test-design"]` | 7 内置 | `260` |
| `case_import.py:1180-1198` | `case_review` | 导入用例转化对抗评审（单分片） | `["case-review"]` | 7 内置 | `200` |
| `case_import.py:842-857` | `case_import` | 历史用例转化·分片 | `[]` | `[]` | `6` |
| `case_import.py:920-935` | `case_import` | 历史用例补漏·分片 | `[]` | `[]` | `4` |
| `review.py:594-612` | `case_review` | 用例评审智能体 | `["case-review"]` | 7 内置 | `200` |
| `scripting.py:589-606` | `script_generation` | `[idx/N] <code>` | `["pytest-script"]` | 7 内置 | `220` |
| `execution.py:1087-1104` | `failure_triage` | 根因诊断 `<code>` | `["triage","pytest-script"]` | 7 内置 | `180` |
| `exploration.py:1516-1558` | `exploration` | 自主探索智能体 (`persona`) | `["exploration"]` | 7 内置 | `max(320, max_steps*3)` |

### 5.2 直连 LLM 调用（无 SDK、无工具、无 Skill，直发 Proxy `/v1/messages`）

| 调用点 | 源码位置 | Route Key / `workflow` | 轮次 / `max_tokens` / 超时 | 备注 |
| --- | --- | --- | --- | --- |
| 文档/原型图识图 `_parse_image` | `src/aqa/ingest/parser.py:484-545` | `routes.vision`（不回退）/ `vision` | 单轮 / `2048` / `60s` | 内嵌图仅 ≥80px 前 8 张 |
| 视觉审查工具 `inspect_image` | `src/aqa/agent/tools.py:691-730` | `routes.vision`（允许回退）/ `vision` | 单轮 / `2048` / `90s` | 由 MCP 工具间接触发，1~4 张图 |
| `ai_auto` 登录规划 `_plan_login_with_llm` | `src/aqa/runtime/auth.py:369-416` | `ai_login`（回退 `failure_triage`） | 最多 2 轮 / `2048` / `35s` | 仅传凭证键名，无明文；失败回退启发式 |
| 模型连通性探活 `POST /models/test` | `src/aqa/api/routers/cockpit_evolution.py:889-911` | 入参 `model_alias` / `ping` | 单轮 / `16` / `25s` | 发送 `"请回复 OK"` |

### 5.3 纯确定性环节（零 LLM 调用，容易误判为智能体的模块）

- **Autopilot 主控编排**（`autopilot.py`）、**区域探索规划**（`_discover_functional_areas` / `_plan_exploration_missions`）、**Charter 推荐**（`explorations.py:107`）。
- **上下文中心**（`hub.py`、`code_map_collector.py`、`db_schema_collector.py`、`git_collector.py`）、**需求摘要合成**（`parser.py:554`）、**历史用例解析**（`legacy_cases.py`）。
- **UI 感知、哨兵与 Trace 解剖**（`ui_perception.py`、`trace_dissector.py`）、**三道硬守卫**（`guard/*`）、**跨账号差分越权回放**（`security/diff_replay.py`，仅预热会话可能间接触发 `ai_login`）。
- **缺陷去重、拆分、复现与修复验证调度/收口**（`defects.py`）、**`git diff` 智能圈选**（`test_cases.py:904`）、**脚本选版与质量门禁**（`quality_gates.py`）、**分层覆盖率与测试报告渲染**（`reports.py`）、**变异测试基线**（`benchmark/*`）。

---

## 6. 源码核查发现的边界与已知差异汇总

> 以下均经 `v2` @ `1cbc6ad` 源码核实，研发/测试在排障、部署或二次开发时需重点留意：

### 运行时、沙箱与事件总线

1. **Agent 运行器无 wall-clock 总超时**：`src/aqa/agent/runner.py:467-705` 未对 `ClaudeSDKClient` 施加 `asyncio.wait_for`，仅靠 `max_turns` 与外层沙箱超时兜底。
2. **`GuardPolicy` 拦截 `Read` 访问 `.claude/skills/`**：`src/aqa/guard/hooks.py:25` 正则会拦截 `Read` 与绝对路径 Bash 访问 `.claude/`，而提示词要求先读 `.claude/skills/<name>/SKILL.md`；SDK `Skill` 工具及相对路径 `Bash cat .claude/...`（`hooks.py:540` 仅检 `/` 或 `~` 开头 token）不受此拦截。另 `_check_git_segment`（`hooks.py:398-408`）跳过 `-c` 键值（实际隔离依赖无 `curl/wget`、非 root、只读根容器沙箱）。
3. **Docker vs Kubernetes 驱动差异**：`full_auto` 提升 `7200s` 仅在 `src/aqa/sandbox_driver/docker_driver.py:132-134` 生效，`k8s_driver.py:116,188` 仍为 `1800s`；K8s **不挂载** `skills/`、`src/` 与 `repo_paths`（`k8s_driver.py:83-99`），`workspace` 为 `emptyDir(2Gi)`（`context_cache` 与 `_latest` 跨 Job 不持久化），每 `1.5s` 全量拉取 Pod 日志；默认时区 Docker `Asia/Shanghai`、K8s `UTC`。
4. **在线编辑 Skills 的生效边界**：`PUT /api/v1/skills/{id}`（`src/aqa/api/routers/cockpit_evolution.py:936-947`）直接写 API 本地磁盘，仅宿主机 API + Docker 只读挂载时对**新容器**生效；在 `docker-compose.yml:76-78`（未挂 `skills/`/`config/`/`docker.sock`）与 K8s 下不会同步到沙箱且重建丢失，也不支持编辑 `references/` 或增删技能。
5. **跨事件循环 SSE 推送与异常终态**：13 个同步 `def` 路由在线程池通过 `asyncio.run(dispatch_task(...))` 调用非线程安全的 `EventBus.publish`（`q.put_nowait`，`src/aqa/workflows/runtime_bridge.py:155`），可能延迟唤醒主事件循环 SSE（最多 20s 心跳）；`dispatch_task` 捕获非取消异常仅改 DB 为 `failed`，未发 `done` 事件（`src/aqa/sandbox_driver/dispatcher.py:104-110`）。
6. **模型路由与配置细节**：`resolve_model_metadata`（`runner.py:101-106`）命中 `_ROUTE_FALLBACKS` 时仍标 `route_source` 为默认路由（实际 `alias` 正确）；`PUT /api/v1/models`（`cockpit_evolution.py:807`）固定写 `config/models.yaml`（忽略 `AQA_MODELS_CONFIG`）；Python 侧无 `models.yaml` 总是回退示例且带 `lru_cache`，Proxy 生产模式拒绝回退；`GET /api/v1/runtime/status` docstring（`cockpit_evolution.py:1144`）仍残留已删除的 `local` 字样。
7. **`CLAUDE.md` 知识库计数恒为 0**：`src/aqa/agent/runner.py:395` 读 `counts.get('knowledge', 0)`，而 `src/aqa/context/hub.py:1750` 写入键名为 `knowledge_docs`。
8. **`code_map/_latest` 依赖刷新触发**：`src/aqa/reports.py:314` 读取 `context_cache/<pid>/code_map/_latest/backend_apis.json`，该目录由 `refresh_project_context`（`src/aqa/context/hub.py:1994`）写入；未执行 `context-refresh` 或 Autopilot Stage 1 时覆盖率分母仅退化为用例 `trace.api_endpoints`。另 `code_map_collector.py:1169` 的 OpenAPI 探测对 `allowed_hosts` 做精确匹配（未复用 `localhost`/`127.0.0.1` 互认）。

### 提示词、规则与用例设计/导入

9. **3 个未接线系统提示词与废弃工具名**：`CASE_DESIGN_SYSTEM`（`prompts.py:31-42`）、`SCRIPT_GENERATION_SYSTEM`（`66-76`）、`FAILURE_TRIAGE_SYSTEM`（`92-102`）全仓无调用方（对应工作流未传 `preferred_attr`），内含未实现旧工具名（`save_test_points`、`report_requirement_question`、`submit_script`、`record_triage`、`submit_heal`）；`SCRIPT_GENERATION_SYSTEM:73` 的 `{max_rounds}` 未格式化，`RuntimeSettings.script_max_rounds`（`src/aqa/config.py:264`）无任何调用方。另 `_compose_workflow_system_append`（`runtime_bridge.py:57-60`）命中 `preferred_attr` 时会**覆盖丢弃** `base_system`。
10. **`case_import` 多分片多处内部差异**：`case_import.py:984` 遥测硬编码上报 `skills=["test-design"]`（实际 `[]`，`L852,930`）；`L830` 提示可 `Grep`（实际禁用内置工具 `L756`）；`L262` docstring 写“20 条左右”（实际 `_IMPORT_SHARD_SIZE=10`，`L96`）；单分片 Critic `missing_scenarios` 补齐项未回写 `covered_refs`（`review.py:280-362`）。另含少量特定项目残留字面量（`case_import.py:99-150,211,828`、`test_cases.py:473,494`、`hub.py:496-514`）。
11. **规则更新联动与 Trace 校验差异**：人工 `PUT /rules/{id}`（`rules_knowledge.py:98-110`）会触发关联 `approved` 用例 `rule_changed`，AI 更新规则（`rules.py:188-203`、`kb_sharding.py:189-207`）**不会**触发。Trace 严格度不一：单分片 `rules`/`design` 省略跳过、错则整批打回；`kb_sharding` 强要求非空；`case_import` 校验前静默剔除无效项；`review` 仅 `auto_fix=True` 时校验非空项。
12. **识图回退与无密钥降级差异**：文档导入（`rules_knowledge.py:181`、`requirements.py:99`）调 `resolve_vision_route` 不回退（仅认 `routes.vision`），`inspect_image`（`tools.py:692`）允许回退首个 `supports_vision=true`；`legacy_cases.py` 永不传识图参数。缺少 `AQA_TASK_TOKEN_SECRET` 时：`rules.py:109` 跳过 AI 以 `completed` 结束；`execution.py:630` 静默跳过 AI 归因直接按默认 `product_defect` 提单；`design`/`case_import`/`review` 则抛异常 `failed`。
13. **KB 分片 `target` 未使用**：`src/aqa/workflows/kb_sharding.py:1733` 接收 `target` 但函数体未使用。`approve`（`test_cases.py:822-824`）仅自动将 `P0/P1` 加入 `in_regression`，跨子版本 `baseline_regression`（仅 `P0`）须手动 `PATCH` 加入。

### 执行、鉴权、探索、Autopilot 与度量

14. **`ai_auto` 在独立 pytest 子进程中静默回退启发式**：`src/aqa/execution.py:18-50` 未透传 `AQA_PROXY_URL` 与 `AQA_TASK_TOKEN_SECRET`，故 pytest 子进程内 `_plan_login_with_llm`（`src/aqa/runtime/auth.py:373-376`）恒返回 `None` 并走启发式（仅父 worker/API 进程调用 `AuthManager` 时走 `ai_login`）。另 `auth.py:648,792` 纯 Token 判定未检查 `email` 键；`race_burst` dict 形态（`src/aqa/runtime/race.py:386-389`）未调 `check_managed_account_mutation`。
15. **执行并发注释偏差**：`src/aqa/workflows/execution.py:407` 注释写“3 路并发归因”，实际 `L414` 为 `asyncio.Semaphore(6)`（且 `product_defect` 快通道在信号量外）。
16. **探索模块多处边界**：`probe_cross_browser_anomalies`（`src/aqa/runtime/ui_perception.py:2232-2338`）仅被单测引用无生产调用；`ENHANCED_SNAPSHOT_JS`（`ui_perception.py:359-376`）未返回 `value`/`checked`，故输入框值变化不触发 delta 的 `changed_elements`；`ExplorationCreateReq`（`explorations.py:43-54`）未暴露 `include_a11y_audit`；`/screenshots/{filename}`（`explorations.py:233-249`）固定返回 `image/png`；`close_tab` 关闭独立 context 副标签未先调用 `_finalize_context_trace`（`src/aqa/exploration.py:1789-1794`）；`keep_video` 不以 `ui_anomalies` 为保留依据（`workflows/exploration.py:1637-1640`）；`format_sentinel_block` 无论 `include_a11y` 真假均输出固定前缀 `[DOM/A11y/Layout Sentinel]`（`ui_perception.py:1908-1918`）；`propose_test_case`（`workflows/exploration.py:1421-1423`）凭单次运行通过即标脚本 `passed`（未做双跑幂等）；`report_finding` 与硬哨兵兜底始终强制 `pending_confirm`（`auto_confirm` 仅作用于越权复扫）；`browser_run_steps` 整批最多 25 步仅追加 1 条 `StepEvent`（`exploration.py:2118`）。
17. **Autopilot 触发与预算边界**：`AutopilotTriggerReq.exploration_personas`（`src/aqa/api/routers/projects.py:143-179`）默认 4 人设非 `None`，导致 `autopilot.py:3158` “多 UI 端自动追加 `cross_surface`” 仅在程序直调传 `None` 时生效；无 active 非基线子版本时 HTTP 返 400（`projects.py:461-465`），而 `run_full_auto_pipeline` 内部会自动回退或新建 `v1.0.0`（`autopilot.py:1989-2003`）；`budget_minutes` 仅在前置冒烟与 Stage 5/6/7a 入口截断（`autopilot.py:2170,2874,2950,3109`）。
18. **覆盖率与驾驶舱口径差异**：分层覆盖率“断言命中/通过”（`src/aqa/reports.py:284-311`）按未过期结果关联用例的 `trace.api_endpoints` 映射，而非绑定具体 `http.jsonl` 请求；驾驶舱 5 维雷达图（`cockpit_evolution.py:338-341`）未剔除过期或无效结果且含未审批用例，与严格门禁引擎口径不同。`src/aqa/agent/tools.py:138` docstring 称“6 条核心工作流”，实际 `dispatcher.py` 支持 8 个 `workflow`。

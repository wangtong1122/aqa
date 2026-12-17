# AQA v2 核心测试技能（Skills）与提示词设计手册

> **代码基线**：分支 `v2` @ `1cbc6ad`（2026-12-17）  
> **姊妹文档**：[核心测试模块功能、流程与智能体指南](core-testing-modules.md)  
> **编写依据**：全部结论、行号与原文摘录均直接核对自仓库源码与 `skills/` 目录，未读取或包含 `.env` 与 `config/models.yaml` 中的任何密钥。文内未特殊说明的路径均相对于仓库根目录，所有后端业务 API 均挂载于 `/api/v1` 前缀（`src/aqa/api/app.py:62-65`）。

## 目录

- [1. 文档定位与代码基线](#1-文档定位与代码基线)
- [2. 技能（Skills）体系总览与加载机制](#2-技能skills体系总览与加载机制)
- [3. 5 套内置技能详述](#3-5-套内置技能详述)
- [4. 提示词分层架构与组装流水线](#4-提示词分层架构与组装流水线)
- [5. 完整提示词全景清单（按模块分组）](#5-完整提示词全景清单按模块分组)
- [6. 提示词与技能维护注意事项与源码核查备注](#6-提示词与技能维护注意事项与源码核查备注)

---

## 1. 文档定位与代码基线

### 1.1 代码基线（`v2` @ `1cbc6ad`）

- 平台基于 **Claude Agent SDK**（`pyproject.toml:10` 声明 `claude-agent-sdk>=0.1.0`，运行时经 `ClaudeSDKClient` 驱动 Claude Code CLI 子进程，`src/aqa/agent/runner.py:584`）运行有状态智能体任务，并通过 `services/provider-proxy` 统一转发 Anthropic `/v1/messages` 请求（支持 `openai_chat` 协议翻译与 `anthropic_messages` 透传）。
- 沙箱执行仅支持 `docker`（默认）与 `kubernetes` 两种模式，`LocalSandboxDriver` 已在 `1cbc6ad` 移除（`src/aqa/sandbox_driver/base.py:21, 40, 59-65`）；容器内入口为 `aqa worker-exec --task-id <id>`（`src/aqa/cli.py:65-73`），分发 8 个 `agent_tasks.workflow` 标识（`src/aqa/sandbox_driver/dispatcher.py:133-197`）。
- 除 **16 处** `AgentTask` 调用点外，全仓另存在 **4 处**单轮直连 `/v1/messages` 调用（`parser.py`、`tools.py`、`runtime/auth.py`、`cockpit_evolution.py`），其余上下文采集、历史用例解析、质量门禁、分层覆盖率、报告渲染、跨账号差分回放、章程推荐与 Autopilot 编排主控均为确定性代码。

### 1.2 与主文档的分工

| 文档 | 核心关注点 | 适用读者与场景 |
| --- | --- | --- |
| [核心测试模块功能、流程与智能体指南](core-testing-modules.md) | 各业务模块定位、HTTP API 入口、端到端状态机/流程、并发/超时/沙箱架构、工具清单、三道硬守卫、门禁与落库模型 | 研发/测试快速理解「模块怎么跑、调什么接口、有哪些硬约束」 |
| **本手册（Skills 与提示词设计手册）** | 5 套内置技能与 3 份参考文件原文规则、Skill 加载/挂载/在线编辑机制、提示词分层组装流水线、全仓全部提示词（含未接线常量、人设、直连 LLM 提示与输出 Schema） | 负责调优 AI 输出质量、维护 `skills/` 规范、新增工作流或排查提示词偏差的工程师 |

---

## 2. 技能（Skills）体系总览与加载机制

### 2.1 目录结构

仓库根目录 `skills/` 共包含 **5 套主技能（`SKILL.md`）** 与 **3 份参考文件（位于 `test-design/references/`，无 YAML frontmatter）**，合计 **8 个 Markdown 文件**：

```text
skills/
├── test-design/
│   ├── SKILL.md                                  # 140 行：多维度全栈测试用例设计手册
│   └── references/
│       ├── test-master-fusion.md                 # 174 行：Test-Master 1.4.0 融合增强方法学
│       ├── golden-case-writing-logic.md          # 152 行：黄金用例编写参考（历史模板知识正本）
│       └── ux-test-case-knowledge.md             # 247 行：UX 用户体验测试知识库（问题台账沉淀）
├── case-review/
│   └── SKILL.md                                  #  57 行：红蓝对抗测试用例评审与补漏手册
├── pytest-script/
│   └── SKILL.md                                  # 355 行：自动化脚本编写与全栈三角验证手册
├── triage/
│   └── SKILL.md                                  # 101 行：失败根因诊断与幂等自愈手册
└── exploration/
    └── SKILL.md                                  # 116 行：全栈高交互 AI 自主探索测试手册
```

### 2.2 加载、同步与注入机制

单次 `run_agent(task)` 执行时，技能通过**三步链路**进入 Claude Code CLI 会话：

1. **会话级整目录拷贝（`src/aqa/agent/runner.py:441-450`）**：`_prepare_workdir` 遍历 `task.skills`，调用 `shutil.copytree(aqa_home() / "skills" / name, work / ".claude" / "skills" / name, dirs_exist_ok=True)`，将目标技能目录**整棵拷贝**（含 `references/` 子目录）至会话工作区 `<workspace>/<project_id>/sessions/<task_id>/work/.claude/skills/<name>`。未列入 `task.skills` 的技能不会出现在该会话目录中。
2. **SDK 项目源加载与白名单注入（`src/aqa/agent/runner.py:540-541`）**：构造 `ClaudeAgentOptions` 时固定传入 `setting_sources=["project"]`（仅读取 `work/CLAUDE.md` 与 `work/.claude/skills/`，隔离宿主机 `user`/`local` 配置）与 `skills=task.skills`。SDK（`.venv` 实装 `0.2.190`）在 `initialize` 阶段向 CLI 下发技能白名单以过滤提示，并在 `--allowedTools` 自动追加 `Skill(<name>)`。
3. **提示词显式引导**：多数系统提示词与 `test-design/SKILL.md:130` 引导模型先阅读 `.claude/skills/<name>/SKILL.md` 与 `references/test-master-fusion.md`（注意：`GuardPolicy` 会拦截 `Read` 工具直接读取 `.claude/`，详见 [2.3 节](#23-在线编辑能力与边界) 与 [第 6 节](#6-提示词与技能维护注意事项与源码核查备注)）。

#### 镜像打包与 Docker / Kubernetes 挂载差异

| 部署方式 | `skills/` 来源与挂载方式 | 源码位置 | 在线修改 `skills/` 对新任务是否生效 |
| --- | --- | --- | --- |
| **沙箱镜像基线** | `COPY skills ./skills` 打入镜像 `/opt/aqa/skills` | `sandbox/Dockerfile:48` | 需重新构建镜像 |
| **Docker 驱动（宿主机跑 API）** | `docker run` 挂载 `{aqa_home}/skills:/opt/aqa/skills:ro`（同时 `:ro` 挂 `config/` 与 `repo_paths`） | `src/aqa/sandbox_driver/docker_driver.py:78, 81, 88-92` | **是**（仅对后续新启动的沙箱容器生效） |
| **Docker Compose (`platform-api`)** | `volumes` 仅挂载 `./workspace:/data/workspace:rw` 与 `./.aqa:/opt/aqa/.aqa:ro`，**未挂载** `skills/`、`config/` 或 `docker.sock` | `docker-compose.yml:76-78` | **否**（写入容器可写层，重启/重建丢失且不同步） |
| **Kubernetes 驱动** | 仅挂 `/tmp`、`/dev/shm`、`/opt/aqa/workspace`（`emptyDir`）、`configMap`（`config:ro`）与可选 `storage` PVC；**不挂载** `skills/`、`src/` 与 `repo_paths` | `src/aqa/sandbox_driver/k8s_driver.py:83-99` | **否**（沙箱 Job 始终使用镜像内置 `skills/`） |

### 2.3 在线编辑能力与边界

- **后端白名单 `SKILL_META`**（`src/aqa/api/routers/cockpit_evolution.py:916-922`）：硬编码 5 个技能 ID（`test-design`、`case-review`、`pytest-script`、`triage`、`exploration`）及中文展示名/描述。
- **查询接口**：`GET /api/v1/skills`（`cockpit_evolution.py:925-933`，鉴权 `get_current_user`），读取 `aqa_home() / "skills" / sid / "SKILL.md"`，返回 `[{id, name, desc, content, exists}]`。
- **更新接口**：`PUT /api/v1/skills/{skill_id}`（`cockpit_evolution.py:936-947`，鉴权 `require_qa`，入参 `SkillUpdateReq.content` 要求 `min_length=10`）。不在 `SKILL_META` 中返回 HTTP `404`；校验通过后**直接覆写磁盘文件** `aqa_home() / "skills" / skill_id / "SKILL.md"`。
- **前端入口**：`web/src/views/ModelsView.vue:778-824` 的 `AI 测试规范（提示词）` Tab，通过 `web/src/api/index.ts:844-847` 的 `skillsApi.list()` / `skillsApi.update()` 读写（`ModelsView.vue:441-448`）。
- **边界与限制**：
  1. 不支持在线浏览或编辑 `skills/test-design/references/*.md`；
  2. 不支持新增、重命名或删除技能；
  3. 无版本历史、回滚、YAML frontmatter 语法校验或 Markdown 结构校验；
  4. 前端第 `782` 行提示「无需重启即刻生效」，但实际**不会**影响已启动的运行中任务，且在 `docker-compose.yml` 与 Kubernetes 模式下不会同步到独立沙箱（见上表）。
- **`GuardPolicy` 路径拦截边界（`src/aqa/guard/hooks.py:25, 509-524, 540`）**：
  - `PROTECTED_PATH_PATTERNS` 第 2 条正则 `(^|/)\.(ssh|aws|gnupg|kube|docker|claude|codex)(/|$)` 会拦截文件工具 `Read`/`Glob`/`Grep` 访问 `.claude/skills/<name>/SKILL.md` 与 `.claude/skills/test-design/references/...`，也会拦截以 `/` 或 `~` 开头的 Bash 绝对路径（如 `cat <work>/.claude/skills/...`）。
  - SDK 自动注入的 `Skill(<name>)` 工具因入参是技能名而非 `FILE_PATH_FIELDS`，不受该路径正则拦截；另相对路径 Bash（如 `cat .claude/skills/...`）因 `hooks.py:540` 仅检查 `/` 或 `~` 开头 token 而未被该分支拦截。

### 2.4 工作流 × 技能启用全景矩阵

下表覆盖全仓**全部 16 处 `AgentTask` 调用点**、**4 处直连 `/v1/messages` 调用点**以及 Autopilot 主控与主要确定性模块：

| 类别 | `workflow` / 标识 | 阶段 / 子任务（`label`） | 源码位置 | 启用 `skills` | `builtin_tools` | 模型 route key（回退） | `max_turns` / 超时 / 并发 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| AgentTask | `rule_extraction` | 业务规则与契约提炼智能体（单分片） | `rules.py:345-363` | **无** (`[]`) | `ALL_BUILTIN_TOOLS` | `rule_extraction` (`case_design`) | `240` / 沙箱 `1800s` / 1 |
| AgentTask | `rule_extraction` | 业务规则分片 `{i}/{N}` | `kb_sharding.py:533-552` | **无** (`[]`) | `ALL_BUILTIN_TOOLS` | 继承 `rule_extraction` | `clamp(cfg, 40, 90)` / `Semaphore(4)` |
| AgentTask | `rule_extraction` | 规则补漏·`R{r}`·批次`{b}` | `kb_sharding.py:719-736` | **无** (`[]`) | `ALL_BUILTIN_TOOLS` | 继承 `rule_extraction` | `clamp(cfg, 20, 60)` / `Semaphore(4)` |
| AgentTask | `case_design` | 多维度测试设计智能体（阶段一） | `design.py:296-313` | `test-design` | `ALL_BUILTIN_TOOLS` | `case_design` (`default`) | `260` / 沙箱 `1800s` / 1 |
| AgentTask | `case_review` | 红蓝对抗评审与补漏智能体（阶段二） | `design.py:420-438` | `case-review` | `ALL_BUILTIN_TOOLS` | `case_review` (`case_design`) | `200` / 沙箱 `1800s` / 1 |
| AgentTask | `case_design` | 知识库分片 `{i}/{N}` | `kb_sharding.py:1870-1889` | `test-design` | `ALL_BUILTIN_TOOLS` | 继承 `case_design` | `clamp(cfg, 40, 90)` / `Semaphore(4)` |
| AgentTask | `case_review` | 红蓝对抗评审·分片 `{i}/{N}` | `kb_sharding.py:1698-1718` | `case-review` | `ALL_BUILTIN_TOOLS` | `case_review` (`case_design`) | `clamp(cfg, 30, 80)` / `Semaphore(4)` |
| AgentTask | `case_design` | 覆盖率补漏·`R{r}`·批次`{b}` | `kb_sharding.py:2256-2273` | `test-design` | `ALL_BUILTIN_TOOLS` | 继承 `case_design` | `clamp(cfg, 20, 60)` / `Semaphore(4)` |
| AgentTask | `case_import` | 历史用例 AI 转化设计（单分片阶段一） | `case_import.py:1033-1051` | `test-design` | `ALL_BUILTIN_TOOLS` | `case_import` (`case_design`) | `260` / 沙箱 `1800s` / 1 |
| AgentTask | `case_review` | 导入用例转化对抗评审（单分片阶段二） | `case_import.py:1180-1198` | `case-review` | `ALL_BUILTIN_TOOLS` | `case_review` (`case_design`) | `200` / 沙箱 `1800s` / 1 |
| AgentTask | `case_import` | 历史用例转化·分片 `{i}/{N}`（`>25` 条） | `case_import.py:842-857` | **无** (`[]`)* | `[]`（极速禁内置） | 继承 `case_import` | 固定 `6` / `Semaphore(4)` |
| AgentTask | `case_import` | 历史用例补漏·分片 `{i}/{N}` | `case_import.py:920-935` | **无** (`[]`)* | `[]`（极速禁内置） | 继承 `case_import` | 固定 `4` / 复用 `Semaphore(4)` |
| AgentTask | `case_review` | 用例评审智能体（独立评审） | `review.py:594-612` | `case-review` | `ALL_BUILTIN_TOOLS` | `case_review` (`case_design`) | `200` / 沙箱 `1800s` / 1 |
| AgentTask | `script_generation` | `[{idx}/{N}] {code}`（单用例脚本） | `scripting.py:589-606` | `pytest-script` | `ALL_BUILTIN_TOOLS` | `script_generation` (`default`) | `220` / `Semaphore(6)` |
| AgentTask | `failure_triage` | 根因诊断 `{code}`（单失败项） | `execution.py:1087-1104` | `triage`, `pytest-script` | `ALL_BUILTIN_TOOLS` | `failure_triage` (`default`) | `180` / `Semaphore(6)` |
| AgentTask | `exploration` | 自主探索智能体 (`{persona}`) | `workflows/exploration.py:1516-1558` | `exploration` | `ALL_BUILTIN_TOOLS` | `exploration` (`case_design`) | `max(320, max_steps*3)` / 1 |
| Direct LLM | `vision` | 文档/原型图解析 `_parse_image` | `ingest/parser.py:501-521` | **无** | 无工具 | `routes.vision`（不回退） | 单轮 `max_tokens=2048` / `60s` |
| Direct LLM | `vision` | MCP `inspect_image` 视觉审查 | `agent/tools.py:709-719` | **无** | 无工具 | `routes.vision`（可回退 `supports_vision`） | 单轮 `max_tokens=2048` / `90s` |
| Direct LLM | `ai_login` | `ai_auto` 登录步骤规划 | `runtime/auth.py:399-404` | **无** | 无工具 | `ai_login` (`failure_triage`) | 单轮（最多 2 轮循环）`2048` / `35s` |
| Direct LLM | `ping` | 模型连通性探测 `POST /models/test` | `cockpit_evolution.py:894-902` | **无** | 无工具 | 入参 `model_alias` | 单轮 `max_tokens=16` / `25s` |
| 编排 / 确定性 | `full_auto` | Autopilot 7 阶段主控（含 Stage 1/7b） | `workflows/autopilot.py:1834` | **无**（自身）；聚合子阶段 | — | `full_auto`（仅元信息） | Docker `7200s` / K8s `1800s` |
| 确定性 | `test_execution` | 主批次 pytest 执行（`auto_diagnose=False` 或全过时） | `workflows/execution.py:79` | **无** | — | 无 | pytest `900s` |
| 确定性 | 无 | 上下文中心、历史用例解析、缺陷治理、越权回放、门禁/覆盖率/报告、`suggest-charters`、变异基线 | `context/`、`legacy_cases.py`、`defects.py`、`diff_replay.py`、`quality_gates.py`、`reports.py`、`benchmark/` | **无** | — | 无（越权回放预热会话可能间接调 `ai_login`） | — |

> **\* 遥测硬编码差异**：`case_import` 多分片模式下，`task_s`（`src/aqa/workflows/case_import.py:852`）与 `task_g`（`L930`）实际传入 `skills=[]`，但 `L984` 调用 `_build_agent_telemetry(agent_runs, ["test-design"], ...)` **硬编码**上报了 `["test-design"]`。  
> **注**：`ALL_BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "Edit", "Task"]`（`src/aqa/workflows/runtime_bridge.py:52`）；全局 `DISABLED_TOOLS = ["WebFetch", "WebSearch", "NotebookEdit", "KillShell", "BashOutput"]`（`src/aqa/agent/runner.py:46, 531`）。`clamp(cfg, lo, hi)` 在源码中写作 `max(lo, min(cfg, hi))`。`baseline-regression/generate` 复用 `case_design`；`verify-fix` / `reproduce` / `webhooks/trigger` / `baseline-regression/run` 复用 `test_execution`。

---

## 3. 5 套内置技能详述

### 3.1 `test-design`（含 3 份 `references/` 参考文件）

- **主文件**：`skills/test-design/SKILL.md`（140 行）
- **Frontmatter（`L1-L4`）**：
  - `name`: `test-design`
  - `description`: `基于 .aqa-context/ 全量原生挂载上下文、多仓 code_map、只读数据库深层画像、需求原文与原型图、业务规则与多端契约，执行双端均衡设计（~50% Web UI E2E + ~50% API/DB/安全/并发）、三幕纵深有状态与双标签陈旧态协议、灰盒 API 搭桥解耦与访客/登录双漏斗，设计高捕获率、可判定、带强 trace 溯源的测试用例。用例设计工作流使用。`
- **适用场景与调用方**：`design.py:308`（单分片阶段一）、`kb_sharding.py:1882`（知识库用例分片）、`kb_sharding.py:2268`（知识库覆盖率补漏）、`case_import.py:1046`（历史用例单分片阶段一）。
- **核心规则与方法论**：
  1. **真值优先级铁律与三角对账预言机（`L8-L21`）**：「怎么调」100% 以源码、`code_map`、只读库表与实时探针为准；「测什么」以需求文档 + 业务规则 + 安全与体验基线为准，**严禁白盒顺从洗白 Bug**；冲突走双通道（按正确预期写用例 + `report_spec_conflict`）；交叉断言前端渲染 ↔ 接口响应 ↔ DB 持久化。
  2. **双端均衡、三幕有状态与双漏斗解耦（`L22-L42`）**：存在 Web/H5 时约 **50% Web UI E2E + 50% API/DB/安全/并发**；按 **Act 1**（造富边界实体）→ **Act 2**（组合筛选/通配符/单复数/截断/回退）→ **Act 3**（双标签陈旧 DOM 并发）编排；支持 **API 搭桥**解耦上游阻断与**访客态 vs 已登录态双漏斗**。
  3. **五大高命中业务与前端交互缺陷预言机（`L43-L79`）**：
     - a) 全字段异值写入、刷新回读映射与长文本静默截断（如 300→255）；
     - b) 交互控件状态增量与方向（步进器、滑块、ASC/DESC 排序、移除）；
     - c) 组合筛选、`%`/`_` 通配符搜索、单复数文案与历史回退同步；
     - d) 双标签页陈旧 DOM 与跨角色生命周期冲突；
     - e) 文件上传矩阵（合规 vs `0KB`/非法后缀/超限）与斜杠命名（`scope/name`）/变音字符/日期边界。
  4. **上下文研读、五维覆盖与长链路账实对账（`L80-L107`）**：先读 `.aqa-context/` 并按需派发 `Task` 并行深挖；覆盖 `functional` / `ux` / `unit` / `security` / `integration` 五维及并发竞态；必选跨接口长链路交易与账实对账不变量。
  5. **融合增强（`L128-L140`）**：`L130` 强制要求**开工前阅读 `references/test-master-fusion.md`**（先评审再生成、四分类、不设固定条数、黄金写法、反哺机制）。
- **输出标准与红线约束**：
  - 预期 `id` 严格匹配 `^E\d+$`（`E1..En`）并附具体 `key_values`；
  - 必须提供真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`）以通过落库硬校验；
  - 写操作必须写清 `setup_steps` 与 `teardown_steps`，使用 `data_prefix`（如 `[AQA-TEST]`），严禁修改平台托管账号凭证；
  - 按 `P0–P3` 划分优先级。
  - *注*：`L134` 仍提及当前 `src/` 未实现的 `report_requirement_question`。

#### 附：`skills/test-design/references/` 3 份参考文件

| 文件 | 行数 | 定位与来源 | 核心内容摘要 | 源码核查备注 |
| --- | --- | --- | --- | --- |
| `test-master-fusion.md` | 174 | 吸收 Test-Master 1.4.0 的增强方法学（被 `SKILL.md:130` 直接引用） | 8 章：输入完备性与可测性评审四问 → 先列测试点与追溯矩阵 → 四分类（业务场景/边界/异常/用户习惯）× 方法工具箱 → 黄金写法（`{场景类型}-{模块}_{功能点}_{验证目标}`、步骤预期严格对应、具体前置数据、独立与清理）→ 四类测试数据 → 高频 UX 检查点 → 缺陷/探索/评审反哺机制 → 6 类专项补充与收尾输出模板。 | `L19` 仍提及未实现的 `mcp__aqa__report_requirement_question`。 |
| `golden-case-writing-logic.md` | 152 | 黄金用例编写知识正本（源自历史 Excel 模板） | 11 节（0~10）：按输入文档决定粒度（API/PRD/混合）、`▌ 模块名` 分组与列填充规则、命名与 `TC-{模块}-{NNN}` 编号、每模块覆盖模式、优先级、步骤与预期（列 U~AH）严格 1:1（含 `SystemExit` 门禁说明 `L137`）、前置条件写具体数据并在步骤预期引用、安全测试必选类别。 | `L4` 含 Windows 本机路径；`L5` 引用不存在的 `case-template-format.md`。 |
| `ux-test-case-knowledge.md` | 247 | UX 用户体验测试知识库（源于历史问题台账） | 集成规则 + 五大类检查点（一、交互与流程 `1.1~1.13`；二、视觉与界面 UI `2.1~2.10`；三、内容与文案 `3.1~3.11`；四、可用性 `4.1~4.3`；五、权限与登录 `5.1`）+ 覆盖规则 + 沉淀回写模板。 | `L6, L29` 引用不存在的 `test-workflow-knowledge.md`；`L31` 标题写「10 个检查点」，实列 `1.1~1.13`（**13** 条），五大类实共 **38** 条。 |

---

### 3.2 `case-review`

- **主文件**：`skills/case-review/SKILL.md`（57 行，无 `references/`）
- **Frontmatter（`L1-L4`）**：
  - `name`: `case-review`
  - `description`: `以红蓝对抗 Critic 架构师视角，依托 .aqa-context/ 全量原生项目上下文、源码 code_map、只读库画像与原型图视觉核查，强制审计 Web UI vs API 端面覆盖均衡度，逐条挑刺修订、淘汰无效项、补齐高命中前端与业务漏测场景并严守紧凑 JSON 防截断规范。用例评审工作流与用例设计内嵌对抗闭环使用。`
- **适用场景与调用方**：`design.py:433`（阶段二 Critic）、`kb_sharding.py:1711`（逐分片 Critic）、`case_import.py:1193`（单分片阶段二 Critic）、`review.py:607`（独立评审）。
- **核心规则与方法论**：
  1. **角色定位与六大拦截目标（`L8-L16`）**：独立蓝军 Critic，拦截①白盒顺从洗白 Bug、②后端 API 偏科失衡、③需求/原型/规则/权限/状态机/五大预言机漏测、④接口/路由/参数/库表/枚举/`trace` 幻觉、⑤非标预期 ID/缺 `key_values`/缺清理/触碰托管账号、⑥账号与 `account_data_map.md` 错配/伪 BOLA/重复空洞草稿。
  2. **`.aqa-context/` 核查流程（`L17-L25`）**：读取 `review_input.json` 与 `INDEX.md`，结合源码、库表与原型图核验，支持 `Task` 并行对抗审查。
  3. **必查九大红线（`L26-L47`）**：Web UI 占比不足 **40%~50%** 时必须通过 `needs_revision` 升级并在 `missing_scenarios` 补齐；反白盒顺从；`^E\d+$`；`trace` 真实性；账号保护；清理闭环；去重；优先级校准；漏测补齐。
- **输出标准与红线约束**：
  - `submit_review` 紧凑防截断规范（`L48-L57`）：`summary` 控制在 **3~5 句**，每条 `items` 的 `issues`/`suggestion` 精炼为 **1~2 句**，适配 **40~50+** 条批量评审 JSON 零截断；
  - `verdict` 三态：`pass` / `needs_revision`（附全字段 `revised`） / `reject`（淘汰重复/无效项）。

---

### 3.3 `pytest-script`

- **主文件**：`skills/pytest-script/SKILL.md`（355 行，无 `references/`）
- **Frontmatter（`L1-L4`）**：
  - `name`: `pytest-script`
  - `description`: `基于 .aqa-context/ 全量项目源码/code_map/库表画像/参考脚本与实时探针（probe_api / probe_ui_page / inspect_image），把已锁定测试用例编写为兼具 Playwright Web UI E2E + 灰盒 API 搭桥与访客/登录双漏斗 + 双标签陈旧 DOM 并发 + API/DB 三角对账、双跑幂等的可重放 pytest 自动化脚本，并通过三态门禁提交。脚本生成与失败自愈使用。`
- **适用场景与调用方**：`scripting.py:601`（脚本生成）、`execution.py:1099`（失败根因诊断与受控自愈）。
- **核心规则与方法论**：
  1. **不可突破的六大铁律（`L8-L31`）**：①锁定预期 100% 保真与 AST 反永真/防混入 `200` 守卫；②禁纯 `api()` 偷换被测 Web UI，善用灰盒 API 搭桥解耦前置与双漏斗；③禁 `skip`/`xfail`/`try-except` 吞异常与 0 执行假通过；④连续双跑幂等门禁（`script_idempotency_runs=2`）；⑤不碰明文凭证、库表只读、禁直接运行 pytest、禁 `time.sleep`；⑥托管账号零破坏红线。
  2. **先探测再编码与夹具速查表（`L32-L53`）**：先查 `.aqa-context/` 与 `probe_api`/`probe_ui_page`/`query_readonly_db`；提供 `page_as`、`api`、`db.query/scalar`、`aqa.unique`、`aqa.register_cleanup`（LIFO 逆序）、`aqa.race_burst`、`check`、`check_ui` 速查。
  3. **6 套标准代码范式（`L54-L337`）**：
     - 范式 1（`L56`）：兼容 `/#/...` Hash 路由与常规路由 + 无 `time.sleep` 确定性就绪等待；
     - 范式 2（`L96`）：多字段异值写入 → 整页刷新回读 → 长文本防静默截断与 DB 三角映射校验；
     - 范式 3（`L156`）：步进器状态增量、`<select>` 异常选项审计与 `ASC`/`DESC` 真实排序方向验证；
     - 范式 4（`L205`）：托管账号零破坏保护（注册一次性 `[AQA-TEST]` 临时用户测改密/锁定/注销）；
     - 范式 5（`L255`）：灰盒 API 搭桥穿透上游阻断 + 下游文件上传矩阵（`.pdf` 放行 vs `0KB` 拦截）；
     - 范式 6（`L299`）：未登录访客态结算向导漏斗（`page_as(None)`）与双标签陈旧 DOM 并发冲突验证。
  4. **幂等最佳实践与失败自愈规则（`L338-L355`）**：动态列表断言、`Decimal` 金额、并发竞态，以及自愈时不得改动断言操作符/预期 ID/期望值。
- **输出标准与红线约束**：
  - 经 `mcp__aqa__run_tests` 实跑后，通过 `mcp__aqa__save_verified_script` 提交三态结论：`passed` / `product_defect` / `unverified`（仅限环境彻底不可达）。
  - *注*：`L349` 括号内仍提及旧 CLI 文件模式工具 `mcp__aqa__submit_script`。

---

### 3.4 `triage`

- **主文件**：`skills/triage/SKILL.md`（101 行，无 `references/`）
- **Frontmatter（`L1-L4`）**：
  - `name`: `triage`
  - `description`: `基于 .aqa-context/ 全量项目上下文、主运行与多次隔离复现证据（http.jsonl / db.jsonl / screenshot / dom / outcomes.json / frontend_invariants.jsonl）、UI↔API↔DB 三角对账、业务优先一洞一单精准路由归因铁律与公开读接口防误报校验，对失败测试做精准根因诊断并执行双跑幂等自愈。测试执行与失败诊断工作流使用。`
- **适用场景与调用方**：`execution.py:1099`（失败根因诊断与受控自愈，与 `pytest-script` 联合加载）。
- **核心规则与方法论**：
  1. **诊断输入与四类结论（`L8-L22`）**：主运行 + `repro_times` 次隔离重跑（默认总计 3 次）；四类结论：`product_defect` / `script_issue` / `env_issue` / `expectation_outdated`。
  2. **三大核心铁律（`L23-L58`）**：
     - 铁律一：UI ↔ API ↔ DB 三角对账定性（防把前端/状态真 Bug 误判为脚本问题）；
     - 铁律二：一洞一单精准路由归因与业务功能优先（标题 `[Route /路由] 精确症状`，跨端面同根因归并到同一 `repo:file:line`）；
     - 铁律三：BOLA/IDOR 匿名公开可读性二次核验（防误报合法公共读接口）。
  3. **深度根因调查五步法（`L59-L71`）**：`trace_dissection` & `frontend_invariants` → 多轮证据对比 → 视觉比对（`inspect_image`）→ 代码/Git 归因（`git_inspect`）→ 自愈验证。
  4. **缺陷反哺机制（`L78-L101`）**：五维分类标签、双写动作与漏测分析口径。
- **输出标准与红线约束**：
  - Web 平台调用 `mcp__aqa__submit_diagnosis`（`defect_type` 9 类、`severity` 4 级）；`script_issue` 提供 `healed_source_code` 时须通过 AST + `compare_for_heal` + 连续 2 次幂等双跑。
  - *注*：`L76, L92` 仍保留已不存在于 `src/` 的 CLI 文件模式工具名 `mcp__aqa__submit_heal` / `mcp__aqa__record_triage`。

---

### 3.5 `exploration`

- **主文件**：`skills/exploration/SKILL.md`（116 行，无 `references/`）
- **Frontmatter（`L1-L4`）**：
  - `name`: `exploration`
  - `description`: `高交互密度（75%+ 交互动作预算）+ 三幕纵深有状态与双标签陈旧态并发协议（browser_open_second_tab / browser_switch_tab）+ 灰盒漏斗 API 搭桥与访客/登录双漏斗 + 业务优先 DOM/响应式哨兵与 XHR/DB 三角对账驱动的全栈 AI 自主探索手册。发现即确认并按「一洞一单 + 路由症状精准标题」独立提单。自主探索工作流使用。`
- **适用场景与调用方**：`workflows/exploration.py:1553`（自主探索，含 Autopilot Stage 7a 子任务）。
- **核心规则与方法论**：
  1. **最高铁律（`L8-L21`）**：**≥ 75%** 动作必须为真实页面交互（`click`/`click_xy`/`fill`/`select`/`press`/`upload`），`browser_goto` **≤ 25%**；剩余 35%+ 步数且有未测场景不得早收工；UI 人设（`flow_walker`/`ux_inspector`/`boundary_breaker`）禁大量通读后端源码，**90%+** 轮次投入浏览器交互；锚定专属功能域与业务优先。
  2. **工具箱（`L22-L37`）**：分层快照/SoM/哨兵、双标签 3 工具（`browser_open_second_tab`/`switch_tab`/`close_tab`）、移动端 `390x844` 响应式探针、操作与灰盒工具。
  3. **核心战术一：三幕狩猎协议（`L38-L68`）**：Act 1 构造富边界实体 → Act 2 筛选/排序/搜索保持、单复数、静默截断与历史同步 → Act 3 4 步双标签陈旧态并发攻击。
  4. **核心战术二：API 搭桥与访客/登录双漏斗（`L69-L83`）**：上游阻断先上报再 `probe_api` 搭桥继续测下游；结算/入驻同时覆盖已登录与访客内联登录。
  5. **高捕获率预言机与哨兵告警处置清单（`L84-L104`）**：破图/隐藏卡片图/空按钮、脏占位符/裸 i18n、控件增量/排序/表单回读、导航错链/表头重复/`390x844` 碰撞、三角对账/公开读防误报/可选 WCAG。
- **输出标准与红线约束**：
  - 一洞一单精准标题（`L105-L116`）：`[Route /具体路由] 具体控件与精确症状`，严禁多洞混报；当场实证后立即调 `report_finding`（平台强制落为 `pending_confirm`、`repro_count=1`）并按需调 `propose_test_case`；严守托管账号零破坏红线。

---

## 4. 提示词分层架构与组装流水线

### 4.1 端到端组装流程图

```mermaid
flowchart TD
    subgraph L_SYS["AgentTask 系统与项目层"]
        PRESET["L0: Claude Code 预设提示\npreset='claude_code'"]
        WF_BASE["工作流内联 base_system\n或 preferred_attr"]
        COMPOSE{"_compose_workflow_system_append\npreferred_attr 命中?"}
        PREF_CONST["prompts.{attr}\n已内嵌 FULLSTACK_QA_PHILOSOPHY\n直接覆盖 base_system"]
        APPEND_PHIL["base_system + '\\n\\n' +\nFULLSTACK_QA_PHILOSOPHY"]
        SHARD_SYS["特例: case_import 多分片\n_SHARD_SYSTEM_APPEND\n跳过 compose 函数"]
        CLAUDE_MD["L2: work/CLAUDE.md\nrender_claude_md() 生成\n项目概况 + 真值铁律 + 安全底线"]
    end

    subgraph L_CTX["技能与上下文目录层"]
        SKILL_COPY["L3: work/.claude/skills/{name}/\n_prepare_workdir 整目录拷贝\nsetting_sources=['project']"]
        SKILL_TOOL["SDK 注入 Skill('{name}')\n注意: Read 读 .claude/ 被 Hook 拦截"]
        AQA_CTX["L4: work/.aqa-context/\nProjectContextHub 物化 15 步\nINDEX.md / code_map / db / rules / repos"]
        MCP_SCHEMA["MCP 工具描述与 JSON Schema\n12 通用 + 工作流专属工具"]
    end

    subgraph L_USR["用户提示与运行时反馈层"]
        UPSTREAM["上游透传片段\nregression_prompt / Autopilot shard_prompt\n/ exploration charter"]
        MANDATE["条件指令片段\n_build_web_ui_e2e_design_mandate\n_build_web_ui_e2e_script_mandate\n_build_mode_guidance / PERSONA_PROMPTS"]
        USR_PROMPT["L5: AgentTask.prompt\n任务目标 + 导航 + 约束"]
        RT_FB["运行时动态反馈\nCORE_QA_ORACLES_GUIDE\nInteraction Coach / Sentinel Block"]
    end

    subgraph L_DIR["直连 LLM 旁路 (非 AgentTask)"]
        DIR_CALL["parser._parse_image\ntools.inspect_image\nauth._plan_login_with_llm\ncockpit.test_model_connection"]
        DIR_MSG["单轮 user 消息\n无 system 提示 / 无 Skill / 无工具"]
    end

    CLI["ClaudeSDKClient 会话\nrunner.py:528-584"]
    PROXY["services/provider-proxy\nPOST /v1/messages"]

    WF_BASE --> COMPOSE
    COMPOSE -- "是 (6 处)" --> PREF_CONST
    COMPOSE -- "否 (8 处)" --> APPEND_PHIL
    PRESET --> CLI
    PREF_CONST --> CLI
    APPEND_PHIL --> CLI
    SHARD_SYS -- "2 处" --> CLI
    CLAUDE_MD --> CLI
    SKILL_COPY --> SKILL_TOOL --> CLI
    AQA_CTX --> CLI
    MCP_SCHEMA --> CLI
    UPSTREAM --> USR_PROMPT
    MANDATE --> USR_PROMPT
    USR_PROMPT --> CLI
    RT_FB --> CLI
    CLI --> PROXY
    DIR_CALL --> DIR_MSG --> PROXY
```

### 4.2 分层优先级与生效规则

| 层级 | 载体 / 注入方式 | 覆盖范围 | 优先级与覆盖说明 |
| --- | --- | --- | --- |
| **L0** | `system_prompt.preset = "claude_code"`（`runner.py:528`） | 全部 16 处 `AgentTask` | SDK 内置底层代码代理系统提示。 |
| **L1** | `system_prompt.append`（`task.system_append`） | 全部 16 处 `AgentTask` | 6 处被 `preferred_attr` 覆写为 `prompts.py` 常量；8 处为 `base_system` + `FULLSTACK_QA_PHILOSOPHY`；2 处（`case_import` 多分片）为独立 `_SHARD_SYSTEM_APPEND`。 |
| **L2** | `work/CLAUDE.md`（`render_claude_md`，`runner.py:488`） | 全部 16 处 `AgentTask` | 经 `setting_sources=["project"]` 加载，承载项目概况、真值优先级铁律、`Task` 并行规范与 4 条安全底线。 |
| **L3** | `work/.claude/skills/<name>/`（`runner.py:445-450, 541`） | 11 处 `skills` 非空的 `AgentTask` | 按工作流白名单拷贝并注入 `Skill(<name>)`；`rule_extraction`（3 处）与 `case_import` 多分片（2 处）未加载。 |
| **L4** | `work/.aqa-context/` + `mcp__aqa__*` Schema | 全部 16 处 `AgentTask` | 承载无截断业务资产与落库/执行硬约束；工具 JSON Schema 在每次调用时约束输出结构。 |
| **L5** | `task.prompt` + 运行时工具返回反馈 | 全部 16 处 `AgentTask` | 注入当次任务目标、模式指导、Web UI E2E 强制配比、人设提示与分片清单；探索阶段在快照 JSON 中追加预言机/教练/哨兵反馈。 |
| **旁路** | 直连 `POST /v1/messages`（4 处） | `vision` / `ai_login` / `ping` | **无 `system` 提示、无 `CLAUDE.md`、无 Skill、无工具**，仅发送单轮 `role="user"` 消息；均经 HMAC `aqa1.*` 任务 token 鉴权。 |

---

## 5. 完整提示词全景清单（按模块分组）

> **统计口径**：总索引表共收录 **48 条**提示词条目（`P-01` ~ `P-48`），其中 **45 条生效中/透传**、**3 条未接线遗留**（`P-09` ~ `P-11`）。其中 `P-45` 在 5.7 节展开为 5 类独立角色人设，`P-48` 涵盖 Autopilot 向下游透传的 8 个内联模板/片段；另在 5.2 节单列 6 处因 `preferred_attr` 命中而被运行时丢弃的兜底 `base_system` 字符串。

### 总索引表

| 编号 | 符号名 / 名称 | 类型 | 所属模块 | 状态 | 文件与行号 |
| --- | --- | --- | --- | --- | --- |
| `P-01` | `FULLSTACK_QA_PHILOSOPHY` | `System` | 公共底座 | 生效中 | `src/aqa/agent/prompts.py:8-29` |
| `P-02` | `CASE_IMPORT_DESIGN_SYSTEM` | `System` | 公共底座 / `case_import` | 生效中 | `src/aqa/agent/prompts.py:44-55` |
| `P-03` | `CASE_REVIEW_SYSTEM` | `System` | 公共底座 / `case_review` | 生效中 | `src/aqa/agent/prompts.py:57-64` |
| `P-04` | `EXPLORATION_SYSTEM` | `System` | 公共底座 / `exploration` | 生效中 | `src/aqa/agent/prompts.py:78-90` |
| `P-05` | `_compose_workflow_system_append` | `System` | 公共底座（构造函数） | 生效中 | `src/aqa/workflows/runtime_bridge.py:55-64` |
| `P-06` | `_build_web_ui_e2e_design_mandate` | `User` | 公共底座（片段构造） | 生效中 | `src/aqa/workflows/runtime_bridge.py:614-666` |
| `P-07` | `_build_web_ui_e2e_script_mandate` | `User` | 公共底座（片段构造） | 生效中 | `src/aqa/workflows/runtime_bridge.py:695-717` |
| `P-08` | `render_claude_md`（`work/CLAUDE.md`） | `CLAUDE.md` | 公共底座 | 生效中 | `src/aqa/agent/runner.py:365-438` |
| `P-09` | `CASE_DESIGN_SYSTEM` | `System` | 公共底座（遗留） | **未接线** | `src/aqa/agent/prompts.py:31-42` |
| `P-10` | `SCRIPT_GENERATION_SYSTEM` | `System` | 公共底座（遗留） | **未接线** | `src/aqa/agent/prompts.py:66-76` |
| `P-11` | `FAILURE_TRIAGE_SYSTEM` | `System` | 公共底座（遗留） | **未接线** | `src/aqa/agent/prompts.py:92-102` |
| `P-12` | `_parse_image` 原型图解析提示 | `Direct LLM` | 文档解析 (`ingest`) | 生效中 | `src/aqa/ingest/parser.py:507-510` |
| `P-13` | `inspect_image` 视觉审查提示 | `Direct LLM` | 通用 MCP 工具 | 生效中 | `src/aqa/agent/tools.py:704-706` |
| `P-14` | 规则提炼单分片 `base_system` | `System` | `rule_extraction` | 生效中 | `src/aqa/workflows/rules.py:352-355` |
| `P-15` | 规则提炼单分片 `prompt` | `User` | `rule_extraction` | 生效中 | `src/aqa/workflows/rules.py:323-344` |
| `P-16` | 规则分片 `base_system` | `System` | `rule_extraction` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:540-542` |
| `P-17` | 规则分片 `shard_prompt` | `User` | `rule_extraction` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:519-532` |
| `P-18` | 规则补漏 `base_system` | `System` | `rule_extraction` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:726-728` |
| `P-19` | 规则补漏 `gap_prompt` | `User` | `rule_extraction` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:708-718` |
| `P-20` | 用例设计阶段一 `base_system` | `System` | `case_design` | 生效中 | `src/aqa/workflows/design.py:303-305` |
| `P-21` | 用例设计阶段一 `prompt` | `User` | `case_design` | 生效中 | `src/aqa/workflows/design.py:252-294` |
| `P-22` | 基线核心回归 `regression_prompt` | `User` | `case_design` (API 路由) | 生效中 | `src/aqa/api/routers/test_cases.py:1146-1154` |
| `P-23` | 用例设计阶段二 `critic_prompt` | `User` | `case_review` (`design`) | 生效中 | `src/aqa/workflows/design.py:407-419` |
| `P-24` | 知识库用例分片 `base_system` | `System` | `case_design` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:1877-1879` |
| `P-25` | 知识库用例分片 `shard_prompt` | `User` | `case_design` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:1850-1869` |
| `P-26` | 知识库分片 Critic `critic_prompt` | `User` | `case_review` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:1680-1697` |
| `P-27` | 知识库用例补漏 `base_system` | `System` | `case_design` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:2263-2265` |
| `P-28` | 知识库用例补漏 `gap_prompt` | `User` | `case_design` (`kb_sharding`) | 生效中 | `src/aqa/workflows/kb_sharding.py:2238-2255` |
| `P-29` | `_SHARD_SYSTEM_APPEND` | `System` | `case_import`（多分片） | 生效中 | `src/aqa/workflows/case_import.py:758-767` |
| `P-30` | `_build_mode_guidance` | `User` | `case_import`（片段构造） | 生效中 | `src/aqa/workflows/case_import.py:665-688` |
| `P-31` | 历史用例多分片 `s_prompt` | `User` | `case_import`（多分片） | 生效中 | `src/aqa/workflows/case_import.py:822-841` |
| `P-32` | 历史用例多分片 `gap_prompt` | `User` | `case_import`（多分片补漏） | 生效中 | `src/aqa/workflows/case_import.py:905-919` |
| `P-33` | 历史用例单分片 `prompt` | `User` | `case_import`（单分片） | 生效中 | `src/aqa/workflows/case_import.py:1016-1032` |
| `P-34` | 历史用例单分片 `critic_prompt` | `User` | `case_review` (`case_import`) | 生效中 | `src/aqa/workflows/case_import.py:1158-1179` |
| `P-35` | 独立用例评审 `prompt` | `User` | `case_review` (`review`) | 生效中 | `src/aqa/workflows/review.py:572-592` |
| `P-36` | 脚本生成 `base_system` | `System` | `script_generation` | 生效中 | `src/aqa/workflows/scripting.py:596-598` |
| `P-37` | 脚本生成 `prompt`（含 `mode_hint`） | `User` | `script_generation` | 生效中 | `src/aqa/workflows/scripting.py:574-588` |
| `P-38` | 失败诊断 `base_system` | `System` | `failure_triage` | 生效中 | `src/aqa/workflows/execution.py:1094-1096` |
| `P-39` | 失败诊断 `prompt` | `User` | `failure_triage` | 生效中 | `src/aqa/workflows/execution.py:1068-1086` |
| `P-40` | `_plan_login_with_llm` 登录规划 | `Direct LLM` | `ai_login` (`runtime/auth`) | 生效中* | `src/aqa/runtime/auth.py:383-398` |
| `P-41` | `test_model_connection` 探活提示 | `Direct LLM` | `ping` (API 路由) | 生效中 | `src/aqa/api/routers/cockpit_evolution.py:894-896` |
| `P-42` | 自主探索 `route_guide_section` | `User` | `exploration`（片段） | 生效中 | `src/aqa/workflows/exploration.py:1490-1498` |
| `P-43` | 自主探索主 `prompt` | `User` | `exploration` | 生效中 | `src/aqa/workflows/exploration.py:1500-1515` |
| `P-44` | `CORE_QA_ORACLES_GUIDE` | `User` | `exploration`（快照指导） | 生效中** | `src/aqa/exploration.py:56-72` |
| `P-45` | `PERSONA_PROMPTS`（5 类人设） | `Persona` | `exploration` | 生效中 | `src/aqa/exploration.py:74-136` |
| `P-46` | `_update_action_coaching` | `User` | `exploration`（运行时反馈） | 生效中 | `src/aqa/exploration.py:633-688` |
| `P-47` | `format_sentinel_block` | `User` | `ui_perception`（运行时反馈） | 生效中 | `src/aqa/runtime/ui_perception.py:1900-1930` |
| `P-48` | Autopilot 下游透传模板组（8 项） | `User` | `full_auto` (`autopilot`) | 生效中*** | `src/aqa/workflows/autopilot.py:118-121, 1174-1393, 1497-1539, 2449-2457` |

> \* `P-40` 在独立 pytest 子进程中因缺少 `AQA_PROXY_URL`/`AQA_TASK_TOKEN_SECRET` 静默降级启发式登录。  
> \*\* `P-44` 仅在 `action == "start"` 且 `self.persona` 为空时注入首步快照 `qa_oracles_guide`。  
> \*\*\* `P-48` 自身不直调 LLM，仅拼装为 `custom_prompt` 或 `charter` 透传给 `run_case_design` / `run_exploration`。

---

### 5.1 公共底座与共享提示词

#### `P-01` `FULLSTACK_QA_PHILOSOPHY`
- **位置**：`src/aqa/agent/prompts.py:8-29`
- **调用方与触发条件**：直接以 f-string 嵌入同文件其余 6 个常量（`P-02`~`P-04`、`P-09`~`P-11`）；并在 `_compose_workflow_system_append` 未命中 `preferred_attr` 时自动去重追加到 8 处工作流 `base_system` 后。
- **动态注入变量**：无。
- **核心设计规则 / 约束**：定义「全栈质量猎手（Full-Stack Business & UX Bug Hunter）」5 大准则：① UI ↔ API ↔ DB 三角对账预言机（防空态/空白 `<canvas>`/`"0.00"`/脏占位符/裸 i18n、字段互换、300→255 静默截断、非原子后置 500 脏提交）；② 三幕纵深有状态与双标签陈旧态狩猎协议（Act 1 富边界实体含 `scope/name`、`50+`/`300+` 字符、草稿态、变音符/引号/`&`；Act 2 组合筛选 + `%`/`_` 通配符 + 状态标签保持 + `count==1` 单复数 + 回退同步；Act 3 双标签陈旧 DOM 并发）；③ 灰盒 API 搭桥与访客/登录双漏斗；④ Web/H5 ~50% UI E2E + ~50% API 双端均衡、`^E\d+$`、40~50+ 批每条精炼为 1~2 句防截断；⑤ 业务优先、反白盒顺从、一洞一单精准标题、公开读接口防误报。
- **期望输出格式 / Schema**：无独立输出，作为系统级行为准则嵌入。
- **关键原文摘录**（`L10, L28`）：
  > `绝不轻信单一 HTTP 200 或单一前端 Toast 提示，必须交叉核验 前端实际渲染（DOM/Canvas/表单回显）↔ 接口实际返回（XHR/HTTP 响应体）↔ 数据库真实落库（只读 SQL） 三者一致性`  
  > `标题必须采用 [Route <具体路由>] <具体控件/字段 + 精确症状> 格式`

#### `P-02` `CASE_IMPORT_DESIGN_SYSTEM`
- **位置**：`src/aqa/agent/prompts.py:44-55`
- **调用方与触发条件**：`src/aqa/workflows/case_import.py:1040-1043`（单分片历史用例转化阶段一，`preferred_attr="CASE_IMPORT_DESIGN_SYSTEM"`，覆写内联 `base_system`）。
- **动态注入变量**：模块加载时嵌入 `{FULLSTACK_QA_PHILOSOPHY}`。
- **核心设计规则 / 约束**：先读 `test-design` 技能与 `.aqa-context/imported_cases/legacy_cases.md`；忠实意图 + 纠偏脏字段（忽略错位 `描述`）；手工操作（cURL/Postman/肉眼查看）→ 平台原生托管账号与端面步骤；补齐非破坏性 `setup_steps`/`teardown_steps` 与 `data_prefix`；模糊预期 → 客观可断言 `E1..En`（含 `check` 与 `key_values`）；强血缘溯源（`source_legacy_codes` + `trace` + `rule_codes`）；盯紧 `remaining_uncovered_legacy`。
- **期望输出格式 / Schema**：调用 `mcp__aqa__save_test_cases`（导入版）；冲突调 `mcp__aqa__report_spec_conflict`。
- **关键原文摘录**（`L52`）：
  > `关注 mcp__aqa__save_test_cases 工具返回的 remaining_uncovered_legacy，确保导入用例零遗漏转化`

#### `P-03` `CASE_REVIEW_SYSTEM`
- **位置**：`src/aqa/agent/prompts.py:57-64`
- **调用方与触发条件**：4 处（均传 `preferred_attr="CASE_REVIEW_SYSTEM"`）：`design.py:429`、`kb_sharding.py:1707`、`case_import.py:1189`、`review.py:603`。
- **动态注入变量**：`{FULLSTACK_QA_PHILOSOPHY}`。
- **核心设计规则 / 约束**：独立红蓝对抗测试评审架构师；先读 `case-review` 技能；审计端面覆盖均衡度与三幕纵深完备度（缺失写入 `missing_scenarios`）；`revised` 与 `missing_scenarios` 预期严格 `^E\d+$`；精炼防截断。
- **期望输出格式 / Schema**：调用 `mcp__aqa__submit_review`。
- **关键原文摘录**（`L61`）：
  > `submit_review 中每条 items 的 issues/suggestion 务必精炼为 1~2 句核心结论，确保 40~50+ 条批量评审 JSON 紧凑零截断。`

#### `P-04` `EXPLORATION_SYSTEM`
- **位置**：`src/aqa/agent/prompts.py:78-90`
- **调用方与触发条件**：`src/aqa/workflows/exploration.py:1523-1526`（`preferred_attr="EXPLORATION_SYSTEM"`）。
- **动态注入变量**：`{FULLSTACK_QA_PHILOSOPHY}`。
- **核心设计规则 / 约束**：先读 `exploration` 技能；75%+ 交互动作预算铁律（禁连续 `goto` 与通读后端源码）；三幕狩猎协议（Act 1/2/3）；灰盒 API 搭桥与访客/登录双漏斗；业务优先哨兵审计与一洞一单精准提单。
- **期望输出格式 / Schema**：多轮浏览器与 MCP 工具调用；缺陷逐一调 `report_finding`。
- **关键原文摘录**（`L81, L87`）：
  > `将至少 75% 的浏览器步数投入真实状态变更与控件交互（click、fill、select、press、upload）`  
  > `每一个独立缺陷必须单独调用一次 report_finding，标题统一采用 [Route /具体路由] 具体控件与精确症状，严禁多洞混报！`

#### `P-05` `_compose_workflow_system_append`
- **位置**：`src/aqa/workflows/runtime_bridge.py:55-64`
- **调用方与触发条件**：全仓 14 处 `AgentTask`（除 `case_import.py` 多分片 2 处外）。
- **动态注入变量**：`base_system: str`、`preferred_attr: str = ""`。
- **核心设计规则 / 约束**：**覆盖而非合并**——若 `preferred_attr` 非空且在 `aqa.agent.prompts` 中存在非空属性，直接 `return preferred`（完全丢弃 `base_system`）；否则若 `FULLSTACK_QA_PHILOSOPHY` 未出现在 `base_system` 中，返回 `f"{base_system.rstrip()}\n\n{phil}"`。
- **期望输出格式 / Schema**：拼装后的 `system_append` 字符串。
- **关键原文摘录**（`L57-L60`）：
  ```python
  if preferred_attr:
      preferred = str(getattr(_agent_prompts, preferred_attr, "") or "").strip()
      if preferred:
          return preferred
  ```

#### `P-06` `_build_web_ui_e2e_design_mandate`
- **位置**：`src/aqa/workflows/runtime_bridge.py:614-666`
- **调用方与触发条件**：8 处：`design.py:263, 406`、`kb_sharding.py:1679, 1779`、`case_import.py:680, 1164`（仅 `expand_from_seeds`）、`review.py:580`、`autopilot.py:2425`。`ui_surfaces` 为空时返回 `""`。
- **动态注入变量**：`ui_surfaces`（推导 `primary_code` 与 `surface_desc`）、`stage`（`case_design` / `case_design_shard` / `case_review`）、`shard_routes`（最多取 15 条，仅非 `case_review` 阶段拼接 `route_hint`）。
- **核心设计规则 / 约束**：强制 **45%–50%+ 浏览器 UI E2E**（`surfaces` 含 `primary_code` 且 `kinds` 含 `"ui"`）；要求覆盖 5 类场景：①表单写入→保存→刷新逐字段回读；②列表搜索/筛选/排序方向与组合筛选保持；③购物车/步进器/滑块/计数器增量与 API/DB 对账；④多步向导与错误 Toast vs DB 副作用一致性；⑤文件上传边界类型校验（0 字节/不支持扩展名）；预期编号 `^E\d+$`。`stage == "case_review"` 时改为统计 `review_input.json` 占比并用 `missing_scenarios`/`revised` 补齐。
- **期望输出格式 / Schema**：Markdown 指令块（插入用户提示词）。
- **关键原文摘录**（`L657`）：
  > `至少 45%–50% 的设计用例必须为真实浏览器端到端（Web UI E2E）交互用例（显式标记 surfaces: ["{primary_code}"] 且 kinds 包含 "ui"）`

#### `P-07` `_build_web_ui_e2e_script_mandate`
- **位置**：`src/aqa/workflows/runtime_bridge.py:695-717`（配套判定 `_is_web_ui_e2e_case`，`L669-692`）
- **调用方与触发条件**：`src/aqa/workflows/scripting.py:570`。当 `script_kind != "regression_api"` 且 `_is_web_ui_e2e_case` 为真（存在 UI 端，且 `kinds` 含 `ui`、或存在 `check=="ui"`、或 `dimension=="ux"`、或首 `surface` 为 UI 且不含 `api`、或标题/步骤/预期命中 `_WEB_UI_CASE_HINT_RE`）时注入。
- **动态注入变量**：`tc`（`surfaces`、`actor`）、`ui_surfaces`（推导 `picked_surface` 与 `login_call`：`page = page_as("<actor|None>", base="<surface>")`）。
- **核心设计规则 / 约束**：强制真实 Playwright E2E，先 `probe_ui_page` 获取稳定选择器，真实 DOM 操作并做 UI ↔ API ↔ DB 三角验证。
- **期望输出格式 / Schema**：Markdown 指令块（追加到脚本生成用户提示词）。
- **关键原文摘录**（`L714`）：
  > `严禁绕过浏览器 UI 用纯 api() HTTP 请求替代用户的页面访问、表单输入、按钮点击、筛选排序、向导推进或文件上传步骤！`

#### `P-08` `render_claude_md`（`work/CLAUDE.md`）
- **位置**：`src/aqa/agent/runner.py:365-438`
- **调用方与触发条件**：`src/aqa/agent/runner.py:488`（每次 `run_agent` 均写入 `work/CLAUDE.md`，经 `setting_sources=["project"]` 加载）。
- **动态注入变量**：`project`（`name`、`id`、`description`、`repos`、`base_urls`、`data_prefix`、`accounts`、`databases`、`knowledge_files`）、`workflow`、`context_manifest`（`counts`、`repos`、`code_map`、`databases`、`total_files`、`total_bytes`）。
- **核心设计规则 / 约束**：展示 `.aqa-context/` 全量挂载概况（无 `context_manifest` 时完整内联 `project.knowledge_files`，`L415-419`）、只读仓、环境 URL、账号公开视图、只读库清单；末尾固定 3 段：真值优先级铁律（`L423-426`）、`Task` 受控子智能体并行深挖规范（`L428-430`）、4 条安全底线（代码仓只读、数据库只读、凭证密钥永不可见、禁 `curl/wget/ssh/docker/sudo` 及白名单外外联，全程中文，`L432-436`）。
- **期望输出格式 / Schema**：Markdown 文件 `work/CLAUDE.md`。
- **关键原文摘录**（`L425`）：
  > `绝不允许顺从有缺陷的源码改弱预期（例如源码漏写 @PreAuthorize 时绝不能把预期写成 200）。`

> **补充（非提示词载体）**：`src/aqa/context/hub.py:1761-1789` 生成静态导航 `.aqa-context/INDEX.md`（含真值优先级铁律与阅读顺序）；`services/provider-proxy/src/translator/anthropic-chat-translator.ts:662-671` 在主模型 `supports_vision=false` 时将 `tool_result` 图片替换为 `"[image omitted in tool result: 当前主模型未开启 supports_vision，请调用 mcp__aqa__inspect_image 查看或比对该图片]"`。

---

### 5.2 未接线/遗留提示词常量

以下 3 个常量定义于 `src/aqa/agent/prompts.py`，**当前 `src/` 中均无任何调用方**（对应工作流调用 `_compose_workflow_system_append` 时未传 `preferred_attr`），且包含已废弃或仅属旧 CLI 模式的工具名：

#### `P-09` `CASE_DESIGN_SYSTEM`（未接线）
- **位置**：`src/aqa/agent/prompts.py:31-42`
- **未生效原因**：`design.py:303` 与 `kb_sharding.py:1877, 2263` 均未传 `preferred_attr="CASE_DESIGN_SYSTEM"`。
- **动态注入变量**：`{FULLSTACK_QA_PHILOSOPHY}`。
- **核心约束与废弃工具**：要求先读 `.claude/skills/test-design/SKILL.md`、双端均衡 50%/50%、访客/登录双漏斗、用 `query_readonly_db` 核实数据、`E1..En` + `key_values`。`L36` 引用了 `src/` **未实现**的 `mcp__aqa__save_test_points` 与 `mcp__aqa__report_requirement_question`。
- **期望输出**：中文简短总结（编号+标题+端面/疑问/冲突/未覆盖）。
- **关键原文摘录**（`L36`）：
  > `测试点只能通过 mcp__aqa__save_test_points 保存；需求歧义通过 mcp__aqa__report_requirement_question 上报`

#### `P-10` `SCRIPT_GENERATION_SYSTEM`（未接线）
- **位置**：`src/aqa/agent/prompts.py:66-76`
- **未生效原因**：`scripting.py:596` 未传 `preferred_attr="SCRIPT_GENERATION_SYSTEM"`。
- **动态注入变量**：`{FULLSTACK_QA_PHILOSOPHY}`；`L73` 含双花括号 `{{max_rounds}}`，f-string 求值后为**未被格式化**的字面量 `{max_rounds}`（对应 `RuntimeSettings.script_max_rounds = 8`，`src/aqa/config.py:264` 亦无调用方读取）。
- **核心约束与废弃工具**：锁定预期不可削弱、禁纯接口偷换 UI、善用 `page_as(...)` 与 API 搭桥、托管账号红线、禁直接跑 pytest。`L72` 引用了已废弃/CLI 工具名 `mcp__aqa__submit_script`（平台实际挂载 `mcp__aqa__save_verified_script`）。
- **关键原文摘录**（`L72-L73`）：
  > `最终必须调用一次 mcp__aqa__submit_script（或平台挂载的提交工具）。` / `修改脚本最多 {max_rounds} 轮`

#### `P-11` `FAILURE_TRIAGE_SYSTEM`（未接线）
- **位置**：`src/aqa/agent/prompts.py:92-102`
- **未生效原因**：`execution.py:1094` 未传 `preferred_attr="FAILURE_TRIAGE_SYSTEM"`。
- **动态注入变量**：`{FULLSTACK_QA_PHILOSOPHY}`。
- **核心约束与废弃工具**：四分类诊断、三角对账、业务优先一洞一单、公开读接口防误报、先自愈再提交。`L95, L98` 引用了旧 CLI 工具名 `mcp__aqa__record_triage` 与 `mcp__aqa__submit_heal`（平台实际挂载 `mcp__aqa__submit_diagnosis`）。
- **关键原文摘录**（`L98`）：
  > `复制原脚本到工作目录修改 → mcp__aqa__run_tests 验证 → mcp__aqa__submit_heal（断言操作符、规范预期编号 E1..En 与期望值绝不允许改动）。`

#### 附：废弃/旧 CLI 工具名与当前平台工具对照

| 废弃 / 旧 CLI 工具名 | 出现位置 | 当前平台实际挂载工具 |
| --- | --- | --- |
| `mcp__aqa__save_test_points` | `prompts.py:36` | `mcp__aqa__save_test_cases` |
| `mcp__aqa__report_requirement_question` | `prompts.py:36`、`skills/test-design/SKILL.md:134`、`skills/test-design/references/test-master-fusion.md:19` | **无**（仅 `mcp__aqa__report_spec_conflict`） |
| `mcp__aqa__submit_script` | `prompts.py:72`、`skills/pytest-script/SKILL.md:349` | `mcp__aqa__save_verified_script` |
| `mcp__aqa__submit_heal` | `prompts.py:98`、`skills/triage/SKILL.md:76` | `mcp__aqa__submit_diagnosis`（传 `healed_source_code`） |
| `mcp__aqa__record_triage` | `prompts.py:95`、`skills/triage/SKILL.md:76, 92` | `mcp__aqa__submit_diagnosis` |

#### 附：6 处被 `preferred_attr` 覆盖的内联兜底 `base_system`

以下 6 处单句内联串仅在对应 `prompts.py` 常量为空时才会生效（当前版本均被 `_compose_workflow_system_append` 直接丢弃）：`design.py:428`、`kb_sharding.py:1706`、`case_import.py:1188`、`review.py:602`（均被 `CASE_REVIEW_SYSTEM` 覆盖）；`case_import.py:1041`（被 `CASE_IMPORT_DESIGN_SYSTEM` 覆盖）；`workflows/exploration.py:1524`（被 `EXPLORATION_SYSTEM` 覆盖）。

---

### 5.3 文档解析与识图工具提示词

#### `P-12` `_parse_image` 原型图解析提示
- **位置**：`src/aqa/ingest/parser.py:507-510`（调用 `call_proxy_messages`，`L501-521`）
- **调用方与触发条件**：`parse_file`（独立图片 `.png/.jpg/.jpeg/.webp`）及 `_render_embedded_images_markdown`（DOCX/DOC/PDF 内嵌图，宽高均 `>= 80px` 的前 **8** 张，`L35-36, L155-171`）；上游 `rules_knowledge.py:181` 与 `requirements.py:99, 186, 217` 均调 `resolve_vision_route(project_id)`（**默认 `allow_fallback_to_supported=False`，仅在显式配置 `routes.vision` 时触发**）。`workflow="vision"`、`task_id="vision-parse"`、`max_tokens=2048`、`timeout_s=60.0`。
- **动态注入变量**：`mime`、base64 图片块 `b64`。无 `system` 提示词。
- **核心设计规则 / 约束**：按 5 项结构化提取原型/流程图/页面设计图要素；未配模型或失败时返回 `status="partial"`。
- **期望输出格式 / Schema**：结构化中文 Markdown（拼接到 `# 原型图：{name}（{w}×{h} {fmt}）` 下）。
- **关键原文摘录**（`L509`）：
  > `这是一张产品原型图、流程图或页面设计图。请用结构化中文 Markdown 提取：1) 页面/图表名称与用途；2) 所有表单字段/筛选条件/必填或校验提示；3) 所有操作按钮、状态流转与交互规则；4) 列表列头或数据口径；5) 隐含的验收要点。`

#### `P-13` `inspect_image` 视觉审查提示包装
- **位置**：`src/aqa/agent/tools.py:704-706`（调用 `call_proxy_messages`，`L709-719`）
- **调用方与触发条件**：任意挂载了 `unified_context_tools` 的 Agent 主动调用 `mcp__aqa__inspect_image(image_paths, question)`（1~4 张，后缀 `.png/.jpg/.jpeg/.webp/.gif/.bmp`，受 `PROTECTED_PATH_PATTERNS` 与 `read_roots` 校验）。调用 `resolve_vision_route(project.id, allow_fallback_to_supported=True)`（**可回退首个 `supports_vision=true` 模型**），另要求 `AQA_PROXY_URL` 与 `AQA_TASK_TOKEN_SECRET` 均非空。`workflow="vision"`、`task_id="inspect-image"`、`max_tokens=2048`、`timeout_s=90.0`。
- **动态注入变量**：`idx`（1-based）、`img_path.name`、`mime`、`b64`、`question`。无 `system` 提示词。
- **核心设计规则 / 约束**：支持单图精读与多图比对（如原型图 vs 实跑截图、Trace 失败前后帧）。
- **期望输出格式 / Schema**：中文自然语言文本，包装为 JSON `{"model", "images", "analysis"}`。
- **关键原文摘录**（`L704, L706`）：
  > `图片 {idx}（{img_path.name}）：` … `请用中文详细回答以下视觉审查问题：\n{question}`

> **注**：`src/aqa/ingest/parser.py:554-575`（`synthesize_requirement_summary`）与 `src/aqa/ingest/legacy_cases.py`（历史用例解析）均为**纯确定性逻辑，无 LLM/识图调用**（`legacy_cases.py` 兜底调 `parse_file` 时不传视觉参数）。

---

### 5.4 规则提炼、用例设计、知识库分片、历史用例导入与用例评审提示词

#### 5.4.1 规则提炼（`rules.py` 与 `kb_sharding.py`）

- **`P-14` 规则提炼单分片 `base_system`**（`src/aqa/workflows/rules.py:352-355`）：`run_rule_extraction` 单分片（知识库 `< 12` 份）调用，经 `_compose_workflow_system_append` 追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深业务架构与质量保障专家。请充分利用 .aqa-context/ 全量挂载资料与 Task 子智能体，建立全面、精准、可溯源且无重复的项目业务规则与多端契约。"`
- **`P-15` 规则提炼单分片 `prompt`**（`src/aqa/workflows/rules.py:323-344`）：
  - 调用方：`rules.py:351`（`docs_scope < 12` 且 `task_token_secret` 非空）。变量：`cfg.name`、`project_id`、`focus_ids_note`（`knowledge_doc_ids + scanned_docs`）。
  - 约束：无数量上限；覆盖 7 类规则（权限控制/计算口径/状态流转/参数校验/并发幂等/跨端协同/安全隔离）；修订已有规则传原 `code` 禁重复；每条附真实 `trace`；鼓励 `Task` 并行深挖与 `inspect_image`；冲突立即 `report_spec_conflict`。
  - 输出：调用 `save_business_rules`（**无 `maxItems` 上限**）/ `create_business_rule` / `save_surface_contracts`。
  - 摘录（`L340`）：`对 .aqa-context/rules/ 中已有规则若需修订，传原 code 执行增量更新，禁止盲目重复创建`
- **`P-16` 规则分片 `base_system`**（`src/aqa/workflows/kb_sharding.py:540-542`）：`_run_kb_sharded_rule_extraction`（`docs_scope >= 12`），追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深业务架构与质量保障专家。请充分利用 .aqa-context/ 全量挂载资料，针对本分片文档建立全面、精准、可溯源且无重复的项目业务规则。"`
- **`P-17` 规则分片 `shard_prompt`**（`src/aqa/workflows/kb_sharding.py:519-532`）：
  - 变量：`s_idx`、`shards_total`、`s_label`、`cfg.name`、`project_id`、`len(s_docs)`、`doc_lines`、首文档 `doc_ref`。
  - 约束：逐份精读全部 `s_docs`；优先在 `trace.doc_refs` 引用本分片完整路径（`anchor_mode="doc_optional"`）；修订传 `code` 或相同 `module`+`title`（平台合并保留已有溯源）；检查 `uncovered_docs` 直至为空；可调 `save_surface_contracts` 与 `report_spec_conflict`。
  - 输出：`save_business_rules`（`maxItems=30`）/ `create_business_rule` / `save_surface_contracts`。
  - 摘录（`L528`）：`优先在 trace.doc_refs 引用本分片文档完整路径`
- **`P-18` 规则补漏 `base_system`**（`src/aqa/workflows/kb_sharding.py:726-728`）：规则补漏（最多 2 轮，每批 10 份未覆盖文档），追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深业务架构与质量保障专家，正在执行知识库文档覆盖率自动补漏，请针对未覆盖文档补齐可溯源业务规则。"`
- **`P-19` 规则补漏 `gap_prompt`**（`src/aqa/workflows/kb_sharding.py:708-718`）：
  - 变量：`round_idx`、`batch_idx`、`len(doc_chunks)`、`cfg.name`、`project_id`、`current_cov`、`doc_lines`、`scope_doc_refs[0]`。
  - 约束：**硬性锚点**——每条 `trace.doc_refs` 至少含本批 1 份待补漏文档完整路径（`anchor_mode="doc_required"` 强校验）；持续补齐直至 `uncovered_docs` 为空。
  - 输出：`save_business_rules`（`maxItems=30`）/ `create_business_rule`（**未挂载** `save_surface_contracts`）。
  - 摘录（`L716`）：`每条规则必须填写真实 trace.doc_refs，且至少包含本批次一份待补漏文档的完整路径`

#### 5.4.2 用例设计与知识库分片（`design.py`、`test_cases.py`、`kb_sharding.py`）

- **`P-20` 用例设计阶段一 `base_system`**（`src/aqa/workflows/design.py:303-305`）：单分片主设计，**未传** `preferred_attr="CASE_DESIGN_SYSTEM"`，追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深多维度测试设计专家。先阅读 test-design 技能，充分利用 .aqa-context/ 全量资产与 Task 子智能体设计高捕获率测试用例。"`
- **`P-21` 用例设计阶段一 `prompt`**（`src/aqa/workflows/design.py:252-294`）：
  - 变量：`cfg.name`、`project_id`、`target_section`（关联需求 vs 自主全量）、`focus_section`（`custom_prompt_clean`）、`web_ui_mandate_design`（`P-06`）、`coverage_guidance`（`dimensions`、`target_count`）、`kb_single_hint`。
  - 约束：导航阅读 `INDEX.md`、需求/原型图、`all_rules.md`、`contracts.md`、`defect_patterns.md`、`test_cases.md`（防重）、`coverage_ledger.md`（优先 0 覆盖）、`code_risk_hints.md`；`target<=0` 时不设固定条数；真值优先级铁律与 `report_spec_conflict`；写操作须写 `setup_steps`/`teardown_steps`；`key_values` + 真实 `trace`。
  - 输出：`mcp__aqa__save_test_cases`（**单批 `maxItems=15`**）。
  - 摘录（`L274`）：`不设固定生成条数，请按需求复杂度、业务规则数量、接口/页面覆盖范围、状态组合与风险密度自行决定用例数量`
- **`P-22` 基线核心回归 `regression_prompt`**（`src/aqa/api/routers/test_cases.py:1146-1154`）：
  - 调用方：`POST /api/v1/projects/{project_id}/baseline-regression/generate`（`L1104`），与 `body.custom_prompt` 拼接后作为 `custom_prompt` 注入 `case_design`（`P-21` `focus_section`）。
  - 变量：`body.custom_prompt`。
  - 约束：聚焦核心主流程、历史高频缺陷模式、权限红线/越权、金额与库存一致性、状态机关键流转、跨端联动；不设固定条数；先落子版本，人工评审后再手动加入基线核心回归池。
  - 摘录（`L1147`）：`【基线核心回归用例生成】请调用 test-design 技能，为项目基线核心回归池设计 P0 级高价值用例。`
- **`P-23` 用例设计阶段二 `critic_prompt`**（`src/aqa/workflows/design.py:407-419`）：
  - 调用方：`design.py:425`（阶段一 `len(created_ids) > 0` 时触发；系统提示为 `P-03` `CASE_REVIEW_SYSTEM`）。变量：`len(review_cases_payload)`、`web_ui_mandate_critic`（`P-06`）。
  - 约束：核查白盒顺从、遗漏分支/越权/状态机/跨端（结构化写入 `missing_scenarios`）、字段准确性（`needs_revision`+`revised` / `reject`）；一次性调 `submit_review` 闭环（`auto_fix=True`、`allow_missing_instantiation=True`）。
  - 摘录（`L413`）：`核查是否存在白盒顺从偏差（看着有 Bug 的源码降低了断言预期）`
- **`P-24` 知识库用例分片 `base_system`**（`src/aqa/workflows/kb_sharding.py:1877-1879`）：`_run_kb_sharded_case_design`（`enable_kb_sharding and not requirement_id and len(docs_catalog) >= 12`），未传 `preferred_attr`，追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深全栈测试设计专家，请遵循 test-design 技能（含 test-master 融合参考），逐份阅读本分片知识库文档并结合全量上下文设计高捕获率五维测试用例。"`
- **`P-25` 知识库用例分片 `shard_prompt`**（`src/aqa/workflows/kb_sharding.py:1850-1869`）：
  - 变量：`s_idx`、`shards_total`、`s_label`、`cfg.name`、`project_id`、`len(s_docs)`、`doc_lines`、`custom_prompt`、`dimensions`、`first_ref`、`web_ui_mandate_design`、`rules_quick`（最多 250 条启用规则）。
  - 约束：不设固定条数；**不得只看 INDEX 或抽样**；每条 `trace.doc_refs` 至少含本分片 1 份文档完整路径（`anchor_mode="doc"` 强校验）；引用 `rule_codes`；使用真实账号；`E1..En` + `key_values`；盯紧 `uncovered_docs`。
  - 输出：KB 版 `save_test_cases`（`maxItems=30`，跨分片按标题/内容 SHA-1 去重合并）。
  - 摘录（`L1860-L1861`）：`必须逐份阅读上述 {len(s_docs)} 份文档（不得只看 INDEX 或抽样）` / `每条至少包含本分片一份文档的完整路径`
- **`P-26` 知识库分片 Critic `critic_prompt`**（`src/aqa/workflows/kb_sharding.py:1680-1697`）：
  - 调用方：`_run_kb_shard_critic`（`L1703`，系统提示为 `P-03`）。变量：`shard_index`、`shards_total`、`scope_title`、`shard_docs[:12]`、`uncovered_line`（`[:12]`）、`web_ui_mandate_critic`。
  - 约束：核查白盒顺从、`trace.doc_refs` 与 `rule_ids` 真实性；对 `uncovered_doc_refs` 在 `missing_scenarios` 补齐（用 `rule_codes` 如 `["BR-0001"]`，勿填 UUID）；修订/淘汰后一次性调加锁 `submit_review`。
  - 摘录（`L1694`）：`在 missing_scenarios 中使用 rule_codes 如 ["BR-0001"]，不要填内部 UUID`
- **`P-27` 知识库用例补漏 `base_system`**（`src/aqa/workflows/kb_sharding.py:2263-2265`）：最多 2 轮补漏，追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深全栈测试设计专家，正在执行知识库覆盖率自动补漏；请遵循 test-design 技能，针对未覆盖文档与业务规则补齐高价值测试用例。"`
- **`P-28` 知识库用例补漏 `gap_prompt`**（`src/aqa/workflows/kb_sharding.py:2238-2255`）：
  - 变量：`round_idx`、`batch_idx`、`len(batches)`、`cfg.name`、`project_id`、`current_cov`、`len(b_docs)`、`doc_lines`、`len(b_rules)`、`rule_lines`（正文截断 320 字符）、`scope_doc_refs[0]`、`web_ui_mandate_design`。
  - 约束：每条至少覆盖 1 份待补漏文档或 1 条待补漏规则（`anchor_mode="doc_or_rule"` 强校验）；严禁空泛占位用例；持续补齐直至 `uncovered_docs`/`uncovered_rules` 均为空。
  - 输出：KB 版 `save_test_cases`（`maxItems=30`）。
  - 摘录（`L2250`）：`设计能真正验证文档/规则业务语义的测试用例，严禁只写空泛占位用例`

#### 5.4.3 历史用例导入增强（`case_import.py`）与独立用例评审（`review.py`）

- **`P-29` `_SHARD_SYSTEM_APPEND`**（`src/aqa/workflows/case_import.py:758-767`）：
  - 调用方：多分片极速模式（`> 25` 条，10 条/片）`task_s`（`L849`）与 `task_g`（`L927`）。**未经过 `_compose_workflow_system_append`，不含 `FULLSTACK_QA_PHILOSOPHY`**。无动态变量。
  - 约束：所有历史用例与速查清单已内嵌，无需读外部文件直接调 `save_test_cases`；忽略错位描述；重构手工步骤；补非破坏性 `setup_steps`/`teardown_steps`；`E1..En` + `key_values`；必填 `source_legacy_codes`；**思考链 ≤ 15 行**。
  - 摘录（`L766`）：`思考链极简纪律：在内部思考（thinking）阶段严禁逐条起草完整用例或预写 JSON 草稿，思考控制在 15 行以内仅做简要编号映射`
- **`P-30` `_build_mode_guidance`**（`src/aqa/workflows/case_import.py:665-688`）：
  - 调用方：多分片 `L783`、单分片 `L1015`。变量：`mode`、`batch_count`、`batch_target`、`ui_surfaces`。返回 `(guidance, web_ui_block)`。
  - 约束：3 种模式——`strict_1to1`（逐条 1:1，禁发散，不注入 Web UI 强制块）；`transform_and_enhance`（100% 转化 + 补边界/越权/刷新回读/DB 一致性，目标约 `batch_target`，不注入 Web UI 强制块）；`expand_from_seeds`（全部转化 + 结合 `coverage_ledger.md` 全面扩写，**唯一注入 `P-06` 的模式**）。
- **`P-31` 历史用例多分片 `s_prompt`**（`src/aqa/workflows/case_import.py:822-841`）：
  - 变量：`s_idx`、`len(shards)`、`s_label`、`cfg.name`、`project_id`、`s_mode_guidance`、`req_section`、`focus_section`、`s_web_ui_block`、`len(s_cases)`、`s_digest`（匹配的前端路由 ≤25、后端接口 ≤50、DB 表 ≤40）、`s_md`。
  - 约束：1–3 轮直接落库；`rationale` 精炼 1 句；思考 ≤ 15 行；`code_refs`/`db_tables` 从速查清单选取（*注：`L830` 仍写「或你亲眼 `Grep` 确认」，实际 `builtin_tools=[]`*）。输出：导入版 `save_test_cases`（`maxItems=30`，`L495-533` 静默清洗无效 trace 后落库）。
  - 摘录（`L828`）：`请勿再读取 574KB 的 backend_apis.md 或遍历无关仓库`
- **`P-32` 历史用例多分片 `gap_prompt`**（`src/aqa/workflows/case_import.py:905-919`）：
  - 调用方：同分片阶段一有未覆盖条目时触发 1 轮（`task_g`，`max_turns=4`）。变量：`s_idx`、`len(shards)`、`s_label`、`len(uncovered_items)`、`req_section`、`focus_section`、`s_digest`、`gap_md`。
  - 约束：第 1 轮直接一次性补齐全部遗漏历史用例；必填 `source_legacy_codes`/`steps`/`E1..En`/真实 `trace`。
  - 摘录（`L906`）：`以下 **{len(uncovered_items)}** 条历史测试用例在上一轮尚未落库，请在第 1 轮直接调用 mcp__aqa__save_test_cases 一次性补齐！`
- **`P-33` 历史用例单分片 `prompt`**（`src/aqa/workflows/case_import.py:1016-1032`）：
  - 调用方：`<= 25` 条阶段一（`task1`，系统提示为 `P-02`）。变量：`cfg.name`、`project_id`、`mode_guidance`、`req_section`、`focus_section`、`web_ui_block`、`dims`。
  - 约束：先完整读 `.aqa-context/imported_cases/legacy_cases.{md,json}`、`INDEX.md`、`project.json`；按需查证 `code_map/repos/db/rules/test_cases.md`；必填 `source_legacy_codes` 与 `trace`；每批 ≤ 30 条查漏补缺。
- **`P-34` 历史用例单分片 `critic_prompt`**（`src/aqa/workflows/case_import.py:1158-1179`）：
  - 调用方：单分片阶段二（`task2`，系统提示为 `P-03`）。变量：`imported_count`、`len(review_cases_payload)`、`web_ui_mandate_critic`（仅 `expand_from_seeds`）、`critic_mode_note`（`L1158-1162`）。
  - 约束：核对核心意图与错位描述剔除；严查模糊预期、缺清理、残留 Postman/cURL；`strict_1to1` 下 `missing_scenarios` 仅补 `uncovered_legacy_cases`，无遗漏传 `[]`（`allow_missing_instantiation = bool(uncovered_for_critic)`）。
- **`P-35` 独立用例评审 `prompt`**（`src/aqa/workflows/review.py:572-592`）：
  - 调用方：`run_case_review`（`L599`，系统提示为 `P-03`）。变量：`scope_title`、`len(cases_payload)`、`web_ui_mandate_review`（`P-06`）、`auto_fix_hint`（`L572-579`）。
  - 约束：先读 `review_input.json` 与 `INDEX.md`；对照需求/原型图/规则/`code_map`/`db`/`repos` 逐条核验；冲突调 `report_spec_conflict`；`auto_fix=True` 时填 `revised` / `reject` / `missing_scenarios`（已 `approved` 用例受保护不改写）；`auto_fix=False` 只读评审。输出：`mcp__aqa__submit_review`。

#### 5.4.4 共享核心 MCP 输出 Schema 速查

| 工具 / Schema | 源码位置 | 必填字段 | 关键可选字段与限制 |
| --- | --- | --- | --- |
| `_TRACE_SCHEMA` | `runtime_bridge.py:121-130` | 无（按校验器要求） | `code_refs[]`、`api_endpoints[]`（须含 `/`）、`db_tables[]`、`doc_refs[]` |
| `_EXPECTATION_ITEM_SCHEMA` | `runtime_bridge.py:132-141` | `id` (`^E\d+$`), `check` (`api\|ui\|db\|permission`), `text` | `key_values: string[]` |
| `save_business_rules` | `rules.py:141-153, 238` / `kb_sharding.py:54-66, 258` | `title`, `category`（7 枚举）, `content` | `code`, `module`, `surface_code`, `trace`；`rules.py` 无 `maxItems`，`kb_sharding.py` `maxItems=30` |
| `save_surface_contracts` | `rules.py:257-277` / `kb_sharding.py:285` | `contracts[].{name, source_surface, target_surface}` | `shared_apis[]`, `shared_tables[]`, `description` |
| `save_test_cases`（3 变体） | `design.py:150-181` / `kb_sharding.py:1253-1284` / `case_import.py:419-455` | `title`, `dimension`（5 维）, `priority`（`P0–P3`）, `steps`, `expectations`（`design.py` 另必填 **`actor`**） | `module`, `kinds`, `surfaces`, `actors`, `preconditions`, `setup_steps`, `teardown_steps`, `rule_codes`, `trace`, `rationale`；`case_import` 新增 `source_legacy_codes[]`；`maxItems`: `design=15`, `kb/import=30` |
| `submit_review`（4 处复用） | `review.py:80-137` | `summary`, `items[].{test_case_id, verdict, issues}` | `items[].{suggestion, revised}`；`missing_scenarios[]`（必填 `title/dimension/priority/steps/expectations`，支持 `rule_codes`/`source_legacy_codes`/`trace`） |

---

### 5.5 脚本生成、测试执行与失败归因/自愈提示词

- **`P-36` 脚本生成 `base_system`**（`src/aqa/workflows/scripting.py:596-598`）：
  - 调用方：`run_script_generation`（**未传** `preferred_attr="SCRIPT_GENERATION_SYSTEM"`），经 `_compose_workflow_system_append` 追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深测试开发工程师，请遵循 pytest-script 技能，基于 .aqa-context/ 与真实试跑编写高稳定、幂等、可清理的自动化脚本。"`
- **`P-37` 脚本生成 `prompt`（含 `mode_hint`）**（`src/aqa/workflows/scripting.py:574-588`）：
  - 调用方：`scripting.py:594`。变量：`tc.code`、`tc.title`、`fname`（`test_{tp.id.lower().replace('-','_')}.py`）、`script_kind`（`mode_hint`）、`web_ui_script_mandate`（`P-07`）。
  - 约束：`regression_api` 模式禁启浏览器，仅 `pytest + httpx`（`api()` + `db.query`）；普通模式 UI 用例先调 `probe_ui_page`；写操作必须 `aqa.unique()` + `aqa.register_cleanup()`；严禁改弱断言。
  - 输出：`Write` 写出 `{fname}` → `mcp__aqa__run_tests` → `mcp__aqa__save_verified_script({source_code, verdict, change_reason?, verification_note?, defect?})`（`passed` 需 AST + 100% 预期命中 + cleanup 零报错 + 连续 2 次幂等双跑；`product_defect` 需真实断言失败 + `repro_times` 复现；`unverified` 仅限环境不可达）。
  - 摘录（`L587`）：`若实跑稳定命中真实产品 Bug，严禁改弱断言，请提交 verdict="product_defect" 并附缺陷分析；仅当环境彻底离线不可达时允许 verdict="unverified"`
- **`P-38` 失败诊断 `base_system`**（`src/aqa/workflows/execution.py:1094-1096`）：
  - 调用方：`_ai_diagnose_failure`（**未传** `preferred_attr="FAILURE_TRIAGE_SYSTEM"`），追加 `FULLSTACK_QA_PHILOSOPHY`。
  - 原文：`"你是资深测试失败根因诊断与自愈专家，遵循 triage 与 pytest-script 技能，善用 .aqa-context/ 证据、inspect_image 与 git_inspect 精准归因。"`
- **`P-39` 失败诊断 `prompt`**（`src/aqa/workflows/execution.py:1068-1086`）：
  - 调用方：`execution.py:1092`（当 `auto_diagnose and settings.task_token_secret` 且未命中已验证缺陷快通道时）。变量：`tc.code`、`tc.title`、`repro_count`、`repro_total`、`sc.source_code`。
  - 约束：先读 `.aqa-context/failure_context.json`（含 `trace_dissection` 与 `frontend_invariants`）；按需调 `dissect_playwright_trace`/`inspect_image`/`git_inspect`/`query_readonly_db` 定位 `repo:file:line`；`script_issue` 自愈须先 `run_tests` 且**不得修改任何断言**（平台自动执行 `compare_for_heal` + 连续 2 次幂等双跑）。
  - 输出：`mcp__aqa__submit_diagnosis({category, root_cause, defect_type?, severity?, healed_source_code?})`（`category`: `product_defect | script_issue | env_issue | expectation_outdated`）。
  - 摘录（`L1084`）：`不得修改任何断言，且平台将自动执行连续 2 次幂等双跑校验`

> **注**：`defects.py`（含 `verify-fix` / `reproduce`）、`security/diff_replay.py`、`quality_gates.py`、`reports.py`（仅 Jinja2 模板 `DEFAULT_REPORT_TEMPLATE`）、`runtime/trace_dissector.py` 与 `benchmark/*` 均**无** LLM 提示词。

---

### 5.6 运行时鉴权与模型探活直连提示词

#### `P-40` `_plan_login_with_llm` 登录规划提示
- **位置**：`src/aqa/runtime/auth.py:383-398`（直连 `httpx.post("{proxy_url}/v1/messages")`，`L399-404`；未复用 `call_proxy_messages`）
- **调用方与触发条件**：`_ai_auto_ui_login`（`auth.py:722`，最多执行 2 轮「快照→规划→执行」循环）；需未设 `options.disable_llm_plan`、且 `AQA_PROXY_URL` 非空与 `len(AQA_TASK_TOKEN_SECRET) >= 32`。route `ai_login`（回退 `failure_triage`），`max_tokens=2048`，`timeout=35.0s`，无 `system` 提示词。
- **动态注入变量**：`available_cred_keys`（**仅凭证键名，绝不含明文**）、`login_hint`、`snapshot.url`、`snapshot.title`、`snapshot.elements`（最多 60 个可见控件，不含输入框真实值）。
- **核心设计规则 / 约束**：先关遮挡弹窗/Cookie 横幅或切换登录方式；禁点「获取验证码」「发送验证码」「注册」「忘记密码」；登录前勾选未勾选的协议复选框；本地 `_execute_login_steps` 才解密填入凭证；失败或缺少环境变量时回退 `_plan_login_heuristic`（`L419-535`）。
- **期望输出格式 / Schema**：纯 JSON 步骤数组（无解释；解析前剥离 `<think>...</think>`），元素为 `{"action":"click","idx":int}`、`{"action":"fill","idx":int,"cred_key":str}` 或 `{"action":"check","idx":int}`。
- **关键原文摘录**（`L384-385, L392`）：
  > `你是自动化测试登录助手。请根据下面登录页的可交互控件清单、可用的凭证字段名（仅字段名，不含真实值）和登录说明，输出完成登录所需的 JSON 步骤数组（只输出纯 JSON 数组，不要解释）。`  
  > `禁止点击「获取验证码」「发送验证码」「注册」「忘记密码」。`

#### `P-41` `test_model_connection` 模型探活提示
- **位置**：`src/aqa/api/routers/cockpit_evolution.py:894-896`（`call_proxy_messages`）
- **调用方与触发条件**：`POST /api/v1/models/test`（`require_qa`）。`workflow="ping"`、`project_id="system"`、`task_id="ping"`、`model=body.model_alias`、`max_tokens=16`、`timeout_s=25.0`，无 `system` 提示词。
- **动态注入变量**：无。
- **核心设计规则 / 约束**：极简连通性与延迟探测。
- **期望输出格式 / Schema**：短文本，路由返回 `{"ok", "status_code", "latency_ms", "preview"[:120], "error"}`。
- **关键原文摘录**（`L895`）：`"请回复 OK"`

---

### 5.7 自主探索、5 类角色人设与 UI 感知提示词

#### 5.7.1 探索主提示词与运行时内联反馈

- **`P-42` `route_guide_section`**（`src/aqa/workflows/exploration.py:1490-1498`）：由 `uncovered_frontend_routes` 生成（`start_path != "/"` 时按首段 `area_prefix` 过滤取前 12 条，否则前 15 条），嵌入 `P-43`。引导聚焦章程路由做表单回读、`ui_anomalies`、XHR 敏感字段/5xx、筛选排序保持与无害边界输入。
- **`P-43` 自主探索主 `prompt`**（`src/aqa/workflows/exploration.py:1500-1515`）：
  - 调用方：`run_exploration`（`L1521`，系统提示为 `P-04` `EXPLORATION_SYSTEM`）。变量：`title`、`charter`、`persona_hint`（`_get_persona_prompt_text`，默认回退 `"security_auditor"`）、`max_steps`、`route_guide_section`（`P-42`）、`shot_dir`、`init_snap`（JSON）。
  - 约束：交互优先铁律（75%+ 真实交互、禁翻阅后端源码、禁退回 `/` 观光）；列举全套升级浏览器工具（SoM、ARIA、哨兵、双标签、响应式、`scan_cross_actor_auth`、`inspect_image`）；发现缺陷当场实证并调 `report_finding` / `propose_test_case`。
  - 摘录（`L1507`）：`严禁把轮数浪费在翻阅 .aqa-context/repos/ 后端源码文件上……将 75%+ 步数预算投入真实浏览器交互`
- **`P-44` `CORE_QA_ORACLES_GUIDE`**（`src/aqa/exploration.py:56-72`）：
  - 调用方：`BrowserExplorerSession.snapshot`（`L1139-1142`），**仅当 `action == "start"` 且 `self.persona` 为空时**写入首步快照 JSON 字段 `qa_oracles_guide`。无动态变量。
  - 约束：4 条英文通用 QA 预言机（Control State-Delta、Write-Readback Field Mapping、Feedback vs Side-Effect & Stale-Tab Concurrency、Compound Filter/Pluralization/Copy/Sentinel）。
  - 摘录（`L71`）：`report EACH distinct confirmed bug separately via report_finding!`
- **`P-46` `_update_action_coaching`（`[Interaction Coach]`）**（`src/aqa/exploration.py:633-688`）：
  - 调用方：`BrowserExplorerSession.snapshot`（`L975-980`）。变量：`consecutive_gotos`、`norm_route`、`control_count`、`remaining_steps`、`max_steps`、`remaining_ratio`、`pending_list`。
  - 约束：连续 `goto >= 3` 且当前页有可操作控件时提醒 `"Stop passive goto tourism"`；`step_no >= 2` 且剩余步数 `> 35%` 且仍有未交互控件/路由时提醒 `"Do NOT wrap up prematurely"`。写入快照 `interaction_coach` 与 `StepEvent.note`。
- **`P-47` `format_sentinel_block`（`[DOM/A11y/Layout Sentinel]`）**（`src/aqa/runtime/ui_perception.py:1900-1930`）：
  - 调用方：`BrowserExplorerSession.snapshot`（`L973`）、`check_responsive_layout`（`L713`）。变量：`len(items)`、`norm_route`、`cat`、`kind`、`detail`、省略条数（默认 `max_lines=15`）。
  - 约束：按 `include_a11y` 过滤 `tier == "a11y"`；无项返回 `""`；写入快照 `sentinel_alerts` 与 `StepEvent.note`。
  - 摘录（`L1908`）：`[DOM/A11y/Layout Sentinel] {n} newly detected anomaly(ies) on route ... (verify each genuine distinct defect and report via report_finding):`

#### 5.7.2 `P-45` 5 类角色人设提示词（`PERSONA_PROMPTS`）

定义于 `src/aqa/exploration.py:74-136`，由 `get_persona_prompt`（`L139-141`，未知回退 `flow_walker`）与 `_get_persona_prompt_text`（`workflows/exploration.py:81-86`）读取；嵌入探索 `charter`、`P-43` 及非空 persona 时的首步快照 `qa_oracles_guide`。

| 人设 Key | 行号 | 中文角色标题 | 执行纪律与核心预言机 | 关键原文摘录 |
| --- | --- | --- | --- | --- |
| `flow_walker` | `L75-L92` | 核心业务流程与状态闭环巡检员 | 90%+ 真实浏览器交互，禁后端源码扫盘；Control State-Delta、Write-Readback 互异字段、Feedback vs Side-Effect + API 搭桥、双标签陈旧态并发、复合筛选/通配符/单复数/哨兵。 | `将 90%+ 的轮次用于真实浏览器交互……杜绝只调 browser_goto 不点控件的走马观花式巡游` |
| `boundary_breaker` | `L93-L107` | 边界输入与异常状态破坏者 | 90%+ 真实浏览器交互，写数据带 `[AQA-TEST]`；多字段异值/特殊字符/变音符/斜杠/日期临界/50~300+ 超长截断；双标签陈旧态爆破；上传合规 vs `0KB`/超限/非法后缀；步进器下限与 `<select>` 坏选项。 | `展开所有 <select> 下拉框排查泄漏的 Error NNN 异常选项或非提示文案却绑定空 value="" 的坏选项` |
| `ux_inspector` | `L108-L120` | 交互体验、无障碍与响应式视觉巡检员 | 90%+ 真实页面交互与视觉检测；哨兵告警与文案拼写/重复表头/错链；WCAG A11y（`label`/`alt`/`fieldset`/对比度 `< 4.5:1`）；`390x844` 横向溢出与同行重叠 `> 20%`；排序筛选与图表空白。 | `核查……自然语言拼写错误（typos）、重复粘贴表头及跳错目标的导航链接` |
| `security_auditor` | `L121-L130` | 权限隔离、越权与跨账号状态审计员 | 先速览 `code_map` 权限风险与 `account_data_map.md`；区分公开只读 vs 私有 BOLA/IDOR；`browser_network_log` 查 BOPLA 敏感字段泄露；跨账号陈旧状态提交；禁改托管账号凭证。 | `严禁修改托管测试账号密码/邮箱/用户名，改密测试请自注册 [AQA-TEST] 临时账号` |
| `cross_surface` | `L131-L135` | 多端协同与跨视角一致性巡检员 | 按 `.aqa-context/contracts/` 发起端操作（互异字段 + State-Delta），再 `browser_switch_actor` 切接收端/移动端校验数据、筛选计数、状态流转与 `390x844` 同步。 | `再用 browser_switch_actor 切换到接收端或移动端视角验证……完全同步` |

#### 5.7.3 `autopilot.py` 与 `suggest-charters` 是否存在直接 LLM 提示词

- **`src/aqa/workflows/autopilot.py`（`workflow="full_auto"`）**：**无**自身直接 LLM 调用或 `AgentTask`（`L2092` 解析 `model_for("full_auto", model)` 仅用于主任务标注与遥测兜底）；全部 LLM 能力由下游子阶段工作流执行。但其包含 **`P-48`（8 个下游透传模板/片段）**：
  - **Stage 3 用例设计透传**（3 项）：`_AUTOPILOT_DEFAULT_PROMPT`（`L118-121`，无需求默认设计目标）、`_format_stateful_flows_block`（`L1497-1539`，渲染最多 4 条跨接口长链路交易蓝图与不变量）、`shard_prompt`（`L2449-2457`，覆盖率模块分片 `custom_prompt`，含 `P-06`、未覆盖接口 ≤35、风险线索 ≤20、`flow_block`，要求「不纠结生僻密码学或 CTF 攻击」）。
  - **Stage 7a 探索章程透传**（5 组片段 + 3 类组合）：`_peer_accounts_hint`（`L1174-1188`）、`anti_drift_common`（`L1190-1193`）、`api_bridge_note`（`L1280-1284`）、`checkout_dual_funnel_note`（`L1328-1333`，命中购物车/结算域时追加）、`anti_root_drift_note`（`L1334-1338`），组合生成基线 `p_charter`（`L1207-1211`）、功能域分片 `m_charter`（`L1341-1350`）与跨角色对抗 `m_charter`（`L1390-1393`）。
- **`POST /api/v1/projects/{project_id}/versions/{version_id}/explorations/suggest-charters`**（`src/aqa/api/routers/explorations.py:107-186`）：**无** LLM 提示词，纯确定性规则模板拼接（`L135-185`），按项目权限规则、前 2 条需求、首条 `SurfaceContractRow` 与首条 `DefectPatternRow` 生成 1~5 条建议；`PERSONA_META`（`L34-40`）与 `_AUTOPILOT_PERSONA_TITLES`（`autopilot.py:110-116`）仅为展示/标题元数据。
- **`src/aqa/runtime/ui_perception.py`**：纯确定性 Python/JS 工具库，**无** LLM 调用（仅 `P-47` 生成告警文本块）。

#### 5.7.4 探索核心 MCP 输出 Schema 速查

| 工具 | 源码位置 | 必填字段 | 关键可选字段 / 返回 |
| --- | --- | --- | --- |
| `report_finding` | `workflows/exploration.py:1126-1142` | `title`, `severity` (`critical\|major\|minor\|trivial`), `defect_type`, `expected`, `actual` | `steps[]`, `root_cause`, `step_numbers[]`, `evidence[]`, `repro_count`, `repro_total`（平台强制落库 `pending_confirm`、`repro_count=1`）；返 `{"defect_code", "status", "evidence_count"}` |
| `propose_test_case` | `workflows/exploration.py:1342-1362` | `title`, `dimension`, `priority`, `steps`, `expectations` | `module`, `kinds`, `surfaces`, `actor`, `setup_steps`, `teardown_steps`, `rule_codes`, `trace`, `rationale`, `verified_script_code`（仅单次 `verify_runtime_execution` 即标 `passed`） |
| `browser_run_steps` | `workflows/exploration.py:855-865` | `steps[]`（`maxItems=25`，11 种白名单动作） | `stop_on_error`（默认 `true`）, `flow_id`, `snapshot_version`, `fixtures` |

---

## 6. 提示词与技能维护注意事项与源码核查备注

以下 13 项均为 `v2` @ `1cbc6ad` 源码核查确认的真实差异、边界或维护红线，修改提示词、技能或部署配置时须同步关注：

1. **`GuardPolicy` 拦截 `Read` 访问 `.claude/skills/`（`src/aqa/guard/hooks.py:25, 540`）**：`PROTECTED_PATH_PATTERNS` 含 `\.claude`，会拒绝 `Read`/`Glob`/`Grep` 读取 `.claude/skills/<name>/SKILL.md` 及 `references/*.md`（也会拒绝绝对路径 Bash），但放行 SDK `Skill(<name>)` 工具与相对路径 Bash。**维护建议**：在提示词中引导模型优先调用 `Skill` 工具；若需让模型直接 `Read` `test-design/references/*.md`，须在 `hooks.py` 中对 `work/.claude/skills/` 显式豁免。
2. **`_compose_workflow_system_append` 为覆写而非合并（`src/aqa/workflows/runtime_bridge.py:55-64`）**：传入 `preferred_attr` 且命中非空常量时，工作流内联 `base_system` 会被**完全丢弃**（当前影响 6 处调用点）。若要修改评审或探索的系统提示，必须改 `src/aqa/agent/prompts.py` 对应常量，修改内联兜底串不会生效。
3. **3 个未接线系统提示词常量与 `script_max_rounds`**：`CASE_DESIGN_SYSTEM`、`SCRIPT_GENERATION_SYSTEM`、`FAILURE_TRIAGE_SYSTEM`（`prompts.py:31-42, 66-76, 92-102`）当前未被调用；`design.py`、`kb_sharding.py`、`scripting.py`、`execution.py` 实际使用的是单句内联 `base_system` + `FULLSTACK_QA_PHILOSOPHY`。`SCRIPT_GENERATION_SYSTEM:73` 的 `{max_rounds}` 未格式化，`RuntimeSettings.script_max_rounds = 8`（`config.py:264`）无任何读取方。
4. **废弃/旧 CLI 工具名残留**：`save_test_points`、`report_requirement_question`、`submit_script`、`submit_heal`、`record_triage` 仍残留在未接线常量与部分技能文档中（见 [5.2 节对照表](#附废弃旧-cli-工具名与当前平台工具对照)，含 `test-master-fusion.md:19`）。**若直接把 `preferred_attr` 接回 `P-09`/`P-10`/`P-11`，必须先替换为当前平台工具名**并格式化 `{max_rounds}`，否则会导致模型调用不存在的工具。
5. **`case_import` 多分片模式的四处内部不一致**：
   - `case_import.py:984` 遥测硬编码上报 `skills=["test-design"]`，实际 `L852, L930` 传入 `skills=[]`；
   - `case_import.py:830` 提示词称可「亲眼 `Grep` 确认」，实际 `L756` `_SHARD_BUILTIN_TOOLS = []`；
   - `case_import.py:262` docstring 称按「20 条左右」切分，实际 `_IMPORT_SHARD_SIZE = 10`（`L96`，容忍上限 12）；
   - 存在疑似特定项目残留字面量：`case_import.py:828`（`574KB 的 backend_apis.md`）、`L211`（`ty-emp`）、`L99-L150`（`_CN_TO_CODE_STEMS`），以及 `routers/test_cases.py:473, 494`（`_OTHER_PLATFORM_REQ_TOKENS` 与优先 `"企管"`）。
6. **在线编辑 Skills 的部署生效差异**：`PUT /api/v1/skills/{skill_id}`（`cockpit_evolution.py:940-947`）仅覆写 API 进程本地 `SKILL.md`。宿主机运行 API + `DockerSandboxDriver`（`docker_driver.py:81`）下对后续新容器生效；在 `docker-compose.yml:76-78`（未挂载 `skills/`）与 `KubernetesSandboxDriver`（`k8s_driver.py:83-99`）下不会同步到沙箱。前端 `ModelsView.vue:782` 文案「无需重启即刻生效」在容器化/K8s 部署及运行中任务上并不成立。
7. **`skills/test-design/references/` 悬空引用与计数偏差**：`golden-case-writing-logic.md:4-5` 含 Windows 本机路径与不存在的 `case-template-format.md`；`ux-test-case-knowledge.md:6, 29` 引用不存在的 `test-workflow-knowledge.md`，且 `L31` 标题写「10 个检查点」但实列 `1.1~1.13`（13 条，五大类实共 38 条）。
8. **`work/CLAUDE.md` 知识库计数键名错配**：`runner.py:395` 读取 `counts.get('knowledge', 0)`，而 `hub.py:1750` 写入的键名为 `knowledge_docs`，导致生成的 `work/CLAUDE.md` 中知识库份数恒显示 `0`。
9. **`ai_auto` 在 pytest 子进程中静默降级**：`src/aqa/execution.py:18-50` 未透传 `AQA_PROXY_URL` 与 `AQA_TASK_TOKEN_SECRET`，因此在独立 pytest 子进程内 `_plan_login_with_llm`（`auth.py:373-376`）恒返回 `None` 并降级为启发式登录；仅父 worker/API 进程调用 `AuthManager`（如 `probe_api`、`probe_ui_page`、`run_cross_actor_replay`）时会执行 `P-40`。
10. **多模态识图路由回退差异**：`parser.py` 上游调用 `resolve_vision_route(..., allow_fallback_to_supported=False)`（仅认 `routes.vision`）；`inspect_image` 工具开启 `allow_fallback_to_supported=True`（可回退首个 `supports_vision=true` 模型）；`legacy_cases.py` 兜底调 `parse_file` 不传识图参数。
11. **A11y 提示词与开关边界**：`format_sentinel_block`（`ui_perception.py:1908-1918`）无论 `include_a11y` 真假，首行标题均固定输出 `[DOM/A11y/Layout Sentinel]`（仅过滤条目）、不输出 `[DOM/Layout Sentinel]`；而 `prompts.py:87` 与 `skills/exploration/SKILL.md:23` 均并列提及 `[DOM/Layout Sentinel]` / `[DOM/A11y/Layout Sentinel]`（`SKILL.md:24` 进一步描述默认模式输出前者、开启审计时输出后者）。另 `ExplorationCreateReq`（`routers/explorations.py:43-54`）未暴露 `include_a11y_audit`；而 `ux_inspector` 人设（`exploration.py:114-115`）始终包含 WCAG 审计指令。
12. **人设回退与 `cross_surface` 触发差异**：未知 persona 在 `get_persona_prompt`（`exploration.py:141`）回退 `flow_walker`，在 `workflows/exploration.py:1457` 传 `default_key="security_auditor"`；`AutopilotTriggerReq.exploration_personas` 默认含 4 人设非 `None`，导致 HTTP 触发时 `autopilot.py:3158`「多 UI 端自动追加 `cross_surface`」逻辑不会触发。
13. **统计/参数边角与维护清单**：`case_import` 单分片 Critic 通过 `missing_scenarios` 补齐的历史用例不会回写 `covered_legacy_codes`（`review.py:280-362`）；`kb_sharding.py:1733` 的 `target` 参数未使用。**日常修改提示词/技能须遵守**：① 不写入任何明文凭证或允许修改托管账号凭证的指令；② 保持 `expectations[].id` 为 `^E\d+$` 及 `key_values` 要求以兼容 AST 守卫；③ 保留 `40~50+` 批精炼与 `case_import` 分片思考 ≤ 15 行约束防截断；④ 新增技能须同步更新 `skills/<id>/SKILL.md`、`SKILL_META`（`cockpit_evolution.py:916`）与对应工作流 `AgentTask.skills`，并重建沙箱镜像。

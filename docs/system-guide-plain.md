# AQA v2 系统原理解析与关键代码指南（大白话版）

> 想查看完整架构设计或快速启动说明，可对照阅读：[AQA v2 详细设计](./aqa-v2-design.md) · [仓库首页 README](../README.md)

---

## 1. 一图看懂：AQA v2 到底是怎么干活的？（以及和 v1 的本质区别）

用大白话来说，**AQA v2 是一套真正“AI 原生”的智能测试平台**——它把测试流程以 **`项目 → 版本 → 需求`** 为主轴串起来，直接把强 AI（基于 `claude_agent_sdk` 驱动的 Claude Agent）放进**安全隔离的一次性沙箱容器**里，让 AI **亲自去读外部项目源码、看多格式需求文档与原型图、查只读数据库、开浏览器逛真实页面**。

人类测试工程师不用从头手写用例和脚本，只需要把好最后两道关卡：
1. **关卡 ①：确认用例生效**（确认之后测试预期立刻上锁，AI 绝不能偷改）；
2. **关卡 ②：确认产品缺陷**（AI 跑完分诊、排除脚本自身问题和环境波动后，再交给人工确认进缺陷库）。

### 和 v1 版本的本质区别（一眼看懂为什么重做 v2）

| 对比维度 | v1（早期 TypeScript 版） | v2（当前 Python 原生 AI 版） |
| :--- | :--- | :--- |
| **怎么看外部代码和库** | 仅靠 AST/正则静态扫描画地图，**大模型没看过源码原文和真实数据库** | **AI 亲自用 `Read`/`Grep`/`Glob` 读多代码库源码，并调用只读 SQL MCP 工具直接查库核对** |
| **智能体底座** | 自写 13 个静态角色壳子，主流程大多由中心代码直接调引擎 | 统一走 **`claude_agent_sdk`**，按任务动态拉起隔离 Agent 会话 |
| **MCP 协议** | 无 MCP，靠代码提前把摘要塞进 Prompt | **内置进程内 SDK MCP Server（`mcp__aqa__*`）**，所有平台能力与安全查询全通过标准 MCP 工具暴露给 Agent |
| **沙箱与密钥隔离** | 运行器层面约束 + K8s 模板 | **每任务独立一次性容器（Docker / K8s Job）** + **Provider Proxy 任务令牌隔离**，Agent 子进程永远拿不到真实大模型 Key 与数据库密码 |

```mermaid
flowchart LR
    Target["外部被测项目\n(多代码库 + 文档/原型图 + 网站/API + 只读库)"] --> Dispatch["dispatch_task 统一派发\n(local / docker / kubernetes)"]
    Dispatch --> Sandbox["每任务独立一次性容器\n(非 root + 只读根系统 + 源码 :ro 挂载)"]
    Sandbox --> Agent["Claude Agent 会话 (claude_agent_sdk)\nRead/Grep/Glob + .claude/skills + mcp__aqa__*"]
    Agent <-->|"仅持短期任务 Token"| Proxy["Provider Proxy (:8790)\n协议转换 + 密钥隐藏 + 用量统计"]
    Proxy <--> LLM["上游大模型\n(Anthropic / OpenAI / 苍穹)"]
    Agent --> Guards["三道确定性硬守卫\n(PreToolUse / sqlglot 只读 / AST 断言锁)"]
    Guards --> Gates["两道人工关卡\n(1. 用例确认锁定 -> 2. 缺陷确认)"]
    Gates --> Report["核心回归 & 版本测试报告"]
```

---

## 2. 核心 AI 智能体如何获取外部项目信息？（4 条真实情报通道）

在 v2 里，外部项目信息不再只是“静态扫描完存几条摘要”，而是通过 **4 条通道** 让 AI 在安全可控的前提下看清真实业务：

### 通道 1：直接读外部源码（多代码库只读挂载）
- **配置与汇聚**：项目支持同时维护多个仓库（前端仓 + 多个后端微服务仓 + 文档仓），由 [collect_project_repos](../src/aqa/db/utils.py) 统一汇总去重。
- **怎么给到智能体**：
  1. [runner.py](../src/aqa/agent/runner.py) 的 `render_claude_md` 会把代码库路径、文档目录、被测网址、可用账号别名、只读库清单和知识库文档直接写进会话工作目录的 `CLAUDE.md`。
  2. `ClaudeAgentOptions` 通过 `add_dirs` 把仓库路径加入可读目录；在容器模式下，[docker_driver.py](../src/aqa/sandbox_driver/docker_driver.py) 会以 **只读（`:ro`）** 方式把每个代码库挂载进容器。
  3. Agent 在运行时直接调用内置的 `Read`、`Grep`、`Glob` 工具按需检索原始代码，不再“盲人摸象”。

### 通道 2：多格式文档与原型图解析
- 外部项目往往不止有 `.md`，还有 Word、Excel、PDF 需求文档和界面原型图。
- 解析管道 [parser.py](../src/aqa/ingest/parser.py) 的 `parse_file` 支持 `md / txt / doc / docx / xlsx / csv / pdf / html / png / jpg / jpeg / webp` 共 13 类格式（其中图片原型图可走识图模型解析），统一转成结构化 Markdown 存入数据库，供 W0 冷启动和 W1/W1.5 设计、评审使用。

### 通道 3：直查外部只读数据库（摸清真实数据结构与数据）
- 写用例和做核对时，Agent 不能瞎编测试部门编号或金额，而是直接调用平台提供的 MCP 工具 `mcp__aqa__list_databases` 和 `mcp__aqa__query_readonly_db`（实现见 [tools.py](../src/aqa/agent/tools.py) 与 [runtime/db.py](../src/aqa/runtime/db.py)）。
- 外部数据库连接密码加密存在平台库中，容器启动时只作为环境变量注入平台工具侧；所有 SQL 必须先过 `sqlglot` AST 只读安检（见第 6 节）且自动限制返回行数，确保绝对只读。

### 通道 4：自动登录 + 真实浏览器逛页面（抓页面现场与报错）
- **AI 自动看页面登录（`ai_auto` 默认推荐）**：[auth.py](../src/aqa/runtime/auth.py) 中的 `AuthManager` 打开目标登录页后提取控件清单，由 AI 规划点击和输入步骤（**全程绝不把明文手机号/密码/验证码发给大模型**，只在平台运行时注入占位凭证），登录后捕获 Cookie 和 `Authorization` 请求头，供后续 UI 和 API 测试复用；同时也保留了 4 种高级手动登录策略（`phone_test_mode`、`phone_sms`、`static_token`、`custom_plugin`）及 `json_login` 兼容策略。
- **真人视角自主探索**：[exploration.py](../src/aqa/exploration.py) 用 Playwright 打开真实网页，通过 `SNAPSHOT_JS` 提取紧凑的页面状态：把当前网址、标题、页面文本摘要、以及带编号 `[0]`、`[1]`… 的可见控件清单发给文本大模型（无需多模态视觉也能精准点选和填表）；同时自动拦截命中 `DANGEROUS_CLICK_RE`（“删除/清空/销毁/注销账号”等）的高危按钮，并自动监听 JS 报错、Console 错误、HTTP >= 400 失败请求和每步 PNG 截图。

---

## 3. 当前系统的 MCP 有哪些？怎么把信息安全喂给智能体？

**v2 已经深度使用 MCP（Model Context Protocol）**，但它的用法非常巧妙——**不是去外部乱装一堆第三方 MCP Server，而是用 `claude_agent_sdk` 的 `create_sdk_mcp_server` 在平台进程内部建了一个名为 `aqa` 的进程内 MCP Server**（见 [runner.py](../src/aqa/agent/runner.py#L383-L395)），所有暴露给智能体的工具统一以 **`mcp__aqa__`** 为前缀。

### 为什么要做成“进程内 MCP Server”？
核心目的就是 **“敏感凭证不出平台，业务结果才给 AI”**：
- 数据库连接串、测试账号明文密码、主密钥都保存在 MCP 工具所在的平台控制侧；
- Agent 子进程只能看到脱敏后的账号别名、只读 SQL 返回的表格、以及平台校验后的反馈。

### 当前全部 `mcp__aqa__*` 工具清单

代码主要分布在 [tools.py](../src/aqa/agent/tools.py) 和 [workflows_db.py](../src/aqa/workflows_db.py)：

| 所属阶段 | MCP 工具名（前缀均为 `mcp__aqa__`） | 接入/输出什么信息，干什么用 |
| :--- | :--- | :--- |
| **全流程通用** | `list_accounts`<br>`list_databases`<br>`query_readonly_db` | 返回测试账号别名（绝不返回密码/Token）、可查库清单，以及经 `sqlglot` 校验后的只读 `SELECT` 查询结果。 |
| **W0 冷启动扫描** | `save_business_rules`<br>`create_business_rule` | 把 AI 读代码和历史资料后提炼出的业务规则，批量/单条写入业务规则中心。 |
| **W1 用例设计** | `save_test_cases`<br>*(文件模式另有 `list_existing_test_points`、`save_test_points`、`report_requirement_question`)* | 校验账号别名和字段格式后，将 AI 设计的五维测试用例草稿入库，或上报需求疑问。 |
| **W1.5 用例评审** | `submit_review` | 提交每条用例的评审结论（通过/需修改/不通过），开启自动修订时可同时更新草稿。 |
| **W2 脚本生成** | `save_verified_script`<br>*(文件模式另有 `get_test_point`、`run_tests`、`submit_script`)* | 接收 AI 写的 `pytest` 脚本，立刻跑 **AST 断言守卫**检查，通过后才落库成新版本脚本。 |
| **W3 失败分诊** | `submit_diagnosis`<br>*(文件模式另有 `submit_heal`、`record_triage`)* | 提交失败根因分类（产品 Bug / 脚本问题 / 环境异常 / 预期过期），若为脚本问题且附上自愈代码，必须先过断言防篡改对比。 |
| **W4 自主探索** | `browser_snapshot`、`browser_goto`、`browser_click`、`browser_fill`、`browser_press`、`browser_scroll`、`browser_back`、`browser_switch_actor`<br>`report_finding`、`propose_test_case` | 让 AI 像真人一样控制浏览器（带编号点选、切账号/切企管与员工端、域名白名单与防误删拦截），发现真 Bug 直接写入缺陷中心关联截图，高价值路径沉淀为用例草稿。 |

---

## 4. 技能、智能体、容器、大模型四者的关系

用一句话串起来：**每次发起测试任务，平台都会按需拉起一个一次性的隔离“容器”，在里面启动一个“智能体”进程，把对应的“技能”手册放进它的工作目录、把工具通过进程内 MCP 挂给它，而智能体需要思考时必须拿着短期任务令牌经过代理去调用“大模型”。**

```mermaid
flowchart TB
    subgraph Sandbox["容器层: local | docker (--rm --read-only) | k8s (batch/v1 Job)"]
        WorkDir["会话隔离工作目录\nCLAUDE.md + .claude/skills/<skill>/SKILL.md"]
        Agent["智能体 (ClaudeSDKClient)\n内置工具: Read / Grep / Glob / Skill / Bash(受PreToolUse限制)\n禁用工具: WebFetch / WebSearch / Task 等"]
        MCP["进程内 MCP Server (mcp__aqa__*)\n只读查库 / 浏览器控制 / 保存规则用例脚本分诊"]
        WorkDir -.->|"自动加载测试规范"| Agent
        Agent <-->|"工具调用 & PreToolUse 拦截"| MCP
    end
    Proxy["Provider Proxy (:8790)\n验任务 Token -> 协议转换 -> 解密 Key -> 转发上游"]
    LLM["大模型集群\n(按工作流路由不同模型别名)"]
    Agent <-->|"ANTHROPIC_BASE_URL + aqa1 任务Token"| Proxy <--> LLM
```

1. **技能（Skills）**：
   - 位于 [skills/](../skills/) 目录下，共有 **5 套实打实生效的测试规范手册**：`test-design`（用例设计）、`case-review`（用例评审）、`pytest-script`（自动化脚本编写）、`triage`（失败分诊）、`exploration`（自主探索）。
   - 每次启动任务前，[runner.py](../src/aqa/agent/runner.py) 的 `_prepare_workdir` 会把当前工作流用到的技能目录复制到 `<session>/work/.claude/skills/`，同时在系统提示词（[prompts.py](../src/aqa/agent/prompts.py)）里明确要求 Agent 先读对应 `SKILL.md` 再开工（且团队可在控制台在线修改这些规范即时生效）。
2. **智能体（Agent）**：
   - 底层基于 `claude_agent_sdk`（`ClaudeSDKClient` + `ClaudeAgentOptions`）。它不是 13 个固定死的角色，而是**按当前工作流（甚至按单条测试用例）动态生成独立 `AgentTask`** 执行，全过程事件会落盘到 `transcript.jsonl` 并实时推送前端 SSE。
   - 同时通过 `DISABLED_TOOLS` 禁用 `WebFetch`、`WebSearch`、`Task`、`NotebookEdit` 等危险或冗余内置工具，并用 `AGENT_ENV_ALLOWLIST` 清空父进程多余环境变量。
3. **容器（Container）**：
   - 由统一派发器 [dispatcher.py](../src/aqa/sandbox_driver/dispatcher.py) 的 `dispatch_task` 控制，支持三种模式：
     - `local`：本地调试直接跑；
     - `docker`（[docker_driver.py](../src/aqa/sandbox_driver/docker_driver.py)）：每任务起一个 `--rm --read-only --user 10000:10000 --cap-drop=ALL --security-opt no-new-privileges:true` 加固容器，源码 `:ro` 只读挂载，跑 `aqa worker-exec --task-id <id>`，结束即毁；
     - `kubernetes`（[k8s_driver.py](../src/aqa/sandbox_driver/k8s_driver.py)）：在 `aqa-sandbox` 命名空间创建一次性 `batch/v1` Job 与临时 Secret，结束后自动清理。
   - 容器镜像定义见 [sandbox/Dockerfile](../sandbox/Dockerfile)（Python 3.12 + `claude-agent-sdk` + Playwright Chromium + `git` / `ripgrep` + 中文字体，并刻意移除 `curl` / `wget`）。
4. **大模型（LLM）与 Provider Proxy**：
   - Agent 子进程里**根本没有上游大模型的真实 API Key**。[runner.py](../src/aqa/agent/runner.py) 用 [secrets.py](../src/aqa/secrets.py) 的 `sign_task_token` 签发一个有时效的 HMAC 任务令牌，把 `ANTHROPIC_BASE_URL` 指向独立的 Node 代理服务 [services/provider-proxy](../services/provider-proxy/src/proxy.ts)（`:8790`）。
   - Proxy 验完令牌后，按 `config/models.yaml` 的工作流路由解密真实 Key、完成 Anthropic ⇄ OpenAI / 苍穹签名协议转换并记录 Token 与费用，支持前端改配置后热重载。

---

## 5. 6 条核心工作流如何协同？（项目信息与测试用例怎么流转）

v2 不是让十几个 Agent 在群里自由聊天，而是**“数据库主轴状态流转 + 任务级串并行调度 + 实时 SSE 事件流”**，所有核心编排都在 [workflows_db.py](../src/aqa/workflows_db.py)：

1. **W0 冷启动沉淀（`run_w0_cold_start`）**  
   汇总解析后的知识文档 + 挂载本地代码库 → 派 Agent 读文档和关键代码 → 调 `save_business_rules` 把提炼出的业务规则存入 `business_rules` 表。
2. **W1 需求设计与用例生成（`run_w1_requirement_design`）**  
   把该版本的解析后需求文档、业务规则、各端接口契约、历史避坑模式一起拼进上下文，同时允许 Agent 自己用 `Read`/`Grep` 翻代码、用 `query_readonly_db` 查真实数据 → 调 `save_test_cases` 批量写入五维测试用例草稿（状态为待评审）。
3. **W1.5 AI 辅助评审（`run_w15_case_review`）→ 人工关卡 ①**  
   加载团队自定义的评审检查清单，派 Agent 逐条评审草稿并给出修改建议（可自动修订草稿）→ **人工在界面确认用例生效**，确认后预期字段即被锁定。
4. **W2 自动化脚本生成（`run_w2_script_generation`）**  
   为每条待自动化用例单独派一个聚焦的 Agent 子任务：读取已锁定的用例预期 + 源码路由 + 运行时夹具说明 → 编写 `pytest` 脚本 → 调 `save_verified_script` 通过 AST 断言守卫检查后入库。
5. **W3 确定性执行与失败分诊（`run_w3_execute_run`）→ 人工关卡 ②**  
   **先不调 AI**：平台通过 [execution.py](../src/aqa/execution.py) 在独立子进程里确定性跑完 `pytest`（只向该执行子进程注入必要凭证和清理钩子）；**只针对失败的用例**，把报错堆栈、接口日志、截图证据喂给分诊 Agent，让它调用 `submit_diagnosis` 判断是 `product_defect`（进人工缺陷确认队列）、`script_issue`（受控自愈重跑）、`env_issue` 还是 `expectation_outdated`。
6. **W4 AI 自主探索（`run_w4_exploration`）**  
   不依赖预设脚本，Agent 按指定测试视角（如越权检查、边界挑刺、跨端联动）通过 `browser_*` MCP 工具操作真实浏览器，直接用 `report_finding` 报缺陷或用 `propose_test_case` 沉淀用例草稿。

---

## 6. 三道确定性硬守卫（防 AI 作弊、防越权、防搞坏环境）

再聪明的大模型也有可能“为了交差偷改断言”或“乱跑危险命令”，v2 用 **3 道代码级硬守卫** 兜死底线：

1. **守卫 ① `PreToolUse` 工具与路径守卫（[guard/hooks.py](../src/aqa/guard/hooks.py)）**  
   每次 Agent 想调内置工具前都会先被 `GuardPolicy` 拦截检查：
   - 禁止读取 `.env`、`.ssh`、`.kube`、`.pem`/`.key`、`config/models.yaml` 等敏感文件；
   - 被测代码库只读，只允许在当前会话自己的 `work/` 目录写文件；
   - 禁止在 `Bash` 里直接运行 `pytest`、`mysql`/`psql`/`redis-cli`、`curl`/`wget`、`kubectl`/`docker`、`git commit/push` 等命令——想跑测试必须走 `mcp__aqa__run_tests`，想查库必须走 `mcp__aqa__query_readonly_db`。
2. **守卫 ② `sqlglot` 只读 SQL AST 守卫（[guard/sql.py](../src/aqa/guard/sql.py)）**  
   `check_readonly_sql` 不只是简单的关键词正则，而是用 `sqlglot` 把 SQL 解析成完整语法树：拒绝多语句、拒绝任何写/删/改/锁表 AST 节点、拒绝 `sleep`/`load_file`/`outfile` 等危险函数，并强制补上 `LIMIT`；最后叠加数据库会话级只读模式（`SET SESSION TRANSACTION READ ONLY` / `conn.read_only = True`）。
3. **守卫 ③ Python AST 断言防削弱守卫（[guard/assertions.py](../src/aqa/guard/assertions.py)）**  
   约定所有脚本必须使用运行时提供的 `check("E1", actual, op, expected)` 和 `check_ui("E2", locator, state)`：
   - 静态解析脚本 AST，确保测试点里**每一条已锁定的预期编号都有对应的断言**，且核心 `key_values` 必须出现在期望值里（防止把 `403` 改成 `200`）；
   - 禁止 `@pytest.mark.skip` / `xfail` 或用 `try/except` 吞掉断言异常；
   - 在脚本自愈时，用 `compare_for_heal` 强制比对修改前后每条预期编号的 `(操作符, 期望值)` 集合必须 **100% 一致**——AI 只能修“怎么定位元素/怎么构造前置步骤”，绝不允许改“测什么结果”。

---

## 7. 如何做到“通过 AI 智能体驱动测试”？（关键设计精髓总结）

总结下来，AQA v2 之所以能让 AI 真正干测试的活而不至于失控，靠的是这 4 根支柱：
1. **给真眼睛和真手脚，不让 AI 瞎猜**：源码只读挂载 + 多格式解析 + 只读库直查 + 带编号控件快照的真实浏览器，让 AI 基于真实系统状态做设计与探索。
2. **把危险能力收归平台进程内 MCP + 代理网关**：大模型和 Agent 子进程摸不到真实模型 Key、数据库连接串和账号明文密码。
3. **把底线交给确定性代码和一次性沙箱容器**：`PreToolUse`、SQL 语法树、AST 断言锁、容器只读与网络隔离，全部不依赖大模型“自觉”。
4. **人机协同卡在最高杠杆的两步**：AI 干完 90% 的读文档、写用例、写脚本、逛页面、查初因重活；人只做“用例确认锁定”和“缺陷确认入库”两个拍板动作。

---

## 8. 核心代码速查索引

| 关注点 | 关键文件路径 |
| :--- | :--- |
| **Agent 会话启动、工作目录/Skills 准备与事件采集** | [src/aqa/agent/runner.py](../src/aqa/agent/runner.py) |
| **进程内 MCP 工具（查库 / 测试点 / 脚本 / 分诊）** | [src/aqa/agent/tools.py](../src/aqa/agent/tools.py) |
| **W0 / W1 / W1.5 / W2 / W3 / W4 全流程编排与其余 MCP 工具** | [src/aqa/workflows_db.py](../src/aqa/workflows_db.py) |
| **各工作流系统提示词与任务模板** | [src/aqa/agent/prompts.py](../src/aqa/agent/prompts.py) |
| **5 套 AI 测试规范（Skills）** | [skills/](../skills/) |
| **多格式文档与原型图解析** | [src/aqa/ingest/parser.py](../src/aqa/ingest/parser.py) |
| **AI 自动登录与 4 种手动鉴权策略** | [src/aqa/runtime/auth.py](../src/aqa/runtime/auth.py) |
| **自主探索浏览器会话与危险点击拦截** | [src/aqa/exploration.py](../src/aqa/exploration.py) |
| **只读数据库执行（MySQL / PostgreSQL）** | [src/aqa/runtime/db.py](../src/aqa/runtime/db.py) |
| **独立子进程 pytest 执行器** | [src/aqa/execution.py](../src/aqa/execution.py) |
| **三道硬守卫（Hooks / SQL AST / 断言防削弱）** | [hooks.py](../src/aqa/guard/hooks.py) · [sql.py](../src/aqa/guard/sql.py) · [assertions.py](../src/aqa/guard/assertions.py) |
| **沙箱派发与 Docker / K8s 容器驱动** | [dispatcher.py](../src/aqa/sandbox_driver/dispatcher.py) · [docker_driver.py](../src/aqa/sandbox_driver/docker_driver.py) · [k8s_driver.py](../src/aqa/sandbox_driver/k8s_driver.py) · [Dockerfile](../sandbox/Dockerfile) |
| **模型协议转换代理（Provider Proxy）与令牌加解密** | [services/provider-proxy/src/proxy.ts](../services/provider-proxy/src/proxy.ts) · [src/aqa/secrets.py](../src/aqa/secrets.py) |

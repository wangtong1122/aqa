# 工作流智能体原生上下文挂载与极致测试效果闭环升级方案

> 本文整理自两轮 `/grill-me` 深度架构访谈与全栈代码审计共识，旨在彻底解决当前 `aqa-v2` 智能体测试过程中的“信息饥饿”“盲写失真”“长上下文失焦”“白盒顺从洗白 Bug”“代理层吞图失明”以及“0 执行假通过 / 偶发误报”问题。**在不计较 Token 与执行耗时成本、以极致 AI 测试效果为唯一最高优先级**的前提下，为现有 6 条工作流智能体构建全量项目原生挂载底座、红蓝对抗闭环、多模态视觉走查与严苛实跑验证体系。

> [!IMPORTANT]
> **状态：已落地（bf3fcad）**（二次深度对齐修订日期：2026-12-11）。本文规划的 `src/aqa/context/`（含 `code_map_collector.py` / `account_data_map.md`）、`Task` 受控子智能体放开、`case_design` 内嵌红蓝对抗评审补漏闭环、`inspect_image` / `probe_ui_page` / `report_spec_conflict` / `describe_db_schema` / `git_inspect` / `probe_api` / `search_project_assets` 工具、`provider-proxy` 多模态 `tool_result` 透传修复、脚本运行期预期 100% 命中 + 连续双跑幂等 + 多次隔离复现门禁、`verification_status` 字段、`context-status` / `context-refresh` 接口等均**已在 `bf3fcad` 落地**；§1「现状诊断」保留作为升级前基线记录。当前已实现的行为请以 [system-guide.md](system-guide.md) 为准。

---

## 1. 背景与现状诊断（全栈代码审计结论）

通过对 `aqa-v2` 后端工作流、Agent 运行器、AST/PreToolUse 守卫、自主探索引擎及 `provider-proxy` 协议转换层的逐行梳理，明确了制约当前 AI 测试上限的 **7 类真实短板**：

1. **角色范围对齐**：当前系统运行 **6 条核心工作流智能体**（`rule_extraction` 规则提炼、`case_design` 多维用例设计、`case_review` 用例评审、`script_generation` 脚本生成、`failure_triage` 失败诊断与自愈、`exploration` 自主探索含 5 种测试人设）以及 2 个单轮辅助能力（`ai_login` / `vision`）。本次升级聚焦把这 **6 条核心工作流** 做到极致，并彻底打通 `vision` 多模态协同链路。
2. **资产重度截断、代码扫描浅层截断与 `trace` 溯源闲置**：
   - `src/aqa/workflows_db.py` 与 `src/aqa/agent/runner.py` 对需求文档（`[:8000]` / `[:4000]`）、知识库（`[:4500]` / `[:3000]` / `[:20000]`）、业务规则（`[:40]` / `[:25]`）、缺陷模式（`[:15]`）存在硬截断；Prompt 与 Skills 中充斥“控制在 10~15 次文件读取”“最多修改 3 轮”等省 Token 约束。
   - `src/aqa/ingest/parser.py` 的 `scan_local_repo_summary` 硬截断在**前 200 个文件**且仅罗列文件名，未预提取「前端路由/按钮指令 ↔ 后端接口/权限注解/DTO ↔ 数据库表」语义图谱，也未探测在线 OpenAPI/Swagger。
   - `BusinessRuleRow.trace` 与 `TestCaseRow.trace` 字段在数据库表中已存在，但落库工具从未写入或校验，模型编造接口/表名无法被拦截，`select-by-diff` 智能圈选回归也只能靠标题关键词盲猜。
3. **单上下文长轮次注意力稀释 & 设计↔评审未形成自动补漏闭环**：
   - `src/aqa/agent/runner.py` 的 `DISABLED_TOOLS` 禁用了 `Task` 子智能体工具，全量挂载后单个上下文连续读取数十个源码文件跑百轮极易出现中后程遗忘与偷懒。
   - `case_design` 与 `case_review` 彼此割裂；且 `workflows_db.py:run_case_review` 即便开启 `auto_fix=True`，也**不会自动创建 `missing_scenarios` 漏测用例**、不会将 `reject` 重复/无效用例置为淘汰状态，且 `revised` 无法修正错误的 `actor`、`surfaces`、`kinds`、`rule_ids` 或 `trace`。
4. **白盒顺从偏差风险与需求-源码冲突通道缺失**：
   - 全量挂载源码后，若不严格区分“怎么调”与“测什么”，当研发漏写权限注解或参数校验时，大模型极易顺从缺陷代码写出“预期返回 200”的用例，把真 Bug 洗白成绿灯。
   - `rule_extraction` 每次执行只盲目追加新 `BR-xxxx` 规则（无去重/更新机制），且未实现 `SurfaceContractRow`（多端契约）自动提炼工具；平台数据库工作流缺少发现“需求与源码不一致 / 静态代码隐患”时的直报落库通道。
5. **脚本实跑的「0 执行假通过」「清理失效脏脚本」与「偶发误报」三大漏洞**：
   - **0 执行假通过**：`src/aqa/guard/assertions.py` 仅做静态 AST 检查，而 `submit_script` 只看 pytest 退出码——若 `check("E1", ...)` 写在空列表 `for` 循环或未命中的 `if` 分支内，运行期 0 次触发也能绿灯落库。
   - **清理报错不阻断与非幂等**：`RunContext.run_cleanups()` 捕获异常写入 `cleanup_results` 但不令测试失败，也未做连续双跑幂等验证，导致“首跑能过、留脏数据、二跑必挂”的脆弱脚本混入回归池。
   - **复现重跑未生效**：`src/aqa/config.py` 定义了 `repro_times=2`，但 `workflows_db.py` 硬编码 `repro_count=1, repro_total=1`，未真正执行多次隔离重跑，无法区分稳定必现 Bug 与环境抖动/竞态偶发问题。
6. **多模态视觉链路在代理层被静默抹除**：
   - `services/provider-proxy/src/translator/anthropic-chat-translator.ts` 在转换 `tool_result` 时将所有图片块硬编码替换为 `"[image omitted in tool result]"`，导致走 OpenAI/苍穹协议的主模型调用 `Read` 查看失败截图或原型图时**完全失明**。
   - `src/aqa/api/routers/rules_knowledge.py` 的 `import_history_files` 调用 `parse_file` 时漏传了 `vision` 参数；`parser.py` 解析 PDF / Word 时也未抽取文档内嵌流程图与原型截图送交视觉模型。
7. **UI 实时 DOM 感知缺失、灰盒探索截断与数据库/Git 盲区**：
   - 缺少只读 `probe_ui_page` 页面探针，UI 脚本编写前无法轻量探测真实渲染后的弹窗与无障碍树。
   - `src/aqa/exploration.py` 的 `SNAPSHOT_JS` 硬截断**前 60 个交互元素**与 1600 字正文，步数上限被锁在 `<= 60`，缺少下拉选择/悬停/Toast 报错提取；网络监听仅捕获 `HTTP >= 400`，完全漏掉了国内系统最普遍的 **HTTP 200 + 业务错误码**（如 `{"code": 500}`）以及**前端隐藏但后端 HTTP 200 JSON 明文返回敏感字段/跨部门数据**的越权泄露；上报缺陷也无完整 HTTP 证据链与当场复现实证。
   - 缺失本地仓 Git 历史/热点/Diff 快照；数据库缺少全库 DDL、状态枚举 `DISTINCT` 分布、角色字典小表全貌、测试账号数据归属映射（`account_data_map.md`）及 `[AQA-TEST]` 残留脏数据扫描；`ReadonlyDB` 在 `local` 模式下未协程安全地注入 `extra_env`。

---

## 2. 已对齐的核心设计决策总表

| 维度 | 最终对齐决策 |
| :--- | :--- |
| **目标范围** | 聚焦现有 **6 条核心工作流智能体**（`rule_extraction` / `case_design` / `case_review` / `script_generation` / `failure_triage` / `exploration` 含 5 种人设）并打通 `vision` 多模态协同，不新增冗余工作流角色 |
| **子智能体分工与对抗闭环** | ① **放开受控 `Task` 只读子智能体**（继承同一套模型环境锁定与 `PreToolUse` 安全护栏），由主智能体按仓/模块/库表派发子会话并行深挖，彻底解决百轮长上下文失焦；<br>② **用例设计默认内嵌红蓝对抗闭环**：`case_design` 生成初稿后，自动在独立干净上下文启动 `routes.case_review` 挑刺评审智能体，直接全字段修订瑕疵用例、淘汰重复项，并**自动把 `missing_scenarios` 漏测场景补齐落库**（独立 `case_review` 工作流同步具备同等全字段修订与补漏能力） |
| **四大原生数据源深度挂载** | ① **多仓源码 + 全仓语义图谱 `code_map`**：纯本地 `local_path` 只读挂载（禁改宿主机工作区）；按 Git HEAD Commit 缓存预构建全仓无截断 `code_map`（后端全量接口/权限注解/DTO + 前端路由/按钮权限指令 + 被测环境可达时自动抓取只读 OpenAPI/Swagger）；<br>② **Git 历史与变更**：任务前只读采集分支、HEAD、近期提交、热点文件与 Diff；任务中支持 `git_inspect` 与只读 `git` 命令；<br>③ **只读数据库深层画像**：全库表/视图 DDL + 每表前 3~5 行脱敏样例 + **状态/类型/枚举列 `DISTINCT` 分布统计** + **字典/角色/权限配置小表全量脱敏快照** + **`account_data_map.md` 测试账号关联数据与跨部门越权靶标画像** + **`[AQA-TEST]` 残留脏数据检测告警**（30 分钟缓存 + 一键刷新）；<br>④ **平台全量业务与测试资产**：无截断需求原文、原图与 **PDF/Docx 内嵌图视觉解析产物**、全量知识库、全量业务规则、多端契约、未废弃用例、已通过参考脚本、历史缺陷与缺陷模式、完整运行证据 |
| **真值纪律、冲突双通道与强溯源** | ① **严分「怎么调」与「测什么」**：URL/方法/入参结构/选择器/列名 **100% 以源码、`code_map` 与库表为准**；业务权限/计算口径/状态流转/异常拦截 **严格以需求文档 + 业务规则 + 安全边界基线为最高真值**，绝不顺从有缺陷的代码改弱预期；<br>② **冲突与静态隐患双通道**：发现需求与源码矛盾或源码漏写权限/校验时，既按正确预期生成抓 Bug 用例，又通过新增 `report_spec_conflict` 直接登记待确认冲突/静态缺陷单（`source_kind="spec_conflict"`）；<br>③ **规则去重契约化与 `trace` 硬校验**：`rule_extraction` 支持已有规则去重/增量更新并自动维护 `SurfaceContractRow` 多端契约；保存规则与用例**强制校验真实 `trace`**（关联 `repo:file:line`、接口路径、库表名），直接驱动 `select-by-diff` 精准命中 |
| **多模态视觉全链路** | ① 新增平台 MCP 工具 `inspect_image`（支持单图精读与“**原型图 vs 实跑截图**”多图并排视觉走查比对，自动路由至 `routes.vision` 多模态模型，主模型为纯文本也能看图）；<br>② 修复 `provider-proxy`：模型配置新增 `supports_vision`，对原生多模态主模型保留并转换 `tool_result` 中的图片块，对纯文本主模型返回明确指引调用 `inspect_image`；<br>③ 补齐知识库图片导入与 PDF/Docx 内嵌插图的自动视觉解析 |
| **全员工具与安全底线** | 全员统一开放 `Read / Grep / Glob / Bash / Write / Edit / Task` + 统一平台 MCP 工具集（含 `probe_api`、`probe_ui_page`、`inspect_image`、`git_inspect`、`describe_db_schema`、`query_readonly_db`、`search_project_assets`、`report_spec_conflict`），死守 **4 条安全底线**：① 被测代码仓只读；② 数据库只读；③ 账号凭证与系统密钥对 Agent 永不可见；④ 禁止提权/容器逃逸/未授权外联 |
| **脚本严苛准入与多次复现** | 脚本生成（`script_generation`）接入 `run_tests` 实跑三态落库（`passed` / `product_defect` / `unverified`）并叠加严苛防作弊门禁：<br>① **运行期 100% 真实命中**：静态 AST 守卫通过 + `outcomes.json` 中每条锁定预期 `E1..En` 运行期实际触发次数 `>= 1` + `cleanup_results` 零报错；<br>② **连续双跑幂等门禁**：`passed` 脚本与 `failure_triage` 自愈脚本落库前，平台强制执行**连续 2 次幂等实跑**（按测试账号加互斥锁防并发互踢 401），两遍全绿才准入；<br>③ **真实多次隔离复现**：疑似失败与 `product_defect` 自动执行 `repro_times`（如共 3 次）隔离重跑，如实记录 `3/3`（稳定必现缺陷）或 `1~2/3`（偶发/竞态缺陷）及全套证据链 |
| **深度诊断与灰盒探索** | 放宽轮次上限（100~160 轮可配置）并全面重写 Skills；`failure_triage` 结合完整证据、`inspect_image` 截图核验与 `git_inspect` Commit/代码行精准归因；`exploration` 升级为**弹窗优先无盲截分层快照**（补齐 `select`/`hover`/Toast/表单报错提取，步数上限放开至 200 步）+ **全量 XHR/Fetch 抓包**（自动识别 **HTTP 200 业务错误码** 并审查 **JSON 响应体敏感字段越权泄露**）+ **当场调用 `probe_api`/`run_tests` 复现实证并沉淀可重放脚本** |
| **范围边界（明确不改动项）** | **维持现有缺陷中心与质量进化中心（`src/aqa/api/routers/runs_defects.py`）的人工确认及模式库流转逻辑不变**，不额外引入自动细粒度缺陷模式提炼或 `rejected_fp` 误报负反馈账本 |

---

## 3. 总体架构与 `.aqa-context/` 目录规范

### 3.1 数据挂载、多模态代理与双阶段验证架构

```mermaid
flowchart TB
    subgraph Sources["四大原生信息源"]
        Repos["本地多仓源码 (local_path, 只读)"]
        Git["本地 Git 历史 / 热点 / Diff (只读)"]
        DB["只读业务库 (MySQL / PostgreSQL)"]
        Assets["平台全量资产 + 原型图/PDF/Docx 内嵌图"]
    end

    subgraph Hub["统一上下文与语义图谱引擎 (aqa.context)"]
        GitCol["git_collector.py<br/>safe.directory=* 只读快照"]
        CodeCol["code_map_collector.py<br/>按 HEAD 缓存全仓接口/权限/DTO/路由 + OpenAPI"]
        DBCol["db_schema_collector.py<br/>DDL + 枚举分布 + 字典小表 + 账号数据画像 + 脏数据检测"]
        CtxHub["ProjectContextHub<br/>无截断物化 .aqa-context/ + trace 真实性校验器"]
    end

    subgraph Runtime["Agent 运行时、子智能体与多模态网关"]
        Workdir["会话工作区 work/<br/>CLAUDE.md 真值纪律导航 + .aqa-context/"]
        Tools["全员工具集: Read/Grep/Glob/Bash/Write/Edit/Task<br/>+ probe_api / probe_ui_page / inspect_image / report_spec_conflict"]
        Proxy["provider-proxy + routes.vision<br/>supports_vision 图片块透传 & VLM 双图视觉比对"]
        Guard["PreToolUse 护栏 + AST/运行期断言守卫 + 账号会话互斥锁"]
    end

    subgraph Workflows["六大工作流深度闭环"]
        RuleExt["业务规则与多端契约提炼<br/>(去重更新 + trace 硬校验)"]
        CaseDes["五维用例设计 + 内嵌红蓝对抗评审<br/>(自动修订 + 自动补齐漏测场景)"]
        CaseRev["源码+真库级独立用例评审<br/>(全字段修订 + 补漏 + 冲突提单)"]
        ScriptGen["脚本实跑三态闭环<br/>(预期100%命中 + 双跑幂等 + 3次复现)"]
        Triage["失败根因诊断与自愈<br/>(多次复现证据 + Git归因 + 自愈双跑)"]
        Explore["源码+DB+XHR抓包灰盒探索<br/>(HTTP 200业务异常/越权泄露 + 当场实证)"]
    end

    Repos --> GitCol --> CtxHub
    Repos --> CodeCol --> CtxHub
    Git --> GitCol
    DB --> DBCol --> CtxHub
    Assets --> CtxHub
    CtxHub --> Workdir --> Workflows
    Tools --> Workflows
    Tools <--> Proxy
    Guard -.->|"越界写拦截 / 0命中防作弊 / 防互踢"| Tools
```

### 3.2 工作区 `.aqa-context/` 标准目录结构

每次任务启动前，由 `ProjectContextHub` 在 `<session_dir>/work/.aqa-context/` 物化以下完整结构：

- `.aqa-context/INDEX.md`：全量上下文全景导航表（目录说明、条目统计、建议阅读顺序、真值优先级提示）
- `.aqa-context/MANIFEST.json`：结构化挂载清单与统计摘要，同步写入 `agent_init` 事件与 `agent_telemetry.context_manifest`
- `.aqa-context/project.json`：项目信息、多端入口 `surfaces`、多端契约、公开测试账号清单及属性（不含任何密钥凭证）
- `.aqa-context/repos/README.md` 与 `<repo_name>` 只读目录软链（目标落于 `read_roots`，天然受护栏只读保护）
- `.aqa-context/code_map/`（**按 `<repo_name>@<head_sha>` 缓存的全仓无截断语义契约索引**）：
  - `SUMMARY.md`：各仓技术栈、Controller/Router 总数、前端路由总数、权限注解体系与在线 OpenAPI 抓取状态
  - `backend_apis.md` & `backend_apis.json`：全仓后端接口清单（HTTP 方法、完整路径、`repo:file:line`、权限/角色注解如 `@PreAuthorize` / `Depends`、入参/出参 DTO 字段与校验约束）
  - `frontend_routes.md` & `frontend_routes.json`：全仓前端路由表（URL Path、视图组件路径、路由 meta 权限、页面内 `v-permission`/`v-hasPermi` 按钮指令、页面关联调用的后端 API 清单）
  - `openapi/<surface_code>.json`：当被测环境白名单地址暴露 `/openapi.json`、`/v3/api-docs` 或 `/v2/api-docs` 时自动只读拉取的实时接口契约快照
- `.aqa-context/git/<repo_name>/`：
  - `info.json`（当前分支、HEAD Commit、作者、提交时间、未提交改动统计）
  - `recent_log.md`（最近 40 次提交日志与 `--stat`）
  - `hotspots.md`（近 100 次提交高频变更文件 TOP 50）
  - `recent_diff.patch`（工作区相对 HEAD 与最近 10 次提交只读补丁，单仓上限 512KB 防二进制文件膨胀）
- `.aqa-context/db/<db_name>/`：
  - `README.md` & `meta.json`（方言、采集时间戳、TTL、表/视图总数、告警信息）
  - `SUMMARY.md`（全库表/视图清单、近似行数、表注释、主外键拓扑关系）
  - `tables/<table_name>.md`（完整字段定义、列注释、索引外键、完整 DDL、前 3~5 行自动脱敏样例 + **低基数状态/类型/枚举列 `DISTINCT` 值分布与空值率统计**）
  - `dictionaries/<table_name>.md`（字典表、角色表、菜单权限配置表等 `<= 500` 行关键配置小表的**全表脱敏快照**）
  - `account_data_map.md`（**测试账号数据归属与越权靶标画像**：结合已登记测试账号的部门/角色/租户/用户属性，预统计各账号名下有效业务数据量及跨部门/跨角色对比靶标 ID）
  - `dirty_data_report.md`（各表匹配 `data_prefix` 如 `[AQA-TEST]%` 的历史残留测试记录统计，防唯一键撞车）
- `.aqa-context/rules/`：`all_rules.md` 与按分类拆分的 `<category>.md`（全量启用业务规则及已有 `trace`，无截断）
- `.aqa-context/contracts/contracts.md`（全量多端交互契约 `SurfaceContractRow`）
- `.aqa-context/knowledge/`：`INDEX.md` + 每份知识库文档全文及提取出的内嵌图片路径（无截断）
- `.aqa-context/requirements/`：`index.md`、`CURRENT_REQUIREMENT.md`（若指定需求）、各需求 `<slug>/requirement.md`、`files/<filename>.md`（完整 `parsed_md`）及 `images/`（原型图原图与 PDF/Docx 提取出的内嵌流程图/界面图软链或路径）
- `.aqa-context/assets/`：
  - `test_cases.md` 与 `test_cases.json`（版本/项目内全部未废弃用例及 `trace`）
  - `reference_scripts/`（同项目近期最多 15 个 `verification_status == "passed"` 的双跑幂等通过脚本范例）
  - `defects.md` 与 `defect_patterns.md`（历史有效缺陷与缺陷模式库全量清单）
- `.aqa-context/evidence/<run_id>/`（脚本试跑与失败诊断挂载的完整运行证据目录，含主运行及各次复现重跑的 `http.jsonl`、`db.jsonl`、`dom-*.html`、`screenshot-*.png`、`stdout.txt`、`stderr.txt`、`outcomes.json`）

---

## 4. 分步详细实施方案

### Step 1：数据库 Schema 轻量升级与多格式文档内嵌图视觉解析
1. **`src/aqa/db/tables.py` & `src/aqa/db/session.py`**：
   - 在 `TestScriptRow` 新增字段：
     - `verification_status: Mapped[str] = mapped_column(String(24), default="passed")`（取值：`passed` | `product_defect` | `unverified`）
     - `verification_note: Mapped[str] = mapped_column(Text, default="")`
   - 在 `init_db()` 的轻量列补齐逻辑中自动检查并 `ALTER TABLE test_scripts ADD COLUMN ...`，保证存量 SQLite 与 PostgreSQL 平滑无损升级。
   - `DefectRow.source_kind` 在保持现有表结构与缺陷中心流转逻辑完全不变的前提下，新增取值 `"spec_conflict"`（需求/源码静态冲突审计发现），并在前端 `web/src/utils/labels.ts` 补充中文标签映射。
2. **`src/aqa/api/routers/test_cases.py`**：
   - `_case_view()` 返回的 `latest_script` 补充 `verification_status`、`verification_note` 以及用例 `trace` 字段。
3. **`src/aqa/ingest/parser.py` & `src/aqa/api/routers/rules_knowledge.py`**：
   - 修复 `rules_knowledge.py:import_history_files`，复用 `_vision_params(project_id)` 将 `vision_endpoint` / `vision_token` / `vision_model` 传入 `parse_file()`，确保导入知识库的历史原型图自动完成视觉解析。
   - 升级 `parser.py` 的 `_parse_pdf`（利用 `pypdf` `page.images`）与 `_parse_docx`（利用 `python-docx` `doc.part.rels` 中的 `image/*` 关系）：自动将文档内嵌的流程图、状态机图、原型截图落盘至同级 `<file_stem>_assets/` 目录；当已配置 `routes.vision` 时自动调用多模态模型将插图转写为结构化 Markdown 嵌入对应章节，同时保留图片文件供后续 `inspect_image` 查阅。

### Step 2：Provider Proxy 多模态图片块透传修复 (`services/provider-proxy/`)
1. **模型多模态能力标识 (`services/provider-proxy/src/config.ts`, `src/aqa/config.py`, `src/aqa/api/routers/cockpit_evolution.py`)**：
   - 在 `models.yaml` 的单模型定义中新增布尔配置 `supports_vision: boolean`（默认 `false`），前后端模型配置接口同步支持读写与回显。
2. **协议转换层升级 (`services/provider-proxy/src/translator/anthropic-chat-translator.ts` & `proxy.ts`)**：
   - `translateAnthropicRequestToOpenAiChat(rawBody, fallbackModelName, options?: { supportsVision?: boolean })` 根据目标模型 `supports_vision` 分流处理 `tool_result` 中的 `{ type: "image", source }` 块：
     - 当 `supportsVision === true` 时：保留 `role: "tool"` 文本结果，同时将 `tool_result` 内携带的 Base64 图片自动提取并紧随其后追加一条 `role: "user"` 的 OpenAI `image_url` 多模态消息块，使原生多模态主模型调用内置 `Read` 读取 `.png/.jpg/.webp` 时直接看见高清像素；
     - 当 `supportsVision === false` 时：不再静默丢弃，而是替换为明确工具指引 `"[当前主模型为纯文本端点，未直接注入原始图片像素；请立即调用 mcp__aqa__inspect_image 工具解析或比对该图片]"`，同时避免向纯文本上游发送 `image_url` 引发 HTTP 400。

### Step 3：新增统一项目上下文与全仓语义图谱引擎 `src/aqa/context/`
1. **`src/aqa/context/git_collector.py`**：
   - 统一使用 `git -c safe.directory=* -C <repo_path>` 只读采集（`timeout=15`），绝不执行任何修改工作区、索引或分支的操作。
   - 提供 `inspect_repo_git(repo_path)` 与 `collect_repo_git_snapshot(...)`（生成 `info.json`、`recent_log.md`、`hotspots.md`、`recent_diff.patch`），对非 Git 目录平稳降级说明。
2. **`src/aqa/context/code_map_collector.py`（新增全仓无截断语义索引器）**：
   - 缓存路径：`workspace_root() / "context_cache" / <project_id> / "code_map" / <repo_name>_<head_sha>/`，同一 Commit 秒级命中复用。
   - 彻底取消 200 文件限制，遍历全仓源码（自动忽略 `node_modules`、`dist`、`target`、`.venv` 等构建产物），静态提取：
     - **后端接口与权限图谱**：识别 FastAPI/Flask/Django 路由装饰器与 `Depends`、Spring Boot `@RequestMapping/@GetMapping/@PostMapping` 与 `@PreAuthorize/@RequiresPermissions` 及 `@Valid` DTO 类字段、Go Gin/Echo 路由注册，输出完整路径、方法、源码行号与鉴权注解；
     - **前端路由与指令图谱**：解析 Vue Router / React Router 路由表、页面视图组件、`v-hasPermi` / `v-permission` 权限指令及 `src/api/` 接口请求封装；
     - **在线只读 OpenAPI 探测**：对白名单内 `base_urls` 自动尝试只读 GET 常见契约端点（`/openapi.json`、`/v3/api-docs`、`/swagger.json`、`timeout=5s`），命中后落盘至 `.aqa-context/code_map/openapi/`。
3. **`src/aqa/context/db_schema_collector.py`（深层只读数据库画像器）**：
   - 缓存路径：`workspace_root() / "context_cache" / <project_id> / "db" / <db_name>/`，默认 TTL `1800` 秒（`AQA_DB_SCHEMA_CACHE_TTL_S` 可配）。
   - 敏感列名正则自动脱敏：匹配 `password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|salt|cookie|session|credential|id_?card|identity|bank_?card|cvv|mobile|phone|email` 的非空列值统一掩码为 `"***MASKED***"`。
   - 统一通过协程安全的 `ReadonlyDB(cfg, dsn_overrides=extra_env)` 兼容 MySQL 与 PostgreSQL 采集：
     1. 全库表/视图 DDL、列注释、主外键与近似行数 + 每表前 3~5 行脱敏样例；
     2. **状态/类型/枚举列分布统计**：对命名或注释含 `status|state|type|kind|role|level|flag|stage|audit|phase` 或枚举类型的列执行只读 `SELECT col, COUNT(*) FROM tbl GROUP BY col LIMIT 30`，揭示真实存在的业务状态集合；
     3. **字典/角色/权限小表全量脱敏快照**：对表名匹配 `dict|role|perm|menu|config|enum` 且行数 `<= 500` 的配置表导出全表脱敏记录至 `dictionaries/`；
     4. **测试账号关联数据画像 (`account_data_map.md`)**：结合 `project.accounts` 公开属性（如 `user_id`、`dept_id`、`tenant_id`、`role`、`username`）匹配业务表归属列，汇总各测试账号名下已有数据量及跨部门/跨租户靶标样本；
     5. **残留测试数据扫描 (`dirty_data_report.md`)**：检测文本名称/编码列中带有 `project.environment.data_prefix`（如 `[AQA-TEST]%`）的残留记录数。
4. **`src/aqa/context/hub.py` & `src/aqa/context/__init__.py`**：
   - `_snapshot_project_assets`：在短事务 `with session_scope() as db:` 内一次性将全部平台记录快照为纯 Python 字典并立即释放连接，杜绝长耗时 I/O 锁死 SQLite。
   - `ProjectContextHub.materialize_task_context(...)`：物化完整 `.aqa-context/` 目录树、`INDEX.md`、`MANIFEST.json` 并返回 `extra_read_roots`（涵盖 `storage` 原型图与内嵌图目录）。
   - `verify_asset_trace(trace, repo_roots, db_tables, code_map)`：确定性校验智能体提交的 `trace`（校验 `code_refs` 引用的文件在挂载代码仓内真实存在、`db_tables` 在只读库表清单内真实存在；若引用不存在的文件或表则直接返回明确校验错误打回重查，彻底阻断幻觉资产落库）。

### Step 4：统一全员工具集、账号会话锁与安全/断言守卫升级
1. **`src/aqa/runtime/db.py` & `src/aqa/execution.py`**：
   - `ReadonlyDB.__init__(self, project: ProjectConfig, dsn_overrides: dict[str, str] | None = None)` 支持显式注入已解密 DSN，解决 `local` 模式下环境变量缺失问题并消除全局 `os.environ` 并发篡改竞态。
   - 新增进程内按项目+账号别名的异步/线程互斥锁 `ActorSessionLock`：在执行 `run_tests`、`probe_api`、`probe_ui_page` 及多次重跑复现时锁住涉及的测试账号，彻底防止单点登录（SSO）系统因并发登录互踢 Token 产生假 401 报错。
2. **`src/aqa/agent/tools.py`**：
   - 新增全员标配工具工厂 `unified_context_tools(...)`，挂载至全部 6 条工作流：
     - `list_accounts` / `list_databases` / `describe_db_schema` / `query_readonly_db`（带 `dsn_overrides` 与 `check_readonly_sql` 只读守卫）；
     - `git_inspect`：受控只读 Git 查询（`log` / `diff` / `show` / `blame` / `status`），严格限定在项目已配本地仓库内执行；
     - `probe_api`：白名单域名内的受控接口探针，内部复用托管账号别名登录鉴权，返回状态码、脱敏响应头与 JSON/文本响应预览，绝不向 Agent 暴露密码、Token 或 `Authorization` 原文；
     - `probe_ui_page`（**新增只读实时页面 DOM 探针**）：使用托管账号别名以无头 Playwright 只读打开白名单内目标路径，自动采集当前 URL、页面标题、**分层无障碍树（Accessibility Tree）与带稳定定位器候选（`role` / `label` / `placeholder` / `data-testid`）的可交互元素表**、弹窗/表格列头、控制台报错与异常接口，并将实时截图落盘至工作区供 `inspect_image` 查阅；
     - `inspect_image`（**新增多模态视觉精读与双图比对工具**）：接收 1~4 张允许读取范围内的图片路径（如需求原型图、文档内嵌流程图、页面探针截图、`run_tests` 失败截图）与具体审查问题，在平台侧自动调用 `routes.vision`（未单独配置时回退至 `supports_vision=True` 的模型）完成视觉元素提取或“**原型图 vs 真实渲染截图**”逐项差异比对；
     - `search_project_assets`：按关键字检索 `.aqa-context/` 中的规则、用例、代码契约、缺陷与知识库；
     - `report_spec_conflict`（**新增需求-源码冲突与静态隐患直报工具**）：当在规则提炼、用例设计或用例评审中发现“源码实现与需求/规则冲突”或“源码明显缺失鉴权/参数边界/终态保护”时，直接将冲突详情、预期行为、实际代码逻辑及 `repo:file:line` 证据登记为当前版本缺陷中心的 `pending_confirm` 待确认单（`source_kind="spec_conflict"`），无活跃版本时写入任务结果清单。
3. **`src/aqa/guard/hooks.py` & `src/aqa/guard/assertions.py`**：
   - **`hooks.py`**：保留全部既有敏感路径与高危命令拦截（确保既有守卫单测 100% 兼容）；新增 **Bash 只读仓写保护**（命令含重定向 `>`/`>>`、`tee`、`rm`、`mv`、`cp`、`sed -i`、`chmod` 等写操作且目标解析落入 `read_roots` 时直接拒绝）；放行针对 `read_roots` 的只读 `git -C <repo> log/diff/show/blame/status`、`rg`、`jq`、`wc`、`head` 等分析命令。
   - **`assertions.py`**：
     - 增强动态对账兼容性：当预期类型涉及数据库/跨端动态对账（如 `check("E2", api_amount, "==", db_amount)`）时，支持在 `actual` + `expected` 表达式及 `db.query/scalar` 调用参数中联合核验 `key_values` 锚点，避免合法动态变量对账被字面量检查误拒；
     - 新增运行期执行核验函数 `verify_runtime_execution(tp, run_record)`：强制校验① `tp.expectations` 中的**每一个预期编号 `E1..En` 在 `run_record.outcomes[].expectation_results` 中均至少实际执行过 1 次且全部 `passed=True`**（彻底堵死空循环或未命中 `if` 分支的 0 执行假通过）；② 所有 `cleanup_results` 均 `ok=True` 无报错。

### Step 5：升级 `AgentTask`、放开受控 `Task` 子智能体与轮次配置
1. **`src/aqa/config.py`**：
   - `RuntimeSettings` 全面放宽 6 条工作流轮次上限并补齐双跑/复现参数（均支持环境变量覆写）：
     - `max_turns_rule_extraction = 120` (`AQA_MAX_TURNS_RULE_EXTRACTION`)
     - `max_turns_case_design = 140` (`AQA_MAX_TURNS_CASE_DESIGN`)
     - `max_turns_case_review = 100` (`AQA_MAX_TURNS_CASE_REVIEW`)
     - `max_turns_script_generation = 120` (`AQA_MAX_TURNS_SCRIPT_GENERATION`)
     - `max_turns_failure_triage = 100` (`AQA_MAX_TURNS_FAILURE_TRIAGE`)
     - `max_turns_exploration = 160` (`AQA_MAX_TURNS_EXPLORATION`)
     - `script_max_rounds = 5` (`AQA_SCRIPT_MAX_ROUNDS`)
     - `script_idempotency_runs = 2` (`AQA_SCRIPT_IDEMPOTENCY_RUNS`，准入连续双跑次数)
     - `repro_times = 2` (`AQA_REPRO_TIMES`，失败额外隔离重跑复现次数，总计 `1 + repro_times = 3` 次)
2. **`src/aqa/agent/runner.py`**：
   - **放开受控子智能体 `Task`**：从 `DISABLED_TOOLS` 中移除 `"Task"`（继续禁用 `WebFetch`、`WebSearch`、`NotebookEdit`、`KillShell`、`BashOutput`）。由于 `build_agent_env` 已将全部模型档位封死为当前任务模型别名且 `PreToolUse` Hook 挂载在会话级，子智能体天然继承完全一致的只读安全护栏与任务 Token 审计。
   - `AgentTask` 新增 `context_manifest` 与 `prepare_workdir_hook`；`run_agent()` 初始化 `work` 目录后先执行 `prepare_workdir_hook(work)` 物化 `.aqa-context/` 并合并 `extra_read_roots`。
   - 重写 `render_claude_md(project, workflow, context_manifest=None)`：输出 `.aqa-context/` 全景导航、**真值优先级铁律（怎么调看源码/DB，测什么看需求/规则/安全基线）**、子智能体分工建议（按多仓/前后端/库表派发 `Task` 子智能体深挖后汇总）及 4 条安全底线，移除原 `[:20000]` 截断内联知识库逻辑。
   - `_summarize_tool_call()` 补齐 `Task`、`inspect_image`、`probe_ui_page`、`probe_api`、`git_inspect`、`describe_db_schema`、`search_project_assets`、`report_spec_conflict` 等工具的中文可读摘要。

### Step 6：全面改造 6 条工作流、对抗闭环与灰盒探索引擎
1. **统一工作流底座（`src/aqa/workflows_db.py`）**：
   - 全员统一内置工具：`ALL_BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "Edit", "Task"]`。
   - `_build_agent_telemetry(..., context_manifest=...)` 将 `.aqa-context/` 挂载清单持久化至任务遥测。
2. **业务规则与契约提炼 (`run_rule_extraction`)**：
   - 彻底取消“10~15 次文件读取”与“8~15 条规则”上限；引导主智能体利用 `Task` 子智能体结合 `.aqa-context/code_map/`、`.aqa-context/db/` 与全量知识库（含视觉解析后的原型图/内嵌流程图）全面梳理业务逻辑。
   - **规则去重/增量更新与 `trace` 硬校验**：`save_business_rules` 支持传入已有 `code`（如 `BR-0003`）执行版本递增更新或按标题+模块自动合并去重，杜绝重复跑冷启动产生成倍冗余规则；每条规则必填并通过 `verify_asset_trace` 硬校验。
   - **多端契约自动沉淀**：新增 `save_surface_contracts` 工具，自动从前后端 `code_map` 与共享库表中提炼并更新 `SurfaceContractRow`（发起端 → 接收端、共享接口、共享库表、同步规则）；发现源码缺失关键权限/校验保护时调用 `report_spec_conflict` 提单。
3. **五维测试用例设计 + 内嵌红蓝对抗评审闭环 (`run_case_design`)**：
   - **阶段一（主设计智能体，`routes.case_design`）**：极简导航 Prompt + 全量 `.aqa-context/` + `probe_api` / `probe_ui_page` / `inspect_image`；严守真值优先级铁律，遇到需求与代码冲突坚持按正确业务预期写抓 Bug 用例并调 `report_spec_conflict`；`save_test_cases` 强制校验真实 `trace`（关联源码文件、接口路径、数据库表）。
   - **阶段二（独立红蓝对抗评审智能体，`routes.case_review`）**：阶段一生成用例落库后，平台自动开启全新独立上下文运行 Critic 评审智能体，对照需求原文、原型图（可调用 `inspect_image`）、业务规则、`code_map` 全量接口权限表、`account_data_map.md` 与项目默认检查清单逐条挑刺：
     - 检查是否存在漏测分支/越权场景、是否存在“顺从代码 Bug 写弱预期”、是否存在模糊不可判定预期或遗漏 `setup_steps`/`teardown_steps`、测试账号与靶标数据是否匹配；
     - **直接闭环落库**：自动全字段修订 `needs_revision` 用例（支持修订 `title`、`module`、`dimension`、`priority`、`kinds`、`surfaces`、`actor`、`actors`、`preconditions`、`setup_steps`、`steps`、`teardown_steps`、`expectations`、`rule_ids`、`trace`、`rationale`），将重复/无效草稿置为 `rejected`，并**自动调用补漏工具将 `missing_scenarios` 实例化为正式待审测试用例（同样经 `trace` 硬校验）**，同时生成完整的 `TestReviewRow` 评审记录。
4. **独立测试用例评审 (`run_case_review`) 与精准 Diff 圈选 (`select_regression_by_diff`)**：
   - `run_case_review` 挂载全量 `.aqa-context/` 与 `review_input.json`；当 `auto_fix=True` 时，启用与阶段二完全一致的全字段修订、`rejected` 淘汰及 `missing_scenarios` 自动建用例能力。
   - 升级 `src/aqa/api/routers/test_cases.py:select_regression_by_diff` 与 `cockpit_evolution.py:webhook_trigger_run`：**优先按 `TestCaseRow.trace` 中的精确源码文件路径、关联接口与共享库表匹配 Git 变更文件**，其次回退模块/关键词匹配，实现手术刀级变更回归圈选。
5. **自动化脚本生成三态严苛闭环 (`run_script_generation`)**：
   - 挂载 `run_tests`（每次执行自动将 `run_dir` 证据同步复制至 `workdir/evidence/<run_id>/`）、`probe_ui_page`、`probe_api`、`inspect_image` 及 `.aqa-context/assets/reference_scripts/`。
   - 升级 `save_verified_script` 三态门禁：
     1. `verdict="passed"`：先过静态 AST 守卫与最近一次运行 `verify_runtime_execution`（每条预期真实命中 `>= 1` 次 + `cleanup` 零报错），随后**平台自动触发第 2 次独立连续实跑（幂等双跑校验）**；仅当第 2 次同样 100% 命中全绿且清理无报错时，才以 `verification_status="passed"` 落库（若第 2 次失败则把二次脏数据/非幂等报错详情返回给 Agent 继续修复）；
     2. `verdict="product_defect"`：要求脚本本身无语法/收集错误且在 `check()/check_ui()` 断言处失败；**平台自动执行 `repro_times` 次隔离重跑**（默认共跑 3 次），以 `verification_status="product_defect"` 落库脚本，并将真实 `repro_count / repro_total`（如 `3/3` 稳定必现或 `1/3` 偶发竞态）与全部运行证据自动写入 `DefectRow`；
     3. `verdict="unverified"`：仅当被测环境网络不可达/服务离线时允许降级落库（`verification_status="unverified"`，记录详细 `verification_note`），前端显式标红警告。
6. **测试执行与失败根因诊断自愈 (`run_test_execution` & `_ai_diagnose_failure`)**：
   - `run_test_execution` 发现失败用例且开启自动诊断时，先按 `ActorSessionLock` 隔离执行 `repro_times` 次重跑复现，将主运行与重跑的完整证据目录全部挂载进 `.aqa-context/evidence/`，让诊断智能体直接掌握复现率（`3/3` vs `1/3`）。
   - `_ai_diagnose_failure` 挂载 `run_tests`、`inspect_image`（可对比需求原型图与失败现场截图）、`git_inspect`、`query_readonly_db` 与 `submit_diagnosis`：
     - 判定 `script_issue` 提交自愈脚本时：必须通过 `compare_for_heal` 断言防篡改守卫 + `verify_runtime_execution` 100% 预期命中 + **连续双跑幂等全绿**后才允许生成新脚本版本；
     - 判定 `product_defect` 时：结合 `git_inspect`（`blame`/`log`）与 `code_map` 将根因精准定位到 `repo:file:line` 及引入 Commit，携带真实 `repro_count/repro_total` 写入 `DefectRow`（保持缺陷中心后续人工确认与模式库逻辑不变）。
7. **深度灰盒自主探索 (`src/aqa/exploration.py` + `explorations.py` + `workflows_db.py`)**：
   - **放开探索步数与轮次**：`ExplorationCreateReq.max_steps` 上限从 `60` 提升至 `200`，智能体轮次上限提升至 `max(settings.max_turns_exploration, max_steps * 3)`。
   - **先读图谱再狩猎**：启动探索后，智能体先查阅 `.aqa-context/code_map/`（受限路由、权限指令、接口列表）、`.aqa-context/git/hotspots.md` 与 `.aqa-context/db/<db>/account_data_map.md` 制定灰盒攻击/巡检清单。
   - **弹窗优先无盲截分层快照与完备交互动作**：
     - 重构 `SNAPSHOT_JS`：取消 60 个元素与 1600 字硬截断；优先完整提取当前激活的 Modal / Drawer / Popover / Toast 消息（`.el-message`、`.el-notification`、`.ant-message`）与表单校验红字（`.el-form-item__error` 等），再分层提取主内容区表格/表单与导航菜单（支持 `scope_selector` 局部深挖与长列表翻页查看）；
     - 新增浏览器工具：`browser_select`（原生与组件库下拉框选值）、`browser_hover`（悬停触发菜单/气泡）、`browser_handle_dialog`（处理 `alert/confirm/prompt`）、`browser_upload`（工作区构造测试文件上传）、`browser_network_log`（检索近期接口请求与响应 JSON 明细）。
   - **全量 XHR/Fetch 抓包与 HTTP 200 业务异常/越权泄露识别**：
     - 浏览器会话将每一步触发的全部 XHR/Fetch 请求脱敏落盘至 `http.jsonl`；
     - 不仅捕获 `HTTP >= 400`，还**自动解析 HTTP 200 JSON 响应体中的业务状态字段**（如 `code` 非 `0/200`、`success === false`、`errCode` 非空）归入 `business_errors` 实时提醒 Agent；同时支持 `security_auditor` 审查 HTTP 200 JSON 响应体中是否明文夹带了前端界面隐藏的敏感字段（如原始底价、手机号密文原文）或跨部门越权记录。
   - **当场实证与脚本沉淀**：`report_finding` 自动挂载关联步骤截图、`http.jsonl` 请求证据与控制台日志；鼓励探索智能体发现高价值接口/权限/数据缺陷时，当场调用 `probe_api` 或编写最小复现 pytest 脚本调 `run_tests` 实证复现，并通过 `propose_test_case` 一并沉淀可重放用例与验证脚本。
8. **重写全套 Skills 手册（`skills/*/SKILL.md`）**：
   - 全面重写 `test-design`、`case-review`、`pytest-script`、`triage`、`exploration` 五套技能规范，嵌入 `.aqa-context/` 标准研读路径、`Task` 子智能体拆解范式、真值优先级铁律、`trace` 溯源格式、`inspect_image` 双图视觉走查、`probe_ui_page` 定位器探测、双跑幂等与灰盒 XHR 审计流程，彻底清除所有省步数/截断旧指令。

### Step 7：Docker 沙箱驱动适配 (`src/aqa/sandbox_driver/docker_driver.py`)
- 保持 `workspace`、`storage` 与所有 `spec.repo_paths` 同路径挂载（代码仓严格 `:ro` 只读）。
- 在容器启动环境变量中注入 `GIT_CONFIG_COUNT=1`、`GIT_CONFIG_KEY_0=safe.directory`、`GIT_CONFIG_VALUE_0=*`，解决容器内非 root 用户 `10000:10000` 访问宿主机只读 `.git` 目录时的 `dubious ownership` 拒斥问题。

### Step 8：后端 API 与 Vue 3 前端可观测性补齐
1. **后端项目上下文与模型接口**：
   - `src/aqa/api/routers/projects.py` 新增：
     - `GET /projects/{project_id}/context-status`：返回各本地代码仓 Git 状态、`code_map` 接口/路由索引统计与 OpenAPI 抓取状态、各只读库 Schema/枚举/账号画像缓存状态与 `[AQA-TEST]` 残留脏数据条数、平台资产统计；
     - `POST /projects/{project_id}/context-refresh`：支持一键强制刷新 `code_map` 与只读库深层画像缓存。
   - `src/aqa/api/routers/cockpit_evolution.py`：`GET/PUT /models` 支持配置单模型 `supports_vision` 开关。
2. **前端类型与视图升级 (`web/src/`)**：
   - `web/src/types/api.ts` & `web/src/api/index.ts`：新增 `ContextManifestSummary`、`ProjectContextStatus`、`CodeMapStatus`、`DbSchemaCacheStatus`、`supports_vision`、`verification_status`、`trace` 等类型与接口封装。
   - `web/src/views/ProjectsView.vue`：项目详情新增“智能体原生挂载上下文状态”面板（展示多仓 Git 分支/HEAD、`code_map` 接口与前端路由数、数据库表数/账号画像/残留测试数据告警及“一键刷新上下文缓存”按钮）。
   - `web/src/views/ModelsView.vue`（或模型配置弹窗）：为模型增加“支持原生多模态识图 (`supports_vision`)”开关说明。
   - `web/src/components/PageTaskWorkbench.vue`：在“上下文与提示词”页签新增 `.aqa-context/` 原生挂载全景卡片，可视化展示本次任务实际挂载的源码仓、`code_map`、Git、DB 画像、规则、契约、知识库、需求原图/内嵌图、参考脚本、证据明细及子智能体调用统计。
   - `web/src/views/TestCasesView.vue` & `web/src/views/RegressionView.vue`：展示用例源码 `trace` 标签，并根据 `latest_script.verification_status` 区分状态徽标（`passed` 绿色展示“双跑幂等通过”，`product_defect` 橙色展示“命中产品缺陷”，`unverified` 醒目红色 `pill-danger` 警示“未经实跑验证”并悬浮展示原因）；`ExplorationsView.vue` 步数滑块上限同步放开至 200 步；`web/src/utils/labels.ts` 增加 `spec_conflict: "需求/源码冲突审计"` 来源标签。

### Step 9：自动化测试与验收标准
1. **Python 端新增与扩展单测 (`tests/test_context_hub_and_workflows.py`)**：
   - 覆盖 Git 只读快照且零工作区污染、`code_map` 前后端接口/路由/权限提取与 Commit 缓存、DB 深层画像（敏感列脱敏、状态枚举 `DISTINCT` 分布、字典小表快照、`account_data_map`、脏数据检测与 30 分钟缓存刷新）；
   - 覆盖 `ProjectContextHub` 无截断物化、PDF/Docx 内嵌图提取、`verify_asset_trace` 幻觉路径/表名拦截；
   - 覆盖 `GuardPolicy`（只读 `git` 放行、Bash 写代码仓拦截）、`Task` 子智能体开启、运行期 `verify_runtime_execution`（拦截空循环 0 命中假通过与 `cleanup` 报错）、连续双跑幂等校验、失败 `repro_times` 多次复现计数、`case_design` 红蓝对抗补齐 `missing_scenarios`、`report_spec_conflict` 落库、`exploration` HTTP 200 业务异常捕获及 Docker `safe.directory` 环境变量注入。
2. **Provider Proxy 单测 (`services/provider-proxy/test/translator.test.ts`)**：
   - 覆盖 `supports_vision=true` 时 `tool_result` 内 Base64 图片自动提升为多模态 `image_url` 消息块，以及 `supports_vision=false` 时安全替换为 `mcp__aqa__inspect_image` 引导文案且不发送非法 `image_url`。
3. **全栈验收红线**：
   - `uv run pytest -q` 全量测试 100% 通过；
   - `cd services/provider-proxy && npm test && npm run build` 100% 通过；
   - `cd web && npm run typecheck && npm run build` 0 类型错误且生产构建通过。

---

## 5. 关键避坑清单

1. **白盒顺从偏差（看着有 Bug 的代码写弱预期）**：`CLAUDE.md`、工作流 Prompt 与 Skills 必须强约束“**怎么调看源码/DB，测什么看需求/规则/安全基线**”；`case_design` 阶段二的独立红蓝对抗评审专门核查是否存在顺从缺陷源码降低断言标准的行为，发现矛盾走 `report_spec_conflict` 双通道而非篡改预期。
2. **单点登录（SSO）测试账号并发互踢 401**：连续双跑幂等、失败多次重跑与接口/页面探针均会触发真实账号登录，必须通过 `ActorSessionLock` 按测试账号别名串行化会话访问，防止并发登录刷新 Token 互踢造成假失败。
3. **运行期 0 命中假绿灯与动态对账误伤**：脚本准入绝不能只看静态 AST 和 pytest 退出码，必须核验 `outcomes.json` 中每条锁定预期 `E1..En` 实际执行次数 `>= 1` 且 `cleanup_results` 全部 `ok=True`；同时对 `db.query/scalar` 动态对账断言支持双侧表达式锚点匹配。
4. **Provider Proxy 纯文本模型与多模态模型兼容隔离**：仅对 `supports_vision: true` 的模型透传转换 `tool_result` 图片像素；纯文本模型一律不注入 `image_url`，统一通过进程内 `mcp__aqa__inspect_image` 路由至 `routes.vision` 完成看图与双图比对，防止上游报 HTTP 400 中断长会话。
5. **Docker 容器 Git 属主冲突**：非 root `10000:10000` 访问宿主机只读挂载 `.git` 必须同时具备命令行 `-c safe.directory=*` 与容器环境变量 `GIT_CONFIG_*` 双保险。
6. **`ReadonlyDB` 并发环境变量竞态与 SQLite 短事务**：`ReadonlyDB` 必须走 `dsn_overrides` 实例传参，禁止异步协程覆写全局 `os.environ`；`ProjectContextHub` 必须先在短事务内快照平台 DB 资产并立即释放连接，再执行 Git 采样、外部只读库画像与磁盘物化，防止阻塞 SSE 事件写入。
7. **试跑与复现证据目录读取权限**：`run_pytest` 默认输出在 `workspace/<project>/runs/<run_id>/`，`run_tests` 与失败重跑复现需同步将主运行及各次重跑证据映射/复制到 `workdir/evidence/<run_id>/`，确保本地与 Docker 容器模式下智能体及 `inspect_image` 都能无障碍访问全部截图与 `http.jsonl`。
8. **既有守卫与缺陷中心兼容边界**：白名单接口与页面探测统一走 `probe_api` / `probe_ui_page` MCP 工具，保留 `GuardPolicy` 对 Bash 侧 `curl`、`pytest`、`mysql`、`printenv`、`git push` 的拦截；缺陷中心与质量进化中心（`runs_defects.py`）维持现有人工作业流转逻辑不变。

# 半天上手 AQA · 从一份源码包到一次发布判断

假设你负责订单提测。新规则是「商品小计满 100 元减 10 元，运费不参加计算」。开发给了两个 ZIP，测试环境已经部署。今天用四小时走完一次测试，最后要能回答三个问题。

- 这次测的是哪个版本，哪些地方变了？
- 在 100 元这个边界，系统到底有没有扣掉 10 元？
- 如果没扣，怎么从报告回到实际操作、找到证据，并验证修复？

案例数字用于练习。用你们的测试环境、授权账号与可清理的测试数据替换。首次阅读先走主线，查字段时再打开[数据库字典](database.md)。

|时间|做什么|学会的标志|
|---|---|---|
|00:00–00:20|把两个版本的代码交给平台|能解释一个文件为何被判为修改|
|00:20–00:55|从页面追到任务容器|能找出哪一层负责点击、哪一层负责判定|
|00:55–02:00|沿七个阶段走一遍|能区分生成成功、执行完成和允许发布|
|02:00–02:40|沿表关系查证据|能查到必测范围内没跑的参数|
|02:40–03:25|复盘录屏，调整提示词与技能|能设计一次可比较的效果实验|
|03:25–04:00|看部署图与验收步骤|能定位入口、数据库、模型或共享盘问题|

## 1. 先把版本对准

1. 在「项目管理」建订单项目，配置测试环境的 Web 入口、API 入口和测试角色。确认任务容器能访问这些地址。容器里的 `127.0.0.1` 指向容器自身。只有源码时可先分析规则与设计用例，真实点击需要已部署的页面。
2. 在「版本目录」按时间顺序建两个子版本。基线是跨版本汇总视图。把需求、源码和任务放到实际子版本。为方便追溯，在版本说明里登记测试环境、部署时间、构建号和提测人。
3. 在旧版本「源码包 / ZIP」上传 `orders-1.zip`，仓库名填 `orders`。在新版本上传 `orders-2.zip`，仓库名仍填 `orders`。前后端分仓时，每个仓一个包，按相同规则命名。只传已去除密钥、凭证和真实客户数据的代码。
4. 核对差异并补充验收标准。在新版本的上传窗口进入全自动测试，先确认目标版本、入口和范围。正式跑前先验证模型连通。没有模型服务时可做第 3 节的离线演练。

**平台只读取 ZIP 中支持的文本，上传动作不会构建或部署被测产品。** 因此源码写着 `>=` 而测试环境还跑着 `>` 时，应先查构建号。不要直接修改用例。

|常见问题|当前规则|
|---|---|
|对比哪一版|上传时，在这个项目中找创建时间更早、最近且已有同名包的子版本。首次上传全部记为新增。之后补传旧包不会改写已有差异。|
|改包或漏包|同一子版本的同一仓库只收一次。修订用新子版本。没有上传的仓库沿用项目配置，不会自动继承前一版 ZIP。|
|为什么全部文件都变了|按相对路径和 SHA-256 比较，忽略 ZIP 时间戳。外层目录应保持相同，最好直接压缩仓库内文件。改名会算一次删除和一次新增。|
|大小和格式|普通 ZIP 最大 100 MiB，最多 2 万个目录项，单个纳入的文件最大 8 MiB，展开的候选源码合计最大 300 MiB。忽略隐藏路径、常见构建目录和不支持的文件类型。|
|同名本地仓怎么办|该版本优先使用已上传的同名快照，保留原来的端绑定。共享盘缺失会报错。删除版本时回收其源文件，新版本仍保留已算好的差异。|

实现入口依次为[上传接口](../src/aqa/api/routers/sources.py)、[文件筛选与比较](../src/aqa/ingest/source_zip.py)、[快照存储与版本选择](../src/aqa/db/sources.py)。接口为 `GET / POST /api/v1/projects/{project_id}/versions/{version_id}/sources`，上传使用表单字段 `name` 和 `file`。

## 2. 项目架构 · 一个任务经过哪些层

```mermaid
flowchart TB
    U[测试人员] --> W[Vue 控制台]
    W -->|HTTP| A[FastAPI 项目与任务接口]
    A -->|SSE 进度| W
    A --> D[(MySQL 业务记录)]
    A --> F[(共享存储)]
    A --> S[调度器]
    S -->|每任务容器或 Job| P[七阶段工作流]
    P --> D
    P --> F
    P --> R[智能体运行器]
    R --> M[模型代理] --> L[模型服务]
    R --> T[受控工具]
    T --> B[Playwright 浏览器]
    P --> Y[pytest 与断言]
    Y --> B
    B --> E[被测系统]
    Y --> E
    P --> G[质量门禁]
    G --> D
```

**一次点击的分工**　模型可以选择「点结算」并解释要验证什么。浏览器负责真正操作、截屏、记录响应。脚本用业务断言检查金额。平台按执行清单和有效证据给出发布建议。模型说「成功」不能取代金额断言。

|想改的内容|从这里读|只需先看什么|
|---|---|---|
|上传与任务工作台|[Web 页面](../web/src/views)、[API 路由](../src/aqa/api/routers)|项目、子版本和任务 ID 是否一致|
|容器创建与失败收尾|[dispatcher.py](../src/aqa/sandbox_driver/dispatcher.py)|`dispatch_task` 选择 Docker 或 K8s，准备失败时同步任务状态|
|七阶段先后关系|[autopilot.py](../src/aqa/workflows/autopilot.py)|`_AUTOPILOT_STAGE_DEFS` 和 `run_full_auto_pipeline`，按阶段名跳转|
|模型看到了什么|[hub.py](../src/aqa/context/hub.py)、[runner.py](../src/aqa/agent/runner.py)|`materialize_task_context`、技能复制、初始化事件和工具记录|
|截图、录像和断言|[探索浏览器](../src/aqa/exploration.py)、[pytest 插件](../src/aqa/runtime/plugin.py)|创建页面上下文、关闭页面、保留证据三个时点|
|为什么给出这个结论|[quality_gates.py](../src/aqa/quality_gates.py)|`select_executable_scripts`、`scope_completion`、`evaluate_release_gate`|

## 3. 全流程 AI 测试 · 用一笔订单走七步

```mermaid
flowchart TD
    A[1 准备上下文] --> B[2 提炼业务规则]
    B --> C[3 生成用例与补漏]
    C --> D{4 评审并锁定预期}
    D -->|未通过| H[复核需求和用例]
    H --> C
    D -->|已生效| E[5 生成脚本并试跑]
    E --> F[6 按必测清单执行]
    F -->|失败| T{核对归因}
    T -->|脚本问题| E
    T -->|产品疑点| X[留证与确认缺陷]
    T -->|环境或规则变化| H
    X --> G[7 自主探索与版本报告]
    F --> G
    G --> Q[复核门禁与未测范围]
    Q -->|修复后新构建| A
```

图中回到前序步骤的箭头包含人工复核、修复和重新提测。单次任务有时间和重试限制，不能假设它会自动跑到全部通过。

|阶段|平台做什么|验收时亲自检查|
|---|---|---|
|1 上下文预热|整理需求、知识库、同版本源码、变更、接口与页面信息|打开任务的上下文索引，确认是新包、正确的角色和测试环境|
|2 规则提炼|从材料中提取业务约束和跨端关系|需求写「满 100」而实现写「大于 100」时保留冲突，用验收标准判断对错|
|3 设计与补漏|从业务、交互、规则、权限和跨端一致性等维度设计，也支持导入历史用例|至少覆盖 99.99、100.00、100.01，另补商品 99 加运费 1 的场景|
|4 评审与锁定|检查可执行性、重复和遗漏。全自动模式会锁定符合条件的用例，待复核项单列|核对金额、单位、账号和前置状态。核心用例优先复核。锁定后记录预期摘要|
|5 脚本与试跑|生成 pytest，检查重复运行、准备与清理。复用脚本时核对版本和摘要|断言优惠额、实付额和订单详情，不能只验证 200 或「提交成功」|
|6 执行与归因|按清单登记参数和执行结果。区分产品问题、脚本错误、环境异常和过期预期|先查原始观察与清理结果。定位器变化可修脚本，不能为了通过把期望 90 改成 100|
|7 探索与报告|有页面入口时安排探索，记录步骤、异常和证据，汇总报告|对比结算页与订单详情。无入口时检查跳过原因。复现产品问题后再确认缺陷，修复后用新构建复测|

**一个可以手算的检查点**　设运费 3 元，无其他折扣。小计 100 时应付 93，若实付 103，差额恰为 10。先截取结算摘要，再核对订单详情和接口返回。仅页面为 103 时优先查展示，多个数据源均为 103 时继续核对规则和构建。两种情况都保留原始证据。

**怎样读数字**　计划 10 个参数，7 过、1 失败、1 因缺脚本阻塞、1 跳过。实际执行 8，执行覆盖 80%，已执行通过率 87.5%。缺脚本是阻塞原因，不能再加一次。清单状态为 `partial`。即便 10 个全执行且有失败，清单也可以是 `completed`。

门禁再看证据是否对应当前用例、锁定预期、脚本和必测断言，以及未关闭缺陷等。空范围为 `UNASSESSED`，有阻断原因时为 `BLOCK`，没有有效证据时为 `UNASSESSED`，其后按风险给 `WARN` 或 `ALLOW`。例如回归通过率低于 85% 会阻断，回归未执行完有风险提示，关键必测项缺失还可能触发更严的规则。查原因码和明细后再做发布决定。

**没有公司模型也能演练**　在开发环境安装依赖和 Chromium 后执行下列命令。第一个测试用可控的模型输出串起七阶段，后两个检查门禁和预置错误能否被检测。这些测试衡量流程和判定逻辑，真实模型的漏报率需要另测。

```bash
uv run --locked pytest -q \
  tests/test_autopilot_pipeline.py::test_full_auto_pipeline_seven_stages_autonomous_e2e \
  tests/test_trustworthy_quality_gates.py tests/test_benchmark_mutation.py
```

## 4. 查数据库 · 先记四条关系

```mermaid
erDiagram
    projects ||--o{ versions : contains
    versions ||--o{ source_snapshots : sources
    versions ||--o{ requirements : scope
    versions ||--o{ agent_tasks : schedules
    versions ||--o{ exploration_sessions : explores
    versions ||--o{ test_cases : owns
    requirements o|--o{ test_cases : specifies
    test_cases ||--o{ test_scripts : automates
    versions ||--o{ run_manifests : plans
    run_manifests ||--o{ run_manifest_items : includes
    test_cases ||--o{ run_manifest_items : parameterizes
    run_manifests o|--o{ test_runs : executes
    test_runs ||--o{ test_results : records
    run_manifest_items o|--o{ test_results : compares
    run_manifests o|--o{ release_decisions : evaluates
    versions ||--o{ defects : tracks
    defects ||--o{ defect_observations : observes
    defects ||--o{ defect_verifications : verifies
```

这张图只展示项目测试主线。完整字段、空值、唯一组合和外键见[数据库字典](database.md)。在 MySQL 中可以先从以下四处入手。

1. **材料**　用 `projects.id → versions.id → source_snapshots.version_id` 找到这次的仓库包。表里有元数据和变更数量。共享盘 `storage/_sources/<快照 ID>/` 下有 `repo/<仓库名>/`、`hashes.json` 和 `changes.json`。
2. **任务**　`agent_tasks` 保存任务输入、工作流、事件、错误与产出。全自动任务包含分阶段子任务。进入出问题的子任务看模型、提示和工具记录。`exploration_sessions.step_logs` 保存探索步骤，`artifacts_meta` 描述文件证据。
3. **执行**　`run_manifests` 是一次计划，`run_manifest_items` 逐用例和参数登记应测范围。`test_runs` 是执行批次，`test_results` 是实际结果。旧数据可能没有清单关联。直接从结果表计数会漏掉没有脚本的条目。
4. **结论**　`defects` 代表问题，`defect_observations` 保存每次观察，`defect_verifications` 保存修复验证。`release_decisions` 记录判定与清单，`test_reports` 负责呈现版本结论。

**练习一**　找出指定项目和子版本最近的执行范围。把示例 ID 换成实际 ID。历史清单必须同时核对构建号和环境。

```sql
SELECT id, build_id, environment, status, summary, created_at
FROM run_manifests
WHERE project_id = 'orders' AND version_id = 'replace-version-id'
ORDER BY created_at DESC
LIMIT 5;
```

**练习二**　从选定的清单找出未通过、无记录或门禁证据无效的条目。左连接保留无结果的参数。复跑时一个条目可能返回多行，需要按批次核对，不能把行数当成用例数。

```sql
SELECT i.test_case_code, i.priority, i.param_key, i.script_status,
       i.execution_status, i.reason_code, r.run_id, r.outcome,
       r.is_valid_for_gate, r.diagnosis_category
FROM run_manifest_items AS i
LEFT JOIN test_results AS r ON r.manifest_item_id = i.id
WHERE i.manifest_id = 'replace-manifest-id'
  AND (i.execution_status <> 'passed' OR r.id IS NULL
       OR r.is_valid_for_gate = 0 OR r.outcome <> 'passed')
ORDER BY i.priority, i.test_case_code, i.param_key, r.created_at DESC;
```

## 5. 调优 · 把判断依据和实际结果放在一起

### 哪些信息进入模型

- **系统提示**定义本环节的职责和输出约束。[prompts.py](../src/aqa/agent/prompts.py) 中的 `FULLSTACK_QA_PHILOSOPHY` 提供共用测试原则。
- **任务提示**描述本次目标、角色、范围、额外要求和交付格式。先用单次提示验证特定场景，再考虑推广。
- **技能**是分环节加载的团队规范。[运行器](../src/aqa/agent/runner.py) 将所选目录复制到本次工作目录的 `.claude/skills/`。在线修改后用新任务验证，已开始的任务可能使用旧副本。
- **上下文**是本次可查的事实。先读 `.aqa-context/INDEX.md`，再看 `requirements/CURRENT_REQUIREMENT.md`（如有）、`rules/all_rules.md`、`repos/<仓库目录>/`、`git/<仓库目录>/changes.json` 和 `knowledge/INDEX.md`。文件存在只说明可供读取，结合工具记录确认是否实际引用。

|环节|提示入口|技能与适合改的内容|
|---|---|---|
|规则提炼|[rules.py](../src/aqa/workflows/rules.py) 内组装|默认无独立技能，可挂载项目规范核对来源和冲突|
|用例设计与历史转化|`CASE_DESIGN_SYSTEM`、`CASE_IMPORT_DESIGN_SYSTEM`|[test-design](../skills/test-design/SKILL.md) 约定边界、数据组合和业务预期|
|用例评审与补漏|`CASE_REVIEW_SYSTEM`|[case-review](../skills/case-review/SKILL.md) 补充强制评审项和常见遗漏|
|脚本生成|`SCRIPT_GENERATION_SYSTEM`|[pytest-script](../skills/pytest-script/SKILL.md) 约定检查点、定位、数据准备和清理|
|探索|`EXPLORATION_SYSTEM`|[exploration](../skills/exploration/SKILL.md) 约定角色、探索重点、操作目的与取证|
|失败分析|`FAILURE_TRIAGE_SYSTEM`|[triage](../skills/triage/SKILL.md) 和脚本技能一起区分产品、脚本、环境和预期问题|

### 挂载项目技能

以优惠订单为例，先在「项目管理 → 项目技能」点「导入 Markdown」，选择[订单金额核对](../docs/examples/订单金额核对.md)，勾选「用例生成」和「用例评审」，检查正文并保存。也可以直接新增。选定项目内的各版本共用这份配置，其他项目不受影响。特定版本的活动门槛放在该版本的需求中。

1. 项目成员可查看，有项目访问权限的 QA 或管理员可编辑。每项目最多 12 项，每项最多 6000 字，每个环节已启用的正文总计不超过 8000 字。保存冲突时先复制草稿，再加载最新配置合并。
2. 项目技能只导入 Markdown 正文，不加载脚本和附件。它随对应环节的任务提示发送给模型，勿填写账号、密钥或客户信息。全局技能仍保留，短规范直接附在提示中，超过 3000 字的全局规范由智能体按需读取。
3. 用同一需求分别启用、停用技能各跑一次。到工作台「执行沙箱与技能」核对技能名、指纹和准备耗时，再检查生成的边界和金额是否正确。准备耗时是各次智能体启动的累计值，并行时不能用来代替总时长。
4. Kubernetes 初始化只补齐缺失文件。已有持久卷的环境要对比线上全局规范与新版 `test-design`、`case-review`，通过全局规范编辑页合并保留团队修改。项目技能保存于 `projects.agent_skills`，随数据库备份。

### 何时可以减少评审调用

- 想先看草稿时，在「测试用例 → AI 生成用例」选「快速生成待审用例」。知识库分片仍会检查覆盖缺口并补漏。生成后另行发起评审。
- 全自动测试启用第 4 阶段综合评审后，可打开「高级配置 → 合并评审」，省去每批用例生成后的单独评审。新补充的用例仍须复核，关闭第 4 阶段时不能合并。
- 默认保留分批评审。对关键流程，建议先固定需求、模型和代码版本，比较两种模式的总耗时、有效用例数和漏测项，再决定是否长期合并。

### 还原一次点击

在项目开启「探索全程录屏，脚本失败保留」。进入自主探索详情，筛选异常步骤，核对目的、期望、平台观测、建议、截图和录像。脚本录屏从执行详情查看。每个页面可能有独立的 WebM。新探索记录可点「回放此步」切到对应页面的录像，按页面创建时刻估算位置并预留一秒。老记录仍可手动拖动。没有浏览器操作的纯接口测试没有视频。

|步骤证据|订单示例|如何理解|
|---|---|---|
|目的与预期|点击结算，验证满 100 减 10，期望实付 93|来自模型对动作的简短说明。老记录或模型未填时可能为空|
|实际观察|地址变化，页面显示 103，接口是否也返回 103 需另查|[平台分类](../src/aqa/workflows/step_review.py)识别页面变化及请求、控制台、业务和界面异常，金额仍需断言或人工核对|
|下一步|查看订单详情、请求结果、构建号，换一笔同条件订单复测|异常提示用于缩小范围，不直接认定为产品缺陷|

工作台保留可审核的决策摘要、提示、工具调用与结果。它不提供模型内部的私有思维过程。任务初始化事件记录系统提示、任务提示和各技能正文的 SHA-256 前 12 位，便于发现输入变化。摘要不能还原原文，也不涵盖整个运行环境，仍需记录模型、代码提交、构建号和数据版本。

默认探索保留全程录像，脚本保留失败录像。设置 `AQA_KEEP_PASSED_VIDEO=1` 可保留通过的脚本录像，`AQA_DISABLE_VIDEO=1` 会全局关闭。还需启用项目开关。录屏可能包含页面上的业务信息，使用专用测试账号和脱敏数据，按团队约定限制访问与保存期。任务被强制中断时文件可能未写完。

### 一次只调整一个变量

先准备带人工标注的已知缺陷和正常场景，固定项目快照、环境、账号、数据、模型和预算，至少重复三次。基线 A 使用原配置，实验 B 只改一个环节。问题若是 100 元正好等于门槛时漏测，先在用例设计要求中加入下列一句。

> 对金额门槛，按最小货币单位构造低一分、刚好相等、高一分三组样本。分别列出参与计算的金额、被排除的费用、预期优惠和最终应付，并引用验收条款。

|对比项|计算方式|用途|
|---|---|---|
|已知缺陷检出率|被正确定位的已知缺陷数 ÷ 植入或人工确认的缺陷数|判断漏报是否减少|
|报告准确率|人工确认的唯一产品缺陷数 ÷ 复核过的唯一报告数|防止大量重复告警虚增效果|
|有效执行覆盖|有有效证据的必测参数数 ÷ 计划必测参数数|发现脚本缺失和断言缺失|
|复现与成本|独立复现成功次数 ÷ 尝试次数，同时记录时间、Token 和清理异常|判断是否适合常规回归|

分母为零时记为未评估。保留每次的任务 ID、提示指纹、误报和漏报案例。材料缺失先补材料，断言缺失改脚本规范，浏览器反复点击再调整探索规范。复核稳定后再把有效要求变为团队技能或评审清单。

## 6. 部署架构 · 控制台常驻，执行环境按任务创建

```mermaid
flowchart TB
    USER[浏览器] --> GW[公司网关]
    subgraph CTRL[aqa-control]
        API[aqa-api 单副本 4810]
        PROXY[aqa-provider-proxy 8790]
        PVC1[控制面 PVC]
    end
    subgraph SB[aqa-sandbox]
        JOB[任务 Job 与临时 Secret]
        PVC2[执行面 PVC]
    end
    GW -->|静态页面 API SSE 视频| API
    API -->|创建与跟踪| JOB
    API --> DB[(平台 MySQL)]
    JOB --> DB
    API --> PVC1
    PROXY --> PVC1
    JOB --> PVC2
    PVC1 --> NFS[(同一 NFS 导出目录)]
    PVC2 --> NFS
    JOB --> PROXY --> MODEL[公司模型服务]
    JOB --> ENV[授权测试环境]
```

沿用工作号项目的 Deployment、ClusterIP、探针和资源配置方式，参考招采卫士相关工程的独立配置与共享文件部署。API 托管 Web 静态文件，网关只需暴露一个站点。实时事件和取消跟踪仍在进程内，暂保持单副本。两个命名空间各有 PVC，底层必须指到同一目录。平台 MySQL 存管理和测试记录，被测业务数据库另配只读访问。

- **本地开发**　按[根目录启动步骤](../README.md)启动 MySQL、在宿主机运行 API、模型代理和 Web，由宿主 Docker 调度任务。完整 Compose 适合预览控制台，其 API 容器没有连接宿主 Docker，无法直接启动测试容器。
- **公司测试环境**　按[部署操作单](../deploy/k8s/README.md)准备三份固定版本镜像、共享盘、模型配置及密钥，生成发布目录。空库用 `init.sql`，旧库按当前修订号选择 `upgrade-from-0004.sql` 或 `upgrade-from-0005.sql`。只执行其中一份。脚本由 [prepare_release.py](../scripts/prepare_release.py) 生成。
- **发布验收**　先核对健康和就绪接口，再测模型连通。建两个测试版本，上传带一个变化的包，跑一条有明确业务断言的用例和一次探索。确认任务容器退出后仍能看视频、截图、清单和报告。最后验证已知失败不会变成绿色成功。

|现象|先查哪里|
|---|---|
|健康通过但未就绪|平台库连接、迁移表是否为 0006、源码表和项目技能列是否可查|
|上传成功，任务找不到代码|两个 PVC 的 NFS 路径、UID 10000 文件权限、版本与仓库名|
|工作台无实时进度|网关 SSE 缓冲和长连接超时，再看任务、Job 状态与日志|
|录屏缺失或无法拖动|项目开关、全局环境变量、执行结果、页面关闭和证据保存记录、网关 Range 头|
|模型有输出，报告却没通过|先查清单阻塞和门禁原因码，再看是否缺断言、旧版本结果或清理失败|

**四小时结束时的自检**　能否从一条未达预期的订单，找到对应的包、任务、点击、原始断言和门禁原因，再说清下一次复测应该更换哪个构建、保留哪些输入？能独立走完这一遍，就可以开始用真实提测样本做效果评估。

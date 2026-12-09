# Autonomous QA Platform (AQA) — 能自己读懂项目、自动找 Bug 的智能测试平台

> **一句话看懂它是干什么的**：AQA 是一个可以独立部署的 AI 自动测试平台。你不用改业务代码，也不用一条一条手写死板的测试脚本——只要写一份简单的配置文件，告诉它你的项目在哪、怎么登录、只读数据库怎么连，它就能自己读懂代码和文档、批量生成用例、像真人一样逛页面和调接口、核对数据库账目、做安全体检，最后直接告诉你“这次能不能放心上线”。

### 为什么好用？核心就这 4 点

- **零改动接入，不挑项目**：平台所有代码、数据库和服务都完全放在独立的 `qaq/` 目录里，不会污染你的业务仓库；不管是 Web 网站、后端接口、数据分析平台还是 AI 应用，都能直接接进来测。
- **自己读懂业务，顺便抓出“文档和代码打架”**：自动扫描源码、数据库表、接口文档和需求文档，把页面、接口和业务规矩理清楚，还能自动发现“文档要求这么做，但代码其实没这么写”的隐患。
- **验收标准上锁，绝不“偷改标准凑通过”**：开测前先把预期结果加封条锁死，跑测试的模块谁也改不了；核对时不光看页面报不报错，还会查只读数据库、核权限、测并发，缺证据就老实报“无法判定”，绝不糊弄成通过。
- **记住踩过的坑，不买大模型 Key 也能跑**：找到 Bug 后自动把复现步骤缩到最短、留齐截图和日志，还能录入团队历史故障，以后每次改代码都会自动复查防再犯；哪怕完全不配外部大模型 API，也能靠内置本地规则离线跑完核心流程。

---

## 目录

- [1. 它是干什么的：和传统自动化测试有什么区别](#1-它是干什么的和传统自动化测试有什么区别)
- [2. 核心功能一览（16 项实用能力）](#2-核心功能一览16-项实用能力)
- [3. 系统整体结构图](#3-系统整体结构图)
- [4. 端口分配（独立端口，不和业务冲突）](#4-端口分配独立端口不和业务冲突)
- [5. 5 分钟快速上手](#5-5-分钟快速上手)
- [6. 代码目录一览（53 个子模块）](#6-代码目录一览53-个子模块)
- [7. 详细文档导航](#7-详细文档导航)

---

## 1. 它是干什么的：和传统自动化测试有什么区别

传统自动化测试，本质上是“**靠人手写固定操作脚本，再按固定步骤回放**”。实际用起来常常遇到这些麻烦：需求改一点脚本就大面积报错；文档写的和代码实现悄悄对不上了没人发现；用例跑不过时有人为了省事把校验条件改松，把真 Bug 藏起来；只看接口返回 200 就以为没问题，数据库里的账其实早就算错了。

**AQA 把整个测试流程做成了一个 5 步闭环**：
**先读懂项目和规矩 → 开测前锁死验收标准 → 批量自动出题 + AI 模拟真人逛页面 → 从页面到数据库 8 层独立核对 → 精简复现、记进错题本并检验测试集靠不靠谱。**

| 关心的问题 | 传统自动化测试脚本 | AQA 智能测试平台 |
| :--- | :--- | :--- |
| **接入项目麻不麻烦？** | 测试代码和业务代码绑得很死，接口路径、账号密码到处写死 | **不用改业务代码，写一份 YAML 配置就能接**（`TargetProfile`），支持多种登录方式和只读数据库接入 |
| **怎么搞懂业务逻辑？** | 全靠测试同学人工啃文档、找开发口头对齐 | **自动读代码和文档**（Engine ① + ②）：扫描 TS / Vue / Java / SQL / 接口文档 / 需求文档，自动理出项目关系网和 7 类业务清单 |
| **文档和代码不一致怎么办？** | 很难及时发现“文档说一套、线上跑另一套” | **自动拿“预期规矩”对“代码现状”**：把文档/人工规则当标准，把代码扫描结果当现状，两边对不上直接标出规则漂移（`DRIFT_DETECTED`） |
| **怎么防“偷改标准凑通过”？** | 跑红了有时会悄悄把判断条件放宽，表面全绿其实漏测 | **开测前给验收标准加防篡改封条**：编译时用加密指纹（SHA-256）锁死预期结果，执行和核对模块都无权修改 |
| **测试用例怎么来？** | 靠人手写“正常流程”，各种边界和异常组合很难写全 | **9 种方法自动批量出题**：覆盖边界值、多参数两两组合（省用例不漏搭配）、状态乱跳、随机造数、乱码输入、逻辑反推、并发和变异 |
| **AI 能自己点页面找 Bug 吗？** | 探索测试只能靠人手动点点点，测过哪、漏了哪说不清 | **AI 模拟 8 类用户自己逛系统**（Engine ④）：记住逛过的页面状态不兜圈子，优先点高风险和没逛过的地方，结果实时算进覆盖率 |
| **怎么判断结果对不对？** | 多半只看接口是不是 200 或页面有没有报错弹窗，查得太浅 | **从外到里 8 层独立核对**（Engine ⑤）：同时查页面、接口、数据格式、只读数据库账目、缓存事件、业务规矩、权限和 AI 回复；给出 6 种结论，缺证据一律老实判“无法判定（`INCONCLUSIVE`）” |
| **找到 Bug 后怎么帮排查、防再犯？** | 只甩一堆报错日志，定位半天；修完一个，别处同样的坑又踩一遍 | **自动精简步骤 + 历史错题本**（Engine ⑥）：把冗长操作自动缩到最短复现（`ddmin`），配齐 18 项完整现场证据；支持 AI 发现和人工录入历史故障，自动生成永久回归用例（`REG_*`）并全项目排查同类隐患（`HOM_*`） |
| **能顺便查安全和公司规范吗？** | 靠人工渗透或上线前抽查，容易遗漏 | **安全与合规一站式体检**：查越权访问（偷看别人数据、低权限调高权限接口、改包、免登直连）、查加解密与敏感信息脱敏（弱加密、写死密钥、手机号/身份证泄露、Cookie 安全等），内置 14 条常见安全基线并支持自由添加公司内部规范 |
| **怎么确定测试本身不是“水货”？** | 经常出现“用例 100% 通过，上线还是炸了” | **故意“埋假 Bug”反向考测试集**：通过改动业务规则看现有测试抓不抓得住（变异自评），配套 10 类预设故障考题和 14 维真实覆盖率，拒绝虚假高分 |
| **没买大模型 API 能用吗？贵不贵？** | 强绑定某个付费大模型，没 Key 或断网直接用不了 | **按难易分档省钱，没 Key 也能照常跑**：简单活派快且便宜的模型，难活派强模型，看图派视觉模型；可在控制台加密保存并一键切换 OpenAI 兼容模型；**完全不配 API Key 时自动切到本地规则离线跑通** |

---

## 2. 核心功能一览（16 项实用能力）

下面按功能拆开说明 AQA 具体能帮你干什么（括号里保留了对应的内部模块名或专业术语，方便开发同学查代码和文档）：

| # | 能力 | 负责模块 | 大白话说明它帮你干什么 |
| :---: | :--- | :--- | :--- |
| **1** | **自动读懂多语言项目** | `@aqa/engine-intelligence` | 自动扫描 TypeScript/NestJS、Vue 3、Java/Spring 源码、数据库建表与视图 SQL、Prisma 模型、接口文档（OpenAPI）、需求文档（Markdown）和代码改动记录（Git Diff），摸清项目全貌 |
| **2** | **项目关系网与改动影响面** | `@aqa/knowledge-graph` | 把页面、接口、数据表、视图、业务规则连成一张关系网（知识图谱），支持按意思搜索（`pgvector` 语义检索）；每次改了几行代码，自动顺着调用链算出“会影响哪些页面和接口”，实现精准增量测试 |
| **3** | **整理业务清单 & 找“文档与代码打架”** | `@aqa/engine-business-model` | 自动整理出 7 类业务模型（需求、功能、数据实体、状态流转、权限策略、业务规则、页面操作）；拿“文档/人工定好的标准（`EXPECTED`）”对比“代码实际写法（`ACTUAL`）”，自动标出不一致的地方 |
| **4** | **统一、可读的用例写法** | `@aqa/test-dsl` | 用简洁的 YAML/JSON 像写剧本一样写测试步骤（Unified Test DSL v1.0），内置 14 类操作指令，支持把上一步拿到的值原样传给下一步（`${var.path}`）、多角色切换测试及测完自动清理数据 |
| **5** | **验收标准上锁 & 安全护栏** | `@aqa/dsl-compiler` / `@aqa/policy-engine` | 开测前先检查用例写得对不对、会不会超预算、目标地址在不在白名单；通过底层 SQL 护栏**死锁只读权限**（只准查库，严禁删改数据）；用 SHA-256 加密锁死验收标准，防止被悄悄改松 |
| **6** | **9 种方法自动生成用例** | `@aqa/engine-test-generation` | 不用自己苦想各种刁钻场景：自动用常规/极端边界值、多参数两两组合（IPO-G 算法，用最少用例测全搭配）、状态流转、随机造数验证规律（`fast-check`）、逻辑反推（蜕变测试）、并发与安全试探批量出题，还能按漏测盲区一键补测 |
| **7** | **11 种测试工具协同执行** | `@aqa/runners` (11 Runners) | 覆盖各种测法：真浏览器模拟操作（Playwright）、多登录方式调接口（API）、连只读库核账（Database）、随机造数验证规律、状态流转、多请求齐发测并发抢占、模拟断网/慢网测容错（混沌测试）、安全扫描、乱码与注入攻击（模糊测试）、故意埋错反考用例（变异自评）、AI 回答评测 |
| **8** | **AI 像真人一样自己逛系统** | `@aqa/engine-exploration` | 让 AI 扮演 8 种不同习惯的用户（正常用户、乱点一通、爱填怪值等）自主逛页面；自动记住逛过的页面状态不兜圈子，优先挑没测过或高风险的入口点，并自动拦截删除/清空等危险按钮 |
| **9** | **从外到里 8 层独立核对** | `@aqa/engine-oracle` | 独立于执行器的“阅卷裁判”（8 层 Test Oracle），按严重等级分级校验：页面、接口、数据格式、数据库账目是否算平（如会计恒等式）、不同公司数据是否串号、业务规矩、权限红线和 AI 回答是否靠谱；给出 6 种明确判法，缺证据绝不蒙混判通过 |
| **10** | **历史错题本 & 防同类 Bug 再犯** | `@aqa/engine-evolution` | 统一管理 AI 测出来的 Bug 和团队人工录入/批量导入的历史故障：自动去重、把几十步复现流程砍到最短（`ddmin` 收缩）、存齐 18 项现场证据，并沉淀成错题规律——既自动生成永久回归用例（`REG_*`），又顺藤摸瓜扫描全项目还有没有同类隐患（`HOM_*`） |
| **11** | **安全漏洞 & 公司内部规范体检** | `@aqa/security-runner` | 三大块检查：① 越权测试（偷看同级他人数据、低权限干高权限的活、篡改参数、不登录直连）；② 加解密与隐私脱敏（查弱加密、密钥硬编码、国密 SM4/PBKDF2、Cookie `HttpOnly`、敏感个人信息脱敏、数据库口令安全）；③ 内置 14 条常见安全基线，支持自由添加自己公司的内部规范 |
| **12** | **不掺水的 14 维覆盖率 & 风险榜** | `@aqa/coverage-core` / `@aqa/risk-engine` | 基于项目真实扫描出来的页面、接口、规则、权限等 14 个维度如实计算覆盖率（绝不拿极小分母凑出假 100%），结合业务重要度、代码改动和历史 Bug 次数，排出最该优先测的高风险模块 |
| **13** | **检验测试集质量 & 上线把关** | `@aqa/mutation-runner` / `benchmark/` | 故意把业务规则改错一点，看现有测试集能不能抓出来（变异自评与“杀伤率”）；配套 10 类预设故障考题评测平台自身能力；最后综合各项结果给出明确的上线门禁结论：**放行（`ALLOW`）/ 提醒（`WARN`）/ 拦截（`BLOCK`）** |
| **14** | **13 个分工明确、互相监督的 AI 角色** | `@aqa/agent-sdk` / `agents/*` / `skills/*` | 把测试拆给看需求、读代码、画模型、写用例、逛页面、独立核对、审计覆盖等 13 个 AI 角色协作，权限严格隔离——没有角色能偷偷改验收标准或动被测项目源码；内置 7 套标准测试方法知识包（Skills） |
| **15** | **开箱即用的 Web 管理后台（12 大模块）** | `@aqa/console-web` (`:4801`) | 基于 Vue 3 + Element Plus + ECharts 打造的网页控制台：看质量大盘、在界面配置和切换大模型（`/model-config`）、看业务地图、审核规则、在线写并试跑用例、像看直播一样看实时执行流、录入历史故障并回放截图证据、管理安全合规检查（`/security-compliance`）和导出报告 |
| **16** | **命令行工具、长任务防中断 & 流水线集成** | `@aqa/cli` / `workflow-worker` / `adapters/*` | 提供 `aqa` 全流程命令（甚至能直接打一句中文让它自己干活）；大任务支持断点续跑不丢进度（支持接入 Temporal）；自带 8 个外部工具插件，轻松挂进 GitHub、GitLab、Jenkins、Claude Code、Codex 等日常研发流程 |

---

## 3. 系统整体结构图

简单来说，整个平台分 5 层协作：**你从网页后台、命令行或流水线发起任务 → 平台总控安排多个 AI 角色和六大核心引擎干活 → 经过安全检查与标准上锁后，交给 11 种执行工具去测你的系统 → 独立核对并留存截图/日志证据 → 最后汇总成报告和上线建议。**

```mermaid
flowchart TB
    subgraph Entry["1. 怎么用它（入口与研发流水线接入）"]
        Web["网页管理后台 (:4801)\nVue 3 控制台（12 大模块，含模型配置与安全合规中心）"]
        CLI["命令行工具 aqa (@aqa/cli)\n初始化 / 扫描 / 测试 / 探索 / 安全体检 / 录错题 / 报告 / 一句话运行"]
        Adapters["8 个外部工具插件 (adapters/*)\nGitHub / GitLab / Jenkins / Claude Code / Codex / Hermes / Playwright / Schemathesis"]
    end

    subgraph API["2. 平台大脑与调度层"]
        PlatformAPI["平台后端服务 (:4800, NestJS, /api/v1)\n接口服务 + 实时执行直播流(SSE) + 证据文件访问"]
        Workflow["长任务编排器 (apps/workflow-worker)\n支持断点续跑（Temporal + 数据库/Redis 状态保存）"]
        AgentRT["多 AI 角色协作运行时 (apps/agent-runtime)\n13 个分工隔离的 AI 角色 + 7 套测试技能包"]
        ModelGW["大模型分档网关 (@aqa/model-gateway)\n强推理 / 省钱快速 / 视觉看图三档路由 + 无 Key 本地规则回退"]
    end

    subgraph Engines["3. 六大核心测试引擎"]
        E1["引擎 ① 读懂项目 (Intelligence)\n扫描 TS/Vue/Java/SQL/接口文档/改动记录"]
        E2["引擎 ② 整理业务 (Business Model)\n梳理 7 类业务模型 + 抓文档与代码不一致"]
        E3["引擎 ③ 自动出题 (Test Generation)\n9 种策略批量生成用例 + 覆盖盲区一键补测"]
        E4["引擎 ④ 自己逛页面 (Exploration)\n防兜圈子 + 高风险优先 + 8 类用户人设探索"]
        E5["引擎 ⑤ 独立核对 (8-Layer Oracle)\n校验防篡改封条 + 8 层查验 + 6 种明确判定"]
        E6["引擎 ⑥ 错题进化与把关 (Evolution)\n精简复现 / 去重 / 同类排查 / 变异自评 / 上线门禁"]
    end

    subgraph Exec["4. 安全护栏与 11 种测试执行工具"]
        Compiler["用例编译与安全护栏 (DSL Compiler & Policy)\n语法检查 + 只读查库护栏 + 域名白名单 + 标准加密锁死"]
        Runners["11 种测试执行器 (@aqa/runners)\n浏览器 / 接口 / 只读库 / 随机造数 / 状态流转 / 并发 / 容错混沌 / 安全 / 乱码模糊 / 变异 / AI评测"]
    end

    subgraph Infra["5. 平台独立存储与安全沙箱"]
        PG["主数据库 PostgreSQL 16 + pgvector (:5438)\n存项目知识、用例、报告与语义搜索（30 张表）"]
        Redis["缓存与实时消息 Redis 7.4 (:6388)\n推送实时进度条与任务队列缓存"]
        Evidence["证据档案库 (.artifacts/evidences)\n保存截图 / 接口抓包 / 查库快照（自动脱敏）"]
        K8s["生产集群安全隔离（可选：K8s + gVisor）\n非 Root 沙箱 + 只读文件系统 + 出口白名单"]
    end

    subgraph SUT["外部被测项目（不改代码，一份 YAML 配置即可接入）"]
        TargetApp["任意 Web 网站 / H5 / 后端接口 / AI 服务 & 只读数据库"]
    end

    Web --> PlatformAPI
    CLI --> Workflow
    Adapters --> PlatformAPI
    PlatformAPI --> Workflow
    Workflow --> AgentRT
    AgentRT --> ModelGW
    AgentRT --> E1
    AgentRT --> E2
    AgentRT --> E3
    AgentRT --> E4
    AgentRT --> E5
    AgentRT --> E6
    E3 --> Compiler
    Compiler --> Runners
    E4 --> Runners
    Runners --> E5
    E5 --> E6
    Runners -.->|"只读安全探测 / 隔离执行"| TargetApp
    PlatformAPI --> PG
    PlatformAPI --> Redis
    Workflow --> PG
    Workflow --> Redis
    Runners --> Evidence
    Runners -.-> K8s
```

---

## 4. 端口分配（独立端口，不和业务冲突）

AQA 刻意选了一组高位端口，**完全避开了大家平时开发常用的应用端口（如 `:3000/:3002/:5173/:5174/:5175/:8080/:9000`）和数据库端口（`:3306/:3308/:3310/:5432/:6379`）**，直接和你的业务项目开在同一台电脑上也不会抢端口：

| 服务组件 | 本机访问地址 | 容器内端口 | 协议 | 大白话说明用途 |
| :--- | :--- | :---: | :---: | :--- |
| **网页管理后台 (Console Web)** | `http://127.0.0.1:4801` | `4801` | HTTP / Vite | 平时主要打开这个地址操作（12 大功能页，含模型配置和安全合规中心，自动转发 `/api` 到后端） |
| **平台后端接口 (Platform API)** | `http://127.0.0.1:4800` | `4800` | HTTP / SSE | 平台核心后端服务（接口前缀 `/api/v1`，提供实时进度推送、模型配置与 OpenAPI 接口文档） |
| **平台主数据库 (PostgreSQL)** | `127.0.0.1:5438` | `5432` | TCP / PG | 平台自己的主库 `aqa_platform`，存放项目分析结果、用例、缺陷和报告（30 张表，支持语义检索） |
| **缓存与实时推送 (Redis 7.4)** | `127.0.0.1:6388` | `6379` | TCP / RESP | 负责把测试进度实时推到网页上，以及任务缓存 |
| **长任务引擎 (Temporal，可选)** | `127.0.0.1:7238` | `7233` | gRPC | 生产环境跑超长任务时用的断点续跑引擎（`infrastructure/temporal/`），本地试用可以不开 |
| **长任务监控页 (Temporal UI，可选)** | `http://127.0.0.1:8238` | `8080` | HTTP | 查看长任务执行历史和重试情况的后台页面 |
| **监控采集器 (OTel，可选)** | `127.0.0.1:4317 / 4318 / 8889` | `4317 / 4318 / 8889` | gRPC / HTTP | 接入链路追踪和 Prometheus 监控指标时使用，平时可不开 |

---

## 5. 5 分钟快速上手

> 以下命令都在 `qaq/` 目录下执行。前提：电脑已安装 Node.js >= 20、pnpm 9.15+，以及 Docker（Docker Desktop 或 Docker Engine）。

### 第 1 步：装依赖，启动平台自带的数据库和缓存（`:5438` + `:6388`）

```bash
cd /Users/sunset/Work/projects/aiagent/data-agent/qaq

# 1. 复制默认配置文件（不用填任何大模型 API Key 也能直接跑起来）
cp -n .env.example .env

# 2. 安装全部 53 个子模块的依赖
pnpm install

# 3. 用 Docker 启动平台专用的数据库 (PostgreSQL :5438) 和缓存 (Redis :6388)
pnpm infra:up
```

### 第 2 步：建表并编译整个项目

```bash
# 4. 生成数据库客户端，并把平台所需的 30 张数据表推送到 :5438
pnpm db:generate && pnpm db:push

# 5. 编译全部 53 个子模块
pnpm build
```

### 第 3 步：后台启动平台服务（关掉当前终端也不会停）

```bash
# 6. 在后台启动后端服务 (:4800) 和网页管理后台 (:4801)
pnpm platform:start

# 7. 检查数据库、缓存、后端、前端 4 个核心服务是否都正常跑起来了
pnpm platform:status
```

启动完成后，打开浏览器访问：
- **网页管理后台**：`http://127.0.0.1:4801`
- **后端健康检查**：`http://127.0.0.1:4800/api/v1/health`
- **完整 API 接口定义（OpenAPI JSON）**：`http://127.0.0.1:4800/api/v1/docs/openapi.json`

### 第 4 步：用命令行体验一遍完整测试流程

下面以仓库里自带的一个示例项目配置（[profiles/projectpilot-finops.yaml](./profiles/projectpilot-finops.yaml)）为例，看看每一步怎么跑：

```bash
# ① 接入被测项目：只需读取配置文件，不用改目标项目代码
pnpm aqa init --profile ./profiles/projectpilot-finops.yaml

# ② 读懂项目：自动扫描代码和文档、整理业务规则、查出文档和代码对不上的地方，并建立覆盖率基线
pnpm aqa analyze --full --project projectpilot-finops

# ③ 自动出题并开测：生成用例、锁死验收标准、跑测试，并做 8 层独立核对
pnpm aqa test --full --project projectpilot-finops

# ④ 只测改过的部分：根据最近一次代码改动，只回归受影响的页面和接口（省时间）
pnpm aqa test --diff --base HEAD~1 --project projectpilot-finops

# ⑤ 让 AI 自己逛页面找问题：模拟不同用户去点界面，自动截图保存并算进覆盖率
pnpm aqa explore --deep --project projectpilot-finops --max-steps 20

# ⑥ 做一次安全与公司规范体检：查越权、查加解密与敏感信息脱敏、跑 14 条内置/自定义规范
pnpm aqa security --project projectpilot-finops

# ⑦ 往历史错题本录入一条人工发现的 Bug：自动总结规律、生成永久回归用例，并扫描全项目有没有同类隐患
pnpm aqa defect-add --project projectpilot-finops --title "历史故障复盘示例" --category DATA_INTEGRITY --severity HIGH --endpoint "/company-api/finops/contracts/list" --prevention "强制公司级唯一性校验"

# ⑧ 检验用例够不够狠：故意把业务规则改错一点，看现有测试能不能抓出来（变异自评）
pnpm aqa mutation --project projectpilot-finops

# ⑨ 给平台做摸底考试：跑一遍内置的 10 类预设故障考题（Benchmark）
pnpm aqa benchmark --project projectpilot-finops

# ⑩ 上线前最终把关：综合安全体检、历史缺陷回归和覆盖率，给出“放行 / 提醒 / 拦截”结论
pnpm aqa release-check --project projectpilot-finops

# ⑪ 导出一份完整的测试与上线评估报告（单个 HTML 文件，发浏览器直接看）
pnpm aqa report --project projectpilot-finops --format html --out ./.artifacts/qa-report.html
```

如果嫌一步步敲命令麻烦，也可以直接用一句大白话中文，让总控 AI 自己安排执行：

```bash
pnpm aqa run "对当前系统进行权限隔离、核心核算一致性与异常边界专项测试并评估发布风险" --project projectpilot-finops
```

不用了想把后台服务关掉，执行：

```bash
pnpm platform:stop
```

---

## 6. 代码目录一览（53 个子模块）

整个仓库按职责拆成了 6 大类共 **53 个子模块（Workspaces）**，外加测试技能库、预设考题、项目配置示例和部署脚本。平时想找哪块代码，按下面这张目录表对号入座就行：

```text
qaq/
├── package.json                        # 根命令脚本（构建 / 测试 / 启动数据库 / 启停平台 / 运行 aqa）
├── pnpm-workspace.yaml                 # 6 大目录的 53 个子模块清单
├── turbo.json                          # 增量构建与缓存加速配置（Turborepo）
├── tsconfig.base.json                  # 公共 TypeScript 编译配置
├── scripts/
│   └── platform-ctl.sh                 # 后台进程启停与状态检查脚本 (start|stop|restart|status|logs)
│
├── apps/ (5 个子模块 — 直接面向用户的应用与调度入口)
│   ├── platform-api/                   # @aqa/platform-api — 平台后端接口服务 (:4800)，提供接口与实时进度推送
│   ├── console-web/                    # @aqa/console-web — 网页管理后台 (:4801，12 大模块，含模型配置与安全合规中心)
│   ├── cli/                            # @aqa/cli — `aqa` 命令行工具
│   ├── agent-runtime/                  # @aqa/agent-runtime — 多 AI 角色调度与权限隔离运行时
│   └── workflow-worker/                # @aqa/workflow-worker — 长任务断点续跑编排服务（Temporal + 数据库/Redis）
│
├── engines/ (6 个子模块 — 六大核心测试引擎)
│   ├── intelligence/                   # @aqa/engine-intelligence — 引擎 ①：自动扫描代码、SQL、接口文档与改动记录
│   ├── business-model/                 # @aqa/engine-business-model — 引擎 ②：整理 7 类业务模型 + 抓文档与代码不一致
│   ├── test-generation/                # @aqa/engine-test-generation — 引擎 ③：9 种方法自动生成用例 + 覆盖盲区补测
│   ├── exploration/                    # @aqa/engine-exploration — 引擎 ④：AI 模拟 8 类用户自动逛页面找问题
│   ├── oracle/                         # @aqa/engine-oracle — 引擎 ⑤：8 层独立验收裁判（缺证据绝不瞎判通过）
│   └── evolution/                      # @aqa/engine-evolution — 引擎 ⑥：复现缩减 / 错题去重 / 同类排查 / 变异自评 / 上线把关
│
├── runners/ (12 个子模块 — 11 种具体执行工具 + 统一调度器)
│   ├── suite/                          # @aqa/runners — 统一调度各类执行器按计划跑测试
│   ├── browser-runner/                 # @aqa/browser-runner — 真浏览器模拟点击与录屏抓痕（Playwright）
│   ├── api-runner/                     # @aqa/api-runner — 发 HTTP 请求调接口，内置 7 种登录鉴权方式
│   ├── database-runner/                # @aqa/database-runner — 连只读 MySQL/PG 数据库核对账目与数据一致性
│   ├── property-runner/                # @aqa/property-runner — 随机批量造数据，验证业务规律始终成立（fast-check）
│   ├── state-runner/                   # @aqa/state-runner — 测业务状态流转，验证合法操作能走通、非法跳步会被拦截
│   ├── concurrency-runner/             # @aqa/concurrency-runner — 多请求同时卡点齐发，专门抓高并发抢占和脏数据 Bug
│   ├── chaos-runner/                   # @aqa/chaos-runner — 故障/混沌测试：故意制造超时、慢网、已下线接口和畸形登录信息
│   ├── security-runner/                # @aqa/security-runner — 安全与合规扫描：越权测试、加解密脱敏、14 条内置及自定义规范
│   ├── fuzz-runner/                    # @aqa/fuzz-runner — 乱码与异常输入测试：专填怪字符、极端值和注入串看会不会崩
│   ├── mutation-runner/                # @aqa/mutation-runner — 变异自评：故意埋假错误，检验现有测试集抓不抓得住
│   └── ai-eval-runner/                 # @aqa/ai-eval-runner — 专门测被测系统里的 AI 功能（格式、安全红线、算术精度、流式去重）
│
├── packages/ (13 个子模块 — 公共底座与基础工具库)
│   ├── shared-types/                   # @aqa/shared-types — 公共数据结构、枚举和项目配置文件格式校验
│   ├── database/                       # @aqa/database — 平台 30 张数据库表定义与访问客户端（Prisma）
│   ├── test-dsl/                       # @aqa/test-dsl — 统一 YAML/JSON 用例格式的解析与校验
│   ├── dsl-compiler/                   # @aqa/dsl-compiler — 用例编译器：静态查错 + 给验收标准加 SHA-256 防篡改封条
│   ├── policy-engine/                  # @aqa/policy-engine — 安全护栏：死锁只读 SQL、校验域名白名单、控制预算与防篡改
│   ├── runner-sdk/                     # @aqa/runner-sdk — 执行器公共接口、变量传递模板（`${var.path}`）与上下文管理
│   ├── evidence-sdk/                   # @aqa/evidence-sdk — 截图/日志等现场证据落盘、防篡改校验与敏感信息自动打码
│   ├── fixture-factory/                # @aqa/fixture-factory — 测试前自动准备测试数据、测完自动清理干净
│   ├── knowledge-graph/                # @aqa/knowledge-graph — 项目关系网存储、改动影响范围计算与语义检索
│   ├── coverage-core/                  # @aqa/coverage-core — 14 维真实覆盖率计算与功能健康度地图
│   ├── risk-engine/                    # @aqa/risk-engine — 按重要度/改动/历史 Bug 给模块打分，找出高风险热点
│   ├── model-gateway/                  # @aqa/model-gateway — 对接 OpenAI/Anthropic/Gemini/本地模型的三档路由与费用控制
│   └── agent-sdk/                      # @aqa/agent-sdk — 13 个 AI 角色的权限边界定义与测试技能包注册表
│
├── agents/ (9 个子模块 — 专业 AI 角色实现，支撑 13 个逻辑岗位)
│   ├── supervisor/                     # @aqa/agent-supervisor — 测试总管：听懂自然语言需求，拆解并安排测试计划
│   ├── requirement-analyst/            # @aqa/agent-requirement-analyst — 需求专员：从文档里提炼验收条件和业务规矩
│   ├── code-analyst/                   # @aqa/agent-code-analyst — 代码专员：读源码、理清模块调用关系
│   ├── business-modeler/               # @aqa/agent-business-modeler — 业务建模员：整理 7 类业务模型并找出文档与代码偏差
│   ├── risk-analyst/                   # @aqa/agent-risk-analyst — 风险评估员：判断哪些功能最容易出大事、该优先测哪
│   ├── test-designer/                  # @aqa/agent-test-designer — 用例设计师：把业务规则和风险点变成可执行的 YAML 用例
│   ├── explorer/                       # @aqa/agent-explorer — 探索测试员：模拟多种用户逛页面、故意挑刺找隐藏 Bug
│   ├── verifier/                       # @aqa/agent-verifier — 独立验收员：按锁死的标准核对证据，调查 Bug 根因
│   └── coverage-auditor/               # @aqa/agent-coverage-auditor — 质量审计员：盘点覆盖盲区、沉淀错题并给出上线把关意见
│
├── adapters/ (8 个子模块 — 对接常见研发工具和 CI/CD 流水线)
│   ├── github/                         # @aqa/adapter-github — 接入 GitHub Actions，自动在 PR 里发评论做质量把关
│   ├── gitlab/                         # @aqa/adapter-gitlab — 接入 GitLab CI，自动在 MR 里做上线质量门禁
│   ├── jenkins/                        # @aqa/adapter-jenkins — 接入 Jenkins 构建流水线
│   ├── claude-code/                    # @aqa/adapter-claude-code — 与 Claude Code 协同配合
│   ├── codex/                          # @aqa/adapter-codex — 与 OpenAI Codex CLI 协同配合
│   ├── hermes/                         # @aqa/adapter-hermes — 接入 Hermes 消息通知与研发流程
│   ├── playwright/                     # @aqa/adapter-playwright — 导入团队已有的 Playwright 报告和录屏追踪
│   └── schemathesis/                   # @aqa/adapter-schemathesis — 配合 Schemathesis 按接口文档自动做异常参数轰炸
│
├── skills/                             # 7 套标准化测试方法论知识包（给 AI 当操作手册用）
│   ├── functional-testing/             ├── state-machine-testing/
│   ├── permission-testing/             ├── consistency-testing/
│   ├── fault-injection/                ├── defect-investigation/
│   └── mutation-testing/
│
├── profiles/                           # 外部被测项目的接入配置示例和配套测试集
│   ├── projectpilot-finops.yaml        # 示例项目配置（含 6 个测试账号角色 + 3 个只读数据库核对点）
│   └── suites/ (13 套 YAML 测试集)      # 覆盖网页、H5、账目核算、安全、并发、容错和 AI 评测的完整用例示例
│
├── benchmark/                          # 平台自我评测考题库（10 类预埋故障 + 自动打分脚本）
├── infrastructure/                     # 部署文件：Docker Compose / K8s 安全沙箱 / Helm / Temporal / 监控面板
└── docs/                               # 进阶技术文档中心（7 篇详细手册）
```

---

## 7. 详细文档导航

想深入看某一部分的原理、配置方法或接口定义，按需点下面的文档即可：

| 文档 | 里面讲什么 & 谁最适合看 |
| :--- | :--- |
| **[架构与六大核心引擎设计](./docs/architecture.md)** | 深入拆解内部实现原理：怎么读代码画关系网、怎么查文档和代码不一致、9 种出题算法、AI 探索打分公式、8 层核对与防篡改锁、步骤缩减与变异自评、13 个 AI 角色权限表、30 张数据库表和 K8s 安全沙箱。*适合架构师和想二开的核心研发。* |
| **[历史缺陷防复发记忆库与安全合规测试完整指南](./docs/security-and-historical-defects.md)** | 详细说明怎么用“历史错题本”（AI 自动入库、人工录入、文件批量导入，以及永久回归和全项目同类排查怎么工作），还有越权测试、加解密脱敏和自定义公司内部规范的配置模板。*适合安全负责人、QA 负责人和测试团队。* |
| **[Unified Test DSL v1.0 完整参考手册](./docs/test-dsl-reference.md)** | 手把手教你怎么写 YAML 测试用例：14 类操作指令参数表、变量怎么在步骤间传递、各类校验条件怎么写，附 4 个直接能抄来用的实战模板（页面、接口+查库对账、越权矩阵、并发/AI 评测）。*适合写用例和调用例的测试工程师。* |
| **[平台 REST & SSE API 参考手册](./docs/api-reference.md)** | 后端所有 HTTP 接口和实时进度流接口说明，覆盖项目管理、规则审核、用例管理、实时跑测、历史缺陷导入与证据下载、安全合规、覆盖率、上线门禁、报告导出，以及在界面热切换大模型配置的接口示例。*适合前端和需要做系统对接的开发同学。* |
| **[`aqa` CLI 与服务进程管理完整手册](./docs/cli-guide.md)** | 逐条讲清 `aqa` 全部子命令的参数、退出码含义、常见研发流程怎么串起来用，以及 `pnpm platform:start\|stop\|restart\|status` 后台托管脚本的用法。*适合测试、研发和运维同学。* |
| **[外部系统零耦合接入指南与 ProjectPilot FinOps 实战评测报告](./docs/finops-onboarding-and-qa-report.md)** | 手把手教你怎么写一份 `profiles/<你的项目>.yaml` 把自己的系统接进来（包括自定义登录方式和只读库配置），并附带一次真实项目的完整跑测数据和发现真实严重 Bug 的实录。*适合准备接入新项目的团队和质量负责人。* |
| **[开发、扩展、部署与排障手册](./docs/development-and-deployment.md)** | 如何在本地构建和跑单测；怎么自己扩展新的执行工具、登录方式、核对规则、外部插件和测试技能包；Docker / K8s / Temporal / 监控部署指南和常见报错排障。*适合平台开发者和运维/SRE。* |

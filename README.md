# AQA — AI 原生智能测试平台

[手动接入三个示例项目](demos/README.md) · [半天上手指南](docs/half-day-guide.md) · [数据库初始化](docs/database-init.md) · [数据库字典](docs/database.md) · [公司环境部署与回滚](deploy/k8s/README.md)

任务统一通过 MySQL 排队。API 提交任务，Worker 领取执行，Scheduler 负责定时计划和异常恢复。Redis 负责事件唤醒、源码索引缓存和模型并发限流，详见[部署和故障恢复](deploy/k8s/README.md)。数据库目标版本为 `0015`。在「任务管理」查看队列与定时测试，在「项目管理 → 权限与审计」维护成员权限和查看审计记录，在「项目管理 → 质量协作」完成发布签核。顶栏「我的消息」汇总各项目的个人通知。

从「项目管理 → 版本目录 → 源码包 / ZIP」上传不同子版本的同名仓库，即可查看文件增删改并进入全自动测试。上传只提供分析材料，点击测试需另配已部署的测试入口。

在「项目管理 → 项目技能」可按测试环节挂载专属 Markdown 规范。可用[订单金额核对示例](docs/examples/订单金额核对.md)试跑，参见[挂载与调优](docs/half-day-guide.md#挂载项目技能)。快速生成和合并评审均需主动选择。

在「测试用例 → 详情 → 测试文件与回调」配置样本、数据模板和真实外部通知。任务工作台支持按阶段续跑或单独补报告。「AI 模型与系统设置 → 效果评测」支持双组模型盲测。详见[操作示例](docs/half-day-guide.md#给用例提供物料准备数据)。

平台按项目和子版本组织规则、用例、脚本、回归与探索。全自动模式可以锁定符合条件的用例。请重点复核验收标准、未测项、缺陷证据和发布建议。

---

## 1. 平台核心能力一览

- **项目管理与多端配置**：支持在线编辑项目、**独立维护多个代码库**（前端仓 + 多个后端微服务仓 + 文档仓，AI 扫描与改动圈选全覆盖）、**配置多个只读测试数据库**（直接填 MySQL 地址、端口、库名、用户名和密码，密码加密存库）、绑定多个系统入口（PC 后台 / H5 / 接口服务 / 小程序）、配置**跨端联动关系**（如工作号企管端 → 员工端）、管理多角色测试账号（凭证加密存储，使用专用测试账号）；**默认采用「AI 自动看页面登录（`ai_auto`）」**——新建项目只需填测试账号/验证码或直接 Token（可选写一句大白话登录说明），无需手填登录接口、密钥或 JSONPath，AI 打开页面自动识别控件登录并抓取 Cookie / Token 供页面与接口测试复用；同时保留 **4 种高级手动接口策略**在折叠高级区按需覆盖。
- **质量驾驶舱（按版本）**：上线质量评估（建议放行 / 有风险需确认 / 暂不建议上线）、质量评分、核心指标卡、多版本缺陷与质量趋势、五维测试覆盖雷达图（功能 / 交互体验 / 规则单元 / 安全权限 / 多端集成）、高风险业务模块 Top 10 与近期测试执行记录。
- **业务规则与项目知识库**：支持手动维护业务规则（修改后自动把关联旧用例标为「需重新核对」）；支持批量导入历史资料（`doc / docx / xlsx / md / csv / pdf / png / jpg / html`）并让 AI 扫描代码库自动提炼规则——**没有正式需求文档、只有代码库和零散资料也能直接开工**。
- **需求文档 → 用例生成 → AI 评审 → 执行回归全闭环**：
  - **需求文档**：「全部版本」汇总各子版本的需求。点击「切换版本」进入需求所属的子版本，再编辑需求或生成用例。「从文件创建」会把一次上传的多个文件合并为一条需求。要分别创建多条需求，请分次上传。
  - **测试用例**支持结合需求、业务规则和源码生成用例，也可以按自定义检查清单进行 AI 辅助评审与修订。评审通过后，系统会锁定预期结果，并将 P0、P1 用例自动加入当前版本的回归列表。已评审通过的 P0 用例还需具备有效且经过运行验证的脚本，才能手动加入核心回归。
  - **核心回归测试**复用各子版本已验证的脚本，可全量执行、手动勾选或按代码改动选择回归范围。脚本在「测试用例」中维护，支持登记数据准备与 `finally` 逆序清理，失败自动分析原因（区分产品 Bug / 脚本需修复 / 环境异常 / 预期过期），脚本问题受控自动修复，确认产品 Bug 自动入缺陷中心。
- **AI 自主探索（逛页面找 Bug）**：无需编写脚本或需求文档，AI 扮演不同测试角色视角（越权检查员 / 表单边界挑刺员 / 主流程体验员 / 全站报错巡检员 / 跨端联动测试员）操作真实浏览器自主逛页面，支持逐步截图、异常筛选和全程录屏回放，自动抓出 500 接口、JS 报错与越权问题，并沉淀缺陷与用例草稿。
- **缺陷中心、历史避坑与版本测试报告**：按版本汇总并筛选缺陷；高频 Bug 可收入**历史避坑库**并一键**转为业务规则**或**加入评审检查清单**；版本测试报告支持自定义模板并导出 **Word（`.docx`）/ PDF 打印 / 网页（HTML）/ Markdown**。
- **AI 模型、测试规范与账号权限**：在线增删改大模型配置（**苍穹由代理使用固定 AppID 自动鉴权，OpenAI 兼容模型可单独填写 API Key，密钥加密保存并自动热加载**）并一键**测连通**；**全局默认 + 8 个 AI 环节（规则提炼 / 用例生成 / 用例评审 / 脚本编写 / 失败分析 / 自主探索 / 自动登录 / 原型图识别）可分别指定模型**，发起单次任务时也可临时换模型；在线编辑 5 套 **AI 测试规范（Skills）**（直接粘贴团队自己的用例设计标准即刻生效）；管理员可在线管理团队账号、角色与项目访问权限；提供 `POST /api/v1/webhooks/trigger` 供 CI/提测流水线触发回归。
- **页面内 AI 任务工作台**：各业务页面内置任务工作台，按页面筛选本页发起的 AI 任务，实时查看操作依据、观测结果与工具调用轨迹、实际提示词与上下文、子智能体轮次/耗时/Token 统计，支持取消任务、删除单条记录和批量清理。工作台显示最近 40 条任务，批量清理只删除当前筛选列表中已结束的任务。
- **每任务独立一次性容器隔离**：支持 `docker`（默认，本地与单机部署，每任务一次性加固 `--rm` 容器）与 `kubernetes`（独立沙箱命名空间内创建一次性 Job 和临时 Secret，结束后自动清理）两种模式，控制台实时查看容器运行态并支持**一键强制终止销毁容器**。

---

## 2. 本机端口规划

| 服务 | 本机地址 | 说明 |
| :--- | :--- | :--- |
| **Web 控制台（开发模式）** | `http://127.0.0.1:4811` | Vue 3 + Element Plus + ECharts（自动代理 `/api` 到 `:4810`） |
| **Platform API** | `http://127.0.0.1:4810` | FastAPI + SSE（Swagger 文档：`/api/v1/docs`） |
| **Worker** | 无监听端口 | 每 0.5 秒轮询 MySQL，领取任务并执行，支持多副本 |
| **Scheduler** | 无监听端口 | 触发定时测试、恢复过期租约并清理过期回调 |
| **模型连接服务（Provider Proxy）** | `http://127.0.0.1:8790` | Node 协议转换代理（复用 `data-agent`，Anthropic ⇄ OpenAI + 苍穹签名 + 用量统计） |
| **Redis 7.4** | `127.0.0.1:6379` | 必需，按 `AQA_PREFIX` 隔离键空间，任务队列和事件正文保存在 MySQL |
| **MySQL 8.0（平台主库）** | `127.0.0.1:3311` | 平台唯一主数据库（`InnoDB` + `utf8mb4` + `Alembic` 迁移，Docker Compose 一键拉起；单元测试可显式传入 SQLite URL） |

---

## 3. 快速启动（本地开发）

环境要求：Python >= 3.11、`uv`、Node.js >= 22、Docker。

### 首次准备

```bash
git clone git@github.com:wangtong1122/aqa.git && cd aqa

# 1. 安装后端、代理与前端依赖
uv sync --locked
uv run playwright install chromium
(cd services/provider-proxy && npm ci && npm run build)
(cd web && npm ci)

# 2. 复制配置并替换占位符。密钥可用 openssl rand -base64 32 生成
cp -n .env.example .env

# 3. 确认 .env 中 AQA_EXECUTION_MODE=docker，构建本地沙箱镜像
docker build -f sandbox/Dockerfile -t aqa-sandbox:latest .
```

本地 Docker 任务会挂载当前仓库的 `src/`，Python 依赖则来自沙箱镜像。拉取代码后，如果 `pyproject.toml` 或 `uv.lock` 有变化，请重新执行第 3 步，镜像标签需与 `.env` 中的 `AQA_SANDBOX_IMAGE` 一致。宿主机上的 `uv sync` 不会更新镜像。若任务因 `ModuleNotFoundError`（如缺少 `redis`）失败，重建后重新提交任务。

### 手动启动

在仓库根目录启动 MySQL 和 Redis，两个端口仅绑定本机回环地址。宿主机进程和 Compose 共用根目录 `.env`，预览容器内使用服务名和容器端口。Redis 需要密码，示例中的账号和密码仅供本地开发。

已有本地环境请先用 `docker compose ls` 确认原项目名。如果与默认名 `aqa` 不同，在本机 `.env` 中设置 `COMPOSE_PROJECT_NAME=原项目名` 以复用已有 MySQL 卷，避免启动另一套空库。

已有环境请保留原有密钥，对照 [.env.example](.env.example) 补齐 `AQA_DATABASE_HOST`、`AQA_DATABASE_PORT`、`AQA_DATABASE_NAME`、`AQA_DATABASE_USERNAME`、`AQA_DATABASE_PASSWORD` 和 Redis 配置段。把原来的 `AQA_MYSQL_DB`、`AQA_MYSQL_PORT` 分别迁入库名和端口，清理旧的连接串。数据库和 Redis 密码按原文填写，已有 MySQL 卷需沿用原账号和密码。修改后重启宿主机服务。

```bash
docker compose up -d --wait
uv run alembic upgrade head   # 首次建库或升级时执行，先确认 .env 指向本地 AQA 库

# 仅隔离的本地开发新库执行，生产环境请按数据库初始化手册设置独立密码
cat docs/sql/dev_users.sql docs/sql/init_data.sql | docker compose exec -T mysql \
  sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql --default-character-set=utf8mb4 -u"$MYSQL_USER" "$MYSQL_DATABASE"'
```

模型和路由只保存在 MySQL 的 `model_configs` 表。空表可以启动服务，首次在「AI 模型」页面保存时创建全局记录。API 和模型代理启动不查询模型配置，保存后新请求立即生效。

升级时先停止旧版服务，保留原配置，执行迁移并重新构建代理。API、Worker 和代理需要连接同一个平台库。代理可通过 `AQA_PROXY_DATABASE_URL` 使用独立账号，需有 `model_configs` 的 SELECT 和 `model_requests` 的 INSERT 权限。备份数据库时请另外保管 `AQA_SECRET_KEY` 和供应商环境变量。保存内联密钥时需要有效的主密钥。

模型请求用量和可选的脱敏追踪保存在 MySQL 的 `model_requests` 表。升级旧环境时，请按[历史用量导入说明](services/provider-proxy/README.md#历史用量导入)迁移已有记录。

模型使用各自的 API Key 或环境变量引用，苍穹使用代理内置 AppID。供应商共享密钥不会被读取或迁移。

沙箱复用 AQA 平台库连接，应用层按项目过滤数据。需要分析被测数据库时，在项目中填写[只读连接信息](deploy/k8s/README.md#沙箱数据库访问)，无需改动被测库。只使用上传的版本源码包时无需配置本机仓库。使用本机仓库时，在 `AQA_SANDBOX_REPOS` 中按项目列出允许只读挂载的仓库绝对路径，禁止使用数据目录或它的上级目录。

以下服务都在宿主机前台运行。每条命令各用一个终端，工作目录均为仓库根目录。

**终端 1 · 平台 API（4810）**

```bash
uv run aqa serve --host 127.0.0.1 --port 4810
```

**终端 2 · 模型代理（8790）**

```bash
node --env-file=.env services/provider-proxy/dist/server.js
```

**终端 3 · Worker，领取并执行任务**

```bash
uv run python -m aqa.coordination.service worker
```

**终端 4 · Scheduler，处理定时计划和过期租约**

```bash
uv run python -m aqa.coordination.service scheduler
```

**终端 5 · 前端开发服务器（4811）**

```bash
npm --prefix web run dev -- --host 127.0.0.1 --port 4811
```

打开浏览器访问 `http://127.0.0.1:4811`，执行开发账号脚本后，可使用以下本地账号登录。
- 管理员：`admin` / `Admin@123456`
- 测试工程师：`qa_wang` / `Qa@123456`

生产环境请按[数据库初始化手册](docs/database-init.md)设置独立管理员密码并执行基础数据 SQL。API 启动不写入默认数据，也不补齐存量项目基线。

登录后在左侧 **「项目管理」** 新建你的测试项目即可开始使用。

### 检查与停止

```bash
docker compose ps
docker compose exec -T redis redis-cli ping  # PONG
curl -fsS http://127.0.0.1:8790/ready
curl -fsS http://127.0.0.1:4810/api/v1/ready
```

API、Worker 和 Scheduler 自动读取根目录的 `.env`，共用 MySQL 和 Redis。Redis 故障时 API 和代理就绪检查返回 503，Worker 对待领取任务保留 MySQL 排队状态。若任务一直排队，请检查 Redis 和终端 3 的 Worker 日志。

停机或升级前先暂停定时计划，等待任务执行完毕。在各服务终端按 `Ctrl+C` 退出，最后执行 `docker compose stop mysql redis`。

---

## 4. 每任务独立容器（Docker / Kubernetes）

默认 `.env` 中 `AQA_EXECUTION_MODE=docker`（本地与单机部署均采用每任务独立一次性加固容器，不再支持 `local` 进程模式）：

```bash
# 1. 构建加固执行沙箱镜像（非 root 10000:10000、只读根文件系统、内置 Chromium，无 curl/wget）
docker build -f sandbox/Dockerfile -t aqa-sandbox:latest .

# 2. 本地/单机保持 AQA_EXECUTION_MODE=docker 并启动平台 API
# （生产集群设为 AQA_EXECUTION_MODE=kubernetes，详见 deploy/k8s/README.md）

# Compose 预览启动 MySQL、Redis、API 和模型代理。控制台另按第 3 节终端 5 启动。
# 预览不启动 Worker 和 Scheduler，完整测试请用第 3 节。
docker compose --profile preview up -d --build
```

Kubernetes 由运维按[部署与回滚操作单](deploy/k8s/README.md)手动应用[测试清单](deploy/k8s/test/)或[生产清单](deploy/k8s/prod/)。测试与生产分别使用 `aqa-test`、`aqa-prod` 及各自的沙箱空间。

---

## 5. 自测与常用运维命令

手动体验请打开[三个示例项目的接入指南](demos/README.md)。开发时可单独运行 `uv run --locked pytest -v tests/test_demo_projects.py`。这组测试仅使用临时 SQLite 和内存接口，不连接手动体验环境。

```bash
# Python 代码检查与全量单测
uv run ruff check src tests
uv run pytest -q

# 数据库迁移（离线导出 SQL 交由运维手动执行，或直接调用原生 alembic）
uv run aqa db sql              # 离线输出全量 MySQL 8.0 建表 DDL（不连库）
uv run aqa db sql 0014:0015    # 离线输出增量迁移 DDL

# 离线加密敏感配置为 enc:v1:...（需设置 AQA_SECRET_KEY）
uv run aqa secret encrypt "your-api-key"

# 模型连接服务（Provider Proxy）测试（含加密 API Key 解密与配置热重载）
(cd services/provider-proxy && npm run typecheck && npm test)

# Vue 3 前端测试、类型检查与生产构建
(cd web && npm test && npm run typecheck && npm run build)
```

---

## 6. 文档导航

在仓库根目录执行以下命令可重新生成中文数据字典和离线手册。手册内嵌 4 张图，支持放大和查表。生成手册需要已安装的 Mermaid CLI（`mmdc`），可通过 `--browser-config` 指向本地 Puppeteer 配置。

```bash
uv run --locked python scripts/export_schema.py
uv run --locked python scripts/export_handbook.py  # 输出 dist/aqa-handbook.html
```


- [薄荷助手 UI 规范与组件用法](web/DESIGN.md)
- [架构与功能设计](docs/architecture.md)
- [系统 AI 功能实现全览指南](docs/ai-capabilities-guide.md)
- [「全部版本」与子版本](docs/baseline-version.md)
- [AI 用例生成与核心回归](docs/ai-gen-and-core-regression.md)
- [缺陷与测试用例自定义批量导出（xlsx）](docs/custom-xlsx-export.md)
- [知识库文档分片全量生成与覆盖率台账](docs/kb-doc-sharding-coverage.md)
- [模型连接服务（Provider Proxy）技术说明](services/provider-proxy/README.md)
- [Kubernetes 生产部署指南](deploy/k8s/README.md)
- [核心测试模块功能、流程与智能体指南](docs/core-testing-modules.md)
- [核心测试技能（Skills）与提示词设计手册](docs/core-testing-skills-and-prompts.md)

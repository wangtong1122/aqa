# AQA v2 — AI 原生智能测试平台（MVP）

> **核心架构**：`项目 → 版本 → 需求` 三级主轴；强 Agent（Claude Agent SDK + Provider Proxy）负责测试设计、自定义规则评审、脚本生成、根因诊断与受控自愈；QA 把关“评审落库锁定预期”与“缺陷确认”；三道确定性硬守卫（SQL 只读 AST、断言防削弱 AST、PreToolUse Hook）与数据自动清理兜底质量红线。

## 1. 平台核心能力一览

- **项目与多端多仓配置**：支持在线编辑项目、配置多个端（Web / H5 / API / 小程序，可绑定不同代码仓库）、维护端间交互契约（如工作号 企管端 → 员工端）、自定义多个测试账号（A/B/C… 密文托管）、内置 **4 种认证策略**（全媒体测试模式直登 / 手机号+固定验证码 / 静态 `Authorization` Token / 自定义插件）及账号级策略覆盖。
- **质量驾驶舱（按版本）**：版本发布门禁（放行 / 提醒 / 拦截）、质量分、KPI 网格、跨版本缺陷与质量趋势、五维覆盖雷达图（功能/交互/规则单元/安全权限/多端集成）、高风险模块 Top 10、近期批次与模型用量。
- **业务规则中心 & 历史冷启动导入**：手动新增/编辑/启停业务规则（变更自动标记关联用例为“规则已变更·待复审”）；支持批量导入历史需求、原型图、设计文档、历史用例、缺陷清单（`doc/docx/xlsx/md/csv/pdf/png/jpg/html`）+ 扫描多仓代码沉淀知识库与规则（W0）。
- **版本需求与测试全闭环**：
  - 需求按版本目录维护，支持多格式多文件上传解析并自动提炼需求名称与概要；
  - **W1 多维度用例生成**：关联需求文档与业务规则中心，覆盖功能 / 用户体验交互 / 单元 / 安全 / 集成五大维度；
  - **W1.5 自定义规则用例评审**：自定义评审检查清单写入 Prompt，触发 AI 评审与一键修订；评审通过落库锁定预期，**P0/P1 自动纳入版本回归测试用例（自动化接口用例）**；
  - **W2/W3 可执行用例与回归执行**：支持单/多需求执行与版本 P0/P1 回归，强制测试数据准备与 `register_cleanup` 逆序清理，失败自动做根因诊断并记录缺陷到缺陷中心（绑定失败用例）。
- **缺陷中心、质量进化中心与版本测试报告**：按版本自动同步，区分级别（致命/严重/一般/提示）、类型（参数校验未生效/接口直抛500/越权放行/页面布局调整/操作交互优化等）与状态（待确认/未修复/关闭/误报）；质量进化中心沉淀缺陷模式库、门禁历史与跨版本进化趋势；支持自定义测试报告模板一键生成并导出 HTML / Markdown 版本测试报告。

## 2. 独立端口规划（与旧平台和业务系统零冲突）

| 服务 | 本机地址 | 说明 |
| :--- | :--- | :--- |
| **Web 控制台（开发模式）** | `http://127.0.0.1:4811` | Vue 3 + Element Plus + ECharts（自动代理 `/api` 到 `:4810`） |
| **Platform API（含生产静态托管）** | `http://127.0.0.1:4810` | FastAPI + SSE（Swagger 文档：`/api/v1/docs`；构建 `web/dist` 后可直接访问控制台） |
| **Provider Proxy** | `http://127.0.0.1:8790` | Node 协议转换代理（复用 `data-agent`，Anthropic ⇄ OpenAI + 苍穹签名 + 用量统计） |
| **PostgreSQL（Docker Compose）** | `127.0.0.1:5439` | 生产/容器数据库（本机开发不配 `AQA_DATABASE_URL` 时自动使用本地 SQLite） |

## 3. 快速启动（本地开发）

环境要求：Python >= 3.11、`uv`、Node.js >= 20。

```bash
cd /Users/sunset/work/AI/aqa-v2

# 1. 安装后端、代理与前端依赖
uv sync
uv run playwright install chromium
(cd services/provider-proxy && npm install && npm run build)
(cd web && npm install && npm run build)

# 2. 初始化 .env 与 config/models.yaml，并写入默认账号与 4 个示范项目
uv run aqa init
uv run aqa seed

# 3. 一键启动 Provider Proxy (:8790) + Platform API (:4810) + Console Web (:4811)
./scripts/platform-ctl.sh start
```

打开浏览器访问 `http://127.0.0.1:4811`（或 `http://127.0.0.1:4810`），默认本地账号：
- 管理员：`admin` / `Admin@123456`
- 测试账号：`qa_wang` / `Qa@123456`

已预置 4 个典型业务示范项目：`finops`（自定义两步握手）、`worknumber`（企管端 → 员工端多端多仓 + 手机号固定验证码 + 静态 Token 覆盖）、`allmedia`（全媒体测试模式直登）、`audit`（智慧审计平台）。

停止服务：`./scripts/platform-ctl.sh stop`。

## 4. Docker Compose / Kubernetes 部署

```bash
# Docker Compose（PostgreSQL 16 + Provider Proxy + Platform API & Web）
docker compose up -d --build

# 加固执行沙箱镜像（非 root 10000、只读根文件系统、无 curl/wget）
uv run aqa sandbox build
```

Kubernetes 双命名空间生产部署清单与说明见 [deploy/k8s/README.md](deploy/k8s/README.md)。

## 5. CLI 评测与自测命令

```bash
# Python 单元与全栈 API 集成测试（含真实 Node Provider Proxy 跨语言联调）
uv run pytest -v
uv run ruff check src tests

# Provider Proxy 测试（42 项）
(cd services/provider-proxy && npm run typecheck && npm test)

# Vue 3 前端类型检查与生产构建
(cd web && npm run typecheck && npm run build)

# 测试环境服务器四模型 PoC 对比与盲评 CLI
uv run aqa eval run-w1 finops-poc -m glm-5.1 -m glm-5.2 -m minimax-m2.7 -m deepseek-v4-flash --repeats 2
uv run aqa eval export-review finops
uv run aqa eval scorecard finops
```

## 6. 文档导航

- [AQA v2 整体设计规划（v2.1）](docs/aqa-v2-design.md)
- [M0 PoC 评测方案](docs/aqa-v2-poc-plan.md)
- [Provider Proxy 说明](services/provider-proxy/README.md)
- [Kubernetes 部署手册](deploy/k8s/README.md)

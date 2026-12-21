# AQA 项目分析

起点为提交 `f0a0ea4`，工作区干净，领先远端 20 次提交。运行环境为 Python 3.12.4、Node 22.23.1。核心 Python、Vue 和 TypeScript 源文件约 8.1 万行。以 README、docs/architecture.md、docs/baseline-version.md、web/DESIGN.md 和代理 README 为入口，按调用链和运行结果核对。

## 数据与模块边界

- web/src/router/index.ts 按路由加载登录页和 12 个工作页。Pinia 恢复身份、项目和版本，AppShell 持有全局选择器。页面通过 api/index.ts、client.ts 调用 /api/v1。切换上下文不重建所有子组件，所以列表、详情和表单需分别处理请求失效。
- 项目管理维护入口、账号、仓库、数据库、版本与协作配置。规则与知识库提供项目级资料。需求、用例、核心回归、探索、缺陷页使用版本范围，基线聚合各子版本，写入限制见 api/version_scope.py。基线报告支持汇总生成。
- FastAPI 的 app.py 装配 15 组路由。deps.py 处理访问检查，SQLAlchemy 会话管理事务，db/models 按业务域组织，db/repositories 批量读取列表。主库 MySQL 8，Alembic 0013，测试显式使用 SQLite。
- API 同事务提交任务和 outbox。Worker 按全局、项目和模型额度领取，凭轮次和心跳维持租约。一个 Worker 持有 MySQL 命名锁，负责定时计划、过期租约恢复和回调清理。报告及源码历史索引在 Worker 本地执行，其余由调度器交给沙箱。MySQL 保存事件，Redis 可选，工作台按 SSE 游标续读。
- 工作流串联用例生成、评审、锁定、执行与证据，质量门禁数据供驾驶舱、复盘和报告使用。任务页展示项目队列与计划。设置页维护模型、用量和团队。独立 Node 代理读取模型配置、转发流并记录用量。

## 起始验证

- uv run --locked ruff check src tests 通过。uv run --locked pytest -q 收集 238 项，运行到第 57 项时长时间等待，另做超时栈定位。最终状态见 REPORT.md。
- 在 web 与 services/provider-proxy 分别运行 npm run test、npm run typecheck、npm run build。Web 10 项通过，代理 55 项通过，未配置测试 Redis 时跳过 1 项。两端类型检查和构建无报错。图表块 1037.93 kB，gzip 343.58 kB。
- 隔离 AQA_HOME，显式指定临时 SQLite，用 tests.helpers.seed_demo_projects 填充样例，回环地址提供构建产物及真实 API。登录空表单可聚焦，登录后按导航遍历全部工作页。1440×900 桌面窗口下主内容无横向溢出，首次巡检无控制台错误、警告或 API 4xx/5xx。未操作现有数据库或部署。

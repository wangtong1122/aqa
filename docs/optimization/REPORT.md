# AQA v2 优化交付报告

基准为 v2 分支 f0a0ea4。按桌面端要求验收。共关闭 [18 项问题](ISSUES.md)，其中 P1 8 项、P2 8 项、P3 2 项。未确认 P0。后端、Web、模型代理共 322 项测试通过。没有新增依赖、表结构变动、生产配置改动或远端推送。

## 修复与兼容性

|问题及提交|根因与修复|验证|
|---|---|---|
|01 d4a7fe8|账号写入前未校验失效项目或重复成员。批量核对后去重，保持已有成员角色，区分省略和空列表|错误项目 404，无部分写入。重复项目只写一行|
|02 fd023bc|异步报告漏掉模板所属项目检查。入队前及执行时复用模板解析|缺失和跨项目模板同步、异步都返回 404，没有遗留任务|
|03 fac3c1a|无效 Cron 使整批调度回滚。单独暂停、记录原因，允许停用，重新启用时校验|正常计划仍入队，错误计划返回 422|
|04 06f803c|旧索引工作进程在重新排队后仍能写任务终态。按 outbox、任务的顺序加锁并核对轮次|旧轮次不再将 queued 改为 completed，正常轮次可完成|
|05、05a、06、06a bceb7cd、1f7907c、f72e6c0、702a1a8|迟到的请求覆盖新页面。独立资源各自判断最新请求，销毁时失效。报告保留新模板 ID，规则切项目清掉旧文档选择，执行抽屉支持重试|真实 Vue setup 的乱序响应、A→B→A 草稿、关闭重开及连续保存|
|07 4c7a359|公共请求层重复处理错误，网络异常直接透出，迟到的 401 可能退出新会话。共用传输处理，保留结构化错误和主动取消|断网、HTML 网关响应、业务错误、两代会话及 SSE|
|08、09 bed7f0a、1940322|项目摘要逐项目加载整行关联，图表引入全包。改用索引计数、最新版本投影和按需注册|见下表。子版本优先、仅基线回退及无版本均与详情一致|
|10 9d4d804|错误流读取失败跳过计时器清理。将清理放入 finally|模拟断流仍保留 429，计时器释放|
|11 a381ce1|按用户确认保留全局模板编辑行为，提示共享影响范围，默认开关和保存按钮明确对象|新建和编辑项目模板时不显示全局提示|
|12 29cd6ea|测试导入 ORM 模型被误收集。沿用同仓库测试别名惯例|原 238 个测试节点全部保留，11 条收集警告清零|
|13 85164c9|缩小窗口时旧画布撑开单列网格。允许列收缩，图例翻页，双轴标签留白，补充区域名称|缩放后画布跟随容器，图例和坐标可读|
|14 14b574f|复审发现模板与报告绑定到同一次成功条件。拆分加载与刷新，互相独立|报告失败仍展示模板，保存模板额外读取报告正文由 1 次降至 0 次|
|15 45ccb70|空评分被追加为第二个未评估。列表和预览复用摘要逻辑|缺失分数只显示结论，0 分仍展示|
|16 30877db|退出触发项目清空和消息刷新，401 再次清空会话。退出后失效旧响应并停止查询|真实退出后额外消息请求从 3 次降至 0 次|

## 实测

|指标|基线|最终|测量口径|
|---|---:|---:|---|
|项目列表 SELECT|102|2|20 个项目，管理员请求含鉴权。SQLAlchemy 监听计数，最终另以 MySQL 复核|
|EChartBox JS|1037.93 kB|518.30 kB|Vite 默认生产构建|
|EChartBox gzip|343.58 kB|173.58 kB|同上，缩小约 49.5%|
|入口 JS gzip|379.92 kB|380.09 kB|同上，增加 0.17 kB|

查询次数衡量应用与数据库的往返，相关子查询仍消耗数据库资源。未据此推断线上延迟或吞吐量。

## 桌面验收路径

1. **登录与切换正常**。空用户名提交后焦点回到输入框。示例库登录后可在项目和版本间切换。离开有报告的项目后旧报告清空。
2. **工作页首屏正常**。在 1440×900、1280×800 分别访问驾驶舱、项目、规则与知识库、需求、用例、核心回归、任务、探索、缺陷、复盘、报告和设置。主区域均无横向溢出，未见控制台错误或警告。查看驾驶舱柱线图和雷达图，复盘图表具备区域名称。执行批次打开、刷新和重开均显示同一批次的正确统计。
3. **报告结论已修复**。同一 MySQL 报告，以初始版本和最终前端在相同桌面窗口对照。生成报告缺少证据时，列表、预览各显示一次未评估。

|修改前|修改后|
|---|---|
|![原报告](screens/desktop-report-before.jpg)|![更新后报告](screens/desktop-report-after.jpg)|

4. **全局模板影响范围已明确**。编辑区直接说明保存会影响所有使用此模板的项目，提供项目模板入口。创建项目模板后改名，服务器收到一次 POST 和一次 PUT，列表只保留改名后的记录。

|修改前|修改后|
|---|---|
|![原模板抽屉](screens/desktop-template-before.jpg)|![更新后模板抽屉](screens/desktop-template-after.jpg)|

5. **消息和退出已修复**。打开报告生成通知并标为已读，重登后角标为零。最后一次复测中未读数及正文分别返回 200，退出返回 200，之后没有消息请求。

## 验证记录

|命令或步骤|结果|
|---|---|
|uv run --locked ruff check src tests|通过|
|uv run --locked pytest -q|基线 238 通过，11 条 ORM 收集警告，363.07 秒。慢用例另做 25 秒栈诊断，诊断有超时提示，完整测试最终通过|
|.venv/bin/pytest --collect-only -q|对比初始节点，只新增 5 项|
|NO_PROXY='*' no_proxy='*' uv run --locked pytest -q|最终 243 通过，178.48 秒，无警告。仅本次进程设置，隔离本机 HTTP 代理，未修改项目配置|
|uv build --wheel --out-dir 临时目录|生成 aqa-0.1.0-py3-none-any.whl|
|.venv/bin/pytest -q tests/test_orm_lists.py，tests/test_enterprise.py 的 -k 分组及三个别名修改文件|列表 5 项、成员、报告、调度、租约等相关组及别名组 15 项通过，全量已覆盖|
|npm --prefix web run test / typecheck / build 分别执行|22 项通过，vue-tsc 和 Vite 构建通过。初次按需引入图表出现实例类型不匹配，改用 init 返回类型后解决|
|在 web 中执行 node --test tests/view-requests.test.mjs 和 node --test tests/api-errors.test.mjs|分别覆盖实际页面状态与请求层。修复前失败的场景均通过|
|npm --prefix services/provider-proxy run typecheck 和 npm --prefix services/provider-proxy run build|均通过|
|AQA_TEST_REDIS_URL=redis://127.0.0.1:19481 npm --prefix services/provider-proxy run test|临时本地 Redis，57 通过，无跳过。基线未设置地址时 55 通过、1 跳过|
|在 services/provider-proxy 中执行 node --import tsx --test --test-name-pattern='broken upstream' test/proxy-e2e.test.ts|先复现计时器未释放，修复后全量通过|
|git diff --check f0a0ea4、逐项 git diff --cached --check|通过|

另用本机 Docker 的 mysql:8.0 创建回环端口、临时内存数据卷的独立实例。通过 init_db() 在线迁移至 0013，TestClient 调用 ready、账号、项目、报告和队列接口。手动组合两个独立测试时曾使用重复的版本名，调整临时样例后完成复核。8 个线程争抢同一任务，仅一次领取成功。混合好坏计划时正常入队。调用 Worker 的 run 完成后台报告，HTML、Markdown、DOCX 导出均返回成功且有内容。浏览器使用构建产物和真实 API，另以 git archive f0a0ea4 web 重建原前端对照。隔离实例和临时服务已停止。

## 文件清单

- `src/aqa/` 下的 `api/routers/auth.py`、`api/routers/cockpit_evolution.py`、`api/routers/operations.py`、`api/routers/projects.py`、`coordination/service.py`、`workflows/runtime_bridge.py`
- `tests/` 下的 `test_enterprise.py`、`test_evidence_and_scheduling.py`、`test_orm_lists.py`、`test_tier1_coverage_and_fix_verify.py`、`test_trustworthy_quality_gates.py`
- `services/provider-proxy/` 下的 `src/proxy.ts`、`test/helpers.ts`、`test/proxy-e2e.test.ts`
- `web/src/` 下的 `api/client.ts`、`components/EChartBox.vue`、`components/PersonalInbox.vue`、`components/RunDetailDrawer.vue`、`utils/useLatestRequest.ts`、`utils/useMedia.ts`、`views/EvolutionView.vue`、`views/ProjectsView.vue`、`views/ReportsView.vue`、`views/RulesKnowledgeView.vue`
- `web/tests/` 下的 `api-errors.test.mjs`、`view-requests.test.mjs`
- `docs/optimization/` 下的 `ISSUES.md`、`PLAN.md`、`PROGRESS.md`、`PROJECT_ANALYSIS.md`、`REPORT.md`、`screens/desktop-report-after.jpg`、`screens/desktop-report-before.jpg`、`screens/desktop-template-after.jpg`、`screens/desktop-template-before.jpg`

## 复审与剩余风险

- 按 f0a0ea4 起的累计差异核对接口返回、调用方、行锁次序、异步生命周期、模板权限、组件注册和测试收集。复审追加的 14–16 已重新验证。清单中没有待确认或待修复项。
- 浏览器验证覆盖所有一级工作页和上述交互。未逐个执行所有表单、角色组合与每个业务分支，未做读屏器合规认证。按确认保留全局模板编辑权限，保存前仍需核对作用范围。
- 未使用真实供应商模型、外部回调、生产数据或 Kubernetes 集群，未执行完整的线上沙箱流程和长时间压力测试。相关自动化验证使用本地测试、模拟上游和隔离数据库。
- 上线前建议在预发布环境用代表性数据量复核项目摘要的查询计划和延迟，补跑真实模型、回调和多副本故障恢复。后续可将本次桌面交互加入持续集成。

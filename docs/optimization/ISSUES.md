# 质量问题清单

路径相对 src/aqa、web/src、services/provider-proxy/src。按可复现的触发条件排序。未确认 P0。状态和验证数据另见 PROGRESS.md。

|编号|优先级与模块 / 文件|触发、原因与影响|处理与修改风险|验证|状态|
|---|---|---|---|---|---|
|01|P1 账号 api/routers/auth.py|创建时重复项目违反唯一键，创建和修改时失效项目触发外键错误，表单收到 500|写入前批量核对、去重。低，保留空列表及已有角色语义|API 重复、无效、空、部分修改回滚|已修复|
|02|P1 报告 api/routers/cockpit_evolution.py|异步分支比同步分支少模板检查，无效选择排队后才失败|共用模板查询，后台执行时复核。低，无效请求提前 404|对照两条路径与 outbox|已修复|
|03|P1 调度 coordination/service.py、api/routers/operations.py|存量非法 Cron 使整批回滚，暂停操作也再次解析|逐计划处理解析错误，保留有效计划。低|同批好坏计划与开关|已修复|
|04|P1 源码索引 coordination/service.py、workflows/runtime_bridge.py|索引结束只检查终态，过期 Worker 可能结束新一轮任务|完成前锁定并核对租约。中，遵循现有锁序|旧轮次、新轮次及取消|已修复|
|05|P1 报告 views/ReportsView.vue|切换后模板 ID 仍属前项目，保存新模板后再次保存重复创建|请求序号、选择校对、保存后沿用 ID。中，防止意外清除当前输入|模拟乱序、浏览器新建后再保存|已修复|
|05a|P1 项目 views/ProjectsView.vue|A→B→A 迟到详情覆盖编辑，旧资料状态残留|详情序号及跨项目清理。低|模拟乱序|已修复|
|06|P1 规则 views/RulesKnowledgeView.vue|晚到的规则、文档替换最新内容，切换后旧选择残留|隔离并发加载，切换清旧数据，支持重试。中|乱序、失败、关闭、重开|已修复|
|06a|P1 执行批次 components/RunDetailDrawer.vue|切换批次后旧请求覆盖当前详情，失败时残留旧内容|按批次隔离并提供重试。低|乱序、关闭、重开|已修复|
|07|P2 Web 请求 api/client.ts|请求断网直接显示英文异常，网关 HTML 被当提示，过期 401 可能清除后续登录|统一传输错误，保留业务详情、主动取消和鉴权语义。中|网络错误、非 JSON、业务校验、会话切换|已修复|
|08|P2 项目列表 api/routers/projects.py|每个项目查五次关联并加载账号等整行，仅用数量及版本摘要|按项目聚合，批量投影版本。低，核对返回字段与顺序|SQL 计数及列表与详情对照|已修复|
|09|P2 图表 components/EChartBox.vue|驾驶舱、复盘、设置共用整个 ECharts 包，实际只用三类图|按需注册。中，保留图例、提示、ARIA、雷达坐标|前后构建与浏览器图表|已修复|
|10|P2 模型代理 proxy.ts|读取上游错误体抛错跳过清理定时器，突发断流会保留计时器至截止时间|在 finally 释放。低，保留原始 HTTP 状态|中断流及代理测试|已修复|
|11|P2 报告模板 views/ReportsView.vue|项目页面可修改所有项目共享的模板|按用户确认保留权限，编辑区提示影响范围。低|检查全局、项目、新建三种状态|已修复|
|12|P3 测试收集 tests/test_evidence_and_scheduling.py、test_tier1_coverage_and_fix_verify.py、test_trustworthy_quality_gates.py|导入的 ORM 类以 Test 开头，pytest 误判产生 11 条警告|沿用已有测试的别名写法。低|对照收集节点、全量执行|已修复|
|13|P2 复盘 views/EvolutionView.vue|桌面切到手机后画布仍有 454px，右侧裁切。单列网格受旧画布最小宽度限制，长图例折行压住坐标|单列允许收缩，图例可翻页，坐标留出名称空间。低|390px 与桌面来回切换，检查画布、截图与辅助名称|已修复|

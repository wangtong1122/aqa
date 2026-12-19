# AQA 数据库字典

MySQL 共 47 张业务表、537 个字段。另有迁移表 `alembic_version`，主键 `version_num VARCHAR(32)` 记录当前修订。

索引按业务问题组织。字段类型和可空性以 ORM 声明为准，唯一组合只列主键之外的约束。JSON 中的业务标识可能没有数据库外键。建库以 Alembic 导出的 SQL 为准。

执行 `uv run --locked python scripts/export_schema.py` 更新本文。关联示例见[半天上手指南](half-day-guide.md)。

|业务问题|表|用途|字段数|
|---|---|---|---:|
|如何调度与恢复|[task_outbox](#task_outbox)|MySQL 任务队列，领取时校验状态与轮次|6|
|如何调度与恢复|[task_attempts](#task_attempts)|任务执行租约和恢复记录|6|
|如何调度与恢复|[task_events](#task_events)|按任务追加的执行事件与断线续传游标|4|
|如何调度与恢复|[task_schedules](#task_schedules)|按上海时区执行的定时测试计划|8|
|如何调度与恢复|[resource_quotas](#resource_quotas)|全局、项目和模型并发上限|2|
|如何评测与协作|[audit_events](#audit_events)|管理操作与业务写入审计，不记录请求正文|7|
|如何评测与协作|[notifications](#notifications)|站内通知及个人已读标记|6|
|如何评测与协作|[model_configs](#model_configs)|平台模型配置|3|
|如何评测与协作|[ai_usage_records](#ai_usage_records)|单次智能体用量、成本及输入版本|11|
|如何评测与协作|[ai_evaluations](#ai_evaluations)|固定样本评测结果，保留会话所用技能及提示指纹|6|
|如何评测与协作|[skill_revisions](#skill_revisions)|项目技能发布前的完整快照，支持按版本回滚|5|
|如何评测与协作|[defect_followups](#defect_followups)|缺陷指派与跟进记录|6|
|如何评测与协作|[release_approvals](#release_approvals)|负责人对已冻结的门禁结论签核|5|
|谁能访问哪个项目|[users](#users)|平台用户账号|7|
|谁能访问哪个项目|[projects](#projects)|被测项目主表|14|
|谁能访问哪个项目|[project_members](#project_members)|项目成员授权|4|
|测哪套系统，使用什么资料|[app_surfaces](#app_surfaces)|项目系统入口（端）|12|
|测哪套系统，使用什么资料|[surface_contracts](#surface_contracts)|跨端交互契约|9|
|测哪套系统，使用什么资料|[project_accounts](#project_accounts)|项目托管测试账号|10|
|测哪套系统，使用什么资料|[project_databases](#project_databases)|项目只读业务数据库|13|
|测哪套系统，使用什么资料|[project_repos](#project_repos)|项目关联代码仓库|11|
|测哪套系统，使用什么资料|[versions](#versions)|项目版本目录|7|
|测哪套系统，使用什么资料|[source_snapshots](#source_snapshots)|子版本源码包|8|
|测哪套系统，使用什么资料|[knowledge_docs](#knowledge_docs)|项目知识库文档|9|
|测哪套系统，使用什么资料|[requirements](#requirements)|版本需求文档|12|
|测哪套系统，使用什么资料|[requirement_files](#requirement_files)|需求上传附件|12|
|根据什么判断对错|[business_rules](#business_rules)|项目业务规则|15|
|根据什么判断对错|[review_checklists](#review_checklists)|用例评审检查清单|8|
|根据什么判断对错|[test_cases](#test_cases)|测试用例|33|
|根据什么判断对错|[test_reviews](#test_reviews)|用例评审记录|12|
|根据什么判断对错|[test_scripts](#test_scripts)|自动化测试脚本|15|
|根据什么判断对错|[case_materials](#case_materials)|人工测试物料与数据模板的不可变修订|10|
|根据什么判断对错|[callback_tickets](#callback_tickets)|外部事件回调及单次消费记录|10|
|做过什么，证据在哪里|[agent_tasks](#agent_tasks)|后台 AI 任务记录|15|
|做过什么，证据在哪里|[exploration_sessions](#exploration_sessions)|AI 自主探索会话|26|
|做过什么，证据在哪里|[run_manifests](#run_manifests)|不可变必测清单|13|
|做过什么，证据在哪里|[run_manifest_items](#run_manifest_items)|必测清单条目|20|
|做过什么，证据在哪里|[test_runs](#test_runs)|测试执行批次|15|
|做过什么，证据在哪里|[test_results](#test_results)|测试用例执行结果|21|
|怎样确认和复测缺陷|[defects](#defects)|缺陷记录|33|
|怎样确认和复测缺陷|[defect_case_links](#defect_case_links)|缺陷与用例关联|5|
|怎样确认和复测缺陷|[defect_observations](#defect_observations)|缺陷观察与复现记录|25|
|怎样确认和复测缺陷|[defect_verifications](#defect_verifications)|缺陷修复验证记录|18|
|怎样确认和复测缺陷|[defect_patterns](#defect_patterns)|缺陷避坑模式库|11|
|怎样决定能否发布|[release_decisions](#release_decisions)|版本发布门禁决策|12|
|怎样决定能否发布|[report_templates](#report_templates)|测试报告模板|7|
|怎样决定能否发布|[test_reports](#test_reports)|版本测试报告|10|

## task_outbox

MySQL 任务队列，领取时校验状态与轮次

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`task_id`|`VARCHAR(36)`|否|PK → `agent_tasks.id`|任务标识|
|`state`|`VARCHAR(16)`|否||队列状态（pending、leased、done）|
|`generation`|`INTEGER`|否||领取轮次，旧租约不得再次启动任务|
|`failures`|`INTEGER`|否||旧版投递失败次数，保留用于兼容历史记录|
|`ready_at`|`DATETIME(6)`|否||下次领取或检查租约的时间|
|`error`|`VARCHAR(200)`|否||错误|

## task_attempts

任务执行租约和恢复记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`task_id`|`VARCHAR(36)`|否|PK → `agent_tasks.id`|任务标识|
|`generation`|`INTEGER`|否|PK|领取轮次，旧租约不得再次启动任务|
|`worker`|`VARCHAR(128)`|否||领取任务的实例|
|`started_at`|`DATETIME(6)`|否||开始时间|
|`heartbeat`|`DATETIME(6)`|否||最近心跳时间|
|`note`|`VARCHAR(255)`|否||最近处理说明|

## task_events

按任务追加的执行事件与断线续传游标

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`INTEGER`|否|PK|记录标识|
|`task_id`|`VARCHAR(36)`|否|→ `agent_tasks.id`|任务标识|
|`payload`|`JSON`|否||任务输入参数|
|`created_at`|`DATETIME(6)`|否||创建时间|

## task_schedules

按上海时区执行的定时测试计划

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`cron`|`VARCHAR(100)`|否||上海时区五段调度表达式|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`enabled`|`BOOL`|否||是否启用|
|`next_run`|`DATETIME(6)`|否||下次触发时间|
|`last_task`|`VARCHAR(36)`|否||上次发起的任务 ID|
|`note`|`VARCHAR(120)`|否||最近处理说明|

## resource_quotas

全局、项目和模型并发上限

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`scope`|`VARCHAR(150)`|否|PK|适用范围|
|`capacity`|`INTEGER`|否||并发上限|

## audit_events

管理操作与业务写入审计，不记录请求正文

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否||所属项目|
|`actor`|`VARCHAR(64)`|否||操作角色|
|`action`|`VARCHAR(128)`|否||操作名称|
|`target`|`JSON`|否||目标对象标识|
|`status`|`INTEGER`|否||当前状态|
|`created_at`|`DATETIME(6)`|否||创建时间|

## notifications

站内通知及个人已读标记

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`recipient`|`VARCHAR(64)`|否||接收账号|
|`message`|`VARCHAR(500)`|否||通知内容|
|`seen`|`BOOL`|否||是否已读|
|`created_at`|`DATETIME(6)`|否||创建时间|

## model_configs

平台模型配置

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`scope`|`VARCHAR(32)`|否|PK|平台配置固定为 global|
|`config_json`|`MEDIUMTEXT`|否||代理、供应商、模型与路由的有序 JSON，内联密钥加密保存|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## ai_usage_records

单次智能体用量、成本及输入版本

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`task_id`|`VARCHAR(160)`|否||任务标识|
|`workflow`|`VARCHAR(48)`|否||工作流|
|`model`|`VARCHAR(128)`|否||使用的模型|
|`tokens`|`INTEGER`|否||会话消耗的 Token|
|`cost_usd`|`FLOAT`|是||SDK 估算费用（美元），无报价时为空|
|`duration_ms`|`INTEGER`|否||执行耗时（毫秒）|
|`versions`|`JSON`|否||提示词与已挂载技能指纹|
|`status`|`VARCHAR(32)`|否||当前状态|
|`created_at`|`DATETIME(6)`|否||创建时间|

## ai_evaluations

固定样本评测结果，保留会话所用技能及提示指纹

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`usage_id`|`VARCHAR(36)`|否|→ `ai_usage_records.id`|关联单次智能体用量、成本及输入版本|
|`result`|`JSON`|否||任务产出|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## skill_revisions

项目技能发布前的完整快照，支持按版本回滚

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`skills`|`JSON`|否||替换前的项目技能列表|
|`replaced_by`|`VARCHAR(64)`|否||替换该版本的账号|
|`created_at`|`DATETIME(6)`|否||创建时间|

## defect_followups

缺陷指派与跟进记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`defect_id`|`VARCHAR(36)`|否|→ `defects.id`|关联缺陷记录|
|`assignee`|`VARCHAR(64)`|否||跟进人|
|`author`|`VARCHAR(64)`|否||记录作者|
|`comment`|`VARCHAR(500)`|否||处理意见|
|`created_at`|`DATETIME(6)`|否||创建时间|

## release_approvals

负责人对已冻结的门禁结论签核

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`decision_id`|`VARCHAR(36)`|否|PK → `release_decisions.id`|关联版本发布门禁决策|
|`approved`|`BOOL`|否||负责人是否通过签核|
|`comment`|`VARCHAR(500)`|否||处理意见|
|`reviewer`|`VARCHAR(64)`|否||签核账号|
|`created_at`|`DATETIME(6)`|否||创建时间|

## users

平台用户账号

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`username`|`VARCHAR(64)`|否||登录用户名|
|`display_name`|`VARCHAR(128)`|否||显示名称|
|`role`|`VARCHAR(24)`|否||角色：admin\|qa\|viewer|
|`password_hash`|`VARCHAR(256)`|否||密码哈希（Argon2id）|
|`is_active`|`BOOL`|否||是否启用|
|`created_at`|`DATETIME(6)`|否||创建时间|

## projects

被测项目主表

唯一组合 `code`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(64)`|否|PK|项目唯一 slug|
|`code`|`VARCHAR(24)`|否||用例编号前缀|
|`name`|`VARCHAR(128)`|否||项目名称|
|`description`|`MEDIUMTEXT`|否||项目说明|
|`data_prefix`|`VARCHAR(64)`|否||测试数据命名前缀|
|`default_auth`|`JSON`|否||默认认证策略配置|
|`default_headers`|`JSON`|否||默认请求头|
|`allowed_hosts`|`JSON`|否||出口域名白名单|
|`timeout_s`|`FLOAT`|否||默认请求超时秒数|
|`auto_confirm_repro_defect`|`BOOL`|否||复现成功是否自动确认缺陷|
|`agent_skills`|`JSON`|是||项目专属技能及生效环节|
|`record_video_on_failure`|`BOOL`|否||失败或异常时是否保留 Playwright 录屏|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## project_members

项目成员授权

唯一组合 `project_id, user_id`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`user_id`|`VARCHAR(36)`|否|→ `users.id`|关联平台用户账号|
|`role`|`VARCHAR(24)`|否||项目内角色：owner\|qa\|viewer|

## app_surfaces

项目系统入口（端）

唯一组合 `project_id, code`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`code`|`VARCHAR(48)`|否||端标识：web\|h5\|api\|admin_web\|emp_h5|
|`name`|`VARCHAR(128)`|否||名称|
|`kind`|`VARCHAR(24)`|否||端形态：web\|h5\|api\|miniapp|
|`base_url`|`VARCHAR(512)`|否||系统入口地址|
|`repo_name`|`VARCHAR(128)`|否||仓库名称|
|`repo_path`|`VARCHAR(512)`|否||仓库路径|
|`repo_git_url`|`VARCHAR(512)`|否||仓库远程地址|
|`repo_branch`|`VARCHAR(128)`|否||代码分支|
|`docs_dir`|`VARCHAR(128)`|否||仓库文档目录|
|`default_auth`|`JSON`|是||默认认证配置|

## surface_contracts

跨端交互契约

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`name`|`VARCHAR(128)`|否||名称|
|`source_surface`|`VARCHAR(48)`|否||来源端|
|`target_surface`|`VARCHAR(48)`|否||目标端|
|`shared_apis`|`JSON`|否||跨端共享接口|
|`shared_tables`|`JSON`|否||跨端共享表|
|`description`|`MEDIUMTEXT`|否||说明|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## project_accounts

项目托管测试账号

唯一组合 `project_id, alias`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`alias`|`VARCHAR(64)`|否||别名|
|`role`|`VARCHAR(64)`|否||角色|
|`surface_code`|`VARCHAR(48)`|否||被测端编码|
|`description`|`MEDIUMTEXT`|否||说明|
|`auth_override`|`JSON`|是||认证配置覆盖项|
|`attributes`|`JSON`|否||扩展属性|
|`credentials_encrypted`|`JSON`|否||加密凭据|
|`created_at`|`DATETIME(6)`|否||创建时间|

## project_databases

项目只读业务数据库

唯一组合 `project_id, name`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`name`|`VARCHAR(64)`|否||名称|
|`db_type`|`VARCHAR(24)`|否||数据库类型（固定 mysql）|
|`host`|`VARCHAR(256)`|否||主机地址|
|`port`|`INTEGER`|否||端口|
|`database`|`VARCHAR(128)`|否||数据库名（SQLAlchemy 自动反引号转义）|
|`username`|`VARCHAR(128)`|否||用户名|
|`password_encrypted`|`MEDIUMTEXT`|否||加密密码|
|`dsn_encrypted`|`MEDIUMTEXT`|否||兼容加密完整 DSN（及单测 SQLite 注入）|
|`dsn_env`|`VARCHAR(128)`|否||数据库连接串环境变量名|
|`description`|`MEDIUMTEXT`|否||说明|
|`max_rows`|`INTEGER`|否||查询行数上限|

## project_repos

项目关联代码仓库

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`name`|`VARCHAR(128)`|否||名称|
|`repo_type`|`VARCHAR(24)`|否||backend\|frontend\|fullstack\|docs\|other|
|`local_path`|`VARCHAR(512)`|否||本地路径|
|`git_url`|`VARCHAR(512)`|否||远程仓库地址|
|`branch`|`VARCHAR(128)`|否||分支|
|`docs_dir`|`VARCHAR(128)`|否||仓库文档目录|
|`surface_code`|`VARCHAR(48)`|否||被测端编码|
|`description`|`MEDIUMTEXT`|否||说明|
|`created_at`|`DATETIME(6)`|否||创建时间|

## versions

项目版本目录

唯一组合 `project_id, name`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`name`|`VARCHAR(64)`|否||名称|
|`description`|`MEDIUMTEXT`|否||说明|
|`status`|`VARCHAR(24)`|否||active\|released\|archived|
|`is_baseline`|`BOOL`|否||是否为项目只读基线聚合版本|
|`created_at`|`DATETIME(6)`|否||创建时间|

## source_snapshots

子版本源码包

唯一组合 `version_id, name`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`name`|`VARCHAR(64)`|否||名称|
|`filename`|`VARCHAR(255)`|否||文件名|
|`file_count`|`INTEGER`|否||纳入分析的源码文件数|
|`comparison`|`JSON`|否||对比版本、快照标识与增改删数量|
|`created_by`|`VARCHAR(128)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## knowledge_docs

项目知识库文档

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`title`|`VARCHAR(200)`|否||标题|
|`category`|`VARCHAR(48)`|否||分类|
|`content_md`|`LONGTEXT`|否||Markdown 正文|
|`source_file`|`VARCHAR(512)`|否||来源文件|
|`updated_by`|`VARCHAR(64)`|否||修改人|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## requirements

版本需求文档

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`code`|`VARCHAR(48)`|否||业务编码|
|`title`|`VARCHAR(256)`|否||标题|
|`summary`|`MEDIUMTEXT`|否||摘要|
|`acceptance_criteria_md`|`MEDIUMTEXT`|否||验收标准|
|`repo_doc_paths`|`JSON`|否||仓库文档路径|
|`status`|`VARCHAR(24)`|否||draft\|active\|archived|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## requirement_files

需求上传附件

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`requirement_id`|`VARCHAR(36)`|否|→ `requirements.id`|关联版本需求文档|
|`filename`|`VARCHAR(256)`|否||文件名|
|`file_role`|`VARCHAR(32)`|否||prd\|prototype\|design\|other|
|`ext`|`VARCHAR(16)`|否||文件扩展名|
|`content_type`|`VARCHAR(128)`|否||媒体类型|
|`storage_path`|`VARCHAR(512)`|否||存储路径|
|`size_bytes`|`INTEGER`|否||文件字节数|
|`parsed_md`|`LONGTEXT`|否||解析后的 Markdown|
|`parse_status`|`VARCHAR(24)`|否||parsed\|partial\|failed|
|`parse_error`|`MEDIUMTEXT`|否||解析异常|
|`created_at`|`DATETIME(6)`|否||创建时间|

## business_rules

项目业务规则

唯一组合 `project_id, code`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`code`|`VARCHAR(48)`|否||规则编号，如 BR-0001|
|`title`|`VARCHAR(200)`|否||标题|
|`module`|`VARCHAR(128)`|否||业务模块|
|`surface_code`|`VARCHAR(48)`|否||被测端编码|
|`category`|`VARCHAR(48)`|否||分类|
|`content`|`MEDIUMTEXT`|否||正文|
|`trace`|`JSON`|否||执行轨迹|
|`status`|`VARCHAR(24)`|否||active\|disabled|
|`source`|`VARCHAR(24)`|否||manual\|import\|code_scan|
|`version`|`INTEGER`|否||版本号|
|`updated_by`|`VARCHAR(64)`|否||修改人|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## review_checklists

用例评审检查清单

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|是|→ `projects.id`|所属项目|
|`name`|`VARCHAR(128)`|否||名称|
|`description`|`MEDIUMTEXT`|否||说明|
|`prompt_instructions`|`MEDIUMTEXT`|否||提示词补充要求|
|`items`|`JSON`|否||条目列表|
|`is_default`|`BOOL`|否||是否默认|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## test_cases

测试用例

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`code`|`VARCHAR(48)`|否||用例编号，如 TP-PROJ-0001|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`requirement_id`|`VARCHAR(36)`|是|→ `requirements.id`|关联版本需求文档|
|`title`|`VARCHAR(300)`|否||标题|
|`module`|`VARCHAR(128)`|否||业务模块|
|`dimension`|`VARCHAR(32)`|否||测试维度|
|`priority`|`VARCHAR(8)`|否||优先级|
|`kinds`|`JSON`|否||类别集合|
|`surfaces`|`JSON`|否||涉及的端|
|`actor`|`VARCHAR(64)`|否||操作角色|
|`actors`|`JSON`|否||参与角色|
|`preconditions`|`JSON`|否||前置条件|
|`setup_steps`|`JSON`|否||准备步骤|
|`steps`|`JSON`|否||步骤|
|`teardown_steps`|`JSON`|否||清理步骤|
|`expectations`|`JSON`|否||预期检查点|
|`rule_ids`|`JSON`|否||规则标识集合|
|`trace`|`JSON`|否||执行轨迹|
|`rationale`|`MEDIUMTEXT`|否||判断依据|
|`status`|`VARCHAR(24)`|否||当前状态|
|`in_regression`|`BOOL`|否||是否纳入回归|
|`baseline_regression`|`BOOL`|否||是否纳入项目基线核心回归池|
|`regression_kind`|`VARCHAR(16)`|否||回归类型|
|`version`|`INTEGER`|否||版本号|
|`locked_hash`|`VARCHAR(128)`|是||锁定的预期摘要|
|`review_feedback`|`JSON`|是||评审反馈|
|`created_by`|`JSON`|否||创建人|
|`reviewed_by`|`VARCHAR(64)`|是||评审人|
|`reviewed_at`|`DATETIME(6)`|是||评审时间|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## test_reviews

用例评审记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`requirement_id`|`VARCHAR(36)`|是|→ `requirements.id`|关联版本需求文档|
|`checklist_id`|`VARCHAR(36)`|是|→ `review_checklists.id`|关联用例评审检查清单|
|`model`|`VARCHAR(64)`|否||使用的模型|
|`summary`|`MEDIUMTEXT`|否||摘要|
|`items`|`JSON`|否||条目列表|
|`missing_scenarios`|`JSON`|否||缺失的场景|
|`status`|`VARCHAR(24)`|否||当前状态|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## test_scripts

自动化测试脚本

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`test_case_id`|`VARCHAR(36)`|否|→ `test_cases.id`|关联测试用例|
|`test_case_version`|`INTEGER`|否||用例版本号|
|`expected_hash`|`VARCHAR(128)`|否||生成/保存时的用例预期哈希|
|`script_hash`|`VARCHAR(128)`|否||脚本源码 SHA-256|
|`kind`|`VARCHAR(24)`|否||executable\|regression_api|
|`version`|`INTEGER`|否||版本号|
|`filename`|`VARCHAR(200)`|否||文件名|
|`source_code`|`LONGTEXT`|否||脚本源码|
|`assertions`|`JSON`|否||断言集合|
|`verification_status`|`VARCHAR(24)`|否||passed\|product_defect\|unverified|
|`verification_note`|`MEDIUMTEXT`|否||验证说明|
|`change_reason`|`MEDIUMTEXT`|否||变更原因|
|`created_by`|`JSON`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## case_materials

人工测试物料与数据模板的不可变修订

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`test_case_id`|`VARCHAR(36)`|否|→ `test_cases.id`|关联测试用例|
|`filename`|`VARCHAR(160)`|否||文件名|
|`digest`|`VARCHAR(64)`|否||完整文件 SHA-256|
|`size`|`INTEGER`|否||字节数|
|`note`|`VARCHAR(500)`|否||使用说明|
|`content`|`MEDIUMBLOB`|否||文件原文，按需读取|
|`created_by`|`VARCHAR(128)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`retired_at`|`DATETIME(6)`|是||替换或移除时间|

## callback_tickets

外部事件回调及单次消费记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`test_case_id`|`VARCHAR(36)`|否|→ `test_cases.id`|关联测试用例|
|`task_id`|`VARCHAR(128)`|否||发起会话标识|
|`execution_id`|`VARCHAR(64)`|否||独立 pytest 运行标识|
|`status`|`VARCHAR(24)`|否||waiting/received/consumed/expired/closed|
|`digest`|`VARCHAR(64)`|否||去重用回调正文摘要|
|`payload`|`MEDIUMTEXT`|否||加密事件正文，消费后擦除|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`expires_at`|`DATETIME(6)`|否||最晚接收时间|
|`received_at`|`DATETIME(6)`|是||首次有效回调时间|

## agent_tasks

后台 AI 任务记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|是|→ `versions.id`|项目版本标识|
|`workflow`|`VARCHAR(32)`|否||工作流|
|`status`|`VARCHAR(24)`|否||queued\|running\|completed\|failed\|cancelled|
|`model`|`VARCHAR(64)`|否||使用的模型|
|`execution_mode`|`VARCHAR(24)`|否||docker\|kubernetes|
|`container_ref`|`VARCHAR(128)`|否||执行容器或任务引用|
|`payload`|`JSON`|否||任务输入参数|
|`result`|`JSON`|否||任务产出|
|`events`|`JSON`|否||任务事件序列|
|`error`|`MEDIUMTEXT`|否||错误|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`started_at`|`DATETIME(6)`|否||开始时间|
|`finished_at`|`DATETIME(6)`|是||结束时间|

## exploration_sessions

AI 自主探索会话

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`requirement_id`|`VARCHAR(36)`|是|→ `requirements.id`|关联版本需求文档|
|`title`|`VARCHAR(200)`|否||标题|
|`charter`|`MEDIUMTEXT`|否||探索目标|
|`persona`|`VARCHAR(48)`|否||探索视角|
|`surface_code`|`VARCHAR(48)`|否||被测端编码|
|`actor`|`VARCHAR(64)`|否||操作角色|
|`start_path`|`VARCHAR(256)`|否||起始路径|
|`max_steps`|`INTEGER`|否||探索步数上限|
|`allow_destructive`|`BOOL`|否||是否允许破坏性操作|
|`status`|`VARCHAR(24)`|否||running\|completed\|failed|
|`model`|`VARCHAR(64)`|否||使用的模型|
|`task_id`|`VARCHAR(36)`|否||任务标识|
|`steps_executed`|`INTEGER`|否||已执行步数|
|`pages_visited`|`JSON`|否||访问过的页面|
|`step_logs`|`JSON`|否||逐步操作与观测记录|
|`defect_ids`|`JSON`|否||缺陷编号集合|
|`test_case_ids`|`JSON`|否||用例标识集合|
|`artifacts_meta`|`JSON`|是||录屏与 Trace 产物元数据|
|`summary`|`MEDIUMTEXT`|否||摘要|
|`error`|`MEDIUMTEXT`|否||错误|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`started_at`|`DATETIME(6)`|否||开始时间|
|`finished_at`|`DATETIME(6)`|是||结束时间|

## run_manifests

不可变必测清单

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`scope_type`|`VARCHAR(24)`|否||version\|requirement\|regression\|baseline_regression\|custom|
|`scope_level`|`VARCHAR(16)`|否||full\|partial|
|`build_id`|`VARCHAR(128)`|否||被测构建号|
|`environment`|`VARCHAR(64)`|否||被测环境|
|`requirement_ids`|`JSON`|否||需求标识集合|
|`include_regression`|`BOOL`|否||是否包含回归|
|`status`|`VARCHAR(24)`|否||frozen\|running\|completed\|blocked\|failed|
|`summary`|`JSON`|否||摘要|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## run_manifest_items

必测清单条目

唯一组合 `manifest_id, test_case_id, param_key`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`manifest_id`|`VARCHAR(36)`|否|→ `run_manifests.id`|关联不可变必测清单|
|`test_case_id`|`VARCHAR(36)`|否|→ `test_cases.id`|关联测试用例|
|`requirement_id`|`VARCHAR(36)`|是|→ `requirements.id`|关联版本需求文档|
|`requirement_updated_at`|`DATETIME(6)`|是||需求更新时间|
|`test_case_code`|`VARCHAR(48)`|否||用例编码|
|`priority`|`VARCHAR(8)`|否||优先级|
|`case_status`|`VARCHAR(24)`|否||用例状态|
|`test_case_version`|`INTEGER`|否||用例版本号|
|`expected_hash`|`VARCHAR(128)`|否||预期摘要|
|`script_version`|`INTEGER`|是||脚本版本号|
|`script_hash`|`VARCHAR(128)`|否||脚本内容摘要|
|`script_status`|`VARCHAR(24)`|否||ready\|product_defect\|unverified\|missing\|stale|
|`param_key`|`VARCHAR(128)`|否||参数组合标识|
|`origin`|`VARCHAR(24)`|否||scope\|regression\|supplemented|
|`is_mandatory`|`BOOL`|否||是否必测|
|`execution_status`|`VARCHAR(24)`|否||planned\|ready\|passed\|failed\|error\|skipped\|blocked\|stale\|unverified|
|`reason_code`|`VARCHAR(64)`|否||原因码|
|`reason_detail`|`MEDIUMTEXT`|否||具体原因|
|`created_at`|`DATETIME(6)`|否||创建时间|

## test_runs

测试执行批次

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`manifest_id`|`VARCHAR(36)`|是|→ `run_manifests.id`|关联不可变必测清单|
|`build_id`|`VARCHAR(128)`|否||被测构建号|
|`environment`|`VARCHAR(64)`|否||被测环境|
|`kind`|`VARCHAR(24)`|否||requirement\|regression\|repro\|trial|
|`scope`|`JSON`|否||适用范围|
|`status`|`VARCHAR(24)`|否||queued\|running\|completed\|failed|
|`model`|`VARCHAR(64)`|否||使用的模型|
|`summary`|`JSON`|否||摘要|
|`artifacts_meta`|`JSON`|是||录屏与 Trace 产物元数据|
|`triggered_by`|`VARCHAR(64)`|否||触发人|
|`started_at`|`DATETIME(6)`|否||开始时间|
|`finished_at`|`DATETIME(6)`|是||结束时间|

## test_results

测试用例执行结果

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`run_id`|`VARCHAR(36)`|否|→ `test_runs.id`|关联测试执行批次|
|`manifest_item_id`|`VARCHAR(36)`|是|→ `run_manifest_items.id`|关联必测清单条目|
|`test_case_id`|`VARCHAR(36)`|是|→ `test_cases.id`|关联测试用例|
|`test_case_code`|`VARCHAR(48)`|否||用例编码|
|`test_case_version`|`INTEGER`|是||执行时的用例版本号|
|`locked_hash`|`VARCHAR(128)`|否||执行时的预期哈希|
|`script_version`|`INTEGER`|否||脚本版本号|
|`script_hash`|`VARCHAR(128)`|否||执行时的脚本 SHA-256|
|`param_key`|`VARCHAR(128)`|否||参数组合唯一键|
|`is_valid_for_gate`|`BOOL`|否||是否可计入发布门禁（需命中必测断言且非试跑）|
|`outcome`|`VARCHAR(16)`|否||passed\|failed\|error\|skipped|
|`duration_s`|`FLOAT`|否||用时（秒）|
|`expectation_results`|`JSON`|否||检查点执行明细|
|`cleanup_results`|`JSON`|否||测试数据清理结果|
|`evidence`|`JSON`|否||执行证据|
|`error_message`|`MEDIUMTEXT`|否||错误信息|
|`diagnosis_category`|`VARCHAR(32)`|否||失败归因分类|
|`diagnosis_reasoning`|`MEDIUMTEXT`|否||归因依据|
|`healed_script_version`|`INTEGER`|是||修复后的脚本版本|
|`created_at`|`DATETIME(6)`|否||创建时间|

## defects

缺陷记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`code`|`VARCHAR(48)`|否||缺陷编号，如 DEF-0001|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`requirement_id`|`VARCHAR(36)`|是|→ `requirements.id`|关联版本需求文档|
|`test_case_id`|`VARCHAR(36)`|是|→ `test_cases.id`|关联测试用例|
|`source_run_id`|`VARCHAR(36)`|是|→ `test_runs.id`|关联测试执行批次|
|`title`|`VARCHAR(300)`|否||标题|
|`severity`|`VARCHAR(24)`|否||critical\|major\|minor\|trivial|
|`defect_type`|`VARCHAR(64)`|否||缺陷类别|
|`status`|`VARCHAR(24)`|否||pending_confirm\|open\|closed\|rejected_fp|
|`steps`|`JSON`|否||步骤|
|`expected`|`MEDIUMTEXT`|否||预期结果|
|`actual`|`MEDIUMTEXT`|否||实际结果|
|`root_cause`|`MEDIUMTEXT`|否||根因|
|`evidence`|`JSON`|否||执行证据|
|`repro_count`|`INTEGER`|否||成功复现次数|
|`repro_total`|`INTEGER`|否||尝试复现次数|
|`fingerprint`|`VARCHAR(128)`|否||归一化故障指纹|
|`build_id`|`VARCHAR(128)`|否||发现缺陷的构建标识|
|`fix_build_id`|`VARCHAR(128)`|否||待复测或已修复的构建标识|
|`verified_build_id`|`VARCHAR(128)`|否||最近一次复测通过的构建标识|
|`verification_status`|`VARCHAR(24)`|否||复测状态：''\|pending_retest\|verified\|reopened\|blocked\|exception_closed|
|`close_reason`|`MEDIUMTEXT`|是||未复测手动例外关闭原因|
|`reopen_count`|`INTEGER`|否||修复复测失败重开次数|
|`related_defect_ids`|`JSON`|是||弱匹配可能相关缺陷 ID 列表|
|`source_kind`|`VARCHAR(24)`|否||来源类别|
|`created_by`|`JSON`|否||创建人|
|`confirmed_by`|`VARCHAR(64)`|是||确认人|
|`closed_by`|`VARCHAR(64)`|是||关闭人|
|`review_note`|`MEDIUMTEXT`|否||评审备注|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## defect_case_links

缺陷与用例关联

唯一组合 `defect_id, test_case_id`

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`defect_id`|`VARCHAR(36)`|否|→ `defects.id`|关联缺陷记录|
|`test_case_id`|`VARCHAR(36)`|否|→ `test_cases.id`|关联测试用例|
|`relation`|`VARCHAR(24)`|否||primary\|linked\|split|
|`created_at`|`DATETIME(6)`|否||创建时间|

## defect_observations

缺陷观察与复现记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`defect_id`|`VARCHAR(36)`|否|→ `defects.id`|关联缺陷记录|
|`attempt_id`|`VARCHAR(128)`|否||唯一尝试标识|
|`test_case_id`|`VARCHAR(36)`|是|→ `test_cases.id`|关联测试用例|
|`run_id`|`VARCHAR(36)`|是|→ `test_runs.id`|关联测试执行批次|
|`build_id`|`VARCHAR(128)`|否||被测构建号|
|`surface`|`VARCHAR(48)`|否||被测端|
|`source_kind`|`VARCHAR(24)`|否||来源类别|
|`outcome`|`VARCHAR(24)`|否||failed\|passed\|error\|timeout\|skipped\|different_assertion|
|`assertion_id`|`VARCHAR(64)`|否||断言标识|
|`diff_type`|`VARCHAR(64)`|否||差异类型|
|`fingerprint`|`VARCHAR(128)`|否||去重指纹|
|`is_independent_repro`|`BOOL`|否||是否独立复现|
|`is_verified`|`BOOL`|否||是否已验证|
|`matched_primary`|`BOOL`|否||是否匹配原始问题|
|`title`|`VARCHAR(300)`|否||标题|
|`defect_type`|`VARCHAR(64)`|否||缺陷类别|
|`steps`|`JSON`|否||步骤|
|`expected`|`MEDIUMTEXT`|否||预期结果|
|`actual`|`MEDIUMTEXT`|否||实际结果|
|`root_cause`|`MEDIUMTEXT`|否||根因|
|`evidence`|`JSON`|否||执行证据|
|`merged_from_defect_id`|`VARCHAR(36)`|是||合并来源缺陷|
|`created_by`|`JSON`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## defect_verifications

缺陷修复验证记录

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`defect_id`|`VARCHAR(36)`|否|→ `defects.id`|关联缺陷记录|
|`project_id`|`VARCHAR(64)`|否||所属项目|
|`version_id`|`VARCHAR(36)`|否||项目版本标识|
|`run_id`|`VARCHAR(36)`|是|→ `test_runs.id`|关联测试执行批次|
|`manifest_id`|`VARCHAR(36)`|是|→ `run_manifests.id`|关联不可变必测清单|
|`fix_build_id`|`VARCHAR(128)`|否||修复构建号|
|`baseline_build_id`|`VARCHAR(128)`|否||基线构建号|
|`environment`|`VARCHAR(64)`|否||被测环境|
|`status`|`VARCHAR(24)`|否||running\|passed\|failed\|blocked|
|`original_assertion_id`|`VARCHAR(64)`|否||原始断言标识|
|`retest_case_ids`|`JSON`|是||复测用例标识集合|
|`regression_case_ids`|`JSON`|是||回归用例标识集合|
|`summary`|`MEDIUMTEXT`|否||摘要|
|`evidence`|`JSON`|是||执行证据|
|`triggered_by`|`VARCHAR(64)`|否||触发人|
|`created_at`|`DATETIME(6)`|否||创建时间|
|`finished_at`|`DATETIME(6)`|是||结束时间|

## defect_patterns

缺陷避坑模式库

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`title`|`VARCHAR(200)`|否||标题|
|`defect_type`|`VARCHAR(64)`|否||缺陷类别|
|`severity`|`VARCHAR(24)`|否||严重程度|
|`symptom`|`MEDIUMTEXT`|否||问题现象|
|`root_cause_pattern`|`MEDIUMTEXT`|否||根因模式|
|`prevention_rule`|`MEDIUMTEXT`|否||预防复发的规则|
|`occurrence_count`|`INTEGER`|否||出现次数|
|`linked_defect_ids`|`JSON`|否||关联缺陷编号|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## release_decisions

版本发布门禁决策

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`manifest_id`|`VARCHAR(36)`|是|→ `run_manifests.id`|关联不可变必测清单|
|`scope_level`|`VARCHAR(16)`|否||full\|partial|
|`decision`|`VARCHAR(16)`|否||ALLOW\|WARN\|BLOCK\|UNASSESSED|
|`quality_score`|`FLOAT`|是||质量分数|
|`checklist`|`JSON`|否||检查项|
|`blocking_defect_ids`|`JSON`|否||阻断发布的缺陷编号|
|`summary`|`MEDIUMTEXT`|否||摘要|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

## report_templates

测试报告模板

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|是|→ `projects.id`|所属项目|
|`name`|`VARCHAR(128)`|否||名称|
|`description`|`MEDIUMTEXT`|否||说明|
|`template_md`|`LONGTEXT`|否||报告模板正文|
|`is_default`|`BOOL`|否||是否默认|
|`updated_at`|`DATETIME(6)`|否||最后更新时间|

## test_reports

版本测试报告

|字段|MySQL 类型|允许空值|键|含义|
|---|---|---|---|---|
|`id`|`VARCHAR(36)`|否|PK|记录标识|
|`project_id`|`VARCHAR(64)`|否|→ `projects.id`|所属项目|
|`version_id`|`VARCHAR(36)`|否|→ `versions.id`|项目版本标识|
|`template_id`|`VARCHAR(36)`|是|→ `report_templates.id`|关联测试报告模板|
|`title`|`VARCHAR(256)`|否||标题|
|`content_md`|`LONGTEXT`|否||Markdown 正文|
|`content_html`|`LONGTEXT`|否||HTML 正文|
|`stats`|`JSON`|否||统计信息|
|`created_by`|`VARCHAR(64)`|否||创建人|
|`created_at`|`DATETIME(6)`|否||创建时间|

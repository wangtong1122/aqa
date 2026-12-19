"""从 ORM 生成中文数据字典。新增未注释字段时，优先在模型中补 comment。"""

from pathlib import Path

from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import mysql

from aqa.db.tables import Base

OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "database.md"
GROUPS = {
    "如何调度与恢复": "task_outbox task_attempts task_events task_schedules resource_quotas",
    "如何评测与协作": "audit_events notifications model_configs ai_usage_records ai_evaluations skill_revisions defect_followups release_approvals",
    "谁能访问哪个项目": "users projects project_members",
    "测哪套系统，使用什么资料": (
        "app_surfaces surface_contracts project_accounts project_databases project_repos "
        "versions source_snapshots knowledge_docs requirements requirement_files"
    ),
    "根据什么判断对错": "business_rules review_checklists test_cases test_reviews test_scripts case_materials callback_tickets",
    "做过什么，证据在哪里": (
        "agent_tasks exploration_sessions run_manifests run_manifest_items test_runs test_results"
    ),
    "怎样确认和复测缺陷": (
        "defects defect_case_links defect_observations defect_verifications defect_patterns"
    ),
    "怎样决定能否发布": "release_decisions report_templates test_reports",
}

# 旧表无 comment 的同名列共用释义。外键优先展示目标表，避免手工维护两份关系。
GLOSSARY = """
duration_ms 执行耗时（毫秒）
replaced_by 替换该版本的账号
last_task 上次发起的任务 ID
cost_usd SDK 估算费用（美元），无报价时为空
action 操作名称
worker 领取任务的实例
ready_at 下次领取或检查租约的时间
message 通知内容
heartbeat 最近心跳时间
failures 旧版投递失败次数，保留用于兼容历史记录
generation 领取轮次，旧租约不得再次启动任务
approved 负责人是否通过签核
next_run 下次触发时间
author 记录作者
assignee 跟进人
versions 提示词与已挂载技能指纹
skills 替换前的项目技能列表
capacity 并发上限
cron 上海时区五段调度表达式
tokens 会话消耗的 Token
comment 处理意见
target 目标对象标识
state 队列状态（pending、leased、done）
reviewer 签核账号
note 最近处理说明
enabled 是否启用
recipient 接收账号
seen 是否已读
acceptance_criteria_md 验收标准
actor 操作角色
actors 参与角色
actual 实际结果
alias 别名
allow_destructive 是否允许破坏性操作
assertion_id 断言标识
assertions 断言集合
attributes 扩展属性
auth_override 认证配置覆盖项
base_url 系统入口地址
baseline_build_id 基线构建号
blocking_defect_ids 阻断发布的缺陷编号
branch 分支
build_id 被测构建号
case_status 用例状态
category 分类
change_reason 变更原因
charter 探索目标
checklist 检查项
cleanup_results 测试数据清理结果
closed_by 关闭人
code 业务编码
comparison 对比版本、快照标识与增改删数量
confirmed_by 确认人
container_ref 执行容器或任务引用
content 正文
content_html HTML 正文
content_md Markdown 正文
content_type 媒体类型
created_at 创建时间
created_by 创建人
credentials_encrypted 加密凭据
default_auth 默认认证配置
defect_ids 缺陷编号集合
defect_type 缺陷类别
description 说明
diagnosis_category 失败归因分类
diagnosis_reasoning 归因依据
diff_type 差异类型
dimension 测试维度
docs_dir 仓库文档目录
dsn_env 数据库连接串环境变量名
duration_s 用时（秒）
environment 被测环境
error 错误
error_message 错误信息
events 任务事件序列
evidence 执行证据
expectation_results 检查点执行明细
expectations 预期检查点
expected 预期结果
expected_hash 预期摘要
ext 文件扩展名
file_count 纳入分析的源码文件数
filename 文件名
fingerprint 去重指纹
finished_at 结束时间
fix_build_id 修复构建号
git_url 远程仓库地址
healed_script_version 修复后的脚本版本
host 主机地址
id 记录标识
in_regression 是否纳入回归
include_regression 是否包含回归
is_default 是否默认
is_independent_repro 是否独立复现
is_mandatory 是否必测
is_verified 是否已验证
items 条目列表
kinds 类别集合
linked_defect_ids 关联缺陷编号
local_path 本地路径
locked_hash 锁定的预期摘要
matched_primary 是否匹配原始问题
max_rows 查询行数上限
max_steps 探索步数上限
merged_from_defect_id 合并来源缺陷
missing_scenarios 缺失的场景
model 使用的模型
module 业务模块
name 名称
occurrence_count 出现次数
original_assertion_id 原始断言标识
pages_visited 访问过的页面
param_key 参数组合标识
parse_error 解析异常
parsed_md 解析后的 Markdown
password_encrypted 加密密码
payload 任务输入参数
persona 探索视角
port 端口
preconditions 前置条件
prevention_rule 预防复发的规则
priority 优先级
project_id 所属项目
prompt_instructions 提示词补充要求
quality_score 质量分数
rationale 判断依据
reason_code 原因码
reason_detail 具体原因
regression_case_ids 回归用例标识集合
regression_kind 回归类型
repo_branch 代码分支
repo_doc_paths 仓库文档路径
repo_git_url 仓库远程地址
repo_name 仓库名称
repo_path 仓库路径
repro_count 成功复现次数
repro_total 尝试复现次数
requirement_ids 需求标识集合
requirement_updated_at 需求更新时间
result 任务产出
retest_case_ids 复测用例标识集合
review_feedback 评审反馈
review_note 评审备注
reviewed_at 评审时间
reviewed_by 评审人
role 角色
root_cause 根因
root_cause_pattern 根因模式
rule_ids 规则标识集合
scope 适用范围
script_hash 脚本内容摘要
script_version 脚本版本号
setup_steps 准备步骤
severity 严重程度
shared_apis 跨端共享接口
shared_tables 跨端共享表
size_bytes 文件字节数
source_code 脚本源码
source_file 来源文件
source_kind 来源类别
source_surface 来源端
start_path 起始路径
started_at 开始时间
stats 统计信息
status 当前状态
step_logs 逐步操作与观测记录
steps 步骤
steps_executed 已执行步数
storage_path 存储路径
summary 摘要
surface 被测端
surface_code 被测端编码
surfaces 涉及的端
symptom 问题现象
target_surface 目标端
task_id 任务标识
teardown_steps 清理步骤
template_md 报告模板正文
test_case_code 用例编码
test_case_ids 用例标识集合
test_case_version 用例版本号
title 标题
trace 执行轨迹
triggered_by 触发人
updated_at 最后更新时间
updated_by 修改人
username 用户名
verification_note 验证说明
version 版本号
version_id 项目版本标识
workflow 工作流
"""
LABELS = dict(line.split(" ", 1) for line in GLOSSARY.strip().splitlines())


def render() -> str:
    tables = Base.metadata.tables
    names = [name for group in GROUPS.values() for name in group.split()]
    # 集合比较检查遗漏和多余项，长度比较还能发现同一张表被分到多个组的情况。
    if set(names) != set(tables) or len(names) != len(tables):
        raise ValueError("请将新增表加入业务分组，并检查是否有重复或已经移除的表")
    lines = [
        "# AQA 数据库字典",
        "",
        (
            f"MySQL 共 {len(tables)} 张业务表、{sum(len(t.columns) for t in tables.values())} 个字段。"
            "另有迁移表 `alembic_version`，主键 `version_num VARCHAR(32)` 记录当前修订。"
        ),
        "",
        (
            "索引按业务问题组织。字段类型和可空性以 ORM 声明为准，唯一组合只列主键之外的约束。"
            "JSON 中的业务标识可能没有数据库外键。建库以 Alembic 导出的 SQL 为准。"
        ),
        "",
        (
            "执行 `uv run --locked python scripts/export_schema.py` 更新本文。"
            "关联示例见[半天上手指南](half-day-guide.md)。"
        ),
        "",
        "|业务问题|表|用途|字段数|",
        "|---|---|---|---:|",
    ]
    for group, members in GROUPS.items():
        for name in members.split():
            table = tables[name]
            lines.append(f"|{group}|[{name}](#{name})|{table.comment}|{len(table.columns)}|")

    dialect = mysql.dialect()
    for name in names:
        table = tables[name]
        lines.extend(["", f"## {name}", "", table.comment, ""])
        unique = sorted(
            ", ".join(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)
        )
        for keys in unique:
            lines.extend([f"唯一组合 `{keys}`", ""])
        lines.extend(["|字段|MySQL 类型|允许空值|键|含义|", "|---|---|---|---|---|"])
        for column in table.columns:
            keys = ["PK"] if column.primary_key else []
            meaning = column.comment or LABELS.get(column.name)
            for fk in column.foreign_keys:
                keys.append(f"→ `{fk.target_fullname}`")
                meaning = meaning or f"关联{fk.column.table.comment}"
            if not meaning:
                raise ValueError(f"请补充 {column} 的中文说明")
            label = meaning.replace("|", r"\|").replace("\n", " ")
            dtype = column.type.compile(dialect=dialect)
            nullable = "是" if column.nullable else "否"
            lines.append(f"|`{column.name}`|`{dtype}`|{nullable}|{' '.join(keys)}|{label}|")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")

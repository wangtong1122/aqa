"""从 ORM 字段注释生成中文数据字典。"""

from pathlib import Path

from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import mysql

from aqa.db.tables import Base

OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "database.md"
GROUPS = {
    "如何调度与恢复": "task_outbox task_attempts task_events task_schedules resource_quotas",
    "如何评测与协作": "audit_events notifications model_configs model_requests ai_usage_records ai_evaluations skill_revisions defect_followups release_approvals",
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
            meaning = (column.comment or "").strip()
            for fk in column.foreign_keys:
                keys.append(f"→ `{fk.target_fullname}`")
            if not meaning:
                raise ValueError(f"请补充 {column} 的中文说明")
            label = meaning.replace("|", r"\|").replace("\n", " ")
            dtype = column.type.compile(dialect=dialect)
            nullable = "是" if column.nullable else "否"
            lines.append(f"|`{column.name}`|`{dtype}`|{nullable}|{' '.join(keys)}|{label}|")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")

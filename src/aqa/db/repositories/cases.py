"""自动测试各阶段共享的用例范围查询。"""

from collections.abc import Collection

from sqlalchemy import select

from aqa.db.tables import TestCaseRow


def version_cases(project_id: str, version_id: str, case_ids: Collection[str] | None = None):
    """None 表示整个版本。空集合代表没有匹配项，不能扩大到全版本。"""
    stmt = select(TestCaseRow).where(
        TestCaseRow.project_id == project_id,
        TestCaseRow.version_id == version_id,
    )
    if case_ids is not None:
        stmt = stmt.where(TestCaseRow.id.in_(case_ids))
    return stmt


def approved_cases(project_id: str, version_id: str, case_ids: Collection[str] | None = None):
    return version_cases(project_id, version_id, case_ids).where(TestCaseRow.status == "approved")


def review_candidates(project_id: str, version_id: str, case_ids: Collection[str] | None = None):
    return version_cases(project_id, version_id, case_ids).where(
        TestCaseRow.status.in_(("in_review", "draft", "rule_changed"))
    )

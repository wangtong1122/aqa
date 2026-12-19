"""用例和缺陷的列表读模型。调用者先限定项目、版本和分页，再批量读取关联数据。"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from aqa.db.tables import (
    DefectCaseLinkRow,
    DefectObservationRow,
    DefectRow,
    TestCaseRow,
    TestScriptRow,
)


def scoped_rows(model, project_id: str, scope: list[str] | None):
    stmt = select(model).where(model.project_id == project_id)
    # None 表示项目内跨版本查询；空列表表示没有匹配版本，不能用真假值合并两种情况。
    if scope is not None:
        stmt = stmt.where(model.version_id.in_(scope))
    return stmt


def _batches(ids: Iterable[str]):
    # 兼容旧版全量列表，避免单条 IN 的绑定参数超过数据库上限。
    keys = list(dict.fromkeys(ids))
    for start in range(0, len(keys), 900):
        yield keys[start : start + 900]


CASE_COLUMNS = (
    TestCaseRow.code,
    TestCaseRow.title,
    TestCaseRow.project_id,
    TestCaseRow.version_id,
    TestCaseRow.requirement_id,
    TestCaseRow.module,
    TestCaseRow.dimension,
    TestCaseRow.priority,
    TestCaseRow.status,
    TestCaseRow.in_regression,
    TestCaseRow.baseline_regression,
    TestCaseRow.regression_kind,
    TestCaseRow.trace,
    TestCaseRow.version,
)
DEFECT_COLUMNS = (
    DefectRow.code,
    DefectRow.project_id,
    DefectRow.version_id,
    DefectRow.test_case_id,
    DefectRow.title,
    DefectRow.severity,
    DefectRow.status,
    DefectRow.defect_type,
    DefectRow.root_cause,
    DefectRow.verification_status,
    DefectRow.updated_at,
)


def latest_scripts(
    db: Session, case_ids: Iterable[str], *, summary: bool = False
) -> dict[str, TestScriptRow]:
    """每条用例只读取最新一版脚本。排名子查询不携带历史源码。"""
    scripts = {}
    for ids in _batches(case_ids):
        ranked = (
            select(
                TestScriptRow.id,
                func.row_number()
                .over(
                    partition_by=TestScriptRow.test_case_id,
                    order_by=(
                        TestScriptRow.version.desc(),
                        TestScriptRow.created_at.desc(),
                        TestScriptRow.id.desc(),
                    ),
                )
                .label("rn"),
            )
            .where(TestScriptRow.test_case_id.in_(ids))
            .subquery()
        )
        stmt = select(TestScriptRow).join(ranked, ranked.c.id == TestScriptRow.id).where(ranked.c.rn == 1)
        if summary:
            stmt = stmt.options(
                load_only(
                    TestScriptRow.test_case_id,
                    TestScriptRow.version,
                    TestScriptRow.verification_status,
                    TestScriptRow.verification_note,
                    raiseload=True,
                )
            )
        scripts.update((row.test_case_id, row) for row in db.scalars(stmt))
    return scripts


@dataclass
class DefectRelations:
    cases: dict[str, tuple[str, str]] = field(default_factory=dict)
    links: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    counts: dict[str, int] = field(default_factory=dict)
    related: dict[str, dict] = field(default_factory=dict)


def defect_relations(db: Session, rows: Sequence[DefectRow], *, summary: bool = False) -> DefectRelations:
    result = DefectRelations()
    if not rows:
        return result
    project_id = rows[0].project_id
    for ids in _batches(d.test_case_id for d in rows if d.test_case_id):
        cases = select(TestCaseRow.id, TestCaseRow.code, TestCaseRow.title).where(
            TestCaseRow.project_id == project_id, TestCaseRow.id.in_(ids)
        )
        result.cases.update((cid, (code, title)) for cid, code, title in db.execute(cases))
    # 摘要只需主用例信息，完整响应还要批量加载关联用例、观察次数和相关缺陷。
    if summary:
        return result

    for ids in _batches(d.id for d in rows):
        links = (
            select(DefectCaseLinkRow.defect_id, DefectCaseLinkRow.test_case_id)
            .where(DefectCaseLinkRow.defect_id.in_(ids))
            .order_by(DefectCaseLinkRow.created_at, DefectCaseLinkRow.id)
        )
        for did, cid in db.execute(links):
            result.links[did].append(cid)
        counts = (
            select(DefectObservationRow.defect_id, func.count())
            .where(DefectObservationRow.defect_id.in_(ids))
            .group_by(DefectObservationRow.defect_id)
        )
        result.counts.update(db.execute(counts).all())

    for ids in _batches(str(rid) for d in rows for rid in d.related_defect_ids or [] if rid):
        related = select(
            DefectRow.id,
            DefectRow.code,
            DefectRow.title,
            DefectRow.status,
            DefectRow.severity,
        ).where(DefectRow.project_id == project_id, DefectRow.id.in_(ids))
        result.related.update((row["id"], dict(row)) for row in db.execute(related).mappings())
    return result

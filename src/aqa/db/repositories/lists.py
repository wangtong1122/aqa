"""用例和缺陷的列表读模型。调用者先限定项目、版本和分页，再批量读取关联数据。"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, load_only

from aqa.db.tables import (
    DefectCaseLinkRow,
    DefectObservationRow,
    DefectRow,
    DefectVerificationRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    TestScriptRow,
    VersionRow,
)


def scoped_rows(model, project_id: str, scope: list[str] | None):
    stmt = select(model).where(model.project_id == project_id)
    # None 表示项目内跨版本查询；空列表表示没有匹配版本，不能用真假值合并两种情况。
    if scope is not None:
        stmt = stmt.where(model.version_id.in_(scope))
    return stmt


def _batches(ids: Iterable[str], size: int = 900):
    # 兼容旧版全量列表，避免单条 IN 的绑定参数超过数据库上限。
    keys = list(dict.fromkeys(ids))
    for start in range(0, len(keys), size):
        yield keys[start : start + size]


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
    DefectRow.source_kind,
    DefectRow.created_at,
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
                    TestScriptRow.created_at,
                    TestScriptRow.verification_status,
                    TestScriptRow.verification_note,
                    raiseload=True,
                )
            )
        scripts.update((row.test_case_id, row) for row in db.scalars(stmt))
    return scripts


def case_results(project_id: str, scope: list[str] | None):
    """列表与执行历史共用范围。调用方先校验用例归属，再按用例 ID 筛选。"""
    stmt = (
        select(TestResultRow)
        .join(TestRunRow, TestResultRow.run_id == TestRunRow.id)
        .where(TestRunRow.project_id == project_id)
    )
    if scope is not None:
        # 核心回归的批次挂在基线，结果仍属于参与回归的子版本用例。
        baseline = select(VersionRow.id).where(VersionRow.project_id == project_id, VersionRow.is_baseline.is_(True))
        stmt = stmt.where(
            TestRunRow.version_id.in_(scope)
            | ((TestRunRow.kind == "regression") & TestRunRow.version_id.in_(baseline))
        )
    return stmt


def result_contexts(db: Session, project_id: str, results: Sequence[tuple]) -> dict[str, dict]:
    """按执行记录还原复现目标、修复验证结论和缺陷证据，不使用用例历史关联数量推断。"""
    contexts = {r.id: {"purpose": kind} for r, kind in results}
    targets = {}
    for ids in _batches(r.run_id for r, kind in results if kind == "repro"):
        run, verification = TestRunRow, DefectVerificationRow
        stmt = (
            select(
                run.id, run.scope["source"].as_string().label("source"),
                run.scope["defect_id"].as_string().label("target"),
                run.scope["defect_code"].as_string().label("code"),
                run.scope["regression_case_ids"].label("regression_ids"),
                verification.status, verification.retest_case_ids, verification.regression_case_ids,
            )
            .outerjoin(verification, (verification.run_id == run.id) & (verification.project_id == project_id))
            .where(run.id.in_(ids), run.project_id == project_id)
        )
        for row in db.execute(stmt):
            targets[row.id] = row

    # 只看本次用例的主执行。后台诊断的额外重跑不能替代当前参数的结果。
    observations = defaultdict(list)
    obs = DefectObservationRow
    for ids in _batches(r.run_id for r, _ in results if r.outcome == "failed"):
        stmt = (
            select(obs.run_id, obs.test_case_id, obs.attempt_id, obs.defect_id, obs.matched_primary,
                   DefectRow.code, DefectRow.status)
            .join(DefectRow, obs.defect_id == DefectRow.id)
            .where(DefectRow.project_id == project_id, obs.run_id.in_(ids), obs.outcome == "failed",
                   obs.is_verified.is_(True), obs.is_independent_repro.is_(False),
                   obs.source_kind.in_(("executable", "regression", "repro")))
            .order_by(obs.created_at, obs.id)
        )
        for row in db.execute(stmt):
            param = row.attempt_id.partition(":pk:")[2].partition(":att:")[0] or "default"
            observations[row.run_id, row.test_case_id, param].append(row)

    for result, kind in results:
        context = contexts[result.id]
        target = targets.get(result.run_id)
        if target and (target.source == "fix_verify" or target.status):
            # 相邻回归用例有自己的结果，不能套用整个修复验证任务的结论。
            if result.test_case_id in (target.regression_case_ids or target.regression_ids or []):
                context["purpose"] = "regression"
            else:
                context.update(purpose="fix_verify", target_code=target.code)
                if result.test_case_id in (target.retest_case_ids or []):
                    context["verification_status"] = target.status
                continue
        elif target:
            context["target_code"] = target.code
        if result.outcome != "failed" or not result.test_case_id:
            continue
        for record in observations.get((result.run_id, result.test_case_id, result.param_key or "default"), []):
            if context["purpose"] == "repro" and (
                not target or not target.target or record.defect_id != target.target or not record.matched_primary
            ):
                continue
            context.update(defect_code=record.code, defect_status=record.status)
            break
    return contexts


def latest_case_runs(
    db: Session, project_id: str, scope: list[str] | None, case_ids: Iterable[str]
) -> dict[str, dict]:
    """每个用例只取最近一次执行摘要，不读取断言、日志或录像。"""
    latest = {}
    # 同次执行可能有多组参数，优先展示异常、失败，避免被另一组的通过覆盖。
    priority = case({"error": 3, "failed": 2, "passed": 1}, value=TestResultRow.outcome, else_=0)
    rank = func.row_number().over(
        partition_by=TestResultRow.test_case_id,
        order_by=(TestRunRow.started_at.desc(), TestRunRow.id.desc(), priority.desc(), TestResultRow.id.desc()),
    )
    for ids in _batches(case_ids):
        ranked = (
            case_results(project_id, scope)
            .where(TestResultRow.test_case_id.in_(ids))
            .with_only_columns(
                TestResultRow.id, TestResultRow.test_case_id, TestResultRow.run_id, TestResultRow.param_key,
                TestRunRow.kind, TestRunRow.started_at, TestResultRow.outcome, TestResultRow.diagnosis_category,
                TestResultRow.is_valid_for_gate, TestResultRow.healed_script_version,
                TestResultRow.script_version, rank.label("rn"),
            )
            .subquery()
        )
        rows = db.execute(select(ranked).where(ranked.c.rn == 1)).all()
        contexts = result_contexts(db, project_id, [(row, row.kind) for row in rows])
        for row in rows:
            latest[row.test_case_id] = {
                **contexts[row.id],
                "diagnosis_category": row.diagnosis_category,
                "is_valid_for_gate": row.is_valid_for_gate,
                "healed_script_version": row.healed_script_version,
                "started_at": row.started_at.isoformat(),
                "outcome": row.outcome,
                "script_version": row.script_version,
            }
    return latest


def case_defect_pairs(project_id: str, scope: list[str] | None, ids: list[str] | None = None):
    """主用例可能也在关联表里，按用例和缺陷 ID 去重；旧数据可能只有主用例。"""
    defects = select(DefectRow).where(DefectRow.project_id == project_id)
    if scope is not None:
        # 核心回归产生的缺陷记录在基线，仍应在直接参与回归的子版本用例上显示。
        in_scope = DefectRow.version_id.in_(scope)
        if scope:
            baseline = select(VersionRow.id).where(VersionRow.project_id == project_id, VersionRow.is_baseline.is_(True))
            in_scope = in_scope | ((DefectRow.source_kind == "regression") & DefectRow.version_id.in_(baseline))
        defects = defects.where(in_scope)
    primary = defects.with_only_columns(
        DefectRow.test_case_id.label("case_id"), DefectRow.id.label("defect_id")
    ).where(DefectRow.test_case_id.is_not(None))
    linked = defects.join(DefectCaseLinkRow, DefectCaseLinkRow.defect_id == DefectRow.id).with_only_columns(
        DefectCaseLinkRow.test_case_id, DefectRow.id
    )
    if ids is not None:
        primary = primary.where(DefectRow.test_case_id.in_(ids))
        linked = linked.where(DefectCaseLinkRow.test_case_id.in_(ids))
    return primary.union(linked).subquery()


def case_defects(
    db: Session, project_id: str, scope: list[str] | None, case_ids: Iterable[str], *, summary: bool
) -> dict[str, dict]:
    result = {}
    # 两个分支各绑定一次用例 ID。列表只查数量，详情再取可供核对的缺陷摘要。
    for ids in _batches(case_ids, size=450):
        pairs = case_defect_pairs(project_id, scope, ids)
        if summary:
            counts = select(pairs.c.case_id, func.count()).group_by(pairs.c.case_id)
            result.update((cid, {"defect_count": count}) for cid, count in db.execute(counts))
            continue
        stmt = (
            select(
                pairs.c.case_id, DefectRow.id, DefectRow.code, DefectRow.title,
                DefectRow.status, DefectRow.severity,
            )
            .join(DefectRow, DefectRow.id == pairs.c.defect_id)
            .order_by(DefectRow.code, DefectRow.id)
        )
        for row in db.execute(stmt).mappings():
            defect = dict(row)
            info = result.setdefault(defect.pop("case_id"), {"defect_count": 0, "linked_defects": []})
            info["linked_defects"].append(defect)
            info["defect_count"] += 1
    return result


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
    # 主用例可能只保存在缺陷记录上，合并缺陷还会在关联表中记录其他用例。
    case_ids = {d.test_case_id for d in rows if d.test_case_id}
    for ids in _batches(d.id for d in rows):
        links = (
            select(DefectCaseLinkRow.defect_id, DefectCaseLinkRow.test_case_id)
            .where(DefectCaseLinkRow.defect_id.in_(ids))
            .order_by(DefectCaseLinkRow.created_at, DefectCaseLinkRow.id)
        )
        for did, cid in db.execute(links):
            result.links[did].append(cid)
            case_ids.add(cid)
    for ids in _batches(case_ids):
        cases = select(TestCaseRow.id, TestCaseRow.code, TestCaseRow.title).where(
            TestCaseRow.project_id == project_id, TestCaseRow.id.in_(ids)
        )
        result.cases.update((cid, (code, title)) for cid, code, title in db.execute(cases))
    if summary:
        return result

    for ids in _batches(d.id for d in rows):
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

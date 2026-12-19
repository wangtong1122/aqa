"""将门禁自动结论与人的签核分开保存。覆盖矩阵只展示关联，不替代门禁判定。"""

from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.release import release_gate
from aqa.api.routers.operations import owner, project_role
from aqa.api.version_scope import get_version
from aqa.benchmark.scorer import FLOW_VARIANTS, SubmittedFinding, score_benchmark_run
from aqa.db.session import get_session
from aqa.db.tables import (
    ApprovalRow,
    DefectRow,
    EvaluationRow,
    FollowupRow,
    NotificationRow,
    ProjectMemberRow,
    ReleaseDecisionRow,
    RequirementRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    TestScriptRow,
    UsageRow,
    UserRow,
)

router = APIRouter(prefix="/projects/{project_id}", tags=["Quality"])


class Comment(BaseModel):
    comment: str = Field(max_length=500)


class Approval(Comment):
    approved: bool


class Assignment(Comment):
    user_id: str


def approval_issue(decision: ReleaseDecisionRow, current: dict | None) -> str:
    """签核按钮与实际写入共用相同的失效规则。"""
    if decision.decision not in ("ALLOW", "WARN"):
        return "上线检查未通过"
    if not decision.manifest_id or decision.scope_level != "full":
        return "这份记录只能查看。请先对整个版本运行一次完整测试。"
    if not current or decision.manifest_id != current["manifest_id"]:
        return "已有新的测试计划，请根据最新计划重新检查。"
    if current["approval_issue"]:
        return current["approval_issue"]
    # checklist 包含归档时的证据摘要。即使分数和结论相同，更换执行批次也需要重新归档。
    if (
        decision.checklist != current["checklist"]
        or decision.decision != current["decision"]
        or decision.quality_score != current["quality_score"]
    ):
        return "测试结果已变化，请重新记录发布检查。"
    return ""


@router.post("/decisions/{decision_id}/sign")
def sign(
    project_id: str,
    decision_id: str,
    body: Approval,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    owner(db, user, project_id)
    # 同一份发布检查只允许签核一次，先锁定检查记录，再判断是否已有审批。
    row = db.scalar(
        select(ReleaseDecisionRow).filter_by(project_id=project_id, id=decision_id).with_for_update()
    )
    if not row:
        raise HTTPException(404, "未找到发布检查")
    if db.get(ApprovalRow, row.id):
        raise HTTPException(409, "本次检查已审批")
    # 退回可以保留对历史检查的意见，批准则必须按签核时的最新证据重新判断。
    if body.approved:
        gate = release_gate(db, get_version(db, project_id, row.version_id))
        issue = approval_issue(row, gate)
        if issue:
            raise HTTPException(409, issue)
        if row.decision == "WARN" and not body.comment.strip():
            raise HTTPException(422, "风险放行必须说明原因")
    record = ApprovalRow(decision_id=row.id, reviewer=user.username, **body.model_dump())
    db.add(
        NotificationRow(
            project_id=project_id,
            recipient=row.created_by,
            message=f"发布检查 {row.id[:8]} 已由 {user.username} {'批准' if body.approved else '退回'}",
        )
    )
    db.add(record)
    db.commit()
    return record


@router.post("/defects/{defect_id}/followups")
def assign(
    project_id: str,
    defect_id: str,
    body: Assignment,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    defect = db.get(DefectRow, defect_id)
    member = db.scalar(
        select(UserRow)
        .join(ProjectMemberRow)
        .where(
            ProjectMemberRow.project_id == project_id, UserRow.id == body.user_id, UserRow.is_active.is_(True)
        )
    )
    if not member or not defect or defect.project_id != project_id:
        raise HTTPException(404, "项目成员或缺陷不存在")
    entry = FollowupRow(
        defect_id=defect_id, assignee=member.username, comment=body.comment, author=user.username
    )
    db.add(
        NotificationRow(
            project_id=project_id,
            recipient=member.username,
            message=f"{user.username} 指派了 {defect.code} · {defect.title}",
        )
    )
    db.add(entry)
    db.commit()
    return entry


@router.get("/versions/{version_id}/quality")
def matrix(
    project_id: str,
    version_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    get_version(db, project_id, version_id)
    scope = {"project_id": project_id, "version_id": version_id}
    cases = select(TestCaseRow).filter_by(**scope)
    ids = select(TestCaseRow.id).filter_by(**scope)
    scripts = set(db.scalars(select(TestScriptRow.test_case_id).where(TestScriptRow.test_case_id.in_(ids))))
    # tested 表示本版本存在可用于门禁的结果，失败也算已测，不能据此判断发布是否通过。
    results = set(
        db.scalars(
            select(TestResultRow.test_case_id)
            .join(TestRunRow)
            .where(
                TestRunRow.project_id == project_id,
                TestRunRow.version_id == version_id,
                TestResultRow.is_valid_for_gate.is_(True),
            )
        )
    )
    defects = db.scalars(select(DefectRow).filter_by(**scope)).all()
    linked = defaultdict(list)
    for defect in defects:
        linked[defect.test_case_id].append(defect.code)
    coverage = defaultdict(list)
    for case in db.scalars(cases):
        coverage[case.requirement_id].append(
            {
                "code": case.code,
                "status": case.status,
                "script": case.id in scripts,
                "tested": case.id in results,
                "defects": linked[case.id],
                "rules": len(case.rule_ids or []),
            }
        )
    requirements = [
        {"title": req.title, "cases": coverage[req.id]}
        for req in db.scalars(select(RequirementRow).filter_by(**scope, status="active"))
    ]
    followups = defaultdict(list)
    for entry in db.scalars(
        select(FollowupRow)
        .join(DefectRow)
        .where(DefectRow.project_id == project_id, DefectRow.version_id == version_id)
        .order_by(FollowupRow.created_at.desc())
    ):
        followups[entry.defect_id].append(entry)
    decisions = db.execute(
        select(ReleaseDecisionRow, ApprovalRow)
        .outerjoin(ApprovalRow)
        .where(ReleaseDecisionRow.project_id == project_id, ReleaseDecisionRow.version_id == version_id)
        .order_by(ReleaseDecisionRow.created_at.desc())
        .limit(50)
    )
    checks = list(decisions)
    current = None
    if any(not approval and d.decision in ("ALLOW", "WARN") for d, approval in checks):
        current = release_gate(db, get_version(db, project_id, version_id))

    return {
        "requirements": requirements,
        "decisions": [
            {
                "id": d.id,
                "decision": d.decision,
                "summary": d.summary,
                "scope": d.scope_level,
                "manifest_id": d.manifest_id,
                "approval_issue": "" if a else approval_issue(d, current),
                "time": d.created_at,
                "approval": a,
            }
            for d, a in checks
        ],
        "defects": [
            {"id": d.id, "code": d.code, "title": d.title, "status": d.status, "history": followups[d.id]}
            for d in defects
            if d.status in ("open", "pending_confirm") or d.id in followups
        ],
    }


@router.get("/agent-usage")
def usage(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    assert_project_access(db, user, project_id)
    totals = db.execute(
        select(
            UsageRow.model,
            func.count(),
            func.sum(UsageRow.tokens),
            func.sum(UsageRow.cost_usd),
            func.count(UsageRow.cost_usd),
        )
        .filter_by(project_id=project_id)
        .group_by(UsageRow.model)
    )
    return {
        "totals": [
            {"model": m, "runs": n, "tokens": t, "cost": cost, "priced": priced}
            for m, n, t, cost, priced in totals
        ],
        "runs": db.scalars(
            select(UsageRow).filter_by(project_id=project_id).order_by(UsageRow.created_at.desc()).limit(100)
        ).all(),
    }


@router.get("/inbox")
def inbox(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    assert_project_access(db, user, project_id)
    return db.scalars(
        select(NotificationRow)
        .filter_by(project_id=project_id, recipient=user.username)
        .order_by(NotificationRow.created_at.desc())
        .limit(100)
    ).all()


@router.post("/inbox/read")
def mark_seen(
    project_id: str,
    ids: list[str],
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    db.execute(
        update(NotificationRow)
        .filter_by(project_id=project_id, recipient=user.username)
        .where(NotificationRow.id.in_(ids[:100]))
        .values(seen=True)
    )
    db.commit()
    return {"ok": True}


class BenchmarkInput(BaseModel):
    evaluated: list[tuple[str, str]] = Field(min_length=1, max_length=100)
    findings: list[SubmittedFinding] = Field(max_length=500)


@router.post("/evaluations/{usage_id}")
def evaluate(
    project_id: str,
    usage_id: str,
    body: BenchmarkInput,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    assert_project_access(db, user, project_id)
    run = db.get(UsageRow, usage_id)
    if not run or run.project_id != project_id:
        raise HTTPException(404, "会话不存在")
    expected = {(flow, v) for flow, variants in FLOW_VARIANTS.items() for v in variants}
    if set(body.evaluated) != expected or any((f.flow, f.variant) not in expected for f in body.findings):
        raise HTTPException(422, "仅对完整固定样本评分，请核对 evaluated 和 findings")
    result = score_benchmark_run(body.findings)
    if not body.findings:
        result["precision"] = None
    row = EvaluationRow(project_id=project_id, usage_id=usage_id, result=result, created_by=user.username)
    db.add(row)
    db.commit()
    return row


@router.get("/evaluations")
def evaluations(
    project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)
):
    role = project_role(db, user, project_id)
    rows = db.execute(
        select(EvaluationRow, UsageRow)
        .join(UsageRow)
        .where(EvaluationRow.project_id == project_id)
        .order_by(EvaluationRow.created_at.desc())
        .limit(50)
    )
    return {
        "writable": role in ("owner", "qa"),
        "sample": FLOW_VARIANTS,
        "rows": [
            {"run": run, "metrics": evaluation.result, "time": evaluation.created_at}
            for evaluation, run in rows
        ],
    }

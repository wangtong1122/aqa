"""将门禁自动结论与人的签核分开保存。覆盖矩阵只展示关联，不替代门禁判定。"""

from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.routers.operations import owner
from aqa.api.version_scope import get_version
from aqa.db.session import get_session
from aqa.db.tables import (
    ApprovalRow,
    DefectRow,
    FollowupRow,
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
from aqa.reports import collect_version_stats

router = APIRouter(prefix="/projects/{project_id}", tags=["Quality"])


class Comment(BaseModel):
    comment: str = Field(max_length=500)


class Approval(Comment):
    approved: bool


class Assignment(Comment):
    user_id: str


@router.post("/decisions/{decision_id}/sign")
def sign(
    project_id: str,
    decision_id: str,
    body: Approval,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    owner(db, user, project_id)
    row = db.scalar(
        select(ReleaseDecisionRow).filter_by(project_id=project_id, id=decision_id).with_for_update()
    )
    if not row:
        raise HTTPException(404, "未找到发布检查")
    if db.get(ApprovalRow, row.id):
        raise HTTPException(409, "本次检查已签核")
    if body.approved:
        if row.decision not in ("WARN", "ALLOW") or row.scope_level != "full" or not row.manifest_id:
            raise HTTPException(409, "需完整执行范围、可追溯清单及可放行的门禁结论")
        if row.decision == "WARN" and not body.comment.strip():
            raise HTTPException(422, "风险放行必须说明原因")
        gate = collect_version_stats(db, project_id, row.version_id, include_layered_coverage=False)["gate"]
        if (
            gate["manifest_id"] != row.manifest_id
            or gate["decision"] != row.decision
            or gate["checklist"] != row.checklist
            or gate["quality_score"] != row.quality_score
        ):
            raise HTTPException(409, "当前证据已变化，请重新记录发布检查")
    record = ApprovalRow(decision_id=row.id, reviewer=user.username, **body.model_dump())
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
    return {
        "requirements": requirements,
        "decisions": [
            {
                "id": d.id,
                "decision": d.decision,
                "summary": d.summary,
                "scope": d.scope_level,
                "time": d.created_at,
                "approval": a,
            }
            for d, a in decisions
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

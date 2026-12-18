"""跨项目运维入口。所有查询先限定项目，再分页。"""

import re
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_admin, require_qa
from aqa.api.version_scope import assert_writable_version
from aqa.coordination.queue import limit, mode
from aqa.coordination.service import next_run
from aqa.db.session import get_session, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AuditRow,
    OutboxRow,
    ProjectMemberRow,
    QuotaRow,
    ScheduleRow,
    UserRow,
    VersionRow,
)

router = APIRouter(tags=["Operations"])


def audit_request(request: Request, status: int):
    route = request.scope.get("route")
    if not route:
        return
    ids = {k: str(v)[:100] for k, v in request.path_params.items() if k.endswith("_id")}
    with session_scope() as db:
        db.add(
            AuditRow(
                actor=getattr(request.state, "actor", "anonymous"),
                action=route.name,
                project_id=getattr(request.state, "project", ids.get("project_id", "")),
                target=ids,
                status=status,
            )
        )


def owner(db, user, project_id):
    assert_project_access(db, user, project_id)
    if user.role == "admin":
        return
    role = db.scalar(select(ProjectMemberRow.role).filter_by(project_id=project_id, user_id=user.id))
    if user.role != "qa" or role != "owner":
        raise HTTPException(403, "需要项目负责人权限")


@router.get("/audit")
def audit(
    project_id: str = "", user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)
):
    stmt = select(AuditRow)
    if project_id:
        owner(db, user, project_id)
        stmt = stmt.filter_by(project_id=project_id)
    elif user.role != "admin":
        raise HTTPException(403, "需要管理员权限")
    return db.scalars(stmt.order_by(AuditRow.created_at.desc()).limit(200)).all()


@router.get("/projects/{project_id}/members")
def members(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    assert_project_access(db, user, project_id)
    rows = db.execute(
        select(ProjectMemberRow, UserRow).join(UserRow).where(ProjectMemberRow.project_id == project_id)
    )
    return [{"id": m.user_id, "name": u.display_name, "role": m.role, "platform": u.role} for m, u in rows]


@router.put("/projects/{project_id}/members/{user_id}")
def change_member(
    project_id: str,
    user_id: str,
    role: Literal["qa", "owner", "viewer"],
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    owner(db, user, project_id)
    member = db.scalar(
        select(ProjectMemberRow).filter_by(project_id=project_id, user_id=user_id).with_for_update()
    )
    if not member:
        raise HTTPException(404, "请先由管理员分配项目")
    if user.id == user_id or db.get(UserRow, user_id).role != "qa":
        raise HTTPException(409, "只能调整其他 QA 成员的项目角色")
    member.role = role
    db.commit()
    return {"role": role}


@router.get("/projects/{project_id}/operations")
def overview(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    assert_project_access(db, user, project_id)
    role = (
        "owner"
        if user.role == "admin"
        else db.scalar(select(ProjectMemberRow.role).filter_by(user_id=user.id, project_id=project_id))
    )
    tasks = db.execute(
        select(AgentTaskRow, OutboxRow)
        .join(OutboxRow)
        .where(AgentTaskRow.project_id == project_id)
        .order_by(AgentTaskRow.started_at.desc())
        .limit(100)
    )
    schedules = db.scalars(
        select(ScheduleRow).join(VersionRow).where(VersionRow.project_id == project_id)
    ).all()
    return {
        "role": role if user.role != "viewer" else "viewer",
        "mode": mode(),
        "global": limit(db, "global", 4),
        "capacity": limit(db, "project:" + project_id, 2),
        "schedules": schedules,
        "tasks": [
            {
                "id": t.id,
                "name": t.workflow,
                "status": t.status,
                "state": o.state,
                "owner": t.created_by,
                "timestamp": t.started_at,
                "note": o.error or t.error[:150],
                "tokens": (t.result or {}).get("agent_telemetry", {}).get("total_tokens"),
            }
            for t, o in tasks
        ],
    }


@router.put("/quotas")
def set_quota(
    scope: str,
    capacity: int = Query(ge=1, le=32),
    user: UserRow = Depends(require_admin),
    db: Session = Depends(get_session),
):
    if not re.fullmatch(r"global|(?:project|model):.{1,128}", scope):
        raise HTTPException(400, "无效的额度范围")
    db.merge(QuotaRow(scope=scope, capacity=capacity))
    db.commit()
    return {"capacity": capacity}


@router.post("/projects/{project_id}/schedules")
def add_schedule(
    project_id: str,
    version_id: str,
    cron: str,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    owner(db, user, project_id)
    version = assert_writable_version(db, project_id, version_id)
    if mode() == "local" or version.status != "active":
        raise HTTPException(409, "需要独立调度器和进行中的版本")
    try:
        if len(cron) > 100:
            raise ValueError()
        when = next_run(cron)
    except (ValueError, KeyError, OverflowError) as exc:
        raise HTTPException(422, "请输入有效的五段 Cron 表达式") from exc
    row = ScheduleRow(version_id=version_id, cron=cron, next_run=when, created_by=user.username)
    db.add(row)
    db.commit()
    return row


@router.patch("/projects/{project_id}/schedules/{schedule_id}")
def toggle(
    project_id: str,
    schedule_id: str,
    enabled: bool,
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
):
    owner(db, user, project_id)
    row = db.scalar(
        select(ScheduleRow)
        .join(VersionRow)
        .where(VersionRow.project_id == project_id, ScheduleRow.id == schedule_id)
        .with_for_update()
    )
    if not row:
        raise HTTPException(404, "计划不存在")
    row.enabled = enabled
    row.next_run = next_run(row.cron)
    db.commit()
    return row


@router.post("/projects/{project_id}/redeliver/{task_id}")
def redeliver(
    project_id: str, task_id: str, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)
):
    owner(db, user, project_id)
    row = db.scalar(
        select(OutboxRow)
        .join(AgentTaskRow)
        .where(
            AgentTaskRow.project_id == project_id,
            OutboxRow.task_id == task_id,
            AgentTaskRow.status == "queued",
            OutboxRow.state == "dead",
        )
        .with_for_update()
    )
    if not row:
        raise HTTPException(409, "仅可重投未执行的投递失败任务")
    row.state = "pending"
    row.failures = 0
    row.generation += 1
    row.ready_at = datetime.now(UTC)
    row.error = ""
    db.commit()
    return {"status": "queued"}

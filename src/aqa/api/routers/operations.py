"""跨项目运维入口。所有查询先限定项目，再分页。"""

import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_admin, require_qa
from aqa.api.version_scope import assert_writable_version
from aqa.coordination.queue import limit
from aqa.coordination.service import next_run
from aqa.db.session import get_session, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AuditRow,
    NotificationRow,
    OutboxRow,
    ProjectMemberRow,
    QuotaRow,
    ScheduleRow,
    TestRunRow,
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


def project_role(db, user, project_id):
    assert_project_access(db, user, project_id)
    if user.role == "admin":
        return "owner"
    if user.role != "qa":
        return "viewer"
    return db.scalar(select(ProjectMemberRow.role).filter_by(project_id=project_id, user_id=user.id))


def owner(db, user, project_id):
    if project_role(db, user, project_id) != "owner":
        raise HTTPException(403, "需要项目负责人权限")


def _personal_notices(user: UserRow):
    scope = NotificationRow.recipient == user.username
    # 消息保留原始收件人，项目可见性按当前成员关系判断，移出项目后不再展示旧通知。
    if user.role != "admin":
        projects = select(ProjectMemberRow.project_id).filter_by(user_id=user.id)
        scope &= NotificationRow.project_id.in_(projects)
    return scope


@router.get("/inbox")
def personal_inbox(
    project_id: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=0, le=100),
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    scope = _personal_notices(user)
    # 顶栏角标统计所有可见项目。项目筛选只影响分页列表与 total，limit=0 时只取角标。
    unread = db.scalar(select(func.count()).where(scope, NotificationRow.seen.is_(False)))
    if not limit:
        return {"unread": unread}
    if project_id:
        scope &= NotificationRow.project_id == project_id
    total = db.scalar(select(func.count()).where(scope))
    items = db.scalars(
        select(NotificationRow)
        .where(scope)
        .order_by(NotificationRow.created_at.desc(), NotificationRow.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    return {"unread": unread, "total": total, "items": items}


@router.post("/inbox/read")
def mark_personal_notices_read(
    ids: list[str], user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)
):
    # 个人已读标记不修改项目内容，只读成员也可以操作自己的消息。
    db.execute(
        update(NotificationRow)
        .where(_personal_notices(user), NotificationRow.id.in_(ids[:100]))
        .values(seen=True)
    )
    db.commit()
    return {"ok": True}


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


@router.get("/projects/{project_id}/run-history")
def project_run_history(
    project_id: str,
    version_id: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    """按项目分页读取执行记录，列表无需加载执行范围、录像及用例明细。"""
    assert_project_access(db, user, project_id)
    run = TestRunRow
    filters = [run.project_id == project_id]
    if version_id:
        filters.append(run.version_id == version_id)
    total = db.scalar(select(func.count()).select_from(run).where(*filters))
    rows = db.execute(
        select(
            run.id, run.version_id, run.started_at, run.triggered_by, run.kind, run.status, run.summary,
            run.scope["source"].as_string().label("source"),
        )
        .where(*filters)
        .order_by(run.started_at.desc(), run.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).mappings()
    # 跳过列表不展示的脚本和清单明细。
    counters = ("total", "passed", "failed", "error", "errors", "skipped")
    items = []
    for row in rows:
        summary = row["summary"] or {}
        items.append({**row, "summary": {key: summary[key] for key in counters if key in summary}})
    return {"total": total, "items": items}


@router.get("/projects/{project_id}/operations")
def overview(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    role = project_role(db, user, project_id)
    # 汇总覆盖项目所有版本，不能受下方最近 100 条记录的限制。
    counts = db.execute(
        select(AgentTaskRow.status, func.count())
        .join(OutboxRow)
        .where(AgentTaskRow.project_id == project_id)
        .group_by(AgentTaskRow.status)
    ).all()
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
        "role": role,
        "mode": "mysql",
        "global": limit(db, "global", 4),
        "capacity": limit(db, "project:" + project_id, 2),
        "schedules": schedules,
        "task_counts": dict(counts),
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


def _schedule_time(cron: str):
    try:
        return next_run(cron)
    except (ValueError, KeyError, OverflowError) as exc:
        raise HTTPException(422, "请输入有效的五段 Cron 表达式") from exc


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
    if version.status != "active":
        raise HTTPException(409, "只能为进行中的版本创建计划")
    when = _schedule_time(cron)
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
    if enabled:
        row.next_run = _schedule_time(row.cron)
    db.commit()
    return row

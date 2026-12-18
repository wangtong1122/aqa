"""跨项目运维入口。所有查询先限定项目，再分页。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.db.session import get_session, session_scope
from aqa.db.tables import AuditRow, ProjectMemberRow, UserRow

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

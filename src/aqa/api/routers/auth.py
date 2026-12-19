"""本地账号鉴权与用户管理接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import get_current_user, require_admin
from aqa.db.auth_hash import create_access_token, hash_password, verify_and_update_password
from aqa.db.session import get_session
from aqa.db.tables import ProjectMemberRow, ProjectRow, UserRow

router = APIRouter(prefix="/auth", tags=["Auth"])


class LoginReq(BaseModel):
    username: str
    password: str


class CreateUserReq(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=6, max_length=128)
    role: str = Field(default="qa", pattern="^(admin|qa|viewer)$")
    project_ids: list[str] = Field(default_factory=list)


class UpdateUserReq(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    role: str | None = Field(default=None, pattern="^(admin|qa|viewer)$")
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)
    project_ids: list[str] | None = None


def _user_view(u: UserRow, project_ids: list[str] | None = None) -> dict:
    out = {"id": u.id, "username": u.username, "display_name": u.display_name, "role": u.role, "is_active": u.is_active}
    if project_ids is not None:
        out["project_ids"] = project_ids
    return out


@router.post("/login")
def login(request: Request, body: LoginReq, response: Response, db: Session = Depends(get_session)) -> dict:
    user = db.scalar(select(UserRow).where(UserRow.username == body.username))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    ok, upgraded_hash = verify_and_update_password(body.password, user.password_hash)
    if not ok:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if upgraded_hash:
        # 命中历史 PBKDF2 或低强度参数时透明升级为 Argon2id
        user.password_hash = upgraded_hash
        db.commit()
    request.state.actor = user.username
    token = create_access_token(user.id, user.username, user.role)
    response.set_cookie("aqa_session", token, httponly=True, samesite="lax", max_age=24 * 3600)
    return {"access_token": token, "token_type": "bearer", "user": _user_view(user)}


@router.post("/logout")
def logout(response: Response) -> dict:
    response.delete_cookie("aqa_session")
    return {"ok": True}


@router.get("/me")
def me(user: UserRow = Depends(get_current_user)) -> dict:
    return _user_view(user)


@router.get("/users")
def list_users(_: UserRow = Depends(require_admin), db: Session = Depends(get_session)) -> list[dict]:
    users = db.scalars(select(UserRow).order_by(UserRow.created_at)).all()
    memberships = db.scalars(select(ProjectMemberRow)).all()
    by_user: dict[str, list[str]] = {}
    for m in memberships:
        by_user.setdefault(m.user_id, []).append(m.project_id)
    return [_user_view(u, by_user.get(u.id, [])) for u in users]


def _project_ids(db: Session, requested: list[str]) -> list[str]:
    ids = list(dict.fromkeys(requested))
    if ids:
        existing = set(db.scalars(select(ProjectRow.id).where(ProjectRow.id.in_(ids))))
        if existing != set(ids):
            raise HTTPException(404, "部分项目已不存在，请刷新项目列表后重试")
    return ids


@router.post("/users")
def create_user(body: CreateUserReq, _: UserRow = Depends(require_admin), db: Session = Depends(get_session)) -> dict:
    if db.scalar(select(UserRow).where(UserRow.username == body.username)):
        raise HTTPException(status_code=409, detail="用户名已存在")
    project_ids = _project_ids(db, body.project_ids)
    u = UserRow(username=body.username, display_name=body.display_name, role=body.role, password_hash=hash_password(body.password))
    db.add(u)
    db.flush()
    for pid in project_ids:
        db.add(ProjectMemberRow(project_id=pid, user_id=u.id, role=body.role))
    db.commit()
    return _user_view(u, project_ids)


@router.patch("/users/{user_id}")
def update_user(
    user_id: str, body: UpdateUserReq, admin: UserRow = Depends(require_admin), db: Session = Depends(get_session)
) -> dict:
    u = db.get(UserRow, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="账号不存在")
    if u.id == admin.id and body.is_active is False:
        raise HTTPException(status_code=400, detail="不能停用当前登录的管理员账号")
    project_ids = set(_project_ids(db, body.project_ids)) if body.project_ids is not None else None
    if body.display_name is not None:
        u.display_name = body.display_name
    if body.role is not None:
        u.role = body.role
    if body.is_active is not None:
        u.is_active = body.is_active
    if body.password:
        u.password_hash = hash_password(body.password)
    # 省略项目列表时不调整成员关系，显式传空列表则清空。保留已有成员行，避免重置单独授予的项目角色。
    if project_ids is not None:
        old = db.scalars(select(ProjectMemberRow).where(ProjectMemberRow.user_id == u.id)).all()
        for m in old:
            if m.project_id not in project_ids:
                db.delete(m)
        for pid in project_ids - {m.project_id for m in old}:
            db.add(ProjectMemberRow(project_id=pid, user_id=u.id, role="viewer" if u.role == "viewer" else "qa"))
    db.commit()
    cur_pids = list(db.scalars(select(ProjectMemberRow.project_id).where(ProjectMemberRow.user_id == u.id)).all())
    return _user_view(u, cur_pids)

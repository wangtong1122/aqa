"""本地账号鉴权与用户管理接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import get_current_user, require_admin
from aqa.db.auth_hash import create_access_token, hash_password, verify_password
from aqa.db.session import get_session
from aqa.db.tables import ProjectMemberRow, UserRow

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


def _user_view(u: UserRow) -> dict:
    return {"id": u.id, "username": u.username, "display_name": u.display_name, "role": u.role, "is_active": u.is_active}


@router.post("/login")
def login(body: LoginReq, response: Response, db: Session = Depends(get_session)) -> dict:
    user = db.scalar(select(UserRow).where(UserRow.username == body.username))
    if not user or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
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
    return [_user_view(u) for u in db.scalars(select(UserRow).order_by(UserRow.created_at)).all()]


@router.post("/users")
def create_user(body: CreateUserReq, _: UserRow = Depends(require_admin), db: Session = Depends(get_session)) -> dict:
    if db.scalar(select(UserRow).where(UserRow.username == body.username)):
        raise HTTPException(status_code=409, detail="用户名已存在")
    u = UserRow(username=body.username, display_name=body.display_name, role=body.role, password_hash=hash_password(body.password))
    db.add(u)
    db.flush()
    for pid in body.project_ids:
        db.add(ProjectMemberRow(project_id=pid, user_id=u.id, role=body.role))
    db.commit()
    return _user_view(u)

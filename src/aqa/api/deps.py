"""FastAPI 公共依赖：数据库会话、本地 JWT 鉴权、项目级权限校验、凭证加密与脱敏辅助。"""

from __future__ import annotations

import os
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.auth_hash import decode_access_token
from aqa.db.session import get_session
from aqa.db.tables import ProjectMemberRow, ProjectRow, UserRow
from aqa.secrets import encrypt_value, is_encrypted


def maybe_encrypt(value: str) -> str:
    """配置了 AQA_SECRET_KEY 时自动用 AES-GCM 加密，未配置时原样返回以便本地零配置试用。"""
    if not value or is_encrypted(value):
        return value
    if os.environ.get("AQA_SECRET_KEY"):
        return encrypt_value(value)
    return value


def encrypt_creds_dict(creds: dict[str, str], existing: dict[str, str] | None = None) -> dict[str, str]:
    """保留未修改字段（前端传空串或 ****** 时沿用旧密文），新值自动加密。"""
    out = dict(existing or {})
    for k, v in creds.items():
        if v is None or v == "" or v == "******":
            continue
        out[k] = maybe_encrypt(str(v))
    return out


def mask_creds_dict(creds: dict[str, Any] | None) -> dict[str, str]:
    """将凭证字典中的非空值替换为 `******`，避免响应体回显明文或密文。"""
    return {k: ("******" if v else "") for k, v in (creds or {}).items()}


def resolve_user_from_request(request: Request, db: Session) -> UserRow:
    """从请求头 `Authorization: Bearer` 或 `aqa_session` Cookie 解析当前启用用户。"""
    token = ""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.cookies.get("aqa_session", "")
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")
    try:
        payload = decode_access_token(token)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"无效的登录凭证: {exc}") from exc
    user = db.get(UserRow, payload.get("sub"))
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号不存在或已禁用")
    request.state.actor = user.username
    db.info["request"] = request
    return user


def get_current_user(request: Request, db: Session = Depends(get_session)) -> UserRow:
    """FastAPI 依赖：校验并返回当前登录用户。"""
    return resolve_user_from_request(request, db)


def require_qa(user: UserRow = Depends(get_current_user)) -> UserRow:
    """要求当前用户具备 `admin` 或 `qa` 写权限。"""
    if user.role not in ("admin", "qa"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="只读成员无写权限")
    return user


def require_admin(user: UserRow = Depends(get_current_user)) -> UserRow:
    """要求当前用户具备 `admin` 管理员权限。"""
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要管理员权限")
    return user


def assert_project_access(db: Session, user: UserRow, project_id: str) -> ProjectRow:
    """校验项目存在且当前用户有权访问（管理员默认放行，其余须为项目成员）。"""
    proj = db.get(ProjectRow, project_id)
    if not proj:
        raise HTTPException(status_code=404, detail=f"项目不存在: {project_id}")
    request = db.info.get("request")
    if request:
        request.state.project = project_id
    if user.role == "admin":
        return proj
    member = db.scalar(
        select(ProjectMemberRow).where(ProjectMemberRow.project_id == project_id, ProjectMemberRow.user_id == user.id)
    )
    if not member:
        raise HTTPException(status_code=403, detail=f"无权访问项目 {project_id}")
    # 除管理员外，平台角色和项目角色都要允许写入。项目内授权不能提升平台只读账号的权限。
    if request and request.method not in ("GET", "HEAD", "OPTIONS"):
        if member.role not in ("qa", "owner") or user.role != "qa":
            raise HTTPException(403, "当前项目只读")
        # 项目配置权限按路由名称识别，新增或重命名相关接口时需同步检查这里的匹配规则。
        operation = request.scope["route"].name
        config = operation in {"update_project", "delete_project"} or operation.endswith(("_database", "_account", "_repo", "_surface"))
        if config and member.role != "owner":
            raise HTTPException(403, "项目配置需要负责人权限")
    return proj

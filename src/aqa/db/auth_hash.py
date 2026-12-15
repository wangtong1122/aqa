"""用户密码哈希（Argon2id via `pwdlib`）与 JWT 会话签发/校验。

- 新生成的密码哈希统一采用 OWASP 推荐的 Argon2id 算法（由开源库 `pwdlib` 提供）；
- 为平滑兼容升级前已落库的旧 `pbkdf2_sha256$` 哈希，校验阶段保留只读验证回退路径。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from typing import Any

import jwt
from pwdlib import PasswordHash

JWT_ALG = "HS256"
_DEV_FALLBACK_JWT_SECRET = "aqa-dev-local-jwt-secret-change-in-production-32chars"

# `PasswordHash.recommended()` 默认使用 Argon2id 参数
_password_hasher = PasswordHash.recommended()


def _jwt_secret() -> str:
    """获取 JWT 签名密钥：优先 `AQA_JWT_SECRET`，其次复用 `AQA_TASK_TOKEN_SECRET`。"""
    return (
        os.environ.get("AQA_JWT_SECRET")
        or os.environ.get("AQA_TASK_TOKEN_SECRET")
        or _DEV_FALLBACK_JWT_SECRET
    )


def hash_password(plain: str) -> str:
    """使用 Argon2id 对明文密码生成带随机盐的安全哈希。"""
    return _password_hasher.hash(plain)


def _verify_legacy_pbkdf2(plain: str, stored: str) -> bool:
    """兼容校验历史 `pbkdf2_sha256$<iters>$<salt_b64>$<dk_b64>` 格式哈希。"""
    try:
        alg, iters_s, salt_b64, dk_b64 = stored.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, int(iters_s))
        return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False


def verify_password(plain: str, stored: str) -> bool:
    """校验明文密码与已存储哈希是否匹配（支持 Argon2id 与历史 PBKDF2）。"""
    if not stored:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        return _verify_legacy_pbkdf2(plain, stored)
    try:
        return bool(_password_hasher.verify(plain, stored))
    except Exception:  # noqa: BLE001
        return False


def verify_and_update_password(plain: str, stored: str) -> tuple[bool, str | None]:
    """校验密码，并在命中旧算法或低强度参数时返回升级后的 Argon2id 新哈希。"""
    if not stored:
        return False, None
    if stored.startswith("pbkdf2_sha256$"):
        if _verify_legacy_pbkdf2(plain, stored):
            return True, hash_password(plain)
        return False, None
    try:
        return _password_hasher.verify_and_update(plain, stored)
    except Exception:  # noqa: BLE001
        return False, None


def create_access_token(user_id: str, username: str, role: str, ttl_s: int = 24 * 3600) -> str:
    """签发带过期时间的 HS256 JWT 登录令牌。"""
    now = int(time.time())
    payload = {"sub": user_id, "username": username, "role": role, "iat": now, "exp": now + ttl_s}
    return jwt.encode(payload, _jwt_secret(), algorithm=JWT_ALG)


def decode_access_token(token: str) -> dict[str, Any]:
    """校验并解码 JWT 登录令牌；过期或签名无效时由 PyJWT 抛出异常。"""
    return jwt.decode(token, _jwt_secret(), algorithms=[JWT_ALG])

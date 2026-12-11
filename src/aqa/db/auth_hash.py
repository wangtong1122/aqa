"""本地用户密码哈希（PBKDF2-SHA256）与 JWT 会话签发/校验。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from typing import Any

import jwt

JWT_ALG = "HS256"


def _jwt_secret() -> str:
    return (
        os.environ.get("AQA_JWT_SECRET")
        or os.environ.get("AQA_TASK_TOKEN_SECRET")
        or "aqa-dev-local-jwt-secret-change-in-production-32chars"
    )


def hash_password(plain: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, 120_000)
    return f"pbkdf2_sha256$120000${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(plain: str, stored: str) -> bool:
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


def create_access_token(user_id: str, username: str, role: str, ttl_s: int = 24 * 3600) -> str:
    now = int(time.time())
    payload = {"sub": user_id, "username": username, "role": role, "iat": now, "exp": now + ttl_s}
    return jwt.encode(payload, _jwt_secret(), algorithm=JWT_ALG)


def decode_access_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, _jwt_secret(), algorithms=[JWT_ALG])

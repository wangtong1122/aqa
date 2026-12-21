"""密钥相关：测试账号凭证加解密（AES-GCM）与任务 token 签发（HMAC）。

- 凭证密文格式：enc:v1:<base64(nonce12 + ciphertext)>；主密钥来自环境变量 AQA_SECRET_KEY
  （base64 编码的 32 字节）。M1 中主密钥改为 K8s Secret 挂载，密文存数据库。
- 任务 token 由运行器签发、模型代理校验：
  token = "aqa1." + b64url(payload) + "." + b64url(HMAC_SHA256(secret, "aqa1." + b64url(payload)))
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENC_PREFIX = "enc:v1:"
TOKEN_PREFIX = "aqa1"


class SecretError(RuntimeError):
    pass


def _master_key() -> bytes:
    raw = os.environ.get("AQA_SECRET_KEY", "")
    if not raw:
        raise SecretError("未设置 AQA_SECRET_KEY（base64 编码的 32 字节密钥，可用 `openssl rand -base64 32` 生成）")
    try:
        key = base64.b64decode(raw)
    except Exception as exc:
        raise SecretError("AQA_SECRET_KEY 不是合法的 base64") from exc
    if len(key) != 32:
        raise SecretError("AQA_SECRET_KEY 解码后必须是 32 字节")
    return key


def generate_master_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def encrypt_value(plain: str) -> str:
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_master_key()).encrypt(nonce, plain.encode("utf-8"), b"aqa-credential")
    return ENC_PREFIX + base64.b64encode(nonce + ct).decode()


def decrypt_value(value: str) -> str:
    if not value.startswith(ENC_PREFIX):
        # 允许本机开发直接写明文，但给出明确提示由调用方决定是否接受
        return value
    blob = base64.b64decode(value[len(ENC_PREFIX) :])
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(_master_key()).decrypt(nonce, ct, b"aqa-credential").decode("utf-8")


def is_encrypted(value: str) -> bool:
    return value.startswith(ENC_PREFIX)


# ---------------------------------------------------------------- 任务 token


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_task_token(
    secret: str, *, task_id: str, project: str, workflow: str, model: str | None, ttl_s: int = 4 * 3600
) -> str:
    if len(secret) < 32:
        raise SecretError("AQA_TASK_TOKEN_SECRET 至少 32 个字符")
    payload: dict[str, object] = {"tid": task_id, "prj": project, "wf": workflow, "exp": int(time.time()) + ttl_s}
    if model:
        payload["mdl"] = model
    body = _b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{TOKEN_PREFIX}.{body}"
    sig = hmac.new(secret.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


def verify_task_token(secret: str, token: str) -> dict:
    parts = token.split(".")
    if len(secret) < 32 or not re.fullmatch(r"aqa1\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+", token):
        raise SecretError("token 格式错误")
    signing_input = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(secret.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256).digest()
    if not hmac.compare_digest(_b64url(expected), parts[2]):
        raise SecretError("token 签名无效")
    payload = json.loads(_b64url_decode(parts[1]))
    if (
        not isinstance(payload, dict)
        or not all(isinstance(payload.get(k), str) for k in ("tid", "prj", "wf"))
        or not payload["tid"].strip()
        or (payload.get("mdl") is not None and not isinstance(payload["mdl"], str))
        or type(payload.get("exp")) is not int
    ):
        raise SecretError("token 内容无效")
    if payload["exp"] < time.time():
        raise SecretError("token 已过期")
    return payload

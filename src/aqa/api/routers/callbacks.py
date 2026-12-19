"""外部服务用独立签名上报 JSON。仅保存第一份有效正文，重送不改变测试结果。"""

import hashlib
import hmac
import json
import os
import time
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from aqa.callbacks import stopped
from aqa.db.session import session_scope
from aqa.db.tables import CallbackTicketRow
from aqa.secrets import encrypt_value

router = APIRouter(tags=["测试回调"])


@router.post("/callbacks")
async def receive_fixed_callback(request: Request):
    """仅支持固定通知地址的服务可通过透传字段将本次编号带回来。"""
    try:
        ticket = UUID(request.headers.get("X-AQA-Ticket", ""))
    except ValueError as exc:
        raise HTTPException(422, "请在 X-AQA-Ticket 传入本次回调编号") from exc
    return await receive_callback(ticket, request)


@router.post("/callbacks/{ticket}")
async def receive_callback(ticket: UUID, request: Request):
    key = os.getenv("AQA_CALLBACK_SIGNING_KEY", "")
    if len(key) < 32 or not os.getenv("AQA_SECRET_KEY"):
        raise HTTPException(503, "回调接收未启用")
    stamp = request.headers.get("X-AQA-Timestamp", "")
    signature = request.headers.get("X-AQA-Signature", "")
    if not stamp.isascii() or not stamp.isdecimal() or len(stamp) > 12 or abs(time.time() - int(stamp)) > 300:
        raise HTTPException(401, "无效时间戳")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 65536:
            raise HTTPException(413, "回调正文不能超过 64 KiB")
        raw.extend(chunk)
    # 签名覆盖原始字节，必须在解析 JSON 之前校验。重新序列化可能改变空格、转义或键顺序。
    expected = hmac.new(key.encode(), f"{stamp}.{ticket.hex}.".encode() + raw, hashlib.sha256).hexdigest()
    if not signature.isascii() or not hmac.compare_digest(expected, signature):
        raise HTTPException(401, "无效签名")
    try:
        value = json.loads(raw.decode())
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "需要有效的 UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise HTTPException(422, "需要 JSON 对象")
    return await run_in_threadpool(_store, ticket.hex, bytes(raw))


def _store(ticket, raw):
    digest = hashlib.sha256(raw).hexdigest()
    with session_scope() as db:
        row = db.get(CallbackTicketRow, ticket, with_for_update=True)
        if not row:
            raise HTTPException(404, "回调编号不存在")
        now = datetime.now(UTC)
        if row.status in ("closed", "expired") or row.expires_at <= now:
            raise HTTPException(410, "本次回调已关闭")
        # 有效期内按原始正文判重。允许相同请求重试，拒绝用不同内容覆盖已收到的证据。
        if row.digest:
            if row.digest != digest:
                raise HTTPException(409, "同一编号已收到不同内容")
            return {"duplicate": True}
        if stopped(db, row):
            raise HTTPException(410, "任务已结束")
        # 条件更新兼容不支持 SELECT FOR UPDATE 的本地 SQLite。
        from sqlalchemy import update

        changed = db.execute(
            update(CallbackTicketRow)
            .where(
                CallbackTicketRow.id == ticket,
                CallbackTicketRow.status == "waiting",
            )
            .values(digest=digest, payload=encrypt_value(raw.decode()), received_at=now, status="received")
        )
        if not changed.rowcount:
            raise HTTPException(409, "回调已被其他请求处理")
    return {"duplicate": False}

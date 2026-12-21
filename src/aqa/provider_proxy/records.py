"""请求记录与历史 JSONL 导入。数据库异常可能含请求原文，只记录请求 ID。"""

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from aqa.db.session import session_scope
from aqa.db.tables import ModelRequestRow

log = logging.getLogger(__name__)
_MASK = "[REDACTED]"
_KEY = re.compile(
    r"(?:^|[_.-])(?:authorization|cookie|api[_-]?key|token|secret|password|passwd|credentials?|csid|"
    r"private[_-]?key)(?:$|[_.-])|(?:Token|Secret|Password|ApiKey|PrivateKey|Cookie|Credentials?)$",
    re.IGNORECASE,
)
_INLINE = re.compile(
    r"\bBearer\s+[a-z0-9._~+/=-]+|\baqa1\.[\w-]+\.[\w-]+|eyJjc2lkIj[a-z0-9+/=]*|"
    r"\beyJ[\w-]+\.[\w-]+\.[\w-]+|\bsk-[\w-]{8,}|data:image/[^;,\s]+;base64,[a-z0-9+/=]*",
    re.IGNORECASE,
)


def redact(value, key=""):
    if _KEY.search(key):
        return _MASK
    if isinstance(value, dict):
        return {
            k: _MASK if k == "data" and value.get("type") == "base64" else redact(v, k)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        if key == "upstream_url":
            value = value.split("?")[0].split("#")[0]
        if key == "arguments" and value.startswith("{"):
            try:
                return json.dumps(redact(json.loads(value)), ensure_ascii=False)
            except ValueError:
                pass
        return _INLINE.sub(_MASK, value)
    return value


def check_store(connection):
    # 零行 INSERT 也校验字段及写入权限，不产生用量。
    table = ModelRequestRow.__table__
    connection.execute(insert(table).from_select(list(table.c.keys()), select(table).where(False)))


def _insert(fields: dict) -> bool:
    try:
        with session_scope() as db:
            db.execute(insert(ModelRequestRow.__table__).values(**fields))
        return True
    except IntegrityError as exc:
        if (
            exc.orig.args[0] == 1062
            or getattr(exc.orig, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_PRIMARYKEY"
        ):
            return False
        raise


def save(fields: dict, trace: dict | None):
    for attempt in range(2):
        try:
            _insert(dict(fields, trace=redact(trace) if not attempt else None))
            return
        except (SQLAlchemyError, ValueError, TypeError, RecursionError, OverflowError):
            if attempt:
                log.error("模型请求用量写入失败 request_id=%s", fields["request_id"])
            else:
                log.warning("模型请求写入失败，仅重试用量 request_id=%s", fields["request_id"])


def _import_row(row: dict, trace: bool) -> bool:
    rid = row["request_id"]
    if not isinstance(rid, str) or not rid:
        raise ValueError
    if trace:
        with session_scope() as db:
            result = db.execute(
                update(ModelRequestRow)
                .where(ModelRequestRow.request_id == rid, ModelRequestRow.trace.is_(None))
                .values(trace=redact(row))
            )
            return bool(result.rowcount)
    fields = {
        k: row[k]
        for k in (
            "request_id",
            "task_id",
            "workflow",
            "model_alias",
            "upstream_model",
            "provider",
            "endpoint",
            "stream",
            "status",
            "outcome",
            "duration_ms",
            "input_tokens",
            "output_tokens",
        )
    }
    fields.update(
        project_id=row["project"],
        created_at=datetime.fromisoformat(row["ts"]),
        cache_read_input_tokens=row.get("cache_read_input_tokens"),
        cache_creation_input_tokens=row.get("cache_creation_input_tokens"),
        error=redact(row.get("error")),
    )
    return _insert(fields)


def import_usage(files: list[Path]):
    for i, path in enumerate(files):
        written = skipped = 0
        with path.open(encoding="utf-8") as lines:
            for n, raw in enumerate(lines, 1):
                if not raw.strip():
                    continue
                try:
                    if _import_row(json.loads(raw), trace=i > 0):
                        written += 1
                    else:
                        skipped += 1
                except (SQLAlchemyError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                    raise ValueError(f"{path} 第 {n} 行导入失败，修复后可重跑") from None
        yield f"{path} 写入 {written} 条，跳过 {skipped} 条"

"""用例物料的不可变快照。运行时用 ID 取文件，避免同名替换污染正在执行的批次。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.common import safe_upload_filename
from aqa.db.session import session_scope
from aqa.db.tables import CaseMaterialRow, TestCaseRow

MAX_FILE = 8 * 1024 * 1024
EXTENSIONS = {"pdf", "doc", "docx", "xls", "xlsx", "csv", "txt", "json", "xml", "yaml", "yml", "png", "jpg", "jpeg", "webp", "gif", "zip", "mp3", "mp4"}


def validate_file(name: str, data: bytes) -> None:
    if not name or safe_upload_filename(name, max_len=160) != name or len(name.encode()) > 240:
        raise ValueError("请使用不含路径的文件名，最长 160 个字符、240 字节")
    if Path(name).suffix.lower()[1:] not in EXTENSIONS:
        raise ValueError("允许的文件类型为 " + "、".join(sorted(EXTENSIONS)))
    if not data or len(data) > MAX_FILE:
        raise ValueError("单个文件须非空且不超过 8 MiB")
    # 这两个保留文件名会被运行时当作配置读取，普通 JSON 附件无需遵守配置结构。
    if name.casefold() not in {"data.json", "callback.json"}:
        return
    if name != name.lower() or len(data) > 65536:
        raise ValueError("数据与回调配置请使用小写文件名，大小不超过 64 KiB")
    try:
        value = json.loads(data.decode("utf-8-sig"))
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise ValueError("配置必须是有效的 UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("配置顶层必须是对象")  # noqa: TRY004
    if name == "callback.json":
        timeout = value.get("timeout_s", 30)
        if type(timeout) is not int or not 1 <= timeout <= 300 or set(value) - {"timeout_s", "expected"}:
            raise ValueError("支持 timeout_s（1~300 整数秒）和 expected")
        if not isinstance(value.get("expected"), dict) or not value["expected"]:
            raise ValueError("expected 需至少指定一个用于核验的回调字段")


def describe(row: CaseMaterialRow) -> dict:
    return {"id": row.id, "filename": row.filename, "digest": row.digest, "size": row.size, "note": row.note}


def by_case(db: Session, cases: Iterable[TestCaseRow]) -> dict:
    case_ids = [case.id for case in cases]
    if not case_ids:
        return {}
    result = {}
    rows = db.scalars(
        select(CaseMaterialRow)
        .where(CaseMaterialRow.test_case_id.in_(case_ids), CaseMaterialRow.retired_at.is_(None))
        .order_by(CaseMaterialRow.id)
    )
    for row in rows:
        group = result.setdefault(row.test_case_id, {"case_id": row.test_case_id, "files": []})
        group["files"].append(describe(row))
    return result


def snapshot(db: Session, cases: Iterable[TestCaseRow]) -> dict:
    # 各版本继承用例时可能沿用编号。只有同一次 pytest 执行必须保证编号唯一。
    cases = list(cases)
    if len({c.code for c in cases}) != len(cases):
        raise ValueError("同一批次存在同编号的跨版本用例，请分批执行")
    groups = by_case(db, cases)
    return {c.code:groups[c.id] for c in cases if c.id in groups}


def filenames(group: dict | None) -> list[str]:
    return sorted(f["filename"] for f in (group or {}).get("files", []))


def prepare_files(root: Path, spec: dict) -> dict:
    """临时目录仅活到 pytest 结束。磁盘文件名使用修订 ID，保留原始名称用于查找。"""
    mapping = {}
    callbacks = {}
    with session_scope() as db:
        for code, group in spec.items():
            mapping[code] = {}
            for meta in group["files"]:
                # 按冻结的修订 ID 读取，即便排队期间已被替换，仍应使用原文件。先核对归属与元数据，再校验内容。
                row = db.get(CaseMaterialRow, meta["id"])
                if not row or row.test_case_id != group["case_id"] or describe(row) != meta:
                    raise ValueError("物料修订与执行快照不一致")
                data = row.content
                if hashlib.sha256(data).hexdigest() != row.digest:
                    raise ValueError(f"{code} 物料摘要校验失败")
                validate_file(row.filename, data)
                path = root / row.id / row.filename
                path.parent.mkdir(parents=True)
                path.write_bytes(data)
                mapping[code][row.filename] = str(path)
                if row.filename == "callback.json":
                    callbacks[code] = (row.test_case_id, json.loads(data))
    (root / "index.json").write_text(json.dumps(mapping), encoding="utf-8")
    return callbacks

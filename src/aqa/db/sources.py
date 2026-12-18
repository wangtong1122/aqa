"""版本包的存储约定。API 和沙箱可使用不同挂载点，数据库永远不保存绝对路径。"""

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.session import storage_root
from aqa.db.tables import SourceSnapshotRow, VersionRow
from aqa.ingest.source_zip import compare_sources


def snapshot_root(snapshot_id: str) -> Path:
    return storage_root() / "_sources" / snapshot_id


def version_sources(db: Session, project_id: str, version_id: str) -> list[SourceSnapshotRow]:
    return list(
        db.scalars(
            select(SourceSnapshotRow)
            .join(VersionRow)
            .where(VersionRow.project_id == project_id, VersionRow.id == version_id)
            .order_by(SourceSnapshotRow.name)
        )
    )


def write_manifest(db: Session, version: VersionRow, name: str, folder: Path, hashes: dict[str, str]) -> dict:
    """选择创建时间更早的最近同名仓。写入时固定比较对象，后补版本不改变历史结果。"""
    previous = db.execute(
        select(SourceSnapshotRow, VersionRow.name)
        .join(VersionRow)
        .where(
            VersionRow.project_id == version.project_id,
            VersionRow.created_at < version.created_at,
            SourceSnapshotRow.name == name,
        )
        .order_by(VersionRow.created_at.desc(), VersionRow.id)
        .limit(1)
    ).first()
    before = {}
    if previous:
        path = snapshot_root(previous[0].id) / "hashes.json"
        before = json.loads(path.read_text(encoding="utf-8"))

    changes = compare_sources(before, hashes)
    for key, data in (("hashes", hashes), ("changes", changes)):
        (folder / f"{key}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return {
        "base_version": previous[1] if previous else None,
        "base_snapshot_id": previous[0].id if previous else None,
        **{kind: len(paths) for kind, paths in changes.items()},
    }

"""版本包的存储约定。API 和沙箱可使用不同挂载点，数据库永远不保存绝对路径。"""

import hashlib
import json
import logging
import shutil
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.session import storage_root
from aqa.db.tables import ProjectRow, SourceSnapshotRow, VersionRow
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
        "content_hash": hashlib.sha256(json.dumps([name,hashes],sort_keys=True).encode()).hexdigest(),
        "base_version": previous[1] if previous else None,
        "base_snapshot_id": previous[0].id if previous else None,
        **{kind: len(paths) for kind, paths in changes.items()},
    }


def with_version_sources(db: Session, project_id: str, version_id: str, repos: list[dict]) -> list[dict]:
    """同名快照覆盖项目路径，保留入口绑定。缺失共享盘时显式失败，防止误测默认分支。"""
    sources = version_sources(db, project_id, version_id)
    by_name = {r["name"].casefold(): r for r in repos}
    names = {s.name.casefold() for s in sources}
    result = [r for r in repos if r["name"].casefold() not in names]
    for source in sources:
        folder = snapshot_root(source.id)
        path = folder / "repo" / source.name
        if not path.is_dir():
            raise FileNotFoundError(f"源码包 {source.name} 未挂载，请核查 AQA_STORAGE_DIR 共享存储")
        defaults = by_name.get(source.name.casefold(), {})
        result.append(
            {
                "name": source.name,
                "repo_type": defaults.get("repo_type", "fullstack"),
                "surface_code": defaults.get("surface_code", ""),
                "docs_dir": defaults.get("docs_dir", "docs"),
                "branch": "",
                "local_path": str(path),
                "git_url": "",
                "description": f"版本源码包 {source.filename}",
                "snapshot_id": source.id,
                "comparison": source.comparison,
            }
        )
    return result


def source_changes(snapshot_id: str) -> dict[str, list[str]]:
    from aqa.coordination.artifacts import read_index
    return read_index(snapshot_root(snapshot_id), "changes.json")


def delete_with_snapshots(db: Session, owner: ProjectRow | VersionRow) -> None:
    """先由数据库确认删除，再清理对应快照。新版本保有自己的差异清单。"""
    query = select(SourceSnapshotRow.id)
    if isinstance(owner, VersionRow):
        query = query.where(SourceSnapshotRow.version_id == owner.id)
    else:
        query = query.join(VersionRow).where(VersionRow.project_id == owner.id)
    folders = [snapshot_root(str(UUID(key))) for key in db.scalars(query)]
    db.delete(owner)
    db.commit()

    for folder in folders:
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            continue
        except OSError:
            # 删除已提交，不能让用户误认事务回滚并重复操作。
            logging.getLogger(__name__).exception("请手动回收未清理的源码目录 %s", folder)

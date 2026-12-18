"""上传和查看当前子版本的源码包。"""

import shutil
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import assert_writable_version, get_version
from aqa.common import safe_upload_filename
from aqa.db.session import get_session
from aqa.db.sources import snapshot_root, version_sources, write_manifest
from aqa.db.tables import AgentTaskRow, SourceSnapshotRow, UserRow
from aqa.ingest.source_zip import unpack_sources

router = APIRouter(prefix="/projects/{project_id}/versions/{version_id}/sources", tags=["Sources"])


def _view(row: SourceSnapshotRow) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "filename": row.filename,
        "file_count": row.file_count,
        "comparison": row.comparison,
        "created_at": row.created_at,
        "created_by": row.created_by,
    }


@router.get("")
def list_sources(
    project_id: str,
    version_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> list[dict]:
    assert_project_access(db, user, project_id)
    get_version(db, project_id, version_id)
    return [_view(row) for row in version_sources(db, project_id, version_id)]


@router.post("", status_code=201)
def upload_source(
    project_id: str,
    version_id: str,
    bg: BackgroundTasks,
    file: UploadFile,
    name: str = Form(pattern=r"^[a-zA-Z0-9一-龥][a-zA-Z0-9一-龥_.-]{0,63}$"),
    user: UserRow = Depends(require_qa),
    db: Session = Depends(get_session),
) -> dict:
    assert_project_access(db, user, project_id)
    version = assert_writable_version(db, project_id, version_id)
    if version.status != "active":
        raise HTTPException(409, "只能向进行中的版本上传源码")
    filename = safe_upload_filename(file.filename or "")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(400, "请选择 ZIP 源码包")
    # 每次请求独占新目录。仅数据库提交成功后任务才可发现，重复提交交给唯一约束仲裁。
    snapshot_id = str(uuid4())
    folder = snapshot_root(snapshot_id)
    folder.mkdir(parents=True)
    committed = False
    try:
        hashes = unpack_sources(file.file, folder / "repo" / name, folder)
        comparison = write_manifest(db, version, name, folder, hashes)
        row = SourceSnapshotRow(
            id=snapshot_id,
            version_id=version_id,
            name=name,
            filename=filename[:255],
            created_by=user.username,
            file_count=len(hashes),
            comparison=comparison,
        )
        db.add(row)
        if (folder / "roots.json").exists():
            from aqa.coordination.queue import enqueue, mode
            from aqa.ingest.history import index_snapshot

            row.comparison = {**comparison, "history": "pending"}
            if mode() == "local":
                bg.add_task(index_snapshot, snapshot_id)
            else:
                task = AgentTaskRow(
                    project_id=project_id,
                    version_id=version_id,
                    workflow="source_index",
                    payload={"snapshot_id": snapshot_id},
                    created_by=user.username,
                )
                db.add(task)
                enqueue(db, task)
        elif (folder / "history_failed").exists():
            row.comparison = {**comparison, "history": "failed"}
        db.commit()
        committed = True
        return _view(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "该版本已有同名源码包，请在新子版本上传修订版") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "无法写入或读取源码快照，请检查共享存储") from exc
    finally:
        if not committed:
            shutil.rmtree(folder, ignore_errors=True)


@router.get("/{snapshot_id}/history")
def list_history(
    project_id: str,
    version_id: str,
    snapshot_id: str,
    user: UserRow = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    from aqa.coordination.artifacts import read_index

    assert_project_access(db, user, project_id)
    get_version(db, project_id, version_id)
    row = db.get(SourceSnapshotRow, snapshot_id)
    if not row or row.version_id != version_id:
        raise HTTPException(404, "源码包不存在")
    state = row.comparison.get("history", "absent")
    if state not in {"ready", "partial"}:
        return {"state": state, "repos": []}
    try:
        return {"state": state, "repos": read_index(snapshot_root(row.id), "history.json")}
    except (OSError, ValueError) as exc:
        raise HTTPException(503, "历史摘要不可用，请检查共享存储") from exc

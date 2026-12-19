"""项目内的用例附件。历史修订可下载，上传同名文件会切换生效修订。"""

from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Response, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.api.version_scope import assert_writable_version, get_version
from aqa.db.session import get_session
from aqa.db.tables import CaseMaterialRow, TestCaseRow, UserRow
from aqa.materials import MAX_FILE, describe, validate_file

router = APIRouter(
    prefix="/projects/{project_id}/versions/{version_id}/test-cases/{case_id}", tags=["测试物料"]
)


def _case(db, user, project_id, version_id, case_id, *, write=False):
    assert_project_access(db, user, project_id)
    version = (assert_writable_version if write else get_version)(db, project_id, version_id)
    if write and version.status != "active":
        raise HTTPException(409, "已发布或归档的版本不能更新物料")
    case = db.get(TestCaseRow, case_id, with_for_update=write)
    if not case or case.project_id != project_id or case.version_id != version_id:
        raise HTTPException(404, "用例不存在")
    return case


@router.get("/materials")
def list_files(
    project_id: str,
    version_id: str,
    case_id: str,
    db: Session = Depends(get_session),
    user: UserRow = Depends(get_current_user),
):
    _case(db, user, project_id, version_id, case_id)
    rows = db.scalars(
        select(CaseMaterialRow)
        .where(CaseMaterialRow.test_case_id == case_id)
        .order_by(CaseMaterialRow.created_at.desc(), CaseMaterialRow.id.desc())
    )
    return [
        {
            **describe(row),
            "created_by": row.created_by,
            "created_at": row.created_at,
            "retired_at": row.retired_at,
        }
        for row in rows
    ]


@router.post("/materials")
def upload(
    project_id: str,
    version_id: str,
    case_id: str,
    file: UploadFile,
    note: str = Form("", max_length=500),
    db: Session = Depends(get_session),
    user: UserRow = Depends(require_qa),
):
    name = file.filename or ""
    # 多读一个字节，区分刚好达到上限与被截断的超限文件。
    data = file.file.read(MAX_FILE + 1)
    try:
        validate_file(name, data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _case(db, user, project_id, version_id, case_id, write=True)
    rows = db.scalars(
        select(CaseMaterialRow)
        .where(CaseMaterialRow.test_case_id == case_id, CaseMaterialRow.retired_at.is_(None))
        .with_for_update()
    ).all()
    digest = sha256(data).hexdigest()
    # 同名替换保留旧修订供历史执行读取。完全相同的重试复用原记录，不消耗新的修订 ID。
    for old in rows:
        if old.filename.casefold() == name.casefold():
            if old.filename == name and old.digest == digest and old.note == note:
                return describe(old)
            old.retired_at = datetime.now(UTC)
    # 先排除被替换的旧修订再计算配额，允许已满额的用例等量替换文件。
    active = [row for row in rows if not row.retired_at]
    if len(active) >= 16 or sum(row.size for row in active) + len(data) > 32 * 1024 * 1024:
        raise HTTPException(413, "每条用例最多 16 份生效物料，合计 32 MiB")
    row = CaseMaterialRow(
        test_case_id=case_id,
        filename=name,
        note=note,
        size=len(data),
        digest=digest,
        content=data,
        created_by=user.username,
    )
    db.add(row)
    db.flush()
    result = describe(row)
    db.commit()
    return result


@router.get("/materials/{file_id}")
def download(
    project_id: str,
    version_id: str,
    case_id: str,
    file_id: str,
    db: Session = Depends(get_session),
    user: UserRow = Depends(get_current_user),
):
    _case(db, user, project_id, version_id, case_id)
    row = db.get(CaseMaterialRow, file_id)
    if not row or row.test_case_id != case_id:
        raise HTTPException(404, "物料不存在")
    return Response(
        row.content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row.filename),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/materials/{file_id}")
def retire(
    project_id: str,
    version_id: str,
    case_id: str,
    file_id: str,
    db: Session = Depends(get_session),
    user: UserRow = Depends(require_qa),
):
    _case(db, user, project_id, version_id, case_id, write=True)
    row = db.get(CaseMaterialRow, file_id, with_for_update=True)
    if not row or row.test_case_id != case_id or row.retired_at:
        raise HTTPException(404, "未找到生效物料")
    row.retired_at = datetime.now(UTC)
    db.commit()
    return {"ok": True}


@router.get("/callbacks")
def callbacks(
    project_id: str,
    version_id: str,
    case_id: str,
    db: Session = Depends(get_session),
    user: UserRow = Depends(get_current_user),
):
    import os

    from aqa.db.tables import CallbackTicketRow

    _case(db, user, project_id, version_id, case_id)
    rows = db.scalars(
        select(CallbackTicketRow)
        .where(CallbackTicketRow.test_case_id == case_id)
        .order_by(CallbackTicketRow.created_at.desc())
        .limit(30)
    )
    # 状态在查询时推算，等待中的记录即使还没被清理，也要及时向页面显示过期。
    return {
        "enabled": bool(
            os.getenv("AQA_CALLBACK_BASE_URL")
            and len(os.getenv("AQA_CALLBACK_SIGNING_KEY", "")) >= 32
            and os.getenv("AQA_SECRET_KEY")
        ),
        "events": [
            {
                "id": row.id,
                "execution_id": row.execution_id,
                "status": "expired"
                if row.status == "waiting" and row.expires_at <= datetime.now(UTC)
                else row.status,
                "created_at": row.created_at,
                "expires_at": row.expires_at,
                "received_at": row.received_at,
            }
            for row in rows
        ],
    }

"""按项目授权读写技能。整组保存，避免批量设置只生效一半。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.db.session import get_session
from aqa.db.tables import ProjectRow, SkillRevisionRow, UserRow
from aqa.project_skills import SkillSet

router = APIRouter(prefix="/projects/{project_id}/skills", tags=["Project skills"])


class SkillEdit(SkillSet):
    revision: str = Field(pattern="^[a-f0-9]{64}$")


def _view(project: ProjectRow) -> dict:
    config = SkillSet(skills=project.agent_skills or [])
    return {"revision": config.fingerprint, "skills": config.skills}


@router.get("")
def list_skills(
    project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)
) -> dict:
    return _view(assert_project_access(db, user, project_id))


@router.put("")
def save_skills(
    project_id: str, body: SkillEdit, user: UserRow = Depends(require_qa), db: Session = Depends(get_session)
) -> dict:
    assert_project_access(db, user, project_id)
    # 权限检查已经加载过项目。加锁后强制刷新会话中的对象，才能用最新修订号检测并发编辑。
    project = db.scalars(
        select(ProjectRow)
        .where(ProjectRow.id == project_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    if _view(project)["revision"] != body.revision:
        raise HTTPException(409, "其他人已更新项目技能，请保留当前草稿，重新加载后合并")
    # 归档的是即将被替换的整组技能，恢复历史版本时也沿用同一保存流程。
    db.add(
        SkillRevisionRow(project_id=project_id, skills=project.agent_skills or [], replaced_by=user.username)
    )
    project.agent_skills = [skill.model_dump() for skill in body.skills]
    db.commit()
    return _view(project)


@router.get("/history")
def history(project_id: str, user: UserRow = Depends(get_current_user), db: Session = Depends(get_session)):
    assert_project_access(db, user, project_id)
    return db.scalars(
        select(SkillRevisionRow)
        .filter_by(project_id=project_id)
        .order_by(SkillRevisionRow.created_at.desc())
        .limit(20)
    ).all()

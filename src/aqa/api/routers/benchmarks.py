"""固定样本对照评测走普通智能体队列，计入项目并发额度与模型用量。"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.api.deps import assert_project_access, get_current_user, require_qa
from aqa.config import load_models
from aqa.coordination.dedup import ensure_task_available
from aqa.coordination.queue import enqueue_many
from aqa.db.session import get_session
from aqa.db.tables import AgentTaskRow, UserRow
from aqa.workflows.benchmark import Comparison

router = APIRouter(prefix="/projects/{project_id}/benchmarks", tags=["评测"])


@router.get("")
def comparisons(
    project_id: str, db: Session = Depends(get_session), user: UserRow = Depends(get_current_user)
):
    assert_project_access(db, user, project_id)
    rows = db.scalars(
        select(AgentTaskRow)
        .filter_by(project_id=project_id, workflow="benchmark")
        .order_by(AgentTaskRow.started_at.desc())
        .limit(15)
    )
    return {
        "models": sorted(load_models().models),
        "runs": [
            {"id": r.id, "started_at": r.started_at, "status": r.status, "result": r.result, "error": r.error}
            for r in rows
        ],
    }


@router.post("")
def start_comparison(
    project_id: str,
    body: Comparison,
    db: Session = Depends(get_session),
    user: UserRow = Depends(require_qa),
):
    assert_project_access(db, user, project_id)
    models = load_models().models
    if any(arm.model not in models for arm in body.arms):
        raise HTTPException(422, "请选择已配置的模型")
    task = AgentTaskRow(
        project_id=project_id,
        workflow="benchmark",
        payload=body.model_dump(),
        created_by=user.username,
    )
    ensure_task_available(db, task)
    db.add(task)
    enqueue_many(db, task)
    db.commit()
    return {"task_id": task.id}

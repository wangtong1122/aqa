"""一次 SDK 会话记一次成本，避免全自动主任务重复累计子任务用量。"""

import logging

from sqlalchemy.exc import SQLAlchemyError

from aqa.db.session import session_scope
from aqa.db.tables import ProjectRow, UsageRow


def record_usage(task, result, tokens, versions):
    try:
        # 会话结束后的用量单独提交，统计写入失败不应把已完成的业务任务改判为失败。
        with session_scope() as db:
            if db.get(ProjectRow, task.project.id):
                db.add(
                    UsageRow(
                        project_id=task.project.id,
                        task_id=task.task_id,
                        model=result.model,
                        workflow=task.workflow,
                        tokens=tokens,
                        cost_usd=result.total_cost_usd,
                        duration_ms=result.duration_ms,
                        versions=versions,
                        status=result.status,
                    )
                )
    except SQLAlchemyError:
        logging.getLogger(__name__).warning("用量未入库，保留会话摘要以便核对")

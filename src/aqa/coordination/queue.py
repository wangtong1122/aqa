"""任务入队与原子领取。进程退出后，数据库保留领取轮次和最后一次心跳。"""

import socket
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, AttemptRow, OutboxRow, QuotaRow


def enqueue_many(db, *tasks):
    """一次刷新业务记录以获得主键，入队和业务变更由调用者在同一事务提交。"""
    rows = [task for task in tasks if task is not None]
    if not rows:
        return
    for task in rows:
        task.status = "queued"
    db.flush()
    db.add_all(OutboxRow(task_id=task.id) for task in rows)


def enqueue(db, task):
    enqueue_many(db, task)


def submit(db, *tasks):
    """兼容需要立即提交的旧调用方。新业务使用 enqueue_many 并显式提交。"""
    enqueue_many(db, *tasks)
    db.commit()


def limit(db, scope, default):
    row = db.get(QuotaRow, scope)
    return row.capacity if row else default


def claim(task_id, generation):
    """通过数据库行锁串行计算额度并领取到期任务。"""
    with session_scope() as db:
        # 全局配额行是并发仲裁点，MySQL 事务首次快照读必须在获取锁之后。
        quota = db.scalars(select(QuotaRow).filter_by(scope="global").with_for_update()).one()
        item = db.get(OutboxRow, task_id, with_for_update=True)
        now = datetime.now(UTC)
        # due 返回的是候选快照。等到拿到行锁时，任务可能已经被其他 Worker 领取或重新排队。
        if not item or item.generation != generation or item.state != "pending" or item.ready_at > now:
            return False
        task = db.get(AgentTaskRow, task_id, with_for_update=True)
        if task.status != "queued":
            item.state = "done"
            return False
        active = db.execute(
            select(AgentTaskRow.project_id, AgentTaskRow.model)
            .join(OutboxRow)
            .where(OutboxRow.state == "leased", AgentTaskRow.status == "running")
        ).all()
        busy = (
            len(active) >= quota.capacity
            or sum(p == task.project_id for p, _ in active) >= limit(db, "project:" + task.project_id, 2)
            or sum(m == task.model for _, m in active)
            >= limit(db, "model:" + (task.model or "default"), quota.capacity)
        )
        if busy:
            # 等待额度只推进轮次并延后可领取时间，尚未实际执行，不生成尝试记录。
            item.state = "pending"
            item.generation += 1
            item.ready_at = now + timedelta(seconds=min(10, generation))
            item.error = "等待并发额度"
            return False
        item.state = "leased"
        item.error = ""
        item.ready_at = now + timedelta(seconds=60)
        task.status = "running"
        task.started_at = now
        db.add(AttemptRow(task_id=task_id, generation=generation, worker=socket.gethostname()[:128]))
        return True


def heartbeat(task_id, generation):
    with session_scope() as db:
        row = db.get(OutboxRow, task_id, with_for_update=True)
        # 旧 Worker 的迟到心跳不能延长新一轮的租约。
        if not row or row.generation != generation or row.state != "leased":
            return False
        if db.get(AgentTaskRow, task_id).status != "running":
            row.state = "done"
            return False
        now = datetime.now(UTC)
        db.get(AttemptRow, (task_id, generation)).heartbeat = now
        row.ready_at = now + timedelta(seconds=60)
        return True


def due(state):
    with session_scope() as db:
        # ready_at 对 pending 表示最早领取时间，对 leased 表示租约到期时间。
        return db.execute(
            select(OutboxRow.task_id, OutboxRow.generation)
            .where(OutboxRow.state == state, OutboxRow.ready_at <= datetime.now(UTC))
            .order_by(OutboxRow.ready_at)
            .limit(32)
        ).all()

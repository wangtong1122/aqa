"""任务入队与原子领取。进程退出后，数据库保留投递轮次和最后一次心跳。"""

import asyncio
import os
import socket
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from aqa.coordination.events import cache
from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, AttemptRow, OutboxRow, QuotaRow


def mode():
    value = os.getenv("AQA_QUEUE", "local")
    if value not in ("local", "mysql", "rocketmq"):
        raise ValueError("AQA_QUEUE 必须为 local、mysql 或 rocketmq")
    return value


def enqueue(db, task):
    task.status = "queued"
    db.flush()
    db.add(OutboxRow(task_id=task.id))


def submit(db, bg, dispatch, *tasks):
    """所有顶层任务在原业务事务内登记。流水线内部的子任务仍由父任务管理。"""
    rows = [task for task in tasks if task is not None]
    local = mode() == "local"
    if not local:
        for task in rows:
            enqueue(db, task)
    db.commit()
    if local and bg is not None:
        for task in rows:
            bg.add_task(asyncio.run, dispatch(task.id))


def limit(db, scope, default):
    row = db.get(QuotaRow, scope)
    return row.capacity if row else default


def claim(task_id, generation):
    """短事务内串行计算额度。Redis 失联时暂停领取，已运行任务独立收尾。"""
    client = cache()
    if client is not None:
        client.ping()
    with session_scope() as db:
        # 全局配额行是并发仲裁点，MySQL 事务首次快照读必须在获取锁之后。
        quota = db.scalars(select(QuotaRow).filter_by(scope="global").with_for_update()).one()
        item = db.get(OutboxRow, task_id, with_for_update=True)
        if not item or item.generation != generation or item.state not in ("pending", "sending", "sent"):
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
        now = datetime.now(UTC)
        busy = (
            len(active) >= quota.capacity
            or sum(p == task.project_id for p, _ in active) >= limit(db, "project:" + task.project_id, 2)
            or sum(m == task.model for _, m in active)
            >= limit(db, "model:" + (task.model or "default"), quota.capacity)
        )
        if busy:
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
        if not row or row.generation != generation or row.state != "leased":
            return False
        if db.get(AgentTaskRow, task_id).status != "running":
            row.state = "done"
            return False
        now = datetime.now(UTC)
        db.get(AttemptRow, (task_id, generation)).heartbeat = now
        row.ready_at = now + timedelta(seconds=60)
        return True


def due(states):
    with session_scope() as db:
        return db.execute(
            select(OutboxRow.task_id, OutboxRow.generation)
            .where(OutboxRow.state.in_(states), OutboxRow.ready_at <= datetime.now(UTC))
            .order_by(OutboxRow.ready_at)
            .limit(32)
        ).all()


def publish(producer, tid, generation):
    from aqa.coordination import broker

    with session_scope() as db:
        row = db.get(OutboxRow, tid, with_for_update=True)
        if (
            not row
            or row.generation != generation
            or row.state not in ("pending", "sent", "sending")
            or row.ready_at > datetime.now(UTC)
        ):
            return
        task = db.get(AgentTaskRow, tid)
        if task.status != "queued":
            row.state = "done"
            return
        name = broker.topic(task.workflow)
        row.state = "sending"
        row.ready_at = datetime.now(UTC) + timedelta(seconds=60)
    # 网络调用不持有数据库锁。若消费者已领取，发送方不得覆盖租约。
    error = ""
    try:
        broker.send(producer, name, tid, generation)
    except Exception as exc:  # noqa: BLE001
        error = type(exc).__name__
    with session_scope() as db:
        row = db.get(OutboxRow, tid, with_for_update=True)
        if not row or row.state != "sending" or row.generation != generation:
            return
        row.error = error
        row.failures = row.failures + 1 if error else 0
        row.state = ("dead" if row.failures >= 5 else "pending") if error else "sent"
        row.ready_at = datetime.now(UTC) + timedelta(seconds=2**row.failures if error else 120)

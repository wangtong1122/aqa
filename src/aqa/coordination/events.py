"""事件正文只存 MySQL。Redis Stream 唤醒跨副本订阅者，掉线后凭数据库游标补读。"""

import asyncio
import json
import os

from sqlalchemy import select

from aqa.coordination.redis_client import cache, key
from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, TaskEventRow


def signal(channel):
    # 沙箱只写 MySQL 事件。API 的 SSE 循环每次超时都会按游标补读。
    if os.getenv("AQA_SANDBOX") == "1":
        return
    stream = key(channel)
    with cache().pipeline(transaction=False) as pipe:
        pipe.xadd(stream, {"changed": 1}, maxlen=128)
        pipe.expire(stream, 3600)
        pipe.execute()


def wait_for_change(task_id, offset):
    # 超时后按 MySQL 游标补读，覆盖事务提交晚于唤醒信号的情况。
    rows = cache().xread({key("task:" + task_id): offset}, block=650)
    return rows[0][1][-1][0] if rows else offset


def recent_with_cursor(db, task_id):
    """从同一次查询得到事件和游标，订阅时只需补读此后的更新。"""
    rows = db.execute(
        select(TaskEventRow.id, TaskEventRow.payload)
        .filter_by(task_id=task_id)
        .order_by(TaskEventRow.id.desc())
        .limit(500)
    ).all()
    # 倒序截取最新一页后按时间正序交付。续传要从这一页最大的事件 ID 开始。
    return [row.payload for row in reversed(rows)], rows[0].id if rows else 0


def recent(db, task_id):
    return recent_with_cursor(db, task_id)[0]


def read_page(task_id, cursor):
    with session_scope() as db:
        status = db.scalar(select(AgentTaskRow.status).where(AgentTaskRow.id == task_id))
        if not status:
            return [], "deleted"
        rows = db.execute(
            select(TaskEventRow.id, TaskEventRow.payload)
            .filter_by(task_id=task_id)
            .where(TaskEventRow.id > cursor)
            .order_by(TaskEventRow.id)
            .limit(200)
        ).all()
        return rows, status


async def stream(request, task_id):
    # cursor 是客户端已收到的数据库事件 ID。offset 只跟踪 Redis 唤醒消息，不能用于恢复正文。
    raw = request.headers.get("last-event-id", "")
    cursor = int(raw) if raw.isdigit() and len(raw) < 11 else 0
    offset = "$"
    previous_status = None
    while not await request.is_disconnected():
        rows, status = await asyncio.to_thread(read_page, task_id, cursor)
        if status in ("queued", "running") and status != previous_status:
            yield {"data": json.dumps({"type": "task_status", "status": status})}
            previous_status = status
        for cursor, ev in rows:
            yield {"id": str(cursor), "data": json.dumps(ev, ensure_ascii=False)}
        # 满页时可能还有积压事件，即使任务已结束也要先读完，再发送 done。
        if len(rows) == 200:
            continue
        if status not in ("running", "queued"):
            yield {"data": json.dumps({"type": "done", "status": status})}
            return
        offset = await asyncio.to_thread(wait_for_change, task_id, offset)


def recent_batch(db, task_ids):
    """任务面板只查一次历史。窗口内只排事件编号，取到每个任务最近记录后再读 JSON。"""
    from collections import defaultdict

    from sqlalchemy import func

    rows = defaultdict(list)
    if not task_ids:
        return rows
    ranked = (
        select(
            TaskEventRow.id,
            func.row_number()
            .over(partition_by=TaskEventRow.task_id, order_by=TaskEventRow.id.desc())
            .label("rn"),
        )
        .where(TaskEventRow.task_id.in_(task_ids))
        .subquery()
    )
    stmt = (
        select(TaskEventRow.task_id, TaskEventRow.payload)
        .join(ranked, ranked.c.id == TaskEventRow.id)
        .where(ranked.c.rn <= 500)
        .order_by(TaskEventRow.id)
    )
    for tid, payload in db.execute(stmt):
        rows[tid].append(payload)
    return rows

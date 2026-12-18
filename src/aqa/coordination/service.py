"""独立调度与消费进程。消息只负责唤醒，执行资格由数据库租约确定。"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from croniter import croniter
from dotenv import load_dotenv
from sqlalchemy import func, select

from aqa.coordination import broker
from aqa.coordination.queue import claim, due, enqueue, heartbeat, mode, publish
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AttemptRow,
    OutboxRow,
    ProjectMemberRow,
    ScheduleRow,
    UserRow,
    VersionRow,
)
from aqa.sandbox_driver.dispatcher import _fail_dispatch, dispatch_task, get_sandbox_driver

log = logging.getLogger(__name__)


def next_run(expr):
    if len(expr.split()) != 5:
        raise ValueError("需要五段 Cron 表达式")
    return croniter(expr, datetime.now(ZoneInfo("Asia/Shanghai"))).get_next(datetime).astimezone(UTC)


def schedule():
    with session_scope() as db:
        plans = db.scalars(
            select(ScheduleRow)
            .where(ScheduleRow.enabled.is_(True), ScheduleRow.next_run <= datetime.now(UTC))
            .with_for_update(skip_locked=True)
        ).all()
        for plan in plans:
            plan.next_run = next_run(plan.cron)
            version = db.get(VersionRow, plan.version_id)
            user = db.scalar(select(UserRow).filter_by(username=plan.created_by, is_active=True))
            role = user and db.scalar(
                select(ProjectMemberRow.role).filter_by(project_id=version.project_id, user_id=user.id)
            )
            if (
                not user
                or not (user.role == "admin" or (user.role == "qa" and role in ("owner", "qa")))
                or version.status != "active"
                or version.is_baseline
            ):
                plan.enabled = False
                plan.note = "版本或创建人权限变化，已暂停"
                continue
            if db.scalar(
                select(AgentTaskRow.id)
                .filter_by(project_id=version.project_id, workflow="full_auto")
                .where(AgentTaskRow.status.in_(["running", "queued"]))
            ):
                plan.note = "跳过重叠执行"
                continue
            task = AgentTaskRow(
                project_id=version.project_id,
                version_id=version.id,
                workflow="full_auto",
                payload={"schedule_id": plan.id, "created_by": plan.created_by},
                created_by=plan.created_by,
            )
            db.add(task)
            enqueue(db, task)
            plan.last_task = task.id
            plan.note = "已入队"


def is_active(task):
    """查询失败时抛出异常，避免把网络故障当作容器消失。"""
    if task.execution_mode == "docker":
        result = subprocess.run(
            ["docker", "ps", "-q", "--filter", f"label=aqa.task_id={task.id}"],
            capture_output=True,
            timeout=5,
            check=True,
        )
        return bool(result.stdout.strip())
    driver = get_sandbox_driver()
    ns, name = task.container_ref.split("/", 1)
    resp = httpx.get(
        f"{driver._api_base()}/apis/batch/v1/namespaces/{ns}/jobs/{name}",
        headers=driver._headers(),
        verify=driver._verify_ssl(),
        timeout=5,
    )
    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    status = resp.json().get("status", {})
    return not (status.get("succeeded") or status.get("failed"))


def recover(tid, gen):
    with session_scope() as db:
        task = db.get(AgentTaskRow, tid)
    alive = task and task.status == "running" and task.container_ref and is_active(task)
    with session_scope() as db:
        item = db.get(OutboxRow, tid, with_for_update=True)
        now = datetime.now(UTC)
        if not item or item.state != "leased" or item.generation != gen or item.ready_at > now:
            return
        task = db.get(AgentTaskRow, tid, with_for_update=True)
        attempt = db.get(AttemptRow, (tid, gen))
        if task.status != "running":
            item.state = "done"
        elif alive:
            item.ready_at = now + timedelta(seconds=30)
            attempt.note = "已接管监控，等待原沙箱结束"
        elif (
            not task.container_ref
            and db.scalar(select(func.count()).select_from(AttemptRow).filter_by(task_id=tid)) <= 3
        ):
            # 未持久化容器引用，执行器尚未触发外部操作。
            item.state = "pending"
            item.generation += 1
            task.status = "queued"
            attempt.note = "启动前中断，重新排队"
        else:
            attempt.note = "沙箱已消失，需核对执行结果"
            item.state = "done"
            from aqa.sandbox_driver.dispatcher import interrupt

            interrupt(db, task, "failed", attempt.note)


def render_report(tid, gen):
    from aqa.api.routers.cockpit_evolution import GenerateReportReq, build_report
    from aqa.db.tables import ProjectRow

    with session_scope() as db:
        task = db.get(AgentTaskRow, tid)
        project = db.get(ProjectRow, task.project_id)
        version = db.get(VersionRow, task.version_id)
        report = build_report(db, project, version, GenerateReportReq(**task.payload), task.created_by)
        # 报告与完成标记一次提交。旧租约、已取消或已完成任务不能重复写入。
        item = db.get(OutboxRow, tid, with_for_update=True)
        db.refresh(task, with_for_update=True)
        if item.generation != gen or task.status != "running":
            return
        db.add(report)
        db.flush()
        task.status = "completed"
        from aqa.db.tables import NotificationRow

        db.add(
            NotificationRow(
                project_id=task.project_id, recipient=task.created_by, message=f"报告已生成 · {report.title}"
            )
        )
        task.result = {"report_id": report.id}
        task.finished_at = datetime.now(UTC)


def run(tid, gen):
    async def execute():
        with session_scope() as db:
            task = db.get(AgentTaskRow, tid)
        if task.workflow == "report":
            await asyncio.to_thread(render_report, tid, gen)
            return
        if task.workflow == "source_index":
            from aqa.ingest.history import index_snapshot
            from aqa.workflows import finish_task

            state = await asyncio.to_thread(index_snapshot, task.payload["snapshot_id"])
            finish_task(tid, "completed" if state in {"partial", "ready"} else "failed", {"history": state})
            return
        work = asyncio.create_task(dispatch_task(tid, generation=gen))
        while not work.done():
            await asyncio.wait([work], timeout=15)
            if not work.done():
                from sqlalchemy.exc import SQLAlchemyError

                try:
                    await asyncio.to_thread(heartbeat, tid, gen)
                except SQLAlchemyError:
                    log.warning("暂时无法续租，保留运行中的沙箱 %s", tid)
        await work

    try:
        asyncio.run(execute())
    except Exception as exc:
        log.exception("执行中断 %s", tid)
        _fail_dispatch(tid, type(exc).__name__)
    heartbeat(tid, gen)


def handle_batch(client, pool, messages):
    """单条异常只影响该消息，其余任务仍可领取和确认。"""
    for msg in messages:
        try:
            body = json.loads(msg.body)
            tid, gen = body["task_id"], body["generation"]
            if claim(tid, gen):
                pool.submit(run, tid, gen)
            # 已领取的任务由租约恢复。重复、已取消或等待额度的消息也已由数据库处理。
            client.ack(msg)
        except Exception:
            log.exception("消费失败，未确认消息将重新投递")


def consume(client, pool):
    """SDK 每次 receive 只轮询一个主题。并行等待一轮主题，业务线程池只执行已领取的任务。"""
    with ThreadPoolExecutor(max_workers=len(broker.TOPICS), thread_name_prefix="long-poll") as polls:
        pending = {polls.submit(client.receive, 8, 30) for _ in broker.TOPICS}
        while True:
            ready, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in ready:
                try:
                    handle_batch(client, pool, future.result())
                except Exception:
                    log.exception("拉取消息失败，稍后重试")
                    time.sleep(1)
                pending.add(polls.submit(client.receive, 8, 30))


def main(role):
    load_dotenv()
    if role not in ("worker", "scheduler") or mode() == "local":
        raise SystemExit("设置 AQA_QUEUE=mysql 或 rocketmq，并选择 worker / scheduler")
    scheduler = role == "scheduler"
    if mode() == "rocketmq" and not (os.getenv("AQA_REDIS_URL") and os.getenv("AQA_PREFIX")):
        raise SystemExit("需要 Redis 和独立的 AQA_PREFIX")
    client = broker.connect(scheduler) if mode() == "rocketmq" else None
    try:
        with ThreadPoolExecutor(max_workers=32) as pool:
            if client and not scheduler:
                consume(client, pool)
                return
            last_cleanup = 0.0
            while True:
                try:
                    if scheduler:
                        if time.monotonic() - last_cleanup > 60:
                            from aqa.callbacks import expire_tickets

                            expire_tickets()
                            last_cleanup = time.monotonic()
                        schedule()
                        for pair in due(["leased"]):
                            try:
                                recover(*pair)
                            except (httpx.HTTPError, subprocess.SubprocessError, OSError):
                                log.exception("暂时无法查询沙箱 %s，保留原租约", pair[0])
                        if client:
                            for pair in due(["pending", "sent", "sending"]):
                                publish(client, *pair)
                        time.sleep(1)
                    else:
                        for tid, gen in due(["pending"]):
                            if claim(tid, gen):
                                pool.submit(run, tid, gen)
                        time.sleep(0.5)
                except Exception:
                    log.exception("调度暂时失败，稍后重试")
                    time.sleep(3)
    finally:
        if client:
            client.shutdown()


if __name__ == "__main__":
    main(sys.argv[1])

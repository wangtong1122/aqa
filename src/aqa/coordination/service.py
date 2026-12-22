"""各 Worker 从 MySQL 领取任务，其中一个 Worker 在后台调度并恢复过期租约。"""

import asyncio
import hashlib
import logging
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from croniter import croniter
from dotenv import load_dotenv
from sqlalchemy import func, select, text

from aqa.callbacks import expire_tickets
from aqa.config import aqa_home
from aqa.coordination.dedup import active_pipeline_id
from aqa.coordination.queue import claim, due, enqueue, heartbeat
from aqa.coordination.redis_client import cache, redis_environment
from aqa.db.session import get_engine, session_scope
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
    if len(expr) > 100 or len(expr.split()) != 5:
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
            # 先推进触发时间。若项目已有流水线，本次直接跳过，避免下一轮扫描反复补发。
            try:
                plan.next_run = next_run(plan.cron)
            except (ValueError, KeyError, OverflowError):
                # 存量计划可能无法再解析，避免整批事务回滚并阻断后续租约恢复。
                plan.enabled = False
                plan.note = "Cron 表达式无效，已暂停，请重新创建计划"
                continue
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
            if active_pipeline_id(db, version.project_id):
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
    # 容器状态查询可能较慢，放在加锁之前。随后重新核对轮次和到期时间，避免回收刚续租的任务。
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
        # 租约过期只说明心跳中断。原沙箱仍在执行时继续观察，重复派发可能重复写入被测系统。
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
            status = "completed" if state in {"partial", "ready"} else "failed"
            finish_task(tid, status, {"history": state}, generation=gen)
            return
        await dispatch_task(tid, generation=gen)

    async def run_with_heartbeat():
        # 报告和源码索引也可能超过租约时长，与沙箱任务使用相同的续租机制。
        work = asyncio.create_task(execute())
        while not work.done():
            await asyncio.wait([work], timeout=15)
            if not work.done():
                from sqlalchemy.exc import SQLAlchemyError

                try:
                    await asyncio.to_thread(heartbeat, tid, gen)
                except SQLAlchemyError:
                    log.warning("暂时无法续租，保留运行中的任务 %s", tid)
        await work

    try:
        asyncio.run(run_with_heartbeat())
    except Exception as exc:
        log.exception("执行中断 %s", tid)
        _fail_dispatch(tid, gen, type(exc).__name__)
    heartbeat(tid, gen)


def poll_tasks(pool):
    pending = due("pending")
    if pending:
        # Redis 故障期间保留 MySQL 待领取记录，避免领取后因无法发事件而失败。
        cache().ping()
    for tid, gen in pending:
        if claim(tid, gen):
            pool.submit(run, tid, gen)


def scheduler_lock_name(database: str) -> str:
    # MySQL 命名锁在整个实例内共享，名称最长 64 字符。
    return hashlib.sha256(f"aqa:scheduler:{database}".encode()).hexdigest()


def _schedule_while_leader(stop: threading.Event) -> None:
    engine = get_engine()
    mysql = engine.dialect.name == "mysql"
    with engine.connect() as conn:
        if mysql:
            params = {"name": scheduler_lock_name(engine.url.database)}
            acquired = conn.scalar(text("SELECT GET_LOCK(:name, 0)"), params)
            if acquired == 0:
                return
            if acquired != 1:
                raise RuntimeError("无法获取 MySQL 调度锁")
            # 命名锁绑定物理连接。脱离连接池后，退出上下文会断开连接并释放锁，
            # 即使调度中途出错也不会把持锁连接归还给其他任务。
            conn.detach()
        log.info("Worker 已接管定时计划、租约恢复和回调清理")
        next_cleanup = 0.0
        while not stop.is_set():
            if mysql and conn.scalar(text("SELECT IS_USED_LOCK(:name) = CONNECTION_ID()"), params) != 1:
                raise RuntimeError("已失去 MySQL 调度锁")
            if time.monotonic() >= next_cleanup:
                expire_tickets()
                next_cleanup = time.monotonic() + 60
            schedule()
            for pair in due("leased"):
                if stop.is_set():
                    return
                try:
                    recover(*pair)
                except (httpx.HTTPError, subprocess.SubprocessError, OSError):
                    log.exception("暂时无法查询沙箱 %s，保留原租约", pair[0])
            stop.wait(1)


def _scheduler_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _schedule_while_leader(stop)
        except Exception:
            log.exception("后台调度失败，稍后重新获取调度锁")
            stop.wait(3)
        else:
            stop.wait(1)


def main(role):
    if role != "worker":
        raise SystemExit("调度已合并到 Worker，请使用 python -m aqa.coordination.service worker")
    load_dotenv(aqa_home() / ".env")
    redis_environment()
    stop = threading.Event()
    scheduler = threading.Thread(target=_scheduler_loop, args=(stop,), name="scheduler")
    with ThreadPoolExecutor(max_workers=32) as pool:
        scheduler.start()
        try:
            while True:
                try:
                    poll_tasks(pool)
                    time.sleep(0.5)
                except Exception:
                    log.exception("任务领取失败，稍后重试")
                    time.sleep(3)
        finally:
            stop.set()
            scheduler.join()


if __name__ == "__main__":
    logging.basicConfig()
    log.setLevel(logging.INFO)
    logging.getLogger("aqa.sandbox_driver").setLevel(logging.INFO)
    main(sys.argv[1] if len(sys.argv) == 2 else None)

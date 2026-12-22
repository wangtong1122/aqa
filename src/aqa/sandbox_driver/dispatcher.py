"""统一任务派发器（docker | kubernetes）与沙箱内 worker 执行入口。

Worker 领取沙箱任务后调用 `dispatch_task(task_id, generation=...)`，通过对应 `SandboxDriver`
为该任务拉起一个**独立一次性容器 / Job Pod**，容器内执行 `aqa worker-exec --task-id <task_id>`，跑完自动销毁。
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.config import RuntimeSettings, normalize_workflow
from aqa.context.contracts import contract_scope
from aqa.db.model_configs import read_models
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    ExplorationSessionRow,
    OutboxRow,
    ProjectDatabaseRow,
    ProjectRow,
    SourceSnapshotRow,
    TestCaseRow,
    TestRunRow,
    VersionRow,
)
from aqa.db.utils import collect_project_repos, db_env_key
from aqa.sandbox_driver.access import RUNTIME_SETTINGS, project_secret, project_variable
from aqa.sandbox_driver.base import SUPPORTED_EXECUTION_MODES, SandboxConfig, SandboxDriver, TaskLaunchSpec
from aqa.sandbox_driver.docker_driver import DockerSandboxDriver
from aqa.sandbox_driver.k8s_driver import KubernetesSandboxDriver

log = logging.getLogger(__name__)
_driver_singleton: tuple[str, SandboxDriver] | None = None


def get_sandbox_driver(cfg: SandboxConfig | None = None) -> SandboxDriver:
    global _driver_singleton
    c = cfg or SandboxConfig()
    if _driver_singleton is None or _driver_singleton[0] != c.mode:
        if c.mode == "docker":
            drv: SandboxDriver = DockerSandboxDriver(c)
        elif c.mode == "kubernetes":
            drv = KubernetesSandboxDriver(c)
        else:
            raise ValueError(f"不支持的沙箱执行模式: {c.mode!r}，仅支持 docker 或 kubernetes")
        _driver_singleton = (c.mode, drv)
    return _driver_singleton[1]


def reset_sandbox_driver() -> None:
    global _driver_singleton
    _driver_singleton = None


def _build_launch_spec(db: Session, row: AgentTaskRow) -> TaskLaunchSpec:
    settings = RuntimeSettings()
    task_id = row.id
    models = read_models(db).model_dump_json(include={
        "providers": {"__all__": {"protocol", "type"}},
        "models": {"__all__": {"provider", "upstream_model", "model", "protocol", "supports_vision"}},
        "routes": True,
    })
    if row.workflow == "benchmark":
        # 盲测只使用内置本地业务样本，无需挂载项目仓库、业务凭据和只读库。
        env = {}
        if os.environ.get("AQA_TASK_TOKEN_SECRET"):
            env["AQA_TASK_TOKEN_SECRET"] = os.environ["AQA_TASK_TOKEN_SECRET"]
        return TaskLaunchSpec(task_id=task_id, project_id=row.project_id, workflow=row.workflow,
                              repo_paths=[], secret_env=env, proxy_url=settings.proxy_url, models=models)
    proj = db.get(ProjectRow, row.project_id)
    dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == row.project_id)).all()

    versions = {row.version_id} if row.version_id else set()
    payload = row.payload or {}
    if row.workflow == "full_auto" and not versions:
        from aqa.workflows.autopilot import _resolve_target_version
        row.version_id = _resolve_target_version(db, row.project_id, payload.get("version_id") or "").id
        versions.add(row.version_id)
    if row.workflow in {"script_generation", "test_execution", "case_review", "full_auto"} and payload.get("case_ids"):
        versions.update(db.scalars(select(TestCaseRow.version_id).where(
            TestCaseRow.project_id == row.project_id, TestCaseRow.id.in_(payload["case_ids"])
        )))
    sources = db.scalars(select(SourceSnapshotRow).join(VersionRow).where(
        VersionRow.project_id == row.project_id, VersionRow.id.in_(versions)
    )).all()
    # 源码包自带差异清单，比较不需要再挂载历史版本。
    overridden = {snap.name.casefold() for snap in sources} if len(versions) == 1 else set()
    repo_paths = [
        Path(r["local_path"]) for r in collect_project_repos(db, row.project_id)
        if r["local_path"] and r["name"].casefold() not in overridden
    ]
    secret_env = {k: os.environ[k] for k in RUNTIME_SETTINGS if os.getenv(k)}
    # 沙箱从 AQA 项目配置读取结构化账号，仅外部凭据需要 Worker 转发。
    for d in dbs:
        env_key = db_env_key(d)
        if not project_variable(env_key, row.project_id):
            raise ValueError("只读数据库必须使用 AQA_DB_<名称>_DSN")
        if not d.host and not d.dsn_encrypted and d.dsn_env and (value := project_secret(row.project_id, env_key)):
            secret_env[env_key] = value
    if proj and isinstance(proj.default_auth, dict):
        for k, v in (proj.default_auth.get("options") or {}).items():
            if k.endswith("_env") and isinstance(v, str) and v and (value := project_secret(row.project_id, v)):
                secret_env[v] = value

    return TaskLaunchSpec(
        task_id=task_id, project_id=row.project_id, workflow=row.workflow,
        repo_paths=repo_paths,
        snapshot_ids=[snap.id for snap in sources],
        models=models, secret_env=secret_env, proxy_url=settings.proxy_url,
    )


async def dispatch_task(task_id: str, *, generation: int) -> None:
    """核验 Worker 的 MySQL 租约后，按 AQA_EXECUTION_MODE 启动沙箱。"""
    from aqa.workflows import finish_task as _finish_task

    stage = "load_config"
    try:
        # 镜像配置、任务参数解析也可能失败，必须走同一套失败收尾逻辑。
        drv = get_sandbox_driver()
        stage = "check_lease"
        with session_scope() as db:
            lease = db.get(OutboxRow, task_id, with_for_update=True)
            if not lease or lease.state != "leased" or lease.generation != generation:
                log.info("跳过沙箱派发 task_id=%s generation=%s reason=stale_lease", task_id, generation)
                return
            row = db.get(AgentTaskRow, task_id, with_for_update=True)
            if not row or row.status != "running":
                log.info("跳过沙箱派发 task_id=%s generation=%s reason=task_inactive", task_id, generation)
                return
            stage = "build_spec"
            log.info("准备沙箱 task_id=%s generation=%s mode=%s workflow=%s", task_id, generation, drv.mode, row.workflow)
            spec = _build_launch_spec(db, row)
            # 启动前先提交可预测的容器引用。Worker 中途退出时，调度器据此查找原沙箱，避免重复执行。
            row.execution_mode = drv.mode
            if drv.mode == "docker":
                from aqa.sandbox_driver.docker_driver import _container_name

                row.container_ref = _container_name(task_id)
            elif drv.mode == "kubernetes":
                from aqa.sandbox_driver.k8s_driver import _job_name

                row.container_ref = f"{SandboxConfig().k8s_namespace}/{_job_name(task_id)}"

        stage = "run_task"
        ref = await drv.run_task(spec)
        stage = "save_ref"
        with session_scope() as db:
            row = db.get(AgentTaskRow, task_id)
            if row and not row.container_ref:
                row.container_ref = ref
    except asyncio.CancelledError:
        _finish_task(task_id, "cancelled", {}, error="任务已手动取消")
    except Exception as exc:  # noqa: BLE001
        log.error("沙箱派发失败 task_id=%s generation=%s stage=%s error=%s",
                  task_id, generation, stage, type(exc).__name__)
        _fail_dispatch(task_id, generation, f"{type(exc).__name__}: {exc}")


def interrupt(db, task, status, reason):
    """中断时同步业务记录。只允许结束仍活跃的任务，避免迟到的通知覆盖结果。"""
    from aqa.db.tables import NotificationRow, SourceSnapshotRow

    if task.status not in ("running", "queued"):
        return False
    task.status = status
    task.error = reason
    task.finished_at = datetime.now(UTC)
    payload = task.payload or {}
    if task.workflow in ("script_generation", "test_execution"):
        from sqlalchemy import update

        from aqa.db.tables import CallbackTicketRow

        # 中断后不再有脚本消费回调，关闭未消费的票据并清空已收到的正文。
        db.execute(update(CallbackTicketRow).where(
            CallbackTicketRow.task_id == task.id,
            CallbackTicketRow.status.in_(("waiting", "received")),
        ).values(status="closed", payload=""))
    if task.workflow == "full_auto":
        # 流水线共用一个沙箱，子任务没有单独的容器或租约。直接按父 ID 查，
        # 即使最后一次进度快照尚未写入，也能结束刚启动的并行分片。
        children = db.scalars(
            select(AgentTaskRow)
            .where(
                AgentTaskRow.project_id == task.project_id,
                AgentTaskRow.workflow != "full_auto",
                AgentTaskRow.status.in_(("running", "queued")),
                AgentTaskRow.payload["parent_task_id"].as_string() == task.id,
            )
            .order_by(AgentTaskRow.id)
            .with_for_update()
        ).all()
        for child in children:
            interrupt(db, child, status, reason)
    if task.workflow == "exploration" and payload.get("session_id"):
        session = db.get(ExplorationSessionRow, payload["session_id"], with_for_update=True)
        if session and session.task_id == task.id and session.status == "running":
            session.status = status
            session.error = reason
            session.finished_at = task.finished_at
    if task.workflow == "test_execution" and payload.get("run_id"):
        run = db.get(TestRunRow, payload["run_id"], with_for_update=True)
        if run and run.project_id == task.project_id and run.status in ("queued", "running"):
            run.status = status
            run.summary = {**(run.summary or {}), "note": reason}
            run.finished_at = task.finished_at
    if task.workflow == "source_index":
        snapshot = db.get(SourceSnapshotRow, payload["snapshot_id"], with_for_update=True)
        if snapshot and snapshot.comparison.get("history") == "pending":
            snapshot.comparison = {**snapshot.comparison, "history": "failed"}
    if task.created_by and not payload.get("parent_task_id"):
        db.add(
            NotificationRow(
                project_id=task.project_id,
                recipient=task.created_by,
                message=f"{task.workflow} · {task.id[:8]} · {status}",
            )
        )
    return True


def _fail_dispatch(task_id: str, generation: int, error: str) -> None:
    from aqa.workflows import event_bus

    with session_scope() as db:
        lease = db.get(OutboxRow, task_id, with_for_update=True)
        if not lease or lease.state != "leased" or lease.generation != generation:
            return
        task = db.get(AgentTaskRow, task_id, with_for_update=True)
        if not task or not interrupt(db, task, "failed", error):
            return
    event_bus.publish(f"task:{task_id}", {"type": "done", "status": "failed", "error": error})


async def cancel_dispatched_task(task_id: str) -> bool:
    """先撤销领取资格，避免 Worker 在任务取消后创建容器。"""
    from aqa.workflows import event_bus

    error = "任务已被用户手动终止"
    with session_scope() as db:
        lease = db.get(OutboxRow, task_id, with_for_update=True)
        row = db.get(AgentTaskRow, task_id, with_for_update=True)
        if not row:
            return False
        # 排队中取消时没有 Worker 执行清理；运行中的任务由索引器在 finally 中清理。
        queued_index = row.workflow == "source_index" and row.status == "queued"
        if not interrupt(db, row, "cancelled", error):
            return False
        if lease:
            lease.state = "done"
        mode = row.execution_mode
        ref = row.container_ref or ""
        row.result = {**(row.result or {}), "container_ref": ref, "stopped": False}
    if queued_index:
        from aqa.ingest.history import discard_objects

        await asyncio.to_thread(discard_objects, row.payload["snapshot_id"])
    # 先提交业务取消状态再请求销毁容器，避免等待驱动时持有行锁。停止是否成功单独记录。
    if ref and mode in SUPPORTED_EXECUTION_MODES:
        stopped = await get_sandbox_driver(SandboxConfig(mode=mode)).cancel_task(task_id, ref)
        with session_scope() as db:
            row = db.get(AgentTaskRow, task_id)
            if row:
                row.result = {**(row.result or {}), "container_ref": ref, "stopped": stopped}
                if not stopped:
                    row.error = error + "，未确认容器退出，请检查沙箱状态"
    event_bus.publish(f"task:{task_id}", {"type": "done", "status": "cancelled", "error": error})
    return True


async def execute_task_in_process(task_id: str) -> None:
    """同一次派发的所有阶段共享短期文档缓存，任务退出后释放。"""
    with contract_scope():
        await _execute_workflow(task_id)


async def _execute_workflow(task_id: str) -> None:
    from aqa.workflows import (
        run_case_design,
        run_case_review,
        run_exploration,
        run_full_auto_pipeline,
        run_imported_case_design,
        run_rule_extraction,
        run_script_generation,
        run_test_execution,
    )

    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if not row:
            raise KeyError(f"任务不存在: {task_id}")
        if row.status != "running":
            log.warning("沙箱跳过任务 task_id=%s status=%s", task_id, row.status)
            return
        if os.getenv("AQA_SANDBOX") == "1" and (
            row.id != os.getenv("AQA_SANDBOX_TASK_ID") or row.project_id != os.getenv("AQA_SANDBOX_PROJECT_ID")
        ):
            raise PermissionError("任务或项目与沙箱授权不匹配")
        wf = normalize_workflow(row.workflow)
        pid = row.project_id
        vid = row.version_id or ""
        model = row.model or None
        p = dict(row.payload or {})

    log.info("沙箱开始执行 task_id=%s project=%s workflow=%s", task_id, pid, wf)
    if wf == "rule_extraction":
        await run_rule_extraction(task_id, pid, p.get("knowledge_doc_ids") or [], bool(p.get("scan_repos", True)), model)
    elif wf == "case_design":
        await run_case_design(
            task_id, pid, vid, p.get("requirement_id") or None,
            p.get("dimensions") or ["functional", "ux", "unit", "security", "integration"],
            int(p.get("target") or 0), model,
            custom_prompt=str(p.get("custom_prompt") or ""),
            enable_kb_sharding=bool(p.get("enable_kb_sharding", True)),
            defer_review=bool(p.get("defer_review", False)),
            case_design_concurrency=p.get("case_design_concurrency"),
        )
    elif wf == "case_import":
        await run_imported_case_design(
            task_id,
            pid,
            vid,
            str(p.get("batch_id") or ""),
            generation_mode=str(p.get("generation_mode") or "transform_and_enhance"),
            requirement_id=p.get("requirement_id") or None,
            legacy_to_req_id=dict(p.get("legacy_to_req_id") or {}),
            dimensions=p.get("dimensions") or ["functional", "ux", "unit", "security", "integration"],
            target=int(p.get("target") or 15),
            model=model,
            custom_prompt=str(p.get("custom_prompt") or ""),
        )
    elif wf == "case_review":
        await run_case_review(
            task_id, pid, vid, p.get("requirement_id") or None, p.get("checklist_id"),
            bool(p.get("auto_fix", False)), model, case_ids=p.get("case_ids"),
        )
    elif wf == "script_generation":
        await run_script_generation(task_id, pid, p.get("case_ids") or [], p.get("kind", "executable"), model)
    elif wf == "test_execution":
        await run_test_execution(
            task_id, pid, vid, p["run_id"], p.get("case_ids") or [], p.get("kind", "requirement"),
            bool(p.get("auto_diagnose", True)), model,
        )
    elif wf == "exploration":
        await run_exploration(task_id, p["session_id"], model)
    elif wf == "benchmark":
        from aqa.workflows.benchmark import evaluate

        await evaluate(task_id, pid, p)
    elif wf == "full_auto":
        await run_full_auto_pipeline(task_id, pid, vid, p, model)
    else:
        raise ValueError(f"未知工作流类型: {wf}")

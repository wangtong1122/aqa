"""统一任务派发器（local | docker | kubernetes）与沙箱内 worker 执行入口。

控制面所有 6 条工作流（规则提炼 / 用例设计 / 用例评审 / 脚本生成 / 测试执行 / 自主探索）统一调用 `dispatch_task(task_id)`：
- `local`：在当前控制面直接执行 `execute_task_in_process(task_id)`；
- `docker` / `kubernetes`：通过对应 `SandboxDriver` 为该任务拉起一个**独立一次性容器 / Job Pod**，
  容器内执行 `aqa worker-exec --task-id <task_id>`，跑完自动销毁。
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from aqa.config import RuntimeSettings, normalize_workflow
from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, ProjectDatabaseRow, ProjectRow
from aqa.db.utils import build_database_dsn, collect_project_repos, db_env_key
from aqa.sandbox_driver.base import SandboxConfig, SandboxDriver, TaskLaunchSpec
from aqa.sandbox_driver.docker_driver import DockerSandboxDriver
from aqa.sandbox_driver.k8s_driver import KubernetesSandboxDriver


class LocalSandboxDriver(SandboxDriver):
    mode = "local"

    def __init__(self, cfg: SandboxConfig) -> None:
        self.cfg = cfg
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    async def run_task(self, spec: TaskLaunchSpec) -> str:
        t = asyncio.current_task()
        if t:
            self._tasks[spec.task_id] = t
        try:
            await execute_task_in_process(spec.task_id)
        finally:
            self._tasks.pop(spec.task_id, None)
        return f"local-pid-{os.getpid()}"

    async def cancel_task(self, task_id: str, container_ref: str) -> bool:
        t = self._tasks.pop(task_id, None)
        if t and not t.done():
            t.cancel()
            return True
        return False

    def health(self) -> dict[str, Any]:
        return {
            "mode": "local", "healthy": True, "image": self.cfg.image,
            "active_tasks": len(self._tasks), "memory_limit": self.cfg.memory_limit,
            "cpu_limit": self.cfg.cpu_limit, "timeout_s": self.cfg.timeout_s,
            "note": "当前为本机进程隔离模式；设置 AQA_EXECUTION_MODE=docker 或 kubernetes 即可启用每任务独立一次性容器",
        }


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
            drv = LocalSandboxDriver(c)
        _driver_singleton = (c.mode, drv)
    return _driver_singleton[1]


def reset_sandbox_driver() -> None:
    global _driver_singleton
    _driver_singleton = None


def _build_launch_spec(task_id: str) -> TaskLaunchSpec:
    settings = RuntimeSettings()
    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if not row:
            raise KeyError(f"任务不存在: {task_id}")
        proj = db.get(ProjectRow, row.project_id)
        dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == row.project_id)).all()

        repo_paths = [Path(r["local_path"]) for r in collect_project_repos(db, row.project_id) if r["local_path"]]
        secret_env: dict[str, str] = {}
        for k in ("AQA_TASK_TOKEN_SECRET", "AQA_SECRET_KEY"):
            if os.environ.get(k):
                secret_env[k] = os.environ[k]
        # 项目只读库 DSN（支持地址/用户名/密码自动组装与旧 DSN）与自定义鉴权插件引用的 *_env 环境变量
        for d in dbs:
            env_key = db_env_key(d)
            resolved_dsn = build_database_dsn(d)
            if resolved_dsn:
                secret_env[env_key] = resolved_dsn
        if proj and isinstance(proj.default_auth, dict):
            for k, v in (proj.default_auth.get("options") or {}).items():
                if k.endswith("_env") and isinstance(v, str) and os.environ.get(v):
                    secret_env[v] = os.environ[v]

        return TaskLaunchSpec(
            task_id=task_id, project_id=row.project_id, workflow=row.workflow,
            repo_paths=repo_paths, secret_env=secret_env, proxy_url=settings.proxy_url,
        )


async def dispatch_task(task_id: str) -> None:
    """控制面统一调度入口：按 AQA_EXECUTION_MODE 派发到 local / docker / kubernetes。"""
    from aqa.workflows import finish_task as _finish_task

    drv = get_sandbox_driver()
    spec = _build_launch_spec(task_id)
    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if row:
            row.execution_mode = drv.mode
            if drv.mode == "local":
                row.container_ref = f"local-pid-{os.getpid()}"
            elif drv.mode == "docker":
                from aqa.sandbox_driver.docker_driver import _container_name

                row.container_ref = _container_name(task_id)
            elif drv.mode == "kubernetes":
                from aqa.sandbox_driver.k8s_driver import _job_name

                row.container_ref = f"{SandboxConfig().k8s_namespace}/{_job_name(task_id)}"

    try:
        ref = await drv.run_task(spec)
        with session_scope() as db:
            row = db.get(AgentTaskRow, task_id)
            if row and not row.container_ref:
                row.container_ref = ref
    except asyncio.CancelledError:
        _finish_task(task_id, "cancelled", {}, error="任务已手动取消")
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db:
            row = db.get(AgentTaskRow, task_id)
            if row and row.status == "running":
                row.status = "failed"
                row.error = f"{type(exc).__name__}: {exc}"
                row.finished_at = datetime.now(UTC)


async def cancel_dispatched_task(task_id: str) -> bool:
    """取消运行中的任务并销毁其一次性容器/Job。"""
    from aqa.workflows import finish_task as _finish_task

    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if not row:
            return False
        mode = row.execution_mode or SandboxConfig().mode
        ref = row.container_ref or ""

    drv = get_sandbox_driver(SandboxConfig(mode=mode))
    stopped = await drv.cancel_task(task_id, ref)
    _finish_task(task_id, "cancelled", {"container_ref": ref, "stopped": stopped}, error="任务已被用户手动终止并清理容器")
    return True


async def execute_task_in_process(task_id: str) -> None:
    """沙箱容器内（或 local 模式下）根据数据库中的 AgentTaskRow 执行具体工作流。"""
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
        wf = normalize_workflow(row.workflow)
        pid = row.project_id
        vid = row.version_id or ""
        model = row.model or None
        p = dict(row.payload or {})

    if wf == "rule_extraction":
        await run_rule_extraction(task_id, pid, p.get("knowledge_doc_ids") or [], bool(p.get("scan_repos", True)), model)
    elif wf == "case_design":
        await run_case_design(
            task_id, pid, vid, p.get("requirement_id") or None,
            p.get("dimensions") or ["functional", "ux", "unit", "security", "integration"],
            int(p.get("target") or 0), model,
            custom_prompt=str(p.get("custom_prompt") or ""),
            enable_kb_sharding=bool(p.get("enable_kb_sharding", True)),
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
    elif wf == "full_auto":
        await run_full_auto_pipeline(task_id, pid, vid, p, model)
    else:
        raise ValueError(f"未知工作流类型: {wf}")

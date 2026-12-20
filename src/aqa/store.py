"""运行期工作空间路径与短 ID 生成工具。

平台测试资产已全面持久化至 MySQL 数据库；本模块仅保留运行期临时产物目录管理
（pytest 执行证据 `runs/<RUN-ID>/`、Agent 会话目录 `sessions/<TASK-ID>/` 与原子写入）。
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from aqa.config import workspace_root
from aqa.models import RunRecord


def safe_segment(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
        raise ValueError("无效的沙箱路径标识")
    return value


def task_directory(project: str, task: str) -> Path:
    return workspace_root() / safe_segment(project) / "tasks" / safe_segment(task)


def context_cache(project: str) -> Path:
    if task := os.getenv("AQA_SANDBOX_TASK_ID"):
        return task_directory(project, task) / "context_cache"
    return workspace_root() / "context_cache" / safe_segment(project)


def run_directory(project: str, run: str) -> Path:
    """新批次 ID 包含所属沙箱 ID，旧批次仍使用原来的目录。"""
    safe_segment(run)
    scoped = re.fullmatch(r"RUN-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}--([a-zA-Z0-9][a-zA-Z0-9_-]*)", run)
    if scoped:
        return task_directory(project, scoped[1]) / "runs" / run
    return workspace_root() / safe_segment(project) / "runs" / run


def exploration_directory(session) -> Path:
    from aqa.db.session import storage_root

    task = (session.artifacts_meta or {}).get("sandbox_task_id")
    if task:
        return task_directory(session.project_id, task) / "explorations" / safe_segment(session.id)
    return (
        storage_root()
        / safe_segment(session.project_id)
        / safe_segment(session.version_id)
        / "explorations"
        / safe_segment(session.id)
    )


def new_id(prefix: str) -> str:
    """生成带时间戳与 6 位随机十六进制后缀的唯一短标识（如 `RUN-20261215-143000-a1b2c3`）。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    value = f"{prefix}-{stamp}-{os.urandom(3).hex()}"
    if prefix == "RUN" and (task := os.getenv("AQA_SANDBOX_TASK_ID")):
        return f"{value}--{safe_segment(task)}"
    return value


def _atomic_write(path: Path, text: str) -> None:
    """通过同目录临时文件 + `os.replace` 原子落盘，避免并发读到半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Store:
    """单个项目的运行期工作目录辅助类（对应 `workspace/<project>/`）。"""

    def __init__(self, project: str, root: Path | None = None):
        self.project = project
        self.use_index = root is None and not os.getenv("AQA_SANDBOX_TASK_ID")
        self.root = (root or workspace_root()) / project
        if root is None and (task := os.getenv("AQA_SANDBOX_TASK_ID")):
            if project != os.environ["AQA_SANDBOX_PROJECT_ID"]:
                raise PermissionError("沙箱工作目录与任务项目不匹配")
            self.root = task_directory(project, task)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, *parts: str) -> Path:
        """拼接项目工作目录下的子路径。"""
        if self.use_index and len(parts) >= 2 and parts[0] == "runs":
            return run_directory(self.project, parts[1]).joinpath(*parts[2:])
        return self.root.joinpath(*parts)

    def run_dir(self, run_id: str) -> Path:
        """返回（并自动创建）单次 pytest 执行目录。"""
        d = self.path("runs", run_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save_run(self, run: RunRecord) -> None:
        """将运行汇总 `RunRecord` 原子写入 `runs/<run_id>/run.json`。"""
        _atomic_write(self.run_dir(run.id) / "run.json", run.model_dump_json(indent=2))

    def get_run(self, run_id: str) -> RunRecord:
        """读取指定运行批次的 `run.json`。"""
        return RunRecord.model_validate_json(
            self.path("runs", run_id, "run.json").read_text(encoding="utf-8")
        )

    def session_dir(self, task_id: str) -> Path:
        """返回（并自动创建）单次 Agent 会话目录。"""
        d = self.path("sessions", task_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

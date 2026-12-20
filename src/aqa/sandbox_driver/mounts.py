"""Worker 在可信根目录下准备挂载。Docker 和 K8s 使用同一份目录清单。"""

import json
import os
from dataclasses import dataclass
from pathlib import Path

from aqa.config import workspace_root
from aqa.db.session import storage_root
from aqa.sandbox_driver.base import TaskLaunchSpec
from aqa.store import safe_segment


@dataclass(frozen=True)
class Mount:
    area: str
    relative: Path
    readonly: bool = True

    def prepare(self) -> Path:
        root = storage_root() if self.area == "storage" else workspace_root()
        root.mkdir(parents=True, exist_ok=True)
        directory = root
        for part in self.relative.parts:
            directory /= part
            if directory.is_symlink():
                raise ValueError("沙箱挂载路径不能包含符号链接")
            if self.relative.parts[0] != "_sources":
                directory.mkdir(exist_ok=True)
            if not directory.is_dir():
                raise FileNotFoundError(f"沙箱目录不存在: {directory}")
        return directory


def task_mounts(spec: TaskLaunchSpec) -> list[Mount]:
    pid, tid = safe_segment(spec.project_id), safe_segment(spec.task_id)
    if pid in {"context_cache", "storage", "_sources"}:
        raise ValueError("项目 ID 与保留目录冲突")
    result = [Mount("workspace", Path(pid, "tasks", tid), readonly=False)]
    if spec.workflow == "benchmark":
        return result
    result.append(Mount("storage", Path(pid)))
    for snapshot_id in sorted(set(spec.snapshot_ids)):
        result.append(Mount("storage", Path("_sources", safe_segment(snapshot_id))))
    return result


def local_repositories(spec: TaskLaunchSpec) -> list[Path]:
    """本机仓库必须由运维显式指派给项目，不能由项目配置任意指定宿主机路径。"""
    if not spec.repo_paths or spec.workflow == "benchmark":
        return []
    allowed = json.loads(os.getenv("AQA_SANDBOX_REPOS", "{}")).get(spec.project_id, [])
    if not isinstance(allowed, list):
        raise TypeError("AQA_SANDBOX_REPOS 需要按项目列出仓库绝对路径")
    roots = {Path(p).resolve() for p in allowed if isinstance(p, str) and Path(p).is_absolute()}
    paths = []
    for repo in spec.repo_paths:
        path = repo.resolve()
        if not path.is_dir():
            continue
        if (
            path not in roots
            or path != repo
            or path == Path("/")
            or ":" in str(path)
            or any(
                path.is_relative_to(root) or root.is_relative_to(path)
                for root in (storage_root(), workspace_root())
            )
        ):
            raise ValueError(
                f"本地仓库未获授权或与数据目录重叠，请核对 AQA_SANDBOX_REPOS ({spec.project_id})"
            )
        paths.append(path)
    return paths

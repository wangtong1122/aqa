"""Docker 一次性沙箱驱动：每任务起一个加固 `--rm` 容器，流式转发事件到 SSE，结束或取消自动销毁。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from aqa.config import aqa_home, config_dir, workspace_root
from aqa.db.session import database_url, storage_root
from aqa.sandbox_driver.base import EVENT_LINE_PREFIX, SandboxConfig, SandboxDriver, TaskLaunchSpec


def _container_name(task_id: str) -> str:
    clean = "".join(ch for ch in task_id.lower() if ch.isalnum())[:18]
    return f"aqa-task-{clean}"


def _rewrite_loopback(url: str) -> str:
    return (
        url.replace("://127.0.0.1", "://host.docker.internal")
        .replace("://localhost", "://host.docker.internal")
        .replace("@127.0.0.1", "@host.docker.internal")
        .replace("@localhost", "@host.docker.internal")
    )


def _docker_memory(limit: str) -> str:
    # 将 K8s 风格的 2Gi 转为 Docker 的 2g
    return limit.lower().replace("gi", "g").replace("mi", "m")


def _flush_sqlite_for_container(db_url: str) -> None:
    """若仍使用 SQLite 作为共享库，拉起容器前强制刷盘并退出 WAL，避免 macOS↔Linux 跨内核丢事务。"""
    if not db_url.startswith("sqlite:///"):
        return
    db_file = Path(db_url.removeprefix("sqlite:///")).resolve()
    if not db_file.exists():
        return
    with contextlib.suppress(sqlite3.Error):
        conn = sqlite3.connect(str(db_file), timeout=10)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
        finally:
            conn.close()


class DockerSandboxDriver(SandboxDriver):
    mode = "docker"

    def __init__(self, cfg: SandboxConfig) -> None:
        self.cfg = cfg
        self._active: dict[str, str] = {}  # task_id -> container_name

    def build_command(self, spec: TaskLaunchSpec) -> tuple[str, list[str]]:
        cname = _container_name(spec.task_id)
        root = aqa_home()
        ws = workspace_root()
        ws.mkdir(parents=True, exist_ok=True)
        st = storage_root()
        st.mkdir(parents=True, exist_ok=True)
        cfg_d = config_dir()

        db_url = database_url()
        if db_url.startswith("sqlite:///"):
            # 将本地 SQLite 文件所在目录挂载进容器内同一路径结构
            db_file = Path(db_url.removeprefix("sqlite:///")).resolve()
            try:
                rel = db_file.relative_to(ws)
                container_db_url = f"sqlite:////opt/aqa/workspace/{rel}"
            except ValueError:
                container_db_url = db_url
        else:
            container_db_url = _rewrite_loopback(db_url)

        proxy = _rewrite_loopback(spec.proxy_url or os.environ.get("AQA_PROXY_URL", "http://127.0.0.1:8790"))

        cmd = [
            "docker", "run", "--rm",
            "--name", cname,
            "--label", "aqa.managed=true",
            "--label", f"aqa.task_id={spec.task_id}",
            "--label", f"aqa.project={spec.project_id}",
            "--label", f"aqa.workflow={spec.workflow}",
            "--user", "10000:10000",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt", "no-new-privileges:true",
            "--memory", _docker_memory(self.cfg.memory_limit),
            "--cpus", str(self.cfg.cpu_limit),
            "--shm-size", "1g",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g",
            "--add-host", "host.docker.internal:host-gateway",
            "-v", f"{cfg_d}:/opt/aqa/config:ro",
            "-v", f"{ws}:/opt/aqa/workspace:rw",
            "-v", f"{st}:/opt/aqa/storage:rw",
            "-v", f"{root / 'skills'}:/opt/aqa/skills:ro",
        ]

        if (root / "src" / "aqa").is_dir():
            cmd += ["-v", f"{root / 'src'}:/opt/aqa/src:ro"]

        seen_repos: set[str] = set()
        for rp in spec.repo_paths:
            key = str(rp)
            if key not in seen_repos and rp.exists():
                seen_repos.add(key)
                cmd += ["-v", f"{rp}:{rp}:ro"]

        env_vars: dict[str, str] = {
            "AQA_HOME": "/opt/aqa",
            "AQA_CONFIG_DIR": "/opt/aqa/config",
            "AQA_WORKSPACE": "/opt/aqa/workspace",
            "AQA_STORAGE_DIR": "/opt/aqa/storage",
            "AQA_DATABASE_URL": container_db_url,
            "AQA_PROXY_URL": proxy,
            "AQA_REWRITE_LOCALHOST": "host.docker.internal",
            "AQA_SANDBOX": "1",
            "AQA_WORKER_STDOUT_EVENTS": "1",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
            "TZ": os.environ.get("TZ", "Asia/Shanghai"),
        }
        if (root / "src" / "aqa").is_dir():
            env_vars["PYTHONPATH"] = "/opt/aqa/src"
        for k, v in spec.secret_env.items():
            if v:
                env_vars[k] = _rewrite_loopback(v) if k.endswith("_DSN") else v
        for k, v in env_vars.items():
            cmd += ["-e", f"{k}={v}"]

        cmd += [self.cfg.image, "worker-exec", "--task-id", spec.task_id]
        return cname, cmd

    async def run_task(self, spec: TaskLaunchSpec) -> str:
        from aqa.workflows_db import emit_task_event, event_bus

        _flush_sqlite_for_container(database_url())
        cname, cmd = self.build_command(spec)
        self._active[spec.task_id] = cname
        emit_task_event(spec.task_id, "sandbox_started", f"已分配独立 Docker 沙箱容器 {cname}（镜像 {self.cfg.image}）",
                        {"container_ref": cname, "mode": "docker"})

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        tail_lines: list[str] = []
        timeout_s = self.cfg.timeout_s
        if spec.workflow == "full_auto":
            timeout_s = max(self.cfg.timeout_s, int(os.environ.get("AQA_AUTOPILOT_TIMEOUT_S", "7200")))
        try:
            async def _read_stream() -> None:
                if proc.stdout is None:
                    return
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line.startswith(EVENT_LINE_PREFIX):
                        with contextlib.suppress(json.JSONDecodeError):
                            ev = json.loads(line[len(EVENT_LINE_PREFIX) :])
                            event_bus.publish(f"task:{spec.task_id}", ev)
                    elif line:
                        tail_lines.append(line)
                        if len(tail_lines) > 40:
                            tail_lines.pop(0)

            await asyncio.wait_for(_read_stream(), timeout=timeout_s)
            rc = await proc.wait()
            if rc != 0:
                raise RuntimeError(f"沙箱容器 {cname} 异常退出（code={rc}）：{' | '.join(tail_lines[-5:])}")
        except TimeoutError as exc:
            await self.cancel_task(spec.task_id, cname)
            raise RuntimeError(f"沙箱容器 {cname} 执行超时（{timeout_s}s）并已销毁") from exc
        finally:
            self._active.pop(spec.task_id, None)
        return cname

    async def cancel_task(self, task_id: str, container_ref: str) -> bool:
        target = container_ref or self._active.get(task_id) or _container_name(task_id)
        self._active.pop(task_id, None)
        proc = await asyncio.create_subprocess_exec(
            "docker", "rm", "-f", target, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        return proc.returncode == 0

    def health(self) -> dict[str, Any]:
        ok = False
        version = ""
        image_ready = False
        err = ""
        try:
            r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=3, check=False)
            if r.returncode == 0:
                ok = True
                version = r.stdout.strip()
                img = subprocess.run(["docker", "image", "inspect", self.cfg.image], capture_output=True, text=True, timeout=3, check=False)
                image_ready = img.returncode == 0
            else:
                err = r.stderr.strip()[:200]
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        return {
            "mode": "docker", "healthy": ok and image_ready, "docker_daemon_ok": ok, "docker_version": version,
            "image": self.cfg.image, "image_ready": image_ready, "active_containers": len(self._active),
            "memory_limit": self.cfg.memory_limit, "cpu_limit": self.cfg.cpu_limit, "timeout_s": self.cfg.timeout_s,
            "error": err or ("" if image_ready else f"沙箱镜像 {self.cfg.image} 尚未构建，请运行 uv run aqa sandbox build"),
        }

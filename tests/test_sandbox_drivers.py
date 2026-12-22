"""每任务独立一次性沙箱驱动（Docker / Kubernetes）与运行态/取消接口测试。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aqa import sandbox_driver
from aqa.coordination.redis_client import cache, key
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import AgentTaskRow
from aqa.sandbox_driver import (
    DockerSandboxDriver,
    KubernetesSandboxDriver,
    SandboxConfig,
    TaskLaunchSpec,
    cancel_dispatched_task,
    get_sandbox_driver,
    reset_sandbox_driver,
)
from aqa.workflows import db_to_project_config
from tests.helpers import seed_demo_projects


def test_docker_driver_build_command_hardened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "demo-repo"
    monkeypatch.setenv("AQA_SANDBOX_REPOS", json.dumps({"finops": [str(repo)]}))
    repo.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(ws))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("AQA_DATABASE_URL", raising=False)
    monkeypatch.setenv("AQA_DATABASE_HOST", "127.0.0.1")
    monkeypatch.setenv("AQA_DATABASE_PORT", "3309")
    monkeypatch.setenv("AQA_DATABASE_USERNAME", "aqa")
    monkeypatch.setenv("AQA_DATABASE_NAME", "aqa_platform")
    monkeypatch.setenv("AQA_DATABASE_PASSWORD", "secret")
    (tmp_path / "config").mkdir()
    (tmp_path / "skills").mkdir()

    cfg = SandboxConfig(mode="docker", image="aqa-sandbox:test", memory_limit="2Gi", cpu_limit="2", timeout_s=600)
    drv = DockerSandboxDriver(cfg)
    spec = TaskLaunchSpec(
        task_id="task-abc123456789",
        project_id="finops",
        workflow="exploration",
        repo_paths=[repo],
        secret_env={"AQA_TASK_TOKEN_SECRET": "sec-123", "AQA_DB_MAIN_DSN": "mysql+pymysql://u:p@127.0.0.1:3306/app?charset=utf8mb4"},
        proxy_url="http://127.0.0.1:4810/proxy",
    )
    cname, cmd = drv.build_command(spec)

    assert cname.startswith("aqa-task-")
    assert cmd[:3] == ["docker", "run", "--rm"]
    assert "--user" in cmd and cmd[cmd.index("--user") + 1] == "10000:10000"
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "no-new-privileges:true" in cmd
    assert cmd[cmd.index("--memory") + 1] == "2g"
    assert cmd[cmd.index("--cpus") + 1] == "2"
    assert cmd[cmd.index("--shm-size") + 1] == "1g"
    assert f"{repo}:{repo}:ro" in cmd
    assert f"AQA_WORKSPACE={ws.resolve()}" in cmd
    source_dir = (tmp_path / "storage/_sources").resolve()
    assert not any(arg.startswith((f"{source_dir}:", f"{ws}:", f"{source_dir.parent}:")) for arg in cmd)
    task = ws / "finops/tasks/task-abc123456789"
    assert f"{task}:{task}:rw" in cmd
    inputs = tmp_path / "storage/finops"
    assert f"{inputs}:{inputs}:ro" in cmd
    assert "AQA_REWRITE_LOCALHOST=host.docker.internal" in cmd
    assert "AQA_PROXY_URL=http://host.docker.internal:4810/proxy" in cmd
    assert "AQA_DATABASE_HOST=host.docker.internal" in cmd and "AQA_DATABASE_PORT=3309" in cmd
    assert "AQA_DATABASE_USERNAME=aqa" in cmd and "AQA_DATABASE_NAME=aqa_platform" in cmd
    assert "AQA_DATABASE_PASSWORD" in cmd and not any("AQA_REDIS" in arg for arg in cmd)
    assert not any("PASSWORD=" in value for value in cmd)
    assert "AQA_DB_MAIN_DSN" in cmd and not any("sec-123" in arg or "u:p@" in arg for arg in cmd)
    assert cmd[-4:] == ["aqa-sandbox:test", "worker-exec", "--task-id", "task-abc123456789"]


@pytest.mark.asyncio
async def test_k8s_driver_lifecycle_and_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'k8s.db'}")
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)
        task = AgentTaskRow(project_id="finops", workflow="exploration", status="running", created_by="admin")
        db.add(task)
        db.flush()
        task_id = task.id

    recorded: dict[str, Any] = {"secret": None, "job": None, "deleted": [], "polls": 0}

    class _FakeK8sHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/v1/namespaces/aqa-sandbox/secrets":
                recorded["secret"] = body
                self._json(201, body)
                return
            if self.path == "/apis/batch/v1/namespaces/aqa-sandbox/jobs":
                recorded["job"] = body
                self._json(201, body)
                return
            self._json(404, {"message": "not found"})

        def do_GET(self) -> None:
            if self.path.startswith("/apis/batch/v1/namespaces/aqa-sandbox/jobs?"):
                self._json(200, {"items": []})
                return
            if self.path.startswith("/apis/batch/v1/namespaces/aqa-sandbox/jobs/aqa-task-"):
                recorded["polls"] += 1
                self._json(200, {"status": {"succeeded": 1}})
                return
            self._json(404, {"message": "not found"})

        def do_DELETE(self) -> None:
            recorded["deleted"].append(self.path)
            self._json(200, {"status": "Success"})

    srv = HTTPServer(("127.0.0.1", 0), _FakeK8sHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = SandboxConfig(
            mode="kubernetes",
            image="aqa-sandbox:k8s",
            memory_limit="2Gi",
            cpu_limit="2",
            timeout_s=30,
            k8s_namespace="aqa-sandbox",
            k8s_api_url=f"http://127.0.0.1:{port}",
            k8s_token="test-sa-token",
            k8s_data_pvc="aqa-data-pvc",
            k8s_ca_file="",
        )
        drv = KubernetesSandboxDriver(cfg)

        # 1. 健康检查
        h = drv.health()
        assert h["mode"] == "kubernetes" and h["healthy"] is True and h["namespace"] == "aqa-sandbox"

        # 2. 验证 Job 创建、Redis 启动事件和清理
        spec = TaskLaunchSpec(
            task_id=task_id,
            project_id="finops",
            workflow="exploration",
            secret_env={"AQA_TASK_TOKEN_SECRET": "k8s-secret"},
            proxy_url="http://aqa-api.aqa-control.svc.cluster.local:4810/proxy",
        )
        ref = await drv.run_task(spec)
        assert ref.startswith("aqa-sandbox/aqa-task-")

        # 验证一次性 Secret 与纵深防御 Job 清单
        sec = recorded["secret"]
        assert sec is not None
        assert sec["stringData"]["AQA_TASK_TOKEN_SECRET"] == "k8s-secret"
        assert "AQA_REDIS_PASSWORD" not in sec["stringData"]
        assert sec["stringData"]["AQA_SANDBOX_TASK_ID"] == task_id

        job = recorded["job"]
        assert job is not None
        assert job["spec"]["backoffLimit"] == 0
        pod_spec = job["spec"]["template"]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        assert pod_spec["securityContext"]["runAsUser"] == 10000
        assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        container = pod_spec["containers"][0]
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert container["args"] == ["worker-exec", "--task-id", task_id]

        assert cache().xlen(key(f"task:{task_id}")) == 1

        # 验证任务完成后临时 Secret 已自动清理
        job_name = ref.split("/", 1)[1]
        assert f"/api/v1/namespaces/aqa-sandbox/secrets/{job_name}-env" in recorded["deleted"]

        # 3. 验证 cancel_task 同时删除 Job 与 Secret
        recorded["deleted"].clear()
        cancelled = await drv.cancel_task(task_id, ref)
        assert cancelled is True
        assert any(p.startswith(f"/apis/batch/v1/namespaces/aqa-sandbox/jobs/{job_name}") for p in recorded["deleted"])
        assert f"/api/v1/namespaces/aqa-sandbox/secrets/{job_name}-env" in recorded["deleted"]
    finally:
        srv.shutdown()


def test_sandbox_config_defaults_to_docker_and_rejects_local(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_sandbox_driver()
    assert not hasattr(sandbox_driver, "LocalSandboxDriver")

    monkeypatch.delenv("AQA_EXECUTION_MODE", raising=False)
    assert SandboxConfig().mode == "docker"
    assert isinstance(get_sandbox_driver(), DockerSandboxDriver)

    monkeypatch.setenv("AQA_EXECUTION_MODE", "   ")
    assert SandboxConfig().mode == "docker"

    with pytest.raises(ValidationError, match="仅支持 docker 或 kubernetes"):
        SandboxConfig(mode="local")

    monkeypatch.setenv("AQA_EXECUTION_MODE", "local")
    reset_sandbox_driver()
    with pytest.raises(ValidationError, match="仅支持 docker 或 kubernetes"):
        get_sandbox_driver()
    reset_sandbox_driver()


@pytest.mark.asyncio
async def test_cancel_legacy_local_task_marks_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'legacy.db'}")
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    reset_sandbox_driver()
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)
        task = AgentTaskRow(
            project_id="finops",
            workflow="exploration",
            status="running",
            execution_mode="local",
            container_ref="local-pid-9999",
            created_by="admin",
        )
        db.add(task)
        db.flush()
        task_id = task.id

    async def _unexpected_cancel(self: DockerSandboxDriver, tid: str, ref: str) -> bool:
        raise AssertionError(f"不应调用 Docker cancel_task: {tid} / {ref}")

    monkeypatch.setattr(DockerSandboxDriver, "cancel_task", _unexpected_cancel)
    assert await cancel_dispatched_task(task_id) is True

    with session_scope() as db:
        after = db.get(AgentTaskRow, task_id)
        assert after is not None
        assert after.status == "cancelled"
        assert after.result.get("stopped") is False


def test_runtime_status_and_task_cancel_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'rt.db'}")
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_sandbox_driver()
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)
        task = AgentTaskRow(
            project_id="finops",
            workflow="exploration",
            status="running",
            execution_mode="docker",
            container_ref="aqa-task-test9999",
            created_by="admin",
        )
        db.add(task)
        db.flush()
        task_id = task.id

    cancelled_calls: list[tuple[str, str]] = []

    def _fake_health(self: DockerSandboxDriver) -> dict[str, Any]:
        return {
            "mode": "docker",
            "healthy": True,
            "docker_daemon_ok": True,
            "docker_version": "27.0.0",
            "image": self.cfg.image,
            "image_ready": True,
            "active_containers": 1,
            "memory_limit": self.cfg.memory_limit,
            "cpu_limit": self.cfg.cpu_limit,
            "timeout_s": self.cfg.timeout_s,
            "error": "",
        }

    async def _fake_cancel(self: DockerSandboxDriver, tid: str, ref: str) -> bool:
        cancelled_calls.append((tid, ref))
        return True

    monkeypatch.setattr(DockerSandboxDriver, "health", _fake_health)
    monkeypatch.setattr(DockerSandboxDriver, "cancel_task", _fake_cancel)

    from aqa.api.app import create_app

    client = TestClient(create_app())
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. 运行态接口
    rt = client.get("/api/v1/runtime/status", headers=headers)
    assert rt.status_code == 200
    rt_body = rt.json()
    assert rt_body["mode"] == "docker"
    assert rt_body["healthy"] is True
    assert rt_body["image"] == "aqa-sandbox:latest"

    # 2. 任务列表与详情暴露 execution_mode 与 container_ref
    t_detail = client.get(f"/api/v1/tasks/{task_id}", headers=headers).json()
    assert t_detail["execution_mode"] == "docker"
    assert t_detail["container_ref"] == "aqa-task-test9999"

    # 3. 强制终止任务
    cancel_resp = client.post(f"/api/v1/tasks/{task_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["cancelled"] is True
    assert cancelled_calls == [(task_id, "aqa-task-test9999")]

    after = client.get(f"/api/v1/tasks/{task_id}", headers=headers).json()
    assert after["status"] == "cancelled"
    assert "手动终止" in (after["error"] or "")

    # 4. SSE 订阅已终止任务立即返回 done
    sse = client.get(f"/api/v1/events/tasks/{task_id}", headers=headers)
    assert sse.status_code == 200
    assert '"status": "cancelled"' in sse.text

    # 5. 验证 AQA_REWRITE_LOCALHOST 生效于 db_to_project_config
    monkeypatch.setenv("AQA_REWRITE_LOCALHOST", "host.docker.internal")
    with session_scope() as db:
        proj_cfg, _ = db_to_project_config(db, "finops")
        assert all("127.0.0.1" not in u and "localhost" not in u for u in proj_cfg.environment.base_urls.values())
        assert "host.docker.internal" in proj_cfg.environment.allowed_hosts


async def test_dispatch_configuration_failure_ends_task(tmp_path, monkeypatch):
    from aqa.coordination.queue import claim, enqueue
    from aqa.sandbox_driver import dispatcher

    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'dispatch.db'}")
    monkeypatch.setenv("AQA_EXECUTION_MODE", "local")
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            seed_demo_projects(db)
            task = AgentTaskRow(id="check", project_id="finops", workflow="case_design")
            db.add(task)
            enqueue(db, task)
        assert claim("check", 1)
        await dispatcher.dispatch_task("check", generation=2)
        with session_scope() as db:
            assert db.get(AgentTaskRow, "check").status == "running"
        await dispatcher.dispatch_task("check", generation=1)
        with session_scope() as db:
            task = db.get(AgentTaskRow, "check")
            assert task.status == "failed"
            assert task.finished_at and "不支持的沙箱执行模式" in task.error
    finally:
        reset_engine()


@pytest.fixture
def k8s_run(tmp_path, monkeypatch, caplog):
    import logging

    import httpx

    from aqa import workflows

    caplog.set_level(logging.INFO, logger="aqa.sandbox_driver")
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'db'}")
    monkeypatch.setattr(workflows, "emit_task_event", lambda *args: None)
    spec = TaskLaunchSpec("diag-task", "demo", "benchmark", secret_env={"AQA_SECRET_KEY": "private-value"})
    client = httpx.AsyncClient

    async def run(handler, **settings):
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
        cfg = SandboxConfig(
            mode="kubernetes", k8s_api_url="https://cluster", k8s_token="private-token",
            k8s_namespace="sandbox", k8s_data_pvc="shared-data", k8s_ca_file="", **settings,
        )
        return await KubernetesSandboxDriver(cfg).run_task(spec)

    return run


@pytest.mark.parametrize("resource", ["secret", "job"])
async def test_k8s_creation_error_is_safe(k8s_run, caplog, resource):
    import httpx

    deleted = []

    def handler(request):
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(200)
        if request.url.path.endswith(f"/{resource}s"):
            return httpx.Response(403, json={
                "reason": "Forbidden", "message": "private-value",
                "details": {"causes": [{"field": "metadata.labels", "reason": "FieldValueInvalid",
                                        "message": "private-token"}]},
            })
        return httpx.Response(201, json={"stringData": {"key": "private-value"}})

    with pytest.raises(RuntimeError, match="HTTP 403") as exc:
        await k8s_run(handler)
    assert bool(deleted) == (resource == "job")
    assert "task_id=diag-task job=sandbox/aqa-task-diagtask" in caplog.text
    assert f"stage=create_{resource} error=HTTP 403 reason=Forbidden" in caplog.text
    assert "metadata.labels=FieldValueInvalid" in caplog.text
    assert "private-" not in caplog.text + str(exc.value)


async def test_k8s_poll_logs_changes_and_preserves_failure(k8s_run, caplog, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    import httpx

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    responses = iter([
        httpx.Response(503, text="private-value"),
        httpx.Response(200, json={"status": {"active": 1, "ready": 0}}),
        httpx.Response(200, json={"status": {"active": 1, "ready": 0}}),
        httpx.Response(200, json={"status": {"failed": 1, "conditions": [
            {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded", "message": "private-value"},
        ]}}),
    ])

    def handler(request):
        if request.method == "GET":
            return next(responses)
        if request.method == "DELETE":
            return httpx.Response(403, json={"reason": "Forbidden"})
        return httpx.Response(201)

    with pytest.raises(RuntimeError, match="执行失败"):
        await k8s_run(handler)
    assert "HTTP 503" in caplog.text
    assert caplog.text.count("active=1 ready=0") == 1
    assert "Failed:BackoffLimitExceeded" in caplog.text
    assert "清理 K8s 临时 Secret 失败" in caplog.text
    assert "private-" not in caplog.text


async def test_k8s_timeout_logs_before_cleanup(k8s_run, caplog):
    import httpx

    deleted = []

    def handler(request):
        if request.method == "DELETE":
            assert "K8s Job 超时" in caplog.text
            deleted.append(request.url.path)
            return httpx.Response(200)
        return httpx.Response(201)

    with pytest.raises(RuntimeError, match="超时"):
        await k8s_run(handler, timeout_s=0)
    assert len(deleted) == 2 and "/jobs/" in deleted[0] and "/secrets/" in deleted[1]


async def test_k8s_connection_error_identifies_stage_without_credentials(k8s_run, caplog):
    import ssl

    import httpx

    def handler(request):
        raise httpx.ConnectError("private-value") from ssl.SSLCertVerificationError("private-token")

    with pytest.raises(httpx.ConnectError):
        await k8s_run(handler)
    assert "stage=create_secret error=ConnectError cause=SSLCertVerificationError" in caplog.text
    assert "private-" not in caplog.text

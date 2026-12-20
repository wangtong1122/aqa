from importlib.metadata import version

from fastapi.testclient import TestClient
from redis import ConnectionError
from sqlalchemy import select

from aqa.api.app import create_app
from aqa.coordination.redis_client import cache
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    ProjectRow,
    ReportTemplateRow,
    ReviewChecklistRow,
    SourceSnapshotRow,
    UserRow,
    VersionRow,
)


def test_startup_preserves_unseeded_database_and_probes(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_PROFILE", "production")
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.delenv("AQA_ADMIN_PASSWORD", raising=False)
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            db.add(ProjectRow(id="legacy", code="LEGACY", name="存量项目"))
        with TestClient(create_app()) as client:
            assert client.get("/api/v1/health").json() == {
                "ok": True,
                "service": "aqa-api",
                "version": version("aqa"),
            }
            assert client.get("/api/v1/ready").status_code == 200

            def unavailable():
                raise ConnectionError("offline")

            with monkeypatch.context() as patch:
                patch.setattr(cache(), "ping", unavailable)
                assert client.get("/api/v1/ready").status_code == 503
                assert client.get("/api/v1/health").status_code == 200
            with session_scope() as db:
                for model in (UserRow, ReviewChecklistRow, ReportTemplateRow, VersionRow):
                    assert db.scalar(select(model)) is None
                SourceSnapshotRow.__table__.drop(db.connection())
            assert client.get("/api/v1/ready").status_code == 503
            assert client.get("/api/v1/health").status_code == 200
    finally:
        reset_engine()


def test_job_and_control_share_data_paths():
    from aqa.sandbox_driver.base import SandboxConfig, TaskLaunchSpec
    from aqa.sandbox_driver.k8s_driver import KubernetesSandboxDriver

    cfg = SandboxConfig(mode="kubernetes", k8s_data_pvc="data-pvc", k8s_pull_secret="registry")
    spec = TaskLaunchSpec(task_id="abc", project_id="orders", workflow="case_design")
    pod = KubernetesSandboxDriver(cfg).build_job_manifest(spec, "example")["spec"]["template"]["spec"]
    assert pod["imagePullSecrets"] == [{"name": "registry"}]
    worker = pod["containers"][0]
    mounts = {m["mountPath"]: m for m in worker["volumeMounts"]}
    assert mounts["/opt/aqa/skills"]["readOnly"]
    assert "/opt/aqa/config" not in mounts
    assert mounts["/data/storage/orders"]["readOnly"]
    assert mounts["/data/workspace/orders/tasks/abc"]["subPath"] == "workspace/orders/tasks/abc"
    assert not {"/data/workspace", "/data/storage", "/data/storage/_sources"} & mounts.keys()

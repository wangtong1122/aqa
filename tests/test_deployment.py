from fastapi.testclient import TestClient
from sqlalchemy import select

from aqa.api.app import create_app
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import SourceSnapshotRow, UserRow


def test_production_bootstrap_and_probes(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_PROFILE", "production")
    monkeypatch.setenv("AQA_MODELS_CONFIG", "config/models.example.yaml")
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("AQA_ADMIN_PASSWORD", "for-this-test-only")
    reset_engine()
    try:
        init_db()
        with TestClient(create_app()) as client:
            assert client.get("/api/v1/ready").status_code == 200
            with session_scope() as db:
                assert db.scalars(select(UserRow.username)).all() == ["admin"]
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
    assert mounts["/opt/aqa/config"]["readOnly"] and mounts["/opt/aqa/skills"]["readOnly"]
    assert mounts["/data/storage/_sources"]["readOnly"]
    for item in worker["env"]:
        assert mounts[item["value"]]["name"] == "data"

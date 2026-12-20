"""派发权限只由控制面选择，不从任务 payload 拼装挂载或凭据。"""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import aliased

from aqa.coordination.artifacts import read_index
from aqa.coordination.events import signal
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    ModelConfigRow,
    ProjectDatabaseRow,
    ProjectRow,
    SourceSnapshotRow,
    TaskEventRow,
    VersionRow,
)
from aqa.db.utils import build_project_config
from aqa.sandbox_driver import KubernetesSandboxDriver, SandboxConfig, TaskLaunchSpec
from aqa.sandbox_driver.access import project_secret, sandbox_environment
from aqa.sandbox_driver.dispatcher import _build_launch_spec
from aqa.sandbox_driver.mounts import local_repositories, task_mounts
from aqa.secrets import encrypt_value, generate_master_key
from aqa.store import Store, context_cache, exploration_directory, new_id, run_directory


def test_dispatch_selects_only_owned_snapshots_and_model_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'scope.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            for pid in ("orders", "other"):
                db.add(ProjectRow(id=pid, code=pid.upper(), name=pid))
                db.flush()
                db.add(
                    ProjectDatabaseRow(
                        name="main",
                        project_id=pid,
                        host="mysql",
                        database=pid,
                        username="reader",
                        password_encrypted=encrypt_value(pid + "-pwd"),
                    )
                )
                for tag in ("current", "previous"):
                    vid = f"{pid}-{tag}"
                    db.add(VersionRow(id=vid, name=tag, project_id=pid))
                    db.flush()
                    db.add(
                        SourceSnapshotRow(
                            id="src-" + vid,
                            version_id=vid,
                            name="repo",
                            filename="repo.zip",
                            file_count=1,
                            comparison={},
                            created_by="qa",
                        )
                    )
            db.add(
                ModelConfigRow(
                    scope="global",
                    config_json=json.dumps(
                        {
                            "models": {"m": {"api_key": "hidden", "provider": "a"}},
                            "providers": {"a": {"type": "test", "api_key_env": "hidden"}},
                            "routes": {"default": "m"},
                        }
                    ),
                )
            )
            db.add(
                AgentTaskRow(
                    id="task1",
                    workflow="case_design",
                    project_id="orders",
                    version_id="orders-current",
                    payload={"snapshot_ids": ["src-other-current"]},
                )
            )
        with session_scope() as db:
            spec = _build_launch_spec(db, db.get(AgentTaskRow, "task1"))
        assert "AQA_DB_MAIN_DSN" not in spec.secret_env
        with monkeypatch.context() as sandbox:
            sandbox.setenv("AQA_SANDBOX", "1")
            sandbox.setenv("AQA_SANDBOX_PROJECT_ID", spec.project_id)
            with session_scope() as db:
                assert db.scalars(select(ProjectDatabaseRow.database)).all() == ["orders"]
                _, dsns, _ = build_project_config(db, spec.project_id)
                assert "reader:orders-pwd@mysql:3306/orders" in dsns["AQA_DB_MAIN_DSN"]
        assert spec.snapshot_ids == ["src-orders-current"]
        assert "hidden" not in spec.models and json.loads(spec.models)["routes"]["default"] == "m"
        drv = KubernetesSandboxDriver(SandboxConfig(mode="kubernetes", k8s_data_pvc="aqa-data-pvc"))
        pod = drv.build_job_manifest(spec, "one")["spec"]["template"]["spec"]
        assert {
            v["subPath"]: v["readOnly"] for v in pod["containers"][0]["volumeMounts"] if v["name"] == "data"
        } == {
            "storage/orders": True,
            "storage/_sources/src-orders-current": True,
            "workspace/orders/tasks/task1": False,
            "skills": True,
        }
        with pytest.raises(ValueError, match="AQA_K8S_DATA_PVC"):
            KubernetesSandboxDriver(SandboxConfig(k8s_data_pvc="")).build_job_manifest(spec, "one")
    finally:
        reset_engine()


def test_tasks_cannot_share_writes_and_evidence_stays_addressable(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_SANDBOX_PROJECT_ID", "orders")
    runs = []
    for owner in ("task1", "task2"):
        monkeypatch.setenv("AQA_SANDBOX_TASK_ID", owner)
        spec = TaskLaunchSpec(owner, "orders", "full_auto")
        (writable,) = [mount.prepare() for mount in task_mounts(spec) if not mount.readonly]
        store = Store("orders")
        assert store.root == writable
        assert store.session_dir("child").is_relative_to(writable)
        assert context_cache("orders").is_relative_to(writable)
        with pytest.raises(PermissionError):
            Store("other")
        run = new_id("RUN")
        (store.run_dir(run) / "http.jsonl").write_text(owner)
        runs.append(run)
        row = SimpleNamespace(
            project_id="orders", version_id="version", id="explore", artifacts_meta={"sandbox_task_id": owner}
        )
        assert exploration_directory(row) == writable / "explorations/explore"
    monkeypatch.delenv("AQA_SANDBOX_TASK_ID")
    for run, owner in zip(runs, ("task1", "task2"), strict=True):
        assert (run_directory("orders", run) / "http.jsonl").read_text() == owner
    assert run_directory("orders", "old") == tmp_path / "orders/runs/old"
    row.artifacts_meta = None
    assert exploration_directory(row) == tmp_path / "storage/orders/version/explorations/explore"


def test_no_traversal_links_or_unapproved_local_repositories(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path))
    monkeypatch.delenv("AQA_SANDBOX_REPOS", raising=False)
    for pid, tid, snap in [
        ("../other", "t", "s"),
        ("orders", "/tmp", "s"),
        ("orders", "t", ".."),
        ("_sources", "t", "s"),
        ("context_cache", "t", "s"),
    ]:
        with pytest.raises(ValueError):
            task_mounts(TaskLaunchSpec(tid, pid, "case_design", snapshot_ids=[snap]))
    (tmp_path / "orders").symlink_to(tmp_path)
    spec = TaskLaunchSpec("t", "orders", "case_design", repo_paths=[tmp_path])
    with pytest.raises(ValueError, match="符号链接"):
        task_mounts(spec)[0].prepare()
    with pytest.raises(ValueError, match="未获授权"):
        local_repositories(spec)
    spec.workflow = "benchmark"
    assert len(task_mounts(spec)) == 1 and not local_repositories(spec)


def test_sandbox_does_not_need_redis(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_SANDBOX", "1")
    monkeypatch.delenv("AQA_PREFIX")
    (tmp_path / "changes.json").write_text('{"key":1}')
    assert read_index(tmp_path, "changes.json") == {"key": 1}
    signal("task:t")


def test_reuse_platform_database_and_reject_env_override(monkeypatch):
    monkeypatch.delenv("AQA_DATABASE_URL", raising=False)
    for field, value in {
        "HOST": "mysql",
        "PORT": "3306",
        "NAME": "aqa",
        "USERNAME": "control",
        "PASSWORD": "central",
    }.items():
        monkeypatch.setenv("AQA_DATABASE_" + field, value)
    spec = TaskLaunchSpec("t", "orders", "test_execution")
    env = sandbox_environment(spec)
    assert env["AQA_DATABASE_USERNAME"] == "control"
    assert env["AQA_DATABASE_PASSWORD"] == "central"
    assert env["AQA_SANDBOX_PROJECT_ID"] == "orders"
    for key in (
        "AQA_DATABASE_PASSWORD",
        "AQA_REDIS_PASSWORD",
        "AQA_SANDBOX_TASK_ID",
        "PATH",
    ):
        spec.secret_env = {key: "invalid"}
        with pytest.raises(ValueError, match="未获授权"):
            sandbox_environment(spec)


def test_external_secrets_belong_to_one_project(monkeypatch):
    monkeypatch.setenv("AQA_SUT_ORDERS__AQA_SUT_KEY", "orders-key")
    monkeypatch.setenv("AQA_SUT_BILLING__AQA_SUT_KEY", "billing-key")
    assert project_secret("orders", "AQA_SUT_KEY") == "orders-key"
    assert project_secret("unmapped", "AQA_SUT_KEY") == ""
    with pytest.raises(ValueError, match="项目变量"):
        project_secret("orders", "AQA_DATABASE_PASSWORD")


def test_platform_orm_scoped_to_sandbox_project(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'shared.db'}")
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            for pid in ("orders", "billing"):
                db.add(ProjectRow(id=pid, code=pid.upper(), name=pid))
                db.flush()
                db.add(VersionRow(id=pid + "-v", name="first", project_id=pid))
                db.flush()
                db.add(
                    AgentTaskRow(
                        id=pid + "-task", workflow="case_design", project_id=pid, version_id=pid + "-v"
                    )
                )
                db.flush()
                db.add(TaskEventRow(task_id=pid + "-task", payload={"pid": pid}))
            db.add(ModelConfigRow(scope="global", config_json="{}"))

        with monkeypatch.context() as sandbox:
            sandbox.setenv("AQA_SANDBOX", "1")
            sandbox.delenv("AQA_SANDBOX_PROJECT_ID", raising=False)
            with pytest.raises(PermissionError, match="缺少授权项目"), session_scope():
                pass
            for pid, foreign in (("orders", "billing"), ("billing", "orders")):
                sandbox.setenv("AQA_SANDBOX_PROJECT_ID", pid)
                with session_scope() as db:
                    assert db.get(ProjectRow, foreign) is None
                    assert db.get(ModelConfigRow, "global") is None
                    assert db.get(AgentTaskRow, foreign + "-task") is None
                    assert db.scalar(select(func.count()).select_from(AgentTaskRow)) == 1
                    task = aliased(AgentTaskRow)
                    assert db.scalars(select(task.id)).all() == [pid + "-task"]
                    assert db.scalars(select(TaskEventRow.task_id).join(AgentTaskRow)).all() == [
                        pid + "-task"
                    ]
                    assert db.scalars(select(TaskEventRow.task_id)).all() == [pid + "-task"]
                    db.get(AgentTaskRow, pid + "-task", with_for_update=True).status = "completed"
                    db.add(TaskEventRow(task_id=pid + "-task", payload={"ok": True}))
                with pytest.raises(PermissionError), session_scope() as db:
                    db.add(TaskEventRow(task_id=foreign + "-task", payload={}))
                with pytest.raises(PermissionError), session_scope() as db:
                    db.add(AgentTaskRow(project_id=pid, version_id=foreign + "-v", workflow="case_design"))
                with pytest.raises(PermissionError), session_scope() as db:
                    db.get(AgentTaskRow, pid + "-task").project_id = foreign
                with pytest.raises(PermissionError), session_scope() as db:
                    db.execute(text("SELECT 1"))
        with session_scope() as db:
            assert db.scalar(select(func.count()).select_from(TaskEventRow)) == 4
            assert set(db.scalars(select(AgentTaskRow.status))) == {"completed"}
    finally:
        reset_engine()

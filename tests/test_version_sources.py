import pytest
from fastapi.testclient import TestClient

from aqa.api.app import create_app
from aqa.db.seed import ensure_defaults
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import ProjectRow, VersionRow
from tests.test_source_zip import make_zip


@pytest.fixture
def version_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'source.db'}")
    reset_engine()
    init_db()
    with session_scope() as db:
        ensure_defaults(db)
        db.add(ProjectRow(id="demo", name="Demo", code="DEMO"))
        db.flush()
        for name in ("v1", "v2", "base"):
            db.add(VersionRow(id=name, name=name, project_id="demo", is_baseline=name == "base"))
            db.flush()
    with TestClient(create_app()) as client:
        result = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
        client.headers["Authorization"] = f"Bearer {result.json()['access_token']}"
        yield client
    reset_engine()


def upload(client, version, files):
    return client.post(
        f"/api/v1/projects/demo/versions/{version}/sources",
        data={"name": "orders"},
        files={"file": ("orders.zip", make_zip(files))},
    )


def test_upload_and_compare(version_client, tmp_path):
    client = version_client
    assert upload(client, "base", {"a.py": "a"}).status_code == 400
    assert upload(client, "v1", {"bad.exe": "x"}).status_code == 400
    assert upload(client, "v1", {"a.py": "a", "b.js": "b"}).status_code == 201
    assert upload(client, "v1", {"a.py": "other"}).status_code == 409
    result = upload(client, "v2", {"a.py": "changed", "c.py": "new"})
    assert result.status_code == 201
    comparison = result.json()["comparison"]
    assert comparison["base_version"] == "v1"
    assert [comparison[k] for k in ("added", "modified", "deleted")] == [1, 1, 1]
    assert client.get("/api/v1/projects/demo/versions/v2/sources").json() == [result.json()]
    assert len(list((tmp_path / "storage/_sources").iterdir())) == 2


def test_agent_and_regression_use_the_same_version(version_client, tmp_path):
    from aqa.context.hub import ProjectContextHub
    from aqa.db.tables import ProjectRepoRow
    from aqa.db.utils import build_project_config

    with session_scope() as db:
        db.add(ProjectRepoRow(project_id="demo", name="orders", local_path="/old", surface_code="api"))
    assert upload(version_client, "v1", {"a.py": "a", "b.js": "b"}).status_code == 201
    assert upload(version_client, "v2", {"a.py": "new", "c.py": "new"}).status_code == 201
    with session_scope() as db:
        cfg, _, repos = build_project_config(db, "demo", "v1")
        assert cfg.environment.base_urls == {}
        assert len(repos) == 1 and repos[0]["surface_code"] == "api"
        assert (cfg.repos[0].path / "a.py").read_text() == "a"
    ProjectContextHub.materialize_task_context(project_id="demo", version_id="v2", workdir=tmp_path)
    ctx = tmp_path / ".aqa-context"
    assert (ctx / "repos/orders/a.py").read_text() == "new"
    assert "v1" in (ctx / "INDEX.md").read_text()
    assert "b.js" in (ctx / "git/orders/changes.json").read_text()
    url = "/api/v1/projects/demo/context-status"
    assert version_client.get(url, params={"version_id": "v2"}).json()["code_map"]["cached"]
    assert not version_client.get(url, params={"version_id": "v1"}).json()["code_map"]["cached"]
    result = version_client.post("/api/v1/projects/demo/versions/v2/regression/select-by-diff", json={})
    assert set(result.json()["changed_files"]) == {"api:a.py", "api:b.js", "api:c.py"}


def test_project_identifiers_work_in_api_and_sandbox():
    from aqa.api.routers.projects import ProjectIn
    from aqa.config import ProjectConfig

    project = ProjectIn(id="p" * 61, code="A" * 17, name="边界项目")
    cfg = ProjectConfig(**project.model_dump(), repos=[], environment={"base_urls": {}})
    assert cfg.id == project.id and cfg.code == project.code


def test_delete_only_own_source_folders(version_client, tmp_path):
    root = tmp_path / "storage/_sources"
    first = upload(version_client, "v1", {"a.py": "old"}).json()
    second = upload(version_client, "v2", {"a.py": "new"}).json()
    assert version_client.delete("/api/v1/projects/demo/versions/v1").status_code == 200
    assert not (root / first["id"]).exists()
    assert (root / second["id"] / "changes.json").is_file()
    assert version_client.delete("/api/v1/projects/demo").status_code == 200
    assert not (root / second["id"]).exists()


def test_context_reserves_repository_index_name(version_client, tmp_path):
    from aqa.context.hub import ProjectContextHub

    result = version_client.post(
        "/api/v1/projects/demo/versions/v1/sources",
        data={"name": "README.md"},
        files={"file": ("docs.zip", make_zip({"intro.md": "hello"}))},
    )
    assert result.status_code == 201
    ProjectContextHub.materialize_task_context(project_id="demo", version_id="v1", workdir=tmp_path)
    repos = tmp_path / ".aqa-context/repos"
    assert (repos / "README.md").is_file()
    assert (repos / "README.md_2/intro.md").read_text() == "hello"


def test_commit_scope_reaches_historical_rule_and_case(version_client, tmp_path):
    import json

    from aqa.context.hub import ProjectContextHub
    from aqa.db.sources import snapshot_root
    from aqa.db.tables import BusinessRuleRow
    from aqa.db.tables import TestCaseRow as Case

    files = {
        "view.py": 'from fastapi import FastAPI\napp = FastAPI()\n@app.post("/apply")\ndef apply(): return True\n'
    }
    info = upload(version_client, "v2", files).json()
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    revisions = [
        {
            "head": b,
            "root": "",
            "workspace": {"deleted": ["old.py"]},
            "commits": [
                {"sha": b, "parents": [a, c], "files": ["view.py"]},
                {"sha": c, "parents": [a], "files": ["side.py"]},
                {"sha": a, "parents": [], "files": []},
            ],
        }
    ]
    (snapshot_root(info["id"]) / "history.json").write_text(json.dumps(revisions))
    with session_scope() as db:
        rule = BusinessRuleRow(
            project_id="demo",
            code="BR-A",
            title="新增",
            content="提交",
            trace={"api_endpoints": ["POST /apply"]},
        )
        db.add(rule)
        db.flush()
        db.add(
            Case(
                project_id="demo",
                version_id="v1",
                title="历史",
                code="TC-A",
                baseline_regression=True,
                rule_ids=[rule.id],
            )
        )
    url = "/api/v1/projects/demo/versions/base/regression/select-by-diff"

    def select(base):
        return version_client.post(
            url, json={"source_version_id": "v2", "base_commit": base, "strategy": "quick"}
        )

    result = select(a[:8]).json()
    assert result["changed_files"] == ["orders:old.py", "orders:view.py"]
    assert result["impact"]["rules"] == ["BR-A"]
    assert result["items"][0]["code"] == "TC-A"
    assert select(c).status_code == 422
    revisions[0]["commits"][0]["truncated"] = True
    (snapshot_root(info["id"]) / "history.json").write_text(json.dumps(revisions))
    assert select(a).status_code == 422
    ProjectContextHub.materialize_task_context(project_id="demo", version_id="v2", workdir=tmp_path)
    assert "TC-A" in (tmp_path / ".aqa-context/git/impact.json").read_text()

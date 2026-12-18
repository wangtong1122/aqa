import pytest
from fastapi.testclient import TestClient

from aqa.api.app import create_app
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

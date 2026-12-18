from fastapi.testclient import TestClient
from sqlalchemy import select

from aqa.api.app import create_app
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import SourceSnapshotRow, UserRow


def test_production_bootstrap_and_probes(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_PROFILE", "production")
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

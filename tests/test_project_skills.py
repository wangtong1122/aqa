import pytest
from fastapi.testclient import TestClient

from aqa.api.app import create_app
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.utils import build_project_config

SKILL = {"name": "优惠金额", "workflows": ["case_design", "case_review"], "content": "核对门槛上下各一分钱。"}
PATH = "/api/v1/projects/orders/skills"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'skills.db'}")
    reset_engine()
    init_db()
    try:
        with TestClient(create_app()) as api:
            auth = api.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
            api.headers["Authorization"] = "Bearer " + auth.json()["access_token"]
            for name in ("orders", "other"):
                api.post("/api/v1/projects", json={"id": name, "code": name.upper(), "name": name}).raise_for_status()
            yield api
    finally:
        reset_engine()


def test_skill_scope_and_concurrent_edit(client):
    config = client.get(PATH).json()
    assert config["skills"] == []
    config["skills"] = [SKILL]
    result = client.put(PATH, json=config)
    assert result.status_code == 200
    assert result.json()["revision"] != config["revision"]
    assert client.put(PATH, json=config).status_code == 409
    assert client.get(PATH.replace("orders", "other")).json()["skills"] == []
    with session_scope() as db:
        cfg, _, _ = build_project_config(db, "orders")
        assert cfg.agent_skills.for_workflow("case_design")[0].name == SKILL["name"]
        assert not cfg.agent_skills.for_workflow("exploration")
        assert "agent_skills" not in cfg.model_dump()
    updated = result.json()
    updated["skills"][0]["enabled"] = False
    assert client.put(PATH, json=updated).status_code == 200
    with session_scope() as db:
        assert not build_project_config(db, "orders")[0].agent_skills.for_workflow("case_design")
    other = client.post("/api/v1/auth/login", json={"username": "qa_wang", "password": "Qa@123456"})
    client.headers["Authorization"] = "Bearer " + other.json()["access_token"]
    assert client.get(PATH).status_code == 403
    assert client.put(PATH, json=config).status_code == 403


def test_skill_limits_and_unknown_workflow(client):
    config = client.get(PATH).json()
    for items in (
        [SKILL, SKILL],
        [{**SKILL, "content": "  "}],
        [{**SKILL, "workflows": ["other"]}],
        [{**SKILL, "name": str(i), "content": "a" * 5000} for i in range(2)],
    ):
        assert client.put(PATH, json={**config, "skills": items}).status_code == 422
    assert client.get(PATH).json() == config

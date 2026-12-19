"""模型配置只由管理员显式保存，不在启动、读取时写入。"""

import pytest
from fastapi.testclient import TestClient

from aqa.api.app import create_app
from aqa.config import ModelsConfig, load_models
from aqa.db.model_configs import encode_models
from aqa.db.seed import ensure_defaults
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import ModelConfigRow
from aqa.secrets import generate_master_key


def test_models_created_only_by_first_save(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_PROFILE", "production")
    monkeypatch.setenv("AQA_ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_PROXY_URL", "http://127.0.0.1:1")
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            ensure_defaults(db)
        with TestClient(create_app(), base_url="http://testserver/api/v1/") as client:
            login = client.post("auth/login", json={"username": "admin", "password": "test-admin-password"})
            client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
            assert client.get("models").json()["models"] == {}
            with pytest.raises(ValueError, match="尚未配置模型"):
                load_models().model_for("case_design")
            with session_scope() as db:
                assert db.get(ModelConfigRow, "global") is None
            model = {"provider": "p", "upstream_model": "example", "upstream_url": "https://example.com"}
            saved = client.put("models", json={"routes": {}, "models": {"first": model}})
            assert saved.status_code == 200
            assert saved.json()["routes"] == {"default": "first"}
            assert load_models().model_for("case_design") == "first"
            client.put("models", json={"routes": {}, "models": {}}).raise_for_status()
            assert load_models().models == {}
        with TestClient(create_app()), session_scope() as db:
            assert db.get(ModelConfigRow, "global") is not None
            assert load_models().models == {}
    finally:
        reset_engine()


def test_only_model_credentials_are_saved():
    config = ModelsConfig(
        providers={"p": {"type": "openai", "api_key": "ignored", "api_key_env": "IGNORED"}},
        models={"a": {"provider": "p"}, "b": {"provider": "p", "api_key_env": "B_KEY"}},
    )
    stored = ModelsConfig.model_validate_json(encode_models(config))
    assert stored.providers["p"] == {"type": "openai"}
    assert stored.models["a"] == {"provider": "p"}
    assert stored.models["b"]["api_key_env"] == "B_KEY"

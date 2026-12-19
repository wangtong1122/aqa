"""从旧配置导入主库后，API 和任务共同读取数据库。"""

import pytest
import yaml

from aqa.config import load_models
from aqa.db.model_configs import ensure_models
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import ModelConfigRow
from aqa.secrets import SecretError, decrypt_value, encrypt_value, generate_master_key


def test_model_config_bootstrap_is_atomic_and_one_time(tmp_path, monkeypatch):
    path = tmp_path / "custom.yaml"
    monkeypatch.setenv("AQA_MODELS_CONFIG", str(path))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    encrypted = encrypt_value("existing")
    source = {
        "providers": {"p": {"type": "openai", "api_key": "legacy-provider-key"}},
        "models": {
            "z": {"provider": "p", "api_key": encrypted},
            "a": {"provider": "p", "api_key_env": "TEST_KEY"},
        },
        "proxy": {"port": 8790},
        "routes": {"vision": "a"},
    }
    path.write_text(yaml.safe_dump(source, sort_keys=False))
    reset_engine()
    try:
        init_db()
        with monkeypatch.context() as m:
            m.delenv("AQA_SECRET_KEY")
            with pytest.raises(SecretError), session_scope() as db:
                ensure_models(db)
        with session_scope() as db:
            assert db.get(ModelConfigRow, "global") is None
            stored = ensure_models(db).config_json
            assert "legacy-provider-key" not in stored
        path.write_text("invalid: [")
        with session_scope() as db:
            assert ensure_models(db).config_json == stored
        cfg = load_models()
        assert cfg.model_for("unknown") == "z"
        assert cfg.model_for("vision") == "a"
        assert cfg.models["z"]["api_key"] == encrypted
        assert cfg.models["a"]["api_key_env"] == "TEST_KEY"
        assert decrypt_value(cfg.providers["p"]["api_key"]) == "legacy-provider-key"
        assert cfg.proxy == source["proxy"]
    finally:
        reset_engine()

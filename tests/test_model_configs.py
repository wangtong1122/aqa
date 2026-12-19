"""从旧配置导入主库后，API 和任务共同读取数据库。"""

import pytest
import yaml

from aqa.config import ModelsConfig, load_models
from aqa.db.model_configs import encode_models, ensure_models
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
            "legacy": {"provider": "p"},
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
        assert cfg.providers["p"] == {"type": "openai"}
        assert decrypt_value(cfg.models["legacy"]["api_key"]) == "legacy-provider-key"
        assert cfg.proxy == source["proxy"]
    finally:
        reset_engine()


def test_existing_model_keys_migrate_once(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'models.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    encrypted = encrypt_value("already-encrypted")
    old = ModelsConfig(
        providers={
            "oa": {"type": "openai", "api_key": encrypted},
            "an": {"type": "anthropic", "api_key_env": "ANTHROPIC_KEY"},
            "cq": {"type": "cangqiong", "app_id": "legacy"},
            "unused": {"type": "openai", "api_key": encrypted},
        },
        models={
            "a": {"provider": "oa"},
            "b": {"provider": "an"},
            "c": {"provider": "cq", "api_key": "ignored", "api_key_env": "OLD_KEY"},
        },
    )
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            db.add(ModelConfigRow(scope="global", config_json=old.model_dump_json()))
        with session_scope() as db:
            row = ensure_models(db)
            cfg = ModelsConfig.model_validate_json(row.config_json)
            assert cfg.models["a"]["api_key"] == encrypted
            assert cfg.models["b"]["api_key_env"] == "ANTHROPIC_KEY"
            assert cfg.models["c"] == {"provider": "cq"}
            assert all(set(cfg.providers[name]) == {"type"} for name in ("oa", "an", "cq"))
            assert cfg.providers["unused"]["api_key"] == encrypted
            del cfg.models["a"]["api_key"]
            cfg.models["new"] = {"provider": "oa"}
            cfg.models["first"] = {"provider": "unused"}
            row.config_json = encode_models(cfg)
            assert "api_key" not in cfg.providers["unused"]
            assert "api_key" not in cfg.models["first"]
        with session_scope() as db:
            assert ModelsConfig.model_validate_json(ensure_models(db).config_json) == cfg
    finally:
        reset_engine()

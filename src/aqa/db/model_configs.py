"""平台模型配置。YAML 仅用于空库初始化，之后所有进程读取同一行。"""

import os
from pathlib import Path

import yaml
from sqlalchemy import text
from sqlalchemy.orm import Session

from aqa.config import ModelsConfig, config_dir
from aqa.db.tables import ModelConfigRow
from aqa.secrets import encrypt_value, is_encrypted

SCOPE = "global"


def _migrate_model_keys(config: ModelsConfig) -> bool:
    """仅将旧平台凭据转给原先依赖它的模型。新增和清除密钥时不再继承。"""
    changed = False
    for model in config.models.values():
        provider = config.providers.get(model.get("provider"), {})
        if provider.get("type") == "cangqiong" or model.get("api_key") or model.get("api_key_env"):
            continue
        for field in ("api_key", "api_key_env"):
            if provider.get(field):
                model[field] = provider[field]
                changed = True
                break
    return changed


def encode_models(config: ModelsConfig) -> str:
    """苍穹的身份由代理固定，其余模型各自保存密钥。"""
    active = {model.get("provider") for model in config.models.values()}
    for name, provider in config.providers.items():
        # 未关联模型的旧密文原位保留，代理不会读取。首次关联时也不让新模型继承。
        if name in active or not is_encrypted(provider.get("api_key") or ""):
            provider.pop("api_key", None)
        for field in ("api_key_env", "app_id", "app_id_env"):
            provider.pop(field, None)
    for model in config.models.values():
        model.pop("app_id", None)
        model.pop("app_id_env", None)
        if config.providers.get(model.get("provider"), {}).get("type") == "cangqiong":
            model.pop("api_key", None)
            model.pop("api_key_env", None)
        elif (key := model.get("api_key")) and not is_encrypted(key):
            model["api_key"] = encrypt_value(key)
    return config.model_dump_json()


def ensure_models(db: Session) -> ModelConfigRow:
    """由 API 启动或首次使用时导入。与平台其他初始化操作共用事务锁。"""
    if db.get_bind().dialect.name == "mysql":
        db.execute(text("SELECT scope FROM resource_quotas WHERE scope='global' FOR UPDATE")).one()
    row = db.get(ModelConfigRow, SCOPE, with_for_update=True)
    if row is not None:
        config = ModelsConfig.model_validate_json(row.config_json)
        if _migrate_model_keys(config):
            row.config_json = encode_models(config)
        return row

    explicit = os.getenv("AQA_MODELS_CONFIG", "").strip()
    path = Path(explicit) if explicit else config_dir() / "models.yaml"
    if not explicit and not path.exists() and os.getenv("AQA_PROFILE") != "production":
        path = config_dir() / "models.example.yaml"
    if path.exists():
        config = ModelsConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    elif explicit or os.getenv("AQA_PROFILE") == "production":
        raise FileNotFoundError(f"首次初始化模型配置需要文件：{path}")
    else:
        config = ModelsConfig(models={})
    _migrate_model_keys(config)
    row = ModelConfigRow(scope=SCOPE, config_json=encode_models(config))
    db.add(row)
    db.flush()
    return row


def read_models(db: Session) -> ModelsConfig:
    row = db.get(ModelConfigRow, SCOPE) or ensure_models(db)
    return ModelsConfig.model_validate_json(row.config_json)

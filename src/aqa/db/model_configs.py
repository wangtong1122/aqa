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


def encode_models(config: ModelsConfig) -> str:
    """只加密内联密钥，保留环境变量引用和已有密文。"""
    for entry in (*config.providers.values(), *config.models.values()):
        for field in ("api_key", "app_id"):
            value = entry.get(field)
            if value and not is_encrypted(value):
                entry[field] = encrypt_value(value)
    return config.model_dump_json()


def ensure_models(db: Session) -> ModelConfigRow:
    """由 API 启动或首次使用时导入。与平台其他初始化操作共用事务锁。"""
    if db.get_bind().dialect.name == "mysql":
        db.execute(text("SELECT scope FROM resource_quotas WHERE scope='global' FOR UPDATE")).one()
    row = db.get(ModelConfigRow, SCOPE, with_for_update=True)
    if row is not None:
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
    row = ModelConfigRow(scope=SCOPE, config_json=encode_models(config))
    db.add(row)
    db.flush()
    return row


def read_models(db: Session) -> ModelsConfig:
    row = db.get(ModelConfigRow, SCOPE) or ensure_models(db)
    return ModelsConfig.model_validate_json(row.config_json)

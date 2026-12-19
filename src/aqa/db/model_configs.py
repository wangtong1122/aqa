"""平台模型配置仅存于主库，空表表示管理员尚未配置模型。"""

from sqlalchemy.orm import Session

from aqa.config import ModelsConfig
from aqa.db.tables import ModelConfigRow
from aqa.secrets import encrypt_value, is_encrypted

SCOPE = "global"


def encode_models(config: ModelsConfig) -> str:
    """苍穹的身份由代理固定，其余模型各自保存密钥。"""
    # 不继承供应商字段，只接受每个模型自己提供的凭据。
    for provider in config.providers.values():
        for field in ("api_key", "api_key_env", "app_id", "app_id_env"):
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


def read_models(db: Session) -> ModelsConfig:
    row = db.get(ModelConfigRow, SCOPE)
    if row is None:
        return ModelsConfig(models={})
    return ModelsConfig.model_validate_json(row.config_json)

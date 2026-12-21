"""仅使用本次请求的配置快照，向上游注入对应模型的凭据。"""

import base64
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aqa.config import load_models
from aqa.secrets import decrypt_value

from .translate import compact


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AQA_", hide_input_in_errors=True)
    task_token_secret: str = Field(default="", repr=False)
    proxy_upstream_timeout_ms: int = Field(default=600_000, gt=0)
    proxy_max_body_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    model_limits: dict[str, StrictInt] = Field(default_factory=lambda: {"*": 8})

    @field_validator("model_limits")
    @classmethod
    def positive_limits(cls, limits):
        if any(n < 1 for n in limits.values()):
            raise ValueError("AQA_MODEL_LIMITS 需要正整数")
        return limits


class Provider(BaseModel):
    type: Literal["openai", "anthropic", "cangqiong"]
    anthropic_version: str = Field(default="2023-06-01", min_length=1)
    authorization_prefix: Literal["none", "bearer"] = "none"
    data_return_headers: dict[str, str | float | int | bool] = Field(default_factory=dict)

    @field_validator("data_return_headers")
    @classmethod
    def header_names(cls, headers):
        for name in headers:
            if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", name) or name.lower() in {
                "host",
                "content-length",
                "transfer-encoding",
                "connection",
            }:
                raise ValueError("无效回流头")
        return headers


class Model(BaseModel):
    provider: str = Field(min_length=1)
    protocol: Literal["openai_chat", "anthropic_messages"]
    upstream_model: str = Field(min_length=1)
    upstream_url: str
    api_key: str | None = Field(default=None, repr=False)
    api_key_env: str | None = Field(default=None, pattern=r"^([A-Za-z_][A-Za-z0-9_]*)?$")
    supports_vision: StrictBool = False
    enable_thinking: StrictBool = False

    @field_validator("upstream_url")
    @classmethod
    def check_url(cls, value):
        url = urlsplit(value)
        if (
            url.scheme not in ("https", "http")
            or not url.hostname
            or url.username
            or url.password
            or url.port == 0
            or re.search(r"[\s\\]", url.netloc)
        ):
            raise ValueError("无效上游地址")
        return value

    @property
    def native(self) -> bool:
        return self.protocol == "anthropic_messages"

    def url(self, query: str) -> str:
        url = urlsplit(self.upstream_url)
        path = url.path.rstrip("/")
        endpoint = "/messages" if self.native else "/chat/completions"
        if not path.lower().endswith(endpoint):
            path += ("" if re.search(r"/v\d+$", path, re.IGNORECASE) else "/v1") + endpoint
        params = "&".join(filter(None, (url.query, query if self.native else "")))
        return url._replace(path=path, query=params, fragment="").geturl()


class Trace(BaseModel):
    enabled: StrictBool = False
    max_preview_bytes: int = Field(default=65536, ge=0, le=16 * 1024 * 1024, strict=True)


def snapshot():
    config = load_models()
    providers = {k: Provider.model_validate(v) for k, v in config.providers.items()}
    models = {k: Model.model_validate(v) for k, v in config.models.items()}
    for alias, model in models.items():
        if not alias or (providers[model.provider].type == "anthropic") != model.native:
            raise ValueError("模型协议与供应商不一致")
    if any(alias not in models for alias in config.routes.values()):
        raise ValueError("路由引用了未知模型")
    return providers, models, Trace.model_validate(config.proxy.get("trace", {}))


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


def _gateway(provider: Provider) -> dict:
    appid = "nlzxglfx"
    timestamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d%H%M%S")
    auth = _b64(compact({"csid": appid + timestamp + uuid4().hex, "appid": appid}))
    headers = {
        name.lower(): _b64(value if isinstance(value, str) else compact(value))
        for name, value in provider.data_return_headers.items()
    }
    headers["authorization"] = ("Bearer " if provider.authorization_prefix == "bearer" else "") + auth
    return headers


def forward_headers(inbound, model: Model, provider: Provider) -> dict:
    headers = {"accept-encoding": "identity", "content-type": "application/json"}
    for k, v in inbound.items():
        if k == "accept" or (model.native and k.startswith("anthropic-")):
            headers[k] = v
    if provider.type == "cangqiong":
        return headers | _gateway(provider)
    if model.api_key and model.api_key.strip():
        key = decrypt_value(model.api_key).strip()
    else:
        key = os.getenv(model.api_key_env or "", "").strip()
    if not key and (model.native or model.api_key_env or model.api_key):
        raise ValueError("缺少模型密钥")
    if model.native:
        headers["x-api-key"] = key
        headers.setdefault("anthropic-version", provider.anthropic_version)
    elif key:
        headers["authorization"] = "Bearer " + key
    return headers


def response_headers(headers, translated: bool) -> dict:
    result = {}
    if not translated:
        excluded = {
            "connection",
            "content-encoding",
            "content-length",
            "keep-alive",
            "location",
            "refresh",
            "set-cookie",
            "set-cookie2",
            "transfer-encoding",
            "upgrade",
            "x-request-id",
            "proxy-authenticate",
            "proxy-authorization",
            "trailer",
            "te",
            "authorization",
            "x-api-key",
        }
        excluded.update(v.strip().lower() for v in headers.get("connection", "").split(","))
        result = {
            k: v
            for k, v in headers.items()
            if k not in excluded and not k.startswith(("x-aqa-", "access-control-"))
        }
    if rid := headers.get("x-request-id"):
        result["x-aqa-upstream-request-id"] = rid
    return result

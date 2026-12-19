"""跨模块复用的基础公共工具。

集中收口原先分散在多处的重复逻辑，避免行为漂移：
- URL 回环地址改写与出口域名白名单校验（基于 `urllib.parse` / `sqlalchemy.engine.make_url`）；
- 递归敏感字段脱敏与 HTTP 200 软业务错误判定；
- 字符串安全截断（适配 MySQL 严格模式 `VARCHAR(N)`）、文件/标识清洗与路径边界校验；
- Markdown 表格拼接、MCP 文本响应包装与 Provider Proxy 单轮 `/v1/messages` 调用。
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit, urlunsplit

import httpx
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

# 敏感键名正则：刻意不匹配 `code`，避免误杀 HTTP 200 响应中的业务状态码字段
SENSITIVE_KEY_RE = re.compile(
    r"(authorization|cookie|set-cookie|password|passwd|pwd|secret|token|api[-_]?key|x-api-key|credential|private[-_]?key)$",
    re.IGNORECASE,
)

# 视作业务成功的常见字符串 `code` 值
OK_BIZ_STR_CODES = frozenset({"0", "200", "OK", "ok", "SUCCESS", "success"})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})


def rewrite_loopback_url(url: str, target_host: str = "host.docker.internal") -> str:
    """将 URL 或数据库 DSN 中的回环主机（`127.0.0.1` / `localhost`）改写为目标主机。

    使用结构化 URL 解析而非字符串 `.replace()`，防止误伤密码或路径中恰好包含
    `@localhost`、`://127.0.0.1` 的内容。
    """
    raw = (url or "").strip()
    if not raw or not target_host:
        return raw

    # HTTP/HTTPS/WS 等标准 URL 使用 urlsplit
    parsed = urlsplit(raw)
    if parsed.scheme.lower() in ("http", "https", "ws", "wss"):
        if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
            return raw
        auth = ""
        if parsed.username is not None:
            auth = parsed.username
            if parsed.password is not None:
                auth += f":{parsed.password}"
            auth += "@"
        host_part = f"[{target_host}]" if ":" in target_host and not target_host.startswith("[") else target_host
        port_part = f":{parsed.port}" if parsed.port is not None else ""
        return urlunsplit((parsed.scheme, f"{auth}{host_part}{port_part}", parsed.path, parsed.query, parsed.fragment))

    # 数据库 DSN（如 mysql+pymysql://...）优先交给 SQLAlchemy make_url 处理转义与端口
    if "://" in raw and not raw.lower().startswith("sqlite"):
        try:
            sa_url = make_url(raw)
            if (sa_url.host or "").lower() in _LOOPBACK_HOSTS:
                return sa_url.set(host=target_host).render_as_string(hide_password=False)
            return raw
        except (ArgumentError, ValueError):
            return raw

    return raw


def is_host_allowed(
    url: str,
    allowed_hosts: Iterable[str],
    *,
    allow_inline_schemes: bool = False,
) -> bool:
    """校验目标 URL 的主机是否在出口白名单内。

    支持：
    - `localhost` 与 `127.0.0.1` 互认；
    - 子域名后缀匹配（如白名单为 `example.com` 时放行 `api.example.com`）；
    - 可选放行浏览器内联协议（`about:`、`data:`、`blob:`）。
    """
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if allow_inline_schemes and scheme in ("about", "data", "blob"):
        return True
    if scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False

    normalized: set[str] = set()
    for raw_h in allowed_hosts:
        h = (raw_h or "").strip().lower().lstrip("*.")
        if not h:
            continue
        normalized.add(h)
        if h in _LOOPBACK_HOSTS:
            normalized.update(_LOOPBACK_HOSTS)

    return any(host == h or host.endswith("." + h) for h in normalized)


def redact_secrets(
    value: Any,
    *,
    max_depth: int = 8,
    max_list: int = 200,
    max_str: int = 4000,
    mask: str = "[REDACTED]",
    pattern: re.Pattern[str] = SENSITIVE_KEY_RE,
    _depth: int = 0,
) -> Any:
    """递归脱敏嵌套字典/列表中的敏感字段，并裁剪超长列表与字符串防止日志膨胀。"""
    if _depth > max_depth:
        return "…"
    if isinstance(value, dict):
        return {
            k: (
                mask
                if pattern.search(str(k))
                else redact_secrets(
                    v,
                    max_depth=max_depth,
                    max_list=max_list,
                    max_str=max_str,
                    mask=mask,
                    pattern=pattern,
                    _depth=_depth + 1,
                )
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            redact_secrets(
                v,
                max_depth=max_depth,
                max_list=max_list,
                max_str=max_str,
                mask=mask,
                pattern=pattern,
                _depth=_depth + 1,
            )
            for v in value[:max_list]
        ]
    if isinstance(value, str) and max_str > 0 and len(value) > max_str:
        return value[:max_str] + f"…(+{len(value) - max_str} chars)"
    return value


def is_ok_biz_code(code: Any, *, allow_redacted: bool = False) -> bool:
    """判断业务响应体中的 `code` 字段是否表示成功。"""
    if code is None:
        return True
    # bool 是 int 的子类。先区分布尔值，避免把 False 当作成功码 0。
    if isinstance(code, bool):
        return code is True
    if isinstance(code, int):
        return code in (0, 200)
    if isinstance(code, str):
        if allow_redacted and code == "[REDACTED]":
            return True
        return code in OK_BIZ_STR_CODES
    return False


def is_empty_err_code(err_code: Any) -> bool:
    """判断 `errCode` / `err_code` 字段是否为空或成功占位值。"""
    if err_code is None or err_code is False:
        return True
    if isinstance(err_code, bool):
        return False
    if isinstance(err_code, int):
        return err_code == 0
    if isinstance(err_code, str):
        return err_code in ("", "0")
    return False


def extract_business_error(
    payload: Any,
    *,
    allow_redacted_code: bool = False,
) -> dict[str, Any] | None:
    """识别 HTTP 2xx JSON 响应中的软业务错误。

    覆盖国内业务系统常见的三种错误封装：`success=false`、`errCode/err_code` 非零非空、
    以及 `code` 非 `0/200/OK/SUCCESS`。无错误时返回 `None`。
    """
    if not isinstance(payload, dict):
        return None
    # 显式失败标记优先于通用状态码，有些服务会同时返回 success=false 和 code=200。
    if payload.get("success") is False:
        return {
            "code": payload.get("code"),
            "success": False,
            "message": str(payload.get("msg") or payload.get("message") or payload.get("error") or "success=false")[:300],
        }
    if "errCode" in payload or "err_code" in payload:
        err_code = payload.get("errCode") if "errCode" in payload else payload.get("err_code")
        if not is_empty_err_code(err_code):
            return {
                "code": err_code,
                "errCode": err_code,
                "message": str(payload.get("errMsg") or payload.get("msg") or payload.get("message") or "")[:300],
            }
    if "code" in payload and not is_ok_biz_code(payload.get("code"), allow_redacted=allow_redacted_code):
        return {
            "code": payload.get("code"),
            "message": str(payload.get("msg") or payload.get("message") or payload.get("error") or "")[:300],
        }
    return None


def clip_str(value: Any, max_len: int, default: str = "") -> str:
    """将任意值安全转为字符串并按字符数截断，避免触发 MySQL 严格模式 1406 错误。"""
    if value is None:
        return default[:max_len]
    text = str(value).strip()
    if not text:
        return default[:max_len]
    return text[:max_len]


def safe_slug(raw: str, *, default: str = "item", max_len: int = 80) -> str:
    """将文本清洗为安全的目录/文件标识（保留字母、数字、下划线、点与连字符）。"""
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]+", "_", (raw or "").strip()).strip("._-")
    return (cleaned or default)[:max_len]


def safe_upload_filename(raw: str | None, *, fallback: str = "upload.bin", max_len: int = 180) -> str:
    """剥离上传文件名中的目录穿越片段与非法控制字符，保留扩展名。"""
    base = Path((raw or "").replace("\\", "/")).name.strip()
    base = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", base).strip(". ")
    if not base:
        return fallback
    if len(base) <= max_len:
        return base
    stem = Path(base).stem
    suffix = Path(base).suffix[:20]
    keep = max(1, max_len - len(suffix))
    return f"{stem[:keep]}{suffix}"


def is_path_under(path: Path, roots: Iterable[Path]) -> bool:
    """判断 `path` 解析后的真实路径是否位于任一允许根目录之下（防软链逃逸）。"""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    for root in roots:
        try:
            if resolved.is_relative_to(root.expanduser().resolve()):
                return True
        except OSError:
            continue
    return False


def md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """将表头与行数据渲染为标准 GitHub 风格 Markdown 表格，自动转义竖线与换行。"""
    def _cell(val: Any) -> str:
        return str("" if val is None else val).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()

    head = [_cell(h) for h in headers]
    if not head:
        return ""
    lines = [
        "| " + " | ".join(head) + " |",
        "| " + " | ".join(["---"] * len(head)) + " |",
    ]
    for row in rows:
        padded = list(row)[: len(head)] + [""] * max(0, len(head) - len(row))
        lines.append("| " + " | ".join(_cell(v) for v in padded) + " |")
    return "\n".join(lines)


def sandbox_resource_name(task_id: str) -> str:
    """根据任务 ID 生成符合 Docker 容器与 Kubernetes Job 命名规范的资源名。"""
    clean = "".join(ch for ch in (task_id or "").lower() if ch.isalnum())[:18] or uuid.uuid4().hex[:10]
    return f"aqa-task-{clean}"


def normalize_optional_model(value: str | None) -> str | None:
    """清洗 API 请求中的可选模型别名字段（空白串归一化为 `None`）。"""
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def mcp_text(payload: Any, is_error: bool = False) -> dict[str, Any]:
    """构造进程内 MCP 工具的标准文本返回结构。"""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["is_error"] = True
    return out


def resolve_vision_route(
    project_id: str = "platform",
    *,
    allow_fallback_to_supported: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """解析多模态识图模型对应的 `(proxy_url, task_token, model_alias)`。

    优先读取 `routes.vision`；当 `allow_fallback_to_supported=True` 时，若未配置
    `routes.vision`，回退至首个声明 `supports_vision: true` 的模型。
    """
    from aqa.config import RuntimeSettings, load_models
    from aqa.secrets import sign_task_token

    try:
        models = load_models()
        alias = models.routes.get("vision")
        if not alias or alias not in models.models:
            alias = None
            if allow_fallback_to_supported:
                for name, meta in models.models.items():
                    if isinstance(meta, dict) and meta.get("supports_vision"):
                        alias = name
                        break
        if not alias:
            return None, None, None
        settings = RuntimeSettings()
        token = (
            sign_task_token(
                settings.task_token_secret,
                task_id="vision",
                project=project_id,
                workflow="vision",
                model=alias,
            )
            if settings.task_token_secret
            else None
        )
        return settings.proxy_url, token, alias
    except Exception:  # noqa: BLE001
        return None, None, None


def call_proxy_messages(
    *,
    messages: list[dict[str, Any]],
    model: str,
    workflow: str,
    project_id: str = "platform",
    task_id: str | None = None,
    system: str | None = None,
    max_tokens: int = 2048,
    temperature: float | None = None,
    timeout_s: float = 90.0,
    proxy_url: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """通过 Provider Proxy 发送单轮 Anthropic `/v1/messages` 请求并返回 JSON 响应。

    当未显式传入 `token` 且配置了 `AQA_TASK_TOKEN_SECRET` 时，自动签发短效 HMAC 任务令牌。
    """
    from aqa.config import RuntimeSettings
    from aqa.secrets import sign_task_token

    settings = RuntimeSettings()
    base = (proxy_url or settings.proxy_url).rstrip("/")
    auth_token = token
    if auth_token is None and settings.task_token_secret:
        auth_token = sign_task_token(
            settings.task_token_secret,
            task_id=task_id or f"{workflow}-{uuid.uuid4().hex[:8]}",
            project=project_id,
            workflow=workflow,
            model=model,
        )

    headers = {"anthropic-version": "2023-06-01", "content-type": "application/json"}
    if auth_token:
        headers["authorization"] = f"Bearer {auth_token}"

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens),
        "messages": messages,
    }
    if system:
        body["system"] = system
    if temperature is not None:
        body["temperature"] = temperature

    resp = httpx.post(f"{base}/v1/messages", headers=headers, json=body, timeout=timeout_s)
    resp.raise_for_status()
    return resp.json()

"""内部模型接口。鉴权先于配置读取，Redis 配额覆盖整个上游响应。"""

import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Request
from redis.exceptions import RedisClusterException, RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse

from aqa.coordination.redis_client import cache
from aqa.db.session import get_engine
from aqa.secrets import SecretError, verify_task_token

from . import quota, records, upstream
from .stream import ChatStream, Usage, events, frame
from .translate import compact, message, to_chat

log = logging.getLogger(__name__)
router = APIRouter(prefix="/proxy", include_in_schema=False)
_ERRORS = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    529: "overloaded_error",
}
_ROUTES = {
    ("GET", "models"),
    ("POST", "messages/count_tokens"),
    ("POST", "messages"),
    ("POST", "chat/completions"),
}


class ProxyError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail

    def response(self):
        kind = _ERRORS.get(self.status, "api_error" if self.status >= 500 else "invalid_request_error")
        headers = {"retry-after": "2"} if self.status == 429 else {}
        return JSONResponse(
            {"type": "error", "error": {"type": kind, "message": self.detail}}, self.status, headers
        )


def _ready():
    cache().ping()
    with get_engine().connect() as conn:
        records.check_store(conn)


def _identity(request: Request, settings: upstream.Settings):
    auth = re.fullmatch(r"Bearer\s+(.+)", request.headers.get("authorization", "").strip(), re.IGNORECASE)
    token = (auth[1] if auth else request.headers.get("x-api-key", "")).strip()
    if not token:
        raise ProxyError(401, "Missing task token")
    try:
        return verify_task_token(settings.task_token_secret, token)
    except (SecretError, ValueError) as exc:
        raise ProxyError(401, "Task token expired" if "过期" in str(exc) else "Invalid task token") from None


async def _body(request: Request, limit: int) -> dict:
    if int(request.headers.get("content-length", 0)) > limit:
        raise ProxyError(413, f"Request body too large (limit {limit} bytes)")
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > limit:
            raise ProxyError(413, f"Request body too large (limit {limit} bytes)")
        raw.extend(part)
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ProxyError(400, "Request body must be a JSON object")
    return body


async def _route(request: Request, path: str, rid: str) -> Response:
    settings = request.app.state.proxy_settings
    path = re.sub(r"/+", "/", path.lower()).strip("/")
    if request.method in ("GET", "HEAD") and path in ("health", "ready"):
        if path == "ready":
            try:
                if len(settings.task_token_secret) < 32:
                    raise ValueError
                await asyncio.to_thread(_ready)
            except (SQLAlchemyError, RedisError, RedisClusterException, ValueError):
                raise ProxyError(503, "Model proxy dependencies unavailable") from None
        return JSONResponse({"ok": True})
    path = re.sub(r"^(?:api/)?v1/", "", path)
    if (request.method, path) not in _ROUTES:
        raise ProxyError(404, "Not found")
    identity = _identity(request, settings)
    try:
        providers, models, trace = await asyncio.to_thread(upstream.snapshot)
    except (SQLAlchemyError, ValueError, KeyError, TypeError):
        log.error("模型配置读取失败 request_id=%s", rid)
        raise ProxyError(503, "Model configuration unavailable") from None
    if path == "models":
        data = [
            {
                "id": k,
                "display_name": k,
                "owned_by": m.provider,
                "type": "model",
                "object": "model",
                "created_at": "1970-01-01T00:00:00Z",
            }
            for k, m in models.items()
        ]
        return JSONResponse(
            {
                "object": "list",
                "data": data,
                "has_more": False,
                "first_id": next(iter(models), None),
                "last_id": next(reversed(models), None),
            }
        )
    if not models:
        raise ProxyError(503, "尚未配置模型，请管理员先在「AI 模型」页面添加模型")
    body = await _body(request, settings.proxy_max_body_bytes)
    if path == "messages/count_tokens":
        return JSONResponse({"input_tokens": max(1, (len(compact(body).encode("utf-16-le")) + 5) // 6)})
    name = (body.get("model") or "").strip()
    alias = name
    if alias not in models and (not name or name.lower().startswith("claude")):
        alias = (identity.get("mdl") or "").strip()
    if alias not in models:
        raise ProxyError(400, f'未知模型别名 "{name}"；可用别名：{", ".join(models)}')
    model = models[alias]
    if path == "chat/completions" and model.native:
        raise ProxyError(400, "该模型使用 anthropic_messages 协议，请改用 /v1/messages")
    translated = path == "messages" and not model.native
    outbound = (
        to_chat(body, model.upstream_model, model.supports_vision)
        if translated
        else dict(body, model=model.upstream_model)
    )
    if not model.native and model.enable_thinking:
        kwargs = outbound.get("chat_template_kwargs")
        outbound["chat_template_kwargs"] = {
            **(kwargs if isinstance(kwargs, dict) else {}),
            "enable_thinking": True,
        }

    fields = {
        "request_id": rid,
        "project_id": identity["prj"],
        "task_id": identity["tid"],
        "workflow": identity["wf"],
        "model_alias": alias,
        "provider": model.provider,
        "upstream_model": model.upstream_model,
        "endpoint": path.replace("/", "_"),
        "stream": body.get("stream") is True,
    }
    return Forward(
        request, fields, model, providers[model.provider], trace, outbound, name or alias, translated
    )


@router.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy(request: Request, path: str) -> Response:
    rid = str(uuid4())
    try:
        response = await _route(request, path, rid)
    except ProxyError as exc:
        response = exc.response()
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError, OverflowError, ClientDisconnect):
        response = ProxyError(400, "Invalid JSON request").response()
    response.headers["x-aqa-request-id"] = rid
    return response


async def _error_body(response):
    raw = bytearray()
    with suppress(TimeoutError, httpx.HTTPError):
        async with asyncio.timeout(2):
            async for part in response.aiter_bytes():
                raw.extend(part[: 16384 - len(raw)])
                if len(raw) >= 16384:
                    break
    return bytes(raw)


def _detail(raw: bytes):
    text = raw.decode("utf-8", "replace").strip()
    with suppress(ValueError, AttributeError):
        data = json.loads(text)
        error = data.get("error") or data
        text = error if isinstance(error, str) else error.get("message") or data.get("msg") or text
    return records.redact(str(text))[:2000]


class Forward(Response):
    """在同一 ASGI 调用中管理连接、断连监听、响应背压与最终记录。"""

    def __init__(self, request, fields, model, provider, trace, outbound, requested, translated):
        super().__init__()
        self.request = request
        self.settings = request.app.state.proxy_settings
        self.fields = fields
        self.rid = fields["request_id"]
        self.alias = fields["model_alias"]
        self.model, self.provider = model, provider
        self.url = model.url(request.url.query)
        self.requested, self.translated = requested, translated
        self.raw = compact(outbound).encode()
        self.trace = None
        self.preview = bytearray()
        self.preview_limit = trace.max_preview_bytes if trace.enabled else 0
        if trace.enabled:
            self.trace = {"request_body": outbound, "upstream_url": self.url.split("?")[0]}
        self.usage = Usage()
        self.started = False
        self.sse = False
        self.outcome = "failed"
        self.error = None

    def _capture(self, chunk):
        if self.trace:
            self.trace["response"]["body_bytes"] += len(chunk)
            self.preview.extend(chunk[: self.preview_limit - len(self.preview)])

    async def _chunks(self, response):
        translator = ChatStream(self.requested, self.usage) if self.translated else None
        buffer = bytearray()
        overflow = False

        def consume(chunk, final=False):
            for data in events(buffer, chunk, final=final):
                if data is None:
                    continue
                self.usage.observe(data)
                if translator:
                    yield from translator.push(data)

        async for chunk in response.aiter_bytes():
            self._capture(chunk)
            if self.sse:
                for part in consume(chunk):
                    yield part
            elif not overflow:
                if len(buffer) + len(chunk) <= 8 * 1024**2:
                    buffer.extend(chunk)
                else:
                    overflow = True
                    buffer.clear()
            if not translator:
                yield chunk
        if self.sse:
            for part in consume(b"", True):
                yield part
            if translator:
                for part in translator.finish():
                    yield part
        elif buffer:
            with suppress(ValueError, AttributeError, TypeError):
                self.usage.observe(json.loads(buffer))

    async def _response(self, response):
        status = response.status_code
        headers = upstream.response_headers(response.headers, self.translated)
        if self.trace:
            self.trace["response"] = {"status": status, "headers": dict(response.headers), "body_bytes": 0}
        if not response.is_success:
            raw = await _error_body(response)
            self._capture(raw)
            self.error = f"Upstream HTTP {status}: {_detail(raw)}"
            if 300 <= status < 400:
                raise ProxyError(502, f"Upstream returned redirect HTTP {status}")
            if self.translated:
                raise ProxyError(status, self.error)
            return Response(raw, status, headers)
        self.sse = "text/event-stream" in response.headers.get("content-type", "").lower()
        if self.translated and not self.sse:
            raw = await response.aread()
            self._capture(raw)
            data = json.loads(raw)
            self.usage.observe(data)
            return JSONResponse(message(self.requested, self.usage.tokens, data), status, headers)
        if self.translated:
            headers.update({"content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"})
        return StreamingResponse(self._chunks(response), status, headers)

    async def _send(self, response, send):
        response.headers["x-aqa-request-id"] = self.rid
        self.status_code = response.status_code
        self.started = True
        if isinstance(response, StreamingResponse):
            await response.stream_response(send)
        else:
            await response(self.request.scope, self.request.receive, send)

    async def _exchange(self, send):
        try:
            headers = upstream.forward_headers(self.request.headers, self.model, self.provider)
        except (InvalidTag, SecretError, ValueError):
            raise ProxyError(500, "模型凭据不可用，请检查 API Key 与 AQA_SECRET_KEY") from None
        if self.trace:
            self.trace["upstream_headers"] = headers
        # 只共享连接池。单次 transport 调用不跟随跳转，也不会跨请求保存 Cookie。
        req = httpx.Request("POST", self.url, headers=headers, content=self.raw)
        response = await self.request.app.state.proxy_transport.handle_async_request(req)
        try:
            await self._send(await self._response(response), send)
            if response.is_success:
                self.outcome = "completed"
        finally:
            await response.aclose()

    async def _watch(self, task):
        while True:
            if (await self.request.receive())["type"] == "http.disconnect":
                task.cancel()
                return

    async def _run(self, send):
        async with asyncio.timeout(self.settings.proxy_upstream_timeout_ms / 1000):
            await self._exchange(send)

    async def __call__(self, scope, receive, send):
        start = time.monotonic()
        reserved = False
        try:
            try:
                reserved = await asyncio.to_thread(
                    quota.reserve,
                    self.alias,
                    self.rid,
                    self.settings.model_limits,
                    self.settings.proxy_upstream_timeout_ms,
                )
            except (RedisError, RedisClusterException, ValueError):
                raise ProxyError(503, "Model quota service unavailable") from None
            if not reserved:
                raise ProxyError(429, "Model concurrency limit reached")
            task = asyncio.create_task(self._run(send))
            watcher = asyncio.create_task(self._watch(task))
            try:
                await task
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
        except ProxyError as exc:
            self.error = exc.detail
            await self._send(exc.response(), send)
        except asyncio.CancelledError:
            if self.usage.complete or self.outcome == "completed":
                self.outcome = "completed"
            else:
                self.outcome, self.error = "cancelled", "client closed connection"
            if not self.started:
                await self._send(Response(status_code=499), send)
            if asyncio.current_task().cancelling():
                raise
        except Exception as exc:  # noqa: BLE001 - 上游异常可能包含密钥，统一返回请求 ID
            timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException))
            log.warning("上游请求失败 request_id=%s reason=%s", self.rid, type(exc).__name__)
            self.error = "Upstream model request timed out" if timeout else "Upstream model request failed"
            detail = f"{self.error} (request_id={self.rid})"
            if not self.started:
                await self._send(ProxyError(504 if timeout else 502, detail).response(), send)
            else:
                body = b""
                if self.sse and self.fields["endpoint"] == "messages":
                    body = frame("error", error={"type": "api_error", "message": detail})
                await send({"type": "http.response.body", "body": body})
        finally:
            duration = round((time.monotonic() - start) * 1000)
            if reserved:
                with suppress(Exception):
                    await asyncio.to_thread(quota.release, self.alias, self.rid)
            await asyncio.to_thread(self._record, duration)

    def _record(self, duration):
        now = datetime.now(UTC)
        fields = dict(self.fields, duration_ms=duration, outcome=self.outcome, error=self.error)
        if self.trace:
            self.trace.update(fields, ts=now.isoformat(), project=fields["project_id"])
            if response := self.trace.get("response"):
                text = self.preview.decode("utf-8", "replace").strip()
                response.update(preview=text, truncated=response["body_bytes"] > len(self.preview))
                with suppress(ValueError, RecursionError):
                    response["preview"] = json.loads(text)
        records.save(dict(fields, **self.usage.tokens, status=self.status_code, created_at=now), self.trace)

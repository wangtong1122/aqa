"""使用临时 Redis、独立平台库和真实 HTTP 上游验证内置模型代理。"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import httpx
import pytest
import redis
from fastapi.testclient import TestClient

from aqa.api.app import create_app
from aqa.config import ModelsConfig
from aqa.coordination.redis_client import cache
from aqa.db.model_configs import encode_models
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import ModelConfigRow, ModelRequestRow
from aqa.secrets import generate_master_key, sign_task_token


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeOpenAIHandler(BaseHTTPRequestHandler):
    last_body: ClassVar[dict] = {}
    last_auth: ClassVar[str] = ""

    def log_message(self, format: str, *args) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        _FakeOpenAIHandler.last_body = json.loads(self.rfile.read(length) or b"{}")
        _FakeOpenAIHandler.last_auth = self.headers.get("Authorization", "")
        resp = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": _FakeOpenAIHandler.last_body.get("model", "fake-model"),
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "list_accounts", "arguments": "{}"},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 321, "completion_tokens": 45, "total_tokens": 366},
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(resp).encode())


@pytest.fixture
def proxy_redis(tmp_path, monkeypatch):
    """连独立的临时 Redis，验证内置代理的真实限流脚本，不接触开发库。"""
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("联调需安装 redis-server")
    port = _free_port()
    with subprocess.Popen(
        [
            executable,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--requirepass",
            "test-password",
        ],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
    ) as server:
        try:
            monkeypatch.setenv("AQA_REDIS_PORT", str(port))
            monkeypatch.setattr("aqa.coordination.redis_client.Redis", redis.Redis)
            for _ in range(60):
                try:
                    if cache().ping():
                        break
                except redis.ConnectionError:
                    time.sleep(0.05)
            else:
                pytest.fail("临时 Redis 启动失败")
            yield cache()
            cache().close()
        finally:
            server.terminate()


SECRET = "interop-secret-key-at-least-32-chars-long"


def signed(**overrides):
    fields = {"task_id": "TASK-INTEROP", "project": "finops", "workflow": "case_design", "model": "glm"}
    return sign_task_token(SECRET, **(fields | overrides))


def store(config):
    with session_scope() as db:
        db.merge(
            ModelConfigRow(scope="global", config_json=encode_models(ModelsConfig.model_validate(config)))
        )


@pytest.fixture
def platform(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("AQA_MODEL_LIMITS", '{"glm":1}')
    reset_engine()
    init_db()
    try:
        yield
    finally:
        reset_engine()


def config(url="https://model.test/v3?key=hide-me"):
    return {
        "proxy": {"trace": {"enabled": True, "max_preview_bytes": 4096}},
        "providers": {"p": {"type": "openai"}},
        "models": {
            "glm": {
                "provider": "p",
                "protocol": "openai_chat",
                "api_key": "upstream-real-key",
                "upstream_url": url,
                "upstream_model": "GLM-5.1",
                "enable_thinking": True,
            }
        },
        "routes": {"default": "glm"},
    }


def recorded(response):
    with session_scope() as db:
        row = db.get(ModelRequestRow, response.headers["x-aqa-request-id"])
        assert row
        db.expunge(row)
        return row


def test_proxy_interop(platform, proxy_redis):
    with HTTPServer(("127.0.0.1", 0), _FakeOpenAIHandler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            store(config(f"http://127.0.0.1:{server.server_port}/v1/chat/completions"))
            with TestClient(create_app()) as client:
                assert client.get("/proxy/ready").is_success
                client.headers["authorization"] = "Bearer " + signed()
                response = client.post(
                    "/proxy/v1/messages",
                    json={
                        "model": "claude-3-5-haiku-latest",
                        "max_tokens": 256,
                        "messages": [{"role": "user", "content": "列出账号"}],
                        "tools": [{"name": "list_accounts", "input_schema": {"type": "object"}}],
                    },
                )
                assert response.status_code == 200, response.text
                data = response.json()
                assert data["stop_reason"] == "tool_use"
                assert data["content"][0]["name"] == "list_accounts"
                assert _FakeOpenAIHandler.last_auth == "Bearer upstream-real-key"
                assert _FakeOpenAIHandler.last_body["model"] == "GLM-5.1"
                rec = recorded(response)
                assert rec.outcome == "completed" and rec.project_id == "finops"
                assert (rec.input_tokens, rec.output_tokens) == (321, 45)
                assert rec.trace["upstream_headers"]["authorization"] == "[REDACTED]"
                assert proxy_redis.zcard("aqa_unit:inflight:glm") == 0
                from aqa.provider_proxy import quota

                assert quota.reserve("glm", "other", {"glm": 1}, 2000)
                blocked = client.post("/proxy/messages", json={})
                assert blocked.status_code == 429 and blocked.headers["retry-after"] == "2"
                assert recorded(blocked).outcome == "failed"
        finally:
            server.shutdown()


@pytest.fixture
def client(platform, monkeypatch):
    from aqa.provider_proxy import quota

    monkeypatch.setattr(quota, "reserve", lambda *_: True)
    monkeypatch.setattr(quota, "release", lambda *_: None)
    with TestClient(create_app(), base_url="http://testserver/proxy/") as client:
        client.headers["x-api-key"] = signed()
        yield client


def test_auth_configuration_and_limits(client, monkeypatch):
    from aqa.provider_proxy import quota

    assert client.get("health").is_success
    assert client.get("v1/models").json()["data"] == []
    assert client.post("messages", json={}).status_code == 503
    store(config())
    assert client.get("api/v1/models").json()["first_id"] == "glm"
    assert client.post("messages/count_tokens", json={"messages": []}).json()["input_tokens"] == 5
    for value in ("", signed(ttl_s=-10), signed() + "!", signed()[:-3], "aqa1.bad.token"):
        assert client.get("models", headers={"x-api-key": value}).status_code == 401
    assert client.post("messages", json={"model": "other"}).status_code == 400
    assert client.post("messages", content="{").status_code == 400
    assert client.post("messages", json=[]).status_code == 400
    client.app.state.proxy_settings.proxy_max_body_bytes = 5
    assert client.post("messages", content=b'{"model":"glm"}').status_code == 413

    def unavailable(*args):
        raise redis.ConnectionError()

    monkeypatch.setattr(quota, "reserve", unavailable)
    assert client.post("messages", json={}).status_code == 503
    with session_scope() as db:
        db.get(ModelConfigRow, "global").config_json = "bad"
    assert client.get("models").status_code == 503
    assert client.get("models", headers={"x-api-key": ""}).status_code == 401


def test_reload_isolation_and_trace(client):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2},
            },
            headers={"x-request-id": "orig", "set-cookie": "private", "x-aqa-request-id": "fake"},
        )

    client.app.state.proxy_transport = httpx.MockTransport(upstream)
    cfg = config()
    for key in ["one", "two"]:
        cfg["models"]["glm"]["api_key"] = key
        store(cfg)
        r = client.post(
            "v1/chat/completions?extra=drop",
            json={
                "model": "glm",
                "messages": [],
                "password": "hidden",
                "chat_template_kwargs": {"extra": True},
            },
            headers={"cookie": "bad", "anthropic-version": "no"},
        )
        assert r.is_success
        sent = calls[-1]
        assert str(sent.url) == "https://model.test/v3/chat/completions?key=hide-me"
        assert sent.headers["authorization"] == "Bearer " + key
        assert not {"cookie", "x-api-key", "anthropic-version"}.intersection(sent.headers)
        assert json.loads(sent.content)["chat_template_kwargs"] == {"extra": True, "enable_thinking": True}
        assert r.headers["x-aqa-upstream-request-id"] == "orig" and "set-cookie" not in r.headers
        row = recorded(r)
        assert row.outcome == "completed" and row.input_tokens == 12
        assert row.trace["request_body"]["password"] == "[REDACTED]"
        assert "hide-me" not in str(row.trace) and "private" not in str(row.trace)
    cfg["models"]["glm"]["api_key"] = "enc:v1:bad"
    store(cfg)
    assert client.post("messages", json={}).status_code == 500
    cfg["models"]["glm"]["protocol"] = "anthropic_messages"
    store(cfg)
    assert client.post("messages", json={}).status_code == 503
    assert len(calls) == 2


class Fragments(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        for b in self.content:
            yield bytes([b])


def sse(chunks):
    return b"".join(
        b"data: " + json.dumps(chunk, ensure_ascii=False).encode() + b"\r\n\r\n" for chunk in chunks
    )


def test_cangqiong_split_stream(client):
    import base64

    cfg = config()
    cfg["providers"]["p"] = {
        "type": "cangqiong",
        "authorization_prefix": "bearer",
        "data_return_headers": {"x-info": "中文"},
    }
    store(cfg)
    out = (
        sse(
            [
                {"choices": [{"delta": {"reasoning_content": "思考"}}]},
                {"choices": [{"delta": {"content": "正文"}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [{"index": 0, "id": "a", "function": {"arguments": '{"a":'}}]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "function": {"name": "one"}},
                                    {"index": 1, "function": {"name": "two"}},
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3}},
            ]
        )
        + b"data: [DONE]"
    )

    def upstream(request):
        assert json.loads(request.content)["stream_options"] == {"include_usage": True}
        assert base64.b64decode(request.headers["x-info"]).decode() == "中文"
        auth = json.loads(base64.b64decode(request.headers["authorization"].removeprefix("Bearer ")))
        assert auth["appid"] == "nlzxglfx" and auth["csid"].startswith("nlzxglfx")
        return httpx.Response(200, stream=Fragments(out), headers={"content-type": "text/event-stream"})

    client.app.state.proxy_transport = httpx.MockTransport(upstream)
    r = client.post("v1/messages", json={"stream": True})
    assert r.is_success, r.text
    data = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    assert data[0]["type"] == "message_start" and data[-1]["type"] == "message_stop"
    assert [d["content_block"]["type"] for d in data if "content_block" in d] == [
        "thinking",
        "text",
        "tool_use",
        "tool_use",
    ]
    args = [d["delta"]["partial_json"] for d in data if "partial_json" in d.get("delta", {})]
    assert args == ['{"a":', "1}", "{}"]
    assert "正文" in r.text and "思考" in r.text
    assert data[-2]["delta"]["stop_reason"] == "tool_use"
    assert data[-2]["usage"] == {"input_tokens": 10, "output_tokens": 3}
    assert recorded(r).output_tokens == 3


def test_native_anthropic_passthrough(client):
    cfg = config()
    cfg["providers"]["p"] = {"type": "anthropic"}
    cfg["models"]["glm"]["protocol"] = "anthropic_messages"
    store(cfg)
    out = sse(
        [
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 20, "cache_read_input_tokens": 7}},
            },
            {"type": "message_delta", "usage": {"input_tokens": 0, "output_tokens": 8}},
            {"type": "message_stop"},
        ]
    )

    def upstream(req):
        assert req.headers["x-api-key"] == "upstream-real-key" and "authorization" not in req.headers
        assert req.headers["anthropic-version"] == "2023-06-01" and req.headers["anthropic-beta"] == "allowed"
        assert str(req.url) == "https://model.test/v3/messages?key=hide-me&beta=true"
        assert json.loads(req.content) == {"model": "GLM-5.1", "stream": True}
        return httpx.Response(200, stream=Fragments(out), headers={"content-type": "text/event-stream"})

    client.app.state.proxy_transport = httpx.MockTransport(upstream)
    assert client.post("chat/completions", json={}).status_code == 400
    r = client.post("messages?beta=true", json={"stream": True}, headers={"anthropic-beta": "allowed"})
    assert r.content == out
    row = recorded(r)
    assert (row.input_tokens, row.output_tokens, row.cache_read_input_tokens) == (20, 8, 7)


def test_errors_timeout_and_release(client, monkeypatch):
    import asyncio

    from aqa.provider_proxy import quota

    store(config())
    released = []
    monkeypatch.setattr(quota, "release", lambda a, r: released.append(r))

    async def slow(req):
        await asyncio.sleep(5)

    client.app.state.proxy_settings.proxy_upstream_timeout_ms = 50
    client.app.state.proxy_transport = httpx.MockTransport(slow)
    assert client.post("messages", json={}).status_code == 504
    for code in [302, 429, 500]:
        client.app.state.proxy_transport = httpx.MockTransport(
            lambda req, code=code: httpx.Response(code, json={"error": {"message": "test"}})
        )
        r = client.post("messages", json={})
        assert r.status_code == (502 if code == 302 else code)
        assert recorded(r).outcome == "failed" and r.json()["type"] == "error"
    assert len(released) == 4


def test_import_and_retry(platform, tmp_path, monkeypatch):
    from aqa.provider_proxy import records

    row = {
        "request_id": "old",
        "task_id": "t",
        "project": "p",
        "workflow": "w",
        "model_alias": "a",
        "upstream_model": "m",
        "provider": "provider",
        "endpoint": "messages",
        "stream": False,
        "status": 200,
        "outcome": "completed",
        "duration_ms": 1,
        "input_tokens": 4,
        "output_tokens": 12,
        "ts": "2026-01-02T00:00:00Z",
    }
    files = [tmp_path / "usage", tmp_path / "trace"]
    files[0].write_text(json.dumps(row))
    files[1].write_text(json.dumps({"request_id": "old", "authorization": "hidden"}))
    for i in [1, 0]:
        assert all(f"写入 {i} 条" in s for s in records.import_usage(files))
    with session_scope() as db:
        assert db.get(ModelRequestRow, "old").trace["authorization"] == "[REDACTED]"
    attempts = []

    def insert(fields):
        attempts.append(fields)
        if fields["trace"]:
            raise ValueError("hidden")

    monkeypatch.setattr(records, "_insert", insert)
    records.save({"request_id": "retry"}, {"a": "b"})
    assert attempts == [{"request_id": "retry", "trace": {"a": "b"}}, {"request_id": "retry", "trace": None}]


def test_vision_tool_translation():
    from aqa.provider_proxy.translate import to_chat

    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "abcd"}}
    body = {
        "system": [{"text": "a"}, {"text": "b"}],
        "tools": [{"name": "view", "input_schema": {"$id": "x", "items": [{"$schema": "x"}]}}],
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "分析"},
                    {"type": "tool_use", "id": "x", "name": "view", "input": {"a": 1}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "x", "content": [image]},
                    {"type": "text", "text": "next"},
                ],
            },
        ],
        "tool_choice": {"type": "any"},
    }
    translated = to_chat(body, "m", True)
    system, assistant, tool, user = translated["messages"]
    assert system["content"] == "a\n\nb" and assistant["reasoning_content"] == "分析"
    assert tool["tool_call_id"] == "x" and "image attached" in tool["content"]
    assert user["content"][1]["image_url"]["url"] == "data:image/png;base64,abcd"
    assert translated["tools"][0]["function"]["parameters"] == {"items": [{}]}
    assert translated["tool_choice"] == "required"
    assert "mcp__aqa__inspect_image" in to_chat(body, "m", False)["messages"][2]["content"]


@pytest.mark.parametrize("mode", ["disconnect", "timeout"])
async def test_stream_cleanup(platform, monkeypatch, mode):
    import asyncio

    from aqa.provider_proxy import quota

    store(config())
    released = []
    monkeypatch.setattr(quota, "reserve", lambda *_: True)
    monkeypatch.setattr(quota, "release", lambda a, r: released.append(r))
    closed = asyncio.Event()

    class Hanging(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse([{"choices": [{"delta": {"content": "partial"}}]}])
            await asyncio.sleep(10)

        async def aclose(self):
            closed.set()

    app = create_app()
    queue = asyncio.Queue()
    queue.put_nowait({"type": "http.request", "body": b'{"stream":true}'})
    output = []

    async def send(message):
        output.append(message)
        if mode == "disconnect" and b"partial" in message.get("body", b""):
            queue.put_nowait({"type": "http.disconnect"})

    async with app.router.lifespan_context(app):
        app.state.proxy_settings.proxy_upstream_timeout_ms = 100 if mode == "timeout" else 3000
        app.state.proxy_transport = httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Hanging())
        )
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/proxy/v1/messages",
            "query_string": b"",
            "headers": [(b"x-api-key", signed().encode())],
            "scheme": "http",
            "http_version": "1.1",
        }
        await asyncio.wait_for(app(scope, queue.get, send), timeout=2)
    assert closed.is_set() and len(released) == 1
    with session_scope() as db:
        row = db.get(ModelRequestRow, released[0])
        assert row.status == 200 and row.outcome == ("failed" if mode == "timeout" else "cancelled")
    assert any(b"event: error" in m.get("body", b"") for m in output) == (mode == "timeout")


async def test_upload_can_call_vision_on_same_api_loop(platform, monkeypatch, tmp_path):
    """上传解析中的同步识图请求必须允许同一 API 实例继续处理请求。"""
    import asyncio
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import UploadFile
    from PIL import Image

    from aqa.api.routers import requirements, rules_knowledge
    from aqa.ingest import parser
    from aqa.provider_proxy import quota

    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(quota, "reserve", lambda *_: True)
    monkeypatch.setattr(quota, "release", lambda *_: None)
    monkeypatch.setattr(rules_knowledge, "assert_project_access", lambda *_: None)
    cfg = config()
    cfg["routes"]["vision"] = "glm"
    store(cfg)
    loop = asyncio.get_running_loop()
    data = io.BytesIO()
    Image.new("RGB", (20, 20)).save(data, format="PNG")

    def upload():
        return UploadFile(io.BytesIO(data.getvalue()), filename="demo.png")

    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://local") as api,
    ):
        app.state.proxy_transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "vision-ok"}}]})
        )

        def call(**kwargs):
            assert threading.current_thread() is not threading.main_thread()
            request = api.post(
                "/proxy/v1/messages",
                headers={"x-api-key": kwargs["token"]},
                json={"model": kwargs["model"], "messages": kwargs["messages"]},
            )
            return asyncio.run_coroutine_threadsafe(request, loop).result(timeout=3).raise_for_status().json()

        monkeypatch.setattr(parser, "call_proxy_messages", call)
        rows = await requirements._parse_files("p", "v", [upload()], "prd")
        assert "vision-ok" in rows[0].parsed_md
        result = await rules_knowledge.import_history_files(
            "p", "history_req", [upload()], SimpleNamespace(username="qa"), Mock()
        )
        assert "vision-ok" in result["imported"][0]["content_md"]


def test_trace_redaction_preserves_counts_and_drops_images_and_secrets():
    from aqa.provider_proxy.records import redact

    trace = redact(
        {
            "max_tokens": 128,
            "input_tokens": 32,
            "image_url": {"url": "data:image/png;base64,abcd"},
            "source": {"type": "base64", "data": "abcd"},
            "arguments": '{"password":"hidden"}',
            "apiKey": "hidden",
            "text": "Bearer hidden",
            "access_token": "hidden",
        }
    )
    assert trace["max_tokens"] == 128 and trace["input_tokens"] == 32
    assert "hidden" not in str(trace) and "abcd" not in str(trace)


def test_stream_does_not_repeat_tool_after_text():
    from aqa.provider_proxy.stream import ChatStream, Usage

    stream = ChatStream("glm", Usage())
    frames = list(
        stream.push({"choices": [{"delta": {"tool_calls": [{"id": "first", "function": {"name": "view"}}]}}]})
    )
    frames.extend(stream.push({"choices": [{"delta": {"content": "text"}}]}))
    frames.extend(
        stream.push({"choices": [{"delta": {"tool_calls": [{"function": {"arguments": '{"q":1}'}}]}}]})
    )
    frames.extend(stream.finish())
    assert any(b"partial_json" in part and b"q" in part for part in frames)
    assert b"".join(frames).count(b'"id":"first"') == 1

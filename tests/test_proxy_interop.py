"""跨语言联调测试：Python 签发的任务 token + Anthropic 请求 <-> Node Provider Proxy <-> 假 OpenAI 上游 -> 用量记录校验。"""

from __future__ import annotations

import json
import os
import selectors
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import httpx
import pytest

from aqa.secrets import sign_task_token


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
def proxy_redis(tmp_path):
    """连独立的临时 Redis，验证 Node 代理的真实限流脚本，不接触开发库。"""
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("跨语言联调需安装 redis-server")
    port = _free_port()
    with subprocess.Popen(
        [executable, "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no",
         "--requirepass", "test-password"],
        cwd=tmp_path, stdout=subprocess.DEVNULL,
    ) as server:
        try:
            yield str(port)
        finally:
            server.terminate()


def test_python_to_node_provider_proxy_interop(tmp_path: Path, proxy_redis: str) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proxy_entry = repo_root / "services" / "provider-proxy" / "dist" / "server.js"
    if not proxy_entry.exists():
        pytest.skip("provider-proxy 尚未构建（npm run build）")

    # 1. 启动假 OpenAI 上游
    upstream = HTTPServer(("127.0.0.1", 0), _FakeOpenAIHandler)
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    # 2. 用内存快照启动真实 Node 代理，避免接触开发库
    proxy_port = _free_port()
    secret = "interop-secret-key-at-least-32-chars-long"
    cfg = {
        "proxy": {
            "host": "127.0.0.1",
            "port": proxy_port,
            "task_token_secret_env": "AQA_TASK_TOKEN_SECRET",
            "allow_unauthenticated": False,
            "trace": {"enabled": True, "max_preview_bytes": 4096},
        },
        "providers": {"local-openai": {"type": "openai"}},
        "models": {
            "glm-5.1": {
                "provider": "local-openai",
                "api_key_env": "LOCAL_OPENAI_API_KEY",
                "protocol": "openai_chat",
                "upstream_url": f"http://127.0.0.1:{up_port}/v1/chat/completions",
                "upstream_model": "GLM-5.1",
                "enable_thinking": True,
            }
        },
        "routes": {"default": "glm-5.1"},
    }
    # 指定隔离测试库时验证实际写入，默认通过管道检查代理提交的记录。
    launcher = """
        import { databaseLoader, openModelDatabase } from "./database.js";
        import { createProxyApp, createProxyContext } from "./proxy.js";
        import { silentLogger } from "./logger.js";
        const load = databaseLoader(process.env, async () => process.env.TEST_SNAPSHOT);
        const cfg = await load();
        const db = process.env.AQA_TEST_PROXY_MYSQL_URL
          ? openModelDatabase({ AQA_PROXY_DATABASE_URL: process.env.AQA_TEST_PROXY_MYSQL_URL })
          : undefined;
        const recorder = db?.recorder ?? {
          ready: async () => {},
          record: async (entry, trace) => console.log(JSON.stringify({ ...entry, trace })),
        };
        const ctx = createProxyContext(cfg, process.env, silentLogger, recorder);
        ctx.loadModels = load;
        createProxyApp(ctx).server.listen(cfg.port, cfg.host);
    """
    env = {
        **os.environ,
        "AQA_HOME": str(tmp_path),
        "AQA_REDIS_PORT": proxy_redis,
        "TEST_SNAPSHOT": json.dumps(cfg),
        "AQA_TASK_TOKEN_SECRET": secret,
        "LOCAL_OPENAI_API_KEY": "upstream-real-key",
        "NODE_ENV": "test",
    }
    proc = subprocess.Popen(
        ["node", "--input-type=module", "-e", launcher], cwd=proxy_entry.parent,
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        base = f"http://127.0.0.1:{proxy_port}"
        for _ in range(40):
            try:
                if httpx.get(f"{base}/ready", timeout=0.5, trust_env=False).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        else:
            raise AssertionError("provider-proxy 启动超时，请检查 Redis 和代理配置")

        # 3. 用 Python 签发任务 token，发 Anthropic /v1/messages 请求
        token = sign_task_token(secret, task_id="TASK-INTEROP", project="finops", workflow="case_design", model="glm-5.1")
        r = httpx.post(
            f"{base}/v1/messages",
            headers={"Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01"},
            json={
                "model": "claude-3-5-haiku-latest",  # 测试 claude-* 回退到 token 的 mdl 别名
                "max_tokens": 256,
                "messages": [{"role": "user", "content": "列出账号"}],
                "tools": [{"name": "list_accounts", "description": "list", "input_schema": {"type": "object"}}],
            },
            timeout=5.0,
            trust_env=False,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["type"] == "message"
        assert data["stop_reason"] == "tool_use"
        assert data["content"][0]["type"] == "tool_use"
        assert data["content"][0]["name"] == "list_accounts"
        assert _FakeOpenAIHandler.last_auth == "Bearer upstream-real-key"
        assert _FakeOpenAIHandler.last_body["model"] == "GLM-5.1"

        request_id = r.headers["x-aqa-request-id"]
        if url := os.getenv("AQA_TEST_PROXY_MYSQL_URL"):
            from sqlalchemy import create_engine, select
            from sqlalchemy.orm import Session

            from aqa.db.tables import ModelRequestRow

            engine = create_engine(url)
            try:
                for _ in range(50):
                    with Session(engine) as db:
                        row = db.scalar(select(ModelRequestRow).where(ModelRequestRow.request_id == request_id))
                        if row:
                            rec = dict(vars(row))
                            assert row.project_id == "finops"
                            db.delete(row)
                            db.commit()
                            break
                    time.sleep(0.1)
                else:
                    pytest.fail("未找到请求用量")
            finally:
                engine.dispose()
        else:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=5)
                rec = json.loads(proc.stdout.readline())
        assert rec["request_id"] == request_id
        assert rec["input_tokens"] == 321 and rec["output_tokens"] == 45
        assert rec["trace"]["request_id"] == request_id
        assert rec["trace"]["upstream_headers"]["authorization"] == "[REDACTED]"
        assert not (tmp_path / ".aqa").exists()
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        upstream.shutdown()

"""跨语言联调测试：Python 签发的任务 token + Anthropic 请求 <-> Node Provider Proxy <-> 假 OpenAI 上游 -> Python 计分卡读取用量。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
import yaml

from aqa.eval import build_scorecard
from aqa.secrets import sign_task_token
from aqa.store import Store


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


def test_python_to_node_provider_proxy_interop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proxy_entry = repo_root / "services" / "provider-proxy" / "dist" / "server.js"
    if not proxy_entry.exists():
        pytest.skip("provider-proxy 尚未构建（npm run build）")

    # 1. 启动假 OpenAI 上游
    upstream = HTTPServer(("127.0.0.1", 0), _FakeOpenAIHandler)
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    # 2. 写临时 models.yaml 并启动真实 Node provider-proxy
    proxy_port = _free_port()
    secret = "interop-secret-key-at-least-32-chars-long"
    usage_rel = ".aqa/usage/usage.jsonl"
    cfg = {
        "proxy": {
            "host": "127.0.0.1",
            "port": proxy_port,
            "task_token_secret_env": "AQA_TASK_TOKEN_SECRET",
            "allow_unauthenticated": False,
            "usage_log": usage_rel,
            "trace": {"enabled": False, "dir": ".aqa/traces", "max_preview_bytes": 4096},
        },
        "providers": {"local-openai": {"type": "openai", "api_key_env": "LOCAL_OPENAI_API_KEY"}},
        "models": {
            "glm-5.1": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": f"http://127.0.0.1:{up_port}/v1/chat/completions",
                "upstream_model": "GLM-5.1",
                "enable_thinking": True,
            }
        },
        "routes": {"default": "glm-5.1"},
    }
    cfg_path = tmp_path / "models.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    env = {
        **os.environ,
        "AQA_HOME": str(tmp_path),
        "AQA_MODELS_CONFIG": str(cfg_path),
        "AQA_TASK_TOKEN_SECRET": secret,
        "LOCAL_OPENAI_API_KEY": "upstream-real-key",
        "NODE_ENV": "test",
    }
    proc = subprocess.Popen(["node", str(proxy_entry)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        base = f"http://127.0.0.1:{proxy_port}"
        for _ in range(40):
            try:
                if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            raise AssertionError(f"provider-proxy 启动超时: {proc.stderr.read().decode() if proc.stderr else ''}")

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
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["type"] == "message"
        assert data["stop_reason"] == "tool_use"
        assert data["content"][0]["type"] == "tool_use"
        assert data["content"][0]["name"] == "list_accounts"
        assert _FakeOpenAIHandler.last_auth == "Bearer upstream-real-key"
        assert _FakeOpenAIHandler.last_body["model"] == "GLM-5.1"

        # 4. 校验 Proxy 写入的 usage.jsonl 能被 Python build_scorecard 正确聚合
        usage_file = tmp_path / usage_rel
        for _ in range(20):
            if usage_file.exists() and usage_file.stat().st_size > 0:
                break
            time.sleep(0.05)
        monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
        store = Store("finops", root=tmp_path / "workspace")
        (store.session_dir("TASK-INTEROP") / "summary.json").write_text(
            json.dumps({"task_id": "TASK-INTEROP", "model": "glm-5.1", "status": "completed", "num_turns": 2, "duration_ms": 1000}),
            encoding="utf-8",
        )
        scores, _ = build_scorecard("finops", usage_log=usage_file)
        glm = next(s for s in scores if s.model == "glm-5.1")
        assert glm.input_tokens == 321 and glm.output_tokens == 45 and glm.proxy_requests == 1
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        upstream.shutdown()

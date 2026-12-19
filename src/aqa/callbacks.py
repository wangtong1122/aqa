"""按执行实例登记回调。沙箱父进程持有数据库权限，pytest 仅通过本次运行的本机通道取件。"""

from __future__ import annotations

import json
import os
import secrets
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

from sqlalchemy import update

from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, CallbackTicketRow
from aqa.secrets import decrypt_value


def stopped(db, ticket: CallbackTicketRow) -> bool:
    task = db.get(AgentTaskRow, ticket.task_id)
    return bool(task and task.status not in ("running", "queued"))


def expire_tickets():
    """进程被强制终止时兜底清除密文。给按时收到但仍在执行业务请求的用例留出取件时间。"""
    with session_scope() as db:
        db.execute(
            update(CallbackTicketRow)
            .where(
                CallbackTicketRow.status.in_(("waiting", "received")),
                CallbackTicketRow.expires_at < datetime.now(UTC) - timedelta(minutes=15),
            )
            .values(status="expired", payload="")
        )


class Mailbox:
    def __init__(self, configs: dict, task_id: str):
        self.configs = configs
        self.task_id = task_id
        self.tickets: dict[str, str] = {}
        self.base = os.getenv("AQA_CALLBACK_BASE_URL", "").rstrip("/")

    def open(self, code, execution):
        if urlparse(self.base).scheme not in ("https", "http") or not urlparse(self.base).netloc:
            return {"error": "未配置有效的 AQA_CALLBACK_BASE_URL"}
        case_id, config = self.configs[code]
        with session_scope() as db:
            row = CallbackTicketRow(
                test_case_id=case_id,
                task_id=self.task_id,
                execution_id=execution,
                expires_at=datetime.now(UTC) + timedelta(seconds=config.get("timeout_s", 30)),
            )
            if stopped(db, row):
                return {"error": "任务已结束"}
            db.add(row)
            db.flush()
            ticket = row.id
        self.tickets[ticket] = code
        return {"url": f"{self.base}/api/v1/callbacks/{ticket}"}

    def poll(self, code, ticket):
        if self.tickets.get(ticket) != code:
            return {"error": "回调编号不属于本次用例"}
        with session_scope() as db:
            # 轮询可能重复到达，锁住票据直到消费和清空正文一起提交，避免同一回调被读取两次。
            row = db.get(CallbackTicketRow, ticket, with_for_update=True)
            if not row or row.status not in ("waiting", "received"):
                return {"error": "回调已关闭或已消费"}
            if stopped(db, row):
                row.status, row.payload = "closed", ""
                return {"error": "任务已结束"}
            if row.status == "received":
                data = json.loads(decrypt_value(row.payload))
                row.status, row.payload = "consumed", ""
                # 校验来自冻结配置的业务预期，不能让执行中的脚本改写临时文件后放宽条件。
                for key, expected in self.configs[code][1]["expected"].items():
                    if key not in data or json.dumps(data[key], sort_keys=True) != json.dumps(
                        expected, sort_keys=True
                    ):
                        return {"error": f"回调字段 {key} 不匹配"}
                return {"data": data}
            if row.expires_at <= datetime.now(UTC):
                row.status = "expired"
                return {"error": "等待外部回调超时"}
        return {"waiting": True}

    def close(self):
        if self.tickets:
            with session_scope() as db:
                db.execute(
                    update(CallbackTicketRow)
                    .where(
                        CallbackTicketRow.id.in_(list(self.tickets)),
                        CallbackTicketRow.status.in_(("waiting", "received")),
                    )
                    .values(status="closed", payload="")
                )


@contextmanager
def callback_bridge(configs, task_id, env):
    if not configs:
        yield
        return
    mailbox = Mailbox(configs, task_id or "")
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass

        def do_POST(self):
            if not secrets.compare_digest(self.path, "/" + token):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    self.send_error(400)
                    return
                req = json.loads(self.rfile.read(size))
                if "ticket" in req:
                    reply = mailbox.poll(req["code"], req["ticket"])
                else:
                    reply = mailbox.open(req["code"], req["execution"])
            except Exception:  # noqa: BLE001
                reply = {"error": "本次回调登记或读取失败，请检查数据库和加密配置"}
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    # 桥接服务仅在本轮 pytest 运行期间存在。由系统分配端口，允许多个执行批次同时启动。
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        env["AQA_CALLBACK_BRIDGE"] = f"http://127.0.0.1:{server.server_port}/{token}"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            mailbox.close()

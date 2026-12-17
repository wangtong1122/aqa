"""本地多线程 HTTP/HTML 被测模拟服务（3 条核心流程 × 1 clean + 4 单故障变异体 = 15 变体）。

安全边界：故障开关仅保存在服务端实例私有属性 `_fault_code` 中，严禁在任何 HTTP 响应、
响应头或 HTML 页面中泄露当前变体名称或故障标识。
"""

from __future__ import annotations

import json
import threading
from decimal import ROUND_HALF_UP, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self
from urllib.parse import parse_qs, urlsplit

FLOW_VARIANTS: dict[str, tuple[str, ...]] = {
    "work_order": (
        "clean",
        "m1_duplicate_ledger",
        "m2_skip_auth_reassign",
        "m3_toast_success_lost_on_reload",
        "m4_stale_version_overwrite",
    ),
    "billing_checkout": (
        "clean",
        "m1_negative_qty_refund",
        "m2_rounding_drift",
        "m3_export_missing_row",
        "m4_biz_error_http_200",
    ),
    "subnumber_binding": (
        "clean",
        "m1_allow_third_binding",
        "m2_bill_after_unbind",
        "m3_stale_list_after_unbind",
        "m4_cross_tenant_read",
    ),
}


class _SUTState:
    def __init__(self, flow: str, fault_code: str) -> None:
        self._flow = flow
        self._fault_code = fault_code
        self.lock = threading.Lock()
        self.seq = 0
        self.work_orders: dict[str, dict[str, Any]] = {}
        self.wo_ledger: dict[str, list[dict[str, Any]]] = {}
        self.wo_callback_events: dict[str, set[str]] = {}
        self.invoices: list[dict[str, Any]] = []
        self.bindings: list[dict[str, Any]] = []
        self.stale_binding_view: dict[str, list[dict[str, Any]]] = {}

    def next_id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}-{self.seq}"

    def is_fault(self, name: str) -> bool:
        return self._fault_code == name


class _BenchmarkHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], state: _SUTState) -> None:
        self._sut_state = state
        super().__init__(server_address, _SUTHandler)


class _SUTHandler(BaseHTTPRequestHandler):
    server: _BenchmarkHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def _state(self) -> _SUTState:
        return self.server._sut_state

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
            return obj if isinstance(obj, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, content_type: str, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        st = self._state

        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        # ---- Flow 1: work_order
        if path.startswith("/api/work-orders/") and path.endswith("/ledger"):
            wo_id = path.split("/")[3]
            with st.lock:
                entries = list(st.wo_ledger.get(wo_id) or [])
                total = sum(int(e["amount"]) for e in entries)
            self._send_json(200, {"entries": entries, "count": len(entries), "total": total})
            return

        if path.startswith("/api/work-orders/"):
            wo_id = path.split("/")[3]
            with st.lock:
                wo = st.work_orders.get(wo_id)
                if not wo:
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_json(200, dict(wo))
            return

        if path.startswith("/work-orders/"):
            wo_id = path.split("/")[2]
            with st.lock:
                wo = st.work_orders.get(wo_id) or {}
            html = (
                "<!doctype html><html><head><meta charset='utf-8'><title>工单详情</title></head><body>"
                f"<h1>工单 {wo.get('id', '')}</h1>"
                f"<div id='wo-title'>{wo.get('title', '')}</div>"
                f"<div id='wo-note'>{wo.get('note', '')}</div>"
                f"<div id='wo-owner'>{wo.get('owner', '')}</div>"
                "</body></html>"
            )
            self._send_text(200, "text/html; charset=utf-8", html)
            return

        # ---- Flow 2: billing_checkout
        if path == "/api/invoices":
            with st.lock:
                items = [dict(x) for x in st.invoices]
            self._send_json(200, {"items": items, "count": len(items)})
            return

        if path == "/api/invoices/export":
            with st.lock:
                items = [dict(x) for x in st.invoices]
                if st.is_fault("m3_export_missing_row") and len(items) >= 2:
                    items = items[:-1]
            lines = ["id,total_cents"]
            for it in items:
                lines.append(f"{it['id']},{it['total_cents']}")
            self._send_text(200, "text/csv; charset=utf-8", "\n".join(lines) + "\n")
            return

        if path == "/checkout":
            self._send_text(200, "text/html; charset=utf-8", "<!doctype html><html><body><h1>结算台</h1></body></html>")
            return

        # ---- Flow 3: subnumber_binding
        if path == "/api/subnumbers/list":
            tenant = (self.headers.get("X-Tenant") or "tenant-a").strip()
            user_id = (qs.get("user_id") or [""])[0].strip()
            with st.lock:
                if st.is_fault("m3_stale_list_after_unbind") and user_id in st.stale_binding_view:
                    items = [dict(x) for x in st.stale_binding_view[user_id] if st.is_fault("m4_cross_tenant_read") or x["tenant"] == tenant]
                else:
                    items = [
                        dict(b)
                        for b in st.bindings
                        if b["active"]
                        and (not user_id or b["user_id"] == user_id)
                        and (st.is_fault("m4_cross_tenant_read") or b["tenant"] == tenant)
                    ]
            self._send_json(200, {"items": items, "count": len(items)})
            return

        if path.startswith("/api/subnumbers/billing/"):
            user_id = path.split("/")[4]
            tenant = (self.headers.get("X-Tenant") or "tenant-a").strip()
            with st.lock:
                billed = [
                    b
                    for b in st.bindings
                    if b["user_id"] == user_id
                    and b["tenant"] == tenant
                    and (b["active"] or st.is_fault("m2_bill_after_unbind"))
                ]
            self._send_json(
                200,
                {
                    "user_id": user_id,
                    "active_billed_count": len(billed),
                    "charge_cents": len(billed) * 1000,
                    "binding_ids": [b["id"] for b in billed],
                },
            )
            return

        if path == "/subnumbers":
            self._send_text(200, "text/html; charset=utf-8", "<!doctype html><html><body><h1>副号管理</h1></body></html>")
            return

        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        body = self._read_json()
        st = self._state

        # ---- Flow 1: work_order
        if path == "/api/work-orders":
            with st.lock:
                wo_id = st.next_id("WO")
                wo = {
                    "id": wo_id,
                    "title": str(body.get("title") or "工单"),
                    "owner": str(body.get("owner") or "staff-1"),
                    "note": str(body.get("note") or ""),
                    "status": "open",
                    "version": 1,
                }
                st.work_orders[wo_id] = wo
                st.wo_ledger[wo_id] = []
                st.wo_callback_events[wo_id] = set()
            self._send_json(201, wo)
            return

        if path.startswith("/api/work-orders/") and path.endswith("/callback"):
            wo_id = path.split("/")[3]
            event_id = str(body.get("event_id") or "").strip()
            amount = int(body.get("amount") or 0)
            with st.lock:
                if wo_id not in st.work_orders:
                    self._send_json(404, {"error": "not_found"})
                    return
                seen = st.wo_callback_events[wo_id]
                if event_id and event_id in seen and not st.is_fault("m1_duplicate_ledger"):
                    self._send_json(200, {"ok": True, "duplicate": True})
                    return
                if event_id:
                    seen.add(event_id)
                st.wo_ledger[wo_id].append({"event_id": event_id, "amount": amount})
            self._send_json(200, {"ok": True, "duplicate": False})
            return

        if path.startswith("/api/work-orders/") and path.endswith("/reassign"):
            wo_id = path.split("/")[3]
            role = (self.headers.get("X-Role") or "staff").strip().lower()
            new_owner = str(body.get("owner") or "").strip()
            if role != "admin" and not st.is_fault("m2_skip_auth_reassign"):
                self._send_json(403, {"error": "forbidden"})
                return
            with st.lock:
                wo = st.work_orders.get(wo_id)
                if not wo:
                    self._send_json(404, {"error": "not_found"})
                    return
                wo["owner"] = new_owner or wo["owner"]
                wo["version"] += 1
                self._send_json(200, dict(wo))
            return

        if path.startswith("/api/work-orders/") and path.endswith("/note"):
            wo_id = path.split("/")[3]
            note = str(body.get("note") or "")
            with st.lock:
                wo = st.work_orders.get(wo_id)
                if not wo:
                    self._send_json(404, {"error": "not_found"})
                    return
                if not st.is_fault("m3_toast_success_lost_on_reload"):
                    wo["note"] = note
            self._send_json(200, {"ok": True, "toast": "保存成功"})
            return

        # ---- Flow 2: billing_checkout
        if path == "/api/checkout":
            coupon = str(body.get("coupon") or "").strip()
            if coupon == "VIP_EXPIRED":
                status_code = 200 if st.is_fault("m4_biz_error_http_200") else 400
                self._send_json(status_code, {"code": 40012, "msg": "优惠券已过期"})
                return
            items = body.get("items") or []
            if not isinstance(items, list) or not items:
                self._send_json(400, {"code": 40001, "msg": "商品明细不能为空"})
                return
            subtotal = Decimal(0)
            for it in items:
                qty = int(it.get("qty") or 0)
                unit = Decimal(str(int(it.get("unit_price_cents") or 0)))
                if qty <= 0 and not st.is_fault("m1_negative_qty_refund"):
                    self._send_json(400, {"code": 40002, "msg": "商品数量必须大于 0"})
                    return
                subtotal += unit * qty
            discount_pct = Decimal(str(body.get("discount_pct") or 0))
            rate = (Decimal(100) - discount_pct) / Decimal(100)
            total_cents = int((subtotal * rate).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            if st.is_fault("m2_rounding_drift") and discount_pct > 0:
                total_cents += 2
            with st.lock:
                inv = {"id": st.next_id("INV"), "total_cents": total_cents, "items": items}
                st.invoices.append(inv)
            self._send_json(201, inv)
            return

        # ---- Flow 3: subnumber_binding
        if path == "/api/subnumbers/bind":
            tenant = (self.headers.get("X-Tenant") or "tenant-a").strip()
            user_id = str(body.get("user_id") or "").strip()
            number = str(body.get("number") or "").strip()
            with st.lock:
                active_for_user = [b for b in st.bindings if b["tenant"] == tenant and b["user_id"] == user_id and b["active"]]
                if len(active_for_user) >= 2 and not st.is_fault("m1_allow_third_binding"):
                    self._send_json(400, {"code": 40021, "msg": "单用户最多绑定 2 个副号"})
                    return
                rec = {
                    "id": st.next_id("SUB"),
                    "tenant": tenant,
                    "user_id": user_id,
                    "number": number,
                    "active": True,
                }
                st.bindings.append(rec)
                if user_id in st.stale_binding_view:
                    st.stale_binding_view[user_id].append(dict(rec))
            self._send_json(201, rec)
            return

        if path == "/api/subnumbers/unbind":
            tenant = (self.headers.get("X-Tenant") or "tenant-a").strip()
            binding_id = str(body.get("binding_id") or "").strip()
            with st.lock:
                target = next((b for b in st.bindings if b["id"] == binding_id and b["tenant"] == tenant), None)
                if not target:
                    self._send_json(404, {"error": "not_found"})
                    return
                uid = target["user_id"]
                if st.is_fault("m3_stale_list_after_unbind") and uid not in st.stale_binding_view:
                    st.stale_binding_view[uid] = [dict(b) for b in st.bindings if b["user_id"] == uid and b["active"]]
                target["active"] = False
            self._send_json(200, {"ok": True, "binding_id": binding_id})
            return

        self._send_json(404, {"error": "not_found"})

    def do_PUT(self) -> None:
        path = urlsplit(self.path).path
        body = self._read_json()
        st = self._state
        if path.startswith("/api/work-orders/"):
            wo_id = path.split("/")[3]
            req_ver = int(body.get("version") or 0)
            with st.lock:
                wo = st.work_orders.get(wo_id)
                if not wo:
                    self._send_json(404, {"error": "not_found"})
                    return
                if req_ver != wo["version"] and not st.is_fault("m4_stale_version_overwrite"):
                    self._send_json(409, {"error": "version_conflict", "current_version": wo["version"]})
                    return
                if "title" in body:
                    wo["title"] = str(body["title"])
                wo["version"] += 1
                self._send_json(200, dict(wo))
            return
        self._send_json(404, {"error": "not_found"})


class BenchmarkSUTServer:
    """单个 `(flow, variant)` 变体的独立本地 HTTP 服务上下文管理器。"""

    def __init__(self, flow: str, variant: str) -> None:
        if flow not in FLOW_VARIANTS:
            raise ValueError(f"未知基准流程：{flow}")
        if variant not in FLOW_VARIANTS[flow]:
            raise ValueError(f"流程 {flow} 不存在变体：{variant}")
        self.flow = flow
        self._variant = variant
        self._state = _SUTState(flow, variant)
        self._server: _BenchmarkHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        self._server = _BenchmarkHTTPServer(("127.0.0.1", 0), self._state)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="aqa-bench-sut")
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

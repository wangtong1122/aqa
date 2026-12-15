"""MVP 全栈后端集成测试：认证策略、数据清理登记器、多格式文档解析、完整 API 闭环（项目/多端/多账号/版本/规则变更联动/需求上传/评审落库/P0P1自动回归/执行与缺陷/驾驶舱/进化中心/版本报告）。"""

from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import docx
import openpyxl
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from aqa.config import Account, AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.ingest.parser import parse_file
from aqa.runtime.auth import AuthManager
from tests.helpers import seed_demo_projects


class _AuthMockHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/test-login" and body.get("loginMode") == "test" and body.get("phone") == "13800001111":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": {"token": "tok-allmedia"}}).encode())
            return
        if self.path == "/sms-login" and body.get("phone") == "13900000001" and body.get("code") == "123456":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": {"token": "tok-wn-admin"}}).encode())
            return
        self.send_response(401)
        self.end_headers()


def test_builtin_auth_strategies(tmp_path: Path) -> None:
    srv = HTTPServer(("127.0.0.1", 0), _AuthMockHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 1. 全媒体：phone_test_mode
        p1 = ProjectConfig(
            id="am", code="AM", name="全媒体", repos=[RepoConfig(name="r", path=tmp_path)],
            environment=EnvironmentConfig(base_urls={"api": base}),
            auth=AuthConfig(
                strategy="phone_test_mode",
                options={"login_path": "/test-login", "mode_field": "loginMode", "mode_value": "test", "token_jsonpath": "$.data.token"},
            ),
            accounts=[Account(alias="editor_a", role="EDITOR", credentials={"phone": "13800001111"})],
        )
        s1 = AuthManager(p1).api_session("editor_a")
        assert s1.headers["Authorization"] == "Bearer tok-allmedia"

        # 2. 工作号：phone_sms + 账号级覆盖 static_token
        p2 = ProjectConfig(
            id="wn", code="WN", name="工作号", repos=[RepoConfig(name="r", path=tmp_path)],
            environment=EnvironmentConfig(base_urls={"api": base}),
            auth=AuthConfig(
                strategy="phone_sms",
                options={"login_path": "/sms-login", "fixed_sms_code": "123456", "token_jsonpath": "$.data.token"},
            ),
            accounts=[
                Account(alias="admin_a", role="ADMIN", credentials={"phone": "13900000001", "sms_code": "123456"}),
                Account(
                    alias="svc_c", role="SVC",
                    auth_override={"strategy": "static_token", "options": {"header_name": "Authorization", "scheme": "Bearer "}},
                    credentials={"token": "static-xyz"},
                ),
            ],
        )
        am2 = AuthManager(p2)
        assert am2.api_session("admin_a").headers["Authorization"] == "Bearer tok-wn-admin"
        assert am2.api_session("svc_c").headers["Authorization"] == "Bearer static-xyz"
    finally:
        srv.shutdown()


def test_multiformat_ingest_parsers(tmp_path: Path) -> None:
    # 1. docx
    doc_p = tmp_path / "req.docx"
    d = docx.Document()
    d.add_heading("工作号分配需求", level=1)
    d.add_paragraph("企管端分配号码后员工端 5 秒内可见。")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "角色", "权限"
    t.cell(1, 0).text, t.cell(1, 1).text = "企管", "分配/解绑"
    d.save(str(doc_p))
    r_doc = parse_file(doc_p)
    assert r_doc.status == "parsed" and "工作号分配需求" in r_doc.markdown and "企管" in r_doc.markdown

    # 2. xlsx
    xlsx_p = tmp_path / "cases.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "历史用例"
    ws.append(["编号", "标题", "预期"])
    ws.append(["OLD-1", "手机号为空提交", "提示必填"])
    wb.save(str(xlsx_p))
    r_xlsx = parse_file(xlsx_p)
    assert r_xlsx.status == "parsed" and "历史用例" in r_xlsx.markdown and "OLD-1" in r_xlsx.markdown

    # 3. html 原型
    html_p = tmp_path / "proto.html"
    html_p.write_text(
        '<html><head><title>企管分配页</title></head><body><h1>号码分配</h1><input name="phone" placeholder="输入手机号"/><button>确认分配</button></body></html>',
        encoding="utf-8",
    )
    r_html = parse_file(html_p)
    assert r_html.status == "parsed" and "企管分配页" in r_html.markdown and "确认分配" in r_html.markdown

    # 4. png 原型图（无视觉模型时走 partial 元信息降级）
    img_p = tmp_path / "screen.png"
    Image.new("RGB", (320, 240), color=(255, 255, 255)).save(str(img_p))
    r_img = parse_file(img_p)
    assert r_img.status == "partial" and "320×240" in r_img.markdown


def test_full_mvp_api_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)

    from aqa.api.app import create_app

    client = TestClient(create_app())
    assert client.get("/api/v1/health").status_code == 200

    # 1. 登录获取 JWT
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 2. 项目列表含 4 个示范项目，且支持编辑项目、新增端、账号、契约、版本
    projs = client.get("/api/v1/projects", headers=headers).json()
    assert {p["id"] for p in projs} >= {"finops", "worknumber", "allmedia", "audit"}

    edited = client.put("/api/v1/projects/worknumber", headers=headers, json={"description": "已编辑的工作号描述"}).json()
    assert edited["description"] == "已编辑的工作号描述"
    assert len(edited["surfaces"]) == 3
    assert len(edited["accounts"]) == 3
    assert len(edited["contracts"]) == 1

    # 新增版本 v2.2.0
    v_new = client.post("/api/v1/projects/worknumber/versions", headers=headers, json={"name": "v2.2.0", "description": "新迭代"}).json()
    vid = v_new["id"]

    # 3. 业务规则手动新增 + 编辑触发用例变更联动
    rule = client.post(
        "/api/v1/projects/worknumber/rules",
        headers=headers,
        json={"title": "单员工最多绑定3个工作号", "module": "工作号分配", "category": "business", "content": "超过3个时返回400"},
    ).json()
    assert rule["code"].startswith("BR-")

    # 4. 上传多格式需求文档（md + html），自动生成需求名称和概要
    imp = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/requirements/import",
        headers=headers,
        data={"title": "", "file_role": "prd"},
        files=[
            ("files", ("assign.md", io.BytesIO("# 企管端批量分配工作号\n\n- 支持企管选员工批量分配\n- 超过 3 个拦截\n".encode()), "text/markdown")),
            ("files", ("proto.html", io.BytesIO(b"<html><title>Assign</title><body><button>Batch Assign</button></body></html>"), "text/html")),
        ],
    )
    assert imp.status_code == 200, imp.text
    req = imp.json()
    assert req["title"] == "企管端批量分配工作号" and req["file_count"] == 2

    # 5. 新增一条 P0 用例并评审通过落库 -> 自动纳入版本回归列表！
    tc = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases",
        headers=headers,
        json={
            "requirement_id": req["id"], "title": "企管端超限分配第4个工作号被拦截", "module": "工作号分配",
            "dimension": "integration", "priority": "P0", "kinds": ["api"], "surfaces": ["admin_web", "emp_h5"],
            "actor": "account_admin_a", "setup_steps": ["准备3个已绑定号码"], "steps": ["POST /api/wn/assign 分配第4个"],
            "teardown_steps": ["清理测试绑定"],
            "expectations": [{"id": "E1", "check": "api", "text": "返回 400", "key_values": ["400"]}],
            "rule_ids": [rule["id"]],
        },
    ).json()
    assert tc["in_regression"] is False

    app_res = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/approve",
        headers=headers,
        json={"case_ids": [tc["id"]]},
    ).json()
    assert tc["code"] in app_res["approved"]
    assert tc["code"] in app_res["added_to_regression"]

    reg_cases = client.get(f"/api/v1/projects/worknumber/versions/{vid}/test-cases?in_regression=true", headers=headers).json()
    assert len(reg_cases) == 1 and reg_cases[0]["locked_hash"]

    # 编辑关联的业务规则 -> 已锁定用例自动标为 rule_changed
    upd_rule = client.put(
        f"/api/v1/projects/worknumber/rules/{rule['id']}",
        headers=headers,
        json={"title": "单员工最多绑定5个工作号", "module": "工作号分配", "category": "business", "content": "调整上限为5个", "status": "active"},
    ).json()
    assert tc["code"] in upd_rule["impacted_test_cases"]

    # 6. 脚本手动提交走断言守卫（削弱断言 400 -> 200 应被 422 拒绝，合法脚本应通过）
    bad_script = client.put(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/{tc['id']}/script",
        headers=headers,
        json={"filename": "test_wn.py", "kind": "regression_api",
              "source_code": f'from aqa.runtime import check\nTEST_POINT_ID = "{tc["code"]}"\ndef test_x(api):\n    r = api().post("/x")\n    check("E1", r.status_code, "==", 200)\n'},
    )
    assert bad_script.status_code == 422
    ok_script = client.put(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/{tc['id']}/script",
        headers=headers,
        json={"filename": "test_wn.py", "kind": "regression_api",
              "source_code": f'from aqa.runtime import check\nTEST_POINT_ID = "{tc["code"]}"\ndef test_x(api):\n    r = api().post("/x")\n    check("E1", r.status_code, "==", 400)\n'},
    )
    assert ok_script.status_code == 200

    # 7. 缺陷中心 + 沉淀到质量进化中心模式库 + 质量驾驶舱 + 版本测试报告导出
    defect = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/defects",
        headers=headers,
        json={"requirement_id": req["id"], "test_case_id": tc["id"], "title": "超限分配未校验直接入库",
              "severity": "critical", "defect_type": "参数校验未生效", "expected": "400", "actual": "200", "root_cause": "缺少上限校验"},
    ).json()
    assert defect["code"].startswith("DEF-")
    patched = client.patch(
        f"/api/v1/projects/worknumber/versions/{vid}/defects/{defect['id']}",
        headers=headers,
        json={"status": "open", "record_pattern": True},
    ).json()
    assert patched["status"] == "open"

    cockpit = client.get(f"/api/v1/projects/worknumber/cockpit?version_id={vid}", headers=headers).json()
    assert cockpit["gate"]["decision"] == "BLOCK"
    assert cockpit["stats"]["defects_open"] == 1 and cockpit["stats"]["regression_total"] == 1
    assert len(cockpit["radar"]) == 5

    evo = client.get(f"/api/v1/projects/worknumber/evolution?version_id={vid}", headers=headers).json()
    assert any(p["defect_type"] == "参数校验未生效" for p in evo["patterns"])

    rep = client.post(f"/api/v1/projects/worknumber/versions/{vid}/reports/generate", headers=headers, json={}).json()
    assert "v2.2.0" in rep["content_md"] and "参数校验未生效" in rep["content_md"]
    html = client.get(f"/api/v1/projects/worknumber/versions/{vid}/reports/{rep['id']}/export?format=html", headers=headers)
    assert html.status_code == 200 and "<html" in html.text
    reset_engine()

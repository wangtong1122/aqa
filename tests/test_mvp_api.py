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
from aqa.db.seed import ensure_defaults
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import TestScriptRow as Script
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

    # 7b. 自定义批量导出 xlsx（模板：BUG列表 / 测试用例）
    d_opts = client.get(f"/api/v1/projects/worknumber/versions/{vid}/defects/export-options", headers=headers)
    assert d_opts.status_code == 200 and len(d_opts.json()["default_columns"]) == 10
    d_exp = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/defects/export",
        headers=headers,
        json={"defect_ids": [defect["id"]], "columns": [], "filename": "WN-BUG列表"},
    )
    assert d_exp.status_code == 200
    assert "spreadsheetml" in d_exp.headers["content-type"]
    assert d_exp.headers["x-export-count"] == "1"
    wb_d = openpyxl.load_workbook(io.BytesIO(d_exp.content))
    ws_d = wb_d["BUG列表"]
    assert [ws_d.cell(1, c).value for c in range(1, 11)] == [
        "BUG归属", "BUG模块", "环境", "严重程度", "概率", "发现时间", "问题描述", "bug发现者", "BUG修复责任人", "处理结果"
    ]
    assert ws_d.max_row == 2 and ws_d.max_column == 10
    assert ws_d.cell(1, 1).fill.fgColor.rgb == "FFFFEEAD"
    assert ws_d.cell(2, 4).value == "P1" and ws_d.cell(2, 10).value == "待修复"
    assert ws_d.cell(2, 2).value == "工作号分配"
    d_custom = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/defects/export",
        headers=headers,
        json={"defect_ids": [defect["id"]], "columns": ["code", "bug_module", "status_label"], "filename": "custom-defects"},
    )
    ws_dc = openpyxl.load_workbook(io.BytesIO(d_custom.content)).worksheets[0]
    assert [ws_dc.cell(1, c).value for c in range(1, 4)] == ["缺陷编号", "BUG模块", "缺陷状态"]
    assert ws_dc.cell(2, 1).value == defect["code"] and ws_dc.cell(2, 3).value == "未修复"

    c_opts = client.get(f"/api/v1/projects/worknumber/versions/{vid}/test-cases/export-options", headers=headers)
    assert c_opts.status_code == 200 and len(c_opts.json()["default_columns"]) == 16
    c_exp = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/export",
        headers=headers,
        json={"case_ids": [tc["id"]], "columns": [], "filename": "WN-测试用例"},
    )
    assert c_exp.status_code == 200 and c_exp.headers["x-export-count"] == "1"
    wb_c = openpyxl.load_workbook(io.BytesIO(c_exp.content))
    ws_c = wb_c["测试用例"]
    assert ws_c.max_row == 2 and ws_c.max_column == 16
    assert [ws_c.cell(1, c).value for c in (1, 5, 11, 16)] == ["一级模块", "用例名称", "预期结果", "是否导入系统"]
    assert ws_c.cell(1, 1).fill.fgColor.rgb == "FFD9E1F2"
    assert ws_c.cell(2, 1).value == "工作号分配" and ws_c.cell(2, 5).value == tc["title"]
    assert ws_c.cell(2, 6).value == "P0" and ws_c.cell(2, 16).value == "是"
    assert "E1" not in str(ws_c.cell(2, 11).value) and "返回 400" in str(ws_c.cell(2, 11).value)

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


def test_baseline_version_and_regression_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证基线版本自动创建、只读拦截、不可删除、跨子版本聚合与基线核心回归池。"""
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'baseline.db'}")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_engine()
    init_db()
    with session_scope() as db:
        ensure_defaults(db)

    from aqa.api.app import create_app

    try:
        with TestClient(create_app()) as client:
            tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # 新建项目自动创建基线版本 develop_基线版本
            proj = client.post("/api/v1/projects", headers=headers, json={"id": "basep", "code": "BP", "name": "基线测试"}).json()
            versions = client.get("/api/v1/projects/basep/versions", headers=headers).json()
            assert len(versions) == 1 and versions[0]["is_baseline"] is True and versions[0]["name"] == "develop_基线版本"
            bid = versions[0]["id"]
            assert proj["latest_version"]["id"] == bid

            report = client.post(f"/api/v1/projects/basep/versions/{bid}/reports/generate", headers=headers, json={}).json()
            assert "全部版本测试报告" in report["title"] and "全部版本测试报告" in report["content_md"]
            assert "develop_基线版本" not in report["content_md"]
            assert client.get("/api/v1/projects/basep/versions", headers=headers).json()[0]["name"] == "develop_基线版本"

            # 基线版本不可删除、不可直接新建需求/用例
            assert client.delete(f"/api/v1/projects/basep/versions/{bid}", headers=headers).status_code == 400
            assert client.post(
                f"/api/v1/projects/basep/versions/{bid}/requirements",
                headers=headers,
                json={"title": "不应写入基线"},
            ).status_code == 400

            # 新建子版本并写入已审批 P0 / P2 用例
            sub = client.post("/api/v1/projects/basep/versions", headers=headers, json={"name": "v1.0.0"}).json()
            sid = sub["id"]
            p0 = client.post(
                f"/api/v1/projects/basep/versions/{sid}/test-cases",
                headers=headers,
                json={
                    "title": "P0 核心支付", "module": "支付", "dimension": "functional", "priority": "P0",
                    "actor": "u1", "steps": ["POST /pay"],
                    "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
                },
            ).json()
            p2 = client.post(
                f"/api/v1/projects/basep/versions/{sid}/test-cases",
                headers=headers,
                json={
                    "title": "P2 提示文案", "module": "支付", "dimension": "ux", "priority": "P2",
                    "actor": "u1", "steps": ["查看提示"],
                    "expectations": [{"id": "E1", "check": "ui", "text": "文案正确", "key_values": ["成功"]}],
                },
            ).json()
            # 未审批 P0 不可加入基线核心回归
            assert client.patch(f"/api/v1/projects/basep/baseline-regression/{p0['id']}", headers=headers, json={"enabled": True}).status_code == 400
            client.post(f"/api/v1/projects/basep/versions/{sid}/test-cases/approve", headers=headers, json={"case_ids": [p0["id"], p2["id"]]})
            # P2 不可加入基线核心回归
            assert client.patch(f"/api/v1/projects/basep/baseline-regression/{p2['id']}", headers=headers, json={"enabled": True}).status_code == 400

            # 基线版本聚合可读子版本用例
            base_cases = client.get(f"/api/v1/projects/basep/versions/{bid}/test-cases", headers=headers).json()
            assert {c["id"] for c in base_cases} == {p0["id"], p2["id"]}

            # 评审通过还需要有效且已经验证的脚本。
            endpoint = "/api/v1/projects/basep/baseline-regression"
            assert client.get(endpoint, headers=headers).json()["candidates"] == []
            assert client.patch(f"{endpoint}/{p0['id']}", headers=headers, json={"enabled": True}).status_code == 400
            with session_scope() as db:
                db.add(Script(test_case_id=p0["id"], filename="test_pay.py", source_code="def test_pay(): pass",
                              verification_status="passed"))
            pool0 = client.get("/api/v1/projects/basep/baseline-regression", headers=headers).json()
            assert [c["id"] for c in pool0["candidates"]] == [p0["id"]]
            assert pool0["items"] == []
            toggled = client.patch(f"/api/v1/projects/basep/baseline-regression/{p0['id']}", headers=headers, json={"enabled": True})
            assert toggled.status_code == 200 and toggled.json()["baseline_regression"] is True
            pool1 = client.get("/api/v1/projects/basep/baseline-regression", headers=headers).json()
            assert [c["id"] for c in pool1["items"]] == [p0["id"]]
    finally:
        reset_engine()


def test_requirement_numbering_and_version_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aqa.api.app import create_app

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'requirements.db'}")
    reset_engine()
    init_db()
    with session_scope() as db:
        ensure_defaults(db)
    try:
        with TestClient(create_app()) as client:
            login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
            client.headers.update({"Authorization": f"Bearer {login.json()['access_token']}"})
            project = client.post("/api/v1/projects", json={"id": "orders", "code": "ORD", "name": "订单"}).json()
            versions = "/api/v1/projects/orders/versions"
            baseline = f"{versions}/{project['latest_version']['id']}/requirements"
            sub = client.post(versions, json={"name": "v1"}).json()
            other = client.post(versions, json={"name": "v2"}).json()
            reqs = f"{versions}/{sub['id']}/requirements"
            first = client.post(reqs, json={"title": "下单"}).json()
            second = client.post(reqs, json={"title": "付款"}).json()
            assert client.delete(f"{reqs}/{first['id']}").status_code == 200
            files = [("files", ("order.md", b"Order", "text/markdown")), ("files", ("pay.txt", b"Pay", "text/plain"))]
            imported = client.post(f"{reqs}/import", files=files).json()
            assert second["code"] == "REQ-002" and imported["code"] == "REQ-003"
            assert imported["file_count"] == len(imported["files"]) == 2
            listing = client.get(baseline).json()
            assert {r["code"]: r["file_count"] for r in listing} == {"REQ-002": 0, "REQ-003": 2}
            assert all("files" not in row and row["case_count"] == row["approved_case_count"] == 0 for row in listing)
            path = f"/{imported['id']}/files/{imported['files'][0]['id']}"
            assert client.get(baseline + path + "/download").status_code == 200
            assert client.get(f"{versions}/{other['id']}/requirements{path}/download").status_code == 404
            assert client.post(baseline + path + "/reparse").status_code == 400
            assert client.put(f"{baseline}/{imported['id']}", json={"title": "修改"}).status_code == 400
            assert client.delete(f"{baseline}/{imported['id']}").status_code == 400
            assert client.get(f"{reqs}/{imported['id']}").json()["title"] == imported["title"]
            assert client.post(f"{reqs}/{imported['id']}/files", files=files).status_code == 200
            assert client.get(f"{reqs}/{imported['id']}").json()["file_count"] == 4
    finally:
        reset_engine()

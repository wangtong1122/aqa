"""历史测试用例多格式导入解析、预览/触发 API 与 AI 智能体转化工作流（case_import）单测与集成测试。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import docx
import openpyxl
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from aqa import workflows
from aqa.agent import runner as runner_mod
from aqa.agent.runner import AgentResult, AgentTask
from aqa.config import load_models
from aqa.db.session import init_db, reset_engine, session_scope, storage_root
from aqa.db.tables import (
    AgentTaskRow,
    KnowledgeDocRow,
    RequirementRow,
)
from aqa.db.tables import TestCaseRow as CaseRow
from aqa.ingest.legacy_cases import (
    filter_legacy_report,
    parse_legacy_cases_files,
    render_legacy_cases_markdown,
)
from aqa.ingest.parser import parse_file
from aqa.sandbox_driver import reset_sandbox_driver
from aqa.secrets import generate_master_key
from tests.helpers import seed_demo_projects

# ---------------------------------------------------------------- 夹具与样本构造


def _build_codearts_234col_workbook(dest: Path) -> Path:
    """构造与真实华为云 CodeArts TestPlan 导出表结构完全一致的 234 列样本工作簿（含 VersionInfo 与目录层级行）。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "sheet1_2"

    base_headers = [
        "Depth", "特性_名称", "特性_编号", "用例名称", "用例编号", "脚本路径", "脚本参数", "处理者",
        "用例状态", "用例结果", "用例结果备注", "用例类型", "用例等级", "迭代", "模块", "需求编号",
        "需求名称", "缺陷编号", "描述", "前置条件", "归属目录", "归属目录编号", "标签", "创建者",
        "创建时间", "版本号", "执行方式", "执行者", "执行时间", "执行时长", "执行次数", "用例评审状态",
        "执行平台", "测试步骤模式",
    ]
    step_headers: list[str] = []
    for i in range(1, 101):
        step_headers.extend([f"测试步骤{i}", f"预期结果{i}"])
    headers = base_headers + step_headers
    assert len(headers) == 234
    ws.append(headers)

    def _pad(vals: list[str]) -> list[str]:
        return vals + [""] * (len(headers) - len(vals))

    # Row 2: 目录层级行（不应被解析为测试用例）
    ws.append(_pad(["..", "其他"]))

    sample_cases = [
        (
            "【企管平台】删除全局默认的敏感通话阻断模板", "TYQG-AQ-20261126-003", "安全性测试", "Priority 2",
            "IR20261119716691", "【通用版企管H5&员工端】通话详情页的AI摘要和通话文本需要接入ASR",
            "【企管平台】越权查看通话详情页面", "1、企管平台登录成功\n2、用户A有删除敏感通话阻断模板权限",
            [("1.登录用户A删除其他的敏感通话阻断", "1.删除成功"), ("2.id改为全局的敏感通话阻断ID，进行接口删除", "2.删除失败")],
        ),
        (
            "【企管平台】拦截通过接口添加客户名称的敏感字", "TYQG-AQ-20261126-002", "安全性测试", "Priority 2",
            "IR20261119716691", "【通用版企管H5&员工端】通话详情页的AI摘要和通话文本需要接入ASR",
            "【企管平台】越权查看通话详情页面", "1、企管平台登录成功",
            [("1.登录用户A新建客户，客户名称填写非敏感字；发送请求时候进行拦截", "1.拦截成功"), ("2.修改为敏感字名称，再放开", "2.导入失败")],
        ),
        (
            "【企管平台】越权查看通话详情页面", "TYQG-AQ-20261126-001", "安全性测试", "Priority 2",
            "IR20261119716691", "【通用版企管H5&员工端】通话详情页的AI摘要和通话文本需要接入ASR",
            "【企管平台】越权查看通话详情页面", "1、企管平台登录成功\n2、用户A有查看通话详情页面\n3、用户B没有查看通话详情页面",
            [
                ("1.登录用户A查看通话详情页面", "1.查看成功"),
                ("2.用户A右击复制以cURL(bash)格式复制，粘贴到postman进行导入", "2.导入成功"),
                ("3.将用户A的请求接口，替换为用户B的cookie,并发送请求", "3.访问失败"),
            ],
        ),
        (
            "支持组织管理员编辑邮箱和备注信息-查看原来的组织管理员详情正常", "ECID-1224-1261", "功能性测试", "Priority 2",
            "US20261203727752", "【后端任务】【招采卫士&AI供应商】用户管理-需要支持能编辑组织管理员的邮箱和备注信息（参考通用版）",
            "支持组织管理员编辑邮箱和备注信息-查看原来的组织管理员详情正常", "1、已登录AI供应商平台",
            [("1、进入系统管理-用户管理", "1、跳转到用户列表"), ("2、选中组织管理员，点击查看详情", "2、进入详情页面，显示正常")],
        ),
        (
            "支持组织管理员编辑邮箱和备注信息-AI供应商平台", "ECID-1224-126", "功能性测试", "Priority 2",
            "US20261203727753", "【前端任务】【招采卫士&AI供应商】用户管理-需要支持能编辑组织管理员的邮箱和备注信息（参考通用版）",
            "支持组织管理员编辑邮箱和备注信息-AI供应商平台", "1、已登录AI供应商平台",
            [
                ("1、进入系统管理-用户管理", "1、跳转到用户列表"),
                ("2、选中组织管理员，点击编辑", "2、弹出用户编辑界面"),
                ("3、修改组织管理员的邮箱和备注信息", "3、修改成功；返回到用户列表；展示最新的信息"),
            ],
        ),
        (
            "支持通过配置来切换安全网关-低代码平台-忘记密码成功", "ECID-1224-137", "功能性测试", "Priority 2",
            "US20261204728428", "【前端任务】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、处于安全网关模式",
            [("1、点击忘记密码", "1、跳转到重置密码界面"), ("2、设置新的密码，点击保存", "2、设置新密码成功"), ("3、输入手机号、新密码、短信验证码，点击登录", "3、登录成功")],
        ),
        (
            "支持通过配置来切换安全网关-招采卫士平台", "ECID-1224-136", "功能性测试", "Priority 2",
            "US20261204728428", "【前端任务】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换安全网关成功"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功"), ("3、切换到SIM认证；输入手机号、密码；进行SIM认证", "3、登录成功")],
        ),
        (
            "支持通过配置来切换安全网关-采购方管理平台", "ECID-1224-135", "功能性测试", "Priority 2",
            "US20261204728428", "【前端任务】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换安全网关成功"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功"), ("3、切换到SIM认证；输入手机号、密码；进行SIM认证", "3、登录成功")],
        ),
        (
            "支持通过配置来切换安全网关-AI供应商平台", "ECID-1224-134", "功能性测试", "Priority 2",
            "US20261204728428", "【前端任务】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换安全网关成功"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功"), ("3、切换到SIM认证；输入手机号、密码；进行SIM认证", "3、登录成功")],
        ),
        (
            "支持通过配置来切换安全网关-低代码平台", "ECID-1224-133", "功能性测试", "Priority 2",
            "US20261204728428", "【前端任务】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换安全网关成功"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功")],
        ),
        (
            "支持通过配置来切换安全网关-通用版企管PC端", "ECID-1224-132", "功能性测试", "Priority 2",
            "US20261204728428", "【前端任务】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换安全网关成功"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功")],
        ),
        (
            "支持通过配置来切换公网模式-招采卫士平台", "ECID-1224-131", "功能性测试", "Priority 2",
            "US20261204728429", "【低代码平台】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换公网模式成功；不展示SIM认证tab"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功")],
        ),
        (
            "支持通过配置来切换公网模式-采购方管理平台", "ECID-1224-130", "功能性测试", "Priority 2",
            "US20261204728429", "【低代码平台】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换公网模式成功；不展示SIM认证tab"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功")],
        ),
        (
            "支持通过配置来切换公网模式-AI供应商平台", "ECID-1224-129", "功能性测试", "Priority 2",
            "US20261204728429", "【低代码平台】【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换公网模式成功；不展示SIM认证tab"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功")],
        ),
        (
            "支持通过配置来切换公网模式-低代码平台", "ECID-1224-128", "功能性测试", "Priority 2",
            "IR20261123719112", "【涉及多个平台】登录页—前端页面登录支持通过配置来切换安全网关模式或公网模式",
            "", "1、可更改Nginx配置将平台切换到公网入口",
            [("1、更改Nginx配置将平台切换到公网入口", "1、切换公网模式成功"), ("2、输入手机号、密码，短信验证码，点击登录", "2、登录成功")],
        ),
    ]

    for title, code, ctype, prio, req_code, req_title, desc, precond, pairs in sample_cases:
        row_vals = [
            "...", "", "", title, code, "", "", "",
            "新建", "未执行", "", ctype, prio, "", "", req_code,
            req_title, "", desc, precond, "其他", "", "", "刘国良",
            "2026/12/11 09:05:45 GMT+08:00", "", "手工测试", "", "", "", "", "未评审",
            "", "表格模式",
        ]
        for s_txt, e_txt in pairs:
            row_vals.extend([s_txt, e_txt])
        ws.append(_pad(row_vals))

    # Sheet 2: VersionInfo（元数据页，不应生成用例）
    ws_ver = wb.create_sheet("VersionInfo")
    ws_ver.append(["版本名称", ""])
    ws_ver.append(["Baseline", ""])
    ws_ver.append(["测试计划名称", "测试计划版本"])
    ws_ver.append(["用例库", ""])

    wb.save(str(dest))
    return dest


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # 导入用例只依赖静态材料。不要访问示例项目的端口或读取本机其他服务的接口定义。
    monkeypatch.setattr("aqa.context.code_map_collector._probe_openapi_specs", lambda *_: ([], []))
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    models_data: dict[str, Any] = {
        "proxy": {"host": "127.0.0.1", "port": 8790, "allow_unauthenticated": True},
        "providers": {"local-openai": {"type": "openai"}},
        "models": {
            "glm-5.1": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                "upstream_model": "GLM-5.1",
                "enable_thinking": False,
                "supports_vision": False,
            }
        },
        "routes": {"default": "glm-5.1", "case_design": "glm-5.1", "case_review": "glm-5.1"},
    }
    (cfg_dir / "models.yaml").write_text(yaml.safe_dump(models_data, allow_unicode=True), encoding="utf-8")

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    load_models.cache_clear()
    reset_sandbox_driver()
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)

    from aqa.api.app import create_app

    return TestClient(create_app())


# ---------------------------------------------------------------- 1. 解析器单测


def test_codearts_234_column_excel_parsing_and_trimming(tmp_path: Path) -> None:
    xlsx_path = _build_codearts_234col_workbook(tmp_path / "codearts_export.xlsx")

    # 1) 历史用例专用解析器精准抽取 15 条用例 + 6 个关联需求，跳过 VersionInfo 与目录层级行
    report = parse_legacy_cases_files([("codearts_export.xlsx", xlsx_path)])
    assert len(report.cases) == 15
    assert report.stats["total_cases"] == 15
    assert report.stats["by_dimension"] == {"security": 3, "functional": 12}
    assert report.stats["by_priority"] == {"P2": 15}
    assert len(report.detected_requirements) == 6
    assert report.files[0]["status"] == "parsed"
    assert report.files[0]["format_detected"] == "codearts_excel"

    first = report.cases[0]
    assert first.index == 1
    assert first.legacy_code == "TYQG-AQ-20261126-003"
    assert first.title == "【企管平台】删除全局默认的敏感通话阻断模板"
    assert first.module == "企管平台"
    assert first.dimension_hint == "security"
    assert first.priority_hint == "P2"
    assert first.req_code == "IR20261119716691"
    assert len(first.preconditions) == 2
    assert len(first.step_pairs) == 2
    assert "删除失败" in first.step_pairs[1].expected

    third = report.cases[2]
    assert third.legacy_code == "TYQG-AQ-20261126-001"
    assert len(third.step_pairs) == 3
    assert "cookie" in third.step_pairs[2].step.lower()

    md = render_legacy_cases_markdown(report)
    assert "共 15 条结构化用例" in md
    assert "TYQG-AQ-20261126-003" in md
    assert "ECID-1224-128" in md
    assert "|  |  |  |  |  |" not in md

    # 子集过滤保留原 index
    sub = filter_legacy_report(report, [1, 3, 5])
    assert [c.index for c in sub.cases] == [1, 3, 5]
    assert [c.legacy_code for c in sub.cases] == ["TYQG-AQ-20261126-003", "TYQG-AQ-20261126-001", "ECID-1224-126"]

    # 2) 通用 _parse_xlsx 同步裁剪 234 列尾部冗余空列
    general_res = parse_file(xlsx_path)
    assert general_res.status == "parsed"
    header_line = next(ln for ln in general_res.markdown.splitlines() if ln.startswith("| Depth |"))
    assert header_line.count("|") <= 45  # 34 基础列 + 3 组步骤预期列 = 40 列，而非 234 列


def test_multiformat_legacy_cases_csv_xmind_docx_json_md(tmp_path: Path) -> None:
    # 1. GBK 编码禅道 CSV（含无标题续行步骤合并）
    csv_path = tmp_path / "zentao.csv"
    csv_content = (
        "用例编号,用例标题,所属模块,优先级,用例类型,前置条件,步骤,预期\n"
        "ZT-001,创建企管客户-正常流程,客户管理,1,功能测试,已登录企管端,1.填写合规客户名,1.允许输入\n"
        ",,,,,,2.点击提交保存,2.保存成功并展示在列表\n"
        "ZT-002,未授权访问客户列表,客户管理,0,安全测试,未登录,1.直接请求客户列表接口,1.返回401未认证\n"
    )
    csv_path.write_bytes(csv_content.encode("gb18030"))

    # 2. XMind 思维导图 (.xmind zip + content.json)
    xmind_path = tmp_path / "cases.xmind"
    xmind_sheets = [
        {
            "title": "登录网关",
            "rootTopic": {
                "title": "登录页",
                "children": {
                    "attached": [
                        {
                            "title": "安全网关模式",
                            "children": {
                                "attached": [
                                    {
                                        "title": "P0 短信验证码登录",
                                        "children": {"attached": [{"title": "登录成功并跳转首页"}]},
                                    }
                                ]
                            },
                        }
                    ]
                },
            },
        }
    ]
    with zipfile.ZipFile(str(xmind_path), "w") as zf:
        zf.writestr("content.json", json.dumps(xmind_sheets, ensure_ascii=False))

    # 3. Word 表格用例 (.docx)
    docx_path = tmp_path / "word_cases.docx"
    d = docx.Document()
    tbl = d.add_table(rows=2, cols=4)
    for col, txt in enumerate(["用例编号", "用例名称", "操作步骤", "预期结果"]):
        tbl.cell(0, col).text = txt
    for col, txt in enumerate(["DOC-1", "导出报表权限校验", "普通员工点击导出", "按钮置灰且接口返回403"]):
        tbl.cell(1, col).text = txt
    d.save(str(docx_path))

    # 4. JSON 用例
    json_path = tmp_path / "cases.json"
    json_path.write_text(
        json.dumps(
            {
                "test_cases": [
                    {
                        "code": "JS-01",
                        "title": "跨端同步工作号绑定状态",
                        "dimension": "integration",
                        "priority": "P1",
                        "steps": ["企管端绑定工作号", "员工端刷新查询"],
                        "expectations": [{"id": "E1", "text": "员工端可见新绑定号码"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 5. 自由文本 Markdown（无表格，走 unstructured_docs 兜底）
    md_path = tmp_path / "freeform.md"
    md_path.write_text("# 历史手工回归清单\n\n- 登录超时后刷新页面应自动跳回登录页\n- 手机号格式错误时阻止提交\n", encoding="utf-8")

    report = parse_legacy_cases_files(
        [
            ("zentao.csv", csv_path),
            ("cases.xmind", xmind_path),
            ("word_cases.docx", docx_path),
            ("cases.json", json_path),
            ("freeform.md", md_path),
        ]
    )
    assert len(report.cases) == 5
    assert len(report.unstructured_docs) == 1
    assert report.unstructured_docs[0]["filename"] == "freeform.md"

    by_code = {c.legacy_code: c for c in report.cases if c.legacy_code}
    assert len(by_code["ZT-001"].step_pairs) == 2
    assert by_code["ZT-002"].dimension_hint == "security"
    assert by_code["ZT-002"].priority_hint == "P0"
    assert by_code["DOC-1"].title == "导出报表权限校验"
    assert by_code["JS-01"].dimension_hint == "integration"

    xmind_case = next(c for c in report.cases if c.source_file == "cases.xmind")
    assert xmind_case.priority_hint == "P0"
    assert xmind_case.step_pairs[0].expected == "登录成功并跳转首页"


# ---------------------------------------------------------------- 2. API 与工作流端到端集成测试


def test_import_preview_and_generate_api_validation_and_requirement_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _setup_env(tmp_path, monkeypatch)
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ver = client.post(
        "/api/v1/projects/worknumber/versions",
        headers=headers,
        json={"name": "v3.1.0-import", "description": "导入转化测试版本"},
    ).json()
    vid = ver["id"]

    # 1) 不支持的文件后缀返回 400
    bad_ext = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-preview",
        headers=headers,
        files=[("files", ("payload.exe", io.BytesIO(b"MZ"), "application/octet-stream"))],
    )
    assert bad_ext.status_code == 400
    assert "不支持的文件格式" in bad_ext.json()["detail"]

    # 2) 上传 234 列华为云 Excel，即时返回 15 条用例与 6 个关联需求预览
    xlsx_path = _build_codearts_234col_workbook(tmp_path / "legacy_cases.xlsx")
    prev_resp = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-preview",
        headers=headers,
        files=[
            (
                "files",
                (
                    "legacy_cases.xlsx",
                    io.BytesIO(xlsx_path.read_bytes()),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            )
        ],
    )
    assert prev_resp.status_code == 200, prev_resp.text
    preview = prev_resp.json()
    batch_id = preview["batch_id"]
    assert preview["total_cases"] == 15
    assert len(preview["detected_requirements"]) == 6
    assert len(preview["cases_preview"]) == 15

    # 3) 非法 batch_id（路径穿越）拦截返回 400
    bad_batch = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-generate",
        headers=headers,
        json={"batch_id": "../../etc/passwd"},
    )
    assert bad_batch.status_code == 400

    # 4) Mock dispatch_task 验证触发接口：选中子集 [1, 3, 5]、自动同步需求并归档知识库
    dispatched: list[str] = []

    async def _fake_dispatch(task_id: str) -> None:
        dispatched.append(task_id)

    import aqa.api.routers.test_cases as tc_router

    monkeypatch.setattr(tc_router, "dispatch_task", _fake_dispatch)

    gen_resp = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-generate",
        headers=headers,
        json={
            "batch_id": batch_id,
            "selected_indices": [1, 3, 5],
            "generation_mode": "transform_and_enhance",
            "auto_match_requirements": True,
            "save_to_knowledge": True,
            "custom_prompt": "用户A对应企管管理员，用户B对应普通员工",
            "dimensions": ["functional", "security"],
        },
    )
    assert gen_resp.status_code == 200, gen_resp.text
    gdata = gen_resp.json()
    assert gdata["imported_count"] == 3
    assert gdata["task_id"] in dispatched
    assert len(gdata["synced_requirements"]) == 2
    assert all(r["created"] is True for r in gdata["synced_requirements"])
    synced_codes = {r["code"] for r in gdata["synced_requirements"]}
    assert synced_codes == {"IR20261119716691", "US20261203727753"}

    # 二次触发同一批次：幂等复用已同步的需求与知识库文档，不重复创建
    gen_resp2 = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-generate",
        headers=headers,
        json={
            "batch_id": batch_id,
            "selected_indices": [1, 3, 5],
            "generation_mode": "strict_1to1",
            "auto_match_requirements": True,
            "save_to_knowledge": True,
        },
    )
    assert gen_resp2.status_code == 200
    gdata2 = gen_resp2.json()
    assert all(r["created"] is False for r in gdata2["synced_requirements"])
    assert gdata2["target"] == 3

    with session_scope() as db:
        kd_rows = db.scalars(
            select(KnowledgeDocRow).where(
                KnowledgeDocRow.project_id == "worknumber",
                KnowledgeDocRow.source_file == f"imported_cases/{batch_id}",
            )
        ).all()
        assert len(kd_rows) == 1
        assert kd_rows[0].category == "history_case"
        req_rows = db.scalars(select(RequirementRow).where(RequirementRow.version_id == vid)).all()
        assert len(req_rows) == 2

    # 5) 任务工作台接口 /tasks?scope=test_cases 正常包含 case_import 任务
    tasks_resp = client.get(
        "/api/v1/tasks",
        headers=headers,
        params={"project_id": "worknumber", "version_id": vid, "scope": "test_cases"},
    )
    assert tasks_resp.status_code == 200
    wfs = [t["workflow"] for t in tasks_resp.json()]
    assert "case_import" in wfs


@pytest.mark.asyncio
async def test_run_imported_case_design_workflow_end_to_end_with_mock_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _setup_env(tmp_path, monkeypatch)
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    ver = client.post(
        "/api/v1/projects/worknumber/versions",
        headers=headers,
        json={"name": "v3.2.0-agent", "description": "智能体转化端到端验证"},
    ).json()
    vid = ver["id"]

    xlsx_path = _build_codearts_234col_workbook(tmp_path / "codearts_e2e.xlsx")
    prev = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-preview",
        headers=headers,
        files=[("files", ("codearts_e2e.xlsx", io.BytesIO(xlsx_path.read_bytes()), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
    ).json()
    batch_id = prev["batch_id"]

    import aqa.api.routers.test_cases as tc_router

    captured_tasks: list[str] = []

    async def _noop_dispatch(task_id: str) -> None:
        captured_tasks.append(task_id)

    monkeypatch.setattr(tc_router, "dispatch_task", _noop_dispatch)

    # ---- 场景 A：transform_and_enhance（自动匹配需求 + 分批保存 + 覆盖追踪 + 阶段二红蓝对抗修订与补漏）
    g_enh = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-generate",
        headers=headers,
        json={
            "batch_id": batch_id,
            "selected_indices": [1, 3, 5],
            "generation_mode": "transform_and_enhance",
            "auto_match_requirements": True,
            "save_to_knowledge": True,
        },
    ).json()
    task_enh_id = g_enh["task_id"]
    req_by_code = {r["code"]: r["id"] for r in g_enh["synced_requirements"]}

    stage_calls: list[str] = []

    async def _fake_run_agent_enhance(task: AgentTask, settings: Any) -> AgentResult:
        stage_calls.append(task.workflow)
        workdir = tmp_path / "mock_work" / task.task_id
        workdir.mkdir(parents=True, exist_ok=True)
        manifest = await task.prepare_workdir_hook(workdir) if task.prepare_workdir_hook else {}

        ctx_dir = workdir / ".aqa-context"
        assert (ctx_dir / "imported_cases" / "legacy_cases.json").exists()
        assert (ctx_dir / "imported_cases" / "legacy_cases.md").exists()
        legacy_md_txt = (ctx_dir / "imported_cases" / "legacy_cases.md").read_text(encoding="utf-8")
        assert "TYQG-AQ-20261126-003" in legacy_md_txt
        assert "ECID-1224-126" in legacy_md_txt

        if task.workflow == "case_import":
            save_tool = next(t for t in task.mcp_tools if t.name == "save_test_cases")
            # 第 1 批保存前 2 条，验证 remaining_uncovered_legacy 准确指出尚未转化的第 3 条
            r1 = await save_tool.handler(
                {
                    "test_cases": [
                        {
                            "title": "企管端删除全局默认敏感通话阻断模板被拒绝",
                            "module": "敏感通话阻断",
                            "dimension": "security",
                            "priority": "P0",
                            "kinds": ["api", "permission"],
                            "surfaces": ["admin_web"],
                            "actor": "admin_a",
                            "setup_steps": ["准备一条 [AQA-TEST] 普通阻断模板与一条全局默认模板 ID"],
                            "steps": ["调用删除接口删除 [AQA-TEST] 普通模板", "篡改 ID 为全局默认模板 ID 再次请求删除接口"],
                            "teardown_steps": ["确认临时模板已清理且全局默认模板未被破坏"],
                            "expectations": [
                                {"id": "E1", "check": "api", "text": "普通模板删除返回成功", "key_values": ["200"]},
                                {"id": "E2", "check": "permission", "text": "删除全局默认模板返回 403/400 拒绝", "key_values": ["403"]},
                            ],
                            "source_legacy_codes": ["TYQG-AQ-20261126-003"],
                            "trace": {"api_endpoints": ["DELETE /api/v1/block-templates/{id}"]},
                        },
                        {
                            "title": "无权限员工越权调用企管通话详情接口被拦截",
                            "module": "通话详情",
                            "dimension": "security",
                            "priority": "P0",
                            "kinds": ["api", "permission"],
                            "surfaces": ["admin_web"],
                            "actor": "emp_b",
                            "actors": ["admin_a", "emp_b"],
                            "steps": ["admin_a 获取通话详情 ID", "emp_b 携带自身鉴权态请求该通话详情接口"],
                            "expectations": [
                                {"id": "E1", "check": "permission", "text": "无权限账号访问返回 403", "key_values": ["403"]},
                            ],
                            "source_legacy_codes": ["TYQG-AQ-20261126-001"],
                            "trace": {"api_endpoints": ["GET /api/v1/calls/{id}"]},
                        },
                    ]
                }
            )
            body1 = json.loads(r1["content"][0]["text"])
            assert body1["covered_legacy_count"] == 2
            assert body1["total_legacy_count"] == 3
            assert any("ECID-1224-126" in item for item in body1["remaining_uncovered_legacy"])

            # 第 2 批保存第 3 条，验证覆盖 3/3 且 remaining 为空
            r2 = await save_tool.handler(
                {
                    "test_cases": [
                        {
                            "title": "组织管理员编辑邮箱与备注并刷新页面回读一致",
                            "module": "用户管理",
                            "dimension": "functional",
                            "priority": "P1",
                            "kinds": ["ui", "api"],
                            "surfaces": ["admin_web"],
                            "actor": "admin_a",
                            "setup_steps": ["记录组织管理员原始邮箱与备注"],
                            "steps": ["进入系统管理-用户管理编辑组织管理员邮箱与备注并保存", "刷新页面重新打开详情核对"],
                            "teardown_steps": ["恢复组织管理员原始邮箱与备注"],
                            "expectations": [
                                {"id": "E1", "check": "ui", "text": "刷新后详情页回显最新邮箱与备注", "key_values": ["updated@example.com"]},
                            ],
                            "source_legacy_codes": ["ECID-1224-126"],
                            "trace": {"api_endpoints": ["PUT /api/v1/org-admins/{id}"]},
                        }
                    ]
                }
            )
            body2 = json.loads(r2["content"][0]["text"])
            assert body2["covered_legacy_count"] == 3
            assert body2["remaining_uncovered_legacy"] == []
            return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", num_turns=3, context_manifest=manifest)

        # 阶段二 Critic：修订第 1 条并补漏 1 条关联用例
        assert (ctx_dir / "review_input.json").exists()
        review_in = json.loads((ctx_dir / "review_input.json").read_text(encoding="utf-8"))
        assert len(review_in["cases"]) == 3
        submit_tool = next(t for t in task.mcp_tools if t.name == "submit_review")
        first_cid = next(c["id"] for c in review_in["cases"] if "敏感通话阻断模板" in c["title"])
        await submit_tool.handler(
            {
                "summary": "已完成历史用例转化质量核查并补充边界场景",
                "items": [
                    {
                        "test_case_id": first_cid,
                        "verdict": "needs_revision",
                        "issues": ["补充数据库未被删除的核验"],
                        "revised": {"rationale": "由历史用例 TYQG-AQ-20261126-003 强化升级，已含防误删保护"},
                    }
                ],
                "missing_scenarios": [
                    {
                        "title": "编辑组织管理员提交非法邮箱格式被拒绝",
                        "module": "用户管理",
                        "dimension": "unit",
                        "priority": "P2",
                        "kinds": ["api"],
                        "surfaces": ["admin_web"],
                        "actor": "admin_a",
                        "steps": ["编辑组织管理员时提交非法邮箱格式 invalid-email"],
                        "expectations": [{"id": "E1", "check": "api", "text": "返回 400 校验错误", "key_values": ["400"]}],
                        "source_legacy_codes": ["ECID-1224-126"],
                    }
                ],
            }
        )
        return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", num_turns=2, context_manifest=manifest)

    monkeypatch.setattr(runner_mod, "run_agent", _fake_run_agent_enhance)

    with session_scope() as db:
        t_row = db.get(AgentTaskRow, task_enh_id)
        assert t_row is not None
        p = dict(t_row.payload or {})

    await workflows.run_imported_case_design(
        task_enh_id,
        "worknumber",
        vid,
        p["batch_id"],
        generation_mode=p["generation_mode"],
        requirement_id=p.get("requirement_id"),
        legacy_to_req_id=p.get("legacy_to_req_id"),
        dimensions=p.get("dimensions"),
        target=int(p.get("target") or 15),
        model=p.get("model"),
        custom_prompt=p.get("custom_prompt", ""),
    )

    assert stage_calls == ["case_import", "case_review"]

    with session_scope() as db:
        done_task = db.get(AgentTaskRow, task_enh_id)
        assert done_task is not None
        assert done_task.status == "completed"
        assert done_task.result["count"] == 4
        assert set(done_task.result["covered_legacy_codes"]) == {
            "TYQG-AQ-20261126-003",
            "TYQG-AQ-20261126-001",
            "ECID-1224-126",
        }
        cases = db.scalars(
            select(CaseRow).where(CaseRow.project_id == "worknumber", CaseRow.version_id == vid)
        ).all()
        assert len(cases) == 4
        by_title = {c.title: c for c in cases}

        c_sec = by_title["企管端删除全局默认敏感通话阻断模板被拒绝"]
        assert c_sec.code.startswith("TP-")
        assert c_sec.requirement_id == req_by_code["IR20261119716691"]
        assert "legacy:TYQG-AQ-20261126-003" in (c_sec.trace or {}).get("doc_refs", [])
        assert "TYQG-AQ-20261126-003" in (c_sec.trace or {}).get("legacy_codes", [])
        assert "已含防误删保护" in c_sec.rationale

        c_edit = by_title["组织管理员编辑邮箱与备注并刷新页面回读一致"]
        assert c_edit.requirement_id == req_by_code["US20261203727753"]

        c_supp = by_title["编辑组织管理员提交非法邮箱格式被拒绝"]
        assert c_supp.requirement_id == req_by_code["US20261203727753"]
        assert "legacy:ECID-1224-126" in (c_supp.trace or {}).get("doc_refs", [])

    # ---- 场景 B：strict_1to1（全部覆盖后，阶段二即使给出额外 missing_scenarios 也不发散落库）
    ver2 = client.post(
        "/api/v1/projects/worknumber/versions",
        headers=headers,
        json={"name": "v3.2.1-strict", "description": "严格1对1转化验证"},
    ).json()
    vid2 = ver2["id"]
    g_strict = client.post(
        f"/api/v1/projects/worknumber/versions/{vid2}/test-cases/import-generate",
        headers=headers,
        json={
            "batch_id": batch_id,
            "selected_indices": [1],
            "generation_mode": "strict_1to1",
            "auto_match_requirements": False,
            "save_to_knowledge": False,
        },
    ).json()
    task_strict_id = g_strict["task_id"]

    async def _fake_run_agent_strict(task: AgentTask, settings: Any) -> AgentResult:
        workdir = tmp_path / "mock_work" / task.task_id
        workdir.mkdir(parents=True, exist_ok=True)
        manifest = await task.prepare_workdir_hook(workdir) if task.prepare_workdir_hook else {}
        if task.workflow == "case_import":
            save_tool = next(t for t in task.mcp_tools if t.name == "save_test_cases")
            await save_tool.handler(
                {
                    "test_cases": [
                        {
                            "title": "严格转化-删除全局默认敏感通话阻断模板拒绝",
                            "dimension": "security",
                            "priority": "P0",
                            "steps": ["调用删除接口删除全局默认模板"],
                            "expectations": [{"id": "E1", "check": "permission", "text": "返回 403", "key_values": ["403"]}],
                            "source_legacy_codes": ["TYQG-AQ-20261126-003"],
                        }
                    ]
                }
            )
            return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", num_turns=1, context_manifest=manifest)
        submit_tool = next(t for t in task.mcp_tools if t.name == "submit_review")
        await submit_tool.handler(
            {
                "summary": "全部导入用例已 1:1 转化",
                "items": [],
                "missing_scenarios": [
                    {
                        "title": "不应在 strict_1to1 中落库的发散用例",
                        "dimension": "ux",
                        "priority": "P3",
                        "steps": ["额外发散步骤"],
                        "expectations": [{"id": "E1", "check": "ui", "text": "额外预期"}],
                    }
                ],
            }
        )
        return AgentResult(task_id=task.task_id, status="completed", model="glm-5.1", num_turns=1, context_manifest=manifest)

    monkeypatch.setattr(runner_mod, "run_agent", _fake_run_agent_strict)
    assert (storage_root() / "worknumber" / "imported_cases" / batch_id / "selected_report.json").exists()
    await workflows.run_imported_case_design(
        task_strict_id,
        "worknumber",
        vid2,
        batch_id,
        generation_mode="strict_1to1",
        target=1,
    )
    with session_scope() as db:
        strict_cases = db.scalars(
            select(CaseRow).where(CaseRow.project_id == "worknumber", CaseRow.version_id == vid2)
        ).all()
        assert len(strict_cases) == 1
        assert strict_cases[0].title == "严格转化-删除全局默认敏感通话阻断模板拒绝"


def test_resolve_primary_requirement_comma_separated() -> None:
    from aqa.api.routers.test_cases import _resolve_primary_requirement

    code1, title1 = _resolve_primary_requirement(
        "US20260706634455,IR20260702634125",
        "【前端任务】【通用版企管PC】员工标签功能,【通用版企管PC】员工标签功能",
    )
    assert code1 == "IR20260702634125"
    assert title1 == "【通用版企管PC】员工标签功能"

    code2, title2 = _resolve_primary_requirement(
        "IR20261116715602,US20261117715625",
        "【通用版运管】智能工单配置,【前端任务】【通用版企管】智能工单列表",
    )
    assert code2 == "US20261117715625"
    assert title2 == "【前端任务】【通用版企管】智能工单列表"


@pytest.mark.asyncio
async def test_run_imported_case_design_auto_sharding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import aqa.api.routers.test_cases as tc_router

    client = _setup_env(tmp_path, monkeypatch)
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ver = client.post(
        "/api/v1/projects/worknumber/versions",
        headers=headers,
        json={"name": "v3.3.0-sharded", "description": "大批量分片导入转化验证"},
    ).json()
    vid = ver["id"]

    # 构造 32 条结构化历史用例（> 25 阈值，自动拆分为 2 个并发分片）
    csv_lines = ["用例编号,用例标题,所属模块,优先级,用例类型,需求编号,需求名称,步骤,预期"]
    for i in range(1, 33):
        req_c = "IR20260101000001" if i <= 18 else "IR20260101000002"
        req_t = "【通用版企管PC】员工管理" if i <= 18 else "【通用版企管PC】工作号管理"
        csv_lines.append(
            f"QG-SHARD-{i:03d},企管PC用例-{i:02d},通用版企管PC,P1,功能测试,{req_c},{req_t},执行操作{i},返回成功{i}"
        )
    csv_bytes = "\n".join(csv_lines).encode("utf-8")

    prev = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-preview",
        headers=headers,
        files=[("files", ("sharded_32.csv", io.BytesIO(csv_bytes), "text/csv"))],
    ).json()
    assert prev["total_cases"] == 32
    batch_id = prev["batch_id"]

    async def _noop_dispatch(_task_id: str) -> None:
        return None

    monkeypatch.setattr(tc_router, "dispatch_task", _noop_dispatch)

    gen = client.post(
        f"/api/v1/projects/worknumber/versions/{vid}/test-cases/import-generate",
        headers=headers,
        json={
            "batch_id": batch_id,
            "generation_mode": "transform_and_enhance",
            "auto_match_requirements": True,
            "save_to_knowledge": False,
        },
    ).json()
    task_id = gen["task_id"]
    assert gen["imported_count"] == 32

    seen_shards: list[tuple[str, int, list[str]]] = []

    async def _fake_run_agent_sharded(task: AgentTask, settings: Any) -> AgentResult:
        workdir = tmp_path / "mock_sharded" / task.task_id
        workdir.mkdir(parents=True, exist_ok=True)
        manifest = await task.prepare_workdir_hook(workdir) if task.prepare_workdir_hook else {}

        legacy_json = json.loads(
            (workdir / ".aqa-context" / "imported_cases" / "legacy_cases.json").read_text(encoding="utf-8")
        )
        shard_cases = legacy_json["cases"]
        save_tool = next(t for t in task.mcp_tools if t.name == "save_test_cases")
        payload_cases = [
            {
                "title": f"转化-{c['title']}",
                "module": c["module"],
                "dimension": "functional",
                "priority": "P1",
                "steps": [f"执行 {c['legacy_code']}"],
                "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
                "source_legacy_codes": [c["legacy_code"]],
                "trace": {"api_endpoints": ["/api/v1/worknumber/test"]},
            }
            for c in shard_cases
        ]
        res = await save_tool.handler({"test_cases": payload_cases})
        res_obj = json.loads(res["content"][0]["text"])
        seen_shards.append((task.task_id, len(shard_cases), res_obj["remaining_uncovered_legacy"]))
        return AgentResult(task_id=task.task_id, status="completed", model="glm-5.2", num_turns=2, context_manifest=manifest)

    monkeypatch.setattr(runner_mod, "run_agent", _fake_run_agent_sharded)

    with session_scope() as db:
        trow = db.get(AgentTaskRow, task_id)
        assert trow is not None
        p = dict(trow.payload or {})

    await workflows.run_imported_case_design(
        task_id,
        "worknumber",
        vid,
        batch_id,
        generation_mode=p["generation_mode"],
        legacy_to_req_id=p.get("legacy_to_req_id"),
        dimensions=p.get("dimensions"),
        target=int(p.get("target") or 32),
    )

    # 32 条用例按 10 条/片（max_tolerant=12）拆分为 4 片（10 + 8 + 10 + 4），每片 remaining_uncovered_legacy 均精确清空
    assert len(seen_shards) == 4
    assert sorted(cnt for _, cnt, _ in seen_shards) == [4, 8, 10, 10]
    assert all(rem == [] for _, _, rem in seen_shards)

    with session_scope() as db:
        done_task = db.get(AgentTaskRow, task_id)
        assert done_task is not None
        assert done_task.status == "completed"
        assert done_task.result["shards_total"] == 4
        assert done_task.result["shards_completed"] == 4
        assert done_task.result["count"] == 32
        assert len(done_task.result["covered_legacy_codes"]) == 32

        rows = db.scalars(
            select(CaseRow).where(CaseRow.project_id == "worknumber", CaseRow.version_id == vid)
        ).all()
        assert len(rows) == 32
        # 验证并发写库无重号
        assert len({r.code for r in rows}) == 32
        assert all(r.requirement_id is not None for r in rows)

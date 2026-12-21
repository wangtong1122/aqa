"""全栈集成与单元测试：原生上下文引擎、安全护栏、多模态视觉、统一工具集、红蓝对抗闭环、双跑幂等与 API 可观测性。"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Self

import docx
import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

import aqa.agent.runner as runner_mod
import aqa.api.routers.rules_knowledge as rules_knowledge_router
from aqa import workflows
from aqa.agent.runner import DISABLED_TOOLS, AgentResult, AgentTask, run_agent
from aqa.agent.tools import unified_context_tools
from aqa.config import (
    Account,
    AuthConfig,
    DatabaseConfig,
    EnvironmentConfig,
    ProjectConfig,
    RepoConfig,
    RuntimeSettings,
)
from aqa.context import ProjectContextHub, verify_asset_trace
from aqa.context.code_map_collector import collect_repo_code_map
from aqa.context.db_schema_collector import collect_project_db_schemas, get_db_cache_status
from aqa.context.git_collector import collect_repo_git_snapshot, inspect_repo_git
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    BusinessRuleRow,
    DefectRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectRepoRow,
    ProjectRow,
    RequirementFileRow,
    RequirementRow,
    VersionRow,
)
from aqa.db.tables import TestCaseRow as CaseRow
from aqa.db.tables import TestReviewRow as ReviewRow
from aqa.db.tables import TestScriptRow as ScriptRow
from aqa.exploration import BrowserExplorerSession
from aqa.guard.assertions import analyze_script, verify_runtime_execution
from aqa.guard.hooks import GuardPolicy
from aqa.ingest.parser import parse_file
from aqa.models import Expectation, RunRecord
from aqa.models import TestOutcome as OutcomeModel
from aqa.models import TestPoint as TPModel
from aqa.runtime.db import ReadonlyDB, actor_session_lock
from aqa.sandbox_driver import DockerSandboxDriver, SandboxConfig, TaskLaunchSpec, reset_sandbox_driver
from aqa.secrets import encrypt_value, generate_master_key
from aqa.store import Store
from aqa.workflows import defects as wf_defects
from tests.helpers import pending_tasks, seed_demo_projects, seed_models

# ---------------------------------------------------------------- Helpers


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "AQA Tester")
    _git(repo, "config", "user.email", "tester@aqa.local")


def _seed_models(
    *,
    supports_vision: bool = False,
    with_vision_route: bool = True,
) -> None:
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
                "supports_vision": supports_vision,
            },
            "vision-vlm": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                "upstream_model": "Qwen-VL",
                "enable_thinking": False,
                "supports_vision": True,
            },
        },
        "routes": {
            "default": "glm-5.1",
            "case_design": "glm-5.1",
            "case_review": "glm-5.1",
            "script_generation": "glm-5.1",
            **({"vision": "vision-vlm"} if with_vision_route else {}),
        },
    }
    seed_models(models_data)


def _setup_platform_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    seed_demo: bool = True,
) -> tuple[str, Path]:
    secret_key = generate_master_key()
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", secret_key)
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_sandbox_driver()
    reset_engine()
    init_db()
    _seed_models()
    if seed_demo:
        with session_scope() as db:
            seed_demo_projects(db)
    return secret_key, cfg_dir


def _create_sample_business_sqlite(db_file: Path) -> None:
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                password TEXT,
                api_token TEXT,
                phone TEXT,
                id_card TEXT,
                email TEXT,
                status TEXT,
                dept_id INTEGER
            );
            INSERT INTO users VALUES
              (1, 'alice', 'SuperSecretPass123', 'tok-live-999', '13800138000', '110101199001011234', 'alice@corp.test', 'active', 100),
              (2, 'bob', 'BobSecret456', 'tok-bob-888', '13900139000', '310101199202022345', 'bob@corp.test', 'frozen', 200),
              (3, '[AQA-TEST] temp_user', 'TmpPass789', NULL, '13700137000', '440101199503033456', 'tmp@corp.test', 'active', 100);

            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                order_status TEXT NOT NULL,
                amount REAL NOT NULL,
                dept_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );
            INSERT INTO orders VALUES
              (101, 'Q1 Server Purchase', 'paid', 12000.5, 100, 1),
              (102, 'Q2 Cloud License', 'pending', 8500.0, 200, 2),
              (103, '[AQA-TEST] Dirty Order 1', 'cancelled', 99.0, 100, 1),
              (104, '[AQA-TEST] Dirty Order 2', 'pending', 199.0, 200, 2);

            CREATE TABLE sys_dict_role (
                id INTEGER PRIMARY KEY,
                role_code TEXT NOT NULL,
                role_name TEXT NOT NULL,
                secret_token TEXT
            );
            INSERT INTO sys_dict_role VALUES
              (1, 'ADMIN', '系统管理员', 'dict-secret-token-1'),
              (2, 'PM', '项目经理', 'dict-secret-token-2');
            """
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 1. git_collector


def test_git_collector_readonly_snapshot_and_zero_mutation(tmp_path: Path) -> None:
    repo = tmp_path / "demo-repo"
    _init_git_repo(repo)

    (repo / "app.py").write_text("def hello():\n    return 'v1'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: initial commit")

    (repo / "app.py").write_text("def hello():\n    return 'v2'\n", encoding="utf-8")
    (repo / "billing.py").write_text("RATE = 100\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: add billing module")

    (repo / "app.py").write_text("def hello():\n    return 'v3'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix: update hello return value")

    # 故意保留一个工作区未提交修改和一个未跟踪文件，验证采集前后工作区 100% 原样不变
    (repo / "billing.py").write_text("RATE = 200\n", encoding="utf-8")
    (repo / "scratch_untracked.txt").write_text("do-not-touch\n", encoding="utf-8")

    status_before = _git(repo, "status", "--porcelain")
    head_before = _git(repo, "rev-parse", "HEAD").strip()
    billing_before = (repo / "billing.py").read_text(encoding="utf-8")
    untracked_before = (repo / "scratch_untracked.txt").read_text(encoding="utf-8")

    out_dir = tmp_path / "git-snap"
    res = collect_repo_git_snapshot(repo, out_dir)

    assert res["exists"] is True
    assert res["is_git_repo"] is True
    assert res["head_sha"] == head_before
    assert res["dirty"] is True
    assert res["modified_files_count"] == 1
    assert res["untracked_files_count"] == 1

    for fname in ("info.json", "recent_log.md", "hotspots.md", "recent_diff.patch"):
        assert (out_dir / fname).exists(), f"missing {fname}"

    info_json = json.loads((out_dir / "info.json").read_text(encoding="utf-8"))
    assert info_json["head_sha"] == head_before
    assert info_json["head_subject"] == "fix: update hello return value"

    recent_log = (out_dir / "recent_log.md").read_text(encoding="utf-8")
    assert "feat: add billing module" in recent_log
    assert "fix: update hello return value" in recent_log

    hotspots = (out_dir / "hotspots.md").read_text(encoding="utf-8")
    assert "`app.py`" in hotspots
    assert "| 1 | 3 | `app.py` |" in hotspots

    patch_txt = (out_dir / "recent_diff.patch").read_text(encoding="utf-8")
    assert "RATE = 200" in patch_txt

    # 确认仓库工作树与 git status 100% 未受污染
    assert _git(repo, "status", "--porcelain") == status_before
    assert _git(repo, "rev-parse", "HEAD").strip() == head_before
    assert (repo / "billing.py").read_text(encoding="utf-8") == billing_before
    assert (repo / "scratch_untracked.txt").read_text(encoding="utf-8") == untracked_before

    # 非 Git 目录平稳降级
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    non_git_info = inspect_repo_git(non_git)
    assert non_git_info["exists"] is True
    assert non_git_info["is_git_repo"] is False
    snap_ng = collect_repo_git_snapshot(non_git, tmp_path / "ng-snap")
    assert snap_ng["is_git_repo"] is False
    assert (tmp_path / "ng-snap" / "info.json").exists()


# ---------------------------------------------------------------- 2. code_map_collector


def test_code_map_collector_multistack_no_200_truncation_and_commit_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))

    repo = tmp_path / "fullstack-repo"
    _init_git_repo(repo)

    # 1) FastAPI 路由 + Depends + Pydantic DTO
    (repo / "backend" / "api").mkdir(parents=True)
    (repo / "backend" / "api" / "orders.py").write_text(
        """
from fastapi import APIRouter, Depends
from pydantic import BaseModel

router = APIRouter(prefix="/api/orders", dependencies=[Depends(require_login)])

class OrderCreateDTO(BaseModel):
    title: str
    amount: float

@router.post("/create")
def create_order(body: OrderCreateDTO, user=Depends(require_role_pm)):
    return {"ok": True}
""",
        encoding="utf-8",
    )

    # 2) Spring Boot Controller + @PreAuthorize + @Valid DTO
    (repo / "java" / "com" / "acme").mkdir(parents=True)
    (repo / "java" / "com" / "acme" / "InvoiceApproveDto.java").write_text(
        """
package com.acme;
public class InvoiceApproveDto {
    @NotNull
    private Long invoiceId;
    @NotBlank
    private String reason;
}
""",
        encoding="utf-8",
    )
    (repo / "java" / "com" / "acme" / "InvoiceController.java").write_text(
        """
package com.acme;
@RestController
@RequestMapping("/api/v2/invoices")
public class InvoiceController {
    @PreAuthorize("hasRole('FINANCE')")
    @PostMapping("/approve")
    public Object approve(@Valid @RequestBody InvoiceApproveDto dto) {
        return null;
    }
}
""",
        encoding="utf-8",
    )

    # 3) Vue 路由 + meta 权限 + 按钮指令 + API 封装
    (repo / "web" / "src" / "api").mkdir(parents=True)
    (repo / "web" / "src" / "views").mkdir(parents=True)
    (repo / "web" / "src" / "router").mkdir(parents=True)
    (repo / "web" / "src" / "api" / "orders.ts").write_text(
        """
export const createOrderApi = (data: unknown) => request.post('/api/orders/create', data)
""",
        encoding="utf-8",
    )
    (repo / "web" / "src" / "views" / "OrdersAudit.vue").write_text(
        """
<template>
  <div>
    <el-button v-hasPermi="['order:export']">导出</el-button>
    <el-button v-permission="'order:approve'">审批</el-button>
  </div>
</template>
<script setup lang="ts">
import { createOrderApi } from '@/api/orders'
</script>
""",
        encoding="utf-8",
    )
    (repo / "web" / "src" / "router" / "index.ts").write_text(
        """
import { createRouter } from 'vue-router'
export const routes = [
  {
    path: '/orders/audit',
    name: 'OrdersAudit',
    component: () => import('@/views/OrdersAudit.vue'),
    meta: { title: '订单审计', permissions: ['order:audit:view'] }
  }
]
""",
        encoding="utf-8",
    )

    # 4) 写入 215 个额外模块文件并在末尾文件 mod_214.py 放路由，证明无 200 文件截断！
    mods_dir = repo / "backend" / "modules"
    mods_dir.mkdir(parents=True)
    for i in range(215):
        if i == 214:
            content = (
                "from fastapi import APIRouter\n"
                "router = APIRouter(prefix='/api/tail')\n"
                "@router.get('/item-214')\n"
                "def get_tail():\n    return {}\n"
            )
        else:
            content = f"VALUE_{i} = {i}\n"
        (mods_dir / f"mod_{i:03d}.py").write_text(content, encoding="utf-8")

    # 忽略目录中的噪音文件不应被扫描
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "noise.ts").write_text("export const x = '/api/noise'", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: multistack repo with >200 files")

    out1 = tmp_path / "cm1"
    meta1 = collect_repo_code_map(
        repos=[{"name": "fullstack", "local_path": str(repo)}],
        out_dir=out1,
        project_id="proj_cm",
        force_refresh=False,
    )
    assert meta1["repos"][0]["files_scanned"] > 200
    assert meta1["repos"][0]["cache_hit"] is False
    assert meta1["cache_hits"] == 0

    backend_apis = json.loads((out1 / "backend_apis.json").read_text(encoding="utf-8"))
    api_paths = {(e["method"], e["path"]) for e in backend_apis}
    assert ("POST", "/api/orders/create") in api_paths
    assert ("POST", "/api/v2/invoices/approve") in api_paths
    assert ("GET", "/api/tail/item-214") in api_paths

    fastapi_ep = next(e for e in backend_apis if e["path"] == "/api/orders/create")
    assert any("require_login" in a or "require_role_pm" in a for a in fastapi_ep["auth"])
    assert any("OrderCreateDTO" in h and "amount" in h for h in fastapi_ep["dto_hints"])

    spring_ep = next(e for e in backend_apis if e["path"] == "/api/v2/invoices/approve")
    assert any("FINANCE" in a for a in spring_ep["auth"])
    assert any("InvoiceApproveDto" in h and "invoiceId" in h for h in spring_ep["dto_hints"])

    fe_routes = json.loads((out1 / "frontend_routes.json").read_text(encoding="utf-8"))
    audit_route = next(r for r in fe_routes if r["path"] == "/orders/audit")
    assert "order:audit:view" in audit_route["meta_permissions"]
    assert "order:export" in audit_route["button_permissions"]
    assert "order:approve" in audit_route["button_permissions"]
    assert "/api/orders/create" in audit_route["api_calls"]

    # 第二次按同一 Commit SHA 采集应命中缓存
    out2 = tmp_path / "cm2"
    meta2 = collect_repo_code_map(
        repos=[{"name": "fullstack", "local_path": str(repo)}],
        out_dir=out2,
        project_id="proj_cm",
        force_refresh=False,
    )
    assert meta2["cache_hits"] == 1
    assert meta2["repos"][0]["cache_hit"] is True
    assert meta2["backend_apis_count"] == meta1["backend_apis_count"]


# ---------------------------------------------------------------- 3. db_schema_collector


def test_db_schema_collector_masking_enums_dicts_accounts_dirty_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DB_SCHEMA_CACHE_TTL_S", "1800")

    db_file = tmp_path / "biz.db"
    _create_sample_business_sqlite(db_file)

    cfg = ProjectConfig(
        id="proj-db",
        code="DBP",
        name="DB Profiling Proj",
        repos=[],
        environment=EnvironmentConfig(base_urls={"api": "http://127.0.0.1:9000"}, data_prefix="[AQA-TEST]"),
        databases={"main": DatabaseConfig(dsn_env="AQA_DB_MAIN_DSN", description="主业务库", max_rows=200)},
        accounts=[
            Account(alias="pm_a", role="PM", attributes={"dept_id": 100, "user_id": 1, "username": "alice"}),
            Account(alias="pm_b", role="PM", attributes={"dept_id": 200, "user_id": 2, "username": "bob"}),
        ],
    )
    dsn_overrides = {"AQA_DB_MAIN_DSN": f"sqlite:///{db_file}"}

    out1 = tmp_path / "db_out_1"
    res1 = collect_project_db_schemas(
        cfg=cfg,
        dsn_overrides=dsn_overrides,
        out_dir=out1,
        project_id="proj-db",
        force_refresh=False,
    )
    assert len(res1) == 1
    info = res1[0]
    assert info["cache_hit"] is False
    assert info["ttl_seconds"] == 1800
    assert info["tables_count"] == 3
    assert info["dictionaries_count"] >= 1
    assert info["dirty_rows_total"] >= 3

    db_dir = out1 / "main"
    users_md = (db_dir / "tables" / "users.md").read_text(encoding="utf-8")
    # 敏感列必须全部脱敏
    for secret in ("SuperSecretPass123", "tok-live-999", "13800138000", "110101199001011234", "alice@corp.test"):
        assert secret not in users_md, f"sensitive value leaked: {secret}"
    assert "***MASKED***" in users_md
    # 状态枚举 DISTINCT 分布
    assert "active" in users_md and "frozen" in users_md

    orders_md = (db_dir / "tables" / "orders.md").read_text(encoding="utf-8")
    assert "paid" in orders_md and "pending" in orders_md and "cancelled" in orders_md

    # 字典小表全表脱敏快照
    dict_md = (db_dir / "dictionaries" / "sys_dict_role.md").read_text(encoding="utf-8")
    assert "系统管理员" in dict_md and "项目经理" in dict_md
    assert "dict-secret-token-1" not in dict_md
    assert "***MASKED***" in dict_md

    # account_data_map.md 关联测试账号与跨部门靶标
    acc_map = (db_dir / "account_data_map.md").read_text(encoding="utf-8")
    assert "pm_a" in acc_map and "pm_b" in acc_map
    assert "dept_id" in acc_map

    # dirty_data_report.md 检出 [AQA-TEST] 残留脏数据
    dirty_md = (db_dir / "dirty_data_report.md").read_text(encoding="utf-8")
    assert "[AQA-TEST]" in dirty_md
    assert "orders" in dirty_md

    # 撤销旧的 30 分钟配置后，已有缓存按当前默认的 7 天有效期判断。
    monkeypatch.delenv("AQA_DB_SCHEMA_CACHE_TTL_S")
    monkeypatch.setattr(time, "time", lambda: info["collected_ts"] + 604799)
    out2 = tmp_path / "db_out_2"
    res2 = collect_project_db_schemas(
        cfg=cfg,
        dsn_overrides=dsn_overrides,
        out_dir=out2,
        project_id="proj-db",
        force_refresh=False,
    )
    assert res2[0]["cache_hit"] is True
    assert res2[0]["ttl_seconds"] == 604800
    status = get_db_cache_status("proj-db", ["main"])[0]
    assert status["ttl_seconds"] == 604800
    assert status["stale"] is False
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: info["collected_ts"] + 604800)
        assert get_db_cache_status("proj-db", ["main"])[0]["stale"] is True

    # force_refresh=True 强制穿透刷新
    out3 = tmp_path / "db_out_3"
    res3 = collect_project_db_schemas(
        cfg=cfg,
        dsn_overrides=dsn_overrides,
        out_dir=out3,
        project_id="proj-db",
        force_refresh=True,
    )
    assert res3[0]["cache_hit"] is False
    assert res3[0]["ttl_seconds"] == 604800

    # 缓存状态查询
    cache_st = get_db_cache_status("proj-db", ["main"])
    assert len(cache_st) == 1
    assert cache_st[0]["cached"] is True
    assert cache_st[0]["stale"] is False
    assert cache_st[0]["dirty_rows_total"] >= 3


# ---------------------------------------------------------------- 4. ingest/parser.py & rules_knowledge


def test_parser_docx_pdf_embedded_images_and_knowledge_vision_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 启动一个本地假多模态视觉代理服务
    vision_requests: list[dict[str, Any]] = []

    class _FakeVisionHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            vision_requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            payload = {
                "id": "msg_vis_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "视觉识别结果：审批提交按钮与金额输入框"}],
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _FakeVisionHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    vision_url = f"http://127.0.0.1:{port}"

    try:
        # 1) DOCX 内嵌图片提取 + 视觉解析
        png_path = tmp_path / "embed.png"
        Image.new("RGB", (140, 100), color=(30, 120, 210)).save(str(png_path))
        docx_path = tmp_path / "spec_flow.docx"
        d = docx.Document()
        d.add_heading("报销审批流程图", level=1)
        d.add_paragraph("主流程见下图：")
        d.add_picture(str(png_path))
        d.save(str(docx_path))

        res_docx = parse_file(
            docx_path,
            vision_endpoint=vision_url,
            vision_token="tok-vis",
            vision_model="vision-vlm",
        )
        assert res_docx.status == "parsed"
        docx_assets = tmp_path / "spec_flow_assets"
        assert docx_assets.exists()
        assert res_docx.meta and len(res_docx.meta.get("embedded_images") or []) == 1
        assert Path(res_docx.meta["embedded_images"][0]).parent == docx_assets
        assert "视觉识别结果：审批提交按钮与金额输入框" in res_docx.markdown

        # 2) PDF 内嵌图片提取 + 视觉解析
        pdf_path = tmp_path / "proto_sheet.pdf"
        Image.new("RGB", (160, 120), color=(220, 80, 60)).save(str(pdf_path), format="PDF")
        res_pdf = parse_file(
            pdf_path,
            vision_endpoint=vision_url,
            vision_token="tok-vis",
            vision_model="vision-vlm",
        )
        assert res_pdf.status == "parsed"
        pdf_assets = tmp_path / "proto_sheet_assets"
        assert pdf_assets.exists()
        assert res_pdf.meta and len(res_pdf.meta.get("embedded_images") or []) >= 1
        assert Path(res_pdf.meta["embedded_images"][0]).parent == pdf_assets
        assert "视觉识别结果：审批提交按钮与金额输入框" in res_pdf.markdown

        # 3) rules_knowledge.import_history_files 透传 vision 参数到 parse_file
        _setup_platform_env(tmp_path / "plat", monkeypatch, seed_demo=True)
        monkeypatch.setenv("AQA_PROXY_URL", vision_url)

        captured_vision_kwargs: list[dict[str, Any]] = []
        orig_parse_file = rules_knowledge_router.parse_file

        def _spy_parse_file(path: Path, **kwargs: Any):
            captured_vision_kwargs.append(dict(kwargs))
            return orig_parse_file(path, **kwargs)

        monkeypatch.setattr(rules_knowledge_router, "parse_file", _spy_parse_file)

        from aqa.api.app import create_app

        client = TestClient(create_app())
        tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()[
            "access_token"
        ]
        headers = {"Authorization": f"Bearer {tok}"}

        img_bytes = io.BytesIO()
        Image.new("RGB", (180, 120), color=(10, 180, 90)).save(img_bytes, format="PNG")
        resp = client.post(
            "/api/v1/projects/finops/knowledge/import-files",
            headers=headers,
            data={"category": "prototype"},
            files=[("files", ("approval_proto.png", io.BytesIO(img_bytes.getvalue()), "image/png"))],
        )
        assert resp.status_code == 200, resp.text
        imported = resp.json()["imported"]
        assert len(imported) == 1
        assert imported[0]["parse_status"] == "parsed"
        assert "视觉识别结果：审批提交按钮与金额输入框" in imported[0]["content_md"]
        assert captured_vision_kwargs
        assert captured_vision_kwargs[0]["vision_endpoint"] == vision_url
        assert captured_vision_kwargs[0]["vision_model"] == "vision-vlm"
        assert captured_vision_kwargs[0]["vision_token"]
    finally:
        srv.shutdown()
        reset_engine()


# ---------------------------------------------------------------- 5. ProjectContextHub & verify_asset_trace


def test_project_context_hub_untruncated_materialization_and_verify_asset_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_platform_env(tmp_path, monkeypatch, seed_demo=False)

    repo = tmp_path / "ctx-repo"
    _init_git_repo(repo)
    (repo / "src" / "api").mkdir(parents=True)
    (repo / "src" / "api" / "orders.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api')\n@router.get('/orders')\ndef list_orders():\n    return []\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init repo")

    biz_db = tmp_path / "biz_ctx.db"
    _create_sample_business_sqlite(biz_db)

    long_req_marker = "END_OF_26K_REQUIREMENT_SPEC_MARKER"
    long_kd_marker = "END_OF_26K_KNOWLEDGE_DOC_MARKER"
    long_rule_marker = "END_OF_26K_BUSINESS_RULE_MARKER"
    long_case_marker = "END_OF_26K_TEST_CASE_MARKER"

    with session_scope() as db:
        proj = ProjectRow(id="ctxproj", code="CTX", name="上下文测试项目", allowed_hosts=["127.0.0.1"])
        db.add(proj)
        db.flush()
        ver = VersionRow(project_id="ctxproj", name="v1.0.0", status="active")
        db.add(ver)
        db.flush()
        db.add(
            ProjectRepoRow(
                project_id="ctxproj",
                name="backend",
                repo_type="backend",
                local_path=str(repo),
            )
        )
        db.add(
            ProjectDatabaseRow(
                project_id="ctxproj",
                name="main",
                db_type="mysql",
                dsn_env="AQA_DB_CTX_MAIN",
                dsn_encrypted=encrypt_value(f"sqlite:///{biz_db}"),
                description="主业务库",
            )
        )
        db.add(
            ProjectAccountRow(
                project_id="ctxproj",
                alias="pm_a",
                role="PM",
                attributes={"dept_id": 100, "user_id": 1},
                credentials_encrypted={"password": encrypt_value("TOP_SECRET_CRED_999")},
            )
        )
        db.add(
            BusinessRuleRow(
                project_id="ctxproj",
                code="BR-0001",
                title="长规则测试",
                module="订单",
                category="business",
                content=("规则正文" * 7000) + long_rule_marker,
                status="active",
            )
        )
        db.add(
            KnowledgeDocRow(
                project_id="ctxproj",
                title="超长历史知识库文档",
                category="history_req",
                content_md=("知识正文" * 7000) + long_kd_marker,
            )
        )
        req = RequirementRow(
            project_id="ctxproj",
            version_id=ver.id,
            code="REQ-0001",
            title="超长需求文档测试",
            summary="验证无截断物化",
        )
        db.add(req)
        db.flush()
        db.add(
            RequirementFileRow(
                requirement_id=req.id,
                filename="long_prd.md",
                file_role="prd",
                ext=".md",
                storage_path=str(tmp_path / "long_prd.md"),
                parsed_md=("需求细则" * 7000) + long_req_marker,
                parse_status="parsed",
            )
        )
        tc = CaseRow(
            code="TP-CTX-0001",
            project_id="ctxproj",
            version_id=ver.id,
            requirement_id=req.id,
            title="验证超长用例无截断",
            module="订单",
            dimension="functional",
            priority="P0",
            kinds=["api"],
            actor="pm_a",
            steps=[("步骤说明" * 7000) + long_case_marker],
            expectations=[{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
            status="approved",
        )
        db.add(tc)
        db.flush()
        db.add(
            ScriptRow(
                test_case_id=tc.id,
                version=1,
                kind="executable",
                filename="test_ctx_0001.py",
                source_code='from aqa.runtime import check\nTEST_POINT_ID = "TP-CTX-0001"\ndef test_ok():\n    check("E1", 200, "==", 200)\n',
                verification_status="passed",
            )
        )
        ver_id, req_id = ver.id, req.id

    work = tmp_path / "session_work"
    work.mkdir()
    manifest = ProjectContextHub.materialize_task_context(
        project_id="ctxproj",
        workdir=work,
        version_id=ver_id,
        requirement_id=req_id,
    )

    ctx_dir = work / ".aqa-context"
    assert (ctx_dir / "INDEX.md").exists()
    assert (ctx_dir / "MANIFEST.json").exists()
    manifest_disk = json.loads((ctx_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest_disk["project_id"] == "ctxproj"
    assert manifest_disk["total_files"] == manifest["total_files"]
    assert manifest_disk["total_bytes"] > 100_000
    assert set(manifest["valid_db_tables"]) >= {"users", "orders", "sys_dict_role"}

    # 软链验证
    repo_link = ctx_dir / "repos" / "backend"
    assert repo_link.is_symlink()
    assert repo_link.resolve() == repo.resolve()

    # 凭证与明文 DSN 绝不泄露进 project.json
    proj_json_txt = (ctx_dir / "project.json").read_text(encoding="utf-8")
    assert "TOP_SECRET_CRED_999" not in proj_json_txt
    assert "sqlite:///" not in proj_json_txt

    # 超过 25,000 字资产全部无截断保留
    cur_req_txt = (ctx_dir / "requirements" / "CURRENT_REQUIREMENT.md").read_text(encoding="utf-8")
    assert len(cur_req_txt) > 25_000 and long_req_marker in cur_req_txt

    rules_txt = (ctx_dir / "rules" / "all_rules.md").read_text(encoding="utf-8")
    assert len(rules_txt) > 25_000 and long_rule_marker in rules_txt

    kd_files = [p for p in (ctx_dir / "knowledge").glob("*.md") if p.name != "INDEX.md"]
    assert kd_files
    kd_txt = kd_files[0].read_text(encoding="utf-8")
    assert len(kd_txt) > 25_000 and long_kd_marker in kd_txt

    tc_txt = (ctx_dir / "assets" / "test_cases.md").read_text(encoding="utf-8")
    assert len(tc_txt) > 25_000 and long_case_marker in tc_txt

    # 参考脚本挂载
    ref_scripts = list((ctx_dir / "assets" / "reference_scripts").glob("*.py"))
    assert len(ref_scripts) == 1

    # verify_asset_trace：放行真实路径与真实表，拦截伪造路径/伪造表
    valid_tables = set(manifest["valid_db_tables"])
    ok_errs = verify_asset_trace(
        {
            "code_refs": ["backend:src/api/orders.py:3"],
            "api_endpoints": ["GET /api/orders"],
            "db_tables": ["ORDERS", "users"],
            "doc_refs": ["BR-0001"],
        },
        repo_paths=[repo],
        valid_db_tables=valid_tables,
        require_non_empty=True,
    )
    assert ok_errs == []

    bad_errs = verify_asset_trace(
        {
            "code_refs": ["backend:src/api/ghost_nonexistent.py:99"],
            "api_endpoints": ["invalid_no_slash"],
            "db_tables": ["t_phantom_table"],
        },
        repo_paths=[repo],
        valid_db_tables=valid_tables,
        require_non_empty=True,
    )
    assert len(bad_errs) == 3
    assert any("ghost_nonexistent.py" in e for e in bad_errs)
    assert any("t_phantom_table" in e for e in bad_errs)
    assert any("invalid_no_slash" in e for e in bad_errs)

    empty_errs = verify_asset_trace({}, repo_paths=[repo], valid_db_tables=valid_tables, require_non_empty=True)
    assert len(empty_errs) == 1
    reset_engine()


# ---------------------------------------------------------------- 6. GuardPolicy & runner.py


async def test_guard_policy_readonly_git_symlink_write_block_and_runner_task_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Task 子智能体已放开（不在 DISABLED_TOOLS 中）
    assert "Task" not in DISABLED_TOOLS
    assert "WebFetch" in DISABLED_TOOLS and "WebSearch" in DISABLED_TOOLS

    # 2) GuardPolicy 允许只读 git，拦截直接或经 .aqa-context/repos/<repo> 软链对 read_roots 的一切 Bash 写操作
    repo = tmp_path / "repo"
    work = tmp_path / "work"
    repo.mkdir()
    work.mkdir()
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    symlink_dir = work / ".aqa-context" / "repos"
    symlink_dir.mkdir(parents=True)
    (symlink_dir / "demo").symlink_to(repo)

    policy = GuardPolicy(read_roots=[repo], write_roots=[work], cwd=work)

    # 放行只读 git 命令
    for ok_cmd in (
        f"git -C {repo} log -n 5 --oneline",
        f"git -C {repo} diff HEAD~1",
        f"git -C {repo} blame app.py",
        f"git -c safe.directory=* -C {repo} status --short",
        "git -C .aqa-context/repos/demo log -n 3",
        "echo scratch > local_notes.txt",
    ):
        assert policy.evaluate("Bash", {"command": ok_cmd}) is None, f"should allow: {ok_cmd}"

    # 拦截修改类 git 与所有针对 read_roots 及软链的 Bash 写操作
    for bad_cmd in (
        f"echo hacked > {repo}/app.py",
        f"echo hacked >> {repo}/app.py",
        f"echo hacked | tee {repo}/app.py",
        f"rm {repo}/app.py",
        f"sed -i 's/hi/bye/' {repo}/app.py",
        "echo hacked > .aqa-context/repos/demo/app.py",
        "echo hacked >> .aqa-context/repos/demo/new_file.py",
        "echo hacked | tee .aqa-context/repos/demo/app.py",
        "rm -f .aqa-context/repos/demo/app.py",
        "sed -i 's/hi/bye/' .aqa-context/repos/demo/app.py",
        "cd .aqa-context/repos/demo && touch hacked.py",
        f"git -C {repo} commit -m bad",
        f"git -c safe.directory=* -C {repo} reset --hard HEAD",
    ):
        reason = policy.evaluate("Bash", {"command": bad_cmd})
        assert reason is not None, f"should block: {bad_cmd}"

    # 3) runner.py prepare_workdir_hook + context_manifest 传递
    _setup_platform_env(tmp_path / "runenv", monkeypatch, seed_demo=False)
    extra_dir = tmp_path / "extra_images"
    extra_dir.mkdir()

    class _MinimalClient:
        def __init__(self, options: Any) -> None:
            assert options.tools == ["Read", "Agent"]
            readers = options.agents
            assert list(readers) == ["aqa-evidence"]
            assert readers["aqa-evidence"].tools == ["Read"]
            assert readers["aqa-evidence"].model == "inherit"
            assert readers["aqa-evidence"].maxTurns == 8
            assert options.env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
            self.options = options

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def query(self, prompt: str) -> None:
            return None

        async def receive_response(self):
            yield AssistantMessage(
                content=[ToolUseBlock(id="a", name="Agent", input={"subagent_type": "aqa-evidence"})],
                model="GLM-5.1",
            )
            yield AssistantMessage(
                content=[ToolUseBlock(id="b", name="Read", input={"file_path": "a.md"})],
                model="GLM-5.1", parent_tool_use_id="a",
            )
            yield AssistantMessage(content=[TextBlock(text="ok")], model="GLM-5.1")
            yield ResultMessage(
                subtype="success",
                duration_ms=100,
                duration_api_ms=80,
                is_error=False,
                num_turns=1,
                session_id="s-1",
                total_cost_usd=0.0,
                usage={"input_tokens": 10, "output_tokens": 5},
                result="ok",
                stop_reason="end_turn",
            )

    monkeypatch.setattr(runner_mod, "ClaudeSDKClient", _MinimalClient)

    def _hook(work_path: Path) -> dict[str, Any]:
        (work_path / ".aqa-context").mkdir(parents=True, exist_ok=True)
        return {
            "context_dir": str(work_path / ".aqa-context"),
            "extra_read_roots": [str(extra_dir)],
            "counts": {"rules": 2},
            "total_files": 5,
            "total_bytes": 1024,
        }

    events: list[tuple[str, str, dict[str, Any]]] = []
    proj = ProjectConfig(
        id="runtest",
        code="RT",
        name="Run Test",
        repos=[RepoConfig(name="demo", path=repo)],
        environment=EnvironmentConfig(base_urls={"api": "http://127.0.0.1:9000"}),
    )
    res = await run_agent(
        AgentTask(
            workflow="case_design",
            project=proj,
            prompt="hello",
            system_append="sys",
            builtin_tools=["Read", "Task"],
            mcp_tools=[],
            skills=[],
            max_turns=5,
            prepare_workdir_hook=_hook,
            on_event=lambda k, m, d: events.append((k, m, d)),
        ),
        RuntimeSettings(task_token_secret="s" * 40),
    )
    assert res.status == "completed"
    assert res.context_manifest and res.context_manifest["total_files"] == 5
    init_ev = next(d for k, _, d in events if k == "agent_init")
    assert init_ev["context_manifest"]["counts"]["rules"] == 2
    assert init_ev["evidence_subagents"] == 2
    calls = [d for k, _, d in events if k == "tool_call"]
    assert calls[1]["agent_label"].endswith("取证 1")
    assert calls[0]["turn"] == calls[1]["turn"] == 1
    assert str(extra_dir.resolve()) in init_ev["read_roots"]
    claude_md = (Path(res.session_dir) / "work" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Task" in claude_md and ".aqa-context" in claude_md
    reset_engine()


# ---------------------------------------------------------------- 7. assertions.verify_runtime_execution


def test_assertions_verify_runtime_execution_and_dynamic_db_reconciliation() -> None:
    tp = TPModel(
        id="TP-ORD-0001",
        project="demo",
        title="订单金额与数据库一致",
        actor="pm_a",
        priority="P0",
        kinds=["api", "db"],
        steps=["GET /api/orders/101", "核对 orders.amount"],
        expectations=[
            Expectation(id="E1", check="api", text="状态码 200", key_values=["200"]),
            Expectation(id="E2", check="db", text="接口金额与 orders 表 amount 一致", key_values=["orders", "amount"]),
        ],
    )

    # 1) 动态 DB 对账脚本应通过静态 AST 检查（key_values 锚点在 SQL 与调用表达式联合核验）
    dynamic_db_script = """
from aqa.runtime import check
TEST_POINT_ID = "TP-ORD-0001"

def test_order_reconcile(api, db):
    resp = api("pm_a").get("/api/orders/101")
    check("E1", resp.status_code, "==", 200)
    db_amount = db.scalar("main", "SELECT amount FROM orders WHERE id = 101")
    check("E2", resp.json()["amount"], "==", db_amount)
"""
    analysis = analyze_script(dynamic_db_script, tp)
    assert analysis.ok, analysis.errors

    # 字面量削弱（把 200 改成 500）仍应被拒绝
    weakened_script = dynamic_db_script.replace('check("E1", resp.status_code, "==", 200)', 'check("E1", resp.status_code, "==", 500)')
    assert not analyze_script(weakened_script, tp).ok

    # 2) 运行期核验：0 执行空循环 / 未命中 if 分支假通过 -> 必须拒绝
    zero_hit_run = RunRecord(
        id="RUN-ZERO",
        project="demo",
        kind="script_trial",
        exit_code=0,
        outcomes=[
            OutcomeModel(
                nodeid="test_order_reconcile",
                test_point_id=tp.id,
                outcome="passed",
                expectation_results=[{"expectation_id": "E1", "passed": True}],  # E2 实际 0 次命中！
                cleanup_results=[],
            )
        ],
    )
    errs_zero = verify_runtime_execution(tp, zero_hit_run)
    assert errs_zero and any("E2" in e and "0" in e for e in errs_zero)

    # 3) 运行期核验：cleanup_results 存在失败 -> 必须拒绝
    bad_cleanup_run = RunRecord(
        id="RUN-CLEANUP-FAIL",
        project="demo",
        kind="script_trial",
        exit_code=0,
        outcomes=[
            OutcomeModel(
                nodeid="test_order_reconcile",
                test_point_id=tp.id,
                outcome="passed",
                expectation_results=[
                    {"expectation_id": "E1", "passed": True},
                    {"expectation_id": "E2", "passed": True},
                ],
                cleanup_results=[{"label": "删除测试订单", "ok": False, "error": "HTTP 500"}],
            )
        ],
    )
    errs_cleanup = verify_runtime_execution(tp, bad_cleanup_run)
    assert errs_cleanup and any("删除测试订单" in e for e in errs_cleanup)

    # 4) 全部预期 >=1 次 passed=True 且 cleanup 全 ok -> 通过
    good_run = RunRecord(
        id="RUN-GOOD",
        project="demo",
        kind="script_trial",
        exit_code=0,
        outcomes=[
            OutcomeModel(
                nodeid="test_order_reconcile",
                test_point_id=tp.id,
                outcome="passed",
                expectation_results=[
                    {"expectation_id": "E1", "passed": True},
                    {"expectation_id": "E2", "passed": True},
                ],
                cleanup_results=[{"label": "删除测试订单", "ok": True}],
            )
        ],
    )
    assert verify_runtime_execution(tp, good_run) == []


# ---------------------------------------------------------------- 8. ReadonlyDB + actor_session_lock + unified_context_tools


async def test_readonly_db_actor_lock_and_unified_context_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_platform_env(tmp_path / "plat", monkeypatch, seed_demo=True)

    # 准备只读 SQLite 业务库（不写入 os.environ，纯靠 dsn_overrides）
    biz_db = tmp_path / "readonly_biz.db"
    _create_sample_business_sqlite(biz_db)
    monkeypatch.delenv("AQA_DB_ISOLATED_DSN", raising=False)

    # 准备临时 Git 仓库
    repo = tmp_path / "tools-repo"
    _init_git_repo(repo)
    (repo / "service.py").write_text("def calc():\n    return 42\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: add service")

    # 准备本地假 HTTP 服务（模拟登录 + 受保护业务接口 + 视觉代理端点）
    class _ToolsFakeHTTP(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            _ = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/login":
                raw = json.dumps({"token": "tok-super-secret-bearer"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "sid=cookie-secret-xyz; HttpOnly")
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/v1/messages":
                raw = json.dumps(
                    {"content": [{"type": "text", "text": "HTTP代理视觉结论：页面表格存在越权列"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/api/orders":
                if self.headers.get("Authorization") != "Bearer tok-super-secret-bearer":
                    self.send_response(401)
                    self.end_headers()
                    return
                raw = json.dumps(
                    {"code": 200, "data": {"items": [101], "access_token": "tok-super-secret-bearer"}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "sid=cookie-secret-xyz")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _ToolsFakeHTTP)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("AQA_PROXY_URL", base_url)

    try:
        proj = ProjectConfig(
            id="finops",
            code="FINOPS",
            name="FinOps",
            repos=[RepoConfig(name="svc", path=repo)],
            environment=EnvironmentConfig(base_urls={"api": base_url}, allowed_hosts=["127.0.0.1"]),
            databases={"main": DatabaseConfig(dsn_env="AQA_DB_ISOLATED_DSN", description="业务库")},
            auth=AuthConfig(
                strategy="json_login",
                options={
                    "login_path": "/login",
                    "login_body": {"user": "{cred.user}", "pw": "{cred.pw}"},
                    "token_jsonpath": "$.token",
                },
            ),
            accounts=[
                Account(
                    alias="pm_a",
                    role="PM",
                    credentials={"user": encrypt_value("pm_a"), "pw": encrypt_value("pw-123")},
                )
            ],
        )
        dsn_overrides = {"AQA_DB_ISOLATED_DSN": f"sqlite:///{biz_db}"}

        # 1) ReadonlyDB dsn_overrides（不依赖全局环境变量）
        rdb = ReadonlyDB(proj, dsn_overrides=dsn_overrides)
        rows = rdb.query("main", "SELECT id, username FROM users ORDER BY id")
        assert len(rows) == 3 and rows[0]["username"] == "alice"

        # 2) actor_session_lock 并发互斥验证
        active_inside = 0
        max_overlap = 0
        guard_lock = threading.Lock()

        def _critical_worker(_: int) -> None:
            nonlocal active_inside, max_overlap
            with actor_session_lock("finops", "pm_a"):
                with guard_lock:
                    active_inside += 1
                    max_overlap = max(max_overlap, active_inside)
                # 验证同线程可重入
                with actor_session_lock("finops", "pm_a"):
                    time.sleep(0.04)
                with guard_lock:
                    active_inside -= 1

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_critical_worker, range(4)))
        assert max_overlap == 1

        # 3) unified_context_tools 全工具验证
        workdir = tmp_path / "tool_work"
        (workdir / ".aqa-context" / "rules").mkdir(parents=True)
        (workdir / ".aqa-context" / "rules" / "all_rules.md").write_text(
            "# BR-0001\n项目经理禁止越权查看跨部门订单单价。\n", encoding="utf-8"
        )
        img_path = workdir / "proto.png"
        Image.new("RGB", (100, 100), (120, 120, 120)).save(str(img_path))

        # 准备 on_spec_conflict 回调接入真实数据库 _record_spec_conflict
        with session_scope() as db:
            ver = db.scalar(select(VersionRow).where(VersionRow.project_id == "finops"))
            assert ver is not None
            vid = ver.id
            task_row = AgentTaskRow(project_id="finops", version_id=vid, workflow="case_design", status="running")
            db.add(task_row)
            db.flush()
            tid = task_row.id

        vision_calls: list[tuple[list[Path], str]] = []

        def _mock_vision(paths: list[Path], question: str) -> str:
            vision_calls.append((paths, question))
            return f"mock视觉分析({len(paths)}图): {question}"

        tools_with_mock_vision = {
            t.name: t.handler
            for t in unified_context_tools(
                project=proj,
                workdir=workdir,
                dsn_overrides=dsn_overrides,
                allowed_read_roots=[repo, workdir],
                on_spec_conflict=lambda args: wf_defects._record_spec_conflict(
                    task_id=tid,
                    project_id="finops",
                    workflow="case_design",
                    model="glm-5.1",
                    args=args,
                    version_id=vid,
                ),
                vision_caller=_mock_vision,
            )
        }

        # describe_db_schema（实时 SQLite 兜底 + 敏感字段脱敏）
        db_desc = await tools_with_mock_vision["describe_db_schema"]({"database": "main", "table": "users"})
        assert not db_desc.get("is_error")
        db_desc_txt = db_desc["content"][0]["text"]
        assert "CREATE TABLE users" in db_desc_txt
        assert "SuperSecretPass123" not in db_desc_txt
        assert "[REDACTED]" in db_desc_txt

        # git_inspect（log & blame）
        git_log = await tools_with_mock_vision["git_inspect"]({"repo": "svc", "action": "log", "limit": 5})
        assert not git_log.get("is_error")
        assert "feat: add service" in git_log["content"][0]["text"]
        git_blame = await tools_with_mock_vision["git_inspect"](
            {"repo": "svc", "action": "blame", "path": "service.py"}
        )
        assert not git_blame.get("is_error")
        assert "return 42" in git_blame["content"][0]["text"]

        # probe_api（自动登录 + 脱敏 Authorization/Cookie/响应 token）
        probe_res = await tools_with_mock_vision["probe_api"]({"method": "GET", "path": "/api/orders", "actor": "pm_a"})
        assert not probe_res.get("is_error")
        probe_txt = probe_res["content"][0]["text"]
        assert '"status_code": 200' in probe_txt
        assert "tok-super-secret-bearer" not in probe_txt
        assert "cookie-secret-xyz" not in probe_txt
        assert "[REDACTED]" in probe_txt

        # inspect_image（mock vision_caller）
        vis_res = await tools_with_mock_vision["inspect_image"](
            {"image_paths": ["proto.png"], "question": "检查按钮文案"}
        )
        assert not vis_res.get("is_error")
        assert "mock视觉分析(1图): 检查按钮文案" in vis_res["content"][0]["text"]
        assert len(vision_calls) == 1

        # inspect_image（真实 HTTP 假 Proxy 端点）
        tools_http_vision = {
            t.name: t.handler
            for t in unified_context_tools(
                project=proj,
                workdir=workdir,
                dsn_overrides=dsn_overrides,
                allowed_read_roots=[repo, workdir],
            )
        }
        vis_http = await tools_http_vision["inspect_image"](
            {"image_paths": ["proto.png"], "question": "检查越权列"}
        )
        assert not vis_http.get("is_error")
        assert "HTTP代理视觉结论：页面表格存在越权列" in vis_http["content"][0]["text"]

        # search_project_assets
        search_res = await tools_with_mock_vision["search_project_assets"]({"query": "跨部门订单单价"})
        assert not search_res.get("is_error")
        assert "all_rules.md" in search_res["content"][0]["text"]

        # report_spec_conflict 创建 DefectRow(source_kind="spec_conflict")
        conflict_res = await tools_with_mock_vision["report_spec_conflict"](
            {
                "title": "订单列表接口缺失角色权限校验",
                "severity": "critical",
                "conflict_type": "缺失权限校验",
                "expected_behavior": "非财务角色返回 403",
                "actual_code_behavior": "控制器未标注 @PreAuthorize 直接返回 200",
                "code_refs": ["svc:service.py:1"],
                "doc_refs": ["BR-0001"],
            }
        )
        assert not conflict_res.get("is_error")
        conflict_payload = json.loads(conflict_res["content"][0]["text"])
        assert conflict_payload["source_kind"] == "spec_conflict"
        with session_scope() as db:
            drow = db.get(DefectRow, conflict_payload["defect_id"])
            assert drow is not None
            assert drow.source_kind == "spec_conflict"
            assert drow.status == "pending_confirm"
            assert drow.repro_count == 0 and drow.repro_total == 0
    finally:
        srv.shutdown()
        reset_engine()


# ---------------------------------------------------------------- 9a. script_generation three-state gate


async def test_script_generation_three_state_idempotency_and_repro_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_platform_env(tmp_path, monkeypatch, seed_demo=False)
    monkeypatch.setenv("AQA_SCRIPT_IDEMPOTENCY_RUNS", "2")
    monkeypatch.setenv("AQA_REPRO_TIMES", "2")

    # 本地假被测服务：
    # - /items/create：无清理时第 1 次 201、第 2 次 409 撞键（模拟非幂等脏脚本）；调用 DELETE /items/reset 后恢复
    # - /admin/secret：始终返回 200 而非预期 403（模拟稳定必现产品缺陷）
    state = {"created": False, "secret_hits": 0}

    class _SutHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if self.path == "/items/create":
                if state["created"]:
                    self.send_response(409)
                    self.end_headers()
                    self.wfile.write(b'{"error":"duplicate"}')
                    return
                state["created"] = True
                self.send_response(201)
                self.end_headers()
                self.wfile.write(b'{"id":1}')
                return
            self.send_response(404)
            self.end_headers()

        def do_DELETE(self) -> None:
            if self.path == "/items/reset":
                state["created"] = False
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/admin/secret":
                state["secret_hits"] += 1
                self.send_response(200)  # Bug: 应该返回 403！
                self.end_headers()
                self.wfile.write(b'{"secret":"leaked"}')
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _SutHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"

    try:
        with session_scope() as db:
            proj = ProjectRow(
                id="gateproj",
                code="GATE",
                name="Gate Proj",
                allowed_hosts=["127.0.0.1"],
                default_auth={"strategy": "static_token", "options": {"header_name": "Authorization", "scheme": "Bearer "}},
            )
            db.add(proj)
            db.flush()
            ver = VersionRow(project_id="gateproj", name="v1.0", status="active")
            db.add(ver)
            db.flush()
            db.add(AppSurfaceRow(project_id="gateproj", code="api", name="API", kind="api", base_url=base_url))
            db.add(
                ProjectAccountRow(
                    project_id="gateproj",
                    alias="user_a",
                    role="USER",
                    credentials_encrypted={"token": encrypt_value("tok-gate")},
                )
            )
            c_pass = CaseRow(
                code="TP-GATE-0001",
                project_id="gateproj",
                version_id=ver.id,
                title="创建条目幂等验证",
                dimension="functional",
                priority="P0",
                kinds=["api"],
                actor="user_a",
                steps=["POST /items/create"],
                expectations=[{"id": "E1", "check": "api", "text": "返回 201", "key_values": ["201"]}],
                status="approved",
            )
            c_bug = CaseRow(
                code="TP-GATE-0002",
                project_id="gateproj",
                version_id=ver.id,
                title="普通用户不可访问管理秘密接口",
                dimension="security",
                priority="P0",
                kinds=["api"],
                actor="user_a",
                steps=["GET /admin/secret"],
                expectations=[{"id": "E1", "check": "api", "text": "返回 403", "key_values": ["403"]}],
                status="approved",
            )
            c_unv = CaseRow(
                code="TP-GATE-0003",
                project_id="gateproj",
                version_id=ver.id,
                title="离线环境降级用例",
                dimension="functional",
                priority="P2",
                kinds=["api"],
                actor="user_a",
                steps=["GET /offline"],
                expectations=[{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
                status="approved",
            )
            db.add_all([c_pass, c_bug, c_unv])
            db.flush()
            task_row = AgentTaskRow(
                project_id="gateproj", version_id=ver.id, workflow="script_generation", status="running"
            )
            db.add(task_row)
            db.flush()
            tid = task_row.id
            ids = (c_pass.id, c_bug.id, c_unv.id)

        non_idempotent_rejected: dict[str, Any] = {}

        async def _fake_run_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            work = Store(task.project.id).session_dir(task.task_id) / "work"
            work.mkdir(parents=True, exist_ok=True)
            manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
            tools = {t.name: t.handler for t in task.mcp_tools}
            save_fn = tools["save_verified_script"]

            if task.task_id.endswith("TP-GATE-0001"):
                # 1) 先提交非幂等脚本（无清理 -> 首跑 201，次跑 409）-> 必须被双跑门禁拒绝！
                bad_src = (
                    'from aqa.runtime import check\n'
                    'TEST_POINT_ID = "TP-GATE-0001"\n'
                    'def test_create(api):\n'
                    '    r = api("user_a").post("/items/create")\n'
                    '    check("E1", r.status_code, "==", 201)\n'
                )
                r_bad = await save_fn({"source_code": bad_src, "verdict": "passed"})
                non_idempotent_rejected.update(r_bad)
                assert r_bad.get("is_error") is True
                assert "idempotency_trial_2" in r_bad["content"][0]["text"]

                # 重置假服务端状态后，提交带 register_cleanup 的真幂等脚本 -> 连续双跑均 201 通过！
                state["created"] = False
                good_src = (
                    'from aqa.runtime import check\n'
                    'TEST_POINT_ID = "TP-GATE-0001"\n'
                    'def test_create_idempotent(aqa, api):\n'
                    '    aqa.register_cleanup(lambda: api("user_a").delete("/items/reset"), "清理条目")\n'
                    '    r = api("user_a").post("/items/create")\n'
                    '    check("E1", r.status_code, "==", 201)\n'
                )
                r_ok = await save_fn({"source_code": good_src, "verdict": "passed"})
                assert not r_ok.get("is_error"), r_ok

            elif task.task_id.endswith("TP-GATE-0002"):
                bug_src = (
                    'from aqa.runtime import check\n'
                    'TEST_POINT_ID = "TP-GATE-0002"\n'
                    'def test_secret_forbidden(api):\n'
                    '    r = api("user_a").get("/admin/secret")\n'
                    '    check("E1", r.status_code, "==", 403)\n'
                )
                assert "preflight_script" in task.prompt
                script = work / "test_secret.py"
                script.write_text(bug_src, encoding="utf-8")
                static = await tools["preflight_script"]({"file_path": script.name})
                assert json.loads(static["content"][0]["text"])["executed"] is False
                for invalid in ("def test_probe(): pass", bug_src.replace("403", "200"), "bad syntax!"):
                    blocked = await tools["run_tests"]({"source_code": invalid})
                    assert blocked["is_error"] and json.loads(blocked["content"][0]["text"])["executed"] is False
                assert state["secret_hits"] == 0
                trial = await tools["run_tests"]({"file_path": script.name})
                assert json.loads(trial["content"][0]["text"])["executed"] is True
                assert state["secret_hits"] == 1
                r_def = await save_fn(
                    {
                        "file_path": script.name,
                        "verdict": "product_defect",
                        "defect": {"title": "普通用户越权读取管理秘密", "severity": "critical"},
                    }
                )
                assert not r_def.get("is_error"), r_def

            elif task.task_id.endswith("TP-GATE-0003"):
                unv_src = (
                    'from aqa.runtime import check\n'
                    'TEST_POINT_ID = "TP-GATE-0003"\n'
                    'def test_offline(api):\n'
                    '    r = api("emp").get("/api/ping")\n'
                    '    check("E1", r.status_code, "==", 200)\n'
                )
                r_unv = await save_fn(
                    {
                        "source_code": unv_src,
                        "verdict": "unverified",
                        "verification_note": "被测服务维护中暂不可达",
                    }
                )
                assert not r_unv.get("is_error"), r_unv

            return AgentResult(
                task_id=task.task_id,
                status="completed",
                model="glm-5.1",
                num_turns=2,
                context_manifest=manifest,
            )

        monkeypatch.setattr(runner_mod, "run_agent", _fake_run_agent)
        await workflows.run_script_generation(tid, "gateproj", list(ids), "executable", None)

        assert non_idempotent_rejected.get("is_error") is True
        # product_defect 1 次首跑 + repro_times(2) 次隔离重跑 = 3 次真实命中
        assert state["secret_hits"] == 3

        with session_scope() as db:
            sc_pass = db.scalar(select(ScriptRow).where(ScriptRow.test_case_id == ids[0]))
            sc_bug = db.scalar(select(ScriptRow).where(ScriptRow.test_case_id == ids[1]))
            sc_unv = db.scalar(select(ScriptRow).where(ScriptRow.test_case_id == ids[2]))
            assert sc_pass and sc_pass.verification_status == "passed"
            assert sc_bug and sc_bug.verification_status == "product_defect"
            assert sc_unv and sc_unv.verification_status == "unverified"
            assert "维护中" in sc_unv.verification_note

            defect = db.scalar(select(DefectRow).where(DefectRow.test_case_id == ids[1]))
            assert defect is not None
            assert defect.repro_count == 3 and defect.repro_total == 3
            assert defect.title == "普通用户越权读取管理秘密"
    finally:
        srv.shutdown()
        reset_engine()


# ---------------------------------------------------------------- 9b. case_design Critic stage


async def test_case_design_critic_stage_patches_rejects_and_materializes_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_platform_env(tmp_path, monkeypatch, seed_demo=False)

    repo = tmp_path / "cd-repo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "orders.py").write_text("def submit_order():\n    pass\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    with session_scope() as db:
        proj = ProjectRow(id="cdproj", code="CD", name="Case Design Proj")
        db.add(proj)
        db.flush()
        ver = VersionRow(project_id="cdproj", name="v1.0", status="active")
        db.add(ver)
        db.flush()
        db.add(ProjectRepoRow(project_id="cdproj", name="be", repo_type="backend", local_path=str(repo)))
        db.add(ProjectAccountRow(project_id="cdproj", alias="pm_a", role="PM"))
        db.add(ProjectAccountRow(project_id="cdproj", alias="admin_a", role="ADMIN"))
        req = RequirementRow(project_id="cdproj", version_id=ver.id, code="REQ-1", title="订单审批")
        db.add(req)
        db.flush()
        task_row = AgentTaskRow(project_id="cdproj", version_id=ver.id, workflow="case_design", status="running")
        db.add(task_row)
        db.flush()
        tid, vid, rid = task_row.id, ver.id, req.id

    stage_workflows: list[str] = []
    stage1_saved: list[dict[str, str]] = []

    async def _fake_design_and_critic(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
        stage_workflows.append(task.workflow)
        work = Store(task.project.id).session_dir(task.task_id) / "work"
        work.mkdir(parents=True, exist_ok=True)
        manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
        tools = {t.name: t.handler for t in task.mcp_tools}

        if task.workflow == "case_design":
            ui_case = {
                "title": "核对页面", "dimension": "functional", "priority": "P1", "actor": "admin_a",
                "kinds": ["ui", "api"], "steps": ["提交订单"],
                "expectations": [{"id": "E1", "check": "ui", "text": "显示提交成功"}],
            }
            for invalid in ("页面视图", "api"):
                bad = {**ui_case, "expectations": [{"id": "E1", "check": invalid, "text": "显示订单"}]}
                rejected = await tools["save_test_cases"]({"test_cases": [ui_case, bad]})
                assert rejected["is_error"] and "check" in rejected["content"][0]["text"]
            res = await tools["save_test_cases"](
                {
                    "test_cases": [
                        {
                            "title": "草稿弱预期用例",
                            "dimension": "functional",
                            "priority": "P2",
                            "kinds": ["api"],
                            "surfaces": ["web"],
                            "actor": "admin_a",
                            "steps": ["POST /api/orders/approve"],
                            "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
                            "trace": {"code_refs": ["be:src/orders.py:1"]},
                        },
                        {
                            "title": "重复冗余草稿用例",
                            "dimension": "functional",
                            "priority": "P3",
                            "kinds": ["api"],
                            "actor": "admin_a",
                            "steps": ["POST /api/orders/approve"],
                            "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
                            "trace": {"code_refs": ["be:src/orders.py:1"]},
                        },
                    ]
                }
            )
            assert not res.get("is_error"), res
            stage1_saved.extend(json.loads(res["content"][0]["text"])["saved"])

        elif task.workflow == "case_review":
            # 确认 review_input.json 已物化在独立 Critic 工作区
            rev_input_path = work / ".aqa-context" / "review_input.json"
            assert rev_input_path.exists()
            rev_input = json.loads(rev_input_path.read_text(encoding="utf-8"))
            assert len(rev_input["cases"]) == 2

            c1_id = stage1_saved[0]["id"]
            c2_id = stage1_saved[1]["id"]
            sub_res = await tools["submit_review"](
                {
                    "summary": "发现顺从代码弱预期并补齐越权场景",
                    "items": [
                        {
                            "test_case_id": c1_id,
                            "verdict": "needs_revision",
                            "issues": ["角色与预期错误"],
                            "suggestion": "改用低权账号 pm_a 并校验 403",
                            "revised": {
                                "title": "低权限账号审批订单被 403 拦截",
                                "dimension": "security",
                                "priority": "P0",
                                "actor": "pm_a",
                                "surfaces": ["api"],
                                "kinds": ["api", "permission"],
                                "expectations": [
                                    {"id": "E1", "check": "api", "text": "返回 403", "key_values": ["403"]}
                                ],
                                "trace": {
                                    "code_refs": ["be:src/orders.py:1"],
                                    "api_endpoints": ["POST /api/orders/approve"],
                                },
                            },
                        },
                        {
                            "test_case_id": c2_id,
                            "verdict": "reject",
                            "issues": ["与首条用例重复"],
                        },
                    ],
                    "missing_scenarios": [
                        {
                            "title": "负金额订单提交被参数校验拦截",
                            "module": "订单审批",
                            "dimension": "unit",
                            "priority": "P0",
                            "kinds": ["api"],
                            "surfaces": ["api"],
                            "actor": "pm_a",
                            "setup_steps": ["准备合法草稿参数"],
                            "steps": ["POST /api/orders/submit amount=-100"],
                            "teardown_steps": ["无需清理"],
                            "expectations": [
                                {"id": "E1", "check": "api", "text": "返回 400 参数错误", "key_values": ["400"]}
                            ],
                            "trace": {"code_refs": ["be:src/orders.py:1"]},
                        }
                    ],
                }
            )
            assert not sub_res.get("is_error"), sub_res

        return AgentResult(
            task_id=task.task_id,
            status="completed",
            model="glm-5.1",
            num_turns=2,
            context_manifest=manifest,
        )

    monkeypatch.setattr(runner_mod, "run_agent", _fake_design_and_critic)
    await workflows.run_case_design(tid, "cdproj", vid, rid, ["functional", "security"], 5, None)

    assert stage_workflows == ["case_design", "case_review"]

    with session_scope() as db:
        c1 = db.get(CaseRow, stage1_saved[0]["id"])
        c2 = db.get(CaseRow, stage1_saved[1]["id"])
        assert c1 is not None and c2 is not None
        assert c1.title == "低权限账号审批订单被 403 拦截"
        assert c1.actor == "pm_a"
        assert c1.dimension == "security" and c1.priority == "P0"
        assert c1.surfaces == ["api"] and c1.kinds == ["api", "permission"]
        assert c1.expectations[0]["key_values"] == ["403"]
        assert c2.status == "rejected"

        all_cases = db.scalars(select(CaseRow).where(CaseRow.project_id == "cdproj")).all()
        assert len(all_cases) == 3
        supplemented = next(c for c in all_cases if c.id not in {c1.id, c2.id})
        assert supplemented.title == "负金额订单提交被参数校验拦截"
        assert supplemented.status == "in_review"
        assert supplemented.priority == "P0"

        reviews = db.scalars(select(ReviewRow).where(ReviewRow.project_id == "cdproj")).all()
        assert len(reviews) == 1

        task_done = db.get(AgentTaskRow, tid)
        assert task_done and task_done.status == "completed"
        assert len(task_done.result["agent_telemetry"]["sub_agents"]) == 2
        assert task_done.result["agent_telemetry"]["context_manifest"] is not None
    reset_engine()


# ---------------------------------------------------------------- 9c. APIs, select-by-diff, BrowserExplorerSession & DockerSandboxDriver


def test_apis_select_by_diff_models_vision_context_and_explorations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_platform_env(tmp_path, monkeypatch, seed_demo=True)

    # 给 finops 配置真实临时 Git 仓 + SQLite 业务库，测试 context-status & context-refresh
    repo = tmp_path / "finops-be"
    _init_git_repo(repo)
    (repo / "src" / "services").mkdir(parents=True)
    (repo / "src" / "services" / "billing_engine.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api/billing')\n@router.get('/summary')\ndef summary():\n    return {}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: billing summary")

    biz_db = tmp_path / "finops_biz.db"
    _create_sample_business_sqlite(biz_db)

    with session_scope() as db:
        db.add(ProjectRepoRow(project_id="finops", name="billing-be", repo_type="backend", local_path=str(repo)))
        db.add(
            ProjectDatabaseRow(
                project_id="finops",
                name="billing_db",
                db_type="mysql",
                dsn_env="AQA_DB_BILLING_TEST",
                dsn_encrypted=encrypt_value(f"sqlite:///{biz_db}"),
            )
        )

    from aqa.api.app import create_app

    client = TestClient(create_app())
    tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()[
        "access_token"
    ]
    headers = {"Authorization": f"Bearer {tok}"}

    proj = client.get("/api/v1/projects/finops", headers=headers).json()
    vid = proj["versions"][0]["id"]

    # 1) select-by-diff 精确命中 TestCaseRow.trace 的文件与库表链接
    tc_trace = client.post(
        f"/api/v1/projects/finops/versions/{vid}/test-cases",
        headers=headers,
        json={
            "title": "结算引擎账单核对",
            "module": "财务核算",
            "dimension": "integration",
            "priority": "P2",
            "kinds": ["api"],
            "actor": "pm_lin",
            "steps": ["GET /api/billing/summary"],
            "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
            "trace": {
                "code_refs": ["billing-be:src/services/billing_engine.py:4"],
                "db_tables": ["t_settlement_ledger"],
            },
        },
    ).json()
    tc_other = client.post(
        f"/api/v1/projects/finops/versions/{vid}/test-cases",
        headers=headers,
        json={
            "title": "毫不相干的公告展示",
            "module": "系统公告",
            "dimension": "functional",
            "priority": "P2",
            "kinds": ["api"],
            "actor": "pm_lin",
            "steps": ["GET /api/notices"],
            "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
            "trace": {"code_refs": ["billing-be:src/services/notices.py:1"]},
        },
    ).json()
    for cid in (tc_trace["id"], tc_other["id"]):
        r_tog = client.patch(
            f"/api/v1/projects/finops/versions/{vid}/test-cases/{cid}/regression",
            headers=headers,
            json={"in_regression": True, "regression_kind": "api"},
        )
        assert r_tog.status_code == 200

    diff_file = client.post(
        f"/api/v1/projects/finops/versions/{vid}/regression/select-by-diff",
        headers=headers,
        json={"changed_files": ["src/services/billing_engine.py"], "include_p0": False},
    )
    assert diff_file.status_code == 200
    body_f = diff_file.json()
    assert tc_trace["id"] in body_f["matched_case_ids"]
    assert tc_other["id"] not in body_f["matched_case_ids"]
    hit_item = next(it for it in body_f["items"] if it["case_id"] == tc_trace["id"])
    assert any("trace" in r for r in hit_item["reasons"])

    diff_table = client.post(
        f"/api/v1/projects/finops/versions/{vid}/regression/select-by-diff",
        headers=headers,
        json={"changed_files": ["migrations/004_t_settlement_ledger.sql"], "include_p0": False},
    )
    assert diff_table.status_code == 200
    assert tc_trace["id"] in diff_table.json()["matched_case_ids"]
    assert tc_other["id"] not in diff_table.json()["matched_case_ids"]

    # 2) GET /context-status & POST /context-refresh
    st0 = client.get("/api/v1/projects/finops/context-status", headers=headers)
    assert st0.status_code == 200, st0.text
    st0_json = st0.json()
    assert any(r["name"] == "billing-be" and r["is_git_repo"] is True for r in st0_json["repos"])

    ref_resp = client.post(
        "/api/v1/projects/finops/context-refresh",
        headers=headers,
        json={"refresh_code_map": True},
    )
    assert ref_resp.status_code == 200, ref_resp.text
    ref_json = ref_resp.json()
    assert ref_json["code_map"]["backend_apis_count"] >= 1
    db_entry = next(d for d in ref_json["databases"] if d["name"] == "billing_db")
    assert db_entry["cached"] is True
    assert db_entry["tables_count"] == 3
    assert db_entry["dirty_rows_total"] >= 3

    # 3) PUT /api/v1/models 支持持久化 supports_vision
    put_m = client.put(
        "/api/v1/models",
        headers=headers,
        json={
            "models": {
                "glm-5.1": {
                    "provider": "local-openai",
                    "protocol": "openai_chat",
                    "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                    "upstream_model": "GLM-5.1",
                    "enable_thinking": True,
                    "supports_vision": True,
                }
            },
            "routes": {"default": "glm-5.1"},
        },
    )
    assert put_m.status_code == 200, put_m.text
    assert put_m.json()["models"]["glm-5.1"]["supports_vision"] is True

    get_m = client.get("/api/v1/models", headers=headers)
    assert get_m.status_code == 200
    assert get_m.json()["models"]["glm-5.1"]["supports_vision"] is True

    # 4) explorations 接口放开 max_steps=150（上限 200，超过 200 返回 422）
    exp_ok = client.post(
        f"/api/v1/projects/finops/versions/{vid}/explorations",
        headers=headers,
        json={
            "title": "深度灰盒探索 150 步",
            "charter": "系统性巡检所有财务菜单与接口业务错误码",
            "persona": "security_auditor",
            "surface_code": "web",
            "max_steps": 150,
        },
    )
    assert exp_ok.status_code == 200, exp_ok.text
    assert pending_tasks() == {exp_ok.json()["task_id"]}

    exp_over = client.post(
        f"/api/v1/projects/finops/versions/{vid}/explorations",
        headers=headers,
        json={
            "title": "超限探索",
            "charter": "超过 500 步上限应返回 422",
            "persona": "security_auditor",
            "max_steps": 501,
        },
    )
    assert exp_over.status_code == 422

    reset_engine()


def test_browser_explorer_http_200_business_error_and_docker_git_safe_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) BrowserExplorerSession 捕获 HTTP 200 业务错误码 {"code": 500, "msg": "biz_err"}
    class _BizErrWebHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/api/biz-fail":
                body = json.dumps({"code": 500, "msg": "biz_err"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            html = (
                "<!doctype html><html><head><title>业务错误测试</title></head><body>"
                "<h1>订单页</h1>"
                "<button id='btn' onclick=\"fetch('/api/biz-fail')\">触发业务错误</button>"
                "</body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    srv = HTTPServer(("127.0.0.1", 0), _BizErrWebHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    proj = ProjectConfig(
        id="bizdemo",
        code="BIZ",
        name="Biz Demo",
        repos=[],
        environment=EnvironmentConfig(base_urls={"web": base}),
        auth=AuthConfig(strategy="static_token"),
    )
    shot_dir = tmp_path / "exp_shots"
    sess = BrowserExplorerSession(proj, "web", shot_dir, max_steps=10)
    try:
        sess.start(actor=None, start_path="/")
        snap = sess.click("触发业务错误")
        assert snap["business_errors"], "应捕获 HTTP 200 业务异常"
        biz = snap["business_errors"][0]
        assert biz["status"] == 200
        assert biz["code"] == 500
        assert "biz_err" in biz["message"]
        # 校验 StepEvent 与 http.jsonl 也完整落盘
        assert sess.steps[-1].business_errors
        http_jsonl = (shot_dir / "http.jsonl").read_text(encoding="utf-8")
        assert "biz_err" in http_jsonl
    finally:
        sess.close()
        srv.shutdown()

    # 2) DockerSandboxDriver 注入 GIT_CONFIG_* safe.directory=*
    repo = tmp_path / "dock-repo"
    monkeypatch.setenv("AQA_SANDBOX_REPOS", json.dumps({"finops": [str(repo)]}))
    repo.mkdir()
    ws = tmp_path / "dock-ws"
    ws.mkdir()
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(ws))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{ws / 'aqa.db'}")

    drv = DockerSandboxDriver(SandboxConfig(mode="docker", image="aqa-sandbox:test"))
    _, cmd = drv.build_command(
        TaskLaunchSpec(
            task_id="task-git-safe-1",
            project_id="finops",
            workflow="case_design",
            repo_paths=[repo],
        )
    )
    assert "GIT_CONFIG_COUNT=1" in cmd
    assert "GIT_CONFIG_KEY_0=safe.directory" in cmd
    assert "GIT_CONFIG_VALUE_0=*" in cmd
    assert f"{repo}:{repo}:ro" in cmd

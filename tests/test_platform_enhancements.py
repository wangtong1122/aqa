"""补充功能闭环测试：Word 导出、附件重新解析、代码改动圈选回归、回归移入移出、避坑转规则/清单、测试规范编辑、成员管理与 Webhook。"""

from __future__ import annotations

import io
from pathlib import Path

import docx
import pytest
from fastapi.testclient import TestClient

from aqa.coordination.events import recent
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.sandbox_driver import reset_sandbox_driver
from tests.helpers import seed_demo_projects


def test_platform_enhancements_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'enh.db'}")
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    monkeypatch.setenv("AQA_WEBHOOK_TOKEN", "wh-secret-2026")
    # 准备临时 skills 目录供在线编辑测试
    (tmp_path / "skills" / "test-design").mkdir(parents=True)
    (tmp_path / "skills" / "test-design" / "SKILL.md").write_text("# 初始测试用例生成规范\n- 功能测试\n", encoding="utf-8")

    reset_sandbox_driver()
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)

    from aqa.api.app import create_app

    client = TestClient(create_app())
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    proj = client.get("/api/v1/projects/finops", headers=headers).json()
    vid = proj["versions"][0]["id"]

    # 1. 需求附件上传 + 重新解析
    imp = client.post(
        f"/api/v1/projects/finops/versions/{vid}/requirements/import",
        headers=headers,
        data={"title": "审批单导出需求", "file_role": "prd"},
        files=[("files", ("spec.md", b"# Approval Export\n- Export CSV\n", "text/markdown"))],
    )
    assert imp.status_code == 200, imp.text
    req = imp.json()
    file_id = req["files"][0]["id"]
    reparse = client.post(
        f"/api/v1/projects/finops/versions/{vid}/requirements/{req['id']}/files/{file_id}/reparse",
        headers=headers,
    )
    assert reparse.status_code == 200 and reparse.json()["parse_status"] == "parsed"

    # 2. 手动移入/移出回归 + 按代码改动圈选回归范围
    cases = client.get(f"/api/v1/projects/finops/versions/{vid}/test-cases", headers=headers).json()
    assert len(cases) >= 1
    first_case = cases[0]
    toggled_in = client.patch(
        f"/api/v1/projects/finops/versions/{vid}/test-cases/{first_case['id']}/regression",
        headers=headers,
        json={"in_regression": True, "regression_kind": "api"},
    )
    assert toggled_in.status_code == 200 and toggled_in.json()["in_regression"] is True

    diff_sel = client.post(
        f"/api/v1/projects/finops/versions/{vid}/regression/select-by-diff",
        headers=headers,
        json={"changed_files": ["src/api/person_rate.py"], "include_p0": True},
    )
    assert diff_sel.status_code == 200
    assert diff_sel.json()["total_regression"] >= 1
    assert len(diff_sel.json()["matched_case_ids"]) >= 1

    # 3. 历史避坑记录一键转为业务规则 & 加入评审检查清单
    pat = client.post(
        "/api/v1/projects/finops/evolution/patterns",
        headers=headers,
        json={
            "title": "列表接口未过滤部门权限",
            "defect_type": "越权放行",
            "severity": "critical",
            "symptom": "普通角色可查看全公司数据",
            "root_cause_pattern": "缺少数据范围拦截",
            "prevention_rule": "所有列表接口必须用低权限账号验证跨部门隔离",
        },
    ).json()
    p_rule = client.post(
        f"/api/v1/projects/finops/evolution/patterns/{pat['id']}/promote",
        headers=headers,
        json={"target": "rule"},
    )
    assert p_rule.status_code == 200 and p_rule.json()["code"].startswith("BR-")

    p_ck = client.post(
        f"/api/v1/projects/finops/evolution/patterns/{pat['id']}/promote",
        headers=headers,
        json={"target": "checklist"},
    )
    assert p_ck.status_code == 200 and "item" in p_ck.json()

    # 4. 版本测试报告导出真实可打开的 Word (.docx)
    rep = client.post(
        f"/api/v1/projects/finops/versions/{vid}/reports/generate",
        headers=headers,
        json={"title": "v1.0 测试报告"},
    ).json()
    docx_resp = client.get(
        f"/api/v1/projects/finops/versions/{vid}/reports/{rep['id']}/export?format=docx",
        headers=headers,
    )
    assert docx_resp.status_code == 200
    assert "wordprocessingml" in docx_resp.headers["content-type"]
    parsed_doc = docx.Document(io.BytesIO(docx_resp.content))
    full_text = "\n".join(p.text for p in parsed_doc.paragraphs)
    assert "版本测试报告" in full_text and len(parsed_doc.tables) >= 1

    # 5. AI 测试规范（Skills）在线读取与编辑
    sk_list = client.get("/api/v1/skills", headers=headers).json()
    assert any(s["id"] == "test-design" for s in sk_list)
    sk_upd = client.put(
        "/api/v1/skills/test-design",
        headers=headers,
        json={"content": "# 团队自定义测试设计规范\n- 覆盖功能、交互、单元、安全、集成五大维度\n"},
    )
    assert sk_upd.status_code == 200 and sk_upd.json()["saved"] is True
    assert "团队自定义测试设计规范" in (tmp_path / "skills" / "test-design" / "SKILL.md").read_text(encoding="utf-8")

    # 6. 团队账号列表、新增与更新权限
    created_user = client.post(
        "/api/v1/auth/users",
        headers=headers,
        json={"username": "qa_chen", "display_name": "陈工", "password": "Password@123", "role": "qa", "project_ids": ["finops"]},
    )
    assert created_user.status_code == 200
    uid = created_user.json()["id"]
    patched_user = client.patch(
        f"/api/v1/auth/users/{uid}",
        headers=headers,
        json={"role": "viewer", "is_active": False, "project_ids": ["finops", "worknumber"]},
    )
    assert patched_user.status_code == 200
    assert patched_user.json()["role"] == "viewer" and patched_user.json()["is_active"] is False
    assert set(patched_user.json()["project_ids"]) == {"finops", "worknumber"}

    # 7. CI Webhook 鉴权校验
    bad_wh = client.post("/api/v1/webhooks/trigger", json={"project_id": "finops"}, headers={"X-AQA-Webhook-Token": "wrong"})
    assert bad_wh.status_code == 401


def test_seed_only_creates_accounts_without_demo_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'clean.db'}")
    reset_engine()

    from aqa.db.seed import ensure_defaults

    init_db()
    with session_scope() as db:
        ensure_defaults(db)

    from aqa.api.app import create_app

    with TestClient(create_app()) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        projs = client.get("/api/v1/projects", headers=headers).json()
        assert projs == []
        users = client.get("/api/v1/auth/users", headers=headers).json()
        assert {u["username"] for u in users} == {"admin", "qa_wang"}


def test_multi_repos_and_structured_multi_databases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证单项目配置多个代码库 + 多个数据库（地址/端口/库名/用户名/加密密码）的 CRUD、DSN 安全组装与运行期汇聚。"""
    from aqa.db.session import session_scope
    from aqa.secrets import generate_master_key
    from aqa.workflows import db_to_project_config

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'multi.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    reset_engine()
    init_db()

    repo_a = tmp_path / "repo-order"
    repo_b = tmp_path / "repo-web"
    repo_a.mkdir()
    repo_b.mkdir()

    from aqa.api.app import create_app

    with TestClient(create_app()) as client:
        tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        r = client.post("/api/v1/projects", headers=headers, json={"id": "mall", "code": "MALL", "name": "多仓多库电商项目"})
        assert r.status_code == 200, r.text

        # 1. 创建 2 个独立代码库并编辑其中一个
        r1 = client.post(
            "/api/v1/projects/mall/repos",
            headers=headers,
            json={"name": "order-service", "repo_type": "backend", "local_path": str(repo_a), "branch": "develop", "docs_dir": "doc"},
        )
        r2 = client.post(
            "/api/v1/projects/mall/repos",
            headers=headers,
            json={"name": "mall-web", "repo_type": "frontend", "local_path": str(repo_b), "git_url": "https://git.local/mall/web.git"},
        )
        assert r1.status_code == 200 and r2.status_code == 200
        upd_r1 = client.put(
            f"/api/v1/projects/mall/repos/{r1.json()['id']}",
            headers=headers,
            json={"name": "order-service-v2", "repo_type": "backend", "local_path": str(repo_a), "branch": "main", "docs_dir": "docs"},
        )
        assert upd_r1.status_code == 200 and upd_r1.json()["name"] == "order-service-v2"

        # 2. 创建 2 个结构化 MySQL 数据库（含特殊字符密码），验证不泄露明文且编辑留空密码保留原密文；非法 db_type 被拒绝
        bad_db = client.post(
            "/api/v1/projects/mall/databases",
            headers=headers,
            json={
                "name": "bad_pg",
                "db_type": "postgres",
                "host": "10.20.1.51",
                "port": 5432,
                "database": "mall_audit",
            },
        )
        assert bad_db.status_code == 422

        db1 = client.post(
            "/api/v1/projects/mall/databases",
            headers=headers,
            json={
                "name": "order_db",
                "db_type": "mysql",
                "host": "10.20.1.50",
                "port": 3306,
                "database": "mall_order",
                "username": "ro_order",
                "password": "P@ss#123/abc",
                "description": "订单只读库",
            },
        )
        db2 = client.post(
            "/api/v1/projects/mall/databases",
            headers=headers,
            json={
                "name": "audit_db",
                "db_type": "mysql",
                "host": "10.20.1.51",
                "port": 3308,
                "database": "mall_audit",
                "username": "ro_audit",
                "password": "AuditSecret!9",
                "description": "审计库",
            },
        )
        assert db1.status_code == 200 and db2.status_code == 200
        assert db1.json()["has_password"] is True
        assert "password" not in db1.json()
        assert db1.json()["host"] == "10.20.1.50"

        # 编辑 db1 留空密码，验证密码仍保留且端口更新生效
        db1_upd = client.put(
            f"/api/v1/projects/mall/databases/{db1.json()['id']}",
            headers=headers,
            json={
                "name": "order_db",
                "db_type": "mysql",
                "host": "10.20.1.50",
                "port": 3307,
                "database": "mall_order",
                "username": "ro_order",
                "password": "",
                "description": "订单只读库（新端口）",
            },
        )
        assert db1_upd.status_code == 200
        assert db1_upd.json()["port"] == 3307 and db1_upd.json()["has_password"] is True

        detail = client.get("/api/v1/projects/mall", headers=headers).json()
        assert detail["repo_count"] == 2 and len(detail["repos"]) == 2
        assert detail["database_count"] == 2 and len(detail["databases"]) == 2

        # 3. 验证运行期 db_to_project_config 正确汇聚 2 个代码库并安全 URL 编码组装 2 条 DSN
        with session_scope() as db:
            cfg, extra_env = db_to_project_config(db, "mall")
        assert {rp.name for rp in cfg.repos} == {"order-service-v2", "mall-web"}
        assert set(cfg.databases.keys()) == {"order_db", "audit_db"}
        mysql_dsn = extra_env[cfg.databases["order_db"].dsn_env]
        audit_dsn = extra_env[cfg.databases["audit_db"].dsn_env]
        assert mysql_dsn == "mysql+pymysql://ro_order:P%40ss%23123%2Fabc@10.20.1.50:3307/mall_order?charset=utf8mb4"
        assert audit_dsn == "mysql+pymysql://ro_audit:AuditSecret%219@10.20.1.51:3308/mall_audit?charset=utf8mb4"

        # 4. 删除其中一个仓库与一个数据库
        assert client.delete(f"/api/v1/projects/mall/repos/{r2.json()['id']}", headers=headers).status_code == 200
        assert client.delete(f"/api/v1/projects/mall/databases/{db2.json()['id']}", headers=headers).status_code == 200
        detail2 = client.get("/api/v1/projects/mall", headers=headers).json()
        assert len(detail2["repos"]) == 1 and len(detail2["databases"]) == 1


def test_model_api_key_encryption_masking_and_preservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证模型独立密钥加密、脱敏、保留和清除，苍穹不接收模型密钥。"""
    import yaml

    from aqa.secrets import generate_master_key

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "models.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "local-openai": {"type": "openai", "api_key_env": "LOCAL_OPENAI_API_KEY"},
                    "local-anthropic": {"type": "anthropic", "api_key_env": "LOCAL_ANTHROPIC_API_KEY"},
                },
                "models": {
                    "m-base": {
                        "provider": "local-openai",
                        "protocol": "openai_chat",
                        "upstream_url": "https://api.example.com/v1/chat/completions",
                        "upstream_model": "gpt-4o-mini",
                    }
                },
                "routes": {"default": "m-base"},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'models_key.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    reset_engine()
    init_db()

    from aqa.api.app import create_app

    with TestClient(create_app()) as client:
        tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        # 旧配置入口已移除，不允许请求静默成功。
        for field, value in [("provider_keys", {"cangqiong": "old"}), ("clear_provider_keys", ["cangqiong"])]:
            rejected = client.put("/api/v1/models", headers=headers, json={"routes": {}, field: value})
            assert rejected.status_code == 422

        # 1. 空平台配置也能新建苍穹模型，模型密钥不能覆盖固定鉴权。
        upd = client.put(
            "/api/v1/models",
            headers=headers,
            json={
                "routes": {"default": "my-deepseek"},
                "models": {
                    "cq": {
                        "provider": "cangqiong",
                        "upstream_url": "https://cq.example.com/v1/chat/completions",
                        "upstream_model": "q",
                        "api_key": "cq-app-live-8899",
                        "api_key_env": "OLD_CQ_KEY",
                    },
                    "m-base": {
                        "provider": "local-openai",
                        "protocol": "openai_chat",
                        "upstream_url": "https://api.example.com/v1/chat/completions",
                        "upstream_model": "gpt-4o-mini",
                    },
                    "my-deepseek": {
                        "provider": "local-openai",
                        "protocol": "openai_chat",
                        "upstream_url": "https://api.deepseek.com/v1/chat/completions",
                        "upstream_model": "deepseek-chat",
                        "api_key": "sk-test-deepseek-9876",
                    },
                },
            },
        )
        assert upd.status_code == 200, upd.text

        # 数据库保存密文，原始导入文件不变，工作流立即读到新路由。
        from aqa.config import load_models
        from aqa.db.tables import ModelConfigRow

        with session_scope() as db:
            stored = db.get(ModelConfigRow, "global").config_json
        assert "sk-test-deepseek-9876" not in stored
        assert "cq-app-live-8899" not in stored
        assert "my-deepseek" not in (cfg_dir / "models.yaml").read_text()
        (cfg_dir / "models.yaml").unlink()
        cfg = load_models()
        assert cfg.model_for("case_design") == "my-deepseek"
        assert cfg.models["my-deepseek"]["api_key"].startswith("enc:v1:")
        assert cfg.providers["cangqiong"] == {"type": "cangqiong"}
        assert cfg.models["cq"]["protocol"] == "openai_chat"
        assert "api_key" not in cfg.models["cq"] and "api_key_env" not in cfg.models["cq"]

        # 校验 GET 接口脱敏返回，无明文也无原始密文
        got = client.get("/api/v1/models", headers=headers).json()
        ds = got["models"]["my-deepseek"]
        assert ds["has_api_key"] is True
        assert ds["api_key_masked"] == "sk-t****9876"
        assert "api_key" not in ds
        assert got["providers"]["cangqiong"] == {"type": "cangqiong"}
        assert not any("key" in field for field in got["models"]["cq"])

        bad = client.put(
            "/api/v1/models", headers=headers,
            json={"routes": {}, "models": {"invalid": {"upstream_url": "invalid", "upstream_model": "m"}}},
        )
        assert bad.status_code == 422
        assert load_models().model_for("case_design") == "my-deepseek"

        # 2. 编辑模型时不重填 api_key，验证原密文保留
        upd2 = client.put(
            "/api/v1/models",
            headers=headers,
            json={
                "routes": {"default": "my-deepseek"},
                "models": {
                    "my-deepseek": {
                        "provider": "local-openai",
                        "protocol": "openai_chat",
                        "upstream_url": "https://api.deepseek.com/v1/chat/completions",
                        "upstream_model": "deepseek-reasoner",
                        "enable_thinking": True,
                    }
                },
            },
        )
        assert upd2.status_code == 200
        assert upd2.json()["models"]["my-deepseek"]["has_api_key"] is True
        assert upd2.json()["models"]["my-deepseek"]["api_key_masked"] == "sk-t****9876"

        # 3. 清除模型密钥后不再回退到旧环境变量
        upd3 = client.put(
            "/api/v1/models",
            headers=headers,
            json={
                "routes": {"default": "my-deepseek"},
                "models": {
                    "my-deepseek": {
                        "provider": "local-openai",
                        "protocol": "openai_chat",
                        "upstream_url": "https://api.deepseek.com/v1/chat/completions",
                        "upstream_model": "deepseek-reasoner",
                        "clear_api_key": True,
                    }
                },
            },
        )
        assert upd3.status_code == 200
        assert upd3.json()["models"]["my-deepseek"]["has_api_key"] is False
        assert not upd3.json()["models"]["my-deepseek"]["api_key_env"]
        assert not (cfg_dir / "models.yaml").exists()

    reset_engine()
    with TestClient(create_app()):
        cfg = load_models()
        assert list(cfg.models) == ["my-deepseek"]
        assert "api_key" not in cfg.models["my-deepseek"]
        assert "app_id" not in cfg.providers["cangqiong"]


def test_w0_scan_multiple_repos_no_sqlite_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证在 SQLite 下扫描多个代码库并写入进度事件不会发生 database is locked 嵌套事务自锁。"""
    import asyncio

    from aqa.db.session import init_db, session_scope
    from aqa.db.tables import AgentTaskRow, KnowledgeDocRow, ProjectRepoRow, ProjectRow
    from aqa.workflows import run_rule_extraction

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'rule_extract_lock.db'}")
    monkeypatch.delenv("AQA_TASK_TOKEN_SECRET", raising=False)
    reset_engine()
    init_db()

    r1 = tmp_path / "backend"
    r2 = tmp_path / "frontend"
    (r1 / "src").mkdir(parents=True)
    (r2 / "src").mkdir(parents=True)
    (r1 / "src" / "main.py").write_text("print('backend')\n", encoding="utf-8")
    (r2 / "src" / "App.vue").write_text("<template>ok</template>\n", encoding="utf-8")

    with session_scope() as db:
        db.add(ProjectRow(id="locktest", code="LOCK", name="并发防锁测试"))
        db.flush()
        db.add(ProjectRepoRow(project_id="locktest", name="后端", repo_type="backend", local_path=str(r1)))
        db.add(ProjectRepoRow(project_id="locktest", name="前端", repo_type="frontend", local_path=str(r2)))
        task = AgentTaskRow(project_id="locktest", workflow="rule_extraction", status="running", created_by="admin")
        db.add(task)
        db.flush()
        tid = task.id

    asyncio.run(run_rule_extraction(tid, "locktest", [], True, None))

    with session_scope() as db:
        t = db.get(AgentTaskRow, tid)
        assert t is not None
        assert t.status == "completed", f"任务异常: {t.error}"
        docs = db.query(KnowledgeDocRow).filter(KnowledgeDocRow.project_id == "locktest").all()
        assert len(docs) == 2
        assert any("已扫描代码库 后端" in (e.get("message") or "") for e in recent(db, t.id))
        assert any("已扫描代码库 前端" in (e.get("message") or "") for e in recent(db, t.id))


def test_generate_and_review_without_requirement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证不关联需求文档时，AI 生成用例（支持文字描述测试目的或全留空）与 AI 辅助评审接口均可正常受理。"""
    from aqa.db.session import session_scope
    from aqa.db.tables import AgentTaskRow, TestReviewRow
    from aqa.secrets import generate_master_key

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'noreq.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    reset_engine()
    init_db()

    from aqa.api.app import create_app

    with TestClient(create_app()) as client:
        tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        p = client.post("/api/v1/projects", headers=headers, json={"id": "noreq", "code": "NOREQ", "name": "无需求测试项目"}).json()
        baseline_vid = p["latest_version"]["id"]
        # 基线版本为只读聚合视图，直接触发用例生成应返回 400
        g_base = client.post(
            f"/api/v1/projects/noreq/versions/{baseline_vid}/test-cases/generate",
            headers=headers,
            json={"dimensions": ["functional"]},
        )
        assert g_base.status_code == 400
        # 新建子版本后可正常触发无需求生成与评审
        sub = client.post("/api/v1/projects/noreq/versions", headers=headers, json={"name": "v1.0.0"}).json()
        vid = sub["id"]

        # 1. 无需求 + 自定义文字描述
        g1 = client.post(
            f"/api/v1/projects/noreq/versions/{vid}/test-cases/generate",
            headers=headers,
            json={"custom_prompt": "重点测试登录越权与批量导入边界", "dimensions": ["functional", "security"], "target": 8},
        )
        assert g1.status_code == 200, g1.text
        tid1 = g1.json()["task_id"]

        # 2. 无需求 + 描述留空（完全由 AI 自主分析）
        g2 = client.post(
            f"/api/v1/projects/noreq/versions/{vid}/test-cases/generate",
            headers=headers,
            json={"dimensions": ["functional"], "target": 5},
        )
        assert g2.status_code == 200, g2.text

        # 3. 无需求触发 AI 辅助评审
        rv = client.post(
            f"/api/v1/projects/noreq/versions/{vid}/test-cases/review",
            headers=headers,
            json={"auto_fix": True},
        )
        assert rv.status_code == 200, rv.text

        with session_scope() as db:
            t1 = db.get(AgentTaskRow, tid1)
            assert t1 is not None
            assert t1.payload["requirement_id"] is None
            assert t1.payload["custom_prompt"] == "重点测试登录越权与批量导入边界"
            # 直接写入 requirement_id=None 的评审记录验证表结构可空
            rev = TestReviewRow(
                project_id="noreq", version_id=vid, requirement_id=None, model="qwen4-max", summary="综合评审通过", items=[], missing_scenarios=[]
            )
            db.add(rev)
            db.flush()
            assert rev.requirement_id is None


def test_per_feature_model_routes_and_fallbacks() -> None:
    """验证全部 9 个 AI 功能环节均可独立配置模型，未配置时按平滑兜底链回退。"""
    from aqa.config import ModelsConfig

    cfg = ModelsConfig(
        models={"m_def": {}, "m_design": {}, "m_triage": {}, "m_exp": {}, "m_login": {}},
        routes={"default": "m_def", "case_design": "m_design", "failure_triage": "m_triage", "exploration": "m_exp"},
    )
    # 独立配置生效
    assert cfg.model_for("exploration") == "m_exp"
    # 单次任务覆盖优先
    assert cfg.model_for("exploration", "m_login") == "m_login"
    # 未单独配置时平滑回退到关联上级再回退 default
    assert cfg.model_for("rule_extraction") == "m_design"
    assert cfg.model_for("case_review") == "m_design"
    assert cfg.model_for("ai_login") == "m_triage"
    assert cfg.model_for("script_generation") == "m_def"

    # 未配置的旧式或未知键名不会被映射，统一回退到 default
    unknown_cfg = ModelsConfig(
        models={"m_def": {}, "m_design": {}},
        routes={"default": "m_def", "case_design": "m_design"},
    )
    assert unknown_cfg.model_for("unknown_workflow") == "m_def"







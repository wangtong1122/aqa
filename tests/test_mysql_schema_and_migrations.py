"""MySQL 8.0 离线 DDL/Alembic 迁移、引擎缓存、UTCDateTime、pwdlib、公共工具与安全回归测试。"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from pydantic import ValidationError
from sqlalchemy import text

from aqa.api.routers.projects import DatabaseIn
from aqa.common import (
    clip_str,
    extract_business_error,
    is_host_allowed,
    md_table,
    redact_secrets,
    rewrite_loopback_url,
    safe_upload_filename,
)
from aqa.config import DatabaseConfig
from aqa.db.auth_hash import hash_password, verify_and_update_password, verify_password
from aqa.db.seed import ensure_defaults
from aqa.db.session import get_engine, init_db, normalize_database_url, reset_engine, session_scope
from aqa.db.tables import AgentTaskRow, ProjectRow, ReportTemplateRow, VersionRow
from aqa.guard.sql import check_readonly_sql
from aqa.reports import render_report_docx, render_version_report
from aqa.runtime.db import ReadonlyDB


def test_alembic_mysql_offline_ddl_generation() -> None:
    """验证 Alembic 面向 MySQL 8.0 离线生成的 DDL 完整合规。"""
    repo_root = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "AQA_DATABASE_URL": "mysql+pymysql://aqa:pass@127.0.0.1:3309/aqa_platform?charset=utf8mb4",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    from aqa.db.session import Base
    sql = proc.stdout
    assert sql.count("CREATE TABLE ") == len(Base.metadata.tables) + 1
    assert "ENGINE=InnoDB" in sql
    assert "CHARSET=utf8mb4" in sql
    assert "utf8mb4_unicode_ci" in sql
    assert "DATETIME(6)" in sql
    assert "LONGTEXT" in sql
    assert "MEDIUMTEXT" in sql
    assert "`database`" in sql  # 保留字必须反引号转义
    assert "DROP NOT NULL" not in sql
    assert "is_baseline" in sql
    assert "baseline_regression" in sql
    # 按迁移顺序读取建表、加列和改列语句，以最后一次定义的注释为准。
    comments = {}
    for statement in re.finditer(r"(?:CREATE|ALTER) TABLE `?(\w+)`?([^;]+);", sql):
        table, body = statement.groups()
        for line in body.splitlines():
            match = re.match(r"\s*(?:(?:ADD|MODIFY) COLUMN )?`?(\w+)`? .*? COMMENT '((?:''|[^'])*)'", line)
            if match:
                comments[table, match[1]] = match[2].replace("''", "'")
    for table in Base.metadata.tables.values():
        for column in table.columns:
            assert column.comment and column.comment.strip(), str(column)
            assert comments.get((table.name, column.name)) == column.comment, str(column)
    assert comments["alembic_version", "version_num"]
    assert "MODIFY COLUMN `id` int NOT NULL AUTO_INCREMENT COMMENT" in sql
    assert "MODIFY COLUMN `environment` varchar(64) NOT NULL DEFAULT 'default' COMMENT" in sql
    # 确认不存在易触发 64KB 截断的裸 TEXT 列
    for line in sql.splitlines():
        upper = line.strip().upper()
        if " TEXT" in upper and "MEDIUMTEXT" not in upper and "LONGTEXT" not in upper and "TINYTEXT" not in upper:
            raise AssertionError(f"检测到裸 TEXT 列定义: {line}")


def test_normalize_database_url_mysql_only() -> None:
    """验证数据库 URL 归一化：自动补齐 pymysql 与 utf8mb4，允许测试 SQLite，拒绝 PostgreSQL。"""
    assert normalize_database_url("mysql://u:p@127.0.0.1:3306/app") == (
        "mysql+pymysql://u:p@127.0.0.1:3306/app?charset=utf8mb4"
    )
    assert normalize_database_url("mysql+pymysql://u:p@127.0.0.1:3309/app?charset=utf8mb4") == (
        "mysql+pymysql://u:p@127.0.0.1:3309/app?charset=utf8mb4"
    )
    assert normalize_database_url("sqlite:////tmp/unit_test.db") == "sqlite:////tmp/unit_test.db"
    with pytest.raises(ValueError, match="MySQL"):
        normalize_database_url("postgresql+psycopg://u:p@127.0.0.1:5432/app")
    with pytest.raises(ValueError, match="MySQL"):
        normalize_database_url("postgresql://u:p@127.0.0.1:5432/app")


def test_get_engine_reuses_same_url_with_password_and_switches_cleanly() -> None:
    """回归：含密码的 MySQL URL 不应因 SQLAlchemy str(url) 脱敏为 *** 而反复新建连接池。"""
    reset_engine()
    try:
        url1 = "mysql+pymysql://aqa:MySecret123@127.0.0.1:3309/aqa_platform?charset=utf8mb4"
        url2 = "mysql+pymysql://aqa:OtherSecret456@127.0.0.1:3309/aqa_platform?charset=utf8mb4"
        e1 = get_engine(url1)
        e1_again = get_engine(url1)
        assert e1 is e1_again

        e2 = get_engine(url2)
        assert e2 is not e1
    finally:
        reset_engine()


def test_init_db_stamps_alembic_and_roundtrips_utc_datetime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 init_db 通过 Alembic 建表并记录最新迁移版本，且 UTCDateTime 往返保持 UTC 时区。"""
    db_url = f"sqlite:///{tmp_path / 'utc_roundtrip.db'}"
    monkeypatch.setenv("AQA_DATABASE_URL", db_url)
    reset_engine()
    try:
        eng = init_db(db_url)
        with eng.connect() as conn:
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert rev == "0015"

        shanghai = timezone(timedelta(hours=8))
        local_dt = datetime(2026, 6, 1, 12, 30, 45, 123456, tzinfo=shanghai)
        with session_scope() as db:
            db.add(ProjectRow(id="tzproj", code="TZ", name="时区测试", created_at=local_dt))

        with session_scope() as db:
            row = db.get(ProjectRow, "tzproj")
            assert row is not None
            assert row.created_at.tzinfo == UTC
            assert row.created_at == datetime(2026, 6, 1, 4, 30, 45, 123456, tzinfo=UTC)
    finally:
        reset_engine()


def test_pwdlib_argon2_and_legacy_pbkdf2_upgrade() -> None:
    """验证新密码采用 Argon2id，历史 pbkdf2_sha256 哈希可校验并透明升级。"""
    hashed = hash_password("StrongPass!2026")
    assert hashed.startswith("$argon2")
    assert verify_password("StrongPass!2026", hashed) is True
    assert verify_password("wrong", hashed) is False
    ok, updated = verify_and_update_password("StrongPass!2026", hashed)
    assert ok is True and updated is None

    # 构造旧格式 pbkdf2_sha256$<iterations>$<salt_b64>$<dk_b64>
    salt = os.urandom(16)
    iters = 120_000
    dk = hashlib.pbkdf2_hmac("sha256", b"LegacyPass#1", salt, iters)
    legacy = f"pbkdf2_sha256${iters}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"
    assert verify_password("LegacyPass#1", legacy) is True
    assert verify_password("nope", legacy) is False
    ok2, upgraded = verify_and_update_password("LegacyPass#1", legacy)
    assert ok2 is True and upgraded is not None and upgraded.startswith("$argon2")
    assert verify_password("LegacyPass#1", upgraded) is True


def test_common_helpers_edge_cases() -> None:
    """验证 aqa.common 公共工具的关键边界行为。"""
    # 密码中包含 @localhost 时只替换主机名
    rewritten = rewrite_loopback_url(
        "mysql+pymysql://user:p%40localhost@127.0.0.1:3309/app?charset=utf8mb4",
        "host.docker.internal",
    )
    assert "p%40localhost@host.docker.internal:3309" in rewritten

    assert is_host_allowed("http://127.0.0.1:8080/api", ["127.0.0.1"]) is True
    assert is_host_allowed("http://evil.example.com/api", ["127.0.0.1"]) is False

    redacted = redact_secrets({"code": 200, "token": "abc", "nested": {"password": "pw", "name": "ok"}})
    assert redacted["code"] == 200
    assert redacted["token"] == "[REDACTED]"
    assert redacted["nested"]["password"] == "[REDACTED]"
    assert redacted["nested"]["name"] == "ok"

    assert extract_business_error({"code": 0, "data": []}) is None
    assert extract_business_error({"code": "200", "success": True}) is None
    err = extract_business_error({"code": 40301, "msg": "无权限"})
    assert err == {"code": 40301, "message": "无权限"}

    assert safe_upload_filename("../../etc/passwd") == "passwd"
    assert safe_upload_filename("..\\..\\secret\\a.docx") == "a.docx"
    assert clip_str("abcdef", 4) == "abcd"
    assert clip_str(None, 4) == ""

    tbl = md_table(["A", "B"], [["x|y", "1\n2"]])
    assert "| A | B |" in tbl
    assert "| x\\|y | 1 2 |" in tbl


def test_check_readonly_sql_mysql_placeholders_and_string_literals() -> None:
    """验证只读 SQL 守卫支持 PyMySQL %s 占位符且不误杀字符串字面量内的分号。"""
    safe1 = check_readonly_sql("SELECT id, name FROM users WHERE code = %s AND note != 'a; DROP TABLE x'", dialect="mysql")
    assert "%s" in safe1
    assert "LIMIT" in safe1.upper()

    safe2 = check_readonly_sql("SELECT id FROM users WHERE status = %(st)s", dialect="mysql", max_rows=50)
    assert "%(st)s" in safe2
    assert "LIMIT 50" in safe2.upper()


def test_report_jinja_sandbox_and_docx_rendering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 Jinja2 沙箱阻断模板注入，且 markdown-it-py 可正常渲染含表格的 DOCX 报告。"""
    db_url = f"sqlite:///{tmp_path / 'report.db'}"
    monkeypatch.setenv("AQA_DATABASE_URL", db_url)
    reset_engine()
    try:
        init_db(db_url)
        with session_scope() as db:
            db.add(ProjectRow(id="rproj", code="RP", name="报告项目"))
            ver = VersionRow(project_id="rproj", name="v1.0.0", status="active")
            db.add(ver)
            tpl = ReportTemplateRow(
                project_id="rproj",
                name="恶意模板",
                template_md="leak={{ ''.__class__.__mro__ }}",
            )
            db.add(tpl)
            db.flush()
            with pytest.raises(Exception):  # noqa: B017
                render_version_report(db, "rproj", ver.id, tpl.id)
    finally:
        reset_engine()

    docx_path = tmp_path / "out.docx"
    md = "# 测试报告\n\n## 汇总\n\n- 项一\n- 项二\n\n| 用例 | 结果 |\n| --- | --- |\n| TC-1 | PASS |\n"
    data = render_report_docx(md, title="测试报告")
    docx_path.write_bytes(data)
    doc = Document(str(docx_path))
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "测试报告" in full_text
    assert "项一" in full_text
    assert len(doc.tables) == 1
    assert doc.tables[0].cell(1, 0).text.strip() == "TC-1"


def test_readonly_db_and_database_schema_reject_postgres() -> None:
    """验证 ReadonlyDB 与 DatabaseIn 均拒绝 PostgreSQL 类型/DSN。"""
    with pytest.raises(ValidationError):
        DatabaseIn(name="pg", db_type="postgres", host="127.0.0.1", port=5432, database="app")

    proj = SimpleNamespace(databases={"pg": DatabaseConfig(dsn_env="TEST_PG_DSN")})
    rdb = ReadonlyDB(proj, dsn_overrides={"TEST_PG_DSN": "postgresql://u:p@127.0.0.1:5432/app"})
    with pytest.raises(ValueError, match="MySQL"):
        rdb.query("pg", "SELECT 1")


def test_sse_stream_task_events_returns_event_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 SSE 任务事件流返回 text/event-stream 并由 EventSourceResponse 输出已结束任务状态。"""
    from fastapi.testclient import TestClient

    from aqa.api.app import create_app

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'sse.db'}")
    reset_engine()
    try:
        init_db()
        with session_scope() as db:
            ensure_defaults(db)
            db.add(ProjectRow(id="ssep", code="SSE", name="SSE项目"))
            db.flush()
            task = AgentTaskRow(project_id="ssep", workflow="case_design", status="completed", created_by="admin")
            db.add(task)
            db.flush()
            task_id = task.id

        with TestClient(create_app()) as client:
            tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()[
                "access_token"
            ]
            resp = client.get(f"/api/v1/events/tasks/{task_id}", headers={"Authorization": f"Bearer {tok}"})
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert '"status": "completed"' in resp.text
    finally:
        reset_engine()


def test_startup_worker_and_session_do_not_auto_run_init_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 API 启动、worker-exec 与懒加载 session 均不会自动调用 init_db 执行建表迁移。"""
    from fastapi.testclient import TestClient

    from aqa import cli as cli_mod
    from aqa.api.app import create_app
    from aqa.db import session as db_session
    from aqa.sandbox_driver import dispatcher

    db_url = f"sqlite:///{tmp_path / 'uninit.db'}"
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_DATABASE_URL", db_url)
    reset_engine()

    def _forbid_init_db(*_args, **_kwargs):
        raise AssertionError("init_db 不得在程序启动或懒加载会话时自动执行")

    monkeypatch.setattr(db_session, "init_db", _forbid_init_db)
    assert not hasattr(cli_mod, "init_db")

    try:
        # 1. session_scope 仅初始化引擎，不建表
        with session_scope() as db:
            tables = db.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars().all()
            assert tables == []

        # 2. 空库不阻断进程启动，由就绪探针报告缺表。
        reset_engine()
        with TestClient(create_app()) as client:
            assert client.get("/api/v1/health").status_code == 200
            assert client.get("/api/v1/ready").status_code == 503

        # 3. worker-exec 启动不自动建表
        reset_engine()
        ran: list[str] = []

        async def _fake_exec(task_id: str) -> None:
            ran.append(task_id)

        monkeypatch.setattr(dispatcher, "execute_task_in_process", _fake_exec)
        cli_mod.cmd_worker_exec(task_id="task-noop")
        assert ran == ["task-noop"]
    finally:
        reset_engine()

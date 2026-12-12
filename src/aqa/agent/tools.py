"""平台能力即工具：通过 SDK 进程内 MCP Server 暴露给 Agent（工具名前缀 mcp__aqa__）。

工具在 Agent 进程之外的平台进程里执行，因此可以安全地持有凭证主密钥、只读库 DSN；
Agent 只能拿到经过脱敏和校验的结果。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from claude_agent_sdk import tool
from pydantic import ValidationError

from aqa.config import ProjectConfig, RuntimeSettings, load_models
from aqa.execution import format_run_for_agent, run_pytest
from aqa.guard.assertions import analyze_script, compare_for_heal
from aqa.guard.hooks import PROTECTED_PATH_PATTERNS
from aqa.guard.sql import UnsafeSqlError
from aqa.models import (
    DefectCandidate,
    DefectStatus,
    RequirementQuestion,
    RunRecord,
    ScriptManifest,
    TestPoint,
    TestPointStatus,
    TriageCategory,
    TriageRecord,
)
from aqa.runtime.auth import AuthManager, check_managed_account_mutation
from aqa.runtime.context import redact
from aqa.runtime.db import ReadonlyDB
from aqa.runtime.trace_dissector import dissect_trace_zip
from aqa.runtime.ui_perception import (
    ENHANCED_SNAPSHOT_JS,
    attach_passive_observers,
    capture_aria_excerpt,
    collect_dom_anomalies,
    render_som_overlay,
)
from aqa.secrets import sign_task_token
from aqa.security.diff_replay import run_cross_actor_replay
from aqa.store import Store, new_id

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_SEARCHABLE_EXTS = {".md", ".markdown", ".json", ".txt", ".yaml", ".yml", ".patch", ".py", ".sql"}
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_.$]+$")
_BODY_SECRET_KEY_RE = re.compile(
    r"(authorization|cookie|set-cookie|password|passwd|pwd|secret|token|api[-_]?key|access[-_]?key|private[-_]?key|credential|salt|session)",
    re.IGNORECASE,
)
_SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
    }
)

_PROBE_UI_JS = ENHANCED_SNAPSHOT_JS


@dataclass
class ToolContext:
    project: ProjectConfig
    store: Store
    workdir: Path
    task_id: str
    workflow: str
    model: str
    label: str = ""
    # 运行期状态
    saved_test_points: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    run_history: dict[str, list[RunRecord]] = field(default_factory=dict)
    submitted: dict[str, int] = field(default_factory=dict)
    healed: dict[str, int] = field(default_factory=dict)
    defects: list[str] = field(default_factory=list)
    triage: dict[str, str] = field(default_factory=dict)
    current_run_id: str | None = None
    allowed_tp_ids: set[str] | None = None

    @property
    def created_by(self) -> dict[str, str]:
        return {"task_id": self.task_id, "workflow": self.workflow, "model": self.model, "label": self.label}


def _text(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["is_error"] = True
    return out


def _resolve_in_workdir(ctx: ToolContext, raw: str) -> Path:
    p = Path(raw)
    if not p.is_absolute():
        p = ctx.workdir / p
    p = p.resolve()
    p.relative_to(ctx.workdir.resolve())  # 越界会抛 ValueError
    return p


def _tp_id_in_source(source: str) -> str | None:
    m = re.search(r"^TEST_POINT_ID\s*=\s*[\"']([^\"']+)[\"']", source, re.MULTILINE)
    return m.group(1) if m else None


def _make_readonly_db(project: ProjectConfig, dsn_overrides: dict[str, str] | None = None) -> ReadonlyDB:
    if dsn_overrides is not None:
        try:
            return ReadonlyDB(project, dsn_overrides=dsn_overrides)  # type: ignore[call-arg]
        except TypeError:
            pass
    return ReadonlyDB(project)


@contextlib.contextmanager
def _acquire_actor_lock(project_id: str, actor: str | None):
    try:
        from aqa.runtime.db import actor_session_lock  # type: ignore[attr-defined]
    except ImportError:
        actor_session_lock = None
    if actor_session_lock is not None:
        with actor_session_lock(project_id, actor):
            yield
    else:
        yield


def _host_allowed(project: ProjectConfig, url: str) -> bool:
    if url.startswith(("data:", "blob:", "about:")):
        return True
    host = urlparse(url).hostname or ""
    allowed = project.environment.allowed_hosts
    return host in allowed or any(host.endswith("." + h) for h in allowed)


def _redact_body(value: Any, secret_literals: list[str] | None = None, depth: int = 0) -> Any:
    """脱敏响应体中的凭证字段与明文令牌，同时保留正常业务字段（如 code: 200）。"""
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if _BODY_SECRET_KEY_RE.search(str(k)) else _redact_body(v, secret_literals, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_body(v, secret_literals, depth + 1) for v in value[:200]]
    if isinstance(value, str):
        text = value
        for s in secret_literals or ():
            if s and len(s) >= 6 and s in text:
                text = text.replace(s, "[REDACTED]")
        if len(text) > 6000:
            return text[:6000] + f"…(+{len(text) - 6000} chars)"
        return text
    return value


def _detect_biz_error(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    if data.get("success") is False:
        msg = data.get("msg") or data.get("message") or data.get("error") or "success=false"
        return f"success=false: {str(msg)[:200]}"
    err_code = data.get("errCode") if "errCode" in data else data.get("err_code")
    if err_code not in (None, 0, "0", "", False):
        msg = data.get("errMsg") or data.get("msg") or data.get("message") or ""
        return f"errCode={err_code} {str(msg)[:200]}".strip()
    if "code" in data:
        code = data.get("code")
        if code not in (0, 200, "0", "200", "OK", "ok", "SUCCESS", "success", True, None):
            msg = data.get("msg") or data.get("message") or data.get("error") or ""
            return f"code={code} {str(msg)[:200]}".strip()
    return None


def _is_under_any(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


def _find_chromium_exe() -> str | None:
    from aqa.exploration import _find_chromium_executable

    return _find_chromium_executable()


# ---------------------------------------------------------------- 统一全员上下文工具集


def unified_context_tools(
    *,
    project: ProjectConfig,
    workdir: Path,
    dsn_overrides: dict[str, str] | None = None,
    allowed_read_roots: list[Path] | None = None,
    on_spec_conflict: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    vision_caller: Callable[[list[Path], str], str] | None = None,
) -> list[Any]:
    """全员统一标配 MCP 工具集（挂载至全部 6 条核心工作流）。"""
    db = _make_readonly_db(project, dsn_overrides=dsn_overrides)
    auth_mgr = AuthManager(project)

    def _effective_read_roots() -> list[Path]:
        roots: list[Path] = [workdir]
        roots.extend(r.path for r in project.repos if r.path)
        if allowed_read_roots:
            roots.extend(allowed_read_roots)
        manifest_path = workdir / ".aqa-context" / "MANIFEST.json"
        if manifest_path.exists():
            with contextlib.suppress(Exception):
                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                for p in m.get("extra_read_roots") or []:
                    if p:
                        roots.append(Path(p))
        return roots

    @tool("list_accounts", "列出本项目可用的测试账号（别名、角色、端、说明、非敏感属性）。凭证由平台托管，不会返回。", {})
    async def list_accounts(args: dict[str, Any]) -> dict[str, Any]:
        return _text([a.public_view() for a in project.accounts])

    @tool("list_databases", "列出可查询的只读数据库及说明。", {})
    async def list_databases(args: dict[str, Any]) -> dict[str, Any]:
        return _text(db.describe())

    @tool(
        "describe_db_schema",
        "查看指定只读数据库的表结构总览、单表 DDL/枚举分布/脱敏样例、字典小表、account_data_map 或 dirty_data_report。优先读取 .aqa-context/db/ 快照，未命中时实时只读查库。",
        {
            "type": "object",
            "properties": {
                "database": {"type": "string", "description": "数据库别名（留空时若仅配 1 个库则自动选中，否则列出全部库）"},
                "table": {"type": "string", "description": "可选表名；也可填 summary / account_data_map / dirty_data_report"},
            },
        },
    )
    async def describe_db_schema(args: dict[str, Any]) -> dict[str, Any]:
        db_name = str(args.get("database") or "").strip()
        table = str(args.get("table") or "").strip()
        if not db_name:
            if len(project.databases) == 1:
                db_name = next(iter(project.databases))
            else:
                db_root = workdir / ".aqa-context" / "db"
                cached = sorted(p.name for p in db_root.iterdir() if p.is_dir()) if db_root.exists() else []
                return _text({"databases": db.describe(), "cached_context_dbs": cached})

        # 1. 优先读 .aqa-context/db/<db_name>/ 预采集深层画像
        ctx_db_dir = workdir / ".aqa-context" / "db" / db_name
        if ctx_db_dir.exists() and ctx_db_dir.is_dir():
            if not table or table.lower() in ("summary", "summary.md", "readme", "readme.md"):
                parts: list[str] = []
                for fname in ("README.md", "SUMMARY.md"):
                    fp = ctx_db_dir / fname
                    if fp.exists():
                        parts.append(fp.read_text(encoding="utf-8"))
                if parts:
                    return _text("\n\n".join(parts)[:30000])
            if table.lower() in ("account_data_map", "account_data_map.md"):
                fp = ctx_db_dir / "account_data_map.md"
                if fp.exists():
                    return _text(fp.read_text(encoding="utf-8")[:30000])
            if table.lower() in ("dirty_data_report", "dirty_data_report.md"):
                fp = ctx_db_dir / "dirty_data_report.md"
                if fp.exists():
                    return _text(fp.read_text(encoding="utf-8")[:30000])
            if table:
                target_lower = table.removesuffix(".md").lower()
                for sub in ("tables", "dictionaries"):
                    sub_dir = ctx_db_dir / sub
                    if not sub_dir.exists():
                        continue
                    direct = sub_dir / f"{table.removesuffix('.md')}.md"
                    if direct.exists():
                        return _text(direct.read_text(encoding="utf-8")[:30000])
                    for cand in sub_dir.glob("*.md"):
                        if cand.stem.lower() == target_lower:
                            return _text(cand.read_text(encoding="utf-8")[:30000])

        # 2. 实时只读查询兜底
        if db_name not in project.databases:
            return _text(f"未登记的数据库 {db_name!r}，可用: {sorted(project.databases)}", is_error=True)

        def _live_describe() -> dict[str, Any]:
            cfg = project.databases[db_name]
            dsn = (dsn_overrides or {}).get(cfg.dsn_env) or os.environ.get(cfg.dsn_env, "")
            scheme = urlparse(dsn).scheme.lower()
            if not table:
                if scheme.startswith("sqlite"):
                    rows = db.query(db_name, "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') ORDER BY name")
                elif scheme.startswith("postgres"):
                    rows = db.query(
                        db_name,
                        "SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name",
                    )
                else:
                    rows = db.query(db_name, "SHOW TABLES")
                return {"database": db_name, "source": "live", "tables": rows[:200]}

            if not _SAFE_IDENT_RE.match(table):
                raise ValueError(f"非法表名：{table!r}")
            if scheme.startswith("sqlite"):
                ddl = db.query(db_name, f"SELECT sql FROM sqlite_master WHERE name = '{table}'")
                sample = db.query(db_name, f"SELECT * FROM {table} LIMIT 5")
                return {"database": db_name, "table": table, "source": "live", "ddl": ddl, "sample": _redact_body(sample)}
            if scheme.startswith("postgres"):
                cols = db.query(
                    db_name,
                    f"SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = '{table}' ORDER BY ordinal_position",
                )
                sample = db.query(db_name, f"SELECT * FROM {table} LIMIT 5")
                return {"database": db_name, "table": table, "source": "live", "columns": cols, "sample": _redact_body(sample)}
            cols = db.query(db_name, f"DESCRIBE {table}")
            sample = db.query(db_name, f"SELECT * FROM {table} LIMIT 5")
            return {"database": db_name, "table": table, "source": "live", "columns": cols, "sample": _redact_body(sample)}

        try:
            info = await asyncio.to_thread(_live_describe)
            return _text(info)
        except Exception as exc:  # noqa: BLE001
            return _text(f"读取库表结构失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

    @tool(
        "query_readonly_db",
        "在只读数据库上执行单条 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN（自动追加 LIMIT），用于核对真实数据与状态分布。",
        {"type": "object", "properties": {"database": {"type": "string"}, "sql": {"type": "string"}}, "required": ["database", "sql"]},
    )
    async def query_readonly_db(args: dict[str, Any]) -> dict[str, Any]:
        try:
            rows = await asyncio.to_thread(db.query, args["database"], args["sql"])
        except UnsafeSqlError as exc:
            return _text(f"SQL 被只读守卫拒绝：{exc}", is_error=True)
        except Exception as exc:  # noqa: BLE001
            return _text(f"查询失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)
        return _text({"rows": _redact_body(rows[:100]), "row_count": len(rows), "truncated": len(rows) > 100})

    @tool(
        "git_inspect",
        "在项目本地代码仓中执行受控只读 Git 查询（status / log / diff / show / blame），绝不改动仓库。",
        {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "代码仓名（留空默认第一个）"},
                "action": {"type": "string", "enum": ["status", "log", "diff", "show", "blame"]},
                "ref": {"type": "string", "description": "可选 commit / 分支 / 范围（如 HEAD~5..HEAD）"},
                "path": {"type": "string", "description": "可选仓内相对路径（blame 时必填）"},
                "limit": {"type": "integer", "description": "log 条数上限（默认 20，最大 100）"},
            },
            "required": ["action"],
        },
    )
    async def git_inspect(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        if action not in ("status", "log", "diff", "show", "blame"):
            return _text(f"仅支持只读 Git 动作 status/log/diff/show/blame，收到 {action!r}", is_error=True)
        repo_name = str(args.get("repo") or "").strip()
        repo_cfg = None
        if repo_name:
            repo_cfg = next((r for r in project.repos if r.name == repo_name), None)
        elif project.repos:
            repo_cfg = project.repos[0]
        if repo_cfg is None:
            return _text(f"找不到代码仓 {repo_name!r}，可用: {[r.name for r in project.repos]}", is_error=True)

        repo_root = repo_cfg.path.resolve()
        if not repo_root.exists():
            return _text(f"代码仓路径不存在：{repo_root}", is_error=True)

        ref = str(args.get("ref") or "").strip()
        if ref.startswith("-"):
            return _text(f"ref 不允许以 '-' 开头：{ref!r}", is_error=True)

        rel_path = str(args.get("path") or "").strip()
        if rel_path:
            norm_rel = rel_path.replace("\\", "/")
            if any(p.search(norm_rel) for p in PROTECTED_PATH_PATTERNS):
                return _text(f"安全策略禁止检查受保护路径：{rel_path}", is_error=True)
            resolved_target = (repo_root / norm_rel).resolve()
            if not _is_under_any(resolved_target, [repo_root]):
                return _text(f"路径越界，必须位于代码仓 {repo_cfg.name} 内：{rel_path}", is_error=True)

        limit = max(1, min(int(args.get("limit") or 20), 100))
        cmd = ["git", "-c", "safe.directory=*", "-C", str(repo_root)]
        if action == "status":
            cmd += ["status", "--short", "--branch"]
        elif action == "log":
            cmd += ["log", f"-n{limit}", "--stat", "--date=iso-strict", "--pretty=format:%h %ad %an %s"]
            if ref:
                cmd.append(ref)
            if rel_path:
                cmd += ["--", rel_path]
        elif action == "diff":
            cmd += ["diff", "--no-color"]
            if ref:
                cmd.append(ref)
            if rel_path:
                cmd += ["--", rel_path]
        elif action == "show":
            cmd += ["show", "--stat", "--no-color", ref or "HEAD"]
            if rel_path:
                cmd += ["--", rel_path]
        elif action == "blame":
            if not rel_path:
                return _text("git_inspect(action='blame') 必须提供仓内 path 参数", is_error=True)
            cmd += ["blame", "-w", "--date=short"]
            if ref:
                cmd.append(ref)
            cmd += ["--", rel_path]

        def _run_git() -> subprocess.CompletedProcess[str]:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)

        try:
            proc = await asyncio.to_thread(_run_git)
        except subprocess.TimeoutExpired:
            return _text("Git 只读查询超时（15s）", is_error=True)
        except Exception as exc:  # noqa: BLE001
            return _text(f"Git 查询失败：{type(exc).__name__}: {exc}", is_error=True)

        out = (proc.stdout or "")
        if len(out) > 24000:
            out = out[:24000] + f"\n…(已截断，原始长度 {len(proc.stdout)} 字符)"
        payload = {
            "repo": repo_cfg.name,
            "action": action,
            "exit_code": proc.returncode,
            "output": out,
            "stderr": (proc.stderr or "")[:2000],
        }
        return _text(payload, is_error=(proc.returncode != 0))

    @tool(
        "probe_api",
        "向项目白名单内的被测环境发送受控 HTTP 接口探测请求；内部自动完成托管账号登录鉴权并对请求头、Cookie、令牌严格脱敏。",
        {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]},
                "path": {"type": "string", "description": "接口路径（如 /api/orders）或白名单内完整 URL"},
                "base": {"type": "string", "description": "环境地址键（base_urls 键名，默认 api 或第一个）"},
                "actor": {"type": "string", "description": "测试账号别名（留空表示匿名请求）"},
                "params": {"type": "object"},
                "json_body": {"type": "object"},
                "headers": {"type": "object"},
            },
            "required": ["path"],
        },
    )
    async def probe_api(args: dict[str, Any]) -> dict[str, Any]:
        method = str(args.get("method") or "GET").upper()
        raw_path = str(args.get("path") or args.get("url") or "").strip()
        if not raw_path:
            return _text("probe_api 需要提供 path 参数", is_error=True)
        base_key = str(args.get("base") or "").strip()
        base_urls = project.environment.base_urls
        if raw_path.startswith(("http://", "https://")):
            target_url = raw_path
        else:
            if base_key and base_key in base_urls:
                base_url = base_urls[base_key]
            elif "api" in base_urls:
                base_url = base_urls["api"]
            elif base_urls:
                base_url = next(iter(base_urls.values()))
            else:
                return _text("项目未配置任何 environment.base_urls", is_error=True)
            clean_base = base_url.split("#", 1)[0]
            target_url = urljoin(clean_base.rstrip("/") + "/", raw_path.lstrip("/"))

        if not _host_allowed(project, target_url):
            host = urlparse(target_url).hostname or target_url
            return _text(f"出口白名单拒绝访问主机 {host}（允许：{project.environment.allowed_hosts}）", is_error=True)

        actor = str(args.get("actor") or "").strip() or None
        if actor:
            try:
                project.account(actor)
            except KeyError as exc:
                return _text(str(exc), is_error=True)

        params = args.get("params") if isinstance(args.get("params"), dict) else None
        json_body = args.get("json_body") if args.get("json_body") is not None else args.get("body")
        extra_headers = args.get("headers") if isinstance(args.get("headers"), dict) else {}

        check_url = str(httpx.URL(target_url).copy_merge_params(params)) if params else target_url
        guard_reason = check_managed_account_mutation(project, actor, method, check_url, json_body)
        if guard_reason:
            return _text(guard_reason, is_error=True)

        def _do_probe() -> dict[str, Any]:
            with _acquire_actor_lock(project.id, actor):
                req_headers = dict(project.environment.default_headers)
                cookies: dict[str, str] = {}
                secret_literals: list[str] = []
                if actor:
                    sess = auth_mgr.api_session(actor)
                    req_headers.update(sess.headers)
                    cookies.update(sess.cookies)
                    for val in [*sess.headers.values(), *sess.cookies.values()]:
                        sval = str(val or "")
                        if len(sval) >= 6:
                            secret_literals.append(sval)
                            if sval.lower().startswith("bearer "):
                                secret_literals.append(sval[7:].strip())
                for hk, hv in extra_headers.items():
                    req_headers[str(hk)] = str(hv)

                t0 = time.monotonic()
                with httpx.Client(
                    timeout=project.environment.timeout_s,
                    follow_redirects=False,
                    verify=False,  # 测试环境常使用自签名证书
                ) as client:
                    resp = client.request(
                        method,
                        target_url,
                        params=params,
                        json=json_body if isinstance(json_body, (dict, list)) else None,
                        content=json_body if isinstance(json_body, (str, bytes)) else None,
                        headers=req_headers,
                        cookies=cookies,
                    )
                elapsed_ms = round((time.monotonic() - t0) * 1000)
                body: Any
                try:
                    body = _redact_body(resp.json(), secret_literals)
                except Exception:  # noqa: BLE001
                    body = _redact_body(resp.text, secret_literals)
                biz_err = _detect_biz_error(body)
                return {
                    "method": method,
                    "url": str(resp.url),
                    "actor": actor,
                    "status_code": resp.status_code,
                    "elapsed_ms": elapsed_ms,
                    "business_error": biz_err,
                    "request_headers": redact(dict(resp.request.headers)),
                    "response_headers": redact(dict(resp.headers)),
                    "response_body": body,
                }

        try:
            res = await asyncio.to_thread(_do_probe)
            return _text(res)
        except Exception as exc:  # noqa: BLE001
            return _text(f"接口探测失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

    @tool(
        "probe_ui_page",
        "以无头 Playwright 只读渲染白名单内目标页面（可选托管账号登录），返回弹窗优先的分层可交互元素（含 Shadow DOM / 同源 iframe / 坐标与 locator_hint）、无障碍语义树 aria_snapshot、隐性 DOM 异常 ui_anomalies、表单/Toast 提示、控制台与异常接口报错，并落盘干净截图与 Set-of-Mark 编号框图（som_screenshot_path）供 inspect_image 查看。",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "页面路径（如 /orders）或白名单内完整 URL，默认 /"},
                "surface": {"type": "string", "description": "端标识（对应 base_urls，默认 web 或第一个）"},
                "actor": {"type": "string", "description": "可选测试账号别名（留空未登录）"},
                "wait_ms": {"type": "integer", "description": "页面稳定后额外等待毫秒数（0~5000，默认 400）"},
                "full_page": {"type": "boolean", "description": "是否全页截图，默认 false"},
            },
        },
    )
    async def probe_ui_page(args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("path") or "/").strip() or "/"
        surface = str(args.get("surface") or "").strip()
        base_urls = project.environment.base_urls
        if not surface:
            surface = "web" if "web" in base_urls else next(iter(base_urls), "web")
        base_url = base_urls.get(surface) or next(iter(base_urls.values()), "")
        if raw_path.startswith(("http://", "https://")):
            target_url = raw_path
        elif base_url:
            clean_base = base_url.split("#", 1)[0]
            target_url = urljoin(clean_base.rstrip("/") + "/", raw_path.lstrip("/"))
        else:
            return _text("项目未配置 environment.base_urls，无法打开页面", is_error=True)

        if not _host_allowed(project, target_url):
            host = urlparse(target_url).hostname or target_url
            return _text(f"出口白名单拒绝访问页面主机 {host}", is_error=True)

        actor = str(args.get("actor") or "").strip() or None
        if actor:
            try:
                project.account(actor)
            except KeyError as exc:
                return _text(str(exc), is_error=True)

        wait_ms = max(0, min(int(args.get("wait_ms") or 400), 5000))
        full_page = bool(args.get("full_page", False))

        def _do_ui_probe() -> dict[str, Any]:
            from playwright.sync_api import sync_playwright

            with _acquire_actor_lock(project.id, actor):
                exe = _find_chromium_exe()
                launch_args = (
                    ["--no-sandbox", "--disable-dev-shm-usage"]
                    if (os.path.exists("/.dockerenv") or os.environ.get("AQA_SANDBOX") == "1")
                    else []
                )
                is_h5 = "h5" in surface.lower()
                viewport = {"width": 390, "height": 844} if is_h5 else {"width": 1440, "height": 900}
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True, executable_path=exe, args=launch_args)
                    bctx = browser.new_context(
                        base_url=base_url or None,
                        viewport=viewport,
                        is_mobile=is_h5,
                        locale="zh-CN",
                        ignore_https_errors=True,
                    )
                    bctx.route(
                        "**/*",
                        lambda route: route.continue_() if _host_allowed(project, route.request.url) else route.abort(),
                    )
                    page = bctx.new_page()
                    page.set_default_timeout(15000)
                    observer = attach_passive_observers(
                        page,
                        host_allowed=lambda u: _host_allowed(project, u),
                        actor=actor,
                        surface=surface,
                        on_http_entry=None,
                    )
                    try:
                        if actor:
                            auth_mgr.ui_login(page, actor, base=surface)
                        if raw_path != "/" or not page.url.startswith(("http://", "https://")):
                            page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                        with contextlib.suppress(Exception):
                            page.wait_for_load_state("networkidle", timeout=4000)
                        if wait_ms > 0:
                            page.wait_for_timeout(wait_ms)

                        snap = page.evaluate(ENHANCED_SNAPSHOT_JS, "")
                        aria_excerpt = capture_aria_excerpt(page, "")
                        ui_anomalies = collect_dom_anomalies(page, is_h5=is_h5)

                        drained = observer.drain_events()
                        console_errors = [
                            *(f"pageerror: {str(e.get('message') or '')[:300]}" for e in drained.get("page_errors") or []),
                            *(f"console.error: {str(e.get('text') or '')[:300]}" for e in drained.get("console_errors") or []),
                        ]
                        for cw in drained.get("console_warnings") or []:
                            w_text = str(cw.get("text") or "")[:300]
                            console_errors.append(f"console.warn: {w_text}")
                            ui_anomalies.append(
                                {
                                    "kind": "console_warning",
                                    "text": w_text,
                                    "url": str(cw.get("url") or ""),
                                    "detail": f"前端框架告警: {w_text}",
                                }
                            )
                        failed_requests: list[dict[str, Any]] = []
                        for fr in drained.get("failed_requests") or []:
                            if fr.get("kind") == "requestfailed":
                                ui_anomalies.append(
                                    {
                                        "kind": "requestfailed",
                                        "method": fr.get("method", "GET"),
                                        "url": fr.get("url", ""),
                                        "failure": fr.get("failure", ""),
                                        "detail": f"网络请求失败({fr.get('method', 'GET')} {fr.get('url', '')}): {fr.get('failure', '')}",
                                    }
                                )
                            else:
                                failed_requests.append(fr)
                        business_errors = list(drained.get("business_errors") or [])

                        probes_dir = workdir / "probes"
                        probes_dir.mkdir(parents=True, exist_ok=True)
                        ts_ms = int(time.time() * 1000)
                        shot_path = probes_dir / f"probe-{ts_ms}.png"
                        som_path = probes_dir / f"probe-{ts_ms}-som.jpg"
                        page.screenshot(path=str(shot_path), full_page=full_page)
                        som_ok = render_som_overlay(shot_path, snap.get("elements") or [], som_path)

                        body_excerpt = str(snap.pop("bodyText", "") or "")[:4000]
                        return {
                            "surface": surface,
                            "actor": actor,
                            "screenshot_path": str(shot_path),
                            "som_screenshot_path": str(som_path) if som_ok else "",
                            "aria_snapshot": aria_excerpt,
                            "ui_anomalies": ui_anomalies[:30],
                            "console_errors": console_errors[:20],
                            "failed_requests": failed_requests[:20],
                            "business_errors": business_errors[:20],
                            **snap,
                            "body_excerpt": body_excerpt,
                        }
                    finally:
                        with contextlib.suppress(Exception):
                            bctx.close()
                        with contextlib.suppress(Exception):
                            browser.close()

        try:
            res = await asyncio.to_thread(_do_ui_probe)
            return _text(res)
        except Exception as exc:  # noqa: BLE001
            return _text(f"实时页面探测失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

    @tool(
        "inspect_image",
        "调用多模态视觉模型精读 1~4 张允许读取范围内的图片（如需求原型图、文档内嵌图、探针截图、失败现场截图），支持原型图 vs 实跑截图双图视觉走查比对。",
        {
            "type": "object",
            "properties": {
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 4,
                    "description": "1~4 张图片路径（相对工作目录或允许读取范围内的绝对路径）",
                },
                "question": {"type": "string", "description": "需要视觉模型精读或比对的具体问题"},
            },
            "required": ["image_paths", "question"],
        },
    )
    async def inspect_image(args: dict[str, Any]) -> dict[str, Any]:
        raw_paths = args.get("image_paths") or args.get("paths") or []
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        if not isinstance(raw_paths, list) or not (1 <= len(raw_paths) <= 4):
            return _text("image_paths 必须提供 1~4 张图片路径", is_error=True)
        question = str(args.get("question") or "").strip()
        if not question:
            return _text("question 不能为空，请明确说明需要识别或比对的视觉要点", is_error=True)

        roots = _effective_read_roots()
        resolved_paths: list[Path] = []
        for item in raw_paths:
            raw_s = str(item or "").strip()
            norm = raw_s.replace("\\", "/")
            if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
                return _text(f"安全策略禁止读取受保护路径：{raw_s}", is_error=True)
            p = Path(norm).expanduser()
            if not p.is_absolute():
                p = workdir / p
            resolved = p.resolve()
            if not _is_under_any(resolved, roots):
                return _text(f"图片路径超出允许读取范围：{raw_s} -> {resolved}", is_error=True)
            if not resolved.exists() or not resolved.is_file():
                return _text(f"图片文件不存在：{raw_s}", is_error=True)
            if resolved.suffix.lower() not in _IMAGE_EXTS:
                return _text(f"不支持的图片格式（{resolved.suffix}）：{raw_s}", is_error=True)
            resolved_paths.append(resolved)

        if vision_caller is not None:
            try:
                out = vision_caller(resolved_paths, question)
                if inspect.isawaitable(out):
                    out = await out
                return _text({"images": [str(p) for p in resolved_paths], "analysis": str(out)})
            except Exception as exc:  # noqa: BLE001
                return _text(f"视觉分析调用失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

        def _call_proxy_vision() -> dict[str, Any]:
            models_cfg = load_models()
            vision_alias = (models_cfg.routes.get("vision") or "").strip() or None
            if vision_alias and vision_alias not in models_cfg.models:
                vision_alias = None
            if not vision_alias:
                for alias, mdef in models_cfg.models.items():
                    if isinstance(mdef, dict) and bool(mdef.get("supports_vision")):
                        vision_alias = alias
                        break
            if not vision_alias:
                raise RuntimeError(
                    "未配置多模态视觉模型：请在模型配置中设置 routes.vision 或为某模型启用 supports_vision=true"
                )
            settings = RuntimeSettings()
            if not settings.proxy_url or not settings.task_token_secret:
                raise RuntimeError("未配置 AQA_PROXY_URL 或 AQA_TASK_TOKEN_SECRET，无法经 Proxy 调用视觉模型")
            tok = sign_task_token(
                settings.task_token_secret,
                task_id="inspect-image",
                project=project.id,
                workflow="vision",
                model=vision_alias,
            )
            content_blocks: list[dict[str, Any]] = []
            for idx, img_path in enumerate(resolved_paths, start=1):
                ext = img_path.suffix.lower().lstrip(".")
                mime = f"image/{'jpeg' if ext in ('jpg', 'jpeg') else ext}"
                b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
                content_blocks.append({"type": "text", "text": f"图片 {idx}（{img_path.name}）："})
                content_blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
            content_blocks.append({"type": "text", "text": f"请用中文详细回答以下视觉审查问题：\n{question}"})

            resp = httpx.post(
                f"{settings.proxy_url.rstrip('/')}/v1/messages",
                headers={
                    "Content-Type": "application/json",
                    "anthropic-version": "2023-06-01",
                    "Authorization": f"Bearer {tok}",
                },
                json={
                    "model": vision_alias,
                    "max_tokens": 2048,
                    "messages": [{"role": "user", "content": content_blocks}],
                },
                timeout=90.0,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"视觉代理返回 HTTP {resp.status_code}: {resp.text[:400]}")
            blocks = resp.json().get("content") or []
            answer = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
            return {"model": vision_alias, "images": [str(p) for p in resolved_paths], "analysis": answer}

        try:
            res = await asyncio.to_thread(_call_proxy_vision)
            return _text(res)
        except Exception as exc:  # noqa: BLE001
            return _text(f"多模态视觉识别失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

    @tool(
        "search_project_assets",
        "按关键字检索工作区 .aqa-context/ 中已挂载的全量项目上下文（业务规则、契约、知识库、需求、code_map、Git、DB 画像、历史用例与缺陷）。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键字（大小写不敏感）"},
                "scope": {"type": "string", "description": "可选子目录，如 rules / code_map / db / requirements / knowledge / assets / git / contracts"},
                "limit": {"type": "integer", "description": "最多返回命中条数，默认 30，最大 100"},
            },
            "required": ["query"],
        },
    )
    async def search_project_assets(args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or args.get("keyword") or "").strip()
        if not query:
            return _text("query 不能为空", is_error=True)
        scope = str(args.get("scope") or "").strip().strip("/")
        limit = max(1, min(int(args.get("limit") or 30), 100))

        ctx_root = (workdir / ".aqa-context").resolve()
        if not ctx_root.exists():
            return _text({"query": query, "matches": [], "note": ".aqa-context 目录尚未挂载"})

        search_root = (ctx_root / scope).resolve() if scope else ctx_root
        if not _is_under_any(search_root, [ctx_root]):
            return _text(f"scope 越界：{scope}", is_error=True)
        if not search_root.exists():
            return _text({"query": query, "scope": scope, "matches": [], "note": f"目录不存在：{scope}"})

        q_lower = query.lower()

        def _do_search() -> dict[str, Any]:
            matches: list[dict[str, Any]] = []
            truncated = False
            for dirpath, dirnames, filenames in os.walk(search_root, followlinks=False):
                dp = Path(dirpath)
                # 默认跳过 repos/ 软链目录（源码检索请直接用 Grep），除非显式指定 scope=repos
                if dp == ctx_root and scope != "repos":
                    dirnames[:] = [d for d in dirnames if d != "repos"]
                dirnames.sort()
                for fname in sorted(filenames):
                    fp = dp / fname
                    if fp.is_symlink() or fp.suffix.lower() not in _SEARCHABLE_EXTS:
                        continue
                    try:
                        text = fp.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    if q_lower not in text.lower():
                        continue
                    lines = text.splitlines()
                    rel = str(fp.relative_to(ctx_root))
                    for lineno, line in enumerate(lines, start=1):
                        if q_lower in line.lower():
                            start = max(0, lineno - 2)
                            end = min(len(lines), lineno + 2)
                            snippet = "\n".join(lines[start:end])[:400]
                            matches.append({"file": f".aqa-context/{rel}", "line": lineno, "snippet": snippet})
                            if len(matches) >= limit:
                                truncated = True
                                return {"query": query, "scope": scope, "count": len(matches), "truncated": truncated, "matches": matches}
            return {"query": query, "scope": scope, "count": len(matches), "truncated": truncated, "matches": matches}

        res = await asyncio.to_thread(_do_search)
        return _text(res)

    @tool(
        "report_spec_conflict",
        "发现需求文档/业务规则与源码实现矛盾，或源码明显缺失权限校验/参数边界/终态保护时，直报待确认冲突单（source_kind=spec_conflict），严禁顺从代码 Bug 改弱测试预期。",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "冲突/静态隐患标题"},
                "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                "conflict_type": {"type": "string", "description": "如 需求与源码不一致 / 缺失权限校验 / 缺失参数校验 / 终态保护缺失 / 敏感字段泄露"},
                "expected_behavior": {"type": "string", "description": "按需求文档/业务规则/安全基线应有的正确行为"},
                "actual_code_behavior": {"type": "string", "description": "当前源码中的实际实现"},
                "code_refs": {"type": "array", "items": {"type": "string"}, "description": "源码位置证据（repo:file:line）"},
                "doc_refs": {"type": "array", "items": {"type": "string"}, "description": "需求文档或规则编号证据"},
                "recommendation": {"type": "string", "description": "处理建议"},
            },
            "required": ["title", "expected_behavior", "actual_code_behavior"],
        },
    )
    async def report_spec_conflict(args: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": str(args.get("title") or "").strip(),
            "severity": str(args.get("severity") or "major").strip() or "major",
            "conflict_type": str(args.get("conflict_type") or "需求与源码不一致").strip(),
            "expected_behavior": str(args.get("expected_behavior") or "").strip(),
            "actual_code_behavior": str(args.get("actual_code_behavior") or "").strip(),
            "code_refs": [str(x) for x in (args.get("code_refs") or []) if str(x).strip()],
            "doc_refs": [str(x) for x in (args.get("doc_refs") or []) if str(x).strip()],
            "recommendation": str(args.get("recommendation") or "").strip(),
            "source_kind": "spec_conflict",
            "reported_at": datetime.now(UTC).isoformat(),
        }
        if not payload["title"] or not payload["expected_behavior"] or not payload["actual_code_behavior"]:
            return _text("report_spec_conflict 需要填写 title、expected_behavior、actual_code_behavior", is_error=True)

        if on_spec_conflict is not None:
            try:
                res = on_spec_conflict(payload)
                if inspect.isawaitable(res):
                    res = await res
                return _text(res if res is not None else {"recorded": True, **payload})
            except Exception as exc:  # noqa: BLE001
                return _text(f"登记需求-源码冲突单失败：{type(exc).__name__}: {str(exc)[:400]}", is_error=True)

        workdir.mkdir(parents=True, exist_ok=True)
        out_file = workdir / "spec_conflicts.jsonl"
        with out_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return _text({"recorded": True, "source_kind": "spec_conflict", "file": str(out_file), "title": payload["title"]})

    @tool(
        "dissect_playwright_trace",
        "纯 Python 毫秒级解剖 Playwright 录制的 trace-*.zip 证据包，提取失败前后动作时间线、可操作性日志、同刻网络请求与 HTTP 200 业务报错、弹窗/Toast DOM 状态、关键帧图片与四分类诊断建议。",
        {
            "type": "object",
            "properties": {
                "trace_path": {"type": "string", "description": "trace-*.zip 文件路径（相对工作目录或允许读取范围内的绝对路径）"},
                "max_actions": {"type": "integer", "description": "最多返回的操作步骤数（默认 20，最大 200）"},
            },
            "required": ["trace_path"],
        },
    )
    async def dissect_playwright_trace(args: dict[str, Any]) -> dict[str, Any]:
        raw_s = str(args.get("trace_path") or "").strip()
        if not raw_s:
            return _text("trace_path 不能为空", is_error=True)
        norm = raw_s.replace("\\", "/")
        if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
            return _text(f"安全策略禁止读取受保护路径：{raw_s}", is_error=True)
        p = Path(norm).expanduser()
        if not p.is_absolute():
            p = workdir / p
        resolved = p.resolve()
        roots = _effective_read_roots()
        if not _is_under_any(resolved, roots):
            return _text(f"trace 路径超出允许读取范围：{raw_s} -> {resolved}", is_error=True)
        if not resolved.exists() or not resolved.is_file():
            return _text(f"trace 文件不存在：{raw_s}", is_error=True)
        if resolved.suffix.lower() != ".zip":
            return _text(f"trace 文件必须是 .zip 格式：{raw_s}", is_error=True)

        max_actions = max(1, min(int(args.get("max_actions") or 20), 200))
        extract_dir = workdir / "trace_frames" / resolved.stem
        try:
            res = await asyncio.to_thread(
                dissect_trace_zip,
                resolved,
                max_actions=max_actions,
                extract_dir=extract_dir,
            )
            return _text(res)
        except Exception as exc:  # noqa: BLE001
            return _text(f"解析 Playwright trace 失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

    @tool(
        "scan_cross_actor_auth",
        "复用项目已录入的多账号与实测 http.jsonl 流量，只读跨账号差分重放（匿名/低权限/跨部门），经 5 层防误报过滤与多次复现自动发现水平越权(BOLA)、垂直越权(BFLA)、未鉴权访问与敏感字段泄露。",
        {
            "type": "object",
            "properties": {
                "http_log_path": {"type": "string", "description": "可选：指定 http.jsonl 文件路径（留空则自动发现工作区与允许读取范围内的最新 http.jsonl，最多 10 个）"},
                "max_endpoints": {"type": "integer", "description": "最多扫描的高优只读接口数量（默认 20，最大 100）"},
                "repro_times": {"type": "integer", "description": "命中后追加复现次数（默认 2，最大 5）"},
            },
        },
    )
    async def scan_cross_actor_auth(args: dict[str, Any]) -> dict[str, Any]:
        raw_log = str(args.get("http_log_path") or "").strip()
        max_endpoints = max(1, min(int(args.get("max_endpoints") or 20), 100))
        raw_repro = args.get("repro_times")
        repro_times = max(0, min(int(2 if raw_repro is None else raw_repro), 5))
        roots = _effective_read_roots()

        log_paths: list[Path] = []
        if raw_log:
            norm = raw_log.replace("\\", "/")
            if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
                return _text(f"安全策略禁止读取受保护路径：{raw_log}", is_error=True)
            p = Path(norm).expanduser()
            if not p.is_absolute():
                p = workdir / p
            resolved = p.resolve()
            if not _is_under_any(resolved, roots):
                return _text(f"http.jsonl 路径超出允许读取范围：{raw_log} -> {resolved}", is_error=True)
            if not resolved.exists() or not resolved.is_file():
                return _text(f"http.jsonl 文件不存在：{raw_log}", is_error=True)
            log_paths = [resolved]
        else:
            def _discover_http_logs() -> list[Path]:
                scan_roots: list[Path] = []
                for cand_root in [workdir, *(allowed_read_roots or [])]:
                    if not cand_root:
                        continue
                    rp = cand_root.resolve()
                    if rp.exists() and rp.is_dir() and rp not in scan_roots:
                        scan_roots.append(rp)
                found_by_path: dict[Path, float] = {}
                ctx_root = (workdir / ".aqa-context").resolve()
                for root in scan_roots:
                    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                        dp = Path(dirpath)
                        dirnames[:] = [
                            d
                            for d in dirnames
                            if d not in _SKIP_WALK_DIRS and not (dp == ctx_root and d == "repos")
                        ]
                        if "http.jsonl" not in filenames:
                            continue
                        fp = dp / "http.jsonl"
                        if fp.is_symlink():
                            continue
                        norm_fp = str(fp).replace("\\", "/")
                        if any(pat.search(norm_fp) for pat in PROTECTED_PATH_PATTERNS):
                            continue
                        try:
                            st = fp.stat()
                            if st.st_size <= 0:
                                continue
                            found_by_path[fp.resolve()] = st.st_mtime
                        except OSError:
                            continue
                ordered = sorted(found_by_path.items(), key=lambda item: item[1], reverse=True)
                return [item[0] for item in ordered[:10]]

            log_paths = await asyncio.to_thread(_discover_http_logs)
            if not log_paths:
                return _text(
                    {
                        "scanned_endpoints": 0,
                        "replays_executed": 0,
                        "skipped_challengers": {},
                        "findings": [],
                        "http_log_paths": [],
                        "note": "未在工作区及允许读取范围内发现非空 http.jsonl 流量日志",
                    }
                )

        try:
            res = await asyncio.to_thread(
                run_cross_actor_replay,
                project,
                log_paths,
                max_endpoints=max_endpoints,
                repro_times=repro_times,
            )
            return _text({**res, "http_log_paths": [str(p) for p in log_paths]})
        except Exception as exc:  # noqa: BLE001
            return _text(f"跨账号差分越权扫描失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)

    return [
        list_accounts,
        list_databases,
        describe_db_schema,
        query_readonly_db,
        git_inspect,
        probe_api,
        probe_ui_page,
        inspect_image,
        search_project_assets,
        report_spec_conflict,
        dissect_playwright_trace,
        scan_cross_actor_auth,
    ]


# ---------------------------------------------------------------- 通用工具（向后兼容旧 CLI）


def common_tools(ctx: ToolContext) -> list[Any]:
    db = ReadonlyDB(ctx.project)

    @tool("list_accounts", "列出本项目可用的测试账号（别名、角色、说明、非敏感属性）。凭证由平台托管，不会返回。", {})
    async def list_accounts(args: dict[str, Any]) -> dict[str, Any]:
        return _text([a.public_view() for a in ctx.project.accounts])

    @tool("list_databases", "列出可查询的只读数据库及说明。", {})
    async def list_databases(args: dict[str, Any]) -> dict[str, Any]:
        return _text(db.describe())

    @tool(
        "query_readonly_db",
        "在只读数据库上执行单条 SELECT / SHOW / DESCRIBE / EXPLAIN（自动追加 LIMIT），用于了解表结构和真实数据。",
        {"type": "object", "properties": {"database": {"type": "string"}, "sql": {"type": "string"}}, "required": ["database", "sql"]},
    )
    async def query_readonly_db(args: dict[str, Any]) -> dict[str, Any]:
        try:
            rows = db.query(args["database"], args["sql"])
        except UnsafeSqlError as exc:
            return _text(f"SQL 被只读守卫拒绝：{exc}", is_error=True)
        except Exception as exc:  # noqa: BLE001
            return _text(f"查询失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)
        return _text({"rows": rows[:100], "row_count": len(rows), "truncated": len(rows) > 100})

    return [list_accounts, list_databases, query_readonly_db]


# ---------------------------------------------------------------- 用例设计

TP_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "test_points": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "feature": {"type": "string"},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                    "kinds": {"type": "array", "items": {"type": "string", "enum": ["api", "ui", "db", "permission"]}},
                    "actor": {"type": "string"},
                    "preconditions": {"type": "array", "items": {"type": "string"}},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "expectations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "check": {"type": "string", "enum": ["api", "ui", "db", "permission"]},
                                "text": {"type": "string"},
                                "key_values": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["id", "check", "text"],
                        },
                    },
                    "trace": {
                        "type": "object",
                        "properties": {"docs": {"type": "array", "items": {"type": "string"}}, "code": {"type": "array", "items": {"type": "string"}}},
                    },
                    "rationale": {"type": "string"},
                },
                "required": ["title", "priority", "kinds", "actor", "steps", "expectations"],
            },
        }
    },
    "required": ["test_points"],
}


def design_tools(ctx: ToolContext) -> list[Any]:
    @tool(
        "list_existing_test_points",
        "列出本项目已有的测试点（编号、状态、优先级、标题），用于避免重复设计。可按关键字过滤。",
        {"type": "object", "properties": {"keyword": {"type": "string"}}},
    )
    async def list_existing(args: dict[str, Any]) -> dict[str, Any]:
        kw = (args.get("keyword") or "").strip()
        items = [
            {"id": tp.id, "status": tp.status.value, "priority": tp.priority, "feature": tp.feature, "title": tp.title}
            for tp in ctx.store.list_tps()
            if not kw or kw in tp.title or kw in tp.feature
        ]
        return _text(items[:300])

    @tool(
        "save_test_points",
        "保存一批测试点（每批最多 10 条），状态为待审核。编号由平台分配。返回每条的编号或校验错误。",
        TP_INPUT_SCHEMA,
    )
    async def save_test_points(args: dict[str, Any]) -> dict[str, Any]:
        results = []
        aliases = {a.alias for a in ctx.project.accounts}
        for idx, raw in enumerate(args.get("test_points") or []):
            if raw.get("actor") not in aliases:
                results.append({"index": idx, "error": f"actor {raw.get('actor')!r} 不是已登记账号，可用: {sorted(aliases)}"})
                continue
            try:
                tp = TestPoint.model_validate(
                    {
                        **{k: v for k, v in raw.items() if k in TestPoint.model_fields},
                        "id": ctx.store.next_tp_id(ctx.project.code),
                        "project": ctx.project.id,
                        "status": TestPointStatus.IN_REVIEW,
                        "created_by": ctx.created_by,
                    }
                )
            except ValidationError as exc:
                results.append({"index": idx, "title": raw.get("title"), "error": exc.errors(include_url=False)})
                continue
            tp = ctx.store.save_tp_new_version(tp)
            ctx.saved_test_points.append(tp.id)
            results.append({"index": idx, "id": tp.id, "title": tp.title})
        has_error = any("error" in r for r in results)
        return _text({"saved": [r for r in results if "id" in r], "errors": [r for r in results if "error" in r]}, is_error=has_error)

    @tool(
        "report_requirement_question",
        "上报需求疑问：文档没写清、文档之间矛盾、文档与代码不一致等需要 QA/产品确认的问题。",
        {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "context": {"type": "string"},
                "docs": {"type": "array", "items": {"type": "string"}},
                "related_test_points": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["question"],
        },
    )
    async def report_question(args: dict[str, Any]) -> dict[str, Any]:
        q = RequirementQuestion(
            id=new_id("Q"),
            project=ctx.project.id,
            question=args["question"],
            context=args.get("context", ""),
            docs=args.get("docs") or [],
            related_test_points=args.get("related_test_points") or [],
            created_by=ctx.created_by,
        )
        ctx.store.save_question(q)
        ctx.questions.append(q.id)
        return _text({"id": q.id})

    return [list_existing, save_test_points, report_question]


# ---------------------------------------------------------------- 脚本生成与失败分诊


def script_tools(ctx: ToolContext, *, heal_mode: bool = False) -> list[Any]:
    @tool("get_test_point", "读取已锁定（审核通过）的测试点完整内容。", {"type": "object", "properties": {"test_point_id": {"type": "string"}}, "required": ["test_point_id"]})
    async def get_test_point(args: dict[str, Any]) -> dict[str, Any]:
        tp_id = args["test_point_id"]
        if ctx.allowed_tp_ids is not None and tp_id not in ctx.allowed_tp_ids:
            return _text(f"本任务只处理 {sorted(ctx.allowed_tp_ids)}", is_error=True)
        tp = ctx.store.latest_approved(tp_id)
        if not tp:
            return _text(f"{tp_id} 没有审核通过的版本", is_error=True)
        ctx.store.verify_lock(tp)
        data = tp.model_dump(mode="json", exclude={"created_by", "locked_hash"})
        current = ctx.store.get_script(tp_id)
        if current:
            data["current_script_version"] = current[0].version
        return _text(data)

    @tool(
        "run_tests",
        "在测试环境执行工作目录中的 pytest 脚本（凭证、证据采集由平台处理）。返回逐条预期的结果、错误和证据路径。",
        {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5}}, "required": ["files"]},
    )
    async def run_tests(args: dict[str, Any]) -> dict[str, Any]:
        try:
            files = [_resolve_in_workdir(ctx, f) for f in args["files"]]
        except ValueError:
            return _text("只能运行当前工作目录内的脚本文件", is_error=True)
        missing = [str(f) for f in files if not f.exists()]
        if missing:
            return _text(f"文件不存在: {missing}", is_error=True)

        run = await asyncio.to_thread(run_pytest, ctx.project.id, files, kind="script_trial", task_id=ctx.task_id)
        for f in files:
            ctx.run_history.setdefault(str(f), []).append(run)
        run_dir = ctx.store.run_dir(run.id)
        return _text(format_run_for_agent(run) + f"\n\n证据目录（可用 Read 查看）：{run_dir}")

    def _last_run(path: Path) -> RunRecord | None:
        runs = ctx.run_history.get(str(path))
        return runs[-1] if runs else None

    def _analyze(tp_id: str, raw_file: str) -> tuple[TestPoint, Path, str, Any] | dict[str, Any]:
        if ctx.allowed_tp_ids is not None and tp_id not in ctx.allowed_tp_ids:
            return _text(f"本任务只处理 {sorted(ctx.allowed_tp_ids)}", is_error=True)
        tp = ctx.store.latest_approved(tp_id)
        if not tp:
            return _text(f"{tp_id} 没有审核通过的版本", is_error=True)
        try:
            path = _resolve_in_workdir(ctx, raw_file)
        except ValueError:
            return _text("脚本必须位于当前工作目录", is_error=True)
        if not path.exists():
            return _text(f"文件不存在: {path}", is_error=True)
        source = path.read_text(encoding="utf-8")
        if _tp_id_in_source(source) != tp_id:
            return _text(f"脚本中的 TEST_POINT_ID 必须为 {tp_id!r}", is_error=True)
        analysis = analyze_script(source, tp)
        if not analysis.ok:
            return _text({"accepted": False, "reason": "断言守卫未通过", "errors": analysis.errors}, is_error=True)
        return tp, path, source, analysis

    def _failed_expectations(run: RunRecord) -> list[dict]:
        return [r for o in run.outcomes for r in o.expectation_results if not r.get("passed")]

    tools: list[Any] = [get_test_point, run_tests]

    if not heal_mode:

        @tool(
            "submit_script",
            "提交脚本。verdict=passed：最近一次运行全部通过；verdict=product_defect：脚本已确认正确、系统行为不符合预期（需填写 defect）。",
            {
                "type": "object",
                "properties": {
                    "test_point_id": {"type": "string"},
                    "file": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["passed", "product_defect"]},
                    "defect": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                            "steps": {"type": "array", "items": {"type": "string"}},
                            "expected": {"type": "string"},
                            "actual": {"type": "string"},
                        },
                    },
                },
                "required": ["test_point_id", "file", "verdict"],
            },
        )
        async def submit_script(args: dict[str, Any]) -> dict[str, Any]:
            checked = _analyze(args["test_point_id"], args["file"])
            if isinstance(checked, dict):
                return checked
            tp, path, _source, analysis = checked
            last = _last_run(path)
            if last is None:
                return _text("提交前必须至少用 run_tests 运行一次该脚本", is_error=True)
            verdict = args["verdict"]
            if verdict == "passed" and (last.summary.get("passed", 0) == 0 or any(o.outcome != "passed" for o in last.outcomes)):
                return _text(f"最近一次运行未全部通过（{last.summary}），不能以 passed 提交", is_error=True)
            if verdict == "product_defect":
                failed = _failed_expectations(last)
                if not failed or any(o.outcome == "error" for o in last.outcomes):
                    return _text("product_defect 需要最近一次运行在断言处失败（而不是脚本报错/收集失败）", is_error=True)
                if not args.get("defect") or not args["defect"].get("actual"):
                    return _text("product_defect 需要填写 defect.title / steps / expected / actual", is_error=True)
            manifest = ScriptManifest(
                test_point_id=tp.id, test_point_version=tp.version, version=0, file=path.name,
                assertions=analysis.assertions, created_by=ctx.created_by,
            )
            manifest, _ = ctx.store.save_script(manifest, path)
            ctx.submitted[tp.id] = manifest.version
            out: dict[str, Any] = {"accepted": True, "script_version": manifest.version}
            if verdict == "product_defect":
                d = args["defect"]
                defect = DefectCandidate(
                    id=new_id("DEF"), project=ctx.project.id, title=d.get("title") or tp.title, test_point_id=tp.id,
                    severity=d.get("severity") or "major", steps=d.get("steps") or tp.steps,
                    expected=d.get("expected") or "; ".join(e.text for e in tp.expectations), actual=d["actual"],
                    evidence=[e for o in last.outcomes for e in o.evidence], source_run_id=last.id,
                    status=DefectStatus.PENDING_REPRO, created_by=ctx.created_by,
                )
                ctx.store.save_defect(defect)
                ctx.defects.append(defect.id)
                out["defect_id"] = defect.id
                out["note"] = "平台将自动重跑复现，复现成功后进入 QA 确认队列"
            return _text(out)

        tools.append(submit_script)
        return tools

    # ---- 失败诊断：自愈 + 分诊
    @tool(
        "submit_heal",
        "提交自愈后的脚本：断言（操作符与期望值）必须与原脚本完全一致，且最近一次运行全部通过。",
        {"type": "object", "properties": {"test_point_id": {"type": "string"}, "file": {"type": "string"}, "reason": {"type": "string"}},
         "required": ["test_point_id", "file", "reason"]},
    )
    async def submit_heal(args: dict[str, Any]) -> dict[str, Any]:
        checked = _analyze(args["test_point_id"], args["file"])
        if isinstance(checked, dict):
            return checked
        tp, path, _source, analysis = checked
        prev = ctx.store.get_script(tp.id)
        if prev is None:
            return _text("该测试点没有已提交的脚本，无法自愈", is_error=True)
        problems = compare_for_heal(prev[0].assertions, analysis.assertions)
        if problems:
            return _text(
                {"accepted": False, "reason": "断言被修改，自愈只能改“怎么做”。如果必须改断言才能通过，请用 record_triage 归类为 expectation_outdated。",
                 "problems": problems},
                is_error=True,
            )
        last = _last_run(path)
        if last is None or any(o.outcome != "passed" for o in last.outcomes) or not last.outcomes:
            return _text("自愈脚本最近一次运行必须全部通过", is_error=True)
        manifest = ScriptManifest(
            test_point_id=tp.id, test_point_version=tp.version, version=0, file=prev[0].file,
            assertions=analysis.assertions, created_by=ctx.created_by, change_reason=args["reason"],
        )
        manifest, _ = ctx.store.save_script(manifest, path)
        ctx.healed[tp.id] = manifest.version
        return _text({"accepted": True, "script_version": manifest.version})

    @tool(
        "record_triage",
        "记录失败分诊结论（每个失败的测试点调用一次）。category: product_defect / script_issue / env_issue / expectation_outdated。",
        {
            "type": "object",
            "properties": {
                "test_point_id": {"type": "string"},
                "category": {"type": "string", "enum": [c.value for c in TriageCategory]},
                "reasoning": {"type": "string"},
                "defect": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                        "steps": {"type": "array", "items": {"type": "string"}},
                        "expected": {"type": "string"},
                        "actual": {"type": "string"},
                    },
                },
            },
            "required": ["test_point_id", "category", "reasoning"],
        },
    )
    async def record_triage(args: dict[str, Any]) -> dict[str, Any]:
        tp_id = args["test_point_id"]
        if ctx.allowed_tp_ids is not None and tp_id not in ctx.allowed_tp_ids:
            return _text(f"本任务只处理 {sorted(ctx.allowed_tp_ids)}", is_error=True)
        if tp_id in ctx.triage:
            return _text(f"{tp_id} 已记录过分诊结论", is_error=True)
        category = TriageCategory(args["category"])
        if category == TriageCategory.SCRIPT_ISSUE and tp_id not in ctx.healed:
            return _text("归类为 script_issue 前必须先用 submit_heal 提交通过的自愈脚本", is_error=True)
        tp = ctx.store.latest_approved(tp_id)
        defect_id = None
        if category == TriageCategory.PRODUCT_DEFECT:
            d = args.get("defect") or {}
            if not d.get("actual"):
                return _text("product_defect 需要填写 defect.actual（以及 title/steps/expected）", is_error=True)
            run = ctx.store.get_run(ctx.current_run_id) if ctx.current_run_id else None
            defect = DefectCandidate(
                id=new_id("DEF"), project=ctx.project.id, title=d.get("title") or (tp.title if tp else tp_id), test_point_id=tp_id,
                severity=d.get("severity") or "major", steps=d.get("steps") or (tp.steps if tp else []),
                expected=d.get("expected") or ("; ".join(e.text for e in tp.expectations) if tp else ""), actual=d["actual"],
                evidence=[e for o in (run.outcomes if run else []) if o.test_point_id == tp_id for e in o.evidence],
                source_run_id=ctx.current_run_id or "", status=DefectStatus.PENDING_REPRO, created_by=ctx.created_by,
            )
            ctx.store.save_defect(defect)
            ctx.defects.append(defect.id)
            defect_id = defect.id
        rec = TriageRecord(
            id=new_id("TRI"), project=ctx.project.id, run_id=ctx.current_run_id or "", test_point_id=tp_id, category=category,
            reasoning=args["reasoning"], healed=tp_id in ctx.healed, healed_script_version=ctx.healed.get(tp_id),
            defect_id=defect_id, created_by=ctx.created_by,
        )
        ctx.store.save_triage(rec)
        ctx.triage[tp_id] = category.value
        return _text({"recorded": rec.id, "defect_id": defect_id})

    tools += [submit_heal, record_triage]
    return tools

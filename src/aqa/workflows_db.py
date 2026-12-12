"""数据库驱动的平台工作流引擎（规则提炼 / 用例设计 / 用例评审 / 脚本生成 / 测试执行与失败诊断 / 自主探索）与实时 SSE 事件总线。

所有后台 AI 任务均走 Claude Agent SDK -> Provider Proxy；
确定性执行、只读库守卫、断言防削弱守卫、运行期 100% 命中与双跑幂等门禁、账号会话互斥锁和数据清理均由平台控制面执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from claude_agent_sdk import tool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aqa.agent.runner import AgentResult, AgentTask, _extract_usage_counts, run_agent
from aqa.agent.tools import unified_context_tools
from aqa.config import (
    Account,
    AuthConfig,
    DatabaseConfig,
    EnvironmentConfig,
    ProjectConfig,
    RepoConfig,
    RuntimeSettings,
    load_models,
)
from aqa.context import ProjectContextHub, verify_asset_trace
from aqa.context.code_map_collector import collect_repo_code_map
from aqa.context.hub import build_coverage_ledger
from aqa.db.session import session_scope, storage_root
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    BusinessRuleRow,
    DefectRow,
    ExplorationSessionRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectRow,
    ReportTemplateRow,
    RequirementRow,
    ReviewChecklistRow,
    SurfaceContractRow,
    TestCaseRow,
    TestReportRow,
    TestResultRow,
    TestReviewRow,
    TestRunRow,
    TestScriptRow,
    VersionRow,
)
from aqa.db.utils import build_database_dsn, collect_project_repos, db_env_key
from aqa.execution import format_run_for_agent, run_pytest
from aqa.guard.assertions import analyze_script, compare_for_heal, verify_runtime_execution
from aqa.ingest.parser import scan_local_repo_summary
from aqa.models import AssertionRef, Expectation, TestPoint
from aqa.reports import render_version_report
from aqa.runtime.auth import AuthManager
from aqa.runtime.db import actor_session_lock
from aqa.runtime.trace_dissector import dissect_trace_zip
from aqa.security.diff_replay import run_cross_actor_replay
from aqa.store import Store

ALL_BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "Edit", "Task"]

_TRACE_GENERIC_ENDPOINT_SEGMENTS = {
    "api",
    "v1",
    "v2",
    "v3",
    "list",
    "detail",
    "create",
    "update",
    "delete",
    "get",
    "post",
    "put",
    "patch",
    "info",
    "index",
    "submit",
    "save",
    "add",
    "edit",
    "remove",
    "query",
    "search",
    "export",
    "import",
    "check",
    "status",
    "batch",
    "all",
    "data",
}

_MUTABLE_CASE_FIELDS = (
    "title",
    "module",
    "dimension",
    "priority",
    "kinds",
    "surfaces",
    "actor",
    "actors",
    "preconditions",
    "setup_steps",
    "steps",
    "teardown_steps",
    "expectations",
    "rule_ids",
    "trace",
    "rationale",
)

_NON_EMPTY_CASE_FIELDS = {"title", "dimension", "priority", "steps", "expectations"}
_VALID_DIMENSIONS = {"functional", "ux", "unit", "security", "integration"}
_VALID_PRIORITIES = {"P0", "P1", "P2", "P3"}

_TRACE_SCHEMA = {
    "type": "object",
    "description": "资产溯源信息：至少填写 code_refs / api_endpoints / db_tables / doc_refs 之一，且源码路径和库表名必须真实存在。",
    "properties": {
        "code_refs": {"type": "array", "items": {"type": "string"}},
        "api_endpoints": {"type": "array", "items": {"type": "string"}},
        "db_tables": {"type": "array", "items": {"type": "string"}},
        "doc_refs": {"type": "array", "items": {"type": "string"}},
    },
}

_EXPECTATION_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "check": {"type": "string"},
        "text": {"type": "string"},
        "key_values": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["id", "check", "text"],
}


# ---------------------------------------------------------------- 实时事件总线（SSE）


class EventBus:
    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue[dict[str, Any]]]] = defaultdict(list)

    def publish(self, channel: str, event: dict[str, Any]) -> None:
        payload = {"ts": datetime.now(UTC).isoformat(), **event}
        for q in list(self._queues.get(channel, [])):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def subscribe(self, channel: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._queues[channel].append(q)
        return q

    def unsubscribe(self, channel: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        if channel in self._queues and q in self._queues[channel]:
            self._queues[channel].remove(q)


event_bus = EventBus()
_SUPPRESSED_STDOUT_TASK_IDS: set[str] = set()


def emit_task_event(
    task_id: str, kind: str, message: str, data: dict[str, Any] | None = None, *, db: Session | None = None
) -> None:
    ev = {"type": kind, "message": message, "data": data or {}, "ts": datetime.now(UTC).isoformat()}
    event_bus.publish(f"task:{task_id}", ev)
    if os.environ.get("AQA_WORKER_STDOUT_EVENTS") == "1" and task_id not in _SUPPRESSED_STDOUT_TASK_IDS:
        print(f"@@AQA_EVENT@@{json.dumps(ev, ensure_ascii=False)}", flush=True)
    if db is not None:
        row = db.get(AgentTaskRow, task_id)
        if row:
            events = list(row.events or [])
            events.append(ev)
            row.events = events[-500:]
        return
    with session_scope() as s:
        row = s.get(AgentTaskRow, task_id)
        if row:
            events = list(row.events or [])
            events.append(ev)
            row.events = events[-500:]


def _set_task_model(task_id: str, alias: str) -> None:
    if not alias:
        return
    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if row:
            row.model = alias


def _build_agent_telemetry(
    runs: list[tuple[str, AgentResult]],
    skills: list[str] | None = None,
    context_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not runs:
        return {}
    first = runs[0][1]
    tool_calls: dict[str, int] = {}
    total_turns = 0
    duration_ms = 0
    duration_api_ms = 0
    in_tok = 0
    out_tok = 0
    cache_read = 0
    cache_create = 0
    guard_denials = 0
    cost_sum = 0.0
    has_cost = False
    sub_agents: list[dict[str, Any]] = []
    final_summary = ""

    resolved_manifest = context_manifest
    if resolved_manifest is None:
        for _, res in runs:
            cm = getattr(res, "context_manifest", None)
            if cm:
                resolved_manifest = cm
                break

    for lbl, res in runs:
        u = _extract_usage_counts(res.usage)
        total_turns += res.num_turns
        duration_ms += res.duration_ms
        duration_api_ms += res.duration_api_ms
        in_tok += u["input_tokens"]
        out_tok += u["output_tokens"]
        cache_read += u["cache_read_input_tokens"]
        cache_create += u["cache_creation_input_tokens"]
        guard_denials += len(res.guard_denials)
        if res.total_cost_usd is not None:
            cost_sum += float(res.total_cost_usd)
            has_cost = True
        for k, v in (res.tool_calls or {}).items():
            tool_calls[k] = tool_calls.get(k, 0) + int(v or 0)
        if res.result_text:
            final_summary = res.result_text[:3000]
        sub_agents.append(
            {
                "label": lbl,
                "status": res.status,
                "num_turns": res.num_turns,
                "duration_ms": res.duration_ms,
                "input_tokens": u["input_tokens"],
                "output_tokens": u["output_tokens"],
                "total_tokens": u["total_tokens"],
                "tool_calls": dict(res.tool_calls or {}),
                "summary": (res.result_text or "")[:800],
            }
        )

    total_tokens = in_tok + out_tok + cache_read + cache_create
    return {
        "model_alias": first.model,
        "upstream_model": first.upstream_model,
        "provider": first.provider,
        "protocol": first.protocol,
        "total_turns": total_turns,
        "duration_ms": duration_ms,
        "duration_api_ms": duration_api_ms,
        "total_cost_usd": round(cost_sum, 6) if has_cost else None,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_create,
        "total_tokens": total_tokens,
        "tool_calls": tool_calls,
        "total_tool_calls": sum(tool_calls.values()),
        "guard_denials_count": guard_denials,
        "skills": list(skills or []),
        "final_summary": final_summary,
        "sub_agents": sub_agents,
        "context_manifest": resolved_manifest,
    }


# ---------------------------------------------------------------- Trace 精确匹配（供 select-by-diff & webhook 复用）


def _strip_repo_prefix(raw: str) -> str:
    s = raw.strip().replace("\\", "/")
    if ":" in s and not re.match(r"^[A-Za-z]:/", s):
        return s.split(":", 1)[1].lstrip("./")
    return s.lstrip("./")


def _strip_line_suffix(raw: str) -> str:
    return re.sub(r"(?:#L?\d+(?:-L?\d+)?|:L?\d+(?:-L?\d+)?)$", "", raw.strip())


def match_case_trace(trace: dict[str, Any] | None, changed_files: list[str]) -> dict[str, list[str]]:
    """对比资产 trace（code_refs / api_endpoints / db_tables）与 Git 改动文件清单，返回精确/后缀命中明细。"""
    hits: dict[str, list[str]] = {"code_refs": [], "api_endpoints": [], "db_tables": []}
    if not isinstance(trace, dict) or not changed_files:
        return hits

    changed_paths: set[str] = set()
    changed_norm_underscore: list[str] = []
    for raw_f in changed_files:
        norm = raw_f.strip().replace("\\", "/").lstrip("./")
        if not norm:
            continue
        no_repo = _strip_repo_prefix(norm)
        for cand in (norm.lower(), no_repo.lower()):
            if cand:
                changed_paths.add(cand)
                changed_norm_underscore.append(cand.replace("-", "_"))

    if not changed_paths:
        return hits

    # 1. code_refs 精确或路径边界后缀匹配
    raw_code_refs = trace.get("code_refs") or trace.get("code") or []
    if isinstance(raw_code_refs, str):
        raw_code_refs = [raw_code_refs]
    for ref in raw_code_refs:
        ref_str = str(ref or "").strip()
        if not ref_str:
            continue
        cleaned = _strip_line_suffix(ref_str).replace("\\", "/")
        ref_full = cleaned.lstrip("./").lower()
        ref_no_repo = _strip_repo_prefix(cleaned).lower()
        matched = False
        for r_cand in (ref_full, ref_no_repo):
            if not r_cand:
                continue
            for cp in changed_paths:
                if r_cand == cp or cp.endswith("/" + r_cand) or r_cand.endswith("/" + cp):
                    matched = True
                    break
            if matched:
                break
        if matched and ref_str not in hits["code_refs"]:
            hits["code_refs"].append(ref_str)

    # 2. api_endpoints 路径段匹配
    raw_apis = trace.get("api_endpoints") or []
    if isinstance(raw_apis, str):
        raw_apis = [raw_apis]
    for ep in raw_apis:
        ep_str = str(ep or "").strip()
        if not ep_str:
            continue
        ep_path = re.sub(r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+", "", ep_str, flags=re.IGNORECASE)
        ep_path = ep_path.split("?", 1)[0].strip().lower()
        segs = [
            seg.replace("-", "_")
            for seg in ep_path.strip("/").split("/")
            if seg and not seg.startswith(("{", ":")) and len(seg) >= 3 and seg not in _TRACE_GENERIC_ENDPOINT_SEGMENTS
        ]
        if ep_str not in hits["api_endpoints"] and any(
            re.search(rf"(?:^|[/._-]){re.escape(seg)}(?:$|[/._-])", cp_u)
            for seg in segs
            for cp_u in changed_norm_underscore
        ):
            hits["api_endpoints"].append(ep_str)

    # 3. db_tables 库表名精确边界匹配
    raw_tables = trace.get("db_tables") or []
    if isinstance(raw_tables, str):
        raw_tables = [raw_tables]
    for tbl in raw_tables:
        tbl_str = str(tbl or "").strip()
        if not tbl_str:
            continue
        t_low = tbl_str.lower()
        t_core = re.sub(r"^(t|tb|tbl)_", "", t_low)
        cands = [c for c in {t_low, t_core} if len(c) >= 3]
        if tbl_str not in hits["db_tables"] and any(
            re.search(rf"(?:^|[/._-]){re.escape(cand)}(?:$|[/._-])", cp)
            for cand in cands
            for cp in changed_paths
        ):
            hits["db_tables"].append(tbl_str)

    return hits


# ---------------------------------------------------------------- DB <-> Runtime 配置桥接


def expectation_hash(expectations: list[dict[str, Any]]) -> str:
    raw = json.dumps(sorted(expectations, key=lambda e: e.get("id", "")), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def db_to_project_config(db: Session, project_id: str) -> tuple[ProjectConfig, dict[str, str]]:
    """把数据库中的项目/多端/多账号/只读库转换为运行期 ProjectConfig，并返回需注入执行子进程的 DSN 环境变量。"""
    proj = db.get(ProjectRow, project_id)
    if not proj:
        raise KeyError(f"项目不存在: {project_id}")

    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    accounts = db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
    dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id)).all()

    rewrite_host = os.environ.get("AQA_REWRITE_LOCALHOST", "").strip()

    def _rw_url(u: str) -> str:
        if not rewrite_host:
            return u
        return (
            u.replace("://127.0.0.1", f"://{rewrite_host}")
            .replace("://localhost", f"://{rewrite_host}")
            .replace("@127.0.0.1", f"@{rewrite_host}")
            .replace("@localhost", f"@{rewrite_host}")
        )

    base_urls = {s.code: _rw_url(s.base_url) for s in surfaces if s.base_url}
    if not base_urls:
        base_urls = {"api": _rw_url("http://127.0.0.1:9000")}

    repos: list[RepoConfig] = []
    for item in collect_project_repos(db, project_id):
        if item["local_path"]:
            repos.append(
                RepoConfig(
                    name=item["name"],
                    path=Path(item["local_path"]),
                    docs_dir=item["docs_dir"] or "docs",
                    git_url=item["git_url"] or None,
                )
            )

    extra_env: dict[str, str] = {}
    db_cfgs: dict[str, DatabaseConfig] = {}
    for d in dbs:
        env_key = db_env_key(d)
        resolved_dsn = build_database_dsn(d)
        if resolved_dsn:
            extra_env[env_key] = _rw_url(resolved_dsn)
        db_cfgs[d.name] = DatabaseConfig(dsn_env=env_key, description=d.description, max_rows=d.max_rows)

    auth_raw = proj.default_auth or {}
    auth_cfg = AuthConfig(
        strategy=auth_raw.get("strategy", "ai_auto"),
        plugin=auth_raw.get("plugin"),
        options=auth_raw.get("options") or {},
    )
    acc_models = [
        Account(
            alias=a.alias,
            role=a.role,
            surface=a.surface_code,
            description=a.description,
            auth_override=a.auth_override,
            attributes=a.attributes or {},
            credentials=a.credentials_encrypted or {},
        )
        for a in accounts
    ]
    allowed_hosts = list(proj.allowed_hosts or [])
    if rewrite_host and rewrite_host not in allowed_hosts:
        allowed_hosts.append(rewrite_host)
    cfg = ProjectConfig(
        id=proj.id,
        code=proj.code,
        name=proj.name,
        description=proj.description,
        repos=repos,
        environment=EnvironmentConfig(
            base_urls=base_urls,
            allowed_hosts=allowed_hosts,
            data_prefix=proj.data_prefix or "[AQA-TEST]",
            default_headers=proj.default_headers or {},
            timeout_s=proj.timeout_s or 20.0,
        ),
        databases=db_cfgs,
        auth=auth_cfg,
        accounts=acc_models,
    )
    return cfg, extra_env


_VALID_CHECK_KINDS = {"api", "ui", "db", "permission"}
_VALID_PRIORITIES = {"P0", "P1", "P2", "P3"}


def _normalize_check_kind(raw: Any) -> str:
    val = str(raw or "api").strip().lower()
    if val in _VALID_CHECK_KINDS:
        return val
    if any(k in val for k in ("ui", "page", "dom", "front", "web", "h5", "visual", "browser", "toast", "img")):
        return "ui"
    if any(k in val for k in ("db", "sql", "database", "table", "row", "storage")):
        return "db"
    if any(k in val for k in ("perm", "auth", "role", "sec", "bola", "bfla", "idor", "acl", "priv")):
        return "permission"
    return "api"


def _normalize_expectation(raw: Any, idx: int) -> Expectation:
    if isinstance(raw, Expectation):
        return raw
    d = dict(raw) if isinstance(raw, dict) else {"text": str(raw)}
    exp_id = str(d.get("id") or f"E{idx}").strip() or f"E{idx}"
    check_kind = _normalize_check_kind(d.get("check"))
    text = str(d.get("text") or d.get("expected") or d.get("description") or "满足预期").strip() or "满足预期"
    raw_kvs = d.get("key_values")
    if isinstance(raw_kvs, list):
        kvs = [str(x) for x in raw_kvs if str(x).strip()]
    elif raw_kvs is not None and str(raw_kvs).strip():
        kvs = [str(raw_kvs).strip()]
    else:
        kvs = []
    return Expectation(id=exp_id, check=check_kind, text=text, key_values=kvs)  # type: ignore[arg-type]


def _case_to_test_point(tc: TestCaseRow) -> TestPoint:
    raw_exps = tc.expectations or [{"id": "E1", "check": "api", "text": "满足预期"}]
    seen_ids: set[str] = set()
    norm_exps: list[Expectation] = []
    for idx, item in enumerate(raw_exps, 1):
        exp = _normalize_expectation(item, idx)
        if exp.id in seen_ids:
            exp = exp.model_copy(update={"id": f"E{len(seen_ids) + 1}"})
        seen_ids.add(exp.id)
        norm_exps.append(exp)
    raw_kinds = tc.kinds or ["api"]
    norm_kinds = list(dict.fromkeys(_normalize_check_kind(k) for k in raw_kinds)) or ["api"]
    prio = str(tc.priority or "P1").upper()
    if prio not in _VALID_PRIORITIES:
        prio = "P1"
    return TestPoint(
        id=tc.code,
        project=tc.project_id,
        version=tc.version or 1,
        title=tc.title,
        feature=tc.module or "未分类",
        priority=prio,  # type: ignore[arg-type]
        kinds=norm_kinds,  # type: ignore[arg-type]
        actor=tc.actor or "default",
        preconditions=tc.preconditions or [],
        steps=tc.steps or ["执行用例"],
        expectations=norm_exps,
        locked_hash=tc.locked_hash,
    )


def _next_code(db: Session, model_cls: Any, project_id: str, prefix: str) -> str:
    rows = db.scalars(select(model_cls.code).where(model_cls.project_id == project_id)).all()
    nums = [0]
    for code in rows:
        m = re.search(r"(\d+)$", str(code or ""))
        if m:
            nums.append(int(m.group(1)))
    return f"{prefix}-{max(nums) + 1:04d}"


def _run_pytest_with_project_cfg(
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    project_id: str,
    files: list[Path],
    kind: str,
    *,
    task_id: str | None = None,
) -> Any:
    """将数据库项目配置物化到临时目录后运行隔离 pytest，直接透传 config_dir_override/extra_env，不篡改全局 os.environ。"""
    with tempfile.TemporaryDirectory(prefix="aqa-proj-") as tmp:
        tmp_cfg_dir = Path(tmp) / "config"
        pdir = tmp_cfg_dir / "projects" / project_id
        pdir.mkdir(parents=True, exist_ok=True)
        cfg_copy = cfg.model_copy(deep=True)
        if cfg_copy.auth.plugin and not Path(cfg_copy.auth.plugin).is_absolute():
            from aqa.config import aqa_home

            candidate = aqa_home() / cfg_copy.auth.plugin
            if candidate.exists():
                cfg_copy.auth.plugin = str(candidate)
        (pdir / "project.yaml").write_text(
            yaml.safe_dump(cfg_copy.model_dump(mode="json", exclude={"config_path"}), allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        safe_kind = kind if kind in ("script_trial", "regression", "repro") else "script_trial"
        return run_pytest(
            project_id,
            files,
            kind=safe_kind,
            task_id=task_id,
            config_dir_override=tmp_cfg_dir,
            extra_env=extra_env,
        )


def _run_pytest_locked(
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    project_id: str,
    files: list[Path],
    kind: str,
    *,
    actor: str | None = None,
    task_id: str | None = None,
) -> Any:
    with actor_session_lock(project_id, actor):
        return _run_pytest_with_project_cfg(cfg, extra_env, project_id, files, kind, task_id=task_id)


def _copy_run_evidence(project_id: str, run_id: str, workdir: Path) -> Path:
    src_dir = Store(project_id).run_dir(run_id)
    dst_dir = workdir / "evidence" / run_id
    if src_dir.exists():
        dst_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
    return dst_dir


def _src_hash(src: str) -> str:
    return hashlib.sha256(src.strip().encode("utf-8")).hexdigest()


def _text(payload: Any, is_error: bool = False) -> dict[str, Any]:
    txt = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": txt}]}
    if is_error:
        out["is_error"] = True
    return out


def _validate_trace_if_needed(
    trace: Any,
    *,
    has_trace_key: bool,
    repo_paths: list[Path],
    valid_db_tables: set[str],
    require_when_provided: bool = True,
) -> list[str]:
    if not repo_paths and not valid_db_tables:
        return []
    if not has_trace_key or trace is None:
        return []
    if not isinstance(trace, dict):
        return ["trace 必须是对象，包含 code_refs / api_endpoints / db_tables / doc_refs"]
    return verify_asset_trace(
        trace,
        repo_paths=repo_paths,
        valid_db_tables=valid_db_tables or None,
        require_non_empty=require_when_provided,
    )


_DEFECT_SEV_RANK = {"critical": 4, "major": 3, "minor": 2, "trivial": 1}

_DEFECT_GENERIC_ANCHORS = {
    "/",
    "/api",
    "/rest",
    "/v1",
    "/v2",
    "/v3",
    "/api/v1",
    "/api/v2",
    "/api/v3",
    "/rest/v1",
    "/rest/v2",
    "/rest/v3",
    "/rest/user",
    "/rest/admin",
    "/api/auth",
    "/api/v1/auth",
}

_DEFECT_NON_API_PATH_PREFIXES = (
    "/docs/",
    "/requirements/",
    "/rules/",
    "/specs/",
    "/tests/",
    "/static/",
    "/assets/",
    "/public/",
    "/dist/",
    "/build/",
)

_DEFECT_AUTH_SETUP_ENDPOINTS = {
    "/rest/user/login",
    "/api/login",
    "/auth/login",
    "/api/auth/login",
    "/api/users/login",
    "/oauth/token",
    "/api/token",
}

_DEFECT_GENERIC_SOURCE_FILE_STEMS = {
    "server",
    "app",
    "application",
    "index",
    "main",
    "routes",
    "router",
    "urls",
    "wsgi",
    "asgi",
    "manage",
    "bootstrap",
    "startup",
    "program",
    "init",
    "__init__",
    "config",
    "settings",
    "constants",
    "types",
    "interfaces",
    "schemas",
    "utils",
    "util",
    "helpers",
    "helper",
    "common",
    "shared",
    "base",
    "middleware",
    "middlewares",
    "logger",
    "logging",
    "db",
    "database",
    "client",
}

_DEFECT_HANDLER_DIRS = {
    "routes",
    "routers",
    "controllers",
    "handlers",
    "endpoints",
    "views",
    "pages",
    "resources",
}

_DEFECT_SHARED_INFRA_DIRS = {
    "lib",
    "libs",
    "models",
    "model",
    "entities",
    "entity",
    "middleware",
    "middlewares",
    "utils",
    "util",
    "helpers",
    "helper",
    "common",
    "shared",
    "core",
    "config",
    "configs",
    "data",
    "db",
}

_DEFECT_VENDOR_PATH_SEGMENTS = (
    "node_modules/",
    "site-packages/",
    "dist-packages/",
    ".venv/",
    "venv/",
    "vendor/",
)

_DEFECT_OS_PATH_PREFIXES = (
    "/users/",
    "/home/",
    "/var/",
    "/tmp/",
    "/etc/",
    "/usr/",
    "/opt/",
    "/private/",
    "/library/",
    "/system/",
    "/applications/",
    "/volumes/",
    "/evidence/",
    "/screenshots/",
)

_DEFECT_STATIC_ASSET_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".woff",
    ".woff2",
    ".ttf",
    ".map",
    ".jsonl",
    ".zip",
    ".log",
    ".pdf",
    ".txt",
    ".har",
)

_DEFECT_SOURCE_FILE_EXTS = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".java",
    ".go",
    ".rb",
    ".php",
    ".cs",
    ".rs",
    ".vue",
    ".kt",
    ".scala",
)

_RE_DEFECT_URL = re.compile(r"https?://[^\s\"'`<>()\[\]{},;，；（）【】]+", re.IGNORECASE)
_RE_DEFECT_HASH_ROUTE = re.compile(r"(?:#|/#)(/[a-zA-Z0-9_\-./:{}<>]+)")
_RE_DEFECT_API_PATH = re.compile(r"(?<![a-zA-Z0-9_.-])(/[a-zA-Z0-9_\-.:{}<>]+(?:/[a-zA-Z0-9_\-.:{}<>]+)*)")
_RE_DEFECT_SOURCE_FILE = re.compile(
    r"(?<![a-zA-Z0-9_.-])([a-zA-Z0-9_.\-]+(?:/[a-zA-Z0-9_.\-]+)*\.(?:py|ts|tsx|js|jsx|mjs|cjs|java|go|rb|php|cs|rs|vue|kt|scala))"
    r"(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)?",
    re.IGNORECASE,
)
_RE_DEFECT_UUID_SEG = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_RE_DEFECT_HEX24_SEG = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
_RE_DEFECT_PARAM_SEG = re.compile(r"^(?:\{[^/}]+\}|:[a-zA-Z_][a-zA-Z0-9_]*|<[^/>]+>|\d+)$")
_RE_DEFECT_HTTP_500 = re.compile(r"(?<![0-9])500(?![0-9]|ms|元|块|px)", re.IGNORECASE)

_DEFECT_BUCKET_RULES: list[tuple[str, tuple[str, ...]]] = [
    (
        "auth_idor",
        (
            "越权",
            "idor",
            "bola",
            "bfla",
            "bopla",
            "未授权",
            "mass assignment",
            "角色",
            "权限",
            "鉴权",
            "水平越权",
            "垂直越权",
            "跨用户",
            "他人",
            "unauthorized",
            "unauthenticated",
            "privilege",
        ),
    ),
    (
        "amount_balance",
        (
            "负金额",
            "负数",
            "负数量",
            "负值",
            "余额",
            "价格",
            "折扣",
            "优惠券",
            "库存",
            "对账",
            "金额",
            "wallet",
            "coupon",
            "payback",
            "negative",
            "quantity",
            "balance",
            "discount",
            "price",
            "overdraft",
            "超卖",
        ),
    ),
    (
        "server_500",
        (
            "sqlite_error",
            "unhandled",
            "异常",
            "堆栈",
            "traceback",
            "internal server error",
            "http 500",
            "status 500",
            "status=500",
            "502",
            "503",
        ),
    ),
    (
        "state_logic",
        (
            "状态流转",
            "幂等",
            "并发",
            "竞态",
            "会员升级",
            "deluxe",
            "race",
            "idempoten",
            "toctou",
            "重复提交",
            "重复下单",
            "状态机",
            "membership",
        ),
    ),
    (
        "ui_ux",
        (
            "白屏",
            "控制台报错",
            "破图",
            "溢出",
            "hydration",
            "console error",
            "console_error",
            "pageerror",
            "broken image",
            "布局错乱",
        ),
    ),
]


def _normalize_api_or_route_anchor(raw: str) -> str | None:
    s = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】")
    if not s:
        return None
    s = s.split("?", 1)[0]
    if "#" in s:
        before_hash, after_hash = s.split("#", 1)
        s = after_hash if after_hash.startswith("/") else before_hash
    s = s.strip().rstrip("/")
    if not s.startswith("/"):
        return None
    low = s.lower()
    if any(low.startswith(pref) for pref in _DEFECT_OS_PATH_PREFIXES):
        return None
    if any(low.startswith(pref) for pref in _DEFECT_NON_API_PATH_PREFIXES):
        return None
    if any(seg in low for seg in _DEFECT_VENDOR_PATH_SEGMENTS):
        return None
    low_no_line = re.sub(r"(?::\d+(?:[-:]\d+)?|#l\d+(?:-l?\d+)?)$", "", low)
    if any(low_no_line.endswith(ext) for ext in _DEFECT_STATIC_ASSET_EXTS):
        return None
    if any(low_no_line.endswith(ext) for ext in _DEFECT_SOURCE_FILE_EXTS):
        return None
    parts: list[str] = []
    for seg in low.split("/"):
        if not seg:
            continue
        if _RE_DEFECT_PARAM_SEG.match(seg) or _RE_DEFECT_UUID_SEG.match(seg) or _RE_DEFECT_HEX24_SEG.match(seg):
            parts.append("{id}")
        else:
            parts.append(seg)
    if len(parts) < 2:
        return None
    if not any(p not in ("api", "rest", "v1", "v2", "v3", "{id}") for p in parts):
        return None
    norm = "/" + "/".join(parts)
    if len(norm) < 6 or norm in _DEFECT_GENERIC_ANCHORS:
        return None
    return norm


def _normalize_source_file_anchor(raw: str) -> str | None:
    s = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】")
    if not s:
        return None
    s = re.sub(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)$", "", s, flags=re.IGNORECASE)
    s = s.split("?", 1)[0].split("#", 1)[0].strip()
    s = s.removeprefix("./")
    low = s.lower().lstrip("/")
    if not low or len(low) < 6:
        return None
    if any(low.startswith(pref.lstrip("/")) for pref in _DEFECT_OS_PATH_PREFIXES):
        return None
    if any(seg in low for seg in _DEFECT_VENDOR_PATH_SEGMENTS):
        return None
    if low.startswith(("evidence/", "tests/")):
        return None
    base = low.rsplit("/", 1)[-1]
    if (
        base.startswith("test_")
        or base == "conftest.py"
        or ".test." in base
        or ".spec." in base
        or base.endswith(("_test.py", "_test.go", "_test.ts", "_test.js"))
    ):
        return None
    if not any(low.endswith(ext) for ext in _DEFECT_SOURCE_FILE_EXTS):
        return None
    stem = base.split(".", 1)[0]
    if stem in _DEFECT_GENERIC_SOURCE_FILE_STEMS:
        return None
    return low


def _is_shared_infra_file(anchor: str) -> bool:
    parts = [p for p in (anchor or "").lower().split("/") if p]
    if len(parts) <= 1:
        return False
    dir_parts = parts[:-1]
    if any(seg in _DEFECT_HANDLER_DIRS for seg in dir_parts):
        return False
    return any(seg in _DEFECT_SHARED_INFRA_DIRS for seg in dir_parts)


def _effective_endpoint_anchors(anchors: set[str]) -> set[str]:
    eps = {a for a in anchors if a.startswith("/")}
    non_setup = eps - _DEFECT_AUTH_SETUP_ENDPOINTS
    return non_setup if non_setup else eps


_DEFECT_SEMANTIC_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "not",
    "api",
    "rest",
    "http",
    "https",
    "get",
    "post",
    "put",
    "delete",
    "patch",
    "error",
    "bug",
    "issue",
    "spec",
    "conflict",
    "req",
    "res",
    "body",
    "status",
    "code",
    "return",
    "returns",
    "server",
    "client",
    "user",
    "users",
    "data",
    "route",
    "routes",
    "endpoint",
    "file",
    "line",
    "check",
    "missing",
    "接口",
    "源码",
    "需求",
    "冲突",
    "校验",
    "缺失",
    "未校",
    "返回",
    "缺陷",
    "风险",
    "异常",
    "漏洞",
    "问题",
    "实现",
    "逻辑",
    "导致",
    "可能",
    "直接",
    "进行",
    "没有",
    "存在",
    "行为",
    "预期",
    "实际",
    "使用",
    "缺少",
    "发现",
    "探索",
}


def _defect_semantic_tokens(text: str) -> set[str]:
    low = (text or "").lower()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z][a-z0-9_]{2,}", low):
        if w not in _DEFECT_SEMANTIC_STOPWORDS:
            tokens.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        for i in range(len(seg) - 1):
            bg = seg[i : i + 2]
            if bg not in _DEFECT_SEMANTIC_STOPWORDS:
                tokens.add(bg)
    return tokens


def _semantic_token_overlap_count(text_a: str, text_b: str) -> int:
    ta = _defect_semantic_tokens(text_a)
    tb = _defect_semantic_tokens(text_b)
    if not ta or not tb:
        return 0
    return len(ta & tb)


def _keyword_matches_text(kw: str, text: str) -> bool:
    if kw.isascii() and kw.replace("_", "").isalnum():
        if kw == "idempoten":
            return re.search(r"(?<![a-z])idempoten", text) is not None
        return re.search(rf"(?<![a-z]){re.escape(kw)}(?![a-z])", text) is not None
    return kw in text


def _score_defect_bucket(text: str) -> str | None:
    low = (text or "").lower()
    if not low.strip():
        return None
    best_bucket: str | None = None
    best_score = 0
    for bucket, keywords in _DEFECT_BUCKET_RULES:
        score = sum(1 for kw in keywords if _keyword_matches_text(kw, low))
        if bucket == "server_500" and _RE_DEFECT_HTTP_500.search(low):
            score += 1
        if score > best_score:
            best_score = score
            best_bucket = bucket
    return best_bucket


def _extract_defect_root_signature(
    title: str,
    defect_type: str,
    steps: list[Any],
    actual: str,
    root_cause: str,
    evidence: list[str],
    trace: dict[str, Any] | None = None,
) -> tuple[set[str], str]:
    """提取缺陷的标准化根因锚点集合（API 路径 / 前端路由 / 源码文件）及粗粒度根因桶。"""
    anchors: set[str] = set()
    chunks: list[str] = [title or "", defect_type or "", actual or "", root_cause or ""]
    steps_parts = [str(s) for s in (steps or []) if s]
    ev_parts = [str(e) for e in (evidence or []) if e]
    anchor_ev_parts = [
        e for e in ev_parts if not e.strip().lower().startswith(("doc:", "rule:", "req:", "requirement:"))
    ]
    chunks.extend(steps_parts)
    chunks.extend(anchor_ev_parts)

    if isinstance(trace, dict):
        for key in ("api_endpoints", "code_refs"):
            vals = trace.get(key)
            if isinstance(vals, list):
                chunks.extend(str(v) for v in vals if v)
            elif isinstance(vals, str) and vals.strip():
                chunks.append(vals)

    for chunk in chunks:
        if not chunk:
            continue
        # 1. Strip scheme/host from full URLs first so host segments do not pollute relative parsing
        def _consume_url(m: re.Match[str]) -> str:
            raw_u = m.group(0).rstrip(".,;:)]}'\"")
            parsed = urlsplit(raw_u)
            if parsed.path:
                a = _normalize_api_or_route_anchor(parsed.path)
                if a:
                    anchors.add(a)
            if parsed.fragment and parsed.fragment.startswith("/"):
                fa = _normalize_api_or_route_anchor(parsed.fragment)
                if fa:
                    anchors.add(fa)
            return " "

        cleaned = _RE_DEFECT_URL.sub(_consume_url, chunk)

        # 2. Hash routes such as /#/administration or #/basket/6
        for hm in _RE_DEFECT_HASH_ROUTE.finditer(cleaned):
            ha = _normalize_api_or_route_anchor(hm.group(1))
            if ha:
                anchors.add(ha)

        # 3. API / frontend route paths
        for pm in _RE_DEFECT_API_PATH.finditer(cleaned):
            pa = _normalize_api_or_route_anchor(pm.group(1))
            if pa:
                anchors.add(pa)

        # 4. Source file references (e.g., routes/order.ts#L12, src/controllers/basket.py:42)
        for sm in _RE_DEFECT_SOURCE_FILE.finditer(cleaned):
            sa = _normalize_source_file_anchor(sm.group(1))
            if sa:
                anchors.add(sa)

    bucket = (
        _score_defect_bucket(f"{title or ''} {defect_type or ''}")
        or _score_defect_bucket(f"{root_cause or ''} {actual or ''}")
        or _score_defect_bucket(f"{' '.join(steps_parts)} {' '.join(ev_parts)}")
        or "general"
    )
    return anchors, bucket


def _find_cross_stage_duplicate_defect(
    db: Session,
    project_id: str,
    version_id: str | None,
    anchors: set[str],
    bucket: str,
    norm_title: str,
    *,
    incoming_source_kind: str = "",
) -> DefectRow | None:
    """跨阶段根因去重检索：规范化标题精确命中，或同具体端点/业务模块锚点 + 兼容根因桶命中（严禁不同端点/泛型文件误归并）。"""
    stmt = (
        select(DefectRow)
        .where(
            DefectRow.project_id == project_id,
            DefectRow.status.notin_(("closed", "rejected_fp")),
        )
        .order_by(DefectRow.created_at.asc())
    )
    if version_id:
        stmt = stmt.where(DefectRow.version_id == version_id)
    existing_rows = db.scalars(stmt).all()
    if not existing_rows:
        return None

    clean_norm_title = re.sub(r"\s+", " ", (norm_title or "").strip().lower())
    if clean_norm_title:
        for row in existing_rows:
            if re.sub(r"\s+", " ", (row.title or "").strip().lower()) == clean_norm_title:
                return row

    if not anchors:
        return None

    tc_ids = [r.test_case_id for r in existing_rows if r.test_case_id]
    tc_traces: dict[str, dict[str, Any]] = {}
    if tc_ids:
        for tc in db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(tc_ids))).all():
            if isinstance(tc.trace, dict):
                tc_traces[tc.id] = tc.trace

    in_eff_ep = _effective_endpoint_anchors(anchors)
    in_files = {a for a in anchors if not a.startswith("/")}
    in_spec_files = {f for f in in_files if not _is_shared_infra_file(f)}
    in_infra_files = in_files - in_spec_files

    best_spec_fallback: DefectRow | None = None
    for row in existing_rows:
        ex_anchors, ex_bucket = _extract_defect_root_signature(
            row.title or "",
            row.defect_type or "",
            list(row.steps or []),
            row.actual or "",
            row.root_cause or "",
            list(row.evidence or []),
            trace=tc_traces.get(row.test_case_id or ""),
        )
        ex_eff_ep = _effective_endpoint_anchors(ex_anchors)
        ex_files = {a for a in ex_anchors if not a.startswith("/")}
        ex_spec_files = {f for f in ex_files if not _is_shared_infra_file(f)}
        ex_infra_files = ex_files - ex_spec_files

        # Hard veto 1: both defects name concrete API endpoints and they are completely disjoint.
        if in_eff_ep and ex_eff_ep and not (in_eff_ep & ex_eff_ep):
            continue

        shared_ep = in_eff_ep & ex_eff_ep
        shared_spec_files = in_spec_files & ex_spec_files
        shared_infra_files = in_infra_files & ex_infra_files

        # Hard veto 2: require a shared specific endpoint or module/route file; shared infra files
        # (e.g. lib/insecurity.ts, models/user.ts) only qualify when neither defect has any endpoint
        # or specific route file AND both share bucket + meaningful title overlap.
        if not (shared_ep or shared_spec_files):
            if not shared_infra_files or in_eff_ep or ex_eff_ep or in_spec_files or ex_spec_files:
                continue
            if bucket != ex_bucket:
                continue
            if _semantic_token_overlap_count(norm_title, row.title or "") < 2:
                continue

        row_is_spec = (row.source_kind or "") == "spec_conflict"
        inc_is_spec = (incoming_source_kind or "") == "spec_conflict"
        both_spec = row_is_spec and inc_is_spec
        is_spec_vs_dynamic = row_is_spec != inc_is_spec

        if bucket == ex_bucket:
            if both_spec:
                if bucket == "general":
                    if _semantic_token_overlap_count(norm_title, row.title or "") >= 2:
                        return row
                    continue
                if shared_ep or _semantic_token_overlap_count(norm_title, row.title or "") >= 1:
                    return row
                continue
            if (
                bucket == "general"
                and not shared_ep
                and _semantic_token_overlap_count(norm_title, f"{row.title or ''} {row.actual or ''}") < 2
            ):
                continue
            return row

        # Cross-stage upgrade fallback ONLY between static spec_conflict and dynamic verification,
        # NEVER between two spec_conflicts or two conflicting concrete buckets.
        if (
            is_spec_vs_dynamic
            and (bucket == "general" or ex_bucket == "general")
            and best_spec_fallback is None
            and (
                shared_ep
                or _semantic_token_overlap_count(norm_title, f"{row.title or ''} {row.actual or ''}") >= 2
            )
        ):
            best_spec_fallback = row

    return best_spec_fallback


def _merge_into_existing_defect(
    existing: DefectRow,
    *,
    severity: str,
    defect_type: str,
    auto_confirm: bool,
    steps: list[Any],
    expected: str,
    actual: str,
    root_cause: str,
    evidence: list[str],
    repro_count: int,
    repro_total: int,
    source_kind: str,
    created_by: dict[str, Any],
    requirement_id: str | None = None,
    test_case_id: str | None = None,
    source_run_id: str | None = None,
) -> DefectRow:
    """将跨阶段命中的同根因缺陷合并升级至已有 DefectRow，保留静/动态双证并记录 merged_sources。"""
    prev_source_kind = existing.source_kind or ""
    if source_run_id:
        existing.source_run_id = source_run_id
    if test_case_id and not existing.test_case_id:
        existing.test_case_id = test_case_id
    if requirement_id and not existing.requirement_id:
        existing.requirement_id = requirement_id
    if _DEFECT_SEV_RANK.get(severity, 0) > _DEFECT_SEV_RANK.get(existing.severity or "", 0):
        existing.severity = severity
    if (existing.defect_type or "") in ("", "其他", "功能/接口缺陷", "需求/源码冲突") and defect_type not in (
        "",
        "其他",
        "需求/源码冲突",
    ):
        existing.defect_type = defect_type[:64]
    is_same_static_merge = prev_source_kind == "spec_conflict" and source_kind == "spec_conflict"
    if root_cause and (
        not (existing.root_cause or "").strip()
        or (not is_same_static_merge and len(root_cause) > len(existing.root_cause or ""))
    ):
        existing.root_cause = root_cause
    if actual and (not existing.actual or (prev_source_kind == "spec_conflict" and source_kind != "spec_conflict")):
        existing.actual = actual[:1200]
    if expected and not existing.expected:
        existing.expected = expected
    if steps and (
        not existing.steps
        or (
            prev_source_kind == "spec_conflict"
            and source_kind != "spec_conflict"
            and existing.steps == ["静态源码审计 / 需求对照发现冲突"]
        )
    ):
        existing.steps = list(steps)

    merged_ev = list(existing.evidence or [])
    for ev in evidence or []:
        if ev and ev not in merged_ev:
            merged_ev.append(ev)
    existing.evidence = merged_ev

    existing.repro_count = max(int(existing.repro_count or 0), int(repro_count or 0))
    existing.repro_total = max(int(existing.repro_total or 0), int(repro_total or 0))

    if prev_source_kind == "spec_conflict" and source_kind and source_kind != "spec_conflict":
        existing.source_kind = source_kind

    if auto_confirm and existing.repro_count > 0 and existing.status == "pending_confirm":
        existing.status = "open"

    cb = dict(existing.created_by or {})
    merged_sources = list(cb.get("merged_sources") or [])
    orig_tag = prev_source_kind or str(cb.get("workflow") or "")
    if orig_tag and orig_tag not in merged_sources:
        merged_sources.append(orig_tag)
    incoming_tag = source_kind or str((created_by or {}).get("workflow") or "")
    if incoming_tag and incoming_tag not in merged_sources:
        merged_sources.append(incoming_tag)
    cb["merged_sources"] = merged_sources
    existing.created_by = cb
    return existing


def _record_spec_conflict(
    *,
    task_id: str,
    project_id: str,
    workflow: str,
    model: str,
    args: dict[str, Any],
    version_id: str | None = None,
    requirement_id: str | None = None,
    collector: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """将需求-源码冲突或源码静态隐患直报为 pending_confirm 缺陷单（source_kind='spec_conflict'），并推送事件。"""
    title = str(args.get("title") or "需求与源码实现冲突").strip()[:300]
    severity = str(args.get("severity") or "major").strip().lower()
    if severity not in ("critical", "major", "minor", "trivial"):
        severity = "major"
    defect_type = str(args.get("defect_type") or args.get("conflict_type") or "需求/源码冲突").strip()[:64]
    expected = str(args.get("expected") or args.get("expected_behavior") or args.get("spec_expectation") or "").strip()
    actual = str(
        args.get("actual")
        or args.get("actual_code_behavior")
        or args.get("actual_behavior")
        or args.get("code_behavior")
        or ""
    ).strip()
    root_cause = str(
        args.get("root_cause")
        or args.get("recommendation")
        or args.get("description")
        or args.get("analysis")
        or ""
    ).strip()

    evidence: list[str] = []
    for list_key in ("evidence", "code_refs", "doc_refs"):
        raw_ev = args.get(list_key)
        if isinstance(raw_ev, str):
            sx = raw_ev.strip()
            if sx and sx not in evidence:
                evidence.append(sx)
        elif isinstance(raw_ev, list):
            for x in raw_ev:
                sx = str(x).strip()
                if sx and sx not in evidence:
                    evidence.append(sx)
    for extra_key in ("code_ref", "location", "file_path", "doc_ref"):
        val = args.get(extra_key)
        if val and str(val).strip() and str(val).strip() not in evidence:
            evidence.append(str(val).strip())

    raw_steps = args.get("steps") or args.get("repro_steps") or []
    if isinstance(raw_steps, str):
        steps = [raw_steps.strip()] if raw_steps.strip() else []
    elif isinstance(raw_steps, list):
        steps = [str(s).strip() for s in raw_steps if str(s).strip()]
    else:
        steps = []

    resolved_version_id = version_id
    with session_scope() as db:
        if not resolved_version_id:
            ver = db.scalar(
                select(VersionRow)
                .where(VersionRow.project_id == project_id, VersionRow.status == "active")
                .order_by(VersionRow.created_at.desc())
            )
            if not ver:
                ver = db.scalar(
                    select(VersionRow)
                    .where(VersionRow.project_id == project_id)
                    .order_by(VersionRow.created_at.desc())
                )
            resolved_version_id = ver.id if ver else None

        if resolved_version_id:
            norm_title = re.sub(r"\s+", " ", title.strip().lower())
            anchors, bucket = _extract_defect_root_signature(
                title, defect_type, steps, actual, root_cause, evidence
            )
            dup = _find_cross_stage_duplicate_defect(
                db,
                project_id,
                resolved_version_id,
                anchors,
                bucket,
                norm_title,
                incoming_source_kind="spec_conflict",
            )
            if dup is not None:
                _merge_into_existing_defect(
                    dup,
                    severity=severity,
                    defect_type=defect_type,
                    auto_confirm=False,
                    steps=steps,
                    expected=expected,
                    actual=actual,
                    root_cause=root_cause,
                    evidence=evidence,
                    repro_count=0,
                    repro_total=0,
                    source_kind="spec_conflict",
                    created_by={"task_id": task_id, "workflow": workflow, "model": model},
                    requirement_id=requirement_id or args.get("requirement_id"),
                )
                db.flush()
                recorded = {
                    "recorded": True,
                    "deduplicated": True,
                    "defect_id": dup.id,
                    "defect_code": dup.code,
                    "version_id": resolved_version_id,
                    "status": dup.status,
                    "source_kind": dup.source_kind,
                    "severity": dup.severity,
                    "title": dup.title,
                }
            else:
                dcode = _next_code(db, DefectRow, project_id, "DEF")
                d = DefectRow(
                    code=dcode,
                    project_id=project_id,
                    version_id=resolved_version_id,
                    requirement_id=requirement_id or args.get("requirement_id"),
                    title=title,
                    severity=severity,
                    defect_type=defect_type,
                    status="pending_confirm",
                    steps=steps or ["静态源码审计 / 需求对照发现冲突"],
                    expected=expected,
                    actual=actual,
                    root_cause=root_cause,
                    evidence=evidence,
                    repro_count=0,
                    repro_total=0,
                    source_kind="spec_conflict",
                    created_by={"task_id": task_id, "workflow": workflow, "model": model},
                )
                db.add(d)
                db.flush()
                recorded = {
                    "recorded": True,
                    "defect_id": d.id,
                    "defect_code": d.code,
                    "version_id": resolved_version_id,
                    "status": d.status,
                    "source_kind": d.source_kind,
                    "severity": severity,
                    "title": title,
                }
        else:
            recorded = {
                "recorded": True,
                "defect_id": None,
                "defect_code": None,
                "version_id": None,
                "status": "task_only",
                "source_kind": "spec_conflict",
                "severity": severity,
                "title": title,
                "expected": expected,
                "actual": actual,
                "evidence": evidence,
            }

    if collector is not None:
        collector.append(recorded)
    emit_task_event(
        task_id,
        "spec_conflict_reported",
        f"上报需求/源码冲突 {recorded.get('defect_code') or '[任务清单]'} [{severity}]：{title}",
        recorded,
    )
    return recorded


def _make_context_setup(
    *,
    project_id: str,
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    sub_task_id: str,
    task_id: str,
    workflow: str,
    model: str,
    version_id: str | None = None,
    requirement_id: str | None = None,
    evidence_run_ids: list[str] | None = None,
    evidence_dirs: dict[str, Path] | None = None,
    extra_files: dict[str, Any] | None = None,
    extra_allowed_roots: list[Path] | None = None,
    spec_conflicts: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Callable[[Path], Any], list[Any], list[Path]]:
    """构造统一的上下文物化 hook 与全员统一 MCP 工具集（含只读 DB/Git/API/UI 探针、多模态看图与冲突直报）。"""
    expected_workdir = Store(cfg.id).session_dir(sub_task_id) / "work"
    expected_workdir.mkdir(parents=True, exist_ok=True)
    ctx_state: dict[str, Any] = {
        "workdir": expected_workdir,
        "manifest": None,
        "valid_db_tables": set(),
    }

    storage_proj_dir = storage_root() / project_id
    allowed_roots: list[Path] = [r.path for r in cfg.repos if r.path]
    for p in [expected_workdir, storage_proj_dir, *(extra_allowed_roots or []), *list((evidence_dirs or {}).values())]:
        if p and p not in allowed_roots:
            allowed_roots.append(p)

    async def _prepare_workdir(actual_work: Path) -> dict[str, Any]:
        ctx_state["workdir"] = actual_work
        if actual_work not in allowed_roots:
            allowed_roots.append(actual_work)
        manifest = await asyncio.to_thread(
            ProjectContextHub.materialize_task_context,
            project_id=project_id,
            workdir=actual_work,
            version_id=version_id,
            requirement_id=requirement_id,
            evidence_run_ids=evidence_run_ids,
            evidence_dirs=evidence_dirs,
            extra_files=extra_files,
        )
        ctx_state["manifest"] = manifest
        ctx_state["valid_db_tables"] = set(manifest.get("valid_db_tables") or [])
        for raw_root in manifest.get("extra_read_roots") or []:
            rp = Path(raw_root)
            if rp not in allowed_roots:
                allowed_roots.append(rp)
        return manifest

    def _on_conflict(conflict_args: dict[str, Any]) -> dict[str, Any]:
        return _record_spec_conflict(
            task_id=task_id,
            project_id=project_id,
            workflow=workflow,
            model=model,
            args=conflict_args,
            version_id=version_id,
            requirement_id=requirement_id,
            collector=spec_conflicts,
        )

    base_tools = unified_context_tools(
        project=cfg,
        workdir=expected_workdir,
        dsn_overrides=extra_env,
        allowed_read_roots=allowed_roots,
        on_spec_conflict=_on_conflict,
    )
    extra_read_roots = [p for p in [storage_proj_dir, *(extra_allowed_roots or [])] if p and p.exists()]
    return ctx_state, _prepare_workdir, base_tools, extra_read_roots


def _is_assertion_failure_run(run_rec: Any) -> tuple[bool, str]:
    outcomes = getattr(run_rec, "outcomes", None) or []
    if not outcomes:
        return False, "实跑未产生任何用例执行结果，疑似收集/语法错误"
    if all(o.outcome == "passed" for o in outcomes):
        return False, "脚本实跑全部通过，未命中产品缺陷，请以 verdict='passed' 提交"
    has_exp_fail = any(
        any(not r.get("passed") for r in (o.expectation_results or []))
        for o in outcomes
    )
    if all(o.outcome == "error" for o in outcomes) and not has_exp_fail:
        return False, "脚本实跑发生语法/收集/环境异常（outcome=error 且无断言失败），不能判定为产品缺陷，请先修复脚本或改用 unverified"
    has_fail = has_exp_fail or any(o.outcome == "failed" for o in outcomes)
    if not has_fail:
        return False, "未检测到断言失败（check/check_ui 失败），无法按 product_defect 提交"
    return True, ""


def _resolve_workdir_file(workdir: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    if not p.is_absolute():
        p = workdir / p
    resolved = p.resolve()
    resolved.relative_to(workdir.resolve())
    return resolved


# ---------------------------------------------------------------- 共用评审落库逻辑（供 case_design 阶段二与 case_review 复用）


def _make_submit_review_tool(
    *,
    task_id: str,
    project_id: str,
    project_code: str,
    version_id: str,
    requirement_id: str | None,
    checklist_id: str | None,
    alias: str,
    workflow: str,
    auto_fix: bool,
    rule_code_to_id: dict[str, str],
    default_module: str,
    default_actor: str,
    existing_repo_paths: list[Path],
    ctx_state: dict[str, Any],
    review_saved: dict[str, Any],
) -> Any:
    _missing_scenario_schema = {
        "type": "object",
        "description": "漏测场景结构化定义（开启 auto_fix 或红蓝对抗阶段将自动实例化为待评审测试用例）",
        "properties": {
            "title": {"type": "string"},
            "module": {"type": "string"},
            "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
            "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
            "kinds": {"type": "array", "items": {"type": "string"}},
            "surfaces": {"type": "array", "items": {"type": "string"}},
            "actor": {"type": "string"},
            "actors": {"type": "array", "items": {"type": "string"}},
            "preconditions": {"type": "array", "items": {"type": "string"}},
            "setup_steps": {"type": "array", "items": {"type": "string"}},
            "steps": {"type": "array", "items": {"type": "string"}},
            "teardown_steps": {"type": "array", "items": {"type": "string"}},
            "expectations": {"type": "array", "items": _EXPECTATION_ITEM_SCHEMA},
            "rule_codes": {"type": "array", "items": {"type": "string"}},
            "rule_ids": {"type": "array", "items": {"type": "string"}},
            "trace": _TRACE_SCHEMA,
            "rationale": {"type": "string"},
        },
        "required": ["title", "dimension", "priority", "steps", "expectations"],
    }

    @tool(
        "submit_review",
        (
            "提交用例评审结果；开启 auto_fix 或处于红蓝对抗阶段时：对 needs_revision 可在 revised 修订任意字段"
            "（title/module/dimension/priority/kinds/surfaces/actor/actors/preconditions/setup_steps/steps/teardown_steps/expectations/rule_ids/trace/rationale），"
            "verdict='reject' 将把未锁定用例置为 rejected，结构化 missing_scenarios 将自动实例化为待审测试用例。"
        ),
        {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "test_case_id": {"type": "string"},
                            "verdict": {"type": "string", "enum": ["pass", "needs_revision", "reject"]},
                            "issues": {"type": "array", "items": {"type": "string"}},
                            "suggestion": {"type": "string"},
                            "revised": {"type": "object"},
                        },
                        "required": ["test_case_id", "verdict", "issues"],
                    },
                },
                "missing_scenarios": {
                    "type": "array",
                    "items": _missing_scenario_schema,
                },
            },
            "required": ["summary", "items"],
        },
    )
    async def submit_review_tool(args: dict[str, Any]) -> dict[str, Any]:
        valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
        raw_items = args.get("items") or []
        raw_missing = args.get("missing_scenarios") or []

        # 校验 revised 与 missing_scenarios 中提供的 trace 真实性（拒绝编造文件/库表）
        if auto_fix and (existing_repo_paths or valid_db_tables):
            trace_errors: list[str] = []
            for idx, item in enumerate(raw_items):
                revised = item.get("revised")
                if isinstance(revised, dict) and revised.get("trace"):
                    errs = _validate_trace_if_needed(
                        revised.get("trace"),
                        has_trace_key=True,
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=False,
                    )
                    if errs:
                        trace_errors.append(f"items[{idx}]({item.get('test_case_id')}): {'；'.join(errs)}")
            for idx, ms in enumerate(raw_missing):
                if isinstance(ms, dict) and ms.get("trace"):
                    errs = _validate_trace_if_needed(
                        ms.get("trace"),
                        has_trace_key=True,
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=False,
                    )
                    if errs:
                        trace_errors.append(f"missing_scenarios[{idx}]({ms.get('title', '')}): {'；'.join(errs)}")
            if trace_errors:
                return _text({"accepted": False, "errors": trace_errors}, is_error=True)

        updated = 0
        rejected = 0
        supplemented_ids: list[str] = []
        supplemented_items: list[dict[str, str]] = []

        with session_scope() as db2:
            rev = TestReviewRow(
                project_id=project_id,
                version_id=version_id,
                requirement_id=requirement_id,
                checklist_id=checklist_id,
                model=alias,
                summary=args["summary"],
                items=raw_items,
                missing_scenarios=raw_missing,
                created_by=f"aqa-{workflow}",
            )
            db2.add(rev)
            db2.flush()

            for item in raw_items:
                tid = str(item.get("test_case_id") or "").strip()
                if not tid:
                    continue
                tc = db2.get(TestCaseRow, tid)
                if not tc:
                    tc = db2.scalar(
                        select(TestCaseRow).where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == version_id,
                            TestCaseRow.code == tid,
                        )
                    )
                if not tc or tc.project_id != project_id:
                    continue

                verdict = str(item.get("verdict") or "pass")
                tc.review_feedback = {
                    "review_id": rev.id,
                    "verdict": verdict,
                    "issues": item.get("issues") or [],
                    "suggestion": item.get("suggestion", ""),
                }

                if auto_fix and tc.status != "approved":
                    if verdict == "reject":
                        tc.status = "rejected"
                        rejected += 1
                    elif isinstance(item.get("revised"), dict) and item["revised"]:
                        revised = dict(item["revised"])
                        if "rule_codes" in revised and "rule_ids" not in revised:
                            mapped_ids = [rule_code_to_id[c] for c in (revised.get("rule_codes") or []) if c in rule_code_to_id]
                            if mapped_ids:
                                revised["rule_ids"] = mapped_ids
                        changed_any = False
                        for k in _MUTABLE_CASE_FIELDS:
                            if k not in revised or revised[k] is None:
                                continue
                            val = revised[k]
                            if k in _NON_EMPTY_CASE_FIELDS and not val:
                                continue
                            if k == "dimension" and val not in _VALID_DIMENSIONS:
                                continue
                            if k == "priority" and val not in _VALID_PRIORITIES:
                                continue
                            setattr(tc, k, val)
                            changed_any = True
                        if "actor" in revised and revised["actor"] and "actors" not in revised:
                            tc.actors = [revised["actor"]]
                        if "kinds" in revised and isinstance(revised["kinds"], list) and revised["kinds"]:
                            tc.regression_kind = "ui" if revised["kinds"] == ["ui"] else "api"
                        if changed_any:
                            updated += 1

            if auto_fix and raw_missing:
                for ms in raw_missing:
                    if not isinstance(ms, dict):
                        continue
                    title = str(ms.get("title") or ms.get("scenario") or ms.get("name") or "").strip()[:300]
                    if not title:
                        continue
                    dim = str(ms.get("dimension") or "functional").strip()
                    if dim not in _VALID_DIMENSIONS:
                        dim = "functional"
                    prio = str(ms.get("priority") or "P1").strip()
                    if prio not in _VALID_PRIORITIES:
                        prio = "P1"
                    kinds = ms.get("kinds") or (["ui"] if dim == "ux" else ["api"])
                    if not isinstance(kinds, list) or not kinds:
                        kinds = ["api"]
                    actor_val = str(ms.get("actor") or default_actor or "").strip()
                    actors_val = ms.get("actors") if isinstance(ms.get("actors"), list) and ms.get("actors") else ([actor_val] if actor_val else [])
                    steps_val = ms.get("steps") if isinstance(ms.get("steps"), list) and ms.get("steps") else [title]
                    exp_val = ms.get("expectations") if isinstance(ms.get("expectations"), list) and ms.get("expectations") else [
                        {"id": "E1", "check": kinds[0], "text": str(ms.get("expected") or ms.get("rationale") or f"满足场景：{title}")}
                    ]
                    r_ids = list(ms.get("rule_ids") or [])
                    if not r_ids and ms.get("rule_codes"):
                        r_ids = [rule_code_to_id[c] for c in (ms.get("rule_codes") or []) if c in rule_code_to_id]
                    code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                    new_row = TestCaseRow(
                        code=code,
                        project_id=project_id,
                        version_id=version_id,
                        requirement_id=requirement_id,
                        title=title,
                        module=str(ms.get("module") or default_module),
                        dimension=dim,
                        priority=prio,
                        kinds=kinds,
                        surfaces=ms.get("surfaces") or [],
                        actor=actor_val,
                        actors=actors_val,
                        preconditions=ms.get("preconditions") or [],
                        setup_steps=ms.get("setup_steps") or [],
                        steps=steps_val,
                        teardown_steps=ms.get("teardown_steps") or [],
                        expectations=exp_val,
                        rule_ids=r_ids,
                        trace=ms.get("trace") or {},
                        rationale=str(ms.get("rationale") or "红蓝对抗评审自动补漏"),
                        status="in_review",
                        regression_kind="ui" if kinds == ["ui"] else "api",
                        created_by={"task_id": task_id, "workflow": workflow, "model": alias, "source": "review_missing_scenario"},
                    )
                    db2.add(new_row)
                    db2.flush()
                    supplemented_ids.append(new_row.id)
                    supplemented_items.append({"id": new_row.id, "code": code, "title": title})

            review_saved.update(
                {
                    "review_id": rev.id,
                    "auto_fixed": updated,
                    "rejected": rejected,
                    "supplemented_case_ids": supplemented_ids,
                    "supplemented": supplemented_items,
                    "missing": len(raw_missing),
                }
            )

        emit_task_event(
            task_id,
            "review_submitted",
            f"评审报告已保存（修订 {updated} 条、淘汰 {rejected} 条、自动补漏 {len(supplemented_ids)} 条）",
            review_saved,
        )
        return _text(review_saved)

    return submit_review_tool


# ---------------------------------------------------------------- 业务规则提炼（历史资料与全仓语义图谱）


async def run_rule_extraction(task_id: str, project_id: str, knowledge_doc_ids: list[str], scan_repos: bool, model: str | None) -> None:
    emit_task_event(task_id, "started", "开始整理历史资料、扫描代码库并提炼业务规则与多端契约")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError(f"项目不存在: {project_id}")
            repo_entries = collect_project_repos(db, project_id) if scan_repos else []

        scanned_docs: list[str] = []
        for repo_item in repo_entries:
            if not repo_item["local_path"]:
                continue
            summary_md = await asyncio.to_thread(scan_local_repo_summary, Path(repo_item["local_path"]))
            with session_scope() as db:
                existing_scan = db.scalar(
                    select(KnowledgeDocRow).where(
                        KnowledgeDocRow.project_id == project_id,
                        KnowledgeDocRow.category == "code_scan",
                        KnowledgeDocRow.source_file == repo_item["local_path"],
                    )
                )
                if existing_scan:
                    existing_scan.title = f"代码库扫描：{repo_item['name']}"
                    existing_scan.content_md = summary_md
                    existing_scan.updated_by = "aqa-rule-extraction"
                    db.flush()
                    scanned_docs.append(existing_scan.id)
                else:
                    kd = KnowledgeDocRow(
                        project_id=project_id,
                        title=f"代码库扫描：{repo_item['name']}",
                        category="code_scan",
                        content_md=summary_md,
                        source_file=repo_item["local_path"],
                        updated_by="aqa-rule-extraction",
                    )
                    db.add(kd)
                    db.flush()
                    scanned_docs.append(kd.id)
            emit_task_event(task_id, "progress", f"已扫描代码库 {repo_item['name']}")

        with session_scope() as db:
            cfg, extra_env = db_to_project_config(db, project_id)

        settings = RuntimeSettings()
        rules_created: list[str] = []
        rules_updated: list[str] = []
        contracts_saved: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []

        if settings.task_token_secret:
            alias = load_models().model_for("rule_extraction", model)
            _set_task_model(task_id, alias)
            existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

            ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=task_id,
                task_id=task_id,
                workflow="rule_extraction",
                model=alias,
                spec_conflicts=spec_conflicts,
            )

            _rule_item_schema = {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "可选：若更新已有规则请传其编号（如 BR-0001），留空则按 (module, title) 自动去重或新建"},
                    "title": {"type": "string"},
                    "module": {"type": "string"},
                    "surface_code": {"type": "string"},
                    "category": {"type": "string", "enum": ["business", "permission", "calc", "state", "validation", "integration", "security"]},
                    "content": {"type": "string"},
                    "trace": _TRACE_SCHEMA,
                },
                "required": ["title", "category", "content"],
            }

            def _upsert_rules_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
                valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
                trace_errs: list[str] = []
                for idx, item in enumerate(items):
                    errs = _validate_trace_if_needed(
                        item.get("trace"),
                        has_trace_key=("trace" in item),
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=True,
                    )
                    if errs:
                        trace_errs.append(f"rules[{idx}]({item.get('title', '')}): {'；'.join(errs)}")
                if trace_errs:
                    return _text({"accepted": False, "errors": trace_errs}, is_error=True)

                created_batch: list[dict[str, str]] = []
                updated_batch: list[dict[str, str]] = []
                with session_scope() as db2:
                    existing_all = db2.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id)).all()
                    by_code = {r.code: r for r in existing_all}
                    by_mod_title = {
                        ((r.module or "").strip().lower(), (r.title or "").strip().lower()): r
                        for r in existing_all
                    }
                    for item in items:
                        req_code = str(item.get("code") or "").strip()
                        mod = str(item.get("module") or "").strip()
                        title = str(item["title"]).strip()
                        existing = by_code.get(req_code) if req_code else None
                        if existing is None:
                            existing = by_mod_title.get((mod.lower(), title.lower()))

                        if existing is not None:
                            existing.title = title
                            if mod:
                                existing.module = mod
                            if item.get("surface_code"):
                                existing.surface_code = str(item["surface_code"])
                            existing.category = item["category"]
                            existing.content = item["content"]
                            if item.get("trace"):
                                existing.trace = item["trace"]
                            existing.status = "active"
                            existing.version = (existing.version or 1) + 1
                            existing.updated_by = "aqa-rule-extraction"
                            db2.flush()
                            rules_updated.append(existing.code)
                            updated_batch.append({"code": existing.code, "title": existing.title, "action": "updated"})
                        else:
                            code = _next_code(db2, BusinessRuleRow, project_id, "BR")
                            row = BusinessRuleRow(
                                project_id=project_id,
                                code=code,
                                title=title,
                                module=mod,
                                surface_code=str(item.get("surface_code") or ""),
                                category=item["category"],
                                content=item["content"],
                                trace=item.get("trace") or {},
                                source="import",
                                updated_by="aqa-rule-extraction",
                            )
                            db2.add(row)
                            db2.flush()
                            by_code[code] = row
                            by_mod_title[(mod.lower(), title.lower())] = row
                            rules_created.append(code)
                            created_batch.append({"code": code, "title": title, "action": "created"})

                for s in created_batch:
                    emit_task_event(task_id, "rule_created", f"沉淀规则 {s['code']}: {s['title']}")
                for s in updated_batch:
                    emit_task_event(task_id, "rule_updated", f"更新规则 {s['code']}: {s['title']}")
                return _text(
                    {
                        "saved": created_batch + updated_batch,
                        "created": created_batch,
                        "updated": updated_batch,
                        "count": len(created_batch) + len(updated_batch),
                    }
                )

            @tool(
                "save_business_rules",
                "批量沉淀或增量更新项目业务规则（支持传 code 或按 module+title 自动去重更新，并校验 trace 真实性）。",
                {"type": "object", "properties": {"rules": {"type": "array", "items": _rule_item_schema}}, "required": ["rules"]},
            )
            async def save_rules_batch_tool(args: dict[str, Any]) -> dict[str, Any]:
                return _upsert_rules_batch(list(args.get("rules") or []))

            @tool(
                "create_business_rule",
                "沉淀或更新单条项目业务规则（多条规则优先使用 save_business_rules 批量提交）。",
                _rule_item_schema,
            )
            async def create_rule_tool(args: dict[str, Any]) -> dict[str, Any]:
                return _upsert_rules_batch([args])

            @tool(
                "save_surface_contracts",
                "批量沉淀或更新多端交互契约（SurfaceContractRow：发起端 -> 接收端、共享接口、共享库表与同步约束）。",
                {
                    "type": "object",
                    "properties": {
                        "contracts": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "source_surface": {"type": "string"},
                                    "target_surface": {"type": "string"},
                                    "shared_apis": {"type": "array", "items": {"type": "string"}},
                                    "shared_tables": {"type": "array", "items": {"type": "string"}},
                                    "description": {"type": "string"},
                                },
                                "required": ["name", "source_surface", "target_surface"],
                            },
                        }
                    },
                    "required": ["contracts"],
                },
            )
            async def save_surface_contracts_tool(args: dict[str, Any]) -> dict[str, Any]:
                items = args.get("contracts") or []
                saved_list: list[dict[str, str]] = []
                with session_scope() as db2:
                    existing_contracts = db2.scalars(
                        select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)
                    ).all()
                    by_name = {(c.name or "").strip().lower(): c for c in existing_contracts}
                    by_pair = {(c.source_surface, c.target_surface): c for c in existing_contracts}
                    for item in items:
                        cname = str(item["name"]).strip()
                        src_s = str(item["source_surface"]).strip()
                        tgt_s = str(item["target_surface"]).strip()
                        existing = by_name.get(cname.lower()) or by_pair.get((src_s, tgt_s))
                        if existing is not None:
                            existing.name = cname
                            existing.source_surface = src_s
                            existing.target_surface = tgt_s
                            existing.shared_apis = list(item.get("shared_apis") or existing.shared_apis or [])
                            existing.shared_tables = list(item.get("shared_tables") or existing.shared_tables or [])
                            existing.description = str(item.get("description") or existing.description or "")
                            db2.flush()
                            contracts_saved.append(existing.name)
                            saved_list.append({"id": existing.id, "name": existing.name, "action": "updated"})
                        else:
                            row = SurfaceContractRow(
                                project_id=project_id,
                                name=cname,
                                source_surface=src_s,
                                target_surface=tgt_s,
                                shared_apis=list(item.get("shared_apis") or []),
                                shared_tables=list(item.get("shared_tables") or []),
                                description=str(item.get("description") or ""),
                            )
                            db2.add(row)
                            db2.flush()
                            by_name[cname.lower()] = row
                            by_pair[(src_s, tgt_s)] = row
                            contracts_saved.append(row.name)
                            saved_list.append({"id": row.id, "name": row.name, "action": "created"})
                for item in saved_list:
                    emit_task_event(task_id, "contract_saved", f"沉淀多端契约：{item['name']}（{item['action']}）")
                return _text({"saved": saved_list, "count": len(saved_list)})

            focus_ids_note = (
                f"\n- 本次重点关注的新导入/扫描知识库文档 ID：{knowledge_doc_ids + scanned_docs}\n"
                if (knowledge_doc_ids or scanned_docs)
                else ""
            )
            prompt = (
                f"# 项目业务规则与多端契约全量提炼\n"
                f"项目：{cfg.name}（{project_id}）\n"
                f"{focus_ids_note}\n"
                "## 原生上下文挂载（无截断，请直接按需精读）\n"
                "- 先阅读 `.aqa-context/INDEX.md` 掌握项目全貌；\n"
                "- 重点精读 `.aqa-context/knowledge/`（全部历史需求/原型/文档全文及内嵌图）、`.aqa-context/code_map/`（全仓后端接口/权限注解/DTO 与前端路由指令）、"
                "`.aqa-context/db/`（DDL、状态枚举分布、字典小表、账号数据归属）、`.aqa-context/rules/all_rules.md`（已有规则，避免重复）；\n"
                "- 若项目含多仓库或大量模块，请积极使用 `Task` 子智能体按仓库/模块并行深挖，再由主智能体去重汇总；\n"
                "- 若遇到原型图或文档内嵌流程图需要视觉核验，调用 `mcp__aqa__inspect_image`。\n\n"
                "## 输出要求（无数量上限，追求全面与精准）\n"
                "1. 全面提炼业务规则（覆盖权限控制、计算口径、状态流转、参数校验、并发/幂等约束、跨端协同、安全隔离）；\n"
                "2. 对 `.aqa-context/rules/` 中已有规则若需修订，传原 `code` 执行增量更新，禁止盲目重复创建；\n"
                "3. 每条规则均附带真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`），调用 `mcp__aqa__save_business_rules` 批量保存；\n"
                "4. 若项目含多个端（surfaces），同步从前后端 `code_map` 与共享库表提炼多端契约并调用 `mcp__aqa__save_surface_contracts`；\n"
                "5. 若发现需求文档/规则与源码实现存在冲突，或源码明显缺失鉴权/边界校验，立即调用 `mcp__aqa__report_spec_conflict` 登记待确认冲突单。\n"
            )
            task = AgentTask(
                workflow="rule_extraction",
                project=cfg,
                model=alias,
                task_id=task_id,
                label="业务规则与契约提炼智能体",
                prompt=prompt,
                system_append=(
                    "你是资深业务架构与质量保障专家。请充分利用 .aqa-context/ 全量挂载资料与 Task 子智能体，"
                    "建立全面、精准、可溯源且无重复的项目业务规则与多端契约。"
                ),
                builtin_tools=ALL_BUILTIN_TOOLS,
                mcp_tools=[*base_tools, save_rules_batch_tool, create_rule_tool, save_surface_contracts_tool],
                skills=[],
                max_turns=settings.max_turns_rule_extraction,
                extra_read_roots=extra_read_roots,
                prepare_workdir_hook=prepare_hook,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "agent_running", f"调用模型 {alias} 深度提炼业务规则与多端契约…")
            res = await run_agent(task, settings)
            partial_ok = res.status == "max_turns" and (len(rules_created) > 0 or len(rules_updated) > 0 or len(contracts_saved) > 0)
            final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
            note = (
                f"已达单次最大分析轮数（{settings.max_turns_rule_extraction} 轮），本次已沉淀新增 {len(rules_created)} 条、更新 {len(rules_updated)} 条业务规则"
                if partial_ok
                else ""
            )
            err_text = "" if partial_ok else (
                f"AI 达到单次最大分析轮数（{settings.max_turns_rule_extraction} 轮）但尚未沉淀规则，建议检查资料或重试"
                if res.status == "max_turns"
                else "; ".join(res.errors)
            )
            _finish_task(
                task_id,
                final_status,
                {
                    "scanned_docs": scanned_docs,
                    "rules_created": rules_created,
                    "rules_updated": rules_updated,
                    "contracts_saved": contracts_saved,
                    "spec_conflicts": spec_conflicts,
                    "agent_status": res.status,
                    "agent_telemetry": _build_agent_telemetry([("业务规则提炼", res)], [], context_manifest=ctx_state["manifest"]),
                    **({"note": note} if note else {}),
                },
                error=err_text,
            )
        else:
            _finish_task(
                task_id,
                "completed",
                {"scanned_docs": scanned_docs, "rules_created": [], "note": "已完成文件解析与代码扫描；配置模型密钥后可自动 AI 提炼规则"},
            )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 多维度测试用例设计（阶段一设计 + 阶段二红蓝对抗评审补漏）


async def run_case_design(
    task_id: str,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    dimensions: list[str],
    target: int,
    model: str | None,
    custom_prompt: str = "",
) -> None:
    emit_task_event(task_id, "started", "开始 AI 多维度测试用例生成（含红蓝对抗评审与补漏闭环）")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")).all()
            cl = db.scalar(
                select(ReviewChecklistRow)
                .where((ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None)))
                .order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
            )
            cfg, extra_env = db_to_project_config(db, project_id)
            project_code = proj.code
            req_title = req.title if req else ""
            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None

        created_ids: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []
        rule_code_to_id = {r.code: r.id for r in rules}
        alias = load_models().model_for("case_design", model)
        _set_task_model(task_id, alias)
        custom_prompt_clean = (custom_prompt or "").strip()
        default_module = req_title[:40] if req_title else (custom_prompt_clean.splitlines()[0][:24] if custom_prompt_clean else "核心业务")
        default_actor = cfg.accounts[0].alias if cfg.accounts else ""
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        ctx_state1, prepare_hook1, base_tools1, extra_read_roots1 = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
            task_id=task_id,
            workflow="case_design",
            model=alias,
            version_id=version_id,
            requirement_id=requirement_id,
            spec_conflicts=spec_conflicts,
        )

        @tool(
            "save_test_cases",
            "批量保存生成的测试用例（每批最多 15 条），自动校验 trace 真实性并关联当前版本与需求，状态为待评审。",
            {
                "type": "object",
                "properties": {
                    "test_cases": {
                        "type": "array",
                        "maxItems": 15,
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "module": {"type": "string"},
                                "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
                                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                                "kinds": {"type": "array", "items": {"type": "string"}},
                                "surfaces": {"type": "array", "items": {"type": "string"}},
                                "actor": {"type": "string"},
                                "actors": {"type": "array", "items": {"type": "string"}},
                                "preconditions": {"type": "array", "items": {"type": "string"}},
                                "setup_steps": {"type": "array", "items": {"type": "string"}},
                                "steps": {"type": "array", "items": {"type": "string"}},
                                "teardown_steps": {"type": "array", "items": {"type": "string"}},
                                "expectations": {"type": "array", "items": _EXPECTATION_ITEM_SCHEMA},
                                "rule_codes": {"type": "array", "items": {"type": "string"}},
                                "trace": _TRACE_SCHEMA,
                                "rationale": {"type": "string"},
                            },
                            "required": ["title", "dimension", "priority", "actor", "steps", "expectations"],
                        },
                    }
                },
                "required": ["test_cases"],
            },
        )
        async def save_test_cases_tool(args: dict[str, Any]) -> dict[str, Any]:
            raw_list = list(args.get("test_cases") or [])
            valid_db_tables: set[str] = ctx_state1.get("valid_db_tables") or set()
            trace_errs: list[str] = []
            for idx, raw in enumerate(raw_list):
                errs = _validate_trace_if_needed(
                    raw.get("trace"),
                    has_trace_key=("trace" in raw),
                    repo_paths=existing_repo_paths,
                    valid_db_tables=valid_db_tables,
                    require_when_provided=True,
                )
                if errs:
                    trace_errs.append(f"test_cases[{idx}]({raw.get('title', '')}): {'；'.join(errs)}")
            if trace_errs:
                return _text({"accepted": False, "errors": trace_errs}, is_error=True)

            saved: list[dict[str, str]] = []
            with session_scope() as db2:
                for raw in raw_list:
                    code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                    r_ids = [rule_code_to_id[c] for c in (raw.get("rule_codes") or []) if c in rule_code_to_id]
                    kinds = raw.get("kinds") or (["ui"] if raw.get("dimension") == "ux" else ["api"])
                    actor_val = raw["actor"]
                    actors_val = raw.get("actors") or ([actor_val] if actor_val else [])
                    row = TestCaseRow(
                        code=code,
                        project_id=project_id,
                        version_id=version_id,
                        requirement_id=requirement_id,
                        title=raw["title"],
                        module=raw.get("module") or default_module,
                        dimension=raw["dimension"],
                        priority=raw["priority"],
                        kinds=kinds,
                        surfaces=raw.get("surfaces") or [],
                        actor=actor_val,
                        actors=actors_val,
                        preconditions=raw.get("preconditions") or [],
                        setup_steps=raw.get("setup_steps") or [],
                        steps=raw["steps"],
                        teardown_steps=raw.get("teardown_steps") or [],
                        expectations=raw["expectations"],
                        rule_ids=r_ids,
                        trace=raw.get("trace") or {},
                        rationale=raw.get("rationale", ""),
                        status="in_review",
                        regression_kind=("ui" if kinds == ["ui"] else "api"),
                        created_by={"task_id": task_id, "workflow": "case_design", "model": alias},
                    )
                    db2.add(row)
                    db2.flush()
                    created_ids.append(row.id)
                    saved.append({"id": row.id, "code": code, "title": row.title})
            emit_task_event(task_id, "cases_saved", f"已保存 {len(saved)} 条测试用例", {"items": saved})
            return _text({"saved": saved})

        target_section = (
            f"## 关联目标需求\n- 需求名称：{req_title}\n- 完整需求、附件解析与原型图位于 `.aqa-context/requirements/CURRENT_REQUIREMENT.md` 与 `.aqa-context/requirements/` 目录（无截断）。"
            if req_title
            else "## 生成模式：自主全量分析（未指定需求文档）\n请结合人工测试目标、`.aqa-context/rules/`、`.aqa-context/code_map/`、`.aqa-context/git/`、`.aqa-context/db/` 与 `.aqa-context/knowledge/`，主动识别高价值业务流程、越权与边界缺陷场景。"
        )
        focus_section = (
            f"\n## 人工补充测试目标 / 用例作用说明（最高优先级聚焦）\n{custom_prompt_clean}\n"
            if custom_prompt_clean
            else ""
        )

        prompt = f"""# 多维度测试用例设计（阶段一：主设计）
项目：{cfg.name}（{project_id}）
{target_section}
{focus_section}
## 原生上下文挂载导航（全量无截断）
1. 先读 `.aqa-context/INDEX.md` 了解完整资产清单；
2. 精读需求原文与原型图（可调 `mcp__aqa__inspect_image` 解析原图/流程图）、`.aqa-context/rules/all_rules.md`、`.aqa-context/contracts/contracts.md`、`.aqa-context/assets/defect_patterns.md`、`.aqa-context/assets/test_cases.md`（防重复）；
3. 重点查阅 `.aqa-context/code_map/coverage_ledger.md`（未覆盖后端接口与前端路由账本）与 `.aqa-context/code_map/code_risk_hints.md`（灰盒源码静态高危验证线索，如缺鉴权路由、参数化查询边界、特权字段批量赋值防护、跳转/路径白名单），优先覆盖 0 覆盖接口并通过真实断言验证高危线索；
4. 查阅 `.aqa-context/code_map/`（全仓接口/权限注解/DTO/前端路由）、`.aqa-context/db/`（DDL、状态枚举、账号数据归属 `account_data_map.md`）与 `.aqa-context/repos/` 源码，必要时使用 `Task` 子智能体并行深挖或调用 `probe_api` / `probe_ui_page` 实时探测。

## 真值优先级铁律与设计要求
- **怎么调看源码/`code_map`/库表，测什么严格看需求文档 + 业务规则 + 安全边界基线**：绝不可顺从有缺陷的代码降低预期；若发现需求与源码矛盾或源码缺鉴权/校验，必须按正确预期写抓 Bug 用例，并同步调用 `mcp__aqa__report_spec_conflict` 提单！
- 覆盖维度：{', '.join(dimensions)}，目标约 {target} 条以上高价值用例；
- 写操作用例必须写清 `setup_steps` 与 `teardown_steps`，每条预期必须具体可判定并给出 `key_values`；
- 每条用例必须填写真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`），逐批调用 `mcp__aqa__save_test_cases` 保存。
"""
        settings = RuntimeSettings()
        task1 = AgentTask(
            workflow="case_design",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label="多维度测试设计智能体",
            system_append="你是资深多维度测试设计专家。先阅读 test-design 技能，充分利用 .aqa-context/ 全量资产与 Task 子智能体设计高捕获率测试用例。",
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[*base_tools1, save_test_cases_tool],
            skills=["test-design"],
            max_turns=settings.max_turns_case_design,
            extra_read_roots=extra_read_roots1,
            prepare_workdir_hook=prepare_hook1,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 正在研读全量上下文并设计测试用例…")
        res1 = await run_agent(task1, settings)

        agent_runs: list[tuple[str, AgentResult]] = [("多维度测试设计", res1)]
        used_skills: list[str] = ["test-design"]
        critic_review_saved: dict[str, Any] = {}
        final_manifest = ctx_state1["manifest"]

        # 阶段二：内嵌独立红蓝对抗评审与补漏智能体
        if len(created_ids) > 0:
            with session_scope() as db:
                stage1_cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(created_ids))).all()
                review_cases_payload = [
                    {
                        "id": c.id,
                        "code": c.code,
                        "title": c.title,
                        "module": c.module,
                        "dimension": c.dimension,
                        "priority": c.priority,
                        "kinds": c.kinds or [],
                        "surfaces": c.surfaces or [],
                        "actor": c.actor,
                        "actors": c.actors or [],
                        "preconditions": c.preconditions or [],
                        "setup_steps": c.setup_steps or [],
                        "steps": c.steps or [],
                        "teardown_steps": c.teardown_steps or [],
                        "expectations": c.expectations or [],
                        "rule_ids": c.rule_ids or [],
                        "trace": c.trace or {},
                        "rationale": c.rationale,
                    }
                    for c in stage1_cases
                ]

            critic_alias = load_models().model_for("case_review", model)
            stage2_task_id = f"{task_id}-critic"
            review_input = {
                "scope_title": req_title or f"用例设计红蓝对抗评审（{len(review_cases_payload)} 条）",
                "checklist": cl_items,
                "prompt_instructions": cl_prompt,
                "auto_fix": True,
                "cases": review_cases_payload,
            }
            ctx_state2, prepare_hook2, base_tools2, extra_read_roots2 = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=stage2_task_id,
                task_id=task_id,
                workflow="case_review",
                model=critic_alias,
                version_id=version_id,
                requirement_id=requirement_id,
                extra_files={"review_input.json": review_input},
                spec_conflicts=spec_conflicts,
            )
            critic_submit_tool = _make_submit_review_tool(
                task_id=task_id,
                project_id=project_id,
                project_code=project_code,
                version_id=version_id,
                requirement_id=requirement_id,
                checklist_id=cl_id_resolved,
                alias=critic_alias,
                workflow="case_review",
                auto_fix=True,
                rule_code_to_id=rule_code_to_id,
                default_module=default_module,
                default_actor=default_actor,
                existing_repo_paths=existing_repo_paths,
                ctx_state=ctx_state2,
                review_saved=critic_review_saved,
            )
            critic_prompt = f"""# 红蓝对抗用例评审与自动补漏（阶段二）
你是独立的对抗评审专家（蓝军 Critic），刚刚有设计智能体生成了 {len(review_cases_payload)} 条待审用例。
- 待评审用例与检查清单位于 `.aqa-context/review_input.json`；
- 全量需求原文、原型图、业务规则、`code_map` 接口权限表、数据库 `account_data_map.md` 与本地源码位于 `.aqa-context/`（先读 `.aqa-context/INDEX.md`）。

## 对抗核查重点
1. 核查是否存在**白盒顺从偏差**（看着有 Bug 的源码降低了断言预期），若源码违背需求/规则必须修正为抓 Bug 预期并调用 `mcp__aqa__report_spec_conflict`；
2. 核查是否遗漏关键分支、越权/跨部门隔离、状态机非法跃迁、边界异常、跨端同步或高危接口，将漏测场景以**完整结构化对象**写入 `missing_scenarios`（平台将自动实例化落库）；
3. 核查 `actor`/`surfaces`/`kinds`/`setup_steps`/`teardown_steps`/`expectations`/`trace` 准确性：
   - 瑕疵用例判 `needs_revision` 并在 `revised` 中直接给出修订字段（支持全字段修正）；
   - 重复或无效草稿判 `reject`（平台将自动置为 `rejected` 淘汰）；
4. 完成核查后调用 `mcp__aqa__submit_review` 一次性闭环落库。
"""
            task2 = AgentTask(
                workflow="case_review",
                project=cfg,
                model=critic_alias,
                task_id=stage2_task_id,
                prompt=critic_prompt,
                label="红蓝对抗评审与补漏智能体",
                system_append="你是苛刻的独立红蓝对抗测试评审专家，遵循 case-review 技能，对照需求/规则/源码/库表逐条挑刺、修订并补齐漏测场景。",
                builtin_tools=ALL_BUILTIN_TOOLS,
                mcp_tools=[*base_tools2, critic_submit_tool],
                skills=["case-review"],
                max_turns=settings.max_turns_case_review,
                extra_read_roots=extra_read_roots2,
                prepare_workdir_hook=prepare_hook2,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "critic_started", f"启动阶段二红蓝对抗评审与补漏智能体（模型 {critic_alias}）…")
            res2 = await run_agent(task2, settings)
            agent_runs.append(("红蓝对抗评审与补漏", res2))
            used_skills.append("case-review")
            if final_manifest is None:
                final_manifest = ctx_state2["manifest"]

        supplemented_ids = list(critic_review_saved.get("supplemented_case_ids") or [])
        all_created_ids = list(created_ids) + [cid for cid in supplemented_ids if cid not in set(created_ids)]
        partial_ok = res1.status == "max_turns" and len(all_created_ids) > 0
        final_status = "completed" if (res1.status == "completed" or partial_ok) else "failed"
        err_text = "" if partial_ok else (
            f"AI 达到单次最大分析轮数（{settings.max_turns_case_design} 轮）尚未生成用例，可重试或拆分需求"
            if res1.status == "max_turns"
            else "; ".join(res1.errors)
        )
        _finish_task(
            task_id,
            final_status,
            {
                "created_case_ids": all_created_ids,
                "stage1_case_ids": created_ids,
                "supplemented_case_ids": supplemented_ids,
                "count": len(all_created_ids),
                "turns": sum(r.num_turns for _, r in agent_runs),
                "critic_review": critic_review_saved,
                "spec_conflicts": spec_conflicts,
                "agent_telemetry": _build_agent_telemetry(agent_runs, used_skills, context_manifest=final_manifest),
            },
            error=err_text,
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 自定义规则用例评审


async def run_case_review(
    task_id: str,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    checklist_id: str | None,
    auto_fix: bool,
    model: str | None,
    case_ids: list[str] | None = None,
) -> None:
    emit_task_event(task_id, "started", "开始 AI 源码+真库级用例评审")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            cl = db.get(ReviewChecklistRow, checklist_id) if checklist_id else db.scalar(
                select(ReviewChecklistRow).where(
                    (ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None))
                ).order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
            )
            if case_ids:
                cases = db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == version_id,
                        TestCaseRow.id.in_(case_ids),
                        TestCaseRow.status != "deprecated",
                    )
                ).all()
            elif requirement_id:
                cases = db.scalars(
                    select(TestCaseRow).where(TestCaseRow.requirement_id == requirement_id, TestCaseRow.status != "deprecated")
                ).all()
            else:
                cases = db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == version_id,
                        TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                    )
                ).all()
                if not cases:
                    cases = db.scalars(
                        select(TestCaseRow).where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == version_id,
                            TestCaseRow.status != "deprecated",
                        )
                    ).all()
            rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")).all()
            cfg, extra_env = db_to_project_config(db, project_id)
            project_code = proj.code

            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None
            cases_payload = [
                {
                    "id": c.id,
                    "code": c.code,
                    "title": c.title,
                    "module": c.module,
                    "dimension": c.dimension,
                    "priority": c.priority,
                    "kinds": c.kinds or [],
                    "surfaces": c.surfaces or [],
                    "actor": c.actor,
                    "actors": c.actors or [],
                    "preconditions": c.preconditions or [],
                    "setup_steps": c.setup_steps or [],
                    "steps": c.steps or [],
                    "teardown_steps": c.teardown_steps or [],
                    "expectations": c.expectations or [],
                    "rule_ids": c.rule_ids or [],
                    "trace": c.trace or {},
                    "rationale": c.rationale,
                    "status": c.status,
                }
                for c in cases
            ]
            scope_title = req.title if req else f"当前版本综合评审（{len(cases_payload)} 条用例）"

        if not cases_payload:
            _finish_task(task_id, "completed", {"note": "当前范围内暂无可评审的测试用例"})
            return

        alias = load_models().model_for("case_review", model)
        _set_task_model(task_id, alias)
        review_saved: dict[str, Any] = {}
        spec_conflicts: list[dict[str, Any]] = []
        rule_code_to_id = {r.code: r.id for r in rules}
        default_module = scope_title[:40]
        default_actor = cfg.accounts[0].alias if cfg.accounts else ""
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        review_input = {
            "scope_title": scope_title,
            "checklist": cl_items,
            "prompt_instructions": cl_prompt,
            "auto_fix": auto_fix,
            "cases": cases_payload,
        }
        ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
            task_id=task_id,
            workflow="case_review",
            model=alias,
            version_id=version_id,
            requirement_id=requirement_id,
            extra_files={"review_input.json": review_input},
            spec_conflicts=spec_conflicts,
        )
        submit_review_tool = _make_submit_review_tool(
            task_id=task_id,
            project_id=project_id,
            project_code=project_code,
            version_id=version_id,
            requirement_id=requirement_id,
            checklist_id=cl_id_resolved,
            alias=alias,
            workflow="case_review",
            auto_fix=auto_fix,
            rule_code_to_id=rule_code_to_id,
            default_module=default_module,
            default_actor=default_actor,
            existing_repo_paths=existing_repo_paths,
            ctx_state=ctx_state,
            review_saved=review_saved,
        )

        auto_fix_hint = (
            "- **已开启自动修订与自动补漏 (`auto_fix=True`)**：\n"
            "  * 对 `needs_revision` 用例，请在 `revised` 字段中直接给出修正后的完整字段（支持全字段修订含 `actor`/`surfaces`/`kinds`/`rule_ids`/`trace` 等）；\n"
            "  * 对重复或无效草稿请判 `reject`（将自动置为 `rejected`）；\n"
            "  * 对漏测的高价值场景，请以结构化对象形式填入 `missing_scenarios`（平台将自动实例化为待审测试用例）。"
            if auto_fix
            else "- 当前为只读评审模式（`auto_fix=False`），请清晰指出问题、修订建议与漏测场景。"
        )
        prompt = f"""# AI 源码+真库级测试用例评审
评审范围：{scope_title}（共 {len(cases_payload)} 条待评审用例）

## 原生上下文与评审输入（全量无截断）
- 本次待评审用例明细与自定义检查清单已完整写入 `.aqa-context/review_input.json`，请首先读取该文件与 `.aqa-context/INDEX.md`；
- 对照 `.aqa-context/requirements/`（含原型图，可调 `inspect_image`）、`.aqa-context/rules/`、`.aqa-context/code_map/`、`.aqa-context/db/` 与 `.aqa-context/repos/` 源码逐条核验；
- 若发现源码违背需求/规则或存在静态鉴权/边界漏洞，调用 `mcp__aqa__report_spec_conflict` 登记冲突单，并严禁将用例预期改弱迎合缺陷代码。

## 输出要求
{auto_fix_hint}
- 评审完成后调用 `mcp__aqa__submit_review` 提交最终报告。
"""
        settings = RuntimeSettings()
        task = AgentTask(
            workflow="case_review",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label="用例评审智能体",
            system_append="你是资深测试评审专家，请遵循 case-review 技能，结合全量 .aqa-context/ 资产对照检查清单严格评审。",
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[*base_tools, submit_review_tool],
            skills=["case-review"],
            max_turns=settings.max_turns_case_review,
            extra_read_roots=extra_read_roots,
            prepare_workdir_hook=prepare_hook,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 正在对照全量上下文与检查清单评审用例…")
        res = await run_agent(task, settings)
        partial_ok = res.status == "max_turns" and bool(review_saved)
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        _finish_task(
            task_id,
            final_status,
            {
                **review_saved,
                "spec_conflicts": spec_conflicts,
                "turns": res.num_turns,
                "agent_telemetry": _build_agent_telemetry([("用例评审", res)], ["case-review"], context_manifest=ctx_state["manifest"]),
            },
            error="" if partial_ok else "; ".join(res.errors),
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 自动化脚本生成（实跑三态门禁 + 连续双跑幂等 + 多次隔离复现）


async def run_script_generation(
    task_id: str, project_id: str, case_ids: list[str], script_kind: str, model: str | None
) -> None:
    emit_task_event(task_id, "started", f"开始生成并实跑验证自动化脚本（{len(case_ids)} 条，类型={script_kind}）")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            auto_confirm = proj.auto_confirm_repro_defect
            cfg, extra_env = db_to_project_config(db, project_id)
            cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()

        alias = load_models().model_for("script_generation", model)
        _set_task_model(task_id, alias)
        settings = RuntimeSettings()
        results_summary: list[dict[str, Any]] = []
        sub_runs: list[tuple[str, AgentResult]] = []
        spec_conflicts: list[dict[str, Any]] = []
        first_manifest: dict[str, Any] | None = None

        sem = asyncio.Semaphore(6)
        ordered_outcomes: dict[int, tuple[dict[str, Any], tuple[str, AgentResult], dict[str, Any] | None]] = {}
        total_cases = len(cases)
        progress_state = {"done": 0, "passed": 0, "defect": 0}

        async def _gen_one(idx: int, tc: TestCaseRow) -> None:
            async with sem:
                await _gen_one_body(idx, tc)

        async def _gen_one_body(idx: int, tc: TestCaseRow) -> None:
            tp = _case_to_test_point(tc)
            fname = f"test_{tc.code.lower().replace('-', '_')}.py"
            sub_task_id = f"{task_id}-{tc.code}"
            saved_info: list[dict[str, Any]] = []
            last_run_by_hash: dict[str, Any] = {}

            emit_task_event(
                task_id,
                "sub_agent_start",
                f"[{idx}/{len(cases)}] 开始为用例 {tc.code}（{tc.title}）编写并实跑验证自动化脚本",
                {"index": idx, "total": len(cases), "case_code": tc.code, "case_title": tc.title},
            )

            target_case_payload = {
                "id": tc.id,
                "code": tc.code,
                "title": tc.title,
                "module": tc.module,
                "dimension": tc.dimension,
                "priority": tc.priority,
                "kinds": tc.kinds or [],
                "surfaces": tc.surfaces or [],
                "actor": tc.actor,
                "actors": tc.actors or [],
                "preconditions": tc.preconditions or [],
                "setup_steps": tc.setup_steps or [],
                "steps": tc.steps or [],
                "teardown_steps": tc.teardown_steps or [],
                "expectations": tc.expectations or [],
                "trace": tc.trace or {},
                "rationale": tc.rationale,
            }

            ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=sub_task_id,
                task_id=task_id,
                workflow="script_generation",
                model=alias,
                version_id=tc.version_id,
                requirement_id=tc.requirement_id,
                extra_files={"target_case.json": target_case_payload},
                spec_conflicts=spec_conflicts,
            )

            async def _exec_script_source(
                src: str,
                run_kind: str = "script_trial",
                _tc: TestCaseRow = tc,
                _fn: str = fname,
                _sub_tid: str = sub_task_id,
                _ctx_state: dict[str, Any] = ctx_state,
            ) -> tuple[Any, Path]:
                with tempfile.TemporaryDirectory(prefix="aqa-trial-") as tmp:
                    fp = Path(tmp) / _fn
                    fp.write_text(src, encoding="utf-8")
                    rec = await asyncio.to_thread(
                        _run_pytest_locked,
                        cfg,
                        extra_env,
                        project_id,
                        [fp],
                        run_kind,
                        actor=_tc.actor,
                        task_id=_sub_tid,
                    )
                ev_dir = _copy_run_evidence(project_id, rec.id, _ctx_state["workdir"])
                return rec, ev_dir

            @tool(
                "run_tests",
                "在沙箱中隔离执行当前脚本文件（或内联 source_code），自动复制全部证据至工作区 evidence/<run_id>/ 并核验运行期断言命中情况。",
                {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": f"工作区内的脚本相对路径，默认 {fname}"},
                        "source_code": {"type": "string", "description": "可选：直接传入脚本源码试跑"},
                    },
                },
            )
            async def run_tests_tool(
                args: dict[str, Any],
                _tc: TestCaseRow = tc,
                _tp: TestPoint = tp,
                _fn: str = fname,
                _ctx_state: dict[str, Any] = ctx_state,
                _cache: dict[str, Any] = last_run_by_hash,
                _exec_fn: Any = _exec_script_source,
            ) -> dict[str, Any]:
                src = args.get("source_code")
                if not src:
                    rel = str(args.get("file_path") or _fn).strip()
                    try:
                        fp = _resolve_workdir_file(_ctx_state["workdir"], rel)
                    except ValueError:
                        return _text(f"文件路径越界，只能执行工作区内的脚本：{rel}", is_error=True)
                    if not fp.exists():
                        return _text(f"未找到脚本文件：{rel}，请先使用 Write 写入或直接传 source_code", is_error=True)
                    src = fp.read_text(encoding="utf-8")

                rec, ev_dir = await _exec_fn(src, "script_trial")
                _cache[_src_hash(src)] = rec
                runtime_errs = verify_runtime_execution(_tp, rec)
                emit_task_event(
                    task_id,
                    "script_trial",
                    f"{_tc.code} 试跑完成（run={rec.id}, exit={rec.exit_code}, 运行期门禁={'通过' if not runtime_errs else f'{len(runtime_errs)} 项待修'}）",
                    {"case_code": _tc.code, "run_id": rec.id, "exit_code": rec.exit_code, "summary": rec.summary},
                )
                return _text(
                    {
                        "run_id": rec.id,
                        "exit_code": rec.exit_code,
                        "summary": rec.summary,
                        "runtime_errors": runtime_errs,
                        "evidence_dir": str(ev_dir),
                        "report": format_run_for_agent(rec),
                    }
                )

            @tool(
                "save_verified_script",
                (
                    "提交最终验证脚本（三态门禁）：\n"
                    "- verdict='passed'：必须通过 AST 守卫、运行期预期 100% 命中与 cleanup 零报错，且平台自动执行连续 2 次幂等实跑全绿才落库；\n"
                    "- verdict='product_defect'：脚本无语法错误且命中真实产品断言失败，平台自动执行 repro_times 次隔离重跑并自动入缺陷中心；\n"
                    "- verdict='unverified'：仅当被测环境不可达/服务离线无法实跑时降级保存并标明原因。"
                ),
                {
                    "type": "object",
                    "properties": {
                        "source_code": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["passed", "product_defect", "unverified"]},
                        "change_reason": {"type": "string"},
                        "verification_note": {"type": "string"},
                        "defect": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                                "defect_type": {"type": "string"},
                                "expected": {"type": "string"},
                                "actual": {"type": "string"},
                                "root_cause": {"type": "string"},
                                "steps": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    },
                    "required": ["source_code"],
                },
            )
            async def save_script_tool(
                args: dict[str, Any],
                _tc: TestCaseRow = tc,
                _tp: TestPoint = tp,
                _fn: str = fname,
                _out: list[dict[str, Any]] = saved_info,
                _ctx_state: dict[str, Any] = ctx_state,
                _cache: dict[str, Any] = last_run_by_hash,
                _exec_fn: Any = _exec_script_source,
            ) -> dict[str, Any]:
                src = str(args["source_code"])
                verdict = str(args.get("verdict") or "passed").strip()
                if verdict not in ("passed", "product_defect", "unverified"):
                    return _text({"accepted": False, "errors": [f"不支持的 verdict: {verdict}"]}, is_error=True)

                analysis = analyze_script(src, _tp)
                if not analysis.ok:
                    emit_task_event(
                        task_id,
                        "guard_feedback",
                        f"{_tc.code} 脚本未通过 AST 断言守卫，智能体将自动修正：{'；'.join(analysis.errors[:3])}",
                        {"case_code": _tc.code, "errors": analysis.errors},
                    )
                    return _text({"accepted": False, "errors": analysis.errors}, is_error=True)

                src_digest = _src_hash(src)

                if verdict == "passed":
                    required_runs = max(1, int(getattr(settings, "script_idempotency_runs", 2) or 2))
                    run1 = _cache.get(src_digest)
                    errs1 = verify_runtime_execution(_tp, run1) if run1 is not None else ["尚未实跑"]
                    ev_dir1: Path | None = None
                    if run1 is None or errs1:
                        run1, ev_dir1 = await _exec_fn(src, "script_trial")
                        _cache[src_digest] = run1
                        errs1 = verify_runtime_execution(_tp, run1)
                    if errs1:
                        emit_task_event(
                            task_id,
                            "guard_feedback",
                            f"{_tc.code} 实跑第 1 轮未通过运行期门禁：{'；'.join(errs1[:3])}",
                            {"case_code": _tc.code, "run_id": run1.id, "errors": errs1},
                        )
                        return _text(
                            {
                                "accepted": False,
                                "stage": "trial_1",
                                "run_id": run1.id,
                                "errors": errs1,
                                "evidence_dir": str(ev_dir1 or (_ctx_state["workdir"] / "evidence" / run1.id)),
                                "report": format_run_for_agent(run1),
                            },
                            is_error=True,
                        )

                    for trial_idx in range(2, required_runs + 1):
                        run_n, ev_dir_n = await _exec_fn(src, "script_trial")
                        errs_n = verify_runtime_execution(_tp, run_n)
                        if errs_n:
                            _cache.pop(src_digest, None)
                            emit_task_event(
                                task_id,
                                "guard_feedback",
                                f"{_tc.code} 连续第 {trial_idx} 次幂等实跑失败：{'；'.join(errs_n[:3])}",
                                {"case_code": _tc.code, "run_id": run_n.id, "trial": trial_idx, "errors": errs_n},
                            )
                            return _text(
                                {
                                    "accepted": False,
                                    "stage": f"idempotency_trial_{trial_idx}",
                                    "run_id": run_n.id,
                                    "errors": errs_n,
                                    "evidence_dir": str(ev_dir_n),
                                    "report": format_run_for_agent(run_n),
                                    "hint": "首跑通过但连续幂等重跑失败，请检查 aqa.unique() 唯一值、数据清理 aqa.register_cleanup() 或状态污染问题。",
                                },
                                is_error=True,
                            )

                    ver_note = (args.get("verification_note") or "").strip() or f"连续 {required_runs} 次幂等实跑 100% 命中通过"
                    with session_scope() as db2:
                        prev = db2.scalars(
                            select(TestScriptRow.version).where(TestScriptRow.test_case_id == _tc.id).order_by(TestScriptRow.version.desc())
                        ).first()
                        ver = (prev or 0) + 1
                        row = TestScriptRow(
                            test_case_id=_tc.id,
                            test_case_version=_tc.version,
                            kind=script_kind,
                            version=ver,
                            filename=_fn,
                            source_code=src,
                            assertions=[a.model_dump() for a in analysis.assertions],
                            verification_status="passed",
                            verification_note=ver_note,
                            change_reason=args.get("change_reason") or "AI 生成并通过双跑幂等验证",
                            created_by={"task_id": task_id, "model": alias},
                        )
                        db2.add(row)
                    _out.append({"version": ver, "verification_status": "passed", "verification_note": ver_note})
                    emit_task_event(task_id, "script_saved", f"{_tc.code} 脚本 v{ver} 已通过连续 {required_runs} 次幂等实跑并落库")
                    return _text({"accepted": True, "version": ver, "verification_status": "passed", "verification_note": ver_note})

                if verdict == "product_defect":
                    run1 = _cache.get(src_digest)
                    if run1 is None:
                        run1, _ = await _exec_fn(src, "script_trial")
                        _cache[src_digest] = run1
                    ok_fail, fail_reason = _is_assertion_failure_run(run1)
                    if not ok_fail:
                        emit_task_event(
                            task_id,
                            "guard_feedback",
                            f"{_tc.code} product_defect 提交被拒：{fail_reason}",
                            {"case_code": _tc.code, "run_id": run1.id},
                        )
                        return _text(
                            {
                                "accepted": False,
                                "errors": [fail_reason],
                                "run_id": run1.id,
                                "report": format_run_for_agent(run1),
                            },
                            is_error=True,
                        )

                    repro_times = max(0, int(getattr(settings, "repro_times", 2)))
                    runs_all = [run1]
                    repro_count = 1
                    repro_total = 1 + repro_times
                    for _ in range(repro_times):
                        rr, _ = await _exec_fn(src, "repro")
                        runs_all.append(rr)
                        rr_fail, _ = _is_assertion_failure_run(rr)
                        if rr_fail or any(o.outcome != "passed" for o in (rr.outcomes or [])):
                            repro_count += 1

                    merged_evidence: list[str] = []
                    first_err_msg = ""
                    for rr in runs_all:
                        for o in rr.outcomes or []:
                            if not first_err_msg and o.message:
                                first_err_msg = o.message
                            for ev in o.evidence or []:
                                if ev not in merged_evidence:
                                    merged_evidence.append(ev)
                        run_tag = f"run:{rr.id}"
                        if run_tag not in merged_evidence:
                            merged_evidence.append(run_tag)

                    ver_note = (args.get("verification_note") or "").strip() or f"实跑命中产品缺陷（复现 {repro_count}/{repro_total}）"
                    defect_in = args.get("defect") if isinstance(args.get("defect"), dict) else {}
                    default_sev = "critical" if _tc.priority == "P0" else ("major" if _tc.priority == "P1" else "minor")
                    sev = str(defect_in.get("severity") or default_sev).strip().lower()
                    if sev not in ("critical", "major", "minor", "trivial"):
                        sev = default_sev

                    with session_scope() as db2:
                        prev = db2.scalars(
                            select(TestScriptRow.version).where(TestScriptRow.test_case_id == _tc.id).order_by(TestScriptRow.version.desc())
                        ).first()
                        ver = (prev or 0) + 1
                        row = TestScriptRow(
                            test_case_id=_tc.id,
                            test_case_version=_tc.version,
                            kind=script_kind,
                            version=ver,
                            filename=_fn,
                            source_code=src,
                            assertions=[a.model_dump() for a in analysis.assertions],
                            verification_status="product_defect",
                            verification_note=ver_note,
                            change_reason=args.get("change_reason") or ver_note,
                            created_by={"task_id": task_id, "model": alias},
                        )
                        db2.add(row)
                        defect_row, is_new_defect = _upsert_case_defect(
                            db2,
                            project_id=project_id,
                            version_id=_tc.version_id,
                            requirement_id=_tc.requirement_id,
                            test_case_id=_tc.id,
                            title=str(defect_in.get("title") or f"[{_tc.code}] {_tc.title}")[:300],
                            severity=sev,
                            defect_type=str(defect_in.get("defect_type") or "功能/接口缺陷")[:64],
                            auto_confirm=auto_confirm,
                            steps=defect_in.get("steps") or _tc.steps or [],
                            expected=str(defect_in.get("expected") or "; ".join(e.get("text", "") for e in (_tc.expectations or []))),
                            actual=str(defect_in.get("actual") or first_err_msg[:1200]),
                            root_cause=str(defect_in.get("root_cause") or ver_note),
                            evidence=merged_evidence,
                            repro_count=repro_count,
                            repro_total=repro_total,
                            source_kind="regression" if script_kind == "regression_api" else "executable",
                            created_by={"task_id": task_id, "workflow": "script_generation", "model": alias},
                            trace=_tc.trace if isinstance(_tc.trace, dict) else None,
                        )
                        dcode = defect_row.code

                    _out.append(
                        {
                            "version": ver,
                            "verification_status": "product_defect",
                            "verification_note": ver_note,
                            "defect_code": dcode,
                            "repro_count": repro_count,
                            "repro_total": repro_total,
                        }
                    )
                    emit_task_event(task_id, "script_saved", f"{_tc.code} 脚本 v{ver} 实跑命中产品缺陷（{repro_count}/{repro_total}）并入库")
                    if is_new_defect:
                        emit_task_event(task_id, "defect_created", f"脚本验证命中产品缺陷 {dcode}（复现 {repro_count}/{repro_total}）")
                    else:
                        emit_task_event(task_id, "defect_updated", f"脚本验证复用并更新已有缺陷 {dcode}（复现 {repro_count}/{repro_total}）")
                    return _text(
                        {
                            "accepted": True,
                            "version": ver,
                            "verification_status": "product_defect",
                            "verification_note": ver_note,
                            "defect_code": dcode,
                            "repro_count": repro_count,
                            "repro_total": repro_total,
                        }
                    )

                # verdict == "unverified"
                ver_note = (args.get("verification_note") or "").strip() or "被测环境不可达或无法实跑，降级保存为待验证脚本"
                with session_scope() as db2:
                    prev = db2.scalars(
                        select(TestScriptRow.version).where(TestScriptRow.test_case_id == _tc.id).order_by(TestScriptRow.version.desc())
                    ).first()
                    ver = (prev or 0) + 1
                    row = TestScriptRow(
                        test_case_id=_tc.id,
                        test_case_version=_tc.version,
                        kind=script_kind,
                        version=ver,
                        filename=_fn,
                        source_code=src,
                        assertions=[a.model_dump() for a in analysis.assertions],
                        verification_status="unverified",
                        verification_note=ver_note,
                        change_reason=args.get("change_reason") or "AI 生成脚本（待执行验证）",
                        created_by={"task_id": task_id, "model": alias},
                    )
                    db2.add(row)
                _out.append({"version": ver, "verification_status": "unverified", "verification_note": ver_note})
                emit_task_event(task_id, "script_saved", f"{_tc.code} 脚本 v{ver} 已以 unverified 状态保存（{ver_note}）")
                return _text({"accepted": True, "version": ver, "verification_status": "unverified", "verification_note": ver_note})

            mode_hint = (
                "本脚本将纳入版本回归自动化接口池：请全部采用 pytest + httpx（api('别名') + db.query），不得启动浏览器，务必用 aqa.unique() 与 aqa.register_cleanup() 保证双跑幂等。"
                if script_kind == "regression_api"
                else "请按用例维度生成完整可执行的 pytest 脚本（UI 用例先调 probe_ui_page 获取稳定定位器），写操作务必用 aqa.unique() 并通过 aqa.register_cleanup() 登记清理回调保证连续双跑幂等。"
            )
            prompt = f"""# 自动化脚本编写与实跑双跑验证
目标用例：{tc.code}（{tc.title}），脚本文件名：`{fname}`
{mode_hint}

## 原生上下文导航
- 目标用例完整定义位于 `.aqa-context/target_case.json`；
- 全仓接口/权限/路由图谱位于 `.aqa-context/code_map/`，只读库表与测试账号数据归属位于 `.aqa-context/db/`，已通过参考范例位于 `.aqa-context/assets/reference_scripts/`；
- 可先使用 `probe_api` / `probe_ui_page` / `query_readonly_db` 实测接口字段或页面选择器，再用 `Write` 写出 `{fname}` 并调 `mcp__aqa__run_tests` 真实试跑（证据会自动拷贝到 `evidence/<run_id>/`，截图可调 `inspect_image` 核验）；
- 确认后调用 `mcp__aqa__save_verified_script` 提交（`verdict="passed"` 需满足所有锁定预期 100% 运行期命中 + cleanup 零报错 + 平台连续 2 次幂等双跑全绿；若实跑稳定命中真实产品 Bug，严禁改弱断言，请提交 `verdict="product_defect"` 并附缺陷分析；仅当环境彻底离线不可达时允许 `verdict="unverified"`）。
"""
            sub_task = AgentTask(
                workflow="script_generation",
                project=cfg,
                model=alias,
                task_id=sub_task_id,
                prompt=prompt,
                label=f"[{idx}/{len(cases)}] {tc.code}",
                system_append="你是资深测试开发工程师，请遵循 pytest-script 技能，基于 .aqa-context/ 与真实试跑编写高稳定、幂等、可清理的自动化脚本。",
                builtin_tools=ALL_BUILTIN_TOOLS,
                mcp_tools=[*base_tools, run_tests_tool, save_script_tool],
                skills=["pytest-script"],
                max_turns=settings.max_turns_script_generation,
                extra_read_roots=extra_read_roots,
                prepare_workdir_hook=prepare_hook,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            res = await run_agent(sub_task, settings)
            last_saved = saved_info[-1] if saved_info else {}
            summary_item = {
                "test_case_code": tc.code,
                "status": res.status,
                "script_version": last_saved.get("version"),
                "verification_status": last_saved.get("verification_status"),
                "verification_note": last_saved.get("verification_note", ""),
                **({"defect_code": last_saved["defect_code"]} if last_saved.get("defect_code") else {}),
            }
            ordered_outcomes[idx] = (summary_item, (f"{tc.code} {tc.title}", res), ctx_state["manifest"])
            v_status = str(last_saved.get("verification_status") or res.status or "unknown")
            progress_state["done"] += 1
            if v_status == "passed":
                progress_state["passed"] += 1
            elif v_status == "product_defect":
                progress_state["defect"] += 1
            emit_task_event(
                task_id,
                "progress",
                f"[脚本生成 {progress_state['done']}/{total_cases}] 用例 {tc.code} -> {v_status}"
                f"（通过 {progress_state['passed']}，命中缺陷 {progress_state['defect']}）",
                {
                    "done": progress_state["done"],
                    "total": total_cases,
                    "case_code": tc.code,
                    "status": v_status,
                    "passed": progress_state["passed"],
                    "product_defect": progress_state["defect"],
                },
            )

        await asyncio.gather(*(_gen_one(i, c) for i, c in enumerate(cases, 1)))
        for i in sorted(ordered_outcomes):
            s_item, sr_tuple, mf = ordered_outcomes[i]
            results_summary.append(s_item)
            sub_runs.append(sr_tuple)
            if first_manifest is None and mf:
                first_manifest = mf

        _finish_task(
            task_id,
            "completed",
            {
                "scripts": results_summary,
                "spec_conflicts": spec_conflicts,
                "agent_telemetry": _build_agent_telemetry(sub_runs, ["pytest-script"], context_manifest=first_manifest),
            },
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 跨账号差分越权自动沉淀 + Trace/前端不变量抽取


def _upsert_case_defect(
    db: Session,
    *,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    test_case_id: str,
    title: str,
    severity: str,
    defect_type: str,
    auto_confirm: bool,
    steps: list[Any],
    expected: str,
    actual: str,
    root_cause: str,
    evidence: list[str],
    repro_count: int,
    repro_total: int,
    source_kind: str,
    created_by: dict[str, Any],
    source_run_id: str | None = None,
    trace: dict[str, Any] | None = None,
) -> tuple[DefectRow, bool]:
    """跨阶段 3-in-1 根因缺陷去重合并：优先按 (project_id, version_id, test_case_id) 精确匹配，其次按根因签名跨阶段归并升级。"""
    existing = (
        db.scalar(
            select(DefectRow)
            .where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.test_case_id == test_case_id,
                DefectRow.status.notin_(("closed", "rejected_fp")),
            )
            .order_by(DefectRow.created_at.desc())
        )
        if test_case_id
        else None
    )
    if existing is None:
        resolved_trace = trace
        if resolved_trace is None and test_case_id:
            tc_row = db.get(TestCaseRow, test_case_id)
            if tc_row and isinstance(tc_row.trace, dict):
                resolved_trace = tc_row.trace
        norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
        anchors, bucket = _extract_defect_root_signature(
            title,
            defect_type,
            steps,
            actual,
            root_cause,
            evidence,
            trace=resolved_trace,
        )
        existing = _find_cross_stage_duplicate_defect(
            db,
            project_id,
            version_id,
            anchors,
            bucket,
            norm_title,
            incoming_source_kind=source_kind,
        )

    if existing is not None:
        _merge_into_existing_defect(
            existing,
            severity=severity,
            defect_type=defect_type,
            auto_confirm=auto_confirm,
            steps=steps,
            expected=expected,
            actual=actual,
            root_cause=root_cause,
            evidence=evidence,
            repro_count=repro_count,
            repro_total=repro_total,
            source_kind=source_kind,
            created_by=created_by,
            requirement_id=requirement_id,
            test_case_id=test_case_id or None,
            source_run_id=source_run_id,
        )
        db.flush()
        return existing, False

    dcode = _next_code(db, DefectRow, project_id, "DEF")
    row = DefectRow(
        code=dcode,
        project_id=project_id,
        version_id=version_id,
        requirement_id=requirement_id,
        test_case_id=test_case_id or None,
        source_run_id=source_run_id,
        title=title[:300],
        severity=severity,
        defect_type=defect_type[:64],
        status="open" if auto_confirm else "pending_confirm",
        steps=steps,
        expected=expected,
        actual=actual[:1200],
        root_cause=root_cause,
        evidence=list(evidence or []),
        repro_count=repro_count,
        repro_total=repro_total,
        source_kind=source_kind,
        created_by=dict(created_by or {}),
    )
    db.add(row)
    db.flush()
    return row, True


def _load_project_coverage_ledger(
    project_id: str,
    cfg: ProjectConfig,
    repos_info: list[dict[str, Any]],
    *,
    visited_urls: list[str] | None = None,
) -> dict[str, Any]:
    """基于缓存的 code_map + 项目历史非驳回用例快速构建覆盖率账本（供分片设计与路由制导探索复用）。"""
    with session_scope() as db:
        tcs = db.scalars(
            select(TestCaseRow).where(
                TestCaseRow.project_id == project_id,
                TestCaseRow.status.notin_(("deprecated", "rejected")),
            )
        ).all()
        tc_dicts = [
            {
                "code": c.code,
                "title": c.title,
                "steps": list(c.steps or []),
                "trace": dict(c.trace or {}),
            }
            for c in tcs
        ]

    with tempfile.TemporaryDirectory(prefix="aqa-cov-") as tmp:
        out_dir = Path(tmp) / "code_map"
        collect_repo_code_map(
            repos=repos_info,
            out_dir=out_dir,
            project_id=project_id,
            base_urls=cfg.environment.base_urls,
            allowed_hosts=cfg.environment.allowed_hosts,
            force_refresh=False,
        )
        apis = json.loads((out_dir / "backend_apis.json").read_text(encoding="utf-8")) if (out_dir / "backend_apis.json").exists() else []
        routes = json.loads((out_dir / "frontend_routes.json").read_text(encoding="utf-8")) if (out_dir / "frontend_routes.json").exists() else []
        hints = json.loads((out_dir / "code_risk_hints.json").read_text(encoding="utf-8")) if (out_dir / "code_risk_hints.json").exists() else []

    return build_coverage_ledger(apis, routes, hints, tc_dicts, visited_urls=visited_urls)


async def _auto_record_auth_replay_defects(
    *,
    task_id: str,
    project_id: str,
    version_id: str,
    cfg: ProjectConfig,
    http_log_paths: list[Path],
    auto_confirm: bool,
    source_meta: dict[str, Any],
    requirement_id: str | None = None,
) -> list[tuple[str, str]]:
    """复用实测 http.jsonl 执行零配置跨账号差分越权扫描并去重落库，返回 [(defect_id, defect_code)]。"""
    valid_logs: list[Path] = []
    for raw_p in http_log_paths:
        p = Path(raw_p)
        try:
            if p.exists() and p.is_file() and p.stat().st_size > 0:
                valid_logs.append(p)
        except OSError:
            continue
    if not valid_logs:
        return []

    repro_times = max(0, int(getattr(RuntimeSettings(), "repro_times", 2)))
    try:
        res = await asyncio.to_thread(
            run_cross_actor_replay,
            cfg,
            valid_logs,
            max_endpoints=25,
            repro_times=repro_times,
        )
    except Exception as exc:  # noqa: BLE001
        emit_task_event(
            task_id,
            "auth_replay_warning",
            f"跨账号越权自动扫描遇到非阻断异常（已跳过）：{type(exc).__name__}: {str(exc)[:200]}",
            {"error": f"{type(exc).__name__}: {exc}"},
        )
        return []

    findings = res.get("findings") or []
    if not findings:
        return []

    created: list[tuple[str, str]] = []
    events_to_emit: list[tuple[str, str, str]] = []
    with session_scope() as db:
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            ftitle = str(finding.get("title") or "").strip()
            fsteps = list(finding.get("steps") or [])
            factual = str(finding.get("actual") or "")
            fexpected = str(finding.get("expected") or "")
            froot_cause = (
                f"跨账号差分越权自动扫描发现（{finding['kind']}，"
                f"基线={finding['baseline_actor']}，挑战={finding['challenger_actor']}，"
                f"复现 {finding['repro_count']}/{finding['repro_total']}）"
            )
            fevidence = [finding["evidence_summary"], *(str(p) for p in valid_logs[:3])]
            url_path = str(finding.get("url_path") or "").strip()
            norm_title = re.sub(r"\s+", " ", ftitle.lower())
            anchors, bucket = _extract_defect_root_signature(
                ftitle,
                "越权放行",
                fsteps,
                f"{url_path} {factual}",
                froot_cause,
                fevidence,
            )
            dup = _find_cross_stage_duplicate_defect(
                db,
                project_id,
                version_id,
                anchors,
                bucket,
                norm_title,
                incoming_source_kind="auth_replay",
            )
            if dup is not None:
                _merge_into_existing_defect(
                    dup,
                    severity=finding["severity"],
                    defect_type="越权放行",
                    auto_confirm=auto_confirm,
                    steps=fsteps,
                    expected=fexpected,
                    actual=factual,
                    root_cause=froot_cause,
                    evidence=fevidence,
                    repro_count=int(finding["repro_count"]),
                    repro_total=int(finding["repro_total"]),
                    source_kind="auth_replay",
                    created_by=source_meta,
                    requirement_id=requirement_id,
                )
                db.flush()
                events_to_emit.append(("defect_updated", dup.code, ftitle))
                continue

            dcode = _next_code(db, DefectRow, project_id, "DEF")
            d = DefectRow(
                code=dcode,
                project_id=project_id,
                version_id=version_id,
                requirement_id=requirement_id,
                title=ftitle[:300],
                severity=finding["severity"],
                defect_type="越权放行",
                status="open" if auto_confirm else "pending_confirm",
                steps=fsteps,
                expected=fexpected,
                actual=factual,
                root_cause=froot_cause,
                evidence=fevidence,
                repro_count=finding["repro_count"],
                repro_total=finding["repro_total"],
                source_kind="auth_replay",
                created_by=dict(source_meta or {}),
            )
            db.add(d)
            db.flush()
            created.append((d.id, d.code))
            events_to_emit.append(("defect_created", dcode, ftitle))

    for ev_kind, dcode, ftitle in events_to_emit:
        if ev_kind == "defect_created":
            emit_task_event(task_id, "defect_created", f"跨账号越权自动扫描发现缺陷 {dcode}：{ftitle}")
        else:
            emit_task_event(task_id, "defect_updated", f"跨账号越权自动扫描归并更新缺陷 {dcode}：{ftitle}")
    return created


def _collect_failure_trace_and_invariants(
    tc_code: str,
    script_filename: str,
    res_evidence: list[str] | None,
    evidence_dirs: dict[str, Path] | None,
) -> tuple[Path | None, list[dict[str, Any]]]:
    """从失败用例证据与 outcomes.json 中定位首个 trace-*.zip 及前端隐性不变量记录。"""
    trace_file: Path | None = None
    invariants: list[dict[str, Any]] = []
    seen_inv: set[str] = set()
    dir_list = [Path(d) for d in (evidence_dirs or {}).values() if d]
    script_stem = Path(script_filename).stem

    def _add_inv(item: Any) -> None:
        if not isinstance(item, dict) or len(invariants) >= 20:
            return
        sig = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
        if sig not in seen_inv:
            seen_inv.add(sig)
            invariants.append(item)

    def _read_inv_jsonl(path: Path) -> None:
        if not path.exists() or not path.is_file():
            return
        with contextlib.suppress(OSError):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    _add_inv(json.loads(line))

    def _resolve_ev_path(raw: str) -> Path | None:
        if not raw or raw.startswith(("run:", "exploration:", "console:", "http_error:", "business_error:")):
            return None
        cand = Path(raw)
        if cand.is_absolute():
            return cand if cand.exists() and cand.is_file() else None
        for rd in dir_list:
            joined = rd / cand
            if joined.exists() and joined.is_file():
                return joined
        return None

    # 1. 优先从 res_row.evidence 定位本用例直接关联的 trace-*.zip 与 frontend_invariants.jsonl
    for ev_str in res_evidence or []:
        s = str(ev_str or "").strip()
        if not s:
            continue
        name = Path(s).name
        if trace_file is None and name.startswith("trace-") and name.endswith(".zip"):
            resolved = _resolve_ev_path(s)
            if resolved is not None:
                trace_file = resolved
        elif name == "frontend_invariants.jsonl":
            resolved = _resolve_ev_path(s)
            if resolved is not None:
                _read_inv_jsonl(resolved)

    # 2. 检查各 run_dir 的 outcomes.json（含该用例的 frontend_invariants 与复现轮次 trace-*.zip）
    for rd in dir_list:
        outcomes_file = rd / "outcomes.json"
        if outcomes_file.exists() and outcomes_file.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                raw_outcomes = json.loads(outcomes_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw_outcomes, list):
                    for o in raw_outcomes:
                        if not isinstance(o, dict):
                            continue
                        tp_id = str(o.get("test_point_id") or "")
                        nodeid = str(o.get("nodeid") or "")
                        matched = (
                            (tp_id and tp_id == tc_code)
                            or (script_stem and script_stem in nodeid)
                            or (len(raw_outcomes) == 1)
                        )
                        if not matched:
                            continue
                        for inv in o.get("frontend_invariants") or []:
                            _add_inv(inv)
                        for oev in o.get("evidence") or []:
                            s = str(oev or "").strip()
                            ename = Path(s).name
                            if trace_file is None and ename.startswith("trace-") and ename.endswith(".zip"):
                                cand = Path(s) if Path(s).is_absolute() else (rd / s)
                                if cand.exists() and cand.is_file():
                                    trace_file = cand
                            elif ename == "frontend_invariants.jsonl":
                                cand = Path(s) if Path(s).is_absolute() else (rd / s)
                                _read_inv_jsonl(cand)

    # 3. 目录兜底：按脚本文件名 stem 在 evidence/ 下匹配 trace-*.zip 或 frontend_invariants.jsonl
    if trace_file is None or not invariants:
        for rd in dir_list:
            ev_root = rd / "evidence"
            if not ev_root.exists():
                continue
            if trace_file is None:
                for zp in sorted(ev_root.rglob("trace-*.zip")):
                    if not script_stem or script_stem in str(zp.relative_to(ev_root)):
                        trace_file = zp
                        break
            if not invariants:
                for ip in sorted(ev_root.rglob("frontend_invariants.jsonl")):
                    if not script_stem or script_stem in str(ip.relative_to(ev_root)):
                        _read_inv_jsonl(ip)

    return trace_file, invariants


# ---------------------------------------------------------------- 测试执行 + 多次隔离复现 + 失败根因诊断与双跑自愈


async def run_test_execution(
    task_id: str,
    project_id: str,
    version_id: str,
    run_id: str,
    case_ids: list[str],
    run_kind: str,
    auto_diagnose: bool,
    model: str | None,
) -> None:
    emit_task_event(task_id, "started", f"开始执行 {len(case_ids)} 条用例（run={run_id}）")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            auto_confirm = proj.auto_confirm_repro_defect
            cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()
            case_by_code = {c.code: c for c in cases}
            script_map: dict[str, TestScriptRow] = {}
            for c in cases:
                sc = db.scalars(
                    select(TestScriptRow).where(TestScriptRow.test_case_id == c.id).order_by(TestScriptRow.version.desc())
                ).first()
                if sc:
                    script_map[c.id] = sc

            if not script_map:
                run_row = db.get(TestRunRow, run_id)
                if run_row:
                    run_row.status = "failed"
                    run_row.summary = {"total": 0, "error": 1, "note": "所选测试用例尚未生成可执行脚本"}
                    run_row.finished_at = datetime.now(UTC)
            else:
                cfg, extra_env = db_to_project_config(db, project_id)

        if not script_map:
            _finish_task(task_id, "failed", {}, error="所选测试用例尚未生成可执行脚本，请先点击“生成脚本”")
            return

        involved_actors = sorted({c.actor or "" for c in cases if c.id in script_map})

        def _exec_main_batch(batch_files: list[Path]) -> Any:
            with contextlib.ExitStack() as stack:
                for act in involved_actors:
                    stack.enter_context(actor_session_lock(project_id, act or None))
                return _run_pytest_with_project_cfg(cfg, extra_env, project_id, batch_files, run_kind, task_id=task_id)

        with tempfile.TemporaryDirectory(prefix="aqa-run-") as tmp:
            files: list[Path] = []
            for sc in script_map.values():
                f = Path(tmp) / sc.filename
                f.write_text(sc.source_code, encoding="utf-8")
                files.append(f)
            emit_task_event(task_id, "executing", f"正在沙箱执行 {len(files)} 个脚本文件…")
            exec_rec = await asyncio.to_thread(_exec_main_batch, files)

        # 写入每条用例的执行详情（短事务提交后再派发进度事件，避免 SQLite 嵌套锁）
        failed_results: list[tuple[TestResultRow, TestCaseRow, TestScriptRow]] = []
        seen_failed_case_ids: set[str] = set()
        result_events: list[str] = []
        with session_scope() as db:
            for o in exec_rec.outcomes:
                tc = case_by_code.get(o.test_point_id or "")
                sc = script_map.get(tc.id) if tc else None
                res_row = TestResultRow(
                    run_id=run_id,
                    test_case_id=tc.id if tc else None,
                    test_case_code=o.test_point_id or "",
                    script_version=sc.version if sc else 1,
                    outcome=o.outcome,
                    duration_s=o.duration_s,
                    expectation_results=o.expectation_results,
                    cleanup_results=o.cleanup_results,
                    evidence=o.evidence,
                    error_message=o.message,
                )
                db.add(res_row)
                db.flush()
                result_events.append(f"{res_row.test_case_code} -> {res_row.outcome} ({res_row.duration_s}s)")
                if o.outcome != "passed" and tc and sc and tc.id not in seen_failed_case_ids:
                    seen_failed_case_ids.add(tc.id)
                    failed_results.append((res_row, tc, sc))

            run_row = db.get(TestRunRow, run_id)
            if run_row:
                run_row.status = "completed"
                run_row.summary = {"total": len(exec_rec.outcomes), **exec_rec.summary}
                run_row.finished_at = datetime.now(UTC)

        for msg in result_events:
            emit_task_event(task_id, "case_result", msg)

        # 失败多次隔离重跑复现 + 根因诊断 + 缺陷自动沉淀（已验证产品缺陷免重审快通道 + 3 路并发归因）
        created_defects: list[str] = []
        diag_runs: list[tuple[str, AgentResult]] = []
        settings = RuntimeSettings()
        repro_times = max(0, int(getattr(settings, "repro_times", 2)))
        main_run_dir = Store(project_id).run_dir(exec_rec.id)
        triage_sem = asyncio.Semaphore(6)
        total_failed = len(failed_results)
        triage_progress = {"done": 0}

        async def _process_one_failed(
            item: tuple[TestResultRow, TestCaseRow, TestScriptRow],
        ) -> tuple[str | None, tuple[str, AgentResult] | None]:
            res_row, tc, sc = item
            merged_evidence: list[str] = list(res_row.evidence or [])
            run_tag_main = f"run:{exec_rec.id}"
            if run_tag_main not in merged_evidence:
                merged_evidence.append(run_tag_main)

            # 快通道：阶段 5 双跑已验证为 product_defect 且本次属于干净的断言失败（非 error 异常崩溃），直接复用根因并关联已有缺陷单
            if sc.verification_status == "product_defect" and res_row.outcome == "failed":
                fast_defect_code: str | None = None
                with session_scope() as db2:
                    existing_def = db2.scalar(
                        select(DefectRow)
                        .where(
                            DefectRow.project_id == project_id,
                            DefectRow.version_id == version_id,
                            DefectRow.test_case_id == tc.id,
                            DefectRow.status.notin_(("closed", "rejected_fp")),
                        )
                        .order_by(DefectRow.created_at.desc())
                    )
                    if existing_def is not None or (sc.verification_note or "").strip():
                        sev_fast = (
                            existing_def.severity
                            if existing_def is not None
                            else ("critical" if tc.priority == "P0" else ("major" if tc.priority == "P1" else "minor"))
                        )
                        dtype_fast = existing_def.defect_type if existing_def is not None else "功能/接口缺陷"
                        rc_fast = (
                            (existing_def.root_cause or "") if existing_def is not None else ""
                        ) or (sc.verification_note or f"命中已验证产品缺陷：{res_row.error_message[:600]}")
                        def_row, _ = _upsert_case_defect(
                            db2,
                            project_id=project_id,
                            version_id=version_id,
                            requirement_id=tc.requirement_id,
                            test_case_id=tc.id,
                            source_run_id=run_id,
                            title=f"[{tc.code}] {tc.title}",
                            severity=sev_fast,
                            defect_type=dtype_fast,
                            auto_confirm=auto_confirm,
                            steps=tc.steps or [],
                            expected="; ".join(e.get("text", "") for e in (tc.expectations or [])),
                            actual=res_row.error_message[:1200],
                            root_cause=rc_fast,
                            evidence=merged_evidence,
                            repro_count=max(2, int(existing_def.repro_count or 0) if existing_def else 2),
                            repro_total=max(2, int(existing_def.repro_total or 0) if existing_def else 2),
                            source_kind="regression" if run_kind == "regression" else "executable",
                            created_by={"task_id": task_id, "workflow": "test_execution", "model": model or ""},
                            trace=tc.trace if isinstance(tc.trace, dict) else None,
                        )
                        r_db = db2.get(TestResultRow, res_row.id)
                        if r_db:
                            r_db.diagnosis_category = "product_defect"
                            r_db.diagnosis_reasoning = def_row.root_cause
                            r_db.evidence = merged_evidence
                        fast_defect_code = def_row.code
                if fast_defect_code:
                    emit_task_event(
                        task_id,
                        "triage_reused",
                        f"{tc.code} 命中阶段 5 已实证产品缺陷 {fast_defect_code}，免重审直接关联本次运行证据",
                        {"case_code": tc.code, "defect_code": fast_defect_code},
                    )
                    triage_progress["done"] += 1
                    emit_task_event(
                        task_id,
                        "progress",
                        f"[根因诊断 {triage_progress['done']}/{total_failed}] 用例 {tc.code} -> product_defect",
                        {
                            "done": triage_progress["done"],
                            "total": total_failed,
                            "case_code": tc.code,
                            "verdict": "product_defect",
                            "defect_code": fast_defect_code,
                        },
                    )
                    return fast_defect_code, None

            async with triage_sem:
                repro_count = 1
                repro_total = 1 + repro_times
                evidence_dirs: dict[str, Path] = {exec_rec.id: main_run_dir}
                repro_summaries: list[dict[str, Any]] = [
                    {
                        "run_id": exec_rec.id,
                        "attempt": 1,
                        "outcome": res_row.outcome,
                        "error_message": (res_row.error_message or "")[:1200],
                    }
                ]

                for attempt in range(2, repro_total + 1):
                    with tempfile.TemporaryDirectory(prefix="aqa-repro-") as rtmp:
                        rf = Path(rtmp) / sc.filename
                        rf.write_text(sc.source_code, encoding="utf-8")
                        r_rec = await asyncio.to_thread(
                            _run_pytest_locked,
                            cfg,
                            extra_env,
                            project_id,
                            [rf],
                            "repro",
                            actor=tc.actor,
                            task_id=task_id,
                        )
                    evidence_dirs[r_rec.id] = Store(project_id).run_dir(r_rec.id)
                    r_out = next(
                        (o for o in (r_rec.outcomes or []) if o.test_point_id == tc.code),
                        r_rec.outcomes[0] if r_rec.outcomes else None,
                    )
                    r_outcome = r_out.outcome if r_out else ("passed" if r_rec.exit_code == 0 else "error")
                    if r_outcome != "passed":
                        repro_count += 1
                    if r_out and r_out.evidence:
                        for ev_p in r_out.evidence:
                            if ev_p not in merged_evidence:
                                merged_evidence.append(ev_p)
                    run_tag = f"run:{r_rec.id}"
                    if run_tag not in merged_evidence:
                        merged_evidence.append(run_tag)
                    repro_summaries.append(
                        {
                            "run_id": r_rec.id,
                            "attempt": attempt,
                            "outcome": r_outcome,
                            "error_message": (r_out.message if r_out else "")[:1200],
                        }
                    )

                if repro_times > 0:
                    emit_task_event(
                        task_id,
                        "repro_completed",
                        f"{tc.code} 隔离重跑复现完成：失败 {repro_count}/{repro_total} 次",
                        {"case_code": tc.code, "repro_count": repro_count, "repro_total": repro_total},
                    )

                category = "product_defect"
                defect_type = "其他"
                severity = "critical" if tc.priority == "P0" else ("major" if tc.priority == "P1" else "minor")
                root_cause = f"断言未通过（复现 {repro_count}/{repro_total}）：{res_row.error_message[:600]}"
                healed_ver: int | None = None
                diag_entry: tuple[str, AgentResult] | None = None

                if auto_diagnose and settings.task_token_secret:
                    emit_task_event(
                        task_id,
                        "triage_started",
                        f"开始 AI 根因诊断：{tc.code}（{tc.title}，复现 {repro_count}/{repro_total}）",
                        {"case_code": tc.code, "case_title": tc.title, "repro_count": repro_count, "repro_total": repro_total},
                    )
                    diag, diag_res = await _ai_diagnose_failure(
                        task_id,
                        project_id,
                        tc,
                        sc,
                        res_row,
                        model,
                        version_id=version_id,
                        cfg=cfg,
                        extra_env=extra_env,
                        repro_count=repro_count,
                        repro_total=repro_total,
                        repro_summaries=repro_summaries,
                        evidence_dirs=evidence_dirs,
                    )
                    diag_entry = (f"根因诊断 {tc.code}", diag_res)
                    category = diag.get("category") or category
                    defect_type = diag.get("defect_type") or defect_type
                    severity = diag.get("severity") or severity
                    root_cause = diag.get("root_cause") or root_cause
                    healed_ver = diag.get("healed_script_version")

                created_defect_msg: str | None = None
                defect_event_kind = "defect_created"
                defect_code_out: str | None = None
                with session_scope() as db2:
                    r_db = db2.get(TestResultRow, res_row.id)
                    if r_db:
                        r_db.diagnosis_category = category
                        r_db.diagnosis_reasoning = root_cause
                        r_db.healed_script_version = healed_ver
                        r_db.evidence = merged_evidence
                    if category == "expectation_outdated":
                        tc_db = db2.get(TestCaseRow, tc.id)
                        if tc_db:
                            tc_db.status = "rule_changed"
                    elif category == "product_defect":
                        defect, is_new = _upsert_case_defect(
                            db2,
                            project_id=project_id,
                            version_id=version_id,
                            requirement_id=tc.requirement_id,
                            test_case_id=tc.id,
                            source_run_id=run_id,
                            title=f"[{tc.code}] {tc.title}",
                            severity=severity,
                            defect_type=defect_type,
                            auto_confirm=auto_confirm,
                            steps=tc.steps,
                            expected="; ".join(e.get("text", "") for e in (tc.expectations or [])),
                            actual=res_row.error_message[:1200],
                            root_cause=root_cause,
                            evidence=merged_evidence,
                            repro_count=repro_count,
                            repro_total=repro_total,
                            source_kind="regression" if run_kind == "regression" else "executable",
                            created_by={"task_id": task_id, "workflow": "test_execution", "model": model or ""},
                            trace=tc.trace if isinstance(tc.trace, dict) else None,
                        )
                        defect_code_out = defect.code
                        if is_new:
                            created_defect_msg = f"已自动记录缺陷 {defect.code}（{defect_type}，复现 {repro_count}/{repro_total}）"
                        else:
                            defect_event_kind = "defect_updated"
                            created_defect_msg = f"已归并更新缺陷 {defect.code}（{defect_type}，复现 {repro_count}/{repro_total}）"
                if created_defect_msg:
                    emit_task_event(task_id, defect_event_kind, created_defect_msg)
                triage_progress["done"] += 1
                emit_task_event(
                    task_id,
                    "progress",
                    f"[根因诊断 {triage_progress['done']}/{total_failed}] 用例 {tc.code} -> {category}",
                    {
                        "done": triage_progress["done"],
                        "total": total_failed,
                        "case_code": tc.code,
                        "verdict": category,
                        "defect_code": defect_code_out,
                    },
                )
                return defect_code_out, diag_entry

        if failed_results:
            triage_outputs = await asyncio.gather(*(_process_one_failed(it) for it in failed_results))
            for dcode_out, diag_entry in triage_outputs:
                if dcode_out and dcode_out not in created_defects:
                    created_defects.append(dcode_out)
                if diag_entry is not None:
                    diag_runs.append(diag_entry)

        # 零配置跨账号差分越权自动扫描（复用本次执行采集的 http.jsonl）
        ev_root = main_run_dir / "evidence"
        http_logs = sorted(ev_root.rglob("http.jsonl")) if ev_root.exists() else []
        replay_created = await _auto_record_auth_replay_defects(
            task_id=task_id,
            project_id=project_id,
            version_id=version_id,
            cfg=cfg,
            http_log_paths=http_logs,
            auto_confirm=auto_confirm,
            source_meta={"task_id": task_id, "workflow": "test_execution", "run_id": run_id, "model": model or ""},
        )
        for _did, dcode in replay_created:
            if dcode not in created_defects:
                created_defects.append(dcode)

        finish_payload: dict[str, Any] = {
            "run_id": run_id,
            "failed": len(failed_results),
            "defects": created_defects,
            "auth_replay_defects": len(replay_created),
        }
        if diag_runs:
            finish_payload["agent_telemetry"] = _build_agent_telemetry(diag_runs, ["triage", "pytest-script"])
        _finish_task(task_id, "completed", finish_payload)
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db:
            run_row = db.get(TestRunRow, run_id)
            if run_row:
                run_row.status = "failed"
                run_row.finished_at = datetime.now(UTC)
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


async def _ai_diagnose_failure(
    task_id: str,
    project_id: str,
    tc: TestCaseRow,
    sc: TestScriptRow,
    res_row: TestResultRow,
    model: str | None,
    *,
    version_id: str | None = None,
    cfg: ProjectConfig | None = None,
    extra_env: dict[str, str] | None = None,
    repro_count: int = 1,
    repro_total: int = 1,
    repro_summaries: list[dict[str, Any]] | None = None,
    evidence_dirs: dict[str, Path] | None = None,
) -> tuple[dict[str, Any], AgentResult]:
    if cfg is None or extra_env is None:
        with session_scope() as db:
            cfg, extra_env = db_to_project_config(db, project_id)
    alias = load_models().model_for("failure_triage", model)
    _set_task_model(task_id, alias)
    settings = RuntimeSettings()
    tp = _case_to_test_point(tc)
    old_refs = [AssertionRef.model_validate(a) for a in (sc.assertions or [])]
    diagnosis: dict[str, Any] = {}
    diag_task_id = f"{task_id}-diag-{tc.code}"
    last_heal_run_by_hash: dict[str, Any] = {}

    trace_file, frontend_invariants = _collect_failure_trace_and_invariants(
        tc.code,
        sc.filename,
        res_row.evidence,
        evidence_dirs,
    )
    trace_dissection: dict[str, Any] | None = None
    if trace_file is not None:
        with contextlib.suppress(Exception):
            trace_dissection = await asyncio.to_thread(dissect_trace_zip, trace_file, max_actions=20)

    failure_ctx_payload: dict[str, Any] = {
        "case_code": tc.code,
        "case_title": tc.title,
        "module": tc.module,
        "priority": tc.priority,
        "actor": tc.actor,
        "expectations": tc.expectations or [],
        "trace": tc.trace or {},
        "repro_count": repro_count,
        "repro_total": repro_total,
        "repro_summaries": repro_summaries or [],
        "error_message": res_row.error_message,
        "expectation_results": res_row.expectation_results or [],
        "cleanup_results": res_row.cleanup_results or [],
        "evidence": res_row.evidence or [],
        "script_filename": sc.filename,
        "script_version": sc.version,
    }
    if trace_dissection is not None:
        failure_ctx_payload["trace_dissection"] = trace_dissection
    if frontend_invariants:
        failure_ctx_payload["frontend_invariants"] = frontend_invariants
    ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
        project_id=project_id,
        cfg=cfg,
        extra_env=extra_env,
        sub_task_id=diag_task_id,
        task_id=task_id,
        workflow="failure_triage",
        model=alias,
        version_id=version_id or tc.version_id,
        requirement_id=tc.requirement_id,
        evidence_dirs=evidence_dirs,
        extra_files={"failure_context.json": failure_ctx_payload},
    )

    async def _exec_heal_source(src: str, run_kind: str = "script_trial") -> tuple[Any, Path]:
        with tempfile.TemporaryDirectory(prefix="aqa-heal-") as tmp:
            fp = Path(tmp) / sc.filename
            fp.write_text(src, encoding="utf-8")
            rec = await asyncio.to_thread(
                _run_pytest_locked,
                cfg,
                extra_env,
                project_id,
                [fp],
                run_kind,
                actor=tc.actor,
                task_id=diag_task_id,
            )
        ev_dir = _copy_run_evidence(project_id, rec.id, ctx_state["workdir"])
        return rec, ev_dir

    @tool(
        "run_tests",
        "沙箱隔离试跑修复后的自愈脚本（传 file_path 或 source_code），拷贝运行证据到 evidence/<run_id>/ 并核验运行期断言命中。",
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "source_code": {"type": "string"},
            },
        },
    )
    async def heal_run_tests_tool(args: dict[str, Any]) -> dict[str, Any]:
        src = args.get("source_code")
        if not src:
            rel = str(args.get("file_path") or sc.filename).strip()
            try:
                fp = _resolve_workdir_file(ctx_state["workdir"], rel)
            except ValueError:
                return _text(f"文件路径越界：{rel}", is_error=True)
            if not fp.exists():
                return _text(f"未找到脚本文件：{rel}", is_error=True)
            src = fp.read_text(encoding="utf-8")

        rec, ev_dir = await _exec_heal_source(src, "script_trial")
        last_heal_run_by_hash[_src_hash(src)] = rec
        runtime_errs = verify_runtime_execution(tp, rec)
        return _text(
            {
                "run_id": rec.id,
                "exit_code": rec.exit_code,
                "summary": rec.summary,
                "runtime_errors": runtime_errs,
                "evidence_dir": str(ev_dir),
                "report": format_run_for_agent(rec),
            }
        )

    @tool(
        "submit_diagnosis",
        "提交失败根因诊断；若为 script_issue 并提供 healed_source_code，须通过断言防篡改守卫 + 连续 2 次幂等实跑全绿方可保存自愈版本。",
        {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": ["product_defect", "script_issue", "env_issue", "expectation_outdated"]},
                "defect_type": {"type": "string"},
                "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                "root_cause": {"type": "string"},
                "healed_source_code": {"type": "string"},
            },
            "required": ["category", "root_cause"],
        },
    )
    async def submit_diag(args: dict[str, Any]) -> dict[str, Any]:
        healed_ver: int | None = None
        if args["category"] == "script_issue" and args.get("healed_source_code"):
            healed_src = str(args["healed_source_code"])
            new_analysis = analyze_script(healed_src, tp)
            if not new_analysis.ok:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本未通过 AST 断言守卫：{'；'.join(new_analysis.errors[:3])}",
                    {"case_code": tc.code, "errors": new_analysis.errors},
                )
                return _text({"accepted": False, "errors": new_analysis.errors}, is_error=True)
            problems = compare_for_heal(old_refs, new_analysis.assertions)
            if problems:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本试图削弱或修改断言，已被防篡改守卫拦截",
                    {"case_code": tc.code, "problems": problems},
                )
                return _text(
                    {"accepted": False, "reason": "自愈不允许修改断言，请改判 expectation_outdated", "problems": problems},
                    is_error=True,
                )

            required_runs = max(1, int(getattr(settings, "script_idempotency_runs", 2) or 2))
            digest = _src_hash(healed_src)
            run1 = last_heal_run_by_hash.get(digest)
            errs1 = verify_runtime_execution(tp, run1) if run1 is not None else ["尚未实跑"]
            ev_dir1: Path | None = None
            if run1 is None or errs1:
                run1, ev_dir1 = await _exec_heal_source(healed_src, "script_trial")
                last_heal_run_by_hash[digest] = run1
                errs1 = verify_runtime_execution(tp, run1)
            if errs1:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本第 1 次实跑未通过运行期门禁：{'；'.join(errs1[:3])}",
                    {"case_code": tc.code, "run_id": run1.id, "errors": errs1},
                )
                return _text(
                    {
                        "accepted": False,
                        "stage": "heal_trial_1",
                        "run_id": run1.id,
                        "errors": errs1,
                        "evidence_dir": str(ev_dir1 or (ctx_state["workdir"] / "evidence" / run1.id)),
                        "report": format_run_for_agent(run1),
                    },
                    is_error=True,
                )

            for trial_idx in range(2, required_runs + 1):
                run_n, ev_dir_n = await _exec_heal_source(healed_src, "script_trial")
                errs_n = verify_runtime_execution(tp, run_n)
                if errs_n:
                    last_heal_run_by_hash.pop(digest, None)
                    emit_task_event(
                        task_id,
                        "guard_feedback",
                        f"{tc.code} 自愈脚本连续第 {trial_idx} 次幂等实跑失败：{'；'.join(errs_n[:3])}",
                        {"case_code": tc.code, "run_id": run_n.id, "errors": errs_n},
                    )
                    return _text(
                        {
                            "accepted": False,
                            "stage": f"heal_idempotency_trial_{trial_idx}",
                            "run_id": run_n.id,
                            "errors": errs_n,
                            "evidence_dir": str(ev_dir_n),
                            "report": format_run_for_agent(run_n),
                        },
                        is_error=True,
                    )

            with session_scope() as db2:
                prev_v = db2.scalars(
                    select(TestScriptRow.version).where(TestScriptRow.test_case_id == tc.id).order_by(TestScriptRow.version.desc())
                ).first()
                ver = max(prev_v or sc.version, sc.version) + 1
                db2.add(
                    TestScriptRow(
                        test_case_id=tc.id,
                        test_case_version=tc.version,
                        kind=sc.kind,
                        version=ver,
                        filename=sc.filename,
                        source_code=healed_src,
                        assertions=[a.model_dump() for a in new_analysis.assertions],
                        verification_status="passed",
                        verification_note=f"AI 自愈连续 {required_runs} 次幂等实跑 100% 命中通过",
                        change_reason=f"AI 自动自愈：{args['root_cause'][:120]}",
                        created_by={"task_id": task_id, "model": alias},
                    )
                )
                healed_ver = ver

        diagnosis.update({**args, "healed_script_version": healed_ver})
        heal_note = f"（已通过双跑幂等生成自愈脚本 v{healed_ver}）" if healed_ver else ""
        emit_task_event(
            task_id,
            "triage_submitted",
            f"{tc.code} 根因判定为 {args['category']}{heal_note}：{str(args.get('root_cause') or '')[:140]}",
            {"case_code": tc.code, "category": args["category"], "healed_script_version": healed_ver, "root_cause": args.get("root_cause", "")},
        )
        return _text({"recorded": True, "healed_script_version": healed_ver})

    prompt = f"""# 测试失败深度根因诊断与自愈
失败用例：{tc.code}（{tc.title}）
隔离复现率：**{repro_count}/{repro_total} 次失败**（`{repro_total}/{repro_total}` 倾向稳定必现；部分失败请排查竞态/环境/脏数据）

## 完整证据与上下文挂载
- 失败明细、多次复现摘要、以及预解析的 Playwright `trace_dissection`（若存在 `trace-*.zip`）与 `frontend_invariants`（前端隐性 DOM/控制台/网络异常）：`.aqa-context/failure_context.json`；
- 主运行及全部复现重跑的完整证据（`http.jsonl`、`db.jsonl`、`trace-*.zip`、`screenshot-*.png`、`dom-*.html`、`stdout.txt`、`outcomes.json`）：`.aqa-context/evidence/`；
- 本地源码、`code_map`、Git 历史/Diff、只读数据库与需求原型图：`.aqa-context/`（先读 `.aqa-context/INDEX.md`）；
- 当前脚本源码：
```python
{sc.source_code}
```

## 诊断与自愈步骤
1. 先精读 `.aqa-context/failure_context.json` 中的 `trace_dissection` 与 `frontend_invariants`；如需解剖 `.aqa-context/evidence/` 中其他复现轮次的 `trace-*.zip` 或提取关键帧图片，直接调用 `mcp__aqa__dissect_playwright_trace`，再结合 `http.jsonl` / `db.jsonl` 与 `mcp__aqa__inspect_image` 核验；
2. 调用 `mcp__aqa__git_inspect`（`log`/`diff`/`blame`）与 `query_readonly_db` 定位到具体代码行 `repo:file:line` 或引入 Commit；
3. 若判定为 `script_issue`（如定位器变更、数据准备问题），修复脚本并先用 `mcp__aqa__run_tests` 验证通过，再调用 `mcp__aqa__submit_diagnosis` 提交 `healed_source_code`（不得修改任何断言，且平台将自动执行连续 2 次幂等双跑校验）；
4. 若判定为 `product_defect` / `env_issue` / `expectation_outdated`，直接调用 `mcp__aqa__submit_diagnosis` 给出精准代码级根因。
"""
    task = AgentTask(
        workflow="failure_triage",
        project=cfg,
        model=alias,
        task_id=diag_task_id,
        prompt=prompt,
        label=f"根因诊断 {tc.code}",
        system_append="你是资深测试失败根因诊断与自愈专家，遵循 triage 与 pytest-script 技能，善用 .aqa-context/ 证据、inspect_image 与 git_inspect 精准归因。",
        builtin_tools=ALL_BUILTIN_TOOLS,
        mcp_tools=[*base_tools, heal_run_tests_tool, submit_diag],
        skills=["triage", "pytest-script"],
        max_turns=settings.max_turns_failure_triage,
        extra_read_roots=extra_read_roots,
        prepare_workdir_hook=prepare_hook,
        on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
    )
    res = await run_agent(task, settings)
    return diagnosis, res


def _finish_task(task_id: str, status: str, result: dict[str, Any], error: str = "") -> None:
    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if row:
            row.status = status
            row.result = result
            row.error = error
            row.finished_at = datetime.now(UTC)
    done_ev = {"type": "done", "status": status, "result": result, "error": error}
    event_bus.publish(f"task:{task_id}", done_ev)
    if os.environ.get("AQA_WORKER_STDOUT_EVENTS") == "1" and task_id not in _SUPPRESSED_STDOUT_TASK_IDS:
        print(f"@@AQA_EVENT@@{json.dumps(done_ev, ensure_ascii=False)}", flush=True)


# ---------------------------------------------------------------- AI 深度灰盒自主探索


PERSONA_PROMPTS = {
    "security_auditor": "角色人设【权限与越权审计员】：先读 .aqa-context/code_map/ 权限注解与 db/account_data_map.md，尝试直访受限路由、低权限按钮、跨部门/跨租户靶标 ID，并用 browser_network_log 审查 HTTP 200 JSON 响应体是否泄露前端隐藏的敏感字段，切换高低权限账号对比。",
    "boundary_breaker": "角色人设【边界与异常破坏者】：专挑表单留空、超长字符串、负数/零/极大数、特殊字符、下拉边界、文件上传、快速重复提交、未保存关闭弹窗等异常场景试探，所有写入带 [AQA-TEST] 前缀。",
    "flow_walker": "角色人设【核心业务流程巡检员】：按真实用户习惯走通主流程、列表分页筛选排序、详情跳转、状态流转与返回，结合 query_readonly_db 核查页面展示与数据库落库是否一致。",
    "ux_inspector": "角色人设【交互体验与控制台巡检员】：系统逛完可见菜单、子标签与弹窗，重点捕获白屏、JS 控制台报错、HTTP 4xx/5xx、HTTP 200 业务异常码（business_errors）、Toast/表单校验异常及交互卡死。",
    "cross_surface": "角色人设【多端协同巡检员】：按 .aqa-context/contracts/contracts.md 在发起端执行操作后，用 browser_switch_actor 切换到接收端（如企管端 → 员工端 / PC → H5）验证数据与状态是否实时同步。",
}


async def run_exploration(task_id: str, session_id: str, model: str | None) -> None:
    """运行 AI 深度灰盒自主探索：全量 .aqa-context/ + 弹窗优先分层快照 + 全量 XHR 抓包 + 当场实证与用例/脚本沉淀。"""
    from concurrent.futures import ThreadPoolExecutor

    from aqa.exploration import BrowserExplorerSession

    emit_task_event(task_id, "started", "正在初始化浏览器与灰盒自主探索全量上下文…")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aqa-explorer")
    loop = asyncio.get_running_loop()
    browser_session: BrowserExplorerSession | None = None

    try:
        with session_scope() as db:
            es = db.get(ExplorationSessionRow, session_id)
            if not es:
                raise KeyError(f"探索会话不存在: {session_id}")
            proj = db.get(ProjectRow, es.project_id)
            if not proj:
                raise KeyError("项目不存在")
            cfg, extra_env = db_to_project_config(db, es.project_id)
            rules = db.scalars(
                select(BusinessRuleRow).where(BusinessRuleRow.project_id == es.project_id, BusinessRuleRow.status == "active")
            ).all()

            project_id, project_code, version_id = es.project_id, proj.code, es.version_id
            req_id = es.requirement_id
            surface_code, actor, start_path = es.surface_code, es.actor or None, es.start_path or "/"
            max_steps, allow_destructive = es.max_steps, es.allow_destructive
            charter, persona, title = es.charter, es.persona, es.title
            auto_confirm = proj.auto_confirm_repro_defect

        shot_dir = storage_root() / project_id / version_id / "explorations" / session_id
        browser_session = BrowserExplorerSession(
            cfg, surface_code, shot_dir, max_steps=max_steps, allow_destructive=allow_destructive
        )

        # 1. 启动浏览器并登录起始页面（按测试账号加会话互斥锁防 SSO 互踢）
        emit_task_event(task_id, "browser_start", f"正在打开 {surface_code} 并以账号 {actor or '匿名'} 登录…")

        def _start_locked() -> dict[str, Any]:
            assert browser_session is not None
            with actor_session_lock(project_id, actor):
                return browser_session.start(actor=actor, start_path=start_path)

        init_snap = await loop.run_in_executor(pool, _start_locked)

        def _sync_progress() -> None:
            assert browser_session is not None
            with session_scope() as db2:
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.steps_executed = len(browser_session.steps)
                    row.pages_visited = list(browser_session.visited_urls)
                    row.step_logs = [s.to_dict() for s in browser_session.steps]

        _sync_progress()
        emit_task_event(
            task_id,
            "step",
            f"第 1 步已进入：{init_snap['url']}（发现 {len(init_snap.get('interactive_elements') or [])} 个可交互控件）",
        )

        defect_ids: list[str] = []
        case_ids: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []
        exp_runs_by_hash: dict[str, Any] = {}
        rule_code_to_id = {r.code: r.id for r in rules}
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        alias = load_models().model_for("exploration", model)
        _set_task_model(task_id, alias)
        settings = RuntimeSettings()

        ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
            task_id=task_id,
            workflow="exploration",
            model=alias,
            version_id=version_id,
            requirement_id=req_id,
            extra_allowed_roots=[shot_dir],
            spec_conflicts=spec_conflicts,
        )
        if shot_dir not in extra_read_roots:
            extra_read_roots.append(shot_dir)

        async def _call_browser(fn: Any, label: str) -> dict[str, Any]:
            assert browser_session is not None
            try:
                snap = await loop.run_in_executor(pool, fn)
                _sync_progress()
                errs = (
                    len(snap.get("console_errors") or [])
                    + len(snap.get("failed_requests") or [])
                    + len(snap.get("business_errors") or [])
                    + len(snap.get("ui_anomalies") or [])
                )
                emit_task_event(
                    task_id,
                    "step",
                    f"第 {snap['step']}/{max_steps} 步 {label} -> {snap['url']}" + (f" [捕获 {errs} 个异常]" if errs else ""),
                    {"step": snap["step"], "url": snap["url"], "screenshot": snap.get("screenshot")},
                )
                return _text(snap)
            except Exception as exc:  # noqa: BLE001
                _sync_progress()
                emit_task_event(task_id, "guard_or_err", f"{label} 失败/被拦截：{exc}")
                return _text(f"{label} 未执行：{exc}", is_error=True)

        @tool(
            "browser_snapshot",
            "获取当前页面分层快照（弹窗优先、Toast/表单红字、表格摘要、带编号可交互控件、控制台报错、HTTP 4xx/5xx 与 HTTP 200 业务异常）；支持 scope_selector 局部深挖与分页。",
            {
                "type": "object",
                "properties": {
                    "scope_selector": {"type": "string"},
                    "element_offset": {"type": "integer"},
                    "element_limit": {"type": "integer"},
                },
            },
        )
        async def t_snapshot(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            scope_sel = str(args.get("scope_selector") or "")
            offset = int(args.get("element_offset") or 0)
            limit = int(args.get("element_limit") or 200)

            def _do_snap() -> dict[str, Any]:
                assert browser_session is not None
                try:
                    return browser_session.snapshot(
                        action="snapshot",
                        scope_selector=scope_sel,
                        element_offset=offset,
                        element_limit=limit,
                    )
                except TypeError:
                    return browser_session.snapshot(action="snapshot")

            return await _call_browser(_do_snap, "快照")

        @tool(
            "browser_goto",
            "在白名单域名内跳转到指定相对路径或 URL（如 /#/person-rate）。",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
        async def t_goto(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.goto(args["path"]), f"跳转 {args['path']}")

        @tool(
            "browser_click",
            "点击页面元素：传 snapshot 里的编号（如 '12' 或 '[12]'）、可见文本或 CSS 选择器。高危删除按钮会被安全护栏拦截。",
            {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
        )
        async def t_click(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.click(args["target"]), f"点击 {args['target']}")

        @tool(
            "browser_click_xy",
            "按视口坐标 (x, y) 点击页面元素（适用于 Canvas 图表、无文本图标、SVG 或 iframe 内控件；仍受危险按钮守卫保护）。",
            {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "视口 X 坐标（像素）"},
                    "y": {"type": "integer", "description": "视口 Y 坐标（像素）"},
                },
                "required": ["x", "y"],
            },
        )
        async def t_click_xy(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            xi, yi = int(args["x"]), int(args["y"])
            return await _call_browser(lambda: browser_session.click_xy(xi, yi), f"坐标点击 ({xi},{yi})")

        @tool(
            "browser_fill",
            "在输入框填写文本（target 为编号/placeholder/CSS 选择器；测试数据请带 [AQA-TEST] 前缀）。",
            {"type": "object", "properties": {"target": {"type": "string"}, "value": {"type": "string"}}, "required": ["target", "value"]},
        )
        async def t_fill(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.fill(args["target"], args["value"]), f"填写 {args['target']}")

        @tool(
            "browser_select",
            "选择原生 <select> 或组件库下拉框的选项（target 为编号/标签/CSS，value 为选项文本或 value）。",
            {"type": "object", "properties": {"target": {"type": "string"}, "value": {"type": "string"}}, "required": ["target", "value"]},
        )
        async def t_select(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(
                lambda: browser_session.select_option(args["target"], args["value"]),
                f"下拉选择 {args['target']}={args['value']}",
            )

        @tool(
            "browser_hover",
            "将鼠标悬停在目标元素上以触发悬浮菜单、Tooltip 或操作气泡。",
            {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
        )
        async def t_hover(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.hover(args["target"]), f"悬停 {args['target']}")

        @tool(
            "browser_handle_dialog",
            "预设下一次浏览器原生弹窗（alert/confirm/prompt）的处理方式（accept=true/false, prompt_text）。",
            {
                "type": "object",
                "properties": {
                    "accept": {"type": "boolean"},
                    "prompt_text": {"type": "string"},
                },
            },
        )
        async def t_handle_dialog(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            accept = bool(args.get("accept", True))
            prompt_text = str(args.get("prompt_text") or "")
            try:
                res_obj = await loop.run_in_executor(
                    pool,
                    lambda: browser_session.set_next_dialog_action(accept=accept, prompt_text=prompt_text),
                )
                return _text(res_obj if res_obj is not None else {"configured": True, "accept": accept, "prompt_text": prompt_text})
            except Exception as exc:  # noqa: BLE001
                return _text(f"设置弹窗处理失败：{exc}", is_error=True)

        @tool(
            "browser_upload",
            "向文件上传控件上传工作区内的测试文件（请先在当前工作目录构造测试文件，再传相对路径）。",
            {"type": "object", "properties": {"target": {"type": "string"}, "file_path": {"type": "string"}}, "required": ["target", "file_path"]},
        )
        async def t_upload(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            try:
                resolved = _resolve_workdir_file(ctx_state["workdir"], str(args["file_path"]))
            except ValueError:
                return _text(f"上传文件路径越界，仅允许上传工作区内构造的测试文件：{args['file_path']}", is_error=True)
            if not resolved.exists():
                return _text(f"工作区内未找到上传文件：{args['file_path']}", is_error=True)
            return await _call_browser(
                lambda: browser_session.upload_file(args["target"], str(resolved)),
                f"上传文件 {resolved.name}",
            )

        @tool(
            "browser_network_log",
            "检索本次浏览器会话捕获的 XHR/Fetch 请求与脱敏 JSON 响应明细（可按 URL 关键字过滤，支持审查 HTTP 200 业务异常码与敏感字段越权泄露）。",
            {
                "type": "object",
                "properties": {
                    "url_filter": {"type": "string"},
                    "include_body": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            },
        )
        async def t_network_log(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            url_filter = str(args.get("url_filter") or "")
            include_body = bool(args.get("include_body", True))
            limit = int(args.get("limit") or 20)
            try:
                logs = await loop.run_in_executor(
                    pool,
                    lambda: browser_session.get_network_logs(url_filter=url_filter, include_body=include_body, limit=limit),
                )
                return _text({"count": len(logs), "logs": logs})
            except Exception as exc:  # noqa: BLE001
                return _text(f"读取网络日志失败：{exc}", is_error=True)

        @tool(
            "browser_press",
            "向当前焦点发送按键（如 Enter / Escape / Tab）。",
            {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
        )
        async def t_press(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.press(args["key"]), f"按键 {args['key']}")

        @tool(
            "browser_scroll",
            "滚动当前页面（direction: down 或 up）。",
            {"type": "object", "properties": {"direction": {"type": "string", "enum": ["down", "up"]}}},
        )
        async def t_scroll(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.scroll(args.get("direction", "down")), "滚动")

        @tool("browser_back", "浏览器后退到上一页。", {})
        async def t_back(_args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.back(), "后退")

        @tool(
            "browser_switch_actor",
            "切换测试账号或切换被测端（例如企管端 -> 员工端、低权限 -> 高权限对比验证）。",
            {"type": "object", "properties": {"alias": {"type": "string"}, "surface_code": {"type": "string"}, "path": {"type": "string"}}, "required": ["alias"]},
        )
        async def t_switch(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None

            def _do_switch() -> dict[str, Any]:
                assert browser_session is not None
                with actor_session_lock(project_id, args["alias"]):
                    return browser_session.switch_actor(args["alias"], args.get("surface_code"), args.get("path", "/"))

            return await _call_browser(_do_switch, f"切换账号 {args['alias']}")

        @tool(
            "run_tests",
            "当场在沙箱运行最小复现 pytest 脚本（传 file_path 或 source_code）以实证高价值缺陷或验证沉淀脚本。",
            {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "source_code": {"type": "string"},
                },
            },
        )
        async def t_run_tests(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            src = args.get("source_code")
            fname = "test_exploration_repro.py"
            if not src:
                rel = str(args.get("file_path") or "").strip()
                if not rel:
                    return _text("请提供 file_path 或 source_code", is_error=True)
                try:
                    fp = _resolve_workdir_file(ctx_state["workdir"], rel)
                except ValueError:
                    return _text(f"文件路径越界：{rel}", is_error=True)
                if not fp.exists():
                    return _text(f"未找到脚本文件：{rel}", is_error=True)
                src = fp.read_text(encoding="utf-8")
                fname = fp.name

            cur_actor = browser_session._current_actor or actor
            with tempfile.TemporaryDirectory(prefix="aqa-exp-test-") as tmp:
                tf = Path(tmp) / fname
                tf.write_text(src, encoding="utf-8")
                rec = await asyncio.to_thread(
                    _run_pytest_locked,
                    cfg,
                    extra_env,
                    project_id,
                    [tf],
                    "script_trial",
                    actor=cur_actor,
                    task_id=task_id,
                )
            ev_dir = _copy_run_evidence(project_id, rec.id, ctx_state["workdir"])
            exp_runs_by_hash[_src_hash(src)] = rec
            return _text(
                {
                    "run_id": rec.id,
                    "exit_code": rec.exit_code,
                    "summary": rec.summary,
                    "evidence_dir": str(ev_dir),
                    "report": format_run_for_agent(rec),
                }
            )

        @tool(
            "report_finding",
            "上报自主探索中确认发现的真实缺陷，自动挂载最新截图、http.jsonl 网络抓包证据以及控制台/业务错误日志。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                    "defect_type": {"type": "string"},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "expected": {"type": "string"},
                    "actual": {"type": "string"},
                    "root_cause": {"type": "string"},
                    "step_numbers": {"type": "array", "items": {"type": "integer"}},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "repro_count": {"type": "integer"},
                    "repro_total": {"type": "integer"},
                },
                "required": ["title", "severity", "defect_type", "expected", "actual"],
            },
        )
        async def t_report_finding(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            ev: list[str] = []
            # 1. 关联步骤截图
            req_steps = set(args.get("step_numbers") or [])
            if req_steps:
                for st in browser_session.steps:
                    if st.step in req_steps and st.screenshot:
                        ev.append(f"exploration:{session_id}/{st.screenshot}")
            if browser_session.steps and browser_session.steps[-1].screenshot:
                latest_ref = f"exploration:{session_id}/{browser_session.steps[-1].screenshot}"
                if latest_ref not in ev:
                    ev.append(latest_ref)
            # 2. 全量 XHR 抓包 http.jsonl
            if (shot_dir / "http.jsonl").exists():
                ev.append(f"exploration:{session_id}/http.jsonl")
            # 3. 最近一步的控制台/HTTP/业务错误摘要
            if browser_session.steps:
                last_step = browser_session.steps[-1]
                for ce in (getattr(last_step, "console_errors", None) or [])[:5]:
                    ev.append(f"console: {str(ce)[:240]}")
                for fr in (getattr(last_step, "failed_requests", None) or [])[:5]:
                    ev.append(f"http_error: {json.dumps(fr, ensure_ascii=False)[:240]}")
                for be in (getattr(last_step, "business_errors", None) or [])[:5]:
                    ev.append(f"business_error: {json.dumps(be, ensure_ascii=False)[:240]}")
                for ua in (getattr(last_step, "ui_anomalies", None) or [])[:5]:
                    ev.append(f"ui_anomaly: {json.dumps(ua, ensure_ascii=False)[:240]}")
            for extra_ev in args.get("evidence") or []:
                s_ev = str(extra_ev).strip()
                if s_ev and s_ev not in ev:
                    ev.append(s_ev)

            repro_c = max(1, int(args.get("repro_count") or 1))
            repro_t = max(repro_c, int(args.get("repro_total") or 1))
            finding_steps = args.get("steps") or [f"探索步骤 {len(browser_session.steps)}"]
            finding_title = str(args["title"]).strip()[:300]
            finding_sev = str(args["severity"]).strip().lower()
            finding_type = str(args["defect_type"]).strip()[:64]
            finding_expected = str(args["expected"])
            finding_actual = str(args["actual"])
            finding_rc = str(args.get("root_cause", ""))
            norm_title = re.sub(r"\s+", " ", finding_title.lower())
            # Include latest visited URL as anchor hint so UI/API route matches cross-stage
            anchor_evidence = list(ev)
            if browser_session.steps and getattr(browser_session.steps[-1], "url", ""):
                anchor_evidence.append(str(browser_session.steps[-1].url))
            anchors, bucket = _extract_defect_root_signature(
                finding_title,
                finding_type,
                finding_steps,
                finding_actual,
                finding_rc,
                anchor_evidence,
            )
            merged_flag = False
            ev_count = len(ev)
            with session_scope() as db2:
                dup = _find_cross_stage_duplicate_defect(
                    db2,
                    project_id,
                    version_id,
                    anchors,
                    bucket,
                    norm_title,
                    incoming_source_kind="exploration",
                )
                if dup is not None:
                    _merge_into_existing_defect(
                        dup,
                        severity=finding_sev,
                        defect_type=finding_type,
                        auto_confirm=auto_confirm,
                        steps=finding_steps,
                        expected=finding_expected,
                        actual=finding_actual,
                        root_cause=finding_rc,
                        evidence=ev,
                        repro_count=repro_c,
                        repro_total=repro_t,
                        source_kind="exploration",
                        created_by={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                        requirement_id=req_id,
                    )
                    db2.flush()
                    dcode = dup.code
                    ev_count = len(dup.evidence or [])
                    merged_flag = True
                    if dup.id not in defect_ids:
                        defect_ids.append(dup.id)
                else:
                    dcode = _next_code(db2, DefectRow, project_id, "DEF")
                    d = DefectRow(
                        code=dcode,
                        project_id=project_id,
                        version_id=version_id,
                        requirement_id=req_id,
                        title=finding_title,
                        severity=finding_sev,
                        defect_type=finding_type,
                        status="open" if auto_confirm else "pending_confirm",
                        steps=finding_steps,
                        expected=finding_expected,
                        actual=finding_actual,
                        root_cause=finding_rc,
                        evidence=ev,
                        repro_count=repro_c,
                        repro_total=repro_t,
                        source_kind="exploration",
                        created_by={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                    )
                    db2.add(d)
                    db2.flush()
                    defect_ids.append(d.id)
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.defect_ids = list(defect_ids)
            if merged_flag:
                emit_task_event(
                    task_id,
                    "finding",
                    f"探索复现并归并已有缺陷 {dcode} [{finding_sev}]: {finding_title}",
                    {"defect_code": dcode, "merged": True},
                )
                return _text({"defect_code": dcode, "status": "merged", "evidence_count": ev_count})
            emit_task_event(task_id, "finding", f"发现缺陷 {dcode} [{finding_sev}]: {finding_title}")
            return _text({"defect_code": dcode, "status": "recorded", "evidence_count": ev_count})

        @tool(
            "propose_test_case",
            "把本次探索走出的高价值业务路径沉淀为待审核测试用例草稿（支持附带 trace 溯源与可选 verified_script_code 自动化脚本）。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "module": {"type": "string"},
                    "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                    "kinds": {"type": "array", "items": {"type": "string"}},
                    "surfaces": {"type": "array", "items": {"type": "string"}},
                    "actor": {"type": "string"},
                    "setup_steps": {"type": "array", "items": {"type": "string"}},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "teardown_steps": {"type": "array", "items": {"type": "string"}},
                    "expectations": {"type": "array", "items": _EXPECTATION_ITEM_SCHEMA},
                    "rule_codes": {"type": "array", "items": {"type": "string"}},
                    "trace": _TRACE_SCHEMA,
                    "rationale": {"type": "string"},
                    "verified_script_code": {"type": "string", "description": "可选：经 run_tests 实证后的可重放 pytest 脚本代码"},
                },
                "required": ["title", "dimension", "priority", "steps", "expectations"],
            },
        )
        async def t_propose_case(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
            if args.get("trace"):
                t_errs = _validate_trace_if_needed(
                    args.get("trace"),
                    has_trace_key=True,
                    repo_paths=existing_repo_paths,
                    valid_db_tables=valid_db_tables,
                    require_when_provided=False,
                )
                if t_errs:
                    return _text({"accepted": False, "errors": t_errs}, is_error=True)

            script_code = (args.get("verified_script_code") or "").strip()
            actor_val = str(args.get("actor") or browser_session._current_actor or (actor or ""))
            kinds_val = args.get("kinds") or ["ui", "api"]
            surfaces_val = args.get("surfaces") or [browser_session.surface_code]
            r_ids = [rule_code_to_id[c] for c in (args.get("rule_codes") or []) if c in rule_code_to_id]

            with session_scope() as db2:
                code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                tc = TestCaseRow(
                    code=code,
                    project_id=project_id,
                    version_id=version_id,
                    requirement_id=req_id,
                    title=args["title"],
                    module=args.get("module") or "自主探索沉淀",
                    dimension=args["dimension"],
                    priority=args["priority"],
                    kinds=kinds_val,
                    surfaces=surfaces_val,
                    actor=actor_val,
                    actors=[actor_val] if actor_val else [],
                    setup_steps=args.get("setup_steps") or [f"以账号 {actor_val or '匿名'} 登录 {browser_session.surface_code}"],
                    steps=args["steps"],
                    teardown_steps=args.get("teardown_steps") or ["清理 [AQA-TEST] 临时数据"],
                    expectations=args["expectations"],
                    rule_ids=r_ids,
                    trace=args.get("trace") or {},
                    rationale=args.get("rationale", "AI 自主探索沉淀"),
                    status="in_review",
                    version=1,
                    regression_kind=("ui" if args["dimension"] == "ux" else "api"),
                    created_by={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                )
                script_saved_ver: int | None = None
                script_status: str | None = None
                if script_code:
                    analysis = analyze_script(script_code, _case_to_test_point(tc))
                    if not analysis.ok:
                        return _text({"accepted": False, "errors": analysis.errors}, is_error=True)
                    prev_run = exp_runs_by_hash.get(_src_hash(script_code))
                    rt_ok = prev_run is not None and not verify_runtime_execution(_case_to_test_point(tc), prev_run)
                    script_status = "passed" if rt_ok else "unverified"
                    script_note = "探索实证通过并沉淀" if rt_ok else "探索阶段附带脚本草稿，待执行验证"
                    db2.add(tc)
                    db2.flush()
                    db2.add(
                        TestScriptRow(
                            test_case_id=tc.id,
                            test_case_version=tc.version,
                            kind="regression_api" if kinds_val == ["api"] else "executable",
                            version=1,
                            filename=f"test_{code.lower().replace('-', '_')}.py",
                            source_code=script_code,
                            assertions=[a.model_dump() for a in analysis.assertions],
                            verification_status=script_status,
                            verification_note=script_note,
                            change_reason="AI 自主探索实证沉淀",
                            created_by={"task_id": task_id, "model": alias, "session_id": session_id},
                        )
                    )
                    script_saved_ver = 1
                else:
                    db2.add(tc)
                    db2.flush()

                case_ids.append(tc.id)
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.test_case_ids = list(case_ids)

            emit_task_event(task_id, "case_proposed", f"沉淀测试用例草稿 {code}: {args['title']}")
            return _text({"case_code": code, "script_version": script_saved_ver, "script_verification_status": script_status})

        persona_hint = PERSONA_PROMPTS.get(persona, PERSONA_PROMPTS["security_auditor"])

        # 路由地图制导：提取尚未巡检的前端路由（优先隐藏/管理/高敏路由），直接驱动浏览器覆盖盲区
        route_guide_section = ""
        with contextlib.suppress(Exception):
            with session_scope() as db_rg:
                prior_es = db_rg.scalars(
                    select(ExplorationSessionRow).where(
                        ExplorationSessionRow.project_id == project_id,
                        ExplorationSessionRow.version_id == version_id,
                    )
                ).all()
                visited_all = [u for row in prior_es for u in (row.pages_visited or []) if u]
                repos_rg = collect_project_repos(db_rg, project_id)
            ledger_rg = await asyncio.to_thread(
                _load_project_coverage_ledger, project_id, cfg, repos_rg, visited_urls=visited_all
            )
            uncovered_fe = (ledger_rg.get("uncovered_frontend_routes") or [])[:15]
            if uncovered_fe:
                route_lines = [
                    f"- {'[高优/隐藏]' if r.get('high_priority') else '[未访问]'} `{r['path']}`（组件：{r.get('component') or r.get('file') or '-'}）"
                    for r in uncovered_fe
                ]
                route_guide_section = (
                    "\n## 源码前端路由地图制导清单（优先使用 `browser_goto` 巡检未访问/隐藏路由）\n"
                    "以下路由提取自项目前端源码且尚未充分巡检（`browser_goto` 会自动适配 `/#/` Hash 路由）；"
                    "请优先跳转巡检：1) 普通/匿名账号直接访问管理/后台/敏感路由是否存在前端路由守卫缺失；"
                    "2) 页面 `ui_anomalies` 与 XHR 是否返回未脱敏敏感字段或 5xx 报错；"
                    "3) 表单/搜索框使用无害边界输入（空值、0、负数、`[AQA-TEST]`）验证校验与转义：\n"
                    + "\n".join(route_lines)
                    + "\n"
                )

        prompt = f"""# AI 深度灰盒自主探索任务
标题：{title}
探索章程：{charter}
{persona_hint}
最大步数预算：{max_steps} 步（当前已在第 1 步）
{route_guide_section}
## 先读图谱再狩猎（全量上下文位于 `.aqa-context/`）
- 先阅读 `.aqa-context/INDEX.md`、`.aqa-context/code_map/coverage_ledger.md`、`.aqa-context/code_map/code_risk_hints.md`、`.aqa-context/code_map/`（全仓路由/受限接口/权限指令）、`.aqa-context/git/hotspots.md`、`.aqa-context/db/<db>/account_data_map.md`、`.aqa-context/rules/` 与 `.aqa-context/contracts/` 制定高价值灰盒狩猎清单；
- 浏览器工具已全面升级：每次快照附带 `som_screenshot`（带 `[idx]` 编号框的视觉标注图 `step-NNN-som.jpg`）、`aria_snapshot`（无障碍语义树）与 `ui_anomalies`（破图、卡死 loading、H5 横向溢出、白屏、React/Vue hydration 告警、网络请求失败）；支持 `browser_click_xy`（Canvas/图标坐标点击兜底）、`browser_select`、`browser_hover`、`browser_handle_dialog`、`browser_upload`、`browser_network_log`（审查 HTTP 200 `business_errors` 与敏感字段越权泄露），以及 `mcp__aqa__scan_cross_actor_auth`（随时发起只读跨账号差分越权扫描，探索结束后平台也会自动复扫一次）；截图保存在 `{shot_dir}`，可随时调 `mcp__aqa__inspect_image` 结合原型图与 `som_screenshot` 视觉走查；
- 发现高价值缺陷时，可当场调用 `probe_api` 或写最小复现脚本调 `run_tests` 实证，随后立即 `report_finding` 并用 `propose_test_case`（附 `trace` 与可选 `verified_script_code`）沉淀回归用例。

## 初始页面快照（第 1 步）
```json
{json.dumps(init_snap, ensure_ascii=False, indent=2)}
```
"""
        task = AgentTask(
            workflow="exploration",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label=f"自主探索智能体 ({persona})",
            system_append="你是资深灰盒探索式测试与安全审计专家，遵循 exploration 技能，先读 .aqa-context/ 图谱再系统操作真实浏览器与 XHR 日志狩猎真实缺陷。",
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[
                *base_tools,
                t_snapshot,
                t_goto,
                t_click,
                t_click_xy,
                t_fill,
                t_select,
                t_hover,
                t_handle_dialog,
                t_upload,
                t_network_log,
                t_press,
                t_scroll,
                t_back,
                t_switch,
                t_run_tests,
                t_report_finding,
                t_propose_case,
            ],
            skills=["exploration"],
            max_turns=max(settings.max_turns_exploration, max_steps * 3),
            extra_read_roots=extra_read_roots,
            prepare_workdir_hook=prepare_hook,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 开始深度灰盒自主探索…")
        res = await run_agent(task, settings)

        _sync_progress()

        # 零配置跨账号差分越权自动扫描（复用本次探索采集的 http.jsonl）
        exp_http_log = shot_dir / "http.jsonl"
        replay_created: list[tuple[str, str]] = []
        if exp_http_log.exists():
            replay_created = await _auto_record_auth_replay_defects(
                task_id=task_id,
                project_id=project_id,
                version_id=version_id,
                cfg=cfg,
                http_log_paths=[exp_http_log],
                auto_confirm=auto_confirm,
                source_meta={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                requirement_id=req_id,
            )
            for did, _dcode in replay_created:
                if did not in defect_ids:
                    defect_ids.append(did)

        partial_ok = res.status == "max_turns" and (len(browser_session.steps) > 1 or bool(defect_ids) or bool(case_ids))
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        err_text = "" if partial_ok else "; ".join(res.errors)
        with session_scope() as db2:
            row = db2.get(ExplorationSessionRow, session_id)
            if row:
                row.status = final_status
                row.model = alias
                row.defect_ids = list(defect_ids)
                row.summary = res.result_text[:4000] or f"共执行 {len(browser_session.steps)} 步，访问 {len(browser_session.visited_urls)} 个页面。"
                row.error = err_text
                row.finished_at = datetime.now(UTC)
        _finish_task(
            task_id,
            final_status,
            {
                "session_id": session_id,
                "steps": len(browser_session.steps),
                "pages": len(browser_session.visited_urls),
                "defects": len(defect_ids),
                "auth_replay_defects": len(replay_created),
                "proposed_cases": len(case_ids),
                "spec_conflicts": spec_conflicts,
                "agent_telemetry": _build_agent_telemetry([("自主探索", res)], ["exploration"], context_manifest=ctx_state["manifest"]),
            },
            error=err_text,
        )
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db2:
            row = db2.get(ExplorationSessionRow, session_id)
            if row:
                row.status = "failed"
                row.error = f"{type(exc).__name__}: {exc}"
                row.finished_at = datetime.now(UTC)
        _finish_task(task_id, "failed", {"session_id": session_id}, error=f"{type(exc).__name__}: {exc}")
    finally:
        if browser_session is not None:
            with contextlib.suppress(Exception):
                await loop.run_in_executor(pool, browser_session.close)
        pool.shutdown(wait=False)


# ---------------------------------------------------------------- 一键项目全自动 AI 测试流水线（7 阶段全智能体串联）

_AUTOPILOT_STAGE_DEFS: list[tuple[str, str]] = [
    ("context_warmup", "原生上下文与代码/库表图谱预热"),
    ("rule_extraction", "业务规则与多端契约提炼"),
    ("case_design", "五维用例生成与红蓝对抗补漏"),
    ("case_review_and_lock", "全版本综合评审修订与自动锁定"),
    ("script_generation", "自动化脚本生成与双跑幂等验证"),
    ("test_execution", "沙箱测试执行与失败根因自愈诊断"),
    ("exploration_and_report", "多人设灰盒自主探索与版本测试报告"),
]

_AUTOPILOT_STAGE_STATUS_CN: dict[str, str] = {
    "pending": "等待中",
    "running": "进行中",
    "completed": "已完成",
    "skipped": "已跳过",
    "warning": "有告警",
    "failed": "失败",
}

_AUTOPILOT_PERSONA_TITLES: dict[str, str] = {
    "security_auditor": "权限越权与敏感数据灰盒探索",
    "ux_inspector": "全站菜单交互与控制台报错巡检",
    "boundary_breaker": "表单边界与异常输入破坏探索",
    "flow_walker": "核心业务主流程与数据对账巡检",
    "cross_surface": "多端协同状态同步自主探索",
}

_AUTOPILOT_DEFAULT_PROMPT = (
    "基于项目已录入的代码库、系统入口、数据库画像与测试账号，"
    "全面设计覆盖核心业务流、权限越权、参数边界、数据对账与跨端协同的测试用例"
)


def _pick_autopilot_actor(accounts: list[ProjectAccountRow], persona: str) -> str:
    if not accounts:
        return ""
    default_actor = accounts[0].alias
    if persona not in ("flow_walker", "boundary_breaker", "security_auditor"):
        return default_actor
    low_keywords = (
        "customer",
        "buyer",
        "client",
        "emp",
        "staff",
        "user",
        "pm",
        "viewer",
        "guest",
        "member",
        "normal",
        "low",
        "operator",
    )
    admin_keywords = ("admin", "super", "root", "owner")
    for acc in accounts:
        blob = f"{acc.alias} {acc.role} {acc.description}".lower()
        if any(k in blob for k in low_keywords) and not any(k in blob for k in admin_keywords):
            return acc.alias
    non_admin = [acc for acc in accounts if not any(k in f"{acc.alias} {acc.role}".lower() for k in admin_keywords)]
    if non_admin:
        return non_admin[0].alias
    return default_actor


_AUTOPILOT_MILESTONE_EVENTS: set[str] = {
    "test_cases_saved",
    "cases_saved",
    "script_verified",
    "script_saved",
    "defect_created",
    "defect_updated",
    "finding",
    "step",
    "spec_conflict_reported",
    "progress",
}


def _query_live_asset_counts(db: Session, project_id: str, version_id: str) -> dict[str, int]:
    cases_cnt = int(
        db.scalar(
            select(func.count())
            .select_from(TestCaseRow)
            .where(
                TestCaseRow.project_id == project_id,
                TestCaseRow.version_id == version_id,
                TestCaseRow.status.notin_(("deprecated", "rejected")),
            )
        )
        or 0
    )
    scripts_cnt = int(
        db.scalar(
            select(func.count())
            .select_from(TestScriptRow)
            .join(TestCaseRow, TestScriptRow.test_case_id == TestCaseRow.id)
            .where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)
        )
        or 0
    )
    defects_cnt = int(
        db.scalar(
            select(func.count())
            .select_from(DefectRow)
            .where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.status != "rejected_fp",
            )
        )
        or 0
    )
    return {"cases": cases_cnt, "scripts": scripts_cnt, "defects": defects_cnt}


def _persist_live_progress(
    master_task_id: str,
    *,
    stage_index: int | None,
    stage_key: str,
    stage_label: str,
    latest_message: str,
    event_type: str,
    project_id: str | None = None,
    version_id: str | None = None,
) -> dict[str, Any]:
    updated_at = datetime.now(UTC).isoformat()
    counts: dict[str, int] = {"cases": 0, "scripts": 0, "defects": 0}
    with session_scope() as db:
        if project_id and version_id:
            counts = _query_live_asset_counts(db, project_id, version_id)
        live_progress: dict[str, Any] = {
            "stage_index": stage_index,
            "stage_key": stage_key,
            "label": stage_label,
            "latest_message": latest_message[:500],
            "event_type": event_type,
            "counts": counts,
            "updated_at": updated_at,
        }
        row = db.get(AgentTaskRow, master_task_id)
        if row:
            cur = dict(row.result or {})
            cur["live_progress"] = live_progress
            row.result = cur
    return live_progress


def _format_stateful_flows_block(
    stateful_flows: list[dict[str, Any]],
    *,
    shard_module: str | None = None,
    shard_endpoints: list[dict[str, Any]] | None = None,
    include_all: bool = False,
) -> str:
    """将覆盖率账本中的 stateful_flows 压缩渲染为可供 Stage 3 分片/自主设计使用的长链路交易与对账蓝图。"""
    if not stateful_flows:
        return ""
    picked: list[dict[str, Any]] = []
    if include_all:
        picked = [f for f in stateful_flows if isinstance(f, dict)][:4]
    else:
        mk_low = (shard_module or "").strip().lower()
        shard_paths = {
            str(e.get("path") or "").strip().lower()
            for e in (shard_endpoints or [])
            if isinstance(e, dict) and e.get("path")
        }
        for fl in stateful_flows:
            if not isinstance(fl, dict):
                continue
            eps = fl.get("matched_endpoints") or fl.get("endpoints") or []
            ep_blob = " ".join(str(x).lower() for x in eps)
            meta_blob = f"{fl.get('id') or ''} {fl.get('name') or ''} {fl.get('title') or ''} {ep_blob}".lower()
            if (mk_low and mk_low in meta_blob) or any(p and p in ep_blob for p in shard_paths):
                picked.append(fl)
    if not picked:
        return ""

    lines = ["### 跨接口长链路交易与账实对账蓝图"]
    for fl in picked[:4]:
        fname = str(fl.get("title") or fl.get("name") or fl.get("id") or "核心交易链路").strip()
        fdesc = str(fl.get("description") or fl.get("summary") or "").strip()
        eps = [str(e).strip() for e in (fl.get("matched_endpoints") or fl.get("endpoints") or []) if str(e).strip()]
        invs = [str(iv).strip() for iv in (fl.get("invariants") or []) if str(iv).strip()]
        lines.append(f"- **{fname}**" + (f"：{fdesc}" if fdesc else ""))
        if eps:
            lines.append("  - 关联接口：" + "、".join(f"`{e}`" for e in eps[:12]))
        if invs:
            lines.append("  - 必检不变量与账实对账：" + "；".join(invs[:6]))
    return "\n".join(lines) + "\n"


async def _run_child_stage(
    master_task_id: str,
    stage_key: str,
    stage_label: str,
    child_task_id: str,
    coro: Any,
    *,
    stage_index: int | None = None,
    project_id: str | None = None,
    version_id: str | None = None,
) -> tuple[str, dict[str, Any], str]:
    """执行子阶段工作流协程，实时将子任务非 done 事件转发至主全自动任务，并同步里程碑进度至 live_progress。"""
    q = event_bus.subscribe(f"task:{child_task_id}")
    _SUPPRESSED_STDOUT_TASK_IDS.add(child_task_id)

    def _forward_event(ev: dict[str, Any]) -> None:
        ev_type = str(ev.get("type") or "")
        if not ev_type or ev_type == "done":
            return
        raw_data = ev.get("data")
        ev_msg = str(ev.get("message", "") or "")
        prefixed_msg = f"[{stage_label}] {ev_msg}"
        merged_data = {
            **(raw_data if isinstance(raw_data, dict) else {}),
            "autopilot_stage": stage_key,
            "child_task_id": child_task_id,
        }
        emit_task_event(
            master_task_id,
            ev_type,
            prefixed_msg,
            merged_data,
        )
        if ev_type in _AUTOPILOT_MILESTONE_EVENTS:
            live_prog = _persist_live_progress(
                master_task_id,
                stage_index=stage_index,
                stage_key=stage_key,
                stage_label=stage_label,
                latest_message=prefixed_msg,
                event_type=ev_type,
                project_id=project_id,
                version_id=version_id,
            )
            emit_task_event(
                master_task_id,
                "autopilot_progress",
                prefixed_msg,
                {
                    "autopilot_stage": stage_key,
                    "child_task_id": child_task_id,
                    "source_event": ev_type,
                    "live_progress": live_prog,
                },
            )

    async def _pump() -> None:
        while True:
            ev = await q.get()
            if ev.get("type") == "done":
                break
            _forward_event(ev)

    pump_task = asyncio.create_task(_pump())
    child_task = asyncio.create_task(coro)
    try:
        await child_task
    except asyncio.CancelledError:
        if not child_task.done():
            child_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await child_task
        with session_scope() as db:
            crow = db.get(AgentTaskRow, child_task_id)
            if crow and crow.status == "running":
                crow.status = "cancelled"
                crow.error = "主全自动流水线已取消"
                crow.finished_at = datetime.now(UTC)
        raise
    finally:
        pump_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pump_task
        while not q.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                _forward_event(q.get_nowait())
        event_bus.unsubscribe(f"task:{child_task_id}", q)
        _SUPPRESSED_STDOUT_TASK_IDS.discard(child_task_id)

    with session_scope() as db:
        crow = db.get(AgentTaskRow, child_task_id)
        if not crow:
            return "failed", {}, "子任务记录不存在"
        return crow.status, dict(crow.result or {}), crow.error or ""


def _aggregate_child_telemetry(child_task_ids: list[str], fallback_model: str = "") -> dict[str, Any]:
    """汇总全部子任务的智能体深度遥测指标（轮数、耗时、Token、费用、工具调用、守卫拦截、子智能体与最新上下文清单）。"""
    model_alias = ""
    upstream_model = ""
    provider = ""
    protocol = ""
    total_turns = 0
    duration_ms = 0
    duration_api_ms = 0
    in_tok = 0
    out_tok = 0
    cache_read = 0
    cache_create = 0
    total_tokens = 0
    cost_sum = 0.0
    has_cost = False
    tool_calls: dict[str, int] = {}
    guard_denials = 0
    skills: list[str] = []
    sub_agents: list[dict[str, Any]] = []
    final_summary = ""
    latest_manifest: dict[str, Any] | None = None

    if child_task_ids:
        with session_scope() as db:
            rows = db.scalars(select(AgentTaskRow).where(AgentTaskRow.id.in_(child_task_ids))).all()
            by_id = {r.id: r for r in rows}
            ordered = [by_id[cid] for cid in child_task_ids if cid in by_id]
            snapshots = [(r.workflow, r.model, dict(r.result or {})) for r in ordered]

        for _wf, c_model, res in snapshots:
            tel = res.get("agent_telemetry")
            if not isinstance(tel, dict) or not tel:
                if not model_alias and c_model:
                    model_alias = c_model
                continue
            if not model_alias and (tel.get("model_alias") or c_model):
                model_alias = str(tel.get("model_alias") or c_model)
            if not upstream_model and tel.get("upstream_model"):
                upstream_model = str(tel["upstream_model"])
            if not provider and tel.get("provider"):
                provider = str(tel["provider"])
            if not protocol and tel.get("protocol"):
                protocol = str(tel["protocol"])

            total_turns += int(tel.get("total_turns") or 0)
            duration_ms += int(tel.get("duration_ms") or 0)
            duration_api_ms += int(tel.get("duration_api_ms") or 0)
            c_in = int(tel.get("input_tokens") or 0)
            c_out = int(tel.get("output_tokens") or 0)
            c_cr = int(tel.get("cache_read_tokens") or 0)
            c_cc = int(tel.get("cache_creation_tokens") or 0)
            c_tot = int(tel.get("total_tokens") or 0) or (c_in + c_out + c_cr + c_cc)
            in_tok += c_in
            out_tok += c_out
            cache_read += c_cr
            cache_create += c_cc
            total_tokens += c_tot

            if tel.get("total_cost_usd") is not None:
                cost_sum += float(tel["total_cost_usd"])
                has_cost = True
            for tool_name, cnt in (tel.get("tool_calls") or {}).items():
                tool_calls[tool_name] = tool_calls.get(tool_name, 0) + int(cnt or 0)
            guard_denials += int(tel.get("guard_denials_count") or 0)
            for sk in tel.get("skills") or []:
                if sk and sk not in skills:
                    skills.append(str(sk))
            for sa in tel.get("sub_agents") or []:
                if isinstance(sa, dict):
                    sub_agents.append(sa)
            if tel.get("final_summary"):
                final_summary = str(tel["final_summary"])[:3000]
            if tel.get("context_manifest"):
                latest_manifest = tel["context_manifest"]

    return {
        "model_alias": model_alias or fallback_model,
        "upstream_model": upstream_model,
        "provider": provider,
        "protocol": protocol,
        "total_turns": total_turns,
        "duration_ms": duration_ms,
        "duration_api_ms": duration_api_ms,
        "total_cost_usd": round(cost_sum, 6) if has_cost else None,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_create,
        "total_tokens": total_tokens,
        "tool_calls": tool_calls,
        "total_tool_calls": sum(tool_calls.values()),
        "guard_denials_count": guard_denials,
        "skills": skills,
        "final_summary": final_summary,
        "sub_agents": sub_agents,
        "context_manifest": latest_manifest,
    }


def _collect_autopilot_counts(project_id: str, version_id: str, exploration_session_ids: list[str]) -> dict[str, int]:
    with session_scope() as db:
        rules_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(BusinessRuleRow)
                .where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")
            )
            or 0
        )
        contracts_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(SurfaceContractRow)
                .where(SurfaceContractRow.project_id == project_id)
            )
            or 0
        )
        cases_total = int(
            db.scalar(
                select(func.count())
                .select_from(TestCaseRow)
                .where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == version_id,
                    TestCaseRow.status.notin_(("deprecated", "rejected")),
                )
            )
            or 0
        )
        cases_approved = int(
            db.scalar(
                select(func.count())
                .select_from(TestCaseRow)
                .where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == version_id,
                    TestCaseRow.status == "approved",
                )
            )
            or 0
        )
        cases_regression = int(
            db.scalar(
                select(func.count())
                .select_from(TestCaseRow)
                .where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == version_id,
                    TestCaseRow.in_regression.is_(True),
                )
            )
            or 0
        )
        scripts_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(TestScriptRow)
                .join(TestCaseRow, TestScriptRow.test_case_id == TestCaseRow.id)
                .where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)
            )
            or 0
        )
        defects_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(DefectRow)
                .where(
                    DefectRow.project_id == project_id,
                    DefectRow.version_id == version_id,
                    DefectRow.status != "rejected_fp",
                )
            )
            or 0
        )
        reports_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(TestReportRow)
                .where(TestReportRow.project_id == project_id, TestReportRow.version_id == version_id)
            )
            or 0
        )
    return {
        "rules": rules_cnt,
        "contracts": contracts_cnt,
        "cases_total": cases_total,
        "cases_approved": cases_approved,
        "cases_regression": cases_regression,
        "scripts": scripts_cnt,
        "defects": defects_cnt,
        "explorations": len(exploration_session_ids),
        "reports": reports_cnt,
    }


async def run_full_auto_pipeline(
    task_id: str,
    project_id: str,
    version_id: str,
    options: dict[str, Any],
    model: str | None,
) -> None:
    """一键项目全自动 AI 测试主控编排（7 阶段全智能体串联，独立子任务隔离与 SSE 实时聚合）。"""
    model = (model or "").strip() or None
    stages: list[dict[str, Any]] = [
        {
            "key": key,
            "label": label,
            "status": "pending",
            "child_task_id": None,
            "summary": "",
            "metrics": {},
        }
        for key, label in _AUTOPILOT_STAGE_DEFS
    ]
    child_task_ids: list[str] = []
    run_id: str | None = None
    report_id: str | None = None
    report_quality_score: float | None = None
    report_gate_decision = ""
    exploration_session_ids: list[str] = []
    exploration_sub_status = "skipped"
    resolved_version_id = ""
    version_name = ""
    master_alias = model or ""

    def _stages_snapshot() -> list[dict[str, Any]]:
        return [dict(item, metrics=dict(item.get("metrics") or {})) for item in stages]

    def _update_stage(
        idx: int,
        status: str,
        summary: str = "",
        *,
        child_task_id: str | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        st = stages[idx]
        st["status"] = status
        if summary:
            st["summary"] = summary
        if child_task_id is not None:
            st["child_task_id"] = child_task_id
        if metrics is not None:
            st["metrics"] = {**(st.get("metrics") or {}), **metrics}
        snap = _stages_snapshot()
        status_cn = _AUTOPILOT_STAGE_STATUS_CN.get(status, status)
        msg = f"[{idx + 1}/{len(stages)}] {st['label']} · {status_cn}" + (f"：{st['summary']}" if st["summary"] else "")
        with session_scope() as db:
            live_counts = (
                _query_live_asset_counts(db, project_id, resolved_version_id)
                if resolved_version_id
                else {"cases": 0, "scripts": 0, "defects": 0}
            )
            row = db.get(AgentTaskRow, task_id)
            if row:
                cur = dict(row.result or {})
                cur["stages"] = snap
                cur["child_task_ids"] = list(child_task_ids)
                if resolved_version_id:
                    cur["version_id"] = resolved_version_id
                    cur["version_name"] = version_name
                cur["live_progress"] = {
                    "stage_index": idx + 1,
                    "stage_key": st["key"],
                    "label": st["label"],
                    "latest_message": msg[:500],
                    "event_type": "autopilot_stage",
                    "counts": live_counts,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                row.result = cur
        emit_task_event(
            task_id,
            "autopilot_stage",
            msg,
            {
                "stage": st["key"],
                "label": st["label"],
                "stage_index": idx + 1,
                "total_stages": len(stages),
                "status": status,
                "summary": st["summary"],
                "stages": snap,
            },
        )

    def _create_child_task(workflow_name: str, payload: dict[str, Any], created_by_val: str) -> str:
        with session_scope() as db:
            crow = AgentTaskRow(
                project_id=project_id,
                version_id=resolved_version_id,
                workflow=workflow_name,
                status="running",
                model=model or "",
                payload={**payload, "parent_task_id": task_id},
                created_by=created_by_val,
            )
            db.add(crow)
            db.flush()
            cid = crow.id
        child_task_ids.append(cid)
        return cid

    try:
        # 解析项目、操作人、目标版本（为空时自动复用最新版本或创建 v1.0.0）
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError(f"项目不存在: {project_id}")
            master_row = db.get(AgentTaskRow, task_id)
            created_by = (
                (master_row.created_by if master_row and master_row.created_by else "")
                or str(options.get("created_by") or "autopilot")
            )
            candidate_vid = (version_id or str(options.get("version_id") or "")).strip()
            ver_row = db.get(VersionRow, candidate_vid) if candidate_vid else None
            if not ver_row or ver_row.project_id != project_id:
                ver_row = db.scalar(
                    select(VersionRow)
                    .where(VersionRow.project_id == project_id, VersionRow.status == "active")
                    .order_by(VersionRow.created_at.desc())
                )
                if not ver_row:
                    ver_row = db.scalar(
                        select(VersionRow)
                        .where(VersionRow.project_id == project_id)
                        .order_by(VersionRow.created_at.desc())
                    )
                if not ver_row:
                    ver_row = VersionRow(
                        project_id=project_id,
                        name="v1.0.0",
                        description="全自动 AI 测试初始版本",
                        status="active",
                    )
                    db.add(ver_row)
                    db.flush()
            resolved_version_id = ver_row.id
            version_name = ver_row.name
            if master_row and not master_row.version_id:
                master_row.version_id = resolved_version_id

        master_alias = load_models().model_for("full_auto", model)
        _set_task_model(task_id, master_alias)

        emit_task_event(
            task_id,
            "started",
            f"启动项目全自动 AI 测试流水线（版本 {version_name}，模型路由 {master_alias}，共 7 个阶段）",
            {"project_id": project_id, "version_id": resolved_version_id, "version_name": version_name},
        )

        # ---- Stage 1: 原生上下文与代码/库表图谱预热
        _update_stage(0, "running", "正在刷新全仓 code_map 语义图谱与只读数据库深层画像…")
        try:
            ctx_status = await asyncio.to_thread(ProjectContextHub.refresh_project_context, project_id, None, True)
            refreshed = ctx_status.get("refreshed") or {}
            cm_apis = int(refreshed.get("backend_apis_count") or 0)
            cm_routes = int(refreshed.get("frontend_routes_count") or 0)
            db_list = ctx_status.get("databases") or []
            db_errors = [str(d.get("name") or "unknown") for d in db_list if d.get("error")]
            repo_cnt = len(ctx_status.get("repos") or [])
            if db_errors:
                _update_stage(
                    0,
                    "warning",
                    f"图谱预热完成（代码仓 {repo_cnt} 个、接口 {cm_apis} 个、路由 {cm_routes} 个；部分只读库离线：{', '.join(db_errors)}）",
                    metrics={
                        "repos": repo_cnt,
                        "backend_apis": cm_apis,
                        "frontend_routes": cm_routes,
                        "databases": len(db_list),
                        "offline_databases": db_errors,
                    },
                )
            else:
                _update_stage(
                    0,
                    "completed",
                    f"图谱预热完成（代码仓 {repo_cnt} 个、后端接口 {cm_apis} 个、前端路由 {cm_routes} 个、只读库 {len(db_list)} 个）",
                    metrics={
                        "repos": repo_cnt,
                        "backend_apis": cm_apis,
                        "frontend_routes": cm_routes,
                        "databases": len(db_list),
                    },
                )
        except Exception as exc:  # noqa: BLE001
            _update_stage(
                0,
                "warning",
                f"上下文预热遇到非阻断告警，已继续后续阶段：{type(exc).__name__}: {str(exc)[:180]}",
                metrics={"error": f"{type(exc).__name__}: {exc}"},
            )

        # ---- Stage 2: 业务规则与多端契约提炼
        if options.get("run_rule_extraction", True):
            rule_child_id = _create_child_task(
                "rule_extraction",
                {"knowledge_doc_ids": [], "scan_repos": True},
                created_by,
            )
            _update_stage(1, "running", "正在扫描代码库与知识库并提炼业务规则与多端契约…", child_task_id=rule_child_id)
            r_status, r_res, r_err = await _run_child_stage(
                task_id,
                "rule_extraction",
                stages[1]["label"],
                rule_child_id,
                run_rule_extraction(rule_child_id, project_id, [], True, model),
                stage_index=2,
                project_id=project_id,
                version_id=resolved_version_id,
            )
            r_created = len(r_res.get("rules_created") or [])
            r_updated = len(r_res.get("rules_updated") or [])
            c_saved = len(r_res.get("contracts_saved") or [])
            if r_status == "completed":
                _update_stage(
                    1,
                    "completed",
                    f"规则提炼完成：新增 {r_created} 条、更新 {r_updated} 条、多端契约 {c_saved} 条",
                    child_task_id=rule_child_id,
                    metrics={"rules_created": r_created, "rules_updated": r_updated, "contracts_saved": c_saved},
                )
            else:
                _update_stage(
                    1,
                    "warning",
                    f"规则提炼阶段存在告警（已新增 {r_created} 条），继续后续用例设计：{r_err[:160]}",
                    child_task_id=rule_child_id,
                    metrics={"rules_created": r_created, "rules_updated": r_updated, "contracts_saved": c_saved, "error": r_err},
                )
        else:
            _update_stage(1, "skipped", "已按配置跳过业务规则与多端契约提炼")

        # ---- Stage 3: 五维用例生成与红蓝对抗补漏
        dimensions = list(options.get("dimensions") or ["functional", "ux", "unit", "security", "integration"])
        target_cases = int(options.get("target_cases") or options.get("target") or 30)
        max_shards = max(1, min(20, int(options.get("max_shards") or 6)))
        custom_prompt = str(options.get("custom_prompt") or "").strip()
        req_filter = [str(r).strip() for r in (options.get("requirement_ids") or []) if str(r).strip()]

        with session_scope() as db:
            req_stmt = select(RequirementRow).where(
                RequirementRow.project_id == project_id,
                RequirementRow.version_id == resolved_version_id,
                RequirementRow.status == "active",
            )
            if req_filter:
                req_stmt = req_stmt.where(RequirementRow.id.in_(req_filter))
            req_rows = db.scalars(req_stmt.order_by(RequirementRow.created_at)).all()
            req_targets = [(r.id, r.title) for r in req_rows]

        stage3_created_ids: list[str] = []
        stage3_child_ids: list[str] = []
        stage3_errors: list[str] = []

        if req_targets:
            for req_idx, (req_id, req_title) in enumerate(req_targets, 1):
                design_child_id = _create_child_task(
                    "case_design",
                    {
                        "requirement_id": req_id,
                        "dimensions": dimensions,
                        "target": target_cases,
                        "custom_prompt": custom_prompt,
                    },
                    created_by,
                )
                stage3_child_ids.append(design_child_id)
                _update_stage(
                    2,
                    "running",
                    f"正在为需求 [{req_idx}/{len(req_targets)}]「{req_title}」设计五维用例并执行红蓝对抗补漏…",
                    child_task_id=design_child_id,
                )
                d_status, d_res, d_err = await _run_child_stage(
                    task_id,
                    "case_design",
                    stages[2]["label"],
                    design_child_id,
                    run_case_design(
                        design_child_id,
                        project_id,
                        resolved_version_id,
                        req_id,
                        dimensions,
                        target_cases,
                        model,
                        custom_prompt=custom_prompt,
                    ),
                    stage_index=3,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                for cid in d_res.get("created_case_ids") or []:
                    if cid not in stage3_created_ids:
                        stage3_created_ids.append(cid)
                if d_status != "completed":
                    stage3_errors.append(f"{req_title}: {d_err or d_status}")
        else:
            auto_prompt = custom_prompt or _AUTOPILOT_DEFAULT_PROMPT
            picked_shards: list[dict[str, Any]] = []
            stateful_flows: list[dict[str, Any]] = []
            if not custom_prompt:
                with contextlib.suppress(Exception):
                    with session_scope() as db_sh:
                        cfg_sh, _ = db_to_project_config(db_sh, project_id)
                        repos_sh = collect_project_repos(db_sh, project_id)
                    ledger_sh = await asyncio.to_thread(_load_project_coverage_ledger, project_id, cfg_sh, repos_sh)
                    stateful_flows = list(ledger_sh.get("stateful_flows") or [])
                    uncovered_shards = [
                        s for s in (ledger_sh.get("shards") or []) if int(s.get("uncovered_count") or 0) > 0
                    ]
                    if int(ledger_sh.get("total_apis") or 0) >= 20 and len(uncovered_shards) >= 2:
                        picked_shards = uncovered_shards[: min(max_shards, len(uncovered_shards))]

            if picked_shards:
                per_shard_target = max(5, min(15, (target_cases + len(picked_shards) - 1) // len(picked_shards)))
                shard_sem = asyncio.Semaphore(4)
                shard_names = [s["module_key"] for s in picked_shards]
                _update_stage(
                    2,
                    "running",
                    f"未上传版本需求，已启用覆盖率驱动模块分片模式（{len(picked_shards)} 片并行：{', '.join(shard_names)}）…",
                )

                async def _run_one_shard(s_idx: int, shard: dict[str, Any]) -> tuple[list[str], str | None]:
                    mk = shard["module_key"]
                    ep_lines = [
                        f"- `{e['method']} {e['path']}` (`{e.get('file') or '-'}:{e.get('line') or 0}`, auth={e.get('auth') or []})"
                        for e in (shard.get("uncovered_endpoints") or [])[:35]
                    ]
                    hint_lines = [
                        f"- [{h.get('severity')}/{h.get('kind')}] `{h.get('endpoint') or (str(h.get('file') or '') + ':' + str(h.get('line') or 0))}` -> {h.get('qa_goal')}"
                        for h in (shard.get("uncovered_risk_hints") or [])[:20]
                    ]
                    flow_block = _format_stateful_flows_block(
                        stateful_flows,
                        shard_module=mk,
                        shard_endpoints=shard.get("uncovered_endpoints") or [],
                        include_all=(s_idx == 1),
                    )
                    shard_prompt = (
                        f"【核心业务模块分片 {s_idx}/{len(picked_shards)}：`{mk}`】请严格聚焦本分片尚未覆盖的核心业务接口与主流程"
                        f"（避免与其他分片重复，已存在用例见 `.aqa-context/assets/test_cases.md`），"
                        f"为本模块设计 {per_shard_target} 条高价值、可执行、可防误报的五维测试用例——**优先覆盖核心业务主流程、状态流转、金额/库存/折扣/数据一致性对账与业务边界校验**（兼顾基础数据归属权限，不纠结生僻密码学或 CTF 攻击）：\n"
                        + ("### 本分片未覆盖接口\n" + "\n".join(ep_lines) + "\n" if ep_lines else "")
                        + ("### 本分片灰盒源码静态高危线索（需设计真实断言动态实证）\n" + "\n".join(hint_lines) + "\n" if hint_lines else "")
                        + flow_block
                    )
                    design_child_id = _create_child_task(
                        "case_design",
                        {
                            "requirement_id": None,
                            "module_shard": mk,
                            "dimensions": dimensions,
                            "target": per_shard_target,
                            "custom_prompt": shard_prompt,
                        },
                        created_by,
                    )
                    stage3_child_ids.append(design_child_id)
                    async with shard_sem:
                        d_status, d_res, d_err = await _run_child_stage(
                            task_id,
                            "case_design",
                            f"{stages[2]['label']}·分片[{mk}]",
                            design_child_id,
                            run_case_design(
                                design_child_id,
                                project_id,
                                resolved_version_id,
                                None,
                                dimensions,
                                per_shard_target,
                                model,
                                custom_prompt=shard_prompt,
                            ),
                            stage_index=3,
                            project_id=project_id,
                            version_id=resolved_version_id,
                        )
                    return list(d_res.get("created_case_ids") or []), (None if d_status == "completed" else f"{mk}: {d_err or d_status}")

                shard_results = await asyncio.gather(
                    *(_run_one_shard(i, sh) for i, sh in enumerate(picked_shards, start=1))
                )
                for cids, serr in shard_results:
                    for cid in cids:
                        if cid not in stage3_created_ids:
                            stage3_created_ids.append(cid)
                    if serr:
                        stage3_errors.append(serr)
            else:
                flow_block = _format_stateful_flows_block(stateful_flows, include_all=True)
                full_auto_prompt = f"{auto_prompt}\n{flow_block}".strip() if flow_block else auto_prompt
                design_child_id = _create_child_task(
                    "case_design",
                    {
                        "requirement_id": None,
                        "dimensions": dimensions,
                        "target": target_cases,
                        "custom_prompt": full_auto_prompt,
                    },
                    created_by,
                )
                stage3_child_ids.append(design_child_id)
                _update_stage(
                    2,
                    "running",
                    "未上传版本需求，已启用项目自主全量分析模式设计五维用例并执行红蓝对抗补漏…",
                    child_task_id=design_child_id,
                )
                d_status, d_res, d_err = await _run_child_stage(
                    task_id,
                    "case_design",
                    stages[2]["label"],
                    design_child_id,
                    run_case_design(
                        design_child_id,
                        project_id,
                        resolved_version_id,
                        None,
                        dimensions,
                        target_cases,
                        model,
                        custom_prompt=full_auto_prompt,
                    ),
                    stage_index=3,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                for cid in d_res.get("created_case_ids") or []:
                    if cid not in stage3_created_ids:
                        stage3_created_ids.append(cid)
                if d_status != "completed":
                    stage3_errors.append(d_err or d_status)

        stage3_status = "completed" if not stage3_errors else ("warning" if stage3_created_ids else "failed")
        stage3_summary = (
            f"共生成 {len(stage3_created_ids)} 条五维用例（含红蓝对抗补漏，模式={'按需求' if req_targets else '自主全量'}）"
            if not stage3_errors
            else f"生成 {len(stage3_created_ids)} 条用例，部分存在告警：{'; '.join(stage3_errors)[:180]}"
        )
        _update_stage(
            2,
            stage3_status,
            stage3_summary,
            child_task_id=stage3_child_ids[-1] if stage3_child_ids else None,
            metrics={
                "mode": "requirements" if req_targets else "autonomous",
                "requirements_count": len(req_targets),
                "created_cases": len(stage3_created_ids),
                "child_task_ids": stage3_child_ids,
                **({"errors": stage3_errors} if stage3_errors else {}),
            },
        )

        # ---- Stage 4: 全版本综合评审修订与自动锁定
        _update_stage(3, "running", "正在汇总版本待评审用例并执行综合评审修订与自动锁定…")
        with session_scope() as db:
            candidate_cases = db.scalars(
                select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                )
            ).all()
            candidate_ids = [c.id for c in candidate_cases]

        review_child_id: str | None = None
        review_warning = ""
        review_metrics: dict[str, Any] = {"candidates": len(candidate_ids)}
        if options.get("run_case_review", True) and candidate_ids:
            review_child_id = _create_child_task(
                "case_review",
                {"requirement_id": None, "checklist_id": None, "auto_fix": True, "case_ids": candidate_ids},
                created_by,
            )
            _update_stage(
                3,
                "running",
                f"正在对 {len(candidate_ids)} 条待审用例开展全版本综合评审、自动修订与补漏…",
                child_task_id=review_child_id,
            )
            rv_status, rv_res, rv_err = await _run_child_stage(
                task_id,
                "case_review_and_lock",
                stages[3]["label"],
                review_child_id,
                run_case_review(
                    review_child_id,
                    project_id,
                    resolved_version_id,
                    None,
                    None,
                    True,
                    model,
                    case_ids=candidate_ids,
                ),
                stage_index=4,
                project_id=project_id,
                version_id=resolved_version_id,
            )
            review_metrics.update(
                {
                    "auto_fixed": int(rv_res.get("auto_fixed") or 0),
                    "rejected": int(rv_res.get("rejected") or 0),
                    "supplemented": len(rv_res.get("supplemented_case_ids") or []),
                }
            )
            if rv_status != "completed":
                review_warning = rv_err or rv_status

        now = datetime.now(UTC)
        newly_approved_ids: list[str] = []
        regression_added_ids: list[str] = []
        with session_scope() as db:
            to_lock = db.scalars(
                select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                )
            ).all()
            for tc in to_lock:
                tc.status = "approved"
                tc.locked_hash = expectation_hash(tc.expectations or [])
                tc.reviewed_by = created_by
                tc.reviewed_at = now
                if tc.priority in ("P0", "P1"):
                    tc.in_regression = True
                    regression_added_ids.append(tc.id)
                newly_approved_ids.append(tc.id)
            db.flush()
            approved_all = db.scalars(
                select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status == "approved",
                )
            ).all()
            total_approved = len(approved_all)
            total_regression = sum(1 for c in approved_all if c.in_regression)

        if total_approved == 0:
            err_msg = "当前版本经设计与评审后无有效可锁定的测试用例（0 条通过），流水线已提前终止"
            _update_stage(
                3,
                "failed",
                err_msg,
                child_task_id=review_child_id,
                metrics={**review_metrics, "newly_approved": 0, "total_approved": 0, "regression_total": 0},
            )
            telemetry = _aggregate_child_telemetry(child_task_ids, fallback_model=master_alias)
            counts = _collect_autopilot_counts(project_id, resolved_version_id, exploration_session_ids)
            _finish_task(
                task_id,
                "failed",
                {
                    "version_id": resolved_version_id,
                    "version_name": version_name,
                    "stages": _stages_snapshot(),
                    "child_task_ids": child_task_ids,
                    "counts": counts,
                    "run_id": run_id,
                    "report_id": report_id,
                    "exploration_session_ids": exploration_session_ids,
                    "exploration_status": exploration_sub_status,
                    "agent_telemetry": telemetry,
                },
                error=err_msg,
            )
            return

        stage4_status = "warning" if review_warning else "completed"
        stage4_summary = (
            f"已自动审核锁定 {len(newly_approved_ids)} 条用例（版本累计生效 {total_approved} 条，P0/P1 回归池 {total_regression} 条）"
            + (f"；评审告警：{review_warning[:120]}" if review_warning else "")
        )
        _update_stage(
            3,
            stage4_status,
            stage4_summary,
            child_task_id=review_child_id,
            metrics={
                **review_metrics,
                "newly_approved": len(newly_approved_ids),
                "total_approved": total_approved,
                "regression_total": total_regression,
            },
        )

        # ---- Stage 5: 自动化脚本生成与双跑幂等验证
        script_kind = str(options.get("script_kind") or "executable")
        if options.get("run_script_and_execute", True):
            with session_scope() as db:
                approved_cases = db.scalars(
                    select(TestCaseRow)
                    .where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == resolved_version_id,
                        TestCaseRow.status == "approved",
                    )
                    .order_by(TestCaseRow.code)
                ).all()
                approved_ids = [c.id for c in approved_cases]
                existing_scripts = (
                    db.scalars(select(TestScriptRow).where(TestScriptRow.test_case_id.in_(approved_ids))).all()
                    if approved_ids
                    else []
                )
                covered_pairs = {(s.test_case_id, s.test_case_version) for s in existing_scripts}
                missing_script_ids = [c.id for c in approved_cases if (c.id, c.version) not in covered_pairs]
                case_ids_for_script = missing_script_ids if missing_script_ids else ([] if existing_scripts else approved_ids)

            if not case_ids_for_script:
                _update_stage(
                    4,
                    "skipped",
                    f"全部 {len(approved_ids)} 条已锁定用例均已有对应版本的自动化脚本，已跳过重复生成",
                    metrics={"target_cases": 0, "existing_scripts": len(existing_scripts)},
                )
            else:
                sg_child_id = _create_child_task(
                    "script_generation",
                    {"case_ids": case_ids_for_script, "kind": script_kind},
                    created_by,
                )
                _update_stage(
                    4,
                    "running",
                    f"正在为 {len(case_ids_for_script)} 条已锁定用例生成自动化脚本（{script_kind}）并执行双跑幂等验证…",
                    child_task_id=sg_child_id,
                )
                sg_status, sg_res, sg_err = await _run_child_stage(
                    task_id,
                    "script_generation",
                    stages[4]["label"],
                    sg_child_id,
                    run_script_generation(sg_child_id, project_id, case_ids_for_script, script_kind, model),
                    stage_index=5,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                scripts_list = sg_res.get("scripts") or []
                saved_cnt = sum(1 for item in scripts_list if item.get("script_version"))
                passed_cnt = sum(1 for item in scripts_list if item.get("verification_status") == "passed")
                defect_cnt = sum(1 for item in scripts_list if item.get("verification_status") == "product_defect")
                unverified_cnt = sum(1 for item in scripts_list if item.get("verification_status") == "unverified")
                if sg_status == "completed":
                    _update_stage(
                        4,
                        "completed",
                        f"已生成并落库 {saved_cnt}/{len(case_ids_for_script)} 份脚本（双跑通过 {passed_cnt}、命中产品缺陷 {defect_cnt}、待验证 {unverified_cnt}）",
                        child_task_id=sg_child_id,
                        metrics={
                            "target_cases": len(case_ids_for_script),
                            "saved": saved_cnt,
                            "passed": passed_cnt,
                            "product_defect": defect_cnt,
                            "unverified": unverified_cnt,
                        },
                    )
                else:
                    _update_stage(
                        4,
                        "warning",
                        f"脚本生成存在告警（已落库 {saved_cnt} 份）：{sg_err[:160]}",
                        child_task_id=sg_child_id,
                        metrics={"target_cases": len(case_ids_for_script), "saved": saved_cnt, "error": sg_err},
                    )
        else:
            _update_stage(4, "skipped", "已按配置跳过自动化脚本生成")

        # ---- Stage 6: 沙箱测试执行与失败根因自愈诊断
        if options.get("run_script_and_execute", True):
            with session_scope() as db:
                approved_cases = db.scalars(
                    select(TestCaseRow)
                    .where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == resolved_version_id,
                        TestCaseRow.status == "approved",
                    )
                    .order_by(TestCaseRow.code)
                ).all()
                approved_ids = [c.id for c in approved_cases]
                scripted_case_ids = (
                    set(db.scalars(select(TestScriptRow.test_case_id).where(TestScriptRow.test_case_id.in_(approved_ids))).all())
                    if approved_ids
                    else set()
                )
                exec_case_ids = [c.id for c in approved_cases if c.id in scripted_case_ids]

            if not exec_case_ids:
                _update_stage(
                    5,
                    "warning",
                    "当前版本暂无可执行脚本，已跳过沙箱测试执行",
                    metrics={"executable_cases": 0},
                )
            else:
                with session_scope() as db:
                    run_row = TestRunRow(
                        project_id=project_id,
                        version_id=resolved_version_id,
                        kind="requirement",
                        scope={"case_ids": exec_case_ids, "source": "full_auto"},
                        status="running",
                        model=model or "",
                        triggered_by=created_by,
                    )
                    db.add(run_row)
                    db.flush()
                    run_id = run_row.id
                exec_child_id = _create_child_task(
                    "test_execution",
                    {
                        "run_id": run_id,
                        "case_ids": exec_case_ids,
                        "kind": "requirement",
                        "auto_diagnose": True,
                    },
                    created_by,
                )
                _update_stage(
                    5,
                    "running",
                    f"正在沙箱执行 {len(exec_case_ids)} 条自动化脚本并对失败项执行隔离复现与根因自愈诊断…",
                    child_task_id=exec_child_id,
                    metrics={"run_id": run_id, "executable_cases": len(exec_case_ids)},
                )
                ex_status, ex_res, ex_err = await _run_child_stage(
                    task_id,
                    "test_execution",
                    stages[5]["label"],
                    exec_child_id,
                    run_test_execution(
                        exec_child_id,
                        project_id,
                        resolved_version_id,
                        run_id,
                        exec_case_ids,
                        "requirement",
                        True,
                        model,
                    ),
                    stage_index=6,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                with session_scope() as db:
                    fin_run = db.get(TestRunRow, run_id)
                    run_summary = dict(fin_run.summary or {}) if fin_run else {}
                defects_from_run = list(ex_res.get("defects") or [])
                if ex_status == "completed":
                    _update_stage(
                        5,
                        "completed",
                        f"沙箱执行完成：总计 {run_summary.get('total', len(exec_case_ids))} 条，"
                        f"通过 {run_summary.get('passed', 0)}、失败 {run_summary.get('failed', 0)}、异常 {run_summary.get('error', 0)}"
                        + (f"，自动沉淀缺陷 {len(defects_from_run)} 个" if defects_from_run else ""),
                        child_task_id=exec_child_id,
                        metrics={
                            "run_id": run_id,
                            "executable_cases": len(exec_case_ids),
                            "summary": run_summary,
                            "defects": defects_from_run,
                        },
                    )
                else:
                    _update_stage(
                        5,
                        "warning",
                        f"沙箱执行阶段出现告警：{ex_err[:180]}",
                        child_task_id=exec_child_id,
                        metrics={"run_id": run_id, "executable_cases": len(exec_case_ids), "error": ex_err},
                    )
        else:
            _update_stage(5, "skipped", "已按配置跳过沙箱测试执行与根因诊断")

        # ---- Stage 7: 多人设灰盒自主探索与版本测试报告
        _update_stage(6, "running", "正在执行多人设灰盒自主探索并生成版本测试报告…")
        exploration_note = ""
        exploration_warnings: list[str] = []
        exploration_child_ids: list[str] = []

        # 7a: 灰盒浏览器自主探索
        if options.get("run_exploration", True):
            with session_scope() as db:
                all_surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
                ui_surfaces = [
                    s for s in all_surfaces if s.kind in ("web", "h5", "miniapp") and (s.base_url or "").strip()
                ]
                ui_surfaces.sort(key=lambda s: 0 if s.kind == "web" else 1)
                target_surface_code = ui_surfaces[0].code if ui_surfaces else ""
                accounts = list(
                    db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
                )
                persona_actor_map = {
                    p_key: _pick_autopilot_actor(accounts, p_key) for p_key in PERSONA_PROMPTS
                }
                cfg_exp, _ = db_to_project_config(db, project_id)

            if not target_surface_code:
                exploration_sub_status = "skipped"
                exploration_note = "未配置 Web/H5 页面访问地址，已自动跳过浏览器探索"
                emit_task_event(
                    task_id,
                    "progress",
                    f"[{stages[6]['label']}] {exploration_note}",
                    {"autopilot_stage": "exploration_and_report", "exploration_status": "skipped"},
                )
            else:
                raw_personas = options.get("exploration_personas")
                default_personas = ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"]
                if len(ui_surfaces) >= 2 and raw_personas is None:
                    default_personas.append("cross_surface")
                personas = [
                    p
                    for p in (raw_personas if raw_personas is not None else default_personas)
                    if p in PERSONA_PROMPTS
                ]
                if not personas and raw_personas is None:
                    personas = list(default_personas)
                max_steps = max(5, min(500, int(options.get("exploration_max_steps") or 45)))

                if not personas:
                    exploration_sub_status = "skipped"
                    exploration_note = "未指定有效探索人设，已跳过浏览器探索"
                else:
                    # 探索前置账号登录体检：探测所选账号是否可正常认证，失效时告警并自动回退至同角色/其他可用账号
                    if accounts:
                        auth_mgr = AuthManager(cfg_exp)
                        actor_login_ok: dict[str, bool] = {}
                        actor_login_err: dict[str, str] = {}
                        account_by_alias = {a.alias: a for a in accounts}

                        async def _check_actor_login(alias_name: str) -> bool:
                            if not alias_name:
                                return True
                            if alias_name in actor_login_ok:
                                return actor_login_ok[alias_name]
                            try:
                                await asyncio.to_thread(auth_mgr.api_session, alias_name)
                                actor_login_ok[alias_name] = True
                                return True
                            except Exception as exc:  # noqa: BLE001
                                actor_login_ok[alias_name] = False
                                actor_login_err[alias_name] = f"{type(exc).__name__}: {str(exc)[:180]}"
                                return False

                        for persona in personas:
                            picked = persona_actor_map.get(persona, "")
                            if not picked or await _check_actor_login(picked):
                                continue
                            picked_role = (account_by_alias[picked].role or "").lower() if picked in account_by_alias else ""
                            same_role_cands = [
                                a.alias
                                for a in accounts
                                if a.alias != picked and (a.role or "").lower() == picked_role
                            ]
                            other_cands = [
                                a.alias for a in accounts if a.alias != picked and a.alias not in same_role_cands
                            ]
                            fallback_alias = ""
                            for cand in (*same_role_cands, *other_cands):
                                if await _check_actor_login(cand):
                                    fallback_alias = cand
                                    break
                            if fallback_alias:
                                persona_actor_map[persona] = fallback_alias
                                emit_task_event(
                                    task_id,
                                    "exploration_auth_warning",
                                    f"[{stages[6]['label']}] 账号 {picked} 登录预检失败（{actor_login_err.get(picked, 'unknown')}），"
                                    f"人设 {persona} 已自动回退至可用账号 {fallback_alias}",
                                    {
                                        "autopilot_stage": "exploration_and_report",
                                        "persona": persona,
                                        "failed_actor": picked,
                                        "fallback_actor": fallback_alias,
                                        "error": actor_login_err.get(picked, ""),
                                    },
                                )
                            else:
                                emit_task_event(
                                    task_id,
                                    "exploration_auth_warning",
                                    f"[{stages[6]['label']}] 账号 {picked} 登录预检失败且无可用回退账号（{actor_login_err.get(picked, 'unknown')}），"
                                    f"人设 {persona} 将继续尝试浏览器探索",
                                    {
                                        "autopilot_stage": "exploration_and_report",
                                        "persona": persona,
                                        "failed_actor": picked,
                                        "fallback_actor": None,
                                        "error": actor_login_err.get(picked, ""),
                                    },
                                )

                    exp_sem = asyncio.Semaphore(2)
                    _update_stage(
                        6,
                        "running",
                        f"正在并发执行 {len(personas)} 个角色人设的灰盒自主探索（{', '.join(personas)}）…",
                    )

                    async def _run_one_persona(persona: str) -> tuple[str, str, str | None]:
                        actor_alias = persona_actor_map.get(persona, "")
                        p_title = f"[全自动] {_AUTOPILOT_PERSONA_TITLES.get(persona, persona)}"
                        p_charter = (
                            f"全自动 AI 测试流水线自主探索（人设：{persona}，端：{target_surface_code}，"
                            f"账号：{actor_alias or '匿名'}）。{PERSONA_PROMPTS.get(persona, '')}"
                        )
                        exp_child_id = _create_child_task(
                            "exploration",
                            {
                                "persona": persona,
                                "surface_code": target_surface_code,
                                "actor": actor_alias,
                                "max_steps": max_steps,
                            },
                            created_by,
                        )
                        with session_scope() as db_es:
                            es_row = ExplorationSessionRow(
                                project_id=project_id,
                                version_id=resolved_version_id,
                                requirement_id=None,
                                title=p_title,
                                charter=p_charter,
                                persona=persona,
                                surface_code=target_surface_code,
                                actor=actor_alias,
                                start_path="/",
                                max_steps=max_steps,
                                allow_destructive=False,
                                status="running",
                                model=model or "",
                                task_id=exp_child_id,
                                created_by=created_by,
                            )
                            db_es.add(es_row)
                            db_es.flush()
                            session_id = es_row.id
                            crow = db_es.get(AgentTaskRow, exp_child_id)
                            if crow:
                                crow.payload = {**(crow.payload or {}), "session_id": session_id}

                        warn_msg: str | None = None
                        async with exp_sem:
                            _update_stage(
                                6,
                                "running",
                                f"正在执行灰盒自主探索（人设 {persona}，端 {target_surface_code}，账号 {actor_alias or '匿名'}）…",
                                child_task_id=exp_child_id,
                            )
                            try:
                                exp_status, _exp_res, exp_err = await _run_child_stage(
                                    task_id,
                                    "exploration_and_report",
                                    f"{stages[6]['label']}·{persona}",
                                    exp_child_id,
                                    run_exploration(exp_child_id, session_id, model),
                                    stage_index=7,
                                    project_id=project_id,
                                    version_id=resolved_version_id,
                                )
                                if exp_status != "completed":
                                    warn_msg = f"{persona}: {exp_err or exp_status}"
                            except Exception as exc:  # noqa: BLE001
                                warn_msg = f"{persona}: {type(exc).__name__}: {exc}"
                        return exp_child_id, session_id, warn_msg

                    exp_results = await asyncio.gather(*(_run_one_persona(p) for p in personas))
                    for exp_child_id, session_id, warn_msg in exp_results:
                        exploration_child_ids.append(exp_child_id)
                        exploration_session_ids.append(session_id)
                        if warn_msg:
                            exploration_warnings.append(warn_msg)

                    if exploration_warnings:
                        exploration_sub_status = "warning"
                        exploration_note = (
                            f"已执行 {len(exploration_session_ids)} 次浏览器探索，"
                            f"部分存在告警（不影响报告生成）：{'; '.join(exploration_warnings)[:160]}"
                        )
                    else:
                        exploration_sub_status = "completed"
                        exploration_note = f"已完成 {len(exploration_session_ids)} 个角色人设的灰盒浏览器探索"
        else:
            exploration_sub_status = "skipped"
            exploration_note = "已按配置跳过浏览器自主探索"

        # 7b: 版本测试报告生成
        report_note = ""
        if options.get("generate_report", True):
            with session_scope() as db:
                proj = db.get(ProjectRow, project_id)
                ver = db.get(VersionRow, resolved_version_id)
                if proj and ver:
                    tpl = db.scalar(
                        select(ReportTemplateRow)
                        .where((ReportTemplateRow.project_id == project_id) | (ReportTemplateRow.project_id.is_(None)))
                        .order_by(ReportTemplateRow.project_id.desc(), ReportTemplateRow.is_default.desc())
                    )
                    md_text, html_text, stats = render_version_report(db, proj, ver, tpl.template_md if tpl else None)
                    rep = TestReportRow(
                        project_id=project_id,
                        version_id=resolved_version_id,
                        template_id=tpl.id if tpl else None,
                        title=f"{proj.name} · {ver.name} 全自动 AI 测试报告",
                        content_md=md_text,
                        content_html=html_text,
                        stats=stats,
                        created_by=created_by,
                    )
                    db.add(rep)
                    db.flush()
                    report_id = rep.id
                    gate_info = (stats or {}).get("gate") or {}
                    report_quality_score = gate_info.get("quality_score")
                    report_gate_decision = str(gate_info.get("decision") or "")
            if report_id:
                emit_task_event(
                    task_id,
                    "report_generated",
                    f"已自动生成版本测试报告（评分 {report_quality_score} / 门禁 {report_gate_decision}）",
                    {
                        "report_id": report_id,
                        "quality_score": report_quality_score,
                        "gate_decision": report_gate_decision,
                    },
                )
                report_note = f"已生成版本测试报告（质量评分 {report_quality_score}，门禁 {report_gate_decision}）"
        else:
            report_note = "已按配置跳过版本测试报告生成"

        stage7_parts = [p for p in (exploration_note, report_note) if p]
        if exploration_sub_status == "warning":
            stage7_status = "warning"
        elif not options.get("run_exploration", True) and not options.get("generate_report", True):
            stage7_status = "skipped"
        else:
            stage7_status = "completed"

        _update_stage(
            6,
            stage7_status,
            "；".join(stage7_parts),
            child_task_id=exploration_child_ids[-1] if exploration_child_ids else None,
            metrics={
                "exploration_status": exploration_sub_status,
                "exploration_note": exploration_note,
                "exploration_session_ids": exploration_session_ids,
                "exploration_warnings": exploration_warnings,
                "report_id": report_id,
                "quality_score": report_quality_score,
                "gate_decision": report_gate_decision,
            },
        )

        # ---- 聚合全链路遥测与资产计数并结束主任务
        telemetry = _aggregate_child_telemetry(child_task_ids, fallback_model=master_alias)
        counts = _collect_autopilot_counts(project_id, resolved_version_id, exploration_session_ids)
        final_live_progress = {
            "stage_index": len(stages),
            "stage_key": stages[-1]["key"],
            "label": stages[-1]["label"],
            "latest_message": f"[{len(stages)}/{len(stages)}] 全自动 AI 测试流水线已完成",
            "event_type": "done",
            "counts": {
                "cases": counts.get("cases_total", 0),
                "scripts": counts.get("scripts", 0),
                "defects": counts.get("defects", 0),
            },
            "updated_at": datetime.now(UTC).isoformat(),
        }
        final_result: dict[str, Any] = {
            "version_id": resolved_version_id,
            "version_name": version_name,
            "stages": _stages_snapshot(),
            "child_task_ids": child_task_ids,
            "counts": counts,
            "live_progress": final_live_progress,
            "run_id": run_id,
            "report_id": report_id,
            "exploration_session_ids": exploration_session_ids,
            "exploration_status": exploration_sub_status,
            "quality_score": report_quality_score,
            "gate_decision": report_gate_decision,
            "agent_telemetry": telemetry,
        }
        _finish_task(task_id, "completed", final_result)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        telemetry = _aggregate_child_telemetry(child_task_ids, fallback_model=master_alias)
        counts = (
            _collect_autopilot_counts(project_id, resolved_version_id, exploration_session_ids)
            if resolved_version_id
            else {}
        )
        _finish_task(
            task_id,
            "failed",
            {
                "version_id": resolved_version_id,
                "version_name": version_name,
                "stages": _stages_snapshot(),
                "child_task_ids": child_task_ids,
                "counts": counts,
                "run_id": run_id,
                "report_id": report_id,
                "exploration_session_ids": exploration_session_ids,
                "exploration_status": exploration_sub_status,
                "agent_telemetry": telemetry,
            },
            error=f"{type(exc).__name__}: {exc}",
        )

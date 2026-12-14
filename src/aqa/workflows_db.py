"""数据库驱动的平台工作流引擎（规则提炼 / 用例设计 / 用例评审 / 脚本生成 / 测试执行与失败诊断 / 自主探索）与实时 SSE 事件总线。

所有后台 AI 任务均走 Claude Agent SDK -> Provider Proxy；
确定性执行、只读库守卫、断言防削弱守卫、运行期 100% 命中与双跑幂等门禁、账号会话互斥锁和数据清理均由平台控制面执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import re
import shutil
import socket
import tempfile
import threading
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

from aqa.agent import prompts as _agent_prompts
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
from aqa.ingest.legacy_cases import (
    LegacyCasesParseReport,
    filter_legacy_report,
    render_legacy_cases_markdown,
)
from aqa.ingest.parser import scan_local_repo_summary
from aqa.models import (
    AssertionRef,
    Expectation,
    TestPoint,
    normalize_business_rule_code,
    normalize_expectation_id,
)
from aqa.reports import render_version_report
from aqa.runtime.auth import AuthManager
from aqa.runtime.db import actor_session_lock
from aqa.runtime.trace_dissector import dissect_trace_zip
from aqa.security.diff_replay import run_cross_actor_replay
from aqa.store import Store

ALL_BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "Edit", "Task"]


def _compose_workflow_system_append(base_system: str, *, preferred_attr: str = "") -> str:
    """将工作流系统提示与 aqa.agent.prompts 中的全栈质量猎手准则（及专属系统提示）动态融合。"""
    if preferred_attr:
        preferred = str(getattr(_agent_prompts, preferred_attr, "") or "").strip()
        if preferred:
            return preferred
    phil = str(getattr(_agent_prompts, "FULLSTACK_QA_PHILOSOPHY", "") or "").strip()
    if not phil or phil in base_system:
        return base_system
    return f"{base_system.rstrip()}\n\n{phil}"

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
    safe_items: list[dict[str, Any]] = []
    for idx, item in enumerate(expectations or [], 1):
        if isinstance(item, Expectation):
            safe_items.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            d = dict(item)
            raw_id = d.get("id")
            if raw_id is not None and str(raw_id).strip():
                with contextlib.suppress(ValueError):
                    d["id"] = normalize_expectation_id(raw_id)
            else:
                d["id"] = f"E{idx}"
            safe_items.append(d)
        elif item is not None:
            safe_items.append({"id": f"E{idx}", "check": "api", "text": str(item)})
    raw = json.dumps(
        sorted(safe_items, key=lambda e: str(e.get("id", ""))),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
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
    if raw is None or isinstance(raw, (bool, int, float, list)):
        raise ValueError(f"无效的预期项结构: {raw!r}")
    d = dict(raw) if isinstance(raw, dict) else {"text": str(raw)}
    raw_id = d.get("id")
    if raw_id is not None and str(raw_id).strip() != "":
        exp_id = normalize_expectation_id(raw_id)
    else:
        exp_id = f"E{idx}"
    check_kind = _normalize_check_kind(d.get("check"))
    text = str(d.get("text") or d.get("expected") or d.get("description") or "满足预期").strip() or "满足预期"
    if len(text) < 2:
        text = f"预期：{text}"
    raw_kvs = d.get("key_values")
    if isinstance(raw_kvs, list):
        kvs = [str(x) for x in raw_kvs if str(x).strip()]
    elif raw_kvs is not None and str(raw_kvs).strip():
        kvs = [str(raw_kvs).strip()]
    else:
        kvs = []
    return Expectation(id=exp_id, check=check_kind, text=text, key_values=kvs)  # type: ignore[arg-type]


def _repair_case_expectations_in_memory(raw_exps: Any) -> tuple[list[Expectation], list[dict[str, Any]]]:
    """将用例原始预期列表修复并归一化为唯一 E1/E2/... 预期对象与 JSON 字典列表；若结构彻底损坏则抛出异常。"""
    if raw_exps is not None and not isinstance(raw_exps, list):
        raise ValueError(f"用例 expectations 字段必须是列表，实际为 {type(raw_exps).__name__}")
    items = raw_exps if raw_exps else [{"id": "E1", "check": "api", "text": "满足预期"}]
    seen_ids: set[str] = set()
    norm_exps: list[Expectation] = []
    for idx, item in enumerate(items, 1):
        exp = _normalize_expectation(item, idx)
        if exp.id in seen_ids:
            cand_num = idx
            while f"E{cand_num}" in seen_ids:
                cand_num += 1
            exp = exp.model_copy(update={"id": f"E{cand_num}"})
        seen_ids.add(exp.id)
        norm_exps.append(exp)
    return norm_exps, [e.model_dump(mode="json") for e in norm_exps]


def _safe_format_expectations_text(raw_exps: Any) -> str:
    if not isinstance(raw_exps, list):
        return str(raw_exps or "").strip()
    parts: list[str] = []
    for item in raw_exps:
        if isinstance(item, Expectation):
            if item.text:
                parts.append(item.text)
        elif isinstance(item, dict):
            txt = str(item.get("text") or item.get("expected") or "").strip()
            if txt:
                parts.append(txt)
        elif item is not None and str(item).strip():
            parts.append(str(item).strip())
    return "; ".join(parts)


def _case_to_test_point(tc: TestCaseRow) -> TestPoint:
    if tc is None:
        raise ValueError("测试用例对象为空")
    code_str = str(getattr(tc, "code", "") or "").strip()
    title_str = str(getattr(tc, "title", "") or "").strip()
    if not code_str:
        raise ValueError(f"测试用例 {getattr(tc, 'id', '<unknown>')} 缺少有效编号 code")
    if not title_str:
        raise ValueError(f"测试用例 {code_str} 缺少有效标题 title")
    if tc.steps is not None and not isinstance(tc.steps, list):
        raise ValueError(f"测试用例 {code_str} 的 steps 必须是列表")
    if tc.kinds is not None and not isinstance(tc.kinds, list):
        raise ValueError(f"测试用例 {code_str} 的 kinds 必须是列表")
    if tc.preconditions is not None and not isinstance(tc.preconditions, list):
        raise ValueError(f"测试用例 {code_str} 的 preconditions 必须是列表")

    norm_exps, norm_exps_json = _repair_case_expectations_in_memory(tc.expectations)
    if tc.expectations != norm_exps_json:
        with contextlib.suppress(Exception):
            tc.expectations = norm_exps_json

    raw_kinds = tc.kinds or ["api"]
    norm_kinds = list(dict.fromkeys(_normalize_check_kind(k) for k in raw_kinds)) or ["api"]
    prio = str(tc.priority or "P1").upper()
    if prio not in _VALID_PRIORITIES:
        prio = "P1"
    steps_clean = [str(s).strip() for s in (tc.steps or []) if str(s).strip()] or ["执行用例"]
    preconds_clean = [str(p).strip() for p in (tc.preconditions or []) if str(p).strip()]
    return TestPoint(
        id=code_str,
        project=str(tc.project_id or "default"),
        version=int(tc.version or 1),
        title=title_str,
        feature=str(tc.module or "未分类"),
        priority=prio,  # type: ignore[arg-type]
        kinds=norm_kinds,  # type: ignore[arg-type]
        actor=str(tc.actor or "default"),
        preconditions=preconds_clean,
        steps=steps_clean,
        expectations=norm_exps,
        locked_hash=tc.locked_hash,
    )


def _build_rule_code_map(rules: list[Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for r in rules or []:
        rcode = str(getattr(r, "code", "") or (r.get("code") if isinstance(r, dict) else "") or "").strip()
        rid = str(getattr(r, "id", "") or (r.get("id") if isinstance(r, dict) else "") or "").strip()
        if not rcode or not rid:
            continue
        mapping[rcode] = rid
        mapping[rcode.upper()] = rid
        norm_c = normalize_business_rule_code(rcode)
        if norm_c:
            mapping[norm_c] = rid
    return mapping


def _resolve_rule_ids_from_codes(raw_codes: Any, rule_code_to_id: dict[str, str]) -> list[str]:
    if not isinstance(raw_codes, list) or not rule_code_to_id:
        return []
    out: list[str] = []
    for raw_c in raw_codes:
        c = str(raw_c or "").strip()
        if not c:
            continue
        rid = (
            rule_code_to_id.get(c)
            or rule_code_to_id.get(c.upper())
            or rule_code_to_id.get(normalize_business_rule_code(c))
        )
        if rid and rid not in out:
            out.append(rid)
    return out


_WEB_UI_CASE_HINT_RE = re.compile(
    r"(?:"
    r"页面|浏览器|前端|表单|按钮|点击|输入框|下拉框|下拉选择|弹窗|模态框|对话框|勾选|刷新页面|逐字段|回读|回显|"
    r"筛选|搜索框|排序|升序|降序|分页|向导|多步|步进器|滑块|购物车|计数器|上传控件|文件上传|面包屑|导航栏|标签页|"
    r"toast|modal|dialog|drawer|dropdown|select\s+option|checkbox|radio|button|form\b|input\b|reload|"
    r"filter|sort\b|asc\b|desc\b|pagination|wizard|stepper|slider|counter|upload|playwright|ui_login|page_as|"
    r"/#/[a-zA-Z0-9_-]+"
    r")",
    re.IGNORECASE,
)


def _collect_active_web_ui_surfaces(db: Session, project_id: str) -> list[dict[str, str]]:
    """查询项目已启用且配置了 base_url 的 Web / H5 前端入口（按 web 优先排序）。"""
    rows = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    active = [
        {
            "code": str(s.code),
            "name": str(s.name or s.code),
            "kind": str(s.kind or "web"),
            "base_url": str(s.base_url or "").strip(),
        }
        for s in rows
        if (s.kind or "").lower() in ("web", "h5") and (s.base_url or "").strip()
    ]
    active.sort(key=lambda item: (0 if item["kind"] == "web" else 1, item["code"]))
    return active


def _build_web_ui_e2e_design_mandate(
    ui_surfaces: list[dict[str, str]],
    *,
    stage: str = "case_design",
    shard_routes: list[dict[str, Any]] | None = None,
) -> str:
    """当项目存在活跃 Web/H5 UI 端时，生成高优先级双端均衡（45%-50%+ 浏览器 UI E2E）指令块。"""
    if not ui_surfaces:
        return ""
    primary_code = ui_surfaces[0]["code"]
    surface_desc = "、".join(f"`{s['code']}` ({s['kind']}: `{s['base_url']}`)" for s in ui_surfaces)

    route_hint = ""
    if shard_routes:
        rlines = [
            f"- `{r.get('path')}`（组件：`{r.get('component') or r.get('file') or '-'}`）"
            for r in shard_routes[:15]
            if r.get("path")
        ]
        if rlines:
            route_hint = "### 本分片关联前端页面路由（需优先纳入浏览器 UI E2E 用例）\n" + "\n".join(rlines) + "\n"

    if stage == "case_review":
        return (
            f"\n## 【最高优先级】Web/H5 浏览器 UI E2E 与接口双端覆盖均衡审查 (Web UI E2E Mandate)\n"
            f"- 当前项目已启用前端 UI 入口：{surface_desc}。\n"
            f"- **45%–50%+ 浏览器 UI E2E 硬性配比**：严禁全量用例退化为纯后端 `api()` 接口测试！请统计 `review_input.json` 中真实覆盖前端页面交互的用例（`surfaces` 含 `{primary_code}` 且 `kinds` 含 `\"ui\"`）；若占比不足 **45%–50%** 或缺失核心前端交互场景，必须在 `missing_scenarios` 中主动补齐高价值 Web UI E2E 用例（或通过 `revised` 修正误标为纯 `api` 的页面交互用例），覆盖：\n"
            f"  1. **表单输入 → 保存 → 刷新逐字段回读对账**（form input -> save -> reload field-by-field readback，捕获字段错位互换、丢失或 `undefined` 渲染）；\n"
            f"  2. **列表搜索 / 筛选 / 排序方向与组合筛选状态保持**（list search/filter/sort direction & compound filter retention，核验升降序方向、区间参数不丢失、切换标签/分页不丢筛选条件）；\n"
            f"  3. **购物车 / 步进器 / 滑块 / 计数器 UI 增量与 API/DB 三角对账**（cart/stepper/slider/counter UI delta vs API/DB state）；\n"
            f"  4. **多步向导推进与错误 Toast vs 数据库真实副作用一致性**（multi-step wizard progression & error toast vs actual DB side-effect consistency）；\n"
            f"  5. **文件上传边界类型校验**（valid docs/images vs 0-byte empty files / unsupported file types）。\n"
            f"- 所有预期编号 `expectations[].id` 必须严格使用标准 `E1`、`E2`、`E3` 格式（匹配 `^E\\d+$`）。\n"
        )

    header = (
        "### 【强制】本分片 Web UI E2E + API 双端均衡要求 (45%–50%+ Browser UI E2E)"
        if stage == "case_design_shard"
        else "## 【最高优先级】Web/H5 浏览器 UI E2E 与 API 双端均衡强制要求 (Web UI E2E Mandate)"
    )
    return (
        f"\n{header}\n"
        f"- 当前项目已启用前端 UI 入口：{surface_desc}。\n"
        f"- **至少 45%–50% 的设计用例必须为真实浏览器端到端（Web UI E2E）交互用例**（显式标记 `surfaces: [\"{primary_code}\"]` 且 `kinds` 包含 `\"ui\"`，如 `[\"ui\", \"api\"]` 或 `[\"ui\", \"db\"]`），严禁将全栈项目设计成 100% 纯 HTTP 接口用例！\n"
        f"- Web UI E2E 用例必须系统覆盖以下 5 类高捕获率前端业务与三角对账场景：\n"
        f"  1. **表单写入 → 保存 → 刷新逐字段回读对账**（form input -> save -> reload field-by-field readback：每个字段填入不同特征值，保存并刷新页面后逐字段比对回显，严防字段张冠李戴/互换、丢值或渲染出 `undefined`）；\n"
        f"  2. **列表搜索 / 筛选 / 排序方向与组合筛选状态保持**（list search/filter/sort direction & compound filter retention：验证 ASC/DESC 排序真实顺序、区间上下限参数不丢失、叠加筛选与切换标签/分页后筛选状态与计数保持一致）；\n"
        f"  3. **购物车 / 步进器 / 滑块 / 计数器 UI 增量与 API/DB 状态对账**（cart/stepper/slider/counter UI delta vs API/DB state：点击 `+`/`-`/移除/滑块后同时断言 DOM 数值汇总与后端 API/DB 落库一致）；\n"
        f"  4. **多步向导流转与错误 Toast vs 数据库真实副作用一致性**（multi-step wizard progression & error toast vs actual DB side-effect consistency：验证前端报错提示与后端事务原子性一致，杜绝前端弹错误 Toast 但后台已非原子脏落库、或接口有数据前端却白屏/空态）；\n"
        f"  5. **文件上传边界类型校验**（file upload boundary types：合法文档/图片上传成功 vs 0 字节空文件与不支持扩展名的前端/后端双重拦截）。\n"
        f"- 所有用例的预期编号 `expectations[].id` 必须严格使用标准 `E1`、`E2`、`E3` 格式（匹配 `^E\\d+$`）。\n"
        f"{route_hint}"
    )


def _is_web_ui_e2e_case(tc: TestCaseRow, tp: TestPoint, ui_surfaces: list[dict[str, str]]) -> bool:
    """判定某条已锁定用例在生成 executable 脚本时是否应强制使用真实 Playwright 浏览器页面驱动。"""
    if not ui_surfaces:
        return False
    ui_codes = {s["code"].lower() for s in ui_surfaces}
    if "ui" in (tp.kinds or []):
        return True
    if any(e.check == "ui" for e in (tp.expectations or [])):
        return True
    if str(tc.dimension or "").strip().lower() == "ux":
        return True
    tc_surfaces = [str(s).strip().lower() for s in (tc.surfaces or []) if str(s).strip()]
    if tc_surfaces and tc_surfaces[0] in ui_codes and "api" not in tc_surfaces:
        return True
    text_blob = " ".join(
        [
            str(tc.title or ""),
            " ".join(str(s) for s in (tc.steps or [])),
            _safe_format_expectations_text(tc.expectations),
        ]
    )
    if tc_surfaces and tc_surfaces[0] in ui_codes and _WEB_UI_CASE_HINT_RE.search(text_blob):
        return True
    return bool(not tc_surfaces and _WEB_UI_CASE_HINT_RE.search(text_blob))


def _build_web_ui_e2e_script_mandate(tc: TestCaseRow, ui_surfaces: list[dict[str, str]]) -> str:
    if not ui_surfaces:
        return ""
    ui_codes = {s["code"]: s for s in ui_surfaces}
    picked_surface = ui_surfaces[0]["code"]
    for raw_s in tc.surfaces or []:
        s_clean = str(raw_s).strip()
        if s_clean in ui_codes:
            picked_surface = s_clean
            break
    actor_hint = str(tc.actor or "").strip()
    login_call = (
        f'page = page_as("{actor_hint}", base="{picked_surface}")'
        if actor_hint
        else f'page = page_as(None, base="{picked_surface}")'
    )
    return (
        f"\n## 【强制】Playwright 真实浏览器端到端（Web UI E2E）脚本编写规范\n"
        f"- 本用例目标覆盖 Web/H5 前端交互或主测端为 `{picked_surface}`：**必须编写并执行真实的 Playwright 浏览器页面 E2E 测试**！\n"
        f"- **严禁绕过浏览器 UI 用纯 `api()` HTTP 请求替代用户的页面访问、表单输入、按钮点击、筛选排序、向导推进或文件上传步骤**！\n"
        f"- 请使用运行时夹具 `{login_call}`（内部自动调用 `ui_login` 完成真实登录并挂载 DOM/Console/XHR 监控）及 `page.goto(...)` 打开目标路由，先通过 `probe_ui_page` 确认稳定选择器，再用真实 DOM 操作（`fill` / `click` / `select_option` / `set_input_files`）驱动业务流程；\n"
        f"- 采用 **UI ↔ API ↔ DB 三角验证**：既用 `check_ui(\"E1\", locator, ...)` / `check(...)` 断言真实页面渲染结果（如保存并 `page.reload()` 后逐字段输入框回显值、排序后列表 DOM 顺序、计数器/金额文本、错误 Toast/校验提示），又结合 `api(...)` 或 `db.query(...)` 交叉核验前后端状态一致性。\n"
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
    "/sessions/",
    "/runs/",
    "/artifacts/",
    "/explorations/",
    "/storage/",
)

_DEFECT_AUTH_SETUP_ENDPOINTS = {
    "/login",
    "/signin",
    "/sign-in",
    "/user/login",
    "/users/login",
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
    r"(?![A-Za-z0-9_])"
    r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)?"
    r"(?!(?:[A-Za-z0-9_-]|\.[A-Za-z0-9_]))",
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


_DEFECT_SINGLE_SEG_NON_ROUTES = {
    "api",
    "rest",
    "graphql",
    "v1",
    "v2",
    "v3",
    "{id}",
    "http",
    "https",
    "ws",
    "wss",
    "src",
    "lib",
    "pkg",
    "cmd",
    "bin",
    "dev",
    "proc",
    "sys",
    "etc",
    "var",
    "tmp",
    "usr",
    "opt",
    "mnt",
    "srv",
    "run",
    "runs",
    "sessions",
    "artifacts",
    "evidence",
    "storage",
    "explorations",
    "screenshots",
    "tests",
    "test",
    "docs",
    "doc",
    "rules",
    "specs",
    "requirements",
    "static",
    "assets",
    "public",
    "dist",
    "build",
    "vendor",
    "node_modules",
    "true",
    "false",
    "null",
    "none",
    "undefined",
    "nan",
}

_RUNTIME_TRACE_PREFIXES = (
    "exploration:",
    "run:",
    "sessions/",
    "runs/",
    "artifacts/",
    "evidence/",
    "explorations/",
    "storage/",
    "screenshots/",
)

_RUNTIME_TRACE_SUFFIXES = (
    "http.jsonl",
    "console.jsonl",
    "steps.jsonl",
    "screenshot.png",
)

_RUNTIME_TRACE_DIR_SEGMENTS = (
    "/explorations/",
    "/sessions/",
    "/runs/",
    "/artifacts/",
    "/screenshots/",
)

_RE_RUNTIME_TRACE_TOKEN = re.compile(
    r"(?:exploration|run):[^\s\"'`<>()\[\]{},;，；（）【】]+",
    re.IGNORECASE,
)


def _is_runtime_trace_path(raw: str) -> bool:
    low = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】").lower()
    if not low:
        return False
    low_clean = low.split("?", 1)[0].split("#", 1)[0].removeprefix("./")
    no_slash = low_clean.lstrip("/")
    if no_slash.startswith(_RUNTIME_TRACE_PREFIXES):
        return True
    if any(seg in low_clean for seg in _RUNTIME_TRACE_DIR_SEGMENTS):
        return True
    return low_clean.endswith(_RUNTIME_TRACE_SUFFIXES)


def _normalize_api_or_route_anchor(raw: str) -> str | None:
    s = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】")
    if not s or _is_runtime_trace_path(s):
        return None
    if s.startswith(("http://", "https://")):
        parsed = urlsplit(s)
        if parsed.fragment and parsed.fragment.startswith("/"):
            s = parsed.fragment
        else:
            s = parsed.path or ""
    s = s.split("?", 1)[0]
    if "#" in s:
        before_hash, after_hash = s.split("#", 1)
        s = after_hash if after_hash.startswith("/") else before_hash
    s = s.strip().rstrip("/")
    if not s.startswith("/"):
        return None
    low = s.lower()
    if _is_runtime_trace_path(low):
        return None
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
    if not parts:
        return None
    if len(parts) == 1:
        seg0 = parts[0]
        if seg0 in _DEFECT_SINGLE_SEG_NON_ROUTES or not re.match(r"^[a-z][a-z0-9_-]{2,48}$", seg0):
            return None
        norm = "/" + seg0
        return None if norm in _DEFECT_GENERIC_ANCHORS else norm
    if not any(p not in ("api", "rest", "v1", "v2", "v3", "{id}") for p in parts):
        return None
    norm = "/" + "/".join(parts)
    if len(norm) < 5 or norm in _DEFECT_GENERIC_ANCHORS:
        return None
    return norm


def _normalize_source_file_anchor(raw: str) -> str | None:
    s = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】")
    if not s or _is_runtime_trace_path(s):
        return None
    # Strip optional repo_name: prefix (e.g. "repo-be:routes/order.ts:18") ONLY when not a runtime trace prefix
    if ":" in s and not s.lower().startswith(("exploration:", "run:", "http:", "https:")):
        prefix_part, rest_part = s.split(":", 1)
        if rest_part and not rest_part[0].isdigit() and "/" not in prefix_part and "." not in prefix_part:
            s = rest_part
    if _is_runtime_trace_path(s):
        return None
    s = re.sub(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)$", "", s, flags=re.IGNORECASE)
    s = s.split("?", 1)[0].split("#", 1)[0].strip()
    s = s.removeprefix("./")
    low = s.lower().lstrip("/")
    if not low or len(low) < 6 or _is_runtime_trace_path(low):
        return None
    if any(low.startswith(pref.lstrip("/")) for pref in _DEFECT_OS_PATH_PREFIXES):
        return None
    if any(seg in low for seg in _DEFECT_VENDOR_PATH_SEGMENTS):
        return None
    if low.startswith(("evidence/", "tests/", "sessions/", "runs/", "artifacts/", "explorations/", "storage/")):
        return None
    if low.endswith(_RUNTIME_TRACE_SUFFIXES):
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


_SYMPTOM_A11Y_RE = re.compile(
    r"(?:contrast|对比度|wcag|a11y|无障碍|aria-label|aria-labelledby|"
    r"missing\s+(?:form\s+)?label|lacks?\s+(?:associated\s+)?<?label>?|"
    r"缺少\s*label|缺失\s*label|缺少标签|缺失关联标签|"
    r"missing\s+(?:img\s+)?alt\b|lacks?\s+alt\b|缺少\s*alt|缺失\s*alt|"
    r"fieldset|ungrouped|role=['\"]?group|读屏|screen\s*reader)",
    re.IGNORECASE,
)
_SYMPTOM_BROKEN_IMAGE_RE = re.compile(
    r"(?:broken[\s_-]*image|broken[\s_-]*asset|naturalwidth\s*===?\s*0|"
    r"hidden[\s_-]*card[\s_-]*image|破图|图片加载失败|图片无法显示|图像破损|图片被隐藏|"
    r"image\s+(?:fails?\s+to\s+load|not\s+loading|is\s+broken|unexpectedly\s+hidden))",
    re.IGNORECASE,
)
_SYMPTOM_RESPONSIVE_RE = re.compile(
    r"(?:responsive|响应式|390x844|mobile\s+viewport|移动端视口|"
    r"horizontal\s+overflow|横向溢出|横向滚动|scrollwidth|area\s+collision|"
    r"element[\s_-]*overlap|控件碰撞|控件重叠|矩形重叠|文字溢出遮挡|布局错乱|text[\s_-]*truncation)",
    re.IGNORECASE,
)
_SYMPTOM_TYPO_COPY_RE = re.compile(
    r"(?:typo|misspell|spelling|拼写错误|拼写|错别字|文案错误|语法错误|grammar|"
    r"pluralization|单复数|double[\s_-]*punctuation|标点重复|"
    r"empty\s+(?:button|link|interactive|control|text)|empty_control|空按钮|无文本按钮|空链接)",
    re.IGNORECASE,
)
_SYMPTOM_AUTH_SECURITY_RE = re.compile(
    r"(?:\bidor\b|\bbola\b|\bbfla\b|\bbopla\b|\bxss\b|\bsqli\b|sql\s+injection|\bcsrf\b|\bssrf\b|"
    r"越权|未授权|权限绕过|鉴权缺失|unauthorized|unauthenticated|privilege\s+escalation|"
    r"mass\s+assignment|敏感字段|敏感信息泄露|password\s+hash|跨用户钱包|跨用户)",
    re.IGNORECASE,
)
_SYMPTOM_EXPLICIT_FUNCTIONAL_RE = re.compile(
    r"(?:\b50[023]\b|\b40[045]\b|\b422\b|internal\s+server\s+error|syntaxerror|traceback|"
    r"validation|校验|保存|提交|回读|filter|筛选|sort|排序|金额|总价|余额|quantity|数量|负数|"
    r"upload|上传|missing\s+value|\bundefined\b|\bnan\b|\[object\s+object\]|not\s+found|并发|竞态|状态)",
    re.IGNORECASE,
)


def _classify_defect_symptom_class(title: str, defect_type: str = "", actual: str = "") -> str:
    """将缺陷按表征分类为 6 个互斥症状域，防止同页面的破图/拼写/对比度/无障碍标签/响应式/业务逻辑缺陷误归并。"""
    head = f"{title or ''} {defect_type or ''}".strip()
    for probe in (head, actual or ""):
        if not probe:
            continue
        if probe is not head and _SYMPTOM_EXPLICIT_FUNCTIONAL_RE.search(head):
            return "functional_logic"
        if _SYMPTOM_A11Y_RE.search(probe):
            return "a11y_contrast_or_label"
        if _SYMPTOM_BROKEN_IMAGE_RE.search(probe):
            return "broken_image"
        if _SYMPTOM_RESPONSIVE_RE.search(probe):
            return "responsive_layout"
        if _SYMPTOM_TYPO_COPY_RE.search(probe):
            return "typo_or_copy"
        if _SYMPTOM_AUTH_SECURITY_RE.search(probe):
            return "auth_security"
        if probe is head and _SYMPTOM_EXPLICIT_FUNCTIONAL_RE.search(head):
            return "functional_logic"
    return "functional_logic"


def _classify_a11y_subtype(title: str, defect_type: str = "", actual: str = "") -> str | None:
    blob = f"{title or ''} {defect_type or ''} {actual or ''}".lower()
    if "contrast" in blob or "对比度" in blob:
        return "contrast"
    if re.search(r"(?:missing|lacks?|缺少|缺失)\s*(?:img\s*)?alt\b", blob):
        return "missing_alt"
    if "fieldset" in blob or "ungrouped" in blob or 'role="group"' in blob or "role='group'" in blob:
        return "ungrouped"
    if "label" in blob or "标签" in blob:
        return "missing_label"
    return None


def _is_backend_api_anchor(anchor: str) -> bool:
    return (anchor or "").startswith(("/api/", "/rest/", "/graphql", "/v1/", "/v2/", "/v3/"))


def _non_route_semantic_token_overlap(text_a: str, text_b: str, route_anchors: set[str]) -> int:
    route_words: set[str] = set()
    for ra in route_anchors:
        for seg in ra.strip("/").split("/"):
            clean_seg = seg.strip("{}").lower()
            if clean_seg:
                route_words.add(clean_seg)
    ta = _defect_semantic_tokens(text_a) - route_words
    tb = _defect_semantic_tokens(text_b) - route_words
    if not ta or not tb:
        return 0
    return len(ta & tb)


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
    bare_single_seg_routes: set[str] = set()
    steps_parts = [str(s) for s in (steps or []) if s]
    ev_parts = [str(e) for e in (evidence or []) if e]
    anchor_ev_parts = [
        e
        for e in ev_parts
        if not e.strip().lower().startswith(("doc:", "rule:", "req:", "requirement:"))
        and not _is_runtime_trace_path(e)
    ]

    tagged_chunks: list[tuple[str, bool]] = [
        (title or "", True),
        (defect_type or "", False),
        (actual or "", False),
        (root_cause or "", False),
        *((sp, False) for sp in steps_parts),
        *((ep, False) for ep in anchor_ev_parts),
    ]

    if isinstance(trace, dict):
        for key in ("api_endpoints", "code_refs"):
            vals = trace.get(key)
            if isinstance(vals, list):
                tagged_chunks.extend((str(v), True) for v in vals if v)
            elif isinstance(vals, str) and vals.strip():
                tagged_chunks.append((vals, True))

    for chunk, is_primary_route_ctx in tagged_chunks:
        if not chunk:
            continue
        sanitized = _RE_RUNTIME_TRACE_TOKEN.sub(" ", chunk)

        # 1. Strip scheme/host from full URLs first so host segments do not pollute relative parsing
        def _consume_url(m: re.Match[str]) -> str:
            raw_u = m.group(0).rstrip(".,;:)]}'\"")
            parsed = urlsplit(raw_u)
            if parsed.fragment and parsed.fragment.startswith("/"):
                fa = _normalize_api_or_route_anchor(parsed.fragment)
                if fa:
                    anchors.add(fa)
            elif parsed.path:
                a = _normalize_api_or_route_anchor(parsed.path)
                if a:
                    anchors.add(a)
            return " "

        cleaned = _RE_DEFECT_URL.sub(_consume_url, sanitized)

        # 2. Hash routes such as /#/checkout, /#/contact, /#/administration, or #/basket/6
        def _consume_hash(m: re.Match[str]) -> str:
            ha = _normalize_api_or_route_anchor(m.group(1))
            if ha:
                anchors.add(ha)
            return " "

        cleaned = _RE_DEFECT_HASH_ROUTE.sub(_consume_hash, cleaned)

        # 3. API / frontend route paths
        for pm in _RE_DEFECT_API_PATH.finditer(cleaned):
            raw_p = pm.group(1)
            if _is_runtime_trace_path(raw_p):
                continue
            pa = _normalize_api_or_route_anchor(raw_p)
            if not pa:
                continue
            if pa.count("/") >= 2 or is_primary_route_ctx:
                anchors.add(pa)
            else:
                bare_single_seg_routes.add(pa)

        # 4. Source file references (e.g., routes/order.ts#L12, src/controllers/basket.py:42)
        for sm in _RE_DEFECT_SOURCE_FILE.finditer(cleaned):
            raw_sf = sm.group(1)
            if _is_runtime_trace_path(raw_sf):
                continue
            sa = _normalize_source_file_anchor(raw_sf)
            if sa:
                anchors.add(sa)

    if bare_single_seg_routes and not any(_is_backend_api_anchor(a) and a.count("/") >= 2 for a in anchors):
        anchors.update(bare_single_seg_routes)

    bucket = (
        _score_defect_bucket(f"{title or ''} {defect_type or ''}")
        or _score_defect_bucket(f"{root_cause or ''} {actual or ''}")
        or _score_defect_bucket(f"{' '.join(steps_parts)} {' '.join(ev_parts)}")
        or "general"
    )
    return anchors, bucket


def _extract_defect_anchors(
    title: str,
    defect_type: str = "",
    steps: list[Any] | None = None,
    actual: str = "",
    root_cause: str = "",
    evidence: list[str] | None = None,
    trace: dict[str, Any] | None = None,
) -> set[str]:
    """提取缺陷锚点集合（_extract_defect_root_signature 的便捷包装）。"""
    anchors, _ = _extract_defect_root_signature(
        title,
        defect_type,
        list(steps or []),
        actual,
        root_cause,
        list(evidence or []),
        trace=trace,
    )
    return anchors


def _find_cross_stage_duplicate_defect(
    db: Session,
    project_id: str,
    version_id: str | None,
    anchors: set[str],
    bucket: str,
    norm_title: str,
    *,
    incoming_source_kind: str = "",
    incoming_defect_type: str = "",
    incoming_actual: str = "",
) -> DefectRow | None:
    """跨阶段根因去重检索：规范化标题精确命中，或同具体端点/业务模块锚点 + 兼容症状类与根因桶命中（严禁不同页面路由、不同症状类或泛型文件误归并）。"""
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
    in_symptom = _classify_defect_symptom_class(norm_title, incoming_defect_type, incoming_actual)
    in_a11y_sub = (
        _classify_a11y_subtype(norm_title, incoming_defect_type, incoming_actual)
        if in_symptom == "a11y_contrast_or_label"
        else None
    )

    best_spec_fallback: DefectRow | None = None
    for row in existing_rows:
        # Symptom Class Hard Veto: never merge clearly different symptom classes even on the same page
        ex_symptom = _classify_defect_symptom_class(row.title or "", row.defect_type or "", row.actual or "")
        if in_symptom != ex_symptom:
            continue
        if in_symptom == "a11y_contrast_or_label":
            ex_a11y_sub = _classify_a11y_subtype(row.title or "", row.defect_type or "", row.actual or "")
            if in_a11y_sub and ex_a11y_sub and in_a11y_sub != ex_a11y_sub:
                continue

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

        # Hard veto 1: both defects name concrete API/UI route anchors and they are completely disjoint.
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
        has_shared_backend_ep = any(_is_backend_api_anchor(ep) for ep in shared_ep)

        # Same-page UI route guard: two UI/exploration findings sharing only a frontend page route
        # (and no backend API endpoint / source file) must share domain tokens beyond the route name
        # so distinct bugs on the same page never collapse into one ticket.
        if (
            shared_ep
            and not has_shared_backend_ep
            and not shared_spec_files
            and not is_spec_vs_dynamic
        ):
            non_route_overlap = _non_route_semantic_token_overlap(
                f"{norm_title} {incoming_actual}",
                f"{row.title or ''} {row.actual or ''}",
                shared_ep,
            )
            min_overlap = 2 if bucket in ("general", "ui_ux") else 1
            if non_route_overlap < min_overlap:
                continue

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
                has_shared_backend_ep
                or _non_route_semantic_token_overlap(
                    f"{norm_title} {incoming_actual}",
                    f"{row.title or ''} {row.actual or ''}",
                    shared_ep,
                )
                >= 2
            )
        ):
            best_spec_fallback = row

    return best_spec_fallback


_find_duplicate_defect = _find_cross_stage_duplicate_defect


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
                incoming_defect_type=defect_type,
                incoming_actual=actual,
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
    legacy_to_req_id: dict[str, str] | None = None,
    allow_missing_instantiation: bool = True,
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
            "source_legacy_codes": {"type": "array", "items": {"type": "string"}},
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
                            mapped_ids = _resolve_rule_ids_from_codes(revised.get("rule_codes"), rule_code_to_id)
                            if mapped_ids:
                                revised["rule_ids"] = mapped_ids
                        if "expectations" in revised and revised["expectations"] is not None:
                            with contextlib.suppress(Exception):
                                _, revised["expectations"] = _repair_case_expectations_in_memory(revised["expectations"])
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

            if auto_fix and allow_missing_instantiation and raw_missing:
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
                    raw_exp_val = ms.get("expectations") if isinstance(ms.get("expectations"), list) and ms.get("expectations") else [
                        {"id": "E1", "check": kinds[0], "text": str(ms.get("expected") or ms.get("rationale") or f"满足场景：{title}")}
                    ]
                    try:
                        _, exp_val = _repair_case_expectations_in_memory(raw_exp_val)
                    except Exception:  # noqa: BLE001
                        exp_val = [{"id": "E1", "check": _normalize_check_kind(kinds[0]), "text": f"满足场景：{title}", "key_values": []}]
                    r_ids = list(ms.get("rule_ids") or [])
                    if not r_ids and ms.get("rule_codes"):
                        r_ids = _resolve_rule_ids_from_codes(ms.get("rule_codes"), rule_code_to_id)
                    src_legacy = [str(x).strip() for x in (ms.get("source_legacy_codes") or []) if str(x).strip()]
                    resolved_req_id = requirement_id
                    if not resolved_req_id and legacy_to_req_id and src_legacy:
                        for sc in src_legacy:
                            if sc in legacy_to_req_id:
                                resolved_req_id = legacy_to_req_id[sc]
                                break
                    trace_val = dict(ms.get("trace") or {}) if isinstance(ms.get("trace"), dict) else {}
                    if src_legacy:
                        doc_refs = [str(x).strip() for x in (trace_val.get("doc_refs") or []) if str(x).strip()]
                        for sc in src_legacy:
                            ref_tag = f"legacy:{sc}"
                            if ref_tag not in doc_refs:
                                doc_refs.append(ref_tag)
                        if "imported_cases/legacy_cases.md" not in doc_refs:
                            doc_refs.append("imported_cases/legacy_cases.md")
                        trace_val["doc_refs"] = doc_refs
                        trace_val["legacy_codes"] = src_legacy
                    code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                    new_row = TestCaseRow(
                        code=code,
                        project_id=project_id,
                        version_id=version_id,
                        requirement_id=resolved_req_id,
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
                        trace=trace_val,
                        rationale=str(ms.get("rationale") or "红蓝对抗评审自动补漏"),
                        status="in_review",
                        regression_kind="ui" if kinds == ["ui"] else "api",
                        created_by={
                            "task_id": task_id,
                            "workflow": workflow,
                            "model": alias,
                            "source": "review_missing_scenario",
                            **({"source_legacy_codes": src_legacy} if src_legacy else {}),
                        },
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
                system_append=_compose_workflow_system_append(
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
            ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)
            project_code = proj.code
            req_title = req.title if req else ""
            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None

        created_ids: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []
        rule_code_to_id = _build_rule_code_map(list(rules))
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
                    r_ids = _resolve_rule_ids_from_codes(raw.get("rule_codes"), rule_code_to_id)
                    raw_surfaces = [str(s).strip() for s in (raw.get("surfaces") or []) if str(s).strip()]
                    ui_codes_low = {s["code"].lower() for s in ui_surfaces}
                    try:
                        _, norm_exps_saved = _repair_case_expectations_in_memory(raw.get("expectations"))
                    except Exception:  # noqa: BLE001
                        norm_exps_saved = raw.get("expectations") or []
                    has_ui_exp = any(isinstance(e, dict) and e.get("check") == "ui" for e in norm_exps_saved)
                    default_kinds = (
                        ["ui", "api"]
                        if (raw_surfaces and raw_surfaces[0].lower() in ui_codes_low and has_ui_exp)
                        else (["ui"] if (raw.get("dimension") == "ux" or has_ui_exp) else ["api"])
                    )
                    kinds = raw.get("kinds") or default_kinds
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
                        surfaces=raw_surfaces,
                        actor=actor_val,
                        actors=actors_val,
                        preconditions=raw.get("preconditions") or [],
                        setup_steps=raw.get("setup_steps") or [],
                        steps=raw["steps"],
                        teardown_steps=raw.get("teardown_steps") or [],
                        expectations=norm_exps_saved,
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

        web_ui_mandate_design = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_design")

        prompt = f"""# 多维度测试用例设计（阶段一：主设计）
项目：{cfg.name}（{project_id}）
{target_section}
{focus_section}{web_ui_mandate_design}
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
            system_append=_compose_workflow_system_append(
                "你是资深多维度测试设计专家。先阅读 test-design 技能，充分利用 .aqa-context/ 全量资产与 Task 子智能体设计高捕获率测试用例。"
            ),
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
            review_cases_payload: list[dict[str, Any]] = []
            with session_scope() as db:
                stage1_cases = db.scalars(
                    select(TestCaseRow).where(TestCaseRow.id.in_(created_ids)).order_by(TestCaseRow.code)
                ).all()
                for c in stage1_cases:
                    try:
                        tp_c = _case_to_test_point(c)
                        norm_exps_c = [e.model_dump(mode="json") for e in tp_c.expectations]
                    except Exception as exc:  # noqa: BLE001
                        emit_task_event(
                            task_id,
                            "case_conversion_warning",
                            f"红蓝对抗评审跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                        continue
                    review_cases_payload.append(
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
                            "expectations": norm_exps_c,
                            "rule_ids": c.rule_ids or [],
                            "trace": c.trace or {},
                            "rationale": c.rationale,
                        }
                    )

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
            web_ui_mandate_critic = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_review")
            critic_prompt = f"""# 红蓝对抗用例评审与自动补漏（阶段二）
你是独立的对抗评审专家（蓝军 Critic），刚刚有设计智能体生成了 {len(review_cases_payload)} 条待审用例。
- 待评审用例与检查清单位于 `.aqa-context/review_input.json`；
- 全量需求原文、原型图、业务规则、`code_map` 接口权限表、数据库 `account_data_map.md` 与本地源码位于 `.aqa-context/`（先读 `.aqa-context/INDEX.md`）。
{web_ui_mandate_critic}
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
                system_append=_compose_workflow_system_append(
                    "你是苛刻的独立红蓝对抗测试评审专家，遵循 case-review 技能，对照需求/规则/源码/库表逐条挑刺、修订并补齐漏测场景。",
                    preferred_attr="CASE_REVIEW_SYSTEM",
                ),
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


# ---------------------------------------------------------------- 导入历史用例并由 AI 转化为本平台标准测试用例


def _normalize_legacy_ref_token(raw: str) -> str:
    s = str(raw or "").strip()
    if s.lower().startswith("legacy:"):
        s = s[7:].strip()
    return s


def _load_imported_case_batch(
    project_id: str,
    batch_id: str,
    fallback_payload: dict[str, Any] | None = None,
) -> tuple[LegacyCasesParseReport, str]:
    """从共享存储（兼容 local/docker/k8s）读取已选历史用例批次档案，必要时从任务 payload 兜底恢复。"""
    batch_dir = storage_root() / project_id / "imported_cases" / batch_id
    report_path = batch_dir / "selected_report.json"
    if not report_path.exists():
        report_path = batch_dir / "parsed_report.json"
    md_path = batch_dir / "selected_cases.md"
    if not md_path.exists():
        md_path = batch_dir / "legacy_cases.md"

    if report_path.exists():
        raw_dict = json.loads(report_path.read_text(encoding="utf-8"))
        report = LegacyCasesParseReport.from_dict(raw_dict)
        md_text = md_path.read_text(encoding="utf-8") if md_path.exists() else render_legacy_cases_markdown(report)
        return report, md_text

    if fallback_payload and isinstance(fallback_payload.get("selected_report"), dict):
        report = LegacyCasesParseReport.from_dict(fallback_payload["selected_report"])
        return report, render_legacy_cases_markdown(report)

    raise FileNotFoundError(f"未找到导入历史用例批次档案: {batch_id}")


_IMPORT_SHARD_THRESHOLD = 25
_IMPORT_SHARD_SIZE = 10
_IMPORT_SHARD_CONCURRENCY = 4

_CN_TO_CODE_STEMS: dict[str, tuple[str, ...]] = {
    "员工": ("employee", "emp", "staff"),
    "部门": ("dep", "dept", "team"),
    "用户": ("user", "account", "admin"),
    "管理员": ("admin", "user", "manager", "org"),
    "角色": ("role", "perm", "auth"),
    "权限": ("perm", "role", "auth"),
    "登录": ("login", "sms", "auth", "anon", "sim", "gateway"),
    "密码": ("pwd", "password", "login"),
    "网关": ("gateway", "auth", "sim"),
    "导出": ("export", "download"),
    "导入": ("import", "upload", "template"),
    "工单": ("order", "workorder", "ticket", "work_order"),
    "通话": ("call", "voice", "record", "cdr"),
    "录音": ("record", "voice", "audio", "call"),
    "质检": ("check", "quality", "scene", "rule", "risk"),
    "敏感": ("sensitive", "word", "block", "realtime", "check"),
    "摘要": ("summary", "asr", "ai", "flow"),
    "转写": ("asr", "voice", "text", "flow"),
    "邮件": ("email", "mail", "notice", "message", "template"),
    "消息": ("message", "notice", "notify"),
    "模板": ("template", "model"),
    "闪信": ("flash", "card", "sms", "template"),
    "名片": ("card", "flash"),
    "标签": ("tag", "label"),
    "实名": ("auth", "real", "cert", "bind"),
    "绑定": ("bind", "unbind", "phone", "number"),
    "解绑": ("unbind", "bind", "phone"),
    "划拨": ("allot", "assign", "transfer", "phone"),
    "工作号": ("phone", "number", "virtual", "second", "active"),
    "副号": ("second", "virtual", "phone"),
    "实体卡": ("active", "card", "phone", "online"),
    "客户": ("customer", "custom", "group"),
    "审批": ("approve", "workflow", "audit"),
    "订单": ("order", "pay", "shop", "sku", "spu"),
    "支付": ("pay", "order", "package"),
    "套包": ("package", "spu", "sku", "order", "shop"),
    "挂机": ("hangup", "collect", "dtmf"),
    "收号": ("collect", "hangup", "dtmf"),
    "反馈": ("feedback", "opinion", "suggest"),
    "脱敏": ("mask", "desensit", "privacy", "config"),
    "隐私": ("privacy", "policy", "agreement"),
    "企业": ("company", "enterprise", "org"),
    "日志": ("log", "operation"),
    "号码": ("phone", "number", "online"),
    "上线": ("online", "phone", "active"),
    "增值": ("ability", "value", "service"),
    "配置": ("config", "setting", "base"),
    "字典": ("dict", "base"),
    "菜单": ("menu", "resource", "perm"),
    "工作台": ("workbench", "dashboard", "home"),
}


def _build_shard_code_digest(
    shard_cases: list[Any],
    frontend_routes: list[dict[str, Any]],
    backend_apis: list[dict[str, Any]],
    valid_db_tables: list[str],
    cfg: ProjectConfig,
) -> str:
    """按当前分片历史用例的中英文关键词，从预热的代码图谱与库表中提取紧凑可验证的溯源速查清单。"""
    blob_parts: list[str] = []
    for c in shard_cases:
        blob_parts.append(f"{c.title} {c.module} {c.req_title} {c.description}")
        for sp in c.step_pairs or []:
            blob_parts.append(f"{sp.step} {sp.expected}")
    blob = " ".join(blob_parts)
    blob_low = blob.lower()

    stems: set[str] = {tok for tok in re.findall(r"[a-z0-9_]{3,}", blob_low) if not tok.isdigit()}
    for cn_key, en_stems in _CN_TO_CODE_STEMS.items():
        if cn_key in blob:
            stems.update(en_stems)

    def _score(hay: str) -> int:
        if not stems:
            return 0
        h = hay.lower()
        return sum(1 for st in stems if st in h)

    lines: list[str] = [
        "## 本分片预匹配项目上下文速查清单（所有路径与表名均已通过存在性校验，可直接用于 `trace`）",
    ]
    surf_desc = (
        "、".join(f"`{k}` ({v})" for k, v in (cfg.environment.base_urls or {}).items())
        if cfg.environment
        else "无"
    ) or "无"
    acc_desc = "、".join(f"`{a.alias}` (role={a.role})" for a in (cfg.accounts or [])) or "default"
    data_prefix = (cfg.environment.data_prefix if cfg.environment else "") or "[AQA-TEST]"
    lines.append(f"- **系统入口 (`surfaces`)**：{surf_desc}")
    lines.append(f"- **测试账号 (`accounts`)**：{acc_desc}；**数据前缀 (`data_prefix`)**：`{data_prefix}`")

    if frontend_routes:
        scored_fe = sorted(
            (
                (_score(f"{r.get('path', '')} {r.get('component', '')} {r.get('name', '')}"), idx, r)
                for idx, r in enumerate(frontend_routes)
                if isinstance(r, dict)
            ),
            key=lambda x: (-x[0], x[1]),
        )
        picked_fe = [r for sc, _, r in scored_fe if sc > 0][:25] or [r for _, _, r in scored_fe[:12]]
        fe_lines: list[str] = []
        for r in picked_fe:
            repo = str(r.get("repo") or "").strip()
            comp_or_file = str(r.get("component") or r.get("file") or "").strip()
            path = str(r.get("path") or "").strip()
            if repo and comp_or_file:
                fe_lines.append(f"  - route `{path or '/'}` -> `code_ref`: `{repo}/{comp_or_file}`")
        if fe_lines:
            lines.append("### 候选前端页面路由（`ty-emp` / Web UI）")
            lines.extend(fe_lines)

    if backend_apis:
        scored_api = sorted(
            (
                (
                    _score(
                        f"{e.get('path', '')} {e.get('handler', '')} {e.get('file', '')} "
                        f"{' '.join(str(d) for d in (e.get('dto_hints') or []))}"
                    ),
                    idx,
                    e,
                )
                for idx, e in enumerate(backend_apis)
                if isinstance(e, dict)
            ),
            key=lambda x: (-x[0], x[1]),
        )
        picked_api = [e for sc, _, e in scored_api if sc > 0][:50] or [e for _, _, e in scored_api[:18]]
        api_lines: list[str] = []
        for e in picked_api:
            method = str(e.get("method") or "GET").upper()
            path = str(e.get("path") or "").strip()
            repo = str(e.get("repo") or "").strip()
            fpath = str(e.get("file") or "").strip()
            dtos = ", ".join(str(d) for d in (e.get("dto_hints") or [])[:2])
            if path and repo and fpath:
                dto_part = f" | dto: {dtos}" if dtos else ""
                api_lines.append(f"  - `{method} {path}` | `code_ref`: `{repo}/{fpath}`{dto_part}")
        if api_lines:
            lines.append("### 候选后端接口（Spring / REST API）")
            lines.extend(api_lines)

    if valid_db_tables:
        scored_tbl = sorted(
            ((_score(tbl), idx, tbl) for idx, tbl in enumerate(valid_db_tables)),
            key=lambda x: (-x[0], x[1]),
        )
        picked_tbl = [t for sc, _, t in scored_tbl if sc > 0][:40] or [t for _, _, t in scored_tbl[:20]]
        lines.append("### 候选真实数据库表（`trace.db_tables` 仅允许从此处选取）")
        lines.append("  " + ", ".join(f"`{t}`" for t in picked_tbl))

    return "\n".join(lines)


def _partition_imported_cases_into_shards(
    imported_cases: list[Any],
    req_map: dict[str, str],
    shard_size: int = _IMPORT_SHARD_SIZE,
) -> list[dict[str, Any]]:
    """当导入历史用例超过阈值时，按需求/模块聚合切分为 20 条左右的高内聚分片，避免单次上下文膨胀。"""
    if len(imported_cases) <= _IMPORT_SHARD_THRESHOLD or shard_size <= 0:
        return [{"shard_index": 1, "label": "全量批次", "cases": list(imported_cases)}]

    grouped: dict[str, list[Any]] = {}
    group_order: list[str] = []
    for item in imported_cases:
        gkey = (
            req_map.get(item.ref_key)
            or req_map.get(item.legacy_code)
            or item.req_code.strip()
            or item.module.strip()
            or "默认模块"
        )
        if gkey not in grouped:
            grouped[gkey] = []
            group_order.append(gkey)
        grouped[gkey].append(item)

    max_tolerant = shard_size + 2
    chunks: list[list[Any]] = []
    cur: list[Any] = []
    for gkey in group_order:
        items = grouped[gkey]
        if len(items) > max_tolerant:
            if cur:
                chunks.append(cur)
                cur = []
            for start in range(0, len(items), shard_size):
                chunks.append(items[start : start + shard_size])
            continue
        if cur and len(cur) + len(items) > max_tolerant:
            chunks.append(cur)
            cur = list(items)
        else:
            cur.extend(items)
            if len(cur) >= shard_size:
                chunks.append(cur)
                cur = []
    if cur:
        chunks.append(cur)

    shards: list[dict[str, Any]] = []
    for idx, ch in enumerate(chunks, start=1):
        first = ch[0]
        mod = (first.module or "").strip()[:20]
        rc = (first.req_code or "").split(",")[0].strip()[:18]
        if mod and rc:
            label = f"{mod}({rc})"
        else:
            label = mod or rc or f"分片{idx}"
        shards.append({"shard_index": idx, "label": label, "cases": ch})
    return shards


async def run_imported_case_design(
    task_id: str,
    project_id: str,
    version_id: str,
    batch_id: str,
    *,
    generation_mode: str = "transform_and_enhance",
    requirement_id: str | None = None,
    legacy_to_req_id: dict[str, str] | None = None,
    dimensions: list[str] | None = None,
    target: int = 15,
    model: str | None = None,
    custom_prompt: str = "",
) -> None:
    """根据用户导入的历史测试用例，结合项目全量原生上下文生成本平台标准五维测试用例（含红蓝对抗评审闭环）。"""
    mode = generation_mode if generation_mode in ("strict_1to1", "transform_and_enhance", "expand_from_seeds") else "transform_and_enhance"
    dims = list(dimensions or ["functional", "ux", "unit", "security", "integration"])
    mode_label_map = {
        "strict_1to1": "严格逐条规范化转化",
        "transform_and_enhance": "智能转化并补齐边界",
        "expand_from_seeds": "以旧用例为种子全面扩写",
    }
    emit_task_event(
        task_id,
        "started",
        f"开始基于导入历史用例 AI 生成平台测试用例（模式：{mode_label_map[mode]}）",
    )
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            task_row = db.get(AgentTaskRow, task_id)
            fallback_payload = dict(task_row.payload or {}) if task_row else {}
            rules = db.scalars(
                select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")
            ).all()
            cl = db.scalar(
                select(ReviewChecklistRow)
                .where((ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None)))
                .order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
            )
            cfg, extra_env = db_to_project_config(db, project_id)
            ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)
            project_code = proj.code
            req_title = req.title if req else ""
            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None

        report, legacy_md = _load_imported_case_batch(project_id, batch_id, fallback_payload)
        imported_cases = report.cases
        imported_count = len(imported_cases)
        if imported_count == 0 and not report.unstructured_docs:
            raise ValueError("当前导入批次不包含任何有效的历史测试用例或文本内容")

        # 建立多键映射（原编号、#序号、纯序号字符串 -> 标准 ref_key），用于统计覆盖率与需求归属
        all_legacy_refs: list[str] = []
        alias_to_ref: dict[str, str] = {}
        ref_to_title: dict[str, str] = {}
        for item in imported_cases:
            rk = item.ref_key
            all_legacy_refs.append(rk)
            ref_to_title[rk] = item.title
            for alias_tok in (rk, rk.lower(), f"#{item.index}", str(item.index), item.legacy_code, item.legacy_code.lower()):
                if alias_tok:
                    alias_to_ref[alias_tok] = rk

        req_map = dict(legacy_to_req_id or {})
        covered_refs: set[str] = set()
        created_ids: list[str] = []
        supplemented_ids_shared: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []
        db_save_lock = threading.Lock()
        rule_code_to_id = _build_rule_code_map(list(rules))
        alias = load_models().model_for("case_import", model)
        _set_task_model(task_id, alias)
        custom_prompt_clean = (custom_prompt or "").strip()
        default_module = (
            req_title[:40]
            if req_title
            else (imported_cases[0].module[:40] if imported_cases and imported_cases[0].module else "核心业务")
        )
        default_actor = cfg.accounts[0].alias if cfg.accounts else "default"
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        def _make_import_save_tool(
            *,
            ctx_state_ref: dict[str, Any],
            scope_all_refs: list[str],
            scope_covered_refs: set[str],
            target_id_bucket: list[str],
            shard_prefix: str = "",
        ) -> Any:
            scope_total = len(scope_all_refs)

            @tool(
                "save_test_cases",
                "批量保存基于导入历史用例生成的平台标准测试用例（每批最多 30 条），自动建立新旧用例血缘溯源与需求关联，并反馈当前分片尚未覆盖的历史用例清单。",
                {
                    "type": "object",
                    "properties": {
                        "test_cases": {
                            "type": "array",
                            "maxItems": 30,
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
                                    "source_legacy_codes": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "本用例转化或派生自哪些导入历史用例编号（如 ['TYQG-AQ-20261126-003'] 或 ['#1']）",
                                    },
                                    "trace": _TRACE_SCHEMA,
                                    "rationale": {"type": "string"},
                                },
                                "required": ["title", "dimension", "priority", "steps", "expectations"],
                            },
                        }
                    },
                    "required": ["test_cases"],
                },
            )
            async def save_imported_test_cases_tool(args: dict[str, Any]) -> dict[str, Any]:
                raw_list = list(args.get("test_cases") or [])
                valid_db_tables: set[str] = ctx_state_ref.get("valid_db_tables") or set()
                prepared_rows: list[tuple[dict[str, Any], list[str], dict[str, Any]]] = []
                trace_errs: list[str] = []

                for idx, raw in enumerate(raw_list):
                    raw_src = raw.get("source_legacy_codes") or []
                    if isinstance(raw_src, str):
                        raw_src = [raw_src]
                    src_codes: list[str] = []
                    for tok in raw_src:
                        cleaned = _normalize_legacy_ref_token(str(tok))
                        if not cleaned:
                            continue
                        canonical = alias_to_ref.get(cleaned) or alias_to_ref.get(cleaned.lower()) or cleaned
                        if canonical not in src_codes:
                            src_codes.append(canonical)

                    trace_obj = dict(raw.get("trace") or {}) if isinstance(raw.get("trace"), dict) else {}
                    doc_refs_raw = trace_obj.get("doc_refs")
                    if isinstance(doc_refs_raw, str):
                        doc_refs = [doc_refs_raw.strip()] if doc_refs_raw.strip() else []
                    elif isinstance(doc_refs_raw, list):
                        doc_refs = [str(x).strip() for x in doc_refs_raw if str(x).strip()]
                    else:
                        doc_refs = []
                    for sc in src_codes:
                        tag = f"legacy:{sc}"
                        if tag not in doc_refs:
                            doc_refs.append(tag)
                    if "imported_cases/legacy_cases.md" not in doc_refs:
                        doc_refs.append("imported_cases/legacy_cases.md")
                    trace_obj["doc_refs"] = doc_refs
                    if src_codes:
                        trace_obj["legacy_codes"] = src_codes

                    # 过滤剔除不存在的 code_refs / db_tables 或无效 api_endpoints，保留真实已核验资产，避免单条笔误打回整批 20 条用例
                    raw_code_refs = trace_obj.get("code_refs")
                    if isinstance(raw_code_refs, str):
                        raw_code_refs = [raw_code_refs]
                    if existing_repo_paths and isinstance(raw_code_refs, list):
                        clean_code_refs = [
                            str(cr).strip()
                            for cr in raw_code_refs
                            if str(cr).strip()
                            and not verify_asset_trace(
                                {"code_refs": [str(cr).strip()]},
                                repo_paths=existing_repo_paths,
                                require_non_empty=False,
                            )
                        ]
                        trace_obj["code_refs"] = clean_code_refs

                    raw_db_tables = trace_obj.get("db_tables")
                    if isinstance(raw_db_tables, str):
                        raw_db_tables = [raw_db_tables]
                    if valid_db_tables and isinstance(raw_db_tables, list):
                        valid_tbl_low = {t.strip().lower() for t in valid_db_tables if t and t.strip()}
                        clean_db_tables = [
                            str(tb).strip()
                            for tb in raw_db_tables
                            if str(tb).strip()
                            and (
                                str(tb).strip().lower() in valid_tbl_low
                                or str(tb).strip().lower().split(".")[-1] in valid_tbl_low
                            )
                        ]
                        trace_obj["db_tables"] = clean_db_tables

                    raw_eps = trace_obj.get("api_endpoints")
                    if isinstance(raw_eps, str):
                        raw_eps = [raw_eps]
                    if isinstance(raw_eps, list):
                        trace_obj["api_endpoints"] = [
                            str(ep).strip() for ep in raw_eps if str(ep).strip() and "/" in str(ep)
                        ]

                    errs = _validate_trace_if_needed(
                        trace_obj,
                        has_trace_key=True,
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=True,
                    )
                    if errs:
                        trace_errs.append(f"test_cases[{idx}]({raw.get('title', '')}): {'；'.join(errs)}")
                    prepared_rows.append((raw, src_codes, trace_obj))

                if trace_errs:
                    return _text({"accepted": False, "errors": trace_errs}, is_error=True)

                saved: list[dict[str, Any]] = []
                with db_save_lock:
                    with session_scope() as db2:
                        for raw, src_codes, trace_obj in prepared_rows:
                            code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                            r_ids = _resolve_rule_ids_from_codes(raw.get("rule_codes"), rule_code_to_id)
                            raw_surfaces = [str(s).strip() for s in (raw.get("surfaces") or []) if str(s).strip()]
                            ui_codes_low = {s["code"].lower() for s in ui_surfaces}
                            try:
                                _, norm_exps_saved = _repair_case_expectations_in_memory(raw.get("expectations"))
                            except Exception:  # noqa: BLE001
                                norm_exps_saved = raw.get("expectations") or []
                            has_ui_exp = any(isinstance(e, dict) and e.get("check") == "ui" for e in norm_exps_saved)
                            default_kinds = (
                                ["ui", "api"]
                                if (raw_surfaces and raw_surfaces[0].lower() in ui_codes_low and has_ui_exp)
                                else (["ui"] if (raw.get("dimension") == "ux" or has_ui_exp) else ["api"])
                            )
                            kinds = raw.get("kinds") or default_kinds
                            actor_val = str(raw.get("actor") or default_actor or "default").strip() or "default"
                            actors_val = raw.get("actors") or ([actor_val] if actor_val else [])

                            resolved_req_id = requirement_id
                            if not resolved_req_id and req_map and src_codes:
                                for sc in src_codes:
                                    hit = req_map.get(sc) or req_map.get(sc.lower())
                                    if hit:
                                        resolved_req_id = hit
                                        break

                            dim_val = str(raw.get("dimension") or "functional").strip()
                            if dim_val not in _VALID_DIMENSIONS:
                                dim_val = "functional"
                            prio_val = str(raw.get("priority") or "P1").strip().upper()
                            if prio_val not in _VALID_PRIORITIES:
                                prio_val = "P1"

                            row = TestCaseRow(
                                code=code,
                                project_id=project_id,
                                version_id=version_id,
                                requirement_id=resolved_req_id,
                                title=str(raw["title"])[:300],
                                module=str(raw.get("module") or default_module)[:128],
                                dimension=dim_val,
                                priority=prio_val,
                                kinds=kinds,
                                surfaces=raw_surfaces,
                                actor=actor_val,
                                actors=actors_val,
                                preconditions=raw.get("preconditions") or [],
                                setup_steps=raw.get("setup_steps") or [],
                                steps=raw["steps"],
                                teardown_steps=raw.get("teardown_steps") or [],
                                expectations=norm_exps_saved,
                                rule_ids=r_ids,
                                trace=trace_obj,
                                rationale=str(raw.get("rationale") or ""),
                                status="in_review",
                                regression_kind=("ui" if kinds == ["ui"] else "api"),
                                created_by={
                                    "task_id": task_id,
                                    "workflow": "case_import",
                                    "model": alias,
                                    "import_batch_id": batch_id,
                                    "generation_mode": mode,
                                    "source_legacy_codes": src_codes,
                                },
                            )
                            db2.add(row)
                            db2.flush()
                            target_id_bucket.append(row.id)
                            for sc in src_codes:
                                if sc in ref_to_title:
                                    covered_refs.add(sc)
                                    scope_covered_refs.add(sc)
                            saved.append(
                                {
                                    "id": row.id,
                                    "code": code,
                                    "title": row.title,
                                    "requirement_id": resolved_req_id,
                                    "source_legacy_codes": src_codes,
                                }
                            )
                    global_cov_count = len(covered_refs)
                    scope_cov_count = len(scope_covered_refs)

                remaining = [
                    f"{rk}: {ref_to_title[rk]}"
                    for rk in scope_all_refs
                    if rk not in scope_covered_refs
                ]
                emit_task_event(
                    task_id,
                    "cases_saved",
                    f"{shard_prefix}已保存 {len(saved)} 条平台测试用例（总原用例覆盖 {global_cov_count}/{imported_count}）",
                    {
                        "items": saved,
                        "covered_legacy_count": global_cov_count,
                        "total_legacy_count": imported_count,
                        "shard_covered_count": scope_cov_count,
                        "shard_total_count": scope_total,
                    },
                )
                return _text(
                    {
                        "saved": saved,
                        "covered_legacy_count": scope_cov_count,
                        "total_legacy_count": scope_total,
                        "remaining_uncovered_legacy": remaining[:30],
                    }
                )

            return save_imported_test_cases_tool

        def _build_mode_guidance(batch_count: int, batch_target: int) -> tuple[str, str]:
            if mode == "strict_1to1":
                guidance = (
                    f"## 生成模式：严格逐条规范化转化（`strict_1to1`）\n"
                    f"- 当前清单共包含 **{batch_count}** 条历史用例。请严格围绕导入清单**逐条 1:1 转化**为本平台标准测试用例（除非单条原用例包含多个互斥角色或独立入口确需拆分为 2 条，否则禁止凭空发散与导入用例无关的新功能模块用例）；\n"
                    f"- 请按每条历史用例原本的交互形态精准决定 `surfaces` 与 `kinds`（涉及页面点击/表单编辑的标 `ui` 并做 UI ↔ API ↔ DB 核验；涉及接口篡改/越权/网关校验的标 `api` / `permission`），不强行套用无关页面的配比；\n"
                    f"- 必须检查工具返回的 `remaining_uncovered_legacy`，直至全部 {batch_count} 条导入用例均已转化落库。"
                )
                return guidance, ""
            if mode == "expand_from_seeds":
                guidance = (
                    f"## 生成模式：以历史用例为种子全面扩写（`expand_from_seeds`）\n"
                    f"- 当前清单共包含 **{batch_count}** 条历史用例，作为本项目的领域种子与历史基线；\n"
                    f"- 第一步先将全部 {batch_count} 条导入用例高质量转化为本平台标准测试用例（标明 `source_legacy_codes`），第二步结合 `.aqa-context/code_map/coverage_ledger.md` 未覆盖接口与前端路由、`rules/all_rules.md` 与 `requirements/` 全面扩展五维高价值测试场景，总目标约 **{batch_target}** 条以上。"
                )
                return guidance, _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_design")
            guidance = (
                f"## 生成模式：智能转化并补齐边界（`transform_and_enhance`，推荐）\n"
                f"- 当前清单共包含 **{batch_count}** 条历史用例；\n"
                f"- 第一优先确保全部 **{batch_count}** 条历史用例 **100% 转化为本平台标准可执行用例**（关注 `save_test_cases` 返回的 `remaining_uncovered_legacy` 做到零遗漏）；\n"
                f"- 在忠实转化每一条历史用例的同时，针对这些用例所涉业务模块、关联需求与代码实现，智能补齐高价值逆向边界、角色越权对偶校验、保存后刷新回读与数据库一致性断言，总目标约 **{batch_target}** 条；\n"
                f"- 凡涉及前端页面的导入用例（且项目已配置 Web/H5 入口），请升级为包含 `ui` 交互 + 接口/库表三角对账的完整端到端用例。"
            )
            return guidance, ""

        req_section = (
            f"## 关联目标需求\n- 已指定需求：{req_title}（完整内容见 `.aqa-context/requirements/CURRENT_REQUIREMENT.md`）\n"
            if req_title
            else (
                f"## 关联需求映射\n- 已根据导入文件自动匹配/同步 {len(set(req_map.values()))} 条版本需求；你在 `save_test_cases` 中正确填写 `source_legacy_codes` 后，平台将自动为每条新用例关联对应需求。\n"
                if req_map
                else "## 关联需求\n- 未指定单一需求，按导入历史用例涉及的业务模块与原需求信息组织用例。\n"
            )
        )
        focus_section = (
            f"\n## 人工补充转换说明（最高优先级）\n{custom_prompt_clean}\n"
            if custom_prompt_clean
            else ""
        )

        settings = RuntimeSettings()
        shards = _partition_imported_cases_into_shards(imported_cases, req_map, shard_size=_IMPORT_SHARD_SIZE)

        if len(shards) > 1:
            emit_task_event(
                task_id,
                "sharding_started",
                f"导入历史用例共 {imported_count} 条，已按模块/需求自动拆分为 {len(shards)} 个分片（并发 {_IMPORT_SHARD_CONCURRENCY}）执行 AI 源码级转化…",
                {"shards_total": len(shards), "imported_count": imported_count, "concurrency": _IMPORT_SHARD_CONCURRENCY},
            )
            warmup_ctx, warmup_hook, _, _ = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=f"{task_id}-warmup",
                task_id=task_id,
                workflow="case_import",
                model=alias,
                version_id=version_id,
                requirement_id=requirement_id,
                extra_files={},
                spec_conflicts=spec_conflicts,
            )
            warm_backend_apis: list[dict[str, Any]] = []
            warm_frontend_routes: list[dict[str, Any]] = []
            with tempfile.TemporaryDirectory(prefix="aqa-import-warm-") as warm_tmp:
                await warmup_hook(Path(warm_tmp))
                warm_cm = Path(warm_tmp) / ".aqa-context" / "code_map"
                b_json = warm_cm / "backend_apis.json"
                f_json = warm_cm / "frontend_routes.json"
                if b_json.exists():
                    try:
                        loaded_b = json.loads(b_json.read_text(encoding="utf-8"))
                        if isinstance(loaded_b, list):
                            warm_backend_apis = loaded_b
                    except Exception:  # noqa: BLE001
                        warm_backend_apis = []
                if f_json.exists():
                    try:
                        loaded_f = json.loads(f_json.read_text(encoding="utf-8"))
                        if isinstance(loaded_f, list):
                            warm_frontend_routes = loaded_f
                    except Exception:  # noqa: BLE001
                        warm_frontend_routes = []
            final_manifest = warmup_ctx["manifest"]
            warm_valid_db_tables = sorted(warmup_ctx.get("valid_db_tables") or set())

            shard_sem = asyncio.Semaphore(_IMPORT_SHARD_CONCURRENCY)
            agent_runs: list[tuple[str, AgentResult]] = []
            shard_errors: list[str] = []
            completed_shards_count = 0
            _SHARD_BUILTIN_TOOLS: list[str] = []
            _SHARD_ALLOWED_MCP = {"report_spec_conflict"}
            _SHARD_SYSTEM_APPEND = (
                "你是资深全栈测试设计专家，负责将提示词中内嵌的历史测试用例转化为本平台（AQA v2）标准、可断言、可自动化的五维测试用例。\n"
                "- 所有历史用例与项目真实入口、账号、前端路由、后端接口及数据库表清单均已直接内嵌在用户提示词中，无需读取任何外部文件，请直接调用 `mcp__aqa__save_test_cases` 批量落库。\n"
                "- 忠实保留每条历史用例核心业务与安全测试意图，自动忽略原表复制粘贴错位的描述噪音；\n"
                "- 将纯手工步骤（如复制 cURL/Postman/肉眼查看）重构为平台托管账号（`actor`/`actors`）与真实端面（`surfaces`/`kinds`，前端交互标 `ui` 并兼顾接口/库表三角对账，接口越权/网关校验标 `api`）可执行步骤；\n"
                "- 补齐非破坏性 `setup_steps` 与 `teardown_steps`（测试数据使用项目 `data_prefix`），严禁破坏系统全局默认模板或账号凭证；\n"
                "- 将“显示正常/删除失败/修改成功”等模糊预期细化为标准 `E1`、`E2`...（匹配 `^E\\d+$`），明确 `check`（`api`/`ui`/`db`/`permission`）与具体 `key_values`；\n"
                "- 每条用例必须填写 `source_legacy_codes` 标明源历史用例编号，并从提示词速查清单中选用匹配的 `trace`（`code_refs`、`api_endpoints`、`db_tables`）；\n"
                "- 思考链极简纪律：在内部思考（thinking）阶段严禁逐条起草完整用例或预写 JSON 草稿，思考控制在 15 行以内仅做简要编号映射，随后立即直接输出 `mcp__aqa__save_test_cases` 工具调用完成落库！"
            )

            async def _run_one_import_shard(shard: dict[str, Any]) -> None:
                nonlocal completed_shards_count
                s_idx: int = shard["shard_index"]
                s_label: str = shard["label"]
                s_cases: list[Any] = shard["cases"]
                s_indices = [c.index for c in s_cases]
                s_all_refs = [c.ref_key for c in s_cases]
                s_covered: set[str] = set()
                s_report = filter_legacy_report(report, s_indices)
                s_md = render_legacy_cases_markdown(s_report)
                s_digest = _build_shard_code_digest(
                    s_cases, warm_frontend_routes, warm_backend_apis, warm_valid_db_tables, cfg
                )
                s_target = max(len(s_cases), round(target * len(s_cases) / max(1, imported_count)))
                s_mode_guidance, s_web_ui_block = _build_mode_guidance(len(s_cases), s_target)
                s_extra_files = {
                    "imported_cases/legacy_cases.json": s_report.to_dict(),
                    "imported_cases/legacy_cases.md": s_md,
                    "imported_cases/shard_code_digest.md": s_digest,
                }
                s_prefix = f"[分片 {s_idx}/{len(shards)}] "

                async with shard_sem:
                    emit_task_event(
                        task_id,
                        "shard_started",
                        f"{s_prefix}开始转化分片「{s_label}」（{len(s_cases)} 条历史用例，目标约 {s_target} 条）…",
                        {"shard_index": s_idx, "shards_total": len(shards), "label": s_label, "case_count": len(s_cases)},
                    )
                    ctx_s, hook_s, base_tools_s, roots_s = _make_context_setup(
                        project_id=project_id,
                        cfg=cfg,
                        extra_env=extra_env,
                        sub_task_id=f"{task_id}-s{s_idx:02d}",
                        task_id=task_id,
                        workflow="case_import",
                        model=alias,
                        version_id=version_id,
                        requirement_id=requirement_id,
                        extra_files=s_extra_files,
                        spec_conflicts=spec_conflicts,
                    )
                    save_tool_s = _make_import_save_tool(
                        ctx_state_ref=ctx_s,
                        scope_all_refs=s_all_refs,
                        scope_covered_refs=s_covered,
                        target_id_bucket=created_ids,
                        shard_prefix=s_prefix,
                    )
                    shard_mcp_tools_s = [
                        *(t for t in base_tools_s if getattr(t, "name", "") in _SHARD_ALLOWED_MCP),
                        save_tool_s,
                    ]
                    s_prompt = f"""# 导入历史测试用例 → AI 生成本平台标准测试用例（分片 {s_idx}/{len(shards)}：{s_label}）
项目：{cfg.name}（{project_id}）
{s_mode_guidance}
{req_section}{focus_section}{s_web_ui_block}
## 极速高质执行纪律（1–3 轮直接落库，严禁盲目遍历大仓库）
1. **下方已完整内嵌本分片全部 {len(s_cases)} 条历史用例及预匹配的真实前端路由、后端接口（含 `repo/file`）与数据库表清单**；
2. **请勿再读取 574KB 的 `backend_apis.md` 或遍历无关仓库**，绝大多数情况下无需调用 `Read`/`Grep`/`Glob`，请直接在**第 1–2 轮**调用 `mcp__aqa__save_test_cases`（单次最多 30 条）一次性或分 2 批完成本分片全部 {len(s_cases)} 条用例转化落库！
3. 每条用例须具备规范 `title`、准确 `module`/`dimension`/`priority`/`surfaces`/`kinds`、对齐项目的 `actor`/`actors`、非破坏性 `setup_steps`/`teardown_steps`、清晰可执行 `steps`、规范编号 `E1`..`En` 且含具体 `key_values` 的 `expectations`、`source_legacy_codes` 以及真实可校验的 `trace`；
4. `trace` 中的 `code_refs` 与 `db_tables` **必须严格从下方速查清单（或你亲眼 `Grep` 确认存在的路径）中选取**，严禁臆造不存在的文件路径或表名；若某用例无明确匹配表名，可仅填写 `api_endpoints` 与 `code_refs`（`doc_refs` 由平台自动注入）。
5. 落库后检查工具返回的 `remaining_uncovered_legacy`，确保本分片全部 {len(s_cases)} 条零遗漏即可立即结束；
6. 为避免输出超长截断，每条用例的 `rationale` 精炼为 1 句核心设计依据，`steps` 与 `expectations` 表述精准紧凑，单次调用 `mcp__aqa__save_test_cases` 一次性落库本分片全部用例；
7. 思考链极简纪律：在内部思考（thinking）阶段严禁逐条起草完整用例或预写 JSON 草稿，思考控制在 15 行以内仅做简要编号映射，随后立即直接输出 `mcp__aqa__save_test_cases` 工具调用完成落库！

{s_digest}

---

## 本分片待转化历史测试用例清单（共 {len(s_cases)} 条）
{s_md}
"""
                    task_s = AgentTask(
                        workflow="case_import",
                        project=cfg,
                        model=alias,
                        task_id=f"{task_id}-s{s_idx:02d}",
                        prompt=s_prompt,
                        label=f"历史用例转化·分片{s_idx}/{len(shards)}",
                        system_append=_SHARD_SYSTEM_APPEND,
                        builtin_tools=_SHARD_BUILTIN_TOOLS,
                        mcp_tools=shard_mcp_tools_s,
                        skills=[],
                        max_turns=6,
                        extra_read_roots=roots_s,
                        prepare_workdir_hook=hook_s,
                        on_event=lambda k, m, d: emit_task_event(task_id, k, f"{s_prefix}{m}", d),
                    )
                    res_s = await run_agent(task_s, settings)
                    with db_save_lock:
                        agent_runs.append((f"分片{s_idx}({s_label})", res_s))
                        if res_s.status != "completed" and res_s.errors:
                            shard_errors.append(f"分片{s_idx}({s_label}): {'; '.join(res_s.errors)}")

                    # 若阶段一仍有漏转历史用例，立即触发轻量分片定向补漏
                    uncovered_items = [c for c in s_cases if c.ref_key not in s_covered]
                    if uncovered_items:
                        gap_indices = [c.index for c in uncovered_items]
                        gap_refs = [c.ref_key for c in uncovered_items]
                        gap_report = filter_legacy_report(report, gap_indices)
                        gap_md = render_legacy_cases_markdown(gap_report)
                        emit_task_event(
                            task_id,
                            "shard_gap_fill",
                            f"{s_prefix}检测到 {len(uncovered_items)} 条历史用例未覆盖，自动执行定向补漏…",
                            {"shard_index": s_idx, "uncovered_count": len(uncovered_items)},
                        )
                        ctx_g, hook_g, base_tools_g, roots_g = _make_context_setup(
                            project_id=project_id,
                            cfg=cfg,
                            extra_env=extra_env,
                            sub_task_id=f"{task_id}-s{s_idx:02d}-gap",
                            task_id=task_id,
                            workflow="case_import",
                            model=alias,
                            version_id=version_id,
                            requirement_id=requirement_id,
                            extra_files={
                                "imported_cases/legacy_cases.json": gap_report.to_dict(),
                                "imported_cases/legacy_cases.md": gap_md,
                                "imported_cases/shard_code_digest.md": s_digest,
                            },
                            spec_conflicts=spec_conflicts,
                        )
                        save_tool_g = _make_import_save_tool(
                            ctx_state_ref=ctx_g,
                            scope_all_refs=gap_refs,
                            scope_covered_refs=s_covered,
                            target_id_bucket=supplemented_ids_shared,
                            shard_prefix=f"[分片 {s_idx}/{len(shards)}·补漏] ",
                        )
                        shard_mcp_tools_g = [
                            *(t for t in base_tools_g if getattr(t, "name", "") in _SHARD_ALLOWED_MCP),
                            save_tool_g,
                        ]
                        gap_prompt = f"""# 导入历史测试用例分片定向补漏（分片 {s_idx}/{len(shards)}：{s_label}）
以下 **{len(uncovered_items)}** 条历史测试用例在上一轮尚未落库，请在第 1 轮直接调用 `mcp__aqa__save_test_cases` 一次性补齐！
{req_section}{focus_section}
## 补漏硬性要求
1. 直接基于下方内嵌的历史用例与速查清单，将这 {len(uncovered_items)} 条历史用例 100% 转化为本平台标准可执行用例；
2. 每条须填写 `source_legacy_codes`、`steps`、规范 `E1..En` `expectations` 与真实可校验的 `trace`（`code_refs`/`db_tables` 仅允许从下方速查清单选取，若无匹配可仅填 `api_endpoints` 与 `doc_refs`）；
3. 一次性调用 `mcp__aqa__save_test_cases` 落库直至 `remaining_uncovered_legacy` 为空。

{s_digest}

---

## 待补漏历史测试用例（共 {len(uncovered_items)} 条）
{gap_md}
"""
                        task_g = AgentTask(
                            workflow="case_import",
                            project=cfg,
                            model=alias,
                            task_id=f"{task_id}-s{s_idx:02d}-gap",
                            prompt=gap_prompt,
                            label=f"历史用例补漏·分片{s_idx}/{len(shards)}",
                            system_append=_SHARD_SYSTEM_APPEND,
                            builtin_tools=_SHARD_BUILTIN_TOOLS,
                            mcp_tools=shard_mcp_tools_g,
                            skills=[],
                            max_turns=4,
                            extra_read_roots=roots_g,
                            prepare_workdir_hook=hook_g,
                            on_event=lambda k, m, d: emit_task_event(task_id, k, f"{s_prefix}补漏·{m}", d),
                        )
                        res_g = await run_agent(task_g, settings)
                        with db_save_lock:
                            agent_runs.append((f"分片{s_idx}补漏", res_g))

                    with db_save_lock:
                        completed_shards_count += 1
                        done_now = completed_shards_count
                        total_saved_now = len(created_ids) + len(supplemented_ids_shared)
                        cov_now = len(covered_refs)
                    emit_task_event(
                        task_id,
                        "shard_completed",
                        f"已完成分片 {done_now}/{len(shards)}（{s_label}）：累计生成 {total_saved_now} 条平台用例，原用例覆盖 {cov_now}/{imported_count}",
                        {
                            "shard_index": s_idx,
                            "shards_completed": done_now,
                            "shards_total": len(shards),
                            "total_saved": total_saved_now,
                            "covered_legacy_count": cov_now,
                            "total_legacy_count": imported_count,
                        },
                    )

            await asyncio.gather(*(_run_one_import_shard(sh) for sh in shards))

            all_created_ids = list(created_ids) + [
                cid for cid in supplemented_ids_shared if cid not in set(created_ids)
            ]
            final_status = "completed" if len(all_created_ids) > 0 else "failed"
            err_text = "" if final_status == "completed" else ("; ".join(shard_errors) or "所有分片均未成功生成测试用例")
            _finish_task(
                task_id,
                final_status,
                {
                    "batch_id": batch_id,
                    "generation_mode": mode,
                    "imported_case_count": imported_count,
                    "shards_total": len(shards),
                    "shards_completed": completed_shards_count,
                    "shard_errors": shard_errors,
                    "covered_legacy_codes": sorted(covered_refs),
                    "created_case_ids": all_created_ids,
                    "stage1_case_ids": created_ids,
                    "supplemented_case_ids": supplemented_ids_shared,
                    "count": len(all_created_ids),
                    "turns": sum(r.num_turns for _, r in agent_runs),
                    "critic_review": {},
                    "spec_conflicts": spec_conflicts,
                    "agent_telemetry": _build_agent_telemetry(agent_runs, ["test-design"], context_manifest=final_manifest),
                },
                error=err_text,
            )
            return

        # 单分片模式（<= 25 条）：完整保留阶段一转化设计 + 阶段二红蓝对抗评审闭环
        legacy_extra_files = {
            "imported_cases/legacy_cases.json": report.to_dict(),
            "imported_cases/legacy_cases.md": legacy_md,
        }
        ctx_state1, prepare_hook1, base_tools1, extra_read_roots1 = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
            task_id=task_id,
            workflow="case_import",
            model=alias,
            version_id=version_id,
            requirement_id=requirement_id,
            extra_files=legacy_extra_files,
            spec_conflicts=spec_conflicts,
        )
        save_imported_test_cases_tool = _make_import_save_tool(
            ctx_state_ref=ctx_state1,
            scope_all_refs=all_legacy_refs,
            scope_covered_refs=covered_refs,
            target_id_bucket=created_ids,
        )

        mode_guidance, web_ui_block = _build_mode_guidance(imported_count, target)
        prompt = f"""# 导入历史测试用例 → AI 生成本平台标准测试用例（阶段一：转化与设计）
项目：{cfg.name}（{project_id}）
{mode_guidance}
{req_section}{focus_section}{web_ui_block}
## 原生上下文挂载导航（全量无截断）
1. **首先完整阅读导入的历史测试用例档案**：
   - `.aqa-context/imported_cases/legacy_cases.md`（精简可读版）
   - `.aqa-context/imported_cases/legacy_cases.json`（结构化 JSON）
2. 阅读 `.aqa-context/INDEX.md` 与 `.aqa-context/project.json`，确认本项目已配置的系统入口（`surfaces`）、测试账号（`accounts`）与数据前缀（`data_prefix`）；
3. 按需查阅 `.aqa-context/code_map/`（接口路径、DTO 字段、前端路由与权限注解）、`.aqa-context/repos/` 源码、`.aqa-context/db/`（真实库表与 `account_data_map.md`）、`.aqa-context/rules/all_rules.md` 与 `.aqa-context/assets/test_cases.md`（防重复）。

## 转化硬性要求
- 覆盖维度：{', '.join(dims)}；
- 每条用例必须具备：规范 `title`、准确 `module`/`dimension`/`priority`/`surfaces`/`kinds`、对齐项目的 `actor`/`actors`、非破坏性 `setup_steps` 与 `teardown_steps`、清晰可执行 `steps`、规范编号 `E1`..`En` 且含具体 `key_values` 的 `expectations`；
- 每条转化用例必须在 `source_legacy_codes` 中标明源历史用例编号（如 `["TYQG-AQ-20261126-003"]` 或 `["#1"]`），并填写真实可验证的 `trace`；
- 逐批（每批最多 30 条）调用 `mcp__aqa__save_test_cases` 保存，并根据工具返回的 `remaining_uncovered_legacy` 查漏补缺。
"""
        task1 = AgentTask(
            workflow="case_import",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label="历史用例 AI 转化设计智能体",
            system_append=_compose_workflow_system_append(
                "你是资深全栈测试设计专家，负责将用户导入的历史测试用例结合项目全量上下文转化为本平台标准五维测试用例。",
                preferred_attr="CASE_IMPORT_DESIGN_SYSTEM",
            ),
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[*base_tools1, save_imported_test_cases_tool],
            skills=["test-design"],
            max_turns=settings.max_turns_case_design,
            extra_read_roots=extra_read_roots1,
            prepare_workdir_hook=prepare_hook1,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(
            task_id,
            "agent_running",
            f"模型 {alias} 正在研读 {imported_count} 条导入历史用例与项目上下文并转化为平台测试用例…",
        )
        res1 = await run_agent(task1, settings)

        agent_runs = [("历史用例转化设计", res1)]
        used_skills: list[str] = ["test-design"]
        critic_review_saved: dict[str, Any] = {}
        final_manifest = ctx_state1["manifest"]

        # 阶段二：独立红蓝对抗评审（核查历史用例覆盖完整性、模糊预期与可自动化程度）
        if len(created_ids) > 0:
            review_cases_payload: list[dict[str, Any]] = []
            with session_scope() as db:
                stage1_cases = db.scalars(
                    select(TestCaseRow).where(TestCaseRow.id.in_(created_ids)).order_by(TestCaseRow.code)
                ).all()
                for c in stage1_cases:
                    try:
                        tp_c = _case_to_test_point(c)
                        norm_exps_c = [e.model_dump(mode="json") for e in tp_c.expectations]
                    except Exception as exc:  # noqa: BLE001
                        emit_task_event(
                            task_id,
                            "case_conversion_warning",
                            f"红蓝对抗评审跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                        continue
                    review_cases_payload.append(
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
                            "expectations": norm_exps_c,
                            "rule_ids": c.rule_ids or [],
                            "trace": c.trace or {},
                            "rationale": c.rationale,
                        }
                    )

            uncovered_for_critic = [
                f"{rk}: {ref_to_title[rk]}" for rk in all_legacy_refs if rk not in covered_refs
            ]
            critic_alias = load_models().model_for("case_review", model)
            stage2_task_id = f"{task_id}-critic"
            review_input = {
                "scope_title": f"导入历史用例转化红蓝对抗评审（{len(review_cases_payload)} 条，模式={mode}）",
                "generation_mode": mode,
                "uncovered_legacy_cases": uncovered_for_critic,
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
                extra_files={
                    "review_input.json": review_input,
                    **legacy_extra_files,
                },
                spec_conflicts=spec_conflicts,
            )
            # strict_1to1 仅在仍有遗漏原用例时允许补齐，否则禁止发散实例化额外用例
            allow_critic_supplement = (mode != "strict_1to1") or bool(uncovered_for_critic)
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
                legacy_to_req_id=req_map,
                allow_missing_instantiation=allow_critic_supplement,
            )
            critic_mode_note = (
                "- 当前为 **严格逐条规范化转化（`strict_1to1`）** 模式：`missing_scenarios` 仅用于补齐 `review_input.json` 中 `uncovered_legacy_cases` 所列被阶段一遗漏的原历史用例（须填 `source_legacy_codes`）；若全部导入用例均已覆盖，请将 `missing_scenarios` 传空数组 `[]`，切勿发散无关场景。"
                if mode == "strict_1to1"
                else "- 请对照 `.aqa-context/imported_cases/legacy_cases.md` 与项目源码/规则，在 `missing_scenarios` 中优先补齐被遗漏的历史用例及所涉模块的高危逆向/越权漏测场景（尽量注明 `source_legacy_codes`）。"
            )
            web_ui_mandate_critic = (
                _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_review")
                if mode == "expand_from_seeds"
                else ""
            )
            critic_prompt = f"""# 导入历史用例转化质量红蓝对抗评审（阶段二）
你是独立对抗评审专家（蓝军 Critic），阶段一已基于导入的 {imported_count} 条历史用例生成了 {len(review_cases_payload)} 条平台待审用例。
- 待评审用例与未覆盖原用例清单位于 `.aqa-context/review_input.json`；
- 原始导入的历史用例全量档案位于 `.aqa-context/imported_cases/legacy_cases.md` 与 `.aqa-context/imported_cases/legacy_cases.json`；
- 项目上下文位于 `.aqa-context/`（先读 `.aqa-context/INDEX.md`）。
{web_ui_mandate_critic}
## 对抗核查重点
1. 核对每条转化用例是否完整保留了原历史用例的核心业务与安全校验意图，且剔除了原表人工复制粘贴错位的描述噪音；
2. 严查模糊预期（如“显示正常/删除失败/访问失败”未细化为带 `key_values` 的 `E1..En`）、缺失非破坏性 `setup_steps`/`teardown_steps` 或残留手工 Postman/cURL 步骤的问题，在 `revised` 中直接修正；
3. {critic_mode_note}
4. 完成核查后调用 `mcp__aqa__submit_review` 一次性闭环落库。
"""
            task2 = AgentTask(
                workflow="case_review",
                project=cfg,
                model=critic_alias,
                task_id=stage2_task_id,
                prompt=critic_prompt,
                label="导入用例转化对抗评审智能体",
                system_append=_compose_workflow_system_append(
                    "你是苛刻的独立红蓝对抗测试评审专家，负责对照原始导入历史用例、需求、业务规则与源码核验转化质量并修订补漏。",
                    preferred_attr="CASE_REVIEW_SYSTEM",
                ),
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
            f"AI 达到单次最大分析轮数（{settings.max_turns_case_design} 轮）尚未完成转化，可分批勾选导入用例重试"
            if res1.status == "max_turns"
            else "; ".join(res1.errors)
        )
        _finish_task(
            task_id,
            final_status,
            {
                "batch_id": batch_id,
                "generation_mode": mode,
                "imported_case_count": imported_count,
                "shards_total": 1,
                "shards_completed": 1,
                "covered_legacy_codes": sorted(covered_refs),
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
            ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)
            project_code = proj.code

            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None
            cases_payload: list[dict[str, Any]] = []
            skipped_review_warns: list[tuple[str, dict[str, Any]]] = []
            for c in cases:
                try:
                    tp_c = _case_to_test_point(c)
                    norm_exps_c = [e.model_dump(mode="json") for e in tp_c.expectations]
                except Exception as exc:  # noqa: BLE001
                    skipped_review_warns.append(
                        (
                            f"评审阶段隔离跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                    )
                    continue
                cases_payload.append(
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
                        "expectations": norm_exps_c,
                        "rule_ids": c.rule_ids or [],
                        "trace": c.trace or {},
                        "rationale": c.rationale,
                        "status": c.status,
                    }
                )
            scope_title = req.title if req else f"当前版本综合评审（{len(cases_payload)} 条用例）"

        for warn_msg, warn_data in skipped_review_warns:
            emit_task_event(task_id, "case_conversion_warning", warn_msg, warn_data)

        if not cases_payload:
            _finish_task(task_id, "completed", {"note": "当前范围内暂无可评审的测试用例"})
            return

        alias = load_models().model_for("case_review", model)
        _set_task_model(task_id, alias)
        review_saved: dict[str, Any] = {}
        spec_conflicts: list[dict[str, Any]] = []
        rule_code_to_id = _build_rule_code_map(list(rules))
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
        web_ui_mandate_review = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_review")
        prompt = f"""# AI 源码+真库级测试用例评审
评审范围：{scope_title}（共 {len(cases_payload)} 条待评审用例）

## 原生上下文与评审输入（全量无截断）
- 本次待评审用例明细与自定义检查清单已完整写入 `.aqa-context/review_input.json`，请首先读取该文件与 `.aqa-context/INDEX.md`；
- 对照 `.aqa-context/requirements/`（含原型图，可调 `inspect_image`）、`.aqa-context/rules/`、`.aqa-context/code_map/`、`.aqa-context/db/` 与 `.aqa-context/repos/` 源码逐条核验；
- 若发现源码违背需求/规则或存在静态鉴权/边界漏洞，调用 `mcp__aqa__report_spec_conflict` 登记冲突单，并严禁将用例预期改弱迎合缺陷代码。
{web_ui_mandate_review}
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
            system_append=_compose_workflow_system_append(
                "你是资深测试评审专家，请遵循 case-review 技能，结合全量 .aqa-context/ 资产对照检查清单严格评审。",
                preferred_attr="CASE_REVIEW_SYSTEM",
            ),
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
            ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)
            cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()

        alias = load_models().model_for("script_generation", model)
        _set_task_model(task_id, alias)
        settings = RuntimeSettings()
        results_summary: list[dict[str, Any]] = []
        sub_runs: list[tuple[str, AgentResult]] = []
        spec_conflicts: list[dict[str, Any]] = []
        first_manifest: dict[str, Any] | None = None

        sem = asyncio.Semaphore(6)
        ordered_outcomes: dict[int, tuple[dict[str, Any], tuple[str, AgentResult] | None, dict[str, Any] | None]] = {}
        total_cases = len(cases)
        progress_state = {"done": 0, "passed": 0, "defect": 0, "skipped": 0}

        async def _gen_one(idx: int, tc: TestCaseRow) -> None:
            async with sem:
                try:
                    await _gen_one_body(idx, tc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    bad_code = str(getattr(tc, "code", "") or getattr(tc, "id", f"case-{idx}"))
                    err_msg = f"{type(exc).__name__}: {exc}"
                    progress_state["done"] += 1
                    progress_state["skipped"] += 1
                    emit_task_event(
                        task_id,
                        "case_conversion_warning",
                        f"[{idx}/{total_cases}] 用例 {bad_code} 脚本生成单条异常，已隔离跳过并继续其余用例：{err_msg}",
                        {"index": idx, "total": total_cases, "case_id": getattr(tc, "id", None), "case_code": bad_code, "error": err_msg},
                    )
                    ordered_outcomes[idx] = (
                        {
                            "test_case_code": bad_code,
                            "status": "skipped_invalid",
                            "script_version": None,
                            "verification_status": "skipped",
                            "verification_note": f"单条异常已隔离跳过：{err_msg}",
                        },
                        None,
                        None,
                    )

        async def _gen_one_body(idx: int, tc: TestCaseRow) -> None:
            tp = _case_to_test_point(tc)
            norm_exps_payload = [e.model_dump(mode="json") for e in tp.expectations]
            fname = f"test_{tp.id.lower().replace('-', '_')}.py"
            sub_task_id = f"{task_id}-{tp.id}"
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
                "expectations": norm_exps_payload,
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
                            expected=str(defect_in.get("expected") or _safe_format_expectations_text(_tc.expectations)),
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

            web_ui_script_mandate = (
                _build_web_ui_e2e_script_mandate(tc, ui_surfaces)
                if script_kind != "regression_api" and _is_web_ui_e2e_case(tc, tp, ui_surfaces)
                else ""
            )
            mode_hint = (
                "本脚本将纳入版本回归自动化接口池：请全部采用 pytest + httpx（api('别名') + db.query），不得启动浏览器，务必用 aqa.unique() 与 aqa.register_cleanup() 保证双跑幂等。"
                if script_kind == "regression_api"
                else "请按用例维度生成完整可执行的 pytest 脚本（UI 用例先调 probe_ui_page 获取稳定定位器），写操作务必用 aqa.unique() 并通过 aqa.register_cleanup() 登记清理回调保证连续双跑幂等。"
            )
            prompt = f"""# 自动化脚本编写与实跑双跑验证
目标用例：{tc.code}（{tc.title}），脚本文件名：`{fname}`
{mode_hint}{web_ui_script_mandate}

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
                system_append=_compose_workflow_system_append(
                    "你是资深测试开发工程师，请遵循 pytest-script 技能，基于 .aqa-context/ 与真实试跑编写高稳定、幂等、可清理的自动化脚本。"
                ),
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
            if sr_tuple is not None:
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
            incoming_defect_type=defect_type,
            incoming_actual=actual,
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
                incoming_defect_type="越权放行",
                incoming_actual=f"{url_path} {factual}",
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
            raw_cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()
            cases: list[TestCaseRow] = []
            case_by_code: dict[str, TestCaseRow] = {}
            script_map: dict[str, TestScriptRow] = {}
            exec_skip_warns: list[tuple[str, dict[str, Any]]] = []
            for c in raw_cases:
                try:
                    tp_c = _case_to_test_point(c)
                    c.expectations = [e.model_dump(mode="json") for e in tp_c.expectations]
                except Exception as exc:  # noqa: BLE001
                    exec_skip_warns.append(
                        (
                            f"测试执行阶段隔离跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                    )
                    continue
                cases.append(c)
                case_by_code[c.code] = c
                if tp_c.id != c.code:
                    case_by_code.setdefault(tp_c.id, c)
                sc = db.scalars(
                    select(TestScriptRow).where(TestScriptRow.test_case_id == c.id).order_by(TestScriptRow.version.desc())
                ).first()
                if sc and (sc.filename or "").strip() and sc.source_code is not None:
                    script_map[c.id] = sc

            if not script_map:
                run_row = db.get(TestRunRow, run_id)
                if run_row:
                    run_row.status = "failed"
                    run_row.summary = {"total": 0, "error": 1, "note": "所选测试用例尚未生成可执行脚本"}
                    run_row.finished_at = datetime.now(UTC)
            else:
                cfg, extra_env = db_to_project_config(db, project_id)

        for warn_msg, warn_data in exec_skip_warns:
            emit_task_event(task_id, "case_conversion_warning", warn_msg, warn_data)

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
                            expected=_safe_format_expectations_text(tc.expectations),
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
                            expected=_safe_format_expectations_text(tc.expectations),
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
            async def _safe_process_one_failed(
                it: tuple[TestResultRow, TestCaseRow, TestScriptRow],
            ) -> tuple[str | None, tuple[str, AgentResult] | None]:
                try:
                    return await _process_one_failed(it)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _res_r, _tc_r, _ = it
                    bad_code = str(getattr(_tc_r, "code", "") or getattr(_res_r, "test_case_code", "<unknown>"))
                    emit_task_event(
                        task_id,
                        "case_conversion_warning",
                        f"失败用例 {bad_code} 根因诊断发生非阻断异常（已隔离跳过）：{type(exc).__name__}: {exc}",
                        {"case_code": bad_code, "error": f"{type(exc).__name__}: {exc}"},
                    )
                    return None, None

            triage_outputs = await asyncio.gather(*(_safe_process_one_failed(it) for it in failed_results))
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
    old_refs: list[AssertionRef] = []
    for raw_a in sc.assertions or []:
        with contextlib.suppress(Exception):
            ref = AssertionRef.model_validate(raw_a)
            with contextlib.suppress(ValueError):
                ref = ref.model_copy(update={"expectation_id": normalize_expectation_id(ref.expectation_id)})
            old_refs.append(ref)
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
        system_append=_compose_workflow_system_append(
            "你是资深测试失败根因诊断与自愈专家，遵循 triage 与 pytest-script 技能，善用 .aqa-context/ 证据、inspect_image 与 git_inspect 精准归因。"
        ),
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


_FALLBACK_PERSONA_PROMPTS: dict[str, str] = {
    "security_auditor": "角色人设【权限与越权审计员】：先读 .aqa-context/code_map/ 权限注解与 db/account_data_map.md，尝试直访受限路由、低权限按钮、跨部门/跨租户靶标 ID，并用 browser_network_log 审查 HTTP 200 JSON 响应体是否泄露前端隐藏的敏感字段，切换高低权限账号对比。",
    "boundary_breaker": "角色人设【边界与异常破坏者】：专挑表单留空、超长字符串、负数/零/极大数、特殊字符、下拉边界、文件上传、快速重复提交、未保存关闭弹窗等异常场景试探，所有写入带 [AQA-TEST] 前缀。",
    "flow_walker": "角色人设【核心业务流程巡检员】：按真实用户习惯走通主流程、列表分页筛选排序、详情跳转、状态流转与返回，结合 query_readonly_db 核查页面展示与数据库落库是否一致。",
    "ux_inspector": "角色人设【交互体验与控制台巡检员】：系统逛完可见菜单、子标签与弹窗，重点捕获白屏、JS 控制台报错、HTTP 4xx/5xx、HTTP 200 业务异常码（business_errors）、Toast/表单校验异常及交互卡死。",
    "cross_surface": "角色人设【多端协同巡检员】：按 .aqa-context/contracts/contracts.md 在发起端执行操作后，用 browser_switch_actor 切换到接收端（如企管端 → 员工端 / PC → H5）验证数据与状态是否实时同步。",
}

try:
    from aqa.exploration import PERSONA_PROMPTS as _EXPLORATION_PERSONA_PROMPTS

    PERSONA_PROMPTS: dict[str, str] = {**_FALLBACK_PERSONA_PROMPTS, **dict(_EXPLORATION_PERSONA_PROMPTS)}
except ImportError:
    PERSONA_PROMPTS = dict(_FALLBACK_PERSONA_PROMPTS)


def _get_persona_prompt_text(persona: str, default_key: str = "flow_walker") -> str:
    with contextlib.suppress(ImportError):
        import aqa.exploration as _exp_mod

        ext_map = getattr(_exp_mod, "PERSONA_PROMPTS", None)
        if isinstance(ext_map, dict) and ext_map:
            return str(ext_map.get(persona) or ext_map.get(default_key) or PERSONA_PROMPTS.get(persona, ""))
    return str(PERSONA_PROMPTS.get(persona) or PERSONA_PROMPTS.get(default_key, ""))


def _normalize_sentinel_route_key(raw_url_or_route: str) -> tuple[str, str]:
    """返回 (canonical_route_key, display_route)，例如 ('/checkout', '/checkout') 或 ('/', '/')。"""
    raw = str(raw_url_or_route or "/").strip() or "/"
    norm_ui = raw
    with contextlib.suppress(ImportError):
        from aqa.runtime.ui_perception import normalize_ui_route

        norm_ui = normalize_ui_route(raw)
    anchor = _normalize_api_or_route_anchor(norm_ui) or _normalize_api_or_route_anchor(raw)
    if anchor:
        return anchor, anchor
    return "/", "/"


def _classify_hard_sentinel_for_persistence(
    anom: dict[str, Any],
    *,
    include_a11y_audit: bool,
) -> dict[str, Any] | None:
    """筛选零误报高确信度 DOM 哨兵异常（破图、空交互控件、运行时脏占位符、>=50% 严重移动端碰撞，及按需开启的 a11y_*）。"""
    if not isinstance(anom, dict):
        return None
    kind = str(anom.get("kind") or "").strip().lower()
    cat = str(anom.get("category") or "").strip().lower()
    tier = str(anom.get("tier") or "").strip().lower()
    detail = str(anom.get("detail") or "").strip()
    sig = str(anom.get("signature") or "").strip()
    raw_route = str(anom.get("route") or anom.get("url") or anom.get("_step_url") or "/")
    route_key, disp_route = _normalize_sentinel_route_key(raw_route)

    is_a11y = tier == "a11y" or kind.startswith("a11y_") or cat.startswith("a11y")
    if is_a11y:
        if not include_a11y_audit:
            return None
        canon_cat = kind if kind.startswith("a11y_") else "a11y_violation"
        sel = str(anom.get("selector") or anom.get("src") or anom.get("placeholder") or sig or "element").strip()
        token = sel[:160]
        if kind == "a11y_low_contrast":
            ratio = anom.get("contrast_ratio")
            ratio_txt = f" ({ratio}:1 < 4.5:1)" if ratio is not None else ""
            title = f"[Route {disp_route}] Low text contrast{ratio_txt} on {sel[:64]}"
            expected = "Visible interactive text and labels meet WCAG AA 4.5:1 minimum contrast ratio"
        elif kind == "a11y_missing_form_label":
            title = f"[Route {disp_route}] Form control {sel[:64]} lacks accessible label"
            expected = "Every visible form control has an associated <label>, aria-label, or aria-labelledby"
        elif kind == "a11y_missing_img_alt":
            title = f"[Route {disp_route}] Visible image {sel[:64]} lacks alt attribute"
            expected = "Non-decorative visible <img> elements provide an informative alt attribute"
        else:
            title = f"[Route {disp_route}] Ungrouped controls or WCAG violation on {sel[:64]}"
            expected = "Related form/filter controls use semantic <fieldset>/<legend> or role='group'"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": canon_cat,
            "token": token,
            "selector": sel,
            "distinct_hint": sel,
            "title": title[:300],
            "severity": "minor",
            "defect_type": "无障碍(WCAG)缺陷",
            "expected": expected,
            "actual": (detail or title)[:1000],
        }

    if kind in ("broken_image", "hidden_card_image") or cat in ("broken_image", "broken_asset"):
        src_val = str(anom.get("src") or "").strip()
        sel = str(anom.get("selector") or "img").strip()
        token = (src_val or sel or sig or "img")[:160]
        src_name = Path(src_val.split("?", 1)[0]).name if src_val else ""
        label_part = src_name or sel[:48]
        title = f"[Route {disp_route}] Broken or unexpectedly hidden image ({label_part}) on {sel[:48]}"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "broken_image",
            "token": token,
            "selector": sel,
            "distinct_hint": src_name or sel,
            "title": title[:300],
            "severity": "minor",
            "defect_type": "UI/视觉资源异常",
            "expected": "Visible content and card images load cleanly with non-zero natural dimensions",
            "actual": (detail or f"Image failed to render on {disp_route}: {sel} src={src_val}")[:1000],
        }

    if kind == "empty_interactive_control" or cat in ("empty_interactive_control", "empty_control"):
        sel = str(anom.get("selector") or "button").strip()
        href_val = str(anom.get("href") or "").strip()
        token = (f"{sel}:{href_val}".strip(":") or sig or "control")[:160]
        title = f"[Route {disp_route}] Empty interactive control ({sel[:64]}) lacks visible text and label"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "empty_interactive_control",
            "token": token,
            "selector": sel,
            "distinct_hint": sel,
            "title": title[:300],
            "severity": "major",
            "defect_type": "UI/交互控件缺陷",
            "expected": "Interactive buttons and links render visible label text or accessible aria-label/title",
            "actual": (detail or title)[:1000],
        }

    if kind in ("dirty_placeholder", "dirty_placeholder_text", "dirty_select_option") or cat in (
        "dirty_placeholder_text",
        "dirty_placeholder",
        "runtime_placeholder",
    ):
        sel = str(anom.get("selector") or "element").strip()
        leak_txt = str(anom.get("snippet") or anom.get("option_text") or anom.get("pattern") or "").strip()
        token = (f"{sel}:{leak_txt[:80]}".strip(":") or sig or "placeholder")[:160]
        preview = (leak_txt[:48] or "runtime placeholder").replace("\n", " ")
        title = f"[Route {disp_route}] Leaked runtime placeholder '{preview}' in {sel[:48]}"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "dirty_placeholder_text",
            "token": token,
            "selector": sel,
            "distinct_hint": leak_txt[:48] or sel,
            "title": title[:300],
            "severity": "major",
            "defect_type": "功能/占位符泄漏",
            "expected": "UI renders valid domain data without leaked undefined/NaN/Error/Missing value/i18n keys",
            "actual": (detail or title)[:1000],
        }

    if kind in ("responsive_collision", "responsive_element_overlap") or (
        cat in ("responsive_collision", "responsive")
        and ("overlap" in kind or "collision" in kind or anom.get("overlap_pct") is not None)
    ):
        raw_pct = anom.get("overlap_pct")
        if raw_pct is None and detail:
            m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", detail)
            if m_pct:
                raw_pct = m_pct.group(1)
        try:
            pct_val = float(raw_pct) if raw_pct is not None else 0.0
        except (TypeError, ValueError):
            pct_val = 0.0
        if pct_val < 50.0:
            return None
        pair_desc = (
            f"{anom.get('element_a') or ''} vs {anom.get('element_b') or ''}".strip(" vs")
            or str(anom.get("selector") or sig or "controls")
        )
        token = (sig or pair_desc)[:160]
        title = f"[Route {disp_route}] Severe mobile responsive collision ({round(pct_val)}% overlap) on {pair_desc[:64]}"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "responsive_collision",
            "token": token,
            "selector": str(anom.get("selector") or pair_desc)[:80],
            "distinct_hint": pair_desc[:48],
            "title": title[:300],
            "severity": "minor",
            "defect_type": "响应式布局缺陷",
            "expected": "Interactive controls and labels do not collide (>=50% overlap) at 390x844 mobile viewport",
            "actual": (detail or title)[:1000],
        }

    return None


def _auto_persist_hard_sentinel_defects(
    *,
    browser_session: Any,
    task_id: str,
    session_id: str,
    project_id: str,
    version_id: str,
    req_id: str | None,
    alias: str,
    auto_confirm: bool,
    shot_dir: Path,
    start_path: str,
    include_a11y_audit: bool,
    defect_ids: list[str],
    max_per_session: int = 12,
) -> list[str]:
    """探索结束兜底持久化：将 passive_observer / step_logs 中已检出但因步数耗尽未上报的高确信度 DOM 硬缺陷落库。"""
    if browser_session is None:
        return []

    sig_to_step_meta: dict[str, tuple[int, str, str]] = {}
    step_anomalies: list[dict[str, Any]] = []
    for st in getattr(browser_session, "steps", None) or []:
        st_no = int(getattr(st, "step", 0) or 0)
        st_shot = str(getattr(st, "screenshot", "") or "")
        st_url = str(getattr(st, "url", "") or start_path or "/")
        for ua in getattr(st, "ui_anomalies", None) or []:
            if not isinstance(ua, dict):
                continue
            ua_sig = str(ua.get("signature") or "").strip()
            if ua_sig and ua_sig not in sig_to_step_meta:
                sig_to_step_meta[ua_sig] = (st_no, st_shot, st_url)
            step_anomalies.append({**ua, "_step": st_no, "_screenshot": st_shot, "_step_url": st_url})

    collected_raw: list[dict[str, Any]] = []
    observers: list[Any] = []
    primary_obs = getattr(browser_session, "_passive_observer", None) or getattr(
        browser_session, "passive_observer", None
    )
    if primary_obs is not None:
        observers.append(primary_obs)
    for tab_item in getattr(browser_session, "_tabs", None) or []:
        if isinstance(tab_item, dict):
            t_obs = tab_item.get("observer") or tab_item.get("passive_observer")
            if t_obs is not None and t_obs not in observers:
                observers.append(t_obs)
    for obs in observers:
        for item in list(getattr(obs, "anomaly_history", None) or []) + list(
            getattr(obs, "dom_anomalies", None) or []
        ):
            if isinstance(item, dict):
                collected_raw.append(item)
    collected_raw.extend(step_anomalies)

    if not collected_raw:
        return []

    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen_triples: set[tuple[str, str, str]] = set()
    for raw_anom in collected_raw:
        classified = _classify_hard_sentinel_for_persistence(
            raw_anom,
            include_a11y_audit=include_a11y_audit,
        )
        if classified is None:
            continue
        triple = (classified["route_key"], classified["category"], classified["token"].lower())
        if triple in seen_triples:
            continue
        seen_triples.add(triple)
        candidates.append((raw_anom, classified))

    if not candidates:
        return []

    created_ids: list[str] = []
    created_events: list[tuple[str, str, str]] = []
    has_http_log = (shot_dir / "http.jsonl").exists()

    with session_scope() as db:
        existing_rows = db.scalars(
            select(DefectRow).where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.status.notin_(("closed", "rejected_fp")),
            )
        ).all()

        existing_meta: list[tuple[set[str], str, str | None, str]] = []
        for row in existing_rows:
            ex_anchors, _ = _extract_defect_root_signature(
                row.title or "",
                row.defect_type or "",
                list(row.steps or []),
                row.actual or "",
                row.root_cause or "",
                list(row.evidence or []),
            )
            ex_routes = {a for a in _effective_endpoint_anchors(ex_anchors) if a.startswith("/")}
            if not ex_routes:
                ex_routes = {"/"}
            ex_sym = _classify_defect_symptom_class(row.title or "", row.defect_type or "", row.actual or "")
            ex_a11y = (
                _classify_a11y_subtype(row.title or "", row.defect_type or "", row.actual or "")
                if ex_sym == "a11y_contrast_or_label"
                else None
            )
            ex_blob = f"{row.title or ''} {row.actual or ''} {' '.join(str(e) for e in (row.evidence or []))}".lower()
            existing_meta.append((ex_routes, ex_sym, ex_a11y, ex_blob))

        for raw_anom, info in candidates:
            if len(created_ids) >= max_per_session:
                break
            r_key = info["route_key"]
            c_cat = info["category"]
            in_sym = _classify_defect_symptom_class(info["title"], info["defect_type"], info["actual"])
            in_a11y = (
                _classify_a11y_subtype(info["title"], info["defect_type"], info["actual"])
                if in_sym == "a11y_contrast_or_label"
                else None
            )
            hint_low = str(info.get("distinct_hint") or "").strip().lower()

            already_covered = False
            for ex_routes, ex_sym, ex_a11y, ex_blob in existing_meta:
                if r_key not in ex_routes:
                    continue
                if hint_low and len(hint_low) >= 4 and hint_low in ex_blob:
                    already_covered = True
                    break
                if c_cat == "broken_image" and ex_sym == "broken_image":
                    already_covered = True
                    break
                if c_cat == "responsive_collision" and ex_sym == "responsive_layout":
                    already_covered = True
                    break
                if (
                    c_cat.startswith("a11y")
                    and ex_sym == "a11y_contrast_or_label"
                    and (not in_a11y or not ex_a11y or in_a11y == ex_a11y)
                ):
                    already_covered = True
                    break
                if c_cat == "empty_interactive_control" and (
                    ex_sym == "typo_or_copy"
                    or any(k in ex_blob for k in ("empty", "空按钮", "无文本", "空链接"))
                ):
                    already_covered = True
                    break
                if c_cat == "dirty_placeholder_text" and any(
                    k in ex_blob
                    for k in ("missing value", "undefined", "nan", "[object object]", "not found", "placeholder", "占位符", "i18n")
                ):
                    already_covered = True
                    break

            if already_covered:
                continue

            raw_sig = str(raw_anom.get("signature") or "").strip()
            st_no, st_shot, st_url = sig_to_step_meta.get(
                raw_sig,
                (
                    int(raw_anom.get("_step") or len(getattr(browser_session, "steps", []) or []) or 1),
                    str(raw_anom.get("_screenshot") or ""),
                    str(raw_anom.get("_step_url") or raw_anom.get("url") or raw_anom.get("route") or start_path or "/"),
                ),
            )
            ev_list: list[str] = []
            if st_shot:
                ev_list.append(f"exploration:{session_id}/{st_shot}")
            elif getattr(browser_session, "steps", None) and getattr(browser_session.steps[-1], "screenshot", ""):
                ev_list.append(f"exploration:{session_id}/{browser_session.steps[-1].screenshot}")
            if has_http_log:
                ev_list.append(f"exploration:{session_id}/http.jsonl")
            clean_ua = {k: v for k, v in raw_anom.items() if not str(k).startswith("_")}
            ev_list.append(f"ui_anomaly: {json.dumps(clean_ua, ensure_ascii=False)[:240]}")

            steps_list = [f"访问路由 {info['display_route']}（探索步骤 {max(1, st_no)}，URL: {st_url}）并检查 DOM/布局渲染状态"]
            anchor_ev = [*ev_list, st_url]
            anchors, bucket = _extract_defect_root_signature(
                info["title"],
                info["defect_type"],
                steps_list,
                info["actual"],
                "",
                anchor_ev,
            )
            norm_title = re.sub(r"\s+", " ", info["title"].lower())
            dup = _find_cross_stage_duplicate_defect(
                db,
                project_id,
                version_id,
                anchors,
                bucket,
                norm_title,
                incoming_source_kind="exploration",
                incoming_defect_type=info["defect_type"],
                incoming_actual=info["actual"],
            )
            if dup is not None:
                continue

            dcode = _next_code(db, DefectRow, project_id, "DEF")
            d = DefectRow(
                code=dcode,
                project_id=project_id,
                version_id=version_id,
                requirement_id=req_id,
                title=info["title"],
                severity=info["severity"],
                defect_type=info["defect_type"],
                status="open" if auto_confirm else "pending_confirm",
                steps=steps_list,
                expected=info["expected"],
                actual=info["actual"],
                root_cause=f"PassivePageObserver DOM/Layout Sentinel 自动检出高确信度异常 ({c_cat})",
                evidence=ev_list,
                repro_count=1,
                repro_total=1,
                source_kind="exploration",
                created_by={
                    "task_id": task_id,
                    "workflow": "exploration",
                    "model": alias,
                    "session_id": session_id,
                    "auto_sentinel_fallback": True,
                },
            )
            db.add(d)
            db.flush()
            created_ids.append(d.id)
            if d.id not in defect_ids:
                defect_ids.append(d.id)
            created_events.append((dcode, info["severity"], info["title"]))
            existing_meta.append(
                (
                    {r_key},
                    in_sym,
                    in_a11y,
                    f"{info['title']} {info['actual']} {' '.join(ev_list)}".lower(),
                )
            )

        if created_ids:
            es_row = db.get(ExplorationSessionRow, session_id)
            if es_row:
                es_row.defect_ids = list(defect_ids)

    for dcode, sev, dtitle in created_events:
        emit_task_event(
            task_id,
            "finding",
            f"哨兵兜底自动落库未上报硬缺陷 {dcode} [{sev}]: {dtitle}",
            {"defect_code": dcode, "auto_sentinel_fallback": True},
        )
    return created_ids


async def run_exploration(
    task_id: str,
    session_id: str,
    model: str | None,
    *,
    include_a11y_audit: bool | None = None,
    options: dict[str, Any] | None = None,
) -> None:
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
            task_row = db.get(AgentTaskRow, task_id)
            task_payload = dict(task_row.payload or {}) if task_row and isinstance(task_row.payload, dict) else {}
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

        if include_a11y_audit is not None:
            effective_include_a11y = bool(include_a11y_audit)
        elif isinstance(options, dict) and ("include_a11y_audit" in options or "include_a11y" in options):
            effective_include_a11y = bool(options.get("include_a11y_audit") or options.get("include_a11y"))
        else:
            effective_include_a11y = bool(
                task_payload.get("include_a11y_audit") or task_payload.get("include_a11y", False)
            )

        shot_dir = storage_root() / project_id / version_id / "explorations" / session_id
        session_kwargs: dict[str, Any] = {
            "max_steps": max_steps,
            "allow_destructive": allow_destructive,
        }
        with contextlib.suppress(TypeError, ValueError):
            sig_params = inspect.signature(BrowserExplorerSession).parameters
            if "persona" in sig_params:
                session_kwargs["persona"] = persona
            if "include_a11y" in sig_params:
                session_kwargs["include_a11y"] = effective_include_a11y
        browser_session = BrowserExplorerSession(
            cfg, surface_code, shot_dir, **session_kwargs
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
        rule_code_to_id = _build_rule_code_map(list(rules))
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
                snap_dict = snap if isinstance(snap, dict) else {}
                errs = (
                    len(snap_dict.get("console_errors") or [])
                    + len(snap_dict.get("failed_requests") or [])
                    + len(snap_dict.get("business_errors") or [])
                    + len(snap_dict.get("ui_anomalies") or [])
                )
                step_val = snap_dict.get("step", len(browser_session.steps))
                url_val = snap_dict.get("url", "")
                emit_task_event(
                    task_id,
                    "step",
                    f"第 {step_val}/{max_steps} 步 {label} -> {url_val}" + (f" [捕获 {errs} 个异常]" if errs else ""),
                    {"step": step_val, "url": url_val, "screenshot": snap_dict.get("screenshot")},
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
            "browser_open_second_tab",
            "在当前会话中打开副标签页（可用于双标签页陈旧状态并发测试：Tab 0 保留未保存表单/弹窗打开，在副标签页以同一账号或指定对端 actor 修改/删除/锁定/关闭底层数据，再切回 Tab 0 提交验证）。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "新标签页导航路径或同源 URL（默认空）"},
                    "actor": {"type": "string", "description": "可选：副标签页登录账号别名（留空或同当前账号则共享当前会话 Cookie）"},
                },
            },
        )
        async def t_open_second_tab(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            tab_path = str(args.get("path") or "")
            tab_actor = str(args.get("actor") or "")
            if hasattr(browser_session, "open_second_tab"):
                return await _call_browser(
                    lambda: browser_session.open_second_tab(path=tab_path, actor=tab_actor),
                    f"打开副标签页 ({tab_actor or '当前账号'}:{tab_path or '/'})",
                )
            return _text("当前浏览器会话不支持打开副标签页 (open_second_tab)", is_error=True)

        @tool(
            "browser_switch_tab",
            "切换到指定索引的标签页（tab_index=0 为主标签页；切换时自动保持原标签页未保存表单/弹窗的陈旧 DOM 状态不刷新）。",
            {
                "type": "object",
                "properties": {
                    "tab_index": {"type": "integer", "description": "目标标签页索引（默认 0 切回主标签页）"},
                },
            },
        )
        async def t_switch_tab(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            raw_idx = args.get("tab_index", 0)
            tab_idx = int(0 if raw_idx is None else raw_idx)
            if hasattr(browser_session, "switch_tab"):
                return await _call_browser(
                    lambda: browser_session.switch_tab(tab_index=tab_idx),
                    f"切换至标签页 #{tab_idx}",
                )
            return _text("当前浏览器会话不支持切换标签页 (switch_tab)", is_error=True)

        @tool(
            "browser_close_tab",
            "关闭非主标签页的副标签页并自动切回主标签页 Tab 0（tab_index 默认 -1 关闭最新副标签页）。",
            {
                "type": "object",
                "properties": {
                    "tab_index": {"type": "integer", "description": "要关闭的副标签页索引（默认 -1）"},
                },
            },
        )
        async def t_close_tab(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            raw_idx = args.get("tab_index", -1)
            tab_idx = int(-1 if raw_idx is None else raw_idx)
            if hasattr(browser_session, "close_tab"):
                return await _call_browser(
                    lambda: browser_session.close_tab(tab_index=tab_idx),
                    f"关闭副标签页 ({tab_idx})",
                )
            return _text("当前浏览器会话不支持关闭副标签页 (close_tab)", is_error=True)

        @tool(
            "browser_check_responsive_layout",
            "临时切换至移动端视口（默认 390x844）检测当前页面是否存在横向滚动溢出、同排控件碰撞重叠或文字溢出遮挡，并在检测后无条件恢复原桌面视口。",
            {
                "type": "object",
                "properties": {
                    "width": {"type": "integer", "description": "检测视口宽度（像素），默认 390"},
                    "height": {"type": "integer", "description": "检测视口高度（像素），默认 844"},
                },
            },
        )
        async def t_check_responsive_layout(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            w = max(240, min(2560, int(args.get("width") or 390)))
            h = max(320, min(2560, int(args.get("height") or 844)))
            if hasattr(browser_session, "check_responsive_layout"):
                return await _call_browser(
                    lambda: browser_session.check_responsive_layout(width=w, height=h),
                    f"响应式布局检测 ({w}x{h})",
                )
            return await _call_browser(
                lambda: browser_session.snapshot(action="snapshot"),
                f"响应式布局快照 ({w}x{h})",
            )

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
                    incoming_defect_type=finding_type,
                    incoming_actual=finding_actual,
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
            r_ids = _resolve_rule_ids_from_codes(args.get("rule_codes"), rule_code_to_id)
            try:
                _, norm_prop_exps = _repair_case_expectations_in_memory(args.get("expectations"))
            except Exception:  # noqa: BLE001
                norm_prop_exps = args.get("expectations") or []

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
                    expectations=norm_prop_exps,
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

        persona_hint = _get_persona_prompt_text(persona, default_key="security_auditor")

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
            all_uncovered_fe = list(ledger_rg.get("uncovered_frontend_routes") or [])
            clean_start_for_filter = start_path.strip().removeprefix("/#").removeprefix("#").rstrip("/")
            if clean_start_for_filter and clean_start_for_filter != "/":
                area_prefix = "/" + clean_start_for_filter.lstrip("/").split("/")[0].lower()
                scoped_fe = [
                    r for r in all_uncovered_fe
                    if str(r.get("path") or "").lower().removeprefix("/#").startswith(area_prefix)
                ]
                uncovered_fe = scoped_fe[:12]
            else:
                uncovered_fe = all_uncovered_fe[:15]
            if uncovered_fe:
                route_lines = [
                    f"- {'[高优/隐藏]' if r.get('high_priority') else '[未访问]'} `{r['path']}`（组件：{r.get('component') or r.get('file') or '-'}）"
                    for r in uncovered_fe
                ]
                route_guide_section = (
                    "\n## 源码前端路由地图制导清单（优先使用 `browser_goto` 巡检本域未访问/隐藏路由）\n"
                    "以下路由提取自项目前端源码且尚未充分巡检（`browser_goto` 会自动适配 `/#/` Hash 路由）；"
                    "请聚焦本次探索章程范围内的路由深入交互：1) 表单写入 → 保存 → 刷新逐字段回读验证；"
                    "2) 页面 `ui_anomalies`（破图、空按钮、`undefined` 占位符、排版重叠）与 XHR 敏感字段/5xx 报错；"
                    "3) 列表筛选/排序状态保持与无害边界输入（空值、0、负数、`[AQA-TEST]`）：\n"
                    + "\n".join(route_lines)
                    + "\n"
                )

        prompt = f"""# AI 深度灰盒自主探索任务
标题：{title}
探索章程：{charter}
{persona_hint}
最大步数预算：{max_steps} 步（当前已在第 1 步）
{route_guide_section}
## 探索执行纪律与上下文速览（`.aqa-context/`）
- **交互优先铁律**：严禁把轮数浪费在翻阅 `.aqa-context/repos/` 后端源码文件上（前期阶段已完成源码静态审计）；如需速览路由/规则/账号画像，仅花 1 轮查阅 `.aqa-context/code_map/frontend_routes.md` 或 `.aqa-context/db/<db>/account_data_map.md`，将 **75%+ 步数预算投入真实浏览器交互**（`browser_click` / `browser_fill` / `browser_select` / `browser_upload` / `browser_press`），且严禁退回首页 `/` 泛泛观光！
- 浏览器工具已全面升级：每次快照附带 `som_screenshot`（带 `[idx]` 编号框的视觉标注图 `step-NNN-som.jpg`）、`aria_snapshot`（无障碍语义树）与 `ui_anomalies` / `[DOM/A11y/Layout Sentinel]`（破图、空按钮、卡死 loading、脏占位符、无障碍缺失、React/Vue hydration 告警、网络请求失败）；支持 `browser_open_second_tab` / `browser_switch_tab` / `browser_close_tab`（双标签页陈旧 DOM 并发状态冲突攻击）、`browser_check_responsive_layout`（一键执行 `390x844` 移动端溢出与同排控件重叠检测并自动恢复视口）、`browser_click_xy`（Canvas/图标坐标点击兜底）、`browser_select`、`browser_hover`、`browser_handle_dialog`、`browser_upload`、`browser_network_log`（审查 HTTP 200 `business_errors` 与敏感字段越权泄露），以及 `mcp__aqa__scan_cross_actor_auth`（随时发起只读跨账号差分越权扫描，探索结束后平台也会自动复扫一次）；截图保存在 `{shot_dir}`，可随时调 `mcp__aqa__inspect_image` 结合原型图与 `som_screenshot` 视觉走查；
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
            system_append=_compose_workflow_system_append(
                "你是资深全栈灰盒探索式测试与用户体验/安全审计专家，遵循 exploration 技能，将 75%+ 步数投入真实浏览器交互，结合 [DOM/A11y/Layout Sentinel]、browser_check_responsive_layout 与 XHR 日志狩猎真实缺陷。",
                preferred_attr="EXPLORATION_SYSTEM",
            ),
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
                t_open_second_tab,
                t_switch_tab,
                t_close_tab,
                t_check_responsive_layout,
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

        # Tier-1 DOM 硬缺陷零漏报自动落库（防止 LLM 步数耗尽时遗失 step_logs / passive_observer 已确认的硬异常）
        sentinel_fallback_ids = _auto_persist_hard_sentinel_defects(
            browser_session=browser_session,
            task_id=task_id,
            session_id=session_id,
            project_id=project_id,
            version_id=version_id,
            req_id=req_id,
            alias=alias,
            auto_confirm=auto_confirm,
            shot_dir=shot_dir,
            start_path=start_path,
            include_a11y_audit=effective_include_a11y,
            defect_ids=defect_ids,
            max_per_session=12,
        )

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
                "sentinel_fallback_defects": len(sentinel_fallback_ids),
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


_PRIVILEGED_AREA_TOKEN_RE = re.compile(
    r"(?:^|[/._\-\s])("
    r"admin|administration|administrator|settings?|management|manage|manager|dashboards?|"
    r"reports?|reporting|analytics|accounting|organizations?|orgs?|configs?|configuration|"
    r"system|sys|audit|backoffice|console|staff|permissions?|roles?|rbac|billing|ops"
    r")(?:$|[/._\-\s])",
    re.IGNORECASE,
)
_PRIVILEGED_AREA_CN_KEYWORDS = (
    "后台",
    "管理",
    "设置",
    "配置",
    "报表",
    "统计",
    "看板",
    "仪表盘",
    "组织",
    "权限",
    "角色",
    "审计",
    "运维",
)
_NEGATED_ADMIN_RE = re.compile(
    r"(?:non[-_\s]?admin\w*|not\s+an?\s+admin\w*|without\s+admin\w*|unprivileged|非管理员|非超管|无管理权限|普通用户|普通成员)",
    re.IGNORECASE,
)
_EXCLUDED_UI_ROUTE_EXACT = {
    "",
    "*",
    "**",
    "/login",
    "/signin",
    "/sign-in",
    "/sign_in",
    "/logon",
    "/logout",
    "/signout",
    "/sign-out",
    "/sign_out",
    "/user/login",
    "/user/logout",
    "/users/login",
    "/users/logout",
    "/auth/login",
    "/auth/logout",
    "/account/login",
    "/account/logout",
    "/sso/login",
    "/sso/logout",
    "/callback",
    "/auth/callback",
    "/oauth/callback",
    "/oauth/authorize",
    "/401",
    "/403",
    "/404",
    "/500",
    "/error",
    "/not-found",
    "/health",
    "/healthz",
    "/ready",
    "/readyz",
    "/ping",
    "/metrics",
    "/favicon.ico",
    "/robots.txt",
}
_EXCLUDED_UI_ROUTE_PREFIXES = (
    "/api/",
    "/rest/",
    "/graphql",
    "/v1/",
    "/v2/",
    "/v3/",
    "/swagger",
    "/openapi",
    "/socket.io",
    "/static/",
    "/assets/",
    "/public/",
    "/dist/",
    "/build/",
    "/vendor/",
    "/node_modules/",
    "/fonts/",
    "/css/",
    "/js/",
    "/img/",
    "/images/",
    "/logs/",
    "/users/",
    "/home/",
    "/var/",
    "/tmp/",
    "/etc/",
    "/usr/",
    "/opt/",
)
_EXCLUDED_UI_ROUTE_EXTS = (
    *_DEFECT_STATIC_ASSET_EXTS,
    *_DEFECT_SOURCE_FILE_EXTS,
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".md",
    ".html",
    ".htm",
    ".scss",
    ".less",
    ".sql",
    ".sh",
)
_GENERIC_DOC_SECTION_TITLES = {
    "overview",
    "introduction",
    "summary",
    "architecture",
    "setup",
    "installation",
    "dependencies",
    "environment",
    "changelog",
    "license",
    "readme",
    "table of contents",
    "endpoints",
    "routes",
    "概览",
    "简介",
    "概述",
    "目录",
    "技术栈",
    "环境配置",
    "部署",
    "依赖",
    "代码库扫描",
}
_GENERIC_RULE_MODULES = {"", "未分类", "核心业务", "其他", "general", "default", "common"}


def _acc_field(acc: Any, key: str, default: Any = "") -> Any:
    if isinstance(acc, dict):
        return acc.get(key, default)
    return getattr(acc, key, default)


def _is_privileged_area(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if _PRIVILEGED_AREA_TOKEN_RE.search(s):
        return True
    low = s.lower()
    return any(kw in low for kw in _PRIVILEGED_AREA_CN_KEYWORDS)


def _account_privilege_rank(acc: Any) -> int:
    """账号权限等级打分：4=OWNER/SUPER/ROOT，3=ADMIN，2=MANAGER/STAFF，1=STANDARD_USER，0=GUEST/VIEWER。"""
    alias = str(_acc_field(acc, "alias", "") or "").strip().lower()
    role = str(_acc_field(acc, "role", "") or "").strip().lower()
    desc_raw = str(_acc_field(acc, "description", "") or "").strip().lower()
    desc = _NEGATED_ADMIN_RE.sub(" ", desc_raw)
    attrs = _acc_field(acc, "attributes", None) or {}
    attr_blob = json.dumps(attrs, ensure_ascii=False).lower() if isinstance(attrs, dict) and attrs else ""
    attr_clean = _NEGATED_ADMIN_RE.sub(" ", attr_blob)

    primary_blob = f"{role} {alias}"
    full_blob = f"{role} {alias} {desc} {attr_clean}"

    owner_tokens = ("owner", "superadmin", "super_admin", "super-admin", "sysadmin", "root", "超管", "超级管理员", "拥有者")
    admin_tokens = ("admin", "administrator", "管理员")
    manager_tokens = ("manager", "maintainer", "leader", "lead", "supervisor", "auditor", "moderator", "operator", "主管", "经理", "运维", "负责人")
    guest_tokens = ("guest", "viewer", "readonly", "read_only", "read-only", "anonymous", "anon", "访客", "只读")

    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", primary_blob) if t.isascii() else (t in primary_blob) for t in owner_tokens):
        return 4
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", primary_blob) if t.isascii() else (t in primary_blob) for t in admin_tokens):
        return 3
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in owner_tokens):
        return 4
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in admin_tokens):
        return 3
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in guest_tokens):
        return 0
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in manager_tokens):
        return 2
    return 1


def _pick_autopilot_actor(
    accounts: list[Any],
    persona: str,
    *,
    area_hint: str = "",
    healthy_actors: set[str] | None = None,
) -> str:
    """按功能域权限需求与探索人设智能匹配测试账号：管理/设置/报表/组织域优先绑定 ADMIN/OWNER，越权/客户流优先绑定标准用户。"""
    if not accounts:
        return ""
    pool = [
        a for a in accounts
        if str(_acc_field(a, "alias", "") or "").strip() in healthy_actors
    ] if healthy_actors else []
    if not pool:
        pool = [a for a in accounts if str(_acc_field(a, "alias", "") or "").strip()]
    if not pool:
        return ""

    ranks = [_account_privilege_rank(a) for a in pool]

    if _is_privileged_area(area_hint):
        best_idx = max(range(len(pool)), key=lambda i: (ranks[i], -i))
        return str(_acc_field(pool[best_idx], "alias", ""))

    if persona in ("flow_walker", "boundary_breaker", "security_auditor"):
        for target_rank in (1, 2, 0):
            for i, acc in enumerate(pool):
                if ranks[i] == target_rank:
                    return str(_acc_field(acc, "alias", ""))
        return str(_acc_field(pool[0], "alias", ""))

    best_idx = max(range(len(pool)), key=lambda i: (ranks[i], -i))
    return str(_acc_field(pool[best_idx], "alias", ""))


_RE_ROUTE_ULID_SEG = re.compile(r"^(?=.*[0-9])[0-9a-hjkmnp-tv-z]{26}$", re.IGNORECASE)
_CHECKOUT_CART_AREA_RE = re.compile(
    r"(?:checkout|cart|basket|payment|billing|order[-_]?confirm|结算|购物车|收银|下单)",
    re.IGNORECASE,
)


def _is_route_template_param_seg(seg: str) -> bool:
    """判断路由段是否为尚未实例化的动态模板占位符（如 :id、{owner}、<int:id>、[slug]、*）。"""
    s = (seg or "").strip()
    if not s:
        return False
    return bool(
        s.startswith((":", "{", "<", "[", "*"))
        or s.endswith(("}", ">", "]"))
    )


def _is_route_param_seg(seg: str) -> bool:
    s = (seg or "").strip()
    if not s:
        return True
    return bool(
        _is_route_template_param_seg(s)
        or _RE_DEFECT_PARAM_SEG.match(s)
        or _RE_DEFECT_UUID_SEG.match(s)
        or _RE_DEFECT_HEX24_SEG.match(s)
        or _RE_ROUTE_ULID_SEG.match(s)
    )


def _clean_ui_route_candidate(raw: str, *, strict_lowercase: bool = False) -> tuple[str, bool] | None:
    """清洗并校验候选前端页面路由，返回 (标准化无#斜杠路径, 原始是否带/#/)；保留根路径 /，剔除登录/登出/静态资源/纯API/散文噪声。"""
    raw_str = str(raw or "").strip()
    if not raw_str or re.search(r"[\)\]\}]\s*/", raw_str):
        return None
    s = raw_str.strip("\"'`()[]<>，。；：")
    if not s or s.startswith("(component:"):
        return None
    had_hash = False
    if s.startswith(("http://", "https://")):
        parsed = urlsplit(s)
        if parsed.fragment and (parsed.fragment.startswith("/") or parsed.fragment.startswith("!/")):
            frag = parsed.fragment.lstrip("!").split("?", 1)[0]
            s = "/#" + (frag if frag.startswith("/") else "/" + frag)
            had_hash = True
        else:
            s = parsed.path or "/"
    s = s.split("?", 1)[0].strip()
    if s in ("/#", "/#/", "#", "#/"):
        return "/", True
    if s.startswith("/#/"):
        had_hash = True
        s = "/" + s[3:]
    elif s.startswith("#/"):
        had_hash = True
        s = "/" + s[2:]
    elif "/#/" in s:
        had_hash = True
        s = "/" + s.split("/#/", 1)[1]
    if not s.startswith("/"):
        return None
    s = re.sub(r"/+", "/", s)
    if s != "/":
        s = s.rstrip("/") or "/"
    if s == "/":
        return "/", had_hash
    low = s.lower()
    if low in _EXCLUDED_UI_ROUTE_EXACT:
        return None
    if any(low == pref.rstrip("/") or low.startswith(pref) for pref in _EXCLUDED_UI_ROUTE_PREFIXES):
        return None
    if any(low.endswith(ext) for ext in _EXCLUDED_UI_ROUTE_EXTS):
        return None
    last_seg = low.rsplit("/", 1)[-1]
    if last_seg in ("login", "signin", "sign-in", "logout", "signout", "sign-out"):
        return None
    segs = [seg for seg in s.strip("/").split("/") if seg]
    for seg in segs:
        if _is_route_template_param_seg(seg):
            continue
        if seg == "-" and len(segs) >= 2:
            continue
        if strict_lowercase:
            if not re.match(r"^[a-z0-9][a-z0-9._~-]*$", seg):
                return None
        elif not re.match(r"^[A-Za-z0-9][A-Za-z0-9._~-]*$", seg):
            return None
    if len(segs) == 1 and re.match(r"^[A-Z][a-z]+$", segs[0]):
        return None
    non_param_segs = [seg for seg in segs if seg != "-" and not _is_route_param_seg(seg)]
    if not non_param_segs:
        return None
    return s, had_hash


def _detect_uses_hash_routing(
    cfg_exp: ProjectConfig | None,
    accounts: list[Any] | None,
    code_map: Any,
    knowledge_docs: list[Any] | None,
    options: dict[str, Any] | None,
) -> bool:
    opts = options or {}
    if isinstance(opts.get("use_hash_routing"), bool):
        return bool(opts["use_hash_routing"])
    if isinstance(opts.get("login_url"), str) and ("/#/" in opts["login_url"] or "#/" in opts["login_url"]):
        return True

    def _dict_has_hash_url(obj: Any) -> bool:
        if isinstance(obj, str):
            return "/#/" in obj or obj.strip().startswith("#/")
        if isinstance(obj, dict):
            return any(_dict_has_hash_url(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_dict_has_hash_url(v) for v in obj)
        return False

    if cfg_exp is not None:
        for u in (cfg_exp.environment.base_urls or {}).values():
            if "/#/" in str(u) or str(u).rstrip().endswith("/#"):
                return True
        if _dict_has_hash_url(cfg_exp.auth.options):
            return True
        for st in cfg_exp.auth.ui_login_steps or []:
            if "/#/" in str(st.target or "") or str(st.target or "").strip().startswith("#/"):
                return True
        for acc in cfg_exp.accounts or []:
            if _dict_has_hash_url(acc.auth_override):
                return True

    for acc in accounts or []:
        if _dict_has_hash_url(_acc_field(acc, "auth_override", None)):
            return True

    fe_routes: list[Any] = []
    if isinstance(code_map, dict):
        if code_map.get("use_hash") is True:
            return True
        fe_routes = list(code_map.get("frontend_routes") or code_map.get("routes") or [])
    elif isinstance(code_map, list):
        fe_routes = list(code_map)

    for r in fe_routes:
        rp = str(r.get("path") if isinstance(r, dict) else r or "").strip()
        if "/#/" in rp or rp.startswith("#/"):
            return True

    hash_route_hits = 0
    for doc in knowledge_docs or []:
        md = str(_acc_field(doc, "content_md", "") or _acc_field(doc, "content", "") or "")
        if re.search(r"(?:https?://[^\s)\"']+)?/#/[a-zA-Z0-9_\-]{2,}", md):
            hash_route_hits += 1
            if hash_route_hits >= 1:
                return True
    return False


def _format_exploration_start_path(clean_route: str, *, uses_hash: bool) -> str:
    """将标准化具体路由转换为可直接导航的 start_path（保留已实例化种子 ID，剥离未解析动态模板段，自动适配 /#/ Hash 路由）。"""
    raw = str(clean_route or "/").strip()
    if raw.startswith("/#/"):
        raw = "/" + raw[3:]
    elif raw.startswith("#/"):
        raw = "/" + raw[2:]
    segs = [seg for seg in raw.strip("/").split("/") if seg]
    concrete_segs: list[str] = []
    for seg in segs:
        if _is_route_template_param_seg(seg):
            break
        concrete_segs.append(seg)
    if not concrete_segs:
        return "/#/" if uses_hash else "/"
    concrete_path = "/" + "/".join(concrete_segs)
    return f"/#{concrete_path}" if uses_hash else concrete_path


def _area_key_for_ui_route(
    clean_route: str,
    *,
    split_containers: set[str] | None = None,
    split_entity_prefixes: set[str] | None = None,
) -> str:
    raw_segs = [seg for seg in clean_route.strip("/").split("/") if seg]
    if not raw_segs:
        return "root"
    # Smart Entity Sub-Tab Splitting: when >=3 UI routes share a 2-segment entity prefix /{seg0}/{seg1}/{seg2...}
    # (e.g. /{owner}/{repo}/{issues,pulls,wiki,releases,milestones,labels,settings,commits}), shard by 3rd-segment tab!
    if split_entity_prefixes and len(raw_segs) >= 2:
        prefix2 = f"{raw_segs[0].lower()}/{raw_segs[1].lower()}"
        if prefix2 in split_entity_prefixes:
            if len(raw_segs) >= 3 and not _is_route_param_seg(raw_segs[2]):
                return f"{prefix2}/{raw_segs[2].lower()}"
            return prefix2

    segs = [seg for seg in raw_segs if not _is_route_param_seg(seg)]
    if not segs:
        return "root"
    if len(segs) >= 2 and segs[0].lower() in ("-", "app", "web", "h5", "portal", "pages", "views", "front", "client", "ui"):
        segs = segs[1:]
    first = segs[0].lower()
    if len(segs) >= 2:
        second = segs[1].lower()
        if first in ("user", "users", "account", "my", "member") and second in (
            "settings",
            "security",
            "profile",
            "notifications",
            "keys",
            "tokens",
            "billing",
            "addresses",
            "orders",
            "wallet",
            "applications",
        ):
            return f"{first}/{second}"
        if split_containers and first in split_containers:
            return f"{first}/{second}"
    return first


def _humanize_area_name(area_key: str, labels: list[str]) -> str:
    for lbl in labels:
        cleaned = str(lbl or "").strip()
        if cleaned and len(cleaned) <= 48 and not cleaned.startswith("/"):
            return cleaned
    if area_key == "root":
        return "首页 (Home)"
    pretty = area_key.replace("/", " · ").replace("-", " ").replace("_", " ").strip()
    return pretty.title() if pretty.isascii() else (pretty or "核心功能域")


def _is_web_surface_reachable(base_url: str, *, timeout_s: float = 0.75) -> bool:
    u = str(base_url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    parsed = urlsplit(u)
    host = (parsed.hostname or "").strip()
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _try_crawl_live_ui_routes(
    cfg_exp: ProjectConfig | None,
    surface_code: str,
    actor: str | None = None,
) -> list[dict[str, Any]]:
    """在被测 Web 入口可达时调用 aqa.exploration.discover_live_ui_routes 抓取真实种子路由与实体子标签。"""
    if cfg_exp is None or not surface_code:
        return []
    try:
        from aqa.exploration import discover_live_ui_routes  # type: ignore[attr-defined]
    except ImportError:
        return []
    base_url = str((cfg_exp.environment.base_urls or {}).get(surface_code) or "").strip()
    is_patched = (
        getattr(discover_live_ui_routes, "__module__", "") != "aqa.exploration"
        or hasattr(discover_live_ui_routes, "assert_called")
    )
    if not is_patched and (os.environ.get("PYTEST_CURRENT_TEST") or not _is_web_surface_reachable(base_url)):
        return []
    try:
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False
        if in_running_loop:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="aqa-live-crawl") as ex:
                raw_res = ex.submit(discover_live_ui_routes, cfg_exp, surface_code, actor=actor).result(timeout=25)
        else:
            raw_res = discover_live_ui_routes(cfg_exp, surface_code, actor=actor)
        return [item for item in (raw_res or []) if isinstance(item, dict)]
    except Exception:  # noqa: BLE001
        return []


def _resolve_frontend_template_route(
    cpath: str,
    *,
    live_concrete_paths: list[str],
) -> str | None:
    """将前端路由定义中的 :id / {id} 替换为实测爬虫发现的种子 ID 或 '1'；无法解析的非 ID 参数路径直接丢弃防 404。"""
    if cpath == "/":
        return "/"
    segs = [seg for seg in cpath.strip("/").split("/") if seg]
    if not segs:
        return "/"
    if not any(_is_route_template_param_seg(seg) for seg in segs):
        return cpath

    live_seg_lists = [
        [seg for seg in lp.strip("/").split("/") if seg]
        for lp in live_concrete_paths
        if lp != "/" and not any(_is_route_template_param_seg(s) for s in lp.strip("/").split("/") if s)
    ]

    # 1. 同长度或更长实测种子路由精确结构匹配（例如 /product/:id -> /product/01H9XYZ）
    for lp_segs in live_seg_lists:
        if len(lp_segs) < len(segs):
            continue
        if all(
            _is_route_template_param_seg(segs[idx]) or lp_segs[idx].lower() == segs[idx].lower()
            for idx in range(len(segs))
        ):
            return "/" + "/".join(lp_segs[: len(segs)])

    # 2. 实测实体前缀继承（例如 live 抓取到 /alice/webapp，将 /:owner/:repo/settings 解析为 /alice/webapp/settings）
    resolved = list(segs)
    for lp_segs in live_seg_lists:
        if 2 <= len(lp_segs) < len(resolved) and all(
            _is_route_template_param_seg(resolved[idx]) or lp_segs[idx].lower() == resolved[idx].lower()
            for idx in range(len(lp_segs))
        ):
            resolved[: len(lp_segs)] = lp_segs
            break

    # 3. 剩余 :id / {id} / *Id 数值型标识占位符回退替换为 '1'，其余未知字符串占位符（如 :owner / :slug）丢弃
    for idx, seg in enumerate(resolved):
        if not _is_route_template_param_seg(seg):
            continue
        pname = re.sub(r"^[:{<\[]+|[}>\]]+$", "", seg).split(":", 1)[-1].strip().lower()
        if pname == "id" or pname.endswith(("id", "_id", "num", "no")):
            resolved[idx] = "1"
        else:
            return None
    return "/" + "/".join(resolved)


def _discover_functional_areas(
    *,
    code_map: Any,
    knowledge_docs: list[Any] | None,
    rules: list[Any] | None,
    uses_hash: bool,
    live_routes: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """从实测种子爬虫路由、前端路由定义 (frontend_routes) 与知识库显式 UI 入口提取功能域分片：
    - 始终保留首页 `/`（或 `/#/`）作为独立一级功能域；
    - 当 >=3 个路由共享二段实体前缀 `/{seg0}/{seg1}/{seg2...}` 时按第 3 段子标签切分；
    - 严禁从 BusinessRule 散文或后端 trace.api_endpoints 提取 Web UI 路径（杜绝 `(423)/Tag`、`(4)/Empty` 与 `/api` 404 污染）。
    """
    parsed_routes: list[dict[str, Any]] = []
    seen_clean_paths: set[str] = set()
    live_concrete_paths: list[str] = []

    # (i) Live crawled UI routes (highest fidelity concrete seeded paths)
    for lr in live_routes or []:
        raw_lp = str(lr.get("path") if isinstance(lr, dict) else lr or "").strip()
        if not raw_lp:
            continue
        cleaned_lr = _clean_ui_route_candidate(raw_lp)
        if cleaned_lr is None:
            continue
        cpath, _ = cleaned_lr
        if cpath not in live_concrete_paths:
            live_concrete_paths.append(cpath)
        if cpath in seen_clean_paths:
            continue
        seen_clean_paths.add(cpath)
        lbl = str(lr.get("label") or "").strip() if isinstance(lr, dict) else ""
        parent_ent = str(lr.get("parent_entity") or "").strip() if isinstance(lr, dict) else ""
        scope_bits = [f"实体种子 {parent_ent}"] if parent_ent else []
        parsed_routes.append(
            {
                "clean_path": cpath,
                "label": lbl if len(lbl) <= 48 else "",
                "scope_bits": scope_bits,
                "source": "live_crawl",
            }
        )

    # (ii) code_map frontend_routes ONLY (never backend_apis!)
    fe_routes_raw: list[dict[str, Any]] = []
    if isinstance(code_map, dict):
        for item in code_map.get("frontend_routes") or code_map.get("routes") or []:
            if isinstance(item, dict):
                fe_routes_raw.append(item)
            elif isinstance(item, str):
                fe_routes_raw.append({"path": item})
    elif isinstance(code_map, list):
        for item in code_map:
            if isinstance(item, dict):
                fe_routes_raw.append(item)
            elif isinstance(item, str):
                fe_routes_raw.append({"path": item})

    # Reconcile lazy-loaded feature-module child routes against parent directory mount points (e.g. Angular loadChildren)
    lazy_mounts: list[tuple[str, str]] = []
    all_fe_files = [str(r.get("file") or "").replace("\\", "/").strip() for r in fe_routes_raw if r.get("file")]
    bare_mount_indices_to_skip: set[int] = set()
    for idx_r, r in enumerate(fe_routes_raw):
        r_file = str(r.get("file") or "").replace("\\", "/").strip()
        r_comp = str(r.get("component") or "").strip()
        r_path_clean = _clean_ui_route_candidate(str(r.get("path") or ""))
        if not r_file or r_path_clean is None or r_path_clean[0] == "/":
            continue
        if not r_comp or r_comp.startswith(("./", "../")):
            mount_path = r_path_clean[0]
            mount_tail = mount_path.strip("/").split("/")[-1]
            parent_dir = str(Path(r_file).parent).replace("\\", "/").rstrip("/")
            sub_dir_prefix = f"{parent_dir}/{mount_tail}/" if parent_dir and parent_dir != "." else f"{mount_tail}/"
            if any(ff != r_file and ff.startswith(sub_dir_prefix) for ff in all_fe_files):
                lazy_mounts.append((sub_dir_prefix, mount_path))
                if not r_comp:
                    bare_mount_indices_to_skip.add(idx_r)
    lazy_mounts.sort(key=lambda pair: len(pair[0]), reverse=True)

    for idx_r, r in enumerate(fe_routes_raw):
        if idx_r in bare_mount_indices_to_skip:
            continue
        raw_fe_path = r.get("path")
        if raw_fe_path == "" and str(r.get("component") or "").strip():
            raw_fe_path = "/"
        r_file = str(r.get("file") or "").replace("\\", "/").strip()
        if r_file and lazy_mounts and isinstance(raw_fe_path, str):
            for sub_dir_prefix, mount_path in lazy_mounts:
                if r_file.startswith(sub_dir_prefix):
                    child_p = raw_fe_path.strip()
                    if child_p in ("", "/"):
                        raw_fe_path = mount_path
                    elif not (child_p == mount_path or child_p.startswith(mount_path + "/")):
                        raw_fe_path = f"{mount_path}/{child_p.lstrip('/')}"
                    break
        cleaned = _clean_ui_route_candidate(str(raw_fe_path or ""))
        if cleaned is None:
            continue
        resolved_cpath = _resolve_frontend_template_route(
            cleaned[0],
            live_concrete_paths=live_concrete_paths,
        )
        if resolved_cpath is None or resolved_cpath in seen_clean_paths:
            continue
        seen_clean_paths.add(resolved_cpath)
        lbl = str(r.get("title") or r.get("label") or r.get("name") or "").strip()
        comp = str(r.get("component") or "").strip()
        scope_bits = []
        if comp:
            scope_bits.append(f"组件 {Path(comp).name}")
        perms = [str(p) for p in (r.get("meta_permissions") or []) + (r.get("button_permissions") or []) if p]
        if perms:
            scope_bits.append("权限 " + ",".join(perms[:3]))
        apis = [str(a) for a in (r.get("api_calls") or []) if a]
        if apis:
            scope_bits.append("关联接口 " + ",".join(apis[:3]))
        parsed_routes.append(
            {
                "clean_path": resolved_cpath,
                "label": lbl,
                "scope_bits": scope_bits,
                "source": "code_map",
            }
        )

    # (iii) KnowledgeDocRow explicit code-fenced / bullet entryPoints / hash URLs (strict lowercase/kebab/hash, no HTTP API verbs)
    doc_route_pattern = re.compile(
        r"(?:`((?:/#)?/(?:[a-z0-9_\-./:{}]+)?)\s*`"
        r"|(?:^|[\s;；，,])(?:entry[_-]?points?|(?:ui[\s_-]?)?routes?|url|路径|页面路径|入口路径|入口|前端路由|页面入口)\s*[:：]\s*[`'\"]?((?:/#)?/[a-z0-9_\-./:{}]*)"
        r"|(?:^|\s)[-*+]\s+[`'\"]?((?:/#/[a-z0-9_\-./:{}]*))"
        r"|https?://[^\s)\"'`]+((?:/#/[a-z0-9_\-./:{}]*)))",
        re.IGNORECASE,
    )
    http_method_prefix_re = re.compile(r"\b(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+[`'\"]?(?:/#)?/", re.IGNORECASE)
    doc_sections_without_route: list[tuple[str, str]] = []
    for doc in knowledge_docs or []:
        doc_cat = str(_acc_field(doc, "category", "") or "").strip().lower()
        doc_title = str(_acc_field(doc, "title", "") or "").strip()
        md = str(_acc_field(doc, "content_md", "") or _acc_field(doc, "content", "") or "")
        if not md.strip():
            continue
        cur_heading = doc_title if doc_cat != "code_scan" else ""
        section_found_route = False
        section_summary_lines: list[str] = []

        def _flush_doc_section(heading: str, had_r: bool, lines_buf: list[str], cat_val: str = doc_cat) -> None:
            h_clean = re.sub(r"^[#\d.\s、\-]+", "", (heading or "").strip()).strip()
            if (
                not had_r
                and cat_val != "code_scan"
                and h_clean
                and h_clean.lower() not in _GENERIC_DOC_SECTION_TITLES
                and len(h_clean) <= 48
                and lines_buf
            ):
                doc_sections_without_route.append((h_clean, "；".join(lines_buf[:2])[:140]))

        for line in md.splitlines():
            sline = line.strip()
            hm = re.match(r"^#{1,3}\s+(.+)$", sline)
            if hm:
                _flush_doc_section(cur_heading, section_found_route, section_summary_lines)
                cur_heading = hm.group(1).strip()
                section_found_route = False
                section_summary_lines = []
            if not http_method_prefix_re.search(sline):
                for rm in doc_route_pattern.finditer(sline):
                    cand_raw = (rm.group(1) or rm.group(2) or rm.group(3) or rm.group(4) or "").strip()
                    cleaned = _clean_ui_route_candidate(cand_raw, strict_lowercase=True)
                    if cleaned is None:
                        continue
                    resolved_doc_path = _resolve_frontend_template_route(
                        cleaned[0],
                        live_concrete_paths=live_concrete_paths,
                    )
                    if resolved_doc_path is None:
                        continue
                    section_found_route = True
                    h_clean = re.sub(r"\s*\([^)]*\)\s*$", "", re.sub(r"^[#\d.\s、\-]+", "", cur_heading)).strip()
                    if h_clean.lower() in _GENERIC_DOC_SECTION_TITLES:
                        h_clean = ""
                    if resolved_doc_path not in seen_clean_paths:
                        seen_clean_paths.add(resolved_doc_path)
                        parsed_routes.append(
                            {
                                "clean_path": resolved_doc_path,
                                "label": h_clean,
                                "scope_bits": [h_clean] if h_clean else [],
                                "source": "knowledge_doc",
                            }
                        )
            if sline and not hm and len(section_summary_lines) < 3 and not sline.startswith(("```", "| ---", "---")):
                section_summary_lines.append(re.sub(r"^[-*+]\s+", "", sline)[:80])
        _flush_doc_section(cur_heading, section_found_route, section_summary_lines)

    # 检测二段业务实体子标签前缀（如 /{owner}/{repo}/{issues,pulls,wiki,...}）与顶层容器前缀（如 /admin/*、/system/*）
    container_candidates = {"admin", "administration", "account", "system", "sys", "manage", "management", "settings", "dashboard", "workspace", "console", "explore"}
    non_entity_roots = container_candidates | {"-", "user", "users", "org", "orgs", "notifications", "auth", "app", "web", "h5", "portal", "pages", "views", "front", "client", "ui"}
    entity_prefix_subtabs: dict[str, set[str]] = defaultdict(set)
    top_sub_counts: dict[str, set[str]] = defaultdict(set)
    distinct_top_keys: set[str] = set()
    for pr in parsed_routes:
        full_segs = [seg.lower() for seg in pr["clean_path"].strip("/").split("/") if seg]
        if len(full_segs) >= 3 and full_segs[0] not in non_entity_roots and not _is_route_param_seg(full_segs[2]):
            entity_prefix_subtabs[f"{full_segs[0]}/{full_segs[1]}"].add(full_segs[2])
        raw_segs = [seg for seg in pr["clean_path"].strip("/").split("/") if seg and not _is_route_param_seg(seg)]
        if len(raw_segs) >= 2 and raw_segs[0].lower() in ("-", "app", "web", "h5", "portal", "pages", "views", "front", "client", "ui"):
            raw_segs = raw_segs[1:]
        if raw_segs:
            t0 = raw_segs[0].lower()
            distinct_top_keys.add(t0)
            if len(raw_segs) >= 2:
                top_sub_counts[t0].add(raw_segs[1].lower())

    split_entity_prefixes: set[str] = {p2 for p2, tabs in entity_prefix_subtabs.items() if len(tabs) >= 3}
    split_containers: set[str] = set()
    for t0, subs in top_sub_counts.items():
        if len(subs) >= 3 and (t0 in container_candidates or len(distinct_top_keys) <= 2):
            split_containers.add(t0)

    areas_by_key: dict[str, dict[str, Any]] = {}
    for pr in parsed_routes:
        cpath = pr["clean_path"]
        akey = _area_key_for_ui_route(
            cpath,
            split_containers=split_containers,
            split_entity_prefixes=split_entity_prefixes,
        )
        bucket = areas_by_key.setdefault(
            akey,
            {
                "area_key": akey,
                "labels": [],
                "raw_routes": [],
                "key_scope": [],
            },
        )
        if pr["label"] and pr["label"] not in bucket["labels"]:
            bucket["labels"].append(pr["label"])
        if cpath not in bucket["raw_routes"]:
            bucket["raw_routes"].append(cpath)
        for sb in pr["scope_bits"]:
            if sb and sb not in bucket["key_scope"]:
                bucket["key_scope"].append(sb)

    has_routed_areas = bool(areas_by_key)

    # 仅将业务规则的模块说明挂载到已发现的 UI 功能域上（严禁扫描规则正文散文或挂载后端 trace.api_endpoints！）
    for r in rules or []:
        mod = str(_acc_field(r, "module", "") or "").strip()
        r_title = str(_acc_field(r, "title", "") or "").strip()
        r_surface = str(_acc_field(r, "surface_code", "") or "").strip().lower()
        if not mod or mod.lower() in _GENERIC_RULE_MODULES:
            continue
        mod_low = mod.lower()
        matched_key: str | None = None
        for ex_k, ex_b in areas_by_key.items():
            lbl_blob = " ".join(ex_b["labels"]).lower()
            if mod_low == ex_k or mod_low in ex_k or ex_k in mod_low or (lbl_blob and mod_low in lbl_blob):
                matched_key = ex_k
                break
        if matched_key is not None:
            bucket = areas_by_key[matched_key]
            if mod not in bucket["labels"]:
                bucket["labels"].append(mod)
            if r_title and f"规则：{r_title[:60]}" not in bucket["key_scope"]:
                bucket["key_scope"].append(f"规则：{r_title[:60]}")
        elif not has_routed_areas and r_surface != "api":
            mod_slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", mod_low).strip("_") or "module"
            akey = f"module:{mod_slug}"
            bucket = areas_by_key.setdefault(
                akey,
                {"area_key": akey, "labels": [mod], "raw_routes": [], "key_scope": []},
            )
            if r_title and f"规则：{r_title[:60]}" not in bucket["key_scope"]:
                bucket["key_scope"].append(f"规则：{r_title[:60]}")

    # 仅在完全无任何已知前端路由时才用无路由文档章节兜底，避免凭空产生重复 `/` start_path
    if not has_routed_areas:
        for sec_title, sec_desc in doc_sections_without_route:
            sec_low = sec_title.lower()
            sec_slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", sec_low).strip("_")
            if sec_slug and f"doc:{sec_slug}" not in areas_by_key:
                areas_by_key[f"doc:{sec_slug}"] = {
                    "area_key": f"doc:{sec_slug}",
                    "labels": [sec_title],
                    "raw_routes": [],
                    "key_scope": [sec_desc] if sec_desc else [],
                }

    areas_out: list[dict[str, Any]] = []
    for akey, b in areas_by_key.items():
        raw_routes: list[str] = list(b["raw_routes"])
        non_id_candidates = [
            rt for rt in raw_routes
            if rt == "/" or not any(_is_route_param_seg(seg) for seg in rt.strip("/").split("/") if seg)
        ]
        def _route_placeholder_penalty(rt: str) -> int:
            for s in rt.strip("/").split("/"):
                sl = s.lower()
                if sl in ("undefined", "null", "nan"):
                    return 1
                if ".." in sl:
                    parts = sl.split("..." if "..." in sl else "..")
                    if len(parts) == 2 and parts[0] == parts[1]:
                        return 1
            return 0

        if non_id_candidates:
            non_id_candidates.sort(
                key=lambda rt: (
                    _route_placeholder_penalty(rt),
                    0 if rt == "/" else rt.count("/"),
                    len(rt),
                    rt,
                )
            )
            primary_raw = non_id_candidates[0]
        elif raw_routes:
            raw_routes_sorted = sorted(raw_routes, key=lambda rt: (rt.count("/"), len(rt), rt))
            primary_raw = raw_routes_sorted[0]
        else:
            primary_raw = "/"

        entry_route = _format_exploration_start_path(primary_raw, uses_hash=uses_hash)
        formatted_siblings: list[str] = []
        for rt in raw_routes:
            disp = _format_exploration_start_path(rt, uses_hash=uses_hash)
            if disp not in formatted_siblings:
                formatted_siblings.append(disp)

        area_name = _humanize_area_name(akey.removeprefix("module:").removeprefix("doc:"), b["labels"])
        priv_blob = f"{akey} {area_name} {' '.join(raw_routes[:5])} {' '.join(b['key_scope'][:4])}"
        requires_priv = False if akey == "root" else _is_privileged_area(priv_blob)
        has_concrete_entry = bool(raw_routes)
        areas_out.append(
            {
                "area_key": akey,
                "area_name": area_name,
                "entry_route": entry_route,
                "sibling_routes": formatted_siblings[:10],
                "key_scope": list(b["key_scope"])[:8],
                "requires_privileged": requires_priv,
                "has_concrete_entry": has_concrete_entry,
                "route_count": len(raw_routes),
            }
        )

    # 排序：确保首页 root 与各独立子系统（如第 3 段 issues/pulls/wiki 等首次出现）优先排在多实体同质重复标签之前
    def _is_split_entity_tab_key(ak: str) -> bool:
        parts = ak.split("/")
        return len(parts) == 3 and f"{parts[0]}/{parts[1]}" in split_entity_prefixes

    areas_out.sort(
        key=lambda a: (
            0 if a["has_concrete_entry"] else 1,
            0 if a["area_key"] == "root" else 1,
            1 if a["area_key"] == "auth" else 0,
            0 if a["area_key"] in split_containers else 1,
            -(a["route_count"] * 2 + len(a["key_scope"]) + (6 if _is_split_entity_tab_key(a["area_key"]) else 0)),
            0 if _is_split_entity_tab_key(a["area_key"]) else 1,
            a["area_key"],
        )
    )
    seen_subsystem_kinds: set[str] = set()
    container_first_pass_counts: dict[str, int] = {}
    container_first_pass_cap = (
        0
        if len(distinct_top_keys) <= 2
        else (1 if split_entity_prefixes else 2)
    )
    first_pass: list[dict[str, Any]] = []
    secondary_pass: list[dict[str, Any]] = []
    for item in areas_out:
        ak = item["area_key"]
        ak_parts = ak.split("/")
        is_entity_tab = _is_split_entity_tab_key(ak)
        sub_sig = (
            f"subsystem:{ak_parts[2]}"
            if is_entity_tab
            else (f"subsystem:{ak}" if (split_entity_prefixes and len(ak_parts) == 1) else ak)
        )
        c_family = ak_parts[0] if (not is_entity_tab and ak_parts[0] in split_containers) else ""
        over_container_cap = bool(
            c_family
            and container_first_pass_cap > 0
            and container_first_pass_counts.get(c_family, 0) >= container_first_pass_cap
        )
        if sub_sig not in seen_subsystem_kinds and not over_container_cap:
            seen_subsystem_kinds.add(sub_sig)
            if c_family:
                container_first_pass_counts[c_family] = container_first_pass_counts.get(c_family, 0) + 1
            first_pass.append(item)
        else:
            secondary_pass.append(item)
    ordered_areas = [*first_pass, *secondary_pass]

    # 严格确保不同功能域不产出重复 entry_route（若存在未占用的 sibling_route 则自动晋升，否则折叠入已有同入口功能域）
    deduped_areas: list[dict[str, Any]] = []
    by_entry: dict[str, dict[str, Any]] = {}
    for item in ordered_areas:
        er = item["entry_route"]
        if er not in by_entry:
            by_entry[er] = item
            deduped_areas.append(item)
            continue
        alt = next((sib for sib in item["sibling_routes"] if sib not in by_entry), None)
        if alt is not None:
            item["entry_route"] = alt
            by_entry[alt] = item
            deduped_areas.append(item)
        else:
            existing_area = by_entry[er]
            for sib in item["sibling_routes"]:
                if sib not in existing_area["sibling_routes"] and len(existing_area["sibling_routes"]) < 12:
                    existing_area["sibling_routes"].append(sib)
            for ks in item["key_scope"]:
                if ks not in existing_area["key_scope"] and len(existing_area["key_scope"]) < 10:
                    existing_area["key_scope"].append(ks)

    return deduped_areas


def _plan_exploration_missions(
    project_id: str,
    cfg_exp: ProjectConfig | None,
    accounts: list[Any],
    personas: list[str],
    options: dict[str, Any] | None = None,
    code_map: Any = None,
    knowledge_docs: list[Any] | None = None,
    rules: list[Any] | None = None,
    *,
    surface_code: str = "web",
    healthy_actors: set[str] | None = None,
    live_routes: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """规划互不重叠的灰盒浏览器探索任务：
    - 兼容已有 exploration_personas 配置；
    - 当开启 enable_area_exploration（默认 True）且被测 Web 入口可达时自动抓取实测种子路由；
    - 当项目存在 >=3 个独立功能域时按功能域分片，保留首页 `/`，按第 3 段子标签切分多标签业务实体，并严格保证 start_path 互不重复。
    """
    opts = dict(options or {})
    active_personas = [str(p).strip() for p in (personas or []) if str(p).strip()]
    if not active_personas:
        return []

    enable_area = bool(opts.get("enable_area_exploration", True))
    deep_mode = bool(opts.get("deep_mode", False))
    default_max_sess = 12 if deep_mode else 10
    raw_max_sess = int(opts.get("exploration_max_sessions") or default_max_sess)
    if deep_mode:
        raw_max_sess = max(12, raw_max_sess)
    max_sessions = max(1, min(30, raw_max_sess))

    resolved_live_routes = list(live_routes) if live_routes is not None else []
    if live_routes is None and enable_area and cfg_exp is not None:
        seed_actor = _pick_autopilot_actor(accounts, "flow_walker", healthy_actors=healthy_actors) or None
        resolved_live_routes = _try_crawl_live_ui_routes(cfg_exp, surface_code, actor=seed_actor)

    uses_hash = _detect_uses_hash_routing(cfg_exp, accounts, code_map, knowledge_docs, opts)
    if not uses_hash and any(
        (isinstance(r, dict) and (bool(r.get("is_hash")) or "/#/" in str(r.get("path") or "")))
        or (isinstance(r, str) and "/#/" in r)
        for r in resolved_live_routes
    ):
        uses_hash = True

    areas = _discover_functional_areas(
        code_map=code_map,
        knowledge_docs=knowledge_docs,
        rules=rules,
        uses_hash=uses_hash,
        live_routes=resolved_live_routes,
    )

    healthy_pool = [
        a for a in (accounts or [])
        if (not healthy_actors or str(_acc_field(a, "alias", "") or "").strip() in healthy_actors)
        and str(_acc_field(a, "alias", "") or "").strip()
    ]
    if not healthy_pool:
        healthy_pool = [a for a in (accounts or []) if str(_acc_field(a, "alias", "") or "").strip()]

    def _peer_accounts_hint(current_alias: str) -> tuple[list[str], str]:
        peers: list[str] = []
        peer_labels: list[str] = []
        for acc in healthy_pool:
            al = str(_acc_field(acc, "alias", "") or "").strip()
            rl = str(_acc_field(acc, "role", "") or "USER").strip()
            if al and al != current_alias and al not in peers:
                peers.append(al)
                peer_labels.append(f"{al}({rl})")
        if not peer_labels:
            return [], ""
        return peers, (
            f"可用协作/对端测试账号别名：{', '.join(peer_labels)}（可通过 `browser_switch_actor` 或 `probe_api` "
            f"执行跨用户水平/垂直越权验证及“账号 A 打开页面 -> 账号 B 变更状态/锁定/归档 -> 账号 A 提交”陈旧状态生命周期检查）。"
        )

    anti_drift_common = (
        "请将 75%+ 步数投入真实浏览器交互（点击、填表保存后刷新逐字段回读、筛选排序联动、弹窗与响应式/DOM 异常核验），"
        "严禁浪费轮数去读取后端代码仓源码文件！"
    )

    # 小型项目（<3 个功能域）或显式关闭分区探索：保持原有人设任务1:1向后兼容
    if not enable_area or len(areas) < 3:
        baseline_missions: list[dict[str, Any]] = []
        for persona in active_personas[:max_sessions]:
            actor_alias = _pick_autopilot_actor(
                accounts,
                persona,
                area_hint="",
                healthy_actors=healthy_actors,
            )
            peers, peer_note = _peer_accounts_hint(actor_alias)
            p_title = f"[全自动] {_AUTOPILOT_PERSONA_TITLES.get(persona, persona)}"
            p_charter = (
                f"全自动 AI 测试流水线自主探索（项目：{project_id}，人设：{persona}，端：{surface_code}，"
                f"账号：{actor_alias or '匿名'}）。{_get_persona_prompt_text(persona)} "
                f"{peer_note} {anti_drift_common}"
            ).strip()
            baseline_missions.append(
                {
                    "persona": persona,
                    "area_key": "",
                    "area_name": "",
                    "requires_privileged": False,
                    "surface_code": surface_code,
                    "actor": actor_alias,
                    "peer_actors": peers,
                    "start_path": "/",
                    "sibling_routes": [],
                    "title": p_title,
                    "charter": p_charter,
                }
            )
        return baseline_missions

    # 多功能域项目（>=3 个独立业务区）：构建互不重叠的 Area-Focused Missions（上限 max_sessions）
    target_sessions = min(max_sessions, max(len(active_personas), len(areas)))
    primary_areas = [dict(a, sibling_routes=list(a["sibling_routes"]), key_scope=list(a["key_scope"])) for a in areas[:target_sessions]]
    overflow_areas = areas[target_sessions:]

    # 将超出 max_sessions 的尾部功能域按权限属性折叠挂载到主功能域的兄弟路由中，确保 0 功能域遗漏
    for ov_idx, ov in enumerate(overflow_areas):
        compat_indices = [
            i for i, pa in enumerate(primary_areas) if pa["requires_privileged"] == ov["requires_privileged"]
        ] or list(range(len(primary_areas)))
        dest = primary_areas[compat_indices[ov_idx % len(compat_indices)]]
        for rt in ([ov["entry_route"], *ov["sibling_routes"]]):
            if rt and rt not in ("/", "/#/") and rt not in dest["sibling_routes"] and len(dest["sibling_routes"]) < 14:
                dest["sibling_routes"].append(rt)
        ov_tag = f"附带子域「{ov['area_name']}」({ov['entry_route']})"
        if ov_tag not in dest["key_scope"]:
            dest["key_scope"].append(ov_tag)

    # 智能分配人设到各功能域：保证所有请求的 active_personas 全部覆盖，同时管理/配置特权域优先分配非 security_auditor 人设以便绑定 ADMIN/OWNER 深挖后台功能
    assigned_personas: list[str] = [""] * len(primary_areas)
    unassigned = list(active_personas)

    # 1) 先把 security_auditor 优先绑定到非特权标准业务域（便于以普通账号身份做跨用户 BOLA / 陈旧状态对抗）
    if "security_auditor" in unassigned:
        std_idx = next((i for i, a in enumerate(primary_areas) if not a["requires_privileged"]), None)
        if std_idx is not None:
            assigned_personas[std_idx] = "security_auditor"
            unassigned.remove("security_auditor")

    # 2) 将其余请求人设优先分配给特权管理域，再分配给剩余标准业务域
    non_sec_unassigned = [p for p in unassigned if p != "security_auditor"]
    sec_unassigned = [p for p in unassigned if p == "security_auditor"]
    for i, area in enumerate(primary_areas):
        if not assigned_personas[i] and area["requires_privileged"] and non_sec_unassigned:
            assigned_personas[i] = non_sec_unassigned.pop(0)
    for i in range(len(primary_areas)):
        if assigned_personas[i]:
            continue
        if non_sec_unassigned:
            assigned_personas[i] = non_sec_unassigned.pop(0)
        elif sec_unassigned:
            assigned_personas[i] = sec_unassigned.pop(0)

    leftover_personas = [*non_sec_unassigned, *sec_unassigned]
    area_cycle_personas = [p for p in ("flow_walker", "boundary_breaker", "ux_inspector") if p in PERSONA_PROMPTS]
    cycle_cursor = 0
    for i in range(len(primary_areas)):
        if not assigned_personas[i]:
            assigned_personas[i] = area_cycle_personas[cycle_cursor % len(area_cycle_personas)]
            cycle_cursor += 1

    api_bridge_note = (
        "【灰盒漏斗绕障（API Bridge）】若多步业务漏斗的前置 UI 步骤存在阻断缺陷（例如表单校验/下拉框异常阻断提交导致无法测试后续文件附件上传，"
        "或前置异步接口异常阻断进入下一步），请先立即 `report_finding` 上报前置阻断缺陷，随后调用 `probe_api` 直接构造前置实体/状态作为 API Bridge，"
        "继续深入测试后续步骤（如 `.pdf`/`.jpg`/`.txt`/`0KB` 文件附件上传与结果页渲染），切勿因前置步骤受阻放弃下游漏斗！"
    )

    missions: list[dict[str, Any]] = []
    used_start_paths: set[str] = set()
    for i, area in enumerate(primary_areas):
        persona = assigned_personas[i]
        area_hint = (
            f"{area['area_key']} {area['area_name']} {area['entry_route']} {' '.join(area['sibling_routes'][:4])}"
            if area["requires_privileged"]
            else ""
        )
        # 在多分片模式下，非特权普通业务域即便是 ux_inspector 也优先使用标准用户（若有），将特权账号聚焦于特权管理域；无标准用户时自动优雅回退
        effective_persona_for_actor = (
            persona
            if area["requires_privileged"] or persona != "ux_inspector"
            else "flow_walker"
        )
        actor_alias = _pick_autopilot_actor(
            accounts,
            effective_persona_for_actor,
            area_hint=area_hint,
            healthy_actors=healthy_actors,
        )
        peers, peer_note = _peer_accounts_hint(actor_alias)
        start_path = area["entry_route"]
        if start_path in used_start_paths:
            alt_sp = next((r for r in area["sibling_routes"] if r not in used_start_paths), None)
            if alt_sp is not None:
                start_path = alt_sp
        used_start_paths.add(start_path)

        siblings = [r for r in area["sibling_routes"] if r != start_path][:8]
        siblings_txt = f"本功能域关联子路由/表单：{', '.join(f'`{r}`' for r in siblings)}。" if siblings else ""
        scope_txt = f"核心业务核查范围：{'；'.join(area['key_scope'][:5])}。" if area["key_scope"] else ""
        param_entry_note = (
            f"（若起始页为列表/导航入口，请先点击进入具体业务实体再深入 `{area['sibling_routes'][0]}` 子页面）"
            if start_path in ("/", "/#/") and area["sibling_routes"] and area["area_key"] != "root"
            else ""
        )
        is_checkout_or_cart = bool(
            _CHECKOUT_CART_AREA_RE.search(
                f"{area['area_key']} {area['area_name']} {start_path} {' '.join(area['sibling_routes'][:4])}"
            )
        )
        checkout_dual_funnel_note = (
            "【双轨结算漏斗必测（已登录 + 未登录匿名访客）】请同时验证：(1) 已登录用户完整结算链路（地址/账单/邮编/支付字段填互异值提交并回读校验）；"
            "(2) 未登录匿名访客视角先加购商品进入购物车 -> 进入结算向导第 2 步内联登录表单（logged-out guest cart -> checkout step-2 login form rendering）的渲染、无障碍/对比度与登录后状态衔接！ "
            if is_checkout_or_cart
            else ""
        )
        anti_root_drift_note = (
            "本会话专职覆盖首页导航、全局搜索、筛选排序组合、计数文案与卡片渲染质量，"
            if area["area_key"] == "root"
            else f"本会话仅负责深挖「{area['area_name']}」功能域及其子路由表单（表单写入→保存→刷新逐字段回读、筛选排序状态保持、DOM/排版/无障碍异常与只读库三角对账）：严禁退回首页 `/` 泛泛漫游观光（Do NOT drift back to generic `/` tourism），"
        )
        role_note = "高权限管理/配置域" if area["requires_privileged"] else "标准业务交互域"
        m_title = f"[全自动·分区探索 {i + 1}/{target_sessions}] {area['area_name']} ({start_path}) · {persona}"
        m_charter = (
            f"【功能域专属深度探索任务 {i + 1}/{target_sessions}】目标功能域：「{area['area_name']}」（标识：`{area['area_key']}`，"
            f"属性：{role_note}，端：`{surface_code}`，绑定账号：`{actor_alias or '匿名'}`，直达起始路由：`{start_path}`）{param_entry_note}。"
            f"{siblings_txt}{scope_txt}"
            f"{checkout_dual_funnel_note}{api_bridge_note} "
            f"{_get_persona_prompt_text(persona)} "
            f"{peer_note} "
            f"【分区专注与反空转铁律】{anti_root_drift_note}"
            f"严禁浪费轮数去读取 `.aqa-context/repos/` 后端代码仓源码文件（Do NOT waste turns reading backend repo files）！"
        ).strip()
        missions.append(
            {
                "persona": persona,
                "area_key": area["area_key"],
                "area_name": area["area_name"],
                "requires_privileged": bool(area["requires_privileged"]),
                "surface_code": surface_code,
                "actor": actor_alias,
                "peer_actors": peers,
                "start_path": start_path,
                "sibling_routes": list(area["sibling_routes"]),
                "title": m_title,
                "charter": m_charter,
            }
        )

    # 若请求人设多于发现的功能域数（如 3 个功能域、4 个人设且 target_sessions == 4），优先使用尚未作为 start_path 的子路由，仅在全部独立路由耗尽后才复用功能域入口
    for extra_p in leftover_personas:
        if len(missions) >= target_sessions:
            break
        anchor_area = next(
            (
                a
                for a in primary_areas
                if not a["requires_privileged"] and any(sib not in used_start_paths for sib in a["sibling_routes"])
            ),
            next((a for a in primary_areas if not a["requires_privileged"]), primary_areas[0]),
        )
        actor_alias = _pick_autopilot_actor(
            accounts,
            extra_p,
            area_hint=anchor_area["area_key"] if anchor_area["requires_privileged"] else "",
            healthy_actors=healthy_actors,
        )
        peers, peer_note = _peer_accounts_hint(actor_alias)
        unused_sib = next((sib for sib in anchor_area["sibling_routes"] if sib not in used_start_paths), None)
        start_path = unused_sib or anchor_area["entry_route"]
        used_start_paths.add(start_path)
        m_title = f"[全自动·分区探索 {len(missions) + 1}/{target_sessions}] {anchor_area['area_name']} · {_AUTOPILOT_PERSONA_TITLES.get(extra_p, extra_p)}"
        m_charter = (
            f"【跨角色深度对抗探索】聚焦功能域「{anchor_area['area_name']}」（起始路由：`{start_path}`，账号：`{actor_alias or '匿名'}`）。"
            f"{api_bridge_note} {_get_persona_prompt_text(extra_p)} {peer_note} {anti_drift_common} 严禁退回首页 `/` 泛泛观光！"
        ).strip()
        missions.append(
            {
                "persona": extra_p,
                "area_key": anchor_area["area_key"],
                "area_name": anchor_area["area_name"],
                "requires_privileged": bool(anchor_area["requires_privileged"]),
                "surface_code": surface_code,
                "actor": actor_alias,
                "peer_actors": peers,
                "start_path": start_path,
                "sibling_routes": list(anchor_area["sibling_routes"]),
                "title": m_title,
                "charter": m_charter,
            }
        )

    return missions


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
            stage3_ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)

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
            uncovered_fe_for_shards: list[dict[str, Any]] = []
            if not custom_prompt:
                with contextlib.suppress(Exception):
                    with session_scope() as db_sh:
                        cfg_sh, _ = db_to_project_config(db_sh, project_id)
                        repos_sh = collect_project_repos(db_sh, project_id)
                    ledger_sh = await asyncio.to_thread(_load_project_coverage_ledger, project_id, cfg_sh, repos_sh)
                    stateful_flows = list(ledger_sh.get("stateful_flows") or [])
                    uncovered_fe_for_shards = list(ledger_sh.get("uncovered_frontend_routes") or [])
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
                    mk_tokens = [tok for tok in re.split(r"[/_\-]+", mk.lower()) if len(tok) >= 3]
                    matched_fe = [
                        r for r in uncovered_fe_for_shards
                        if any(tok in f"{r.get('path', '')} {r.get('component', '')}".lower() for tok in mk_tokens)
                    ] or (uncovered_fe_for_shards[:8] if s_idx == 1 else [])
                    shard_ui_mandate = _build_web_ui_e2e_design_mandate(
                        stage3_ui_surfaces,
                        stage="case_design_shard",
                        shard_routes=matched_fe,
                    )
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
                        f"【核心业务模块分片 {s_idx}/{len(picked_shards)}：`{mk}`】请严格聚焦本分片尚未覆盖的核心业务流程、前端页面与后端接口"
                        f"（避免与其他分片重复，已存在用例见 `.aqa-context/assets/test_cases.md`），"
                        f"为本模块设计 {per_shard_target} 条高价值、可执行、可防误报的五维测试用例——**优先覆盖核心业务主流程（Web UI 端到端交互 + 接口双轨）、状态流转、金额/库存/折扣/数据一致性对账与业务边界校验**（兼顾基础数据归属权限，不纠结生僻密码学或 CTF 攻击）：\n"
                        + shard_ui_mandate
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
        lock_skip_warns: list[tuple[str, dict[str, Any]]] = []
        with session_scope() as db:
            to_lock = db.scalars(
                select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                )
            ).all()
            for tc in to_lock:
                try:
                    tp_lock = _case_to_test_point(tc)
                    norm_exps_lock = [e.model_dump(mode="json") for e in tp_lock.expectations]
                except Exception as exc:  # noqa: BLE001
                    lock_skip_warns.append(
                        (
                            f"锁定阶段隔离跳过损坏用例 {getattr(tc, 'code', '') or getattr(tc, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(tc, "id", None), "case_code": getattr(tc, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                    )
                    continue
                tc.expectations = norm_exps_lock
                tc.status = "approved"
                tc.locked_hash = expectation_hash(norm_exps_lock)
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

        for warn_msg, warn_data in lock_skip_warns:
            emit_task_event(task_id, "case_conversion_warning", warn_msg, warn_data)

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

        # 7a: 灰盒浏览器自主探索（支持按功能域分片直达路由 + 角色权限智能绑定）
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
                knowledge_docs_exp = [
                    {"title": kd.title, "category": kd.category, "content_md": kd.content_md or ""}
                    for kd in db.scalars(select(KnowledgeDocRow).where(KnowledgeDocRow.project_id == project_id)).all()
                ]
                rules_exp = [
                    {
                        "code": r.code,
                        "title": r.title,
                        "module": r.module or "",
                        "surface_code": r.surface_code or "",
                        "content": r.content or "",
                        "trace": dict(r.trace or {}),
                    }
                    for r in db.scalars(
                        select(BusinessRuleRow).where(
                            BusinessRuleRow.project_id == project_id,
                            BusinessRuleRow.status == "active",
                        )
                    ).all()
                ]
                repos_exp = collect_project_repos(db, project_id)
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
                deep_mode = bool(options.get("deep_mode", False))
                include_a11y_audit = bool(options.get("include_a11y_audit", False))
                raw_max_steps = int(options.get("exploration_max_steps") or (70 if deep_mode else 45))
                if deep_mode:
                    raw_max_steps = max(70, raw_max_steps)
                max_steps = max(5, min(500, raw_max_steps))
                raw_max_sessions = int(options.get("exploration_max_sessions") or (12 if deep_mode else 10))
                if deep_mode:
                    raw_max_sessions = max(12, raw_max_sessions)
                effective_exp_options: dict[str, Any] = {
                    **options,
                    "deep_mode": deep_mode,
                    "include_a11y_audit": include_a11y_audit,
                    "exploration_max_steps": max_steps,
                    "exploration_max_sessions": max_sessions_val
                    if (max_sessions_val := max(1, min(30, raw_max_sessions)))
                    else 12,
                }

                if not personas:
                    exploration_sub_status = "skipped"
                    exploration_note = "未指定有效探索人设，已跳过浏览器探索"
                else:
                    code_map_exp: dict[str, Any] = {"frontend_routes": [], "backend_apis": []}
                    if repos_exp:
                        with contextlib.suppress(Exception):
                            def _load_exp_code_map() -> dict[str, Any]:
                                with tempfile.TemporaryDirectory(prefix="aqa-exp-cm-") as tmp_cm:
                                    cm_out = Path(tmp_cm) / "code_map"
                                    collect_repo_code_map(
                                        repos=repos_exp,
                                        out_dir=cm_out,
                                        project_id=project_id,
                                        base_urls=cfg_exp.environment.base_urls,
                                        allowed_hosts=cfg_exp.environment.allowed_hosts,
                                        force_refresh=False,
                                    )
                                    fe_r = (
                                        json.loads((cm_out / "frontend_routes.json").read_text(encoding="utf-8"))
                                        if (cm_out / "frontend_routes.json").exists()
                                        else []
                                    )
                                    be_a = (
                                        json.loads((cm_out / "backend_apis.json").read_text(encoding="utf-8"))
                                        if (cm_out / "backend_apis.json").exists()
                                        else []
                                    )
                                    return {"frontend_routes": fe_r, "backend_apis": be_a}

                            code_map_exp = await asyncio.to_thread(_load_exp_code_map)

                    # 探索前置账号登录体检：探测可用账号集合，失效时告警并自动回退至健康账号
                    healthy_actors: set[str] | None = None
                    if accounts:
                        auth_mgr = AuthManager(cfg_exp)
                        actor_login_ok: dict[str, bool] = {}
                        actor_login_err: dict[str, str] = {}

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

                        for acc in accounts:
                            await _check_actor_login(acc.alias)

                        ok_set = {al for al, is_ok in actor_login_ok.items() if is_ok}
                        failed_aliases = [a.alias for a in accounts if not actor_login_ok.get(a.alias, True)]
                        if ok_set:
                            healthy_actors = ok_set
                        for bad_alias in failed_aliases:
                            fallback_alias = next(
                                (a.alias for a in accounts if a.alias in ok_set),
                                None,
                            )
                            emit_task_event(
                                task_id,
                                "exploration_auth_warning",
                                (
                                    f"[{stages[6]['label']}] 账号 {bad_alias} 登录预检失败（{actor_login_err.get(bad_alias, 'unknown')}），"
                                    + (f"探索规划将自动回退至可用健康账号（如 {fallback_alias}）" if fallback_alias else "无可用回退账号，将继续尝试浏览器探索")
                                ),
                                {
                                    "autopilot_stage": "exploration_and_report",
                                    "failed_actor": bad_alias,
                                    "fallback_actor": fallback_alias,
                                    "error": actor_login_err.get(bad_alias, ""),
                                },
                            )

                    live_routes_exp: list[dict[str, Any]] = []
                    if bool(effective_exp_options.get("enable_area_exploration", True)):
                        seed_actor = (
                            _pick_autopilot_actor(accounts, "flow_walker", healthy_actors=healthy_actors) or None
                        )
                        live_routes_exp = await asyncio.to_thread(
                            _try_crawl_live_ui_routes,
                            cfg_exp,
                            target_surface_code,
                            seed_actor,
                        )

                    missions = _plan_exploration_missions(
                        project_id,
                        cfg_exp,
                        accounts,
                        personas,
                        effective_exp_options,
                        code_map_exp,
                        knowledge_docs_exp,
                        rules_exp,
                        surface_code=target_surface_code,
                        healthy_actors=healthy_actors,
                        live_routes=live_routes_exp,
                    )

                    raw_conc = options.get("exploration_concurrency")
                    if deep_mode:
                        base_conc = max(3, int(raw_conc or 3))
                    else:
                        base_conc = int(raw_conc or (3 if len(missions) > 4 else 2))
                    exp_concurrency = max(1, min(4, base_conc))
                    exp_sem = asyncio.Semaphore(exp_concurrency)
                    area_missions_cnt = sum(1 for m in missions if m.get("area_key"))
                    mode_desc = (
                        f"{len(missions)} 个功能域分片会话（并发={exp_concurrency}）"
                        if area_missions_cnt > 0
                        else f"{len(missions)} 个角色人设（{', '.join(m['persona'] for m in missions)}）"
                    )
                    _update_stage(
                        6,
                        "running",
                        f"正在并发执行灰盒自主探索：{mode_desc}…",
                    )

                    async def _run_one_mission(m_idx: int, mission: dict[str, Any]) -> tuple[str, str, str | None]:
                        persona = str(mission["persona"])
                        actor_alias = str(mission.get("actor") or "")
                        m_start_path = str(mission.get("start_path") or "/")
                        p_title = str(mission.get("title") or f"[全自动] {_AUTOPILOT_PERSONA_TITLES.get(persona, persona)}")
                        p_charter = str(mission.get("charter") or _get_persona_prompt_text(persona))
                        area_label = str(mission.get("area_name") or persona)
                        exp_child_id = _create_child_task(
                            "exploration",
                            {
                                "persona": persona,
                                "area_key": mission.get("area_key") or "",
                                "area_name": mission.get("area_name") or "",
                                "surface_code": target_surface_code,
                                "actor": actor_alias,
                                "start_path": m_start_path,
                                "max_steps": max_steps,
                                "deep_mode": deep_mode,
                                "include_a11y_audit": include_a11y_audit,
                            },
                            created_by,
                        )
                        with session_scope() as db_es:
                            es_row = ExplorationSessionRow(
                                project_id=project_id,
                                version_id=resolved_version_id,
                                requirement_id=None,
                                title=p_title[:200],
                                charter=p_charter,
                                persona=persona,
                                surface_code=target_surface_code,
                                actor=actor_alias,
                                start_path=m_start_path,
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
                                f"正在执行灰盒自主探索 [{m_idx}/{len(missions)}]（{area_label}，路由 {m_start_path}，人设 {persona}，账号 {actor_alias or '匿名'}）…",
                                child_task_id=exp_child_id,
                            )
                            try:
                                exp_call_kwargs: dict[str, Any] = {}
                                with contextlib.suppress(TypeError, ValueError):
                                    if "include_a11y_audit" in inspect.signature(run_exploration).parameters:
                                        exp_call_kwargs["include_a11y_audit"] = include_a11y_audit
                                exp_status, _exp_res, exp_err = await _run_child_stage(
                                    task_id,
                                    "exploration_and_report",
                                    f"{stages[6]['label']}·{area_label}",
                                    exp_child_id,
                                    run_exploration(exp_child_id, session_id, model, **exp_call_kwargs),
                                    stage_index=7,
                                    project_id=project_id,
                                    version_id=resolved_version_id,
                                )
                                if exp_status != "completed":
                                    warn_msg = f"{area_label}({persona}): {exp_err or exp_status}"
                            except Exception as exc:  # noqa: BLE001
                                warn_msg = f"{area_label}({persona}): {type(exc).__name__}: {exc}"
                        return exp_child_id, session_id, warn_msg

                    exp_results = await asyncio.gather(
                        *(_run_one_mission(idx, m) for idx, m in enumerate(missions, 1))
                    )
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
                        exploration_note = (
                            f"已完成 {len(exploration_session_ids)} 个功能域分片会话的灰盒浏览器探索"
                            if area_missions_cnt > 0
                            else f"已完成 {len(exploration_session_ids)} 个角色人设的灰盒浏览器探索"
                        )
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


run_project_autopilot = run_full_auto_pipeline

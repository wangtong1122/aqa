"""工作流共享运行时桥接：SSE 事件总线、DB↔Runtime 配置转换、预期归一化、pytest 执行封装与上下文装配。"""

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

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.agent import prompts as _agent_prompts
from aqa.agent.runner import AgentResult, _extract_usage_counts
from aqa.agent.tools import unified_context_tools
from aqa.case_modes import CHECK_KINDS, requires_browser
from aqa.common import mcp_text
from aqa.config import ProjectConfig
from aqa.context import ProjectContextHub, verify_asset_trace
from aqa.context.code_map_collector import collect_repo_code_map
from aqa.context.hub import build_coverage_ledger, write_context_files
from aqa.db.session import session_scope, storage_root
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    OutboxRow,
    TestCaseRow,
)
from aqa.db.utils import (
    build_project_config,
    next_seq_code,
)
from aqa.execution import run_pytest
from aqa.models import (
    Expectation,
    TestPoint,
    normalize_business_rule_code,
    normalize_expectation_id,
)
from aqa.runtime.db import execution_accounts
from aqa.sandbox_driver.base import EVENT_LINE_PREFIX
from aqa.store import Store

ALL_BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "Edit"]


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
        "check": {
            "type": "string", "enum": list(CHECK_KINDS),
            "description": "按实际验证对象选择。页面交互或展示用 ui，接口响应用 api，库表核对用 db，权限用 permission。描述写入 text。",
        },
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
        from aqa.coordination.events import signal
        signal(channel)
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


def _append_task_event(session: Session, task_id: str, ev: dict[str, Any]) -> None:
    from aqa.db.tables import TaskEventRow

    # 同任务事件串行提交，避免并发提交时较早分配的游标被 SSE 跳过。
    if session.scalar(select(AgentTaskRow.id).filter_by(id=task_id).with_for_update()):
        session.add(TaskEventRow(task_id=task_id, payload=ev))


def _emit_stdout_event(task_id: str, ev: dict[str, Any]) -> None:
    if os.environ.get("AQA_WORKER_STDOUT_EVENTS") == "1" and task_id not in _SUPPRESSED_STDOUT_TASK_IDS:
        print(f"{EVENT_LINE_PREFIX}{json.dumps(ev, ensure_ascii=False)}", flush=True)


def emit_task_event(
    task_id: str, kind: str, message: str, data: dict[str, Any] | None = None, *, db: Session | None = None
) -> None:
    """将任务事件持久化，通知 SSE 订阅者并转发至沙箱 stdout。"""
    ev = {"type": kind, "message": message, "data": data or {}, "ts": datetime.now(UTC).isoformat()}
    # 调用方传入会话时，事件与业务变更一起提交。此时唤醒信号可能先到，订阅端仍需按游标补读。
    if db is not None:
        _append_task_event(db, task_id, ev)
    else:
        with session_scope() as s:
            _append_task_event(s, task_id, ev)
    event_bus.publish(f"task:{task_id}", ev)
    _emit_stdout_event(task_id, ev)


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


def db_to_project_config(db: Session, project_id: str, version_id: str | None = None) -> tuple[ProjectConfig, dict[str, str]]:
    """将数据库中的项目配置转换为运行期 `ProjectConfig` 与需注入子进程的 DSN 字典。"""
    cfg, extra_env, _ = build_project_config(db, project_id, version_id)
    return cfg, extra_env


def _normalize_check_kind(raw: Any) -> str:
    val = str(raw or "api").strip().lower()
    if val in CHECK_KINDS:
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
    if requires_browser(tc) and "ui" not in norm_kinds:
        norm_kinds.append("ui")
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
    if "ui" in tp.kinds:
        return True
    if any(e.check == "ui" for e in (tp.expectations or [])):
        return True
    # 同一个 web 入口也可能承载 HTTP API，显式类型优先于入口或标题猜测。
    if tc.kinds or not ui_surfaces:
        return False
    ui_codes = {s["code"].lower() for s in ui_surfaces}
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
        return "\n本用例需要真实 Playwright 浏览器操作。缺少可用页面入口时报告阻塞，禁止改成纯接口脚本。\n"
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


_next_code = next_seq_code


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
        env = dict(extra_env)
        # 在父进程解析物料清单并准备文件，pytest 只在本次临时目录内读取输入。
        spec = json.loads(env.pop("AQA_INPUT_SPEC", "{}"))
        from aqa.callbacks import callback_bridge

        callbacks = {}
        if spec:
            from aqa.materials import prepare_files

            callbacks = prepare_files(Path(tmp), spec)
            env["AQA_INPUT_DIR"] = tmp
        with callback_bridge(callbacks, env.pop("AQA_INPUT_TASK", task_id), env):
            return run_pytest(
                project_id,
                files,
                kind=safe_kind,
                task_id=task_id,
                config_dir_override=tmp_cfg_dir,
                extra_env=env,
            )


def _run_pytest_locked(
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    project_id: str,
    files: list[Path],
    kind: str,
    *,
    actor: str | None = None,
    actors: list[str] | None = None,
    task_id: str | None = None,
) -> Any:
    with execution_accounts(project_id, [actor, *(actors or [])]):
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


_text = mcp_text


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


def _record_spec_conflict_lazy(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from aqa.workflows.defects import _record_spec_conflict

    return _record_spec_conflict(*args, **kwargs)


class BatchContext:
    """同一批、同一项目版本与需求共用一次采集。模板不暴露给智能体，每个工作区拥有独立副本。"""

    def __init__(self, root: Path, project_id: str, version_id: str | None, requirement_id: str | None):
        self.root = root
        self.scope = (project_id, version_id, requirement_id)
        self._lock = asyncio.Lock()
        self._manifest: dict[str, Any] | None = None

    async def prepare(self) -> dict[str, Any]:
        async with self._lock:
            if self._manifest is None:
                project_id, version_id, requirement_id = self.scope
                self._manifest = await asyncio.to_thread(
                    ProjectContextHub.materialize_task_context, project_id=project_id, workdir=self.root,
                    version_id=version_id, requirement_id=requirement_id,
                )
            return self._manifest

    def copy_to(self, work: Path, extra_files: dict[str, Any] | None) -> dict[str, Any]:
        assert self._manifest is not None
        dest = work / ".aqa-context"
        shutil.copytree(self.root / ".aqa-context", dest, symlinks=True)
        write_context_files(dest, extra_files)
        manifest = {**self._manifest, "context_dir": str(dest)}
        if extra_files:
            for name in extra_files:
                path = dest / name
                manifest["total_files"] += 1
                manifest["total_bytes"] += path.stat().st_size
        (dest / "MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest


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
    batch_context: BatchContext | None = None,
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
        if batch_context and not (actual_work / ".aqa-context").exists():
            if batch_context.scope != (project_id, version_id, requirement_id) or evidence_dirs or evidence_run_ids:
                raise ValueError("批次上下文只可在同一项目、版本和需求内复用，运行证据必须独立采集")
            await batch_context.prepare()
            manifest = await asyncio.to_thread(batch_context.copy_to, actual_work, extra_files)
        else:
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
        return _record_spec_conflict_lazy(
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


def _load_project_coverage_ledger(
    project_id: str,
    cfg: ProjectConfig,
    repos_info: list[dict[str, Any]],
    *,
    version_id: str | None = None,
    visited_urls: list[str] | None = None,
) -> dict[str, Any]:
    """基于缓存的 code_map + 当前版本（或全项目）非驳回用例快速构建覆盖率账本（供分片设计与路由制导探索复用）。"""
    with session_scope() as db:
        stmt = select(TestCaseRow).where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.status.notin_(("deprecated", "rejected")),
        )
        if version_id:
            stmt = stmt.where(TestCaseRow.version_id == version_id)
        tcs = db.scalars(stmt).all()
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


def _finish_task(
    task_id: str, status: str, result: dict[str, Any], error: str = "", *, generation: int | None = None
) -> None:
    with session_scope() as db:
        if generation is not None:
            # 与领取、取消、恢复保持相同锁序。耗时索引返回时，任务可能已被重新领取。
            lease = db.get(OutboxRow, task_id, with_for_update=True)
            if not lease or lease.state != "leased" or lease.generation != generation:
                return
        # 任务结束和取消可能同时到达。加锁后再判断终态，避免迟到的结果覆盖取消或重复生成通知。
        row = db.get(AgentTaskRow, task_id, with_for_update=True)
        if row:
            if row.status in ("cancelled", "failed", "completed"):
                return
            row.status = status
            row.result = result
            row.error = error
            row.finished_at = datetime.now(UTC)
            if row.created_by and row.workflow in {
                "full_auto",
                "test_execution",
                "case_design",
                "exploration",
            }:
                from aqa.db.tables import NotificationRow

                db.add(
                    NotificationRow(
                        project_id=row.project_id,
                        recipient=row.created_by,
                        message=f"{row.workflow} · {row.id[:8]} · {status}",
                    )
                )
    done_ev = {"type": "done", "status": status, "result": result, "error": error}
    event_bus.publish(f"task:{task_id}", done_ev)
    _emit_stdout_event(task_id, done_ev)


finish_task = _finish_task

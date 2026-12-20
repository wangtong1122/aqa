"""知识库文档分片全量生成、去重合并、覆盖率台账与未覆盖自动补漏。

服务于 `rule_extraction`（`rules.py`）与 `case_design`（`design.py`）两个工作流：
- 当知识库文档数量达到阈值 `_KB_SHARD_TRIGGER_DOCS` 时，按文档分类均衡拆分为多片并发执行；
- 提供规范化的 `doc_refs` 与业务规则 `rule_ids` 覆盖率统计、跨分片去重合并、逐分片红蓝评审及自动补漏。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import func, select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentResult, AgentTask
from aqa.case_modes import check_errors, regression_kind
from aqa.common import clip_str
from aqa.config import ProjectConfig, RuntimeSettings, load_models
from aqa.context.hub import knowledge_doc_filename
from aqa.db.case_batch import CaseBatch
from aqa.db.session import session_scope
from aqa.db.tables import BusinessRuleRow, SurfaceContractRow, TestCaseRow
from aqa.models import normalize_business_rule_code
from aqa.workflows.review import _make_submit_review_tool
from aqa.workflows.runtime_bridge import (
    _EXPECTATION_ITEM_SCHEMA,
    _TRACE_SCHEMA,
    _VALID_DIMENSIONS,
    _VALID_PRIORITIES,
    ALL_BUILTIN_TOOLS,
    BatchContext,
    _build_agent_telemetry,
    _build_web_ui_e2e_design_mandate,
    _case_to_test_point,
    _compose_workflow_system_append,
    _finish_task,
    _make_context_setup,
    _next_code,
    _repair_case_expectations_in_memory,
    _resolve_rule_ids_from_codes,
    _text,
    _validate_trace_if_needed,
    emit_task_event,
)

_RULE_SHARD_DESIGN_MAX_TURNS = 90
_RULE_GAP_DESIGN_MAX_TURNS = 60
_RULE_GAP_FILL_MAX_ROUNDS = 2
_RULE_TRACE_MERGE_KEYS = ("code_refs", "api_endpoints", "db_tables", "doc_refs")

_RULE_ITEM_SCHEMA = {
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


def _merge_rule_trace(old_trace: Any, new_trace: Any) -> dict[str, Any]:
    merged: dict[str, Any] = dict(old_trace) if isinstance(old_trace, dict) else {}
    if not isinstance(new_trace, dict):
        return merged
    for k, v in new_trace.items():
        if k in _RULE_TRACE_MERGE_KEYS:
            base = merged.get(k)
            out: list[str] = []
            for src in (base, v):
                if isinstance(src, str):
                    src_list = [src]
                elif isinstance(src, list):
                    src_list = src
                else:
                    src_list = []
                for x in src_list:
                    s = str(x).strip()
                    if s and s not in out:
                        out.append(s)
            merged[k] = out if out else (v if isinstance(v, list) else [])
        else:
            merged[k] = v
    return merged


def _make_rule_save_tools(
    *,
    task_id: str,
    project_id: str,
    alias: str,
    existing_repo_paths: list[Path],
    ctx_state_ref: dict[str, Any],
    db_lock: threading.Lock,
    scope_label: str,
    event_prefix: str,
    scope_doc_refs: list[str],
    anchor_mode: str,
    doc_alias_map: dict[str, str],
    docs_by_ref: dict[str, dict[str, Any]],
    state: dict[str, Any],
) -> tuple[Any, Any]:
    scope_doc_set = set(scope_doc_refs)

    async def _save_rule_items(items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return _text({"accepted": False, "errors": ["rules 不能为空"]}, is_error=True)
        valid_db_tables: set[str] = ctx_state_ref.get("valid_db_tables") or set()
        prepared: list[dict[str, Any]] = []
        errors: list[str] = []
        unknown_all: list[str] = []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                errors.append(f"rules[{idx}]: 必须是对象")
                continue
            title = str(raw.get("title") or "").strip()
            if not title:
                errors.append(f"rules[{idx}]: title 不能为空")
            content = str(raw.get("content") or "").strip()
            if not content:
                errors.append(f"rules[{idx}]({title}): content 不能为空")
            raw_trace = raw.get("trace")
            trace_obj: Any = dict(raw_trace) if isinstance(raw_trace, dict) else raw_trace
            canonical_refs: list[str] = []
            if isinstance(trace_obj, dict):
                canonical_refs, unknown_refs = _resolve_doc_ref_list(trace_obj.get("doc_refs"), doc_alias_map)
                trace_obj["doc_refs"] = canonical_refs
                for u in unknown_refs:
                    if u not in unknown_all:
                        unknown_all.append(u)
            errs = _validate_trace_if_needed(
                trace_obj,
                has_trace_key=("trace" in raw),
                repo_paths=existing_repo_paths,
                valid_db_tables=valid_db_tables,
                require_when_provided=True,
            )
            if errs:
                errors.append(f"rules[{idx}]({title}): {'；'.join(errs)}")
            if (
                anchor_mode == "doc_required"
                and scope_doc_set
                and (not isinstance(trace_obj, dict) or not any(r in scope_doc_set for r in canonical_refs))
            ):
                hint = "、".join(f"`{x}`" for x in scope_doc_refs[:3])
                errors.append(f"rules[{idx}]({title}): trace.doc_refs 必须至少包含一份本批待补漏文档的完整路径（如 {hint}）")
            prepared.append(
                {
                    "raw": raw,
                    "title": clip_str(title, 200),
                    "module": clip_str(raw.get("module"), 128),
                    "surface_code": clip_str(raw.get("surface_code"), 48),
                    "category": clip_str(raw.get("category"), 48, default="business"),
                    "content": content,
                    "req_code": str(raw.get("code") or "").strip(),
                    "trace": trace_obj,
                    "has_trace": "trace" in raw and raw.get("trace") is not None,
                    "doc_refs": canonical_refs,
                }
            )
        if errors:
            return _text({"accepted": False, "errors": errors, "unrecognized_doc_refs": unknown_all[:20]}, is_error=True)

        created_batch: list[dict[str, str]] = []
        updated_batch: list[dict[str, str]] = []
        # 同一任务的分片可能同时提炼出同一条规则。查重和写入共用一把锁，后到的分片可合并已有引用。
        with db_lock:
            with session_scope() as db2:
                existing_all = db2.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id)).all()
                by_code = {r.code: r for r in existing_all}
                by_mod_title = {
                    ((r.module or "").strip().lower(), (r.title or "").strip().lower()): r
                    for r in existing_all
                }
                for item in prepared:
                    title = item["title"]
                    mod = item["module"]
                    req_code = item["req_code"]
                    trace_obj = item["trace"]
                    existing = by_code.get(req_code) if req_code else None
                    if existing is None:
                        existing = by_mod_title.get((mod.lower(), title.lower()))
                    if existing is not None:
                        existing.title = title
                        if mod:
                            existing.module = mod
                        if item["surface_code"]:
                            existing.surface_code = item["surface_code"]
                        existing.category = item["category"]
                        existing.content = item["content"]
                        if item["has_trace"] and isinstance(trace_obj, dict):
                            existing.trace = _merge_rule_trace(existing.trace or {}, trace_obj)
                        existing.status = "active"
                        existing.version = (existing.version or 1) + 1
                        existing.updated_by = "aqa-rule-extraction"
                        db2.flush()
                        state["rules_updated"].append(existing.code)
                        state["touched_codes"].add(existing.code)
                        for ref in _resolve_doc_ref_list((existing.trace or {}).get("doc_refs"), doc_alias_map)[0]:
                            state["covered_doc_refs"].add(ref)
                        updated_batch.append({"code": existing.code, "title": existing.title, "action": "updated"})
                    else:
                        code = _next_code(db2, BusinessRuleRow, project_id, "BR")
                        row = BusinessRuleRow(
                            project_id=project_id,
                            code=code,
                            title=title,
                            module=mod,
                            surface_code=item["surface_code"],
                            category=item["category"],
                            content=item["content"],
                            trace=trace_obj if isinstance(trace_obj, dict) else {},
                            source="import",
                            updated_by="aqa-rule-extraction",
                        )
                        db2.add(row)
                        db2.flush()
                        by_code[code] = row
                        by_mod_title[(mod.lower(), title.lower())] = row
                        state["rules_created"].append(code)
                        state["touched_codes"].add(code)
                        for ref in _resolve_doc_ref_list((row.trace or {}).get("doc_refs"), doc_alias_map)[0]:
                            state["covered_doc_refs"].add(ref)
                        created_batch.append({"code": code, "title": title, "action": "created"})
            for s in created_batch:
                emit_task_event(task_id, "rule_created", f"{event_prefix}沉淀规则 {s['code']}: {s['title']}")
            for s in updated_batch:
                emit_task_event(task_id, "rule_updated", f"{event_prefix}更新规则 {s['code']}: {s['title']}")
        covered_scope = [r for r in scope_doc_refs if r in state["covered_doc_refs"]]
        remaining_docs = [
            {
                "doc_ref": docs_by_ref[r]["doc_ref"],
                "title": docs_by_ref[r]["title"],
                "category": docs_by_ref[r]["category"],
            }
            for r in scope_doc_refs
            if r in docs_by_ref and r not in state["covered_doc_refs"]
        ]
        return _text(
            {
                "saved": created_batch + updated_batch,
                "created": created_batch,
                "updated": updated_batch,
                "count": len(created_batch) + len(updated_batch),
                "scope_docs_total": len(scope_doc_refs),
                "scope_docs_covered": len(covered_scope),
                "uncovered_docs": remaining_docs,
                "unrecognized_doc_refs": unknown_all[:20],
            }
        )

    @tool(
        "save_business_rules",
        f"{scope_label}：批量沉淀或增量更新项目业务规则（支持传 code 或按 module+title 自动去重/合并溯源），校验 trace 并返回本批未覆盖文档。",
        {"type": "object", "properties": {"rules": {"type": "array", "maxItems": 30, "items": _RULE_ITEM_SCHEMA}}, "required": ["rules"]},
    )
    async def save_rules_batch_tool(args: dict[str, Any]) -> dict[str, Any]:
        return await _save_rule_items(list(args.get("rules") or []))

    @tool(
        "create_business_rule",
        f"{scope_label}：沉淀或更新单条项目业务规则（多条优先使用 save_business_rules 批量提交）。",
        _RULE_ITEM_SCHEMA,
    )
    async def create_rule_tool(args: dict[str, Any]) -> dict[str, Any]:
        return await _save_rule_items([args])

    return save_rules_batch_tool, create_rule_tool


def _make_surface_contracts_tool(
    *,
    task_id: str,
    project_id: str,
    event_prefix: str,
    db_lock: threading.Lock,
    contracts_saved: list[str],
) -> Any:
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
        with db_lock, session_scope() as db2:
            existing_contracts = db2.scalars(
                select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)
            ).all()
            by_name = {(c.name or "").strip().lower(): c for c in existing_contracts}
            by_pair = {(c.source_surface, c.target_surface): c for c in existing_contracts}
            for item in items:
                cname = clip_str(item["name"], 128)
                src_s = clip_str(item["source_surface"], 48)
                tgt_s = clip_str(item["target_surface"], 48)
                existing = by_name.get(cname.lower()) or by_pair.get((src_s, tgt_s))
                if existing is not None:
                    existing.name = cname
                    existing.source_surface = src_s
                    existing.target_surface = tgt_s
                    existing.shared_apis = list(item.get("shared_apis") or existing.shared_apis or [])
                    existing.shared_tables = list(item.get("shared_tables") or existing.shared_tables or [])
                    existing.description = str(item.get("description") or existing.description or "")
                    db2.flush()
                    if existing.name not in contracts_saved:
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
                    if row.name not in contracts_saved:
                        contracts_saved.append(row.name)
                    saved_list.append({"id": row.id, "name": row.name, "action": "created"})
        for item in saved_list:
            emit_task_event(task_id, "contract_saved", f"{event_prefix}沉淀多端契约：{item['name']}（{item['action']}）")
        return _text({"saved": saved_list, "count": len(saved_list)})

    return save_surface_contracts_tool


def _compute_rule_extraction_coverage(
    project_id: str,
    docs_scope: list[dict[str, Any]],
    rule_codes: list[str],
    doc_alias_map: dict[str, str],
    *,
    mode: str = "rules_kb_sharded",
) -> dict[str, Any]:
    codes = list(dict.fromkeys(str(c) for c in rule_codes if str(c).strip()))
    covered_docs: set[str] = set()
    unknown_docs: set[str] = set()
    rules_with_doc_refs = 0
    active_total = 0
    with session_scope() as db:
        active_total = int(
            db.scalar(
                select(func.count())
                .select_from(BusinessRuleRow)
                .where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")
            )
            or 0
        )
        # 项目活跃规则总数只作背景统计，本轮文档覆盖只看这次新增或更新的规则。
        if codes:
            rows = db.scalars(
                select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.code.in_(codes))
            ).all()
            for r in rows:
                trace = r.trace if isinstance(r.trace, dict) else {}
                canonical, unknown = _resolve_doc_ref_list(trace.get("doc_refs"), doc_alias_map)
                if canonical:
                    rules_with_doc_refs += 1
                covered_docs.update(canonical)
                unknown_docs.update(unknown)
    known_refs = {d["doc_ref"] for d in docs_scope}
    covered_known = covered_docs & known_refs
    uncovered_docs = [
        {"id": d["id"], "title": d["title"], "category": d["category"], "doc_ref": d["doc_ref"]}
        for d in docs_scope
        if d["doc_ref"] not in covered_known
    ]
    return {
        "mode": mode,
        "docs_total": len(docs_scope),
        "docs_covered": len(covered_known),
        "docs_coverage_rate": round(len(covered_known) / len(docs_scope), 4) if docs_scope else 0.0,
        "docs_coverage_percent": _pct(len(covered_known), len(docs_scope)),
        "uncovered_docs": uncovered_docs,
        "rules_total": active_total,
        "rules_created": 0,
        "rules_updated": 0,
        "rules_touched": len(codes),
        "rules_with_doc_refs": rules_with_doc_refs,
        "uncovered_rules": [],
        "unrecognized_doc_refs": sorted(unknown_docs)[:80],
    }

async def _run_kb_sharded_rule_extraction(
    *,
    task_id: str,
    project_id: str,
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    alias: str,
    model: str | None,
    docs_scope: list[dict[str, Any]],
    all_docs: list[dict[str, Any]],
    scanned_docs: list[str],
    existing_repo_paths: list[Path],
    settings: RuntimeSettings,
    version_id: str | None = None,
) -> None:
    docs_by_ref = {d["doc_ref"]: d for d in all_docs}
    doc_alias_map = _build_knowledge_doc_alias_map(all_docs)
    shards = _plan_knowledge_doc_shards(docs_scope)
    shards_total = len(shards)
    emit_task_event(
        task_id,
        "kb_sharding_started",
        f"业务规则提炼：知识库共 {len(docs_scope)} 份文档，已拆分为 {shards_total} 个分片（并发 {_KB_SHARD_CONCURRENCY}）执行分片提炼…",
        {
            "kind": "rules",
            "docs_total": len(docs_scope),
            "shards_total": shards_total,
            "shard_doc_counts": [len(s["docs"]) for s in shards],
        },
    )
    state: dict[str, Any] = {
        "rules_created": [],
        "rules_updated": [],
        "touched_codes": set(),
        "covered_doc_refs": set(),
    }
    contracts_saved: list[str] = []
    spec_conflicts: list[dict[str, Any]] = []
    db_lock = threading.Lock()
    shard_errors: list[str] = []
    shard_stats: dict[int, dict[str, Any]] = {}
    agent_runs: list[tuple[str, AgentResult]] = []
    shared_meta: dict[str, Any] = {"final_manifest": None}
    shard_sem = asyncio.Semaphore(_KB_SHARD_CONCURRENCY)

    async def _run_one_shard(shard: dict[str, Any]) -> None:
        s_idx = int(shard["shard_index"])
        s_label = str(shard["label"])
        s_docs = list(shard["docs"])
        prefix = f"[规则分片 {s_idx}/{shards_total}] "
        res: AgentResult | None = None
        try:
            emit_task_event(
                task_id,
                "kb_shard_started",
                f"{prefix}开始提炼（{len(s_docs)} 份文档：{s_label}）…",
                {"kind": "rules", "shard_index": s_idx, "shards_total": shards_total, "label": s_label, "doc_count": len(s_docs)},
            )
            extra_files = {
                "kb_rule_shard.json": {
                    "shard_index": s_idx,
                    "shards_total": shards_total,
                    "label": s_label,
                    "knowledge_docs": [
                        {"doc_ref": d["doc_ref"], "title": d["title"], "category": d["category"], "chars": d["chars"]}
                        for d in s_docs
                    ],
                }
            }
            ctx_s, hook_s, base_tools_s, roots_s = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=f"{task_id}-rk{s_idx:02d}",
                task_id=task_id,
                workflow="rule_extraction",
                version_id=version_id,
                model=alias,
                extra_files=extra_files,
                batch_context=shard_context,
                spec_conflicts=spec_conflicts,
            )
            save_tool_s, create_tool_s = _make_rule_save_tools(
                task_id=task_id,
                project_id=project_id,
                alias=alias,
                existing_repo_paths=existing_repo_paths,
                ctx_state_ref=ctx_s,
                db_lock=db_lock,
                scope_label=f"业务规则分片{s_idx}/{shards_total}",
                event_prefix=prefix,
                scope_doc_refs=list(shard["doc_refs"]),
                anchor_mode="doc_optional",
                doc_alias_map=doc_alias_map,
                docs_by_ref=docs_by_ref,
                state=state,
            )
            contract_tool_s = _make_surface_contracts_tool(
                task_id=task_id,
                project_id=project_id,
                event_prefix=prefix,
                db_lock=db_lock,
                contracts_saved=contracts_saved,
            )
            doc_lines = "\n".join(
                f"- `{d['doc_ref']}` — [{d['category']}] {d['title']}（{d['chars']} 字符）" for d in s_docs
            )
            shard_prompt = f"""# 业务规则分片提炼（分片 {s_idx}/{shards_total}：{s_label}）
项目：{cfg.name}（{project_id}）

## 本分片必须逐份覆盖的知识库文档（共 {len(s_docs)} 份，全量无截断挂载在 `.aqa-context/knowledge/`）
{doc_lines}

## 任务要求（无数量上限，追求全面与精准）
1. **逐份精读上方列出的 {len(s_docs)} 份文档**，并结合 `.aqa-context/INDEX.md`、`.aqa-context/code_map/`（接口/权限注解/DTO/前端路由）、`.aqa-context/db/`（DDL、状态枚举、字典表）、`.aqa-context/rules/all_rules.md`（已有规则，避免重复创建）提炼业务规则；
2. 规则覆盖：权限控制、计算口径、状态流转、参数校验、并发/幂等约束、跨端协同、安全隔离；不要为凑数重复已有规则；
3. 每条规则必须带真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`）；**优先在 `trace.doc_refs` 引用本分片文档完整路径**（如 `{s_docs[0]['doc_ref'] if s_docs else '.aqa-context/knowledge/001_doc.md'}`）；
4. 若需修订已有规则，传原 `code`（如 `BR-0001`）或相同 `module`+`title` 执行增量更新，平台会合并保留已有溯源；
5. 调用 `mcp__aqa__save_business_rules` 批量保存（单批最多 30 条）；工具返回 `uncovered_docs` 时请继续补全本分片文档，直至为空；
6. 若发现多端共享接口/共享库表/同步约束，可调用 `mcp__aqa__save_surface_contracts`；若发现需求/源码冲突或缺失鉴权，调用 `mcp__aqa__report_spec_conflict`。
"""
            task_s = AgentTask(
                workflow="rule_extraction",
                project=cfg,
                model=alias,
                task_id=f"{task_id}-rk{s_idx:02d}",
                prompt=shard_prompt,
                label=f"业务规则分片{s_idx}/{shards_total}",
                system_append=_compose_workflow_system_append(
                    "你是资深业务架构与质量保障专家。请充分利用 .aqa-context/ 全量挂载资料，针对本分片文档建立全面、精准、可溯源且无重复的项目业务规则。"
                ),
                builtin_tools=ALL_BUILTIN_TOOLS,
                mcp_tools=[*base_tools_s, save_tool_s, create_tool_s, contract_tool_s],
                skills=[],
                max_turns=max(40, min(settings.max_turns_rule_extraction, _RULE_SHARD_DESIGN_MAX_TURNS)),
                extra_read_roots=roots_s,
                prepare_workdir_hook=hook_s,
                on_event=lambda k, m, d, _i=s_idx, _p=prefix: emit_task_event(
                    task_id, k, f"{_p}{m}", {**(d or {}), "kb_shard_index": _i}
                ),
            )
            async with shard_sem:
                res = await _agent_runner.run_agent(task_s, settings)
        except Exception as exc:  # noqa: BLE001
            with db_lock:
                shard_errors.append(f"规则分片{s_idx}({s_label}): {type(exc).__name__}: {exc}")
            shard_stats[s_idx] = {
                "index": s_idx,
                "label": s_label,
                "doc_count": len(s_docs),
                "doc_refs": list(shard["doc_refs"]),
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
            emit_task_event(
                task_id,
                "kb_shard_completed",
                f"{prefix}分片执行失败：{type(exc).__name__}: {str(exc)[:160]}",
                {"kind": "rules", "shard_index": s_idx, "status": "failed"},
            )
            return
        manifest = ctx_s.get("manifest")
        err_txt = "; ".join(res.errors) if res and res.errors else ""
        with db_lock:
            if res is not None:
                agent_runs.append((f"业务规则分片{s_idx}/{shards_total}", res))
            if manifest and shared_meta.get("final_manifest") is None:
                shared_meta["final_manifest"] = manifest
            if res is not None and res.status not in ("completed", "max_turns"):
                shard_errors.append(f"规则分片{s_idx}({s_label}): {err_txt or res.status}")
        shard_status = "completed" if res is not None and res.status == "completed" else ("partial" if res is not None and res.status == "max_turns" else "failed")
        shard_stats[s_idx] = {
            "index": s_idx,
            "label": s_label,
            "doc_count": len(s_docs),
            "doc_refs": list(shard["doc_refs"]),
            "status": shard_status,
            "error": err_txt if shard_status != "completed" else "",
        }
        emit_task_event(
            task_id,
            "kb_shard_completed",
            f"{prefix}完成（状态 {shard_status}，累计新增规则 {len(set(state['rules_created']))} 条、更新 {len(set(state['rules_updated']))} 条）",
            {
                "kind": "rules",
                "shard_index": s_idx,
                "shards_total": shards_total,
                "label": s_label,
                "status": shard_status,
                "doc_count": len(s_docs),
            },
        )

    with tempfile.TemporaryDirectory(prefix="aqa-kb-") as tmp:
        shard_context = BatchContext(Path(tmp), project_id, version_id, None)
        await asyncio.gather(*(_run_one_shard(sh) for sh in shards))

    def _coverage_now() -> dict[str, Any]:
        touched = list(dict.fromkeys([*state["rules_created"], *state["rules_updated"]]))
        cov = _compute_rule_extraction_coverage(project_id, docs_scope, touched, doc_alias_map, mode="rules_kb_sharded")
        cov["rules_created"] = len(set(state["rules_created"]))
        cov["rules_updated"] = len(set(state["rules_updated"]))
        cov["shards_total"] = shards_total
        return cov

    coverage_before_gap = _coverage_now()
    emit_task_event(
        task_id,
        "kb_coverage_updated",
        f"规则分片阶段完成：新增 {coverage_before_gap['rules_created']} 条、更新 {coverage_before_gap['rules_updated']} 条；文档覆盖率 {coverage_before_gap['docs_covered']}/{coverage_before_gap['docs_total']}",
        {
            "kind": "rules",
            "stage": "after_shards",
            "docs_covered": coverage_before_gap["docs_covered"],
            "docs_total": coverage_before_gap["docs_total"],
            "rules_created": coverage_before_gap["rules_created"],
            "rules_updated": coverage_before_gap["rules_updated"],
        },
    )

    gap_rounds_run = 0
    gap_added_rules = 0
    current_cov = coverage_before_gap
    for round_idx in range(1, _RULE_GAP_FILL_MAX_ROUNDS + 1):
        uncovered_docs_meta = [
            docs_by_ref[d["doc_ref"]]
            for d in (current_cov.get("uncovered_docs") or [])
            if d.get("doc_ref") in docs_by_ref
        ]
        if not uncovered_docs_meta:
            break
        gap_rounds_run = round_idx
        doc_chunks = [
            uncovered_docs_meta[i : i + _KB_SHARD_TARGET_DOCS]
            for i in range(0, len(uncovered_docs_meta), _KB_SHARD_TARGET_DOCS)
        ]
        emit_task_event(
            task_id,
            "kb_gap_fill_started",
            f"规则提炼第 {round_idx}/{_RULE_GAP_FILL_MAX_ROUNDS} 轮自动补漏：仍有 {len(uncovered_docs_meta)} 份文档未被规则 doc_refs 覆盖，拆为 {len(doc_chunks)} 个子任务…",
            {"kind": "rules", "round": round_idx, "max_rounds": _RULE_GAP_FILL_MAX_ROUNDS, "uncovered_docs": len(uncovered_docs_meta), "batches": len(doc_chunks)},
        )
        touched_before = len(state["touched_codes"])
        gap_sem = asyncio.Semaphore(_KB_SHARD_CONCURRENCY)
        round_errors: list[str] = []

        async def _run_one_gap(
            batch_idx: int,
            docs_batch: list[dict[str, Any]],
            *,
            round_idx: int = round_idx,
            doc_chunks: list[list[dict[str, Any]]] = doc_chunks,
            current_cov: dict[str, Any] = current_cov,
            gap_sem: asyncio.Semaphore = gap_sem,
            round_errors: list[str] = round_errors,
        ) -> None:
            scope_doc_refs = [d["doc_ref"] for d in docs_batch]
            sub_id = f"{task_id}-rgap-r{round_idx}-b{batch_idx}"
            prefix = f"[规则补漏 R{round_idx}/{_RULE_GAP_FILL_MAX_ROUNDS}·{batch_idx}/{len(doc_chunks)}] "
            try:
                ctx_g, hook_g, base_tools_g, roots_g = _make_context_setup(
                    project_id=project_id,
                    cfg=cfg,
                    extra_env=extra_env,
                    sub_task_id=sub_id,
                    task_id=task_id,
                    workflow="rule_extraction",
                    version_id=version_id,
                    model=alias,
                    extra_files={
                        "kb_rule_gap.json": {
                            "round": round_idx,
                            "batch_index": batch_idx,
                            "uncovered_docs": [
                                {"doc_ref": d["doc_ref"], "title": d["title"], "category": d["category"], "chars": d["chars"]}
                                for d in docs_batch
                            ],
                        }
                    },
                    spec_conflicts=spec_conflicts,
                )
                save_tool_g, create_tool_g = _make_rule_save_tools(
                    task_id=task_id,
                    project_id=project_id,
                    alias=alias,
                    existing_repo_paths=existing_repo_paths,
                    ctx_state_ref=ctx_g,
                    db_lock=db_lock,
                    scope_label=f"规则补漏R{round_idx}·批次{batch_idx}",
                    event_prefix=prefix,
                    scope_doc_refs=scope_doc_refs,
                    anchor_mode="doc_required",
                    doc_alias_map=doc_alias_map,
                    docs_by_ref=docs_by_ref,
                    state=state,
                )
                doc_lines = "\n".join(
                    f"- `{d['doc_ref']}` — [{d['category']}] {d['title']}（{d['chars']} 字符）" for d in docs_batch
                )
                gap_prompt = f"""# 业务规则覆盖率自动补漏（第 {round_idx} 轮 · 批次 {batch_idx}/{len(doc_chunks)}）
项目：{cfg.name}（{project_id}）
上一轮文档覆盖率：{current_cov.get('docs_covered')}/{current_cov.get('docs_total')}。本批次请只聚焦以下尚未被任何规则 `trace.doc_refs` 覆盖的文档：

{doc_lines}

## 补漏硬性要求
1. 逐份精读上述文档（位于 `.aqa-context/knowledge/`），结合 `.aqa-context/code_map/`、`.aqa-context/db/` 与 `.aqa-context/rules/all_rules.md` 提炼真实业务规则；
2. 每条规则必须填写真实 `trace.doc_refs`，且**至少包含本批次一份待补漏文档的完整路径**（如 `{scope_doc_refs[0]}`）；
3. 已有规则请传原 `code` 或相同 `module`+`title` 增量更新，避免重复；调用 `mcp__aqa__save_business_rules` 批量保存，并检查返回的 `uncovered_docs`，持续补齐直至为空（若确实无法继续产出新规则，请说明原因结束）。
"""
                task_g = AgentTask(
                    workflow="rule_extraction",
                    project=cfg,
                    model=alias,
                    task_id=sub_id,
                    prompt=gap_prompt,
                    label=f"规则补漏·R{round_idx}·批次{batch_idx}",
                    system_append=_compose_workflow_system_append(
                        "你是资深业务架构与质量保障专家，正在执行知识库文档覆盖率自动补漏，请针对未覆盖文档补齐可溯源业务规则。"
                    ),
                    builtin_tools=ALL_BUILTIN_TOOLS,
                    mcp_tools=[*base_tools_g, save_tool_g, create_tool_g],
                    skills=[],
                    max_turns=max(20, min(settings.max_turns_rule_extraction, _RULE_GAP_DESIGN_MAX_TURNS)),
                    extra_read_roots=roots_g,
                    prepare_workdir_hook=hook_g,
                    on_event=lambda k, m, d, _p=prefix: emit_task_event(task_id, k, f"{_p}{m}", {**(d or {}), "kind": "rules"}),
                )
                async with gap_sem:
                    res_g = await _agent_runner.run_agent(task_g, settings)
                if res_g is not None:
                    agent_runs.append((f"规则补漏R{round_idx}·批次{batch_idx}", res_g))
                    if res_g.status not in ("completed", "max_turns") and res_g.errors:
                        round_errors.append(f"规则补漏R{round_idx}·批次{batch_idx}: {'; '.join(res_g.errors)[:160]}")
                manifest_g = ctx_g.get("manifest")
                if manifest_g and shared_meta.get("final_manifest") is None:
                    shared_meta["final_manifest"] = manifest_g
                emit_task_event(
                    task_id,
                    "kb_gap_fill_completed",
                    f"{prefix}补漏完成（状态 {res_g.status if res_g else 'error'}）",
                    {"kind": "rules", "round": round_idx, "batch_index": batch_idx, "status": res_g.status if res_g else "error"},
                )
            except Exception as exc:  # noqa: BLE001
                msg = f"规则补漏R{round_idx}·批次{batch_idx}: {type(exc).__name__}: {exc}"
                round_errors.append(msg)
                emit_task_event(task_id, "kb_gap_fill_completed", f"{prefix}失败：{type(exc).__name__}: {str(exc)[:160]}", {"kind": "rules", "round": round_idx, "batch_index": batch_idx, "status": "failed"})

        await asyncio.gather(*(_run_one_gap(i, b) for i, b in enumerate(doc_chunks, start=1)))
        shard_errors.extend(round_errors)
        added_now = len(state["touched_codes"]) - touched_before
        gap_added_rules += added_now
        current_cov = _coverage_now()
        emit_task_event(
            task_id,
            "kb_gap_fill_round_completed",
            f"规则补漏第 {round_idx} 轮完成：新增/更新规则 {added_now} 条；当前文档覆盖率 {current_cov['docs_covered']}/{current_cov['docs_total']}",
            {
                "kind": "rules",
                "round": round_idx,
                "added_rules": added_now,
                "docs_covered": current_cov["docs_covered"],
                "docs_total": current_cov["docs_total"],
            },
        )
        if added_now <= 0:
            break

    # 同一规则可能跨分片多次更新。按编号去重后再从库中读取合并后的引用，避免重复计数。
    created_unique = list(dict.fromkeys(state["rules_created"]))
    updated_unique = list(dict.fromkeys(state["rules_updated"]))
    touched_codes = list(dict.fromkeys([*created_unique, *updated_unique]))
    final_cov = _compute_rule_extraction_coverage(
        project_id, docs_scope, touched_codes, doc_alias_map, mode="rules_kb_sharded"
    )
    final_cov["rules_created"] = len(created_unique)
    final_cov["rules_updated"] = len(updated_unique)
    final_cov["gap_fill_rounds"] = gap_rounds_run
    final_cov["gap_fill_added_rules"] = gap_added_rules
    final_cov["shards_total"] = shards_total
    final_cov["dedupe_merged_rule_updates"] = max(0, len(state["rules_updated"]) - len(updated_unique))

    shard_list = [shard_stats[k] for k in sorted(shard_stats)]
    any_agent_ok = any(r.status in ("completed", "max_turns") for _, r in agent_runs)
    final_status = "completed" if (bool(touched_codes) or any_agent_ok) and not (not touched_codes and shard_errors and not any_agent_ok) else "failed"
    if final_status == "failed" and not shard_errors:
        shard_errors.append("各分片未沉淀任何规则")
    err_text = "" if final_status == "completed" else "; ".join(shard_errors)[:800]
    note = (
        f"已按 {shards_total} 个知识库分片提炼业务规则：新增 {len(created_unique)} 条、更新 {len(updated_unique)} 条；"
        f"文档覆盖 {final_cov['docs_covered']}/{final_cov['docs_total']}（{final_cov['docs_coverage_percent']}%）"
    )
    final_manifest = shared_meta.get("final_manifest")
    result_payload: dict[str, Any] = {
        "scanned_docs": scanned_docs,
        "rules_created": created_unique,
        "rules_updated": updated_unique,
        "contracts_saved": list(dict.fromkeys(contracts_saved)),
        "spec_conflicts": spec_conflicts,
        "coverage": final_cov,
        "coverage_before_gap_fill": coverage_before_gap,
        "sharding": {
            "enabled": True,
            "mode": "kb_docs_rule",
            "docs_total": len(docs_scope),
            "shards_total": shards_total,
            "shards": shard_list,
            "gap_fill_rounds": gap_rounds_run,
            "gap_fill_added_rules": gap_added_rules,
        },
        "shard_errors": shard_errors,
        "agent_status": "completed" if any_agent_ok else "error",
        "agent_telemetry": _build_agent_telemetry(agent_runs, [], context_manifest=final_manifest),
        **({"note": note} if note else {}),
    }
    emit_task_event(
        task_id,
        "kb_coverage_completed",
        f"业务规则分片提炼完成：新增 {len(created_unique)} 条、更新 {len(updated_unique)} 条；文档覆盖率 {final_cov['docs_covered']}/{final_cov['docs_total']}（{final_cov['docs_coverage_percent']}%）",
        {
            "kind": "rules",
            "rules_created": len(created_unique),
            "rules_updated": len(updated_unique),
            "coverage": {
                "docs_covered": final_cov["docs_covered"],
                "docs_total": final_cov["docs_total"],
                "uncovered_docs": len(final_cov["uncovered_docs"]),
            },
        },
    )
    _finish_task(task_id, final_status, result_payload, error=err_text)


_KB_SHARD_TRIGGER_DOCS = 12
_KB_SHARD_TARGET_DOCS = 10
_KB_SHARD_MIN_COUNT = 6
_KB_SHARD_MAX_COUNT = 10
_KB_SHARD_CONCURRENCY = 4
_KB_SHARD_DESIGN_MAX_TURNS = 90
_KB_SHARD_CRITIC_MAX_TURNS = 80
_KB_GAP_FILL_MAX_ROUNDS = 2
_KB_GAP_RULE_BATCH_SIZE = 15
_KB_GAP_DESIGN_MAX_TURNS = 60

_KB_CATEGORY_LABELS = {
    "history_req": "历史需求",
    "history_case": "历史用例",
    "history_defect": "历史缺陷",
    "code_scan": "代码扫描",
    "prototype": "原型",
    "design": "设计",
    "domain": "领域知识",
}


def _normalize_doc_ref_key(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return ""
    s = s.split("#", 1)[0].split("?", 1)[0].strip()
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    low = s.lower()
    if low.startswith(".aqa-context/"):
        s = s[len(".aqa-context/"):]
    elif low.startswith("aqa-context/"):
        s = s[len("aqa-context/"):]
    while s.lower().startswith("knowledge/"):
        s = s[len("knowledge/"):]
    return s.strip("/").lower()


def _catalog_knowledge_docs(rows: list[Any]) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for idx, k in enumerate(rows, start=1):
        title = str(getattr(k, "title", "") or "").strip()
        category = str(getattr(k, "category", "") or "domain")
        content = str(getattr(k, "content_md", "") or "")
        filename = knowledge_doc_filename(idx, title)
        catalog.append(
            {
                "id": str(getattr(k, "id", "") or ""),
                "title": title,
                "category": category,
                "chars": len(content),
                "source_file": str(getattr(k, "source_file", "") or ""),
                "filename": filename,
                "doc_ref": f".aqa-context/knowledge/{filename}",
            }
        )
    return catalog


def _catalog_active_rules(rules: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rules:
        out.append(
            {
                "id": str(getattr(r, "id", "") or ""),
                "code": str(getattr(r, "code", "") or ""),
                "title": str(getattr(r, "title", "") or ""),
                "module": str(getattr(r, "module", "") or ""),
                "category": str(getattr(r, "category", "") or "business"),
                "content": str(getattr(r, "content", "") or ""),
            }
        )
    return out


def _build_knowledge_doc_alias_map(docs: list[dict[str, Any]]) -> dict[str, str]:
    alias: dict[str, str] = {}

    def _add(tok: Any, canonical: str) -> None:
        key = _normalize_doc_ref_key(str(tok or ""))
        # 文件名或标题重名时保留目录中首个匹配项，完整 doc_ref 才能明确指向具体文档。
        if key and key not in alias:
            alias[key] = canonical

    for d in docs:
        canonical = d["doc_ref"]
        for tok in (canonical, d.get("filename"), d.get("title"), d.get("id")):
            _add(tok, canonical)
        fname = str(d.get("filename") or "")
        if fname.endswith(".md"):
            _add(fname[:-3], canonical)
        src = str(d.get("source_file") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if src:
            _add(src, canonical)
            _add(Path(src).stem, canonical)
    return alias


def _resolve_doc_ref(raw: Any, alias_map: dict[str, str]) -> str | None:
    key = _normalize_doc_ref_key(str(raw or ""))
    if not key:
        return None
    if key in alias_map:
        return alias_map[key]
    if key.endswith(".md") and key[:-3] in alias_map:
        return alias_map[key[:-3]]
    if "/" in key:
        base = key.rsplit("/", 1)[-1]
        if base in alias_map:
            return alias_map[base]
        if base.endswith(".md") and base[:-3] in alias_map:
            return alias_map[base[:-3]]
    return None


def _resolve_doc_ref_list(raw_refs: Any, alias_map: dict[str, str]) -> tuple[list[str], list[str]]:
    if isinstance(raw_refs, str):
        items = [raw_refs]
    elif isinstance(raw_refs, list):
        items = [str(x) for x in raw_refs if x is not None]
    else:
        items = []
    canonical: list[str] = []
    unknown: list[str] = []
    for tok in items:
        s = str(tok or "").strip()
        if not s:
            continue
        resolved = _resolve_doc_ref(s, alias_map)
        if resolved:
            if resolved not in canonical:
                canonical.append(resolved)
        elif s not in unknown:
            unknown.append(s)
    return canonical, unknown


def _should_shard_knowledge_docs(docs: list[dict[str, Any]]) -> bool:
    return len(docs) >= _KB_SHARD_TRIGGER_DOCS


def _plan_knowledge_doc_shards(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not docs:
        return []
    total = len(docs)
    shard_count = max(1, (total + _KB_SHARD_TARGET_DOCS - 1) // _KB_SHARD_TARGET_DOCS)
    if total >= 48:
        shard_count = max(_KB_SHARD_MIN_COUNT, shard_count)
    shard_count = max(1, min(_KB_SHARD_MAX_COUNT, total, shard_count))

    # 按类别聚拢后轮流分发，让同类文档分散到各片。片内再恢复原目录顺序，方便对照引用。
    cat_order: dict[str, int] = {}
    for d in docs:
        c = str(d.get("category") or "domain")
        if c not in cat_order:
            cat_order[c] = len(cat_order)
    indexed = list(enumerate(docs))
    indexed.sort(key=lambda pair: (cat_order.get(str(pair[1].get("category") or "domain"), 999), pair[0]))
    pos = {str(d.get("id") or d.get("doc_ref")): i for i, d in enumerate(docs)}
    buckets: list[list[dict[str, Any]]] = [[] for _ in range(shard_count)]
    for i, (_, d) in enumerate(indexed):
        buckets[i % shard_count].append(d)
    shards: list[dict[str, Any]] = []
    for s_idx, bucket in enumerate(buckets, start=1):
        bucket.sort(key=lambda d: pos.get(str(d.get("id") or d.get("doc_ref")), 0))
        cat_counts: dict[str, int] = {}
        for d in bucket:
            lbl = _KB_CATEGORY_LABELS.get(str(d.get("category") or ""), str(d.get("category") or "其他"))
            cat_counts[lbl] = cat_counts.get(lbl, 0) + 1
        summary = "、".join(f"{k}{v}" for k, v in cat_counts.items()) or "混合"
        shards.append(
            {
                "shard_index": s_idx,
                "label": f"分片{s_idx}（{summary}）",
                "docs": bucket,
                "doc_refs": [d["doc_ref"] for d in bucket],
            }
        )
    return shards


def _norm_dedup_text(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    return re.sub(r"[\s\-_/\\:：,，.。()（）\[\]【】{}<>《》'\"“”‘’]+", "", s)


def _case_title_dedup_key(title: Any) -> str:
    return _norm_dedup_text(title)


def _case_content_dedup_key(module: Any, steps: Any, expectations: Any) -> str:
    step_texts = [str(s or "") for s in (steps or [])] if isinstance(steps, list) else [str(steps or "")]
    exp_texts: list[str] = []
    if isinstance(expectations, list):
        for e in expectations:
            if isinstance(e, dict):
                kvs = ",".join(str(x) for x in (e.get("key_values") or [])) if isinstance(e.get("key_values"), list) else str(e.get("key_values") or "")
                exp_texts.append(f"{e.get('check', '')}:{e.get('text', '')}:{kvs}")
            else:
                exp_texts.append(str(e))
    raw = "|".join([str(module or ""), *step_texts, *exp_texts])
    return hashlib.sha1(_norm_dedup_text(raw).encode("utf-8")).hexdigest()


def _init_kb_dedupe_state(project_id: str, version_id: str) -> dict[str, Any]:
    existing_title: set[str] = set()
    existing_content: set[str] = set()
    with session_scope() as db:
        rows = db.scalars(
            select(TestCaseRow).where(
                TestCaseRow.project_id == project_id,
                TestCaseRow.version_id == version_id,
                TestCaseRow.status.notin_(("rejected", "deprecated")),
            )
        ).all()
        for c in rows:
            existing_title.add(_case_title_dedup_key(c.title))
            existing_content.add(_case_content_dedup_key(c.module, c.steps or [], c.expectations or []))
    return {
        "existing_title_keys": existing_title,
        "existing_content_keys": existing_content,
        "by_title": {},
        "by_content": {},
        "case_codes": {},
        "skipped": [],
        "merged": [],
    }


def _build_rule_alias_map(rules_meta: list[dict[str, Any]]) -> dict[str, str]:
    alias: dict[str, str] = {}
    for r in rules_meta:
        rid = r["id"]
        code = r["code"]
        alias[rid] = rid
        alias[rid.lower()] = rid
        if code:
            alias[code] = rid
            alias[code.upper()] = rid
            norm = normalize_business_rule_code(code)
            if norm:
                alias[norm] = rid
                alias[norm.upper()] = rid
    return alias


def _resolve_rule_token(raw: Any, rule_alias: dict[str, str]) -> str | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s in rule_alias:
        return rule_alias[s]
    if s.upper() in rule_alias:
        return rule_alias[s.upper()]
    norm = normalize_business_rule_code(s)
    if norm and norm in rule_alias:
        return rule_alias[norm]
    return None


def _collect_kb_coverage_sets(
    case_ids: list[str],
    alias_map: dict[str, str],
    rule_alias: dict[str, str],
) -> tuple[set[str], set[str], set[str], int]:
    ids = list(dict.fromkeys([str(x) for x in case_ids if str(x).strip()]))
    covered_docs: set[str] = set()
    covered_rules: set[str] = set()
    unknown_docs: set[str] = set()
    valid_cases = 0
    if not ids:
        return covered_docs, covered_rules, unknown_docs, valid_cases
    with session_scope() as db:
        rows = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(ids))).all()
        for c in rows:
            if c.status in ("rejected", "deprecated"):
                continue
            valid_cases += 1
            trace = c.trace if isinstance(c.trace, dict) else {}
            raw_refs = trace.get("doc_refs") or []
            canonical, unknown = _resolve_doc_ref_list(raw_refs, alias_map)
            covered_docs.update(canonical)
            unknown_docs.update(unknown)
            for tok in c.rule_ids or []:
                rid = _resolve_rule_token(tok, rule_alias)
                if rid:
                    covered_rules.add(rid)
    return covered_docs, covered_rules, unknown_docs, valid_cases


def _pct(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(part * 100.0 / total, 1)


def _compute_kb_coverage(
    docs: list[dict[str, Any]],
    rules_meta: list[dict[str, Any]],
    case_ids: list[str],
    alias_map: dict[str, str],
    rule_alias: dict[str, str],
) -> dict[str, Any]:
    covered_docs, covered_rules, unknown_docs, valid_cases = _collect_kb_coverage_sets(
        case_ids, alias_map, rule_alias
    )
    known_doc_refs = {d["doc_ref"] for d in docs}
    known_rule_ids = {r["id"] for r in rules_meta}
    covered_doc_refs = covered_docs & known_doc_refs
    covered_rule_ids = covered_rules & known_rule_ids
    uncovered_docs = [
        {"id": d["id"], "title": d["title"], "category": d["category"], "doc_ref": d["doc_ref"]}
        for d in docs
        if d["doc_ref"] not in covered_doc_refs
    ]
    uncovered_rules = [
        {
            "id": r["id"],
            "code": r["code"],
            "title": r["title"],
            "module": r["module"],
            "category": r["category"],
        }
        for r in rules_meta
        if r["id"] not in covered_rule_ids
    ]
    return {
        "docs_total": len(docs),
        "docs_covered": len(covered_doc_refs),
        "docs_coverage_rate": round(len(covered_doc_refs) / len(docs), 4) if docs else 0.0,
        "docs_coverage_percent": _pct(len(covered_doc_refs), len(docs)),
        "uncovered_docs": uncovered_docs,
        "rules_total": len(rules_meta),
        "rules_covered": len(covered_rule_ids),
        "rules_coverage_rate": round(len(covered_rule_ids) / len(rules_meta), 4) if rules_meta else 0.0,
        "rules_coverage_percent": _pct(len(covered_rule_ids), len(rules_meta)),
        "uncovered_rules": uncovered_rules,
        "unrecognized_doc_refs": sorted(unknown_docs)[:80],
        "valid_case_count": valid_cases,
        "case_count": len([x for x in case_ids if str(x).strip()]),
    }


def _unique_ids(*groups: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for grp in groups:
        for cid in grp or []:
            s = str(cid or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _format_rules_quick_list(rules_meta: list[dict[str, Any]]) -> str:
    lines = []
    for r in sorted(rules_meta, key=lambda x: x.get("code") or "")[:250]:
        module = r.get("module") or "-"
        category = r.get("category") or "business"
        lines.append(f"- `{r.get('code')}` [{module}/{category}] {r.get('title')}")
    return "\n".join(lines) or "- 暂无业务规则"


def _format_gap_rule_details(rules_meta: list[dict[str, Any]]) -> str:
    lines = []
    for r in rules_meta:
        content = re.sub(r"\s+", " ", str(r.get("content") or "")).strip()
        snippet = content[:320] + ("…" if len(content) > 320 else "")
        lines.append(
            f"- `{r.get('code')}` [{r.get('module') or '-'}/{r.get('category') or 'business'}] "
            f"{r.get('title')}：{snippet or '（无详细正文）'}"
        )
    return "\n".join(lines) or "- 无"


def _make_kb_case_save_tool(
    *,
    task_id: str,
    project_id: str,
    project_code: str,
    version_id: str,
    alias: str,
    ui_surfaces: list[dict[str, str]],
    rule_code_to_id: dict[str, str],
    existing_repo_paths: list[Path],
    ctx_state_ref: dict[str, Any],
    doc_alias_map: dict[str, str],
    dedupe_state: dict[str, Any],
    merge_state: dict[str, Any],
    db_lock: threading.Lock,
    scope_label: str,
    event_prefix: str,
    scope_doc_refs: list[str],
    scope_rule_ids: list[str],
    anchor_mode: str,
    docs_by_ref: dict[str, dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    created_bucket: list[str],
    default_module: str,
    default_actor: str,
) -> Any:
    scope_doc_set = set(scope_doc_refs)
    scope_rule_set = set(scope_rule_ids)
    ui_codes_low = {s["code"].lower() for s in ui_surfaces}

    @tool(
        "save_test_cases",
        (
            f"{scope_label}：批量保存测试用例（每批最多 30 条），自动校验 trace、"
            "规范 trace.doc_refs 知识库路径与 rule_codes 业务规则，并返回本批尚未覆盖的文档/规则清单。"
        ),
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
    async def save_kb_cases_tool(args: dict[str, Any]) -> dict[str, Any]:
        raw_list = list(args.get("test_cases") or [])
        if not raw_list:
            return _text({"accepted": False, "errors": ["test_cases 不能为空"]}, is_error=True)
        valid_db_tables: set[str] = ctx_state_ref.get("valid_db_tables") or set()
        prepared: list[dict[str, Any]] = []
        errors: list[str] = []
        unknown_refs_all: list[str] = []

        for idx, raw in enumerate(raw_list):
            errors.extend(check_errors(raw, f"test_cases[{idx}]"))
            title = str(raw.get("title") or "").strip()[:300]
            if not title:
                errors.append(f"test_cases[{idx}]: title 不能为空")
                continue
            trace_obj = dict(raw.get("trace") or {}) if isinstance(raw.get("trace"), dict) else {}
            raw_doc_refs = trace_obj.get("doc_refs")
            canonical_refs, unknown_refs = _resolve_doc_ref_list(raw_doc_refs, doc_alias_map)
            trace_obj["doc_refs"] = canonical_refs
            for u in unknown_refs:
                if u not in unknown_refs_all:
                    unknown_refs_all.append(u)

            errs = _validate_trace_if_needed(
                trace_obj,
                has_trace_key=True,
                repo_paths=existing_repo_paths,
                valid_db_tables=valid_db_tables,
                require_when_provided=True,
            )
            if errs:
                errors.append(f"test_cases[{idx}]({title}): {'；'.join(errs)}")

            dim = str(raw.get("dimension") or "functional").strip()
            if dim not in _VALID_DIMENSIONS:
                dim = "functional"
            prio = str(raw.get("priority") or "P1").strip().upper()
            if prio not in _VALID_PRIORITIES:
                prio = "P1"
            steps = raw.get("steps") if isinstance(raw.get("steps"), list) and raw.get("steps") else [title]
            raw_exps = raw.get("expectations")
            if not isinstance(raw_exps, list) or not raw_exps:
                errors.append(f"test_cases[{idx}]({title}): expectations 不能为空且需包含规范 E1..En 预期")
                continue
            try:
                _, norm_exps = _repair_case_expectations_in_memory(raw_exps)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"test_cases[{idx}]({title}): expectations 无法规范化：{exc}")
                continue
            r_ids = _resolve_rule_ids_from_codes(raw.get("rule_codes"), rule_code_to_id)
            covers_scope_doc = any(r in scope_doc_set for r in canonical_refs)
            covers_scope_rule = any(rid in scope_rule_set for rid in r_ids)
            # 首轮要求命中本片文档。补漏时缺口可能只剩规则，因此允许单独引用待补规则。
            if anchor_mode == "doc":
                if scope_doc_set and not covers_scope_doc:
                    hint = "、".join(f"`{x}`" for x in scope_doc_refs[:4])
                    errors.append(
                        f"test_cases[{idx}]({title}): trace.doc_refs 必须至少包含一份本分片文档的完整路径（如 {hint}）"
                    )
            elif anchor_mode == "doc_or_rule":
                if scope_doc_set and scope_rule_set and not (covers_scope_doc or covers_scope_rule):
                    errors.append(
                        f"test_cases[{idx}]({title}): 每条补漏用例必须至少覆盖一个待补漏文档（trace.doc_refs）或待补漏规则（rule_codes）"
                    )
                elif scope_doc_set and not scope_rule_set and not covers_scope_doc:
                    errors.append(
                        f"test_cases[{idx}]({title}): trace.doc_refs 必须至少包含一份待补漏文档的完整路径"
                    )
                elif scope_rule_set and not scope_doc_set and not covers_scope_rule:
                    errors.append(
                        f"test_cases[{idx}]({title}): rule_codes 必须至少引用一条待补漏业务规则编号"
                    )
            prepared.append(
                {
                    "raw": raw,
                    "title": title,
                    "module": str(raw.get("module") or default_module)[:128],
                    "dimension": dim,
                    "priority": prio,
                    "steps": steps,
                    "expectations": norm_exps,
                    "rule_ids": r_ids,
                    "trace": trace_obj,
                    "doc_refs": canonical_refs,
                }
            )

        if errors:
            return _text(
                {"accepted": False, "errors": errors, "unrecognized_doc_refs": unknown_refs_all[:30]},
                is_error=True,
            )

        saved: list[dict[str, Any]] = []
        merged: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        with db_lock, session_scope() as db2:
            batch = CaseBatch(db2, project_id, project_code)
            for item in prepared:
                raw = item["raw"]
                title = item["title"]
                canonical_refs = item["doc_refs"]
                r_ids = item["rule_ids"]
                norm_exps = item["expectations"]
                module = item["module"]
                dim = item["dimension"]
                prio = item["priority"]
                steps = item["steps"]
                trace_obj = item["trace"]

                tkey = _case_title_dedup_key(title)
                ckey = _case_content_dedup_key(module, steps, norm_exps)
                dup_id = dedupe_state["by_title"].get(tkey) or dedupe_state["by_content"].get(ckey)
                # 本轮已创建的用例可以补充追溯关系，保留原步骤和预期。
                if dup_id:
                    tc = batch.get(dup_id)
                    if tc is not None and tc.status not in ("rejected", "deprecated"):
                        old_trace = dict(tc.trace or {}) if isinstance(tc.trace, dict) else {}
                        old_refs = [str(x) for x in (old_trace.get("doc_refs") or []) if str(x).strip()]
                        added_refs = [r for r in canonical_refs if r not in old_refs]
                        if added_refs:
                            old_trace["doc_refs"] = old_refs + added_refs
                            tc.trace = old_trace
                        old_rules = [str(x) for x in (tc.rule_ids or [])]
                        added_rules = [rid for rid in r_ids if rid not in old_rules]
                        if added_rules:
                            tc.rule_ids = old_rules + added_rules
                        merged_rec = {
                            "title": title,
                            "merged_into_id": tc.id,
                            "merged_into_code": tc.code,
                            "reason": "title" if tkey in dedupe_state["by_title"] else "content",
                            "added_doc_refs": added_refs,
                            "added_rule_ids": added_rules,
                        }
                        merged.append(merged_rec)
                        dedupe_state["merged"].append({**merged_rec, "scope": scope_label})
                        merge_state["covered_doc_refs"].update(canonical_refs)
                        merge_state["covered_rule_ids"].update(r_ids)
                        continue

                # 任务开始前就存在的用例只做去重，不能把新引用算作本轮已覆盖，也不能改写历史用例。
                if tkey in dedupe_state["existing_title_keys"] or ckey in dedupe_state["existing_content_keys"]:
                    reason = "existing_case_title" if tkey in dedupe_state["existing_title_keys"] else "existing_case_content"
                    rec = {"title": title, "reason": reason}
                    skipped.append(rec)
                    dedupe_state["skipped"].append({**rec, "scope": scope_label})
                    continue

                raw_surfaces = [str(s).strip() for s in (raw.get("surfaces") or []) if str(s).strip()]
                try:
                    _, norm_exps_saved = _repair_case_expectations_in_memory(norm_exps)
                except Exception:  # noqa: BLE001
                    norm_exps_saved = norm_exps
                has_ui_exp = any(isinstance(e, dict) and e.get("check") == "ui" for e in norm_exps_saved)
                default_kinds = (
                    ["ui", "api"]
                    if (raw_surfaces and raw_surfaces[0].lower() in ui_codes_low and has_ui_exp)
                    else (["ui"] if (dim == "ux" or has_ui_exp) else ["api"])
                )
                kinds = raw.get("kinds") or default_kinds
                if not isinstance(kinds, list) or not kinds:
                    kinds = default_kinds
                actor_val = clip_str(raw.get("actor") or default_actor or "default", 64, default="default")
                actors_val = raw.get("actors") if isinstance(raw.get("actors"), list) and raw.get("actors") else [actor_val]

                row = batch.add(
                    version_id=version_id,
                    requirement_id=None,
                    title=title,
                    module=module,
                    dimension=dim,
                    priority=prio,
                    kinds=kinds,
                    surfaces=raw_surfaces,
                    actor=actor_val,
                    actors=actors_val,
                    preconditions=raw.get("preconditions") or [],
                    setup_steps=raw.get("setup_steps") or [],
                    steps=steps,
                    teardown_steps=raw.get("teardown_steps") or [],
                    expectations=norm_exps_saved,
                    rule_ids=r_ids,
                    trace=trace_obj,
                    rationale=str(raw.get("rationale") or ""),
                    status="in_review",
                    regression_kind=regression_kind(kinds, norm_exps_saved, dim),
                    created_by={
                        "task_id": task_id,
                        "workflow": "case_design",
                        "model": alias,
                        "kb_shard_scope": scope_label,
                    },
                )
                code = row.code
                dedupe_state["by_title"][tkey] = row.id
                dedupe_state["by_content"][ckey] = row.id
                dedupe_state["case_codes"][row.id] = code
                created_bucket.append(row.id)
                merge_state["covered_doc_refs"].update(canonical_refs)
                merge_state["covered_rule_ids"].update(r_ids)
                saved.append({"id": row.id, "code": code, "title": row.title, "module": module})

        scope_cov_docs = [r for r in scope_doc_refs if r in merge_state["covered_doc_refs"]]
        scope_cov_rules = [rid for rid in scope_rule_ids if rid in merge_state["covered_rule_ids"]]
        remaining_docs = [
            {
                "doc_ref": docs_by_ref[r]["doc_ref"],
                "title": docs_by_ref[r]["title"],
                "category": docs_by_ref[r]["category"],
            }
            for r in scope_doc_refs
            if r in docs_by_ref and r not in merge_state["covered_doc_refs"]
        ]
        remaining_rules = [
            {
                "id": rules_by_id[rid]["id"],
                "code": rules_by_id[rid]["code"],
                "title": rules_by_id[rid]["title"],
                "module": rules_by_id[rid].get("module", ""),
            }
            for rid in scope_rule_ids
            if rid in rules_by_id and rid not in merge_state["covered_rule_ids"]
        ]
        emit_task_event(
            task_id,
            "cases_saved",
            f"{event_prefix}已保存 {len(saved)} 条测试用例（去重合并 {len(merged)}、重复跳过 {len(skipped)}；"
            f"本批文档覆盖 {len(scope_cov_docs)}/{len(scope_doc_refs)}，规则覆盖 {len(scope_cov_rules)}/{len(scope_rule_ids)}）",
            {
                "items": saved,
                "merged_duplicates": len(merged),
                "skipped_duplicates": len(skipped),
                "scope_docs_total": len(scope_doc_refs),
                "scope_docs_covered": len(scope_cov_docs),
                "scope_rules_total": len(scope_rule_ids),
                "scope_rules_covered": len(scope_cov_rules),
            },
        )
        return _text(
            {
                "accepted": True,
                "saved": saved,
                "merged_duplicates": merged[:20],
                "skipped_duplicates": skipped[:20],
                "unrecognized_doc_refs": unknown_refs_all[:20],
                "scope_docs_total": len(scope_doc_refs),
                "scope_docs_covered": len(scope_cov_docs),
                "uncovered_docs": remaining_docs,
                "scope_rules_total": len(scope_rule_ids),
                "scope_rules_covered": len(scope_cov_rules),
                "uncovered_rules": remaining_rules,
            }
        )

    return save_kb_cases_tool


async def _run_kb_shard_critic(
    *,
    task_id: str,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    critic_alias: str,
    project_code: str,
    cl_items: list[dict[str, Any]],
    cl_prompt: str,
    cl_id_resolved: str | None,
    rule_code_to_id: dict[str, str],
    default_module: str,
    default_actor: str,
    existing_repo_paths: list[Path],
    ui_surfaces: list[dict[str, str]],
    spec_conflicts: list[dict[str, Any]],
    shard_index: int,
    shards_total: int,
    shard_label: str,
    shard_docs: list[dict[str, Any]],
    uncovered_doc_refs: list[str],
    case_ids: list[str],
    review_saved: dict[str, Any],
    db_lock: asyncio.Lock,
    batch_context: BatchContext,
    settings: RuntimeSettings,
) -> tuple[AgentResult | None, dict[str, Any] | None]:
    if not case_ids:
        return None, None
    cases_payload: list[dict[str, Any]] = []
    with session_scope() as db:
        cases = db.scalars(
            select(TestCaseRow)
            .where(
                TestCaseRow.project_id == project_id,
                TestCaseRow.version_id == version_id,
                TestCaseRow.id.in_(list(case_ids)),
                TestCaseRow.status.notin_(("rejected", "deprecated")),
            )
            .order_by(TestCaseRow.code)
        ).all()
        for c in cases:
            try:
                tp_c = _case_to_test_point(c)
                norm_exps_c = [e.model_dump(mode="json") for e in tp_c.expectations]
            except Exception as exc:  # noqa: BLE001
                emit_task_event(
                    task_id,
                    "case_conversion_warning",
                    f"[分片{shard_index}] 红蓝评审跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                    {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                    db=db,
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
                }
            )
    if not cases_payload:
        return None, None

    scope_title = f"知识库分片{shard_index}/{shards_total} 红蓝对抗评审（{len(cases_payload)} 条）：{shard_label}"
    review_input = {
        "scope_title": scope_title,
        "shard_index": shard_index,
        "shards_total": shards_total,
        "shard_label": shard_label,
        "knowledge_doc_refs": [d["doc_ref"] for d in shard_docs],
        "uncovered_doc_refs": uncovered_doc_refs,
        "checklist": cl_items,
        "prompt_instructions": cl_prompt,
        "auto_fix": True,
        "cases": cases_payload,
    }
    sub_id = f"{task_id}-kb{shard_index:02d}-critic"
    ctx_state2, prepare_hook2, base_tools2, extra_read_roots2 = _make_context_setup(
        project_id=project_id,
        cfg=cfg,
        extra_env=extra_env,
        sub_task_id=sub_id,
        task_id=task_id,
        workflow="case_review",
        model=critic_alias,
        version_id=version_id,
        requirement_id=requirement_id,
        extra_files={"review_input.json": review_input},
        batch_context=batch_context,
        spec_conflicts=spec_conflicts,
    )
    submit_review_tool = _make_submit_review_tool(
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
        review_saved=review_saved,
    )
    orig_handler = submit_review_tool.handler

    async def _locked_submit(args: dict[str, Any]) -> dict[str, Any]:
        async with db_lock:
            return await orig_handler(args)

    locked_tool = tool(submit_review_tool.name, submit_review_tool.description, submit_review_tool.input_schema)(
        _locked_submit
    )

    web_ui_mandate_critic = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_review")
    uncovered_line = (
        "、".join(f"`{r}`" for r in uncovered_doc_refs[:12])
        if uncovered_doc_refs
        else "无（本分片文档在阶段一均已被用例 doc_refs 引用，仍请核查引用是否真实对应业务）"
    )
    critic_prompt = f"""# 红蓝对抗用例评审与补漏（知识库分片 {shard_index}/{shards_total}）
{scope_title}
- 待评审用例与检查清单已完整写入 `.aqa-context/review_input.json`，请先读取该文件与 `.aqa-context/INDEX.md`；
- 本分片知识库文档位于 `.aqa-context/knowledge/`：{', '.join(f'`{d["doc_ref"]}`' for d in shard_docs[:12])}；
- 本分片尚未被 doc_refs 覆盖的文档：{uncovered_line}。
{web_ui_mandate_critic}
## 对抗核查重点
1. 核查是否存在**白盒顺从偏差**：源码违背需求/规则时必须在 `revised` 中改为抓 Bug 预期并调用 `mcp__aqa__report_spec_conflict`；
2. 核查每条用例的 `trace.doc_refs` 是否真实对应其引用的知识库文档路径（`.aqa-context/knowledge/xxx.md`），`rule_ids` / 业务规则覆盖是否准确；
3. 对 `uncovered_doc_refs` 中的每份文档，在 `missing_scenarios` 中补齐真实高价值测试场景，并在 `trace.doc_refs` 中写明其完整路径；同时优先补齐缺失业务规则对应场景（在 `missing_scenarios` 中使用 `rule_codes` 如 `["BR-0001"]`，不要填内部 UUID）；
4. 核查 `actor`/`surfaces`/`kinds`/`setup_steps`/`teardown_steps`/`expectations`/`trace` 规范性；瑕疵用例判 `needs_revision` 并在 `revised` 中给出修正字段，重复/无效草稿判 `reject`；
5. 完成后调用 `mcp__aqa__submit_review` 一次性闭环落库。
"""
    task2 = AgentTask(
        workflow="case_review",
        project=cfg,
        model=critic_alias,
        task_id=sub_id,
        prompt=critic_prompt,
        label=f"红蓝对抗评审·分片{shard_index}/{shards_total}",
        system_append=_compose_workflow_system_append(
            "你是苛刻的独立红蓝对抗测试评审专家，遵循 case-review 技能与 test-design 融合方法学，对照需求/规则/源码/库表逐条挑刺、修订并补齐漏测场景。",
            preferred_attr="CASE_REVIEW_SYSTEM",
        ),
        builtin_tools=ALL_BUILTIN_TOOLS,
        mcp_tools=[*base_tools2, locked_tool],
        skills=["case-review"],
        max_turns=max(30, min(settings.max_turns_case_review, _KB_SHARD_CRITIC_MAX_TURNS)),
        extra_read_roots=extra_read_roots2,
        prepare_workdir_hook=prepare_hook2,
        on_event=lambda k, m, d: emit_task_event(
            task_id, k, f"[分片{shard_index}评审] {m}", {**(d or {}), "kb_shard_index": shard_index}
        ),
    )
    res2 = await _agent_runner.run_agent(task2, settings)
    return res2, ctx_state2.get("manifest")


async def _run_kb_sharded_case_design(
    *,
    task_id: str,
    project_id: str,
    version_id: str,
    cfg: ProjectConfig,
    extra_env: dict[str, str],
    alias: str,
    model: str | None,
    dimensions: list[str],
    target: int | None,
    custom_prompt_clean: str,
    project_code: str,
    ui_surfaces: list[dict[str, str]],
    rules_meta: list[dict[str, Any]],
    docs_catalog: list[dict[str, Any]],
    rule_code_to_id: dict[str, str],
    cl_items: list[dict[str, Any]],
    cl_prompt: str,
    cl_id_resolved: str | None,
    default_actor: str,
    existing_repo_paths: list[Path],
    spec_conflicts: list[dict[str, Any]],
    settings: RuntimeSettings,
    defer_review: bool = False,
    concurrency: int | None = None,
) -> None:
    limit = concurrency or _KB_SHARD_CONCURRENCY
    docs_by_ref = {d["doc_ref"]: d for d in docs_catalog}
    rules_by_id = {r["id"]: r for r in rules_meta}
    doc_alias_map = _build_knowledge_doc_alias_map(docs_catalog)
    rule_alias_map = _build_rule_alias_map(rules_meta)
    shards = _plan_knowledge_doc_shards(docs_catalog)
    shards_total = len(shards)
    emit_task_event(
        task_id,
        "kb_sharding_started",
        f"知识库共 {len(docs_catalog)} 份文档，已拆分为 {shards_total} 个分片（每片约 8–12 份，并发 {limit}）执行全量生成…",
        {
            "docs_total": len(docs_catalog),
            "shards_total": shards_total,
            "shard_doc_counts": [len(s["docs"]) for s in shards],
        },
    )
    dedupe_state = _init_kb_dedupe_state(project_id, version_id)
    merge_state: dict[str, Any] = {
        "covered_doc_refs": set(),
        "covered_rule_ids": set(),
        "unrecognized_doc_refs": set(),
    }
    db_lock = threading.Lock()
    shard_case_ids: dict[int, list[str]] = {s["shard_index"]: [] for s in shards}
    shard_errors: list[str] = []
    gap_fill_errors: list[str] = []
    shard_stats: dict[int, dict[str, Any]] = {}
    agent_runs: list[tuple[str, AgentResult]] = []
    shared_meta: dict[str, Any] = {"final_manifest": None}
    custom_prompt = custom_prompt_clean or "生成项目全量测试用例，覆盖业务功能、交互体验、边界异常、权限安全、跨端集成。"
    rules_quick = _format_rules_quick_list(rules_meta)
    web_ui_mandate_design = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_design")
    shard_sem = asyncio.Semaphore(limit)

    async def _run_one_shard(shard: dict[str, Any]) -> None:
        s_idx = int(shard["shard_index"])
        s_label = str(shard["label"])
        s_docs = list(shard["docs"])
        prefix = f"[分片 {s_idx}/{shards_total}] "
        local_ids: list[str] = []
        res: AgentResult | None = None
        try:
            emit_task_event(
                task_id,
                "kb_shard_started",
                f"{prefix}开始全量设计（{len(s_docs)} 份文档：{s_label}）…",
                {"shard_index": s_idx, "shards_total": shards_total, "label": s_label, "doc_count": len(s_docs)},
            )
            extra_files = {
                "kb_shard.json": {
                    "shard_index": s_idx,
                    "shards_total": shards_total,
                    "label": s_label,
                    "knowledge_docs": [
                        {"doc_ref": d["doc_ref"], "title": d["title"], "category": d["category"], "chars": d["chars"]}
                        for d in s_docs
                    ],
                    "rules_quick": [{"code": r["code"], "title": r["title"], "module": r["module"]} for r in rules_meta],
                }
            }
            ctx_s, hook_s, base_tools_s, roots_s = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=f"{task_id}-kb{s_idx:02d}",
                task_id=task_id,
                workflow="case_design",
                model=alias,
                version_id=version_id,
                requirement_id=None,
                extra_files=extra_files,
                batch_context=shard_context,
                spec_conflicts=spec_conflicts,
            )
            save_tool = _make_kb_case_save_tool(
                task_id=task_id,
                project_id=project_id,
                project_code=project_code,
                version_id=version_id,
                alias=alias,
                ui_surfaces=ui_surfaces,
                rule_code_to_id=rule_code_to_id,
                existing_repo_paths=existing_repo_paths,
                ctx_state_ref=ctx_s,
                doc_alias_map=doc_alias_map,
                dedupe_state=dedupe_state,
                merge_state=merge_state,
                db_lock=db_lock,
                scope_label=f"知识库分片{s_idx}/{shards_total}",
                event_prefix=prefix,
                scope_doc_refs=list(shard["doc_refs"]),
                scope_rule_ids=[],
                anchor_mode="doc",
                docs_by_ref=docs_by_ref,
                rules_by_id=rules_by_id,
                created_bucket=local_ids,
                default_module=f"知识库分片{s_idx}",
                default_actor=default_actor,
            )
            doc_lines = "\n".join(
                f"- `{d['doc_ref']}` — [{d['category']}] {d['title']}（{d['chars']} 字符）" for d in s_docs
            )
            first_ref = s_docs[0]["doc_ref"] if s_docs else ".aqa-context/knowledge/001_doc.md"
            shard_prompt = f"""# 知识库文档分片全量生成（分片 {s_idx}/{shards_total}：{s_label}）
项目：{cfg.name}（{project_id}）

## 本分片必须逐份覆盖的知识库文档（共 {len(s_docs)} 份，全量无截断挂载在 `.aqa-context/knowledge/`）
{doc_lines}

## 全局生成目标（最高优先级）
{custom_prompt}
- 覆盖维度：{', '.join(dimensions)}；
- **不设固定生成条数**：按本分片文档复杂度、业务规则数量、接口/页面覆盖范围与风险密度自行决定用例数量，覆盖完整优先；
- **必须逐份阅读上述 {len(s_docs)} 份文档**（不得只看 INDEX 或抽样），并结合 `.aqa-context/INDEX.md`、`.aqa-context/rules/all_rules.md`、`.aqa-context/code_map/`、`.aqa-context/db/` 与 `.aqa-context/assets/test_cases.md`（防重复）设计高捕获率用例；
- 每条用例必须填写真实 `trace.doc_refs`，且**每条至少包含本分片一份文档的完整路径**（如 `{first_ref}`）；可同时引用多份文档；
- 每条用例尽量在 `rule_codes` 中引用相关业务规则编号（见下方速查清单；如 `["BR-0001"]`）；
- 写操作用例必须写清 `setup_steps` 与 `teardown_steps`；每条预期必须用规范 `E1..En` 编号并给出具体 `key_values`；
- 使用项目真实测试账号（见 `.aqa-context/project.json`），不得编造账号、接口、字段或表名；
- 逐批调用 `mcp__aqa__save_test_cases`（单批最多 30 条）；工具返回的 `uncovered_docs` 必须继续补齐，直至本分片文档全部被 doc_refs 覆盖；若某文档确实无法产出独立用例，请在最后说明原因。
{web_ui_mandate_design}
## 业务规则速查（active rules，引用时填写 rule_codes）
{rules_quick}
"""
            task_s = AgentTask(
                workflow="case_design",
                project=cfg,
                model=alias,
                task_id=f"{task_id}-kb{s_idx:02d}",
                prompt=shard_prompt,
                label=f"知识库分片{s_idx}/{shards_total}",
                system_append=_compose_workflow_system_append(
                    "你是资深全栈测试设计专家，请遵循 test-design 技能（含 test-master 融合参考），逐份阅读本分片知识库文档并结合全量上下文设计高捕获率五维测试用例。"
                ),
                builtin_tools=ALL_BUILTIN_TOOLS,
                mcp_tools=[*base_tools_s, save_tool],
                skills=["test-design"],
                max_turns=max(40, min(settings.max_turns_case_design, _KB_SHARD_DESIGN_MAX_TURNS)),
                extra_read_roots=roots_s,
                prepare_workdir_hook=hook_s,
                on_event=lambda k, m, d, _i=s_idx, _p=prefix: emit_task_event(
                    task_id, k, f"{_p}{m}", {**(d or {}), "kb_shard_index": _i}
                ),
            )
            async with shard_sem:
                res = await _agent_runner.run_agent(task_s, settings)
        except Exception as exc:  # noqa: BLE001
            with db_lock:
                shard_errors.append(f"分片{s_idx}({s_label}): {type(exc).__name__}: {exc}")
            shard_stats[s_idx] = {
                "index": s_idx,
                "label": s_label,
                "doc_count": len(s_docs),
                "doc_refs": list(shard["doc_refs"]),
                "case_count": len(local_ids),
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
            emit_task_event(
                task_id,
                "kb_shard_completed",
                f"{prefix}分片执行失败：{type(exc).__name__}: {str(exc)[:160]}",
                {"shard_index": s_idx, "status": "failed", "case_count": len(local_ids)},
            )
            return
        manifest = ctx_s.get("manifest")
        err_txt = "; ".join(res.errors) if res and res.errors else ""
        with db_lock:
            if res is not None:
                agent_runs.append((f"知识库分片{s_idx}/{shards_total}", res))
            shard_case_ids[s_idx] = list(local_ids)
            if manifest and shared_meta.get("final_manifest") is None:
                shared_meta["final_manifest"] = manifest
            if res is not None and res.status not in ("completed", "max_turns"):
                shard_errors.append(f"分片{s_idx}({s_label}): {err_txt or res.status}")
            elif not local_ids:
                shard_errors.append(f"分片{s_idx}({s_label}): 未生成任何测试用例（{res.status if res else 'error'}）")
        shard_status = "completed" if res is not None and res.status == "completed" else ("partial" if local_ids else "failed")
        shard_stats[s_idx] = {
            "index": s_idx,
            "label": s_label,
            "doc_count": len(s_docs),
            "doc_refs": list(shard["doc_refs"]),
            "case_count": len(local_ids),
            "status": shard_status,
            "error": err_txt if shard_status != "completed" else "",
        }
        emit_task_event(
            task_id,
            "kb_shard_completed",
            f"{prefix}完成：生成 {len(local_ids)} 条用例（状态 {shard_status}），累计去重合并 {len(dedupe_state['merged'])}、重复跳过 {len(dedupe_state['skipped'])}",
            {
                "shard_index": s_idx,
                "shards_total": shards_total,
                "label": s_label,
                "case_count": len(local_ids),
                "status": shard_status,
                "doc_count": len(s_docs),
            },
        )

    with tempfile.TemporaryDirectory(prefix="aqa-kb-") as tmp:
        shard_context = BatchContext(Path(tmp), project_id, version_id, None)
        await asyncio.gather(*(_run_one_shard(sh) for sh in shards))

    stage1_ids: list[str] = []
    for s_idx in sorted(shard_case_ids):
        stage1_ids.extend(shard_case_ids[s_idx])
    stage1_ids = _unique_ids(stage1_ids)
    emit_task_event(
        task_id,
        "kb_sharding_completed",
        f"{shards_total} 个知识库分片阶段一完成：生成 {len(stage1_ids)} 条用例",
        {
            "stage1_count": len(stage1_ids),
            "shards_total": shards_total,
            "dedupe_skipped": len(dedupe_state["skipped"]),
            "dedupe_merged": len(dedupe_state["merged"]),
        },
    )

    critic_alias = "" if defer_review else load_models().model_for("case_review", model)
    critic_reviews: dict[int, dict[str, Any]] = {}
    critic_sem = asyncio.Semaphore(limit)
    critic_db_lock = asyncio.Lock()

    async def _run_one_critic(shard: dict[str, Any]) -> None:
        s_idx = int(shard["shard_index"])
        cids = list(shard_case_ids.get(s_idx) or [])
        if not cids:
            return
        s_docs = list(shard["docs"])
        uncovered_shard = [ref for ref in shard["doc_refs"] if ref not in covered_after_stage1]
        review_saved: dict[str, Any] = {}
        prefix = f"[分片 {s_idx}/{shards_total} 评审] "
        async with critic_sem:
            emit_task_event(
                task_id,
                "kb_shard_critic_started",
                f"{prefix}开始红蓝对抗评审 {len(cids)} 条用例（待补文档 {len(uncovered_shard)} 份）…",
                {"shard_index": s_idx, "case_count": len(cids), "uncovered_doc_count": len(uncovered_shard)},
            )
            try:
                res2, manifest2 = await _run_kb_shard_critic(
                    task_id=task_id,
                    project_id=project_id,
                    version_id=version_id,
                    requirement_id=None,
                    cfg=cfg,
                    extra_env=extra_env,
                    critic_alias=critic_alias,
                    project_code=project_code,
                    cl_items=cl_items,
                    cl_prompt=cl_prompt,
                    cl_id_resolved=cl_id_resolved,
                    rule_code_to_id=rule_code_to_id,
                    default_module=f"知识库分片{s_idx}",
                    default_actor=default_actor,
                    existing_repo_paths=existing_repo_paths,
                    ui_surfaces=ui_surfaces,
                    spec_conflicts=spec_conflicts,
                    shard_index=s_idx,
                    shards_total=shards_total,
                    shard_label=shard["label"],
                    shard_docs=s_docs,
                    uncovered_doc_refs=uncovered_shard,
                    case_ids=cids,
                    review_saved=review_saved,
                    db_lock=critic_db_lock,
                    batch_context=review_context,
                    settings=settings,
                )
            except Exception as exc:  # noqa: BLE001
                shard_errors.append(f"分片{s_idx}评审: {type(exc).__name__}: {exc}")
                res2, manifest2 = None, None
            if res2 is not None:
                agent_runs.append((f"红蓝评审·分片{s_idx}/{shards_total}", res2))
                if res2.status not in ("completed", "max_turns") and res2.errors:
                    shard_errors.append(f"分片{s_idx}评审: {'; '.join(res2.errors)[:200]}")
            if manifest2 and shared_meta.get("final_manifest") is None:
                shared_meta["final_manifest"] = manifest2
            critic_reviews[s_idx] = review_saved
            emit_task_event(
                task_id,
                "kb_shard_critic_completed",
                f"{prefix}评审完成：修订 {int(review_saved.get('auto_fixed') or 0)}、淘汰 {int(review_saved.get('rejected') or 0)}、补漏 {len(review_saved.get('supplemented_case_ids') or [])}",
                {
                    "shard_index": s_idx,
                    "auto_fixed": int(review_saved.get("auto_fixed") or 0),
                    "rejected": int(review_saved.get("rejected") or 0),
                    "supplemented": len(review_saved.get("supplemented_case_ids") or []),
                },
            )

    # 延后评审只省去逐片模型调用，去重、缺口检查与补漏继续执行。
    if not defer_review and stage1_ids:
        covered_after_stage1, _, _, _ = _collect_kb_coverage_sets(stage1_ids, doc_alias_map, rule_alias_map)
        emit_task_event(task_id, "critic_started", f"启动逐分片红蓝对抗评审与补漏（模型 {critic_alias}）…")
        # 重新采集评审资料，确保包含刚生成的全部用例。
        with tempfile.TemporaryDirectory(prefix="aqa-kb-review-") as tmp:
            review_context = BatchContext(Path(tmp), project_id, version_id, None)
            await asyncio.gather(*(_run_one_critic(sh) for sh in shards))

    review_ids: list[str] = []
    supplemented_ids: list[str] = []
    supplemented_items: list[dict[str, Any]] = []
    auto_fixed_total = 0
    rejected_total = 0
    missing_total = 0
    review_per_shard: list[dict[str, Any]] = []
    for s_idx in sorted(critic_reviews):
        rs = critic_reviews.get(s_idx) or {}
        if not rs:
            continue
        auto_fixed_total += int(rs.get("auto_fixed") or 0)
        rejected_total += int(rs.get("rejected") or 0)
        missing_total += int(rs.get("missing") or 0)
        if rs.get("review_id"):
            review_ids.append(str(rs["review_id"]))
        sup_ids = [str(x) for x in (rs.get("supplemented_case_ids") or []) if str(x).strip()]
        for cid in sup_ids:
            if cid not in supplemented_ids:
                supplemented_ids.append(cid)
        for item in rs.get("supplemented") or []:
            if isinstance(item, dict):
                supplemented_items.append(item)
        review_per_shard.append(
            {
                "shard_index": s_idx,
                "review_id": rs.get("review_id") or "",
                "auto_fixed": int(rs.get("auto_fixed") or 0),
                "rejected": int(rs.get("rejected") or 0),
                "supplemented": len(sup_ids),
            }
        )
    critic_review_saved: dict[str, Any] = {}
    if review_per_shard:
        critic_review_saved = {
            "review_id": review_ids[0] if len(review_ids) == 1 else "",
            "review_ids": review_ids,
            "auto_fixed": auto_fixed_total,
            "rejected": rejected_total,
            "supplemented_case_ids": supplemented_ids,
            "supplemented": supplemented_items,
            "missing": missing_total,
            "per_shard": review_per_shard,
        }

    all_after_critic = _unique_ids(stage1_ids, supplemented_ids)
    coverage_before_gap = _compute_kb_coverage(
        docs_catalog, rules_meta, all_after_critic, doc_alias_map, rule_alias_map
    )
    cov_docs_now, cov_rules_now, cov_unknown_now, _ = _collect_kb_coverage_sets(
        all_after_critic, doc_alias_map, rule_alias_map
    )
    merge_state["covered_doc_refs"].update(cov_docs_now)
    merge_state["covered_rule_ids"].update(cov_rules_now)
    merge_state["unrecognized_doc_refs"].update(cov_unknown_now)
    emit_task_event(
        task_id,
        "kb_coverage_updated",
        f"当前覆盖率：文档 {coverage_before_gap['docs_covered']}/{coverage_before_gap['docs_total']}、规则 {coverage_before_gap['rules_covered']}/{coverage_before_gap['rules_total']}",
        {
            "stage": "after_critic",
            "docs_covered": coverage_before_gap["docs_covered"],
            "docs_total": coverage_before_gap["docs_total"],
            "rules_covered": coverage_before_gap["rules_covered"],
            "rules_total": coverage_before_gap["rules_total"],
        },
    )

    gap_fill_ids: list[str] = []
    gap_fill_rounds_run = 0
    current_ids = list(all_after_critic)
    current_cov = coverage_before_gap
    for round_idx in range(1, _KB_GAP_FILL_MAX_ROUNDS + 1):
        uncovered_docs_meta = [
            docs_by_ref[d["doc_ref"]]
            for d in (current_cov.get("uncovered_docs") or [])
            if d.get("doc_ref") in docs_by_ref
        ]
        uncovered_rules_meta = [
            rules_by_id[r["id"]]
            for r in (current_cov.get("uncovered_rules") or [])
            if r.get("id") in rules_by_id
        ]
        if not uncovered_docs_meta and not uncovered_rules_meta:
            break
        gap_fill_rounds_run = round_idx
        doc_chunks = [
            uncovered_docs_meta[i : i + _KB_SHARD_TARGET_DOCS]
            for i in range(0, len(uncovered_docs_meta), _KB_SHARD_TARGET_DOCS)
        ]
        rule_chunks = [
            uncovered_rules_meta[i : i + _KB_GAP_RULE_BATCH_SIZE]
            for i in range(0, len(uncovered_rules_meta), _KB_GAP_RULE_BATCH_SIZE)
        ]
        batches: list[dict[str, Any]] = []
        # 文档与规则独立分批。按较长的一侧迭代，避免较短一侧耗尽时漏掉剩余缺口。
        for i in range(max(len(doc_chunks), len(rule_chunks))):
            dchunk = doc_chunks[i] if i < len(doc_chunks) else []
            rchunk = rule_chunks[i] if i < len(rule_chunks) else []
            if dchunk or rchunk:
                batches.append({"docs": dchunk, "rules": rchunk})
        emit_task_event(
            task_id,
            "kb_gap_fill_started",
            f"第 {round_idx}/{_KB_GAP_FILL_MAX_ROUNDS} 轮覆盖率补漏：未覆盖文档 {len(uncovered_docs_meta)} 份、规则 {len(uncovered_rules_meta)} 条，拆为 {len(batches)} 个补漏子任务…",
            {
                "round": round_idx,
                "max_rounds": _KB_GAP_FILL_MAX_ROUNDS,
                "uncovered_docs": len(uncovered_docs_meta),
                "uncovered_rules": len(uncovered_rules_meta),
                "batches": len(batches),
            },
        )
        before_count = len(gap_fill_ids)
        gap_sem = asyncio.Semaphore(limit)
        round_errors: list[str] = []

        async def _run_one_gap(
            batch_idx: int,
            batch: dict[str, Any],
            *,
            round_idx: int = round_idx,
            batches: list[dict[str, Any]] = batches,
            current_cov: dict[str, Any] = current_cov,
            gap_sem: asyncio.Semaphore = gap_sem,
            round_errors: list[str] = round_errors,
        ) -> None:
            b_docs: list[dict[str, Any]] = list(batch["docs"])
            b_rules: list[dict[str, Any]] = list(batch["rules"])
            scope_doc_refs = [d["doc_ref"] for d in b_docs]
            scope_rule_ids = [r["id"] for r in b_rules]
            sub_id = f"{task_id}-gap-r{round_idx}-b{batch_idx}"
            prefix = f"[补漏 R{round_idx}/{_KB_GAP_FILL_MAX_ROUNDS}·{batch_idx}/{len(batches)}] "
            try:
                extra_files = {
                    "kb_gap.json": {
                        "round": round_idx,
                        "batch_index": batch_idx,
                        "batches_total": len(batches),
                        "uncovered_docs": [
                            {"doc_ref": d["doc_ref"], "title": d["title"], "category": d["category"], "chars": d["chars"]}
                            for d in b_docs
                        ],
                        "uncovered_rules": [
                            {
                                "code": r["code"],
                                "title": r["title"],
                                "module": r["module"],
                                "category": r["category"],
                                "content": r["content"][:500],
                            }
                            for r in b_rules
                        ],
                    }
                }
                ctx_g, hook_g, base_tools_g, roots_g = _make_context_setup(
                    project_id=project_id,
                    cfg=cfg,
                    extra_env=extra_env,
                    sub_task_id=sub_id,
                    task_id=task_id,
                    workflow="case_design",
                    model=alias,
                    version_id=version_id,
                    requirement_id=None,
                    extra_files=extra_files,
                    spec_conflicts=spec_conflicts,
                )
                save_tool_g = _make_kb_case_save_tool(
                    task_id=task_id,
                    project_id=project_id,
                    project_code=project_code,
                    version_id=version_id,
                    alias=alias,
                    ui_surfaces=ui_surfaces,
                    rule_code_to_id=rule_code_to_id,
                    existing_repo_paths=existing_repo_paths,
                    ctx_state_ref=ctx_g,
                    doc_alias_map=doc_alias_map,
                    dedupe_state=dedupe_state,
                    merge_state=merge_state,
                    db_lock=db_lock,
                    scope_label=f"覆盖率补漏R{round_idx}·批次{batch_idx}",
                    event_prefix=prefix,
                    scope_doc_refs=scope_doc_refs,
                    scope_rule_ids=scope_rule_ids,
                    anchor_mode="doc_or_rule",
                    docs_by_ref=docs_by_ref,
                    rules_by_id=rules_by_id,
                    created_bucket=gap_fill_ids,
                    default_module=f"覆盖率补漏R{round_idx}",
                    default_actor=default_actor,
                )
                doc_lines = "\n".join(
                    f"- `{d['doc_ref']}` — [{d['category']}] {d['title']}（{d['chars']} 字符）" for d in b_docs
                )
                rule_lines = _format_gap_rule_details(b_rules)
                gap_prompt = f"""# 知识库覆盖率自动补漏（第 {round_idx} 轮 · 批次 {batch_idx}/{len(batches)}）
项目：{cfg.name}（{project_id}）
上一轮覆盖率：文档 {current_cov.get('docs_covered')}/{current_cov.get('docs_total')}、规则 {current_cov.get('rules_covered')}/{current_cov.get('rules_total')}。
本批次请你只聚焦下列未覆盖项，设计真实、高价值、可执行、去重后的五维测试用例；**不设固定条数**，按复杂度自行决定，覆盖完整优先。

## 本批次待补漏知识库文档（{len(b_docs)} 份）
{doc_lines or '- 本批次无待补漏文档（仅补业务规则）'}

## 本批次待补漏业务规则（{len(b_rules)} 条，请在 rule_codes 中引用对应编号）
{rule_lines}

## 补漏硬性要求
1. 逐份阅读上方列出的待补漏文档（位于 `.aqa-context/knowledge/`）与 `.aqa-context/rules/all_rules.md`、`.aqa-context/code_map/`、`.aqa-context/db/`，设计能真正验证文档/规则业务语义的测试用例，严禁只写空泛占位用例；
2. 每条用例至少覆盖本批次一份待补漏文档（`trace.doc_refs` 写完整路径，如 `{scope_doc_refs[0] if scope_doc_refs else '.aqa-context/knowledge/001_doc.md'}`）或一条待补漏规则（`rule_codes` 写规则编号，如 `["BR-0001"]`）；
3. 每条用例仍须满足完整 Schema：真实测试账号、`setup_steps`/`teardown_steps`、可执行 `steps`、规范 `E1..En` 且含 `key_values` 的 `expectations`、真实 `trace`（`code_refs`/`api_endpoints`/`db_tables`/`doc_refs`）；
4. 避免与已有用例重复（参考 `.aqa-context/assets/test_cases.md`），调用 `mcp__aqa__save_test_cases`（单批最多 30 条）并检查返回的 `uncovered_docs` / `uncovered_rules`；请持续补齐，直至两者均为空，或确认无法继续产出新场景时结束。
{web_ui_mandate_design}
"""
                task_g = AgentTask(
                    workflow="case_design",
                    project=cfg,
                    model=alias,
                    task_id=sub_id,
                    prompt=gap_prompt,
                    label=f"覆盖率补漏·R{round_idx}·批次{batch_idx}",
                    system_append=_compose_workflow_system_append(
                        "你是资深全栈测试设计专家，正在执行知识库覆盖率自动补漏；请遵循 test-design 技能，针对未覆盖文档与业务规则补齐高价值测试用例。"
                    ),
                    builtin_tools=ALL_BUILTIN_TOOLS,
                    mcp_tools=[*base_tools_g, save_tool_g],
                    skills=["test-design"],
                    max_turns=max(20, min(settings.max_turns_case_design, _KB_GAP_DESIGN_MAX_TURNS)),
                    extra_read_roots=roots_g,
                    prepare_workdir_hook=hook_g,
                    on_event=lambda k, m, d, _p=prefix: emit_task_event(task_id, k, f"{_p}{m}", d or {}),
                )
                async with gap_sem:
                    res_g = await _agent_runner.run_agent(task_g, settings)
                if res_g is not None:
                    agent_runs.append((f"覆盖率补漏R{round_idx}·批次{batch_idx}", res_g))
                    if res_g.status not in ("completed", "max_turns") and res_g.errors:
                        round_errors.append(f"补漏R{round_idx}·批次{batch_idx}: {'; '.join(res_g.errors)[:160]}")
                manifest_g = ctx_g.get("manifest")
                if manifest_g and shared_meta.get("final_manifest") is None:
                    shared_meta["final_manifest"] = manifest_g
                emit_task_event(
                    task_id,
                    "kb_gap_fill_completed",
                    f"{prefix}补漏子任务完成（状态 {res_g.status if res_g else 'error'}）",
                    {
                        "round": round_idx,
                        "batch_index": batch_idx,
                        "status": res_g.status if res_g else "error",
                    },
                )
            except Exception as exc:  # noqa: BLE001
                msg = f"补漏R{round_idx}·批次{batch_idx}: {type(exc).__name__}: {exc}"
                round_errors.append(msg)
                gap_fill_errors.append(msg)
                emit_task_event(task_id, "kb_gap_fill_completed", f"{prefix}失败：{type(exc).__name__}: {str(exc)[:160]}", {"round": round_idx, "batch_index": batch_idx, "status": "failed"})

        await asyncio.gather(*(_run_one_gap(i, b) for i, b in enumerate(batches, start=1)))
        gap_fill_errors.extend(round_errors)
        current_ids = _unique_ids(current_ids, gap_fill_ids)
        current_cov = _compute_kb_coverage(docs_catalog, rules_meta, current_ids, doc_alias_map, rule_alias_map)
        added_this_round = len(gap_fill_ids) - before_count
        emit_task_event(
            task_id,
            "kb_gap_fill_round_completed",
            f"第 {round_idx} 轮补漏完成：新增 {added_this_round} 条用例；当前覆盖率 文档 {current_cov['docs_covered']}/{current_cov['docs_total']}、规则 {current_cov['rules_covered']}/{current_cov['rules_total']}",
            {
                "round": round_idx,
                "added_cases": added_this_round,
                "docs_covered": current_cov["docs_covered"],
                "docs_total": current_cov["docs_total"],
                "rules_covered": current_cov["rules_covered"],
                "rules_total": current_cov["rules_total"],
            },
        )
        if added_this_round <= 0:
            break

    all_created_ids = _unique_ids(stage1_ids, supplemented_ids, gap_fill_ids)
    final_cov = _compute_kb_coverage(docs_catalog, rules_meta, all_created_ids, doc_alias_map, rule_alias_map)
    final_cov["mode"] = "kb_sharded"
    final_cov["shards_total"] = shards_total
    final_cov["gap_fill_rounds"] = gap_fill_rounds_run
    final_cov["gap_fill_added_cases"] = len(_unique_ids(gap_fill_ids))
    final_cov["dedupe_merged"] = len(dedupe_state["merged"])
    final_cov["dedupe_skipped"] = len(dedupe_state["skipped"])

    final_status = "completed" if all_created_ids else "failed"
    err_text = ""
    if final_status == "failed":
        err_text = "; ".join(shard_errors + gap_fill_errors)[:800] or "所有知识库分片均未成功生成测试用例"
    elif any(e.startswith("分片") and "未生成任何测试用例" in e for e in shard_errors):
        final_status = "completed"

    shard_list = [shard_stats[k] for k in sorted(shard_stats)]
    shards_completed = sum(1 for s in shard_list if s.get("status") in ("completed", "partial") and int(s.get("case_count") or 0) > 0)
    dedupe_summary = {
        "skipped_duplicates": len(dedupe_state["skipped"]),
        "merged_duplicates": len(dedupe_state["merged"]),
        "skipped_details": dedupe_state["skipped"][:15],
        "merged_details": dedupe_state["merged"][:15],
    }
    final_manifest = shared_meta.get("final_manifest")
    result_payload: dict[str, Any] = {
        "created_case_ids": all_created_ids,
        "stage1_case_ids": stage1_ids,
        "supplemented_case_ids": supplemented_ids,
        "gap_fill_case_ids": _unique_ids(gap_fill_ids),
        "count": len(all_created_ids),
        "turns": sum(r.num_turns for _, r in agent_runs),
        "critic_review": critic_review_saved,
        "review_deferred": defer_review,
        "coverage": final_cov,
        "coverage_before_gap_fill": coverage_before_gap,
        "sharding": {
            "enabled": True,
            "mode": "kb_docs",
            "docs_total": len(docs_catalog),
            "shards_total": shards_total,
            "shards_completed": shards_completed,
            "shards": shard_list,
            "dedupe": dedupe_summary,
            "gap_fill_rounds": gap_fill_rounds_run,
            "gap_fill_added_cases": len(_unique_ids(gap_fill_ids)),
        },
        "shard_errors": [*shard_errors, *gap_fill_errors],
        "spec_conflicts": spec_conflicts,
        "agent_telemetry": _build_agent_telemetry(
            agent_runs, ["test-design"] if defer_review else ["test-design", "case-review"], context_manifest=final_manifest
        ),
    }
    emit_task_event(
        task_id,
        "kb_coverage_completed",
        f"知识库分片全量生成完成：最终生成 {len(all_created_ids)} 条用例；文档覆盖率 {final_cov['docs_covered']}/{final_cov['docs_total']}（{final_cov['docs_coverage_percent']}%）、规则覆盖率 {final_cov['rules_covered']}/{final_cov['rules_total']}（{final_cov['rules_coverage_percent']}%）",
        {
            "count": len(all_created_ids),
            "coverage": {
                "docs_covered": final_cov["docs_covered"],
                "docs_total": final_cov["docs_total"],
                "rules_covered": final_cov["rules_covered"],
                "rules_total": final_cov["rules_total"],
                "uncovered_docs": len(final_cov["uncovered_docs"]),
                "uncovered_rules": len(final_cov["uncovered_rules"]),
            },
        },
    )
    _finish_task(task_id, final_status, result_payload, error=err_text)

"""历史测试用例导入与 AI 标准转化工作流（`case_import`，支持单分片闭环与多分片并发极速模式）。"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentResult, AgentTask
from aqa.case_modes import check_errors, regression_kind
from aqa.common import clip_str
from aqa.config import ProjectConfig, RuntimeSettings, load_models
from aqa.context import verify_asset_trace
from aqa.db.case_batch import CaseBatch
from aqa.db.session import session_scope, storage_root
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    ProjectRow,
    RequirementRow,
    ReviewChecklistRow,
    TestCaseRow,
)
from aqa.ingest.legacy_cases import (
    LegacyCasesParseReport,
    filter_legacy_report,
    render_legacy_cases_markdown,
)
from aqa.workflows.review import _make_submit_review_tool
from aqa.workflows.runtime_bridge import (
    _EXPECTATION_ITEM_SCHEMA,
    _TRACE_SCHEMA,
    _VALID_DIMENSIONS,
    _VALID_PRIORITIES,
    ALL_BUILTIN_TOOLS,
    _build_agent_telemetry,
    _build_rule_code_map,
    _build_web_ui_e2e_design_mandate,
    _case_to_test_point,
    _collect_active_web_ui_surfaces,
    _compose_workflow_system_append,
    _finish_task,
    _make_context_setup,
    _repair_case_expectations_in_memory,
    _resolve_rule_ids_from_codes,
    _set_task_model,
    _text,
    _validate_trace_if_needed,
    db_to_project_config,
    emit_task_event,
)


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

    # 为保留同一需求的完整分组，每片允许比目标多两条。只有单组超过这个上限才拆开。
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
            cfg, extra_env = db_to_project_config(db, project_id, version_id)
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
                                        "description": "本用例转化或派生自哪些导入历史用例编号（如 ['TC-AUTH-001'] 或 ['#1']）",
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
                    trace_errs.extend(check_errors(raw, f"test_cases[{idx}]"))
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
                        batch = CaseBatch(db2, project_id, project_code)
                        for raw, src_codes, trace_obj in prepared_rows:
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

                            row = batch.add(
                                version_id=version_id,
                                requirement_id=resolved_req_id,
                                title=clip_str(raw["title"], 300),
                                module=clip_str(raw.get("module") or default_module, 128),
                                dimension=dim_val,
                                priority=prio_val,
                                kinds=kinds,
                                surfaces=raw_surfaces,
                                actor=clip_str(actor_val, 64),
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
                                regression_kind=regression_kind(kinds, norm_exps_saved, dim_val),
                                created_by={
                                    "task_id": task_id,
                                    "workflow": "case_import",
                                    "model": alias,
                                    "import_batch_id": batch_id,
                                    "generation_mode": mode,
                                    "source_legacy_codes": src_codes,
                                },
                            )
                            code = row.code
                            target_id_bucket.append(row.id)
                            # 一条平台用例可能合并多条历史用例。用原始引用分别累计全局进度和本片缺口，不能用新增行数代替。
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
                    res_s = await _agent_runner.run_agent(task_s, settings)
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
                        res_g = await _agent_runner.run_agent(task_g, settings)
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
- 每条转化用例必须在 `source_legacy_codes` 中标明源历史用例编号（如 `["TC-AUTH-001"]` 或 `["#1"]`），并填写真实可验证的 `trace`；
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
        res1 = await _agent_runner.run_agent(task1, settings)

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
                            db=db,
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
            res2 = await _agent_runner.run_agent(task2, settings)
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


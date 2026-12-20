"""不可变必测清单、统一脚本版本选择与发布门禁判定引擎（AQA-01 / AQA-02 / AQA-03）。

设计原则：
1. 生成、手工执行、基线回归、CI Webhook 与全自动流水线全部共用 `select_executable_scripts`，
   绝不允许旧版本或预期哈希不匹配的脚本回退执行；
2. 门禁检查清单与最终发布建议（`UNASSESSED | BLOCK | WARN | ALLOW`）共用同一份规则与原因码；
3. 按 `(test_case_id, param_key)` 独立保留最新有效且未过期的执行结果，防止同用例后跑成功的参数覆盖先跑失败的参数；
4. 证据不足或空版本不给满分（`quality_score = None`），局部需求范围仅输出局部结论（`scope_level = "partial"`）。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from aqa.case_modes import requires_browser
from aqa.common import clip_str
from aqa.db.tables import (
    DefectRow,
    RequirementRow,
    RunManifestItemRow,
    RunManifestRow,
    TestCaseRow,
    TestResultRow,
    TestScriptRow,
    VersionRow,
)
from aqa.models import Expectation, normalize_expectation_id

DECISION_CN = {
    "ALLOW": "建议放行",
    "WARN": "有风险需确认",
    "BLOCK": "暂不建议上线",
    "UNASSESSED": "未评估",
}

_INACTIVE_CASE_STATUSES = ("rejected", "deprecated")
_PARAM_NODEID_RE = re.compile(r"\[(.+)\]$")


def compute_script_hash(source_code: str | None) -> str:
    """计算测试脚本源码的确定性 SHA-256 哈希。"""
    text = (source_code or "").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_expected_hash(expectations: list[Any] | None) -> str:
    """与 `runtime_bridge.expectation_hash` 保持一致的预期集合 SHA-256 哈希。"""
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


def effective_expected_hash_variants(tc: TestCaseRow) -> set[str]:
    """返回用例当前预期的合法哈希变体（兼容 Pydantic 默认补全如 `key_values: []`）。"""
    exps = tc.expectations or []
    if not exps:
        return {str(tc.locked_hash or "")} if (tc.locked_hash or "").strip() else set()
    variants = {compute_expected_hash(exps)}
    norm_items: list[dict[str, Any]] = []
    stripped_items: list[dict[str, Any]] = []
    for idx, item in enumerate(exps, 1):
        if isinstance(item, dict):
            d = dict(item)
            d.setdefault("id", f"E{idx}")
            with contextlib.suppress(ValueError):
                d["id"] = normalize_expectation_id(d["id"])
            try:
                dumped = Expectation.model_validate(d).model_dump(mode="json")
            except Exception:  # noqa: BLE001
                dumped = d
            norm_items.append(dumped)
            stripped = {k: v for k, v in dumped.items() if not (k == "key_values" and v == [])}
            stripped_items.append(stripped)
    if norm_items:
        variants.add(compute_expected_hash(norm_items))
    if stripped_items:
        variants.add(compute_expected_hash(stripped_items))
    return variants


def effective_expected_hash(tc: TestCaseRow) -> str:
    """返回用例当前预期集合的规范哈希（若存在 `expectations` 以其为准，确保篡改可被感知）。"""
    exps = tc.expectations or []
    if exps:
        return compute_expected_hash(exps)
    return str(tc.locked_hash or "")


def extract_required_expectation_ids(tc: TestCaseRow) -> list[str]:
    """提取用例定义的必测预期 ID 列表（如 `['E1', 'E2']`）。"""
    ids: list[str] = []
    for idx, item in enumerate(tc.expectations or [], 1):
        raw_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
        if raw_id is not None and str(raw_id).strip():
            try:
                norm = normalize_expectation_id(raw_id)
            except ValueError:
                norm = str(raw_id).strip().upper()
        else:
            norm = f"E{idx}"
        if norm not in ids:
            ids.append(norm)
    return ids


def extract_param_key(nodeid: str | None, *, multiple_outcomes: bool = False) -> str:
    """从 pytest `nodeid` 提取参数组合键（无参数单用例返回 `"default"`）。"""
    raw = str(nodeid or "").strip()
    if not raw:
        return "default"
    m = _PARAM_NODEID_RE.search(raw)
    if m:
        return clip_str(m.group(1), 128, default="default")
    if multiple_outcomes and "::" in raw:
        return clip_str(raw.rsplit("::", 1)[-1], 128, default="default")
    return "default"


def has_cleanup_failure(cleanup_results: Any) -> bool:
    """判断清理步骤记录中是否存在失败项。"""
    if not isinstance(cleanup_results, list):
        return False
    for item in cleanup_results:
        if not isinstance(item, dict):
            continue
        if item.get("ok") is False or item.get("passed") is False:
            return True
        if str(item.get("status") or "").strip().lower() in ("failed", "error"):
            return True
    return False


def assertion_passed(record: dict[str, Any]) -> bool:
    """兼容旧版 ok/status 字段。字段冲突、字符串布尔值或缺少结论时不算通过。"""
    flags = [record[key] for key in ("passed", "ok") if key in record]
    if "status" in record:
        flags.append(str(record["status"]).lower() == "passed")
    return bool(flags) and all(flag is True for flag in flags)


def check_result_assertions_complete(
    tc: TestCaseRow,
    outcome: str,
    expectation_results: Any,
    *,
    verification_status: str = "passed",
    strict_empty: bool = True,
) -> tuple[bool, list[str], str]:
    """校验单条执行结果是否可计入发布门禁，返回 `(is_valid, missing_ids, reason_code)`。"""
    if verification_status == "unverified":
        return False, [], "SCRIPT_UNVERIFIED"
    if outcome != "passed":
        return True, [], ""
    required = extract_required_expectation_ids(tc)
    if not required:
        return (not strict_empty), [], ("MISSING_EXPECTATIONS" if strict_empty else "")
    res_list = expectation_results if isinstance(expectation_results, list) else []
    if not res_list:
        if strict_empty:
            return False, required, "MISSING_ASSERTIONS"
        return True, [], ""
    seen: set[str] = set()
    any_failed = False
    for r in res_list:
        if not isinstance(r, dict):
            continue
        rid = r.get("expectation_id") or r.get("id")
        if rid is not None and str(rid).strip():
            try:
                seen.add(normalize_expectation_id(rid))
            except ValueError:
                seen.add(str(rid).strip().upper())
        if not assertion_passed(r):
            any_failed = True
    missing = [eid for eid in required if eid not in seen]
    if any_failed:
        return False, missing, "ASSERTION_FAILED"
    if missing:
        return False, missing, "MISSING_ASSERTIONS"
    return True, [], ""


@dataclass
class ScriptSelectionIssue:
    case_id: str
    case_code: str
    case_title: str
    case_version: int
    reason_code: str
    detail: str
    latest_script_version: int | None = None
    latest_script_case_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "case_code": self.case_code,
            "case_title": self.case_title,
            "case_version": self.case_version,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "latest_script_version": self.latest_script_version,
            "latest_script_case_version": self.latest_script_case_version,
        }


@dataclass
class ScriptSelectionResult:
    ready: dict[str, TestScriptRow] = field(default_factory=dict)
    unverified: dict[str, TestScriptRow] = field(default_factory=dict)
    missing: list[ScriptSelectionIssue] = field(default_factory=list)
    stale: list[ScriptSelectionIssue] = field(default_factory=list)

    @property
    def runnable(self) -> dict[str, TestScriptRow]:
        return {**self.ready, **self.unverified}

    def script_status_for(self, case_id: str) -> tuple[str, TestScriptRow | None, str, str]:
        if case_id in self.ready:
            sc = self.ready[case_id]
            if sc.verification_status == "product_defect":
                return "product_defect", sc, "SCRIPT_KNOWN_DEFECT", "已知产品缺陷脚本（允许复现）"
            return "ready", sc, "", ""
        if case_id in self.unverified:
            sc = self.unverified[case_id]
            return "unverified", sc, "SCRIPT_UNVERIFIED", "脚本尚未验证通过，进入试跑且不计入门禁放行"
        for item in self.stale:
            if item.case_id == case_id:
                return "stale", None, item.reason_code, item.detail
        for item in self.missing:
            if item.case_id == case_id:
                return "missing", None, item.reason_code, item.detail
        return "missing", None, "SCRIPT_MISSING", "尚未生成自动化脚本"

    def blocked_dicts(self) -> list[dict[str, Any]]:
        return [i.to_dict() for i in [*self.missing, *self.stale]]


def select_executable_scripts(
    db: Session,
    cases: list[TestCaseRow],
    *,
    preferred_kind: str | None = None,
    metadata_only: bool = False,
) -> ScriptSelectionResult:
    """统一脚本选择函数（匹配用例版本与预期哈希，绝不回退到旧脚本）。"""
    result = ScriptSelectionResult()
    if not cases:
        return result

    from aqa.materials import by_case as inputs_by_case
    from aqa.materials import filenames

    inputs = inputs_by_case(db, cases)
    case_ids = [c.id for c in cases]
    stmt = (
        select(TestScriptRow)
        .where(TestScriptRow.test_case_id.in_(case_ids), TestScriptRow.source_code != "")
        .order_by(TestScriptRow.version.desc(), TestScriptRow.created_at.desc())
    )
    if metadata_only:
        stmt = stmt.options(defer(TestScriptRow.source_code), defer(TestScriptRow.assertions), defer(TestScriptRow.verification_note))
    all_scripts = db.scalars(stmt).all()
    by_case: dict[str, list[TestScriptRow]] = {}
    for sc in all_scripts:
        if (sc.filename or "").strip():
            by_case.setdefault(sc.test_case_id, []).append(sc)

    status_rank = {"passed": 0, "product_defect": 1, "unverified": 2}
    for tc in cases:
        candidates = by_case.get(tc.id) or []
        if not candidates:
            result.missing.append(
                ScriptSelectionIssue(
                    case_id=tc.id,
                    case_code=tc.code,
                    case_title=tc.title,
                    case_version=int(tc.version or 1),
                    reason_code="SCRIPT_MISSING",
                    detail=f"用例 {tc.code} (v{tc.version}) 尚未生成可执行脚本",
                )
            )
            continue

        target_ver = int(tc.version or 1)
        target_hashes = effective_expected_hash_variants(tc)
        # 先限定用例版本，再核对预期。兼容未记录摘要的旧脚本，但不能放过已知的摘要冲突。
        same_ver = [s for s in candidates if int(s.test_case_version or 1) == target_ver]
        matching = [
            s
            for s in same_ver
            if not (s.expected_hash or "").strip() or (s.expected_hash or "").strip() in target_hashes
        ]
        # 同名换内容只需重跑。新增或移除文件（包括回调配置）必须重新适配脚本。
        names = filenames(inputs.get(tc.id))
        material_matches = [s for s in matching if (s.created_by or {}).get("materials", []) == names]
        # 即使旧的纯接口脚本版本和摘要都匹配，也无法覆盖页面交互。
        browser = requires_browser(tc)
        compatible = [s for s in material_matches if not browser or s.kind == "executable"]
        if not compatible:
            newest = candidates[0]
            if material_matches:
                reason = "SCRIPT_STALE_KIND"
                detail = f"用例 {tc.code} 需要页面自动化，请重新生成浏览器执行脚本"
            elif matching:
                reason = "SCRIPT_STALE_MATERIALS"
                detail = f"用例 {tc.code} 的物料文件名已变更，请重新生成或适配脚本"
            elif same_ver:
                reason = "SCRIPT_STALE_HASH"
                detail = f"用例 {tc.code} (v{target_ver}) 预期内容已变更，现有脚本 v{newest.version} 预期哈希不匹配，请重新生成"
            else:
                reason = "SCRIPT_STALE_VERSION"
                detail = (
                    f"用例 {tc.code} 已升级至 v{target_ver}，最新脚本 v{newest.version} 仅绑定旧版本 "
                    f"v{newest.test_case_version}，已阻止旧脚本执行，请重新生成"
                )
            result.stale.append(
                ScriptSelectionIssue(
                    case_id=tc.id,
                    case_code=tc.code,
                    case_title=tc.title,
                    case_version=target_ver,
                    reason_code=reason,
                    detail=detail,
                    latest_script_version=int(newest.version or 1),
                    latest_script_case_version=int(newest.test_case_version or 1),
                )
            )
            continue

        # 待验证的接口脚本不能挤掉已经验证过的普通执行脚本。
        def _sort_key(s: TestScriptRow) -> tuple[bool, int, int, int]:
            kind_pen = 0 if (not preferred_kind or s.kind == preferred_kind) else 1
            st_pen = status_rank.get(str(s.verification_status or "passed"), 3)
            return (st_pen >= 2, kind_pen, st_pen, -int(s.version or 0))

        best = min(compatible, key=_sort_key)
        if str(best.verification_status or "passed") == "unverified":
            result.unverified[tc.id] = best
        else:
            result.ready[tc.id] = best

    return result


def resolve_scope_requirements(
    db: Session,
    project_id: str,
    version_id: str,
    requirement_ids: list[str] | None,
) -> tuple[list[RequirementRow], list[str]]:
    """校验显式 `requirement_ids` 是否全部属于当前项目与版本，返回 `(有效需求列表, 无效ID列表)`。"""
    cleaned = [str(r).strip() for r in (requirement_ids or []) if str(r).strip()]
    cleaned = list(dict.fromkeys(cleaned))
    if not cleaned:
        return [], []
    rows = db.scalars(
        select(RequirementRow).where(
            RequirementRow.project_id == project_id,
            RequirementRow.version_id == version_id,
            RequirementRow.id.in_(cleaned),
        )
    ).all()
    by_id = {r.id: r for r in rows}
    valid = [by_id[rid] for rid in cleaned if rid in by_id]
    invalid = [rid for rid in cleaned if rid not in by_id]
    return valid, invalid


def _is_mandatory_case(tc: TestCaseRow, *, is_baseline: bool, origin: str = "scope") -> bool:
    if tc.status in _INACTIVE_CASE_STATUSES:
        return False
    if origin == "regression":
        return bool(tc.priority == "P0" or (tc.baseline_regression if is_baseline else tc.in_regression))
    if is_baseline:
        return bool(tc.baseline_regression and tc.priority == "P0")
    return tc.priority == "P0"


def preview_execution_scope(
    db: Session,
    project_id: str,
    version_id: str,
    *,
    requirement_ids: list[str] | None = None,
    include_regression: bool = False,
    case_ids: list[str] | None = None,
    kind: str = "requirement",
    build_id: str = "",
    environment: str = "default",
    is_baseline: bool = False,
) -> dict[str, Any]:
    """只读预览本次执行的范围、必测用例与脚本就绪状态。"""
    req_filter = list(dict.fromkeys(str(r).strip() for r in (requirement_ids or []) if str(r).strip()))
    valid_reqs, invalid_reqs = resolve_scope_requirements(db, project_id, version_id, req_filter)
    req_map = {r.id: r for r in valid_reqs}

    if case_ids:
        uniq_cids = list(dict.fromkeys(str(c).strip() for c in case_ids if str(c).strip()))
        stmt = select(TestCaseRow).where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.id.in_(uniq_cids),
            TestCaseRow.status.notin_(_INACTIVE_CASE_STATUSES),
        )
        if not is_baseline:
            stmt = stmt.where(TestCaseRow.version_id == version_id)
        scope_type = "baseline_regression" if is_baseline else ("regression" if kind == "regression" else "custom")
        scope_level = "partial"
    elif req_filter:
        stmt = select(TestCaseRow).where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.version_id == version_id,
            TestCaseRow.requirement_id.in_([r.id for r in valid_reqs] or ["__none__"]),
            TestCaseRow.status.notin_(_INACTIVE_CASE_STATUSES),
        )
        scope_type = "requirement"
        scope_level = "partial"
    elif kind == "regression" or is_baseline:
        stmt = select(TestCaseRow).where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.status.notin_(_INACTIVE_CASE_STATUSES),
        )
        if is_baseline:
            stmt = stmt.where(TestCaseRow.baseline_regression.is_(True))
            scope_type = "baseline_regression"
        else:
            stmt = stmt.where(TestCaseRow.version_id == version_id, TestCaseRow.in_regression.is_(True))
            scope_type = "regression"
        scope_level = "full"
    else:
        stmt = select(TestCaseRow).where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.version_id == version_id,
            TestCaseRow.status.notin_(_INACTIVE_CASE_STATUSES),
        )
        scope_type = "version"
        scope_level = "full"

    primary_cases = list(db.scalars(stmt.order_by(TestCaseRow.priority, TestCaseRow.code)).all())
    origin_by_id: dict[str, str] = {c.id: "scope" for c in primary_cases}
    all_cases = list(primary_cases)

    regression_extra: list[TestCaseRow] = []
    if include_regression and (req_filter or case_ids):
        reg_stmt = select(TestCaseRow).where(
            TestCaseRow.project_id == project_id,
            TestCaseRow.status == "approved",
            TestCaseRow.baseline_regression.is_(True) if is_baseline else (
                (TestCaseRow.version_id == version_id) & TestCaseRow.in_regression.is_(True)
            ),
        )
        for rc in db.scalars(reg_stmt.order_by(TestCaseRow.priority, TestCaseRow.code)).all():
            if rc.id not in origin_by_id:
                origin_by_id[rc.id] = "regression"
                all_cases.append(rc)
                regression_extra.append(rc)

    preferred_kind = "regression_api" if kind == "regression" else None
    sel = select_executable_scripts(db, all_cases, preferred_kind=preferred_kind)

    items_view: list[dict[str, Any]] = []
    for tc in all_cases:
        s_status, sc, r_code, r_detail = sel.script_status_for(tc.id)
        origin = origin_by_id[tc.id]
        items_view.append(
            {
                "test_case_id": tc.id,
                "code": tc.code,
                "title": tc.title,
                "priority": tc.priority,
                "status": tc.status,
                "version": int(tc.version or 1),
                "requirement_id": tc.requirement_id,
                "requirement_title": req_map[tc.requirement_id].title if tc.requirement_id in req_map else "",
                "origin": origin,
                "is_mandatory": _is_mandatory_case(tc, is_baseline=is_baseline, origin=origin),
                "script_status": s_status,
                "script_version": int(sc.version) if sc else None,
                "reason_code": r_code,
                "reason_detail": r_detail,
            }
        )

    approved_cnt = sum(1 for c in all_cases if c.status == "approved")
    pending_cnt = sum(1 for c in all_cases if c.status in ("draft", "in_review", "rule_changed"))
    p0_cnt = sum(1 for c in all_cases if c.priority == "P0")
    return {
        "valid": len(invalid_reqs) == 0,
        "invalid_requirement_ids": invalid_reqs,
        "scope_type": scope_type,
        "scope_level": scope_level,
        "build_id": clip_str(build_id, 128),
        "environment": clip_str(environment, 64, default="default"),
        "requirement_ids": [r.id for r in valid_reqs],
        "requirements": [{"id": r.id, "code": r.code, "title": r.title} for r in valid_reqs],
        "include_regression": bool(include_regression),
        "counts": {
            "total": len(all_cases),
            "scope_cases": len(primary_cases),
            "regression_extra": len(regression_extra),
            "approved": approved_cnt,
            "pending_review": pending_cnt,
            "p0_total": p0_cnt,
            "script_ready": len(sel.ready),
            "script_unverified": len(sel.unverified),
            "script_missing": len(sel.missing),
            "script_stale": len(sel.stale),
        },
        "missing_scripts": [i.to_dict() for i in sel.missing],
        "stale_scripts": [i.to_dict() for i in sel.stale],
        "items": items_view,
    }


def create_run_manifest(
    db: Session,
    *,
    project_id: str,
    version_id: str,
    cases: list[TestCaseRow],
    selection: ScriptSelectionResult | None = None,
    scope_type: str = "version",
    scope_level: str = "full",
    requirement_ids: list[str] | None = None,
    include_regression: bool = False,
    origin_by_case_id: dict[str, str] | None = None,
    param_keys_by_case_id: dict[str, list[str]] | None = None,
    build_id: str = "",
    environment: str = "default",
    created_by: str = "",
    is_baseline: bool = False,
    preferred_kind: str | None = None,
) -> tuple[RunManifestRow, list[RunManifestItemRow]]:
    """冻结不可变必测清单及条目快照。"""
    sel = selection if selection is not None else select_executable_scripts(db, cases, preferred_kind=preferred_kind)
    req_ids = list({c.requirement_id for c in cases if c.requirement_id})
    req_map = {
        r.id: r
        for r in db.scalars(select(RequirementRow).where(RequirementRow.id.in_(req_ids))).all()
    } if req_ids else {}

    manifest = RunManifestRow(
        project_id=project_id,
        version_id=version_id,
        scope_type=clip_str(scope_type, 24, default="version"),
        scope_level=clip_str(scope_level, 16, default="full"),
        build_id=clip_str(build_id, 128),
        environment=clip_str(environment, 64, default="default"),
        requirement_ids=list(dict.fromkeys(str(x).strip() for x in (requirement_ids or []) if str(x).strip())),
        include_regression=bool(include_regression),
        status="frozen",
        summary={},
        created_by=clip_str(created_by, 64),
    )
    db.add(manifest)
    db.flush()

    origins = origin_by_case_id or {}
    items: list[RunManifestItemRow] = []
    seen_cases: set[str] = set()
    for tc in cases:
        if tc.id in seen_cases:
            continue
        seen_cases.add(tc.id)
        origin = origins.get(tc.id, "scope")
        s_status, sc, r_code, r_detail = sel.script_status_for(tc.id)
        req_row = req_map.get(tc.requirement_id) if tc.requirement_id else None
        pkeys = (param_keys_by_case_id or {}).get(tc.id) or ["default"]
        exec_status = "ready" if s_status in ("ready", "product_defect") else ("unverified" if s_status == "unverified" else "planned")
        for pk in dict.fromkeys(str(p).strip() or "default" for p in pkeys):
            item = RunManifestItemRow(
                manifest_id=manifest.id,
                test_case_id=tc.id,
                requirement_id=tc.requirement_id,
                requirement_updated_at=req_row.updated_at if req_row else None,
                test_case_code=clip_str(tc.code, 48),
                priority=clip_str(tc.priority, 8, default="P1"),
                case_status=clip_str(tc.status, 24, default="in_review"),
                test_case_version=int(tc.version or 1),
                expected_hash=effective_expected_hash(tc),
                script_version=int(sc.version) if sc else None,
                script_hash=(sc.script_hash or compute_script_hash(sc.source_code)) if sc else "",
                script_status=s_status,
                param_key=clip_str(pk, 128, default="default"),
                origin=clip_str(origin, 24, default="scope"),
                is_mandatory=_is_mandatory_case(tc, is_baseline=is_baseline, origin=origin),
                execution_status=exec_status,
                reason_code=r_code,
                reason_detail=r_detail,
            )
            db.add(item)
            items.append(item)

    db.flush()
    refresh_manifest_summary(db, manifest, items=items)
    return manifest, items


def register_manifest_item(
    db: Session,
    manifest: RunManifestRow,
    tc: TestCaseRow,
    *,
    origin: str = "supplemented",
    param_key: str = "default",
    is_baseline: bool = False,
) -> RunManifestItemRow:
    """向已冻结清单追加登记新补漏条目或新发现的参数组合条目（不改写已有条目）。"""
    pk = clip_str(param_key, 128, default="default")
    existing = db.scalar(
        select(RunManifestItemRow).where(
            RunManifestItemRow.manifest_id == manifest.id,
            RunManifestItemRow.test_case_id == tc.id,
            RunManifestItemRow.param_key == pk,
        )
    )
    if existing is not None:
        return existing
    sel = select_executable_scripts(db, [tc])
    s_status, sc, r_code, r_detail = sel.script_status_for(tc.id)
    req_row = db.get(RequirementRow, tc.requirement_id) if tc.requirement_id else None
    item = RunManifestItemRow(
        manifest_id=manifest.id,
        test_case_id=tc.id,
        requirement_id=tc.requirement_id,
        requirement_updated_at=req_row.updated_at if req_row else None,
        test_case_code=clip_str(tc.code, 48),
        priority=clip_str(tc.priority, 8, default="P1"),
        case_status=clip_str(tc.status, 24, default="in_review"),
        test_case_version=int(tc.version or 1),
        expected_hash=effective_expected_hash(tc),
        script_version=int(sc.version) if sc else None,
        script_hash=(sc.script_hash or compute_script_hash(sc.source_code)) if sc else "",
        script_status=s_status,
        param_key=pk,
        origin=clip_str(origin, 24, default="supplemented"),
        is_mandatory=_is_mandatory_case(tc, is_baseline=is_baseline, origin=origin),
        execution_status="ready" if s_status in ("ready", "product_defect") else ("unverified" if s_status == "unverified" else "planned"),
        reason_code=r_code,
        reason_detail=r_detail,
    )
    db.add(item)
    db.flush()
    return item


def refresh_manifest_summary(
    db: Session,
    manifest: RunManifestRow,
    *,
    items: list[RunManifestItemRow] | None = None,
) -> dict[str, Any]:
    """根据 `run_manifest_items` 聚合更新 `manifest.summary`。"""
    rows = items if items is not None else list(
        db.scalars(select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == manifest.id)).all()
    )
    summary = {
        "planned": len(rows),
        "mandatory": sum(1 for r in rows if r.is_mandatory),
        "ready": sum(1 for r in rows if r.script_status in ("ready", "product_defect")),
        "missing_script": sum(1 for r in rows if r.script_status == "missing"),
        "stale_script": sum(1 for r in rows if r.script_status == "stale"),
        "unverified_script": sum(1 for r in rows if r.script_status == "unverified"),
        "passed": sum(1 for r in rows if r.execution_status == "passed"),
        "failed": sum(1 for r in rows if r.execution_status == "failed"),
        "error": sum(1 for r in rows if r.execution_status == "error"),
        "skipped": sum(1 for r in rows if r.execution_status == "skipped"),
        "blocked": sum(1 for r in rows if r.execution_status == "blocked"),
        "stale": sum(1 for r in rows if r.execution_status == "stale"),
    }
    manifest.summary = summary
    db.flush()
    return summary


def scope_completion(summary: dict[str, int]) -> dict[str, int]:
    """按执行状态互斥计数。缺脚本是阻塞原因，不能与阻塞条数重复累加。"""
    planned = summary.get("planned", 0)
    passed = summary.get("passed", 0)
    failed = summary.get("failed", 0) + summary.get("error", 0)
    skipped = summary.get("skipped", 0)
    blocked = summary.get("blocked", 0) + summary.get("stale", 0)
    executed = passed + failed
    return {
        "planned": planned,
        "executed": executed,
        "passed": passed,
        "failed": failed,
        "blocked": blocked,
        "skipped": skipped,
        "pending": planned - executed - blocked - skipped,
    }


def finalize_manifest(db: Session, manifest: RunManifestRow) -> dict[str, int]:
    """执行完成只表示每个参数都拿到了结果。是否放行另由质量门禁决定。"""
    completion = scope_completion(refresh_manifest_summary(db, manifest))
    if not completion["planned"] or completion["blocked"] == completion["planned"]:
        manifest.status = "blocked"
    elif completion["executed"] < completion["planned"]:
        manifest.status = "partial"
    else:
        manifest.status = "completed"
    return completion


def manifest_to_view(db: Session, manifest: RunManifestRow) -> dict[str, Any]:
    """序列化清单及其条目供 API 展示。"""
    items = db.scalars(
        select(RunManifestItemRow)
        .where(RunManifestItemRow.manifest_id == manifest.id)
        .order_by(RunManifestItemRow.priority, RunManifestItemRow.test_case_code, RunManifestItemRow.param_key)
    ).all()
    return {
        "id": manifest.id,
        "scope_id": manifest.id,
        "project_id": manifest.project_id,
        "version_id": manifest.version_id,
        "scope_type": manifest.scope_type,
        "scope_level": manifest.scope_level,
        "build_id": manifest.build_id,
        "environment": manifest.environment,
        "requirement_ids": manifest.requirement_ids or [],
        "include_regression": bool(manifest.include_regression),
        "status": manifest.status,
        "summary": manifest.summary or {},
        "created_by": manifest.created_by,
        "created_at": manifest.created_at.isoformat() if manifest.created_at else None,
        "items": [
            {
                "id": it.id,
                "test_case_id": it.test_case_id,
                "test_case_code": it.test_case_code,
                "requirement_id": it.requirement_id,
                "priority": it.priority,
                "case_status": it.case_status,
                "test_case_version": it.test_case_version,
                "expected_hash": it.expected_hash,
                "script_version": it.script_version,
                "script_hash": it.script_hash,
                "script_status": it.script_status,
                "param_key": it.param_key,
                "origin": it.origin,
                "is_mandatory": bool(it.is_mandatory),
                "execution_status": it.execution_status,
                "reason_code": it.reason_code,
                "reason_detail": it.reason_detail,
            }
            for it in items
        ],
    }


def is_result_stale(
    res: TestResultRow,
    tc: TestCaseRow,
    script_case_ver_map: dict[tuple[str, int], int],
    *,
    expected_version: int | None = None,
    expected_hash: str | None = None,
) -> tuple[bool, str]:
    """判定单条 `TestResultRow` 相对目标用例版本与预期哈希是否已过期。"""
    target_ver = int(expected_version if expected_version is not None else (tc.version or 1))

    if target_ver != int(tc.version or 1):
        return True, f"清单用例版本 v{target_ver} 与当前 v{tc.version} 不一致"

    if res.test_case_version is not None:
        if int(res.test_case_version) != target_ver:
            return True, f"结果属于旧用例版本 v{res.test_case_version}（当前 v{target_ver}）"
    else:
        mapped_ver = script_case_ver_map.get((tc.id, int(res.script_version or 1)))
        if mapped_ver is not None:
            if int(mapped_ver) != target_ver:
                return True, f"结果对应脚本属于旧用例版本 v{mapped_ver}（当前 v{target_ver}）"
        elif target_ver > 1:
            return True, f"历史结果未记录用例版本，当前用例已升至 v{target_ver}"

    tc_variants = effective_expected_hash_variants(tc)
    if expected_hash and expected_hash not in tc_variants:
        return True, "清单预期与当前用例预期不一致"

    if (res.locked_hash or "").strip() and tc_variants and (res.locked_hash or "").strip() not in tc_variants:
        return True, "结果对应的预期哈希与当前用例预期不一致"

    if (tc.locked_hash or "").strip() and tc_variants and (tc.locked_hash or "").strip() not in tc_variants:
        return True, "用例预期内容与锁定哈希不一致"

    return False, ""


def _case_brief(tc: TestCaseRow, *, reason_code: str = "", detail: str = "") -> dict[str, Any]:
    return {
        "id": tc.id,
        "code": tc.code,
        "title": tc.title,
        "priority": tc.priority,
        "status": tc.status,
        "version": int(tc.version or 1),
        "reason_code": reason_code,
        "detail": detail,
    }


def evaluate_release_gate(
    db: Session,
    *,
    cases: list[TestCaseRow],
    results: list[TestResultRow],
    open_defects: list[DefectRow],
    fp_rate: float | None,
    is_baseline: bool,
    manifest: RunManifestRow | None = None,
    manifest_items: list[RunManifestItemRow] | None = None,
    changed_inputs: set[str] | None = None,
) -> dict[str, Any]:
    """统一门禁与统计引擎：检查清单与最终建议共享同一份规则和原因码。"""
    scope_level = manifest.scope_level if manifest is not None else "full"
    case_by_id = {c.id: c for c in cases}

    if manifest is not None:
        manifest_items = manifest_items or []
        target_ids = list(dict.fromkeys(it.test_case_id for it in manifest_items))
        active_cases = [case_by_id[cid] for cid in target_ids if cid in case_by_id and case_by_id[cid].status not in _INACTIVE_CASE_STATUSES]
        # 版本全量检查不能漏掉冻结之后新增的 P0，也不能把回归池当成整个版本。
        if manifest.scope_type == "version" and scope_level == "full":
            active_cases = [c for c in cases if c.status not in _INACTIVE_CASE_STATUSES]
        param_keys_by_case: dict[str, list[str]] = {}
        manifest_item_by_key: dict[tuple[str, str], RunManifestItemRow] = {}
        for it in manifest_items:
            param_keys_by_case.setdefault(it.test_case_id, [])
            if it.param_key not in param_keys_by_case[it.test_case_id]:
                param_keys_by_case[it.test_case_id].append(it.param_key)
            manifest_item_by_key[(it.test_case_id, it.param_key)] = it
    else:
        active_cases = [c for c in cases if c.status not in _INACTIVE_CASE_STATUSES]
        param_keys_by_case = {}
        manifest_item_by_key = {}

    active_ids = [c.id for c in active_cases]
    script_case_ver_map: dict[tuple[str, int], int] = {}
    if active_ids:
        for s_cid, s_ver, s_tc_ver in db.execute(
            select(TestScriptRow.test_case_id, TestScriptRow.version, TestScriptRow.test_case_version).where(
                TestScriptRow.test_case_id.in_(active_ids)
            )
        ).all():
            script_case_ver_map[(s_cid, int(s_ver or 1))] = int(s_tc_ver or 1)

    # 按 (test_case_id, param_key) 取最新一条结果（results 已按 created_at DESC 排序）
    latest_by_pair: dict[tuple[str, str], TestResultRow] = {}
    observed_params: dict[str, list[str]] = {}
    for r in results:
        if not r.test_case_id or r.test_case_id not in case_by_id:
            continue
        pk = str(getattr(r, "param_key", "") or "default").strip() or "default"
        pair = (r.test_case_id, pk)
        if pair not in latest_by_pair:
            latest_by_pair[pair] = r
            observed_params.setdefault(r.test_case_id, []).append(pk)

    sel = select_executable_scripts(db, active_cases)

    # 逐用例、逐参数组合判定状态
    # case_state: passed | failed | error | skipped | stale | missing_assertions | unverified | unexecuted
    case_state: dict[str, str] = {}
    case_reason: dict[str, tuple[str, str]] = {}
    counts = {
        "planned": 0,
        "ready": 0,
        "executed": 0,
        "valid_asserted": 0,
        "passed": 0,
        "failed": 0,
        "error": 0,
        "skipped": 0,
        "stale": 0,
        "missing_script": 0,
        "unverified": 0,
        "missing_assertions": 0,
        "cleanup_failed": 0,
    }
    missing_script_list: list[dict[str, Any]] = []
    stale_list: list[dict[str, Any]] = []
    skipped_list: list[dict[str, Any]] = []
    error_list: list[dict[str, Any]] = []
    missing_assert_list: list[dict[str, Any]] = []
    cleanup_failed_list: list[dict[str, Any]] = []
    unverified_list: list[dict[str, Any]] = []

    for tc in active_cases:
        pkeys = param_keys_by_case.get(tc.id) or observed_params.get(tc.id) or ["default"]
        s_status, _, s_code, s_detail = sel.script_status_for(tc.id)
        if s_status in ("ready", "product_defect"):
            counts["ready"] += len(pkeys)
        elif s_status in ("missing", "stale"):
            counts["missing_script"] += len(pkeys)
            missing_script_list.append(_case_brief(tc, reason_code=s_code, detail=s_detail))

        pair_states: list[str] = []
        first_bad_reason: tuple[str, str] = ("", "")
        for pk in pkeys:
            counts["planned"] += 1
            m_item = manifest_item_by_key.get((tc.id, pk))
            res = latest_by_pair.get((tc.id, pk))
            if manifest and not m_item:
                res = None
            if res is None:
                if s_status in ("missing", "stale"):
                    pair_states.append("unexecuted")
                    if not first_bad_reason[0]:
                        first_bad_reason = (s_code, s_detail)
                elif m_item is not None and m_item.execution_status == "blocked":
                    pair_states.append("unexecuted")
                    if not first_bad_reason[0]:
                        first_bad_reason = (m_item.reason_code or "BLOCKED", m_item.reason_detail or "执行被阻塞")
                else:
                    pair_states.append("unexecuted")
                    if not first_bad_reason[0]:
                        first_bad_reason = ("NOT_EXECUTED", f"参数 {pk} 尚未执行" if pk != "default" else "尚未执行")
                continue

            stale, stale_msg = is_result_stale(
                res,
                tc,
                script_case_ver_map,
                expected_version=m_item.test_case_version if m_item else tc.version,
                expected_hash=m_item.expected_hash if (m_item and m_item.expected_hash) else effective_expected_hash(tc),
            )
            # 用例预期未变也可能重新生成脚本。对已绑定清单项的结果，还需核对清单中记录的脚本摘要和版本。
            if m_item and res.manifest_item_id:
                if res.manifest_item_id != m_item.id:
                    stale, stale_msg = True, "执行证据不属于该清单条目"
                elif m_item.script_hash and m_item.script_hash != res.script_hash:
                    stale, stale_msg = True, "执行脚本与清单记录不一致"
                elif m_item.script_version and m_item.script_version != res.script_version:
                    stale, stale_msg = True, "执行脚本版本与清单记录不一致"
            if stale:
                counts["stale"] += 1
                pair_states.append("stale")
                stale_list.append(_case_brief(tc, reason_code="RESULT_STALE", detail=stale_msg))
                if not first_bad_reason[0]:
                    first_bad_reason = ("RESULT_STALE", stale_msg)
                continue

            if has_cleanup_failure(res.cleanup_results):
                counts["cleanup_failed"] += 1
                cleanup_failed_list.append(_case_brief(tc, reason_code="CLEANUP_FAILED", detail=f"清理步骤失败（{pk}）"))

            outcome = str(res.outcome or "")
            if outcome == "skipped":
                counts["skipped"] += 1
                pair_states.append("skipped")
                skipped_list.append(_case_brief(tc, reason_code="SKIPPED", detail=res.error_message[:160] or "被跳过"))
                if not first_bad_reason[0]:
                    first_bad_reason = ("SKIPPED", "执行被跳过")
                continue

            counts["executed"] += 1
            if outcome == "failed":
                counts["failed"] += 1
                if res.is_valid_for_gate:
                    counts["valid_asserted"] += 1
                pair_states.append("failed")
                if not first_bad_reason[0]:
                    first_bad_reason = ("ASSERTION_FAILED", res.error_message[:160] or "断言失败")
                continue

            # 新增或未知状态一律不能落入下方的通过分支。
            if outcome != "passed":
                counts["error"] += 1
                pair_states.append("error")
                error_list.append(_case_brief(tc, reason_code="EXECUTION_ERROR", detail=res.error_message[:160] or "环境/运行异常"))
                if not first_bad_reason[0]:
                    first_bad_reason = ("EXECUTION_ERROR", res.error_message[:160] or "环境/运行异常")
                continue

            # outcome == "passed"
            if getattr(res, "is_valid_for_gate", True) is False:
                if s_status == "unverified":
                    counts["unverified"] += 1
                    pair_states.append("unverified")
                    unverified_list.append(_case_brief(tc, reason_code="SCRIPT_UNVERIFIED", detail="试跑脚本未验证"))
                    if not first_bad_reason[0]:
                        first_bad_reason = ("SCRIPT_UNVERIFIED", "试跑脚本结果不计入门禁")
                else:
                    counts["missing_assertions"] += 1
                    pair_states.append("missing_assertions")
                    missing_assert_list.append(_case_brief(tc, reason_code="MISSING_ASSERTIONS", detail="未命中全部必测断言"))
                    if not first_bad_reason[0]:
                        first_bad_reason = ("MISSING_ASSERTIONS", "未命中全部必测断言")
                continue

            ok_assert, miss_ids, a_code = check_result_assertions_complete(
                tc,
                outcome,
                res.expectation_results,
                verification_status="passed",
                strict_empty=res.manifest_item_id is not None,
            )
            if not ok_assert:
                counts["missing_assertions"] += 1
                pair_states.append("missing_assertions")
                d_txt = f"缺少必测断言 {', '.join(miss_ids)}" if miss_ids else "断言校验未通过"
                missing_assert_list.append(_case_brief(tc, reason_code=a_code, detail=d_txt))
                if not first_bad_reason[0]:
                    first_bad_reason = (a_code, d_txt)
                continue

            counts["valid_asserted"] += 1
            counts["passed"] += 1
            pair_states.append("passed")

        # 聚合同用例多个参数组合：任一失败/异常优先暴露，绝不被其他成功参数覆盖
        severity_order = ("failed", "error", "stale", "missing_assertions", "unverified", "skipped", "unexecuted", "passed")
        final_st = next((st for st in severity_order if st in pair_states), "unexecuted")
        case_state[tc.id] = final_st
        case_reason[tc.id] = first_bad_reason

    approved = [c for c in active_cases if c.status == "approved"]
    regression = [
        c
        for c in active_cases
        if (bool(getattr(c, "baseline_regression", False)) if is_baseline else bool(c.in_regression))
    ]
    mandatory_p0 = [
        c
        for c in active_cases
        if ((bool(getattr(c, "baseline_regression", False)) and c.priority == "P0") if is_baseline else (c.priority == "P0"))
    ]
    rule_changed_cases = [c for c in active_cases if c.status == "rule_changed"]

    def _subset_rates(subset: list[TestCaseRow]) -> dict[str, Any]:
        total = len(subset)
        ran = sum(
            1
            for c in subset
            if case_state.get(c.id) in ("passed", "failed", "error", "missing_assertions", "unverified")
        )
        passed = sum(1 for c in subset if case_state.get(c.id) == "passed")
        stale_c = sum(1 for c in subset if case_state.get(c.id) == "stale")
        # 通过率以已执行用例为分母，执行率以整个子集为分母。分母为空时保留未知值，避免误报零分。
        pass_rate = (passed / ran) if ran else None
        exec_rate = (ran / total) if total else None
        return {
            "total": total,
            "executed": ran,
            "passed": passed,
            "stale": stale_c,
            "pass_rate": pass_rate,
            "exec_rate": exec_rate,
        }

    exec_stats = _subset_rates(approved)
    reg_stats = _subset_rates(regression)

    p0_unexecuted: list[dict[str, Any]] = []
    p0_stale: list[dict[str, Any]] = []
    p0_failed: list[dict[str, Any]] = []
    p0_passed_count = 0
    for tc in mandatory_p0:
        st = case_state.get(tc.id, "unexecuted")
        rc, rd = case_reason.get(tc.id, ("", ""))
        if tc.status != "approved":
            p0_unexecuted.append(_case_brief(tc, reason_code="CASE_NOT_APPROVED", detail=f"P0 用例状态为 {tc.status}，尚未审批锁定"))
        elif st == "passed":
            p0_passed_count += 1
        elif st == "stale":
            p0_stale.append(_case_brief(tc, reason_code=rc or "RESULT_STALE", detail=rd or "旧结果已过期，需重跑"))
        elif st in ("failed", "error", "missing_assertions"):
            p0_failed.append(_case_brief(tc, reason_code=rc or "ASSERTION_FAILED", detail=rd or "执行未通过"))
        else:
            p0_unexecuted.append(_case_brief(tc, reason_code=rc or "NOT_EXECUTED", detail=rd or "尚未执行"))

    p0_ran = sum(
        1
        for tc in mandatory_p0
        if case_state.get(tc.id) in ("passed", "failed", "error", "missing_assertions", "unverified")
    )
    p0_summary = {
        "total": len(mandatory_p0),
        "executed": p0_ran,
        "passed": p0_passed_count,
        "unexecuted_count": len(p0_unexecuted),
        "stale_count": len(p0_stale),
        "failed_count": len(p0_failed),
        "unexecuted_ids": [x["id"] for x in p0_unexecuted],
        "stale_ids": [x["id"] for x in p0_stale],
        "failed_ids": [x["id"] for x in p0_failed],
    }

    open_sev = {k: sum(1 for d in open_defects if d.severity == k) for k in ("critical", "major", "minor", "trivial")}
    is_empty_scope = len(active_cases) == 0 and len(open_defects) == 0
    has_no_valid_evidence = counts["valid_asserted"] == 0
    p0_incomplete = len(p0_unexecuted) > 0 or len(p0_stale) > 0
    p0_has_failure = len(p0_failed) > 0
    reg_incomplete = len(regression) > 0 and (reg_stats["executed"] < len(regression) or reg_stats["stale"] > 0)
    reg_pass_rate = reg_stats["pass_rate"]

    blocking_reasons: list[dict[str, Any]] = []
    if changed_inputs:
        blocking_reasons.append({
            "code": "MATERIALS_CHANGED",
            "label": "物料已更新，请重新执行 " + "、".join(sorted(changed_inputs)[:10]),
            "count": len(changed_inputs),
        })
    if open_sev["critical"] > 0:
        blocking_reasons.append(
            {
                "code": "CRITICAL_OPEN_DEFECTS",
                "label": f"存在 {open_sev['critical']} 个未修复致命缺陷",
                "count": open_sev["critical"],
            }
        )
    if p0_has_failure:
        blocking_reasons.append(
            {
                "code": "P0_FAILED",
                "label": f"{len(p0_failed)} 条 P0 用例失败/异常/断言缺失",
                "count": len(p0_failed),
                "cases": [x["code"] for x in p0_failed],
            }
        )
    if p0_unexecuted:
        blocking_reasons.append(
            {
                "code": "P0_UNEXECUTED",
                "label": f"{len(p0_unexecuted)} 条 P0 用例未执行或未审批",
                "count": len(p0_unexecuted),
                "cases": [x["code"] for x in p0_unexecuted],
            }
        )
    if p0_stale:
        blocking_reasons.append(
            {
                "code": "P0_STALE",
                "label": f"{len(p0_stale)} 条 P0 用例仅有过期旧结果，需重跑",
                "count": len(p0_stale),
                "cases": [x["code"] for x in p0_stale],
            }
        )
    if reg_pass_rate is not None and reg_pass_rate < 0.85:
        blocking_reasons.append(
            {
                "code": "REG_PASS_RATE_LOW",
                "label": f"回归通过率 {reg_pass_rate:.1%} 低于 85%",
                "count": reg_stats["executed"] - reg_stats["passed"],
            }
        )

    warning_reasons: list[dict[str, Any]] = []
    # 即使没有进入 P0 或回归池，实际执行的异常也要交给发布负责人评估。
    tracked_ids = {tc.id for tc in mandatory_p0 + regression}
    other_failures = [
        tc.code for tc in approved
        if tc.id not in tracked_ids and case_state[tc.id] in ("failed", "error")
    ]
    if other_failures:
        warning_reasons.append({
            "code": "OTHER_EXECUTION_FAILURES",
            "label": f"其他已审批用例有 {len(other_failures)} 条失败或异常",
            "count": len(other_failures),
            "cases": other_failures,
        })
    if open_sev["major"] > 0:
        warning_reasons.append({"code": "MAJOR_OPEN_DEFECTS", "label": f"存在 {open_sev['major']} 个未修复严重缺陷", "count": open_sev["major"]})
    if rule_changed_cases:
        warning_reasons.append({"code": "RULE_CHANGED_PENDING", "label": f"{len(rule_changed_cases)} 条用例因规则变更待复审", "count": len(rule_changed_cases)})
    if reg_incomplete:
        warning_reasons.append(
            {
                "code": "REG_INCOMPLETE",
                "label": f"回归用例未全部有效执行（已执行 {reg_stats['executed']}/{len(regression)}，过期 {reg_stats['stale']}）",
                "count": len(regression) - reg_stats["executed"],
            }
        )
    elif reg_pass_rate is not None and 0.85 <= reg_pass_rate < 0.95:
        warning_reasons.append({"code": "REG_PASS_RATE_WARN", "label": f"回归通过率 {reg_pass_rate:.1%}（介于 85%–95%）", "count": reg_stats["executed"] - reg_stats["passed"]})
    if counts["cleanup_failed"] > 0:
        warning_reasons.append({"code": "CLEANUP_FAILED", "label": f"{counts['cleanup_failed']} 条执行存在清理异常", "count": counts["cleanup_failed"]})
    if counts["missing_assertions"] > 0:
        warning_reasons.append({"code": "MISSING_ASSERTIONS", "label": f"{counts['missing_assertions']} 条通过结果未命中全部必测断言", "count": counts["missing_assertions"]})
    if counts["unverified"] > 0:
        warning_reasons.append({"code": "UNVERIFIED_SCRIPTS", "label": f"{counts['unverified']} 条结果来自待验证试跑脚本", "count": counts["unverified"]})

    # 单一判定源
    # 空范围无法评估。有测试范围时，已知阻断原因优先于证据不足，避免掩盖明确风险。
    if is_empty_scope:
        decision = "UNASSESSED"
    elif blocking_reasons:
        decision = "BLOCK"
    elif has_no_valid_evidence:
        decision = "UNASSESSED"
    elif warning_reasons:
        decision = "WARN"
    else:
        decision = "ALLOW"

    # 放行结论和分数分别计算。证据不全可以给出阻断结论，但不输出看似精确的分数。
    evidence_insufficient = is_empty_scope or has_no_valid_evidence or p0_incomplete or reg_incomplete
    if evidence_insufficient:
        quality_score: float | None = None
    else:
        score = 100.0
        score -= open_sev["critical"] * 35.0
        score -= open_sev["major"] * 15.0
        score -= open_sev["minor"] * 4.0
        score -= len(rule_changed_cases) * 3.0
        if reg_pass_rate is not None:
            score -= (1.0 - reg_pass_rate) * 40.0
        elif exec_stats["pass_rate"] is not None:
            score -= (1.0 - exec_stats["pass_rate"]) * 20.0
        quality_score = round(max(0.0, min(100.0, score)), 1)

    p0_detail = (
        f"执行 {p0_ran}/{len(mandatory_p0)}，通过 {p0_passed_count}/{p0_ran}"
        if len(mandatory_p0) > 0 and p0_ran > 0
        else (f"未执行（共 {len(mandatory_p0)} 条）" if len(mandatory_p0) > 0 else "无 P0 必测用例")
    )
    if p0_stale:
        p0_detail += f"，过期 {len(p0_stale)} 条"
    reg_detail = (
        f"{reg_pass_rate:.1%}（通过 {reg_stats['passed']}/{reg_stats['executed']}，执行 {reg_stats['executed']}/{len(regression)}）"
        if reg_pass_rate is not None
        else (f"待执行（回归池 {len(regression)} 条）" if len(regression) > 0 else "无回归用例")
    )
    if reg_stats["stale"] > 0:
        reg_detail += f"，过期 {reg_stats['stale']} 条"

    checklist = [
        {
            "key": "no_critical_open",
            "label": "无未修复致命缺陷",
            "severity": "block",
            "passed": open_sev["critical"] == 0,
            "detail": f"未修复致命缺陷 {open_sev['critical']} 个",
        },
        {
            "key": "p0_mandatory_pass",
            "label": "全部 P0 必测用例已有效执行且通过",
            "severity": "block",
            "passed": (not p0_incomplete) and (not p0_has_failure) and (len(mandatory_p0) > 0 or not is_empty_scope),
            "detail": p0_detail,
        },
        {
            "key": "no_major_open",
            "label": "无未修复严重缺陷",
            "severity": "warn",
            "passed": open_sev["major"] == 0,
            "detail": f"未修复严重缺陷 {open_sev['major']} 个",
        },
        {
            "key": "reg_pass_rate",
            "label": "回归用例全部有效执行且通过率 ≥ 95%",
            "severity": "block" if (reg_pass_rate is not None and reg_pass_rate < 0.85) else "warn",
            "passed": len(regression) == 0 or (not reg_incomplete and reg_pass_rate is not None and reg_pass_rate >= 0.95),
            "detail": reg_detail,
        },
        {
            "key": "no_rule_changed",
            "label": "无业务规则变更后未复审用例",
            "severity": "warn",
            "passed": len(rule_changed_cases) == 0,
            "detail": f"待复审 {len(rule_changed_cases)} 条",
        },
        {
            "key": "fp_rate",
            "label": "AI 误报率 < 20%",
            "severity": "info",
            "passed": fp_rate is None or fp_rate < 0.20,
            "detail": f"{fp_rate:.1%}" if fp_rate is not None else "暂无误报统计",
        },
    ]

    scope_prefix = "【局部范围结论】" if scope_level == "partial" else ""
    if decision == "UNASSESSED":
        summary = f"{scope_prefix}当前范围尚无有效执行证据或暂无用例，门禁处于未评估状态（不打分、不建议放行）。"
    elif decision == "BLOCK":
        reasons_txt = "；".join(r["label"] for r in blocking_reasons)
        score_txt = "证据不足未评分" if quality_score is None else f"评分 {quality_score}"
        summary = f"{scope_prefix}存在阻断项（{reasons_txt}，{score_txt}），暂不建议发布。"
    elif decision == "WARN":
        reasons_txt = "；".join(r["label"] for r in warning_reasons)
        score_txt = "证据不足未评分" if quality_score is None else f"评分 {quality_score}"
        summary = f"{scope_prefix}存在风险项（{reasons_txt}，{score_txt}），建议评估确认后有条件发布。"
    else:
        summary = f"{scope_prefix}必测范围已全部有效执行且达标（评分 {quality_score}），无阻断级未修复缺陷，建议放行发布。"

    blocking_ids = [d.id for d in open_defects if d.severity in ("critical", "major")]
    return {
        "case_state": case_state,
        "exec_stats": exec_stats,
        "reg_stats": reg_stats,
        "counts": counts,
        "p0_summary": p0_summary,
        "gate": {
            "decision": decision,
            "decision_cn": DECISION_CN.get(decision, decision),
            "scope_level": scope_level,
            "manifest_id": manifest.id if manifest else None,
            "quality_score": quality_score,
            "evidence_sufficient": not evidence_insufficient,
            "checklist": checklist,
            "blocking_reasons": blocking_reasons,
            "warning_reasons": warning_reasons,
            "blocking_defect_ids": blocking_ids,
            "p0_summary": p0_summary,
            "unexecuted_p0": p0_unexecuted,
            "stale_p0": p0_stale,
            "failed_p0": p0_failed,
            "missing_scripts": missing_script_list,
            "stale_results": stale_list,
            "skipped_cases": skipped_list,
            "error_cases": error_list,
            "missing_assertions": missing_assert_list,
            "unverified_cases": unverified_list,
            "cleanup_failed_cases": cleanup_failed_list,
            "counts": counts,
            "summary": summary,
        },
        "version_exists": True,
    }


def is_baseline_version_row(db: Session, project_id: str, version_id: str) -> bool:
    """判断指定 version_id 是否为项目基线版本。"""
    v = db.get(VersionRow, version_id)
    return bool(v and v.project_id == project_id and getattr(v, "is_baseline", False))

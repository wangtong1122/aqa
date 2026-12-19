"""缺陷中心与测试用例自定义批量导出（xlsx）。"""

from __future__ import annotations

import io
import json
import re
from datetime import datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

DEFECT_SEVERITY_LABEL = {"critical": "致命", "major": "严重", "minor": "一般", "trivial": "提示"}
DEFECT_SEVERITY_TEMPLATE = {"critical": "P1", "major": "P2", "minor": "P3", "trivial": "P4"}
DEFECT_STATUS_TEMPLATE = {
    "closed": "已验证通过",
    "open": "待修复",
    "pending_confirm": "待确认",
    "rejected_fp": "不予处理",
}
DEFECT_STATUS_LABEL = {
    "closed": "已关闭",
    "open": "未修复",
    "pending_confirm": "待确认",
    "rejected_fp": "误报驳回",
}
DEFECT_SOURCE_LABEL = {
    "executable": "可执行用例",
    "regression": "回归测试",
    "exploration": "AI 探索",
    "manual": "手动录入",
    "spec_conflict": "需求/源码冲突",
}
CASE_DIMENSION_LABEL = {
    "functional": "功能测试",
    "ux": "UI 测试",
    "unit": "单元测试",
    "security": "安全测试",
    "integration": "集成测试",
}
CASE_LEVEL_MAP = {
    "functional": "功能",
    "ux": "场景",
    "unit": "边界",
    "security": "安全",
    "integration": "组合",
}
CASE_STATUS_LABEL = {
    "draft": "草稿",
    "in_review": "待评审",
    "approved": "已生效",
    "rejected": "已淘汰",
    "rule_changed": "需重新核对",
    "deprecated": "已废弃",
}
RESULT_LABEL = {"passed": "通过", "failed": "不通过", "error": "异常", "skipped": "跳过"}

# key, 表头, 默认列宽, 是否默认导出
DEFECT_COLUMNS: list[tuple[str, str, float, bool]] = [
    ("bug_owner", "BUG归属", 9.0, True),
    ("bug_module", "BUG模块", 13.0, True),
    ("environment", "环境", 13.0, True),
    ("severity", "严重程度", 13.0, True),
    ("probability", "概率", 13.0, True),
    ("found_at", "发现时间", 14.25, True),
    ("description", "问题描述", 55.38, True),
    ("discoverer", "bug发现者", 9.0, True),
    ("fixer", "BUG修复责任人", 13.0, True),
    ("resolution", "处理结果", 13.0, True),
    ("code", "缺陷编号", 12.0, False),
    ("defect_type", "缺陷类型", 14.0, False),
    ("status_label", "缺陷状态", 12.0, False),
    ("severity_label", "严重程度说明", 12.0, False),
    ("test_case", "绑定用例", 20.0, False),
    ("source", "来源", 12.0, False),
    ("expected", "预期结果", 30.0, False),
    ("actual", "实际结果", 30.0, False),
    ("steps", "复现步骤", 30.0, False),
    ("root_cause", "根因分析", 30.0, False),
    ("evidence", "证据", 20.0, False),
    ("created_at", "创建时间", 18.0, False),
]

CASE_COLUMNS: list[tuple[str, str, float, bool]] = [
    ("module_l1", "一级模块", 18.25, True),
    ("module_l2", "二级模块", 14.0, True),
    ("module_l3", "三级模块", 20.5, True),
    ("module_l4", "四级模块", 13.0, True),
    ("title", "用例名称", 22.37, True),
    ("priority", "优先级", 13.0, True),
    ("case_type", "用例类型", 13.0, True),
    ("test_level", "测试层级", 13.0, True),
    ("preconditions", "前置条件", 47.25, True),
    ("steps", "步骤描述", 43.25, True),
    ("expected", "预期结果", 43.37, True),
    ("round1", "第一轮测试", 13.0, True),
    ("round2", "第二轮测试", 13.0, True),
    ("remark", "备注", 13.0, True),
    ("regression", "是否回归用例", 11.5, True),
    ("imported", "是否导入系统", 18.5, True),
    ("code", "用例编号", 16.0, False),
    ("module_path", "所属模块", 20.0, False),
    ("dimension", "测试维度", 12.0, False),
    ("kinds", "端面/类型", 16.0, False),
    ("actor", "测试账号", 14.0, False),
    ("requirement", "关联需求", 24.0, False),
    ("status", "用例状态", 12.0, False),
    ("version", "所属版本", 14.0, False),
    ("rule_ids", "关联规则", 20.0, False),
    ("doc_refs", "知识库依据", 24.0, False),
    ("rationale", "设计依据", 30.0, False),
    ("setup_steps", "造数步骤", 30.0, False),
    ("teardown_steps", "清理步骤", 30.0, False),
    ("created_at", "创建时间", 18.0, False),
]


def export_options(kind: str) -> dict[str, Any]:
    cols = DEFECT_COLUMNS if kind == "defects" else CASE_COLUMNS
    return {
        "kind": kind,
        "columns": [{"key": k, "label": lbl, "default": d} for k, lbl, _, d in cols],
        "default_columns": [k for k, _, _, d in cols if d],
    }


def _numbered(items: Any) -> str:
    if isinstance(items, str):
        items = [s.strip() for s in items.splitlines() if s.strip()]
    if not isinstance(items, list):
        return ""
    lines = [str(x).strip() for x in items if str(x).strip()]
    return "\n".join(f"{i}. {s}" for i, s in enumerate(lines, start=1))


def _fmt_dt(val: Any) -> str:
    if isinstance(val, datetime):
        dt = val.astimezone() if val.tzinfo else val
        return dt.strftime("%Y-%m-%d %H:%M")
    return str(val or "")


def _fmt_expectations(exps: Any) -> str:
    if not isinstance(exps, list) or not exps:
        return ""
    lines: list[str] = []
    for i, e in enumerate(exps, start=1):
        if isinstance(e, dict):
            text = str(e.get("text") or "").strip()
            kvs = e.get("key_values")
            if isinstance(kvs, list) and kvs:
                text = f"{text}（关键值：{'；'.join(str(x) for x in kvs if str(x).strip())}）"
            if text:
                lines.append(f"{i}. {text}")
        elif str(e).strip():
            lines.append(f"{i}. {str(e).strip()}")
    return "\n".join(lines)


def _preconditions_text(c: Any) -> str:
    parts: list[str] = []
    pre = [str(x).strip() for x in (getattr(c, "preconditions", None) or []) if str(x).strip()]
    setup = [str(x).strip() for x in (getattr(c, "setup_steps", None) or []) if str(x).strip()]
    if pre:
        parts.append(_numbered(pre))
    if setup:
        parts.append("造数步骤：\n" + _numbered(setup))
    return "\n".join(parts)


def defect_to_export_row(
    d: Any,
    *,
    version_name: str = "",
    test_case: Any | None = None,
    requirement: Any | None = None,
) -> dict[str, Any]:
    steps = _numbered(d.steps or [])
    desc_parts: list[str] = []
    if d.title:
        desc_parts.append(f"问题：{d.title}")
    if steps:
        desc_parts.append(steps)
    if d.expected:
        desc_parts.append(f"预期：{d.expected}")
    if d.actual:
        desc_parts.append(f"实际：{d.actual}")
    if d.root_cause:
        desc_parts.append(f"根因分析：{d.root_cause}")
    created_by = d.created_by if isinstance(d.created_by, dict) else {}
    discoverer = (
        d.confirmed_by
        or str(created_by.get("user") or created_by.get("username") or created_by.get("found_by") or "").strip()
        or "AQA平台"
    )
    fixer = str(created_by.get("fixer") or created_by.get("assignee") or "").strip()
    module = ""
    if test_case is not None and getattr(test_case, "module", ""):
        module = str(test_case.module)
    elif requirement is not None:
        module = str(getattr(requirement, "title", "") or getattr(requirement, "code", "") or "")
    if not module:
        module = str(d.defect_type or "其他")
    repro_total = int(d.repro_total or 0)
    repro_count = int(d.repro_count or 0)
    probability = "必现" if repro_total <= 0 or repro_count >= repro_total else f"偶现（{repro_count}/{repro_total}）"
    evidence = ""
    if d.evidence:
        try:
            evidence = json.dumps(d.evidence, ensure_ascii=False)[:4000]
        except Exception:  # noqa: BLE001
            evidence = str(d.evidence)[:4000]
    found_at = d.created_at
    if isinstance(found_at, datetime) and found_at.tzinfo is not None:
        found_at = found_at.astimezone().replace(tzinfo=None)
    return {
        "bug_owner": version_name,
        "bug_module": module,
        "environment": "测试环境",
        "severity": DEFECT_SEVERITY_TEMPLATE.get(str(d.severity or ""), str(d.severity or "")),
        "severity_label": DEFECT_SEVERITY_LABEL.get(str(d.severity or ""), str(d.severity or "")),
        "probability": probability,
        "found_at": found_at,
        "description": "\n".join(desc_parts),
        "discoverer": discoverer,
        "fixer": fixer,
        "resolution": DEFECT_STATUS_TEMPLATE.get(str(d.status or ""), str(d.status or "")),
        "status_label": DEFECT_STATUS_LABEL.get(str(d.status or ""), str(d.status or "")),
        "code": str(getattr(d, "code", "") or ""),
        "defect_type": str(d.defect_type or ""),
        "test_case": f"{getattr(test_case, 'code', '')} {getattr(test_case, 'title', '')}".strip() if test_case is not None else "",
        "source": DEFECT_SOURCE_LABEL.get(str(d.source_kind or ""), str(d.source_kind or "")),
        "expected": str(d.expected or ""),
        "actual": str(d.actual or ""),
        "steps": steps,
        "root_cause": str(d.root_cause or ""),
        "evidence": evidence,
        "created_at": _fmt_dt(d.created_at),
    }


def _split_module_path(module: str) -> list[str]:
    raw = str(module or "").strip()
    if not raw:
        return ["", "", "", ""]
    parts = [p.strip() for p in re.split(r"\s*(?:-|—|/|>|>|::|\|)\s*", raw) if p.strip()]
    if not parts:
        parts = [raw]
    out = (parts + ["", "", "", ""])[:4]
    return out


def _trace_doc_refs(c: Any) -> str:
    trace = c.trace if isinstance(getattr(c, "trace", None), dict) else {}
    refs = trace.get("doc_refs") or []
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, list):
        return ""
    return "\n".join(str(x).replace(".aqa-context/knowledge/", "") for x in refs if str(x).strip())


def test_case_to_export_row(
    c: Any,
    *,
    version_name: str = "",
    requirement: Any | None = None,
    round1: str = "",
    round2: str = "",
) -> dict[str, Any]:
    l1, l2, l3, l4 = _split_module_path(str(c.module or ""))
    req_text = f"{getattr(requirement, 'code', '')} {getattr(requirement, 'title', '')}".strip() if requirement is not None else ""
    note_parts: list[str] = []
    if req_text:
        note_parts.append(f"需求：{req_text}")
    if c.rationale:
        note_parts.append(f"设计依据：{c.rationale}")
    teardown = _numbered(c.teardown_steps or [])
    if teardown:
        note_parts.append(f"清理步骤：\n{teardown}")
    kinds = c.kinds if isinstance(c.kinds, list) else []
    surfaces = c.surfaces if isinstance(c.surfaces, list) else []
    regression = "是" if (bool(getattr(c, "baseline_regression", False)) or bool(getattr(c, "in_regression", False))) else ""
    return {
        "module_l1": l1,
        "module_l2": l2,
        "module_l3": l3,
        "module_l4": l4,
        "module_path": str(c.module or ""),
        "title": str(c.title or ""),
        "priority": str(c.priority or ""),
        "case_type": CASE_DIMENSION_LABEL.get(str(c.dimension or ""), str(c.dimension or "功能测试")),
        "test_level": CASE_LEVEL_MAP.get(str(c.dimension or ""), "功能"),
        "preconditions": _preconditions_text(c),
        "steps": _numbered(c.steps or []),
        "expected": _fmt_expectations(c.expectations or []),
        "round1": round1,
        "round2": round2,
        "remark": "\n".join(note_parts),
        "regression": regression,
        "imported": "是",
        "code": str(getattr(c, "code", "") or ""),
        "dimension": CASE_DIMENSION_LABEL.get(str(c.dimension or ""), str(c.dimension or "")),
        "kinds": " / ".join([*[str(x) for x in surfaces], *[str(x) for x in kinds]]),
        "actor": str(c.actor or ""),
        "requirement": req_text,
        "status": CASE_STATUS_LABEL.get(str(c.status or ""), str(c.status or "")),
        "version": version_name,
        "rule_ids": "\n".join(str(x) for x in (c.rule_ids or []) if str(x).strip()),
        "doc_refs": _trace_doc_refs(c),
        "rationale": str(c.rationale or ""),
        "setup_steps": _numbered(c.setup_steps or []),
        "teardown_steps": teardown,
        "created_at": _fmt_dt(c.created_at),
    }


_THIN = Side(style="thin", color="FF000000")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _select_columns(
    catalog: list[tuple[str, str, float, bool]], columns: list[str] | None
) -> list[tuple[str, str, float]]:
    by_key = {k: (k, lbl, width) for k, lbl, width, _ in catalog}
    default = [by_key[k] for k, _, _, d in catalog if d]
    if not columns:
        return default
    out: list[tuple[str, str, float]] = []
    seen: set[str] = set()
    # 按用户选列顺序输出且每列只出现一次。旧配置里的列全部失效时回退到默认列。
    for key in columns:
        k = str(key or "").strip()
        if k in by_key and k not in seen:
            out.append(by_key[k])
            seen.add(k)
    return out or default


def _cell_value(v: Any) -> Any:
    if v is None:
        return ""
    if isinstance(v, datetime):
        # Excel 日期单元格不保存时区，先转为本地时间再移除时区信息，保留可排序的日期类型。
        return v.astimezone().replace(tzinfo=None) if v.tzinfo else v
    if isinstance(v, (list, dict)):
        try:
            v = json.dumps(v, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            v = str(v)
    if isinstance(v, str):
        # Excel 单元格最多容纳 32767 个字符，长步骤和结构化证据只在导出副本中截断。
        return v[:32767]
    return v


def _estimate_row_height(values: list[Any], widths: list[float]) -> float:
    max_lines = 1
    for v, width in zip(values, widths, strict=False):
        if v is None:
            continue
        text = str(v)
        if not text:
            continue
        effective = max(8.0, float(width or 13) * 1.05)
        lines = 0
        for raw_line in text.splitlines() or [""]:
            # 中文按 2 个字符宽度估算，英文按 1 个估算
            display_len = sum(2 if ord(ch) > 127 else 1 for ch in raw_line)
            lines += max(1, int((display_len + effective - 1) // effective))
        max_lines = max(max_lines, lines)
    return float(min(230.0, max(24.0, max_lines * 14.5 + 6)))


def _build_workbook(
    *,
    sheet_name: str,
    catalog: list[tuple[str, str, float, bool]],
    rows: list[dict[str, Any]],
    columns: list[str] | None,
    header_fill_color: str,
    header_font_name: str,
    header_font_size: float,
    data_font_name: str,
    data_font_size: float,
    align_resolver: Any,
) -> bytes:
    cols = _select_columns(catalog, columns)
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    header_fill = PatternFill(fill_type="solid", fgColor=header_fill_color)
    header_font = Font(name=header_font_name, size=header_font_size, bold=True)
    data_font = Font(name=data_font_name, size=data_font_size)
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for c_idx, (_, label, width) in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=c_idx, value=label)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        cell.border = _BORDER
        ws.column_dimensions[get_column_letter(c_idx)].width = width
    ws.row_dimensions[1].height = 24.75 if header_fill_color == "FFFFEEAD" else 29.0

    for r_idx, row in enumerate(rows, start=2):
        values = [row.get(key) for key, _, _ in cols]
        for c_idx, (key, _, _) in enumerate(cols, start=1):
            val = _cell_value(values[c_idx - 1])
            cell = ws.cell(row=r_idx, column=c_idx, value=val)
            cell.font = data_font
            cell.border = _BORDER
            horiz, vert = align_resolver(key)
            cell.alignment = Alignment(horizontal=horiz, vertical=vert, wrap_text=True)
            if key == "found_at":
                cell.number_format = 'yyyy"年"m"月"d"日";@'
        ws.row_dimensions[r_idx].height = _estimate_row_height(values, [w for _, _, w in cols])

    last_col = get_column_letter(max(1, len(cols)))
    ws.auto_filter.ref = f"A1:{last_col}{max(1, len(rows) + 1)}"
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _defect_align(key: str) -> tuple[str, str]:
    if key in ("bug_module", "description", "steps", "expected", "actual", "root_cause", "evidence"):
        return "left", "center"
    return "center", "center"


def _case_align(key: str) -> tuple[str, str]:
    if key in ("priority", "case_type", "test_level", "regression"):
        return "center", "top"
    if key in ("round1", "round2"):
        return "center", "center"
    return "left", "top"


def build_defects_xlsx(rows: list[dict[str, Any]], columns: list[str] | None = None) -> bytes:
    return _build_workbook(
        sheet_name="BUG列表",
        catalog=DEFECT_COLUMNS,
        rows=rows,
        columns=columns,
        header_fill_color="FFFFEEAD",
        header_font_name="Arial",
        header_font_size=10.0,
        data_font_name="微软雅黑",
        data_font_size=10.0,
        align_resolver=_defect_align,
    )


def build_test_cases_xlsx(rows: list[dict[str, Any]], columns: list[str] | None = None) -> bytes:
    return _build_workbook(
        sheet_name="测试用例",
        catalog=CASE_COLUMNS,
        rows=rows,
        columns=columns,
        header_fill_color="FFD9E1F2",
        header_font_name="宋体",
        header_font_size=11.0,
        data_font_name="宋体",
        data_font_size=11.0,
        align_resolver=_case_align,
    )

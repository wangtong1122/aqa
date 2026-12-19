"""多格式历史测试用例解析管道。

支持从团队已有测试资产（华为云 CodeArts TestPlan / DevCloud 234 列宽表、禅道 / TAPD / TestRail / 飞书 / 通用 Excel & CSV、
XMind 思维导图、Word 文档、Markdown / TXT、JSON）结构化抽取历史测试用例，并生成紧凑无噪的 Markdown 与 JSON 档案，
供 AI 智能体结合本项目源码、库表、规则与账号转化为本平台标准五维测试用例。
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as ET
from markdown_it import MarkdownIt

from aqa.ingest.parser import _decode_bytes, parse_file

_MD_TABLE_PARSER = MarkdownIt("commonmark").enable("table")

LEGACY_CASE_EXTENSIONS = {
    ".xlsx",
    ".csv",
    ".json",
    ".xmind",
    ".md",
    ".markdown",
    ".txt",
    ".docx",
    ".doc",
}

_MAX_EXCEL_ROWS = 5000
_GENERIC_MODULES = {"", "其他", "其它", "默认", "未分类", "-", "无", "none", "other", "default"}

# 列名归一化后的别名表
_HEADER_ALIASES: dict[str, set[str]] = {
    "depth": {"depth", "层级", "目录层级"},
    "feature_name": {"特性名称", "特性", "featurename", "feature"},
    "title": {
        "用例名称",
        "用例标题",
        "测试用例名称",
        "测试用例标题",
        "标题",
        "测试点",
        "场景名称",
        "casetitle",
        "casename",
        "testcasename",
        "testcasetitle",
        "title",
        "name",
        "summary",
    },
    "legacy_code": {
        "用例编号",
        "测试用例编号",
        "用例id",
        "编号",
        "caseid",
        "casecode",
        "testcaseid",
        "id",
        "code",
        "key",
    },
    "module": {
        "模块",
        "所属模块",
        "功能模块",
        "子模块",
        "业务模块",
        "module",
        "component",
        "submodule",
    },
    "directory": {
        "归属目录",
        "用例目录",
        "目录",
        "分组",
        "测试集",
        "suite",
        "folder",
        "section",
        "directory",
    },
    "raw_type": {
        "用例类型",
        "测试类型",
        "类型",
        "维度",
        "测试维度",
        "type",
        "casetype",
        "testtype",
        "category",
        "dimension",
    },
    "raw_priority": {
        "用例等级",
        "优先级",
        "重要级别",
        "等级",
        "级别",
        "priority",
        "level",
        "severity",
    },
    "req_code": {
        "需求编号",
        "需求id",
        "关联需求id",
        "关联需求编号",
        "storyid",
        "requirementid",
        "requirementcode",
        "issuekey",
    },
    "req_title": {
        "需求名称",
        "关联需求",
        "相关研发需求",
        "所属需求",
        "需求标题",
        "story",
        "requirement",
        "requirementname",
        "requirementtitle",
    },
    "description": {
        "描述",
        "用例描述",
        "摘要",
        "说明",
        "备注",
        "description",
        "objective",
        "remark",
    },
    "preconditions": {
        "前置条件",
        "预置条件",
        "前提条件",
        "前置",
        "precondition",
        "preconditions",
    },
    "tags": {
        "标签",
        "关键词",
        "关键字",
        "keywords",
        "tags",
        "labels",
    },
    "steps_single": {
        "测试步骤",
        "操作步骤",
        "步骤",
        "执行步骤",
        "步骤描述",
        "steps",
        "step",
        "action",
        "actions",
        "teststeps",
    },
    "expected_single": {
        "预期结果",
        "预期",
        "期望结果",
        "期望",
        "expected",
        "expectedresult",
        "expectedresults",
        "expectations",
    },
}

_STEP_PAIR_STEP_RE = re.compile(r"^(?:测试|操作|执行)?步骤[_\s-]*(\d+)$|^step[_\s-]*(\d+)$", re.IGNORECASE)
_STEP_PAIR_EXP_RE = re.compile(
    r"^(?:预期|期望)(?:结果)?[_\s-]*(\d+)$|^expected(?:[_\s-]*result)?[_\s-]*(\d+)$",
    re.IGNORECASE,
)


@dataclass
class LegacyStepPair:
    step: str = ""
    expected: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"step": self.step, "expected": self.expected}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LegacyStepPair:
        return cls(
            step=str(data.get("step") or "").strip(),
            expected=str(data.get("expected") or "").strip(),
        )


@dataclass
class LegacyCaseItem:
    index: int
    source_file: str
    title: str
    sheet_name: str = ""
    legacy_code: str = ""
    module: str = ""
    directory: str = ""
    raw_type: str = ""
    dimension_hint: str = "functional"
    raw_priority: str = ""
    priority_hint: str = "P1"
    req_code: str = ""
    req_title: str = ""
    description: str = ""
    preconditions: list[str] = field(default_factory=list)
    step_pairs: list[LegacyStepPair] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    @property
    def ref_key(self) -> str:
        return self.legacy_code.strip() or f"#{self.index}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "ref_key": self.ref_key,
            "source_file": self.source_file,
            "sheet_name": self.sheet_name,
            "legacy_code": self.legacy_code,
            "title": self.title,
            "module": self.module,
            "directory": self.directory,
            "raw_type": self.raw_type,
            "dimension_hint": self.dimension_hint,
            "raw_priority": self.raw_priority,
            "priority_hint": self.priority_hint,
            "req_code": self.req_code,
            "req_title": self.req_title,
            "description": self.description,
            "preconditions": list(self.preconditions),
            "step_pairs": [sp.to_dict() for sp in self.step_pairs],
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LegacyCaseItem:
        raw_pairs = data.get("step_pairs") or []
        pairs = [LegacyStepPair.from_dict(p) for p in raw_pairs if isinstance(p, dict)]
        return cls(
            index=int(data.get("index") or 1),
            source_file=str(data.get("source_file") or ""),
            sheet_name=str(data.get("sheet_name") or ""),
            legacy_code=str(data.get("legacy_code") or ""),
            title=str(data.get("title") or ""),
            module=str(data.get("module") or ""),
            directory=str(data.get("directory") or ""),
            raw_type=str(data.get("raw_type") or ""),
            dimension_hint=str(data.get("dimension_hint") or "functional"),
            raw_priority=str(data.get("raw_priority") or ""),
            priority_hint=str(data.get("priority_hint") or "P1"),
            req_code=str(data.get("req_code") or ""),
            req_title=str(data.get("req_title") or ""),
            description=str(data.get("description") or ""),
            preconditions=[str(x).strip() for x in (data.get("preconditions") or []) if str(x).strip()],
            step_pairs=pairs,
            tags=[str(x).strip() for x in (data.get("tags") or []) if str(x).strip()],
        )


@dataclass
class LegacyCasesParseReport:
    cases: list[LegacyCaseItem] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    unstructured_docs: list[dict[str, str]] = field(default_factory=list)
    detected_requirements: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cases": [c.to_dict() for c in self.cases],
            "files": list(self.files),
            "unstructured_docs": list(self.unstructured_docs),
            "detected_requirements": list(self.detected_requirements),
            "stats": dict(self.stats),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LegacyCasesParseReport:
        cases = [LegacyCaseItem.from_dict(c) for c in (data.get("cases") or []) if isinstance(c, dict)]
        report = cls(
            cases=cases,
            files=list(data.get("files") or []),
            unstructured_docs=[
                {"filename": str(d.get("filename") or ""), "markdown": str(d.get("markdown") or "")}
                for d in (data.get("unstructured_docs") or [])
                if isinstance(d, dict)
            ],
            detected_requirements=list(data.get("detected_requirements") or []),
            stats=dict(data.get("stats") or {}),
        )
        if not report.stats or not report.detected_requirements:
            _recompute_report_aggregates(report)
        return report


def _norm_header(raw: Any) -> str:
    text = "" if raw is None else str(raw).strip()
    text = re.sub(r"[\s_\-\*＊:：()（）\[\]【】]+", "", text).lower()
    return text


def normalize_legacy_priority(raw: str) -> str:
    """将常见外部用例等级（Priority 0..4 / P0..P4 / 0..4 / 紧急/高/中/低）归一化为 P0~P3。"""
    s = (raw or "").strip().lower()
    if not s:
        return "P1"
    if re.search(r"(?:^|\b)(?:priority\s*|p|l)?0(?:\b|$)", s) or any(
        k in s for k in ("紧急", "最高", "致命", "critical", "blocker", "urgent")
    ):
        return "P0"
    if re.search(r"(?:^|\b)(?:priority\s*|p|l)?1(?:\b|$)", s) or any(
        k in s for k in ("高", "重要", "high", "major")
    ):
        return "P1"
    if re.search(r"(?:^|\b)(?:priority\s*|p|l)?2(?:\b|$)", s) or any(
        k in s for k in ("中", "一般", "普通", "medium", "normal")
    ):
        return "P2"
    if re.search(r"(?:^|\b)(?:priority\s*|p|l)?[34](?:\b|$)", s) or any(
        k in s for k in ("低", "轻微", "low", "minor", "trivial")
    ):
        return "P3"
    return "P1"


def infer_legacy_dimension(raw_type: str, title: str = "", steps_text: str = "") -> str:
    """将历史用例类型/标题推断映射至本平台五维分类（functional|ux|unit|security|integration）。"""
    t = (raw_type or "").strip().lower()
    if t in {"functional", "ux", "unit", "security", "integration"}:
        return t
    if any(k in t for k in ("安全", "权限", "越权", "鉴权", "注入", "security", "auth", "permission")):
        return "security"
    if any(k in t for k in ("易用", "体验", "交互", "界面", "兼容", "样式", "布局", "ux", "ui", "usability", "compat")):
        return "ux"
    if any(k in t for k in ("集成", "联调", "跨端", "协同", "端到端", "integration", "e2e")):
        return "integration"
    if any(k in t for k in ("单元", "边界", "规则", "计算", "性能", "可靠", "稳定", "unit", "boundary", "perf")):
        return "unit"
    if any(k in t for k in ("功能", "业务", "functional", "feature")):
        return "functional"

    # raw_type 为空时，按标题与步骤语义辅助推断
    combined = f"{title} {steps_text}".lower()
    if any(k in combined for k in ("越权", "未授权", "权限拦截", "敏感字", "sql注入", "xss", "csrf", "cookie", "token伪造")):
        return "security"
    if any(k in combined for k in ("跨端", "多端", "联动", "同步到员工端", "回调")):
        return "integration"
    if any(k in combined for k in ("样式", "布局", "提示文案", "交互体验", "响应式", "遮挡")):
        return "ux"
    return "functional"


def infer_legacy_module(raw_module: str, directory: str, title: str, req_title: str) -> str:
    """综合模块列、目录列与标题前缀提取可读业务模块名。"""
    m = (raw_module or "").strip()
    if m.lower() not in _GENERIC_MODULES:
        return m[:120]
    d = (directory or "").strip()
    if d.lower() not in _GENERIC_MODULES:
        return d[:120]
    for src in (title, req_title):
        s = (src or "").strip()
        if not s:
            continue
        br = re.match(r"^[【\[]([^】\]]{1,36})[】\]]", s)
        if br:
            cand = br.group(1).strip()
            if cand.lower() not in _GENERIC_MODULES:
                return cand[:120]
    # 标题中存在短后缀如 "...-AI供应商平台" 或短前缀如 "用户管理-..."
    if title and "-" in title:
        parts = [p.strip() for p in title.split("-") if p.strip()]
        if parts and 2 <= len(parts[0]) <= 24:
            return parts[0]
    return d[:120] if d else ""


def _split_multiline_items(text: str) -> list[str]:
    raw = (text or "").strip()
    if not raw:
        return []
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    if len(lines) > 1:
        return lines
    # 尝试拆分单行中 "1、... 2、..." 或 "1. ... 2. ..."（仅当包含序号 2 时拆分）
    if re.search(r"(?:^|\s)2[.、)）]\s*", raw):
        chunks = re.split(r"(?=(?:^|\s)\d+[.、)）]\s*)", raw)
        cleaned = [c.strip() for c in chunks if c.strip()]
        if len(cleaned) > 1:
            return cleaned
    return [raw]


def _pair_single_column_steps(steps_raw: str, expected_raw: str) -> list[LegacyStepPair]:
    steps = _split_multiline_items(steps_raw)
    exps = _split_multiline_items(expected_raw)
    if not steps and not exps:
        return []
    # 源表的步骤和预期可能不等长。保留较长一侧的尾项，用空串标明另一侧缺失。
    count = max(len(steps), len(exps))
    pairs: list[LegacyStepPair] = []
    for i in range(count):
        s = steps[i] if i < len(steps) else ""
        e = exps[i] if i < len(exps) else ""
        if s or e:
            pairs.append(LegacyStepPair(step=s, expected=e))
    return pairs


def _split_tags(raw: str) -> list[str]:
    s = (raw or "").strip()
    if not s:
        return []
    return [t.strip() for t in re.split(r"[,，;；|/]+", s) if t.strip()]


def _match_header_row(rows: list[list[str]]) -> tuple[int, dict[str, int], dict[int, int], dict[int, int]] | None:
    """在前 10 行中定位最像测试用例表头的行，返回 (header_idx, field_cols, step_cols, exp_cols)。"""
    best_score = 0
    best_match: tuple[int, dict[str, int], dict[int, int], dict[int, int]] | None = None

    for r_idx, row in enumerate(rows[:10]):
        field_cols: dict[str, int] = {}
        step_cols: dict[int, int] = {}
        exp_cols: dict[int, int] = {}
        for c_idx, cell in enumerate(row):
            raw_cell = (cell or "").strip()
            if not raw_cell:
                continue
            # 先识别带序号的列，按编号配对步骤和预期，避免列顺序变化或中间缺列导致错配。
            m_step = _STEP_PAIR_STEP_RE.match(raw_cell)
            if m_step:
                num = int(m_step.group(1) or m_step.group(2))
                step_cols.setdefault(num, c_idx)
                continue
            m_exp = _STEP_PAIR_EXP_RE.match(raw_cell)
            if m_exp:
                num = int(m_exp.group(1) or m_exp.group(2))
                exp_cols.setdefault(num, c_idx)
                continue
            norm = _norm_header(raw_cell)
            if not norm:
                continue
            for field_name, aliases in _HEADER_ALIASES.items():
                if norm in aliases and field_name not in field_cols:
                    field_cols[field_name] = c_idx
                    break

        # 必须至少匹配到 title，或同时匹配到步骤与预期列
        has_title = "title" in field_cols
        has_steps = bool(step_cols) or ("steps_single" in field_cols)
        has_exp = bool(exp_cols) or ("expected_single" in field_cols)
        if not has_title and not (has_steps and has_exp):
            continue

        # 导出表可能在正式表头前带有说明行。优先选字段最完整的一行，同分时保留更早的候选。
        score = len(field_cols) * 2 + (3 if has_title else 0) + (2 if has_steps else 0) + (2 if has_exp else 0)
        if score > best_score:
            best_score = score
            best_match = (r_idx, field_cols, step_cols, exp_cols)

    return best_match


def _parse_tabular_rows(
    rows: list[list[str]],
    *,
    source_file: str,
    sheet_name: str = "",
) -> tuple[list[LegacyCaseItem], str]:
    """解析二维表格数据为历史用例列表，返回 (cases, format_hint)。"""
    if not rows:
        return [], ""
    matched = _match_header_row(rows)
    if not matched:
        return [], ""

    header_idx, field_cols, step_cols, exp_cols = matched
    pair_nums = sorted(set(step_cols) | set(exp_cols))
    is_codearts = "depth" in field_cols and bool(pair_nums)
    fmt_hint = "codearts_excel" if is_codearts else ("paired_steps_table" if pair_nums else "standard_table")

    def _cell(row: list[str], col_idx: int | None) -> str:
        if col_idx is None or col_idx >= len(row):
            return ""
        return (row[col_idx] or "").strip()

    cases: list[LegacyCaseItem] = []
    dir_stack: dict[int, str] = {}

    for row in rows[header_idx + 1 :]:
        if not any((c or "").strip() for c in row):
            continue

        depth_raw = _cell(row, field_cols.get("depth"))
        depth_dots = len(depth_raw) if depth_raw and set(depth_raw) == {"."} else 0
        feature_name = _cell(row, field_cols.get("feature_name"))
        title = _cell(row, field_cols.get("title"))
        legacy_code = _cell(row, field_cols.get("legacy_code"))
        raw_dir = _cell(row, field_cols.get("directory"))

        # 提取本行步骤与预期
        row_pairs: list[LegacyStepPair] = []
        if pair_nums:
            for num in pair_nums:
                s_val = _cell(row, step_cols.get(num))
                e_val = _cell(row, exp_cols.get(num))
                if s_val or e_val:
                    row_pairs.append(LegacyStepPair(step=s_val, expected=e_val))
        if not row_pairs:
            s_single = _cell(row, field_cols.get("steps_single"))
            e_single = _cell(row, field_cols.get("expected_single"))
            row_pairs = _pair_single_column_steps(s_single, e_single)

        # 处理无标题行：区分目录层级节点（CodeArts Depth）与多行续行步骤（ZenTao/TestRail）
        if not title:
            if row_pairs and cases and not legacy_code and depth_dots == 0 and not feature_name:
                cases[-1].step_pairs.extend(row_pairs)
                continue
            if depth_dots > 0 and feature_name:
                # 进入同级或上级的新目录时，丢弃旧分支的后代，避免后续用例继承上一目录的路径。
                dir_stack = {k: v for k, v in dir_stack.items() if k < depth_dots}
                dir_stack[depth_dots] = feature_name
            elif feature_name and not row_pairs:
                dir_stack[1] = feature_name
            continue

        # 构建归属目录
        if raw_dir:
            directory = raw_dir
        elif depth_dots > 0 and dir_stack:
            ancestors = [v for k, v in sorted(dir_stack.items()) if k < depth_dots and v]
            directory = "/".join(ancestors)
        else:
            directory = feature_name

        raw_module = _cell(row, field_cols.get("module"))
        raw_type = _cell(row, field_cols.get("raw_type"))
        raw_priority = _cell(row, field_cols.get("raw_priority"))
        req_code = _cell(row, field_cols.get("req_code"))
        req_title = _cell(row, field_cols.get("req_title"))
        description = _cell(row, field_cols.get("description"))
        preconds = _split_multiline_items(_cell(row, field_cols.get("preconditions")))
        tags = _split_tags(_cell(row, field_cols.get("tags")))

        steps_concat = " ".join(f"{p.step} {p.expected}" for p in row_pairs)
        module = infer_legacy_module(raw_module, directory, title, req_title)
        dim_hint = infer_legacy_dimension(raw_type, title, steps_concat)
        prio_hint = normalize_legacy_priority(raw_priority)

        cases.append(
            LegacyCaseItem(
                index=0,  # 汇总后统一编号
                source_file=source_file,
                sheet_name=sheet_name,
                legacy_code=legacy_code,
                title=title[:300],
                module=module,
                directory=directory,
                raw_type=raw_type,
                dimension_hint=dim_hint,
                raw_priority=raw_priority,
                priority_hint=prio_hint,
                req_code=req_code,
                req_title=req_title,
                description=description,
                preconditions=preconds,
                step_pairs=row_pairs,
                tags=tags,
            )
        )

    return cases, fmt_hint


def _parse_xlsx_cases(path: Path, display_name: str) -> tuple[list[LegacyCaseItem], str]:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    all_cases: list[LegacyCaseItem] = []
    formats: list[str] = []
    try:
        for sname in wb.sheetnames:
            ws = wb[sname]
            rows: list[list[str]] = []
            for raw_row in ws.iter_rows(values_only=True, max_row=_MAX_EXCEL_ROWS):
                vals = ["" if v is None else str(v).strip() for v in raw_row]
                if any(vals):
                    rows.append(vals)
            if not rows:
                continue
            sheet_cases, fmt = _parse_tabular_rows(rows, source_file=display_name, sheet_name=sname)
            if sheet_cases:
                all_cases.extend(sheet_cases)
                if fmt and fmt not in formats:
                    formats.append(fmt)
    finally:
        wb.close()
    return all_cases, (formats[0] if formats else "excel")


def _parse_csv_cases(path: Path, display_name: str) -> tuple[list[LegacyCaseItem], str]:
    text = _decode_bytes(path.read_bytes())
    rows = [[(c or "").strip() for c in r] for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    cases, fmt = _parse_tabular_rows(rows, source_file=display_name)
    return cases, fmt or "csv"


def _parse_json_cases(path: Path, display_name: str) -> tuple[list[LegacyCaseItem], str]:
    raw_data = json.loads(_decode_bytes(path.read_bytes()))
    if isinstance(raw_data, list):
        items = raw_data
    elif isinstance(raw_data, dict):
        items = (
            raw_data.get("cases")
            or raw_data.get("test_cases")
            or raw_data.get("items")
            or raw_data.get("data")
            or []
        )
    else:
        items = []

    cases: list[LegacyCaseItem] = []
    for obj in items:
        if not isinstance(obj, dict):
            continue
        title = str(
            obj.get("title")
            or obj.get("name")
            or obj.get("用例名称")
            or obj.get("用例标题")
            or obj.get("summary")
            or ""
        ).strip()
        if not title:
            continue
        legacy_code = str(obj.get("legacy_code") or obj.get("code") or obj.get("id") or obj.get("用例编号") or "").strip()
        directory = str(obj.get("directory") or obj.get("归属目录") or obj.get("suite") or "").strip()
        raw_module = str(obj.get("module") or obj.get("模块") or obj.get("feature") or "").strip()
        raw_type = str(obj.get("raw_type") or obj.get("dimension") or obj.get("type") or obj.get("用例类型") or "").strip()
        raw_priority = str(obj.get("raw_priority") or obj.get("priority") or obj.get("用例等级") or "").strip()
        req_code = str(obj.get("req_code") or obj.get("requirement_code") or obj.get("需求编号") or "").strip()
        req_title = str(obj.get("req_title") or obj.get("requirement_title") or obj.get("需求名称") or "").strip()
        description = str(obj.get("description") or obj.get("rationale") or obj.get("描述") or "").strip()

        raw_pre = obj.get("preconditions") or obj.get("前置条件") or []
        preconds = (
            [str(x).strip() for x in raw_pre if str(x).strip()]
            if isinstance(raw_pre, list)
            else _split_multiline_items(str(raw_pre))
        )

        pairs: list[LegacyStepPair] = []
        if isinstance(obj.get("step_pairs"), list):
            for sp in obj["step_pairs"]:
                if isinstance(sp, dict):
                    p = LegacyStepPair.from_dict(sp)
                    if p.step or p.expected:
                        pairs.append(p)
        else:
            raw_steps = obj.get("steps") or obj.get("测试步骤") or []
            raw_exps = obj.get("expectations") or obj.get("expected") or obj.get("预期结果") or []
            step_list = (
                [str(x).strip() for x in raw_steps if str(x).strip()]
                if isinstance(raw_steps, list)
                else _split_multiline_items(str(raw_steps))
            )
            exp_list: list[str] = []
            if isinstance(raw_exps, list):
                for e in raw_exps:
                    if isinstance(e, dict):
                        txt = str(e.get("text") or e.get("expected") or "").strip()
                        if txt:
                            exp_list.append(txt)
                    elif str(e).strip():
                        exp_list.append(str(e).strip())
            else:
                exp_list = _split_multiline_items(str(raw_exps))
            for i in range(max(len(step_list), len(exp_list))):
                s = step_list[i] if i < len(step_list) else ""
                e = exp_list[i] if i < len(exp_list) else ""
                if s or e:
                    pairs.append(LegacyStepPair(step=s, expected=e))

        raw_tags = obj.get("tags") or obj.get("标签") or []
        tags = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, list)
            else _split_tags(str(raw_tags))
        )

        steps_concat = " ".join(f"{p.step} {p.expected}" for p in pairs)
        cases.append(
            LegacyCaseItem(
                index=0,
                source_file=display_name,
                legacy_code=legacy_code,
                title=title[:300],
                module=infer_legacy_module(raw_module, directory, title, req_title),
                directory=directory,
                raw_type=raw_type,
                dimension_hint=infer_legacy_dimension(raw_type, title, steps_concat),
                raw_priority=raw_priority,
                priority_hint=normalize_legacy_priority(raw_priority),
                req_code=req_code,
                req_title=req_title,
                description=description,
                preconditions=preconds,
                step_pairs=pairs,
                tags=tags,
            )
        )
    return cases, "json"


def _xmind_node_children_json(node: dict[str, Any]) -> list[dict[str, Any]]:
    ch = node.get("children")
    if isinstance(ch, dict):
        attached = ch.get("attached")
        if isinstance(attached, list):
            return [c for c in attached if isinstance(c, dict)]
    elif isinstance(ch, list):
        return [c for c in ch if isinstance(c, dict)]
    return []


def _extract_xmind_paths_json(node: dict[str, Any], prefix: list[str], out: list[list[str]]) -> None:
    title = str(node.get("title") or "").strip()
    cur = [*prefix, title] if title else list(prefix)
    children = _xmind_node_children_json(node)
    if not children:
        if cur:
            out.append(cur)
        return
    for child in children:
        _extract_xmind_paths_json(child, cur, out)


def _extract_xmind_paths_xml(elem: Element, prefix: list[str], out: list[list[str]]) -> None:
    title_el = next((c for c in elem if c.tag.endswith("title")), None)
    title = (title_el.text or "").strip() if title_el is not None else ""
    cur = [*prefix, title] if title else list(prefix)
    child_topics: list[ET.Element] = []
    for sub in elem:
        if sub.tag.endswith("children"):
            for topics_grp in sub:
                if topics_grp.tag.endswith("topics"):
                    for tp in topics_grp:
                        if tp.tag.endswith("topic"):
                            child_topics.append(tp)
    if not child_topics:
        if cur:
            out.append(cur)
        return
    for child in child_topics:
        _extract_xmind_paths_xml(child, cur, out)


def _parse_xmind_cases(path: Path, display_name: str) -> tuple[list[LegacyCaseItem], str]:
    paths: list[tuple[str, list[str]]] = []
    with zipfile.ZipFile(str(path), "r") as zf:
        names = set(zf.namelist())
        if "content.json" in names:
            sheets = json.loads(zf.read("content.json").decode("utf-8", errors="replace"))
            if isinstance(sheets, dict):
                sheets = [sheets]
            for sheet in sheets or []:
                if not isinstance(sheet, dict):
                    continue
                sname = str(sheet.get("title") or "").strip()
                root = sheet.get("rootTopic")
                if isinstance(root, dict):
                    local_paths: list[list[str]] = []
                    _extract_xmind_paths_json(root, [], local_paths)
                    for lp in local_paths:
                        paths.append((sname, lp))
        elif "content.xml" in names:
            root_xml = ET.fromstring(zf.read("content.xml"))
            for sheet in root_xml:
                if not sheet.tag.endswith("sheet"):
                    continue
                sname_el = next((c for c in sheet if c.tag.endswith("title")), None)
                sname = (sname_el.text or "").strip() if sname_el is not None else ""
                root_topic = next((c for c in sheet if c.tag.endswith("topic")), None)
                if root_topic is not None:
                    local_paths = []
                    _extract_xmind_paths_xml(root_topic, [], local_paths)
                    for lp in local_paths:
                        paths.append((sname, lp))

    cases: list[LegacyCaseItem] = []
    for sname, nodes in paths:
        if not nodes:
            continue
        # 典型思维导图路径：[根节点(模块/需求), 子模块..., 用例标题, 预期结果] 或 [根节点, 用例标题]
        if len(nodes) == 1:
            title = nodes[0]
            directory = sname
            pairs: list[LegacyStepPair] = []
        elif len(nodes) == 2:
            directory = nodes[0]
            title = nodes[1]
            pairs = []
        else:
            directory = "/".join(nodes[:-2])
            title = nodes[-2]
            expected = nodes[-1]
            pairs = [LegacyStepPair(step=title, expected=expected)]

        prio = "P1"
        m_prio = re.search(r"\b(P[0-3])\b", " ".join(nodes), flags=re.IGNORECASE)
        if m_prio:
            prio = m_prio.group(1).upper()

        module = infer_legacy_module("", directory, title, nodes[0] if nodes else "")
        dim_hint = infer_legacy_dimension("", title, " ".join(nodes))
        cases.append(
            LegacyCaseItem(
                index=0,
                source_file=display_name,
                sheet_name=sname,
                title=title[:300],
                module=module,
                directory=directory,
                dimension_hint=dim_hint,
                priority_hint=prio,
                step_pairs=pairs,
            )
        )
    return cases, "xmind"


def _extract_markdown_tables(md_text: str) -> list[list[list[str]]]:
    """使用 `markdown-it-py` 从 Markdown 文本中提取所有 GFM 表格（自动忽略代码块内的管道符）。"""
    tokens = _MD_TABLE_PARSER.parse(md_text or "")
    tables: list[list[list[str]]] = []
    cur_table: list[list[str]] = []
    cur_row: list[str] = []
    in_table = False
    i = 0
    n = len(tokens)
    while i < n:
        tt = tokens[i].type
        if tt == "table_open":
            in_table = True
            cur_table = []
        elif tt == "table_close":
            if len(cur_table) >= 2:
                tables.append(cur_table)
            in_table = False
            cur_table = []
        elif in_table and tt == "tr_open":
            cur_row = []
        elif in_table and tt == "tr_close":
            cur_table.append(cur_row)
            cur_row = []
        elif in_table and tt in ("th_open", "td_open"):
            cell_text = ""
            if i + 1 < n and tokens[i + 1].type == "inline":
                cell_text = (tokens[i + 1].content or "").strip()
            cur_row.append(cell_text)
        i += 1
    return tables


def _parse_docx_or_text_cases(path: Path, display_name: str) -> tuple[list[LegacyCaseItem], str, str]:
    """解析 .docx / .doc / .md / .txt，返回 (structured_cases, raw_markdown_fallback, format_hint)。"""
    ext = path.suffix.lower()
    cases: list[LegacyCaseItem] = []
    fmt_hint = ext.lstrip(".")

    if ext == ".docx":
        import docx

        doc = docx.Document(str(path))
        for idx, table in enumerate(doc.tables, start=1):
            t_rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            t_rows = [r for r in t_rows if any(r)]
            t_cases, tfmt = _parse_tabular_rows(t_rows, source_file=display_name, sheet_name=f"表格{idx}")
            if t_cases:
                cases.extend(t_cases)
                fmt_hint = f"docx_{tfmt}"

    pr = parse_file(path)
    md_text = (pr.markdown or "").strip()

    if not cases and md_text:
        for idx, tbl in enumerate(_extract_markdown_tables(md_text), start=1):
            t_cases, tfmt = _parse_tabular_rows(tbl, source_file=display_name, sheet_name=f"表{idx}")
            if t_cases:
                cases.extend(t_cases)
                fmt_hint = f"{ext.lstrip('.')}_{tfmt}"

    fallback_md = md_text if not cases else ""
    return cases, fallback_md, fmt_hint


def _recompute_report_aggregates(report: LegacyCasesParseReport) -> None:
    by_dim: Counter[str] = Counter()
    by_prio: Counter[str] = Counter()
    by_mod: Counter[str] = Counter()
    req_buckets: dict[tuple[str, str], int] = {}

    for idx, c in enumerate(report.cases, start=1):
        c.index = idx
        by_dim[c.dimension_hint or "functional"] += 1
        by_prio[c.priority_hint or "P1"] += 1
        by_mod[c.module or "未分类"] += 1
        rc = c.req_code.strip()
        rt = c.req_title.strip()
        if rc or rt:
            key = (rc, rt)
            req_buckets[key] = req_buckets.get(key, 0) + 1

    report.detected_requirements = [
        {"code": rc, "title": rt, "case_count": cnt}
        for (rc, rt), cnt in req_buckets.items()
    ]
    report.stats = {
        "total_cases": len(report.cases),
        "by_dimension": dict(by_dim),
        "by_priority": dict(by_prio),
        "by_module": dict(by_mod.most_common(20)),
    }


def parse_legacy_cases_files(file_entries: list[tuple[str, Path]]) -> LegacyCasesParseReport:
    """批量解析上传的历史测试用例文件集合，返回聚合报告。"""
    report = LegacyCasesParseReport()

    for display_name, saved_path in file_entries:
        ext = saved_path.suffix.lower()
        if ext not in LEGACY_CASE_EXTENSIONS:
            report.files.append(
                {
                    "filename": display_name,
                    "ext": ext,
                    "status": "failed",
                    "case_count": 0,
                    "format_detected": "",
                    "error": f"不支持的用例文件格式: {ext}",
                }
            )
            continue

        try:
            extracted: list[LegacyCaseItem] = []
            fallback_md = ""
            fmt_detected = ext.lstrip(".")

            if ext == ".xlsx":
                extracted, fmt_detected = _parse_xlsx_cases(saved_path, display_name)
                if not extracted:
                    # 兜底用通用解析，防止非标准表头 Excel 丢数据
                    pr = parse_file(saved_path)
                    fallback_md = (pr.markdown or "").strip()
            elif ext == ".csv":
                extracted, fmt_detected = _parse_csv_cases(saved_path, display_name)
                if not extracted:
                    pr = parse_file(saved_path)
                    fallback_md = (pr.markdown or "").strip()
            elif ext == ".json":
                extracted, fmt_detected = _parse_json_cases(saved_path, display_name)
                if not extracted:
                    fallback_md = _decode_bytes(saved_path.read_bytes()).strip()
            elif ext == ".xmind":
                extracted, fmt_detected = _parse_xmind_cases(saved_path, display_name)
            else:
                extracted, fallback_md, fmt_detected = _parse_docx_or_text_cases(saved_path, display_name)

            report.cases.extend(extracted)
            if fallback_md:
                report.unstructured_docs.append({"filename": display_name, "markdown": fallback_md})

            status = "parsed" if extracted else ("partial" if fallback_md else "failed")
            err = "" if status != "failed" else "未在文件中识别到有效的测试用例行或正文内容"
            report.files.append(
                {
                    "filename": display_name,
                    "ext": ext,
                    "status": status,
                    "case_count": len(extracted),
                    "format_detected": fmt_detected,
                    "error": err,
                }
            )
        except Exception as exc:  # noqa: BLE001
            report.files.append(
                {
                    "filename": display_name,
                    "ext": ext,
                    "status": "failed",
                    "case_count": 0,
                    "format_detected": "",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    _recompute_report_aggregates(report)
    return report


def filter_legacy_report(
    report: LegacyCasesParseReport,
    selected_indices: list[int] | None = None,
) -> LegacyCasesParseReport:
    """按用户勾选的原用例序号过滤报告（保留原 index 以便前后端与溯源对齐）。"""
    # None 表示整批导入，空列表表示不选结构化条目。非结构化文档没有行号，两种情况下都保留。
    if selected_indices is None:
        cases = list(report.cases)
    else:
        wanted = {int(i) for i in selected_indices}
        cases = [c for c in report.cases if c.index in wanted]

    filtered = LegacyCasesParseReport(
        cases=cases,
        files=list(report.files),
        unstructured_docs=list(report.unstructured_docs),
    )
    # 统计聚合但保留每条原 index 稳定不变
    by_dim: Counter[str] = Counter()
    by_prio: Counter[str] = Counter()
    by_mod: Counter[str] = Counter()
    req_buckets: dict[tuple[str, str], int] = {}
    for c in filtered.cases:
        by_dim[c.dimension_hint or "functional"] += 1
        by_prio[c.priority_hint or "P1"] += 1
        by_mod[c.module or "未分类"] += 1
        rc, rt = c.req_code.strip(), c.req_title.strip()
        if rc or rt:
            req_buckets[(rc, rt)] = req_buckets.get((rc, rt), 0) + 1
    filtered.detected_requirements = [
        {"code": rc, "title": rt, "case_count": cnt}
        for (rc, rt), cnt in req_buckets.items()
    ]
    filtered.stats = {
        "total_cases": len(filtered.cases),
        "by_dimension": dict(by_dim),
        "by_priority": dict(by_prio),
        "by_module": dict(by_mod.most_common(20)),
    }
    return filtered


def render_legacy_cases_markdown(report: LegacyCasesParseReport) -> str:
    """将结构化历史测试用例渲染为紧凑、清晰、无冗余空列的 Markdown 档案，供 AI 智能体研读与知识库归档。"""
    file_names = [f["filename"] for f in report.files if f.get("filename")]
    lines: list[str] = [
        f"# 导入历史测试用例档案（共 {len(report.cases)} 条结构化用例"
        + (f"，另含 {len(report.unstructured_docs)} 份自由文本资料" if report.unstructured_docs else "")
        + "）\n",
        f"- 来源文件：{', '.join(file_names) if file_names else '未知'}",
        f"- 维度分布：{json.dumps(report.stats.get('by_dimension') or {}, ensure_ascii=False)}",
        f"- 等级分布：{json.dumps(report.stats.get('by_priority') or {}, ensure_ascii=False)}",
    ]

    if report.detected_requirements:
        lines.append("\n## 检测到的关联历史需求\n")
        for req in report.detected_requirements:
            code_part = f"`{req['code']}` " if req.get("code") else ""
            lines.append(f"- {code_part}{req.get('title') or '（未命名需求）'}（关联 {req.get('case_count', 0)} 条历史用例）")

    if report.cases:
        lines.append("\n## 结构化历史测试用例明细\n")
        for c in report.cases:
            code_tag = f"[{c.legacy_code}] " if c.legacy_code else ""
            lines.append(f"### #{c.index} {code_tag}{c.title}\n")
            meta_parts = [
                f"原编号: `{c.ref_key}`",
                f"推断维度: `{c.dimension_hint}`" + (f"（原类型: {c.raw_type}）" if c.raw_type else ""),
                f"推断等级: `{c.priority_hint}`" + (f"（原等级: {c.raw_priority}）" if c.raw_priority else ""),
            ]
            if c.module:
                meta_parts.append(f"模块: `{c.module}`")
            if c.directory and c.directory != c.module:
                meta_parts.append(f"目录: `{c.directory}`")
            lines.append("- " + " | ".join(meta_parts))

            if c.req_code or c.req_title:
                req_str = f"`{c.req_code}` {c.req_title}".strip()
                lines.append(f"- 原关联需求：{req_str}")
            if c.tags:
                lines.append(f"- 标签：{', '.join(c.tags)}")
            if c.description and c.description.strip() != c.title.strip():
                lines.append(f"- 原描述（注意核查是否含人工复制粘贴误差）：{c.description}")
            if c.preconditions:
                lines.append("- 前置条件：")
                for pre in c.preconditions:
                    lines.append(f"  - {pre}")
            if c.step_pairs:
                lines.append("- 原测试步骤与预期结果：")
                for sp_idx, sp in enumerate(c.step_pairs, start=1):
                    lines.append(f"  {sp_idx}. **步骤**：{sp.step or '（空）'}  →  **原预期**：{sp.expected or '（空）'}")
            lines.append("")

    if report.unstructured_docs:
        lines.append("\n## 补充自由文本历史用例资料\n")
        for doc in report.unstructured_docs:
            lines.append(f"### 资料：{doc.get('filename') or '未命名'}\n")
            lines.append((doc.get("markdown") or "").strip())
            lines.append("")

    return "\n".join(lines).strip() + "\n"

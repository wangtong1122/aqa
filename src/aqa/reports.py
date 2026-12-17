"""版本发布门禁评估与版本测试报告渲染（Markdown、独立 HTML 与可编辑 Word `.docx`）。

安全与开源库说明：
- 自定义报告模板使用 `jinja2.sandbox.SandboxedEnvironment` 渲染，防范服务端模板注入（SSTI）；
- Markdown → Word（`.docx`）使用 `markdown-it-py`（`commonmark` + `table` 扩展）解析 Token 流，
  替代手写逐行正则解析，正确处理标题、加粗/斜体/行内代码、代码块、引用块、列表与表格。
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from typing import Any

import docx
import markdown as md_lib
from jinja2.sandbox import SandboxedEnvironment
from markdown_it import MarkdownIt
from markdown_it.token import Token
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.tables import (
    BusinessRuleRow,
    DefectRow,
    ProjectRow,
    RequirementRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    VersionRow,
)

DEFAULT_REPORT_TEMPLATE = """# {{ project.name }} · {{ version.name }} 版本测试报告

> 生成时间：{{ generated_at }} | 上线质量评估：**{{ gate.decision_cn }}**（质量评分 {{ gate.quality_score }} / 100）

## 1. 版本测试结论与上线建议

{{ gate.summary }}

### 上线前检查清单
| 检查项 | 结果 | 说明 |
| :--- | :---: | :--- |
{% for item in gate.checklist -%}
| {{ item.label }} | {{ "通过" if item.passed else "未通过" }} | {{ item.detail }} |
{% endfor %}

## 2. 版本测试概览

| 指标 | 数值 |
| :--- | :---: |
| 纳入版本需求数 | {{ stats.requirements }} |
| 生效业务规则数 | {{ stats.active_rules }} |
| 测试用例总数（已通过生效 / 待评审） | {{ stats.cases_total }}（{{ stats.cases_approved }} / {{ stats.cases_in_review }}） |
| 回归用例数（P0 / P1 接口自动化） | {{ stats.regression_total }} |
| 最新可执行用例通过率 | {{ stats.exec_pass_rate }} |
| 最新回归用例通过率 | {{ stats.reg_pass_rate }} |
| 缺陷总数（致命 / 严重 / 一般 / 提示） | {{ stats.defects_total }}（{{ stats.sev.critical }} / {{ stats.sev.major }} / {{ stats.sev.minor }} / {{ stats.sev.trivial }}） |
| 未修复缺陷 / 已关闭缺陷 / 误报率 | {{ stats.defects_open }} / {{ stats.defects_closed }} / {{ stats.fp_rate }} |

## 3. 需求测试覆盖明细

| 需求名称 | 用例总数 | 已生效 | 回归 P0/P1 | 关联未修复缺陷 |
| :--- | :---: | :---: | :---: | :---: |
{% for r in requirements -%}
| {{ r.title }} | {{ r.total_cases }} | {{ r.approved_cases }} | {{ r.regression_cases }} | {{ r.open_defects }} |
{% endfor %}

## 4. 缺陷分布（按类型）

| 缺陷类型 | 数量 |
| :--- | :---: |
{% for dtype, cnt in stats.by_type.items() -%}
| {{ dtype }} | {{ cnt }} |
{% else -%}
| 无 | 0 |
{% endfor %}

## 5. 缺陷明细

{% if defects %}
| 编号 | 级别 | 类型 | 状态 | 标题 | 关联用例 | 原因分析 |
| :--- | :---: | :---: | :---: | :--- | :---: | :--- |
{% for d in defects -%}
| {{ d.code }} | {{ d.severity_cn }} | {{ d.defect_type }} | {{ d.status_cn }} | {{ d.title }} | {{ d.test_case_code or "-" }} | {{ (d.root_cause or "-") | replace("\n", " ") }} |
{% endfor %}
{% else %}
本版本暂无记录缺陷。
{% endif %}
"""

SEVERITY_CN = {"critical": "致命", "major": "严重", "minor": "一般", "trivial": "提示"}
STATUS_CN = {"pending_confirm": "待确认", "open": "未修复", "closed": "已关闭", "rejected_fp": "误报驳回"}
DECISION_CN = {"ALLOW": "建议放行", "WARN": "有风险需确认", "BLOCK": "暂不建议上线"}

_SANDBOX_JINJA = SandboxedEnvironment(autoescape=False)
_MD_PARSER = MarkdownIt("commonmark").enable("table")


def collect_version_stats(db: Session, project_id: str, version_id: str) -> dict[str, Any]:
    """汇总指定版本的需求、用例、最新执行结果、缺陷分布与上线门禁评估结论。"""
    target = db.get(VersionRow, version_id)
    # 基线版本：聚合项目下所有子版本；普通版本：只看当前版本
    is_baseline = bool(target and target.project_id == project_id and getattr(target, "is_baseline", False))

    req_stmt = select(RequirementRow).where(RequirementRow.project_id == project_id)
    case_stmt = select(TestCaseRow).where(TestCaseRow.project_id == project_id)
    defect_stmt = select(DefectRow).where(DefectRow.project_id == project_id)
    run_stmt = select(TestRunRow).where(TestRunRow.project_id == project_id)
    if not is_baseline:
        req_stmt = req_stmt.where(RequirementRow.version_id == version_id)
        case_stmt = case_stmt.where(TestCaseRow.version_id == version_id)
        defect_stmt = defect_stmt.where(DefectRow.version_id == version_id)
        run_stmt = run_stmt.where(TestRunRow.version_id == version_id)

    reqs = db.scalars(req_stmt).all()
    cases = db.scalars(case_stmt).all()
    defects = db.scalars(defect_stmt).all()
    runs = db.scalars(run_stmt.order_by(TestRunRow.started_at.desc())).all()
    active_rules = db.scalars(
        select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")
    ).all()

    case_by_id = {c.id: c for c in cases}

    # 按 test_case_id 取最近一次执行结果
    latest_result_by_case: dict[str, TestResultRow] = {}
    if runs:
        run_ids = [r.id for r in runs]
        results = db.scalars(
            select(TestResultRow).where(TestResultRow.run_id.in_(run_ids)).order_by(TestResultRow.created_at.desc())
        ).all()
        for res in results:
            if res.test_case_id and res.test_case_id not in latest_result_by_case:
                latest_result_by_case[res.test_case_id] = res

    def _rate(subset: list[TestCaseRow]) -> tuple[float | None, int, int]:
        executed = [latest_result_by_case[c.id] for c in subset if c.id in latest_result_by_case]
        if not executed:
            return None, 0, 0
        passed = sum(1 for r in executed if r.outcome == "passed")
        return passed / len(executed), passed, len(executed)

    approved = [c for c in cases if c.status == "approved"]
    # 基线核心回归池使用 baseline_regression；子版本兼容旧的 in_regression
    def _in_regression(c: TestCaseRow) -> bool:
        return bool(getattr(c, "baseline_regression", False)) if is_baseline else bool(c.in_regression)

    regression = [c for c in cases if _in_regression(c)]
    exec_rate, exec_pass, exec_ran = _rate(approved)
    reg_rate, reg_pass, reg_ran = _rate(regression)

    valid_defects = [d for d in defects if d.status != "rejected_fp"]
    open_defects = [d for d in valid_defects if d.status in ("open", "pending_confirm")]
    closed_defects = [d for d in valid_defects if d.status == "closed"]
    rejected_fp = [d for d in defects if d.status == "rejected_fp"]
    confirmed_total = len([d for d in defects if d.status in ("open", "closed")])
    fp_den = confirmed_total + len(rejected_fp)
    fp_rate = (len(rejected_fp) / fp_den) if fp_den else None

    sev = {k: sum(1 for d in valid_defects if d.severity == k) for k in ("critical", "major", "minor", "trivial")}
    open_sev = {k: sum(1 for d in open_defects if d.severity == k) for k in ("critical", "major", "minor", "trivial")}
    by_type: dict[str, int] = {}
    for d in valid_defects:
        by_type[d.defect_type] = by_type.get(d.defect_type, 0) + 1

    rule_changed_cases = [c for c in cases if c.status == "rule_changed"]
    checklist = [
        {"key": "no_critical_open", "label": "无未修复致命缺陷", "passed": open_sev["critical"] == 0,
         "detail": f"未修复致命缺陷 {open_sev['critical']} 个"},
        {"key": "no_major_open", "label": "无未修复严重缺陷", "passed": open_sev["major"] == 0,
         "detail": f"未修复严重缺陷 {open_sev['major']} 个"},
        {"key": "reg_pass_rate", "label": "P0/P1 回归用例通过率 ≥ 95%",
         "passed": (reg_rate is not None and reg_rate >= 0.95) or len(regression) == 0,
         "detail": f"{reg_rate:.1%} ({reg_pass}/{reg_ran})" if reg_rate is not None else f"待执行（回归池 {len(regression)} 条）"},
        {"key": "no_rule_changed", "label": "无业务规则变更后未复审用例", "passed": len(rule_changed_cases) == 0,
         "detail": f"待复审 {len(rule_changed_cases)} 条"},
        {"key": "fp_rate", "label": "AI 误报率 < 20%", "passed": fp_rate is None or fp_rate < 0.20,
         "detail": f"{fp_rate:.1%}" if fp_rate is not None else "暂无误报统计"},
    ]

    blocking_ids = [d.id for d in open_defects if d.severity in ("critical", "major")]
    if open_sev["critical"] > 0 or (reg_rate is not None and reg_rate < 0.85):
        decision = "BLOCK"
    elif open_sev["major"] > 0 or len(rule_changed_cases) > 0 or (reg_rate is not None and reg_rate < 0.95):
        decision = "WARN"
    else:
        decision = "ALLOW"

    score = 100.0
    score -= open_sev["critical"] * 35.0
    score -= open_sev["major"] * 15.0
    score -= open_sev["minor"] * 4.0
    score -= len(rule_changed_cases) * 3.0
    if reg_rate is not None:
        score -= (1.0 - reg_rate) * 40.0
    quality_score = round(max(0.0, min(100.0, score)), 1)

    summary_map = {
        "ALLOW": f"本版本质量达标（评分 {quality_score}），无阻断级未修复缺陷，建议放行发布。",
        "WARN": f"本版本存在风险项（未修复严重缺陷 {open_sev['major']} 个、规则变更待复审 {len(rule_changed_cases)} 条），建议评估确认后有条件发布。",
        "BLOCK": f"本版本存在阻断项（未修复致命缺陷 {open_sev['critical']} 个），不建议发布，请先修复并完成 P0/P1 回归。",
    }

    req_rows = []
    for r in reqs:
        rc = [c for c in cases if c.requirement_id == r.id]
        rd = [d for d in open_defects if d.requirement_id == r.id]
        req_rows.append(
            {
                "id": r.id,
                "title": r.title,
                "total_cases": len(rc),
                "approved_cases": sum(1 for c in rc if c.status == "approved"),
                "regression_cases": sum(1 for c in rc if _in_regression(c)),
                "open_defects": len(rd),
            }
        )

    defect_views = [
        {
            "id": d.id,
            "code": d.code,
            "title": d.title,
            "severity": d.severity,
            "severity_cn": SEVERITY_CN.get(d.severity, d.severity),
            "defect_type": d.defect_type,
            "status": d.status,
            "status_cn": STATUS_CN.get(d.status, d.status),
            "test_case_code": case_by_id[d.test_case_id].code if d.test_case_id in case_by_id else "",
            "root_cause": d.root_cause,
        }
        for d in valid_defects
    ]

    return {
        "stats": {
            "requirements": len(reqs),
            "active_rules": len(active_rules),
            "cases_total": len(cases),
            "cases_approved": len(approved),
            "cases_in_review": sum(1 for c in cases if c.status in ("in_review", "draft")),
            "cases_rule_changed": len(rule_changed_cases),
            "regression_total": len(regression),
            "exec_pass_rate": f"{exec_rate:.1%} ({exec_pass}/{exec_ran})" if exec_rate is not None else "待执行",
            "reg_pass_rate": f"{reg_rate:.1%} ({reg_pass}/{reg_ran})" if reg_rate is not None else "待执行",
            "exec_pass_rate_num": round(exec_rate * 100, 1) if exec_rate is not None else None,
            "reg_pass_rate_num": round(reg_rate * 100, 1) if reg_rate is not None else None,
            "defects_total": len(valid_defects),
            "defects_open": len(open_defects),
            "defects_closed": len(closed_defects),
            "defects_pending": sum(1 for d in valid_defects if d.status == "pending_confirm"),
            "fp_rate": f"{fp_rate:.1%}" if fp_rate is not None else "-",
            "fp_rate_num": round(fp_rate * 100, 1) if fp_rate is not None else None,
            "sev": sev,
            "open_sev": open_sev,
            "by_type": by_type,
        },
        "gate": {
            "decision": decision,
            "decision_cn": DECISION_CN.get(decision, decision),
            "quality_score": quality_score,
            "checklist": checklist,
            "blocking_defect_ids": blocking_ids,
            "summary": summary_map[decision],
        },
        "requirements": req_rows,
        "defects": defect_views,
        "cases": cases,
        "runs": runs,
        "latest_result_by_case": latest_result_by_case,
    }


def render_version_report(
    db: Session, project: ProjectRow, version: VersionRow, template_md: str | None = None
) -> tuple[str, str, dict[str, Any]]:
    """使用沙箱化 Jinja2 渲染版本测试报告，返回 `(content_md, content_html, stats_payload)`。"""
    ctx = collect_version_stats(db, project.id, version.id)
    now_str = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    tpl = _SANDBOX_JINJA.from_string(template_md or DEFAULT_REPORT_TEMPLATE)
    content_md = tpl.render(
        project=project,
        version=version,
        generated_at=now_str,
        stats=ctx["stats"],
        gate=ctx["gate"],
        requirements=ctx["requirements"],
        defects=ctx["defects"],
    )
    body_html = md_lib.markdown(content_md, extensions=["tables", "fenced_code"])
    content_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{project.name} · {version.name} 测试报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; color: #101828; background: #f8fafc; margin: 0; padding: 32px; line-height: 1.65; }}
  main {{ max-width: 1040px; margin: 0 auto; background: #fff; border: 1px solid #e4e7ec; border-radius: 10px; padding: 36px 44px; }}
  h1 {{ font-size: 24px; margin-top: 0; border-bottom: 1px solid #e4e7ec; padding-bottom: 12px; }}
  h2 {{ font-size: 18px; margin-top: 28px; color: #165dff; }}
  h3 {{ font-size: 15px; margin-top: 20px; }}
  blockquote {{ margin: 14px 0; padding: 12px 16px; background: #f2f6ff; border-radius: 6px; color: #1d2939; }}
  table {{ width: 100%; border-collapse: collapse; margin: 14px 0; font-size: 13px; font-variant-numeric: tabular-nums; }}
  th, td {{ border: 1px solid #e4e7ec; padding: 8px 12px; text-align: left; }}
  th {{ background: #f9fafb; font-weight: 600; color: #344054; }}
  code {{ background: #f2f4f7; padding: 2px 6px; border-radius: 4px; font-size: 12px; }}
</style>
</head>
<body><main>{body_html}</main></body>
</html>"""
    return content_md, content_html, {"stats": ctx["stats"], "gate": ctx["gate"]}


def _append_inline_runs(paragraph: Any, inline_token: Token) -> None:
    """将 `markdown-it-py` 行内 Token（粗体、斜体、行内代码、换行）写入 Word 段落。"""
    bold = False
    italic = False
    children = inline_token.children or []
    if not children and inline_token.content:
        paragraph.add_run(inline_token.content)
        return
    for tok in children:
        if tok.type == "strong_open":
            bold = True
        elif tok.type == "strong_close":
            bold = False
        elif tok.type == "em_open":
            italic = True
        elif tok.type == "em_close":
            italic = False
        elif tok.type in ("softbreak", "hardbreak"):
            paragraph.add_run("\n")
        elif tok.type in ("text", "code_inline", "html_inline"):
            run = paragraph.add_run(tok.content)
            run.bold = bold
            run.italic = italic
            if tok.type == "code_inline":
                run.font.name = "Consolas"


def _inline_plain_text(inline_token: Token) -> str:
    """提取行内 Token 的纯文本内容（用于标题等不拆分样式的位置）。"""
    if not inline_token.children:
        return inline_token.content
    return "".join(c.content for c in inline_token.children if c.type in ("text", "code_inline"))


def render_report_docx(content_md: str, title: str = "版本测试报告") -> bytes:
    """将 Markdown 格式的版本测试报告转为可编辑的 Word（`.docx`）字节流。"""
    doc = docx.Document()
    doc.core_properties.title = title
    tokens = _MD_PARSER.parse(content_md or "")

    i = 0
    blockquote_depth = 0
    list_stack: list[str] = []
    n = len(tokens)

    while i < n:
        tok = tokens[i]
        if tok.type == "heading_open":
            level = min(4, max(1, int(tok.tag[1]) if len(tok.tag) > 1 and tok.tag[1].isdigit() else 1))
            if i + 1 < n and tokens[i + 1].type == "inline":
                doc.add_heading(_inline_plain_text(tokens[i + 1]), level=level)
            i += 3
            continue

        if tok.type == "blockquote_open":
            blockquote_depth += 1
        elif tok.type == "blockquote_close":
            blockquote_depth = max(0, blockquote_depth - 1)
        elif tok.type == "bullet_list_open":
            list_stack.append("List Bullet")
        elif tok.type == "ordered_list_open":
            list_stack.append("List Number")
        elif tok.type in ("bullet_list_close", "ordered_list_close"):
            if list_stack:
                list_stack.pop()
        elif tok.type in ("fence", "code_block"):
            p = doc.add_paragraph()
            run = p.add_run(tok.content.rstrip("\n"))
            run.font.name = "Consolas"
            p.paragraph_format.left_indent = docx.shared.Inches(0.2)
        elif tok.type == "paragraph_open":
            style = list_stack[-1] if list_stack else None
            p = doc.add_paragraph(style=style)
            if blockquote_depth > 0:
                p.paragraph_format.left_indent = docx.shared.Inches(0.25 * blockquote_depth)
            if i + 1 < n and tokens[i + 1].type == "inline":
                _append_inline_runs(p, tokens[i + 1])
            i += 3
            continue
        elif tok.type == "table_open":
            rows: list[tuple[bool, list[Token]]] = []
            in_head = False
            cur_cells: list[Token] = []
            j = i + 1
            while j < n and tokens[j].type != "table_close":
                tt = tokens[j].type
                if tt == "thead_open":
                    in_head = True
                elif tt == "thead_close":
                    in_head = False
                elif tt == "tr_open":
                    cur_cells = []
                elif tt == "tr_close":
                    rows.append((in_head, cur_cells))
                elif tt in ("th_open", "td_open") and j + 1 < n and tokens[j + 1].type == "inline":
                    cur_cells.append(tokens[j + 1])
                j += 1
            if rows:
                col_count = max(len(r[1]) for r in rows)
                if col_count > 0:
                    tbl = doc.add_table(rows=len(rows), cols=col_count)
                    tbl.style = "Table Grid"
                    for r_idx, (is_header, cells) in enumerate(rows):
                        for c_idx in range(col_count):
                            cell = tbl.cell(r_idx, c_idx)
                            p = cell.paragraphs[0]
                            p.text = ""
                            if c_idx < len(cells):
                                _append_inline_runs(p, cells[c_idx])
                            if is_header:
                                for run in p.runs:
                                    run.bold = True
            i = j + 1
            continue
        i += 1

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()

"""版本发布门禁评估与版本测试报告渲染（Markdown + 独立可分享 HTML）。"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from typing import Any

import docx
import markdown as md_lib
from jinja2 import Template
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


def collect_version_stats(db: Session, project_id: str, version_id: str) -> dict[str, Any]:
    reqs = db.scalars(select(RequirementRow).where(RequirementRow.project_id == project_id, RequirementRow.version_id == version_id)).all()
    cases = db.scalars(select(TestCaseRow).where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)).all()
    defects = db.scalars(select(DefectRow).where(DefectRow.project_id == project_id, DefectRow.version_id == version_id)).all()
    runs = db.scalars(
        select(TestRunRow)
        .where(TestRunRow.project_id == project_id, TestRunRow.version_id == version_id)
        .order_by(TestRunRow.started_at.desc())
    ).all()
    active_rules = db.scalars(
        select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")
    ).all()

    case_by_id = {c.id: c for c in cases}

    # 最新一条结果按 test_case_id 归集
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
    regression = [c for c in cases if c.in_regression]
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

    # 门禁计算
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
                "regression_cases": sum(1 for c in rc if c.in_regression),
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
    ctx = collect_version_stats(db, project.id, version.id)
    now_str = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    tpl = Template(template_md or DEFAULT_REPORT_TEMPLATE)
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


def render_report_docx(content_md: str, title: str = "版本测试报告") -> bytes:
    """将 Markdown 格式的版本测试报告转为可编辑的 Word (.docx) 文档字节流。"""
    doc = docx.Document()
    doc.core_properties.title = title

    lines = content_md.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i].rstrip()
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue

        # Markdown 表格块
        if stripped.startswith("|") and i + 1 < len(lines) and "---" in lines[i + 1]:
            table_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            rows: list[list[str]] = []
            for idx, tl in enumerate(table_lines):
                if idx == 1 and set(tl.replace("|", "").replace(":", "").replace("-", "").strip()) == set():
                    continue
                cells = [c.strip().replace("**", "") for c in tl.strip("|").split("|")]
                rows.append(cells)
            if rows:
                col_count = max(len(r) for r in rows)
                tbl = doc.add_table(rows=len(rows), cols=col_count)
                tbl.style = "Table Grid"
                for r_idx, row_vals in enumerate(rows):
                    for c_idx in range(col_count):
                        val = row_vals[c_idx] if c_idx < len(row_vals) else ""
                        cell = tbl.cell(r_idx, c_idx)
                        cell.text = val
                        if r_idx == 0 and cell.paragraphs and cell.paragraphs[0].runs:
                            cell.paragraphs[0].runs[0].bold = True
            continue

        if stripped.startswith("### "):
            doc.add_heading(stripped[4:].strip(), level=3)
        elif stripped.startswith("## "):
            doc.add_heading(stripped[3:].strip(), level=2)
        elif stripped.startswith("# "):
            doc.add_heading(stripped[2:].strip(), level=1)
        elif stripped.startswith("> "):
            p = doc.add_paragraph(stripped[2:].replace("**", "").strip())
            p.paragraph_format.left_indent = docx.shared.Inches(0.25)
        elif stripped.startswith(("- ", "* ")):
            doc.add_paragraph(stripped[2:].replace("**", "").strip(), style="List Bullet")
        else:
            doc.add_paragraph(stripped.replace("**", ""))
        i += 1

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()

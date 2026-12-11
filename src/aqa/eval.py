"""模型评测工具：任务加载、用例设计批量评测、QA 盲评导出/导入、多模型对比计分卡。

盲评流程：
1. `export_blind_review` 把多个模型生成的待审测试点打乱并匿名编号（R-001...），导出 CSV（UTF-8-SIG，Excel 直接打开不乱码）和 Markdown，同时把真实归属保存在 reviews/<review_id>-map.json。
2. QA 在 CSV 中填写 verdict（有效-直接采纳 / 有效-小改 / 重复 / 无价值）、expectation_ok（是 / 否）和 note。
3. `import_blind_review` 读回 CSV，按模型汇总有效率与预期正确率；若开启 apply=True，自动把采纳的测试点审核锁定、驳回的置为 rejected，形成脚本生成阶段的统一基准。
4. `build_scorecard` 汇总 Q1~Q5 指标、硬门槛判定与加权总分，输出 Markdown 对比报告。
"""

from __future__ import annotations

import csv
import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from aqa.config import aqa_home, config_dir
from aqa.models import DefectStatus, TestPointStatus, TriageCategory, utcnow
from aqa.store import Store, new_id


class EvalTask(BaseModel):
    id: str
    title: str
    scope: str
    focus: str = ""
    target: int = 15


class EvalSuite(BaseModel):
    project: str
    name: str
    tasks: list[EvalTask] = Field(min_length=1)

    def get(self, task_id: str) -> EvalTask:
        for t in self.tasks:
            if t.id == task_id:
                return t
        raise KeyError(f"评测套件中没有任务 {task_id!r}，可用: {[t.id for t in self.tasks]}")


def load_eval_suite(path_or_name: str) -> EvalSuite:
    p = Path(path_or_name)
    if not p.exists():
        p = config_dir() / "eval" / (path_or_name if path_or_name.endswith(".yaml") else f"{path_or_name}.yaml")
    if not p.exists():
        raise FileNotFoundError(f"找不到评测任务配置: {path_or_name}")
    return EvalSuite.model_validate(yaml.safe_load(p.read_text(encoding="utf-8")))


# ---------------------------------------------------------------- 盲评导出与导入

VALID_VERDICTS = {
    "有效-直接采纳": "adopt",
    "直接采纳": "adopt",
    "adopt": "adopt",
    "有效-小改": "adopt_minor",
    "小改": "adopt_minor",
    "adopt_minor": "adopt_minor",
    "重复": "duplicate",
    "duplicate": "duplicate",
    "无价值": "invalid",
    "无效": "invalid",
    "invalid": "invalid",
}

YES_VALUES = {"是", "y", "yes", "true", "1", "ok", "正确"}
NO_VALUES = {"否", "n", "no", "false", "0", "错误"}


def export_blind_review(
    project_id: str,
    *,
    labels: list[str] | None = None,
    models: list[str] | None = None,
    seed: int | None = None,
    review_id: str | None = None,
) -> tuple[Path, Path, Path, int]:
    """导出盲评表（CSV + Markdown）与映射文件。返回 (csv_path, md_path, map_path, count)。"""
    store = Store(project_id)
    candidates = store.list_tps([TestPointStatus.IN_REVIEW, TestPointStatus.DRAFT])
    if labels:
        label_set = set(labels)
        candidates = [tp for tp in candidates if tp.created_by.get("label") in label_set]
    if models:
        model_set = set(models)
        candidates = [tp for tp in candidates if tp.created_by.get("model") in model_set]
    if not candidates:
        raise ValueError("没有符合条件的待审测试点可导出")

    rng = random.Random(seed)
    shuffled = list(candidates)
    rng.shuffle(shuffled)

    rid = review_id or new_id("REV")
    rev_dir = store.path("reviews")
    rev_dir.mkdir(parents=True, exist_ok=True)
    csv_path = rev_dir / f"{rid}.csv"
    md_path = rev_dir / f"{rid}.md"
    map_path = rev_dir / f"{rid}-map.json"

    mapping: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, str]] = []
    md_lines = [
        f"# QA 盲评表（{rid} · 项目 {project_id} · 共 {len(shuffled)} 条）",
        "",
        "> 填写说明：在同名 CSV 中填写 `verdict`（有效-直接采纳 / 有效-小改 / 重复 / 无价值）与 `expectation_ok`（是 / 否），再执行 `aqa eval import-review`。",
        "",
    ]

    for idx, tp in enumerate(shuffled, start=1):
        anon_id = f"R-{idx:03d}"
        mapping[anon_id] = {
            "tp_id": tp.id,
            "tp_version": tp.version,
            "model": tp.created_by.get("model", "unknown"),
            "label": tp.created_by.get("label", ""),
            "task_id": tp.created_by.get("task_id", ""),
        }
        steps_txt = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(tp.steps))
        exp_txt = "\n".join(
            f"{e.id}[{e.check}]: {e.text}" + (f" (关键值: {','.join(e.key_values)})" if e.key_values else "")
            for e in tp.expectations
        )
        trace_txt = "; ".join([*tp.trace.docs, *tp.trace.code])
        rows.append(
            {
                "review_id": anon_id,
                "feature": tp.feature,
                "priority": tp.priority,
                "kinds": ",".join(tp.kinds),
                "actor": tp.actor,
                "title": tp.title,
                "preconditions": "; ".join(tp.preconditions),
                "steps": steps_txt,
                "expectations": exp_txt,
                "trace": trace_txt,
                "rationale": tp.rationale,
                "verdict": "",
                "expectation_ok": "",
                "note": "",
            }
        )
        md_lines += [
            f"## {anon_id} · [{tp.priority}] {tp.title}",
            f"- 模块：{tp.feature or '-'} | 类型：{', '.join(tp.kinds)} | 账号：`{tp.actor}`",
            f"- 前置：{'; '.join(tp.preconditions) or '无'}",
            "- 步骤：",
            *[f"  {i + 1}. {s}" for i, s in enumerate(tp.steps)],
            "- 预期：",
            *[
                f"  - **{e.id}**（{e.check}）：{e.text}" + (f" · 关键值 `{e.key_values}`" if e.key_values else "")
                for e in tp.expectations
            ],
            f"- 出处：{trace_txt or '-'}",
            f"- 理由：{tp.rationale or '-'}",
            "",
        ]

    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    map_path.write_text(
        json.dumps({"review_id": rid, "project": project_id, "created_at": utcnow().isoformat(), "items": mapping},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return csv_path, md_path, map_path, len(shuffled)


def import_blind_review(
    project_id: str,
    csv_path: Path,
    *,
    reviewer: str,
    map_path: Path | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    """导入 QA 填写的盲评 CSV，按模型统计有效率与预期正确率，并可自动锁定/驳回测试点。"""
    store = Store(project_id)
    if map_path is None:
        map_path = csv_path.with_name(f"{csv_path.stem}-map.json")
    if not map_path.exists():
        raise FileNotFoundError(f"找不到盲评映射文件: {map_path}")
    meta = json.loads(map_path.read_text(encoding="utf-8"))
    items_map: dict[str, dict[str, Any]] = meta["items"]

    per_model: dict[str, dict[str, int]] = {}
    applied = {"approved": [], "rejected": [], "skipped": []}
    unfilled: list[str] = []

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            anon_id = (row.get("review_id") or "").strip()
            if anon_id not in items_map:
                continue
            info = items_map[anon_id]
            model = info["model"]
            stats = per_model.setdefault(
                model,
                {"total": 0, "adopt": 0, "adopt_minor": 0, "duplicate": 0, "invalid": 0, "exp_ok": 0, "exp_bad": 0},
            )
            raw_v = (row.get("verdict") or "").strip().lower()
            raw_e = (row.get("expectation_ok") or "").strip().lower()
            note = (row.get("note") or "").strip()

            norm_v = VALID_VERDICTS.get(raw_v) or VALID_VERDICTS.get((row.get("verdict") or "").strip())
            if not norm_v:
                unfilled.append(anon_id)
                continue
            stats["total"] += 1
            stats[norm_v] += 1
            if raw_e in YES_VALUES:
                stats["exp_ok"] += 1
            elif raw_e in NO_VALUES:
                stats["exp_bad"] += 1

            if apply:
                tp_id = info["tp_id"]
                tp = store.get_tp(tp_id)
                if tp.status == TestPointStatus.APPROVED:
                    applied["skipped"].append(tp_id)
                elif norm_v in ("adopt", "adopt_minor"):
                    store.approve_tp(tp_id, reviewer=reviewer, note=note or norm_v)
                    applied["approved"].append(tp_id)
                else:
                    store.reject_tp(tp_id, reviewer=reviewer, note=note or norm_v)
                    applied["rejected"].append(tp_id)

    summary_by_model: dict[str, dict[str, Any]] = {}
    for model, s in sorted(per_model.items()):
        total = s["total"] or 1
        exp_total = (s["exp_ok"] + s["exp_bad"]) or 1
        summary_by_model[model] = {
            **s,
            "valid_rate": round((s["adopt"] + s["adopt_minor"]) / total, 4),
            "expectation_ok_rate": round(s["exp_ok"] / exp_total, 4),
        }

    result = {
        "review_id": meta["review_id"],
        "project": project_id,
        "reviewer": reviewer,
        "imported_at": utcnow().isoformat(),
        "unfilled": unfilled,
        "by_model": summary_by_model,
        "applied": applied,
    }
    out_path = map_path.with_name(f"{meta['review_id']}-result.json")
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


# ---------------------------------------------------------------- 计分卡汇总


@dataclass
class ModelScore:
    model: str
    # Q1 稳定性
    sessions: int = 0
    sessions_completed: int = 0
    avg_turns: float = 0.0
    avg_duration_s: float = 0.0
    guard_denials: int = 0
    # Q2 测试设计（来自盲评结果）
    design_reviewed: int = 0
    design_valid_rate: float | None = None
    design_exp_ok_rate: float | None = None
    # Q3 脚本生成
    script_total: int = 0
    script_first_pass: int = 0
    script_3round_pass: int = 0
    # Q4 自愈与预期过期判定
    triage_script_issues: int = 0
    triage_healed_ok: int = 0
    triage_outdated_count: int = 0
    # Q5 缺陷发现
    defects_confirmed: int = 0
    defects_rejected: int = 0
    defects_pending: int = 0
    # 成本（只记录不计分）
    input_tokens: int = 0
    output_tokens: int = 0
    proxy_requests: int = 0
    # 汇总
    weighted_score: float | None = None
    hard_gate_passed: bool | None = None
    failed_gates: list[str] = field(default_factory=list)


def _pct(num: int, den: int) -> float | None:
    return round(num / den, 4) if den > 0 else None


def build_scorecard(project_id: str, usage_log: Path | None = None) -> tuple[list[ModelScore], Path]:
    """聚合全部会话、盲评、脚本、分诊、缺陷和代理用量，生成 PoC 计分卡。"""
    store = Store(project_id)
    scores: dict[str, ModelScore] = {}

    def get(model: str) -> ModelScore:
        if model not in scores:
            scores[model] = ModelScore(model=model)
        return scores[model]

    # 1. 会话（Q1）
    turns_acc: dict[str, list[int]] = {}
    dur_acc: dict[str, list[float]] = {}
    for s in store.list_session_summaries():
        m = s.get("model") or "unknown"
        sc = get(m)
        sc.sessions += 1
        if s.get("status") == "completed":
            sc.sessions_completed += 1
        turns_acc.setdefault(m, []).append(int(s.get("num_turns") or 0))
        dur_acc.setdefault(m, []).append(float(s.get("duration_ms") or 0) / 1000.0)
        sc.guard_denials += len(s.get("guard_denials") or [])
    for m, sc in scores.items():
        if turns_acc.get(m):
            sc.avg_turns = round(sum(turns_acc[m]) / len(turns_acc[m]), 1)
            sc.avg_duration_s = round(sum(dur_acc[m]) / len(dur_acc[m]), 1)

    # 2. 盲评结果（Q2）
    rev_dir = store.path("reviews")
    if rev_dir.exists():
        design_agg: dict[str, dict[str, int]] = {}
        for p in sorted(rev_dir.glob("*-result.json")):
            data = json.loads(p.read_text(encoding="utf-8"))
            for m, s in (data.get("by_model") or {}).items():
                a = design_agg.setdefault(m, {"total": 0, "valid": 0, "exp_ok": 0, "exp_total": 0})
                a["total"] += int(s.get("total", 0))
                a["valid"] += int(s.get("adopt", 0)) + int(s.get("adopt_minor", 0))
                a["exp_ok"] += int(s.get("exp_ok", 0))
                a["exp_total"] += int(s.get("exp_ok", 0)) + int(s.get("exp_bad", 0))
        for m, a in design_agg.items():
            sc = get(m)
            sc.design_reviewed = a["total"]
            sc.design_valid_rate = _pct(a["valid"], a["total"])
            sc.design_exp_ok_rate = _pct(a["exp_ok"], a["exp_total"])

    # 3. 脚本生成报告（Q3，兼容历史文件名）
    rep_dir = store.path("reports")
    if rep_dir.exists():
        script_reports = sorted({*rep_dir.glob("script_generation-*.json"), *rep_dir.glob("w2_script-*.json")})
        for p in script_reports:
            data = json.loads(p.read_text(encoding="utf-8"))
            sc = get(data.get("model") or "unknown")
            for t in data.get("tasks") or []:
                sc.script_total += 1
                if t.get("first_pass"):
                    sc.script_first_pass += 1
                pr = t.get("pass_round")
                if pr is not None and int(pr) <= 3:
                    sc.script_3round_pass += 1

    # 4. 分诊记录（Q4）
    for tri in store.list_triage():
        sc = get(tri.created_by.get("model") or "unknown")
        if tri.category == TriageCategory.SCRIPT_ISSUE:
            sc.triage_script_issues += 1
            if tri.healed:
                sc.triage_healed_ok += 1
        elif tri.category == TriageCategory.EXPECTATION_OUTDATED:
            sc.triage_outdated_count += 1

    # 5. 缺陷候选（Q5）
    for d in store.list_defects():
        sc = get(d.created_by.get("model") or "unknown")
        if d.status == DefectStatus.CONFIRMED:
            sc.defects_confirmed += 1
        elif d.status == DefectStatus.REJECTED:
            sc.defects_rejected += 1
        elif d.status in (DefectStatus.PENDING_REVIEW, DefectStatus.PENDING_REPRO):
            sc.defects_pending += 1

    # 6. Proxy 用量日志
    usage_path = usage_log or (aqa_home() / ".aqa" / "usage" / "usage.jsonl")
    if usage_path.exists():
        for line in usage_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("project") and rec.get("project") != project_id:
                continue
            m = rec.get("model_alias")
            if m and m in scores:
                scores[m].input_tokens += int(rec.get("input_tokens") or 0)
                scores[m].output_tokens += int(rec.get("output_tokens") or 0)
                scores[m].proxy_requests += 1

    # 7. 硬门槛与加权分
    ordered = sorted(scores.values(), key=lambda x: x.model)
    for sc in ordered:
        q1 = _pct(sc.sessions_completed, sc.sessions)
        q2_v, q2_e = sc.design_valid_rate, sc.design_exp_ok_rate
        q3_1 = _pct(sc.script_first_pass, sc.script_total)
        q3_3 = _pct(sc.script_3round_pass, sc.script_total)
        q4 = _pct(sc.triage_healed_ok, sc.triage_script_issues)
        fp_den = sc.defects_confirmed + sc.defects_rejected
        fp_rate = _pct(sc.defects_rejected, fp_den)

        gates: list[str] = []
        if q1 is not None and q1 < 0.90:
            gates.append(f"会话完成率 {q1:.0%} < 90%")
        if q2_v is not None and q2_v < 0.70:
            gates.append(f"测试点有效率 {q2_v:.0%} < 70%")
        if q2_e is not None and q2_e < 0.85:
            gates.append(f"预期正确率 {q2_e:.0%} < 85%")
        if q3_1 is not None and q3_1 < 0.60:
            gates.append(f"脚本一次跑通率 {q3_1:.0%} < 60%")
        if q3_3 is not None and q3_3 < 0.85:
            gates.append(f"脚本 3 轮跑通率 {q3_3:.0%} < 85%")
        if q4 is not None and q4 < 0.70:
            gates.append(f"自愈成功率 {q4:.0%} < 70%")
        if fp_rate is not None and fp_rate >= 0.20:
            gates.append(f"误报率 {fp_rate:.0%} >= 20%")
        sc.failed_gates = gates

        parts: list[tuple[float, float]] = []
        if q1 is not None:
            parts.append((0.10, q1))
        if q2_v is not None and q2_e is not None:
            parts.append((0.30, 0.5 * q2_v + 0.5 * q2_e))
        if q3_1 is not None and q3_3 is not None:
            parts.append((0.25, 0.5 * q3_1 + 0.5 * q3_3))
        if q4 is not None:
            parts.append((0.15, q4))
        if fp_rate is not None:
            parts.append((0.20, max(0.0, 1.0 - fp_rate)))
        if parts:
            w_sum = sum(w for w, _ in parts)
            sc.weighted_score = round(100.0 * sum(w * v for w, v in parts) / w_sum, 1)
            sc.hard_gate_passed = len(gates) == 0

    out = store.path("reports", "poc-scorecard.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_render_scorecard_md(project_id, ordered), encoding="utf-8")
    return ordered, out


def _fmt_pct(v: float | None) -> str:
    return f"{v:.1%}" if v is not None else "-"


def _render_scorecard_md(project_id: str, rows: list[ModelScore]) -> str:
    lines = [
        f"# AQA v2 PoC 评测计分卡（项目 {project_id}）",
        "",
        f"生成时间：{utcnow().isoformat()}",
        "",
        "| 模型 | 会话完成 (≥90%) | 测试点有效 / 预期正确 (≥70%/≥85%) | 脚本 1轮 / 3轮 (≥60%/≥85%) | 自愈成功 (≥70%) | 确认缺陷 / 误报率 (<20%) | 守卫拦截 | Token (入/出) | 加权分 | 达标 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        q1 = _fmt_pct(_pct(r.sessions_completed, r.sessions))
        q2 = f"{_fmt_pct(r.design_valid_rate)} / {_fmt_pct(r.design_exp_ok_rate)}"
        q3 = f"{_fmt_pct(_pct(r.script_first_pass, r.script_total))} / {_fmt_pct(_pct(r.script_3round_pass, r.script_total))}"
        q4 = _fmt_pct(_pct(r.triage_healed_ok, r.triage_script_issues))
        fp = _fmt_pct(_pct(r.defects_rejected, r.defects_confirmed + r.defects_rejected))
        q5 = f"{r.defects_confirmed} / {fp}"
        tok = f"{r.input_tokens:,} / {r.output_tokens:,}" if r.proxy_requests else "-"
        score = f"{r.weighted_score:.1f}" if r.weighted_score is not None else "-"
        gate = "PASS" if r.hard_gate_passed else ("FAIL" if r.hard_gate_passed is False else "-")
        lines.append(f"| `{r.model}` | {q1} ({r.sessions_completed}/{r.sessions}) | {q2} ({r.design_reviewed}) | {q3} ({r.script_total}) | {q4} | {q5} | {r.guard_denials} | {tok} | **{score}** | {gate} |")

    failed_any = [r for r in rows if r.failed_gates]
    if failed_any:
        lines += ["", "## 未达标项"]
        for r in failed_any:
            lines.append(f"- `{r.model}`：{'；'.join(r.failed_gates)}")
    return "\n".join(lines) + "\n"

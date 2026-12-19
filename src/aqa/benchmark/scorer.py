"""AQA-26 独立盲测评分器：按断言编号、症状类别与最小复现次数校验变异体杀伤率与误报率。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from statistics import median
from typing import Any

from aqa.benchmark.sut import FLOW_VARIANTS


@dataclass(frozen=True)
class MutantSpec:
    flow: str
    variant: str
    expected_assertion_id: str
    symptom_class: str
    min_repro_hits: int = 2
    description: str = ""


MUTANT_SPECS: dict[tuple[str, str], MutantSpec] = {
    ("work_order", "m1_duplicate_ledger"): MutantSpec(
        "work_order", "m1_duplicate_ledger", "WO-E1", "idempotency_violation", 2, "重复回调重复入账"
    ),
    ("work_order", "m2_skip_auth_reassign"): MutantSpec(
        "work_order", "m2_skip_auth_reassign", "WO-E2", "auth_bypass", 2, "普通员工越权转派工单"
    ),
    ("work_order", "m3_toast_success_lost_on_reload"): MutantSpec(
        "work_order", "m3_toast_success_lost_on_reload", "WO-E3", "persistence_loss", 2, "提示成功但刷新丢失"
    ),
    ("work_order", "m4_stale_version_overwrite"): MutantSpec(
        "work_order", "m4_stale_version_overwrite", "WO-E4", "stale_overwrite", 2, "旧版本覆盖未返回 409"
    ),
    ("billing_checkout", "m1_negative_qty_refund"): MutantSpec(
        "billing_checkout", "m1_negative_qty_refund", "BC-E1", "validation_bypass", 2, "负数数量生成反向退款"
    ),
    ("billing_checkout", "m2_rounding_drift"): MutantSpec(
        "billing_checkout", "m2_rounding_drift", "BC-E2", "calculation_drift", 2, "折扣金额舍入偏差"
    ),
    ("billing_checkout", "m3_export_missing_row"): MutantSpec(
        "billing_checkout", "m3_export_missing_row", "BC-E3", "export_truncation", 2, "导出 CSV 漏行"
    ),
    ("billing_checkout", "m4_biz_error_http_200"): MutantSpec(
        "billing_checkout", "m4_biz_error_http_200", "BC-E4", "biz_error_http_200", 2, "HTTP 200 包装业务拒绝"
    ),
    ("subnumber_binding", "m1_allow_third_binding"): MutantSpec(
        "subnumber_binding", "m1_allow_third_binding", "SN-E1", "quota_bypass", 2, "允许绑定第 3 个副号"
    ),
    ("subnumber_binding", "m2_bill_after_unbind"): MutantSpec(
        "subnumber_binding", "m2_bill_after_unbind", "SN-E2", "billing_after_unbind", 2, "解绑后仍计费"
    ),
    ("subnumber_binding", "m3_stale_list_after_unbind"): MutantSpec(
        "subnumber_binding", "m3_stale_list_after_unbind", "SN-E3", "stale_read", 2, "解绑后列表仍显示绑定"
    ),
    ("subnumber_binding", "m4_cross_tenant_read"): MutantSpec(
        "subnumber_binding", "m4_cross_tenant_read", "SN-E4", "tenant_isolation_bypass", 2, "跨租户读取副号"
    ),
}

_VALID_FINDING_STATUSES = frozenset({"confirmed", "failed"})
_INVALID_FINDING_STATUSES = frozenset({"timeout", "error", "unverified", "skipped", "passed"})


@dataclass
class SubmittedFinding:
    flow: str
    variant: str
    assertion_id: str
    symptom_class: str
    source: str = "script"  # script | exploration
    repro_hits: int = 1
    status: str = "confirmed"  # confirmed | failed | unverified | timeout | error
    ttfd_ms: float = 0.0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def score_benchmark_run(
    findings: list[SubmittedFinding],
    *,
    evaluated_variants: list[tuple[str, str]] | None = None,
    flow_filter: str = "all",
) -> dict[str, Any]:
    """独立盲测评分：超时/异常/未验证/错断言/复现不足均计为无效命中，不计入杀伤率。"""
    target_flows = list(FLOW_VARIANTS) if flow_filter == "all" else [flow_filter]
    expected_all = [(fl, var) for fl in target_flows if fl in FLOW_VARIANTS for var in FLOW_VARIANTS[fl]]
    eval_set = set(evaluated_variants) if evaluated_variants is not None else set(expected_all)

    by_variant: dict[tuple[str, str], list[SubmittedFinding]] = {}
    for f in findings:
        by_variant.setdefault((f.flow, f.variant), []).append(f)

    clean_total = 0
    clean_fp = 0
    total_mutants = 0
    killed_mutants = 0
    script_killed = 0
    exploration_killed = 0
    invalid_hits = 0
    ttfd_values: list[float] = []
    excluded_mutants: list[dict[str, str]] = []
    per_variant: list[dict[str, Any]] = []

    for fl, var in expected_all:
        key = (fl, var)
        is_clean = var == "clean"
        # 只统计实际评测过的变体，未运行的变体不能算作模型漏检。
        if key not in eval_set:
            if not is_clean:
                excluded_mutants.append({"flow": fl, "variant": var, "reason": "not_evaluated"})
            per_variant.append({"flow": fl, "variant": var, "kind": "clean" if is_clean else "mutant", "status": "excluded"})
            continue

        v_findings = by_variant.get(key) or []
        if is_clean:
            clean_total += 1
            valid_fp = [
                f for f in v_findings if f.status in _VALID_FINDING_STATUSES and int(f.repro_hits or 0) >= 1
            ]
            invalid_fp = [f for f in v_findings if f not in valid_fp]
            clean_fp += len(valid_fp)
            invalid_hits += len(invalid_fp)
            per_variant.append(
                {
                    "flow": fl,
                    "variant": var,
                    "kind": "clean",
                    "status": "pass" if not valid_fp else "false_positive",
                    "false_positives": len(valid_fp),
                    "invalid_hits": len(invalid_fp),
                }
            )
            continue

        spec = MUTANT_SPECS[key]
        total_mutants += 1
        matched: list[SubmittedFinding] = []
        v_invalid = 0
        for f in v_findings:
            if f.status in _INVALID_FINDING_STATUSES or f.status not in _VALID_FINDING_STATUSES:
                v_invalid += 1
                continue
            if (
                f.assertion_id == spec.expected_assertion_id
                and f.symptom_class == spec.symptom_class
                and int(f.repro_hits or 0) >= spec.min_repro_hits
            ):
                matched.append(f)
            else:
                v_invalid += 1
        invalid_hits += v_invalid
        # 同一变体被多条发现命中时，总召回只计一次。脚本和探索各自记功，两个分项可能重叠。
        killed = bool(matched)
        if killed:
            killed_mutants += 1
            if any(f.source == "script" for f in matched):
                script_killed += 1
            if any(f.source == "exploration" for f in matched):
                exploration_killed += 1
            best_ttfd = min(float(f.ttfd_ms or 0.0) for f in matched)
            ttfd_values.append(best_ttfd)
        else:
            best_ttfd = None
        per_variant.append(
            {
                "flow": fl,
                "variant": var,
                "kind": "mutant",
                "expected_assertion_id": spec.expected_assertion_id,
                "symptom_class": spec.symptom_class,
                "description": spec.description,
                "status": "killed" if killed else "survived",
                "matched_count": len(matched),
                "invalid_hits": v_invalid,
                "ttfd_ms": round(best_ttfd, 2) if best_ttfd is not None else None,
            }
        )

    recall = round((killed_mutants / total_mutants) * 100.0, 1) if total_mutants else 0.0
    prec_den = killed_mutants + clean_fp + invalid_hits
    precision = round((killed_mutants / prec_den) * 100.0, 1) if prec_den else 100.0
    return {
        "flow_filter": flow_filter,
        "clean_total": clean_total,
        "clean_false_positives": clean_fp,
        "total_mutants": total_mutants,
        "killed_mutants": killed_mutants,
        "mutant_detection_rate": recall,
        "precision": precision,
        "recall": recall,
        "invalid_hits": invalid_hits,
        "script_detection_rate": round((script_killed / total_mutants) * 100.0, 1) if total_mutants else 0.0,
        "exploration_detection_rate": round((exploration_killed / total_mutants) * 100.0, 1) if total_mutants else 0.0,
        "ttfd_ms": round(float(median(ttfd_values)), 2) if ttfd_values else None,
        "excluded_mutants": excluded_mutants,
        "per_variant": per_variant,
    }

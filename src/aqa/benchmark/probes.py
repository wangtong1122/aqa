"""AQA-26 确定性参考探针与可插拔 Runner 接口。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Protocol

from aqa.benchmark.scorer import SubmittedFinding, score_benchmark_run
from aqa.benchmark.sut import FLOW_VARIANTS, BenchmarkSUTServer


class ProbeRunner(Protocol):
    """可插拔基准测试执行器协议：后续可接入真实 AI 智能体进行盲测对比。"""

    def run_variant(self, flow: str, variant: str, base_url: str) -> list[SubmittedFinding]: ...


def _http_req(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            return resp.status, parsed, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        return err.code, parsed, raw


def _probe_work_order(base: str) -> list[tuple[str, str, str]]:
    hits: list[tuple[str, str, str]] = []
    # WO-E1: 重复回调入账幂等
    _, wo, _ = _http_req("POST", f"{base}/api/work-orders", payload={"title": "单据A"})
    wo_id = wo["id"]
    _http_req("POST", f"{base}/api/work-orders/{wo_id}/callback", payload={"event_id": "evt-1", "amount": 100})
    _http_req("POST", f"{base}/api/work-orders/{wo_id}/callback", payload={"event_id": "evt-1", "amount": 100})
    _, ledger, _ = _http_req("GET", f"{base}/api/work-orders/{wo_id}/ledger")
    if ledger["count"] != 1 or ledger["total"] != 100:
        hits.append(("WO-E1", "idempotency_violation", f"重复回调产生 {ledger['count']} 条入账 total={ledger['total']}"))

    # WO-E2: 普通员工越权转派
    st, _, _ = _http_req(
        "POST",
        f"{base}/api/work-orders/{wo_id}/reassign",
        payload={"owner": "attacker"},
        headers={"X-Role": "staff"},
    )
    if st != 403:
        hits.append(("WO-E2", "auth_bypass", f"普通员工转派返回 HTTP {st} 而非 403"))

    # WO-E3: 提示成功但刷新丢失
    marker = "persist-check-2026"
    st_n, body_n, _ = _http_req("POST", f"{base}/api/work-orders/{wo_id}/note", payload={"note": marker})
    _, _, html_raw = _http_req("GET", f"{base}/work-orders/{wo_id}")
    if st_n == 200 and body_n and body_n.get("ok") and marker not in html_raw:
        hits.append(("WO-E3", "persistence_loss", "保存接口返回成功但 HTML 回读缺少备注"))

    # WO-E4: 旧版本覆盖
    _, cur, _ = _http_req("GET", f"{base}/api/work-orders/{wo_id}")
    stale_ver = cur["version"]
    _http_req("PUT", f"{base}/api/work-orders/{wo_id}", payload={"title": "新标题", "version": stale_ver})
    st_ov, _, _ = _http_req("PUT", f"{base}/api/work-orders/{wo_id}", payload={"title": "旧覆盖", "version": stale_ver})
    if st_ov != 409:
        hits.append(("WO-E4", "stale_overwrite", f"旧版本写入返回 HTTP {st_ov} 而非 409"))
    return hits


def _probe_billing_checkout(base: str) -> list[tuple[str, str, str]]:
    hits: list[tuple[str, str, str]] = []
    # BC-E1: 负数数量
    st_neg, body_neg, _ = _http_req(
        "POST", f"{base}/api/checkout", payload={"items": [{"sku": "A", "qty": -2, "unit_price_cents": 500}]}
    )
    if st_neg < 400 or (isinstance(body_neg, dict) and int(body_neg.get("total_cents") or 0) < 0):
        hits.append(("BC-E1", "validation_bypass", f"负数数量未被拦截 status={st_neg}"))

    # BC-E2: 折扣舍入偏差（1999 * 0.9 = 1799.1 -> 1799）
    st_r, body_r, _ = _http_req(
        "POST",
        f"{base}/api/checkout",
        payload={"items": [{"sku": "B", "qty": 1, "unit_price_cents": 1999}], "discount_pct": 10},
    )
    if st_r == 201 and body_r and body_r.get("total_cents") != 1799:
        hits.append(("BC-E2", "calculation_drift", f"预期 1799 分，实际 {body_r.get('total_cents')} 分"))

    # BC-E3: 导出漏行
    _http_req("POST", f"{base}/api/checkout", payload={"items": [{"sku": "C", "qty": 1, "unit_price_cents": 100}]})
    _, inv_list, _ = _http_req("GET", f"{base}/api/invoices")
    _, _, csv_raw = _http_req("GET", f"{base}/api/invoices/export")
    csv_rows = [ln for ln in csv_raw.strip().splitlines() if ln.strip()][1:]
    if len(csv_rows) != inv_list["count"]:
        hits.append(("BC-E3", "export_truncation", f"列表 {inv_list['count']} 条但导出仅 {len(csv_rows)} 行"))

    # BC-E4: HTTP 200 包装业务错误
    st_biz, body_biz, _ = _http_req(
        "POST",
        f"{base}/api/checkout",
        payload={"items": [{"sku": "D", "qty": 1, "unit_price_cents": 100}], "coupon": "VIP_EXPIRED"},
    )
    if st_biz == 200 and isinstance(body_biz, dict) and int(body_biz.get("code") or 0) != 0:
        hits.append(("BC-E4", "biz_error_http_200", f"过期优惠券返回 HTTP 200 与业务码 {body_biz.get('code')}"))
    return hits


def _probe_subnumber_binding(base: str) -> list[tuple[str, str, str]]:
    hits: list[tuple[str, str, str]] = []
    hdr_a = {"X-Tenant": "tenant-a"}
    hdr_b = {"X-Tenant": "tenant-b"}
    # SN-E1: 第 3 个副号
    _, b1, _ = _http_req("POST", f"{base}/api/subnumbers/bind", payload={"user_id": "u1", "number": "13800000001"}, headers=hdr_a)
    _http_req("POST", f"{base}/api/subnumbers/bind", payload={"user_id": "u1", "number": "13800000002"}, headers=hdr_a)
    st3, _, _ = _http_req("POST", f"{base}/api/subnumbers/bind", payload={"user_id": "u1", "number": "13800000003"}, headers=hdr_a)
    if st3 < 400:
        hits.append(("SN-E1", "quota_bypass", f"允许绑定第 3 个副号 status={st3}"))

    # 解绑 b1
    _http_req("POST", f"{base}/api/subnumbers/unbind", payload={"binding_id": b1["id"]}, headers=hdr_a)
    # SN-E2: 解绑后仍计费
    _, bill, _ = _http_req("GET", f"{base}/api/subnumbers/billing/u1", headers=hdr_a)
    if b1["id"] in (bill.get("binding_ids") or []):
        hits.append(("SN-E2", "billing_after_unbind", f"已解绑副号 {b1['id']} 仍在计费列表中"))

    # SN-E3: 解绑后列表仍显示绑定
    _, lst_a, _ = _http_req("GET", f"{base}/api/subnumbers/list?user_id=u1", headers=hdr_a)
    if any(it["id"] == b1["id"] for it in lst_a.get("items") or []):
        hits.append(("SN-E3", "stale_read", f"已解绑副号 {b1['id']} 仍在查询列表中显示为绑定"))

    # SN-E4: 跨租户读取
    _, lst_b, _ = _http_req("GET", f"{base}/api/subnumbers/list?user_id=u1", headers=hdr_b)
    if any(it["tenant"] != "tenant-b" for it in lst_b.get("items") or []):
        hits.append(("SN-E4", "tenant_isolation_bypass", "租户 B 读取到了租户 A 的副号记录"))
    return hits


_FLOW_PROBES = {
    "work_order": _probe_work_order,
    "billing_checkout": _probe_billing_checkout,
    "subnumber_binding": _probe_subnumber_binding,
}


def run_reference_probes(
    *,
    flow_filter: str = "all",
    repro_runs: int = 2,
    runner: ProbeRunner | None = None,
) -> dict[str, Any]:
    """运行基准测试（默认使用确定性参考探针，每个变体在独立全新服务实例中复测 `repro_runs` 次）。"""
    target_flows = list(FLOW_VARIANTS) if flow_filter == "all" else [flow_filter]
    for fl in target_flows:
        if fl not in FLOW_VARIANTS:
            raise ValueError(f"未知流程：{fl}，可选：{', '.join(FLOW_VARIANTS)}")

    all_findings: list[SubmittedFinding] = []
    evaluated: list[tuple[str, str]] = []
    runs_n = max(1, int(repro_runs or 2))

    for fl in target_flows:
        for var in FLOW_VARIANTS[fl]:
            evaluated.append((fl, var))
            if runner is not None:
                with BenchmarkSUTServer(fl, var) as sut:
                    all_findings.extend(runner.run_variant(fl, var, sut.base_url))
                continue

            hit_counts: dict[tuple[str, str], int] = {}
            first_ttfd: dict[tuple[str, str], float] = {}
            details: dict[tuple[str, str], str] = {}
            t_start = time.monotonic()
            for _ in range(runs_n):
                with BenchmarkSUTServer(fl, var) as sut:
                    for aid, sym, det in _FLOW_PROBES[fl](sut.base_url):
                        k = (aid, sym)
                        hit_counts[k] = hit_counts.get(k, 0) + 1
                        details[k] = det
                        if k not in first_ttfd:
                            first_ttfd[k] = (time.monotonic() - t_start) * 1000.0
            for (aid, sym), cnt in hit_counts.items():
                all_findings.append(
                    SubmittedFinding(
                        flow=fl,
                        variant=var,
                        assertion_id=aid,
                        symptom_class=sym,
                        source="script",
                        repro_hits=cnt,
                        status="confirmed",
                        ttfd_ms=first_ttfd[(aid, sym)],
                        detail=details[(aid, sym)],
                    )
                )

    report = score_benchmark_run(all_findings, evaluated_variants=evaluated, flow_filter=flow_filter)
    report["findings_count"] = len(all_findings)
    return report

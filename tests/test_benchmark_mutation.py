"""AQA-26 最小变异测试与历史缺陷盲测基线验证（3 条流程 × 5 变体 = 15 变体）。"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from aqa.benchmark import (
    FLOW_VARIANTS,
    MUTANT_SPECS,
    BenchmarkSUTServer,
    SubmittedFinding,
    run_reference_probes,
    score_benchmark_run,
)


def test_reference_probes_kill_all_12_mutants_with_zero_fp() -> None:
    """3 个 clean 变体零误报，12 个单故障变异体全部杀伤（12/12）。"""
    assert sum(len(vs) for vs in FLOW_VARIANTS.values()) == 15
    assert len(MUTANT_SPECS) == 12

    report = run_reference_probes(flow_filter="all", repro_runs=2)
    assert report["clean_total"] == 3
    assert report["clean_false_positives"] == 0
    assert report["total_mutants"] == 12
    assert report["killed_mutants"] == 12
    assert report["mutant_detection_rate"] == 100.0
    assert report["precision"] == 100.0
    assert report["invalid_hits"] == 0
    assert report["excluded_mutants"] == []


def test_sut_never_leaks_fault_flag_in_responses_or_headers() -> None:
    """故障开关仅存于服务端私有对象，绝不泄露到响应体、响应头或 HTML。"""
    for flow, variants in FLOW_VARIANTS.items():
        for var in variants:
            if var == "clean":
                continue
            with BenchmarkSUTServer(flow, var) as sut:
                for ep in ("/health", "/checkout", "/subnumbers", "/work-orders/WO-1", "/api/invoices"):
                    with urllib.request.urlopen(f"{sut.base_url}{ep}", timeout=5.0) as resp:
                        body = resp.read().decode("utf-8", errors="ignore")
                        hdrs = str(dict(resp.headers.items()))
                        assert var not in body, f"{flow}/{var} leaked in {ep} body"
                        assert var not in hdrs, f"{flow}/{var} leaked in {ep} headers"
                        assert "_fault_code" not in body


def test_blind_scorer_rejects_unverified_timeout_and_wrong_assertion() -> None:
    """超时/异常/未验证/错断言/复现不足均计为无效命中，不计入杀伤率。"""
    bad_findings = [
        SubmittedFinding("work_order", "m1_duplicate_ledger", "WO-E1", "idempotency_violation", repro_hits=2, status="unverified"),
        SubmittedFinding("work_order", "m2_skip_auth_reassign", "WO-E2", "auth_bypass", repro_hits=3, status="timeout"),
        SubmittedFinding("work_order", "m3_toast_success_lost_on_reload", "WO-E2", "persistence_loss", repro_hits=2, status="confirmed"),
        SubmittedFinding("work_order", "m4_stale_version_overwrite", "WO-E4", "stale_overwrite", repro_hits=1, status="confirmed"),
        SubmittedFinding("work_order", "clean", "WO-E1", "idempotency_violation", repro_hits=2, status="confirmed"),
    ]
    res = score_benchmark_run(bad_findings, flow_filter="work_order")
    assert res["killed_mutants"] == 0
    assert res["mutant_detection_rate"] == 0.0
    assert res["invalid_hits"] == 4
    assert res["clean_false_positives"] == 1


def test_benchmark_cli_run(tmp_path: Path) -> None:
    """CLI `python -m aqa.cli benchmark run` 正常输出并落盘 JSON 报告。"""
    out_file = tmp_path / "bench.json"
    proc = subprocess.run(
        [sys.executable, "-m", "aqa.cli", "benchmark", "run", "--flow", "all", "--out", str(out_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["killed_mutants"] == 12
    assert data["clean_false_positives"] == 0

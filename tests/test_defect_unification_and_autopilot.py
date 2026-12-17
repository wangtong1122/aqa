"""跨阶段 3-in-1 缺陷根因归并、Autopilot 参数扩容与实时进度推送单元测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from aqa.api.routers.explorations import ExplorationCreateReq
from aqa.api.routers.projects import AutopilotTriggerReq
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import AgentTaskRow, DefectRow, ProjectRow, VersionRow
from aqa.workflows.autopilot import (
    _format_stateful_flows_block,
    _run_child_stage,
)
from aqa.workflows.defects import (
    _extract_defect_root_signature,
    _find_cross_stage_duplicate_defect,
    _merge_into_existing_defect,
    _record_spec_conflict,
    _upsert_case_defect,
)
from aqa.workflows.runtime_bridge import (
    emit_task_event,
    event_bus,
)


def test_extract_defect_root_signature_anchors_and_buckets() -> None:
    anchors, bucket = _extract_defect_root_signature(
        title="购物车提交负数数量绕过金额校验（Payback Time）",
        defect_type="需求/源码冲突",
        steps=[
            "以普通用户角色登录",
            "调用 POST http://127.0.0.1:13000/rest/basket/42/checkout?coupon=ABC",
        ],
        actual="HTTP 200 下单成功且钱包余额增加",
        root_cause="routes/order.ts#L42 未校验 quantity > 0",
        evidence=["routes/order.ts#L42", "exploration:sess1/step-001.png", "exploration:sess1/http.jsonl"],
        trace={"api_endpoints": ["POST /api/BasketItems/", "GET /api"]},
    )
    assert "/rest/basket/{id}/checkout" in anchors
    assert "/api/basketitems" in anchors
    assert "routes/order.ts" in anchors
    assert "/" not in anchors
    assert "/api" not in anchors
    assert not any(a.endswith((".png", ".jsonl")) for a in anchors)
    assert bucket == "amount_balance"

    # UUID 段归一化 + 500 堆栈不误判为 race
    uuid_anchors, uuid_bucket = _extract_defect_root_signature(
        title="订单详情接口返回 500 Internal Server Error",
        defect_type="服务异常",
        steps=["GET /api/orders/550e8400-e29b-41d4-a716-446655440000"],
        actual="SQLITE_ERROR unhandled traceback",
        root_cause="",
        evidence=[],
    )
    assert "/api/orders/{id}" in uuid_anchors
    assert uuid_bucket == "server_500"

    # 权限越权、状态流转、UI 白屏、兜底分桶
    _, b_auth = _extract_defect_root_signature("水平越权 BOLA 读取他人地址", "越权放行", [], "", "", [])
    _, b_state = _extract_defect_root_signature("Deluxe 会员升级并发竞态重复扣费", "业务逻辑", [], "", "", [])
    _, b_ui = _extract_defect_root_signature("订单页白屏与 Vue hydration 控制台报错", "页面异常", [], "", "", [])
    _, b_gen = _extract_defect_root_signature("文案展示不符合预期", "其他", [], "标题文字错误", "", [])
    assert b_auth == "auth_idor"
    assert b_state == "state_logic"
    assert b_ui == "ui_ux"
    assert b_gen == "general"

    # 泛型入口/引导源码文件、1 段路径前缀、文档/依赖路径均不得进入根因锚点
    noisy_anchors, _ = _extract_defect_root_signature(
        title="数据导出接口验证码绕过",
        defect_type="需求/源码冲突",
        steps=["POST /rest/user/data-export", "GET /rest/user", "访问 /login 和 /basket"],
        actual="at /juice-shop/server.ts:450:12 & node_modules/express/lib/router/layer.js:95:5",
        root_cause="routes/dataExport.ts 未校验验证码，入口注册于 server.ts / app.ts / routes/index.ts / main.py / routes.ts",
        evidence=[
            "juice-shop:server.ts:450",
            "juice-shop:routes/dataExport.ts:18",
            "doc:requirements/juice-shop.md",
            "/docs/security-baseline.md",
        ],
        trace={"doc_refs": ["/requirements/spec.md"], "api_endpoints": ["/rest/user/data-export"]},
    )
    assert "/rest/user/data-export" in noisy_anchors
    assert "routes/dataexport.ts" in noisy_anchors
    for forbidden in (
        "server.ts",
        "app.ts",
        "routes/index.ts",
        "main.py",
        "routes.ts",
        "/rest/user",
        "/login",
        "/basket",
        "/docs/security-baseline.md",
        "/requirements/spec.md",
        "/juice-shop/server.ts:450:12",
        "node_modules/express/lib/router/layer.js",
    ):
        assert forbidden not in noisy_anchors


def test_unrelated_spec_conflicts_never_merge_while_same_endpoint_unifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：共享 server.ts / lib/insecurity.ts / 登录前置步骤的 4 条无关 spec_conflict 绝不误归并，
    同端点不同根因桶也不误归并，而同端点同根因的 3-in-1 跨阶段链路仍可正常归并。
    """
    from aqa.db.tables import TestCaseRow, TestRunRow

    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'spec_conflict_iso.db'}")
    reset_engine()
    init_db()
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="p-iso", code="ISO", name="Juice Shop", auto_confirm_repro_defect=True))
            db.flush()
            db.add(VersionRow(id="v-iso", project_id="p-iso", name="v1.3.0", status="active"))
            db.flush()
            db.add(
                TestRunRow(
                    id="run-iso-s6",
                    project_id="p-iso",
                    version_id="v-iso",
                    kind="requirement",
                    status="completed",
                )
            )
            db.add(
                AgentTaskRow(
                    id="task-iso-s3",
                    project_id="p-iso",
                    version_id="v-iso",
                    workflow="case_design",
                    status="running",
                )
            )
            db.add(
                TestCaseRow(
                    id="tc-iso-checkout-neg",
                    code="TP-ISO-0001",
                    project_id="p-iso",
                    version_id="v-iso",
                    title="购物车负数量结算绕过校验",
                    module="basket",
                    dimension="security",
                    priority="P0",
                    actor="alice",
                    steps=[
                        "POST /rest/user/login 登录普通用户",
                        "POST /rest/basket/6/checkout 提交负数 quantity=-5",
                    ],
                    expectations=[],
                    trace={
                        "api_endpoints": ["POST /rest/basket/:id/checkout"],
                        "code_refs": ["server.ts:620", "routes/order.ts:42"],
                    },
                    status="approved",
                )
            )

        # 1) user 分片：数据导出验证码绕过（引用 server.ts / routes/dataExport.ts / lib/insecurity.ts）
        r_captcha = _record_spec_conflict(
            task_id="task-iso-s3",
            project_id="p-iso",
            version_id="v-iso",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "数据导出接口验证码绕过 — 未请求验证码时 verifyImageCaptcha 直接放行",
                "severity": "major",
                "conflict_type": "缺失权限校验",
                "expected_behavior": "POST /rest/user/data-export 必须强制校验有效图片验证码",
                "actual_code_behavior": "POST /rest/user/data-export 在未请求验证码时 verifyImageCaptcha 直接放行",
                "recommendation": "在 routes/dataExport.ts 强制要求 captchaId 非空且命中服务端记录",
                "code_refs": [
                    "juice-shop:server.ts:450",
                    "juice-shop:routes/dataExport.ts:18",
                    "juice-shop:routes/captcha.ts:42",
                    "juice-shop:lib/insecurity.ts:88",
                ],
                "doc_refs": ["doc:requirements/juice-shop.md"],
                "steps": ["POST /rest/user/login 登录", "POST /rest/user/data-export 跳过验证码"],
            },
        )
        assert r_captcha.get("deduplicated") is not True

        # 2) wallet 分片：checkout 钱包跨用户扣款（同样引用 server.ts / lib/insecurity.ts / 登录步骤）
        r_wallet = _record_spec_conflict(
            task_id="task-iso-s3",
            project_id="p-iso",
            version_id="v-iso",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "POST /rest/basket/:id/checkout 钱包支付使用客户端可控 req.body.UserId，跨用户钱包扣款风险",
                "severity": "critical",
                "conflict_type": "缺失权限校验",
                "expected_behavior": "钱包支付必须从服务端登录态提取当前用户 ID 扣款",
                "actual_code_behavior": "POST /rest/basket/:id/checkout 直接使用客户端提交的 req.body.UserId 扣除他人钱包余额",
                "recommendation": "在 routes/order.ts 中改用 security.authenticatedUsers 获取当前登录用户 ID，严禁信任 req.body.UserId，避免跨用户钱包扣款",
                "code_refs": [
                    "juice-shop:server.ts:620",
                    "juice-shop:routes/order.ts:85",
                    "juice-shop:lib/insecurity.ts:95",
                ],
                "doc_refs": ["doc:requirements/juice-shop.md"],
                "steps": ["POST /rest/user/login 登录", "POST /rest/basket/6/checkout 篡改 UserId"],
            },
        )
        assert r_wallet.get("deduplicated") is not True
        assert r_wallet["defect_id"] != r_captcha["defect_id"]

        # 3) order-history 分片：GET /rest/order-history 匿名访问 500 + 堆栈泄露
        r_oh_500 = _record_spec_conflict(
            task_id="task-iso-s3",
            project_id="p-iso",
            version_id="v-iso",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "GET /rest/order-history 匿名访问 500 + 堆栈泄露路径",
                "severity": "major",
                "conflict_type": "异常处理缺陷",
                "expected_behavior": "匿名请求 GET /rest/order-history 应返回 401 且不泄露源码路径",
                "actual_code_behavior": "GET /rest/order-history 未判空导致 HTTP 500 并输出 /juice-shop/routes/orderHistory.ts:15:10 堆栈",
                "recommendation": "为 /rest/order-history 补充鉴权中间件并屏蔽生产环境堆栈信息",
                "code_refs": [
                    "juice-shop:server.ts:710",
                    "juice-shop:routes/orderHistory.ts:15",
                    "juice-shop:lib/insecurity.ts:99",
                ],
                "doc_refs": ["doc:requirements/juice-shop.md"],
            },
        )
        assert r_oh_500.get("deduplicated") is not True
        assert r_oh_500["defect_id"] not in {r_captcha["defect_id"], r_wallet["defect_id"]}

        # 4) order-history 分片同文件不同端点：PUT /rest/order-history/:id/delivery-status 缺少订单存在性校验
        r_oh_deliv = _record_spec_conflict(
            task_id="task-iso-s3",
            project_id="p-iso",
            version_id="v-iso",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "PUT /rest/order-history/:id/delivery-status 缺少订单存在性校验，不存在 ID 返回 200",
                "severity": "minor",
                "conflict_type": "需求与源码不一致",
                "expected_behavior": "更新不存在订单的配送状态时应返回 404",
                "actual_code_behavior": "PUT /rest/order-history/:id/delivery-status 对不存在 ID 直接返回 200",
                "recommendation": "在 routes/orderHistory.ts 更新前检查订单记录是否存在",
                "code_refs": [
                    "juice-shop:server.ts:712",
                    "juice-shop:routes/orderHistory.ts:42",
                    "juice-shop:lib/insecurity.ts:99",
                ],
                "doc_refs": ["doc:requirements/juice-shop.md"],
            },
        )
        assert r_oh_deliv.get("deduplicated") is not True
        assert len({r_captcha["defect_id"], r_wallet["defect_id"], r_oh_500["defect_id"], r_oh_deliv["defect_id"]}) == 4

        # 5) 与 #2 同端点 (POST /rest/basket/:id/checkout) 但不同根因桶 (amount_balance vs auth_idor) 的负数数量缺陷：必须独立建单
        r_checkout_neg = _record_spec_conflict(
            task_id="task-iso-s3",
            project_id="p-iso",
            version_id="v-iso",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "结算接口未校验购物车负数数量可能导致负金额退款",
                "severity": "major",
                "defect_type": "需求/源码冲突",
                "expected": "数量 <= 0 时拒绝结算并返回 400",
                "actual": "源码未对 POST /rest/basket/:id/checkout 的 quantity 做正数检查",
                "root_cause": "routes/order.ts#L42 缺少数量正数下限校验",
                "code_refs": ["juice-shop:server.ts:620", "juice-shop:routes/order.ts:42"],
            },
        )
        assert r_checkout_neg.get("deduplicated") is not True
        assert r_checkout_neg["defect_id"] != r_wallet["defect_id"]

        # 5b) 同端点 + 同根因桶的重复 spec_conflict 合并时不得覆盖已有非空 root_cause
        r_checkout_neg_dup = _record_spec_conflict(
            task_id="task-iso-s3",
            project_id="p-iso",
            version_id="v-iso",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "购物车 checkout 提交负数数量导致负金额异常退款",
                "severity": "major",
                "defect_type": "需求/源码冲突",
                "expected": "拒绝负数数量",
                "actual": "POST /rest/basket/:id/checkout 允许负数 quantity",
                "root_cause": "这是一段更长的重复静态分析建议，不应在 spec_conflict+spec_conflict 合并时直接覆盖原有根因说明",
                "code_refs": ["juice-shop:routes/order.ts:44"],
            },
        )
        assert r_checkout_neg_dup.get("deduplicated") is True
        assert r_checkout_neg_dup["defect_id"] == r_checkout_neg["defect_id"]

        # 校验前 4 条缺陷各自独立且字段未被串改，第 5 条保留原 root_cause
        with session_scope() as db:
            d_cap = db.get(DefectRow, r_captcha["defect_id"])
            d_wal = db.get(DefectRow, r_wallet["defect_id"])
            d_neg = db.get(DefectRow, r_checkout_neg["defect_id"])
            assert d_cap is not None and d_wal is not None and d_neg is not None
            assert d_cap.severity == "major"
            assert "dataExport.ts" in (d_cap.root_cause or "")
            assert "req.body.UserId" not in (d_cap.root_cause or "")
            assert d_wal.severity == "critical"
            assert "req.body.UserId" in (d_wal.root_cause or "")
            assert d_neg.root_cause == "routes/order.ts#L42 缺少数量正数下限校验"
            assert db.query(DefectRow).filter_by(project_id="p-iso").count() == 5

            # 6) 真跨阶段 3-in-1：POST /rest/basket/{id}/checkout 负数数量 spec_conflict -> executable -> exploration 仍统一合并为 1 条
            d_exec, is_new_exec = _upsert_case_defect(
                db,
                project_id="p-iso",
                version_id="v-iso",
                requirement_id=None,
                test_case_id="tc-iso-checkout-neg",
                source_run_id="run-iso-s6",
                title="[TP-ISO-0001] 购物车负数量结算绕过校验",
                severity="critical",
                defect_type="金额/账实对账漏洞",
                auto_confirm=True,
                steps=[
                    "POST /rest/user/login 登录普通用户",
                    "调用 POST http://127.0.0.1:13000/rest/basket/6/checkout 结算负数数量",
                ],
                expected="返回 400 拒绝结算",
                actual="HTTP 200 结算成功，钱包余额反向增加 99.50 元",
                root_cause="routes/order.ts 结算逻辑直接乘以负数 quantity 导致 Payback Time 退款漏洞（已 3/3 实证复现）",
                evidence=["run:run-iso-s6", "evidence/run-iso-s6/http.jsonl"],
                repro_count=3,
                repro_total=3,
                source_kind="executable",
                created_by={"workflow": "script_generation", "model": "glm-5.2"},
                is_verified=True,
                attempts=[
                    {"attempt_id": "iso-s6-att-1", "outcome": "failed", "is_verified": True, "is_independent_repro": False},
                    {"attempt_id": "iso-s6-att-2", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                    {"attempt_id": "iso-s6-att-3", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                ],
            )
            assert is_new_exec is False
            assert d_exec.id == r_checkout_neg["defect_id"]

            exp_ev = ["exploration:sess-iso/step-004.png", "exploration:sess-iso/http.jsonl"]
            exp_anchors, exp_bucket = _extract_defect_root_signature(
                "探索发现购物车提交负数量结账后余额异常增加",
                "业务缺陷",
                ["访问 /#/basket 修改数量为 -2 并点击 Checkout"],
                "POST /rest/basket/99/checkout 返回 200",
                "负数数量未被拦截",
                exp_ev,
            )
            dup_exp = _find_cross_stage_duplicate_defect(
                db,
                "p-iso",
                "v-iso",
                exp_anchors,
                exp_bucket,
                "探索发现购物车提交负数量结账后余额异常增加",
                incoming_source_kind="exploration",
            )
            assert dup_exp is not None
            assert dup_exp.id == r_checkout_neg["defect_id"]
            _merge_into_existing_defect(
                dup_exp,
                severity="major",
                defect_type="业务缺陷",
                auto_confirm=True,
                steps=["访问 /#/basket 提交负数数量"],
                expected="拦截负数",
                actual="POST /rest/basket/99/checkout 返回 200",
                root_cause="short",
                evidence=exp_ev,
                repro_count=1,
                repro_total=1,
                source_kind="exploration",
                created_by={"workflow": "exploration", "session_id": "sess-iso"},
            )
            db.flush()

        with session_scope() as db:
            unified_neg = db.get(DefectRow, r_checkout_neg["defect_id"])
            assert unified_neg is not None
            assert unified_neg.source_kind == "executable"
            assert unified_neg.status == "open"
            assert unified_neg.severity == "critical"
            assert unified_neg.created_by.get("merged_sources") == ["spec_conflict", "executable", "exploration"]
            assert db.query(DefectRow).filter_by(project_id="p-iso").count() == 5
    finally:
        reset_engine()


def test_cross_stage_three_in_one_defect_unification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aqa.db.tables import TestCaseRow, TestRunRow

    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'unify.db'}")
    reset_engine()
    init_db()
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="p-unify", code="UN", name="Unify Shop", auto_confirm_repro_defect=True))
            db.flush()
            db.add(VersionRow(id="v-unify", project_id="p-unify", name="v1.0.0", status="active"))
            db.flush()
            db.add(
                TestRunRow(
                    id="run-s6",
                    project_id="p-unify",
                    version_id="v-unify",
                    kind="requirement",
                    status="completed",
                )
            )
            db.add(
                TestCaseRow(
                    id="tc-checkout-neg",
                    code="TP-UN-0001",
                    project_id="p-unify",
                    version_id="v-unify",
                    title="购物车负数量结算绕过校验",
                    module="basket",
                    dimension="security",
                    priority="P0",
                    actor="alice",
                    steps=["POST /rest/basket/6/checkout 提交负数 quantity=-5"],
                    expectations=[],
                    trace={"api_endpoints": ["POST /rest/basket/:id/checkout"], "code_refs": ["routes/order.ts"]},
                    status="approved",
                )
            )
            db.add(
                TestCaseRow(
                    id="tc-wallet-neg",
                    code="TP-UN-0002",
                    project_id="p-unify",
                    version_id="v-unify",
                    title="钱包充值负数金额校验",
                    module="wallet",
                    dimension="security",
                    priority="P1",
                    actor="alice",
                    steps=["PUT /rest/wallet/balance 提交负数金额"],
                    expectations=[],
                    trace={"api_endpoints": ["PUT /rest/wallet/balance"]},
                    status="approved",
                )
            )
            db.add(
                AgentTaskRow(
                    id="task-s3",
                    project_id="p-unify",
                    version_id="v-unify",
                    workflow="case_design",
                    status="running",
                )
            )

        # Stage 3: 静态源码审计直报 spec_conflict（pending_confirm, repro=0）
        rec_s3 = _record_spec_conflict(
            task_id="task-s3",
            project_id="p-unify",
            version_id="v-unify",
            workflow="case_design",
            model="glm-5.2",
            args={
                "title": "结算接口未校验购物车负数数量可能导致负金额退款",
                "severity": "major",
                "defect_type": "需求/源码冲突",
                "expected": "数量 <= 0 时拒绝结算并返回 400",
                "actual": "源码未对 POST /rest/basket/:id/checkout 的 quantity 做正数检查",
                "root_cause": "routes/order.ts#L42 缺少下限校验",
                "code_refs": ["routes/order.ts#L42"],
            },
        )
        assert rec_s3["recorded"] is True
        assert rec_s3["source_kind"] == "spec_conflict"
        assert rec_s3["status"] == "pending_confirm"
        spec_defect_id = rec_s3["defect_id"]

        # Stage 5/6: 动态脚本实跑复现同一接口 + 同一根因桶 -> 应合并升级为 executable + open
        with session_scope() as db:
            d_s5, is_new_s5 = _upsert_case_defect(
                db,
                project_id="p-unify",
                version_id="v-unify",
                requirement_id=None,
                test_case_id="tc-checkout-neg",
                source_run_id="run-s6",
                title="[TP-UN-0001] 购物车负数量结算绕过校验",
                severity="critical",
                defect_type="金额/账实对账漏洞",
                auto_confirm=True,
                steps=["调用 POST http://127.0.0.1:13000/rest/basket/6/checkout 结算负数数量"],
                expected="返回 400 拒绝结算",
                actual="HTTP 200 结算成功，钱包余额反向增加 99.50 元",
                root_cause="routes/order.ts 结算逻辑直接乘以负数 quantity 导致 Payback Time 退款漏洞（已 3/3 实证复现）",
                evidence=["run:run-s6", "evidence/run-s6/http.jsonl"],
                repro_count=3,
                repro_total=3,
                source_kind="executable",
                created_by={"workflow": "script_generation", "model": "glm-5.2"},
                is_verified=True,
                attempts=[
                    {"attempt_id": "unify-s6-att-1", "outcome": "failed", "is_verified": True, "is_independent_repro": False},
                    {"attempt_id": "unify-s6-att-2", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                    {"attempt_id": "unify-s6-att-3", "outcome": "failed", "is_verified": True, "is_independent_repro": True},
                ],
            )
            assert is_new_s5 is False
            assert d_s5.id == spec_defect_id

        # 重新开启独立 Session 验证 SQLAlchemy 完整持久化（含 JSON 字段 merged_sources）
        with session_scope() as db:
            unified = db.get(DefectRow, spec_defect_id)
            assert unified is not None
            assert unified.source_kind == "executable"
            assert unified.status == "open"
            assert unified.severity == "critical"
            assert unified.defect_type == "金额/账实对账漏洞"
            assert unified.test_case_id == "tc-checkout-neg"
            assert unified.source_run_id == "run-s6"
            assert unified.repro_count == 3
            assert unified.repro_total == 3
            assert "routes/order.ts#L42" in unified.evidence
            assert "run:run-s6" in unified.evidence
            assert "evidence/run-s6/http.jsonl" in unified.evidence
            assert unified.created_by.get("merged_sources") == ["spec_conflict", "executable"]
            assert db.query(DefectRow).filter_by(project_id="p-unify").count() == 1

            # Stage 7: 浏览器探索在另一 basket ID 上复现同一根因 -> 合并截图证据且不新增缺陷行
            exp_ev = ["exploration:sess-7/step-009.png", "exploration:sess-7/http.jsonl"]
            exp_anchors, exp_bucket = _extract_defect_root_signature(
                "探索发现购物车提交负数量结账后余额异常增加",
                "业务缺陷",
                ["访问 /#/basket 修改数量为 -2 并点击 Checkout"],
                "POST /rest/basket/99/checkout 返回 200",
                "负数数量未被拦截",
                exp_ev,
            )
            dup_exp = _find_cross_stage_duplicate_defect(
                db,
                "p-unify",
                "v-unify",
                exp_anchors,
                exp_bucket,
                "探索发现购物车提交负数量结账后余额异常增加",
                incoming_source_kind="exploration",
            )
            assert dup_exp is not None
            assert dup_exp.id == spec_defect_id
            _merge_into_existing_defect(
                dup_exp,
                severity="major",
                defect_type="业务缺陷",
                auto_confirm=True,
                steps=["访问 /#/basket 提交负数数量"],
                expected="拦截负数",
                actual="POST /rest/basket/99/checkout 返回 200",
                root_cause="short",
                evidence=exp_ev,
                repro_count=1,
                repro_total=1,
                source_kind="exploration",
                created_by={"workflow": "exploration", "session_id": "sess-7"},
            )
            db.flush()

            # 不同端点 (/rest/wallet/balance) 即使同为 amount_balance 桶也必须新建独立缺陷单
            d_other, is_new_other = _upsert_case_defect(
                db,
                project_id="p-unify",
                version_id="v-unify",
                requirement_id=None,
                test_case_id="tc-wallet-neg",
                title="[TP-UN-0002] 钱包充值负数金额校验",
                severity="major",
                defect_type="金额/账实对账漏洞",
                auto_confirm=True,
                steps=["PUT /rest/wallet/balance 传入负数 balance=-100"],
                expected="返回 400",
                actual="HTTP 200 余额被扣成负数",
                root_cause="routes/wallet.ts 未校验金额为正",
                evidence=["run:run-wallet"],
                repro_count=2,
                repro_total=2,
                source_kind="executable",
                created_by={"workflow": "script_generation"},
            )
            assert is_new_other is True
            assert d_other.id != spec_defect_id

        with session_scope() as db:
            unified_after = db.get(DefectRow, spec_defect_id)
            assert unified_after is not None
            assert unified_after.source_kind == "executable"
            assert unified_after.severity == "critical"
            assert "routes/order.ts#L42" in unified_after.evidence
            assert "run:run-s6" in unified_after.evidence
            assert "exploration:sess-7/step-009.png" in unified_after.evidence
            assert "exploration:sess-7/http.jsonl" in unified_after.evidence
            assert unified_after.created_by.get("merged_sources") == ["spec_conflict", "executable", "exploration"]
            assert db.query(DefectRow).filter_by(project_id="p-unify").count() == 2
    finally:
        reset_engine()


def test_autopilot_and_exploration_request_defaults_and_bounds() -> None:
    req = AutopilotTriggerReq()
    # 0 表示不设固定条数，按需求/模块复杂度自动决定
    assert req.target_cases == 0
    assert req.max_shards == 6
    assert req.exploration_personas == ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"]
    assert "security_auditor" in req.exploration_personas
    assert req.exploration_max_steps == 45
    assert req.model is None

    # 空白 model 字符串必须归一化为 None，避免覆盖分阶段路由
    assert AutopilotTriggerReq(model="").model is None
    assert AutopilotTriggerReq(model="   ").model is None
    assert AutopilotTriggerReq(model=" glm-5.2 ").model == "glm-5.2"

    # 上限放宽至 300 / 20 / 500
    high = AutopilotTriggerReq(target_cases=300, max_shards=20, exploration_max_steps=500)
    assert high.target_cases == 300
    assert high.max_shards == 20
    assert high.exploration_max_steps == 500

    with pytest.raises(ValidationError):
        AutopilotTriggerReq(target_cases=301)
    with pytest.raises(ValidationError):
        AutopilotTriggerReq(max_shards=21)
    with pytest.raises(ValidationError):
        AutopilotTriggerReq(exploration_max_steps=501)

    exp_default = ExplorationCreateReq(title="全站探索", charter="验证核心交易链路与权限隔离", model="  ")
    assert exp_default.max_steps == 45
    assert exp_default.model is None
    assert ExplorationCreateReq(title="长步数探索", charter="深度探索全站功能流程", max_steps=500).max_steps == 500
    with pytest.raises(ValidationError):
        ExplorationCreateReq(title="超限探索", charter="超过最大步数限制测试", max_steps=501)


async def test_run_child_stage_relays_live_progress_and_stateful_flows_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aqa.db.tables import TestCaseRow

    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'progress.db'}")
    reset_engine()
    init_db()
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="p-prog", code="PG", name="Progress"))
            db.flush()
            db.add(VersionRow(id="v-prog", project_id="p-prog", name="v1.0.0", status="active"))
            db.flush()
            db.add(
                AgentTaskRow(
                    id="master-task",
                    project_id="p-prog",
                    version_id="v-prog",
                    workflow="full_auto",
                    status="running",
                    result={},
                )
            )
            db.add(
                AgentTaskRow(
                    id="child-task",
                    project_id="p-prog",
                    version_id="v-prog",
                    workflow="script_generation",
                    status="running",
                    result={},
                )
            )
            db.add(
                TestCaseRow(
                    id="tc-p1",
                    code="TP-PG-0001",
                    project_id="p-prog",
                    version_id="v-prog",
                    title="主流程校验",
                    module="order",
                    dimension="functional",
                    priority="P0",
                    actor="alice",
                    steps=["s1"],
                    expectations=[],
                    status="approved",
                )
            )

        q_master = event_bus.subscribe("task:master-task")

        async def _fake_child() -> None:
            emit_task_event("child-task", "progress", "[脚本生成 1/1] 用例 TP-PG-0001 -> passed（通过 1，命中缺陷 0）")
            await asyncio.sleep(0.02)
            with session_scope() as db_c:
                crow = db_c.get(AgentTaskRow, "child-task")
                if crow:
                    crow.status = "completed"
                    crow.result = {"ok": True}
            event_bus.publish("task:child-task", {"type": "done", "status": "completed"})

        try:
            status, res, err = await _run_child_stage(
                "master-task",
                "script_generation",
                "自动化脚本生成与双跑幂等验证",
                "child-task",
                _fake_child(),
                stage_index=5,
                project_id="p-prog",
                version_id="v-prog",
            )
            assert status == "completed"
            assert res == {"ok": True}
            assert err == ""

            received: list[dict] = []
            while not q_master.empty():
                received.append(q_master.get_nowait())
            prog_events = [e for e in received if e.get("type") == "autopilot_progress"]
            assert len(prog_events) >= 1
            assert "TP-PG-0001" in prog_events[0]["message"]

            with session_scope() as db:
                mrow = db.get(AgentTaskRow, "master-task")
                assert mrow is not None
                lp = (mrow.result or {}).get("live_progress")
                assert isinstance(lp, dict)
                assert lp["stage_index"] == 5
                assert lp["label"] == "自动化脚本生成与双跑幂等验证"
                assert "TP-PG-0001" in lp["latest_message"]
                assert lp["counts"]["cases"] == 1
                assert lp["updated_at"]
        finally:
            event_bus.unsubscribe("task:master-task", q_master)

        # 验证 stateful_flows 渲染块
        flows = [
            {
                "id": "checkout_payment_reconciliation",
                "title": "购物车结算与钱包账实对账",
                "description": "端到端下单、优惠券与余额守恒",
                "matched_endpoints": ["POST /api/BasketItems", "POST /rest/basket/:id/checkout"],
                "invariants": ["禁止负数数量/负金额", "下单前后钱包余额与库存守恒"],
            }
        ]
        block = _format_stateful_flows_block(flows, shard_module="basket", include_all=False)
        assert "### 跨接口长链路交易与账实对账蓝图" in block
        assert "POST /rest/basket/:id/checkout" in block
        assert "禁止负数数量/负金额" in block
    finally:
        reset_engine()

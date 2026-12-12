"""状态机长链路交易蓝图（stateful_flows）与上下文上限提升单元测试。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aqa.config import Account, DatabaseConfig, EnvironmentConfig, ProjectConfig
from aqa.context.code_map_collector import collect_repo_risk_hints
from aqa.context.db_schema_collector import collect_project_db_schemas
from aqa.context.hub import (
    ProjectContextHub,
    _render_coverage_ledger_md,
    build_coverage_ledger,
    synthesize_stateful_flows,
)
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    ProjectDatabaseRow,
    ProjectRepoRow,
    ProjectRow,
    VersionRow,
)
from aqa.db.tables import TestCaseRow as CaseRow
from aqa.db.tables import TestScriptRow as ScriptRow
from aqa.secrets import encrypt_value, generate_master_key


def _ecommerce_apis() -> list[dict[str, Any]]:
    return [
        # 1. Checkout / Payment / Wallet / Coupon / Inventory
        {"method": "GET", "path": "/rest/basket/:id", "file": "routes/basket.ts", "line": 12, "auth": []},
        {"method": "POST", "path": "/api/BasketItems/", "file": "routes/basketItems.ts", "line": 18, "auth": []},
        {"method": "PUT", "path": "/api/BasketItems/:id", "file": "routes/basketItems.ts", "line": 30, "auth": []},
        {"method": "PUT", "path": "/rest/basket/:id/coupon/:coupon", "file": "routes/coupon.ts", "line": 15, "auth": []},
        {"method": "POST", "path": "/rest/basket/:id/checkout", "file": "routes/order.ts", "line": 40, "auth": []},
        {"method": "GET", "path": "/api/Addresss", "file": "routes/address.ts", "line": 10, "auth": []},
        {"method": "POST", "path": "/api/Addresss", "file": "routes/address.ts", "line": 22, "auth": []},
        {"method": "GET", "path": "/api/Deliverys", "file": "routes/delivery.ts", "line": 9, "auth": []},
        {"method": "GET", "path": "/rest/wallet/balance", "file": "routes/wallet.ts", "line": 11, "auth": []},
        {"method": "PUT", "path": "/rest/wallet/balance", "file": "routes/wallet.ts", "line": 25, "auth": []},
        {"method": "GET", "path": "/api/Cards", "file": "routes/card.ts", "line": 14, "auth": []},
        {"method": "POST", "path": "/api/Cards", "file": "routes/card.ts", "line": 28, "auth": []},
        {"method": "GET", "path": "/rest/order-history", "file": "routes/orderHistory.ts", "line": 17, "auth": []},
        {"method": "GET", "path": "/api/Quantitys", "file": "routes/quantity.ts", "line": 8, "auth": []},
        # 2. Membership / Deluxe / Privilege
        {"method": "GET", "path": "/rest/deluxe-membership", "file": "routes/deluxe.ts", "line": 10, "auth": []},
        {"method": "POST", "path": "/rest/deluxe-membership", "file": "routes/deluxe.ts", "line": 26, "auth": []},
        # 3. User-owned resources (also overlaps with address/card/basket/wallet/complaint/recycle/feedback/memory/profile)
        {"method": "GET", "path": "/api/Memorys", "file": "routes/memory.ts", "line": 11, "auth": []},
        {"method": "POST", "path": "/api/Recycles", "file": "routes/recycle.ts", "line": 16, "auth": []},
        {"method": "GET", "path": "/profile", "file": "routes/userProfile.ts", "line": 19, "auth": []},
        # 4. Feedback / Review / Like / Complaint / Upload
        {"method": "POST", "path": "/api/Feedbacks", "file": "routes/feedback.ts", "line": 12, "auth": []},
        {"method": "GET", "path": "/rest/products/:id/reviews", "file": "routes/showProductReviews.ts", "line": 10, "auth": []},
        {"method": "PATCH", "path": "/rest/products/reviews", "file": "routes/updateProductReviews.ts", "line": 14, "auth": []},
        {"method": "POST", "path": "/rest/products/reviews", "file": "routes/likeProductReviews.ts", "line": 18, "auth": []},
        {"method": "POST", "path": "/api/Complaints", "file": "routes/complaint.ts", "line": 15, "auth": []},
        {"method": "POST", "path": "/file-upload", "file": "routes/fileUpload.ts", "line": 21, "auth": []},
    ]


def _ecommerce_routes() -> list[dict[str, Any]]:
    return [
        {"path": "/search", "component": "SearchResultComponent"},
        {"path": "/basket", "component": "BasketComponent"},
        {"path": "/address/select", "component": "AddressSelectComponent"},
        {"path": "/delivery-method", "component": "DeliveryMethodComponent"},
        {"path": "/payment/shop", "component": "PaymentComponent"},
        {"path": "/wallet", "component": "WalletComponent"},
        {"path": "/order-history", "component": "OrderHistoryComponent"},
        {"path": "/deluxe-membership", "component": "DeluxeUserComponent"},
        {"path": "/complain", "component": "ComplaintComponent"},
        {"path": "/contact", "component": "ContactComponent"},
        {"path": "/profile", "component": "ProfileComponent"},
    ]


def _ecommerce_db_schemas() -> list[dict[str, Any]]:
    return [
        {
            "name": "juice_db",
            "tables": [
                "Users",
                "Products",
                "Quantities",
                "Baskets",
                "BasketItems",
                "Addresses",
                "Deliveries",
                "Wallets",
                "Cards",
                "Feedbacks",
                "Complaints",
                "Recycles",
                "Memories",
            ],
            "foreign_keys": [
                {"table": "Baskets", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "BasketItems", "column": "BasketId", "ref_table": "Baskets", "ref_column": "id"},
                {"table": "BasketItems", "column": "ProductId", "ref_table": "Products", "ref_column": "id"},
                {"table": "Quantities", "column": "ProductId", "ref_table": "Products", "ref_column": "id"},
                {"table": "Wallets", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "Cards", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "Addresses", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "Feedbacks", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "Complaints", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "Recycles", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
                {"table": "Memories", "column": "UserId", "ref_table": "Users", "ref_column": "id"},
            ],
        }
    ]


def test_synthesize_stateful_flows_ecommerce_with_fk_edges() -> None:
    flows = synthesize_stateful_flows(
        _ecommerce_apis(),
        _ecommerce_routes(),
        db_schemas=_ecommerce_db_schemas(),
    )
    flow_map = {f["flow_id"]: f for f in flows}
    assert set(flow_map.keys()) == {
        "checkout_payment_reconciliation",
        "membership_privilege_integrity",
        "cross_actor_ownership_matrix",
        "feedback_upload_workflow",
    }

    checkout = flow_map["checkout_payment_reconciliation"]
    assert "POST /rest/basket/:id/checkout" in checkout["matched_endpoints"]
    assert "PUT /rest/basket/:id/coupon/:coupon" in checkout["matched_endpoints"]
    assert "PUT /rest/wallet/balance" in checkout["matched_endpoints"]
    assert "GET /api/Quantitys" in checkout["matched_endpoints"]
    assert "BasketItems.BasketId -> Baskets.id" in checkout["fk_edges"]
    assert "Wallets.UserId -> Users.id" in checkout["fk_edges"]
    assert "Quantities.ProductId -> Products.id" in checkout["fk_edges"]
    assert "/basket" in checkout["matched_routes"]
    assert any("query_readonly_db" in inv for inv in checkout["invariants"])
    assert any("Payback Time" in inv for inv in checkout["invariants"])

    membership = flow_map["membership_privilege_integrity"]
    assert "GET /rest/deluxe-membership" in membership["matched_endpoints"]
    assert "POST /rest/deluxe-membership" in membership["matched_endpoints"]
    assert "/deluxe-membership" in membership["matched_routes"]
    assert any("Deluxe Fraud" in inv for inv in membership["invariants"])

    ownership = flow_map["cross_actor_ownership_matrix"]
    assert "POST /api/Addresss" in ownership["matched_endpoints"]
    assert "POST /api/Cards" in ownership["matched_endpoints"]
    assert "GET /api/Memorys" in ownership["matched_endpoints"]
    assert "GET /profile" in ownership["matched_endpoints"]
    assert "Addresses.UserId -> Users.id" in ownership["fk_edges"]
    assert "Memories.UserId -> Users.id" in ownership["fk_edges"]
    assert any("BOLA" in inv and "[AQA-TEST]" in inv for inv in ownership["invariants"])
    assert any("Mass Assignment" in inv and "UserId" in inv for inv in ownership["invariants"])

    feedback = flow_map["feedback_upload_workflow"]
    assert "POST /api/Feedbacks" in feedback["matched_endpoints"]
    assert "PATCH /rest/products/reviews" in feedback["matched_endpoints"]
    assert "POST /rest/products/reviews" in feedback["matched_endpoints"]
    assert "POST /api/Complaints" in feedback["matched_endpoints"]
    assert "POST /file-upload" in feedback["matched_endpoints"]
    assert "Feedbacks.UserId -> Users.id" in feedback["fk_edges"]
    assert any("race_burst" in inv for inv in feedback["invariants"])
    assert any("author" in inv for inv in feedback["invariants"])


def test_synthesize_stateful_flows_requires_at_least_two_unique_endpoints() -> None:
    # 重复的同一端点只计 1 个，不得误生成蓝图
    single_dup = [
        {"method": "GET", "path": "/rest/deluxe-membership"},
        {"method": "GET", "path": "/rest/deluxe-membership"},
        {"method": "GET", "path": "/rest/products/search"},
    ]
    assert synthesize_stateful_flows(single_dup, []) == []

    # 2 个不同端点仅命中 membership 域
    only_membership = [
        {"method": "GET", "path": "/rest/deluxe-membership"},
        {"method": "POST", "path": "/rest/deluxe-membership"},
    ]
    flows = synthesize_stateful_flows(only_membership, [])
    assert [f["flow_id"] for f in flows] == ["membership_privilege_integrity"]


def test_build_coverage_ledger_backward_compat_markdown_and_lifted_caps() -> None:
    apis = _ecommerce_apis()
    routes = _ecommerce_routes()

    # 1. 旧位置参数调用完全向后兼容（不传 db_schemas）
    ledger_legacy = build_coverage_ledger(apis, routes, [], [])
    assert len(ledger_legacy["stateful_flows"]) == 4

    # 2. 传入 db_schemas 关键字参数并校验 Markdown 渲染包含 Stateful Flows & Invariants
    ledger = build_coverage_ledger(
        apis,
        routes,
        [],
        [{"title": "basket get", "steps": [], "trace": {"api_endpoints": ["GET /rest/basket/1"]}}],
        visited_urls=["http://127.0.0.1:3000/#/search"],
        db_schemas=_ecommerce_db_schemas(),
    )
    md = _render_coverage_ledger_md(ledger)
    assert "## 跨接口长链路交易与账实对账蓝图 (Stateful Flows & Invariants)" in md
    for flow_id in (
        "checkout_payment_reconciliation",
        "membership_privilege_integrity",
        "cross_actor_ownership_matrix",
        "feedback_upload_workflow",
    ):
        assert f"`{flow_id}`" in md
    assert "POST /rest/basket/:id/checkout" in md
    assert "BasketItems.BasketId -> Baskets.id" in md
    assert "Deluxe Fraud" in md

    # 3. 校验分片未覆盖接口上限提升至 50、未访问前端路由全量展示（不截断在 20/40）
    many_apis = [{"method": "GET", "path": f"/api/orders/op-{i}", "file": "orders.py", "line": i + 1} for i in range(55)]
    many_routes = [{"path": f"/orders/page-{i}", "component": f"Page{i}"} for i in range(48)]
    big_ledger = build_coverage_ledger(many_apis, many_routes, [], [])
    order_shard = next(s for s in big_ledger["shards"] if s["module_key"] == "order")
    assert len(order_shard["uncovered_endpoints"]) == 50
    assert len(big_ledger["uncovered_frontend_routes"]) == 48

    big_md = _render_coverage_ledger_md(big_ledger)
    assert "GET /api/orders/op-49" in big_md
    assert "/orders/page-47" in big_md


def test_lifted_risk_hints_cap_and_db_fk_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("AQA_SEED_DEMO", "0")

    # 1. risk_hints 默认上限提升至 300（原 80 会截断 120 条）
    many_unauth = [
        {"repo": "shop", "file": "server.ts", "line": i + 1, "method": "POST", "path": f"/api/orders/action-{i}", "auth": []}
        for i in range(320)
    ]
    hints_default = collect_repo_risk_hints([], many_unauth)
    assert len(hints_default) == 300

    # 2. db_schema_collector 写入结构化 foreign_keys 并透传至 ProjectContextHub.materialize_task_context
    biz_db = tmp_path / "shop.sqlite"
    conn = sqlite3.connect(str(biz_db))
    try:
        conn.executescript(
            """
            CREATE TABLE Users (id INTEGER PRIMARY KEY, email TEXT);
            CREATE TABLE Products (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE Baskets (id INTEGER PRIMARY KEY, UserId INTEGER, FOREIGN KEY (UserId) REFERENCES Users(id));
            CREATE TABLE BasketItems (
                id INTEGER PRIMARY KEY,
                BasketId INTEGER,
                ProductId INTEGER,
                quantity INTEGER,
                FOREIGN KEY (BasketId) REFERENCES Baskets(id),
                FOREIGN KEY (ProductId) REFERENCES Products(id)
            );
            CREATE TABLE Wallets (id INTEGER PRIMARY KEY, UserId INTEGER, balance REAL, FOREIGN KEY (UserId) REFERENCES Users(id));
            """
        )
        conn.commit()
    finally:
        conn.close()

    cfg = ProjectConfig(
        id="shop-fk",
        code="SHOP",
        name="Shop FK",
        repos=[],
        environment=EnvironmentConfig(base_urls={"api": "http://127.0.0.1:3000"}),
        databases={"main": DatabaseConfig(dsn_env="AQA_DB_SHOP_MAIN")},
        accounts=[Account(alias="alice", role="customer", attributes={"user_id": 1})],
    )
    db_res = collect_project_db_schemas(
        cfg=cfg,
        dsn_overrides={"AQA_DB_SHOP_MAIN": f"sqlite:///{biz_db}"},
        out_dir=tmp_path / "db_out",
        project_id="shop-fk",
        force_refresh=True,
    )
    assert len(db_res) == 1
    assert db_res[0]["foreign_keys_count"] == 4
    fk_pairs = {(e["table"], e["column"], e["ref_table"]) for e in db_res[0]["foreign_keys"]}
    assert ("Baskets", "UserId", "Users") in fk_pairs
    assert ("BasketItems", "BasketId", "Baskets") in fk_pairs
    assert ("Wallets", "UserId", "Users") in fk_pairs

    # 3. ProjectContextHub.materialize_task_context + inspect_project_context_status (reference_scripts 上限 40)
    repo = tmp_path / "shop-repo"
    repo.mkdir()
    (repo / "server.ts").write_text(
        """
import express from 'express'
const app = express()
app.get('/rest/basket/:id', getBasket)
app.post('/rest/basket/:id/checkout', checkout)
app.put('/rest/wallet/balance', updateWallet)
app.get('/rest/deluxe-membership', getDeluxe)
app.post('/rest/deluxe-membership', upgradeDeluxe)
""",
        encoding="utf-8",
    )

    reset_engine()
    init_db()
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="shop-hub", code="SHUB", name="Shop Hub", allowed_hosts=["127.0.0.1"]))
            db.flush()
            ver = VersionRow(project_id="shop-hub", name="v1.0", status="active")
            db.add(ver)
            db.flush()
            db.add(ProjectRepoRow(project_id="shop-hub", name="shop", repo_type="backend", local_path=str(repo)))
            db.add(
                ProjectDatabaseRow(
                    project_id="shop-hub",
                    name="main",
                    db_type="sqlite",
                    dsn_env="AQA_DB_SHUB_MAIN",
                    dsn_encrypted=encrypt_value(f"sqlite:///{biz_db}"),
                )
            )
            # 插入 20 条已通过参考脚本，验证不再被旧 15 上限截断
            for i in range(20):
                tc = CaseRow(
                    code=f"TP-SHUB-{i + 1:04d}",
                    project_id="shop-hub",
                    version_id=ver.id,
                    title=f"Case {i}",
                    module="basket",
                    dimension="functional",
                    priority="P1",
                    actor="alice",
                    steps=["step"],
                    expectations=[],
                    status="approved",
                )
                db.add(tc)
                db.flush()
                db.add(
                    ScriptRow(
                        test_case_id=tc.id,
                        version=1,
                        kind="executable",
                        filename=f"test_shub_{i}.py",
                        source_code="def test_ok():\n    assert True\n",
                        verification_status="passed",
                    )
                )

        workdir = tmp_path / "hub_work"
        workdir.mkdir()
        manifest = ProjectContextHub.materialize_task_context(project_id="shop-hub", workdir=workdir)
        assert manifest["counts"]["reference_scripts"] == 20
        assert manifest["counts"]["stateful_flows"] >= 2

        ledger_json = json.loads((workdir / ".aqa-context" / "code_map" / "coverage_ledger.json").read_text(encoding="utf-8"))
        flow_map = {f["flow_id"]: f for f in ledger_json["stateful_flows"]}
        assert "checkout_payment_reconciliation" in flow_map
        assert "membership_privilege_integrity" in flow_map
        assert "Baskets.UserId -> Users.id" in flow_map["checkout_payment_reconciliation"]["fk_edges"]

        ledger_md = (workdir / ".aqa-context" / "code_map" / "coverage_ledger.md").read_text(encoding="utf-8")
        assert "## 跨接口长链路交易与账实对账蓝图 (Stateful Flows & Invariants)" in ledger_md

        with session_scope() as db:
            status = ProjectContextHub.inspect_project_context_status(db, "shop-hub")
            assert status["assets"]["reference_scripts"] == 20
    finally:
        reset_engine()

"""Unit tests for jsonl dedup collision fixes, live entity sub-tab sharding, sentinel fallback, and deep_mode + multi-tab tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select

from aqa import workflows
from aqa.agent import runner as runner_mod
from aqa.agent.runner import AgentResult, AgentTask
from aqa.api.routers.projects import AutopilotTriggerReq
from aqa.config import (
    Account,
    AuthConfig,
    EnvironmentConfig,
    ProjectConfig,
    RuntimeSettings,
    load_models,
)
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    DefectRow,
    ExplorationSessionRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectRow,
    VersionRow,
)
from aqa.sandbox_driver import reset_sandbox_driver
from aqa.secrets import encrypt_value, generate_master_key
from aqa.store import Store
from aqa.workflows import autopilot as wf_autopilot
from aqa.workflows import defects as wf_defects


def _init_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    models_data: dict[str, Any] = {
        "proxy": {"host": "127.0.0.1", "port": 8790, "allow_unauthenticated": True},
        "providers": {"local-openai": {"type": "openai"}},
        "models": {
            "test-llm": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                "upstream_model": "Test-LLM",
                "enable_thinking": False,
                "supports_vision": False,
            }
        },
        "routes": {"default": "test-llm"},
    }
    (cfg_dir / "models.yaml").write_text(
        yaml.safe_dump(models_data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'test_sharding.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "k" * 40)
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    load_models.cache_clear()
    reset_sandbox_driver()
    reset_engine()
    init_db()


def _teardown_isolated_env() -> None:
    reset_sandbox_driver()
    reset_engine()
    load_models.cache_clear()


def _sample_project_cfg(base_url: str = "http://127.0.0.1:18100") -> ProjectConfig:
    return ProjectConfig(
        id="acme-commerce",
        code="ACME",
        name="Acme Commerce & Collaboration",
        repos=[],
        environment=EnvironmentConfig(base_urls={"web": base_url}, allowed_hosts=["127.0.0.1"]),
        auth=AuthConfig(strategy="ai_auto", options={}),
        accounts=[
            Account(alias="buyer_std", role="USER", description="Standard buyer"),
            Account(alias="platform_admin", role="ADMIN", description="Platform administrator"),
        ],
    )


# ---------------------------------------------------------------- 1. P0-1a & P0-1b: JSONL Collision, Single-Segment Routes & Symptom Veto


def test_jsonl_evidence_never_matches_js_and_single_segment_routes_preserved() -> None:
    evidence_samples = [
        "exploration:9f2c8b11-session/http.jsonl",
        "exploration:9f2c8b11-session/step-003.png",
        "sessions/sess_42/console.jsonl",
        "runs/run_99/steps.jsonl",
        "artifacts/exp_77/screenshot.png",
        "/var/storage/proj/v1/explorations/9f2c8b11-session/http.jsonl",
    ]
    for sample in evidence_samples:
        assert wf_defects._RE_DEFECT_SOURCE_FILE.search(sample) is None
        assert wf_defects._normalize_source_file_anchor(sample) is None

    # Legitimate source files still match cleanly
    anchors_src, _ = wf_defects._extract_defect_root_signature(
        title="Order controller fails to validate negative quantity",
        defect_type="functional",
        steps=["POST /api/v1/orders"],
        actual="Bug at src/controllers/order_handler.ts:48:12 and pkg/billing/invoice.js#L19",
        root_cause="Missing validation in src/controllers/order_handler.ts.",
        evidence=evidence_samples,
    )
    assert "src/controllers/order_handler.ts" in anchors_src
    assert "pkg/billing/invoice.js" in anchors_src
    assert not any("http.js" in a or "console.js" in a or "steps.js" in a for a in anchors_src)

    # Single-segment frontend routes and hash routes are preserved as distinct normalized route anchors
    route_expectations = {
        "/#/checkout": "/checkout",
        "/#/contact": "/contact",
        "/#/rentals": "/rentals",
        "/#/login": "/login",
        "/notifications": "/notifications",
        "/issues": "/issues",
        "/pulls": "/pulls",
        "http://127.0.0.1:18100/#/checkout?step=2": "/checkout",
        "http://127.0.0.1:18100/notifications?page=1": "/notifications",
    }
    for raw_route, expected_anchor in route_expectations.items():
        assert wf_defects._normalize_api_or_route_anchor(raw_route) == expected_anchor


def test_same_session_http_jsonl_never_merges_distinct_routes_or_distinct_symptom_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_isolated_env(tmp_path, monkeypatch)
    try:
        with session_scope() as db:
            db.add(ProjectRow(id="dedup-app", code="DDP", name="Dedup Precision App", auto_confirm_repro_defect=True))
            db.flush()
            db.add(VersionRow(id="ver-1", project_id="dedup-app", name="v1.0.0", status="active"))
            db.flush()

            shared_ev = [
                "exploration:shared-sess-01/step-002.png",
                "exploration:shared-sess-01/http.jsonl",
                "sessions/shared-sess-01/console.jsonl",
                "runs/shared-sess-01/steps.jsonl",
                "artifacts/shared-sess-01/screenshot.png",
            ]

            findings = [
                # 1) Functional placeholder bug on /#/checkout
                (
                    "[Route /checkout] Billing postcode field renders literal 'Missing value'",
                    "功能缺陷",
                    ["Open http://127.0.0.1:18100/#/checkout and advance to billing step"],
                    "Billing postcode input displays 'Missing value'",
                ),
                # 2) Unrelated functional bug on /#/contact (different single-segment hash route, same http.jsonl)
                (
                    "[Route /contact] Support form dropdown blocks valid ticket submission",
                    "功能缺陷",
                    ["Open http://127.0.0.1:18100/#/contact and click Send"],
                    "Subject select option has empty value causing validation block",
                ),
                # 3) Unrelated finding on /#/product/1 (multi-segment route vs single-segment /#/checkout)
                (
                    "[Route /product/1] Quantity plus stepper fails to increment counter",
                    "功能缺陷",
                    ["Open http://127.0.0.1:18100/#/product/1 and click +"],
                    "Input value stays at 1",
                ),
                # 4) Broken image on /#/checkout (same page as #1, different symptom class -> veto!)
                (
                    "[Route /checkout] Payment provider logo is a broken image (naturalWidth=0)",
                    "UI/视觉缺陷",
                    ["Open http://127.0.0.1:18100/#/checkout"],
                    "img.payment-badge has naturalWidth === 0",
                ),
                # 5) Spelling typo on /#/checkout (same page as #1 & #4, typo_or_copy -> veto!)
                (
                    "[Route /checkout] Confirmation heading contains spelling typo in button copy",
                    "文案拼写错误",
                    ["Open http://127.0.0.1:18100/#/checkout"],
                    "Button text contains misspelled label",
                ),
                # 6) Low contrast on /#/checkout (same page, a11y contrast -> veto!)
                (
                    "[Route /checkout] Step-2 wizard tab text has WCAG contrast 3.94:1 (< 4.5:1)",
                    "无障碍缺陷",
                    ["Open http://127.0.0.1:18100/#/checkout"],
                    "Contrast ratio is 3.94:1",
                ),
                # 7) Missing form label on /#/checkout (same page, a11y missing_label != contrast -> veto!)
                (
                    "[Route /checkout] Account number input is missing associated <label> and aria-label",
                    "无障碍缺陷",
                    ["Open http://127.0.0.1:18100/#/checkout"],
                    "input#account-num has no label",
                ),
                # 8) Responsive layout collision on /#/checkout (same page, responsive_layout -> veto!)
                (
                    "[Route /checkout] Mobile 390x844 viewport buttons overlap (65% area collision)",
                    "响应式布局缺陷",
                    ["Open http://127.0.0.1:18100/#/checkout at 390x844"],
                    "Back and Proceed buttons collide",
                ),
            ]

            created_ids: list[str] = []
            for idx, (title, dtype, steps, actual) in enumerate(findings, 1):
                ev_with_url = [*shared_ev, steps[0].split()[1]]
                anchors, bucket = wf_defects._extract_defect_root_signature(
                    title, dtype, steps, actual, "", ev_with_url
                )
                assert not any("http.js" in a for a in anchors), f"http.jsonl leaked .js anchor: {anchors}"
                dup = wf_defects._find_cross_stage_duplicate_defect(
                    db,
                    "dedup-app",
                    "ver-1",
                    anchors,
                    bucket,
                    title.lower(),
                    incoming_source_kind="exploration",
                    incoming_defect_type=dtype,
                    incoming_actual=actual,
                )
                assert dup is None, f"Finding #{idx} ({title}) falsely merged into {dup.title}"
                row = DefectRow(
                    code=f"DEF-{idx:04d}",
                    project_id="dedup-app",
                    version_id="ver-1",
                    title=title,
                    severity="major",
                    defect_type=dtype,
                    status="open",
                    steps=steps,
                    expected="Clean behavior",
                    actual=actual,
                    evidence=shared_ev,
                    repro_count=1,
                    repro_total=1,
                    source_kind="exploration",
                )
                db.add(row)
                db.flush()
                created_ids.append(row.id)

            assert len(set(created_ids)) == len(findings)
    finally:
        _teardown_isolated_env()


# ---------------------------------------------------------------- 2. P0-2: Functional Area Discovery, Entity Sub-Tab Splitting & Anti-Pollution


def test_discover_functional_areas_keeps_root_splits_entity_tabs_and_bans_api_or_prose_pollution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import aqa.exploration as exp_mod

    live_crawled = [
        {"path": "/", "label": "Home", "is_hash": False, "parent_entity": ""},
        {"path": "/notifications", "label": "Notifications", "is_hash": False, "parent_entity": ""},
        {"path": "/alpha-org/core-service", "label": "Repository Code", "is_hash": False, "parent_entity": ""},
        {"path": "/alpha-org/core-service/issues", "label": "Issues", "is_hash": False, "parent_entity": "/alpha-org/core-service"},
        {"path": "/alpha-org/core-service/pulls", "label": "Pull Requests", "is_hash": False, "parent_entity": "/alpha-org/core-service"},
        {"path": "/alpha-org/core-service/wiki", "label": "Wiki", "is_hash": False, "parent_entity": "/alpha-org/core-service"},
        {"path": "/alpha-org/core-service/releases", "label": "Releases", "is_hash": False, "parent_entity": "/alpha-org/core-service"},
        {"path": "/alpha-org/core-service/settings", "label": "Repo Settings", "is_hash": False, "parent_entity": "/alpha-org/core-service"},
        {"path": "/catalog/01H9SEEDEDULID000000000001", "label": "Seeded Item", "is_hash": False, "parent_entity": ""},
    ]

    crawl_calls: list[tuple[str, str | None]] = []

    def _fake_discover_live_ui_routes(
        project: ProjectConfig,
        surface_code: str,
        actor: str | None = None,
        max_entity_seeds: int = 3,
        timeout_ms: int = 8000,
    ) -> list[dict[str, Any]]:
        crawl_calls.append((surface_code, actor))
        return list(live_crawled)

    monkeypatch.setattr(exp_mod, "discover_live_ui_routes", _fake_discover_live_ui_routes, raising=False)

    code_map = {
        "frontend_routes": [
            {"path": "/"},
            {"path": "/checkout", "component": "views/CheckoutWizard.vue"},
            {"path": "/catalog/:id", "component": "views/CatalogDetail.vue"},
            {"path": "/orders/:orderId", "component": "views/OrderDetail.vue"},
            # Unresolved non-ID template with no matching 3-seg live entity should be dropped cleanly
            {"path": "/:tenantSlug/:teamSlug/billing/invoices", "component": "views/TeamInvoices.vue"},
        ],
        # Backend APIs must NEVER leak into Web UI start_paths
        "backend_apis": [
            {"method": "GET", "path": "/orgs"},
            {"method": "GET", "path": "/user/repos"},
            {"method": "GET", "path": "/brands"},
            {"method": "DELETE", "path": "/admin/internal-cache"},
        ],
    }

    knowledge_docs = [
        {
            "title": "Portal Navigation & API Notes",
            "category": "domain",
            "content_md": (
                "## Checkout Funnel\n"
                "entryPoints: `/cart`\n"
                "- `GET /brands` returns JSON list\n"
                "Status codes include Locked(423)/Tag and Count(4)/Empty in prose.\n"
            ),
        }
    ]

    # BusinessRuleRow contains prose slash tokens ((423)/Tag, (4)/Empty) and backend trace.api_endpoints
    rules = [
        {
            "code": "BR-0101",
            "title": "Locked resource returns (423)/Tag and (4)/Empty state",
            "module": "checkout",
            "surface_code": "web",
            "content": "When HTTP status is (423)/Tag or (4)/Empty, /orgs and /user/repos and /brands return JSON.",
            "trace": {"api_endpoints": ["GET /admin", "GET /orgs", "GET /user/repos", "GET /brands"]},
        }
    ]

    areas = wf_autopilot._discover_functional_areas(
        code_map=code_map,
        knowledge_docs=knowledge_docs,
        rules=rules,
        uses_hash=False,
        live_routes=live_crawled,
    )
    by_key = {a["area_key"]: a for a in areas}

    # 1) Root `/` is preserved as a first-class functional area
    assert "root" in by_key
    assert by_key["root"]["entry_route"] == "/"

    # 2) /{owner}/{repo}/{issues,pulls,wiki,releases,settings} split by 3rd-segment subsystem tab!
    for subtab in ("issues", "pulls", "wiki", "releases", "settings"):
        expected_akey = f"alpha-org/core-service/{subtab}"
        assert expected_akey in by_key, f"Missing 3rd-segment entity tab area: {expected_akey}"
        assert by_key[expected_akey]["entry_route"] == f"/alpha-org/core-service/{subtab}"
    assert by_key["alpha-org/core-service/settings"]["requires_privileged"] is True

    # 3) Seeded ID substitution from live crawl & fallback '1' for :orderId, while dropping unresolved :tenantSlug
    assert by_key["catalog"]["entry_route"] == "/catalog/01H9SEEDEDULID000000000001"
    assert by_key["orders"]["entry_route"] == "/orders/1"

    # 4) Zero pollution from (423)/Tag, (4)/Empty, or backend trace.api_endpoints (/orgs, /user/repos, /brands, /admin)
    all_routes = {a["entry_route"] for a in areas}
    for a in areas:
        all_routes.update(a["sibling_routes"])
    for polluted in ("/Tag", "/tag", "/Empty", "/empty", "/orgs", "/user/repos", "/brands", "/admin", "/admin/internal-cache"):
        assert polluted not in all_routes
    assert all(":" not in r and "{" not in r for r in all_routes)

    # 5) _plan_exploration_missions invokes discover_live_ui_routes, deduplicates start_paths, and adds dual-funnel + API bridge notes
    cfg = _sample_project_cfg()
    accounts = [
        {"alias": "buyer_std", "role": "USER"},
        {"alias": "platform_admin", "role": "ADMIN"},
    ]
    missions = wf_autopilot._plan_exploration_missions(
        "acme-commerce",
        cfg,
        accounts,
        ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"],
        {"exploration_max_sessions": 12, "enable_area_exploration": True},
        code_map,
        knowledge_docs,
        rules,
        surface_code="web",
    )
    assert len(crawl_calls) == 1
    assert crawl_calls[0] == ("web", "buyer_std")

    mission_paths = [m["start_path"] for m in missions]
    assert "/" in mission_paths
    assert len(mission_paths) == len(set(mission_paths)), f"Duplicate start_paths found: {mission_paths}"

    checkout_missions = [m for m in missions if m["start_path"] in ("/checkout", "/cart")]
    assert checkout_missions
    for cm in checkout_missions:
        assert "logged-out guest cart -> checkout step-2 login form" in cm["charter"]
        assert "probe_api" in cm["charter"]
        assert "API Bridge" in cm["charter"]


def test_lazy_feature_module_prefixes_and_dash_namespace_routes() -> None:
    # 1) Lazy-loaded feature-module child routes inherit parent directory mount prefix (/account/*, /admin/*)
    spa_cm = {
        "frontend_routes": [
            {"file": "src/app/app-routing.module.ts", "path": "/", "component": "HomeViewComponent"},
            {"file": "src/app/app-routing.module.ts", "path": "/checkout", "component": "CheckoutViewComponent"},
            {"file": "src/app/app-routing.module.ts", "path": "/account", "component": ""},
            {"file": "src/app/app-routing.module.ts", "path": "/admin", "component": ""},
            {"file": "src/app/account/account.module.ts", "path": "/", "component": "AccountOverviewComponent"},
            {"file": "src/app/account/account.module.ts", "path": "/invoices", "component": "InvoicesViewComponent"},
            {"file": "src/app/account/account.module.ts", "path": "/favorites", "component": "FavoritesViewComponent"},
            {"file": "src/app/account/account.module.ts", "path": "/profile", "component": "ProfileViewComponent"},
            {"file": "src/app/admin/admin.module.ts", "path": "/orders", "component": "AdminOrdersComponent"},
            {"file": "src/app/admin/admin.module.ts", "path": "/users", "component": "AdminUsersComponent"},
            {"file": "src/app/admin/admin.module.ts", "path": "/reports/sales", "component": "SalesReportComponent"},
            {"file": "src/app/admin/admin.module.ts", "path": "/reports/weekly", "component": "WeeklyReportComponent"},
            {"file": "src/app/admin/admin.module.ts", "path": "/reports/monthly", "component": "MonthlyReportComponent"},
        ]
    }
    spa_live = [
        {"path": "/#/", "label": "Home", "is_hash": True, "parent_entity": ""},
        {"path": "/#/category/undefined", "label": "UNDEFINED", "is_hash": True, "parent_entity": ""},
        {"path": "/#/category/power-equipment", "label": "Power Equipment", "is_hash": True, "parent_entity": ""},
    ]
    spa_areas = wf_autopilot._discover_functional_areas(
        code_map=spa_cm,
        knowledge_docs=[],
        rules=[],
        uses_hash=True,
        live_routes=spa_live,
    )
    spa_by_key = {a["area_key"]: a for a in spa_areas}
    assert spa_by_key["account"]["entry_route"] == "/#/account"
    assert spa_by_key["account/invoices"]["entry_route"] == "/#/account/invoices"
    assert spa_by_key["admin/orders"]["entry_route"] == "/#/admin/orders"
    assert spa_by_key["admin/reports"]["entry_route"] == "/#/admin/reports/sales"
    assert "orders" not in spa_by_key
    assert "invoices" not in spa_by_key
    assert spa_by_key["category"]["entry_route"] == "/#/category/power-equipment"

    # 2) Reserved `/-/` namespace routes (`/-/admin`, `/-/admin/users`) and non-trivial compare ranges
    dash_docs = [
        {
            "title": "Instance Routes",
            "category": "domain",
            "content_md": (
                "- 入口 `/-/admin`\n"
                "- 入口 `/-/admin/users`\n"
                "- 入口 `/-/admin/repos`\n"
                "- 入口 `/-/admin/config`\n"
                "- 入口 `/team-alpha/platform-core/issues`\n"
                "- 入口 `/team-alpha/platform-core/pulls`\n"
                "- 入口 `/team-alpha/platform-core/wiki`\n"
                "- 入口 `/team-alpha/platform-core/compare/main...main`\n"
                "- 入口 `/team-alpha/platform-core/compare/main..feature/auth`\n"
            ),
        }
    ]
    dash_areas = wf_autopilot._discover_functional_areas(
        code_map={"frontend_routes": []},
        knowledge_docs=dash_docs,
        rules=[],
        uses_hash=False,
        live_routes=[{"path": "/", "label": "Dashboard", "is_hash": False, "parent_entity": ""}],
    )
    dash_by_key = {a["area_key"]: a for a in dash_areas}
    assert "admin" in dash_by_key
    assert dash_by_key["admin"]["entry_route"] == "/-/admin"
    assert dash_by_key["admin"]["requires_privileged"] is True
    assert "-/admin" not in dash_by_key
    assert dash_by_key["team-alpha/platform-core/compare"]["entry_route"] == "/team-alpha/platform-core/compare/main..feature/auth"



# ---------------------------------------------------------------- 3. P1-1 & P0-3: Multi-Tab Tools, deep_mode, include_a11y_audit & Sentinel Auto-Fallback


async def test_deep_mode_a11y_propagation_multitab_tools_and_sentinel_autofallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_isolated_env(tmp_path, monkeypatch)
    try:
        # 1) AutopilotTriggerReq backward-compatible defaults & new fields
        default_req = AutopilotTriggerReq()
        assert default_req.deep_mode is False
        assert default_req.include_a11y_audit is False
        deep_req = AutopilotTriggerReq(deep_mode=True, include_a11y_audit=True)
        assert deep_req.deep_mode is True
        assert deep_req.include_a11y_audit is True

        import aqa.exploration as exp_mod

        session_inits: list[dict[str, Any]] = []
        multitab_calls: list[tuple[str, dict[str, Any]]] = []

        class _DummyStep:
            def __init__(self, step: int, url: str, screenshot: str = "step-001.png") -> None:
                self.step = step
                self.url = url
                self.screenshot = screenshot
                self.console_errors: list[str] = []
                self.failed_requests: list[dict[str, Any]] = []
                self.business_errors: list[dict[str, Any]] = []
                self.ui_anomalies: list[dict[str, Any]] = []

            def to_dict(self) -> dict[str, Any]:
                return {"step": self.step, "url": self.url, "screenshot": self.screenshot}

        class _DummyObserver:
            def __init__(self) -> None:
                self.dom_anomalies: list[dict[str, Any]] = []
                self.anomaly_history: list[dict[str, Any]] = [
                    {
                        "kind": "broken_image",
                        "category": "broken_asset",
                        "tier": "functional",
                        "route": "/#/catalog",
                        "selector": "img.card-thumb",
                        "src": "/img/missing-item.png",
                        "signature": "broken_image:/img/missing-item.png",
                        "detail": "Broken image on img.card-thumb",
                    },
                    {
                        "kind": "empty_interactive_control",
                        "category": "empty_control",
                        "tier": "functional",
                        "route": "/#/checkout",
                        "selector": "button#next-step",
                        "signature": "empty_ctrl:button#next-step",
                        "detail": "Empty interactive <button> (button#next-step)",
                    },
                    {
                        "kind": "dirty_placeholder",
                        "category": "runtime_placeholder",
                        "tier": "functional",
                        "route": "/#/profile",
                        "selector": "input#postal",
                        "snippet": "Missing value",
                        "signature": "dirty_input:input#postal:Missing value",
                        "detail": "Form field input#postal contains leaked placeholder 'Missing value'",
                    },
                    {
                        "kind": "responsive_element_overlap",
                        "category": "responsive",
                        "tier": "functional",
                        "route": "/#/rentals",
                        "element_a": "button.apply",
                        "element_b": "button.reset",
                        "overlap_pct": 64,
                        "signature": "responsive_overlap:button.apply::button.reset",
                        "detail": "At 390px mobile viewport, button.apply overlaps button.reset (64% area collision)",
                    },
                    {
                        # Mild <50% overlap must NEVER auto-persist
                        "kind": "responsive_element_overlap",
                        "category": "responsive",
                        "tier": "functional",
                        "route": "/#/rentals",
                        "element_a": "span.tag1",
                        "element_b": "span.tag2",
                        "overlap_pct": 28,
                        "signature": "responsive_overlap:span.tag1::span.tag2",
                        "detail": "Minor 28% overlap",
                    },
                    {
                        # A11y anomaly: suppressed when include_a11y=False, persisted when include_a11y=True
                        "kind": "a11y_low_contrast",
                        "category": "a11y",
                        "tier": "a11y",
                        "route": "/#/checkout",
                        "selector": "li.step-indicator",
                        "contrast_ratio": 3.82,
                        "signature": "a11y_low_contrast:li.step-indicator",
                        "detail": "WCAG contrast ratio 3.82:1 (< 4.5:1) on li.step-indicator",
                    },
                ]

        class _FakeMultiTabSession:
            def __init__(
                self,
                project: ProjectConfig,
                surface_code: str,
                screenshot_dir: Path,
                *,
                max_steps: int = 50,
                allow_destructive: bool = False,
                persona: str | None = None,
                include_a11y: bool = False,
            ) -> None:
                session_inits.append(
                    {
                        "surface_code": surface_code,
                        "max_steps": max_steps,
                        "persona": persona,
                        "include_a11y": include_a11y,
                    }
                )
                self.surface_code = surface_code
                self._current_actor = "member_a"
                self._passive_observer = _DummyObserver()
                self.steps = [_DummyStep(1, "http://127.0.0.1:18200/#/catalog")]
                self.visited_urls = ["http://127.0.0.1:18200/#/catalog"]
                screenshot_dir.mkdir(parents=True, exist_ok=True)
                (screenshot_dir / "http.jsonl").write_text('{"status": 200}\n', encoding="utf-8")

            def start(self, actor: str | None = None, start_path: str = "/") -> dict[str, Any]:
                return {"step": 1, "url": f"http://127.0.0.1:18200{start_path}", "interactive_elements": ["[0] button"]}

            def open_second_tab(self, path: str = "", actor: str = "") -> dict[str, Any]:
                multitab_calls.append(("open_second_tab", {"path": path, "actor": actor}))
                return {"step": 2, "url": f"http://127.0.0.1:18200{path}", "active_tab": 1, "total_tabs": 2, "tab_actor": actor or "member_a"}

            def switch_tab(self, tab_index: int = 0) -> dict[str, Any]:
                multitab_calls.append(("switch_tab", {"tab_index": tab_index}))
                return {"step": 3, "url": "http://127.0.0.1:18200/#/catalog", "active_tab": tab_index, "total_tabs": 2}

            def close_tab(self, tab_index: int = -1) -> dict[str, Any]:
                multitab_calls.append(("close_tab", {"tab_index": tab_index}))
                return {"step": 4, "url": "http://127.0.0.1:18200/#/catalog", "active_tab": 0, "total_tabs": 1}

            def close(self) -> None:
                return None

        monkeypatch.setattr(exp_mod, "BrowserExplorerSession", _FakeMultiTabSession)

        with session_scope() as db:
            db.add(
                ProjectRow(
                    id="deepproj",
                    code="DEEP",
                    name="Deep Mode Verification App",
                    description="Verify deep_mode, multi-tab MCP tools, and Tier-1 sentinel auto-fallback",
                    allowed_hosts=["127.0.0.1"],
                    auto_confirm_repro_defect=True,
                    default_auth={
                        "strategy": "static_token",
                        "options": {"header_name": "Authorization", "scheme": "Bearer "},
                    },
                )
            )
            db.flush()
            ver = VersionRow(project_id="deepproj", name="v1.0.0", status="active")
            db.add(ver)
            db.flush()
            vid = ver.id
            db.add(AppSurfaceRow(project_id="deepproj", code="web", name="Web", kind="web", base_url="http://127.0.0.1:18200"))
            db.add_all(
                [
                    ProjectAccountRow(
                        project_id="deepproj",
                        alias="member_a",
                        role="USER",
                        credentials_encrypted={"token": encrypt_value("tok-a")},
                    ),
                    ProjectAccountRow(
                        project_id="deepproj",
                        alias="admin_b",
                        role="ADMIN",
                        credentials_encrypted={"token": encrypt_value("tok-b")},
                    ),
                    # 13 distinct routes so deep_mode=True spawns 12 concurrent sessions (>=12 default!)
                    KnowledgeDocRow(
                        project_id="deepproj",
                        title="UI Routes Map",
                        category="domain",
                        content_md="\n".join(
                            f"## Module {idx}\n入口路径: `/#/section-{idx:02d}`\n" for idx in range(1, 14)
                        ),
                    ),
                ]
            )
            # Standalone session 1: include_a11y_audit=False -> only 4 Tier-1 functional hard bugs auto-persisted
            es_no_a11y = ExplorationSessionRow(
                project_id="deepproj",
                version_id=vid,
                title="Business-first exploration",
                charter="Verify multi-tab tools and Tier-1 sentinel fallback without A11y noise",
                persona="boundary_breaker",
                surface_code="web",
                actor="member_a",
                start_path="/#/catalog",
                max_steps=20,
                status="running",
            )
            t_no_a11y = AgentTaskRow(
                project_id="deepproj",
                version_id=vid,
                workflow="exploration",
                status="running",
                payload={"include_a11y_audit": False},
            )
            db.add_all([es_no_a11y, t_no_a11y])
            db.flush()
            es1_id, t1_id = es_no_a11y.id, t_no_a11y.id

        registered_tools: list[str] = []

        async def _fake_agent_run(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
            work = Store(task.project.id).session_dir(task.task_id) / "work"
            work.mkdir(parents=True, exist_ok=True)
            manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
            tools = {t.name: t.handler for t in task.mcp_tools}
            if task.workflow == "case_design":
                await tools["save_test_cases"](
                    {
                        "test_cases": [
                            {
                                "title": "Catalog list renders seeded records",
                                "module": "catalog",
                                "dimension": "functional",
                                "priority": "P0",
                                "kinds": ["ui", "api"],
                                "surfaces": ["web"],
                                "actor": "member_a",
                                "steps": ["Open /#/section-01"],
                                "expectations": [{"id": "E1", "check": "ui", "text": "Items visible", "key_values": ["item"]}],
                            }
                        ]
                    }
                )
                return AgentResult(task_id=task.task_id, status="completed", model="test-llm", context_manifest=manifest)
            if task.workflow == "case_review":
                import json as _json

                rev_in = _json.loads((work / ".aqa-context" / "review_input.json").read_text(encoding="utf-8"))
                await tools["submit_review"](
                    {
                        "summary": "all pass",
                        "items": [
                            {"test_case_id": c["id"], "verdict": "pass", "issues": []}
                            for c in (rev_in.get("cases") or [])
                        ],
                    }
                )
                return AgentResult(task_id=task.task_id, status="completed", model="test-llm", context_manifest=manifest)
            if task.workflow == "exploration":
                registered_tools[:] = sorted(tools)
                if not multitab_calls:
                    r_open = await tools["browser_open_second_tab"]({"path": "/#/settings", "actor": "admin_b"})
                    assert not r_open.get("is_error"), r_open
                    r_sw = await tools["browser_switch_tab"]({"tab_index": 0})
                    assert not r_sw.get("is_error"), r_sw
                    r_cl = await tools["browser_close_tab"]({"tab_index": 1})
                    assert not r_cl.get("is_error"), r_cl
                # Simulate running out of steps before calling report_finding so Tier-1 auto-fallback runs
                return AgentResult(task_id=task.task_id, status="max_turns", model="test-llm", context_manifest=manifest)
            return AgentResult(task_id=task.task_id, status="completed", model="test-llm", context_manifest=manifest)

        monkeypatch.setattr(runner_mod, "run_agent", _fake_agent_run)

        # Run standalone session with include_a11y_audit=False
        await workflows.run_exploration(t1_id, es1_id, None, include_a11y_audit=False)

        assert {"browser_open_second_tab", "browser_switch_tab", "browser_close_tab"}.issubset(set(registered_tools))
        assert multitab_calls == [
            ("open_second_tab", {"path": "/#/settings", "actor": "admin_b"}),
            ("switch_tab", {"tab_index": 0}),
            ("close_tab", {"tab_index": 1}),
        ]
        assert session_inits[-1]["include_a11y"] is False

        with session_scope() as db:
            persisted_1 = db.scalars(select(DefectRow).where(DefectRow.project_id == "deepproj")).all()
            # Exactly 4 Tier-1 functional bugs persisted (broken_image, empty_interactive_control, dirty_placeholder, 64% overlap);
            # 28% overlap and a11y_low_contrast were excluded!
            assert len(persisted_1) == 4
            assert not any("contrast" in (d.title or "").lower() for d in persisted_1)

            master = AgentTaskRow(
                project_id="deepproj",
                version_id=vid,
                workflow="full_auto",
                status="running",
                created_by="admin",
            )
            db.add(master)
            db.flush()
            master_id = master.id

        # Now run run_project_autopilot with deep_mode=True and include_a11y_audit=True
        session_inits.clear()
        await workflows.run_project_autopilot(
            master_id,
            "deepproj",
            vid,
            {
                "run_rule_extraction": False,
                "run_case_review": True,
                "run_script_and_execute": False,
                "run_exploration": True,
                "deep_mode": True,
                "include_a11y_audit": True,
                # Even when UI form sends default 10 / 45, deep_mode upgrades to >=12 sessions and >=70 steps!
                "exploration_max_sessions": 10,
                "exploration_max_steps": 45,
                "generate_report": False,
            },
            None,
        )

        # Verify deep_mode upgraded sessions to 12, max_steps to 70, and propagated include_a11y=True
        assert len(session_inits) == 12
        assert all(s["max_steps"] == 70 for s in session_inits)
        assert all(s["include_a11y"] is True for s in session_inits)

        with session_scope() as db:
            all_defects = db.scalars(select(DefectRow).where(DefectRow.project_id == "deepproj")).all()
            # Previously 4 functional defects; now with include_a11y_audit=True, the 1 a11y_low_contrast defect is persisted
            # and none of the 4 already-persisted functional defects were duplicated across the 12 sessions!
            assert len(all_defects) == 5
            assert sum(1 for d in all_defects if "contrast" in (d.title or "").lower()) == 1
    finally:
        _teardown_isolated_env()

"""Unit & real-Playwright tests for Zero-Token DOM/A11y/Responsive Sentinels, Public-Read BOLA suppression, and Deep Interactive AI Coaching."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from aqa.config import Account, AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig
from aqa.exploration import (
    PERSONA_PROMPTS,
    BrowserExplorerSession,
    browser_check_responsive_layout,
    get_persona_prompt,
)
from aqa.runtime.ui_perception import (
    PassivePageObserver,
    check_responsive_layout,
    collect_dom_anomalies,
    format_sentinel_block,
    normalize_ui_route,
)
from aqa.secrets import encrypt_value, generate_master_key
from aqa.security.diff_replay import run_cross_actor_replay


def _start_local_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def _make_test_project(
    tmp_path: Path,
    base_url: str,
    *,
    accounts: list[Account] | None = None,
    default_headers: dict[str, str] | None = None,
) -> ProjectConfig:
    return ProjectConfig(
        id="qa-sentinel-proj",
        code="QAS",
        name="QA Sentinel Test Project",
        repos=[RepoConfig(name="app", path=tmp_path)],
        environment=EnvironmentConfig(
            base_urls={"web": base_url, "api": base_url},
            default_headers=default_headers or {},
        ),
        accounts=accounts or [],
        auth=AuthConfig(strategy="static_token"),
    )


# ---------------------------------------------------------------- 1. Route Normalization & Observer Deduplication


def test_normalize_ui_route_and_observer_dedup() -> None:
    assert normalize_ui_route("http://127.0.0.1:8080/products/01HV6Y9Z8K3M2N4P5Q6R7S8T9V?sort=asc") == "/products/{id}"
    assert normalize_ui_route("http://127.0.0.1:4200/#/orders/98412/items?tab=all") == "/#/orders/{id}/items"
    assert (
        normalize_ui_route("https://app.local/users/550e8400-e29b-41d4-a716-446655440000/profile")
        == "/users/{id}/profile"
    )

    obs = PassivePageObserver(actor="tester", surface="web")
    batch = [
        {
            "kind": "broken_image",
            "category": "broken_asset",
            "selector": "img.hero",
            "signature": "broken_image:/img/missing.png",
            "detail": 'Broken image (naturalWidth=0) on img.hero: src="/img/missing.png"',
        },
        {
            "kind": "a11y_low_contrast",
            "category": "a11y",
            "selector": "a.muted",
            "signature": "a11y_low_contrast:a.muted:#aaaaaa:#ffffff",
            "detail": 'WCAG contrast ratio 2.32:1 (< 4.5:1) on a.muted "Terms"',
        },
    ]
    first = obs.record_dom_anomalies("http://127.0.0.1:8080/products/101?ref=nav", batch)
    assert len(first) == 2
    assert all(a["route"] == "/products/{id}" for a in first)

    # Same normalized route (/products/202 -> /products/{id}) with identical anomalies must deduplicate to 0
    second = obs.record_dom_anomalies("http://127.0.0.1:8080/products/202?ref=other", batch)
    assert second == []

    # Different route (/checkout) with same broken image surfaces again for that new route
    third = obs.record_dom_anomalies("http://127.0.0.1:8080/checkout", batch[:1])
    assert len(third) == 1
    assert third[0]["route"] == "/checkout"

    drained = obs.drain_events()
    assert len(drained["dom_anomalies"]) == 3
    # Dedup memory survives drain_events()
    assert obs.record_dom_anomalies("http://127.0.0.1:8080/checkout", batch[:1]) == []

    block = format_sentinel_block("http://127.0.0.1:8080/products/101", first)
    assert "[DOM/A11y/Layout Sentinel]" in block
    assert "`/products/{id}`" in block
    assert "broken_image" in block
    assert "a11y_low_contrast" in block


# ---------------------------------------------------------------- 2. Real Playwright DOM / Placeholder / WCAG / Responsive Sentinels


_VALID_1X1_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAAEklEQVR42mNk+M9QzwAEjDAGACcKAgH/7p2LAAAAAElFTkSuQmCC"
)


class _SentinelBuggyWebHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/assets/broken-photo.png"):
            self.send_response(404)
            self.end_headers()
            return

        if self.path.startswith("/items/"):
            html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8"/>
  <title>Catalog Detail</title>
  <style>
    body {{ background: #ffffff; color: #222222; margin: 0; font-family: sans-serif; }}
    .wide-banner {{ width: 640px; height: 32px; background: #eef; }}
    .card-row {{ position: relative; width: 320px; height: 44px; }}
    .action-btn {{ position: absolute; left: 10px; top: 6px; width: 110px; height: 32px; }}
    .overlap-badge {{ display: none; }}
    @media (max-width: 500px) {{
      .overlap-badge {{
        display: inline-block;
        position: absolute;
        left: 20px;
        top: 8px;
        width: 90px;
        height: 28px;
        background: #ff0;
      }}
    }}
    .low-c1 {{ color: #b5b5b5; }}
    .low-c2 {{ color: #bdbdbd; }}
    .low-c3 {{ color: #c4c4c4; }}
    .low-c4 {{ color: #cccccc; }}
    .low-c5 {{ color: #d1d1d1; }}
    .low-c6 {{ color: #d8d8d8; }}
    .good-c {{ color: #0b3d91; }}
  </style>
</head>
<body>
  <h1>Item Overview</h1>
  <div class="wide-banner">Toolbar Banner</div>
  <div class="card-row">
    <button class="action-btn" id="buy-btn">Add Unit</button>
    <span class="overlap-badge">Promo Badge</span>
  </div>

  <!-- 1a: Broken image + valid image + image missing alt -->
  <img id="broken-pic" src="/assets/broken-photo.png" alt="Product Preview" width="60" height="60"/>
  <img id="valid-pic" src="{_VALID_1X1_PNG_DATA_URI}" alt="Valid Icon" width="24" height="24"/>
  <img id="no-alt-pic" src="{_VALID_1X1_PNG_DATA_URI}" width="24" height="24"/>

  <!-- 1a: Empty interactive controls vs properly labeled icon button -->
  <button id="ghost-btn"><span class="ico"></span></button>
  <a id="ghost-link" href="/somewhere" style="display:inline-block;width:28px;height:28px;"><span></span></a>
  <button id="good-icon-btn" aria-label="Open menu"><span></span></button>

  <!-- 1b: Dirty runtime/template placeholders & entity not found cell -->
  <div class="price-tag">Price: NaN</div>
  <span class="subtitle-leak">undefined</span>
  <div class="meta-obj">[object Object]</div>
  <div class="sys-code">Errror 503</div>
  <div class="tpl-miss">Missing value</div>
  <table><tr><td>Region</td><td class="region-val">Country not found</td></tr></table>

  <!-- 1b: <select> with valid placeholder, valid option, empty-value non-prompt option, and Error option -->
  <label for="topic-sel" class="good-c">Support Topic</label>
  <select id="topic-sel">
    <option value="">Select a topic...</option>
    <option value="general">General Question</option>
    <option value="">Billing Dispute</option>
    <option value="err">Error 502</option>
  </select>

  <!-- 1c: Unlabeled input vs labeled input -->
  <input id="unlabeled-search" type="text" placeholder="Filter records"/>
  <label for="good-email" class="good-c">Contact Email</label>
  <input id="good-email" type="email" value="State not found"/>

  <!-- 1c: Ungrouped filter checkboxes vs grouped fieldset checkboxes -->
  <div class="filter-panel">
    <label class="good-c"><input type="checkbox" name="brand" value="a"/> Alpha</label>
    <label class="good-c"><input type="checkbox" name="brand" value="b"/> Beta</label>
  </div>
  <fieldset>
    <legend>Delivery Speed</legend>
    <label class="good-c"><input type="checkbox" name="speed" value="std"/> Standard</label>
    <label class="good-c"><input type="checkbox" name="speed" value="exp"/> Express</label>
  </fieldset>

  <!-- 1c: 6 low-contrast links/labels (< 4.5) to verify detection & top-5 cap -->
  <a class="low-c1" href="/l1">Muted Link 1</a>
  <a class="low-c2" href="/l2">Muted Link 2</a>
  <a class="low-c3" href="/l3">Muted Link 3</a>
  <a class="low-c4" href="/l4">Muted Link 4</a>
  <a class="low-c5" href="/l5">Muted Link 5</a>
  <label class="low-c6" for="good-email">Muted Label 6</label>
  <a class="good-c" href="/ok">High Contrast Link</a>
</body>
</html>"""
        elif self.path.startswith("/form-a") or self.path.startswith("/form-b") or self.path.startswith("/form-c"):
            html = f"""<!doctype html>
<html><head><title>Form {self.path}</title></head><body>
  <h1>Section {self.path}</h1>
  <label for="f1">Full Name</label>
  <input id="f1" name="full_name" type="text"/>
  <button id="save-btn" type="button">Save Changes</button>
</body></html>"""
        else:
            html = """<!doctype html><html><head><title>Home</title></head><body>
  <h1>Portal Home</h1>
  <a href="/items/101">View Item 101</a>
</body></html>"""

        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_real_playwright_dom_a11y_responsive_sentinels_and_coaching(tmp_path: Path) -> None:
    srv, base_url = _start_local_server(_SentinelBuggyWebHandler)
    proj = _make_test_project(tmp_path, base_url)
    sess = BrowserExplorerSession(proj, "web", tmp_path / "shots", max_steps=20, persona="ux_inspector")
    try:
        s1 = sess.start(actor=None, start_path="/items/101")
        assert s1["step"] == 1
        assert "qa_oracles_guide" in s1
        assert "390x844" in s1["qa_oracles_guide"]

        # Desktop viewport must have been restored after automatic 390x844 responsive probe
        assert sess._page.viewport_size == {"width": 1440, "height": 900}

        # Measure warm in-page sentinel execution latency (< 30ms target; allow generous CI slack 80ms)
        t0 = time.perf_counter()
        direct_anomalies = collect_dom_anomalies(sess._page, is_h5=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 80.0, f"In-page DOM/A11y probe too slow: {elapsed_ms:.1f}ms"
        assert len(direct_anomalies) >= 10

        sentinel_text = s1.get("sentinel_alerts", "")
        assert "[DOM/A11y/Layout Sentinel]" in sentinel_text
        anomalies = s1["ui_anomalies"]
        kinds = {a["kind"] for a in anomalies}

        # 1a: Broken image & empty interactive controls (while valid ones are excluded)
        assert "broken_image" in kinds
        assert "empty_interactive_control" in kinds
        empty_selectors = {a.get("selector") for a in anomalies if a["kind"] == "empty_interactive_control"}
        assert "button#ghost-btn" in empty_selectors
        assert "a#ghost-link" in empty_selectors
        assert "button#good-icon-btn" not in empty_selectors

        # 1b: Dirty runtime/template placeholders & <select><option> leaks
        assert "dirty_placeholder" in kinds
        placeholder_details = " | ".join(a["detail"] for a in anomalies if a["kind"] == "dirty_placeholder")
        for expected_tok in ("NaN", "undefined", "[object Object]", "Errror 503", "Missing value", "Country not found"):
            assert expected_tok in placeholder_details
        assert "State not found" in placeholder_details

        assert "dirty_select_option" in kinds
        opt_texts = {a.get("option_text") for a in anomalies if a["kind"] == "dirty_select_option"}
        assert "Billing Dispute" in opt_texts
        assert "Error 502" in opt_texts
        assert "Select a topic..." not in opt_texts

        # 1c: WCAG A11y checks (missing label, missing alt, ungrouped checkboxes, low contrast capped at 5)
        assert "a11y_missing_form_label" in kinds
        unlabeled_sels = {a.get("selector") for a in anomalies if a["kind"] == "a11y_missing_form_label"}
        assert "input#unlabeled-search" in unlabeled_sels
        assert "input#good-email" not in unlabeled_sels

        assert "a11y_missing_img_alt" in kinds
        missing_alt_sels = {a.get("selector") for a in anomalies if a["kind"] == "a11y_missing_img_alt"}
        assert "img#no-alt-pic" in missing_alt_sels
        assert "img#valid-pic" not in missing_alt_sels

        assert "a11y_ungrouped_check_radio" in kinds
        ungrouped = [a for a in anomalies if a["kind"] == "a11y_ungrouped_check_radio"]
        assert len(ungrouped) == 1
        assert "filter-panel" in str(ungrouped[0].get("selector"))

        low_contrast = [a for a in anomalies if a["kind"] == "a11y_low_contrast"]
        assert len(low_contrast) == 5, f"Expected top-5 cap on low contrast anomalies, got {len(low_contrast)}"
        ratios = [a["contrast_ratio"] for a in low_contrast]
        assert ratios == sorted(ratios) and all(r < 4.5 for r in ratios)

        # 1d: Responsive 390x844 horizontal overflow & element overlap detected automatically AND via explicit tool
        assert "responsive_horizontal_overflow" in kinds
        assert "responsive_element_overlap" in kinds
        assert len(sess._passive_observer.anomaly_history) >= len(anomalies)

        # Deduplication check: navigating to /items/202 (same normalized route `/items/{id}`) must NOT re-spam duplicates
        s2 = sess.goto("/items/202")
        assert s2["normalized_route"] == "/items/{id}"
        assert "sentinel_alerts" not in s2
        assert s2["ui_anomalies"] == []

        # Explicit browser_check_responsive_layout tool check + viewport restoration
        resp_tool_out = browser_check_responsive_layout(sess)
        assert resp_tool_out["responsive_layout"]["viewport_tested"] == "390x844"
        assert resp_tool_out["responsive_layout"]["restored_viewport"] == {"width": 1440, "height": 900}
        assert sess._page.viewport_size == {"width": 1440, "height": 900}
        resp_kinds = {a["kind"] for a in resp_tool_out["responsive_layout"]["anomalies"]}
        assert {"responsive_horizontal_overflow", "responsive_element_overlap"}.issubset(resp_kinds)

        # 3a: Interaction Coach — 3 consecutive gotos on pages with controls without interacting triggers anti-tourism + premature wrap-up nudge
        sess.goto("/form-a")
        s_goto3 = sess.goto("/form-b")  # consecutive_gotos: /items/202 (1) -> check_responsive (still 1) -> /form-a (2) -> /form-b (3)
        assert s_goto3["action_stats"]["consecutive_gotos"] >= 3
        coach = s_goto3.get("interaction_coach", "")
        assert "[Interaction Coach]" in coach
        assert "Stop passive `goto` tourism" in coach
        assert "Do NOT wrap up prematurely" in coach

        # Interacting with form resets consecutive_gotos to 0
        s_fill = sess.fill("css=#f1", "[AQA-TEST] Alice")
        assert s_fill["action_stats"]["consecutive_gotos"] == 0
        assert s_fill["action_stats"]["interactive_actions"] == 1
    finally:
        sess.close()
        srv.shutdown()
        srv.server_close()


def test_check_responsive_layout_always_restores_viewport_on_eval_failure() -> None:
    viewport_calls: list[dict[str, int]] = []

    class _CrashingPage:
        def __init__(self) -> None:
            self.viewport_size: dict[str, int] = {"width": 1440, "height": 900}

        def is_closed(self) -> bool:
            return False

        def set_viewport_size(self, vp: dict[str, int]) -> None:
            viewport_calls.append(dict(vp))
            self.viewport_size = dict(vp)

        def evaluate(self, script: str, arg: Any = None) -> Any:
            if "scrollX" in script and "scrollTo" not in script:
                return [0, 120]
            if "scrollTo" in script:
                return None
            raise RuntimeError("simulated evaluate failure at mobile viewport")

    fake_page = _CrashingPage()
    with pytest.raises(RuntimeError, match="simulated evaluate failure"):
        check_responsive_layout(fake_page, width=390, height=844)

    assert viewport_calls == [{"width": 390, "height": 844}, {"width": 1440, "height": 900}]
    assert fake_page.viewport_size == {"width": 1440, "height": 900}


# ---------------------------------------------------------------- 3. Public-Read BOLA Suppression vs Private BOLA & Unauth Access


def test_diff_replay_suppresses_public_read_bola_and_preserves_private_bola_and_unauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))

    alice_tok = "tok_customer_alice_111"
    bob_tok = "tok_customer_bob_222"
    observed_anon_headers: list[dict[str, str]] = []

    class _MixedCatalogAndPrivateHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _actor(self) -> str | None:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth == f"Bearer {alice_tok}":
                return "alice"
            if auth == f"Bearer {bob_tok}":
                return "bob"
            observed_anon_headers.append({k.lower(): v for k, v in self.headers.items()})
            return None

        def do_GET(self) -> None:
            actor = self._actor()

            # 1) Public product detail & public repository issue: returns 200 to anonymous AND all users (MUST NOT report BOLA!)
            if self.path == "/api/products/101":
                self._send_json(200, {"id": 101, "name": " Torque Wrench ", "price": 42.5, "in_stock": True})
                return
            if self.path == "/api/v1/repos/acme/open-docs/issues/7":
                self._send_json(
                    200,
                    {"id": 7, "number": 7, "title": "Update installation docs", "state": "open", "private": False},
                )
                return

            # 2) Genuine BOLA/IDOR on private invoice: anonymous -> 401, bob -> 200 reading alice's invoice (MUST report bola_idor!)
            if self.path == "/api/invoices/9001":
                if actor is None:
                    self._send_json(401, {"error": "authentication required"})
                else:
                    self._send_json(
                        200,
                        {"id": 9001, "user_id": "u_alice", "invoice_number": "INV-2026-009", "total": 128.0},
                    )
                return

            # 3) Genuine unauthenticated_access on private favorites & messages (anonymous gets 200 -> MUST report unauthenticated_access!)
            if self.path == "/api/favorites/55":
                self._send_json(200, {"id": 55, "user_id": "u_alice", "product_id": 101})
                return
            if self.path == "/api/messages/77":
                self._send_json(200, {"id": 77, "subject": "Support ticket", "message": "Account help"})
                return

            self._send_json(404, {"error": "not found"})

    srv, base_url = _start_local_server(_MixedCatalogAndPrivateHandler)
    try:
        accounts = [
            Account(
                alias="alice",
                role="customer",
                attributes={"user_id": "u_alice"},
                credentials={"token": encrypt_value(alice_tok)},
            ),
            Account(
                alias="bob",
                role="customer",
                attributes={"user_id": "u_bob"},
                credentials={"token": encrypt_value(bob_tok)},
            ),
        ]
        proj = _make_test_project(
            tmp_path,
            base_url,
            accounts=accounts,
            default_headers={"X-Api-Key": "should-be-stripped-for-anon"},
        )

        http_log = tmp_path / "http.jsonl"
        entries = [
            {
                "actor": "alice",
                "method": "GET",
                "url": f"{base_url}/api/products/101",
                "status": 200,
                "request_headers": {"Authorization": f"Bearer {alice_tok}", "Cookie": "sid=alice_cookie"},
                "response_body": {"id": 101, "name": " Torque Wrench ", "price": 42.5, "in_stock": True},
            },
            {
                "actor": "alice",
                "method": "GET",
                "url": f"{base_url}/api/v1/repos/acme/open-docs/issues/7",
                "status": 200,
                "request_headers": {"Authorization": f"Bearer {alice_tok}"},
                "response_body": {
                    "id": 7,
                    "number": 7,
                    "title": "Update installation docs",
                    "state": "open",
                    "private": False,
                },
            },
            {
                "actor": "alice",
                "method": "GET",
                "url": f"{base_url}/api/invoices/9001",
                "status": 200,
                "request_headers": {"Authorization": f"Bearer {alice_tok}"},
                "response_body": {"id": 9001, "user_id": "u_alice", "invoice_number": "INV-2026-009", "total": 128.0},
            },
            {
                "actor": "alice",
                "method": "GET",
                "url": f"{base_url}/api/favorites/55",
                "status": 200,
                "request_headers": {"Authorization": f"Bearer {alice_tok}"},
                "response_body": {"id": 55, "user_id": "u_alice", "product_id": 101},
            },
            {
                "actor": "alice",
                "method": "GET",
                "url": f"{base_url}/api/messages/77",
                "status": 200,
                "request_headers": {"Authorization": f"Bearer {alice_tok}"},
                "response_body": {"id": 77, "subject": "Support ticket", "message": "Account help"},
            },
        ]
        http_log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        res = run_cross_actor_replay(proj, [http_log], max_endpoints=20, repro_times=1)
        findings = res["findings"]

        # Verify anonymous probes stripped all auth, cookie, and API-key headers
        assert observed_anon_headers
        for hdrs in observed_anon_headers:
            assert "authorization" not in hdrs
            assert "cookie" not in hdrs
            assert "x-api-key" not in hdrs

        # Public catalog & public repo issue must NOT trigger bola_idor or unauthenticated_access
        flagged_by_path: dict[str, set[str]] = {}
        for f in findings:
            flagged_by_path.setdefault(f["url_path"], set()).add(f["kind"])

        assert "/api/products/101" not in flagged_by_path
        assert "/api/v1/repos/acme/open-docs/issues/7" not in flagged_by_path
        assert res["public_endpoints_skipped"] >= 2

        # Genuine BOLA on private invoice MUST be detected
        assert "bola_idor" in flagged_by_path.get("/api/invoices/9001", set())

        # Genuine unauthenticated_access on private favorites & messages MUST be preserved
        assert "unauthenticated_access" in flagged_by_path.get("/api/favorites/55", set())
        assert "unauthenticated_access" in flagged_by_path.get("/api/messages/77", set())
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 4. Persona Prompts Oracles & Anti-Cheat Hygiene


def test_persona_prompts_contain_general_qa_oracles() -> None:
    required_personas = {"flow_walker", "boundary_breaker", "ux_inspector", "security_auditor", "cross_surface"}
    assert required_personas.issubset(PERSONA_PROMPTS.keys())

    # Verify all UI personas forbid wasting turns on broad backend repo sweeps & include high-yield QA oracles
    for p_name in ("flow_walker", "boundary_breaker", "ux_inspector"):
        prompt_text = get_persona_prompt(p_name)
        assert "90%" in prompt_text
        assert "report_finding" in prompt_text
        assert "[DOM/A11y/Layout Sentinel]" in prompt_text

    assert "Control State-Delta Oracle" in PERSONA_PROMPTS["flow_walker"]
    assert "Write-Readback Field Mapping Oracle" in PERSONA_PROMPTS["flow_walker"]
    assert "Feedback vs Side-Effect Consistency Oracle" in PERSONA_PROMPTS["flow_walker"]
    assert "Compound Filter" in PERSONA_PROMPTS["flow_walker"]
    assert "390x844" in PERSONA_PROMPTS["ux_inspector"]
    assert "4.5" in PERSONA_PROMPTS["ux_inspector"]
    assert "BOLA/IDOR" in PERSONA_PROMPTS["security_auditor"]

"""Unit and live Playwright tests for Business-First Sentinel Denoising, Live Seeded UI Route Crawler, Dual-Tab Stale-State Concurrency, and Cross-Browser Diffing."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs, urlparse

import pytest

from aqa.config import Account, AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig, UiLoginStep
from aqa.exploration import (
    PERSONA_PROMPTS,
    BrowserExplorerSession,
    browser_close_tab,
    browser_open_second_tab,
    browser_switch_tab,
    discover_live_ui_routes,
)
from aqa.runtime.ui_perception import (
    _diff_cross_browser_metrics,
    check_responsive_layout,
    classify_anomaly_tier,
    collect_dom_anomalies,
    format_sentinel_block,
    probe_cross_browser_anomalies,
)
from aqa.secrets import encrypt_value, generate_master_key

_VALID_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAAEklEQVR42mNk+M9QzwAEjDAGACcKAgH/7p2LAAAAAElFTkSuQmCC"
)


def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def _make_project(
    tmp_path: Path,
    base_url: str,
    *,
    accounts: list[Account] | None = None,
    auth: AuthConfig | None = None,
) -> ProjectConfig:
    return ProjectConfig(
        id="qa-multitab-denoise",
        code="QMD",
        name="QA MultiTab and Denoising Project",
        repos=[RepoConfig(name="web-app", path=tmp_path)],
        environment=EnvironmentConfig(
            base_urls={"web": base_url, "api": base_url},
        ),
        accounts=accounts or [],
        auth=auth or AuthConfig(strategy="static_token"),
    )


# ---------------------------------------------------------------- 1. Business-First Sentinel Denoising & Selector Polish


class _DenoisingAndPolishHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/a11y-only"):
            html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8"/>
  <title>Wizard Step Contrast</title>
  <style>
    body { background: #ffffff; color: #1d1d1d; font-family: sans-serif; }
    .steps-indicator li { display: inline-block; padding: 6px 12px; background: #ffffff; color: #828282; }
    th.muted-header { background: #ffffff; color: #8a8a8a; }
  </style>
</head>
<body>
  <h1>Onboarding Wizard</h1>
  <ul class="steps-indicator">
    <li id="step-2-pill">Step 2: Billing</li>
  </ul>
  <table><thead><tr><th class="muted-header">Summary Column</th></tr></thead></table>
  <input id="unlabeled-filter" type="text" placeholder="Quick filter"/>
</body>
</html>"""
        else:
            html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8"/>
  <title>Catalog &amp; Checkout Audit</title>
  <style>
    body {{ background: #ffffff; color: #202020; margin: 0; font-family: sans-serif; }}
    .d-none {{ display: none !important; }}
    .sr-only {{ position: absolute; width: 28px; height: 28px; overflow: hidden; }}
    .visually-hidden {{ position: absolute; width: 30px; height: 30px; }}
    .steps-indicator li {{ display: inline-block; padding: 4px 10px; background: #ffffff; color: #828282; }}
    .catalog-grid {{ display: flex; gap: 12px; }}
    .product-card {{ width: 120px; border: 1px solid #ccc; padding: 6px; }}
    /* Row with autofill honeypot traps overlapping real CTA button at 390x844 */
    .trap-row {{ position: relative; width: 300px; height: 48px; }}
    .real-submit {{ position: absolute; left: 10px; top: 8px; width: 120px; height: 32px; }}
    .trap-opacity {{ position: absolute; left: 12px; top: 8px; width: 110px; height: 32px; opacity: 0; }}
    .trap-pointer {{ position: absolute; left: 12px; top: 8px; width: 110px; height: 32px; pointer-events: none; }}
    .trap-tabminus {{ position: absolute; left: 12px; top: 8px; width: 110px; height: 32px; }}
    .trap-ays {{ position: absolute; left: 12px; top: 8px; width: 110px; height: 32px; }}
    .trap-parent-opacity {{ position: absolute; left: 12px; top: 8px; opacity: 0; }}
  </style>
</head>
<body>
  <h1>Storefront Grid</h1>

  <!-- 1) Card grid: Card 1 & 2 have visible images; Card 3 has unexpectedly hidden .d-none image; Card 4 has light+dark theme swap -->
  <div class="catalog-grid">
    <div class="product-card" id="card-1">
      <img id="img-card-1" src="{_VALID_PNG_DATA_URI}" alt="Drill"/>
      <span>Cordless Drill</span>
    </div>
    <div class="product-card" id="card-2">
      <img id="img-card-2" src="{_VALID_PNG_DATA_URI}" alt="Saw"/>
      <span>Circular Saw</span>
    </div>
    <div class="product-card" id="card-3">
      <img id="img-card-hidden" class="d-none" src="/media/missing-card.png" alt="Sander"/>
      <span>Orbital Sander</span>
    </div>
    <div class="product-card" id="card-4">
      <img id="img-card-light" src="{_VALID_PNG_DATA_URI}" alt="Hammer Light"/>
      <img id="img-card-dark-alt" class="d-none" src="{_VALID_PNG_DATA_URI}" alt="Hammer Dark"/>
      <span>Claw Hammer</span>
    </div>
  </div>

  <!-- Closed modal image must NEVER be flagged as hidden card broken_image -->
  <div class="modal" style="display:none;">
    <div class="product-card">
      <img id="closed-modal-img" src="/media/modal.png" alt="Modal Preview"/>
    </div>
  </div>

  <!-- 2) Empty controls with &nbsp; and zero-width space vs valid controls -->
  <button id="nbsp-next-btn">&nbsp;&nbsp;&#8203; </button>
  <a id="nbsp-action-link" href="/step-3" style="display:inline-block;width:36px;height:28px;">&nbsp;</a>
  <button id="labeled-svg-btn"><svg width="16" height="16" aria-label="Next Step"></svg></button>

  <!-- 3) Leaked raw i18n translation keys & Error500 vs normal file download name -->
  <p class="i18n-leak-1">form.billing.postcode_label</p>
  <span class="i18n-leak-2">translation.checkout.confirm_btn</span>
  <div class="err-nospace">Error500</div>
  <a href="/downloads/form.pdf">Download form.pdf</a>

  <!-- 4) Autofill / screen-reader traps overlapping #real-cta (MUST NOT trigger responsive_element_overlap!) -->
  <div class="trap-row">
    <button id="real-cta" class="real-submit" type="button">Confirm Order</button>
    <input id="trap-op" class="trap-opacity" type="text" aria-label="trap1"/>
    <span id="trap-pe" class="trap-pointer">Overlay Decoration</span>
    <input id="trap-ti" class="trap-tabminus" type="text" tabindex="-1"/>
    <input id="trap-ays-cls" class="trap-ays ays-ignore" type="text" aria-label="trap2"/>
    <span id="trap-sr" class="sr-only">Screen reader hint</span>
    <span id="trap-vh" class="visually-hidden">Visually hidden note</span>
    <div class="trap-parent-opacity">
      <input id="trap-nested" type="text" style="width:100px;height:30px;" aria-label="trap3"/>
    </div>
  </div>

  <!-- 5) Tier-2 A11y wizard step low contrast (~3.85:1 < 4.5:1) -->
  <ul class="steps-indicator">
    <li id="wiz-step">2. Sign In</li>
  </ul>
</body>
</html>"""

        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_sentinel_denoising_nbsp_hidden_card_img_autofill_traps_and_a11y_gate(tmp_path: Path) -> None:
    srv, base_url = _start_server(_DenoisingAndPolishHandler)
    proj = _make_project(tmp_path, base_url)

    # Session A: Default Business-First mode (include_a11y=False)
    sess_biz = BrowserExplorerSession(proj, "web", tmp_path / "shots_biz", max_steps=15)
    # Session B: Full A11y Audit mode (include_a11y=True)
    sess_a11y = BrowserExplorerSession(proj, "web", tmp_path / "shots_a11y", max_steps=15, include_a11y=True)
    try:
        assert sess_biz.include_a11y is False
        assert sess_a11y.include_a11y is True

        s_biz = sess_biz.start(actor=None, start_path="/catalog")
        assert sess_biz._page is not None

        # 1) Hidden autofill traps must NOT produce any responsive_element_overlap false positives
        resp = check_responsive_layout(sess_biz._page, width=390, height=844)
        overlaps = [a for a in resp["anomalies"] if a["kind"] == "responsive_element_overlap"]
        assert overlaps == [], f"Hidden autofill/SR traps triggered false overlap: {overlaps}"

        # 2) Low-level collect_dom_anomalies filtering check
        tier1_only = collect_dom_anomalies(sess_biz._page, include_a11y=False)
        tier1_and_2 = collect_dom_anomalies(sess_biz._page, include_a11y=True)
        assert all(a["tier"] == "functional" for a in tier1_only)
        assert not any(a["kind"].startswith("a11y_") for a in tier1_only)
        assert any(a["kind"] == "a11y_low_contrast" and a["tier"] == "a11y" for a in tier1_and_2)

        # Verify hidden card image (d-none) detected while light/dark theme swap & closed modal image are NOT flagged
        broken_imgs = [a for a in tier1_only if a["kind"] == "broken_image"]
        broken_sels = {a["selector"] for a in broken_imgs}
        assert "img#img-card-hidden" in broken_sels
        assert "img#img-card-dark-alt" not in broken_sels
        assert "img#closed-modal-img" not in broken_sels

        # Verify &nbsp; + zero-width-space buttons/links detected while aria-labeled SVG button is NOT flagged
        empty_ctrls = {a["selector"] for a in tier1_only if a["kind"] == "empty_interactive_control"}
        assert "button#nbsp-next-btn" in empty_ctrls
        assert "a#nbsp-action-link" in empty_ctrls
        assert "button#labeled-svg-btn" not in empty_ctrls

        # Verify raw leaked i18n keys & Error500 detected while form.pdf link is NOT flagged
        leak_details = " | ".join(a["detail"] for a in tier1_only if a["kind"] == "dirty_placeholder")
        assert "form.billing.postcode_label" in leak_details
        assert "translation.checkout.confirm_btn" in leak_details
        assert "Error500" in leak_details
        assert "form.pdf" not in leak_details

        # 3) Business-First sentinel_alerts suppresses all a11y_* lines while PassivePageObserver still records them
        biz_alerts = s_biz.get("sentinel_alerts", "")
        assert "broken_image" in biz_alerts
        assert "empty_interactive_control" in biz_alerts
        assert "dirty_placeholder" in biz_alerts
        assert "a11y_low_contrast" not in biz_alerts
        assert "a11y_missing_form_label" not in biz_alerts
        recorded_tiers = {a["tier"] for a in sess_biz._passive_observer.anomaly_history}
        assert {"functional", "a11y"}.issubset(recorded_tiers)

        # Navigating to an A11y-only page in Business-First mode produces ZERO sentinel_alerts noise
        s_a11y_only_biz = sess_biz.goto("/a11y-only")
        assert "sentinel_alerts" not in s_a11y_only_biz
        sess_biz.close()

        # 4) Full A11y mode (include_a11y=True) surfaces wizard step indicator (.steps-indicator li) & th low contrast
        s_full = sess_a11y.start(actor=None, start_path="/a11y-only")
        full_alerts = s_full.get("sentinel_alerts", "")
        assert "a11y_low_contrast" in full_alerts
        assert "li#step-2-pill" in full_alerts
        assert "th.muted-header" in full_alerts
        assert "a11y_missing_form_label" in full_alerts
    finally:
        sess_biz.close()
        sess_a11y.close()
        srv.shutdown()
        srv.server_close()


def test_format_sentinel_block_and_classify_tier_unit() -> None:
    sample = [
        {"kind": "empty_interactive_control", "category": "empty_control", "detail": "Empty button#next"},
        {"kind": "a11y_low_contrast", "category": "a11y", "detail": "Contrast 3.94:1 on .steps-indicator li"},
    ]
    assert classify_anomaly_tier(sample[0]) == "functional"
    assert classify_anomaly_tier(sample[1]) == "a11y"

    biz_block = format_sentinel_block("/checkout", sample, include_a11y=False)
    assert "empty_interactive_control" in biz_block
    assert "a11y_low_contrast" not in biz_block

    full_block = format_sentinel_block("/checkout", sample, include_a11y=True)
    assert "empty_interactive_control" in full_block
    assert "a11y_low_contrast" in full_block


# ---------------------------------------------------------------- 2. Live Seeded UI Route & Entity Sub-Tab Crawler


class _SeededEntityPortalHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        p = parsed.path

        if p == "/dead-org/missing-seed":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"<html><head><title>404</title></head><body><h1>Not Found</h1></body></html>")
            return

        if p == "/ghost-org/soft-404-seed":
            html = "<html><head><title>Page Not Found</title></head><body><h1>404 Page Not Found</h1><a href='/ghost/link'>Ghost</a></body></html>"
        elif p == "/acme-team/core-engine":
            html = """<!doctype html>
<html><head><title>acme-team/core-engine</title></head><body>
  <h1>core-engine</h1>
  <nav class="repo-tabs">
    <a href="/acme-team/core-engine/issues">Issues</a>
    <a href="/acme-team/core-engine/pulls">Pull Requests</a>
    <a href="/acme-team/core-engine/releases">Releases</a>
    <a href="/acme-team/core-engine/wiki">Wiki</a>
    <a href="/acme-team/core-engine/milestones">Milestones</a>
    <a href="/acme-team/core-engine/labels">Labels</a>
    <a href="/acme-team/core-engine/settings">Settings</a>
    <a href="/acme-team/core-engine/commits">Commits</a>
    <a href="/acme-team/core-engine/branches">Branches</a>
    <a href="/acme-team/core-engine/archive/main.zip">Download ZIP</a>
  </nav>
</body></html>"""
        elif p == "/catalog/unit-7":
            html = """<!doctype html>
<html><head><title>Unit 7</title></head><body>
  <h1>Unit 7 Detail</h1>
  <a href="/catalog/unit-7/reviews">Reviews</a>
  <a href="/catalog/unit-7/specs">Specifications</a>
</body></html>"""
        else:
            html = """<!doctype html>
<html><head><title>Workspace Dashboard</title></head><body>
  <header>
    <nav>
      <a href="/">Dashboard</a>
      <a href="/notifications">Notifications</a>
      <!-- Collapsed un-hovered dropdown menu in DOM -->
      <div class="dropdown-menu" style="display:none;">
        <a href="/user/settings">Account Settings</a>
        <a href="/admin/config">Admin Console</a>
        <a href="/logout">Logout</a>
        <a href="/user/signout">Sign Out</a>
      </div>
    </nav>
  </header>
  <main>
    <h1>Active Entities</h1>
    <a href="/acme-team/core-engine">acme-team/core-engine</a>
    <a href="/catalog/unit-7">Industrial Unit 7</a>
    <a href="/dead-org/missing-seed">Broken Hard 404 Entity</a>
    <a href="/ghost-org/soft-404-seed">Broken Soft 404 Entity</a>
    <a href="/assets/logo.png">Logo PNG</a>
    <a href="/static/bundle.js">Bundle JS</a>
    <a href="/static/theme.css">Theme CSS</a>
    <a href="/icons/mark.svg">Icon SVG</a>
    <a href="/manuals/guide.pdf">Guide PDF</a>
    <a href="/logs/system/today">Build Logs</a>
    <a href="javascript:void(0)">JS Pseudo Link</a>
    <a href="https://external.invalid/docs">External Docs</a>
  </main>
</body></html>"""

        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _HashSpaHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        html = """<!doctype html>
<html><head><title>SPA Storefront</title></head><body>
  <nav>
    <a href="#/">Home</a>
    <a href="#/checkout">Checkout</a>
    <a href="#/contact">Contact</a>
    <div class="collapsed-dropdown" style="display:none;">
      <a href="#/category/power-tools">Power Tools</a>
      <a href="#/signout">Sign out</a>
    </div>
  </nav>
  <main>
    <a href="#/product/101">Torque Driver</a>
  </main>
</body></html>"""
        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_discover_live_ui_routes_crawls_collapsed_dropdowns_entity_subtabs_and_filters_noise(
    tmp_path: Path,
) -> None:
    srv, base_url = _start_server(_SeededEntityPortalHandler)
    proj = _make_project(tmp_path, base_url)
    try:
        # Also pass a non-existent actor to verify login failure is caught gracefully and anonymous crawl succeeds
        routes = discover_live_ui_routes(proj, "web", actor="nonexistent_actor", max_entity_seeds=4, timeout_ms=6000)
        by_path = {r["path"]: r for r in routes}

        # Root + collapsed dropdown links
        assert "/" in by_path
        assert "/notifications" in by_path
        assert "/user/settings" in by_path
        assert "/admin/config" in by_path

        # Concrete seeded entity + 2nd/3rd-level subsystem tabs
        assert "/acme-team/core-engine" in by_path
        for subtab in ("issues", "pulls", "releases", "wiki", "milestones", "labels", "settings", "commits", "branches"):
            full_sub = f"/acme-team/core-engine/{subtab}"
            assert full_sub in by_path, f"Missing entity sub-tab {full_sub}"
            assert by_path[full_sub]["parent_entity"] == "/acme-team/core-engine"
            assert by_path[full_sub]["is_hash"] is False

        assert "/catalog/unit-7/reviews" in by_path
        assert by_path["/catalog/unit-7/reviews"]["parent_entity"] == "/catalog/unit-7"

        # Filtered out: logout/signout, static files, /logs/, javascript:, external origins, and 404/soft-404 seeds
        for forbidden in (
            "/logout",
            "/user/signout",
            "/assets/logo.png",
            "/static/bundle.js",
            "/static/theme.css",
            "/icons/mark.svg",
            "/manuals/guide.pdf",
            "/acme-team/core-engine/archive/main.zip",
            "/logs/system/today",
            "/dead-org/missing-seed",
            "/ghost-org/soft-404-seed",
            "/ghost/link",
        ):
            assert forbidden not in by_path, f"Noise or 404 path was not filtered: {forbidden}"
        assert all("external.invalid" not in p for p in by_path)
    finally:
        srv.shutdown()
        srv.server_close()


def test_discover_live_ui_routes_supports_hash_routing(tmp_path: Path) -> None:
    srv, base_url = _start_server(_HashSpaHandler)
    proj = _make_project(tmp_path, f"{base_url}/#/")
    try:
        routes = discover_live_ui_routes(proj, "web", actor=None, max_entity_seeds=2, timeout_ms=6000)
        by_path = {r["path"]: r for r in routes}
        assert "/#/" in by_path and by_path["/#/"]["is_hash"] is True
        assert "/#/checkout" in by_path
        assert "/#/contact" in by_path
        assert "/#/category/power-tools" in by_path
        assert "/#/product/101" in by_path
        assert "/#/signout" not in by_path
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 3. Dual-Tab Stale-State Concurrency Support


class _StatefulConcurrencyServer:
    def __init__(self) -> None:
        self.record_locked = False
        self.tab0_render_count = 0


def _make_concurrency_handler(state: _StatefulConcurrencyServer) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _current_user_cookie(self) -> str:
            raw_cookie = self.headers.get("Cookie") or ""
            for part in raw_cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "aqa_sid":
                    return v
            return ""

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path
            qs = parse_qs(parsed.query)

            if p == "/mock-login":
                user = (qs.get("user") or ["author"])[0]
                body = f"<html><body><h1>Signed in as {user}</h1></body></html>".encode()
                self.send_response(200)
                self.send_header("Set-Cookie", f"aqa_sid={user}; Path=/")
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if p == "/whoami":
                who = self._current_user_cookie() or (self.headers.get("Authorization") or "anonymous")
                body = f"<html><head><title>WhoAmI</title></head><body><div id='who'>{who}</div></body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if p == "/tickets/501/edit":
                state.tab0_render_count += 1
                html = f"""<!doctype html>
<html><head><title>Edit Ticket 501</title></head><body>
  <h1>Ticket 501 Editor (load #{state.tab0_render_count})</h1>
  <button id="open-modal-btn" type="button" onclick="document.getElementById('draft-dialog').style.display='block'">Open Reply Modal</button>
  <div id="draft-dialog" role="dialog" style="display:none; border:1px solid #333; padding:12px;">
    <label for="draft-comment">Comment Draft</label>
    <input id="draft-comment" name="comment" type="text" value=""/>
    <button id="submit-stale-btn" type="button" onclick="submitComment()">Post Comment</button>
  </div>
  <div id="submit-result"></div>
  <script>
    async function submitComment() {{
      const val = document.getElementById('draft-comment').value;
      const resp = await fetch('/api/tickets/501/comment', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{comment: val}})
      }});
      const data = await resp.json();
      document.getElementById('submit-result').innerText = resp.status + ':' + data.status + ':' + (data.comment || '');
    }}
  </script>
</body></html>"""
            elif p == "/tickets/501/settings":
                who = self._current_user_cookie() or "anonymous"
                html = f"""<!doctype html>
<html><head><title>Ticket 501 Settings</title></head><body>
  <h1>Settings (actor={who})</h1>
  <button id="lock-ticket-btn" type="button" onclick="fetch('/api/tickets/501/lock', {{method:'POST'}}).then(() => document.getElementById('lock-state').innerText='LOCKED')">Lock Conversation</button>
  <div id="lock-state">OPEN</div>
</body></html>"""
            else:
                html = "<html><head><title>Root</title></head><body><h1>Portal</h1></body></html>"

            raw = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            if self.path == "/api/tickets/501/lock":
                state.record_locked = True
                payload = json.dumps({"locked": True}).encode("utf-8")
                self.send_response(200)
            elif self.path == "/api/tickets/501/comment":
                parsed_body = json.loads(raw_body.decode("utf-8") or "{}")
                if state.record_locked:
                    payload = json.dumps(
                        {"status": "conflict_locked", "comment": parsed_body.get("comment", "")}
                    ).encode("utf-8")
                    self.send_response(409)
                else:
                    payload = json.dumps({"status": "saved", "comment": parsed_body.get("comment", "")}).encode("utf-8")
                    self.send_response(200)
            else:
                payload = b'{"status":"unknown"}'
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return _Handler


def test_dual_tab_stale_state_concurrency_preserves_tab0_unsaved_dom_and_supports_isolated_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    state = _StatefulConcurrencyServer()
    srv, base_url = _start_server(_make_concurrency_handler(state))

    accounts = [
        Account(
            alias="author_user",
            role="member",
            attributes={"username": "author_user"},
            credentials={"token": encrypt_value("tok_author")},
        ),
        Account(
            alias="moderator_user",
            role="admin",
            attributes={"username": "moderator_user"},
            credentials={"token": encrypt_value("tok_mod")},
        ),
    ]
    proj = _make_project(
        tmp_path,
        base_url,
        accounts=accounts,
        auth=AuthConfig(
            strategy="custom_steps",
            ui_login_steps=[UiLoginStep(action="goto", target=f"{base_url}/mock-login?user={{attr.username}}")],
        ),
    )
    sess = BrowserExplorerSession(proj, "web", tmp_path / "shots_tabs", max_steps=30, auto_responsive_probe=False)
    try:
        # 1) Start Tab 0 as author_user, open modal, and fill an unsaved draft WITHOUT saving
        s0 = sess.start(actor="author_user", start_path="/tickets/501/edit")
        assert s0["active_tab"] == 0
        assert s0["total_tabs"] == 1
        assert s0["tab_actor"] == "author_user"
        assert state.tab0_render_count == 1

        sess.click("css=#open-modal-btn")
        s_draft = sess.fill("css=#draft-comment", "[AQA-TEST] Stale Unsaved Reply")
        assert s_draft["has_active_modal"] is True

        # 2) Open Tab 1 in the SAME BrowserContext (sharing author_user session cookie) and mutate server precondition
        s_tab1 = browser_open_second_tab(sess, path="/tickets/501/settings")
        assert s_tab1["active_tab"] == 1
        assert s_tab1["total_tabs"] == 2
        assert s_tab1["tab_actor"] == "author_user"
        assert "actor=author_user" in s_tab1["body_excerpt"]

        sess.click("css=#lock-ticket-btn")
        assert state.record_locked is True

        # 3) Open Tab 2 as a DIFFERENT actor ("moderator_user") -> isolated BrowserContext!
        s_tab2 = sess.open_second_tab(path="/whoami", actor="moderator_user")
        assert s_tab2["active_tab"] == 2
        assert s_tab2["total_tabs"] == 3
        assert s_tab2["tab_actor"] == "moderator_user"
        assert "moderator_user" in s_tab2["body_excerpt"]

        # Opening a 4th tab must be rejected cleanly (max 3 tabs)
        with pytest.raises(RuntimeError):
            sess.open_second_tab(path="/whoami")

        # 4) Switch back to Tab 0 WITHOUT reloading — unsaved input value & open modal MUST be 100% intact!
        s_back0 = browser_switch_tab(sess, tab_index=0)
        assert s_back0["active_tab"] == 0
        assert s_back0["total_tabs"] == 3
        assert s_back0["tab_actor"] == "author_user"
        assert state.tab0_render_count == 1, "switch_tab MUST NOT reload Tab 0!"
        assert s_back0["has_active_modal"] is True
        assert sess._page.input_value("#draft-comment") == "[AQA-TEST] Stale Unsaved Reply"
        # Verify Tab 0's author_user cookie was NOT overwritten by Tab 2's isolated moderator_user login
        tab0_cookies = {c["name"]: c["value"] for c in sess._tabs[0]["context"].cookies()}
        assert tab0_cookies.get("aqa_sid") == "author_user"

        # Submit from stale Tab 0 against locked backend record -> triggers 409 conflict as expected
        s_submit = sess.click("css=#submit-stale-btn")
        assert "409:conflict_locked:[AQA-TEST] Stale Unsaved Reply" in s_submit["body_excerpt"]

        # 5) close_tab: never closes Tab 0, closes secondary tabs and returns to Tab 0
        s_protect0 = browser_close_tab(sess, tab_index=0)
        assert s_protect0["active_tab"] == 0
        assert s_protect0["total_tabs"] == 3
        assert not sess._tabs[0]["page"].is_closed()

        s_close2 = browser_close_tab(sess, tab_index=2)
        assert s_close2["active_tab"] == 0
        assert s_close2["total_tabs"] == 2

        s_close_last = browser_close_tab(sess)  # default -1 closes remaining secondary tab 1
        assert s_close_last["active_tab"] == 0
        assert s_close_last["total_tabs"] == 1
        assert not sess._tabs[0]["page"].is_closed()
    finally:
        sess.close()
        srv.shutdown()
        srv.server_close()


def test_persona_prompts_teach_dual_tab_concurrency_and_pluralization() -> None:
    for p in ("flow_walker", "boundary_breaker"):
        txt = PERSONA_PROMPTS[p]
        assert "browser_open_second_tab" in txt
        assert "browser_switch_tab" in txt
        assert "1 Followers" in txt
        assert "1 Commits" in txt


# ---------------------------------------------------------------- 4. Cross-Browser Quick Diff Helper


def test_cross_browser_diff_metrics_and_graceful_missing_engine_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    base_metrics = {
        "images": [
            {"key": "img.card-thumb|/img/a.png", "selector": "img.card-thumb", "src": "/img/a.png", "visible": True, "width": 120},
        ],
        "tab_controls": [
            {"selector": "input#first", "explicit_tabindex": 1},
            {"selector": "input#second", "explicit_tabindex": 2},
        ],
        "style_nodes": [
            {"key": "h1.hero|Welcome", "selector": "h1.hero", "text_align": "left", "font_family": "Inter, sans-serif"},
            {"key": "p.lead|Intro", "selector": "p.lead", "text_align": "left", "font_family": "Inter, sans-serif"},
        ],
        "overflow_px": 0,
    }
    alt_metrics = {
        "images": [
            {"key": "img.card-thumb|/img/a.png", "selector": "img.card-thumb", "src": "/img/a.png", "visible": False, "width": 0},
        ],
        "tab_controls": [
            {"selector": "input#first", "explicit_tabindex": 4},
            {"selector": "input#second", "explicit_tabindex": 1},
        ],
        "style_nodes": [
            {"key": "h1.hero|Welcome", "selector": "h1.hero", "text_align": "left", "font_family": '"Comic Sans MS", cursive'},
            {"key": "p.lead|Intro", "selector": "p.lead", "text_align": "right", "font_family": "Inter, sans-serif"},
        ],
        "overflow_px": 48,
    }
    alt_layout = [
        {
            "kind": "responsive_element_overlap",
            "signature": "responsive_overlap:button.save::label.tag",
            "detail": "button.save overlaps label.tag (62% area collision)",
        }
    ]

    diffs = _diff_cross_browser_metrics(
        base_metrics,
        alt_metrics,
        engine_name="firefox",
        norm_route="/checkout",
        base_layout_anomalies=[],
        alt_layout_anomalies=alt_layout,
    )
    assert len(diffs) >= 5
    assert all(d["category"] == "cross_browser_diff" and d["tier"] == "functional" for d in diffs)
    diff_kinds = {d["kind"] for d in diffs}
    assert "cross_browser_image_visibility" in diff_kinds
    assert "cross_browser_tabindex_discrepancy" in diff_kinds
    assert "cross_browser_font_divergence" in diff_kinds
    assert "cross_browser_text_align_divergence" in diff_kinds
    assert "cross_browser_horizontal_overflow" in diff_kinds
    assert "cross_browser_responsive_element_overlap" in diff_kinds

    # Verify probe_cross_browser_anomalies cleanly skips uninstalled engines without raising
    class _UninstalledLauncher:
        def launch(self, **kwargs: Any) -> Any:
            raise RuntimeError("Executable doesn't exist at /ms-playwright/firefox/firefox")

    class _FakePlaywright:
        firefox = _UninstalledLauncher()
        webkit = _UninstalledLauncher()
        chromium = _UninstalledLauncher()

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    import playwright.sync_api as pw_sync

    monkeypatch.setattr(pw_sync, "sync_playwright", lambda: _FakePlaywright())
    assert probe_cross_browser_anomalies("http://127.0.0.1:9999/checkout", engines=("firefox", "webkit")) == []

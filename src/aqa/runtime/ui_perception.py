"""UI 感知与前端隐性不变量采集工具（零新增第三方依赖，仅依赖标准库 + Playwright + Pillow）。

提供四项核心能力：
1. `ENHANCED_SNAPSHOT_JS`：融合弹窗优先、Shadow DOM / 同源 iframe 递归穿透、canvas/svg/clickable 探测、
   精确几何坐标 `rect` 与 Playwright 语义定位提示 `locator_hint` 的统一只读 DOM 快照脚本；
2. `capture_aria_excerpt`：安全采集 Playwright `aria_snapshot()` 紧凑语义树；
3. `render_som_overlay`：基于 Pillow 在干净截图副本上绘制 Set-of-Mark 编号框并压缩输出 JPEG（不改动原图）；
4. `PassivePageObserver` / `attach_passive_observers` / `collect_dom_anomalies`：
   零侵入监听 pageerror / console / requestfailed / XHR 业务异常，并检测破图、卡死 loading、H5 横向溢出、白屏。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFont

from aqa.runtime.race import _extract_biz_error

_UI_SECRET_KEY_RE = re.compile(
    r"(authorization|cookie|set-cookie|password|passwd|pwd|secret|token|api[-_]?key|x-api-key|access[-_]?key|private[-_]?key|credential|salt|session)$",
    re.IGNORECASE,
)

_BENIGN_CONSOLE_ERROR_RE = re.compile(
    r"(ResizeObserver\s+loop|favicon\.ico)",
    re.IGNORECASE,
)

_ALLOWLISTED_CONSOLE_WARN_RE = re.compile(
    r"(#418|#423|#425|Hydration\s+failed|ErrorBoundary|\[Vue\s+warn\]:\s*Hydration|Unhandled\s+error\s+during\s+execution)",
    re.IGNORECASE,
)

_IGNORED_REQUEST_FAIL_RE = re.compile(r"(ERR_ABORTED|ERR_BLOCKED_BY_CLIENT)", re.IGNORECASE)

_ROUTE_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_ROUTE_HEX_RE = re.compile(r"^[0-9a-f]{24,64}$", re.IGNORECASE)
_ROUTE_ULID_RE = re.compile(r"^(?=.*[0-9])[0-9a-hjkmnp-tv-z]{26}$", re.IGNORECASE)

A11Y_ANOMALY_KINDS: frozenset[str] = frozenset(
    {
        "a11y_low_contrast",
        "a11y_missing_form_label",
        "a11y_missing_img_alt",
        "a11y_ungrouped_check_radio",
    }
)


def classify_anomaly_tier(item: dict[str, Any]) -> str:
    """将 DOM / 布局 / 无障碍哨兵异常划分为 Tier-1 `functional` 与 Tier-2 `a11y` 两档。"""
    explicit = str(item.get("tier") or "").strip().lower()
    if explicit in ("functional", "a11y"):
        return explicit
    kind = str(item.get("kind") or "").strip().lower()
    cat = str(item.get("category") or "").strip().lower()
    if cat == "a11y" or kind.startswith("a11y_") or kind in A11Y_ANOMALY_KINDS:
        return "a11y"
    return "functional"


def _normalize_route_segments(raw_path: str) -> str:
    path_only = (raw_path or "/").split("?", 1)[0].strip() or "/"
    parts = path_only.split("/")
    out: list[str] = []
    for seg in parts:
        if not seg:
            out.append(seg)
        elif seg.isdigit() or _ROUTE_UUID_RE.match(seg) or _ROUTE_HEX_RE.match(seg) or _ROUTE_ULID_RE.match(seg):
            out.append("{id}")
        else:
            out.append(seg)
    norm = "/".join(out)
    if len(norm) > 1:
        norm = norm.rstrip("/")
    return norm or "/"


def normalize_ui_route(url: str) -> str:
    """将页面 URL（含 `/#/...` Hash 路由及动态 ID 段）归一化为稳定路由键，用于异常去重。"""
    raw = str(url or "").strip()
    if not raw:
        return "/"
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        base_path = _normalize_route_segments(parsed.path or "/")
        frag = (parsed.fragment or "").strip()
    else:
        path_part, _, frag_part = raw.partition("#")
        base_path = _normalize_route_segments(path_part or "/")
        frag = frag_part.strip()
    if frag.startswith("/"):
        norm_frag = _normalize_route_segments(frag)
        return f"{'' if base_path == '/' else base_path}/#{norm_frag}"
    return base_path


def _redact_ui_net(value: Any, depth: int = 0) -> Any:
    """脱敏浏览器网络抓包中的敏感字段，保留业务 `code` 字段。"""
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if _UI_SECRET_KEY_RE.search(str(k)) else _redact_ui_net(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_ui_net(v, depth + 1) for v in value[:200]]
    if isinstance(value, str) and len(value) > 4000:
        return value[:4000] + f"…(+{len(value) - 4000} chars)"
    return value


ENHANCED_SNAPSHOT_JS = r"""
(scopeSelector) => {
  const clearIdx = (rootNode) => {
    try {
      if (!rootNode || !rootNode.querySelectorAll) return;
      rootNode.querySelectorAll('[data-aqa-idx]').forEach((el) => el.removeAttribute('data-aqa-idx'));
      rootNode.querySelectorAll('*').forEach((el) => {
        if (el.shadowRoot) clearIdx(el.shadowRoot);
      });
    } catch (_) {}
  };
  clearIdx(document);

  const isVisible = (el, win) => {
    try {
      const w = win || window;
      const st = w.getComputedStyle(el);
      if (!st || st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    } catch (_) {
      return false;
    }
  };

  let root = document;
  if (scopeSelector && typeof scopeSelector === 'string' && scopeSelector.trim()) {
    try {
      const scoped = document.querySelector(scopeSelector.trim());
      if (scoped) root = scoped;
    } catch (_) {}
  }

  const MODAL_SEL = [
    '.el-dialog:not([style*="display: none"])',
    '.el-drawer:not([style*="display: none"])',
    '.ant-modal:not([style*="display: none"])',
    '.ant-drawer:not([style*="display: none"])',
    'mat-dialog-container',
    '[role="dialog"]',
    '.van-popup:not([style*="display: none"])',
    '.modal.show'
  ].join(', ');

  const activeModals = Array.from(document.querySelectorAll(MODAL_SEL)).filter((m) => isVisible(m, window));
  const inMainModal = (el) => activeModals.some((m) => {
    try { return m.contains(el); } catch (_) { return false; }
  });

  const INTERACTIVE_SEL = [
    'a[href]', 'button', 'input:not([type="hidden"])', 'textarea', 'select',
    '[role="button"]', '[role="tab"]', '[role="menuitem"]', '[role="combobox"]',
    '[role="checkbox"]', '[role="switch"]', '[role="link"]',
    '.el-menu-item', '.el-sub-menu__title', '.el-select', '.ant-select',
    '.van-tab', '.van-tabbar-item',
    'canvas', 'svg[role]', '[onclick]'
  ].join(', ');

  const SKIP_POINTER_TAGS = new Set([
    'html', 'body', 'main', 'section', 'article', 'header', 'footer', 'nav', 'aside',
    'form', 'table', 'thead', 'tbody', 'tr', 'ul', 'ol', 'dl', 'iframe', 'script', 'style'
  ]);

  const getLabel = (el, doc) => {
    try {
      const d = doc || document;
      if (el.id && typeof CSS !== 'undefined' && CSS.escape) {
        const lb = d.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lb) return (lb.innerText || lb.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
      }
      const item = el.closest('label, .el-form-item, .ant-form-item, .van-field, .form-group, mat-form-field, .mat-mdc-form-field');
      if (item) {
        const lbl = item.querySelector('label, mat-label, .el-form-item__label, .ant-form-item-label, .van-field__label');
        if (lbl) return (lbl.innerText || lbl.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
      }
    } catch (_) {}
    return '';
  };

  const buildLocatorHint = (info) => {
    let hint = '';
    if (info.data_testid) hint = `get_by_test_id("${info.data_testid}")`;
    else if (info.label && ['input', 'textarea', 'select'].includes(info.tag)) hint = `get_by_label("${info.label}")`;
    else if (info.placeholder) hint = `get_by_placeholder("${info.placeholder}")`;
    else if ((info.tag === 'button' || info.role === 'button') && info.text) hint = `get_by_role("button", name="${info.text}")`;
    else if ((info.tag === 'a' || info.role === 'link') && info.text) hint = `get_by_role("link", name="${info.text}")`;
    else if (info.role === 'tab' && info.text) hint = `get_by_role("tab", name="${info.text}")`;
    else if (info.aria_label) hint = `get_by_label("${info.aria_label}")`;
    else if (info.id) hint = `locator("#${info.id}")`;
    else if (info.text) hint = `get_by_text("${info.text}")`;
    else if (info.name) hint = `locator('[name="${info.name}"]')`;
    else hint = `locator("${info.tag}")`;
    return info.in_iframe ? `frame_locator("iframe").${hint}` : hint;
  };

  const seen = new Set();
  const collected = [];
  const MAX_RAW = 600;

  const isCompactPointerLeaf = (el, win) => {
    const tag = (el.tagName || '').toLowerCase();
    if (SKIP_POINTER_TAGS.has(tag)) return false;
    if (el.children && el.children.length > 2) return false;
    try {
      const st = (win || window).getComputedStyle(el);
      if (!st || st.cursor !== 'pointer') return false;
      const r = el.getBoundingClientRect();
      if (r.width <= 4 || r.height <= 4 || r.width > 520 || r.height > 140) return false;
      const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
      if (!txt && !el.querySelector('svg, img, i')) return false;
      if (txt.length > 80) return false;
      return true;
    } catch (_) {
      return false;
    }
  };

  const collectTree = (container, doc, win, inIframe, inheritedModal, ox, oy, depth) => {
    if (!container || depth > 8 || collected.length >= MAX_RAW) return;
    let localModals = [];
    if (container === doc) {
      try {
        localModals = Array.from(doc.querySelectorAll(MODAL_SEL)).filter((m) => isVisible(m, win));
      } catch (_) {}
    }
    const isInModal = (el) => {
      if (inheritedModal) return true;
      if (!inIframe && inMainModal(el)) return true;
      return localModals.some((m) => {
        try { return m.contains(el); } catch (_) { return false; }
      });
    };

    const allNodes = container.querySelectorAll ? container.querySelectorAll('*') : [];
    for (const el of allNodes) {
      if (collected.length >= MAX_RAW) break;
      const tag = (el.tagName || '').toLowerCase();

      if (tag === 'iframe') {
        if (isVisible(el, win)) {
          try {
            const subDoc = el.contentDocument;
            const subWin = el.contentWindow;
            if (subDoc && subDoc.body) {
              const ir = el.getBoundingClientRect();
              collectTree(
                subDoc,
                subDoc,
                subWin || win,
                true,
                isInModal(el),
                ox + ir.left,
                oy + ir.top,
                depth + 1
              );
            }
          } catch (_) {
            // 跨域 iframe 静默跳过
          }
        }
        continue;
      }

      let matched = false;
      try {
        if (el.matches && el.matches(INTERACTIVE_SEL)) {
          if (tag === 'canvas') {
            const cr = el.getBoundingClientRect();
            matched = cr.width > 10 && cr.height > 10 && isVisible(el, win);
          } else {
            matched = isVisible(el, win);
          }
        } else if (isVisible(el, win) && isCompactPointerLeaf(el, win)) {
          // 跳过已处于已采集可交互祖先内部的纯文本子节点，防止重复计数
          const interactiveParent = el.parentElement && el.parentElement.closest
            ? el.parentElement.closest('a[href], button, [role="button"], [role="tab"], [role="menuitem"], .el-menu-item')
            : null;
          if (!interactiveParent) matched = true;
        }
      } catch (_) {}

      if (matched && !seen.has(el)) {
        seen.add(el);
        const r = el.getBoundingClientRect();
        collected.push({
          el,
          doc,
          in_modal: isInModal(el),
          in_iframe: inIframe,
          rect: {
            x: Math.round(r.left + ox),
            y: Math.round(r.top + oy),
            w: Math.round(r.width),
            h: Math.round(r.height),
          },
        });
      }

      if (el.shadowRoot) {
        collectTree(el.shadowRoot, doc, win, inIframe, isInModal(el), ox, oy, depth + 1);
      }
    }
  };

  collectTree(root, document, window, false, false, 0, 0, 0);

  const ordered = [
    ...collected.filter((item) => item.in_modal),
    ...collected.filter((item) => !item.in_modal),
  ];

  const MAX_COLLECT = 350;
  const elements = [];
  let idx = 0;
  for (const item of ordered) {
    if (idx >= MAX_COLLECT) break;
    const el = item.el;
    if (!item.in_iframe) {
      try { el.setAttribute('data-aqa-idx', String(idx)); } catch (_) {}
    }
    const tag = (el.tagName || '').toLowerCase();
    const role = el.getAttribute ? (el.getAttribute('role') || '') : '';
    const text = (el.innerText || el.textContent || (el.getAttribute && el.getAttribute('aria-label')) || '')
      .replace(/\s+/g, ' ').trim().slice(0, 80);
    const aria_label = (el.getAttribute ? (el.getAttribute('aria-label') || '') : '').trim().slice(0, 60);
    const placeholder = (el.getAttribute ? (el.getAttribute('placeholder') || '') : '').trim().slice(0, 50);
    const data_testid = (el.getAttribute ? (el.getAttribute('data-testid') || el.getAttribute('data-test') || '') : '').trim().slice(0, 60);
    const id = (el.id || '').trim().slice(0, 50);
    const name = (el.getAttribute ? (el.getAttribute('name') || '') : '').trim().slice(0, 50);
    const inputType = (el.getAttribute ? (el.getAttribute('type') || '') : '').trim();
    const href = (el.getAttribute ? (el.getAttribute('href') || '') : '').slice(0, 100);
    const label = ['input', 'textarea', 'select'].includes(tag) ? getLabel(el, item.doc) : '';
    const disabled = Boolean(el.disabled || (el.getAttribute && el.getAttribute('aria-disabled') === 'true'));
    const info = {
      idx,
      in_modal: item.in_modal,
      in_iframe: item.in_iframe,
      tag,
      role,
      type: inputType,
      text,
      label,
      placeholder,
      aria_label,
      data_testid,
      id,
      name,
      href,
      disabled,
      rect: item.rect,
    };
    info.locator_hint = buildLocatorHint(info);
    elements.push(info);
    idx += 1;
  }

  const headings = Array.from(root.querySelectorAll('h1, h2, h3, .el-page-header__content, .el-dialog__title, .ant-modal-title, .van-nav-bar__title'))
    .filter((e) => isVisible(e, window))
    .map((e) => (e.innerText || '').replace(/\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 15);

  const toasts_and_alerts = Array.from(document.querySelectorAll(
    '.el-message, .el-notification, .el-alert, .ant-message, .ant-notification, .ant-alert, [role="alert"], .van-toast, .van-notify, .mat-mdc-snack-bar-container, simple-snack-bar'
  ))
    .filter((e) => isVisible(e, window))
    .map((e) => (e.innerText || '').replace(/\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 15);

  const form_errors = Array.from(document.querySelectorAll(
    '.el-form-item__error, .ant-form-item-explain-error, .van-field__error-message, .invalid-feedback, [aria-invalid="true"]'
  ))
    .filter((e) => isVisible(e, window))
    .map((e) => (e.innerText || e.getAttribute('aria-errormessage') || '').replace(/\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 20);

  const tables_summary = Array.from(root.querySelectorAll('table, .el-table, .ant-table'))
    .filter((e) => isVisible(e, window))
    .slice(0, 6)
    .map((tbl) => {
      const headers = Array.from(tbl.querySelectorAll('thead th, .el-table__header th'))
        .map((th) => (th.innerText || '').replace(/\s+/g, ' ').trim())
        .filter(Boolean)
        .slice(0, 20);
      const row_count = tbl.querySelectorAll('tbody tr, .el-table__body tr').length;
      return { headers, row_count };
    });

  const textSource = root === document ? (document.body ? document.body.innerText : '') : (root.innerText || '');
  const bodyText = textSource.replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim().slice(0, 6000);

  return {
    title: document.title || '',
    url: location.href,
    has_active_modal: activeModals.length > 0,
    total_interactive_elements: ordered.length,
    headings,
    toasts_and_alerts,
    form_errors,
    tables_summary,
    elements,
    bodyText,
  };
}
"""


_PASSIVE_INIT_JS = r"""
(() => {
  if (window.__aqaPassiveInstalled) return;
  window.__aqaPassiveInstalled = true;
  window.__aqaInFlight = 0;

  const inc = () => { window.__aqaInFlight = (window.__aqaInFlight || 0) + 1; };
  const dec = () => { window.__aqaInFlight = Math.max(0, (window.__aqaInFlight || 0) - 1); };

  if (typeof window.fetch === 'function') {
    const origFetch = window.fetch;
    window.fetch = function (...args) {
      inc();
      try {
        const p = origFetch.apply(this, args);
        return Promise.resolve(p).finally(dec);
      } catch (err) {
        dec();
        throw err;
      }
    };
  }

  if (typeof window.XMLHttpRequest === 'function' && window.XMLHttpRequest.prototype) {
    const origSend = window.XMLHttpRequest.prototype.send;
    window.XMLHttpRequest.prototype.send = function (...args) {
      let done = false;
      const finish = () => {
        if (!done) {
          done = true;
          dec();
        }
      };
      inc();
      try {
        this.addEventListener('loadend', finish, { once: true });
        this.addEventListener('error', finish, { once: true });
        this.addEventListener('abort', finish, { once: true });
        return origSend.apply(this, args);
      } catch (err) {
        finish();
        throw err;
      }
    };
  }

  const SPIN_SEL = '.el-loading-mask, .ant-spin-spinning, .van-loading';
  const markSpinners = () => {
    try {
      const now = String(Date.now());
      const nodes = document.querySelectorAll(SPIN_SEL);
      for (const el of nodes) {
        const st = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        const vis = st && st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0' && r.width > 1 && r.height > 1;
        if (vis) {
          if (!el.getAttribute('data-aqa-spin-since')) {
            el.setAttribute('data-aqa-spin-since', now);
          }
        } else if (el.hasAttribute('data-aqa-spin-since')) {
          el.removeAttribute('data-aqa-spin-since');
        }
      }
    } catch (_) {}
  };

  const startObserver = () => {
    markSpinners();
    try {
      const obs = new MutationObserver(markSpinners);
      if (document.documentElement) {
        obs.observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'style'] });
      }
    } catch (_) {}
    window.setInterval(markSpinners, 1000);
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startObserver, { once: true });
  } else {
    startObserver();
  }
})();
"""


_DOM_ANOMALIES_JS = r"""
(isH5) => {
  const anomalies = [];
  const href = String(location.href || '');
  const stripAllWs = (s) => String(s || '').replace(/[\s\u00a0\u200b\u200c\u200d\ufeff]+/g, '');
  const TRAP_CLASS_RE = /(?:^|\s)(?:ays-ignore|sr-only|visually-hidden|cdk-visually-hidden|screen-reader-only)(?:\s|$)/i;

  const hasTrapClass = (el) => {
    const cls = typeof el.className === 'string' ? el.className : '';
    if (!cls) return false;
    return (
      TRAP_CLASS_RE.test(cls) ||
      cls.includes('ays-ignore') ||
      cls.includes('sr-only') ||
      cls.includes('visually-hidden')
    );
  };

  const isInvisibleOrTrap = (el) => {
    try {
      if (!el) return true;
      if (el.matches && el.matches('input[tabindex="-1"]')) return true;
      let cur = el;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 5) {
        if (hasTrapClass(cur)) return true;
        const st = window.getComputedStyle(cur);
        if (!st || st.display === 'none' || st.visibility === 'hidden') return true;
        if (st.opacity === '0' || parseFloat(st.opacity || '1') <= 0.01) return true;
        if (depth === 0 && st.pointerEvents === 'none') return true;
        cur = cur.parentElement;
        depth += 1;
      }
      return false;
    } catch (_) {
      return true;
    }
  };

  const isVisible = (el) => {
    try {
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    } catch (_) {
      return false;
    }
  };

  const isRenderedInChain = (el) => {
    try {
      if (!isVisible(el)) return false;
      let cur = el.parentElement;
      let depth = 0;
      while (cur && cur !== document.body && cur.nodeType === 1 && depth < 8) {
        const st = window.getComputedStyle(cur);
        if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
        cur = cur.parentElement;
        depth += 1;
      }
      return true;
    } catch (_) {
      return false;
    }
  };

  const buildSelector = (el) => {
    try {
      if (!el || !el.tagName) return 'unknown';
      const tag = el.tagName.toLowerCase();
      if (el.id) return `${tag}#${String(el.id).trim().slice(0, 40)}`;
      const testId = el.getAttribute && (el.getAttribute('data-testid') || el.getAttribute('data-test'));
      if (testId) return `${tag}[data-testid="${String(testId).trim().slice(0, 40)}"]`;
      const name = el.getAttribute && el.getAttribute('name');
      if (name) return `${tag}[name="${String(name).trim().slice(0, 40)}"]`;
      const cls = (typeof el.className === 'string' ? el.className : '')
        .trim()
        .split(/\s+/)
        .filter((c) => c && !c.startsWith('ng-') && !c.startsWith('svelte-'))
        .slice(0, 2);
      if (cls.length) return `${tag}.${cls.join('.')}`.slice(0, 72);
      return tag;
    } catch (_) {
      return 'unknown';
    }
  };

  // 1a. broken_image (broken_asset, Tier-1 functional) & missing img alt (a11y, Tier-2)
  try {
    const CARD_SEMANTIC_SEL = 'article, li, tr, a[href], [class*="card"], [class*="item"], [class*="product"], [class*="tile"], [class*="col"], [class*="cell"], [class*="entry"]';
    const OVERLAY_SKIP_SEL = '[role="dialog"], .modal, .dropdown-menu, [class*="dropdown"], [class*="tooltip"], [class*="popover"], [class*="carousel"], [class*="offcanvas"]';
    const STOP_ANCESTOR_TAGS = new Set(['BODY', 'HTML', 'MAIN', 'HEADER', 'FOOTER', 'NAV']);

    const detectHiddenCardImgReason = (img, cardEl) => {
      let cur = img;
      while (cur && cur !== cardEl && cur.nodeType === 1) {
        if (cur.classList && (cur.classList.contains('d-none') || cur.classList.contains('hidden') || cur.classList.contains('invisible'))) {
          return 'class:d-none';
        }
        const st = window.getComputedStyle(cur);
        if (st) {
          if (st.display === 'none') return 'display:none';
          if (st.visibility === 'hidden') return 'visibility:hidden';
          if (parseFloat(st.opacity || '1') === 0) return 'opacity:0';
        }
        cur = cur.parentElement;
      }
      return '';
    };

    const imgs = Array.from(document.querySelectorAll('img'));
    let brokenCount = 0;
    let missingAltCount = 0;
    for (const img of imgs) {
      const st = window.getComputedStyle(img);
      const styleVis = st && st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0;
      const src = (img.getAttribute('src') || '').trim();
      const isSpacerGif = src.startsWith('data:image/gif;base64,R0lGOD');

      if (styleVis && isRenderedInChain(img)) {
        if (brokenCount < 6 && src && !isSpacerGif) {
          if (img.complete && img.naturalWidth === 0) {
            brokenCount += 1;
            const sel = buildSelector(img);
            anomalies.push({
              kind: 'broken_image',
              category: 'broken_asset',
              tier: 'functional',
              selector: sel,
              src: src.slice(0, 300),
              alt: (img.getAttribute('alt') || '').slice(0, 80),
              signature: `broken_image:${src.slice(0, 160)}`,
              detail: `Broken image (naturalWidth=0) on ${sel}: src="${src.slice(0, 180)}"`,
            });
          }
        }
        if (missingAltCount < 6 && isVisible(img)) {
          const role = (img.getAttribute('role') || '').toLowerCase();
          const ariaHidden = img.getAttribute('aria-hidden') === 'true';
          if (!img.hasAttribute('alt') && role !== 'presentation' && role !== 'none' && !ariaHidden) {
            missingAltCount += 1;
            const sel = buildSelector(img);
            const sigSrc = src ? src.slice(0, 120) : sel;
            anomalies.push({
              kind: 'a11y_missing_img_alt',
              category: 'a11y',
              tier: 'a11y',
              selector: sel,
              src: src.slice(0, 200),
              signature: `a11y_missing_img_alt:${sigSrc}`,
              detail: `Visible <img> lacks alt attribute (${sel}, src="${src.slice(0, 120)}")`,
            });
          }
        }
      } else if (
        brokenCount < 6 &&
        !isSpacerGif &&
        img.getAttribute('aria-hidden') !== 'true' &&
        img.getAttribute('width') !== '1' &&
        img.getAttribute('height') !== '1'
      ) {
        // Detect <img> inside a visible card/item container unexpectedly hidden via CSS (display:none / visibility:hidden / d-none)
        // when sibling cards in the same list/grid render visible <img>s.
        const inOverlay = img.closest && img.closest(OVERLAY_SKIP_SEL);
        if (inOverlay && !isRenderedInChain(inOverlay)) continue;

        let cand = img.parentElement;
        let depth = 0;
        while (cand && cand.nodeType === 1 && !STOP_ANCESTOR_TAGS.has(cand.tagName) && depth < 5) {
          if (isRenderedInChain(cand)) {
            // If this card/item already displays another visible <img> (e.g. light/dark or responsive picture swap), stop.
            const hasOwnVisImg = Array.from(cand.querySelectorAll('img')).some((o) => o !== img && isRenderedInChain(o));
            if (hasOwnVisImg) break;

            const listParent = cand.parentElement;
            if (listParent && !STOP_ANCESTOR_TAGS.has(listParent.tagName === 'HTML' ? 'HTML' : '')) {
              const sibs = Array.from(listParent.children).filter(
                (c) => c !== cand && c.tagName === cand.tagName && isRenderedInChain(c)
              );
              if (sibs.length >= 1) {
                const candClasses = (typeof cand.className === 'string' ? cand.className : '')
                  .trim()
                  .split(/\s+/)
                  .filter(Boolean);
                const sharesCardSemantics =
                  (cand.matches && cand.matches(CARD_SEMANTIC_SEL)) ||
                  Boolean(img.closest && img.closest(CARD_SEMANTIC_SEL) && cand.contains(img.closest(CARD_SEMANTIC_SEL))) ||
                  (candClasses.length > 0 &&
                    sibs.some((s) => candClasses.some((cls) => s.classList && s.classList.contains(cls))));
                const sibRendersVisibleImg =
                  sharesCardSemantics &&
                  sibs.some((s) => Array.from(s.querySelectorAll('img')).some((si) => isRenderedInChain(si)));
                if (sibRendersVisibleImg) {
                  const reason = detectHiddenCardImgReason(img, cand) || 'css-hidden';
                  brokenCount += 1;
                  const sel = buildSelector(img);
                  const sigKey = src ? src.slice(0, 140) : `${buildSelector(cand)}>${sel}`;
                  anomalies.push({
                    kind: 'broken_image',
                    category: 'broken_asset',
                    tier: 'functional',
                    hidden_in_card: true,
                    hidden_reason: reason,
                    selector: sel,
                    src: src.slice(0, 300),
                    alt: (img.getAttribute('alt') || '').slice(0, 80),
                    signature: `broken_image:hidden:${sigKey}`,
                    detail: `Image inside visible card/item (${buildSelector(cand)}) is unexpectedly hidden via CSS (${reason}) on ${sel}${src ? ': src="' + src.slice(0, 150) + '"' : ''} while sibling cards render visible images`,
                  });
                  break;
                }
              }
            }
          }
          cand = cand.parentElement;
          depth += 1;
        }
      }
    }
  } catch (_) {}

  // 1b. empty_interactive_control (empty_control, Tier-1 functional)
  try {
    const resolveLabelledBy = (el) => {
      const ids = (el.getAttribute && el.getAttribute('aria-labelledby') || '').trim();
      if (!ids) return '';
      return ids.split(/\s+/).map((id) => {
        const ref = document.getElementById(id);
        return ref ? (ref.innerText || ref.textContent || '') : '';
      }).filter((t) => stripAllWs(t) !== '').join(' ').trim();
    };

    const controls = Array.from(
      document.querySelectorAll('button, a, [role="button"], input[type="submit"], input[type="button"]')
    );
    let emptyCtrlCount = 0;
    for (const el of controls) {
      if (emptyCtrlCount >= 6) break;
      if (!isVisible(el) || isInvisibleOrTrap(el)) continue;
      if (el.getAttribute('aria-hidden') === 'true') continue;
      const tag = el.tagName.toLowerCase();
      if (tag === 'a' && !el.hasAttribute('href') && !el.hasAttribute('onclick') && (el.getAttribute('role') || '') !== 'button') {
        continue;
      }
      const r = el.getBoundingClientRect();
      if (r.width < 4 || r.height < 4) continue;

      const rawText = tag === 'input'
        ? (el.getAttribute('value') || el.value || '')
        : (el.innerText || el.textContent || '');
      if (stripAllWs(rawText) !== '') continue;

      const ariaLabel = stripAllWs(el.getAttribute('aria-label') || '');
      const labelledBy = stripAllWs(resolveLabelledBy(el));
      const titleAttr = stripAllWs(el.getAttribute('title') || '');
      const altAttr = stripAllWs(el.getAttribute('alt') || '');
      if (ariaLabel || labelledBy || titleAttr || altAttr) continue;

      let childAltOrAria = false;
      const subNodes = el.querySelectorAll('img[alt], svg[aria-label], svg title, [aria-label], [title]');
      for (const sub of subNodes) {
        const sAlt = stripAllWs(
          sub.getAttribute && (sub.getAttribute('alt') || sub.getAttribute('aria-label') || sub.getAttribute('title')) || ''
        );
        const sTxt = sub.tagName && sub.tagName.toLowerCase() === 'title' ? stripAllWs(sub.textContent || '') : '';
        if (sAlt || sTxt) {
          childAltOrAria = true;
          break;
        }
      }
      if (childAltOrAria) continue;

      emptyCtrlCount += 1;
      const sel = buildSelector(el);
      const hrefAttr = tag === 'a' ? (el.getAttribute('href') || '').slice(0, 80) : '';
      const sig = `empty_ctrl:${sel}:${hrefAttr}`;
      anomalies.push({
        kind: 'empty_interactive_control',
        category: 'empty_control',
        tier: 'functional',
        selector: sel,
        href: hrefAttr,
        signature: sig,
        detail: `Empty interactive <${tag}> (${sel}${hrefAttr ? ' href="' + hrefAttr + '"' : ''}) has no visible text, aria-label, title, or icon alt`,
      });
    }
  } catch (_) {}

  // 1c. dirty rendered runtime/template placeholders, raw i18n keys & <select><option> leaks (Tier-1 functional)
  try {
    const titleStr = (document.title || '').trim();
    const h1El = document.querySelector('h1');
    const h1Str = h1El ? (h1El.innerText || h1El.textContent || '').trim() : '';
    const is404Page = /\b404\b|page\s+not\s+found/i.test(`${titleStr} ${h1Str}`) || /^not\s+found$/i.test(h1Str);

    const FILE_EXT_TAIL_RE = /\.(?:pdf|png|jpe?g|gif|svg|webp|ico|json|ya?ml|xml|csv|txt|md|html?|js|mjs|ts|css|py|go|java|zip|tar|gz|log)$/i;
    const I18N_KEY_RE = /\b(?:form|locale|i18n|translation)\.[A-Za-z0-9_.-]{2,}\b/;
    const LEAK_PATTERNS = [
      { name: 'undefined', re: /\bundefined\b/ },
      { name: 'NaN', re: /\bNaN\b/ },
      { name: '[object Object]', re: /\[object\s+Object\]/i },
      { name: 'Error code', re: /\bErr+or\s*\d{2,4}\b/i },
      { name: 'Missing value', re: /\bMissing\s+value\b/i },
      { name: 'i18n_key_leak', re: I18N_KEY_RE, guard: (tok) => !FILE_EXT_TAIL_RE.test(tok) },
    ];
    const NOT_FOUND_CELL_RE = /\b[A-Z][a-z]+(?:\s+[A-Za-z]+){0,2}\s+not\s+found\b/;
    const SKIP_TEXT_PARENTS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'CODE', 'PRE', 'OPTION']);

    const matchLeakPattern = (text) => {
      for (const pat of LEAK_PATTERNS) {
        const m = text.match(pat.re);
        if (m && (!pat.guard || pat.guard(m[0]))) {
          return { rule: pat.name, token: m[0] };
        }
      }
      return null;
    };

    const seenLeakSigs = new Set();
    let leakCount = 0;

    if (document.body && typeof document.createTreeWalker === 'function') {
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      let node;
      let visitedText = 0;
      while ((node = walker.nextNode()) && visitedText < 1200 && leakCount < 8) {
        const raw = (node.nodeValue || '').replace(/\s+/g, ' ').trim();
        if (!raw || raw.length > 400) continue;
        const parent = node.parentElement;
        if (!parent || SKIP_TEXT_PARENTS.has(parent.tagName)) continue;
        if (parent.closest && parent.closest('script, style, noscript, template, code, pre')) continue;
        visitedText += 1;
        if (!isVisible(parent)) continue;

        let matchedRule = null;
        let matchedToken = '';
        const hit = matchLeakPattern(raw);
        if (hit) {
          matchedRule = hit.rule;
          matchedToken = hit.token;
        }
        if (!matchedRule && !is404Page && raw.length <= 90) {
          const mNf = raw.match(NOT_FOUND_CELL_RE);
          if (mNf && !/^page\s+not\s+found$/i.test(mNf[0]) && !/^results?\s+not\s+found$/i.test(mNf[0])) {
            matchedRule = 'entity_not_found_value';
            matchedToken = mNf[0];
          }
        }
        if (matchedRule) {
          const sel = buildSelector(parent);
          const sig = `dirty_placeholder:${matchedRule}:${sel}:${matchedToken.slice(0, 40)}`;
          if (!seenLeakSigs.has(sig)) {
            seenLeakSigs.add(sig);
            leakCount += 1;
            anomalies.push({
              kind: 'dirty_placeholder',
              category: 'runtime_placeholder',
              tier: 'functional',
              pattern: matchedRule,
              selector: sel,
              snippet: raw.slice(0, 120),
              signature: sig,
              detail: `Rendered runtime/error placeholder "${matchedToken}" in ${sel}: "${raw.slice(0, 100)}"`,
            });
          }
        }
      }
    }

    // Check visible <input>/<textarea> rendered .value & placeholder for leaked placeholders / raw i18n keys
    const valInputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="password"]), textarea'));
    for (const inp of valInputs) {
      if (leakCount >= 8) break;
      if (!isVisible(inp) || isInvisibleOrTrap(inp)) continue;
      const val = String(inp.value || '').replace(/\s+/g, ' ').trim();
      const phVal = String(inp.getAttribute('placeholder') || '').replace(/\s+/g, ' ').trim();
      for (const [srcKind, candidateStr] of [['value', val], ['placeholder', phVal]]) {
        if (!candidateStr || leakCount >= 8) continue;
        let matchedToken = '';
        const hit = matchLeakPattern(candidateStr);
        if (hit) {
          matchedToken = hit.token;
        } else if (srcKind === 'value' && !is404Page && candidateStr.length <= 90) {
          const mNf = candidateStr.match(NOT_FOUND_CELL_RE);
          if (mNf) matchedToken = mNf[0];
        }
        if (matchedToken) {
          const sel = buildSelector(inp);
          const sig = `dirty_input_${srcKind}:${sel}:${matchedToken.slice(0, 40)}`;
          if (!seenLeakSigs.has(sig)) {
            seenLeakSigs.add(sig);
            leakCount += 1;
            anomalies.push({
              kind: 'dirty_placeholder',
              category: 'runtime_placeholder',
              tier: 'functional',
              pattern: srcKind === 'placeholder' ? 'placeholder_attr_leak' : 'input_value_leak',
              selector: sel,
              snippet: candidateStr.slice(0, 120),
              signature: sig,
              detail: `Form field ${sel} contains leaked ${srcKind} "${candidateStr.slice(0, 80)}"`,
            });
          }
        }
      }
    }

    // Check visible <select> <option> elements for error labels, leaked i18n keys, or empty value="" paired with non-prompt text
    const PROMPT_OPT_RE = /^(?:--+|—+|\.\.\.|all\b|any\b|none\b|default\b|select\b|choose\b|pick\b|please\s+select|filter\b|sort\b|no\s+filter|请选择|全部|不限|无)/i;
    const OPT_ERR_RE = /\b(?:undefined|NaN|Err+or(?:\s*\d{2,4})?|Missing\s+value)\b|\[object\s+Object\]/i;
    const selects = Array.from(document.querySelectorAll('select'));
    let optIssueCount = 0;
    for (const selEl of selects) {
      if (optIssueCount >= 6) break;
      if (!isVisible(selEl) || isInvisibleOrTrap(selEl)) continue;
      const selDesc = buildSelector(selEl);
      const opts = Array.from(selEl.options || []);
      const siblingsWithValue = opts.filter((o) => ((o.getAttribute('value') ?? o.value) || '').trim() !== '').length;
      for (let idx = 0; idx < opts.length; idx += 1) {
        if (optIssueCount >= 6) break;
        const opt = opts[idx];
        const label = (opt.text || opt.textContent || '').replace(/\s+/g, ' ').trim();
        const hasValAttr = opt.hasAttribute('value');
        const rawVal = hasValAttr ? (opt.getAttribute('value') || '').trim() : label;

        const i18nOptMatch = label.match(I18N_KEY_RE);
        const validI18nOpt = i18nOptMatch && !FILE_EXT_TAIL_RE.test(i18nOptMatch[0]) ? i18nOptMatch : null;
        const errMatch = label.match(OPT_ERR_RE) || validI18nOpt || (!is404Page ? label.match(NOT_FOUND_CELL_RE) : null);
        if (errMatch) {
          optIssueCount += 1;
          const sig = `dirty_option_err:${selDesc}:${label.slice(0, 50)}`;
          anomalies.push({
            kind: 'dirty_select_option',
            category: 'runtime_placeholder',
            tier: 'functional',
            selector: selDesc,
            option_text: label.slice(0, 100),
            option_value: rawVal.slice(0, 60),
            signature: sig,
            detail: `<select> (${selDesc}) contains error/placeholder <option value="${rawVal.slice(0, 40)}">${label.slice(0, 80)}</option>`,
          });
          continue;
        }

        if (
          hasValAttr &&
          rawVal === '' &&
          !opt.disabled &&
          label.length > 0 &&
          !PROMPT_OPT_RE.test(label) &&
          siblingsWithValue >= 1 &&
          (idx > 0 || selEl.required)
        ) {
          optIssueCount += 1;
          const sig = `dirty_option_empty_val:${selDesc}:${label.slice(0, 50)}`;
          anomalies.push({
            kind: 'dirty_select_option',
            category: 'runtime_placeholder',
            tier: 'functional',
            selector: selDesc,
            option_text: label.slice(0, 100),
            option_value: '',
            signature: sig,
            detail: `<select> (${selDesc}) <option> "${label.slice(0, 80)}" has empty value="" despite non-prompt label`,
          });
        }
      }
    }
  } catch (_) {}

  // 1d. Lightweight WCAG / A11y audit (Tier-2 a11y): missing form labels, ungrouped checkbox/radio filters, contrast < 4.5
  try {
    const hasAccessibleLabel = (el) => {
      const ariaL = (el.getAttribute('aria-label') || '').trim();
      if (ariaL) return true;
      const ariaLb = (el.getAttribute('aria-labelledby') || '').trim();
      if (ariaLb) {
        const txt = ariaLb.split(/\s+/).map((id) => {
          const n = document.getElementById(id);
          return n ? (n.innerText || n.textContent || '').trim() : '';
        }).filter(Boolean).join(' ');
        if (txt) return true;
      }
      if (el.labels && el.labels.length > 0) {
        for (const lb of Array.from(el.labels)) {
          if ((lb.innerText || lb.textContent || '').trim()) return true;
        }
      }
      if (el.id && typeof CSS !== 'undefined' && CSS.escape) {
        const lb = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lb && (lb.innerText || lb.textContent || '').trim()) return true;
      }
      const wrapLb = el.closest && el.closest('label');
      if (wrapLb && (wrapLb.innerText || wrapLb.textContent || '').trim()) return true;
      return false;
    };

    const formFields = Array.from(document.querySelectorAll('input, select, textarea'));
    let unlabeledCount = 0;
    const SKIP_INPUT_TYPES = new Set(['hidden', 'submit', 'button', 'reset', 'image']);
    for (const el of formFields) {
      if (unlabeledCount >= 6) break;
      if (!isVisible(el) || isInvisibleOrTrap(el)) continue;
      if (el.getAttribute('aria-hidden') === 'true') continue;
      const tag = el.tagName.toLowerCase();
      const itype = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
      if (tag === 'input' && SKIP_INPUT_TYPES.has(itype)) continue;
      if (!hasAccessibleLabel(el)) {
        unlabeledCount += 1;
        const sel = buildSelector(el);
        const ph = (el.getAttribute('placeholder') || '').trim().slice(0, 40);
        anomalies.push({
          kind: 'a11y_missing_form_label',
          category: 'a11y',
          tier: 'a11y',
          selector: sel,
          placeholder: ph,
          signature: `a11y_missing_form_label:${sel}:${ph}`,
          detail: `Form control ${sel}${ph ? ' (placeholder="' + ph + '")' : ''} lacks associated <label>, aria-label, or aria-labelledby`,
        });
      }
    }

    // Filter/form checkbox or radio groups lacking <fieldset> or role="group"/"radiogroup"
    const checkRadios = Array.from(document.querySelectorAll('input[type="checkbox"], input[type="radio"]')).filter(
      (el) => isVisible(el) && !isInvisibleOrTrap(el)
    );
    const ungroupedBuckets = new Map();
    for (const cr of checkRadios) {
      if (cr.closest('fieldset, [role="group"], [role="radiogroup"]')) continue;
      const groupContainer = cr.closest('ul, ol, section, form, [class*="filter"], [class*="facet"], [class*="group"]')
        || (cr.parentElement && cr.parentElement.parentElement)
        || cr.parentElement;
      if (!groupContainer) continue;
      const key = groupContainer;
      if (!ungroupedBuckets.has(key)) ungroupedBuckets.set(key, []);
      ungroupedBuckets.get(key).push(cr);
    }
    let ungroupedReported = 0;
    for (const [containerEl, items] of ungroupedBuckets.entries()) {
      if (ungroupedReported >= 3) break;
      if (items.length < 2) continue;
      ungroupedReported += 1;
      const cSel = buildSelector(containerEl);
      const itype = (items[0].getAttribute('type') || 'checkbox').toLowerCase();
      anomalies.push({
        kind: 'a11y_ungrouped_check_radio',
        category: 'a11y',
        tier: 'a11y',
        selector: cSel,
        count: items.length,
        signature: `a11y_ungrouped:${itype}:${cSel}`,
        detail: `${items.length} ${itype} controls inside ${cSel} lack semantic <fieldset>/<legend> or role="group" grouping`,
      });
    }

    // WCAG 2.1 sRGB relative luminance contrast < 4.5 on visible links, labels, buttons, tabs, step labels & table headers (capped at top 5 worst)
    const parseColor = (raw) => {
      if (!raw) return null;
      const m = raw.match(/rgba?\(\s*([\d.]+)\s*[, ]\s*([\d.]+)\s*[, ]\s*([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)/i);
      if (!m) return null;
      return {
        r: Math.min(255, Math.max(0, Number(m[1]))),
        g: Math.min(255, Math.max(0, Number(m[2]))),
        b: Math.min(255, Math.max(0, Number(m[3]))),
        a: m[4] === undefined ? 1 : Math.min(1, Math.max(0, Number(m[4]))),
      };
    };
    const compositeOver = (fg, bg) => {
      const a = fg.a;
      return {
        r: fg.r * a + bg.r * (1 - a),
        g: fg.g * a + bg.g * (1 - a),
        b: fg.b * a + bg.b * (1 - a),
        a: 1,
      };
    };
    const toHex = (c) => '#' + [c.r, c.g, c.b].map((v) => Math.round(v).toString(16).padStart(2, '0')).join('');
    const srgbChan = (c255) => {
      const s = c255 / 255;
      return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    const relLum = (rgb) => 0.2126 * srgbChan(rgb.r) + 0.7152 * srgbChan(rgb.g) + 0.0722 * srgbChan(rgb.b);
    const contrastRatio = (c1, c2) => {
      const l1 = relLum(c1);
      const l2 = relLum(c2);
      return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    };

    const resolveEffectiveBg = (el) => {
      const layers = [];
      let cur = el;
      while (cur && cur.nodeType === 1) {
        const st = window.getComputedStyle(cur);
        if (st) {
          if (st.backgroundImage && st.backgroundImage !== 'none') {
            const bgcCheck = parseColor(st.backgroundColor);
            if (!bgcCheck || bgcCheck.a < 0.85) return null; // skip ambiguous gradient/photo background
          }
          const parsed = parseColor(st.backgroundColor);
          if (parsed && parsed.a > 0.01) {
            layers.push(parsed);
            if (parsed.a >= 0.99) break;
          }
        }
        cur = cur.parentElement;
      }
      let base = { r: 255, g: 255, b: 255, a: 1 };
      for (let i = layers.length - 1; i >= 0; i -= 1) {
        base = compositeOver(layers[i], base);
      }
      return base;
    };

    const contrastTargets = Array.from(
      document.querySelectorAll('a, label, button, [role="tab"], .steps-indicator li, .step-title, th')
    ).slice(0, 240);
    const lowContrastHits = [];
    const seenContrastSigs = new Set();
    for (const el of contrastTargets) {
      if (!isVisible(el) || isInvisibleOrTrap(el)) continue;
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
      const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      if (!txt) continue;
      const st = window.getComputedStyle(el);
      if (!st) continue;
      const fgRaw = parseColor(st.color);
      if (!fgRaw || fgRaw.a === 0) continue;
      const effBg = resolveEffectiveBg(el);
      if (!effBg) continue;
      const elOpacity = Math.min(1, Math.max(0, parseFloat(st.opacity || '1')));
      const effFg = compositeOver({ ...fgRaw, a: fgRaw.a * elOpacity }, effBg);
      const ratio = contrastRatio(effFg, effBg);
      if (ratio < 4.5) {
        const sel = buildSelector(el);
        const fgHex = toHex(effFg);
        const bgHex = toHex(effBg);
        const dedupPattern = `${sel}:${fgHex}:${bgHex}`;
        if (seenContrastSigs.has(dedupPattern)) continue;
        seenContrastSigs.add(dedupPattern);
        lowContrastHits.push({
          ratio: Number(ratio.toFixed(2)),
          selector: sel,
          text: txt.slice(0, 50),
          fg: fgHex,
          bg: bgHex,
          sig: `a11y_low_contrast:${dedupPattern}`,
        });
      }
    }
    lowContrastHits.sort((a, b) => a.ratio - b.ratio);
    for (const hit of lowContrastHits.slice(0, 5)) {
      anomalies.push({
        kind: 'a11y_low_contrast',
        category: 'a11y',
        tier: 'a11y',
        selector: hit.selector,
        contrast_ratio: hit.ratio,
        fg_color: hit.fg,
        bg_color: hit.bg,
        signature: hit.sig,
        detail: `WCAG contrast ratio ${hit.ratio}:1 (< 4.5:1) on ${hit.selector} "${hit.text}" (fg=${hit.fg} vs bg=${hit.bg})`,
      });
    }
  } catch (_) {}

  // 2. stuck_loading: 可见 spinner 持续 > 10s 且无在途网络请求
  try {
    const inFlight = Number(window.__aqaInFlight || 0);
    if (inFlight === 0) {
      const now = Date.now();
      const spinners = Array.from(document.querySelectorAll('.el-loading-mask, .ant-spin-spinning, .van-loading'));
      for (const sp of spinners) {
        if (!isVisible(sp)) continue;
        const sinceRaw = sp.getAttribute('data-aqa-spin-since');
        if (!sinceRaw) continue;
        const since = Number(sinceRaw);
        if (Number.isFinite(since) && now - since > 10000) {
          const sel = sp.className ? String(sp.className).slice(0, 120) : sp.tagName.toLowerCase();
          anomalies.push({
            kind: 'stuck_loading',
            category: 'runtime_ui',
            tier: 'functional',
            selector: sel,
            duration_ms: now - since,
            in_flight: inFlight,
            signature: `stuck_loading:${sel}`,
            detail: `加载遮罩持续 ${Math.round((now - since) / 1000)}s 且当前无在途请求`,
          });
          break;
        }
      }
    }
  } catch (_) {}

  // 3. h5_horizontal_overflow
  try {
    if (isH5 && document.documentElement) {
      const scrollW = document.documentElement.scrollWidth || 0;
      const innerW = window.innerWidth || 0;
      if (innerW > 0 && scrollW > innerW + 4) {
        anomalies.push({
          kind: 'h5_horizontal_overflow',
          category: 'responsive',
          tier: 'functional',
          scroll_width: scrollW,
          inner_width: innerW,
          overflow_px: scrollW - innerW,
          signature: 'h5_horizontal_overflow',
          detail: `H5 页面横向溢出 ${scrollW - innerW}px（scrollWidth=${scrollW}, innerWidth=${innerW}）`,
        });
      }
    }
  } catch (_) {}

  // 4. blank_screen
  try {
    if ((href.startsWith('http://') || href.startsWith('https://')) && document.readyState === 'complete') {
      const text = (document.body ? document.body.innerText : '').trim();
      if (text.length === 0) {
        const mediaOrInteractive = Array.from(document.querySelectorAll(
          'button, a, input, textarea, select, img, svg, canvas, video, iframe, [role="button"]'
        )).filter(isVisible);
        if (mediaOrInteractive.length === 0) {
          anomalies.push({
            kind: 'blank_screen',
            category: 'runtime_ui',
            tier: 'functional',
            url: href.slice(0, 300),
            title: (document.title || '').slice(0, 120),
            signature: 'blank_screen',
            detail: `页面加载完成但正文为空且无任何可见交互/媒体元素（白屏）: ${href.slice(0, 200)}`,
          });
        }
      }
    }
  } catch (_) {}

  return anomalies;
}
"""


_RESPONSIVE_LAYOUT_JS = r"""
() => {
  const anomalies = [];
  const innerW = window.innerWidth || 390;
  const scrollW = (document.documentElement && document.documentElement.scrollWidth) || 0;
  const TRAP_CLASS_RE = /(?:^|\s)(?:ays-ignore|sr-only|visually-hidden|cdk-visually-hidden|screen-reader-only)(?:\s|$)/i;

  const hasTrapClass = (el) => {
    const cls = typeof el.className === 'string' ? el.className : '';
    if (!cls) return false;
    return (
      TRAP_CLASS_RE.test(cls) ||
      cls.includes('ays-ignore') ||
      cls.includes('sr-only') ||
      cls.includes('visually-hidden')
    );
  };

  const isVisible = (el) => {
    try {
      if (!el || !el.getBoundingClientRect) return false;
      if (el.matches && el.matches('input[tabindex="-1"]')) return false;
      const r = el.getBoundingClientRect();
      if (r.width <= 2 || r.height <= 2) return false;
      let cur = el;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 5) {
        if (hasTrapClass(cur)) return false;
        const st = window.getComputedStyle(cur);
        if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
        if (st.opacity === '0' || parseFloat(st.opacity || '1') <= 0.01) return false;
        if (depth === 0 && (st.pointerEvents === 'none' || st.clip === 'rect(0px, 0px, 0px, 0px)' || st.clipPath === 'inset(50%)')) {
          return false;
        }
        cur = cur.parentElement;
        depth += 1;
      }
      return true;
    } catch (_) {
      return false;
    }
  };

  const buildSelector = (el) => {
    try {
      const tag = (el.tagName || 'div').toLowerCase();
      if (el.id) return `${tag}#${String(el.id).trim().slice(0, 40)}`;
      const testId = el.getAttribute && (el.getAttribute('data-testid') || el.getAttribute('data-test'));
      if (testId) return `${tag}[data-testid="${String(testId).trim().slice(0, 40)}"]`;
      const cls = (typeof el.className === 'string' ? el.className : '')
        .trim()
        .split(/\s+/)
        .filter(Boolean)
        .slice(0, 2);
      if (cls.length) return `${tag}.${cls.join('.')}`.slice(0, 72);
      return tag;
    } catch (_) {
      return 'unknown';
    }
  };

  // 1. Horizontal overflow check (scrollWidth > innerWidth + 4)
  if (innerW > 0 && scrollW > innerW + 4) {
    const culprits = [];
    const checkNodes = Array.from(
      document.querySelectorAll('header, nav, main, section, table, form, button, a, input, select, img, [class*="card"], [class*="row"], [class*="bar"]')
    ).slice(0, 200);
    for (const el of checkNodes) {
      if (culprits.length >= 3 || !isVisible(el)) continue;
      const r = el.getBoundingClientRect();
      if (r.right > innerW + 6) {
        const sel = buildSelector(el);
        if (!culprits.includes(sel)) culprits.push(sel);
      }
    }
    anomalies.push({
      kind: 'responsive_horizontal_overflow',
      category: 'responsive',
      tier: 'functional',
      viewport: `${innerW}x${window.innerHeight || 844}`,
      scroll_width: scrollW,
      inner_width: innerW,
      overflow_px: Math.round(scrollW - innerW),
      culprits,
      signature: `responsive_overflow:${culprits.join(',') || 'document'}`,
      detail: `Mobile viewport (${innerW}px) horizontal overflow by ${Math.round(scrollW - innerW)}px (scrollWidth=${scrollW}${culprits.length ? ', overflowing: ' + culprits.join(', ') : ''})`,
    });
  }

  // 2. Sibling / same-container BoundingClientRect collision (>20% overlap of smaller element) & text truncation obscuring siblings
  const CANDIDATE_SEL = [
    'button', 'a[href]', 'input:not([type="hidden"])', 'select', 'textarea',
    '[role="button"]', '[role="tab"]', 'label',
    '.badge', '[class*="badge"]', '[class*="tag"]', '[class*="chip"]', '[class*="pill"]', '[class*="count"]',
    'img', 'svg'
  ].join(', ');

  const rawItems = Array.from(document.querySelectorAll(CANDIDATE_SEL));
  const candidates = [];
  for (const el of rawItems) {
    if (candidates.length >= 140) break;
    if (!isVisible(el)) continue;
    const tag = el.tagName.toLowerCase();
    // Skip icon children already inside an interactive button/link so we test the control itself against peers
    if ((tag === 'svg' || tag === 'img') && el.closest('button, a[href], [role="button"]')) continue;
    const st = window.getComputedStyle(el);
    if (st.position === 'fixed') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.right < 0) continue;
    candidates.push({
      el,
      rect: r,
      sel: buildSelector(el),
      text: (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim().slice(0, 40),
      style: st,
    });
  }

  const shareRowContainer = (a, b) => {
    let cur = a.parentElement;
    let depth = 0;
    while (cur && cur !== document.body && depth < 5) {
      if (cur.contains(b)) return true;
      cur = cur.parentElement;
      depth += 1;
    }
    return false;
  };

  let overlapCount = 0;
  const seenPairs = new Set();
  for (let i = 0; i < candidates.length && overlapCount < 5; i += 1) {
    const a = candidates[i];
    for (let j = i + 1; j < candidates.length && overlapCount < 5; j += 1) {
      const b = candidates[j];
      if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
      if (Math.abs(a.rect.top - b.rect.top) > Math.max(a.rect.height, b.rect.height) + 8) continue;
      if (!shareRowContainer(a.el, b.el)) continue;

      const ix = Math.max(0, Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left));
      const iy = Math.max(0, Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top));
      const interArea = ix * iy;
      const minArea = Math.min(a.rect.width * a.rect.height, b.rect.width * b.rect.height);
      if (minArea > 16 && interArea / minArea > 0.20) {
        const pairKey = [a.sel, b.sel].sort().join('::');
        if (seenPairs.has(pairKey)) continue;
        seenPairs.add(pairKey);
        overlapCount += 1;
        const pct = Math.round((interArea / minArea) * 100);
        anomalies.push({
          kind: 'responsive_element_overlap',
          category: 'responsive',
          tier: 'functional',
          viewport: `${innerW}x${window.innerHeight || 844}`,
          element_a: `${a.sel}${a.text ? ' ("' + a.text + '")' : ''}`,
          element_b: `${b.sel}${b.text ? ' ("' + b.text + '")' : ''}`,
          overlap_pct: pct,
          signature: `responsive_overlap:${pairKey}`,
          detail: `At ${innerW}px mobile viewport, ${a.sel}${a.text ? ' ("' + a.text + '")' : ''} overlaps ${b.sel}${b.text ? ' ("' + b.text + '")' : ''} (${pct}% area collision)`,
        });
      }
    }
  }

  // 3. Text overflow / truncation obscuring sibling controls or squished interactive controls
  let truncCount = 0;
  for (let i = 0; i < candidates.length && truncCount < 4; i += 1) {
    const item = candidates[i];
    const el = item.el;
    const sw = el.scrollWidth || 0;
    const cw = el.clientWidth || 0;
    if (cw > 0 && sw > cw + 8 && item.text.length >= 4) {
      const ovX = item.style.overflowX || item.style.overflow || 'visible';
      if (ovX === 'visible') {
        const spillRight = item.rect.left + sw;
        for (let j = 0; j < candidates.length; j += 1) {
          if (i === j) continue;
          const peer = candidates[j];
          if (el.contains(peer.el) || peer.el.contains(el)) continue;
          if (Math.abs(item.rect.top - peer.rect.top) > Math.max(item.rect.height, peer.rect.height)) continue;
          if (item.rect.left < peer.rect.left && spillRight > peer.rect.left + peer.rect.width * 0.25) {
            const sig = `responsive_text_spill:${item.sel}->${peer.sel}`;
            if (!seenPairs.has(sig)) {
              seenPairs.add(sig);
              truncCount += 1;
              anomalies.push({
                kind: 'responsive_text_truncation',
                category: 'responsive',
                tier: 'functional',
                viewport: `${innerW}x${window.innerHeight || 844}`,
                selector: item.sel,
                obscured_sibling: peer.sel,
                signature: sig,
                detail: `At ${innerW}px mobile viewport, overflowing text of ${item.sel} ("${item.text}") obscures sibling control ${peer.sel}`,
              });
            }
            break;
          }
        }
      }
    }
  }

  return anomalies;
}
"""


def capture_aria_excerpt(page: Any, scope_selector: str = "", max_chars: int = 3500) -> str:
    """安全采集 Playwright 无障碍语义树（aria_snapshot），低版本或未就绪页面优雅降级返回空串。"""
    cap = max(100, int(max_chars or 3500))
    with suppress(Exception):
        locator = page.locator(scope_selector or "body").first
        aria_fn = getattr(locator, "aria_snapshot", None)
        if not callable(aria_fn):
            return ""
        text = aria_fn(timeout=2500)
        if not isinstance(text, str):
            return ""
        text = text.strip()
        if len(text) > cap:
            return text[:cap]
        return text
    return ""


def render_som_overlay(
    clean_png_path: Path,
    elements: list[dict[str, Any]],
    out_jpg_path: Path,
    max_boxes: int = 80,
) -> bool:
    """基于干净原图副本绘制 Set-of-Mark 编号框与 [idx] 角标，压缩为 JPEG 输出（绝不修改原图）。"""
    src = Path(clean_png_path)
    dst = Path(out_jpg_path)
    if not src.exists() or not src.is_file():
        return False

    try:
        with Image.open(src) as raw:
            img = raw.convert("RGB")
    except Exception:  # noqa: BLE001
        return False

    width, height = img.size
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    cap = max(0, int(max_boxes or 80))

    drawn = 0
    for el in elements:
        if drawn >= cap:
            break
        if not isinstance(el, dict):
            continue
        rect = el.get("rect")
        if not isinstance(rect, dict):
            continue
        try:
            x = round(float(rect.get("x", 0)))
            y = round(float(rect.get("y", 0)))
            w = round(float(rect.get("w", 0)))
            h = round(float(rect.get("h", 0)))
        except (TypeError, ValueError):
            continue

        if w <= 1 or h <= 1:
            continue
        x1 = max(0, min(width - 1, x))
        y1 = max(0, min(height - 1, y))
        x2 = max(0, min(width - 1, x + w))
        y2 = max(0, min(height - 1, y + h))
        if x2 <= x1 + 1 or y2 <= y1 + 1:
            continue

        in_modal = bool(el.get("in_modal"))
        color = (230, 72, 46) if in_modal else (14, 116, 144)
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        idx = el.get("idx", drawn)
        tag_text = f"[{idx}]"
        try:
            bbox = draw.textbbox((0, 0), tag_text, font=font)
            tw = max(12, bbox[2] - bbox[0])
            th = max(10, bbox[3] - bbox[1])
        except Exception:  # noqa: BLE001
            tw, th = len(tag_text) * 6, 11

        pad_x, pad_y = 3, 2
        bx1 = x1
        by1 = max(0, y1 - th - pad_y * 2)
        bx2 = min(width - 1, bx1 + tw + pad_x * 2)
        by2 = min(height - 1, by1 + th + pad_y * 2)
        draw.rectangle([bx1, by1, bx2, by2], fill=color)
        draw.text((bx1 + pad_x, by1 + pad_y), tag_text, fill=(255, 255, 255), font=font)
        drawn += 1

    # 先按 1:1 视口坐标绘制，再按需缩放到宽度 <= 1280
    if img.width > 1280:
        new_h = max(1, round(img.height * (1280 / img.width)))
        img = img.resize((1280, new_h), Image.Resampling.LANCZOS)

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        img.save(dst, format="JPEG", quality=82, optimize=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def _safe_page_url(page: Any) -> str:
    with suppress(Exception):
        return str(page.url or "")[:300]
    return ""


@dataclass
class PassivePageObserver:
    """页面被动事件采集器：收集 console/pageerror/requestfailed/HTTP 业务异常与去重 DOM/A11y/响应式哨兵告警。"""

    actor: str | None = None
    surface: str = "web"
    page_errors: list[dict[str, Any]] = field(default_factory=list)
    console_errors: list[dict[str, Any]] = field(default_factory=list)
    console_warnings: list[dict[str, Any]] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    business_errors: list[dict[str, Any]] = field(default_factory=list)
    dom_anomalies: list[dict[str, Any]] = field(default_factory=list)
    seen_anomaly_keys: set[tuple[str, str, str]] = field(default_factory=set)
    anomaly_history: list[dict[str, Any]] = field(default_factory=list)
    max_items: int = 200

    def _append(self, bucket: list[dict[str, Any]], item: dict[str, Any]) -> None:
        if len(bucket) < self.max_items:
            bucket.append(item)

    def record_dom_anomalies(self, url: str, anomalies: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按 `(normalized_route, category, signature)` 去重记录页面哨兵异常，仅返回本页首次检出的新异常。"""
        norm_route = normalize_ui_route(url)
        fresh: list[dict[str, Any]] = []
        for raw in anomalies or []:
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("kind") or "ui_anomaly").strip()
            category = str(raw.get("category") or kind).strip()
            sig = str(
                raw.get("signature")
                or f"{kind}:{raw.get('selector') or raw.get('src') or raw.get('detail') or ''}"
            ).strip()[:240]
            dedup_key = (norm_route, category, sig)
            if dedup_key in self.seen_anomaly_keys:
                continue
            self.seen_anomaly_keys.add(dedup_key)
            tier = classify_anomaly_tier(raw)
            enriched = {
                **raw,
                "kind": kind,
                "category": category,
                "tier": tier,
                "signature": sig,
                "route": norm_route,
            }
            # 当前步骤的事件会在读取后清空，单独保留历史供会话结束时核对遗漏的异常。
            self._append(self.dom_anomalies, enriched)
            self._append(self.anomaly_history, enriched)
            fresh.append(enriched)
        return fresh

    def drain_events(self) -> dict[str, list[Any]]:
        """取出并清空当前累计的被动观测事件（保留 `seen_anomaly_keys` 跨步去重记忆）。"""
        out = {
            "page_errors": list(self.page_errors),
            "console_errors": list(self.console_errors),
            "console_warnings": list(self.console_warnings),
            "failed_requests": list(self.failed_requests),
            "business_errors": list(self.business_errors),
            "dom_anomalies": list(self.dom_anomalies),
        }
        self.page_errors.clear()
        self.console_errors.clear()
        self.console_warnings.clear()
        self.failed_requests.clear()
        self.business_errors.clear()
        self.dom_anomalies.clear()
        return out


def attach_passive_observers(
    page: Any,
    *,
    host_allowed: Callable[[str], bool],
    actor: str | None = None,
    surface: str = "web",
    on_http_entry: Callable[[dict[str, Any]], None] | None = None,
    observer: PassivePageObserver | None = None,
) -> PassivePageObserver:
    """为 Playwright Page 挂载被动异常监听与在途请求/loading 探针（多标签页可共享同一个 observer）。"""
    observer = observer if observer is not None else PassivePageObserver(actor=actor, surface=surface)

    with suppress(Exception):
        page.add_init_script(_PASSIVE_INIT_JS)

    def _on_pageerror(exc: Any) -> None:
        observer._append(
            observer.page_errors,
            {
                "kind": "pageerror",
                "message": str(exc)[:500],
                "url": _safe_page_url(page),
                "ts": datetime.now(UTC).isoformat(),
            },
        )

    def _on_console(msg: Any) -> None:
        mtype = str(getattr(msg, "type", "") or "").lower()
        text = str(getattr(msg, "text", "") or "").strip()
        if not text:
            return
        if mtype == "error":
            if _BENIGN_CONSOLE_ERROR_RE.search(text):
                return
            observer._append(
                observer.console_errors,
                {
                    "kind": "console_error",
                    "text": text[:500],
                    "url": _safe_page_url(page),
                    "ts": datetime.now(UTC).isoformat(),
                },
            )
        elif mtype == "warning":
            if not _ALLOWLISTED_CONSOLE_WARN_RE.search(text):
                return
            observer._append(
                observer.console_warnings,
                {
                    "kind": "console_warning",
                    "text": text[:500],
                    "url": _safe_page_url(page),
                    "ts": datetime.now(UTC).isoformat(),
                },
            )

    def _on_requestfailed(req: Any) -> None:
        url = str(getattr(req, "url", "") or "")
        if not url or "/favicon.ico" in url:
            return
        if not host_allowed(url):
            return
        raw_fail = getattr(req, "failure", None)
        if isinstance(raw_fail, dict):
            fail_text = str(raw_fail.get("errorText") or raw_fail)
        else:
            fail_text = str(raw_fail or "")
        if _IGNORED_REQUEST_FAIL_RE.search(fail_text):
            return
        observer._append(
            observer.failed_requests,
            {
                "kind": "requestfailed",
                "method": str(getattr(req, "method", "GET") or "GET").upper(),
                "url": url[:500],
                "failure": fail_text[:300],
                "ts": datetime.now(UTC).isoformat(),
            },
        )

    def _on_response(resp: Any) -> None:
        url = str(getattr(resp, "url", "") or "")
        if not url or not host_allowed(url):
            return
        req = resp.request
        res_type = str(getattr(req, "resource_type", "") or "").lower()
        ct = str((resp.headers or {}).get("content-type") or "").lower()
        status = int(getattr(resp, "status", 0) or 0)
        is_api = res_type in ("xhr", "fetch") or "json" in ct
        if not is_api and status < 400:
            return

        req_body: Any = None
        with suppress(Exception):
            post_data = req.post_data
            if post_data:
                try:
                    req_body = _redact_ui_net(json.loads(post_data))
                except Exception:  # noqa: BLE001
                    req_body = _redact_ui_net(post_data[:1500])

        raw_parsed: Any = None
        body_redacted: Any = ""
        with suppress(Exception):
            if "json" in ct or res_type in ("xhr", "fetch"):
                txt = resp.text()
                try:
                    raw_parsed = json.loads(txt)
                    body_redacted = _redact_ui_net(raw_parsed)
                except Exception:  # noqa: BLE001
                    body_redacted = _redact_ui_net(txt[:2000])
            elif "text" in ct:
                body_redacted = _redact_ui_net(resp.text()[:1000])

        biz_err = _extract_biz_error(raw_parsed) if (200 <= status < 300 and raw_parsed is not None) else None

        if status >= 400:
            preview = (
                json.dumps(body_redacted, ensure_ascii=False)[:400]
                if isinstance(body_redacted, (dict, list))
                else str(body_redacted)[:400]
            )
            observer._append(
                observer.failed_requests,
                {
                    "kind": "http_error",
                    "status": status,
                    "method": str(getattr(req, "method", "GET") or "GET").upper(),
                    "url": url[:500],
                    "body": preview,
                    "ts": datetime.now(UTC).isoformat(),
                },
            )

        if biz_err is not None:
            observer._append(
                observer.business_errors,
                {
                    "kind": "business_error",
                    "status": status,
                    "method": str(getattr(req, "method", "GET") or "GET").upper(),
                    "url": url[:500],
                    **biz_err,
                    "ts": datetime.now(UTC).isoformat(),
                },
            )

        if on_http_entry is not None:
            entry = {
                "ts": datetime.now(UTC).isoformat(),
                "method": str(getattr(req, "method", "GET") or "GET").upper(),
                "url": url,
                "status": status,
                "resource_type": res_type,
                "content_type": ct[:100],
                "request_headers": _redact_ui_net(dict(req.headers or {})),
                "request_body": req_body,
                "response_headers": _redact_ui_net(dict(resp.headers or {})),
                "response_body": body_redacted,
                "business_error": biz_err,
                "actor": actor,
                "surface": surface,
                "source": "browser",
            }
            with suppress(Exception):
                on_http_entry(entry)

    page.on("pageerror", _on_pageerror)
    page.on("console", _on_console)
    page.on("requestfailed", _on_requestfailed)
    page.on("response", _on_response)
    return observer


def collect_dom_anomalies(
    page: Any,
    *,
    is_h5: bool = False,
    include_a11y: bool = True,
) -> list[dict[str, Any]]:
    """一次性只读检测页面 DOM / 模板占位符泄漏 / WCAG 无障碍 / 加载卡死 / 白屏异常（<30ms）。"""
    with suppress(Exception):
        if hasattr(page, "is_closed") and page.is_closed():
            return []
        res = page.evaluate(_DOM_ANOMALIES_JS, bool(is_h5))
        if isinstance(res, list):
            out: list[dict[str, Any]] = []
            for item in res:
                if not isinstance(item, dict):
                    continue
                tier = classify_anomaly_tier(item)
                enriched = {**item, "tier": tier}
                if not include_a11y and tier == "a11y":
                    continue
                out.append(enriched)
            return out
    return []


def check_responsive_layout(
    page: Any,
    *,
    width: int = 390,
    height: int = 844,
    default_desktop_viewport: dict[str, int] | None = None,
) -> dict[str, Any]:
    """临时将视口缩放至移动端尺寸（默认 `390x844`）检测横向溢出与控件重叠/截断，并在 `finally` 中无条件恢复原视口。"""
    target_vp = {"width": max(240, int(width)), "height": max(320, int(height))}
    fallback_vp = dict(default_desktop_viewport or {"width": 1440, "height": 900})

    if hasattr(page, "is_closed") and callable(page.is_closed) and page.is_closed():
        return {"viewport_tested": f"{target_vp['width']}x{target_vp['height']}", "restored_viewport": fallback_vp, "anomalies": []}

    orig_vp_raw = getattr(page, "viewport_size", None)
    if isinstance(orig_vp_raw, dict) and orig_vp_raw.get("width") and orig_vp_raw.get("height"):
        restore_vp = {"width": int(orig_vp_raw["width"]), "height": int(orig_vp_raw["height"])}
    else:
        restore_vp = fallback_vp

    set_vp = getattr(page, "set_viewport_size", None)
    if not callable(set_vp):
        return {"viewport_tested": f"{target_vp['width']}x{target_vp['height']}", "restored_viewport": restore_vp, "anomalies": []}

    saved_scroll: list[int] | None = None
    with suppress(Exception):
        sc = page.evaluate("() => [Math.round(window.scrollX || 0), Math.round(window.scrollY || 0)]")
        if isinstance(sc, list) and len(sc) == 2:
            saved_scroll = [int(sc[0]), int(sc[1])]

    anomalies: list[dict[str, Any]] = []
    try:
        set_vp(target_vp)
        raw_res = page.evaluate(_RESPONSIVE_LAYOUT_JS)
        if isinstance(raw_res, list):
            anomalies = [{**item, "tier": classify_anomaly_tier(item)} for item in raw_res if isinstance(item, dict)]
    finally:
        # 先恢复视口再恢复滚动位置，避免按临时窄屏的文档高度裁剪原坐标。
        set_vp(restore_vp)
        if saved_scroll is not None:
            with suppress(Exception):
                page.evaluate("([sx, sy]) => window.scrollTo(sx, sy)", saved_scroll)

    return {
        "viewport_tested": f"{target_vp['width']}x{target_vp['height']}",
        "restored_viewport": restore_vp,
        "anomalies": anomalies,
    }


def format_sentinel_block(
    route: str,
    anomalies: list[dict[str, Any]],
    *,
    max_lines: int = 15,
    include_a11y: bool = True,
) -> str:
    """将本页首次发现的 DOM / 响应式（及可选 WCAG A11y）异常格式化为紧凑哨兵提示块。"""
    items = [
        a
        for a in (anomalies or [])
        if isinstance(a, dict) and (include_a11y or classify_anomaly_tier(a) != "a11y")
    ]
    if not items:
        return ""
    norm_route = normalize_ui_route(route)
    lines = [
        (
            f"[DOM/A11y/Layout Sentinel] {len(items)} newly detected anomaly(ies) on route `{norm_route}` "
            "(verify each genuine distinct defect and report via `report_finding`):"
        )
    ]
    cap = max(1, int(max_lines))
    for item in items[:cap]:
        cat = item.get("category") or "ui"
        kind = item.get("kind") or "anomaly"
        detail = str(item.get("detail") or "").strip()
        lines.append(f"- [{cat}/{kind}] {detail}")
    if len(items) > cap:
        lines.append(f"- ... (+{len(items) - cap} more sentinel anomalies in `ui_anomalies`)")
    return "\n".join(lines)


_CROSS_BROWSER_METRICS_JS = r"""
() => {
  const buildSelector = (el) => {
    try {
      const tag = (el.tagName || 'div').toLowerCase();
      if (el.id) return `${tag}#${String(el.id).trim().slice(0, 40)}`;
      const testId = el.getAttribute && (el.getAttribute('data-testid') || el.getAttribute('data-test'));
      if (testId) return `${tag}[data-testid="${String(testId).trim().slice(0, 40)}"]`;
      const name = el.getAttribute && el.getAttribute('name');
      if (name) return `${tag}[name="${String(name).trim().slice(0, 40)}"]`;
      const cls = (typeof el.className === 'string' ? el.className : '')
        .trim()
        .split(/\s+/)
        .filter((c) => c && c !== 'd-none')
        .slice(0, 2);
      if (cls.length) return `${tag}.${cls.join('.')}`.slice(0, 72);
      return tag;
    } catch (_) {
      return 'unknown';
    }
  };

  const isVisible = (el) => {
    try {
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    } catch (_) {
      return false;
    }
  };

  // 1. Images visibility & rendered dimensions
  const images = Array.from(document.querySelectorAll('img')).slice(0, 120).map((img, idx) => {
    const sel = buildSelector(img);
    const src = (img.getAttribute('src') || '').trim().slice(0, 160);
    const r = img.getBoundingClientRect();
    const st = window.getComputedStyle(img);
    const hiddenCss = !st || st.display === 'none' || st.visibility === 'hidden' || img.classList.contains('d-none');
    return {
      key: `${sel}|${src || idx}`,
      selector: sel,
      src,
      visible: !hiddenCss && r.width > 0 && r.height > 0,
      width: Math.round(r.width),
      has_d_none: Boolean(img.classList && img.classList.contains('d-none')),
    };
  });

  // 2. Explicit tabIndex controls & focus sequence
  const tabControls = Array.from(
    document.querySelectorAll('input:not([type="hidden"]), select, textarea, button, a[href], [tabindex]')
  )
    .filter(isVisible)
    .slice(0, 150)
    .map((el, domIdx) => {
      const rawTab = el.getAttribute('tabindex');
      const explicitTab = rawTab !== null && rawTab.trim() !== '' ? Number(rawTab) : null;
      const r = el.getBoundingClientRect();
      return {
        key: `${buildSelector(el)}#${domIdx}`,
        selector: buildSelector(el),
        explicit_tabindex: Number.isFinite(explicitTab) ? explicitTab : null,
        dom_index: domIdx,
        top: Math.round(r.top),
        left: Math.round(r.left),
      };
    });

  // 3. Text alignment & font-family on key typography / form / table elements
  const styleNodes = Array.from(
    document.querySelectorAll('h1, h2, h3, p, label, button, th, td, nav a, [class*="title"], [class*="card"]')
  )
    .filter(isVisible)
    .slice(0, 120)
    .map((el, idx) => {
      const st = window.getComputedStyle(el);
      const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40);
      const rawAlign = String((st && st.textAlign) || 'left').toLowerCase();
      const normAlign = rawAlign === 'start' ? 'left' : (rawAlign === 'end' ? 'right' : rawAlign);
      const sel = buildSelector(el);
      return {
        key: `${sel}|${txt || idx}`,
        selector: sel,
        text: txt,
        text_align: normAlign,
        font_family: String((st && st.fontFamily) || '').trim().slice(0, 120),
      };
    });

  // 4. Horizontal overflow at desktop viewport
  const innerW = window.innerWidth || 1440;
  const scrollW = (document.documentElement && document.documentElement.scrollWidth) || 0;
  const overflowPx = innerW > 0 && scrollW > innerW + 4 ? Math.round(scrollW - innerW) : 0;

  return {
    images,
    tab_controls: tabControls,
    style_nodes: styleNodes,
    overflow_px: overflowPx,
    inner_width: innerW,
    scroll_width: scrollW,
  };
}
"""


def _diff_cross_browser_metrics(
    base_metrics: dict[str, Any],
    alt_metrics: dict[str, Any],
    *,
    engine_name: str,
    norm_route: str,
    base_layout_anomalies: list[dict[str, Any]] | None = None,
    alt_layout_anomalies: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """对比 Chromium 基准与 Firefox/WebKit 渲染指标，输出 Tier-1 `cross_browser_diff` 异常列表。"""
    diffs: list[dict[str, Any]] = []

    # 1. Image visible in one engine vs hidden (d-none / width===0) in another
    base_imgs = {str(i.get("key")): i for i in (base_metrics.get("images") or []) if isinstance(i, dict)}
    alt_imgs = {str(i.get("key")): i for i in (alt_metrics.get("images") or []) if isinstance(i, dict)}
    for key, b_img in base_imgs.items():
        a_img = alt_imgs.get(key)
        if not a_img:
            continue
        b_vis = bool(b_img.get("visible")) and int(b_img.get("width") or 0) > 0
        a_vis = bool(a_img.get("visible")) and int(a_img.get("width") or 0) > 0
        if b_vis != a_vis:
            sel = str(b_img.get("selector") or a_img.get("selector") or "img")
            src = str(b_img.get("src") or a_img.get("src") or "")
            state_desc = (
                f"visible in Chromium but hidden/zero-width in {engine_name}"
                if b_vis
                else f"hidden in Chromium but visible in {engine_name}"
            )
            diffs.append(
                {
                    "kind": "cross_browser_image_visibility",
                    "category": "cross_browser_diff",
                    "tier": "functional",
                    "engine": engine_name,
                    "route": norm_route,
                    "selector": sel,
                    "src": src,
                    "signature": f"xbrowser_img:{engine_name}:{sel}:{src[:80]}",
                    "detail": f"Cross-browser image discrepancy on {sel} ({src[:80]}): {state_desc}",
                }
            )
            if len(diffs) >= 4:
                break

    # 2. Abnormal explicit tabIndex order discrepancy
    def _explicit_tab_seq(metrics: dict[str, Any]) -> list[tuple[str, int]]:
        seq: list[tuple[str, int]] = []
        for item in metrics.get("tab_controls") or []:
            if not isinstance(item, dict):
                continue
            ti = item.get("explicit_tabindex")
            if isinstance(ti, (int, float)) and int(ti) > 0:
                seq.append((str(item.get("selector") or ""), int(ti)))
        return seq

    base_tabs = _explicit_tab_seq(base_metrics)
    alt_tabs = _explicit_tab_seq(alt_metrics)
    if base_tabs != alt_tabs:
        diffs.append(
            {
                "kind": "cross_browser_tabindex_discrepancy",
                "category": "cross_browser_diff",
                "tier": "functional",
                "engine": engine_name,
                "route": norm_route,
                "chromium_tabindex": base_tabs[:8],
                "alt_tabindex": alt_tabs[:8],
                "signature": f"xbrowser_tabindex:{engine_name}:{norm_route}",
                "detail": (
                    f"Explicit tabIndex order differs between Chromium ({base_tabs[:5]}) "
                    f"and {engine_name} ({alt_tabs[:5]})"
                ),
            }
        )

    # 3. Text alignment or font-family divergence (including Comic Sans / cursive leaks)
    base_styles = {str(s.get("key")): s for s in (base_metrics.get("style_nodes") or []) if isinstance(s, dict)}
    alt_styles = {str(s.get("key")): s for s in (alt_metrics.get("style_nodes") or []) if isinstance(s, dict)}
    style_diff_count = 0
    for key, b_st in base_styles.items():
        if style_diff_count >= 4:
            break
        a_st = alt_styles.get(key)
        if not a_st:
            continue
        sel = str(b_st.get("selector") or "element")
        b_font = str(b_st.get("font_family") or "")
        a_font = str(a_st.get("font_family") or "")
        b_comic = bool(re.search(r"comic\s*sans", b_font, re.IGNORECASE))
        a_comic = bool(re.search(r"comic\s*sans", a_font, re.IGNORECASE))
        b_align = str(b_st.get("text_align") or "left")
        a_align = str(a_st.get("text_align") or "left")

        if b_comic != a_comic or (a_comic and b_font.lower() != a_font.lower()):
            style_diff_count += 1
            diffs.append(
                {
                    "kind": "cross_browser_font_divergence",
                    "category": "cross_browser_diff",
                    "tier": "functional",
                    "engine": engine_name,
                    "route": norm_route,
                    "selector": sel,
                    "chromium_font": b_font,
                    "alt_font": a_font,
                    "signature": f"xbrowser_font:{engine_name}:{sel}",
                    "detail": (
                        f"Font-family divergence on {sel}: Chromium uses '{b_font}' "
                        f"vs {engine_name} uses '{a_font}'"
                    ),
                }
            )
        elif b_align != a_align:
            style_diff_count += 1
            diffs.append(
                {
                    "kind": "cross_browser_text_align_divergence",
                    "category": "cross_browser_diff",
                    "tier": "functional",
                    "engine": engine_name,
                    "route": norm_route,
                    "selector": sel,
                    "chromium_align": b_align,
                    "alt_align": a_align,
                    "signature": f"xbrowser_align:{engine_name}:{sel}",
                    "detail": (
                        f"Text-align divergence on {sel}: Chromium '{b_align}' vs {engine_name} '{a_align}'"
                    ),
                }
            )

    # 4. Horizontal overflow or label/element overlap unique to Firefox / WebKit
    base_ov = int(base_metrics.get("overflow_px") or 0)
    alt_ov = int(alt_metrics.get("overflow_px") or 0)
    if alt_ov > 4 and base_ov <= 4:
        diffs.append(
            {
                "kind": "cross_browser_horizontal_overflow",
                "category": "cross_browser_diff",
                "tier": "functional",
                "engine": engine_name,
                "route": norm_route,
                "overflow_px": alt_ov,
                "signature": f"xbrowser_overflow:{engine_name}:{norm_route}",
                "detail": f"Horizontal overflow ({alt_ov}px) occurs in {engine_name} but not in Chromium",
            }
        )

    base_layout_sigs = {
        str(a.get("signature") or "")
        for a in (base_layout_anomalies or [])
        if isinstance(a, dict)
    }
    for alt_anom in alt_layout_anomalies or []:
        if not isinstance(alt_anom, dict):
            continue
        sig = str(alt_anom.get("signature") or "")
        if sig and sig not in base_layout_sigs:
            diffs.append(
                {
                    "kind": f"cross_browser_{alt_anom.get('kind') or 'layout_overlap'}",
                    "category": "cross_browser_diff",
                    "tier": "functional",
                    "engine": engine_name,
                    "route": norm_route,
                    "signature": f"xbrowser_layout:{engine_name}:{sig}",
                    "detail": f"Layout anomaly unique to {engine_name} (absent in Chromium): {alt_anom.get('detail') or sig}",
                }
            )
            if len(diffs) >= 12:
                break

    return diffs


def _find_cached_chromium_exe(pw: Any) -> str | None:
    with suppress(Exception):
        default_exe = pw.chromium.executable_path
        if default_exe and Path(default_exe).exists():
            return None
    for pat in (
        "Library/Caches/ms-playwright/chromium-*/chrome-mac-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        ".cache/ms-playwright/chromium-*/chrome-linux/chrome",
    ):
        found = sorted(Path.home().glob(pat))
        if found:
            return str(found[-1])
    return None


def probe_cross_browser_anomalies(
    url: str,
    cookies: list[dict[str, Any]] | None = None,
    engines: tuple[str, ...] = ("firefox", "webkit"),
    timeout_ms: int = 8000,
) -> list[dict[str, Any]]:
    """对比 Chromium 与本地已安装的 Firefox / WebKit 引擎渲染差异（未安装的引擎静默跳过，绝不抛异常）。"""
    target_url = str(url or "").strip()
    if not target_url.startswith(("http://", "https://")):
        return []
    requested = tuple(
        dict.fromkeys(
            str(e).strip().lower()
            for e in (engines or ())
            if str(e).strip().lower() in ("firefox", "webkit")
        )
    )
    if not requested:
        return []

    norm_route = normalize_ui_route(target_url)
    effective_timeout = max(1000, int(timeout_ms or 8000))
    results: list[dict[str, Any]] = []

    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        return []

    def _collect_engine_snapshot(browser_obj: Any) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        ctx = None
        try:
            ctx = browser_obj.new_context(viewport={"width": 1440, "height": 900}, ignore_https_errors=True)
            if cookies:
                with suppress(Exception):
                    ctx.add_cookies(list(cookies))
            pg = ctx.new_page()
            pg.goto(target_url, wait_until="domcontentloaded", timeout=effective_timeout)
            with suppress(Exception):
                pg.wait_for_load_state("networkidle", timeout=min(1500, effective_timeout // 3))
            metrics = pg.evaluate(_CROSS_BROWSER_METRICS_JS)
            layout_anoms = pg.evaluate(_RESPONSIVE_LAYOUT_JS)
            if not isinstance(metrics, dict):
                return None
            clean_layout = [item for item in (layout_anoms or []) if isinstance(item, dict)] if isinstance(layout_anoms, list) else []
            return metrics, clean_layout
        except Exception:  # noqa: BLE001
            return None
        finally:
            if ctx is not None:
                with suppress(Exception):
                    ctx.close()

    try:
        with sync_playwright() as pw:
            launchable_engines: list[tuple[str, Any]] = []
            for eng_name in requested:
                launcher = getattr(pw, eng_name, None)
                if launcher is None:
                    continue
                with suppress(Exception):
                    eng_browser = launcher.launch(headless=True)
                    launchable_engines.append((eng_name, eng_browser))

            if not launchable_engines:
                return []

            base_snap: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
            chromium_browser = None
            try:
                chromium_exe = _find_cached_chromium_exe(pw)
                chromium_browser = pw.chromium.launch(headless=True, executable_path=chromium_exe)
                base_snap = _collect_engine_snapshot(chromium_browser)
            except Exception:  # noqa: BLE001
                base_snap = None
            finally:
                if chromium_browser is not None:
                    with suppress(Exception):
                        chromium_browser.close()

            try:
                if base_snap is None:
                    return []
                base_metrics, base_layout = base_snap
                for eng_name, eng_browser in launchable_engines:
                    alt_snap = _collect_engine_snapshot(eng_browser)
                    if alt_snap is None:
                        continue
                    alt_metrics, alt_layout = alt_snap
                    results.extend(
                        _diff_cross_browser_metrics(
                            base_metrics,
                            alt_metrics,
                            engine_name=eng_name,
                            norm_route=norm_route,
                            base_layout_anomalies=base_layout,
                            alt_layout_anomalies=alt_layout,
                        )
                    )
            finally:
                for _, eng_browser in launchable_engines:
                    with suppress(Exception):
                        eng_browser.close()
    except Exception:  # noqa: BLE001
        return []

    return results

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

  const isVisible = (el) => {
    try {
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 || r.height > 0;
    } catch (_) {
      return false;
    }
  };

  // 1. broken_image
  try {
    const imgs = Array.from(document.querySelectorAll('img'));
    let brokenCount = 0;
    for (const img of imgs) {
      if (brokenCount >= 5) break;
      const src = (img.getAttribute('src') || '').trim();
      if (!src || src.startsWith('data:')) continue;
      if (img.complete && img.naturalWidth === 0) {
        const st = window.getComputedStyle(img);
        if (st && st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0') {
          brokenCount += 1;
          anomalies.push({
            kind: 'broken_image',
            src: src.slice(0, 300),
            alt: (img.getAttribute('alt') || '').slice(0, 80),
            detail: `图片加载失败（naturalWidth=0）: ${src.slice(0, 200)}`,
          });
        }
      }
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
          anomalies.push({
            kind: 'stuck_loading',
            selector: sp.className ? String(sp.className).slice(0, 120) : sp.tagName.toLowerCase(),
            duration_ms: now - since,
            in_flight: inFlight,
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
      if (innerW > 0 && scrollW - innerW > 24) {
        anomalies.push({
          kind: 'h5_horizontal_overflow',
          scroll_width: scrollW,
          inner_width: innerW,
          overflow_px: scrollW - innerW,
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
            url: href.slice(0, 300),
            title: (document.title || '').slice(0, 120),
            detail: `页面加载完成但正文为空且无任何可见交互/媒体元素（白屏）: ${href.slice(0, 200)}`,
          });
        }
      }
    }
  } catch (_) {}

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
    """页面被动事件采集器：收集 console/pageerror/requestfailed/HTTP 业务异常。"""

    actor: str | None = None
    surface: str = "web"
    page_errors: list[dict[str, Any]] = field(default_factory=list)
    console_errors: list[dict[str, Any]] = field(default_factory=list)
    console_warnings: list[dict[str, Any]] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    business_errors: list[dict[str, Any]] = field(default_factory=list)
    max_items: int = 200

    def _append(self, bucket: list[dict[str, Any]], item: dict[str, Any]) -> None:
        if len(bucket) < self.max_items:
            bucket.append(item)

    def drain_events(self) -> dict[str, list[Any]]:
        """取出并清空当前累计的被动观测事件。"""
        out = {
            "page_errors": list(self.page_errors),
            "console_errors": list(self.console_errors),
            "console_warnings": list(self.console_warnings),
            "failed_requests": list(self.failed_requests),
            "business_errors": list(self.business_errors),
        }
        self.page_errors.clear()
        self.console_errors.clear()
        self.console_warnings.clear()
        self.failed_requests.clear()
        self.business_errors.clear()
        return out


def attach_passive_observers(
    page: Any,
    *,
    host_allowed: Callable[[str], bool],
    actor: str | None = None,
    surface: str = "web",
    on_http_entry: Callable[[dict[str, Any]], None] | None = None,
) -> PassivePageObserver:
    """为 Playwright Page 挂载被动异常监听与在途请求/loading 探针。"""
    observer = PassivePageObserver(actor=actor, surface=surface)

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


def collect_dom_anomalies(page: Any, *, is_h5: bool = False) -> list[dict[str, Any]]:
    """一次性只读检测页面隐性 DOM 异常：broken_image / stuck_loading / h5_horizontal_overflow / blank_screen。"""
    with suppress(Exception):
        if hasattr(page, "is_closed") and page.is_closed():
            return []
        res = page.evaluate(_DOM_ANOMALIES_JS, bool(is_h5))
        if isinstance(res, list):
            return [item for item in res if isinstance(item, dict)]
    return []

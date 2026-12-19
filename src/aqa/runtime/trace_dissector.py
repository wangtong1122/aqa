"""Playwright trace.zip 纯 Python 结构化解剖器（零第三方依赖）。

安全解析 Playwright 录制的 trace.zip：
- 防 Zip Bomb 与路径穿越：单文件 <= 150MB、单成员 <= 5MB、总解压 <= 35MB、禁止 `..` 与绝对路径；
- 关联 `*.trace` NDJSON 中的 before/after/log/action、console、pageerror、frame-snapshot DOM 与 screencast 关键帧；
- 解析 `*.network` HAR 条目与 `resources/<sha1>` 响应体，脱敏凭证同时保留业务 `code` 字段以识别 HTTP 200 业务异常；
- 生成辅助性分诊提示 `triage_hint`（仅作参考，最终由测试守卫与分诊流程裁定）。
"""

from __future__ import annotations

import base64
import json
import re
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from aqa.runtime.race import _extract_biz_error

MAX_ZIP_FILE_BYTES = 150 * 1024 * 1024
MAX_MEMBER_BYTES = 5 * 1024 * 1024
MAX_TOTAL_EXTRACTED_BYTES = 35 * 1024 * 1024

_TRACE_SECRET_KEY_RE = re.compile(
    r"(authorization|cookie|set-cookie|password|passwd|pwd|secret|token|api[-_]?key|x-api-key|access[-_]?key|private[-_]?key|credential|salt|session)$",
    re.IGNORECASE,
)

_STATIC_EXT_RE = re.compile(
    r"\.(?:js|mjs|css|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|eot|map|mp4|webm)(?:\?|$)",
    re.IGNORECASE,
)

_MODAL_TITLE_CLASSES = (
    "el-dialog__title",
    "ant-modal-title",
    "el-drawer__title",
    "ant-drawer-title",
    "modal-title",
    "van-dialog__header",
)
_MODAL_CONTAINER_CLASSES = (
    "el-dialog",
    "el-drawer",
    "ant-modal",
    "ant-drawer",
    "van-popup",
    "van-dialog",
    "modal",
)
_TOAST_CLASSES = (
    "el-message",
    "el-notification",
    "el-alert",
    "ant-message",
    "ant-notification",
    "ant-alert",
    "van-toast",
    "van-notify",
    "toast",
    "alert-danger",
    "alert-error",
)
_FORM_ERROR_CLASSES = (
    "el-form-item__error",
    "ant-form-item-explain-error",
    "van-field__error-message",
    "invalid-feedback",
    "form-error",
    "field-error",
    "error-message",
)

_ENV_ERROR_RE = re.compile(
    r"(ERR_CONNECTION_REFUSED|ERR_NAME_NOT_RESOLVED|ERR_CONNECTION_RESET|ERR_CONNECTION_TIMED_OUT|"
    r"ERR_NETWORK_CHANGED|ECONNREFUSED|network\s+unreachable|ENETUNREACH|EHOSTUNREACH)",
    re.IGNORECASE,
)
_SCRIPT_ERROR_RE = re.compile(
    r"(TimeoutError|Timeout\s+\d+ms\s+exceeded|strict\s+mode\s+violation|intercepts\s+pointer\s+events|"
    r"resolved\s+to\s+\d+\s+elements)",
    re.IGNORECASE,
)
_ASSERTION_ERROR_RE = re.compile(r"(ExpectationFailed|\bcheck_ui\b|\bcheck\s*\()", re.IGNORECASE)


def _redact_trace(value: Any, depth: int = 0, max_str: int = 4000) -> Any:
    """脱敏 trace 中的凭证字段，同时保留业务 `code` 字段。"""
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if _TRACE_SECRET_KEY_RE.search(str(k)) else _redact_trace(v, depth + 1, max_str))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_trace(v, depth + 1, max_str) for v in value[:200]]
    if isinstance(value, str) and len(value) > max_str:
        return value[:max_str] + f"…(+{len(value) - max_str} chars)"
    return value


def _redact_har_headers(headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(headers, dict):
        for k, v in headers.items():
            ks = str(k)
            out[ks] = "[REDACTED]" if _TRACE_SECRET_KEY_RE.search(ks) else str(v)[:500]
    elif isinstance(headers, list):
        for item in headers[:100]:
            if isinstance(item, dict) and item.get("name"):
                ks = str(item["name"])
                val = str(item.get("value") or "")
                out[ks] = "[REDACTED]" if _TRACE_SECRET_KEY_RE.search(ks) else val[:500]
    return out


def _is_safe_member_name(name: str) -> bool:
    if not name or "\x00" in name:
        return False
    norm = name.replace("\\", "/")
    if norm.startswith("/"):
        return False
    if len(norm) >= 2 and norm[1] == ":":
        return False
    parts = [p for p in norm.split("/") if p]
    return not any(p == ".." for p in parts)


def _is_safe_sha1_filename(sha1: str) -> bool:
    if not sha1 or "\x00" in sha1 or "/" in sha1 or "\\" in sha1 or ".." in sha1:
        return False
    return Path(sha1).name == sha1


def _extract_error_text(err: Any) -> str:
    if not err:
        return ""
    if isinstance(err, str):
        return err[:1000]
    if isinstance(err, dict):
        inner = err.get("error") if isinstance(err.get("error"), dict) else err
        name = str(inner.get("name") or "").strip()
        msg = str(inner.get("message") or "").strip()
        if name and msg and not msg.startswith(name):
            return f"{name}: {msg}"[:1000]
        return (msg or name or json.dumps(inner, ensure_ascii=False, default=str))[:1000]
    return str(err)[:1000]


def _format_stack(stack: Any) -> list[str]:
    if not isinstance(stack, list):
        return []
    frames: list[str] = []
    for frame in stack[:8]:
        if isinstance(frame, dict) and frame.get("file"):
            f = str(frame["file"])
            line = frame.get("line")
            frames.append(f"{f}:{line}" if line is not None else f)
        elif isinstance(frame, str) and frame.strip():
            frames.append(frame.strip()[:200])
    return frames[:5]


def _is_hidden_dom_node(attrs: dict[str, Any]) -> bool:
    if "hidden" in attrs:
        return True
    style = str(attrs.get("style") or "").lower().replace(" ", "")
    if "display:none" in style or "visibility:hidden" in style or "opacity:0;" in style or style.endswith("opacity:0"):
        return True
    aria_hidden = str(attrs.get("aria-hidden") or "").lower()
    return aria_hidden == "true"


def _dom_node_text(node: Any, max_chars: int = 240, depth: int = 0) -> str:
    if depth > 25 or max_chars <= 0:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, list) or not node:
        return ""
    tag = str(node[0]).lower() if isinstance(node[0], str) else ""
    if tag in ("script", "style", "noscript", "template"):
        return ""
    start_idx = 2 if len(node) > 1 and isinstance(node[1], dict) else 1
    if start_idx == 2 and _is_hidden_dom_node(node[1]):
        return ""
    parts: list[str] = []
    acc_len = 0
    for child in node[start_idx:]:
        txt = _dom_node_text(child, max_chars - acc_len, depth + 1)
        if txt:
            parts.append(txt)
            acc_len += len(txt)
            if acc_len >= max_chars:
                break
    return re.sub(r"\s+", " ", " ".join(parts)).strip()[:max_chars]


def _extract_dom_alerts_from_html(
    html_root: Any,
    modals: list[str],
    toasts: list[str],
    form_errors: list[str],
) -> None:
    seen_modals = set(modals)
    seen_toasts = set(toasts)
    seen_form = set(form_errors)
    visited = 0
    max_nodes = 15000

    def _add(bucket: list[str], seen: set[str], text: str, limit: int = 15) -> None:
        cleaned = re.sub(r"\s+", " ", text).strip()[:240]
        if cleaned and cleaned not in seen and len(bucket) < limit:
            seen.add(cleaned)
            bucket.append(cleaned)

    def _walk(node: Any, depth: int, in_modal: bool) -> None:
        nonlocal visited
        if depth > 60 or visited >= max_nodes:
            return
        if not isinstance(node, list) or not node:
            return
        visited += 1
        tag = str(node[0]).lower() if isinstance(node[0], str) else ""
        if tag in ("script", "style", "noscript", "template", "head"):
            return
        attrs = node[1] if len(node) > 1 and isinstance(node[1], dict) else {}
        if attrs and _is_hidden_dom_node(attrs):
            return
        children = node[2:] if len(node) > 1 and isinstance(node[1], dict) else node[1:]

        cls_str = str(attrs.get("class") or "")
        cls_tokens = set(cls_str.split())
        cls_lower = cls_str.lower()
        role = str(attrs.get("role") or "").lower()

        now_in_modal = in_modal or role == "dialog" or any(c in cls_tokens for c in _MODAL_CONTAINER_CLASSES)

        if any(c in cls_tokens or c in cls_lower for c in _MODAL_TITLE_CLASSES) or (
            now_in_modal and tag in ("h1", "h2", "h3", "h4")
        ):
            _add(modals, seen_modals, _dom_node_text(node))

        if role in ("alert", "status") or any(c in cls_tokens or c in cls_lower for c in _TOAST_CLASSES):
            _add(toasts, seen_toasts, _dom_node_text(node))

        if str(attrs.get("aria-invalid") or "").lower() == "true" or any(
            c in cls_tokens or c in cls_lower for c in _FORM_ERROR_CLASSES
        ):
            txt = str(attrs.get("aria-errormessage") or "").strip() or _dom_node_text(node)
            _add(form_errors, seen_form, txt)

        for child in children:
            if isinstance(child, list):
                _walk(child, depth + 1, now_in_modal)

    _walk(html_root, 0, False)


class _BoundedZipReader:
    """带单成员上限、总解压字节上限及路径穿越防护的 Zip 读取器。"""

    def __init__(self, zf: zipfile.ZipFile):
        self.zf = zf
        self.total_read = 0
        self.truncated = False
        self.skipped_unsafe: list[str] = []
        self._by_name: dict[str, zipfile.ZipInfo] = {}
        for info in zf.infolist():
            if not _is_safe_member_name(info.filename):
                self.skipped_unsafe.append(info.filename)
                continue
            self._by_name[info.filename] = info

    def safe_names(self) -> list[str]:
        return list(self._by_name.keys())

    def read_bytes(self, name: str) -> bytes | None:
        info = self._by_name.get(name)
        if info is None or info.is_dir():
            return None
        remaining = MAX_TOTAL_EXTRACTED_BYTES - self.total_read
        if remaining <= 0:
            self.truncated = True
            return None
        limit = min(MAX_MEMBER_BYTES, remaining)
        with self.zf.open(info, "r") as fh:
            data = fh.read(limit + 1)
        if len(data) > limit:
            self.truncated = True
            data = data[:limit]
        self.total_read += len(data)
        return data


def _empty_result(trace_path: Path, *, ok: bool = False, error: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": ok,
        "trace_path": str(trace_path),
        "actions": [],
        "failed_action": None,
        "console_errors": [],
        "console_warnings": [],
        "page_errors": [],
        "dom_alerts": {"modals": [], "toasts": [], "form_errors": []},
        "failed_requests": [],
        "business_errors": [],
        "recent_requests": [],
        "keyframes": [],
        "triage_hint": "needs_investigation",
        "truncated": False,
    }
    if error is not None:
        out["error"] = error
    return out


def _compute_triage_hint(
    *,
    actions: list[dict[str, Any]],
    failed_action: dict[str, Any] | None,
    page_errors: list[dict[str, Any]],
    failed_requests: list[dict[str, Any]],
    business_errors: list[dict[str, Any]],
) -> str:
    action_errors = [str(a.get("error") or "") for a in actions if a.get("error")]
    if failed_action and failed_action.get("error"):
        err_s = str(failed_action["error"])
        if err_s not in action_errors:
            action_errors.append(err_s)
    all_error_blobs = "\n".join(
        [
            *action_errors,
            *(str(r.get("failure_text") or "") for r in failed_requests),
        ]
    )

    statuses = {int(r.get("status") or 0) for r in failed_requests}
    has_env_http = bool(statuses & {502, 503, 504})
    has_env_net = bool(_ENV_ERROR_RE.search(all_error_blobs))
    has_env_issue = has_env_http or has_env_net

    has_product_5xx = any(s >= 500 and s not in (502, 503, 504) for s in statuses)
    has_assertion_fail = bool(_ASSERTION_ERROR_RE.search(all_error_blobs))
    if failed_action:
        api_name = str(failed_action.get("api_name") or "")
        stack_joined = " ".join(failed_action.get("stack") or [])
        if _ASSERTION_ERROR_RE.search(api_name) or _ASSERTION_ERROR_RE.search(stack_joined):
            has_assertion_fail = True

    has_product_defect = has_assertion_fail or has_product_5xx or bool(business_errors) or bool(page_errors)

    if has_env_issue and not business_errors and not page_errors and not has_assertion_fail:
        return "likely_env_issue"
    if has_product_defect:
        return "likely_product_defect"
    if has_env_issue:
        return "likely_env_issue"

    has_script_err = bool(_SCRIPT_ERROR_RE.search("\n".join(action_errors)))
    network_clean = not failed_requests and not business_errors
    if has_script_err and network_clean:
        return "likely_script_issue"

    return "needs_investigation"


def dissect_trace_zip(
    trace_path: Path,
    *,
    max_actions: int = 20,
    extract_dir: Path | None = None,
) -> dict[str, Any]:
    """解析 Playwright trace.zip，提取操作链、控制台/页面报错、DOM 弹窗提示、网络异常、关键帧与分诊建议。"""
    tp = Path(trace_path)
    if not tp.exists() or not tp.is_file():
        return _empty_result(tp, ok=False, error=f"trace 文件不存在: {tp}")

    file_size = tp.stat().st_size
    if file_size > MAX_ZIP_FILE_BYTES:
        return _empty_result(
            tp,
            ok=False,
            error=f"trace 文件过大（{file_size} bytes > {MAX_ZIP_FILE_BYTES} bytes 上限），已拒绝解析",
        )

    action_cap = max(1, min(int(max_actions or 20), 200))

    try:
        zf = zipfile.ZipFile(tp, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        return _empty_result(tp, ok=False, error=f"无效的 trace zip 文件: {exc}")

    with zf:
        reader = _BoundedZipReader(zf)
        safe_names = reader.safe_names()
        trace_members = sorted(n for n in safe_names if n.endswith(".trace"))
        stacks_members = sorted(n for n in safe_names if n.endswith(".stacks"))
        network_members = sorted(n for n in safe_names if n.endswith(".network"))

        stacks_by_call: dict[str, list[str]] = {}
        for sm in stacks_members:
            raw_s = reader.read_bytes(sm)
            if not raw_s:
                continue
            with suppress(json.JSONDecodeError):
                s_obj = json.loads(raw_s.decode("utf-8", errors="replace"))
                if isinstance(s_obj, dict):
                    s_files = s_obj.get("files") if isinstance(s_obj.get("files"), list) else []
                    s_entries = s_obj.get("stacks") if isinstance(s_obj.get("stacks"), list) else []
                    for item in s_entries:
                        if not isinstance(item, list) or len(item) < 2:
                            continue
                        cid = str(item[0])
                        raw_frames = item[1] if isinstance(item[1], list) else []
                        formatted: list[str] = []
                        for fr in raw_frames[:8]:
                            if isinstance(fr, list) and len(fr) >= 2:
                                fidx = fr[0]
                                line_no = fr[1]
                                if isinstance(fidx, int) and 0 <= fidx < len(s_files):
                                    formatted.append(f"{s_files[fidx]}:{line_no}")
                        if formatted:
                            stacks_by_call[cid] = formatted[:5]

        calls_order: list[str] = []
        calls_by_id: dict[str, dict[str, Any]] = {}
        console_errors: list[dict[str, Any]] = []
        console_warnings: list[dict[str, Any]] = []
        page_errors: list[dict[str, Any]] = []
        frame_snapshots: list[Any] = []
        screencast_frames: list[tuple[float, str]] = []

        # 一次操作的开始、日志和结束事件可能与其他操作交错。按 callId 补全同一条记录，另存首次出现顺序。
        def _ensure_call(cid: str) -> dict[str, Any]:
            if cid not in calls_by_id:
                calls_order.append(cid)
                calls_by_id[cid] = {
                    "call_id": cid,
                    "api_name": "",
                    "selector": "",
                    "params": {},
                    "start_time": None,
                    "end_time": None,
                    "duration_ms": None,
                    "error": None,
                    "logs": [],
                    "stack": [],
                }
            return calls_by_id[cid]

        for member in trace_members:
            raw = reader.read_bytes(member)
            if not raw:
                continue
            for line in raw.decode("utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue

                ev_type = str(ev.get("type") or "")

                if ev_type == "before":
                    cid = str(ev.get("callId") or f"anon_{len(calls_order)}")
                    rec = _ensure_call(cid)
                    api_name = str(ev.get("apiName") or "").strip()
                    if not api_name:
                        cls = str(ev.get("class") or "").strip()
                        meth = str(ev.get("method") or "").strip()
                        api_name = f"{cls}.{meth}".strip(".")
                    rec["api_name"] = api_name
                    params = ev.get("params")
                    if isinstance(params, dict):
                        rec["params"] = _redact_trace(params, max_str=300)
                        sel = params.get("selector") or params.get("url") or ""
                        if sel:
                            rec["selector"] = str(sel)[:300]
                    if ev.get("startTime") is not None:
                        rec["start_time"] = ev.get("startTime")
                    stack = _format_stack(ev.get("stack")) or stacks_by_call.get(cid, [])
                    if stack:
                        rec["stack"] = stack

                elif ev_type == "log":
                    cid = str(ev.get("callId") or "")
                    if cid:
                        rec = _ensure_call(cid)
                        msg = str(ev.get("message") or "").strip()
                        if msg and len(rec["logs"]) < 12:
                            rec["logs"].append(msg[:300])

                elif ev_type == "after":
                    cid = str(ev.get("callId") or "")
                    if cid:
                        rec = _ensure_call(cid)
                        end_t = ev.get("endTime")
                        if end_t is not None:
                            rec["end_time"] = end_t
                            if rec["start_time"] is not None:
                                with suppress(TypeError, ValueError):
                                    rec["duration_ms"] = round(max(0.0, float(end_t) - float(rec["start_time"])), 2)
                        err_txt = _extract_error_text(ev.get("error"))
                        if err_txt:
                            rec["error"] = err_txt

                elif ev_type == "action":
                    meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else ev
                    cid = str(meta.get("callId") or meta.get("id") or f"action_{len(calls_order)}")
                    rec = _ensure_call(cid)
                    api_name = str(meta.get("apiName") or "").strip()
                    if not api_name:
                        cls = str(meta.get("type") or meta.get("class") or "").strip()
                        meth = str(meta.get("method") or "").strip()
                        api_name = f"{cls}.{meth}".strip(".")
                    rec["api_name"] = api_name
                    params = meta.get("params")
                    if isinstance(params, dict):
                        rec["params"] = _redact_trace(params, max_str=300)
                        sel = params.get("selector") or params.get("url") or ""
                        if sel:
                            rec["selector"] = str(sel)[:300]
                    start_t = meta.get("startTime")
                    end_t = meta.get("endTime")
                    rec["start_time"] = start_t
                    rec["end_time"] = end_t
                    if start_t is not None and end_t is not None:
                        with suppress(TypeError, ValueError):
                            rec["duration_ms"] = round(max(0.0, float(end_t) - float(start_t)), 2)
                    err_txt = _extract_error_text(meta.get("error"))
                    if err_txt:
                        rec["error"] = err_txt
                    logs = meta.get("log")
                    if isinstance(logs, list):
                        rec["logs"] = [str(m)[:300] for m in logs[:12]]
                    stack = _format_stack(meta.get("stack")) or stacks_by_call.get(cid, [])
                    if stack:
                        rec["stack"] = stack

                elif ev_type == "console":
                    mtype = str(ev.get("messageType") or ev.get("level") or "").lower()
                    text = str(ev.get("text") or "").strip()
                    if not text:
                        continue
                    item = {"type": mtype, "text": text[:500], "time": ev.get("time")}
                    if mtype == "error" and len(console_errors) < 30:
                        console_errors.append(item)
                    elif mtype == "warning" and len(console_warnings) < 30:
                        console_warnings.append(item)

                elif ev_type in ("pageerror", "error") or (
                    ev_type == "event" and str(ev.get("method") or "").lower() == "pageerror"
                ):
                    raw_err = ev.get("error") or (ev.get("params") or {}).get("error") or ev
                    msg = _extract_error_text(raw_err)
                    if msg and len(page_errors) < 20:
                        page_errors.append({"message": msg[:800], "time": ev.get("time")})

                elif ev_type == "frame-snapshot":
                    snap = ev.get("snapshot")
                    if isinstance(snap, dict) and snap.get("html") is not None:
                        frame_snapshots.append(snap.get("html"))
                        if len(frame_snapshots) > 5:
                            frame_snapshots = frame_snapshots[-5:]

                elif ev_type == "screencast-frame":
                    ts = ev.get("timestamp")
                    raw_file = str(ev.get("file") or "").strip()
                    sha1 = str(ev.get("sha1") or "").strip()
                    member_path = ""
                    if raw_file and _is_safe_member_name(raw_file):
                        member_path = raw_file
                    elif sha1 and _is_safe_sha1_filename(sha1):
                        member_path = f"resources/{sha1}"
                    if member_path and ts is not None:
                        with suppress(TypeError, ValueError):
                            screencast_frames.append((float(ts), member_path))

        # 重建有序操作链，优先保留失败动作及其前置上下文
        all_actions = [calls_by_id[cid] for cid in calls_order]
        failed_indices = [i for i, act in enumerate(all_actions) if act.get("error")]
        failed_action: dict[str, Any] | None = None
        if failed_indices:
            last_fail_idx = failed_indices[-1]
            failed_action = all_actions[last_fail_idx]
            start_idx = max(0, last_fail_idx - action_cap + 1)
            selected_actions = all_actions[start_idx : last_fail_idx + 1]
        else:
            selected_actions = all_actions[-action_cap:]

        # 从最近 frame-snapshot 抽取弹窗标题 / Toast / 表单错误
        modals: list[str] = []
        toasts: list[str] = []
        form_errors: list[str] = []
        for html_root in reversed(frame_snapshots):
            _extract_dom_alerts_from_html(html_root, modals, toasts, form_errors)
            if modals or toasts or form_errors:
                break

        # 提取最多 2 帧最接近失败时刻的 screencast 关键帧
        keyframes: list[str] = []
        if extract_dir is not None and screencast_frames:
            screencast_frames.sort(key=lambda item: item[0])
            fail_ts: float | None = None
            if failed_action is not None:
                raw_ts = failed_action.get("end_time") or failed_action.get("start_time")
                if raw_ts is not None:
                    with suppress(TypeError, ValueError):
                        fail_ts = float(raw_ts)
            if fail_ts is None:
                fail_ts = screencast_frames[-1][0]

            # 选取最接近 fail_ts 的帧作为 at_failure
            at_idx = min(range(len(screencast_frames)), key=lambda i: abs(screencast_frames[i][0] - fail_ts))
            at_frame = screencast_frames[at_idx]

            # 选取 at_failure 之前最近的不同帧作为 pre_failure
            pre_frame: tuple[float, str] | None = None
            for i in range(at_idx - 1, -1, -1):
                cand = screencast_frames[i]
                if cand[1] != at_frame[1]:
                    pre_frame = cand
                    if at_frame[0] - cand[0] >= 200.0:
                        break

            out_dir = Path(extract_dir).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            targets: list[tuple[str, str]] = []
            if pre_frame is not None:
                targets.append(("pre_failure.jpg", pre_frame[1]))
            targets.append(("at_failure.jpg", at_frame[1]))

            for fname, member_path in targets:
                blob = reader.read_bytes(member_path)
                if not blob:
                    continue
                dest = (out_dir / fname).resolve()
                if dest.parent != out_dir:
                    continue
                dest.write_bytes(blob)
                keyframes.append(str(dest))

        # 解析 *.network HAR 条目
        failed_requests: list[dict[str, Any]] = []
        business_errors: list[dict[str, Any]] = []
        xhr_requests: list[dict[str, Any]] = []

        for member in network_members:
            raw = reader.read_bytes(member)
            if not raw:
                continue
            for line in raw.decode("utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                entry = ev.get("snapshot") if isinstance(ev.get("snapshot"), dict) else ev
                req = entry.get("request") if isinstance(entry.get("request"), dict) else {}
                resp = entry.get("response") if isinstance(entry.get("response"), dict) else {}
                url = str(req.get("url") or "")
                if not url:
                    continue
                method = str(req.get("method") or "GET").upper()
                status = 0
                with suppress(TypeError, ValueError):
                    status = int(resp.get("status") or 0)
                failure_text = str(resp.get("_failureText") or entry.get("_failureText") or "").strip()

                content = resp.get("content") if isinstance(resp.get("content"), dict) else {}
                mime_type = str(content.get("mimeType") or "").lower()
                resource_type = str(entry.get("_resourceType") or req.get("_resourceType") or "").lower()

                is_static = bool(_STATIC_EXT_RE.search(url))
                is_api = (
                    resource_type in ("xhr", "fetch")
                    or "json" in mime_type
                    or (not is_static and method in ("POST", "PUT", "PATCH", "DELETE"))
                )
                is_failed = status >= 400 or (status == 0 and bool(failure_text))

                if not is_api and not is_failed:
                    continue

                raw_text = ""
                sha1 = str(content.get("_sha1") or "").strip()
                if sha1 and _is_safe_sha1_filename(sha1):
                    blob = reader.read_bytes(f"resources/{sha1}")
                    if blob is not None:
                        raw_text = blob.decode("utf-8", errors="replace")
                elif isinstance(content.get("text"), str):
                    txt = content["text"]
                    if content.get("encoding") == "base64":
                        with suppress(Exception):
                            raw_text = base64.b64decode(txt).decode("utf-8", errors="replace")
                    else:
                        raw_text = txt

                parsed_json: Any = None
                redacted_body: Any = ""
                if raw_text:
                    stripped = raw_text.lstrip()
                    if "json" in mime_type or stripped.startswith(("{", "[")):
                        try:
                            parsed_json = json.loads(raw_text)
                            redacted_body = _redact_trace(parsed_json)
                        except json.JSONDecodeError:
                            redacted_body = _redact_trace(raw_text[:2000])
                    else:
                        redacted_body = _redact_trace(raw_text[:2000])

                biz_err = (
                    _extract_biz_error(parsed_json)
                    if (200 <= status < 300 and parsed_json is not None)
                    else None
                )

                req_body: Any = None
                post_data = req.get("postData") if isinstance(req.get("postData"), dict) else None
                if post_data:
                    pd_text = str(post_data.get("text") or "")
                    if pd_text:
                        try:
                            req_body = _redact_trace(json.loads(pd_text))
                        except json.JSONDecodeError:
                            req_body = _redact_trace(pd_text[:1500])

                net_record = {
                    "method": method,
                    "url": url,
                    "status": status,
                    "mime_type": mime_type[:100],
                    "duration_ms": round(float(entry.get("time") or 0.0), 2)
                    if isinstance(entry.get("time"), (int, float))
                    else None,
                    "failure_text": failure_text[:300],
                    "request_headers": _redact_har_headers(req.get("headers")),
                    "request_body": req_body,
                    "response_headers": _redact_har_headers(resp.get("headers")),
                    "response_body": redacted_body,
                    "business_error": biz_err,
                }

                if is_failed and len(failed_requests) < 20:
                    failed_requests.append(net_record)
                if biz_err is not None and len(business_errors) < 20:
                    business_errors.append(net_record)
                if is_api:
                    xhr_requests.append(net_record)

        recent_requests = xhr_requests[-10:]

        # 清理内部时间戳字段或保留紧凑结构
        cleaned_actions = [
            {
                "api_name": a["api_name"],
                "selector": a["selector"],
                "params": a["params"],
                "duration_ms": a["duration_ms"],
                "error": a["error"],
                "logs": a["logs"],
                "stack": a["stack"],
            }
            for a in selected_actions
        ]
        cleaned_failed = (
            {
                "api_name": failed_action["api_name"],
                "selector": failed_action["selector"],
                "params": failed_action["params"],
                "duration_ms": failed_action["duration_ms"],
                "error": failed_action["error"],
                "logs": failed_action["logs"],
                "stack": failed_action["stack"],
            }
            if failed_action is not None
            else None
        )

        triage_hint = _compute_triage_hint(
            actions=cleaned_actions,
            failed_action=cleaned_failed,
            page_errors=page_errors,
            failed_requests=failed_requests,
            business_errors=business_errors,
        )

        out = {
            "ok": True,
            "trace_path": str(tp),
            "actions": cleaned_actions,
            "failed_action": cleaned_failed,
            "console_errors": console_errors,
            "console_warnings": console_warnings,
            "page_errors": page_errors,
            "dom_alerts": {
                "modals": modals,
                "toasts": toasts,
                "form_errors": form_errors,
            },
            "failed_requests": failed_requests,
            "business_errors": business_errors,
            "recent_requests": recent_requests,
            "keyframes": keyframes,
            "triage_hint": triage_hint,
            "truncated": reader.truncated,
        }
        if reader.skipped_unsafe:
            out["skipped_unsafe_members"] = reader.skipped_unsafe[:20]
        return out

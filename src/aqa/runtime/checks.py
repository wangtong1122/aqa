"""断言 API。每次断言都会记录到证据里，形成“按预期”的判定结果。"""

from __future__ import annotations

import re
from typing import Any

from aqa.runtime.context import RunContext


class ExpectationFailed(AssertionError):
    pass


def _short(value: Any, limit: int = 500) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _evaluate(actual: Any, op: str, expected: Any) -> bool:
    if op == "==":
        return actual == expected
    if op == "!=":
        return actual != expected
    if op == "<":
        return actual < expected
    if op == "<=":
        return actual <= expected
    if op == ">":
        return actual > expected
    if op == ">=":
        return actual >= expected
    if op == "in":
        return actual in expected
    if op == "not_in":
        return actual not in expected
    if op == "contains":
        return expected in actual
    if op == "not_contains":
        return expected not in actual
    if op == "matches":
        return re.search(str(expected), str(actual)) is not None
    if op == "is_true":
        return bool(actual) is True
    if op == "is_false":
        return bool(actual) is False
    if op == "is_none":
        return actual is None
    if op == "is_not_none":
        return actual is not None
    if op == "len==":
        return len(actual) == expected
    if op == "len>=":
        return len(actual) >= expected
    if op == "len<=":
        return len(actual) <= expected
    if op == "subset_of":
        return set(actual) <= set(expected)
    if op == "disjoint_from":
        return set(actual).isdisjoint(set(expected))
    raise ValueError(f"不支持的操作符 {op}")


def check(exp_id: str, actual: Any, op: str, expected: Any = None, note: str = "") -> None:
    """通用断言：check("E1", resp.status_code, "==", 403)。"""
    try:
        passed = _evaluate(actual, op, expected)
        error = None
    except Exception as exc:  # noqa: BLE001
        passed, error = False, f"{type(exc).__name__}: {exc}"
    ctx = RunContext.get()
    # 先记录再抛错，保证中断测试的那条断言也有实际值和预期值可供诊断。
    ctx.record_expectation(
        {"expectation_id": exp_id, "kind": "check", "op": op, "expected": _short(expected),
         "actual": _short(actual), "passed": passed, "note": note, "error": error}
    )
    if not passed:
        raise ExpectationFailed(
            f"[{exp_id}] 预期不满足: actual {op} expected 不成立\n  actual  = {_short(actual)}\n  expected= {_short(expected)}"
            + (f"\n  note: {note}" if note else "") + (f"\n  error: {error}" if error else "")
        )


def check_ui(exp_id: str, locator: Any, state: str, expected: Any = None, timeout_ms: int = 8000, note: str = "") -> None:
    """页面断言（基于 Playwright expect，自动等待）：check_ui("E2", page.get_by_text("无权限"), "visible")。"""
    from playwright.sync_api import expect

    ctx = RunContext.get()
    error = None
    try:
        e = expect(locator)
        if state == "visible":
            e.to_be_visible(timeout=timeout_ms)
        elif state == "hidden":
            e.to_be_hidden(timeout=timeout_ms)
        elif state == "text":
            e.to_have_text(expected, timeout=timeout_ms)
        elif state == "contains_text":
            e.to_contain_text(expected, timeout=timeout_ms)
        elif state == "count":
            e.to_have_count(int(expected), timeout=timeout_ms)
        elif state == "enabled":
            e.to_be_enabled(timeout=timeout_ms)
        elif state == "disabled":
            e.to_be_disabled(timeout=timeout_ms)
        elif state == "value":
            e.to_have_value(expected, timeout=timeout_ms)
        elif state == "url_contains":
            # locator 传 page
            # url_contains 按字面子串匹配，转义查询参数中的问号、点号等正则特殊字符。
            expect(locator).to_have_url(re.compile(re.escape(str(expected))), timeout=timeout_ms)
        else:
            raise ValueError(f"不支持的页面状态 {state}")
        passed = True
    except AssertionError as exc:
        passed, error = False, str(exc).splitlines()[0][:500]
    except Exception as exc:  # noqa: BLE001
        passed, error = False, f"{type(exc).__name__}: {str(exc)[:500]}"
    ctx.record_expectation(
        {"expectation_id": exp_id, "kind": "check_ui", "op": state, "expected": _short(expected),
         "actual": None, "passed": passed, "note": note, "error": error, "locator": _short(locator, 200)}
    )
    if not passed:
        raise ExpectationFailed(f"[{exp_id}] 页面预期不满足（{state} {_short(expected)}）: {error}")

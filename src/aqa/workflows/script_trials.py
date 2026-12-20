"""生成与自愈共用的脚本读取、断言预检和隔离试跑工具。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool

from aqa.execution import format_run_for_agent
from aqa.guard.assertions import (
    CHECK_OPS,
    UI_STATES,
    analyze_script,
    compare_for_heal,
    verify_runtime_execution,
)
from aqa.models import AssertionRef, TestPoint
from aqa.workflows.runtime_bridge import _resolve_workdir_file, _src_hash, _text, emit_task_event


def runtime_guide(*, browser: bool) -> str:
    ui = (
        f"""
- page_as(alias=None, base="web", path="") 返回同步 Playwright Page。UI 预期必须真实驱动 page_as。
- check_ui(exp_id, locator, state, expected=None, timeout_ms=8000, note="")，state 为 {" ".join(sorted(UI_STATES))}。
  url_contains 传 page。"""
        if browser
        else ""
    )
    checks = "check, check_ui" if browser else "check"
    return f"""
## 当前沙箱的 pytest 接口（直接使用，禁止用 inspect、临时测试或读取框架内部源码探测）
- `from aqa.runtime import {checks}`。模块常量 TEST_POINT_ID 填用例编号。夹具直接写在 test_ 函数参数中。
- api(alias=None, base="api") 返回同步 httpx.Client。
  匿名传 None，登录传项目账号别名。base 使用 project.json 的入口编码。{ui}
- db.query(name, sql, params=None) 返回字典列表，db.scalar(name, sql, params=None) 返回单值。仅只读。
- aqa.unique(label="") 生成唯一值，造数后立即 aqa.register_cleanup(fn, label="") 登记无参清理函数，逆序执行。
  aqa.prepare(create, remove) 返回新记录并登记 remove(record)。并发测试用 aqa.race_burst(target, count=10)。
- check(exp_id, actual, op, expected=None, note="")，op 为 {" ".join(sorted(CHECK_OPS))}。
  断言失败立即抛错。每项用字面量编号，实际值取自真实观测；关键值要在对应 expected 中体现，写在注释或 note 中无效。
  例如关键值 method=GET 可用 check("E1", f"method={{response.request.method}}", "==", "method=GET")，同时保留其他业务断言。
- 只查语法、预期覆盖和断言约束时用 mcp__aqa__preflight_script。完整脚本直接调 mcp__aqa__run_tests，内置相同预检，无需先调两次。
  预检通过不代表执行成功。被测系统的页面、接口和库表仍须按需真实取证。
"""


def read_script(args: dict[str, Any], workdir: Path, default_file: str = "") -> str:
    if args.get("source_code"):
        if args.get("file_path"):
            raise ValueError("请只提供 file_path 或 source_code 其中一项")
        return str(args["source_code"])
    rel = str(args.get("file_path") or default_file).strip()
    if not rel:
        raise ValueError("请提供工作区脚本 file_path 或 source_code")
    try:
        path = _resolve_workdir_file(workdir, rel)
    except ValueError as exc:
        raise ValueError(f"脚本路径越界：{rel}") from exc
    if not path.is_file():
        raise ValueError(f"未找到工作区脚本文件：{rel}")
    return path.read_text(encoding="utf-8")


def make_trial_tools(
    *,
    task_id: str,
    tp: TestPoint,
    filename: str,
    ctx_state: dict[str, Any],
    execute: Callable[[str, str], Awaitable[tuple[Any, Path]]],
    last_runs: dict[str, Any],
    old_refs: list[AssertionRef] | None = None,
) -> list[Any]:
    schema = {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": f"工作区相对路径，默认 {filename}"},
            "source_code": {"type": "string", "description": "内联源码，与 file_path 二选一"},
        },
    }

    async def evaluate(args: dict[str, Any], *, run: bool) -> dict[str, Any]:
        try:
            src = read_script(args, ctx_state["workdir"], filename)
        except (OSError, ValueError) as exc:
            return _text({"accepted": False, "executed": False, "errors": [str(exc)]}, is_error=True)
        analysis = analyze_script(src, tp)
        errors = analysis.errors
        if analysis.ok and old_refs is not None:
            errors = compare_for_heal(old_refs, analysis.assertions)
        if errors or not run:
            if errors:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tp.id} 静态预检未通过，未启动 pytest：{'；'.join(errors[:3])}",
                    {"case_code": tp.id, "stage": "preflight", "errors": errors},
                )
            return _text(
                {
                    "stage": "preflight",
                    "accepted": not errors,
                    "executed": False,
                    "errors": errors,
                    "warnings": analysis.warnings,
                    "assertions": [a.model_dump() for a in analysis.assertions],
                    "hint": "请按锁定预期修正脚本后重试" if errors else "仅静态通过，仍需真实试跑",
                },
                is_error=bool(errors),
            )

        rec, ev_dir = await execute(src, "script_trial")
        last_runs[_src_hash(src)] = rec
        runtime_errs = verify_runtime_execution(tp, rec)
        emit_task_event(
            task_id,
            "script_trial",
            f"{tp.id} 试跑完成（run={rec.id}, exit={rec.exit_code}, 运行期门禁={'通过' if not runtime_errs else f'{len(runtime_errs)} 项待修'}）",
            {"case_code": tp.id, "run_id": rec.id, "exit_code": rec.exit_code, "summary": rec.summary},
        )
        return _text(
            {
                "executed": True,
                "run_id": rec.id,
                "exit_code": rec.exit_code,
                "summary": rec.summary,
                "runtime_errors": runtime_errs,
                "evidence_dir": str(ev_dir),
                "report": format_run_for_agent(rec),
            }
        )

    @tool(
        "preflight_script",
        "只做 AST、锁定预期和自愈断言预检，不执行脚本、不启动 pytest、不产生通过证据。",
        schema,
    )
    async def preflight(args: dict[str, Any]) -> dict[str, Any]:
        return await evaluate(args, run=False)

    @tool(
        "run_tests",
        "自动预检完整脚本，通过后隔离实跑并核验断言，证据在 evidence/<run_id>/。禁止用于探测框架。",
        schema,
    )
    async def run_tests(args: dict[str, Any]) -> dict[str, Any]:
        return await evaluate(args, run=True)

    return [preflight, run_tests]

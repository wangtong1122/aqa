"""断言守卫：静态分析生成的 pytest 脚本与运行期核验，保证“测什么”不被削弱且真实命中。

约定（见 skills/pytest-script/SKILL.md）：脚本中每条预期必须用运行时提供的
  check("E1", actual, "==", expected)            # 通用断言
  check_ui("E2", locator, "visible")             # 页面断言（带自动等待）
来表达，第一个参数是测试点里的预期编号。守卫据此检查：
  1. 每条已锁定的预期至少有一条断言；不出现未知编号；
  2. 预期的 key_values 必须出现在对应断言的期望值里（防止把 403 改成 200）；
     当函数内使用 db.query/db.scalar 且 check() 与非字面量变量/属性对账时，允许在完整调用表达式与该函数 DB SQL 字面量中核验锚点；
  3. 不允许 skip/xfail、不允许用 try/except 吞掉断言失败；
  4. 自愈前后同一预期的 (操作符, 期望值) 集合必须完全一致；
  5. 运行期核验 verify_runtime_execution：每条预期实际命中 >= 1 次且全部 passed=True，cleanup_results 全部 ok=True。
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from aqa.models import AssertionRef, TestPoint

CHECK_OPS = {
    "==", "!=", "<", "<=", ">", ">=", "in", "not_in", "contains", "not_contains",
    "matches", "is_true", "is_false", "is_none", "is_not_none", "len==", "len>=", "len<=",
    "subset_of", "disjoint_from",
}
UI_STATES = {"visible", "hidden", "text", "contains_text", "count", "enabled", "disabled", "value", "url_contains"}
CHECK_FUNCS = {"check": 2, "check_ui": 2}  # 函数名 -> op 参数位置
DB_QUERY_METHODS = {"query", "scalar"}
_REJECT_HTTP_CODES = {"400", "401", "403", "404", "405", "409", "422", "429", "500"}
_TAUTOLOGY_OPS = {"==", "<=", ">=", "in", "contains", "subset_of"}
_MUTATING_COLLECTION_METHODS = {
    "append", "extend", "add", "update", "insert", "pop", "remove", "setdefault", "clear",
}


@dataclass
class ScriptAnalysis:
    assertions: list[AssertionRef] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class _CheckDetail:
    ref: AssertionRef
    call_src: str
    expected_is_dynamic: bool
    expected_node: ast.AST | None = None


def _func_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _const_str(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _get_arg(call: ast.Call, pos: int, name: str) -> ast.AST | None:
    if len(call.args) > pos:
        return call.args[pos]
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _normalize(text: str) -> str:
    return text.replace('"', "").replace("'", "").replace(" ", "")


def _is_literal_expr(node: ast.AST | None) -> bool:
    """判断 AST 表达式是否为纯字面量（常量、字面量容器、一元常量）。"""
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not, ast.Invert)):
        return _is_literal_expr(node.operand)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_literal_expr(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _is_literal_expr(k)) and _is_literal_expr(v)
            for k, v in zip(node.keys, node.values, strict=False)
        )
    return False


def _extract_string_literals(node: ast.AST) -> list[str]:
    out: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            out.append(sub.value)
    return out


def _collect_target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_collect_target_names(elt))
        return names
    return []


def _literal_collection_contains_200(node: ast.AST | None) -> bool:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and not isinstance(elt.value, bool) and elt.value in (200, "200"):
                return True
    return False


class _Visitor(ast.NodeVisitor):
    def __init__(self, result: ScriptAnalysis):
        self.result = result
        self.func_stack: list[str] = []
        self.try_depth: list[ast.Try] = []
        self.check_details: list[_CheckDetail] = []
        self.uses_browser = False
        self.func_uses_db: set[str] = set()
        self.func_db_sql_literals: dict[str, list[str]] = {}
        self._func_str_vars: dict[str, dict[str, list[str]]] = {}
        self.func_const_vars: dict[str, set[str]] = {}
        self._control_depth = 0

    def _cur_fn(self) -> str:
        return self.func_stack[-1] if self.func_stack else "<module>"

    def _is_const_value(self, node: ast.AST | None, fn: str) -> bool:
        if _is_literal_expr(node):
            return True
        return isinstance(node, ast.Name) and node.id in self.func_const_vars.get(fn, set())

    # -- 结构
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for deco in node.decorator_list:
            src = ast.unparse(deco)
            if any(k in src for k in ("mark.skip", "mark.xfail", "mark.skipif")):
                self.result.errors.append(f"{node.name}: 不允许使用 {src}")
        self.func_stack.append(node.name)
        self._func_str_vars.setdefault(node.name, {})
        self.func_const_vars[node.name] = set()
        prev_ctrl = self._control_depth
        self._control_depth = 0
        self.generic_visit(node)
        self._control_depth = prev_ctrl
        self.func_stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Assign(self, node: ast.Assign) -> None:
        fn = self._cur_fn()
        const_vars = self.func_const_vars.setdefault(fn, set())
        if self.func_stack:
            lits = _extract_string_literals(node.value)
            if lits:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        self._func_str_vars.setdefault(fn, {})[tgt.id] = lits
        is_const_rhs = self._control_depth == 0 and self._is_const_value(node.value, fn)
        for tgt in node.targets:
            if isinstance(tgt, ast.Name):
                if is_const_rhs:
                    const_vars.add(tgt.id)
                else:
                    const_vars.discard(tgt.id)
            elif isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name):
                const_vars.discard(tgt.value.id)
            else:
                for nm in _collect_target_names(tgt):
                    const_vars.discard(nm)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        fn = self._cur_fn()
        const_vars = self.func_const_vars.setdefault(fn, set())
        if node.value is not None:
            if self.func_stack and isinstance(node.target, ast.Name):
                lits = _extract_string_literals(node.value)
                if lits:
                    self._func_str_vars.setdefault(fn, {})[node.target.id] = lits
            if isinstance(node.target, ast.Name):
                if self._control_depth == 0 and self._is_const_value(node.value, fn):
                    const_vars.add(node.target.id)
                else:
                    const_vars.discard(node.target.id)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        fn = self._cur_fn()
        if isinstance(node.target, ast.Name):
            self.func_const_vars.setdefault(fn, set()).discard(node.target.id)
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        self._control_depth += 1
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)
        self._control_depth -= 1

    def visit_For(self, node: ast.For) -> None:
        fn = self._cur_fn()
        const_vars = self.func_const_vars.setdefault(fn, set())
        for nm in _collect_target_names(node.target):
            const_vars.discard(nm)
        self.visit(node.iter)
        self._control_depth += 1
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)
        self._control_depth -= 1

    visit_AsyncFor = visit_For  # type: ignore[assignment]

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        self._control_depth += 1
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)
        self._control_depth -= 1

    def visit_With(self, node: ast.With) -> None:
        fn = self._cur_fn()
        const_vars = self.func_const_vars.setdefault(fn, set())
        for item in node.items:
            if item.optional_vars is not None:
                for nm in _collect_target_names(item.optional_vars):
                    const_vars.discard(nm)
        self.generic_visit(node)

    visit_AsyncWith = visit_With  # type: ignore[assignment]

    def visit_Try(self, node: ast.Try) -> None:
        swallowing = False
        for handler in node.handlers:
            names = ast.unparse(handler.type) if handler.type else ""
            if handler.type is None or any(n in names for n in ("AssertionError", "Exception", "BaseException")):
                reraises = any(isinstance(n, ast.Raise) for n in ast.walk(handler))
                if not reraises:
                    swallowing = True
        self._control_depth += 1
        # 只在受保护的 try 主体内标记断言可能被吞掉。异常处理和收尾代码不受这组 except 保护。
        if swallowing:
            self.try_depth.append(node)
            for stmt in node.body:
                self.visit(stmt)
            self.try_depth.pop()
            for part in (*node.handlers, *node.orelse, *node.finalbody):
                self.visit(part)
        else:
            self.generic_visit(node)
        self._control_depth -= 1

    # -- 调用
    def visit_Call(self, node: ast.Call) -> None:
        name = _func_name(node.func)
        if name == "page_as":
            self.uses_browser = True
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.attr in _MUTATING_COLLECTION_METHODS
        ):
            self.func_const_vars.setdefault(self._cur_fn(), set()).discard(node.func.value.id)
        if name in ("skip", "xfail") and isinstance(node.func, ast.Attribute) and _func_name(node.func.value) == "pytest":
            self.result.errors.append(f"{self._where(node)}: 不允许调用 pytest.{name}()")
        if name in DB_QUERY_METHODS and isinstance(node.func, ast.Attribute):
            fn = self.func_stack[-1] if self.func_stack else "<module>"
            self.func_uses_db.add(fn)
            bucket = self.func_db_sql_literals.setdefault(fn, [])
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                bucket.extend(_extract_string_literals(arg))
                if isinstance(arg, ast.Name):
                    bucket.extend(self._func_str_vars.get(fn, {}).get(arg.id, []))
        if name in CHECK_FUNCS:
            self._record_check(name, node)
        self.generic_visit(node)

    def _where(self, node: ast.AST) -> str:
        fn = self.func_stack[-1] if self.func_stack else "<module>"
        return f"{fn}:L{getattr(node, 'lineno', 0)}"

    def _record_check(self, name: str, node: ast.Call) -> None:
        exp_id = _const_str(_get_arg(node, 0, "exp_id"))
        if not exp_id:
            self.result.errors.append(f"{self._where(node)}: {name}() 第一个参数必须是字面量预期编号，如 \"E1\"")
            return
        if self.try_depth:
            self.result.errors.append(f"{self._where(node)}: {exp_id} 的断言被 try/except 包裹且异常未重新抛出")
        if name == "check":
            actual_node = _get_arg(node, 1, "actual")
            op = _const_str(_get_arg(node, 2, "op"))
            expected_node = _get_arg(node, 3, "expected")
            if op not in CHECK_OPS:
                self.result.errors.append(f"{self._where(node)}: check() 操作符必须是字面量且属于 {sorted(CHECK_OPS)}")
                return
            fn = self._cur_fn()
            if _is_literal_expr(actual_node) or (
                isinstance(actual_node, ast.Name) and actual_node.id in self.func_const_vars.get(fn, set())
            ):
                self.result.errors.append(f"{self._where(node)}: {exp_id} 的 check() 实际值 actual 不能是硬编码常量")
            if (
                actual_node is not None
                and expected_node is not None
                and op in _TAUTOLOGY_OPS
                and _normalize(ast.unparse(actual_node)) == _normalize(ast.unparse(expected_node))
            ):
                self.result.errors.append(
                    f"{self._where(node)}: {exp_id} 的 actual 与 expected 表达式完全相同，属于永真断言"
                )
        else:
            op = _const_str(_get_arg(node, 2, "state"))
            expected_node = _get_arg(node, 3, "expected")
            if op not in UI_STATES:
                self.result.errors.append(f"{self._where(node)}: check_ui() 状态必须是字面量且属于 {sorted(UI_STATES)}")
                return
        expected_src = ast.unparse(expected_node) if expected_node is not None else ""
        ref = AssertionRef(
            expectation_id=exp_id,
            function=self.func_stack[-1] if self.func_stack else "<module>",
            line=node.lineno,
            op=f"{name}:{op}",
            expected=expected_src,
        )
        self.result.assertions.append(ref)
        self.check_details.append(
            _CheckDetail(
                ref=ref,
                call_src=ast.unparse(node),
                expected_is_dynamic=(name == "check" and expected_node is not None and not _is_literal_expr(expected_node)),
                expected_node=expected_node,
            )
        )


def analyze_script(source: str, tp: TestPoint) -> ScriptAnalysis:
    result = ScriptAnalysis()
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        result.errors.append(f"语法错误: {exc}")
        return result
    visitor = _Visitor(result)
    visitor.visit(tree)

    tests = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
    if not tests:
        result.errors.append("脚本中没有 test_ 开头的测试函数")

    if ("ui" in tp.kinds or any(e.check == "ui" for e in tp.expectations)) and not visitor.uses_browser:
        result.errors.append("页面用例必须调用 page_as(...) 驱动浏览器，纯接口脚本无法验证页面操作")

    known = {e.id: e for e in tp.expectations}
    by_exp: dict[str, list[_CheckDetail]] = {}
    for detail in visitor.check_details:
        a = detail.ref
        if a.expectation_id not in known:
            result.errors.append(f"L{a.line}: 未知预期编号 {a.expectation_id}（测试点只有 {sorted(known)}）")
            continue
        by_exp.setdefault(a.expectation_id, []).append(detail)

    for exp_id, expectation in known.items():
        details = by_exp.get(exp_id, [])
        if not details:
            result.errors.append(f"预期 {exp_id} 没有任何 check()/check_ui() 断言：{expectation.text}")
            continue
        haystack_parts = [d.ref.expected for d in details]
        # 当测试函数调用了 db.query/db.scalar 且 check() 将期望值写成非字面量变量/属性表达式时，
        # 允许在完整调用表达式与该函数内 DB SQL 字面量中核验 key_values 锚点（同时仍严格拒绝字面量削弱如 403 -> 200）。
        for d in details:
            if d.expected_is_dynamic and d.ref.function in visitor.func_uses_db:
                haystack_parts.append(d.call_src)
                haystack_parts.extend(visitor.func_db_sql_literals.get(d.ref.function, []))
        haystack = _normalize(" ".join(haystack_parts))
        for kv in expectation.key_values:
            if _normalize(kv) not in haystack:
                result.errors.append(
                    f"预期 {exp_id} 的关键值 {kv!r} 没有出现在任何断言的期望值中（当前: {[d.ref.expected for d in details]}）"
                )
        kv_norm = {str(kv).strip() for kv in expectation.key_values}
        if (kv_norm & _REJECT_HTTP_CODES) and "200" not in kv_norm:
            for d in details:
                if d.ref.op == "check:in" and _literal_collection_contains_200(d.expected_node):
                    result.errors.append(
                        f"预期 {exp_id} 要求拒绝/错误状态码，不允许在 in 断言中混入 200 放宽校验"
                    )
    return result


def assertion_signature(assertions: list[AssertionRef]) -> dict[str, Counter]:
    sig: dict[str, Counter] = {}
    for a in assertions:
        sig.setdefault(a.expectation_id, Counter())[(a.op, _normalize(a.expected))] += 1
    return sig


def compare_for_heal(old: list[AssertionRef], new: list[AssertionRef]) -> list[str]:
    """自愈前后对比：同一预期的断言集合（忽略次数）必须一致。返回违规说明列表。"""
    old_sig, new_sig = assertion_signature(old), assertion_signature(new)
    problems = []
    for exp_id in sorted(set(old_sig) | set(new_sig)):
        o, n = set(old_sig.get(exp_id, {})), set(new_sig.get(exp_id, {}))
        if o != n:
            removed = [f"{op} {val}" for op, val in sorted(o - n)]
            added = [f"{op} {val}" for op, val in sorted(n - o)]
            problems.append(f"预期 {exp_id} 的断言发生变化：删除 {removed}，新增 {added}")
    return problems


def _attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def verify_runtime_execution(tp: TestPoint, run: Any) -> list[str]:
    """运行期执行核验：防止空循环/未命中分支 0 执行假通过及 cleanup 报错漏放。

    校验规则：
    1. run.outcomes 非空，且每条 outcome.outcome == "passed"（同时若 exit_code 非 None 则必须为 0）；
    2. tp.expectations 中每条预期 exp.id 在 expectation_results 中至少真实命中 1 次且所有记录 passed is True；
    3. 所有 cleanup_results 中每项 ok is True。
    返回中文错误列表（空列表表示全部校验通过）。
    """
    if run is None:
        return ["缺少脚本运行记录（run 为空），无法核验运行期断言命中情况"]

    errors: list[str] = []
    outcomes = _attr(run, "outcomes", None) or []
    if not outcomes:
        return ["运行记录中没有任何 pytest 用例结果（outcomes 为空），无法确认脚本已真实执行"]

    exit_code = _attr(run, "exit_code", None)
    if exit_code not in (None, 0):
        errors.append(f"pytest 退出码非 0（exit_code={exit_code}），脚本未干净通过")

    # 同一预期可能在循环里执行多次。分别计数才能区分从未执行、全部通过和部分失败。
    hit_counts: Counter[str] = Counter()
    pass_counts: Counter[str] = Counter()
    fail_counts: Counter[str] = Counter()

    for o in outcomes:
        nodeid = str(_attr(o, "nodeid", "<unknown>"))
        outcome = str(_attr(o, "outcome", ""))
        if outcome != "passed":
            errors.append(f"用例 {nodeid} 运行结果未通过（outcome={outcome}）")

        exp_results = _attr(o, "expectation_results", None) or []
        for rec in exp_results:
            eid = str(_attr(rec, "expectation_id", "") or _attr(rec, "id", ""))
            passed = _attr(rec, "passed", None)
            if eid:
                hit_counts[eid] += 1
                if passed is True:
                    pass_counts[eid] += 1
                else:
                    fail_counts[eid] += 1
            elif passed is not True:
                errors.append(f"用例 {nodeid} 存在未通过的匿名断言记录（passed={passed}）")

        cleanups = _attr(o, "cleanup_results", None) or []
        for item in cleanups:
            ok_val = _attr(item, "ok", None)
            if ok_val is not True:
                label = str(_attr(item, "label", "") or "cleanup")
                err_msg = str(_attr(item, "error", "") or "未知清理异常")
                errors.append(f"用例 {nodeid} 的数据清理回调「{label}」失败：{err_msg}")

    known_ids = {exp.id for exp in tp.expectations}
    for exp in tp.expectations:
        eid = exp.id
        hits = hit_counts.get(eid, 0)
        passes = pass_counts.get(eid, 0)
        fails = fail_counts.get(eid, 0)
        if hits == 0:
            errors.append(
                f"预期 {eid} 运行期实际执行次数为 0（疑似位于空循环或未命中的 if 分支中，禁止 0 执行假通过）：{exp.text}"
            )
        elif fails > 0:
            errors.append(f"预期 {eid} 运行期存在失败记录（共命中 {hits} 次，失败 {fails} 次）：{exp.text}")
        elif passes < 1:
            errors.append(f"预期 {eid} 运行期未产生 passed=True 的有效命中记录：{exp.text}")

    for eid, fails in fail_counts.items():
        if eid not in known_ids and fails > 0:
            errors.append(f"运行期存在未登记预期 {eid} 的失败断言记录（失败 {fails} 次）")

    return errors

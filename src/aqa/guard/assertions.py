"""断言守卫：静态分析生成的 pytest 脚本，保证“测什么”不被削弱。

约定（见 skills/pytest-script/SKILL.md）：脚本中每条预期必须用运行时提供的
  check("E1", actual, "==", expected)            # 通用断言
  check_ui("E2", locator, "visible")             # 页面断言（带自动等待）
来表达，第一个参数是测试点里的预期编号。守卫据此检查：
  1. 每条已锁定的预期至少有一条断言；不出现未知编号；
  2. 预期的 key_values 必须出现在对应断言的期望值里（防止把 403 改成 200）；
  3. 不允许 skip/xfail、不允许用 try/except 吞掉断言失败；
  4. 自愈前后同一预期的 (操作符, 期望值) 集合必须完全一致。
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass, field

from aqa.models import AssertionRef, TestPoint

CHECK_OPS = {
    "==", "!=", "<", "<=", ">", ">=", "in", "not_in", "contains", "not_contains",
    "matches", "is_true", "is_false", "is_none", "is_not_none", "len==", "len>=", "len<=",
    "subset_of", "disjoint_from",
}
UI_STATES = {"visible", "hidden", "text", "contains_text", "count", "enabled", "disabled", "value", "url_contains"}
CHECK_FUNCS = {"check": 2, "check_ui": 2}  # 函数名 -> op 参数位置


@dataclass
class ScriptAnalysis:
    assertions: list[AssertionRef] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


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


class _Visitor(ast.NodeVisitor):
    def __init__(self, result: ScriptAnalysis):
        self.result = result
        self.func_stack: list[str] = []
        self.try_depth: list[ast.Try] = []

    # -- 结构
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for deco in node.decorator_list:
            src = ast.unparse(deco)
            if any(k in src for k in ("mark.skip", "mark.xfail", "mark.skipif")):
                self.result.errors.append(f"{node.name}: 不允许使用 {src}")
        self.func_stack.append(node.name)
        self.generic_visit(node)
        self.func_stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Try(self, node: ast.Try) -> None:
        swallowing = False
        for handler in node.handlers:
            names = ast.unparse(handler.type) if handler.type else ""
            if handler.type is None or any(n in names for n in ("AssertionError", "Exception", "BaseException")):
                reraises = any(isinstance(n, ast.Raise) for n in ast.walk(handler))
                if not reraises:
                    swallowing = True
        if swallowing:
            self.try_depth.append(node)
            for stmt in node.body:
                self.visit(stmt)
            self.try_depth.pop()
            for part in (*node.handlers, *node.orelse, *node.finalbody):
                self.visit(part)
        else:
            self.generic_visit(node)

    # -- 调用
    def visit_Call(self, node: ast.Call) -> None:
        name = _func_name(node.func)
        if name in ("skip", "xfail") and isinstance(node.func, ast.Attribute) and _func_name(node.func.value) == "pytest":
            self.result.errors.append(f"{self._where(node)}: 不允许调用 pytest.{name}()")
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
            op = _const_str(_get_arg(node, 2, "op"))
            expected_node = _get_arg(node, 3, "expected")
            if op not in CHECK_OPS:
                self.result.errors.append(f"{self._where(node)}: check() 操作符必须是字面量且属于 {sorted(CHECK_OPS)}")
                return
        else:
            op = _const_str(_get_arg(node, 2, "state"))
            expected_node = _get_arg(node, 3, "expected")
            if op not in UI_STATES:
                self.result.errors.append(f"{self._where(node)}: check_ui() 状态必须是字面量且属于 {sorted(UI_STATES)}")
                return
        expected_src = ast.unparse(expected_node) if expected_node is not None else ""
        self.result.assertions.append(
            AssertionRef(
                expectation_id=exp_id,
                function=self.func_stack[-1] if self.func_stack else "<module>",
                line=node.lineno,
                op=f"{name}:{op}",
                expected=expected_src,
            )
        )


def analyze_script(source: str, tp: TestPoint) -> ScriptAnalysis:
    result = ScriptAnalysis()
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        result.errors.append(f"语法错误: {exc}")
        return result
    _Visitor(result).visit(tree)

    tests = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
    if not tests:
        result.errors.append("脚本中没有 test_ 开头的测试函数")

    known = {e.id: e for e in tp.expectations}
    by_exp: dict[str, list[AssertionRef]] = {}
    for a in result.assertions:
        if a.expectation_id not in known:
            result.errors.append(f"L{a.line}: 未知预期编号 {a.expectation_id}（测试点只有 {sorted(known)}）")
            continue
        by_exp.setdefault(a.expectation_id, []).append(a)

    for exp_id, expectation in known.items():
        refs = by_exp.get(exp_id, [])
        if not refs:
            result.errors.append(f"预期 {exp_id} 没有任何 check()/check_ui() 断言：{expectation.text}")
            continue
        haystack = _normalize(" ".join(r.expected for r in refs))
        for kv in expectation.key_values:
            if _normalize(kv) not in haystack:
                result.errors.append(
                    f"预期 {exp_id} 的关键值 {kv!r} 没有出现在任何断言的期望值中（当前: {[r.expected for r in refs]}）"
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

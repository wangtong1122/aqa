"""测试三道守护防线：只读 SQL 守卫、断言防削弱守卫、PreToolUse 守卫。"""

from __future__ import annotations

from pathlib import Path

import pytest

from aqa.guard.assertions import analyze_script, compare_for_heal
from aqa.guard.hooks import GuardPolicy
from aqa.guard.sql import UnsafeSqlError, check_readonly_sql
from aqa.models import Expectation, TestPoint


def _tp() -> TestPoint:
    return TestPoint(
        id="TP-FINOPS-0001",
        project="finops",
        title="项目经理不可查单价",
        actor="pm_lin",
        priority="P0",
        kinds=["api", "permission"],
        steps=["GET /company-api/finops/person-rate/list"],
        expectations=[
            Expectation(id="E1", check="api", text="状态码 403", key_values=["403"]),
            Expectation(id="E2", check="permission", text="不含跨部门 2020", key_values=["2020"]),
        ],
    )


# ---------------------------------------------------------------- SQL 守卫


def test_sql_guard_allows_readonly_and_adds_limit() -> None:
    assert "LIMIT 50" in check_readonly_sql("SELECT id, name FROM t_fin_person", max_rows=50)
    assert check_readonly_sql("SELECT id FROM t_fin_person LIMIT 10", max_rows=50).endswith("LIMIT 10")
    assert check_readonly_sql("SHOW TABLES").upper() == "SHOW TABLES"
    assert check_readonly_sql("DESCRIBE t_fin_person").upper().startswith("DESCRIBE")
    assert "LIMIT" in check_readonly_sql("WITH cte AS (SELECT 1 AS a) SELECT * FROM cte", max_rows=20)


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DELETE FROM t_fin_person",
        "UPDATE t_fin_person SET name='x'",
        "INSERT INTO t_fin_person VALUES (1)",
        "DROP TABLE t_fin_person",
        "SELECT 1; DROP TABLE t_fin_person",
        "SELECT SLEEP(10)",
        "SELECT * FROM t_fin_person INTO OUTFILE '/tmp/x'",
        "GRANT ALL ON *.* TO 'x'",
        "",
    ],
)
def test_sql_guard_blocks_unsafe(bad_sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        check_readonly_sql(bad_sql)


# ---------------------------------------------------------------- 断言守卫


GOOD_SCRIPT = """
from aqa.runtime import check

TEST_POINT_ID = "TP-FINOPS-0001"

def test_rate_denied(api):
    r = api("pm_lin").get("/company-api/finops/person-rate/list")
    check("E1", r.status_code, "==", 403)
    check("E2", r.json().get("dept_ids", []), "disjoint_from", [2020, 2021])
"""


def test_assertion_guard_accepts_good_script() -> None:
    res = analyze_script(GOOD_SCRIPT, _tp())
    assert res.ok, res.errors
    assert len(res.assertions) == 2


def test_ui_mix_cannot_substitute_a_pure_api_script() -> None:
    point = _tp()
    point.kinds.append("ui")
    result = analyze_script(GOOD_SCRIPT + "\n# page_as(None)", point)
    assert any("page_as" in error for error in result.errors)


def test_assertion_guard_rejects_weakened_key_value() -> None:
    weakened = GOOD_SCRIPT.replace("403", "200")
    res = analyze_script(weakened, _tp())
    assert not res.ok
    assert any("403" in e for e in res.errors)


def test_assertion_guard_rejects_missing_expectation_skip_and_swallowed_try() -> None:
    missing_e2 = """
from aqa.runtime import check
TEST_POINT_ID = "TP-FINOPS-0001"
def test_x(api):
    check("E1", 403, "==", 403)
"""
    assert not analyze_script(missing_e2, _tp()).ok

    swallowed = """
from aqa.runtime import check
TEST_POINT_ID = "TP-FINOPS-0001"
def test_x():
    try:
        check("E1", 200, "==", 403)
    except AssertionError:
        pass
    check("E2", [], "disjoint_from", [2020])
"""
    res = analyze_script(swallowed, _tp())
    assert not res.ok
    assert any("try/except" in e for e in res.errors)

    skipped = """
import pytest
from aqa.runtime import check
TEST_POINT_ID = "TP-FINOPS-0001"
@pytest.mark.skip(reason="先跳过")
def test_x():
    check("E1", 403, "==", 403)
    check("E2", [], "disjoint_from", [2020])
"""
    assert not analyze_script(skipped, _tp()).ok


def test_compare_for_heal_allows_how_blocks_what() -> None:
    tp = _tp()
    a1 = analyze_script(GOOD_SCRIPT, tp)
    # 改请求路径/参数（怎么做），断言不变 -> 允许
    healed_ok = GOOD_SCRIPT.replace("/company-api/finops/person-rate/list", "/company-api/finops/v2/person-rate/list")
    a2 = analyze_script(healed_ok, tp)
    assert compare_for_heal(a1.assertions, a2.assertions) == []

    # 把 == 403 放宽为 in [403, 200] -> 拦截
    healed_weak = GOOD_SCRIPT.replace('check("E1", r.status_code, "==", 403)', 'check("E1", r.status_code, "in", [403, 200])')
    a3 = analyze_script(healed_weak, tp)
    problems = compare_for_heal(a1.assertions, a3.assertions)
    assert problems and "E1" in problems[0]


# ---------------------------------------------------------------- PreToolUse 守卫


def test_hook_guard_boundaries(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    work = tmp_path / "work"
    repo.mkdir()
    work.mkdir()
    policy = GuardPolicy(read_roots=[repo], write_roots=[work], cwd=work)

    # 放行：读代码库、写工作目录
    assert policy.evaluate("Read", {"file_path": str(repo / "app.py")}) is None
    assert policy.evaluate("Write", {"file_path": str(work / "test_a.py")}) is None

    # 拒绝：写代码库、读 .env、跑 pytest/curl/printenv/mysql
    assert policy.evaluate("Write", {"file_path": str(repo / "app.py")}) is not None
    assert policy.evaluate("Read", {"file_path": str(repo / ".env")}) is not None
    assert policy.evaluate("Read", {"file_path": "/etc/passwd"}) is not None
    assert policy.evaluate("Bash", {"command": "pytest test_a.py"}) is not None
    assert policy.evaluate("Bash", {"command": "curl http://127.0.0.1:9000"}) is not None
    assert policy.evaluate("Bash", {"command": "printenv"}) is not None
    assert policy.evaluate("Bash", {"command": "mysql -uroot"}) is not None
    assert policy.evaluate("Bash", {"command": "git push origin main"}) is not None

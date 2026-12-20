"""列表查询次数、兼容响应、分页范围与入队事务。"""

from contextlib import contextmanager

from sqlalchemy import event, select

from aqa.db.session import get_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    DefectCaseLinkRow,
    DefectObservationRow,
    DefectRow,
    OutboxRow,
    VersionRow,
)
from aqa.db.tables import (
    TestCaseRow as Case,
)
from aqa.db.tables import (
    TestScriptRow as Script,
)

pytest_plugins = ["tests.test_project_skills"]
ROOT = "/api/v1/projects/orders"
VERSION = ROOT + "/versions/v1"


@contextmanager
def queries():
    statements = []
    engine = get_engine()

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    # 只统计被测请求期间的查询。即使断言失败也要移除监听器，避免后续测试重复计数。
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def seed():
    with session_scope() as db:
        baseline = db.scalar(select(VersionRow.id).filter_by(project_id="orders", is_baseline=True))
        db.add_all(VersionRow(id=v, name=v, project_id="orders") for v in ("v1", "v2"))
        db.flush()
        for i in range(13):
            db.add(
                Case(
                    id=f"c{i}",
                    code=f"T{i:02}",
                    title="边界",
                    project_id="orders",
                    version_id="v1" if i < 12 else "v2",
                    status="approved",
                    priority="P0",
                    steps=["步骤"],
                    baseline_regression=(i == 0),
                    in_regression=True,
                )
            )
        db.flush()
        for i in range(12):
            if i != 2:
                for v in (2, 1):
                    db.add(
                        Script(test_case_id=f"c{i}", filename="case.py", version=v, source_code=f"source{v}")
                    )
            db.add(
                DefectRow(
                    id=f"d{i}",
                    code=f"D{i}",
                    title="缺陷",
                    project_id="orders",
                    version_id="v1",
                    test_case_id=f"c{i}",
                    related_defect_ids=["d0"],
                    evidence=["原始证据"],
                    steps=["复现"],
                )
            )
        db.flush()
        for i in range(12):
            db.add(DefectCaseLinkRow(defect_id=f"d{i}", test_case_id="c1"))
            db.add(DefectObservationRow(defect_id=f"d{i}", attempt_id=f"a{i}"))
        return baseline


def test_case_list_and_baseline_are_batched(client):
    baseline = seed()
    path = VERSION + "/test-cases"
    with queries() as sql:
        rows = client.get(path).json()
    assert len(rows) == 12
    assert rows[0]["latest_script"]["source_code"] == "source2"
    assert rows[2]["latest_script"] is None
    assert sum("FROM test_scripts" in s for s in sql) == 1
    with queries() as sql:
        pool = client.get(ROOT + "/baseline-regression").json()
    assert len(pool["items"]) == 1 and len(pool["candidates"]) == 12
    short = client.get(ROOT + "/baseline-regression", params={"summary": True}).json()
    assert "source_code" not in short["items"][0]["latest_script"]
    assert "steps" not in short["candidates"][0]
    assert sum("FROM test_scripts" in s for s in sql) == 1
    with queries() as sql:
        page = client.get(path, params={"limit": 3, "offset": 1, "summary": True}).json()
    assert [r["id"] for r in page] == ["c1", "c2", "c3"]
    assert "steps" not in page[0] and "source_code" not in page[0]["latest_script"]
    # 同时检查 SQL 投影，避免接口仅在序列化时隐藏大字段，数据库仍加载完整脚本和步骤。
    assert all("test_scripts.source_code" not in s and "test_cases.steps" not in s for s in sql)
    with queries() as sql:
        index = client.get(path, params={"index_only": True}).json()
    assert len(index) == 12 and set(index[0]) == {"id", "code", "title", "module", "requirement_id"}
    assert not any("test_scripts" in stmt or "test_cases.trace" in stmt for stmt in sql)
    ids = ["c1", "c3", "c12"]
    filtered = client.get(path, params={"summary": True, "ids": ids, "limit": len(ids)}).json()
    assert [row["id"] for row in filtered] == ["c1", "c3"]
    assert client.get(path + "/c1").json() == rows[1]
    assert client.get(path + "/c12").status_code == 404
    assert client.get(f"{ROOT}/versions/{baseline}/test-cases/c12").status_code == 200
    assert client.get(path, params={"offset": -1}).status_code == 422
    assert client.get(path, params={"limit": 0}).status_code == 422
    assert client.get(path, params={"priority": "P1", "limit": 10}).json() == []


def test_case_page_uses_ids_from_combined_filters(client):
    seed()
    path = VERSION + "/test-cases"
    with session_scope() as db:
        for i in (0, 1, 2, 3):
            db.get(Case, f"c{i}").status = "in_review"
        db.get(Case, "c1").priority = "P1"
        db.get(Case, "c2").dimension = "ux"

    filters = {"priority": "P0", "dimension": "functional", "status": "in_review"}
    index = client.get(path, params={**filters, "index_only": True}).json()
    ids = [row["id"] for row in index]
    assert ids == ["c0", "c3"]
    page = client.get(path, params={"summary": True, "ids": ids, "limit": len(ids)}).json()
    assert [row["id"] for row in page] == ids
    assert all(row[key] == value for row in page for key, value in filters.items())


def test_defect_list_and_detail(client):
    seed()
    path = VERSION + "/defects"
    with queries() as sql:
        data = client.get(path).json()
    rows = data["items"]
    assert len(rows) == 12
    # 每种关联数据只允许一次批量读取，防止列表退化为按缺陷逐条查询。
    for table in ("defect_case_links", "defect_observations", "test_cases"):
        assert sum(f"FROM {table}" in s for s in sql) == 1
    assert sum("FROM defects" in s for s in sql) <= 2
    for row in rows:
        assert row["related_defects"][0]["id"] == "d0"
        assert row["observation_count"] == 1
        assert row["linked_case_ids"] == list(dict.fromkeys(["c1", row["test_case_id"]]))
        assert row["evidence"] == ["原始证据"]
    with queries() as sql:
        page = client.get(path, params={"summary": True, "limit": 4, "offset": 2}).json()
    assert page["defect_types"] == data["defect_types"]
    assert [r["id"] for r in page["items"]] == [r["id"] for r in rows[2:6]]
    assert all("defects.evidence" not in s and "defects.steps" not in s for s in sql)
    assert client.get(path + "/" + rows[0]["id"]).json() == rows[0]
    assert client.get(ROOT + "/versions/v2/defects/d0").status_code == 404
    assert client.get(path, params={"limit": 5, "status": "closed"}).json()["items"] == []


def test_queue_rollback_is_owned_by_caller(client):
    from aqa.coordination.queue import enqueue_many

    with session_scope() as db:
        task = AgentTaskRow(id="aborted", project_id="orders", workflow="case_design")
        db.add(task)
        enqueue_many(db, task)
        db.flush()
        assert db.get(OutboxRow, task.id)
        db.rollback()
    with session_scope() as db:
        assert db.get(AgentTaskRow, "aborted") is None
        assert db.get(OutboxRow, "aborted") is None


def test_large_case_lists_chunk_and_preserve_empty_scope(client):
    from aqa.db.repositories.cases import approved_cases
    from aqa.db.repositories.lists import latest_scripts

    seed()
    with session_scope() as db:
        assert list(db.scalars(approved_cases("orders", "v1", []))) == []
        assert len(list(db.scalars(approved_cases("orders", "v1")))) == 12
        # 两个真实 ID 分处不同批次，重复条目只需要一次读取。
        ids = ["c0", *(f"absent-{n}" for n in range(950)), "c1", "c0"]
        with queries() as statements:
            scripts = latest_scripts(db, ids)
        assert len(statements) == 2
        assert {key: row.version for key, row in scripts.items()} == {"c0": 2, "c1": 2}


def test_project_summary_query_count_and_latest_version(client):
    from aqa.db.tables import AppSurfaceRow, ProjectRow

    with session_scope() as db:
        db.add_all(ProjectRow(id=f"p{i}", code=f"P{i}", name=f"Project {i}") for i in range(18))
        db.flush()
        db.add(AppSurfaceRow(project_id="orders", code="web", name="Web", kind="web", base_url="http://localhost"))
        db.add(VersionRow(project_id="orders", name="v1", id="v1"))
    with queries() as sql:
        summaries = client.get("/api/v1/projects").json()
    assert len(summaries) == 20
    by_id = {row["id"]: row for row in summaries}
    assert by_id["orders"]["latest_version"] == {"id": "v1", "name": "v1"}
    assert by_id["orders"]["version_count"] == 2
    assert by_id["other"]["latest_version"] is not None
    assert by_id["p0"]["latest_version"] is None
    for pid in ("orders", "other", "p0"):
        detail = client.get("/api/v1/projects/" + pid).json()
        assert by_id[pid] == {k: detail[k] for k in by_id[pid]}
    assert len(sql) == 2, f"project list issued {len(sql)} SELECTs"
    assert not any("credentials_encrypted" in statement or "versions.description" in statement for statement in sql)

    account = {"username": "listqa", "password": "testpass"}
    client.post("/api/v1/auth/users", json={**account, "display_name": "QA", "project_ids": ["orders"]}).raise_for_status()
    login = client.post("/api/v1/auth/login", json=account).json()
    client.headers["Authorization"] = "Bearer " + login["access_token"]
    assert client.get("/api/v1/projects").json() == [by_id["orders"]]

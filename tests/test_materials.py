from types import SimpleNamespace

import pytest

from aqa.db.session import session_scope
from aqa.db.tables import TestCaseRow as Case
from aqa.materials import prepare_files, snapshot
from aqa.reports import collect_version_stats
from aqa.runtime.context import RunContext

pytest_plugins = ["tests.test_release_evidence"]


@pytest.fixture
def material_case(release):
    client, version, manifest, result = release
    return (
        client,
        f"/api/v1/projects/tqg/versions/{version.id}/test-cases/{result.test_case_id}/materials",
        version,
        manifest,
        result,
    )


def test_frozen_inputs_and_gate(material_case, tmp_path, monkeypatch):
    api, path, version, manifest, result = material_case
    data = b'{"ids":["{{unique}}","{{unique}}","{{run_id}}"]}'
    before = api.post(path, files={"file": ("data.json", data)})
    before.raise_for_status()
    with session_scope() as db:
        case = db.get(Case, result.test_case_id)
        spec = snapshot(db, [case])
        gate = collect_version_stats(db, "tqg", version.id, manifest_id=manifest.id)["gate"]
        assert gate["decision"] == "BLOCK"
        assert gate["blocking_reasons"][0]["code"] == "MATERIALS_CHANGED"
    assert api.post(path, files={"file": ("data.json", data)}).json() == before.json()
    after = api.post(path, files={"file": ("data.json", b"{}")}).json()
    assert len(api.get(path).json()) == 2
    assert api.get(path + "/" + before.json()["id"]).content == data
    assert api.delete(path + "/" + after["id"]).status_code == 200
    assert all(f["retired_at"] for f in api.get(path).json())
    prepare_files(tmp_path, spec)
    monkeypatch.setenv("AQA_INPUT_DIR", str(tmp_path))
    ctx = RunContext(SimpleNamespace(environment=SimpleNamespace(data_prefix="QA")), tmp_path / "run-x")
    ctx.begin_test("test[1]", case.code)
    a, b, c = ctx.data()["ids"]
    assert a == b == ctx.data()["ids"][0] and c == "run-x"
    ctx.begin_test("test[2]", case.code)
    assert a != ctx.data()["ids"][0]
    ctx.begin_test("other", "other")
    with pytest.raises(FileNotFoundError):
        ctx.material("data.json")


def test_invalid_files_and_scope(material_case):
    api, path, *_ = material_case
    for name, data in (
        ("tool.py", "abc"),
        ("../x.pdf", "invalid"),
        ("callback.json", "{}"),
        ("data.json", "[]"),
        ("x.pdf", ""),
    ):
        assert api.post(path, files={"file": (name, data)}).status_code == 422
    assert api.get(path.replace("/tqg/", "/unknown/")).status_code == 404


def test_data_cleanup_continues_after_error(tmp_path):
    ctx = RunContext(SimpleNamespace(), tmp_path)
    ctx.begin_test("create", "test")
    removed = []
    assert ctx.prepare(lambda: "parent", removed.append) == "parent"
    ctx.prepare(lambda: "child", removed.append)
    ctx.register_cleanup(lambda: int("invalid"), "broken")
    assert [r["ok"] for r in ctx.run_cleanups()] == [False, True, True]
    assert removed == ["child", "parent"]
    assert ctx.run_cleanups() == []


def test_account_lock_partial_timeout_closes_session(monkeypatch):
    import sqlalchemy

    from aqa.runtime.db import execution_accounts

    calls = []

    class Connection:
        def __enter__(self):
            return self

        def scalar(self, sql, params):
            calls.append(params["key"])
            return int(len(calls) == 1)

        def __exit__(self, *args):
            calls.append("closed")

    monkeypatch.setenv("AQA_DATABASE_URL", "mysql+pymysql://localhost/test")
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *a, **kw: SimpleNamespace(connect=Connection))
    with (
        pytest.raises(TimeoutError, match="seller"),
        execution_accounts("orders", ["seller", "buyer", "buyer"]),
    ):
        pytest.fail("should not enter")
    assert len(calls) == 3 and calls[-1] == "closed"


def test_new_file_needs_adapter_same_name_only_needs_rerun(material_case, tmp_path):
    import json

    from sqlalchemy import select

    from aqa.db.tables import TestScriptRow as Script
    from aqa.quality_gates import select_executable_scripts
    from aqa.workflows.runtime_bridge import _run_pytest_with_project_cfg, db_to_project_config

    api, path, version, _, result = material_case
    api.post(path, files={"file": ("a.csv", "first")}).raise_for_status()
    with session_scope() as db:
        case = db.get(Case, result.test_case_id)
        assert select_executable_scripts(db, [case]).stale[0].reason_code == "SCRIPT_STALE_MATERIALS"
        script = db.scalar(select(Script).filter_by(test_case_id=case.id))
        script.created_by = {"materials": ["a.csv"]}
    api.post(path, files={"file": ("a.csv", "second")}).raise_for_status()
    with session_scope() as db:
        assert case.id in select_executable_scripts(db, [case]).runnable
        cfg, env = db_to_project_config(db, "tqg", version.id)
        env["AQA_INPUT_SPEC"] = json.dumps(snapshot(db, [case]))
    fp = tmp_path / "test_ignore.py"
    fp.write_text(f"TEST_POINT_ID={case.code!r}\ndef test_ignore(aqa):\n    pass\n")
    run = _run_pytest_with_project_cfg(cfg, env, "tqg", [fp], "script_trial")
    assert run.exit_code != 0 and "未读取指定物料" in run.outcomes[0].message
    fp.write_text(
        f"TEST_POINT_ID={case.code!r}\ndef test_use(aqa):\n    assert aqa.material('a.csv').read_text()=='second'\n"
    )
    run = _run_pytest_with_project_cfg(cfg, env, "tqg", [fp], "script_trial")
    assert run.exit_code == 0 and run.outcomes[0].outcome == "passed"

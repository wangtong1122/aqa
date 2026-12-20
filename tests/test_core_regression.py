"""核心回归复用子版本已经验证的脚本，保留暂时失效的历史成员。"""

from sqlalchemy import select

from aqa.db.session import session_scope
from aqa.db.tables import RunManifestItemRow
from aqa.db.tables import TestCaseRow as Case
from aqa.db.tables import TestRunRow as Run
from tests.test_trustworthy_quality_gates import _make_case, _make_script, _make_version, _setup_env

POOL = "/api/v1/projects/tqg/baseline-regression"


def test_core_regression_reuses_verified_scripts_and_blocks_invalid_members(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    client.headers.update(headers)
    with session_scope() as db:
        _make_version(db, "基线", is_baseline=True)
        vid = _make_version(db).id
        ids = {}
        for name in ("ready", "product_defect", "unverified", "stale", "missing", "ui", "unapproved", "not_p0"):
            tc = _make_case(db, vid, name, name)
            ids[name] = tc.id
            if name == "missing":
                continue
            if name == "ui":
                tc.regression_kind = "ui"
            _make_script(
                db, tc, kind="regression_api" if name == "ui" else "executable",
                verification_status=name if name in ("product_defect", "unverified") else "passed",
                expected_hash="outdated" if name == "stale" else None,
            )
            if name == "ready":
                _make_script(db, tc, version=2, verification_status="unverified", kind="regression_api")
            if name == "not_p0":
                tc.priority = "P1"
            if name == "unapproved":
                tc.status = "in_review"

    def toggle(name, enabled=True):
        return client.patch(f"{POOL}/{ids[name]}", json={"enabled": enabled})

    pool = client.get(POOL, params={"summary": True}).json()
    candidates = {row["title"]: row["baseline_readiness"] for row in pool["candidates"]}
    assert set(candidates) == {"ready", "product_defect"}
    assert candidates["ready"]["script_version"] == 1
    assert candidates["product_defect"]["status"] == "product_defect"
    for name in ids:
        assert toggle(name).status_code == (200 if name in candidates else 400)
    with session_scope() as db:
        for name, cid in ids.items():
            if name not in candidates:
                db.get(Case, cid).baseline_regression = True

    pool = client.get(POOL, params={"summary": True}).json()
    states = {row["title"]: row["baseline_readiness"] for row in pool["items"]}
    for name in ids:
        assert states[name]["status"] == ("stale" if name == "ui" else name)
        assert states[name]["runnable"] == (name in candidates)
    assert client.post(POOL + "/run", json={"case_ids": [ids["unverified"]]}).status_code == 400
    result = client.post(POOL + "/run", json={}).json()
    assert result["case_count"] == 2 and result["skipped_count"] == 6
    with session_scope() as db:
        run = db.get(Run, result["run_id"])
        assert run.scope["require_verified"]
        assert set(run.scope["case_ids"]) == {ids["ready"], ids["product_defect"]}
        rows = db.scalars(select(RunManifestItemRow).filter_by(manifest_id=result["manifest_id"]))
        items = {item.test_case_id: item for item in rows}
        assert items[ids["ready"]].script_version == 1
        assert items[ids["unverified"]].reason_code == "SCRIPT_UNVERIFIED"
        assert all(items[cid].execution_status == "blocked" for name, cid in ids.items() if name not in candidates)
    assert toggle("unapproved", False).status_code == 200

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from aqa.callbacks import callback_bridge
from aqa.db.session import session_scope
from aqa.db.tables import CallbackTicketRow
from aqa.db.tables import TestCaseRow as Case
from aqa.materials import prepare_files, snapshot
from aqa.runtime.context import RunContext
from aqa.secrets import generate_master_key
from aqa.workflows.runtime_bridge import _run_pytest_with_project_cfg, db_to_project_config

pytest_plugins = ["tests.test_materials"]
KEY = "local-test-signing-key".ljust(32, "0")


@pytest.fixture
def receiver(material_case, tmp_path, monkeypatch):
    api, path, version, _, result = material_case
    monkeypatch.setenv("AQA_CALLBACK_BASE_URL", "https://aqa.test")
    monkeypatch.setenv("AQA_CALLBACK_SIGNING_KEY", KEY)
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    config = b'{"expected":{"status":"OK"},"timeout_s":5}'
    api.post(path, files={"file": ("callback.json", config)}).raise_for_status()
    with session_scope() as db:
        case = db.get(Case, result.test_case_id)
        spec = snapshot(db, [case])
    env = {"AQA_INPUT_DIR": str(tmp_path)}
    with callback_bridge(prepare_files(tmp_path, spec), "trial", env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        ctx = RunContext(SimpleNamespace(), tmp_path / "run")
        ctx.begin_test("one", case.code)
        yield api, ctx, spec, version


def post(api, url, data=b'{"status":"OK","id":"1001"}', key=KEY, offset=0):
    path = urlparse(url).path
    stamp = str(int(time.time()) + offset)
    msg = f"{stamp}.{path.split('/')[-1]}.".encode() + data
    signature = hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()
    return api.post(path, content=data, headers={"X-AQA-Timestamp": stamp, "X-AQA-Signature": signature})


def test_early_duplicate_and_mismatched_callback(receiver):
    api, ctx, spec, _ = receiver
    url = ctx.callback_url()
    assert ctx.callback_url() == url
    assert post(api, url, key="bad").status_code == 401
    assert post(api, url, offset=-301).status_code == 401
    assert post(api, url, data=b"[]").status_code == 422
    assert post(api, url, data=b"x" * 65537).status_code == 413
    assert post(api, url).json() == {"duplicate": False}
    ticket = url.rsplit("/", 1)[-1]
    with session_scope() as db:
        payload = db.get(CallbackTicketRow, ticket).payload
        assert payload.startswith("enc:") and "1001" not in payload
    assert post(api, url, data=b"{}").status_code == 409
    assert ctx.wait_callback(url, match={"id": "1001"})["status"] == "OK"
    assert post(api, url).json() == {"duplicate": True}
    with session_scope() as db:
        row = db.get(CallbackTicketRow, ticket)
        assert row.status == "consumed" and not row.payload
    ctx.begin_test("two", next(iter(spec)))
    other = ctx.callback_url()
    assert other != url
    post(api, other).raise_for_status()
    with pytest.raises(AssertionError, match="不匹配"):
        ctx.wait_callback(other, match={"id": "1002"})
    assert not ctx.current.callback_matched


def test_expired_ticket(receiver):
    from datetime import UTC, datetime, timedelta

    api, ctx, *_ = receiver
    url = ctx.callback_url()
    with session_scope() as db:
        db.get(CallbackTicketRow, url.rsplit("/", 1)[-1]).expires_at = datetime.now(UTC) - timedelta(
            seconds=1
        )
    assert post(api, url).status_code == 410
    with pytest.raises(AssertionError, match="超时"):
        ctx.wait_callback(url)


def test_missing_wait_fails_real_pytest(receiver, tmp_path):
    _, _, spec, version = receiver
    with session_scope() as db:
        cfg, env = db_to_project_config(db, "tqg", version.id)
    env["AQA_INPUT_SPEC"] = json.dumps(spec)
    script = tmp_path / "test_skip.py"
    script.write_text(
        f"TEST_POINT_ID={next(iter(spec))!r}\ndef test_example(aqa):\n    assert aqa.material('callback.json').is_file()\n"
    )
    result = _run_pytest_with_project_cfg(cfg, env, "tqg", [script], "script_trial")
    assert "未成功等待" in str(result)


def test_fixed_receiver_and_immutable_expectation(receiver):
    api, ctx, *_ = receiver
    url = ctx.callback_url()
    ticket = ctx.callback_id()
    stamp = str(int(time.time()))
    raw = b'{"status":"WRONG"}'
    signature = hmac.new(KEY.encode(), f"{stamp}.{ticket}.".encode() + raw, hashlib.sha256).hexdigest()
    response = api.post(
        "/api/v1/callbacks",
        content=raw,
        headers={"X-AQA-Ticket": ticket, "X-AQA-Timestamp": stamp, "X-AQA-Signature": signature},
    )
    response.raise_for_status()
    ctx.material("callback.json").write_text('{"expected":{"status":"WRONG"}}')
    with pytest.raises(AssertionError, match="不匹配"):
        ctx.wait_callback(url)


def test_signed_callback_during_real_pytest(receiver, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import select

    api, _, spec, version = receiver
    with session_scope() as db:
        cfg, env = db_to_project_config(db, "tqg", version.id)
    env["AQA_INPUT_SPEC"] = json.dumps(spec)
    script = tmp_path / "test_signed.py"
    script.write_text(f"""TEST_POINT_ID={next(iter(spec))!r}
def test_receive(aqa):
    url=aqa.callback_url()
    assert aqa.wait_callback(url,match={{'id':'1001'}})['status']=='OK'
""")

    def notify():
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with session_scope() as db:
                ticket = db.scalar(select(CallbackTicketRow.id).filter_by(status="waiting"))
            if ticket:
                return post(api, "/api/v1/callbacks/" + ticket).status_code
            time.sleep(0.05)
        raise AssertionError("未登记通知地址")

    with ThreadPoolExecutor(max_workers=1) as pool:
        response = pool.submit(notify)
        run = _run_pytest_with_project_cfg(cfg, env, "tqg", [script], "script_trial")
        assert response.result() == 200
        assert run.exit_code == 0 and run.outcomes[0].outcome == "passed"

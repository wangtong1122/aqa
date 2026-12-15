"""测试密钥加解密、任务 token 签发与运行期工作空间 Store。"""

from __future__ import annotations

from pathlib import Path

import pytest

from aqa.models import RunRecord
from aqa.secrets import (
    SecretError,
    decrypt_value,
    encrypt_value,
    generate_master_key,
    is_encrypted,
    sign_task_token,
    verify_task_token,
)
from aqa.store import Store, new_id


def test_credential_encrypt_decrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    ct = encrypt_value("MySecret#2026")
    assert is_encrypted(ct)
    assert "MySecret" not in ct
    assert decrypt_value(ct) == "MySecret#2026"
    # 每次随机 nonce，同一明文密文不同
    assert encrypt_value("MySecret#2026") != ct


def test_task_token_sign_verify_expiry_and_tamper() -> None:
    secret = "s" * 40
    tok = sign_task_token(secret, task_id="TASK-1", project="demo", workflow="case_design", model="glm-5.1", ttl_s=60)
    assert tok.startswith("aqa1.")
    payload = verify_task_token(secret, tok)
    assert payload["tid"] == "TASK-1"
    assert payload["prj"] == "demo"
    assert payload["wf"] == "case_design"
    assert payload["mdl"] == "glm-5.1"

    # 篡改签名
    bad = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    with pytest.raises(SecretError):
        verify_task_token(secret, bad)

    # 过期
    expired = sign_task_token(secret, task_id="TASK-2", project="demo", workflow="case_design", model="glm-5.1", ttl_s=-5)
    with pytest.raises(SecretError, match="过期"):
        verify_task_token(secret, expired)

    # 过短密钥拒绝
    with pytest.raises(SecretError):
        sign_task_token("short", task_id="T", project="p", workflow="w", model=None)


def test_store_run_and_session_paths(tmp_path: Path) -> None:
    store = Store("demo", root=tmp_path)
    run_id = new_id("RUN")
    assert run_id.startswith("RUN-")
    rdir = store.run_dir(run_id)
    assert rdir.is_dir() and rdir == tmp_path / "demo" / "runs" / run_id

    rec = RunRecord(id=run_id, project="demo", kind="script_trial", exit_code=0, files=["test_a.py"])
    store.save_run(rec)
    loaded = store.get_run(run_id)
    assert loaded.id == run_id and loaded.exit_code == 0 and loaded.files == ["test_a.py"]

    sdir = store.session_dir("TASK-42")
    assert sdir.is_dir() and sdir == tmp_path / "demo" / "sessions" / "TASK-42"

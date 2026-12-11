"""测试密钥加解密、任务 token 签发、测试点锁定防篡改与脚本版本管理。"""

from __future__ import annotations

from pathlib import Path

import pytest

from aqa.models import Expectation, ScriptManifest, TestPoint, TestPointStatus
from aqa.secrets import (
    SecretError,
    decrypt_value,
    encrypt_value,
    generate_master_key,
    is_encrypted,
    sign_task_token,
    verify_task_token,
)
from aqa.store import Store, StoreError


def _sample_tp(tp_id: str = "TP-DEMO-0001") -> TestPoint:
    return TestPoint(
        id=tp_id,
        project="demo",
        title="无权限角色调用单价接口应返回 403",
        actor="pm_lin",
        priority="P0",
        kinds=["api", "permission"],
        steps=["GET /api/person-rate/list"],
        expectations=[
            Expectation(id="E1", check="api", text="返回 HTTP 403", key_values=["403"]),
            Expectation(id="E2", check="permission", text="不包含跨部门 2020 记录", key_values=["2020"]),
        ],
    )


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
    tok = sign_task_token(secret, task_id="TASK-1", project="finops", workflow="case_design", model="glm-5.1", ttl_s=60)
    assert tok.startswith("aqa1.")
    payload = verify_task_token(secret, tok)
    assert payload["tid"] == "TASK-1"
    assert payload["prj"] == "finops"
    assert payload["wf"] == "case_design"
    assert payload["mdl"] == "glm-5.1"

    # 篡改签名
    bad = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    with pytest.raises(SecretError):
        verify_task_token(secret, bad)

    # 过期
    expired = sign_task_token(secret, task_id="TASK-2", project="finops", workflow="case_design", model="glm-5.1", ttl_s=-5)
    with pytest.raises(SecretError, match="过期"):
        verify_task_token(secret, expired)

    # 过短密钥拒绝
    with pytest.raises(SecretError):
        sign_task_token("short", task_id="T", project="p", workflow="w", model=None)


def test_store_approve_locks_and_detects_tamper(tmp_path: Path) -> None:
    store = Store("demo", root=tmp_path)
    tp = store.save_tp_new_version(_sample_tp())
    assert tp.version == 1
    assert not tp.is_locked

    approved = store.approve_tp(tp.id, reviewer="qa_wang", note="通过")
    assert approved.is_locked
    assert approved.locked_hash == approved.expectation_hash()
    store.verify_lock(approved)

    # 已锁定版本不允许原地修改
    with pytest.raises(StoreError, match="已审核锁定"):
        store.update_tp_in_place(approved.model_copy(update={"title": "偷偷改"}))

    # 新版本不覆盖 v1
    v2 = store.save_tp_new_version(approved.model_copy(update={"status": TestPointStatus.IN_REVIEW, "locked_hash": None}))
    assert v2.version == 2
    assert store.latest_approved(tp.id).version == 1  # type: ignore[union-attr]

    # 磁盘直接篡改预期会被 verify_lock 抓出来
    v1_file = tmp_path / "demo" / "test_points" / tp.id / "v1.yaml"
    v1_file.write_text(v1_file.read_text(encoding="utf-8").replace("403", "200"), encoding="utf-8")
    tampered = store.get_tp(tp.id, 1)
    with pytest.raises(StoreError, match="篡改"):
        store.verify_lock(tampered)


def test_script_versioning(tmp_path: Path) -> None:
    store = Store("demo", root=tmp_path)
    src = tmp_path / "test_tp_demo_0001.py"
    src.write_text("TEST_POINT_ID = 'TP-DEMO-0001'\n", encoding="utf-8")
    m1 = ScriptManifest(test_point_id="TP-DEMO-0001", test_point_version=1, version=0, file=src.name, assertions=[])
    saved1, p1 = store.save_script(m1, src)
    assert saved1.version == 1 and saved1.parent_version is None and p1.exists()

    saved2, p2 = store.save_script(m1.model_copy(update={"change_reason": "自愈定位器"}), src)
    assert saved2.version == 2 and saved2.parent_version == 1 and p2.exists()
    assert store.script_versions("TP-DEMO-0001") == [1, 2]

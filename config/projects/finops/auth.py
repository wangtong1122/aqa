"""FinOps 鉴权插件：
1. api_login：两步网关握手（AES-128-ECB + PKCS7 加密手机号/验证码 -> /company-api/anonymous/pc/login
   拿到 finops_session Cookie -> /company-api/anonymous/pc/getCompanyInfo 绑定 x-company-id 与 x-team-id）。
2. ui_login：支持 PC Web（/#/login-sms）和 H5（/#/login）两种页面登录；自动填写手机号、验证码、勾选协议并等待跳离登录页。
"""

from __future__ import annotations

import base64
import re
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from aqa.config import Account
from aqa.runtime.auth import ApiSession, AuthContext


def encrypt_aes_ecb(plain: str, key: str) -> str:
    key_bytes = key.encode("utf-8")
    if len(key_bytes) not in (16, 24, 32):
        raise ValueError(f"FINOPS_AES_KEY 长度必须为 16/24/32 字节，当前 {len(key_bytes)}")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plain.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key_bytes), modes.ECB()).encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(encrypted).decode("ascii")


def _extract_first(data: Any, paths: list[str]) -> Any:
    for path in paths:
        cur = data
        ok = True
        for seg in path.split("."):
            if isinstance(cur, list) and seg.isdigit():
                idx = int(seg)
                cur = cur[idx] if idx < len(cur) else None
            elif isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            else:
                ok = False
                break
        if ok and cur is not None:
            return cur
    return None


def api_login(ctx: AuthContext, account: Account, creds: dict[str, str]) -> ApiSession:
    aes_key = str(ctx.options.get("aes_key") or "").strip()
    if not aes_key:
        raise RuntimeError("未设置 FINOPS_AES_KEY 环境变量，无法执行 FinOps 网关登录")

    phone = creds.get("phone", "")
    sms_code = creds.get("sms_code", "123456")
    company_id = str(account.attributes.get("company_id", "100"))
    login_path = ctx.options.get("login_path", "/company-api/anonymous/pc/login")
    company_info_path = ctx.options.get("company_info_path", "/company-api/anonymous/pc/getCompanyInfo")

    with ctx.client("api") as client:
        r1 = client.post(
            login_path,
            json={"phone": encrypt_aes_ecb(phone, aes_key), "code": encrypt_aes_ecb(sms_code, aes_key)},
            headers={"x-web-platform": "pc-emp"},
        )
        if r1.status_code >= 400:
            raise RuntimeError(f"FinOps 登录失败 ({account.alias}): HTTP {r1.status_code} {r1.text[:200]}")

        cookies = dict(r1.cookies)
        try:
            body1 = r1.json()
        except Exception:  # noqa: BLE001
            body1 = {}
        raw_cid = (
            account.attributes.get("company_id")
            or _extract_first(body1, ["data.companyId", "data.companyList.0.companyId", "data.companyList.0.id"])
            or company_id
        )
        cid_val: int | str = int(raw_cid) if str(raw_cid).isdigit() else str(raw_cid)

        r2 = client.post(
            company_info_path,
            json={"companyId": cid_val},
            headers={"x-web-platform": "pc-emp", "x-company-id": str(raw_cid), "x-team-id": "0"},
            cookies=cookies,
        )
        cookies.update(dict(r2.cookies))
        try:
            body2 = r2.json()
        except Exception:  # noqa: BLE001
            body2 = {}
        resolved_cid = str(_extract_first(body2, ["data.companyId", "data.id"]) or raw_cid)
        resolved_tid = str(
            _extract_first(body2, ["data.teamId", "data.team_id", "data.defaultTeamId", "data.teamList.0.teamId", "data.teamList.0.id"])
            or account.attributes.get("team_id")
            or "0"
        )

    return ApiSession(
        headers={"x-web-platform": "pc-emp", "x-company-id": resolved_cid, "x-team-id": resolved_tid},
        cookies=cookies,
    )


def ui_login(ctx: AuthContext, page: Any, account: Account, creds: dict[str, str], session: ApiSession, base: str = "web") -> None:
    phone = creds.get("phone", "")
    sms_code = creds.get("sms_code", "123456")

    if base == "h5":
        login_path = ctx.options.get("h5_login_path", "/#/login")
        page.goto(login_path)
        page.get_by_placeholder(re.compile("手机号")).fill(phone)
        page.get_by_placeholder(re.compile("验证码")).fill(sms_code)
        cb = page.locator(".agreement-box .van-checkbox").first
        if cb.count() > 0:
            cb.click()
        page.locator(".login-submit").click()
        page.wait_for_url(re.compile(r"^(?!.*#/login).*$"), timeout=15000)
        return

    login_path = ctx.options.get("web_login_path", "/#/login-sms")
    page.goto(login_path)
    page.get_by_placeholder(re.compile("手机号")).fill(phone)
    page.get_by_placeholder(re.compile("验证码")).fill(sms_code)
    cb = page.locator(".agreement-row .el-checkbox").first
    if cb.count() > 0:
        cb.click()
    page.locator(".login-submit").click()
    page.wait_for_url(re.compile(r"^(?!.*#/login).*$"), timeout=15000)

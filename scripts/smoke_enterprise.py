"""由 smoke_enterprise.sh 在隔离的 API 容器中执行，验证源码索引和异步报告的 MySQL 调度。"""

import io
import os
import statistics
import subprocess
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile

import httpx


def wait_ready(url: str):
    for _ in range(40):
        try:
            if httpx.get(url, timeout=2).is_success:
                return
        except httpx.TransportError:
            pass
        time.sleep(1)
    raise TimeoutError(f"服务启动超时 {url}")


def sample_zip() -> bytes:
    """创建最小的本地仓库，模拟打包时 .git 被改名为 .gjt 的交付方式。"""
    data = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "orders.py").write_text("amount = 100")
        for args in (["init"], ["add", "orders.py"], ["commit", "-m", "orders"]):
            subprocess.run(
                ["git", "-c", "user.name=Orders", "-c", "user.email=orders@example.org", *args],
                cwd=root,
                check=True,
            )
        with ZipFile(data, "w") as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(root).as_posix().replace(".git/", ".gjt/", 1))
    return data.getvalue()


def check_history(client: httpx.Client, version: str):
    url = version + "/sources"
    snapshot = (
        client.post(url, data={"name": "orders"}, files={"file": ("orders.zip", sample_zip())})
        .raise_for_status()
        .json()
    )
    for _ in range(70):
        history = client.get(f"{url}/{snapshot['id']}/history").raise_for_status().json()
        if history["state"] != "pending":
            assert history["state"] == "ready", history
            assert history["repos"][0]["commits"][0]["subject"] == "orders"
            print("Git 历史解析通过")
            return
        time.sleep(1)
    raise TimeoutError("源码任务未完成")


def check_reports(client: httpx.Client, version: str):
    url = version + "/reports"
    elapsed = []
    titles = {f"Smoke {i}" for i in range(30)}
    started = time.monotonic()
    for title in sorted(titles):
        sent = time.monotonic()
        result = client.post(url + "/generate", params={"background": True}, json={"title": title})
        assert result.raise_for_status().json()["status"] == "queued"
        elapsed.append((time.monotonic() - sent) * 1000)
    print(f"提交耗时中位数 {statistics.median(elapsed):.2f} ms，P95 {sorted(elapsed)[28]:.2f} ms")
    # 入队成功并不代表执行完成。核对报告数量和标题集合，避免重复生成抵消遗漏。
    for _ in range(100):
        reports = client.get(url).raise_for_status().json()
        if len(reports) >= len(titles):
            assert len(reports) == len(titles) and {r["title"] for r in reports} == titles
            print(f"30 份报告均已生成，耗时 {time.monotonic() - started:.2f} s")
            return
        time.sleep(1)
    raise TimeoutError(f"仅完成 {len(reports)} 份报告")


if __name__ == "__main__":
    base = "http://127.0.0.1:4810/api/v1/"
    wait_ready("http://127.0.0.1:4810/proxy/ready")
    if os.getenv("CHECK_WEB"):
        wait_ready("http://web:8080/healthz")
        with httpx.Client(base_url="http://web:8080") as web:
            page = web.get("/projects").raise_for_status()
            assert 'id="app"' in page.text
            assert web.get("/api/v1/missing").status_code == 404
            assert web.get("/api/v1/health").raise_for_status().json()["ok"]
        base = "http://web:8080/api/v1/"
        print("Web 页面回退、API 代理与 404 透传通过")
    wait_ready(base + "ready")
    with httpx.Client(base_url=base) as api:
        credentials = {"username": "admin", "password": os.environ["AQA_ADMIN_PASSWORD"]}
        token = api.post("auth/login", json=credentials).raise_for_status().json()["access_token"]
        api.headers["Authorization"] = "Bearer " + token
        api.post("projects", json={"id": "orders", "code": "ORD", "name": "订单测试"}).raise_for_status()
        versions = "projects/orders/versions"
        created = api.post(versions, json={"name": "build-1"}).raise_for_status().json()
        path = versions + "/" + created["id"]
        check_history(api, path)
        check_reports(api, path)
        for _ in range(10):
            ops = api.get("projects/orders/operations").raise_for_status().json()
            assert ops["mode"] == "mysql" and len(ops["tasks"]) == 31
            if all(t["status"] == "completed" and t["state"] == "done" for t in ops["tasks"]):
                print("31 个任务全部完成，MySQL 租约已释放")
                break
            time.sleep(1)
        else:
            raise AssertionError("仍有任务未正常结束")

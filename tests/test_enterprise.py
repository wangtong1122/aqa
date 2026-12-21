from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow

pytest_plugins = ["tests.test_project_skills"]


def test_project_role_and_audit(client):
    credentials = {"username": "testmember", "password": "testpass"}
    account = client.post(
        "/api/v1/auth/users", json={**credentials, "display_name": "QA", "project_ids": ["orders"]}
    ).json()
    url = "/api/v1/projects/orders"
    client.put(url + "/members/" + account["id"], params={"role": "viewer"}).raise_for_status()
    client.patch("/api/v1/auth/users/" + account["id"], json={"project_ids": ["orders"]}).raise_for_status()
    with session_scope() as db:
        for pid in ["orders", "other"]:
            db.add(AgentTaskRow(project_id=pid, workflow="case_design"))
    audit = client.get("/api/v1/audit").json()
    assert "testpass" not in str(audit)
    assert any(entry["action"] == "change_member" for entry in audit)
    client.headers["Authorization"] = (
        "Bearer " + client.post("/api/v1/auth/login", json=credentials).json()["access_token"]
    )
    assert client.put(url + "/skills", json=client.get(url + "/skills").json()).status_code == 403
    assert not client.get(url + "/evaluations").json()["writable"]
    assert client.get("/api/v1/audit", params={"project_id": "orders"}).status_code == 403
    assert [task["project_id"] for task in client.get("/api/v1/tasks").json()] == ["orders"]


def test_durable_events(client):
    from aqa.workflows import emit_task_event, finish_task

    with session_scope() as db:
        db.add(AgentTaskRow(id="one", project_id="orders", workflow="case_design", status="running"))
    emit_task_event("one", "started", "first")
    emit_task_event("one", "progress", "second")
    finish_task("one", "completed", {})
    assert len(client.get("/api/v1/tasks/one").json()["events"]) == 2
    assert len(client.get("/api/v1/tasks").json()[0]["events"]) == 2
    text = client.get("/api/v1/events/tasks/one", headers={"Last-Event-ID": "1"}).text
    assert "first" not in text and "second" in text and "done" in text


def test_dispatch_claim_recovery_and_capacity(client):
    from datetime import UTC, datetime

    from aqa.coordination.queue import claim, heartbeat, submit
    from aqa.coordination.service import recover
    from aqa.db.tables import OutboxRow

    with session_scope() as db:
        tasks = [AgentTaskRow(id=str(i), project_id="orders", workflow="case_design") for i in range(3)]
        db.add_all(tasks)
        submit(db, *tasks)
    assert claim("0", 1)
    assert not claim("0", 1)
    assert claim("1", 1)
    assert not claim("2", 1)
    with session_scope() as db:
        db.get(OutboxRow, "0").ready_at = datetime.now(UTC)
    recover("0", 1)
    assert not heartbeat("0", 1)
    assert claim("0", 2)
    assert client.post("/api/v1/tasks/2/cancel").status_code == 200
    assert not claim("2", 2)


def test_worker_polls_only_due_tasks_once(client):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    from aqa.coordination.queue import submit
    from aqa.coordination.service import poll_tasks, run
    from aqa.db.tables import OutboxRow

    with session_scope() as db:
        tasks = [AgentTaskRow(id=k, project_id="orders", workflow="case_design") for k in ("now", "later")]
        db.add_all(tasks)
        submit(db, *tasks)
        db.get(OutboxRow, "later").ready_at = datetime.now(UTC) + timedelta(minutes=1)
    ops = client.get("/api/v1/projects/orders/operations").json()
    assert ops["mode"] == "mysql"
    assert ops["task_counts"] == {"queued": 2}
    assert {t["status"] for t in ops["tasks"]} == {"queued"}
    pool = Mock()
    poll_tasks(pool)
    poll_tasks(pool)
    pool.submit.assert_called_once_with(run, "now", 1)
    with session_scope() as db:
        assert db.get(AgentTaskRow, "now").status == "running"
        assert db.get(AgentTaskRow, "later").status == "queued"


def test_worker_runs_scheduling_in_background(client, monkeypatch):
    import threading
    from datetime import UTC, datetime
    from unittest.mock import Mock

    import pytest

    from aqa.coordination import service
    from aqa.db.tables import ScheduleRow, VersionRow

    with session_scope() as db:
        db.add(VersionRow(id="v", project_id="orders", name="v1"))
        db.flush()
        db.add(
            ScheduleRow(
                id="plan", version_id="v", cron="0 9 * * *", created_by="admin", next_run=datetime.now(UTC)
            )
        )

    started = threading.Event()
    resume = threading.Event()
    cleanup = Mock()
    run = Mock()
    poll_tasks, due = service.poll_tasks, service.due
    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr(service, "expire_tickets", cleanup)

    def recover(tid, gen):
        started.set()
        resume.wait(5)

    def poll(pool):
        # 模拟耗时的沙箱查询。此时主线程仍能领取定时计划刚创建的任务。
        if resume.is_set():
            pytest.fail("首次领取失败，Worker 进入重试")
        try:
            if not started.wait(5):
                pytest.fail("调度线程未开始恢复任务")
            poll_tasks(pool)
        finally:
            resume.set()
        raise KeyboardInterrupt

    monkeypatch.setattr(service, "due", lambda state: [("expired", 1)] if state == "leased" else due(state))
    monkeypatch.setattr(service, "recover", recover)
    monkeypatch.setattr(service, "poll_tasks", poll)
    with pytest.raises(KeyboardInterrupt):
        service.main("worker")
    cleanup.assert_called_once_with()
    with session_scope() as db:
        task = db.get(AgentTaskRow, db.get(ScheduleRow, "plan").last_task)
        assert task.workflow == "full_auto" and task.status == "running"
        run.assert_called_once_with(task.id, 1)


def test_scheduler_skips_busy_lock_and_stops_on_lock_loss(monkeypatch):
    from unittest.mock import MagicMock, Mock

    import pytest

    from aqa.coordination import service

    engine = MagicMock()
    engine.dialect.name = "mysql"
    engine.url.database = "aqa_test"
    conn = engine.connect.return_value.__enter__.return_value
    # 首次竞争失败，第二次成功并持锁两轮，第三轮已丢锁。
    conn.scalar.side_effect = [0, 1, 1, 1, 0]
    stop = Mock()
    stop.is_set.return_value = False
    schedule, cleanup = Mock(), Mock()
    monkeypatch.setattr(service, "get_engine", lambda: engine)
    monkeypatch.setattr(service, "schedule", schedule)
    monkeypatch.setattr(service, "expire_tickets", cleanup)
    monkeypatch.setattr(service, "due", lambda state: [])

    service._schedule_while_leader(stop)
    schedule.assert_not_called()
    cleanup.assert_not_called()
    conn.detach.assert_not_called()
    with pytest.raises(RuntimeError, match="已失去"):
        service._schedule_while_leader(stop)
    conn.detach.assert_called_once_with()
    assert schedule.call_count == 2
    cleanup.assert_called_once_with()
    assert engine.connect.return_value.__exit__.call_count == 2


def test_operation_counts_cover_the_whole_project(client):
    from aqa.db.tables import AgentTaskRow, OutboxRow

    with session_scope() as db:
        tasks = [AgentTaskRow(project_id="orders", workflow="case_design", status="completed") for _ in range(101)]
        db.add_all(tasks)
        db.flush()
        db.add_all(OutboxRow(task_id=t.id, state="done") for t in tasks)
    ops = client.get("/api/v1/projects/orders/operations").json()
    assert len(ops["tasks"]) == 100
    assert ops["task_counts"] == {"completed": 101}


def test_schedule_does_not_overlap(client):
    from datetime import UTC, datetime

    from aqa.coordination.service import schedule
    from aqa.db.tables import ScheduleRow, VersionRow

    with session_scope() as db:
        db.add(VersionRow(id="v", project_id="orders", name="v1"))
    project = "/api/v1/projects/orders"
    response = client.post(project + "/schedules", params={"version_id": "v", "cron": "0 9 * * 1-5"})
    response.raise_for_status()
    for _ in range(2):
        with session_scope() as db:
            db.get(ScheduleRow, response.json()["id"]).next_run = datetime.now(UTC)
        schedule()
    ops = client.get(project + "/operations").json()
    assert len(ops["tasks"]) == 1 and ops["schedules"][0]["note"] == "跳过重叠执行"


def test_archive_with_git(client, tmp_path, monkeypatch):
    import subprocess
    from io import BytesIO
    from zipfile import ZipFile

    from aqa.coordination.queue import claim, due
    from aqa.coordination.service import run
    from aqa.db.sources import snapshot_root
    from aqa.db.tables import VersionRow

    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    root = tmp_path / "sample"
    root.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=Alice", "-c", "user.email=example@example.org", *args],
            check=True,
            cwd=root,
        )

    git("init", "-b", "main")
    for version in ("v1", "v2"):
        with session_scope() as db:
            db.add(VersionRow(id=version, project_id="orders", name=version))
        (root / "order.py").write_text(version)
        git("add", "order.py")
        git("commit", "-m", version)
        git("gc", "--quiet")
        (root / "order.py").write_text("changed")
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    relative = path.relative_to(root).as_posix()
                    if version == "v2":
                        relative = relative.replace(".git/", ".gjt/", 1)
                    archive.write(path, "sample/" + relative)
        url = f"/api/v1/projects/orders/versions/{version}/sources"
        resp = client.post(url, data={"name": "orders"}, files={"file": ("orders.zip", data.getvalue())})
        resp.raise_for_status()
        sid = resp.json()["id"]
        assert client.get(f"{url}/{sid}/history").json()["state"] == "pending"
        (job,) = due("pending")
        assert claim(*job)
        run(*job)
        result = client.get(f"{url}/{sid}/history").json()
        assert result["state"] == "ready", result
        repo = result["repos"][0]
        assert repo["commits"][0]["subject"] == version and repo["branch"] == "main"
        assert repo["workspace"]["modified"] == ["order.py"]
        assert repo["base_found"] == (version == "v2")
        assert not (snapshot_root(sid) / "objects").exists()
        assert not list(snapshot_root(sid).rglob(".git"))
        assert not list(snapshot_root(sid).rglob(".gjt"))


def test_approval_matrix_and_history(client):
    from aqa.db.tables import ReleaseDecisionRow, RequirementRow, VersionRow

    project = "/api/v1/projects/orders"
    with session_scope() as db:
        db.add(VersionRow(id="v", project_id="orders", name="v1"))
        db.flush()
        db.add(RequirementRow(project_id="orders", version_id="v", title="购物"))
        db.add(ReleaseDecisionRow(id="blocked", project_id="orders", version_id="v", decision="BLOCK"))
    url = project + "/decisions/blocked/sign"
    assert client.post(url, json={"approved": True, "comment": "确认"}).status_code == 409
    client.post(url, json={"approved": False, "comment": "退回"}).raise_for_status()
    assert client.post(url, json={"approved": False, "comment": "重复"}).status_code == 409
    matrix = client.get(project + "/versions/v/quality").json()
    assert matrix["requirements"] == [{"title": "购物", "cases": []}]
    assert not matrix["decisions"][0]["approval"]["approved"]
    client.get(project + "/agent-usage").raise_for_status()
    config = client.get(project + "/skills").json()
    client.put(project + "/skills", json=config).raise_for_status()
    assert client.get(project + "/skills/history").json()[0]["skills"] == []


def test_async_report_once(client):
    from aqa.coordination.queue import claim
    from aqa.coordination.service import render_report
    from aqa.db.tables import VersionRow

    with session_scope() as db:
        db.add(VersionRow(project_id="orders", id="v", name="v1"))
    path = "/api/v1/projects/orders/versions/v/reports"
    response = client.post(path + "/generate?background=true", json={})
    response.raise_for_status()
    tid = response.json()["task_id"]
    assert claim(tid, 1)
    render_report(tid, 1)
    render_report(tid, 1)
    assert len(client.get(path).json()) == 1


def test_api_does_not_serve_frontend_even_when_built(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from aqa.api.app import create_app

    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    dist = tmp_path / "web" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "index.html").write_text("<html>app</html>", encoding="utf-8")
    client = TestClient(create_app())
    assert client.get("/api/v1/health").status_code == 200
    for path in ("/", "/projects", "/index.html", "/assets/app.js", "/api/v1/unknown-inbox"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert "detail" in response.json()


def test_personal_inbox_scope_and_pagination(client):
    from aqa.db.tables import NotificationRow

    credentials = {"username": "reader", "password": "testpass"}
    client.post(
        "/api/v1/auth/users",
        json={**credentials, "display_name": "Reader", "role": "viewer", "project_ids": ["orders"]},
    ).raise_for_status()
    path = "/api/v1/inbox"
    with session_scope() as db:
        for recipient in ("admin", "reader"):
            for pid in ("orders", "other"):
                db.add(NotificationRow(id=recipient + pid, recipient=recipient, project_id=pid, message=pid))
    assert client.get(path, params={"limit": 0}).json() == {"unread": 2}
    page = client.get(path, params={"limit": 1, "offset": 1}).json()
    assert page["total"] == 2 and len(page["items"]) == 1
    filtered = client.get(path, params={"project_id": "other"}).json()
    assert filtered["total"] == 1 and filtered["items"][0]["id"] == "adminother"
    client.headers["Authorization"] = (
        "Bearer " + client.post("/api/v1/auth/login", json=credentials).json()["access_token"]
    )
    assert not client.get("/api/v1/projects/orders/evaluations").json()["writable"]
    assert client.get(path, params={"project_id": "other"}).json()["items"] == []
    assert [n["id"] for n in client.get(path).json()["items"]] == ["readerorders"]
    client.post(path + "/read", json=["readerorders", "readerother", "adminorders"]).raise_for_status()
    assert client.get(path).json()["unread"] == 0
    with session_scope() as db:
        assert not db.get(NotificationRow, "readerother").seen
        assert not db.get(NotificationRow, "adminorders").seen


def test_message_isolation_and_fixed_sample(client):
    from aqa.db.tables import NotificationRow, UsageRow

    with session_scope() as db:
        db.add(
            UsageRow(
                id="r",
                project_id="orders",
                task_id="t",
                workflow="case_design",
                model="demo",
                tokens=1,
                duration_ms=32,
                versions={},
                status="completed",
            )
        )
        for user in ["admin", "other"]:
            db.add(NotificationRow(project_id="orders", recipient=user, message="评测"))
    url = "/api/v1/projects/orders"
    inbox = client.get(url + "/inbox").json()
    assert len(inbox) == 1
    client.post(url + "/inbox/read", json=[inbox[0]["id"]]).raise_for_status()
    assert client.get(url + "/inbox").json()[0]["seen"]
    assert client.get(url + "/evaluations").json()["writable"]
    sample = client.get(url + "/evaluations").json()["sample"]
    items = [[f, v] for f, vs in sample.items() for v in vs]
    for scope, code in [(items[:1], 422), (items, 200)]:
        resp = client.post(url + "/evaluations/r", json={"evaluated": scope, "findings": []})
        assert resp.status_code == code
    assert client.get(url + "/evaluations").json()["rows"][0]["metrics"]["precision"] is None


def test_cancel_pipeline_closes_only_live_children_and_preserves_progress(client):
    from aqa.db.tables import ExplorationSessionRow, TestRunRow, VersionRow
    from aqa.workflows import finish_task

    def task(key, workflow, status="running", **payload):
        return AgentTaskRow(
            id=key, project_id="orders", version_id="v", workflow=workflow, status=status, payload=payload
        )

    with session_scope() as db:
        db.add(VersionRow(id="v", project_id="orders", name="v1"))
        db.flush()
        master = task("master", "full_auto")
        master.result = {"manifest_id": "frozen", "stages": [{"key": "execution"}]}
        db.add_all(
            [
                master,
                task("exec", "test_execution", parent_task_id="master", run_id="run"),
                task("exp", "exploration", parent_task_id="master", session_id="explore"),
                task("done", "case_design", "completed", parent_task_id="master"),
                task("unrelated", "case_design", parent_task_id="other"),
                TestRunRow(id="run", project_id="orders", version_id="v", status="running"),
                ExplorationSessionRow(
                    id="explore",
                    task_id="exp",
                    project_id="orders",
                    version_id="v",
                    title="检查订单",
                    charter="金额",
                    status="running",
                ),
            ]
        )
    client.post("/api/v1/tasks/master/cancel").raise_for_status()
    finish_task("exec", "completed", {"late": True})
    with session_scope() as db:
        for key in ("master", "exec", "exp"):
            row = db.get(AgentTaskRow, key)
            assert row.status == "cancelled" and row.finished_at
        assert db.get(AgentTaskRow, "master").result["manifest_id"] == "frozen"
        assert db.get(AgentTaskRow, "done").status == "completed"
        assert db.get(AgentTaskRow, "unrelated").status == "running"
        assert db.get(TestRunRow, "run").status == "cancelled"
        assert db.get(ExplorationSessionRow, "explore").status == "cancelled"


def test_cancel_source_index_or_resume_after_worker_exit(client, tmp_path, monkeypatch):
    import json
    from io import BytesIO
    from zipfile import ZipFile

    from aqa.db.sources import snapshot_root
    from aqa.db.tables import VersionRow
    from aqa.ingest.history import index_snapshot

    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    with session_scope() as db:
        db.add(VersionRow(id="v", project_id="orders", name="v"))
    url = "/api/v1/projects/orders/versions/v/sources"
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("test.py", "hello")
        archive.writestr(".git/HEAD", "ref: refs/heads/main")

    def upload(name):
        files = {"file": ("app.zip", data.getvalue())}
        return client.post(url, data={"name": name}, files=files).raise_for_status().json()["id"]

    sid = upload("cancel")
    task_id = client.get("/api/v1/projects/orders/operations").json()["tasks"][0]["id"]
    client.post(f"/api/v1/tasks/{task_id}/cancel").raise_for_status()
    assert not (snapshot_root(sid) / "objects").exists()
    assert (snapshot_root(sid) / "repo/cancel/test.py").is_file()
    assert index_snapshot(sid) == "failed"

    sid = upload("resume")
    # 模拟子进程已原子写入摘要，Worker 尚未提交状态时重启。
    path = snapshot_root(sid) / "history.json"
    saved = [{"root": "", "head": "done", "commits": []}]
    path.write_text(json.dumps(saved))
    assert index_snapshot(sid) == "ready"
    assert index_snapshot(sid) == "ready"
    assert json.loads(path.read_text()) == saved
    assert not (snapshot_root(sid) / "objects").exists()


def test_user_projects_validate_before_writing(client):
    path = "/api/v1/auth/users"
    body = {"username": "projectqa", "password": "testpass", "display_name": "Tester"}
    assert client.post(path, json={**body, "project_ids": ["missing"]}).status_code == 404
    created = client.post(path, json={**body, "project_ids": ["orders", "orders"]})
    created.raise_for_status()
    assert created.json()["project_ids"] == ["orders"]
    url = path + "/" + created.json()["id"]
    invalid = client.patch(url, json={"display_name": "Changed", "project_ids": ["other", "missing"]})
    assert invalid.status_code == 404
    unchanged = client.patch(url, json={}).json()
    assert unchanged["display_name"] == "Tester" and unchanged["project_ids"] == ["orders"]
    assert client.patch(url, json={"project_ids": []}).json()["project_ids"] == []


def test_invalid_report_template_is_rejected_before_enqueue(client):
    from sqlalchemy import select

    from aqa.db.tables import OutboxRow, VersionRow

    with session_scope() as db:
        db.add(VersionRow(project_id="orders", id="v", name="v1"))
    foreign = client.post("/api/v1/projects/other/report-templates", json={
        "name": "Other", "template_md": "Other project template",
    }).json()["id"]
    path = "/api/v1/projects/orders/versions/v/reports/generate"
    for template in ("missing", foreign):
        for background in (False, True):
            response = client.post(path, params={"background": background}, json={"template_id": template})
            assert response.status_code == 404
    with session_scope() as db:
        assert db.scalar(select(OutboxRow)) is None
        assert db.scalar(select(AgentTaskRow)) is None


def test_bad_schedule_does_not_block_other_plans(client):
    from datetime import UTC, datetime

    from aqa.coordination.service import schedule
    from aqa.db.tables import ScheduleRow, VersionRow

    with session_scope() as db:
        db.add(VersionRow(id="v", project_id="orders", name="v1"))
        db.flush()
        for name, cron in (("broken", "invalid"), ("good", "0 9 * * *")):
            db.add(ScheduleRow(id=name, version_id="v", cron=cron, created_by="admin", next_run=datetime.now(UTC)))
    schedule()
    with session_scope() as db:
        assert db.get(ScheduleRow, "good").last_task
        broken = db.get(ScheduleRow, "broken")
        assert not broken.enabled and "Cron" in broken.note
    path = "/api/v1/projects/orders/schedules/broken"
    assert client.patch(path, params={"enabled": False}).status_code == 200
    assert client.patch(path, params={"enabled": True}).status_code == 422


def test_source_index_requires_current_lease(client, monkeypatch):
    from aqa.coordination.queue import claim, submit
    from aqa.coordination.service import run
    from aqa.db.tables import OutboxRow

    with session_scope() as db:
        task = AgentTaskRow(id="index", project_id="orders", workflow="source_index", payload={"snapshot_id": "s"})
        db.add(task)
        submit(db, task)
    assert claim("index", 1)

    def requeue(_snapshot_id):
        with session_scope() as db:
            item = db.get(OutboxRow, "index")
            item.generation += 1
            item.state = "pending"
            db.get(AgentTaskRow, "index").status = "queued"
        return "ready"

    monkeypatch.setattr("aqa.ingest.history.index_snapshot", requeue)
    run("index", 1)
    with session_scope() as db:
        assert db.get(AgentTaskRow, "index").status == "queued"
        db.get(OutboxRow, "index").ready_at = db.get(AgentTaskRow, "index").started_at
    assert claim("index", 2)
    monkeypatch.setattr("aqa.ingest.history.index_snapshot", lambda _: "partial")
    run("index", 2)
    with session_scope() as db:
        assert db.get(AgentTaskRow, "index").result == {"history": "partial"}
        assert db.get(OutboxRow, "index").state == "done"

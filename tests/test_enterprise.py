from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow
from tests.test_project_skills import client  # noqa: F401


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
    assert [task["project_id"] for task in client.get("/api/v1/tasks").json()] == ["orders"]


def test_durable_events(client, monkeypatch):
    from aqa.workflows import emit_task_event, finish_task

    monkeypatch.setenv("AQA_EVENT_STORE", "sql")
    with session_scope() as db:
        db.add(AgentTaskRow(id="one", project_id="orders", workflow="case_design", status="running"))
    emit_task_event("one", "started", "first")
    emit_task_event("one", "progress", "second")
    finish_task("one", "completed", {})
    assert len(client.get("/api/v1/tasks/one").json()["events"]) == 2
    text = client.get("/api/v1/events/tasks/one", headers={"Last-Event-ID": "1"}).text
    assert "first" not in text and "second" in text and "done" in text


def test_dispatch_claim_recovery_and_capacity(client, monkeypatch):
    from datetime import UTC, datetime
    from aqa.coordination.queue import claim, heartbeat, submit
    from aqa.coordination.service import recover
    from aqa.db.tables import OutboxRow

    monkeypatch.setenv("AQA_QUEUE", "mysql")
    with session_scope() as db:
        tasks = [AgentTaskRow(id=str(i), project_id="orders", workflow="case_design") for i in range(3)]
        db.add_all(tasks)
        submit(db, None, None, *tasks)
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


def test_outbox_failure_and_redelivery(client, monkeypatch):
    from aqa.coordination import broker
    from aqa.coordination.queue import claim, enqueue, publish
    from aqa.db.tables import OutboxRow

    monkeypatch.setenv("AQA_PREFIX", "test")
    with session_scope() as db:
        t = AgentTaskRow(id="retry", project_id="orders", workflow="case_design")
        db.add(t)
        enqueue(db, t)

    def fail(*args):
        raise TimeoutError("not delivered")

    monkeypatch.setattr(broker, "send", fail)
    publish(None, "retry", 1)
    with session_scope() as db:
        assert db.get(OutboxRow, "retry").failures == 1
    assert claim("retry", 1)
    assert not claim("retry", 1)


def test_schedule_does_not_overlap(client, monkeypatch):
    from datetime import UTC, datetime
    from aqa.coordination.service import schedule
    from aqa.db.tables import VersionRow, ScheduleRow

    monkeypatch.setenv("AQA_QUEUE", "mysql")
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

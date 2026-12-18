from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow
from tests.test_project_skills import client  # noqa: F401


def test_project_role_and_audit(client):
    credentials = {"username": "testmember", "password": "testpass"}
    account = client.post("/api/v1/auth/users", json={**credentials, "display_name": "QA", "project_ids": ["orders"]}).json()
    url = "/api/v1/projects/orders"
    client.put(url + "/members/" + account["id"], params={"role": "viewer"}).raise_for_status()
    client.patch("/api/v1/auth/users/" + account["id"], json={"project_ids": ["orders"]}).raise_for_status()
    with session_scope() as db:
        for pid in ["orders", "other"]:
            db.add(AgentTaskRow(project_id=pid, workflow="case_design"))
    audit = client.get("/api/v1/audit").json()
    assert "testpass" not in str(audit)
    assert any(entry["action"] == "change_member" for entry in audit)
    client.headers["Authorization"] = "Bearer " + client.post("/api/v1/auth/login", json=credentials).json()["access_token"]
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

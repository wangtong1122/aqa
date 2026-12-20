import asyncio
import json
from types import SimpleNamespace

import pytest

from aqa.agent import runner
from aqa.api.routers import benchmarks
from aqa.benchmark.blind import blind_prompt, collect, score
from aqa.sandbox_driver.dispatcher import _execute_workflow
from tests.test_project_skills import SKILL

pytest_plugins = ["tests.test_project_skills"]


def test_blind_sample_oracle():
    samples = collect()
    assert len(samples) == 20
    assert "defect" not in blind_prompt(samples)
    assert "m1_" not in blind_prompt(samples)
    perfect = score(samples, json.dumps({row["id"]: row["defect"] for row in samples}))
    assert perfect["recall"] == 1 and perfect["false_positive_rate"] == 0
    with pytest.raises(ValueError):
        score(samples, '{"id":true,"id":false}')


def test_run_comparison_in_dispatcher(client, monkeypatch):
    path = "/api/v1/projects/orders/benchmarks"
    skills = client.get("/api/v1/projects/orders/skills").json()
    client.put("/api/v1/projects/orders/skills", json={**skills, "skills": [SKILL]}).raise_for_status()
    monkeypatch.setattr(benchmarks, "load_models", lambda: SimpleNamespace(models={"demo": {}}))
    prompts = []
    barrier = asyncio.Barrier(2)

    async def model(task):
        prompts.append(task.prompt)
        await asyncio.wait_for(barrier.wait(), timeout=3)
        assert not task.builtin_tools and not task.mcp_tools and not task.project.accounts
        samples = json.loads(task.prompt.splitlines()[-1])
        if task.project.agent_skills.for_workflow(task.workflow):
            answer = "{}"
        else:
            answer = json.dumps({s["id"]: True for s in samples})
        return runner.AgentResult(task_id=task.task_id, status="completed", model="demo", result_text=answer)

    monkeypatch.setattr(runner, "run_agent", model)
    payload = {"arms": [{"model": "demo"}, {"model": "demo", "project_skills": True, "prompt": "严格核实"}]}
    from aqa.coordination.queue import claim

    tid = client.post(path, json=payload).raise_for_status().json()["task_id"]
    assert claim(tid, 1)
    asyncio.run(_execute_workflow(tid))
    row = client.get(path).json()["runs"][0]
    assert len(prompts) == 2 and prompts[0] == prompts[1]
    a, b = row["result"]["arms"]
    assert [a["tag"], b["tag"]] == ["A", "B"]
    assert row["status"] == "failed" and a["recall"] == 1 and a["false_positive_rate"] == 1
    assert "error" in b and "recall" not in b and b["skills"]
    assert client.get(path.replace("orders", "other")).json()["runs"] == []

"""知识库文档分片全量生成 + 覆盖率台账 + 未覆盖自动补漏 端到端（mock LLM）验证。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

from aqa import workflows
from aqa.agent import runner as agent_runner
from aqa.agent.runner import AgentResult, AgentTask
from aqa.config import RuntimeSettings, load_models
from aqa.coordination.events import recent
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectRow,
    VersionRow,
)
from aqa.db.tables import (
    TestCaseRow as CaseRow,
)
from aqa.secrets import generate_master_key
from aqa.store import Store


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    models = {
        "proxy": {"host": "127.0.0.1", "port": 8790, "allow_unauthenticated": True},
        "providers": {"local-openai": {"type": "openai"}},
        "models": {
            "test-model": {
                "provider": "local-openai",
                "protocol": "openai_chat",
                "upstream_url": "http://127.0.0.1:19999/v1/chat/completions",
                "upstream_model": "test-model",
            }
        },
        "routes": {"default": "test-model", "case_design": "test-model", "case_review": "test-model"},
    }
    (cfg_dir / "models.yaml").write_text(yaml.safe_dump(models, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'kb.db'}")
    monkeypatch.setenv("AQA_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("AQA_TASK_TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("AQA_EXECUTION_MODE", "docker")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    load_models.cache_clear()
    reset_engine()
    init_db()
    return cfg_dir


def _case_payload(title: str, doc_ref: str, actor: str, rule_codes: list[str] | None = None) -> dict:
    return {
        "title": title,
        "module": "账号与权限-登录认证",
        "dimension": "functional",
        "priority": "P1",
        "kinds": ["api"],
        "surfaces": ["api"],
        "actor": actor,
        "steps": [f"执行 {title}"],
        "expectations": [{"id": "E1", "check": "api", "text": "返回 200", "key_values": ["200"]}],
        "rule_codes": rule_codes or [],
        "trace": {"doc_refs": [doc_ref]},
        "rationale": f"覆盖 {doc_ref}",
    }


@pytest.mark.parametrize("defer_review", [False, True])
def test_kb_doc_sharding_coverage_dedupe_and_gap_fill(defer_review: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        db.add(ProjectRow(id="kbproj", code="KB", name="知识库分片项目"))
        db.flush()
        ver = VersionRow(project_id="kbproj", name="S.1.0.0", status="active")
        db.add(ver)
        db.flush()
        db.add(ProjectAccountRow(project_id="kbproj", alias="tester_a", role="QA"))
        for i in range(1, 13):
            db.add(
                KnowledgeDocRow(
                    project_id="kbproj",
                    title=f"历史需求文档{i:02d}.docx",
                    category="history_req" if i <= 9 else "history_defect",
                    content_md=f"# 文档{i}\n需求内容 {i}",
                )
            )
        db.add(BusinessRuleRow(project_id="kbproj", code="BR-0001", title="登录校验规则", module="账号", category="business", content="登录必须校验账号状态"))
        db.add(BusinessRuleRow(project_id="kbproj", code="BR-0002", title="权限隔离规则", module="账号", category="permission", content="越权必须返回 403"))
        task = AgentTaskRow(project_id="kbproj", version_id=ver.id, workflow="case_design", status="running")
        db.add(task)
        db.flush()
        tid, vid = task.id, ver.id

    calls: list[str] = []

    async def _fake_run_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
        calls.append(task.label)
        work = Store(task.project.id).session_dir(task.task_id) / "work"
        work.mkdir(parents=True, exist_ok=True)
        manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
        tools = {t.name: t.handler for t in task.mcp_tools}
        if task.workflow == "case_review":
            assert not defer_review
            return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=1, context_manifest=manifest)

        if task.label.startswith("知识库分片"):
            shard = json.loads((work / ".aqa-context" / "kb_shard.json").read_text(encoding="utf-8"))
            docs = shard["knowledge_docs"]
            idx = int(shard["shard_index"])
            payloads: list[dict] = []
            for j, d in enumerate(docs):
                if idx == 1 and j == len(docs) - 1:
                    continue  # 故意漏掉 1 份文档，验证自动补漏
                if idx == 1 and j == 0:
                    payloads.append(_case_payload("跨分片重复用例", d["doc_ref"], "tester_a"))
                else:
                    payloads.append(_case_payload(f"分片{idx}-用例{j}-{d['title']}", d["doc_ref"], "tester_a"))
            if idx == 2:
                # 与分片 1 同标题 -> 去重合并 doc_refs，并带出 BR-0001
                payloads.append(_case_payload("跨分片重复用例", docs[0]["doc_ref"], "tester_a", ["BR-0001"]))
            res = await tools["save_test_cases"]({"test_cases": payloads})
            assert not res.get("is_error"), res
            return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=2, context_manifest=manifest)

        if task.label.startswith("覆盖率补漏"):
            gap = json.loads((work / ".aqa-context" / "kb_gap.json").read_text(encoding="utf-8"))
            doc_ref = gap["uncovered_docs"][0]["doc_ref"] if gap.get("uncovered_docs") else None
            rule_code = gap["uncovered_rules"][0]["code"] if gap.get("uncovered_rules") else None
            payload = _case_payload(
                "补漏-越权隔离规则用例",
                doc_ref or ".aqa-context/knowledge/001_doc.md",
                "tester_a",
                [rule_code] if rule_code else ["BR-0002"],
            )
            res = await tools["save_test_cases"]({"test_cases": [payload]})
            assert not res.get("is_error"), res
            return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=2, context_manifest=manifest)

        return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=1, context_manifest=manifest)

    monkeypatch.setattr(agent_runner, "run_agent", _fake_run_agent)
    asyncio.run(workflows.run_case_design(tid, "kbproj", vid, None, ["functional", "security"], 0, None, defer_review=defer_review))

    with session_scope() as db:
        task_row = db.get(AgentTaskRow, tid)
        events = recent(db, tid)
        rows = db.scalars(select(CaseRow).where(CaseRow.project_id == "kbproj", CaseRow.version_id == vid)).all()
    assert task_row is not None
    assert task_row.status == "completed", task_row.error
    res = task_row.result
    assert res["sharding"]["enabled"] is True
    assert res["sharding"]["shards_total"] == 2
    assert res["sharding"]["dedupe"]["merged_duplicates"] >= 1
    assert res["review_deferred"] == defer_review
    assert len(res["stage1_case_ids"]) == 11
    assert len(res["gap_fill_case_ids"]) == 1
    assert res["count"] == 12
    cov = res["coverage"]
    assert cov["docs_total"] == 12 and cov["docs_covered"] == 12 and cov["uncovered_docs"] == []
    assert cov["rules_total"] == 2 and cov["rules_covered"] == 2 and cov["uncovered_rules"] == []
    assert cov["gap_fill_rounds"] == 1 and cov["gap_fill_added_cases"] == 1
    assert res["coverage_before_gap_fill"]["docs_covered"] == 11
    assert res["coverage_before_gap_fill"]["rules_covered"] == 1
    assert len(rows) == 12
    ev_types = {e.get("type") for e in events}
    assert {"kb_sharding_started", "kb_gap_fill_round_completed", "kb_coverage_completed"} <= ev_types
    assert any(c.startswith("知识库分片") for c in calls)
    assert any(c.startswith("覆盖率补漏") for c in calls)
    reset_engine()
    load_models.cache_clear()


def test_kb_doc_sharding_rule_extraction_coverage_and_gap_fill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        db.add(ProjectRow(id="rulekb", code="RKB", name="规则分片项目"))
        db.flush()
        for i in range(1, 13):
            db.add(
                KnowledgeDocRow(
                    project_id="rulekb",
                    title=f"规则来源文档{i:02d}.docx",
                    category="history_req" if i <= 9 else "history_defect",
                    content_md=f"# 文档{i}\n规则内容 {i}",
                )
            )
        task = AgentTaskRow(project_id="rulekb", workflow="rule_extraction", status="running")
        db.add(task)
        db.flush()
        tid = task.id

    calls: list[str] = []

    def _rule(doc_ref: str, title: str) -> dict:
        return {
            "title": title,
            "module": "账号与权限",
            "category": "business",
            "content": f"规则内容 {title}",
            "trace": {"doc_refs": [doc_ref]},
        }

    async def _fake_run_agent(task: AgentTask, settings: RuntimeSettings) -> AgentResult:
        calls.append(task.label)
        work = Store(task.project.id).session_dir(task.task_id) / "work"
        work.mkdir(parents=True, exist_ok=True)
        manifest = await task.prepare_workdir_hook(work) if task.prepare_workdir_hook else None
        tools = {t.name: t.handler for t in task.mcp_tools}
        if task.label.startswith("业务规则分片"):
            shard = json.loads((work / ".aqa-context" / "kb_rule_shard.json").read_text(encoding="utf-8"))
            docs = shard["knowledge_docs"]
            idx = int(shard["shard_index"])
            rules: list[dict] = []
            for j, d in enumerate(docs):
                if idx == 1 and j == len(docs) - 1:
                    continue
                title = "跨分片重复规则" if idx == 1 and j == 0 else f"规则分片{idx}-{j}-{d['title']}"
                rules.append(_rule(d["doc_ref"], title))
            if idx == 2:
                rules.append(_rule(docs[0]["doc_ref"], "跨分片重复规则"))
            res = await tools["save_business_rules"]({"rules": rules})
            assert not res.get("is_error"), res
            return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=2, context_manifest=manifest)
        if task.label.startswith("规则补漏"):
            gap = json.loads((work / ".aqa-context" / "kb_rule_gap.json").read_text(encoding="utf-8"))
            rules = [_rule(d["doc_ref"], f"补漏规则-{d['title']}") for d in gap.get("uncovered_docs") or []]
            res = await tools["save_business_rules"]({"rules": rules})
            assert not res.get("is_error"), res
            return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=2, context_manifest=manifest)
        return AgentResult(task_id=task.task_id, status="completed", model="test-model", num_turns=1, context_manifest=manifest)

    monkeypatch.setattr(agent_runner, "run_agent", _fake_run_agent)
    asyncio.run(workflows.run_rule_extraction(tid, "rulekb", [], False, None))

    with session_scope() as db:
        task_row = db.get(AgentTaskRow, tid)
        events = recent(db, tid)
        rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == "rulekb")).all()
    assert task_row is not None
    assert task_row.status == "completed", task_row.error
    res = task_row.result
    assert res["sharding"]["enabled"] is True
    assert res["sharding"]["shards_total"] == 2
    assert len(res["rules_created"]) == 12
    assert len(res["rules_updated"]) >= 1
    cov = res["coverage"]
    assert cov["mode"] == "rules_kb_sharded"
    assert cov["docs_total"] == 12 and cov["docs_covered"] == 12 and cov["uncovered_docs"] == []
    assert cov["rules_created"] == 12 and cov["rules_total"] == 12
    assert cov["gap_fill_rounds"] == 1 and cov["gap_fill_added_rules"] == 1
    assert res["coverage_before_gap_fill"]["docs_covered"] == 11
    dup_rule = next(r for r in rules if r.title == "跨分片重复规则")
    assert len((dup_rule.trace or {}).get("doc_refs") or []) >= 2
    ev_types = {e.get("type") for e in events}
    assert {"kb_sharding_started", "kb_gap_fill_round_completed", "kb_coverage_completed"} <= ev_types
    assert any(c.startswith("业务规则分片") for c in calls)
    assert any(c.startswith("规则补漏") for c in calls)
    reset_engine()
    load_models.cache_clear()

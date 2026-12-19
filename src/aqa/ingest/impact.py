"""增量范围只作选测和设计提示。提交按第一父链遍历，不能把旁支的提交误当成本次改动。"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from sqlalchemy import select

from aqa.db.tables import BusinessRuleRow, TestCaseRow


def commit_range(revisions: list[dict], base: str) -> dict:
    hits = [
        (repo, c["sha"])
        for repo in revisions
        for c in repo.get("commits", [])
        if c["sha"].startswith(base.lower())
    ]
    if len(hits) != 1:
        raise ValueError("未找到唯一基准提交，请使用当前包已索引的完整提交号，或改用版本包对比")
    repo, start = hits[0]
    commits = {c["sha"]: c for c in repo["commits"]}
    current = repo["head"]
    prefix = repo["root"].strip("/")
    files = set()
    path = []
    # 每个提交记录相对第一父提交的变化。走到基准时停止，不能把基准自身的改动也算进去。
    while current != start:
        item = commits.get(current)
        if (
            not item
            or current in path
            or not item["parents"]
            or item.get("truncated")
            or item.get("missing_parent")
        ):
            raise ValueError("第一父链不可达或文件清单不完整，请改用版本包对比")
        path.append(current)
        files.update(item["files"])
        current = item["parents"][0]
    # 上传包可能包含尚未提交的文件变动，单靠提交历史会漏掉这部分待测代码。
    for changes in repo["workspace"].values():
        files.update(changes)
    return {
        "base": start,
        "head": repo["head"],
        "count": len(path),
        "root": prefix,
        "files": sorted(f"{prefix}/{f}" if prefix else f for f in files),
    }


def scan_apis(project_id, repos):
    """复用源码包指纹缓存，也扫描仍在共享盘上的上版包，以覆盖已删除的接口。"""
    from aqa.context.code_map_collector import collect_repo_code_map
    from aqa.db.sources import snapshot_root

    sources = []
    for repo in repos:
        if not repo.get("snapshot_id"):
            continue
        sources.append(repo)
        base = repo["comparison"].get("base_snapshot_id")
        if base:
            folder = snapshot_root(base) / "repo" / repo["name"]
            if folder.is_dir():
                sources.append({**repo, "local_path": str(folder), "snapshot_id": base})
    if not sources:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        collect_repo_code_map(sources, Path(tmp), project_id)
        return json.loads((Path(tmp) / "backend_apis.json").read_text())


def _refs(trace, name):
    values = trace.get(name) or []
    return [values] if isinstance(values, str) else values if isinstance(values, list) else []


def impact(db, project_id, files, apis):
    """一次构造反向索引，历史用例只查询必要列。结果有界，避免把全项目正文塞给模型。"""
    paths = {p.split(":", 1)[-1].replace("\\", "/").lower().lstrip("./") for p in files}
    if not paths:
        return {"apis": [], "rules": [], "cases": [], "counts": {}}
    routes = {
        f"{ep['method']} {ep['path']}"
        for ep in apis
        if ep.get("file", "").lower() in paths and ep.get("path")
    }
    api_paths = {route.split(" ", 1)[1] for route in routes}

    def matches(trace):
        if not isinstance(trace, dict):
            return False
        for ref in _refs(trace, "code_refs") + _refs(trace, "code"):
            name = re.sub(r"(?:#|:)L?\d+(?:-L?\d+)?$", "", str(ref)).split(":", 1)[-1].lower().lstrip("./")
            if name in paths:
                return True
        return any(str(ep).split("?")[0].split(" ")[-1] in api_paths for ep in _refs(trace, "api_endpoints"))

    rule = BusinessRuleRow
    rules = {
        r.id: r.code
        for r in db.execute(
            select(rule.id, rule.code, rule.trace)
            .where(rule.project_id == project_id, rule.status == "active")
            .order_by(rule.code)
        )
        if matches(r.trace)
    }
    tc = TestCaseRow
    cases = []
    for c in db.execute(
        select(tc.id, tc.code, tc.version_id, tc.title, tc.trace, tc.rule_ids)
        .where(tc.project_id == project_id, tc.status.notin_(["deprecated", "rejected"]))
        .order_by(tc.priority, tc.code)
    ):
        linked = [rules[k] for k in (c.rule_ids or []) if k in rules]
        if linked or matches(c.trace):
            cases.append(
                {
                    "id": c.id,
                    "code": c.code,
                    "version_id": c.version_id,
                    "title": c.title,
                    "rules": linked[:10],
                }
            )
    return {
        "apis": sorted(routes)[:100],
        "rules": list(rules.values())[:100],
        "cases": cases[:100],
        "counts": {"apis": len(routes), "rules": len(rules), "cases": len(cases)},
        "case_ids": [c["id"] for c in cases],
    }

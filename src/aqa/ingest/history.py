"""只索引 ZIP 中的 Git 对象与引用，不装载用户配置、钩子、远程或工作树指针。"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from zipfile import ZipInfo

from aqa.ingest.source_zip import _source_path, compare_sources

GIT_DIR = re.compile(r"(?:^|/)(\.git|\.gjt)/")
META = re.compile(
    r"HEAD|shallow|packed-refs|refs/(?:heads|tags)/.+|objects/(?:[0-9a-f]{2}/[0-9a-f]{38}|pack/pack-[0-9a-f]{40}\.(?:pack|idx))"
)


def stage(archive, folder):
    """调用方已校验每个路径；额外限制 Git 解压总量。根目录和嵌套仓库分别编号。"""
    roots = {}
    total = 0
    # 部分打包工具会改名为 .gjt。同一工作树只读一套元数据，与 ZIP 排列顺序无关。
    candidates = []
    native_roots = set()
    for entry in archive.infolist():
        directory = GIT_DIR.search(entry.filename)
        if not directory or entry.is_dir():
            continue
        prefix = entry.filename[: directory.start()]
        name = entry.filename[directory.end() :]
        if not META.fullmatch(name):
            continue
        if directory[1] == ".git":
            native_roots.add(prefix)
        candidates.append((prefix, directory[1], name, entry))

    for prefix, directory_name, name, entry in candidates:
        if directory_name == ".gjt" and prefix in native_roots:
            continue
        index = roots.setdefault(prefix, len(roots))
        total += entry.file_size
        if total > 300 * 1024**2 or len(roots) > 12:
            raise ValueError("Git 历史超过解析上限")
        dest = folder / "objects" / str(index) / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        with archive.open(entry) as src, dest.open("xb") as out:
            shutil.copyfileobj(src, out)
    if roots:
        (folder / "roots.json").write_text(json.dumps(roots))
    return bool(roots)


def text(raw):
    return raw.decode("utf-8", "replace")


def read_repo(folder, prefix, index, source, base):
    from dulwich.diff_tree import tree_changes
    from dulwich.object_store import iter_tree_contents
    from dulwich.repo import Repo

    root = folder / "objects" / str(index)
    (root / "refs").mkdir(exist_ok=True)
    (root / "objects").mkdir(exist_ok=True)
    commits = []
    checkout = {}
    refs = {}
    partial = (root / "shallow").exists()
    with Repo(root, bare=True) as repo:
        head = repo.head()
        for ref in islice(repo.refs.keys(), 500):
            if ref.startswith((b"refs/heads/", b"refs/tags/")):
                refs[text(ref)[5:]] = text(repo.refs[ref])
        branch = text(repo.refs.read_ref(b"HEAD") or b"").removeprefix("ref: refs/heads/")
        for entry in iter_tree_contents(repo.object_store, repo[head].tree, max_depth=48):
            path = text(entry.path)
            if not path.startswith("/") and _source_path(ZipInfo(path)):
                checkout[path] = text(entry.sha)
            if len(checkout) > 20000:
                raise ValueError("tree limit")
        for entry in repo.get_walker(include=[head], max_entries=201):
            if len(commits) == 200:
                partial = True
                break
            c = entry.commit
            files = []
            # 浅克隆可能缺少父提交。此时无法计算差异，不能像根提交一样把所有文件当成新增。
            if c.parents and c.parents[0] not in repo:
                partial = True
            else:
                old = repo[c.parents[0]].tree if c.parents else None
                # 多读一项用于判断是否截断。选测依赖完整变更清单，不能把展示上限当成真实改动数。
                for change in islice(tree_changes(repo.object_store, old, c.tree), 101):
                    files.append(text((change.new or change.old).path)[:300])
            commits.append(
                {
                    "sha": text(c.id),
                    "parents": [text(p) for p in c.parents[:8]],
                    "author": text(c.author).split("<")[0].strip()[:80],
                    "time": datetime.fromtimestamp(c.commit_time, UTC).isoformat(),
                    "subject": text(c.message).split("\n")[0][:240],
                    "files": files[:100],
                    "truncated": len(files) > 100,
                    "missing_parent": bool(c.parents and c.parents[0] not in repo),
                }
            )
    # 工作区文件要按 Git blob 的格式计算对象 ID，才能与提交树中的对象逐项比对。
    manifest = {}
    for path in source.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            manifest[path.relative_to(source).as_posix()] = hashlib.sha1(
                f"blob {len(data)}\0".encode() + data
            ).hexdigest()
    return {
        "root": prefix,
        "head": text(head),
        "branch": branch,
        "refs": refs,
        "commits": commits,
        "partial": partial,
        "workspace": compare_sources(checkout, manifest),
        "base": base,
        "base_found": bool(base and any(c["sha"] == base for c in commits)),
    }


def history(folder):
    path = folder / "history.json"
    return json.loads(path.read_text()) if path.is_file() else []


def analyze(folder):
    roots = json.loads((folder / "roots.json").read_text())
    repo = next((folder / "repo").iterdir())
    previous = json.loads((folder / "previous.json").read_text())
    rows = []
    for prefix, index in roots.items():
        try:
            rows.append(read_repo(folder, prefix, index, repo / prefix, previous.get(prefix)))
        except Exception:  # noqa: BLE001 - 单个仓库损坏时其余仓库仍可用
            rows.append({"root": prefix, "error": "历史不完整或格式不支持，使用源码快照差异"})
    (folder / "history.tmp").write_text(json.dumps(rows, ensure_ascii=False))
    os.replace(folder / "history.tmp", folder / "history.json")


def discard_objects(snapshot_id: str) -> None:
    """只清理为解析暂存的对象，不改变源码、版本差异和已经生成的摘要。"""
    from aqa.db.sources import snapshot_root

    shutil.rmtree(snapshot_root(snapshot_id) / "objects", ignore_errors=True)


def index_snapshot(snapshot_id: str) -> str | None:
    from aqa.db.session import session_scope
    from aqa.db.sources import snapshot_root
    from aqa.db.tables import SourceSnapshotRow

    folder = snapshot_root(snapshot_id)
    with session_scope() as db:
        row = db.get(SourceSnapshotRow, snapshot_id)
        if not row:
            return None
        state = row.comparison.get("history")
        if state != "pending":
            return state
        base = row.comparison.get("base_snapshot_id")
    try:
        # 子进程用 os.replace 一次发布整个摘要。若上次中断在数据库提交前，
        # 直接使用已发布的文件，避免重试时用已清理的对象目录覆盖有效结果。
        if not (folder / "history.json").is_file():
            previous = history(snapshot_root(base)) if base else []
            previous_heads = {r["root"]: r.get("head") for r in previous}
            (folder / "previous.json").write_text(json.dumps(previous_heads))
            subprocess.run(
                [sys.executable, "-m", "aqa.ingest.history", str(folder)],
                timeout=45,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        result = history(folder)
        if not result:
            raise ValueError("未生成 Git 历史摘要")
        status = "partial" if any(r.get("error") or r.get("partial") for r in result) else "ready"
    except (OSError, subprocess.SubprocessError, ValueError):
        status = "failed"
    finally:
        discard_objects(snapshot_id)
    with session_scope() as db:
        row = db.get(SourceSnapshotRow, snapshot_id, with_for_update=True)
        if not row:
            return None
        # 索引在子进程中运行，期间任务可能已被取消。只允许仍处于等待状态的快照接收结果。
        if row.comparison.get("history") != "pending":
            return row.comparison.get("history")
        row.comparison = {**row.comparison, "history": status}
    return status


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (35, 35))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    analyze(Path(sys.argv[1]))

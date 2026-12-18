"""本地代码仓库只读 Git 快照采集器。

严格遵循只读原则：
- 所有命令统一使用 `git -c safe.directory=* -C <repo_path>` 并设置 `GIT_OPTIONAL_LOCKS=0`；
- 绝不执行写工作区、修改索引、切换分支或网络访问命令；
- 对缺失路径、非 Git 目录或空提交仓库平稳降级。
"""

from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GIT_TIMEOUT_S = 15
MAX_DIFF_BYTES = 512 * 1024  # 512 KB


def _run_git_readonly(repo_path: Path, args: list[str], *, timeout: int = GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
    )


def inspect_repo_git(repo_path: Path) -> dict[str, Any]:
    """只读探测本地代码仓的 Git 分支、HEAD 提交与工作区脏状态。"""
    rp = Path(repo_path)
    base: dict[str, Any] = {
        "name": rp.name,
        "path": str(rp),
        "exists": False,
        "is_git_repo": False,
        "branch": "",
        "head_sha": "",
        "head_short": "",
        "head_subject": "",
        "head_author": "",
        "head_date": "",
        "dirty": False,
        "changed_files_count": 0,
        "modified_files_count": 0,
        "untracked_files_count": 0,
        "error": "",
    }
    if not rp.exists() or not rp.is_dir():
        base["error"] = f"本地路径不存在或不是目录: {rp}"
        return base
    base["exists"] = True
    # workspace 可能位于 AQA 自身 Git 树下，禁止向父目录借用提交历史。
    if not (rp / ".git").exists():
        base["error"] = "目录不是独立 Git 仓库"
        return base

    try:
        chk = _run_git_readonly(rp, ["rev-parse", "--is-inside-work-tree"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        base["error"] = f"执行 git 失败: {exc}"
        return base

    if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
        base["error"] = (chk.stderr or chk.stdout or "目录不是 Git 仓库").strip()[:300]
        return base

    base["is_git_repo"] = True

    try:
        br = _run_git_readonly(rp, ["rev-parse", "--abbrev-ref", "HEAD"])
        if br.returncode == 0:
            branch = br.stdout.strip()
            base["branch"] = "(detached)" if branch == "HEAD" else branch
        else:
            sym = _run_git_readonly(rp, ["symbolic-ref", "--short", "HEAD"])
            if sym.returncode == 0:
                base["branch"] = sym.stdout.strip()

        head = _run_git_readonly(rp, ["rev-parse", "HEAD"])
        if head.returncode == 0:
            sha = head.stdout.strip()
            base["head_sha"] = sha
            base["head_short"] = sha[:8]
            meta = _run_git_readonly(rp, ["show", "-s", "--format=%s%x1f%an%x1f%aI", "HEAD"])
            if meta.returncode == 0:
                parts = meta.stdout.strip().split("\x1f")
                if len(parts) >= 1:
                    base["head_subject"] = parts[0]
                if len(parts) >= 2:
                    base["head_author"] = parts[1]
                if len(parts) >= 3:
                    base["head_date"] = parts[2]
        else:
            base["error"] = "仓库尚无提交记录"

        st = _run_git_readonly(rp, ["status", "--porcelain"])
        if st.returncode == 0:
            lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
            untracked = sum(1 for ln in lines if ln.startswith("??"))
            modified = len(lines) - untracked
            base["dirty"] = len(lines) > 0
            base["changed_files_count"] = len(lines)
            base["modified_files_count"] = modified
            base["untracked_files_count"] = untracked
    except (OSError, subprocess.TimeoutExpired) as exc:
        base["error"] = f"采集 Git 元信息超时或异常: {exc}"

    return base


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    notice = b"\n\n# ... [truncated at 512KB limit to keep context compact]\n"
    keep = max(0, max_bytes - len(notice))
    clipped = raw[:keep].decode("utf-8", errors="ignore")
    return clipped + notice.decode("utf-8")


def collect_repo_git_snapshot(repo_path: Path, out_dir: Path) -> dict[str, Any]:
    """只读采集仓库 Git 快照到 out_dir，生成 info.json / recent_log.md / hotspots.md / recent_diff.patch。"""
    rp = Path(repo_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    info = inspect_repo_git(rp)
    collected_at = datetime.now(UTC).isoformat()
    info_payload = {**info, "collected_at": collected_at}
    (out / "info.json").write_text(json.dumps(info_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if not info["exists"] or not info["is_git_repo"]:
        reason = info["error"] or "目录不可用或不是 Git 仓库"
        (out / "recent_log.md").write_text(
            f"# 最近提交历史：{rp.name}\n\n> 无法采集 Git 历史：{reason}\n", encoding="utf-8"
        )
        (out / "hotspots.md").write_text(
            f"# 高频变更热点文件：{rp.name}\n\n> 无法采集变更热点：{reason}\n", encoding="utf-8"
        )
        (out / "recent_diff.patch").write_text(f"# No git diff available: {reason}\n", encoding="utf-8")
        return {
            **info_payload,
            "snapshot_dir": str(out),
            "files": ["info.json", "recent_log.md", "hotspots.md", "recent_diff.patch"],
        }

    # 1. recent_log.md (最近 40 次提交 + --stat)
    log_body = ""
    if info["head_sha"]:
        try:
            log_res = _run_git_readonly(
                rp,
                [
                    "log",
                    "-n",
                    "40",
                    "--stat",
                    "--date=iso-strict",
                    "--pretty=format:### %h %s%n- Author: %an <%ae> | Date: %ad | Commit: %H%n",
                ],
            )
            if log_res.returncode == 0:
                log_body = log_res.stdout.strip()
            else:
                log_body = f"> git log 失败: {log_res.stderr.strip()}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            log_body = f"> git log 异常: {exc}"
    else:
        log_body = "> 仓库尚无任何提交记录。"

    log_md = (
        f"# 最近提交历史（最多 40 条）：{rp.name}\n\n"
        f"- 路径：`{rp}`\n"
        f"- 分支：`{info['branch']}`\n"
        f"- HEAD：`{info['head_short']}` ({info['head_subject']})\n"
        f"- 工作区状态：{'有未提交改动 (' + str(info['changed_files_count']) + ' 个文件)' if info['dirty'] else '干净'}\n\n"
        f"{log_body}\n"
    )
    (out / "recent_log.md").write_text(log_md, encoding="utf-8")

    # 2. hotspots.md (近 100 次提交高频变更文件 TOP 50)
    hotspot_lines = [
        f"# 高频变更热点文件 TOP 50（近 100 次提交）：{rp.name}\n",
        "高频变更文件通常对应核心业务逻辑或缺陷多发区，适合作为回归和探索重点。\n",
    ]
    if info["head_sha"]:
        try:
            hs_res = _run_git_readonly(rp, ["log", "-n", "100", "--name-only", "--pretty=format:"])
            if hs_res.returncode == 0:
                counts = Counter(ln.strip() for ln in hs_res.stdout.splitlines() if ln.strip())
                top50 = counts.most_common(50)
                if top50:
                    hotspot_lines.append("| 排名 | 变更次数 | 文件路径 |")
                    hotspot_lines.append("| --- | --- | --- |")
                    for idx, (fpath, cnt) in enumerate(top50, start=1):
                        hotspot_lines.append(f"| {idx} | {cnt} | `{fpath}` |")
                else:
                    hotspot_lines.append("> 近 100 次提交未统计到文件变更。")
            else:
                hotspot_lines.append(f"> 热点统计失败: {hs_res.stderr.strip()}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            hotspot_lines.append(f"> 热点统计异常: {exc}")
    else:
        hotspot_lines.append("> 仓库尚无提交记录。")
    (out / "hotspots.md").write_text("\n".join(hotspot_lines) + "\n", encoding="utf-8")

    # 3. recent_diff.patch (工作区未提交差异 + 最近最多 10 次提交差异，总计上限 512KB)
    diff_sections: list[str] = []
    if info["head_sha"]:
        try:
            st_short = _run_git_readonly(rp, ["status", "--short"])
            if st_short.returncode == 0 and st_short.stdout.strip():
                diff_sections.append("# === Working Tree Status ===\n" + st_short.stdout.strip())

            wt_diff = _run_git_readonly(rp, ["diff", "--no-color", "HEAD"])
            if wt_diff.returncode == 0 and wt_diff.stdout.strip():
                diff_sections.append("# === Uncommitted Diff vs HEAD ===\n" + wt_diff.stdout)

            # 最近 10 次提交差异
            rev_count_res = _run_git_readonly(rp, ["rev-list", "--count", "HEAD"])
            rev_count = int(rev_count_res.stdout.strip()) if rev_count_res.returncode == 0 and rev_count_res.stdout.strip().isdigit() else 1
            if rev_count > 1:
                depth = min(10, rev_count - 1)
                hist_diff = _run_git_readonly(rp, ["diff", "--no-color", f"HEAD~{depth}..HEAD"])
                if hist_diff.returncode == 0 and hist_diff.stdout.strip():
                    diff_sections.append(f"# === Recent Commits Diff (HEAD~{depth}..HEAD) ===\n" + hist_diff.stdout)
            else:
                first_diff = _run_git_readonly(rp, ["show", "--no-color", "--format=medium", "HEAD"])
                if first_diff.returncode == 0 and first_diff.stdout.strip():
                    diff_sections.append("# === Initial Commit ===\n" + first_diff.stdout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            diff_sections.append(f"# Diff collection warning: {exc}")
    else:
        diff_sections.append("# Repository has no commits yet.")

    raw_patch = "\n\n".join(diff_sections).strip() + "\n"
    capped_patch = _truncate_utf8_bytes(raw_patch, MAX_DIFF_BYTES)
    (out / "recent_diff.patch").write_text(capped_patch, encoding="utf-8")

    return {
        **info_payload,
        "snapshot_dir": str(out),
        "files": ["info.json", "recent_log.md", "hotspots.md", "recent_diff.patch"],
    }

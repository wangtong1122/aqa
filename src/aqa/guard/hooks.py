"""Claude Agent SDK 的 PreToolUse 守卫。

在 data-agent `deploy/coding-runtime/hooks/pre-tool-guard.mjs` 的基础上改写为 Python，并增加 AQA 规则：
- 文件读写只能落在本工作流允许的目录（被测代码只读、会话工作目录可写）；
- 禁止直接运行 pytest / 数据库客户端（必须走平台 MCP 工具，凭证和只读守卫都在工具里）；
- 禁止提权、容器/集群命令、主动联网工具、环境变量探测、读取密钥类文件。
沙箱镜像与网络策略是真正的边界，这里是让模型得到明确反馈的第一道防线。
"""

from __future__ import annotations

import contextlib
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROTECTED_PATH_PATTERNS = [
    re.compile(r"(^|/)\.env($|/|\.)", re.IGNORECASE),
    re.compile(r"(^|/)\.(ssh|aws|gnupg|kube|docker|claude|codex)(/|$)", re.IGNORECASE),
    re.compile(r"\.(pem|key|p12|pfx|jks|keystore)$", re.IGNORECASE),
    re.compile(r"(^|/)id_(rsa|ed25519|ecdsa)", re.IGNORECASE),
    re.compile(r"^/(proc|sys|dev|run|etc)(/|$)", re.IGNORECASE),
    re.compile(r"(^|/)config/(models\.ya?ml|projects)(/|$)", re.IGNORECASE),
]

BLOCKED_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(sudo|su|kubectl|docker|podman|nerdctl|crictl|chroot|nsenter|helm)\b", re.IGNORECASE), "提权或容器/集群命令"),
    (re.compile(r"\b(curl|wget|nc|ncat|netcat|telnet|ssh|scp|sftp|rsync|ftp)\b", re.IGNORECASE), "主动联网工具"),
    (re.compile(r"(^|[\s;&|(])(printenv|env|set|export)(\s*$|\s*[|>;&])", re.IGNORECASE), "环境变量探测"),
    (re.compile(r"\$\{?[A-Z_]*(SECRET|TOKEN|KEY|PASSWORD|DSN)[A-Z_]*\}?", re.IGNORECASE), "读取敏感环境变量"),
    (re.compile(r"(^|[\s;&|(])(python\d*(\.\d+)?\s+-m\s+)?(pytest|py\.test)\b", re.IGNORECASE), "直接运行 pytest（请使用 mcp__aqa__run_tests）"),
    (re.compile(r"\b(mysql|mysqldump|psql|pg_dump|mongo|mongosh|redis-cli|sqlite3)\b", re.IGNORECASE), "数据库客户端（请使用 mcp__aqa__query_readonly_db）"),
    (re.compile(r"\b(pip|pip3|uv|npm|pnpm|yarn|apt|apt-get|brew)\s+(install|add|i)\b", re.IGNORECASE), "安装依赖"),
    (re.compile(r"\bplaywright\s+(install|codegen|open)\b", re.IGNORECASE), "Playwright 安装/录制"),
    (re.compile(r"\bgit\s+(push|commit|reset|checkout|clean|rebase|merge|stash|remote|config)\b", re.IGNORECASE), "修改被测仓库的 git 操作"),
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f?\s+(/|~)", re.IGNORECASE), "危险删除"),
    (re.compile(r"/proc/|/etc/(shadow|passwd)", re.IGNORECASE), "系统敏感文件"),
]

FILE_PATH_FIELDS = ("file_path", "path", "notebook_path", "directory", "target_file")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Glob", "Grep", "LS"}


@dataclass
class GuardPolicy:
    read_roots: list[Path]
    write_roots: list[Path]
    cwd: Path
    events: list[dict[str, Any]] = field(default_factory=list)
    on_deny: Callable[[str, str, dict[str, Any]], None] | None = None

    def _resolve(self, raw: str) -> Path:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = self.cwd / p
        try:
            return p.resolve()
        except OSError:
            return p

    @staticmethod
    def _under(path: Path, roots: list[Path]) -> bool:
        for root in roots:
            try:
                path.relative_to(root.resolve())
                return True
            except ValueError:
                continue
        return False

    def evaluate(self, tool_name: str, tool_input: dict[str, Any]) -> str | None:
        """返回拒绝原因；None 表示放行。"""
        # 1. 文件类工具
        for fld in FILE_PATH_FIELDS:
            raw = tool_input.get(fld)
            if not isinstance(raw, str) or not raw.strip():
                continue
            norm = raw.strip().replace("\\", "/")
            for pat in PROTECTED_PATH_PATTERNS:
                if pat.search(norm):
                    return f"安全策略禁止访问受保护路径（{fld}={raw}）"
            resolved = self._resolve(norm)
            if tool_name in WRITE_TOOLS:
                if not self._under(resolved, self.write_roots):
                    return f"只允许在工作目录内写文件：{[str(r) for r in self.write_roots]}；被拒绝路径 {resolved}"
            elif (tool_name in READ_TOOLS or tool_name.startswith("Read")) and not self._under(
                resolved, self.read_roots + self.write_roots
            ):
                return f"只允许读取被测代码库与工作目录；被拒绝路径 {resolved}"

        # 2. Bash
        if tool_name == "Bash":
            command = str(tool_input.get("command") or "")
            for pat, label in BLOCKED_COMMAND_PATTERNS:
                if pat.search(command):
                    return f"安全策略禁止执行该命令：{label}"
            try:
                tokens = shlex.split(command, posix=True)
            except ValueError:
                tokens = command.split()
            for tok in tokens:
                if tok.startswith(("/", "~")) and len(tok) > 1:
                    norm = tok.replace("\\", "/")
                    if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
                        return f"安全策略禁止在命令中访问受保护路径：{tok}"
                    resolved = self._resolve(norm)
                    system_ok = any(str(resolved).startswith(s) for s in ("/usr/", "/bin/", "/tmp/", "/opt/homebrew/", "/dev/null"))
                    if not system_ok and not self._under(resolved, self.read_roots + self.write_roots):
                        return f"命令中引用了允许范围之外的路径：{tok}"
        return None

    def make_hook(self):
        async def pre_tool_use(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
            tool_name = str(input_data.get("tool_name") or "")
            tool_input = input_data.get("tool_input") or {}
            reason = self.evaluate(tool_name, tool_input if isinstance(tool_input, dict) else {})
            if reason:
                input_dict = tool_input if isinstance(tool_input, dict) else {"raw": str(tool_input)}
                self.events.append({"tool": tool_name, "reason": reason, "input": _preview(tool_input)})
                if self.on_deny is not None:
                    with contextlib.suppress(Exception):
                        self.on_deny(tool_name, reason, input_dict)
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            return {}

        return pre_tool_use


def _preview(value: Any, limit: int = 300) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"

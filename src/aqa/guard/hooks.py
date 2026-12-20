"""Claude Agent SDK 的 PreToolUse 守卫。

在 data-agent `deploy/coding-runtime/hooks/pre-tool-guard.mjs` 的基础上改写为 Python，并增加 AQA 规则：
- 文件读写只能落在本工作流允许的目录（被测代码只读、会话工作目录可写）；
- Bash 只读代码仓写保护：拦截重定向、tee、rm、mv、cp、touch、mkdir、rmdir、chmod、chown、ln、truncate、sed -i、perl -i 等
  对 read_roots（含软链 `.aqa-context/repos/<repo>` 解析目标）的写操作，同时拦截含 `-C`/`-c` 参数的修改类 git 子命令；
- 放行针对 read_roots 的只读 git（status/log/diff/show/blame/rev-parse/ls-files/branch --show-current）及只读文本分析命令；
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
EVIDENCE_AGENT = "aqa-evidence"
EVIDENCE_TOOLS = ("Read", "Glob", "Grep")
DELEGATION_TOOLS = {"Agent", "Task"}

_GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
_GIT_MUTATING_SUBCMDS = {
    "push", "commit", "reset", "checkout", "clean", "rebase", "merge", "stash",
    "remote", "config", "tag", "am", "apply", "cherry-pick",
    "add", "rm", "mv", "revert", "switch", "restore", "init", "pull", "fetch",
    "gc", "prune", "worktree", "submodule", "notes", "filter-branch",
}
_GIT_BRANCH_MUTATING_FLAGS = {
    "-D", "-d", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy",
    "-f", "--force", "-u", "--set-upstream-to", "--unset-upstream", "--edit-description",
}
_GIT_BRANCH_READONLY_VALUE_FLAGS = {"--list", "-l", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_REDIR_OP_RE = re.compile(r"^(?:\d*|&)(?:>>|>\||>|<>)$")
_SYSTEM_OK_PREFIXES = ("/usr/", "/bin/", "/tmp/", "/private/tmp/", "/opt/homebrew/", "/dev/null")


@dataclass
class _ShellToken:
    text: str
    quoted: bool = False
    is_sep: bool = False
    is_redir: bool = False


def _lex_shell(command: str) -> list[_ShellToken]:
    """轻量级 Shell 词法拆分：识别引号、命令分隔符与重定向符，避免把引号内字符误判为重定向。"""
    tokens: list[_ShellToken] = []
    n = len(command)
    i = 0
    buf: list[str] = []
    buf_quoted = False

    def flush() -> None:
        nonlocal buf_quoted
        if buf or buf_quoted:
            tokens.append(_ShellToken("".join(buf), quoted=buf_quoted))
            buf.clear()
            buf_quoted = False

    while i < n:
        ch = command[i]
        # 空白字符
        if ch in (" ", "\t", "\r"):
            flush()
            i += 1
            continue
        # 换行视为分隔符
        if ch == "\n":
            flush()
            tokens.append(_ShellToken("\n", is_sep=True))
            i += 1
            continue
        # 注释
        if ch == "#" and not buf and not buf_quoted:
            while i < n and command[i] != "\n":
                i += 1
            continue
        # 单引号
        if ch == "'":
            buf_quoted = True
            i += 1
            while i < n and command[i] != "'":
                buf.append(command[i])
                i += 1
            if i < n:
                i += 1
            continue
        # 双引号
        if ch == '"':
            buf_quoted = True
            i += 1
            while i < n and command[i] != '"':
                if command[i] == "\\" and i + 1 < n and command[i + 1] in ('"', "\\", "$", "`", "\n"):
                    i += 1
                buf.append(command[i])
                i += 1
            if i < n:
                i += 1
            continue
        # 反斜杠转义
        if ch == "\\" and i + 1 < n:
            buf.append(command[i + 1])
            i += 2
            continue
        # 子 shell 括号作为边界
        if ch in ("(", ")"):
            flush()
            tokens.append(_ShellToken(ch, is_sep=True))
            i += 1
            continue
        # 组合分隔符与重定向符
        if ch in (";", "|", "&", ">", "<"):
            two = command[i : i + 2]
            three = command[i : i + 3]
            if three in ("&>>",):
                flush()
                tokens.append(_ShellToken(three, is_redir=True))
                i += 3
                continue
            if two in ("&&", "||"):
                flush()
                tokens.append(_ShellToken(two, is_sep=True))
                i += 2
                continue
            if two in (">>", ">|", "<>", "&>"):
                # 若前面紧贴数字 fd（如 2>>），合并进重定向符
                if buf and not buf_quoted and "".join(buf).isdigit():
                    fd = "".join(buf)
                    buf.clear()
                    tokens.append(_ShellToken(fd + two, is_redir=True))
                else:
                    flush()
                    tokens.append(_ShellToken(two, is_redir=True))
                i += 2
                continue
            if ch == ">":
                if buf and not buf_quoted and "".join(buf).isdigit():
                    fd = "".join(buf)
                    buf.clear()
                    tokens.append(_ShellToken(fd + ">", is_redir=True))
                else:
                    flush()
                    tokens.append(_ShellToken(">", is_redir=True))
                i += 1
                continue
            if ch in (";", "|", "&"):
                # 注意 `2>&1` 中 `&` 紧跟在 `>` 后时不应作为分隔符
                if ch == "&" and tokens and tokens[-1].is_redir and not buf:
                    buf.append(ch)
                    i += 1
                    continue
                flush()
                tokens.append(_ShellToken(ch, is_sep=True))
                i += 1
                continue
            if ch == "<":
                flush()
                tokens.append(_ShellToken("<", is_sep=False))
                i += 1
                continue
        buf.append(ch)
        i += 1
    flush()
    return tokens


def _split_segments(tokens: list[_ShellToken]) -> list[list[_ShellToken]]:
    segs: list[list[_ShellToken]] = []
    cur: list[_ShellToken] = []
    for tok in tokens:
        if tok.is_sep:
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


def _extract_mutating_targets_for_cmd(cmd_name: str, args: list[str]) -> list[str]:
    """根据具体命令语义，返回可能被写入/删除/修改的目标路径列表。"""
    base = Path(cmd_name).name.lower()
    if base in ("tee", "rm", "rmdir", "touch"):
        return [a for a in args if a and not a.startswith("-")]

    if base == "mkdir":
        targets: list[str] = []
        skip_next = False
        for a in args:
            if skip_next:
                skip_next = False
                continue
            if a in ("-m", "--mode"):
                skip_next = True
                continue
            if not a.startswith("-"):
                targets.append(a)
        return targets

    if base == "truncate":
        targets = []
        skip_next = False
        for a in args:
            if skip_next:
                skip_next = False
                continue
            if a in ("-s", "--size", "-r", "--reference"):
                skip_next = True
                continue
            if not a.startswith("-"):
                targets.append(a)
        return targets

    if base == "mv":
        # mv 会删除源路径并写入目标路径，两者都属于写操作
        targets = []
        skip_next = False
        for a in args:
            if skip_next:
                targets.append(a)  # -t <dir> 也是目标目录
                skip_next = False
                continue
            if a in ("-t", "--target-directory"):
                skip_next = True
                continue
            if a.startswith("--target-directory="):
                targets.append(a.split("=", 1)[1])
                continue
            if a in ("-S", "--suffix"):
                skip_next = True
                continue
            if not a.startswith("-"):
                targets.append(a)
        return targets

    if base in ("cp", "ln"):
        # cp / ln 仅目标路径被写入（-t <dir> 或最后一个位置参数；单参数 ln -s <src> 写当前目录）
        pos: list[str] = []
        explicit_t: list[str] = []
        skip_next = ""
        for a in args:
            if skip_next:
                if skip_next == "t":
                    explicit_t.append(a)
                skip_next = ""
                continue
            if a in ("-t", "--target-directory"):
                skip_next = "t"
                continue
            if a.startswith("--target-directory="):
                explicit_t.append(a.split("=", 1)[1])
                continue
            if a in ("-S", "--suffix", "--preserve"):
                skip_next = "other"
                continue
            if not a.startswith("-"):
                pos.append(a)
        if explicit_t:
            return explicit_t
        if len(pos) >= 2:
            return [pos[-1]]
        if base == "ln" and len(pos) == 1:
            return ["."]
        return []

    if base in ("chmod", "chown"):
        pos = []
        has_ref = False
        for a in args:
            if a.startswith("--reference="):
                has_ref = True
                continue
            if not a.startswith("-"):
                pos.append(a)
        return pos if has_ref else pos[1:]

    if base == "sed":
        in_place = False
        pos = []
        skip_next = False
        for a in args:
            if skip_next:
                skip_next = False
                continue
            if a in ("-e", "--expression", "-f", "--file"):
                skip_next = True
                continue
            if a == "--in-place" or a.startswith("--in-place="):
                in_place = True
                continue
            if a.startswith("-") and not a.startswith("--") and len(a) > 1:
                if "i" in a[1:]:
                    in_place = True
                continue
            pos.append(a)
        if not in_place:
            return []
        # 当使用 -i '' / -i.bak 时可能包含空后缀或表达式，全部位置参数都作为候选目标检查
        return pos

    if base == "perl":
        in_place = False
        pos = []
        skip_next = False
        for a in args:
            if skip_next:
                skip_next = False
                continue
            if a in ("-e", "-E", "-I", "-M", "-m"):
                skip_next = True
                continue
            if a.startswith("-") and not a.startswith("--") and len(a) > 1:
                # 例如 -i, -i.bak, -pi, -pie
                flags = a[1:]
                if "i" in flags:
                    in_place = True
                continue
            pos.append(a)
        return pos if in_place else []

    if base == "dd":
        return [a[3:] for a in args if a.startswith("of=") and len(a) > 3]

    return []


@dataclass
class GuardPolicy:
    read_roots: list[Path]
    write_roots: list[Path]
    cwd: Path
    events: list[dict[str, Any]] = field(default_factory=list)
    on_deny: Callable[[str, str, dict[str, Any]], None] | None = None
    subagent_limit: int = 0
    _dispatched: int = field(default=0, init=False)

    def _resolve(self, raw: str, base_cwd: Path | None = None) -> Path:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (base_cwd or self.cwd) / p
        try:
            return p.resolve()
        except OSError:
            return p

    @staticmethod
    def _under(path: Path, roots: list[Path]) -> bool:
        from aqa.common import is_path_under

        return is_path_under(path, roots)

    def _is_readonly_target(self, raw_path: str, base_cwd: Path) -> Path | None:
        """若 raw_path 解析后落入 read_roots 且不在 write_roots，返回解析后的 Path。"""
        if not raw_path or raw_path.startswith("&") or raw_path in ("-", "/dev/null"):
            return None
        resolved = self._resolve(raw_path, base_cwd=base_cwd)
        if self._under(resolved, self.read_roots) and not self._under(resolved, self.write_roots):
            return resolved
        return None

    def _check_git_segment(self, words: list[str], base_cwd: Path) -> str | None:
        """检查 git 命令：拦截任何修改仓库的子命令（含 -C / -c 前置参数），放行只读子命令。"""
        i = 1
        subcmd: str | None = None
        subcmd_args: list[str] = []
        while i < len(words):
            w = words[i]
            if w in _GIT_OPTS_WITH_ARG:
                if w == "-C" and i + 1 < len(words):
                    target = words[i + 1]
                    norm = target.replace("\\", "/")
                    if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
                        return f"安全策略禁止在 git 命令中访问受保护路径：{target}"
                    resolved = self._resolve(norm, base_cwd=base_cwd)
                    if not self._under(resolved, self.read_roots + self.write_roots):
                        return f"git -C 引用了允许范围之外的路径：{target}"
                i += 2
                continue
            if w.startswith("-"):
                i += 1
                continue
            subcmd = w.lower()
            subcmd_args = words[i + 1 :]
            break

        if not subcmd:
            return None
        if subcmd in _GIT_MUTATING_SUBCMDS:
            return f"安全策略禁止执行该命令：修改被测仓库的 git 操作（git {subcmd}）"
        if subcmd == "branch":
            skip_val = False
            for a in subcmd_args:
                if skip_val:
                    skip_val = False
                    continue
                if a in _GIT_BRANCH_MUTATING_FLAGS or a.startswith("--set-upstream-to="):
                    return f"安全策略禁止执行该命令：修改被测仓库的 git 操作（git branch {a}）"
                if a in _GIT_BRANCH_READONLY_VALUE_FLAGS:
                    skip_val = True
                    continue
                if a.startswith("-"):
                    continue
                # 非 flag 位置参数（如 `git branch new-feat`）会创建分支，拒绝
                return f"安全策略禁止执行该命令：修改被测仓库的 git 操作（git branch {a}）"
        return None

    def _check_bash_mutations(self, command: str) -> str | None:
        tokens = _lex_shell(command)
        segments = _split_segments(tokens)
        effective_cwd = self.cwd

        for seg in segments:
            # 1. 提取本段内的所有输出重定向目标，同时收集命令词
            words: list[str] = []
            redir_targets: list[str] = []
            i = 0
            while i < len(seg):
                tok = seg[i]
                if tok.is_redir and _REDIR_OP_RE.match(tok.text):
                    if i + 1 < len(seg):
                        redir_targets.append(seg[i + 1].text)
                        i += 2
                        continue
                else:
                    words.append(tok.text)
                i += 1

            # 校验重定向目标（不可指向受保护路径或只读代码库）
            for raw_target in redir_targets:
                if not raw_target or raw_target.startswith("&") or raw_target == "/dev/null":
                    continue
                norm = raw_target.replace("\\", "/")
                if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
                    return f"安全策略禁止通过重定向写入受保护路径：{raw_target}"
                ro = self._is_readonly_target(norm, effective_cwd)
                if ro is not None:
                    return f"安全策略禁止通过 Bash 重定向修改只读代码库路径：{raw_target} -> {ro}"

            # 跳过命令前缀环境变量赋值（如 LC_ALL=C ...）
            idx = 0
            while idx < len(words) and _ENV_ASSIGN_RE.match(words[idx]):
                idx += 1
            cmd_words = words[idx:]
            if not cmd_words:
                continue

            cmd_base = Path(cmd_words[0]).name.lower()
            cmd_args = cmd_words[1:]

            # 跟踪 `cd <dir>` 以便拦截 `cd <repo> && touch/rm/sed -i ...`
            if cmd_base == "cd":
                dest = next((a for a in cmd_args if a and not a.startswith("-")), "")
                if dest:
                    effective_cwd = self._resolve(dest, base_cwd=effective_cwd)
                continue

            # 2. 检查 git 命令（含 -C / -c 前置参数）
            if cmd_base == "git":
                err = self._check_git_segment(cmd_words, effective_cwd)
                if err:
                    return err
                continue

            # 3. 检查修改类 shell 命令的目标路径
            mut_targets = _extract_mutating_targets_for_cmd(cmd_base, cmd_args)
            for raw_target in mut_targets:
                norm = raw_target.replace("\\", "/")
                if any(p.search(norm) for p in PROTECTED_PATH_PATTERNS):
                    return f"安全策略禁止通过 {cmd_base} 修改受保护路径：{raw_target}"
                ro = self._is_readonly_target(norm, effective_cwd)
                if ro is not None:
                    return f"安全策略禁止通过 Bash ({cmd_base}) 修改只读代码库路径：{raw_target} -> {ro}"

        return None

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
            mut_err = self._check_bash_mutations(command)
            if mut_err:
                return mut_err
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
                    system_ok = any(str(resolved).startswith(s) for s in _SYSTEM_OK_PREFIXES)
                    if not system_ok and not self._under(resolved, self.read_roots + self.write_roots):
                        return f"命令中引用了允许范围之外的路径：{tok}"
        return None

    def _check_dispatch(self, tool_name: str, args: dict[str, Any], is_child: bool) -> str | None:
        if is_child and tool_name not in EVIDENCE_TOOLS:
            return "取证子智能体仅可使用 Read、Glob、Grep，不能再派发子任务"
        if tool_name not in DELEGATION_TOOLS:
            return None
        if not self.subagent_limit or args.get("subagent_type") != EVIDENCE_AGENT:
            return "当前会话未开放该子智能体，请由主智能体继续核实"
        if args.get("run_in_background") or args.keys() - {"subagent_type", "description", "prompt", "run_in_background"}:
            return "只允许前台取证，请使用默认模型，不可切换工作区或恢复其他会话"
        if self._dispatched >= self.subagent_limit:
            return "本次会话已达取证子任务上限，剩余证据由主智能体核实"
        # 同一事件循环内检查并预留整次会话的派发次数，不依赖结束事件的到达顺序。
        self._dispatched += 1
        return None

    def make_hook(self):
        async def pre_tool_use(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
            tool_name = str(input_data.get("tool_name") or "")
            tool_input = input_data.get("tool_input") or {}
            args = tool_input if isinstance(tool_input, dict) else {}
            is_child = bool(input_data.get("agent_id")) or input_data.get("agent_type") == EVIDENCE_AGENT
            reason = self.evaluate(tool_name, args) or self._check_dispatch(tool_name, args, is_child)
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

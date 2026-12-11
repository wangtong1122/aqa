"""Claude Agent SDK 运行器：为一次 Agent 任务准备隔离的工作目录、环境变量、守卫和工具，并记录完整会话。

隔离要点（沿用 data-agent coding-runtime 的做法）：
- 模型请求一律经 Provider Proxy：ANTHROPIC_BASE_URL + 任务 token；所有模型档位封死为当前别名；
- CLI 子进程环境变量白名单：SDK 会继承父进程环境，因此把白名单外的变量全部覆盖为空串；
- CLAUDE_CONFIG_DIR 指向会话目录，不读用户本机的 Claude 配置；setting_sources 只加载工作目录；
- PreToolUse 守卫限制读写范围与命令；关闭遥测、自动升级与非必要外联。
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
)

from aqa.config import ProjectConfig, RuntimeSettings, aqa_home, load_models
from aqa.guard.hooks import GuardPolicy
from aqa.secrets import sign_task_token
from aqa.store import Store, new_id

AGENT_ENV_ALLOWLIST = {"PATH", "LANG", "LC_ALL", "TZ", "TERM", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "TMPDIR"}
DISABLED_TOOLS = ["WebFetch", "WebSearch", "Task", "NotebookEdit", "KillShell", "BashOutput"]


@dataclass
class AgentTask:
    workflow: str
    project: ProjectConfig
    prompt: str
    system_append: str
    builtin_tools: list[str]
    mcp_tools: list[Any]
    skills: list[str]
    max_turns: int
    model: str | None = None
    extra_read_roots: list[Path] = field(default_factory=list)
    extra_write_roots: list[Path] = field(default_factory=list)
    label: str = ""
    task_id: str = field(default_factory=lambda: new_id("TASK"))


@dataclass
class AgentResult:
    task_id: str
    status: str
    model: str
    num_turns: int = 0
    duration_ms: int = 0
    result_text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: dict[str, int] = field(default_factory=dict)
    guard_denials: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    session_dir: str = ""


def _jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        data = {"_type": type(obj).__name__}
        for f in dataclasses.fields(obj):
            data[f.name] = _jsonable(getattr(obj, f.name))
        return data
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def build_agent_env(settings: RuntimeSettings, token: str, model: str, config_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {k: "" for k in os.environ if k not in AGENT_ENV_ALLOWLIST}
    env.update(
        {
            "ANTHROPIC_BASE_URL": settings.proxy_url,
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_API_KEY": token,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_SMALL_FAST_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "HOME": str(config_dir / "home"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_BUG_COMMAND": "1",
            "DO_NOT_TRACK": "1",
            "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
            "PYTHONIOENCODING": "utf-8",
            "BASH_DEFAULT_TIMEOUT_MS": "120000",
        }
    )
    return env


def render_claude_md(project: ProjectConfig, workflow: str) -> str:
    lines = [
        f"# 被测项目：{project.name}（{project.id}）",
        "",
        project.description or "",
        "",
        "## 代码库（只读）",
    ]
    for repo in project.repos:
        lines.append(f"- `{repo.name}`：`{repo.path}`，需求/设计文档目录 `{repo.path / repo.docs_dir}`")
    lines += ["", "## 被测环境", *[f"- {k}: {v}" for k, v in project.environment.base_urls.items()]]
    lines += [f"- 测试数据统一前缀：`{project.environment.data_prefix}`", "", "## 测试账号（只能用别名，凭证由平台托管）"]
    for acc in project.accounts:
        attrs = ", ".join(f"{k}={v}" for k, v in acc.attributes.items())
        lines.append(f"- `{acc.alias}`（{acc.role}）{acc.description} {('[' + attrs + ']') if attrs else ''}")
    if project.databases:
        lines += ["", "## 只读数据库（通过 mcp__aqa__query_readonly_db 访问）"]
        lines += [f"- `{n}`：{c.description}" for n, c in project.databases.items()]
    for rel in project.knowledge_files:
        path = project.resolve(rel)
        if path.exists():
            lines += ["", f"## 项目知识库：{path.name}", path.read_text(encoding="utf-8")[:20000]]
    lines += [
        "",
        "## 通用规则",
        "- 被测代码库只读；只在当前工作目录写文件。",
        "- 不要尝试获取账号密码、token、数据库连接串；需要登录或查库时使用平台工具和运行时夹具。",
        "- 全程使用中文输出。",
    ]
    return "\n".join(lines)


def _prepare_workdir(store: Store, task: AgentTask) -> tuple[Path, Path]:
    session_dir = store.session_dir(task.task_id)
    work = session_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    skills_src = aqa_home() / "skills"
    skills_dst = work / ".claude" / "skills"
    for name in task.skills:
        src = skills_src / name
        if src.exists():
            shutil.copytree(src, skills_dst / name, dirs_exist_ok=True)
    (work / "CLAUDE.md").write_text(render_claude_md(task.project, task.workflow), encoding="utf-8")
    cfg_dir = session_dir / ".claude-config"
    (cfg_dir / "home").mkdir(parents=True, exist_ok=True)
    return session_dir, work


async def run_agent(task: AgentTask, settings: RuntimeSettings | None = None) -> AgentResult:
    settings = settings or RuntimeSettings()
    models = load_models()
    model = models.model_for(task.workflow, task.model)
    store = Store(task.project.id)
    session_dir, work = _prepare_workdir(store, task)

    if not settings.task_token_secret:
        raise RuntimeError("未设置 AQA_TASK_TOKEN_SECRET（与 Provider Proxy 共用）")
    token = sign_task_token(
        settings.task_token_secret, task_id=task.task_id, project=task.project.id, workflow=task.workflow, model=model
    )

    read_roots = [r.path for r in task.project.repos] + task.extra_read_roots
    write_roots = [work] + task.extra_write_roots
    policy = GuardPolicy(read_roots=read_roots, write_roots=write_roots, cwd=work)

    server = create_sdk_mcp_server(name="aqa", version="0.1.0", tools=task.mcp_tools)
    mcp_names = [f"mcp__aqa__{t.name}" for t in task.mcp_tools]

    stderr_path = session_dir / "cli-stderr.log"
    stderr_fh = stderr_path.open("a", encoding="utf-8")

    options = ClaudeAgentOptions(
        system_prompt={"type": "preset", "preset": "claude_code", "append": task.system_append},
        tools=task.builtin_tools,
        allowed_tools=[*task.builtin_tools, *mcp_names],
        disallowed_tools=DISABLED_TOOLS,
        mcp_servers={"aqa": server},
        permission_mode="bypassPermissions",
        max_turns=task.max_turns,
        model=model,
        cwd=str(work),
        add_dirs=[str(p) for p in read_roots + task.extra_write_roots],
        env=build_agent_env(settings, token, model, session_dir / ".claude-config"),
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[policy.make_hook()])]},
        setting_sources=["project"],
        skills=task.skills,
        cli_path=settings.claude_cli_path,
        stderr=lambda line: (stderr_fh.write(line + "\n"), stderr_fh.flush()),
    )

    result = AgentResult(task_id=task.task_id, status="error", model=model, session_dir=str(session_dir))
    transcript = (session_dir / "transcript.jsonl").open("a", encoding="utf-8")
    started = time.monotonic()
    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(task.prompt)
            async for message in client.receive_response():
                transcript.write(json.dumps(_jsonable(message), ensure_ascii=False) + "\n")
                transcript.flush()
                if isinstance(message, AssistantMessage):
                    for block in message.content:
                        if isinstance(block, ToolUseBlock):
                            result.tool_calls[block.name] = result.tool_calls.get(block.name, 0) + 1
                        elif isinstance(block, TextBlock):
                            result.result_text = block.text
                elif isinstance(message, ResultMessage):
                    result.num_turns = message.num_turns
                    result.duration_ms = message.duration_ms
                    result.usage = message.usage or {}
                    if message.result:
                        result.result_text = message.result
                    terminal = getattr(message, "terminal_reason", None)
                    if message.is_error:
                        result.status = "max_turns" if (terminal == "max_turns" or message.subtype == "error_max_turns") else "error"
                        result.errors.extend(message.errors or [])
                        if message.api_error_status:
                            result.errors.append(f"api_error_status={message.api_error_status}")
                    else:
                        result.status = "completed"
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        transcript.close()
        stderr_fh.close()
    if not result.duration_ms:
        result.duration_ms = int((time.monotonic() - started) * 1000)
    result.guard_denials = policy.events

    summary = {
        **dataclasses.asdict(result),
        "workflow": task.workflow,
        "project": task.project.id,
        "label": task.label,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    (session_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return result

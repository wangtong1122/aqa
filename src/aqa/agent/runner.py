"""Claude Agent SDK 运行器：为一次 Agent 任务准备隔离的工作目录、环境变量、守卫和工具，并记录完整会话。

隔离要点（沿用 data-agent coding-runtime 的做法）：
- 模型请求一律经 Provider Proxy：ANTHROPIC_BASE_URL + 任务 token；所有模型档位封死为当前别名；
- CLI 子进程环境变量白名单：SDK 会继承父进程环境，因此把白名单外的变量全部覆盖为空串；
- CLAUDE_CONFIG_DIR 指向会话目录，不读用户本机的 Claude 配置；setting_sources 只加载工作目录；
- PreToolUse 守卫限制读写范围与命令；关闭遥测、自动升级与非必要外联。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
)

from aqa.config import ModelsConfig, ProjectConfig, RuntimeSettings, aqa_home, load_models, normalize_workflow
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
    on_event: Callable[[str, str, dict[str, Any]], None] | None = None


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
    upstream_model: str = ""
    provider: str = ""
    protocol: str = ""
    duration_api_ms: int = 0
    total_cost_usd: float | None = None
    model_usage: dict[str, Any] = field(default_factory=dict)
    stop_reason: str = ""


def resolve_model_metadata(models_cfg: ModelsConfig, workflow: str, override: str | None = None) -> dict[str, str]:
    """解析模型别名及其上游供应商、真实模型名、协议与路由来源。"""
    wf = normalize_workflow(workflow)
    alias = models_cfg.model_for(wf, override)
    model_def = models_cfg.models.get(alias) or {}
    provider = str(model_def.get("provider") or "")
    upstream_model = str(model_def.get("upstream_model") or model_def.get("model") or alias)
    provider_def = models_cfg.providers.get(provider) or {}
    protocol = str(model_def.get("protocol") or provider_def.get("protocol") or provider_def.get("type") or "anthropic")
    if override:
        route_source = "手动指定"
    elif wf in (models_cfg.routes or {}):
        route_source = f"工作流路由 ({wf})"
    else:
        route_source = "默认路由 (default)"
    return {
        "alias": alias,
        "provider": provider,
        "upstream_model": upstream_model,
        "protocol": protocol,
        "route_source": route_source,
    }


def _extract_usage_counts(usage: Any) -> dict[str, int]:
    if not usage:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total_tokens": 0,
        }

    def _get(key: str) -> int:
        val = usage.get(key, 0) if isinstance(usage, dict) else getattr(usage, key, 0)
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0

    in_tok = _get("input_tokens")
    out_tok = _get("output_tokens")
    cache_read = _get("cache_read_input_tokens")
    cache_create = _get("cache_creation_input_tokens")
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_create,
        "total_tokens": in_tok + out_tok + cache_read + cache_create,
    }


def _compact_value(val: Any, max_str: int = 1000, max_items: int = 20, depth: int = 0) -> Any:
    """递归裁剪事件中的大字段，避免超长源码或快照导致 SQLite JSON 膨胀。"""
    if depth >= 5:
        return str(val)[:max_str]
    if isinstance(val, str):
        if len(val) <= max_str:
            return val
        return f"{val[:max_str]}...(共 {len(val)} 字符)"
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, dict):
        items = list(val.items())
        out: dict[str, Any] = {}
        for k, v in items[:max_items]:
            out[str(k)] = _compact_value(v, max_str=max_str, max_items=max_items, depth=depth + 1)
        if len(items) > max_items:
            out["_truncated_keys"] = len(items) - max_items
        return out
    if isinstance(val, (list, tuple)):
        out_list = [_compact_value(v, max_str=max_str, max_items=max_items, depth=depth + 1) for v in val[:max_items]]
        if len(val) > max_items:
            out_list.append(f"...(剩余 {len(val) - max_items} 项)")
        return out_list
    return _compact_value(str(val), max_str=max_str, max_items=max_items, depth=depth + 1)


def _summarize_tool_call(tool_name: str, tool_input: Any) -> str:
    """将内置工具及 mcp__aqa__* 工具调用格式化为清晰的中文一行摘要。"""
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Read":
        path = str(inp.get("file_path") or inp.get("path") or "")
        return f"读取文件 {path}" if path else "读取文件"
    if tool_name == "Grep":
        pat = str(inp.get("pattern") or "")
        path = str(inp.get("path") or "")
        return f"检索代码「{pat}」" + (f" ({path})" if path else "")
    if tool_name == "Glob":
        pat = str(inp.get("pattern") or "")
        return f"查找文件 {pat}" if pat else "查找文件"
    if tool_name == "Skill":
        sk = str(inp.get("skill") or inp.get("name") or "")
        return f"加载技能规范 {sk}".strip()
    if tool_name == "Bash":
        cmd = str(inp.get("command") or "").strip()
        short_cmd = cmd if len(cmd) <= 80 else cmd[:80] + "…"
        return f"执行命令 {short_cmd}" if short_cmd else "执行命令"
    if tool_name == "mcp__aqa__save_business_rules":
        count = len(inp.get("rules") or [])
        return f"批量保存业务规则（{count} 条）"
    if tool_name == "mcp__aqa__create_business_rule":
        return f"保存业务规则：{inp.get('title') or ''}".strip()
    if tool_name == "mcp__aqa__save_test_cases":
        count = len(inp.get("test_cases") or [])
        return f"批量保存测试用例（{count} 条）"
    if tool_name == "mcp__aqa__submit_review":
        count = len(inp.get("items") or [])
        return f"提交用例评审结论（{count} 条）"
    if tool_name == "mcp__aqa__save_verified_script":
        return "提交自动化脚本进行 AST 断言守卫校验"
    if tool_name == "mcp__aqa__submit_diagnosis":
        return f"提交失败根因诊断结论（{inp.get('category') or '待归因'}）"
    if tool_name == "mcp__aqa__query_readonly_db":
        db_name = str(inp.get("database") or inp.get("db") or "")
        return f"查询只读数据库 {db_name}".strip()
    if tool_name == "mcp__aqa__list_accounts":
        return "读取托管测试账号别名清单"
    if tool_name == "mcp__aqa__browser_snapshot":
        return "采集当前页面 DOM 与控件快照"
    if tool_name == "mcp__aqa__browser_goto":
        return f"浏览器跳转至 {inp.get('path') or ''}"
    if tool_name == "mcp__aqa__browser_click":
        return f"点击页面元素 {inp.get('target') or ''}"
    if tool_name == "mcp__aqa__browser_fill":
        return f"在控件 {inp.get('target') or ''} 输入内容"
    if tool_name == "mcp__aqa__browser_press":
        return f"发送键盘按键 {inp.get('key') or ''}"
    if tool_name == "mcp__aqa__browser_scroll":
        return f"滚动页面（{inp.get('direction') or 'down'}）"
    if tool_name == "mcp__aqa__browser_back":
        return "浏览器后退上一页"
    if tool_name == "mcp__aqa__browser_switch_actor":
        return f"切换测试账号/端：{inp.get('alias') or ''} {inp.get('surface_code') or ''}".strip()
    if tool_name == "mcp__aqa__report_finding":
        return f"报告探索发现缺陷：{inp.get('title') or ''}".strip()
    if tool_name == "mcp__aqa__propose_test_case":
        return f"沉淀探索测试用例草稿：{inp.get('title') or ''}".strip()
    short = tool_name.removeprefix("mcp__aqa__")
    return f"调用工具 {short}"


def _extract_tool_result_preview(content: Any, limit: int = 1400) -> str:
    """从 ToolResultBlock.content 提取可读文本摘要并截断。"""
    if content is None:
        return ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(json.dumps(item, ensure_ascii=False, default=str))
            else:
                parts.append(str(item))
        text = "\n".join(parts)
    else:
        text = str(content)
    text = text.strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...(共 {len(text)} 字符)"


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
    meta = resolve_model_metadata(models, task.workflow, task.model)
    model = meta["alias"]
    store = Store(task.project.id)
    session_dir, work = _prepare_workdir(store, task)

    if not settings.task_token_secret:
        raise RuntimeError("未设置 AQA_TASK_TOKEN_SECRET（与 Provider Proxy 共用）")
    token = sign_task_token(
        settings.task_token_secret, task_id=task.task_id, project=task.project.id, workflow=task.workflow, model=model
    )

    def _emit(kind: str, msg: str, data: dict[str, Any] | None = None) -> None:
        if task.on_event is not None:
            with contextlib.suppress(Exception):
                task.on_event(kind, msg, data or {})

    read_roots = [r.path for r in task.project.repos] + task.extra_read_roots
    write_roots = [work] + task.extra_write_roots
    policy = GuardPolicy(
        read_roots=read_roots,
        write_roots=write_roots,
        cwd=work,
        on_deny=lambda tname, reason, tinput: _emit(
            "guard_denied",
            f"安全护栏拦截 {tname}：{reason}",
            {
                "agent_label": task.label,
                "tool": tname,
                "reason": reason,
                "input": _compact_value(tinput, max_str=300),
            },
        ),
    )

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

    result = AgentResult(
        task_id=task.task_id,
        status="error",
        model=model,
        session_dir=str(session_dir),
        upstream_model=meta["upstream_model"],
        provider=meta["provider"],
        protocol=meta["protocol"],
    )
    transcript = (session_dir / "transcript.jsonl").open("a", encoding="utf-8")
    started = time.monotonic()
    _emit(
        "agent_init",
        f"智能体已就绪（模型 {model} -> {meta['provider'] or 'default'}/{meta['upstream_model']}，上限 {task.max_turns} 轮）",
        {
            "agent_label": task.label,
            "workflow": task.workflow,
            "model_alias": model,
            "upstream_model": meta["upstream_model"],
            "provider": meta["provider"],
            "protocol": meta["protocol"],
            "route_source": meta["route_source"],
            "max_turns": task.max_turns,
            "skills": list(task.skills),
            "builtin_tools": list(task.builtin_tools),
            "mcp_tools": mcp_names,
            "read_roots": [str(p) for p in read_roots],
            "prompt_chars": len(task.prompt),
            "prompt_preview": task.prompt[:2400],
            "system_append": task.system_append[:1000],
        },
    )

    turn_no = 0
    pending_tools: dict[str, dict[str, Any]] = {}
    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(task.prompt)
            async for message in client.receive_response():
                transcript.write(json.dumps(_jsonable(message), ensure_ascii=False) + "\n")
                transcript.flush()
                if isinstance(message, AssistantMessage):
                    turn_no += 1
                    msg_usage = _extract_usage_counts(getattr(message, "usage", None))
                    msg_model = str(getattr(message, "model", "") or meta["upstream_model"] or model)
                    stop_reason = str(getattr(message, "stop_reason", "") or "")
                    for block in message.content:
                        if isinstance(block, ThinkingBlock):
                            thinking_text = str(getattr(block, "thinking", "") or "")
                            if thinking_text.strip():
                                first_line = thinking_text.strip().splitlines()[0][:120]
                                _emit(
                                    "llm_thinking",
                                    first_line,
                                    {
                                        "turn": turn_no,
                                        "max_turns": task.max_turns,
                                        "agent_label": task.label,
                                        "model": msg_model,
                                        "thinking": thinking_text[:3000],
                                        "chars": len(thinking_text),
                                        "usage": msg_usage,
                                    },
                                )
                        elif isinstance(block, ToolUseBlock):
                            result.tool_calls[block.name] = result.tool_calls.get(block.name, 0) + 1
                            pending_tools[block.id] = {
                                "tool": block.name,
                                "started": time.monotonic(),
                                "turn": turn_no,
                            }
                            _emit(
                                "tool_call",
                                _summarize_tool_call(block.name, block.input),
                                {
                                    "turn": turn_no,
                                    "max_turns": task.max_turns,
                                    "agent_label": task.label,
                                    "tool_use_id": block.id,
                                    "tool": block.name,
                                    "input": _compact_value(block.input, max_str=1200),
                                    "usage": msg_usage,
                                },
                            )
                        elif isinstance(block, TextBlock):
                            text_val = str(block.text or "")
                            result.result_text = text_val
                            if text_val.strip():
                                first_line = text_val.strip().splitlines()[0][:140]
                                _emit(
                                    "llm_text",
                                    first_line,
                                    {
                                        "turn": turn_no,
                                        "max_turns": task.max_turns,
                                        "agent_label": task.label,
                                        "model": msg_model,
                                        "text": text_val[:3000],
                                        "stop_reason": stop_reason,
                                        "usage": msg_usage,
                                    },
                                )
                elif isinstance(message, UserMessage):
                    content = getattr(message, "content", None)
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, ToolResultBlock):
                                info = pending_tools.pop(block.tool_use_id, None)
                                dur_ms = (
                                    int((time.monotonic() - info["started"]) * 1000)
                                    if info is not None
                                    else None
                                )
                                tname = str(info["tool"]) if info is not None else "tool"
                                preview = _extract_tool_result_preview(block.content)
                                status_word = "返回异常" if block.is_error else "完成"
                                dur_hint = f"（{dur_ms}ms）" if dur_ms is not None else ""
                                _emit(
                                    "tool_result",
                                    f"{tname} 执行{status_word}{dur_hint}",
                                    {
                                        "turn": info["turn"] if info is not None else turn_no,
                                        "agent_label": task.label,
                                        "tool_use_id": block.tool_use_id,
                                        "tool": tname,
                                        "is_error": bool(block.is_error),
                                        "duration_ms": dur_ms,
                                        "output_preview": preview,
                                    },
                                )
                elif isinstance(message, SystemMessage):
                    # SystemMessage 仅在调试阶段按需持久化到 transcript，不刷屏 SSE
                    pass
                elif isinstance(message, ResultMessage):
                    result.num_turns = message.num_turns
                    result.duration_ms = message.duration_ms
                    result.usage = message.usage or {}
                    result.duration_api_ms = int(getattr(message, "duration_api_ms", 0) or 0)
                    result.total_cost_usd = getattr(message, "total_cost_usd", None)
                    result.model_usage = getattr(message, "model_usage", None) or {}
                    result.stop_reason = str(getattr(message, "stop_reason", "") or "")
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

    usage_counts = _extract_usage_counts(result.usage)
    _emit(
        "agent_summary",
        f"智能体完成推理：{result.num_turns} 轮 · 耗时 {round(result.duration_ms / 1000, 1)}s · Token {usage_counts['total_tokens']}",
        {
            "agent_label": task.label,
            "status": result.status,
            "model_alias": model,
            "upstream_model": result.upstream_model,
            "provider": result.provider,
            "protocol": result.protocol,
            "num_turns": result.num_turns,
            "max_turns": task.max_turns,
            "duration_ms": result.duration_ms,
            "duration_api_ms": result.duration_api_ms,
            "usage": usage_counts,
            "raw_usage": result.usage,
            "total_cost_usd": result.total_cost_usd,
            "tool_calls": result.tool_calls,
            "guard_denials_count": len(result.guard_denials),
            "result_text": (result.result_text or "")[:3000],
            "errors": result.errors,
        },
    )

    summary = {
        **dataclasses.asdict(result),
        "workflow": task.workflow,
        "project": task.project.id,
        "label": task.label,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    (session_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return result

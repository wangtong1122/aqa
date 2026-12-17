"""AQA v2 平台命令行入口。

提供平台运维与部署所需的核心命令：
- 环境与密钥：`aqa init` / `aqa doctor` / `aqa secret gen-key|encrypt`
- 数据库迁移：`aqa db upgrade|current|downgrade`（基于 Alembic）
- 沙箱镜像：`aqa sandbox build`
- 服务运行：`aqa serve` / `aqa seed` / `aqa worker-exec`
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
from pathlib import Path

import httpx
import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table
from sqlalchemy import text

from aqa.config import RuntimeSettings, aqa_home, config_dir, load_models
from aqa.db.session import _alembic_config, database_url, get_engine, init_db, session_scope
from aqa.sandbox_driver.docker_driver import DEFAULT_IMAGE, build_sandbox_image
from aqa.secrets import encrypt_value, generate_master_key

console = Console()
app = typer.Typer(help="AQA v2 — AI 原生智能测试平台", no_args_is_help=True)
secret_app = typer.Typer(help="密钥生成与凭证加密", no_args_is_help=True)
db_app = typer.Typer(help="MySQL 数据库 Alembic 迁移管理", no_args_is_help=True)
sandbox_app = typer.Typer(help="加固 Docker 沙箱镜像管理", no_args_is_help=True)
benchmark_app = typer.Typer(help="最小变异测试与历史缺陷盲测基线（AQA-26）", no_args_is_help=True)

app.add_typer(secret_app, name="secret")
app.add_typer(db_app, name="db")
app.add_typer(sandbox_app, name="sandbox")
app.add_typer(benchmark_app, name="benchmark")


@app.callback()
def _main_callback() -> None:
    """加载根目录 `.env`（使用 `python-dotenv`，不覆盖已显式设置的环境变量）。"""
    load_dotenv(aqa_home() / ".env", override=False)


# ---------------------------------------------------------------- 初始化与自检


@app.command("init")
def cmd_init(
    generate_keys: bool = typer.Option(True, help="如果 .env 不存在，自动生成随机主密钥和任务 token 密钥"),
) -> None:
    """从示例文件初始化 `config/models.yaml` 与 `.env`。"""
    home = aqa_home()
    models_example = config_dir() / "models.example.yaml"
    models_target = config_dir() / "models.yaml"
    if not models_target.exists() and models_example.exists():
        shutil.copyfile(models_example, models_target)
        console.print(f"[green]已创建[/green] {models_target}")
    else:
        console.print(f"[dim]已存在，跳过[/dim] {models_target}")

    env_example = home / ".env.example"
    env_target = home / ".env"
    if not env_target.exists() and env_example.exists():
        content = env_example.read_text(encoding="utf-8")
        if generate_keys:
            content = content.replace("REPLACE_WITH_32_BYTE_BASE64_KEY", generate_master_key())
            content = content.replace("REPLACE_WITH_32_PLUS_CHAR_SECRET", secrets.token_urlsafe(32))
        env_target.write_text(content, encoding="utf-8")
        console.print(f"[green]已创建[/green] {env_target}（请按需补齐 MySQL 与模型环境变量）")
    else:
        console.print(f"[dim]已存在，跳过[/dim] {env_target}")


@app.command("doctor")
def cmd_doctor() -> None:
    """检查平台运行环境：核心密钥、MySQL 连通性、模型配置、Provider Proxy、SDK 与 Playwright。"""
    table = Table(title="AQA v2 平台环境自检")
    table.add_column("检查项", style="bold")
    table.add_column("状态")
    table.add_column("说明")

    def add(name: str, ok: bool, detail: str) -> None:
        table.add_row(name, "[green]OK[/green]" if ok else "[red]FAIL[/red]", detail)

    settings = RuntimeSettings()
    add(
        "AQA_TASK_TOKEN_SECRET",
        len(settings.task_token_secret) >= 32,
        "已设置（>=32 字符）" if len(settings.task_token_secret) >= 32 else "未设置或不足 32 字符",
    )
    add(
        "AQA_SECRET_KEY",
        bool(os.environ.get("AQA_SECRET_KEY")),
        "已设置" if os.environ.get("AQA_SECRET_KEY") else "未设置（加密测试账号与模型密钥时需要）",
    )

    # 平台主数据库（MySQL 8.0）
    try:
        eng = get_engine()
        masked = str(eng.url)
        with eng.connect() as conn:
            ver = conn.execute(text("SELECT VERSION()" if eng.dialect.name == "mysql" else "SELECT 1")).scalar()
        add("平台数据库 (MySQL)", True, f"{masked} (version={ver})")
    except Exception as exc:  # noqa: BLE001
        add("平台数据库 (MySQL)", False, str(exc)[:180])

    # 模型配置
    try:
        models = load_models()
        add("模型配置", True, f"可用别名: {', '.join(sorted(models.models))}")
    except Exception as exc:  # noqa: BLE001
        add("模型配置", False, str(exc))

    # Provider Proxy
    try:
        r = httpx.get(f"{settings.proxy_url.rstrip('/')}/health", timeout=3.0)
        add("Provider Proxy", r.status_code == 200, f"{settings.proxy_url}/health -> HTTP {r.status_code}")
    except Exception as exc:  # noqa: BLE001
        add("Provider Proxy", False, f"{settings.proxy_url} 不可达: {exc}")

    # Claude Agent SDK & Playwright
    try:
        import claude_agent_sdk

        add("claude-agent-sdk", True, f"v{getattr(claude_agent_sdk, '__version__', '?')}")
    except Exception as exc:  # noqa: BLE001
        add("claude-agent-sdk", False, str(exc))

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        exists = Path(exe).exists()
        add("Playwright Chromium", exists, exe if exists else "未安装，请运行: uv run playwright install chromium")
    except Exception as exc:  # noqa: BLE001
        add("Playwright Chromium", False, str(exc))

    console.print(table)


# ---------------------------------------------------------------- 密钥管理


@secret_app.command("gen-key")
def cmd_secret_gen_key() -> None:
    """生成 AES-GCM 主密钥（`AQA_SECRET_KEY`）与任务 token 密钥（`AQA_TASK_TOKEN_SECRET`）。"""
    console.print(f"AQA_SECRET_KEY={generate_master_key()}")
    console.print(f"AQA_TASK_TOKEN_SECRET={secrets.token_urlsafe(32)}")


@secret_app.command("encrypt")
def cmd_secret_encrypt(plain: str = typer.Argument(..., help="明文字符串")) -> None:
    """将明文加密为 `enc:v1:...` 格式。"""
    console.print(encrypt_value(plain))


# ---------------------------------------------------------------- 数据库迁移（Alembic）


@db_app.command("upgrade")
def cmd_db_upgrade(
    revision: str = typer.Argument("head", help="目标迁移版本（默认 head）"),
    sql: bool = typer.Option(False, "--sql", help="仅以离线模式打印 DDL SQL，不实际连接数据库"),
) -> None:
    """将 MySQL 平台数据库迁移升级至指定版本。"""
    from alembic import command

    if sql:
        cfg = _alembic_config(database_url())
        cfg.attributes["configure_logger"] = True
        command.upgrade(cfg, revision, sql=True)
        return
    if revision == "head":
        init_db()
    else:
        cfg = _alembic_config(database_url())
        command.upgrade(cfg, revision)
    console.print(f"[green]数据库迁移完成[/green] -> {revision}")


@db_app.command("current")
def cmd_db_current() -> None:
    """查看当前数据库已应用的 Alembic 迁移版本。"""
    from alembic import command

    cfg = _alembic_config(database_url())
    cfg.attributes["configure_logger"] = True
    command.current(cfg, verbose=True)


@db_app.command("downgrade")
def cmd_db_downgrade(revision: str = typer.Argument("-1", help="回滚目标版本（默认 -1）")) -> None:
    """回滚指定版本的数据库迁移（慎用）。"""
    from alembic import command

    cfg = _alembic_config(database_url())
    command.downgrade(cfg, revision)
    console.print(f"[yellow]已回滚数据库迁移[/yellow] -> {revision}")


# ---------------------------------------------------------------- 加固沙箱与服务入口


@sandbox_app.command("build")
def cmd_sandbox_build(
    image: str = typer.Option(DEFAULT_IMAGE, "--image", "-i"),
    no_cache: bool = typer.Option(False, "--no-cache"),
) -> None:
    """构建加固沙箱 Docker 镜像。"""
    raise typer.Exit(build_sandbox_image(image=image, no_cache=no_cache))


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(4810, "--port", "-p"),
    reload: bool = typer.Option(False, "--reload"),
) -> None:
    """启动 AQA v2 平台后端服务（FastAPI，默认端口 4810）。"""
    import uvicorn

    uvicorn.run("aqa.api.app:app", host=host, port=port, reload=reload)


@app.command("seed")
def cmd_seed() -> None:
    """执行数据库迁移并幂等写入默认平台账号（`admin` / `qa_wang`）与系统默认模板。"""
    from aqa.db.seed import ensure_defaults

    init_db()
    with session_scope() as db:
        created = ensure_defaults(db)
    console.print(f"[green]数据库初始化完成[/green] 本次新增账号: {', '.join(created) or '均已存在（admin / qa_wang）'}")


@app.command("worker-exec")
def cmd_worker_exec(
    task_id: str = typer.Option(..., "--task-id", help="数据库中的 `agent_tasks.id`"),
) -> None:
    """沙箱容器内部入口：根据 `task_id` 从数据库读取任务并执行，流式输出事件。"""
    from aqa.sandbox_driver.dispatcher import execute_task_in_process

    init_db()
    asyncio.run(execute_task_in_process(task_id))


@benchmark_app.command("run")
def cmd_benchmark_run(
    flow: str = typer.Option("all", "--flow", help="流程过滤：all|work_order|billing_checkout|subnumber_binding"),
    repro_runs: int = typer.Option(2, "--repro-runs", min=1, max=5, help="每个变体独立复测次数"),
    out: Path | None = typer.Option(None, "--out", help="可选：输出 JSON 报告路径"),
) -> None:
    """运行纯本地变异测试盲测基线（3 条流程 × 5 变体 = 15 变体）。"""
    from aqa.benchmark import run_reference_probes

    try:
        report = run_reference_probes(flow_filter=flow, repro_runs=repro_runs)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc

    table = Table(title=f"AQA 变异测试盲测基线（flow={flow}）")
    table.add_column("流程", style="bold")
    table.add_column("变体")
    table.add_column("类型")
    table.add_column("断言")
    table.add_column("状态")
    table.add_column("TTFD(ms)", justify="right")
    for row in report["per_variant"]:
        st = row["status"]
        color = "green" if st in ("killed", "pass") else ("red" if st in ("survived", "false_positive") else "yellow")
        table.add_row(
            row["flow"],
            row["variant"],
            row["kind"],
            str(row.get("expected_assertion_id") or "-"),
            f"[{color}]{st}[/{color}]",
            str(row["ttfd_ms"]) if row.get("ttfd_ms") is not None else "-",
        )
    console.print(table)
    console.print(
        f"杀伤率: [bold]{report['killed_mutants']}/{report['total_mutants']}[/bold] ({report['mutant_detection_rate']}%) | "
        f"正常版误报: [bold]{report['clean_false_positives']}/{report['clean_total']}[/bold] | "
        f"精确率: {report['precision']}% | 无效命中: {report['invalid_hits']}"
    )
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        console.print(f"[green]报告已写入[/green] {out}")


if __name__ == "__main__":
    app()

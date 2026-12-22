"""AQA 平台精简命令行入口。

运行时入口和运维辅助命令：
- 代理运维：`aqa db import-usage` 导入历史用量，`aqa secret sign-token` 签发调试令牌
- 沙箱入口：`aqa worker-exec --task-id <id>`（Docker/K8s 一次性容器入口）
- 服务启动：`aqa serve`（本地开发入口，容器部署直接使用 `uvicorn aqa.api.app:app`）
- 离线 DDL：`aqa db sql [revision]`（离线打印 MySQL 8.0 迁移 SQL，不连接数据库）
- 密钥加密：`aqa secret encrypt <plain>`（生成 `enc:v1:...` AES-GCM 密文）
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

import typer
from dotenv import load_dotenv

from aqa.config import aqa_home
from aqa.db.session import _alembic_config, get_engine
from aqa.secrets import encrypt_value, sign_task_token, verify_task_token

app = typer.Typer(help="AQA — AI 原生智能测试平台", no_args_is_help=True)
secret_app = typer.Typer(help="离线凭证加密", no_args_is_help=True)
db_app = typer.Typer(help="数据库迁移 SQL 导出与旧版模型用量导入", no_args_is_help=True)

app.add_typer(secret_app, name="secret")
app.add_typer(db_app, name="db")


@app.callback()
def _main_callback() -> None:
    """加载根目录 `.env`（使用 `python-dotenv`，不覆盖已显式设置的环境变量）。"""
    load_dotenv(aqa_home() / ".env", override=False)


@secret_app.command("encrypt")
def cmd_secret_encrypt(plain: str = typer.Argument(..., help="明文字符串")) -> None:
    """将明文加密为 `enc:v1:...` 格式（需先设置 `AQA_SECRET_KEY`）。"""
    typer.echo(encrypt_value(plain))


@secret_app.command("sign-token")
def cmd_sign_token(
    tid: str = typer.Option(...),
    prj: str = "",
    wf: str = "",
    mdl: str = "",
    ttl: int = typer.Option(3600, min=1),
    secret_env: str = "AQA_TASK_TOKEN_SECRET",
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """为本地模型调试签发短期任务令牌。"""
    secret = os.getenv(secret_env, "")
    if len(secret) < 32 or not tid.strip():
        raise typer.BadParameter("请提供任务 ID 和长度至少 32 个字符的密钥")
    token = sign_task_token(secret, task_id=tid, project=prj, workflow=wf, model=mdl, ttl_s=ttl)
    typer.echo(
        json.dumps({"token": token, "payload": verify_task_token(secret, token)}) if as_json else token
    )


@db_app.command("sql")
def cmd_db_sql(
    revision: str = typer.Argument("head", help="目标迁移版本或区间（如 head、0003:0004）"),
) -> None:
    """以离线模式打印 MySQL 8.0 迁移 DDL SQL（不连接数据库，供运维审核执行）。"""
    from alembic import command

    # 离线导出只需要方言，不读取部署凭据。
    cfg = _alembic_config("mysql+pymysql://localhost/aqa_platform?charset=utf8mb4")
    cfg.attributes["configure_logger"] = True
    command.upgrade(cfg, revision, sql=True)


@db_app.command("import-usage")
def cmd_import_usage(files: list[Path] = typer.Argument(..., exists=True, dir_okay=False)) -> None:
    """导入旧版代理日志，首个文件为用量 JSONL，后续为可选追踪 JSONL。"""
    from aqa.provider_proxy.records import import_usage

    try:
        for summary in import_usage(files):
            typer.echo(summary)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(4810, "--port", "-p"),
    reload: bool = typer.Option(False, "--reload"),
) -> None:
    """启动 AQA 平台后端服务（FastAPI，默认端口 4810）。"""
    import uvicorn

    uvicorn.run("aqa.api.app:app", host=host, port=port, reload=reload)


@app.command("worker-exec")
def cmd_worker_exec(
    task_id: str = typer.Option(..., "--task-id", help="数据库中的 `agent_tasks.id`"),
) -> None:
    """沙箱容器内部入口：根据 `task_id` 从数据库读取任务并执行，流式输出事件。"""
    logging.basicConfig()
    log = logging.getLogger("aqa.sandbox_driver")
    log.setLevel(logging.INFO)
    log.info("沙箱进程启动 task_id=%s", task_id)
    from aqa.sandbox_driver.dispatcher import execute_task_in_process

    try:
        get_engine()
        asyncio.run(execute_task_in_process(task_id))
    except Exception as exc:
        log.error("沙箱进程异常 task_id=%s error=%s", task_id, type(exc).__name__)
        raise


if __name__ == "__main__":
    app()

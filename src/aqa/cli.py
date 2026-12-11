"""AQA v2 命令行入口（PoC）。

覆盖完整闭环：
- 环境与密钥：aqa init / doctor / secret
- 测试用例设计：aqa design
- 人工关卡 ①：aqa tp list|show|approve|reject
- 自动化脚本生成：aqa script
- 测试执行与失败分诊：aqa run
- 人工关卡 ②：aqa defect list|show|confirm|reject|repro
- 模型评测：aqa eval run-design|export-review|import-review|scorecard
- 加固沙箱：aqa sandbox build|run
"""

from __future__ import annotations

import asyncio
import os
import secrets
import shutil
from pathlib import Path

import httpx
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from aqa.config import RuntimeSettings, aqa_home, config_dir, load_models, load_project, save_project
from aqa.eval import build_scorecard, export_blind_review, import_blind_review, load_eval_suite
from aqa.models import DefectStatus, TestPointStatus
from aqa.runtime.db import ReadonlyDB
from aqa.sandbox import DEFAULT_IMAGE, build_sandbox_image, run_in_sandbox
from aqa.secrets import encrypt_value, generate_master_key, is_encrypted
from aqa.store import Store
from aqa.workflows import reproduce_defect, run_design, run_regression, run_scripting

console = Console()
app = typer.Typer(help="AQA v2 — AI 原生测试平台（PoC）", no_args_is_help=True)
secret_app = typer.Typer(help="密钥生成与凭证加密", no_args_is_help=True)
tp_app = typer.Typer(help="测试点管理与人工关卡 ①（审核/锁定）", no_args_is_help=True)
defect_app = typer.Typer(help="缺陷候选管理与人工关卡 ②（确认/驳回）", no_args_is_help=True)
eval_app = typer.Typer(help="PoC 多模型评测与 QA 盲评", no_args_is_help=True)
sandbox_app = typer.Typer(help="加固 Docker 沙箱管理", no_args_is_help=True)

app.add_typer(secret_app, name="secret")
app.add_typer(tp_app, name="tp")
app.add_typer(defect_app, name="defect")
app.add_typer(eval_app, name="eval")
app.add_typer(sandbox_app, name="sandbox")


def _load_dotenv() -> None:
    env_file = aqa_home() / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


@app.callback()
def _main_callback() -> None:
    _load_dotenv()


# ---------------------------------------------------------------- 初始化与自检


@app.command("init")
def cmd_init(
    generate_keys: bool = typer.Option(True, help="如果 .env 不存在，自动生成随机主密钥和任务 token 密钥"),
) -> None:
    """从示例文件初始化 config/models.yaml 和 .env。"""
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
        text = env_example.read_text(encoding="utf-8")
        if generate_keys:
            text = text.replace("REPLACE_WITH_32_BYTE_BASE64_KEY", generate_master_key())
            text = text.replace("REPLACE_WITH_32_PLUS_CHAR_SECRET", secrets.token_urlsafe(32))
        env_target.write_text(text, encoding="utf-8")
        console.print(f"[green]已创建[/green] {env_target}（请按需补齐模型与数据库环境变量）")
    else:
        console.print(f"[dim]已存在，跳过[/dim] {env_target}")


@app.command("doctor")
def cmd_doctor(project: str = typer.Argument("finops", help="项目 ID")) -> None:
    """检查本地/服务器环境：配置、密钥、Provider Proxy、被测代码库、只读库、Playwright。"""
    table = Table(title=f"AQA 环境自检（{project}）")
    table.add_column("检查项", style="bold")
    table.add_column("状态")
    table.add_column("说明")

    def add(name: str, ok: bool, detail: str) -> None:
        table.add_row(name, "[green]OK[/green]" if ok else "[red]FAIL[/red]", detail)

    settings = RuntimeSettings()
    add("AQA_TASK_TOKEN_SECRET", len(settings.task_token_secret) >= 32,
        "已设置（>=32 字符）" if len(settings.task_token_secret) >= 32 else "未设置或不足 32 字符")
    add("AQA_SECRET_KEY", bool(os.environ.get("AQA_SECRET_KEY")),
        "已设置" if os.environ.get("AQA_SECRET_KEY") else "未设置（加密测试账号时需要）")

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

    # 项目配置 + 代码库 + 数据库
    try:
        proj = load_project(project)
        add("项目配置", True, f"{proj.name}（{len(proj.accounts)} 个账号，{len(proj.databases)} 个只读库）")
        for repo in proj.repos:
            docs_path = repo.path / repo.docs_dir
            ok = repo.path.exists()
            add(f"代码库:{repo.name}", ok, f"{repo.path}（docs {'存在' if docs_path.exists() else '不存在'}）")
        db = ReadonlyDB(proj)
        for db_name, db_cfg in proj.databases.items():
            if not os.environ.get(db_cfg.dsn_env):
                add(f"只读库:{db_name}", False, f"环境变量 {db_cfg.dsn_env} 未设置")
                continue
            try:
                db.query(db_name, "SELECT 1 AS ok")
                add(f"只读库:{db_name}", True, "只读连接正常")
            except Exception as exc:  # noqa: BLE001
                add(f"只读库:{db_name}", False, str(exc)[:120])
    except Exception as exc:  # noqa: BLE001
        add("项目配置", False, str(exc))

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


# ---------------------------------------------------------------- 密钥


@secret_app.command("gen-key")
def cmd_secret_gen_key() -> None:
    """生成 AES-GCM 主密钥（AQA_SECRET_KEY）和任务 token 密钥（AQA_TASK_TOKEN_SECRET）。"""
    console.print(f"AQA_SECRET_KEY={generate_master_key()}")
    console.print(f"AQA_TASK_TOKEN_SECRET={secrets.token_urlsafe(32)}")


@secret_app.command("encrypt")
def cmd_secret_encrypt(plain: str = typer.Argument(..., help="明文字符串")) -> None:
    """把明文加密为 enc:v1:... 格式。"""
    console.print(encrypt_value(plain))


@secret_app.command("encrypt-project")
def cmd_secret_encrypt_project(project: str = typer.Argument(..., help="项目 ID")) -> None:
    """原地加密项目 YAML 中所有未加密的账号凭证字段。"""
    proj = load_project(project)
    changed = 0
    for acc in proj.accounts:
        for k, v in list(acc.credentials.items()):
            if v and not is_encrypted(v):
                acc.credentials[k] = encrypt_value(v)
                changed += 1
    if changed:
        save_project(proj)
        console.print(f"[green]已加密 {changed} 个凭证字段并写回 {proj.config_path}[/green]")
    else:
        console.print("[dim]所有凭证字段均已加密，无需修改[/dim]")


# ---------------------------------------------------------------- 测试用例设计


@app.command("design")
def cmd_design(
    project: str = typer.Argument(..., help="项目 ID"),
    scope: str | None = typer.Option(None, "--scope", "-s", help="分析范围描述（文档路径/章节）"),
    focus: str = typer.Option("", "--focus", "-f", help="关注重点"),
    target: int = typer.Option(15, "--target", "-n", help="目标测试点数量"),
    task: str | None = typer.Option(None, "--task", "-t", help="从评测配置加载任务（如 T1）"),
    suite: str = typer.Option("finops-poc", "--suite", help="评测任务配置文件名"),
    model: str | None = typer.Option(None, "--model", "-m", help="覆盖模型别名"),
    label: str = typer.Option("", "--label", "-l", help="批次标签（用于盲评筛选）"),
) -> None:
    """测试用例设计：读文档与代码，生成待审核的测试点和需求疑问。"""
    if task:
        ev = load_eval_suite(suite).get(task)
        scope = scope or ev.scope
        focus = focus or ev.focus
        target = ev.target
        label = label or ev.id
    if not scope:
        raise typer.BadParameter("请指定 --scope 或 --task")
    console.print(f"[bold]开始测试用例设计[/bold] project={project} model={model or 'default'} label={label or '-'}")
    report = asyncio.run(run_design(project, scope=scope, focus=focus, target=target, model=model, label=label))
    t = report.tasks[0]
    console.print(
        Panel.fit(
            f"状态: [bold]{t['status']}[/bold]  轮数: {t['turns']}  耗时: {t['duration_ms'] / 1000:.1f}s\n"
            f"保存测试点: {len(t['saved_test_points'])} 条  需求疑问: {len(t['questions'])} 条  守卫拦截: {t['guard_denials']} 次\n"
            f"测试点编号: {', '.join(t['saved_test_points']) or '-'}\n"
            f"错误: {', '.join(t['errors']) or '无'}",
            title=f"用例设计完成（{report.model}）",
        )
    )


# ---------------------------------------------------------------- 人工关卡 ①：测试点


@tp_app.command("list")
def cmd_tp_list(
    project: str = typer.Argument(..., help="项目 ID"),
    status: str | None = typer.Option(None, "--status", help="按状态过滤：draft/in_review/approved/rejected"),
) -> None:
    """列出测试点。"""
    store = Store(project)
    wanted = [TestPointStatus(status)] if status else None
    tps = store.list_tps(wanted)
    table = Table(title=f"测试点列表（{project}，共 {len(tps)} 条）")
    table.add_column("ID", style="cyan")
    table.add_column("v")
    table.add_column("状态")
    table.add_column("P")
    table.add_column("账号")
    table.add_column("模型/标签")
    table.add_column("脚本")
    table.add_column("标题")
    for tp in tps:
        sv = store.script_versions(tp.id)
        meta = f"{tp.created_by.get('model', '-')}/{tp.created_by.get('label', '-')}"
        color = {"approved": "green", "in_review": "yellow", "rejected": "red"}.get(tp.status.value, "white")
        table.add_row(tp.id, str(tp.version), f"[{color}]{tp.status.value}[/{color}]", tp.priority,
                      tp.actor, meta, f"v{sv[-1]}" if sv else "-", tp.title)
    console.print(table)


@tp_app.command("show")
def cmd_tp_show(project: str = typer.Argument(...), tp_id: str = typer.Argument(...)) -> None:
    """查看测试点详情。"""
    import yaml as _yaml

    tp = Store(project).get_tp(tp_id)
    console.print(_yaml.safe_dump(tp.model_dump(mode="json"), allow_unicode=True, sort_keys=False))


@tp_app.command("approve")
def cmd_tp_approve(
    project: str = typer.Argument(...),
    tp_ids: list[str] = typer.Argument(..., help="一个或多个测试点 ID，或传 ALL 审核全部待审"),
    reviewer: str = typer.Option(..., "--reviewer", "-r", help="审核人"),
    note: str | None = typer.Option(None, "--note", help="审核备注"),
) -> None:
    """人工关卡 ①：审核通过并锁定预期。"""
    store = Store(project)
    ids = [tp.id for tp in store.list_tps([TestPointStatus.IN_REVIEW, TestPointStatus.DRAFT])] if tp_ids == ["ALL"] else tp_ids
    for tid in ids:
        tp = store.approve_tp(tid, reviewer=reviewer, note=note)
        console.print(f"[green]已锁定[/green] {tp.id} v{tp.version} (hash={tp.locked_hash[:12]}…)")


@tp_app.command("reject")
def cmd_tp_reject(
    project: str = typer.Argument(...),
    tp_id: str = typer.Argument(...),
    reviewer: str = typer.Option(..., "--reviewer", "-r"),
    note: str = typer.Option(..., "--note", "-n", help="驳回原因"),
) -> None:
    """驳回待审测试点。"""
    tp = Store(project).reject_tp(tp_id, reviewer=reviewer, note=note)
    console.print(f"[red]已驳回[/red] {tp.id} v{tp.version}: {note}")


# ---------------------------------------------------------------- 自动化脚本生成


@app.command("script")
def cmd_script(
    project: str = typer.Argument(..., help="项目 ID"),
    tp: list[str] | None = typer.Option(None, "--tp", help="指定测试点 ID（可多次传入）；不传则处理所有已锁定且未生成脚本的"),
    model: str | None = typer.Option(None, "--model", "-m"),
    label: str = typer.Option("", "--label", "-l"),
    force: bool = typer.Option(False, "--force", help="即使已有脚本也重新生成"),
) -> None:
    """自动化脚本生成：为已锁定的测试点生成并调试 pytest 脚本。"""
    console.print(f"[bold]开始自动化脚本生成[/bold] project={project} model={model or 'default'}")
    report = asyncio.run(run_scripting(project, tp_ids=tp, model=model, label=label, force=force))
    table = Table(title=f"脚本生成结果（{report.model}）")
    table.add_column("测试点")
    table.add_column("状态")
    table.add_column("试跑次数")
    table.add_column("一次通过")
    table.add_column("通过轮次")
    table.add_column("提交版本")
    table.add_column("缺陷候选")
    for t in report.tasks:
        tp_id = t["test_point_id"]
        table.add_row(
            tp_id, t["status"], str(t["trial_runs"]), "是" if t["first_pass"] else "否",
            str(t["pass_round"] or "-"), str(t["submitted"].get(tp_id, "-")), ", ".join(t["defects"]) or "-",
        )
    console.print(table)


# ---------------------------------------------------------------- 测试执行 + 自愈 + 失败分诊


@app.command("run")
def cmd_run(
    project: str = typer.Argument(..., help="项目 ID"),
    tp: list[str] | None = typer.Option(None, "--tp", help="指定测试点 ID；不传则执行全部已有脚本"),
    model: str | None = typer.Option(None, "--model", "-m"),
    label: str = typer.Option("", "--label", "-l"),
    triage: bool = typer.Option(True, "--triage/--no-triage", help="失败时是否自动分诊与自愈"),
) -> None:
    """测试执行与失败分诊：执行回归脚本，失败后自动分诊、自愈与缺陷复现。"""
    console.print(f"[bold]开始回归执行[/bold] project={project} triage={triage}")
    report = asyncio.run(run_regression(project, tp_ids=tp, model=model, label=label, triage=triage))
    console.print(f"运行编号: [cyan]{report.extra.get('run_id', '-')}[/cyan]  汇总: {report.extra.get('summary', {})}")
    if report.tasks:
        table = Table(title=f"失败分诊结果（{report.model}）")
        table.add_column("测试点")
        table.add_column("会话状态")
        table.add_column("分诊结论")
        table.add_column("自愈版本")
        table.add_column("缺陷候选")
        table.add_column("守卫拦截")
        for t in report.tasks:
            tp_id = t["test_point_id"]
            table.add_row(
                tp_id, t["status"], t["triage"].get(tp_id, "-"), str(t["healed"].get(tp_id, "-")),
                ", ".join(t["defects"]) or "-", str(t["guard_denials"]),
            )
        console.print(table)


# ---------------------------------------------------------------- 人工关卡 ②：缺陷候选


@defect_app.command("list")
def cmd_defect_list(project: str = typer.Argument(...)) -> None:
    """列出缺陷候选。"""
    defects = Store(project).list_defects()
    table = Table(title=f"缺陷候选（{project}，共 {len(defects)} 条）")
    table.add_column("ID", style="cyan")
    table.add_column("状态")
    table.add_column("严重度")
    table.add_column("测试点")
    table.add_column("复现")
    table.add_column("模型")
    table.add_column("标题")
    for d in defects:
        table.add_row(d.id, d.status.value, d.severity, d.test_point_id,
                      f"{d.repro_passed}/{len(d.repro_run_ids)}", d.created_by.get("model", "-"), d.title)
    console.print(table)


@defect_app.command("show")
def cmd_defect_show(project: str = typer.Argument(...), defect_id: str = typer.Argument(...)) -> None:
    import yaml as _yaml

    d = Store(project).get_defect(defect_id)
    console.print(_yaml.safe_dump(d.model_dump(mode="json"), allow_unicode=True, sort_keys=False))


@defect_app.command("confirm")
def cmd_defect_confirm(
    project: str = typer.Argument(...),
    defect_id: str = typer.Argument(...),
    reviewer: str = typer.Option(..., "--reviewer", "-r"),
    note: str = typer.Option("", "--note", "-n"),
) -> None:
    """人工关卡 ②：确认有效缺陷。"""
    store = Store(project)
    d = store.get_defect(defect_id)
    d.status = DefectStatus.CONFIRMED
    d.reviewed_by = reviewer
    d.review_note = note
    store.save_defect(d)
    console.print(f"[green]已确认缺陷[/green] {d.id}: {d.title}")


@defect_app.command("reject")
def cmd_defect_reject(
    project: str = typer.Argument(...),
    defect_id: str = typer.Argument(...),
    reviewer: str = typer.Option(..., "--reviewer", "-r"),
    note: str = typer.Option(..., "--note", "-n", help="误报原因"),
) -> None:
    """人工关卡 ②：驳回误报（计入误报率）。"""
    store = Store(project)
    d = store.get_defect(defect_id)
    d.status = DefectStatus.REJECTED
    d.reviewed_by = reviewer
    d.review_note = note
    store.save_defect(d)
    console.print(f"[red]已驳回（误报）[/red] {d.id}: {note}")


@defect_app.command("repro")
def cmd_defect_repro(
    project: str = typer.Argument(...),
    defect_id: str = typer.Argument(...),
    times: int = typer.Option(2, "--times", "-n"),
) -> None:
    """手动重跑复现某条缺陷候选。"""
    reproduce_defect(project, defect_id, times=times)
    d = Store(project).get_defect(defect_id)
    console.print(f"{d.id} 状态: {d.status.value}（复现 {d.repro_passed}/{len(d.repro_run_ids)}）")


# ---------------------------------------------------------------- PoC 评测


@eval_app.command("run-design")
def cmd_eval_run_design(
    suite: str = typer.Argument("finops-poc", help="评测配置文件（config/eval/<name>.yaml）"),
    models: list[str] = typer.Option(..., "--model", "-m", help="参与对比的模型别名（可多次传入）"),
    tasks: list[str] | None = typer.Option(None, "--task", "-t", help="只跑指定任务（默认全部）"),
    repeats: int = typer.Option(2, "--repeats", "-r", help="每个模型×任务重复次数"),
) -> None:
    """批量运行用例设计评测矩阵：models × tasks × repeats。"""
    ev = load_eval_suite(suite)
    selected = [ev.get(t) for t in tasks] if tasks else ev.tasks
    total = len(models) * len(selected) * repeats
    done = 0
    for model in models:
        for task in selected:
            for rep in range(1, repeats + 1):
                done += 1
                lbl = f"{task.id}-r{rep}"
                console.print(f"[bold][{done}/{total}][/bold] model={model} task={task.id} 第 {rep}/{repeats} 次")
                report = asyncio.run(
                    run_design(ev.project, scope=task.scope, focus=task.focus, target=task.target, model=model, label=lbl)
                )
                t = report.tasks[0]
                console.print(f"  -> {t['status']} | 测试点 {len(t['saved_test_points'])} | 疑问 {len(t['questions'])} | "
                              f"{t['turns']} 轮 | {t['duration_ms'] / 1000:.1f}s")


@eval_app.command("export-review")
def cmd_eval_export_review(
    project: str = typer.Argument(...),
    label: list[str] | None = typer.Option(None, "--label", "-l", help="只导出指定标签（可多次传入）"),
    model: list[str] | None = typer.Option(None, "--model", "-m", help="只导出指定模型（可多次传入）"),
    seed: int | None = typer.Option(None, "--seed", help="随机打乱种子"),
) -> None:
    """导出打乱匿名的 QA 盲评表（CSV + Markdown）。"""
    csv_path, md_path, map_path, count = export_blind_review(project, labels=label, models=model, seed=seed)
    console.print(f"[green]已导出 {count} 条待盲评测试点[/green]")
    console.print(f"  Excel 评审表 : {csv_path}")
    console.print(f"  Markdown 预览: {md_path}")
    console.print(f"  映射文件（保密）: {map_path}")


@eval_app.command("import-review")
def cmd_eval_import_review(
    project: str = typer.Argument(...),
    csv_path: Path = typer.Argument(..., help="QA 填写好的盲评 CSV"),
    reviewer: str = typer.Option(..., "--reviewer", "-r", help="评审人"),
    apply: bool = typer.Option(True, "--apply/--no-apply", help="是否自动把采纳的测试点锁定、驳回的置为 rejected"),
) -> None:
    """导入 QA 盲评表，计算各模型测试设计得分，并可自动锁定基准测试点。"""
    res = import_blind_review(project, csv_path, reviewer=reviewer, apply=apply)
    table = Table(title=f"盲评统计（{res['review_id']}）")
    table.add_column("模型")
    table.add_column("评审数")
    table.add_column("直接采纳")
    table.add_column("小改采纳")
    table.add_column("重复/无价值")
    table.add_column("有效率 (≥70%)")
    table.add_column("预期正确率 (≥85%)")
    for m, s in res["by_model"].items():
        table.add_row(
            m, str(s["total"]), str(s["adopt"]), str(s["adopt_minor"]),
            f"{s['duplicate']}/{s['invalid']}", f"{s['valid_rate']:.1%}", f"{s['expectation_ok_rate']:.1%}",
        )
    console.print(table)
    if res["unfilled"]:
        console.print(f"[yellow]未填写评审结论：{len(res['unfilled'])} 条（{', '.join(res['unfilled'][:10])}）[/yellow]")
    if apply:
        console.print(f"已锁定 {len(res['applied']['approved'])} 条，已驳回 {len(res['applied']['rejected'])} 条")


@eval_app.command("scorecard")
def cmd_eval_scorecard(
    project: str = typer.Argument(...),
    usage_log: Path | None = typer.Option(None, "--usage-log", help="Provider Proxy 用量 JSONL 路径"),
) -> None:
    """汇总全部指标，生成 PoC 模型对比计分卡（Markdown + 终端表格）。"""
    _rows, out = build_scorecard(project, usage_log=usage_log)
    console.print(out.read_text(encoding="utf-8"))
    console.print(f"[green]报告已保存[/green] {out}")


# ---------------------------------------------------------------- 加固沙箱


@sandbox_app.command("build")
def cmd_sandbox_build(
    image: str = typer.Option(DEFAULT_IMAGE, "--image", "-i"),
    no_cache: bool = typer.Option(False, "--no-cache"),
) -> None:
    """构建加固沙箱 Docker 镜像。"""
    raise typer.Exit(build_sandbox_image(image=image, no_cache=no_cache))


@sandbox_app.command("run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def cmd_sandbox_run(
    ctx: typer.Context,
    project: str = typer.Argument(..., help="项目 ID"),
    image: str = typer.Option(DEFAULT_IMAGE, "--image", "-i"),
    proxy_url: str | None = typer.Option(None, "--proxy-url"),
) -> None:
    """在加固 Docker 沙箱中执行任意 aqa 命令（例如：aqa sandbox run finops -- design finops --task T1）。"""
    args = [a for a in ctx.args if a != "--"]
    if not args:
        raise typer.BadParameter("请传入要在沙箱中执行的 aqa 子命令，例如 -- design finops --task T1")
    raise typer.Exit(run_in_sandbox(project, args, image=image, proxy_url=proxy_url))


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
    """初始化数据库并写入默认平台账号（admin / qa_wang）及系统默认模板，不写入示范项目。"""
    from aqa.db.seed import ensure_defaults
    from aqa.db.session import init_db, session_scope

    init_db()
    with session_scope() as db:
        created = ensure_defaults(db)
    console.print(f"[green]数据库账号初始化完成[/green] 本次新增账号: {', '.join(created) or '均已存在（admin / qa_wang）'}")


@app.command("worker-exec")
def cmd_worker_exec(
    task_id: str = typer.Option(..., "--task-id", help="数据库中的 AgentTaskRow ID"),
) -> None:
    """沙箱容器内部入口：根据 task_id 从数据库读取任务并执行，流式输出事件。"""
    from aqa.db.session import init_db
    from aqa.sandbox_driver.dispatcher import execute_task_in_process

    init_db()
    asyncio.run(execute_task_in_process(task_id))


if __name__ == "__main__":
    app()

"""测试执行：在独立子进程中运行 pytest，凭证只注入到这个子进程。

Agent 不能直接运行 pytest（守卫会拦截），必须通过 MCP 工具 run_tests 调用这里。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from aqa.config import ProjectConfig, aqa_home, config_dir, workspace_root
from aqa.models import RunRecord, TestOutcome, utcnow
from aqa.store import Store, new_id

PASS_THROUGH_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH", "SSL_CERT_FILE",
                    "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "VIRTUAL_ENV", "AQA_SANDBOX", "AQA_REWRITE_LOCALHOST")


def _load_project_from_dir(project_id: str, cfg_dir: Path) -> ProjectConfig:
    import yaml

    base = cfg_dir.resolve() / "projects"
    for candidate in (base / f"{project_id}.yaml", base / project_id / "project.yaml"):
        if candidate.exists():
            data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            cfg = ProjectConfig.model_validate(data)
            cfg.config_path = candidate
            for repo in cfg.repos:
                if not repo.path.is_absolute():
                    repo.path = (candidate.parent / repo.path).resolve()
            return cfg
    raise FileNotFoundError(f"找不到项目配置: {base}/{project_id}.yaml 或 {base}/{project_id}/project.yaml")


def _runtime_env(
    project_id: str,
    run_dir: Path,
    store_project_dbs: list[str],
    *,
    config_dir_override: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {k: os.environ[k] for k in PASS_THROUGH_ENV if k in os.environ}
    env.update(
        {
            "AQA_PROJECT": project_id,
            "AQA_RUN_DIR": str(run_dir),
            "AQA_HOME": str(aqa_home()),
            "AQA_CONFIG_DIR": str(config_dir_override.resolve() if config_dir_override else config_dir()),
            "AQA_WORKSPACE": str(workspace_root()),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    # 只注入运行测试所需的密钥：凭证主密钥、项目鉴权插件引用的环境变量、只读库 DSN
    for key in ("AQA_SECRET_KEY", *store_project_dbs):
        if key in os.environ:
            env[key] = os.environ[key]
    if extra_env:
        for k, v in extra_env.items():
            if v is not None:
                env[str(k)] = str(v)
    return env


def run_pytest(
    project_id: str,
    files: list[Path],
    *,
    kind: str = "script_trial",
    task_id: str | None = None,
    timeout_s: int = 900,
    headed: bool = False,
    project_override: ProjectConfig | None = None,
    config_dir_override: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> RunRecord:
    from aqa.config import load_project

    if project_override is not None:
        project = project_override
    elif config_dir_override is not None:
        project = _load_project_from_dir(project_id, config_dir_override)
    else:
        project = load_project(project_id)
    store = Store(project_id)
    run = RunRecord(id=new_id("RUN"), project=project_id, kind=kind, files=[str(f) for f in files], task_id=task_id)  # type: ignore[arg-type]
    run_dir = store.run_dir(run.id)
    ini = run_dir / "pytest.ini"
    ini.write_text("[pytest]\naddopts = -p no:cacheprovider\n", encoding="utf-8")

    secret_envs = [db.dsn_env for db in project.databases.values()]
    secret_envs += [v for k, v in project.auth.options.items() if k.endswith("_env") and isinstance(v, str)]
    env = _runtime_env(
        project_id,
        run_dir,
        secret_envs,
        config_dir_override=config_dir_override,
        extra_env=extra_env,
    )

    cmd = [
        sys.executable, "-m", "pytest", "-p", "aqa.runtime.plugin", "-c", str(ini), "--rootdir", str(run_dir),
        "-q", "-rA", "--tb=short", "--color=no", f"--junitxml={run_dir / 'junit.xml'}", "--browser", "chromium",
        *(["--headed"] if headed else []), *[str(f) for f in files],
    ]
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout_s, cwd=run_dir, check=False)
        stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        stdout, stderr, code = (exc.stdout or "") if isinstance(exc.stdout, str) else "", f"执行超时（{timeout_s}s）", -1
    (run_dir / "stdout.txt").write_text(stdout or "", encoding="utf-8")
    (run_dir / "stderr.txt").write_text(stderr or "", encoding="utf-8")

    outcomes_file = run_dir / "outcomes.json"
    if outcomes_file.exists():
        for raw in json.loads(outcomes_file.read_text(encoding="utf-8")):
            run.outcomes.append(TestOutcome.model_validate(raw))
    elif code != 0:
        # 收集阶段就失败（语法错误、导入错误等）
        run.outcomes.append(
            TestOutcome(nodeid=",".join(str(f) for f in files), outcome="error", message=(stdout + "\n" + stderr)[-6000:])
        )
    run.exit_code = code
    run.finished_at = utcnow()
    store.save_run(run)
    return run


def format_run_for_agent(run: RunRecord, max_chars: int = 12000) -> str:
    lines = [f"run_id={run.id} exit_code={run.exit_code} summary={run.summary}"]
    for o in run.outcomes:
        lines.append(f"\n## {o.nodeid} -> {o.outcome} ({o.duration_s}s) test_point={o.test_point_id}")
        for r in o.expectation_results:
            mark = "PASS" if r.get("passed") else "FAIL"
            lines.append(f"- [{mark}] {r.get('expectation_id')} {r.get('kind')} {r.get('op')} expected={r.get('expected')} "
                         f"actual={r.get('actual')} {('error=' + str(r.get('error'))) if r.get('error') else ''}")
        for c in o.cleanup_results:
            if not c.get("ok", True):
                lines.append(f"- [CLEANUP FAIL] {c.get('label', 'cleanup')}: {c.get('error', '')}")
        if o.outcome != "passed" and o.message:
            lines.append("```\n" + o.message[-4000:] + "\n```")
        if o.evidence:
            lines.append("evidence: " + ", ".join(o.evidence[:12]))
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars // 2] + "\n…(截断)…\n" + text[-max_chars // 2 :]

"""首次使用时从版本包恢复独立 Git 仓库。已有仓库只读取路径，不覆盖工作区。"""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
FILES = ROOT / "files"
PROJECTS = ("shop", "stock", "tickets")


def prepare(name: str) -> str:
    repo = ROOT / name
    if repo.exists():
        if not (repo / ".git").is_dir():
            raise RuntimeError(f"{repo} 已存在且不是独立 Git 仓库，未修改")
        return str(repo)

    # 在同一文件系统的临时目录内建好两个带标签的提交，再整体移入目标路径，避免下次误用半成品。
    with TemporaryDirectory(dir=ROOT) as temp:
        work = Path(temp) / name
        work.mkdir()

        def git(*args: str) -> None:
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Demo",
                    "-c",
                    "user.email=demo@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
                cwd=work,
                check=True,
            )

        git("init", "-b", "main")
        for tag in ("v1.0", "v1.1"):
            with ZipFile(FILES / f"{name}-{tag}.zip") as archive:
                for filename in ("app.py", "db.py", "index.html", "schema.sql", "style.css", "ui.js"):
                    (work / filename).write_bytes(archive.read(filename))
            git("add", ".")
            git("commit", "-m", f"{name} {tag}")
            git("tag", tag)
        work.rename(repo)
    return str(repo)


if __name__ == "__main__":
    paths = {name: prepare(name) for name in PROJECTS}
    (FILES / "paths.json").write_text(json.dumps(paths, ensure_ascii=False), encoding="utf8")

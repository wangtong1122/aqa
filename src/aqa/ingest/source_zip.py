"""读取版本源码包。只生成供阅读的文本快照，不执行包内脚本，不依赖 Git。"""

from __future__ import annotations

import hashlib
import stat
import zlib
from pathlib import Path
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile, ZipInfo

MIB = 1024 * 1024
MAX_UPLOAD = 100 * MIB
MAX_CONTENT = 300 * MIB
MAX_ENTRIES = 20_000
MAX_FILE = 8 * MIB
SKIP_DIRS = {"__macosx", "node_modules", "dist", "target", "build", "__pycache__", "vendor"}
SOURCE_TYPES = {
    "py", "pyw", "pyi", "js", "jsx", "ts", "tsx", "vue", "svelte", "mjs", "cjs",
    "html", "css", "scss", "less", "java", "kt", "kts", "groovy", "go", "rs",
    "rb", "php", "cs", "fs", "cpp", "c", "h", "hpp", "swift", "dart", "scala",
    "sh", "lua", "sql", "graphql", "proto", "xml", "md", "rst", "txt", "toml",
    "json", "yaml", "yml", "properties", "gradle", "mod", "wxml", "wxss",
}


def _source_path(entry: ZipInfo) -> Path | None:
    """跨平台统一路径语义，避免上传端与运行端对文件名有不同解释。"""
    name = entry.orig_filename
    parts = name.rstrip("/").split("/")
    if (
        len(name.encode()) > 1024
        or len(parts) > 48
        or any(c in name for c in "\\:")
        or any(ord(c) < 32 for c in name)
        or any(p in ("", ".", "..") or len(p.encode()) > 240 for p in parts)
        or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFDIR, stat.S_IFREG)
        or entry.flag_bits & 1
    ):
        raise ValueError("源码包包含非法路径、特殊文件或加密文件")
    if entry.is_dir() or any(p.startswith(".") or p.lower() in SKIP_DIRS for p in parts):
        return None
    path = Path(*parts)
    if path.suffix.lower()[1:] not in SOURCE_TYPES and path.name not in {"Dockerfile", "Makefile"}:
        return None
    if entry.file_size > MAX_FILE:
        raise ValueError(f"单个源码文件超过 8 MiB，请移除大文件后重试：{path.name}")
    return path


def unpack_sources(stream: BinaryIO, target: Path, history_dir: Path | None = None) -> dict[str, str]:
    """在调用方的临时目录展开并计算逐文件摘要。保留包内路径，以便跨版本比较。"""
    if stream.seek(0, 2) > MAX_UPLOAD:
        raise ValueError("ZIP 不能超过 100 MiB")
    hashes: dict[str, str] = {}
    seen: set[str] = set()
    total = 0
    try:
        with ZipFile(stream, metadata_encoding="gb18030") as archive:
            if len(archive.infolist()) > MAX_ENTRIES:
                raise ValueError("ZIP 目录项超过 20000 个")
            for entry in archive.infolist():
                path = _source_path(entry)
                if path is None:
                    continue
                total += entry.file_size
                if total > MAX_CONTENT:
                    raise ValueError("解压后源码超过 300 MiB")
                # 统一按大小写不敏感的路径判重，避免同一份包在不同文件系统上产生不同的源码树。
                key = path.as_posix().casefold()
                if key in seen:
                    raise ValueError(f"源码文件名重复：{path}")
                seen.add(key)
                data = archive.read(entry)
                if b"\x00" in data:
                    continue
                dest = target / path
                dest.parent.mkdir(exist_ok=True, parents=True)
                with dest.open("xb") as out:
                    out.write(data)
                hashes[path.as_posix()] = hashlib.sha256(data).hexdigest()
            # Git 历史属于可选信息。暂存失败时清理未完成的对象并标记失败，仍保留已解析的源码。
            if history_dir:
                from aqa.ingest.history import stage
                try:
                    stage(archive, history_dir)
                except (OSError, BadZipFile, ValueError, NotImplementedError, zlib.error, EOFError):
                    import shutil
                    shutil.rmtree(history_dir / "objects", ignore_errors=True)
                    (history_dir / "history_failed").touch()
    except (BadZipFile, UnicodeError, NotImplementedError, zlib.error, EOFError) as exc:
        raise ValueError("无法读取 ZIP，请使用普通 ZIP 格式重新打包") from exc
    except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
        raise ValueError("源码包内存在文件与目录同名冲突") from exc
    if not hashes:
        raise ValueError("未找到可分析的源码，请选择包含源码的 ZIP")
    return hashes


def compare_sources(previous: dict[str, str], current: dict[str, str]) -> dict[str, list[str]]:
    """按相对路径和内容比较，忽略时间戳和 ZIP 压缩方式。"""
    shared = previous.keys() & current.keys()
    return {
        "added": sorted(current.keys() - previous.keys()),
        "modified": sorted(p for p in shared if previous[p] != current[p]),
        "deleted": sorted(previous.keys() - current.keys()),
    }

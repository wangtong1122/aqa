"""多格式文档与原型图解析管道。

支持格式：md / txt / doc / docx / xlsx / csv / pdf / html / htm / png / jpg / jpeg / webp。
解析产物统一为结构化 Markdown，供业务规则提炼和用例设计/评审检索使用。
PDF / DOCX 内嵌插图自动落盘至 `<stem>_assets/`，配置视觉模型时自动调用视觉解析并嵌入正文。
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {
    ".md", ".markdown", ".txt", ".doc", ".docx", ".xlsx", ".csv",
    ".pdf", ".html", ".htm", ".png", ".jpg", ".jpeg", ".webp",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

MAX_EMBEDDED_VISION_IMAGES = 8
MIN_VISION_IMAGE_DIM = 80


@dataclass
class ParseResult:
    markdown: str
    status: str = "parsed"  # parsed | partial | failed
    error: str = ""
    meta: dict[str, Any] | None = None


def parse_file(
    path: Path,
    *,
    vision_endpoint: str | None = None,
    vision_token: str | None = None,
    vision_model: str | None = None,
) -> ParseResult:
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return ParseResult(markdown="", status="failed", error=f"不支持的文件格式: {ext}")
    try:
        if ext in (".md", ".markdown", ".txt"):
            return _parse_text(path)
        if ext == ".docx":
            return _parse_docx(
                path,
                vision_endpoint=vision_endpoint,
                vision_token=vision_token,
                vision_model=vision_model,
            )
        if ext == ".doc":
            return _parse_doc(
                path,
                vision_endpoint=vision_endpoint,
                vision_token=vision_token,
                vision_model=vision_model,
            )
        if ext == ".xlsx":
            return _parse_xlsx(path)
        if ext == ".csv":
            return _parse_csv(path)
        if ext == ".pdf":
            return _parse_pdf(
                path,
                vision_endpoint=vision_endpoint,
                vision_token=vision_token,
                vision_model=vision_model,
            )
        if ext in (".html", ".htm"):
            return _parse_html(path)
        if ext in IMAGE_EXTENSIONS:
            return _parse_image(
                path,
                vision_endpoint=vision_endpoint,
                vision_token=vision_token,
                vision_model=vision_model,
            )
    except Exception as exc:  # noqa: BLE001
        return ParseResult(markdown="", status="failed", error=f"{type(exc).__name__}: {exc}")
    return ParseResult(markdown="", status="failed", error=f"未处理的格式: {ext}")


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_text(path: Path) -> ParseResult:
    text = _decode_bytes(path.read_bytes())
    return ParseResult(markdown=text.strip(), meta={"chars": len(text)})


def _save_embedded_image(raw: bytes, assets_dir: Path, base_name: str) -> tuple[Path, int, int] | None:
    """用 Pillow 校验并保存内嵌图片至 assets_dir，返回 (路径, 宽, 高)；无法解码时返回 None。"""
    if not raw:
        return None
    from PIL import Image

    try:
        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            fmt = (img.format or "PNG").upper()
            assets_dir.mkdir(parents=True, exist_ok=True)
            if fmt in ("JPEG", "JPG"):
                out_path = assets_dir / f"{base_name}.jpg"
                out_path.write_bytes(raw)
            elif fmt == "PNG":
                out_path = assets_dir / f"{base_name}.png"
                out_path.write_bytes(raw)
            elif fmt == "WEBP":
                out_path = assets_dir / f"{base_name}.webp"
                out_path.write_bytes(raw)
            else:
                out_path = assets_dir / f"{base_name}.png"
                converted = img.convert("RGBA") if img.mode in ("P", "LA", "RGBA") else img.convert("RGB")
                converted.save(out_path, format="PNG")
            return out_path, int(width), int(height)
    except Exception:  # noqa: BLE001
        return None


def _render_embedded_images_markdown(
    extracted: list[tuple[Path, str, int, int]],
    *,
    vision_endpoint: str | None,
    vision_token: str | None,
    vision_model: str | None,
) -> tuple[list[str], int]:
    """对提取的内嵌图片生成清单或调用视觉模型生成结构化 Markdown 章节。"""
    if not extracted:
        return [], 0

    sections: list[str] = []
    vision_count = 0
    eligible = [item for item in extracted if item[2] >= MIN_VISION_IMAGE_DIM and item[3] >= MIN_VISION_IMAGE_DIM]

    if vision_endpoint and vision_model and eligible:
        sections.append("## 文档内嵌图片视觉解析")
        for img_path, label, w, h in eligible[:MAX_EMBEDDED_VISION_IMAGES]:
            res = _parse_image(
                img_path,
                vision_endpoint=vision_endpoint,
                vision_token=vision_token,
                vision_model=vision_model,
            )
            vision_count += 1
            sections.append(
                f"### {label}：`{img_path.name}`（{w}×{h}）\n\n"
                f"- 图片文件：`{img_path}`\n\n"
                f"{res.markdown}"
            )
        remaining = [item for item in extracted if item not in eligible[:MAX_EMBEDDED_VISION_IMAGES]]
        if remaining:
            lines = ["### 其余已提取内嵌图片"]
            for img_path, label, w, h in remaining:
                lines.append(f"- {label}: `{img_path}`（{w}×{h}）")
            sections.append("\n".join(lines))
    else:
        lines = [
            "## 文档内嵌图片清单",
            "> 已自动将文档内嵌插图提取到同级 `_assets` 目录，智能体可通过 `inspect_image` 或 `Read` 直接查阅：",
        ]
        for img_path, label, w, h in extracted:
            lines.append(f"- {label}: `{img_path}`（{w}×{h}）")
        sections.append("\n".join(lines))

    return sections, vision_count


def _parse_docx(
    path: Path,
    *,
    vision_endpoint: str | None = None,
    vision_token: str | None = None,
    vision_model: str | None = None,
    assets_dir: Path | None = None,
) -> ParseResult:
    import docx

    doc = docx.Document(str(path))
    parts: list[str] = [f"# {path.stem}"]
    for para in doc.paragraphs:
        t = para.text.strip()
        if not t:
            continue
        style = (para.style.name or "").lower() if para.style else ""
        if "heading 1" in style:
            parts.append(f"\n## {t}")
        elif "heading 2" in style:
            parts.append(f"\n### {t}")
        elif "heading" in style:
            parts.append(f"\n#### {t}")
        else:
            parts.append(t)

    for idx, table in enumerate(doc.tables, start=1):
        rows = [[cell.text.strip().replace("\n", " ") for cell in row.cells] for row in table.rows]
        rows = [r for r in rows if any(r)]
        if not rows:
            continue
        parts.append(f"\n### 表格 {idx}\n")
        parts.append(_md_table(rows))

    # 提取 Word 文档内嵌图片（doc.part.rels 中的 image/* 关系）
    target_assets_dir = assets_dir or (path.parent / f"{path.stem}_assets")
    extracted: list[tuple[Path, str, int, int]] = []
    seen_hashes: set[str] = set()
    img_seq = 0
    for rel in doc.part.rels.values():
        if getattr(rel, "is_external", False):
            continue
        target_part = getattr(rel, "target_part", None)
        if target_part is None:
            continue
        ctype = (getattr(target_part, "content_type", "") or "").lower()
        if not ctype.startswith("image/"):
            continue
        blob = getattr(target_part, "blob", None)
        if not blob:
            continue
        digest = hashlib.sha256(blob).hexdigest()
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        img_seq += 1
        saved = _save_embedded_image(blob, target_assets_dir, f"docx_img_{img_seq:02d}")
        if saved is not None:
            saved_path, w, h = saved
            extracted.append((saved_path, f"内嵌图片 {img_seq}", w, h))

    img_sections, vision_count = _render_embedded_images_markdown(
        extracted,
        vision_endpoint=vision_endpoint,
        vision_token=vision_token,
        vision_model=vision_model,
    )
    parts.extend(img_sections)

    return ParseResult(
        markdown="\n\n".join(parts),
        meta={
            "paragraphs": len(doc.paragraphs),
            "tables": len(doc.tables),
            "embedded_images": [str(item[0]) for item in extracted],
            "vision_analyzed": vision_count,
        },
    )


def _parse_doc(
    path: Path,
    *,
    vision_endpoint: str | None = None,
    vision_token: str | None = None,
    vision_model: str | None = None,
) -> ParseResult:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [soffice, "--headless", "--convert-to", "docx", "--outdir", tmp, str(path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            converted = Path(tmp) / f"{path.stem}.docx"
            if proc.returncode == 0 and converted.exists():
                return _parse_docx(
                    converted,
                    vision_endpoint=vision_endpoint,
                    vision_token=vision_token,
                    vision_model=vision_model,
                    assets_dir=path.parent / f"{path.stem}_assets",
                )
    # 无 LibreOffice 时的降级提取：抽取可读中英文段落并标记 partial
    raw = path.read_bytes()
    text = raw.decode("utf-16-le", errors="ignore")
    chunks = [m.group(0).strip() for m in re.finditer(r"[\u4e00-\u9fffA-Za-z0-9，。、：；！？（）()\-\s]{6,}", text)]
    extracted = "\n".join(chunks[:300])
    if extracted:
        return ParseResult(
            markdown=f"# {path.stem}\n\n> 提示：服务器未安装 LibreOffice，已对旧版 `.doc` 做降级文本抽取，建议转为 `.docx` 以获得完整表格。\n\n{extracted}",
            status="partial",
            error="未检测到 soffice/libreoffice，使用降级抽取",
        )
    return ParseResult(
        markdown="",
        status="failed",
        error="旧版 .doc 文件需要安装 LibreOffice（soffice）或另存为 .docx 后上传",
    )


def _trim_unused_trailing_columns(rows: list[list[str]], keep_min_cols: int = 12) -> list[list[str]]:
    """裁剪宽表末尾在所有数据行中均为空的冗余列（如 234 列导出表未使用的步骤列），避免生成海量空管道单元格。"""
    if len(rows) <= 1:
        return rows
    max_cols = max((len(r) for r in rows), default=0)
    if max_cols <= keep_min_cols:
        return rows
    last_used = 0
    for r in rows[1:]:
        for idx in range(len(r) - 1, -1, -1):
            if r[idx]:
                last_used = max(last_used, idx + 1)
                break
    cutoff = max(keep_min_cols, last_used)
    if cutoff >= max_cols:
        return rows
    return [r[:cutoff] for r in rows]


def _parse_xlsx(path: Path) -> ParseResult:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    parts: list[str] = [f"# {path.stem}"]
    sheet_count = 0
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True, max_row=500):
                vals = ["" if v is None else str(v).strip().replace("\n", " ") for v in row]
                if any(vals):
                    rows.append(vals)
            if not rows:
                continue
            rows = _trim_unused_trailing_columns(rows)
            sheet_count += 1
            parts.append(f"## 工作表：{name}\n\n{_md_table(rows)}")
    finally:
        wb.close()
    return ParseResult(markdown="\n\n".join(parts), meta={"sheets": sheet_count})


def _parse_csv(path: Path) -> ParseResult:
    text = _decode_bytes(path.read_bytes())
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return ParseResult(markdown=f"# {path.stem}\n\n（空表格）", meta={"rows": 0})
    return ParseResult(markdown=f"# {path.stem}\n\n{_md_table(rows[:500])}", meta={"rows": len(rows)})


def _parse_pdf(
    path: Path,
    *,
    vision_endpoint: str | None = None,
    vision_token: str | None = None,
    vision_model: str | None = None,
    assets_dir: Path | None = None,
) -> ParseResult:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    parts: list[str] = [f"# {path.stem}"]
    has_text = False

    target_assets_dir = assets_dir or (path.parent / f"{path.stem}_assets")
    extracted: list[tuple[Path, str, int, int]] = []
    seen_hashes: set[str] = set()
    img_seq = 0

    for i, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            has_text = True
            parts.append(f"## 第 {i} 页\n\n{txt}")
        try:
            page_images = list(getattr(page, "images", None) or [])
        except Exception:  # noqa: BLE001
            page_images = []
        for img_obj in page_images:
            try:
                raw_data = getattr(img_obj, "data", None)
                if not raw_data:
                    continue
                digest = hashlib.sha256(raw_data).hexdigest()
                if digest in seen_hashes:
                    continue
                seen_hashes.add(digest)
                img_seq += 1
                saved = _save_embedded_image(raw_data, target_assets_dir, f"pdf_p{i}_img_{img_seq:02d}")
                if saved is not None:
                    saved_path, w, h = saved
                    extracted.append((saved_path, f"第 {i} 页插图 {img_seq}", w, h))
            except Exception as exc:  # noqa: BLE001
                logger.debug("skip unreadable embedded pdf image on page %d: %s", i, exc)
                continue

    img_sections, vision_count = _render_embedded_images_markdown(
        extracted,
        vision_endpoint=vision_endpoint,
        vision_token=vision_token,
        vision_model=vision_model,
    )
    parts.extend(img_sections)

    meta: dict[str, Any] = {
        "pages": len(reader.pages),
        "embedded_images": [str(item[0]) for item in extracted],
        "vision_analyzed": vision_count,
    }

    if not has_text and vision_count == 0:
        note = (
            "> 该 PDF 未抽取到可选中文字；已提取内嵌图片至 `_assets` 目录，建议配置视觉模型或由智能体调用 `inspect_image` 查阅。"
            if extracted
            else "> 该 PDF 为纯扫描/图片型文档，未抽取到可选中文字；建议配视觉模型或导出为图片/Word。"
        )
        parts.insert(1, note)
        return ParseResult(markdown="\n\n".join(parts), status="partial", meta=meta)

    return ParseResult(markdown="\n\n".join(parts), meta=meta)


def _parse_html(path: Path) -> ParseResult:
    from bs4 import BeautifulSoup

    html = _decode_bytes(path.read_bytes())
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = soup.title.string.strip() if soup.title and soup.title.string else path.stem
    parts: list[str] = [f"# 原型/页面：{title}"]

    headings = [h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2", "h3", "h4"]) if h.get_text(strip=True)]
    if headings:
        parts.append("## 页面标题结构\n" + "\n".join(f"- {h}" for h in headings[:80]))

    buttons = sorted({b.get_text(" ", strip=True) for b in soup.find_all(["button", "a"]) if b.get_text(strip=True)})
    if buttons:
        parts.append("## 交互按钮与链接\n" + "、".join(buttons[:100]))

    inputs: list[str] = []
    for inp in soup.find_all(["input", "select", "textarea"]):
        name = inp.get("name") or inp.get("id") or ""
        ph = inp.get("placeholder") or ""
        itype = inp.get("type") or inp.name
        label = " / ".join(x for x in (str(itype), str(name), str(ph)) if x)
        if label:
            inputs.append(f"- {label}")
    if inputs:
        parts.append("## 表单字段\n" + "\n".join(inputs[:120]))

    body_text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    parts.append("## 页面正文摘录\n" + body_text[:12000])
    return ParseResult(markdown="\n\n".join(parts), meta={"buttons": len(buttons), "inputs": len(inputs)})


def _parse_image(
    path: Path,
    *,
    vision_endpoint: str | None = None,
    vision_token: str | None = None,
    vision_model: str | None = None,
) -> ParseResult:
    from PIL import Image

    with Image.open(path) as img:
        width, height = img.size
        fmt = img.format or path.suffix.lstrip(".").upper()

    if vision_endpoint and vision_model:
        try:
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            mime = f"image/{'jpeg' if fmt.lower() in ('jpg', 'jpeg') else fmt.lower()}"
            headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
            if vision_token:
                headers["Authorization"] = f"Bearer {vision_token}"
            payload = {
                "model": vision_model,
                "max_tokens": 2048,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
                            {
                                "type": "text",
                                "text": "这是一张产品原型图、流程图或页面设计图。请用结构化中文 Markdown 提取：1) 页面/图表名称与用途；2) 所有表单字段/筛选条件/必填或校验提示；3) 所有操作按钮、状态流转与交互规则；4) 列表列头或数据口径；5) 隐含的验收要点。",
                            },
                        ],
                    }
                ],
            }
            r = httpx.post(f"{vision_endpoint.rstrip('/')}/v1/messages", headers=headers, json=payload, timeout=60.0)
            if r.status_code == 200:
                blocks = r.json().get("content") or []
                txt = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
                if txt:
                    return ParseResult(
                        markdown=f"# 原型图：{path.name}（{width}×{height} {fmt}）\n\n{txt}",
                        meta={"width": width, "height": height, "format": fmt, "vision": True},
                    )
        except Exception as exc:  # noqa: BLE001
            return ParseResult(
                markdown=f"# 原型图：{path.name}\n\n- 尺寸：{width}×{height}（{fmt}）\n- 视觉模型解析失败：{exc}\n- 已保存原图，可在配置视觉模型后重新解析，或人工补充页面交互说明。",
                status="partial",
                error=str(exc),
                meta={"width": width, "height": height, "format": fmt},
            )

    return ParseResult(
        markdown=(
            f"# 原型图：{path.name}\n\n"
            f"- 尺寸：{width}×{height}（{fmt}）\n"
            f"- 说明：当前未配置视觉多模态模型（`routes.vision`），原图已归档。配好视觉模型后点击“重新解析”即可自动识别原型元素，也可直接补充验收说明。"
        ),
        status="partial",
        meta={"width": width, "height": height, "format": fmt, "vision": False},
    )


def _md_table(rows: list[list[str]]) -> str:
    cols = max(len(r) for r in rows)
    norm = [r + [""] * (cols - len(r)) for r in rows]
    esc = lambda s: s.replace("|", "\\|")
    header = "| " + " | ".join(esc(c) for c in norm[0]) + " |"
    sep = "| " + " | ".join("---" for _ in norm[0]) + " |"
    body = ["| " + " | ".join(esc(c) for c in r) + " |" for r in norm[1:]]
    return "\n".join([header, sep, *body])


def synthesize_requirement_summary(filenames: list[str], parsed_docs: list[str]) -> tuple[str, str, str]:
    """根据已解析的多文档内容确定性提炼初始需求名称、概要和验收要点草稿（不依赖外部 API 也可立即返回）。"""
    title = ""
    headings: list[str] = []
    bullets: list[str] = []
    for doc in parsed_docs:
        for line in doc.splitlines():
            s = line.strip()
            if s.startswith("# ") and not title:
                title = s[2:].strip()
            elif s.startswith(("## ", "### ")) and len(headings) < 12:
                headings.append(s.lstrip("#").strip())
            elif re.match(r"^[-*•\d.]+\s+", s) and len(s) >= 8 and len(bullets) < 15:
                bullets.append(re.sub(r"^[-*•\d.]+\s+", "", s))

    if not title:
        title = Path(filenames[0]).stem if filenames else "未命名需求"
    summary_parts = [f"共导入 {len(filenames)} 份文档：{', '.join(filenames[:6])}{' 等' if len(filenames) > 6 else ''}。"]
    if headings:
        summary_parts.append("核心章节：" + " / ".join(headings[:6]) + "。")
    ac_md = "\n".join(f"- {b}" for b in bullets) if bullets else "- 待补充或由 AI 用例设计自动提炼验收要点"
    return title[:200], "".join(summary_parts), ac_md


def scan_local_repo_summary(repo_path: Path, max_files: int = 5000) -> str:
    """全量扫描本地代码库目录结构、路由/Controller、接口/前端路由统计与文档清单。"""
    if not repo_path.exists():
        return f"代码库路径不存在：{repo_path}"
    ignore = {
        "node_modules", ".git", "dist", "target", ".venv", "venv",
        "__pycache__", ".idea", "build", ".next", ".nuxt", "coverage", "vendor",
    }
    scan_exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".java", ".kt", ".go", ".sql", ".md", ".yaml", ".yml"}
    files: list[Path] = []
    for root, dirs, fnames in os.walk(repo_path):
        dirs[:] = [d for d in sorted(dirs) if d not in ignore]
        for fn in sorted(fnames):
            p = Path(root) / fn
            if p.suffix.lower() in scan_exts:
                files.append(p)
                if len(files) >= max_files:
                    break
        if len(files) >= max_files:
            break

    by_ext: dict[str, int] = {}
    controllers: list[str] = []
    pages: list[str] = []
    docs: list[str] = []
    for p in files:
        rel = str(p.relative_to(repo_path))
        by_ext[p.suffix.lower()] = by_ext.get(p.suffix.lower(), 0) + 1
        low = rel.lower()
        if "controller" in low or "router" in low or "/api/" in low or "routes" in low:
            controllers.append(rel)
        if p.suffix.lower() == ".vue" or "views/" in low or "pages/" in low:
            pages.append(rel)
        if p.suffix.lower() == ".md":
            docs.append(rel)

    # 调用语义图谱扫描器统计精准接口数与前端路由数
    backend_apis_count = 0
    frontend_routes_count = 0
    tech_stacks: list[str] = []
    try:
        from aqa.context.code_map_collector import _scan_single_repo

        cm = _scan_single_repo(repo_path.name, repo_path.resolve())
        backend_apis_count = len(cm.get("backend_apis") or [])
        frontend_routes_count = len(cm.get("frontend_routes") or [])
        tech_stacks = list(cm.get("tech_stacks") or [])
    except Exception as exc:  # noqa: BLE001
        logger.debug("scan_local_repo_summary code_map fallback: %s", exc)

    lines = [
        f"# 代码库扫描摘要：{repo_path.name}",
        f"- 路径：`{repo_path}`",
        f"- 扫描文件数：{len(files)}（按类型：{', '.join(f'{k}={v}' for k, v in sorted(by_ext.items()))}）",
        f"- 技术栈：{', '.join(tech_stacks) if tech_stacks else '未识别'}",
        f"- 识别后端接口数：{backend_apis_count} | 识别前端路由/权限视图数：{frontend_routes_count}",
    ]
    if controllers:
        lines += [f"\n## 接口 / 路由模块（共 {len(controllers)} 个）", *[f"- `{c}`" for c in controllers[:120]]]
    if pages:
        lines += [f"\n## 页面视图模块（共 {len(pages)} 个）", *[f"- `{p}`" for p in pages[:120]]]
    if docs:
        lines += [f"\n## 仓库内文档（共 {len(docs)} 个）", *[f"- `{d}`" for d in docs[:80]]]
    return "\n".join(lines)

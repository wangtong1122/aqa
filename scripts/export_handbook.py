"""将上手指南和数据字典合成一个本地 HTML。需安装 Mermaid CLI 的 mmdc。"""

import argparse
import base64
import re
import subprocess
import tempfile
from pathlib import Path

import markdown
from export_schema import render
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/half-day-guide.md"
OUTPUT = ROOT / "dist/aqa-handbook.html"


def diagram(match: re.Match, folder: Path, browser_config: Path | None) -> str:
    source = folder / "diagram.mmd"
    svg = source.with_suffix(".svg")
    theme = """---
config:
  theme: base
  themeVariables:
    primaryColor: "#ebf7f4"
    primaryTextColor: "#123145"
    primaryBorderColor: "#35867c"
    lineColor: "#567487"
    secondaryColor: "#eaf3fa"
    tertiaryColor: "#f7f9fb"
  flowchart:
    nodeSpacing: 20
    rankSpacing: 30
    padding: 10
---
"""
    source.write_text(theme + match.group(1), encoding="utf-8")
    command = ["mmdc", "-i", str(source), "-o", str(svg), "-w", "2200"]
    if browser_config:
        command.extend(["-p", str(browser_config)])
    subprocess.run(command, check=True)
    # 将视图宽度写入图像，放大时长图能以原始字号显示。
    markup = svg.read_text(encoding="utf-8")
    width = re.search(r'viewBox="[^ ]+ [^ ]+ ([\d.]+) ', markup)
    if width:
        markup = markup.replace('width="100%"', f'width="{width.group(1)}"', 1)
    # 导出后临时目录会被删除，将 SVG 嵌入页面，保证离线打开手册仍能查看图表。
    encoded = base64.b64encode(markup.encode()).decode("ascii")
    return (
        '<button class="diagram" type="button" title="放大查看">'
        f'<img alt="章节示意图" src="data:image/svg+xml;base64,{encoded}">'
        '<span>放大查看 ↗</span></button>'
    )


def to_html(text: str) -> str:
    return markdown.markdown(text, extensions=["fenced_code", "tables", "sane_lists"])


def export(browser_config: Path | None) -> None:
    guide = GUIDE.read_text(encoding="utf-8").replace("](database.md)", "](#schema)")
    with tempfile.TemporaryDirectory() as folder:
        guide = re.sub(
            r"^```mermaid\n(.*?)^```",
            lambda match: diagram(match, Path(folder), browser_config),
            guide,
            flags=re.MULTILINE | re.DOTALL,
        )
    intro, *chapters = re.split(r"^## ", guide, flags=re.MULTILINE)
    sections = []
    for number, chapter in enumerate(chapters, 1):
        title, body = chapter.split("\n", 1)
        sections.append({"id": f"part{number}", "title": title, "html": to_html(body)})

    # 保留数据字典原来的表名锚点，使索引与字段查询可共用。
    index, *tables = render().replace("](half-day-guide.md)", "](#top)").split("\n## ")
    schema = {}
    for table in tables:
        name, body = table.split("\n", 1)
        schema[name] = to_html(body)
    env = Environment(loader=FileSystemLoader(ROOT / "scripts/templates"), autoescape=select_autoescape())
    result = env.get_template("handbook.html").render(
        intro=to_html(intro), sections=sections, index=to_html(index), schema=schema
    )
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(result, encoding="utf-8")
    print(OUTPUT)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-config", type=Path, help="可选的 mmdc Puppeteer JSON 配置")
    export(parser.parse_args().browser_config)

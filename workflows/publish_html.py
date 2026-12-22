"""Build a single offline publishing copy from the reviewed edition."""

import base64
import hashlib
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import quote

from workflows.editorial import Series, article, article_filenames
from workflows.illustrated import Publication, arrange


def _media(path: Path, alt: str, label: str, names: dict[str, str]) -> str:
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return (
        f'<div class="media"><img alt="{escape(alt)}">'
        + f'<button data-png>复制{label}图片</button> '
        + f'<a class="asset" href="data:image/png;base64,{data}" download="{escape(names.get(path.name, path.name))}">'
        + f'↓ 下载{label} PNG</a></div>'
    )


def _marked_copy(pub: Publication, names: dict[str, str]) -> str:
    """Insert at Markdown block boundaries, leaving the approved source untouched."""
    lines = pub.body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for i in sorted(pub.figures, reverse=True):
        at = pub.blocks[i].end_line
        for figure in reversed(pub.figures[i]):
            filename = names.get(figure.path.name, figure.path.name)
            lines[at:at] = ["", f"![{figure.path.stem}]({quote(filename)})", ""]
    return base64.b64encode("\n".join(lines).encode()).decode("ascii")


def _segments(pub: Publication, names: dict[str, str]) -> str:
    result: list[str] = []
    start = 0
    number = 0
    position = 0
    for i in range(len(pub.blocks)):
        if i not in pub.figures and i != len(pub.blocks) - 1:
            continue
        number += 1
        section = "".join(b.html for b in pub.blocks[start:i + 1])
        start = i + 1
        result.append(
            f'<section><div class="row"><span>正文 · {number:02d}</span>'
            + f'<button data-copy="part-{number}">复制这部分</button></div>'
            + f'<div class="copy prose" id="part-{number}">{section}</div></section>'
        )
        for figure in pub.figures.get(i, []):
            position += 1
            key = f"caption-{position}"
            result.append(
                f'<figure id="chart-{position}"><div class="row"><span>在这里插入图 {position}</span>'
                + f'<button data-copy="{key}">复制图注</button></div>'
                + _media(figure.path, figure.title, "图表", names)
                + f'<figcaption class="copy" id="{key}"><p>{figure.caption}</p></figcaption></figure>'
            )
    return "".join(result)


def render_publish_html(texts: dict[str, str], assets: list[Path], charts: list[Series], *, title_names: bool = False) -> Path:
    pub = arrange(texts, assets, charts)
    stem, _ = article(texts)
    names = article_filenames(texts) if title_names else {}
    export_stem = names[stem + "-publish.html"].removesuffix(".html") if title_names else stem
    template = Path(__file__).with_name("publish.html").read_text(encoding="utf-8")
    script = template.split("<script>", 1)[1].split("</script>", 1)[0]
    checksum = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode("ascii")
    page = Template(template).substitute(
        checksum=checksum, title=escape(pub.title), cover=_media(assets[0], pub.title, "封面", names),
        body=_segments(pub, names),
        jumps="".join(f'<a href="#chart-{i}">图 {i}</a>' for i in range(1, len(charts) + 1)),
        copy_label="复制正文和图注" if charts else "复制正文",
        export=(
            f'<a class="export" download="{escape(export_stem)}-illustrated.md" '
            + f'href="data:text/markdown;charset=utf-8;base64,{_marked_copy(pub, names)}">下载带图位的 Markdown</a> '
            + "与本页下载的图表保存在同一文件夹即可预览。"
        ) if charts else "",
        hint=("复制全文后，在每条图注上方插入对应的 PNG。也可以按下方顺序分段复制。"
              if charts else "将正文粘贴到编辑器中，检查小标题、段落与链接。"),
    )
    path = assets[0].with_name(stem + "-publish.html")
    _ = path.write_text(page, encoding="utf-8")
    return path

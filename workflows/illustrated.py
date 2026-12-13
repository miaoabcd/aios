"""Typeset an approved article and its frozen artwork without fetching external assets."""

import base64
import os
import re
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from core.project_products import source_note
from workflows.editorial import Series, article, verify_series
from workflows.verification import RecoveryError

_STYLE = """
@page { size:A4; margin:18mm 21mm 20mm; }
body { margin:0; color:#172338; font:12pt/1.52 "Liberation Serif",serif;
       overflow-wrap:anywhere; orphans:3; widows:3 }
h1,h2,h3,h4,h5,h6 { font-family:"Liberation Sans",sans-serif;
       color:#132e4b; line-height:1.2; break-after:avoid; margin:1.25em 0 .45em }
h1 {font-size:22pt} h2 {font-size:17pt} h3 {font-size:13pt}
p {margin:0 0 .78em} a {color:#17597b; text-decoration:underline}
img {display:block; width:100%} header {margin:0 0 7mm; break-after:avoid}
figure {margin:6mm 0; break-inside:avoid}
p:has(+ figure) {break-after:avoid; break-inside:avoid}
figcaption, th {font: bold 10pt/1.4 "Liberation Sans",sans-serif}
figcaption {padding:3mm 0; border-bottom:1px solid #9fb5c4}
figcaption a {font-weight:normal}
blockquote {margin:1em; padding-left:1em; border-left:3px solid #6e93aa}
section {break-before:page; font-size:10.8pt}
section h1:first-child, section h2:first-child {margin-top:0}
table {width:100%; border-collapse:collapse; margin:1em 0; font-size:10pt}
td,th {padding:5pt; border-bottom:1px solid #b8c9db} tr {break-inside:avoid}
pre {white-space:pre-wrap} code {font-size:.88em}
"""


def _image(path: Path, alt: str) -> str:
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f'<img alt="{escape(alt)}" src="data:image/png;base64,{data}">'


def _blocks(text: str) -> list[tuple[str, str, str]]:
    # Only controller-generated raster images may enter the PDF.
    md = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    renderer = RendererHTML()
    blocks: list[tuple[str, str, str]] = []
    current: list[Token] = []
    for token in md.parse(text):
        for child in token.children or []:
            if child.type == "link_open" and not re.match(r"^https?://", str(child.attrGet("href")), re.IGNORECASE):
                _ = child.attrs.pop("href", None)
        current.append(token)
        if token.level == 0 and token.nesting <= 0:
            raw = "\n".join(t.content for t in current if t.type == "inline")
            blocks.append((current[0].tag, raw, renderer.render(current, md.options, {})))
            current = []
    return blocks


def _placement(blocks: list[tuple[str, str, str]], chart: Series) -> int:
    candidates = [(i, " ".join(text.split())) for i, (tag, text, _) in enumerate(blocks)
                  if tag in ("p", "table", "ul", "ol", "blockquote") and text]
    anchor = " ".join(chart.after_text.split())
    exact = [i for i, text in candidates if anchor and anchor in text]
    if len(exact) == 1:
        return exact[0]
    # Older reviewers supply no anchor. Prefer a comparison with matching
    # values and period labels, then the paragraph citing the source.
    scores: list[tuple[int, int]] = []
    values = {p.value for p in chart.points}
    for i, text in candidates:
        prose = re.sub(r"https?://[^\s)]+", "", text)
        normalized = re.sub(r"(?<=\d),(?=\d{3}\b)", "", prose)
        numbers = {float(m[0]) for m in re.finditer(r"(?<![\w.])-?\d+(?:\.\d+)?", normalized)}
        hits = len(numbers & values)
        labels = sum(p.label.casefold() in prose.casefold() for p in chart.points)
        cited = chart.source_url in text
        if cited or hits >= 2 or (labels >= 2 and hits):
            scores.append((hits * 3 + labels + int(cited) * 4, -i))
    return -max(scores)[1] if scores else len(blocks) - 1


def layout(texts: dict[str, str], assets: list[Path], charts: list[Series]) -> str:
    stem, title = article(texts)
    verify_series(charts, texts)
    body = next(v for k, v in texts.items() if not source_note(k))
    notes = [v for k, v in texts.items() if source_note(k)]
    expected = [stem + "-cover.png", *(f"{stem}-chart-{i+1}.png" for i in range(len(charts)))]
    if not notes or [p.name for p in assets] != expected:
        raise RecoveryError("Missing or unordered article assets")
    blocks = _blocks(body)
    if blocks and blocks[0][:2] == ("h1", title):
        _ = blocks.pop(0)  # The cover already typesets the approved title.
    if not blocks:
        raise RecoveryError("Cannot illustrate an empty article")
    parts = [html for _, _, html in blocks]
    for chart, path in zip(charts, assets[1:], strict=True):
        label = escape(chart.title) + " · " + escape(chart.unit)
        link = f'<a href="{escape(chart.source_url)}">{escape(urlsplit(chart.source_url).hostname or "")}</a>'
        parts[_placement(blocks, chart)] += (
            "<figure>" + _image(path, chart.title) + f"<figcaption>{label} · {link}</figcaption></figure>"
        )
    references = _blocks("\n\n".join(notes))
    chinese = bool(re.search(r"[\u4e00-\u9fff]", title))
    heading = "参考资料" if chinese else "Sources"
    if references and references[0][0] in ("h1", "h2"):
        if references[0][1] == title:
            _ = references.pop(0)
        else:
            heading = ""
    appendix = (f"<h2>{heading}</h2>" if heading else "") + "".join(h for _, _, h in references)
    return (
        '<!doctype html><meta charset="utf-8">'
        + '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'">'
        + f"<title>{escape(title)}</title><style>{_STYLE}</style><header>{_image(assets[0], title)}</header>"
        + "".join(parts) + f"<section>{appendix}</section>"
    )


def render_pdf(texts: dict[str, str], assets: list[Path], charts: list[Series]) -> Path:
    html = layout(texts, assets, charts)
    stem, _ = article(texts)
    path = assets[0].with_name(stem + ".pdf")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("AIOS_CHROMIUM"), timeout=20_000)
            try:
                page = browser.new_page(java_script_enabled=False, offline=True, service_workers="block")
                page.set_content(html, wait_until="load", timeout=20_000)
                pdf = page.pdf(
                    prefer_css_page_size=True, print_background=True, tagged=True,
                    display_header_footer=True, header_template="<span></span>",
                    footer_template='<div style="width:100%;text-align:center;font-size:10px;color:#506480">'
                                    + '<span class="pageNumber"></span> / <span class="totalPages"></span></div>',
                )
            finally:
                browser.close()
    except BrowserError as exc:
        raise RecoveryError("Cannot typeset article using the local Chromium installation") from exc
    _ = path.write_bytes(pdf)
    return path

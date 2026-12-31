"""Verified Markdown handoffs and raster artwork for reviewed publications."""

import hashlib
import math
import re
from operator import not_
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from PIL import Image, ImageDraw, ImageFont, PngImagePlugin
from pydantic import Field, model_validator

from core.attachments import attachment_bytes
from core.documents import Document, document, string_field
from core.project_products import source_note
from core.team_policy import PolicyModel
from workflows.verification import RecoveryError

Label = Annotated[str, Field(min_length=1, max_length=72, pattern=r"^[^\r\n]+$")]
Coordinate = Annotated[int, Field(ge=0, le=100)]
PALETTES = {
    "cobalt": ("#111D48", "#F8FAFF", "#8FDBFF", "#FFAB68"),
    "ochre": ("#F4E8C9", "#241F19", "#A44524", "#315955"),
    "forest": ("#12392F", "#FBF5DE", "#ACD87D", "#F1A38F"),
    "violet": ("#30203C", "#FFF2DE", "#D2B1F0", "#F5AF73"),
}


class PostDecision(PolicyModel):
    filename: str = Field(min_length=4, max_length=120)
    title: Label
    verdict: Literal["pass", "revise"]
    reason: str = Field(min_length=1, max_length=1500, pattern=r"\S")
    sources: str = Field(min_length=1, max_length=6000, pattern=r"\S")
    repair: Literal["author", "language"] | None = Field(default=None, exclude_if=not_)

    @model_validator(mode="after")
    def cited(self):
        if self.verdict == "pass" and not re.search(r"https://[^\s]+", self.sources):
            raise ValueError("An approved post requires a cited source note")
        return self


class Datum(PolicyModel):
    label: Annotated[str, Field(min_length=1, max_length=28)]
    value: Annotated[float, Field(strict=True, ge=-1e15, le=1e15, allow_inf_nan=False)]


class Series(PolicyModel):
    title: Label
    after_text: Annotated[str, Field(max_length=180)] = Field(default="", exclude_if=not_)
    unit: Annotated[str, Field(min_length=1, max_length=28)]
    source_url: Annotated[
        str, Field(min_length=9, max_length=1024, pattern=r"^https://[^\s]+$")
    ]
    points: list[Datum] = Field(min_length=2, max_length=8)

    @model_validator(mode="after")
    def valid_series(self):
        url = urlsplit(self.source_url)
        if (
            not url.hostname
            or url.username
            or url.password
            or len({p.label for p in self.points}) != len(self.points)
        ):
            raise ValueError("Expected a cited source and distinct chart labels")
        return self


class Point(PolicyModel):
    x: Coordinate
    y: Coordinate


class Shape(PolicyModel):
    color: Literal["ink", "accent", "highlight", "background"]
    kind: Literal["polygon", "line", "ellipse"]
    points: list[Point] = Field(min_length=2, max_length=24)

    @model_validator(mode="after")
    def geometry(self):
        if self.kind == "ellipse" and (
            len(self.points) != 2
            or self.points[0].x >= self.points[1].x
            or self.points[0].y >= self.points[1].y
        ):
            raise ValueError("Ellipse needs top-left and bottom-right points")
        if self.kind == "polygon" and len(self.points) < 3:
            raise ValueError("Polygon needs at least three points")
        return self


class ArtDirection(PolicyModel):
    palette: Literal["cobalt", "ochre", "forest", "violet"]
    composition: Literal["art-left", "art-right"]
    shapes: list[Shape] = Field(min_length=3, max_length=32)
    chart_styles: list[Literal["bar", "line"]] = Field(
        default_factory=list, max_length=3
    )


def draft_texts(root: Path, proof: Document) -> dict[str, str]:
    prefix = "deliverables/" + string_field(proof, "task_id") + "/"
    texts: dict[str, str] = {}
    remaining = 120_000
    for path, expected in document(proof["hashes"]).items():
        if path.startswith(prefix):
            name = path.removeprefix(prefix)
            if "/" in name or not name.endswith(".md"):
                raise RecoveryError(
                    "Editorial drafts must be finished Markdown documents"
                )
            data = attachment_bytes(root, path, remaining)
            if hashlib.sha256(data).hexdigest() != expected:
                raise RecoveryError("Draft changed before handoff")
            texts[name] = data.decode("utf-8")
            remaining -= len(data)
    if not texts or any(not body.strip() for body in texts.values()):
        raise RecoveryError("Empty editorial handoff")
    return texts


def article(texts: dict[str, str]) -> tuple[str, str]:
    names = [n for n in texts if not source_note(n)]
    if len(names) != 1:
        raise RecoveryError("A cover requires one article and its source note")
    title = next(
        (
            line[2:].strip()
            for line in texts[names[0]].splitlines()
            if line.startswith("# ")
        ),
        "",
    )
    if not 1 <= len(title) <= 180:
        raise RecoveryError(
            "The long article needs a Markdown heading of at most 180 characters"
        )
    return Path(names[0]).stem, title


def article_filenames(texts: dict[str, str]) -> dict[str, str]:
    """Name exports only. The original names remain part of the review evidence."""
    stem, title = article(texts)
    # Retain punctuation in readable form on desktop filesystems as well as Drive.
    safe = title.translate(str.maketrans('/\\:*?"<>|', '／＼：＊？”＜＞｜'))
    safe = "".join(c if c.isprintable() else " " for c in safe).strip(" .")
    safe = " ".join(safe.split()).encode()[:210].decode(errors="ignore").rstrip(" .")
    if not safe:
        safe = "Article-" + hashlib.sha256(title.encode()).hexdigest()[:12]
    names = {n: safe + (" - 来源.md" if source_note(n) else ".md") for n in texts}
    if len(set(names.values())) != len(names):
        raise RecoveryError("Expected one source note per article")
    names[stem + "-publish.html"] = safe + ".html"
    names[stem + ".pdf"] = safe + ".pdf"
    names[stem + "-cover.png"] = safe + " - 封面.png"
    for number in range(1, 4):
        names[f"{stem}-chart-{number}.png"] = f"{safe} - 图表 {number}.png"
    return names


def article_extras(texts: dict[str, str]) -> dict[str, bytes]:
    """Extract inert reader files only from explicitly marked blocks in the reviewed note."""
    notes = [text for name, text in texts.items() if source_note(name)]
    if len(notes) != 1:
        raise ValueError("Expected exactly one source note")
    note = notes[0]
    lines = note.split("\n")
    files: dict[str, bytes] = {}
    for block in MarkdownIt("commonmark").parse(note):
        if block.type != "fence" or not block.info.strip().startswith("attachment"):
            continue
        match = re.fullmatch(r"attachment ([a-z0-9][a-z0-9_-]{0,59}\.txt)", block.info.strip())
        if not match or block.level or not block.map or not re.fullmatch(
            re.escape(block.markup[0]) + "{" + str(len(block.markup)) + ",}", lines[block.map[1] - 1].strip()
        ):
            raise ValueError("Use a closed top-level fence labelled attachment example.txt")
        name = match.group(1)
        if name in files or len(files) >= 10 or not block.content.strip() or "\x00" in note:
            raise ValueError("Provide 1–10 distinct non-empty text attachments")
        files[name] = block.content.encode()
    if not files:
        raise ValueError("Include at least one attachment example.txt fence in the source note")
    return files


def verify_series(series: list[Series], texts: dict[str, str]) -> None:
    notes = "\n".join(body for name, body in texts.items() if source_note(name))
    for item in series:
        cited = (
            r"(?<![\w/])"
            + re.escape(item.source_url)
            + r"""(?=$|[\s<>"\)\]]|[.,;:](?:\s|$))"""
        )
        if not re.search(cited, notes):
            raise RecoveryError("Chart source missing from the reviewed source notes")


def _font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size=size
    )


def _heading(canvas: ImageDraw.ImageDraw, title: str, x: int, ink: str) -> None:
    for size in range(76, 19, -2):
        face = _font(size, bold=True)
        lines = [""]
        for word in title.split():
            candidate = (lines[-1] + " " + word).strip()
            if canvas.textlength(candidate, face) <= 750 or not lines[-1]:
                lines[-1] = candidate
            else:
                lines.append(word)
        height = len(lines) * int(size * 1.25)
        if (
            height <= 448
            and max(canvas.textlength(line, face) for line in lines) <= 750
        ):
            for i, line in enumerate(lines):
                canvas.text(
                    (x, (640 - height) // 2 + i * int(size * 1.25)),
                    line,
                    font=face,
                    fill=ink,
                )
            return
    raise ValueError("Article title cannot fit the cover")


def _caption(
    canvas: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    label: str,
    width: float,
    ink: str,
    size: int = 28,
    anchor: str = "la",
) -> None:
    for point_size in range(size, 9, -1):
        face = _font(point_size)
        if canvas.textlength(label, face) <= width:
            canvas.text(xy, label, font=face, fill=ink, anchor=anchor)
            return
    raise ValueError("Chart label cannot fit the available space")


def render_artwork(
    folder: Path, stem: str, title: str, design: ArtDirection, charts: list[Series]
) -> list[Path]:
    if len(design.chart_styles) != len(charts):
        raise ValueError("Every reviewed data series needs one chart style")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    bg, ink, accent, highlight = PALETTES[design.palette]
    colors = {"ink": ink, "accent": accent, "highlight": highlight, "background": bg}
    cover = Image.new("RGB", (1600, 640), bg)
    canvas = ImageDraw.Draw(cover)
    art_x, text_x = (870, 90) if design.composition == "art-right" else (70, 790)
    for shape in design.shapes:
        points = [(art_x + p.x * 6, 60 + p.y * 5.2) for p in shape.points]
        color = colors[shape.color]
        if shape.kind == "line":
            canvas.line(points, fill=color, width=8, joint="curve")
        elif shape.kind == "ellipse":
            canvas.ellipse(points, fill=color)
        else:
            canvas.polygon(points, fill=color)
    if len(cover.getcolors(16) or []) < 2:
        raise ValueError("The cover needs a visible illustration")
    _heading(canvas, title, text_x, ink)
    paths = [folder / (stem + "-cover.png")]
    cover.save(paths[0], format="PNG")
    for i, (series, style) in enumerate(
        zip(charts, design.chart_styles, strict=True), start=1
    ):
        graph = Image.new("RGB", (1600, 900), bg)
        draw = ImageDraw.Draw(graph)
        _caption(draw, (80, 45), series.title, 1440, ink, 52)
        _caption(draw, (80, 130), series.unit, 1440, ink)
        values = [p.value for p in series.points]
        lo, hi = min(0.0, *values), max(0.0, *values)
        span = hi - lo or 1.0
        zero = 675 + 432 * (lo / span)
        draw.line((95, zero, 1505, zero), fill=ink, width=2)
        spacing = 1380 / len(values)
        coords = [
            (110 + (j + 0.5) * spacing, 675 - 432 * ((p.value - lo) / span))
            for j, p in enumerate(series.points)
        ]
        if style == "line":
            draw.line(coords, fill=accent, width=7)
        for point, (x, y) in zip(series.points, coords, strict=True):
            if style == "bar":
                draw.rectangle(
                    (
                        x - spacing * 0.28,
                        min(y, zero),
                        x + spacing * 0.28,
                        max(y, zero),
                    ),
                    fill=accent,
                )
            else:
                draw.ellipse((x - 8, y - 8, x + 8, y + 8), fill=highlight)
            label = (
                str(int(point.value))
                if math.trunc(point.value) == point.value
                else str(point.value)
            )
            _caption(
                draw,
                (x, y - 20 if point.value >= 0 else y + 22),
                label,
                spacing - 8,
                ink,
                anchor="mm",
            )
            _caption(draw, (x, 755), point.label, spacing - 8, ink, anchor="mm")
        _caption(
            draw,
            (80, 825),
            "Source: " + str(urlsplit(series.source_url).hostname),
            1440,
            ink,
            23,
        )
        meta = PngImagePlugin.PngInfo()
        meta.add_itxt("Source", series.source_url)
        path = folder / f"{stem}-chart-{i}.png"
        graph.save(path, format="PNG", pnginfo=meta)
        paths.append(path)
    return paths

#!/usr/bin/env python3
"""Markdown outline -> 16:9 styled .pptx

Slide kinds are chosen from what the block contains rather than from a
directive the model has to remember: a table makes a table slide, a chart
fence makes a chart, an image makes a picture slide, a bare title makes a
section divider. See SKILL.md for the syntax.
"""
import csv
import io
import re
import sys
from pathlib import Path

try:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Emu, Inches, Pt
except ImportError:
    sys.exit("缺少 python-pptx。请在当前环境执行：pip install -r requirements-docs.txt")

MAX_BULLETS_WARN = 6
IMAGE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<src>[^)]+)\)")
INLINE_MD = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*")
FONT_MONO = "Consolas"
CHART_TYPES = {
    "bar": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "hbar": XL_CHART_TYPE.BAR_CLUSTERED,
    "line": XL_CHART_TYPE.LINE_MARKERS,
    "pie": XL_CHART_TYPE.PIE,
}

# 16:9 widescreen dimensions
SLIDE_W = Inches(13.333)
SLIDE_H = Inches(7.5)
MARGIN_X = Inches(0.8)
CONTENT_W = SLIDE_W - 2 * MARGIN_X
FOOTER_TOP = Inches(7.02)
CONTENT_BOTTOM = Inches(6.85)

# Clean modern executive palette
FONT_FAMILY = "Microsoft YaHei"
COLOR_DARK_BG = RGBColor(0x0F, 0x17, 0x2A)      # slate-900
COLOR_LIGHT_BG = RGBColor(0xF8, 0xFA, 0xFC)     # slate-50
COLOR_SURFACE = RGBColor(0xFF, 0xFF, 0xFF)      # white
COLOR_ACCENT = RGBColor(0x25, 0x63, 0xEB)       # blue-600
COLOR_ACCENT_SOFT = RGBColor(0x38, 0xBD, 0xF8)  # sky-400
COLOR_INK = RGBColor(0x1E, 0x29, 0x3B)          # slate-800
COLOR_MUTED = RGBColor(0x64, 0x74, 0x8B)        # slate-500
COLOR_LIGHT_TEXT = RGBColor(0xF8, 0xFA, 0xFC)
COLOR_SUBTITLE_DARK = RGBColor(0xCB, 0xD5, 0xE1)
COLOR_ROW_ALT = RGBColor(0xF1, 0xF5, 0xF9)

# Blank layout index in python-pptx's default template
L_BLANK = 6


def safe_path(raw: str, base: Path) -> Path:
    """Resolve a referenced asset, refusing anything outside the workspace."""
    target = (base / raw).resolve()
    if base.resolve() not in target.parents and target != base.resolve():
        raise SystemExit(f"素材路径越界，只能引用工作区内的文件：{raw}")
    if not target.is_file():
        raise SystemExit(f"找不到素材文件：{raw}")
    return target


def parse(markdown: str) -> list[dict]:
    """Split an outline into slide specs."""
    slides = []
    for block in re.split(r"^---\s*$", markdown, flags=re.M):
        block = block.strip()
        if not block:
            continue

        spec = {"title": "", "subtitle": "", "bullets": [], "notes": [],
                "images": [], "table": [], "chart": None}
        chart_kind, chart_rows, in_chart = "", [], False

        for raw in block.splitlines():
            line, stripped = raw.rstrip(), raw.strip()

            if stripped.startswith("```"):
                fence = stripped[3:].strip().split()
                if in_chart:
                    spec["chart"] = (chart_kind, chart_rows)
                    in_chart = False
                elif fence and fence[0] == "chart":
                    chart_kind = fence[1] if len(fence) > 1 else "bar"
                    chart_rows, in_chart = [], True
                continue
            if in_chart:
                if stripped:
                    chart_rows.append(stripped)
                continue

            if not stripped:
                continue
            if stripped.startswith("|") and stripped.endswith("|"):
                cells = [c.strip() for c in stripped.strip("|").split("|")]
                if not all(set(c) <= {"-", ":"} for c in cells if c):
                    spec["table"].append(cells)
                continue

            found = IMAGE.search(stripped)
            if found:
                spec["images"].append((found.group("src"), found.group("alt")))
                continue
            if stripped.startswith("## "):
                spec["subtitle"] = stripped[3:].strip()
            elif stripped.startswith("# "):
                spec["title"] = stripped[2:].strip()
            elif stripped.startswith("> "):
                spec["notes"].append(stripped[2:].strip())
            elif stripped.startswith("- "):
                indent = len(line) - len(line.lstrip())
                spec["bullets"].append((min(indent // 2, 2), stripped[2:].strip()))
            else:
                spec["bullets"].append((0, stripped))

        if in_chart:
            spec["chart"] = (chart_kind, chart_rows)
        if any((spec["title"], spec["bullets"], spec["images"], spec["table"], spec["chart"])):
            slides.append(spec)
    return slides


def _set_bg(slide, color: RGBColor) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = color


def _add_rect(slide, left, top, width, height, color: RGBColor):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, width, height)
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    shape.line.fill.background()
    return shape


def _style_run(run, *, size: int, bold: bool = False, color: RGBColor = COLOR_INK, font_name: str = FONT_FAMILY) -> None:
    run.font.name = font_name
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color


def _add_rich_runs(
    para,
    text: str,
    *,
    size: int,
    bold: bool = False,
    color: RGBColor = COLOR_INK,
    code_color: RGBColor = COLOR_ACCENT,
) -> None:
    """Render inline Markdown (`code` and **bold**) as native styled PowerPoint runs."""
    pos = 0
    for match in INLINE_MD.finditer(text):
        if match.start() > pos:
            r = para.add_run()
            r.text = text[pos:match.start()]
            _style_run(r, size=size, bold=bold, color=color)
        code_text, bold_text = match.group(1), match.group(2)
        r = para.add_run()
        if code_text is not None:
            r.text = code_text
            _style_run(r, size=max(10, size - 1), bold=bold, color=code_color, font_name=FONT_MONO)
        else:
            r.text = bold_text
            _style_run(r, size=size, bold=True, color=color)
        pos = match.end()
    if pos < len(text) or pos == 0:
        r = para.add_run()
        r.text = text[pos:]
        _style_run(r, size=size, bold=bold, color=color)


def _add_footer(slide, page_num: int, total: int, *, dark: bool = False) -> None:
    box = slide.shapes.add_textbox(SLIDE_W - Inches(1.8), FOOTER_TOP, Inches(1.1), Inches(0.3))
    box.name = "polyme_footer"
    para = box.text_frame.paragraphs[0]
    para.alignment = PP_ALIGN.RIGHT
    run = para.add_run()
    run.text = f"{page_num} / {total}"
    _style_run(run, size=10, color=COLOR_SUBTITLE_DARK if dark else COLOR_MUTED)


def _add_header(slide, title: str, subtitle: str = "") -> Emu:
    _set_bg(slide, COLOR_LIGHT_BG)
    _add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(0.08), COLOR_ACCENT)
    _add_rect(slide, MARGIN_X, Inches(0.55), Inches(0.08), Inches(0.52), COLOR_ACCENT)

    box = slide.shapes.add_textbox(MARGIN_X + Inches(0.22), Inches(0.48), CONTENT_W - Inches(0.22), Inches(0.68))
    box.name = "polyme_title"
    frame = box.text_frame
    frame.word_wrap = True
    para = frame.paragraphs[0]
    run = para.add_run()
    run.text = title or "（无标题）"
    _style_run(run, size=26, bold=True, color=COLOR_INK)

    if subtitle:
        sub_box = slide.shapes.add_textbox(MARGIN_X + Inches(0.22), Inches(1.12), CONTENT_W - Inches(0.22), Inches(0.36))
        sub_frame = sub_box.text_frame
        sub_frame.word_wrap = True
        sub_p = sub_frame.paragraphs[0]
        sub_r = sub_p.add_run()
        sub_r.text = subtitle
        _style_run(sub_r, size=13, color=COLOR_MUTED)
        return Inches(1.62)
    return Inches(1.38)


def _render_cover(slide, title: str, subtitle: str, *, is_section: bool) -> None:
    _set_bg(slide, COLOR_DARK_BG)
    _add_rect(slide, Inches(0), Inches(0), Inches(0.22), SLIDE_H, COLOR_ACCENT)
    bar_top = Inches(2.25) if not is_section else Inches(2.65)
    _add_rect(slide, Inches(1.1), bar_top, Inches(1.1), Inches(0.08), COLOR_ACCENT_SOFT)

    tbox = slide.shapes.add_textbox(Inches(1.1), bar_top + Inches(0.25), Inches(10.8), Inches(1.8))
    tbox.name = "polyme_title"
    tf = tbox.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    r = p.add_run()
    r.text = title or "（无标题）"
    _style_run(r, size=40 if not is_section else 34, bold=True, color=COLOR_LIGHT_TEXT)

    if subtitle:
        sbox = slide.shapes.add_textbox(Inches(1.1), bar_top + Inches(1.85), Inches(10.5), Inches(1.0))
        sf = sbox.text_frame
        sf.word_wrap = True
        sp = sf.paragraphs[0]
        sr = sp.add_run()
        sr.text = subtitle
        _style_run(sr, size=19, color=COLOR_SUBTITLE_DARK)


def add_bullets(slide, bullets: list[tuple[int, str]], top: Emu, height: Emu, *, compact: bool = False) -> None:
    card = _add_rect(slide, MARGIN_X, top, CONTENT_W, height, COLOR_SURFACE)
    card.line.color.rgb = RGBColor(0xE2, 0xE8, 0xF0)
    card.line.width = Pt(1)

    pad_x, pad_y = Inches(0.35), Inches(0.24 if not compact else 0.16)
    box = slide.shapes.add_textbox(MARGIN_X + pad_x, top + pad_y, CONTENT_W - 2 * pad_x, height - 2 * pad_y)
    frame = box.text_frame
    frame.word_wrap = True
    for i, (level, text) in enumerate(bullets):
        para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
        para.level = level
        para.space_after = Pt(8 if not compact else 4)
        prefix = "▸ " if level == 0 else ("• " if level == 1 else "– ")
        base_size = 15 if compact else 19
        size = max(12, base_size - 2 * level)
        is_bold = level == 0 and not compact and len(bullets) <= 5
        color = COLOR_INK if level == 0 else COLOR_MUTED
        lead = para.add_run()
        lead.text = prefix
        _style_run(lead, size=size, bold=is_bold, color=COLOR_ACCENT if level == 0 else COLOR_MUTED)
        _add_rich_runs(para, text, size=size, bold=is_bold, color=color)


def add_table(slide, rows: list[list[str]], top: Emu, max_height: Emu) -> None:
    cols = max(len(r) for r in rows)
    row_h = min(Inches(0.48), int(max_height / max(len(rows), 1)))
    total_h = Emu(row_h * len(rows))
    shape = slide.shapes.add_table(len(rows), cols, MARGIN_X, top, CONTENT_W, total_h)
    for r, row in enumerate(rows):
        for c in range(cols):
            cell = shape.table.cell(r, c)
            cell.fill.solid()
            if r == 0:
                cell.fill.fore_color.rgb = COLOR_ACCENT
            else:
                cell.fill.fore_color.rgb = COLOR_SURFACE if r % 2 == 1 else COLOR_ROW_ALT
            cell_text = row[c] if c < len(row) else ""
            cell.text = ""
            para = cell.text_frame.paragraphs[0]
            _add_rich_runs(
                para,
                cell_text,
                size=13 if len(rows) > 7 else 14,
                bold=(r == 0),
                color=COLOR_LIGHT_TEXT if r == 0 else COLOR_INK,
                code_color=COLOR_LIGHT_TEXT if r == 0 else COLOR_ACCENT,
            )


def add_chart(slide, kind: str, rows: list[str], top: Emu, max_height: Emu) -> None:
    reader = list(csv.reader(io.StringIO("\n".join(rows))))
    if len(reader) < 2:
        raise SystemExit("chart 数据至少要有表头和一行数据")
    header, body = reader[0], reader[1:]

    data = CategoryChartData()
    data.categories = [r[0] for r in body]
    for col in range(1, len(header)):
        values = []
        for r in body:
            try:
                values.append(float(r[col]) if col < len(r) and r[col] else None)
            except ValueError:
                raise SystemExit(f"chart 数据里 {r[col]!r} 不是数字")
        data.add_series(header[col], values)

    chart_h = max(Inches(2.4), min(Inches(5.0), max_height))
    frame = slide.shapes.add_chart(
        CHART_TYPES.get(kind, XL_CHART_TYPE.COLUMN_CLUSTERED),
        MARGIN_X, top, CONTENT_W, chart_h, data)
    chart = frame.chart
    if len(header) > 2 or kind == "pie":
        chart.has_legend = True
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False


def add_images(slide, images: list[tuple[str, str]], base: Path, top: Emu, max_height: Emu) -> None:
    """Lay pictures out in a row, respecting both width and height bounds."""
    from PIL import Image as PILImage

    gap = Inches(0.35)
    usable_w = CONTENT_W - gap * (len(images) - 1)
    slot_w = int(usable_w / len(images))
    slot_h = int(max(Inches(1.5), max_height))

    for i, (src, _alt) in enumerate(images):
        path = safe_path(src, base)
        with PILImage.open(path) as img:
            iw, ih = img.size
        scale = min(slot_w / max(iw, 1), slot_h / max(ih, 1))
        draw_w = int(iw * scale)
        draw_h = int(ih * scale)
        left = MARGIN_X + i * (slot_w + gap) + (slot_w - draw_w) // 2
        pic_top = top + (slot_h - draw_h) // 2
        slide.shapes.add_picture(str(path), left, pic_top, width=draw_w, height=draw_h)


def build(slides: list[dict], out_path: Path, base: Path) -> tuple[int, list[str]]:
    prs = Presentation()
    prs.slide_width = SLIDE_W
    prs.slide_height = SLIDE_H
    warnings: list[str] = []
    total = len(slides)

    for index, spec in enumerate(slides):
        has_body = any((spec["bullets"], spec["table"], spec["chart"], spec["images"]))
        slide = prs.slides.add_slide(prs.slide_layouts[L_BLANK])

        if not has_body:
            _render_cover(slide, spec["title"], spec["subtitle"], is_section=(index > 0))
            _add_footer(slide, index + 1, total, dark=True)
        else:
            top = _add_header(slide, spec["title"], spec["subtitle"])
            has_visual = bool(spec["table"] or spec["chart"] or spec["images"])

            if spec["bullets"] and not has_visual:
                add_bullets(slide, spec["bullets"], top, Emu(CONTENT_BOTTOM - top), compact=False)
                if len(spec["bullets"]) > MAX_BULLETS_WARN:
                    warnings.append(
                        f"第 {index + 1} 页有 {len(spec['bullets'])} 条要点，"
                        f"超过建议的 {MAX_BULLETS_WARN} 条，考虑拆页"
                    )
            else:
                if spec["bullets"]:
                    bullet_h = min(Inches(1.85), Emu(Inches(0.36 * len(spec["bullets"]) + 0.42)))
                    add_bullets(slide, spec["bullets"], top, bullet_h, compact=True)
                    top = Emu(top + bullet_h + Inches(0.22))
                remaining = Emu(max(Inches(2.0), CONTENT_BOTTOM - top))
                if spec["table"]:
                    add_table(slide, spec["table"], top, remaining)
                elif spec["chart"]:
                    add_chart(slide, spec["chart"][0], spec["chart"][1], top, remaining)
                elif spec["images"]:
                    add_images(slide, spec["images"], base, top, remaining)
            _add_footer(slide, index + 1, total, dark=False)

        if spec["notes"]:
            slide.notes_slide.notes_text_frame.text = "\n".join(spec["notes"])

    prs.save(out_path)
    return total, warnings


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit("用法: build_deck.py <大纲.md> <输出.pptx>")
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    if not source.is_file():
        sys.exit(f"找不到大纲文件：{source}")

    slides = parse(source.read_text(encoding="utf-8"))
    if not slides:
        sys.exit("大纲里没有解析出任何幻灯片，检查是否用 --- 分页、用 # 写页标题")

    count, warnings = build(slides, target, Path.cwd())
    for w in warnings:
        print(f"提示：{w}", file=sys.stderr)
    print(f"已生成 {target}，共 {count} 页")


if __name__ == "__main__":
    main()

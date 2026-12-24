"""Multi-format document exporter (.md, .html, .docx, .pptx, .pdf) with default & custom template support.

All exported files are written strictly under `<workspace_root>/exports/` (sandboxed).
When `template_path` is omitted:
- `.docx` automatically uses `templates/reference.docx` (A4, Microsoft YaHei/Calibri, header/footer)
- `.pptx` automatically uses `templates/slides_master.pptx` (16:9 widescreen, clean editorial palette)
Optional libraries (`python-docx`, `python-pptx`, `reportlab`) are lazily imported so the
core package remains zero-dependency while unlocking rich Office/PDF export when installed.
"""

from __future__ import annotations

from dataclasses import dataclass
import html as html_lib
import json
from pathlib import Path
import re
import sys
from typing import Any
import urllib.parse


SUPPORTED_EXPORT_FORMATS: frozenset[str] = frozenset({"md", "html", "docx", "pptx", "pdf"})
_SAFE_URL_SCHEMES: frozenset[str] = frozenset({"", "http", "https", "mailto"})

INLINE_TOKEN_RE = re.compile(
    r"(\*\*[^*]+?\*\*|`[^`]+?`|\[[^\]]+?\]\([^)]+?\)|(?<!\*)\*[^*\s][^*]*?\*(?!\*))"
)


def parse_inline_spans(text: str) -> list[tuple[str, str, str]]:
    """Parse inline Markdown into (kind, text, url) tuples: text | bold | italic | code | link."""
    spans: list[tuple[str, str, str]] = []
    pos = 0
    for m in INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            spans.append(("text", text[pos : m.start()], ""))
        tok = m.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            spans.append(("bold", tok[2:-2], ""))
        elif tok.startswith("`") and tok.endswith("`"):
            spans.append(("code", tok[1:-1], ""))
        elif tok.startswith("[") and "](" in tok and tok.endswith(")"):
            label, url = tok[1:-1].split("](", 1)
            spans.append(("link", label, url))
        elif tok.startswith("*") and tok.endswith("*"):
            spans.append(("italic", tok[1:-1], ""))
        else:
            spans.append(("text", tok, ""))
        pos = m.end()
    if pos < len(text):
        spans.append(("text", text[pos:], ""))
    return spans or [("text", text, "")]


def _is_safe_url(url: str) -> bool:
    stripped = url.strip()
    if not stripped:
        return False
    # Reject control characters that browsers may strip before parsing scheme
    if any(ord(ch) < 0x20 for ch in stripped):
        return False
    scheme = urllib.parse.urlsplit(stripped).scheme.lower()
    return scheme in _SAFE_URL_SCHEMES


def _inline_to_html(text: str) -> str:
    out: list[str] = []
    for kind, content, url in parse_inline_spans(text):
        esc = html_lib.escape(content)
        if kind == "bold":
            out.append(f"<strong>{esc}</strong>")
        elif kind == "italic":
            out.append(f"<em>{esc}</em>")
        elif kind == "code":
            out.append(f"<code>{esc}</code>")
        elif kind == "link":
            if _is_safe_url(url):
                out.append(f'<a href="{html_lib.escape(url.strip(), quote=True)}">{esc}</a>')
            else:
                out.append(esc)
        else:
            out.append(esc)
    return "".join(out)


def _inline_to_reportlab(text: str) -> str:
    out: list[str] = []
    for kind, content, _url in parse_inline_spans(text):
        esc = html_lib.escape(content)
        if kind == "bold":
            out.append(f"<b>{esc}</b>")
        elif kind == "italic":
            out.append(f"<i>{esc}</i>")
        elif kind == "code":
            out.append(f'<font name="Courier">{esc}</font>')
        elif kind == "link":
            out.append(f"<u>{esc}</u>")
        else:
            out.append(esc)
    return "".join(out)


def default_templates_dir() -> Path:
    """Locate bundled `templates/` directory (frozen bundle, repo root, sys.prefix share dir, or cwd fallback)."""
    from pkm_agent._packaging import frozen_bundle_dir, is_frozen

    candidates: list[Path] = []
    bundle_dir = frozen_bundle_dir()
    if bundle_dir is not None:
        candidates.append(bundle_dir / "templates")
    if is_frozen():
        candidates.append(Path(sys.executable).resolve().parent / "templates")
    candidates.extend(
        [
            Path(__file__).resolve().parents[3] / "templates",
            Path(sys.prefix) / "share" / "pkm-agent" / "templates",
            Path("templates").resolve(),
        ]
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return Path("templates").resolve()


def resolve_default_template(fmt: str) -> Path | None:
    """Return default template path for docx/pptx if bundled under templates/."""
    tpl_dir = default_templates_dir()
    mapping = {
        "docx": tpl_dir / "reference.docx",
        "pptx": tpl_dir / "slides_master.pptx",
    }
    cand = mapping.get(fmt)
    return cand if (cand is not None and cand.is_file()) else None


@dataclass(slots=True)
class MarkdownBlock:
    kind: str  # heading | paragraph | bullet | ordered | code | table | hr
    text: str = ""
    level: int = 0
    items: list[str] | None = None
    rows: list[list[str]] | None = None


def parse_markdown_blocks(md_text: str) -> list[MarkdownBlock]:
    """Parse Markdown into structured blocks for HTML/DOCX/PPTX/PDF rendering."""
    blocks: list[MarkdownBlock] = []
    lines = md_text.splitlines()
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append(MarkdownBlock(kind="code", text="\n".join(code_lines)))
            continue

        # Horizontal rule
        if re.match(r"^([-*_])\1{2,}\s*$", stripped):
            blocks.append(MarkdownBlock(kind="hr"))
            i += 1
            continue

        # Heading
        hm = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if hm:
            blocks.append(MarkdownBlock(kind="heading", level=len(hm.group(1)), text=hm.group(2).strip()))
            i += 1
            continue

        # Markdown pipe table
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\|[\s:|-]+\|?\s*$", lines[i + 1].strip()):
            table_rows: list[list[str]] = []
            header_cells = [c.strip() for c in stripped.strip("|").split("|")]
            table_rows.append(header_cells)
            i += 2
            while i < n and lines[i].strip().startswith("|"):
                row_cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                table_rows.append(row_cells)
                i += 1
            blocks.append(MarkdownBlock(kind="table", rows=table_rows))
            continue

        # Bullet list
        if re.match(r"^[-*+]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*+]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*+]\s+", "", lines[i]).strip())
                i += 1
            blocks.append(MarkdownBlock(kind="bullet", items=items))
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                items.append(re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip())
                i += 1
            blocks.append(MarkdownBlock(kind="ordered", items=items))
            continue

        # Paragraph
        para_lines = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (
                not nxt
                or nxt.startswith("```")
                or re.match(r"^#{1,6}\s+", nxt)
                or re.match(r"^[-*+]\s+", nxt)
                or re.match(r"^\d+\.\s+", nxt)
                or re.match(r"^([-*_])\1{2,}\s*$", nxt)
                or nxt.startswith("|")
            ):
                break
            para_lines.append(nxt)
            i += 1
        blocks.append(MarkdownBlock(kind="paragraph", text=" ".join(para_lines)))

    return blocks


def _export_html(blocks: list[MarkdownBlock], target: Path, title: str) -> str:
    parts = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        f"<title>{html_lib.escape(title)}</title>",
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;"
        "max-width:820px;margin:40px auto;padding:0 24px;line-height:1.7;color:#1f2937;}"
        "h1,h2,h3{color:#0f172a;margin-top:1.5em;}"
        "code{background:#f3f4f6;padding:2px 5px;border-radius:4px;font-size:0.92em;}"
        "pre{background:#f3f4f6;padding:14px;border-radius:8px;overflow:auto;font-size:13px;}"
        "pre code{background:transparent;padding:0;}"
        "table{border-collapse:collapse;width:100%;margin:16px 0;}"
        "th,td{border:1px solid #d1d5db;padding:8px 12px;text-align:left;}"
        "th{background:#eff6ff;color:#1e3a8a;}"
        "</style></head><body>",
    ]
    for b in blocks:
        if b.kind == "heading":
            lvl = min(max(b.level, 1), 6)
            parts.append(f"<h{lvl}>{_inline_to_html(b.text)}</h{lvl}>")
        elif b.kind == "paragraph":
            parts.append(f"<p>{_inline_to_html(b.text)}</p>")
        elif b.kind == "bullet":
            lis = "".join(f"<li>{_inline_to_html(it)}</li>" for it in (b.items or []))
            parts.append(f"<ul>{lis}</ul>")
        elif b.kind == "ordered":
            lis = "".join(f"<li>{_inline_to_html(it)}</li>" for it in (b.items or []))
            parts.append(f"<ol>{lis}</ol>")
        elif b.kind == "code":
            parts.append(f"<pre><code>{html_lib.escape(b.text)}</code></pre>")
        elif b.kind == "hr":
            parts.append("<hr>")
        elif b.kind == "table" and b.rows:
            thead = "".join(f"<th>{_inline_to_html(c)}</th>" for c in b.rows[0])
            tbody = "".join(
                "<tr>" + "".join(f"<td>{_inline_to_html(c)}</td>" for c in row) + "</tr>"
                for row in b.rows[1:]
            )
            parts.append(f"<table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table>")
    parts.append("</body></html>")
    target.write_text("\n".join(parts), encoding="utf-8")
    return "stdlib-html"


def _add_docx_inline_runs(para: Any, text: str, pt_cls: Any, rgb_cls: Any) -> None:
    for kind, content, url in parse_inline_spans(text):
        if kind == "bold":
            r = para.add_run(content)
            r.bold = True
        elif kind == "italic":
            r = para.add_run(content)
            r.italic = True
        elif kind == "code":
            r = para.add_run(content)
            r.font.name = "Courier New"
            r.font.size = pt_cls(9.5)
            r.font.color.rgb = rgb_cls(0x1E, 0x3A, 0x8A)
        elif kind == "link":
            r = para.add_run(content)
            r.font.color.rgb = rgb_cls(0x1D, 0x4E, 0xD8)
            r.underline = True
            if url and url != content:
                para.add_run(f" ({url})")
        else:
            para.add_run(content)


def _export_docx(blocks: list[MarkdownBlock], target: Path, title: str, template_path: Path | None) -> str:
    try:
        import docx  # type: ignore[import-not-found]
        from docx.oxml import parse_xml  # type: ignore[import-not-found]
        from docx.oxml.ns import nsdecls  # type: ignore[import-not-found]
        from docx.shared import Pt, RGBColor  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("导出 .docx 需要 python-docx，请运行: pip install 'pkm-agent[docs]'") from exc

    doc = docx.Document(str(template_path)) if (template_path and template_path.is_file()) else docx.Document()
    doc.core_properties.title = title

    for b in blocks:
        if b.kind == "heading":
            clean_heading = "".join(c for _, c, _ in parse_inline_spans(b.text))
            doc.add_heading(clean_heading, level=min(max(b.level, 1), 4))
        elif b.kind == "paragraph":
            p = doc.add_paragraph()
            _add_docx_inline_runs(p, b.text, Pt, RGBColor)
        elif b.kind == "bullet":
            for it in b.items or []:
                try:
                    p = doc.add_paragraph(style="List Bullet")
                    _add_docx_inline_runs(p, it, Pt, RGBColor)
                except KeyError:
                    p = doc.add_paragraph()
                    p.add_run("• ")
                    _add_docx_inline_runs(p, it, Pt, RGBColor)
        elif b.kind == "ordered":
            for idx, it in enumerate(b.items or [], start=1):
                try:
                    p = doc.add_paragraph(style="List Number")
                    _add_docx_inline_runs(p, it, Pt, RGBColor)
                except KeyError:
                    p = doc.add_paragraph()
                    p.add_run(f"{idx}. ")
                    _add_docx_inline_runs(p, it, Pt, RGBColor)
        elif b.kind == "code":
            p = doc.add_paragraph()
            run = p.add_run(b.text)
            run.font.name = "Courier New"
            run.font.size = Pt(9.5)
            run.font.color.rgb = RGBColor(0x1E, 0x29, 0x3B)
        elif b.kind == "table" and b.rows:
            col_n = max(len(r) for r in b.rows)
            tbl = doc.add_table(rows=len(b.rows), cols=col_n)
            try:
                tbl.style = "Table Grid"
            except KeyError:
                pass
            for r_idx, row in enumerate(b.rows):
                for c_idx in range(col_n):
                    cell = tbl.cell(r_idx, c_idx)
                    cell_text = row[c_idx] if c_idx < len(row) else ""
                    cell.text = ""
                    p = cell.paragraphs[0]
                    _add_docx_inline_runs(p, cell_text, Pt, RGBColor)
                    if r_idx == 0:
                        shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="EFF6FF"/>')
                        cell._tc.get_or_add_tcPr().append(shading)
                        for run in p.runs:
                            run.bold = True
                            run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)

    doc.save(str(target))
    return "python-docx"


def _add_pptx_inline_runs(para: Any, text: str, pt_cls: Any, rgb_cls: Any, base_size: int = 18) -> None:
    for kind, content, _url in parse_inline_spans(text):
        r = para.add_run()
        r.text = content
        r.font.size = pt_cls(base_size)
        if kind == "bold":
            r.font.bold = True
            r.font.color.rgb = rgb_cls(0x0F, 0x17, 0x2A)
        elif kind == "italic":
            r.font.italic = True
            r.font.color.rgb = rgb_cls(0x33, 0x41, 0x55)
        elif kind == "code":
            r.font.name = "Courier New"
            r.font.size = pt_cls(max(12, base_size - 2))
            r.font.color.rgb = rgb_cls(0x1D, 0x4E, 0xD8)
        elif kind == "link":
            r.font.color.rgb = rgb_cls(0x1D, 0x4E, 0xD8)
        else:
            r.font.color.rgb = rgb_cls(0x33, 0x41, 0x55)


def _export_pptx(blocks: list[MarkdownBlock], target: Path, title: str, template_path: Path | None) -> str:
    try:
        import pptx  # type: ignore[import-not-found]
        from pptx.dml.color import RGBColor  # type: ignore[import-not-found]
        from pptx.enum.shapes import MSO_SHAPE  # type: ignore[import-not-found]
        from pptx.util import Inches, Pt  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("导出 .pptx 需要 python-pptx，请运行: pip install 'pkm-agent[docs]'") from exc

    prs = pptx.Presentation(str(template_path)) if (template_path and template_path.is_file()) else pptx.Presentation()
    prs.core_properties.title = title
    slide_w = prs.slide_width

    # Cover slide (dark navy theme for visual contrast)
    title_layout = prs.slide_layouts[0]
    cover = prs.slides.add_slide(title_layout)
    cbg = cover.background.fill
    cbg.solid()
    cbg.fore_color.rgb = RGBColor(0x0F, 0x17, 0x2A)
    accent = cover.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.9), Inches(1.85), Inches(1.4), Inches(0.08))
    accent.fill.solid()
    accent.fill.fore_color.rgb = RGBColor(0x38, 0xBD, 0xF8)
    accent.line.fill.background()

    if cover.shapes.title:
        cover.shapes.title.text = title
        for p in cover.shapes.title.text_frame.paragraphs:
            p.font.bold = True
            p.font.size = Pt(36)
            p.font.color.rgb = RGBColor(0xF8, 0xFA, 0xFC)
    if len(cover.placeholders) > 1 and cover.placeholders[1].has_text_frame:
        cover.placeholders[1].text = "pkm-agent · 个人知识库自动生成"
        for p in cover.placeholders[1].text_frame.paragraphs:
            p.font.size = Pt(16)
            p.font.color.rgb = RGBColor(0x94, 0xA3, 0xB8)

    # Split content slides by H1/H2/HR; paginate long bullet lists, code blocks, and tables
    max_points_per_slide = 6
    max_table_data_rows = 7  # +1 header row = 8 rows per slide
    max_code_chunk_chars = 400
    slides_spec: list[dict[str, Any]] = []
    cur_title = title
    cur_points: list[str] = []

    def _flush_points() -> None:
        nonlocal cur_points
        if not cur_points:
            return
        for chunk_idx in range(0, len(cur_points), max_points_per_slide):
            chunk = cur_points[chunk_idx : chunk_idx + max_points_per_slide]
            st = cur_title if chunk_idx == 0 else f"{cur_title}（续）"
            slides_spec.append({"title": st, "points": chunk, "table": None})
        cur_points = []

    for b in blocks:
        if b.kind == "heading" and b.level <= 2:
            _flush_points()
            cur_title = "".join(c for _, c, _ in parse_inline_spans(b.text))
        elif b.kind == "hr":
            _flush_points()
        elif b.kind == "table" and b.rows:
            _flush_points()
            header_row = b.rows[0]
            data_rows = b.rows[1:]
            if not data_rows:
                slides_spec.append({"title": cur_title, "points": [], "table": [header_row]})
            else:
                for start in range(0, len(data_rows), max_table_data_rows):
                    page_rows = [header_row, *data_rows[start : start + max_table_data_rows]]
                    st = cur_title if start == 0 else f"{cur_title}（续）"
                    slides_spec.append({"title": st, "points": [], "table": page_rows})
        elif b.kind == "heading":
            cur_points.append(f"**{b.text}**")
        elif b.kind == "paragraph":
            cur_points.append(b.text)
        elif b.kind in {"bullet", "ordered"}:
            cur_points.extend(b.items or [])
        elif b.kind == "code":
            code_text = b.text
            for c_start in range(0, max(1, len(code_text)), max_code_chunk_chars):
                chunk = code_text[c_start : c_start + max_code_chunk_chars]
                if chunk:
                    cur_points.append(f"`{chunk}`")
    _flush_points()

    content_layout = prs.slide_layouts[1] if len(prs.slide_layouts) > 1 else prs.slide_layouts[0]
    for s_idx, spec in enumerate(slides_spec, start=2):
        slide = prs.slides.add_slide(content_layout)
        top_bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), slide_w, Inches(0.1))
        top_bar.fill.solid()
        top_bar.fill.fore_color.rgb = RGBColor(0x1D, 0x4E, 0xD8)
        top_bar.line.fill.background()

        if slide.shapes.title:
            slide.shapes.title.text = spec["title"]
            for p in slide.shapes.title.text_frame.paragraphs:
                p.font.bold = True
                p.font.size = Pt(26)
                p.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)

        body_placeholder = slide.placeholders[1] if len(slide.placeholders) > 1 else None
        if spec["table"]:
            if body_placeholder is not None:
                body_placeholder.text = ""
            rows = spec["table"]
            col_n = max(len(r) for r in rows)
            tbl_shape = slide.shapes.add_table(
                len(rows), col_n, Inches(0.75), Inches(1.75), Inches(11.8), Inches(min(4.8, 0.65 * len(rows)))
            )
            tbl = tbl_shape.table
            for r_idx, row in enumerate(rows):
                for c_idx in range(col_n):
                    cell = tbl.cell(r_idx, c_idx)
                    cell_text = row[c_idx] if c_idx < len(row) else ""
                    cell.text = ""
                    p = cell.text_frame.paragraphs[0]
                    _add_pptx_inline_runs(p, cell_text, Pt, RGBColor, base_size=14)
                    cell.fill.solid()
                    if r_idx == 0:
                        cell.fill.fore_color.rgb = RGBColor(0x1E, 0x3A, 0x8A)
                        for run in p.runs:
                            run.font.bold = True
                            run.font.color.rgb = RGBColor(0xF8, 0xFA, 0xFC)
                    elif r_idx % 2 == 1:
                        cell.fill.fore_color.rgb = RGBColor(0xF8, 0xFA, 0xFC)
                    else:
                        cell.fill.fore_color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        elif body_placeholder is not None and body_placeholder.has_text_frame:
            tf = body_placeholder.text_frame
            tf.clear()
            for idx, pt_text in enumerate(spec["points"]):
                p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
                _add_pptx_inline_runs(p, pt_text, Pt, RGBColor, base_size=18)
                p.space_after = Pt(10)

        footer = slide.shapes.add_textbox(Inches(0.75), Inches(6.95), Inches(11.8), Inches(0.3))
        fp = footer.text_frame.paragraphs[0]
        fp.text = f"pkm-agent · Slide {s_idx}"
        fp.font.size = Pt(10)
        fp.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    prs.save(str(target))
    return "python-pptx"


def _register_pdf_font() -> str:
    """Register a CJK-capable font for ReportLab (CIDFont STSong-Light is built-in)."""
    from reportlab.pdfbase import pdfmetrics  # type: ignore[import-not-found]
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont  # type: ignore[import-not-found]

    font_name = "STSong-Light"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(font_name))
    return font_name


def _export_pdf(blocks: list[MarkdownBlock], target: Path, title: str) -> str:
    try:
        from reportlab.lib import colors  # type: ignore[import-not-found]
        from reportlab.lib.pagesizes import A4  # type: ignore[import-not-found]
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # type: ignore[import-not-found]
        from reportlab.platypus import Paragraph, Preformatted, SimpleDocTemplate, Spacer, Table, TableStyle  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("导出 .pdf 需要 reportlab，请运行: pip install 'pkm-agent[docs]'") from exc

    font_name = _register_pdf_font()
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle("PKMBody", parent=styles["Normal"], fontName=font_name, fontSize=10.5, leading=16)
    h1_style = ParagraphStyle("PKMH1", parent=styles["Heading1"], fontName=font_name, fontSize=16, leading=22, spaceAfter=8)
    h2_style = ParagraphStyle("PKMH2", parent=styles["Heading2"], fontName=font_name, fontSize=13, leading=18, spaceAfter=6)
    code_style = ParagraphStyle("PKMCode", parent=styles["Code"], fontName=font_name, fontSize=8.5, leading=12)

    story: list[Any] = []
    for b in blocks:
        if b.kind == "heading":
            st = h1_style if b.level <= 1 else h2_style
            story.append(Paragraph(_inline_to_reportlab(b.text), st))
        elif b.kind == "paragraph":
            story.append(Paragraph(_inline_to_reportlab(b.text), body_style))
            story.append(Spacer(1, 6))
        elif b.kind == "bullet":
            for it in b.items or []:
                story.append(Paragraph(f"• {_inline_to_reportlab(it)}", body_style))
            story.append(Spacer(1, 4))
        elif b.kind == "ordered":
            for idx, it in enumerate(b.items or [], start=1):
                story.append(Paragraph(f"{idx}. {_inline_to_reportlab(it)}", body_style))
            story.append(Spacer(1, 4))
        elif b.kind == "code":
            story.append(Preformatted(b.text, code_style))
            story.append(Spacer(1, 6))
        elif b.kind == "table" and b.rows:
            clean_rows = [
                ["".join(c for _, c, _ in parse_inline_spans(cell)) for cell in row]
                for row in b.rows
            ]
            t = Table(clean_rows)
            t.setStyle(
                TableStyle(
                    [
                        ("FONTNAME", (0, 0), (-1, -1), font_name),
                        ("FONTSIZE", (0, 0), (-1, -1), 9),
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ]
                )
            )
            story.append(t)
            story.append(Spacer(1, 8))

    if not story:
        story.append(Paragraph(html_lib.escape(title), h1_style))

    pdf_doc = SimpleDocTemplate(str(target), pagesize=A4, title=title)
    pdf_doc.build(story)
    return "reportlab"


def export_document(
    workspace_root: Path,
    filename: str,
    fmt: str,
    content: str,
    title: str = "",
    template_path: Path | None = None,
) -> str:
    """Export Markdown content into `<workspace_root>/exports/<filename>.<fmt>`."""
    norm_fmt = fmt.strip().lower().lstrip(".")
    if norm_fmt not in SUPPORTED_EXPORT_FORMATS:
        raise ValueError(f"Unsupported export format: {fmt} (supported: {sorted(SUPPORTED_EXPORT_FORMATS)})")

    clean_name = Path(filename).name
    if not clean_name or clean_name in {".", ".."}:
        raise ValueError(f"Invalid export filename: {filename}")
    if not clean_name.lower().endswith(f".{norm_fmt}"):
        clean_name = f"{Path(clean_name).stem}.{norm_fmt}"

    exports_dir = (workspace_root.resolve() / "exports").resolve()
    exports_dir.mkdir(parents=True, exist_ok=True)
    target = (exports_dir / clean_name).resolve()
    if not target.is_relative_to(exports_dir):
        raise PermissionError(f"Export path escaped exports/: {filename}")

    effective_template = template_path if (template_path and template_path.is_file()) else resolve_default_template(norm_fmt)
    doc_title = title.strip() or Path(clean_name).stem
    blocks = parse_markdown_blocks(content)

    if norm_fmt == "md":
        target.write_text(content, encoding="utf-8")
        backend = "stdlib-md"
    elif norm_fmt == "html":
        backend = _export_html(blocks, target, doc_title)
    elif norm_fmt == "docx":
        backend = _export_docx(blocks, target, doc_title, effective_template)
    elif norm_fmt == "pptx":
        backend = _export_pptx(blocks, target, doc_title, effective_template)
    else:
        backend = _export_pdf(blocks, target, doc_title)

    return json.dumps(
        {
            "status": "exported",
            "format": norm_fmt,
            "rel_path": target.relative_to(workspace_root.resolve()).as_posix(),
            "abs_path": str(target),
            "bytes": target.stat().st_size,
            "backend": backend,
            "template_used": effective_template.name if effective_template else "",
        },
        ensure_ascii=False,
        indent=2,
    )

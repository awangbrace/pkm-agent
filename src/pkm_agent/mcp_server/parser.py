"""Multi-format document parser (.md, .txt, .pdf, .docx, .pptx).

Design goals:
- Zero hard dependencies: .md/.txt are native, .docx/.pptx have pure-stdlib zipfile+XML fallbacks.
- Seamless upgrade: when optional `pypdf`, `python-docx`, or `python-pptx` are installed
  (`pip install 'pkm-agent[docs]'`), they are lazily imported for richer table/heading/notes extraction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile


FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".txt", ".pdf", ".docx", ".pptx"})


@dataclass(slots=True)
class ParsedDocument:
    title: str
    body: str
    fmt: str
    meta: dict[str, Any] = field(default_factory=dict)
    page_count: int = 1
    backend: str = "stdlib"
    warnings: list[str] = field(default_factory=list)


def parse_frontmatter(raw_text: str, fallback_title: str) -> tuple[dict[str, Any], str]:
    """Parse minimal YAML frontmatter without external dependencies."""
    match = FRONTMATTER_RE.match(raw_text)
    if not match:
        return {"title": fallback_title}, raw_text

    header_block = match.group(1)
    body = raw_text[match.end():]
    meta: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in header_block.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and current_list_key:
            meta.setdefault(current_list_key, []).append(line[2:].strip().strip("'\""))
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        current_list_key = None
        if val == "":
            meta[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
        else:
            meta[key] = val.strip("'\"")

    meta.setdefault("title", fallback_title)
    return meta, body


def _parse_markdown(path: Path) -> ParsedDocument:
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_frontmatter(raw, fallback_title=path.stem)
    return ParsedDocument(
        title=str(meta.get("title", path.stem)),
        body=body,
        fmt="md",
        meta=meta,
        page_count=1,
        backend="stdlib",
    )


def _parse_text(path: Path) -> ParsedDocument:
    raw = path.read_text(encoding="utf-8", errors="replace")
    first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), path.stem)
    title = first_line[:80] if len(first_line) <= 80 else path.stem
    return ParsedDocument(
        title=title,
        body=raw,
        fmt="txt",
        meta={"title": title, "format": "txt"},
        page_count=1,
        backend="stdlib",
    )


_MAX_XML_MEMBER_BYTES = 20 * 1024 * 1024  # 20 MiB per XML member
_MAX_TOTAL_PPTX_XML_BYTES = 50 * 1024 * 1024  # 50 MiB total across slides


def _read_zip_member_limited(zf: zipfile.ZipFile, member_name: str, max_bytes: int = _MAX_XML_MEMBER_BYTES) -> bytes:
    """Read a ZIP member enforcing an uncompressed byte limit to guard against zip bombs."""
    info = zf.getinfo(member_name)
    if info.file_size > max_bytes:
        raise ValueError(f"XML member '{member_name}' exceeds {max_bytes} byte limit ({info.file_size} bytes)")
    with zf.open(info, "r") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"XML member '{member_name}' decompressed beyond {max_bytes} byte limit")
    return data


def _parse_docx_stdlib(path: Path) -> ParsedDocument:
    """Zero-dependency OOXML fallback for .docx using zipfile + ElementTree."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    lines: list[str] = []
    title = path.stem
    with zipfile.ZipFile(path, "r") as zf:
        xml_bytes = _read_zip_member_limited(zf, "word/document.xml")
    root = ET.fromstring(xml_bytes)
    body_el = root.find("w:body", ns)
    if body_el is not None:
        for child in body_el:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                texts = [t.text for t in child.findall(".//w:t", ns) if t.text]
                text = "".join(texts).strip()
                if not text:
                    continue
                style_el = child.find("./w:pPr/w:pStyle", ns)
                style_val = style_el.attrib.get(f"{{{ns['w']}}}val", "") if style_el is not None else ""
                m = re.search(r"Heading(\d)", style_val, re.IGNORECASE)
                if m:
                    level = min(int(m.group(1)), 6)
                    if level == 1 and title == path.stem:
                        title = text
                    lines.append(f"{'#' * level} {text}")
                else:
                    lines.append(text)
            elif tag == "tbl":
                rows: list[list[str]] = []
                for tr in child.findall("./w:tr", ns):
                    cells: list[str] = []
                    for tc in tr.findall("./w:tc", ns):
                        ctext = " ".join(
                            t.text.strip() for t in tc.findall(".//w:t", ns) if t.text and t.text.strip()
                        )
                        cells.append(ctext.replace("|", "\\|"))
                    if cells:
                        rows.append(cells)
                if rows:
                    col_n = max(len(r) for r in rows)
                    norm = [r + [""] * (col_n - len(r)) for r in rows]
                    lines.append("| " + " | ".join(norm[0]) + " |")
                    lines.append("| " + " | ".join(["---"] * col_n) + " |")
                    for r in norm[1:]:
                        lines.append("| " + " | ".join(r) + " |")

    return ParsedDocument(
        title=title,
        body="\n\n".join(lines),
        fmt="docx",
        meta={"title": title, "format": "docx"},
        page_count=1,
        backend="stdlib-ooxml",
    )


def _parse_docx(path: Path, force_stdlib: bool = False) -> ParsedDocument:
    if not force_stdlib:
        try:
            import docx  # type: ignore[import-not-found]

            doc = docx.Document(str(path))
            lines: list[str] = []
            title = (doc.core_properties.title or "").strip() or path.stem

            # Preserve document order across paragraphs and tables
            from docx.oxml.table import CT_Tbl  # type: ignore[import-not-found]
            from docx.oxml.text.paragraph import CT_P  # type: ignore[import-not-found]
            from docx.table import Table  # type: ignore[import-not-found]
            from docx.text.paragraph import Paragraph  # type: ignore[import-not-found]

            for child in doc.element.body.iterchildren():
                if isinstance(child, CT_P):
                    para = Paragraph(child, doc)
                    text = para.text.strip()
                    if not text:
                        continue
                    style_name = (para.style.name if para.style else "") or ""
                    m = re.match(r"Heading\s+(\d+)", style_name, re.IGNORECASE)
                    if m:
                        level = min(int(m.group(1)), 6)
                        if level == 1 and title == path.stem:
                            title = text
                        lines.append(f"{'#' * level} {text}")
                    elif "List" in style_name:
                        lines.append(f"- {text}")
                    else:
                        lines.append(text)
                elif isinstance(child, CT_Tbl):
                    tbl = Table(child, doc)
                    rows = [
                        [cell.text.strip().replace("\n", " ").replace("|", "\\|") for cell in row.cells]
                        for row in tbl.rows
                    ]
                    if rows:
                        col_n = max(len(r) for r in rows)
                        norm = [r + [""] * (col_n - len(r)) for r in rows]
                        lines.append("| " + " | ".join(norm[0]) + " |")
                        lines.append("| " + " | ".join(["---"] * col_n) + " |")
                        for r in norm[1:]:
                            lines.append("| " + " | ".join(r) + " |")

            return ParsedDocument(
                title=title,
                body="\n\n".join(lines),
                fmt="docx",
                meta={"title": title, "format": "docx", "author": doc.core_properties.author or ""},
                page_count=1,
                backend="python-docx",
            )
        except ImportError:
            pass
    return _parse_docx_stdlib(path)


def _slide_sort_key(name: str) -> tuple[int, str]:
    m = re.search(r"slide(\d+)\.xml$", name)
    return (int(m.group(1)) if m else 999999, name)


def _parse_pptx_stdlib(path: Path) -> ParsedDocument:
    """Zero-dependency OOXML fallback for .pptx using zipfile + ElementTree."""
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    sections: list[str] = []
    title = path.stem
    with zipfile.ZipFile(path, "r") as zf:
        slide_names = sorted(
            [n for n in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)],
            key=_slide_sort_key,
        )
        total_bytes = 0
        for idx, sname in enumerate(slide_names, start=1):
            remaining = _MAX_TOTAL_PPTX_XML_BYTES - total_bytes
            if remaining <= 0:
                raise ValueError(f"PPTX XML content exceeds {_MAX_TOTAL_PPTX_XML_BYTES} byte limit")
            xml_bytes = _read_zip_member_limited(zf, sname, max_bytes=min(_MAX_XML_MEMBER_BYTES, remaining))
            total_bytes += len(xml_bytes)
            root = ET.fromstring(xml_bytes)
            texts = [t.text.strip() for t in root.findall(".//a:t", ns) if t.text and t.text.strip()]
            if not texts:
                continue
            slide_title = texts[0]
            if idx == 1 and title == path.stem:
                title = slide_title
            body_lines = [f"## Slide {idx}: {slide_title}"]
            body_lines.extend(f"- {t}" for t in texts[1:])
            sections.append("\n".join(body_lines))

    return ParsedDocument(
        title=title,
        body="\n\n".join(sections),
        fmt="pptx",
        meta={"title": title, "format": "pptx"},
        page_count=max(len(sections), 1),
        backend="stdlib-ooxml",
    )


def _parse_pptx(path: Path, force_stdlib: bool = False) -> ParsedDocument:
    if not force_stdlib:
        try:
            import pptx  # type: ignore[import-not-found]

            prs = pptx.Presentation(str(path))
            sections: list[str] = []
            title = (prs.core_properties.title or "").strip() or path.stem

            for idx, slide in enumerate(prs.slides, start=1):
                slide_title = ""
                if slide.shapes.title and slide.shapes.title.text.strip():
                    slide_title = slide.shapes.title.text.strip()
                    if idx == 1 and title == path.stem:
                        title = slide_title

                header = f"## Slide {idx}" + (f": {slide_title}" if slide_title else "")
                lines = [header]
                for shape in slide.shapes:
                    if shape == slide.shapes.title:
                        continue
                    if shape.has_text_frame:
                        for para in shape.text_frame.paragraphs:
                            ptxt = para.text.strip()
                            if ptxt:
                                lines.append(f"- {ptxt}")
                    elif shape.has_table:
                        rows = [
                            [c.text.strip().replace("\n", " ").replace("|", "\\|") for c in r.cells]
                            for r in shape.table.rows
                        ]
                        if rows:
                            col_n = max(len(r) for r in rows)
                            norm = [r + [""] * (col_n - len(r)) for r in rows]
                            lines.append("| " + " | ".join(norm[0]) + " |")
                            lines.append("| " + " | ".join(["---"] * col_n) + " |")
                            for r in norm[1:]:
                                lines.append("| " + " | ".join(r) + " |")

                if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                    notes_txt = slide.notes_slide.notes_text_frame.text.strip()
                    if notes_txt:
                        lines.append(f"\n> Speaker Notes: {notes_txt}")

                sections.append("\n".join(lines))

            return ParsedDocument(
                title=title,
                body="\n\n".join(sections),
                fmt="pptx",
                meta={"title": title, "format": "pptx", "author": prs.core_properties.author or ""},
                page_count=max(len(prs.slides), 1),
                backend="python-pptx",
            )
        except ImportError:
            pass
    return _parse_pptx_stdlib(path)


def _parse_pdf(path: Path, force_stdlib: bool = False) -> ParsedDocument:
    if not force_stdlib:
        try:
            import pypdf  # type: ignore[import-not-found]

            reader = pypdf.PdfReader(str(path))
            raw_meta = reader.metadata or {}
            title = str(raw_meta.get("/Title") or "").strip() or path.stem
            pages: list[str] = []
            for idx, page in enumerate(reader.pages, start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append(f"## Page {idx}\n\n{txt}")
            warnings: list[str] = []
            if not pages:
                warnings.append("PDF 中未提取到可选中文本（可能是扫描件），建议 OCR 后再入库。")
            return ParsedDocument(
                title=title,
                body="\n\n".join(pages),
                fmt="pdf",
                meta={"title": title, "format": "pdf", "pages": len(reader.pages)},
                page_count=max(len(reader.pages), 1),
                backend="pypdf",
                warnings=warnings,
            )
        except ImportError:
            pass

    return ParsedDocument(
        title=path.stem,
        body="",
        fmt="pdf",
        meta={"title": path.stem, "format": "pdf"},
        page_count=0,
        backend="unavailable",
        warnings=["未安装 pypdf，无法解析 PDF。请运行: pip install 'pkm-agent[docs]'"],
    )


def parse_document(path: Path, force_stdlib: bool = False) -> ParsedDocument:
    """Parse a supported document (.md/.markdown/.txt/.pdf/.docx/.pptx) into unified Markdown."""
    suffix = path.suffix.lower()
    if suffix in {".md", ".markdown"}:
        return _parse_markdown(path)
    if suffix == ".txt":
        return _parse_text(path)
    if suffix == ".docx":
        return _parse_docx(path, force_stdlib=force_stdlib)
    if suffix == ".pptx":
        return _parse_pptx(path, force_stdlib=force_stdlib)
    if suffix == ".pdf":
        return _parse_pdf(path, force_stdlib=force_stdlib)
    raise ValueError(f"Unsupported document extension: {suffix} (supported: {sorted(SUPPORTED_EXTENSIONS)})")

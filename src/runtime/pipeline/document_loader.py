import asyncio
import re
from pathlib import Path

import docx
import pymupdf4llm
from docx.document import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph

_HEADING_SPLIT_RE = re.compile(r"(?m)(?=^#{1,3}\s+)")


def _table_to_markdown(table: Table) -> str:
    rows = [
        [cell.text.strip().replace("\n", " ") for cell in row.cells]
        for row in table.rows
    ]
    if not rows:
        return ""
    header = "| " + " | ".join(rows[0]) + " |"
    separator = "| " + " | ".join("---" for _ in rows[0]) + " |"
    body = ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join([header, separator, *body])


def _docx_to_markdown(path: Path) -> str:
    document: DocxDocument = docx.Document(str(path))
    parts: list[str] = []
    for child in document.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, document)
            text = para.text.strip()
            if not text:
                continue
            style_name = para.style.name if para.style else ""
            if style_name.startswith("Heading "):
                level_str = style_name.removeprefix("Heading ").strip()
                level = int(level_str) if level_str.isdigit() else 2
                parts.append(f"{'#' * max(1, min(level, 6))} {text}")
            else:
                parts.append(text)
        elif isinstance(child, CT_Tbl):
            md_table = _table_to_markdown(Table(child, document))
            if md_table:
                parts.append(md_table)
    return "\n\n".join(parts)


def extract_circular_markdown_sync(circular_path: Path) -> str:
    """
    Convert PDF, DOCX, or plain-text regulatory circulars into structure-preserving
    Markdown (retaining hierarchical headings and tables).
    """
    suffix = circular_path.suffix.lower()
    if suffix == ".pdf":
        return str(pymupdf4llm.to_markdown(str(circular_path)))
    if suffix == ".docx":
        return _docx_to_markdown(circular_path)
    return circular_path.read_text(encoding="utf-8", errors="replace")


async def load_circular_markdown(circular_path: Path) -> str:
    """Async wrapper around `extract_circular_markdown_sync`."""
    return await asyncio.to_thread(extract_circular_markdown_sync, circular_path)


def chunk_markdown(
    text: str,
    *,
    max_chars: int = 60_000,
    overlap_chars: int = 1_500,
) -> list[str]:
    """
    Split large Markdown circulars along `#`/`##`/`###` heading boundaries while
    keeping smaller documents in a single pass.
    """
    if len(text) <= max_chars:
        return [text]

    sections = [s for s in _HEADING_SPLIT_RE.split(text) if s]
    chunks: list[str] = []
    current = ""

    for section in sections:
        if len(section) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            start = 0
            while start < len(section):
                end = min(start + max_chars, len(section))
                chunks.append(section[start:end])
                if end >= len(section):
                    break
                start = max(0, end - overlap_chars)
            continue

        if current and len(current) + len(section) > max_chars:
            chunks.append(current)
            tail = current[-overlap_chars:] if overlap_chars > 0 else ""
            current = f"{tail}\n\n{section}" if tail else section
        else:
            current = f"{current}{section}" if current else section

    if current:
        chunks.append(current)
    return chunks

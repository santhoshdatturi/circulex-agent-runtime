from pathlib import Path

import docx

from runtime.pipeline.document_loader import (
    chunk_markdown,
    extract_circular_markdown_sync,
)


def test_extract_docx_preserves_headings_and_tables(tmp_path: Path) -> None:
    doc = docx.Document()
    doc.add_heading("Section 1: Reporting", level=1)
    doc.add_paragraph("Banks must report high-value transactions.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Tier"
    table.cell(0, 1).text = "Threshold"
    table.cell(1, 0).text = "Domestic"
    table.cell(1, 1).text = "50000"

    docx_path = tmp_path / "circular.docx"
    doc.save(str(docx_path))

    md = extract_circular_markdown_sync(docx_path)
    assert "# Section 1: Reporting" in md
    assert "| Tier | Threshold |" in md
    assert "| Domestic | 50000 |" in md


def test_chunk_markdown_splits_at_headings_when_over_limit() -> None:
    small = "# Title\nShort text."
    assert chunk_markdown(small, max_chars=100) == [small]

    large = "# Section 1\n" + ("A" * 60) + "\n\n# Section 2\n" + ("B" * 60)
    chunks = chunk_markdown(large, max_chars=90, overlap_chars=10)
    assert len(chunks) == 2
    assert "# Section 1" in chunks[0]
    assert "# Section 2" in chunks[1]

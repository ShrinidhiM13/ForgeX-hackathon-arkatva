"""PDF text extraction using PyMuPDF (fitz)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PDFExtractionResult:
    """Extracted document text and page count."""

    text: str
    page_count: int


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> PDFExtractionResult:
    """Extract normalized text from PDF bytes via PyMuPDF."""
    if not pdf_bytes:
        raise ValueError("Uploaded PDF file is empty.")

    import fitz

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        page_count = len(doc)
        pages = [page.get_text("text") or "" for page in doc]

    joined = "\n\n".join(pages)
    cleaned = re.sub(r"[ \t]+", " ", joined)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        raise ValueError("No readable text found in PDF. Please upload a text-based PDF or enter details in the form.")
    return PDFExtractionResult(text=cleaned, page_count=page_count)


def extract_text_from_pdf_file(file_path: str | Path) -> PDFExtractionResult:
    """Read a PDF file on disk and extract its text via PyMuPDF."""
    path = Path(file_path)
    return extract_text_from_pdf_bytes(path.read_bytes())

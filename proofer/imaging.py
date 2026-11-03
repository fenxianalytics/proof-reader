"""Accept a JPG/PNG as artwork alongside PDFs, by wrapping it into a proper single-page PDF first.

A bare image has no PDF structure at all (no page tree, no /Resources, no OCGs), and several checks
(layers, spot colours, embedded-font enumeration) assume that structure exists. Converting to a real
one-page PDF up front - the image placed as a normal image object on a normal page - means every
check downstream sees an ordinary PDF and just takes the same "image-only artwork" path a flattened
scan already takes (no text layer, so text/spelling/copy-deck checks fall back to visual + OCR).
"""
from __future__ import annotations

from .pdf import Document, image_to_pdf, is_image, is_pdf


def to_pdf_bytes(data: bytes) -> bytes:
    """A JPG/PNG's bytes as a real single-page PDF."""
    return image_to_pdf(data)


def open_pdf(path: str) -> Document:
    """Open a file that may be a PDF or a bare JPG/PNG, always as a genuine PDF document."""
    return Document.open(path)


__all__ = ["is_pdf", "is_image", "to_pdf_bytes", "open_pdf"]

"""Bounded text, PDF text-layer and WebVTT producers."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path, PurePath
import re
import shutil
import tempfile

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES
from docsrc.core.models import Artifact, Coverage, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity
from .render import markdown_text
from .pdf_text import render_pdf_pages, split_pdf_pages
from .vtt import parse_webvtt, webvtt_to_prose
from .native_io import bounded_stdout


def readable_text(data: bytes) -> str:
    text = data.decode("utf-8-sig")
    if not text.strip() or any(ord(c) < 32 and c not in "\t\r\n\f" for c in text):
        raise ValueError("expected nonempty UTF-8 text")
    return text


def _packet(asset: Artifact, body: str, coverage: Coverage, producer: str) -> DocumentPacket:
    if not body.strip():
        raise CoreError("no readable content extracted")
    return DocumentPacket(
        SourceIdentity("file", asset.digest), DocumentMetadata(PurePath(asset.name).stem),
        body.encode(), (asset,), coverage, Provenance(producer, datetime.now(timezone.utc)),
    )


def document(asset: Artifact) -> DocumentPacket:
    suffix = PurePath(asset.name).suffix.lower()
    if suffix == ".pdf":
        if not asset.data.startswith(b"%PDF-"):
            raise ValueError("invalid PDF signature")
        tool = shutil.which("pdftotext")
        if not tool:
            raise CoreError("PDF extraction requires pdftotext (Poppler)")
        with tempfile.TemporaryDirectory(prefix="docsrc-pdf-") as directory:
            path = Path(directory) / "input.pdf"
            path.write_bytes(asset.data)
            extracted = bounded_stdout([tool, "-enc", "UTF-8", "-layout", str(path), "-"])
        pages = split_pdf_pages(extracted.decode("utf-8"))
        if not pages or not any(p.strip() for p in pages):
            raise CoreError("PDF has no readable text layer; OCR not performed")
        body = render_pdf_pages(
            [markdown_text(page) if page.strip() else "No text layer content extracted."
             for page in pages], preserve_layout=True, page_markers=True,
        )
        return _packet(asset, body + "\n", "partial", "pdf-text-layer")
    if suffix not in {".md", ".markdown", ".txt"}:
        raise CoreError("document format not implemented yet")
    if asset.data.startswith((b"%PDF-", b"PK\x03\x04")):
        raise ValueError("binary document supplied as text")
    text = readable_text(asset.data)
    if text.startswith("WEBVTT") and re.search(r"(?m)^\d{2}:\d{2}.* --> ", text):
        raise ValueError("subtitle content requires the WebVTT format")
    body = text if suffix != ".txt" else markdown_text(text)
    return _packet(asset, body, "full_text", "supplied-document")


def _timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    seconds, millis = divmod(milliseconds, 1000)
    minutes, secs = divmod(seconds, 60)
    hours, mins = divmod(minutes, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def subtitles(asset: Artifact) -> DocumentPacket:
    """Reuse the original readable-prose converter; retain exact cue timing in WebVTT."""
    text = readable_text(asset.data).replace("\r\n", "\n").replace("\r", "\n")
    first, _, _ = text.partition("\n")
    if not re.fullmatch(r"WEBVTT(?:[ \t].*)?", first):
        raise ValueError("expected a WebVTT header")
    cues = parse_webvtt(text)
    if any(cue["end"] <= cue["start"] for cue in cues):
        raise ValueError("invalid subtitle interval")
    prose = webvtt_to_prose(text)
    if not cues or not prose:
        raise CoreError("no readable subtitle cues")
    timing = f'{_timestamp(min(c["start"] for c in cues))} – {_timestamp(max(c["end"] for c in cues))}'
    body = ("**Caption interval:** " + timing + "\n\n"
            "Exact individual cue timings are retained in the original WebVTT artifact.\n\n"
            + markdown_text(prose) + "\n")
    return _packet(asset, body, "transcript", "webvtt")

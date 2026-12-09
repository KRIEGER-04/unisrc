"""Bounded text, PDF text-layer and WebVTT producers."""
from __future__ import annotations

from datetime import datetime, timezone
from html import unescape
from pathlib import Path, PurePath
import re
import selectors
import shutil
import subprocess
import tempfile
import time

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES
from docsrc.core.models import Artifact, Coverage, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity
from .render import markdown_text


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


def bounded_stdout(argv: list[str], *, timeout: float = 45, limit: int = MAX_ARTIFACT_BYTES) -> bytes:
    """Read at most limit bytes, enforce a wall-clock deadline, never invoke a shell."""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            assert process.stdout is not None
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("extraction tool timed out")
                    part = process.stdout.read1(min(65536, limit + 1 - len(output)))
                    if not part:
                        break
                    output.extend(part)
                    if len(output) > limit:
                        raise CoreError("extraction output exceeds byte budget")
            if process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                raise CoreError("extraction tool failed")
            return bytes(output)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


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
        pages = extracted.decode("utf-8").split("\f")
        if pages and not pages[-1].strip():
            pages.pop()
        if not pages or not any(p.strip() for p in pages):
            raise CoreError("PDF has no readable text layer; OCR not performed")
        body = "\n\n".join(f"## Page {i}\n\n" + (markdown_text(page.strip()) if page.strip()
                            else "No text layer content extracted.")
                            for i, page in enumerate(pages, 1))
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


_TIMING = re.compile(r"^((?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3})\s+-->\s+((?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3})(?:\s+.*)?$")


def _seconds(value: str) -> float:
    total = 0.0
    for part in value.split(":"):
        total = total * 60 + float(part)
    return total


def subtitles(asset: Artifact) -> DocumentPacket:
    """Preserve original timing and cue text; do not invent missing captions."""
    text = readable_text(asset.data).replace("\r\n", "\n").replace("\r", "\n")
    first, _, rest = text.partition("\n")
    if not re.fullmatch(r"WEBVTT(?:[ \t].*)?", first):
        raise ValueError("expected a WebVTT header")
    cues = []
    for block in re.split(r"\n[ \t]*\n+", rest.strip()):
        lines = block.splitlines()
        if not lines or re.match(r"^(NOTE|STYLE|REGION)(?:\s|$)", lines[0]):
            continue
        for index, line in enumerate(lines[:2]):
            match = _TIMING.fullmatch(line.strip())
            if not match:
                continue
            start, end = match.groups()
            if _seconds(end) <= _seconds(start):
                raise ValueError("invalid subtitle interval")
            visible = "\n".join(lines[index + 1:])
            visible = re.sub(r"<(rt|rp)\b[^>]*>.*?</\1>", "", visible, flags=re.I | re.S)
            visible = " ".join(unescape(re.sub(r"</?[^>]+>", "", visible)).split())
            if visible:
                cues.append(f"**{start} – {end}**\n\n{markdown_text(visible)}")
            break
    if not cues:
        raise CoreError("no readable subtitle cues")
    return _packet(asset, "\n\n".join(cues) + "\n", "transcript", "webvtt")

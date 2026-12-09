"""Initial pure producers; no acquisition adapter writes to the library."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from docsrc.acquisition.network import clean_url
from docsrc.acquisition.render import markdown_text
from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, read_regular
from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity, sha256


def supplied_file(path: Path) -> DocumentPacket:
    suffix = path.suffix.lower()
    if suffix not in {".md", ".markdown", ".txt"}:
        raise CoreError("unsupported file profile in this implementation slice")
    data = read_regular(path, MAX_ARTIFACT_BYTES)
    text = data.decode("utf-8")
    if not text.strip() or "\x00" in text:
        raise ValueError("expected nonempty UTF-8 text")
    markdown = data if suffix != ".txt" else (markdown_text(text) + "\n").encode()
    media = "text/plain" if suffix == ".txt" else "text/markdown"
    return DocumentPacket(
        SourceIdentity("file", sha256(data)), DocumentMetadata(title=path.stem),
        markdown, (Artifact("original", path.name, media, data),), "full_text",
        Provenance("supplied-file", datetime.now(timezone.utc)),
    )


def bookmark(locator: str) -> DocumentPacket:
    url = clean_url(locator)
    # Explicit link-only representation. No retrieval, no claim of verified
    # canonical website identity and no automatic merge with retrieved content.
    return DocumentPacket(
        SourceIdentity("bookmark", url), DocumentMetadata(title=urlsplit(url).hostname or url, source_url=url),
        ("Bookmark (not retrieved): " + markdown_text(url) + "\n").encode(),
        (), "bookmark", Provenance("bookmark", datetime.now(timezone.utc)),
    )

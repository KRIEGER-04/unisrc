"""Original deterministic author attribution and frontmatter parsing.

Only input/output boundaries are adapted. No network or inferred LLM calls.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

from .tweet_identity import norm_handle, handle_plain
from .network import clean_url
from docsrc.core.metadata import tags_from_meta_value
from docsrc.core.models import DocumentMetadata

AUTHOR_HANDLE_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_]{1,30})\b")

def first_meta_string(value) -> str:
    if isinstance(value, list):
        for item in value:
            s = str(item).strip()
            if s:
                return s
        return ""
    if value is None:
        return ""
    return str(value).strip()


def extract_first_handle(text: str | None) -> str:
    m = AUTHOR_HANDLE_RE.search(text or "")
    return f"@{m.group(1)}" if m else ""


def deterministic_web_author(
    meta: dict,
    body: str,
) -> str:
    explicit = first_meta_string(meta.get("author"))
    if explicit:
        return explicit

    title = first_meta_string(meta.get("title"))
    description = first_meta_string(meta.get("description"))
    source_url = (
        first_meta_string(meta.get("source"))
        or first_meta_string(meta.get("url"))
    )

    # X/Twitter source URLs provide an exact account handle.
    try:
        parsed = urlparse(source_url)
        if parsed.netloc.lower() in {
            "x.com",
            "www.x.com",
            "twitter.com",
            "www.twitter.com",
        }:
            first = parsed.path.strip("/").split("/", 1)[0]
            if first and first.lower() not in {
                "home", "explore", "search", "i", "intent"
            }:
                return norm_handle(first)
    except Exception:
        pass

    # Common Web Clipper titles: "Post by @foo on X",
    # "Thread by @foo on Thread Reader App".
    for text in (title, description):
        m = re.search(r"\b(?:post|thread)\s+by\s+(@[A-Za-z0-9_]+)", text, re.I)
        if m:
            return norm_handle(m.group(1))

    if "threadreaderapp.com" in source_url.lower():
        return (
            extract_first_handle(title)
            or extract_first_handle(description)
            or extract_first_handle(body[:5000])
        )

    return ""


def deterministic_document_author(
    *,
    source_name: str,
    body: str,
) -> str:
    excerpt = body[:6000]
    handle = extract_first_handle(excerpt)
    if not handle:
        return ""

    low = excerpt.lower()
    stem = Path(source_name).stem.lower()
    prefix = re.split(r"[_\-\s]+", stem, 1)[0]

    # ThreadReader-derived PDFs commonly retain tweet/status markers but lose
    # an explicit author field. The first visible @handle is the thread author.
    threadreader_like = (
        "thread reader app" in low
        or "threadreaderapp" in low
        or (
            "/status/" in low
            and re.search(r"\b\d+\s+tweets?\b", low) is not None
        )
        or prefix == handle_plain(handle)
    )

    return norm_handle(handle) if threadreader_like else ""


def parse_frontmatter_text(text: str) -> tuple[dict, str]:
    """Parse the small YAML subset ingest-source needs from frontmatter.

    In addition to our JSON-compatible inline values, accept normal Obsidian
    block lists such as::

        tags:
          - history/ww1
          - hungary

    This stays dependency-free and deliberately does not attempt to implement a
    general YAML parser.
    """
    if not text.startswith("---\n"):
        return {}, text

    end = text.find("\n---", 4)
    if end < 0:
        return {}, text

    def parse_scalar(raw: str):
        raw = raw.strip()
        if not raw:
            return ""
        try:
            return json.loads(raw)
        except Exception:
            if raw.startswith("[") and raw.endswith("]"):
                inner = raw[1:-1].strip()
                return [
                    x.strip().strip("'\"")
                    for x in inner.split(",")
                    if x.strip()
                ]
            return raw.strip("'\"")

    meta = {}
    lines = text[4:end].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        # Only top-level frontmatter keys belong in the metadata map. Indented
        # lines are consumed by the block-value handling below.
        if line[:1].isspace() or ":" not in line:
            i += 1
            continue

        key, raw = line.split(":", 1)
        key = key.strip()
        raw = raw.strip()
        if raw:
            meta[key] = parse_scalar(raw)
            i += 1
            continue

        # Obsidian commonly serializes Properties list values as an indented
        # YAML sequence. Preserve those values so Markdown -> note_tags sync can
        # accurately refresh the adaptive path-tag vocabulary.
        items = []
        j = i + 1
        while j < len(lines):
            child = lines[j]
            if not child[:1].isspace() and not re.match(r"^-\s+",child):
                break
            m = re.match(r"^\s*-\s+(.*?)\s*$", child)
            if m:
                item = parse_scalar(m.group(1))
                if item != "":
                    items.append(item)
            j += 1

        meta[key] = items if items else ""
        i = j

    body = text[end + 4:]
    if body.startswith("\n"):
        body = body[1:]
    return meta, body


def supplied_metadata(name: str, meta: dict, body: str) -> DocumentMetadata:
    """Translate explicit source fields into the fresh typed metadata contract."""
    def bounded(value, size):
        return first_meta_string(value).encode()[:size].decode("utf-8","ignore").strip()

    authors=meta.get("authors") or meta.get("author") or meta.get("creator") or ()
    if isinstance(authors,str):
        authors=[authors]
    if not isinstance(authors,(list,tuple)):
        authors=[]
    values=tuple(dict.fromkeys(bounded(x,512) for x in authors if isinstance(x,str) and x.strip()))[:256]
    if not values:
        inferred=deterministic_document_author(source_name=name,body=body)
        values=(inferred,) if inferred else ()
    locator=bounded(meta.get("source_url") or meta.get("source") or meta.get("url"),2048)
    try:
        locator=clean_url(locator) if locator else None
    except ValueError:
        locator=None  # Original source bytes retained; no unsafe locator is promoted.
    title=bounded(meta.get("title"),4096) or Path(name).stem
    date=bounded(meta.get("published_at") or meta.get("published") or meta.get("date"),128)
    tags=tuple(t for t in tags_from_meta_value(meta.get("tags")) if len(t.encode())<=512 and not any(ord(c)<32 or ord(c)==127 for c in t))[:100]
    return DocumentMetadata(title,source_url=locator,authors=values,published_at=date or None,tags=tags)

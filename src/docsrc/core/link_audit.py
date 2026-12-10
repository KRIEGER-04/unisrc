"""Conservative, read-only diagnostics for local Markdown and wiki links."""
from __future__ import annotations

import posixpath
import re
from pathlib import PurePosixPath
from urllib.parse import unquote

from docsrc.export.corpus import strip_markdown_frontmatter


def links(markdown: str):
    fence = None
    for line in strip_markdown_frontmatter(markdown).splitlines():
        marker = re.match(r"^\s*(\x60{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        line = re.sub(r"(\x60+)[^\x60]*\1", "", line)
        for match in re.finditer(r"\[\[([^\]\|\n]+)(?:\|[^\]\n]*)?\]\]", line):
            yield match[1], True
        for match in re.finditer(r"\]\((?:<([^>\n]+)>|([^\s()]+))(?:\s+[^)\n]*)?\)", line):
            yield match[1] or match[2], False


def audit_links(markdown: str, containing: str, paths: set[str]):
    """Resolve paths lexically against the selected collection's inventory only.

    No URL requests, cross-collection filesystem traversal, or automatic repair.
    Wiki bare names use unique suffix lookup; explicit relative paths do not.
    """
    parent = str(PurePosixPath(containing).parent)
    seen = set()
    for raw, wiki in links(markdown):
        target = unquote(raw.split("#", 1)[0].split("^", 1)[0]).strip()
        if not target or target.startswith(("/", "//")) or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            continue
        if "\\" in target or any(ord(c) < 32 for c in target):
            continue
        if (target, wiki) in seen:
            continue
        seen.add((target, wiki))
        rel = posixpath.normpath(posixpath.join(parent, target))
        candidates = {rel}
        if wiki and not PurePosixPath(target).suffix:
            candidates.add(rel + ".md")
        matches = candidates & paths
        if not matches and wiki and not target.startswith(("./", "../")):
            suffixes = {target}
            if not PurePosixPath(target).suffix:
                suffixes.add(target + ".md")
            matches = {p for p in paths if any(p == t or p.endswith("/"+t) for t in suffixes)}
        if not matches:
            yield "unresolved_local_link", raw
        elif len(matches) > 1:
            yield "ambiguous_local_link", raw

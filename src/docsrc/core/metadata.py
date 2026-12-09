"""Original ingestor metadata and path-tag normalization, without persistence."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Iterable, Callable


def normalize_user_tag(value: str) -> str:
    """Canonical Obsidian tag form used by ingestion and the SQLite mirror."""
    tag = unicodedata.normalize("NFKC", str(value)).strip().lstrip("#").strip()
    tag = tag.lower()
    # Preserve explicit nested-tag structure; only remove accidental empty
    # path segments and surrounding slash whitespace.
    parts = [part.strip() for part in tag.split("/") if part.strip()]
    return "/".join(parts)


def tags_from_meta_value(value) -> list[str]:
    """Parse common Obsidian/YAML tag representations."""
    if value is None:
        return []
    if isinstance(value, list):
        items = value
    else:
        raw = str(value).strip()
        if not raw:
            return []
        if raw.startswith("[") and raw.endswith("]"):
            try:
                decoded = json.loads(raw)
                items = decoded if isinstance(decoded, list) else [decoded]
            except Exception:
                items = [x.strip() for x in raw[1:-1].split(",")]
        elif "," in raw:
            items = [x.strip() for x in raw.split(",")]
        else:
            items = [raw]

    out = []
    seen = set()
    for item in items:
        tag = normalize_user_tag(item)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def parse_cli_tags(values: list[str] | None) -> list[str]:
    out = []
    seen = set()
    for value in values or []:
        for raw in str(value).split(","):
            tag = normalize_user_tag(raw)
            if tag and tag not in seen:
                seen.add(tag)
                out.append(tag)
    return out


def normalize_path_tag_component(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip().lower()
    value = re.sub(r"[\s_]+", "-", value)
    value = re.sub(r"[^0-9a-záéíóöőúüűàèìòùâêîôûäëïöüçñß-]+", "-", value)
    return re.sub(r"-{2,}", "-", value).strip("-")


def build_path_tag_trie(tags: Iterable[str]) -> tuple[dict, int, int]:
    trie: dict = {}
    max_depth = 1
    count = 0
    for value in tags:
        canonical = normalize_user_tag(value)
        raw_parts = canonical.split("/")
        parts = [normalize_path_tag_component(p) for p in raw_parts]
        if not parts or any(not p for p in parts):
            continue

        node = trie
        for part in parts:
            node = node.setdefault(part, {})
        node["__tag__"] = canonical
        max_depth = max(max_depth, len(parts))
        count += 1

    return trie, max_depth, count


def tags_from_relpath(relpath: Path | None, trie: dict, max_depth: int, *, known_only: bool = True) -> list[str]:
    """
    Adaptively segment a source directory path into tags.

    Matching is greedy longest-match, left-to-right. Existing nested tags are
    recognized through a trie, so lookup is O(depth * max_nested_tag_depth)
    rather than O(depth * number_of_tags).

    Examples:
      no active nested tags:
        History/Hungary/WW1/file.pdf
          -> ["history", "hungary", "ww1"]

      active tag `history/ww1`:
        History/WW1/file.pdf
          -> ["history/ww1"]

      active tag `x/y`:
        Z/X/Y/file.pdf
          -> ["z", "x/y"]
    """
    if relpath is None:
        return []

    parts = []
    for part in Path(relpath).parent.parts:
        if part in {"", ".", ".."}:
            continue
        cleaned = normalize_path_tag_component(part)
        if cleaned:
            parts.append(cleaned)

    out = []
    seen = set()
    i = 0
    while i < len(parts):
        node = trie
        best_tag = None
        best_end = i

        limit = min(len(parts), i + max_depth)
        j = i
        while j < limit:
            node = node.get(parts[j])
            if node is None:
                break
            if "__tag__" in node:
                best_tag = node["__tag__"]
                best_end = j + 1
            j += 1

        if best_tag is not None:
            tag = best_tag
            i = best_end
        else:
            tag = parts[i]
            i += 1
            if known_only:
                continue

        if tag not in seen:
            seen.add(tag)
            out.append(tag)

    return out


def explicit_import_roots(
    source_args: list[str],
    *,
    primary_roots: list[Path] | None = None,
) -> list[Path]:
    """
    Return path-tag derivation roots in semantic precedence order.

    Canonical/configured raw roots come first so a directly supplied file such
    as `<raw-root>/History/file.pdf` still derives `history`. Explicit external
    directory arguments are fallback boundaries for ad-hoc directory imports.
    """
    roots = []
    seen = set()

    for root in primary_roots or []:
        p = Path(root).expanduser().resolve()
        if p not in seen:
            seen.add(p)
            roots.append(p)

    external_dirs = []
    for raw in source_args:
        p = Path(raw).expanduser()
        if p.exists() and p.is_dir():
            rp = p.resolve()
            if rp not in seen:
                external_dirs.append(rp)

    # Among external directory boundaries, the most specific matching directory
    # wins. Semantic raw roots above always retain precedence.
    for p in sorted(set(external_dirs), key=lambda x: len(x.parts), reverse=True):
        seen.add(p)
        roots.append(p)
    return roots


def source_relpath_for_import(src: Path, roots: list[Path]) -> Path | None:
    resolved = src.expanduser().resolve()
    for root in roots:
        try:
            return resolved.relative_to(root)
        except ValueError:
            continue
    return None


def effective_source_tags(explicit_tags, *, relpath, tags_from_path, derive: Callable[[Path | None], list[str]]):
    """
    Merge explicit and path-derived tags without redundant path ancestors.

    Obsidian treats a nested tag such as `x/y` as already belonging under `x`.
    Therefore, when the same import explicitly supplies `x/y`, a path-derived
    standalone `x` is redundant and is omitted.

    This only affects tags proposed by the CURRENT import. Existing note tags
    remain append-only and are never removed here.
    """
    explicit = list(explicit_tags)
    result = [(tag, "explicit") for tag in explicit]

    if tags_from_path:
        for tag in derive(relpath):
            prefix = tag.rstrip("/") + "/"
            if any(explicit_tag.startswith(prefix) for explicit_tag in explicit):
                continue
            result.append((tag, "path"))

    out = []
    seen = set()
    for tag, origin in result:
        if tag not in seen:
            seen.add(tag)
            out.append((tag, origin))
    return out

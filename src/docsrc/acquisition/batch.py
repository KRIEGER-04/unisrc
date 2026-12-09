"""Trusted local input discovery; no implicit scans outside selected roots."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Iterator

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, read_regular
from docsrc.core.models import AcquisitionRequest, Artifact
from .dispatch import FILE_MEDIA, FILE_PROFILES, UnsupportedProfile

MAX_ENTRIES = 10000
MAX_DEPTH = 32


@dataclass(frozen=True)
class LocalInput:
    label: str
    path: Path
    error: str | None = None


def discover(selected: Path, excluded: tuple[Path, ...]) -> Iterator[LocalInput]:
    selected = selected.expanduser()
    if selected.is_symlink():
        yield LocalInput(str(selected), selected, "symbolic link skipped")
        return
    selected = selected.resolve()
    def managed(path: Path) -> bool:
        return any(path == root or root in path.parents for root in excluded)
    if managed(selected):
        yield LocalInput(str(selected), selected, "managed state/library path excluded")
        return
    if not selected.is_dir():
        yield LocalInput(str(selected), selected)
        return
    seen = 0
    def walk(root: Path, depth: int) -> Iterator[LocalInput]:
        nonlocal seen
        if depth > MAX_DEPTH:
            yield LocalInput(str(root), root, "directory nesting limit exceeded")
            return
        try:
            with os.scandir(root) as entries:
                children = []
                for entry in entries:
                    seen += 1
                    if seen > MAX_ENTRIES:
                        raise CoreError("directory batch entry limit exceeded")
                    children.append(entry)
            for entry in sorted(children, key=lambda e: e.name):
                path = Path(entry.path)
                if entry.name.startswith(".") or entry.name in {"__MACOSX", "Thumbs.db", "desktop.ini"} or managed(path):
                    continue
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    yield from walk(path, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    yield LocalInput(str(path), path)
        except OSError:
            yield LocalInput(str(root), root, "cannot enumerate directory")
    yield from walk(selected, 0)


def file_request(path: Path, profile: str, tags: tuple[str, ...], reprocess: bool, *,
                 preserve_layout: bool = False, page_markers: bool = False,
                 sections: bool = False, vision_model: str | None = None,
                 language: str | None = None, transcription_model: str | None = None,
                 continuous_context: bool = False, relative_path: str | None = None) -> AcquisitionRequest:
    suffix = path.suffix.lower()
    if suffix not in FILE_PROFILES:
        raise UnsupportedProfile("unsupported file format")
    if path.resolve() != path or not stat.S_ISREG(path.lstat().st_mode):
        raise CoreError("expected a regular local file")
    data = read_regular(path, MAX_ARTIFACT_BYTES)
    asset = Artifact("original", path.name, FILE_MEDIA.get(suffix, "application/octet-stream"), data)
    return AcquisitionRequest(profile=profile, file=asset, tags=tags, reprocess=reprocess,
                              preserve_layout=preserve_layout, page_markers=page_markers, sections=sections,
                              vision_model=vision_model, language=language,
                              transcription_model=transcription_model, continuous_context=continuous_context,
                              relative_path=relative_path)

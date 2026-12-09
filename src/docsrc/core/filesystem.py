"""Bounded, exact-byte managed filesystem operations (local POSIX filesystems)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile

from .commands import IntegrityError

MAX_ARTIFACT_BYTES = 25 * 1024 * 1024
MAX_PACKET_BYTES = 100 * 1024 * 1024
# Managed Markdown includes a bounded metadata header in addition to the body.
MAX_MANAGED_BYTES = MAX_ARTIFACT_BYTES + 1024 * 1024


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def checked_dir(path: Path, *, create: bool = False, mode: int = 0o700) -> None:
    if create:
        try:
            path.mkdir(mode=mode)
            fsync_dir(path.parent)
        except FileExistsError:
            pass
    try:
        st = path.lstat()
    except FileNotFoundError as exc:
        raise IntegrityError("managed directory is missing") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise IntegrityError("managed directory is not a regular directory")


def managed_path(root: Path, relative: str, *, create_parents: bool = False) -> Path:
    p = PurePosixPath(relative)
    if (p.is_absolute() or not p.parts or p.as_posix() != relative
            or any(x in {".", ".."} for x in p.parts) or "\\" in relative):
        raise IntegrityError("invalid managed relative path")
    checked_dir(root)
    parent = root
    for part in p.parts[:-1]:
        parent = parent / part
        checked_dir(parent, create=create_parents)
    return parent / p.parts[-1]


def read_regular(path: Path, limit: int = MAX_MANAGED_BYTES) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                raise IntegrityError("expected a bounded regular file")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if (len(data) > limit or len(data) != before.st_size
                    or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise IntegrityError("file changed while reading or exceeds limit")
            return data
    except OSError as exc:
        raise IntegrityError("cannot safely read managed or supplied file") from exc


def verify(path: Path, digest: str, size: int) -> bytes:
    data = read_regular(path)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise IntegrityError("managed file does not match its manifest")
    return data


def write_new(path: Path, data: bytes) -> None:
    """Publish flushed bytes without ever replacing an existing path."""
    fd, name = tempfile.mkstemp(prefix=".docsrc-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path, follow_symlinks=False)
        fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)
        fsync_dir(path.parent)

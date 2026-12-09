"""Collection selection for the trusted local operator.

The local OS user owns the installation. Never use local_collection_actor
to elevate an HTTP or consumer credential; those require explicit grants.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import sqlite3

from .commands import Actor, Conflict, CoreError, LOCAL_OWNER
from .filesystem import checked_dir

# Collection IDs are also managed path components and portable identifiers.
_COLLECTION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def list_collections(db: sqlite3.Connection) -> list[str]:
    """Only for the installation owner, not untrusted API clients."""
    return [row[0] for row in db.execute("SELECT id FROM collections ORDER BY id")]


def validate_collection_id(collection: str) -> str:
    if not _COLLECTION_ID.fullmatch(collection):
        raise CoreError("collection ID must be 1-64 lowercase ASCII letters, digits, underscores or hyphens, starting with a letter or digit")
    return collection


def select_collection(allowed: frozenset[str], explicit: str | None = None, *,
                      library: Path | None = None, cwd: Path | None = None) -> str:
    """Resolve a destination without guessing between authorized collections."""
    if explicit is not None:
        if explicit not in allowed:
            raise CoreError("unknown or unauthorized collection")
        return explicit
    if library is not None and cwd is not None:
        # Resolve actual paths rather than infer from a similarly named
        # directory outside the bound library (including symlink aliases).
        try:
            parts = cwd.resolve(strict=True).relative_to(library.resolve(strict=True)).parts
        except (ValueError, OSError):
            parts = ()
        if parts and parts[0] in allowed:
            return parts[0]
    if len(allowed) == 1:
        return next(iter(allowed))
    raise CoreError("select a collection explicitly; available: " + ", ".join(sorted(allowed)))


def local_installation_actor(db: sqlite3.Connection) -> Actor:
    """All registered collections, for trusted installation-wide operations."""
    return replace(LOCAL_OWNER, collections=frozenset(list_collections(db)))


def create_collection(db: sqlite3.Connection, collection: str, *, library: Path | None = None) -> str:
    """Idempotently create an empty domain collection under writer authority."""
    validate_collection_id(collection)
    if library is not None:
        checked_dir(library / collection, create=True)
    with db:
        db.execute("INSERT INTO collections(id) VALUES (?) ON CONFLICT(id) DO NOTHING", (collection,))
    return collection


def local_collection_actor(db: sqlite3.Connection, collection: str) -> Actor:
    """Select exactly one existing collection for trusted local CLI execution."""
    if not _COLLECTION_ID.fullmatch(collection) or not db.execute(
        "SELECT 1 FROM collections WHERE id=?", (collection,)
    ).fetchone():
        raise CoreError("unknown or invalid collection")
    return replace(LOCAL_OWNER, collections=frozenset({collection}))

def require_collection_writable(db: sqlite3.Connection, collection: str) -> None:
    """Fail before provider calls, file writes or lifecycle changes."""
    if db.execute("SELECT 1 FROM collection_transfers WHERE collection=?", (collection,)).fetchone():
        raise Conflict("collection is read-only during or after transfer")

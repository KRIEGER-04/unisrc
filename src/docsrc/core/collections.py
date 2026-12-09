"""Collection selection for the trusted local operator.

The local OS user owns the installation. Never use local_collection_actor
to elevate an HTTP or consumer credential; those require explicit grants.
"""
from __future__ import annotations

from dataclasses import replace
import re
import sqlite3

from .commands import Actor, CoreError, LOCAL_OWNER

# Collection IDs are also managed path components and portable identifiers.
_COLLECTION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def list_collections(db: sqlite3.Connection) -> list[str]:
    """Only for the installation owner, not untrusted API clients."""
    return [row[0] for row in db.execute("SELECT id FROM collections ORDER BY id")]


def create_collection(db: sqlite3.Connection, collection: str) -> str:
    """Idempotently create an empty domain collection under writer authority."""
    if not _COLLECTION_ID.fullmatch(collection):
        raise CoreError("collection ID must be 1-64 lowercase ASCII letters, digits, underscores or hyphens, starting with a letter or digit")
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

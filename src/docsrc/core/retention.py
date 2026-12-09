"""Shared visibility and non-content suppression fences."""
from __future__ import annotations

import sqlite3
from .commands import Conflict, CoreError
from .models import SourceIdentity, fingerprint


def identity_digest(identity: SourceIdentity) -> str:
    return fingerprint({"namespace":identity.namespace,"external_id":identity.external_id})


def require_identity(db: sqlite3.Connection, collection: str, identity: SourceIdentity) -> None:
    if db.execute("SELECT 1 FROM suppressed_identities WHERE collection=? AND digest=?",
                  (collection,identity_digest(identity))).fetchone():
        raise Conflict("source identity was explicitly deleted; automatic readmission is suppressed")


def require_request(db: sqlite3.Connection, actor: str, collection: str, request_id: str) -> None:
    if db.execute("SELECT 1 FROM revoked_requests WHERE actor=? AND collection=? AND id=?",
                  (actor,collection,request_id)).fetchone():
        raise Conflict("request was revoked by source deletion")


def require_cache(db: sqlite3.Connection, collection: str, key: str | None) -> None:
    if key is not None and db.execute("SELECT 1 FROM suppressed_acquisitions WHERE collection=? AND cache_key=?",
                                    (collection,key)).fetchone():
        raise Conflict("acquisition was explicitly deleted; automatic readmission is suppressed")


def require_active(db: sqlite3.Connection, source_id: str, collection: str) -> None:
    row = db.execute("SELECT visibility FROM sources WHERE id=? AND collection=?",
                     (source_id,collection)).fetchone()
    if row is None or row["visibility"]!="active":
        raise CoreError("source unavailable or withdrawn")


def require_no_deletion(db: sqlite3.Connection, collection: str) -> None:
    if db.execute("SELECT 1 FROM deletion_operations WHERE collection=? AND status='pending'",
                  (collection,)).fetchone():
        raise Conflict("collection has an unfinished deletion; resume it first")

"""Source-independent save, recovery and verified reads.

First vertical slice: initial versions, exact duplicates and request replay.
Changed revisions are explicitly refused until safe version replacement is added.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any
from uuid import uuid4

from .commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, Receipt
from .filesystem import (
    MAX_ARTIFACT_BYTES, MAX_MANAGED_BYTES, MAX_PACKET_BYTES, checked_dir,
    fsync_dir, managed_path, verify, write_new,
)
from .installation import Installation
from .models import AdmissionPolicy, DocumentPacket, fingerprint, sha256

# The Markdown role is reserved for the canonical note.
MARKDOWN_ROLE = "markdown"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _asset_name(name: str, index: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:100].strip(".") or "asset"
    return f"{index:04d}-{safe}"


def packet_fingerprint(packet: DocumentPacket) -> str:
    if len(packet.markdown) > MAX_ARTIFACT_BYTES or len(packet.assets) > 64:
        raise CoreError("packet exceeds size or artifact count limit")
    if (sum(len(a.data) for a in packet.assets) + len(packet.markdown) > MAX_PACKET_BYTES
            or any(len(a.data) > MAX_ARTIFACT_BYTES for a in packet.assets)):
        raise CoreError("packet exceeds byte limit")
    if any(a.role == MARKDOWN_ROLE for a in packet.assets):
        raise ValueError("the markdown artifact role is reserved")
    if len(packet.provenance.producer) > 128 or len(packet.provenance.detail.encode()) > 4096:
        raise ValueError("provenance exceeds limit")
    return fingerprint({
        "identity": asdict(packet.identity),
        "metadata": asdict(packet.metadata),
        "coverage": packet.coverage,
        "markdown": sha256(packet.markdown),
        "assets": [a.manifest() for a in sorted(packet.assets, key=lambda a: (a.role, a.name))],
    })


def _note(packet: DocumentPacket, source_id: str, version_id: str,
          assets: list[dict[str, Any]]) -> bytes:
    fields = {
        "docsrc_source_id": source_id,
        "docsrc_version_id": version_id,
        "source_namespace": packet.identity.namespace,
        "source_external_id": packet.identity.external_id,
        **asdict(packet.metadata),
        "coverage": packet.coverage,
        "producer": packet.provenance.producer,
        "observed_at": packet.provenance.observed_at.isoformat(),
        "assets": [{**{k: a[k] for k in ("role", "name", "sha256", "size")},
                    "path": a["relative_to_note"]} for a in assets],
    }
    # JSON scalars/arrays are valid YAML flow values. Escape line breaks and
    # non-ASCII control characters; do not interpolate arbitrary YAML keys.
    header = "---\n" + "".join(f"{key}: {_json(value)}\n" for key, value in fields.items()) + "---\n\n"
    data = header.encode() + packet.markdown
    if len(data) > MAX_MANAGED_BYTES:
        raise CoreError("managed Markdown exceeds byte limit")
    return data


class Library:
    """Use only while holding the installation writer lock."""

    def __init__(self, installation: Installation, db: sqlite3.Connection):
        self.installation = installation
        self.db = db

    def _artifacts(self, version: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM artifacts WHERE version_id=? ORDER BY role,name", (version,)
        ).fetchall()

    def _verify_version(self, version: str) -> None:
        rows = self._artifacts(version)
        if not any(row["role"] == MARKDOWN_ROLE for row in rows):
            raise IntegrityError("accepted version has no canonical Markdown")
        for row in rows:
            verify(managed_path(self.installation.library, row["path"]), row["sha256"], row["size"])

    def _receipt(self, actor: Actor, collection: str, request_id: str) -> Receipt:
        row = self.db.execute(
            """SELECT r.status, v.source_id, r.version_id, a.path, a.sha256
               FROM requests r JOIN versions v ON v.id=r.version_id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               WHERE r.actor=? AND r.collection=? AND r.id=?""",
            (actor.id, collection, request_id),
        ).fetchone()
        if row is None:
            raise IntegrityError("receipt is not finalized")
        self._verify_version(row["version_id"])
        return Receipt(request_id, row["status"], row["source_id"], row["version_id"],
                       row["path"], row["sha256"])

    def _observe(self, actor: str, collection: str, request_id: str,
                 version: str, provenance: dict[str, str]) -> None:
        self.db.execute(
            "INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?)",
            (actor, collection, request_id, version, provenance["producer"],
             provenance["observed_at"], provenance["detail"]),
        )

    def save(self, actor: Actor, request: IntakeRequest) -> Receipt:
        actor.require(request.collection, save=True)
        if request.admission != AdmissionPolicy.AUTO_SAVE or not isinstance(request.input, DocumentPacket):
            raise CoreError("this slice supports finalized Save packets only")
        self.recover()
        packet = request.input
        content_key = packet_fingerprint(packet)
        provenance = {
            "producer": packet.provenance.producer,
            "observed_at": packet.provenance.observed_at.isoformat(),
            "detail": packet.provenance.detail,
        }
        binding = fingerprint({"content": content_key, "admission": request.admission.value,
                               "producer": provenance["producer"], "detail": provenance["detail"]})
        args = (actor.id, request.collection, request.request_id)
        prior = self.db.execute(
            "SELECT * FROM requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone()
        if prior:
            if prior["binding"] != binding:
                raise Conflict("request ID already binds different content or policy")
            return self._receipt(actor, request.collection, request.request_id)
        source = self.db.execute(
            "SELECT id FROM sources WHERE collection=? AND namespace=? AND external_id=?",
            (request.collection, packet.identity.namespace, packet.identity.external_id),
        ).fetchone()
        if source:
            version = self.db.execute(
                "SELECT id FROM versions WHERE source_id=? AND fingerprint=?",
                (source["id"], content_key),
            ).fetchone()
            if version is None:
                raise Conflict("changed source requires version reconciliation; no files changed")
            self._verify_version(version["id"])
            with self.db:
                self.db.execute(
                    "INSERT INTO requests VALUES (?, ?, ?, ?, 'duplicate', ?, NULL)",
                    (*args, binding, version["id"]),
                )
                self._observe(*args, version["id"], provenance)
            return self._receipt(actor, request.collection, request.request_id)
        if not self.db.execute("SELECT 1 FROM collections WHERE id=?", (request.collection,)).fetchone():
            raise CoreError("unknown collection")
        source_id, version_id, op = uuid4().hex, uuid4().hex, uuid4().hex
        base = f"reference/{packet.identity.namespace}/{source_id}"
        manifest: list[dict[str, Any]] = []
        contents: list[bytes] = []
        for index, asset in enumerate(sorted(packet.assets, key=lambda a: (a.role, a.name))):
            relative = f"assets/{_asset_name(asset.name, index)}"
            manifest.append({"role": asset.role, "name": asset.name, "media_type": asset.media_type,
                             "path": f"{base}/{relative}", "relative_to_note": relative,
                             "sha256": asset.digest, "size": len(asset.data)})
            contents.append(asset.data)
        markdown = _note(packet, source_id, version_id, manifest)
        manifest.append({"role": MARKDOWN_ROLE, "name": "document.md", "media_type": "text/markdown",
                         "path": f"{base}/document.md", "sha256": sha256(markdown),
                         "size": len(markdown)})
        contents.append(markdown)
        work = self.installation.work / op
        work.mkdir(mode=0o700)
        fsync_dir(work.parent)
        for index, (entry, content) in enumerate(zip(manifest, contents, strict=True)):
            target = managed_path(self.installation.library, entry["path"], create_parents=True)
            if os.path.lexists(target):
                raise Conflict("refusing to adopt an untracked file")
            write_new(work / str(index), content)
        plan = {
            "actor": actor.id, "collection": request.collection, "request_id": request.request_id,
            "source_id": source_id, "version_id": version_id, "identity": asdict(packet.identity),
            "fingerprint": content_key, "metadata": asdict(packet.metadata), "coverage": packet.coverage,
            "provenance": provenance, "accepted_at": datetime.now(timezone.utc).isoformat(),
            "manifest": manifest,
        }
        # The committed intent binds the exact prepared files before publication.
        with self.db:
            self.db.execute("INSERT INTO requests VALUES (?, ?, ?, ?, 'pending', NULL, ?)",
                            (*args, binding, op))
            self.db.execute("INSERT INTO save_intents VALUES (?, ?)", (op, _json(plan)))
        self._finish(op, plan)
        return self._receipt(actor, request.collection, request.request_id)

    def _finish(self, op: str, plan: dict[str, Any]) -> None:
        work = self.installation.work / op
        checked_dir(work)
        for index, entry in enumerate(plan["manifest"]):
            target = managed_path(self.installation.library, entry["path"], create_parents=True)
            if not os.path.lexists(target):
                prepared = verify(work / str(index), entry["sha256"], entry["size"])
                try:
                    write_new(target, prepared)
                except FileExistsError:
                    pass
            verify(target, entry["sha256"], entry["size"])
            fsync_dir(target.parent)
        args = (plan["actor"], plan["collection"], plan["request_id"])
        with self.db:
            self.db.execute("INSERT INTO sources VALUES (?, ?, ?, ?)",
                            (plan["source_id"], plan["collection"], plan["identity"]["namespace"],
                             plan["identity"]["external_id"]))
            self.db.execute("INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?)",
                            (plan["version_id"], plan["source_id"], plan["fingerprint"],
                             _json(plan["metadata"]), plan["coverage"], plan["accepted_at"]))
            for entry in plan["manifest"]:
                self.db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (plan["version_id"], entry["role"], entry["name"], entry["media_type"],
                                 entry["path"], entry["sha256"], entry["size"]))
            changed = self.db.execute(
                """UPDATE requests SET status='saved',version_id=?
                   WHERE actor=? AND collection=? AND id=? AND status='pending' AND operation_id=?""",
                (plan["version_id"], *args, op),
            ).rowcount
            if changed != 1:
                raise IntegrityError("save intent no longer owns its request")
            self._observe(*args, plan["version_id"], plan["provenance"])
            self.db.execute("DELETE FROM save_intents WHERE id=?", (op,))
        self._cleanup(op)

    def _cleanup(self, op: str) -> None:
        work = self.installation.work / op
        if os.path.lexists(work):
            checked_dir(work)
            # Only committed operations are cleaned, never arbitrary work dirs.
            shutil.rmtree(work)
            fsync_dir(work.parent)

    def recover(self) -> None:
        for row in self.db.execute("SELECT id,plan FROM save_intents ORDER BY id").fetchall():
            self._finish(row["id"], json.loads(row["plan"]))
        for row in self.db.execute(
            "SELECT operation_id FROM requests WHERE status='saved' AND operation_id IS NOT NULL"
        ):
            self._cleanup(row["operation_id"])

    def list(self, actor: Actor, collection: str = "reference") -> list[dict[str, Any]]:
        actor.require(collection)
        rows = self.db.execute(
            """SELECT s.id AS source_id, s.namespace, s.external_id, v.id AS version_id,
                      v.coverage,v.metadata,v.accepted_at,a.path AS markdown_path,a.sha256 AS markdown_sha256
               FROM sources s JOIN versions v ON s.id=v.source_id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               WHERE s.collection=? ORDER BY v.accepted_at DESC, s.id LIMIT 1000""", (collection,)
        )
        return [{**dict(row), "metadata": json.loads(row["metadata"])} for row in rows]

    def read_markdown(self, actor: Actor, source_id: str, collection: str = "reference") -> bytes:
        actor.require(collection)
        row = self.db.execute(
            """SELECT a.path,a.sha256,a.size FROM sources s JOIN versions v ON v.source_id=s.id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               WHERE s.collection=? AND s.id=?""", (collection, source_id)
        ).fetchone()
        if row is None:
            raise CoreError("unknown source")
        return verify(managed_path(self.installation.library, row["path"]), row["sha256"], row["size"])

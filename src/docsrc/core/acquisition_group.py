"""One recoverable acquisition result with several ordinary Save commands.

The private work directory holds exact prepared bytes once per digest. The
registry records the immutable output plan before any child save. Each child
uses the normal Library.save lifecycle and receipts; no second library writer.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from .commands import Actor, CoreError, IntegrityError, IntakeRequest, MultiReceipt
from .filesystem import MAX_PACKET_BYTES, checked_dir, fsync_dir, verify, write_new
from .library import Library, packet_fingerprint
from .models import Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity, fingerprint, sha256


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _store_packets(library: Library, packets: tuple[DocumentPacket, ...]) -> tuple[str, list[dict]]:
    if not 1 <= len(packets) <= 100 or len({p.identity for p in packets}) != len(packets):
        raise CoreError("invalid multi-document result count or duplicate identity")
    blobs: dict[str, bytes] = {}
    plan = []
    for packet in packets:
        packet_fingerprint(packet)
        def store(data: bytes) -> dict:
            digest = sha256(data)
            blobs.setdefault(digest, data)
            return {"sha256": digest, "size": len(data)}
        plan.append({
            "identity": asdict(packet.identity), "metadata": asdict(packet.metadata),
            "coverage": packet.coverage, "markdown": store(packet.markdown),
            "provenance": {**asdict(packet.provenance), "observed_at": packet.provenance.observed_at.isoformat()},
            "assets": [{"role": a.role, "name": a.name, "media_type": a.media_type, **store(a.data)}
                       for a in packet.assets],
            "observation_assets": [{"role": a.role, "name": a.name, "media_type": a.media_type, **store(a.data)}
                                   for a in packet.observation_assets],
        })
    if sum(map(len, blobs.values())) > MAX_PACKET_BYTES:
        raise CoreError("multi-document result exceeds private byte budget")
    work_id = "group-" + uuid4().hex
    work = library.installation.work / work_id
    work.mkdir(mode=0o700)
    fsync_dir(work.parent)
    for digest, data in blobs.items():
        write_new(work / digest, data)
    return work_id, plan


def _read_packet(work: Path, plan: dict) -> DocumentPacket:
    checked_dir(work)
    def read(entry: dict) -> bytes:
        return verify(work / entry["sha256"], entry["sha256"], entry["size"])
    p = plan["provenance"]
    metadata = plan["metadata"]
    return DocumentPacket(
        SourceIdentity(**plan["identity"]),
        DocumentMetadata(**{**metadata, "authors": tuple(metadata["authors"]), "tags": tuple(metadata["tags"])}),
        read(plan["markdown"]),
        tuple(Artifact(a["role"], a["name"], a["media_type"], read(a)) for a in plan["assets"]),
        plan["coverage"], Provenance(p["producer"], datetime.fromisoformat(p["observed_at"]), p["detail"]),
        tuple(Artifact(a["role"], a["name"], a["media_type"], read(a)) for a in plan["observation_assets"]),
    )


def group_row(library: Library, actor: Actor, command: IntakeRequest):
    return library.db.execute(
        "SELECT * FROM acquisition_groups WHERE actor=? AND collection=? AND id=?",
        (actor.id, command.collection, command.request_id),
    ).fetchone()


def cached_plan(library: Library, collection: str, cache_key: str) -> list[dict] | None:
    group = library.db.execute(
        """SELECT g.actor,g.id FROM acquisition_groups g JOIN acquisition_requests a
           ON (g.actor,g.collection,g.id)=(a.actor,a.collection,a.id)
           WHERE g.collection=? AND a.cache_key=? AND g.completed_at IS NOT NULL
           ORDER BY g.completed_at DESC,g.id LIMIT 1""", (collection, cache_key),
    ).fetchone()
    if group is None:
        return None
    rows = library.db.execute(
        """SELECT r.version_id,o.observed_namespace,o.observed_external_id
           FROM acquisition_requests a JOIN requests r ON (a.actor,a.collection,a.id)=(r.actor,r.collection,r.id)
           JOIN observations o ON (r.actor,r.collection,r.id)=(o.actor,o.collection,o.request_id)
           WHERE a.actor=? AND a.collection=? AND a.parent_id=? ORDER BY a.ordinal""",
        (group["actor"], collection, group["id"]),
    ).fetchall()
    if not rows:
        raise IntegrityError("completed acquisition group has no receipts")
    return [{"cached_version": r["version_id"], "identity": {"namespace": r["observed_namespace"],
                                                               "external_id": r["observed_external_id"]}}
            for r in rows]


def create_group(library: Library, actor: Actor, command: IntakeRequest, binding: str,
                 *, packets: tuple[DocumentPacket, ...] | None = None,
                 cached: list[dict] | None = None) -> MultiReceipt:
    if (packets is None) == (cached is None):
        raise ValueError("exactly one prepared or cached group is required")
    work_id, plan = _store_packets(library, packets) if packets is not None else (None, cached)
    assert plan
    args = (actor.id, command.collection, command.request_id)
    with library.db:
        library.db.execute("INSERT INTO acquisition_groups VALUES (?, ?, ?, ?, ?, NULL)",
                           (*args, work_id, _json(plan)))
        for ordinal, _ in enumerate(plan, 1):
            child = "output-" + uuid4().hex
            child_binding = fingerprint({"parent": binding, "ordinal": ordinal})
            library.db.execute(
                """INSERT INTO acquisition_requests(actor,collection,id,binding,cache_key,parent_id,ordinal)
                   VALUES (?, ?, ?, ?, NULL, ?, ?)""",
                (actor.id, command.collection, child, child_binding, command.request_id, ordinal),
            )
    return finish_group(library, actor, command)


def finish_group(library: Library, actor: Actor, command: IntakeRequest) -> MultiReceipt:
    actor.require(command.collection, save=True)
    args = (actor.id, command.collection, command.request_id)
    group = group_row(library, actor, command)
    if group is None:
        raise IntegrityError("missing acquisition group")
    plan = json.loads(group["plan"])
    children = library.db.execute(
        "SELECT id,binding,ordinal FROM acquisition_requests WHERE actor=? AND collection=? AND parent_id=? ORDER BY ordinal",
        args,
    ).fetchall()
    if not plan or len(plan) != len(children):
        raise IntegrityError("acquisition group output plan mismatch")
    work = library.installation.work / group["work_id"] if group["work_id"] else None
    results = []
    try:
        for child, entry in zip(children, plan, strict=True):
            prior = library.db.execute(
                "SELECT 1 FROM requests WHERE actor=? AND collection=? AND id=?",
                (actor.id, command.collection, child["id"]),
            ).fetchone()
            if prior:
                receipt = library.receipt(actor, command.collection, child["id"])
            elif group["completed_at"]:
                raise IntegrityError("completed acquisition group lost a child receipt")
            elif "cached_version" in entry:
                receipt = library.reuse_acquisition(actor, command.collection, child["id"], child["binding"],
                                                    entry["cached_version"], SourceIdentity(**entry["identity"]))
            else:
                if work is None:
                    raise IntegrityError("missing prepared acquisition bytes")
                packet = _read_packet(work, entry)
                receipt = library.save(actor, IntakeRequest(child["id"], command.collection, command.admission, packet),
                                       acquisition_binding=child["binding"])
            results.append(receipt)
    except Exception as exc:
        raise IntegrityError(f"acquisition group incomplete ({len(results)}/{len(children)} outputs); retry the same request ID") from exc
    if group["completed_at"] is None:
        with library.db:
            library.db.execute("UPDATE acquisition_groups SET completed_at=? WHERE actor=? AND collection=? AND id=?",
                               (datetime.now(timezone.utc).isoformat(), *args))
    if work is not None and os.path.lexists(work):
        checked_dir(work)
        shutil.rmtree(work)
        fsync_dir(work.parent)
    return MultiReceipt(command.request_id, "saved" if any(r.status == "saved" for r in results) else "duplicate", tuple(results))

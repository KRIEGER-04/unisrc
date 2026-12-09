"""Recover a typed representation from exact registered version bytes."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import PurePosixPath
import posixpath
import re
from typing import TYPE_CHECKING

from .commands import CoreError, IntegrityError
from .filesystem import verify
from .models import Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity

if TYPE_CHECKING:
    from .library import Library


def read_packet(library: Library, source_id: str, version_id: str) -> DocumentPacket:
    """Internal boundary; callers must authorize the collection first."""
    row = library.db.execute("SELECT * FROM versions WHERE source_id=? AND id=?",
                             (source_id, version_id)).fetchone()
    if row is None:
        raise CoreError("unknown source version")
    artifacts = library._artifacts(version_id)
    note = next((a for a in artifacts if a["role"] == "markdown"), None)
    if note is None:
        raise IntegrityError("accepted version has no canonical Markdown")
    content = verify(library._path(note["path"]), note["sha256"], note["size"]).decode("utf-8")
    if not content.startswith("---\n") or "\n---\n\n" not in content:
        raise IntegrityError("managed version lacks its canonical metadata header")
    header, body = content.split("\n---\n\n", 1)
    try:
        fields = {key: json.loads(value) for line in header.splitlines()[1:]
                  for key, value in [line.split(": ", 1)]}
        identity = SourceIdentity(fields["source_namespace"], fields["source_external_id"])
        if fields["docsrc_source_id"] != source_id or fields["docsrc_version_id"] != version_id:
            raise IntegrityError("managed version identity mismatch")
    except (KeyError, ValueError) as exc:
        raise IntegrityError("invalid managed version header") from exc
    base = str(PurePosixPath(note["path"]).parent)
    paths = {posixpath.relpath(a["path"], base): a["sha256"] for a in artifacts if a["role"] != "markdown"}
    body = re.sub(r"(?<=\]\()([^)\n]+)(?=\))",
                  lambda m: "docsrc-asset:" + paths[m[1]] if m[1] in paths else m[1], body)
    assets = tuple(Artifact(a["role"], a["name"], a["media_type"],
                            verify(library._path(a["path"]), a["sha256"], a["size"]))
                   for a in artifacts if a["role"] != "markdown")
    metadata = json.loads(row["metadata"])
    return DocumentPacket(identity,
        DocumentMetadata(**{**metadata, "authors": tuple(metadata["authors"]), "tags": tuple(metadata["tags"])}),
        body.encode(), assets, row["coverage"], Provenance("registered-version", datetime.now(timezone.utc)))

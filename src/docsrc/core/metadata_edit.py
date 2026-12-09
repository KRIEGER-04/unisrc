"""Explicit metadata-only corrections using the normal version lifecycle."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .catalog import date_bounds
from .commands import Actor, Conflict, CoreError, IntakeRequest, Receipt
from .library import packet_fingerprint
from .models import AdmissionPolicy, Provenance
from .representation import read_packet

if TYPE_CHECKING:
    from .library import Library


@dataclass(frozen=True)
class MetadataEdit:
    source_id: str
    expected_version: str
    request_id: str
    title: str | None = None
    authors: tuple[str, ...] | None = None
    tags: tuple[str, ...] | None = None
    published_at: str | None = None
    clear_date: bool = False

    def __post_init__(self) -> None:
        if self.clear_date and self.published_at is not None:
            raise ValueError("choose a publication date or clear it")
        if self.published_at is not None and not date_bounds(self.published_at)[0]:
            raise ValueError("publication date must have a known valid year, month or day")
        if all(v is None for v in (self.title,self.authors,self.tags,self.published_at)) and not self.clear_date:
            raise ValueError("no metadata changes supplied")


def correct_metadata(library: Library, actor: Actor, edit: MetadataEdit,
                     collection: str = "reference") -> Receipt:
    actor.require(collection,save=True)
    if not actor.can_manage_identity:
        raise CoreError("metadata management is not authorized")
    library.recover()
    source = library.db.execute("SELECT * FROM sources WHERE id=? AND collection=?",
                                (edit.source_id,collection)).fetchone()
    if source is None or source["visibility"]!="active":
        raise CoreError("source unavailable or withdrawn")
    prior = library.db.execute("SELECT 1 FROM requests WHERE actor=? AND collection=? AND id=?",
                               (actor.id,collection,edit.request_id)).fetchone()
    if not prior and source["current_version_id"] != edit.expected_version:
        raise Conflict("current version changed; inspect before correcting metadata")
    packet = read_packet(library,edit.source_id,edit.expected_version)
    changes = {key:value for key,value in (("title",edit.title),("authors",edit.authors),("tags",edit.tags),
               ("published_at",edit.published_at)) if value is not None}
    if edit.clear_date:
        changes["published_at"]=None
    packet = replace(packet,metadata=replace(packet.metadata,**changes),
                     provenance=Provenance("metadata-reconcile",datetime.now(timezone.utc),
                                           "explicit correction of "+edit.expected_version))
    if not prior:
        match = library.db.execute("SELECT id FROM versions WHERE source_id=? AND fingerprint=?",
                                   (edit.source_id,packet_fingerprint(packet))).fetchone()
        if match and match["id"] != edit.expected_version:
            raise Conflict("correction matches a historical version; explicit version restoration is not supported")
    # The same request binds the exact base version, fields and artifact
    # digests, and is replayable even after later accepted revisions.
    return library.save(actor,IntakeRequest(edit.request_id,collection,AdmissionPolicy.AUTO_SAVE,packet))

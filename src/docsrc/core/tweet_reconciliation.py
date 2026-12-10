"""Source-specific identity resolution on the shared registry.

All matching and evidence preference rules come from the original ingestor.
This module selects/combines packets; Library owns writes and version history.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import PurePosixPath
import posixpath
import re
from typing import TYPE_CHECKING

from docsrc.acquisition.images import screenshot_match, screenshot_text, with_screenshot_links
from docsrc.acquisition.screenshot import merge_screenshot_observations
from docsrc.acquisition.tweet_identity import unique_tweet_match
from .commands import Conflict, IntegrityError
from .filesystem import verify
from .representation import read_packet
from .models import Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity

if TYPE_CHECKING:
    from .library import Library


def _object(packet: DocumentPacket, role: str) -> dict:
    matches = [a for a in packet.assets if a.role == role]
    if len(matches) != 1:
        raise IntegrityError("tweet packet lacks its unique identity projection")
    value = json.loads(matches[0].data)
    if not isinstance(value, dict):
        raise IntegrityError("invalid tweet identity projection")
    return value


def candidate(packet: DocumentPacket) -> tuple[dict | None, bool]:
    if packet.provenance.producer=="legacy-ingest-tweet":
        # Import a verified legacy ID/projection through ordinary Save. Do not
        # fuzzy-merge a legacy packet with a pre-existing unrelated source.
        match=_object(packet,"legacy_tweet_identity")
        if (packet.identity.namespace=="tweet_status" and match.get("status_id")!=packet.identity.external_id
                or packet.identity.namespace=="tweet_screenshot" and match.get("status_id")):
            raise IntegrityError("legacy tweet identity projection differs from source")
        return match,False
    if packet.identity.namespace == "tweet_status" and packet.provenance.producer == "native-tweet-fetch":
        match = _object(packet, "tweet_identity")
        if match.get("status_id") != packet.identity.external_id:
            raise IntegrityError("live tweet evidence has a different status ID")
        return match, True
    if packet.identity.namespace == "tweet_screenshot" and packet.provenance.producer == "native-tweet-screenshot":
        post = _object(packet, "screenshot_projection")
        return screenshot_match(post), not post.get("ambiguous_identity", False)
    return None, False


def choose_source(library: Library, collection: str, packet: DocumentPacket, source):
    match, cross_match = candidate(packet)
    if match is None:
        return source, None, None
    if source is None and cross_match and match.get("author_key") and match.get("timestamp_date"):
        rows = library.db.execute(
            """SELECT t.* FROM tweet_match_index t JOIN sources s ON s.id=t.source_id
               WHERE s.collection=? AND t.author_key=? AND t.timestamp_date=?""",
            (collection, match["author_key"], match["timestamp_date"]),
        ).fetchall()
        chosen, score = unique_tweet_match(match, [dict(row) for row in rows])
        if chosen:
            source = library.db.execute("SELECT * FROM sources WHERE id=? AND collection=?",
                                        (chosen["source_id"], collection)).fetchone()
            return source, match, f"original conservative tweet matcher (score {score:.3f})"
    return source, match, None


def _current(library: Library, source) -> tuple[DocumentPacket, dict | None]:
    packet = read_packet(library, source["id"], source["current_version_id"])
    match = library.db.execute("SELECT * FROM tweet_match_index WHERE source_id=?", (source["id"],)).fetchone()
    return packet, dict(match) if match else None


def _screenshots(assets: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
    return tuple(a for a in assets if a.role in {"vision_response", "screenshot_extraction", "vision_attempts"} or
                 (a.role == "original" and a.media_type.startswith("image/")))


def _union(*groups: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
    """Union exact evidence; retain distinct bytes even on logical-name collision."""
    result: list[Artifact] = []
    seen = set()
    names = set()
    for group in groups:
        for asset in group:
            key = (asset.role, asset.digest)
            if key in seen:
                continue
            name = asset.name
            if (asset.role, name) in names:
                name = asset.digest + "-" + name.encode()[:100].decode("utf-8", "ignore")
            result.append(replace(asset, name=name))
            seen.add(key)
            names.add((asset.role, name))
    return tuple(result)


def _match_fields(match: dict) -> dict:
    return {key: match.get(key) for key in ("status_id", "author_key", "timestamp_minute", "timestamp_date", "text")}


def combine(library: Library, source, packet: DocumentPacket, incoming: dict) -> tuple[DocumentPacket, dict]:
    current, existing = _current(library, source)
    if not existing:
        raise Conflict("tweet source is missing trusted identity evidence; explicit reconciliation required")
    if incoming.get("status_id") and existing.get("status_id") and incoming["status_id"] != existing["status_id"]:
        raise Conflict("different verified tweet status IDs cannot be merged")
    tags = tuple(dict.fromkeys((*current.metadata.tags, *packet.metadata.tags)))
    # Raw screenshot evidence (including additional supplied attachments) is
    # preserved. Only generated projections and superseded live responses are
    # omitted from a newly accepted version; history retains them exactly.
    def screenshot_evidence(assets: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
        return tuple(a for a in assets if a.role != "screenshot_projection")

    if incoming.get("status_id"):
        # Verified live content is authoritative. Older live captures remain in
        # history; all prior screenshot evidence stays owned by the current version.
        retained = _screenshots(current.assets) if existing.get("status_id") else screenshot_evidence(current.assets)
        # A migrated note may have legacy alias/capture/evidence roles. Keep
        # them on the current native version, not only in history.
        retained = _union(retained,tuple(a for a in current.assets if a.role.startswith("legacy_")))
        assets = _union(packet.assets, retained)
        return replace(packet, metadata=replace(packet.metadata, tags=tags), assets=assets,
                       markdown=with_screenshot_links(packet.markdown.decode(), assets).encode()), incoming
    if existing.get("status_id"):
        assets = _union(current.assets, screenshot_evidence(packet.assets))
        return replace(packet, metadata=replace(current.metadata, tags=tags), assets=assets,
                       markdown=with_screenshot_links(current.markdown.decode(), assets).encode()), _match_fields(existing)
    # An old screenshot without a usable structured projection cannot be
    # reparsed into a different source by guessing. Preserve the existing
    # canonical representation and attach the new verified observation.
    if not any(a.role=="screenshot_projection" for a in current.assets):
        assets=_union(current.assets,screenshot_evidence(packet.assets))
        return replace(packet,metadata=replace(current.metadata,tags=tags),assets=assets,
                       markdown=with_screenshot_links(current.markdown.decode(),assets).encode()),_match_fields(existing)
    # Screenshot/screenshot: retain original preference for longer focal text
    # and richer conversation context, with exact observations kept separately.
    merged = merge_screenshot_observations(_object(current, "screenshot_projection"),
                                          _object(packet, "screenshot_projection"))
    projection = Artifact("screenshot_projection", "primary.json", "application/json",
                          json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    assets = (*_union(screenshot_evidence(current.assets), screenshot_evidence(packet.assets)), projection)
    author = merged.get("author") or ("@" + merged["author_key"] if merged.get("author_key") else "Unknown author")
    label = author + f" (@{merged['author_key']})" if merged.get("author") and merged.get("author_key") else author
    label = label.encode()[:512].decode("utf-8", "ignore")
    metadata = DocumentMetadata("Tweet by " + label, authors=(label,), published_at=merged.get("timestamp"), tags=tags)
    return replace(packet, metadata=metadata, assets=assets,
                   markdown=with_screenshot_links(screenshot_text(merged), assets).encode()), screenshot_match(merged)

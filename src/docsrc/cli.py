"""Thin offline command adapter for the first shared-core slice."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import re
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .acquisition.batch import discover, file_request
from .acquisition.dispatch import UnsupportedProfile, produce, url_profile
from .core.intake import acquire
from .core.commands import CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER
from .core.installation import default_state, initialize, open_installation
from .core.library import Library
from .core.models import AcquisitionRequest, AdmissionPolicy, Artifact, SourceIdentity, fingerprint
from .core.filesystem import read_regular
from .acquisition.transcripts import MAX_CAPTION_BYTES
from .acquisition.providers import canonical_publication_url


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="docsrc")
    p.add_argument("--installation", type=Path, default=default_state(), help="private state directory")
    commands = p.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--library", type=Path)
    save = commands.add_parser("save", help="save URLs, local files or selected directories")
    save.add_argument("inputs", nargs="+")
    profile = save.add_mutually_exclusive_group()
    profile.add_argument("--bookmark", action="store_true")
    profile.add_argument("--profile", default="auto")
    save.add_argument("--tag", action="append", default=[])
    save.add_argument("--reprocess", action="store_true")
    save.add_argument("--request-id", default=None)
    save.add_argument("--preserve-layout", action="store_true", help="preserve PDF layout instead of prose reflow")
    save.add_argument("--page-markers", action="store_true", help="use explicit PDF page headings")
    save.add_argument("--sections", action="store_true", help="generate owned section Markdown from source structure")
    save.add_argument("--vision-model", help="explicitly authorize one hosted OpenRouter call per semantic image, using provider/model")
    save.add_argument("--language", help="YouTube caption language or local Whisper language (auto by default)")
    save.add_argument("--transcription-model", help="name of the locally configured Whisper model")
    save.add_argument("--continuous-context", action="store_true", help="condition Whisper windows on previous text")
    save.add_argument("--caption-file", type=Path, help="explicitly supplied WebVTT for one YouTube URL; no retrieval")
    save.add_argument("--caption-kind", choices=("creator", "automatic"), help="provenance of a supplied WebVTT track")
    save.add_argument("--record-file", type=Path, help="authorized supplied PubMed XML, DOI/Reddit JSON or feed XML; do not retrieve it")
    save.add_argument("--transcript-file", type=Path, help="authorized supplied podcast text or WebVTT transcript")
    save.add_argument("--episode", help="podcast episode GUID or permalink in the selected feed")
    save.add_argument("--podcast-transcript", action="store_true", help="retrieve a unique publisher-declared text transcript, never audio")
    inspect = commands.add_parser("inspect", help="inspect local document structure without saving")
    inspect.add_argument("input", type=Path)
    inspect.add_argument("--profile", default="auto")
    inspect.add_argument("--preserve-layout", action="store_true")
    inspect.add_argument("--page-markers", action="store_true")
    inspect.add_argument("--language")
    inspect.add_argument("--transcription-model")
    inspect.add_argument("--continuous-context", action="store_true")
    commands.add_parser("status", help="inspect registry counts and pending recovery without executing it")
    library = commands.add_parser("library")
    actions = library.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    show = actions.add_parser("show", help="write verified Markdown to stdout")
    show.add_argument("source_id")
    show.add_argument("--version", help="exact historical or current version ID")
    versions = actions.add_parser("versions")
    versions.add_argument("source_id")
    alias = actions.add_parser("alias", help="register an explicitly verified identity alias")
    alias.add_argument("source_id")
    alias.add_argument("namespace")
    alias.add_argument("external_id")
    alias.add_argument("--evidence", required=True, help="private evidence of identity equivalence")
    return p


def emit(value: object) -> None:
    print(json.dumps(value, ensure_ascii=True, indent=2))


def save_inputs(library: Library, args: argparse.Namespace) -> int:
    profile = "bookmark" if args.bookmark else args.profile
    args.inputs = [canonical_publication_url(value) if value.startswith(("pmid:", "doi:")) else value for value in args.inputs]
    tags = tuple(dict.fromkeys(args.tag))
    root_id = args.request_id or uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}", root_id):
        raise ValueError("invalid request ID")
    excluded = (library.installation.state, library.installation.library)
    batch = len(args.inputs) > 1 or any(
        not value.lower().startswith(("https://", "http://"))
        and Path(value).expanduser().is_dir() for value in args.inputs
    )
    outcomes = []
    supplied: tuple[Artifact, ...] = ()

    def read_external(path: Path, limit: int) -> bytes:
        path = path.expanduser().absolute()
        if path.resolve() != path or any(path == root or root in path.parents for root in excluded):
            raise ValueError("select a regular external file, not a managed path or symlink")
        return read_regular(path, limit)

    if args.record_file is not None or args.transcript_file is not None:
        if len(args.inputs) != 1 or not args.inputs[0].lower().startswith(("https://", "http://")):
            raise ValueError("supplied provider evidence requires one source URL")
        selected_profile = url_profile(args.inputs[0]) if profile == "auto" else profile
        if args.record_file is not None:
            suffix = args.record_file.suffix.lower()
            if selected_profile not in {"publication", "reddit", "feed", "podcast"}:
                raise ValueError("record file requires a publication, Reddit, feed or podcast profile")
            if selected_profile in {"feed", "podcast"}:
                if suffix not in {".xml", ".rss", ".atom"}:
                    raise ValueError("expected feed XML")
                supplied += (Artifact("feed_response", "feed.xml", "application/xml",
                                      read_external(args.record_file, 1024*1024)),)
            else:
                if suffix not in {".xml", ".json"}:
                    raise ValueError("expected XML or JSON provider record")
                supplied += (Artifact("provider_record", "record"+suffix,
                                      "application/xml" if suffix == ".xml" else "application/json",
                                      read_external(args.record_file, 2*1024*1024)),)
        if args.transcript_file is not None:
            suffix = args.transcript_file.suffix.lower()
            if selected_profile != "podcast" or suffix not in {".txt", ".vtt"}:
                raise ValueError("transcript file requires the podcast profile and TXT or VTT")
            if args.podcast_transcript:
                raise ValueError("select supplied or published transcript, not both")
            supplied += (Artifact("transcript", "episode"+suffix,
                                  "text/vtt" if suffix == ".vtt" else "text/plain",
                                  read_external(args.transcript_file, 2*1024*1024)),)
    if args.caption_file is not None:
        if len(args.inputs) != 1 or not args.inputs[0].lower().startswith(("https://", "http://")):
            raise ValueError("a supplied caption file requires one YouTube URL")
        if args.caption_kind is None or args.language is None:
            raise ValueError("a supplied caption requires --caption-kind and --language")
        path = args.caption_file.expanduser().absolute()
        if path.suffix.lower() != ".vtt" or path.resolve() != path or any(path == root or root in path.parents for root in excluded):
            raise ValueError("select a regular external WebVTT file, not a managed path or symlink")
        supplied += (Artifact("caption", args.caption_kind + ".vtt", "text/vtt",
                             read_regular(path, MAX_CAPTION_BYTES)),)
    elif args.caption_kind is not None:
        raise ValueError("--caption-kind requires --caption-file")

    def submit(label: str, request: AcquisitionRequest) -> None:
        request_id = ("batch-" + fingerprint({"batch": root_id, "input": label})) if batch else root_id
        result = acquire(library, LOCAL_OWNER, IntakeRequest(
            request_id, "reference", AdmissionPolicy.AUTO_SAVE, request))
        outcomes.append({"input": label, **asdict(result)})

    def attempt(label: str, make_request) -> None:
        try:
            request = make_request()
        except UnsupportedProfile as exc:
            outcomes.append({"input": label, "status": "unsupported", "error": str(exc)})
            return
        except (CoreError, OSError, ValueError) as exc:
            outcomes.append({"input": label, "status": "failed", "error": str(exc)})
            return
        try:
            submit(label, request)
        except UnsupportedProfile as exc:
            outcomes.append({"input": label, "status": "unsupported", "error": str(exc)})
        except (IntegrityError, OSError, sqlite3.Error) as exc:
            # The durable request may exist: never misreport a questionable write.
            outcomes.append({"input": label, "status": "uncertain", "error": str(exc)})
        except (CoreError, ValueError) as exc:
            outcomes.append({"input": label, "status": "failed", "error": str(exc)})

    try:
        for value in args.inputs:
            if value.lower().startswith(("https://", "http://")):
                attempt(value, lambda: AcquisitionRequest(value, profile, evidence=supplied, tags=tags, reprocess=args.reprocess,
                    preserve_layout=args.preserve_layout, page_markers=args.page_markers, sections=args.sections,
                    vision_model=args.vision_model, language=args.language,
                    transcription_model=args.transcription_model, continuous_context=args.continuous_context,
                    episode=args.episode, podcast_transcript=args.podcast_transcript))
                continue
            for item in discover(Path(value), excluded):
                if item.error:
                    outcomes.append({"input": item.label, "status": "failed", "error": item.error})
                else:
                    attempt(item.label, lambda: file_request(item.path, profile, tags, args.reprocess,
                        preserve_layout=args.preserve_layout, page_markers=args.page_markers, sections=args.sections,
                        vision_model=args.vision_model, language=args.language,
                        transcription_model=args.transcription_model, continuous_context=args.continuous_context))
    except (CoreError, OSError) as exc:
        outcomes.append({"status": "failed", "error": str(exc)})
    if not outcomes:
        outcomes.append({"status": "failed", "error": "no eligible inputs"})
    good = {"saved", "duplicate"}
    if not batch and len(outcomes) == 1 and outcomes[0]["status"] in good:
        emit({k: v for k, v in outcomes[0].items() if k != "input"})
    else:
        counts = {status: sum(o["status"] == status for o in outcomes)
                  for status in ("saved", "duplicate", "unsupported", "failed", "uncertain")}
        emit({"batch_id": root_id, "counts": counts, "items": outcomes})
    return 0 if all(o["status"] in good for o in outcomes) else 1


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "inspect":
            packet = produce(file_request(args.input.expanduser().absolute(), args.profile, (), False,
                                          preserve_layout=args.preserve_layout, page_markers=args.page_markers,
                                          language=args.language, transcription_model=args.transcription_model,
                                          continuous_context=args.continuous_context))
            if isinstance(packet, tuple):
                raise CoreError("inspect is for single local document or image representations")
            structure = next((json.loads(a.data) for a in packet.assets if a.role == "structure"), None)
            emit({"identity": asdict(packet.identity), "metadata": asdict(packet.metadata),
                  "coverage": packet.coverage, "structure": structure,
                  "artifacts": [a.manifest() for a in packet.assets]})
            return 0
        if args.command == "init":
            installation = initialize(args.installation, args.library)
            emit({"installation_id": installation.id, "state": str(installation.state),
                  "library": str(installation.library)})
            return 0
        with open_installation(args.installation) as (installation, db):
            library = Library(installation, db)
            if args.command == "status":
                pending = db.execute("SELECT count(*) FROM save_intents").fetchone()[0]
                cleanup = db.execute("SELECT count(*) FROM requests WHERE status IN ('saved','duplicate') AND operation_id IS NOT NULL").fetchone()[0]
                groups = db.execute("SELECT count(*) FROM acquisition_groups WHERE completed_at IS NULL").fetchone()[0]
                uncertain_vision = db.execute(
                    """SELECT count(*) FROM acquisition_requests a WHERE a.vision_attempted=1
                       AND NOT EXISTS (SELECT 1 FROM acquisition_groups g
                       WHERE (g.actor,g.collection,g.id)=(a.actor,a.collection,a.id))"""
                ).fetchone()[0]
                emit({"installation_id": installation.id, "library": str(installation.library),
                      "sources": db.execute("SELECT count(*) FROM sources").fetchone()[0],
                      "versions": db.execute("SELECT count(*) FROM versions").fetchone()[0],
                      "pending_saves": pending, "pending_save_cleanup": cleanup, "pending_acquisition_groups": groups,
                      "uncertain_vision_attempts": uncertain_vision,
                      "recovery_required": pending + cleanup + groups > 0})
                return 0
            library.recover()
            if args.command == "save":
                return save_inputs(library, args)
            elif args.action == "list":
                emit(library.list(LOCAL_OWNER))
            elif args.action == "show":
                sys.stdout.buffer.write(library.read_markdown(LOCAL_OWNER, args.source_id, version_id=args.version))
            elif args.action == "versions":
                emit(library.versions(LOCAL_OWNER, args.source_id))
            elif args.action == "alias":
                library.add_alias(LOCAL_OWNER, args.source_id,
                                  SourceIdentity(args.namespace, args.external_id), args.evidence)
                emit({"source_id": args.source_id, "namespace": args.namespace,
                      "external_id": args.external_id, "status": "registered"})
        return 0
    except (CoreError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"docsrc: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

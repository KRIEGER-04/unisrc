"""Local, opt-in machine receipts for the existing plain-text document path."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
from types import ModuleType


MAX_SOURCE_BYTES = 25 * 1024 * 1024
MAX_NOTE_BYTES = MAX_SOURCE_BYTES + 64 * 1024
MAX_RECORD_BYTES = 64 * 1024
OPAQUE_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}")


class MachineError(Exception):
    def __init__(self, status: str, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def file_identity(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def read_file(path: Path, limit: int, *, flush: bool = False) -> bytes:
    # O_NONBLOCK prevents an unexpected FIFO from hanging the capture worker.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError("unexpected file type or size")
        data = stream.read(limit + 1)
        after = path.lstat()
        if len(data) != before.st_size or file_identity(before) != file_identity(after):
            raise ValueError("file changed during read")
        if flush:
            os.fsync(stream.fileno())
    return data


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_directory(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("unexpected symlink directory")
    if not path.exists():
        path.mkdir(mode=0o700, exist_ok=True)
        fsync_dir(path.parent)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("expected directory")


def write_file(path: Path, data: bytes) -> None:
    # New files only. The caller publishes a manifest or result directory by rename.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def read_json(path: Path) -> dict:
    value = json.loads(read_file(path, MAX_RECORD_BYTES))
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def artifact_path(root: Path, relative: str, role: str, ingestor: ModuleType) -> Path:
    path = ingestor.sx_relative(root, relative)
    parts = path.relative_to(root).parts
    if role == "normalized_note":
        valid = len(parts) == 3 and parts[:2] == ("reference", "documents") and path.suffix == ".md"
    else:
        valid = len(parts) >= 4 and parts[:3] == ("reference", "documents", "raw") and path.suffix.lower() == ".txt"
    if not valid:
        raise ValueError("unexpected document output path")
    return path


def read_output(root: Path, relative: str, role: str, ingestor: ModuleType) -> bytes:
    path = artifact_path(root, relative, role, ingestor)
    limit = MAX_NOTE_BYTES if role == "normalized_note" else MAX_SOURCE_BYTES
    data = read_file(path, limit, flush=True)
    fsync_dir(path.parent)
    return data


def native_document(ingestor: ModuleType, root: Path, paths: dict, db, source: Path, source_digest: str):
    hex_digest = source_digest.removeprefix("sha256:")
    row = ingestor.ledger_get(db, "document", hex_digest)
    note_path = row["output_path"] if row else None
    if not note_path:
        note_path = ingestor.output_note_path(paths["documents"], source, hex_digest).relative_to(root).as_posix()
    note = artifact_path(root, note_path, "normalized_note", ingestor)
    duplicate = bool(row and row["output_path"] and row["processed_at"] and not row["error"] and note.is_file())
    if not duplicate:
        if note.exists():
            raise MachineError("outcome_unknown", "note_needs_review")
        raw = paths["doc_raw"] / (hex_digest + ".txt")
        artifact_path(root, raw.relative_to(root).as_posix(), "original_document", ingestor)
        if raw.exists() and digest(read_file(raw, MAX_SOURCE_BYTES)) != source_digest:
            raise MachineError("outcome_unknown", "native_raw_mismatch")
        if not ingestor.ingest_document(source, root, paths, db, author_runtime=None):
            raise MachineError("outcome_unknown", "native_completion_unconfirmed")
        row = ingestor.ledger_get(db, "document", hex_digest)

    if not row or row["error"] or not row["processed_at"] or not row["output_path"] or not row["raw_path"]:
        raise MachineError("outcome_unknown", "native_receipt_missing")
    if not duplicate:
        created_note = artifact_path(root, row["output_path"], "normalized_note", ingestor)
        ingestor.sync_author_source_index(
            db, root, paths, runtime=None, allow_llm=False, selected=[("document", created_note)],
        )
        ingestor.sync_note_tags_for_path(db, root, created_note)
    raw_data = read_output(root, row["raw_path"], "original_document", ingestor)
    if digest(raw_data) != source_digest:
        raise MachineError("outcome_unknown", "native_raw_mismatch")
    note_data = read_output(root, row["output_path"], "normalized_note", ingestor)
    return {
        "status": "duplicate" if duplicate else "created",
        "processor": {"id": "document_text", "version": row["processor"]},
    }, (
        ("original_document", "source.txt", row["raw_path"], raw_data),
        ("normalized_note", "note.md", row["output_path"], note_data),
    )


def replay_result(result_dir: Path, binding_digest: str, root: Path) -> dict:
    if result_dir.is_symlink() or not result_dir.is_dir():
        raise ValueError("invalid result directory")
    receipt = read_json(result_dir / "receipt.json")
    if receipt["request_digest"] != binding_digest:
        raise ValueError("receipt is not bound to request")
    if receipt["status"] not in {"created", "duplicate"} or len(receipt["outputs"]) != 2:
        raise ValueError("unexpected receipt state")
    for output, name in zip(receipt["outputs"], ("source.txt", "note.md"), strict=True):
        snapshot = result_dir / name
        data = read_file(snapshot, MAX_NOTE_BYTES)
        if (
            output["snapshot_path"] != snapshot.relative_to(root).as_posix()
            or output["sha256"] != digest(data)
            or output["bytes"] != len(data)
        ):
            raise ValueError("receipt snapshot no longer verifies")
    return receipt


def document_receipt(ingestor, root, paths, args, data, base):
    folder = (
        paths["state"]
        / "machine"
        / hashlib.sha256(args.request_id.encode()).hexdigest()
    )
    if folder.parent.is_symlink() or folder.is_symlink():
        raise ValueError("invalid receipt location")
    if not folder.exists():
        raise MachineError("rejected", "no_native_attempt")
    result = replay_result(
        folder / "result", read_json(folder / "intent.json")["request_digest"], root
    )
    if any(result.get(k) != v for k, v in base.items()):
        raise ValueError("receipt assignment mismatch")
    return result


def capture_locked(ingestor: ModuleType, root: Path, paths: dict, args, data: bytes, base: dict) -> dict:
    spool = paths["state"] / "machine"
    make_directory(spool)
    request_dir = spool / hashlib.sha256(args.request_id.encode()).hexdigest()
    make_directory(request_dir)
    if stat.S_IMODE(spool.stat().st_mode) & 0o077 or stat.S_IMODE(request_dir.stat().st_mode) & 0o077:
        raise MachineError("rejected", "machine_spool_permissions")
    source_digest = digest(data)
    binding_digest = digest(json_bytes({
        **base, "kind": "document", "filename": args.source.name, "content_digest": source_digest,
    }))
    intent = request_dir / "intent.json"
    result_dir = request_dir / "result"
    if intent.exists() or intent.is_symlink():
        if read_json(intent).get("request_digest") != binding_digest:
            raise MachineError("rejected", "request_conflict")
        if not result_dir.exists():
            raise MachineError("outcome_unknown", "capture_needs_reconciliation")
        return replay_result(result_dir, binding_digest, root)
    if result_dir.exists() or result_dir.is_symlink():
        raise MachineError("outcome_unknown", "capture_needs_reconciliation")

    with tempfile.TemporaryDirectory(dir=request_dir, prefix=".work-") as workspace:
        temporary = Path(workspace)
        source = temporary / args.source.name
        write_file(source, data)
        pending_intent = temporary / "intent-record.json"
        write_file(pending_intent, json_bytes({"request_digest": binding_digest}))
        pending_intent.rename(intent)
        fsync_dir(request_dir)
        db = ingestor.db_open(paths["state"] / "index.sqlite")
        try:
            with open(os.devnull, "w") as quiet, redirect_stdout(quiet):
                result, artifacts = native_document(ingestor, root, paths, db, source, source_digest)
        finally:
            db.close()

        prepared_result = temporary / "result"
        make_directory(prepared_result)
        outputs = []
        for role, name, canonical_path, artifact in artifacts:
            write_file(prepared_result / name, artifact)
            outputs.append({
                "role": role,
                "vault_relative_path": canonical_path,
                "snapshot_path": (result_dir / name).relative_to(root).as_posix(),
                "sha256": digest(artifact),
                "bytes": len(artifact),
            })
        receipt = {
            **base, **result,
            "delivery_id": args.request_id,
            "request_digest": binding_digest,
            "native_identity": {
                "namespace": "local_document_sha256", "external_id": source_digest,
                "canonicalization_version": 1,
            },
            "source_revision": source_digest,
            "observed_at": datetime.now(UTC).isoformat(),
            "outputs": outputs,
            "coverage": {"state": "complete", "reasons": []},
            "error": None,
        }
        write_file(prepared_result / "receipt.json", json_bytes(receipt))
        fsync_dir(prepared_result)
        prepared_result.rename(result_dir)
        fsync_dir(request_dir)
    return receipt


def capture(ingestor: ModuleType, args, base: dict) -> dict:
    if args.source.suffix.lower() != ".txt":
        raise MachineError("unsupported", "unsupported_document_format")
    try:
        name = args.source.name
        if len(name.encode()) > 180 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("unsafe display filename")
        data = read_file(args.source.expanduser(), MAX_SOURCE_BYTES)
        data.decode("utf-8")
    except (OSError, ValueError) as exc:
        raise MachineError("rejected", "invalid_text_input") from exc

    return locked(ingestor,args,base,data,capture_locked)


def locked(ingestor,args,base,data,operation):
    root = Path.cwd().resolve()
    if not ingestor.library_root_valid(root, args.vault_id):
        raise MachineError("rejected", "invalid_vault_root")
    paths = ingestor.vault_paths(root)
    for directory in (root / "reference", paths["state"], paths["documents"], paths["doc_raw"]):
        make_directory(directory)
    for name in ("index.sqlite", "index.sqlite-journal", "index.sqlite-wal", "index.sqlite-shm"):
        candidate = paths["state"] / name
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
            raise MachineError("rejected", "invalid_vault_database")

    fd = os.open(paths["state"] / "writer.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MachineError("rejected", "invalid_vault_lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MachineError("retryable_error", "vault_busy") from exc
        return operation(ingestor, root, paths, args, data, base)
    finally:
        os.close(fd)


def run(argv: list[str], ingestor: ModuleType) -> int:
    command = Path(sys.argv[0]).name
    if command not in {"docget", "docexport", "src", "source", "sources", "ingest-source"}:
        command = "docget"
    parser = argparse.ArgumentParser(prog=f"{command} machine")
    commands = parser.add_subparsers(dest="kind", required=True)
    commands.add_parser("capabilities", help="List qualified local machine operations")
    initialize = commands.add_parser("init-library", help="Bind this directory as an ordinary Docsrc library")
    initialize.add_argument("--vault-id", required=True)
    document = commands.add_parser("document", help="Capture one local UTF-8 .txt file")
    document.add_argument("--vault-id", required=True)
    document.add_argument("--request-id", required=True)
    document.add_argument("--policy-ref", required=True)
    document.add_argument("source", type=Path)
    bundle=commands.add_parser("bundle",help="Capture local authored media and attachments")
    for arg in ("vault-id","request-id","policy-ref"):bundle.add_argument("--"+arg,required=True)
    bundle.add_argument("source",type=Path)
    receipt=commands.add_parser("receipt",help="Verify and replay a completed bundle from its vault")
    for option in ("vault-id","request-id","policy-ref"):receipt.add_argument("--"+option,required=True)
    doc_receipt = commands.add_parser(
        "document-receipt", help="Verify an existing document receipt without writing"
    )
    for option in ("vault-id", "request-id", "policy-ref"):
        doc_receipt.add_argument("--" + option, required=True)
    plan = commands.add_parser(
        "provider-plan",
        help="Resolve bounded anonymous provider requests for an authorized caller",
    )
    plan.add_argument(
        "--profile",
        choices=("public_focal_post", "public_caption_track"),
        required=True,
    )
    plan.add_argument("--language", default="")
    plan.add_argument("--locator", required=True)
    acquire = commands.add_parser("provider-fetch", help="Archive a tweet and its media or fetch YouTube captions using docget")
    acquire.add_argument("--profile", required=True, choices=("public_focal_post", "public_caption_track"))
    acquire.add_argument("--locator", required=True)
    acquire.add_argument("--language", default="en")
    acquire.add_argument("directory", type=Path)
    web_check = commands.add_parser(
        "web-check",
        help="Validate a supplied focal post or caption before native archival",
    )
    web_check.add_argument("--locator", required=True)
    web_check.add_argument("source",type=Path)
    shots = commands.add_parser("screenshot-notes", help="Resolve canonical notes for a docget tweets input directory")
    shots.add_argument("directory", type=Path)
    inventory = commands.add_parser("inventory", help="List permitted canonical notes")
    inventory.add_argument("--prefix", action="append", required=True)
    inventory.add_argument("--after", default="")
    inventory.add_argument("--limit", type=int, choices=range(1, 101), default=50, metavar="1–100")
    observation = commands.add_parser("observe", help="Read exact bytes of one canonical note")
    observation.add_argument("path")
    args = parser.parse_args(argv)
    if args.kind == "capabilities":
        from _source_profiles import capabilities
        print(json_bytes({
            "bundle":capabilities(), "type": "SourceCapabilities/v1", "receipt": "IngestResult/v1",
            "commands": ["document", "inventory", "observe","bundle","receipt","document-receipt","web-check","provider-plan","provider-fetch","screenshot-notes","init-library"],
            "document": {"suffixes": [".txt"], "encoding": "utf-8", "max_bytes": MAX_SOURCE_BYTES},
        }).decode(), end="")
        return 0
    if args.kind == "init-library":
        from uuid import uuid4
        root = Path.cwd().resolve()
        marker = root / ".docsrc-library"
        try:
            if not OPAQUE_ID.fullmatch(args.vault_id) or marker.is_symlink():
                raise ValueError("invalid library binding")
            if not marker.exists():
                if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
                    raise ValueError("library root must be private and owner-controlled")
                value = {"schema": "DocsrcLibrary/v1", "vault_id": args.vault_id, "library_id": uuid4().hex}
                with tempfile.TemporaryDirectory(dir=root) as work:
                    staged = Path(work) / "marker"
                    write_file(staged, json_bytes(value))
                    try:
                        os.link(staged, marker)
                    except FileExistsError:
                        pass
                fsync_dir(root)
            if not ingestor.library_root_valid(root, args.vault_id):
                raise ValueError("existing library assignment differs")
            print(json_bytes(read_json(marker)).decode(), end="")
            return 0
        except (OSError, ValueError, KeyError, TypeError):
            print('{"error":{"code":"library_binding_conflict"}}')
            return 2
    if args.kind == "provider-fetch":
        from _source_web import acquire, NoCaptionTrack
        import subprocess
        try:
            result = acquire(ingestor, args.profile, args.locator, args.language, args.directory)
        except NoCaptionTrack:
            print('{"error":{"code":"caption_track_unavailable"}}')
            return 2
        except FileNotFoundError as error:
            reason = "yt_dlp_missing" if error.filename == "yt-dlp" else "provider_unavailable"
            print(json_bytes({"error": {"code": reason}}).decode(), end="")
            return 2
        except (ValueError, OSError, KeyError, TypeError, StopIteration, subprocess.SubprocessError):
            print('{"error":{"code":"provider_unavailable"}}')
            return 2
        print(json_bytes(result).decode(), end="")
        return 0
    if args.kind == "provider-plan":
        from _source_web import provider_plan

        try:
            requests = provider_plan(
                ingestor, args.profile, args.locator, args.language
            )
        except ValueError:
            print('{"error":{"code":"provider_locator_invalid"}}')
            return 2
        print(json_bytes({"requests": requests}).decode(), end="")
        return 0
    if args.kind == "web-check":
        from _source_web import provider_text

        try:
            _, coverage = provider_text(
                ingestor,
                args.source.name,
                read_file(args.source, 1048576),
                args.locator,
            )
        except (ValueError, OSError, TypeError, KeyError, RecursionError):
            print('{"error":{"code":"provider_observation_invalid"}}')
            return 2
        print(json_bytes({"coverage": coverage}).decode(), end="")
        return 0
    if args.kind == "screenshot-notes":
        from contextlib import closing
        try:
            root = ingestor.sx_root(Path.cwd())
            if not args.directory.is_dir():
                raise ValueError("screenshot directory required")
            images = ingestor.discover_images([args.directory])
            paths = set()
            unresolved = []
            if images:
                with closing(ingestor.sx_db(root)) as db:
                    for image in images:
                        rows = db.execute(
                            "SELECT note_path FROM tweet_evidence WHERE source_kind='screenshot' AND source_id=?",
                            (ingestor.sha256_file(image),),
                        ).fetchall()
                        if not rows:
                            unresolved.append(image.relative_to(args.directory).as_posix())
                        paths.update(row["note_path"] for row in rows)
            result = {"paths": sorted(paths), "unresolved_images": unresolved}
        except (OSError, ValueError, sqlite3.Error):
            print('{"error":{"code":"screenshot_index_unavailable"}}')
            return 1
        print(json_bytes(result).decode(), end="")
        return 0
    if args.kind in {"inventory", "observe"}:
        try:
            root = ingestor.sx_root(Path.cwd())
            result = inventory_page(args, ingestor, root) if args.kind == "inventory" else observe_path(
                root, ingestor, args.path,
            )
        except (OSError, ValueError, sqlite3.Error):
            print('{"error":{"code":"inventory_needs_review"}}')
            return 1
        print(json_bytes(result).decode(), end="")
        return 0
    for value in (args.vault_id, args.request_id, args.policy_ref):
        if not OPAQUE_ID.fullmatch(value):
            parser.error("vault, request and policy IDs must be bounded opaque identifiers")
    base = {
        "type": "IngestResult/v1", "schema_version": 1,
        "vault_id": args.vault_id, "request_id": args.request_id, "policy_ref": args.policy_ref,
    }
    try:
        if args.kind in {"bundle","receipt"}:
            from _source_profiles import ingest,replay
            base.update(type="IngestResult/v2",schema_version=2)
            receipt=locked(ingestor,args,base,None,ingest if args.kind=="bundle" else replay)
        elif args.kind == "document-receipt":
            receipt = locked(ingestor,args,base,None,document_receipt)
        else:
            receipt = capture(ingestor, args, base)
    except MachineError as exc:
        receipt = {**base, "status": exc.status, "outputs": [], "error": {"code": exc.code}}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
        receipt = {**base, "status": "outcome_unknown", "outputs": [], "error": {"code": "vault_state_needs_review"}}
    print(json_bytes(receipt).decode(), end="")
    if receipt["status"] in {"created", "duplicate"}:
        return 0
    return 2 if receipt["status"] in {"rejected", "unsupported"} else 1


def inventory_prefix(value: str, root: Path, ingestor: ModuleType) -> Path:
    path = ingestor.sx_relative(root, value)
    relative = path.relative_to(root)
    if relative.parts[:1] != ("reference",) or any(part.startswith(".") for part in relative.parts):
        raise ValueError("prefix must be a visible vault reference path")
    return relative


def inventory_page(args, ingestor: ModuleType, root: Path) -> dict:
    permit = [inventory_prefix(value, root, ingestor) for value in args.prefix]
    paths = sorted(
        rel for rel in ingestor.sx_inventory(root)
        if rel > args.after and any(Path(rel).is_relative_to(path) for path in permit)
        and not (root / "reference/.ingest/machine/web-projections" / hashlib.sha256(rel.encode()).hexdigest()).exists()
    )
    selected = paths[:args.limit]
    return {"paths": selected, "next_after": selected[-1] if len(paths) > args.limit else None}


def canonical_kind(path: Path, ingestor: ModuleType) -> str:
    if path.suffix.lower() != ".md" or any(
        part.startswith(".") or part in {"raw", "assets", "chapters"} for part in path.parts
    ):
        raise ValueError("expected a visible canonical Markdown note")
    for kind, directory in ingestor.SX_DIRECT.items():
        if path.parent == Path("reference", directory):
            return kind
    for kind, directories in ingestor.SX_TREES.items():
        for directory in directories:
            base = Path("reference", directory)
            if path != base and path.is_relative_to(base):
                return kind
    raise ValueError("unexpected library path")


def describe_artifact(role: str, path: str, data: bytes) -> dict:
    import base64

    return {
        "role": role, "vault_relative_path": path, "sha256": digest(data), "bytes": len(data),
        "content_base64": base64.b64encode(data).decode("ascii"),
    }


def observe_path(root: Path, ingestor: ModuleType, relative: str) -> dict:
    from contextlib import closing

    path = inventory_prefix(relative, root, ingestor)
    kind = canonical_kind(path, ingestor)
    note = read_file(root / path, MAX_NOTE_BYTES)
    meta, _body, inspected_digest, _stat = ingestor.sx_read(root, path.as_posix())
    if digest(note) != "sha256:" + inspected_digest:
        raise ValueError("note changed during observation")
    artifacts = [describe_artifact("normalized_note", path.as_posix(), note)]
    namespace, key, coverage = "vault_relative_path", path.as_posix(), "note_only"
    processor = "vault_inventory"
    if kind == "tweet":
        status = ingestor.tweet_note_status_id(meta)
        if status:
            namespace, key = "tweet_status", status
            if (root / "reference/.ingest/index.sqlite").exists():
                with closing(ingestor.sx_db(root)) as db:
                    captures = db.execute(
                        "SELECT name FROM tweet_capture_refs WHERE note_path=? ORDER BY name LIMIT 2",
                        (path.as_posix(),),
                    ).fetchall()
                if len(captures) == 1:
                    name = captures[0]["name"]
                    archive_path = ingestor.sx_relative(root, "reference/tweets/raw/" + name)
                    try:
                        archive = read_file(archive_path, MAX_SOURCE_BYTES)
                    except FileNotFoundError:
                        archive = None
                    if archive is not None:
                        canonical = ingestor.decode_live_capture(archive, name)
                        if str(canonical["status_id"]) != status:
                            raise ValueError("archived tweet does not match note identity")
                        artifacts.append(describe_artifact(
                            "original_document", archive_path.relative_to(root).as_posix(), archive,
                        ))
                        coverage = "complete"
    if kind == "document" and (root / "reference/.ingest/index.sqlite").exists():
        with closing(ingestor.sx_db(root)) as db:
            row = db.execute(
                """SELECT sha256,raw_path,processor FROM ingest_files
                    WHERE kind='document' AND output_path=? AND processed_at IS NOT NULL AND error IS NULL""",
                (path.as_posix(),),
            ).fetchall()
            if not row and meta.get("raw_root") == "vault" and isinstance(meta.get("raw_relpath"), str):
                # An owner rename can preserve the verified native raw link. A
                # copied note does not take over a still-present original path.
                raw_link = "reference/documents/raw/" + meta["raw_relpath"]
                if raw_link.lower().endswith(".txt"):
                    artifact_path(root, raw_link, "original_document", ingestor)
                    candidates = db.execute(
                        """SELECT sha256,raw_path,processor,output_path FROM ingest_files
                           WHERE kind='document' AND raw_path=? AND processed_at IS NOT NULL
                             AND error IS NULL""", (raw_link,),
                    ).fetchall()
                    if len(candidates) == 1 and candidates[0]["output_path"]:
                        old_note = artifact_path(
                            root, candidates[0]["output_path"], "normalized_note", ingestor,
                        )
                        if not old_note.exists():
                            row = candidates
        if len(row) == 1 and row[0]["raw_path"] and row[0]["raw_path"].lower().endswith(".txt"):
            native = row[0]
            try:
                raw = artifact_path(root, native["raw_path"], "original_document", ingestor)
                data = read_file(raw, MAX_SOURCE_BYTES)
            except FileNotFoundError:
                data = None
            if data is not None:
                key = digest(data)
                if key != "sha256:" + native["sha256"]:
                    raise ValueError("original document does not match its ledger")
                namespace, coverage = "local_document_sha256", "complete"
                processor = native["processor"]
                artifacts.append(describe_artifact("original_document", native["raw_path"], data))
    return {
        "namespace": namespace, "external_id": key, "processor": processor,
        "coverage": coverage, "observed_at": datetime.now(UTC).isoformat(), "artifacts": artifacts,
    }

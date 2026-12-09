"""Thin offline command adapter for the first shared-core slice."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .acquisition.supplied import bookmark, supplied_file
from .core.commands import CoreError, IntakeRequest, LOCAL_OWNER
from .core.installation import default_state, initialize, open_installation
from .core.library import Library
from .core.models import AdmissionPolicy


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="docsrc")
    p.add_argument("--installation", type=Path, default=default_state(), help="private state directory")
    commands = p.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--library", type=Path)
    save = commands.add_parser("save", help="save a local UTF-8 text/Markdown file or explicit bookmark")
    save.add_argument("input")
    save.add_argument("--bookmark", action="store_true")
    save.add_argument("--request-id", default=None)
    commands.add_parser("status", help="inspect registry counts and pending recovery without executing it")
    library = commands.add_parser("library")
    actions = library.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    show = actions.add_parser("show", help="write verified Markdown to stdout")
    show.add_argument("source_id")
    return p


def emit(value: object) -> None:
    print(json.dumps(value, ensure_ascii=True, indent=2))


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            installation = initialize(args.installation, args.library)
            emit({"installation_id": installation.id, "state": str(installation.state),
                  "library": str(installation.library)})
            return 0
        with open_installation(args.installation) as (installation, db):
            library = Library(installation, db)
            if args.command == "status":
                pending = db.execute("SELECT count(*) FROM save_intents").fetchone()[0]
                emit({"installation_id": installation.id, "library": str(installation.library),
                      "sources": db.execute("SELECT count(*) FROM sources").fetchone()[0],
                      "versions": db.execute("SELECT count(*) FROM versions").fetchone()[0],
                      "pending_saves": pending, "recovery_required": pending > 0})
                return 0
            library.recover()
            if args.command == "save":
                if args.bookmark:
                    packet = bookmark(args.input)
                elif args.input.lower().startswith(("https://", "http://")):
                    raise CoreError("URL retrieval is not integrated; use --bookmark for link-only capture")
                else:
                    path = Path(args.input).expanduser()
                    resolved = path.resolve()
                    if any(root == resolved or root in resolved.parents for root in (installation.state, installation.library)):
                        raise CoreError("cannot ingest managed state or library output as a new input")
                    packet = supplied_file(path)
                receipt = library.save(LOCAL_OWNER, IntakeRequest(
                    args.request_id or uuid4().hex, "reference", AdmissionPolicy.AUTO_SAVE, packet))
                emit(asdict(receipt))
            elif args.action == "list":
                emit(library.list(LOCAL_OWNER))
            elif args.action == "show":
                sys.stdout.buffer.write(library.read_markdown(LOCAL_OWNER, args.source_id))
        return 0
    except (CoreError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"docsrc: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Read-only SHA-256 inventories of an Obsidian vault's complete reference tree.

Standalone (Python standard library only) and used by doc migrate-legacy.
No exclusions: hidden/ignored files, SQLite sidecars and empty directories
are included. Symlinks are recorded but never followed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile

FORMAT = "DocsrcReferenceSnapshot/v1"
DIFF_FORMAT = "DocsrcReferenceDiff/v1"
CLEANUP_FORMAT = "DocsrcLegacyPathCleanup/v1"
BLOCK = 1024 * 1024
HEX = re.compile(r"[0-9a-f]{64}")


class AuditError(ValueError):
    """An incomplete scan or failed integrity check is never a clean result."""


def _signature(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns)


def _same(before, after, path):
    if _signature(before) != _signature(after):
        raise AuditError("reference changed during scan: " + path)


def _digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def _vault(path: Path) -> Path:
    root = path.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise AuditError("vault must be an existing directory")
    return root


def _walk(fd: int, relative: str, entries: dict) -> None:
    before = os.fstat(fd)
    entries[relative] = {"kind": "directory", "mode": stat.S_IMODE(before.st_mode)}
    names = sorted(os.listdir(fd))
    for name in names:
        rel = name if relative == "." else relative + "/" + name
        named = os.stat(name, dir_fd=fd, follow_symlinks=False)
        mode = stat.S_IMODE(named.st_mode)
        if stat.S_ISDIR(named.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                _same(named, os.fstat(child), rel)
                _walk(child, rel, entries)
                _same(os.fstat(child), os.stat(name, dir_fd=fd, follow_symlinks=False), rel)
            finally:
                os.close(child)
        elif stat.S_ISREG(named.st_mode):
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(handle, "rb") as stream:
                opened = os.fstat(stream.fileno())
                _same(named, opened, rel)
                digest = hashlib.sha256()
                size = 0
                while chunk := stream.read(BLOCK):
                    digest.update(chunk)
                    size += len(chunk)
                    if size > opened.st_size:
                        raise AuditError("file grew during scan: " + rel)
                _same(opened, os.fstat(stream.fileno()), rel)
                _same(opened, os.stat(name, dir_fd=fd, follow_symlinks=False), rel)
                if size != opened.st_size:
                    raise AuditError("file size changed during scan: " + rel)
            entries[rel] = {"kind": "file", "mode": mode, "bytes": size, "sha256": digest.hexdigest()}
        elif stat.S_ISLNK(named.st_mode):
            target = os.readlink(name, dir_fd=fd)
            _same(named, os.stat(name, dir_fd=fd, follow_symlinks=False), rel)
            entries[rel] = {"kind": "symlink", "mode": mode, "target": target}
        else:
            raise AuditError("unsupported special file in reference: " + rel)
    _same(before, os.fstat(fd), relative)
    if names != sorted(os.listdir(fd)):
        raise AuditError("directory entries changed during scan: " + relative)


def snapshot(vault: Path) -> dict:
    vault = _vault(vault)
    entries = {}
    root = vault / "reference"
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        initial = os.fstat(fd)
        _walk(fd, ".", entries)
        _same(initial, os.stat(root, follow_symlinks=False), ".")
    finally:
        os.close(fd)
    content = {"format": FORMAT, "vault": str(vault), "scope": "reference", "entries": entries}
    return {**content, "digest": _digest(content),
            "created_at": datetime.now(timezone.utc).isoformat()}


def _validate(value: dict) -> dict:
    fields = {"format", "vault", "scope", "entries", "digest", "created_at"}
    if (not isinstance(value, dict) or set(value) != fields or value["format"] != FORMAT
            or value["scope"] != "reference" or not isinstance(value["vault"], str)
            or not Path(value["vault"]).is_absolute() or not isinstance(value["entries"], dict)
            or not isinstance(value["created_at"], str)):
        raise AuditError("invalid reference snapshot")
    entries = value["entries"]
    for path, entry in entries.items():
        rel = PurePosixPath(path)
        if rel.is_absolute() or ".." in rel.parts or rel.as_posix() != path:
            raise AuditError("invalid snapshot relative path")
        if not isinstance(entry, dict) or type(entry.get("mode")) is not int or not 0 <= entry["mode"] <= 0o7777:
            raise AuditError("invalid snapshot entry")
        kind = entry.get("kind")
        if kind == "directory":
            valid = set(entry) == {"kind", "mode"}
        elif kind == "file":
            valid = (set(entry) == {"kind", "mode", "bytes", "sha256"}
                     and type(entry["bytes"]) is int and entry["bytes"] >= 0
                     and isinstance(entry["sha256"], str) and HEX.fullmatch(entry["sha256"]))
        elif kind == "symlink":
            valid = set(entry) == {"kind", "mode", "target"} and isinstance(entry["target"], str)
        else:
            valid = False
        if not valid:
            raise AuditError("invalid snapshot entry: " + path)
        if path != ".":
            parent = rel.parent.as_posix()
            if entries.get(parent, {}).get("kind") != "directory":
                raise AuditError("snapshot lacks parent directory: " + path)
    if entries.get(".", {}).get("kind") != "directory":
        raise AuditError("snapshot lacks reference root")
    expected = _digest({k: v for k, v in value.items() if k not in {"digest", "created_at"}})
    if value["digest"] != expected:
        raise AuditError("snapshot manifest digest mismatch")
    return value


def load(path: Path) -> dict:
    # A snapshot is an operator-owned JSON file, not a reference tree input.
    with path.expanduser().open("r", encoding="utf-8") as stream:
        return _validate(json.load(stream))


def summary(value: dict) -> dict:
    entries = value["entries"].values()
    return {"files": sum(e["kind"] == "file" for e in entries),
            "directories": sum(e["kind"] == "directory" for e in entries),
            "symlinks": sum(e["kind"] == "symlink" for e in entries),
            "bytes": sum(e.get("bytes", 0) for e in entries)}


def clean_filename(name: str) -> str:
    """Only clean names containing control characters/line separators."""
    if not any(ord(c)<32 or 127<=ord(c)<=159 or c in "\u2028\u2029" for c in name):
        return name
    value = "".join(" " if ord(c)<32 or 127<=ord(c)<=159 or c in "\u2028\u2029" else c for c in name)
    return " ".join(value.split())


def load_cleanup(path: Path) -> dict:
    with path.expanduser().open("r", encoding="utf-8") as stream:
        plan = json.load(stream)
    if not isinstance(plan,dict) or plan.get("format")!=CLEANUP_FORMAT:
        raise AuditError("unrecognized filename cleanup plan: "+str(path))
    if plan.get("digest")!=_digest({k:v for k,v in plan.items() if k!="digest"}):
        raise AuditError("filename cleanup plan digest mismatch; use the original saved plan: "+str(path))
    issues=plan.get("issues")
    if not isinstance(issues,list) or not isinstance(plan.get("renames"),list) or not isinstance(plan.get("edits"),list):
        raise AuditError("malformed filename cleanup plan: "+str(path))
    if plan.get("can_apply") is not True or issues:
        details=[]
        for issue in issues[:5]:
            if isinstance(issue,dict):
                location=issue.get("path") or issue.get("note") or ""
                details.append((repr(location)+": " if location else "")+str(issue.get("reason","unknown blocker")))
            else:
                details.append(repr(issue))
        preview="; ".join(details) or "plan is not marked applicable"
        raise AuditError(f"filename cleanup blocked ({len(issues)} issue(s)): {preview}; inspect {path}")
    return plan


def cleanup_expected(before: dict, plan: dict) -> dict:
    """Project only explicitly planned changes; never ignore arbitrary hashes."""
    _validate(before)
    if (plan.get("format")!=CLEANUP_FORMAT or plan.get("can_apply") is not True
            or plan.get("issues") or plan.get("digest")!=_digest({k:v for k,v in plan.items() if k!="digest"})
            or plan.get("vault")!=before["vault"] or plan.get("before_digest")!=before["digest"]):
        raise AuditError("cleanup plan does not bind this baseline")
    entries=dict(before["entries"])
    seen=set()
    for edit in plan["edits"]:
        path=edit["path"]
        rel=PurePosixPath(path)
        if rel.is_absolute() or not rel.parts or ".." in rel.parts or rel.as_posix()!=path or "\x00" in path or path in seen:
            raise AuditError("invalid or duplicate cleanup edit")
        seen.add(path)
        old,new=edit["before"],edit["after"]
        for e in (old,new):
            if (not isinstance(e,dict) or set(e)!={"kind","mode","bytes","sha256"}
                    or e["kind"]!="file" or type(e["mode"]) is not int or not 0<=e["mode"]<=0o7777
                    or type(e["bytes"]) is not int or e["bytes"]<0
                    or not isinstance(e["sha256"],str) or not HEX.fullmatch(e["sha256"])):
                raise AuditError("invalid cleanup file manifest")
        if old["mode"]!=new["mode"] or old==new:
            raise AuditError("unexpected cleanup edit")
        if path.startswith("reference/"):
            key=path[len("reference/"):]
            if entries.get(key)!=old:
                raise AuditError("cleanup edit does not match baseline: "+repr(path))
            entries[key]=new
    destinations=set()
    for move in plan["renames"]:
        old,new=move["from"],move["to"]
        path=PurePosixPath(old)
        if (path.is_absolute() or not path.parts or ".." in path.parts or path.as_posix()!=old
                or not clean_filename(path.name) or clean_filename(path.name)==path.name
                or new!=path.with_name(clean_filename(path.name)).as_posix()
                or old==new or old not in entries or entries[old]["kind"]!="file"
                or new in before["entries"] or new in destinations):
            raise AuditError("invalid or conflicting approved filename rename: "+repr(old))
        entries[new]=entries.pop(old)
        destinations.add(new)
    content={"format":FORMAT,"vault":before["vault"],"scope":"reference","entries":entries}
    expected={**content,"digest":_digest(content),"created_at":before["created_at"]}
    return _validate(expected)


def compare(before: dict, after: dict, *, allow_additions: bool = False,
            cleanup_plan: dict | None = None) -> dict:
    _validate(before)
    _validate(after)
    if before["vault"] != after["vault"]:
        raise AuditError("snapshots must belong to the same vault root")
    expected=cleanup_expected(before,cleanup_plan) if cleanup_plan is not None else before
    old, new = expected["entries"], after["entries"]
    removed = [{"path": p, **old[p]} for p in sorted(old.keys() - new.keys())]
    added = [{"path": p, **new[p]} for p in sorted(new.keys() - old.keys())]
    modified = [{"path": p, "before": old[p], "after": new[p]}
                for p in sorted(old.keys() & new.keys()) if old[p] != new[p]]
    incomplete=[move for move in cleanup_plan["renames"] if move["from"] in new] if cleanup_plan else []
    return {"format": DIFF_FORMAT, "vault": before["vault"],
            "before_digest": before["digest"], "after_digest": after["digest"],
            **({"cleanup_plan_digest":cleanup_plan["digest"],"expected_digest":expected["digest"],
                "approved_renames":cleanup_plan["renames"],
                "approved_edits":[{"path":e["path"],"before":e["before"],"after":e["after"]} for e in cleanup_plan["edits"]],
                "incomplete_renames":incomplete} if cleanup_plan else {}),
            "before": summary(before), "after": summary(after),
            "allow_additions": allow_additions,
            "ok": not removed and not modified and not incomplete and (allow_additions or not added),
            "removed": removed, "modified": modified, "added": added,
            "counts": {"removed": len(removed), "modified": len(modified), "added": len(added)}}


def _external_path(path: Path, vault: Path) -> Path:
    path = path.expanduser().absolute()
    parent = path.parent.resolve(strict=True)
    result = parent / path.name
    if result == vault or vault in result.parents:
        raise AuditError("audit output must be outside the vault")
    return result


def new_directory(vault: Path, requested: Path | None = None) -> Path:
    vault = _vault(vault)
    if requested is None:
        # Ignore a TMPDIR inside the vault. The manifest is private, not a
        # generated corpus file or something Obsidian should synchronize.
        base = Path(tempfile.gettempdir()).resolve()
        if base == vault or vault in base.parents:
            base = Path("/tmp").resolve()
        if base == vault or vault in base.parents:
            raise AuditError("choose an audit directory outside the vault")
        return Path(tempfile.mkdtemp(prefix="docsrc-reference-audit-", dir=base))
    directory = _external_path(requested, vault)
    directory.mkdir(mode=0o700)
    return directory


def write_json(path: Path, value: dict, vault: Path) -> Path:
    path = _external_path(path, vault)
    # Flush a private temporary file, then publish without replacing an
    # existing snapshot, even if a competing process creates its name.
    fd, name = tempfile.mkstemp(prefix=".audit-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=True, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, path, follow_symlinks=False)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        temp.unlink(missing_ok=True)
    return path


@contextmanager
def migration_guard(vault: Path, *, directory: Path | None = None,
                    baseline: Path | None = None, cleanup_plan: Path | None = None):
    """Require unchanged complete reference contents across migration apply.

    An explicit earlier snapshot can also fence the apply. The after snapshot
    and diff are attempted even if import raises. Reports live outside the vault.
    """
    vault = _vault(vault)
    folder = new_directory(vault, directory)
    print("reference audit: " + str(folder), file=sys.stderr, flush=True)
    before = snapshot(vault)
    before_path = write_json(folder / "before.json", before, vault)
    info = {"directory": str(folder), "before": str(before_path), "ok": False}
    if baseline is not None:
        check = compare(load(baseline), before,
                        cleanup_plan=load_cleanup(cleanup_plan) if cleanup_plan is not None else None)
        write_json(folder / "baseline-diff.json", check, vault)
        if not check["ok"]:
            raise AuditError("reference differs from the supplied baseline; inspect " + str(folder))
    try:
        yield info
    finally:
        try:
            after = snapshot(vault)
            after_path = write_json(folder / "after.json", after, vault)
            diff = compare(before, after)
            diff_path = write_json(folder / "diff.json", diff, vault)
            info.update(after=str(after_path), diff=str(diff_path),
                        ok=diff["ok"], counts=diff["counts"])
        except (OSError, ValueError) as exc:
            # An incomplete post-scan cannot establish preservation.
            try:
                write_json(folder / "audit-error.json", {"error": str(exc), "ok": False}, vault)
            except OSError:
                pass
            raise AuditError("post-migration reference audit incomplete; inspect " + str(folder)) from exc
        if not diff["ok"]:
            raise AuditError("reference changed during migration; inspect " + str(diff_path))
        print("reference audit passed: " + str(diff_path), file=sys.stderr, flush=True)


def configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="audit_action", required=True)
    take = actions.add_parser("snapshot", help="hash the entire reference tree")
    take.add_argument("--vault", type=Path, required=True)
    take.add_argument("--output", type=Path, help="new external JSON file (default: private temp directory)")
    diff = actions.add_parser("compare", help="compare two saved snapshots")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    diff.add_argument("--allow-additions", action="store_true")
    diff.add_argument("--cleanup-plan", type=Path, help="approved filename cleanup plan; verify exact expected rename/edit hashes")
    diff.add_argument("--output", type=Path, help="new external diff JSON file")
    verify = actions.add_parser("verify", help="snapshot again and compare against an earlier snapshot")
    verify.add_argument("before", type=Path)
    verify.add_argument("--audit-dir", type=Path, help="new external report directory")
    verify.add_argument("--allow-additions", action="store_true")
    verify.add_argument("--cleanup-plan", type=Path, help="approved filename cleanup plan; verify exact expected rename/edit hashes")


def execute(args: argparse.Namespace) -> int:
    if args.audit_action == "snapshot":
        value = snapshot(args.vault)
        vault = Path(value["vault"])
        path = args.output or new_directory(vault) / "snapshot.json"
        path = write_json(path, value, vault)
        print(json.dumps({"snapshot": str(path), "digest": value["digest"], **summary(value)}, indent=2))
        return 0
    before = load(args.before)
    vault = Path(before["vault"])
    cleanup=load_cleanup(args.cleanup_plan) if args.cleanup_plan is not None else None
    if args.audit_action == "compare":
        after = load(args.after)
        report = compare(before, after, allow_additions=args.allow_additions, cleanup_plan=cleanup)
        if args.output:
            write_json(args.output, report, vault)
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return int(not report["ok"])
    folder = new_directory(vault, args.audit_dir)
    print("reference audit: " + str(folder), file=sys.stderr, flush=True)
    after = snapshot(vault)
    after_path = write_json(folder / "after.json", after, vault)
    report = compare(before, after, allow_additions=args.allow_additions, cleanup_plan=cleanup)
    diff_path = write_json(folder / "diff.json", report, vault)
    print(json.dumps({**report, "after_snapshot": str(after_path), "diff": str(diff_path)},
                     ensure_ascii=True, indent=2))
    return int(not report["ok"])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    configure(parser)
    try:
        return execute(parser.parse_args(argv))
    except (OSError, ValueError) as exc:
        print("corpus-audit: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

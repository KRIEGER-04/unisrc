"""Explicit, audited pre-migration cleanup of legacy Markdown filenames.

The operator approves exact path changes and exact replacement bytes. Raw
originals/captures are not rewritten. Plan data and recovery copies are kept
outside the vault. Only a stopped, legacy (not yet adopted) vault is eligible.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
from urllib.parse import quote, unquote, urlsplit

from . import corpus_audit as audit
from .commands import Conflict, CoreError
from .filesystem import fsync_dir, read_regular
from .legacy_migration import _db_snapshot, NOTE_TABLES, TABLES

DB = "reference/.ingest/index.sqlite"
SKIP = {".git", ".obsidian", ".docsrc", ".ingest", ".trash"}
PATH_FIELDS = {
    **{table: ("note_path",) for table in NOTE_TABLES},
    "ingest_files": ("output_path", "raw_path", "original_path"),
    "tweet_aliases": ("alias_path", "canonical_path"),
    "tweet_sources": ("source_path",),
    "tweet_live_captures": ("source_path",),
    "tweet_source_links": ("note_path", "source_path"),
    "tweet_evidence": ("note_path", "source_path"),
}
# Only rewrite actual link targets, not surrounding prose or code examples.
# Wiki links from the old plugin can themselves contain literal line breaks.
LINKS = re.compile(
    r"(?P<fence>^[ \t]{0,3}(?P<marker>\x60{3,}|~{3,})[^\n]*\n"
    r"[\s\S]*?(?:^[ \t]{0,3}(?P=marker)[ \t]*(?:\r?\n|$)|\Z))"
    r"|(?P<code>(?P<ticks>\x60+)[\s\S]*?(?P=ticks)(?!\x60))"
    r"|(?P<wiki>!?\[\[(?P<wikitarget>[^|\]]+)(?P<alias>\|[^\]]*)?\]\])"
    r"|(?P<md>(?P<lead>!?\[[^\]\n]*\]\()(?P<target><[^>]*>|(?:[^()\[\]<>]|\([^()]*\))*?)\))",
    re.M,
)


def _key(value: str) -> str:
    # Conservative collisions on case-insensitive/normalization-insensitive
    # filesystems, even when the current filesystem is case-sensitive.
    return unicodedata.normalize("NFC", value).casefold()


def _relative(value: str) -> PurePosixPath:
    if not isinstance(value,str) or "\x00" in value:
        raise ValueError("invalid cleanup path")
    p=PurePosixPath(value)
    if not p.parts or p.is_absolute() or ".." in p.parts or p.as_posix()!=value:
        raise ValueError("invalid cleanup path: "+repr(value))
    return p


def _path(root: Path, value: str, *, missing=False) -> Path:
    rel=_relative(value)
    p=root.joinpath(*rel.parts)
    # Check each directory component before any read, link or replace.
    parent=root
    for part in rel.parts[:-1]:
        parent=parent/part
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise Conflict("cleanup path has a symbolic/non-directory parent: "+repr(value))
    if os.path.lexists(p):
        if not stat.S_ISREG(p.lstat().st_mode):
            raise Conflict("cleanup path is not a regular file: "+repr(value))
    elif not missing:
        raise FileNotFoundError(str(p))
    return p


def _file_entry(path: Path) -> dict:
    # Stream originals; the old DB can be large. Reject a racing writer.
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise Conflict("not a regular file: "+repr(str(path)))
        h=hashlib.sha256()
        count=0
        while chunk:=stream.read(audit.BLOCK):
            count+=len(chunk)
            h.update(chunk)
            if count>before.st_size:
                raise Conflict("file grew during cleanup inventory")
        audit._same(before,os.fstat(stream.fileno()),str(path))
        audit._same(before,path.lstat(),str(path))
        if count!=before.st_size:
            raise Conflict("file changed during cleanup inventory")
    return {"kind":"file","mode":stat.S_IMODE(before.st_mode),"bytes":count,"sha256":h.hexdigest()}


def _match(path: Path, entry: dict, *, mode=True) -> None:
    current=_file_entry(path)
    if not mode:
        current["mode"]=entry["mode"]
    if current!=entry:
        raise Conflict("cleanup file differs from approved bytes: "+repr(str(path)))


def _copy(source: Path, destination: Path, expected: dict) -> None:
    # Payload/backups live in a private operator directory. Never overwrite.
    _match(source,expected)
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    out=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"rb") as stream,os.fdopen(out,"wb") as target:
        shutil.copyfileobj(stream,target,audit.BLOCK)
        target.flush()
        os.fsync(target.fileno())
    _match(destination,expected,mode=False)
    _match(source,expected)


def _write_payload(path: Path, data: bytes, mode: int) -> dict:
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return {"kind":"file","mode":mode,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}


def _notes(vault: Path, issues: list) -> list[str]:
    notes=[]
    def onerror(exc):
        issues.append({"path":str(exc.filename),"reason":str(exc)})
    for folder,dirs,files in os.walk(vault,followlinks=False,onerror=onerror):
        here=Path(folder)
        rel=here.relative_to(vault)
        parts=rel.parts
        # Raw/archive Markdown is evidence, not an editable note. Nested
        # Docsrc libraries and plugin configuration must not be touched.
        keep=[]
        for name in sorted(dirs):
            child=here/name
            if (name in SKIP or child.is_symlink() or
                    (parts and parts[0]=="reference" and name=="raw") or
                    os.path.lexists(child/".docsrc"/"installation.json")):
                continue
            keep.append(name)
        dirs[:]=keep
        for name in sorted(files):
            p=here/name
            if p.suffix.lower()==".md" and not p.is_symlink():
                notes.append(p.relative_to(vault).as_posix())
    return notes


class Links:
    def __init__(self,vault: Path,notes: list[str],renames: dict[str,str]):
        self.vault=vault
        self.renames=renames
        self.exact=defaultdict(set)
        self.short=defaultdict(set)
        for path in notes:
            # Obsidian's shortest-unique-path and extensionless wikilinks.
            values={path, str(PurePosixPath(path).with_suffix(""))}
            for value in values:
                self.exact[_key(value)].add(path)
                parts=PurePosixPath(value).parts
                for i in range(1,len(parts)):
                    self.short[_key("/".join(parts[i:]))].add(path)

    def candidates(self,target: str,containing: str,wiki: bool):
        if target.startswith("file://"):
            u=urlsplit(target)
            if u.netloc:
                return set()
            path=Path(unquote(u.path))
            try:
                value=path.relative_to(self.vault).as_posix()
            except ValueError:
                return set()
            return set(self.exact.get(_key(value),()))
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:",target):
            return set()
        if target.startswith("/"):
            return set(self.exact.get(_key(target.lstrip("/")),()))
        parent=posixpath.dirname(containing)
        relative=posixpath.normpath(posixpath.join(parent,target))
        if target.startswith(("./","../")) or not wiki:
            return set(self.exact.get(_key(relative),()))
        matches=set(self.exact.get(_key(target),()))
        if "/" in target:
            matches.update(self.exact.get(_key(relative),()))
        if matches:
            return matches
        return set(self.short.get(_key(target),()))

    def resolve(self,target: str,containing: str,wiki: bool,issues: list):
        # Preserve subheading/block fragments and aliases. Try literal first:
        # percent characters can be literal in an Obsidian wikilink.
        base,sep,anchor=target.partition("#")
        if not base:
            return None
        matches=self.candidates(base,containing,wiki)
        if not matches and "%" in base:
            matches=self.candidates(unquote(base),containing,wiki)
        affected=matches & self.renames.keys()
        if not affected:
            return None
        if len(matches)!=1:
            issues.append({"path":containing,"reason":"ambiguous link to a renamed note","target":target,
                           "candidates":sorted(matches)})
            return None
        old=next(iter(affected))
        new=self.renames[old]
        if base.startswith("file://"):
            rendered=(self.vault/new).as_uri()
        elif wiki:
            if base.startswith(("./","../")):
                rendered=posixpath.relpath(new,posixpath.dirname(containing))
                if not rendered.startswith(("./","../")):
                    rendered="./"+rendered
            else:
                rendered=("/" if base.startswith("/") else "")+new
            if not unquote(base).lower().endswith(".md"):
                rendered=str(PurePosixPath(rendered).with_suffix(""))
                if base.startswith("./") and not rendered.startswith(("./","../")):
                    rendered="./"+rendered
        else:
            rendered=quote(posixpath.relpath(new,posixpath.dirname(containing)),safe="/.-_~")
        return rendered+(sep+anchor if sep else "")

    def rewrite(self,text: str,containing: str,issues: list) -> tuple[str,int]:
        count=0
        def change(match):
            nonlocal count
            if match["fence"] is not None or match["code"] is not None:
                return match[0]
            if match["wiki"] is not None:
                target=self.resolve(match["wikitarget"],containing,True,issues)
                if target is None:
                    return match[0]
                count+=1
                start="![[" if match[0].startswith("!") else "[["
                return start+target+(match["alias"] or "")+"]]"
            value=match["target"]
            angle=value.startswith("<") and value.endswith(">")
            target=value[1:-1] if angle else value
            result=self.resolve(target,containing,False,issues)
            # Common Markdown links with optional title.
            title=""
            if result is None and not angle:
                m=re.fullmatch(r"""([\s\S]+?)([ \t]+(?:"[^"\n]*"|'[^'\n]*'))""",target)
                if m:
                    result=self.resolve(m[1],containing,False,issues)
                    title=m[2]
            if result is None:
                return match[0]
            count+=1
            return match["lead"]+("<"+result+">" if angle else result)+title+")"
        return LINKS.sub(change,text),count


def _registry_payload(vault: Path, folder: Path, before: dict, renames: dict[str,str]) -> tuple[dict|None,dict]:
    """Prepare exact replacement SQLite bytes without opening the live DB."""
    key=DB[len("reference/"):]
    if key not in before["entries"] or before["entries"][key]["kind"]!="file":
        raise CoreError("legacy database missing: "+DB)
    source=_path(vault,DB)
    expected=before["entries"][key]
    original=folder/"registry.before.sqlite"
    digest=_db_snapshot(source,original)
    if digest!=expected["sha256"]:
        raise Conflict("legacy database changed after baseline")
    staged=folder/"registry.after.sqlite"
    # _db_snapshot checked quiescence and copied bytes without opening source.
    _copy(original,staged,{**expected,"mode":_file_entry(original)["mode"]})
    full={}
    catalog={}
    def register(mapping,old,new):
        key=_key(old)
        if key in mapping and mapping[key]!=new:
            raise Conflict("ambiguous path mapping in legacy registry: "+repr(old))
        mapping[key]=new
    for old,new in renames.items():
        register(full,old,new)
        register(full,str(vault/old),str(vault/new))
        register(catalog,old,new)
        register(catalog,str(PurePosixPath(old).with_suffix("")),str(PurePosixPath(new).with_suffix("")))
    counts={}
    db=sqlite3.connect(staged)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=DELETE")
        if db.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise CoreError("legacy SQLite integrity check failed")
        objects=db.execute("SELECT type,name FROM sqlite_master").fetchall()
        names={n for t,n in objects if t=="table"}
        if not set(TABLES)<=names or any(t=="trigger" for t,n in objects):
            raise CoreError("unexpected legacy schema or triggers; refusing path cleanup")
        with db:
            for table,fields in PATH_FIELDS.items():
                for field in fields:
                    mapping=catalog if table=="tweet_catalog" else full
                    values=db.execute(f'SELECT DISTINCT "{field}" FROM "{table}" WHERE "{field}" IS NOT NULL').fetchall()
                    count=0
                    for (old,) in values:
                        if not isinstance(old,str):
                            continue
                        new=mapping.get(_key(old))
                        if new is not None and new!=old:
                            cur=db.execute(f'UPDATE "{table}" SET "{field}"=? WHERE "{field}"=?',(new,old))
                            count+=cur.rowcount
                    if count:
                        counts[table+"."+field]=count
        if db.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise CoreError("prepared SQLite integrity check failed")
    finally:
        db.close()
    if not counts:
        return None,counts
    # The prepared file is the exact approved payload, not a fresh SQL run
    # whose SQLite page bytes could differ at apply time.
    with staged.open("rb") as stream:
        os.fsync(stream.fileno())
    new={**_file_entry(staged),"mode":expected["mode"]}
    return {"path":DB,"kind":"registry","before":expected,"after":new,
            "backup":original.name,"payload":staged.name},counts


def _not_managed(vault: Path):
    if os.path.lexists(vault/".docsrc"/"installation.json"):
        raise CoreError("filename cleanup is for the legacy vault before Docsrc adoption")


def plan(vault: Path, *, directory: Path|None=None, baseline: Path|None=None) -> dict:
    vault=audit._vault(vault)
    _not_managed(vault)
    folder=audit.new_directory(vault,directory)
    before=audit.snapshot(vault)
    if baseline is not None and not audit.compare(audit.load(baseline),before)["ok"]:
        raise Conflict("reference differs from the supplied baseline")
    audit.write_json(folder/"before.json",before,vault)
    issues=[]
    moves=[]
    renames={}
    preserved_backup_paths=[]
    entries=before["entries"]
    occupied=defaultdict(set)
    for path in entries:
        occupied[_key(path)].add(path)
    for rel,entry in sorted(entries.items()):
        if rel==".":
            continue
        p=PurePosixPath(rel)
        name=audit.clean_filename(p.name)
        if name==p.name:
            continue
        # Historical backup paths are evidence, not live note paths. Keep
        # every original path and byte in the audit; do not make a backup
        # filename a blocker for cleanup of the active corpus.
        if p.parts[:2]==(".ingest","backups"):
            preserved_backup_paths.append("reference/"+rel)
            continue
        # Legacy note names are the editable corpus. Raw sources, captures,
        # symbolic links and directory trees are immutable migration evidence;
        # report any such malformed name instead of guessing their references.
        if (entry["kind"]!="file" or p.suffix.lower()!=".md" or
                any(x in {"raw",".ingest","assets"} for x in p.parts[:-1])):
            issues.append({"path":"reference/"+rel,"reason":"malformed non-note path requires explicit evidence-safe reconciliation"})
            continue
        if not name or name in {".",".."} or name.startswith(".") or any(c in name for c in "[]|#\\"):
            issues.append({"path":"reference/"+rel,"reason":"cleaned name would not be a safe Obsidian note filename"})
            continue
        new=p.with_name(name).as_posix()
        if occupied.get(_key(new)) or os.path.lexists(vault/"reference"/new):
            issues.append({"path":"reference/"+rel,"reason":"normalized filename collision","target":"reference/"+new,
                           "conflicts":sorted(occupied.get(_key(new),()))})
            continue
        occupied[_key(new)].add(new)
        moves.append({"from":rel,"to":new})
        renames["reference/"+rel]="reference/"+new
    edits=[]
    backups=[]
    db_counts={}
    notes=_notes(vault,issues) if moves else []
    if moves:
        for suffix in ("-wal","-journal","-shm"):
            if os.path.lexists(vault/(DB+suffix)):
                issues.append({"path":DB+suffix,"reason":"close legacy SQLite readers/writers and checkpoint before cleanup"})
    if moves and not issues:
        links=Links(vault,notes,renames)
        try:
            for rel in sorted(notes):
                file=_path(vault,rel)
                # Don't read/archive arbitrary files: only Markdown notes.
                raw=read_regular(file,None)
                try:
                    text=raw.decode("utf-8")
                except UnicodeDecodeError:
                    # An unreadable note cannot be proven free of backlinks.
                    issues.append({"path":rel,"reason":"Markdown not UTF-8; link review required"})
                    continue
                output,count=links.rewrite(text,rel,issues)
                if not count or output==text:
                    continue
                old=_file_entry(file)
                if hashlib.sha256(raw).hexdigest()!=old["sha256"]:
                    raise Conflict("note changed during link planning: "+repr(rel))
                if rel.startswith("reference/") and entries.get(rel[10:])!=old:
                    raise Conflict("reference note changed during cleanup planning")
                index=len(edits)
                backup=folder/f"note-{index:06d}.before"
                payload=folder/f"note-{index:06d}.after"
                _copy(file,backup,old)
                new=_write_payload(payload,output.encode("utf-8"),old["mode"])
                edits.append({"path":rel,"kind":"links","before":old,"after":new,"links":count,
                              "backup":backup.name,"payload":payload.name})
            if not issues:
                edit,db_counts=_registry_payload(vault,folder,before,renames)
                if edit:
                    edits.append(edit)
                edited={e["path"] for e in edits}
                for i,move in enumerate(moves):
                    rel="reference/"+move["from"]
                    if rel in edited:
                        continue
                    backup=folder/f"rename-{i:06d}.before"
                    _copy(_path(vault,rel),backup,entries[move["from"]])
                    backups.append({"path":rel,"before":entries[move["from"]],"backup":backup.name})
        except (CoreError,OSError,ValueError,sqlite3.Error) as exc:
            issues.append({"reason":str(exc)})
    after_scan=audit.snapshot(vault)
    if not audit.compare(before,after_scan)["ok"]:
        issues.append({"reason":"reference changed during cleanup planning; stop all writers"})
    content={"format":audit.CLEANUP_FORMAT,"vault":str(vault),"directory":str(folder),
             "before_digest":before["digest"],"renames":moves,"edits":edits,
             "rename_backups":backups,"registry_updates":db_counts,
             "preserved_backup_paths":preserved_backup_paths,
             "issues":issues,"can_apply":not issues}
    result={**content,"digest":audit._digest(content)}
    if result["can_apply"]:
        audit.write_json(folder/"expected.json",audit.cleanup_expected(before,result),vault)
    audit.write_json(folder/"plan.json",result,vault)
    fsync_dir(folder)
    return result


def _payload(folder: Path,name: str) -> Path:
    if not isinstance(name,str) or not name or Path(name).name!=name or name.startswith("."):
        raise ValueError("invalid cleanup payload filename")
    return _path(folder,name)


def _replace(path: Path,payload: Path,old: dict,new: dict) -> None:
    _match(path,old)
    _match(payload,new,mode=False)
    fd,name=tempfile.mkstemp(prefix=".docsrc-cleanup-",dir=path.parent)
    temp=Path(name)
    try:
        with os.fdopen(fd,"wb") as out,payload.open("rb") as stream:
            shutil.copyfileobj(stream,out,audit.BLOCK)
            out.flush()
            os.fsync(out.fileno())
        # Preserve mode and supported stat metadata. New mtime deliberately
        # invalidates legacy index stat caches for changed note bytes.
        shutil.copystat(path,temp,follow_symlinks=False)
        os.utime(temp,None)
        _match(temp,new)
        _match(path,old)
        os.replace(temp,path)
        fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _intermediate(vault: Path,before: dict,current: dict,prepared: dict) -> None:
    """Resume only a mixture of the approved old and new states."""
    old=before["entries"]
    now=current["entries"]
    edits={e["path"][10:]:e for e in prepared["edits"] if e["path"].startswith("reference/")}
    moves={m["from"]:m["to"] for m in prepared["renames"]}
    allowed=set(old)|set(moves.values())
    if set(now)-allowed:
        raise Conflict("unapproved additions during filename cleanup")
    for rel,entry in old.items():
        edit=edits.get(rel)
        variants=[entry,edit["after"]] if edit else [entry]
        if rel not in moves:
            if now.get(rel) not in variants:
                raise Conflict("unapproved change during cleanup: "+repr(rel))
            continue
        target=moves[rel]
        a,b=now.get(rel),now.get(target)
        if a is None and b is None or a is not None and a not in variants or b is not None and b not in variants:
            raise Conflict("rename bytes differ or missing: "+repr(rel))
        if a is not None and b is not None:
            x=_path(vault,"reference/"+rel)
            y=_path(vault,"reference/"+target)
            if a!=b or not os.path.samefile(x,y):
                raise Conflict("rename destination independently occupied: "+repr(target))


def apply(vault: Path, *, directory: Path, confirm: str, baseline: Path|None=None) -> dict:
    vault=audit._vault(vault)
    _not_managed(vault)
    folder=directory.expanduser().resolve(strict=True)
    if vault==folder or vault in folder.parents or not folder.is_dir() or folder.stat().st_mode&0o077:
        raise ValueError("select a private external cleanup plan directory")
    prepared=audit.load_cleanup(folder/"plan.json")
    if prepared["vault"]!=str(vault) or prepared["directory"]!=str(folder) or prepared["digest"]!=confirm:
        raise Conflict("cleanup confirmation or vault differs from saved plan")
    before=audit.load(folder/"before.json")
    expected=audit.cleanup_expected(before,prepared)
    if baseline is not None and audit.load(baseline)["digest"]!=before["digest"]:
        raise Conflict("cleanup baseline differs from saved plan")
    # No live SQLite sidecar may be discarded by a replacement.
    for suffix in ("-wal","-journal","-shm"):
        side=vault/(DB+suffix)
        if os.path.lexists(side):
            raise CoreError("stop/checkpoint legacy SQLite and close all readers/writers before cleanup")
    current=audit.snapshot(vault)
    _intermediate(vault,before,current,prepared)
    moves={"reference/"+m["from"]:"reference/"+m["to"] for m in prepared["renames"]}
    edits={e["path"]:e for e in prepared["edits"]}
    for edit in edits.values():
        _match(_payload(folder,edit["backup"]),edit["before"],mode=False)
        _match(_payload(folder,edit["payload"]),edit["after"],mode=False)
        if not edit["path"].startswith("reference/"):
            path=_path(vault,edit["path"])
            if _file_entry(path) not in (edit["before"],edit["after"]):
                raise Conflict("backlink note changed since cleanup plan: "+repr(edit["path"]))
    for record in prepared["rename_backups"]:
        _match(_payload(folder,record["backup"]),record["before"],mode=False)
    run=Path(tempfile.mkdtemp(prefix="apply-",dir=folder))
    audit.write_json(run/"before.json",current,vault)
    try:
        # Rewrite note links first, move exact files, publish DB last. A
        # process interruption leaves a resumable mixture of approved states.
        for edit in (e for e in edits.values() if e["kind"]=="links"):
            rel=edit["path"]
            path=_path(vault,rel,missing=True)
            if not os.path.lexists(path) and rel in moves:
                path=_path(vault,moves[rel])
            value=_file_entry(path)
            if value==edit["before"]:
                _replace(path,_payload(folder,edit["payload"]),edit["before"],edit["after"])
            elif value!=edit["after"]:
                raise Conflict("note differs from approved cleanup edit: "+repr(rel))
        for old,new in moves.items():
            src=_path(vault,old,missing=True)
            dst=_path(vault,new,missing=True)
            entry=expected["entries"][new[10:]]
            if not os.path.lexists(src):
                _match(dst,entry)
                continue
            _match(src,entry)
            if not os.path.lexists(dst):
                os.link(src,dst,follow_symlinks=False)
                fsync_dir(dst.parent)
            _match(dst,entry)
            if not os.path.samefile(src,dst):
                raise Conflict("rename destination is not the original inode: "+repr(new))
            src.unlink()
            fsync_dir(src.parent)
        if DB in edits:
            edit=edits[DB]
            path=_path(vault,DB)
            value=_file_entry(path)
            if value==edit["before"]:
                _replace(path,_payload(folder,edit["payload"]),edit["before"],edit["after"])
            elif value!=edit["after"]:
                raise Conflict("legacy database changed during cleanup")
    finally:
        after=audit.snapshot(vault)
        audit.write_json(run/"after.json",after,vault)
        diff=audit.compare(before,after,cleanup_plan=prepared)
        audit.write_json(run/"diff.json",diff,vault)
    if not diff["ok"]:
        raise Conflict("filename cleanup incomplete or changed unexpected bytes; inspect "+str(run))
    for edit in edits.values():
        if not edit["path"].startswith("reference/"):
            _match(_path(vault,edit["path"]),edit["after"])
    return {"status":"cleaned","digest":confirm,"plan":str(folder/"plan.json"),
            "before":str(folder/"before.json"),"after":str(run/"after.json"),
            "diff":str(run/"diff.json"),"renamed":len(moves),"edited":len(edits),
            "registry_updates":prepared["registry_updates"],"ok":True}

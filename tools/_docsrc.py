#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import datetime as dt
import difflib
import hashlib
import html
import getpass
import json
import mimetypes
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse, unquote

CLI_NAME = Path(sys.argv[0]).name
if CLI_NAME not in {"docget", "docexport", "src", "source", "sources", "ingest-source"}:
    CLI_NAME = "docget"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".tif", ".tiff"}
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".caf", ".mpga", ".mp2"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"}
VTT_EXTS = {".vtt"}
TEXT_EXTS = {".txt"}
BOOK_EXTS = {".pdf", ".epub", ".mobi", ".azw3"}
DOCUMENT_EXTS = {".pdf", ".docx", ".txt"}

WHISPER_MODEL = os.environ.get(
    "INGEST_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo"
)
DEFAULT_VISION_BASE_URL = "https://openrouter.ai/api/v1"

TWEET_CONTENT_FAILURE_LIMIT = 1

# Processor labels are recorded for provenance. Exact duplicate source bytes are
# skipped by default even if a later script version uses a different processor;
# reprocessing should be an explicit decision rather than an automatic token/
# compute expense.
PROCESSOR_VERSIONS = {
    "tweet_vision": "v8",
    "mixed_vision": "v3",
    "book_pdf": "v8",
    "book_epub": "v7",
    "book_ebook": "v7",
    "document_pdf": "v8",
    "document_docx": "v2",
    "document_text": "v2",
    "audio": "v1",
    "video": "v1",
    "vtt": "v1",
    "image_ocr": "v1",
    "youtube": "v1",
}


# ---------------------------------------------------------------------------
# Terminal UI
# ---------------------------------------------------------------------------

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_RED = "\033[31m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_BLUE = "\033[34m"
ANSI_MAGENTA = "\033[35m"
ANSI_CYAN = "\033[36m"


def color_enabled(stream) -> bool:
    """Use color interactively; keep redirected/piped output machine-clean."""
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    if os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE"):
        return True
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def paint(text: object, *codes: str, stream=sys.stdout) -> str:
    value = str(text)
    if not color_enabled(stream) or not codes:
        return value
    return "".join(codes) + value + ANSI_RESET


def ui_section(title: str, *, stream=sys.stdout) -> None:
    print(paint(title, ANSI_BOLD, ANSI_CYAN, stream=stream), file=stream)


def ui_kv(key: str, value: object, *, stream=sys.stdout, indent: int = 2) -> None:
    label = paint(f"{key:<14}", ANSI_DIM, stream=stream)
    print(" " * indent + f"{label} {value}", file=stream)


def ui_summary(title: str, rows, *, stream=sys.stdout) -> None:
    """Compact multi-line result block instead of dense comma-separated prose."""
    ui_section(title, stream=stream)
    for key, value in rows:
        ui_kv(str(key), value, stream=stream)


def ui_note(message: str, *, stream=sys.stdout) -> None:
    print("  " + paint("•", ANSI_CYAN, stream=stream) + f" {message}", file=stream)


def ui_success(message: str, *, stream=sys.stdout) -> None:
    print("  " + paint("✓", ANSI_GREEN, ANSI_BOLD, stream=stream) + f" {message}", file=stream)


def ui_skip(message: str, *, stream=sys.stdout) -> None:
    print("  " + paint("–", ANSI_YELLOW, stream=stream) + f" {message}", file=stream)


def ui_warning(message: str, *, stream=sys.stderr) -> None:
    print("  " + paint("!", ANSI_YELLOW, ANSI_BOLD, stream=stream) + f" {message}", file=stream)


def ui_error(message: str, *, stream=sys.stderr) -> None:
    print("  " + paint("✗", ANSI_RED, ANSI_BOLD, stream=stream) + f" {message}", file=stream)


def ui_output_path(path: Path | str) -> None:
    value = paint(path, ANSI_GREEN, stream=sys.stdout)
    print("  " + paint("→", ANSI_GREEN, stream=sys.stdout) + f" {value}")


def progress_label(index: int, total: int, *, width: int = 10) -> str:
    """
    Human-friendly batch progress. The bar is interactive-only so logs/files
    stay compact when redirected. Underlying tools such as mlx-whisper and
    yt-dlp keep their own native progress output.
    """
    if total <= 0:
        return "[0/0]"
    if not color_enabled(sys.stderr):
        return f"[{index}/{total}]"
    filled = min(width, max(0, round(width * index / total)))
    return f"[{'█' * filled}{'░' * (width - filled)}] {index}/{total}"


def _style_log_message(msg: str) -> str:
    """Highlight status words while preserving the existing diagnostic text."""
    stream = sys.stderr
    if not color_enabled(stream):
        return msg

    # Color a leading progress prefix independently.
    m = re.match(r"^(\[[^\]]+\](?:\s+\d+/\d+)?)\s+(.*)$", msg)
    if m:
        prefix = paint(m.group(1), ANSI_DIM, ANSI_CYAN, stream=stream)
        rest = m.group(2)
    else:
        prefix = ""
        rest = msg

    rules = (
        (r"\b(OK|DONE|GENERATED|INSTALLED|SUCCESS)\b", ANSI_GREEN),
        (r"\b(FAILED|ERROR|FAIL)\b", ANSI_RED),
        (r"\b(SKIP|SKIPPED|DUPLICATE|BLOCKED)\b", ANSI_YELLOW),
        (r"\b(CLASSIFY|PARSE|REINDEX|TRANSCRIBE|OCR|INGEST|DOWNLOAD)\b", ANSI_CYAN),
    )
    for pattern, color in rules:
        rest = re.sub(
            pattern,
            lambda mm, c=color: paint(mm.group(1), c, ANSI_BOLD, stream=stream),
            rest,
            count=1,
            flags=re.I,
        )
        if ANSI_RESET in rest:
            break

    if rest.lower().startswith("warning:"):
        rest = paint("warning:", ANSI_YELLOW, ANSI_BOLD, stream=stream) + rest[8:]

    return (prefix + " " + rest).strip() if prefix else rest


def die(msg: str) -> None:
    ui_error(msg)
    raise SystemExit(1)


def log(msg: str) -> None:
    print(_style_log_message(msg), file=sys.stderr)


def now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def require(cmd: str, hint: str) -> None:
    if shutil.which(cmd) is None:
        die(f"`{cmd}` is required. {hint}")


def run(cmd, *, capture=False):
    kw = {"check": True, "text": True}
    if capture:
        kw |= {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    return subprocess.run(cmd, **kw)


def library_root_valid(root: Path, vault_id: str | None = None) -> bool:
    """A deliberately bound plain library or an existing Obsidian vault."""
    marker = root / ".docsrc-library"
    if marker.is_symlink():
        return False
    if marker.exists():
        try:
            if not marker.is_file() or marker.stat().st_size > 4096:
                return False
            data = json.loads(marker.read_bytes())
            return (data.get("schema") == "DocsrcLibrary/v1"
                    and bool(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}", data["vault_id"]))
                    and bool(re.fullmatch(r"[a-f0-9]{32}", data["library_id"]))
                    and (vault_id is None or data["vault_id"] == vault_id))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
    obsidian = root / ".obsidian"
    return obsidian.is_dir() and not obsidian.is_symlink()


def vault_root() -> Path:
    root = Path.cwd().resolve()
    if not library_root_valid(root):
        die("run from the Obsidian vault or explicitly initialized Docsrc library root")
    return root


def vault_paths(root: Path) -> dict[str, Path]:
    ref = root / "reference"
    d = {
        # Tweets
        "tweet_raw": ref / "tweets" / "raw",
        "tweet_posts": ref / "tweets" / "posts",
        "tweet_authors": ref / "tweets" / "authors",

        # Books. Raw storage is intentionally NOT partitioned by file type;
        # the extension already carries that information. Semantic directory
        # hierarchy from an explicit directory import may still be preserved.
        "book_raw": ref / "books" / "raw",
        "books": ref / "books",

        # Documents: same flat raw-storage invariant as books.
        "doc_raw": ref / "documents" / "raw",
        "documents": ref / "documents",
        "document_assets": ref / "documents" / "assets",

        # Transcripts: audio/video/subtitle originals share one raw namespace.
        "transcript_raw": ref / "transcripts" / "raw",
        "transcript_youtube": ref / "transcripts" / "youtube",
        "transcript_audio": ref / "transcripts" / "audio",
        "transcript_video": ref / "transcripts" / "video",
        "transcript_subtitles": ref / "transcripts" / "subtitles",
        "transcript_spotify": ref / "transcripts" / "spotify",

        # Textual image clippings (quotes, photographed excerpts, etc.)
        "clippings": ref / "clippings",
        "clipping_raw": ref / "clippings" / "raw",

        # Generic/non-text images
        "image_raw": ref / "images" / "raw",
        "images": ref / "images",

        # Web Clipper sources + generated cross-source views
        "websites": ref / "websites",
        "views": ref / "views",
        "author_views": ref / "views" / "authors",

        # Internal state
        "state": ref / ".ingest",
        "tweet_cache": ref / ".ingest" / "cache" / "tweets",
        "clipping_cache": ref / ".ingest" / "cache" / "clippings",
    }
    return d


def ensure_layout(root: Path) -> dict[str, Path]:
    paths = vault_paths(root)
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return paths


def db_open(path: Path, *, connection=None) -> sqlite3.Connection:
    db = connection if connection is not None else sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS tweet_live_captures (
      sha256 TEXT PRIMARY KEY, source_path TEXT NOT NULL, status_id TEXT NOT NULL,
      author_key TEXT, timestamp_minute TEXT, timestamp_date TEXT, text TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_live_capture_status ON tweet_live_captures(status_id);
    CREATE TABLE IF NOT EXISTS tweet_note_fingerprints (
      note_path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tweet_capture_refs (
      note_path TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(note_path,name)
    );
    CREATE TABLE IF NOT EXISTS tweet_source_links (
      screenshot_sha256 TEXT NOT NULL, source_path TEXT NOT NULL,
      note_path TEXT NOT NULL, match_reason TEXT NOT NULL, similarity REAL NOT NULL,
      PRIMARY KEY(screenshot_sha256,note_path)
    );
    CREATE INDEX IF NOT EXISTS idx_tweet_source_links_note ON tweet_source_links(note_path);
    CREATE TABLE IF NOT EXISTS tweet_aliases (
      alias_path TEXT PRIMARY KEY, canonical_path TEXT NOT NULL, reason TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tweet_evidence (
      source_kind TEXT NOT NULL, source_id TEXT NOT NULL, source_path TEXT NOT NULL,
      note_path TEXT NOT NULL, PRIMARY KEY(source_kind,source_id,note_path)
    );
    CREATE INDEX IF NOT EXISTS idx_tweet_evidence_note ON tweet_evidence(note_path);
    CREATE TABLE IF NOT EXISTS tweet_registry_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS ingest_files (
      kind TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      raw_path TEXT NOT NULL,
      original_path TEXT,
      processed_at TEXT,
      processor TEXT,
      output_path TEXT,
      source_id TEXT,
      error TEXT,
      failure_count INTEGER NOT NULL DEFAULT 0,
      failure_class TEXT,
      last_failed_at TEXT,
      PRIMARY KEY(kind, sha256)
    );

    CREATE TABLE IF NOT EXISTS tweets (
      fingerprint TEXT PRIMARY KEY,
      author TEXT,
      author_key TEXT,
      handle TEXT,
      timestamp_iso TEXT,
      timestamp_raw TEXT,
      text TEXT NOT NULL,
      relation TEXT,
      context_note TEXT,
      media_json TEXT,
      quoted_tweet_json TEXT,
      conversation_json TEXT,
      is_partial INTEGER NOT NULL DEFAULT 0,
      first_seen_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS tweet_sources (
      fingerprint TEXT NOT NULL,
      screenshot_sha256 TEXT NOT NULL,
      source_path TEXT NOT NULL,
      PRIMARY KEY(fingerprint, screenshot_sha256)
    );

    CREATE TABLE IF NOT EXISTS tweet_catalog (
      note_path TEXT PRIMARY KEY,
      author TEXT,
      author_key TEXT,
      handle TEXT,
      year TEXT NOT NULL,
      display_date TEXT NOT NULL,
      source_kind TEXT NOT NULL,
      tweet_url TEXT,
      text TEXT
    );

    CREATE TABLE IF NOT EXISTS tweet_note_index (
      note_path TEXT PRIMARY KEY,
      mtime_ns INTEGER NOT NULL,
      size_bytes INTEGER NOT NULL,
      source_kind TEXT NOT NULL,
      author TEXT,
      author_key TEXT,
      handle TEXT,
      timestamp_minute TEXT,
      timestamp_date TEXT,
      year TEXT NOT NULL,
      sortkey TEXT NOT NULL,
      display_date TEXT NOT NULL,
      tweet_url TEXT,
      status_id TEXT,
      text TEXT,
      indexed_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_tweet_note_plugin_minute_legacy
      ON tweet_note_index(source_kind, handle, timestamp_minute);

    CREATE INDEX IF NOT EXISTS idx_tweet_note_plugin_date_legacy
      ON tweet_note_index(source_kind, handle, timestamp_date);

    CREATE TABLE IF NOT EXISTS tweet_screenshot_duplicates (
      screenshot_sha256 TEXT PRIMARY KEY,
      note_path TEXT NOT NULL,
      match_reason TEXT NOT NULL,
      similarity REAL NOT NULL,
      matched_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_tweet_catalog_handle_legacy
      ON tweet_catalog(handle);

    CREATE INDEX IF NOT EXISTS idx_tweet_catalog_author
      ON tweet_catalog(author);

    CREATE TABLE IF NOT EXISTS author_source_index (
      note_path TEXT PRIMARY KEY,
      mtime_ns INTEGER NOT NULL,
      size_bytes INTEGER NOT NULL,
      source_kind TEXT NOT NULL,
      author_key TEXT,
      author_display TEXT,
      author_handle TEXT,
      title TEXT NOT NULL,
      source_url TEXT,
      source_date TEXT,
      resolution_method TEXT,
      confidence REAL,
      indexed_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_author_source_key
      ON author_source_index(author_key, source_kind);

    CREATE TABLE IF NOT EXISTS note_tags (
      note_path TEXT NOT NULL,
      tag TEXT NOT NULL,
      origin TEXT NOT NULL DEFAULT 'markdown',
      PRIMARY KEY(note_path, tag)
    );

    CREATE INDEX IF NOT EXISTS idx_note_tags_tag
      ON note_tags(tag, note_path);

    CREATE TABLE IF NOT EXISTS raw_source_index (
      category TEXT NOT NULL,
      root_name TEXT NOT NULL,
      relpath TEXT NOT NULL,
      size_bytes INTEGER NOT NULL,
      mtime_ns INTEGER NOT NULL,
      sha256 TEXT NOT NULL,
      indexed_at TEXT NOT NULL,
      PRIMARY KEY(category, root_name, relpath)
    );

    CREATE INDEX IF NOT EXISTS idx_raw_source_hash
      ON raw_source_index(category, sha256);
    """)
    ingest_cols = {
        r["name"] for r in db.execute("PRAGMA table_info(ingest_files)")
    }
    if "output_path" not in ingest_cols:
        db.execute("ALTER TABLE ingest_files ADD COLUMN output_path TEXT")
    if "source_id" not in ingest_cols:
        db.execute("ALTER TABLE ingest_files ADD COLUMN source_id TEXT")
    if "failure_count" not in ingest_cols:
        db.execute(
            "ALTER TABLE ingest_files "
            "ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0"
        )
    if "failure_class" not in ingest_cols:
        db.execute(
            "ALTER TABLE ingest_files ADD COLUMN failure_class TEXT"
        )
    if "last_failed_at" not in ingest_cols:
        db.execute(
            "ALTER TABLE ingest_files ADD COLUMN last_failed_at TEXT"
        )
    if "raw_root" not in ingest_cols:
        db.execute("ALTER TABLE ingest_files ADD COLUMN raw_root TEXT")
    if "raw_relpath" not in ingest_cols:
        db.execute("ALTER TABLE ingest_files ADD COLUMN raw_relpath TEXT")

    # Canonical tweet identity terminology. Keep legacy `handle` columns as a
    # compatibility mirror, but all current indexing/query logic uses
    # `author_key` (normalized handle without "@").
    for table in ("tweets", "tweet_catalog", "tweet_note_index"):
        table_cols = {
            r["name"]
            for r in db.execute(f"PRAGMA table_info({table})")
        }
        if "author_key" not in table_cols:
            db.execute(
                f"ALTER TABLE {table} ADD COLUMN author_key TEXT"
            )

        if "handle" in table_cols:
            db.execute(
                f"""UPDATE {table}
                       SET author_key=lower(ltrim(handle,'@'))
                     WHERE (author_key IS NULL OR author_key='')
                       AND handle IS NOT NULL
                       AND handle<>''"""
            )

    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_tweet_note_plugin_author_key_minute
             ON tweet_note_index(source_kind,author_key,timestamp_minute)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_tweet_note_plugin_author_key_date
             ON tweet_note_index(source_kind,author_key,timestamp_date)"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_tweet_note_match_date ON tweet_note_index(author_key,timestamp_date)")
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_tweet_catalog_author_key
             ON tweet_catalog(author_key)"""
    )

    cols = {r["name"] for r in db.execute("PRAGMA table_info(tweets)")}
    if "quoted_tweet_json" not in cols:
        db.execute("ALTER TABLE tweets ADD COLUMN quoted_tweet_json TEXT")
    if "conversation_json" not in cols:
        db.execute("ALTER TABLE tweets ADD COLUMN conversation_json TEXT")
    db.commit()
    return db


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmpname = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, text=True
    )
    tmp = Path(tmpname)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ledger_get(db: sqlite3.Connection, kind: str, digest: str):
    return db.execute(
        "SELECT * FROM ingest_files WHERE kind=? AND sha256=?",
        (kind, digest),
    ).fetchone()


def ledger_done(
    db: sqlite3.Connection,
    kind: str,
    digest: str,
    root: Path | None = None,
) -> bool:
    """
    Exact content identity is the default idempotency boundary.

    If an output_path is known, a missing generated output causes reprocessing;
    otherwise a successfully processed ledger row is sufficient.
    """
    row = ledger_get(db, kind, digest)
    if not row or not row["processed_at"] or row["error"]:
        return False
    if root is not None and row["output_path"]:
        return (root / row["output_path"]).exists()
    return True


def ledger_any_done(
    db: sqlite3.Connection,
    kinds: tuple[str, ...],
    digest: str,
) -> bool:
    placeholders = ",".join("?" for _ in kinds)
    row = db.execute(
        f"""SELECT 1 FROM ingest_files
            WHERE sha256=? AND processed_at IS NOT NULL AND error IS NULL
            AND kind IN ({placeholders})
            LIMIT 1""",
        (digest, *kinds),
    ).fetchone()
    return row is not None


def ledger_output(
    db: sqlite3.Connection,
    kind: str,
    digest: str,
    root: Path,
    default: Path,
) -> Path:
    row = ledger_get(db, kind, digest)
    if row and row["output_path"]:
        return root / row["output_path"]
    return default


def ledger_success(
    db: sqlite3.Connection,
    *,
    kind: str,
    digest: str,
    raw_path: str,
    original_path: str | None,
    processor: str,
    output_path: str | None = None,
    source_id: str | None = None,
) -> None:
    with db:
        db.execute(
            """INSERT INTO ingest_files
               (kind,sha256,raw_path,original_path,processed_at,processor,
                output_path,source_id,error,failure_count,failure_class,
                last_failed_at)
               VALUES(?,?,?,?,?,?,?,?,NULL,0,NULL,NULL)
               ON CONFLICT(kind,sha256) DO UPDATE SET
                 raw_path=excluded.raw_path,
                 original_path=excluded.original_path,
                 processed_at=excluded.processed_at,
                 processor=excluded.processor,
                 output_path=excluded.output_path,
                 source_id=excluded.source_id,
                 error=NULL,
                 failure_count=0,
                 failure_class=NULL,
                 last_failed_at=NULL""",
            (
                kind, digest, raw_path, original_path, now_iso(), processor,
                output_path, source_id,
            ),
        )


def ledger_failure(
    db: sqlite3.Connection,
    *,
    kind: str,
    digest: str,
    raw_path: str,
    original_path: str | None,
    processor: str,
    error: str,
    source_id: str | None = None,
    failure_class: str = "other",
    count_toward_limit: bool = False,
) -> int:
    """
    Record a failed ingestion attempt.

    `failure_count` is deliberately a content/extraction strike counter rather
    than a generic error counter. Network/provider failures do not increment it.

    If the parser/model processor identity changes, the content-failure budget
    starts fresh because the source has not yet failed under that processor.
    """
    existing = ledger_get(db, kind, digest)

    if existing and existing["processor"] == processor:
        old_count = int(existing["failure_count"] or 0)
    else:
        old_count = 0

    failure_count = old_count + (1 if count_toward_limit else 0)

    with db:
        db.execute(
            """INSERT INTO ingest_files
               (kind,sha256,raw_path,original_path,processor,source_id,error,
                failure_count,failure_class,last_failed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(kind,sha256) DO UPDATE SET
                 raw_path=excluded.raw_path,
                 original_path=excluded.original_path,
                 processor=excluded.processor,
                 source_id=excluded.source_id,
                 error=excluded.error,
                 failure_count=excluded.failure_count,
                 failure_class=excluded.failure_class,
                 last_failed_at=excluded.last_failed_at""",
            (
                kind,
                digest,
                raw_path,
                original_path,
                processor,
                source_id,
                error,
                failure_count,
                failure_class,
                now_iso(),
            ),
        )

    return failure_count



def path_is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def ledger_rows_for_remove_target(
    db: sqlite3.Connection,
    *,
    kind: str,
    target: str,
    root: Path,
) -> list[sqlite3.Row]:
    """
    Resolve a removal target conservatively.

    Accepted forms:
    - canonical raw source path;
    - generated output Markdown path, even if already manually deleted;
    - original external source path stored in the ledger;
    - exact 64-character SHA-256 digest;
    - an existing source file whose bytes match the ledger row.
    """
    raw_target = target.strip()
    if not raw_target:
        return []

    rows = []
    seen = set()

    def add(query: str, params: tuple):
        for row in db.execute(query, params).fetchall():
            key = (row["kind"], row["sha256"])
            if key not in seen:
                seen.add(key)
                rows.append(row)

    # Exact digest.
    if re.fullmatch(r"[0-9a-fA-F]{64}", raw_target):
        add(
            "SELECT * FROM ingest_files WHERE kind=? AND sha256=?",
            (kind, raw_target.lower()),
        )

    p = Path(raw_target).expanduser()

    # Vault-relative forms are useful even when the generated note was already
    # manually deleted.
    if not p.is_absolute():
        rel = str(PurePosixPath(raw_target.replace("\\", "/")))
        rel = rel.lstrip("./")
        add(
            """SELECT * FROM ingest_files
               WHERE kind=? AND (raw_path=? OR output_path=?)""",
            (kind, rel, rel),
        )

        # Also compare the normalized path if the user supplied something like
        # `./reference/books/foo.md`.
        vault_candidate = (root / p).resolve(strict=False)
    else:
        vault_candidate = p.resolve(strict=False)

    # Absolute original_path match, including paths that no longer exist.
    absolute = str(vault_candidate)
    add(
        "SELECT * FROM ingest_files WHERE kind=? AND original_path=?",
        (kind, absolute),
    )

    # If the target falls inside the vault, compare its vault-relative form.
    if path_is_within(vault_candidate, root):
        rel = vault_rel(vault_candidate, root)
        add(
            """SELECT * FROM ingest_files
               WHERE kind=? AND (raw_path=? OR output_path=?)""",
            (kind, rel, rel),
        )

    # Existing source file: exact-byte identity is authoritative. Do this last
    # so a generated Markdown note cannot accidentally be interpreted as a
    # source merely because it exists.
    if not rows and vault_candidate.exists() and vault_candidate.is_file():
        try:
            digest = sha256_file(vault_candidate)
        except OSError:
            digest = None
        if digest:
            add(
                "SELECT * FROM ingest_files WHERE kind=? AND sha256=?",
                (kind, digest),
            )

    return rows


def remove_ingested_row(
    *,
    db: sqlite3.Connection,
    row: sqlite3.Row,
    kind: str,
    root: Path,
    generated_root: Path,
    sidecar_root: Path | None = None,
    legacy_sidecar_root: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """
    Remove generated artifacts and unregister one ledger row.

    Raw/source files are immutable by policy and are never removed here.
    """
    digest = row["sha256"]
    output_rel = row["output_path"]
    raw_rel = row["raw_path"]

    removed = []
    missing = []
    preserved = []

    output = None
    if output_rel:
        output = (root / output_rel).resolve(strict=False)

        # Only tracked Markdown outputs inside the generated semantic root are
        # eligible for deletion.
        if (
            output.suffix.lower() != ".md"
            or not path_is_within(output, generated_root)
        ):
            raise RuntimeError(
                f"refusing to remove suspicious output_path from ledger: "
                f"{output_rel}"
            )

        if output.exists():
            if dry_run:
                removed.append(f"would remove note: {vault_rel(output, root)}")
            else:
                output.unlink()
                removed.append(f"removed note: {vault_rel(output, root)}")
        else:
            missing.append(f"note already absent: {output_rel}")

        sidecar_candidates = []
        primary_sidecar = (
            (sidecar_root / output.stem).resolve(strict=False)
            if sidecar_root is not None
            else output.with_suffix("")
        )
        sidecar_candidates.append(primary_sidecar)

        if legacy_sidecar_root is not None:
            legacy = (
                legacy_sidecar_root / output.stem
            ).resolve(strict=False)
            if legacy not in sidecar_candidates:
                sidecar_candidates.append(legacy)

        for structure in sidecar_candidates:
            if not structure.exists():
                continue
            marker = structure / ".ingest-generated"
            if marker.exists() and marker.is_file():
                if dry_run:
                    removed.append(
                        f"would remove generated structure: "
                        f"{vault_rel(structure, root)}"
                    )
                else:
                    shutil.rmtree(structure)
                    removed.append(
                        f"removed generated structure: "
                        f"{vault_rel(structure, root)}"
                    )
            else:
                preserved.append(
                    f"left unmarked directory untouched: "
                    f"{vault_rel(structure, root)}"
                )

    if dry_run:
        removed.append(
            f"would unregister {kind} ledger row: {digest[:12]}…"
        )
    else:
        with db:
            db.execute(
                "DELETE FROM ingest_files WHERE kind=? AND sha256=?",
                (kind, digest),
            )
        removed.append(
            f"unregistered {kind} ledger row: {digest[:12]}…"
        )

    if raw_rel:
        preserved.append(f"raw source preserved: {raw_rel}")

    return {
        "removed": removed,
        "missing": missing,
        "preserved": preserved,
        "digest": digest,
        "output_path": output_rel,
        "raw_path": raw_rel,
    }


def remove_command(argv, root, d, db, *, refresh_views=True):
    if argv and argv[0] == "tweet":
        return remove_tweet_command(argv[1:],root,d,db)
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} remove")
    ap.add_argument(
        "kind",
        choices=("book", "document"),
        help="semantic ingestion kind to unregister",
    )
    ap.add_argument(
        "targets",
        nargs="+",
        help=(
            "raw source path, generated Markdown path, original source path, "
            "or exact SHA-256 digest"
        ),
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="show exactly what would be removed without changing anything",
    )
    args = ap.parse_args(argv)

    generated_root = (
        d["books"] if args.kind == "book" else d["documents"]
    )
    sidecar_root = (
        d["books"] if args.kind == "book" else d["document_assets"]
    )
    legacy_sidecar_root = (
        None if args.kind == "book" else d["documents"]
    )

    resolved = {}
    unresolved = []

    for target in args.targets:
        rows = ledger_rows_for_remove_target(
            db,
            kind=args.kind,
            target=target,
            root=root,
        )
        if not rows:
            unresolved.append(target)
            continue

        for row in rows:
            resolved[(row["kind"], row["sha256"])] = row

    if unresolved:
        for target in unresolved:
            print(f"NOT FOUND: {target}")
        if not resolved:
            raise SystemExit(1)

    for row in resolved.values():
        label = row["output_path"] or row["raw_path"] or row["sha256"]
        print(f"{'DRY RUN ' if args.dry_run else ''}REMOVE {args.kind}: {label}")

        result = remove_ingested_row(
            db=db,
            row=row,
            kind=args.kind,
            root=root,
            generated_root=generated_root,
            sidecar_root=sidecar_root,
            legacy_sidecar_root=legacy_sidecar_root,
            dry_run=args.dry_run,
        )

        for line in result["removed"]:
            print(f"  {line}")
        for line in result["missing"]:
            print(f"  {line}")
        for line in result["preserved"]:
            print(f"  {line}")

    if args.kind == "document" and not args.dry_run and refresh_views and resolved:
        auto_refresh_author_views(db, root, d)


def tweet_failure_class(error: Exception) -> tuple[str, bool]:
    """
    Return (class, counts_toward_content_limit).

    VisionJSONError covers malformed output and semantic extraction failures
    after the internal retries have been exhausted. VisionRequestError covers
    network/provider/API failures and never consumes the source's failure
    budget.
    """
    if isinstance(error, VisionJSONError):
        counts = bool(
            getattr(error, "counts_toward_content_limit", True)
        )
        return ("content" if counts else "provider"), counts
    if isinstance(error, VisionRequestError):
        return "network", False
    return "other", False


def tweet_failure_blocked(
    row,
    *,
    processor: str,
    retry_failed: bool = False,
) -> bool:
    if retry_failed or not row:
        return False
    if row["processor"] != processor:
        return False
    return int(row["failure_count"] or 0) >= TWEET_CONTENT_FAILURE_LIMIT



def vault_rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def clean_filename(s: str, limit: int = 72) -> str:
    s = html.unescape(s or "").replace("\n", " ")
    s = re.sub(r'[\\/:*?"<>|#^\[\]]', "", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:limit].rstrip() or "untitled")


# ---------------------------------------------------------------------------
# Metadata / tag invariants
# ---------------------------------------------------------------------------
# These are architectural rules, not incidental implementation details:
#
# 1. Raw/source files are immutable. Ingestion may COPY external input into
#    canonical raw storage, but automatic maintenance/reindex/sync must never
#    delete or move raw sources.
# 2. SQLite is authoritative for ingestion/process state (hashes, processors,
#    source->output relationships, failures, generated indexes).
# 3. User-editable Markdown frontmatter is authoritative for user metadata such
#    as `tags`. SQLite `note_tags` is only a query/index mirror of Markdown.
# 4. Ingestion tag assignment is UNION/append-only. It may add requested tags
#    but must never remove tags already present in the canonical note.
# 5. `sync` is deliberately cheap and deterministic: it reads Markdown
#    metadata and refreshes generated indexes/views. It must never invoke an
#    LLM, OCR, vision, Whisper, source parsing, or semantic inference.
# 6. `--tags-from-path` is evaluated ONLY against the user-supplied import
#    directory at import time. Reindex/rebuild/sync must never infer tags from
#    the internal `reference/**/raw/**` hierarchy.
# 7. `--tags-from-path` is ADAPTIVE. Source-directory components are normalized
#    to lowercase facets. For sources already inside a canonical/configured raw
#    root, derivation is ALWAYS relative to that raw root even when the user
#    supplies one file rather than a directory. Example: raw/X/file.pdf -> x.
#    Explicit directory imports outside raw roots use that supplied directory as
#    their boundary. Consecutive components are grouped into an existing
#    nested Obsidian tag when that nested tag is already part of the active
#    user-established tag vocabulary. Example: with existing `history/ww1`,
#    History/Hungary/WW1/file.pdf -> [history, hungary, ww1] unless the matching
#    consecutive path segment is `History/WW1`, which becomes [history/ww1].
#    More generally Z/X/Y with active x/y -> [z, x/y].
# 8. Adaptive grouping uses longest-match, left-to-right segmentation and must
#    use an indexed/trie vocabulary rather than scanning every tag per source.
#    Lookup cost should depend on path depth / maximum nested-tag depth, not on
#    the total tag count.
# 9. Only user-established nested tags seed the adaptive vocabulary: tags with
#    origin `explicit` or `markdown`. A tag that exists solely because of prior
#    `--tags-from-path` inference must NOT bootstrap itself into taxonomy.
# 10. All canonical tags are lowercase. Explicit user tags MAY remain nested
#     (e.g. folklore/vampire); lowercasing does not flatten `/` hierarchy.
# 11. Reprocessing a canonical note must preserve existing user tags.
# 11a. Within one import, omit a path-derived ancestor when an explicit nested
#      tag already subsumes it (`x/file` + `--tags x/y` => `x/y`, not both).
#      This does not authorize removal of a tag already present in Markdown.
# 12. Semantic raw roots are flat with respect to file type: books/raw,
#    documents/raw, and transcripts/raw must NOT create pdf/epub/audio/etc.
#    subdirectories. File extensions already encode media type. Explicit
#    source-directory hierarchy may still be preserved beneath raw/.
# 13. Raw-layout migrations are copy+rewire operations. They must verify the
#     copied bytes and leave legacy raw originals in place as a rollback copy;
#     no automated migration/cleanup may delete or move raw source bytes.
# 14. Raw content identity is SHA-256 of FILE BYTES only. Filename, title, root,
#     and relative path are mutable locators and MUST NOT participate in source
#     identity. Renames/moves therefore do not create a new source.
# 15. `raw_root` + `raw_relpath` are best-effort CURRENT locators. They may go
#     stale because external raw libraries are user-managed. A missing locator
#     must never invalidate, delete, or rename an already-valid canonical note.
# 16. Locator reconciliation is hash-based. If the recorded locator is missing
#     (or now contains different bytes) and the same SHA-256 is found under a
#     configured root, update SQLite + Markdown locator metadata WITHOUT source
#     reparsing. If the recorded locator still has the correct bytes, keep it
#     even when duplicates exist elsewhere. Duplicate copies are ignored.
# 17. Canonical Markdown filenames are durable after creation. Moving/renaming
#     a raw source updates source metadata/links, never the canonical note path.
# 18. Configured external raw roots are user-managed. ingest-source may COPY a
#     new external import into the configured default root, but it must never
#     automatically move, rename, rewrite, or delete existing raw files there.
# 19. Book locator reconciliation is scope-aware. An explicit book FILE or
#     DIRECTORY import may hash/reconcile only the supplied file(s)/subtree.
#     A full configured-library scan is reserved for bare `ingest-source book`
#     / `ingest-source books`. Ordinary `sync` must NOT crawl/hash raw libraries.
# 20. Every Markdown file GENERATED by ingest-source must contain a `tags`
#     frontmatter field, even when empty (`tags: []`), so users can classify it
#     later without first creating the property.
# 21. Generated source-backed Markdown stores only portable locator metadata:
#     `raw_root` + `raw_relpath`. Do NOT persist machine-specific absolute paths
#     (`source_path`) or redundant locator aliases (`source_file`,
#     `source_relpath`) in Markdown. Vault-local raw sources may have ordinary
#     Obsidian wikilinks in note bodies. External configured roots should be
#     shown by logical locator rather than a machine-specific file:// URI.
#
# 22. Live tweet snapshots are immutable raw evidence; status ID identifies
#     the tweet, not the JSON hash. The CLI owns all SQLite state. Cross-source
#     matches require exact status ID or unique handle/date/text evidence.
#     Existing duplicate Markdown is retained as an alias; never silently
#     delete user content. A live capture may enrich a screenshot note in place.
# Future maintainers/AIs should treat violations of these rules as regressions.


def yaml_value(v) -> str:
    if isinstance(v, (list, tuple, dict, bool, int, float)):
        return json.dumps(v, ensure_ascii=False)
    return json.dumps(str(v), ensure_ascii=False)


def frontmatter(fields: list[tuple[str, object | None]]) -> str:
    # Strong invariant: every ingest-source-generated Markdown page has an
    # explicit tags property, even before the user has classified it.
    normalized = list(fields)
    tag_indexes = [i for i, (k, _v) in enumerate(normalized) if k == "tags"]
    if not tag_indexes:
        normalized.append(("tags", []))
    else:
        # An explicitly supplied empty/None tags value still serializes as [].
        i = tag_indexes[0]
        if normalized[i][1] is None or normalized[i][1] == "":
            normalized[i] = ("tags", [])

    lines = ["---"]
    for k, v in normalized:
        if v is not None and str(v) != "":
            lines.append(f"{k}: {yaml_value(v)}")
    lines += ["---", ""]
    return "\n".join(lines)



TWITTER_AUTHOR_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def normalize_twitter_author_key(value: str | None) -> str:
    value = (value or "").strip().lstrip("@")
    if TWITTER_AUTHOR_KEY_RE.fullmatch(value):
        return value.lower()
    return ""


def twitter_key_from_url(value: str | None) -> str:
    value = (value or "").strip()
    if re.match(r"^https?://(?:www\.)?(?:x|twitter)\.com/i/(?:web/)?status/",value,re.I):
        return ""
    m = re.search(
        r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})(?:/|$)",
        value,
        re.I,
    )
    return normalize_twitter_author_key(m.group(1)) if m else ""


def canonical_tweet_identity(
    author: str | None,
    handle_like: str | None,
    *,
    author_key: str | None = None,
    author_url: str | None = None,
    tweet_url: str | None = None,
    trust_bare_handle_like: bool = False,
) -> tuple[str | None, str | None]:
    """
    Return (display_author, author_key).

    `author` is the literal visible tweet display name; it is never fuzzy
    matched, corrected, canonicalized, translated, or expanded.

    `author_key` is the normalized X/Twitter handle without "@". Handles are
    identifiers, not names: spelling is never fuzzy-normalized or corrected.

    Trusted exact handle evidence, in order:
      1. canonical author_key
      2. X/Twitter tweet URL
      3. X/Twitter author URL
      4. explicit @handle in the handle field
      5. bare legacy handle only when the caller explicitly marks it trusted

    Model output is deliberately NOT allowed to turn an arbitrary bare ASCII
    string in the `handle` field into an identity key.
    """
    display = (author or "").strip()
    legacy = (handle_like or "").strip()

    explicit_key = normalize_twitter_author_key(author_key)
    url_key = (
        twitter_key_from_url(tweet_url)
        or twitter_key_from_url(author_url)
    )
    handle_at_key = (
        normalize_twitter_author_key(legacy)
        if legacy.startswith("@")
        else ""
    )
    trusted_bare_key = (
        normalize_twitter_author_key(legacy)
        if trust_bare_handle_like and not legacy.startswith("@")
        else ""
    )

    key = explicit_key or url_key or handle_at_key or trusted_bare_key

    author_at_key = (
        normalize_twitter_author_key(display)
        if display.startswith("@")
        else ""
    )

    # Strong reversed-field recovery: the `author` field contains a literal
    # @handle while `handle` contains something else. The literal @handle wins
    # exactly; the other field may be the display name.
    if author_at_key:
        if not explicit_key and not url_key:
            key = author_at_key
        if legacy and not legacy.startswith("@"):
            display = legacy
        elif normalize_twitter_author_key(display) == key:
            display = ""

    if not display and legacy and not legacy.startswith("@"):
        display = legacy

    if display.startswith("@") and normalize_twitter_author_key(display) == key:
        display = ""

    return display or None, key or None



def norm_handle(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip()
    if not s.startswith("@"):
        s = "@" + s
    return s.lower()


def handle_plain(s: str | None) -> str:
    return norm_handle(s).lstrip("@")


def norm_text(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip().lower()


def norm_ts(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", s):
        return s
    return None


def validated_screenshot_timestamp(
    timestamp: str | None,
    timestamp_raw: str | None,
) -> str | None:
    """
    Accept a model-derived absolute timestamp only when the visible/raw
    timestamp text itself contains the same four-digit year.

    This prevents a vision model from silently assigning an absolute year to
    timeline screenshots that only show relative dates/times.
    """
    ts = norm_ts(timestamp)
    if not ts:
        return None

    raw = (timestamp_raw or "").strip()
    year = ts[:4]

    if not raw or year not in raw:
        return None

    return ts


def user_config_path() -> Path:
    return Path.home() / ".config" / "ingest-source" / "config.json"


def load_user_config() -> dict:
    p = user_config_path()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_user_config(cfg: dict) -> None:
    p = user_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    atomic_write(p, json.dumps(cfg, indent=2) + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


RAW_ROOT_DEFAULTS = {
    "books": {
        "roots": [{"name": "vault", "path": "reference/books/raw"}],
        "default_root": "vault",
    },
}


def configured_raw_roots(
    root: Path,
    category: str,
) -> list[dict]:
    """Resolve ordered machine-local raw roots for a semantic source category."""
    cfg = load_user_config()
    section = (cfg.get("raw_roots") or {}).get(category)
    if not section:
        section = RAW_ROOT_DEFAULTS[category]

    result = []
    seen = set()
    for item in section.get("roots") or []:
        name = str(item.get("name") or "").strip()
        raw_path = str(item.get("path") or "").strip()
        if not name or not raw_path or name in seen:
            continue
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            p = root / p
        p = p.resolve(strict=False)
        result.append({
            "name": name,
            "path": p,
            "configured_path": raw_path,
            "default": name == section.get("default_root"),
            "vault_local": path_is_within(p, root),
        })
        seen.add(name)

    if not result:
        die(f"no configured raw roots for {category}")
    if not any(x["default"] for x in result):
        result[0]["default"] = True
    return result


def default_raw_root(roots: list[dict]) -> dict:
    return next((x for x in roots if x.get("default")), roots[0])


def raw_location_for_path(path: Path, roots: list[dict]) -> dict | None:
    resolved = path.expanduser().resolve(strict=False)
    for item in roots:
        try:
            rel = resolved.relative_to(item["path"])
        except ValueError:
            continue
        return {**item, "relpath": rel, "actual_path": resolved}
    return None


def raw_locator_value(location: dict, vault_root: Path) -> str:
    """Human/Markdown locator. Vault-local paths stay clickable; external are logical."""
    actual = location["actual_path"]
    if path_is_within(actual, vault_root):
        return vault_rel(actual, vault_root)
    return f"{location['name']}:{location['relpath'].as_posix()}"


def markdown_file_link(path: Path, label: str | None = None) -> str:
    """Clickable link to a machine-local file outside the Obsidian vault."""
    actual = path.expanduser().resolve(strict=False)
    alias = (label or actual.name or str(actual)).replace("]", "］")
    try:
        uri = actual.as_uri()
    except ValueError:
        return f"`{actual}`"
    return f"[{alias}]({uri})"


def raw_inline_reference(
    locator: str,
    label: str | None = None,
    *,
    actual_path: Path | None = None,
) -> str:
    alias = (label or Path(locator).name).replace("|", "¦")
    if locator.startswith("reference/"):
        return f"[[{locator}|{alias}]]"
    if actual_path is not None:
        return markdown_file_link(actual_path, alias)
    return f"`{locator}`"


def raw_source_line(
    locator: str,
    label: str | None = None,
    *,
    actual_path: Path | None = None,
) -> str:
    return (
        f"**Source:** "
        f"{raw_inline_reference(locator, label, actual_path=actual_path)}"
    )


def resolve_source_argument(spec: str, roots: list[dict]) -> Path:
    """
    Resolve a user source argument.

    Existing filesystem paths win. Otherwise a relative path is tried against
    configured roots in order. `rootname:relative/path` explicitly selects one
    root. Bare filenames are NOT recursively searched.
    """
    raw = spec.strip()
    if not raw:
        die("empty source path")

    # Explicit root-qualified logical path.
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        matched = next((x for x in roots if x["name"] == prefix), None)
        if matched is not None:
            candidate = matched["path"] / rest.lstrip("/\\")
            if candidate.exists():
                return candidate.resolve()
            die(f"not found: {raw}")

    p = Path(raw).expanduser()
    if p.exists():
        return p.resolve()
    if not p.is_absolute():
        for item in roots:
            candidate = item["path"] / p
            if candidate.exists():
                return candidate.resolve()
    die(f"not found: {raw}")


def resolved_source_inputs(sources: list[str], roots: list[dict]) -> list[Path]:
    if not sources:
        return [x["path"] for x in roots if x["path"].exists()]
    return [resolve_source_argument(x, roots) for x in sources]


def files_from_resolved_inputs(inputs: list[Path]) -> list[Path]:
    files = []
    for p in inputs:
        if p.is_dir():
            files.extend(x for x in p.rglob("*") if x.is_file() and x.name != ".DS_Store")
        elif p.is_file() and p.name != ".DS_Store":
            files.append(p)
    return sorted(set(x.resolve() for x in files), key=lambda p: str(p).lower())


def import_into_configured_root(
    src: Path,
    roots: list[dict],
    digest: str,
    *,
    source_relpath: Path | None = None,
) -> tuple[Path, dict]:
    """Use an existing configured-root file in place, else copy to default root."""
    src = src.expanduser().resolve()
    existing = raw_location_for_path(src, roots)
    if existing is not None:
        return src, existing

    target_root = default_raw_root(roots)
    dest_dir = target_root["path"]
    if source_relpath is not None:
        parent = Path(source_relpath).parent
        if str(parent) not in {"", "."} and ".." not in parent.parts:
            dest_dir = dest_dir.joinpath(*parent.parts)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{digest}{src.suffix.lower() or '.bin'}"
    if not dest.exists():
        shutil.copy2(src, dest)
    loc = raw_location_for_path(dest, roots)
    if loc is None:
        raise RuntimeError(f"copied raw source is outside configured root: {dest}")
    return dest, loc


def scan_configured_raw_roots(
    db: sqlite3.Connection,
    root: Path,
    *,
    category: str,
    roots: list[dict],
    extensions: set[str],
) -> dict:
    """
    Stat-cached content scan. New/changed files are SHA-256 hashed; unchanged
    paths reuse raw_source_index so normal reconciliation is cheap.
    """
    locations_by_hash: dict[str, list[dict]] = {}
    by_key: dict[tuple[str, str], dict] = {}
    digests_by_path: dict[str, str] = {}
    missing_roots = []
    hashed = reused = files = 0

    for order, item in enumerate(roots):
        base = item["path"]
        if not base.exists():
            missing_roots.append(item["name"])
            continue
        seen_relpaths = set()
        candidates = (
            [base]
            if base.is_file()
            else [x for x in base.rglob("*") if x.is_file()]
        )
        for path in candidates:
            if path.name == ".DS_Store" or path.suffix.lower() not in extensions:
                continue
            try:
                rel = path.resolve().relative_to(base.resolve())
            except ValueError:
                continue
            rels = rel.as_posix()
            seen_relpaths.add(rels)
            st = path.stat()
            cached = db.execute(
                """SELECT size_bytes,mtime_ns,sha256 FROM raw_source_index
                   WHERE category=? AND root_name=? AND relpath=?""",
                (category, item["name"], rels),
            ).fetchone()
            if (
                cached
                and int(cached["size_bytes"]) == int(st.st_size)
                and int(cached["mtime_ns"]) == int(st.st_mtime_ns)
            ):
                digest = cached["sha256"]
                reused += 1
            else:
                digest = sha256_file(path)
                hashed += 1
            files += 1
            with db:
                db.execute(
                    """INSERT INTO raw_source_index
                       (category,root_name,relpath,size_bytes,mtime_ns,sha256,indexed_at)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(category,root_name,relpath) DO UPDATE SET
                         size_bytes=excluded.size_bytes,
                         mtime_ns=excluded.mtime_ns,
                         sha256=excluded.sha256,
                         indexed_at=excluded.indexed_at""",
                    (
                        category, item["name"], rels, int(st.st_size),
                        int(st.st_mtime_ns), digest, now_iso(),
                    ),
                )
            loc = {
                **item,
                "order": order,
                "relpath": rel,
                "actual_path": path.resolve(),
                "sha256": digest,
            }
            locations_by_hash.setdefault(digest, []).append(loc)
            by_key[(item["name"], rels)] = loc
            digests_by_path[str(path.resolve())] = digest

        # Root is available, so stale cached paths in this root can be removed.
        rows = db.execute(
            "SELECT relpath FROM raw_source_index WHERE category=? AND root_name=?",
            (category, item["name"]),
        ).fetchall()
        stale = [r["relpath"] for r in rows if r["relpath"] not in seen_relpaths]
        if stale:
            with db:
                db.executemany(
                    "DELETE FROM raw_source_index WHERE category=? AND root_name=? AND relpath=?",
                    [(category, item["name"], rel) for rel in stale],
                )

    for digest, locs in locations_by_hash.items():
        locs.sort(key=lambda x: (x["order"], x["relpath"].as_posix().lower()))

    return {
        "locations_by_hash": locations_by_hash,
        "by_key": by_key,
        "digests_by_path": digests_by_path,
        "files": files,
        "hashed": hashed,
        "reused": reused,
        "missing_roots": missing_roots,
    }


def infer_legacy_book_location(row, root: Path, roots: list[dict]) -> dict | None:
    if row["raw_root"] and row["raw_relpath"]:
        item = next((x for x in roots if x["name"] == row["raw_root"]), None)
        if item:
            path = item["path"] / row["raw_relpath"]
            return {**item, "relpath": Path(row["raw_relpath"]), "actual_path": path}

    raw_path = str(row["raw_path"] or "").strip()
    candidates = []
    if raw_path and not re.match(r"^[A-Za-z0-9_-]+:", raw_path):
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            p = root / p
        candidates.append(p)
    if row["original_path"]:
        candidates.append(Path(row["original_path"]).expanduser())
    for p in candidates:
        loc = raw_location_for_path(p, roots)
        if loc:
            return loc
    return None


def rewrite_book_locator_metadata(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    row,
    location: dict,
) -> None:
    """Rewire DB + canonical/generated Markdown only; never reparse or rename note."""
    locator = raw_locator_value(location, root)
    relpath = location["relpath"].as_posix()
    root_name = location["name"]
    source_name = location["actual_path"].name

    with db:
        db.execute(
            """UPDATE ingest_files
               SET raw_path=?, raw_root=?, raw_relpath=?
               WHERE kind='book' AND sha256=?""",
            (locator, root_name, relpath, row["sha256"]),
        )

    if not row["output_path"]:
        return
    out = root / row["output_path"]
    paths = []
    if out.exists():
        paths.append(out)
    generated = generated_source_dir(d["books"], out)
    if generated.exists() and (generated / ".ingest-generated").exists():
        paths.extend(sorted(generated.rglob("*.md")))

    source_line = raw_source_line(locator, source_name)
    for path in paths:
        update_frontmatter_values(
            path,
            {
                "raw_root": root_name,
                "raw_relpath": relpath,
            },
        )
        text = path.read_text(encoding="utf-8", errors="replace")
        updated = re.sub(r"(?m)^\*\*Source:\*\* .*?$", source_line, text)
        if updated != text:
            atomic_write(path, updated)


def reconcile_book_raw_locators(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    *,
    roots: list[dict] | None = None,
) -> dict:
    """Repair mutable book raw locators from byte hashes without reparsing."""
    roots = roots or configured_raw_roots(root, "books")
    scan = scan_configured_raw_roots(
        db, root, category="books", roots=roots, extensions=BOOK_EXTS
    )
    changed = kept = missing = duplicates = 0

    rows = db.execute("SELECT * FROM ingest_files WHERE kind='book'").fetchall()
    for row in rows:
        current = infer_legacy_book_location(row, root, roots)
        current_valid = False
        if current is not None:
            key = (current["name"], current["relpath"].as_posix())
            indexed = scan["by_key"].get(key)
            current_valid = bool(indexed and indexed["sha256"] == row["sha256"])

        candidates = scan["locations_by_hash"].get(row["sha256"], [])
        if current_valid:
            chosen = scan["by_key"][(current["name"], current["relpath"].as_posix())]
            kept += 1
            if len(candidates) > 1:
                duplicates += len(candidates) - 1
        elif candidates:
            chosen = candidates[0]
            if len(candidates) > 1:
                duplicates += len(candidates) - 1
        else:
            missing += 1
            continue

        locator = raw_locator_value(chosen, root)
        needs_update = (
            row["raw_root"] != chosen["name"]
            or row["raw_relpath"] != chosen["relpath"].as_posix()
            or row["raw_path"] != locator
        )
        if needs_update:
            rewrite_book_locator_metadata(db, root, d, row, chosen)
            changed += 1

    return {
        "changed": changed,
        "kept": kept,
        "missing": missing,
        "duplicates": duplicates,
        "scanned": scan["files"],
        "hashed": scan["hashed"],
        "cache_hits": scan["reused"],
        "missing_roots": scan["missing_roots"],
        "digests_by_path": scan["digests_by_path"],
    }


def cached_raw_location_hash(
    db: sqlite3.Connection,
    *,
    category: str,
    location: dict,
) -> tuple[str | None, bool]:
    """
    Hash one configured-root file with the same stat cache used by full scans.

    Returns (sha256, cache_hit). Missing/non-file paths return (None, False).
    """
    path = Path(location["actual_path"])
    if not path.exists() or not path.is_file():
        return None, False

    rels = Path(location["relpath"]).as_posix()
    st = path.stat()
    cached = db.execute(
        """SELECT size_bytes,mtime_ns,sha256 FROM raw_source_index
           WHERE category=? AND root_name=? AND relpath=?""",
        (category, location["name"], rels),
    ).fetchone()
    if (
        cached
        and int(cached["size_bytes"]) == int(st.st_size)
        and int(cached["mtime_ns"]) == int(st.st_mtime_ns)
    ):
        return cached["sha256"], True

    digest = sha256_file(path)
    with db:
        db.execute(
            """INSERT INTO raw_source_index
               (category,root_name,relpath,size_bytes,mtime_ns,sha256,indexed_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(category,root_name,relpath) DO UPDATE SET
                 size_bytes=excluded.size_bytes,
                 mtime_ns=excluded.mtime_ns,
                 sha256=excluded.sha256,
                 indexed_at=excluded.indexed_at""",
            (
                category,
                location["name"],
                rels,
                int(st.st_size),
                int(st.st_mtime_ns),
                digest,
                now_iso(),
            ),
        )
    return digest, False


def reconcile_explicit_book_files(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    *,
    roots: list[dict],
    files: list[Path],
) -> dict:
    """
    Reconcile only explicitly supplied book files/subtrees.

    This is deliberately NOT a configured-library scan. It lets ordinary
    `ingest-source book path/to/one.epub` stay proportional to the requested
    input while still detecting rename/move events by byte hash.
    """
    changed = kept = missing = duplicates = hashed = reused = 0
    digests_by_path: dict[str, str] = {}

    for path in files:
        actual = path.resolve()
        candidate_loc = raw_location_for_path(actual, roots)

        if candidate_loc is not None:
            digest, cache_hit = cached_raw_location_hash(
                db,
                category="books",
                location=candidate_loc,
            )
            if digest is None:
                continue
            if cache_hit:
                reused += 1
            else:
                hashed += 1
        else:
            digest = sha256_file(actual)
            hashed += 1

        digests_by_path[str(actual)] = digest
        row = ledger_get(db, "book", digest)
        if row is None:
            continue

        current = infer_legacy_book_location(row, root, roots)
        current_valid = False
        if current is not None:
            current_digest, cache_hit = cached_raw_location_hash(
                db,
                category="books",
                location=current,
            )
            if cache_hit:
                reused += 1
            elif current_digest is not None:
                hashed += 1
            current_valid = current_digest == digest

        if current_valid:
            kept += 1
            if candidate_loc is not None:
                same_locator = (
                    current["name"] == candidate_loc["name"]
                    and Path(current["relpath"]) == Path(candidate_loc["relpath"])
                )
                if not same_locator:
                    duplicates += 1
            continue

        if candidate_loc is None:
            # The supplied file is not yet part of a configured raw root.
            # New ingestion will archive it to the default root. For an already
            # ingested source we do not silently mutate external storage merely
            # to repair a locator.
            missing += 1
            continue

        rewrite_book_locator_metadata(db, root, d, row, candidate_loc)
        changed += 1

    return {
        "changed": changed,
        "kept": kept,
        "missing": missing,
        "duplicates": duplicates,
        "scanned": len(files),
        "hashed": hashed,
        "cache_hits": reused,
        "missing_roots": [],
        "digests_by_path": digests_by_path,
    }


def get_api_key() -> str | None:
    # Environment always wins for temporary/session-specific overrides.
    env = os.environ.get("INGEST_VISION_API_KEY") or os.environ.get(
        "OPENROUTER_API_KEY"
    )
    if env:
        return env
    return load_user_config().get("openrouter_api_key")


def get_vision_base_url() -> str:
    env = os.environ.get("INGEST_VISION_BASE_URL")
    if env:
        return env.rstrip("/")
    configured = load_user_config().get("vision_base_url")
    return (configured or DEFAULT_VISION_BASE_URL).rstrip("/")



def current_vault_config_path() -> Path:
    root = Path.cwd().resolve()
    if not library_root_valid(root):
        die("vision provider chain is library-local; run from the configured library root")
    state = root / "reference" / ".ingest"
    state.mkdir(parents=True, exist_ok=True)
    return state / "config.json"


def load_vault_config_current() -> dict:
    path = current_vault_config_path()
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def save_vault_config_current(cfg: dict) -> None:
    atomic_write(
        current_vault_config_path(),
        json.dumps(cfg, indent=2) + "\n",
    )


def parse_vision_provider_spec(spec: str) -> dict:
    spec = spec.strip()
    if not spec:
        raise ValueError("empty provider specification")

    if spec == "codex":
        return {"provider": "codex", "model": None}

    if spec.startswith("codex:"):
        model = spec.split(":", 1)[1].strip()
        if not model:
            raise ValueError("codex model cannot be empty")
        return {"provider": "codex", "model": model}

    if spec.startswith("openrouter:"):
        model = spec.split(":", 1)[1].strip()
        if not model:
            raise ValueError("OpenRouter model cannot be empty")
        return {"provider": "openrouter", "model": model}

    raise ValueError(
        "provider must be `codex`, `codex:MODEL`, or `openrouter:MODEL`"
    )


def normalize_vision_chain(value) -> list[dict]:
    if not isinstance(value, list):
        return []

    result = []
    for item in value:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        model = item.get("model")
        if model is not None:
            model = str(model).strip() or None
        if provider == "codex":
            result.append({"provider": "codex", "model": model})
        elif provider == "openrouter" and model:
            result.append({"provider": "openrouter", "model": model})
    return result


def vision_provider_label(item: dict) -> str:
    provider = item["provider"]
    model = item.get("model")
    if provider == "codex":
        return f"codex:{model}" if model else "codex:default"
    return f"{provider}:{model}"


def vision_chain_label(chain: list[dict]) -> str:
    return " -> ".join(vision_provider_label(x) for x in chain)



def rotate_vision_chain(chain: list[dict], start_index: int) -> list[dict]:
    if not chain:
        return []
    start_index %= len(chain)
    return chain[start_index:] + chain[:start_index]


def vision_chain_item_matches(
    item: dict,
    provider: str | None,
    model: str | None,
) -> bool:
    if not provider or item.get("provider") != provider:
        return False
    return (item.get("model") or None) == (model or None)


def vision_chain_find_index(
    chain: list[dict],
    provider: str | None,
    model: str | None,
) -> int | None:
    for i, item in enumerate(chain):
        if vision_chain_item_matches(item, provider, model):
            return i
    return None


class VisionChainRuntime:
    """
    Sticky in-run provider ordering with provider quarantine.

    - After provider N succeeds, the next file starts at provider N.
    - If a provider/model fails for quota/rate-limit/provider availability,
      that exact entry is skipped for the remainder of the current run.
    """

    def __init__(self, chain: list[dict]):
        self.base_chain = list(chain)
        self.start_index = 0
        self.unavailable = set()

    def entry_key(self, item: dict) -> tuple[str, str | None]:
        return (item.get("provider"), item.get("model") or None)

    def ordered_chain(self) -> list[dict]:
        rotated = rotate_vision_chain(self.base_chain, self.start_index)
        return [
            item for item in rotated
            if self.entry_key(item) not in self.unavailable
        ]

    def mark_unavailable(self, item: dict, error: Exception | None = None) -> bool:
        key = self.entry_key(item)
        if key in self.unavailable:
            return False
        self.unavailable.add(key)
        return True

    def remember_success(self, provider: str | None, model: str | None) -> bool:
        idx = vision_chain_find_index(self.base_chain, provider, model)
        if idx is None:
            return False
        changed = idx != self.start_index
        self.start_index = idx
        return changed

    def full_chain_available(self) -> bool:
        return not self.unavailable

    def chain_label(self) -> str:
        return vision_chain_label(self.base_chain)




def get_optional_vision_chain(d: dict[str, Path]) -> list[dict]:
    env_model = os.environ.get("INGEST_VISION_MODEL")
    if env_model:
        return [{"provider": "openrouter", "model": env_model}]

    cfg = load_config(d)
    chain = normalize_vision_chain(cfg.get("vision_providers"))
    if chain:
        return chain

    legacy = cfg.get("vision_model")
    if legacy:
        return [{"provider": "openrouter", "model": legacy}]

    return []



def get_vision_chain(
    d: dict[str, Path],
    cli_model: str | None,
) -> list[dict]:
    # Backward-compatible --model remains an explicit one-provider
    # OpenRouter override and continues saving the legacy model preference.
    if cli_model:
        save_model(d, cli_model)
        return [{"provider": "openrouter", "model": cli_model}]

    env_model = os.environ.get("INGEST_VISION_MODEL")
    if env_model:
        return [{"provider": "openrouter", "model": env_model}]

    cfg = load_config(d)
    chain = normalize_vision_chain(cfg.get("vision_providers"))
    if chain:
        return chain

    legacy = cfg.get("vision_model")
    if legacy:
        return [{"provider": "openrouter", "model": legacy}]

    die(
        "no vision provider configured; run "
        "`docget config set-vision-chain codex "
        "openrouter:PROVIDER/MODEL` from the vault root"
    )



# ---------------------------------------------------------------------------
# Zsh completion
# ---------------------------------------------------------------------------
# Completion is deliberately read-only and cheap. It must not initialize the
# vault layout/SQLite, hash source bytes, recurse through whole raw libraries,
# parse content, or invoke model/Whisper/network providers. Dynamic book path
# completion enumerates only the single directory level currently requested.

ZSH_COMPLETION_SCRIPT = r'''#compdef docget src ingest-source sources

_ingest_source_describe() {
  local label="$1"
  shift
  local -a items
  items=("$@")
  _describe "$label" items
}

_ingest_source_book_paths() {
  local -a candidates
  local candidate
  candidates=()
  while IFS= read -r candidate; do
    [[ -n "$candidate" ]] && candidates+=("$candidate")
  done < <(command "${words[1]}" __complete book-path "$PREFIX" 2>/dev/null)

  if (( ${#candidates} )); then
    # With multiple roots/matches, enter menu completion so repeated Tab can
    # cycle the distinct root-qualified candidates directly.
    (( ${#candidates} > 1 )) && compstate[insert]=menu
    # -U is intentional: an unqualified prefix such as `His` may expand to a
    # fully qualified candidate such as `library:History/`. Normal compadd
    # prefix matching would otherwise reject the replacement candidate.
    compadd -U -- "${candidates[@]}"
  else
    _files
  fi
}

_ingest_source_configured_root_names() {
  local -a candidates
  local candidate
  candidates=()
  while IFS= read -r candidate; do
    [[ -n "$candidate" ]] && candidates+=("$candidate")
  done < <(command "${words[1]}" __complete root-name books "$PREFIX" 2>/dev/null)
  (( ${#candidates} )) && compadd -- "${candidates[@]}"
}

# Main completion body. Install this output as `_ingest-source` in a
# directory already present in zsh's $fpath. compinit autoloads this file as
# the completion function, so the body intentionally executes at top level.
local command subcommand prev
command=${words[2]}
prev=${words[CURRENT-1]}

  if (( CURRENT == 2 )); then
    _ingest_source_describe 'command' \
      'config:manage machine-local ingestion configuration' \
      'init:initialize/check the reference tree' \
      'tweet:fetch and archive a live X/Twitter status' \
      'tweets:ingest and maintain tweet screenshots/notes' \
      'clippings:ingest text-centric screenshots and images' \
      'book:ingest books from configured roots or filesystem paths' \
      'books:full configured book-library reconciliation' \
      'document:ingest documents' \
      'views:rebuild generated author/tweet views' \
      'sync:cheap deterministic metadata/index reconciliation' \
      'export:export canonical Markdown context' \
      'timeline:chronological cross-source export' \
      'doctor:read-only source library diagnostics' \
      'remove:unregister book/document/tweet state' \
      'delete:alias for remove' \
      'audio:transcribe audio/media files' \
      'video:transcribe video files' \
      'subtitles:ingest VTT subtitles' \
      'vtt:alias for subtitles' \
      'images:OCR generic images' \
      'all:process all canonical raw inboxes' \
      'completion:emit shell completion definitions'
    return
  fi

  if [[ "$command" == export || "$command" == timeline || "$command" == doctor ]]; then
    case "$prev" in
      --vault) _files -/; return ;;
      --kind) compadd -- tweet website document book clipping image transcript; return ;;
      --author|--tags|--tag|--query|--tokens|--since|--until|--new-since|--checkpoint)
        _message 'value'; return ;;
    esac
    if [[ "$command" == doctor ]]; then
      _ingest_source_describe 'option' '--deep:hash registered raw sources' '--all:show all findings' '--json:machine-readable report' '--vault:vault path' '--help:show help'
    else
      _ingest_source_describe 'option' '--author:exact author key' '--tags:filter by tags' '--kind:filter source type' '--since:inclusive date' '--until:inclusive date' '--timeline:chronological order' '--query:rank lexical passages' '--tokens:estimated token budget' '--new-since:incremental export checkpoint' '--checkpoint:save delivered note hashes' '--raw:retain tweet scaffolding' '--no-citations:omit added source references' '--vault:vault path' '--help:show help'
    fi
    return
  fi

  if [[ "$command" == tweet ]]; then
    case "$prev" in
      --from-file) _files; return ;;
      --tags) _message 'tag or comma-separated tags'; return ;;
    esac
    if [[ "$PREFIX" == -* ]]; then
      _ingest_source_describe 'option' '--from-file:read status URLs from a file or stdin' '--tags:add tags; repeatable/comma-separated' '--help:show help'
    else
      _message 'X/Twitter status URL'
    fi
    return
  fi

  if [[ "$command" == completion ]]; then
    if (( CURRENT == 3 )); then
      _ingest_source_describe 'shell' 'zsh:emit zsh completion definition'
    fi
    return
  fi

  if [[ "$command" == config ]]; then
    subcommand=${words[3]}
    if (( CURRENT == 3 )); then
      _ingest_source_describe 'config command' \
        'set-key:save OpenRouter API key' \
        'clear-key:remove saved OpenRouter API key' \
        'show:show effective ingestion settings' \
        'set-vision-chain:set ordered vision providers' \
        'clear-vision-chain:remove ordered vision providers' \
        'raw-root:add or update a configured raw root' \
        'remove-raw-root:remove a configured raw root' \
        'raw-roots:list configured raw roots'
      return
    fi
    case "$subcommand" in
      raw-root)
        if (( CURRENT == 4 )); then
          compadd -- books
        elif (( CURRENT == 6 )); then
          _files -/
        elif [[ "$PREFIX" == -* ]]; then
          compadd -- --default
        fi
        ;;
      remove-raw-root)
        if (( CURRENT == 4 )); then
          compadd -- books
        elif (( CURRENT == 5 )); then
          _ingest_source_configured_root_names
        fi
        ;;
      set-vision-chain)
        _message 'provider: codex[:MODEL] or openrouter:MODEL'
        ;;
    esac
    return
  fi

  # Options that consume the next word should not fall through to filesystem
  # completion for that value.
  case "$prev" in
    --tags)
      _message 'tag or comma-separated tags'
      return
      ;;
    --model)
      _message 'model name'
      return
      ;;
    --author)
      _message '@handle or display-name text'
      return
      ;;
    --language)
      _ingest_source_describe 'language' \
        'auto:automatic language detection' \
        'en:English' 'hu:Hungarian' 'de:German' 'fr:French' 'it:Italian' 'es:Spanish'
      return
      ;;
  esac

  if [[ "$PREFIX" == -* ]]; then
    case "$command" in
      tweets)
        _ingest_source_describe 'option' \
          '--model:vision model override' \
          '--tags:add tags; repeatable/comma-separated' \
          '--tags-from-path:derive tags from source path' \
          '--count:count canonical tweet notes' \
          '--author:filter --count by author' \
          '--audit-dates:audit screenshot date evidence' \
          '--audit-splits:audit screenshots mapping to multiple tweets' \
          '--status:show tweet ingestion status' \
          '--reindex:reparse supplied or canonical tweet screenshots' \
          '--force:force current successful screenshots with --reindex' \
          '--retry-failed:retry blocked failed screenshots' \
          '--rebuild:regenerate screenshot notes and indexes' \
          '--index:refresh unified author/year pages'
        ;;
      clippings)
        _ingest_source_describe 'option' \
          '--model:vision model override' \
          '--tags:add tags; repeatable/comma-separated' \
          '--tags-from-path:derive tags from source path'
        ;;
      book|books)
        _ingest_source_describe 'option' \
          '--tags:add tags; repeatable/comma-separated' \
          '--tags-from-path:derive tags from source path' \
          '--preserve-layout:preserve PDF physical layout' \
          '--page-markers:use Markdown headings for PDF page markers' \
          '--no-chapters:skip extracted book structure/contents' \
          '--inspect-structure:inspect source structure without writes' \
          '--reindex:reprocess supplied or configured book sources' \
          '--force:alias for --reindex'
        ;;
      document)
        _ingest_source_describe 'option' \
          '--tags:add tags; repeatable/comma-separated' \
          '--tags-from-path:derive tags from source path' \
          '--preserve-layout:preserve PDF physical layout' \
          '--page-markers:retain PDF page headings' \
          '--no-sections:disable generated section structure' \
          '--inspect-structure:inspect PDF structure without writes' \
          '--reindex:reprocess supplied document sources' \
          '--force:alias for --reindex'
        ;;
      views)
        _ingest_source_describe 'option' \
          '--reindex-authors:re-resolve author metadata' \
          '--no-llm:disable LLM author resolution'
        ;;
      remove|delete)
        _ingest_source_describe 'option' '--dry-run:show removals without changing state'
        ;;
      audio|video)
        _ingest_source_describe 'option' \
          '--tags:add tags; repeatable/comma-separated' \
          '--tags-from-path:derive tags from source path' \
          '--language:force Whisper language' \
          '--force:retranscribe successful sources' \
          '--continuous-context:carry decoded text between Whisper windows'
        ;;
      subtitles|vtt|images)
        _ingest_source_describe 'option' \
          '--tags:add tags; repeatable/comma-separated' \
          '--tags-from-path:derive tags from source path'
        ;;
    esac
    return
  fi

  case "$command" in
    book|books)
      _ingest_source_book_paths
      ;;
    remove|delete)
      if (( CURRENT == 3 )); then
        _ingest_source_describe 'kind' \
          'book:unregister a book' \
          'document:unregister a document' \
          'tweet:quarantine a tweet and retain raw evidence'
      else
        _files
      fi
      ;;
    tweets|clippings|document|audio|video|subtitles|vtt|images)
      _files
      ;;
    *)
      # The generic dispatcher accepts URLs and filesystem paths.
      _files
      ;;
esac
'''


def completion_vault_root() -> Path | None:
    """Return cwd only when it is a valid vault root; never emit errors."""
    root = Path.cwd().resolve()
    return root if library_root_valid(root) else None


def completion_book_roots() -> list[dict]:
    """
    Resolve book roots for completion without normal vault/DB initialization.

    Absolute configured roots can still be completed outside a vault. Relative
    configured roots are only meaningful when cwd is the vault root, matching
    normal ingest-source invocation semantics.
    """
    cfg = load_user_config()
    section = (cfg.get("raw_roots") or {}).get("books")
    if not section:
        section = RAW_ROOT_DEFAULTS["books"]

    vault = completion_vault_root()
    result = []
    seen = set()
    for item in section.get("roots") or []:
        name = str(item.get("name") or "").strip()
        raw_path = str(item.get("path") or "").strip()
        if not name or not raw_path or name in seen:
            continue
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            if vault is None:
                continue
            path = vault / path
        result.append({"name": name, "path": path.resolve(strict=False)})
        seen.add(name)
    return result


def completion_book_path_candidates(fragment: str) -> list[str]:
    """
    Complete one directory level across every configured book root.

    Unqualified fragments intentionally return root-qualified candidates. This
    differs from normal first-match-wins resolution because completion is a
    discovery UI: same relative paths in different roots must remain visible.
    """
    raw = fragment or ""
    roots = completion_book_roots()
    if not roots:
        return []

    selected = roots
    relative = raw
    explicit_root = None
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        match = next(
            (item for item in roots if item["name"].casefold() == prefix.casefold()),
            None,
        )
        if match is None:
            return []
        explicit_root = match["name"]
        selected = [match]
        relative = rest.lstrip("/\\")
    else:
        # Absolute, home-relative and explicit local filesystem paths are left
        # to zsh's native _files completer rather than reinterpreted as logical
        # configured-root paths.
        if raw.startswith(("/", "~/", "./", "../")):
            return []

    # Pathlib would normalize away a trailing slash, so split textually.
    if "/" in relative:
        parent_text, leaf = relative.rsplit("/", 1)
        parent_parts = [part for part in parent_text.split("/") if part]
        display_parent = parent_text + "/"
    else:
        parent_parts = []
        leaf = relative
        display_parent = ""

    candidates: list[str] = []
    seen_candidates = set()

    # Allow direct discovery/selection of configured root names as well.
    if explicit_root is None and "/" not in raw:
        for item in roots:
            root_candidate = f"{item['name']}:"
            if item["name"].casefold().startswith(raw.casefold()) and root_candidate not in seen_candidates:
                candidates.append(root_candidate)
                seen_candidates.add(root_candidate)

    for item in selected:
        # Resolve already-typed parent components case-insensitively for
        # completion convenience, while emitting the exact filesystem case.
        # This also makes tests deterministic on case-sensitive filesystems;
        # normal source resolution semantics themselves remain unchanged.
        directory = item["path"]
        resolved_parent_parts = []
        parent_ok = True
        for part in parent_parts:
            try:
                children = sorted(
                    (x for x in directory.iterdir() if x.is_dir()),
                    key=lambda p: p.name.casefold(),
                )
            except OSError:
                parent_ok = False
                break
            match_dir = next(
                (x for x in children if x.name.casefold() == part.casefold()),
                None,
            )
            if match_dir is None:
                parent_ok = False
                break
            directory = match_dir
            resolved_parent_parts.append(match_dir.name)
        if not parent_ok:
            continue
        canonical_parent = (
            "/".join(resolved_parent_parts) + "/"
            if resolved_parent_parts
            else ""
        )
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue

        for entry in entries:
            name = entry.name
            if name == ".DS_Store" or not name.casefold().startswith(leaf.casefold()):
                continue
            try:
                is_dir = entry.is_dir()
                is_file = entry.is_file()
            except OSError:
                continue
            if not is_dir and not (
                is_file and entry.suffix.lower() in BOOK_EXTS
            ):
                continue

            rel_candidate = canonical_parent + name + ("/" if is_dir else "")
            candidate = f"{item['name']}:{rel_candidate}"
            if candidate not in seen_candidates:
                candidates.append(candidate)
                seen_candidates.add(candidate)

    return candidates


def completion_backend_command(argv: list[str]) -> None:
    """Private, side-effect-free dynamic completion backend for zsh."""
    if not argv:
        return
    mode = argv[0]
    if mode == "book-path":
        fragment = argv[1] if len(argv) > 1 else ""
        for candidate in completion_book_path_candidates(fragment):
            print(candidate)
        return
    if mode == "root-name":
        category = argv[1] if len(argv) > 1 else ""
        fragment = argv[2] if len(argv) > 2 else ""
        if category == "books":
            for item in completion_book_roots():
                if item["name"].casefold().startswith(fragment.casefold()):
                    print(item["name"])
        return


def completion_command(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} completion")
    ap.add_argument("shell", choices=("zsh",))
    args = ap.parse_args(argv)
    if args.shell == "zsh":
        script = ZSH_COMPLETION_SCRIPT
        if CLI_NAME == "docget":
            script = "\n".join(line for line in script.split("\n")
                               if "'export:export canonical" not in line
                               and "'timeline:chronological" not in line)
        print(script, end="")

def config_command(argv) -> None:
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} config")
    sub = ap.add_subparsers(dest="action", required=True)

    sub.add_parser(
        "set-key",
        help="securely prompt for and save the OpenRouter API key",
    )
    sub.add_parser(
        "clear-key",
        help="remove the saved OpenRouter API key",
    )
    sub.add_parser(
        "show",
        help="show effective global ingestion settings (key is redacted)",
    )
    p_chain = sub.add_parser(
        "set-vision-chain",
        help=(
            "set ordered vault-local vision providers: "
            "codex[:MODEL] and/or openrouter:MODEL"
        ),
    )
    p_chain.add_argument("providers", nargs="+")
    sub.add_parser(
        "clear-vision-chain",
        help="remove the vault-local ordered vision provider list",
    )
    p_raw = sub.add_parser(
        "raw-root",
        help="add/update a machine-local configured raw source root",
    )
    p_raw.add_argument("category", choices=["books"])
    p_raw.add_argument("name")
    p_raw.add_argument("path")
    p_raw.add_argument(
        "--default",
        action="store_true",
        help="also make this the destination for newly archived imports",
    )
    p_raw_remove = sub.add_parser(
        "remove-raw-root",
        help="remove a machine-local configured raw source root",
    )
    p_raw_remove.add_argument("category", choices=["books"])
    p_raw_remove.add_argument("name")
    sub.add_parser(
        "raw-roots",
        help="show machine-local configured raw source roots",
    )

    args = ap.parse_args(argv)
    cfg = load_user_config()

    if args.action == "set-key":
        env_key = os.environ.get("INGEST_VISION_API_KEY") or os.environ.get(
            "OPENROUTER_API_KEY"
        )
        if env_key:
            key = env_key.strip()
            source = (
                "INGEST_VISION_API_KEY"
                if os.environ.get("INGEST_VISION_API_KEY")
                else "OPENROUTER_API_KEY"
            )
        else:
            key = getpass.getpass("OpenRouter API key: ").strip()
            source = "prompt"

        if not key:
            die("empty API key; nothing saved")

        cfg["openrouter_api_key"] = key
        save_user_config(cfg)

        if source == "prompt":
            print(
                f"saved OpenRouter API key to "
                f"{user_config_path()} (mode 600)"
            )
        else:
            print(
                f"saved OpenRouter API key from {source} to "
                f"{user_config_path()} (mode 600)"
            )
        return

    if args.action == "clear-key":
        cfg.pop("openrouter_api_key", None)
        save_user_config(cfg)
        print("saved OpenRouter API key removed")
        return

    if args.action == "raw-root":
        raw_cfg = cfg.setdefault("raw_roots", {})
        section = raw_cfg.setdefault(
            args.category,
            {
                "roots": [
                    {"name": "vault", "path": "reference/books/raw"}
                ],
                "default_root": "vault",
            },
        )
        roots = section.setdefault("roots", [])
        cleaned_name = args.name.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", cleaned_name):
            die("raw root name must contain only letters, digits, _ or -")
        entry = {"name": cleaned_name, "path": args.path.strip()}
        replaced = False
        for i, old in enumerate(roots):
            if old.get("name") == cleaned_name:
                roots[i] = entry
                replaced = True
                break
        if not replaced:
            roots.append(entry)
        if args.default:
            section["default_root"] = cleaned_name
        if not section.get("default_root"):
            section["default_root"] = roots[0]["name"]
        save_user_config(cfg)
        suffix = " (default)" if section.get("default_root") == cleaned_name else ""
        print(f"{args.category}:{cleaned_name} -> {entry['path']}{suffix}")
        return

    if args.action == "remove-raw-root":
        section = (cfg.get("raw_roots") or {}).get(args.category) or {}
        roots = section.get("roots") or []
        kept = [x for x in roots if x.get("name") != args.name]
        if len(kept) == len(roots):
            die(f"raw root not configured: {args.category}:{args.name}")
        if not kept:
            die("cannot remove the last configured raw root")
        section["roots"] = kept
        if section.get("default_root") == args.name:
            section["default_root"] = kept[0]["name"]
        save_user_config(cfg)
        print(f"removed {args.category}:{args.name}")
        return

    if args.action == "raw-roots":
        raw_cfg = cfg.get("raw_roots") or {}
        section = raw_cfg.get("books") or {
            "roots": [{"name": "vault", "path": "reference/books/raw"}],
            "default_root": "vault",
        }
        print("books:")
        for item in section.get("roots") or []:
            marker = " *" if item.get("name") == section.get("default_root") else ""
            print(f"  {item.get('name')}: {item.get('path')}{marker}")
        print("  * = default destination for newly archived imports")
        return

    if args.action == "set-vision-chain":
        try:
            chain = [
                parse_vision_provider_spec(x)
                for x in args.providers
            ]
        except ValueError as e:
            die(str(e))

        vcfg = load_vault_config_current()
        vcfg["vision_providers"] = chain
        save_vault_config_current(vcfg)
        print("vision provider chain:")
        for i, item in enumerate(chain, 1):
            print(f"  {i}. {vision_provider_label(item)}")
        return

    if args.action == "clear-vision-chain":
        vcfg = load_vault_config_current()
        vcfg.pop("vision_providers", None)
        save_vault_config_current(vcfg)
        print("vault-local vision provider chain removed")
        return

    if args.action == "show":
        env_key = os.environ.get("INGEST_VISION_API_KEY") or os.environ.get(
            "OPENROUTER_API_KEY"
        )
        saved = bool(cfg.get("openrouter_api_key"))
        effective = bool(get_api_key())
        source = (
            "environment"
            if env_key
            else "saved config"
            if saved
            else "none"
        )
        print(f"user config: {user_config_path()}")
        print(f"API key: {'configured' if effective else 'not configured'} ({source})")
        print(f"vision base URL: {get_vision_base_url()}")
        raw_cfg = cfg.get("raw_roots") or {}
        section = raw_cfg.get("books") or {
            "roots": [{"name": "vault", "path": "reference/books/raw"}],
            "default_root": "vault",
        }
        print("book raw roots:")
        for item in section.get("roots") or []:
            marker = " (default)" if item.get("name") == section.get("default_root") else ""
            print(f"  {item.get('name')}: {item.get('path')}{marker}")
        root = Path.cwd().resolve()
        if library_root_valid(root):
            cfg_path = root / "reference" / ".ingest" / "config.json"
            try:
                vcfg = json.loads(cfg_path.read_text())
            except Exception:
                vcfg = {}
            chain = normalize_vision_chain(vcfg.get("vision_providers"))
            if chain:
                print("vision provider chain:")
                for i, item in enumerate(chain, 1):
                    print(f"  {i}. {vision_provider_label(item)}")
            elif vcfg.get("vision_model"):
                print(
                    "vision provider chain: "
                    f"openrouter:{vcfg['vision_model']} (legacy)"
                )
            else:
                print("vision provider chain: not configured")
        return


def config_path(d: dict[str, Path]) -> Path:
    return d["state"] / "config.json"


def load_config(d: dict[str, Path]) -> dict:
    try:
        return json.loads(config_path(d).read_text())
    except Exception:
        return {}


def save_model(d: dict[str, Path], model: str) -> None:
    cfg = load_config(d)
    cfg["vision_model"] = model
    atomic_write(config_path(d), json.dumps(cfg, indent=2) + "\n")


def get_model(d: dict[str, Path], cli_model: str | None) -> str:
    if cli_model:
        save_model(d, cli_model)
        return cli_model
    if os.environ.get("INGEST_VISION_MODEL"):
        return os.environ["INGEST_VISION_MODEL"]
    model = load_config(d).get("vision_model")
    if model:
        return model
    die("no vision model configured; pass --model PROVIDER/MODEL once")


def import_raw(
    src: Path,
    raw_dir: Path,
    digest: str | None = None,
    *,
    source_relpath: Path | None = None,
) -> tuple[Path, str]:
    """Copy an external source into immutable canonical raw storage.

    Explicit directory imports preserve the relative parent hierarchy under the
    semantic raw directory. The stored filename remains content-addressed.
    Existing raw sources are never reorganized automatically.
    """
    src = src.expanduser().resolve()
    digest = digest or sha256_file(src)
    try:
        src.relative_to(raw_dir.resolve())
        return src, digest
    except ValueError:
        pass

    dest_dir = raw_dir
    if source_relpath is not None:
        parent = Path(source_relpath).parent
        if str(parent) not in {"", "."} and ".." not in parent.parts:
            dest_dir = raw_dir.joinpath(*parent.parts)
    dest_dir.mkdir(parents=True, exist_ok=True)

    dest = dest_dir / f"{digest}{src.suffix.lower() or '.bin'}"
    if not dest.exists():
        shutil.copy2(src, dest)
    return dest, digest




class VisionJSONError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        raw_content: str = "",
        finish_reason: str | None = None,
        attempt_details: list[dict] | None = None,
        counts_toward_content_limit: bool = True,
    ):
        super().__init__(message)
        self.raw_content = raw_content
        self.finish_reason = finish_reason
        self.attempt_details = attempt_details or []
        self.counts_toward_content_limit = counts_toward_content_limit


class VisionRequestError(RuntimeError):
    """Per-file vision transport/provider failure."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        reason: str | None = None,
        retry_after: int | None = None,
        provider_attempts: int | None = None,
        total_wait_seconds: float | None = None,
        provider: str | None = None,
        chain_failures: list[dict] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after
        self.provider_attempts = provider_attempts
        self.total_wait_seconds = total_wait_seconds
        self.provider = provider
        self.chain_failures = chain_failures or []


def provider_error_info(body: str) -> tuple[str | None, str | None, int | None]:
    """Extract OpenAI/OpenRouter-style error metadata without depending on it."""
    try:
        obj = json.loads(body)
    except Exception:
        return None, None, None

    err = obj.get("error") if isinstance(obj, dict) else None
    if not isinstance(err, dict):
        return None, None, None

    message = err.get("message")
    metadata = err.get("metadata")
    reason = metadata.get("reason") if isinstance(metadata, dict) else None

    retry_after = None
    if isinstance(metadata, dict):
        headers = metadata.get("headers")
        if isinstance(headers, dict):
            raw = headers.get("Retry-After") or headers.get("retry-after")
            try:
                retry_after = int(float(raw))
            except (TypeError, ValueError):
                pass

    return message, reason, retry_after


def retry_after_from_http_error(
    error: urllib.error.HTTPError,
    body: str,
) -> int | None:
    raw = None
    try:
        raw = error.headers.get("Retry-After")
    except Exception:
        pass

    if raw is not None:
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            pass

    _, _, body_retry = provider_error_info(body)
    return body_retry


def progress_log(label: str | None, message: str) -> None:
    log(f"{label} {message}" if label else message)



def provider_failure_summary(error: Exception) -> str | None:
    if not isinstance(error, VisionRequestError):
        return None

    status = error.status
    reason = error.reason
    attempts = error.provider_attempts
    waited = error.total_wait_seconds

    if reason == "provider_chain_exhausted":
        text = "All configured vision providers were unavailable or quota-limited"
    elif status == 402 and reason == "in_flight_budget_exhausted":
        text = (
            "OpenRouter rejected the request before model inference: "
            "in-flight budget exhausted"
        )
    elif status == 429:
        text = "Provider rejected the request before model inference: rate limited"
    elif status is not None and 500 <= status <= 599:
        text = f"Provider failed before usable model output: HTTP {status}"
    elif status:
        text = f"Vision provider rejected request: HTTP {status}"
    else:
        text = f"Vision provider/network failure: {error}"

    extras = []
    if attempts:
        extras.append(
            f"{attempts} attempt" + ("" if attempts == 1 else "s")
        )
    if waited:
        extras.append(f"{waited:g}s total wait")
    if extras:
        text += " (" + ", ".join(extras) + ")"
    return text



def concise_vision_failure(error: Exception) -> str:
    provider = provider_failure_summary(error)
    if provider:
        return provider

    if isinstance(error, VisionJSONError):
        if error.finish_reason == "length":
            return "model response was truncated at its output/token limit"
        text = str(error)
        m = re.search(r"invalid JSON:\s*(.*?)(?:\s*\(finish_reason=|$)", text)
        detail = m.group(1).strip() if m else text
        if "Unterminated string" in detail:
            return (
                "model returned malformed JSON: an opened string was never "
                "closed"
            )
        if "Extra data" in detail:
            return (
                "model returned a complete JSON object followed by additional "
                "content"
            )
        if "Multiple distinct JSON objects" in detail:
            return (
                "model returned multiple different JSON objects; refusing to "
                "guess which one is authoritative"
            )
        if "Extra structured data" in detail:
            return (
                "model returned a complete JSON object followed by additional "
                "structured content"
            )
        if "Expecting" in detail or "delimiter" in detail:
            return f"model returned malformed JSON: {detail}"
        return detail
    if isinstance(error, VisionRequestError):
        if error.reason == "in_flight_budget_exhausted":
            suffix = (
                f"; retry-after {error.retry_after}s"
                if error.retry_after is not None
                else ""
            )
            return f"OpenRouter in-flight budget exhausted{suffix}"
        if error.status:
            return f"vision provider HTTP {error.status}: {str(error)}"
        return str(error)
    return str(error)


def print_failed_items(failures: list[dict], *, heading: str) -> None:
    if not failures:
        return

    print("")
    print(f"{heading}: {len(failures)} unresolved")

    grouped = {}
    for f in failures:
        grouped.setdefault(f["reason"], []).append(f)

    for reason, items in sorted(
        grouped.items(),
        key=lambda kv: (-len(kv[1]), kv[0]),
    ):
        print(f"")
        print(f"{len(items)} × {reason}")
        for f in items:
            suffix = ""
            if "failure_count" in f:
                suffix = (
                    f" [content failures: {f['failure_count']}"
                    + ("; BLOCKED]" if f.get("blocked") else "]")
                )
            print(f"  - {f['name']}{suffix}")
            print(f"    details: {f['details']}")
            if f.get("failure_class") == "network":
                print(
                    "    provider/network failure; no content failure was "
                    "counted"
                )

    print("")
    print("These items were NOT marked processed and will be retried next run.")


def extract_message_text(response: dict) -> tuple[str, str | None]:
    choice = (response.get("choices") or [{}])[0]
    finish_reason = choice.get("finish_reason")
    content = (choice.get("message") or {}).get("content", "")

    if isinstance(content, list):
        content = "".join(
            x.get("text", "")
            for x in content
            if isinstance(x, dict)
        )

    return str(content or ""), finish_reason


def isolate_json_object(content: str) -> str:
    content = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        content.strip(),
        flags=re.I,
    )
    a, b = content.find("{"), content.rfind("}")
    if a >= 0 and b > a:
        return content[a:b + 1]
    return content


def decode_model_json(content: str) -> tuple[dict, str | None]:
    """
    Decode one JSON object from model output.

    Handles common LLM formatting failures:
    - prose/code fences before or after the JSON;
    - a valid JSON object followed by harmless prose;
    - the exact same JSON object emitted twice.

    Distinct multiple JSON objects remain an error because silently choosing one
    could lose source material.
    """
    cleaned = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        content.strip(),
        flags=re.I,
    )

    first_brace = cleaned.find("{")
    if first_brace < 0:
        raise json.JSONDecodeError("No JSON object found", cleaned, 0)

    candidate = cleaned[first_brace:]

    last_error = None
    for strict in (True, False):
        decoder = json.JSONDecoder(strict=strict)
        try:
            obj, end = decoder.raw_decode(candidate)
        except json.JSONDecodeError as e:
            last_error = e
            continue

        if not isinstance(obj, dict):
            raise json.JSONDecodeError(
                "Top-level JSON value is not an object",
                candidate,
                0,
            )

        remainder = candidate[end:].strip()
        remainder = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            remainder,
            flags=re.I,
        ).strip()

        if not remainder:
            return obj, None

        # Harmless prose after a complete object: accept the JSON but record it.
        if "{" not in remainder and "[" not in remainder:
            return obj, "ignored trailing non-JSON text"

        # A surprisingly common model failure is emitting the exact same JSON
        # object twice. Accept it only when the duplicate is identical.
        next_brace = remainder.find("{")
        if next_brace >= 0:
            second_candidate = remainder[next_brace:]
            try:
                second, second_end = decoder.raw_decode(second_candidate)
                second_rest = second_candidate[second_end:].strip()
                second_rest = re.sub(
                    r"^```(?:json)?\s*|\s*```$",
                    "",
                    second_rest,
                    flags=re.I,
                ).strip()

                if isinstance(second, dict) and second == obj and not second_rest:
                    return obj, "ignored duplicated JSON object"

                # If a second distinct object exists, do not guess which one is
                # authoritative.
                if isinstance(second, dict):
                    raise json.JSONDecodeError(
                        "Multiple distinct JSON objects returned",
                        candidate,
                        end,
                    )
            except json.JSONDecodeError as e:
                if "Multiple distinct JSON objects" in str(e):
                    raise
                # Fall through: unresolved trailing structured content.
                pass

        raise json.JSONDecodeError(
            "Extra structured data after complete JSON object",
            candidate,
            end,
        )

    assert last_error is not None
    raise last_error



VISION_FAILOVER_REASONS = {
    "in_flight_budget_exhausted",
    "quota_exhausted",
    "rate_limit",
    "rate_limited",
    "usage_limit",
    "provider_unavailable",
    "provider_timeout",
}


def vision_error_allows_provider_failover(error: Exception) -> bool:
    if not isinstance(error, VisionRequestError):
        return False
    if error.reason in VISION_FAILOVER_REASONS:
        return True
    if error.status in {402, 429}:
        return True
    if error.status is not None and 500 <= error.status <= 599:
        return True
    return False


def classify_codex_cli_error(text: str) -> str:
    low = (text or "").lower()
    quota_terms = (
        "usage limit",
        "rate limit",
        "rate_limit",
        "quota",
        "too many requests",
        "limit reached",
        "credits exhausted",
        "credit balance",
        "429",
    )
    if any(x in low for x in quota_terms):
        return "quota_exhausted"

    auth_terms = (
        "not logged in",
        "log in",
        "login required",
        "authentication",
        "unauthorized",
        "invalid api key",
    )
    if any(x in low for x in auth_terms):
        return "auth_error"

    return "codex_error"


def request_codex_json(
    *,
    image_path: Path,
    prompt: str,
    model: str | None,
    progress_label: str | None = None,
) -> dict:
    codex = shutil.which("codex")
    if not codex:
        raise VisionRequestError(
            "Codex CLI is not installed or not on PATH",
            reason="provider_unavailable",
            provider="codex",
            provider_attempts=0,
        )

    with tempfile.TemporaryDirectory(prefix="ingest-codex-") as td:
        td_path = Path(td)
        output = td_path / "last-message.json"
        cmd = [
            codex,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--image",
            str(image_path.resolve()),
            "--output-last-message",
            str(output),
        ]
        if model:
            cmd += ["--model", model]
        cmd += ["-"]

        try:
            result = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=td,
                timeout=300,
            )
        except subprocess.TimeoutExpired as e:
            raise VisionRequestError(
                "Codex CLI timed out before returning a result",
                reason="provider_timeout",
                provider="codex",
                provider_attempts=1,
            ) from e

        if result.returncode != 0:
            detail = "\n".join(
                x.strip()
                for x in (result.stderr, result.stdout)
                if x and x.strip()
            )
            reason = classify_codex_cli_error(detail)
            raise VisionRequestError(
                detail[:3000] or f"Codex CLI exited {result.returncode}",
                reason=reason,
                provider="codex",
                provider_attempts=1,
            )

        if not output.exists():
            raise VisionRequestError(
                "Codex CLI completed without writing a final response",
                reason="codex_error",
                provider="codex",
                provider_attempts=1,
            )

        content = output.read_text(
            encoding="utf-8",
            errors="replace",
        )

    try:
        parsed, warning = decode_model_json(content)
    except Exception as e:
        raise VisionJSONError(
            f"Codex returned malformed JSON: {e}",
            raw_content=content,
            attempt_details=[{
                "attempt": 1,
                "provider": "codex",
                "type": "invalid_json",
                "parse_error": str(e),
            }],
        ) from e

    if warning:
        progress_log(
            progress_label,
            f"Codex JSON warning: {warning}",
        )
    return parsed


def run_vision_provider_chain(
    chain: list[dict],
    *,
    runner,
    progress_label: str | None = None,
    on_failover=None,
    content_failure_counts: bool = True,
) -> dict:
    """
    Try each active provider/model at most once for content.

    Provider/quota failures may quarantine an entry for the rest of the batch.
    Content failures move immediately to the next active model but do not
    quarantine that model, because content quality is screenshot-specific.

    A content strike is counted only when every configured provider was
    available for this screenshot and every one returned unusable content.
    """
    provider_failures = []
    content_failures = []

    for index, item in enumerate(chain):
        label = vision_provider_label(item)
        has_next = index + 1 < len(chain)

        try:
            parsed = runner(item, has_next)
            if isinstance(parsed, dict):
                parsed["_vision_provider"] = item["provider"]
                parsed["_vision_model"] = item.get("model")
            return parsed

        except VisionJSONError as e:
            content_failures.append({
                "provider": label,
                "error": str(e),
                "finish_reason": e.finish_reason,
                "raw_model_response": e.raw_content,
                "attempts": e.attempt_details,
            })

            if has_next:
                next_label = vision_provider_label(chain[index + 1])
                progress_log(
                    progress_label,
                    f"CONTENT FAIL {label}: "
                    f"{concise_vision_failure(e)}; trying {next_label}",
                )
                continue

            complete = (
                content_failure_counts
                and not provider_failures
                and len(content_failures) == len(chain)
            )
            detail = "; ".join(
                f"{x['provider']}: {x['error']}"
                for x in content_failures
            )

            if complete:
                message = (
                    f"all {len(content_failures)} configured vision model"
                    f"{'' if len(content_failures) == 1 else 's'} "
                    f"failed content extraction ({detail})"
                )
            else:
                message = (
                    "content extraction failed on every active model, but the "
                    "full configured provider chain was not available; "
                    f"no content strike counted ({detail})"
                )

            raise VisionJSONError(
                message,
                raw_content=e.raw_content,
                finish_reason=e.finish_reason,
                attempt_details=[
                    {
                        "provider": x["provider"],
                        "type": "content_failure",
                        "error": x["error"],
                        "finish_reason": x["finish_reason"],
                        "raw_model_response": x["raw_model_response"],
                        "attempts": x["attempts"],
                    }
                    for x in content_failures
                ],
                counts_toward_content_limit=complete,
            ) from e

        except VisionRequestError as e:
            if not e.provider:
                e.provider = item["provider"]

            provider_failures.append({
                "provider": label,
                "reason": e.reason,
                "status": e.status,
                "error": str(e),
            })

            if has_next and vision_error_allows_provider_failover(e):
                if on_failover is not None:
                    try:
                        on_failover(item, e)
                    except Exception:
                        pass

                next_label = vision_provider_label(chain[index + 1])
                progress_log(
                    progress_label,
                    f"FALLBACK {label} unavailable/quota-limited -> "
                    f"{next_label}; disabled for remainder of this run",
                )
                continue

            if has_next:
                raise

            if vision_error_allows_provider_failover(e):
                if on_failover is not None:
                    try:
                        on_failover(item, e)
                    except Exception:
                        pass

                if len(chain) > 1:
                    summary = "; ".join(
                        f"{x['provider']}: {x['reason'] or x['error']}"
                        for x in provider_failures
                    )
                    raise VisionRequestError(
                        "configured vision providers were unavailable or "
                        f"quota-limited ({summary})",
                        reason="provider_chain_exhausted",
                        provider="chain",
                        provider_attempts=len(provider_failures),
                        chain_failures=provider_failures,
                    ) from e

            raise

    raise VisionRequestError(
        "no active vision providers remain in this run",
        reason="provider_chain_exhausted",
        provider="chain",
    )




def request_codex_text_json(
    *,
    prompt: str,
    model: str | None,
    progress_label: str | None = None,
) -> dict:
    codex = shutil.which("codex")
    if not codex:
        raise VisionRequestError(
            "Codex CLI is not installed or not on PATH",
            reason="provider_unavailable",
            provider="codex",
            provider_attempts=0,
        )

    with tempfile.TemporaryDirectory(prefix="ingest-codex-text-") as td:
        td_path = Path(td)
        output = td_path / "last-message.json"
        cmd = [
            codex,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--output-last-message",
            str(output),
        ]
        if model:
            cmd += ["--model", model]
        cmd += ["-"]

        try:
            result = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=td,
                timeout=180,
            )
        except subprocess.TimeoutExpired as e:
            raise VisionRequestError(
                "Codex CLI timed out before returning author metadata",
                reason="provider_timeout",
                provider="codex",
                provider_attempts=1,
            ) from e

        if result.returncode != 0:
            detail = "\n".join(
                x.strip()
                for x in (result.stderr, result.stdout)
                if x and x.strip()
            )
            reason = classify_codex_cli_error(detail)
            raise VisionRequestError(
                detail[:3000] or f"Codex CLI exited {result.returncode}",
                reason=reason,
                provider="codex",
                provider_attempts=1,
            )

        if not output.exists():
            raise VisionRequestError(
                "Codex CLI completed without author metadata",
                reason="codex_error",
                provider="codex",
                provider_attempts=1,
            )

        content = output.read_text(
            encoding="utf-8",
            errors="replace",
        )

    try:
        parsed, warning = decode_model_json(content)
    except Exception as e:
        raise VisionJSONError(
            f"Codex returned malformed author JSON: {e}",
            raw_content=content,
            counts_toward_content_limit=False,
        ) from e

    if warning:
        progress_log(
            progress_label,
            f"Codex author JSON warning: {warning}",
        )
    return parsed


def request_openrouter_text_json(
    *,
    prompt: str,
    model: str,
    retry_quota: bool,
    progress_label: str | None = None,
) -> dict:
    key = get_api_key()
    base_url = get_vision_base_url()
    if "openrouter.ai" in base_url and not key:
        raise VisionRequestError(
            "no OpenRouter API key configured",
            reason="provider_unavailable",
            provider="openrouter",
        )

    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1200,
        "messages": [{
            "role": "user",
            "content": [{"type": "text", "text": prompt}],
        }],
    }
    return request_vision_json(
        base_url=base_url,
        key=key,
        payload=payload,
        progress_label=progress_label,
        retry_content=False,
        retry_quota=retry_quota,
    )


def request_text_json_chain(
    runtime: VisionChainRuntime | None,
    prompt: str,
    *,
    progress_label: str | None = None,
) -> dict | None:
    if runtime is None:
        return None

    chain = runtime.ordered_chain()
    if not chain:
        return None

    def runner(item: dict, has_next: bool) -> dict:
        provider = item["provider"]
        model = item.get("model")
        if provider == "codex":
            return request_codex_text_json(
                prompt=prompt,
                model=model,
                progress_label=progress_label,
            )
        if provider == "openrouter":
            return request_openrouter_text_json(
                prompt=prompt,
                model=model,
                retry_quota=not has_next,
                progress_label=progress_label,
            )
        raise VisionRequestError(
            f"unsupported text provider: {provider}",
            reason="provider_unavailable",
            provider=provider,
        )

    try:
        parsed = run_vision_provider_chain(
            chain,
            runner=runner,
            progress_label=progress_label,
            on_failover=runtime.mark_unavailable,
            content_failure_counts=False,
        )
    except (VisionJSONError, VisionRequestError) as e:
        log(
            "author inference: model chain unavailable/unusable — "
            f"{concise_vision_failure(e)}"
        )
        return None

    runtime.remember_success(
        parsed.get("_vision_provider"),
        parsed.get("_vision_model"),
    )
    return parsed



def request_vision_json(
    *,
    base_url: str,
    key: str | None,
    payload: dict,
    attempts: int = 2,
    validator=None,
    progress_label: str | None = None,
    retry_content: bool = True,
    retry_quota: bool = True,
) -> dict:
    """
    Call an OpenAI-compatible vision endpoint and require one usable JSON object.

    Retries transient network/5xx failures once by default.

    402/429 quota/rate-limit responses are retried only when `retry_quota`
    is true, normally only when there is no later active provider.

    Content/model retries (malformed JSON or semantic extraction failure) are
    optional. Dedicated tweet parsing disables them because retrying the same
    screenshot immediately with the same model rarely improves extraction.

    Authentication/model-configuration failures remain global fatal errors.
    """
    last_error = None
    last_content = ""
    last_finish_reason = None
    attempt_details = []
    retry_instruction = None
    requested_max_tokens = int(payload.get("max_tokens") or 4096)
    total_wait_seconds = 0.0

    for attempt in range(1, attempts + 1):
        request_payload = json.loads(json.dumps(payload))
        request_payload["max_tokens"] = requested_max_tokens

        if attempt > 1 and retry_instruction:
            content_items = request_payload["messages"][0]["content"]
            for item in content_items:
                if isinstance(item, dict) and item.get("type") == "text":
                    item["text"] += "\n\nRETRY REQUIREMENT: " + retry_instruction
                    break

        req = urllib.request.Request(
            base_url + "/chat/completions",
            data=json.dumps(request_payload).encode(),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {key}"} if key else {}),
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                response = json.loads(r.read())

        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            message, reason, body_retry = provider_error_info(body)
            retry_after = retry_after_from_http_error(e, body)
            if retry_after is None:
                retry_after = body_retry

            # These normally indicate bad global configuration/credentials.
            if e.code in {401, 403, 404}:
                die(
                    f"vision API HTTP {e.code}: "
                    f"{message or body[:1200]}"
                )

            last_error = (
                f"vision API HTTP {e.code}: "
                f"{message or body[:1200]}"
            )
            attempt_details.append({
                "attempt": attempt,
                "type": "http_error",
                "status": e.code,
                "provider_reason": reason,
                "retry_after": retry_after,
                "error": last_error,
            })

            retryable_budget = (
                e.code == 402
                and reason == "in_flight_budget_exhausted"
            )
            retryable_rate = e.code == 429
            retryable_server = 500 <= e.code <= 599

            if attempt < attempts and (
                retryable_server
                or (
                    retry_quota
                    and (retryable_budget or retryable_rate)
                )
            ):
                if retryable_budget or retryable_rate:
                    wait = (
                        retry_after
                        if retry_after is not None
                        else min(30, 2 ** (attempt - 1))
                    )
                else:
                    wait = min(5, 2 ** (attempt - 1))

                if retryable_budget:
                    progress_log(
                        progress_label,
                        f"WAIT OpenRouter in-flight budget exhausted; "
                        f"sleeping {wait}s before retry "
                        f"{attempt + 1}/{attempts}",
                    )
                elif retryable_rate:
                    progress_log(
                        progress_label,
                        f"WAIT provider rate limit; sleeping {wait}s before "
                        f"retry {attempt + 1}/{attempts}",
                    )
                else:
                    progress_log(
                        progress_label,
                        f"RETRY provider HTTP {e.code}; sleeping {wait}s "
                        f"before retry {attempt + 1}/{attempts}",
                    )
                total_wait_seconds += float(wait)
                time.sleep(wait)
                retry_instruction = None
                continue

            raise VisionRequestError(
                message or last_error,
                status=e.code,
                reason=reason,
                retry_after=retry_after,
                provider_attempts=attempt,
                total_wait_seconds=total_wait_seconds,
                provider="openrouter",
            )

        except urllib.error.URLError as e:
            last_error = f"vision API network error: {e}"
            attempt_details.append({
                "attempt": attempt,
                "type": "network_error",
                "error": last_error,
            })
            if attempt < attempts:
                wait = min(10, 2 ** (attempt - 1))
                progress_log(
                    progress_label,
                    f"RETRY network error; sleeping {wait}s before "
                    f"retry {attempt + 1}/{attempts}",
                )
                total_wait_seconds += float(wait)
                time.sleep(wait)
                retry_instruction = None
                continue
            raise VisionRequestError(
                last_error,
                provider_attempts=attempt,
                total_wait_seconds=total_wait_seconds,
                provider="openrouter",
            )

        content, finish_reason = extract_message_text(response)
        last_content = content
        last_finish_reason = finish_reason

        try:
            parsed, parse_warning = decode_model_json(content)
            if parse_warning:
                progress_log(
                    progress_label,
                    f"JSON warning: {parse_warning}",
                )
        except Exception as e:
            last_error = (
                f"invalid JSON: {e}"
                + (
                    f" (finish_reason={finish_reason})"
                    if finish_reason
                    else ""
                )
            )
            attempt_details.append({
                "attempt": attempt,
                "type": "invalid_json",
                "finish_reason": finish_reason,
                "parse_error": str(e),
                "response_chars": len(content),
                "raw_model_response": content,
            })

            if finish_reason == "length":
                requested_max_tokens = max(requested_max_tokens, 8000)
                retry_instruction = (
                    "The previous response was truncated. Return the same "
                    "schema, but be concise enough to complete the entire JSON "
                    "object. Do not omit the focal tweet text."
                )
            else:
                retry_instruction = (
                    "Your previous response was not valid JSON. Return exactly "
                    "one complete JSON object. Escape every quote, backslash, "
                    "tab, carriage return, and newline that occurs inside a "
                    "JSON string. Do not use Markdown fences."
                )

            if retry_content and attempt < attempts:
                progress_log(
                    progress_label,
                    f"RETRY invalid JSON on attempt {attempt}/{attempts}",
                )
                time.sleep(min(2, attempt))
                continue
            break

        if validator is not None:
            try:
                parsed = validator(parsed)
            except Exception as e:
                last_error = f"semantic extraction error: {e}"
                attempt_details.append({
                    "attempt": attempt,
                    "type": "semantic_error",
                    "finish_reason": finish_reason,
                    "error": str(e),
                    "response_chars": len(content),
                    "raw_model_response": content,
                })
                retry_instruction = (
                    "The previous response was valid JSON but did not satisfy "
                    f"the extraction requirement: {e}. Inspect the screenshot "
                    "again. It is being processed as a tweet screenshot, so "
                    "identify the visually selected/in-focus tweet and return "
                    "it in tweets[0]. In an A -> B reply chain with B selected "
                    "at the bottom, tweets[0] MUST use B's author/handle/text; "
                    "put A and other thread/reply context only in nested fields."
                )
                if retry_content and attempt < attempts:
                    progress_log(
                        progress_label,
                        f"RETRY extraction incomplete on attempt "
                        f"{attempt}/{attempts}: {e}",
                    )
                    time.sleep(min(2, attempt))
                    continue
                break

        return parsed

    raise VisionJSONError(
        f"vision extraction failed: {last_error}",
        raw_content=last_content,
        finish_reason=last_finish_reason,
        attempt_details=attempt_details,
    )



def save_vision_failure(
    path: Path,
    *,
    digest: str,
    source: str,
    model: str,
    error: Exception,
) -> None:
    payload = {
        "sha256": digest,
        "source": source,
        "model": model,
        "failed_at": now_iso(),
        "error": str(error),
    }
    if isinstance(error, VisionJSONError):
        payload["finish_reason"] = error.finish_reason
        payload["raw_model_response"] = error.raw_content
        payload["attempts"] = error.attempt_details
        payload["counts_toward_content_limit"] = bool(
            getattr(error, "counts_toward_content_limit", True)
        )
    if isinstance(error, VisionRequestError):
        payload["http_status"] = error.status
        payload["provider_reason"] = error.reason
        payload["retry_after"] = error.retry_after
        payload["provider_attempts"] = error.provider_attempts
        payload["total_wait_seconds"] = error.total_wait_seconds
        payload["provider"] = error.provider
        payload["chain_failures"] = error.chain_failures
        payload["inference_started"] = False
    atomic_write(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


# ---------------------------------------------------------------------------
# Mixed textual-image classification
# ---------------------------------------------------------------------------

def mixed_vision_prompt() -> str:
    prompt = """Classify and extract this reference screenshot/photo.

    Return ONLY JSON with this shape:
    {
      "kind": "tweet|book_excerpt|quote|text|non_text",
      "classification_evidence": "short explanation based only on visible evidence",
      "tweet_result": null,
      "clipping": null
    }

    CLASSIFICATION:
    - `tweet`: only when there is clear visible Twitter/X evidence: tweet UI/layout,
      @handles in tweet cards, reply/thread structure, an expanded tweet timestamp,
      X/Twitter controls, or equivalent unmistakable platform evidence.
    - Do NOT classify as tweet merely because the text contains an @handle.
    - `book_excerpt`: photographed/scanned book page or clearly book-like excerpt.
    - `quote`: standalone quotation/quote graphic or short attributed quotation.
    - `text`: other primarily textual screenshot/photo.
    - `non_text`: image is not primarily useful for its text.

    When kind=`tweet`, tweet_result MUST be:
    {
      "tweets": [
    {
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "YYYY-MM-DD or YYYY-MM-DDTHH:MM only when an absolute date/year is explicitly visible; otherwise null",
      "timestamp_raw": "exact visible date/time text or null",
      "text": "focal tweet text preserving paragraph breaks",
      "relation": "primary",
      "context_note": "brief structural context or null",
      "is_partial": false,
      "media": [],
      "quoted_tweet": null,
      "conversation_context": []
    }
      ]
    }

    TWEET AUTHOR IDENTITY RULE:
- `author` is the visible display name. Copy it literally from the focal tweet.
- Preserve spelling, capitalization, punctuation, emoji, diacritics, unusual
  spacing, and apparent typos in the display name.
- Never normalize, spell-correct, expand, abbreviate, translate, or replace the
  visible display name with a known/canonical real-world name.
- `handle` is an identifier, not a name.
- Set it only when a literal @handle is visibly readable in the screenshot.
- Copy the handle character-for-character, including any apparent typo.
- Never spell-correct, normalize, complete, or infer a handle from the display
  name, context, prior knowledge, or a similar known account.
- If the literal @handle is not readable, return null.

Tweet rules:
    - Return AT MOST ONE item in the top-level `tweets` array.
    - That item is the focal archived tweet.
    - In a conversation-detail screenshot, the tweet with the expanded absolute
      timestamp/footer is the focal archived tweet.
    - If that focal tweet is at the bottom, earlier visible posts above it belong
      in its `conversation_context`, in screen order; do not emit them separately.
    - Relative labels such as `15h` belong only in timestamp_raw; never convert them
      into calendar dates.
    - Embedded quote tweets stay nested under quoted_tweet, never top-level.
    - Any other visible tweet cards are context, never separate canonical records.
    - Never infer dates from screenshot/file metadata.
    - Preserve visible context; it is important.

    For conversation_context items use:
    {
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": null,
      "timestamp_raw": "visible relative/absolute time or null",
      "text": "visible text",
      "is_partial": false,
      "media": [],
      "quoted_tweet": null
    }

    For quoted_tweet use:
    {
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "absolute ISO date only if explicitly visible, otherwise null",
      "timestamp_raw": "visible date/time text or null",
      "text": "quoted tweet text",
      "is_partial": false,
      "media": []
    }

    Each media item:
    {
      "type": "image|chart|meme|video_thumbnail|other",
      "description": "concise semantic description",
      "visible_text": "important text inside media or null"
    }

    When kind is NOT tweet, clipping MUST be:
    {
      "text": "faithful transcription of the useful visible text",
      "author": "visible/explicit author or speaker, otherwise null",
      "work": "visible/explicit book, article, document, or source title, otherwise null",
      "page": "visible page number, otherwise null",
      "heading": "visible heading/title if useful, otherwise null",
      "context": "brief note about what the image is (e.g. photographed book page), otherwise null",
      "is_partial": false
    }

    Extraction rules:
    - Never invent author, work, page number, title, date, or provenance.
    - If a non-tweet author/speaker is written as an @handle, copy that handle
      exactly as visible. Never spell-correct or normalize an @handle.
    - Preserve paragraph breaks.
    - Correct obvious OCR glyph confusion only when visually unambiguous.
    - If text is cropped/truncated, set is_partial=true.
    - For `non_text`, clipping may still contain any small amount of useful visible
      text, but do not fabricate a transcription.
    """

    # JSON validity is mandatory. Retrying malformed output is cheaper and
    # safer than aborting a whole batch.
    prompt += (
        "\n\nJSON FORMAT REQUIREMENT: Return one complete valid JSON object "
        "only. Escape quotes, backslashes and newlines inside string values. "
        "Do not use Markdown fences."
    )
    return prompt


def _parse_mixed_text_image_openrouter(
    path: Path,
    model: str,
    *,
    retry_quota: bool = True,
) -> dict:
    """
    One vision pass that classifies a screenshot/photo and extracts enough
    structure to route it without a second model call.
    """
    key = get_api_key()
    base_url = get_vision_base_url()
    if "openrouter.ai" in base_url and not key:
        raise VisionRequestError(
            "no OpenRouter API key configured; run "
            "`docget config set-key` once, or set OPENROUTER_API_KEY",
            reason="provider_unavailable",
            provider="openrouter",
        )

    raw, mime = image_for_api(path)
    data_url = f"data:{mime};base64,{base64.b64encode(raw).decode()}"

    prompt = mixed_vision_prompt()

    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 4096,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }],
    }

    parsed = request_vision_json(
        base_url=base_url,
        key=key,
        payload=payload,
        retry_content=False,
        retry_quota=retry_quota,
    )

    kind = parsed.get("kind")
    if kind not in {"tweet", "book_excerpt", "quote", "text", "non_text"}:
        raise VisionJSONError(
            f"vision model returned invalid classification: {kind!r}",
            raw_content=json.dumps(parsed, ensure_ascii=False),
        )

    if kind == "tweet":
        tr = parsed.get("tweet_result") or {"tweets": []}
        if not isinstance(tr.get("tweets"), list):
            die("tweet classification has no tweet_result.tweets[]")
        parsed["tweet_result"] = normalize_conversation_structure(tr)
    return parsed



def _normalize_mixed_vision_result(parsed: dict) -> dict:
    kind = parsed.get("kind")
    if kind not in {"tweet", "book_excerpt", "quote", "text", "non_text"}:
        raise VisionJSONError(
            f"vision model returned invalid classification: {kind!r}",
            raw_content=json.dumps(parsed, ensure_ascii=False),
        )

    if kind == "tweet":
        tr = parsed.get("tweet_result") or {"tweets": []}
        if not isinstance(tr.get("tweets"), list):
            raise VisionJSONError(
                "tweet classification has no tweet_result.tweets[]",
                raw_content=json.dumps(parsed, ensure_ascii=False),
            )
        parsed["tweet_result"] = normalize_conversation_structure(tr)
    return parsed


def _parse_mixed_text_image_codex(
    path: Path,
    model: str | None,
) -> dict:
    parsed = request_codex_json(
        image_path=path,
        prompt=mixed_vision_prompt(),
        model=model,
    )
    return _normalize_mixed_vision_result(parsed)


def parse_mixed_text_image(
    path: Path,
    vision_chain: list[dict],
    *,
    on_failover=None,
) -> dict:
    def runner(item: dict, has_next: bool) -> dict:
        provider = item["provider"]
        model = item.get("model")
        if provider == "openrouter":
            return _parse_mixed_text_image_openrouter(
                path,
                model,
                retry_quota=not has_next,
            )
        if provider == "codex":
            return _parse_mixed_text_image_codex(path, model)
        raise VisionRequestError(
            f"unsupported vision provider: {provider}",
            reason="provider_unavailable",
            provider=provider,
        )

    return run_vision_provider_chain(
        vision_chain,
        runner=runner,
        on_failover=on_failover,
    )



def clipping_note_path(d: dict[str, Path], src: Path, digest: str) -> Path:
    return (
        d["clippings"]
        / f"{clean_filename(src.stem)}-{digest[:10]}.md"
    )


def render_clipping_note(
    parsed: dict,
    src: Path,
    raw: Path,
    digest: str,
    root: Path,
    d: dict[str, Path],
    model: str,
) -> Path:
    c = parsed.get("clipping") or {}
    out = clipping_note_path(d, src, digest)
    rel = vault_rel(raw, root)

    fields = [
        ("type", "clipping"),
        ("clipping_type", parsed.get("kind")),
        ("author", c.get("author")),
        ("work", c.get("work")),
        ("page", c.get("page")),
        ("raw_root", "vault"),
        ("raw_relpath", raw.relative_to(d["clipping_raw"]).as_posix()),
        ("vision_model", vision_label),
        ("ingested", now_iso()),
    ]

    title = c.get("heading") or c.get("work") or src.stem
    body = (c.get("text") or "").strip() or "_No useful text extracted._"

    extra = []
    if c.get("context"):
        extra += [f"*Context: {c['context']}*", ""]
    if c.get("is_partial"):
        extra += ["*The visible text is partial/cropped.*", ""]
    extra += [
        raw_source_line(rel, src.name, actual_path=raw),
        "",
        f"![[{rel}]]",
    ]

    write_simple_note(
        out,
        fields,
        title,
        body,
        "\n".join(extra),
    )
    return out


def clippings_command(argv, root, d, db, *, refresh_views=True):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} clippings")
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--model")
    add_tag_arguments(ap)
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.paths,
        primary_roots=[d["clipping_raw"], d["tweet_raw"], d["image_raw"]],
    )
    explicit_tags = parse_cli_tags(args.tags)

    paths = [Path(x) for x in args.paths] if args.paths else [d["clipping_raw"]]
    images = discover_images(paths)
    if not images:
        print("no images found")
        return
    vision_chain = get_vision_chain(d, args.model)
    chain_runtime = VisionChainRuntime(vision_chain)
    vision_label = chain_runtime.chain_label()

    counts = {
        "tweet": 0,
        "book_excerpt": 0,
        "quote": 0,
        "text": 0,
        "non_text": 0,
        "skipped": 0,
        "failed": 0,
    }
    failures = []
    total = len(images)

    metadata_queue = []
    for i, src in enumerate(images, 1):
        label = progress_label(i, total)
        source_relpath = source_relpath_for_import(src, import_roots)
        tag_specs = effective_source_tags(
            explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path
        )
        digest = sha256_file(src)
        metadata_queue.append((digest, tag_specs, source_relpath))

        if ledger_any_done(
            db,
            ("tweet_screenshot", "clipping_image", "generic_image"),
            digest,
        ):
            counts["skipped"] += 1
            log(f"{label} SKIP already processed: {src.name}")
            continue

        log(f"{label} CLASSIFY {src.name}")
        try:
            parsed = parse_mixed_text_image(
                src,
                chain_runtime.ordered_chain(),
                on_failover=chain_runtime.mark_unavailable,
            )
            chain_runtime.remember_success(
                parsed.get("_vision_provider"),
                parsed.get("_vision_model"),
            )
        except (VisionJSONError, VisionRequestError) as e:
            counts["failed"] += 1
            failure_path = d["clipping_cache"] / f"{digest}.error.json"
            save_vision_failure(
                failure_path,
                digest=digest,
                source=str(src.resolve()),
                model=vision_label,
                error=e,
            )
            ledger_failure(
                db,
                kind="clipping_image",
                digest=digest,
                raw_path=str(src.resolve()),
                original_path=str(src.resolve()),
                processor=(
                    f"mixed-vision:{vision_label}:"
                    f"{PROCESSOR_VERSIONS['mixed_vision']}"
                ),
                error=str(e),
            )
            details_rel = vault_rel(failure_path, root)
            failures.append({
                "name": src.name,
                "reason": concise_vision_failure(e),
                "details": details_rel,
            })
            log(
                f"warning: could not classify {src.name}; "
                f"saved failure details to {details_rel}; "
                "continuing"
            )
            continue

        (d["clipping_cache"] / f"{digest}.error.json").unlink(missing_ok=True)
        kind = parsed["kind"]
        counts[kind] += 1

        if kind == "tweet":
            raw, _ = import_raw(src, d["tweet_raw"], source_relpath=source_relpath)
            rel = vault_rel(raw, root)
            tweet_result = parsed["tweet_result"]

            atomic_write(
                d["tweet_cache"] / f"{digest}.json",
                json.dumps(
                    {
                        "sha256": digest,
                        "raw_path": rel,
                        "model": vision_label,
                        "parsed_at": now_iso(),
                        "classification_evidence": parsed.get(
                            "classification_evidence"
                        ),
                        "result": tweet_result,
                    },
                    ensure_ascii=False,
                    indent=2,
                ) + "\n",
            )

            with db:
                for t in tweet_result["tweets"]:
                    add_tweet(db, t, digest, rel)
            ledger_success(
                db,
                kind="tweet_screenshot",
                digest=digest,
                raw_path=rel,
                original_path=str(src.resolve()),
                processor=(
                    f"mixed-vision:{vision_label}:"
                    f"{PROCESSOR_VERSIONS['mixed_vision']}"
                ),
            )
            with db:
                db.execute(
                    "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                    "WHERE kind='tweet_screenshot' AND sha256=?",
                    (
                        "vault",
                        raw.relative_to(d["tweet_raw"]).as_posix(),
                        digest,
                    ),
                )
        elif kind == "non_text":
            raw, _ = import_raw(src, d["image_raw"], source_relpath=source_relpath)
            rel = vault_rel(raw, root)
            c = parsed.get("clipping") or {}
            body = (c.get("text") or "").strip() or "_Primarily non-text image._"
            out = d["images"] / f"{clean_filename(src.stem)}-{digest[:10]}.md"
            write_simple_note(
                out,
                [
                    ("type", "image"),
                    ("raw_root", "vault"),
                    ("raw_relpath", raw.relative_to(d["image_raw"]).as_posix()),
                    ("vision_model", vision_label),
                    ("ingested", now_iso()),
                ],
                c.get("heading") or src.stem,
                body,
                (
                    raw_source_line(rel, src.name, actual_path=raw)
                    + "\n\n"
                    + f"![[{rel}]]"
                ),
            )
            ledger_success(
                db,
                kind="generic_image",
                digest=digest,
                raw_path=rel,
                original_path=str(src.resolve()),
                processor=(
                    f"mixed-vision:{vision_label}:"
                    f"{PROCESSOR_VERSIONS['mixed_vision']}"
                ),
                output_path=vault_rel(out, root),
            )
            with db:
                db.execute(
                    "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                    "WHERE kind='generic_image' AND sha256=?",
                    (
                        "vault",
                        raw.relative_to(d["image_raw"]).as_posix(),
                        digest,
                    ),
                )
        else:
            raw, _ = import_raw(src, d["clipping_raw"], source_relpath=source_relpath)
            rel = vault_rel(raw, root)

            atomic_write(
                d["clipping_cache"] / f"{digest}.json",
                json.dumps(
                    {
                        "sha256": digest,
                        "raw_path": rel,
                        "model": vision_label,
                        "parsed_at": now_iso(),
                        "classification_evidence": parsed.get(
                            "classification_evidence"
                        ),
                        "result": parsed,
                    },
                    ensure_ascii=False,
                    indent=2,
                ) + "\n",
            )

            out = render_clipping_note(
                parsed, src, raw, digest, root, d, vision_label
            )

            ledger_success(
                db,
                kind="clipping_image",
                digest=digest,
                raw_path=rel,
                original_path=str(src.resolve()),
                processor=(
                    f"mixed-vision:{vision_label}:"
                    f"{PROCESSOR_VERSIONS['mixed_vision']}"
                ),
                output_path=vault_rel(out, root),
            )
            with db:
                db.execute(
                    "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                    "WHERE kind='clipping_image' AND sha256=?",
                    (
                        "vault",
                        raw.relative_to(d["clipping_raw"]).as_posix(),
                        digest,
                    ),
                )

    # Any newly routed tweets should immediately appear in unified author pages.
    render_screenshot_notes(db, root, d)
    for digest, tag_specs, source_relpath in metadata_queue:
        apply_source_metadata(
            db, root, d, digest=digest, tag_specs=tag_specs, source_relpath=source_relpath
        )
    groups = rebuild_tweet_index(root, d, db)

    rows = [(k.replace("_", " ").title(), v) for k, v in counts.items() if v]
    rows.append(("Tweet views", groups))
    ui_summary("Clippings", rows)
    if refresh_views and counts["tweet"]:
        auto_refresh_author_views(db, root, d)
    print_failed_items(failures, heading="FAILED CLIPPING IMAGES")
    if failures:
        raise SystemExit(1)

# ---------------------------------------------------------------------------
# Tweet screenshot parsing
# ---------------------------------------------------------------------------

def image_for_api(path: Path) -> tuple[bytes, str]:
    if path.suffix.lower() in {".heic", ".tif", ".tiff"}:
        require("sips", "macOS normally includes sips.")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "image.jpg"
            run(
                ["sips", "-s", "format", "jpeg", str(path), "--out", str(out)],
                capture=True,
            )
            return out.read_bytes(), "image/jpeg"
    return path.read_bytes(), mimetypes.guess_type(path.name)[0] or "image/jpeg"


def compact_context_tweet(t: dict) -> dict:
    return {
        "author": t.get("author"),
        "handle": t.get("handle"),
        "timestamp": norm_ts(t.get("timestamp")),
        "timestamp_raw": t.get("timestamp_raw"),
        "text": (t.get("text") or "").strip(),
        "is_partial": bool(t.get("is_partial")),
        "media": t.get("media") or [],
        "quoted_tweet": t.get("quoted_tweet") or None,
    }


def compact_context_tweet(t: dict) -> dict:
    return {
        "author": t.get("author"),
        "handle": t.get("handle"),
        "timestamp": validated_screenshot_timestamp(
            t.get("timestamp"),
            t.get("timestamp_raw"),
        ),
        "timestamp_raw": t.get("timestamp_raw"),
        "text": (t.get("text") or "").strip(),
        "is_partial": bool(t.get("is_partial")),
        "media": t.get("media") or [],
        "quoted_tweet": t.get("quoted_tweet") or None,
    }


def _tweet_has_absolute_visible_date(t: dict) -> bool:
    return bool(
        validated_screenshot_timestamp(
            t.get("timestamp"),
            t.get("timestamp_raw"),
        )
    )


def normalize_conversation_structure(parsed: dict) -> dict:
    """
    Guarantee one canonical tweet per screenshot.

    The canonical tweet is the visually selected/in-focus tweet. Parent/root
    posts, replies above it, and other visible standalone posts are stored only
    as conversation context. Embedded quote tweets remain nested.
    """
    tweets = [t for t in (parsed.get("tweets") or []) if isinstance(t, dict)]
    if not tweets:
        parsed["tweets"] = []
        return parsed

    # Defensive quote folding for models that still emit an embedded QT as a
    # standalone top-level item.
    no_quotes = []
    for t in tweets:
        relation = (t.get("relation") or "").lower()
        if relation == "quoted":
            if no_quotes and not no_quotes[-1].get("quoted_tweet"):
                no_quotes[-1]["quoted_tweet"] = compact_context_tweet(t)
            elif no_quotes:
                no_quotes[-1].setdefault("conversation_context", []).append(
                    compact_context_tweet(t)
                )
            continue
        no_quotes.append(t)
    tweets = no_quotes

    if not tweets:
        parsed["tweets"] = []
        return parsed

    # Gather nested standalone context as candidate posts too. This lets us
    # recover when the model mistakenly makes parent A canonical and places the
    # selected bottom reply B in conversation_context.
    candidates = []
    for top_i, t in enumerate(tweets):
        candidates.append({
            "tweet": t,
            "top_index": top_i,
            "nested": False,
            "context_index": None,
        })
        for ctx_i, c in enumerate(t.get("conversation_context") or []):
            if not isinstance(c, dict):
                continue
            candidates.append({
                "tweet": c,
                "top_index": top_i,
                "nested": True,
                "context_index": ctx_i,
            })

    # Strongest objective signal: the selected/detail tweet has the expanded
    # absolute timestamp/footer. If a nested context item has that signal, it
    # must be promoted over a parent/root tweet that lacks it.
    absolute_candidates = [
        c for c in candidates
        if _tweet_has_absolute_visible_date(c["tweet"])
    ]

    chosen = None
    if absolute_candidates:
        # Prefer the visually/later candidate. Top-level screen order is
        # preserved by the model; within one top-level record, a nested item
        # with the expanded timestamp is treated as the selected reply.
        chosen = absolute_candidates[-1]

    if chosen is None:
        # Without absolute timestamp evidence, preserve an explicitly selected
        # top-level primary if unique. Otherwise use the last visible top-level
        # tweet, matching the screenshot convention where the selected reply is
        # at the bottom.
        primaries = [
            (i, t) for i, t in enumerate(tweets)
            if (t.get("relation") or "").lower() == "primary"
        ]
        if len(primaries) == 1:
            focal_i, focal = primaries[0]
        else:
            focal_i = len(tweets) - 1
            focal = tweets[focal_i]
        chosen = {
            "tweet": focal,
            "top_index": focal_i,
            "nested": False,
            "context_index": None,
        }

    focal = dict(chosen["tweet"])

    # Validate focal absolute date before DB insertion.
    focal["timestamp"] = validated_screenshot_timestamp(
        focal.get("timestamp"),
        focal.get("timestamp_raw"),
    )

    # Build context from every other visible standalone post. Quote tweets are
    # not candidates and therefore remain nested under their owner.
    context_candidates = []
    for c in candidates:
        if c is chosen:
            continue
        t = c["tweet"]

        # If chosen was a nested context object, skip that same object by
        # identity/content rather than relying only on wrapper identity.
        if (
            chosen["nested"]
            and c["nested"]
            and c["top_index"] == chosen["top_index"]
            and c["context_index"] == chosen["context_index"]
        ):
            continue

        # Avoid re-adding nested context from the chosen top-level record after
        # promoting one of those nested items.
        context_candidates.append(compact_context_tweet(t))

    # If the selected focal was itself top-level, its already-nested context is
    # present in candidates above. Remove nested data from the canonical object
    # before installing the normalized list.
    focal.pop("conversation_context", None)

    def ctx_key(c: dict):
        return (
            norm_handle(c.get("handle")),
            norm_text(c.get("text")),
            c.get("timestamp_raw") or "",
        )

    focal_key = ctx_key(compact_context_tweet(focal))
    seen = {focal_key}
    combined_context = []
    for c in context_candidates:
        key = ctx_key(c)
        if key in seen:
            continue
        seen.add(key)
        combined_context.append(c)

    focal["conversation_context"] = combined_context
    focal["relation"] = "primary"

    # Final persistence invariant.
    parsed["tweets"] = [focal]
    return parsed


def tweet_vision_prompt(author_hint: str | None) -> str:
    hint = ""
    if author_hint:
        hint = (
            f"\nThe source directory is named {author_hint!r}. "
            "Treat this only as a weak hint about the account being archived."
        )

    prompt = f"""Extract the archived Twitter/X tweet and its visible conversation context from this screenshot.{hint}

    Return ONLY JSON:
    {{
      "tweets": [
    {{
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "YYYY-MM-DD or YYYY-MM-DDTHH:MM only when an absolute date/year is explicitly visible; otherwise null",
      "timestamp_raw": "exact visible date/time text or null",
      "text": "focal tweet text preserving paragraph breaks",
      "relation": "primary",
      "context_note": "brief structural context or null",
      "is_partial": false,
      "media": [],
      "quoted_tweet": null,
      "conversation_context": [
        {{
          "author": "display name or null",
          "handle": "@handle or null",

          "timestamp": "absolute ISO date/time only if explicitly visible; otherwise null",
          "timestamp_raw": "exact visible time label such as 15h, or null",
          "text": "earlier visible post text",
          "is_partial": false,
          "media": [],
          "quoted_tweet": null
        }}
      ]
    }}
      ]
    }}

    For any embedded quote tweet, quoted_tweet contains:
    {{
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "absolute ISO date/time only if explicitly visible; otherwise null",
      "timestamp_raw": "exact visible date/time text or null",
      "text": "quoted tweet text",
      "is_partial": false,
      "media": []
    }}

    Each media item:
    {{
      "type": "image|chart|meme|video_thumbnail|other",
      "description": "concise semantic description",
      "visible_text": "important text inside media or null"
    }}

    TWEET AUTHOR IDENTITY RULE:
- `author` is the visible display name. Copy it literally from the focal tweet.
- Preserve spelling, capitalization, punctuation, emoji, diacritics, unusual
  spacing, and apparent typos in the display name.
- Never normalize, spell-correct, expand, abbreviate, translate, or replace the
  visible display name with a known/canonical real-world name.
- `handle` is an identifier, not a name.
- Set it only when a literal @handle is visibly readable in the screenshot.
- Copy the handle character-for-character, including any apparent typo.
- Never spell-correct, normalize, complete, or infer a handle from the display
  name, context, prior knowledge, or a similar known account.
- If the literal @handle is not readable, return null.

FOCAL-TWEET RULE:
    - Return AT MOST ONE item in the top-level `tweets` array.
    - That one item is the visually selected/in-focus tweet being archived.
    - In a Twitter/X conversation-detail screenshot, the tweet with the expanded absolute timestamp/footer (for example `10:52 PM · Aug 15, 2026 · 278 Views`) is the focal tweet.
    - In an A -> B reply chain where B is the bottom selected/detail tweet, B is ALWAYS the focal tweet. The canonical `author` and `handle` MUST be B's, not A's.
    - The fact that A appears above B, starts the thread, or provides the parent text does NOT make A canonical.
    - When the selected/expanded tweet is at the bottom of the screenshot, ALL earlier visible posts above it are conversation/thread/reply context for that focal tweet.
    - Put those earlier posts, in screen order, in `conversation_context`.
    - Do NOT emit contextual/thread/reply posts as separate top-level items in `tweets`.
    - An embedded quoted tweet belongs only in the focal tweet's `quoted_tweet` field.
    - Do NOT emit an embedded quoted tweet as a separate top-level item in `tweets`.
    - This applies even when context alternates between multiple authors.
    - Context is important and must not be discarded.

    DATE RULES:
    - Use the absolute timestamp visible on the focal tweet.
    - Never infer dates from screenshot metadata, file creation time, saved_at, or relative labels.
    - Relative labels such as `15h`, `2d`, or `Yesterday` go only in `timestamp_raw`; `timestamp` must be null.
    - Do not convert relative context timestamps into calendar dates.

    OTHER RULES:
    - An embedded quoted tweet is never a separate top-level tweet; keep it under `quoted_tweet`.
    - Preserve visible text faithfully.
    - Ignore engagement counts and UI chrome.
    - Describe meaningful attached media.
    - If no clear focal tweet exists, return visible posts conservatively rather than inventing structure.
    - Return {{"tweets":[]}} if there is no tweet.
    """

    prompt += (
        "\n\nJSON FORMAT REQUIREMENT: Return one complete valid JSON object "
        "only. Escape quotes, backslashes and newlines inside string values. "
        "Do not use Markdown fences."
    )
    return prompt


def _parse_tweet_image_openrouter(
    path: Path,
    model: str,
    author_hint: str | None,
    progress_label: str | None = None,
    *,
    retry_quota: bool = True,
) -> dict:
    key = get_api_key()
    base_url = get_vision_base_url()
    if "openrouter.ai" in base_url and not key:
        raise VisionRequestError(
            "no OpenRouter API key configured; run "
            "`docget config set-key` once, or set OPENROUTER_API_KEY",
            reason="provider_unavailable",
            provider="openrouter",
        )

    raw, mime = image_for_api(path)
    data_url = f"data:{mime};base64,{base64.b64encode(raw).decode()}"

    prompt = tweet_vision_prompt(author_hint)

    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 4096,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }],
    }

    def validate_tweet_result(parsed: dict) -> dict:
        if not isinstance(parsed.get("tweets"), list):
            raise ValueError("vision response has no tweets[]")

        parsed = normalize_conversation_structure(parsed)
        if not parsed.get("tweets"):
            raise ValueError("vision response contained no canonical tweet")
        return parsed

    return request_vision_json(
        base_url=base_url,
        key=key,
        payload=payload,
        validator=validate_tweet_result,
        progress_label=progress_label,
        retry_content=False,
        retry_quota=retry_quota,
    )



def _parse_tweet_image_codex(
    path: Path,
    model: str | None,
    author_hint: str | None,
    progress_label: str | None = None,
) -> dict:
    parsed = request_codex_json(
        image_path=path,
        prompt=tweet_vision_prompt(author_hint),
        model=model,
        progress_label=progress_label,
    )
    if not isinstance(parsed.get("tweets"), list):
        raise VisionJSONError(
            "Codex response has no tweets[]",
            raw_content=json.dumps(parsed, ensure_ascii=False),
        )
    try:
        parsed = normalize_conversation_structure(parsed)
    except Exception as e:
        raise VisionJSONError(
            f"Codex tweet normalization failed: {e}",
            raw_content=json.dumps(parsed, ensure_ascii=False),
        ) from e
    if not parsed.get("tweets"):
        raise VisionJSONError(
            "Codex response contained no canonical tweet",
            raw_content=json.dumps(parsed, ensure_ascii=False),
        )
    return parsed


def parse_tweet_image(
    path: Path,
    vision_chain: list[dict],
    author_hint: str | None,
    progress_label: str | None = None,
    on_failover=None,
    content_failure_counts: bool = True,
) -> dict:
    def runner(item: dict, has_next: bool) -> dict:
        provider = item["provider"]
        model = item.get("model")
        if provider == "openrouter":
            return _parse_tweet_image_openrouter(
                path,
                model,
                author_hint,
                progress_label=progress_label,
                retry_quota=not has_next,
            )
        if provider == "codex":
            return _parse_tweet_image_codex(
                path,
                model,
                author_hint,
                progress_label=progress_label,
            )
        raise VisionRequestError(
            f"unsupported vision provider: {provider}",
            reason="provider_unavailable",
            provider=provider,
        )

    return run_vision_provider_chain(
        vision_chain,
        runner=runner,
        progress_label=progress_label,
        on_failover=on_failover,
        content_failure_counts=content_failure_counts,
    )



def tweet_fingerprint(t: dict) -> str:
    q = t.get("quoted_tweet") or {}
    base = "\n".join([
        norm_handle(t.get("handle")),
        norm_ts(t.get("timestamp")) or "",
        norm_text(t.get("text")),
        norm_handle(q.get("handle")),
        norm_text(q.get("text")),
    ])
    return hashlib.sha256(base.encode()).hexdigest()


def similar_db_tweet(db: sqlite3.Connection, t: dict):
    handle, minute, date = screenshot_match_keys(t)
    if not handle or not date:
        return None
    candidate=dict(author_key=handle,timestamp_minute=minute,timestamp_date=date,text=t.get('text'),status_id=None)
    rows=[]
    for row in db.execute("SELECT * FROM tweets WHERE author_key=? AND substr(timestamp_iso,1,10)=?",(handle,date)):
        r=dict(row); ts=r['timestamp_iso'] or ''
        r.update(timestamp_minute=ts[:16] if len(ts)>=16 else None,timestamp_date=ts[:10],status_id=None)
        rows.append(r)
    row,_=unique_tweet_match(candidate,rows)
    return row


def add_tweet(
    db: sqlite3.Connection,
    t: dict,
    shot_hash: str,
    source_path: str,
    *, allow_live_match: bool = True,
) -> str | None:
    if not isinstance(t, dict):
        return None

    text = (t.get("text") or "").strip()
    media = t.get("media") or []
    quoted = t.get("quoted_tweet") or None
    conversation = t.get("conversation_context") or []
    if not text and not media and not quoted and not conversation:
        return None

    display_author, author_key = canonical_tweet_identity(
        t.get("author"),
        t.get("handle"),
    )
    t["author"] = display_author
    t["author_key"] = author_key
    # `handle` remains an internal/model compatibility mirror only.
    t["handle"] = f"@{author_key}" if author_key else None

    original_timestamp = t.get("timestamp")
    t["timestamp"] = validated_screenshot_timestamp(
        original_timestamp,
        t.get("timestamp_raw"),
    )
    if original_timestamp and not t["timestamp"]:
        log(
            "date warning: discarded model-derived absolute timestamp "
            f"{original_timestamp!r} because the visible timestamp text "
            f"{t.get('timestamp_raw')!r} does not contain matching year evidence"
        )
    # Also handle multi-tweet screenshots and clipping-routed screenshots.
    # One raw image can support more than one canonical tweet. The legacy
    # single-match table is retained; this table handles N-to-N associations.
    if allow_live_match:
        duplicate=find_plugin_tweet_duplicate(db,t)
        if duplicate:
            db.execute("INSERT OR REPLACE INTO tweet_source_links VALUES(?,?,?,?,?)",(shot_hash,source_path,duplicate['note_path'],duplicate['reason'],duplicate['similarity']))
            return None
    old = similar_db_tweet(db, t)
    fp = old["fingerprint"] if old else tweet_fingerprint(t)

    if old:
        try:
            old_conversation = json.loads(old["conversation_json"] or "[]")
        except Exception:
            old_conversation = []

        def context_score(items):
            return (
                len(items),
                sum(
                    len(norm_text(x.get("text")))
                    for x in items
                    if isinstance(x, dict)
                ),
            )

        use_new_text = len(norm_text(text)) > len(norm_text(old["text"]))
        best_conversation = (
            conversation
            if context_score(conversation) > context_score(old_conversation)
            else old_conversation
        )

        db.execute(
            """UPDATE tweets SET
               author=?,author_key=?,handle=?,timestamp_iso=?,timestamp_raw=?,text=?,
               relation=?,context_note=?,media_json=?,quoted_tweet_json=?,
               conversation_json=?,is_partial=?,updated_at=?
               WHERE fingerprint=?""",
            (
                t.get("author") or old["author"],
                t.get("author_key") or old["author_key"],
                t.get("handle") or old["handle"],
                t.get("timestamp") or old["timestamp_iso"],
                t.get("timestamp_raw") or old["timestamp_raw"],
                text if use_new_text else old["text"],
                t.get("relation") or old["relation"],
                t.get("context_note") or old["context_note"],
                json.dumps(media, ensure_ascii=False) if media else old["media_json"],
                (
                    json.dumps(quoted, ensure_ascii=False)
                    if quoted
                    else old["quoted_tweet_json"]
                ),
                json.dumps(best_conversation, ensure_ascii=False),
                int(bool(t.get("is_partial"))) if use_new_text else old["is_partial"],
                now_iso(),
                fp,
            ),
        )
    else:
        db.execute(
            """INSERT OR IGNORE INTO tweets
               (fingerprint,author,author_key,handle,timestamp_iso,timestamp_raw,text,
                relation,context_note,media_json,quoted_tweet_json,
                conversation_json,is_partial,first_seen_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                fp,
                t.get("author"),
                t.get("author_key"),
                t.get("handle"),
                t.get("timestamp"),
                t.get("timestamp_raw"),
                text,
                t.get("relation"),
                t.get("context_note"),
                json.dumps(media, ensure_ascii=False),
                json.dumps(quoted, ensure_ascii=False) if quoted else None,
                json.dumps(conversation, ensure_ascii=False),
                int(bool(t.get("is_partial"))),
                now_iso(),
                now_iso(),
            ),
        )

    db.execute(
        "INSERT OR IGNORE INTO tweet_sources VALUES(?,?,?)",
        (fp, shot_hash, source_path),
    )
    return fp


def quote_lines(text: str, prefix: str = "> ") -> list[str]:
    out = []
    for line in (text or "").splitlines():
        out.append(prefix + line if line else prefix.rstrip())
    return out or [prefix.rstrip()]


def screenshot_note_by_fp(posts_dir: Path, fp: str) -> Path | None:
    needle = f'ingest_fingerprint: "{fp}"'
    for p in posts_dir.glob("*.md"):
        try:
            if needle in p.read_text(
                encoding="utf-8", errors="replace"
            )[:3000]:
                return p
        except Exception:
            pass
    return None


def plugin_like_note_path(
    posts_dir: Path,
    author: str,
    text: str,
    fp: str,
) -> Path:
    base = clean_filename(f"{author} - {text}")
    p = posts_dir / f"{base}.md"
    if not p.exists():
        return p
    return posts_dir / f"{base} - {fp[:8]}.md"


def display_date(r: sqlite3.Row) -> str | None:
    return r["timestamp_raw"] or r["timestamp_iso"]


def render_screenshot_notes(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
) -> int:
    rows = db.execute("SELECT * FROM tweets ORDER BY first_seen_at").fetchall()
    written = 0

    for r in rows:
        fp = r["fingerprint"]
        author, author_key = canonical_tweet_identity(
            r["author"],
            r["handle"],
            author_key=r["author_key"],
        )
        title_author = author or (
            f"@{author_key}" if author_key else "Unknown"
        )
        handle = f"@{author_key}" if author_key else ""

        existing = screenshot_note_by_fp(d["tweet_posts"], fp)
        if existing:
            existing_meta = parse_frontmatter(existing)
            # A matched live capture enriches the existing durable note. Never
            # regenerate over its live/user text or alias metadata.
            if (existing_meta.get("tweet_live_body") or existing_meta.get("tweet_canonical")
                    or existing_meta.get("tweet_url")):
                continue
        out = existing or plugin_like_note_path(
            d["tweet_posts"], title_author, r["text"], fp
        )

        source_rows = db.execute(
            "SELECT source_path FROM tweet_sources "
            "WHERE fingerprint=? ORDER BY source_path",
            (fp,),
        ).fetchall()

        first_source_rel = (
            source_rows[0]["source_path"] if source_rows else None
        )
        first_source_actual = (
            (root / first_source_rel).resolve(strict=False)
            if first_source_rel
            else None
        )

        fields = [
            ("author", author),
            ("author_key", author_key),
            (
                "author_url",
                f"https://x.com/{author_key}" if author_key else None,
            ),
            ("saved_at", r["first_seen_at"]),
            ("tweet_date", display_date(r)),
            ("tweet_date_iso", r["timestamp_iso"]),
            ("source_type", "screenshot"),
            ("raw_root", "vault" if first_source_rel else None),
            (
                "raw_relpath",
                Path(first_source_rel).relative_to(
                    Path("reference/tweets/raw")
                ).as_posix()
                if first_source_rel
                and str(first_source_rel).startswith("reference/tweets/raw/")
                else None,
            ),
            ("ingest_fingerprint", fp),
        ]
        fields = merge_preserved_note_fields(out, fields)

        lines = [frontmatter(fields), ""]
        lines += quote_lines(r["text"])

        try:
            quoted = json.loads(r["quoted_tweet_json"] or "null")
        except Exception:
            quoted = None

        if quoted:
            qhandle = norm_handle(quoted.get("handle"))
            label = qhandle or quoted.get("author") or "quoted tweet"
            lines += [">", f"> > [!quote] Quoting {label}"]
            lines += quote_lines(quoted.get("text") or "", "> > ")

            for m in quoted.get("media") or []:
                if not isinstance(m, dict):
                    continue
                desc = (m.get("description") or "").strip()
                vis = (m.get("visible_text") or "").strip()
                if desc or vis:
                    val = desc + (f" — {vis}" if vis else "")
                    lines += ["> >", f"> > **Media:** {val}"]

        try:
            media = json.loads(r["media_json"] or "[]")
        except Exception:
            media = []

        if media:
            lines += ["", "> [!info]- Attached media"]
            for m in media:
                if not isinstance(m, dict):
                    continue
                desc = (m.get("description") or "").strip()
                vis = (m.get("visible_text") or "").strip()
                val = desc + (f" — visible text: {vis}" if vis else "")
                lines.append(f"> - {val or m.get('type') or 'media'}")

        try:
            conversation = json.loads(r["conversation_json"] or "[]")
        except Exception:
            conversation = []

        if conversation:
            lines += ["", "> [!abstract]- Conversation context"]
            for i, c in enumerate(conversation):
                if not isinstance(c, dict):
                    continue
                chandle = norm_handle(c.get("handle"))
                cauthor = c.get("author")
                when = c.get("timestamp_raw") or c.get("timestamp")

                if cauthor and chandle:
                    who = f"**{cauthor} ({chandle})**"
                elif chandle:
                    who = f"**{chandle}**"
                elif cauthor:
                    who = f"**{cauthor}**"
                else:
                    who = "**Unknown author**"

                if when:
                    who += f" — {when}"

                if i:
                    lines.append(">")
                lines.append(f"> {who}")
                for text_line in (c.get("text") or "").splitlines():
                    lines.append(f"> {text_line}" if text_line else ">")

                cq = c.get("quoted_tweet") or None
                if cq:
                    qh = norm_handle(cq.get("handle"))
                    qlabel = qh or cq.get("author") or "quoted tweet"
                    lines += [">", f"> > [!quote] Quoting {qlabel}"]
                    lines += quote_lines(cq.get("text") or "", "> > ")

        if source_rows:
            lines += ["", "> [!info]+ Source screenshot"]
            for s in source_rows:
                rel = s["source_path"]
                actual = (root / rel).resolve(strict=False)
                lines.append(
                    "> "
                    + raw_source_line(
                        rel,
                        Path(rel).name,
                        actual_path=actual,
                    )
                )
                lines.append(f"> ![[{rel}]]")

        atomic_write(out, "\n".join(lines).rstrip() + "\n")
        with db:
            upsert_tweet_note_index(db, root, out)
        written += 1

    return written


def parse_frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end < 0:
        return {}

    meta = {}
    for line in text[4:end].splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        try:
            if v.startswith('"'):
                v = json.loads(v)
        except Exception:
            pass
        meta[k.strip()] = str(v)
    return meta



def parse_frontmatter_rich(path: Path) -> tuple[dict, str]:
    """Parse the small YAML subset ingest-source needs from frontmatter.

    In addition to our JSON-compatible inline values, accept normal Obsidian
    block lists such as::

        tags:
          - history/ww1
          - hungary

    This stays dependency-free and deliberately does not attempt to implement a
    general YAML parser.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---\n"):
        return {}, text

    end = text.find("\n---", 4)
    if end < 0:
        return {}, text

    def parse_scalar(raw: str):
        raw = raw.strip()
        if not raw:
            return ""
        try:
            return json.loads(raw)
        except Exception:
            if raw.startswith("[") and raw.endswith("]"):
                inner = raw[1:-1].strip()
                return [
                    x.strip().strip("'\"")
                    for x in inner.split(",")
                    if x.strip()
                ]
            return raw.strip("'\"")

    meta = {}
    lines = text[4:end].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        # Only top-level frontmatter keys belong in the metadata map. Indented
        # lines are consumed by the block-value handling below.
        if line[:1].isspace() or ":" not in line:
            i += 1
            continue

        key, raw = line.split(":", 1)
        key = key.strip()
        raw = raw.strip()
        if raw:
            meta[key] = parse_scalar(raw)
            i += 1
            continue

        # Obsidian commonly serializes Properties list values as an indented
        # YAML sequence. Preserve those values so Markdown -> note_tags sync can
        # accurately refresh the adaptive path-tag vocabulary.
        items = []
        j = i + 1
        while j < len(lines):
            child = lines[j]
            if not child[:1].isspace() and not re.match(r"^-\s+",child):
                break
            m = re.match(r"^\s*-\s+(.*?)\s*$", child)
            if m:
                item = parse_scalar(m.group(1))
                if item != "":
                    items.append(item)
            j += 1

        meta[key] = items if items else ""
        i = j

    body = text[end + 4:]
    if body.startswith("\n"):
        body = body[1:]
    return meta, body


def normalize_user_tag(value: str) -> str:
    """Canonical Obsidian tag form used by ingestion and the SQLite mirror."""
    tag = unicodedata.normalize("NFKC", str(value)).strip().lstrip("#").strip()
    tag = tag.lower()
    # Preserve explicit nested-tag structure; only remove accidental empty
    # path segments and surrounding slash whitespace.
    parts = [part.strip() for part in tag.split("/") if part.strip()]
    return "/".join(parts)


def tags_from_meta_value(value) -> list[str]:
    """Parse common Obsidian/YAML tag representations."""
    if value is None:
        return []
    if isinstance(value, list):
        items = value
    else:
        raw = str(value).strip()
        if not raw:
            return []
        if raw.startswith("[") and raw.endswith("]"):
            try:
                decoded = json.loads(raw)
                items = decoded if isinstance(decoded, list) else [decoded]
            except Exception:
                items = [x.strip() for x in raw[1:-1].split(",")]
        elif "," in raw:
            items = [x.strip() for x in raw.split(",")]
        else:
            items = [raw]

    out = []
    seen = set()
    for item in items:
        tag = normalize_user_tag(item)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def parse_cli_tags(values: list[str] | None) -> list[str]:
    out = []
    seen = set()
    for value in values or []:
        for raw in str(value).split(","):
            tag = normalize_user_tag(raw)
            if tag and tag not in seen:
                seen.add(tag)
                out.append(tag)
    return out


def normalize_path_tag_component(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip().lower()
    value = re.sub(r"[\s_]+", "-", value)
    value = re.sub(r"[^0-9a-záéíóöőúüűàèìòùâêîôûäëïöüçñß-]+", "-", value)
    return re.sub(r"-{2,}", "-", value).strip("-")


_PATH_TAG_TRIE: dict = {}
_PATH_TAG_MAX_DEPTH = 1


def set_active_path_tag_vocabulary(db: sqlite3.Connection) -> int:
    """
    Build the adaptive nested-tag trie once per import command.

    Only nested tags with at least one non-`path` origin seed the vocabulary.
    This prevents path inference from recursively inventing/entrenching its own
    taxonomy. Explicit CLI tags and manually maintained Markdown tags do count.
    """
    global _PATH_TAG_TRIE, _PATH_TAG_MAX_DEPTH

    trie: dict = {}
    max_depth = 1
    rows = db.execute(
        """
        SELECT tag
        FROM note_tags
        WHERE instr(tag, '/') > 0
        GROUP BY tag
        HAVING SUM(CASE WHEN origin <> 'path' THEN 1 ELSE 0 END) > 0
        """
    ).fetchall()

    count = 0
    for row in rows:
        canonical = normalize_user_tag(row["tag"])
        raw_parts = canonical.split("/")
        parts = [normalize_path_tag_component(p) for p in raw_parts]
        if len(parts) < 2 or any(not p for p in parts):
            continue

        node = trie
        for part in parts:
            node = node.setdefault(part, {})
        node["__tag__"] = canonical
        max_depth = max(max_depth, len(parts))
        count += 1

    _PATH_TAG_TRIE = trie
    _PATH_TAG_MAX_DEPTH = max_depth
    return count


def tags_from_relpath(relpath: Path | None) -> list[str]:
    """
    Adaptively segment a source directory path into tags.

    Matching is greedy longest-match, left-to-right. Existing nested tags are
    recognized through a trie, so lookup is O(depth * max_nested_tag_depth)
    rather than O(depth * number_of_tags).

    Examples:
      no active nested tags:
        History/Hungary/WW1/file.pdf
          -> ["history", "hungary", "ww1"]

      active tag `history/ww1`:
        History/WW1/file.pdf
          -> ["history/ww1"]

      active tag `x/y`:
        Z/X/Y/file.pdf
          -> ["z", "x/y"]
    """
    if relpath is None:
        return []

    parts = []
    for part in Path(relpath).parent.parts:
        if part in {"", ".", ".."}:
            continue
        cleaned = normalize_path_tag_component(part)
        if cleaned:
            parts.append(cleaned)

    out = []
    seen = set()
    i = 0
    while i < len(parts):
        node = _PATH_TAG_TRIE
        best_tag = None
        best_end = i

        limit = min(len(parts), i + _PATH_TAG_MAX_DEPTH)
        j = i
        while j < limit:
            node = node.get(parts[j])
            if node is None:
                break
            if "__tag__" in node:
                best_tag = node["__tag__"]
                best_end = j + 1
            j += 1

        if best_tag is not None:
            tag = best_tag
            i = best_end
        else:
            tag = parts[i]
            i += 1

        if tag not in seen:
            seen.add(tag)
            out.append(tag)

    return out


def explicit_import_roots(
    source_args: list[str],
    *,
    primary_roots: list[Path] | None = None,
) -> list[Path]:
    """
    Return path-tag derivation roots in semantic precedence order.

    Canonical/configured raw roots come first so a directly supplied file such
    as `<raw-root>/History/file.pdf` still derives `history`. Explicit external
    directory arguments are fallback boundaries for ad-hoc directory imports.
    """
    roots = []
    seen = set()

    for root in primary_roots or []:
        p = Path(root).expanduser().resolve()
        if p not in seen:
            seen.add(p)
            roots.append(p)

    external_dirs = []
    for raw in source_args:
        p = Path(raw).expanduser()
        if p.exists() and p.is_dir():
            rp = p.resolve()
            if rp not in seen:
                external_dirs.append(rp)

    # Among external directory boundaries, the most specific matching directory
    # wins. Semantic raw roots above always retain precedence.
    for p in sorted(set(external_dirs), key=lambda x: len(x.parts), reverse=True):
        seen.add(p)
        roots.append(p)
    return roots


def source_relpath_for_import(src: Path, roots: list[Path]) -> Path | None:
    resolved = src.expanduser().resolve()
    for root in roots:
        try:
            return resolved.relative_to(root)
        except ValueError:
            continue
    return None


def effective_source_tags(explicit_tags, *, relpath, tags_from_path):
    """
    Merge explicit and path-derived tags without redundant path ancestors.

    Obsidian treats a nested tag such as `x/y` as already belonging under `x`.
    Therefore, when the same import explicitly supplies `x/y`, a path-derived
    standalone `x` is redundant and is omitted.

    This only affects tags proposed by the CURRENT import. Existing note tags
    remain append-only and are never removed here.
    """
    explicit = list(explicit_tags)
    result = [(tag, "explicit") for tag in explicit]

    if tags_from_path:
        for tag in tags_from_relpath(relpath):
            prefix = tag.rstrip("/") + "/"
            if any(explicit_tag.startswith(prefix) for explicit_tag in explicit):
                continue
            result.append((tag, "path"))

    out = []
    seen = set()
    for tag, origin in result:
        if tag not in seen:
            seen.add(tag)
            out.append((tag, origin))
    return out


def merge_preserved_note_fields(path: Path, fields: list[tuple]) -> list[tuple]:
    """Preserve user-owned tags when a canonical note is regenerated."""
    if not path.exists():
        return fields
    try:
        existing, _ = parse_frontmatter_rich(path)
    except Exception:
        return fields

    incoming = dict(fields)
    old_tags = tags_from_meta_value(existing.get("tags"))
    new_tags = tags_from_meta_value(incoming.get("tags"))
    if old_tags or new_tags:
        merged = []
        seen = set()
        for tag in [*old_tags, *new_tags]:
            if tag not in seen:
                seen.add(tag)
                merged.append(tag)
        incoming["tags"] = merged

    out = []
    used = set()
    for key, _value in fields:
        if key in incoming and key not in used:
            out.append((key, incoming[key]))
            used.add(key)
    if "tags" in incoming and "tags" not in used:
        out.append(("tags", incoming["tags"]))
        used.add("tags")
    return out


def update_frontmatter_values(path: Path, fields: dict[str, object]) -> None:
    text = path.read_text(encoding="utf-8", errors="replace")
    serialized = {
        key: f"{key}: {yaml_value(value)}"
        for key, value in fields.items()
        if value is not None and value != "" and value != []
    }
    if not serialized:
        return

    if not text.startswith("---\n"):
        atomic_write(path, "---\n" + "\n".join(serialized.values()) + "\n---\n" + text)
        return
    end = text.find("\n---", 4)
    if end < 0:
        return

    lines = text[4:end].splitlines()
    out = []
    replaced = set()
    skipping_block_key = None
    for line in lines:
        if skipping_block_key and re.match(r"^\s*-\s+", line):
            continue
        skipping_block_key = None
        if ":" in line:
            key = line.split(":", 1)[0].strip()
            if key in serialized:
                out.append(serialized[key])
                replaced.add(key)
                skipping_block_key = key
                continue
        out.append(line)
    for key, line in serialized.items():
        if key not in replaced:
            out.append(line)
    atomic_write(path, "---\n" + "\n".join(out) + "\n---" + text[end + 4:])


def note_paths_for_digest(db, root, d, digest):
    result = []
    seen = set()
    for row in db.execute(
        "SELECT output_path,source_id FROM ingest_files WHERE sha256=? AND error IS NULL",
        (digest,),
    ).fetchall():
        candidates = []
        if row["output_path"]:
            candidates.append(root / row["output_path"])
        source_id = row["source_id"] or ""
        if source_id.startswith("duplicate:"):
            candidates.append(root / source_id.split(":", 1)[1])
        for path in candidates:
            if path.exists() and path.suffix.lower() == ".md" and path.resolve() not in seen:
                seen.add(path.resolve()); result.append(path)

    for row in db.execute(
        "SELECT DISTINCT fingerprint FROM tweet_sources WHERE screenshot_sha256=?",
        (digest,),
    ).fetchall():
        path = screenshot_note_by_fp(d["tweet_posts"], row["fingerprint"])
        if path and path.exists() and path.resolve() not in seen:
            seen.add(path.resolve()); result.append(path)
    # Apply incoming source tags to canonical notes, not their retained aliases.
    canonical = []
    for path in result:
        rel = canonical_tweet_path(db,vault_rel(path,root))
        target = root / rel
        if target.is_file() and target not in canonical:
            canonical.append(target)
    for row in db.execute("SELECT note_path FROM tweet_evidence WHERE source_id=? UNION SELECT note_path FROM tweet_source_links WHERE screenshot_sha256=?", (digest,digest)):
        target = safe_tweet_note(root,d,canonical_tweet_path(db,row['note_path']))
        if target and target.is_file() and target not in canonical:
            canonical.append(target)
    return canonical


def sync_note_tags_for_path(db, root, path, *, origin_hints=None):
    meta, _body = parse_frontmatter_rich(path)
    tags = tags_from_meta_value(meta.get("tags"))
    note_path = vault_rel(path, root)
    existing = {
        row["tag"]: row["origin"]
        for row in db.execute("SELECT tag,origin FROM note_tags WHERE note_path=?", (note_path,))
    }
    with db:
        db.execute("DELETE FROM note_tags WHERE note_path=?", (note_path,))
        for tag in tags:
            origin = (origin_hints or {}).get(tag) or existing.get(tag) or "markdown"
            db.execute("INSERT INTO note_tags(note_path,tag,origin) VALUES(?,?,?)", (note_path,tag,origin))
    return len(tags)


def apply_source_metadata(db, root, d, *, digest, tag_specs, source_relpath):
    paths = note_paths_for_digest(db, root, d, digest)
    changed = 0
    for path in paths:
        meta, _ = parse_frontmatter_rich(path)
        existing = tags_from_meta_value(meta.get("tags"))
        merged = list(existing); seen = set(existing); origins = {}
        for tag, origin in tag_specs:
            origins[tag] = origin
            if tag not in seen:
                seen.add(tag); merged.append(tag)
        updates = {}
        if merged != existing:
            updates["tags"] = merged
        if updates:
            update_frontmatter_values(path, updates); changed += 1
        sync_note_tags_for_path(db, root, path, origin_hints=origins)
    return changed


def canonical_metadata_notes(root, d):
    seen = set()
    def emit(path):
        rp = path.resolve()
        if path.is_file() and path.suffix.lower() == ".md" and rp not in seen:
            seen.add(rp); return path
        return None

    for directory in (d["clippings"], d["images"], d["books"], d["documents"]):
        for path in sorted(directory.glob("*.md")):
            item = emit(path)
            if item: yield item
    for directory in (d["tweet_posts"], d["websites"]):
        for path in sorted(directory.rglob("*.md")):
            item = emit(path)
            if item: yield item
    for key in ("transcript_youtube","transcript_audio","transcript_video","transcript_subtitles","transcript_spotify"):
        for path in sorted(d[key].rglob("*.md")):
            item = emit(path)
            if item: yield item


def sync_all_note_tags(db, root, d):
    seen = set(); notes = tags = 0
    for path in canonical_metadata_notes(root, d):
        note_path = vault_rel(path, root); seen.add(note_path); notes += 1
        tags += sync_note_tags_for_path(db, root, path)
    stale = [r["note_path"] for r in db.execute("SELECT DISTINCT note_path FROM note_tags") if r["note_path"] not in seen]
    with db:
        for note_path in stale:
            db.execute("DELETE FROM note_tags WHERE note_path=?", (note_path,))
    return {"notes": notes, "tags": tags, "deleted": len(stale)}


def add_tag_arguments(ap):
    ap.add_argument(
        "--tags", action="append", default=[], metavar="TAG[,TAG...]",
        help="add tags to every canonical note in this import; repeatable and comma-separated; nested tags allowed",
    )
    ap.add_argument(
        "--tags-from-path", action="store_true",
        help="derive lowercase tags from source directories, grouping consecutive components when they match an existing user-established nested tag",
    )


def first_meta_string(value) -> str:
    if isinstance(value, list):
        for item in value:
            s = str(item).strip()
            if s:
                return s
        return ""
    if value is None:
        return ""
    return str(value).strip()


def update_frontmatter_fields(path: Path, fields: dict[str, object]) -> None:
    # Backward-compatible wrapper used by author metadata maintenance.
    update_frontmatter_values(path, fields)


AUTHOR_HANDLE_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_]{1,30})\b")


def normalize_author_key(value: str | None) -> str:
    value = (value or "").strip()
    if not value:
        return ""

    m = AUTHOR_HANDLE_RE.search(value)
    if value.startswith("@") and m:
        return m.group(1).lower()

    value = value.lstrip("@")
    folded = unicodedata.normalize("NFKD", value)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = folded.lower()
    folded = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    if folded:
        return folded

    # Preserve non-Latin names if ASCII folding produced nothing.
    value = unicodedata.normalize("NFKC", value).lower()
    value = re.sub(r"[^\w]+", "-", value, flags=re.UNICODE).strip("-_")
    return value


def extract_first_handle(text: str | None) -> str:
    m = AUTHOR_HANDLE_RE.search(text or "")
    return f"@{m.group(1)}" if m else ""


def author_catalog_add(
    catalog: dict[str, dict],
    *,
    key: str,
    display: str | None = None,
    handle: str | None = None,
) -> None:
    key = normalize_author_key(key)
    if not key:
        return

    handle = norm_handle(handle) if handle else ""
    display = (display or "").strip()

    item = catalog.setdefault(
        key,
        {
            "key": key,
            "display": "",
            "handle": "",
            "aliases": set(),
        },
    )

    if handle:
        item["handle"] = item["handle"] or handle
        item["aliases"].add(handle.lower())
        item["aliases"].add(handle.lstrip("@").lower())

    if display and display.lower() not in {"unknown", "none"}:
        # Prefer a human display name over a raw handle.
        if (
            not item["display"]
            or (
                item["display"].startswith("@")
                and not display.startswith("@")
            )
        ):
            item["display"] = display
        item["aliases"].add(display.lower())
        item["aliases"].add(normalize_author_key(display))

    item["aliases"].add(key)


def known_author_catalog(db: sqlite3.Connection) -> dict[str, dict]:
    catalog: dict[str, dict] = {}

    for row in db.execute(
        """SELECT author,author_key,handle
             FROM tweet_note_index
            WHERE coalesce(author_key,'')<>'' OR coalesce(author,'')<>''"""
    ).fetchall():
        key = (
            normalize_twitter_author_key(row["author_key"])
            or normalize_twitter_author_key(row["handle"])
            or normalize_author_key(row["author"])
        )
        handle = f"@{key}" if key else ""
        author_catalog_add(
            catalog,
            key=key,
            display=row["author"],
            handle=handle,
        )

    for row in db.execute(
        """SELECT author_key,author_display,author_handle
             FROM author_source_index
            WHERE coalesce(author_key,'')<>''"""
    ).fetchall():
        author_catalog_add(
            catalog,
            key=row["author_key"],
            display=row["author_display"],
            handle=row["author_handle"],
        )

    return catalog


def exact_known_author(
    candidate: str,
    catalog: dict[str, dict],
) -> dict | None:
    candidate = (candidate or "").strip()
    if not candidate:
        return None

    handle = extract_first_handle(candidate)
    if handle and candidate.startswith("@"):
        key = handle_plain(handle)
        if key in catalog:
            return catalog[key]

    key = normalize_author_key(candidate)
    if key in catalog:
        return catalog[key]

    lowered = candidate.lower()
    for item in catalog.values():
        if lowered in item["aliases"] or key in item["aliases"]:
            return item
    return None


def author_llm_prompt(
    *,
    candidate: str | None,
    title: str,
    source_url: str,
    excerpt: str,
    catalog: dict[str, dict],
) -> str:
    known = []
    for item in sorted(catalog.values(), key=lambda x: x["key"])[:1000]:
        known.append({
            "key": item["key"],
            "display": item["display"] or None,
            "handle": item["handle"] or None,
        })

    task = (
        "Resolve an explicit author/byline candidate to the canonical archive "
        "identity."
        if candidate
        else
        "Infer the author only if the source contains strong authorship/byline "
        "evidence."
    )

    return f"""You are normalizing author identity for a private reference archive.

{task}

STRICT RULES:
- Authorship means the person/account that wrote the source, not a person merely
  mentioned, quoted, replied to, or discussed.
- Prefer an existing known author when a HUMAN NAME candidate is clearly the
  same person, including harmless spelling differences or omitted middle
  names/initials.
- Fuzzy identity matching is ONLY for human names/bylines.
- @handles are immutable identifiers: NEVER fuzzy-match, spell-correct,
  complete, expand, normalize, or map one handle to a merely similar known
  handle. A handle may match only the exact same handle after removing `@` and
  lowercasing for the archive key.
- If the evidence identifies the author via @handle, preserve that exact handle
  spelling, including apparent typos.
- If no known author matches but authorship is explicit and clear, return a new
  author name and a lowercase kebab-case key.
- If authorship is uncertain, return decision="none".
- Do not invent missing identity information.

Explicit candidate: {json.dumps(candidate, ensure_ascii=False)}
Title: {json.dumps(title, ensure_ascii=False)}
Source URL: {json.dumps(source_url, ensure_ascii=False)}
Excerpt:
{excerpt[:5000]}

Known authors:
{json.dumps(known, ensure_ascii=False)}

Return ONLY JSON:
{{
  "decision": "known|new|none",
  "known_key": "existing key or null",
  "author": "canonical/display author string or null",
  "author_key": "new kebab-case key or null",
  "confidence": 0.0,
  "evidence": "brief visible evidence"
}}
"""


def resolve_author_with_llm(
    *,
    candidate: str | None,
    title: str,
    source_url: str,
    excerpt: str,
    catalog: dict[str, dict],
    runtime: VisionChainRuntime | None,
    progress_label: str | None = None,
) -> dict | None:
    if runtime is None:
        return None

    # Explicit @handle candidates must be handled deterministically by
    # resolve_explicit_author(). Refuse to fuzzy-resolve them here as a second
    # line of defense.
    if candidate and extract_first_handle(candidate):
        return None

    observed_handles = {
        handle_plain(m.group(0))
        for m in AUTHOR_HANDLE_RE.finditer(
            "\n".join(
                x for x in (
                    title,
                    source_url,
                    excerpt,
                )
                if x
            )
        )
    }

    parsed = request_text_json_chain(
        runtime,
        author_llm_prompt(
            candidate=candidate,
            title=title,
            source_url=source_url,
            excerpt=excerpt,
            catalog=catalog,
        ),
        progress_label=progress_label,
    )
    if not parsed:
        return None

    decision = str(parsed.get("decision") or "").strip().lower()
    try:
        confidence = float(parsed.get("confidence") or 0)
    except Exception:
        confidence = 0.0

    if decision == "known":
        key = normalize_author_key(str(parsed.get("known_key") or ""))
        if confidence < 0.75 or key not in catalog:
            return None
        item = catalog[key]
        item_handle_key = handle_plain(item.get("handle"))
        if (
            observed_handles
            and item_handle_key
            and item_handle_key not in observed_handles
        ):
            return None
        return {
            "key": key,
            "display": item["display"] or item["handle"] or candidate or key,
            "handle": item["handle"] or "",
            "author_value": item["handle"] or item["display"] or candidate or key,
            "method": "llm-known",
            "confidence": confidence,
        }

    if decision == "new":
        author = str(parsed.get("author") or candidate or "").strip()
        key = normalize_author_key(
            str(parsed.get("author_key") or author)
        )
        if confidence < 0.80 or not author or not key:
            return None
        handle = extract_first_handle(author)
        if handle:
            exact_handle_key = handle_plain(handle)
            if (
                observed_handles
                and exact_handle_key not in observed_handles
            ):
                return None
            if not observed_handles:
                # No visible/source @handle evidence: do not allow the model to
                # invent a handle.
                return None
        return {
            "key": handle_plain(handle) if handle else key,
            "display": author,
            "handle": norm_handle(handle) if handle else "",
            "author_value": norm_handle(handle) if handle else author,
            "method": "llm-new",
            "confidence": confidence,
        }

    return None


def resolve_explicit_author(
    candidate: str,
    *,
    title: str,
    source_url: str,
    excerpt: str,
    catalog: dict[str, dict],
    runtime: VisionChainRuntime | None,
    method_prefix: str,
) -> dict | None:
    candidate = (candidate or "").strip()
    if not candidate:
        return None

    handle = extract_first_handle(candidate)
    if handle:
        # Handles are exact identifiers. Never send them through fuzzy/LLM
        # identity resolution, even when embedded in a richer byline such as
        # "Alice (@foo)".
        key = handle_plain(handle)
        known = catalog.get(key)
        source_value = candidate
        display = (
            (known or {}).get("display")
            or (
                source_value
                if source_value != handle
                else norm_handle(handle)
            )
        )
        return {
            "key": key,
            "display": display,
            "handle": norm_handle(handle),
            "author_value": source_value,
            "method": f"{method_prefix}-exact-handle",
            "confidence": 1.0,
        }

    known = exact_known_author(candidate, catalog)
    if known:
        return {
            "key": known["key"],
            "display": known["display"] or candidate,
            "handle": known["handle"] or "",
            "author_value": candidate,
            "method": f"{method_prefix}-exact",
            "confidence": 1.0,
        }

    # Use the model only for identity resolution, not to override explicit
    # authorship evidence.
    llm = resolve_author_with_llm(
        candidate=candidate,
        title=title,
        source_url=source_url,
        excerpt=excerpt,
        catalog=catalog,
        runtime=runtime,
    )
    if llm:
        return llm

    key = normalize_author_key(candidate)
    if not key:
        return None
    return {
        "key": key,
        "display": candidate,
        "handle": "",
        "author_value": candidate,
        "method": f"{method_prefix}-normalized",
        "confidence": 0.9,
    }


def deterministic_web_author(
    meta: dict,
    body: str,
) -> str:
    explicit = first_meta_string(meta.get("author"))
    if explicit:
        return explicit

    title = first_meta_string(meta.get("title"))
    description = first_meta_string(meta.get("description"))
    source_url = (
        first_meta_string(meta.get("source"))
        or first_meta_string(meta.get("url"))
    )

    # X/Twitter source URLs provide an exact account handle.
    try:
        parsed = urlparse(source_url)
        if parsed.netloc.lower() in {
            "x.com",
            "www.x.com",
            "twitter.com",
            "www.twitter.com",
        }:
            first = parsed.path.strip("/").split("/", 1)[0]
            if first and first.lower() not in {
                "home", "explore", "search", "i", "intent"
            }:
                return norm_handle(first)
    except Exception:
        pass

    # Common Web Clipper titles: "Post by @foo on X",
    # "Thread by @foo on Thread Reader App".
    for text in (title, description):
        m = re.search(r"\b(?:post|thread)\s+by\s+(@[A-Za-z0-9_]+)", text, re.I)
        if m:
            return norm_handle(m.group(1))

    if "threadreaderapp.com" in source_url.lower():
        return (
            extract_first_handle(title)
            or extract_first_handle(description)
            or extract_first_handle(body[:5000])
        )

    return ""


def deterministic_document_author(
    *,
    source_name: str,
    body: str,
) -> str:
    excerpt = body[:6000]
    handle = extract_first_handle(excerpt)
    if not handle:
        return ""

    low = excerpt.lower()
    stem = Path(source_name).stem.lower()
    prefix = re.split(r"[_\-\s]+", stem, 1)[0]

    # ThreadReader-derived PDFs commonly retain tweet/status markers but lose
    # an explicit author field. The first visible @handle is the thread author.
    threadreader_like = (
        "thread reader app" in low
        or "threadreaderapp" in low
        or (
            "/status/" in low
            and re.search(r"\b\d+\s+tweets?\b", low) is not None
        )
        or prefix == handle_plain(handle)
    )

    return norm_handle(handle) if threadreader_like else ""


def infer_author_for_source(
    *,
    source_kind: str,
    title: str,
    source_url: str,
    source_name: str,
    meta: dict,
    body: str,
    catalog: dict[str, dict],
    runtime: VisionChainRuntime | None,
    allow_llm: bool = True,
) -> dict | None:
    author_key = first_meta_string(meta.get("author_key"))
    explicit = first_meta_string(meta.get("author"))

    if explicit and extract_first_handle(explicit):
        return resolve_explicit_author(
            explicit,
            title=title,
            source_url=source_url,
            excerpt=body[:5000],
            catalog=catalog,
            runtime=None,
            method_prefix="frontmatter",
        )

    if author_key:
        key = normalize_author_key(author_key)
        known = catalog.get(key)
        handle = extract_first_handle(explicit)
        return {
            "key": key,
            "display": (
                (known or {}).get("display")
                or explicit
                or (known or {}).get("handle")
                or key
            ),
            "handle": (
                (known or {}).get("handle")
                or (norm_handle(handle) if handle else "")
            ),
            "author_value": explicit or (norm_handle(handle) if handle else key),
            "method": "frontmatter-key",
            "confidence": 1.0,
        }

    if explicit:
        return resolve_explicit_author(
            explicit,
            title=title,
            source_url=source_url,
            excerpt=body[:5000],
            catalog=catalog,
            runtime=runtime if allow_llm else None,
            method_prefix="frontmatter",
        )

    deterministic = ""
    if source_kind == "website":
        deterministic = deterministic_web_author(meta, body)
    elif source_kind == "document":
        deterministic = deterministic_document_author(
            source_name=source_name,
            body=body,
        )

    if deterministic:
        exact_handle = extract_first_handle(deterministic)
        return resolve_explicit_author(
            deterministic,
            title=title,
            source_url=source_url,
            excerpt=body[:5000],
            catalog=catalog,
            runtime=(
                None
                if exact_handle
                else (runtime if allow_llm else None)
            ),
            method_prefix="deterministic",
        )

    if not allow_llm:
        return None

    return resolve_author_with_llm(
        candidate=None,
        title=title,
        source_url=source_url,
        excerpt=body[:5000],
        catalog=catalog,
        runtime=runtime,
    )



def extract_main_tweet_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end >= 0:
            text = text[end + 4:]

    out = []
    lines = text.strip().splitlines()
    if lines and lines[0].startswith("# Tweet by "):
        lines = lines[1:]
    for line in lines:
        if line in {"## Live tweet capture", "## Additional archived media"} or line.startswith(("> [!", "> > [!")):
            break
        if line.startswith("> >"):
            continue
        part = line.removeprefix("> ") if line != ">" else ""
        if part.startswith(("![[", "![", "[View original](", "[View source](", "💬 ")):
            continue
        out.append(part)
    return "\n".join(out).strip()


def derive_author_key(meta: dict[str, str]) -> str:
    explicit = normalize_twitter_author_key(meta.get("author_key"))
    if explicit:
        return explicit

    # Backward compatibility for x-twitter-post-embed and our old generated
    # screenshot notes.
    legacy = normalize_twitter_author_key(meta.get("author_screen_name"))
    if legacy:
        return legacy

    for key in ("tweet_url", "author_url"):
        value = twitter_key_from_url(meta.get(key))
        if value:
            return value

    author = (meta.get("author") or "").strip()
    if author.startswith("@"):
        return normalize_twitter_author_key(author)
    return ""


def derive_handle(meta: dict[str, str]) -> str:
    key = derive_author_key(meta)
    return f"@{key}" if key else ""


MONTHS = {
    m: i
    for i, m in enumerate(
        [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        ],
        1,
    )
}


def date_info(meta: dict[str, str]) -> tuple[str, str]:
    iso = meta.get("tweet_date_iso", "")
    if re.match(r"^\d{4}-\d{2}-\d{2}", iso):
        return iso[:4], iso

    raw = meta.get("tweet_date", "")
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
        r"(\d{1,2}),\s+(\d{4})"
        r"(?:\s*[°·\-]?\s*(\d{1,2}):(\d{2})\s*(AM|PM))?",
        raw,
        re.I,
    )
    if m:
        mon = MONTHS[m.group(1).title()]
        day = int(m.group(2))
        year = int(m.group(3))
        hh = mm = 0
        if m.group(4):
            hh = int(m.group(4))
            mm = int(m.group(5))
            ap = m.group(6).upper()
            if ap == "PM" and hh != 12:
                hh += 12
            if ap == "AM" and hh == 12:
                hh = 0
        key = f"{year:04d}-{mon:02d}-{day:02d}T{hh:02d}:{mm:02d}"
        return str(year), key

    # Do not treat a bare four-digit number as a year. A tweet date must
    # either have a validated ISO date or a recognizable full visible date.
    return ("unknown", "9999")



def tweet_note_url(meta: dict[str, str]) -> str:
    for key in ("tweet_url","url","source_url"):
        value=meta.get(key)
        if isinstance(value,str) and value.strip(): return value.strip()
    return ""


def tweet_note_status_id(meta: dict[str, str]) -> str | None:
    m = re.match(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/]+/(?:web/)?status/(\d+)(?:[/?#]|$)", tweet_note_url(meta), re.I)
    return m.group(1) if m else None


def tweet_note_match_timestamp(
    meta: dict[str, str],
) -> tuple[str | None, str | None]:
    """
    Return (minute, date) keys used only for conservative duplicate lookup.

    The inline tweet plugin stores display dates such as:
      Aug 15, 2026 ° 10:52 PM
    Screenshot extraction stores validated ISO values. Both normalize to the
    same local wall-clock minute when the time is available.
    """
    iso = (meta.get("tweet_date_iso") or "").strip()

    m = re.match(
        r"^(\d{4}-\d{2}-\d{2})"
        r"(?:[T ](\d{2}):(\d{2})(?::\d{2})?)?",
        iso,
    )
    if m:
        date = m.group(1)
        minute = (
            f"{date}T{m.group(2)}:{m.group(3)}"
            if m.group(2) is not None
            else None
        )
        return minute, date

    raw = (meta.get("tweet_date") or meta.get("date") or "").strip()
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
        r"(\d{1,2}),\s+(\d{4})"
        r"(?:\s*[°·\-]?\s*(\d{1,2}):(\d{2})\s*(AM|PM))?",
        raw,
        re.I,
    )
    if not m:
        return None, None

    mon = MONTHS[m.group(1).title()]
    day = int(m.group(2))
    year = int(m.group(3))
    date = f"{year:04d}-{mon:02d}-{day:02d}"

    if not m.group(4):
        return None, date

    hh = int(m.group(4))
    mm = int(m.group(5))
    ap = m.group(6).upper()

    if ap == "PM" and hh != 12:
        hh += 12
    if ap == "AM" and hh == 12:
        hh = 0

    return f"{date}T{hh:02d}:{mm:02d}", date


def tweet_record_from_note(
    root: Path,
    path: Path,
) -> dict:
    meta, _ = parse_frontmatter_rich(path)
    meta = {k:str(v) for k,v in meta.items() if not isinstance(v,(list,dict))}
    raw_handle = (
        meta.get("author_key")
        or meta.get("author_screen_name")
        or derive_handle(meta)
    )
    author, author_key = canonical_tweet_identity(
        meta.get("author"),
        raw_handle,
        author_key=meta.get("author_key"),
        author_url=meta.get("author_url"),
        tweet_url=tweet_note_url(meta),
        trust_bare_handle_like=bool(
            meta.get("author_key")
            or meta.get("author_screen_name")
        ),
    )
    handle = f"@{author_key}" if author_key else ""
    text = extract_main_tweet_text(path)
    year, sortkey = date_info(meta)
    minute, date = tweet_note_match_timestamp(meta)

    rel_with_ext = vault_rel(path, root)
    rel = path.relative_to(root).with_suffix("").as_posix()
    source_kind = (
        "screenshot"
        if meta.get("source_type") == "screenshot" or re.fullmatch(r"[0-9a-f]{64}",meta.get("ingest_fingerprint", ""))
        else (
            "plugin"
            if (
                meta.get("author")
                or meta.get("author_key")
                or meta.get("author_screen_name")
                or tweet_note_url(meta)
            )
            else "other"
        )
    )

    return {
        "path": path,
        "note_path": rel_with_ext,
        "rel": rel,
        "meta": meta,
        "author": author or handle or "Unknown",
        "author_key": author_key or "",
        "handle": handle,
        "text": text,
        "year": year,
        "sortkey": sortkey,
        "display_date": author_index_display_date({
            "meta": meta,
        }),
        "plugin": source_kind == "plugin",
        "source_kind": source_kind,
        "timestamp_minute": minute,
        "timestamp_date": date,
        "tweet_url": tweet_note_url(meta),
        "status_id": tweet_note_status_id(meta),
    }


def upsert_tweet_note_index(
    db: sqlite3.Connection,
    root: Path,
    path: Path,
    *,
    stat_result=None,
) -> dict:
    stat_result = stat_result or path.stat()
    record = tweet_record_from_note(root, path)
    meta, _ = parse_frontmatter_rich(path)
    fp = meta.get("ingest_fingerprint")
    if fp:
        db.execute("INSERT OR REPLACE INTO tweet_note_fingerprints VALUES(?,?)", (record["note_path"],fp))
    else:
        db.execute("DELETE FROM tweet_note_fingerprints WHERE note_path=?", (record["note_path"],))
    db.execute("DELETE FROM tweet_capture_refs WHERE note_path=?",(record['note_path'],))
    if record["status_id"]:
        d_capture = {"tweet_raw": root / "reference/tweets/raw"}
        chosen=False
        for name in capture_names(meta):
            if name.split('-')[1]!=record['status_id']:
                log(f"warning: ignored capture reference with different status ID: {name}")
                continue
            db.execute("INSERT OR IGNORE INTO tweet_capture_refs VALUES(?,?)",(record['note_path'],name))
            try:
                capture = register_live_capture(db,root,d_capture,name)
            except (ValueError, OSError, TypeError) as exc:
                log(f"warning: cannot register capture {name}: {exc}")
                continue
            if not chosen and capture and record["source_kind"] == "plugin" and capture["text"]:
                record["text"] = capture["text"]
                chosen=True
    db.execute(
        """INSERT INTO tweet_note_index(
               note_path,mtime_ns,size_bytes,source_kind,author,author_key,handle,
               timestamp_minute,timestamp_date,year,sortkey,display_date,
               tweet_url,status_id,text,indexed_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(note_path) DO UPDATE SET
               mtime_ns=excluded.mtime_ns,
               size_bytes=excluded.size_bytes,
               source_kind=excluded.source_kind,
               author=excluded.author,
               author_key=excluded.author_key,
               handle=excluded.handle,
               timestamp_minute=excluded.timestamp_minute,
               timestamp_date=excluded.timestamp_date,
               year=excluded.year,
               sortkey=excluded.sortkey,
               display_date=excluded.display_date,
               tweet_url=excluded.tweet_url,
               status_id=excluded.status_id,
               text=excluded.text,
               indexed_at=excluded.indexed_at""",
        (
            record["note_path"],
            int(stat_result.st_mtime_ns),
            int(stat_result.st_size),
            record["source_kind"],
            record["author"],
            record.get("author_key") or None,
            norm_handle(record["handle"]) or None,
            record["timestamp_minute"],
            record["timestamp_date"],
            record["year"],
            record["sortkey"],
            record["display_date"],
            record["tweet_url"] or None,
            record["status_id"],
            record["text"],
            now_iso(),
        ),
    )
    return record


def sync_tweet_note_index(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    *,
    quiet: bool = False,
) -> dict:
    """
    Cheap per-run synchronization.

    Every invocation stats tweet notes once, but only opens/parses new or
    changed Markdown files. Deleted notes are removed from the index.
    """
    existing = {
        r["note_path"]: r
        for r in db.execute(
            "SELECT note_path,mtime_ns,size_bytes FROM tweet_note_index"
        ).fetchall()
    }

    seen = set()
    scanned = changed = unchanged = deleted = invalidated = 0
    # One-time index upgrade: read Markdown only, never enumerate raw storage.
    first_registry = not db.execute("SELECT 1 FROM tweet_registry_meta WHERE key='v1'").fetchone()
    with db:
        for path in sorted(d["tweet_posts"].rglob("*.md")):
            try:
                st = path.stat()
            except FileNotFoundError:
                continue

            scanned += 1
            note_path = vault_rel(path, root)
            seen.add(note_path)
            old = existing.get(note_path)

            if (
                old
                and not first_registry
                and int(old["mtime_ns"]) == int(st.st_mtime_ns)
                and int(old["size_bytes"]) == int(st.st_size)
            ):
                unchanged += 1
                continue

            upsert_tweet_note_index(
                db,
                root,
                path,
                stat_result=st,
            )
            changed += 1

        stale = set(existing) - seen
        if stale:
            db.executemany(
                "DELETE FROM tweet_note_index WHERE note_path=?",
                [(p,) for p in stale],
            )
            deleted = len(stale)

        # If a plugin note that previously suppressed a screenshot disappeared,
        # make that screenshot retryable on the same run. Raw screenshot files
        # remain untouched.
        bad = db.execute(
            """SELECT d.screenshot_sha256
                 FROM tweet_screenshot_duplicates d
                 LEFT JOIN tweet_note_index n
                   ON n.note_path=d.note_path
                WHERE n.note_path IS NULL
                   OR (n.source_kind<>'plugin' AND COALESCE(n.status_id,'')='')"""
        ).fetchall()

        if bad:
            hashes = [r["screenshot_sha256"] for r in bad]
            db.executemany(
                "DELETE FROM tweet_screenshot_duplicates "
                "WHERE screenshot_sha256=?",
                [(h,) for h in hashes],
            )
            db.executemany(
                """UPDATE ingest_files
                      SET processed_at=NULL,
                          source_id=NULL
                    WHERE kind='tweet_screenshot'
                      AND sha256=?""",
                [(h,) for h in hashes],
            )
            invalidated = len(hashes)
        db.execute("DELETE FROM tweet_note_fingerprints WHERE note_path NOT IN (SELECT note_path FROM tweet_note_index)")
        db.execute("DELETE FROM tweet_capture_refs WHERE note_path NOT IN (SELECT note_path FROM tweet_note_index)")
        # iCloud may deliver the note before its JSON. Retry only the known
        # unresolved locators, not a crawl or rehash of the raw directory.
        pending = db.execute("""SELECT DISTINCT r.note_path,r.name FROM tweet_capture_refs r
          LEFT JOIN tweet_live_captures c ON c.source_path='reference/tweets/raw/'||r.name
          WHERE c.sha256 IS NULL""").fetchall()
        retry_paths=set()
        for ref in pending:
            if capture_location(d,ref['name']): retry_paths.add(ref['note_path'])
        for rel in retry_paths:
            path=safe_tweet_note(root,d,rel)
            if path and path.is_file():
                upsert_tweet_note_index(db,root,path)
                changed += 1
        # A manually deleted linked note reopens the corresponding screenshot,
        # consistent with the legacy single-match behavior. Explicit remove
        # deletes the links itself and retains the successful source ledger.
        bad_links=db.execute("SELECT DISTINCT screenshot_sha256 FROM tweet_source_links WHERE note_path NOT IN (SELECT note_path FROM tweet_note_index)").fetchall()
        if bad_links:
            db.executemany("UPDATE ingest_files SET processed_at=NULL,source_id=NULL WHERE kind='tweet_screenshot' AND sha256=?",[(r[0],) for r in bad_links])
            db.execute("DELETE FROM tweet_source_links WHERE note_path NOT IN (SELECT note_path FROM tweet_note_index)")
            invalidated += len(bad_links)
        if changed or deleted or invalidated or first_registry:
            changed += reconcile_tweet_notes(db,root,d,previous_paths=existing)
        db.execute("INSERT OR REPLACE INTO tweet_registry_meta VALUES('v1','1')")

    result = {
        "scanned": scanned,
        "changed": changed,
        "unchanged": unchanged,
        "deleted": deleted,
        "invalidated": invalidated,
    }

    if not quiet and (changed or deleted or invalidated):
        log(
            "tweet note index: "
            f"{scanned} files checked, "
            f"{changed} parsed, "
            f"{deleted} removed"
            + (
                f", {invalidated} duplicate mappings reopened"
                if invalidated else ""
            )
        )

    return result


def indexed_tweet_records(
    db: sqlite3.Connection,
) -> list[dict]:
    records = []
    rows = db.execute(
        """SELECT *
             FROM tweet_note_index
            WHERE source_kind IN ('plugin','screenshot')
              AND note_path NOT IN (SELECT alias_path FROM tweet_aliases)
            ORDER BY note_path"""
    ).fetchall()

    for r in rows:
        meta = {
            "tweet_url": r["tweet_url"] or "",
            "tweet_date_iso": (
                r["timestamp_minute"]
                or r["timestamp_date"]
                or ""
            ),
        }
        records.append({
            "path": None,
            "note_path": r["note_path"],
            "rel": Path(r["note_path"]).with_suffix("").as_posix(),
            "meta": meta,
            "author": r["author"] or r["handle"] or "Unknown",
            "author_key": (
                r["author_key"]
                or normalize_twitter_author_key(r["handle"])
                or ""
            ),
            "handle": (
                f"@{r['author_key']}"
                if r["author_key"]
                else (r["handle"] or "")
            ),
            "text": r["text"] or "",
            "year": r["year"] or "unknown",
            "sortkey": r["sortkey"] or "9999",
            "display_date": r["display_date"] or "Unknown date",
            "plugin": r["source_kind"] == "plugin",
        })

    return records


def screenshot_match_keys(
    t: dict,
) -> tuple[str, str | None, str | None]:
    handle = (
        normalize_twitter_author_key(t.get("author_key"))
        or normalize_twitter_author_key(t.get("handle"))
    )
    ts = validated_screenshot_timestamp(
        t.get("timestamp"),
        t.get("timestamp_raw"),
    )
    if not handle or not ts:
        return handle, None, None

    date = ts[:10]
    minute = ts[:16] if len(ts) >= 16 else None
    return handle, minute, date


def tweet_duplicate_text(s: str | None) -> str:
    s = norm_text(s)
    # URLs are often represented differently between screenshots and API
    # notes. Keep the surrounding tweet text as the comparison signal.
    s = re.sub(r"https?://\S+", " <url> ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def find_plugin_tweet_duplicate(db, t):
    handle, minute, date = screenshot_match_keys(t)
    candidate = dict(author_key=handle,timestamp_minute=minute,timestamp_date=date,text=t.get('text'),status_id=None)
    # Match the same canonical identity logic regardless of capture order.
    rows = [dict(r) for r in db.execute("SELECT * FROM tweet_note_index WHERE author_key=? AND timestamp_date=? AND source_kind IN ('plugin','screenshot') AND note_path NOT IN (SELECT alias_path FROM tweet_aliases)",(handle,date))] if handle and date else []
    row,score=unique_tweet_match(candidate,rows)
    if not row or not (row.get('status_id') or row['source_kind']=='plugin'):
        return None
    return dict(note_path=row['note_path'],similarity=score,reason='same handle + absolute timestamp + text')


def parsed_plugin_duplicate(
    db: sqlite3.Connection,
    parsed: dict,
) -> dict | None:
    tweets = [
        t for t in (parsed.get("tweets") or [])
        if isinstance(t, dict)
    ]
    if len(tweets) != 1:
        return None
    return find_plugin_tweet_duplicate(db, tweets[0])


def record_screenshot_duplicate(
    db: sqlite3.Connection,
    *,
    digest: str,
    duplicate: dict,
) -> None:
    db.execute(
        """INSERT INTO tweet_screenshot_duplicates(
               screenshot_sha256,note_path,match_reason,similarity,matched_at
           ) VALUES(?,?,?,?,?)
           ON CONFLICT(screenshot_sha256) DO UPDATE SET
               note_path=excluded.note_path,
               match_reason=excluded.match_reason,
               similarity=excluded.similarity,
               matched_at=excluded.matched_at""",
        (
            digest,
            duplicate["note_path"],
            duplicate["reason"],
            float(duplicate["similarity"]),
            now_iso(),
        ),
    )



def collect_tweet_notes(root: Path, d: dict[str, Path]):
    records = []
    for p in sorted(d["tweet_posts"].rglob("*.md")):
        meta = parse_frontmatter(p)
        if not meta.get("author") and not meta.get("tweet_url"):
            continue

        handle = derive_handle(meta)
        text = extract_main_tweet_text(p)
        year, sortkey = date_info(meta)
        rel = p.relative_to(root).with_suffix("").as_posix()

        records.append({
            "path": p,
            "rel": rel,
            "meta": meta,
            "author": meta.get("author") or handle or "Unknown",
            "handle": handle,
            "text": text,
            "year": year,
            "sortkey": sortkey,
            "plugin": meta.get("source_type") != "screenshot",
        })
    return records


def dedup_index_records(records):
    # DB-backed records have already been reconciled. Only exact status IDs
    # can be deduplicated here, never fuzzy text across dates/known IDs.
    result=[]; seen=set()
    for r in records:
        status=tweet_note_status_id(r.get('meta') or {})
        if status and status in seen:
            continue
        if status: seen.add(status)
        result.append(r)
    return result


def tweet_record_matches_author(record: dict, query: str | None) -> bool:
    if not query:
        return True

    q = query.strip().lower()
    if not q:
        return True

    handle = norm_handle(record.get("handle"))
    author = (record.get("author") or "").strip().lower()

    # @handle means exact handle match. Bare text can match either an exact
    # handle or a display-name substring.
    if q.startswith("@"):
        return handle == norm_handle(q)

    return (
        handle_plain(handle) == q.lstrip("@")
        or q in author
    )


def refresh_tweet_catalog(
    db: sqlite3.Connection,
    records: list[dict],
) -> None:
    """
    Persist the already-deduplicated unified tweet corpus for fast reporting.
    """
    rows = []
    for r in records:
        meta = r.get("meta") or {}
        rows.append((
            r["rel"],
            r.get("author") or "Unknown",
            (
                normalize_twitter_author_key(r.get("author_key"))
                or normalize_twitter_author_key(r.get("handle"))
                or None
            ),
            norm_handle(r.get("handle")) or None,
            r.get("year") or "unknown",
            author_index_display_date(r),
            "plugin" if r.get("plugin") else "screenshot",
            meta.get("tweet_url") or None,
            r.get("text") or "",
        ))

    with db:
        db.execute("DELETE FROM tweet_catalog")
        db.executemany(
            """INSERT INTO tweet_catalog(
                   note_path,author,author_key,handle,year,display_date,
                   source_kind,tweet_url,text
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            rows,
        )


def tweet_catalog_count(db: sqlite3.Connection) -> int:
    return db.execute(
        "SELECT COUNT(*) AS n FROM tweet_catalog"
    ).fetchone()["n"]


def tweet_catalog_filter_sql(author: str | None):
    if not author:
        return "", []

    q = author.strip().lower()
    if not q:
        return "", []

    if q.startswith("@"):
        return "WHERE lower(handle)=?", [norm_handle(q).lower()]

    bare = q.lstrip("@")
    return (
        "WHERE lower(replace(COALESCE(handle,''),'@',''))=? "
        "OR lower(COALESCE(author,'')) LIKE ?",
        [bare, f"%{q}%"],
    )


def unique_tweet_records(
    root: Path,
    d: dict[str, Path],
    author: str | None = None,
):
    records = dedup_index_records(collect_tweet_notes(root, d))
    if author:
        records = [
            r for r in records
            if tweet_record_matches_author(r, author)
        ]
    return records


def print_tweet_count(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    author: str | None = None,
) -> None:
    """
    Fast reporting from the persisted deduplicated tweet catalog.

    On the first run after upgrading an old DB, initialize the catalog once
    from existing notes. Thereafter this command is SQLite-only.
    """
    catalog_n = tweet_catalog_count(db)

    if (catalog_n == 0 or not db.execute("SELECT 1 FROM tweet_registry_meta WHERE key='v1'").fetchone()) and any(d["tweet_posts"].rglob("*.md")):
        log(
            "initializing SQLite tweet catalog from existing notes "
            "(one-time scan)..."
        )
        sync_tweet_note_index(db, root, d)
        records = dedup_index_records(indexed_tweet_records(db))
        refresh_tweet_catalog(db, records)

    where_sql, params = tweet_catalog_filter_sql(author)

    totals = db.execute(
        f"""SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN source_kind='plugin'
                                  THEN 1 ELSE 0 END),0) AS plugin,
                COALESCE(SUM(CASE WHEN source_kind='screenshot'
                                  THEN 1 ELSE 0 END),0) AS screenshot
            FROM tweet_catalog
            {where_sql}""",
        params,
    ).fetchone()

    label = f" for {author}" if author else ""
    print(f"{totals['total']} unique tweets{label}")
    print(f"  plugin/API-derived: {totals['plugin']}")
    print(f"  screenshot-derived: {totals['screenshot']}")

    groups = db.execute(
        f"""SELECT
                CASE
                    WHEN COALESCE(author_key,'') <> ''
                    THEN lower(author_key)
                    ELSE 'name:' || lower(COALESCE(author,'Unknown'))
                END AS author_key,
                MAX(COALESCE(NULLIF(author,''),'Unknown')) AS author,
                MAX(COALESCE(handle,'')) AS handle,
                COUNT(*) AS n,
                SUM(CASE WHEN source_kind='plugin' THEN 1 ELSE 0 END)
                    AS plugin,
                SUM(CASE WHEN source_kind='screenshot' THEN 1 ELSE 0 END)
                    AS screenshot
            FROM tweet_catalog
            {where_sql}
            GROUP BY author_key
            ORDER BY n DESC, author_key ASC""",
        params,
    ).fetchall()

    if groups:
        print("")
        print("By author:")
        for g in groups:
            handle = g["handle"] or ""
            display = g["author"] or "Unknown"
            if handle:
                out_label = (
                    f"{display} ({handle})"
                    if display != "Unknown"
                    else handle
                )
            else:
                out_label = display
            print(
                f"  {g['n']:>4}  {out_label} "
                f"[plugin={g['plugin'] or 0}, "
                f"screenshot={g['screenshot'] or 0}]"
            )



def audit_split_screenshot_tweets(
    db: sqlite3.Connection,
) -> int:
    rows = db.execute(
        """SELECT screenshot_sha256, COUNT(DISTINCT fingerprint) AS n
           FROM tweet_sources
           GROUP BY screenshot_sha256
           HAVING COUNT(DISTINCT fingerprint) > 1
           ORDER BY n DESC, screenshot_sha256"""
    ).fetchall()

    if not rows:
        print("no screenshots currently map to multiple canonical tweet records")
        return 0

    print(
        f"{len(rows)} screenshots currently map to multiple canonical "
        "tweet records:"
    )
    for row in rows:
        sha = row["screenshot_sha256"]
        tweets = db.execute(
            """SELECT t.author,t.author_key,t.handle,t.timestamp_iso,t.timestamp_raw,t.text
               FROM tweet_sources s
               JOIN tweets t ON t.fingerprint=s.fingerprint
               WHERE s.screenshot_sha256=?
               ORDER BY t.timestamp_iso,t.first_seen_at""",
            (sha,),
        ).fetchall()

        print(f"- {sha[:12]}… : {row['n']} canonical tweets")
        for t in tweets:
            who = (
                t["author"]
                or (
                    f"@{t['author_key']}"
                    if t["author_key"]
                    else t["handle"]
                )
                or "Unknown"
            )
            date = t["timestamp_iso"] or t["timestamp_raw"] or "undated"
            text = re.sub(r"\\s+", " ", t["text"] or "").strip()
            if len(text) > 90:
                text = text[:87] + "..."
            print(f"    {who} — {date}: {text}")

    return len(rows)


def audit_tweet_dates(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
) -> int:
    """
    Report screenshot-derived DB timestamps lacking visible matching-year
    evidence, plus generated screenshot notes whose assigned year would now be
    considered unsupported.
    """
    problems = []

    rows = db.execute(
        """SELECT t.fingerprint,t.author,t.author_key,t.handle,t.timestamp_iso,t.timestamp_raw,
                  s.source_path
           FROM tweets t
           LEFT JOIN tweet_sources s ON s.fingerprint=t.fingerprint
           WHERE t.timestamp_iso IS NOT NULL
           ORDER BY t.timestamp_iso,t.handle"""
    ).fetchall()

    seen = set()
    for r in rows:
        key = (r["fingerprint"], r["source_path"])
        if key in seen:
            continue
        seen.add(key)

        iso = r["timestamp_iso"]
        raw = r["timestamp_raw"] or ""
        year = iso[:4] if iso else ""

        if year and year not in raw:
            problems.append({
                "author": r["author"] or r["handle"] or "Unknown",
                "iso": iso,
                "raw": raw or "(none)",
                "source": r["source_path"] or "(unknown source)",
                "reason": "ISO year is not present in visible timestamp text",
            })

    if not problems:
        print("no suspicious screenshot-derived tweet dates found")
        return 0

    print(f"{len(problems)} suspicious screenshot-derived tweet dates:")
    for p in problems:
        print(
            f"- {p['author']}: iso={p['iso']!r}, "
            f"visible={p['raw']!r}"
        )
        print(f"  source: {p['source']}")
        print(f"  reason: {p['reason']}")

    return len(problems)


def author_index_display_date(item: dict) -> str:
    if item.get("display_date"):
        return item["display_date"]

    meta = item.get("meta") or {}
    iso = (meta.get("tweet_date_iso") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", iso):
        # Date is the useful browsing datum; avoid exposing synthetic seconds.
        return iso[:10]

    raw = (meta.get("tweet_date") or "").strip()
    if raw:
        return raw

    return "Unknown date"



def obsidian_embed_path_safe(rel_no_ext: str) -> bool:
    return not (
        "|" in rel_no_ext
        or any(ord(ch) < 32 for ch in rel_no_ext)
    )


def strip_markdown_frontmatter(text: str) -> str:
    """Return Markdown body text without leading YAML frontmatter."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 4)
    if end < 0:
        return text
    return text[end + 4:].lstrip("\r\n")


def render_tweet_index_item(
    root: Path,
    item: dict,
) -> str:
    """Materialize a canonical tweet note body into a generated year view.

    Yearly tweet views are corpus projections for navigation/machine reading.
    They intentionally duplicate the canonical post body so consumers reading
    the aggregate Markdown do not need to resolve Obsidian transclusions. The
    canonical note remains authoritative and is never modified here.
    """
    note_path = (item.get("note_path") or "").strip()
    if note_path:
        path = root / note_path
        try:
            body = strip_markdown_frontmatter(
                path.read_text(encoding="utf-8", errors="replace")
            ).strip()
        except OSError:
            body = ""
        if body:
            return body

    # Defensive fallback for a stale/missing note path. Normally the tweet
    # note index is synchronized immediately before rebuilding these views.
    author = (item.get("author") or item.get("handle") or "Unknown").strip()
    handle = norm_handle(item.get("handle"))
    text = (item.get("text") or "").strip()

    header = author
    if handle and handle.lower() not in author.lower():
        header += f" ({handle})"

    lines = [f"> [!quote] {header}"]
    if text:
        for line in text.splitlines():
            lines.append(f"> {line}" if line else ">")
    else:
        lines.append("> *(Tweet text unavailable in index.)*")

    if note_path:
        safe_display = note_path.replace("\r", " ").replace("\n", " ↵ ")
        lines += [">", f"> Source note unavailable: `{safe_display}`"]

    return "\n".join(lines)



def rebuild_tweet_index(root: Path, d: dict[str, Path], db: sqlite3.Connection) -> int:
    # Screenshot ingestion can change sources without touching a note.
    with db:
        reconcile_tweet_notes(db,root,d,previous_paths=[r['note_path'] for r in active_tweet_rows(db)])
    records = dedup_index_records(indexed_tweet_records(db))
    refresh_tweet_catalog(db, records)

    # Do not delete/recreate the whole author tree. On cloud-backed vaults
    # (notably iCloud/File Provider) that churn can create conflict-suffixed
    # sibling directories such as "cirnosad 3". Update generated pages in
    # place instead.
    d["tweet_authors"].mkdir(parents=True, exist_ok=True)

    groups = {}
    for r in records:
        handle = r["handle"] or "@unknown"
        groups.setdefault((handle, r["year"]), []).append(r)

    desired = set()

    for (handle, year), items in groups.items():
        items.sort(key=lambda x: (x["sortkey"], x["rel"]))
        authors = [x["author"] for x in items if x["author"] != "Unknown"]
        author = max(set(authors), key=authors.count) if authors else "Unknown"
        hplain = handle_plain(handle) or "unknown"

        out = d["tweet_authors"] / hplain / f"{year}.md"
        desired.add(out.resolve())

        fields = [
            ("author", author),
            (
                "author_key",
                hplain if hplain != "unknown" else None,
            ),
            (
                "author_url",
                f"https://x.com/{hplain}" if hplain != "unknown" else None,
            ),
            ("year", year),
            ("generated_by", "ingest-source"),
        ]

        title = f"# Tweets by {author}"
        if handle != "@unknown":
            title += f" ({handle})"
        title += f" — {year}" if year != "unknown" else " — unknown date"

        lines = [
            frontmatter(fields),
            title,
            "",
            "<!-- Generated from reference/tweets/posts/. Do not hand-edit. -->",
            "",
        ]

        for item in items:
            lines += [
                f"**Date:** {author_index_display_date(item)}",
                "",
                render_tweet_index_item(root, item),
                "",
            ]
            evidence = db.execute("SELECT source_kind,source_path FROM tweet_evidence WHERE note_path=? ORDER BY source_kind,source_path", (item['note_path'],)).fetchall()
            if evidence:
                lines += ["**Archived sources:** " + " · ".join(f"[[{r['source_path']}]]" for r in evidence), ""]

        rendered="\n".join(lines).rstrip()+"\n"
        if not out.is_file() or out.read_text(encoding='utf-8',errors='replace')!=rendered:
            atomic_write(out,rendered)

    # Remove stale files only when they are clearly ours. Never remove
    # arbitrary user-created files from the generated namespace.
    for path in sorted(d["tweet_authors"].rglob("*.md")):
        if path.resolve() in desired:
            continue
        meta = parse_frontmatter(path)
        if meta.get("generated_by") == "ingest-source":
            path.unlink()

    # Safe cleanup: rmdir only genuinely empty directories. This also removes
    # empty iCloud conflict siblings left by older whole-tree rebuilds, while
    # making it impossible to delete any file content.
    dirs = sorted(
        (p for p in d["tweet_authors"].rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for directory in dirs:
        try:
            directory.rmdir()
        except OSError:
            pass

    return len(groups)



def discover_images(paths: list[Path]) -> list[Path]:
    out = []
    for p in paths:
        p = p.expanduser()
        if not p.exists():
            die(f"not found: {p}")
        if p.is_dir():
            out += [
                x
                for x in p.rglob("*")
                if x.is_file() and x.suffix.lower() in IMAGE_EXTS
            ]
        elif p.suffix.lower() in IMAGE_EXTS:
            out.append(p)

    return sorted(set(x.resolve() for x in out), key=lambda x: str(x).lower())


def remove_generated_screenshot_note_for_fp(
    posts_dir: Path,
    fp: str,
) -> bool:
    """
    Delete only an ingest-source-generated screenshot note for this fingerprint.
    Plugin/API notes are never candidates.
    """
    p = screenshot_note_by_fp(posts_dir, fp)
    if not p or not p.exists():
        return False

    meta = parse_frontmatter(p)
    if meta.get("source_type") != "screenshot":
        return False
    if meta.get("ingest_fingerprint") != fp:
        return False
    if meta.get("tweet_live_body") or meta.get("tweet_canonical") or meta.get("tweet_url"):
        return False

    p.unlink()
    return True


def replace_tweets_for_screenshot(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    *,
    digest: str,
    source_path: str,
    parsed: dict,
) -> dict:
    """
    Atomically replace canonical tweet state derived from one screenshot.

    Existing state is changed only after a successful parse has been obtained.
    Tweets still referenced by another screenshot are preserved.
    """
    old_rows = db.execute(
        "SELECT DISTINCT fingerprint FROM tweet_sources "
        "WHERE screenshot_sha256=?",
        (digest,),
    ).fetchall()
    old_fps = {r["fingerprint"] for r in old_rows}
    # Reindex cannot invalidate an established mixed-source canonical note.
    for fp in old_fps:
        p = screenshot_note_by_fp(d['tweet_posts'],fp)
        if p and parse_frontmatter(p).get('tweet_url'):
            log('retaining mixed-source screenshot mapping during reindex: '+str(p.name))
            return {'old_fps':old_fps,'new_fps':old_fps,'stale_fps':set(),'removed_notes':0}

    with db:
        db.execute(
            "DELETE FROM tweet_sources WHERE screenshot_sha256=?",
            (digest,),
        )

        orphan_candidates = set()
        for fp in old_fps:
            still_used = db.execute(
                "SELECT 1 FROM tweet_sources WHERE fingerprint=? LIMIT 1",
                (fp,),
            ).fetchone()
            if not still_used:
                db.execute(
                    "DELETE FROM tweets WHERE fingerprint=?",
                    (fp,),
                )
                orphan_candidates.add(fp)

        new_fps = set()
        for t in parsed.get("tweets") or []:
            fp = add_tweet(db, t, digest, source_path,allow_live_match=not old_fps)
            if fp:
                new_fps.add(fp)

    # Delete stale generated Markdown only for fingerprints that disappeared
    # completely. If the same fingerprint was re-created, rendering below will
    # overwrite the existing note in place.
    removed_notes = 0
    stale_fps = set()
    for fp in orphan_candidates:
        exists = db.execute(
            "SELECT 1 FROM tweets WHERE fingerprint=? LIMIT 1",
            (fp,),
        ).fetchone()
        if exists:
            continue
        stale_fps.add(fp)
        if remove_generated_screenshot_note_for_fp(d["tweet_posts"], fp):
            removed_notes += 1

    return {
        "old_fps": old_fps,
        "new_fps": new_fps,
        "stale_fps": stale_fps,
        "removed_notes": removed_notes,
    }


def reindex_raw_tweets(
    root: Path,
    d: dict[str, Path],
    db: sqlite3.Connection,
    vision_chain: list[dict],
    *,
    paths: list[str] | None = None,
    force: bool = False,
    retry_failed: bool = False,
) -> tuple[int, int, int, int, list[dict]]:
    """
    Reparse tweet screenshots and atomically replace only the state derived
    from those screenshots.

    With no explicit paths, scan reference/tweets/raw/ and resume the current
    parser/model migration. With explicit paths, always reparse those selected
    screenshots even if already current.

    Existing indexed state for an individual screenshot is retained until its
    replacement parse succeeds.
    """
    sync_tweet_note_index(db, root, d)

    selected = [Path(p).expanduser() for p in paths] if paths else [d["tweet_raw"]]
    images = discover_images(selected)
    if not images:
        if paths:
            print("no tweet screenshots found at the supplied path(s)")
        else:
            print("no tweet screenshots found in reference/tweets/raw/")
        return 0, 0, 0, 0, []

    targeted = bool(paths)

    processed = 0
    plugin_duplicates = 0
    skipped_duplicate_bytes = 0
    skipped_current = 0
    skipped_blocked = 0
    failures = []
    seen_digests = set()
    total = len(images)
    chain_runtime = VisionChainRuntime(vision_chain)
    vision_label = chain_runtime.chain_label()
    processor = (
        f"tweet-vision:{vision_label}:"
        f"{PROCESSOR_VERSIONS['tweet_vision']}"
    )

    for i, src in enumerate(images, 1):
        label = progress_label(i, total)
        # Files are already in canonical raw, but use import_raw so hashing and
        # path normalization stay identical to normal ingestion.
        raw, digest = import_raw(src, d["tweet_raw"])
        if db.execute("""SELECT 1 FROM tweet_source_links WHERE screenshot_sha256=?
          UNION SELECT 1 FROM tweet_sources s JOIN tweet_note_fingerprints f ON f.fingerprint=s.fingerprint
          JOIN tweet_note_index n ON n.note_path=f.note_path WHERE s.screenshot_sha256=? AND n.status_id IS NOT NULL LIMIT 1""",(digest,digest)).fetchone():
            log(f"{label} SKIP {src.name}: established mixed-source mapping retained")
            skipped_current+=1
            continue
        rel = vault_rel(raw, root)

        if digest in seen_digests:
            skipped_duplicate_bytes += 1
            log(f"{label} SKIP duplicate bytes: {src.name}")
            continue
        seen_digests.add(digest)

        existing = ledger_get(db, "tweet_screenshot", digest)

        if tweet_failure_blocked(
            existing,
            processor=processor,
            retry_failed=retry_failed,
        ):
            skipped_blocked += 1
            log(
                f"{label} BLOCKED {src.name}: "
                f"{int(existing['failure_count'] or 0)} full-chain content failure; "
                "use --retry-failed to override"
            )
            continue

        if (
            not (force or targeted)
            and existing
            and existing["processed_at"] is not None
            and existing["error"] is None
            and existing["processor"] == processor
        ):
            skipped_current += 1
            log(f"{label} SKIP already reindexed: {src.name}")
            continue

        log(f"{label} REINDEX {src.name}")
        try:
            parsed = parse_tweet_image(
                raw,
                chain_runtime.ordered_chain(),
                None,
                progress_label=f"{label} {src.name}:",
                on_failover=chain_runtime.mark_unavailable,
                content_failure_counts=chain_runtime.full_chain_available(),
            )
        except (VisionJSONError, VisionRequestError) as e:
            failure_path = d["tweet_cache"] / f"{digest}.error.json"
            save_vision_failure(
                failure_path,
                digest=digest,
                source=rel,
                model=vision_label,
                error=e,
            )

            # Record the failed attempt, but intentionally do NOT remove the
            # existing tweet/tweet_sources state for this screenshot.
            failure_class, count_toward_limit = tweet_failure_class(e)
            strike_count = ledger_failure(
                db,
                kind="tweet_screenshot",
                digest=digest,
                raw_path=rel,
                original_path=str(src),
                processor=processor,
                error=f"reindex failed; previous indexed state preserved: {e}",
                failure_class=failure_class,
                count_toward_limit=count_toward_limit,
            )
            details_rel = vault_rel(failure_path, root)
            failures.append({
                "name": src.name,
                "reason": concise_vision_failure(e),
                "details": details_rel,
                "failure_class": failure_class,
            })
            log(
                f"{label} FAILED {src.name}: "
                f"{concise_vision_failure(e)} "
                "(previous indexed state preserved)"
            )
            continue

        # Persist the successful parse first. This is diagnostic/cache state,
        # not the source of truth.
        (d["tweet_cache"] / f"{digest}.error.json").unlink(missing_ok=True)
        atomic_write(
            d["tweet_cache"] / f"{digest}.json",
            json.dumps(
                {
                    "sha256": digest,
                    "raw_path": rel,
                    "model": vision_label,
                    "parsed_at": now_iso(),
                    "reindexed": True,
                    "result": parsed,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
        )

        duplicate = parsed_plugin_duplicate(db, parsed)
        # Existing screenshot-owned state must keep its durable note path.
        # Reconcile after rendering rather than removing an established note.
        if db.execute("SELECT 1 FROM tweet_sources WHERE screenshot_sha256=?", (digest,)).fetchone():
            duplicate = None

        if duplicate:
            # If this screenshot previously owned generated tweet state,
            # atomically remove only that screenshot-derived state. The plugin
            # note is never modified or owned by this screenshot.
            replace_tweets_for_screenshot(
                db,
                root,
                d,
                digest=digest,
                source_path=rel,
                parsed={"tweets": []},
            )
            with db:
                record_screenshot_duplicate(
                    db,
                    digest=digest,
                    duplicate=duplicate,
                )

            ledger_success(
                db,
                kind="tweet_screenshot",
                digest=digest,
                raw_path=rel,
                original_path=str(src),
                processor=processor,
                source_id=f"duplicate:{duplicate['note_path']}",
            )
            with db:
                db.execute(
                    "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                    "WHERE kind='tweet_screenshot' AND sha256=?",
                    (
                        "vault",
                        raw.relative_to(d["tweet_raw"]).as_posix(),
                        digest,
                    ),
                )
            plugin_duplicates += 1
            processed += 1
            log(
                f"{label} DUPLICATE {src.name} -> "
                f"{duplicate['note_path']} "
                f"({duplicate['similarity']:.3f})"
            )
            continue

        with db:
            db.execute(
                "DELETE FROM tweet_screenshot_duplicates "
                "WHERE screenshot_sha256=?",
                (digest,),
            )

        # Only now replace prior DB/Markdown state associated with this exact
        # screenshot hash.
        replace_tweets_for_screenshot(
            db,
            root,
            d,
            digest=digest,
            source_path=rel,
            parsed=parsed,
        )

        ledger_success(
            db,
            kind="tweet_screenshot",
            digest=digest,
            raw_path=rel,
            original_path=str(src),
            processor=processor,
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                "WHERE kind='tweet_screenshot' AND sha256=?",
                (
                    "vault",
                    raw.relative_to(d["tweet_raw"]).as_posix(),
                    digest,
                ),
            )
        processed += 1
        log(f"{label} OK {src.name}")

    # Regenerate screenshot notes and unified author/year indexes from the
    # resulting canonical state. Plugin notes remain untouched.
    render_screenshot_notes(db, root, d)
    rebuild_tweet_index(root, d, db)

    return (
        processed,
        plugin_duplicates,
        skipped_duplicate_bytes,
        skipped_current,
        skipped_blocked,
        failures,
    )


def tweets_command(argv, root, d, db, *, refresh_views=True):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} tweets")
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--model")
    add_tag_arguments(ap)
    ap.add_argument(
        "--count",
        action="store_true",
        help="count unique canonical tweet notes (plugin + screenshot)",
    )
    ap.add_argument(
        "--author",
        help="filter --count by @handle or display-name text",
    )
    ap.add_argument(
        "--audit-dates",
        action="store_true",
        help="report screenshot dates lacking visible matching-year evidence",
    )
    ap.add_argument(
        "--audit-splits",
        action="store_true",
        help="report screenshots that currently map to multiple canonical tweets",
    )
    ap.add_argument("--status", action="store_true")
    ap.add_argument(
        "--reindex",
        action="store_true",
        help=(
            "reparse supplied screenshot path(s), or with no paths resume "
            "reindexing reference/tweets/raw/ with the current parser/model"
        ),
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="with --reindex, reparse even already-current successful screenshots",
    )
    ap.add_argument(
        "--retry-failed",
        action="store_true",
        help=(
            "retry tweet screenshots blocked after one complete configured "
            "model-chain content failure"
        ),
    )
    ap.add_argument(
        "--rebuild",
        action="store_true",
        help="regenerate screenshot tweet notes and unified indexes from local state",
    )
    ap.add_argument(
        "--index",
        action="store_true",
        help="refresh unified author/year pages from reference/tweets/posts/",
    )
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.paths, primary_roots=[d["tweet_raw"]]
    )
    explicit_tags = parse_cli_tags(args.tags)

    if args.author and not args.count:
        die("--author currently applies to `tweets --count`")

    if args.force and not args.reindex:
        die("--force is only valid with --reindex")

    if args.count:
        print_tweet_count(db, root, d, args.author)
        return

    if args.audit_dates:
        audit_tweet_dates(db, root, d)
        return

    if args.audit_splits:
        audit_split_screenshot_tweets(db)
        return

    if args.status:
        status_chain = get_vision_chain(d, args.model)
        status_processor = (
            f"tweet-vision:{vision_chain_label(status_chain)}:"
            f"{PROCESSOR_VERSIONS['tweet_vision']}"
        )
        shots = db.execute(
            "SELECT count(*) FROM ingest_files "
            "WHERE kind='tweet_screenshot' AND processed_at IS NOT NULL"
        ).fetchone()[0]
        sync_tweet_note_index(db, root, d)
        tw = db.execute("SELECT count(*) FROM tweets").fetchone()[0]
        duplicate_matches = db.execute(
            "SELECT count(*) FROM tweet_screenshot_duplicates"
        ).fetchone()[0]
        failed = db.execute(
            "SELECT count(*) FROM ingest_files "
            "WHERE kind='tweet_screenshot' AND error IS NOT NULL"
        ).fetchone()[0]
        blocked = db.execute(
            "SELECT count(*) FROM ingest_files "
            "WHERE kind='tweet_screenshot' "
            "AND error IS NOT NULL "
            "AND processor=? "
            "AND failure_count>=?",
            (status_processor, TWEET_CONTENT_FAILURE_LIMIT),
        ).fetchone()[0]
        notes = len(list(d["tweet_posts"].rglob("*.md")))
        print(
            f"{shots} screenshots processed, "
            f"{duplicate_matches} matched existing plugin tweets, "
            f"{tw} screenshot-derived tweets, "
            f"{failed} failed screenshots "
            f"({blocked} blocked), "
            f"{notes} total tweet notes"
        )

        if failed:
            rows = db.execute(
                """SELECT original_path,error,failure_count,failure_class,
                          processor,last_failed_at
                   FROM ingest_files
                   WHERE kind='tweet_screenshot' AND error IS NOT NULL
                   ORDER BY failure_count DESC, original_path"""
            ).fetchall()

            print("")
            print("Unresolved tweet failures:")
            print(
                f"{'FAILS':>5}  {'STATE':<9}  {'CLASS':<8}  FILE"
            )
            for row in rows:
                name = Path(row["original_path"] or "").name or "(unknown)"
                count = int(row["failure_count"] or 0)
                state = (
                    "BLOCKED"
                    if (
                        row["processor"] == status_processor
                        and count >= TWEET_CONTENT_FAILURE_LIMIT
                    )
                    else "retry"
                )
                failure_class = row["failure_class"] or "unknown"
                print(
                    f"{count:>5}  {state:<9}  "
                    f"{failure_class:<8}  {name}"
                )
                reason = (row["error"] or "").replace("\n", " ")
                if len(reason) > 140:
                    reason = reason[:137] + "..."
                print(f"                         {reason}")

            if blocked:
                print("")
                print(
                    "Blocked items are excluded from normal retries. "
                    "Use --retry-failed to explicitly retry them."
                )
        return

    if args.reindex:
        vision_chain = get_vision_chain(d, args.model)
        (
            processed,
            plugin_duplicates,
            duplicate_bytes,
            current_skipped,
            blocked_skipped,
            failures,
        ) = reindex_raw_tweets(
            root,
            d,
            db,
            vision_chain,
            paths=args.paths or None,
            force=args.force,
            retry_failed=args.retry_failed,
        )
        ui_summary(
            "Tweet reindex",
            [
                ("Processed", processed),
                ("Plugin matches", plugin_duplicates),
                ("Current skipped", current_skipped),
                ("Blocked skipped", blocked_skipped),
                ("Duplicate bytes", duplicate_bytes),
                ("Failed", len(failures)),
            ],
        )
        print_failed_items(
            failures,
            heading="FAILED TWEET REINDEXES",
        )
        if refresh_views and processed:
            auto_refresh_author_views(db, root, d)
        if failures:
            raise SystemExit(1)
        return

    if args.index:
        sync_tweet_note_index(db, root, d)
        ui_success(
            f"rebuilt {rebuild_tweet_index(root, d, db)} unified author/year pages"
        )
        if refresh_views:
            auto_refresh_author_views(db, root, d)
        return

    if args.rebuild:
        sync_tweet_note_index(db, root, d)
        n = render_screenshot_notes(db, root, d)
        g = rebuild_tweet_index(root, d, db)
        ui_summary(
            "Tweet rebuild",
            [("Tweet notes", n), ("Author/year views", g)],
        )
        if refresh_views:
            auto_refresh_author_views(db, root, d)
        return

    note_sync = sync_tweet_note_index(db, root, d)

    paths = [Path(x) for x in args.paths] if args.paths else [d["tweet_raw"]]
    images = discover_images(paths)
    source_metadata = {}
    for src in images:
        rel = source_relpath_for_import(src, import_roots)
        source_metadata[sha256_file(src)] = (
            effective_source_tags(explicit_tags, relpath=rel, tags_from_path=args.tags_from_path),
            rel,
        )

    if not images:
        if (
            note_sync["changed"]
            or note_sync["deleted"]
            or note_sync["invalidated"]
        ):
            groups = rebuild_tweet_index(root, d, db)
            ui_success(
                f"refreshed {groups} unified author/year pages from tweet notes"
            )
            if refresh_views:
                auto_refresh_author_views(db, root, d)
        else:
            print("no tweet screenshots found")
        return
    # Fast exact-byte no-op, before any provider configuration/vision work.
    if all(ledger_done(db,"tweet_screenshot",digest) for digest in source_metadata):
        for digest,(tag_specs,relpath) in source_metadata.items():
            apply_source_metadata(db,root,d,digest=digest,tag_specs=tag_specs,source_relpath=relpath)
        if note_sync["changed"] or note_sync["deleted"] or note_sync["invalidated"]:
            rebuild_tweet_index(root,d,db)
            if refresh_views: auto_refresh_author_views(db,root,d)
        print("nothing to ingest (all screenshot bytes already processed)")
        return
    vision_chain = get_vision_chain(d, args.model)
    chain_runtime = VisionChainRuntime(vision_chain)
    vision_label = chain_runtime.chain_label()

    new = duplicates = failed = 0
    failures = []
    processor = (
        f"tweet-vision:{vision_label}:"
        f"{PROCESSOR_VERSIONS['tweet_vision']}"
    )

    # Pre-hash all candidates before starting any API work. This gives an
    # accurate pending queue and keeps already-successful files out of the
    # per-item progress output.
    pending = []
    blocked = []
    seen_digests = set()

    for src in images:
        digest = sha256_file(src)

        # Exact duplicate files are one ingestion source.
        if digest in seen_digests:
            continue
        seen_digests.add(digest)

        if ledger_done(db, "tweet_screenshot", digest):
            continue

        existing = ledger_get(db, "tweet_screenshot", digest)
        if tweet_failure_blocked(
            existing,
            processor=processor,
            retry_failed=args.retry_failed,
        ):
            blocked.append((src, digest, int(existing["failure_count"] or 0)))
            continue

        pending.append((src, digest))

    total_raw = len(images)
    total_pending = len(pending)
    ui_summary(
        "Tweets",
        [
            ("Screenshots", total_raw),
            ("Pending", total_pending),
            ("Blocked", len(blocked)),
        ],
    )

    if not pending:
        for digest, (tag_specs, source_relpath) in source_metadata.items():
            apply_source_metadata(db, root, d, digest=digest, tag_specs=tag_specs, source_relpath=source_relpath)
        if blocked:
            print(
                "nothing retryable to ingest; "
                "use --retry-failed to retry blocked screenshots"
            )
        else:
            print("nothing to ingest")
        return

    for i, (src, digest) in enumerate(pending, 1):
        label = progress_label(i, total_pending)
        raw, digest = import_raw(src, d["tweet_raw"], digest=digest, source_relpath=source_metadata.get(digest, ([], None))[1])
        rel = vault_rel(raw, root)

        hint = (
            src.parent.name
            if src.parent.name not in {"tweets", "raw"}
            else None
        )

        log(f"{label} PARSE {src.name}")
        try:
            parsed = parse_tweet_image(
                raw,
                chain_runtime.ordered_chain(),
                hint,
                progress_label=f"{label} {src.name}:",
                on_failover=chain_runtime.mark_unavailable,
                content_failure_counts=chain_runtime.full_chain_available(),
            )
        except (VisionJSONError, VisionRequestError) as e:
            failed += 1
            failure_path = d["tweet_cache"] / f"{digest}.error.json"
            save_vision_failure(
                failure_path,
                digest=digest,
                source=rel,
                model=vision_label,
                error=e,
            )
            failure_class, count_toward_limit = tweet_failure_class(e)
            strike_count = ledger_failure(
                db,
                kind="tweet_screenshot",
                digest=digest,
                raw_path=rel,
                original_path=str(src),
                processor=processor,
                error=str(e),
                failure_class=failure_class,
                count_toward_limit=count_toward_limit,
            )
            details_rel = vault_rel(failure_path, root)
            failures.append({
                "name": src.name,
                "reason": concise_vision_failure(e),
                "details": details_rel,
                "failure_count": strike_count,
                "failure_class": failure_class,
                "blocked": (
                    count_toward_limit
                    and strike_count >= TWEET_CONTENT_FAILURE_LIMIT
                ),
            })
            log(
                f"{label} FAILED {src.name}: "
                f"{concise_vision_failure(e)}; details: {details_rel}"
            )
            continue

        (d["tweet_cache"] / f"{digest}.error.json").unlink(missing_ok=True)

        atomic_write(
            d["tweet_cache"] / f"{digest}.json",
            json.dumps(
                {
                    "sha256": digest,
                    "raw_path": rel,
                    "model": vision_label,
                    "parsed_at": now_iso(),
                    "result": parsed,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )

        duplicate = parsed_plugin_duplicate(db, parsed)

        if duplicate:
            with db:
                record_screenshot_duplicate(
                    db,
                    digest=digest,
                    duplicate=duplicate,
                )

            ledger_success(
                db,
                kind="tweet_screenshot",
                digest=digest,
                raw_path=rel,
                original_path=str(src),
                processor=processor,
                source_id=f"duplicate:{duplicate['note_path']}",
            )
            duplicates += 1
            log(
                f"{label} DUPLICATE {src.name} -> "
                f"{duplicate['note_path']} "
                f"({duplicate['similarity']:.3f})"
            )
            continue

        with db:
            db.execute(
                "DELETE FROM tweet_screenshot_duplicates "
                "WHERE screenshot_sha256=?",
                (digest,),
            )
            for t in parsed["tweets"]:
                add_tweet(db, t, digest, rel)

        ledger_success(
            db,
            kind="tweet_screenshot",
            digest=digest,
            raw_path=rel,
            original_path=str(src),
            processor=processor,
        )

        new += 1
        log(f"{label} OK {src.name}")

    note_count = render_screenshot_notes(db, root, d)
    for digest, (tag_specs, source_relpath) in source_metadata.items():
        apply_source_metadata(db, root, d, digest=digest, tag_specs=tag_specs, source_relpath=source_relpath)
    groups = rebuild_tweet_index(root, d, db)

    ui_summary(
        "Tweet ingestion",
        [
            ("New", new),
            ("Duplicates", duplicates),
            ("Failed", failed),
            ("Tweet notes", note_count),
            ("Author/year views", groups),
        ],
    )
    if refresh_views and (new or duplicates):
        auto_refresh_author_views(db, root, d)
    print_failed_items(failures, heading="FAILED TWEET SCREENSHOTS")
    if failures:
        raise SystemExit(1)



# ---------------------------------------------------------------------------
# Book and document parsing
# ---------------------------------------------------------------------------

def output_note_path(dest_dir: Path, src: Path, digest: str) -> Path:
    return dest_dir / f"{clean_filename(src.stem)}-{digest[:10]}.md"


PDF_LIST_RE = re.compile(
    r"""^\s*(?:
        [-*•‣◦▪▫]
        |
        \d{1,4}[.)]
        |
        [A-Za-z][.)]
        |
        [ivxlcdmIVXLCDM]+[.)]
    )\s+""",
    re.X,
)

PDF_COMMON_HYPHEN_PREFIXES = {
    "well", "self", "cross", "half", "full", "long", "short",
    "high", "low", "state", "world", "twenty", "thirty", "forty",
    "fifty", "sixty", "seventy", "eighty", "ninety",
}


def pdf_is_table_like(lines: list[str]) -> bool:
    """
    Detect blocks where physical spacing probably carries semantic structure.

    This intentionally errs on the side of preserving layout.
    """
    content = [line.rstrip() for line in lines if line.strip()]
    if len(content) < 2:
        return False

    columnish = sum(
        1
        for line in content
        if "\t" in line or re.search(r"\S\s{3,}\S", line)
    )
    return columnish >= max(2, (len(content) + 1) // 2)


def pdf_dehyphenate_pair(left: str, right: str) -> str | None:
    """
    Join an obvious line-break hyphenation, otherwise return None.

    The heuristic is deliberately conservative because PDFs do not encode
    whether a visible hyphen is lexical or merely caused by line wrapping.
    """
    left_s = left.rstrip()
    right_s = right.lstrip()

    m = re.search(r"([A-Za-zÀ-ÖØ-öø-ÿ]{5,})-$", left_s)
    n = re.match(r"([a-zà-öø-ÿ]{2,})", right_s)
    if not m or not n:
        return None

    fragment = m.group(1).lower()
    if fragment in PDF_COMMON_HYPHEN_PREFIXES:
        return None

    return left_s[:-1] + right_s


PDF_TERMINAL_LINE_RE = re.compile(
    r"""[.!?](?:["'”’)\]]+)?\s*$"""
)


def pdf_line_ends_sentence(line: str) -> bool:
    """
    Treat terminal sentence punctuation at a physical PDF line ending as a
    strong paragraph-boundary signal.

    Deliberately excludes commas, semicolons and colons because those commonly
    occur at ordinary visual wraps inside one paragraph.
    """
    return bool(PDF_TERMINAL_LINE_RE.search(line.rstrip()))


def pdf_join_prose_lines(lines: list[str]) -> str:
    """
    Reflow physical PDF lines into one Markdown paragraph.

    Residual first-line indentation is treated as a paragraph boundary. Common
    page-margin indentation is removed before this test.
    """
    if not lines:
        return ""

    raw = [line.rstrip() for line in lines if line.strip()]
    if not raw:
        return ""

    indents = [
        len(line) - len(line.lstrip(" "))
        for line in raw
    ]
    common_indent = min(indents) if indents else 0

    normalized = []
    residual_indents = []
    for line in raw:
        if common_indent:
            line = line[common_indent:]
        residual = len(line) - len(line.lstrip(" "))
        normalized.append(line.strip())
        residual_indents.append(residual)

    paragraphs = []
    current = []

    for i, line in enumerate(normalized):
        # A visibly indented line after prose is usually a new paragraph in
        # books/papers that do not insert blank lines between paragraphs.
        starts_indented_paragraph = (
            i > 0
            and residual_indents[i] >= 2
            and current
        )

        # pdftotext often removes paragraph blank lines entirely. A terminal
        # sentence at the end of a physical PDF line is therefore treated as a
        # strong boundary before the next line. This intentionally favors
        # readable Markdown over preserving a possible same-paragraph sentence
        # continuation when the PDF gives us no stronger structural signal.
        follows_terminal_line = (
            i > 0
            and current
            and pdf_line_ends_sentence(current[-1])
        )

        if starts_indented_paragraph or follows_terminal_line:
            paragraphs.append(current)
            current = []

        current.append(line)

    if current:
        paragraphs.append(current)

    rendered = []
    for paragraph in paragraphs:
        if not paragraph:
            continue

        joined = paragraph[0]
        for nxt in paragraph[1:]:
            dehyphenated = pdf_dehyphenate_pair(joined, nxt)
            if dehyphenated is not None:
                joined = dehyphenated
            elif (
                joined.rstrip().endswith("-")
                and re.match(r"^[a-zà-öø-ÿ]", nxt.lstrip())
            ):
                # Preserve a likely lexical hyphen across a physical line
                # boundary, but remove the artificial whitespace after it.
                joined = joined.rstrip() + nxt.lstrip()
            else:
                joined = joined.rstrip() + " " + nxt.lstrip()

        rendered.append(re.sub(r"[ \t]+", " ", joined).strip())

    return "\n\n".join(x for x in rendered if x)


def pdf_reflow_block(lines: list[str]) -> str:
    """
    Reflow one blank-line-delimited PDF text block.

    Tables remain physical-layout text. Lists keep one Markdown line per item
    while wrapped continuation lines are joined into that item.
    """
    lines = [line.rstrip() for line in lines if line.strip()]
    if not lines:
        return ""

    if len(lines) == 1:
        return lines[0].strip()

    if pdf_is_table_like(lines):
        return "\n".join(lines).strip()

    if any(PDF_LIST_RE.match(line) for line in lines):
        output = []
        current = []

        for line in lines:
            if PDF_LIST_RE.match(line):
                if current:
                    output.append(pdf_join_prose_lines(current))
                current = [line]
            else:
                current.append(line)

        if current:
            output.append(pdf_join_prose_lines(current))

        return "\n".join(x for x in output if x)

    return pdf_join_prose_lines(lines)


def reflow_pdf_page(page: str) -> str:
    """
    Convert visual PDF line wrapping into Markdown-friendly paragraphs.

    Blank lines remain strong structural boundaries.
    """
    page = page.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n[ \t]*\n+", page)
    rendered = []

    for block in blocks:
        lines = block.splitlines()
        out = pdf_reflow_block(lines)
        if out:
            rendered.append(out)

    return "\n\n".join(rendered).strip()


def extract_pdf_pages(
    raw: Path,
    *,
    preserve_layout: bool = False,
) -> list[str]:
    require("pdftotext", "Install Poppler with `brew install poppler`.")

    with tempfile.TemporaryDirectory() as td:
        txt = Path(td) / "out.txt"
        cmd = ["pdftotext", "-enc", "UTF-8"]
        if preserve_layout:
            cmd.append("-layout")
        cmd += [str(raw), str(txt)]
        run(cmd)
        text = txt.read_text(encoding="utf-8", errors="replace")

    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()

    meaningful = sum(len(page.strip()) for page in pages)
    if meaningful < 100:
        die(
            f"PDF produced almost no text: {raw.name}. "
            "It may be scanned/image-only; OCR for scanned PDFs is not "
            "implemented in ingest-source yet."
        )
    return pages


def pdf_asset_embed(vault_path: str) -> str:
    return f"![[{vault_path}]]"


def render_pdf_pages(
    pages: list[str],
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
    first_page_number: int = 1,
    assets_by_page: dict[int, list[str]] | None = None,
) -> str:
    assets_by_page = assets_by_page or {}

    if page_markers:
        rendered = []
        for offset, page in enumerate(pages):
            absolute_page = first_page_number + offset
            page = page.strip("\n \t")

            if page:
                if not preserve_layout:
                    page = reflow_pdf_page(page)
                rendered += [f"## Page {absolute_page}", "", page]
            elif assets_by_page.get(absolute_page):
                rendered += [f"## Page {absolute_page}"]

            page_assets = assets_by_page.get(absolute_page) or []
            if page_assets:
                rendered += [""]
                rendered += [pdf_asset_embed(p) for p in page_assets]

            if page or page_assets:
                rendered += [""]

        return "\n".join(rendered).rstrip()

    if not assets_by_page:
        continuous = "\n".join(
            page.strip("\n \t")
            for page in pages
            if page.strip("\n \t")
        )
        if preserve_layout:
            return continuous.rstrip()
        return reflow_pdf_page(continuous).rstrip()

    # We only know an embedded raster image's PDF page, not its exact text-flow
    # position. Preserve normal cross-page prose reflow until an image-bearing
    # page, then place that page's image(s) after its text and start a new prose
    # segment. This keeps images near their source page without forcing every
    # PDF page to become a Markdown boundary.
    rendered = []
    group = []
    group_start = first_page_number

    for offset, page in enumerate(pages):
        absolute_page = first_page_number + offset
        if not group:
            group_start = absolute_page
        group.append(page)

        page_assets = assets_by_page.get(absolute_page) or []
        if page_assets:
            text = render_pdf_pages(
                group,
                preserve_layout=preserve_layout,
                page_markers=False,
                first_page_number=group_start,
                assets_by_page=None,
            ).strip()
            if text:
                rendered.append(text)
            rendered.append("\n\n".join(
                pdf_asset_embed(p) for p in page_assets
            ))
            group = []

    if group:
        text = render_pdf_pages(
            group,
            preserve_layout=preserve_layout,
            page_markers=False,
            first_page_number=group_start,
            assets_by_page=None,
        ).strip()
        if text:
            rendered.append(text)

    return "\n\n".join(x for x in rendered if x).rstrip()


def parse_pdf_text(
    raw: Path,
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
) -> str:
    pages = extract_pdf_pages(raw, preserve_layout=preserve_layout)
    return render_pdf_pages(
        pages,
        preserve_layout=preserve_layout,
        page_markers=page_markers,
    )



PDF_IMAGE_LIST_RE = re.compile(
    r"^\s*(?P<page>\d+)\s+"
    r"(?P<num>\d+)\s+"
    r"(?P<type>\S+)\s+"
    r"(?P<width>\d+)\s+"
    r"(?P<height>\d+)\s+",
)


def parse_pdfimages_list(text: str) -> dict[tuple[int, int], dict]:
    images = {}
    for line in text.splitlines():
        m = PDF_IMAGE_LIST_RE.match(line)
        if not m:
            continue
        row = {
            "page": int(m.group("page")),
            "num": int(m.group("num")),
            "type": m.group("type").lower(),
            "width": int(m.group("width")),
            "height": int(m.group("height")),
        }
        images[(row["page"], row["num"])] = row
    return images


def pdf_generated_dir_is_safe(
    generated_dir: Path,
) -> tuple[bool, str | None]:
    target = generated_dir
    if not target.exists():
        return True, None
    if (target / ".ingest-generated").is_file():
        return True, None
    return (
        False,
        (
            f"generated asset directory {target} already exists but is not "
            "marked as ingest-source generated; images were left untouched"
        ),
    )


def prepare_pdf_asset_stage(
    raw: Path,
    *,
    root: Path,
    generated_dir: Path,
    asset_dir_name: str = "assets",
) -> dict:
    """
    Extract embedded raster images to a temporary staging directory.

    Poppler's `pdfimages` is part of the existing Poppler dependency. Images
    are normalized to PNG so Obsidian can display them consistently. Soft masks
    and mask-only rows are ignored; only actual image rows are embedded.
    """
    safe, reason = pdf_generated_dir_is_safe(generated_dir)
    if not safe:
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": reason,
        }

    if not shutil.which("pdfimages"):
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": (
                "`pdfimages` is unavailable; it normally ships with Poppler "
                "(`brew install poppler`)"
            ),
        }

    try:
        listed = run(["pdfimages", "-list", str(raw)], capture=True)
        rows = parse_pdfimages_list(listed.stdout or "")
    except Exception as e:
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": f"pdfimages listing failed: {type(e).__name__}: {e}",
        }

    actual_rows = {
        key: row for key, row in rows.items()
        if row["type"] == "image"
    }

    if not actual_rows:
        return {
            "attempted": True,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": "PDF contains no extractable embedded raster images",
        }

    target = generated_dir
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(
        prefix=f".{target.name}.assets.tmp-",
        dir=target.parent,
    ))

    try:
        prefix = staging / "extract"
        run([
            "pdfimages",
            "-png",
            "-p",
            "-print-filenames",
            str(raw),
            str(prefix),
        ], capture=True)

        extracted_re = re.compile(
            r"^extract-(?P<page>\d+)-(?P<num>\d+)\.png$",
            re.I,
        )

        assets_by_page = {}
        digest_to_final = {}
        kept = 0

        for file in sorted(staging.glob("extract-*.png")):
            m = extracted_re.match(file.name)
            if not m:
                file.unlink(missing_ok=True)
                continue

            page = int(m.group("page"))
            num = int(m.group("num"))
            if (page, num) not in actual_rows:
                # mask/smask/stencil or otherwise non-primary raster object
                file.unlink(missing_ok=True)
                continue

            digest = sha256_file(file)
            final_name = digest_to_final.get(digest)

            if final_name is None:
                final_name = (
                    f"page-{page:03d}-image-{num + 1:03d}.png"
                )
                final_path = staging / final_name
                file.rename(final_path)
                digest_to_final[digest] = final_name
                kept += 1
            else:
                file.unlink(missing_ok=True)

            final_asset = target / asset_dir_name / final_name
            asset_rel = vault_rel(final_asset, root)
            page_assets = assets_by_page.setdefault(page, [])
            if asset_rel not in page_assets:
                page_assets.append(asset_rel)

        # Remove any unexpected extraction leftovers. Staging should contain
        # only normalized assets when it is installed.
        for file in staging.iterdir():
            if file.is_file() and not file.name.startswith("page-"):
                file.unlink(missing_ok=True)

        if kept == 0:
            shutil.rmtree(staging)
            staging = None

        return {
            "attempted": True,
            "staging": staging,
            "assets_by_page": assets_by_page,
            "count": kept,
            "reason": (
                f"extracted {kept} unique embedded raster image"
                + ("" if kept == 1 else "s")
            ),
        }
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": f"pdfimages extraction failed: {type(e).__name__}: {e}",
        }


def install_pdf_asset_stage(
    *,
    generated_dir: Path,
    asset_result: dict,
    asset_dir_name: str = "assets",
) -> bool:
    """
    Synchronize only one generated image subtree. Other generated subtrees
    are preserved. Unmarked directories are never touched.
    """
    if not asset_result.get("attempted"):
        return False

    target = generated_dir
    staging = asset_result.get("staging")

    safe, _ = pdf_generated_dir_is_safe(generated_dir)
    if not safe:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)
        return False

    marker = target / ".ingest-generated"
    assets = target / asset_dir_name

    # Successful scan with no images means the generated assets subtree should
    # be absent. This also cleans stale assets on reindex.
    if not staging:
        if assets.exists() and marker.is_file():
            shutil.rmtree(assets)
        if target.exists() and marker.is_file():
            remaining = [p.name for p in target.iterdir()]
            if remaining == [".ingest-generated"]:
                marker.unlink()
                target.rmdir()
        return True

    target.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        "Generated by ingest-source. Rebuild rather than hand-edit.\n",
        encoding="utf-8",
    )

    backup = target / f".{asset_dir_name}.ingest-old"
    if backup.exists():
        shutil.rmtree(backup)

    if assets.exists():
        assets.rename(backup)

    try:
        staging.rename(assets)
    except Exception:
        if backup.exists() and not assets.exists():
            backup.rename(assets)
        raise

    if backup.exists():
        shutil.rmtree(backup)

    return True




PDF_STRUCTURE_MIN_PAGES = 30
PDF_STRUCTURE_MIN_SECTIONS = 3


def decode_mutool_outline_title(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1]
        value = (
            value.replace(r"\\", "\\")
            .replace(r'\\"', '"')
            .replace(r"\\n", " ")
            .replace(r"\\t", " ")
        )
    return re.sub(r"\s+", " ", value).strip()


def mutool_outline_page(uri: str) -> int | None:
    uri = (uri or "").strip()
    m = re.search(r"(?:^|[#?&])page=(\d+)(?:\D|$)", uri, flags=re.I)
    if m:
        page = int(m.group(1))
        return page if page >= 1 else None
    if re.fullmatch(r"\d+", uri):
        page = int(uri)
        return page if page >= 1 else None
    return None


def parse_mutool_outline_output(text: str) -> list[dict]:
    entries = []
    for order, raw_line in enumerate(text.splitlines()):
        if not raw_line.strip():
            continue
        line = raw_line.rstrip("\r\n")
        marker = ""
        if line[:1] in {"+", "-", "|"}:
            marker = line[0]
            line = line[1:]
        leading_tabs = len(line) - len(line.lstrip("\t"))
        payload = line.lstrip("\t")
        if "\t" in payload:
            title_raw, uri = payload.rsplit("\t", 1)
        else:
            m = re.match(r"^(.*?\S)\s{2,}(\d+)\s*$", payload)
            if not m:
                continue
            title_raw, uri = m.group(1), m.group(2)
        title = decode_mutool_outline_title(title_raw)
        page = mutool_outline_page(uri)
        if not title or page is None:
            continue
        level = max(0, leading_tabs - 1) if marker else leading_tabs
        entries.append({
            "title": title,
            "page": page,
            "level": level,
            "order": order,
            "uri": uri.strip(),
        })
    return entries


def read_pdf_outline(raw: Path) -> dict:
    if not shutil.which("mutool"):
        return {
            "available": False,
            "entries": [],
            "reason": (
                "MuPDF `mutool` is not installed; install it with "
                "`brew install mupdf` to enable PDF outline detection"
            ),
        }
    try:
        p = run(["mutool", "show", str(raw), "outline"], capture=True)
    except Exception as e:
        return {
            "available": True,
            "entries": [],
            "reason": (
                f"`mutool show ... outline` failed: {type(e).__name__}: {e}"
            ),
        }
    entries = parse_mutool_outline_output(p.stdout or "")
    if not entries:
        return {
            "available": True,
            "entries": [],
            "reason": "the PDF exposes no usable bookmark/outline destinations",
        }
    return {
        "available": True,
        "entries": entries,
        "reason": f"found {len(entries)} PDF bookmark entries",
    }


def choose_pdf_outline_entries(
    entries: list[dict],
    page_count: int,
) -> tuple[list[dict], int | None]:
    valid = [
        e for e in entries
        if 1 <= int(e.get("page", 0)) <= page_count
    ]
    if not valid:
        return [], None
    levels = sorted({int(e.get("level", 0)) for e in valid})
    for max_level in levels:
        candidates = [
            e for e in valid
            if int(e.get("level", 0)) <= max_level
        ]
        by_page = {}
        for e in candidates:
            page = int(e["page"])
            current = by_page.get(page)
            if (
                current is None
                or int(e.get("level", 0)) > int(current.get("level", 0))
                or (
                    int(e.get("level", 0)) == int(current.get("level", 0))
                    and int(e.get("order", 0)) > int(current.get("order", 0))
                )
            ):
                by_page[page] = e
        chosen = [by_page[p] for p in sorted(by_page)]
        if len(chosen) >= PDF_STRUCTURE_MIN_SECTIONS:
            return chosen, max_level
    return [], None


def derive_pdf_structure_plan(
    raw: Path,
    pages: list[str],
    *,
    preserve_layout: bool = False,
    outline_result: dict | None = None,
    assets_by_page: dict[int, list[str]] | None = None,
) -> dict:
    page_count = len(pages)
    if page_count < PDF_STRUCTURE_MIN_PAGES:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": (
                f"PDF is {page_count} pages; structure generation starts at "
                f"{PDF_STRUCTURE_MIN_PAGES} pages"
            ),
            "sections": [],
            "page_count": page_count,
            "outline_entries": 0,
            "outline_level": None,
        }
    outline = outline_result or read_pdf_outline(raw)
    entries = outline.get("entries") or []
    if not entries:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": outline.get("reason") or "no usable PDF outline",
            "sections": [],
            "page_count": page_count,
            "outline_entries": 0,
            "outline_level": None,
        }
    chosen, max_level = choose_pdf_outline_entries(entries, page_count)
    if len(chosen) < PDF_STRUCTURE_MIN_SECTIONS:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": (
                f"PDF outline has {len(entries)} entries but fewer than "
                f"{PDF_STRUCTURE_MIN_SECTIONS} distinct usable section starts"
            ),
            "sections": [],
            "page_count": page_count,
            "outline_entries": len(entries),
            "outline_level": None,
        }
    sections = []
    for i, entry in enumerate(chosen):
        start_page = int(entry["page"])
        end_page = (
            int(chosen[i + 1]["page"]) - 1
            if i + 1 < len(chosen)
            else page_count
        )
        if end_page < start_page:
            continue
        body = render_pdf_pages(
            pages[start_page - 1:end_page],
            preserve_layout=preserve_layout,
            page_markers=False,
            first_page_number=start_page,
            assets_by_page=assets_by_page,
        ).strip()
        if len(re.sub(r"\s+", "", body)) < 40:
            continue
        sections.append({
            "title": entry["title"],
            "display_title": entry["title"],
            "group": None,
            "path": [entry["title"]],
            "level": int(entry.get("level", 0)),
            "body": body,
            "page_start": start_page,
            "page_end": end_page,
        })
    if len(sections) < PDF_STRUCTURE_MIN_SECTIONS:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": (
                f"only {len(sections)} substantive sections remained after "
                "slicing the bookmarked page ranges"
            ),
            "sections": [],
            "page_count": page_count,
            "outline_entries": len(entries),
            "outline_level": max_level,
        }
    return {
        "ok": True,
        "method": "pdf-outline",
        "reason": f"used embedded PDF bookmarks at outline depth {max_level}",
        "sections": sections,
        "page_count": page_count,
        "outline_entries": len(entries),
        "outline_level": max_level,
    }


def ebook_cleanup_filter_text() -> str:
    return '\nlocal function has_class(el, wanted)\n  if not el.classes then\n    return false\n  end\n  for _, c in ipairs(el.classes) do\n    if c == wanted then\n      return true\n    end\n  end\n  return false\nend\n\nlocal function is_verse_number(el)\n  return has_class(el, "verse-number")\n      or has_class(el, "versenumber")\n      or has_class(el, "verse_num")\n      or has_class(el, "verse-num")\nend\n\nfunction Span(el)\n  if is_verse_number(el) then\n    -- Keep the visible verse number inline and ensure it is separated from the\n    -- following verse text. Do NOT create a paragraph boundary here.\n    local out = {}\n    for _, x in ipairs(el.content) do\n      table.insert(out, x)\n    end\n    table.insert(out, pandoc.Space())\n    return out\n  end\n\n  -- All other span wrappers are EPUB implementation details (ids/classes/CSS).\n  -- Their visible inline content remains exactly where it appeared in the real\n  -- paragraph/block structure parsed by Pandoc.\n  return el.content\nend\n\nfunction Div(el)\n  -- Div wrappers are commonly layout/navigation containers. Pandoc has already\n  -- parsed child Paragraph/Header/BlockQuote elements, so unwrapping the Div\n  -- preserves those semantic block boundaries.\n  return el.content\nend\n\nfunction Link(el)\n  local target = el.target or ""\n\n  -- Drop only ebook-internal navigation targets while preserving their visible\n  -- reference/citation text.\n  if target:match("^#")\n     or target:match("^[^:]+%.html?#")\n     or target:match("^[^:]+%.xhtml#")\n     or target:match("^[^:]+%.html?$")\n     or target:match("^[^:]+%.xhtml$")\n  then\n    return el.content\n  end\n\n  return nil\nend\n\nfunction RawInline(el)\n  if el.format == "html" or el.format == "html5" then\n    return {}\n  end\nend\n\nfunction RawBlock(el)\n  if el.format == "html" or el.format == "html5" then\n    return {}\n  end\nend\n'



def postprocess_ebook_markdown(text: str) -> str:
    """
    Deterministic cleanup after Pandoc while preserving Pandoc's real block
    structure. Never infer paragraph breaks from verse spans.
    """
    # Normalize whitespace around actual Markdown block boundaries only.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    # Defensive fallback for malformed EPUBs whose wrappers somehow reach the
    # Markdown writer despite the Lua filter/raw_html-disabled target.
    text = re.sub(
        r"</?(?:span|div)(?:\s[^>]*)?>",
        "",
        text,
        flags=re.I,
    )

    return text.strip()



def write_ebook_cleanup_filter(directory: Path) -> Path:
    path = directory / "ebook-cleanup.lua"
    path.write_text(ebook_cleanup_filter_text(), encoding="utf-8")
    return path


def pandoc_to_markdown(
    raw: Path,
    *,
    from_format: str | None = None,
    ebook_cleanup: bool = False,
) -> str:
    require("pandoc", "Install with `brew install pandoc`.")

    with tempfile.TemporaryDirectory() as td:
        cmd = [
            "pandoc",
            str(raw),
            "-t",
            "gfm-raw_html" if ebook_cleanup else "gfm",
            "--wrap=none",
        ]
        if from_format:
            cmd += ["-f", from_format]

        if ebook_cleanup:
            filter_path = write_ebook_cleanup_filter(Path(td))
            cmd += ["--lua-filter", str(filter_path)]

        text = run(cmd, capture=True).stdout
        if ebook_cleanup:
            text = postprocess_ebook_markdown(text)
        return text.strip()



def xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xml_attr_local(el, wanted: str) -> str | None:
    for key, value in el.attrib.items():
        if xml_local_name(key) == wanted:
            return value
    return None


def direct_xml_children(el, local_name: str):
    return [
        child
        for child in list(el)
        if xml_local_name(child.tag) == local_name
    ]



def normalize_epub_internal_path(base_doc: str, href: str) -> tuple[str, str]:
    """
    Resolve an EPUB href relative to the document that contains the href.

    Returns (zip member path, fragment). Query strings are ignored.
    """
    raw = unquote(href or "")
    raw = raw.split("?", 1)[0]
    path_part, sep, fragment = raw.partition("#")

    base_dir = posixpath.dirname(base_doc)
    if path_part:
        resolved = posixpath.normpath(
            posixpath.join(base_dir, path_part)
        )
    else:
        resolved = posixpath.normpath(base_doc)

    return resolved.lstrip("/"), fragment if sep else ""


def epub_package_info(epub: Path) -> dict:
    with zipfile.ZipFile(epub) as zf:
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfile = next(
            (
                el for el in container.iter()
                if xml_local_name(el.tag) == "rootfile"
            ),
            None,
        )
        if rootfile is None:
            raise ValueError("EPUB container has no rootfile")

        opf_path = xml_attr_local(rootfile, "full-path")
        if not opf_path:
            raise ValueError("EPUB rootfile has no full-path")

        opf_path = posixpath.normpath(opf_path).lstrip("/")
        opf = ET.fromstring(zf.read(opf_path))

        manifest = {}
        for el in opf.iter():
            if xml_local_name(el.tag) != "item":
                continue
            item_id = el.attrib.get("id")
            if not item_id:
                continue

            href = el.attrib.get("href", "")
            target, _ = normalize_epub_internal_path(opf_path, href)
            manifest[item_id] = {
                "href": href,
                "target_path": target,
                "media_type": el.attrib.get("media-type", ""),
                "properties": el.attrib.get("properties", ""),
            }

        spine = []
        for el in opf.iter():
            if xml_local_name(el.tag) == "itemref":
                idref = el.attrib.get("idref")
                if idref and idref in manifest:
                    spine.append(manifest[idref]["target_path"])

        return {
            "opf_path": opf_path,
            "manifest": manifest,
            "spine": spine,
        }


def epub_toc_entries(epub: Path) -> list[dict]:
    """
    Read EPUB3 nav.xhtml, falling back to EPUB2 NCX.

    Each returned entry includes the original href plus its resolved XHTML zip
    member (`target_path`) and fragment. Direct source targets are the primary
    structural signal; title matching is only a fallback.
    """
    entries = []

    with zipfile.ZipFile(epub) as zf:
        package = epub_package_info(epub)
        manifest = package["manifest"]

        nav_item = next(
            (
                item for item in manifest.values()
                if "nav" in item["properties"].split()
            ),
            None,
        )

        if nav_item and nav_item["target_path"]:
            nav_path = nav_item["target_path"]
            nav_root = ET.fromstring(zf.read(nav_path))

            navs = [
                el for el in nav_root.iter()
                if xml_local_name(el.tag) == "nav"
            ]
            toc_nav = None
            for nav in navs:
                nav_type = (
                    xml_attr_local(nav, "type")
                    or nav.attrib.get("type")
                    or ""
                )
                if "toc" in nav_type.split():
                    toc_nav = nav
                    break
            if toc_nav is None and navs:
                toc_nav = navs[0]

            if toc_nav is not None:
                first_ol = next(
                    (
                        el for el in list(toc_nav)
                        if xml_local_name(el.tag) == "ol"
                    ),
                    None,
                )

                def walk_ol(ol, parents, level):
                    for li in direct_xml_children(ol, "li"):
                        label_el = None
                        for child in list(li):
                            if xml_local_name(child.tag) in {"a", "span"}:
                                label_el = child
                                break

                        title = ""
                        href = ""
                        if label_el is not None:
                            title = re.sub(
                                r"\s+",
                                " ",
                                "".join(label_el.itertext()),
                            ).strip()
                            if xml_local_name(label_el.tag) == "a":
                                href = label_el.attrib.get("href", "")

                        child_ols = direct_xml_children(li, "ol")
                        path = parents + ([title] if title else [])

                        if title:
                            target_path = ""
                            fragment = ""
                            if href:
                                target_path, fragment = (
                                    normalize_epub_internal_path(
                                        nav_path,
                                        href,
                                    )
                                )
                            entries.append({
                                "title": title,
                                "href": href,
                                "target_path": target_path,
                                "fragment": fragment,
                                "level": level,
                                "path": path,
                                "is_leaf": not child_ols,
                            })

                        for child_ol in child_ols:
                            walk_ol(
                                child_ol,
                                path if title else parents,
                                level + 1,
                            )

                if first_ol is not None:
                    walk_ol(first_ol, [], 0)

        if entries:
            return entries

        ncx_item = next(
            (
                item for item in manifest.values()
                if item["media_type"] == "application/x-dtbncx+xml"
            ),
            None,
        )
        if not ncx_item or not ncx_item["target_path"]:
            return []

        ncx_path = ncx_item["target_path"]
        ncx_root = ET.fromstring(zf.read(ncx_path))
        nav_map = next(
            (
                el for el in ncx_root.iter()
                if xml_local_name(el.tag) == "navMap"
            ),
            None,
        )
        if nav_map is None:
            return []

        def walk_nav_points(parent, parents, level):
            for point in direct_xml_children(parent, "navPoint"):
                label = ""
                href = ""

                nav_label = next(
                    (
                        child for child in list(point)
                        if xml_local_name(child.tag) == "navLabel"
                    ),
                    None,
                )
                if nav_label is not None:
                    text_el = next(
                        (
                            el for el in nav_label.iter()
                            if xml_local_name(el.tag) == "text"
                        ),
                        None,
                    )
                    if text_el is not None:
                        label = re.sub(
                            r"\s+",
                            " ",
                            "".join(text_el.itertext()),
                        ).strip()

                content_el = next(
                    (
                        child for child in list(point)
                        if xml_local_name(child.tag) == "content"
                    ),
                    None,
                )
                if content_el is not None:
                    href = content_el.attrib.get("src", "")

                children = direct_xml_children(point, "navPoint")
                path = parents + ([label] if label else [])

                if label:
                    target_path = ""
                    fragment = ""
                    if href:
                        target_path, fragment = normalize_epub_internal_path(
                            ncx_path,
                            href,
                        )
                    entries.append({
                        "title": label,
                        "href": href,
                        "target_path": target_path,
                        "fragment": fragment,
                        "level": level,
                        "path": path,
                        "is_leaf": not children,
                    })

                walk_nav_points(
                    point,
                    path if label else parents,
                    level + 1,
                )

        walk_nav_points(nav_map, [], 0)

    return entries


def epub_html_targets(
    epub: Path,
    toc_entries: list[dict],
) -> list[dict]:
    """
    Unique TOC-target HTML/XHTML members, in TOC order.
    """
    with zipfile.ZipFile(epub) as zf:
        names = set(zf.namelist())

    seen = set()
    targets = []

    for entry_index, entry in enumerate(toc_entries):
        target = (entry.get("target_path") or "").lstrip("/")
        if not target or target in seen or target not in names:
            continue
        if PurePosixPath(target).suffix.lower() not in {
            ".html", ".htm", ".xhtml"
        }:
            continue

        seen.add(target)
        targets.append({
            "entry_index": entry_index,
            "target_path": target,
            "title": entry.get("title") or PurePosixPath(target).stem,
            "path": entry.get("path") or [entry.get("title") or ""],
            "level": int(entry.get("level", 0)),
        })

    return targets


VERSE_ID_PATTERNS = [
    # Seen in the user's Bible EPUB:
    # book_GEN.html_vn26-1
    re.compile(
        r"(?:^|[_:.])vn?(\d{1,3})[-_:](\d{1,3})$",
        re.I,
    ),
    # Other common compact variants.
    re.compile(
        r"(?:^|[_:.])c(?:h)?(\d{1,3})[_:.-]?v(\d{1,3})$",
        re.I,
    ),
    re.compile(
        r"(?:^|[_:.])(\d{1,3})[._-]v(\d{1,3})$",
        re.I,
    ),
]


def parse_verse_anchor_id(value: str) -> tuple[int, int] | None:
    value = (value or "").strip()
    for pattern in VERSE_ID_PATTERNS:
        m = pattern.search(value)
        if not m:
            continue

        chapter = int(m.group(1))
        verse = int(m.group(2))
        if 1 <= chapter <= 200 and 1 <= verse <= 300:
            return chapter, verse

    return None


HTML_ID_TAG_RE = re.compile(
    r"""<[^>]*?\bid\s*=\s*(?P<q>["'])(?P<id>.*?)(?P=q)[^>]*?>""",
    re.I | re.S,
)


def verse_anchor_occurrences(xhtml: str) -> list[dict]:
    out = []
    for m in HTML_ID_TAG_RE.finditer(xhtml):
        cv = parse_verse_anchor_id(m.group("id"))
        if not cv:
            continue
        chapter, verse = cv
        out.append({
            "chapter": chapter,
            "verse": verse,
            "id": m.group("id"),
            "insert_at": m.end(),
        })
    return out


def bible_anchor_profile(
    epub: Path,
    toc_entries: list[dict],
) -> dict:
    """
    Detect a Bible-like source by systematic chapter/verse ids in TOC-target
    XHTML. This is deliberately conservative to avoid treating ordinary ebooks
    as scripture.
    """
    targets = epub_html_targets(epub, toc_entries)
    per_target = []
    total_anchors = 0
    total_chapters = 0
    useful_targets = 0

    with zipfile.ZipFile(epub) as zf:
        for target in targets:
            try:
                text = zf.read(target["target_path"]).decode(
                    "utf-8",
                    errors="replace",
                )
            except Exception:
                continue

            anchors = verse_anchor_occurrences(text)
            chapters = sorted({x["chapter"] for x in anchors})
            if anchors:
                useful_targets += 1
                total_anchors += len(anchors)
                total_chapters += len(chapters)

            per_target.append({
                **target,
                "anchors": len(anchors),
                "chapters": chapters,
            })

    detected = (
        total_anchors >= 50
        and useful_targets >= 2
        and total_chapters >= 3
    )

    return {
        "detected": detected,
        "targets": per_target,
        "total_targets": len(targets),
        "useful_targets": useful_targets,
        "verse_anchors": total_anchors,
        "chapters": total_chapters,
    }


def inject_chapter_markers(
    xhtml: str,
    occurrences: list[dict],
) -> tuple[str, list[tuple[str, int]]]:
    """
    Insert plain alphanumeric sentinels immediately after the first verse-id
    element of each chapter. Sentinels survive Pandoc but do not alter the
    source EPUB; they exist only in a temporary conversion copy.
    """
    first_by_chapter = {}
    for occ in occurrences:
        first_by_chapter.setdefault(occ["chapter"], occ)

    chosen = sorted(
        first_by_chapter.values(),
        key=lambda x: x["insert_at"],
    )

    token_map = []
    inserts = []
    for i, occ in enumerate(chosen, 1):
        token = f"INGESTCHAPTERMARKER{i:04d}TOKEN"
        token_map.append((token, occ["chapter"]))
        inserts.append((occ["insert_at"], token))

    for offset, token in reversed(inserts):
        xhtml = xhtml[:offset] + token + xhtml[offset:]

    return xhtml, token_map


def split_markdown_by_tokens(
    markdown: str,
    token_map: list[tuple[str, int]],
) -> list[tuple[int, str]]:
    positions = []
    for token, chapter in token_map:
        pos = markdown.find(token)
        if pos >= 0:
            positions.append((pos, token, chapter))

    positions.sort()
    if not positions:
        return []

    prefix = markdown[:positions[0][0]].strip()
    result = []

    for i, (pos, token, chapter) in enumerate(positions):
        start = pos + len(token)
        end = (
            positions[i + 1][0]
            if i + 1 < len(positions)
            else len(markdown)
        )
        body = markdown[start:end].strip()

        # Keep source introductory material with chapter 1/first chapter rather
        # than discarding it.
        if i == 0 and prefix:
            body = prefix + "\n\n" + body

        if re.search(r"\w", body):
            result.append((chapter, body))

    return result


def pandoc_epub_xhtml_text(
    xhtml: str,
    *,
    suffix: str = ".xhtml",
) -> str:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / f"section{suffix}"
        tmp.write_text(xhtml, encoding="utf-8")
        return pandoc_to_markdown(
            tmp,
            from_format="html",
            ebook_cleanup=True,
        )


def extract_bible_anchor_sections(
    epub: Path,
    toc_entries: list[dict],
) -> dict | None:
    profile = bible_anchor_profile(epub, toc_entries)
    if not profile["detected"]:
        return None

    sections = []

    with zipfile.ZipFile(epub) as zf:
        for target in profile["targets"]:
            if target["anchors"] <= 0:
                continue

            try:
                xhtml = zf.read(target["target_path"]).decode(
                    "utf-8",
                    errors="replace",
                )
            except Exception:
                continue

            occurrences = verse_anchor_occurrences(xhtml)
            marked, token_map = inject_chapter_markers(
                xhtml,
                occurrences,
            )

            try:
                markdown = pandoc_epub_xhtml_text(marked)
            except Exception as e:
                log(
                    "warning: could not convert EPUB source section "
                    f"{target['target_path']}: {e}"
                )
                continue

            book_title = re.sub(
                r"\s+",
                " ",
                target.get("title") or PurePosixPath(
                    target["target_path"]
                ).stem,
            ).strip()

            for chapter, body in split_markdown_by_tokens(
                markdown,
                token_map,
            ):
                sections.append({
                    "title": f"{book_title} — {chapter}",
                    "display_title": str(chapter),
                    "group": book_title,
                    "path": [book_title, str(chapter)],
                    "level": 1,
                    "body": body,
                    "source_target": target["target_path"],
                    "chapter": chapter,
                })

    if len(sections) < 2:
        return None

    return {
        "ok": True,
        "method": "verse-anchors",
        "reason": (
            f"detected {profile['verse_anchors']} systematic verse anchors "
            f"across {profile['useful_targets']} TOC-target XHTML files"
        ),
        "sections": sections,
        "toc_entries": len(toc_entries),
        "source_targets": profile["total_targets"],
        "verse_anchors": profile["verse_anchors"],
        "confidence": 1.0,
    }


def extract_toc_target_sections(
    epub: Path,
    toc_entries: list[dict],
) -> dict | None:
    """
    Deterministic generic fallback: each distinct XHTML file explicitly pointed
    to by the EPUB TOC becomes a section. No title/heading rediscovery needed.
    """
    targets = epub_html_targets(epub, toc_entries)
    if len(targets) < 2:
        return None

    sections = []
    with zipfile.ZipFile(epub) as zf:
        for target in targets:
            try:
                xhtml = zf.read(target["target_path"]).decode(
                    "utf-8",
                    errors="replace",
                )
                body = pandoc_epub_xhtml_text(xhtml)
            except Exception as e:
                log(
                    "warning: could not convert EPUB TOC target "
                    f"{target['target_path']}: {e}"
                )
                continue

            if len(re.sub(r"\s+", "", body)) < 40:
                continue

            title = re.sub(
                r"\s+",
                " ",
                target.get("title") or PurePosixPath(
                    target["target_path"]
                ).stem,
            ).strip()

            path = [
                re.sub(r"\s+", " ", x).strip()
                for x in (target.get("path") or [title])
                if x and x.strip()
            ]

            sections.append({
                "entry_index": target.get("entry_index"),
                "title": " — ".join(path[-3:]) if path else title,
                "display_title": title,
                "group": path[0] if len(path) > 1 else None,
                "path": path or [title],
                "level": int(target.get("level", 0)),
                "body": body,
                "source_target": target["target_path"],
            })

    if len(sections) < 2:
        return None

    return {
        "ok": True,
        "method": "toc-target-files",
        "reason": (
            f"{len(sections)} distinct XHTML files are directly addressed "
            "by the EPUB navigation TOC"
        ),
        "sections": sections,
        "toc_entries": len(toc_entries),
        "source_targets": len(targets),
        "verse_anchors": 0,
        "confidence": 1.0,
    }


# ---------------------------------------------------------------------------
# Heading matcher retained only as a last-resort fallback for EPUBs whose TOC
# points many entries into fragments of the same XHTML file.
# ---------------------------------------------------------------------------

MD_HEADING_RE = re.compile(
    r"^(#{1,6})[ \t]+(.+?)[ \t]*$",
    re.M,
)


def markdown_heading_title(raw: str) -> str:
    raw = re.sub(r"\s+\{[^}]*\}\s*$", "", raw)
    raw = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", raw)
    raw = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", raw)
    raw = re.sub(r"</?[^>]+>", "", raw)
    raw = re.sub(r"[*_~`]+", "", raw)
    raw = raw.replace("\\", "")
    return html.unescape(raw).strip()


def normalized_section_title(value: str) -> str:
    value = unicodedata.normalize("NFKD", html.unescape(value or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def section_number(value: str) -> str | None:
    value = normalized_section_title(value)
    if re.fullmatch(r"\d{1,4}", value):
        return value

    m = re.fullmatch(
        r"(?:chapter|chap|fejezet|kapitel|capitulo)\s+(\d{1,4})",
        value,
    )
    return m.group(1) if m else None


def toc_heading_score(toc_title: str, heading_title: str) -> float:
    a = normalized_section_title(toc_title)
    b = normalized_section_title(heading_title)

    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    na = section_number(a)
    nb = section_number(b)
    if na is not None and nb is not None and na == nb:
        return 0.98

    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return 0.90

    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return ratio if ratio >= 0.74 else 0.0


def markdown_heading_records(markdown: str) -> list[dict]:
    records = []
    for m in MD_HEADING_RE.finditer(markdown):
        records.append({
            "level": len(m.group(1)),
            "title": markdown_heading_title(m.group(2)),
            "start": m.start(),
            "end": m.end(),
        })
    return records


def match_toc_to_markdown(
    markdown: str,
    toc_entries: list[dict],
) -> tuple[list[dict], float]:
    headings = markdown_heading_records(markdown)
    matchable = [
        (i, entry)
        for i, entry in enumerate(toc_entries)
        if entry.get("title") and entry.get("href")
    ]
    if not headings or not matchable:
        return [], 0.0

    matches = []
    cursor = 0

    for entry_index, entry in matchable:
        best = None
        search_end = min(len(headings), cursor + 120)

        for hi in range(cursor, search_end):
            heading = headings[hi]
            score = toc_heading_score(entry["title"], heading["title"])
            if score <= 0:
                continue

            expected_level = int(entry.get("level", 0)) + 1
            if heading["level"] == expected_level:
                score += 0.03

            candidate = (score, -hi, hi, heading)
            if best is None or candidate > best:
                best = candidate

            if score >= 0.99:
                break

        if best is None or best[0] < 0.74:
            continue

        _, _, hi, heading = best
        matches.append({
            "entry_index": entry_index,
            "entry": entry,
            "heading": heading,
        })
        cursor = hi + 1

    confidence = len(matches) / max(1, len(matchable))
    return matches, confidence


def toc_display_title(entry: dict) -> str:
    path = [
        re.sub(r"\s+", " ", x).strip()
        for x in (entry.get("path") or [])
        if x and x.strip()
    ]
    if not path:
        return entry.get("title") or "Section"
    if len(path) > 3:
        path = path[-3:]
    return " — ".join(path)


def split_ebook_markdown(
    markdown: str,
    toc_entries: list[dict],
) -> tuple[list[dict], float, dict[int, int]]:
    matches, confidence = match_toc_to_markdown(markdown, toc_entries)
    if len(matches) < 2:
        return [], confidence, {}

    sections = []
    entry_to_section = {}

    for i, match in enumerate(matches):
        heading = match["heading"]
        end = (
            matches[i + 1]["heading"]["start"]
            if i + 1 < len(matches)
            else len(markdown)
        )
        body = markdown[heading["end"]:end].strip()
        if not re.search(r"\w", body):
            continue

        entry = match["entry"]
        section_index = len(sections)
        title = toc_display_title(entry)
        path = entry.get("path") or [entry["title"]]
        sections.append({
            "entry_index": match["entry_index"],
            "title": title,
            "display_title": entry["title"],
            "group": path[0] if len(path) > 1 else None,
            "toc_title": entry["title"],
            "level": int(entry.get("level", 0)),
            "path": path,
            "body": body,
        })
        entry_to_section[match["entry_index"]] = section_index

    return sections, confidence, entry_to_section


def derive_epub_structure_plan(
    epub: Path,
    markdown: str,
    toc_entries: list[dict] | None = None,
) -> dict:
    """
    Build a read-only structural plan. Priority:
      1. systematic verse anchors;
      2. direct TOC-target XHTML files;
      3. fuzzy TOC-title -> Markdown-heading fallback.
    """
    if toc_entries is None:
        toc_entries = epub_toc_entries(epub)

    if not toc_entries:
        return {
            "ok": False,
            "method": "none",
            "reason": "no EPUB navigation TOC entries were found",
            "sections": [],
            "toc_entries": 0,
            "source_targets": 0,
            "verse_anchors": 0,
            "matches": 0,
            "confidence": 0.0,
        }

    bible = extract_bible_anchor_sections(epub, toc_entries)
    if bible:
        bible["matches"] = 0
        return bible

    direct = extract_toc_target_sections(epub, toc_entries)
    if direct:
        direct["matches"] = 0
        return direct

    sections, confidence, _ = split_ebook_markdown(
        markdown,
        toc_entries,
    )
    matches, _ = match_toc_to_markdown(markdown, toc_entries)
    matchable = [
        e for e in toc_entries
        if e.get("title") and e.get("href")
    ]

    if len(sections) >= 2 and confidence >= 0.60:
        return {
            "ok": True,
            "method": "heading-fallback",
            "reason": (
                "direct EPUB source targets were insufficient; "
                "TOC titles matched Markdown headings above the safety "
                "threshold"
            ),
            "sections": sections,
            "toc_entries": len(toc_entries),
            "source_targets": len(epub_html_targets(epub, toc_entries)),
            "verse_anchors": bible_anchor_profile(
                epub,
                toc_entries,
            )["verse_anchors"],
            "matches": len(matches),
            "matchable_entries": len(matchable),
            "confidence": confidence,
        }

    profile = bible_anchor_profile(epub, toc_entries)
    targets = epub_html_targets(epub, toc_entries)
    return {
        "ok": False,
        "method": "none",
        "reason": (
            "no safe source-level split was available and heading fallback "
            f"matched only {len(matches)}/{len(matchable)} TOC entries "
            f"({confidence:.0%})"
        ),
        "sections": [],
        "toc_entries": len(toc_entries),
        "source_targets": len(targets),
        "verse_anchors": profile["verse_anchors"],
        "matches": len(matches),
        "matchable_entries": len(matchable),
        "confidence": confidence,
    }


def generated_source_dir(
    output_root: Path,
    full_note: Path,
    *,
    sidecar_root: Path | None = None,
) -> Path:
    """
    Return the generated sidecar directory for one canonical note.

    `output_root` validates ownership of the canonical Markdown note.
    `sidecar_root` optionally places generated auxiliary material elsewhere.
    Books use their note root; documents use `reference/documents/assets/`.
    """
    output_root = output_root.resolve(strict=False)
    full_note = full_note.resolve(strict=False)

    if full_note.parent != output_root:
        raise RuntimeError(
            "generated source routing mismatch: "
            f"note {full_note} is not directly under {output_root}"
        )

    target_root = (
        sidecar_root.resolve(strict=False)
        if sidecar_root is not None
        else output_root
    )
    return target_root / full_note.stem


# Backward-compatible internal alias for older helper call sites. New ingestion
# code does not use this; explicit output roots are required there.
def generated_book_structure_dir(full_note: Path) -> Path:
    return full_note.with_suffix("")


def safe_replace_generated_dir(staging: Path, target: Path) -> bool:
    """
    Atomically replace only directories explicitly marked as ingest-generated.

    An unmarked pre-existing directory is never modified.
    """
    marker_name = ".ingest-generated"

    if target.exists():
        if not (target / marker_name).exists():
            log(
                f"warning: not replacing unmarked directory {target}; "
                "generated structure skipped"
            )
            shutil.rmtree(staging)
            return False

        backup = target.with_name(target.name + ".ingest-old")
        if backup.exists():
            shutil.rmtree(backup)

        target.rename(backup)
        try:
            staging.rename(target)
        except Exception:
            backup.rename(target)
            raise
        shutil.rmtree(backup)
        return True

    staging.rename(target)
    return True


def unique_section_filename(
    section: dict,
    used: set[str],
) -> str:
    """
    Prefer semantic filenames such as `John — 1.md`; add a numeric suffix only
    on actual collision. The generated index, not filename prefixes, owns order.
    """
    base = clean_filename(section["title"], limit=120) or "Section"
    candidate = f"{base}.md"
    n = 2
    while candidate.lower() in used:
        candidate = f"{base} - {n}.md"
        n += 1
    used.add(candidate.lower())
    return candidate


def book_nav_label(section: dict) -> str:
    value = str(
        section.get("display_title") or section.get("title") or "Section"
    )
    return re.sub(r"\s+", " ", value).strip() or "Section"


def safe_book_nav_heading(index: int, section: dict) -> str:
    """Return a stable, Obsidian-wikilink-safe heading for one book section."""
    label = book_nav_label(section)
    # Heading targets live inside [[#heading|alias]], so avoid wikilink control
    # characters while retaining the human-readable source title.
    label = label.replace("|", "¦").replace("[", "(").replace("]", ")")
    label = label.replace("#", "").replace("^", "")
    label = re.sub(r"\s+", " ", label).strip(" -–—") or "Section"
    if len(label) > 140:
        label = label[:137].rstrip() + "…"
    return f"{index:03d} — {label}"


def prepare_book_navigation(plan: dict | None) -> None:
    """Assign deterministic section headings without asserting they exist yet."""
    if not plan or not plan.get("ok"):
        return
    for index, section in enumerate(plan.get("sections") or [], 1):
        section["nav_heading"] = safe_book_nav_heading(index, section)
        section["nav_linkable"] = False


def annotate_ebook_navigation(
    markdown: str,
    toc_entries: list[dict],
    plan: dict | None,
) -> str:
    """
    Prefix safely matched canonical ebook headings with deterministic numbers.

    Source-target extraction can be more reliable than Pandoc heading matching,
    so unmatched sections are deliberately left untouched/unlinked rather than
    approximating a body offset and risking text corruption.
    """
    if not plan or not plan.get("ok") or not toc_entries:
        return markdown
    if plan.get("method") == "verse-anchors":
        # Chapter boundaries here come from source XHTML verse ids, not stable
        # Pandoc heading offsets. Keep the canonical body untouched.
        return markdown

    matches, _confidence = match_toc_to_markdown(markdown, toc_entries)
    by_entry = {m["entry_index"]: m for m in matches}
    replacements = []

    for section in plan.get("sections") or []:
        entry_index = section.get("entry_index")
        if entry_index is None:
            continue
        match = by_entry.get(int(entry_index))
        if not match:
            continue
        heading = match["heading"]
        nav_heading = section.get("nav_heading")
        if not nav_heading:
            continue
        replacement = "#" * int(heading["level"]) + " " + str(nav_heading)
        replacements.append((int(heading["start"]), int(heading["end"]), replacement))
        section["nav_linkable"] = True

    # Work backwards so stored offsets remain valid.
    for start, end, replacement in sorted(replacements, reverse=True):
        markdown = markdown[:start] + replacement + markdown[end:]
    return markdown


def render_pdf_book_body(
    pages: list[str],
    *,
    preserve_layout: bool = False,
    explicit_page_headings: bool = False,
    assets_by_page: dict[int, list[str]] | None = None,
    structure_plan: dict | None = None,
) -> str:
    """
    Render canonical PDF-book text with lightweight physical-page landmarks.

    Every substantive/asset-bearing page gets a `[PDF page N]` marker by
    default. `--page-markers` retains its stronger heading-style marker. When a
    trustworthy outline exists, stable synthetic section headings are inserted
    at the bookmarked page starts; source prose itself is never rewritten.
    """
    assets_by_page = assets_by_page or {}
    starts: dict[int, list[dict]] = {}
    if structure_plan and structure_plan.get("ok"):
        for section in structure_plan.get("sections") or []:
            try:
                page = int(section["page_start"])
            except Exception:
                continue
            starts.setdefault(page, []).append(section)

    rendered: list[str] = []
    for offset, raw_page in enumerate(pages):
        page_number = offset + 1
        page = raw_page.strip("\n \t")
        page_assets = assets_by_page.get(page_number) or []
        if not page and not page_assets and page_number not in starts:
            continue

        for section in starts.get(page_number, []):
            nav_heading = section.get("nav_heading")
            if nav_heading:
                rendered += [f"## {nav_heading}", ""]
                section["nav_linkable"] = True

        if explicit_page_headings:
            rendered += [f"### Page {page_number}", ""]
        else:
            rendered += [f"[PDF page {page_number}]", ""]

        if page:
            if not preserve_layout:
                page = reflow_pdf_page(page)
            rendered.append(page)

        if page_assets:
            if page:
                rendered.append("")
            rendered.extend(pdf_asset_embed(p) for p in page_assets)

        rendered.append("")

    return "\n".join(rendered).rstrip()


def render_book_structure_contents(plan: dict | None) -> str:
    """
    Render detected book structure into the canonical book note.

    Links are emitted only when a stable heading was safely installed in the
    canonical body. PDF ranges refer to physical source-PDF pages.
    """
    if not plan or not plan.get("ok"):
        return ""

    sections = plan.get("sections") or []
    if len(sections) < 2:
        return ""

    method = plan.get("method") or "source-structure"
    lines = [
        "## Contents",
        "",
        (
            f"> Ordered source structure detected using `{method}`. "
            "The full extracted text follows below."
        ),
        "",
    ]

    def item_text(section: dict) -> str:
        label = book_nav_label(section)
        nav_heading = section.get("nav_heading")
        if section.get("nav_linkable") and nav_heading:
            alias = label.replace("|", "¦").replace("[", "(").replace("]", ")")
            text = f"[[#{nav_heading}|{alias}]]"
        else:
            text = label
        if "page_start" in section:
            start_page = int(section["page_start"])
            end_page = int(section.get("page_end", start_page))
            text += (
                f" — p. {start_page}"
                if start_page == end_page
                else f" — pp. {start_page}–{end_page}"
            )
        return text

    if method == "verse-anchors":
        groups: dict[str, list[str]] = {}
        group_order: list[str] = []
        for section in sections:
            group = str(section.get("group") or "Book").strip() or "Book"
            if group not in groups:
                groups[group] = []
                group_order.append(group)
            groups[group].append(item_text(section))

        for group in group_order:
            lines.append(f"- **{group}:** " + " · ".join(groups[group]))
    else:
        for section in sections:
            level = max(0, int(section.get("level", 0)))
            lines.append(f"{'  ' * level}- {item_text(section)}")

    return "\n".join(lines).rstrip()


def remove_legacy_book_structure_sidecars(generated_dir: Path) -> dict:
    """
    Remove only legacy generated book chapter/index material.

    PDF image assets may share the same marked sidecar directory, so they are
    preserved. Unmarked directories are never modified.
    """
    result = {"removed_chapters": False, "removed_index": False}
    if not generated_dir.exists():
        return result

    marker = generated_dir / ".ingest-generated"
    if not marker.is_file():
        return result

    chapters = generated_dir / "chapters"
    index = generated_dir / "index.md"

    if chapters.exists():
        shutil.rmtree(chapters)
        result["removed_chapters"] = True
    if index.is_file():
        index.unlink()
        result["removed_index"] = True

    remaining = [p.name for p in generated_dir.iterdir()]
    if remaining == [".ingest-generated"]:
        marker.unlink()
        generated_dir.rmdir()

    return result


def build_document_pdf_structure(
    *,
    root: Path,
    full_note: Path,
    generated_dir: Path,
    raw_path: str,
    source_actual_path: Path,
    raw_root_name: str,
    raw_relpath: str,
    source_name: str,
    document_title: str,
    plan: dict,
) -> dict:
    if not plan.get("ok"):
        return {"generated": False, **plan}

    sections = plan.get("sections") or []
    if len(sections) < PDF_STRUCTURE_MIN_SECTIONS:
        return {
            "generated": False,
            **plan,
            "reason": "structural plan contained too few sections",
        }

    target = generated_dir
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{target.name}.tmp-", dir=target.parent)
    )
    sections_dir = staging / "sections"
    sections_dir.mkdir(parents=True, exist_ok=True)
    (staging / ".ingest-generated").write_text(
        "Generated by ingest-source. Rebuild rather than hand-edit.\n",
        encoding="utf-8",
    )

    full_target = vault_rel(full_note.with_suffix(""), root)
    source_link = raw_inline_reference(raw_path, source_name)
    used_names = set()
    rendered = []

    for ordinal, section in enumerate(sections, 1):
        filename = unique_section_filename(section, used_names)
        out_path = sections_dir / filename
        final_path = target / "sections" / filename
        link_target = vault_rel(final_path.with_suffix(""), root)

        content = (
            frontmatter([
                ("type", "document_section"),
                ("derived", "true"),
                ("source_document", vault_rel(full_note, root)),
                ("raw_root", raw_root_name),
                ("raw_relpath", raw_relpath),
                ("section_title", section["title"]),
                ("ordinal", str(ordinal)),
                ("page_start", str(section["page_start"])),
                ("page_end", str(section["page_end"])),
                ("structure_method", plan["method"]),
            ])
            + f"# {section['title']}\n\n"
            + f"**Document:** [[{full_target}|{document_title}]]\n\n"
            + f"**Source:** {source_link}\n\n"
            + section["body"].strip()
            + "\n"
        )
        atomic_write(out_path, content)
        rendered.append({**section, "link_target": link_target})

    index_lines = [
        frontmatter([
            ("type", "document_index"),
            ("derived", "true"),
            ("source_document", vault_rel(full_note, root)),
            ("raw_root", raw_root_name),
            ("raw_relpath", raw_relpath),
            ("structure_method", plan["method"]),
        ]).rstrip(),
        "",
        f"# {document_title} — Contents",
        "",
        f"**Full text:** [[{full_target}|{document_title}]]",
        "",
        f"**Source:** {source_link}",
        "",
        (
            f"> Generated from {len(rendered)} embedded PDF bookmark sections. "
            f"No inferred headings were used."
        ),
        "",
        "## Contents",
        "",
    ]
    for section in rendered:
        page_label = (
            f"pp. {section['page_start']}–{section['page_end']}"
            if section["page_end"] != section["page_start"]
            else f"p. {section['page_start']}"
        )
        index_lines.append(
            f"- [[{section['link_target']}|{section['title']}]] ({page_label})"
        )

    atomic_write(staging / "index.md", "\n".join(index_lines).rstrip() + "\n")

    if not safe_replace_generated_dir(staging, target):
        return {
            "generated": False,
            **plan,
            "reason": (
                "target section directory exists but is not marked as "
                "ingest-source generated; it was left untouched"
            ),
        }

    return {
        "generated": True,
        **plan,
        "directory": target,
        "index": target / "index.md",
        "sections": len(rendered),
    }


def parse_calibre_ebook_with_structure(
    raw: Path,
    *,
    split_chapters: bool = True,
) -> tuple[str, list[dict], dict | None]:
    require(
        "ebook-convert",
        "MOBI/AZW3 parsing requires Calibre (`brew install --cask calibre`)."
    )
    with tempfile.TemporaryDirectory() as td:
        epub = Path(td) / "converted.epub"
        run(["ebook-convert", str(raw), str(epub)], capture=True)
        body = pandoc_to_markdown(
            epub,
            from_format="epub",
            ebook_cleanup=True,
        )
        try:
            toc = epub_toc_entries(epub)
        except Exception as e:
            log(f"warning: could not read converted ebook TOC: {e}")
            toc = []

        plan = None
        if split_chapters:
            try:
                plan = derive_epub_structure_plan(epub, body, toc)
            except Exception as e:
                plan = {
                    "ok": False,
                    "method": "none",
                    "reason": (
                        f"source-structure analysis failed: "
                        f"{type(e).__name__}: {e}"
                    ),
                    "sections": [],
                    "toc_entries": len(toc),
                    "source_targets": 0,
                    "verse_anchors": 0,
                    "matches": 0,
                    "confidence": 0.0,
                }

        return body, toc, plan


def ebook_to_epub(raw: Path) -> str:
    body, _, _ = parse_calibre_ebook_with_structure(
        raw,
        split_chapters=False,
    )
    return body

def book_processor(
    ext: str,
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
) -> str:
    if ext == ".pdf":
        mode = "layout" if preserve_layout else "reflow"
        pages = "page-headings" if page_markers else "page-nav"
        return (
            f"pdftotext-{mode}-{pages}:"
            f"{PROCESSOR_VERSIONS['book_pdf']}"
        )
    if ext == ".epub":
        return f"pandoc-epub-source-structure:{PROCESSOR_VERSIONS['book_epub']}"
    if ext in {".mobi", ".azw3"}:
        return f"calibre+pandoc-source-structure:{PROCESSOR_VERSIONS['book_ebook']}"
    return "unsupported"


def document_processor(
    ext: str,
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
) -> str:
    if ext == ".pdf":
        mode = "layout" if preserve_layout else "reflow"
        pages = "pages" if page_markers else "continuous"
        return (
            f"pdftotext-{mode}-{pages}:"
            f"{PROCESSOR_VERSIONS['document_pdf']}"
        )
    if ext == ".docx":
        return f"pandoc-docx:{PROCESSOR_VERSIONS['document_docx']}"
    if ext == ".txt":
        return f"text:{PROCESSOR_VERSIONS['document_text']}"
    return "unsupported"


def ingest_book(
    src: Path,
    root: Path,
    d: dict[str, Path],
    db: sqlite3.Connection,
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
    split_chapters: bool = True,
    force: bool = False,
    source_relpath: Path | None = None,
    digest: str | None = None,
) -> bool:
    ext = src.suffix.lower()
    if ext not in BOOK_EXTS:
        log(f"skip {src}: not a supported book format")
        return False

    digest = digest or sha256_file(src)
    if not force and ledger_done(db, "book", digest, root):
        log(f"SKIP duplicate book: {src}")
        return False

    roots = configured_raw_roots(root, "books")

    processor = book_processor(
        ext,
        preserve_layout=preserve_layout,
        page_markers=page_markers,
    )
    raw, raw_loc = import_into_configured_root(
        src, roots, digest, source_relpath=source_relpath
    )
    rel_raw = raw_locator_value(raw_loc, root)
    default_out = output_note_path(d["books"], src, digest)
    out = ledger_output(db, "book", digest, root, default_out)
    generated_dir = generated_source_dir(d["books"], out)

    try:
        toc_entries = []
        structure_plan = None
        pdf_assets = None

        if ext == ".pdf":
            pdf_pages = extract_pdf_pages(
                raw,
                preserve_layout=preserve_layout,
            )
            pdf_assets = prepare_pdf_asset_stage(
                raw,
                root=root,
                generated_dir=generated_dir,
            )
            if pdf_assets.get("attempted"):
                log(f"PDF images: {pdf_assets['reason']}")
            else:
                log(f"PDF images: SKIPPED — {pdf_assets['reason']}")

            if split_chapters:
                structure_plan = derive_pdf_structure_plan(
                    raw,
                    pdf_pages,
                    preserve_layout=preserve_layout,
                    assets_by_page=pdf_assets.get("assets_by_page") or {},
                )
            prepare_book_navigation(structure_plan)
            body = render_pdf_book_body(
                pdf_pages,
                preserve_layout=preserve_layout,
                explicit_page_headings=page_markers,
                assets_by_page=pdf_assets.get("assets_by_page") or {},
                structure_plan=structure_plan,
            )
        elif ext == ".epub":
            body = pandoc_to_markdown(
                raw,
                from_format="epub",
                ebook_cleanup=True,
            )
            if split_chapters:
                try:
                    toc_entries = epub_toc_entries(raw)
                    structure_plan = derive_epub_structure_plan(
                        raw,
                        body,
                        toc_entries,
                    )
                except Exception as e:
                    structure_plan = {
                        "ok": False,
                        "method": "none",
                        "reason": (
                            f"source-structure analysis failed: "
                            f"{type(e).__name__}: {e}"
                        ),
                        "sections": [],
                        "toc_entries": len(toc_entries),
                        "source_targets": 0,
                        "verse_anchors": 0,
                        "matches": 0,
                        "confidence": 0.0,
                    }
        elif ext in {".mobi", ".azw3"}:
            if split_chapters:
                body, toc_entries, structure_plan = (
                    parse_calibre_ebook_with_structure(
                        raw,
                        split_chapters=True,
                    )
                )
            else:
                body = ebook_to_epub(raw)
        else:
            die(f"unsupported book format: {ext or '(no extension)'}")

        # Assign stable section targets. PDFs were annotated during page
        # rendering; ebooks are annotated only where TOC entries safely match
        # canonical Pandoc headings. Unmatched source structure remains plain
        # Contents metadata rather than risking approximate body edits.
        if ext != ".pdf":
            prepare_book_navigation(structure_plan)
            body = annotate_ebook_navigation(body, toc_entries, structure_plan)

        # Best-effort source structure is retained only as ordered navigation
        # inside the canonical note. Book chapter/index sidecar Markdown is no
        # longer generated; QMD/RAG should consume the canonical full text.
        structure_contents = render_book_structure_contents(structure_plan)
        if structure_contents:
            details = [
                f"method={structure_plan.get('method', 'source-structure')}",
                f"{len(structure_plan.get('sections') or [])} sections",
                f"TOC entries={structure_plan.get('toc_entries', 0)}",
                f"source targets={structure_plan.get('source_targets', 0)}",
            ]
            if structure_plan.get("verse_anchors"):
                details.append(
                    f"verse anchors={structure_plan['verse_anchors']}"
                )
            if structure_plan.get("method") == "heading-fallback":
                details.append(
                    f"match={structure_plan.get('confidence', 0):.0%}"
                )
            log("book structure: EMBEDDED — " + "; ".join(details))
        elif split_chapters:
            plan = structure_plan or {}
            log(
                "book structure: SKIPPED — "
                f"{plan.get('reason', 'no usable source structure')}; "
                f"TOC entries={plan.get('toc_entries', 0)}, "
                f"source targets={plan.get('source_targets', 0)}, "
                f"verse anchors={plan.get('verse_anchors', 0)}, "
                f"heading matches={plan.get('matches', 0)}, "
                f"confidence={plan.get('confidence', 0):.0%}"
            )

        if ext == ".pdf" and pdf_assets is not None:
            try:
                installed = install_pdf_asset_stage(
                    generated_dir=generated_dir,
                    asset_result=pdf_assets,
                )
                if installed and pdf_assets.get("count"):
                    log(
                        f"PDF assets: installed {pdf_assets['count']} file"
                        + ("" if pdf_assets["count"] == 1 else "s")
                        + f" under {vault_rel(generated_dir / 'assets', root)}"
                    )
            except Exception as e:
                log(
                    "PDF assets: ERROR — "
                    f"{type(e).__name__}: {e}; generated Markdown may contain "
                    "missing image embeds"
                )

        extra_lines = [raw_source_line(rel_raw, src.name)]
        if structure_contents:
            extra_lines += ["", structure_contents]

        write_simple_note(
            out,
            [
                ("type", "book"),
                ("source_type", ext.lstrip(".")),
                ("raw_root", raw_loc["name"]),
                ("raw_relpath", raw_loc["relpath"].as_posix()),
                ("parser", processor),
                ("ingested", now_iso()),
            ],
            src.stem,
            body,
            extra="\n".join(extra_lines),
        )
        try:
            removed = remove_legacy_book_structure_sidecars(generated_dir)
            if removed["removed_chapters"] or removed["removed_index"]:
                log(
                    "book structure: removed legacy generated "
                    "chapters/index sidecars"
                )
        except Exception as e:
            log(
                "warning: could not remove legacy generated book structure: "
                f"{type(e).__name__}: {e}"
            )

        ledger_success(
            db,
            kind="book",
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            output_path=vault_rel(out, root),
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? WHERE kind='book' AND sha256=?",
                (raw_loc["name"], raw_loc["relpath"].as_posix(), digest),
            )
        return True
    except Exception as e:
        ledger_failure(
            db,
            kind="book",
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            error=str(e),
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? WHERE kind='book' AND sha256=?",
                (raw_loc["name"], raw_loc["relpath"].as_posix(), digest),
            )
        raise


def ingest_document(
    src: Path,
    root: Path,
    d: dict[str, Path],
    db: sqlite3.Connection,
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
    split_sections: bool = True,
    force: bool = False,
    author_runtime: VisionChainRuntime | None = None,
    source_relpath: Path | None = None,
) -> bool:
    ext = src.suffix.lower()
    if ext not in DOCUMENT_EXTS:
        log(f"skip {src}: not a supported document format")
        return False

    digest = sha256_file(src)
    if not force and ledger_done(db, "document", digest, root):
        log(f"SKIP duplicate document: {src}")
        return False

    raw_dir = d["doc_raw"]

    processor = document_processor(
        ext,
        preserve_layout=preserve_layout,
        page_markers=page_markers,
    )
    raw, _ = import_raw(src, raw_dir, source_relpath=source_relpath)
    rel_raw = vault_rel(raw, root)
    raw_root_name = "vault"
    raw_relpath = raw.relative_to(raw_dir).as_posix()
    default_out = output_note_path(d["documents"], src, digest)
    out = ledger_output(db, "document", digest, root, default_out)
    generated_dir = generated_source_dir(
        d["documents"],
        out,
        sidecar_root=d["document_assets"],
    )

    try:
        structure = None

        pdf_assets = None

        if ext == ".pdf":
            pdf_pages = extract_pdf_pages(
                raw,
                preserve_layout=preserve_layout,
            )
            pdf_assets = prepare_pdf_asset_stage(
                raw,
                root=root,
                generated_dir=generated_dir,
                asset_dir_name="images",
            )
            if pdf_assets.get("attempted"):
                log(f"PDF images: {pdf_assets['reason']}")
            else:
                log(f"PDF images: SKIPPED — {pdf_assets['reason']}")

            body = render_pdf_pages(
                pdf_pages,
                preserve_layout=preserve_layout,
                page_markers=page_markers,
                assets_by_page=pdf_assets.get("assets_by_page") or {},
            )
            if split_sections:
                plan = derive_pdf_structure_plan(
                    raw,
                    pdf_pages,
                    preserve_layout=preserve_layout,
                    assets_by_page=pdf_assets.get("assets_by_page") or {},
                )
                try:
                    structure = build_document_pdf_structure(
                        root=root,
                        full_note=out,
                        generated_dir=generated_dir,
                        raw_path=rel_raw,
                        source_actual_path=raw,
                        raw_root_name=raw_root_name,
                        raw_relpath=raw_relpath,
                        source_name=src.name,
                        document_title=src.stem,
                        plan=plan,
                    )
                    if structure.get("generated"):
                        log(
                            "document structure: GENERATED — "
                            f"method=pdf-outline; {structure['sections']} files; "
                            f"pages={structure['page_count']}; "
                            f"outline entries={structure['outline_entries']}; "
                            f"outline depth={structure['outline_level']}"
                        )
                    else:
                        log(
                            "document structure: SKIPPED — "
                            f"{structure.get('reason', 'unknown reason')}; "
                            f"pages={structure.get('page_count', len(pdf_pages))}; "
                            f"outline entries={structure.get('outline_entries', 0)}"
                        )
                except Exception as e:
                    log(
                        "document structure: ERROR — "
                        f"{type(e).__name__}: {e}; "
                        "full document note will still be written"
                    )
                    structure = None
        elif ext == ".docx":
            body = pandoc_to_markdown(raw, from_format="docx")
        elif ext == ".txt":
            body = raw.read_text(encoding="utf-8", errors="replace")
        else:
            die(f"unsupported document format: {ext or '(no extension)'}")

        if ext == ".pdf" and pdf_assets is not None:
            try:
                installed = install_pdf_asset_stage(
                    generated_dir=generated_dir,
                    asset_result=pdf_assets,
                    asset_dir_name="images",
                )
                if installed and pdf_assets.get("count"):
                    log(
                        f"PDF assets: installed {pdf_assets['count']} file"
                        + ("" if pdf_assets["count"] == 1 else "s")
                        + f" under {vault_rel(generated_dir / 'images', root)}"
                    )
            except Exception as e:
                log(
                    "PDF assets: ERROR — "
                    f"{type(e).__name__}: {e}; generated Markdown may contain "
                    "missing image embeds"
                )

        author_catalog = known_author_catalog(db)
        author_info = infer_author_for_source(
            source_kind="document",
            title=src.stem,
            source_url="",
            source_name=src.name,
            meta={},
            body=body,
            catalog=author_catalog,
            runtime=author_runtime,
            allow_llm=author_runtime is not None,
        )
        if author_info:
            author_catalog_add(
                author_catalog,
                key=author_info["key"],
                display=author_info["display"],
                handle=author_info["handle"],
            )

        extra_lines = [raw_source_line(rel_raw, src.name)]
        if structure and structure.get("generated"):
            index_target = vault_rel(
                structure["index"].with_suffix(""),
                root,
            )
            extra_lines += [
                "",
                f"**Contents:** [[{index_target}|Contents / sections]]",
            ]

        write_simple_note(
            out,
            [
                ("type", "document"),
                ("source_type", ext.lstrip(".")),
                ("raw_root", raw_root_name),
                ("raw_relpath", raw_relpath),
                (
                    "author",
                    author_info["author_value"] if author_info else None,
                ),
                (
                    "author_key",
                    author_info["key"] if author_info else None,
                ),
                ("parser", processor),
                ("ingested", now_iso()),
            ],
            src.stem,
            body,
            extra="\n".join(extra_lines),
        )
        ledger_success(
            db,
            kind="document",
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            output_path=vault_rel(out, root),
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                "WHERE kind='document' AND sha256=?",
                (raw_root_name, raw_relpath, digest),
            )
        return True
    except Exception as e:
        ledger_failure(
            db,
            kind="document",
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            error=str(e),
        )
        raise



AUDIO_COMMAND_EXTS = AUDIO_EXTS | VIDEO_EXTS



def files_from_sources(
    sources: list[str],
    defaults: list[Path],
) -> list[Path]:
    paths = [Path(x).expanduser() for x in sources] if sources else defaults
    files = []
    for p in paths:
        if not p.exists():
            die(f"not found: {p}")
        if p.is_dir():
            files.extend(x for x in p.rglob("*") if x.is_file())
        else:
            files.append(p)
    return sorted(set(x.resolve() for x in files), key=lambda p: str(p).lower())


def book_command(argv, root, d, db):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} book")
    ap.add_argument("sources", nargs="*")
    add_tag_arguments(ap)
    ap.add_argument(
        "--preserve-layout",
        action="store_true",
        help="for PDFs, preserve physical line/column layout instead of prose reflow",
    )
    ap.add_argument(
        "--page-markers",
        action="store_true",
        help="for PDFs, use Markdown page headings instead of the default lightweight `[PDF page N]` landmarks",
    )
    ap.add_argument(
        "--no-chapters",
        action="store_true",
        help=(
            "skip source-structure extraction for PDF/EPUB/MOBI/AZW3; "
            "the legacy option name is retained for compatibility"
        ),
    )
    ap.add_argument(
        "--inspect-structure",
        action="store_true",
        help=(
            "inspect PDF/EPUB/MOBI/AZW3 source structure without writing "
            "or reindexing notes"
        ),
    )
    ap.add_argument(
        "--reindex",
        action="store_true",
        help=(
            "reprocess supplied source(s), or with no paths reprocess the "
            "canonical book raw folder even if already ingested"
        ),
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="backward-compatible alias for --reindex",
    )
    args = ap.parse_args(argv)
    roots = configured_raw_roots(root, "books")

    resolved_inputs = resolved_source_inputs(args.sources, roots)
    import_roots = explicit_import_roots(
        args.sources,
        primary_roots=[item["path"] for item in roots],
    )
    explicit_tags = parse_cli_tags(args.tags)

    files = files_from_resolved_inputs(resolved_inputs)
    supported = [f for f in files if f.suffix.lower() in BOOK_EXTS]
    if not supported:
        print("no unprocessed/supported book files found")
        return

    if args.inspect_structure:
        for f in supported:
            ext = f.suffix.lower()
            print(f"{f.name}:")
            try:
                if ext == ".pdf":
                    pages = extract_pdf_pages(
                        f,
                        preserve_layout=args.preserve_layout,
                    )
                    plan = derive_pdf_structure_plan(
                        f,
                        pages,
                        preserve_layout=args.preserve_layout,
                    )
                    print(
                        "  structure: "
                        + ("USABLE" if plan["ok"] else "NOT GENERATED")
                    )
                    print(f"  method: {plan.get('method', 'pdf-outline')}")
                    print(f"  reason: {plan['reason']}")
                    print(f"  pages: {plan.get('page_count', len(pages))}")
                    print(
                        f"  outline entries: "
                        f"{plan.get('outline_entries', 0)}"
                    )
                    print(
                        f"  outline depth: "
                        f"{plan.get('outline_level')}"
                    )
                    print(
                        f"  output sections: "
                        f"{len(plan.get('sections') or [])}"
                    )
                    continue
                elif ext == ".epub":
                    body = pandoc_to_markdown(
                        f,
                        from_format="epub",
                        ebook_cleanup=True,
                    )
                    toc = epub_toc_entries(f)
                    plan = derive_epub_structure_plan(f, body, toc)
                elif ext in {".mobi", ".azw3"}:
                    body, toc, plan = parse_calibre_ebook_with_structure(
                        f,
                        split_chapters=True,
                    )
                else:
                    print("  structure: unsupported format")
                    continue

                print(
                    "  structure: "
                    + ("USABLE" if plan["ok"] else "NOT GENERATED")
                )
                print(f"  method: {plan.get('method', 'none')}")
                print(f"  reason: {plan['reason']}")
                print(f"  TOC entries: {plan.get('toc_entries', 0)}")
                print(
                    f"  source XHTML targets: "
                    f"{plan.get('source_targets', 0)}"
                )
                print(
                    f"  verse anchors: "
                    f"{plan.get('verse_anchors', 0)}"
                )
                print(
                    f"  output sections: "
                    f"{len(plan.get('sections') or [])}"
                )
                if plan.get("method") == "heading-fallback" or not plan["ok"]:
                    print(
                        f"  heading matches: "
                        f"{plan.get('matches', 0)}"
                    )
                    print(
                        f"  heading confidence: "
                        f"{plan.get('confidence', 0):.0%}"
                    )
            except Exception as e:
                print(
                    f"  structure: ERROR — "
                    f"{type(e).__name__}: {e}"
                )
        return

    if args.sources:
        relocation = reconcile_explicit_book_files(
            db,
            root,
            d,
            roots=roots,
            files=supported,
        )
    else:
        # Bare `book/books` is the deliberate whole-library maintenance +
        # ingestion operation. This is the only ordinary path that crawls all
        # configured book roots.
        relocation = reconcile_book_raw_locators(
            db,
            root,
            d,
            roots=roots,
        )

    if (
        relocation["changed"]
        or relocation["missing"]
        or relocation["duplicates"]
        or relocation["missing_roots"]
    ):
        rows = [
            ("Relocated", relocation["changed"]),
            ("Missing sources", relocation["missing"]),
            ("Duplicate copies ignored", relocation["duplicates"]),
            ("Raw files scanned", relocation["scanned"]),
            ("Hashes computed", relocation["hashed"]),
            ("Hash cache hits", relocation["cache_hits"]),
        ]
        if relocation["missing_roots"]:
            rows.append(
                ("Unavailable roots", ", ".join(relocation["missing_roots"]))
            )
        ui_summary("Book source reconciliation", rows)

    known_digests = relocation.get("digests_by_path") or {}

    processed = skipped = 0
    total = len(supported)
    for i, f in enumerate(supported, 1):
        source_relpath = source_relpath_for_import(f, import_roots)
        tag_specs = effective_source_tags(explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path)
        digest = known_digests.get(str(f.resolve())) or sha256_file(f)
        log(f"{progress_label(i, total)} INGEST book {f.name}")
        if ingest_book(
            f,
            root,
            d,
            db,
            preserve_layout=args.preserve_layout,
            page_markers=args.page_markers,
            split_chapters=not args.no_chapters,
            force=(args.reindex or args.force),
            source_relpath=source_relpath,
            digest=digest,
        ):
            processed += 1
        else:
            skipped += 1
        apply_source_metadata(
            db,
            root,
            d,
            digest=digest,
            tag_specs=tag_specs,
            source_relpath=source_relpath,
        )
    ui_summary(
        "Books",
        [("Found", len(supported)), ("Processed", processed), ("Skipped", skipped)],
    )


def document_command(argv, root, d, db, *, refresh_views=True):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} document")
    ap.add_argument("sources", nargs="*")
    add_tag_arguments(ap)
    ap.add_argument(
        "--preserve-layout",
        action="store_true",
        help="for PDFs, preserve physical line/column layout instead of prose reflow",
    )
    ap.add_argument(
        "--page-markers",
        action="store_true",
        help="for PDFs, retain `## Page N` headings instead of continuous text",
    )
    ap.add_argument(
        "--no-sections",
        action="store_true",
        help=(
            "for PDFs, skip the derived bookmark/section folder and write "
            "only the canonical full document note"
        ),
    )
    ap.add_argument(
        "--inspect-structure",
        action="store_true",
        help="inspect PDF bookmark structure without writing or reindexing notes",
    )
    ap.add_argument(
        "--reindex",
        action="store_true",
        help=(
            "reprocess supplied source(s), or with no paths reprocess the "
            "canonical document raw folder even if already ingested"
        ),
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="backward-compatible alias for --reindex",
    )
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.sources, primary_roots=[d["doc_raw"]]
    )
    explicit_tags = parse_cli_tags(args.tags)

    defaults = [d["doc_raw"]]
    files = files_from_sources(args.sources, defaults)
    supported = [f for f in files if f.suffix.lower() in DOCUMENT_EXTS]
    if not supported:
        print("no unprocessed/supported document files found")
        return

    if args.inspect_structure:
        for f in supported:
            print(f"{f.name}:")
            if f.suffix.lower() != ".pdf":
                print("  structure: not applicable (only PDFs are inspected)")
                continue
            try:
                pages = extract_pdf_pages(
                    f,
                    preserve_layout=args.preserve_layout,
                )
                plan = derive_pdf_structure_plan(
                    f,
                    pages,
                    preserve_layout=args.preserve_layout,
                )
                print(
                    "  structure: "
                    + ("USABLE" if plan["ok"] else "NOT GENERATED")
                )
                print("  method: pdf-outline")
                print(f"  reason: {plan['reason']}")
                print(f"  pages: {plan.get('page_count', len(pages))}")
                print(
                    f"  outline entries: "
                    f"{plan.get('outline_entries', 0)}"
                )
                print(
                    f"  outline depth: "
                    f"{plan.get('outline_level')}"
                )
                print(
                    f"  output sections: "
                    f"{len(plan.get('sections') or [])}"
                )
            except Exception as e:
                print(
                    f"  structure: ERROR — "
                    f"{type(e).__name__}: {e}"
                )
        return

    sync_tweet_note_index(db, root, d, quiet=True)
    author_chain = get_optional_vision_chain(d)
    author_runtime = (
        VisionChainRuntime(author_chain)
        if author_chain
        else None
    )

    processed = skipped = 0
    total = len(supported)
    for i, f in enumerate(supported, 1):
        source_relpath = source_relpath_for_import(f, import_roots)
        tag_specs = effective_source_tags(explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path)
        log(f"{progress_label(i, total)} INGEST document {f.name}")
        if ingest_document(
            f,
            root,
            d,
            db,
            preserve_layout=args.preserve_layout,
            page_markers=args.page_markers,
            split_sections=not args.no_sections,
            force=(args.reindex or args.force),
            author_runtime=author_runtime,
            source_relpath=source_relpath,
        ):
            processed += 1
        else:
            skipped += 1
        apply_source_metadata(db, root, d, digest=sha256_file(f), tag_specs=tag_specs, source_relpath=source_relpath)
    ui_summary(
        "Documents",
        [("Found", len(supported)), ("Processed", processed), ("Skipped", skipped)],
    )
    if refresh_views and processed:
        auto_refresh_author_views(db, root, d)



# ---------------------------------------------------------------------------
# Cross-source author views
# ---------------------------------------------------------------------------

AUTHOR_VIEW_GENERATOR = "ingest-source-author-view-v1"


def source_note_title(path: Path, meta: dict, body: str) -> str:
    title = first_meta_string(meta.get("title"))
    if title:
        return title

    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem


def source_note_date(meta: dict) -> str:
    for key in ("published", "date", "created", "ingested"):
        value = first_meta_string(meta.get(key))
        if value:
            return value
    return ""


def upsert_author_source_index(
    db: sqlite3.Connection,
    root: Path,
    path: Path,
    source_kind: str,
    author_info: dict | None,
    *,
    meta: dict,
    body: str,
) -> None:
    st = path.stat()
    note_path = vault_rel(path, root)
    title = source_note_title(path, meta, body)
    source_url = (
        first_meta_string(meta.get("source"))
        or first_meta_string(meta.get("url"))
        or first_meta_string(meta.get("source_url"))
    )

    with db:
        db.execute(
            """INSERT INTO author_source_index
               (note_path,mtime_ns,size_bytes,source_kind,author_key,
                author_display,author_handle,title,source_url,source_date,
                resolution_method,confidence,indexed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(note_path) DO UPDATE SET
                 mtime_ns=excluded.mtime_ns,
                 size_bytes=excluded.size_bytes,
                 source_kind=excluded.source_kind,
                 author_key=excluded.author_key,
                 author_display=excluded.author_display,
                 author_handle=excluded.author_handle,
                 title=excluded.title,
                 source_url=excluded.source_url,
                 source_date=excluded.source_date,
                 resolution_method=excluded.resolution_method,
                 confidence=excluded.confidence,
                 indexed_at=excluded.indexed_at""",
            (
                note_path,
                int(st.st_mtime_ns),
                int(st.st_size),
                source_kind,
                author_info["key"] if author_info else None,
                author_info["display"] if author_info else None,
                author_info["handle"] if author_info else None,
                title,
                source_url or None,
                source_note_date(meta) or None,
                author_info["method"] if author_info else None,
                float(author_info["confidence"]) if author_info else None,
                now_iso(),
            ),
        )


def author_source_paths(d: dict[str, Path]) -> list[tuple[str, Path]]:
    result = []

    # Canonical document notes live only at documents/*.md.
    for path in sorted(d["documents"].glob("*.md")):
        result.append(("document", path))

    # Web Clipper may use subdirectories, so scan recursively.
    for path in sorted(d["websites"].rglob("*.md")):
        result.append(("website", path))

    return result


def sync_author_source_index(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    *,
    runtime: VisionChainRuntime | None,
    force: bool = False,
    allow_llm: bool = True,
    selected: list[tuple[str, Path]] | None = None,
) -> dict:
    existing = {
        row["note_path"]: row
        for row in db.execute(
            "SELECT * FROM author_source_index"
        ).fetchall()
    }

    catalog = known_author_catalog(db)
    seen = set()
    checked = changed = inferred = unresolved = deleted = 0

    sources = author_source_paths(d) if selected is None else selected
    for source_kind, path in sources:
        try:
            st = path.stat()
        except FileNotFoundError:
            continue

        checked += 1
        note_path = vault_rel(path, root)
        seen.add(note_path)
        old = existing.get(note_path)

        if (
            not force
            and old
            and int(old["mtime_ns"]) == int(st.st_mtime_ns)
            and int(old["size_bytes"]) == int(st.st_size)
        ):
            continue

        meta, body = parse_frontmatter_rich(path)
        title = source_note_title(path, meta, body)
        source_url = (
            first_meta_string(meta.get("source"))
            or first_meta_string(meta.get("url"))
            or first_meta_string(meta.get("source_url"))
        )

        author_info = infer_author_for_source(
            source_kind=source_kind,
            title=title,
            source_url=source_url,
            source_name=path.name,
            meta=meta,
            body=body,
            catalog=catalog,
            runtime=runtime,
            allow_llm=allow_llm,
        )

        # Generated document notes are ours to maintain. Backfill author
        # metadata on existing documents, but never mutate Web Clipper notes.
        if (
            source_kind == "document"
            and author_info
            and (
                not first_meta_string(meta.get("author"))
                or not first_meta_string(meta.get("author_key"))
            )
        ):
            update_frontmatter_fields(
                path,
                {
                    "author": author_info["author_value"],
                    "author_key": author_info["key"],
                },
            )
            meta, body = parse_frontmatter_rich(path)

        upsert_author_source_index(
            db,
            root,
            path,
            source_kind,
            author_info,
            meta=meta,
            body=body,
        )
        changed += 1

        if author_info:
            inferred += 1
            author_catalog_add(
                catalog,
                key=author_info["key"],
                display=author_info["display"],
                handle=author_info["handle"],
            )
        else:
            unresolved += 1

    stale = set(existing) - seen if selected is None else set()
    if stale:
        with db:
            db.executemany(
                "DELETE FROM author_source_index WHERE note_path=?",
                [(path,) for path in stale],
            )
        deleted = len(stale)

    return {
        "checked": checked,
        "changed": changed,
        "inferred": inferred,
        "unresolved": unresolved,
        "deleted": deleted,
    }


def safe_note_link(note_path: str, title: str) -> str:
    rel = Path(note_path).with_suffix("").as_posix()
    alias = (title or Path(note_path).stem).replace("|", "¦")
    if obsidian_embed_path_safe(rel):
        return f"[[{rel}|{alias}]]"
    display = note_path.replace("\r", " ").replace("\n", " ↵ ")
    return f"`{display}`"


def author_view_title(item: dict) -> str:
    display = (item.get("display") or "").strip()
    handle = norm_handle(item.get("handle"))
    if display and handle and handle.lower() not in display.lower():
        return f"{display} ({handle})"
    return display or handle or item["key"]


def build_author_view_data(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
) -> dict[str, dict]:
    views: dict[str, dict] = {}
    catalog = known_author_catalog(db)

    def ensure(key: str) -> dict:
        key = normalize_author_key(key)
        base = catalog.get(key) or {
            "key": key,
            "display": "",
            "handle": "",
        }
        return views.setdefault(
            key,
            {
                "key": key,
                "display": base.get("display") or "",
                "handle": base.get("handle") or "",
                "tweet_years": [],
                "documents": [],
                "websites": [],
            },
        )

    # Reuse the existing generated author/year tweet pages. This makes the
    # cross-source author view a composition layer rather than another tweet
    # renderer.
    for year_path in sorted(d["tweet_authors"].glob("*/*.md")):
        meta = parse_frontmatter(year_path)
        key = (
            normalize_twitter_author_key(meta.get("author_key"))
            or normalize_twitter_author_key(
                year_path.parent.name
            )
        )
        if not key:
            continue

        view = ensure(key)
        display = (meta.get("author") or "").strip()
        if display and display != "Unknown" and not view["display"]:
            view["display"] = display
        if not view["handle"]:
            view["handle"] = f"@{key}"

        view["tweet_years"].append({
            "year": (meta.get("year") or year_path.stem),
            "note_path": vault_rel(year_path, root),
        })

    for row in db.execute(
        """SELECT *
             FROM author_source_index
            WHERE coalesce(author_key,'')<>''
            ORDER BY source_kind,source_date,note_path"""
    ).fetchall():
        key = normalize_author_key(row["author_key"])
        if not key:
            continue
        view = ensure(key)
        if not view["display"] and row["author_display"]:
            view["display"] = row["author_display"]
        if not view["handle"] and row["author_handle"]:
            view["handle"] = norm_handle(row["author_handle"])
        entry = {
            "note_path": row["note_path"],
            "title": row["title"],
            "date": row["source_date"] or "",
            "url": row["source_url"] or "",
        }
        if row["source_kind"] == "document":
            view["documents"].append(entry)
        elif row["source_kind"] == "website":
            view["websites"].append(entry)

    return views



def render_author_view(view: dict) -> str:
    title = author_view_title(view)
    fields = [
        ("type", "author-view"),
        ("author_key", view["key"]),
        ("author", title),
        ("generated_by", AUTHOR_VIEW_GENERATOR),
        ("generated_at", now_iso()),
    ]
    lines = [
        frontmatter(fields).rstrip(),
        "",
        f"# {title}",
        "",
    ]

    # Put the comparatively short, high-value long-form material first.
    for label, key in (
        ("Documents", "documents"),
        ("Websites", "websites"),
    ):
        items = sorted(
            view[key],
            key=lambda x: (x["date"] or "9999", x["title"].lower()),
        )
        lines.append(f"## {label} ({len(items)})")
        lines.append("")
        if not items:
            lines += ["_None indexed._", ""]
            continue

        for item in items:
            link = safe_note_link(item["note_path"], item["title"])
            date = f" — {item['date'][:10]}" if item["date"] else ""
            lines.append(f"- {link}{date}")
        lines.append("")

    # The yearly pages already contain the full tweet material. Link to those
    # canonical aggregates rather than duplicating/transcluding hundreds of
    # tweets into this cross-source navigation page.
    tweet_years = sorted(
        view["tweet_years"],
        key=lambda x: x["year"],
    )
    lines.append(f"## Tweets ({len(tweet_years)} yearly views)")
    lines.append("")
    if tweet_years:
        for item in tweet_years:
            rel = Path(item["note_path"]).with_suffix("").as_posix()
            year = item["year"]
            lines.append(f"- [[{rel}|{year}]]")
        lines.append("")
    else:
        lines += ["_None indexed._", ""]

    return "\n".join(lines).rstrip() + "\n"



def rebuild_author_views(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
) -> dict:
    views = build_author_view_data(db, root, d)
    current_paths = set()

    for key, view in sorted(views.items()):
        if not (
            view["tweet_years"]
            or view["documents"]
            or view["websites"]
        ):
            continue
        path = d["author_views"] / f"{clean_filename(key, 100)}.md"
        current_paths.add(path.resolve())
        atomic_write(path, render_author_view(view))

    removed = 0
    for path in d["author_views"].glob("*.md"):
        if path.resolve() in current_paths:
            continue
        meta, _ = parse_frontmatter_rich(path)
        if first_meta_string(meta.get("generated_by")) == AUTHOR_VIEW_GENERATOR:
            path.unlink()
            removed += 1

    return {
        "views": len(current_paths),
        "removed": removed,
    }


def auto_refresh_author_views(
    db: sqlite3.Connection,
    root: Path,
    d: dict[str, Path],
    *, stream=None,
) -> dict:
    """
    Refresh generated cross-source author navigation after relevant mutations.

    This path is intentionally deterministic: ingestion must not unexpectedly
    invoke an LLM merely to keep generated views current. Explicit
    `ingest-source views` remains available for LLM-assisted author resolution.
    """
    tweet_sync = sync_tweet_note_index(db, root, d, quiet=True)
    tweet_groups = None
    if (
        tweet_sync["changed"]
        or tweet_sync["deleted"]
        or tweet_sync["invalidated"]
    ):
        # Plugin notes are written directly into tweets/posts by Obsidian, so
        # they may change without an ingest-source tweet command running. Keep
        # the generated tweet author/year layer in sync before composing the
        # cross-source author views.
        tweet_groups = rebuild_tweet_index(root, d, db)

    sync = sync_author_source_index(
        db,
        root,
        d,
        runtime=None,
        force=False,
        allow_llm=False,
    )
    built = rebuild_author_views(db, root, d)
    rows = [("Generated", built["views"])]
    if tweet_groups is not None:
        rows.append(("Tweet author/year views", tweet_groups))
    if sync["changed"]:
        rows.append(("Sources indexed", sync["changed"]))
    if sync["deleted"]:
        rows.append(("Sources removed", sync["deleted"]))
    if built["removed"]:
        rows.append(("Stale removed", built["removed"]))
    ui_summary("Author views", rows, stream=stream if stream is not None else sys.stdout)
    return {
        "tweet_sync": tweet_sync,
        "tweet_groups": tweet_groups,
        "sync": sync,
        "built": built,
    }


def views_command(argv, root, d, db):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} views")
    ap.add_argument(
        "--reindex-authors",
        action="store_true",
        help="re-resolve author metadata even for unchanged documents/websites",
    )
    ap.add_argument(
        "--no-llm",
        action="store_true",
        help="use only deterministic/frontmatter author matching",
    )
    args = ap.parse_args(argv)

    tweet_sync = sync_tweet_note_index(db, root, d, quiet=True)
    tweet_groups = rebuild_tweet_index(root, d, db)

    chain = [] if args.no_llm else get_optional_vision_chain(d)
    runtime = VisionChainRuntime(chain) if chain else None

    sync = sync_author_source_index(
        db,
        root,
        d,
        runtime=runtime,
        force=args.reindex_authors,
        allow_llm=not args.no_llm,
    )
    built = rebuild_author_views(db, root, d)

    rows = [
        ("Generated", built["views"]),
        ("Tweet notes parsed", tweet_sync["changed"]),
        ("Tweet author/year views", tweet_groups),
        ("Sources indexed", sync["changed"]),
        ("With author", sync["inferred"]),
        ("Unresolved", sync["unresolved"]),
    ]
    if built["removed"]:
        rows.append(("Stale removed", built["removed"]))
    ui_summary("Author views", rows)



# ---------------------------------------------------------------------------
# Audio/video/YouTube/image ingestion
# ---------------------------------------------------------------------------

def clean_vtt(path: Path) -> str:
    return clean_vtt_text(path.read_text(errors="replace"))


def clean_vtt_text(text: str) -> str:
    raw = re.sub(r"<[^>]+>", "", text)
    out, prev = [], None
    for line in raw.splitlines():
        line = html.unescape(line).strip()
        if (
            not line
            or line == "WEBVTT"
            or "-->" in line
            or re.fullmatch(r"\d+", line)
        ):
            continue
        if line.startswith(("Kind:", "Language:", "NOTE ")) or line == prev:
            continue
        out.append(line)
        prev = line
    return "\n".join(out).strip()


def choose_caption(meta, language="en"):
    for kind, field in (("manual", "subtitles"), ("auto", "automatic_captions")):
        tracks = meta.get(field) or {}
        preferred = (language, language + "-orig")
        if language == "en":
            preferred = ("en", "en-US", "en-GB", "en-orig")
        for key in (*preferred, *tracks):
            if key in tracks and (key == language or key.startswith(language + "-")):
                return kind, key
    return None


def youtube_metadata(url):
    return json.loads(run(["yt-dlp", "--ignore-config", "--no-playlist", "--dump-single-json",
                           "--skip-download", "--no-warnings", "--", url], capture=True).stdout)


def download_caption(url, caption, directory):
    kind, language = caption
    flag = "--write-subs" if kind == "manual" else "--write-auto-subs"
    run(["yt-dlp", "--ignore-config", "--no-playlist", "--skip-download", flag,
         "--sub-langs", language, "--sub-format", "vtt", "--output",
         str(directory / "%(id)s.%(ext)s"), "--", url], capture=True)
    tracks = list(directory.glob("*.vtt"))
    if len(tracks) != 1:
        raise ValueError("no unique subtitle track downloaded")
    return tracks[0]


def obsidian_source_link(vault_relative_path: str, label: str | None = None) -> str:
    """Render a vault-local source file as a clickable Obsidian wikilink."""
    return raw_source_line(vault_relative_path, label)


def write_simple_note(path: Path, fields, title, body, extra=""):
    fields = merge_preserved_note_fields(path, fields)
    content = frontmatter(fields) + f"# {title}\n\n"
    if extra:
        content += extra.rstrip() + "\n\n"
    content += body.strip() + "\n"
    atomic_write(path, content)
    ui_output_path(path)


def transcribe(
    src: Path,
    root: Path,
    raw_dir: Path,
    parsed_dir: Path,
    kind: str,
    db: sqlite3.Connection,
    *,
    language: str | None = None,
    force: bool = False,
    continuous_context: bool = False,
    source_relpath: Path | None = None,
) -> bool:
    require("mlx_whisper", "Install with `pipx install mlx-whisper`.")
    digest = sha256_file(src)
    language_key = (language or "auto").strip() or "auto"
    context_key = "continuous" if continuous_context else "independent"
    processor = (
        f"mlx-whisper:{WHISPER_MODEL}:lang={language_key}:"
        f"context={context_key}:{PROCESSOR_VERSIONS[kind]}"
    )

    existing = ledger_get(db, kind, digest)
    if (
        not force
        and existing
        and existing["processed_at"]
        and not existing["error"]
        and existing["processor"] == processor
        and (
            not existing["output_path"]
            or (root / existing["output_path"]).exists()
        )
    ):
        log(
            f"SKIP duplicate {kind}: {src.name} "
            f"(language={language_key})"
        )
        return False

    raw, _ = import_raw(src, raw_dir, source_relpath=source_relpath)
    rel_raw = vault_rel(raw, root)
    default_out = parsed_dir / f"{clean_filename(src.stem)}-{digest[:10]}.md"
    out = ledger_output(db, kind, digest, root, default_out)

    try:
        with tempfile.TemporaryDirectory() as td:
            cmd = [
                "mlx_whisper",
                str(raw),
                "--model",
                WHISPER_MODEL,
                "--output-dir",
                td,
                "--output-name",
                "transcript",
                "--output-format",
                "txt",
                "--verbose",
                "False",
                "--condition-on-previous-text",
                "True" if continuous_context else "False",
            ]
            if language_key.lower() not in {"auto", "none"}:
                cmd += ["--language", language_key]
            run(cmd)
            text = (Path(td) / "transcript.txt").read_text(errors="replace")

        write_simple_note(
            out,
            [
                ("type", "transcript"),
                ("source_type", kind),
                ("raw_root", "vault"),
                ("raw_relpath", raw.relative_to(raw_dir).as_posix()),
                ("transcription_model", WHISPER_MODEL),
                ("transcription_language", language_key),
                (
                    "transcription_continuous_context",
                    continuous_context,
                ),
                ("ingested", now_iso()),
            ],
            src.stem,
            text,
            extra=raw_source_line(
                rel_raw,
                src.name,
                actual_path=raw,
            ),
        )
        ledger_success(
            db,
            kind=kind,
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            output_path=vault_rel(out, root),
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                "WHERE kind=? AND sha256=?",
                ("vault", raw.relative_to(raw_dir).as_posix(), kind, digest),
            )
        return True
    except Exception as e:
        ledger_failure(
            db,
            kind=kind,
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            error=str(e),
        )
        raise



VTT_TIMING_RE = re.compile(
    r"^\s*(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})"
    r"\s+-->\s+"
    r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})"
    r"(?:\s+.*)?$"
)

VTT_PARAGRAPH_GAP_SECONDS = 3.0


def vtt_time_seconds(value: str) -> float:
    value = value.replace(",", ".")
    parts = value.split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours = "0"
        minutes, seconds = parts
    else:
        raise ValueError(f"invalid VTT timestamp: {value}")
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + float(seconds)
    )


def clean_vtt_cue_text(lines: list[str]) -> str:
    text = "\n".join(lines)

    # Ruby annotation text is pronunciation metadata; keep the base text only.
    text = re.sub(r"<rt\b[^>]*>.*?</rt>", "", text, flags=re.I | re.S)
    text = re.sub(r"<rp\b[^>]*>.*?</rp>", "", text, flags=re.I | re.S)

    # Strip VTT/HTML cue markup while retaining visible text.
    text = re.sub(r"</?[^>]+>", "", text)
    text = html.unescape(text)

    # Cue line wrapping is layout, not prose structure.
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_webvtt(text: str) -> list[dict]:
    """
    Parse useful cue text and timing while discarding subtitle-file metadata.
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    if lines and lines[0].strip().upper().startswith("WEBVTT"):
        lines = lines[1:]

    # WebVTT cue blocks are separated by one or more blank lines.
    blocks = re.split(r"\n[ \t]*\n+", "\n".join(lines).strip())
    cues = []

    for block in blocks:
        raw_lines = [x.rstrip() for x in block.split("\n")]
        meaningful = [x for x in raw_lines if x.strip()]
        if not meaningful:
            continue

        first = meaningful[0].strip()
        if (
            first.startswith("NOTE")
            or first == "STYLE"
            or first.startswith("STYLE ")
            or first == "REGION"
            or first.startswith("REGION ")
        ):
            continue

        timing_index = None
        timing_match = None
        for i, line in enumerate(raw_lines):
            m = VTT_TIMING_RE.match(line)
            if m:
                timing_index = i
                timing_match = m
                break

        if timing_index is None or timing_match is None:
            # Header metadata such as Kind:/Language: is not prose.
            continue

        cue_text = clean_vtt_cue_text(raw_lines[timing_index + 1:])
        if not cue_text:
            continue

        cues.append({
            "start": vtt_time_seconds(timing_match.group("start")),
            "end": vtt_time_seconds(timing_match.group("end")),
            "text": cue_text,
        })

    return cues


def subtitle_overlap_trim(previous: str, current: str) -> str:
    """
    Remove only substantial rolling-caption overlap.

    Require at least two repeated words so legitimate rhetorical repetitions
    such as `Forward,` -> `forward, down!` are preserved.
    """
    prev_words = previous.split()
    cur_words = current.split()
    max_n = min(12, len(prev_words), len(cur_words))

    def norm(word: str) -> str:
        return re.sub(r"^\W+|\W+$", "", word, flags=re.UNICODE).casefold()

    for n in range(max_n, 1, -1):
        a = [norm(x) for x in prev_words[-n:]]
        b = [norm(x) for x in cur_words[:n]]
        if a and a == b and all(a):
            return " ".join(cur_words[n:]).strip()

    return current


def webvtt_to_prose(
    text: str,
    *,
    paragraph_gap: float = VTT_PARAGRAPH_GAP_SECONDS,
) -> str:
    cues = parse_webvtt(text)
    if not cues:
        return ""

    paragraphs = []
    current = []
    previous_end = None
    previous_text = None

    for cue in cues:
        cue_text = cue["text"]

        overlaps_previous = (
            previous_end is not None
            and cue["start"] < previous_end
        )

        # Rolling/generated captions often repeat or extend text while their
        # cue intervals overlap. Only de-duplicate in that case. Separate
        # non-overlapping repetitions are real transcript content.
        if (
            overlaps_previous
            and previous_text is not None
            and cue_text.casefold() == previous_text.casefold()
        ):
            previous_end = max(previous_end, cue["end"])
            continue

        if overlaps_previous and previous_text:
            trimmed = subtitle_overlap_trim(previous_text, cue_text)
            if trimmed:
                cue_text = trimmed
            else:
                previous_end = max(previous_end, cue["end"])
                continue

        gap = (
            cue["start"] - previous_end
            if previous_end is not None
            else None
        )

        if current and gap is not None and gap >= paragraph_gap:
            paragraphs.append(" ".join(current).strip())
            current = []

        current.append(cue_text)
        previous_text = cue["text"]
        previous_end = cue["end"]

    if current:
        paragraphs.append(" ".join(current).strip())

    return "\n\n".join(p for p in paragraphs if p).strip()


def ingest_vtt(
    src: Path,
    root: Path,
    raw_dir: Path,
    parsed_dir: Path,
    db: sqlite3.Connection,
    *,
    source_relpath: Path | None = None,
) -> bool:
    digest = sha256_file(src)
    kind = "vtt"

    if ledger_done(db, kind, digest, root):
        log(f"SKIP duplicate vtt: {src}")
        return False

    raw, _ = import_raw(src, raw_dir, digest, source_relpath=source_relpath)
    rel_raw = vault_rel(raw, root)
    processor = f"vtt-clean:{PROCESSOR_VERSIONS['vtt']}"
    default_out = (
        parsed_dir
        / f"{clean_filename(src.stem)}-{digest[:10]}.md"
    )
    out = ledger_output(db, kind, digest, root, default_out)

    try:
        original = raw.read_text(encoding="utf-8", errors="replace")
        body = webvtt_to_prose(original)
        if not body:
            raise RuntimeError(
                f"no usable subtitle cues found in {src.name}"
            )

        write_simple_note(
            out,
            [
                ("type", "transcript"),
                ("source_type", "vtt"),
                ("raw_root", "vault"),
                ("raw_relpath", raw.relative_to(raw_dir).as_posix()),
                ("processor", processor),
                ("ingested", now_iso()),
            ],
            src.stem,
            body,
            extra=raw_source_line(
                rel_raw,
                src.name,
                actual_path=raw,
            ),
        )

        ledger_success(
            db,
            kind=kind,
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            output_path=vault_rel(out, root),
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                "WHERE kind=? AND sha256=?",
                ("vault", raw.relative_to(raw_dir).as_posix(), kind, digest),
            )
        return True
    except Exception as e:
        ledger_failure(
            db,
            kind=kind,
            digest=digest,
            raw_path=rel_raw,
            original_path=str(src.resolve()),
            processor=processor,
            error=str(e),
        )
        raise



def generic_ocr(
    src: Path,
    root: Path,
    d: dict[str, Path],
    db: sqlite3.Connection,
    *,
    source_relpath: Path | None = None,
) -> bool:
    require("mac-ocr", "Install with `npm install -g mac-ocr`.")
    digest = sha256_file(src)
    # A mixed-clipping classification may already have routed this exact image
    # here as generic_image. Do not OCR it a second time.
    if ledger_done(db, "generic_image", digest, root):
        log(f"SKIP duplicate image: {src}")
        return False

    raw, _ = import_raw(src, d["image_raw"], source_relpath=source_relpath)
    rel = vault_rel(raw, root)
    processor = f"mac-ocr:{PROCESSOR_VERSIONS['image_ocr']}"
    default_out = d["images"] / f"{clean_filename(src.stem)}-{digest[:10]}.md"
    out = ledger_output(db, "generic_image", digest, root, default_out)

    try:
        text = (
            run(["mac-ocr", str(raw)], capture=True).stdout.strip()
            or "_No text recognized._"
        )
        write_simple_note(
            out,
            [
                ("type", "image"),
                ("raw_root", "vault"),
                ("raw_relpath", raw.relative_to(d["image_raw"]).as_posix()),
                ("ocr", processor),
                ("ingested", now_iso()),
            ],
            src.stem,
            text,
            (
                raw_source_line(rel, src.name, actual_path=raw)
                + "\n\n"
                + f"![[{rel}]]"
            ),
        )
        ledger_success(
            db,
            kind="generic_image",
            digest=digest,
            raw_path=rel,
            original_path=str(src.resolve()),
            processor=processor,
            output_path=vault_rel(out, root),
        )
        with db:
            db.execute(
                "UPDATE ingest_files SET raw_root=?,raw_relpath=? "
                "WHERE kind='generic_image' AND sha256=?",
                (
                    "vault",
                    raw.relative_to(d["image_raw"]).as_posix(),
                    digest,
                ),
            )
        return True
    except Exception as e:
        ledger_failure(
            db,
            kind="generic_image",
            digest=digest,
            raw_path=rel,
            original_path=str(src.resolve()),
            processor=processor,
            error=str(e),
        )
        raise



def ingest_youtube(
    url: str,
    root: Path,
    d: dict[str, Path],
    db: sqlite3.Connection,
) -> bool:
    require("yt-dlp", "Install with `brew install yt-dlp`.")

    meta = youtube_metadata(url)

    title = meta.get("title") or meta.get("id") or "youtube"
    vid = meta.get("id", "")
    source_id = f"youtube:{vid or url}"
    digest = sha256_text(source_id)
    if ledger_done(db, "youtube", digest, root):
        log(f"SKIP duplicate YouTube source: {url}")
        return False

    caption = choose_caption(meta)

    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)

            if caption:
                caption_kind, lang = caption
                body = webvtt_to_prose(download_caption(url, caption, td).read_text(encoding="utf-8-sig"))
                method = f"youtube-{caption_kind}-captions:{lang}"
            else:
                require(
                    "mlx_whisper",
                    "Install with `pipx install mlx-whisper`.",
                )
                require("ffmpeg", "Install with `brew install ffmpeg`.")

                run([
                    "yt-dlp",
                    "-x",
                    "--audio-format",
                    "m4a",
                    "--output",
                    str(td / "audio.%(ext)s"),
                    url,
                ])

                audio = next(
                    x for x in td.iterdir() if x.name.startswith("audio.")
                )

                run([
                    "mlx_whisper",
                    str(audio),
                    "--model",
                    WHISPER_MODEL,
                    "--output-dir",
                    str(td),
                    "--output-name",
                    "transcript",
                    "--output-format",
                    "txt",
                    "--verbose",
                    "False",
                    "--condition-on-previous-text",
                    "False",
                ])

                body = (td / "transcript.txt").read_text(errors="replace")
                method = f"whisper:{WHISPER_MODEL}:context=independent"

        if not body.strip():
            raise ValueError("YouTube transcript contains no readable text")

        default_out = (
            d["transcript_youtube"]
            / f"{clean_filename(title)}-{vid}.md"
        )
        out = ledger_output(db, "youtube", digest, root, default_out)

        write_simple_note(
            out,
            [
                ("type", "transcript"),
                ("source_type", "youtube"),
                ("title", title),
                ("channel", meta.get("channel") or meta.get("uploader")),
                ("source_url", url),
                ("transcription_method", method),
                ("ingested", now_iso()),
            ],
            title,
            body,
            f"Source: {url}",
        )
        ledger_success(
            db,
            kind="youtube",
            digest=digest,
            raw_path=url,
            original_path=url,
            processor=(
                f"{method}:{PROCESSOR_VERSIONS['youtube']}"
            ),
            output_path=vault_rel(out, root),
            source_id=source_id,
        )
        return True
    except Exception as e:
        ledger_failure(
            db,
            kind="youtube",
            digest=digest,
            raw_path=url,
            original_path=url,
            processor=f"youtube:{PROCESSOR_VERSIONS['youtube']}",
            error=str(e),
            source_id=source_id,
        )
        raise



def is_youtube(s):
    try:
        host = urlparse(s).netloc.lower()
        return host.endswith("youtube.com") or host.endswith("youtu.be")
    except Exception:
        return False


def audio_command(argv, root, d, db):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} audio")
    ap.add_argument("sources", nargs="*")
    add_tag_arguments(ap)
    ap.add_argument(
        "--language",
        default=None,
        help=(
            "force Whisper spoken language (for example en, it, English); "
            "omit or use 'auto' for automatic detection"
        ),
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="retranscribe even if the same source/configuration already succeeded",
    )
    ap.add_argument(
        "--continuous-context",
        action="store_true",
        help=(
            "feed each Whisper window's decoded text into the next window; "
            "off by default to reduce repetition/hallucination loops"
        ),
    )
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.sources, primary_roots=[d["transcript_raw"]]
    )
    explicit_tags = parse_cli_tags(args.tags)

    scan_dirs = [d["transcript_raw"]]
    files = files_from_sources(args.sources, scan_dirs)

    # The explicit audio workflow is semantic, not purely extension-based.
    # Audio-only downloads are frequently packaged in MP4/MOV/WebM containers.
    # If such a file is placed in transcripts/raw or passed to `audio`, transcribe its
    # audio track and store the result as an audio transcript.
    files = [
        f for f in files
        if f.suffix.lower() in AUDIO_COMMAND_EXTS
    ]

    if not files:
        ui_section("Audio")
        ui_note("no supported media files found")
        ui_kv("Scanned", vault_rel(d["transcript_raw"], root))
        ui_kv("Accepted", ", ".join(sorted(AUDIO_COMMAND_EXTS)))
        return

    processed = skipped = 0
    total = len(files)
    for i, f in enumerate(files, 1):
        source_relpath = source_relpath_for_import(f, import_roots)
        tag_specs = effective_source_tags(explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path)
        log(f"{progress_label(i, total)} TRANSCRIBE audio {f.name}")
        if transcribe(
            f,
            root,
            d["transcript_raw"],
            d["transcript_audio"],
            "audio",
            db,
            language=args.language,
            force=args.force,
            continuous_context=args.continuous_context,
            source_relpath=source_relpath,
        ):
            processed += 1
        else:
            skipped += 1
        apply_source_metadata(db, root, d, digest=sha256_file(f), tag_specs=tag_specs, source_relpath=source_relpath)

    ui_summary(
        "Audio",
        [("Found", len(files)), ("Processed", processed), ("Skipped", skipped)],
    )


def video_command(argv, root, d, db):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} video")
    ap.add_argument("sources", nargs="*")
    add_tag_arguments(ap)
    ap.add_argument(
        "--language",
        default=None,
        help=(
            "force Whisper spoken language (for example en, it, English); "
            "omit or use 'auto' for automatic detection"
        ),
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="retranscribe even if the same source/configuration already succeeded",
    )
    ap.add_argument(
        "--continuous-context",
        action="store_true",
        help=(
            "feed each Whisper window's decoded text into the next window; "
            "off by default to reduce repetition/hallucination loops"
        ),
    )
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.sources, primary_roots=[d["transcript_raw"]]
    )
    explicit_tags = parse_cli_tags(args.tags)

    files = files_from_sources(
        args.sources,
        [d["transcript_raw"]],
    )
    files = [f for f in files if f.suffix.lower() in VIDEO_EXTS]

    if not files:
        ui_section("Video")
        ui_note("no supported video files found")
        ui_kv("Scanned", vault_rel(d["transcript_raw"], root))
        return

    processed = skipped = 0
    total = len(files)
    for i, f in enumerate(files, 1):
        source_relpath = source_relpath_for_import(f, import_roots)
        tag_specs = effective_source_tags(explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path)
        log(f"{progress_label(i, total)} TRANSCRIBE video {f.name}")
        if transcribe(
            f,
            root,
            d["transcript_raw"],
            d["transcript_video"],
            "video",
            db,
            language=args.language,
            force=args.force,
            continuous_context=args.continuous_context,
            source_relpath=source_relpath,
        ):
            processed += 1
        else:
            skipped += 1
        apply_source_metadata(db, root, d, digest=sha256_file(f), tag_specs=tag_specs, source_relpath=source_relpath)

    ui_summary(
        "Video",
        [("Found", len(files)), ("Processed", processed), ("Skipped", skipped)],
    )



def subtitles_command(argv, root, d, db):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} subtitles")
    ap.add_argument("sources", nargs="*")
    add_tag_arguments(ap)
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.sources, primary_roots=[d["transcript_raw"]]
    )
    explicit_tags = parse_cli_tags(args.tags)

    files = files_from_sources(
        args.sources,
        [d["transcript_raw"]],
    )
    files = [f for f in files if f.suffix.lower() in VTT_EXTS]

    if not files:
        ui_section("Subtitles")
        ui_note("no .vtt files found")
        ui_kv("Scanned", vault_rel(d["transcript_raw"], root))
        return

    processed = skipped = 0
    total = len(files)
    for i, f in enumerate(files, 1):
        source_relpath = source_relpath_for_import(f, import_roots)
        tag_specs = effective_source_tags(explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path)
        log(f"{progress_label(i, total)} INGEST subtitles {f.name}")
        if ingest_vtt(
            f,
            root,
            d["transcript_raw"],
            d["transcript_subtitles"],
            db,
            source_relpath=source_relpath,
        ):
            processed += 1
        else:
            skipped += 1
        apply_source_metadata(db, root, d, digest=sha256_file(f), tag_specs=tag_specs, source_relpath=source_relpath)

    ui_summary(
        "Subtitles",
        [("Found", len(files)), ("Processed", processed), ("Skipped", skipped)],
    )



def images_command(argv, root, d, db):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} images")
    ap.add_argument("sources", nargs="*")
    add_tag_arguments(ap)
    args = ap.parse_args(argv)
    import_roots = explicit_import_roots(
        args.sources, primary_roots=[d["image_raw"]]
    )
    explicit_tags = parse_cli_tags(args.tags)
    images = discover_images(
        [Path(x) for x in args.sources] if args.sources else [d["image_raw"]]
    )
    processed = skipped = 0
    total = len(images)
    for i, f in enumerate(images, 1):
        source_relpath = source_relpath_for_import(f, import_roots)
        tag_specs = effective_source_tags(explicit_tags, relpath=source_relpath, tags_from_path=args.tags_from_path)
        log(f"{progress_label(i, total)} OCR image {f.name}")
        if generic_ocr(f, root, d, db, source_relpath=source_relpath):
            processed += 1
        else:
            skipped += 1
        apply_source_metadata(db, root, d, digest=sha256_file(f), tag_specs=tag_specs, source_relpath=source_relpath)
    ui_summary(
        "Images",
        [("Found", len(images)), ("Processed", processed), ("Skipped", skipped)],
    )


def general_command(argv, root, d, db):
    for arg in argv:
        if is_youtube(arg):
            ingest_youtube(arg, root, d, db)
            continue

        p = Path(arg).expanduser()
        if not p.exists():
            die(f"not found: {p}")

        files = (
            [x for x in p.rglob("*") if x.is_file()]
            if p.is_dir()
            else [p]
        )

        for f in files:
            ext = f.suffix.lower()

            if ext in AUDIO_EXTS:
                transcribe(
                    f,
                    root,
                    d["transcript_raw"],
                    d["transcript_audio"],
                    "audio",
                    db,
                )

            elif ext in VIDEO_EXTS:
                transcribe(
                    f,
                    root,
                    d["transcript_raw"],
                    d["transcript_video"],
                    "video",
                    db,
                )

            elif ext in VTT_EXTS:
                ingest_vtt(
                    f,
                    root,
                    d["transcript_raw"],
                    d["transcript_subtitles"],
                    db,
                )

            elif ext in IMAGE_EXTS:
                generic_ocr(f, root, d, db)

            elif ext in TEXT_EXTS:
                ingest_document(f, root, d, db)

            elif ext in {".pdf", ".epub", ".mobi", ".azw3", ".docx"}:
                log(
                    f"skip {f}: ambiguous semantic type. Use "
                    f"`docget book {f}` or "
                    f"`docget document {f}`."
                )


def sync_command(root: Path, d: dict[str, Path], db: sqlite3.Connection):
    """Cheap Markdown -> SQLite/generated-state reconciliation.

    This command MUST remain free of LLM/vision/OCR/Whisper/source reparsing
    AND free of raw-library crawling/hashing. Only newly referenced live JSON
    captures are individually validated once. Generated views are rewritten
    only when their underlying indexes changed.
    """
    ui_section("Sync")
    tweet_stats = sync_tweet_note_index(db, root, d, quiet=True)
    tweet_changed = bool(
        tweet_stats.get("changed")
        or tweet_stats.get("deleted")
        or tweet_stats.get("invalidated")
    )
    tweet_groups = None
    if tweet_changed:
        tweet_groups = rebuild_tweet_index(root, d, db)

    author_stats = sync_author_source_index(
        db, root, d, runtime=None, force=False, allow_llm=False
    )
    author_changed = bool(
        author_stats.get("changed") or author_stats.get("deleted")
    )

    tag_stats = sync_all_note_tags(db, root, d)
    author_views = None
    if tweet_changed or author_changed:
        author_views = rebuild_author_views(db, root, d)

    rows = [
        ("Tag notes", tag_stats["notes"]),
        ("Tags", tag_stats["tags"]),
        ("Stale tag rows", tag_stats["deleted"]),
        ("Tweet notes changed", tweet_stats.get("changed", 0)),
        ("Author sources changed", author_stats.get("changed", 0)),
    ]
    if tweet_groups is not None:
        rows.append(("Tweet author/year pages", tweet_groups))
    if author_views is not None:
        rows.append(("Author views", author_views.get("views", 0)))
    ui_summary("Metadata sync", rows)


def all_command(root, d, db):
    """
    Process every canonical raw inbox. Every underlying command is content-
    addressed/idempotent, so already-seen sources are skipped before expensive
    model/Whisper/OCR/parsing work.
    """
    ui_section("Clippings")
    clippings_command([], root, d, db, refresh_views=False)

    ui_section("Tweets")
    tweets_command([], root, d, db, refresh_views=False)

    ui_section("Books")
    book_command([], root, d, db)

    ui_section("Documents")
    document_command([], root, d, db, refresh_views=False)

    ui_section("Audio")
    audio_command([], root, d, db)

    ui_section("Video")
    video_command([], root, d, db)

    ui_section("Subtitles")
    subtitles_command([], root, d, db)

    ui_section("Images")
    images_command([], root, d, db)

    ui_section("Generated views")
    auto_refresh_author_views(db, root, d)


# Unified tweet identity is separate from evidence identity. Existing screenshot
# tables are retained. A capture hash identifies bytes, never a tweet.
def safe_tweet_note(root, d, rel):
    if not isinstance(rel, str) or not rel:
        return None
    p = root / rel
    try:
        p.resolve().relative_to(d['tweet_posts'].resolve())
    except (ValueError, OSError):
        return None
    if p.suffix.lower() != '.md' or p.is_symlink():
        return None
    return p


def capture_location(d, name):
    if not isinstance(name, str) or not re.fullmatch(r'(?:live|legacy)-\d+-[0-9a-f]{64}\.json', name):
        return None
    p = d['tweet_raw'] / name
    return p if p.is_file() and not p.is_symlink() else None


def load_live_capture(d, name):
    p = capture_location(d, name)
    if p is None:
        raise ValueError(f'missing/invalid live capture: {name}')
    return decode_live_capture(p.read_bytes(), name)


def decode_live_capture(data, name):
    m = re.fullmatch(r'(?:live|legacy)-(\d+)-([0-9a-f]{64})\.json', name)
    if m is None or hashlib.sha256(data).hexdigest() != m[2]:
        raise ValueError(f'capture hash mismatch: {name}')
    payload = json.loads(data)
    if not isinstance(payload,dict) or not isinstance(payload.get('normalized'),dict):
        raise ValueError(f'invalid capture object: {name}')
    normalized = payload['normalized']
    if (payload.get('schema_version') != 1 or str(payload.get('status_id')) != m[1]
            or tweet_note_status_id({'tweet_url': payload.get('tweet_url') or ''}) != m[1]
            or tweet_note_status_id({'tweet_url': normalized.get('url') or ''}) != m[1]):
        raise ValueError(f'inconsistent capture identity: {name}')
    return payload


def register_live_capture(db, root, d, name):
    p = capture_location(d, name)
    if p is None:
        return None
    digest = name[-69:-5]
    old = db.execute('SELECT * FROM tweet_live_captures WHERE sha256=?', (digest,)).fetchone()
    if old:
        return dict(old)
    payload = load_live_capture(d, name)
    n = payload['normalized']
    focal_text=n.get('tweet_text') or ''
    capture=payload.get('capture') or {}
    if isinstance(capture,dict):
        for response in capture.get('responses') or []:
            raw=response.get('response') if isinstance(response,dict) else None
            if not isinstance(raw,dict): continue
            for node in (raw.get('tweet'),raw.get('status'),*(raw.get('thread') if isinstance(raw.get('thread'),list) else [])):
                if isinstance(node,dict) and str(node.get('id') or tweet_note_status_id({'tweet_url':node.get('url') or ''}))==str(payload['status_id']) and isinstance(node.get('text'),str) and node['text']:
                    focal_text=node['text']; break
    minute, date = tweet_note_match_timestamp({'tweet_date_iso': n.get('tweet_date_iso') or '', 'tweet_date': n.get('tweet_date') or ''})
    row = dict(sha256=digest, source_path=vault_rel(p, root), status_id=str(payload['status_id']),
               author_key=normalize_twitter_author_key(n.get('author_screen_name')) or twitter_key_from_url(n.get('author_url')) or (twitter_key_from_url(payload['tweet_url']) if '/i/status/' not in payload['tweet_url'] else '') or '',
               timestamp_minute=minute, timestamp_date=date, text=focal_text)
    db.execute('INSERT INTO tweet_live_captures(sha256,source_path,status_id,author_key,timestamp_minute,timestamp_date,text) VALUES(:sha256,:source_path,:status_id,:author_key,:timestamp_minute,:timestamp_date,:text)', row)
    return row


def tweet_match_score(a, b):
    """No fuzzy matches across two known, different status IDs or handles.
    Fuzzy matching requires absolute matching date and (if both known) minute.
    Date-only matches require identical substantial text. Ambiguity is handled
    by the caller; never use fuzzy matching to merge two different API IDs.
    """
    aid, bid = a.get('status_id'), b.get('status_id')
    if aid and bid:
        return 2.0 if aid == bid else 0.0
    if not a.get('author_key') or a['author_key'] != b.get('author_key'):
        return 0.0
    if not a.get('timestamp_date') or a['timestamp_date'] != b.get('timestamp_date'):
        return 0.0
    am, bm = a.get('timestamp_minute'), b.get('timestamp_minute')
    if am and bm and am != bm:
        return 0.0
    raw_a, raw_b = a.get('text') or '', b.get('text') or ''
    urls_a=set(re.findall(r'https?://\S+',raw_a)); urls_b=set(re.findall(r'https?://\S+',raw_b))
    if urls_a and urls_b and urls_a!=urls_b:
        return 0.0
    x, y = tweet_duplicate_text(raw_a), tweet_duplicate_text(raw_b)
    if min(len(x), len(y)) < (20 if am and bm else 40):
        return 0.0
    if x == y:
        return 1.0
    if not am or not bm:
        return 0.0
    # Do not promote arbitrary substring matches (e.g. repeated slogans).
    if min(len(x), len(y)) / max(len(x), len(y)) < .85:
        return 0.0
    score = difflib.SequenceMatcher(None, x, y, autojunk=False).ratio()
    return score if score >= .95 else 0.0


def unique_tweet_match(candidate, rows):
    scored = [(tweet_match_score(candidate, r), r) for r in rows]
    exact = [r for s, r in scored if s == 2.0]
    if len(exact) == 1:
        return exact[0], 2.0
    if exact:
        return None, 0.0
    plausible = [(r, s) for s, r in scored if s]
    return plausible[0] if len(plausible) == 1 else (None, 0.0)


def active_tweet_rows(db):
    return [dict(r) for r in db.execute('''SELECT n.* FROM tweet_note_index n
      LEFT JOIN tweet_aliases a ON a.alias_path=n.note_path
      WHERE a.alias_path IS NULL AND n.source_kind IN ('screenshot','plugin') ORDER BY n.note_path''')]


def match_live_record(db, candidate):
    rows = active_tweet_rows(db)
    # Use the same canonical preference as index reconciliation for old duplicate pairs.
    exact = [row for row in rows if candidate.get("status_id") and row["status_id"] == candidate["status_id"]]
    if exact:
        return min(exact, key=lambda row: (row["source_kind"] != "screenshot", row["note_path"])), 2.0
    return unique_tweet_match(candidate, rows)


def capture_names(meta):
    names = meta.get('tweet_captures') or []
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        names = []
    if meta.get('raw_relpath'):
        names = [meta['raw_relpath'], *names]
    return list(dict.fromkeys(n for n in names if isinstance(n, str) and re.fullmatch(r'(?:live|legacy)-\d+-[0-9a-f]{64}\.json', n)))


def update_tweet_metadata(path, updates):
    """Only change named top-level properties, retain the original body."""
    meta, _ = parse_frontmatter_rich(path)
    changes = {k:v for k,v in updates.items() if v is not None and meta.get(k) != v}
    # Existing helper deliberately ignores empty arrays. Every canonical tweet
    # needs tags even if empty, so handle that one case explicitly.
    if changes.get('tags') == []:
        if 'tags' not in meta:
            text = path.read_text(encoding='utf-8')
            if text.startswith('---\n'):
                atomic_write(path, '---\ntags: []\n' + text[4:])
        changes.pop('tags', None)
    if changes:
        update_frontmatter_values(path, changes)
    return bool(changes)


def enrich_tweet_note(path, incoming_meta, incoming_body=None, *, live_name=None):
    meta, body = parse_frontmatter_rich(path)
    old_names = capture_names(meta)
    names = list(dict.fromkeys([*old_names, *capture_names(incoming_meta), *([live_name] if live_name else [])]))
    updates = {}
    for key in ('author', 'author_key', 'author_url', 'tweet_url', 'tweet_date', 'tweet_date_iso'):
        if not meta.get(key) and incoming_meta.get(key):
            updates[key] = incoming_meta[key]
    tags = list(dict.fromkeys([*tags_from_meta_value(meta.get('tags')), *tags_from_meta_value(incoming_meta.get('tags'))]))
    if tags or 'tags' not in meta:
        updates['tags'] = tags
    if names:
        updates['tweet_captures'] = names
        if not meta.get('raw_relpath'):
            updates.update(raw_root='vault', raw_relpath=names[0])
    changed = update_tweet_metadata(path, updates)
    # Keep the original screenshot/user body and path. Materialize the first
    # live body only once; subsequent snapshots are still archived separately.
    if incoming_body and meta.get('source_type') == 'screenshot' and not meta.get('tweet_live_body'):
        text = path.read_text(encoding='utf-8')
        atomic_write(path, text.rstrip() + '\n\n## Live tweet capture\n\n' + incoming_body.strip() + '\n')
        update_tweet_metadata(path, {'tweet_live_body': 'true'})
        changed = True
    elif incoming_body:
        # A later successful capture may recover media that was previously
        # unavailable. Append only new local attachment links, not duplicates.
        text=path.read_text(encoding='utf-8')
        links=re.findall(r'!\[\[([^\]\n]+)\]\]',incoming_body)
        existing={v.split('|',1)[0] for v in re.findall(r'!\[\[([^\]\n]+)\]\]',text)}
        extra=[]
        for link in links:
            rel=link.split('|',1)[0]
            if rel not in existing:
                extra.append('![['+link+']]'); existing.add(rel)
        if extra:
            footer = re.search(r'\n(\[View (?:source|original)\]\(https?://[^\n]+\))\s*$', text)
            tail = ('\n\n' + footer[1]) if footer else ''
            before = text[:footer.start()] if footer else text
            atomic_write(path, before.rstrip()+'\n\n## Additional archived media\n\n'+'\n'.join(extra)+tail+'\n')
            changed=True
    if live_name and incoming_body:
        url = tweet_note_url(incoming_meta)
        current = path.read_text(encoding="utf-8")
        if url and not re.search(r"^\[View (?:original|source)\]\(https?://", current, re.M):
            atomic_write(path, current.rstrip() + "\n\n[View source](" + url + ")\n")
            changed = True
    return changed


def refresh_tweet_evidence(db, root, d):
    """Rebuild cheap associations from existing DB rows; no raw directory scan."""
    db.execute('DELETE FROM tweet_evidence')
    db.execute('''INSERT OR IGNORE INTO tweet_evidence
      SELECT 'screenshot', s.screenshot_sha256, s.source_path,
             COALESCE(a.canonical_path, f.note_path)
      FROM tweet_sources s JOIN tweet_note_fingerprints f ON f.fingerprint=s.fingerprint
      JOIN tweet_note_index n ON n.note_path=f.note_path
      LEFT JOIN tweet_aliases a ON a.alias_path=f.note_path''')
    db.execute('''INSERT OR IGNORE INTO tweet_evidence
      SELECT 'screenshot', t.screenshot_sha256, i.raw_path, COALESCE(a.canonical_path,t.note_path)
      FROM tweet_screenshot_duplicates t JOIN ingest_files i ON i.kind='tweet_screenshot' AND i.sha256=t.screenshot_sha256
      JOIN tweet_note_index n ON n.note_path=t.note_path LEFT JOIN tweet_aliases a ON a.alias_path=t.note_path''')
    db.execute('''INSERT OR IGNORE INTO tweet_evidence
      SELECT 'screenshot', l.screenshot_sha256,l.source_path,COALESCE(a.canonical_path,l.note_path)
      FROM tweet_source_links l JOIN tweet_note_index n ON n.note_path=l.note_path
      LEFT JOIN tweet_aliases a ON a.alias_path=l.note_path''')
    db.execute('''INSERT OR IGNORE INTO tweet_evidence
      SELECT CASE WHEN c.source_path LIKE '%/legacy-%' THEN 'legacy' ELSE 'live' END, c.sha256, c.source_path, COALESCE(a.canonical_path,n.note_path)
      FROM tweet_live_captures c JOIN tweet_note_index n ON n.status_id=c.status_id
      LEFT JOIN tweet_aliases a ON a.alias_path=n.note_path''')


def canonical_tweet_path(db, rel):
    row = db.execute('SELECT canonical_path FROM tweet_aliases WHERE alias_path=?', (rel,)).fetchone()
    return row[0] if row else rel


def reconcile_tweet_notes(db, root, d, *, previous_paths=(), allow_write=True):
    """One canonical catalog record, no destructive automatic merges.
    Historical aliases retain their complete body and path for old links.
    """
    db.execute('DELETE FROM tweet_aliases WHERE alias_path NOT IN (SELECT note_path FROM tweet_note_index) OR canonical_path NOT IN (SELECT note_path FROM tweet_note_index)')
    rows = active_tweet_rows(db)
    by_status = {}
    by_date = {}
    for r in rows:
        if r['status_id']:
            by_status.setdefault(r['status_id'], []).append(r)
        if r['author_key'] and r['timestamp_date']:
            by_date.setdefault((r['author_key'],r['timestamp_date']), []).append(r)
    previous = set(previous_paths)
    # Existing paths beat newly created paths; deterministic screenshot-first
    # tie break for historical pairs (no arbitrary note renaming).
    def priority(r):
        return (r['note_path'] not in previous, r['source_kind'] != 'screenshot', r['note_path'])
    planned = []
    used = set()
    for group in by_status.values():
        if len(group) > 1:
            group = sorted(group, key=priority)
            for alias in group[1:]:
                planned.append((group[0], alias, 'status ID'))
                used.add(alias['note_path'])
    # Unique, mutual cross-source matches only. Never fuzzy merge two known
    # statuses or two screenshot records here (the old fingerprint ledger
    # already handles screenshot/screenshot matching).
    for group in by_date.values():
        group = [r for r in group if r['note_path'] not in used]
        for a in group:
            if a['note_path'] in used or a['source_kind'] != 'screenshot':
                continue
            others = [r for r in group if r['source_kind']=='plugin' and r['note_path'] not in used]
            b, score = unique_tweet_match(a, others)
            if not b:
                continue
            back, _ = unique_tweet_match(b, [r for r in group if r['source_kind']=='screenshot' and r['note_path'] not in used])
            if not back or back['note_path'] != a['note_path']:
                continue
            canonical, alias = sorted([a,b],key=priority)
            planned.append((canonical,alias,'handle/date/text'))
            used.add(alias['note_path'])
    changed = 0
    for canonical, alias, reason in planned:
        cp, ap = canonical['note_path'], alias['note_path']
        if cp in used:  # no chained aliases
            continue
        cpath, apath = safe_tweet_note(root,d,cp), safe_tweet_note(root,d,ap)
        if not cpath or not apath or not cpath.is_file() or not apath.is_file():
            continue
        if not allow_write:
            print(f'ALIAS {ap} -> {cp} ({reason})')
            changed += 1
            continue
        am, ab = parse_frontmatter_rich(apath)
        # Never discard existing user content, even when a duplicate is certain.
        enrich_tweet_note(cpath, am, ab if alias['source_kind']=='plugin' else None)
        update_tweet_metadata(apath, {'tweet_canonical': '[[' + str(Path(cp).with_suffix('')) + ']]'})
        db.execute('INSERT OR REPLACE INTO tweet_aliases VALUES(?,?,?)',(ap,cp,reason))
        db.execute('UPDATE tweet_aliases SET canonical_path=? WHERE canonical_path=?',(cp,ap))
        upsert_tweet_note_index(db,root,cpath)
        upsert_tweet_note_index(db,root,apath)
        sync_note_tags_for_path(db,root,cpath)
        changed += 1
    if allow_write:
        refresh_tweet_evidence(db, root, d)
    return changed


# ---------------------------------------------------------------------------
# Live X/Twitter acquisition (desktop CLI and Obsidian share this implementation)
# No Obsidian/Node/network dependencies beyond the Python standard library.
# The mobile plugin retains its standalone acquisition fallback.
# ---------------------------------------------------------------------------

LIVE_TWEET_SETTINGS = {
    'translateToLanguage': 'en', 'includeTweetDate': True,
    'mediaMode': 'all', 'mediaWidth': 600, 'imageSize': 'medium',
    'downloadMediaLocally': True, 'mediaAttachmentsFolder': 'reference/tweets/assets',
    'includeCommunityNote': True, 'includeMetrics': False,
    'includeAuthorBio': False, 'metadataAtTop': False,
}
LIVE_JSON_LIMIT = 32 * 1024 * 1024
LIVE_MEDIA_LIMIT = 256 * 1024 * 1024


def live_tweet_settings(root, override=None):
    """Read existing plugin preferences without ever rewriting its data.json."""
    cfg = dict(LIVE_TWEET_SETTINGS)
    path = root / '.obsidian/plugins/x-twitter-post-embed/data.json'
    if override is None and path.is_file():
        override = json.loads(path.read_text(encoding='utf-8'))
    if override is not None:
        if not isinstance(override, dict):
            raise ValueError('tweet settings must be a JSON object')
        cfg.update({k: v for k, v in override.items() if k in cfg})
    for key, default in LIVE_TWEET_SETTINGS.items():
        value = cfg[key]
        if isinstance(default, bool) and not isinstance(value, bool):
            raise ValueError(f'invalid boolean tweet setting: {key}')
        if isinstance(default, str) and not isinstance(value, str):
            raise ValueError(f'invalid string tweet setting: {key}')
    if cfg['mediaMode'] not in ('none', 'images', 'all'):
        raise ValueError('invalid tweet media mode')
    if cfg['imageSize'] not in ('small', 'medium', 'large', 'orig'):
        raise ValueError('invalid tweet image size')
    width = cfg['mediaWidth']
    if isinstance(width, bool) or not isinstance(width, (int, float)) or not 0 <= width <= 100000:
        raise ValueError('invalid tweet media width')
    lang = cfg['translateToLanguage'].strip().lower()
    if lang and not re.fullmatch(r'[a-z]{2,3}(?:-[a-z0-9]{2,8})*', lang):
        raise ValueError('invalid tweet translation language')
    cfg['translateToLanguage'] = lang
    return cfg


def live_status_id(url):
    """Accept only real status URLs, never use the supplied host for fetching."""
    if not isinstance(url, str) or any(c.isspace() for c in url):
        raise ValueError('expected an X/Twitter status URL')
    p = urlparse(url)
    if (p.scheme not in ('http', 'https') or p.netloc.lower() not in
            ('x.com', 'twitter.com', 'www.x.com', 'www.twitter.com', 'mobile.twitter.com')):
        raise ValueError('expected an X/Twitter status URL')
    m = re.fullmatch(r'/(?:[A-Za-z0-9_]{1,15}|i/web)/status/(\d{1,25})(?:/[^?#]*)?', p.path)
    if not m:
        raise ValueError('expected an X/Twitter status URL')
    return m[1]


def live_node_id(node):
    if not isinstance(node, dict):
        return ''
    value = str(node.get('id') or '')
    if re.fullmatch(r'\d{1,25}', value):
        return value
    try:
        return live_status_id(node.get('url'))
    except ValueError:
        return ''


def live_check_http_url(url, media=False):
    p = urlparse(url)
    host = p.hostname or ''
    allowed = (host == 'twimg.com' or host.endswith('.twimg.com')) if media else host in ('api.fxtwitter.com', 'publish.twitter.com')
    if p.scheme != 'https' or not allowed or p.username or p.password or p.port not in (None, 443):
        raise ValueError('unexpected tweet API/media URL')


def live_http(url, *, media=False, retries=2):
    # Validate redirects too. Never retrieve arbitrary media hosts from API JSON.
    class CheckedRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            live_check_http_url(newurl, media)
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    live_check_http_url(url, media)
    opener = urllib.request.build_opener(CheckedRedirect())
    limit = LIVE_MEDIA_LIMIT if media else LIVE_JSON_LIMIT
    timeout = 60 if media else 15
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'ingest-source/1.0 (local tweet archive)', 'Accept': '*/*' if media else 'application/json'})
            with opener.open(req, timeout=timeout) as response:
                live_check_http_url(response.geturl(), media)
                if response.status != 200:
                    raise ValueError(f'HTTP {response.status}')
                size = response.headers.get('Content-Length')
                if size and int(size) > limit:
                    raise ValueError('tweet response exceeds archive size limit')
                chunks = []
                total = 0
                started = time.monotonic()
                while True:
                    block = response.read(min(256 * 1024, limit + 1 - total))
                    if not block:
                        break
                    chunks.append(block)
                    total += len(block)
                    if total > limit or time.monotonic() - started > timeout * 3:
                        raise ValueError('tweet response exceeds size/time limit')
                if size and total != int(size):
                    raise ValueError('incomplete tweet response')
                return b''.join(chunks)
        except urllib.error.HTTPError as exc:
            # A missing translation/thread is normal; do not retry 404s.
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt + 1 == retries:
                raise
            if exc.code == 429:
                # Avoid repeatedly hammering a rate-limited endpoint.
                raise
        except (OSError, TimeoutError) as exc:
            if attempt + 1 == retries:
                raise
        time.sleep(1)


def live_safe_folder(root, relative):
    p = PurePosixPath(relative)
    if p.is_absolute() or not p.parts or '..' in p.parts or '\\' in relative or any(ord(c) < 32 for c in relative):
        raise ValueError('tweet archive folder must be vault-relative')
    path = root
    for part in p.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f'refusing symlink archive folder: {path}')
        path.mkdir(exist_ok=True)
    return path


def live_archive_bytes(path, data):
    """Publish verified bytes without ever overwriting an archive object."""
    digest = hashlib.sha256(data).hexdigest()
    if not path.exists() and not path.is_symlink():
        # Stage on the same filesystem. Use macOS exclusive rename, avoiding
        # hardlink requirements on File Provider/iCloud volumes. On other
        # POSIX systems use atomic hardlink publication. Never use replace().
        fd, temp = tempfile.mkstemp(prefix='.tweet-stage-', suffix='.tmp', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                if sys.platform == 'darwin':
                    import ctypes
                    import errno
                    libc = ctypes.CDLL(None, use_errno=True)
                    rename_excl = getattr(libc, 'renamex_np', None)
                    if rename_excl is None:
                        os.link(temp, path)
                    else:
                        rename_excl.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
                        rename_excl.restype = ctypes.c_int
                        if rename_excl(os.fsencode(temp), os.fsencode(path), 0x00000004) != 0:  # RENAME_EXCL
                            error = ctypes.get_errno()
                            if error in (errno.ENOTSUP, errno.ENOSYS, errno.EINVAL):
                                os.link(temp, path)
                            else:
                                raise OSError(error, os.strerror(error), str(path))
                else:
                    os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            # Only the transient file from this invocation may be removed.
            if os.path.exists(temp): os.unlink(temp)
    if path.is_symlink() or not path.is_file() or sha256_file(path) != digest:
        raise ValueError(f'archive collision or corrupt file: {path}')


def live_media_extension(b):
    if b.startswith(b'\xff\xd8\xff'): return 'jpg'
    if b.startswith(b'\x89PNG\r\n\x1a\n'): return 'png'
    if b.startswith((b'GIF87a', b'GIF89a')): return 'gif'
    if b.startswith(b'RIFF') and b[8:12] == b'WEBP': return 'webp'
    if len(b) >= 12 and b[4:8] == b'ftyp':
        brand = b[8:12]
        if brand in (b'avif', b'avis'): return 'avif'
        if brand in (b'heic', b'heix', b'mif1', b'msf1'): return 'heic'
        return 'mov' if brand == b'qt  ' else 'mp4'
    if b.startswith(b'\x1a\x45\xdf\xa3'): return 'webm'
    raise ValueError('unsupported or invalid image/video response')


def live_date_fields(value, include_time):
    from email.utils import parsedate_to_datetime
    if not isinstance(value, str) or not value:
        return None, None
    try:
        try:
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            return None, None  # do not invent a time zone
        local = parsed.astimezone()
        month = ('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec').split()[local.month - 1]
        date = f'{month} {local.day}, {local.year}'
        if include_time:
            date += f' ° {local.hour % 12 or 12}:{local.minute:02d} {"AM" if local.hour < 12 else "PM"}'
        return date, local.isoformat(timespec='seconds')
    except (ValueError, TypeError, OverflowError):
        return None, None


class LiveTweetFetcher:
    def __init__(self, root, settings):
        self.root, self.settings = root, settings
        self.downloads = {}
        self.responses = []
        self.media = []

    def request_json(self, url, retries=2):
        obj = json.loads(live_http(url, retries=retries))
        if not isinstance(obj, dict):
            raise ValueError('invalid tweet API response')
        # Immutable evidence: clone before adding translations to API objects.
        self.responses.append({'url': url, 'response': json.loads(json.dumps(obj))})
        return obj

    def fx_json(self, endpoint, *, translated=True):
        lang = self.settings['translateToLanguage'] if translated else ''
        for suffix in (('/' + lang, '') if lang else ('',)):
            try:
                result = self.request_json('https://api.fxtwitter.com' + endpoint + suffix)
                if result.get('code') == 200:
                    return result
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    raise  # no translation/fallback loop while rate limited
        return None

    @staticmethod
    def text(node):
        translated = node.get('translation') or {}
        return str(translated.get('text') or node.get('text') or '')

    def translate(self, node):
        lang = self.settings['translateToLanguage']
        if not lang:
            return
        for t in (node, node.get('quote')):
            if not isinstance(t, dict) or not live_node_id(t) or t.get('translation') or str(t.get('lang') or '').lower() == lang:
                continue
            try:
                response = self.request_json('https://api.fxtwitter.com/i/status/' + live_node_id(t) + '/' + lang)
                item = response.get('tweet') or {}
                if response.get('code') == 200 and live_node_id(item) == live_node_id(t) and item.get('translation'):
                    t['translation'] = item['translation']
            except Exception:
                pass  # translation is best effort; retain original text

    def media_urls(self, node):
        mode = self.settings['mediaMode']
        media = node.get('media') or {}
        if mode == 'none' or not isinstance(media, dict):
            return []
        photos = media.get('photos') or []
        videos = media.get('videos') or []
        items = photos if mode == 'images' else (photos + videos or media.get('all') or [])
        return list(dict.fromkeys(m['url'] for m in items if isinstance(m, dict) and isinstance(m.get('url'), str) and m['url']))

    def download(self, url):
        if url in self.downloads:
            return self.downloads[url]
        live_check_http_url(url, True)
        folder_name = self.settings['mediaAttachmentsFolder'] or LIVE_TWEET_SETTINGS['mediaAttachmentsFolder']
        rel = PurePosixPath(folder_name)
        # Never introduce tweet media into the screenshot scanner's raw inbox,
        # or into another raw directory / the vault's private state.
        if any(part in ('raw', '.ingest', '.obsidian') for part in rel.parts) or any(c in folder_name for c in '[]|#^'):
            raise ValueError('choose an attachments folder outside raw/state directories')
        folder = live_safe_folder(self.root, folder_name)
        data = live_http(url, media=True)
        path = folder / (hashlib.sha256(data).hexdigest() + '.' + live_media_extension(data))
        live_archive_bytes(path, data)
        self.downloads[url] = path.relative_to(self.root).as_posix()
        return self.downloads[url]

    def media_embed(self, url):
        from urllib.parse import parse_qsl, urlencode, urlunparse
        sized = url
        p = urlparse(url)
        if p.hostname == 'pbs.twimg.com':
            q = dict(parse_qsl(p.query, keep_blank_values=True)); q['name'] = self.settings['imageSize']
            sized = urlunparse(p._replace(query=urlencode(q)))
        width = int(self.settings['mediaWidth'])
        suffix = f'|{width}' if width else ''
        record = {'url': url, 'requested_url': sized}
        self.media.append(record)
        if self.settings['downloadMediaLocally']:
            for attempt in dict.fromkeys((sized, url)):
                try:
                    local = self.download(attempt)
                    record.update(requested_url=attempt, local_path=local)
                    record.pop('error', None)
                    return f'![[{local}{suffix}]]'
                except Exception as exc:
                    record['error'] = str(exc)
        return f'![Embedded Media{suffix}]({sized})'

    def render(self, node, depth=0):
        result = self.text(node)
        for url in self.media_urls(node):
            result += '\n\n' + self.media_embed(url)
        quote = node.get('quote')
        if isinstance(quote, dict) and depth < 12:
            author = quote.get('author') or {}
            who = author.get('screen_name') or author.get('name') or 'Unknown'
            result += f'\n\n> [!quote] Quoting @{who}\n> ' + self.render(quote, depth+1).replace('\n', '\n> ')
        if self.settings['includeCommunityNote'] and isinstance(node.get('community_note'), str) and node['community_note']:
            result += '\n\n> [!warning] Community Note:\n> ' + node['community_note'].replace('\n', '\n> ')
        return result

    @staticmethod
    def parent(node):
        reply = node.get('replying_to')
        if isinstance(reply, dict):
            return str(reply.get('post') or ''), str(reply.get('screen_name') or '').lower()
        return str(node.get('replying_to_status') or ''), str(reply or '').lower()

    def fx_data(self, url, sid):
        # Prefer the un-translated thread endpoint: it preserves long posts.
        thread_response = self.fx_json('/2/thread/' + sid, translated=False)
        focal = (thread_response or {}).get('status')
        if isinstance(focal, dict) and live_node_id(focal) == sid:
            author = focal.get('author') or thread_response.get('author') or {}
            thread = [t for t in (thread_response.get('thread') or []) if isinstance(t, dict)]
            # De-duplicate repeated statuses but preserve source order; ensure
            # the focal status is actually included even on odd API responses.
            seen = set(); unique = []
            for t in thread or [focal]:
                tid = live_node_id(t)
                if tid and tid in seen: continue
                if tid: seen.add(tid)
                unique.append(t)
            if sid not in seen: unique.append(focal)
            thread = unique
        else:
            response = self.fx_json('/i/status/' + sid)
            focal = (response or {}).get('tweet')
            if not isinstance(focal, dict) or live_node_id(focal) != sid:
                raise ValueError('FxTwitter did not return the requested status')
            author = focal.get('author') or {}
            thread = [focal]; seen = {sid}
            who = normalize_twitter_author_key(author.get('screen_name'))
            current = focal
            while who and len(thread) < 50:
                parent, handle = self.parent(current)
                if handle != who or not re.fullmatch(r'\d{1,25}', parent) or parent in seen:
                    break
                result = self.fx_json('/i/status/' + parent)
                node = (result or {}).get('tweet')
                if not isinstance(node, dict) or live_node_id(node) != parent or normalize_twitter_author_key((node.get('author') or {}).get('screen_name')) != who:
                    break
                seen.add(parent); thread.insert(0, node); current = node
                time.sleep(.5)
        for t in thread:
            self.translate(t)
        rendered_focal = next((t for t in thread if live_node_id(t) == sid), focal)
        handle = str(author.get('screen_name') or '')
        if not normalize_twitter_author_key(handle):
            handle = ''
        canonical_url = focal.get('url') or url
        if live_status_id(canonical_url) != sid:
            raise ValueError('FxTwitter returned a different status URL')
        date, iso = live_date_fields(focal.get('created_at'), self.settings['includeTweetDate'])
        return dict(url=canonical_url, author_name=author.get('name') or handle or 'Unknown',
                    author_screen_name=handle, author_url='https://x.com/'+handle if handle else '',
                    tweet_text=self.text(rendered_focal), thread_texts=[self.render(t) for t in thread],
                    tweet_date=date, tweet_date_iso=iso, media_urls=[], community_note=None,
                    metrics={k: focal.get(k) or 0 for k in ('likes','reposts','replies','views','bookmarks')},
                    author_bio={k: author.get(k) or default for k, default in (('description',''),('location',''),('followers',0))})

    def oembed_data(self, url, sid):
        from html.parser import HTMLParser
        from urllib.parse import urlencode
        # Parse only the actual tweet paragraph and anchors in its blockquote.
        class TweetHTML(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.inside = self.paragraph = self.anchor = False
                self.body = []; self.links = []; self.current = []
            def handle_starttag(self, tag, attrs):
                if tag == 'blockquote' and 'twitter-tweet' in dict(attrs).get('class','').split(): self.inside = True
                if self.inside:
                    if tag == 'p': self.paragraph = True
                    if tag == 'br' and self.paragraph: self.body.append('\n')
                    if tag == 'a': self.anchor = True; self.current = []
            def handle_endtag(self, tag):
                if tag == 'p': self.paragraph = False
                if tag == 'a' and self.anchor: self.links.append(''.join(self.current)); self.anchor = False
                if tag == 'blockquote': self.inside = False
            def handle_data(self, value):
                if self.inside and self.paragraph: self.body.append(value)
                if self.inside and self.anchor: self.current.append(value)
        obj = self.request_json('https://publish.twitter.com/oembed?' + urlencode({'url':url,'omit_script':'true'}), retries=3)
        actual = obj.get('url') or url
        if live_status_id(actual) != sid: raise ValueError('oEmbed returned a different status URL')
        parser = TweetHTML(); parser.feed(obj.get('html') or '')
        text = re.sub(r'(?:\s*https://t\.co/\w+)+\s*$', '', ''.join(parser.body)).strip()
        if not text: raise ValueError('oEmbed returned no tweet text')
        date = None; iso = None
        for link in reversed(parser.links):
            for fmt in ('%B %d, %Y','%b %d, %Y'):
                try:
                    iso = dt.datetime.strptime(link.strip(),fmt).date().isoformat(); date = link.strip(); break
                except ValueError: pass
            if iso: break
        author_url = obj.get('author_url') or ''
        return dict(url=actual, author_name=obj.get('author_name') or 'Unknown', author_url=author_url,
                    author_screen_name=twitter_key_from_url(author_url), tweet_text=text, thread_texts=[text],
                    tweet_date=date, tweet_date_iso=iso)

    def fetch(self, url):
        sid = live_status_id(url)
        capture = dict(schema_version=1, fetched_at=now_iso(), requested_url=url, provider='fxtwitter',
                       responses=self.responses, media=self.media, media_inventory='available')
        try:
            result = self.fx_data(url, sid)
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                raise ValueError('FxTwitter rate limited; retry later') from exc
            log(f'warning: FxTwitter failed ({exc}); trying partial oEmbed capture')
            capture.update(provider='oembed', media_inventory='unavailable')
            result = self.oembed_data(url, sid)
        if not result.get('tweet_text') and not self.media and not any(result.get('thread_texts') or []):
            raise ValueError('API returned neither tweet text nor media')
        result['capture'] = capture
        if any(m.get('error') for m in self.media):
            log('warning: some tweet media could not be archived; remote links retained')
        return result


def live_capture_bytes(data):
    sid = live_status_id(data.get('url'))
    capture = data.get('capture')
    if not isinstance(capture, dict) or capture.get('schema_version') != 1 or live_status_id(capture.get('requested_url')) != sid:
        raise ValueError('invalid fetched tweet capture')
    if not isinstance(data.get('thread_texts'), list) or not all(isinstance(t, str) for t in data['thread_texts']):
        raise ValueError('invalid fetched tweet content')
    payload = dict(schema_version=1, status_id=sid, tweet_url=data['url'], capture=capture,
                   normalized={k:v for k,v in data.items() if k != 'capture'})
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode('utf-8')
    if len(raw) > LIVE_JSON_LIMIT:
        raise ValueError('tweet capture exceeds archive size limit')
    name = 'live-'+sid+'-'+hashlib.sha256(raw).hexdigest()+'.json'
    return name, raw


def live_capture_draft(root, data, settings, tags):
    name, raw = live_capture_bytes(data)
    folder = live_safe_folder(root, 'reference/tweets/raw')
    live_archive_bytes(folder/name, raw)
    filename, draft = render_live_tweet(name, data, settings, tags)
    return name, filename, draft


def render_live_tweet(name, data, settings, tags, *, fields=None):
    sid, capture = live_status_id(data['url']), data['capture']
    author = str(data.get('author_name') or 'Unknown')
    key = normalize_twitter_author_key(data.get('author_screen_name')) or twitter_key_from_url(data.get('author_url')) or twitter_key_from_url(data['url'])
    meta = dict(author=author, author_key=key or None, author_url=data.get('author_url') or ('https://x.com/'+key if key else None),
                tweet_url=data['url'], saved_at=capture.get('fetched_at') or now_iso(), tweet_date=data.get('tweet_date'),
                tweet_date_iso=data.get('tweet_date_iso'), source_type=(fields or {}).get('source_type','plugin'),
                raw_root='vault', raw_relpath=name,
                tweet_captures=[name], tags=tags)
    meta = (fields or {}) | meta
    if settings['includeAuthorBio'] and isinstance(data.get('author_bio'), dict):
        for k in ('description','location','followers'):
            meta['author_'+k] = data['author_bio'].get(k)
    # Mirror the existing plugin note format. Inline presentation (callouts,
    # separators and clipboard) is still the plugin's responsibility.
    combined = '\n\n'.join(data['thread_texts'])
    if settings['includeCommunityNote'] and data.get('community_note'):
        combined += '\n\n> [!warning] Community Note:\n> '+str(data['community_note']).replace('\n','\n> ')
    if settings['mediaMode'] != 'none':
        combined += ''.join('\n\n![Embedded Media]('+u+')' for u in data.get('media_urls') or [] if isinstance(u,str))
    parts = [combined] if combined.strip() else []
    if settings['includeMetrics'] and isinstance(data.get('metrics'),dict):
        m=data['metrics']
        metrics = f"💬 {m.get('replies',0)} | 🔁 {m.get('reposts',0)} | ❤️ {m.get('likes',0)} | 👁️ {m.get('views',0)} | 🔖 {m.get('bookmarks',0)}"
        parts.insert(0 if settings['metadataAtTop'] else len(parts), metrics)
    failed = sum(bool(m.get('error')) for m in capture.get('media',[]) if isinstance(m,dict))
    if failed:
        parts.append(f'> [!warning] Media archive incomplete\n> {failed} media download(s) failed; remote links may stop working.')
    if capture.get('media_inventory') == 'unavailable':
        parts.append('> [!warning] Partial capture\n> oEmbed fallback may omit media or truncate text.')
    parts.append('[View source]('+data['url']+')')
    body = '\n\n'.join(parts)+'\n'
    filename = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f\x7f]', '', author+' - '+str(data.get('tweet_text') or '')[:50]).strip(' .')
    # Bound bytes, not Unicode characters, for APFS filename limits.
    filename = filename.encode('utf-8')[:200].decode('utf-8','ignore').strip(' .') or 'Tweet '+sid
    draft = frontmatter(list(meta.items()))+'\n'+body
    if len(draft) > 8*1024*1024:
        raise ValueError(f'tweet draft too large; capture retained: {name}')
    return filename+'.md', draft


def live_save_data(root, data, settings, tags=None):
    """Network acquisition is finished before taking the existing writer lock."""
    name, filename, draft = live_capture_draft(root,data,settings,tags or [])
    d = ensure_layout(root)
    import fcntl
    with (d['state']/'writer.lock').open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        db = db_open(d['state']/'index.sqlite')
        try:
            return commit_live_tweet(root,d,db,name,filename,draft)
        except Exception as exc:
            raise ValueError(f'capture retained at {name}; canonical save failed: {exc}') from exc
        finally:
            db.close()


def live_read_request():
    raw = sys.stdin.buffer.read(LIVE_JSON_LIMIT+1)
    if len(raw)>LIVE_JSON_LIMIT: raise ValueError('tweet request too large')
    obj = json.loads(raw)
    if not isinstance(obj,dict): raise ValueError('expected JSON object')
    return obj


def live_tweet_cli(argv):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} tweet",description='Archive live tweets using the same fetcher as the Obsidian plugin.')
    ap.add_argument('urls',nargs='*',help='X/Twitter status URLs')
    ap.add_argument('--from-file',action='append',default=[],metavar='FILE',help='one URL per line; - reads stdin; blank/comment lines ignored')
    ap.add_argument('--tags',action='append',help='add tags (repeatable or comma-separated)')
    args = ap.parse_args(argv)
    urls = list(args.urls)
    for file in args.from_file:
        text = sys.stdin.read() if file == '-' else Path(file).read_text(encoding='utf-8')
        urls += [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')]
    if not urls: ap.error('provide a status URL or --from-file')
    # Validate the entire input list before fetching anything; repeated IDs in
    # the same invocation are skipped regardless of URL query parameters.
    ids = {}
    for url in urls: ids.setdefault(live_status_id(url),url)
    root = vault_root(); settings = live_tweet_settings(root); tags = parse_cli_tags(args.tags)
    failures = 0
    for sid,url in ids.items():
        try:
            log('Fetching tweet '+sid)
            data = LiveTweetFetcher(root,settings).fetch(url)
            print(live_save_data(root,data,settings,tags),flush=True)
        except Exception as exc:
            failures += 1
            log(f'error: tweet {sid}: {exc}')
    if failures: raise SystemExit(1)


def live_plugin_cli(command, argv):
    ap = argparse.ArgumentParser(prog=f"{CLI_NAME} "+command)
    ap.parse_args(argv)
    root = vault_root(); req = live_read_request()
    settings = live_tweet_settings(root,req.get('settings'))
    if command == '__tweet-fetch':
        data = LiveTweetFetcher(root,settings).fetch(req.get('url'))
        print(json.dumps(data,ensure_ascii=False,allow_nan=False))
    else:
        data = req.get('data')
        if not isinstance(data,dict): raise ValueError('expected fetched tweet data')
        print(json.dumps({'path':live_save_data(root,data,settings)},ensure_ascii=False))

def tweet_live_command(argv, root, d, db):
    """Compatibility protocol for previously installed desktop plugins."""
    ap=argparse.ArgumentParser(prog=f"{CLI_NAME} tweet-live")
    ap.add_argument('--capture',required=True)
    ap.add_argument('--filename',required=True)
    args=ap.parse_args(argv)
    draft=sys.stdin.read(8*1024*1024+1)
    path=commit_live_tweet(root,d,db,args.capture,args.filename,draft)
    print("TWEET_PATH_JSON="+json.dumps(path,ensure_ascii=False))


def web_tweet_marker(root, paths, path):
    relative = path.relative_to(root).as_posix()
    return paths["state"] / "machine" / "web-projections" / hashlib.sha256(relative.encode()).hexdigest()


def unchanged_web_tweet(path, marker):
    if not marker.is_file() or marker.is_symlink():
        return False
    stored = json.loads(marker.read_text())
    if "sha256" in stored:
        return sha256_file(path) == stored["sha256"]
    head, separator, body = path.read_bytes().partition(b"\n---\n")
    original = re.sub(rb"^(?:observed_at|captured_at): [^\n]*\n?", b"", head, flags=re.M)
    digest = hashlib.sha256(original.rstrip(b"\n") + separator + body).hexdigest()
    return path.stem.endswith("-" + digest[:20])


def commit_live_tweet(root, d, db, name, filename, draft):
    # The legacy plugin supplies a filename. Recheck its bytes even for a known SQLite row.
    load_live_capture(d, name)
    candidate = register_live_capture(db, root, d, name)
    if candidate is None:
        raise ValueError("missing live tweet capture")
    return commit_tweet_draft(root, d, db, candidate, name, filename, draft)


def commit_tweet_draft(root, d, db, candidate, name, filename, draft, *, web=False):
    """Common canonical write under the caller's existing writer lock."""
    import contextlib
    if Path(filename).name != filename or not filename.endswith('.md') or filename in ('.md','..md'):
        die('invalid tweet filename')
    if len(draft)>8*1024*1024 or not draft.startswith('---\n'):
        die('invalid tweet Markdown draft')
    with contextlib.redirect_stdout(sys.stderr):
        sync_tweet_note_index(db,root,d,quiet=True)
        # Parse draft with the same frontmatter parser without writing to posts.
        with tempfile.TemporaryDirectory() as td:
            temp=Path(td)/'draft.md'; temp.write_text(draft,encoding='utf-8')
            meta,body=parse_frontmatter_rich(temp)
        if tweet_note_status_id(meta) != candidate['status_id']:
            die('draft status differs from archive')
        match, _ = match_live_record(db,candidate)
        if match:
            path=safe_tweet_note(root,d,match['note_path'])
            if not path or not path.is_file():
                die('matched tweet note disappeared; retry')
            log(f"Already saved: {match['note_path']}")
            old_meta, old_body = parse_frontmatter_rich(path)
            marker = web_tweet_marker(root, d, path)
            # Only replace unedited machine output. Older bridge filenames encoded
            # the hash of the note before its two receipt timestamps were inserted.
            owned = web and unchanged_web_tweet(path, marker)
            if owned:
                rank = {"link_only": 0, "metadata_only": 1, "browser_snapshot": 2, "focal_post": 3}
                def quality(fields):
                    return rank.get(fields.get("coverage"), 0), fields.get("body_source") == "post.json"
                if quality(meta) >= quality(old_meta) and (body != old_body or quality(meta) != quality(old_meta)):
                    atomic_write(path, draft)
                    atomic_write(marker, json.dumps({"sha256": sha256_file(path)}))
            elif not web or name:
                enrich_tweet_note(path,meta,body,live_name=name)
        else:
            path=d['tweet_posts']/filename
            count=1
            while path.exists():
                path=d['tweet_posts']/(Path(filename).stem+f' ({count}).md'); count+=1
            # Exclusive creation avoids overwriting an existing post.
            if web:
                marker = web_tweet_marker(root, d, path)
                marker.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(marker, json.dumps({"sha256": hashlib.sha256(draft.encode()).hexdigest()}))
            with path.open('x',encoding='utf-8') as f: f.write(draft)
        upsert_tweet_note_index(db,root,path)
        sync_note_tags_for_path(db,root,path)
        refresh_tweet_evidence(db,root,d)
        db.commit()
        rebuild_tweet_index(root,d,db)
        auto_refresh_author_views(db,root,d,stream=sys.stderr)
    return vault_rel(path,root)


# Maintenance is explicit. Raw snapshots (including legacy Markdown snapshots)
# are immutable; note removal is reversible quarantine rather than unlinking.
def tweet_maintenance_backup(db, root, d, label):
    base = d['state'] / 'backups' / 'tweets'
    base.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=label+'-', dir=base))
    db.commit()
    with sqlite3.connect(directory/'index.sqlite') as copy_db:
        db.backup(copy_db)
    return directory


def backup_tweet_note(path, root, backup):
    target = backup / 'notes' / vault_rel(path,root)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        shutil.copy2(path,target)


def remove_tweet_command(argv,root,d,db):
    ap=argparse.ArgumentParser(prog=f"{CLI_NAME} remove tweet")
    ap.add_argument('targets',nargs='+',help='canonical post path, alias path, X status ID or status URL')
    ap.add_argument('--dry-run',action='store_true')
    args=ap.parse_args(argv)
    # Index current notes in memory for preview, never change Markdown here.
    rows = [tweet_record_from_note(root,p) for p in sorted(d['tweet_posts'].rglob('*.md')) if not p.is_symlink()]
    groups=set(); unresolved=[]
    for value in args.targets:
        status = value if value.isdigit() else tweet_note_status_id({'tweet_url':value})
        matches=[r['note_path'] for r in rows if (status and r['status_id']==status) or (not status and (root/r['note_path']).resolve()==(root/value).resolve())]
        if not matches:
            unresolved.append(value); continue
        groups.update(canonical_tweet_path(db,rel) for rel in matches)
    if unresolved:
        die('unresolved tweet targets; nothing removed: '+', '.join(unresolved))
    remove_paths=set(groups)
    for row in db.execute('SELECT alias_path,canonical_path FROM tweet_aliases'):
        if row['canonical_path'] in groups: remove_paths.add(row['alias_path'])
    # Include an exact-status duplicate even if it has not yet been indexed.
    statuses={r['status_id'] for r in rows if r['note_path'] in remove_paths and r['status_id']}
    remove_paths.update(r['note_path'] for r in rows if r['status_id'] and r['status_id'] in statuses)
    paths=[]
    for rel in sorted(remove_paths):
        p=safe_tweet_note(root,d,rel)
        if p and p.is_file(): paths.append(p)
    for p in paths: print('QUARANTINE '+vault_rel(p,root))
    print('All raw screenshots, JSON captures and media will remain untouched.')
    if args.dry_run:
        print('No notes removed. Re-run without --dry-run to apply.'); return
    backup=tweet_maintenance_backup(db,root,d,'remove')
    for p in paths: backup_tweet_note(p,root,backup)
    manifest={'notes':[vault_rel(p,root) for p in paths], 'canonical':sorted(groups)}
    atomic_write(backup/'manifest.json',json.dumps(manifest,indent=2)+'\n')
    fps=set()
    for p in paths:
        meta,_=parse_frontmatter_rich(p)
        if meta.get('ingest_fingerprint'): fps.add(meta['ingest_fingerprint'])
    removed_rel=[vault_rel(p,root) for p in paths]
    for p in paths:
        rel=vault_rel(p,root)
        if sha256_file(backup/'notes'/rel)!=sha256_file(p):
            die(f'note changed during removal; nothing moved: {rel}; backup: {backup}')
    # Do not mark source ledgers retryable: otherwise bare ingestion resurrects
    # deleted tweets. Explicit --reindex or a new live save remains possible.
    with db:
        for rel in removed_rel:
            db.execute('DELETE FROM tweet_screenshot_duplicates WHERE note_path=?',(rel,))
            db.execute('DELETE FROM tweet_source_links WHERE note_path=?',(rel,))
            db.execute('DELETE FROM tweet_capture_refs WHERE note_path=?',(rel,))
            db.execute('DELETE FROM tweet_note_index WHERE note_path=?',(rel,))
            db.execute('DELETE FROM tweet_note_fingerprints WHERE note_path=?',(rel,))
            db.execute('DELETE FROM note_tags WHERE note_path=?',(rel,))
            db.execute('DELETE FROM tweet_aliases WHERE alias_path=? OR canonical_path=?',(rel,rel))
        for fp in fps:
            db.execute('DELETE FROM tweet_sources WHERE fingerprint=?',(fp,))
            db.execute('DELETE FROM tweets WHERE fingerprint=?',(fp,))
        # Quarantine (never unlink original bytes before backup is verified).
        for p in paths:
            rel=vault_rel(p,root)
            saved=backup/'notes'/rel
            if sha256_file(saved)!=sha256_file(p):
                die(f'note changed during removal, retained: {rel}; backup: {backup}')
            target=backup/'quarantined'/rel; target.parent.mkdir(parents=True,exist_ok=True)
            os.replace(p,target)
        refresh_tweet_evidence(db,root,d)
    rebuild_tweet_index(root,d,db)
    auto_refresh_author_views(db,root,d)
    print(f'Removed {len(paths)} note(s); reversible backup: {vault_rel(backup,root)}')



# Strip only known ingestion scaffolding. Do not infer tweet text from the
# first blockquote: that would lose nested quotes, threads and user edits.
QUOTE_PREFIX = re.compile(r"^ {0,3}>[ \t]?")
CALLOUT = re.compile(r"^\[!([\w-]+)\][+-]?\s*(.*)$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
MEDIA_EXT = re.compile(r"\.(?:png|jpe?g|gif|webp|avif|heic|heif|bmp|svg|tiff?|mp4|mov|webm|m4v|mp3|m4a|wav|ogg|opus)$", re.I)


def dequote(line: str, limit: int | None = None) -> tuple[int, str]:
    depth = 0
    while limit is None or depth < limit:
        match = QUOTE_PREFIX.match(line)
        if not match:
            break
        depth += 1
        line = line[match.end():]
    return depth, line


def is_tweet_media(line: str) -> bool:
    # Standalone media embeds emitted by the plugin, including older files
    # without extensions. Preserve ordinary text hyperlinks and note embeds.
    match = re.fullmatch(r"!\[\[([^\]\n]+)\]\]", line)
    if match:
        path = match[1].split("|", 1)[0].strip()
        return (path.startswith(("reference/tweets/assets/", "reference/tweets/raw/"))
                or bool(MEDIA_EXT.search(path)))
    return bool(re.fullmatch(r"!\[Embedded Media(?:\|\d+)?\]\([^\n]+\)", line, re.I))


def clean_tweet_body(body: str) -> str:
    parts: list[list[str]] = [[]]
    skip_depth: int | None = None
    fence: tuple[str, int, int] | None = None
    at_start = True
    for raw in body.splitlines():
        out = parts[-1]
        if fence is not None:
            char, width, outer_depth = fence
            _, line = dequote(raw, outer_depth)
            out.append(line)
            if re.fullmatch(r" {0,3}" + re.escape(char) + r"{" + str(width) + r",}[ \t]*", line):
                fence = None
            continue
        depth, line = dequote(raw)
        stripped = line.strip()
        callout = CALLOUT.fullmatch(stripped) if depth else None
        if skip_depth is not None:
            if depth >= skip_depth and not (callout and depth == skip_depth):
                continue
            skip_depth = None
        if callout:
            kind, label = callout[1].lower(), callout[2].strip()
            if ((kind == "info" and label.casefold() in ("attached media", "source screenshot"))
                    or (kind == "warning" and label.casefold() == "media archive incomplete")):
                skip_depth = depth
                if out and out[-1].strip():
                    out.append("")
                continue
            # Keep meaningful attribution and warnings, but not Obsidian syntax.
            if out and out[-1].strip():
                out.append("")
            out.append(f"**{label or kind.title()}**")
            at_start = False
            continue
        if depth == 0:
            if stripped == "## Live tweet capture":
                parts.append([])
                at_start = True
                continue
            if stripped == "## Additional archived media":
                continue
            if at_start and line.startswith("# Tweet by "):
                at_start = False
                continue
            if re.fullmatch(r"\[View (?:original|source)\]\(https?://(?:[\w-]+\.)?(?:x|twitter)\.com/[^\s]+\)", stripped, re.I):
                continue
            if stripped.startswith("💬 ") and " | 🔁 " in stripped and " | ❤️ " in stripped:
                continue  # generated engagement metrics footer
        if is_tweet_media(stripped):
            continue
        if depth >= 2 and stripped.startswith("**Media:** "):
            continue  # generated description inside screenshot quoted tweet
        if re.fullmatch(r"\*\*Source:\*\* \[\[reference/tweets/raw/[^\n]+\]\]", stripped):
            continue
        opening = FENCE.fullmatch(line)
        if opening:
            marks = opening[1]
            fence = (marks[0], len(marks), depth)
        if not stripped and (not out or not out[-1].strip()):
            continue  # avoid leftover blank lines from removed blocks
        out.append(line)
        if stripped:
            at_start = False

    # A screenshot note may also contain a materialized live capture. Suppress
    # only identical cleaned text; retain differing captures with attribution.
    cleaned = []
    seen = set()
    for part in parts:
        text = "\n".join(part).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return "\n\n**Live tweet capture**\n\n".join(cleaned) or "*(No textual content.)*"


# ---------------------------------------------------------------------------
# Read-only corpus exports and integrity diagnostics.
# These entry points deliberately bypass ensure_layout(), db_open(), sync,
# the writer lock and all ingestion/provider setup. Only an explicit export
# checkpoint writes state, in its own directory, never canonical notes.
# ---------------------------------------------------------------------------

SX_KINDS = ('tweet', 'website', 'document', 'book', 'clipping', 'image', 'transcript')
SX_LABELS = {'tweet':'Tweets', 'website':'Websites', 'document':'Documents',
             'book':'Books', 'clipping':'Clippings', 'image':'Images', 'transcript':'Transcripts'}
SX_DIRECT = {'document':'documents', 'book':'books', 'clipping':'clippings', 'image':'images'}
SX_TREES = {'tweet':['tweets/posts'], 'website':['websites'],
            'transcript':['transcripts/'+k for k in ('youtube','audio','video','subtitles','spotify')]}
SX_RAW = {'book':'books/raw','document':'documents/raw','tweet':'tweets/raw',
          'clipping':'clippings/raw','image':'images/raw','transcript':'transcripts/raw'}


def sx_key(value):
    return str(value or '').strip().lstrip('@').casefold()


def sx_line(value):
    return ' '.join(str(value or '').split())


def sx_root(value):
    root = Path(value).expanduser().resolve()
    if not library_root_valid(root):
        raise ValueError('Run from the Obsidian vault or initialized Docsrc library root, or specify --vault PATH')
    return root


def sx_relative(root, rel):
    """No following symlinked note/state paths or allowing vault escapes."""
    p = Path(str(rel or ''))
    if p.is_absolute() or not p.parts or '..' in p.parts:
        raise ValueError(f'Unsafe vault-relative path: {rel}')
    target = root/p
    if any(root.joinpath(*p.parts[:i]).is_symlink() for i in range(1,len(p.parts)+1)):
        raise ValueError(f'Symlink path not inspected: {rel}')
    return target


def sx_db(root):
    dbpath = sx_relative(root,'reference/.ingest/index.sqlite')
    if not dbpath.is_file():
        raise ValueError('Missing reference/.ingest/index.sqlite; run docget init/sync first')
    db = sqlite3.connect(dbpath.as_uri()+'?mode=ro',uri=True,timeout=5)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return db


def sx_rows(db, table):
    # Names are internal constants, not user input.
    if not db.execute('SELECT 1 FROM sqlite_master WHERE type=\'table\' AND name=?',(table,)).fetchone():
        return None
    return [dict(r) for r in db.execute('SELECT * FROM '+table)]


def sx_walk(base, *, exclude=(), onerror=None):
    if base.is_symlink() or not base.is_dir():
        return
    for directory, dirs, files in os.walk(base,followlinks=False,onerror=onerror):
        p=Path(directory)
        dirs[:]=sorted(x for x in dirs if not x.startswith('.') and x not in exclude and not (p/x).is_symlink())
        for name in sorted(files):
            f=p/name
            if not name.startswith('.') and not f.is_symlink():
                yield f


def sx_inventory(root):
    result={}
    for kind, sub in SX_DIRECT.items():
        base=sx_relative(root,'reference/'+sub)
        if base.is_dir():
            for p in sorted(base.glob('*.md')):
                if not p.is_symlink() and p.is_file():
                    result[p.relative_to(root).as_posix()]=kind
    def scan_error(exc):
        raise exc  # never advance a checkpoint after a silently incomplete scan
    for kind, subs in SX_TREES.items():
        for sub in subs:
            base=sx_relative(root,'reference/'+sub)
            for p in sx_walk(base,exclude=('raw','assets','chapters'),onerror=scan_error):
                if p.suffix.lower()=='.md':
                    result[p.relative_to(root).as_posix()]=kind
    return result


def sx_read(root, rel):
    p=sx_relative(root,rel)
    before=p.stat()
    data=p.read_bytes()
    after=p.stat()
    if (before.st_mtime_ns,before.st_size)!=(after.st_mtime_ns,after.st_size):
        raise ValueError(f'Note changed during read: {rel}; retry')
    text=data.decode('utf-8-sig').replace('\r\n','\n')
    # Match the ingestor's own YAML subset, without a second file read. The
    # parser accepts a read_text provider, so the snapshot stays consistent.
    class TextSnapshot:
        def read_text(self, **kwargs): return text
    if text.startswith('---\n') and not re.search(r'^---[ \t]*$',text[4:],re.M):
        raise ValueError(f'Unclosed frontmatter: {rel}')
    meta,body=parse_frontmatter_rich(TextSnapshot())
    return meta,body,hashlib.sha256(data).hexdigest(),after


def sx_date(value):
    """Sortable source dates, no invented publication dates or timezone."""
    value=sx_line(value)
    if not value or value=='9999' or value.startswith('9999-'):
        return ''
    m=re.match(r'^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})(?::(\d{2}))?)?',value)
    if m:
        try:
            dt.date.fromisoformat(m[1])
            if m[2]: dt.time.fromisoformat(m[2]+':'+(m[3] or '00'))
            return m[1]+('T'+m[2]+':'+(m[3] or '00') if m[2] else '')
        except ValueError: return ''
    for fmt in ('%b %d, %Y','%B %d, %Y','%d %B %Y','%d %b %Y'):
        try: return dt.datetime.strptime(value,fmt).date().isoformat()
        except ValueError: pass
    return ''


def sx_meta_authors(meta):
    # Explicit keys/names/author-note links, never fuzzy author matching.
    result=set()
    for field in ('author_key','author_screen_name','author','authors','author_entity'):
        value=meta.get(field)
        for item in (value if isinstance(value,list) else [value]):
            if not item: continue
            s=str(item).strip()
            if s.startswith('[[') and s.endswith(']]'):
                s=s[2:-2].split('|',1)[0].rsplit('/',1)[-1]
            result.add(sx_key(s))
    return result


def sx_collect(root,db,args):
    inventory=sx_inventory(root)
    notes=sx_rows(db,'tweet_note_index')
    authors=sx_rows(db,'author_source_index')
    aliases=sx_rows(db,'tweet_aliases')
    if notes is None or authors is None or aliases is None:
        raise ValueError('Expected unified tweet/author indexes missing; use the current ingestor and sync')
    tweets={r['note_path']:r for r in notes}
    author_index={r['note_path']:r for r in authors}
    alias_paths={r['alias_path'] for r in aliases}
    rows=[]; statuses=set(); stale=0; missing=0
    requested_tags=set(parse_cli_tags(args.tags))
    requested_authors={sx_key(v) for v in args.author or []}
    for rel,kind in sorted(inventory.items()):
        if kind not in (args.kind or SX_KINDS) or rel in alias_paths:
            continue
        idx=(tweets.get(rel) if kind=='tweet' else author_index.get(rel)) or {}
        meta,body,digest,st=sx_read(root,rel)
        if kind=='tweet':
            if meta.get('tweet_canonical'): continue
            sm={k:str(v) for k,v in meta.items() if not isinstance(v,(list,dict)) and v is not None}
            status=tweet_note_status_id(sm) or idx.get('status_id')
            # Deduplicate before selection, so filters cannot choose an alternate
            # exact-ID copy in place of the canonical note.
            if status and status in statuses: continue
            if status: statuses.add(status)
        if idx and (idx.get('mtime_ns'),idx.get('size_bytes'))!=(st.st_mtime_ns,st.st_size): stale+=1
        if not idx and kind in ('tweet','website','document'): missing+=1
        keys=sx_meta_authors(meta)
        for field in ('author_key','author_handle','handle','author_display','author'):
            if idx.get(field): keys.add(sx_key(idx[field]))
        if requested_authors and not keys.intersection(requested_authors): continue
        tags=set(tags_from_meta_value(meta.get('tags')))
        if requested_tags and not all(any(t==q or t.startswith(q+'/') for t in tags) for q in requested_tags): continue
        if kind=='tweet':
            # Prefer current note metadata; index fallback for older notes.
            _,sortkey=date_info(sm)
            date=sx_date(sortkey) or sx_date(idx.get('timestamp_minute') or idx.get('timestamp_date') or idx.get('sortkey'))
            display_date=date or 'Unknown date'
            title=first_meta_string(meta.get('title')) or display_date
            url=tweet_note_url(sm) or idx.get('tweet_url') or ''
        else:
            status=None
            # Ingested/created is not necessarily a publication date. Use it
            # only as a labelled fallback, and never order by filesystem mtime.
            date=''; date_label=''
            for field in ('published','date','created','ingested'):
                date=sx_date(first_meta_string(meta.get(field)))
                if date:
                    date_label=field; break
            if not date:
                date=sx_date(idx.get('source_date')); date_label='indexed date'
            display_date=(date+(' ('+date_label+')' if date_label not in ('published','date') else '')) if date else 'Unknown date'
            title=source_note_title(Path(rel),meta,body)
            url=next((first_meta_string(meta.get(k)) for k in ('source_url','url','source') if first_meta_string(meta.get(k))),idx.get('source_url') or '')
        if args.since and (not date or date[:10]<args.since): continue
        if args.until and (not date or date[:10]>args.until): continue
        display=first_meta_string(meta.get('author')) or idx.get('author_display') or idx.get('author') or idx.get('author_key') or ''
        # Fingerprint includes resolved index metadata that can affect exported
        # attribution, plus full original note bytes (including frontmatter).
        fingerprint=sha256_text(json.dumps([digest,kind,title,date,display_date,display,url,sorted(keys),sorted(tags)],ensure_ascii=False))
        rows.append(dict(path=rel,kind=kind,title=sx_line(title),date=date,display_date=display_date,
            author=sx_line(display),url=sx_line(url),body=body.strip() if args.raw or kind!='tweet' else clean_tweet_body(body),fingerprint=fingerprint))
    if stale or missing:
        print(f'Warning: {stale} stale and {missing} missing author/tweet index entries among scanned notes; current Markdown used, run docget sync for reconciled identities.',file=sys.stderr)
    return rows


def sx_checkpoint_path(root,name):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}',name or ''):
        raise ValueError('Checkpoint name must be 1–80 letters, digits, dots, underscores or hyphens, starting with a letter/digit')
    return sx_relative(root,'reference/.ingest/exports/'+name+'.json')


def sx_selector(args):
    return dict(author=sorted({sx_key(x) for x in args.author or []}),tags=sorted(parse_cli_tags(args.tags)),
        kind=sorted(set(args.kind or SX_KINDS)),since=args.since,until=args.until,raw=args.raw,citations=not args.no_citations)


def sx_load_checkpoint(path,selector):
    data=json.loads(path.read_text(encoding='utf-8'))
    if data.get('version')!=1 or data.get('selector')!=selector or not isinstance(data.get('notes'),dict):
        raise ValueError('Checkpoint scope differs or format unsupported; repeat the same author/tag/kind/date/raw/citation filters (or choose a new checkpoint name)')
    if not all(isinstance(k,str) and isinstance(v,str) and re.fullmatch(r'[0-9a-f]{64}',v) for k,v in data['notes'].items()):
        raise ValueError('Invalid checkpoint fingerprints')
    return data['notes']


def sx_tokens(text):
    # Conservative heuristic (NOT a model tokenizer). UTF-8 accounts for
    # non-ASCII scripts, punctuation/words for compact prose and markup.
    return max((len(text.encode('utf-8'))+2)//3,
               len(re.findall(r'\w+|[^\w\s]',text,flags=re.UNICODE)))


def sx_terms(text):
    from collections import Counter
    return Counter(re.findall(r'[^\W_]+',unicodedata.normalize('NFKC',text).casefold()))


def sx_passages(text, size=3200):
    """Nonoverlapping complete paragraphs where possible, bounded long ones."""
    current=''
    for paragraph in re.split(r'\n\s*\n',text):
        if not paragraph.strip(): continue
        if len(paragraph)>size:
            if current: yield current; current=''
            remaining=paragraph
            while len(remaining)>size:
                cut=remaining.rfind(' ',size//2,size+1)
                if cut<0: cut=size
                yield remaining[:cut].strip(); remaining=remaining[cut:].lstrip()
            current=remaining
        elif current and len(current)+2+len(paragraph)>size:
            yield current; current=paragraph
        else:
            current=(current+'\n\n'+paragraph).strip()
    if current: yield current


def sx_rank(rows,query,budget=None):
    """Local BM25 lexical passage ranking. No QMD/LLM invocation or embeddings."""
    import math
    from collections import Counter
    terms=set(sx_terms(query))
    if not terms: raise ValueError('Query must contain searchable terms')
    passages=[]; df=Counter(); total=0; n=0
    # Keep long-source excerpts small enough for tighter budgets.
    size=min(3200,max(240,(budget-120)*2)) if budget else 3200
    for e in rows:
        title=sx_terms(e['title'])
        for i,body in enumerate(sx_passages(e['body'],size),1):
            n+=1
            counts=sx_terms(body); length=sum(counts.values())
            hits={t:counts[t] for t in terms if counts[t]}
            df.update(hits.keys()); total+=length
            if hits or terms.intersection(title): passages.append((e,i,body,hits,length,title))
    # Include nonmatching passages in corpus length/DF statistics.
    average=total/max(n,1) or 1
    ranked=[]
    for e,i,body,hits,length,title in passages:
        score=sum(math.log(1+(n-df[t]+.5)/(df[t]+.5)) *
                  (f*2.2/(f+1.2*(.25+.75*length/average))) for t,f in hits.items())
        score+=.4*sum(1 for t in terms if title[t])
        ranked.append(dict(e,body=body,passage=i,score=score))
    return sorted(ranked,key=lambda e:(-e['score'],e['path'],e['passage']))


def sx_render_entry(e,args):
    title=e['title'] or Path(e['path']).stem
    if args.timeline or args.query:
        heading=f"### {e['date'] or 'Unknown date'} — {e['kind'].title()}"
        if e['kind']!='tweet': heading+=' — '+title
    else: heading='### '+title
    lines=[heading]
    if e['kind']!='tweet' and e['display_date']!='Unknown date': lines.append('**Date:** '+e['display_date'])
    if e['author'] and (not args.author or len(args.author)>1): lines.append('**Author:** '+e['author'])
    if not args.no_citations:
        if e['url']: lines.append('**Source:** '+e['url'])
        # Retain the cleaned tweet format for author corpora. Local note
        # citations are particularly useful for ranked passages/non-tweets.
        if e['kind']!='tweet' or args.query or args.raw: lines.append('**Note:** '+e['path'])
    if 'passage' in e: lines.append(f"**Excerpt:** passage {e['passage']} (not the complete note)")
    return '\n\n'.join(lines)+'\n\n'+e['body'].strip()+'\n\n---\n\n'


def sx_export(argv, *, timeline=False):
    from contextlib import closing
    prog = (CLI_NAME + (" timeline" if timeline else "") if CLI_NAME == "docexport"
            else f"{CLI_NAME} " + ("timeline" if timeline else "export"))
    ap=argparse.ArgumentParser(prog=prog,description='Export canonical Markdown to stdout; no automatic sync. Query ranking is local lexical BM25.')
    # Compatibility with `sources export author HANDLE` as well as --author.
    if len(argv)>=2 and argv[0]=='author': argv=['--author',argv[1],*argv[2:]]
    if timeline: ap.add_argument('handle',nargs='?',help='Exact author key/handle')
    ap.add_argument('--vault',type=Path,default=Path.cwd())
    ap.add_argument('--author',action='append',help='Exact author key, handle, or explicit name; repeatable (OR)')
    ap.add_argument('--tags','--tag',action='append',help='Comma-separated tags; AND, including nested descendants')
    ap.add_argument('--kind',action='append',choices=SX_KINDS,help='Source type; repeatable (OR)')
    ap.add_argument('--since',help='Inclusive source date YYYY, YYYY-MM or YYYY-MM-DD')
    ap.add_argument('--until',help='Inclusive source date YYYY, YYYY-MM or YYYY-MM-DD')
    ap.add_argument('--timeline',action='store_true',help='Chronological across source types; unknown dates last')
    ap.add_argument('--query',help='Rank relevant passages by local lexical search (not semantic QMD)')
    ap.add_argument('--tokens',type=int,help='Maximum estimated tokens, not exact model-token count')
    ap.add_argument('--new-since',metavar='NAME',help='Only new/changed notes since named export checkpoint')
    ap.add_argument('--checkpoint',metavar='NAME',help='Explicitly save/advance checkpoint after successful complete-note export')
    ap.add_argument('--raw',action='store_true',help='Keep original tweet scaffolding and note paths')
    ap.add_argument('--no-citations',action='store_true',help='Omit exporter-added source references')
    args=ap.parse_args(argv)
    if timeline:
        args.timeline=True
        if args.handle: args.author=[*(args.author or []),args.handle]
    if args.timeline and args.query: ap.error('--timeline and --query choose different ordering; use one')
    if args.query and args.checkpoint: ap.error('Ranked passages cannot establish a complete-note checkpoint')
    if args.tokens is not None and args.tokens<100: ap.error('--tokens must be at least 100')
    for field in ('since','until'):
        value=getattr(args,field)
        if value:
            try:
                import calendar
                if re.fullmatch(r'\d{4}',value): value+=('-01-01' if field=='since' else '-12-31')
                elif re.fullmatch(r'\d{4}-\d{2}',value):
                    year,month=map(int,value.split('-')); last=calendar.monthrange(year,month)[1]
                    value+=('-01' if field=='since' else f'-{last:02d}')
                setattr(args,field,dt.date.fromisoformat(value).isoformat())
            except ValueError: ap.error('--'+field+' must be YYYY, YYYY-MM or YYYY-MM-DD')
    if args.since and args.until and args.since>args.until: ap.error('--since is after --until')
    root=sx_root(args.vault); selector=sx_selector(args)
    checkpoint=sx_checkpoint_path(root,args.checkpoint) if args.checkpoint else None
    previous={}
    if args.new_since:
        previous=sx_load_checkpoint(sx_checkpoint_path(root,args.new_since),selector)
    if checkpoint and checkpoint.exists() and args.checkpoint!=args.new_since:
        raise ValueError('Checkpoint already exists; advance it explicitly with --new-since NAME --checkpoint NAME')
    with closing(sx_db(root)) as db:
        rows=sx_collect(root,db,args)
    current={e['path']:e['fingerprint'] for e in rows}
    removed=sorted(set(previous)-set(current))
    rows=[e for e in rows if previous.get(e['path'])!=e['fingerprint']]
    if args.query: rows=sx_rank(rows,args.query,args.tokens)
    elif args.timeline: rows.sort(key=lambda e:(e['date'] or '9999',e['path']))
    else: rows.sort(key=lambda e:(SX_KINDS.index(e['kind']),e['date'] or '9999',e['path']))
    title='# '+('Author corpus: '+', '.join(args.author) if args.author else 'Source corpus')
    if args.timeline: title+=' — timeline'
    if args.query: title+=' — relevant excerpts'
    header=title+'\n\n'
    if args.new_since: header+='Changes since checkpoint `'+args.new_since+'`.\n\n'
    if removed:
        header+='## Removed or no longer matching the selected scope\n\n'+'\n'.join('- '+p for p in removed)+'\n\n'
    if args.tokens and sx_tokens(header)>args.tokens:
        raise ValueError('Checkpoint removal list/header alone exceeds budget; increase --tokens')
    parts=[header]; used=sx_tokens(header); delivered={}; omitted=0; group=None
    for e in rows:
        section=''
        if not args.timeline and not args.query and group!=e['kind']: section='## '+SX_LABELS[e['kind']]+'\n\n'
        block=section+sx_render_entry(e,args)
        cost=sx_tokens(block)
        if args.tokens and used+cost>args.tokens:
            # Query mode already ranks bounded passages. For unranked
            # exports, omit oversize notes rather than mark partial as sent.
            omitted+=1; continue
        parts.append(block); used+=cost; group=e['kind']; delivered[e['path']]=e['fingerprint']
    if len(parts)==1 and not removed:
        msg='No matching new/changed content.' if args.new_since else 'No matching content fits the selection.'
        if args.tokens and used+sx_tokens(msg+'\n')>args.tokens: raise ValueError('No content fits the budget')
        parts.append(msg+'\n')
    result=''.join(parts).rstrip()+'\n'
    # Summed per-block estimates may differ slightly from whole-output count.
    if args.tokens and sx_tokens(result)>args.tokens: raise ValueError('Output exceeds estimated budget; increase --tokens')
    sys.stdout.write(result); sys.stdout.flush()
    if checkpoint:
        # Keep previous versions for omitted/changed notes; never mark an
        # unsent version as delivered. Remove entries that left the scope.
        state={k:v for k,v in previous.items() if k in current}
        state.update(delivered)
        atomic_write(checkpoint,json.dumps(dict(version=1,created_at=now_iso(),selector=selector,notes=state),ensure_ascii=False,indent=2)+'\n')
        print(f'Checkpoint: {checkpoint.relative_to(root)} ({len(state)} delivered notes)',file=sys.stderr)
    print(f'Exported {len(delivered)} note(s)'+(f', {len(parts)-1} excerpts' if args.query else '')+f'; ~{sx_tokens(result):,} tokens (estimate); {omitted} omitted by budget; {len(removed)} removed/out of scope.',file=sys.stderr)


# Diagnostics are observational: no sync, cleanup, schema creation, backup or
# repairs. A missing archived original never invalidates a valid canonical note.
class SXReport:
    def __init__(self):
        self.items=[]; self.stats={}; self._seen=set()
    def add(self,category,path,detail,severity='warning'):
        item=(category,str(path),str(detail),severity)
        if item not in self._seen:
            self._seen.add(item)
            self.items.append(dict(category=category,path=str(path),detail=str(detail),severity=severity))
    def count(self,key,n=1): self.stats[key]=self.stats.get(key,0)+n


def sx_ledger_kind(kind):
    return {'tweet_screenshot':'tweet','clipping_image':'clipping','generic_image':'image',
            'audio':'transcript','video':'transcript','vtt':'transcript','subtitles':'transcript'}.get(kind,kind)


def sx_raw_path(root,book_roots,kind,root_name,rel,legacy=''):
    """Resolve logical raw locators first; legacy is compatibility-only."""
    roots=book_roots if kind=='book' else ({'vault':root/'reference'/SX_RAW[kind]} if kind in SX_RAW else {})
    if root_name and rel:
        base=roots.get(str(root_name))
        if base is None: raise ValueError(f'Raw root {root_name!r} is not configured for {kind}')
        relative=Path(str(rel))
        if relative.is_absolute() or '..' in relative.parts: raise ValueError('Invalid raw relative path')
        p=base/relative
    elif legacy:
        s=str(legacy)
        if re.match(r'^https?://',s,re.I): return None
        name,sep,tail=s.partition(':')
        if sep and name in roots:
            return sx_raw_path(root,book_roots,kind,name,tail)
        if sep and not Path(s).is_absolute(): raise ValueError(f'Unknown logical raw root: {name}')
        p=Path(s).expanduser()
        if not p.is_absolute(): p=root/p
    else: return None
    # External raw libraries are intentionally allowed, but only configured
    # physical roots or the vault. Never hash an arbitrary DB-supplied path.
    resolved=p.resolve(strict=False)
    if not any(resolved.is_relative_to(b.resolve()) for b in [root,*roots.values()]):
        raise ValueError('Raw path is outside vault/configured roots')
    return p


def sx_doctor_links(root,inventory,report,raw_captures):
    from collections import defaultdict
    # Inventory names without walking raw archives or internal backups. Only
    # exact referenced raw paths are stat'ed. User notes participate in asset
    # reference detection, so we don't call a user-linked asset orphaned.
    names=defaultdict(set); note_paths=[]; assets=set()
    def walk_error(e): report.add('unreadable-directory',getattr(e,'filename','vault'),str(e),'error')
    for p in sx_walk(root,exclude=('raw','node_modules','__pycache__','tools'),onerror=walk_error):
        rel=p.relative_to(root).as_posix()
        names[p.name.casefold()].add(rel)
        if p.suffix.lower()=='.md':
            names[p.stem.casefold()].add(rel); note_paths.append(rel)
        parts=Path(rel).parts
        if (parts[:3]==('reference','tweets','assets') or
                (parts[:3]==('reference','documents','assets') and p.suffix.lower()!='.md') or
                (len(parts)>=5 and parts[:2]==('reference','books') and parts[3]=='assets')):
            assets.add(rel)
    referenced=set(); checked=set()
    # A name can be ambiguous under Obsidian's shortest-path link convention.
    # Count all plausible targets as referenced, avoiding false orphan claims.
    def resolve_target(rel,target,wiki):
        target=html.unescape(target.strip())
        if not target or target.startswith(('#','^')): return []
        if re.match(r'^[a-z][a-z0-9+.-]*:',target,re.I) or target.startswith('//'): return []
        target=unquote(target.split('#',1)[0]).strip().replace('\\ ',' ')
        if not target: return []
        possible=[]
        t=Path(target.lstrip('/'))
        bases=[root,root/Path(rel).parent] if wiki or target.startswith('/') else [root/Path(rel).parent,root]
        for base in bases:
            p=(base/t).resolve(strict=False)
            if not p.is_relative_to(root): continue
            options=(p,p.with_name(p.name+'.md')) if not p.suffix else (p,)
            # . in a note title is not necessarily a file extension.
            if p.suffix and p.suffix.lower()!='.md' and wiki: options+=(p.with_name(p.name+'.md'),)
            for f in options:
                if f.is_file(): possible.append(f.relative_to(root).as_posix())
        if not possible and wiki:
            for p in names.get(t.name.casefold(),set()):
                # Obsidian supports shortest unique suffix paths as well.
                test=p.casefold(); suffix=target.lstrip('/').casefold()
                if '/' not in suffix or test.endswith('/'+suffix) or test.endswith('/'+suffix+'.md'):
                    possible.append(p)
        return sorted(set(possible))
    def handle(rel,target,wiki,report_broken):
        target=target.strip()
        if not target or target.startswith(('#','^','//')) or re.match(r'^[a-z][a-z0-9+.-]*:',target,re.I): return
        key=(rel,target,wiki)
        if key in checked: return
        checked.add(key)
        try: matches=resolve_target(rel,target,wiki)
        except (OSError,ValueError,RuntimeError): matches=[]
        referenced.update(matches)
        if report_broken and not matches:
            report.add('unresolved-local-link',rel,target)
        elif report_broken and len(matches)>1:
            report.add('ambiguous-local-link',rel,target+' → '+', '.join(matches[:4]))
    for rel in note_paths:
        relevant=(rel in inventory or rel.startswith(('reference/views/','reference/tweets/authors/','reference/documents/assets/')))
        try: text=(root/rel).read_text(encoding='utf-8-sig')
        except (OSError,UnicodeError) as e:
            report.add('unreadable-note',rel,e,'error'); continue
        fence=None
        for line in text.splitlines():
            candidate=re.sub(r'^(?: {0,3}>[ \t]?)+','',line)
            mark=re.match(r'^\s*(`{3,}|~{3,})',candidate)
            if mark:
                if fence and mark[1][0]==fence[0] and len(mark[1])>=fence[1]: fence=None
                elif not fence: fence=(mark[1][0],len(mark[1]))
                continue
            if fence: continue
            line=re.sub(r'(`+)[^`]*\1','',line)
            for m in re.finditer(r'(?<!\\)\[\[([^\]\n]+)\]\]',line):
                handle(rel,m[1].split('|',1)[0],True,relevant)
            # Basic inline Markdown destinations (including <space paths> and
            # balanced one-level parentheses). Not a full Markdown parser.
            for m in re.finditer(r'(?<!\\)\]\(\s*(?:<([^>\n]+)>|((?:[^()\s]|\([^()\n]*\))+))(?:\s+[\"\'][^\n]*?[\"\'])?\s*\)',line):
                handle(rel,m[1] or m[2],False,relevant)
        report.count('Markdown files checked for links')
    # Captures can legitimately retain media after a note is removed. Include
    # all recognizable flat JSON snapshots, even unregistered/mobile captures.
    raw_dir=sx_relative(root,'reference/tweets/raw')
    if raw_dir.is_dir():
        for p in sorted(raw_dir.glob('*.json')):
            if not p.is_symlink() and re.fullmatch(r'(?:live|legacy)-\d+-[0-9a-f]{64}\.json',p.name):
                raw_captures.add(p)
    def walk_payload(value):
        if isinstance(value,dict):
            for k,v in value.items():
                if k in ('local_path','localPath','vault_path','asset_path') and isinstance(v,str): yield v
                elif isinstance(v,(dict,list)): yield from walk_payload(v)
        elif isinstance(value,list):
            for item in value: yield from walk_payload(item)
    for p in sorted(raw_captures):
        if not p.is_file(): continue
        try:
            data=json.loads(p.read_text(encoding='utf-8'))
            rel=p.relative_to(root).as_posix()
            for target in walk_payload(data): handle(rel,target,True,True)
            report.count('JSON capture manifests checked')
        except (ValueError,OSError,UnicodeError) as e:
            report.add('unreadable-capture',p,e,'error')
    report.stats['Local links checked']=len(checked)
    report.stats['Managed assets checked']=len(assets)
    for rel in sorted(assets-referenced):
        report.add('unreferenced-asset-candidate',rel,'No link found in scanned Markdown or tweet capture manifests; retain for manual review')


def sx_doctor(argv):
    from collections import defaultdict, Counter
    from contextlib import closing
    ap=argparse.ArgumentParser(prog=f"{CLI_NAME} doctor",description='Read-only audit; never modifies the vault or database. No remote requests.')
    ap.add_argument('--vault',type=Path,default=Path.cwd())
    ap.add_argument('--deep',action='store_true',help='Also hash known archived originals and registered raw-source cache entries; may download iCloud placeholders')
    ap.add_argument('--all',action='store_true',help='Show every finding, rather than the first 8 per category')
    ap.add_argument('--json',action='store_true',help='Emit all findings as JSON')
    args=ap.parse_args(argv); root=sx_root(args.vault); report=SXReport()
    inventory=sx_inventory(root); report.stats['Canonical note files']=len(inventory)
    notes={}; hashes=defaultdict(list)
    for rel,kind in inventory.items():
        try:
            meta,body,digest,st=sx_read(root,rel)
            notes[rel]=dict(meta=meta,kind=kind,st=st,body_digest=sha256_text(re.sub(r'\s+',' ',body).strip()) if body.strip() else '')
            if not body.strip(): report.add('empty-note',rel,'Empty Markdown body')
        except (OSError,UnicodeError,ValueError) as e:
            report.add('unreadable-note',rel,e,'error')
    raw_captures=set(); known_raw={}; book_roots={}
    try:
        # Explicitly report invalid configuration instead of hiding it behind
        # configured_raw_roots()'s normal default fallback.
        cfgpath=user_config_path()
        if cfgpath.exists():
            cfg=json.loads(cfgpath.read_text(encoding='utf-8'))
            if not isinstance(cfg,dict): raise ValueError('Configuration is not a JSON object')
        book_roots={r['name']:r['path'] for r in configured_raw_roots(root,'books')}
    except (OSError,ValueError,TypeError,AttributeError,SystemExit) as e:
        report.add('raw-root-config',user_config_path(),e,'error')
    for name,p in book_roots.items():
        if not p.is_dir(): report.add('unavailable-raw-root',p,f'books:{name} (may be on another machine)')
    checked_raw={}; hash_cache={}
    def raw_check(kind,root_name,rel,legacy,source,expected='',cache_entry=False):
        try: p=sx_raw_path(root,book_roots,kind,root_name,rel,legacy)
        except (ValueError,OSError) as e:
            report.add('unresolved-raw-locator',source,e); return None
        if p is None: return None
        key=str(p.resolve(strict=False))
        if key not in checked_raw:
            try: checked_raw[key]=p.is_file()
            except OSError: checked_raw[key]=False
        if not checked_raw[key]:
            report.add('missing-raw-cache-path' if cache_entry else 'missing-raw-file',key,source)
            return p
        if args.deep and expected and re.fullmatch(r'[0-9a-f]{64}',str(expected)):
            try:
                if key not in hash_cache:
                    before=p.stat(); digest=sha256_file(p); after=p.stat()
                    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                        raise ValueError('File changed during hashing; rerun')
                    hash_cache[key]=digest
                    report.count('Raw bytes hashed',after.st_size)
                if hash_cache[key]!=expected:
                    report.add('stale-raw-hash-cache' if cache_entry else 'raw-hash-mismatch',key,'Expected '+str(expected)+', got '+hash_cache[key]+' ('+str(source)+')','warning' if cache_entry else 'error')
            except (OSError,ValueError) as e:
                report.add('raw-hash-read-error',key,e,'error')
        return p
    db=None
    try:
        db=sx_db(root)
        check='integrity_check' if args.deep else 'quick_check'
        for row in db.execute('PRAGMA '+check):
            if row[0]!='ok': report.add('sqlite-integrity','index.sqlite',row[0],'error')
        for row in db.execute('PRAGMA foreign_key_check'):
            report.add('sqlite-foreign-key','index.sqlite',str(tuple(row)),'error')
        tables={}
        for table in ('ingest_files','tweet_note_index','tweet_catalog','tweet_aliases','tweet_evidence','tweet_live_captures','tweet_source_links','tweet_sources','tweet_screenshot_duplicates','tweet_note_fingerprints','tweet_capture_refs','tweets','author_source_index','note_tags','raw_source_index'):
            rows=sx_rows(db,table)
            if rows is None:
                report.add('missing-db-table',table,'Expected current unified-ingestor schema; no migration attempted','error')
            tables[table]=rows or []
        indexed={r['note_path']:r for r in tables['tweet_note_index']}
        author_index={r['note_path']:r for r in tables['author_source_index']}
        aliases={r['alias_path']:r['canonical_path'] for r in tables['tweet_aliases']}
        report.stats['Historical tweet aliases retained']=len(aliases)
        for rel,kind in inventory.items():
            if kind in ('tweet','website','document'):
                row=(indexed if kind=='tweet' else author_index).get(rel)
                if row is None: report.add('unindexed-note',rel,'Not present in author/tweet index; sync may be needed')
                elif rel in notes:
                    st=notes[rel]['st']
                    if (row['mtime_ns'],row['size_bytes'])!=(st.st_mtime_ns,st.st_size):
                        report.add('stale-note-index',rel,'File size/mtime differ from index; sync may be needed')
        for table in ('tweet_note_index','author_source_index','tweet_catalog','tweet_evidence','tweet_source_links','tweet_screenshot_duplicates','tweet_note_fingerprints','tweet_capture_refs','note_tags'):
            for r in tables[table]:
                rel=r.get('note_path')
                # The existing catalog stores extensionless Obsidian links;
                # other indexes store the full Markdown path.
                if table=='tweet_catalog' and rel not in inventory and rel and not rel.endswith('.md'):
                    rel=rel+'.md'
                if rel not in inventory: report.add('dangling-db-note',rel,table)
                elif table.startswith('tweet_') and inventory[rel]!='tweet': report.add('wrong-index-kind',rel,table,'error')
        for rel,target in aliases.items():
            if rel not in indexed or target not in indexed or rel==target or target in aliases:
                report.add('invalid-tweet-alias',rel,'Canonical target: '+target,'error')
            if rel in notes:
                meta=notes[rel]['meta']; val=first_meta_string(meta.get('tweet_canonical'))
                want='[['+str(Path(target).with_suffix(''))+']]'
                if val!=want: report.add('alias-metadata-mismatch',rel,'DB target '+target+' differs from note tweet_canonical')
        for rel,note in notes.items():
            if note['kind']=='tweet' and note['meta'].get('tweet_canonical') and rel not in aliases:
                report.add('alias-metadata-mismatch',rel,'Markdown alias has no corresponding database row')
        status_groups=defaultdict(list); text_groups=defaultdict(list)
        # Check actual Markdown as well as the index, so an unsynced duplicate
        # or a corrupted index identity is visible.
        actual_status=defaultdict(list)
        for rel,note in notes.items():
            if note['kind']!='tweet': continue
            meta={k:str(v) for k,v in note['meta'].items() if not isinstance(v,(list,dict)) and v is not None}
            status=tweet_note_status_id(meta)
            if status and rel not in aliases: actual_status[status].append(rel)
            if rel in indexed:
                row=indexed[rel]
                minute,date=tweet_note_match_timestamp(meta)
                explicit_key=normalize_twitter_author_key(meta.get('author_key'))
                changes=[]
                if status!=(row.get('status_id') or None): changes.append('status ID')
                if explicit_key and explicit_key!=(row.get('author_key') or ''): changes.append('author_key')
                if (minute,date)!=((row.get('timestamp_minute') or None),(row.get('timestamp_date') or None)): changes.append('date')
                if changes: report.add('tweet-index-metadata-mismatch',rel,', '.join(changes))
        for status,group in actual_status.items():
            if len(group)>1: report.add('duplicate-tweet-status',status,' | '.join(sorted(group)))
        for rel,r in indexed.items():
            if rel in aliases or r['source_kind'] not in ('screenshot','plugin'): continue
            if r.get('status_id'): status_groups[r['status_id']].append(rel)
            text=tweet_duplicate_text(r.get('text'))
            if r.get('author_key') and r.get('timestamp_date') and len(text)>=40:
                text_groups[(r['author_key'],r['timestamp_date'],text)].append(r)
        for status,group in status_groups.items():
            if len(group)>1: report.add('duplicate-tweet-status',status,' | '.join(sorted(group)))
        for group in text_groups.values():
            if len(group)>1:
                ids={r['status_id'] for r in group if r.get('status_id')}
                minutes={r['timestamp_minute'] for r in group if r.get('timestamp_minute')}
                if len(ids)<=1 and len(minutes)<=1 and not (len(ids)==1 and all(r.get('status_id') for r in group)):
                    report.add('possible-duplicate-tweet',group[0]['author_key'],' | '.join(sorted(r['note_path'] for r in group)))
        catalog={r['note_path'] if r['note_path'].endswith('.md') else r['note_path']+'.md' for r in tables['tweet_catalog']}
        # Mirror exact-ID deduplication in the current ingestor, rather than
        # treating deliberately retained aliases or raw captures as duplicates.
        expected_catalog={r['note_path'] for r in dedup_index_records(indexed_tweet_records(db))} if all(sx_rows(db,t) is not None for t in ('tweet_note_index','tweet_aliases')) else set()
        for rel in sorted(expected_catalog-catalog): report.add('catalog-missing-tweet',rel,'Canonical indexed tweet absent from catalog')
        for rel in sorted(catalog-expected_catalog): report.add('catalog-extra-tweet',rel,'Catalog not consistent with canonical tweet index')
        tag_index=defaultdict(set)
        for r in tables['note_tags']: tag_index[r['note_path']].add(r['tag'])
        for rel,note in notes.items():
            tags=set(tags_from_meta_value(note['meta'].get('tags')))
            if tags!=tag_index.get(rel,set()):
                report.add('tag-index-mismatch',rel,'Markdown-only: '+', '.join(sorted(tags-tag_index[rel]))+'; DB-only: '+', '.join(sorted(tag_index[rel]-tags)))
        fingerprints={r['fingerprint'] for r in tables['tweets']}
        for r in tables['tweet_note_fingerprints']:
            if r['fingerprint'] not in fingerprints: report.add('missing-tweet-fingerprint',r['note_path'],r['fingerprint'])
        for r in tables['tweet_sources']:
            if r['fingerprint'] not in fingerprints: report.add('dangling-tweet-source',r['source_path'],r['fingerprint'])
        for r in tables['ingest_files']:
            kind=sx_ledger_kind(r['kind']); source=r.get('output_path') or r['kind']+':'+r['sha256'][:12]
            if r.get('error'):
                report.add('recorded-ingestion-failure',source,str(r['error'])[:240])
            if r.get('processed_at') and not r.get('error') and r.get('output_path') and r['output_path'] not in inventory:
                report.add('missing-ledger-output',r['output_path'],r['kind'],'error')
            # YouTube uses source-ID hashes rather than bytes. No network audit.
            if kind!='youtube':
                p=raw_check(kind,r.get('raw_root'),r.get('raw_relpath'),r.get('raw_path'),source,r['sha256'])
                if p is not None and r.get('output_path'): known_raw[r['output_path']]=p
        for r in tables['tweet_live_captures']:
            p=raw_check('tweet',None,None,r['source_path'],'capture '+r['status_id'],r['sha256'])
            if p and p.is_relative_to(root): raw_captures.add(p)
        for table,idfield in (('tweet_evidence','source_id'),('tweet_sources','screenshot_sha256'),('tweet_source_links','screenshot_sha256')):
            for r in tables[table]:
                p=raw_check('tweet',None,None,r['source_path'],table+': '+str(r.get('note_path') or r.get('fingerprint')),r[idfield])
                if p and p.suffix.lower()=='.json' and p.is_relative_to(root): raw_captures.add(p)
        for r in tables['raw_source_index']:
            raw_check('book' if r['category']=='books' else r['category'],r['root_name'],r['relpath'],'','raw_source_index',r['sha256'],cache_entry=True)
    except (sqlite3.Error,OSError,ValueError) as e:
        report.add('database-audit-error','index.sqlite',e,'error')
    finally:
        if db is not None: db.close()
    # Compare note locators with the ledger's current portable locators. A raw
    # file moved by the user is a diagnostic, never grounds for note deletion.
    for rel,note in notes.items():
        kind=note['kind']; meta=note['meta']
        if meta.get('raw_root') and meta.get('raw_relpath'):
            p=raw_check(kind,meta['raw_root'],meta['raw_relpath'],'',rel)
            if p and rel in known_raw and p.resolve(strict=False)!=known_raw[rel].resolve(strict=False):
                report.add('raw-locator-mismatch',rel,'Markdown: '+str(p)+'; DB: '+str(known_raw[rel]))
        if kind!='tweet' and note['body_digest']:
            hashes[note['body_digest']].append(rel)
    for group in hashes.values():
        if len(group)>1: report.add('duplicate-note-body',group[0],' | '.join(sorted(group)))
    # Deep verification also covers content-addressed tweet media and captured
    # JSON that has not yet been indexed (e.g. a mobile save).
    if args.deep:
        for p in sx_walk(sx_relative(root,'reference/tweets/assets')):
            m=re.fullmatch(r'([0-9a-f]{64})\.[A-Za-z0-9]+',p.name)
            if m: raw_check('tweet',None,None,p.relative_to(root).as_posix(),'content-addressed media',m[1])
        rawdir=sx_relative(root,'reference/tweets/raw')
        if rawdir.is_dir():
            for p in rawdir.glob('*.json'):
                m=re.fullmatch(r'(?:live|legacy)-\d+-([0-9a-f]{64})\.json',p.name)
                if m and not p.is_symlink(): raw_check('tweet',None,None,p.relative_to(root).as_posix(),'capture filename hash',m[1])
    report.stats['Known raw paths checked']=len(checked_raw)
    report.stats['Raw files hashed']=len(hash_cache)
    sx_doctor_links(root,inventory,report,raw_captures)
    report.items.sort(key=lambda i:(i['category'],i['path'],i['detail']))
    categories=Counter(i['category'] for i in report.items)
    if args.json:
        print(json.dumps(dict(mode='deep' if args.deep else 'standard',statistics=report.stats,counts=dict(categories),findings=report.items),ensure_ascii=False,indent=2))
    else:
        print('Source library doctor — '+('deep' if args.deep else 'standard')+' (read-only)')
        for k,v in report.stats.items(): print(f'  {k}: {v:,}')
        print(f"\n{'REVIEW REQUIRED' if report.items else 'PASS'} — {len(report.items)} findings ({sum(i['severity']=='error' for i in report.items)} errors)")
        for category,count in sorted(categories.items()):
            print(f'\n{category} ({count})')
            group=[i for i in report.items if i['category']==category]
            for i in group if args.all else group[:8]: print('  '+i['path']+' — '+i['detail'])
            if not args.all and count>8: print(f'  … {count-8} more; use --all or --json')
        print('\nNo repairs performed. Orphan/duplicate/link findings are review candidates; never delete raw files based on this report.')
    return 1 if report.items else 0


def sx_command(argv):
    try:
        if argv[0]=='doctor': return sx_doctor(argv[1:])
        return sx_export(argv[1:],timeline=argv[0]=='timeline') or 0
    except (OSError,UnicodeError,ValueError,sqlite3.Error) as exc:
        print(f'{CLI_NAME} {argv[0]}: {exc}',file=sys.stderr)
        return 2


def export_main(argv):
    """Separate export interface; never dispatch to the acquisition writer."""
    if argv and argv[0] == "machine":
        from _source_machine import run as machine_run
        if len(argv) < 2 or argv[1] not in {"inventory", "observe"}:
            die("docexport machine supports inventory and observe; use docget machine for acquisition and receipts")
        return machine_run(argv[1:], sys.modules[__name__])
    if argv and argv[0] == "timeline":
        return sx_command(argv)
    if argv and argv[0] == "completion":
        ap = argparse.ArgumentParser(prog="docexport completion")
        ap.add_argument("shell", choices=("zsh",))
        ap.parse_args(argv[1:])
        print("""#compdef docexport
_arguments \\
  '1:export mode or author:(author timeline machine completion)' \\
  '*--author[exact author key]:author:' \\
  '*--tags[filter tags]:tags:' \\
  '*--kind[filter kind]:kind:(tweet website document book clipping image transcript)' \\
  '--since[inclusive date]:date:' '--until[inclusive date]:date:' \\
  '--timeline[chronological order]' '--query[lexical search]:query:' \\
  '--tokens[token budget]:tokens:' '--new-since[checkpoint]:name:' \\
  '--checkpoint[advance checkpoint]:name:' '--raw[retain source scaffolding]' \\
  '--no-citations[omit added references]' '--vault[vault root]:directory:_directories' \\
  '--help[show help]'""")
        return 0
    return sx_command(["export", *(argv or ["--help"])])


def usage():
    print(
        "usage:\n"
        "  ingest-source config set-key|clear-key|show\n"
        "  ingest-source config set-vision-chain PROVIDER [PROVIDER ...]\n"
        "  ingest-source config raw-root books NAME PATH [--default]\n"
        "  ingest-source config raw-roots\n"
        "  ingest-source completion zsh  # emit zsh completion definition\n"
        "  ingest-source init\n"
        "  ingest-source tweet URL [URL ...] [--from-file FILE] [--tags TAGS]\n"
        "  ingest-source tweets [PATH ...] [--tags TAGS] [--tags-from-path] [--model MODEL] [--retry-failed]\n"
        "  ingest-source tweets --count [--author @HANDLE]\n"
        "  ingest-source tweets --audit-dates\n"
        "  ingest-source tweets --audit-splits\n"
        "  ingest-source tweets --reindex [PATH ...] [--force] [--retry-failed] [--model MODEL]\n"
        "  ingest-source tweets --index\n"
        "  ingest-source tweets --rebuild\n"
        "  ingest-source clippings [IMAGE_OR_DIR ...] [--tags TAGS] [--tags-from-path]\n"
        "  ingest-source book [FILE_OR_DIR ...] [--tags TAGS] [--tags-from-path] [--reindex] [--preserve-layout] [--page-markers] [--no-chapters] [--inspect-structure]\n"
        "  ingest-source document [FILE_OR_DIR ...] [--tags TAGS] [--tags-from-path] [--reindex] [--preserve-layout] [--page-markers] [--no-sections] [--inspect-structure]\n"
        "  ingest-source views [--reindex-authors] [--no-llm]\n"
        "  ingest-source sync  # cheap metadata/index reconciliation\n"
        "  ingest-source remove book|document|tweet TARGET [TARGET ...] [--dry-run]\n"
        "  ingest-source audio [FILE_OR_DIR ...] [--tags TAGS] [--tags-from-path] [--language LANG] [--force] [--continuous-context]\n"
        "  ingest-source video [FILE_OR_DIR ...] [--tags TAGS] [--tags-from-path] [--language LANG] [--force] [--continuous-context]\n"
        "  ingest-source subtitles [FILE_OR_DIR ...] [--tags TAGS] [--tags-from-path]\n"
        "  ingest-source vtt [FILE_OR_DIR ...]  # alias\n"
        "  ingest-source images [FILE_OR_DIR ...] [--tags TAGS] [--tags-from-path]\n"
        "  ingest-source all\n"
        "  ingest-source URL|AUDIO|VIDEO|VTT|IMAGE [SOURCE ...]"
    .replace("  ingest-source ", f"  {CLI_NAME} "))

    print(f"  {CLI_NAME} machine --help\n  {CLI_NAME} doctor --help")


def main():
    argv = sys.argv[1:]
    if CLI_NAME == "docexport":
        raise SystemExit(export_main(argv))
    if CLI_NAME == "docget" and argv and argv[0] in {"export", "timeline"}:
        die("Use docexport for library export and timelines.")
    if not argv or argv == ["--help"] or argv == ["-h"]:
        usage()
        raise SystemExit(0 if argv else 2)

    if argv and argv[0] == "machine":
        from _source_machine import run as machine_run

        raise SystemExit(machine_run(argv[1:], sys.modules[__name__]))

    # Network acquisition must not hold the ingestion writer lock. A paste-only
    # desktop fetch does not create a database, archive JSON, or write a note.
    if argv and argv[0] in {"tweet", "__tweet-fetch", "__tweet-save"}:
        try:
            if argv[0] == "tweet":
                live_tweet_cli(argv[1:])
            else:
                live_plugin_cli(argv[0], argv[1:])
        except Exception as exc:
            die(str(exc))
        return

    # Read-only exports/diagnostics must bypass mutable initialization.
    if argv and argv[0] in {"export", "timeline", "doctor"}:
        raise SystemExit(sx_command(argv))

    # Shell completion must remain usable without vault layout/SQLite
    # initialization because zsh may invoke it repeatedly while typing.
    if argv and argv[0] == "completion":
        completion_command(argv[1:])
        return
    if argv and argv[0] == "__complete":
        completion_backend_command(argv[1:])
        return

    # Global configuration does not require being inside an Obsidian vault.
    if argv and argv[0] == "config":
        config_command(argv[1:])
        return

    root = vault_root()
    d = ensure_layout(root)
    import fcntl
    lock = (d['state']/'writer.lock').open('a')
    fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
    db = db_open(d["state"] / "index.sqlite")

    try:
        # `--tags-from-path` depends on the CURRENT user-maintained Obsidian tag
        # vocabulary. Refresh only the cheap Markdown -> note_tags mirror here;
        # do not run full `sync`, rebuild views, parse sources, or call models.
        if "--tags-from-path" in argv:
            sync_all_note_tags(db, root, d)
            set_active_path_tag_vocabulary(db)


        if argv[0] == "init":
            ui_section("Reference tree ready")
            for p in sorted(
                {x for x in d.values() if x != d["state"]},
                key=lambda x: str(x),
            ):
                ui_note(str(p.relative_to(root)))
        elif argv[0] == "tweets":
            tweets_command(argv[1:], root, d, db)
        elif argv[0] == "clippings":
            clippings_command(argv[1:], root, d, db)
        elif argv[0] in {"book", "books"}:
            book_command(argv[1:], root, d, db)
        elif argv[0] == "document":
            document_command(argv[1:], root, d, db)
        elif argv[0] == "views":
            views_command(argv[1:], root, d, db)
        elif argv[0] == "sync":
            sync_command(root, d, db)
        elif argv[0] == "tweet-live":
            tweet_live_command(argv[1:],root,d,db)
        elif argv[0] in {"remove", "delete"}:
            remove_command(argv[1:], root, d, db)
        elif argv[0] == "audio":
            audio_command(argv[1:], root, d, db)
        elif argv[0] == "video":
            video_command(argv[1:], root, d, db)
        elif argv[0] in {"subtitles", "vtt"}:
            subtitles_command(argv[1:], root, d, db)
        elif argv[0] == "images":
            images_command(argv[1:], root, d, db)
        elif argv[0] == "all":
            all_command(root, d, db)
        else:
            general_command(argv, root, d, db)

    finally:
        db.close()
        lock.close()


def entrypoint():
    try:
        main()
    except KeyboardInterrupt:
        print("", file=sys.stderr)
        ui_warning(
            "interrupted; completed work was preserved and the current "
            "item will remain retryable"
        )
        raise SystemExit(130)


if __name__ == "__main__":
    entrypoint()

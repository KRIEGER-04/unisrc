"""Offline, consented source files and native extractions. No provider or network calls."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

import _source_machine as m

MIME = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".vtt": "text/vtt",
    ".json": "application/json",
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".wav": "audio/wav",
    ".html": "text/html",
}
SUFFIX = {
    "web": {".md", ".txt", ".html", ".vtt", ".pdf", ".json"},
    "document": {".md", ".txt", ".pdf"},
    "tweet": {".md"},
    "youtube": {".vtt"},
    "image": {".png", ".jpg", ".jpeg"},
    "audio": {".wav"},
    "article": {".txt", ".md"},
}


def capabilities():
    return {
        "receipt": "IngestResult/v2",
        "network": False,
        "paid": False,
        "max_total_bytes": 24 * 1024 * 1024,
        "max_attachments": 6,
        "profiles": {k: sorted(v) for k, v in SUFFIX.items()},
        "pdf_text": bool(shutil.which("pdftotext")),
        "image_ocr": bool(shutil.which("tesseract")),
        "audio_transcription": "operator-supplied text attachment only",
    }


def check_file(name, folder):
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,100}", name
    ):
        raise ValueError("unsafe filename")
    ext = Path(name).suffix.lower()
    if ext not in MIME:
        raise ValueError("unsupported file type")
    data = m.read_file(folder / name, 16 * 1024 * 1024)
    magic = {
        ".png": b"\x89PNG\r\n\x1a\n",
        ".jpg": b"\xff\xd8\xff",
        ".jpeg": b"\xff\xd8\xff",
        ".wav": b"RIFF",
        ".pdf": b"%PDF-",
    }
    if not data or ext in magic and not data.startswith(magic[ext]):
        raise ValueError("media type mismatch")
    if ext == ".wav" and data[8:12] != b"WAVE":
        raise ValueError("expected WAVE")
    if MIME[ext].startswith("text/"):
        data.decode("utf-8")
    return data


def normalize(core, desc, source, attachments):
    profile = desc["profile"]
    key = desc["source_id"]
    ext = source.suffix.lower()
    if profile == "youtube":
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{11}", key)
            or not re.fullmatch(r"[a-zA-Z0-9-]{2,32}", desc.get("language", ""))
            or desc.get("caption_source")
            not in {"creator", "automatic", "transcription"}
        ):
            raise ValueError("caption provenance required")
        cues = core.parse_webvtt(source.read_text())
        if not cues:
            raise ValueError("no timed captions")
        return "\n".join(
            f"{c['start']:.3f}–{c['end']:.3f} {c['text']}" for c in cues
        ), "caption_track"
    if profile == "tweet":
        if core.tweet_note_status_id(core.parse_frontmatter(source)) != key:
            raise ValueError("tweet ID mismatch")
        return core.extract_main_tweet_text(
            source
        ) or "Captured note has no extractable post text.", "partial"
    if ext == ".pdf":
        if shutil.which("pdftotext"):
            try:
                return core.render_pdf_pages(
                    core.extract_pdf_pages(source), page_markers=True
                ), "text_layer"
            except (SystemExit, RuntimeError, subprocess.SubprocessError):
                pass
        return "Original PDF archived. Text extraction unavailable.", "partial"
    if profile == "image":
        if shutil.which("tesseract"):
            p = subprocess.run(
                ["tesseract", str(source), "stdout"], capture_output=True, timeout=30
            )
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.decode("utf-8"), "ocr_partial"
        return "Image archived. OCR unavailable.", "partial"
    if profile == "audio":
        transcripts = [
            data.decode("utf-8") for name, data in attachments if name.endswith(".txt")
        ]
        return (
            "\n".join(transcripts)
            if transcripts
            else "Audio archived. Transcript unavailable."
        ), "partial"
    return source.read_text(
        encoding="utf-8"
    ), "partial" if profile == "article" else "supplied_document"


def replay(core, root, paths, args, unused, base):
    folder = (
        paths["state"]
        / "machine"
        / ("bundle-" + hashlib.sha256(args.request_id.encode()).hexdigest())
    )
    if folder.parent.is_symlink() or folder.is_symlink():
        raise ValueError("invalid receipt location")
    if not folder.exists():
        raise m.MachineError("rejected", "no_native_attempt")
    value = m.read_json(folder / "receipt.json")
    if any(value.get(k) != v for k, v in base.items()):
        raise ValueError("receipt belongs to another assignment")
    for i, part in enumerate(value["outputs"]):
        path = folder / ("a" + str(i))
        if part["snapshot_path"] != str(path.relative_to(root)) or part[
            "sha256"
        ] != m.digest(m.read_file(path, m.MAX_NOTE_BYTES)):
            raise ValueError("immutable receipt damaged")
    return value


def ingest(core, root, paths, args, _, base):
    desc = m.read_json(args.source)
    if set(desc) - {
        "profile",
        "source_id",
        "source",
        "attachments",
        "language",
        "caption_source",
        "source_url",
        "captured_at",
        "retrieval",
        "retrieved_from",
        "reason",
        "capture_binding",
        "snapshot_scope",
    }:
        raise ValueError("unknown descriptor field")
    profile = desc["profile"]
    key = desc["source_id"]
    if profile not in SUFFIX or not m.OPAQUE_ID.fullmatch(key):
        raise ValueError("invalid profile or stable source ID")
    if "source_url" in desc:
        url = urlsplit(desc["source_url"])
        if (
            url.scheme not in {"https", "http"}
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
            or len(desc["source_url"]) > 2048
            or (url.query and profile != "web")
        ):
            raise ValueError("supply a canonical source URL without private parameters")
    if (
        "captured_at" in desc
        and datetime.fromisoformat(desc["captured_at"]).utcoffset() is None
    ):
        raise ValueError("capture time needs a timezone")
    if profile == "article" and not {"source_url", "captured_at"} <= desc.keys():
        raise ValueError("article capture requires original locator and capture time")
    if profile == "web":
        if desc.get("retrieval") not in {
            "complete",
            "failed",
            "blocked",
            "not_requested",
        }:
            raise ValueError("invalid web retrieval disposition")
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", desc.get("capture_binding", "")):
            raise ValueError("web input binding required")
    elif {"reason", "retrieval", "retrieved_from", "capture_binding", "snapshot_scope"} & desc.keys():
        raise ValueError("unexpected web disposition")
    names = [desc["source"], *desc.get("attachments", [])]
    if (
        len(names) > 7
        or len(set(names)) != len(names)
        or Path(names[0]).suffix.lower() not in SUFFIX[profile]
    ):
        raise ValueError("invalid profile inputs")
    inputs = []
    total = 0
    for name in names:
        data = check_file(name, args.source.parent)
        total += len(data)
        if total > 24 * 1024 * 1024:
            raise ValueError("bundle exceeds byte limit")
        inputs.append((name, data))
    binding = m.digest(
        m.json_bytes(
            {
                "descriptor": desc,
                "inputs": [m.digest(d) for _, d in inputs],
                "request": base,
            }
        )
    )
    spool = paths["state"] / "machine"
    m.make_directory(spool)
    folder = spool / ("bundle-" + hashlib.sha256(args.request_id.encode()).hexdigest())
    m.make_directory(folder)
    receipt = folder / "receipt.json"
    if receipt.exists():
        old = m.read_json(receipt)
        if old["binding"] != binding:
            raise m.MachineError("rejected", "request_conflict")
        for entry in old["outputs"]:
            if (
                m.digest(m.read_file(folder / entry["artifact_id"], m.MAX_NOTE_BYTES))
                != entry["sha256"]
            ):
                raise ValueError("damaged receipt")
        return old
    intent = folder / "intent"
    if intent.exists() and m.read_file(intent, 128).decode() != binding:
        raise m.MachineError("rejected", "request_conflict")
    if not intent.exists():
        m.write_file(intent, binding.encode())
        m.fsync_dir(folder)
    assets = paths["documents"] / "assets"
    m.make_directory(assets)
    bundle_dir = assets / "captures"
    m.make_directory(bundle_dir)
    outputs = []

    def save(role, name, data, rel, provenance):
        aid = "a" + str(len(outputs))
        path = folder / aid
        if not path.exists():
            m.write_file(path, data)
        if m.digest(m.read_file(path, m.MAX_NOTE_BYTES)) != m.digest(data):
            raise ValueError("conflicting snapshot")
        outputs.append(
            {
                "artifact_id": aid,
                "role": role,
                "ordinal": len(outputs),
                "name": name,
                "media_type": MIME[Path(name).suffix.lower()],
                "bytes": len(data),
                "sha256": m.digest(data),
                "vault_relative_path": rel,
                "provenance": provenance,
                "snapshot_path": path.relative_to(root).as_posix(),
            }
        )

    with tempfile.TemporaryDirectory(dir=folder) as work:
        work = Path(work)
        for i, (name, data) in enumerate(inputs):
            ext = Path(name).suffix.lower()
            target = bundle_dir / (hashlib.sha256(data).hexdigest() + ext)
            if not target.exists():
                m.write_file(target, data)
            if m.digest(m.read_file(target, m.MAX_SOURCE_BYTES)) != m.digest(data):
                raise ValueError("vault asset conflict")
            save(
                "original_document" if i == 0 else "attachment",
                name,
                data,
                target.relative_to(root).as_posix(),
                "supplied",
            )
        m.fsync_dir(bundle_dir)
        source = work / names[0]
        m.write_file(source, inputs[0][1])
        if profile == "web":
            from _source_web import render

            body, coverage = render(core, desc, inputs)
        else:
            body, coverage = normalize(core, desc, source, inputs[1:])
        text = work / "Captured reference.txt"
        rendered = f"{profile} {key}\n\n{body}\n\n" + "\n".join(
            "[[" + e["vault_relative_path"] + "]]" for e in outputs
        )
        encoded = rendered.encode()
        if len(encoded) > 4 * 1024 * 1024:
            raise m.MachineError("unsupported", "normalized_text_too_large")
        # Native ledger and layout remain the single authoritative Markdown writer.
        inner = SimpleNamespace(request_id="normalized-" + binding[7:], source=text)
        if profile == "web":
            index = paths["state"] / "machine" / "web-projections"
            m.make_directory(index)
            marker = index / hashlib.sha256(encoded).hexdigest()
            if not marker.exists():
                m.write_file(marker, b"web")
                m.fsync_dir(index)
        native = m.capture_locked(
            core,
            root,
            paths,
            inner,
            encoded,
            {
                "type": "IngestResult/v1",
                "schema_version": 1,
                "request_id": inner.request_id,
                "vault_id": args.vault_id,
                "policy_ref": args.policy_ref,
            },
        )
        note = next(a for a in native["outputs"] if a["role"] == "normalized_note")
        exact = m.read_file(root / note["snapshot_path"], m.MAX_NOTE_BYTES)
        save(
            "normalized_note", "note.md", exact, note["vault_relative_path"], "derived"
        )
    result = base | {
        "binding": binding,
        **({"capture_binding":desc["capture_binding"]} if profile=="web" else {}),
        "status": "created",
        "profile": profile,
        "external_id": key,
        "coverage": coverage,
        "qualifiers": {
            k: desc[k]
            for k in ("language", "caption_source", "source_url", "captured_at", "retrieval", "retrieved_from","reason")
            if k in desc
        },
        "observed_at": datetime.now(UTC).isoformat(),
        "outputs": outputs,
    }
    with tempfile.TemporaryDirectory(dir=folder) as td:
        staged = Path(td) / "result"
        m.write_file(staged, m.json_bytes(result))
        os.replace(staged, receipt)
    m.fsync_dir(folder)
    return result

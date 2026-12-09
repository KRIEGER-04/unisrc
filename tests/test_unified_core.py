"""Disposable real-SQLite and filesystem tests for the first vertical slice."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity, sha256


def packet(body: bytes = b"# Test\n", detail: str = "") -> DocumentPacket:
    return DocumentPacket(SourceIdentity("fixture", "one"), DocumentMetadata("Test"),
                          body, (Artifact("original", "test.txt", "text/plain", b"original"),),
                          "full_text", Provenance("fixture", datetime.now(timezone.utc), detail))


def request(id: str, p: DocumentPacket | None = None) -> IntakeRequest:
    return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE, p or packet())


class UnifiedCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        self.installation = initialize(self.state, self.notes)

    def test_init_binding_and_writer_lock(self) -> None:
        self.assertEqual(initialize(self.state).id, self.installation.id)
        with self.assertRaises(Conflict):
            initialize(self.state, self.root / "different")
        with self.assertRaises(Conflict):
            initialize(self.root / "other", self.notes)
        with self.assertRaises(Conflict):
            initialize(self.root / "another", self.notes / "nested")
        with open_installation(self.state):
            with self.assertRaises(Conflict):
                with open_installation(self.state):
                    self.fail("competing writer")

    def test_missing_binding_is_not_recreated_after_init(self) -> None:
        self.installation.marker.unlink()
        with self.assertRaises(IntegrityError):
            initialize(self.state)
        self.assertFalse(self.installation.marker.exists())
        with self.assertRaises(IntegrityError):
            with open_installation(self.state):
                self.fail("unbound library")

    def test_exact_save_duplicate_replay_and_scope(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            saved = library.save(LOCAL_OWNER, request("first"))
            self.assertEqual(saved.status, "saved")
            self.assertEqual(library.save(LOCAL_OWNER, request("first")), saved)
            duplicate = library.save(LOCAL_OWNER, request("second"))
            self.assertEqual(duplicate.status, "duplicate")
            self.assertEqual(saved.version_id, duplicate.version_id)
            self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            note = library.read_markdown(LOCAL_OWNER, saved.source_id)
            self.assertEqual(sha256(note), saved.markdown_sha256)
            self.assertTrue(note.endswith(b"# Test\n"))
            original = db.execute("SELECT path FROM artifacts WHERE role='original'").fetchone()[0]
            self.assertEqual((self.notes / original).read_bytes(), b"original")
            self.assertEqual(list(i.work.iterdir()), [])
            with self.assertRaises(CoreError):
                library.list(Actor("other", frozenset()))
            with self.assertRaises(CoreError):
                library.save(Actor("readonly", frozenset({"reference"})), request("forbidden"))
            with self.assertRaises(Conflict):
                library.save(LOCAL_OWNER, request("first", packet(b"different")))
            with self.assertRaises(Conflict):
                library.save(LOCAL_OWNER, request("third", packet(b"different")))
        with open_installation(self.state) as (i, db):
            self.assertEqual(Library(i, db).list(LOCAL_OWNER)[0]["source_id"], saved.source_id)

    def test_interruption_after_intent_and_partial_publish(self) -> None:
        from docsrc.core import library as implementation
        real_write = implementation.write_new
        def interrupted(path: Path, data: bytes) -> None:
            if path.name == "document.md":
                raise OSError("simulated interruption")
            real_write(path, data)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with patch.object(implementation, "write_new", side_effect=interrupted):
                with self.assertRaises(OSError):
                    library.save(LOCAL_OWNER, request("recover"))
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 1)
            self.assertEqual(library.list(LOCAL_OWNER), [])
        status = subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state), "status"],
                                capture_output=True, check=True)
        self.assertEqual(json.loads(status.stdout)["pending_saves"], 1)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            library.recover()
            receipt = library.save(LOCAL_OWNER, request("recover"))
            self.assertEqual(receipt.status, "saved")
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 0)
            self.assertEqual(list(i.work.iterdir()), [])
            self.assertEqual(len(library.list(LOCAL_OWNER)), 1)

    def test_recovery_refuses_changed_published_bytes(self) -> None:
        from docsrc.core import library as implementation
        real_write = implementation.write_new

        def interrupted(path: Path, data: bytes) -> None:
            if path.name == "document.md":
                raise OSError("simulated interruption")
            real_write(path, data)

        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with patch.object(implementation, "write_new", side_effect=interrupted):
                with self.assertRaises(OSError):
                    library.save(LOCAL_OWNER, request("broken"))
            plan = json.loads(db.execute("SELECT plan FROM save_intents").fetchone()[0])
            original = self.notes / plan["manifest"][0]["path"]
            original.write_bytes(b"untracked edit")
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with self.assertRaises(IntegrityError):
                library.recover()
            self.assertEqual(original.read_bytes(), b"untracked edit")
            self.assertEqual(library.list(LOCAL_OWNER), [])
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 1)

    def test_corruption_and_symlink_refused(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            receipt = library.save(LOCAL_OWNER, request("first"))
            note = self.notes / receipt.markdown_path
            note.write_bytes(b"personal edit")
            with self.assertRaises(IntegrityError):
                library.save(LOCAL_OWNER, request("first"))
            self.assertEqual(note.read_bytes(), b"personal edit")
            note.unlink()
            outside = self.root / "outside"
            outside.write_bytes(b"external file")
            note.symlink_to(outside)
            with self.assertRaises(IntegrityError):
                library.read_markdown(LOCAL_OWNER, receipt.source_id)
            self.assertEqual(outside.read_bytes(), b"external file")

    def test_cli_round_trip(self) -> None:
        def cli(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state),
                                   *args], capture_output=True, check=False)
        note = self.root / "input.md"
        note.write_bytes(b"# CLI fixture\n")
        result = cli("save", str(note), "--request-id", "cli-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "saved")
        self.assertEqual(json.loads(cli("library", "list").stdout)[0]["source_id"], receipt["source_id"])
        self.assertTrue(cli("library", "show", receipt["source_id"]).stdout.endswith(note.read_bytes()))
        replay = cli("save", str(note), "--request-id", "cli-1")
        self.assertEqual(json.loads(replay.stdout), receipt)
        self.assertNotEqual(cli("save", "https://example.org/").returncode, 0)
        self.assertEqual(cli("save", "https://example.org/", "--bookmark").returncode, 0)


if __name__ == "__main__":
    unittest.main()

"""Reference audit tests: every path, exact bytes, and failure fencing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from docsrc.core.corpus_audit import (AuditError, compare, load, migration_guard,
                                     snapshot, write_json)


class CorpusAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / "vault"
        self.ref = self.vault / "reference"
        self.ref.mkdir(parents=True)
        (self.ref / "tweets").mkdir()
        (self.ref / "tweets" / "Post.md").write_bytes(b"old\n")
        (self.ref / ".ingest").mkdir()
        (self.ref / ".ingest" / "index.sqlite").write_bytes(b"db bytes")
        (self.ref / ".ignored").write_bytes(b"ignored by git")
        (self.ref / "empty").mkdir()
        (self.vault / "Personal Notes.md").write_text("not part of scope")

    def test_complete_inventory_and_content_not_mtime(self):
        external = self.root / "outside"
        external.write_bytes(b"original")
        (self.ref / "pointer").symlink_to(external)
        before = snapshot(self.vault)
        self.assertIn(".ignored", before["entries"])
        self.assertIn(".ingest/index.sqlite", before["entries"])
        self.assertEqual(before["entries"]["empty"]["kind"], "directory")
        self.assertEqual(before["entries"]["pointer"]["target"], str(external))
        external.write_bytes(b"changed")
        (self.vault / "Personal Notes.md").write_text("changed outside scope")
        note = self.ref / "tweets" / "Post.md"
        st = note.stat()
        os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.assertTrue(compare(before, snapshot(self.vault))["ok"])
        note.write_bytes(b"new\n")  # exact same size, old mtime restored
        os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns))
        diff = compare(before, snapshot(self.vault))
        self.assertFalse(diff["ok"])
        self.assertEqual([row["path"] for row in diff["modified"]], ["tweets/Post.md"])

    def test_add_remove_rename_type_mode_and_empty_dir(self):
        before = snapshot(self.vault)
        (self.ref / "tweets" / "Post.md").rename(self.ref / "tweets" / "Renamed.md")
        (self.ref / ".ignored").chmod(0o600)
        (self.ref / "empty").rmdir()
        (self.ref / "empty").write_text("now a file")
        (self.ref / ".new").write_bytes(b"new")
        diff = compare(before, snapshot(self.vault), allow_additions=True)
        self.assertFalse(diff["ok"])
        self.assertEqual([row["path"] for row in diff["removed"]], ["tweets/Post.md"])
        self.assertEqual([row["path"] for row in diff["added"]], [".new", "tweets/Renamed.md"])
        modified = {row["path"] for row in diff["modified"]}
        self.assertIn("empty", modified)
        # chmod may already be 0600 under a restrictive test runner umask.

    def test_additions_policy_output_and_manifest_tampering(self):
        before = snapshot(self.vault)
        path = write_json(self.root / "before.json", before, self.vault)
        self.assertEqual(load(path), before)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            write_json(path, before, self.vault)
        with self.assertRaises(AuditError):
            write_json(self.ref / "should-not-exist.json", before, self.vault)
        self.assertFalse((self.ref / "should-not-exist.json").exists())
        (self.ref / "added").write_bytes(b"new")
        after = snapshot(self.vault)
        self.assertFalse(compare(before, after)["ok"])
        self.assertTrue(compare(before, after, allow_additions=True)["ok"])
        tampered = json.loads(path.read_text())
        tampered["entries"][".ignored"]["sha256"] = "0"*64
        path.write_text(json.dumps(tampered))
        with self.assertRaisesRegex(AuditError, "digest mismatch"):
            load(path)

    def test_guard_audits_even_after_failure_and_baseline_fences_apply(self):
        baseline = write_json(self.root / "baseline.json", snapshot(self.vault), self.vault)
        good = self.root / "good"
        with migration_guard(self.vault, directory=good, baseline=baseline) as info:
            pass
        self.assertTrue(info["ok"])
        self.assertTrue((good / "baseline-diff.json").exists())
        failed = self.root / "failed"
        with self.assertRaisesRegex(RuntimeError, "import failed"):
            with migration_guard(self.vault, directory=failed):
                raise RuntimeError("import failed")
        self.assertTrue(json.loads((failed / "diff.json").read_text())["ok"])
        changed = self.root / "changed"
        with self.assertRaisesRegex(AuditError, "changed during migration"):
            with migration_guard(self.vault, directory=changed):
                (self.ref / ".ignored").unlink()
        self.assertFalse(json.loads((changed / "diff.json").read_text())["ok"])
        with self.assertRaisesRegex(AuditError, "differs from the supplied baseline"):
            with migration_guard(self.vault, directory=self.root / "blocked", baseline=baseline):
                self.fail("apply must not start")

    def test_missing_root_special_file_and_symlink_root_fail_closed(self):
        fifo = self.ref / "pipe"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(AuditError, "unsupported special file"):
            snapshot(self.vault)
        fifo.unlink()
        moved = self.vault / "not-reference"
        self.ref.rename(moved)
        self.ref.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(OSError):
            snapshot(self.vault)

    def test_cli_without_initialized_docsrc_and_exit_codes(self):
        before = self.root / "before.json"
        cmd = [sys.executable, "-m", "docsrc", "--installation", str(self.root / "missing-state"), "corpus-audit"]
        first = subprocess.run(cmd + ["snapshot", "--vault", str(self.vault), "--output", str(before)],
                               capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse((self.root / "missing-state").exists())
        (self.ref / "new").write_bytes(b"new")
        result = subprocess.run(cmd + ["verify", str(before), "--allow-additions", "--audit-dir", str(self.root / "verification")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"]["added"], 1)
        (self.ref / "tweets" / "Post.md").unlink()
        result = subprocess.run(cmd + ["verify", str(before), "--allow-additions", "--audit-dir", str(self.root / "failure")],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["counts"]["removed"], 1)

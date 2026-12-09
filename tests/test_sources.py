from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


TOOLS = Path(__file__).resolve().parents[1] / "tools"


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class SourcesTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.vault = self.workspace / "vault"
        (self.vault / ".obsidian").mkdir(parents=True)
        self.source = self.workspace / "Example.txt"
        self.source.write_bytes(b"Synthetic reference: caf\xc3\xa9 and CRLF.\r\n")

        # Fail deterministic fixtures if a regression attempts a provider call.
        network_guard = self.workspace / "network-guard"
        network_guard.mkdir()
        (network_guard / "sitecustomize.py").write_text(
            "import socket\n"
            "def disallowed(*args, **kwargs):\n"
            "    raise AssertionError('This fixture has no network access')\n"
            "socket.socket.connect = disallowed\n",
            encoding="utf-8",
        )
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.workspace),
            "PYTHONPATH": str(network_guard),
            "NO_COLOR": "1",
        }

    def invoke(
        self, *args: str, executable: str = "docget", input_text: str | None = None,
        cwd: Path | None = None, env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(TOOLS / executable), *args], cwd=cwd or self.vault,
            env=env or self.env, input=input_text, capture_output=True, text=True, timeout=15,
        )

    def capture(self, request: str = "request-1", *, policy: str = "owner_local", **kwargs):
        result = self.invoke(
            "machine", "document", "--vault-id", "test-vault", "--request-id", request,
            "--policy-ref", policy, "--", str(self.source), **kwargs,
        )
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stderr)
        return result, json.loads(result.stdout)

    def assert_snapshot(self, output: dict) -> bytes:
        snapshot = self.vault / output["snapshot_path"]
        data = snapshot.read_bytes()
        self.assertEqual(sha(data), output["sha256"])
        self.assertEqual(len(data), output["bytes"])
        return data

    def test_plain_library_requires_explicit_binding(self):
        plain = self.workspace / "plain"
        plain.mkdir(mode=0o700)
        result, rejected = self.capture(cwd=plain)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(rejected["error"]["code"], "invalid_vault_root")
        initialized = self.invoke("machine", "init-library", "--vault-id", "test-vault", cwd=plain)
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.assertFalse((plain / ".obsidian").exists())
        result, receipt = self.capture(cwd=plain)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt["status"], "created")
        observed = self.invoke("machine", "observe", receipt["outputs"][1]["vault_relative_path"], cwd=plain, executable="docexport")
        self.assertEqual(observed.returncode, 0, observed.stderr)
        conflict = self.invoke("machine", "init-library", "--vault-id", "other-vault", cwd=plain)
        self.assertNotEqual(conflict.returncode, 0)
        (plain / ".docsrc-library").write_text("{}")
        result, rejected = self.capture(cwd=plain)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(rejected["error"]["code"], "invalid_vault_root")

    def test_create_replay_duplicate_and_immutable_note_after_edit(self):
        result, first = self.capture(env={**self.env, "INGEST_VISION_MODEL": "forbidden-model"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(first["status"], "created")
        self.assertEqual(first["type"], "IngestResult/v1")
        raw, note = first["outputs"]
        self.assertEqual(self.assert_snapshot(raw), self.source.read_bytes())
        initial_note = self.assert_snapshot(note)
        self.assertEqual((self.vault / note["vault_relative_path"]).read_bytes(), initial_note)

        note_path = self.vault / note["vault_relative_path"]
        edit = initial_note + b"\nOwner annotation.\n"
        note_path.write_bytes(edit)
        result, replay = self.capture(executable="ingest-source")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(replay, first)
        self.assertEqual(self.assert_snapshot(note), initial_note)

        result, duplicate = self.capture("request-2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(self.assert_snapshot(duplicate["outputs"][1]), edit)
        self.assertEqual(note_path.read_bytes(), edit)
        self.assertEqual(list((self.vault / "reference/documents").glob("*.md")), [note_path])

    def test_request_id_binds_bytes_and_policy(self):
        self.assertEqual(self.capture()[0].returncode, 0)
        result, receipt = self.capture(policy="different_scope")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(receipt["error"]["code"], "request_conflict")
        self.source.write_bytes(b"Different input\n")
        result, receipt = self.capture()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(receipt["error"]["code"], "request_conflict")
        self.assertEqual(len(list((self.vault / "reference/documents").glob("*.md"))), 1)

    def test_interruption_after_native_commit_requires_reconciliation(self):
        stop_before_receipt = """
import os, runpy, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import _source_machine as machine

write_file = machine.write_file

def interrupt(path, data):
    if path.name == "receipt.json":
        os._exit(77)
    return write_file(path, data)

machine.write_file = interrupt
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        attempt = subprocess.run(
            [sys.executable, "-c", stop_before_receipt, str(TOOLS / "sources"),
             "machine", "document", "--vault-id", "test-vault", "--request-id", "request-1",
             "--policy-ref", "owner_local", "--", str(self.source)],
            cwd=self.vault, env=self.env, capture_output=True, timeout=15,
        )
        self.assertEqual(attempt.returncode, 77, attempt.stderr)
        state = self.vault / "reference/.ingest"
        with sqlite3.connect(state / "index.sqlite") as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM ingest_files").fetchone()[0], 1)
        result, receipt = self.capture()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(receipt["status"], "outcome_unknown")
        self.assertEqual(receipt["error"]["code"], "capture_needs_reconciliation")
        self.assertEqual(len(list((self.vault / "reference/documents").glob("*.md"))), 1)
        self.assertFalse(list((state / "machine").glob("*/result/receipt.json")))

    def test_corrupt_snapshot_is_detected_on_replay(self):
        result, first = self.capture()
        self.assertEqual(result.returncode, 0)
        (self.vault / first["outputs"][1]["snapshot_path"]).write_bytes(b"corruption")
        result, receipt = self.capture()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(receipt["status"], "outcome_unknown")
        self.assertFalse(receipt["outputs"])

    def test_unattended_lane_obeys_native_vault_lock(self):
        self.assertEqual(self.invoke("init").returncode, 0)
        lock_path = self.vault / "reference/.ingest/writer.lock"
        with lock_path.open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            result, receipt = self.capture()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(receipt["status"], "retryable_error")
            self.assertEqual(receipt["error"]["code"], "vault_busy")
            self.assertFalse((self.vault / "reference/.ingest/machine").exists())
        self.assertEqual(self.capture()[0].returncode, 0)

    def test_format_and_symlink_inputs_are_rejected_before_ingest(self):
        original = self.source
        self.source = self.workspace / "example.pdf"
        self.source.write_bytes(b"%PDF synthetic")
        result, receipt = self.capture()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(receipt["status"], "unsupported")
        self.source = self.workspace / "linked.txt"
        self.source.symlink_to(original)
        result, receipt = self.capture()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(receipt["error"]["code"], "invalid_text_input")
        self.assertFalse((self.vault / "reference").exists())

    def test_legacy_document_and_corpus_export_use_same_layout(self):
        manual = self.invoke("document", str(self.source), executable="ingest-source")
        self.assertEqual(manual.returncode, 0, manual.stderr)
        result, receipt = self.capture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt["status"], "duplicate")
        export = self.invoke("--kind", "document", executable="docexport")
        self.assertEqual(export.returncode, 0, export.stderr)
        self.assertIn("Synthetic reference", export.stdout)
        self.assertEqual(len(list((self.vault / "reference/documents").glob("*.md"))), 1)

    def test_separate_cli_help_and_export_boundary(self):
        outside = self.workspace
        for executable in ("docget", "docexport"):
            help_result = self.invoke("--help", executable=executable, cwd=outside)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn(executable, help_result.stdout)
        self.assertFalse((outside / "reference").exists())
        self.assertNotEqual(self.invoke("export", "--kind", "document").returncode, 0)
        self.assertNotEqual(self.invoke("machine", "document", executable="docexport").returncode, 0)
        self.assertFalse((self.vault / "reference").exists())
        self.assertEqual(self.capture()[0].returncode, 0)
        old = self.invoke("export", "--kind", "document", executable="src")
        new = self.invoke("--kind", "document", executable="docexport")
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertEqual(new.returncode, 0, new.stderr)
        self.assertEqual(new.stdout, old.stdout)
        caps = self.invoke("machine", "capabilities")
        self.assertEqual(json.loads(caps.stdout)["type"], "SourceCapabilities/v1")

    def test_legacy_tweet_live_wire_and_read_only_author_export(self):
        initial = self.invoke("init", executable="ingest-source")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        url = "https://x.com/fixture_author/status/12345"
        data = json.dumps({
            "schema_version": 1, "status_id": "12345", "tweet_url": url,
            "normalized": {
                "url": url, "author_screen_name": "fixture_author",
                "author_url": "https://x.com/fixture_author", "tweet_text": "Synthetic capture body.",
                "tweet_date_iso": "2026-12-01T09:00:00Z",
            },
        }).encode()
        archive_name = f"live-12345-{hashlib.sha256(data).hexdigest()}.json"
        (self.vault / "reference/tweets/raw" / archive_name).write_bytes(data)
        draft = (
            f"---\ntype: tweet\nauthor: Fixture Author\nauthor_key: fixture_author\n"
            f"tweet_url: {url}\ntweet_date_iso: 2026-12-01T09:00:00Z\ntweet_captures: {archive_name}\n---\n\n"
            "Synthetic capture body.\n"
        )
        result = self.invoke(
            "tweet-live", "--capture", archive_name, "--filename", "Example.md",
            executable="ingest-source", input_text=draft,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'TWEET_PATH_JSON="reference/tweets/posts/Example.md"\n')
        ledger = self.vault / "reference/.ingest/index.sqlite"
        with sqlite3.connect(ledger) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM tweet_live_captures").fetchone()[0], 1)
        original_db = ledger.read_bytes()
        export = self.invoke("fixture_author", "--vault", str(self.vault), executable="export-author")
        self.assertEqual(export.returncode, 0, export.stderr)
        self.assertIn("Synthetic capture body.", export.stdout)
        canonical = self.invoke("author", "fixture_author", executable="docexport")
        self.assertEqual(canonical.returncode, 0, canonical.stderr)
        self.assertIn("Synthetic capture body.", canonical.stdout)
        observed = self.invoke("machine", "observe", "reference/tweets/posts/Example.md", executable="sources")
        self.assertEqual(observed.returncode, 0, observed.stderr)
        snapshot = json.loads(observed.stdout)
        self.assertEqual(snapshot["namespace"], "tweet_status")
        self.assertEqual(snapshot["external_id"], "12345")
        raw = next(a for a in snapshot["artifacts"] if a["role"] == "original_document")
        self.assertEqual(base64.b64decode(raw["content_base64"]), data)
        self.assertEqual(ledger.read_bytes(), original_db)


if __name__ == "__main__":
    unittest.main()

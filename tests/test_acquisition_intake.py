"""Synthetic acquisition fixtures; no live provider access."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition.dispatch import UnsupportedProfile
from docsrc.acquisition.documents import subtitles
from docsrc.acquisition.network import Redirect
from docsrc.acquisition.web import retrieve
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, sha256


def cmd(id: str, input: AcquisitionRequest) -> IntakeRequest:
    return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE, input)


def file(data: bytes, name: str = "fixture.txt", media: str = "text/plain") -> AcquisitionRequest:
    return AcquisitionRequest(file=Artifact("original", name, media, data))


class AcquisitionIntakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        initialize(self.state, self.notes)

    def test_local_cache_reprocess_and_request_binding(self) -> None:
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            item = file(b"exact original")
            first = acquire(lib, LOCAL_OWNER, cmd("first", item))
            with patch("docsrc.core.intake.produce", side_effect=AssertionError("must not re-extract")):
                self.assertEqual(acquire(lib, LOCAL_OWNER, cmd("first", item)), first)
                duplicate = acquire(lib, LOCAL_OWNER, cmd("new", item))
                self.assertEqual(duplicate.status, "duplicate")
                self.assertEqual(first.version_id, duplicate.version_id)
                with self.assertRaises(Conflict):
                    acquire(lib, LOCAL_OWNER, cmd("first", file(b"changed")))
            from docsrc.acquisition.dispatch import produce
            with patch("docsrc.core.intake.produce", wraps=produce) as processor:
                again = acquire(lib, LOCAL_OWNER, cmd("reprocess", replace(item, reprocess=True)))
                processor.assert_called_once()
                self.assertEqual(again.version_id, first.version_id)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.source_id, first.version_id,
                                               "original", "fixture.txt"), b"exact original")

    def test_web_retrieval_exact_bytes_and_replay(self) -> None:
        page = b'<html><head><title>Fixture</title><meta name="author" content="A. Writer"></head><body><nav>menu</nav><article><p>Article text.</p><script>evil()</script></article></body></html>'
        item = AcquisitionRequest("https://example.org/story")
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.web.fetch", return_value=("text/html", page)) as fetch:
                first = acquire(lib, LOCAL_OWNER, cmd("web", item))
                self.assertEqual(acquire(lib, LOCAL_OWNER, cmd("web", item)), first)
                fetch.assert_called_once()
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.source_id, first.version_id,
                                                   "original", "response.html"), page)
                current = lib.read_markdown(LOCAL_OWNER, first.source_id).decode()
                self.assertIn("Article text", current)
                self.assertNotIn("evil()", current)
                self.assertNotIn("menu", current)
                self.assertIn("A. Writer", current)
                self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "partial")
                acquire(lib, LOCAL_OWNER, cmd("refresh", item))
                self.assertEqual(fetch.call_count, 2)
            with patch("docsrc.acquisition.web.fetch", side_effect=AssertionError("no provider fallback")):
                with self.assertRaises(UnsupportedProfile):
                    acquire(lib, LOCAL_OWNER, cmd("youtube", AcquisitionRequest("https://youtu.be/fixture")))

    def test_redirect_validation_and_limits(self) -> None:
        with patch("docsrc.acquisition.web.fetch", side_effect=[Redirect("/next"), ("text/plain", b"body")]) as fetch:
            self.assertEqual(retrieve("https://example.org/start#fragment"),
                             ("https://example.org/next", "text/plain", b"body"))
            self.assertEqual(fetch.call_count, 2)
        for target in ("http://example.org/next", "https://127.0.0.1/private", "https://youtu.be/fixture"):
            with patch("docsrc.acquisition.web.fetch", side_effect=Redirect(target)) as fetch:
                with self.assertRaises((CoreError, ValueError)):
                    retrieve("https://example.org/start")
                fetch.assert_called_once()

    def test_web_failed_request_can_retry_but_not_change_binding(self) -> None:
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            item = AcquisitionRequest("https://example.org/story")
            with patch("docsrc.acquisition.web.fetch", side_effect=TimeoutError("fixture timeout")):
                with self.assertRaises(TimeoutError):
                    acquire(lib, LOCAL_OWNER, cmd("web", item))
            self.assertEqual(lib.list(LOCAL_OWNER), [])
            with self.assertRaises(Conflict):
                acquire(lib, LOCAL_OWNER, cmd("web", AcquisitionRequest("https://example.org/other")))
            with patch("docsrc.acquisition.web.fetch", return_value=("text/plain", b"retried")):
                self.assertEqual(acquire(lib, LOCAL_OWNER, cmd("web", item)).status, "saved")

    def test_subtitles_and_pdf_signature(self) -> None:
        asset = Artifact("original", "captions.vtt", "text/vtt",
                         b"WEBVTT\n\nNOTE metadata\n\n00:00:01.000 --> 00:00:03.000\n<v Speaker>Hello world</v>\n")
        packet = subtitles(asset)
        self.assertEqual(packet.assets, (asset,))
        self.assertEqual(packet.coverage, "transcript")
        self.assertIn(b"00:00:01.000", packet.markdown)
        self.assertIn(b"Hello world", packet.markdown)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with self.assertRaises(ValueError):
                acquire(lib, LOCAL_OWNER, cmd("bad", file(b"not pdf", "fake.pdf", "application/pdf")))
            self.assertEqual(lib.list(LOCAL_OWNER), [])

    def test_cli_batch_and_excluded_paths(self) -> None:
        folder = self.root / "inputs"
        folder.mkdir()
        (folder / "nested").mkdir()
        (folder / "a.txt").write_bytes(b"first")
        (folder / "nested" / "b.md").write_bytes(b"# second")
        (folder / "c.unknown").write_bytes(b"unsupported")
        (folder / ".hidden.txt").write_bytes(b"hidden")
        (folder / "linked.txt").symlink_to(folder / "a.txt")
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state), *args],
                                  capture_output=True, check=False)
        result = cli("save", str(folder), "--request-id", "batch-1", "--tag", "research")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"]["saved"], 2)
        self.assertEqual(report["counts"]["unsupported"], 1)
        self.assertEqual([Path(x["input"]).name for x in report["items"]], ["a.txt", "c.unknown", "b.md"])
        replay = json.loads(cli("save", str(folder), "--request-id", "batch-1", "--tag", "research").stdout)
        self.assertEqual([x.get("version_id") for x in replay["items"]], [x.get("version_id") for x in report["items"]])
        again = json.loads(cli("save", str(folder), "--tag", "research").stdout)
        self.assertEqual(again["counts"]["duplicate"], 2)
        records = json.loads(cli("library", "list").stdout)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r["metadata"]["tags"] == ["research"] for r in records))
        self.assertNotEqual(cli("save", str(self.notes)).returncode, 0)


if __name__ == "__main__":
    unittest.main()

"""Original tweet algorithms through the unified registry; entirely offline fixtures."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.acquisition import tweet_identity
from docsrc.acquisition.tweet_fetch import live_http
from docsrc.acquisition.network import Redirect
from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, sha256


class TweetAcquisitionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.notes = root / "notes"
        initialize(self.state, self.notes)

    def test_native_status_and_media_dedup_exact_bytes_and_refresh(self) -> None:
        url = "https://x.com/fixture/status/42"
        photo = "https://pbs.twimg.com/media/photo.jpg"
        image = b"\xff\xd8\xffsynthetic JPEG"
        node = {"id": "42", "url": url, "text": "Focal text", "lang": "en",
                "author": {"screen_name": "fixture", "name": "Fixture Writer"},
                "media": {"photos": [{"url": photo}, {"url": photo}]},
                "quote": {"text": "Quoted text", "media": {"photos": [{"url": photo}]}}}
        before = {"id": "41", "url": "https://x.com/fixture/status/41", "text": "Earlier context", "lang": "en"}
        response = json.dumps({"code": 200, "status": node, "thread": [before, node, node]}, indent=2).encode()
        calls = Counter()

        def transport(endpoint, *, media=False, **kwargs):
            calls[endpoint] += 1
            if media:
                self.assertEqual(endpoint, photo + "?name=medium")
                return image
            self.assertEqual(endpoint, "https://api.fxtwitter.com/2/thread/42")
            return response

        def command(id, locator, refresh=False):
            return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE,
                                 AcquisitionRequest(locator, reprocess=refresh))

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                first = acquire(lib, LOCAL_OWNER, command("first", url))
                alias = acquire(lib, LOCAL_OWNER, command("alias", url.replace("x.com", "twitter.com") + "?s=20"))
                replay = acquire(lib, LOCAL_OWNER, command("first", url))
                self.assertEqual(first.source_id, alias.source_id)
                self.assertEqual(first.version_id, alias.version_id)
                self.assertEqual(first, replay)
                self.assertEqual(alias.status, "duplicate")
                self.assertEqual(sum(calls.values()), 2)
                self.assertEqual(calls[photo + "?name=medium"], 1)
                self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)
                record = lib.list(LOCAL_OWNER)[0]
                self.assertEqual((record["namespace"], record["external_id"]), ("tweet_status", "42"))
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.source_id, first.version_id,
                                                   "provider_response", "response-000.json"), response)
                name = sha256(image) + ".jpg"
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.source_id, first.version_id, "media", name), image)
                note = lib.read_markdown(LOCAL_OWNER, first.source_id).decode()
                self.assertEqual(note.count("Focal text"), 1)
                self.assertIn("Earlier context", note)
                self.assertIn("Quoted text", note)
                self.assertNotIn("docsrc-asset:", note)
                self.assertIn("../../../.docsrc/assets/reference/" + sha256(image), note)
                refreshed = acquire(lib, LOCAL_OWNER, command("refresh", url, True))
                self.assertEqual(refreshed.version_id, first.version_id)
                self.assertEqual(refreshed.status, "duplicate")
                self.assertEqual(sum(calls.values()), 4)

    def test_conservative_original_matcher(self) -> None:
        candidate = {"status_id": None, "author_key": "fixture",
                     "timestamp_date": "2024-03-02", "timestamp_minute": "2024-03-02T12:30",
                     "text": "A sufficiently substantial identical tweet text for comparison"}
        known = dict(candidate, status_id="42")
        other = dict(candidate, status_id="43")
        self.assertEqual(tweet_identity.unique_tweet_match(candidate, [known]), (known, 1.0))
        self.assertEqual(tweet_identity.unique_tweet_match(candidate, [known, other]), (None, 0.0))
        self.assertEqual(tweet_identity.tweet_match_score(known, other), 0.0)
        self.assertIsNone(tweet_identity.validated_screenshot_timestamp("2024-03-02", "Mar 2"))
        self.assertEqual(tweet_identity.live_status_id("https://twitter.com/fixture/status/42"), "42")

    def test_redirect_and_rate_limit_transport(self) -> None:
        endpoint = "https://api.fxtwitter.com/2/thread/42"
        with patch("docsrc.acquisition.tweet_fetch.fetch", side_effect=Redirect("https://127.0.0.1/private")) as get:
            with self.assertRaises(ValueError):
                live_http(endpoint)
            get.assert_called_once()
        failure = HTTPError(endpoint, 429, "rate limited", None, None)
        with patch("docsrc.acquisition.tweet_fetch.fetch", side_effect=failure) as get:
            with self.assertRaises(HTTPError):
                live_http(endpoint)
            get.assert_called_once()

    def test_partial_fallback_and_no_rate_limit_fallback(self) -> None:
        url = "https://x.com/fixture/status/42"
        def command(id):
            return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE, AcquisitionRequest(url))
        fallback = json.dumps({"url": url, "author_name": "Fixture",
                               "author_url": "https://x.com/fixture",
                               "html": '<blockquote class="twitter-tweet"><p>Fallback content</p></blockquote>'}).encode()
        def transport(endpoint, **kwargs):
            if endpoint.startswith("https://publish.twitter.com/"):
                return fallback
            return b'{"code":404}'
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=HTTPError(url, 429, "limit", None, None)) as get:
                with self.assertRaises(ValueError):
                    acquire(lib, LOCAL_OWNER, command("limited"))
                get.assert_called_once()
                self.assertEqual(lib.list(LOCAL_OWNER), [])
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                receipt = acquire(lib, LOCAL_OWNER, command("fallback"))
            note = lib.read_markdown(LOCAL_OWNER, receipt.source_id).decode()
            self.assertIn("Fallback content", note)
            self.assertIn("Partial capture", note)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "partial")


if __name__ == "__main__":
    unittest.main()

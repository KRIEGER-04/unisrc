import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import _source_web as web


class NativeProviderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("standalone_src", str(TOOLS / "src"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cls.core = importlib.util.module_from_spec(spec)
        sys.modules[loader.name] = cls.core
        loader.exec_module(cls.core)

    def test_focal_post_uses_live_thread_fetcher(self):
        url = "https://x.com/fixture/status/42"
        node = {"id": "42", "url": url, "text": "The post.", "author": {"screen_name": "fixture"}}
        def provider(endpoint, **kwargs):
            if endpoint.endswith("/2/thread/42"):
                return json.dumps({"code": 200, "status": node, "thread": [node]}).encode()
            raise AssertionError(endpoint)
        with tempfile.TemporaryDirectory() as temp, patch.object(self.core, "live_http", provider):
            directory = Path(temp)
            result = web.acquire(self.core, "public_focal_post", url, "en", directory)
            self.assertEqual(result["origin"], "https://api.fxtwitter.com/2/thread/42")
            raw = (directory / result["name"]).read_bytes()
            self.assertEqual(web.provider_text(self.core, result["name"], raw, url), ("The post.", "focal_post"))

    def test_downloads_only_creator_or_automatic_subtitles(self):
        video = "abcdefghijk"
        url = f"https://youtu.be/{video}"
        for key, filename, flag in (("subtitles", "creator.vtt", "--write-subs"),
                                    ("automatic_captions", "automatic.vtt", "--write-auto-subs")):
            calls = []
            def command(args, capture=False):
                calls.append(args)
                if "--dump-single-json" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"id": video, key: {"en-US": []}}))
                self.assertIn(flag, args)
                path = Path(args[args.index("--output") + 1]).parent / (video + ".en-US.vtt")
                path.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSubtitle words.\n")
                return subprocess.CompletedProcess(args, 0, "")
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temp, patch.object(self.core, "run", command):
                directory = Path(temp)
                result = web.acquire(self.core, "public_caption_track", url, "en", directory)
                self.assertEqual(result["name"], filename)
                self.assertEqual(result["language"], "en-US")
                self.assertEqual(web.provider_text(self.core, filename, (directory / filename).read_bytes(), url),
                                 ("Subtitle words.", "caption_track"))
                self.assertEqual(len(calls), 2)
                for call in calls:
                    self.assertEqual(call[0], "yt-dlp")
                    self.assertIn("--skip-download", call)
                    self.assertEqual(call[-1], "https://www.youtube.com/watch?v=" + video)

"""Normalize bounded, offline observations. The caller owns network authorization."""

import json
import re
import shutil
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit


class PageText(HTMLParser):
    """Extract inert visible text. Never load links, scripts, frames or images."""

    ignored = frozenset(
        {
            "head",
            "script",
            "style",
            "template",
            "noscript",
            "svg",
            "form",
            "iframe",
            "canvas",
        }
    )
    void = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )
    blocks = frozenset(
        {
            "p",
            "div",
            "main",
            "article",
            "section",
            "li",
            "br",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
        }
    )

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        hide = (
            tag in self.ignored
            or "hidden" in attributes
            or attributes.get("aria-hidden") == "true"
        )
        if tag not in self.void and (hide or self.hidden):
            if len(self.hidden) >= 256:
                raise ValueError("page nesting exceeds budget")
            self.hidden.append(tag)
        if not self.hidden and tag in self.blocks:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            while self.hidden.pop() != tag:
                pass
        if not self.hidden and tag in self.blocks:
            self.text.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def extract(data):
    page = PageText()
    page.feed(data.decode("utf-8-sig"))
    page.close()
    return "\n".join(
        line
        for raw in "".join(page.text).splitlines()
        if (line := " ".join(raw.split()))
    )


def video_id(locator):
    url = urlsplit(locator)
    if url.hostname not in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "music.youtube.com",
        "www.youtube-nocookie.com",
    }:
        raise ValueError("invalid video locator")
    if url.hostname == "youtu.be":
        video = url.path.removeprefix("/")
    elif url.path == "/watch":
        video = parse_qs(url.query).get("v", [""])[0]
    elif url.path.startswith(("/embed/", "/shorts/", "/live/")):
        video = url.path.split("/")[-1]
    else:
        raise ValueError("invalid video locator")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise ValueError("invalid video locator")
    return video


def library_kind(core, desc, names, body_source):
    locator = desc.get("source_url")
    if not locator or "server.pdf" in names:
        return "document"
    try:
        core.live_status_id(locator)
        return "tweet"
    except ValueError:
        pass
    try:
        video_id(locator)
    except ValueError:
        return "website"
    tracks = {"creator.vtt", "automatic.vtt"}
    if desc["retrieval"] == "not_requested" and not tracks.intersection(names):
        return "website"
    if desc["retrieval"] != "complete" or not tracks.intersection(names):
        raise ValueError("requested YouTube captions have not been retrieved")
    return "youtube" if body_source in tracks else "website"


def provider_plan(core, profile, locator, language):
    """Anonymous read-only requests. No fallback to a media download or transcription."""
    url = urlsplit(locator)
    if url.scheme not in {"https", "http"} or url.username is not None or url.port not in (None, 443 if url.scheme == "https" else 80):
        raise ValueError("invalid provider locator")
    if profile == "public_focal_post":
        status = core.live_status_id(locator)
        return [
            {
                "name": "post.json",
                "url": "https://api.fxtwitter.com/i/status/" + status,
                "media": "application/json",
            }
        ]
    video = video_id(locator)
    if not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", language):
        raise ValueError("invalid caption language")
    params = {"v": video, "lang": language, "fmt": "vtt"}
    return [
        {
            "name": name + ".vtt",
            "url": "https://www.youtube.com/api/timedtext?" + urlencode(params | extra),
            "media": "text/vtt",
        }
        for name, extra in (("creator", {}), ("automatic", {"kind": "asr"}))
    ]


class NoCaptionTrack(ValueError):
    pass


def acquire(core, profile, locator, language, directory):
    """Use the standalone CLI's provider implementations without opening a second vault writer."""
    from _source_machine import read_file, write_file

    if profile == "public_focal_post":
        expected = core.live_status_id(locator)
        root = Path.cwd()
        if (root / ".obsidian").is_symlink() or not (root / ".obsidian").is_dir():
            raise ValueError("tweet acquisition requires an existing vault")
        settings = core.live_tweet_settings(root)
        fetched = core.LiveTweetFetcher(root, settings).fetch(locator)
        if core.live_status_id(fetched["url"]) != expected:
            raise ValueError("unexpected tweet")
        _, raw = core.live_capture_bytes(fetched)
        capture = fetched["capture"]
        records = capture["responses"]
        name = "post.json"
        origin = next(record["url"] for record in records if
                      ("publish.twitter.com" if capture["provider"] == "oembed" else "api.fxtwitter.com")
                      == urlsplit(record["url"]).hostname)
    else:
        # Resolve a canonical video URL before giving a locator to an external downloader.
        video = video_id(locator)
        if not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", language):
            raise ValueError("invalid caption language")
        origin = "https://www.youtube.com/watch?v=" + video
        metadata = core.youtube_metadata(origin)
        if metadata.get("id") != video:
            raise ValueError("unexpected video")
        track = core.choose_caption(metadata, language)
        if not track:
            raise NoCaptionTrack("no matching subtitles")
        name = "creator.vtt" if track[0] == "manual" else "automatic.vtt"
        language = track[1]
        with tempfile.TemporaryDirectory() as scratch:
            raw = read_file(core.download_caption(origin, track, Path(scratch)), 1048576)
    if len(raw) > 1048576:
        raise ValueError("provider observation exceeds budget")
    provider_text(core, name, raw, locator)
    write_file(directory / name, raw)
    return {"name": name, "origin": origin, "language": language}


def provider_text(core, name, data, locator):
    if name == "post.json":
        reply = json.loads(data)
        if isinstance(reply, dict) and "normalized" in reply:
            expected = core.live_status_id(locator)
            normalized = reply["normalized"]
            if reply["status_id"] != expected or core.live_status_id(normalized["url"]) != expected:
                raise ValueError("wrong focal post")
            text = normalized.get("tweet_text") or "\n\n".join(normalized["thread_texts"])
            if not text.strip():
                raise ValueError("empty focal post")
            return text, "focal_post"
        node = reply.get("tweet") if isinstance(reply, dict) else None
        if not isinstance(node, dict) or core.live_node_id(node) != core.live_status_id(
            locator
        ):
            raise ValueError("wrong focal post")
        text = node.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("no focal text")
        return text, "focal_post"
    if name.endswith(".vtt"):
        text = data.decode("utf-8-sig")
        if not text.startswith("WEBVTT"):
            raise ValueError("invalid caption track")
        body = core.webvtt_to_prose(text)
        if not body.strip():
            raise ValueError("no timed captions")
        return body, "caption_track"
    raise ValueError("unsupported provider")


def pdf_text(core, data):
    # Limit the untrusted PDF child independently of the native worker deadline.
    import resource

    def limits():
        resource.setrlimit(resource.RLIMIT_FSIZE, (2**20, 2**20))
        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))

    if not shutil.which("pdftotext"):
        return "", "response_only"
    with tempfile.TemporaryDirectory() as folder:
        source, output = Path(folder) / "original.pdf", Path(folder) / "pages.txt"
        source.write_bytes(data)
        try:
            result = subprocess.run(
                ["pdftotext", "-f", "1", "-l", "40", "-enc", "UTF-8", source, output],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=12,
                preexec_fn=limits,
                check=False,
            )
            if (
                result.returncode
                or not output.exists()
                or output.stat().st_size >= 2**20
            ):
                return "", "response_only"
            pages = output.read_text().split("\f")
            text = (
                core.render_pdf_pages(pages, page_markers=True)
                if any(p.strip() for p in pages)
                else ""
            )
            return text, "pdf_text_excerpt" if text else "response_only"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return "", "response_only"


def render(core, desc, inputs):
    browser = None
    server = ""
    coverage = "browser_snapshot"
    for name, data in inputs:
        if len(data) > 1048576:
            raise ValueError("web observation exceeds byte limit")
        if name in {"browser.txt", "browser.md"}:
            browser = data.decode()
        elif name == "bookmark.txt":
            coverage = "link_only"
        elif name == "metadata.txt":
            coverage = "metadata_only"
        elif name in {"post.json", "creator.vtt", "automatic.vtt"}:
            server, coverage = provider_text(core, name, data, desc["source_url"])
        elif name == "server.pdf":
            server, coverage = pdf_text(core, data)
        elif name in {"server.html", "server.txt"}:
            if name.endswith(".html"):
                try:
                    server = extract(data)
                except ValueError:
                    server = ""
            else:
                server = data.decode("utf-8-sig")
            if name.endswith(".txt") and server.lstrip().lower().startswith(
                ("<html", "<!doctype", "<?xml", "<rss", "<feed")
            ):
                raise ValueError("server text media mismatch")
            if "\x00" in server:
                raise ValueError("invalid server text")
            coverage = ("server_page_text" if name.endswith(".html") else "retrieved_text") if server.strip() else "response_only"
        else:
            raise ValueError("invalid web observation name")
    prefer_provider = (coverage in {"focal_post", "caption_track"}
                       and desc.get("snapshot_scope") not in {"selection", "content_only", "supplied_text"})
    if browser is not None and not prefer_provider:
        return browser, coverage, inputs[0][0]
    return server, coverage, inputs[-1][0]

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


def inert(text):
    # Preserve the exact original separately. Indent every line of the Markdown
    # preview so embeds, raw HTML and vault plugin directives remain literal.
    return "\n".join("    " + line for line in text.splitlines())


def provider_plan(core, profile, locator, language):
    """Anonymous read-only requests. No fallback to a media download or transcription."""
    url = urlsplit(locator)
    if url.scheme != "https" or url.username is not None or url.port not in (None, 443):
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
    if url.hostname not in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
    }:
        raise ValueError("invalid video locator")
    if url.hostname == "youtu.be":
        video = url.path.removeprefix("/")
    elif url.path == "/watch":
        video = parse_qs(url.query).get("v", [""])[0]
    elif url.path.startswith(("/embed/", "/shorts/")):
        video = url.path.split("/")[-1]
    else:
        raise ValueError("invalid video locator")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video) or not re.fullmatch(
        r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", language
    ):
        raise ValueError("invalid caption request")
    params = {"v": video, "lang": language, "fmt": "vtt"}
    return [
        {
            "name": name + ".vtt",
            "url": "https://www.youtube.com/api/timedtext?" + urlencode(params | extra),
            "media": "text/vtt",
        }
        for name, extra in (("creator", {}), ("automatic", {"kind": "asr"}))
    ]


def provider_text(core, name, data, locator):
    if name == "post.json":
        reply = json.loads(data)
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
        cues = core.parse_webvtt(text)
        if not cues:
            raise ValueError("no timed captions")
        return "\n".join(
            f"{c['start']:.3f}–{c['end']:.3f} {c['text']}" for c in cues
        ), "caption_track"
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
    sections = []
    if desc.get("source_url"):
        sections.append("Source URL: " + desc["source_url"])
    coverage = "browser_snapshot"
    for name, data in inputs:
        if len(data) > 1048576:
            raise ValueError("web observation exceeds byte limit")
        if name in {"browser.txt", "browser.md"}:
            sections.append(
                "Browser observation ("
                + desc.get("snapshot_scope", "supplied_text")
                + ")\n\n"
                + inert(data.decode())
            )
        elif name == "metadata.txt":
            coverage = "metadata_only"
            sections.append("Supplied page metadata\n\n" + inert(data.decode()))
        elif name in {"post.json", "creator.vtt", "automatic.vtt"}:
            text, coverage = provider_text(core, name, data, desc["source_url"])
            sections.append("Server observation (" + coverage + ")\n\n" + inert(text))
        elif name == "server.pdf":
            text, coverage = pdf_text(core, data)
            sections.append(
                "Server PDF (up to 40 pages of available text)\n\n" + inert(text)
            )
        elif name in {"server.html", "server.txt"}:
            try:
                text = (
                    extract(data)
                    if name.endswith(".html")
                    else data.decode("utf-8-sig")
                )
            except ValueError:
                text = ""
            if name.endswith(".txt") and text.lstrip().lower().startswith(
                ("<html", "<!doctype", "<?xml", "<rss", "<feed")
            ):
                raise ValueError("server text media mismatch")
            if "\x00" in text:
                raise ValueError("invalid server text")
            coverage = (
                ("server_page_text" if name.endswith(".html") else "retrieved_text")
                if text.strip()
                else "response_only"
            )
            sections.append("Server observation (" + coverage + ")\n\n" + inert(text))
        else:
            raise ValueError("invalid web observation name")
    if desc.get("reason"):
        sections.append("Additional retrieval: " + desc["reason"])
    return "\n\n".join(sections), coverage

"""Bounded public web retrieval and inert HTML normalization."""
from __future__ import annotations

from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from docsrc.core.commands import CoreError
from docsrc.core.models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity
from .network import Redirect, clean_url, fetch
from .render import markdown_text
from .documents import document, readable_text

MAX_WEB_BYTES = 8 * 1024 * 1024
MEDIA = ("text/html", "application/xhtml+xml", "text/plain", "application/pdf")


class PageText(HTMLParser):
    """Adapted from the native visible-text parser; prefer article/main content."""
    ignored = frozenset({"head", "script", "style", "template", "noscript", "svg",
                         "form", "iframe", "canvas", "nav", "footer", "aside"})
    void = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input",
                      "link", "meta", "param", "source", "track", "wbr"})
    blocks = frozenset({"p", "div", "main", "article", "section", "li", "br", "tr",
                        "h1", "h2", "h3", "h4", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool, bool]] = []
        self.text: list[str] = []
        self.main: list[str] = []
        self.title: list[str] = []
        self.metadata: dict[str, str] = {}
        self.has_markup = False

    def _append(self, value: str) -> None:
        if not any(item[1] for item in self.stack):
            self.text.append(value)
            if any(item[2] for item in self.stack):
                self.main.append(value)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in self.blocks or tag in {"html", "body", "head", "title", "span", "a"}:
            self.has_markup = True
        if tag == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").lower()
            content = attributes.get("content") or ""
            if key in {"og:title", "author", "article:author", "article:published_time", "date"} and content:
                self.metadata.setdefault(key, content[:512])
        if tag in self.blocks:
            self._append("\n")
        if tag not in self.void:
            if len(self.stack) >= 256:
                raise ValueError("HTML nesting exceeds limit")
            hide = (tag in self.ignored or "hidden" in attributes
                    or attributes.get("aria-hidden") == "true")
            self.stack.append((tag, hide, tag in {"main", "article"}))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in self.void:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break
        if tag in self.blocks:
            self._append("\n")

    def handle_data(self, data: str) -> None:
        if self.stack and self.stack[-1][0] == "title":
            self.title.append(data)
        self._append(data)


def _visible(parts: list[str]) -> str:
    return "\n\n".join(line for raw in "".join(parts).splitlines() if (line := " ".join(raw.split())))


def _without_fragment(url: str) -> str:
    parsed = urlsplit(clean_url(url))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def retrieve(locator: str) -> tuple[str, str, bytes]:
    """Revalidate every redirect; never send credentials or downgrade HTTPS."""
    from .dispatch import url_profile, UnsupportedProfile
    url = _without_fragment(locator)
    seen = set()
    for _ in range(4):
        if url in seen:
            raise CoreError("web redirect loop")
        seen.add(url)
        if url_profile(url) != "website":
            raise UnsupportedProfile("redirect requires a specialized provider profile")
        try:
            media, data = fetch(url, MAX_WEB_BYTES, urlsplit(url).hostname or "", content_type=MEDIA)
            return url, media, data
        except Redirect as redirect:
            next_url = _without_fragment(urljoin(url, redirect.location))
            if urlsplit(url).scheme == "https" and urlsplit(next_url).scheme != "https":
                raise CoreError("HTTPS downgrade redirect denied")
            url = next_url
    raise CoreError("web redirect limit exceeded")


def website(request: AcquisitionRequest) -> DocumentPacket:
    if request.locator is None:
        assert request.file is not None
        asset = request.file
        url = None
        media, data = "text/html", asset.data
    else:
        url, media, data = retrieve(request.locator)
        name = {"text/html": "response.html", "application/xhtml+xml": "response.xhtml",
                "text/plain": "response.txt", "application/pdf": "response.pdf"}[media]
        asset = Artifact("original", name, media, data)
    authors: tuple[str, ...] = ()
    published = None
    title = urlsplit(url).hostname if url else asset.name
    if media == "application/pdf":
        from dataclasses import replace
        packet = document(asset)
        return replace(packet, identity=SourceIdentity("web", url),
                       metadata=replace(packet.metadata, source_url=url),
                       provenance=Provenance("web-pdf-text-layer", datetime.now(timezone.utc)))
    if media == "text/plain":
        body = readable_text(data).strip()
    else:
        decoded = readable_text(data)
        parser = PageText()
        parser.feed(decoded)
        parser.close()
        if not parser.has_markup:
            raise ValueError("response is not recognizable HTML")
        body = _visible(parser.main) or _visible(parser.text)
        title = (parser.metadata.get("og:title") or " ".join("".join(parser.title).split())
                 or title)
        author = parser.metadata.get("author") or parser.metadata.get("article:author")
        authors = (author,) if author and len(author.encode()) <= 512 else ()
        published = parser.metadata.get("article:published_time") or parser.metadata.get("date")
    if not body or "\x00" in body:
        raise CoreError("no readable web content; nothing saved")
    identity = SourceIdentity("web", url) if url else SourceIdentity("file", asset.digest)
    title = (title or asset.name).encode()[:4096].decode("utf-8", errors="ignore")
    return DocumentPacket(
        identity, DocumentMetadata(title, source_url=url, authors=authors, published_at=published),
        (markdown_text(body) + "\n").encode(), (asset,), "partial",
        Provenance("visible-web-text", datetime.now(timezone.utc)),
    )

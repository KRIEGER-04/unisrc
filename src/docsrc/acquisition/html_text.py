"""Shared native inert HTML text extraction; never load subresources."""
from __future__ import annotations

from html.parser import HTMLParser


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

    def __init__(self, *, prefer_article: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.text: list[str] = []
        self.main: list[str] = []
        self.title: list[str] = []
        self.metadata: dict[str, str] = {}
        self.has_markup = False
        self.prefer_article = prefer_article
        self.main_depth = 0

    def _append(self, value: str) -> None:
        if not self.hidden:
            self.text.append(value)
            if self.main_depth:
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
        hide = (
            tag in self.ignored
            or (self.prefer_article and tag in {"nav", "footer", "aside"})
            or "hidden" in attributes
            or attributes.get("aria-hidden") == "true"
        )
        if tag not in self.void and (hide or self.hidden):
            if len(self.hidden) >= 256:
                raise ValueError("page nesting exceeds budget")
            self.hidden.append(tag)
        if not self.hidden and tag in {"main", "article"}:
            self.main_depth += 1
        if not self.hidden and tag in self.blocks:
            self._append("\n")

    def handle_endtag(self, tag: str) -> None:
        was_hidden = bool(self.hidden)
        if tag in self.hidden:
            while self.hidden.pop() != tag:
                pass
        if not self.hidden and tag in self.blocks:
            self._append("\n")
        if not was_hidden and tag in {"main", "article"} and self.main_depth:
            self.main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.hidden and self.hidden[-1] == "title":
            self.title.append(data)
        self._append(data)


def extract(data: bytes) -> str:
    page = PageText()
    page.feed(data.decode("utf-8-sig"))
    page.close()
    return "\n".join(
        line
        for raw in "".join(page.text).splitlines()
        if (line := " ".join(raw.split()))
    )

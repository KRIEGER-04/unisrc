"""Bounded Markdown-to-DOM data for read-only source previews.

Parse CommonMark locally. Send text and a narrow allowlist of element nodes,
not HTML to inject into the dashboard. No external image fetches, arbitrary
attributes, executable HTML, or local-file navigation.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
                   "ul", "ol", "li", "em", "strong", "s", "a", "table",
                   "thead", "tbody", "tr", "th", "td"})
_MAX_NODES = 16000


def _web_link(value: str | None) -> str | None:
    if not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme.lower() in {"http", "https"} and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return None


class _TooComplex(ValueError):
    pass


def markdown_nodes(text: str) -> list:
    """Return compact nodes [tag, children, optional attributes] and text.

    The caller bounds source bytes before parsing. Large token trees fall back
    to inert, wrapped text. Raw HTML is not a parser extension.
    """
    parser = MarkdownIt("commonmark", {"html": False, "maxNesting": 20}).enable(["table", "strikethrough"])
    root: list = []
    stack: list[list] = [root]
    count = 0

    def add(value) -> None:
        nonlocal count
        count += 1
        if count > _MAX_NODES:
            raise _TooComplex("preview exceeds node budget")
        stack[-1].append(value)

    def visit(tokens: list[Token]) -> None:
        for token in tokens:
            if token.hidden:
                continue
            kind = token.type
            if kind == "inline":
                visit(token.children or [])
            elif kind in {"text", "html_inline", "html_block"}:
                if token.content:
                    add(token.content)
            elif kind in {"hardbreak", "softbreak"}:
                add(["br", []])
            elif kind == "hr":
                add(["hr", []])
            elif kind == "code_inline":
                add(["code", [token.content]])
            elif kind in {"fence", "code_block"}:
                add(["pre", [["code", [token.content]]]])
            elif kind == "image":
                # Alt text is retained; the URL is intentionally not used.
                add(["span", ["[Image" + (": " + token.content if token.content else "") + "]"],
                     {"class": "markdown-media"}])
            elif token.nesting == 1:
                tag = token.tag if token.tag in _TAGS else "span"
                attrs: dict = {}
                if tag == "a":
                    href = _web_link(token.attrGet("href"))
                    if href is None:
                        tag = "span"
                    else:
                        attrs["href"] = href
                elif tag == "ol":
                    start = token.attrGet("start")
                    if type(start) is int and 0 <= start <= 999999999:
                        attrs["start"] = start
                children: list = []
                add([tag, children, attrs] if attrs else [tag, children])
                stack.append(children)
            elif token.nesting == -1:
                if len(stack) <= 1:
                    raise _TooComplex("unbalanced preview")
                stack.pop()
            elif token.content:
                add(token.content)

    try:
        visit(parser.parse(text))
        if len(stack) != 1:
            raise _TooComplex("unbalanced preview")
        return root
    except _TooComplex:
        return [["pre", [text]]]

"""Small safe Markdown helpers for document producers."""
import re

from .html_text import extract


def plain_html(value: str) -> str:
    return extract(value.encode("utf-8"))


def markdown_text(value: str) -> str:
    """Escape literal text from untrusted provider fields."""
    return re.sub(r"([\\\x60*_{}\[\]()<>#+\-.!|])", r"\\\1", value)

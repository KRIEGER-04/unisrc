"""PDF text reflow and page rendering extracted from the original ingestor."""
from __future__ import annotations

import re
from typing import Callable


PDF_LIST_RE = re.compile(
    r"""^\s*(?:
        [-*•‣◦▪▫]
        |
        \d{1,4}[.)]
        |
        [A-Za-z][.)]
        |
        [ivxlcdmIVXLCDM]+[.)]
    )\s+""",
    re.X,
)

PDF_COMMON_HYPHEN_PREFIXES = {
    "well", "self", "cross", "half", "full", "long", "short",
    "high", "low", "state", "world", "twenty", "thirty", "forty",
    "fifty", "sixty", "seventy", "eighty", "ninety",
}


def pdf_is_table_like(lines: list[str]) -> bool:
    """
    Detect blocks where physical spacing probably carries semantic structure.

    This intentionally errs on the side of preserving layout.
    """
    content = [line.rstrip() for line in lines if line.strip()]
    if len(content) < 2:
        return False

    columnish = sum(
        1
        for line in content
        if "\t" in line or re.search(r"\S\s{3,}\S", line)
    )
    return columnish >= max(2, (len(content) + 1) // 2)


def pdf_dehyphenate_pair(left: str, right: str) -> str | None:
    """
    Join an obvious line-break hyphenation, otherwise return None.

    The heuristic is deliberately conservative because PDFs do not encode
    whether a visible hyphen is lexical or merely caused by line wrapping.
    """
    left_s = left.rstrip()
    right_s = right.lstrip()

    m = re.search(r"([A-Za-zÀ-ÖØ-öø-ÿ]{5,})-$", left_s)
    n = re.match(r"([a-zà-öø-ÿ]{2,})", right_s)
    if not m or not n:
        return None

    fragment = m.group(1).lower()
    if fragment in PDF_COMMON_HYPHEN_PREFIXES:
        return None

    return left_s[:-1] + right_s


PDF_TERMINAL_LINE_RE = re.compile(
    r"""[.!?](?:["'”’)\]]+)?\s*$"""
)


def pdf_line_ends_sentence(line: str) -> bool:
    """
    Treat terminal sentence punctuation at a physical PDF line ending as a
    strong paragraph-boundary signal.

    Deliberately excludes commas, semicolons and colons because those commonly
    occur at ordinary visual wraps inside one paragraph.
    """
    return bool(PDF_TERMINAL_LINE_RE.search(line.rstrip()))


def pdf_join_prose_lines(lines: list[str]) -> str:
    """
    Reflow physical PDF lines into one Markdown paragraph.

    Residual first-line indentation is treated as a paragraph boundary. Common
    page-margin indentation is removed before this test.
    """
    if not lines:
        return ""

    raw = [line.rstrip() for line in lines if line.strip()]
    if not raw:
        return ""

    indents = [
        len(line) - len(line.lstrip(" "))
        for line in raw
    ]
    common_indent = min(indents) if indents else 0

    normalized = []
    residual_indents = []
    for line in raw:
        if common_indent:
            line = line[common_indent:]
        residual = len(line) - len(line.lstrip(" "))
        normalized.append(line.strip())
        residual_indents.append(residual)

    paragraphs = []
    current = []

    for i, line in enumerate(normalized):
        # A visibly indented line after prose is usually a new paragraph in
        # books/papers that do not insert blank lines between paragraphs.
        starts_indented_paragraph = (
            i > 0
            and residual_indents[i] >= 2
            and current
        )

        # pdftotext often removes paragraph blank lines entirely. A terminal
        # sentence at the end of a physical PDF line is therefore treated as a
        # strong boundary before the next line. This intentionally favors
        # readable Markdown over preserving a possible same-paragraph sentence
        # continuation when the PDF gives us no stronger structural signal.
        follows_terminal_line = (
            i > 0
            and current
            and pdf_line_ends_sentence(current[-1])
        )

        if starts_indented_paragraph or follows_terminal_line:
            paragraphs.append(current)
            current = []

        current.append(line)

    if current:
        paragraphs.append(current)

    rendered = []
    for paragraph in paragraphs:
        if not paragraph:
            continue

        joined = paragraph[0]
        for nxt in paragraph[1:]:
            dehyphenated = pdf_dehyphenate_pair(joined, nxt)
            if dehyphenated is not None:
                joined = dehyphenated
            elif (
                joined.rstrip().endswith("-")
                and re.match(r"^[a-zà-öø-ÿ]", nxt.lstrip())
            ):
                # Preserve a likely lexical hyphen across a physical line
                # boundary, but remove the artificial whitespace after it.
                joined = joined.rstrip() + nxt.lstrip()
            else:
                joined = joined.rstrip() + " " + nxt.lstrip()

        rendered.append(re.sub(r"[ \t]+", " ", joined).strip())

    return "\n\n".join(x for x in rendered if x)


def pdf_reflow_block(lines: list[str]) -> str:
    """
    Reflow one blank-line-delimited PDF text block.

    Tables remain physical-layout text. Lists keep one Markdown line per item
    while wrapped continuation lines are joined into that item.
    """
    lines = [line.rstrip() for line in lines if line.strip()]
    if not lines:
        return ""

    if len(lines) == 1:
        return lines[0].strip()

    if pdf_is_table_like(lines):
        return "\n".join(lines).strip()

    if any(PDF_LIST_RE.match(line) for line in lines):
        output = []
        current = []

        for line in lines:
            if PDF_LIST_RE.match(line):
                if current:
                    output.append(pdf_join_prose_lines(current))
                current = [line]
            else:
                current.append(line)

        if current:
            output.append(pdf_join_prose_lines(current))

        return "\n".join(x for x in output if x)

    return pdf_join_prose_lines(lines)


def reflow_pdf_page(page: str) -> str:
    """
    Convert visual PDF line wrapping into Markdown-friendly paragraphs.

    Blank lines remain strong structural boundaries.
    """
    page = page.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n[ \t]*\n+", page)
    rendered = []

    for block in blocks:
        lines = block.splitlines()
        out = pdf_reflow_block(lines)
        if out:
            rendered.append(out)

    return "\n\n".join(rendered).strip()


def split_pdf_pages(text: str) -> list[str]:
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


def pdf_asset_embed(vault_path: str) -> str:
    return f"![[{vault_path}]]"


def render_pdf_pages(
    pages: list[str],
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
    first_page_number: int = 1,
    assets_by_page: dict[int, list[str]] | None = None,
    text_transform: Callable[[str], str] = lambda text: text,
) -> str:
    assets_by_page = assets_by_page or {}

    if page_markers:
        rendered = []
        for offset, page in enumerate(pages):
            absolute_page = first_page_number + offset
            page = page.strip("\n \t")

            if page:
                if not preserve_layout:
                    page = reflow_pdf_page(page)
                rendered += [f"## Page {absolute_page}", "", text_transform(page)]
            elif assets_by_page.get(absolute_page):
                rendered += [f"## Page {absolute_page}"]

            page_assets = assets_by_page.get(absolute_page) or []
            if page_assets:
                rendered += [""]
                rendered += [pdf_asset_embed(p) for p in page_assets]

            if page or page_assets:
                rendered += [""]

        return "\n".join(rendered).rstrip()

    if not assets_by_page:
        continuous = "\n".join(
            page.strip("\n \t")
            for page in pages
            if page.strip("\n \t")
        )
        if preserve_layout:
            return text_transform(continuous.rstrip())
        return text_transform(reflow_pdf_page(continuous).rstrip())

    # We only know an embedded raster image's PDF page, not its exact text-flow
    # position. Preserve normal cross-page prose reflow until an image-bearing
    # page, then place that page's image(s) after its text and start a new prose
    # segment. This keeps images near their source page without forcing every
    # PDF page to become a Markdown boundary.
    rendered = []
    group = []
    group_start = first_page_number

    for offset, page in enumerate(pages):
        absolute_page = first_page_number + offset
        if not group:
            group_start = absolute_page
        group.append(page)

        page_assets = assets_by_page.get(absolute_page) or []
        if page_assets:
            text = render_pdf_pages(
                group,
                preserve_layout=preserve_layout,
                page_markers=False,
                first_page_number=group_start,
                assets_by_page=None,
                text_transform=text_transform,
            ).strip()
            if text:
                rendered.append(text)
            rendered.append("\n\n".join(
                pdf_asset_embed(p) for p in page_assets
            ))
            group = []

    if group:
        text = render_pdf_pages(
            group,
            preserve_layout=preserve_layout,
            page_markers=False,
            first_page_number=group_start,
            assets_by_page=None,
                text_transform=text_transform,
        ).strip()
        if text:
            rendered.append(text)

    return "\n\n".join(x for x in rendered if x).rstrip()

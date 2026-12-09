"""Original ebook/PDF source-structure algorithms extracted from the ingestor."""
from __future__ import annotations

import difflib
import html
import posixpath
import re
import shutil
import tempfile
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import unquote

from .native_io import log, require, run
from .pdf_text import pdf_asset_embed, reflow_pdf_page, render_pdf_pages


PDF_STRUCTURE_MIN_PAGES = 30
PDF_STRUCTURE_MIN_SECTIONS = 3


def decode_mutool_outline_title(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1]
        value = (
            value.replace(r"\\", "\\")
            .replace(r'\\"', '"')
            .replace(r"\\n", " ")
            .replace(r"\\t", " ")
        )
    return re.sub(r"\s+", " ", value).strip()


def mutool_outline_page(uri: str) -> int | None:
    uri = (uri or "").strip()
    m = re.search(r"(?:^|[#?&])page=(\d+)(?:\D|$)", uri, flags=re.I)
    if m:
        page = int(m.group(1))
        return page if page >= 1 else None
    if re.fullmatch(r"\d+", uri):
        page = int(uri)
        return page if page >= 1 else None
    return None


def parse_mutool_outline_output(text: str) -> list[dict]:
    entries = []
    for order, raw_line in enumerate(text.splitlines()):
        if not raw_line.strip():
            continue
        line = raw_line.rstrip("\r\n")
        marker = ""
        if line[:1] in {"+", "-", "|"}:
            marker = line[0]
            line = line[1:]
        leading_tabs = len(line) - len(line.lstrip("\t"))
        payload = line.lstrip("\t")
        if "\t" in payload:
            title_raw, uri = payload.rsplit("\t", 1)
        else:
            m = re.match(r"^(.*?\S)\s{2,}(\d+)\s*$", payload)
            if not m:
                continue
            title_raw, uri = m.group(1), m.group(2)
        title = decode_mutool_outline_title(title_raw)
        page = mutool_outline_page(uri)
        if not title or page is None:
            continue
        level = max(0, leading_tabs - 1) if marker else leading_tabs
        entries.append({
            "title": title,
            "page": page,
            "level": level,
            "order": order,
            "uri": uri.strip(),
        })
    return entries


def read_pdf_outline(raw: Path) -> dict:
    if not shutil.which("mutool"):
        return {
            "available": False,
            "entries": [],
            "reason": (
                "MuPDF `mutool` is not installed; install it with "
                "`brew install mupdf` to enable PDF outline detection"
            ),
        }
    try:
        p = run(["mutool", "show", str(raw), "outline"], capture=True)
    except Exception as e:
        return {
            "available": True,
            "entries": [],
            "reason": (
                f"`mutool show ... outline` failed: {type(e).__name__}: {e}"
            ),
        }
    entries = parse_mutool_outline_output(p.stdout or "")
    if not entries:
        return {
            "available": True,
            "entries": [],
            "reason": "the PDF exposes no usable bookmark/outline destinations",
        }
    return {
        "available": True,
        "entries": entries,
        "reason": f"found {len(entries)} PDF bookmark entries",
    }


def choose_pdf_outline_entries(
    entries: list[dict],
    page_count: int,
) -> tuple[list[dict], int | None]:
    valid = [
        e for e in entries
        if 1 <= int(e.get("page", 0)) <= page_count
    ]
    if not valid:
        return [], None
    levels = sorted({int(e.get("level", 0)) for e in valid})
    for max_level in levels:
        candidates = [
            e for e in valid
            if int(e.get("level", 0)) <= max_level
        ]
        by_page = {}
        for e in candidates:
            page = int(e["page"])
            current = by_page.get(page)
            if (
                current is None
                or int(e.get("level", 0)) > int(current.get("level", 0))
                or (
                    int(e.get("level", 0)) == int(current.get("level", 0))
                    and int(e.get("order", 0)) > int(current.get("order", 0))
                )
            ):
                by_page[page] = e
        chosen = [by_page[p] for p in sorted(by_page)]
        if len(chosen) >= PDF_STRUCTURE_MIN_SECTIONS:
            return chosen, max_level
    return [], None


def derive_pdf_structure_plan(
    raw: Path,
    pages: list[str],
    *,
    preserve_layout: bool = False,
    outline_result: dict | None = None,
    assets_by_page: dict[int, list[str]] | None = None,
    text_transform: Callable[[str], str] = lambda text: text,
) -> dict:
    page_count = len(pages)
    if page_count < PDF_STRUCTURE_MIN_PAGES:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": (
                f"PDF is {page_count} pages; structure generation starts at "
                f"{PDF_STRUCTURE_MIN_PAGES} pages"
            ),
            "sections": [],
            "page_count": page_count,
            "outline_entries": 0,
            "outline_level": None,
        }
    outline = outline_result or read_pdf_outline(raw)
    entries = outline.get("entries") or []
    if not entries:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": outline.get("reason") or "no usable PDF outline",
            "sections": [],
            "page_count": page_count,
            "outline_entries": 0,
            "outline_level": None,
        }
    chosen, max_level = choose_pdf_outline_entries(entries, page_count)
    if len(chosen) < PDF_STRUCTURE_MIN_SECTIONS:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": (
                f"PDF outline has {len(entries)} entries but fewer than "
                f"{PDF_STRUCTURE_MIN_SECTIONS} distinct usable section starts"
            ),
            "sections": [],
            "page_count": page_count,
            "outline_entries": len(entries),
            "outline_level": None,
        }
    sections = []
    for i, entry in enumerate(chosen):
        start_page = int(entry["page"])
        end_page = (
            int(chosen[i + 1]["page"]) - 1
            if i + 1 < len(chosen)
            else page_count
        )
        if end_page < start_page:
            continue
        body = render_pdf_pages(
            pages[start_page - 1:end_page],
            preserve_layout=preserve_layout,
            page_markers=False,
            first_page_number=start_page,
            assets_by_page=assets_by_page,
            text_transform=text_transform,
        ).strip()
        if len(re.sub(r"\s+", "", body)) < 40:
            continue
        sections.append({
            "title": entry["title"],
            "display_title": entry["title"],
            "group": None,
            "path": [entry["title"]],
            "level": int(entry.get("level", 0)),
            "body": body,
            "page_start": start_page,
            "page_end": end_page,
        })
    if len(sections) < PDF_STRUCTURE_MIN_SECTIONS:
        return {
            "ok": False,
            "method": "pdf-outline",
            "reason": (
                f"only {len(sections)} substantive sections remained after "
                "slicing the bookmarked page ranges"
            ),
            "sections": [],
            "page_count": page_count,
            "outline_entries": len(entries),
            "outline_level": max_level,
        }
    return {
        "ok": True,
        "method": "pdf-outline",
        "reason": f"used embedded PDF bookmarks at outline depth {max_level}",
        "sections": sections,
        "page_count": page_count,
        "outline_entries": len(entries),
        "outline_level": max_level,
    }


def ebook_cleanup_filter_text() -> str:
    return '\nlocal function has_class(el, wanted)\n  if not el.classes then\n    return false\n  end\n  for _, c in ipairs(el.classes) do\n    if c == wanted then\n      return true\n    end\n  end\n  return false\nend\n\nlocal function is_verse_number(el)\n  return has_class(el, "verse-number")\n      or has_class(el, "versenumber")\n      or has_class(el, "verse_num")\n      or has_class(el, "verse-num")\nend\n\nfunction Span(el)\n  if is_verse_number(el) then\n    -- Keep the visible verse number inline and ensure it is separated from the\n    -- following verse text. Do NOT create a paragraph boundary here.\n    local out = {}\n    for _, x in ipairs(el.content) do\n      table.insert(out, x)\n    end\n    table.insert(out, pandoc.Space())\n    return out\n  end\n\n  -- All other span wrappers are EPUB implementation details (ids/classes/CSS).\n  -- Their visible inline content remains exactly where it appeared in the real\n  -- paragraph/block structure parsed by Pandoc.\n  return el.content\nend\n\nfunction Div(el)\n  -- Div wrappers are commonly layout/navigation containers. Pandoc has already\n  -- parsed child Paragraph/Header/BlockQuote elements, so unwrapping the Div\n  -- preserves those semantic block boundaries.\n  return el.content\nend\n\nfunction Link(el)\n  local target = el.target or ""\n\n  -- Drop only ebook-internal navigation targets while preserving their visible\n  -- reference/citation text.\n  if target:match("^#")\n     or target:match("^[^:]+%.html?#")\n     or target:match("^[^:]+%.xhtml#")\n     or target:match("^[^:]+%.html?$")\n     or target:match("^[^:]+%.xhtml$")\n  then\n    return el.content\n  end\n\n  return nil\nend\n\nfunction RawInline(el)\n  if el.format == "html" or el.format == "html5" then\n    return {}\n  end\nend\n\nfunction RawBlock(el)\n  if el.format == "html" or el.format == "html5" then\n    return {}\n  end\nend\n'



def postprocess_ebook_markdown(text: str) -> str:
    """
    Deterministic cleanup after Pandoc while preserving Pandoc's real block
    structure. Never infer paragraph breaks from verse spans.
    """
    # Normalize whitespace around actual Markdown block boundaries only.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    # Defensive fallback for malformed EPUBs whose wrappers somehow reach the
    # Markdown writer despite the Lua filter/raw_html-disabled target.
    text = re.sub(
        r"</?(?:span|div)(?:\s[^>]*)?>",
        "",
        text,
        flags=re.I,
    )

    return text.strip()



def write_ebook_cleanup_filter(directory: Path) -> Path:
    path = directory / "ebook-cleanup.lua"
    path.write_text(ebook_cleanup_filter_text(), encoding="utf-8")
    return path


def pandoc_to_markdown(
    raw: Path,
    *,
    from_format: str | None = None,
    ebook_cleanup: bool = False,
) -> str:
    require("pandoc", "Install with `brew install pandoc`.")

    with tempfile.TemporaryDirectory() as td:
        cmd = [
            "pandoc",
            str(raw),
            "-t",
            "gfm-raw_html" if ebook_cleanup else "gfm",
            "--wrap=none",
            "--sandbox",
        ]
        if from_format:
            cmd += ["-f", from_format]

        if ebook_cleanup:
            filter_path = write_ebook_cleanup_filter(Path(td))
            cmd += ["--lua-filter", str(filter_path)]

        text = run(cmd, capture=True).stdout
        if ebook_cleanup:
            text = postprocess_ebook_markdown(text)
        return text.strip()



def xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xml_attr_local(el, wanted: str) -> str | None:
    for key, value in el.attrib.items():
        if xml_local_name(key) == wanted:
            return value
    return None


def direct_xml_children(el, local_name: str):
    return [
        child
        for child in list(el)
        if xml_local_name(child.tag) == local_name
    ]



def normalize_epub_internal_path(base_doc: str, href: str) -> tuple[str, str]:
    """
    Resolve an EPUB href relative to the document that contains the href.

    Returns (zip member path, fragment). Query strings are ignored.
    """
    raw = unquote(href or "")
    raw = raw.split("?", 1)[0]
    path_part, sep, fragment = raw.partition("#")

    base_dir = posixpath.dirname(base_doc)
    if path_part:
        resolved = posixpath.normpath(
            posixpath.join(base_dir, path_part)
        )
    else:
        resolved = posixpath.normpath(base_doc)

    return resolved.lstrip("/"), fragment if sep else ""


def epub_package_info(epub: Path) -> dict:
    with zipfile.ZipFile(epub) as zf:
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfile = next(
            (
                el for el in container.iter()
                if xml_local_name(el.tag) == "rootfile"
            ),
            None,
        )
        if rootfile is None:
            raise ValueError("EPUB container has no rootfile")

        opf_path = xml_attr_local(rootfile, "full-path")
        if not opf_path:
            raise ValueError("EPUB rootfile has no full-path")

        opf_path = posixpath.normpath(opf_path).lstrip("/")
        opf = ET.fromstring(zf.read(opf_path))

        manifest = {}
        for el in opf.iter():
            if xml_local_name(el.tag) != "item":
                continue
            item_id = el.attrib.get("id")
            if not item_id:
                continue

            href = el.attrib.get("href", "")
            target, _ = normalize_epub_internal_path(opf_path, href)
            manifest[item_id] = {
                "href": href,
                "target_path": target,
                "media_type": el.attrib.get("media-type", ""),
                "properties": el.attrib.get("properties", ""),
            }

        spine = []
        for el in opf.iter():
            if xml_local_name(el.tag) == "itemref":
                idref = el.attrib.get("idref")
                if idref and idref in manifest:
                    spine.append(manifest[idref]["target_path"])

        metadata = {}
        for key in ("title", "creator", "date"):
            metadata[key] = [
                re.sub(r"\s+", " ", "".join(el.itertext())).strip()
                for parent in opf.iter() if xml_local_name(parent.tag) == "metadata"
                for el in parent if xml_local_name(el.tag) == key
                and "".join(el.itertext()).strip()
            ]
        return {
            "metadata": metadata,
            "opf_path": opf_path,
            "manifest": manifest,
            "spine": spine,
        }


def epub_toc_entries(epub: Path) -> list[dict]:
    """
    Read EPUB3 nav.xhtml, falling back to EPUB2 NCX.

    Each returned entry includes the original href plus its resolved XHTML zip
    member (`target_path`) and fragment. Direct source targets are the primary
    structural signal; title matching is only a fallback.
    """
    entries = []

    with zipfile.ZipFile(epub) as zf:
        package = epub_package_info(epub)
        manifest = package["manifest"]

        nav_item = next(
            (
                item for item in manifest.values()
                if "nav" in item["properties"].split()
            ),
            None,
        )

        if nav_item and nav_item["target_path"]:
            nav_path = nav_item["target_path"]
            nav_root = ET.fromstring(zf.read(nav_path))

            navs = [
                el for el in nav_root.iter()
                if xml_local_name(el.tag) == "nav"
            ]
            toc_nav = None
            for nav in navs:
                nav_type = (
                    xml_attr_local(nav, "type")
                    or nav.attrib.get("type")
                    or ""
                )
                if "toc" in nav_type.split():
                    toc_nav = nav
                    break
            if toc_nav is None and navs:
                toc_nav = navs[0]

            if toc_nav is not None:
                first_ol = next(
                    (
                        el for el in list(toc_nav)
                        if xml_local_name(el.tag) == "ol"
                    ),
                    None,
                )

                def walk_ol(ol, parents, level):
                    for li in direct_xml_children(ol, "li"):
                        label_el = None
                        for child in list(li):
                            if xml_local_name(child.tag) in {"a", "span"}:
                                label_el = child
                                break

                        title = ""
                        href = ""
                        if label_el is not None:
                            title = re.sub(
                                r"\s+",
                                " ",
                                "".join(label_el.itertext()),
                            ).strip()
                            if xml_local_name(label_el.tag) == "a":
                                href = label_el.attrib.get("href", "")

                        child_ols = direct_xml_children(li, "ol")
                        path = parents + ([title] if title else [])

                        if title:
                            target_path = ""
                            fragment = ""
                            if href:
                                target_path, fragment = (
                                    normalize_epub_internal_path(
                                        nav_path,
                                        href,
                                    )
                                )
                            entries.append({
                                "title": title,
                                "href": href,
                                "target_path": target_path,
                                "fragment": fragment,
                                "level": level,
                                "path": path,
                                "is_leaf": not child_ols,
                            })

                        for child_ol in child_ols:
                            walk_ol(
                                child_ol,
                                path if title else parents,
                                level + 1,
                            )

                if first_ol is not None:
                    walk_ol(first_ol, [], 0)

        if entries:
            return entries

        ncx_item = next(
            (
                item for item in manifest.values()
                if item["media_type"] == "application/x-dtbncx+xml"
            ),
            None,
        )
        if not ncx_item or not ncx_item["target_path"]:
            return []

        ncx_path = ncx_item["target_path"]
        ncx_root = ET.fromstring(zf.read(ncx_path))
        nav_map = next(
            (
                el for el in ncx_root.iter()
                if xml_local_name(el.tag) == "navMap"
            ),
            None,
        )
        if nav_map is None:
            return []

        def walk_nav_points(parent, parents, level):
            for point in direct_xml_children(parent, "navPoint"):
                label = ""
                href = ""

                nav_label = next(
                    (
                        child for child in list(point)
                        if xml_local_name(child.tag) == "navLabel"
                    ),
                    None,
                )
                if nav_label is not None:
                    text_el = next(
                        (
                            el for el in nav_label.iter()
                            if xml_local_name(el.tag) == "text"
                        ),
                        None,
                    )
                    if text_el is not None:
                        label = re.sub(
                            r"\s+",
                            " ",
                            "".join(text_el.itertext()),
                        ).strip()

                content_el = next(
                    (
                        child for child in list(point)
                        if xml_local_name(child.tag) == "content"
                    ),
                    None,
                )
                if content_el is not None:
                    href = content_el.attrib.get("src", "")

                children = direct_xml_children(point, "navPoint")
                path = parents + ([label] if label else [])

                if label:
                    target_path = ""
                    fragment = ""
                    if href:
                        target_path, fragment = normalize_epub_internal_path(
                            ncx_path,
                            href,
                        )
                    entries.append({
                        "title": label,
                        "href": href,
                        "target_path": target_path,
                        "fragment": fragment,
                        "level": level,
                        "path": path,
                        "is_leaf": not children,
                    })

                walk_nav_points(
                    point,
                    path if label else parents,
                    level + 1,
                )

        walk_nav_points(nav_map, [], 0)

    return entries


def epub_html_targets(
    epub: Path,
    toc_entries: list[dict],
) -> list[dict]:
    """
    Unique TOC-target HTML/XHTML members, in TOC order.
    """
    with zipfile.ZipFile(epub) as zf:
        names = set(zf.namelist())

    seen = set()
    targets = []

    for entry_index, entry in enumerate(toc_entries):
        target = (entry.get("target_path") or "").lstrip("/")
        if not target or target in seen or target not in names:
            continue
        if PurePosixPath(target).suffix.lower() not in {
            ".html", ".htm", ".xhtml"
        }:
            continue

        seen.add(target)
        targets.append({
            "entry_index": entry_index,
            "target_path": target,
            "title": entry.get("title") or PurePosixPath(target).stem,
            "path": entry.get("path") or [entry.get("title") or ""],
            "level": int(entry.get("level", 0)),
        })

    return targets


VERSE_ID_PATTERNS = [
    # Seen in the user's Bible EPUB:
    # book_GEN.html_vn26-1
    re.compile(
        r"(?:^|[_:.])vn?(\d{1,3})[-_:](\d{1,3})$",
        re.I,
    ),
    # Other common compact variants.
    re.compile(
        r"(?:^|[_:.])c(?:h)?(\d{1,3})[_:.-]?v(\d{1,3})$",
        re.I,
    ),
    re.compile(
        r"(?:^|[_:.])(\d{1,3})[._-]v(\d{1,3})$",
        re.I,
    ),
]


def parse_verse_anchor_id(value: str) -> tuple[int, int] | None:
    value = (value or "").strip()
    for pattern in VERSE_ID_PATTERNS:
        m = pattern.search(value)
        if not m:
            continue

        chapter = int(m.group(1))
        verse = int(m.group(2))
        if 1 <= chapter <= 200 and 1 <= verse <= 300:
            return chapter, verse

    return None


HTML_ID_TAG_RE = re.compile(
    r"""<[^>]*?\bid\s*=\s*(?P<q>["'])(?P<id>.*?)(?P=q)[^>]*?>""",
    re.I | re.S,
)


def verse_anchor_occurrences(xhtml: str) -> list[dict]:
    out = []
    for m in HTML_ID_TAG_RE.finditer(xhtml):
        cv = parse_verse_anchor_id(m.group("id"))
        if not cv:
            continue
        chapter, verse = cv
        out.append({
            "chapter": chapter,
            "verse": verse,
            "id": m.group("id"),
            "insert_at": m.end(),
        })
    return out


def bible_anchor_profile(
    epub: Path,
    toc_entries: list[dict],
) -> dict:
    """
    Detect a Bible-like source by systematic chapter/verse ids in TOC-target
    XHTML. This is deliberately conservative to avoid treating ordinary ebooks
    as scripture.
    """
    targets = epub_html_targets(epub, toc_entries)
    per_target = []
    total_anchors = 0
    total_chapters = 0
    useful_targets = 0

    with zipfile.ZipFile(epub) as zf:
        for target in targets:
            try:
                text = zf.read(target["target_path"]).decode(
                    "utf-8",
                    errors="replace",
                )
            except Exception:
                continue

            anchors = verse_anchor_occurrences(text)
            chapters = sorted({x["chapter"] for x in anchors})
            if anchors:
                useful_targets += 1
                total_anchors += len(anchors)
                total_chapters += len(chapters)

            per_target.append({
                **target,
                "anchors": len(anchors),
                "chapters": chapters,
            })

    detected = (
        total_anchors >= 50
        and useful_targets >= 2
        and total_chapters >= 3
    )

    return {
        "detected": detected,
        "targets": per_target,
        "total_targets": len(targets),
        "useful_targets": useful_targets,
        "verse_anchors": total_anchors,
        "chapters": total_chapters,
    }


def inject_chapter_markers(
    xhtml: str,
    occurrences: list[dict],
) -> tuple[str, list[tuple[str, int]]]:
    """
    Insert plain alphanumeric sentinels immediately after the first verse-id
    element of each chapter. Sentinels survive Pandoc but do not alter the
    source EPUB; they exist only in a temporary conversion copy.
    """
    first_by_chapter = {}
    for occ in occurrences:
        first_by_chapter.setdefault(occ["chapter"], occ)

    chosen = sorted(
        first_by_chapter.values(),
        key=lambda x: x["insert_at"],
    )

    token_map = []
    inserts = []
    for i, occ in enumerate(chosen, 1):
        token = f"INGESTCHAPTERMARKER{i:04d}TOKEN"
        token_map.append((token, occ["chapter"]))
        inserts.append((occ["insert_at"], token))

    for offset, token in reversed(inserts):
        xhtml = xhtml[:offset] + token + xhtml[offset:]

    return xhtml, token_map


def split_markdown_by_tokens(
    markdown: str,
    token_map: list[tuple[str, int]],
) -> list[tuple[int, str]]:
    positions = []
    for token, chapter in token_map:
        pos = markdown.find(token)
        if pos >= 0:
            positions.append((pos, token, chapter))

    positions.sort()
    if not positions:
        return []

    prefix = markdown[:positions[0][0]].strip()
    result = []

    for i, (pos, token, chapter) in enumerate(positions):
        start = pos + len(token)
        end = (
            positions[i + 1][0]
            if i + 1 < len(positions)
            else len(markdown)
        )
        body = markdown[start:end].strip()

        # Keep source introductory material with chapter 1/first chapter rather
        # than discarding it.
        if i == 0 and prefix:
            body = prefix + "\n\n" + body

        if re.search(r"\w", body):
            result.append((chapter, body))

    return result


def pandoc_epub_xhtml_text(
    xhtml: str,
    *,
    suffix: str = ".xhtml",
) -> str:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / f"section{suffix}"
        tmp.write_text(xhtml, encoding="utf-8")
        return pandoc_to_markdown(
            tmp,
            from_format="html",
            ebook_cleanup=True,
        )


def extract_bible_anchor_sections(
    epub: Path,
    toc_entries: list[dict],
) -> dict | None:
    profile = bible_anchor_profile(epub, toc_entries)
    if not profile["detected"]:
        return None

    sections = []

    with zipfile.ZipFile(epub) as zf:
        for target in profile["targets"]:
            if target["anchors"] <= 0:
                continue

            try:
                xhtml = zf.read(target["target_path"]).decode(
                    "utf-8",
                    errors="replace",
                )
            except Exception:
                continue

            occurrences = verse_anchor_occurrences(xhtml)
            marked, token_map = inject_chapter_markers(
                xhtml,
                occurrences,
            )

            try:
                markdown = pandoc_epub_xhtml_text(marked)
            except Exception as e:
                log(
                    "warning: could not convert EPUB source section "
                    f"{target['target_path']}: {e}"
                )
                continue

            book_title = re.sub(
                r"\s+",
                " ",
                target.get("title") or PurePosixPath(
                    target["target_path"]
                ).stem,
            ).strip()

            for chapter, body in split_markdown_by_tokens(
                markdown,
                token_map,
            ):
                sections.append({
                    "title": f"{book_title} — {chapter}",
                    "display_title": str(chapter),
                    "group": book_title,
                    "path": [book_title, str(chapter)],
                    "level": 1,
                    "body": body,
                    "source_target": target["target_path"],
                    "chapter": chapter,
                })

    if len(sections) < 2:
        return None

    return {
        "ok": True,
        "method": "verse-anchors",
        "reason": (
            f"detected {profile['verse_anchors']} systematic verse anchors "
            f"across {profile['useful_targets']} TOC-target XHTML files"
        ),
        "sections": sections,
        "toc_entries": len(toc_entries),
        "source_targets": profile["total_targets"],
        "verse_anchors": profile["verse_anchors"],
        "confidence": 1.0,
    }


def extract_toc_target_sections(
    epub: Path,
    toc_entries: list[dict],
) -> dict | None:
    """
    Deterministic generic fallback: each distinct XHTML file explicitly pointed
    to by the EPUB TOC becomes a section. No title/heading rediscovery needed.
    """
    targets = epub_html_targets(epub, toc_entries)
    if len(targets) < 2:
        return None

    sections = []
    with zipfile.ZipFile(epub) as zf:
        for target in targets:
            try:
                xhtml = zf.read(target["target_path"]).decode(
                    "utf-8",
                    errors="replace",
                )
                body = pandoc_epub_xhtml_text(xhtml)
            except Exception as e:
                log(
                    "warning: could not convert EPUB TOC target "
                    f"{target['target_path']}: {e}"
                )
                continue

            if len(re.sub(r"\s+", "", body)) < 40:
                continue

            title = re.sub(
                r"\s+",
                " ",
                target.get("title") or PurePosixPath(
                    target["target_path"]
                ).stem,
            ).strip()

            path = [
                re.sub(r"\s+", " ", x).strip()
                for x in (target.get("path") or [title])
                if x and x.strip()
            ]

            sections.append({
                "entry_index": target.get("entry_index"),
                "title": " — ".join(path[-3:]) if path else title,
                "display_title": title,
                "group": path[0] if len(path) > 1 else None,
                "path": path or [title],
                "level": int(target.get("level", 0)),
                "body": body,
                "source_target": target["target_path"],
            })

    if len(sections) < 2:
        return None

    return {
        "ok": True,
        "method": "toc-target-files",
        "reason": (
            f"{len(sections)} distinct XHTML files are directly addressed "
            "by the EPUB navigation TOC"
        ),
        "sections": sections,
        "toc_entries": len(toc_entries),
        "source_targets": len(targets),
        "verse_anchors": 0,
        "confidence": 1.0,
    }


# ---------------------------------------------------------------------------
# Heading matcher retained only as a last-resort fallback for EPUBs whose TOC
# points many entries into fragments of the same XHTML file.
# ---------------------------------------------------------------------------

MD_HEADING_RE = re.compile(
    r"^(#{1,6})[ \t]+(.+?)[ \t]*$",
    re.M,
)


def markdown_heading_title(raw: str) -> str:
    raw = re.sub(r"\s+\{[^}]*\}\s*$", "", raw)
    raw = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", raw)
    raw = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", raw)
    raw = re.sub(r"</?[^>]+>", "", raw)
    raw = re.sub(r"[*_~`]+", "", raw)
    raw = raw.replace("\\", "")
    return html.unescape(raw).strip()


def normalized_section_title(value: str) -> str:
    value = unicodedata.normalize("NFKD", html.unescape(value or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def section_number(value: str) -> str | None:
    value = normalized_section_title(value)
    if re.fullmatch(r"\d{1,4}", value):
        return value

    m = re.fullmatch(
        r"(?:chapter|chap|fejezet|kapitel|capitulo)\s+(\d{1,4})",
        value,
    )
    return m.group(1) if m else None


def toc_heading_score(toc_title: str, heading_title: str) -> float:
    a = normalized_section_title(toc_title)
    b = normalized_section_title(heading_title)

    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    na = section_number(a)
    nb = section_number(b)
    if na is not None and nb is not None and na == nb:
        return 0.98

    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return 0.90

    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return ratio if ratio >= 0.74 else 0.0


def markdown_heading_records(markdown: str) -> list[dict]:
    records = []
    for m in MD_HEADING_RE.finditer(markdown):
        records.append({
            "level": len(m.group(1)),
            "title": markdown_heading_title(m.group(2)),
            "start": m.start(),
            "end": m.end(),
        })
    return records


def match_toc_to_markdown(
    markdown: str,
    toc_entries: list[dict],
) -> tuple[list[dict], float]:
    headings = markdown_heading_records(markdown)
    matchable = [
        (i, entry)
        for i, entry in enumerate(toc_entries)
        if entry.get("title") and entry.get("href")
    ]
    if not headings or not matchable:
        return [], 0.0

    matches = []
    cursor = 0

    for entry_index, entry in matchable:
        best = None
        search_end = min(len(headings), cursor + 120)

        for hi in range(cursor, search_end):
            heading = headings[hi]
            score = toc_heading_score(entry["title"], heading["title"])
            if score <= 0:
                continue

            expected_level = int(entry.get("level", 0)) + 1
            if heading["level"] == expected_level:
                score += 0.03

            candidate = (score, -hi, hi, heading)
            if best is None or candidate > best:
                best = candidate

            if score >= 0.99:
                break

        if best is None or best[0] < 0.74:
            continue

        _, _, hi, heading = best
        matches.append({
            "entry_index": entry_index,
            "entry": entry,
            "heading": heading,
        })
        cursor = hi + 1

    confidence = len(matches) / max(1, len(matchable))
    return matches, confidence


def toc_display_title(entry: dict) -> str:
    path = [
        re.sub(r"\s+", " ", x).strip()
        for x in (entry.get("path") or [])
        if x and x.strip()
    ]
    if not path:
        return entry.get("title") or "Section"
    if len(path) > 3:
        path = path[-3:]
    return " — ".join(path)


def split_ebook_markdown(
    markdown: str,
    toc_entries: list[dict],
) -> tuple[list[dict], float, dict[int, int]]:
    matches, confidence = match_toc_to_markdown(markdown, toc_entries)
    if len(matches) < 2:
        return [], confidence, {}

    sections = []
    entry_to_section = {}

    for i, match in enumerate(matches):
        heading = match["heading"]
        end = (
            matches[i + 1]["heading"]["start"]
            if i + 1 < len(matches)
            else len(markdown)
        )
        body = markdown[heading["end"]:end].strip()
        if not re.search(r"\w", body):
            continue

        entry = match["entry"]
        section_index = len(sections)
        title = toc_display_title(entry)
        path = entry.get("path") or [entry["title"]]
        sections.append({
            "entry_index": match["entry_index"],
            "title": title,
            "display_title": entry["title"],
            "group": path[0] if len(path) > 1 else None,
            "toc_title": entry["title"],
            "level": int(entry.get("level", 0)),
            "path": path,
            "body": body,
        })
        entry_to_section[match["entry_index"]] = section_index

    return sections, confidence, entry_to_section


def derive_epub_structure_plan(
    epub: Path,
    markdown: str,
    toc_entries: list[dict] | None = None,
) -> dict:
    """
    Build a read-only structural plan. Priority:
      1. systematic verse anchors;
      2. direct TOC-target XHTML files;
      3. fuzzy TOC-title -> Markdown-heading fallback.
    """
    if toc_entries is None:
        toc_entries = epub_toc_entries(epub)

    if not toc_entries:
        return {
            "ok": False,
            "method": "none",
            "reason": "no EPUB navigation TOC entries were found",
            "sections": [],
            "toc_entries": 0,
            "source_targets": 0,
            "verse_anchors": 0,
            "matches": 0,
            "confidence": 0.0,
        }

    bible = extract_bible_anchor_sections(epub, toc_entries)
    if bible:
        bible["matches"] = 0
        return bible

    direct = extract_toc_target_sections(epub, toc_entries)
    if direct:
        direct["matches"] = 0
        return direct

    sections, confidence, _ = split_ebook_markdown(
        markdown,
        toc_entries,
    )
    matches, _ = match_toc_to_markdown(markdown, toc_entries)
    matchable = [
        e for e in toc_entries
        if e.get("title") and e.get("href")
    ]

    if len(sections) >= 2 and confidence >= 0.60:
        return {
            "ok": True,
            "method": "heading-fallback",
            "reason": (
                "direct EPUB source targets were insufficient; "
                "TOC titles matched Markdown headings above the safety "
                "threshold"
            ),
            "sections": sections,
            "toc_entries": len(toc_entries),
            "source_targets": len(epub_html_targets(epub, toc_entries)),
            "verse_anchors": bible_anchor_profile(
                epub,
                toc_entries,
            )["verse_anchors"],
            "matches": len(matches),
            "matchable_entries": len(matchable),
            "confidence": confidence,
        }

    profile = bible_anchor_profile(epub, toc_entries)
    targets = epub_html_targets(epub, toc_entries)
    return {
        "ok": False,
        "method": "none",
        "reason": (
            "no safe source-level split was available and heading fallback "
            f"matched only {len(matches)}/{len(matchable)} TOC entries "
            f"({confidence:.0%})"
        ),
        "sections": [],
        "toc_entries": len(toc_entries),
        "source_targets": len(targets),
        "verse_anchors": profile["verse_anchors"],
        "matches": len(matches),
        "matchable_entries": len(matchable),
        "confidence": confidence,
    }


def book_nav_label(section: dict) -> str:
    value = str(
        section.get("display_title") or section.get("title") or "Section"
    )
    return re.sub(r"\s+", " ", value).strip() or "Section"


def safe_book_nav_heading(index: int, section: dict) -> str:
    """Return a stable, Obsidian-wikilink-safe heading for one book section."""
    label = book_nav_label(section)
    # Heading targets live inside [[#heading|alias]], so avoid wikilink control
    # characters while retaining the human-readable source title.
    label = label.replace("|", "¦").replace("[", "(").replace("]", ")")
    label = label.replace("#", "").replace("^", "")
    label = re.sub(r"\s+", " ", label).strip(" -–—") or "Section"
    if len(label) > 140:
        label = label[:137].rstrip() + "…"
    return f"{index:03d} — {label}"


def prepare_book_navigation(plan: dict | None) -> None:
    """Assign deterministic section headings without asserting they exist yet."""
    if not plan or not plan.get("ok"):
        return
    for index, section in enumerate(plan.get("sections") or [], 1):
        section["nav_heading"] = safe_book_nav_heading(index, section)
        section["nav_linkable"] = False


def annotate_ebook_navigation(
    markdown: str,
    toc_entries: list[dict],
    plan: dict | None,
) -> str:
    """
    Prefix safely matched canonical ebook headings with deterministic numbers.

    Source-target extraction can be more reliable than Pandoc heading matching,
    so unmatched sections are deliberately left untouched/unlinked rather than
    approximating a body offset and risking text corruption.
    """
    if not plan or not plan.get("ok") or not toc_entries:
        return markdown
    if plan.get("method") == "verse-anchors":
        # Chapter boundaries here come from source XHTML verse ids, not stable
        # Pandoc heading offsets. Keep the canonical body untouched.
        return markdown

    matches, _confidence = match_toc_to_markdown(markdown, toc_entries)
    by_entry = {m["entry_index"]: m for m in matches}
    replacements = []

    for section in plan.get("sections") or []:
        entry_index = section.get("entry_index")
        if entry_index is None:
            continue
        match = by_entry.get(int(entry_index))
        if not match:
            continue
        heading = match["heading"]
        nav_heading = section.get("nav_heading")
        if not nav_heading:
            continue
        replacement = "#" * int(heading["level"]) + " " + str(nav_heading)
        replacements.append((int(heading["start"]), int(heading["end"]), replacement))
        section["nav_linkable"] = True

    # Work backwards so stored offsets remain valid.
    for start, end, replacement in sorted(replacements, reverse=True):
        markdown = markdown[:start] + replacement + markdown[end:]
    return markdown


def render_pdf_book_body(
    pages: list[str],
    *,
    preserve_layout: bool = False,
    explicit_page_headings: bool = False,
    assets_by_page: dict[int, list[str]] | None = None,
    structure_plan: dict | None = None,
    text_transform: Callable[[str], str] = lambda text: text,
) -> str:
    """
    Render canonical PDF-book text with lightweight physical-page landmarks.

    Every substantive/asset-bearing page gets a `[PDF page N]` marker by
    default. `--page-markers` retains its stronger heading-style marker. When a
    trustworthy outline exists, stable synthetic section headings are inserted
    at the bookmarked page starts; source prose itself is never rewritten.
    """
    assets_by_page = assets_by_page or {}
    starts: dict[int, list[dict]] = {}
    if structure_plan and structure_plan.get("ok"):
        for section in structure_plan.get("sections") or []:
            try:
                page = int(section["page_start"])
            except Exception:
                continue
            starts.setdefault(page, []).append(section)

    rendered: list[str] = []
    for offset, raw_page in enumerate(pages):
        page_number = offset + 1
        page = raw_page.strip("\n \t")
        page_assets = assets_by_page.get(page_number) or []
        if not page and not page_assets and page_number not in starts:
            continue

        for section in starts.get(page_number, []):
            nav_heading = section.get("nav_heading")
            if nav_heading:
                rendered += [f"## {nav_heading}", ""]
                section["nav_linkable"] = True

        if explicit_page_headings:
            rendered += [f"### Page {page_number}", ""]
        else:
            rendered += [f"[PDF page {page_number}]", ""]

        if page:
            if not preserve_layout:
                page = reflow_pdf_page(page)
            rendered.append(text_transform(page))

        if page_assets:
            if page:
                rendered.append("")
            rendered.extend(pdf_asset_embed(p) for p in page_assets)

        rendered.append("")

    return "\n".join(rendered).rstrip()


def render_book_structure_contents(plan: dict | None) -> str:
    """
    Render detected book structure into the canonical book note.

    Links are emitted only when a stable heading was safely installed in the
    canonical body. PDF ranges refer to physical source-PDF pages.
    """
    if not plan or not plan.get("ok"):
        return ""

    sections = plan.get("sections") or []
    if len(sections) < 2:
        return ""

    method = plan.get("method") or "source-structure"
    lines = [
        "## Contents",
        "",
        (
            f"> Ordered source structure detected using `{method}`. "
            "The full extracted text follows below."
        ),
        "",
    ]

    def item_text(section: dict) -> str:
        label = book_nav_label(section)
        nav_heading = section.get("nav_heading")
        if section.get("nav_linkable") and nav_heading:
            alias = label.replace("|", "¦").replace("[", "(").replace("]", ")")
            text = f"[[#{nav_heading}|{alias}]]"
        else:
            text = label
        if "page_start" in section:
            start_page = int(section["page_start"])
            end_page = int(section.get("page_end", start_page))
            text += (
                f" — p. {start_page}"
                if start_page == end_page
                else f" — pp. {start_page}–{end_page}"
            )
        return text

    if method == "verse-anchors":
        groups: dict[str, list[str]] = {}
        group_order: list[str] = []
        for section in sections:
            group = str(section.get("group") or "Book").strip() or "Book"
            if group not in groups:
                groups[group] = []
                group_order.append(group)
            groups[group].append(item_text(section))

        for group in group_order:
            lines.append(f"- **{group}:** " + " · ".join(groups[group]))
    else:
        for section in sections:
            level = max(0, int(section.get("level", 0)))
            lines.append(f"{'  ' * level}- {item_text(section)}")

    return "\n".join(lines).rstrip()


def parse_calibre_ebook_with_structure(
    raw: Path,
    *,
    split_chapters: bool = True,
    epub_reader: Callable[[Path], tuple[str, list[dict], dict | None]] | None = None,
) -> tuple[str, list[dict], dict | None]:
    require(
        "ebook-convert",
        "MOBI/AZW3 parsing requires Calibre (`brew install --cask calibre`)."
    )
    with tempfile.TemporaryDirectory() as td:
        epub = Path(td) / "converted.epub"
        run(["ebook-convert", str(raw), str(epub)], capture=True)
        if epub_reader is not None:
            return epub_reader(epub)
        return parse_epub_with_structure(epub, split_chapters=split_chapters)


def ebook_to_epub(raw: Path) -> str:
    body, _, _ = parse_calibre_ebook_with_structure(
        raw,
        split_chapters=False,
    )
    return body


def parse_epub_with_structure(raw: Path, *, split_chapters: bool = True) -> tuple[str, list[dict], dict | None]:
    toc_entries = []
    structure_plan = None
    body = pandoc_to_markdown(
        raw,
        from_format="epub",
        ebook_cleanup=True,
    )
    if split_chapters:
        try:
            toc_entries = epub_toc_entries(raw)
            structure_plan = derive_epub_structure_plan(
                raw,
                body,
                toc_entries,
            )
        except Exception as e:
            structure_plan = {
                "ok": False,
                "method": "none",
                "reason": (
                    f"source-structure analysis failed: "
                    f"{type(e).__name__}: {e}"
                ),
                "sections": [],
                "toc_entries": len(toc_entries),
                "source_targets": 0,
                "verse_anchors": 0,
                "matches": 0,
                "confidence": 0.0,
            }
    return body, toc_entries, structure_plan

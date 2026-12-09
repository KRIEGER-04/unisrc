"""Original Poppler page and embedded-image acquisition, with bounded conversion."""
from __future__ import annotations

from pathlib import Path
import re
import shutil
import tempfile

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES
from .native_io import bounded_stdout, require, run, sha256_file, vault_rel
from .pdf_text import split_pdf_pages, render_pdf_pages


def extract_pdf_pages(
    raw: Path,
    *,
    preserve_layout: bool = False,
    minimum_text: int = 100,
) -> list[str]:
    require("pdftotext", "Install Poppler with `brew install poppler`.")

    cmd = ["pdftotext", "-enc", "UTF-8"]
    if preserve_layout:
        cmd.append("-layout")
    cmd += [str(raw), "-"]
    pages = split_pdf_pages(bounded_stdout(cmd).decode("utf-8", errors="replace"))

    meaningful = sum(len(page.strip()) for page in pages)
    if meaningful < minimum_text:
        raise CoreError("PDF produced almost no text; scanned PDF OCR was not performed")
    return pages


def parse_pdf_text(
    raw: Path,
    *,
    preserve_layout: bool = False,
    page_markers: bool = False,
) -> str:
    pages = extract_pdf_pages(raw, preserve_layout=preserve_layout)
    return render_pdf_pages(
        pages,
        preserve_layout=preserve_layout,
        page_markers=page_markers,
    )



PDF_IMAGE_LIST_RE = re.compile(
    r"^\s*(?P<page>\d+)\s+"
    r"(?P<num>\d+)\s+"
    r"(?P<type>\S+)\s+"
    r"(?P<width>\d+)\s+"
    r"(?P<height>\d+)\s+",
)


def parse_pdfimages_list(text: str) -> dict[tuple[int, int], dict]:
    images = {}
    for line in text.splitlines():
        m = PDF_IMAGE_LIST_RE.match(line)
        if not m:
            continue
        row = {
            "page": int(m.group("page")),
            "num": int(m.group("num")),
            "type": m.group("type").lower(),
            "width": int(m.group("width")),
            "height": int(m.group("height")),
        }
        images[(row["page"], row["num"])] = row
    return images


def extract_pdf_asset_stage(
    raw: Path,
    *,
    root: Path,
    generated_dir: Path,
    asset_dir_name: str = "assets",
) -> dict:
    """
    Extract embedded raster images to a temporary staging directory.

    Poppler's `pdfimages` is part of the existing Poppler dependency. Images
    are normalized to PNG so Obsidian can display them consistently. Soft masks
    and mask-only rows are ignored; only actual image rows are embedded.
    """
    if not shutil.which("pdfimages"):
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": (
                "`pdfimages` is unavailable; it normally ships with Poppler "
                "(`brew install poppler`)"
            ),
        }

    try:
        listed = run(["pdfimages", "-list", str(raw)], capture=True)
        rows = parse_pdfimages_list(listed.stdout or "")
    except Exception as e:
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": f"pdfimages listing failed: {type(e).__name__}: {e}",
        }

    actual_rows = {
        key: row for key, row in rows.items()
        if row["type"] == "image"
    }

    if (len(rows) > 256 or sum(r["width"] * r["height"] for r in rows.values()) > 48_000_000
            or len(actual_rows) > 48):
        return {"attempted": False, "staging": None, "assets_by_page": {}, "count": 0,
                "reason": "embedded PDF images exceed extraction budget"}

    if not actual_rows:
        return {
            "attempted": True,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": "PDF contains no extractable embedded raster images",
        }

    target = generated_dir
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(
        prefix=f".{target.name}.assets.tmp-",
        dir=target.parent,
    ))

    try:
        prefix = staging / "extract"
        run([
            "pdfimages",
            "-png",
            "-p",
            "-print-filenames",
            str(raw),
            str(prefix),
        ], capture=True)

        extracted_re = re.compile(
            r"^extract-(?P<page>\d+)-(?P<num>\d+)\.png$",
            re.I,
        )

        assets_by_page = {}
        digest_to_final = {}
        kept = 0

        for file in sorted(staging.glob("extract-*.png")):
            m = extracted_re.match(file.name)
            if not m:
                file.unlink(missing_ok=True)
                continue

            page = int(m.group("page"))
            num = int(m.group("num"))
            if (page, num) not in actual_rows:
                # mask/smask/stencil or otherwise non-primary raster object
                file.unlink(missing_ok=True)
                continue

            if file.stat().st_size > MAX_ARTIFACT_BYTES:
                raise CoreError("embedded image exceeds artifact byte limit")
            digest = sha256_file(file)
            final_name = digest_to_final.get(digest)

            if final_name is None:
                final_name = (
                    f"page-{page:03d}-image-{num + 1:03d}.png"
                )
                final_path = staging / final_name
                file.rename(final_path)
                digest_to_final[digest] = final_name
                kept += 1
            else:
                file.unlink(missing_ok=True)

            final_asset = target / asset_dir_name / final_name
            asset_rel = vault_rel(final_asset, root)
            page_assets = assets_by_page.setdefault(page, [])
            if asset_rel not in page_assets:
                page_assets.append(asset_rel)

        # Remove any unexpected extraction leftovers. Staging should contain
        # only normalized assets when it is installed.
        for file in staging.iterdir():
            if file.is_file() and not file.name.startswith("page-"):
                file.unlink(missing_ok=True)

        if kept == 0:
            shutil.rmtree(staging)
            staging = None

        return {
            "attempted": True,
            "staging": staging,
            "assets_by_page": assets_by_page,
            "count": kept,
            "reason": (
                f"extracted {kept} unique embedded raster image"
                + ("" if kept == 1 else "s")
            ),
        }
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {
            "attempted": False,
            "staging": None,
            "assets_by_page": {},
            "count": 0,
            "reason": f"pdfimages extraction failed: {type(e).__name__}: {e}",
        }

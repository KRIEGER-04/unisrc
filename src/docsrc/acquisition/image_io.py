"""Original local OCR and image-conversion boundaries."""
from __future__ import annotations

import mimetypes
import shutil
import tempfile
from pathlib import Path

from .native_io import require, run
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, read_regular


def image_for_api(path: Path) -> tuple[bytes, str]:
    if path.suffix.lower() in {".heic", ".tif", ".tiff"}:
        require("sips", "macOS normally includes sips.")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "image.jpg"
            run(
                ["sips", "-s", "format", "jpeg", str(path), "--out", str(out)],
                capture=True,
            )
            return read_regular(out, MAX_ARTIFACT_BYTES), "image/jpeg"
    return read_regular(path, MAX_ARTIFACT_BYTES), mimetypes.guess_type(path.name)[0] or "image/jpeg"


def ocr_text(path: Path) -> str:
    """Original mac-ocr path; Tesseract provides an optional Linux/local equivalent."""
    if shutil.which("mac-ocr"):
        return run(["mac-ocr", str(path)], capture=True).stdout.strip()
    require("tesseract", "Install Tesseract or mac-ocr for local OCR.")
    return run(["tesseract", str(path), "stdout"], capture=True).stdout.strip()

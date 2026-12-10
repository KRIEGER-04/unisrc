"""Opt-in provisioning of the original default MLX Whisper model.

No document bytes are transmitted. Download only fixed public model files from
a pinned upstream revision, with bounded bytes/deadline and verified weights.
Only invoke on explicit CLI approval or the service's authorized on-demand model policy.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from typing import Callable, Iterator
import urllib.request
from urllib.parse import urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import fsync_dir
from .tls import tls_context

DEFAULT_MODEL = "whisper-large-v3-turbo"
MODEL_REPO = "mlx-community/" + DEFAULT_MODEL
MODEL_REVISION = "98f7df0e5b6ebf06e286e943f65ad41519bf9821"
WEIGHT_BYTES = 1613977612
WEIGHT_SHA256 = "951ed3fc1203e6a62467abb2144a96ce7eafca8fa77e3704fdb8635ff3e7f8a6"
CONFIG_BYTES = 268
MODEL_URL = f"https://huggingface.co/{MODEL_REPO}/resolve/{MODEL_REVISION}"
_approval: ContextVar[Callable[[], bool] | None] = ContextVar("model_download_approval", default=None)


@contextmanager
def model_download_consent(approve: Callable[[], bool]) -> Iterator[None]:
    token = _approval.set(approve)
    try:
        yield
    finally:
        _approval.reset(token)


def default_model_path() -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")).expanduser()
    if not root.is_absolute():
        raise CoreError("model cache root must be absolute")
    return root / "docsrc" / "models" / (DEFAULT_MODEL + "-" + MODEL_REVISION[:8])


def _allowed_url(value: str) -> bool:
    url = urlsplit(value)
    host = url.hostname or ""
    return (url.scheme == "https" and url.username is None and url.port in (None, 443)
            and (host == "huggingface.co" or host.endswith(".huggingface.co")
                 or host.endswith(".hf.co")))


class _ModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed_url(newurl):
            raise CoreError("model download redirect refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_file(name: str, path: Path, size: int, digest: str | None = None) -> None:
    # A fixed model URL, no credentials or ambient proxy and no executable files.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ModelRedirect(),
                                         urllib.request.HTTPSHandler(context=tls_context()))
    deadline = time.monotonic() + 3600
    total = 0
    sha = hashlib.sha256()
    try:
        req = urllib.request.Request(MODEL_URL + "/" + name, headers={"User-Agent": "docsrc-model-download"})
        with opener.open(req, timeout=30) as response, path.open("xb") as output:
            declared = response.headers.get("Content-Length")
            if declared is not None and (not declared.isdecimal() or int(declared) != size):
                raise CoreError("model download length differs from pinned file")
            while True:
                if time.monotonic() > deadline:
                    raise CoreError("model download deadline exceeded")
                block = response.read1(min(1024 * 1024, size + 1 - total))
                if not block:
                    break
                total += len(block)
                if total > size:
                    raise CoreError("model download exceeds pinned file size")
                sha.update(block)
                output.write(block)
            if total != size or (digest is not None and sha.hexdigest() != digest):
                raise CoreError("model download failed size or SHA256 verification")
            output.flush()
            os.fsync(output.fileno())
    except (OSError, ValueError) as exc:
        # Signed CDN redirect URLs and provider bodies must not reach logs.
        raise CoreError("default Whisper model download failed; retry preparation") from exc


def _download_model(folder: Path) -> None:
    config = folder / "config.json"
    _download_file("config.json", config, CONFIG_BYTES)
    try:
        value = json.loads(config.read_bytes())
    except (ValueError, OSError) as exc:
        raise CoreError("downloaded Whisper configuration is invalid") from exc
    if not isinstance(value, dict) or value.get("model_type") != "whisper":
        raise CoreError("unexpected Whisper model configuration")
    _download_file("weights.safetensors", folder / "weights.safetensors", WEIGHT_BYTES, WEIGHT_SHA256)
    fsync_dir(folder)


def ensure_default_model() -> Path:
    target = default_model_path()
    if target.is_symlink():
        raise CoreError("unsafe default model cache path")
    if target.is_dir():
        return target
    approve = _approval.get()
    if approve is None or not approve():
        raise CoreError("Whisper model not installed; run doc model prepare, or configure DOCSRC_WHISPER_MODEL")
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    mode = parent.lstat()
    if (not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077):
        raise CoreError("default model cache must be a private directory")
    if shutil.disk_usage(parent).free < WEIGHT_BYTES + 64 * 1024 * 1024:
        raise CoreError("insufficient disk space for default Whisper model")
    with tempfile.TemporaryDirectory(prefix=".download-", dir=parent) as directory:
        folder = Path(directory)
        _download_model(folder)
        try:
            os.rename(folder, target)
        except OSError:
            # Another authorized preparation may have finished first. Do not
            # replace any existing model or publish a partial download.
            if not target.is_dir() or target.is_symlink():
                raise
        fsync_dir(parent)
    return target

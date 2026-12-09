"""Shared native conversion boundaries, without CLI termination or library writes."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import logging
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import time
from typing import Iterator

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES

_deadline: ContextVar[float] = ContextVar("conversion_deadline", default=float("inf"))


@contextmanager
def conversion_budget(seconds: float = 180) -> Iterator[None]:
    token = _deadline.set(min(_deadline.get(), time.monotonic() + seconds))
    try:
        yield
    finally:
        _deadline.reset(token)


def require(cmd: str, hint: str) -> None:
    if shutil.which(cmd) is None:
        raise CoreError(f"extraction requires {cmd}: {hint}")


def log(message: str) -> None:
    logging.getLogger(__name__).debug(message)


def run(argv: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    # The original conversion functions expect the subprocess.run result shape.
    output = bounded_stdout([str(arg) for arg in argv])
    return subprocess.CompletedProcess(argv, 0, output.decode("utf-8", errors="replace") if capture else None, "")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def vault_rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def bounded_stdout(argv: list[str], *, timeout: float = 45, limit: int = MAX_ARTIFACT_BYTES) -> bytes:
    """Read at most limit bytes, enforce a wall-clock deadline, never invoke a shell."""
    deadline = min(time.monotonic() + timeout, _deadline.get())
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            assert process.stdout is not None
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("extraction tool timed out")
                    part = process.stdout.read1(min(65536, limit + 1 - len(output)))
                    if not part:
                        break
                    output.extend(part)
                    if len(output) > limit:
                        raise CoreError("extraction output exceeds byte budget")
            try:
                status = process.wait(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("extraction tool timed out") from exc
            if status != 0:
                raise CoreError("extraction tool failed")
            return bytes(output)
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()

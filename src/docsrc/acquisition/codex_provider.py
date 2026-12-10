"""Explicit Codex CLI extraction adapter with no agent tools.

Only the supplied prompt and optional image are handed to a current installed
Codex CLI. A dedicated scratch directory, ephemeral session, ignored user
configuration, disabled tool features and read-only sandbox are mandatory.
"""
from __future__ import annotations

from pathlib import Path
import re
import shutil
import tempfile

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import read_regular
from .native_io import bounded_stdout, conversion_budget
from .vision import decode_model_json, MAX_RESPONSE_BYTES


class CodexUnavailable(CoreError):
    pass


class CodexInvalidResponse(CoreError):
    pass


def request_codex(prompt: str, model: str, *, image: bytes | None = None,
                  suffix: str = ".png") -> tuple[dict,bytes]:
    executable=shutil.which("codex")
    if not executable:
        raise CodexUnavailable("Codex CLI is not installed or on PATH")
    if model!="codex" and not re.fullmatch(r"codex:[A-Za-z0-9_.-]{1,120}",model):
        raise ValueError("invalid Codex model selection")
    if suffix not in {".png",".jpg",".jpeg",".webp",".heic",".tif",".tiff"}:
        raise ValueError("unsupported Codex image suffix")
    with tempfile.TemporaryDirectory(prefix="docsrc-codex-") as directory, conversion_budget(300):
        scratch=Path(directory)
        prompt_file=scratch/"prompt.txt"
        output=scratch/"last-message.json"
        prompt_file.write_text(prompt,encoding="utf-8")
        # No ambient user config/MCP/hook/rules, no approval escalation or
        # model-driven shell. Older incompatible clients fail closed.
        argv=[executable,"--ask-for-approval","never",
              "--disable","shell_tool","--disable","unified_exec",
              "--disable","view_image","--disable","hooks","--disable","code_mode_host",
              "-c",'web_search="disabled"',"-c","mcp_servers={}",
              "exec","--ephemeral","--ignore-user-config","--ignore-rules",
              "--sandbox","read-only","--skip-git-repo-check",
              "--output-last-message",str(output)]
        if image is not None:
            path=scratch/("image"+suffix)
            path.write_bytes(image)
            argv.extend(["--image",str(path)])
        if model!="codex":
            argv.extend(["--model",model.split(":",1)[1]])
        argv.append("-")
        # A failed or timed-out subprocess is not proof that no paid request
        # happened. Let the caller's durable attempt fence prevent retry.
        try:
            bounded_stdout(argv,timeout=300,limit=MAX_RESPONSE_BYTES,cwd=scratch,
                           input_path=prompt_file,watch_directory=scratch,
                           file_budget=len(image or b"")+prompt_file.stat().st_size+MAX_RESPONSE_BYTES)
            raw=read_regular(output,MAX_RESPONSE_BYTES)
        except (OSError,CoreError) as exc:
            raise CoreError("Codex extraction failed; inspect installation/authentication before authorizing another attempt") from exc
    try:
        parsed,_=decode_model_json(raw.decode("utf-8"))
    except (ValueError,TypeError,KeyError,RuntimeError) as exc:
        raise CodexInvalidResponse("Codex returned an unusable final JSON response") from exc
    return parsed,raw

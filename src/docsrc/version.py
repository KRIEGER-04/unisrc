"""Installed build identification, with no registry, subprocess, or network access."""
from __future__ import annotations

import argparse
from importlib import metadata
import json
import re


def version_text() -> str:
    """Use distribution metadata and the installer's PEP 610 VCS provenance.

    Never print the direct URL: it can contain private repository information.
    Never infer the installed commit from the user's current Git directory.
    """
    try:
        dist = metadata.distribution("docsrc")
    except metadata.PackageNotFoundError:
        return "docsrc (uninstalled source; version unknown)"
    result = "docsrc " + dist.version
    try:
        raw = dist.read_text("direct_url.json")
        direct = json.loads(raw) if raw else {}
    except (OSError, ValueError, UnicodeError):
        return result + " (install provenance unavailable)"
    if not isinstance(direct, dict):
        return result + " (install provenance unavailable)"
    vcs = direct.get("vcs_info")
    if isinstance(vcs, dict) and vcs.get("vcs") == "git":
        commit = vcs.get("commit_id")
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
            return result + " (git commit unavailable)"
        revision = vcs.get("requested_revision")
        if (isinstance(revision, str) and revision != commit
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", revision)):
            return f"{result} (git {revision} @ {commit.lower()})"
        return f"{result} (git @ {commit.lower()})"
    if isinstance(direct.get("dir_info"), dict):
        kind = "editable checkout" if direct["dir_info"].get("editable") else "local install"
        return f"{result} ({kind}; git revision unavailable)"
    return result


class PrintVersion(argparse.Action):
    """Emit a single machine-readable line regardless of terminal width."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        print(version_text())
        parser.exit()

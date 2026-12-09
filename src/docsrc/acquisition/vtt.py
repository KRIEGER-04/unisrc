"""Original ingestor WebVTT normalization, timing and rolling-caption deduplication."""
from __future__ import annotations

import html
import re
from pathlib import Path


def clean_vtt(path: Path) -> str:
    return clean_vtt_text(path.read_text(errors="replace"))


def clean_vtt_text(text: str) -> str:
    raw = re.sub(r"<[^>]+>", "", text)
    out, prev = [], None
    for line in raw.splitlines():
        line = html.unescape(line).strip()
        if (
            not line
            or line == "WEBVTT"
            or "-->" in line
            or re.fullmatch(r"\d+", line)
        ):
            continue
        if line.startswith(("Kind:", "Language:", "NOTE ")) or line == prev:
            continue
        out.append(line)
        prev = line
    return "\n".join(out).strip()


VTT_TIMING_RE = re.compile(
    r"^\s*(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})"
    r"\s+-->\s+"
    r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})"
    r"(?:\s+.*)?$"
)

VTT_PARAGRAPH_GAP_SECONDS = 3.0


def vtt_time_seconds(value: str) -> float:
    value = value.replace(",", ".")
    parts = value.split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours = "0"
        minutes, seconds = parts
    else:
        raise ValueError(f"invalid VTT timestamp: {value}")
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + float(seconds)
    )


def clean_vtt_cue_text(lines: list[str]) -> str:
    text = "\n".join(lines)

    # Ruby annotation text is pronunciation metadata; keep the base text only.
    text = re.sub(r"<rt\b[^>]*>.*?</rt>", "", text, flags=re.I | re.S)
    text = re.sub(r"<rp\b[^>]*>.*?</rp>", "", text, flags=re.I | re.S)

    # Strip VTT/HTML cue markup while retaining visible text.
    text = re.sub(r"</?[^>]+>", "", text)
    text = html.unescape(text)

    # Cue line wrapping is layout, not prose structure.
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_webvtt(text: str) -> list[dict]:
    """
    Parse useful cue text and timing while discarding subtitle-file metadata.
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    if lines and lines[0].strip().upper().startswith("WEBVTT"):
        lines = lines[1:]

    # WebVTT cue blocks are separated by one or more blank lines.
    blocks = re.split(r"\n[ \t]*\n+", "\n".join(lines).strip())
    cues = []

    for block in blocks:
        raw_lines = [x.rstrip() for x in block.split("\n")]
        meaningful = [x for x in raw_lines if x.strip()]
        if not meaningful:
            continue

        first = meaningful[0].strip()
        if (
            first.startswith("NOTE")
            or first == "STYLE"
            or first.startswith("STYLE ")
            or first == "REGION"
            or first.startswith("REGION ")
        ):
            continue

        timing_index = None
        timing_match = None
        for i, line in enumerate(raw_lines):
            m = VTT_TIMING_RE.match(line)
            if m:
                timing_index = i
                timing_match = m
                break

        if timing_index is None or timing_match is None:
            # Header metadata such as Kind:/Language: is not prose.
            continue

        cue_text = clean_vtt_cue_text(raw_lines[timing_index + 1:])
        if not cue_text:
            continue

        cues.append({
            "start": vtt_time_seconds(timing_match.group("start")),
            "end": vtt_time_seconds(timing_match.group("end")),
            "text": cue_text,
        })

    return cues


def subtitle_overlap_trim(previous: str, current: str) -> str:
    """
    Remove only substantial rolling-caption overlap.

    Require at least two repeated words so legitimate rhetorical repetitions
    such as `Forward,` -> `forward, down!` are preserved.
    """
    prev_words = previous.split()
    cur_words = current.split()
    max_n = min(12, len(prev_words), len(cur_words))

    def norm(word: str) -> str:
        return re.sub(r"^\W+|\W+$", "", word, flags=re.UNICODE).casefold()

    for n in range(max_n, 1, -1):
        a = [norm(x) for x in prev_words[-n:]]
        b = [norm(x) for x in cur_words[:n]]
        if a and a == b and all(a):
            return " ".join(cur_words[n:]).strip()

    return current


def webvtt_to_prose(
    text: str,
    *,
    paragraph_gap: float = VTT_PARAGRAPH_GAP_SECONDS,
) -> str:
    cues = parse_webvtt(text)
    if not cues:
        return ""

    paragraphs = []
    current = []
    previous_end = None
    previous_text = None

    for cue in cues:
        cue_text = cue["text"]

        overlaps_previous = (
            previous_end is not None
            and cue["start"] < previous_end
        )

        # Rolling/generated captions often repeat or extend text while their
        # cue intervals overlap. Only de-duplicate in that case. Separate
        # non-overlapping repetitions are real transcript content.
        if (
            overlaps_previous
            and previous_text is not None
            and cue_text.casefold() == previous_text.casefold()
        ):
            previous_end = max(previous_end, cue["end"])
            continue

        if overlaps_previous and previous_text:
            trimmed = subtitle_overlap_trim(previous_text, cue_text)
            if trimmed:
                cue_text = trimmed
            else:
                previous_end = max(previous_end, cue["end"])
                continue

        gap = (
            cue["start"] - previous_end
            if previous_end is not None
            else None
        )

        if current and gap is not None and gap >= paragraph_gap:
            paragraphs.append(" ".join(current).strip())
            current = []

        current.append(cue_text)
        previous_text = cue["text"]
        previous_end = cue["end"]

    if current:
        paragraphs.append(" ".join(current).strip())

    return "\n\n".join(p for p in paragraphs if p).strip()

"""Pure acquisition dispatch. No producer opens the registry or writes the library."""
from __future__ import annotations

from dataclasses import replace
from pathlib import PurePath
from urllib.parse import urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES
from docsrc.core.models import AcquisitionRequest, DocumentPacket, fingerprint
from .documents import document, subtitles
from .structured import structured_document
from .supplied import bookmark
from .web import website
from .tweet import tweet
from .tweet_identity import live_status_id
from .images import IMAGE_MEDIA, image, screenshot, validate_image


class UnsupportedProfile(CoreError):
    """The requested input has no implemented, authorized acquisition profile."""


# Bump when a processor's output semantics change. Cache keys include the selected
# profile and exact bytes/options, never just a filesystem name or modification time.
PROCESSOR_REVISION = "5"

FILE_PROFILES = {
    ".txt": "document", ".md": "document", ".markdown": "document",
    ".pdf": "document", ".docx": "document", ".vtt": "subtitles",
    ".html": "website", ".htm": "website",
    ".epub": "book", ".mobi": "book", ".azw3": "book",
    **dict.fromkeys((".png", ".jpeg", ".jpg", ".webp", ".heic", ".tif", ".tiff"), "image"),
    **dict.fromkeys((".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac"), "audio"),
    **dict.fromkeys((".mp4", ".mkv", ".mov", ".webm"), "video"),
}

FILE_MEDIA = {
    **IMAGE_MEDIA,
    ".txt": "text/plain", ".md": "text/markdown", ".markdown": "text/markdown",
    ".pdf": "application/pdf", ".vtt": "text/vtt", ".html": "text/html", ".htm": "text/html",
    ".epub": "application/epub+zip", ".mobi": "application/x-mobipocket-ebook",
    ".azw3": "application/vnd.amazon.ebook",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

IMPLEMENTED = frozenset({"bookmark", "website", "document", "subtitles", "tweet", "book", "image", "tweet-screenshot", "clipping"})
MULTI_PROFILES = frozenset({"tweet-screenshot", "clipping"})


def url_profile(locator: str) -> str:
    host = (urlsplit(locator).hostname or "").lower()
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube"
    if host in {"x.com", "twitter.com"} or host.endswith((".x.com", ".twitter.com")):
        return "tweet"
    if host in {"reddit.com", "redd.it"} or host.endswith(".reddit.com"):
        return "reddit"
    if host in {"doi.org", "pubmed.ncbi.nlm.nih.gov", "dx.doi.org"}:
        return "publication"
    return "website"


def resolve_profile(request: AcquisitionRequest) -> str:
    if request.locator is not None:
        detected = url_profile(request.locator)
        profile = detected if request.profile == "auto" else request.profile
        if profile == "bookmark":
            return profile
        if profile != detected and detected != "website":
            raise UnsupportedProfile(f"URL requires the {detected} profile")
        if profile != "website" and profile != detected:
            raise UnsupportedProfile("profile does not accept a URL")
        return profile
    assert request.file is not None
    suffix = PurePath(request.file.name).suffix.lower()
    detected = FILE_PROFILES.get(suffix)
    if detected is None:
        raise UnsupportedProfile("unsupported file format")
    profile = detected if request.profile == "auto" else request.profile
    if profile != detected and not (
        profile == "book" and suffix == ".pdf"
        or profile in {"tweet-screenshot", "clipping"} and detected == "image"
    ):
        raise UnsupportedProfile("profile does not match the supplied file format")
    return profile


def validate_request(request: AcquisitionRequest) -> str:
    artifacts = (*request.evidence, *((request.file,) if request.file else ()))
    if any(len(a.data) > MAX_ARTIFACT_BYTES for a in artifacts) or sum(len(a.data) for a in artifacts) > MAX_PACKET_BYTES:
        raise CoreError("acquisition input exceeds byte budget")
    if len({(a.role, a.name) for a in artifacts}) != len(artifacts):
        raise ValueError("duplicate acquisition evidence role/name")
    profile = resolve_profile(request)
    if profile not in IMPLEMENTED:
        raise UnsupportedProfile(f"{profile} acquisition is not implemented yet")
    if profile == "tweet":
        live_status_id(request.locator)
    if request.vision_model is not None and profile not in MULTI_PROFILES:
        raise ValueError("hosted vision is only used for explicit semantic screenshot profiles")
    if profile in MULTI_PROFILES and not request.vision_model:
        raise CoreError("semantic screenshot processing requires explicit --vision-model provider/model")
    suffix = PurePath(request.file.name).suffix.lower() if request.file else ""
    if (request.preserve_layout or request.page_markers) and suffix != ".pdf":
        raise ValueError("PDF layout and page markers require a local PDF")
    if request.sections and suffix not in {".pdf", ".docx", ".epub", ".mobi", ".azw3"}:
        raise ValueError("derived sections require a structured local document")
    if request.file is not None:
        if request.file.role != "original":
            raise ValueError("supplied file must be an original artifact")
        suffix = PurePath(request.file.name).suffix.lower()
        if suffix not in FILE_MEDIA:
            raise UnsupportedProfile(f"{suffix} extraction is not implemented yet")
        if request.file.media_type != FILE_MEDIA[suffix]:
            raise ValueError("supplied media type does not match supported format")
        if profile == "image" or profile in MULTI_PROFILES:
            validate_image(request.file)
    return profile


def request_fingerprint(request: AcquisitionRequest, profile: str) -> str:
    return fingerprint({
        "processor": PROCESSOR_REVISION, "profile": profile,
        "locator": request.locator, "file": request.file.manifest() if request.file else None,
        "evidence": [a.manifest() for a in request.evidence], "tags": request.tags,
        "preserve_layout": request.preserve_layout, "page_markers": request.page_markers,
        "sections": request.sections, "vision_model": request.vision_model,
    })


def acquisition_cache_key(request: AcquisitionRequest, profile: str) -> str | None:
    """Reuse local exact inputs and native tweet status IDs unless reprocessed."""
    if profile == "tweet":
        sid = live_status_id(request.locator)
        return request_fingerprint(replace(request, locator=f"https://x.com/i/status/{sid}"), profile)
    if request.file is not None:
        if profile in MULTI_PROFILES or profile == "image":
            # Rename alone does not justify rerunning image OCR or paid vision.
            canonical_file = replace(request.file, name="image" + PurePath(request.file.name).suffix.lower())
            return request_fingerprint(replace(request, file=canonical_file), profile)
        return request_fingerprint(request, profile)
    return None


def produce(request: AcquisitionRequest) -> DocumentPacket | tuple[DocumentPacket, ...]:
    profile = validate_request(request)
    if profile in MULTI_PROFILES:
        return tuple(replace(p, metadata=replace(p.metadata, tags=request.tags), assets=(*p.assets, *request.evidence))
                     for p in screenshot(request, profile))
    if profile == "bookmark":
        assert request.locator is not None
        packet = bookmark(request.locator)
    elif profile == "website":
        packet = website(request)
    elif profile == "tweet":
        assert request.locator is not None
        packet = tweet(request.locator)
    else:
        assert request.file is not None
        if profile == "image":
            packet = image(request.file)
        elif profile == "subtitles":
            packet = subtitles(request.file)
        elif profile == "book":
            packet = structured_document(request.file, book=True, preserve_layout=request.preserve_layout,
                                         page_markers=request.page_markers, sections=request.sections)
        else:
            packet = document(request.file, preserve_layout=request.preserve_layout,
                              page_markers=request.page_markers, sections=request.sections)
    return replace(packet, metadata=replace(packet.metadata, tags=request.tags),
                   assets=(*packet.assets, *request.evidence))

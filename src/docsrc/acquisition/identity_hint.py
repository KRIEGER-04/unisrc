"""Pre-acquisition identity hints using the original profile/native ID functions.

Only identities known before retrieval are returned. The final packet identity
is independently checked at admission, including redirects and multi-output results.
"""
from __future__ import annotations

from docsrc.core.models import AcquisitionRequest, SourceIdentity
from .dispatch import resolve_profile
from .media_native import video_id
from .providers import publication_locator, reddit_id
from .tweet_identity import live_status_id
from .web import _without_fragment


def acquisition_identity(request: AcquisitionRequest) -> SourceIdentity | None:
    profile = resolve_profile(request)
    if request.file is not None:
        if profile not in {"tweet-screenshot","clipping"}:
            return SourceIdentity("file",request.file.digest)
        return None
    locator=request.locator
    if profile=="tweet":
        return SourceIdentity("tweet_status",live_status_id(locator))
    if profile=="youtube":
        return SourceIdentity("youtube_video",video_id(locator))
    if profile=="publication":
        namespace,identifier=publication_locator(locator)
        return SourceIdentity("pubmed" if namespace=="pmid" else namespace,identifier)
    if profile=="reddit":
        return SourceIdentity("reddit_post",reddit_id(locator))
    if profile=="bookmark":
        return SourceIdentity("bookmark",locator)
    if profile=="website":
        return SourceIdentity("web",_without_fragment(locator))
    return None

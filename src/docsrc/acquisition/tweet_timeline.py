"""Bounded FxTwitter v2 author discovery. No database or library writes here.

Only the requested author's own statuses are admitted. Retweets and unrelated
rows are excluded. Retain a canonical per-status provider record and page
digest as private observation evidence, not the entire out-of-window page.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
from typing import Callable
from urllib.parse import urlencode, urlsplit

from docsrc.core.models import AcquisitionRequest, Artifact, DocumentMetadata, SourceIdentity, fingerprint, sha256
from .tweet_fetch import live_http
from .network import ProviderResponseError
from .tweet_identity import live_status_id, live_node_id, live_date_fields, normalize_twitter_author_key

HOST = "api.fxtwitter.com"
MAX_PAGE_BYTES = 4*1024*1024
MAX_RECORD_BYTES = 1024*1024
MAX_CURSOR_BYTES = 4096
MAX_PAGE_SIZE = 100
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
RESERVED = {"home","explore","search","settings","messages","notifications","compose","intent","i","login","logout","signup","tos","privacy","share"}
Fetcher = Callable[[str,int,str],bytes]


def author_handle(url: str) -> str:
    if not isinstance(url,str) or not url.isascii() or re.search(r"[\s\\%]",url):
        raise ValueError("expected an X/Twitter author profile URL")
    parsed=urlsplit(url)
    if (parsed.scheme not in {"http","https"} or parsed.netloc.lower() not in
            {"x.com","twitter.com","www.x.com","www.twitter.com","mobile.twitter.com"}
            or parsed.query or parsed.fragment):
        raise ValueError("expected a plain X/Twitter author profile URL")
    handle=parsed.path.strip("/")
    if not HANDLE.fullmatch(handle) or handle.lower() in RESERVED:
        raise ValueError("expected an author profile, not a post or special page")
    return handle.lower()


def canonical_author(url: str) -> str:
    return "https://x.com/"+author_handle(url)


def is_author_url(url: str) -> bool:
    try:
        author_handle(url)
    except ValueError:
        return False
    return True


def timeline_options_requested(args: object) -> bool:
    """Defaults are supplied by author dispatch, not argparse, so explicitly
    supplied timeline options cannot be silently ignored on ordinary saves."""
    return (any(getattr(args,key,None) is not None for key in
                ("since","until","page_size","max_pages","cursor","media","image_max_mib","video_max_mib"))
            or any(bool(getattr(args,key,False)) for key in ("focal_only","include_replies")))


def cursor_value(value: object) -> str | None:
    if value is None or value=="":
        return None
    if (not isinstance(value,str) or len(value.encode())>MAX_CURSOR_BYTES
            or any(ord(c)<32 or ord(c)==127 for c in value)):
        raise ValueError("invalid timeline cursor")
    return value


def bound_date(value: str | None, *, default: datetime) -> datetime:
    if value is None:
        return default
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d",value):
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        instant=datetime.fromisoformat(value.replace("Z","+00:00"))
        if instant.utcoffset() is None:
            raise ValueError("timestamp requires a timezone")
        return instant.astimezone(timezone.utc)
    except (TypeError,ValueError,OverflowError) as exc:
        raise ValueError("expected UTC date or timezone-qualified ISO timestamp") from exc


def status_time(node: dict) -> datetime:
    _, iso=live_date_fields(node.get("created_at"),True)
    if iso is None:
        raise ValueError("timeline status has no verified creation time")
    return datetime.fromisoformat(iso).astimezone(timezone.utc)


def validate_status(node: object, *, expected_id: str | None=None) -> dict:
    if not isinstance(node,dict):
        raise ValueError("invalid timeline status")
    sid=live_node_id(node)
    if not sid or str(node.get("id"))!=sid or (expected_id is not None and expected_id!=sid):
        raise ValueError("invalid timeline status identity")
    if live_status_id(node.get("url"))!=sid:
        raise ValueError("timeline status URL does not match native ID")
    author=node.get("author")
    if not isinstance(author,dict) or not normalize_twitter_author_key(author.get("screen_name")):
        raise ValueError("missing timeline author identity")
    if not isinstance(node.get("text"),str):
        raise ValueError("missing timeline status text")
    status_time(node)
    return node


def _json(value: object) -> bytes:
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def _content(node: dict, depth: int=0) -> dict:
    """Only fields used by the shared renderer/identity, not mutable counters."""
    keys=("id","url","text","created_at","lang","media","community_note",
          "replying_to","replying_to_status")
    value={k:node[k] for k in keys if k in node}
    author=node.get("author") or {}
    value["author"]={k:author[k] for k in ("id","name","screen_name") if k in author}
    if isinstance(node.get("quote"),dict) and depth<12:
        value["quote"]=_content(node["quote"],depth+1)
    return value


@dataclass(frozen=True)
class TimelineItem:
    identity: SourceIdentity
    metadata: DocumentMetadata
    request: AcquisitionRequest
    revision: str
    published_at: datetime


@dataclass(frozen=True)
class TimelinePage:
    items: tuple[TimelineItem,...]
    next_cursor: str | None
    scanned: int
    skipped_other_author: int
    skipped_outside_window: int
    page_digest: str
    # Provider order is not guaranteed (e.g. pinned posts), so do not claim
    # complete history or stop solely because an old date appeared.


def fetch_page(author_url: str, *, begin: datetime, end: datetime,
               count: int=20, cursor: str | None=None, include_replies: bool=False, include_thread: bool=True,
               media: str="images", image_max_bytes: int=8*1024**2,
               video_max_bytes: int=25*1024**2, get: Fetcher | None=None,
               max_page_bytes: int=MAX_PAGE_BYTES, max_page_items: int=MAX_PAGE_SIZE) -> TimelinePage:
    handle=author_handle(author_url)
    if type(include_thread) is not bool or media not in {"none","images","videos","all"} or any(
            type(n) is not int or not 1<=n<=25*1024**2 for n in (image_max_bytes,video_max_bytes)):
        raise ValueError("invalid timeline media/thread options")
    if begin.utcoffset() is None or end.utcoffset() is None or begin>=end:
        raise ValueError("invalid timeline date interval")
    if type(count) is not int or not 1<=count<=MAX_PAGE_SIZE or type(include_replies) is not bool:
        raise ValueError("invalid timeline page options")
    if type(max_page_bytes) is not int or not 1<=max_page_bytes<=MAX_PAGE_BYTES:
        raise ValueError("invalid timeline page byte budget")
    if type(max_page_items) is not int or not count<=max_page_items<=MAX_PAGE_SIZE:
        raise ValueError("invalid timeline page item budget")
    cursor=cursor_value(cursor)
    params={"count":count}
    if include_replies:
        params["with_replies"]="true"
    if cursor:
        params["cursor"]=cursor
    # Do not send 'since': the provider's 204 shortcut is based on a single
    # page and may hide relevant results. Filter exact UTC bounds ourselves.
    endpoint=f"https://{HOST}/2/profile/{handle}/statuses?"+urlencode(params)
    raw=(get(endpoint,max_page_bytes,HOST) if get is not None else
         live_http(endpoint,limit=max_page_bytes))
    if not isinstance(raw,bytes) or not raw or len(raw)>max_page_bytes:
        raise ProviderResponseError("empty or oversized timeline response")
    try:
        response=json.loads(raw)
    except (UnicodeError,json.JSONDecodeError,RecursionError) as exc:
        raise ProviderResponseError("timeline response is not valid JSON") from exc
    if not isinstance(response,dict):
        raise ProviderResponseError("timeline response is not a JSON object")
    code=response.get("code")
    if code!=200:
        if type(code) is int and 100<=code<=599:
            raise ProviderResponseError(f"FxTwitter timeline API code {code}")
        raise ProviderResponseError("timeline response lacks a valid success code")
    results=response.get("results")
    if not isinstance(results,list):
        raise ProviderResponseError("timeline response lacks a results array")
    # FxTwitter forwards count to upstream GraphQL and flattens timeline
    # modules; its implementation does not slice the returned status array.
    # Treat count as a request hint, accept the complete bounded page, and
    # never truncate rows and advance past them.
    if len(results)>max_page_items:
        raise ProviderResponseError(f"timeline returned {len(results)} statuses; page item budget is {max_page_items}")
    pagination=response.get("cursor")
    if not isinstance(pagination,dict) or "bottom" not in pagination:
        raise ProviderResponseError("timeline response lacks a bottom cursor")
    try:
        bottom=cursor_value(pagination["bottom"])
    except ValueError as exc:
        raise ProviderResponseError("invalid timeline continuation cursor") from exc
    if bottom is not None and bottom==cursor:
        raise ProviderResponseError("timeline cursor did not advance")
    page_digest=sha256(raw)
    entries=[]
    other=outside=0
    seen=set()
    for ordinal,raw_node in enumerate(results,1):
        if not isinstance(raw_node,dict):
            raise ProviderResponseError(f"timeline row {ordinal} is not an object")
        if raw_node.get("type")=="tombstone":
            # Unavailable/deleted posts are not new content. A missing status
            # is never a deletion command.
            continue
        try:
            node=validate_status(raw_node)
        except (ValueError,TypeError,AttributeError,OverflowError) as exc:
            # validate_status errors have fixed local text, never provider data.
            detail=str(exc) if isinstance(exc,ValueError) and str(exc) in {
                "invalid timeline status identity","timeline status URL does not match native ID",
                "expected an X/Twitter status URL","missing timeline author identity",
                "missing timeline status text","timeline status has no verified creation time"
            } else "invalid status fields"
            raise ProviderResponseError(f"timeline row {ordinal}: {detail}") from exc
        sid=live_node_id(node)
        if sid in seen:
            raise ProviderResponseError("duplicate status ID within timeline page")
        seen.add(sid)
        author=node["author"]
        if normalize_twitter_author_key(author["screen_name"])!=handle:
            other+=1
            continue
        published=status_time(node)
        if not begin<=published<end:
            outside+=1
            continue
        content=_json(_content(node))
        evidence=_json(node)
        if len(content)>MAX_RECORD_BYTES or len(evidence)>MAX_RECORD_BYTES:
            raise ProviderResponseError(f"timeline row {ordinal} exceeds per-record byte budget")
        record=Artifact("tweet_record","timeline-content.json","application/json",content)
        observations=(Artifact("provider_record","timeline-status.json","application/json",evidence),
                      Artifact("provenance","timeline-page.json","application/json",
                               _json({"provider":"fxtwitter","author":handle,"page_sha256":page_digest})))
        url=f"https://x.com/{handle}/status/{sid}"
        # Stable semantic revision ignores engagement counters, policy choices
        # and page digest. Full parsed provider object remains private evidence.
        request=AcquisitionRequest(url,"tweet",evidence=(record,),observation_assets=observations,
            tweet_thread=include_thread,tweet_media=media,tweet_image_max_bytes=image_max_bytes,tweet_video_max_bytes=video_max_bytes)
        metadata=DocumentMetadata("Tweet by @"+handle,source_url=url,authors=("@"+handle,),
                                  published_at=published.isoformat())
        entries.append(TimelineItem(SourceIdentity("tweet_status",sid),metadata,request,record.digest,published))
    return TimelinePage(tuple(entries),bottom,len(results),other,outside,page_digest)

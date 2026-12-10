"""Named capture/research remote destinations and private exact capture retry outbox."""
from __future__ import annotations

from contextlib import contextmanager
import argparse
import base64
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from docsrc.acquisition.network import clean_url
from docsrc.core.collections import validate_collection_id
from docsrc.core.commands import Conflict, CoreError
from docsrc.core.filesystem import checked_dir, fsync_dir, read_regular
from docsrc.core.installation import normalized_root
from docsrc.core.metadata import parse_cli_tags
from docsrc.server.address import private_ipv4

MAX_STATE = 16 * 1024**2
MAX_REPLY = 256 * 1024
MAX_IMAGE = 8 * 1024**2
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
IDENTITY = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}")
HEX = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class RemoteError(CoreError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _name(value: str) -> str:
    if not NAME.fullmatch(value):
        raise ValueError("destination name must contain 1–64 letters, digits, underscores or hyphens")
    return value


def _origin(value: str, *, allow_lan: bool) -> str:
    if not isinstance(value, str) or not value.isascii() or re.search(r"[\s\\?#%@]", value):
        raise ValueError("expected a literal HTTP origin")
    u = urlsplit(value)
    if u.scheme != "http" or not u.hostname or u.path not in ("", "/") or u.username is not None:
        raise ValueError("expected an HTTP localhost or explicit private IPv4 origin")
    host = u.hostname
    if host not in ("localhost", "127.0.0.1") and not (allow_lan and private_ipv4(host)):
        raise ValueError("private LAN destination requires --allow-lan")
    port = u.port or 80
    if not 1 <= port <= 65535:
        raise ValueError("invalid destination port")
    canonical = "http://" + host + (f":{port}" if port != 80 else "")
    if value.rstrip("/") not in (canonical, canonical + ":80" if port == 80 else canonical):
        raise ValueError("use a canonical literal origin")
    return canonical


def _token(profile: dict) -> str | None:
    env = profile.get("token_env")
    if env is None:
        return None
    if not isinstance(env, str) or not ENV.fullmatch(env):
        raise CoreError("invalid credential environment variable")
    value = os.environ.get(env, "")
    if not TOKEN.fullmatch(value):
        raise CoreError(f"set the destination credential in environment variable {env}")
    return value


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _request(profile: dict, path: str, body: bytes | None = None, *, discovery: bool = False,
             expected_status: int | None = None, max_reply: int = MAX_REPLY) -> dict:
    origin = _origin(profile["origin"], allow_lan=profile["allow_lan"])
    parsed = urlsplit(origin)
    token = _token(profile)
    headers = {"Accept": "application/json", "X-Docsrc-Client": "1"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if not discovery:
        headers["X-Docsrc-Installation"] = profile["installation"]
        headers["X-Docsrc-Principal"] = profile["principal"]
        collection = validate_collection_id(profile["collection"])
        path = "/api/v2/collections/" + collection + path
    if body is not None:
        headers["Content-Type"] = "application/json"
    # Direct socket to a literal allowed endpoint. No proxy, cookies,
    # arbitrary redirects, user-supplied HTTP paths or token-bearing URLs.
    conn = http.client.HTTPConnection(
        "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname,
        parsed.port or 80, timeout=30)
    headers["Host"] = parsed.netloc
    try:
        conn.request("POST" if body is not None else "GET", path, body=body, headers=headers)
        response = conn.getresponse()
        if response.status != (expected_status if expected_status is not None else (202 if body is not None else 200)):
            raise RemoteError(f"remote HTTP {response.status}; inspect destination and pending request", response.status)
        if response.getheader("Content-Type", "").split(";")[0] != "application/json":
            raise RemoteError("unexpected remote response; outcome unconfirmed")
        raw = response.read(max_reply+1)
        if len(raw) > max_reply:
            raise RemoteError("remote response exceeds budget")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise RemoteError("invalid remote response; outcome unconfirmed") from exc
        if not isinstance(result, dict):
            raise RemoteError("invalid remote response")
        return result
    except (OSError, http.client.HTTPException) as exc:
        raise RemoteError("remote connection failed; no local fallback; outcome may be uncertain") from exc
    finally:
        conn.close()


def _discover(name: str, origin: str, collection: str | None, token_env: str | None,
              allow_lan: bool, *, read_only: bool = False) -> dict:
    profile = {"name": _name(name), "origin": _origin(origin, allow_lan=allow_lan),
               "allow_lan": allow_lan, "token_env": token_env}
    if read_only:
        if token_env is None:
            raise CoreError("research destinations require a collection-scoped reader token")
        profile["access"]="research"
        caps=_request(profile,"/api/v2/research/capabilities",discovery=True)
        if (caps.get("schema")!="DocsrcResearch/v1" or caps.get("read_only") is not True
                or not isinstance(caps.get("installation_id"),str) or not HEX.fullmatch(caps["installation_id"])
                or not isinstance(caps.get("principal_id"),str) or not re.fullmatch(r"reader-[0-9a-f]{32}",caps["principal_id"])):
            raise CoreError("destination requires a current read-only research credential")
        choices=caps.get("destinations")
        if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0],str):
            raise CoreError("reader credential must be scoped to one collection")
        granted=validate_collection_id(choices[0])
        if collection is not None and collection!=granted:
            raise CoreError("reader credential does not authorize the selected collection")
        return {**profile,"collection":granted,"installation":caps["installation_id"],"principal":caps["principal_id"]}
    caps = _request(profile, "/api/v2/capabilities", discovery=True)
    if (caps.get("schema") != "CaptureCapabilities/v2" or caps.get("capture_only") is not True
            or 2 not in caps.get("protocol_versions", [])
            or not isinstance(caps.get("installation_id"), str) or not HEX.fullmatch(caps["installation_id"])
            or not isinstance(caps.get("principal_id"), str) or not IDENTITY.fullmatch(caps["principal_id"])):
        raise CoreError("destination requires a current capture-only Docsrc service")
    if token_env is None and caps.get("authentication") != "trusted":
        raise CoreError("remote server has not enabled credential-free access")
    choices = caps.get("destinations")
    if not isinstance(choices, list) or not choices or len(choices) > 100 or not all(isinstance(c, str) for c in choices):
        raise CoreError("invalid remote collection capabilities")
    for c in choices:
        validate_collection_id(c)
    if collection is None and len(choices) == 1:
        collection = choices[0]
    if collection not in choices:
        raise CoreError("select an authorized remote collection: " + ", ".join(sorted(choices)))
    return {**profile, "collection": collection, "installation": caps["installation_id"],
            "principal": caps["principal_id"]}


@contextmanager
def _store(root: Path):
    root = normalized_root(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    checked_dir(root)
    st = root.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise CoreError("remote profiles require a private state directory")
    fd = os.open(root/"remote-clients.lock", os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise CoreError("invalid remote profile lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        path = root/"remote-clients.json"
        if os.path.lexists(path):
            st = path.lstat()
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise CoreError("remote profile store must be private")
            data = json.loads(read_regular(path, MAX_STATE))
        else:
            data = {"profiles": {}, "pending": None}
        if not isinstance(data, dict) or set(data) != {"profiles", "pending"} or not isinstance(data["profiles"], dict):
            raise CoreError("invalid remote profile store")
        def persist() -> None:
            encoded = _json(data)
            if len(encoded) > MAX_STATE:
                raise CoreError("remote profile/outbox budget exceeded")
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".remote-", dir=root)
            tmp = Path(tmp_name)
            try:
                with os.fdopen(tmp_fd, "wb") as file:
                    file.write(encoded)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(tmp, path)
                fsync_dir(root)
            finally:
                tmp.unlink(missing_ok=True)
        yield data, persist
    finally:
        os.close(fd)


def _uuid(value: str | None) -> str:
    if value is None:
        return str(uuid4())
    try:
        key = str(UUID(value))
    except (ValueError, TypeError) as exc:
        raise ValueError("remote request ID must be a UUID") from exc
    if key != value.lower():
        raise ValueError("remote request ID must be a canonical UUID")
    return key


def _receipt(profile: dict, key: str, value: dict) -> dict:
    if (value.get("schema") != "CaptureStatus/v2" or value.get("capture_id") != key
            or value.get("request_key") != key or value.get("destination") != profile["collection"]
            or not isinstance(value.get("items"), list) or len(value["items"]) != 1
            or not isinstance(value["items"][0], dict)):
        raise RemoteError("receipt does not bind the original destination/request")
    return value


def _submit_body(args: argparse.Namespace, profile: dict) -> tuple[str, str, bytes]:
    unsupported = ("tags_from_path", "reprocess", "resave_deleted", "preserve_layout",
                   "page_markers", "sections", "vision_model", "language", "transcription_model",
                   "continuous_context", "caption_file", "caption_kind", "record_file",
                   "transcript_file", "episode", "podcast_transcript", "youtube_audio_fallback", "download_model", "keep_failed", "root")
    from .acquisition.tweet_timeline import is_author_url, timeline_options_requested
    if any(getattr(args, option, None) for option in unsupported) or timeline_options_requested(args):
        raise CoreError("unsupported remote acquisition option; use the local CLI on the server")
    if len(args.inputs) != 1 or args.profile not in ("auto", "image"):
        raise CoreError("remote capture accepts one URL or one explicit JPEG/PNG image")
    key = _uuid(args.request_id)
    handling = "stage" if args.command == "stage" else "retain"
    value = args.inputs[0]
    if args.profile=="auto" and not args.bookmark and is_author_url(value):
        raise CoreError("remote author timeline acquisition is not supported; run doc add on the server")
    if args.profile == "image":
        if args.tag:
            raise CoreError("image capture does not support tags in the current contract")
        file = Path(value).expanduser()
        suffix = file.suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg"):
            raise CoreError("remote image capture accepts JPEG/PNG only")
        content = read_regular(file, MAX_IMAGE)
        body = {"capture_id": key, "requested_destination": profile["collection"],
                "sensitivity": "unknown", "filename": file.name,
                "media_type": "image/png" if suffix == ".png" else "image/jpeg",
                "content_base64": base64.b64encode(content).decode("ascii"),
                "handling_intent": handling, "profile": "image"}
        return key, "/images", _json(body)
    url = clean_url(value)
    tags = parse_cli_tags(args.tag)
    if len(tags) > 20 or any(not IDENTITY.fullmatch(t) for t in tags):
        raise CoreError("remote capture accepts at most 20 simple tags")
    body = {"schema_version": 2, "capture_id": key, "source_channel": "cli",
            "requested_destination": profile["collection"], "sensitivity": "unknown",
            "context": {"tags": tags},
            "items": [{"item_id": "1", "locator": url,
                       "capture_intent": "bookmark" if args.bookmark else "url_only",
                       "acquisition_policy": "none" if args.bookmark else "server_if_allowed",
                       "handling_intent": handling}]}
    return key, "/captures", _json(body)


def _research(args: argparse.Namespace, profile: dict) -> dict:
    from .server.research import MAX_REPLY_BYTES,MAX_TOKENS,SCHEMA
    if args.command not in {"search","get"}:
        raise CoreError("read-only destination supports search and get only")
    payload={"author":args.author,"tags":parse_cli_tags(args.tag),"kind":args.kind,
             "since":args.since,"until":args.until,"topics":args.topic,"query":args.query}
    if args.command=="search":
        payload.update(limit=args.limit,offset=args.offset)
        action="search"
    else:
        if args.checkpoint or args.new_since:
            raise CoreError("remote research exports cannot create or advance checkpoints")
        if args.output is not None:
            raise CoreError("remote get writes Markdown to stdout; redirect locally if needed")
        payload.update(tokens=args.tokens if args.tokens is not None else MAX_TOKENS,
                       timeline=args.timeline,raw=args.raw,no_citations=args.no_citations)
        action="export"
    result=_request(profile,"/research/"+action,_json(payload),expected_status=200,max_reply=MAX_REPLY_BYTES)
    if (result.get("schema")!=SCHEMA or result.get("installation_id")!=profile["installation"]
            or result.get("principal_id")!=profile["principal"] or result.get("collection")!=profile["collection"]
            or not isinstance(result.get("result"),dict)):
        raise RemoteError("research response does not match pinned destination")
    value=result["result"]
    if action=="export" and not isinstance(value.get("markdown"),str):
        raise RemoteError("invalid research export")
    return value


def execute_remote(args: argparse.Namespace) -> dict:
    with _store(args.installation) as (data, persist):
        profiles = data["profiles"]
        pending = data["pending"]
        if args.command == "destinations":
            if args.destination is not None:
                raise CoreError("destination management does not accept --destination")
            action = args.destination_action
            if action == "list":
                return {"items": [profiles[k] for k in sorted(profiles)],
                        "pending": {k: pending[k] for k in ("name","request_id")} if pending else None}
            name = _name(args.name)
            if pending and pending["name"] == name:
                raise Conflict("resolve pending capture before modifying its destination")
            if action == "remove":
                if name not in profiles:
                    raise CoreError("unknown destination")
                del profiles[name]
                persist()
                return {"removed": name}
            if len(profiles) >= 32 and name not in profiles:
                raise CoreError("destination profile limit reached")
            updated = _discover(name, args.origin, args.collection, args.token_env, args.allow_lan,
                                read_only=args.read_only)
            if name in profiles and profiles[name] != updated and not args.replace:
                raise Conflict("destination changed; use --replace after reconciling old requests")
            profiles[name] = updated
            persist()
            return updated
        name = _name(args.destination)
        profile = profiles.get(name)
        if profile is None:
            raise CoreError("unknown remote destination")
        if args.collection is not None and args.collection != profile["collection"]:
            raise Conflict("explicit collection differs from destination")
        if profile.get("access")=="research":
            return _research(args,profile)
        if args.command in {"search","get"}:
            raise CoreError("capture destination cannot read the library; connect a separate --read-only destination")
        if args.command == "capture-status":
            key = _uuid(args.capture_id)
            return _receipt(profile, key, _request(profile, "/captures/by-request/"+key))
        if args.command == "discard-remote":
            if not pending or pending["name"] != name or _uuid(args.confirm) != pending["request_id"]:
                raise Conflict("discard confirmation does not match pending capture")
            data["pending"] = None
            persist()
            return {"discarded_local_request": args.confirm}
        if args.command == "retry-remote":
            if not pending or pending["name"] != name or pending["profile"] != profile:
                raise Conflict("no pending capture bound to this destination")
            key, path, body = pending["request_id"], pending["path"], pending["body"].encode("utf-8")
            try:
                receipt = _receipt(profile, key, _request(profile, "/captures/by-request/"+key))
            except RemoteError as exc:
                if exc.status != 404:
                    raise
                receipt = None
            if receipt is not None and receipt["items"][0].get("processing_state") in {"registered","needs_review","dismissed"}:
                data["pending"] = None
                persist()
                return receipt
        elif args.command in ("add", "stage"):
            if pending:
                raise Conflict("resolve pending remote capture with retry-remote or discard-remote first")
            key, path, body = _submit_body(args, profile)
            data["pending"] = {"name": name, "request_id": key, "profile": profile,
                               "path": path, "body": body.decode("utf-8")}
            persist()
        else:
            raise CoreError("remote destination supports add/stage, capture-status and explicit retry/discard only")
        if path not in ("/captures", "/images"):
            raise CoreError("invalid pending route")
        result = _receipt(profile, key, _request(profile, path, body))
        data["pending"] = None
        persist()
        return result

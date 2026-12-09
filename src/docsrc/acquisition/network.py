"""Bounded public-origin retrieval shared by acquisition and connectors."""
from __future__ import annotations

from contextlib import nullcontext
from http.client import HTTPConnection, HTTPSConnection
import ipaddress
from ipaddress import ip_address
import re
import socket
import ssl
import time
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from urllib.error import HTTPError

PRIVATE_URL_PARAMETERS = frozenset({
    "accesskey", "apikey", "auth", "authorization", "code", "credential", "key", "password",
    "passwd", "secret", "session", "sessionid", "sig", "signature", "token",
})


def clean_url(value: str) -> str:
    if len(value) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("invalid reference URL")
    url = urlsplit(value)
    if url.scheme.lower() not in {"https", "http"} or not url.hostname or url.username is not None:
        raise ValueError("expected a public HTTP(S) reference URL")
    for component in (url.query, url.fragment):
        for field in re.split(r"[?&;]", component):
            name, separator, _ = field.partition("=")
            if separator:
                key = re.sub(r"[^a-z0-9]", "", unquote_plus(name).lower())
                if key in PRIVATE_URL_PARAMETERS or key.endswith(("token", "signature", "credential", "secret")):
                    raise ValueError("credential-bearing URL parameters are not accepted")
    host = url.hostname.lower().rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith((".local", ".localhost", ".internal")):
            raise ValueError("internal reference URL")
        host = host.encode("idna").decode("ascii")
        if not all(label and label.replace("-", "").isalnum() for label in host.split(".")):
            raise ValueError("invalid reference hostname")
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("internal reference URL")
        if address.version == 6:
            host = f"[{host}]"
    port = url.port
    if port is not None and (url.scheme.lower(), port) not in {("https", 443), ("http", 80)}:
        host += f":{port}"
    return urlunsplit((url.scheme.lower(), host, url.path or "/", url.query, url.fragment))


class UnsupportedMedia(ValueError):
    pass


class Redirect(ValueError):
    def __init__(self, location):
        super().__init__("public page redirected")
        self.location = location


def public_addresses(host: str) -> tuple:
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not answers or any(
        not ip_address(row[4][0]).is_global or ip_address(row[4][0]).is_multicast
        for row in answers
    ):
        raise ValueError("non-public connector address")
    return answers[0]


def fetch(url: str, limit: int, allowed_host: str, *, content_type: str | tuple[str, ...] | None = None,
          allow_redirects: bool = False, http_errors: bool = False) -> bytes | tuple[str, bytes]:
    if limit <= 0:
        raise ValueError("invalid response limit")
    target = urlsplit(url)
    plain_http = target.scheme == "http" and isinstance(content_type, tuple)
    if (
        (target.scheme != "https" and not plain_http)
        or target.hostname != allowed_host
        or target.username is not None
        or target.password is not None
        or target.port not in (None, 80 if plain_http else 443)
        or target.fragment
    ):
        raise ValueError("connector origin not allowed")
    family, kind, protocol, _, addr = public_addresses(allowed_host)
    with socket.socket(family, kind, protocol) as sock:
        sock.settimeout(8)
        sock.connect((addr[0], 80, *addr[2:]) if plain_http else addr)
        transport = nullcontext(sock) if plain_http else ssl.create_default_context().wrap_socket(sock, server_hostname=allowed_host)
        with transport as secured:
            conn = (HTTPConnection if plain_http else HTTPSConnection)(allowed_host, timeout=8)
            conn.sock = secured
            try:
                conn.request(
                    "GET",
                    (target.path or "/") + ("?" + target.query if target.query else ""),
                    headers={
                        "Accept-Encoding": "identity",
                        "User-Agent": "Docsrc/0.1",
                    },
                )
                res = conn.getresponse()
                if (allow_redirects or isinstance(content_type, tuple)) and res.status in {301, 302, 303, 307, 308}:
                    location = res.getheader("Location")
                    if location:
                        raise Redirect(location)
                if http_errors and res.status != 200:
                    raise HTTPError(url, res.status, "provider HTTP error", res.headers, None)
                if (
                    res.status != 200
                    or res.getheader("Content-Encoding", "identity").lower()
                    != "identity"
                ):
                    raise ValueError("connector unavailable or redirect denied")
                media = (
                    res.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                )
                typed = isinstance(content_type, tuple)
                allowed = content_type if typed else (content_type,)
                if content_type and media not in allowed:
                    raise UnsupportedMedia("unsupported provider media type")
                declared = res.getheader("Content-Length")
                if declared is not None and (
                    not declared.isdecimal() or int(declared) > limit
                ):
                    raise ValueError("invalid or excessive provider response length")
                result = bytearray()
                until = time.monotonic() + 15
                while len(result) <= limit:
                    if time.monotonic() > until:
                        raise TimeoutError("connector deadline")
                    part = res.read1(min(16384, limit + 1 - len(result)))
                    if not part:
                        if declared is not None and len(result) != int(declared):
                            raise ValueError("incomplete provider response")
                        return (media, bytes(result)) if typed else bytes(result)
                    result.extend(part)
                raise ValueError("provider response exceeds limit")
            finally:
                conn.close()



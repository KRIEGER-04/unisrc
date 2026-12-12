"""Owner-managed opaque credentials and bounded, process-local browser sessions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re
import secrets
import sqlite3
import time
from threading import RLock
from uuid import uuid4

from docsrc.core.commands import Actor, CoreError
from docsrc.core.collections import local_installation_actor, select_collection, require_collection_writable

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_SECONDS = 24 * 60 * 60  # Renewable owner session; no persisted bearer token.
MAX_SESSIONS = 128
TRUSTED_OWNER = "trusted-owner"
TRUSTED_CAPTURE = "trusted-capture"


class AuthenticationError(CoreError):
    pass


class AuthorizationError(CoreError):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Principal:
    credential_id: str
    role: str
    actor: Actor


class Credentials:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def create(self, role: str, label: str, *, collection: str | None = None,
               rebind_principal: str | None = None) -> dict:
        if role not in {"owner","capture","reader"} or not isinstance(label,str) or not label.strip() or len(label.encode())>120 or any(ord(c)<32 or ord(c)==127 for c in label):
            raise ValueError("invalid credential role or label")
        if role in {"capture","reader"}:
            collection=select_collection(local_installation_actor(self.db).collections,collection)
        elif collection is not None:
            raise ValueError("owner credential is installation-wide")
        id = uuid4().hex
        if rebind_principal is not None:
            if role != "capture" or not isinstance(rebind_principal,str) or not re.fullmatch(r"capture-[0-9a-f]{32}",rebind_principal):
                raise ValueError("rebind requires a historical capture principal")
            require_collection_writable(self.db,collection)
            if not self.db.execute("SELECT 1 FROM collection_lineage WHERE collection=?",(collection,)).fetchone():
                raise CoreError("principal rebinding requires an activated imported collection")
            if not self.db.execute("SELECT 1 FROM capture_requests WHERE collection=? AND actor=?",
                                   (collection,rebind_principal)).fetchone():
                raise CoreError("unknown historical capture principal")
            id=rebind_principal.removeprefix("capture-")
            if self.db.execute("SELECT 1 FROM service_credentials WHERE id=?",(id,)).fetchone():
                raise CoreError("capture principal already has a local credential")
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("INSERT INTO service_credentials (id,role,label,token_digest,created_at,collection) VALUES (?,?,?,?,?,?)",
                            (id,role,label,_digest(token),_now(),collection))
        # The plaintext is returned exactly once, only on the trusted CLI.
        return {"credential_id":id,"role":role,"label":label,"collection":collection,"token":token}

    def list(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT id AS credential_id,role,label,collection,created_at,revoked_at FROM service_credentials ORDER BY created_at,id")]

    def revoke(self, credential_id: str) -> dict:
        with self.db:
            changed=self.db.execute("UPDATE service_credentials SET revoked_at=coalesce(revoked_at,?) WHERE id=?",
                                    (_now(),credential_id)).rowcount
        if not changed:
            raise CoreError("unknown service credential")
        return {"credential_id":credential_id,"status":"revoked"}

    def _principal(self, row) -> Principal:
        # Owners represent the same local operator as offline CLI. Each
        # capture credential is a separate restricted request principal.
        if row["role"]=="owner":
            actor=local_installation_actor(self.db)
        else:
            capture=row["role"]=="capture"
            actor=Actor(row["role"]+"-"+row["id"],frozenset({row["collection"]}),
                        can_save=capture,can_stage=capture)
        return Principal(row["id"],row["role"],actor)

    def trusted_owner(self) -> Principal:
        return Principal(TRUSTED_OWNER,"owner",local_installation_actor(self.db))

    def trusted_capture(self) -> Principal:
        # Intentionally shared by all trusted peers. Scope is still enforced
        # by the collection carried in the URL or capture envelope.
        collections=local_installation_actor(self.db).collections
        return Principal(TRUSTED_CAPTURE,"capture",Actor(
            TRUSTED_CAPTURE,collections,can_save=True,can_stage=True))

    def authenticate(self, token: str) -> Principal:
        if not isinstance(token,str) or not TOKEN.fullmatch(token):
            raise AuthenticationError("credential required")
        row=self.db.execute("SELECT * FROM service_credentials WHERE token_digest=? AND revoked_at IS NULL",
                            (_digest(token),)).fetchone()
        if row is None:
            raise AuthenticationError("credential rejected")
        return self._principal(row)

    def active(self, credential_id: str) -> Principal:
        row=self.db.execute("SELECT * FROM service_credentials WHERE id=? AND revoked_at IS NULL",
                            (credential_id,)).fetchone()
        if row is None:
            raise AuthenticationError("session credential revoked")
        return self._principal(row)


@dataclass(frozen=True)
class Session:
    credential_id: str
    csrf: str
    expires: float


class Sessions:
    def __init__(self, credentials: Credentials, *, trusted: bool=False):
        self.credentials = credentials
        self.trusted = trusted
        self.sessions: dict[str,Session] = {}
        self._lock=RLock()

    def start(self, principal: Principal, *, replace_token: str="") -> tuple[str,Session]:
        if principal.role!="owner":
            raise AuthorizationError("dashboard requires an owner credential")
        now=time.monotonic()
        with self._lock:
            self.sessions={k:v for k,v in self.sessions.items() if v.expires>now}
            # Replace the prior cookie atomically, including at capacity.
            # The new principal was explicitly authenticated by the caller.
            if TOKEN.fullmatch(replace_token):
                self.sessions.pop(_digest(replace_token),None)
            if len(self.sessions)>=MAX_SESSIONS:
                raise CoreError("session capacity exceeded")
            token=secrets.token_urlsafe(32)
            session=Session(principal.credential_id,secrets.token_urlsafe(32),now+SESSION_SECONDS)
            self.sessions[_digest(token)]=session
        return token,session

    def authenticate(self, token: str, *, credentials: Credentials | None=None,
                     renew: bool=False) -> tuple[Principal,Session]:
        if not TOKEN.fullmatch(token):
            raise AuthenticationError("session required")
        key=_digest(token)
        with self._lock:
            session=self.sessions.get(key)
            if session is None or session.expires<=time.monotonic():
                self.sessions.pop(key,None)
                raise AuthenticationError("session expired")
        # A reader uses credentials bound to its own WAL snapshot. Never
        # access the writer's sqlite3 connection from a request thread.
        credentials=credentials or self.credentials
        try:
            if session.credential_id == TRUSTED_OWNER:
                if not self.trusted:
                    raise AuthenticationError("trusted access disabled")
                principal=credentials.trusted_owner()
            else:
                principal=credentials.active(session.credential_id)
        except AuthenticationError:
            self.logout(token)
            raise
        with self._lock:
            # A concurrent logout or replacement must not resurrect a
            # session after its credential was checked. Keep the same CSRF
            # and cookie identity when extending a still-authorized session.
            current=self.sessions.get(key)
            now=time.monotonic()
            if current is None or current.expires<=now:
                self.sessions.pop(key,None)
                raise AuthenticationError("session expired")
            if renew:
                current=Session(current.credential_id,current.csrf,now+SESSION_SECONDS)
                self.sessions[key]=current
        return principal,current

    def logout(self, token: str) -> None:
        if TOKEN.fullmatch(token):
            with self._lock:
                self.sessions.pop(_digest(token),None)

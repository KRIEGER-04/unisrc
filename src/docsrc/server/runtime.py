"""One foreground local service holds the installation lock for its lifetime."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import selectors
import shutil
import signal
import sqlite3
import time
from uuid import uuid4

from docsrc.core.commands import CoreError
from docsrc.acquisition.model_download import model_download_consent
from docsrc.core.collections import local_installation_actor
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.filesystem import fsync_dir,write_new
from docsrc.core.installation import open_installation, require_migration_ready
from docsrc.core.library import Library
from .auth import Credentials,Sessions
from .local import DESCRIPTOR,SOCKET,LocalServer,private_file
from .http import HttpServer
from .address import listener_address


@dataclass
class Application:
    library: Library
    credentials: Credentials
    sessions: Sessions
    service_id: str
    nonce: str
    authentication: str


def serve(state: Path,port: int=8765, *, lan: str | None=None, authentication: str | None=None,
          auto_download_models: bool = True) -> None:
    bind=listener_address(lan)
    authentication=authentication or ("required" if lan is not None else "trusted")
    if authentication not in {"trusted","required"}:
        raise ValueError("invalid authentication mode")
    if not 0<=port<=65535:
        raise ValueError("invalid service port")
    # Service-side provisioning is authorized by the service operator, only
    # when an explicit transcription acquisition actually needs the model.
    # Avoid downloading weights on an unsupported/unconfigured backend.
    def approve_model() -> bool:
        return auto_download_models and shutil.which("mlx_whisper") is not None

    with model_download_consent(approve_model), open_installation(state) as (installation,db):
        require_migration_ready(installation)
        lib=Library(installation,db)
        # Only explicitly enabled connectors are due. No new provider work
        # occurs merely because an installation exists.
        scheduler=Scheduler(lib)
        credentials=Credentials(db)
        app=Application(lib,credentials,Sessions(credentials,trusted=authentication=="trusted"),
                        uuid4().hex,secrets.token_urlsafe(32),authentication)
        descriptor=installation.state/DESCRIPTOR
        socket_path=installation.state/SOCKET
        for path,is_socket in ((descriptor,False),(socket_path,True)):
            if os.path.lexists(path):
                private_file(path,socket_file=is_socket)
                path.unlink()
                fsync_dir(path.parent)
        # The operating-system writer lock proves no old service is active.
        http=None
        local=None
        published=False
        stop=False
        def shutdown(signum,frame):
            nonlocal stop
            stop=True
        previous={sig:signal.signal(sig,shutdown) for sig in (signal.SIGTERM,signal.SIGINT)}
        try:
            http=HttpServer((bind,port),app)
            local=LocalServer(socket_path,app)
            info={"protocol":1,"service_id":app.service_id,"installation_id":installation.id,
                  "http_origin":http.origin,"socket":SOCKET,"nonce":app.nonce}
            write_new(descriptor,json.dumps(info,sort_keys=True).encode())
            published=True
            if lan is not None:
                print("WARNING: LAN HTTP is unencrypted; use only a trusted private network. Do not forward this port.",flush=True)
            if lan is not None and authentication=="trusted":
                print("WARNING: authentication disabled; every reachable private-network peer is trusted with full library and owner access.",flush=True)
            print("Docsrc service: "+http.origin+" (authentication: "+authentication+")",flush=True)
            with selectors.DefaultSelector() as selector:
                selector.register(http,selectors.EVENT_READ)
                selector.register(local,selectors.EVENT_READ)
                next_poll=0.0
                while not stop:
                    # Synchronous handlers use the exact same SQLite
                    # connection and writer authority. There is no second
                    # application process, worker queue or parallel writer.
                    for key,_ in selector.select(0.25):
                        if stop:
                            break
                        key.fileobj.handle_request()
                    if not stop and time.monotonic()>=next_poll:
                        try:
                            scheduler.run_due(local_installation_actor(db),limit=1)
                        except (CoreError,OSError,ValueError,sqlite3.Error):
                            # A core recovery or lease conflict must not kill
                            # the local service; operation state stays visible.
                            pass
                        next_poll=time.monotonic()+1
        finally:
            if http is not None:
                http.server_close()
            if local is not None:
                local.server_close()
                private_file(socket_path,socket_file=True)
                socket_path.unlink()
            if published:
                private_file(descriptor)
                descriptor.unlink()
            fsync_dir(installation.state)
            for sig,handler in previous.items():
                signal.signal(sig,handler)

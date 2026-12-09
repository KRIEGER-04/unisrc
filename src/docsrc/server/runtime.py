"""One foreground local service holds the installation lock for its lifetime."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import selectors
import signal
from uuid import uuid4

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import fsync_dir,write_new
from docsrc.core.installation import open_installation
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


def serve(state: Path,port: int=8765, *, lan: str | None=None) -> None:
    bind=listener_address(lan)
    if not 0<=port<=65535:
        raise ValueError("invalid service port")
    with open_installation(state) as (installation,db):
        lib=Library(installation,db)
        # No automatic acquisition/provider calls on startup. Incomplete
        # core work remains visible and recoverable via ordinary commands.
        credentials=Credentials(db)
        app=Application(lib,credentials,Sessions(credentials),uuid4().hex,secrets.token_urlsafe(32))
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
            print("Docsrc service: "+http.origin,flush=True)
            with selectors.DefaultSelector() as selector:
                selector.register(http,selectors.EVENT_READ)
                selector.register(local,selectors.EVENT_READ)
                while not stop:
                    # Synchronous handlers use the exact same SQLite
                    # connection and writer authority. There is no second
                    # application process, worker queue or parallel writer.
                    for key,_ in selector.select(0.25):
                        if stop:
                            break
                        key.fileobj.handle_request()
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

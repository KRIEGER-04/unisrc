"""System trust is an explicit verified context, never an insecure fallback."""
from __future__ import annotations

import os
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import truststore

from docsrc.acquisition.tls import tls_context


class TLSContextTest(unittest.TestCase):
    def test_default_uses_os_trust_and_verifies_hostname(self):
        original = ssl.SSLContext
        with patch.dict(os.environ, {"SSL_CERT_FILE": "", "SSL_CERT_DIR": ""}):
            context = tls_context()
        self.assertIsInstance(context, truststore.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertIs(ssl.SSLContext, original)

    def test_explicit_ca_configuration(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": "/private/custom-ca.pem",
                                     "SSL_CERT_DIR": "/private/ca-dir"}), \
                patch("docsrc.acquisition.tls.truststore.SSLContext") as constructor:
            context = tls_context()
            constructor.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations.assert_called_once_with(
                cafile="/private/custom-ca.pem", capath="/private/ca-dir")

    def test_real_tls_rejects_untrusted_certificate_and_wrong_hostname(self):
        # Exercise truststore's real platform verification (including macOS
        # Security.framework). No external provider or trust-store mutation.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ca, ca_key = root/"ca.pem", root/"ca.key"
            key, csr, cert = root/"leaf.key", root/"leaf.csr", root/"leaf.pem"
            config = root/"openssl.cnf"
            config.write_text(
                "[req]\nprompt=no\ndistinguished_name=dn\n"
                "[dn]\nCN=Docsrc Test CA\n"
                "[ca]\nbasicConstraints=critical,CA:TRUE\n"
                "keyUsage=critical,keyCertSign,cRLSign\n"
                "subjectKeyIdentifier=hash\n"
                "[leaf]\nbasicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n"
            )
            def openssl(*args):
                subprocess.run(["openssl", *map(str,args)], check=True,
                               capture_output=True, timeout=20)
            openssl("req","-x509","-newkey","rsa:2048","-nodes","-sha256",
                    "-days","2","-config",config,"-extensions","ca","-keyout",ca_key,"-out",ca)
            openssl("req","-new","-newkey","rsa:2048","-nodes","-subj","/CN=localhost",
                    "-config",config,"-keyout",key,"-out",csr)
            openssl("x509","-req","-in",csr,"-CA",ca,"-CAkey",ca_key,"-CAcreateserial",
                    "-days","2","-sha256","-extfile",config,"-extensions","leaf","-out",cert)
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(cert,key)

            def exchange(context, hostname, valid):
                client, peer = socket.socketpair()
                client.settimeout(10)
                peer.settimeout(10)
                failures=[]
                def serve():
                    try:
                        with peer:
                            with server.wrap_socket(peer,server_side=True) as channel:
                                channel.sendall(b"ok")
                    except OSError as error:
                        failures.append(error)
                thread=threading.Thread(target=serve,daemon=True)
                thread.start()
                try:
                    with client:
                        if valid:
                            with context.wrap_socket(client,server_hostname=hostname) as channel:
                                self.assertEqual(channel.recv(2),b"ok")
                        else:
                            with self.assertRaises(ssl.SSLError):
                                context.wrap_socket(client,server_hostname=hostname)
                finally:
                    thread.join(12)
                self.assertFalse(thread.is_alive())
                if valid:
                    self.assertEqual(failures,[])

            with patch.dict(os.environ,{"SSL_CERT_FILE":"","SSL_CERT_DIR":""}):
                exchange(tls_context(),"localhost",False)
            with patch.dict(os.environ,{"SSL_CERT_FILE":str(ca),"SSL_CERT_DIR":""}):
                exchange(tls_context(),"localhost",True)
                exchange(tls_context(),"wrong.example",False)

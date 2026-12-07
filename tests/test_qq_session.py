import asyncio
import base64
import hashlib
import shutil
import socket
import ssl
import subprocess
import threading

import aiohttp
import pytest
from aiohttp.connector import NEEDS_CLEANUP_CLOSED

from sender.qq_gateway import qq_client_session


@pytest.mark.skipif(not NEEDS_CLEANUP_CLOSED, reason="regression for older asyncio TLS shutdown")
async def test_session_releases_closed_websocket_with_stalled_tls_peer(tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl CLI is required to generate a local test certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-keyout", key, "-out", cert],
        check=True, capture_output=True, timeout=10,
    )
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(cert, key)
    client_ssl = ssl.create_default_context(cafile=str(cert))
    client_ssl.check_hostname = False  # Trust only the temporary local test certificate.
    release_peer = threading.Event()

    def peer(listener):
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(3)
            with server_ssl.wrap_socket(conn, server_side=True) as tls, tls.makefile("rb") as request:
                headers = {}
                assert request.readline().startswith(b"GET / HTTP/1.1")
                while (line := request.readline()) not in (b"\r\n", b""):
                    name, value = line.split(b":", 1)
                    headers[name.lower()] = value.strip()
                material = headers[b"sec-websocket-key"] + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                accept = base64.b64encode(hashlib.sha1(material, usedforsecurity=False).digest())
                tls.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
                # Acknowledge the WebSocket close, but never read a TLS close_notify.
                first, second = request.read(2)
                assert first == 0x88 and second & 0x80
                request.read(4 + (second & 0x7f))
                tls.sendall(b"\x88\x02\x03\xe8")
                assert release_peer.wait(5)

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(3)
        serving = asyncio.create_task(asyncio.to_thread(peer, listener))
        try:
            url = f"wss://127.0.0.1:{listener.getsockname()[1]}"
            async with asyncio.timeout(3), qq_client_session() as session:
                async with session.ws_connect(url, ssl=client_ssl, timeout=aiohttp.ClientWSTimeout(ws_close=1)) as ws:
                    transport_socket = ws.get_extra_info("socket")
                    assert transport_socket.fileno() >= 0
                assert ws.close_code == 1000
            assert transport_socket.fileno() == -1
        finally:
            release_peer.set()
            await serving

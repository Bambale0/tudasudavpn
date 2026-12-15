"""Unprivileged loopback integration using a real, independently verified Xray binary."""

import json
import os
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from tudasudavpn.node_state import NodeState
from tudasudavpn.vpn import Credential
from tudasudavpn.xray import XrayBackend

MARKER = b"tudasudavpn-loopback-origin"


@pytest.fixture
def binary():
    value = os.environ.get("XRAY_TEST_BINARY")
    if not value:
        if os.environ.get("CI") == "true":
            pytest.fail("XRAY_TEST_BINARY must be configured in CI")
        pytest.skip("Set XRAY_TEST_BINARY to a verified Xray binary")
    path = Path(value).resolve()
    assert path.is_file() and os.access(path, os.X_OK)
    return str(path)


@pytest.fixture
def origin():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(MARKER)))
            self.end_headers()
            self.wfile.write(MARKER)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, hits
        finally:
            server.shutdown()
            thread.join(timeout=5)


def reserve_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def wait_port(process, port):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail("Xray exited before opening its loopback listener")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    pytest.fail("Xray did not open its loopback listener")


@contextmanager
def run_xray(binary, config, path, ports):
    path.write_text(json.dumps(config), encoding="utf-8")
    path.chmod(0o600)
    # Logs can contain generated credentials, so do not upload them from CI.
    with subprocess.Popen(
        [binary, "run", "-config", str(path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            for port in ports:
                wait_port(process, port)
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def tls_material(directory):
    certificate = directory / "cert.pem"
    key = directory / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", str(key), "-out", str(certificate),
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15,
    )
    key.chmod(0o600)
    return certificate, key


def server_config(api_port, vpn_port, certificate, key, origin_port):
    return {
        "log": {"loglevel": "none"},
        "api": {
            "tag": "api", "listen": f"127.0.0.1:{api_port}",
            "services": ["HandlerService"],
        },
        "inbounds": [{
            "tag": "managed", "listen": "127.0.0.1", "port": vpn_port,
            "protocol": "vless",
            "settings": {"decryption": "none", "clients": []},
            "streamSettings": {
                "network": "tcp", "security": "tls",
                "tlsSettings": {"certificates": [{
                    "certificateFile": str(certificate), "keyFile": str(key),
                }]},
            },
        }],
        # Xray v26.11.9 blocks private destinations for VLESS by default.
        # This isolated fixture permits only the ephemeral HTTP origin, not
        # other loopback endpoints or public destinations.
        "outbounds": [{
            "tag": "direct", "protocol": "freedom",
            "settings": {"finalRules": [
                {"action": "allow", "network": "tcp", "ip": ["127.0.0.1/32"],
                 "port": origin_port},
                {"action": "block", "network": "tcp,udp"},
            ]},
        }],
    }


def client_config(vpn_port, proxy_port, credential, certificate):
    return {
        "log": {"loglevel": "none"},
        "inbounds": [{
            "listen": "127.0.0.1", "port": proxy_port, "protocol": "http",
        }],
        "outbounds": [{
            "protocol": "vless",
            "settings": {"vnext": [{
                "address": "127.0.0.1", "port": vpn_port,
                "users": [{
                    "id": str(credential.secret), "encryption": "none",
                    "flow": "xtls-rprx-vision",
                }],
            }]},
            "streamSettings": {
                "network": "tcp", "security": "tls",
                "tlsSettings": {
                    "serverName": "localhost", "disableSystemRoot": True,
                    "certificates": [{
                        "certificateFile": str(certificate), "usage": "verify",
                    }],
                },
            },
        }],
    }


def request(proxy_port, origin_port):
    # A new client and connection for every probe; existing sessions are a separate test.
    with httpx.Client(
        proxy=f"http://127.0.0.1:{proxy_port}", trust_env=False, timeout=5,
    ) as client:
        return client.get(f"http://127.0.0.1:{origin_port}/probe")


def assert_allowed(proxy_port, origin_port):
    response = request(proxy_port, origin_port)
    assert response.status_code == 200 and response.content == MARKER


def assert_denied(proxy_port, origin_port, hits):
    previous = len(hits)
    try:
        response = request(proxy_port, origin_port)
    except httpx.RequestError:
        pass
    else:
        assert response.status_code != 200 or response.content != MARKER
    assert len(hits) == previous


def test_real_xray_provision_restart_revoke_and_expire(binary, origin, tmp_path):
    api_port, vpn_port, proxy_port = reserve_ports(3)
    origin_port, hits = origin
    cert, key = tls_material(tmp_path)
    credential = Credential(uuid4(), uuid4(), int(time.time()) + 600)
    state_path = tmp_path / "state.db"
    state = NodeState(state_path)
    backend = XrayBackend(binary, api_port, "managed")
    server = server_config(api_port, vpn_port, cert, key, origin_port)
    client = client_config(vpn_port, proxy_port, credential, cert)
    server_path = tmp_path / "server.json"
    with run_xray(binary, client, tmp_path / "client.json", [proxy_port]):
        with run_xray(binary, server, server_path, [api_port, vpn_port]):
            assert backend.list_users() == {}
            assert_denied(proxy_port, origin_port, hits)
            assert state.save(1, (credential,))
            assert state.apply(backend) == 1
            assert state.apply(backend) == 1
            assert backend.list_users() == {credential.email: credential.secret}
            assert_allowed(proxy_port, origin_port)

        # The real Xray process starts with an empty inbound; reconstruct durable state.
        with run_xray(binary, server, server_path, [api_port, vpn_port]):
            assert backend.list_users() == {}
            state = NodeState(state_path)
            assert state.apply(backend) == 1
            assert_allowed(proxy_port, origin_port)
            assert state.save(2, ())
            assert state.apply(backend) == 2
            assert backend.list_users() == {}
            assert_denied(proxy_port, origin_port, hits)

            assert state.save(3, (credential,))
            assert state.apply(backend) == 3
            assert_allowed(proxy_port, origin_port)
            with patch("tudasudavpn.node_state.time.time", return_value=credential.expires_at):
                assert state.apply(backend) == 3
            assert backend.list_users() == {}
            assert_denied(proxy_port, origin_port, hits)

"""Regression tests for SSH dynamic forwarding (`protocol='ssh'`) proxy support."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import threading

import asyncssh
from fastapi.testclient import TestClient
import httpx
import pytest

from moltskin import standalone
from moltskin.services.core import db, main, proxy_bridge, proxy_checker, proxy_parser, secret_store
from moltskin.services.core.db import migrations
from moltskin.services.core.security import get_token
from moltskin.services.core.ssh_tunnel import validate_ssh_private_key


@pytest.fixture
def api_client(data_dir):
    with TestClient(main.app) as client:
        client.headers["Authorization"] = f"Bearer {get_token()}"
        yield client


class _LoopbackSshServer:
    """In-process asyncssh server supporting password + Ed25519 key auth and direct-tcpip."""

    def __init__(
        self,
        *,
        expected_user: str = "tunneluser",
        expected_password: str | None = "tunnelpass",
        authorized_pubkeys: list[str] | None = None,
        allow_forwarding: bool = True,
    ) -> None:
        self.expected_user = expected_user
        self.expected_password = expected_password
        self.authorized_keys = (
            asyncssh.import_authorized_keys("\n".join(authorized_pubkeys))
            if authorized_pubkeys
            else None
        )
        self.allow_forwarding = allow_forwarding
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.port = 0
        self.connection_count = 0
        self.auth_methods: list[str] = []
        self.forwarded_targets: list[tuple[str, int]] = []
        self._active_conns: list[asyncssh.SSHServerConnection] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncssh.SSHAcceptor | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "_LoopbackSshServer":
        ready = threading.Event()
        err: list[BaseException] = []
        outer = self

        class _Handler(asyncssh.SSHServer):
            def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
                outer.connection_count += 1
                outer._active_conns.append(conn)

            def connection_lost(self, exc: Exception | None) -> None:
                pass

            def begin_auth(self, username: str) -> bool:
                return True

            def password_auth_supported(self) -> bool:
                return outer.expected_password is not None

            def validate_password(self, username: str, password: str) -> bool:
                ok = username == outer.expected_user and password == outer.expected_password
                if ok:
                    outer.auth_methods.append("password")
                return ok

            def public_key_auth_supported(self) -> bool:
                return outer.authorized_keys is not None

            def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
                if username != outer.expected_user or outer.authorized_keys is None:
                    return False
                ok = outer.authorized_keys.validate(key, "127.0.0.1", "127.0.0.1") is not None
                if ok:
                    outer.auth_methods.append("publickey")
                return ok

            def connection_requested(
                self, dest_host: str, dest_port: int, orig_host: str, orig_port: int
            ) -> bool:
                outer.forwarded_targets.append((dest_host, dest_port))
                if not outer.allow_forwarding:
                    raise asyncssh.ChannelOpenError(
                        asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED,
                        "TCP forwarding disabled",
                    )
                return True

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                srv = loop.run_until_complete(
                    asyncssh.create_server(
                        _Handler,
                        "127.0.0.1",
                        0,
                        server_host_keys=[self.host_key],
                    )
                )
                self._server = srv
                self.port = srv.sockets[0].getsockname()[1]
                ready.set()
                loop.run_forever()
            except BaseException as exc:  # noqa: BLE001
                err.append(exc)
                ready.set()
            finally:
                if self._server is not None:
                    self._server.close()
                loop.close()

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()
        ready.wait(timeout=5.0)
        if err:
            raise err[0]
        return self

    def drop_active_connections(self) -> None:
        if self._loop is None or not self._loop.is_running():
            return

        async def _drop() -> None:
            for conn in list(self._active_conns):
                try:
                    conn.abort()
                except Exception:  # noqa: BLE001
                    pass
            self._active_conns.clear()

        fut = asyncio.run_coroutine_threadsafe(_drop(), self._loop)
        fut.result(timeout=3.0)

    def close(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            async def _stop() -> None:
                for conn in list(self._active_conns):
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                self._active_conns.clear()
                if self._server is not None:
                    self._server.close()
                    await self._server.wait_closed()

            try:
                asyncio.run_coroutine_threadsafe(_stop(), loop).result(timeout=3.0)
            except Exception:  # noqa: BLE001
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3.0)


class _LoopbackConnectRelay:
    """Minimal loopback HTTP CONNECT proxy for testing SSH pre-proxy chaining."""

    def __init__(self) -> None:
        self.port = 0
        self.connect_targets: list[tuple[str, int]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "_LoopbackConnectRelay":
        ready = threading.Event()

        async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                while True:
                    chunk = await r.read(65536)
                    if not chunk:
                        break
                    w.write(chunk)
                    await w.drain()
            except OSError:
                pass
            finally:
                try:
                    w.close()
                except OSError:
                    pass

        async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            upstream_w = None
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                first = head.split(b"\r\n", 1)[0].decode("latin-1").split()
                if len(first) != 3 or first[0].upper() != "CONNECT":
                    writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                    await writer.drain()
                    return
                host, _, port_s = first[1].rpartition(":")
                target_port = int(port_s)
                self.connect_targets.append((host, target_port))
                upstream_r, upstream_w = await asyncio.open_connection(host, target_port)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(_pipe(reader, upstream_w), _pipe(upstream_r, writer))
            except Exception:  # noqa: BLE001
                pass
            finally:
                for w in (upstream_w, writer):
                    if w is not None:
                        try:
                            w.close()
                        except OSError:
                            pass

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            srv = loop.run_until_complete(asyncio.start_server(_handle, "127.0.0.1", 0))
            self._server = srv
            self.port = srv.sockets[0].getsockname()[1]
            ready.set()
            try:
                loop.run_forever()
            finally:
                srv.close()
                loop.close()

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()
        ready.wait(timeout=5.0)
        return self

    def close(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            async def _stop() -> None:
                if self._server is not None:
                    self._server.close()
                    await self._server.wait_closed()

            try:
                asyncio.run_coroutine_threadsafe(_stop(), loop).result(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _start_probe_http_server(payload: dict) -> tuple[HTTPServer, str]:
    body = json.dumps(payload).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/json"


def _start_tcp_echo_server() -> tuple[socket.socket, int, threading.Event]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.5)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = conn.recv(4096)
                if data:
                    conn.sendall(b"ECHO:" + data)

    threading.Thread(target=_serve, daemon=True).start()
    return srv, port, stop


def _generate_ed25519_pair(passphrase: str | None = None) -> tuple[str, str]:
    key = asyncssh.generate_private_key("ssh-ed25519")
    if passphrase:
        priv = key.export_private_key(format_name="openssh", passphrase=passphrase).decode("utf-8")
    else:
        priv = key.export_private_key(format_name="openssh").decode("utf-8")
    pub = key.export_public_key().decode("utf-8").strip()
    return priv, pub


def test_ssh_parser_uris_and_cli_commands():
    # Standard SSH URI with #label
    p1 = proxy_parser.parse_proxy_text("ssh://root:mysecret@203.0.113.10:2222#Tokyo")
    assert (p1["protocol"], p1["host"], p1["port"], p1["username"], p1["password"], p1["name"]) == (
        "ssh",
        "203.0.113.10",
        2222,
        "root",
        "mysecret",
        "Tokyo",
    )

    # SSH URI omitting port defaults to 22 (and allows key-only without password)
    p2 = proxy_parser.parse_proxy_text("ssh://ubuntu@vps.example.com#SG")
    assert (p2["protocol"], p2["host"], p2["port"], p2["username"], p2["password"], p2["name"]) == (
        "ssh",
        "vps.example.com",
        22,
        "ubuntu",
        None,
        "SG",
    )

    # Password containing @ and #
    p3 = proxy_parser.parse_proxy_text("ssh://alice:p@ss#123@vps.example.com:2200#de")
    assert (p3["protocol"], p3["host"], p3["port"], p3["username"], p3["password"], p3["name"]) == (
        "ssh",
        "vps.example.com",
        2200,
        "alice",
        "p@ss#123",
        "de",
    )

    # OpenSSH CLI invocations (including combined flags and -i path ignored safely)
    p4 = proxy_parser.parse_proxy_text("ssh -D 1080 -ND 1080 -fCN -i ~/.ssh/id_ed25519 -p 2222 ubuntu@vps.example.com")
    assert (p4["protocol"], p4["host"], p4["port"], p4["username"], p4["password"]) == (
        "ssh",
        "vps.example.com",
        2222,
        "ubuntu",
        None,
    )

    p5 = proxy_parser.parse_proxy_text("日本 VPS\nssh -fCNp2202 -l root 198.51.100.7")
    assert (p5["protocol"], p5["host"], p5["port"], p5["username"], p5["name"]) == (
        "ssh",
        "198.51.100.7",
        2202,
        "root",
        "日本 VPS",
    )

    # Leading protocol keyword form
    p6 = proxy_parser.parse_proxy_text("ssh 198.51.100.9 22 root pass123")
    assert (p6["protocol"], p6["host"], p6["port"], p6["username"], p6["password"]) == (
        "ssh",
        "198.51.100.9",
        22,
        "root",
        "pass123",
    )

    # Key-value form with omitted port defaults to 22 for SSH
    p7 = proxy_parser.parse_proxy_text("Protocol: ssh\nHost: vps.example.com\nUsername: deploy")
    assert (p7["protocol"], p7["host"], p7["port"], p7["username"]) == (
        "ssh",
        "vps.example.com",
        22,
        "deploy",
    )


def test_validate_ssh_private_key_security_and_formats():
    plain_pem, _ = _generate_ed25519_pair()
    enc_pem, _ = _generate_ed25519_pair(passphrase="s3cret-phrase")

    assert validate_ssh_private_key(plain_pem).startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert validate_ssh_private_key(enc_pem, "s3cret-phrase").startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert validate_ssh_private_key("") == ""
    assert validate_ssh_private_key(None) == ""

    # Must reject local filesystem paths to prevent LFI
    for path_like in ("/Users/orlando/.ssh/id_ed25519", "~/.ssh/id_rsa", r"C:\Users\admin\.ssh\id_ed25519"):
        with pytest.raises(ValueError, match="不支持填写本地文件路径"):
            validate_ssh_private_key(path_like)

    # Encrypted key without passphrase or with wrong passphrase
    with pytest.raises(ValueError, match="Passphrase"):
        validate_ssh_private_key(enc_pem, None)
    with pytest.raises(ValueError, match="Passphrase"):
        validate_ssh_private_key(enc_pem, "wrong-pass")

    # Malformed PEM & null byte
    with pytest.raises(ValueError):
        validate_ssh_private_key("-----BEGIN OPENSSH PRIVATE KEY-----\ngarbage\n-----END OPENSSH PRIVATE KEY-----")
    with pytest.raises(ValueError):
        validate_ssh_private_key(plain_pem + "\x00")


def test_ssh_proxy_bridge_password_connect_and_auto_reconnect():
    ssh_srv = _LoopbackSshServer(expected_user="alice", expected_password="pw1").start()
    probe_srv, probe_url = _start_probe_http_server(
        {"ip": "203.0.113.77", "country": "JP", "city": "Tokyo", "timezone": "Asia/Tokyo", "org": "AS2516 KDDI"}
    )
    echo_srv, echo_port, echo_stop = _start_tcp_echo_server()
    bridge = proxy_bridge.ProxyBridge(
        {
            "protocol": "ssh",
            "host": "127.0.0.1",
            "port": ssh_srv.port,
            "username": "alice",
            "password": "pw1",
        },
        relay_mode="off",
    ).start()
    try:
        # 1. Plain HTTP GET through SSH dynamic forwarding (two requests reuse 1 SSH connection)
        with httpx.Client(proxy=bridge.url, timeout=8.0, trust_env=False) as client:
            r1 = client.get(probe_url)
            r2 = client.get(probe_url)
        assert r1.status_code == 200 and r1.json()["ip"] == "203.0.113.77"
        assert r2.status_code == 200 and r2.json()["country"] == "JP"
        assert ssh_srv.connection_count == 1
        assert ssh_srv.auth_methods == ["password"]

        # 2. Raw HTTP CONNECT tunnel (HTTPS path) through the same persistent SSH connection
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5.0) as sock:
            sock.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:
                head += sock.recv(1024)
            assert head.startswith(b"HTTP/1.1 200")
            sock.sendall(b"ping-over-ssh")
            assert sock.recv(1024) == b"ECHO:ping-over-ssh"
        assert ssh_srv.connection_count == 1

        # 3. Simulate dropped SSH connection -> ProxyBridge auto-reconnects seamlessly
        ssh_srv.drop_active_connections()
        with httpx.Client(proxy=bridge.url, timeout=8.0, trust_env=False) as client:
            r3 = client.get(probe_url)
        assert r3.status_code == 200 and r3.json()["ip"] == "203.0.113.77"
        assert ssh_srv.connection_count == 2
    finally:
        bridge.close()
        echo_stop.set()
        echo_srv.close()
        probe_srv.shutdown()
        probe_srv.server_close()
        ssh_srv.close()


def test_ssh_proxy_bridge_private_key_passphrase_auth_failure_and_forwarding_disabled():
    plain_pem, plain_pub = _generate_ed25519_pair()
    enc_pem, enc_pub = _generate_ed25519_pair(passphrase="key-pass-42")
    wrong_pem, _ = _generate_ed25519_pair()

    ssh_srv = _LoopbackSshServer(
        expected_user="deploy",
        expected_password=None,
        authorized_pubkeys=[plain_pub, enc_pub],
    ).start()
    probe_srv, probe_url = _start_probe_http_server({"ip": "198.51.100.22", "country": "SG"})
    try:
        # Unencrypted Ed25519 key auth
        b1 = proxy_bridge.ProxyBridge(
            {
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "deploy",
                "ssh_private_key": plain_pem,
            },
            relay_mode="off",
        ).start()
        try:
            with httpx.Client(proxy=b1.url, timeout=8.0, trust_env=False) as client:
                r = client.get(probe_url)
            assert r.status_code == 200 and r.json()["ip"] == "198.51.100.22"
        finally:
            b1.close()

        # Passphrase-encrypted Ed25519 key auth
        b2 = proxy_bridge.ProxyBridge(
            {
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "deploy",
                "ssh_private_key": enc_pem,
                "ssh_passphrase": "key-pass-42",
            },
            relay_mode="off",
        ).start()
        try:
            with httpx.Client(proxy=b2.url, timeout=8.0, trust_env=False) as client:
                r = client.get(probe_url)
            assert r.status_code == 200 and r.json()["country"] == "SG"
        finally:
            b2.close()

        assert set(ssh_srv.auth_methods) == {"publickey"}
        assert len(ssh_srv.auth_methods) >= 2

        # Unauthorized private key -> 502 fail-closed with auth error
        b_bad = proxy_bridge.ProxyBridge(
            {
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "deploy",
                "ssh_private_key": wrong_pem,
            },
            relay_mode="off",
        ).start()
        try:
            with httpx.Client(proxy=b_bad.url, timeout=8.0, trust_env=False) as client:
                r = client.get(probe_url)
            assert r.status_code == 502
            assert b_bad.last_error and "SSH 认证失败" in b_bad.last_error
        finally:
            b_bad.close()

        # Server with AllowTcpForwarding no -> crisp actionable error
        ssh_nofwd = _LoopbackSshServer(
            expected_user="deploy",
            expected_password="pw",
            allow_forwarding=False,
        ).start()
        b_nofwd = proxy_bridge.ProxyBridge(
            {
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_nofwd.port,
                "username": "deploy",
                "password": "pw",
            },
            relay_mode="off",
        ).start()
        try:
            with httpx.Client(proxy=b_nofwd.url, timeout=8.0, trust_env=False) as client:
                r = client.get(probe_url)
            assert r.status_code == 502
            assert b_nofwd.last_error and "AllowTcpForwarding" in b_nofwd.last_error
        finally:
            b_nofwd.close()
            ssh_nofwd.close()
    finally:
        probe_srv.shutdown()
        probe_srv.server_close()
        ssh_srv.close()


def test_ssh_proxy_bridge_via_preproxy_relay():
    ssh_srv = _LoopbackSshServer(expected_user="relayuser", expected_password="relaypass").start()
    relay_srv = _LoopbackConnectRelay().start()
    probe_srv, probe_url = _start_probe_http_server({"ip": "203.0.113.88", "country": "US"})
    bridge = proxy_bridge.ProxyBridge(
        {
            "protocol": "ssh",
            "host": "127.0.0.1",
            "port": ssh_srv.port,
            "username": "relayuser",
            "password": "relaypass",
        },
        relay_mode="always",
        relay_url=f"http://127.0.0.1:{relay_srv.port}",
        allow_local_relay=True,
    ).start()
    try:
        with httpx.Client(proxy=bridge.url, timeout=8.0, trust_env=False) as client:
            r = client.get(probe_url)
        assert r.status_code == 200 and r.json()["ip"] == "203.0.113.88"
        assert bridge.used_relay is True
        assert ("127.0.0.1", ssh_srv.port) in relay_srv.connect_targets
    finally:
        bridge.close()
        probe_srv.shutdown()
        probe_srv.server_close()
        relay_srv.close()
        ssh_srv.close()


def test_ssh_proxy_checker_and_routed_proxy_url(monkeypatch):
    enc_pem, enc_pub = _generate_ed25519_pair(passphrase="probe-pp")
    ssh_srv = _LoopbackSshServer(
        expected_user="probeuser",
        expected_password="probepass",
        authorized_pubkeys=[enc_pub],
    ).start()
    probe_srv, probe_url = _start_probe_http_server(
        {
            "ip": "203.0.113.99",
            "country": "JP",
            "city": "Tokyo",
            "timezone": "Asia/Tokyo",
            "org": "AS2516 KDDI CORPORATION",
        }
    )
    monkeypatch.setattr(proxy_checker, "_probe_urls_for_channel", lambda channel=None: [probe_url])
    monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)
    try:
        # 1. check_proxy with encrypted SSH key + passphrase
        res = proxy_checker.check_proxy(
            "ssh",
            "127.0.0.1",
            ssh_srv.port,
            "probeuser",
            None,
            ssh_private_key=secret_store.encrypt(enc_pem),
            ssh_passphrase=secret_store.encrypt("probe-pp"),
            relay_mode="off",
        )
        assert res["status"] in ("ok", "slow")
        assert res["exit_ip"] == "203.0.113.99"
        assert res["country"] == "JP"
        assert res["timezone"] == "Asia/Tokyo"

        # 2. routed_proxy_url automatically spins up local ProxyBridge for ssh://
        with proxy_checker.routed_proxy_url(f"ssh://probeuser:probepass@127.0.0.1:{ssh_srv.port}") as local_url:
            assert local_url and local_url.startswith("http://127.0.0.1:")
            with httpx.Client(proxy=local_url, timeout=8.0, trust_env=False) as client:
                r = client.get(probe_url)
            assert r.status_code == 200 and r.json()["ip"] == "203.0.113.99"
    finally:
        probe_srv.shutdown()
        probe_srv.server_close()
        ssh_srv.close()


def test_ssh_db_migration_lossless(tmp_path):
    db_file = tmp_path / "legacy_pre_ssh.db"
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE proxies (
          id              TEXT PRIMARY KEY,
          name            TEXT NOT NULL,
          protocol        TEXT NOT NULL CHECK (protocol IN ('http','https','socks5','socks5-tls')),
          host            TEXT NOT NULL,
          port            INTEGER NOT NULL,
          username        TEXT,
          password        TEXT,
          exit_ip         TEXT,
          country         TEXT,
          timezone        TEXT,
          latitude        REAL,
          longitude       REAL,
          latency_ms      INTEGER,
          isp_org         TEXT,
          ip_type         TEXT,
          purity_score    INTEGER,
          usage_label     TEXT,
          google_country  TEXT,
          google_status   TEXT,
          google_captcha  INTEGER,
          refresh_url     TEXT NOT NULL DEFAULT '',
          auto_refresh    INTEGER NOT NULL DEFAULT 0,
          relay_mode      TEXT NOT NULL DEFAULT 'inherit',
          relay_url       TEXT NOT NULL DEFAULT '',
          relay_proxy_id  TEXT,
          status          TEXT NOT NULL DEFAULT 'unchecked',
          last_checked_at TEXT,
          created_at      TEXT NOT NULL,
          updated_at      TEXT NOT NULL
        );
        INSERT INTO proxies (id, name, protocol, host, port, status, created_at, updated_at)
        VALUES ('px_old', 'Legacy TLS', 'socks5-tls', 'tls.example.com', 443, 'ok', '2026-01-01', '2026-01-01');
        """
    )

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO proxies (id, name, protocol, host, port, created_at, updated_at) "
            "VALUES ('px_ssh', 'SSH', 'ssh', 'vps.example.com', 22, '2026-01-01', '2026-01-01')"
        )

    conn.executescript(db.SCHEMA)
    migrations._migrate(conn)
    conn.execute(
        "INSERT INTO proxies (id, name, protocol, host, port, username, ssh_private_key, ssh_passphrase, created_at, updated_at) "
        "VALUES ('px_ssh', 'Tokyo VPS', 'ssh', 'vps.example.com', 22, 'root', 'enc:v1:abc', '', '2026-01-01', '2026-01-01')"
    )
    rows = conn.execute("SELECT id, protocol, ssh_private_key FROM proxies ORDER BY id").fetchall()
    assert [(r["id"], r["protocol"], r["ssh_private_key"]) for r in rows] == [
        ("px_old", "socks5-tls", ""),
        ("px_ssh", "ssh", "enc:v1:abc"),
    ]
    conn.close()


def test_ssh_api_crud_encryption_redaction_and_relay_guards(api_client, monkeypatch):
    enc_pem, enc_pub = _generate_ed25519_pair(passphrase="api-pp-99")
    plain_pem, plain_pub = _generate_ed25519_pair()
    ssh_srv = _LoopbackSshServer(
        expected_user="ops",
        expected_password=None,
        authorized_pubkeys=[enc_pub, plain_pub],
    ).start()
    probe_srv, probe_url = _start_probe_http_server(
        {"ip": "203.0.113.55", "country": "US", "city": "Los Angeles", "timezone": "America/Los_Angeles"}
    )
    monkeypatch.setattr(proxy_checker, "_probe_urls_for_channel", lambda channel=None: [probe_url])
    monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)

    try:
        # Reject file path as private key
        r_lfi = api_client.post(
            "/api/v1/proxies",
            json={
                "name": "Bad Key Path",
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "ops",
                "ssh_private_key": "/Users/orlando/.ssh/id_ed25519",
            },
        )
        assert r_lfi.status_code == 422

        # Reject missing username or missing both password and key
        r_nouser = api_client.post(
            "/api/v1/proxies",
            json={"name": "No User", "protocol": "ssh", "host": "127.0.0.1", "port": 22, "password": "pw"},
        )
        assert r_nouser.status_code == 422

        r_nocred = api_client.post(
            "/api/v1/proxies",
            json={"name": "No Cred", "protocol": "ssh", "host": "127.0.0.1", "port": 22, "username": "ops"},
        )
        assert r_nocred.status_code == 422

        # Create key+passphrase SSH proxy
        r_create = api_client.post(
            "/api/v1/proxies",
            json={
                "name": "US VPS Key",
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "ops",
                "ssh_private_key": enc_pem,
                "ssh_passphrase": "api-pp-99",
            },
        )
        assert r_create.status_code == 201
        created = r_create.json()["data"]
        proxy_id = created["id"]
        assert created["has_ssh_key"] is True
        assert created["has_ssh_passphrase"] is True
        assert "ssh_private_key" not in created
        assert "ssh_passphrase" not in created

        # Verify SQLite stores encrypted key & passphrase, never plaintext
        with db.session() as conn:
            raw_row = conn.execute(
                "SELECT ssh_private_key, ssh_passphrase FROM proxies WHERE id=?", (proxy_id,)
            ).fetchone()
        assert raw_row["ssh_private_key"].startswith("enc:v1:")
        assert raw_row["ssh_passphrase"].startswith("enc:v1:")
        assert "BEGIN OPENSSH" not in raw_row["ssh_private_key"]
        assert "api-pp-99" not in raw_row["ssh_passphrase"]

        # GET /api/v1/proxies redacts secrets and marks chromium_compatible=True
        listed = [x for x in api_client.get("/api/v1/proxies").json()["data"] if x["id"] == proxy_id][0]
        assert listed["protocol"] == "ssh"
        assert listed["chromium_compatible"] is True
        assert listed["has_ssh_key"] is True
        assert listed["has_ssh_passphrase"] is True
        assert "ssh_private_key" not in listed
        assert "ssh_passphrase" not in listed

        # Reject using an SSH proxy as another proxy's relay_proxy_id
        r_bad_relay = api_client.post(
            "/api/v1/proxies",
            json={
                "name": "Landing",
                "protocol": "http",
                "host": "198.51.100.1",
                "port": 8080,
                "relay_mode": "always",
                "relay_proxy_id": proxy_id,
            },
        )
        assert r_bad_relay.status_code == 422
        err_body = r_bad_relay.json()
        err_code = (err_body.get("error") or err_body.get("detail") or {}).get("code")
        assert err_code == "INVALID_PROXY_RELAY_NODE"

        # Check saved key-auth SSH proxy end-to-end
        r_chk = api_client.post(f"/api/v1/proxies/{proxy_id}/check")
        assert r_chk.status_code == 200
        chk = r_chk.json()["data"]
        assert chk["status"] in ("ok", "slow")
        assert chk["exit_ip"] == "203.0.113.55"

        # Ad-hoc test with key-auth SSH proxy
        r_test = api_client.post(
            "/api/v1/proxies/test",
            json={
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "ops",
                "ssh_private_key": plain_pem,
                "relay_mode": "off",
            },
        )
        assert r_test.status_code == 200
        assert r_test.json()["data"]["exit_ip"] == "203.0.113.55"

        # PATCH name preserves status and encrypted key; PATCH key resets status to unchecked
        r_rename = api_client.patch(f"/api/v1/proxies/{proxy_id}", json={"name": "US VPS Key Renamed"})
        assert r_rename.status_code == 200
        after_rename = [x for x in api_client.get("/api/v1/proxies").json()["data"] if x["id"] == proxy_id][0]
        assert after_rename["status"] in ("ok", "slow")
        assert after_rename["has_ssh_key"] is True

        # Clearing key without password must fail 422
        r_clear = api_client.patch(f"/api/v1/proxies/{proxy_id}", json={"ssh_private_key": ""})
        assert r_clear.status_code == 422

        # Replacing key resets status to unchecked
        r_rekey = api_client.patch(
            f"/api/v1/proxies/{proxy_id}",
            json={"ssh_private_key": plain_pem, "ssh_passphrase": ""},
        )
        assert r_rekey.status_code == 200
        after_rekey = [x for x in api_client.get("/api/v1/proxies").json()["data"] if x["id"] == proxy_id][0]
        assert after_rekey["status"] == "unchecked"
        assert after_rekey["has_ssh_key"] is True
        assert after_rekey["has_ssh_passphrase"] is False

        # Assign custom SSH proxy to a profile via PUT /api/v1/profiles/{id}/proxy
        prof = api_client.post("/api/v1/profiles", json={"name": "SSH Test Window"}).json()["data"]
        r_assign = api_client.put(
            f"/api/v1/profiles/{prof['id']}/proxy",
            json={
                "mode": "custom",
                "name": "Assigned SSH VPS",
                "protocol": "ssh",
                "host": "127.0.0.1",
                "port": ssh_srv.port,
                "username": "ops",
                "ssh_private_key": plain_pem,
                "relay_mode": "off",
                "auto_check": True,
            },
        )
        assert r_assign.status_code == 200
        assign_data = r_assign.json()["data"]
        assert assign_data["check"]["exit_ip"] == "203.0.113.55"
        assert assign_data["profile"]["proxy"]["protocol"] == "ssh"
    finally:
        probe_srv.shutdown()
        probe_srv.server_close()
        ssh_srv.close()


def test_standalone_and_bulk_import_js_support_ssh():
    proxy_arg, bridge = standalone._parse_proxy_url("ssh://root:secret@vps.example.com")
    try:
        assert bridge is not None
        assert proxy_arg == bridge.url
        assert bridge.proxy["protocol"] == "ssh"
        assert bridge.proxy["host"] == "vps.example.com"
        assert bridge.proxy["port"] == 22
        assert bridge.proxy["username"] == "root"
        assert bridge.proxy["password"] == "secret"
    finally:
        if bridge is not None:
            bridge.close()

    node = shutil.which("node")
    if not node:
        return
    proxies_js = (Path(__file__).resolve().parents[1] / "web" / "js" / "proxies-bulk-import.js").read_text(encoding="utf-8")
    start = proxies_js.index("class ProxyImportError")
    end = proxies_js.index("let bulkProxyDraft = null;")
    snippet = proxies_js[start:end]
    script = snippet + r"""
const rows = parseProxyImport([
  "ssh://root:pass1@jp.example.com#JP",
  "ssh://ubuntu:pass2@us.example.com:2222",
  "ssh://root@nokey.example.com:22",
].join("\n"), []);
process.stdout.write(JSON.stringify(rows));
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    rows = json.loads(proc.stdout)
    assert rows[0]["status"] == "valid"
    assert (rows[0]["item"]["protocol"], rows[0]["item"]["port"], rows[0]["item"]["name"]) == ("ssh", 22, "JP")
    assert rows[1]["status"] == "valid"
    assert (rows[1]["item"]["protocol"], rows[1]["item"]["port"]) == ("ssh", 2222)
    assert rows[2]["status"] == "invalid"
    assert "密码" in rows[2]["reason"]

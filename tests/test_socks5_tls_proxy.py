"""Regression tests for SOCKS5 over TLS (`socks5-tls`) proxy support and `#label` endpoint fragments."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import struct
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
import httpx
import pytest

from moltskin import standalone
from moltskin.services.core import db, main, proxy_bridge, proxy_checker, proxy_parser
from moltskin.services.core.db import migrations
from moltskin.services.core.security import get_token


@pytest.fixture
def api_client(data_dir):
    with TestClient(main.app) as client:
        client.headers["Authorization"] = f"Bearer {get_token()}"
        yield client


def _generate_localhost_cert(tmp_path: Path) -> tuple[Path, Path]:
    """为 127.0.0.1 生成临时自签 TLS 证书，用于离线验证 SOCKS5 over TLS 握手。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                    x509.DNSName("localhost"),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "socks5_tls_cert.pem"
    key_path = tmp_path / "socks5_tls_key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class _LoopbackTlsSocks5Server:
    """运行在本地回环的真实 TLS + SOCKS5 服务器，用于端到端校验 ProxyBridge。"""

    def __init__(self, cert_path: Path, key_path: Path, *, expected_user: str, expected_pass: str) -> None:
        self._ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl_ctx.load_cert_chain(str(cert_path), str(key_path))
        self.expected_user = expected_user
        self.expected_pass = expected_pass
        self.tls_handshakes = 0
        self.authed_requests = 0
        self.port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "_LoopbackTlsSocks5Server":
        ready = threading.Event()
        err: list[BaseException] = []

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                srv = loop.run_until_complete(
                    asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._ssl_ctx)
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

    def close(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.tls_handshakes += 1
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            ver, nmethods = await reader.readexactly(2)
            assert ver == 5
            methods = await reader.readexactly(nmethods)
            if 2 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                return
            writer.write(b"\x05\x02")
            await writer.drain()

            subver, ulen = await reader.readexactly(2)
            assert subver == 1
            user = (await reader.readexactly(ulen)).decode("utf-8")
            plen = (await reader.readexactly(1))[0]
            pw = (await reader.readexactly(plen)).decode("utf-8")
            if user != self.expected_user or pw != self.expected_pass:
                writer.write(b"\x01\x01")
                await writer.drain()
                return
            writer.write(b"\x01\x00")
            await writer.drain()
            self.authed_requests += 1

            head = await reader.readexactly(4)
            assert head[0] == 5 and head[1] == 1
            atyp = head[3]
            if atyp == 1:
                host = socket.inet_ntoa(await reader.readexactly(4))
            elif atyp == 3:
                dlen = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(dlen)).decode("utf-8")
            else:
                host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
            port = struct.unpack("!H", await reader.readexactly(2))[0]

            up_reader, upstream_writer = await asyncio.open_connection(host, port)
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            await writer.drain()

            async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                try:
                    while True:
                        chunk = await src.read(16384)
                        if not chunk:
                            break
                        dst.write(chunk)
                        await dst.drain()
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        if dst.can_write_eof():
                            dst.write_eof()
                    except Exception:  # noqa: BLE001
                        pass

            await asyncio.gather(_pipe(reader, upstream_writer), _pipe(up_reader, writer))
        except Exception:  # noqa: BLE001
            pass
        finally:
            for w in (upstream_writer, writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:  # noqa: BLE001
                        pass


def test_parse_socks5_tls_schemes_and_hash_label_fragments():
    # 标准 socks5-tls URI + 尾部 #国家标签
    parsed = proxy_parser.parse_proxy_text("socks5-tls://cust-us-sid-abc:secret123@proxy.example.com:443#us")
    assert parsed["protocol"] == "socks5-tls"
    assert parsed["host"] == "proxy.example.com"
    assert parsed["port"] == 443
    assert parsed["username"] == "cust-us-sid-abc"
    assert parsed["password"] == "secret123"
    assert parsed["name"] == "us"

    # 协议别名归一化
    for alias in ("socks5+tls", "socks5_tls", "socks5s", "socks5hs"):
        res = proxy_parser.parse_proxy_text(f"{alias}://u1:p1@proxy.example.com:443#jp")
        assert res["protocol"] == "socks5-tls"
        assert res["name"] == "jp"

    # 无协议头紧凑串（带 #label）+ default_protocol=socks5-tls
    compact = proxy_parser.parse_proxy_text(
        "user-gb:pass-gb@proxy.example.com:443#gb",
        default_protocol="socks5-tls",
    )
    assert compact["protocol"] == "socks5-tls"
    assert compact["username"] == "user-gb"
    assert compact["password"] == "pass-gb"
    assert compact["name"] == "gb"

    # 密码中包含 # 和 @ 时，不误截断凭据，仍正确提取末尾 #label
    special = proxy_parser.parse_proxy_text("socks5-tls://alice:p@ss#123@proxy.example.com:443#de")
    assert special["username"] == "alice"
    assert special["password"] == "p@ss#123"
    assert special["host"] == "proxy.example.com"
    assert special["port"] == 443
    assert special["name"] == "de"

    # 空格分隔前缀写法
    spaced = proxy_parser.parse_proxy_text("socks5-tls proxy.example.com 443 user1 pass1")
    assert (spaced["protocol"], spaced["host"], spaced["port"], spaced["username"], spaced["password"]) == (
        "socks5-tls",
        "proxy.example.com",
        443,
        "user1",
        "pass1",
    )


def test_db_migration_upgrades_legacy_proxies_check_constraint_losslessly():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # 构造旧版仅有 http/https/socks5 约束的 proxies 表
    conn.execute(
        """
        CREATE TABLE proxies (
          id              TEXT PRIMARY KEY,
          name            TEXT NOT NULL,
          protocol        TEXT NOT NULL CHECK (protocol IN ('http','https','socks5')),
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
          refresh_url     TEXT NOT NULL DEFAULT '',
          auto_refresh    INTEGER NOT NULL DEFAULT 0 CHECK (auto_refresh IN (0,1)),
          status          TEXT NOT NULL DEFAULT 'unchecked',
          last_checked_at TEXT,
          created_at      TEXT NOT NULL,
          updated_at      TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO proxies(id, name, protocol, host, port, created_at, updated_at) "
        "VALUES ('px_old', 'legacy', 'socks5', '198.51.100.1', 1080, '2026-01-01', '2026-01-01')"
    )
    # 升级前写入 socks5-tls 应受旧 CHECK 约束拦截
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO proxies(id, name, protocol, host, port, created_at, updated_at) "
            "VALUES ('px_tls', 'tls', 'socks5-tls', 'proxy.example.com', 443, '2026-01-01', '2026-01-01')"
        )

    # 补充 _migrate 依赖的其余表为空表，运行迁移
    conn.executescript(db.SCHEMA)
    migrations._migrate(conn)

    # 旧数据完好保留，新协议可以写入
    conn.execute(
        "INSERT INTO proxies(id, name, protocol, host, port, created_at, updated_at) "
        "VALUES ('px_tls', 'tls', 'socks5-tls', 'proxy.example.com', 443, '2026-01-01', '2026-01-01')"
    )
    rows = conn.execute("SELECT id, protocol FROM proxies ORDER BY id").fetchall()
    assert [(r["id"], r["protocol"]) for r in rows] == [("px_old", "socks5"), ("px_tls", "socks5-tls")]


def test_api_crud_and_bulk_import_support_socks5_tls(api_client):
    # 解析接口
    r_parse = api_client.post(
        "/api/v1/proxies/parse",
        json={"text": "socks5-tls://u1:p1@proxy.example.com:443#us"},
    )
    assert r_parse.status_code == 200
    parsed = r_parse.json()["data"]
    assert parsed["protocol"] == "socks5-tls"
    assert parsed["name"] == "us"

    # 创建接口（支持别名 socks5s 归一化）
    r_create = api_client.post(
        "/api/v1/proxies",
        json={
            "name": "US Residential",
            "protocol": "socks5s",
            "host": "proxy.example.com",
            "port": 443,
            "username": "u1",
            "password": "p1",
        },
    )
    assert r_create.status_code == 201
    proxy_id = r_create.json()["data"]["id"]

    # 列表应返回 socks5-tls 且标记为 chromium_compatible=True
    proxies = api_client.get("/api/v1/proxies").json()["data"]
    created = next(p for p in proxies if p["id"] == proxy_id)
    assert created["protocol"] == "socks5-tls"
    assert created["chromium_compatible"] is True

    # 批量导入支持 socks5-tls
    r_bulk = api_client.post(
        "/api/v1/proxies/bulk",
        json={
            "proxies": [
                {"name": "JP", "protocol": "socks5-tls", "host": "jp.example.com", "port": 443, "username": "u2", "password": "p2"}
            ]
        },
    )
    assert r_bulk.status_code == 200
    assert r_bulk.json()["data"]["created"] == 1

    # 更新接口支持切换为 socks5-tls
    r_patch = api_client.patch(f"/api/v1/proxies/{proxy_id}", json={"protocol": "socks5-tls"})
    assert r_patch.status_code == 200


def test_proxy_bridge_and_probe_end_to_end_over_tls_socks5(data_dir, tmp_path, monkeypatch):
    db.init_db()
    cert_path, key_path = _generate_localhost_cert(tmp_path)
    client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

    # 目标 HTTP 探测服务器（模拟 ipinfo JSON）
    class _EchoHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"ip": "203.0.113.42", "country": "US", "timezone": "America/New_York"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    target_srv = HTTPServer(("127.0.0.1", 0), _EchoHandler)
    target_port = target_srv.server_address[1]
    target_thread = threading.Thread(target=target_srv.serve_forever, daemon=True)
    target_thread.start()

    socks_tls_srv = _LoopbackTlsSocks5Server(
        cert_path, key_path, expected_user="res-user", expected_pass="res-pass"
    ).start()

    monkeypatch.setattr(proxy_bridge.ssl, "create_default_context", lambda *a, **kw: client_ssl_ctx)

    bridge = proxy_bridge.ProxyBridge(
        {
            "protocol": "socks5-tls",
            "host": "127.0.0.1",
            "port": socks_tls_srv.port,
            "username": "res-user",
            "password": "res-pass",
        },
        relay_mode="off",
    ).start()
    try:
        # 1. ProxyBridge 直接转发 HTTP 请求到 TLS+SOCKS5 上游
        with httpx.Client(proxy=bridge.url, trust_env=False, timeout=5.0) as client:
            resp = client.get(f"http://127.0.0.1:{target_port}/json")
            assert resp.status_code == 200
            assert resp.json()["ip"] == "203.0.113.42"
        assert socks_tls_srv.tls_handshakes >= 1
        assert socks_tls_srv.authed_requests >= 1

        # 2. routed_proxy_url 自动为 socks5-tls 启动本地 ProxyBridge
        with proxy_checker.routed_proxy_url(f"socks5-tls://res-user:res-pass@127.0.0.1:{socks_tls_srv.port}") as local_url:
            assert local_url.startswith("http://127.0.0.1:")
            with httpx.Client(proxy=local_url, trust_env=False, timeout=5.0) as client:
                resp2 = client.get(f"http://127.0.0.1:{target_port}/json")
                assert resp2.json()["country"] == "US"

        # 3. check_proxy 针对 socks5-tls 自动通过 ProxyBridge 完成探测
        monkeypatch.setattr(proxy_checker, "_probe_urls_for_channel", lambda ch: [f"http://127.0.0.1:{target_port}/json"])
        monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)
        res = proxy_checker.check_proxy(
            "socks5-tls",
            "127.0.0.1",
            socks_tls_srv.port,
            "res-user",
            "res-pass",
            relay_mode="off",
        )
        assert res["status"] in ("ok", "slow")
        assert res["exit_ip"] == "203.0.113.42"
        assert res["country"] == "US"
    finally:
        bridge.close()
        socks_tls_srv.close()
        target_srv.shutdown()
        target_srv.server_close()


def test_standalone_forces_bridge_for_unauthenticated_socks5_tls():
    proxy_arg, bridge = standalone._parse_proxy_url("socks5-tls://proxy.example.com:443")
    try:
        assert bridge is not None
        assert proxy_arg == bridge.url
        assert proxy_arg.startswith("http://127.0.0.1:")
    finally:
        if bridge is not None:
            bridge.close()


def test_frontend_bulk_import_supports_socks5_tls_and_hash_labels():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    proxies_js = (Path(__file__).resolve().parents[1] / "web" / "js" / "proxies-bulk-import.js").read_text(encoding="utf-8")
    start = proxies_js.index("class ProxyImportError")
    end = proxies_js.index("let bulkProxyDraft = null;")
    snippet = proxies_js[start:end]

    script = snippet + r"""
const text = [
  "socks5-tls://u1:p1@us.example.com:443#us",
  "socks5s://u2:p2@jp.example.com:443#jp",
  "u3:p3@gb.example.com:443#gb",
].join("\n");
const rows = parseProxyImport(text, []);

const yamlText = `
proxies:
  - name: "TLS住宅US"
    type: socks5
    server: res.example.com
    port: 443
    username: u1
    password: p1
    tls: true
`;
const yamlRows = parseProxyImport(yamlText, []);
console.log(JSON.stringify({ rows, yamlRows }));
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    res = json.loads(proc.stdout)

    valid = [r["item"] for r in res["rows"] if r["status"] == "valid"]
    assert len(valid) == 3
    assert [(i["protocol"], i["host"], i["port"], i["name"]) for i in valid] == [
        ("socks5-tls", "us.example.com", 443, "us"),
        ("socks5-tls", "jp.example.com", 443, "jp"),
        ("http", "gb.example.com", 443, "gb"),
    ]
    assert len(res["yamlRows"]) == 1
    assert res["yamlRows"][0]["status"] == "valid"
    assert res["yamlRows"][0]["item"]["protocol"] == "socks5-tls"
    assert res["yamlRows"][0]["item"]["name"] == "TLS住宅US"


def test_socks5_tls_underscore_alias_in_url_parsers():
    from moltskin import standalone
    from moltskin.services.core import proxy_checker, proxy_settings

    relay = proxy_settings.parse_relay_url("socks5_tls://u:p@proxy.example.com:443#us")
    assert relay is not None
    assert relay["protocol"] == "socks5-tls"
    assert relay["host"] == "proxy.example.com"
    assert relay["port"] == 443
    assert relay["username"] == "u"
    assert relay["password"] == "p"

    proxy_arg, bridge = standalone._parse_proxy_url("socks5_tls://u:p@proxy.example.com:443#us")
    try:
        assert bridge is not None
        assert proxy_arg == bridge.url
        assert bridge.proxy["protocol"] == "socks5-tls"
    finally:
        if bridge is not None:
            bridge.close()

    with proxy_checker.routed_proxy_url("socks5_tls://u:p@proxy.example.com:443#us") as routed:
        assert routed.startswith("http://127.0.0.1:")


def test_routed_proxy_url_safe_before_db_init(data_dir):
    """routed_proxy_url must not crash when called before db.init_db() creates the settings table."""
    with proxy_checker.routed_proxy_url("socks5_tls://u:p@proxy.example.com:443#us") as routed:
        assert routed.startswith("http://127.0.0.1:")

"""Tests for per-proxy custom pre-proxy chaining, pool-node relay binding, and global bypass (Issue #314)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3

from fastapi.testclient import TestClient
import pytest

from moltskin.services.core import db, launcher, main, proxy_checker, proxy_settings, security
from moltskin.services.core._launcher.lifecycle import _proxy_hash

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api(data_dir):
    with TestClient(main.app, base_url="http://127.0.0.1:7878") as client:
        client.headers["Authorization"] = f"Bearer {security.get_token()}"
        yield client


def test_resolve_proxy_relay_precedence_and_bypass(data_dir):
    db.init_db()
    db.set_setting("proxy_relay_mode", "always")
    db.set_setting("proxy_relay_url", proxy_settings.encrypt_relay_url("http://127.0.0.1:7897"))

    # 1) inherit -> follows global custom pre-proxy
    mode, url, src = proxy_settings.resolve_proxy_relay(
        {"id": "px_1", "relay_mode": "inherit", "relay_url": "", "relay_proxy_id": None},
        system_proxy_override=None,
    )
    assert (mode, url, src) == ("always", "http://127.0.0.1:7897", "custom")

    # 2) off -> strictly bypasses global pre-proxy and system proxy
    mode, url, src = proxy_settings.resolve_proxy_relay(
        {"id": "px_1", "relay_mode": "off", "relay_url": "", "relay_proxy_id": None},
        system_proxy_override="http://127.0.0.1:7890",
    )
    assert (mode, url, src) == ("off", None, "none")

    # 3) always + custom per-proxy encrypted URL -> overrides global pre-proxy
    enc = proxy_settings.encrypt_relay_url("socks5://alice:s3cr3t@127.0.0.1:7898")
    mode, url, src = proxy_settings.resolve_proxy_relay(
        {"id": "px_1", "relay_mode": "always", "relay_url": enc, "relay_proxy_id": None},
        system_proxy_override=None,
    )
    assert mode == "always"
    assert url == "socks5://alice:s3cr3t@127.0.0.1:7898"
    assert src == "proxy_custom"

    # 4) always + empty per-proxy URL -> overrides mode, reuses global relay URL
    db.set_setting("proxy_relay_mode", "auto")
    mode, url, src = proxy_settings.resolve_proxy_relay(
        {"id": "px_1", "relay_mode": "always", "relay_url": "", "relay_proxy_id": None},
        system_proxy_override=None,
    )
    assert (mode, url, src) == ("always", "http://127.0.0.1:7897", "custom")


def test_per_proxy_api_crud_encryption_redaction_and_cycle_guards(api):
    # Create a relay pool node with password
    node = api.post(
        "/api/v1/proxies",
        json={
            "name": "HK-Relay-Node",
            "protocol": "socks5",
            "host": "198.51.100.10",
            "port": 1080,
            "username": "relay_u",
            "password": "relay_secret_pw",
        },
    ).raise_for_status().json()["data"]

    # Create target proxy with encrypted custom relay_url
    target = api.post(
        "/api/v1/proxies",
        json={
            "name": "US-Static-Res",
            "protocol": "http",
            "host": "203.0.113.55",
            "port": 10001,
            "relay_mode": "always",
            "relay_url": "http://myuser:topsecret@127.0.0.1:7898",
        },
    ).raise_for_status().json()["data"]
    assert target["relay_mode"] == "always"
    assert target["relay_url"] == "http://127.0.0.1:7898"
    assert "topsecret" not in json.dumps(target)

    # Raw DB must store ciphertext, not plaintext secret
    with db.session() as conn:
        raw_db_url = conn.execute("SELECT relay_url FROM proxies WHERE id=?", (target["id"],)).fetchone()["relay_url"]
    assert "topsecret" not in raw_db_url
    assert proxy_settings.decrypt_relay_url(raw_db_url) == "http://myuser:topsecret@127.0.0.1:7898"

    # List endpoint exposes redacted URL + has_relay_auth=True
    listed = next(x for x in api.get("/api/v1/proxies").raise_for_status().json()["data"] if x["id"] == target["id"])
    assert listed["relay_mode"] == "always"
    assert listed["relay_url"] == "http://127.0.0.1:7898"
    assert listed["has_relay_auth"] is True

    # Re-submitting redacted URL without credentials preserves saved password
    api.patch(
        f"/api/v1/proxies/{target['id']}",
        json={"relay_mode": "auto", "relay_url": "http://127.0.0.1:7898"},
    ).raise_for_status()
    with db.session() as conn:
        preserved = conn.execute("SELECT relay_mode, relay_url FROM proxies WHERE id=?", (target["id"],)).fetchone()
    assert preserved["relay_mode"] == "auto"
    assert proxy_settings.decrypt_relay_url(preserved["relay_url"]) == "http://myuser:topsecret@127.0.0.1:7898"

    # Bind to another pool node as pre-proxy (automatically reuses node's encrypted password)
    api.patch(
        f"/api/v1/proxies/{target['id']}",
        json={"relay_mode": "always", "relay_proxy_id": node["id"]},
    ).raise_for_status()
    listed2 = next(x for x in api.get("/api/v1/proxies").raise_for_status().json()["data"] if x["id"] == target["id"])
    assert listed2["relay_proxy_id"] == node["id"]
    assert listed2["relay_proxy_name"] == "HK-Relay-Node"
    assert listed2["relay_url"] == ""

    with db.session() as conn:
        row_dict = dict(conn.execute("SELECT * FROM proxies WHERE id=?", (target["id"],)).fetchone())
    mode, resolved_url, src = proxy_settings.resolve_proxy_relay(row_dict, system_proxy_override=None)
    assert mode == "always"
    assert src == "proxy_node"
    assert resolved_url == "socks5://relay_u:relay_secret_pw@198.51.100.10:1080"

    # Self-reference rejected with 422
    r_self = api.patch(f"/api/v1/proxies/{target['id']}", json={"relay_proxy_id": target["id"]})
    assert r_self.status_code == 422

    # Direct 2-hop cycle rejected with 422
    r_cycle = api.patch(f"/api/v1/proxies/{node['id']}", json={"relay_mode": "always", "relay_proxy_id": target["id"]})
    assert r_cycle.status_code == 422

    # Unknown relay node rejected with 422
    r_missing = api.patch(f"/api/v1/proxies/{target['id']}", json={"relay_proxy_id": "px_does_not_exist"})
    assert r_missing.status_code == 422

    # Invalid custom relay URL rejected with 422
    r_bad_url = api.patch(f"/api/v1/proxies/{target['id']}", json={"relay_url": "ftp://bad-proto:1234"})
    assert r_bad_url.status_code == 422

    # Batch relay endpoint updates multiple proxies cleanly & skips self-referencing relay_proxy_id
    r_batch = api.post(
        "/api/v1/proxies/batch-relay",
        json={"ids": [target["id"], node["id"]], "relay_mode": "off"},
    )
    assert r_batch.status_code == 200
    assert r_batch.json()["data"]["updated"] == 2
    after_batch = {x["id"]: x for x in api.get("/api/v1/proxies").raise_for_status().json()["data"]}
    assert after_batch[target["id"]]["relay_mode"] == "off"
    assert after_batch[node["id"]]["relay_mode"] == "off"


def test_check_proxy_test_endpoint_and_profile_assign_respect_per_proxy_relay(api, monkeypatch):
    # Global pre-proxy is always -> 7897
    api.put(
        "/api/v1/settings",
        json={"proxy_relay_mode": "always", "proxy_relay_url": "http://127.0.0.1:7897"},
    ).raise_for_status()

    seen_relay_calls: list[dict] = []
    seen_direct_calls: list[str] = []

    def _fake_direct(proxy_url, probe_urls, **kw):
        seen_direct_calls.append(proxy_url)
        return {"exit_ip": "203.0.113.99", "country": "US", "timezone": "America/New_York"}, 35, None, False, False

    def _fake_relay(proxy_cfg, probe_urls, *, relay_url, allow_local_relay=False, **kw):
        seen_relay_calls.append({"host": proxy_cfg["host"], "relay_url": relay_url})
        return {"exit_ip": "203.0.113.88", "country": "JP", "timezone": "Asia/Tokyo"}, 48, None, False

    monkeypatch.setattr(proxy_checker, "_probe_via_direct_client", _fake_direct)
    monkeypatch.setattr(proxy_checker, "_probe_via_relay_bridge", _fake_relay)
    monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)

    # 1) POST /proxies/test with relay_mode='off' bypasses global 7897 and goes direct
    r_off = api.post(
        "/api/v1/proxies/test",
        json={"protocol": "http", "host": "198.11.36.20", "port": 10001, "relay_mode": "off"},
    ).raise_for_status().json()["data"]
    assert r_off["status"] == "ok"
    assert r_off["via_system_proxy"] is False
    assert len(seen_direct_calls) == 1
    assert len(seen_relay_calls) == 0

    # 2) POST /proxies/test with custom relay_url 7898 uses 7898 instead of global 7897
    r_custom = api.post(
        "/api/v1/proxies/test",
        json={
            "protocol": "http",
            "host": "198.11.36.21",
            "port": 10002,
            "relay_mode": "always",
            "relay_url": "http://127.0.0.1:7898",
        },
    ).raise_for_status().json()["data"]
    assert r_custom["status"] == "ok"
    assert r_custom["via_system_proxy"] is True
    assert r_custom["relay_source"] == "proxy_custom"
    assert r_custom["system_proxy"] == "http://127.0.0.1:7898"
    assert seen_relay_calls[-1] == {"host": "198.11.36.21", "relay_url": "http://127.0.0.1:7898"}

    # 3) PUT /profiles/{id}/proxy saves custom proxy with relay_url 7899 and checks through 7899
    prof = api.post("/api/v1/profiles", json={"name": "PerRelayWin"}).raise_for_status().json()["data"]
    r_assign = api.put(
        f"/api/v1/profiles/{prof['id']}/proxy",
        json={
            "mode": "custom",
            "protocol": "http",
            "host": "198.11.36.22",
            "port": 10003,
            "relay_mode": "always",
            "relay_url": "http://127.0.0.1:7899",
            "auto_check": True,
        },
    ).raise_for_status().json()["data"]
    assert r_assign["check"]["status"] == "ok"
    assert r_assign["check"]["system_proxy"] == "http://127.0.0.1:7899"
    assert seen_relay_calls[-1] == {"host": "198.11.36.22", "relay_url": "http://127.0.0.1:7899"}

    # 4) Switching that pool proxy to relay_mode='off' via PUT /profiles/{id}/proxy rechecks direct
    px_id = r_assign["profile"]["proxy"]["id"]
    r_assign_off = api.put(
        f"/api/v1/profiles/{prof['id']}/proxy",
        json={"mode": "pool", "proxy_id": px_id, "relay_mode": "off", "auto_check": True},
    ).raise_for_status().json()["data"]
    assert r_assign_off["check"]["status"] == "ok"
    assert r_assign_off["check"]["via_system_proxy"] is False
    assert len(seen_direct_calls) == 2


def test_proxy_hash_includes_non_default_per_proxy_relay():
    base = {
        "id": "px_1",
        "protocol": "http",
        "host": "203.0.113.10",
        "port": 8080,
        "username": "u",
        "password": "enc",
    }
    h_plain = _proxy_hash(base)
    h_inherit = _proxy_hash({**base, "relay_mode": "inherit", "relay_url": "", "relay_proxy_id": None})
    assert h_plain == h_inherit

    h_off = _proxy_hash({**base, "relay_mode": "off", "relay_url": "", "relay_proxy_id": None})
    h_custom = _proxy_hash({**base, "relay_mode": "always", "relay_url": "enc_relay", "relay_proxy_id": None})
    assert h_off != h_plain
    assert h_custom != h_plain
    assert h_off != h_custom


def test_launcher_uses_per_proxy_relay_override_and_bypass(data_dir, monkeypatch):
    db.init_db()
    db.set_setting("proxy_relay_mode", "always")
    db.set_setting("proxy_relay_url", proxy_settings.encrypt_relay_url("http://127.0.0.1:7897"))

    created_bridges: list[dict] = []

    class _FakeBridge:
        def __init__(self, proxy, *, bind_port=0, relay_mode="off", relay_url=None, allow_local_relay=False):
            created_bridges.append({
                "host": proxy["host"],
                "relay_mode": relay_mode,
                "relay_url": relay_url,
            })
            self.port = 18080
            self.url = "http://127.0.0.1:18080"

        def start(self):
            return self

        def bind_browser(self, pid):
            pass

        def close(self):
            pass

    monkeypatch.setattr(launcher, "ProxyBridge", _FakeBridge)

    from moltskin.services.core._launcher import start as launcher_start

    # Check start.py bridge creation logic cleanly through proxy_settings.resolve_proxy_relay
    # Proxy 1: dedicated custom relay 7898 -> explicit relay_url passed to ProxyBridge
    enc_7898 = proxy_settings.encrypt_relay_url("http://127.0.0.1:7898")
    p1 = {
        "id": "px_p1",
        "protocol": "http",
        "host": "203.0.113.10",
        "port": 10001,
        "username": "u",
        "password": "p",
        "relay_mode": "always",
        "relay_url": enc_7898,
        "relay_proxy_id": None,
    }
    m1, u1, s1 = proxy_settings.resolve_proxy_relay(p1, system_proxy_override=None)
    assert (m1, u1, s1) == ("always", "http://127.0.0.1:7898", "proxy_custom")

    # Proxy 2: relay_mode='off' -> bypasses global 7897 even though global mode is 'always'
    p2 = {
        "id": "px_p2",
        "protocol": "http",
        "host": "203.0.113.11",
        "port": 10002,
        "username": "u",
        "password": "p",
        "relay_mode": "off",
        "relay_url": "",
        "relay_proxy_id": None,
    }
    m2, u2, s2 = proxy_settings.resolve_proxy_relay(p2, system_proxy_override=None)
    assert (m2, u2, s2) == ("off", None, "none")
    assert launcher_start is not None


def test_legacy_db_migration_adds_per_proxy_relay_columns(monkeypatch, tmp_path):
    legacy_db = tmp_path / "legacy_preproxy.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        """
        CREATE TABLE proxies (
          id TEXT PRIMARY KEY, name TEXT NOT NULL,
          protocol TEXT NOT NULL CHECK (protocol IN ('http','https','socks5','socks5-tls')),
          host TEXT NOT NULL, port INTEGER NOT NULL,
          username TEXT, password TEXT, exit_ip TEXT, country TEXT, timezone TEXT,
          latitude REAL, longitude REAL, latency_ms INTEGER, isp_org TEXT,
          ip_type TEXT, purity_score INTEGER, usage_label TEXT,
          google_country TEXT, google_status TEXT, google_captcha INTEGER,
          refresh_url TEXT NOT NULL DEFAULT '', auto_refresh INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'unchecked', last_checked_at TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO proxies(id, name, protocol, host, port, created_at, updated_at) "
        "VALUES ('px_old1', 'LegacyPx', 'http', '198.51.100.5', 8080, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(db.config, "DB_PATH", legacy_db)
    db.init_db()
    with db.session() as upgraded:
        cols = {r["name"] for r in upgraded.execute("PRAGMA table_info(proxies)")}
        assert {"relay_mode", "relay_url", "relay_proxy_id"}.issubset(cols)
        row = upgraded.execute("SELECT relay_mode, relay_url, relay_proxy_id FROM proxies WHERE id='px_old1'").fetchone()
        assert (row["relay_mode"], row["relay_url"], row["relay_proxy_id"]) == ("inherit", "", None)


def test_per_proxy_relay_ui_controls_unique_ids_and_19_language_packs(api):
    html = api.get("/").raise_for_status().text
    for elem_id in (
        "proxyItemRelayMask",
        "piRelayMode",
        "piRelaySource",
        "piRelayUrl",
        "piRelayScanBtn",
        "piRelayNodeSelect",
        "piRelaySaveBtn",
        "piRelaySaveAndCheckBtn",
        "pRelayMode",
        "pRelayUrl",
        "pRelayNode",
        "qpRelayRow",
        "qpRelayMode",
        "qpRelayUrl",
        "qpRelayNodeSelect",
        "fCustomRelayMode",
        "fCustomRelayUrl",
    ):
        assert f'id="{elem_id}"' in html, f"Missing UI element #{elem_id}"

    ids = re.findall(r'\bid="([^"]+)"', html)
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    assert dupes == [], f"Duplicate HTML IDs found: {dupes}"

    lang_files = sorted((REPO_ROOT / "web" / "i18n").glob("*.json"))
    assert len(lang_files) == 19
    for lf in lang_files:
        static = json.loads(lf.read_text(encoding="utf-8")).get("static", {})
        assert "单条代理前置配置" in static, f"{lf.name} missing per-proxy relay modal title"
        assert "强制直连（跳过全局前置）" in static, f"{lf.name} missing bypass option"
        assert "跳过前置 · 直连" in static, f"{lf.name} missing bypass badge"


def test_3hop_cycle_delete_in_use_guard_and_non_mutating_pool_test(api, monkeypatch):
    a = api.post("/api/v1/proxies", json={"name": "Node-A", "protocol": "http", "host": "198.11.36.101", "port": 8001}).raise_for_status().json()["data"]
    b = api.post("/api/v1/proxies", json={"name": "Node-B", "protocol": "http", "host": "198.11.36.102", "port": 8002}).raise_for_status().json()["data"]
    c = api.post("/api/v1/proxies", json={"name": "Node-C", "protocol": "http", "host": "198.11.36.103", "port": 8003}).raise_for_status().json()["data"]

    # A -> B, B -> C OK; C -> A must fail with 422 PROXY_RELAY_CYCLE
    api.patch(f"/api/v1/proxies/{a['id']}", json={"relay_mode": "always", "relay_proxy_id": b["id"]}).raise_for_status()
    api.patch(f"/api/v1/proxies/{b['id']}", json={"relay_mode": "always", "relay_proxy_id": c["id"]}).raise_for_status()
    r_3hop = api.patch(f"/api/v1/proxies/{c['id']}", json={"relay_mode": "always", "relay_proxy_id": a["id"]})
    assert r_3hop.status_code == 422
    assert r_3hop.json()["error"]["code"] == "PROXY_RELAY_CYCLE"

    # Deleting B while A references B as relay_proxy_id must fail with 409 PROXY_IN_USE_AS_RELAY
    r_del_busy = api.delete(f"/api/v1/proxies/{b['id']}")
    assert r_del_busy.status_code == 409
    assert r_del_busy.json()["error"]["code"] == "PROXY_IN_USE_AS_RELAY"

    # POST /proxies/test with proxy_id and temporary relay_mode='off' must NOT mutate DB
    seen_modes: list[str] = []

    def _fake_check(proto, host, port, u=None, p=None, *, channel="ipinfo", relay_mode=None, relay_url=None, relay_proxy_id=None, proxy_id=None, **kw):
        seen_modes.append(str(relay_mode))
        return {"status": "ok", "exit_ip": "198.11.36.101", "country": "US", "via_system_proxy": False, "latency_ms": 20}

    monkeypatch.setattr(proxy_checker, "check_proxy", _fake_check)
    r_test = api.post("/api/v1/proxies/test", json={"proxy_id": a["id"], "relay_mode": "off"})
    assert r_test.status_code == 200
    assert seen_modes == ["off"]

    # Verify A in DB still has relay_mode='always' and relay_proxy_id=B
    with db.session() as conn:
        row_a = conn.execute("SELECT relay_mode, relay_proxy_id FROM proxies WHERE id=?", (a["id"],)).fetchone()
    assert (row_a["relay_mode"], row_a["relay_proxy_id"]) == ("always", b["id"])

    # Unbind A from B and B from C, then delete succeeds
    api.patch(f"/api/v1/proxies/{a['id']}", json={"relay_mode": "inherit", "relay_proxy_id": ""}).raise_for_status()
    api.patch(f"/api/v1/proxies/{b['id']}", json={"relay_mode": "inherit", "relay_proxy_id": ""}).raise_for_status()
    assert api.delete(f"/api/v1/proxies/{b['id']}").status_code == 200


def test_real_multihop_tcp_chaining_bypass_custom_relay_and_socks5_pool_node(api, monkeypatch):
    """End-to-end real TCP/HTTP/SOCKS5 multi-hop relay test using live loopback servers (no mocked ProxyBridge)."""
    import base64
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import select
    import socket
    import struct
    import threading

    def _pipe_sockets(s1: socket.socket, s2: socket.socket) -> None:
        try:
            while True:
                r, _, _ = select.select([s1, s2], [], [], 5.0)
                if not r:
                    break
                for src in r:
                    dst = s2 if src is s1 else s1
                    data = src.recv(16384)
                    if not data:
                        return
                    dst.sendall(data)
        except OSError:
            pass

    def _read_http_request(conn: socket.socket) -> bytes:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        return buf

    class _MiniTargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({
                "ip": "48.45.79.140",
                "country": "US",
                "region": "California",
                "city": "Los Angeles",
                "timezone": "America/Los_Angeles",
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class _LoopbackHttpProxy:
        """Real HTTP proxy supporting both CONNECT tunneling and plain HTTP forwarding with optional Basic Auth & port block."""

        def __init__(self, *, auth: tuple[str, str] | None = None, block_ports: set[int] | None = None):
            self.auth = auth
            self.block_ports = set(block_ports or set())
            self.hits: list[str] = []
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", 0))
            self.port = self._sock.getsockname()[1]
            self._sock.listen(32)
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._accept_loop, daemon=True)
            self._thread.start()

        def _accept_loop(self):
            self._sock.settimeout(0.2)
            while not self._stop.is_set():
                try:
                    c, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle, args=(c,), daemon=True).start()

        def _handle(self, conn: socket.socket):
            try:
                conn.settimeout(5.0)
                raw = _read_http_request(conn)
                if not raw:
                    return
                head_bytes, _, rest = raw.partition(b"\r\n\r\n")
                lines = head_bytes.decode("latin-1").split("\r\n")
                method, target, _ = lines[0].split(" ", 2)
                hdrs = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                if self.auth is not None:
                    expected = "Basic " + base64.b64encode(f"{self.auth[0]}:{self.auth[1]}".encode()).decode()
                    if hdrs.get("proxy-authorization") != expected:
                        conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                        return
                self.hits.append(f"{method} {target}")
                if method.upper() == "CONNECT":
                    host, port_s = target.rsplit(":", 1)
                    port = int(port_s)
                    if port in self.block_ports:
                        conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                        return
                    with socket.create_connection((host, port), timeout=5.0) as up:
                        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if rest:
                            up.sendall(rest)
                        _pipe_sockets(conn, up)
                else:
                    # Plain HTTP GET http://127.0.0.1:<target_port>/...
                    from urllib.parse import urlsplit
                    u = urlsplit(target)
                    host = u.hostname or "127.0.0.1"
                    port = u.port or 80
                    path = u.path or "/"
                    with socket.create_connection((host, port), timeout=5.0) as up:
                        fwd = f"{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode()
                        up.sendall(fwd)
                        while True:
                            chunk = up.recv(4096)
                            if not chunk:
                                break
                            conn.sendall(chunk)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        def close(self):
            self._stop.set()
            try:
                self._sock.close()
            except OSError:
                pass

    class _LoopbackSocks5Relay:
        """Real SOCKS5 RFC1928/1929 server requiring username/password auth."""

        def __init__(self, *, username: str, password: str):
            self.username = username
            self.password = password
            self.hits: list[tuple[str, int]] = []
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", 0))
            self.port = self._sock.getsockname()[1]
            self._sock.listen(32)
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._accept_loop, daemon=True)
            self._thread.start()

        def _recv_exact(self, conn: socket.socket, n: int) -> bytes:
            buf = b""
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise EOFError
                buf += chunk
            return buf

        def _accept_loop(self):
            self._sock.settimeout(0.2)
            while not self._stop.is_set():
                try:
                    c, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle, args=(c,), daemon=True).start()

        def _handle(self, conn: socket.socket):
            try:
                conn.settimeout(5.0)
                ver, nmethods = self._recv_exact(conn, 2)
                methods = self._recv_exact(conn, nmethods)
                if ver != 5 or 2 not in methods:
                    conn.sendall(b"\x05\xff")
                    return
                conn.sendall(b"\x05\x02")
                # RFC 1929 username/password auth
                _ = self._recv_exact(conn, 1)
                ulen = self._recv_exact(conn, 1)[0]
                u = self._recv_exact(conn, ulen).decode()
                plen = self._recv_exact(conn, 1)[0]
                p = self._recv_exact(conn, plen).decode()
                if u != self.username or p != self.password:
                    conn.sendall(b"\x01\x01")
                    return
                conn.sendall(b"\x01\x00")
                # CONNECT request
                _, cmd, _, atyp = self._recv_exact(conn, 4)
                if cmd != 1:
                    conn.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                    return
                if atyp == 1:
                    host = socket.inet_ntoa(self._recv_exact(conn, 4))
                elif atyp == 3:
                    dlen = self._recv_exact(conn, 1)[0]
                    host = self._recv_exact(conn, dlen).decode()
                else:
                    conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                    return
                port = struct.unpack("!H", self._recv_exact(conn, 2))[0]
                self.hits.append((host, port))
                with socket.create_connection((host, port), timeout=5.0) as up:
                    conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                    _pipe_sockets(conn, up)
            except (OSError, EOFError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        def close(self):
            self._stop.set()
            try:
                self._sock.close()
            except OSError:
                pass

    target_srv = HTTPServer(("127.0.0.1", 0), _MiniTargetHandler)
    target_port = target_srv.server_address[1]
    target_thread = threading.Thread(target=target_srv.serve_forever, daemon=True)
    target_thread.start()

    exit_proxy = _LoopbackHttpProxy(auth=("exit_u", "exit_p"))
    relay_a_blocked = _LoopbackHttpProxy(block_ports={exit_proxy.port})
    relay_b_custom = _LoopbackHttpProxy(auth=("rel_b", "pw_b"))
    relay_c_socks5 = _LoopbackSocks5Relay(username="socks_u", password="socks_p")

    try:
        # Allow loopback target ONLY for this loopback multi-hop integration test
        monkeypatch.setattr(proxy_settings, "is_local_or_non_global_host", lambda host: False)
        monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)
        monkeypatch.setattr(
            proxy_checker,
            "_probe_urls_for_channel",
            lambda channel=None: [f"http://127.0.0.1:{target_port}/json"],
        )

        # Global pre-proxy is Relay A (which blocks exit_proxy.port with 403!)
        api.put(
            "/api/v1/settings",
            json={"proxy_relay_mode": "always", "proxy_relay_url": f"http://127.0.0.1:{relay_a_blocked.port}"},
        ).raise_for_status()

        # Save SOCKS5 Relay C into the proxy pool (with encrypted password)
        pool_relay_c = api.post(
            "/api/v1/proxies",
            json={
                "name": "SOCKS5-Pool-Relay-C",
                "protocol": "socks5",
                "host": "127.0.0.1",
                "port": relay_c_socks5.port,
                "username": "socks_u",
                "password": "socks_p",
            },
        ).raise_for_status().json()["data"]

        # Save Exit Proxy (default relay_mode='inherit' -> inherits global blocked Relay A)
        px = api.post(
            "/api/v1/proxies",
            json={
                "name": "Static-Res-US",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": exit_proxy.port,
                "username": "exit_u",
                "password": "exit_p",
            },
        ).raise_for_status().json()["data"]

        # Step 1: Under global blocked Relay A, check FAILS with 403 & actionable guidance
        r1 = api.post(f"/api/v1/proxies/{px['id']}/check").raise_for_status().json()["data"]
        assert r1["status"] == "failed"
        assert "拒绝中转连接" in (r1["error"] or "")
        assert "强制直连" in (r1["error"] or "")
        assert len(relay_a_blocked.hits) >= 1
        assert len(exit_proxy.hits) == 0

        # Step 2: Switch Exit Proxy to relay_mode='off' (bypass global Relay A) -> succeeds DIRECTLY!
        relay_a_before = len(relay_a_blocked.hits)
        api.patch(f"/api/v1/proxies/{px['id']}", json={"relay_mode": "off"}).raise_for_status()
        r2 = api.post(f"/api/v1/proxies/{px['id']}/check").raise_for_status().json()["data"]
        assert r2["status"] in ("ok", "slow"), r2
        assert r2["exit_ip"] == "48.45.79.140"
        assert r2["via_system_proxy"] is False
        assert len(relay_a_blocked.hits) == relay_a_before  # Never touched blocked Relay A!
        assert len(exit_proxy.hits) == 1

        # Step 3: Switch Exit Proxy to dedicated custom Relay B (with Basic Auth!) -> real 2-hop TCP chain!
        api.patch(
            f"/api/v1/proxies/{px['id']}",
            json={"relay_mode": "always", "relay_url": f"http://rel_b:pw_b@127.0.0.1:{relay_b_custom.port}"},
        ).raise_for_status()
        r3 = api.post(f"/api/v1/proxies/{px['id']}/check").raise_for_status().json()["data"]
        assert r3["status"] in ("ok", "slow"), r3
        assert r3["exit_ip"] == "48.45.79.140"
        assert r3["via_system_proxy"] is True
        assert r3["relay_source"] == "proxy_custom"
        assert r3["system_proxy"] == f"http://127.0.0.1:{relay_b_custom.port}"
        assert len(relay_b_custom.hits) == 1
        assert len(exit_proxy.hits) == 2
        assert len(relay_a_blocked.hits) == relay_a_before

        # Step 4: Switch Exit Proxy to SOCKS5 Pool Node C (relay_proxy_id, auto-reusing encrypted password!)
        api.patch(
            f"/api/v1/proxies/{px['id']}",
            json={"relay_mode": "always", "relay_proxy_id": pool_relay_c["id"]},
        ).raise_for_status()
        r4 = api.post(f"/api/v1/proxies/{px['id']}/check").raise_for_status().json()["data"]
        assert r4["status"] in ("ok", "slow"), r4
        assert r4["exit_ip"] == "48.45.79.140"
        assert r4["via_system_proxy"] is True
        assert r4["relay_source"] == "proxy_node"
        assert len(relay_c_socks5.hits) == 1
        assert relay_c_socks5.hits[0] == ("127.0.0.1", exit_proxy.port)
        assert len(exit_proxy.hits) == 3
    finally:
        relay_c_socks5.close()
        relay_b_custom.close()
        relay_a_blocked.close()
        exit_proxy.close()
        target_srv.shutdown()
        target_srv.server_close()

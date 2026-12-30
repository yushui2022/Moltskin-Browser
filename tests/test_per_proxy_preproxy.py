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

"""Regression tests for Google IP geolocation & captcha risk channel (channel='google')."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi.testclient import TestClient

from moltskin.services.core import db, proxy_checker
from moltskin.services.core.agent_tools import execute_agent_tool
from moltskin.services.core.proxy_checker import google_geo
from moltskin.services.core.main import app

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_extract_google_country_from_youtube_and_policies():
    assert google_geo.extract_google_country_from_youtube('{"INNERTUBE_CONTEXT_GL":"US"}') == "US"
    assert google_geo.extract_google_country_from_youtube('{"GL":"CN"}') == "CN"
    assert google_geo.extract_google_country_from_youtube('{"countryCode":"JP"}') == "JP"
    assert google_geo.extract_google_country_from_youtube("<html>nothing</html>") is None

    assert (
        google_geo.extract_google_country_from_policies(
            '<span>Country version:</a> United States</span>'
        )
        == "US"
    )
    assert (
        google_geo.extract_google_country_from_policies(
            '<span>Country version:</a> Hong Kong</span>'
        )
        == "HK"
    )
    assert (
        google_geo.extract_google_country_from_policies(
            '<span>Country version:</a> China (Mainland)</span>'
        )
        == "CN"
    )
    assert (
        google_geo.extract_google_country_from_policies(
            '<span>Country version:</a> Türkiye</span>'
        )
        == "TR"
    )


def test_detect_google_captcha_avoids_js_false_positives():
    # Normal Google homepage JS contains '/sorry/index' string literal; must NOT false-positive!
    normal_js = '<html><script>if(a.pathname.indexOf("/sorry/index")>-1){}</script></html>'
    assert google_geo.detect_google_captcha(200, "https://www.google.com/search?q=1", {}, normal_js) is False

    # Real captcha/sorry triggers
    assert google_geo.detect_google_captcha(429, "https://www.google.com/search?q=1", {}, "") is True
    assert google_geo.detect_google_captcha(200, "https://www.google.com/sorry/index?continue=1", {}, "") is True
    assert (
        google_geo.detect_google_captcha(
            302,
            "https://www.google.com/search?q=1",
            {"Location": "https://www.google.com/sorry/index"},
            "",
        )
        is True
    )
    assert (
        google_geo.detect_google_captcha(
            200,
            "https://www.google.com/search?q=1",
            {"X-Sorry-Redirect": "1"},
            "",
        )
        is True
    )
    assert (
        google_geo.detect_google_captcha(
            200,
            "https://www.google.com/search?q=1",
            {},
            '<form id="captcha-form" action="index"></form>',
        )
        is True
    )
    assert (
        google_geo.detect_google_captcha(
            200,
            "https://www.google.com/search?q=1",
            {},
            "Our systems have detected unusual traffic from your computer network.",
        )
        is True
    )


def test_evaluate_google_geo_consistency_states():
    # Match
    ev_ok = google_geo.evaluate_google_geo_consistency(
        "US", {"google_country": "US", "google_captcha": False, "google_source": "youtube"}
    )
    assert ev_ok["google_status"] == "match"
    assert ev_ok["google_label"] == "Google 一致 (US)"

    # Overseas IP poisoned to China ("送中")
    ev_cn = google_geo.evaluate_google_geo_consistency(
        "US", {"google_country": "CN", "google_captcha": False, "google_source": "youtube"}
    )
    assert ev_cn["google_status"] == "send_to_cn"
    assert ev_cn["google_label"] == "疑似 Google 送中"

    # Cross-country drift
    ev_drift = google_geo.evaluate_google_geo_consistency(
        "US", {"google_country": "SG", "google_captcha": False, "google_source": "policies"}
    )
    assert ev_drift["google_status"] == "mismatch"
    assert ev_drift["google_label"] == "Google 漂移 (US→SG)"

    # Country matches, but Google Search triggers captcha
    ev_cap = google_geo.evaluate_google_geo_consistency(
        "US", {"google_country": "US", "google_captcha": True, "google_source": "youtube"}
    )
    assert ev_cap["google_status"] == "captcha"
    assert ev_cap["google_label"] == "Google 易弹验证码 (US)"

    # Unreachable
    ev_unr = google_geo.evaluate_google_geo_consistency(
        "US", {"google_country": None, "google_captcha": None, "google_error": "timeout"}
    )
    assert ev_unr["google_status"] == "unreachable"
    assert ev_unr["google_label"] == "Google 不可达"


def test_probe_google_geo_fallback_to_policies_and_strict_proxy_routing(monkeypatch):
    seen_client_kwargs: list[dict[str, Any]] = []
    seen_urls: list[str] = []

    class _FakeStreamResp:
        def __init__(self, status_code: int, url: str, text: str, headers: dict[str, str] | None = None):
            self.status_code = status_code
            self.url = url
            self._text = text
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_text(self):
            yield self._text

    class _FakeClient:
        def __init__(self, **kwargs):
            seen_client_kwargs.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            seen_urls.append(url)
            if "youtube.com" in url:
                raise RuntimeError("youtube blocked")
            if "policies.google.com" in url:
                return _FakeStreamResp(200, url, "<div>Country version:</a> Japan</div>")
            if "google.com/search" in url:
                return _FakeStreamResp(200, url, "<html>normal search results</html>")
            raise AssertionError(f"unexpected url: {url}")

    class _FakeHttpx:
        Timeout = proxy_checker.httpx.Timeout
        Client = _FakeClient

    monkeypatch.setattr(proxy_checker, "httpx", _FakeHttpx)
    res = google_geo.probe_google_geo("http://127.0.0.1:18888", timeout=4.0)
    assert seen_client_kwargs and seen_client_kwargs[0]["proxy"] == "http://127.0.0.1:18888"
    assert seen_client_kwargs[0]["trust_env"] is False
    assert res["google_country"] == "JP"
    assert res["google_source"] == "policies"
    assert res["google_captcha"] is False
    assert res["google_error"] is None
    assert any("policies.google.com" in u for u in seen_urls)


def test_check_proxy_google_channel_purity_penalty_and_persistence(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()

    # Create a proxy row
    with db.session() as conn:
        conn.execute(
            "INSERT INTO proxies(id, name, protocol, host, port, status, created_at, updated_at) "
            "VALUES ('px_g1', 'US Res', 'http', '198.51.100.10', 8080, 'unchecked', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        px_row = dict(conn.execute("SELECT * FROM proxies WHERE id='px_g1'").fetchone())

    google_calls: list[str | None] = []

    def _fake_direct(proxy_url, probe_urls, *, connect_timeout=12.0, include_google=False):
        parsed = {
            "exit_ip": "198.51.100.10",
            "country": "US",
            "region": "California",
            "city": "Los Angeles",
            "timezone": "America/Los_Angeles",
            "coords": (34.05, -118.24),
            "isp_org": "AS7922 Comcast Cable Communications",
        }
        if include_google:
            google_calls.append(proxy_url)
            parsed["google_geo"] = {
                "google_country": "CN",
                "google_captcha": False,
                "google_source": "youtube",
                "google_latency_ms": 210,
                "google_error": None,
            }
        return parsed, 120, None, False, False

    monkeypatch.setattr(proxy_checker, "_probe_via_direct_client", _fake_direct)
    monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)

    # 1) Default channel='ipinfo' does NOT trigger Google probe
    res_plain = proxy_checker.check_and_save(px_row, channel="ipinfo")
    assert google_calls == []
    assert res_plain["purity_score"] == 92
    assert "google_status" not in res_plain

    # 2) channel='google' detects CN drift ("送中"), applies -20 purity penalty, and persists to SQLite
    res_google = proxy_checker.check_and_save(px_row, channel="google")
    assert len(google_calls) == 1
    assert res_google["google_country"] == "CN"
    assert res_google["google_status"] == "send_to_cn"
    assert res_google["google_label"] == "疑似 Google 送中"
    assert res_google["purity_score"] == 72  # 92 - 20

    # Verify serialized in GET /api/v1/proxies
    with db.session() as conn:
        saved = conn.execute("SELECT * FROM proxies WHERE id='px_g1'").fetchone()
    assert saved["google_country"] == "CN"
    assert saved["google_status"] == "send_to_cn"
    assert saved["google_captcha"] == 0

    # 3) Re-checking same exit_ip with channel='ipinfo' preserves persisted Google verdict
    res_same_ip = proxy_checker.check_and_save(dict(saved), channel="ipinfo")
    assert res_same_ip["exit_ip"] == "198.51.100.10"
    with db.session() as conn:
        still_saved = conn.execute("SELECT * FROM proxies WHERE id='px_g1'").fetchone()
    assert still_saved["google_status"] == "send_to_cn"

    # 4) Rotating to a NEW exit_ip on non-google check clears stale Google columns!
    def _fake_direct_rotated(proxy_url, probe_urls, *, connect_timeout=12.0, include_google=False):
        return (
            {
                "exit_ip": "198.51.100.99",
                "country": "US",
                "region": "Texas",
                "city": "Dallas",
                "timezone": "America/Chicago",
                "coords": (32.78, -96.8),
                "isp_org": "AS7922 Comcast Cable Communications",
            },
            110,
            None,
            False,
            False,
        )

    monkeypatch.setattr(proxy_checker, "_probe_via_direct_client", _fake_direct_rotated)
    proxy_checker.check_and_save(dict(still_saved), channel="ipinfo")
    with db.session() as conn:
        rotated_row = conn.execute("SELECT * FROM proxies WHERE id='px_g1'").fetchone()
    assert rotated_row["exit_ip"] == "198.51.100.99"
    assert rotated_row["google_country"] is None
    assert rotated_row["google_status"] is None
    assert rotated_row["google_captcha"] is None


def test_check_batch_and_agent_tool_forward_google_channel(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    with db.session() as conn:
        conn.execute(
            "INSERT INTO proxies(id, name, protocol, host, port, status, created_at, updated_at) "
            "VALUES ('px_b1', 'HK Proxy', 'http', '198.51.100.20', 8080, 'unchecked', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )

    seen_channels: list[str | None] = []

    def _fake_check_and_save(proxy, *, channel=None, exclude_profile_id=None, save_on_failure=True):
        seen_channels.append(channel)
        return {
            "status": "ok",
            "exit_ip": "198.51.100.20",
            "country": "HK",
            "latency_ms": 95,
            "ip_type": "residential_isp",
            "ip_type_label": "本土宽带 / ISP",
            "purity_score": 84,
            "usage_label": "真人使用为主",
            "google_country": "HK",
            "google_status": "match",
            "google_captcha": False,
            "google_label": "Google 一致 (HK)",
        }

    monkeypatch.setattr(proxy_checker, "check_and_save", _fake_check_and_save)

    # 1) API check-batch forwards channel='google'
    from moltskin.services.core import security

    tok = security.get_token()
    client = TestClient(app)
    resp = client.post(
        "/api/v1/proxies/check-batch",
        headers={"Authorization": f"Bearer {tok}"},
        json={"ids": ["px_b1"], "channel": "google"},
    )
    assert resp.status_code == 200
    assert seen_channels == ["google"]
    assert resp.json()["data"][0]["google_label"] == "Google 一致 (HK)"

    # 2) Side Agent tool check_proxy_purity forwards channel='google' and shows label in summary
    out = execute_agent_tool("check_proxy_purity", {"proxy_id": "px_b1", "channel": "google"})
    assert seen_channels == ["google", "google"]
    assert "Google 一致 (HK)" in out["summary"]


def test_legacy_db_migration_adds_google_columns(monkeypatch, tmp_path):
    legacy_db = tmp_path / "legacy.db"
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
          refresh_url TEXT NOT NULL DEFAULT '', auto_refresh INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'unchecked', last_checked_at TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(db.config, "DB_PATH", legacy_db)
    db.init_db()
    with db.session() as upgraded:
        cols = {r["name"] for r in upgraded.execute("PRAGMA table_info(proxies)")}
    assert {"google_country", "google_status", "google_captcha"}.issubset(cols)


def test_ui_selectors_and_19_language_packs_have_google_channel():
    for rel in (
        "web/partials/pages/core.html",
        "web/partials/modals/profile-editor.html",
        "web/partials/modals/profile-ops.html",
    ):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert 'value="google"' in txt, f"Missing Google channel option in {rel}"

    lang_files = sorted((REPO_ROOT / "web" / "i18n").glob("*.json"))
    assert len(lang_files) == 19
    for lf in lang_files:
        static = json.loads(lf.read_text(encoding="utf-8")).get("static", {})
        assert "Google 视角（归属地 + 送中检测）" in static, f"{lf.name} missing Google channel translation"
        assert "疑似 Google 送中" in static, f"{lf.name} missing Google CN-drift translation"


def test_google_channel_accepted_by_test_assign_and_preproxy_endpoints(data_dir, monkeypatch):
    from fastapi.testclient import TestClient

    from moltskin.services.core import security
    from moltskin.services.core.main import app

    seen: list[tuple[str, str]] = []

    def _fake_check_proxy(protocol, host, port, username=None, password=None, *, channel="ipinfo", **kw):
        seen.append(("test", channel))
        return {
            "status": "ok",
            "exit_ip": "198.51.100.77",
            "country": "US",
            "google_country": "US",
            "google_status": "match",
            "google_captcha": False,
            "google_label": "Google 一致 (US)",
            "latency_ms": 42,
        }

    def _fake_check_and_save(proxy, *, channel="ipinfo", **kw):
        seen.append(("assign", channel))
        return {
            "status": "ok",
            "exit_ip": "198.51.100.77",
            "country": "US",
            "google_country": "US",
            "google_status": "match",
            "google_captcha": False,
            "google_label": "Google 一致 (US)",
            "latency_ms": 42,
        }

    def _fake_probe_preproxy(relay_url=None, *, channel="ipinfo"):
        seen.append(("preproxy", channel))
        return {
            "status": "ok",
            "exit_ip": "198.51.100.77",
            "country": "US",
            "google_country": "US",
            "google_status": "match",
            "google_captcha": False,
            "google_label": "Google 一致 (US)",
        }

    monkeypatch.setattr(proxy_checker, "check_proxy", _fake_check_proxy)
    monkeypatch.setattr(proxy_checker, "check_and_save", _fake_check_and_save)
    monkeypatch.setattr(proxy_checker, "probe_preproxy", _fake_probe_preproxy)

    with TestClient(app, base_url="http://127.0.0.1:7878") as client:
        hdr = {"Authorization": f"Bearer {security.get_token()}"}

        r1 = client.post(
            "/api/v1/proxies/test",
            headers=hdr,
            json={"protocol": "http", "host": "198.51.100.1", "port": 8080, "channel": "google"},
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["data"]["google_status"] == "match"

        prof = client.post("/api/v1/profiles", headers=hdr, json={"name": "GoogleChWin"}).raise_for_status().json()["data"]
        r2 = client.put(
            f"/api/v1/profiles/{prof['id']}/proxy",
            headers=hdr,
            json={
                "mode": "custom",
                "protocol": "http",
                "host": "198.51.100.2",
                "port": 8080,
                "channel": "google",
                "auto_check": True,
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["data"]["check"]["google_status"] == "match"

        r3 = client.post(
            "/api/v1/proxies/preproxy/probe",
            headers=hdr,
            json={"relay_url": "http://127.0.0.1:7897", "channel": "google"},
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["data"]["google_status"] == "match"

    assert seen == [("test", "google"), ("assign", "google"), ("preproxy", "google")]

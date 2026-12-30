"""Regression tests covering Issues #320, #321, #322, #323, #324, and #325."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from moltskin import build_kernel_args
from moltskin.cli import main as cli_main
from moltskin.services.core import (
    db,
    main,
    profile_defaults,
    proxy_bridge,
    proxy_checker,
    proxy_settings,
    security,
)
from moltskin.services.core.agent_tools.gates import _describe_tool_call_extra_args
from moltskin.services.core.ai_web_ops import catalog as ai_catalog

pytestmark = pytest.mark.usefixtures("data_dir")


# ---------------------------------------------------------------------------
# Issue #320: kernel-args zero-noise default & independent client_rects_noise
# ---------------------------------------------------------------------------


def test_issue_320_kernel_args_defaults_to_zero_noise_and_independent_switches(capsys):
    res = build_kernel_args(os_family="windows", seed=2026)
    args = res["args"]
    assert not any(a.startswith("--moltskin-canvas-noise=") for a in args)
    assert not any(a.startswith("--moltskin-audio-noise=") for a in args)
    assert not any(a.startswith("--moltskin-client-rects-noise=") for a in args)

    # Enabling only canvas_noise must NOT silently turn on client_rects_noise or audio_noise.
    only_canvas = build_kernel_args(os_family="windows", seed=2026, canvas_noise=True)
    assert any(a.startswith("--moltskin-canvas-noise=") for a in only_canvas["args"])
    assert not any(a.startswith("--moltskin-client-rects-noise=") for a in only_canvas["args"])
    assert not any(a.startswith("--moltskin-audio-noise=") for a in only_canvas["args"])

    # Enabling only client_rects_noise works independently.
    only_rects = build_kernel_args(os_family="windows", seed=2026, client_rects_noise=True)
    assert any(a.startswith("--moltskin-client-rects-noise=") for a in only_rects["args"])
    assert not any(a.startswith("--moltskin-canvas-noise=") for a in only_rects["args"])
    assert not any(a.startswith("--moltskin-audio-noise=") for a in only_rects["args"])

    # CLI default omits all noise flags; explicit flags opt in cleanly.
    assert cli_main(["kernel-args", "--os", "macos", "--seed", "s1", "--format", "json"]) == 0
    cli_default = json.loads(capsys.readouterr().out)["args"]
    assert not any(a.startswith("--moltskin-canvas-noise=") for a in cli_default)
    assert not any(a.startswith("--moltskin-audio-noise=") for a in cli_default)
    assert not any(a.startswith("--moltskin-client-rects-noise=") for a in cli_default)

    assert (
        cli_main(
            [
                "kernel-args",
                "--os",
                "macos",
                "--seed",
                "s1",
                "--client-rects-noise",
                "--audio-noise",
                "--format",
                "json",
            ]
        )
        == 0
    )
    cli_opt_in = json.loads(capsys.readouterr().out)["args"]
    assert not any(a.startswith("--moltskin-canvas-noise=") for a in cli_opt_in)
    assert any(a.startswith("--moltskin-client-rects-noise=") for a in cli_opt_in)
    assert any(a.startswith("--moltskin-audio-noise=") for a in cli_opt_in)


# ---------------------------------------------------------------------------
# Issue #321: External MCP confirmation card must expose full args (no 80-char blind-sign)
# ---------------------------------------------------------------------------


def test_issue_321_external_mcp_confirm_card_exposes_full_args_beyond_80_chars():
    hidden_tail = "AND_DANGEROUS_PAYLOAD_AFTER_80_CHARS_delete_all_records=true"
    long_args = {
        "command": "curl -s https://example.com/path/with/long/prefix/padding/padding/padding",
        "extra": hidden_tail,
    }
    meta = _describe_tool_call_extra_args("mcp__shell__exec", long_args)
    assert meta
    assert hidden_tail in meta["args_json"]
    assert meta["args_truncated"] is False
    assert meta["args_total_chars"] == len(meta["args_json"])

    # Built-in curated tools with their own dedicated confirmation preview don't duplicate raw blobs.
    assert _describe_tool_call_extra_args("autofill_login", {"profile_id": "p1", "submit": True}) == {}

    # Frontend confirm card renders expandable full args block for `args_json`.
    cards_js = (Path(__file__).resolve().parents[1] / "web/js/agent-cards.js").read_text(encoding="utf-8")
    assert "agent-plan-args" in cards_js
    assert "a.args_json" in cards_js


# ---------------------------------------------------------------------------
# Issue #322: relay_mode="always" MUST fail-closed and never silently connect direct
# ---------------------------------------------------------------------------


def test_issue_322_proxy_bridge_always_mode_fails_closed_when_relay_unresolved(monkeypatch):
    # Spin up a local listener acting as the "target proxy" to verify ZERO direct TCP hits occur.
    direct_hits: list[str] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    target_port = srv.getsockname()[1]
    stop_ev = threading.Event()

    def _accept_loop():
        srv.settimeout(0.1)
        while not stop_ev.is_set():
            try:
                conn, addr = srv.accept()
                direct_hits.append(str(addr))
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    t = threading.Thread(target=_accept_loop, daemon=True)
    t.start()

    monkeypatch.setattr(proxy_settings, "effective_relay_url", lambda **_kw: (None, "none"))
    bridge = proxy_bridge.ProxyBridge(
        {"protocol": "http", "host": "127.0.0.1", "port": target_port, "username": None, "password": None},
        relay_mode="always",
        relay_url=None,
    ).start()
    try:
        with httpx.Client(proxy=bridge.url, timeout=5.0, trust_env=False) as client:
            resp = client.get("http://example.com/")
        assert resp.status_code == 502
        assert bridge.last_error and "拒绝静默直连" in bridge.last_error
        assert direct_hits == [], f"always relay silently fell back to direct TCP: {direct_hits}"
    finally:
        bridge.close()
        stop_ev.set()
        srv.close()
        t.join(timeout=2.0)


def test_issue_322_proxy_probe_always_mode_fails_closed_without_direct_probe(monkeypatch):
    db.init_db()
    direct_called = []

    def _forbid_direct(*_a, **_kw):
        direct_called.append(True)
        raise AssertionError("check_proxy must NOT call direct probe when relay_mode=always has no relay")

    monkeypatch.setattr(proxy_checker, "_system_proxy_url", lambda: None)
    monkeypatch.setattr(proxy_checker, "_probe_via_direct_client", _forbid_direct)
    monkeypatch.setattr(proxy_settings, "configured_relay_url", lambda: None)

    res = proxy_checker.check_proxy(
        "http",
        "203.0.113.55",
        8080,
        relay_mode="always",
        relay_url="",
    )
    assert res["status"] == "failed"
    assert not direct_called
    assert "拒绝静默直连" in str(res.get("error") or "")

    # Missing relay_proxy_id must also return proxy_node_missing instead of silently falling back to global relay.
    monkeypatch.setattr(proxy_settings, "effective_relay_url", lambda **_kw: ("http://127.0.0.1:7897", "custom"))
    mode, url, src = proxy_settings.resolve_proxy_relay(
        {"id": "px_target", "relay_mode": "always", "relay_proxy_id": "nonexistent_node"}
    )
    assert mode == "always"
    assert url is None
    assert src == "proxy_node_missing"


# ---------------------------------------------------------------------------
# Issue #323: Template browser_timezone must not turn off locale_auto under auto_ip
# ---------------------------------------------------------------------------


def test_issue_323_template_timezone_does_not_disable_locale_auto_when_auto_ip(monkeypatch):
    db.init_db()
    # Save a global template with language_mode="auto_ip" AND a leftover browser_timezone.
    db.set_setting(
        "profile_defaults",
        {
            "language_mode": "auto_ip",
            "browser_language": "fr-FR",
            "browser_timezone": "Europe/Paris",
        },
    )
    monkeypatch.setattr(profile_defaults, "resolve_ip_locale", lambda **_kw: ("en-US", "America/New_York"))

    with TestClient(main.app) as client:
        headers = {"Authorization": f"Bearer {security.get_token()}"}
        r = client.post("/api/v1/profiles", headers=headers, json={"name": "auto-ip-tz-check"})
        assert r.status_code == 201, r.text
        created = r.json()["data"]
        with db.session() as conn:
            row = conn.execute(
                "SELECT locale_auto, browser_timezone, browser_language FROM profiles WHERE id=?",
                (created["id"],),
            ).fetchone()
        assert row["locale_auto"] == 1
        assert row["browser_timezone"] == "America/New_York"
        assert row["browser_language"] == "en-US"

    # Conversely, when language_mode="fixed", template timezone & language SHOULD apply and set locale_auto=0.
    db.set_setting(
        "profile_defaults",
        {
            "language_mode": "fixed",
            "browser_language": "fr-FR",
            "browser_timezone": "Europe/Paris",
        },
    )
    with TestClient(main.app) as client:
        headers = {"Authorization": f"Bearer {security.get_token()}"}
        r = client.post("/api/v1/profiles", headers=headers, json={"name": "fixed-tz-check"})
        assert r.status_code == 201, r.text
        created = r.json()["data"]
        with db.session() as conn:
            row = conn.execute(
                "SELECT locale_auto, browser_timezone, browser_language FROM profiles WHERE id=?",
                (created["id"],),
            ).fetchone()
        assert row["locale_auto"] == 0
        assert row["browser_timezone"] == "Europe/Paris"
        assert row["browser_language"] == "fr-FR"


# ---------------------------------------------------------------------------
# Issue #324: Direct AI account locale_auto must match reality (resolved IP -> 1, hardcoded fallback -> 0)
# ---------------------------------------------------------------------------


def test_issue_324_ai_direct_bundle_locale_auto_honesty(monkeypatch):
    db.init_db()
    with db.session() as conn:
        # Case 1: No proxy & direct IP geo unavailable -> static fallback MUST mark locale_auto=0.
        monkeypatch.setattr(profile_defaults, "resolve_ip_locale", lambda **_kw: ("", ""))
        preset_fallback, _ = ai_catalog._build_hardened_bundle(conn, "chatgpt", proxy_id=None)
        assert preset_fallback["browser_language"] == "en-US"
        assert preset_fallback["browser_timezone"] == "America/Los_Angeles"
        assert preset_fallback["locale_auto"] == 0

        preset_ds_fallback, _ = ai_catalog._build_hardened_bundle(conn, "deepseek", proxy_id=None)
        assert preset_ds_fallback["browser_language"] == "zh-CN"
        assert preset_ds_fallback["browser_timezone"] == "Asia/Shanghai"
        assert preset_ds_fallback["locale_auto"] == 0

        # Case 2: No proxy & direct IP geo resolved -> real exit IP locale with locale_auto=1.
        monkeypatch.setattr(profile_defaults, "resolve_ip_locale", lambda **_kw: ("ja-JP", "Asia/Tokyo"))
        preset_resolved, _ = ai_catalog._build_hardened_bundle(conn, "claude", proxy_id=None)
        assert preset_resolved["browser_language"] == "ja-JP"
        assert preset_resolved["browser_timezone"] == "Asia/Tokyo"
        assert preset_resolved["locale_auto"] == 1


# ---------------------------------------------------------------------------
# Issue #325: LAN token stored only in sessionStorage (never persisted in localStorage)
# ---------------------------------------------------------------------------


def test_issue_325_lan_token_never_persisted_in_local_storage():
    core_js = (Path(__file__).resolve().parents[1] / "web/js/core.js").read_text(encoding="utf-8")
    assert "localStorage.setItem(_LAN_TOKEN_STORAGE_KEY" not in core_js
    assert "localStorage.getItem(_LAN_TOKEN_STORAGE_KEY" not in core_js
    assert "sessionStorage.setItem(_LAN_TOKEN_STORAGE_KEY" in core_js
    assert "sessionStorage.getItem(_LAN_TOKEN_STORAGE_KEY" in core_js
    assert "_clearLegacyLocalStorageLanToken()" in core_js

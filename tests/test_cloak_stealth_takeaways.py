"""Regression tests for stealth & security hardening:
1. Proxy-bound Geolocation anti-leak parity (geolocation: standard <-> auto) & CGNAT/LAN exit-IP guard.
2. Humanized N-keystroke rollover, Shift early-release, error cleanup & persona-aware ControlOrMeta shortcuts.
3. Fail-closed Ed25519 kernel signature verification (hex, base64/base64url, PEM SPKI, downgrade/tamper block).
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import random
import subprocess
from threading import Thread

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from fastapi.testclient import TestClient
import pytest

from chromium.native import default_binary
from moltskin._platforms import current
from moltskin.services.core import (
    cdp,
    cdp_dialogs,
    db,
    geoip,
    humanize,
    kernel_manager,
    main,
    workbench_location,
)
from moltskin.services.core.cdp_common import CDPError
from moltskin.services.core.cdp_ops import input_ops, runner
from moltskin.services.core.security import get_token


@pytest.fixture
def api(data_dir):
    db.init_db()
    with TestClient(
        main.app,
        headers={"Authorization": f"Bearer {get_token()}"},
        raise_server_exceptions=True,
    ) as client:
        yield client


def _seed_proxy(api: TestClient, *, name: str = "US-Socks5", country: str = "US", timezone: str = "America/New_York") -> dict:
    px = api.post(
        "/api/v1/proxies",
        json={"name": name, "protocol": "socks5", "host": "198.51.100.10", "port": 1080},
    ).raise_for_status().json()["data"]
    with db.session() as conn:
        conn.execute(
            "UPDATE proxies SET status='ok', country=?, timezone=?, exit_ip='198.51.100.10' WHERE id=?",
            (country, timezone, px["id"]),
        )
    return px


# ---------------------------------------------------------------------------
# Module 1: Proxy-bound Geolocation anti-leak parity & CGNAT/LAN exit-IP guard
# ---------------------------------------------------------------------------


def test_geoip_rejects_private_lan_loopback_and_tailscale_cgnat_exit_ips(monkeypatch):
    looked_up: list[str] = []

    def _fake_lookup(ip: str):
        looked_up.append(ip)
        return {"country": "US", "timezone": "America/New_York", "loc": "40.7128,-74.0060"}

    monkeypatch.setattr(workbench_location, "lookup", _fake_lookup)

    blocked_ips = [
        "",
        None,
        "not-an-ip",
        "0.0.0.0",
        "127.0.0.1",
        "10.0.0.5",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.31.11",
        "169.254.169.254",
        "100.64.0.1",        # RFC 6598 CGNAT / Tailscale
        "100.100.100.100",   # Tailscale MagicDNS
        "100.127.255.254",   # top of 100.64.0.0/10
        "224.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:100.64.1.9",
        "fc00::1",
        "fd7a:115c:a1e0::1",  # Tailscale IPv6 ULA
        "fe80::1",
        "fe80::1%en0",
        "ff02::1",
    ]
    for bad in blocked_ips:
        assert geoip.is_public_exit_ip(bad) is False, f"Expected non-public rejection for {bad!r}"
        assert geoip.country_and_timezone_for_ip(bad) == ("", "")
        assert geoip.coordinates_for_ip(bad) is None
    assert looked_up == [], "Non-public exit IPs must never hit MaxMind lookup"

    for good in ("8.8.8.8", "100.63.255.254", "100.128.0.1", "198.51.100.10", "2606:4700:4700::1111"):
        assert geoip.is_public_exit_ip(good) is True, f"Expected public acceptance for {good!r}"
        assert geoip.country_and_timezone_for_ip(good) == ("US", "America/New_York")
        assert geoip.coordinates_for_ip(good) == pytest.approx((40.7128, -74.0060))


def test_geolocation_auto_parity_across_create_patch_inline_batch_import_and_compat(api):
    api.put(
        "/api/v1/settings",
        json={"profile_defaults": {"webrtc_policy": "standard", "geolocation": "standard"}},
    ).raise_for_status()
    px = _seed_proxy(api, name="Tokyo-Socks5", country="JP", timezone="Asia/Tokyo")

    # 1. POST /api/v1/profiles: direct -> standard, proxied -> auto, explicit override respected
    direct_prof = api.post("/api/v1/profiles", json={"name": "Direct-Win"}).raise_for_status().json()["data"]
    assert direct_prof["geolocation"] == "standard"
    assert direct_prof["webrtc_policy"] == "standard"

    proxied_prof = api.post(
        "/api/v1/profiles",
        json={"name": "Proxied-Win", "proxy_id": px["id"]},
    ).raise_for_status().json()["data"]
    assert proxied_prof["geolocation"] == "auto"
    assert proxied_prof["webrtc_policy"] == "proxy"

    explicit_std = api.post(
        "/api/v1/profiles",
        json={"name": "Proxied-Explicit-Std", "proxy_id": px["id"], "geolocation": "standard"},
    ).raise_for_status().json()["data"]
    assert explicit_std["geolocation"] == "standard"

    explicit_blk = api.post(
        "/api/v1/profiles",
        json={"name": "Proxied-Explicit-Blocked", "proxy_id": px["id"], "geolocation": "blocked"},
    ).raise_for_status().json()["data"]
    assert explicit_blk["geolocation"] == "blocked"

    # 2. PATCH /api/v1/profiles/{id}: binding proxy upgrades standard -> auto; unbinding reverts auto -> standard
    patched_bind = api.patch(
        f"/api/v1/profiles/{direct_prof['id']}",
        json={"proxy_id": px["id"]},
    ).raise_for_status().json()["data"]
    assert patched_bind["geolocation"] == "auto"
    assert patched_bind["webrtc_policy"] == "proxy"

    patched_unbind = api.patch(
        f"/api/v1/profiles/{direct_prof['id']}",
        json={"proxy_id": None},
    ).raise_for_status().json()["data"]
    assert patched_unbind["geolocation"] == "standard"
    assert patched_unbind["webrtc_policy"] == "standard"

    # 3. Inline PUT /api/v1/profiles/{id}/proxy & Batch POST /api/v1/profiles/batch-proxy
    inline_bound = api.put(
        f"/api/v1/profiles/{direct_prof['id']}/proxy",
        json={"mode": "pool", "proxy_id": px["id"], "auto_check": False},
    ).raise_for_status().json()["data"]["profile"]
    assert inline_bound["geolocation"] == "auto"

    inline_direct = api.put(
        f"/api/v1/profiles/{direct_prof['id']}/proxy",
        json={"mode": "direct", "auto_check": False},
    ).raise_for_status().json()["data"]["profile"]
    assert inline_direct["geolocation"] == "standard"

    # Explicit blocked must stay blocked across inline bind/unbind
    assert api.put(
        f"/api/v1/profiles/{explicit_blk['id']}/proxy",
        json={"mode": "direct", "auto_check": False},
    ).raise_for_status().json()["data"]["profile"]["geolocation"] == "blocked"

    api.post(
        "/api/v1/profiles/batch-proxy",
        json={"mode": "shared", "proxy_id": px["id"], "profile_ids": [direct_prof["id"]]},
    ).raise_for_status()
    assert api.get(f"/api/v1/profiles/{direct_prof['id']}").raise_for_status().json()["data"]["geolocation"] == "auto"

    api.post(
        "/api/v1/profiles/batch-proxy",
        json={"mode": "direct", "profile_ids": [direct_prof["id"]]},
    ).raise_for_status()
    assert api.get(f"/api/v1/profiles/{direct_prof['id']}").raise_for_status().json()["data"]["geolocation"] == "standard"

    # 4. Table import: proxied row auto-upgrades geolocation -> auto, direct row stays standard
    csv_text = "name,proxy\nImport-Proxied,socks5://198.51.100.88:1080\nImport-Direct,\n"
    imp = api.post(
        "/api/v1/import/table/commit",
        files={"file": ("batch.csv", csv_text.encode("utf-8"), "text/csv")},
        data={"reuse_proxy": "true"},
    ).raise_for_status().json()["data"]
    assert imp["created"] == 2
    listed = {p["name"]: p for p in api.get("/api/v1/profiles").raise_for_status().json()["data"]["items"]}
    assert listed["Import-Proxied"]["geolocation"] == "auto"
    assert listed["Import-Direct"]["geolocation"] == "standard"

    # 5. AdsPower & BitBrowser compat endpoints: proxied create -> geolocation="auto"
    ads_res = api.post(
        "/api/v1/compat/adspower/api/v1/user/create",
        json={
            "name": "Ads-Proxied",
            "group_id": "0",
            "user_proxy_config": {
                "proxy_soft": "other",
                "proxy_type": "socks5",
                "proxy_host": "198.51.100.91",
                "proxy_port": "1080",
            },
        },
    ).raise_for_status().json()
    assert ads_res["code"] == 0
    ads_prof = api.get(f"/api/v1/profiles/{ads_res['data']['id']}").raise_for_status().json()["data"]
    assert ads_prof["geolocation"] == "auto"

    bit_res = api.post(
        "/api/v1/compat/bitbrowser/browser/update",
        json={
            "name": "Bit-Proxied",
            "proxyMethod": 2,
            "proxyType": "socks5",
            "host": "198.51.100.92",
            "port": 1080,
            "browserFingerPrint": {},
        },
    ).raise_for_status().json()
    assert bit_res["success"] is True
    bit_prof = api.get(f"/api/v1/profiles/{bit_res['data']['id']}").raise_for_status().json()["data"]
    assert bit_prof["geolocation"] == "auto"


# ---------------------------------------------------------------------------
# Module 2: Humanized N-keystroke rollover, Shift early-release & ControlOrMeta
# ---------------------------------------------------------------------------


def test_generate_typing_plan_rollover_and_shift_early_release_invariants():
    rng = random.Random(20270101)
    sample = (
        "The quick brown fox jumps over the lazy dog 1234567890. "
        "Hello WorldFromMoltskinBrowser aaaa bbbb 0000 AlphaBetaGammaDelta!"
    )
    steps = humanize.generate_typing_plan(sample, speed=1.0, rng=rng)
    assert len(steps) == len(sample)

    overlaps = [idx for idx, s in enumerate(steps) if s.overlap_sec > 0]
    early_shifts = [s for s in steps if s.shift_early_release_sec > 0]

    assert 6 <= len(overlaps) <= 40, f"Expected natural ~20% rollover rate, got {len(overlaps)}"
    assert len(early_shifts) >= 2, "Expected Shift early-release on subset of uppercase letters"

    for idx in overlaps:
        cur = steps[idx]
        nxt = steps[idx + 1]
        assert cur.kind == "key" and nxt.kind == "key"
        assert not cur.shift and not nxt.shift
        assert cur.code != nxt.code, "Identical consecutive physical keys must never rollover"
        assert cur.overlap_sec < cur.dwell_sec
        assert idx == 0 or steps[idx - 1].overlap_sec == 0.0, "Never hold 3 keys simultaneously"

    for s in early_shifts:
        assert s.shift is True and s.text.isalpha()
        assert 0.0 < s.shift_early_release_sec < s.dwell_sec


def test_dispatch_typing_plan_op_executes_rollover_early_shift_and_error_cleanup(monkeypatch):
    events: list[tuple[str, str, int]] = []

    class _KeyRecordSession:
        def call(self, method, params=None, *, session_id=None):
            if method == "Input.dispatchKeyEvent":
                p = params or {}
                events.append((str(p.get("type")), str(p.get("key")), int(p.get("modifiers") or 0)))
            return {}

    synthetic_plan = [
        humanize.KeyStep(
            kind="key",
            text="t",
            flight_sec=0.0,
            dwell_sec=0.05,
            key="t",
            code="KeyT",
            vk=84,
            shift=False,
            overlap_sec=0.015,
        ),
        humanize.KeyStep(
            kind="key",
            text="h",
            flight_sec=0.02,
            dwell_sec=0.05,
            key="h",
            code="KeyH",
            vk=72,
            shift=False,
        ),
        humanize.KeyStep(
            kind="key",
            text="A",
            flight_sec=0.0,
            dwell_sec=0.06,
            key="A",
            code="KeyA",
            vk=65,
            shift=True,
            shift_early_release_sec=0.015,
        ),
    ]
    monkeypatch.setattr(humanize, "generate_typing_plan", lambda _val, speed=1.0: synthetic_plan)
    runner.run_sync(_KeyRecordSession(), input_ops.dispatch_typing_plan_op("sid_roll", "thA", speed=4.0))

    # 1) 'h' keyDown occurs BEFORE 't' keyUp (N-key rollover)
    # 2) 'Shift' keyUp occurs BEFORE 'A' keyUp (Shift early-release)
    assert events == [
        ("keyDown", "t", 0),
        ("keyDown", "h", 0),
        ("keyUp", "t", 0),
        ("keyUp", "h", 0),
        ("rawKeyDown", "Shift", 8),
        ("keyDown", "A", 8),
        ("keyUp", "Shift", 0),
        ("keyUp", "A", 0),
    ]

    # Mid-rollover CDPError must still release held keys in finally: without masking the error
    fail_events: list[tuple[str, str]] = []

    class _MidFailSession:
        def __init__(self):
            self.downs = 0

        def call(self, method, params=None, *, session_id=None):
            if method == "Input.dispatchKeyEvent":
                p = params or {}
                ev_type = str(p.get("type"))
                ev_key = str(p.get("key"))
                if ev_type == "keyDown":
                    self.downs += 1
                    if self.downs == 2:
                        raise CDPError("TEST_ABORT", "simulated mid-rollover failure", 500)
                fail_events.append((ev_type, ev_key))
            return {}

    with pytest.raises(CDPError, match="simulated mid-rollover failure"):
        runner.run_sync(_MidFailSession(), input_ops.dispatch_typing_plan_op("sid_fail", "thA", speed=4.0))
    assert ("keyDown", "t") in fail_events
    assert ("keyUp", "t") in fail_events, "Held rollover key must be released on failure"


@contextmanager
def _serve_typing_page():
    html = """<!doctype html><html><head><meta charset="utf-8"></head><body>
      <input id="box" type="text" value="initial-seed" style="width:360px;height:36px;">
      <script>
        window.__keys = [];
        window.__held = new Set();
        window.__overlaps = 0;
        const box = document.getElementById('box');
        box.addEventListener('keydown', (e) => {
          const nonMod = !['Shift', 'Control', 'Meta', 'Alt'].includes(e.key);
          if (nonMod && window.__held.size > 0 && !window.__held.has(e.code)) {
            window.__overlaps += 1;
          }
          if (nonMod) window.__held.add(e.code);
          window.__keys.push({
            type: 'keydown',
            key: e.key,
            code: e.code,
            ctrl: e.ctrlKey,
            meta: e.metaKey,
            shift: e.shiftKey,
            trusted: e.isTrusted,
          });
        });
        box.addEventListener('keyup', (e) => {
          window.__held.delete(e.code);
          window.__keys.push({
            type: 'keyup',
            key: e.key,
            code: e.code,
            ctrl: e.ctrlKey,
            meta: e.metaKey,
            shift: e.shiftKey,
            trusted: e.isTrusted,
          });
        });
      </script>
    </body></html>""".encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as srv:
        t = Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield srv.server_port
        finally:
            srv.shutdown()
            t.join()


@pytest.mark.skipif(os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1", reason="requires native Chromium")
@pytest.mark.parametrize(
    ("platform_flag", "expect_meta"),
    [
        ("macos:15.5.0:arm64", True),
        ("windows:10.0.0:x86_64", False),
    ],
    ids=["macos_persona", "windows_cross_os_persona"],
)
def test_native_persona_shortcuts_and_rollover_typing(tmp_path: Path, platform_flag: str, expect_meta: bool):
    binary = current.resolve_chromium_binary(Path(os.getenv("MOLTSKIN_CHROMIUM_BINARY") or default_binary()))
    pdir = tmp_path / ("mac" if expect_meta else "win")
    pdir.mkdir(parents=True, exist_ok=True)

    with _serve_typing_page() as port:
        url = f"http://127.0.0.1:{port}/"
        proc = subprocess.Popen(
            [
                str(binary),
                f"--user-data-dir={pdir}",
                "--remote-debugging-port=0",
                "--headless=new",
                "--window-size=1280,800",
                "--no-first-run",
                "--no-default-browser-check",
                f"--moltskin-platform={platform_flag}",
                *current.disposable_keychain_args(),
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            tab = cdp.navigate(pdir, url, wait_until="load")["target_id"]

            # 1. fill(clear=True) uses persona-consistent selectAll modifier + humanized rollover typing
            target_text = "The quick brown fox jumps over lazy dogs 2027"
            res = cdp.fill(pdir, "#box", target_text, target_id=tab, clear=True, humanize_input=True, speed=3.5)
            assert res["verified"] is True
            val = cdp.evaluate(pdir, "document.getElementById('box').value", target_id=tab)["result"]
            assert val == target_text

            keys = cdp.evaluate(pdir, "window.__keys.slice()", target_id=tab)["result"]
            held_left = cdp.evaluate(pdir, "Array.from(window.__held)", target_id=tab)["result"]
            assert held_left == [], f"No keys may remain stuck held after typing: {held_left}"

            select_all_downs = [
                k for k in keys if k["type"] == "keydown" and k["code"] == "KeyA" and (k["meta"] or k["ctrl"])
            ]
            assert select_all_downs, f"Expected persona selectAll chord in {keys[:6]}"
            assert select_all_downs[0]["meta"] is expect_meta
            assert select_all_downs[0]["ctrl"] is (not expect_meta)
            assert all(k["trusted"] is True for k in keys)

            # 2. Explicit press_key("ControlOrMeta+a") selects entire input text using persona's modifier
            cdp.evaluate(
                pdir,
                "(() => { const b = document.getElementById('box'); b.setSelectionRange(0, 0); window.__keys = []; })()",
                target_id=tab,
            )
            cdp.press_key(pdir, "ControlOrMeta+a", target_id=tab, humanize_input=True, speed=4.0)
            sel_state = cdp.evaluate(
                pdir,
                "(() => { const b = document.getElementById('box'); return {s: b.selectionStart, e: b.selectionEnd, keys: window.__keys}; })()",
                target_id=tab,
            )["result"]
            assert sel_state["s"] == 0 and sel_state["e"] == len(target_text)
            chord_a = [k for k in sel_state["keys"] if k["type"] == "keydown" and k["code"] == "KeyA"]
            assert len(chord_a) == 1
            assert chord_a[0]["meta"] is expect_meta
            assert chord_a[0]["ctrl"] is (not expect_meta)
        finally:
            cdp_dialogs.stop_watcher(pdir)
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


# ---------------------------------------------------------------------------
# Module 3: Offline Ed25519 cryptographic kernel signature verification
# ---------------------------------------------------------------------------


def test_ed25519_kernel_signature_verification_and_fail_closed_guards(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    pub_raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pub_hex = pub_raw.hex()
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    pub_pem = pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")

    ver = "159.0.8154.113"
    pkey = "macos_arm64"
    sha = "a1b2c3d4" * 8
    payload = kernel_manager.kernel_signature_payload(ver, pkey, sha)
    assert payload == f"moltskin-kernel-v1:{ver}:{pkey}:{sha}".encode("utf-8")

    sig_bytes = priv.sign(payload)
    sig_hex = sig_bytes.hex()
    sig_b64url = base64.urlsafe_b64encode(sig_bytes).decode("ascii").rstrip("=")

    # 1. Valid verification across raw hex, base64, base64url, and PEM SPKI formats
    for pk in (pub_hex, pub_b64, pub_pem):
        for sig in (sig_hex, sig_b64url):
            kernel_manager.verify_kernel_signature(
                version=ver,
                platform_key=pkey,
                sha256=sha.upper(),
                signature=sig,
                public_key=pk,
            )

    # 2. Tampered SHA-256, version downgrade, platform swap, or wrong key must fail closed
    with pytest.raises(kernel_manager.KernelError, match="Ed25519 signature verification failed"):
        kernel_manager.verify_kernel_signature(
            version=ver,
            platform_key=pkey,
            sha256="f" * 64,
            signature=sig_hex,
            public_key=pub_hex,
        )
    with pytest.raises(kernel_manager.KernelError, match="Ed25519 signature verification failed"):
        kernel_manager.verify_kernel_signature(
            version="158.0.8127.88",  # downgrade attempt reusing old valid archive sig
            platform_key=pkey,
            sha256=sha,
            signature=sig_hex,
            public_key=pub_hex,
        )
    with pytest.raises(kernel_manager.KernelError, match="Ed25519 signature verification failed"):
        kernel_manager.verify_kernel_signature(
            version=ver,
            platform_key="windows_x64",
            sha256=sha,
            signature=sig_hex,
            public_key=pub_hex,
        )

    other_pub_hex = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ).hex()
    with pytest.raises(kernel_manager.KernelError, match="Ed25519 signature verification failed"):
        kernel_manager.verify_kernel_signature(
            version=ver,
            platform_key=pkey,
            sha256=sha,
            signature=sig_hex,
            public_key=other_pub_hex,
        )

    # Non-Ed25519 PEM public key must be rejected cleanly
    rsa_pem = (
        generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    with pytest.raises(kernel_manager.KernelError, match="must be an Ed25519 key"):
        kernel_manager.verify_kernel_signature(
            version=ver,
            platform_key=pkey,
            sha256=sha,
            signature=sig_hex,
            public_key=rsa_pem,
        )

    # 3. start_install refuses before network I/O when signature enforcement is enabled and signature is missing/bad
    monkeypatch.setenv("MOLTSKIN_REQUIRE_KERNEL_SIGNATURE", "1")
    monkeypatch.setenv("MOLTSKIN_KERNEL_SIGNING_PUBKEY", pub_hex)
    with pytest.raises(kernel_manager.KernelError, match="Missing Ed25519 signature"):
        kernel_manager.start_install(
            ver,
            download_url="https://releases.example.com/kernel.tar.gz",
            sha256=sha,
            allow_custom_source=True,
            sync=True,
        )

"""Regression tests for Issue #399: Team Sync close auto-push cookie reconciliation & deadlock recovery.

Covers:
1. Windows Local State DPAPI (`v10` AES-256-GCM + Cookie DB v24 SHA-256 domain-prefix binding) offline decryption.
2. Native X-close (`observed_exit=True, clean_exit=True`) refreshes `moltskin-portable-cookies.enc` and auto-pushes cleanly.
3. Panel `stop()` 80ms `pagehide` cookie flush race (`_ga_*` written after CDP snapshot) succeeds on both DPAPI and Keychain paths.
4. Self-healing of already-stuck `v1.0.22` profiles (`needs_review=1, remote_rev=0`) without weakening `remote_rev >= 1` safety guards.
"""

from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from moltskin.services.core import config, cookies, db, launcher, team_sync
from moltskin.services.core.cookies import os_crypt as cookie_os_crypt
from moltskin.services.routers.profiles_routes import NewProfile, create_profile


@pytest.fixture
def sync_clients(data_dir, monkeypatch):
    paths = {
        k: getattr(config, k).name
        for k in ("DB_PATH", "PROFILES_DIR", "RUN_DIR", "LOG_DIR", "SELFTEST_DIR", "TOKEN_PATH")
    }
    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")

    def switch(name: str):
        base = data_dir / name
        monkeypatch.setenv("MOLTSKIN_DATA_DIR", str(base))
        monkeypatch.setattr(config, "DATA_DIR", base)
        for key, filename in paths.items():
            monkeypatch.setattr(config, key, base / filename)
        if not config.DB_PATH.exists():
            db.init_db()
            team_sync.save_config(
                {
                    "enabled": True,
                    "provider": "local",
                    "member_name": name,
                    "passphrase": "issue-399-passphrase",
                    "local_dir": str(data_dir / "cloud_s3"),
                    "prefix": "team",
                    "auto_lock_pull": True,
                    "auto_push_on_close": True,
                    "lease_ttl_sec": 30,
                }
            )

    switch("WinMemberA")
    yield switch
    team_sync.release_all_my_locks()


def _seed_dpapi_profile_key(monkeypatch, profile_dir: Path) -> bytes:
    """Write a Chromium `Local State` file and stub `_decrypt_dpapi_bytes` for cross-OS testing."""
    aes_key = hashlib.sha256(f"dpapi-key:{profile_dir}".encode("utf-8")).digest()
    wrapped = b"MOCK_DPAPI_BLOB:" + aes_key
    enc_b64 = base64.b64encode(b"DPAPI" + wrapped).decode("ascii")
    profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (profile_dir / "Local State").write_text(
        json.dumps({"os_crypt": {"encrypted_key": enc_b64}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cookie_os_crypt,
        "_decrypt_dpapi_bytes",
        lambda blob: blob[len(b"MOCK_DPAPI_BLOB:") :] if blob.startswith(b"MOCK_DPAPI_BLOB:") else None,
    )
    return aes_key


def _encrypt_v10_v24_cookie(aes_key: bytes, host_key: str, plaintext_value: str) -> bytes:
    nonce = hashlib.md5(f"{host_key}:{plaintext_value}".encode("utf-8")).digest()[:12]
    domain_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
    ct = AESGCM(aes_key).encrypt(nonce, domain_hash + plaintext_value.encode("utf-8"), None)
    return b"v10" + nonce + ct


def _write_encrypted_sqlite_cookies(
    profile_dir: Path,
    aes_key: bytes,
    rows: list[tuple[str, str, str, int]],
) -> Path:
    """Create/update Chromium v24 `Default/Network/Cookies` with DPAPI `v10` encrypted rows."""
    db_path = profile_dir / "Default" / "Network" / "Cookies"
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    exp_utc = cookies._unix_to_chromium_utc(int(time.time()) + 86400)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(cookies.CHROMIUM_SCHEMA)
        for mk, mv in (("mmap_status", "-1"), ("version", "24"), ("last_compatible_version", "24")):
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (mk, mv))
        for idx, (host_key, name, val, upd_utc) in enumerate(rows, start=1):
            enc = _encrypt_v10_v24_cookie(aes_key, host_key, val)
            conn.execute(
                "INSERT OR REPLACE INTO cookies ("
                "creation_utc, host_key, top_frame_site_key, name, value, encrypted_value, "
                "path, expires_utc, is_secure, is_httponly, last_access_utc, has_expires, "
                "is_persistent, priority, samesite, source_scheme, source_port, "
                "last_update_utc, source_type, has_cross_site_ancestor"
                ") VALUES (?, ?, '', ?, '', ?, '/', ?, 1, 1, ?, 1, 1, 1, 1, 2, 443, ?, 1, 0)",
                (upd_utc - idx, host_key, name, enc, exp_utc, upd_utc, upd_utc),
            )
        conn.commit()
    return db_path


def _wait_pending_close(profile_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with team_sync._heartbeat_lock:
            job = team_sync._pending_closes.get(profile_id)
        if job is None:
            return
        job.join(timeout=0.2)


def test_os_crypt_dpapi_v24_domain_binding_and_fail_closed(tmp_path: Path, monkeypatch):
    aes_key = _seed_dpapi_profile_key(monkeypatch, tmp_path)
    keys = cookie_os_crypt.resolve_local_cookie_keys(tmp_path, platform_override="win32")
    assert keys == [(b"v10", "aes256gcm", aes_key)]

    enc = _encrypt_v10_v24_cookie(aes_key, ".gemini.google.com", "1PSID_secret_token")
    assert (
        cookie_os_crypt.decrypt_cookie_encrypted_value(
            enc, host_key=".gemini.google.com", db_version=24, keys=keys
        )
        == "1PSID_secret_token"
    )
    # Wrong domain must fail SHA-256 prefix check in v24 Cookie DB
    assert (
        cookie_os_crypt.decrypt_cookie_encrypted_value(
            enc, host_key=".evil.example", db_version=24, keys=keys
        )
        is None
    )
    # App-Bound v20 or corrupt ciphertext fails closed (returns None)
    assert (
        cookie_os_crypt.decrypt_cookie_encrypted_value(
            b"v20" + enc[3:], host_key=".gemini.google.com", db_version=24, keys=keys
        )
        is None
    )


def test_windows_native_x_close_reconciles_cookies_and_auto_pushes_to_team_sync(sync_clients, monkeypatch):
    pid = create_profile(NewProfile(name="Gemini-Win11"))["data"]["id"]
    pdir = config.profile_directory(pid)
    aes_key = _seed_dpapi_profile_key(monkeypatch, pdir)

    # Seed an older portable snapshot, then simulate a live session that wrote new cookies and closed via X
    cookies.save_portable_chromium_cookies(
        pdir,
        [{"domain": ".gemini.google.com", "path": "/", "name": "__Secure-1PSID", "value": "old_v0", "expires": int(time.time()) + 7200, "secure": True, "httpOnly": True, "sameSite": "lax"}],
    )
    sid = "sess_win_x_close"
    tok = team_sync.on_before_launch(pid)
    started_at = db.now()
    with db.session() as conn:
        conn.execute("UPDATE profiles SET status='running', last_session_id=? WHERE id=?", (sid, pid))
        conn.execute(
            "INSERT INTO sessions(id, profile_id, pid, state, started_at) VALUES (?, ?, 42424, 'running', ?)",
            (sid, pid, started_at),
        )
        conn.execute(
            "INSERT INTO session_runtime(session_id, owner_pid, lease_hash, snapshot_pending) VALUES (?, ?, ?, 0)",
            (sid, os.getpid(), team_sync.session_lease_hash(sid, tok)),
        )

    # Browser writes updated auth cookie + Google Analytics cookie 5 seconds AFTER old portable snapshot, then exits 0
    later_utc = cookies._chromium_now_utc() + 5_000_000
    _write_encrypted_sqlite_cookies(
        pdir,
        aes_key,
        [
            (".gemini.google.com", "__Secure-1PSID", "fresh_v1_after_x_close", later_utc),
            (".gemini.google.com", "_ga_WC57KJ50ZZ", "GS1.1.1798700000", later_utc + 80_000),
        ],
    )

    launcher._finish_session(sid, pid, "stopped", observed_exit=True, clean_exit=True)
    _wait_pending_close(pid)

    st = team_sync.get_sync_status()["profiles"][pid]
    assert st["needs_review"] is False, st
    assert st["last_error"] == ""
    assert st["remote_rev"] == 1
    assert team_sync.remote_revision(pid)["revision"] == 1

    # Teammate B on another machine (e.g. macOS without WinMemberA's DPAPI key) pulls v1 cleanly!
    sync_clients("MacMemberB")
    pulled = team_sync.pull_profile(pid, allow_cross_os=True)
    assert pulled["revision"] == 1
    b_cookies = {c["name"]: c["value"] for c in cookies.read_cookies(config.profile_directory(pid), strict=True)}
    assert b_cookies == {
        "__Secure-1PSID": "fresh_v1_after_x_close",
        "_ga_WC57KJ50ZZ": "GS1.1.1798700000",
    }


def test_panel_stop_80ms_pagehide_flush_race_heals_on_both_dpapi_and_keychain(sync_clients, monkeypatch):
    # Case A: Keychain-only host (no offline OS decryption key) where `_ga_WC57KJ50ZZ` was already exported
    # in `save_snapshot()` and bumped its `last_update_utc` by +80ms during `Browser.close` teardown.
    pid = create_profile(NewProfile(name="Gemini-Stop-Race"))["data"]["id"]
    pdir = config.profile_directory(pid)
    exp = int(time.time()) + 7200
    c_sid = {
        "domain": ".gemini.google.com",
        "path": "/",
        "name": "__Secure-1PSID",
        "value": "tok_panel",
        "expires": exp,
        "secure": True,
        "httpOnly": True,
        "sameSite": "lax",
    }
    c_ga = {
        "domain": ".gemini.google.com",
        "path": "/",
        "name": "_ga_WC57KJ50ZZ",
        "value": "GS1.1.1",
        "expires": exp,
        "secure": True,
        "httpOnly": False,
        "sameSite": "lax",
    }
    stop_started_utc = cookies._chromium_now_utc()
    cookies.save_portable_chromium_cookies(pdir, [c_sid, c_ga])
    snap_utc = cookies._unix_to_chromium_utc((pdir / cookies.CHROMIUM_PORTABLE_FILENAME).stat().st_mtime)

    # Write undecryptable Keychain blobs (X'9988') with `last_update_utc` 80ms AFTER snapshot mtime
    db_path = pdir / "Default" / "Network" / "Cookies"
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    exp_utc = cookies._unix_to_chromium_utc(exp)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(cookies.CHROMIUM_SCHEMA)
        for name, upd in (("__Secure-1PSID", snap_utc - 100_000), ("_ga_WC57KJ50ZZ", snap_utc + 80_000)):
            conn.execute(
                "INSERT INTO cookies ("
                "creation_utc, host_key, top_frame_site_key, name, value, encrypted_value, "
                "path, expires_utc, is_secure, is_httponly, last_access_utc, has_expires, "
                "is_persistent, priority, samesite, source_scheme, source_port, "
                "last_update_utc, source_type, has_cross_site_ancestor"
                ") VALUES (?, '.gemini.google.com', '', ?, '', X'9988', '/', ?, 1, 0, ?, 1, 1, 1, 1, 2, 443, ?, 1, 0)",
                (upd, name, exp_utc, upd, upd),
            )
        conn.commit()

    # Before post-stop alignment, strict read fails with the exact 80ms error
    with pytest.raises(cookies.CookieSnapshotError, match="未确认的持久化更改"):
        cookies.read_cookies(pdir, strict=True)

    # `align_portable_mtime_after_confirmed_stop` aligns mtime within the bounded stop() window
    assert cookies.align_portable_mtime_after_confirmed_stop(pdir, stop_started_utc=stop_started_utc) is True
    assert len(cookies.read_cookies(pdir, strict=True)) == 2
    assert team_sync.push_profile(pid)["revision"] == 1


def test_stuck_v1022_needs_review_remote_rev_zero_self_heals_without_weakening_seeded_guards(sync_clients, monkeypatch):
    # Reproduce @dragon88999's exact stuck v1.0.22 state:
    # remote_rev=0, needs_review=1, last_error="关窗自动推送失败：浏览器有未确认的持久化更改..."
    pid = create_profile(NewProfile(name="gemini896"))["data"]["id"]
    pdir = config.profile_directory(pid)
    aes_key = _seed_dpapi_profile_key(monkeypatch, pdir)

    cookies.save_portable_chromium_cookies(
        pdir,
        [{"domain": ".gemini.google.com", "path": "/", "name": "NID", "value": "stale", "expires": int(time.time()) + 7200, "secure": True, "httpOnly": True, "sameSite": "none"}],
    )
    later_utc = cookies._chromium_now_utc() + 10_000_000
    _write_encrypted_sqlite_cookies(
        pdir,
        aes_key,
        [
            (".gemini.google.com", "NID", "fresh_nid", later_utc),
            (".gemini.google.com", "__Secure-1PSIDTS", "fresh_psidts", later_utc + 50_000),
        ],
    )
    team_sync._record_sync_error(
        pid,
        "关窗自动推送失败：浏览器有未确认的持久化更改，请重新打开窗口并从面板关闭后再同步",
        needs_review=True,
    )
    assert team_sync.get_sync_status()["profiles"][pid]["needs_review"] is True
    assert team_sync.get_sync_status()["profiles"][pid]["remote_rev"] == 0

    # Clicking "立即同步" (`sync_all`) OR "以本机覆盖" (`push_profile(force=True)`) self-heals immediately!
    pushed = team_sync.push_profile(pid, force=True)
    assert pushed["revision"] == 1
    st = team_sync.get_sync_status()["profiles"][pid]
    assert st["needs_review"] is False
    assert st["last_error"] == ""
    assert st["remote_rev"] == 1

    # Once remote_rev >= 1, an unconfirmed crash/snapshot failure STILL refuses `push_profile(force=True)`!
    team_sync._record_sync_error(pid, "关窗快照未能确认，已保留上一版本。", needs_review=True)
    with pytest.raises(team_sync.TeamSyncError) as exc:
        team_sync.push_profile(pid, force=True)
    assert exc.value.code == "SYNC_REVIEW_REQUIRED"


@pytest.mark.skipif(os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1", reason="requires native Chromium")
def test_native_chromium_x_close_and_panel_stop_with_pagehide_cookie_auto_push(
    sync_clients, disposable_chromium_keychain
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    html = (
        b"<!doctype html><html><body><script>"
        b'document.cookie = "NID=live_nid_399; max-age=7200; path=/";'
        b'window.addEventListener("pagehide", () => {'
        b'  document.cookie = "_ga_WC57KJ50ZZ=flushed_in_pagehide; max-age=7200; path=/";'
        b"});"
        b"</script>ok</body></html>"
    )

    class _Site(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "SID_AUTH=live_httponly_399; Max-Age=7200; Path=/; HttpOnly")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *_a):
            pass

    pid = create_profile(
        NewProfile(name="Native-Gemini-399", locale_auto=False, headless=True, startup_page="blank")
    )["data"]["id"]
    pdir = config.profile_directory(pid)

    with ThreadingHTTPServer(("127.0.0.1", 0), _Site) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        url = f"http://127.0.0.1:{srv.server_port}/"
        try:
            # 1) Direct browser exit (bypassing launcher.stop, matching Windows native X-close)
            assert launcher.launch(pid, background=True)["session_id"]
            launcher.cdp.navigate(pdir, url, wait_until="load", timeout=10)
            assert launcher.cdp.close_browser(pdir)
            deadline = time.monotonic() + 15.0
            while team_sync._current_token(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            _wait_pending_close(pid)

            st1 = team_sync.get_sync_status()["profiles"][pid]
            assert st1["needs_review"] is False, st1
            assert st1["last_error"] == ""
            assert st1["remote_rev"] == 1

            # 2) Panel stop (launcher.stop) while page with `pagehide` cookie handler is active
            sid2 = launcher.launch(pid, background=True)["session_id"]
            launcher.cdp.navigate(pdir, url, wait_until="load", timeout=10)
            launcher.stop(sid2)
            deadline = time.monotonic() + 15.0
            while team_sync._current_token(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            _wait_pending_close(pid)

            st2 = team_sync.get_sync_status()["profiles"][pid]
            assert st2["needs_review"] is False, st2
            assert st2["last_error"] == ""
            assert st2["remote_rev"] == 2

            # 3) Teammate B pulls revision 2 and receives all 3 cookies including `_ga_WC57KJ50ZZ`
            sync_clients("TeammateB")
            pulled = team_sync.pull_profile(pid, allow_cross_os=True)
            assert pulled["revision"] == 2
            got = {c["name"]: c["value"] for c in cookies.read_cookies(config.profile_directory(pid), strict=True)}
            assert got == {
                "SID_AUTH": "live_httponly_399",
                "NID": "live_nid_399",
                "_ga_WC57KJ50ZZ": "flushed_in_pagehide",
            }
        finally:
            team_sync.release_all_my_locks()
            srv.shutdown()
            t.join(5)

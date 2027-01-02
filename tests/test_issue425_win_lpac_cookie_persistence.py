"""Regression suite for Issue #425 follow-up: Windows LPAC Default\\Network\\Cookies
ACL preservation across sync.pull / backup.restore, multi-restart persistence
(Launch 1 -> Close -> Launch 2), and automatic v1.0.22/v1.0.23 broken-profile self-healing.
"""

from __future__ import annotations

from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import zipfile

import pytest

from moltskin._platforms import windows as win_platform
from moltskin.services.core import cdp, chromium, config, cookies as cookie_store, db, team_sync


def _sample_cookie(name: str, value: str, *, expires: int | None = None) -> dict:
    return {
        "name": name,
        "value": value,
        "domain": ".example.com",
        "path": "/",
        "expires": int(time.time()) + 86400 * 30 if expires is None else expires,
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
    }


def test_windows_atomic_install_file_stages_in_destination_parent_and_cleans_up(tmp_path, monkeypatch):
    assert win_platform.is_network_sandbox_file(Path("/profiles/p1/Default/Network/Cookies"))
    assert win_platform.is_network_sandbox_file(Path("/profiles/p1/Default/Network/Trust Tokens"))
    assert not win_platform.is_network_sandbox_file(Path("/profiles/p1/Default/Preferences"))

    adapter = win_platform.WindowsPlatform()
    monkeypatch.setattr(win_platform.sys, "platform", "win32")
    stamped: list[Path] = []
    monkeypatch.setattr(win_platform, "_stamp_low_mandatory_label", lambda p: stamped.append(p) or True)

    staging_dir = tmp_path / ".sync-stage" / "new" / "Default" / "Network"
    staging_dir.mkdir(parents=True)
    src = staging_dir / "Cookies"
    src.write_bytes(b"sqlite-container-bytes")

    dst_dir = tmp_path / "Default" / "Network"
    dst_dir.mkdir(parents=True)
    dst = dst_dir / "Cookies"

    seen_replace_parents: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(s, d):
        seen_replace_parents.append((Path(s).parent, Path(d).parent))
        return real_replace(s, d)

    monkeypatch.setattr(os, "replace", spy_replace)
    adapter.atomic_install_file(src, dst)

    assert dst.read_bytes() == b"sqlite-container-bytes"
    assert not src.exists()
    # Temp file was created inside dst.parent so NTFS inherits Default\Network's LPAC DACL!
    assert seen_replace_parents == [(dst_dir, dst_dir)]
    assert len(stamped) == 1 and stamped[0].parent == dst_dir

    # Failure in os.replace cleans up sibling temp file without losing staged source.
    src2 = staging_dir / "Trust Tokens"
    src2.write_bytes(b"trust-tokens")
    dst2 = dst_dir / "Trust Tokens"

    def fail_replace(s, d):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        adapter.atomic_install_file(src2, dst2)
    assert src2.read_bytes() == b"trust-tokens"
    assert not dst2.exists()
    assert [p for p in dst_dir.iterdir() if ".swap-" in p.name] == []


def test_prepare_profile_cookies_for_launch_self_heals_empty_sqlite_without_reviving_clears(
    data_dir, monkeypatch
):
    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")
    pdir = config.profile_directory("pf_425_heal")
    pdir.mkdir(mode=0o700, parents=True)

    valid_ck = _sample_cookie("pulled_login", "secret_187")
    expired_ck = _sample_cookie("old_expired", "gone", expires=int(time.time()) - 120)

    # Create a 0-row scrubbed Cookies container + portable snapshot, then remove pending
    # to reproduce the exact post-Launch-1 state of a broken v1.0.22/v1.0.23 profile.
    cookie_store.write_chromium_cookies(pdir, [valid_ck], mode="replace")
    cookie_store.save_portable_chromium_cookies(pdir, [valid_ck, expired_ck])
    cookie_store.clear_pending_session_cookies(pdir)
    db_path = pdir / "Default" / "Network" / "Cookies"
    portable_path = pdir / cookie_store.CHROMIUM_PORTABLE_FILENAME
    aligned = max(time.time(), db_path.stat().st_mtime)
    os.utime(portable_path, (aligned, aligned))
    assert not cookie_store.has_pending_session_cookies(pdir)

    healed = cookie_store.prepare_profile_cookies_for_launch(pdir)
    assert [(c["name"], c["value"]) for c in healed] == [("pulled_login", "secret_187")]
    assert cookie_store.has_pending_session_cookies(pdir)

    # Case B: Once Chromium natively occupies SQLite with an encrypted row, self-heal must NOT re-queue.
    cookie_store.clear_pending_session_cookies(pdir)
    now_utc = cookie_store._chromium_now_utc()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO cookies ("
            "creation_utc, host_key, top_frame_site_key, name, value, encrypted_value, "
            "path, expires_utc, is_secure, is_httponly, last_access_utc, has_expires, "
            "is_persistent, priority, samesite, source_scheme, source_port, "
            "last_update_utc, source_type, has_cross_site_ancestor"
            ") VALUES (?, '.example.com', '', 'pulled_login', '', X'763130deadbeef', '/', ?, 1, 1, ?, 1, 1, 1, 1, 2, 443, ?, 1, 0)",
            (now_utc, cookie_store._unix_to_chromium_utc(valid_ck["expires"]), now_utc, now_utc),
        )
    assert cookie_store.prepare_profile_cookies_for_launch(pdir) == []
    assert not cookie_store.has_pending_session_cookies(pdir)

    # Case C: If Chromium actively committed a 0-row DB strictly newer than portable_path
    # (e.g. user cleared browser cookies before a crash), self-heal must NOT revive cleared cookies.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DELETE FROM cookies")
    newer_ts = portable_path.stat().st_mtime + 5.0
    os.utime(db_path, (newer_ts, newer_ts))
    assert cookie_store.prepare_profile_cookies_for_launch(pdir) == []
    assert not cookie_store.has_pending_session_cookies(pdir)


@pytest.mark.skipif(
    os.environ.get("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1",
    reason="Requires native Moltskin Chromium binary (MOLTSKIN_TEST_NATIVE_BROWSERS=1)",
)
def test_native_sync_pull_persists_across_second_restart_and_heals_broken_profile(data_dir, monkeypatch):
    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")
    db.init_db()
    pdir = config.profile_directory("pf_425_native")
    pdir.mkdir(mode=0o700, parents=True)

    def _sqlite_row_count() -> int:
        cdb = pdir / "Default" / "Network" / "Cookies"
        if not cdb.is_file():
            return 0
        with closing(sqlite3.connect(cdb.resolve().as_uri() + "?mode=ro", uri=True, timeout=3.0)) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'").fetchone() is None:
                return 0
            assert conn.execute("SELECT COUNT(*) FROM cookies WHERE value != ''").fetchone()[0] == 0
            return conn.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]

    def _launch_and_close(*, seed_cookie: dict | None = None) -> list[tuple[str, str]]:
        (pdir / "DevToolsActivePort").unlink(missing_ok=True)
        pending = cookie_store.prepare_profile_cookies_for_launch(pdir)
        cmd, _ = chromium.prepare_launch(
            pdir,
            local_fonts="standard",
            headless=sys.platform != "win32",
            open_dashboard=False,
            startup_urls=("about:blank",),
        )
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 15.0
            while time.time() < deadline:
                if (pdir / "DevToolsActivePort").is_file():
                    break
                time.sleep(0.1)
            if seed_cookie is not None:
                cdp.apply_session_cookies_and_open(pdir, [seed_cookie], [], timeout=10.0)
            elif pending:
                res = cdp.apply_session_cookies_and_open(pdir, pending, [], timeout=10.0)
                cookie_store.confirm_pending_result(pdir, pending, res)
            time.sleep(1.0)
            live = cdp.export_live_cookies(pdir, timeout=8.0)
            if not cookie_store.has_pending_session_cookies(pdir):
                cookie_store.save_portable_chromium_cookies(
                    pdir, [c for c in live if c.get("expires", -1) != -1]
                )
            cdp.close_browser(pdir, timeout=5.0)
            proc.wait(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            (pdir / "DevToolsActivePort").unlink(missing_ok=True)
        time.sleep(0.3)
        return sorted((c["name"], c["value"]) for c in live)

    # 1. Initialize an existing profile first so Default/Network gets native OS/LPAC ACLs.
    assert _launch_and_close(seed_cookie=_sample_cookie("init_tok", "v0")) == [("init_tok", "v0")]
    assert _sqlite_row_count() == 1

    # 2. Execute real team_sync._install_profile_state (sync.pull) on the existing profile.
    pulled = [_sample_cookie("pulled_login", "secret_187")]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cookies.json", json.dumps(pulled, ensure_ascii=False))
        zf.writestr("cookies.complete", b"1")
        zf.writestr("state/Default/Network/Trust Tokens", b"placeholder_trust_token")
    with team_sync._install_profile_state(pdir, buf.getvalue()):
        pass

    # Launch 1 -> Close -> verify native SQLite rows > 0 & pending cleared -> Launch 2 restart!
    assert _launch_and_close() == [("pulled_login", "secret_187")]
    assert not cookie_store.has_pending_session_cookies(pdir)
    assert _sqlite_row_count() == 1
    assert _launch_and_close() == [("pulled_login", "secret_187")]
    assert _sqlite_row_count() == 1

    # 3. Simulate an already-broken v1.0.23 profile (cross-dir raw os.replace + 0-row DB + empty pending).
    broken_stage = pdir / ".broken-v1023"
    cookie_store.write_chromium_cookies(broken_stage, pulled, mode="replace")
    os.replace(broken_stage / "Default" / "Network" / "Cookies", pdir / "Default" / "Network" / "Cookies")
    cookie_store.save_portable_chromium_cookies(pdir, pulled)
    cookie_store.clear_pending_session_cookies(pdir)
    aligned = max(time.time(), (pdir / "Default" / "Network" / "Cookies").stat().st_mtime)
    os.utime(pdir / cookie_store.CHROMIUM_PORTABLE_FILENAME, (aligned, aligned))

    # Heal Launch 1 -> Close -> Heal Launch 2 restart!
    assert _launch_and_close() == [("pulled_login", "secret_187")]
    assert _sqlite_row_count() == 1
    assert _launch_and_close() == [("pulled_login", "secret_187")]
    assert _sqlite_row_count() == 1

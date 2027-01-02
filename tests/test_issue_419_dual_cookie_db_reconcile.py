"""Regression tests for Issue #419: dual Chromium Cookie DB recency during reconciliation."""

from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from moltskin.services.core import cookies
from moltskin.services.core.cookies import os_crypt as cookie_os_crypt


def _seed_dpapi_profile_key(monkeypatch, profile_dir: Path) -> bytes:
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


def _write_cookie_db(
    db_path: Path,
    aes_key: bytes,
    rows: list[tuple[str, str, str, int, bool]],
) -> None:
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    exp_utc = cookies._unix_to_chromium_utc(int(time.time()) + 86400)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(cookies.CHROMIUM_SCHEMA)
        for mk, mv in (("mmap_status", "-1"), ("version", "24"), ("last_compatible_version", "24")):
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (mk, mv))
        for idx, (host_key, name, val, upd_utc, is_persistent) in enumerate(rows, start=1):
            enc = _encrypt_v10_v24_cookie(aes_key, host_key, val)
            persist_int = 1 if is_persistent else 0
            row_exp = exp_utc if is_persistent else 0
            conn.execute(
                "INSERT OR REPLACE INTO cookies ("
                "creation_utc, host_key, top_frame_site_key, name, value, encrypted_value, "
                "path, expires_utc, is_secure, is_httponly, last_access_utc, has_expires, "
                "is_persistent, priority, samesite, source_scheme, source_port, "
                "last_update_utc, source_type, has_cross_site_ancestor"
                ") VALUES (?, ?, '', ?, '', ?, '/', ?, 1, 1, ?, ?, ?, 1, 1, 2, 443, ?, 1, 0)",
                (upd_utc - idx, host_key, name, enc, row_exp, upd_utc, persist_int, persist_int, upd_utc),
            )
        conn.commit()


def test_reconcile_keeps_newer_network_cookie_when_legacy_db_has_stale_row(
    data_dir: Path, monkeypatch
):
    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")
    pdir = data_dir / "profile"
    aes_key = _seed_dpapi_profile_key(monkeypatch, pdir)
    now_utc = cookies._chromium_now_utc()

    # Network/Cookies has the current rotated session cookie; legacy Default/Cookies still holds an older value.
    _write_cookie_db(
        pdir / "Default" / "Network" / "Cookies",
        aes_key,
        [
            (".example.com", "sid", "fresh_network_v2", now_utc + 5_000_000, True),
            (".example.com", "net_only", "n1", now_utc + 5_000_000, True),
        ],
    )
    _write_cookie_db(
        pdir / "Default" / "Cookies",
        aes_key,
        [
            (".example.com", "sid", "stale_legacy_v1", now_utc - 60_000_000, True),
            (".example.com", "legacy_only", "l1", now_utc - 60_000_000, True),
        ],
    )

    assert cookies.reconcile_portable_snapshot_from_sqlite(pdir) is True

    portable = {c["name"]: c["value"] for c in cookies._read_portable_chromium_cookies(pdir, strict=True)}
    assert portable == {
        "sid": "fresh_network_v2",
        "net_only": "n1",
        "legacy_only": "l1",
    }

    non_strict = {c["name"]: c["value"] for c in cookies.read_chromium_cookies(pdir, strict=False)}
    assert non_strict["sid"] == "fresh_network_v2"


def test_reconcile_keeps_newer_legacy_cookie_and_drops_downgraded_session_cookie(
    data_dir: Path, monkeypatch
):
    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")
    pdir = data_dir / "profile"
    aes_key = _seed_dpapi_profile_key(monkeypatch, pdir)
    now_utc = cookies._chromium_now_utc()

    # Network/Cookies has an older `sid`, plus a newer session-only replacement for `downgraded`.
    _write_cookie_db(
        pdir / "Default" / "Network" / "Cookies",
        aes_key,
        [
            (".example.com", "sid", "older_network", now_utc - 10_000_000, True),
            (".example.com", "downgraded", "now_session_only", now_utc + 10_000_000, False),
        ],
    )
    _write_cookie_db(
        pdir / "Default" / "Cookies",
        aes_key,
        [
            (".example.com", "sid", "newer_legacy", now_utc + 10_000_000, True),
            (".example.com", "downgraded", "stale_persistent", now_utc - 20_000_000, True),
        ],
    )

    assert cookies.reconcile_portable_snapshot_from_sqlite(pdir) is True

    portable = {c["name"]: c["value"] for c in cookies._read_portable_chromium_cookies(pdir, strict=True)}
    assert portable == {"sid": "newer_legacy"}


def test_reconcile_does_not_unlink_portable_snapshot_when_sqlite_only_has_session_rows_or_older_mtime(
    data_dir: Path, monkeypatch
):
    """Issue #420: empty persistent_by_key must not wipe a valid portable snapshot unless a single
    completely-empty SQLite DB is strictly newer than both allow_empty_after and snapshot mtime.
    """
    import os

    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")
    pdir = data_dir / "profile_420"
    aes_key = _seed_dpapi_profile_key(monkeypatch, pdir)
    now_ts = time.time()
    now_utc = cookies._chromium_now_utc()

    cookies.save_portable_chromium_cookies(
        pdir,
        [
            {
                "domain": ".example.com",
                "path": "/",
                "name": "auth_token",
                "value": "keep_me_alive",
                "expires": int(now_ts) + 86400,
                "secure": True,
                "httpOnly": True,
                "sameSite": "lax",
            }
        ],
    )
    snap_path = pdir / cookies.CHROMIUM_PORTABLE_FILENAME
    assert snap_path.is_file()

    # 1. SQLite has only a session cookie (0 persistent rows) written AFTER started_ts -> must NOT delete snapshot.
    db_path = pdir / "Default" / "Network" / "Cookies"
    _write_cookie_db(
        db_path,
        aes_key,
        [(".example.com", "tmp_sess", "s1", now_utc + 1_000_000, False)],
    )
    os.utime(db_path, (now_ts + 10.0, now_ts + 10.0))
    assert cookies.reconcile_portable_snapshot_from_sqlite(pdir, allow_empty_after=now_ts - 5.0) is False
    assert snap_path.is_file()
    assert [c["value"] for c in cookies._read_portable_chromium_cookies(pdir, strict=True)] == ["keep_me_alive"]

    # 2. Completely empty SQLite DB whose mtime is OLDER than portable snapshot -> must NOT delete snapshot.
    db_path.unlink()
    _write_cookie_db(db_path, aes_key, [])
    os.utime(snap_path, (now_ts + 20.0, now_ts + 20.0))
    os.utime(db_path, (now_ts + 15.0, now_ts + 15.0))
    assert cookies.reconcile_portable_snapshot_from_sqlite(pdir, allow_empty_after=now_ts - 5.0) is False
    assert snap_path.is_file()

    # 3. Single completely-empty SQLite DB strictly NEWER than both snapshot and allow_empty_after -> confirms clear.
    os.utime(db_path, (now_ts + 30.0, now_ts + 30.0))
    assert cookies.reconcile_portable_snapshot_from_sqlite(pdir, allow_empty_after=now_ts + 25.0) is True
    assert not snap_path.exists()


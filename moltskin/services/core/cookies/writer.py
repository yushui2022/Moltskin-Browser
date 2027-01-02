"""Fail-closed cookie writing, unified read/write entrypoints, and backup restore hydration."""

from __future__ import annotations

from collections.abc import Iterable
import json
import os
from pathlib import Path
import time
from typing import Any

from moltskin._platforms import current as host_platform

from .. import secret_store
from .formats import _normalize_persisted
from .queues import (
    _read_portable_chromium_cookies,
    _save_quarantined_cookies,
    clear_pending_cookie_errors,
    read_pending_session_cookies,
    read_quarantined_cookies,
    save_pending_session_cookies,
    save_portable_chromium_cookies,
)
from .schema import (
    CHROMIUM_COOKIE_DATABASES,
    CHROMIUM_PORTABLE_FILENAME,
    PENDING_SESSION_FILENAME,
    QUARANTINED_COOKIES_FILENAME,
    CookieImportError,
    _facade,
    chromium_cookies_path,
)
from .sqlite_store import (
    _native_storage_occupied,
    _read_plaintext_rows_from_sqlite,
    _scrub_sqlite_file,
    read_chromium_cookies,
    scrub_plaintext_cookies,
)


def write_chromium_cookies(
    user_data_dir: str | Path,
    cookies: Iterable[dict[str, Any]],
    mode: str = "merge",
) -> dict[str, int | str]:
    base = Path(user_data_dir)
    items = [_normalize_persisted(raw) for raw in cookies]
    for item in items:
        if item.get("partitionKey") or item.get("isPartitionedAttributeSet") or item.get("originAttributes"):
            raise CookieImportError("此批 Cookie 含有分区、容器或第一方限制，暂不支持导入或复制")
    replace_all = mode == "replace"
    db_path = chromium_cookies_path(base)

    if replace_all:
        dedup = {(c["domain"], c["path"], c["name"]): c for c in items}
        portable = list(dedup.values())
        pending = list(dedup.values())
    else:
        by_key = {(c["domain"], c["path"], c["name"]): c for c in _read_portable_chromium_cookies(base, strict=True)}
        pending_by_key = {(c["domain"], c["path"], c["name"]): c for c in read_pending_session_cookies(base, strict=True)}
        for candidate in (base / rel for rel in CHROMIUM_COOKIE_DATABASES):
            if candidate.is_file() and not candidate.is_symlink():
                for legacy_item in _read_plaintext_rows_from_sqlite(candidate):
                    lkey = (legacy_item["domain"], legacy_item["path"], legacy_item["name"])
                    by_key.setdefault(lkey, legacy_item)
                    pending_by_key.setdefault(lkey, legacy_item)
        for c in items:
            key = (c["domain"], c["path"], c["name"])
            by_key[key] = c
            pending_by_key[key] = c
        portable = list(by_key.values())
        pending = list(pending_by_key.values())

    # Encrypt payloads in memory FIRST (fail-closed) before touching SQLite or snapshots.
    portable_encoded = (
        secret_store.encrypt(json.dumps(portable, ensure_ascii=False))
        if portable
        else None
    )
    pending_encoded = (
        secret_store.encrypt(json.dumps(pending, ensure_ascii=False))
        if pending
        else None
    )

    # Persist encrypted snapshots atomically BEFORE scrubbing SQLite so disk-full
    # or write failures never wipe SQLite sessions (Issue #227). Snapshot prior bytes
    # so a subsequent SQLite scrub error rolls snapshots back cleanly.
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    portable_target = base / CHROMIUM_PORTABLE_FILENAME
    pending_target = base / PENDING_SESSION_FILENAME
    prev_portable = (
        portable_target.read_bytes()
        if (portable_target.is_file() and not portable_target.is_symlink())
        else None
    )
    prev_pending = (
        pending_target.read_bytes()
        if (pending_target.is_file() and not pending_target.is_symlink())
        else None
    )

    if portable_encoded is not None:
        secret_store._write_atomic_bytes(portable_target, portable_encoded.encode("utf-8"))
    if pending_encoded is not None:
        secret_store._write_atomic_bytes(pending_target, pending_encoded.encode("utf-8"))

    scrub_fn = _facade("_scrub_sqlite_file", _scrub_sqlite_file)
    try:
        # Maintain an empty/scrubbed v24 SQLite container with ZERO plaintext cookie rows.
        incoming_keys = [(c["domain"], c["path"], c["name"]) for c in items]
        scrub_fn(
            db_path,
            delete_all=replace_all,
            delete_keys=() if replace_all else incoming_keys,
            ensure_schema=True,
            scrub_all_plaintext=True,
        )
        if not replace_all:
            other = (
                (base / "Default" / "Cookies")
                if db_path.parent.name == "Network"
                else (base / "Default" / "Network" / "Cookies")
            )
            if other.is_file() and not other.is_symlink():
                scrub_fn(
                    other,
                    delete_keys=incoming_keys,
                    ensure_schema=False,
                    scrub_all_plaintext=True,
                )
    except BaseException:
        if portable_encoded is not None:
            if prev_portable is None:
                portable_target.unlink(missing_ok=True)
            else:
                secret_store._write_atomic_bytes(portable_target, prev_portable)
        if pending_encoded is not None:
            if prev_pending is None:
                pending_target.unlink(missing_ok=True)
            else:
                secret_store._write_atomic_bytes(pending_target, prev_pending)
        raise

    if replace_all and db_path.parent.name == "Network":
        # An older database can coexist after an upgrade. Never discard it
        # before the replacement transaction succeeds.
        legacy = base / "Default" / "Cookies"
        for suffix in ("", "-journal", "-shm", "-wal"):
            Path(str(legacy) + suffix).unlink(missing_ok=True)

    if portable_encoded is None:
        portable_target.unlink(missing_ok=True)
    elif db_path.is_file() and not db_path.is_symlink():
        try:
            aligned_ts = max(time.time(), db_path.stat().st_mtime)
            os.utime(portable_target, (aligned_ts, aligned_ts))
        except OSError:
            pass
    if pending_encoded is None:
        pending_target.unlink(missing_ok=True)
    if replace_all and not items:
        clear_pending_cookie_errors(base)

    host_platform.repair_profile_sandbox_acls(base)
    return {"applied": len(items), "mode": mode}


def read_cookies(
    user_data_dir: str | Path, domain: str = "", *, engine: str = "chromium", strict: bool = False
) -> list[dict[str, Any]]:
    return read_chromium_cookies(user_data_dir, domain, strict=strict)


def write_cookies(
    user_data_dir: str | Path,
    cookies: Iterable[dict[str, Any]],
    mode: str = "merge",
    *,
    engine: str = "chromium",
) -> dict[str, int | str]:
    return write_chromium_cookies(user_data_dir, cookies, mode=mode)


def hydrate_portable_chromium_cookies(
    user_data_dir: str | Path, *, backup_key: bytes | None = None
) -> int:
    """Re-encrypt portable & pending Chromium cookies after backup restore with the
    destination master key and queue them for CDP injection on launch — never
    writing plaintext cookie values into SQLite. Also scrubs any legacy plaintext
    rows from pre-#25 backups.
    """
    base = Path(user_data_dir)
    pending_path = base / PENDING_SESSION_FILENAME
    portable_path = base / CHROMIUM_PORTABLE_FILENAME

    pending_items: list[dict[str, Any]] = []
    if pending_path.is_file() and not pending_path.is_symlink():
        pending_items = read_pending_session_cookies(base, key=backup_key, strict=True)

    portable_items: list[dict[str, Any]] = []
    if portable_path.is_file() and not portable_path.is_symlink():
        portable_items = _read_portable_chromium_cookies(base, key=backup_key, strict=True)

    legacy_plaintext: list[dict[str, Any]] = []
    for candidate in (base / rel for rel in CHROMIUM_COOKIE_DATABASES):
        if candidate.is_file() and not candidate.is_symlink():
            legacy_plaintext.extend(_read_plaintext_rows_from_sqlite(candidate))

    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in portable_items:
        by_key[(item["domain"], item["path"], item["name"])] = item
    for item in legacy_plaintext:
        by_key[(item["domain"], item["path"], item["name"])] = item

    pending_by_key: dict[tuple[str, str, str], dict[str, Any]] = dict(by_key)
    for item in pending_items:
        key = (item["domain"], item["path"], item["name"])
        pending_by_key[key] = item
        by_key.setdefault(key, item)

    merged_portable = list(by_key.values())
    merged_pending = list(pending_by_key.values())

    save_portable_fn = _facade("save_portable_chromium_cookies", save_portable_chromium_cookies)
    save_pending_fn = _facade("save_pending_session_cookies", save_pending_session_cookies)

    if merged_portable:
        save_portable_fn(base, merged_portable)
    elif portable_path.exists():
        portable_path.unlink(missing_ok=True)

    if merged_pending:
        save_pending_fn(base, merged_pending)
    elif pending_path.exists():
        pending_path.unlink(missing_ok=True)

    quarantined_path = base / QUARANTINED_COOKIES_FILENAME
    if quarantined_path.is_file() and not quarantined_path.is_symlink():
        quarantined_items = read_quarantined_cookies(base, key=backup_key, strict=True)
        if quarantined_items:
            _save_quarantined_cookies(base, quarantined_items)
        else:
            quarantined_path.unlink(missing_ok=True)

    scrub_fn = _facade("_scrub_sqlite_file", _scrub_sqlite_file)
    delete_keys = list(by_key.keys())
    for candidate in (base / rel for rel in CHROMIUM_COOKIE_DATABASES):
        if candidate.is_file() and not candidate.is_symlink():
            scrub_fn(
                candidate,
                delete_keys=delete_keys,
                ensure_schema=False,
                scrub_all_plaintext=True,
            )

    host_platform.repair_profile_sandbox_acls(base)
    return len(merged_portable)


def prepare_profile_cookies_for_launch(user_data_dir: str | Path) -> list[dict[str, Any]]:
    """Repair OS sandbox ACLs, scrub legacy plaintext rows, and self-heal empty SQLite cookie stores.

    If a previous session fell back to an in-memory CookieMonster (for example,
    after a v1.0.22/v1.0.23 cross-directory ``os.replace`` stripped Windows LPAC
    ACLs on ``Default\\Network\\Cookies``) so ``moltskin-pending-session-cookies.enc``
    was already consumed while ``Cookies`` SQLite remained 0 rows, re-queue
    unexpired persistent cookies from ``moltskin-portable-cookies.enc`` so logins
    recover automatically on launch (#425).
    """
    base = Path(user_data_dir)
    host_platform.repair_profile_sandbox_acls(base)
    _facade("scrub_plaintext_cookies", scrub_plaintext_cookies)(base)
    host_platform.repair_profile_sandbox_acls(base)

    read_pending_fn = _facade("read_pending_session_cookies", read_pending_session_cookies)
    pending = read_pending_fn(base, strict=True)
    if pending:
        return pending

    portable_path = base / CHROMIUM_PORTABLE_FILENAME
    if not portable_path.is_file() or portable_path.is_symlink():
        return pending
    if _facade("_native_storage_occupied", _native_storage_occupied)(base):
        return pending

    try:
        portable_mtime = portable_path.stat().st_mtime
        newest_db_mtime = 0.0
        for rel in CHROMIUM_COOKIE_DATABASES:
            cand = base / rel
            if cand.is_file() and not cand.is_symlink():
                newest_db_mtime = max(newest_db_mtime, cand.stat().st_mtime)
        # Do not revive cookies when Chromium actively flushed a newer 0-row DB
        # (e.g. user cleared browser data right before an unconfirmed crash).
        if newest_db_mtime > portable_mtime + 0.001:
            return pending
    except OSError:
        return pending

    now_ts = time.time()
    read_portable_fn = _facade("_read_portable_chromium_cookies", _read_portable_chromium_cookies)
    unexpired = [
        item
        for item in read_portable_fn(base, strict=True)
        if item.get("expires", -1) != -1 and float(item.get("expires") or 0) > now_ts
    ]
    if not unexpired:
        return pending

    save_pending_fn = _facade("save_pending_session_cookies", save_pending_session_cookies)
    with _pending_ctx(base):
        if not read_pending_fn(base, strict=True):
            save_pending_fn(base, unexpired)
    return read_pending_fn(base, strict=True)


def _pending_ctx(base: Path):
    from .schema import pending_lock

    return _facade("pending_lock", pending_lock)(base)

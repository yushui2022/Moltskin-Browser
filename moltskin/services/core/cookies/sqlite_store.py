"""Read-only Chromium SQLite inspection, strict snapshot checks, and plaintext scrubbing."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import Any

from .formats import _normalize_persisted, normalize_snapshot
from .os_crypt import decrypt_cookie_encrypted_value, resolve_local_cookie_keys
from .queues import (
    _read_portable_chromium_cookies,
    has_pending_session_cookies,
    read_pending_session_cookies,
    read_quarantined_cookies,
    save_pending_session_cookies,
    save_portable_chromium_cookies,
)
from .schema import (
    CHROMIUM_COOKIE_DATABASES,
    CHROMIUM_INT_TO_SAME_SITE,
    CHROMIUM_PORTABLE_FILENAME,
    CHROMIUM_SCHEMA,
    PENDING_SESSION_FILENAME,
    CookieImportError,
    CookieSnapshotError,
    _chromium_now_utc,
    _chromium_utc_to_unix,
    _facade,
    _unix_to_chromium_utc,
    pending_lock,
)


def _native_storage_occupied(base: Path) -> bool:
    """Inspect both Chromium layouts in read-only mode, including opaque rows and WAL."""
    occupied = False
    try:
        for relative in CHROMIUM_COOKIE_DATABASES:
            path = base / relative
            companions = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
            if any(p.is_symlink() for p in (base, base / "Default", path.parent, path, *companions)):
                raise CookieSnapshotError("Cookie 数据库路径异常，已停止补写")
            try:
                path.stat()
            except FileNotFoundError:
                if any(p.exists() for p in companions):
                    raise CookieSnapshotError("Cookie 数据库缺失但仍有日志，已停止补写")
                continue
            if not path.is_file() or any(p.exists() and not p.is_file() for p in companions):
                raise CookieSnapshotError("Cookie 数据库路径异常，已停止补写")
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as conn:
                if conn.execute("SELECT 1 FROM cookies LIMIT 1").fetchone() is not None:
                    occupied = True
    except (OSError, sqlite3.Error) as exc:
        raise CookieSnapshotError("无法确认 Chromium Cookie 数据库是否为空，未写入任何数据") from exc
    return occupied


def cookie_import_state(
    user_data_dir: str | Path, expected: list[dict[str, Any]] | None = None,
) -> str:
    """Return empty, occupied or a verifiable partial write. Unreadable state always raises."""
    base = Path(user_data_dir)
    native = _native_storage_occupied(base)
    portable = _read_portable_chromium_cookies(base, strict=True)
    pending = read_pending_session_cookies(base, strict=True)
    quarantine = read_quarantined_cookies(base, strict=True)
    if native or quarantine:
        return "occupied"
    if not portable and not pending:
        return "empty"
    if expected:
        wanted = normalize_snapshot(expected)
        if ((not portable or normalize_snapshot(portable) == wanted)
                and (not pending or normalize_snapshot(pending) == wanted)):
            if not pending:
                return "missing_pending"
            if not portable:
                return "missing_portable"
            return "complete"
    return "occupied"


def has_stored_cookies(user_data_dir: str | Path) -> bool:
    return cookie_import_state(user_data_dir) != "empty"


def confirm_empty_after_exit(base: Path, started_at: str) -> None:
    """Only a clean exit and a freshly committed empty store can confirm a clear."""
    snapshot = base / CHROMIUM_PORTABLE_FILENAME
    if not snapshot.is_file() or snapshot.is_symlink() or (base / PENDING_SESSION_FILENAME).exists():
        return
    paths = (base / name for name in CHROMIUM_COOKIE_DATABASES)
    databases = [p for p in paths if p.exists()]
    if len(databases) != 1:
        return
    path = databases[0]
    if not path.is_file() or path.resolve() != path:
        return
    if path.stat().st_mtime <= max(snapshot.stat().st_mtime, datetime.fromisoformat(started_at).timestamp()):
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as conn:
        if conn.execute("SELECT 1 FROM cookies LIMIT 1").fetchone() is not None:
            return
        if conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            return
    if _read_portable_chromium_cookies(base, strict=True):
        snapshot.unlink(missing_ok=True)


def _query_cookie_db_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        if row is not None:
            val = row[0] if not isinstance(row, sqlite3.Row) else row["value"]
            return int(val)
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return 24


def _open_cookie_db_readonly(candidate: Path) -> tuple[sqlite3.Connection, tempfile.TemporaryDirectory[str] | None]:
    """Open a Chromium Cookies SQLite DB without mutating its file or mtime (staging WAL companions if needed)."""
    companions = [Path(str(candidate) + sfx) for sfx in ("-wal", "-shm", "-journal")]
    has_wal_or_journal = any(p.is_file() and p.stat().st_size > 0 for p in companions)
    if not has_wal_or_journal:
        try:
            conn = sqlite3.connect(candidate.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn, None
        except sqlite3.Error:
            pass
    tmp = tempfile.TemporaryDirectory(prefix="moltskin-cookies-ro-")
    try:
        staged = Path(tmp.name) / candidate.name
        shutil.copy2(candidate, staged)
        for sfx in ("-wal", "-journal"):
            comp = Path(str(candidate) + sfx)
            if comp.is_file() and not comp.is_symlink():
                shutil.copy2(comp, Path(str(staged) + sfx))
        conn = sqlite3.connect(staged, timeout=5)
        return conn, tmp
    except Exception:
        tmp.cleanup()
        raise


def reconcile_portable_snapshot_from_sqlite(
    user_data_dir: str | Path,
    *,
    allow_empty_after: float | None = None,
) -> bool:
    """Refresh ``moltskin-portable-cookies.enc`` offline from Chromium's SQLite DB after clean exit.

    Succeeds only when every persistent unpartitioned cookie row in SQLite is either
    plaintext or cryptographically decrypted & domain-hash verified via local OS keys
    (Windows DPAPI ``Local State`` ``v10`` / Linux ``--password-store=basic`` ``v10``).
    Never runs while uninjected pending session cookies exist (Issue #32).
    """
    base = Path(user_data_dir)
    if not base.is_dir() or base.is_symlink() or has_pending_session_cookies(base):
        return False
    local_keys = resolve_local_cookie_keys(base)
    if not local_keys:
        return False

    candidates: list[Path] = []
    for rel in CHROMIUM_COOKIE_DATABASES:
        cand = base / rel
        companions = [Path(str(cand) + sfx) for sfx in ("-wal", "-shm", "-journal")]
        if any(p.is_symlink() for p in (base, base / "Default", cand.parent, cand, *companions)):
            return False
        if cand.exists():
            if not cand.is_file() or any(p.exists() and not p.is_file() for p in companions):
                return False
            candidates.append(cand)
    if not candidates:
        return False

    persistent_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    latest_rank_by_key: dict[tuple[str, str, str, str], tuple[int, int]] = {}
    saw_valid_table = False
    total_sqlite_rows = 0
    newest_db_mtime = 0.0

    for cand in candidates:
        try:
            newest_db_mtime = max(newest_db_mtime, cand.stat().st_mtime)
        except OSError:
            return False

        last_err: Exception | None = None
        rows = None
        db_version = 24
        has_last_update = False
        has_creation = False
        for attempt in range(4):
            conn = None
            tmp_ctx = None
            try:
                conn, tmp_ctx = _open_cookie_db_readonly(cand)
                if conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    return False
                conn.row_factory = sqlite3.Row
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'").fetchone() is None:
                    rows = []
                    break
                saw_valid_table = True
                db_version = _query_cookie_db_version(conn)
                col_names = {str(r[1]) for r in conn.execute("PRAGMA table_info(cookies)").fetchall()}
                has_last_update = "last_update_utc" in col_names
                has_creation = "creation_utc" in col_names
                extra_cols = ""
                if has_last_update:
                    extra_cols += ", last_update_utc"
                if has_creation:
                    extra_cols += ", creation_utc"
                rows = conn.execute(
                    "SELECT host_key, top_frame_site_key, has_cross_site_ancestor, name, value, "
                    "encrypted_value, path, expires_utc, is_secure, is_httponly, has_expires, "
                    f"is_persistent, samesite{extra_cols} FROM cookies"
                ).fetchall()
                break
            except (sqlite3.OperationalError, PermissionError) as exc:
                last_err = exc
                time.sleep(0.06 * (attempt + 1))
            except (sqlite3.Error, OSError):
                return False
            finally:
                if conn is not None:
                    conn.close()
                if tmp_ctx is not None:
                    tmp_ctx.cleanup()
        if rows is None or last_err is not None and not saw_valid_table:
            return False
        total_sqlite_rows += len(rows)

        seen_in_db: set[tuple[str, str, str, str]] = set()
        for row in rows:
            val = str(row["value"] or "")
            enc = bytes(row["encrypted_value"] or b"")
            is_session = not row["has_expires"] or not row["is_persistent"]
            top_site = str(row["top_frame_site_key"] or "")
            if enc and not val and top_site:
                continue
            key = (str(row["host_key"]), str(row["path"] or "/"), str(row["name"]), top_site)
            if top_site or (row["has_cross_site_ancestor"] and not enc) or key in seen_in_db:
                return False
            seen_in_db.add(key)
            row_rank = (
                int(row["last_update_utc"] or 0) if has_last_update else 0,
                int(row["creation_utc"] or 0) if has_creation else 0,
            )
            prev_rank = latest_rank_by_key.get(key)
            if prev_rank is not None and row_rank <= prev_rank:
                continue
            if is_session:
                latest_rank_by_key[key] = row_rank
                persistent_by_key.pop(key, None)
                continue
            if val and enc:
                return False
            if enc and not val:
                decrypted = decrypt_cookie_encrypted_value(
                    enc,
                    host_key=str(row["host_key"]),
                    db_version=db_version,
                    keys=local_keys,
                )
                if decrypted is None:
                    return False
                val = decrypted
            expires = _chromium_utc_to_unix(int(row["expires_utc"] or 0))
            if expires <= 0:
                latest_rank_by_key[key] = row_rank
                persistent_by_key.pop(key, None)
                continue
            raw_cookie = {
                "name": str(row["name"]),
                "value": val,
                "domain": str(row["host_key"]),
                "path": str(row["path"] or "/"),
                "expires": expires,
                "secure": bool(row["is_secure"]),
                "httpOnly": bool(row["is_httponly"]),
                "sameSite": CHROMIUM_INT_TO_SAME_SITE.get(row["samesite"], "unspecified"),
            }
            if row["has_cross_site_ancestor"]:
                raw_cookie["isPartitionedAttributeSet"] = True
            try:
                persistent_by_key[key] = _normalize_persisted(raw_cookie)
                latest_rank_by_key[key] = row_rank
            except CookieImportError:
                return False

    if not saw_valid_table:
        return False
    if not persistent_by_key:
        # Never unlink an existing portable cookie snapshot merely because SQLite
        # contains only session/CHIPS rows, has dual DB files, or predates the
        # portable snapshot (Issue #420). Require the same strict clear invariants
        # as confirm_empty_after_exit(): single DB, 0 total rows, and DB mtime
        # strictly newer than both the portable snapshot and allow_empty_after.
        snapshot = base / CHROMIUM_PORTABLE_FILENAME
        if allow_empty_after is None or len(candidates) != 1 or total_sqlite_rows > 0:
            return False
        if not snapshot.is_file() or snapshot.is_symlink():
            return False
        try:
            if newest_db_mtime <= max(snapshot.stat().st_mtime, allow_empty_after):
                return False
        except OSError:
            return False

    save_fn = _facade("save_portable_chromium_cookies", save_portable_chromium_cookies)
    with pending_lock(base):
        if has_pending_session_cookies(base):
            return False
        save_fn(base, list(persistent_by_key.values()))
    return True


def align_portable_mtime_after_confirmed_stop(
    user_data_dir: str | Path,
    *,
    stop_started_utc: int,
) -> bool:
    """Align portable snapshot mtime after a graceful ``stop()`` when OS keychain blocks offline decrypt.

    Succeeds only if every persistent unpartitioned SQLite cookie key was already exported
    into ``moltskin-portable-cookies.enc`` milliseconds earlier during the same ``stop()``
    call and its ``last_update_utc`` fell within ``[stop_started_utc, now + 1s]``.
    """
    base = Path(user_data_dir)
    snapshot = base / CHROMIUM_PORTABLE_FILENAME
    if not snapshot.is_file() or snapshot.is_symlink() or has_pending_session_cookies(base):
        return False
    try:
        exported = {
            (item["domain"], item["path"], item["name"], ""): item
            for item in _read_portable_chromium_cookies(base, strict=True)
            if item.get("expires", -1) != -1
        }
    except CookieSnapshotError:
        return False
    if not exported:
        return False
    portable_time = _unix_to_chromium_utc(snapshot.stat().st_mtime)
    upper_utc = _chromium_now_utc() + 1_000_000
    needs_touch = False
    max_upd_utc = portable_time

    for rel in CHROMIUM_COOKIE_DATABASES:
        cand = base / rel
        if not cand.is_file() or cand.is_symlink():
            continue
        conn = None
        tmp_ctx = None
        try:
            conn, tmp_ctx = _open_cookie_db_readonly(cand)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT host_key, top_frame_site_key, name, value, encrypted_value, path, "
                "has_expires, is_persistent, last_update_utc FROM cookies"
            ).fetchall()
            for row in rows:
                is_session = not row["has_expires"] or not row["is_persistent"]
                top_site = str(row["top_frame_site_key"] or "")
                enc = bytes(row["encrypted_value"] or b"")
                val = str(row["value"] or "")
                if is_session or (enc and not val and top_site):
                    continue
                key = (str(row["host_key"]), str(row["path"] or "/"), str(row["name"]), top_site)
                if key not in exported:
                    return False
                upd = int(row["last_update_utc"] or 0)
                if upd > portable_time:
                    if not (stop_started_utc - 1_000_000 <= upd <= upper_utc):
                        return False
                    needs_touch = True
                    max_upd_utc = max(max_upd_utc, upd)
        except (sqlite3.Error, OSError):
            return False
        finally:
            if conn is not None:
                conn.close()
            if tmp_ctx is not None:
                tmp_ctx.cleanup()

    if needs_touch:
        try:
            target_ts = max(time.time(), _chromium_utc_to_unix(max_upd_utc) + 0.002)
            os.utime(snapshot, (target_ts, target_ts))
            return True
        except OSError:
            return False
    return False


def read_chromium_cookies(user_data_dir: str | Path, domain: str = "", *, strict: bool = False) -> list[dict[str, Any]]:
    base = Path(user_data_dir)
    if strict and (not base.is_dir() or base.is_symlink()):
        raise CookieSnapshotError("源窗口目录缺失或异常，未覆盖目标窗口")
    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for item in _read_portable_chromium_cookies(base, strict=strict):
        merged[(item["domain"], item["path"], item["name"], "")] = item
    pending_items = read_pending_session_cookies(base, strict=strict)
    pending_keys: set[tuple[str, str, str, str]] = set()
    for item in pending_items:
        pkey = (item["domain"], item["path"], item["name"], "")
        pending_keys.add(pkey)
        if not strict:
            merged.setdefault(pkey, item)
    portable_time = _unix_to_chromium_utc((base / CHROMIUM_PORTABLE_FILENAME).stat().st_mtime) if strict and merged else 0
    local_keys: list[tuple[str, bytes]] | None = None
    seen = set()
    sqlite_rank_by_key: dict[tuple[str, str, str, str], int] = {}
    has_db = False

    for candidate in (base / rel for rel in CHROMIUM_COOKIE_DATABASES):
        if strict:
            if (any(p.is_symlink() for p in (base, base / "Default", candidate.parent, candidate))
                    or (candidate.exists() and not candidate.is_file())):
                raise CookieSnapshotError("Cookie 数据库路径异常")
        if not candidate.is_file() or candidate.is_symlink():
            continue
        has_db = True
        conn = None
        tmp_ctx = None
        try:
            conn, tmp_ctx = _open_cookie_db_readonly(candidate)
            conn.row_factory = sqlite3.Row
            db_version = _query_cookie_db_version(conn)
            rows = conn.execute(
                "SELECT host_key, top_frame_site_key, has_cross_site_ancestor, name, value, "
                "encrypted_value, path, expires_utc, is_secure, is_httponly, has_expires, "
                "is_persistent, samesite, last_update_utc FROM cookies"
            ).fetchall()
            for row in rows:
                val = row["value"] or ""
                enc = row["encrypted_value"] or b""
                is_session = not row["has_expires"] or not row["is_persistent"]
                expires = -1 if is_session else _chromium_utc_to_unix(int(row["expires_utc"] or 0))
                top_site = row["top_frame_site_key"] or ""
                key = (row["host_key"], row["path"] or "/", row["name"], top_site)
                row_upd_utc = int(row["last_update_utc"] or 0)
                if strict:
                    # Native Chromium sessions routinely store third-party CHIPS
                    # partitioned cookies (Cloudflare/Stripe/YouTube embeds) as
                    # encrypted rows with a non-empty top_frame_site_key. Skip
                    # those native rows instead of blocking sync/backup, while
                    # still rejecting plaintext/imported scoped rows and
                    # duplicate unpartitioned keys.
                    if enc and not val and top_site:
                        continue
                    if top_site or (row["has_cross_site_ancestor"] and not enc) or key in seen:
                        raise CookieSnapshotError("含有当前格式无法完整表示的 Cookie，已暂停同步")
                    seen.add(key)
                else:
                    if enc and not val and top_site:
                        continue
                    prev_upd_utc = sqlite_rank_by_key.get(key)
                    if prev_upd_utc is not None and row_upd_utc <= prev_upd_utc:
                        continue
                if enc and not val:
                    if is_session:
                        if strict:
                            merged.pop(key, None)
                        continue
                    needs_decrypt = (
                        not strict
                        or key not in merged
                        or merged[key]["expires"] == -1
                        or int(row["last_update_utc"]) > portable_time
                    )
                    if needs_decrypt:
                        if local_keys is None:
                            local_keys = resolve_local_cookie_keys(base)
                        decrypted = (
                            decrypt_cookie_encrypted_value(
                                bytes(enc),
                                host_key=str(row["host_key"]),
                                db_version=db_version,
                                keys=local_keys,
                            )
                            if local_keys
                            else None
                        )
                        if decrypted is not None:
                            val = decrypted
                        else:
                            if strict:
                                raise CookieSnapshotError(
                                    "浏览器有未确认的持久化更改，请重新打开窗口并从面板关闭后再同步"
                                )
                            continue
                    else:
                        continue
                item: dict[str, Any] = {
                    "name": row["name"],
                    "value": val,
                    "domain": row["host_key"],
                    "path": row["path"] or "/",
                    "expires": expires,
                    "secure": bool(row["is_secure"]),
                    "httpOnly": bool(row["is_httponly"]),
                    "sameSite": CHROMIUM_INT_TO_SAME_SITE.get(row["samesite"], "unspecified"),
                }
                if top_site:
                    item["partitionKey"] = top_site
                    item["isPartitionedAttributeSet"] = True
                elif row["has_cross_site_ancestor"]:
                    item["isPartitionedAttributeSet"] = True
                merged[key] = item
                if not strict:
                    sqlite_rank_by_key[key] = row_upd_utc
        except sqlite3.Error as exc:
            if strict:
                raise CookieSnapshotError("Cookie 数据库暂时无法读取，请检查后重试") from exc
            continue
        finally:
            if conn is not None:
                conn.close()
            if tmp_ctx is not None:
                tmp_ctx.cleanup()

    if strict and has_db and any(
        key not in seen and key not in pending_keys and item["expires"] != -1
        for key, item in merged.items()
    ):
        raise CookieSnapshotError("便携快照与浏览器数据库不一致，请重新打开窗口并从面板关闭")
    if strict:
        for item in pending_items:
            if merged.get((item["domain"], item["path"], item["name"], "")) != item:
                raise CookieSnapshotError("待恢复的会话文件与窗口数据不一致，请检查后重试")
    needle = domain.lower().lstrip(".") if domain else ""
    items = [
        item
        for item in merged.values()
        if not needle or needle in item["domain"].lower()
    ]
    return sorted(items, key=lambda item: (item["domain"], item["name"], item["path"], item.get("partitionKey", "")))


def _row_to_cookie(row: sqlite3.Row) -> dict[str, Any] | None:
    val = row["value"] or ""
    if not val:
        return None
    is_session = not row["has_expires"] or not row["is_persistent"]
    expires = -1 if is_session else _chromium_utc_to_unix(int(row["expires_utc"] or 0))
    raw = {
        "name": row["name"],
        "value": val,
        "domain": row["host_key"],
        "path": row["path"] or "/",
        "expires": expires,
        "secure": bool(row["is_secure"]),
        "httpOnly": bool(row["is_httponly"]),
        "sameSite": CHROMIUM_INT_TO_SAME_SITE.get(row["samesite"], "unspecified"),
    }
    try:
        return _normalize_persisted(raw)
    except CookieImportError:
        return None


def _read_plaintext_rows_from_sqlite(db_path: Path) -> list[dict[str, Any]]:
    """Read unpartitioned legacy plaintext rows (``value != ''``) from a Chromium Cookies SQLite DB."""
    if not db_path.is_file() or db_path.is_symlink():
        return []
    conn = None
    try:
        try:
            conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            conn = sqlite3.connect(db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'").fetchone() is None:
            return []
        rows = conn.execute(
            "SELECT host_key, name, value, path, expires_utc, is_secure, is_httponly, "
            "has_expires, is_persistent, samesite "
            "FROM cookies WHERE value != '' AND top_frame_site_key = ''"
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            parsed = _row_to_cookie(row)
            if parsed is not None:
                items.append(parsed)
        return items
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def _has_plaintext_rows_fast(db_path: Path) -> bool:
    if not db_path.is_file() or db_path.is_symlink():
        return False
    conn = None
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'").fetchone() is None:
            return False
        return (
            conn.execute(
                "SELECT 1 FROM cookies WHERE value != '' AND top_frame_site_key = '' LIMIT 1"
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        # e.g. WAL file present without -shm; fall back to full check
        return Path(str(db_path) + "-wal").is_file()
    finally:
        if conn is not None:
            conn.close()


def _scrub_sqlite_file(
    db_path: Path,
    *,
    delete_all: bool = False,
    delete_keys: Iterable[tuple[str, str, str]] = (),
    ensure_schema: bool = False,
    scrub_all_plaintext: bool = True,
    scrub_partitioned_plaintext: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Maintain Chromium's v24 cookie SQLite container without ever storing plaintext cookie values.

    When rows are deleted, checkpoints any WAL, switches ``journal_mode=DELETE``, and
    runs ``VACUUM`` so deleted plaintext strings do not linger in SQLite free pages.
    """
    if not db_path.exists() and not ensure_schema:
        return [], 0
    if ensure_schema:
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Open normally so SQLite recovers/checkpoints any committed WAL frames first.
    conn = sqlite3.connect(db_path, timeout=10)
    extracted: list[dict[str, Any]] = []
    deleted = 0
    try:
        conn.row_factory = sqlite3.Row
        has_table = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'").fetchone()
            is not None
        )
        if not has_table:
            if not ensure_schema:
                return [], 0
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(CHROMIUM_SCHEMA)
        if ensure_schema:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(CHROMIUM_SCHEMA)
        rows = conn.execute(
            "SELECT host_key, name, value, path, expires_utc, is_secure, is_httponly, "
            "has_expires, is_persistent, samesite "
            "FROM cookies WHERE value != '' AND top_frame_site_key = ''"
        ).fetchall()
        for row in rows:
            parsed = _row_to_cookie(row)
            if parsed is not None:
                extracted.append(parsed)

        keys = list(delete_keys)
        needs_write = ensure_schema or delete_all or bool(keys) or (scrub_all_plaintext and bool(rows))
        if scrub_partitioned_plaintext and not needs_write:
            needs_write = (
                conn.execute("SELECT 1 FROM cookies WHERE value != '' LIMIT 1").fetchone() is not None
            )
        if not needs_write:
            return extracted, 0

        conn.execute("BEGIN IMMEDIATE")
        if ensure_schema:
            for meta_key, meta_val in (
                ("mmap_status", "-1"),
                ("version", "24"),
                ("last_compatible_version", "24"),
            ):
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                    (meta_key, meta_val),
                )
        if delete_all:
            deleted += conn.execute("DELETE FROM cookies").rowcount or 0
        else:
            for domain, path, name in keys:
                deleted += (
                    conn.execute(
                        "DELETE FROM cookies WHERE host_key=? AND path=? AND name=? AND top_frame_site_key=''",
                        (domain, path, name),
                    ).rowcount
                    or 0
                )
            if scrub_partitioned_plaintext:
                deleted += conn.execute("DELETE FROM cookies WHERE value != ''").rowcount or 0
            elif scrub_all_plaintext:
                deleted += (
                    conn.execute("DELETE FROM cookies WHERE value != '' AND top_frame_site_key = ''").rowcount
                    or 0
                )
        conn.commit()
        if deleted > 0:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("VACUUM")
        return extracted, deleted
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def scrub_cookie_db_copy(db_path: Path) -> tuple[list[dict[str, Any]], int]:
    """Scrub ALL plaintext cookie rows (``value != ''``) from a temporary backup SQLite copy.

    Returns ``(extracted_unpartitioned_cookies, deleted_row_count)`` after ``VACUUM``.
    """
    scrub_fn = _facade("_scrub_sqlite_file", _scrub_sqlite_file)
    return scrub_fn(
        db_path,
        delete_all=False,
        ensure_schema=False,
        scrub_all_plaintext=True,
        scrub_partitioned_plaintext=True,
    )


def scrub_plaintext_cookies(user_data_dir: str | Path) -> int:
    """Migrate any legacy plaintext SQLite cookies into Fernet-encrypted snapshots and wipe them via VACUUM.

    Fast-paths without mutating files or mtimes when no plaintext rows exist.
    Fail-closed: encrypts and persists the snapshots BEFORE deleting SQLite rows.
    """
    base = Path(user_data_dir)
    if not base.is_dir() or base.is_symlink():
        return 0
    candidates = [
        base / rel
        for rel in CHROMIUM_COOKIE_DATABASES
        if (base / rel).is_file() and not (base / rel).is_symlink()
    ]
    if not candidates or not any(_has_plaintext_rows_fast(c) for c in candidates):
        return 0

    extracted: list[dict[str, Any]] = []
    dirty_candidates: list[Path] = []
    for candidate in candidates:
        rows = _read_plaintext_rows_from_sqlite(candidate)
        if rows:
            extracted.extend(rows)
            dirty_candidates.append(candidate)
    if not extracted:
        return 0

    portable_by_key = {
        (c["domain"], c["path"], c["name"]): c for c in _read_portable_chromium_cookies(base, strict=True)
    }
    pending_by_key = {
        (c["domain"], c["path"], c["name"]): c for c in read_pending_session_cookies(base, strict=True)
    }
    for item in extracted:
        key = (item["domain"], item["path"], item["name"])
        portable_by_key[key] = item
        pending_by_key[key] = item

    # Fail-closed: persist encrypted snapshots first so master-key failure never drops cookies.
    _facade("save_portable_chromium_cookies", save_portable_chromium_cookies)(base, list(portable_by_key.values()))
    _facade("save_pending_session_cookies", save_pending_session_cookies)(base, list(pending_by_key.values()))

    scrub_fn = _facade("_scrub_sqlite_file", _scrub_sqlite_file)
    removed = 0
    for candidate in dirty_candidates:
        _, count = scrub_fn(candidate, ensure_schema=False, scrub_all_plaintext=True)
        removed += count
    return removed


def migrate_all_plaintext_cookies(
    profiles_dir: str | Path,
    *,
    is_running: Any | None = None,
) -> dict[str, int]:
    """Startup sweep: migrate and VACUUM-wipe legacy plaintext cookie DBs for all stopped profiles."""
    root = Path(profiles_dir)
    migrated_profiles = 0
    migrated_cookies = 0
    if not root.is_dir() or root.is_symlink():
        return {"profiles_migrated": 0, "cookies_migrated": 0}
    for entry in root.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        if is_running is not None:
            try:
                if is_running(entry):
                    continue
            except Exception:  # noqa: BLE001
                continue
        try:
            count = scrub_plaintext_cookies(entry)
        except Exception:  # noqa: BLE001 - never let one locked/broken profile block startup
            continue
        if count > 0:
            migrated_profiles += 1
            migrated_cookies += count
    return {"profiles_migrated": migrated_profiles, "cookies_migrated": migrated_cookies}

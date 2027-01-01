"""Constants, lock stripes, exceptions, SQLite schema, and Chromium epoch helpers."""

from __future__ import annotations

from pathlib import Path
import sys
from threading import RLock
import time
from typing import Any

CHROMIUM_PORTABLE_FILENAME = "moltskin-portable-cookies.enc"
PENDING_SESSION_FILENAME = "moltskin-pending-session-cookies.enc"
PENDING_ERRORS_FILENAME = "moltskin-pending-cookie-errors.json"
QUARANTINED_COOKIES_FILENAME = "moltskin-quarantined-cookies.enc"
CHROMIUM_COOKIE_DATABASES = ("Default/Network/Cookies", "Default/Cookies")
CHROMIUM_COOKIE_FILES = (
    CHROMIUM_PORTABLE_FILENAME, PENDING_SESSION_FILENAME,
    *(path + suffix for path in CHROMIUM_COOKIE_DATABASES for suffix in ("", "-journal", "-wal", "-shm")),
)
CHROMIUM_EPOCH_DELTA = 11644473600

# Keep read/modify/write operations on the same local queue together. Fixed
# stripes avoid a growing registry when thousands of profiles come and go.
_QUEUE_LOCKS = tuple(RLock() for _ in range(64))


def pending_lock(base: str | Path):
    return _QUEUE_LOCKS[hash(Path(base).resolve()) % len(_QUEUE_LOCKS)]


def _facade(name: str, default: Any) -> Any:
    """Resolve a symbol through the ``cookies`` package facade for monkeypatch support."""
    mod = sys.modules.get("moltskin.services.core.cookies")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


CHROMIUM_SAME_SITE_TO_INT = {
    "unspecified": -1,
    "none": 0,
    "no_restriction": 0,
    "lax": 1,
    "strict": 2,
}
CHROMIUM_INT_TO_SAME_SITE = {
    -1: "unspecified",
    0: "no_restriction",
    1: "lax",
    2: "strict",
}

CHROMIUM_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY,
  value LONGVARCHAR
);
CREATE TABLE IF NOT EXISTS cookies(
  creation_utc INTEGER NOT NULL,
  host_key TEXT NOT NULL,
  top_frame_site_key TEXT NOT NULL,
  name TEXT NOT NULL,
  value TEXT NOT NULL,
  encrypted_value BLOB NOT NULL,
  path TEXT NOT NULL,
  expires_utc INTEGER NOT NULL,
  is_secure INTEGER NOT NULL,
  is_httponly INTEGER NOT NULL,
  last_access_utc INTEGER NOT NULL,
  has_expires INTEGER NOT NULL,
  is_persistent INTEGER NOT NULL,
  priority INTEGER NOT NULL,
  samesite INTEGER NOT NULL,
  source_scheme INTEGER NOT NULL,
  source_port INTEGER NOT NULL,
  last_update_utc INTEGER NOT NULL,
  source_type INTEGER NOT NULL,
  has_cross_site_ancestor INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS cookies_unique_index
ON cookies(host_key, top_frame_site_key, has_cross_site_ancestor, name, path, source_scheme, source_port);
"""


class CookieImportError(ValueError):
    """An import error safe to show without disclosing cookie contents."""


class CookieScopeExportError(ValueError):
    """The requested format cannot represent a cookie's scope."""


class CookieSnapshotError(CookieImportError):
    """A partial result cannot safely replace a previously published state."""

    def __init__(self, message: str, code: str = "SYNC_STATE_INCOMPLETE"):
        super().__init__(message)
        self.code = code


class CookieQueueError(CookieSnapshotError):
    """Local pending or quarantined data could not be read or reconciled."""

    def __init__(self, message: str):
        super().__init__(message, "COOKIE_QUEUE_CONFLICT")


def chromium_cookies_path(user_data_dir: str | Path) -> Path:
    base = Path(user_data_dir)
    network_path, legacy_path = (base / name for name in CHROMIUM_COOKIE_DATABASES)
    if network_path.exists() or not legacy_path.exists():
        return network_path
    return legacy_path


_STALE_COOKIE_SNAPSHOT_ERRORS = (
    "未确认的持久化更改",
    "便携快照与浏览器数据库不一致",
)


def check_snapshot_source(
    base: Path,
    state: dict[str, Any],
    *,
    allow_unseeded_force: bool = False,
) -> bool:
    """Only confirmed local data may replace another copy of a window.

    Returns True when a previously stale cookie-snapshot ``needs_review`` flag was
    cryptographically reconciled from the local Chromium SQLite Cookie DB.
    """
    if state.get("had_cookie_db") and not chromium_cookies_path(base).is_file():
        raise CookieSnapshotError("上次同步的 Cookie 数据库已缺失，请检查本地文件或拉取云端版本。")
    if any(base.glob(".sync-*/previous")):
        raise CookieSnapshotError(
            "上次恢复未完成，原件保留在窗口目录的 .sync-*/previous 中。请先核对文件。",
            "SYNC_REVIEW_REQUIRED",
        )
    if state.get("needs_review"):
        last_err = str(state.get("last_error") or "")
        if any(marker in last_err for marker in _STALE_COOKIE_SNAPSHOT_ERRORS):
            from .sqlite_store import reconcile_portable_snapshot_from_sqlite

            reconcile_fn = _facade("reconcile_portable_snapshot_from_sqlite", reconcile_portable_snapshot_from_sqlite)
            if reconcile_fn(base):
                return True
        if not allow_unseeded_force:
            raise CookieSnapshotError(
                "上次退出未能确认，已暂停发布。请检查本机窗口并从面板关闭，或手动拉取云端版本。",
                "SYNC_REVIEW_REQUIRED",
            )
    return False


def _chromium_now_utc() -> int:
    return round((time.time() + CHROMIUM_EPOCH_DELTA) * 1_000_000)


def _unix_to_chromium_utc(unix_sec: float) -> int:
    if unix_sec <= 0:
        return 0
    return round((unix_sec + CHROMIUM_EPOCH_DELTA) * 1_000_000)


def _chromium_utc_to_unix(chrome_us: int) -> float:
    if not chrome_us or chrome_us <= 0:
        return -1
    return max(0.0, chrome_us / 1_000_000 - CHROMIUM_EPOCH_DELTA)

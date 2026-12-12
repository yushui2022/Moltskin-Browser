"""End-to-end encrypted (.mskin) profile bundles, 3-way BYOS team sync engine, and safe lease locks."""

from __future__ import annotations

import base64
import datetime as dt
import functools
import hashlib
import io
import json
import os
import platform
import socket
import struct
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from moltskin._platforms import current as host_platform

from . import backup, chromium_presets, config, cookies as cookie_store, db, sync_storage, vault as secret_vault
from .secret_store import decrypt, encrypt

BUNDLE_MAGIC = b"MSKIN1\x00\x00"
KDF_ITERATIONS = 260_000
INVITE_PREFIX = "mskin-team-v1:"
DEFAULT_LEASE_TTL = 120  # seconds
HEARTBEAT_INTERVAL = 45  # seconds
MAX_BUNDLE_BYTES = 100 * 1024 * 1024  # 100 MiB compressed
MAX_STATE_UNCOMPRESSED_BYTES = 250 * 1024 * 1024  # 250 MiB zip-bomb guard

_SYNC_CFG_KEY = "team_sync_config"
_DEVICE_ID_KEY = "team_sync_device_id"

_PROFILE_SYNC_FIELDS = (
    "name",
    "tags",
    "remark",
    "engine",
    "chromium_version",
    "chromium_user_agent",
    "preview_platform",
    "preview_platform_version",
    "preview_architecture",
    "local_fonts",
    "media_capture",
    "geolocation",
    "geolocation_latitude",
    "geolocation_longitude",
    "geolocation_accuracy",
    "webrtc_policy",
    "hardware_reporting",
    "canvas_readback",
    "webgl_debug_info",
    "chromium_js_heap_mb",
    "chromium_mute_audio",
    "chromium_renderer_limit",
    "chromium_hardware_concurrency",
    "chromium_device_memory",
    "browser_language",
    "browser_timezone",
    "locale_auto",
    "browser_window_size",
    "chromium_screen",
    "chromium_platform",
    "chromium_webgl",
    "chromium_canvas_noise",
    "chromium_audio_noise",
    "startup_page",
    "startup_urls",
    "block_images",
    "social_platform",
    "account_username",
    "sms_phone",
    "badge_text",
    "badge_color",
    "store_guard_enabled",
)

# Per-profile concurrency guards + monotonic lock tokens so stale close threads never delete a new lock
_guard_meta_lock = threading.Lock()
_profile_guards: dict[str, threading.RLock] = {}
_heartbeat_lock = threading.Lock()
_heartbeat_stops: dict[str, threading.Event] = {}
_active_lock_tokens: dict[str, str] = {}


def _profile_guard(profile_id: str) -> threading.RLock:
    with _guard_meta_lock:
        guard = _profile_guards.get(profile_id)
        if guard is None:
            guard = threading.RLock()
            _profile_guards[profile_id] = guard
        return guard


class TeamSyncError(RuntimeError):
    """Domain error mapped cleanly to HTTP status codes by the router."""

    def __init__(self, code: str, message: str, status: int = 400, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail or {}


# ---------------------------------------------------------------------------
# E2EE Envelope (PBKDF2-HMAC-SHA256 + Fernet, LRU-cached key derivation)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=512)
def _derive_fernet_direct(pass_bytes: bytes, salt: bytes, iterations: int) -> Fernet:
    derived = hashlib.pbkdf2_hmac("sha256", pass_bytes, salt, iterations, dklen=32)
    return Fernet(base64.urlsafe_b64encode(derived))


def _derive_fernet(passphrase: str, salt: bytes, iterations: int = KDF_ITERATIONS) -> Fernet:
    if not passphrase or len(passphrase) < 4:
        raise TeamSyncError("INVALID_PASSPHRASE", "团队/迁移包加密口令至少需要 4 位字符", 422)
    return _derive_fernet_direct(passphrase.encode("utf-8"), salt, iterations)


def encrypt_envelope(plaintext: bytes, passphrase: str) -> bytes:
    salt = os.urandom(16)
    token = _derive_fernet(passphrase, salt, KDF_ITERATIONS).encrypt(plaintext)
    return BUNDLE_MAGIC + struct.pack("!I", KDF_ITERATIONS) + salt + token


def decrypt_envelope(blob: bytes, passphrase: str) -> bytes:
    header_len = len(BUNDLE_MAGIC) + 4 + 16
    if not blob or len(blob) <= header_len or not blob.startswith(BUNDLE_MAGIC):
        raise TeamSyncError("INVALID_BUNDLE", "文件或云端数据不是有效的 Moltskin 加密同步格式", 422)
    iters = struct.unpack("!I", blob[len(BUNDLE_MAGIC) : len(BUNDLE_MAGIC) + 4])[0]
    if not (10_000 <= iters <= 2_000_000):
        raise TeamSyncError("INVALID_BUNDLE", "加密参数超出安全范围", 422)
    salt = blob[len(BUNDLE_MAGIC) + 4 : header_len]
    token = blob[header_len:]
    try:
        return _derive_fernet(passphrase, salt, iters).decrypt(token)
    except InvalidToken as exc:
        raise TeamSyncError("WRONG_PASSPHRASE", "加密口令错误或数据已损坏，请核对团队口令", 422) from exc


# ---------------------------------------------------------------------------
# Local sync state table & device identity
# ---------------------------------------------------------------------------


def _ensure_sync_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS profile_sync_state (
            profile_id     TEXT PRIMARY KEY,
            remote_rev     INTEGER NOT NULL DEFAULT 0,
            origin_os      TEXT NOT NULL DEFAULT '',
            last_synced_at TEXT,
            last_synced_by TEXT NOT NULL DEFAULT '',
            synced_hash    TEXT NOT NULL DEFAULT '',
            last_error     TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(profile_sync_state)").fetchall()}
    if "synced_hash" not in cols:
        conn.execute("ALTER TABLE profile_sync_state ADD COLUMN synced_hash TEXT NOT NULL DEFAULT ''")
    if "last_error" not in cols:
        conn.execute("ALTER TABLE profile_sync_state ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")


def _record_sync_error(profile_id: str, message: str) -> None:
    try:
        with db.session() as conn:
            _ensure_sync_table(conn)
            conn.execute(
                """
                INSERT INTO profile_sync_state(profile_id, remote_rev, origin_os, last_error)
                VALUES (?, 0, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET last_error=excluded.last_error
                """,
                (profile_id, host_platform.family, (message or "")[:400]),
            )
    except Exception:  # noqa: BLE001
        pass


def get_device_id() -> str:
    val = str(db.get_setting(_DEVICE_ID_KEY, "") or "").strip()
    if not val:
        val = f"dev_{uuid.uuid4().hex[:12]}"
        db.set_setting(_DEVICE_ID_KEY, val)
    return val


def default_member_name() -> str:
    host = (socket.gethostname() or platform.node() or "device").split(".")[0][:24]
    os_tag = {"macos": "Mac", "windows": "Win", "linux": "Linux"}.get(host_platform.family, host_platform.family)
    return f"{host}-{os_tag}"


def _default_raw_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "provider": "s3",  # s3 | webdav | local
        "member_name": default_member_name(),
        "prefix": "moltskin-team",
        # S3-compatible
        "s3_endpoint": "",
        "s3_bucket": "",
        "s3_region": "auto",
        "s3_access_key": "",
        "s3_secret_key_enc": "",
        "s3_path_style": True,
        # WebDAV
        "webdav_url": "",
        "webdav_user": "",
        "webdav_password_enc": "",
        # Shared folder
        "local_dir": "",
        # Team E2EE passphrase
        "passphrase_enc": "",
        # Automation toggles
        "auto_lock_pull": True,
        "auto_push_on_close": True,
        "warn_cross_os": True,
        "lease_ttl_sec": DEFAULT_LEASE_TTL,
    }


def _load_raw_config() -> dict[str, Any]:
    base = _default_raw_config()
    saved = db.get_setting(_SYNC_CFG_KEY, None)
    if isinstance(saved, dict):
        base.update(saved)
    return base


def _decrypt_optional(val: str) -> str:
    if not val:
        return ""
    try:
        return decrypt(val) or ""
    except Exception:  # noqa: BLE001
        return ""


def get_decrypted_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = _load_raw_config()
    cfg = {
        "enabled": bool(raw.get("enabled", False)),
        "provider": str(raw.get("provider") or "s3").strip().lower(),
        "member_name": str(raw.get("member_name") or "").strip() or default_member_name(),
        "prefix": str(raw.get("prefix") or "moltskin-team").strip(),
        "s3_endpoint": str(raw.get("s3_endpoint") or "").strip(),
        "s3_bucket": str(raw.get("s3_bucket") or "").strip(),
        "s3_region": str(raw.get("s3_region") or "auto").strip() or "auto",
        "s3_access_key": str(raw.get("s3_access_key") or "").strip(),
        "s3_secret_key": _decrypt_optional(str(raw.get("s3_secret_key_enc") or "")),
        "s3_path_style": bool(raw.get("s3_path_style", True)),
        "webdav_url": str(raw.get("webdav_url") or "").strip(),
        "webdav_user": str(raw.get("webdav_user") or "").strip(),
        "webdav_password": _decrypt_optional(str(raw.get("webdav_password_enc") or "")),
        "local_dir": str(raw.get("local_dir") or "").strip(),
        "passphrase": _decrypt_optional(str(raw.get("passphrase_enc") or "")),
        "auto_lock_pull": bool(raw.get("auto_lock_pull", True)),
        "auto_push_on_close": bool(raw.get("auto_push_on_close", True)),
        "warn_cross_os": bool(raw.get("warn_cross_os", True)),
        "lease_ttl_sec": max(30, min(600, int(raw.get("lease_ttl_sec") or DEFAULT_LEASE_TTL))),
    }
    if isinstance(overrides, dict):
        for k in (
            "enabled", "provider", "member_name", "prefix",
            "s3_endpoint", "s3_bucket", "s3_region", "s3_access_key", "s3_path_style",
            "webdav_url", "webdav_user", "local_dir",
            "auto_lock_pull", "auto_push_on_close", "warn_cross_os", "lease_ttl_sec",
        ):
            if k in overrides and overrides[k] is not None:
                cfg[k] = overrides[k]
        for secret_k in ("s3_secret_key", "webdav_password", "passphrase"):
            v = overrides.get(secret_k)
            if isinstance(v, str) and v.strip():
                cfg[secret_k] = v.strip()
    return cfg


def get_public_config() -> dict[str, Any]:
    cfg = get_decrypted_config()
    return {
        "enabled": cfg["enabled"],
        "provider": cfg["provider"],
        "member_name": cfg["member_name"],
        "device_id": get_device_id(),
        "current_os": host_platform.family,
        "prefix": cfg["prefix"],
        "s3_endpoint": cfg["s3_endpoint"],
        "s3_bucket": cfg["s3_bucket"],
        "s3_region": cfg["s3_region"],
        "s3_access_key": cfg["s3_access_key"],
        "has_s3_secret_key": bool(cfg["s3_secret_key"]),
        "s3_path_style": cfg["s3_path_style"],
        "webdav_url": cfg["webdav_url"],
        "webdav_user": cfg["webdav_user"],
        "has_webdav_password": bool(cfg["webdav_password"]),
        "local_dir": cfg["local_dir"],
        "has_passphrase": bool(cfg["passphrase"]),
        "auto_lock_pull": cfg["auto_lock_pull"],
        "auto_push_on_close": cfg["auto_push_on_close"],
        "warn_cross_os": cfg["warn_cross_os"],
        "lease_ttl_sec": cfg["lease_ttl_sec"],
    }


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    raw = _load_raw_config()
    if "provider" in updates and updates["provider"] is not None:
        prov = str(updates["provider"]).strip().lower()
        if prov not in ("s3", "webdav", "local"):
            raise TeamSyncError("INVALID_PROVIDER", "存储类型仅支持 s3、webdav 或 local", 422)
        raw["provider"] = prov
    for key in ("enabled", "s3_path_style", "auto_lock_pull", "auto_push_on_close", "warn_cross_os"):
        if key in updates and updates[key] is not None:
            raw[key] = bool(updates[key])
    for key in (
        "member_name", "prefix", "s3_endpoint", "s3_bucket", "s3_region", "s3_access_key",
        "webdav_url", "webdav_user", "local_dir",
    ):
        if key in updates and updates[key] is not None:
            raw[key] = str(updates[key]).strip()
    if "lease_ttl_sec" in updates and updates["lease_ttl_sec"] is not None:
        try:
            raw["lease_ttl_sec"] = max(30, min(600, int(updates["lease_ttl_sec"])))
        except (TypeError, ValueError) as exc:
            raise TeamSyncError("INVALID_TTL", "租约超时必须是整数秒数", 422) from exc

    for plain_k, enc_k in (
        ("s3_secret_key", "s3_secret_key_enc"),
        ("webdav_password", "webdav_password_enc"),
        ("passphrase", "passphrase_enc"),
    ):
        if updates.get(f"clear_{plain_k}"):
            raw[enc_k] = ""
        elif plain_k in updates and isinstance(updates[plain_k], str) and updates[plain_k].strip():
            val = updates[plain_k].strip()
            if plain_k == "passphrase" and len(val) < 4:
                raise TeamSyncError("INVALID_PASSPHRASE", "团队加密口令至少需要 4 位字符", 422)
            raw[enc_k] = encrypt(val) or ""

    if raw["enabled"]:
        if not _decrypt_optional(str(raw.get("passphrase_enc") or "")):
            raise TeamSyncError("MISSING_PASSPHRASE", "开启团队协作前请先设置团队加密口令（用于端到端加密）", 422)
        dec = {
            "provider": raw["provider"],
            "prefix": raw["prefix"],
            "s3_endpoint": raw["s3_endpoint"],
            "s3_bucket": raw["s3_bucket"],
            "s3_region": raw["s3_region"],
            "s3_access_key": raw["s3_access_key"],
            "s3_secret_key": _decrypt_optional(str(raw.get("s3_secret_key_enc") or "")),
            "s3_path_style": raw["s3_path_style"],
            "webdav_url": raw["webdav_url"],
            "webdav_user": raw["webdav_user"],
            "webdav_password": _decrypt_optional(str(raw.get("webdav_password_enc") or "")),
            "local_dir": raw["local_dir"],
        }
        try:
            with sync_storage.build_storage(dec):
                pass
        except sync_storage.SyncStorageError as exc:
            raise TeamSyncError("INVALID_STORAGE_CONFIG", str(exc), 422) from exc

    db.set_setting(_SYNC_CFG_KEY, raw)
    db.log("sync.config_update", None, {"enabled": raw["enabled"], "provider": raw["provider"]})
    return get_public_config()


def test_storage_connection(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = get_decrypted_config(overrides)
    try:
        with sync_storage.build_storage(cfg) as storage:
            t0 = time.monotonic()
            storage.test_connection()
            latency_ms = int((time.monotonic() - t0) * 1000)
    except sync_storage.SyncStorageError as exc:
        raise TeamSyncError("STORAGE_CONNECT_FAILED", str(exc), 502) from exc
    return {"ok": True, "provider": cfg["provider"], "latency_ms": latency_ms}


# ---------------------------------------------------------------------------
# Team Invite Code (share connection settings E2EE-encrypted with teammates)
# ---------------------------------------------------------------------------


def export_invite_code() -> dict[str, Any]:
    cfg = get_decrypted_config()
    passphrase = cfg["passphrase"]
    if not passphrase:
        raise TeamSyncError("MISSING_PASSPHRASE", "请先设置团队加密口令再生成邀请配置码", 422)
    try:
        with sync_storage.build_storage(cfg):
            pass
    except sync_storage.SyncStorageError as exc:
        raise TeamSyncError("INVALID_STORAGE_CONFIG", str(exc), 422) from exc

    payload = {
        "v": 1,
        "provider": cfg["provider"],
        "prefix": cfg["prefix"],
        "s3_endpoint": cfg["s3_endpoint"],
        "s3_bucket": cfg["s3_bucket"],
        "s3_region": cfg["s3_region"],
        "s3_access_key": cfg["s3_access_key"],
        "s3_secret_key": cfg["s3_secret_key"],
        "s3_path_style": cfg["s3_path_style"],
        "webdav_url": cfg["webdav_url"],
        "webdav_user": cfg["webdav_user"],
        "webdav_password": cfg["webdav_password"],
        "local_dir": cfg["local_dir"],
        "auto_lock_pull": cfg["auto_lock_pull"],
        "auto_push_on_close": cfg["auto_push_on_close"],
        "warn_cross_os": cfg["warn_cross_os"],
        "lease_ttl_sec": cfg["lease_ttl_sec"],
    }
    sealed = encrypt_envelope(json.dumps(payload, ensure_ascii=False).encode("utf-8"), passphrase)
    code = INVITE_PREFIX + base64.urlsafe_b64encode(sealed).decode("ascii")
    return {"invite_code": code, "provider": cfg["provider"]}


def import_invite_code(invite_code: str, passphrase: str, member_name: str = "") -> dict[str, Any]:
    text = (invite_code or "").strip()
    if not text.startswith(INVITE_PREFIX):
        raise TeamSyncError("INVALID_INVITE", "邀请配置码格式无效（应以 mskin-team-v1: 开头）", 422)
    try:
        sealed = base64.urlsafe_b64decode(text[len(INVITE_PREFIX) :].encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise TeamSyncError("INVALID_INVITE", "邀请配置码编码损坏", 422) from exc
    raw_bytes = decrypt_envelope(sealed, passphrase)
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TeamSyncError("INVALID_INVITE", "邀请配置内容损坏", 422) from exc
    if not isinstance(payload, dict) or payload.get("provider") not in ("s3", "webdav", "local"):
        raise TeamSyncError("INVALID_INVITE", "邀请配置缺少有效的存储配置", 422)

    updates = {
        **payload,
        "enabled": True,
        "passphrase": passphrase,
        "member_name": (member_name or "").strip() or default_member_name(),
    }
    return save_config(updates)


# ---------------------------------------------------------------------------
# Single-profile manifest, deterministic content hash, and atomic state I/O
# ---------------------------------------------------------------------------


def _build_profile_manifest(profile_id: str, *, revision: int = 1, updated_by: str = "") -> tuple[dict[str, Any], Path]:
    with db.session() as conn:
        _ensure_sync_table(conn)
        row = conn.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if row is None:
            raise TeamSyncError("PROFILE_NOT_FOUND", "环境不存在", 404)
        if row["status"] == "running":
            raise TeamSyncError("PROFILE_RUNNING", "请先关闭该窗口再导出或推送同步", 409)

        sync_row = conn.execute("SELECT * FROM profile_sync_state WHERE profile_id=?", (profile_id,)).fetchone()
        origin_os = (sync_row["origin_os"] if sync_row and sync_row["origin_os"] else "") or host_platform.family

        group_name = ""
        if row["group_id"]:
            g = conn.execute("SELECT name FROM groups WHERE id=?", (row["group_id"],)).fetchone()
            if g:
                group_name = str(g["name"] or "")

        mod_row = conn.execute("SELECT module FROM profile_modules WHERE profile_id=?", (profile_id,)).fetchone()
        modules_str = str(mod_row["module"] or "") if mod_row else ""

        proxy_obj: dict[str, Any] | None = None
        if row["proxy_id"]:
            px = conn.execute("SELECT * FROM proxies WHERE id=?", (row["proxy_id"],)).fetchone()
            if px:
                proxy_obj = {
                    "name": px["name"],
                    "protocol": px["protocol"],
                    "host": px["host"],
                    "port": int(px["port"]),
                    "username": px["username"] or "",
                    "password": _decrypt_optional(str(px["password"] or "")),
                    "country": px["country"] or "",
                    "timezone": px["timezone"] or "",
                }

        profile_fields: dict[str, Any] = {}
        row_keys = set(row.keys())
        for k in _PROFILE_SYNC_FIELDS:
            if k in row_keys:
                profile_fields[k] = row[k]
        profile_fields["account_password"] = _decrypt_optional(str(row["account_password"] or ""))
        profile_fields["totp_secret"] = _decrypt_optional(str(row["totp_secret"] or ""))

        manifest = {
            "bundle_version": 1,
            "profile_id": profile_id,
            "revision": revision,
            "origin_os": origin_os,
            "updated_by": updated_by or default_member_name(),
            "updated_at": db.now(),
            "group_name": group_name,
            "modules": modules_str,
            "proxy": proxy_obj,
            "profile": profile_fields,
        }
        return manifest, Path(row["user_data_dir"])


def _pack_profile_state_zip(user_data_dir: Path) -> tuple[bytes, str]:
    """Pack portable cookies + lean Chromium state files and return (zip_bytes, deterministic_content_hash)."""
    buf = io.BytesIO()
    digest = hashlib.sha256()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        cookies_list: list[dict[str, Any]] = []
        if user_data_dir.is_dir():
            try:
                cookies_list = cookie_store.read_cookies(user_data_dir, engine="chromium")
            except Exception:  # noqa: BLE001
                cookies_list = []
        cookies_bytes = json.dumps(cookies_list, ensure_ascii=False, sort_keys=True).encode("utf-8")
        zf.writestr("cookies.json", cookies_bytes)
        digest.update(b"cookies:")
        digest.update(cookies_bytes)

        if user_data_dir.is_dir():
            entries = sorted(backup._iter_chromium_state_files(user_data_dir), key=lambda pair: pair[1])
            for src_path, rel_posix in entries:
                low = rel_posix.lower()
                if low.endswith(("/cookies", "/cookies-journal", "/cookies-wal", "/cookies-shm")):
                    continue
                if low.endswith(cookie_store.CHROMIUM_PORTABLE_FILENAME.lower()):
                    continue
                try:
                    file_bytes = src_path.read_bytes()
                    zf.writestr(f"state/{rel_posix}", file_bytes)
                    digest.update(rel_posix.encode("utf-8"))
                    digest.update(hashlib.sha256(file_bytes).digest())
                except OSError:
                    continue
    return buf.getvalue(), digest.hexdigest()


def _compute_content_hash(manifest: dict[str, Any], state_hash: str) -> str:
    """Deterministic digest of a profile's config + credentials + proxy + state for 3-way sync."""
    stable = {
        "group_name": manifest.get("group_name") or "",
        "modules": manifest.get("modules") or "",
        "proxy": manifest.get("proxy"),
        "profile": manifest.get("profile"),
        "state_hash": state_hash,
    }
    raw = json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _current_local_hash(profile_id: str) -> str:
    manifest, user_data_dir = _build_profile_manifest(profile_id)
    _, state_hash = _pack_profile_state_zip(user_data_dir)
    return _compute_content_hash(manifest, state_hash)


def _apply_profile_state_zip(user_data_dir: Path, state_zip_bytes: bytes) -> tuple[int, str]:
    """Atomically extract lean state files and materialize portable cookies; returns (cookies_applied, state_hash)."""
    if not state_zip_bytes:
        return 0, hashlib.sha256(b"cookies:[]").hexdigest()
    try:
        zf = zipfile.ZipFile(io.BytesIO(state_zip_bytes))
    except zipfile.BadZipFile as exc:
        raise TeamSyncError("INVALID_STATE_ARCHIVE", "同步状态压缩包损坏", 422) from exc

    cookies_applied = 0
    digest = hashlib.sha256()
    with zf:
        infos = sorted(zf.infolist(), key=lambda i: i.filename)
        total_size = sum(max(0, info.file_size) for info in infos)
        if total_size > MAX_STATE_UNCOMPRESSED_BYTES:
            raise TeamSyncError("STATE_TOO_LARGE", "同步状态解压体积超过安全上限（250 MB）", 422)
        user_data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved_root = user_data_dir.resolve()

        # First handle cookies.json deterministically
        if "cookies.json" in zf.namelist():
            try:
                raw_c = zf.read("cookies.json")
                items = json.loads(raw_c.decode("utf-8"))
                norm_bytes = json.dumps(items if isinstance(items, list) else [], ensure_ascii=False, sort_keys=True).encode("utf-8")
                digest.update(b"cookies:")
                digest.update(norm_bytes)
                if isinstance(items, list) and items:
                    res = cookie_store.write_cookies(user_data_dir, items, mode="replace", engine="chromium")
                    cookies_applied = int(res.get("applied") or 0)
            except Exception:  # noqa: BLE001
                digest.update(b"cookies:[]")
        else:
            digest.update(b"cookies:[]")

        # Atomically replace each allowed state file
        for info in infos:
            name = info.filename
            if info.is_dir() or not name.startswith("state/"):
                continue
            rel = name[len("state/") :]
            if not backup._is_allowed_chromium_restore_rel(rel):
                continue
            if ".." in Path(rel).parts or Path(rel).is_absolute():
                continue
            target = (user_data_dir / rel).resolve()
            try:
                target.relative_to(resolved_root)
            except ValueError:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(info)
            tmp = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
            digest.update(rel.encode("utf-8"))
            digest.update(hashlib.sha256(data).digest())
    return cookies_applied, digest.hexdigest()


def _upsert_single_profile_vault(
    conn,
    profile_id: str,
    title: str,
    platform_name: str,
    username: str,
    enc_password: str,
    enc_totp: str,
    notes: str,
    ts: str,
) -> None:
    """Keep Vault entry for this single profile up to date without touching other profiles."""
    if not (username or enc_password or enc_totp):
        return
    secret_vault._ensure_table(conn)
    existing = conn.execute(
        "SELECT id FROM vault_items WHERE profile_id=? ORDER BY updated_at DESC LIMIT 1",
        (profile_id,),
    ).fetchone()
    if existing is not None:
        conn.execute(
            """
            UPDATE vault_items
            SET title=?, platform=?, username=?, password_enc=?, totp_secret_enc=?, notes=?, updated_at=?
            WHERE id=?
            """,
            (title, platform_name, username, enc_password, enc_totp, notes, ts, existing["id"]),
        )
    else:
        conn.execute(
            """
            INSERT INTO vault_items
                (id, title, platform, site_url, username, password_enc, totp_secret_enc,
                 profile_id, notes, created_at, updated_at)
            VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"vt_{uuid.uuid4().hex[:12]}",
                title,
                platform_name,
                username,
                enc_password,
                enc_totp,
                profile_id,
                notes,
                ts,
                ts,
            ),
        )


def _upsert_profile_from_manifest(
    manifest: dict[str, Any],
    state_zip_bytes: bytes | None,
    *,
    mode: str = "auto",
    allow_cross_os: bool = False,
) -> dict[str, Any]:
    if not isinstance(manifest, dict) or not isinstance(manifest.get("profile"), dict):
        raise TeamSyncError("INVALID_MANIFEST", "环境配置清单格式无效", 422)

    origin_os = str(manifest.get("origin_os") or "").strip().lower()
    current_os = host_platform.family
    cross_os = bool(origin_os and origin_os != current_os)
    if cross_os and not allow_cross_os:
        raise TeamSyncError(
            "CROSS_OS_MISMATCH",
            f"该环境原始系统为 {origin_os}，当前设备为 {current_os}，跨系统打开可能导致字体与渲染指纹差异。确认继续吗？",
            409,
            {"origin_os": origin_os, "current_os": current_os, "profile_name": manifest["profile"].get("name", "")},
        )

    pfields = manifest["profile"]
    if error := chromium_presets.compatibility_error(
        str(pfields.get("chromium_platform") or ""),
        str(pfields.get("chromium_webgl") or ""),
        hardware_concurrency=int(pfields.get("chromium_hardware_concurrency") or 0),
        user_agent=str(pfields.get("chromium_user_agent") or ""),
    ):
        raise TeamSyncError("INCOMPATIBLE_PRESET", error, 422)
    orig_id = str(manifest.get("profile_id") or "").strip()
    ts = db.now()

    with db.session() as conn:
        _ensure_sync_table(conn)
        existing = conn.execute("SELECT * FROM profiles WHERE id=?", (orig_id,)).fetchone() if orig_id else None
        if existing is not None and mode != "new":
            if existing["status"] == "running":
                raise TeamSyncError("PROFILE_RUNNING", f"本地窗口「{existing['name']}」正在运行，请先关闭后再同步", 409)
            target_id = existing["id"]
            is_update = True
        else:
            target_id = orig_id if (orig_id and existing is None and mode != "new") else f"pf_{uuid.uuid4().hex[:12]}"
            is_update = False

        group_id: str | None = None
        gname = str(manifest.get("group_name") or "").strip()
        if gname:
            g_row = conn.execute("SELECT id FROM groups WHERE lower(name)=lower(?)", (gname,)).fetchone()
            if g_row:
                group_id = g_row["id"]
            else:
                group_id = f"gp_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "INSERT INTO groups(id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (group_id, gname, ts, ts),
                )

        proxy_id: str | None = None
        px = manifest.get("proxy")
        if isinstance(px, dict) and px.get("host") and px.get("port"):
            proto = str(px.get("protocol") or "http").lower()
            host = str(px["host"]).strip()
            port = int(px["port"])
            puser = str(px.get("username") or "").strip()
            ppass = str(px.get("password") or "")
            px_row = conn.execute(
                "SELECT id FROM proxies WHERE lower(protocol)=? AND lower(host)=? AND port=? AND COALESCE(username,'')=?",
                (proto, host.lower(), port, puser),
            ).fetchone()
            if px_row:
                proxy_id = px_row["id"]
                if ppass:
                    conn.execute(
                        "UPDATE proxies SET password=?, updated_at=? WHERE id=?",
                        (encrypt(ppass), ts, proxy_id),
                    )
            else:
                proxy_id = f"px_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "INSERT INTO proxies(id, name, protocol, host, port, username, password, country, timezone, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        proxy_id,
                        str(px.get("name") or f"{host}:{port}"),
                        proto,
                        host,
                        port,
                        puser or None,
                        encrypt(ppass) if ppass else None,
                        str(px.get("country") or "") or None,
                        str(px.get("timezone") or "") or None,
                        ts,
                        ts,
                    ),
                )

        enc_acc_pwd = encrypt(str(pfields.get("account_password") or "")) or "" if pfields.get("account_password") else ""
        enc_totp = encrypt(str(pfields.get("totp_secret") or "")) or "" if pfields.get("totp_secret") else ""
        desired_name = str(pfields.get("name") or "同步窗口").strip()[:120] or "同步窗口"

        user_data_dir = Path(existing["user_data_dir"]) if is_update else (config.PROFILES_DIR / target_id)
        user_data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        if is_update:
            final_name = existing["name"] if existing["name"] == desired_name else db.available_profile_name(conn, desired_name)
            conn.execute(
                """
                UPDATE profiles SET
                    name=?, group_id=?, proxy_id=?, tags=?, remark=?,
                    chromium_version=?, chromium_user_agent=?, preview_platform=?, preview_platform_version=?,
                    preview_architecture=?, local_fonts=?, media_capture=?, geolocation=?,
                    geolocation_latitude=?, geolocation_longitude=?, geolocation_accuracy=?,
                    webrtc_policy=?, hardware_reporting=?, canvas_readback=?, webgl_debug_info=?,
                    chromium_js_heap_mb=?, chromium_mute_audio=?, chromium_renderer_limit=?,
                    chromium_hardware_concurrency=?, chromium_device_memory=?,
                    browser_language=?, browser_timezone=?, locale_auto=?, browser_window_size=?,
                    chromium_screen=?, chromium_platform=?, chromium_webgl=?,
                    chromium_canvas_noise=?, chromium_audio_noise=?,
                    startup_page=?, startup_urls=?, block_images=?,
                    social_platform=?, account_username=?, account_password=?, totp_secret=?,
                    sms_phone=?, badge_text=?, badge_color=?, store_guard_enabled=?, updated_at=?
                WHERE id=?
                """,
                (
                    final_name, group_id, proxy_id,
                    pfields.get("tags", "[]"), pfields.get("remark", ""),
                    pfields.get("chromium_version", ""), pfields.get("chromium_user_agent", ""),
                    pfields.get("preview_platform", ""), pfields.get("preview_platform_version", ""),
                    pfields.get("preview_architecture", ""),
                    pfields.get("local_fonts", "standard"), pfields.get("media_capture", "standard"),
                    pfields.get("geolocation", "standard"),
                    pfields.get("geolocation_latitude"), pfields.get("geolocation_longitude"),
                    float(pfields.get("geolocation_accuracy") or 0),
                    pfields.get("webrtc_policy", "standard"), pfields.get("hardware_reporting", "standard"),
                    pfields.get("canvas_readback", "standard"), pfields.get("webgl_debug_info", "standard"),
                    int(pfields.get("chromium_js_heap_mb") or 0), int(pfields.get("chromium_mute_audio") or 0),
                    int(pfields.get("chromium_renderer_limit") or 0),
                    int(pfields.get("chromium_hardware_concurrency") or 0), int(pfields.get("chromium_device_memory") or 0),
                    pfields.get("browser_language", ""), pfields.get("browser_timezone", ""),
                    int(pfields.get("locale_auto", 1)), pfields.get("browser_window_size", ""),
                    pfields.get("chromium_screen", ""), pfields.get("chromium_platform", ""),
                    pfields.get("chromium_webgl", ""),
                    int(pfields.get("chromium_canvas_noise") or 0), int(pfields.get("chromium_audio_noise") or 0),
                    pfields.get("startup_page", "default"), pfields.get("startup_urls", "[]"),
                    int(pfields.get("block_images") or 0),
                    pfields.get("social_platform", ""), pfields.get("account_username", ""),
                    enc_acc_pwd, enc_totp, pfields.get("sms_phone", ""),
                    pfields.get("badge_text", ""), pfields.get("badge_color", ""),
                    int(pfields.get("store_guard_enabled") or 0), ts, target_id,
                ),
            )
        else:
            limit = int(db.get_setting("profile_limit", 200) or 0)
            if limit > 0 and conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] >= limit:
                raise TeamSyncError("PROFILE_LIMIT", f"本地环境数量已达上限（{limit}），可在设置中调高", 409)
            final_name = db.available_profile_name(conn, desired_name)
            conn.execute(
                """
                INSERT INTO profiles(
                    id, name, group_id, proxy_id, tags, remark, os, fingerprint, user_data_dir,
                    headless, status, created_at, updated_at, engine,
                    chromium_version, chromium_user_agent, preview_platform, preview_platform_version,
                    preview_architecture, local_fonts, media_capture, geolocation,
                    geolocation_latitude, geolocation_longitude, geolocation_accuracy,
                    webrtc_policy, hardware_reporting, canvas_readback, webgl_debug_info,
                    chromium_js_heap_mb, chromium_mute_audio, chromium_renderer_limit,
                    chromium_hardware_concurrency, chromium_device_memory,
                    browser_language, browser_timezone, locale_auto, browser_window_size,
                    chromium_screen, chromium_platform, chromium_webgl,
                    chromium_canvas_noise, chromium_audio_noise,
                    startup_page, startup_urls, block_images,
                    social_platform, account_username, account_password, totp_secret,
                    sms_phone, badge_text, badge_color, store_guard_enabled
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, 'native', '{}', ?, 0, 'ready', ?, ?, 'chromium',
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    target_id, final_name, group_id, proxy_id,
                    pfields.get("tags", "[]"), pfields.get("remark", ""), str(user_data_dir), ts, ts,
                    pfields.get("chromium_version", ""), pfields.get("chromium_user_agent", ""),
                    pfields.get("preview_platform", ""), pfields.get("preview_platform_version", ""),
                    pfields.get("preview_architecture", ""),
                    pfields.get("local_fonts", "standard"), pfields.get("media_capture", "standard"),
                    pfields.get("geolocation", "standard"),
                    pfields.get("geolocation_latitude"), pfields.get("geolocation_longitude"),
                    float(pfields.get("geolocation_accuracy") or 0),
                    pfields.get("webrtc_policy", "standard"), pfields.get("hardware_reporting", "standard"),
                    pfields.get("canvas_readback", "standard"), pfields.get("webgl_debug_info", "standard"),
                    int(pfields.get("chromium_js_heap_mb") or 0), int(pfields.get("chromium_mute_audio") or 0),
                    int(pfields.get("chromium_renderer_limit") or 0),
                    int(pfields.get("chromium_hardware_concurrency") or 0), int(pfields.get("chromium_device_memory") or 0),
                    pfields.get("browser_language", ""), pfields.get("browser_timezone", ""),
                    int(pfields.get("locale_auto", 1)), pfields.get("browser_window_size", ""),
                    pfields.get("chromium_screen", ""), pfields.get("chromium_platform", ""),
                    pfields.get("chromium_webgl", ""),
                    int(pfields.get("chromium_canvas_noise") or 0), int(pfields.get("chromium_audio_noise") or 0),
                    pfields.get("startup_page", "default"), pfields.get("startup_urls", "[]"),
                    int(pfields.get("block_images") or 0),
                    pfields.get("social_platform", ""), pfields.get("account_username", ""),
                    enc_acc_pwd, enc_totp, pfields.get("sms_phone", ""),
                    pfields.get("badge_text", ""), pfields.get("badge_color", ""),
                    int(pfields.get("store_guard_enabled") or 0),
                ),
            )

        modules_str = str(manifest.get("modules") or "").strip()
        if modules_str:
            try:
                clean_mods = db.format_profile_modules(modules_str)
                conn.execute(
                    "INSERT INTO profile_modules(profile_id, module) VALUES (?, ?) "
                    "ON CONFLICT(profile_id) DO UPDATE SET module=excluded.module",
                    (target_id, clean_mods),
                )
            except ValueError:
                pass

        _upsert_single_profile_vault(
            conn,
            target_id,
            final_name,
            str(pfields.get("social_platform") or ""),
            str(pfields.get("account_username") or ""),
            enc_acc_pwd,
            enc_totp,
            str(pfields.get("remark") or ""),
            ts,
        )

    cookies_applied, state_hash = _apply_profile_state_zip(user_data_dir, state_zip_bytes) if state_zip_bytes else (0, "")
    # Recompute canonical post-apply hash so local matches remote cleanly for 3-way sync
    try:
        synced_hash = _current_local_hash(target_id)
    except Exception:  # noqa: BLE001
        synced_hash = _compute_content_hash(manifest, state_hash)

    with db.session() as conn:
        _ensure_sync_table(conn)
        rev = int(manifest.get("revision") or 1)
        conn.execute(
            """
            INSERT INTO profile_sync_state(profile_id, remote_rev, origin_os, last_synced_at, last_synced_by, synced_hash, last_error)
            VALUES (?, ?, ?, ?, ?, ?, '')
            ON CONFLICT(profile_id) DO UPDATE SET
                remote_rev=excluded.remote_rev,
                origin_os=excluded.origin_os,
                last_synced_at=excluded.last_synced_at,
                last_synced_by=excluded.last_synced_by,
                synced_hash=excluded.synced_hash,
                last_error=''
            """,
            (target_id, rev, origin_os or current_os, ts, str(manifest.get("updated_by") or ""), synced_hash),
        )

    return {
        "profile_id": target_id,
        "name": final_name,
        "updated": is_update,
        "revision": int(manifest.get("revision") or 1),
        "origin_os": origin_os or current_os,
        "cross_os": cross_os,
        "cookies_applied": cookies_applied,
        "proxy_bound": bool(proxy_id),
    }


def export_profile_bundle(profile_id: str, passphrase: str, *, include_state: bool = True) -> tuple[bytes, str]:
    """Export a single profile + bound proxy + credentials + portable cookies into an E2EE .mskin file."""
    with _profile_guard(profile_id):
        cfg = get_decrypted_config()
        manifest, user_data_dir = _build_profile_manifest(profile_id, revision=1, updated_by=cfg["member_name"])
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
            if include_state:
                state_zip, _ = _pack_profile_state_zip(user_data_dir)
                zf.writestr("state.zip", state_zip)
        sealed = encrypt_envelope(outer.getvalue(), passphrase)
        safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in manifest["profile"]["name"])[:60] or profile_id
        db.log("sync.bundle_export", profile_id, {"include_state": include_state})
        return sealed, f"{safe_name}.mskin"


def import_profile_bundle(
    raw_bytes: bytes,
    passphrase: str,
    *,
    mode: str = "new",
    allow_cross_os: bool = False,
) -> dict[str, Any]:
    if len(raw_bytes) > MAX_BUNDLE_BYTES:
        raise TeamSyncError("BUNDLE_TOO_LARGE", "迁移包体积超过 100 MB 上限", 413)
    inner_bytes = decrypt_envelope(raw_bytes, passphrase)
    try:
        zf = zipfile.ZipFile(io.BytesIO(inner_bytes))
    except zipfile.BadZipFile as exc:
        raise TeamSyncError("INVALID_BUNDLE", "迁移包内部压缩结构损坏", 422) from exc

    with zf:
        if "manifest.json" not in zf.namelist():
            raise TeamSyncError("INVALID_BUNDLE", "迁移包缺少 manifest.json", 422)
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        state_zip = zf.read("state.zip") if "state.zip" in zf.namelist() else None

    result = _upsert_profile_from_manifest(manifest, state_zip, mode=mode, allow_cross_os=allow_cross_os)
    db.log("sync.bundle_import", result["profile_id"], {"cookies_applied": result["cookies_applied"], "cross_os": result["cross_os"]})
    return result


# ---------------------------------------------------------------------------
# Cloud Team Sync & Token-Guarded Lease Locks
# ---------------------------------------------------------------------------


def _require_enabled_config() -> dict[str, Any]:
    cfg = get_decrypted_config()
    if not cfg["enabled"]:
        raise TeamSyncError("SYNC_DISABLED", "团队协作同步尚未开启，请先在「设置 → 团队协作」中配置并启用", 400)
    if not cfg["passphrase"]:
        raise TeamSyncError("MISSING_PASSPHRASE", "团队加密口令未配置", 422)
    return cfg


def _open_storage(cfg: dict[str, Any]) -> sync_storage.SyncStorageBackend:
    try:
        return sync_storage.build_storage(cfg)
    except sync_storage.SyncStorageError as exc:
        raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        parsed = dt.datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return 0.0


def _lock_key(profile_id: str) -> str:
    return f"locks/{profile_id}.lock"


def _manifest_key(profile_id: str) -> str:
    return f"profiles/{profile_id}/manifest.enc"


def _state_key(profile_id: str) -> str:
    return f"profiles/{profile_id}/state.enc"


def _inspect_lock_blob(raw: bytes | None, my_device: str, default_ttl: int) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    hb_ts = _parse_iso_ts(obj.get("heartbeat_at") or obj.get("acquired_at"))
    ttl = max(30, int(obj.get("lease_ttl") or default_ttl))
    age_sec = max(0, int(time.time() - hb_ts)) if hb_ts > 0 else ttl + 1
    active = age_sec < ttl
    held_by_me = str(obj.get("device_id") or "") == my_device
    return {
        "profile_id": str(obj.get("profile_id") or ""),
        "holder": str(obj.get("holder") or "未知成员"),
        "device_id": str(obj.get("device_id") or ""),
        "lock_token": str(obj.get("lock_token") or ""),
        "host_os": str(obj.get("host_os") or ""),
        "acquired_at": str(obj.get("acquired_at") or ""),
        "heartbeat_at": str(obj.get("heartbeat_at") or ""),
        "lease_ttl": ttl,
        "age_sec": age_sec,
        "active": active,
        "held_by_me": held_by_me,
    }


def list_locks(storage: sync_storage.SyncStorageBackend | None = None, cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    own_storage = False
    if cfg is None:
        cfg = _require_enabled_config()
    if storage is None:
        storage = _open_storage(cfg)
        own_storage = True
    my_device = get_device_id()
    try:
        try:
            keys = [k for k in storage.list_keys("locks") if k.endswith(".lock")]
        except sync_storage.SyncStorageError as exc:
            raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc

        if not keys:
            return {}

        def _fetch(k: str) -> dict[str, Any] | None:
            try:
                return _inspect_lock_blob(storage.get_bytes(k), my_device, cfg["lease_ttl_sec"])
            except sync_storage.SyncStorageError:
                return None

        out: dict[str, dict[str, Any]] = {}
        workers = min(4, len(keys))
        if workers <= 1:
            infos = [_fetch(k) for k in keys]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                infos = list(pool.map(_fetch, keys))
        for info in infos:
            if info and info["profile_id"] and info["active"]:
                out[info["profile_id"]] = info
        return out
    finally:
        if own_storage:
            storage.close()


def _start_heartbeat(profile_id: str, lock_token: str, acquired_at: str) -> None:
    stop_ev = threading.Event()
    with _heartbeat_lock:
        old = _heartbeat_stops.pop(profile_id, None)
        if old:
            old.set()
        _heartbeat_stops[profile_id] = stop_ev
        _active_lock_tokens[profile_id] = lock_token

    def _loop() -> None:
        while not stop_ev.wait(HEARTBEAT_INTERVAL):
            with _heartbeat_lock:
                if _active_lock_tokens.get(profile_id) != lock_token:
                    break
            try:
                cfg = get_decrypted_config()
                if not cfg["enabled"]:
                    break
                with sync_storage.build_storage(cfg) as storage:
                    payload = {
                        "profile_id": profile_id,
                        "holder": cfg["member_name"],
                        "device_id": get_device_id(),
                        "lock_token": lock_token,
                        "host_os": host_platform.family,
                        "acquired_at": acquired_at,
                        "heartbeat_at": db.now(),
                        "lease_ttl": cfg["lease_ttl_sec"],
                    }
                    storage.put_bytes(
                        _lock_key(profile_id),
                        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                        content_type="application/json",
                    )
            except Exception:  # noqa: BLE001
                continue

    threading.Thread(target=_loop, name=f"moltskin-sync-hb-{profile_id[:8]}", daemon=True).start()


def _stop_heartbeat(profile_id: str, expected_token: str | None = None) -> str | None:
    with _heartbeat_lock:
        cur_tok = _active_lock_tokens.get(profile_id)
        if expected_token and cur_tok and cur_tok != expected_token:
            return cur_tok
        ev = _heartbeat_stops.pop(profile_id, None)
        if ev:
            ev.set()
        return _active_lock_tokens.pop(profile_id, None)


def acquire_lock(profile_id: str, *, force: bool = False) -> dict[str, Any]:
    with _profile_guard(profile_id):
        cfg = _require_enabled_config()
        my_device = get_device_id()
        with _open_storage(cfg) as storage:
            try:
                existing_raw = storage.get_bytes(_lock_key(profile_id))
            except sync_storage.SyncStorageError as exc:
                raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc

            info = _inspect_lock_blob(existing_raw, my_device, cfg["lease_ttl_sec"])
            if info and info["active"] and not info["held_by_me"] and not force:
                raise TeamSyncError(
                    "TEAM_PROFILE_LOCKED",
                    f"该窗口正由「{info['holder']}」使用中（{info['age_sec']} 秒前活跃），请等待对方关闭后再打开。",
                    409,
                    {"lock": info},
                )

            now_iso = db.now()
            lock_token = uuid.uuid4().hex
            lock_doc = {
                "profile_id": profile_id,
                "holder": cfg["member_name"],
                "device_id": my_device,
                "lock_token": lock_token,
                "host_os": host_platform.family,
                "acquired_at": now_iso,
                "heartbeat_at": now_iso,
                "lease_ttl": cfg["lease_ttl_sec"],
            }
            try:
                storage.put_bytes(
                    _lock_key(profile_id),
                    json.dumps(lock_doc, ensure_ascii=False).encode("utf-8"),
                    content_type="application/json",
                )
            except sync_storage.SyncStorageError as exc:
                raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc
        _start_heartbeat(profile_id, lock_token, now_iso)
        return lock_doc


def release_lock(profile_id: str, *, force: bool = False, expected_token: str | None = None) -> dict[str, Any]:
    with _profile_guard(profile_id):
        if expected_token:
            with _heartbeat_lock:
                cur_tok = _active_lock_tokens.get(profile_id)
                if cur_tok and cur_tok != expected_token and not force:
                    return {"released": False, "reason": "superseded_by_new_session"}
        _stop_heartbeat(profile_id, expected_token=None if force else expected_token)
        cfg = _require_enabled_config()
        my_device = get_device_id()
        with _open_storage(cfg) as storage:
            try:
                existing_raw = storage.get_bytes(_lock_key(profile_id))
                info = _inspect_lock_blob(existing_raw, my_device, cfg["lease_ttl_sec"])
                if info and info["active"] and not force:
                    if not info["held_by_me"]:
                        return {"released": False, "reason": "held_by_other", "holder": info["holder"]}
                    if expected_token and info["lock_token"] and info["lock_token"] != expected_token:
                        return {"released": False, "reason": "token_mismatch"}
                storage.delete(_lock_key(profile_id))
            except sync_storage.SyncStorageError as exc:
                raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc
        db.log("sync.unlock", profile_id, {"force": force})
        return {"released": True, "profile_id": profile_id}


def release_all_my_locks() -> int:
    """Release every active cloud lease lock held by this process (called on graceful app quit)."""
    with _heartbeat_lock:
        held = list(_active_lock_tokens.items())
    if not held:
        return 0
    released = 0
    for pid, tok in held:
        try:
            res = release_lock(pid, force=False, expected_token=tok)
            if res.get("released"):
                released += 1
        except Exception:  # noqa: BLE001
            _stop_heartbeat(pid)
    return released


def _read_remote_manifest(
    storage: sync_storage.SyncStorageBackend,
    passphrase: str,
    profile_id: str,
) -> dict[str, Any] | None:
    raw = storage.get_bytes(_manifest_key(profile_id))
    if raw is None:
        return None
    plain = decrypt_envelope(raw, passphrase)
    obj = json.loads(plain.decode("utf-8"))
    return obj if isinstance(obj, dict) else None


def _push_profile_with_storage(
    storage: sync_storage.SyncStorageBackend,
    cfg: dict[str, Any],
    profile_id: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    my_device = get_device_id()
    lock_info = _inspect_lock_blob(storage.get_bytes(_lock_key(profile_id)), my_device, cfg["lease_ttl_sec"])
    if lock_info and lock_info["active"] and not lock_info["held_by_me"] and not force:
        raise TeamSyncError("TEAM_PROFILE_LOCKED", f"「{lock_info['holder']}」正在使用此窗口，暂无法覆盖推送", 409)

    with db.session() as conn:
        _ensure_sync_table(conn)
        srow = conn.execute("SELECT remote_rev FROM profile_sync_state WHERE profile_id=?", (profile_id,)).fetchone()
        local_known_rev = int(srow["remote_rev"]) if srow else 0

    remote_manifest = _read_remote_manifest(storage, cfg["passphrase"], profile_id)
    remote_rev = int(remote_manifest.get("revision") or 0) if remote_manifest else 0
    if remote_rev > local_known_rev and not force:
        msg = (
            f"云端版本（v{remote_rev}，由 {remote_manifest.get('updated_by', '成员')} 更新）"
            f"比本地记录（v{local_known_rev}）更新，请先拉取或选择强制覆盖"
        )
        _record_sync_error(profile_id, msg)
        raise TeamSyncError("SYNC_CONFLICT", msg, 409, {"remote_rev": remote_rev, "local_rev": local_known_rev})

    new_rev = max(remote_rev, local_known_rev) + 1
    manifest, user_data_dir = _build_profile_manifest(profile_id, revision=new_rev, updated_by=cfg["member_name"])
    state_zip, state_hash = _pack_profile_state_zip(user_data_dir)
    content_hash = _compute_content_hash(manifest, state_hash)

    enc_manifest = encrypt_envelope(json.dumps(manifest, ensure_ascii=False).encode("utf-8"), cfg["passphrase"])
    enc_state = encrypt_envelope(state_zip, cfg["passphrase"])

    try:
        storage.put_bytes(_state_key(profile_id), enc_state)
        storage.put_bytes(_manifest_key(profile_id), enc_manifest)
    except sync_storage.SyncStorageError as exc:
        raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc

    with db.session() as conn:
        _ensure_sync_table(conn)
        conn.execute(
            """
            INSERT INTO profile_sync_state(profile_id, remote_rev, origin_os, last_synced_at, last_synced_by, synced_hash, last_error)
            VALUES (?, ?, ?, ?, ?, ?, '')
            ON CONFLICT(profile_id) DO UPDATE SET
                remote_rev=excluded.remote_rev,
                origin_os=excluded.origin_os,
                last_synced_at=excluded.last_synced_at,
                last_synced_by=excluded.last_synced_by,
                synced_hash=excluded.synced_hash,
                last_error=''
            """,
            (profile_id, new_rev, manifest["origin_os"], manifest["updated_at"], cfg["member_name"], content_hash),
        )

    db.log("sync.push", profile_id, {"revision": new_rev, "state_bytes": len(enc_state)})
    return {
        "profile_id": profile_id,
        "name": manifest["profile"]["name"],
        "revision": new_rev,
        "state_bytes": len(enc_state),
        "updated_at": manifest["updated_at"],
    }


def push_profile(profile_id: str, *, force: bool = False) -> dict[str, Any]:
    with _profile_guard(profile_id):
        cfg = _require_enabled_config()
        with _open_storage(cfg) as storage:
            return _push_profile_with_storage(storage, cfg, profile_id, force=force)


def pull_profile(profile_id: str, *, allow_cross_os: bool = False) -> dict[str, Any]:
    with _profile_guard(profile_id):
        cfg = _require_enabled_config()
        with _open_storage(cfg) as storage:
            manifest = _read_remote_manifest(storage, cfg["passphrase"], profile_id)
            if manifest is None:
                raise TeamSyncError("REMOTE_NOT_FOUND", "云端同步存储中未找到该窗口", 404)
            enc_state = storage.get_bytes(_state_key(profile_id))
            state_zip = decrypt_envelope(enc_state, cfg["passphrase"]) if enc_state else None
        result = _upsert_profile_from_manifest(
            manifest,
            state_zip,
            mode="auto",
            allow_cross_os=allow_cross_os or (not cfg["warn_cross_os"]),
        )
        db.log("sync.pull", profile_id, {"revision": result["revision"], "cookies_applied": result["cookies_applied"]})
        return result


def get_sync_status() -> dict[str, Any]:
    pub = get_public_config()
    with db.session() as conn:
        _ensure_sync_table(conn)
        local_states = {
            r["profile_id"]: {
                "remote_rev": int(r["remote_rev"] or 0),
                "origin_os": str(r["origin_os"] or ""),
                "last_synced_at": r["last_synced_at"],
                "last_synced_by": str(r["last_synced_by"] or ""),
                "last_error": str(r["last_error"] or ""),
            }
            for r in conn.execute("SELECT * FROM profile_sync_state").fetchall()
        }

    locks: dict[str, dict[str, Any]] = {}
    remote_error = ""
    if pub["enabled"]:
        try:
            cfg = _require_enabled_config()
            with _open_storage(cfg) as storage:
                locks = list_locks(storage, cfg)
        except TeamSyncError as exc:
            remote_error = exc.message

    conflicts = [
        {"profile_id": pid, "message": info["last_error"]}
        for pid, info in local_states.items()
        if info["last_error"]
    ]
    return {
        "enabled": pub["enabled"],
        "provider": pub["provider"],
        "member_name": pub["member_name"],
        "device_id": pub["device_id"],
        "current_os": pub["current_os"],
        "locks": locks,
        "profiles": local_states,
        "conflicts": conflicts,
        "synced_count": sum(1 for info in local_states.values() if info["remote_rev"] > 0),
        "remote_error": remote_error,
    }


def sync_all(*, allow_cross_os: bool = True) -> dict[str, Any]:
    """True 3-way team sync with pooled connections & concurrent manifest reads:
    - Pulls new or newer remote profiles (when local has not diverged)
    - Pushes new local profiles AND locally modified profiles whose remote_rev hasn't advanced
    - Detects and records true conflicts (both local and remote changed) without silent overwrite
    """
    cfg = _require_enabled_config()
    with _open_storage(cfg) as storage:
        locks = list_locks(storage, cfg)
        try:
            keys = storage.list_keys("profiles")
        except sync_storage.SyncStorageError as exc:
            raise TeamSyncError("STORAGE_ERROR", str(exc), 502) from exc

        remote_ids = sorted(
            {
                k.split("/")[1]
                for k in keys
                if k.startswith("profiles/") and k.endswith("/manifest.enc") and len(k.split("/")) == 3
            }
        )

        with db.session() as conn:
            _ensure_sync_table(conn)
            local_profiles = {
                r["id"]: dict(r)
                for r in conn.execute("SELECT id, name, status FROM profiles").fetchall()
            }
            local_sync = {
                r["profile_id"]: {
                    "remote_rev": int(r["remote_rev"] or 0),
                    "synced_hash": str(r["synced_hash"] or ""),
                }
                for r in conn.execute("SELECT profile_id, remote_rev, synced_hash FROM profile_sync_state").fetchall()
            }

        # Fetch remote manifests concurrently for fast sync on large workspaces
        remote_manifests: dict[str, dict[str, Any]] = {}
        manifest_errors: dict[str, str] = {}

        def _fetch_manifest(pid: str) -> tuple[str, dict[str, Any] | None, str]:
            try:
                return pid, _read_remote_manifest(storage, cfg["passphrase"], pid), ""
            except (TeamSyncError, sync_storage.SyncStorageError) as exc:
                return pid, None, str(exc)

        if remote_ids:
            workers = min(4, len(remote_ids))
            if workers <= 1:
                fetched = [_fetch_manifest(pid) for pid in remote_ids]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    fetched = list(pool.map(_fetch_manifest, remote_ids))
            for pid, mf, err in fetched:
                if err:
                    manifest_errors[pid] = err
                elif mf:
                    remote_manifests[pid] = mf

        pulled: list[dict[str, Any]] = []
        pushed: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        skipped_locked: list[dict[str, Any]] = []
        unchanged = 0
        errors: list[dict[str, Any]] = [
            {"profile_id": pid, "action": "pull", "message": msg}
            for pid, msg in manifest_errors.items()
        ]

        # 1. Reconcile profiles present on remote
        for pid in remote_ids:
            if pid in manifest_errors or pid not in remote_manifests:
                continue
            lk = locks.get(pid)
            if lk and lk["active"] and not lk["held_by_me"]:
                skipped_locked.append({"profile_id": pid, "holder": lk["holder"]})
                continue
            if pid in local_profiles and local_profiles[pid]["status"] == "running":
                skipped_locked.append({"profile_id": pid, "holder": "本机运行中"})
                continue

            manifest = remote_manifests[pid]
            r_rev = int(manifest.get("revision") or 1)
            l_info = local_sync.get(pid) or {"remote_rev": 0, "synced_hash": ""}
            l_rev = l_info["remote_rev"]
            saved_hash = l_info["synced_hash"]

            with _profile_guard(pid):
                try:
                    if pid not in local_profiles:
                        # Brand new remote profile -> pull
                        enc_state = storage.get_bytes(_state_key(pid))
                        state_zip = decrypt_envelope(enc_state, cfg["passphrase"]) if enc_state else None
                        pulled.append(_upsert_profile_from_manifest(manifest, state_zip, mode="auto", allow_cross_os=allow_cross_os))
                        continue

                    cur_hash = _current_local_hash(pid)
                    local_dirty = bool(saved_hash and cur_hash != saved_hash)
                    remote_newer = r_rev > l_rev

                    if remote_newer and local_dirty:
                        msg = f"同步冲突：本地已修改，且云端已更新至 v{r_rev}（由 {manifest.get('updated_by', '成员')} 提交）"
                        _record_sync_error(pid, msg)
                        conflicts.append({"profile_id": pid, "name": local_profiles[pid]["name"], "remote_rev": r_rev, "local_rev": l_rev, "message": msg})
                    elif remote_newer:
                        enc_state = storage.get_bytes(_state_key(pid))
                        state_zip = decrypt_envelope(enc_state, cfg["passphrase"]) if enc_state else None
                        pulled.append(_upsert_profile_from_manifest(manifest, state_zip, mode="auto", allow_cross_os=allow_cross_os))
                    elif local_dirty:
                        pushed.append(_push_profile_with_storage(storage, cfg, pid, force=False))
                    else:
                        unchanged += 1
                except TeamSyncError as exc:
                    errors.append({"profile_id": pid, "action": "sync", "message": exc.message})
                except Exception as exc:  # noqa: BLE001
                    errors.append({"profile_id": pid, "action": "sync", "message": str(exc)})

        # 2. Push local stopped profiles that have never been synced to cloud yet
        remote_set = set(remote_ids)
        for pid, info in local_profiles.items():
            if pid in remote_set:
                continue
            if info["status"] == "running":
                skipped_locked.append({"profile_id": pid, "holder": "本机运行中"})
                continue
            with _profile_guard(pid):
                try:
                    pushed.append(_push_profile_with_storage(storage, cfg, pid, force=False))
                except TeamSyncError as exc:
                    errors.append({"profile_id": pid, "action": "push", "message": exc.message})

    db.log(
        "sync.all",
        None,
        {
            "pulled": len(pulled),
            "pushed": len(pushed),
            "unchanged": unchanged,
            "conflicts": len(conflicts),
            "skipped": len(skipped_locked),
            "errors": len(errors),
        },
    )
    return {
        "pulled": len(pulled),
        "pushed": len(pushed),
        "unchanged": unchanged,
        "conflicts": conflicts,
        "skipped_locked": len(skipped_locked),
        "errors": errors,
        "pulled_items": pulled,
        "pushed_items": pushed,
        "locked_items": skipped_locked,
    }


# ---------------------------------------------------------------------------
# Launcher lifecycle hooks (serialized, token-safe, zero-cost when disabled)
# ---------------------------------------------------------------------------


def on_before_launch(profile_id: str) -> str | None:
    """Acquire cloud lock & pull newer remote state before launching. Returns lock_token or None."""
    cfg = get_decrypted_config()
    if not cfg["enabled"] or not cfg["auto_lock_pull"] or not cfg["passphrase"]:
        return None
    with _profile_guard(profile_id):
        lock_doc = acquire_lock(profile_id, force=False)
        lock_token = str(lock_doc.get("lock_token") or "")
        try:
            with _open_storage(cfg) as storage:
                remote_manifest = _read_remote_manifest(storage, cfg["passphrase"], profile_id)
                if not remote_manifest:
                    return lock_token
                with db.session() as conn:
                    _ensure_sync_table(conn)
                    srow = conn.execute("SELECT remote_rev FROM profile_sync_state WHERE profile_id=?", (profile_id,)).fetchone()
                    local_rev = int(srow["remote_rev"]) if srow else 0
                remote_rev = int(remote_manifest.get("revision") or 0)
                if remote_rev > local_rev:
                    enc_state = storage.get_bytes(_state_key(profile_id))
                    state_zip = decrypt_envelope(enc_state, cfg["passphrase"]) if enc_state else None
                    _upsert_profile_from_manifest(remote_manifest, state_zip, mode="auto", allow_cross_os=True)
        except TeamSyncError:
            release_lock(profile_id, force=False, expected_token=lock_token)
            raise
        except Exception:  # noqa: BLE001
            # Keep lock held so teammate doesn't collide; user still launches local copy
            pass
        return lock_token


def on_launch_aborted(profile_id: str, lock_token: str | None = None) -> None:
    """Release lock immediately if launch failed before Chromium started."""
    if not lock_token:
        return
    try:
        release_lock(profile_id, force=False, expected_token=lock_token)
    except Exception:  # noqa: BLE001
        _stop_heartbeat(profile_id, expected_token=lock_token)


def on_after_close(profile_id: str) -> None:
    """Asynchronously push updated state (respecting conflicts) and release only our own lock token."""
    with _heartbeat_lock:
        expected_token = _active_lock_tokens.get(profile_id)
    cfg = get_decrypted_config()
    if not cfg["enabled"] or not cfg["passphrase"]:
        _stop_heartbeat(profile_id, expected_token=expected_token)
        return

    def _finish() -> None:
        # Brief wait for Chromium SQLite WAL flush
        time.sleep(0.35)
        with _profile_guard(profile_id):
            # If user already re-launched the profile or another lock token superseded ours, abort!
            with _heartbeat_lock:
                cur_tok = _active_lock_tokens.get(profile_id)
                if expected_token and cur_tok and cur_tok != expected_token:
                    return
            try:
                with db.session() as conn:
                    row = conn.execute("SELECT status FROM profiles WHERE id=?", (profile_id,)).fetchone()
                    if row is not None and row["status"] == "running":
                        return
                if cfg["auto_push_on_close"]:
                    try:
                        push_profile(profile_id, force=False)
                    except TeamSyncError as exc:
                        _record_sync_error(profile_id, exc.message)
                    except Exception as exc:  # noqa: BLE001
                        _record_sync_error(profile_id, f"关窗自动推送失败：{exc}")
            finally:
                try:
                    release_lock(profile_id, force=False, expected_token=expected_token)
                except Exception:  # noqa: BLE001
                    _stop_heartbeat(profile_id, expected_token=expected_token)

    threading.Thread(target=_finish, name=f"moltskin-sync-close-{profile_id[:8]}", daemon=True).start()

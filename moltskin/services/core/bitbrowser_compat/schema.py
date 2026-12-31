"""BitBrowser fingerprint/proxy schema parsers, serializers, DB resolution, and ACL helpers."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
import uuid

from moltskin._chromium import native as chromium_native

from .. import (
    chromium_presets,
    config,
    cookies as cookie_store,
    default_browser,
    proxy_settings,
)
from ..secret_store import decrypt, encrypt

BRIDGE_SETTING_KEY = "bitbrowser_compat_bridge"
DEFAULT_BRIDGE_PORT = 54345
MAX_BRIDGE_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB

_DIRECT_PROXY_TYPES = frozenset({"", "noproxy", "none", "no_proxy", "direct", "local"})
_BROWSER_LANG_BY_LOWER = {lang.lower(): lang for lang in config.CHROMIUM_BROWSER_LANGUAGES}


def _facade(name: str, default: Any) -> Any:
    """Resolve *name* on the ``bitbrowser_compat`` package facade for monkeypatch transparency."""
    mod = sys.modules.get("moltskin.services.core.bitbrowser_compat")
    return getattr(mod, name, default) if mod is not None else default


class ProfileACLDeniedError(PermissionError):
    """Raised when a scoped token with a profile allowlist targets a disallowed profile."""

    def __init__(self, profile_id: str, message: str) -> None:
        super().__init__(message)
        self.profile_id = profile_id


def _assert_profile_allowed(profile_id: str, allowed_profile_ids: frozenset[str] | None) -> None:
    if allowed_profile_ids is not None and profile_id not in allowed_profile_ids:
        raise ProfileACLDeniedError(
            profile_id,
            f"当前 token 无权访问环境 {profile_id}（受限范围：{len(allowed_profile_ids)} 个指定环境）",
        )


def _ok(data: Any = None) -> dict[str, Any]:
    return {"success": True, "data": data}


def _err(msg: str, data: Any = None) -> dict[str, Any]:
    return {"success": False, "msg": str(msg), "data": data}


def _core_major_version(version_str: str = "") -> str:
    native_mod = _facade("chromium_native", chromium_native)
    raw = (version_str or "").strip()
    if not raw:
        try:
            _, default_ver, _ = native_mod.build_catalog()
            raw = str(default_ver or "")
        except Exception:  # noqa: BLE001
            raw = ""
    m = re.match(r"(\d+)", raw)
    return m.group(1) if m else "159"


def _ostype_from_platform(chromium_platform: str) -> str:
    low = (chromium_platform or "").lower()
    if low.startswith("windows"):
        return "Win32"
    if low.startswith("macos"):
        return "MacIntel"
    if low.startswith("linux"):
        return "Linux x86_64"
    return "PC"


def _profile_base_query() -> str:
    return """
        SELECT p.*,
               g.name AS group_name,
               px.protocol AS px_protocol,
               px.host AS px_host,
               px.port AS px_port,
               px.username AS px_username
        FROM profiles p
        LEFT JOIN groups g ON g.id = p.group_id
        LEFT JOIN proxies px ON px.id = p.proxy_id
    """


def _profile_seq_map(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT id FROM profiles WHERE id != ? ORDER BY created_at ASC, id ASC",
        (default_browser.DEFAULT_BROWSER_ID,),
    ).fetchall()
    return {str(r["id"]): idx for idx, r in enumerate(rows, start=1)}


def _resolve_profile(conn: sqlite3.Connection, ref: Any) -> sqlite3.Row | None:
    """Resolve a profile by Moltskin ID, 1-based seq integer, or exact/case-insensitive name."""
    if ref is None:
        return None
    raw = str(ref).strip()
    if not raw:
        return None
    row = conn.execute(_profile_base_query() + " WHERE p.id = ?", (raw,)).fetchone()
    if row is not None:
        return row
    if raw.isdigit():
        seq_num = int(raw)
        if seq_num >= 1:
            seq_row = conn.execute(
                _profile_base_query() + " WHERE p.id != ? ORDER BY p.created_at ASC, p.id ASC LIMIT 1 OFFSET ?",
                (default_browser.DEFAULT_BROWSER_ID, seq_num - 1),
            ).fetchone()
            if seq_row is not None:
                return seq_row
    row = conn.execute(_profile_base_query() + " WHERE LOWER(p.name) = LOWER(?) LIMIT 1", (raw,)).fetchone()
    return row


def _parse_bitbrowser_fingerprint_config(
    raw_bfp: Any,
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Parse BitBrowser ``browserFingerPrint`` into ``(profile_fields, hints, error)``.

    Maps real Chromium-backed fields onto native Moltskin profile columns (UA,
    5-mode WebRTC + custom public IP, DNT, GPU mode, hardware concurrency &
    device memory, language, timezone, Canvas/Audio noise, WebGL debug info,
    local fonts, geolocation, window size, and installed-kernel coreVersion).
    """
    if raw_bfp is None or raw_bfp == {}:
        return {}, {}, None
    if not isinstance(raw_bfp, dict):
        return {}, {}, "browserFingerPrint 必须是对象"

    updates: dict[str, Any] = {}
    hints: dict[str, Any] = {}

    # 1. Explicit User-Agent
    if "userAgent" in raw_bfp and raw_bfp.get("userAgent") is not None:
        custom_ua = str(raw_bfp.get("userAgent") or "").strip()
        if custom_ua:
            try:
                updates["chromium_user_agent"] = config.validate_chromium_user_agent(custom_ua)
            except ValueError as exc:
                return {}, {}, f"User-Agent 无效：{exc}"
        else:
            updates["chromium_user_agent"] = ""

    # 2. Target OS family hint & coreVersion / uaVersion pool (restricted to installed kernels)
    os_fam = chromium_presets.infer_os_family(str(raw_bfp.get("ostype") or raw_bfp.get("os") or ""))
    if os_fam:
        hints["os_family"] = os_fam
    raw_core_ver = raw_bfp.get("uaVersion") if raw_bfp.get("uaVersion") not in (None, "", []) else raw_bfp.get("coreVersion")
    if raw_core_ver not in (None, "", []):
        try:
            ua_versions = config.normalize_ua_versions(raw_core_ver)
        except ValueError as exc:
            return {}, {}, f"coreVersion / uaVersion 无效：{exc}"
        if ua_versions:
            hints["ua_versions"] = ua_versions

    # 3. 5-mode WebRTC policy & custom public IP
    raw_webrtc = raw_bfp.get("webRTC") if "webRTC" in raw_bfp else raw_bfp.get("webrtc")
    if raw_webrtc not in (None, ""):
        w_low = str(raw_webrtc).strip().lower()
        if w_low in ("0", "replace", "proxy", "alter"):
            updates["webrtc_policy"] = "proxy"
        elif w_low in ("1", "allow", "local", "real"):
            updates["webrtc_policy"] = "local"
        elif w_low in ("2", "disabled", "disable", "ban", "block"):
            updates["webrtc_policy"] = "disabled"
        elif w_low in ("3", "forward"):
            updates["webrtc_policy"] = "forward"
        elif w_low in ("standard", "default"):
            updates["webrtc_policy"] = "standard"
        else:
            return {}, {}, f"不支持的 webRTC 模式：{raw_webrtc}"

    for ip_key in ("webrtcPublicIp", "webrtc_public_ip", "publicIp"):
        if ip_key in raw_bfp and raw_bfp.get(ip_key) is not None:
            raw_ip = str(raw_bfp.get(ip_key) or "").strip()
            try:
                updates["webrtc_public_ip"] = config.validate_webrtc_public_ip(raw_ip) if raw_ip else ""
            except ValueError as exc:
                return {}, {}, f"webrtcPublicIp 无效：{exc}"
            break

    # 4. Do Not Track (DNT)
    raw_dnt = raw_bfp.get("doNotTrack") if "doNotTrack" in raw_bfp else raw_bfp.get("do_not_track")
    if raw_dnt is not None:
        if isinstance(raw_dnt, bool):
            updates["chromium_do_not_track"] = "on" if raw_dnt else "off"
        else:
            dnt_s = str(raw_dnt).strip().lower()
            if dnt_s in ("", "2", "default", "auto"):
                updates["chromium_do_not_track"] = "default"
            elif dnt_s in ("1", "true", "on", "open", "enable", "enabled"):
                updates["chromium_do_not_track"] = "on"
            elif dnt_s in ("0", "false", "off", "close", "disable", "disabled"):
                updates["chromium_do_not_track"] = "off"
            else:
                return {}, {}, f"doNotTrack 无效：{raw_dnt}"

    # 5. GPU hardware acceleration switch
    gpu_present = False
    raw_gpu = None
    for g_key in ("gpu", "hardwareAcceleration", "gpuMode"):
        if g_key in raw_bfp and raw_bfp.get(g_key) is not None:
            gpu_present = True
            raw_gpu = raw_bfp[g_key]
            break
    if gpu_present:
        if isinstance(raw_gpu, bool):
            updates["chromium_gpu_mode"] = "enabled" if raw_gpu else "disabled"
        else:
            gpu_s = str(raw_gpu).strip().lower()
            if gpu_s in ("", "0", "default", "auto"):
                updates["chromium_gpu_mode"] = "default"
            elif gpu_s in ("1", "true", "on", "enable", "enabled"):
                updates["chromium_gpu_mode"] = "enabled"
            elif gpu_s in ("2", "false", "off", "disable", "disabled"):
                updates["chromium_gpu_mode"] = "disabled"
            else:
                return {}, {}, f"gpu 模式无效：{raw_gpu}"

    # 6. Hardware concurrency & device memory
    raw_cpu = raw_bfp.get("hardwareConcurrency") if "hardwareConcurrency" in raw_bfp else raw_bfp.get("cpu")
    if raw_cpu not in (None, "", "default"):
        try:
            cores = int(raw_cpu)
        except (TypeError, ValueError):
            return {}, {}, f"hardwareConcurrency 无效：{raw_cpu}"
        if cores in config.CHROMIUM_HARDWARE_CONCURRENCY_VALUES:
            updates["chromium_hardware_concurrency"] = cores

    raw_mem = raw_bfp.get("deviceMemory") if "deviceMemory" in raw_bfp else raw_bfp.get("memory")
    if raw_mem not in (None, "", "default"):
        try:
            mem = int(raw_mem)
        except (TypeError, ValueError):
            return {}, {}, f"deviceMemory 无效：{raw_mem}"
        if mem in config.CHROMIUM_DEVICE_MEMORY_VALUES:
            updates["chromium_device_memory"] = mem

    # 7. Language & timezone
    ip_lang = raw_bfp.get("isIpCreateLanguage")
    raw_langs = raw_bfp.get("languages") if "languages" in raw_bfp else raw_bfp.get("language")
    if ip_lang is True or str(ip_lang or "").strip().lower() in ("true", "1"):
        updates["locale_auto"] = 1
    elif raw_langs not in (None, "", []):
        lang_items = (
            raw_langs
            if isinstance(raw_langs, list)
            else [p.strip() for p in re.split(r"[,;]+", str(raw_langs)) if p.strip()]
        )
        for cand in lang_items:
            c_low = str(cand or "").strip().lower()
            if c_low in _BROWSER_LANG_BY_LOWER:
                updates["browser_language"] = _BROWSER_LANG_BY_LOWER[c_low]
                updates["locale_auto"] = 0
                break

    ip_tz = raw_bfp.get("isIpCreateTimeZone")
    raw_tz = raw_bfp.get("timeZone") if "timeZone" in raw_bfp else raw_bfp.get("timezone")
    if ip_tz is True or str(ip_tz or "").strip().lower() in ("true", "1"):
        updates["locale_auto"] = 1
    elif raw_tz not in (None, ""):
        tz = str(raw_tz).strip()
        if not config.valid_browser_timezone(tz):
            return {}, {}, f"timeZone 无效：{tz}"
        updates["browser_timezone"] = tz
        updates["locale_auto"] = 0

    # 8. Canvas / Audio noise, WebGL debug info, local fonts
    if "canvas" in raw_bfp and raw_bfp.get("canvas") is not None:
        cv = str(raw_bfp["canvas"]).strip().lower()
        if cv in ("1", "true", "noise"):
            updates["chromium_canvas_noise"] = 1
        elif cv in ("0", "false", "real", "off"):
            updates["chromium_canvas_noise"] = 0

    raw_audio = raw_bfp.get("audio") if "audio" in raw_bfp else raw_bfp.get("audioContext")
    if raw_audio is not None:
        av = str(raw_audio).strip().lower()
        if av in ("1", "true", "noise"):
            updates["chromium_audio_noise"] = 1
        elif av in ("0", "false", "real", "off"):
            updates["chromium_audio_noise"] = 0

    raw_webgl = raw_bfp.get("webGL") if "webGL" in raw_bfp else raw_bfp.get("webgl")
    if raw_webgl is not None:
        wv = str(raw_webgl).strip().lower()
        if wv in ("0", "false", "blocked", "off"):
            updates["webgl_debug_info"] = "blocked"
        elif wv in ("1", "2", "3", "true", "standard", "real", "noise"):
            updates["webgl_debug_info"] = "standard"

    if "fonts" in raw_bfp and raw_bfp.get("fonts") is not None:
        fv = raw_bfp["fonts"]
        if isinstance(fv, str) and fv.strip().lower() in ("all", "standard", "0"):
            updates["local_fonts"] = "standard"
        elif fv == 0:
            updates["local_fonts"] = "standard"
        else:
            updates["local_fonts"] = "restricted"

    # 9. Geolocation
    raw_pos = str(raw_bfp.get("position") if "position" in raw_bfp else raw_bfp.get("location") or "").strip().lower()
    raw_lat = raw_bfp.get("lat") if "lat" in raw_bfp else raw_bfp.get("latitude")
    raw_lon = raw_bfp.get("lng") if "lng" in raw_bfp else raw_bfp.get("longitude")
    if raw_pos in ("disable", "block", "blocked", "2"):
        updates["geolocation"] = "blocked"
    elif raw_pos in ("ask", "standard", "0"):
        updates["geolocation"] = "standard"
    elif raw_lat not in (None, "") and raw_lon not in (None, ""):
        try:
            lat = float(raw_lat)
            lon = float(raw_lon)
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                raise ValueError("out of range")
        except (TypeError, ValueError):
            return {}, {}, "地理位置经纬度无效"
        updates["geolocation"] = "custom"
        updates["geolocation_latitude"] = lat
        updates["geolocation_longitude"] = lon
    elif raw_pos in ("allow", "auto", "1") or str(raw_bfp.get("isIpCreatePosition") or "").strip().lower() in ("true", "1"):
        updates["geolocation"] = "auto"

    # 10. Optional startup window size (apply when matching supported presets)
    size_cand = ""
    if raw_bfp.get("openWidth") and raw_bfp.get("openHeight"):
        try:
            size_cand = f"{int(raw_bfp['openWidth'])}x{int(raw_bfp['openHeight'])}"
        except (TypeError, ValueError):
            size_cand = ""
    elif raw_bfp.get("resolution"):
        m_res = re.match(r"^\s*(\d+)\s*[xX×*]\s*(\d+)\s*$", str(raw_bfp["resolution"]))
        if m_res:
            size_cand = f"{m_res.group(1)}x{m_res.group(2)}"
    if size_cand and size_cand in config.CHROMIUM_BROWSER_WINDOW_SIZES:
        updates["browser_window_size"] = size_cand

    return updates, hints, None


def serialize_bitbrowser_profile(row: sqlite3.Row, *, seq: int = 1) -> dict[str, Any]:
    """Serialize a Moltskin profile row into BitBrowser's standard JSON profile schema (no plaintext secrets)."""
    keys = set(row.keys())
    px_host = row["px_host"] if "px_host" in keys else ""
    px_proto = row["px_protocol"] if "px_protocol" in keys else ""
    px_port = row["px_port"] if "px_port" in keys else ""
    px_user = row["px_username"] if "px_username" in keys else ""
    group_name = row["group_name"] if "group_name" in keys else ""

    startup_urls: list[str] = []
    try:
        parsed_urls = json.loads(row["startup_urls"] or "[]")
        if isinstance(parsed_urls, list):
            startup_urls = [str(u) for u in parsed_urls if u]
    except (TypeError, ValueError):
        startup_urls = []

    webrtc_val = str(row["webrtc_policy"] or "standard") if "webrtc_policy" in keys else "standard"
    webrtc_enum = {"proxy": "0", "local": "1", "disabled": "2", "forward": "3"}.get(webrtc_val, "standard")
    dnt_val = str(row["chromium_do_not_track"] or "default") if "chromium_do_not_track" in keys else "default"
    gpu_val = str(row["chromium_gpu_mode"] or "default") if "chromium_gpu_mode" in keys else "default"
    geo_val = str(row["geolocation"] or "standard") if "geolocation" in keys else "standard"

    return {
        "id": row["id"],
        "seq": int(seq),
        "name": row["name"] or "",
        "groupId": row["group_id"] or "",
        "groupName": group_name or "",
        "remark": row["remark"] or "",
        "userName": row["account_username"] or "",
        "proxyMethod": 2,
        "proxyType": (px_proto or "noproxy") if px_host else "noproxy",
        "host": px_host or "",
        "port": str(px_port) if px_port else "",
        "proxyUserName": px_user or "",
        "url": startup_urls[0] if startup_urls else "",
        "extraUrl": startup_urls[1:] if len(startup_urls) > 1 else [],
        "status": 1 if row["status"] == "running" else 0,
        "createdTime": row["created_at"] or "",
        "browserFingerPrint": {
            "coreVersion": _core_major_version(row["chromium_version"] or ""),
            "ostype": _ostype_from_platform(row["chromium_platform"] or ""),
            "userAgent": row["chromium_user_agent"] or "",
            "webRTC": webrtc_enum,
            "webrtcPublicIp": (row["webrtc_public_ip"] or "") if "webrtc_public_ip" in keys else "",
            "doNotTrack": {"on": "1", "off": "0"}.get(dnt_val, ""),
            "gpu": {"enabled": "1", "disabled": "2"}.get(gpu_val, "0"),
            "hardwareConcurrency": int(row["chromium_hardware_concurrency"] or 0) if "chromium_hardware_concurrency" in keys else 0,
            "deviceMemory": int(row["chromium_device_memory"] or 0) if "chromium_device_memory" in keys else 0,
            "languages": (row["browser_language"] or "") if "browser_language" in keys else "",
            "timeZone": (row["browser_timezone"] or "") if "browser_timezone" in keys else "",
            "canvas": "1" if ("chromium_canvas_noise" in keys and row["chromium_canvas_noise"]) else "0",
            "audio": "1" if ("chromium_audio_noise" in keys and row["chromium_audio_noise"]) else "0",
            "fonts": "all" if ("local_fonts" in keys and row["local_fonts"] == "standard") else "restricted",
            "position": "disable" if geo_val == "blocked" else ("allow" if geo_val in ("auto", "custom") else "ask"),
        },
    }


def _resolve_or_create_group(conn: sqlite3.Connection, group_id: str, group_name: str, ts: str) -> str | None:
    if group_id:
        found = conn.execute("SELECT id FROM groups WHERE id=?", (group_id,)).fetchone()
        if found is not None:
            return str(found["id"])
    if group_name:
        clean = group_name.strip()[:80]
        found = conn.execute("SELECT id FROM groups WHERE LOWER(name)=LOWER(?)", (clean,)).fetchone()
        if found is not None:
            return str(found["id"])
        new_gid = f"gp_{uuid.uuid4().hex[:12]}"
        conn.execute("INSERT INTO groups(id, name, created_at, updated_at) VALUES (?, ?, ?, ?)", (new_gid, clean, ts, ts))
        return new_gid
    return None


def _resolve_or_create_proxy(conn: sqlite3.Connection, body: dict[str, Any], ts: str) -> tuple[str | None, bool, str | None]:
    """Parse BitBrowser proxy fields. Returns (proxy_id, should_update_proxy_col, error_message)."""
    has_proxy_fields = any(
        k in body for k in ("proxyType", "host", "port", "proxyUserName", "proxyPassword")
    )
    if not has_proxy_fields:
        return None, False, None

    ptype = str(body.get("proxyType") or "").strip().lower()
    host = str(body.get("host") or "").strip()
    raw_port = body.get("port")
    username = str(body.get("proxyUserName") or "").strip()
    password = str(body.get("proxyPassword") or "").strip()

    if ptype in _DIRECT_PROXY_TYPES and not host:
        return None, True, None
    if ptype in _DIRECT_PROXY_TYPES and ptype != "":
        return None, True, None
    if not host:
        return None, True, None

    if ptype in ("socks5-tls", "socks5+tls", "socks5_tls", "socks5s", "socks5hs"):
        proto = "socks5-tls"
    elif ptype in ("socks5", "socks5h"):
        proto = "socks5"
    elif ptype in ("ssh", "ssh-tunnel", "ssh_tunnel", "ssh-socks", "ssh-dynamic"):
        proto = "ssh"
    else:
        proto = ptype or "http"
    if proto not in ("http", "https", "socks5", "socks5-tls", "ssh"):
        return None, False, f"不支持的 proxyType：{proto}（支持 noproxy / http / https / socks5 / socks5-tls / ssh）"
    try:
        host = proxy_settings.normalize_host(host)
    except ValueError as exc:
        return None, False, f"代理主机无效：{exc}"
    try:
        port = int(str(raw_port).strip())
    except (TypeError, ValueError):
        return None, False, "代理端口必须是 1-65535 的整数"
    if not (1 <= port <= 65535):
        return None, False, "代理端口必须是 1-65535 的整数"

    candidates = conn.execute(
        "SELECT id, password FROM proxies WHERE LOWER(protocol)=? AND LOWER(host)=? AND port=? AND COALESCE(username,'')=?",
        (proto, host.lower(), port, username),
    ).fetchall()
    for cand in candidates:
        cand_pwd = ""
        if cand["password"]:
            try:
                cand_pwd = decrypt(cand["password"]) or ""
            except Exception:  # noqa: BLE001
                cand_pwd = ""
        if cand_pwd == (password or ""):
            return str(cand["id"]), True, None

    px_id = f"px_{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO proxies(id, name, protocol, host, port, username, password, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            px_id,
            f"{host}:{port}",
            proto,
            host,
            port,
            username or None,
            encrypt(password) if password else None,
            ts,
            ts,
        ),
    )
    return px_id, True, None


def _extract_startup_urls(body: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    if "url" not in body and "extraUrl" not in body and "openTabs" not in body:
        return None, None
    raw_urls: list[str] = []
    if body.get("url"):
        raw_urls.append(str(body["url"]).strip())
    for key in ("extraUrl", "openTabs"):
        val = body.get(key)
        if isinstance(val, list):
            raw_urls.extend(str(x).strip() for x in val if x and str(x).strip())
        elif isinstance(val, str) and val.strip():
            raw_urls.extend(p.strip() for p in re.split(r"[\s,，;；]+", val) if p.strip())
    normalized = []
    for u in raw_urls:
        if not u:
            continue
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
            u = "https://" + u
        if u not in normalized:
            normalized.append(u)
    try:
        return config.validate_startup_urls(normalized), None
    except ValueError as exc:
        return None, f"起始页网址无效：{exc}"


def _apply_cookies_if_present(profile_dir: Path, raw_cookie: Any, running: bool) -> str | None:
    if raw_cookie in (None, "", []):
        return None
    if running:
        return "窗口正在运行，无法直接写入 Cookie（请先关闭窗口）"
    try:
        parsed, _ = cookie_store.parse_payload(raw_cookie)
        if parsed:
            cookie_store.write_cookies(profile_dir, parsed, mode="replace", engine="chromium")
        return None
    except cookie_store.CookieImportError as exc:
        return f"Cookie 格式无效：{exc}"

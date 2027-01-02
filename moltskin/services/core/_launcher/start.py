"""Browser profile launch orchestration (`launch`, `_launch_inputs`, `_launch_impl`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
import time
from typing import Any

from moltskin._platforms import current as host_platform

from .. import bookmarks_warmup, cdp, chromium, config, cookies as cookie_store, db, extensions, geoip, observation, profile_defaults, proxy_settings, translator
from ..proxy_bridge import ProxyBridge, ProxyBridgeError
from ..proxy_settings import chromium_proxy_server
from ..secret_store import decrypt
from .autofill import _auto_autofill_watcher, _clear_crash_exit_type
from .focus import activate_pid_fast, capture_frontmost_pid, hide_pid_fast, restore_frontmost_pid
from .lifecycle import (
    LaunchError,
    _PendingLaunch,
    _active_bridges,
    _active_session,
    _chromium_directory,
    _close_bridge,
    _enabled_extension_ids,
    _facade,
    _finish_session,
    _headless_sessions,
    _monitor,
    _native_quit_sessions,
    _proxy_hash,
    _recover_exit,
    _session_alive,
    _window_watch_lock,
    derive_profile_badges,
)


def launch(profile_id: str, actor: str = "local", *, background: bool = False, temporary_headless: bool = False) -> dict:
    pending = _PendingLaunch()
    try:
        return _launch_impl(profile_id, actor=actor, background=background, pending=pending,
                            temporary_headless=temporary_headless)
    except BaseException:
        try:
            pending.abort(profile_id)
        except Exception:  # noqa: BLE001 - preserve the original launch error
            pass
        raise


def _launch_inputs(profile_id: str):
    session_alive = _facade("_session_alive", _session_alive)
    recover_exit = _facade("_recover_exit", _recover_exit)
    with db.session() as conn:
        profile = conn.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if profile is None:
            raise LaunchError("PROFILE_NOT_FOUND", "环境不存在", 404)
        profile_dir = _chromium_directory(profile)
        planned_ext_ids = _enabled_extension_ids(conn, profile_id)
        from .. import default_browser as _default_browser

        seq_row = conn.execute(
            "SELECT COUNT(*) AS seq FROM profiles WHERE id != ? AND (created_at < ? OR (created_at = ? AND id <= ?))",
            (_default_browser.DEFAULT_BROWSER_ID, profile["created_at"], profile["created_at"], profile_id),
        ).fetchone()
        window_seq = int(seq_row["seq"]) if seq_row and seq_row["seq"] else 1

        session = _active_session(conn, profile_id)
        if session:
            if session_alive(session):
                raise LaunchError("PROFILE_LOCKED", "该环境正在运行", 409)
            recover_exit(session, "STALE_SESSION", "上次会话已失效")

        proxy = None
        if profile["proxy_id"]:
            row = conn.execute("SELECT * FROM proxies WHERE id=?", (profile["proxy_id"],)).fetchone()
            if row is None:
                raise LaunchError("PROXY_FAILED", "绑定的代理不存在", 422)
            # 坏代理一定要拦：带着坏代理打开环境会直接暴露本机 IP
            if row["status"] in ("failed", "mismatch"):
                raise LaunchError("PROXY_FAILED", "代理不可用，请先重新检测", 422)
            if db.get_setting("require_proxy_ok", False) and row["status"] not in ("ok", "slow"):
                raise LaunchError(
                    "PROXY_UNCHECKED", "严格模式下代理必须先检测通过", 422
                )
            proxy = dict(row)
            proxy["_raw_password"] = row["password"]
            try:
                proxy["password"] = decrypt(proxy.get("password"))
                proxy["ssh_private_key"] = decrypt(proxy.get("ssh_private_key")) or ""
                proxy["ssh_passphrase"] = decrypt(proxy.get("ssh_passphrase")) or ""
            except ValueError as exc:
                raise LaunchError("PROXY_CREDENTIAL", str(exc), 422) from exc

        from .. import ai_web_ops, ecommerce_ops
        ecommerce_ops.check_pre_launch_store_guard(conn, profile, proxy)
        ai_web_ops.check_pre_launch_ai_guard(conn, profile, proxy)
        return profile, profile_dir, planned_ext_ids, window_seq, proxy


def _launch_impl(
    profile_id: str,
    actor: str = "local",
    *,
    background: bool = False,
    pending: _PendingLaunch,
    temporary_headless: bool = False,
) -> dict:
    from .. import ai_web_ops, backup as backup_store, ecommerce_ops, team_sync

    close_bridge = _facade("_close_bridge", _close_bridge)
    finish_session = _facade("_finish_session", _finish_session)
    thread_cls = _facade("Thread", Thread)
    monitor_fn = _facade("_monitor", _monitor)
    proxy_bridge_cls = _facade("ProxyBridge", ProxyBridge)

    if backup_store.is_restore_in_progress():
        raise LaunchError("BACKUP_RESTORE_IN_PROGRESS", "备份恢复正在进行，请等待完成后再启动环境", 409)

    profile, profile_dir, planned_ext_ids, window_seq, proxy = _launch_inputs(profile_id)
    try:
        tok = team_sync.on_before_launch(profile_id)
        pending.token = tok
        if tok:
            # Pull may have changed the profile and its proxy. Revalidate and
            # build arguments from that revision on this very first launch.
            profile, profile_dir, planned_ext_ids, window_seq, proxy = _launch_inputs(profile_id)
    except team_sync.TeamSyncError as exc:
        raise LaunchError(exc.code, exc.message, exc.status) from exc

    auto_refreshed_proxy = False
    if proxy and bool(proxy.get("auto_refresh")) and str(proxy.get("refresh_url") or "").strip():
        from .. import proxy_checker

        try:
            proxy_checker.trigger_proxy_refresh(str(proxy["refresh_url"]), timeout=6.0)
            auto_refreshed_proxy = True
            db.log("proxy.auto_refresh", proxy["id"], {"profile_id": profile_id})
        except ValueError as exc:
            if db.get_setting("require_proxy_ok", False):
                raise LaunchError("PROXY_REFRESH_FAILED", f"启动前自动刷新代理 IP 失败：{exc}", 422) from exc
            db.log("proxy.auto_refresh_warn", proxy["id"], {"profile_id": profile_id, "error": str(exc)})

    from .. import memory_governor
    memory_governor.ensure_capacity_for_launch(profile_id)

    session_id = f"ss_{os.urandom(6).hex()}"
    log_path = config.RUN_DIR / f"{session_id}.log"
    launch_settings = db.get_settings({
        "headless": False, "open_manager_on_launch": True,
        "port_scan_protection": True, "port_scan_allowlist": "",
        "widevine_cdm_mode": "off", "widevine_cdm_path": "",
        "quit_on_last_window_close": True,
        "keep_background_windows_active": False,
        "proxy_relay_mode": "auto",
    })
    headless = temporary_headless or config.FORCE_HEADLESS or bool(profile["headless"]) or bool(launch_settings["headless"])
    global_relay_mode = proxy_settings.normalize_relay_mode(launch_settings.get("proxy_relay_mode"), default="auto")

    bridge = None
    try:
        preproxy_port = proxy_settings.socks5_preproxy_port(proxy["protocol"], proxy["host"]) if proxy else None
        needs_auth_bridge = bool(proxy and (proxy.get("username") or proxy.get("password")))
        needs_protocol_bridge = bool(proxy and proxy.get("protocol") in ("socks5-tls", "ssh"))
        if proxy:
            per_mode = proxy_settings.normalize_per_proxy_relay_mode(proxy.get("relay_mode"), default="inherit")
            if per_mode == "inherit":
                eff_relay_mode = global_relay_mode
                eff_relay_url, eff_relay_src = (
                    proxy_settings.effective_relay_url() if eff_relay_mode != "off" else (None, "none")
                )
                eff_relay_cfg = proxy_settings.parse_relay_url(eff_relay_url) if eff_relay_url else None
            else:
                eff_relay_mode, eff_relay_cfg, eff_relay_src = proxy_settings.resolve_proxy_relay_config(proxy)
                eff_relay_url = proxy_settings.relay_config_to_url(eff_relay_cfg)
        else:
            per_mode = "inherit"
            eff_relay_mode, eff_relay_cfg, eff_relay_url, eff_relay_src = "off", None, None, "none"
        target_is_local = bool(
            proxy and proxy_settings.is_local_or_non_global_host(str(proxy.get("host") or ""))
        )
        # Global inherited relay never relays local/loopback proxy endpoints (avoids self-loops).
        if proxy and per_mode == "inherit" and target_is_local:
            eff_relay_mode, eff_relay_cfg, eff_relay_url, eff_relay_src = "off", None, None, "none"
        explicit_relay: str | None = None
        explicit_relay_cfg: dict[str, Any] | None = None
        if eff_relay_src in ("proxy_custom", "proxy_node"):
            explicit_relay = eff_relay_url
            if eff_relay_cfg and eff_relay_cfg.get("protocol") == "ssh":
                explicit_relay_cfg = eff_relay_cfg
        elif eff_relay_src in ("proxy_node_missing", "proxy_custom_invalid"):
            explicit_relay = ""
        if proxy and eff_relay_mode == "always":
            can_relay_now = bool(
                (eff_relay_cfg or eff_relay_url)
                and proxy_settings.can_relay_target(
                    str(proxy.get("host") or ""),
                    int(proxy.get("port") or 0),
                    eff_relay_cfg or eff_relay_url,
                )
            )
            if not can_relay_now:
                raise ProxyBridgeError(
                    "已配置始终经前置代理中转，但当前未解析到可用的前置代理（已拒绝静默直连）"
                )
        needs_relay_bridge = bool(
            proxy
            and eff_relay_mode != "off"
            and (eff_relay_mode == "always" or (not target_is_local and (eff_relay_cfg or eff_relay_url)))
        )
        if proxy and (needs_auth_bridge or needs_protocol_bridge or needs_relay_bridge or preproxy_port is not None):
            bridge_kwargs: dict[str, Any] = {"relay_mode": eff_relay_mode}
            if explicit_relay is not None:
                bridge_kwargs["relay_url"] = explicit_relay
            if explicit_relay_cfg is not None:
                bridge_kwargs["relay_config"] = explicit_relay_cfg
            bridge = proxy_bridge_cls(proxy, **bridge_kwargs).start()
            _active_bridges[session_id] = bridge
            pending.bridge_sid = session_id
            proxy_server = bridge.url
        else:
            proxy_server = chromium_proxy_server(proxy) if proxy else None
    except (ValueError, OSError, ProxyBridgeError) as exc:
        if bridge is not None:
            close_bridge(session_id)
        raise LaunchError("INVALID_CHROMIUM_PROXY", f"无法建立本地代理桥：{exc}", 422) from exc

    effective_timezone = profile["browser_timezone"]
    effective_language = profile["browser_language"]
    locale_auto_flag = bool(profile["locale_auto"]) if "locale_auto" in profile.keys() else True
    resolved_auto_locale: tuple[str, str] | None = None
    # The Personal Browser behaves like the user's everyday Chrome: unless the user explicitly
    # turns IP alignment back on, it keeps the host OS language/timezone (empty = system default).
    from .. import default_browser as _default_browser

    is_personal_profile = _default_browser.is_protected_personal_profile(profile_id)
    follow_system_locale = (not locale_auto_flag) and is_personal_profile
    effective_geolocation = str(profile["geolocation"] or "standard")
    if effective_geolocation == "standard" and proxy and not is_personal_profile:
        # Pre-v1.0.23 legacy proxied profiles defaulted to geolocation='standard';
        # upgrade launch-time policy to 'auto' so navigator.geolocation follows the
        # proxy exit IP (or blocks fail-closed) instead of leaking host Wi-Fi city.
        effective_geolocation = "auto"
    if follow_system_locale:
        pass
    elif proxy:
        px_lang, px_tz = profile_defaults.resolve_ip_locale(
            proxy_country=str(proxy.get("country") or ""),
            proxy_timezone=str(proxy.get("timezone") or ""),
            proxy_exit_ip=str(proxy.get("exit_ip") or ""),
            allow_cached_direct_ip=False,
        )
        has_proxy_country = bool(str(proxy.get("country") or "").strip())
        custom_webrtc_ip = (
            str(profile["webrtc_public_ip"] or "").strip()
            if "webrtc_public_ip" in profile.keys()
            else ""
        )
        needs_proxy_geo = (
            auto_refreshed_proxy
            or (
                (locale_auto_flag or not effective_language or not effective_timezone)
                and ((not px_lang and not has_proxy_country) or not px_tz)
            )
            or (profile["webrtc_policy"] == "proxy" and not custom_webrtc_ip and not str(proxy.get("exit_ip") or "").strip())
            or (
                effective_geolocation == "auto"
                and proxy.get("latitude") is None
                and not str(proxy.get("exit_ip") or "").strip()
            )
        )
        if needs_proxy_geo and not os.environ.get("PYTEST_CURRENT_TEST"):
            refreshed_ok = False
            try:
                from .. import proxy_checker as _proxy_checker
                checked = _proxy_checker.check_and_save(
                    dict(proxy),
                    exclude_profile_id=profile_id,
                    save_on_failure=False,
                )
                if checked.get("status") in ("ok", "slow"):
                    refreshed_ok = True
                    updated_proxy = dict(proxy)
                    for k in ("country", "timezone"):
                        if checked.get(k) is not None:
                            updated_proxy[k] = checked.get(k)
                    if auto_refreshed_proxy:
                        # Never pair a rotated exit IP with stale pre-rotation coordinates.
                        for k in ("exit_ip", "latitude", "longitude"):
                            updated_proxy[k] = checked.get(k)
                    else:
                        for k in ("exit_ip", "latitude", "longitude"):
                            if checked.get(k) is not None:
                                updated_proxy[k] = checked.get(k)
                    proxy = updated_proxy
                    px_lang, px_tz = profile_defaults.resolve_ip_locale(
                        proxy_country=str(proxy.get("country") or ""),
                        proxy_timezone=str(proxy.get("timezone") or ""),
                        proxy_exit_ip=str(proxy.get("exit_ip") or ""),
                        allow_cached_direct_ip=False,
                    )
            except Exception:  # noqa: BLE001 - best-effort geo lookup must never block launch
                pass
            if auto_refreshed_proxy and not refreshed_ok:
                # Post-rotation probe failed: clear stale exit IP & coordinates so WebRTC/Geo
                # never advertise the pre-rotation IP, while preserving country/timezone fallback.
                proxy = {**proxy, "exit_ip": None, "latitude": None, "longitude": None}
        if locale_auto_flag:
            effective_timezone = px_tz or effective_timezone
            effective_language = px_lang or effective_language
            if px_lang or px_tz:
                resolved_auto_locale = (effective_language, effective_timezone)
        else:
            effective_timezone = effective_timezone or px_tz
            effective_language = effective_language or px_lang
    elif locale_auto_flag or not effective_language or not effective_timezone:
        defs = profile_defaults.get_profile_defaults()
        lang_mode = defs.get("language_mode", "auto_ip")
        direct_probe_enabled = bool(db.get_setting("direct_ip_probe_enabled", True))
        if lang_mode == "auto_ip" and direct_probe_enabled:
            ip_lang, ip_tz = profile_defaults.resolve_ip_locale(
                allow_cached_direct_ip=True,
                allow_stale_direct_ip=True,
                allow_live_direct_ip=not bool(os.environ.get("PYTEST_CURRENT_TEST")),
                direct_cache_max_age=300.0,
                direct_probe_timeout=1.8,
            )
            if locale_auto_flag:
                effective_language = ip_lang or effective_language
                effective_timezone = ip_tz or effective_timezone
                if ip_lang or ip_tz:
                    resolved_auto_locale = (effective_language, effective_timezone)
            else:
                effective_language = effective_language or ip_lang
                effective_timezone = effective_timezone or ip_tz
        elif lang_mode == "fixed":
            if defs.get("browser_language"):
                effective_language = effective_language or str(defs["browser_language"])
            if not effective_timezone and direct_probe_enabled:
                _, ip_tz = profile_defaults.resolve_ip_locale(
                    allow_cached_direct_ip=True,
                    allow_stale_direct_ip=True,
                    allow_live_direct_ip=not bool(os.environ.get("PYTEST_CURRENT_TEST")),
                    direct_cache_max_age=300.0,
                    direct_probe_timeout=1.8,
                )
                effective_timezone = ip_tz or effective_timezone

    geolocation_coords: tuple[float, float, float] | None = None
    if effective_geolocation == "custom":
        lat = profile["geolocation_latitude"]
        lon = profile["geolocation_longitude"]
        if lat is None or lon is None:
            close_bridge(session_id)
            raise LaunchError("INVALID_GEOLOCATION", "自定义定位模式必须填写经度和纬度", 422)
        acc = float(profile["geolocation_accuracy"] or 25.0)
        geolocation_coords = (float(lat), float(lon), acc)
    elif effective_geolocation == "auto" and proxy:
        geolocation_coords = geoip.coordinates_for_profile_proxy(proxy, profile_id)
    elif effective_geolocation == "auto" and not proxy:
        from .. import proxy_checker as _proxy_checker

        cached_direct = _proxy_checker.cached_direct_ip(max_age=300.0)
        if cached_direct:
            geolocation_coords = geoip.coordinates_for_profile_proxy(cached_direct, profile_id)

    webrtc_policy = profile["webrtc_policy"] or "standard"
    webrtc_public_ip = ""
    if webrtc_policy == "proxy":
        custom_webrtc_ip = (
            str(profile["webrtc_public_ip"] or "").strip()
            if "webrtc_public_ip" in profile.keys()
            else ""
        )
        if custom_webrtc_ip:
            webrtc_public_ip = custom_webrtc_ip
        elif proxy:
            candidate_ip = (proxy.get("exit_ip") or "").strip()
            if candidate_ip:
                webrtc_public_ip = candidate_ip
    startup_urls = json.loads(profile["startup_urls"] or "[]")
    hibernated_tabs_raw = json.loads(profile["hibernated_tabs"] or "[]") if profile["hibernated_at"] else []
    restored_hib_urls = []
    for tab in hibernated_tabs_raw:
        if not isinstance(tab, dict):
            continue
        try:
            restored_hib_urls.extend(config.validate_startup_urls([tab.get("url")]))
        except ValueError:
            # One unsupported tab must not make the entire profile unlaunchable.
            continue
    effective_custom_urls = (
        startup_urls
        if profile["startup_page"] == "custom"
        else restored_hib_urls
    )
    pending_session_cookies = cookie_store.prepare_profile_cookies_for_launch(profile_dir)
    # Chromium rejects multiple command-line targets in headless mode. Reuse
    # the existing post-connect path for these and for larger saved tab sets.
    needs_tab_restore = profile["startup_page"] != "restore" and (
        (headless and len(effective_custom_urls) > 1) or len(effective_custom_urls) > config.MAX_STARTUP_URLS
    )
    deferred_startup_urls = list(effective_custom_urls) if pending_session_cookies or needs_tab_restore else []
    restoring_saved_tabs = bool(deferred_startup_urls and restored_hib_urls and profile["startup_page"] != "custom")

    try:
        if deferred_startup_urls and profile["startup_page"] == "custom":
            deferred_startup_urls = config.validate_startup_urls(deferred_startup_urls)
        front_pid = _facade("capture_frontmost_pid", capture_frontmost_pid)() if (background and not headless) else 0
        try:
            tr_cfg = translator.get_translate_config()
            native_tr_on = bool(tr_cfg.get("enabled", True))
            native_tr_lang = str(tr_cfg.get("target_lang") or "zh-CN")
            if native_tr_on:
                gw_port = translator.ensure_translate_gateway()
                native_tr_token = translator.get_translate_token(profile_id)
                native_tr_url = translator.native_translate_script_url(port=gw_port, profile_id=profile_id)
                native_tr_origin = translator.native_translate_security_origin(port=gw_port)
            else:
                native_tr_token = ""
                native_tr_url = ""
                native_tr_origin = ""
        except Exception:  # noqa: BLE001 - never block browser launch if translate config fails
            native_tr_on = False
            native_tr_lang = "zh-CN"
            native_tr_token = ""
            native_tr_url = ""
            native_tr_origin = ""
        process_env = chromium.launch_environment(effective_timezone, google_api_key=native_tr_token)
        store_gate_active = (
            not headless
            and not restored_hib_urls
            and config.OPEN_MANAGER
            and ecommerce_ops.should_open_store_gate_by_id(profile_id)
        )
        open_workbench = store_gate_active or (
            not headless
            and not restored_hib_urls
            and config.OPEN_MANAGER
            and profile["startup_page"] == "default"
            and launch_settings["open_manager_on_launch"]
        )
        workbench_button_url = chromium.workbench_url(session_id)
        eff_dock_badge, eff_toolbar_label, eff_badge_color = derive_profile_badges(profile, window_seq)
        effective_chromium_ua = profile["chromium_user_agent"]
        if not profile["chromium_version"] and effective_chromium_ua:
            try:
                _, resolved_ver, _ = chromium.resolve_build("")
                effective_chromium_ua = chromium.sync_auto_kernel_user_agent(
                    effective_chromium_ua, resolved_ver
                )
            except Exception:  # noqa: BLE001 - defer resolution error to prepare_launch
                pass
        command, browser_version = chromium.prepare_launch(
            profile_dir,
            profile["local_fonts"],
            headless,
            chromium_version=profile["chromium_version"],
            chromium_user_agent=effective_chromium_ua,
            proxy_server=proxy_server,
            open_dashboard=config.OPEN_MANAGER and profile["startup_page"] == "dashboard",
            workbench_session=session_id if open_workbench else None,
            workbench_button_url=workbench_button_url,
            block_images=bool(profile["block_images"]),
            chromium_js_heap_mb=profile["chromium_js_heap_mb"],
            chromium_mute_audio=bool(profile["chromium_mute_audio"]),
            chromium_renderer_limit=profile["chromium_renderer_limit"],
            media_capture=profile["media_capture"],
            geolocation=effective_geolocation,
            hardware_reporting=profile["hardware_reporting"],
            canvas_readback=profile["canvas_readback"],
            webgl_debug_info=profile["webgl_debug_info"],
            browser_language=effective_language,
            browser_window_size=profile["browser_window_size"],
            chromium_screen=profile["chromium_screen"],
            chromium_platform=profile["chromium_platform"],
            chromium_webgl=profile["chromium_webgl"],
            canvas_noise_seed=chromium.canvas_noise_seed(profile["id"]) if profile["chromium_canvas_noise"] else 0,
            client_rects_noise_seed=(
                chromium.client_rects_noise_seed(profile["id"])
                if (profile["chromium_canvas_noise"] or profile["chromium_audio_noise"])
                else 0
            ),
            audio_noise_seed=chromium.audio_noise_seed(profile["id"]) if profile["chromium_audio_noise"] else 0,
            hardware_concurrency=profile["chromium_hardware_concurrency"],
            device_memory=profile["chromium_device_memory"],
            hardware_seed=chromium.hardware_seed(profile["id"]),
            geolocation_coords=geolocation_coords,
            webrtc_policy=webrtc_policy,
            webrtc_public_ip=webrtc_public_ip,
            restore_last_session=profile["startup_page"] == "restore",
            startup_urls=(
                ()
                if store_gate_active
                else (effective_custom_urls if (effective_custom_urls and not deferred_startup_urls) else ())
            ),
            extension_dirs=extensions.paths_for(planned_ext_ids, engine="chromium"),
            dock_badge=eff_dock_badge,
            profile_label=eff_toolbar_label,
            badge_color=eff_badge_color,
            port_scan_protection=bool(launch_settings["port_scan_protection"]),
            port_scan_allowlist=str(launch_settings["port_scan_allowlist"] or ""),
            widevine_cdm_mode=str(launch_settings["widevine_cdm_mode"] or "off"),
            widevine_cdm_path=str(launch_settings["widevine_cdm_path"] or ""),
            speech_factory_only=bool(profile["chromium_speech_factory_only"]) if "chromium_speech_factory_only" in profile.keys() else False,
            do_not_track=str(profile["chromium_do_not_track"] or "default") if "chromium_do_not_track" in profile.keys() else "default",
            gpu_mode=str(profile["chromium_gpu_mode"] or "default") if "chromium_gpu_mode" in profile.keys() else "default",
            quit_on_last_window_close=bool(launch_settings["quit_on_last_window_close"]) and not (
                sys.platform == "darwin" and bool(team_sync.get_public_config().get("enabled"))
            ),
            keep_background_active=bool(launch_settings["keep_background_windows_active"]),
            show_bookmark_bar=bool(profile_defaults.get_profile_defaults().get("show_bookmark_bar", True)),
            native_translate_enabled=native_tr_on,
            native_translate_target_lang=native_tr_lang,
            native_translate_script_url=native_tr_url,
            native_translate_security_origin=native_tr_origin,
        )
    except BlockingIOError as exc:
        close_bridge(session_id)
        raise LaunchError("PROFILE_LOCKED", str(exc)) from exc
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        close_bridge(session_id)
        raise LaunchError("CHROMIUM_UNAVAILABLE", f"无法启动 Moltskin Chromium：{exc}", 503) from exc

    if tok:
        try:
            team_sync.validate_launch_lease(profile_id, tok)
        except team_sync.TeamSyncError as exc:
            close_bridge(session_id)
            raise LaunchError(exc.code, exc.message, exc.status) from exc

    # Serialize reservation and PID publication across API, batch, and scheduled launches.
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if backup_store.is_restore_in_progress():
            close_bridge(session_id)
            raise LaunchError("BACKUP_RESTORE_IN_PROGRESS", "备份恢复正在进行，请等待完成后再启动环境", 409)
        current = conn.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if current is None:
            close_bridge(session_id)
            raise LaunchError("PROFILE_NOT_FOUND", "环境不存在", 404)
        if _active_session(conn, profile_id):
            close_bridge(session_id)
            raise LaunchError("PROFILE_LOCKED", "该环境正在启动或运行")
        launch_fields = (
            "engine", "chromium_version", "local_fonts", "media_capture", "geolocation",
            "geolocation_latitude", "geolocation_longitude", "geolocation_accuracy", "webrtc_policy", "webrtc_public_ip",
            "headless", "chromium_user_agent", "chromium_js_heap_mb", "chromium_mute_audio",
            "chromium_renderer_limit", "hardware_reporting", "canvas_readback", "webgl_debug_info",
            "proxy_id", "startup_page", "startup_urls", "block_images", "browser_language",
            "browser_timezone", "browser_window_size", "chromium_screen", "chromium_platform",
            "chromium_webgl", "chromium_canvas_noise", "chromium_audio_noise", "chromium_speech_factory_only",
            "chromium_do_not_track", "chromium_gpu_mode",
            "chromium_hardware_concurrency", "chromium_device_memory",
        )
        def _launch_field_changed(key: str) -> bool:
            if current[key] == profile[key]:
                return False
            # A background proxy check syncing an auto-following profile's locale/timezone
            # to the same resolved IP locale must not falsely abort launch with PROFILE_CHANGED.
            if (
                key in ("browser_language", "browser_timezone")
                and locale_auto_flag
                and bool(current["locale_auto"] if "locale_auto" in current.keys() else 1)
                and resolved_auto_locale is not None
                and current[key] in ("", resolved_auto_locale[0 if key == "browser_language" else 1])
            ):
                return False
            return True

        if any(_launch_field_changed(k) for k in launch_fields):
            close_bridge(session_id)
            raise LaunchError("PROFILE_CHANGED", "环境设置已更新，请重新启动")
        if proxy:
            endpoint = conn.execute("SELECT * FROM proxies WHERE id=?", (current["proxy_id"],)).fetchone()
            if (
                not endpoint
                or any(endpoint[k] != proxy[k] for k in ("host", "port", "protocol", "username"))
                or endpoint["password"] != proxy.get("_raw_password")
                or endpoint["status"] in ("failed", "mismatch")
            ):
                close_bridge(session_id)
                raise LaunchError("PROFILE_CHANGED", "指定代理已更新，请重新启动")
        if _chromium_directory(current) != profile_dir:
            close_bridge(session_id)
            raise LaunchError("INVALID_PROFILE_DIRECTORY", "环境目录已变更，请检查数据目录。")
        if _enabled_extension_ids(conn, profile_id) != planned_ext_ids:
            close_bridge(session_id)
            raise LaunchError("PROFILE_CHANGED", "环境扩展设置已更新，请重新启动")

        try:
            ecommerce_ops.check_pre_launch_store_guard(conn, current, proxy)
            ai_web_ops.check_pre_launch_ai_guard(conn, current, proxy)
        except LaunchError:
            close_bridge(session_id)
            raise

        try:
            chromium.check_profile_version(profile_dir, browser_version, current["browser_version"])
        except (ValueError, OSError) as exc:
            close_bridge(session_id)
            raise LaunchError("CHROMIUM_PROFILE_VERSION", str(exc), 409) from exc

        active_count = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE state IN ('starting','running','stopping')"
        ).fetchone()["n"]
        limits = db.get_settings({"max_concurrent": 10, "daily_open_limit": 20000}, conn=conn)
        max_concurrent = int(limits["max_concurrent"])
        if active_count >= max_concurrent:
            close_bridge(session_id)
            raise LaunchError(
                "MAX_CONCURRENCY",
                f"已达到并发上限（{max_concurrent}），请先关闭其他环境",
                429,
            )

        daily_limit = int(limits["daily_open_limit"])
        if daily_limit > 0:
            opened_today = db.count_launches_since(conn, db.today_start_utc())
            if opened_today >= daily_limit:
                close_bridge(session_id)
                raise LaunchError(
                    "DAILY_LIMIT",
                    f"今日打开次数已达上限（{daily_limit}），可在设置中调整",
                    429,
                )

        conn.execute(
            "INSERT INTO sessions(id, profile_id, state, started_at, browser_version) VALUES (?, ?, 'starting', ?, ?)",
            (session_id, profile_id, db.now(), browser_version),
        )
        conn.execute(
            "INSERT INTO session_runtime(session_id, owner_pid, lease_hash, bridge_port, proxy_hash) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, os.getpid(), team_sync.session_lease_hash(session_id, pending.token),
             bridge.port if bridge else 0, _proxy_hash(endpoint) if bridge else ""),
        )
        conn.execute(
            "UPDATE profiles SET status='running', last_session_id=?, last_opened_at=?, "
            "open_count=COALESCE(open_count, 0) + 1, updated_at=? WHERE id=?",
            (session_id, db.now(), db.now(), profile_id),
        )
        try:
            profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            for _arg in command:
                if _arg.startswith("--moltskin-media-devices="):
                    chromium.persist_profile_media_chassis_pin(
                        profile_dir,
                        target_family=chromium._platform_family(current["chromium_platform"]),
                        chromium_screen=current["chromium_screen"],
                        chromium_webgl=current["chromium_webgl"],
                        resolved_mode=_arg.split("=", 1)[1],
                    )
                    break
            (profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
            if current["startup_page"] != "restore":
                _clear_crash_exit_type(profile_dir)
            bm_rows = conn.execute(
                "SELECT id, title, url, folder FROM bookmarks "
                "WHERE group_id IS NULL OR group_id=? ORDER BY sort_order, created_at",
                (current["group_id"],),
            ).fetchall()
            if bm_rows:
                bookmarks_warmup.sync_bookmarks_to_chromium_profile(
                    profile_dir, [dict(r) for r in bm_rows]
                )
            with log_path.open("w", encoding="utf-8") as log_handle:
                preview = {
                    key: current[key]
                    for key in ("preview_platform", "preview_platform_version", "preview_architecture")
                }
                if any(preview.values()):
                    print(json.dumps({"saved_local_compatibility_preview": preview}), file=log_handle, flush=True)
                proc = subprocess.Popen(
                    command,
                    cwd=config.ROOT,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    env=process_env,
                    **host_platform.process_start_kwargs(),
                )
                pending.child = (session_id, proc)
                if bridge is not None:
                    bridge.bind_browser(proc.pid)
        except (OSError, ProxyBridgeError) as exc:
            close_bridge(session_id)
            raise LaunchError("LAUNCH_FAILED", f"无法启动浏览器进程：{exc}", 500) from exc
        conn.execute("UPDATE sessions SET pid=? WHERE id=?", (proc.pid, session_id))

    timeout = float(db.get_setting("launch_timeout_sec", 30))
    deadline = time.time() + timeout
    state = None
    while time.time() < deadline:
        if chromium.owns_lock(profile_dir, proc.pid):
            state = "running"
        if state == "running" or proc.poll() is not None:
            break
        time.sleep(0.1)

    if proc.poll() is not None:
        pending.child = None
        message = f"浏览器在启动完成前退出（{proc.returncode}）"
        with db.session() as conn:
            row = conn.execute("SELECT state FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row and row["state"] in ("stopping", "stopped", "killed"):
            finish_session(session_id, profile_id, "stopped")
            raise LaunchError("LAUNCH_CANCELLED", "启动已取消")
        finish_session(session_id, profile_id, "failed", "LAUNCH_FAILED", message)
        raise LaunchError("LAUNCH_FAILED", message, 500)

    if state != "running":
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        pending.child = None
        host_platform.cleanup_stale_chromium_lock(profile_dir)
        finish_session(session_id, profile_id, "failed", "LAUNCH_TIMEOUT", "启动超时")
        raise LaunchError("LAUNCH_TIMEOUT", f"启动超时（{timeout} 秒）", 504)

    with db.session() as conn:
        started = conn.execute(
            "UPDATE sessions SET state='running', browser_version=? WHERE id=? AND state='starting'",
            (browser_version, session_id),
        ).rowcount
        if started and restoring_saved_tabs:
            conn.execute(
                "UPDATE profiles SET browser_version=? WHERE id=? AND last_session_id=?",
                (browser_version, profile_id, session_id),
            )
        elif started:
            conn.execute(
                "UPDATE profiles SET browser_version=?, hibernated_at=NULL, hibernated_tabs='[]' WHERE id=? AND last_session_id=?",
                (browser_version, profile_id, session_id),
            )
        if started and resolved_auto_locale is not None and (
            resolved_auto_locale[0] != (profile["browser_language"] or "")
            or resolved_auto_locale[1] != (profile["browser_timezone"] or "")
        ):
            conn.execute(
                "UPDATE profiles SET browser_language=?, browser_timezone=? WHERE id=? AND locale_auto=1",
                (resolved_auto_locale[0], resolved_auto_locale[1], profile_id),
            )
    memory_governor.touch_activity(profile_id)

    native_quit_active = (
        not headless
        and "--moltskin-quit-on-last-window-close" in command
    )
    if headless or native_quit_active:
        with _window_watch_lock:
            if headless:
                _headless_sessions.add(session_id)
            if native_quit_active:
                _native_quit_sessions.add(session_id)
    thread_cls(target=monitor_fn, args=(session_id, profile_id, proc, None), daemon=True).start()
    # The monitor now owns final sync and lease release, even if a concurrent
    # stop() won the transition out of "starting" or subsequent UI work fails.
    pending.token = None
    pending.child = None

    if not started:
        raise LaunchError("LAUNCH_CANCELLED", "启动已取消")

    if background and not headless:
        def _keep_background_silent(pid_to_keep: int, browser_pid: int, pdir: Path) -> None:
            if sys.platform == "darwin":
                # On macOS, Dock-minimizing suspends ui::Compositor and forces immediate un-minimize
                # ping-pong whenever live view or screenshots run. Instead, hide via AppKit
                # (NSRunningApplication.hide) so the window stays normal-compositing for 60fps
                # live view & screenshots with zero desktop flash or focus stealing.
                hidden_ticks = 0
                for delay in (0.06, 0.16, 0.28, 0.45):
                    time.sleep(delay)
                    if not os.environ.get("PYTEST_CURRENT_TEST"):
                        if _facade("hide_pid_fast", hide_pid_fast)(browser_pid):
                            hidden_ticks += 1
                    if pid_to_keep > 0:
                        _facade("activate_pid_fast", activate_pid_fast)(pid_to_keep)
                    if hidden_ticks >= 2:
                        break
                return
            restore_fn = _facade("restore_frontmost_pid", restore_frontmost_pid)
            if pid_to_keep > 0:
                restore_fn(pid_to_keep, 0.15)
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                try:
                    cdp.minimize_browser_window(pdir)
                except Exception:  # noqa: BLE001
                    pass
            if pid_to_keep > 0:
                restore_fn(pid_to_keep, 0.35)
                restore_fn(pid_to_keep, 0.70)

        thread_cls(target=_keep_background_silent, args=(front_pid, proc.pid, profile_dir), daemon=True).start()
    elif not headless and not os.environ.get("PYTEST_CURRENT_TEST"):
        def _bring_to_foreground(pdir: Path, pid: int) -> None:
            from .. import window_manager as _wm

            restore_fn = _facade("restore_frontmost_pid", restore_frontmost_pid)
            for delay in (0.18, 0.55):
                time.sleep(delay)
                try:
                    if not _wm.bring_profile_to_front(pdir) and pid > 0:
                        restore_fn(pid, 0.0)
                except Exception:  # noqa: BLE001
                    pass

        thread_cls(target=_bring_to_foreground, args=(profile_dir, proc.pid), daemon=True).start()

    cookie_warnings: list[str] = []
    failed_cookie_count = 0
    if pending_session_cookies or deferred_startup_urls:
        try:
            inject_res = cdp.apply_session_cookies_and_open(
                profile_dir,
                pending_session_cookies,
                deferred_startup_urls,
                timeout=15.0,
            )
            if pending_session_cookies:
                applied_cnt, failed_entries = cookie_store.confirm_pending_result(
                    profile_dir, pending_session_cookies, inject_res
                )
                if failed_entries:
                    failed_cookie_count = len(failed_entries)
                    samples = [
                        f"{e['cookie'].get('domain', '')}/{e['cookie'].get('name', '')}: {str(e.get('reason', ''))[:120]}"
                        for e in failed_entries[:5]
                    ]
                    cookie_warnings.append(
                        f"有 {failed_cookie_count} 条导入的 Cookie 注入失败（已成功 {applied_cnt} 条），已保留在待注入队列中防止丢失"
                    )
                    db.log(
                        "profile.cookie_inject_partial",
                        profile_id,
                        {
                            "session_id": session_id,
                            "applied": applied_cnt,
                            "failed": failed_cookie_count,
                            "samples": samples,
                        },
                        actor=actor,
                    )
            if restoring_saved_tabs:
                with db.session() as conn:
                    conn.execute(
                        "UPDATE profiles SET hibernated_at=NULL, hibernated_tabs='[]' WHERE id=? AND last_session_id=?",
                        (profile_id, session_id),
                    )
        except Exception as exc:  # noqa: BLE001 - fake test binaries without CDP still start cleanly
            if pending_session_cookies:
                cookie_store.record_pending_cookie_errors(
                    profile_dir,
                    [{"cookie": c, "reason": str(exc)[:160]} for c in pending_session_cookies],
                )
                failed_cookie_count = len(pending_session_cookies)
                cookie_warnings.append(
                    f"Cookie 注入失败（{failed_cookie_count} 条待注入 Cookie 已保留，关窗不会覆盖原快照）：{str(exc)[:160]}"
                )
                db.log(
                    "profile.cookie_inject_failed",
                    profile_id,
                    {
                        "session_id": session_id,
                        "pending": failed_cookie_count,
                        "error": str(exc)[:240],
                    },
                    actor=actor,
                )

    thread_cls(
        target=observation.capture_chromium,
        args=(profile_dir, dict(profile), session_id),
        kwargs={"headless": headless, "timeout": 3.0},
        daemon=True,
    ).start()

    if not os.environ.get("PYTEST_CURRENT_TEST"):
        thread_cls(
            target=_auto_autofill_watcher,
            args=(profile_id, profile_dir, proc),
            daemon=True,
        ).start()

    db.log("profile.launch", profile_id, {"session_id": session_id}, actor=actor)
    payload: dict[str, Any] = {
        "session_id": session_id,
        "profile_id": profile_id,
        "state": "running",
        "browser_version": browser_version,
    }
    if cookie_warnings:
        payload["cookie_warnings"] = cookie_warnings
        payload["failed_cookie_count"] = failed_cookie_count
    return payload

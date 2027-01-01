"""BitBrowser Local API profile create / full-update / partial-update workflow."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from .. import (
    chromium_presets,
    config,
    cookies as cookie_store,
    db,
    default_browser,
    geoip,
)
from ..secret_store import encrypt
from .schema import (
    ProfileACLDeniedError,
    _assert_profile_allowed,
    _err,
    _extract_startup_urls,
    _ok,
    _parse_bitbrowser_fingerprint_config,
    _profile_base_query,
    _profile_seq_map,
    _resolve_or_create_group,
    _resolve_or_create_proxy,
    _resolve_profile,
    serialize_bitbrowser_profile,
)


def op_browser_update(
    payload: dict[str, Any] | None = None,
    *,
    partial: bool = False,
    allowed_profile_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Create a profile (when ``id``/``ids`` omitted) or update existing profile(s)."""
    body = payload if isinstance(payload, dict) else {}
    ts = db.now()

    target_refs: list[Any] = []
    if partial and isinstance(body.get("ids"), list) and body["ids"]:
        target_refs = list(body["ids"])
    elif body.get("id") not in (None, ""):
        target_refs = [body["id"]]

    if not target_refs and allowed_profile_ids is not None:
        raise ProfileACLDeniedError("", "当前受限环境白名单 token 不允许创建新环境")

    urls, url_err = _extract_startup_urls(body)
    if url_err:
        return _err(url_err)

    fp_updates, fp_hints, fp_err = _parse_bitbrowser_fingerprint_config(body.get("browserFingerPrint"))
    if fp_err:
        return _err(fp_err)
    custom_ua = str(fp_updates.get("chromium_user_agent") or "").strip()

    parsed_cookies: list[dict[str, Any]] | None = None
    if body.get("cookie") not in (None, "", []):
        try:
            parsed_cookies, _ = cookie_store.parse_payload(body.get("cookie"))
        except cookie_store.CookieImportError as exc:
            return _err(f"Cookie 格式无效：{exc}")

    # Create new profile when no id/ids specified
    if not target_refs:
        raw_name = str(body.get("name") or "").strip()[:120] or f"BitAPI-{uuid.uuid4().hex[:6]}"
        with db.session() as conn:
            profile_limit = int(db.get_setting("profile_limit", 200) or 0)
            cur_cnt = default_browser.count_user_profiles(conn)
            if profile_limit > 0 and cur_cnt >= profile_limit:
                return _err(f"已达环境数量上限（{profile_limit}）")

            group_id = _resolve_or_create_group(
                conn,
                str(body.get("groupId") or "").strip(),
                str(body.get("groupName") or "").strip(),
                ts,
            )
            proxy_id, _, px_err = _resolve_or_create_proxy(conn, body, ts)
            if px_err:
                conn.rollback()
                return _err(px_err)

            px_country = ""
            px_tz = ""
            if proxy_id:
                p_geo = conn.execute("SELECT country, timezone FROM proxies WHERE id=?", (proxy_id,)).fetchone()
                if p_geo is not None:
                    px_country = p_geo["country"] or ""
                    px_tz = p_geo["timezone"] or ""

            try:
                existing_hw = chromium_presets.load_existing_hardware_signatures(conn)
                target_os = chromium_presets.infer_os_family(custom_ua) or str(fp_hints.get("os_family") or "auto")
                preset = chromium_presets.generate_chromium_preset(
                    target_os,
                    proxy_country=px_country,
                    proxy_timezone=px_tz,
                    exclude_signatures=existing_hw or None,
                    ua_versions=fp_hints.get("ua_versions"),
                )
            except ValueError as exc:
                conn.rollback()
                return _err(str(exc))

            profile_id = f"pf_{uuid.uuid4().hex[:12]}"
            final_name = db.available_profile_name(conn, raw_name)
            user_data_dir = config.PROFILES_DIR / profile_id
            user_data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

            acc_user = str(body.get("userName") or "").strip()[:160]
            acc_pass = str(body.get("password") or "")[:512]
            totp_raw = str(body.get("faSecretKey") or "").strip()[:512]
            remark = str(body.get("remark") or "")
            eff_tz = str(fp_updates.get("browser_timezone") or px_tz)
            eff_lang = str(fp_updates.get("browser_language") or (geoip.locale_for_country(px_country) or "" if px_country else ""))
            eff_locale_auto = int(fp_updates.get("locale_auto", 0 if ("browser_language" in fp_updates or "browser_timezone" in fp_updates) else 1))
            startup_urls = urls or []

            from .. import profile_defaults

            matched_kernel = (
                str(preset.get("matched_chromium_version") or "")
                if (fp_hints.get("ua_versions") and preset.get("ua_version_matched_kernel"))
                else ""
            )
            policies = profile_defaults.normalize_new_profile_policies(
                has_proxy=bool(proxy_id),
                webrtc_policy=fp_updates.get("webrtc_policy"),
                explicit_webrtc="webrtc_policy" in fp_updates,
                geolocation=fp_updates.get("geolocation") or preset.get("geolocation"),
                explicit_geolocation="geolocation" in fp_updates,
                can_auto_geo=profile_defaults.can_auto_geolocation(chromium_version=matched_kernel),
                chromium_user_agent=custom_ua or str(preset.get("chromium_user_agent") or ""),
                explicit_user_agent=bool(custom_ua or matched_kernel),
                cross_os_simulated=bool(preset.get("cross_os_simulated")),
                local_fonts=fp_updates.get("local_fonts"),
            )
            eff_local_fonts = policies["local_fonts"]
            eff_webrtc = policies["webrtc_policy"]
            eff_webrtc_public_ip = str(fp_updates.get("webrtc_public_ip") or "")
            eff_canvas_noise = int(fp_updates.get("chromium_canvas_noise", int(policies["chromium_canvas_noise"])))
            eff_audio_noise = int(fp_updates.get("chromium_audio_noise", int(policies["chromium_audio_noise"])))
            eff_ua = policies["chromium_user_agent"]
            eff_platform = str(preset.get("chromium_platform") or "")
            eff_webgl = str(preset.get("chromium_webgl") or "")
            eff_cores = int(fp_updates.get("chromium_hardware_concurrency") or preset.get("chromium_hardware_concurrency") or 0)
            if chromium_presets.compatibility_error(eff_platform, eff_webgl, hardware_concurrency=eff_cores, user_agent=eff_ua):
                eff_cores = int(preset.get("chromium_hardware_concurrency") or 0)
            eff_mem = int(fp_updates.get("chromium_device_memory") or preset.get("chromium_device_memory") or 0)
            eff_window_size = str(fp_updates.get("browser_window_size") or preset.get("browser_window_size") or "")
            if chromium_presets.compatibility_error(
                eff_platform,
                eff_webgl,
                chromium_screen=str(preset.get("chromium_screen") or ""),
                browser_window_size=eff_window_size,
            ):
                eff_window_size = str(preset.get("browser_window_size") or "")
            eff_geo = str(policies["geolocation"])
            eff_geo_lat = fp_updates.get("geolocation_latitude")
            eff_geo_lon = fp_updates.get("geolocation_longitude")
            eff_webgl_debug = str(fp_updates.get("webgl_debug_info") or "standard")
            eff_dnt = str(fp_updates.get("chromium_do_not_track") or "default")
            eff_gpu_mode = str(fp_updates.get("chromium_gpu_mode") or "default")
            eff_chromium_version = matched_kernel

            conn.execute(
                "INSERT INTO profiles(id, name, group_id, proxy_id, tags, remark, os, "
                "fingerprint, user_data_dir, headless, status, created_at, updated_at, "
                "engine, chromium_version, local_fonts, media_capture, geolocation, geolocation_latitude, geolocation_longitude, "
                "webrtc_policy, webrtc_public_ip, webgl_debug_info, "
                "startup_page, startup_urls, block_images, "
                "social_platform, account_username, account_password, totp_secret, "
                "chromium_hardware_concurrency, chromium_device_memory, "
                "browser_language, browser_timezone, locale_auto, browser_window_size, chromium_screen, "
                "chromium_platform, chromium_webgl, chromium_canvas_noise, chromium_audio_noise, "
                "chromium_do_not_track, chromium_gpu_mode, chromium_user_agent) "
                "VALUES (?, ?, ?, ?, '[]', ?, 'native', '{}', ?, 0, 'ready', ?, ?, 'chromium', ?, "
                "?, 'standard', ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    profile_id,
                    final_name,
                    group_id,
                    proxy_id,
                    remark,
                    str(user_data_dir),
                    ts,
                    ts,
                    eff_chromium_version,
                    eff_local_fonts,
                    eff_geo,
                    eff_geo_lat,
                    eff_geo_lon,
                    eff_webrtc,
                    eff_webrtc_public_ip,
                    eff_webgl_debug,
                    "custom" if startup_urls else "default",
                    json.dumps(startup_urls, ensure_ascii=False),
                    acc_user,
                    encrypt(acc_pass) or "" if acc_pass else "",
                    encrypt(totp_raw) or "" if totp_raw else "",
                    eff_cores,
                    eff_mem,
                    eff_lang,
                    eff_tz,
                    eff_locale_auto,
                    eff_window_size,
                    preset.get("chromium_screen") or "",
                    eff_platform,
                    eff_webgl,
                    eff_canvas_noise,
                    eff_audio_noise,
                    eff_dnt,
                    eff_gpu_mode,
                    eff_ua,
                ),
            )
            db.mount_default_extensions(conn, profile_id)
            if parsed_cookies:
                cookie_store.write_cookies(user_data_dir, parsed_cookies, mode="replace", engine="chromium")
            row = conn.execute(_profile_base_query() + " WHERE p.id=?", (profile_id,)).fetchone()
            seq = _profile_seq_map(conn).get(profile_id, 1)

        db.log("compat.bitbrowser.create", profile_id, {"name": final_name})
        return _ok(serialize_bitbrowser_profile(row, seq=seq))

    # Update existing profile(s)
    updated_items: list[dict[str, Any]] = []
    with db.session() as conn:
        resolved_rows: list[sqlite3.Row] = []
        for ref in target_refs:
            row = _resolve_profile(conn, ref)
            if row is None:
                return _err(f"窗口不存在：{ref}")
            _assert_profile_allowed(str(row["id"]), allowed_profile_ids)
            resolved_rows.append(row)

        # Reject the whole batch before any mutation (proxy/group rows, profile
        # UPDATEs): db.session() commits on normal exit, so returning an error
        # from inside the loop below would leave earlier rows committed.
        if parsed_cookies:
            for row in resolved_rows:
                if row["status"] == "running":
                    return _err("窗口正在运行，无法直接写入 Cookie（请先关闭窗口）")

        per_row_fp: dict[str, dict[str, Any]] = {}
        if fp_updates or fp_hints.get("ua_versions"):
            for row in resolved_rows:
                pid = str(row["id"])
                row_fp = dict(fp_updates)
                if fp_hints.get("ua_versions") and "chromium_user_agent" not in row_fp:
                    inferred_os = (
                        str(fp_hints.get("os_family") or "")
                        or chromium_presets.infer_os_family(str(row["chromium_platform"] or ""))
                        or chromium_presets.infer_os_family(str(row["chromium_user_agent"] or ""))
                        or "auto"
                    )
                    rand_preset = chromium_presets.generate_chromium_preset(
                        inferred_os,
                        ua_versions=fp_hints["ua_versions"],
                    )
                    if rand_preset.get("ua_version_matched_kernel") and rand_preset.get("matched_chromium_version"):
                        row_fp["chromium_version"] = str(rand_preset["matched_chromium_version"])
                        row_fp["chromium_user_agent"] = rand_preset["chromium_user_agent"]
                next_plat = str(row["chromium_platform"] or "")
                next_webgl = str(row["chromium_webgl"] or "")
                next_cores = int(row_fp.get("chromium_hardware_concurrency", row["chromium_hardware_concurrency"] or 0))
                next_ua = str(row_fp.get("chromium_user_agent", row["chromium_user_agent"] or ""))
                next_screen = str(row["chromium_screen"] or "")
                next_win = str(row_fp.get("browser_window_size", row["browser_window_size"] or ""))
                if err_msg := chromium_presets.compatibility_error(
                    next_plat,
                    next_webgl,
                    hardware_concurrency=next_cores,
                    user_agent=next_ua,
                    chromium_screen=next_screen,
                    browser_window_size=next_win,
                ):
                    return _err(err_msg)
                per_row_fp[pid] = row_fp

        proxy_id, should_update_proxy, px_err = _resolve_or_create_proxy(conn, body, ts)
        if px_err:
            return _err(px_err)
        group_touched = "groupId" in body or "groupName" in body
        group_id = (
            _resolve_or_create_group(
                conn,
                str(body.get("groupId") or "").strip(),
                str(body.get("groupName") or "").strip(),
                ts,
            )
            if group_touched
            else None
        )

        for row in resolved_rows:
            pid = str(row["id"])
            sets: list[str] = ["updated_at=?"]
            params: list[Any] = [ts]

            if "name" in body and str(body["name"] or "").strip():
                sets.append("name=?")
                params.append(str(body["name"]).strip()[:120])
            if "remark" in body:
                sets.append("remark=?")
                params.append(str(body.get("remark") or ""))
            if group_touched:
                sets.append("group_id=?")
                params.append(group_id)
            if should_update_proxy:
                sets.append("proxy_id=?")
                params.append(proxy_id)
            if "userName" in body:
                sets.append("account_username=?")
                params.append(str(body.get("userName") or "").strip()[:160])
            if "password" in body and body.get("password"):
                sets.append("account_password=?")
                params.append(encrypt(str(body["password"])[:512]) or "")
            if "faSecretKey" in body and body.get("faSecretKey"):
                sets.append("totp_secret=?")
                params.append(encrypt(str(body["faSecretKey"]).strip()[:512]) or "")
            if urls is not None:
                sets.append("startup_urls=?")
                params.append(json.dumps(urls, ensure_ascii=False))
                sets.append("startup_page=?")
                params.append("custom" if urls else "default")
            for col_name, col_val in per_row_fp.get(pid, {}).items():
                sets.append(f"{col_name}=?")
                params.append(col_val)

            params.append(pid)
            conn.execute(f"UPDATE profiles SET {', '.join(sets)} WHERE id=?", params)

            if parsed_cookies:
                udir = Path(row["user_data_dir"] or (config.PROFILES_DIR / pid))
                udir.mkdir(mode=0o700, parents=True, exist_ok=True)
                cookie_store.write_cookies(udir, parsed_cookies, mode="replace", engine="chromium")

            fresh = conn.execute(_profile_base_query() + " WHERE p.id=?", (pid,)).fetchone()
            seq = _profile_seq_map(conn).get(pid, 1)
            updated_items.append(serialize_bitbrowser_profile(fresh, seq=seq))

    db.log("compat.bitbrowser.update", updated_items[0]["id"] if updated_items else None, {"count": len(updated_items)})
    if partial and len(updated_items) > 1:
        return _ok({"updated": len(updated_items), "list": updated_items})
    return _ok(updated_items[0] if updated_items else None)

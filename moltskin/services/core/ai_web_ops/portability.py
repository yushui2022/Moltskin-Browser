"""Portable AI environment bundle export & import (fingerprint + guard + proxy + cookies)."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from .. import chromium_presets, config, db, secret_store, social_accounts
from .catalog import (
    AI_WEB_CATALOG,
    AI_WEB_GROUP_NAME,
    _build_hardened_bundle,
    _ensure_ai_table,
    _primary_ai_platform,
)


def _infer_ai_platform_from_any(item: dict[str, Any], fallback: str = "claude") -> str:
    guard = item.get("ai_guard") if isinstance(item.get("ai_guard"), dict) else {}
    for cand in (guard.get("platform"), item.get("platform"), item.get("social_platform")):
        for p in social_accounts.parse_platforms(str(cand or "")):
            if p in AI_WEB_CATALOG:
                return p
    hay_parts = [str(item.get("name") or "")]
    for u in item.get("startup_urls") or []:
        hay_parts.append(str(u))
    for ck in (item.get("cookies") or [])[:40]:
        if isinstance(ck, dict):
            hay_parts.append(str(ck.get("domain") or ""))
    hay = " ".join(hay_parts).lower()
    for key, needles in (
        ("claude", ("claude", "anthropic")),
        ("chatgpt", ("chatgpt", "openai")),
        ("gemini", ("gemini",)),
        ("grok", ("grok", "x.ai")),
        ("perplexity", ("perplexity",)),
        ("deepseek", ("deepseek",)),
    ):
        if any(n in hay for n in needles):
            return key
    return fallback if fallback in AI_WEB_CATALOG else "claude"


def _exportable_profile_cookies(row: sqlite3.Row) -> list[dict[str, Any]]:
    from .. import cdp, cookies as cookie_store

    raw_items: list[dict[str, Any]] = []
    pdir = config.stored_profile_directory(row["id"], row["user_data_dir"])
    if row["status"] == "running":
        try:
            raw_items = cdp.export_live_cookies(pdir)
        except Exception:  # noqa: BLE001
            raw_items = []
    if not raw_items:
        try:
            raw_items = cookie_store.read_cookies(pdir, engine="chromium")
        except Exception:  # noqa: BLE001
            raw_items = []
    return [
        c
        for c in raw_items
        if isinstance(c, dict)
        and not (c.get("partitionKey") or c.get("isPartitionedAttributeSet") or c.get("originAttributes"))
    ]


def export_ai_environments(
    *,
    profile_ids: list[str] | None = None,
    platform: str = "all",
    include_proxy_secret: bool = True,
    include_cookies: bool = True,
) -> dict[str, Any]:
    """Export 1:1 portable AI environment bundle (fingerprint + AI guard + proxy + optional cookies)."""
    with db.session() as conn:
        _ensure_ai_table(conn)
        rows = conn.execute(
            """
            SELECT p.*,
                   g.name AS group_name,
                   px.name AS proxy_name,
                   px.protocol AS proxy_protocol,
                   px.host AS proxy_host,
                   px.port AS proxy_port,
                   px.username AS proxy_username,
                   px.password AS proxy_password,
                   px.exit_ip AS proxy_exit_ip,
                   px.country AS proxy_country,
                   px.timezone AS proxy_timezone,
                   px.status AS proxy_status,
                   aw.platform AS ai_platform,
                   aw.fp_mode AS ai_fp_mode,
                   aw.ip_lock AS ai_ip_lock,
                   aw.locked_exit_ip AS ai_locked_exit_ip,
                   aw.hardware_label AS ai_hardware_label,
                   aw.last_ip_type AS ai_last_ip_type,
                   aw.last_isp_org AS ai_last_isp_org
              FROM profiles p
              LEFT JOIN groups g ON g.id = p.group_id
              LEFT JOIN proxies px ON px.id = p.proxy_id
              LEFT JOIN ai_web_guards aw ON aw.profile_id = p.id
             ORDER BY CASE WHEN p.sort_order > 0 THEN 0 ELSE 1 END, p.sort_order ASC, p.created_at ASC, p.id ASC
            """
        ).fetchall()

    id_filter = {str(x).strip() for x in (profile_ids or []) if str(x).strip()}
    environments: list[dict[str, Any]] = []

    for r in rows:
        if id_filter and r["id"] not in id_filter:
            continue
        plats = social_accounts.parse_platforms(r["social_platform"] or "")
        ai_plats = [k for k in plats if k in AI_WEB_CATALOG]
        if not id_filter and not ai_plats and not r["ai_platform"]:
            continue
        plat_key = _primary_ai_platform(r["social_platform"] or "", r["ai_platform"] or "")
        if not id_filter and platform and platform != "all" and plat_key != platform and platform not in ai_plats:
            continue

        fp_mode = str(r["ai_fp_mode"] or ("isolated_persona" if int(r["chromium_canvas_noise"] or 0) else "pure_native"))
        proxy_obj = None
        if r["proxy_id"] and r["proxy_host"] and r["proxy_port"]:
            raw_pw = ""
            if include_proxy_secret and r["proxy_password"]:
                try:
                    raw_pw = secret_store.decrypt(r["proxy_password"]) or ""
                except Exception:  # noqa: BLE001
                    raw_pw = ""
            proxy_obj = {
                "name": r["proxy_name"] or f"{r['proxy_host']}:{r['proxy_port']}",
                "protocol": r["proxy_protocol"] or "http",
                "host": r["proxy_host"],
                "port": int(r["proxy_port"]),
                "username": r["proxy_username"] or "",
                "password": raw_pw,
                "exit_ip": r["proxy_exit_ip"] or "",
                "country": r["proxy_country"] or "",
                "timezone": r["proxy_timezone"] or "",
                "status": r["proxy_status"] or "unchecked",
            }

        cookies_out = _exportable_profile_cookies(r) if include_cookies else []
        try:
            startup_urls = json.loads(r["startup_urls"] or "[]")
        except Exception:  # noqa: BLE001
            startup_urls = [AI_WEB_CATALOG[plat_key]["url"]]
        try:
            tags = json.loads(r["tags"] or "[]")
        except Exception:  # noqa: BLE001
            tags = []

        environments.append(
            {
                "name": r["name"],
                "social_platform": r["social_platform"] or plat_key,
                "group": r["group_name"] or AI_WEB_GROUP_NAME,
                "tags": tags,
                "remark": r["remark"] or "",
                "chromium_version": r["chromium_version"] or "",
                "chromium_user_agent": r["chromium_user_agent"] or "",
                "chromium_platform": r["chromium_platform"] or "",
                "chromium_webgl": r["chromium_webgl"] or "",
                "chromium_screen": r["chromium_screen"] or "",
                "browser_window_size": r["browser_window_size"] or "",
                "browser_language": r["browser_language"] or "",
                "browser_timezone": r["browser_timezone"] or "",
                "locale_auto": bool(int(r["locale_auto"] if r["locale_auto"] is not None else 1)),
                "local_fonts": r["local_fonts"] or "standard",
                "media_capture": r["media_capture"] or "standard",
                "geolocation": r["geolocation"] or "auto",
                "geolocation_latitude": r["geolocation_latitude"],
                "geolocation_longitude": r["geolocation_longitude"],
                "geolocation_accuracy": float(r["geolocation_accuracy"] or 0),
                "webrtc_policy": r["webrtc_policy"] or ("proxy" if proxy_obj else "standard"),
                "hardware_reporting": r["hardware_reporting"] or "standard",
                "canvas_readback": r["canvas_readback"] or "standard",
                "webgl_debug_info": r["webgl_debug_info"] or "standard",
                "chromium_js_heap_mb": int(r["chromium_js_heap_mb"] or 0),
                "chromium_mute_audio": bool(r["chromium_mute_audio"]),
                "chromium_renderer_limit": int(r["chromium_renderer_limit"] or 0),
                "chromium_hardware_concurrency": int(r["chromium_hardware_concurrency"] or 0),
                "chromium_device_memory": int(r["chromium_device_memory"] or 0),
                "chromium_canvas_noise": bool(r["chromium_canvas_noise"]),
                "chromium_audio_noise": bool(r["chromium_audio_noise"]),
                "startup_page": r["startup_page"] or "custom",
                "startup_urls": startup_urls or [AI_WEB_CATALOG[plat_key]["url"]],
                "block_images": bool(r["block_images"]),
                "headless": bool(r["headless"]),
                "ai_guard": {
                    "platform": plat_key,
                    "fp_mode": fp_mode,
                    "ip_lock": bool(int(r["ai_ip_lock"] or 0)),
                    "locked_exit_ip": str(r["ai_locked_exit_ip"] or ""),
                    "hardware_label": str(r["ai_hardware_label"] or ""),
                },
                "proxy": proxy_obj,
                "cookies": cookies_out,
            }
        )

    if not environments:
        raise ValueError("没有可导出的 AI 防封环境")

    return {
        "kind": "moltskin_ai_env_bundle",
        "version": 1,
        "exported_at": db.now(),
        "include_proxy_secret": bool(include_proxy_secret),
        "include_cookies": bool(include_cookies),
        "count": len(environments),
        "environments": environments,
    }


def import_ai_environments(payload: dict[str, Any]) -> dict[str, Any]:
    """Import portable AI environment bundle, standard moltskin-profiles.json, or raw Cookie JSON.

    By default (`overwrite_existing=False`), importing creates a new isolated window so existing
    login sessions are never silently overwritten. Existing windows are updated in-place only when
    `target_profile_id` is explicitly provided or `overwrite_existing=True` is explicitly requested.
    """
    from .. import cookies as cookie_store, launcher

    adapt_cross_os = bool(payload.get("adapt_cross_os", False))
    overwrite_existing = bool(payload.get("overwrite_existing", False))
    explicit_target_id = str(payload.get("target_profile_id") or "").strip()
    fallback_plat = str(payload.get("platform") or "claude").strip().lower()
    if fallback_plat not in AI_WEB_CATALOG:
        fallback_plat = "claude"

    raw_bundle: Any = payload.get("bundle")
    if raw_bundle is None and isinstance(payload.get("text"), str) and payload["text"].strip():
        text = payload["text"].strip()
        try:
            raw_bundle = json.loads(text)
        except json.JSONDecodeError:
            # Support pasting Netscape cookies directly
            parsed_ck, _ = cookie_store.parse_payload(text)
            if not parsed_ck:
                raise ValueError("无法解析导入内容：请提供有效的环境 .json 文件或 Cookie 数据")
            raw_bundle = {"environments": [{"cookies": parsed_ck, "platform": fallback_plat}]}
    elif raw_bundle is None and ("environments" in payload or "profiles" in payload):
        raw_bundle = payload

    if raw_bundle is None:
        raise ValueError("请先上传或粘贴 AI 环境配置 JSON")

    raw_list: list[dict[str, Any]] = []
    if isinstance(raw_bundle, list):
        if raw_bundle and isinstance(raw_bundle[0], dict) and ("domain" in raw_bundle[0] and "value" in raw_bundle[0]):
            raw_list = [{"cookies": raw_bundle, "platform": fallback_plat}]
        else:
            raw_list = [x for x in raw_bundle if isinstance(x, dict)]
    elif isinstance(raw_bundle, dict):
        if isinstance(raw_bundle.get("environments"), list):
            raw_list = [x for x in raw_bundle["environments"] if isinstance(x, dict)]
        elif isinstance(raw_bundle.get("profiles"), list):
            raw_list = [x for x in raw_bundle["profiles"] if isinstance(x, dict)]
        elif isinstance(raw_bundle.get("cookies"), list) and "name" not in raw_bundle:
            raw_list = [{"cookies": raw_bundle["cookies"], "platform": fallback_plat}]
        elif "name" in raw_bundle or "chromium_platform" in raw_bundle:
            raw_list = [raw_bundle]

    if not raw_list:
        raise ValueError("环境包中未找到可导入的窗口配置")

    host_family = chromium_presets.resolve_os_family("auto")
    result_items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    created_cnt = 0
    updated_cnt = 0
    total_cookies = 0
    claimed_existing_ids: set[str] = set()
    ts = db.now()

    for idx, env in enumerate(raw_list, start=1):
        try:
            plat_key = _infer_ai_platform_from_any(env, fallback=fallback_plat)
            cat = AI_WEB_CATALOG[plat_key]
            guard_in = env.get("ai_guard") if isinstance(env.get("ai_guard"), dict) else {}
            has_fp_fields = any(
                bool(env.get(k))
                for k in ("chromium_platform", "chromium_user_agent", "chromium_webgl", "chromium_screen")
            )
            fp_mode = str(guard_in.get("fp_mode") or ("isolated_persona" if env.get("chromium_canvas_noise") else "pure_native"))
            if fp_mode not in ("pure_native", "isolated_persona"):
                fp_mode = "pure_native"

            # Check whether an existing window should be overwritten in-place
            target_existing: sqlite3.Row | None = None
            req_name = str(env.get("name") or "").strip()
            with db.session() as conn:
                _ensure_ai_table(conn)
                if explicit_target_id and len(raw_list) == 1:
                    target_existing = conn.execute(
                        "SELECT * FROM profiles WHERE id=?", (explicit_target_id,)
                    ).fetchone()
                elif overwrite_existing:
                    if req_name:
                        cand = conn.execute(
                            "SELECT * FROM profiles WHERE LOWER(name)=LOWER(?) LIMIT 1",
                            (req_name,),
                        ).fetchone()
                        if cand and str(cand["id"]) not in claimed_existing_ids:
                            target_existing = cand
                    if target_existing is None:
                        plat_cands = conn.execute(
                            "SELECT p.* FROM profiles p "
                            "LEFT JOIN ai_web_guards aw ON aw.profile_id = p.id "
                            "WHERE p.social_platform = ? OR aw.platform = ? "
                            "ORDER BY CASE WHEN p.sort_order > 0 THEN 0 ELSE 1 END, p.sort_order ASC, p.created_at ASC",
                            (plat_key, plat_key),
                        ).fetchall()
                        for cand in plat_cands:
                            if str(cand["id"]) not in claimed_existing_ids:
                                target_existing = cand
                                break

            if target_existing is not None:
                existing_pid = str(target_existing["id"])
                existing_udd = config.stored_profile_directory(existing_pid, target_existing["user_data_dir"])
                with db.session() as check_conn:
                    active_sess = launcher._active_session(check_conn, existing_pid)
                if (
                    str(target_existing["status"] or "") == "running"
                    or active_sess is not None
                    or launcher.chromium.chromium_owns_directory(existing_udd)
                ):
                    raise ValueError(
                        f"窗口「{target_existing['name']}」正在运行中，无法直接导入覆盖，请先关闭该窗口后再重试"
                    )

            with db.session() as conn:
                _ensure_ai_table(conn)
                # 1. Upsert/match group
                gname = str(env.get("group") or AI_WEB_GROUP_NAME).strip() or AI_WEB_GROUP_NAME
                grow = conn.execute("SELECT id FROM groups WHERE name=?", (gname,)).fetchone()
                if grow:
                    gid = str(grow["id"])
                else:
                    gid = f"grp_{os.urandom(6).hex()}"
                    conn.execute(
                        "INSERT INTO groups(id, name, parent_id, sort_order, created_at, updated_at) VALUES (?, ?, NULL, 28, ?, ?)",
                        (gid, gname, ts, ts),
                    )

                # 2. Upsert/match proxy (imported proxy takes precedence over existing proxy)
                proxy_id: str | None = None
                px_in = env.get("proxy") if isinstance(env.get("proxy"), dict) else None
                if px_in and px_in.get("host") and px_in.get("port"):
                    proto = str(px_in.get("protocol") or "http").strip().lower()
                    if proto not in ("http", "https", "socks5", "socks5-tls", "ssh"):
                        proto = "http"
                    host = str(px_in.get("host")).strip()
                    port = int(px_in.get("port"))
                    puser = str(px_in.get("username") or "").strip()
                    raw_pw = str(px_in.get("password") or "")
                    enc_pw = (secret_store.encrypt(raw_pw) or "") if raw_pw else ""

                    match = conn.execute(
                        "SELECT id, password, exit_ip, country, timezone FROM proxies "
                        "WHERE protocol=? AND LOWER(host)=? AND port=? AND COALESCE(username,'')=? LIMIT 1",
                        (proto, host.lower(), port, puser),
                    ).fetchone()
                    if match:
                        proxy_id = str(match["id"])
                        if enc_pw:
                            conn.execute("UPDATE proxies SET password=?, updated_at=? WHERE id=?", (enc_pw, ts, proxy_id))
                        if px_in.get("exit_ip"):
                            conn.execute(
                                "UPDATE proxies SET exit_ip=?, country=?, timezone=?, status=COALESCE(NULLIF(?,'unchecked'), status), updated_at=? WHERE id=?",
                                (
                                    str(px_in.get("exit_ip") or ""),
                                    str(px_in.get("country") or ""),
                                    str(px_in.get("timezone") or ""),
                                    str(px_in.get("status") or "unchecked"),
                                    ts,
                                    proxy_id,
                                ),
                            )
                    else:
                        proxy_id = f"px_{os.urandom(6).hex()}"
                        pstatus = str(px_in.get("status") or "unchecked")
                        if pstatus not in ("ok", "slow", "failed", "mismatch", "unchecked"):
                            pstatus = "unchecked"
                        conn.execute(
                            """
                            INSERT INTO proxies(
                              id, name, protocol, host, port, username, password,
                              exit_ip, country, timezone, status, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                proxy_id,
                                str(px_in.get("name") or f"{host}:{port}")[:120],
                                proto,
                                host,
                                port,
                                puser or None,
                                enc_pw,
                                str(px_in.get("exit_ip") or "") or None,
                                str(px_in.get("country") or "") or None,
                                str(px_in.get("timezone") or "") or None,
                                pstatus,
                                ts,
                                ts,
                            ),
                        )

                eff_proxy_id = proxy_id or (str(target_existing["proxy_id"]) if (target_existing and target_existing["proxy_id"] and "proxy" not in env) else None)

                # 3. Resolve fingerprint (imported fingerprint takes 100% precedence!)
                src_plat = str(env.get("chromium_platform") or "")
                need_preset = not src_plat or (adapt_cross_os and not src_plat.startswith(host_family))
                fallback_preset, px_exit_ip = _build_hardened_bundle(conn, plat_key, fp_mode=fp_mode, proxy_id=eff_proxy_id)

                if target_existing is not None and not has_fp_fields:
                    # Pure-cookie import onto an existing window: keep existing window's hardened fingerprint
                    c_plat = str(target_existing["chromium_platform"] or fallback_preset["chromium_platform"])
                    c_ua = str(target_existing["chromium_user_agent"] or fallback_preset["chromium_user_agent"])
                    c_webgl = str(target_existing["chromium_webgl"] or fallback_preset["chromium_webgl"])
                    c_screen = str(target_existing["chromium_screen"] or fallback_preset["chromium_screen"])
                    c_winsize = str(target_existing["browser_window_size"] or fallback_preset["browser_window_size"])
                    c_hc = int(target_existing["chromium_hardware_concurrency"] or fallback_preset["chromium_hardware_concurrency"])
                    c_dm = int(target_existing["chromium_device_memory"] or fallback_preset["chromium_device_memory"])
                    c_lang = str(target_existing["browser_language"] or fallback_preset["browser_language"])
                    c_tz = str(target_existing["browser_timezone"] or fallback_preset["browser_timezone"])
                    c_canvas = int(target_existing["chromium_canvas_noise"] or 0)
                    c_audio = int(target_existing["chromium_audio_noise"] or 0)
                else:
                    c_plat = fallback_preset["chromium_platform"] if need_preset else src_plat
                    c_ua = fallback_preset["chromium_user_agent"] if (need_preset or not env.get("chromium_user_agent")) else str(env.get("chromium_user_agent"))
                    c_webgl = fallback_preset["chromium_webgl"] if need_preset else str(env.get("chromium_webgl") or "")
                    c_screen = fallback_preset["chromium_screen"] if (need_preset or not env.get("chromium_screen")) else str(env.get("chromium_screen"))
                    c_winsize = fallback_preset["browser_window_size"] if (need_preset or not env.get("browser_window_size")) else str(env.get("browser_window_size"))
                    c_hc = int(fallback_preset["chromium_hardware_concurrency"]) if (need_preset or not env.get("chromium_hardware_concurrency")) else int(env.get("chromium_hardware_concurrency") or 0)
                    c_dm = int(fallback_preset["chromium_device_memory"]) if (need_preset or not env.get("chromium_device_memory")) else int(env.get("chromium_device_memory") or 0)
                    c_lang = str(env.get("browser_language") or fallback_preset["browser_language"])
                    c_tz = str(env.get("browser_timezone") or fallback_preset["browser_timezone"])
                    c_canvas = int(bool(env.get("chromium_canvas_noise", fp_mode == "isolated_persona")))
                    c_audio = int(bool(env.get("chromium_audio_noise", fp_mode == "isolated_persona")))

                default_webrtc = "proxy" if eff_proxy_id else "standard"
                c_webrtc = str(env.get("webrtc_policy") or default_webrtc)
                if c_webrtc not in config.CHROMIUM_WEBRTC_POLICIES:
                    c_webrtc = default_webrtc
                c_geo = str(env.get("geolocation") or "auto")
                if c_geo not in ("standard", "blocked", "auto", "custom"):
                    c_geo = "auto"

                raw_urls = env.get("startup_urls") if isinstance(env.get("startup_urls"), list) else []
                clean_urls = [str(u) for u in raw_urls if str(u).startswith(("http://", "https://"))][:10] or [cat["url"]]
                spage = str(env.get("startup_page") or "custom")
                if spage not in ("default", "dashboard", "blank", "restore", "custom"):
                    spage = "custom"
                tags = [str(t) for t in (env.get("tags") or [cat["label"], "跨机同步"]) if str(t).strip()][:12]

                if target_existing is not None:
                    pid = str(target_existing["id"])
                    claimed_existing_ids.add(pid)
                    udd = config.stored_profile_directory(pid, target_existing["user_data_dir"])
                    udd.mkdir(mode=0o700, parents=True, exist_ok=True)
                    final_name = str(target_existing["name"])
                    if req_name and req_name != final_name:
                        conflict = conn.execute(
                            "SELECT 1 FROM profiles WHERE LOWER(name)=LOWER(?) AND id!=?",
                            (req_name, pid),
                        ).fetchone()
                        if not conflict:
                            final_name = req_name

                    conn.execute(
                        """
                        UPDATE profiles SET
                          name = ?,
                          proxy_id = ?,
                          tags = CASE WHEN ? THEN ? ELSE tags END,
                          remark = CASE WHEN ? != '' THEN ? ELSE remark END,
                          chromium_version = ?,
                          chromium_platform = ?,
                          chromium_user_agent = ?,
                          chromium_webgl = ?,
                          chromium_screen = ?,
                          browser_window_size = ?,
                          browser_language = ?,
                          browser_timezone = ?,
                          locale_auto = ?,
                          local_fonts = ?,
                          media_capture = ?,
                          geolocation = ?,
                          geolocation_latitude = ?,
                          geolocation_longitude = ?,
                          geolocation_accuracy = ?,
                          webrtc_policy = ?,
                          hardware_reporting = ?,
                          canvas_readback = ?,
                          webgl_debug_info = ?,
                          chromium_js_heap_mb = ?,
                          chromium_mute_audio = ?,
                          chromium_renderer_limit = ?,
                          chromium_hardware_concurrency = ?,
                          chromium_device_memory = ?,
                          chromium_canvas_noise = ?,
                          chromium_audio_noise = ?,
                          startup_page = ?,
                          startup_urls = ?,
                          block_images = ?,
                          headless = ?,
                          social_platform = ?,
                          updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            final_name,
                            eff_proxy_id,
                            1 if "tags" in env else 0,
                            json.dumps(tags, ensure_ascii=False),
                            str(env.get("remark") or ""),
                            str(env.get("remark") or "")[:400],
                            str(env.get("chromium_version") or target_existing["chromium_version"] or ""),
                            c_plat,
                            c_ua,
                            c_webgl,
                            c_screen,
                            c_winsize,
                            c_lang,
                            c_tz,
                            1 if bool(env.get("locale_auto", True)) else 0,
                            str(env.get("local_fonts") if env.get("local_fonts") in ("standard", "restricted") else (target_existing["local_fonts"] or "standard")),
                            str(env.get("media_capture") if env.get("media_capture") in ("standard", "blocked") else (target_existing["media_capture"] or "standard")),
                            c_geo,
                            env.get("geolocation_latitude"),
                            env.get("geolocation_longitude"),
                            float(env.get("geolocation_accuracy") or 0),
                            c_webrtc,
                            str(env.get("hardware_reporting") if env.get("hardware_reporting") in ("standard", "limited") else (target_existing["hardware_reporting"] or "standard")),
                            str(env.get("canvas_readback") if env.get("canvas_readback") in ("standard", "blocked") else (target_existing["canvas_readback"] or "standard")),
                            str(env.get("webgl_debug_info") if env.get("webgl_debug_info") in ("standard", "blocked") else (target_existing["webgl_debug_info"] or "standard")),
                            int(env.get("chromium_js_heap_mb") or 0),
                            1 if bool(env.get("chromium_mute_audio", False)) else 0,
                            int(env.get("chromium_renderer_limit") or 0),
                            c_hc,
                            c_dm,
                            c_canvas,
                            c_audio,
                            spage,
                            json.dumps(clean_urls, ensure_ascii=False),
                            1 if bool(env.get("block_images", False)) else 0,
                            1 if bool(env.get("headless", False)) else 0,
                            plat_key,
                            ts,
                            pid,
                        ),
                    )
                    action_kind = "updated"
                    updated_cnt += 1
                else:
                    base_name = req_name or cat["label"]
                    final_name = db.available_profile_name(conn, base_name)
                    pid = f"pf_{os.urandom(6).hex()}"
                    claimed_existing_ids.add(pid)
                    udd = config.PROFILES_DIR / pid
                    udd.mkdir(mode=0o700, parents=True, exist_ok=True)
                    next_ord = int(conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM profiles").fetchone()[0])

                    conn.execute(
                        """
                        INSERT INTO profiles (
                          id, name, group_id, proxy_id, tags, remark, os, engine,
                          chromium_version, chromium_platform, chromium_user_agent, chromium_webgl,
                          chromium_screen, browser_window_size,
                          browser_language, browser_timezone, locale_auto,
                          local_fonts, media_capture, geolocation, geolocation_latitude, geolocation_longitude, geolocation_accuracy,
                          webrtc_policy, hardware_reporting, canvas_readback, webgl_debug_info,
                          chromium_js_heap_mb, chromium_mute_audio, chromium_renderer_limit,
                          chromium_hardware_concurrency, chromium_device_memory,
                          chromium_canvas_noise, chromium_audio_noise,
                          startup_page, startup_urls, block_images, headless,
                          social_platform, sort_order, user_data_dir, status, created_at, updated_at
                        ) VALUES (
                          ?, ?, ?, ?, ?, ?, 'native', 'chromium',
                          ?, ?, ?, ?,
                          ?, ?,
                          ?, ?, ?,
                          ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?,
                          ?, ?, ?,
                          ?, ?,
                          ?, ?,
                          ?, ?, ?, ?,
                          ?, ?, ?, 'ready', ?, ?
                        )
                        """,
                        (
                            pid,
                            final_name,
                            gid,
                            eff_proxy_id,
                            json.dumps(tags, ensure_ascii=False),
                            str(env.get("remark") or f"{cat['label']} 跨机导入防封环境")[:400],
                            str(env.get("chromium_version") or ""),
                            c_plat,
                            c_ua,
                            c_webgl,
                            c_screen,
                            c_winsize,
                            c_lang,
                            c_tz,
                            1 if bool(env.get("locale_auto", True)) else 0,
                            str(env.get("local_fonts") if env.get("local_fonts") in ("standard", "restricted") else "restricted"),
                            str(env.get("media_capture") if env.get("media_capture") in ("standard", "blocked") else "standard"),
                            c_geo,
                            env.get("geolocation_latitude"),
                            env.get("geolocation_longitude"),
                            float(env.get("geolocation_accuracy") or 0),
                            c_webrtc,
                            str(env.get("hardware_reporting") if env.get("hardware_reporting") in ("standard", "limited") else "standard"),
                            str(env.get("canvas_readback") if env.get("canvas_readback") in ("standard", "blocked") else "standard"),
                            str(env.get("webgl_debug_info") if env.get("webgl_debug_info") in ("standard", "blocked") else "standard"),
                            int(env.get("chromium_js_heap_mb") or 0),
                            1 if bool(env.get("chromium_mute_audio", False)) else 0,
                            int(env.get("chromium_renderer_limit") or 0),
                            c_hc,
                            c_dm,
                            c_canvas,
                            c_audio,
                            spage,
                            json.dumps(clean_urls, ensure_ascii=False),
                            1 if bool(env.get("block_images", False)) else 0,
                            1 if bool(env.get("headless", False)) else 0,
                            plat_key,
                            next_ord,
                            str(udd),
                            ts,
                            ts,
                        ),
                    )
                    action_kind = "created"
                    created_cnt += 1

                cur_mod = conn.execute("SELECT module FROM profile_modules WHERE profile_id=?", (pid,)).fetchone()
                merged_mod = db.format_profile_modules(
                    [*db.parse_profile_modules(cur_mod["module"] if cur_mod else ""), "ai_web"]
                )
                conn.execute(
                    "INSERT INTO profile_modules(profile_id, module) VALUES (?, ?) "
                    "ON CONFLICT(profile_id) DO UPDATE SET module=excluded.module",
                    (pid, merged_mod),
                )

                ip_lock = 1 if bool(guard_in.get("ip_lock", False)) else 0
                locked_ip = str(guard_in.get("locked_exit_ip") or (px_exit_ip if ip_lock else "")).strip()
                hw_label = (
                    fallback_preset["template_label"]
                    if need_preset
                    else str(guard_in.get("hardware_label") or c_webgl.split("|")[0] or fallback_preset["template_label"])
                )
                conn.execute(
                    """
                    INSERT INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id) DO UPDATE SET
                      platform = excluded.platform,
                      fp_mode = excluded.fp_mode,
                      ip_lock = excluded.ip_lock,
                      locked_exit_ip = excluded.locked_exit_ip,
                      hardware_label = excluded.hardware_label,
                      updated_at = excluded.updated_at
                    """,
                    (pid, plat_key, fp_mode, ip_lock, locked_ip, hw_label, ts),
                )

            # 4. Restore cookies if bundled
            applied_ck = 0
            raw_cookies = env.get("cookies")
            if raw_cookies:
                ck_items, _ = cookie_store.parse_payload(raw_cookies)
                clean_ck = [
                    c
                    for c in ck_items
                    if not (c.get("partitionKey") or c.get("isPartitionedAttributeSet") or c.get("originAttributes"))
                ]
                if clean_ck:
                    ck_res = cookie_store.write_cookies(udd, clean_ck, mode="replace", engine="chromium")
                    applied_ck = int(ck_res.get("applied") or 0)
                    total_cookies += applied_ck

            result_items.append(
                {
                    "profile_id": pid,
                    "name": final_name,
                    "platform": plat_key,
                    "action": action_kind,
                    "has_proxy": bool(eff_proxy_id),
                    "cookies_applied": applied_ck,
                }
            )
        except Exception as exc:  # noqa: BLE001
            skipped.append({"index": idx, "name": str(env.get("name") or f"#{idx}"), "reason": str(exc)})

    if not result_items and skipped:
        raise ValueError(f"导入失败：{skipped[0]['reason']}")

    db.log("ai_web.import", None, {"created": created_cnt, "updated": updated_cnt, "cookies": total_cookies})
    return {
        "created": created_cnt,
        "updated": updated_cnt,
        "total": len(result_items),
        "cookies_restored": total_cookies,
        "items": result_items,
        "skipped": skipped,
    }

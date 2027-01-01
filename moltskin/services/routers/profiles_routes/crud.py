"""Profile listing, creation, detail, update, and deletion routes."""

from __future__ import annotations

from contextlib import ExitStack
import json
import re
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from moltskin._chromium import native as chromium_native

from ...core import (
    chromium_presets,
    config,
    db,
    default_browser,
    launcher,
    memory_governor,
    profile_defaults,
    recycle,
    security,
    social_accounts,
    vault as secret_vault,
)
from ...core.profile_helpers import (
    _check_chromium_proxy,
    _check_engine_options,
    _normalize_modules,
    _set_profile_module,
    _validate_badge_color,
    _validate_bound_email_profile,
    _validate_bound_sms_phone,
    get_profile_row,
    new_id,
    profile_query,
    serialize_profile,
)
from ...core.schemas import NewProfile, ProfileUpdate
from ...core.secret_store import encrypt
from .common import (
    MAX_PROFILE_PAGE_SIZE,
    _RUNTIME_FIELDS,
    _check_merged_window,
    _clean_external_id,
    _draft_cutoff,
    _profile_integrity_error,
)

router = APIRouter()


@router.get("/api/v1/profiles")
def list_profiles(request: Request, q: str = "", status: str = "", group_id: str = "",
                  tag: str = "", opened: str = "", field: str = "all",
                  op: str = "contains", sort: str = "last_opened", order: str = "desc",
                  page: int = 1, page_size: int = 50, identity_only: bool = False, status_only: bool = False,
                  include_personal: bool = False):
    """环境列表：支持关键词 + 字段/运算符、分组、标签、打开状态、排序与分页。"""
    # A single oversized page forces a full-table serialization over a 4-table
    # join. Clamp to the largest size used by our own SDK instead of trusting
    # the query parameter (keep negative values tolerated for compatibility).
    page = max(page, 1)
    page_size = min(max(page_size, 1), MAX_PROFILE_PAGE_SIZE)
    # Agent identity lookups only return id/name. Validate the selected process
    # at /status and each page action instead of polling every running window.
    if not status_only and (not identity_only or status or sort == "status"):
        launcher.reap_stale()
    auth_ctx = getattr(request.state, "auth", None)
    where, params = [], []
    if not include_personal:
        where.append("p.id != ?")
        params.append(default_browser.DEFAULT_BROWSER_ID)
    else:
        ok_def, _, _ = security.check_profile_acl(auth_ctx, [default_browser.DEFAULT_BROWSER_ID])
        if ok_def:
            default_browser.ensure_default_browser(create_if_missing=True)

    if auth_ctx is not None and not auth_ctx.is_master and "admin" not in auth_ctx.scopes and auth_ctx.profile_ids:
        where.append("p.id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(sorted(auth_ctx.profile_ids)))

    if q:
        like = f"%{q}%"
        if op == "equals":
            expr = "= ?"
            operand = q
        elif op == "not_contains":
            expr = "NOT LIKE ?"
            operand = like
        else:
            expr = "LIKE ?"
            operand = like
        if field == "name":
            where.append(f"p.name {expr}")
            params.append(operand)
        elif field == "remark":
            where.append(f"p.remark {expr}")
            params.append(operand)
        elif field == "proxy":
            where.append(f"COALESCE(px.exit_ip,'') {expr}")
            params.append(operand)
        elif field == "group":
            where.append(f"COALESCE(g.name,'') {expr}")
            params.append(operand)
        else:
            joiner = " AND " if op == "not_contains" else " OR "
            where.append(
                f"(p.name {expr}{joiner}p.remark {expr}{joiner}COALESCE(px.exit_ip,'') {expr}"
                f"{joiner}COALESCE(g.name,'') {expr})"
            )
            params += [operand] * 4

    if status == "opened":
        where.append("p.last_opened_at IS NOT NULL")
    elif status == "unopened":
        where.append("p.last_opened_at IS NULL")
    elif status == "stopped":
        where.append("p.status <> 'running'")
    elif status:
        where.append("p.status = ?")
        params.append(status)

    if group_id == "__none__":
        where.append("p.group_id IS NULL")
    elif group_id:
        where.append("p.group_id = ?")
        params.append(group_id)

    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(p.tags) WHERE value = ?)")
        params.append(tag)

    clause = (" WHERE " + " AND ".join(where)) if where else ""
    offset = max(page - 1, 0) * page_size

    sort_map = {
        "seq": "COALESCE(p.sort_order, 0)",
        "sequence": "COALESCE(p.sort_order, 0)",
        "name": "p.name",
        "group": "COALESCE(g.name,'')",
        "proxy": "COALESCE(px.exit_ip,'')",
        "status": "p.status",
        "created_at": "p.created_at",
        "last_opened": "COALESCE(p.last_opened_at, p.created_at)",
        "task_checked_at": "COALESCE(p.task_checked_at, '')",
        "open_count": "COALESCE(p.open_count, 0)",
    }
    order_sql = "DESC" if str(order).lower() != "asc" else "ASC"
    sort_sql = sort_map.get(sort, sort_map["last_opened"])
    if sort == "status":
        sort_sql = "(p.status = 'running')"
    if sort in ("seq", "sequence"):
        order_clause = (
            "ORDER BY CASE WHEN COALESCE(p.sort_order, 0) > 0 THEN 0 ELSE 1 END ASC, "
            f"COALESCE(p.sort_order, 0) {order_sql}, p.created_at {order_sql}, p.id {order_sql}"
        )
    else:
        order_clause = f"ORDER BY {sort_sql} {order_sql}, p.name ASC, p.id ASC"

    filtered_profiles = (
        " FROM profiles p "
        "LEFT JOIN groups g ON g.id = p.group_id "
        "LEFT JOIN profile_modules pm ON pm.profile_id = p.id "
        "LEFT JOIN proxies px ON px.id = p.proxy_id" + clause
    )
    if status_only:
        listing = "SELECT p.id, p.status, p.updated_at" + filtered_profiles
    else:
        listing = "SELECT p.id, p.name" + filtered_profiles if identity_only else profile_query() + clause
    with db.session() as conn:
        total = conn.execute("SELECT COUNT(*) AS n" + filtered_profiles, params).fetchone()["n"]
        rows = conn.execute(
            listing + f" {order_clause} LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        if not (identity_only or status_only):
            accounts = secret_vault.profile_platform_accounts_summaries(conn, rows)

    if identity_only or status_only:
        items = [dict(row) for row in rows]
    else:
        items = [serialize_profile(row, plat_accounts=accounts[row["id"]]) for row in rows]
    data: dict[str, Any] = {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
    }
    if status_only:
        running_ids = {row["id"] for row in rows if row["status"] == "running"}
        data["automation_active_ids"] = sorted(
            pid for pid in memory_governor.active_automation_profile_ids() if pid in running_ids
        )
    return {"data": data}


@router.post("/api/v1/profiles", status_code=201)
def create_profile(payload: NewProfile):
    if payload.preset_selection_id and not payload.preset_draft_id:
        raise HTTPException(422, detail={"code": "ENGINE_OPTIONS", "message": "预览选择必须提供对应的草稿编号"})
    if "os" in payload.model_fields_set and payload.os != "native":
        raise HTTPException(422, detail={"code": "ENGINE_OPTIONS", "message": "Chromium 使用本机操作系统"})
    if payload.preset_draft_id and payload.fingerprint:
        raise HTTPException(422, detail={
            "code": "ENGINE_OPTIONS", "message": "预览配置不能与旧版 fingerprint 对象同时传入",
        })

    effective = payload
    limit = int(db.get_setting("profile_limit", 200) or 0)
    profile_id = new_id("pf")
    user_data_dir = config.PROFILES_DIR / profile_id
    ts = db.now()
    with ExitStack() as cleanup:
        with db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            draft_preset_keys: set[str] = set()
            if payload.preset_draft_id:
                draft_id = str(payload.preset_draft_id)
                drafts = conn.execute(
                    "SELECT preset, selection_id FROM profile_preset_drafts WHERE id=? AND created_at>=?",
                    (draft_id, _draft_cutoff()),
                ).fetchall()
                if not drafts:
                    raise HTTPException(409, detail={
                        "code": "PRESET_DRAFT_EXPIRED", "message": "这份预览已失效，请重新生成配置。",
                    })
                selected = [draft for draft in drafts if draft["selection_id"]]
                if len(selected) != 1 or (
                    payload.preset_selection_id and str(payload.preset_selection_id) != selected[0]["selection_id"]
                ):
                    raise HTTPException(409, detail={
                        "code": "PRESET_DRAFT_CHANGED", "message": "已选预览发生变化，请重新预览后再保存。",
                    })
                draft_row = selected[0]
                draft_bundle = json.loads(draft_row["preset"])
                if "chromium_version" in payload.model_fields_set and payload.chromium_version != draft_bundle["chromium_version"]:
                    raise HTTPException(409, detail={
                        "code": "PRESET_DRAFT_CHANGED", "message": "内核版本与预览不一致，请重新预览。",
                    })
                preset_updates = {
                    k: draft_bundle[k]
                    for k in (*chromium_presets.PRESET_FIELDS, "chromium_version")
                    if k in draft_bundle and k not in payload.model_fields_set
                }
                draft_preset_keys = set(preset_updates.keys())
                effective = payload.model_copy(update=preset_updates)
                conn.execute("DELETE FROM profile_preset_drafts WHERE id=?", (draft_id,))

            sel_caps: frozenset[str] | None = None
            try:
                cat_builds, cat_def, _ = chromium_native.build_catalog()
                sel_build = cat_builds.get(effective.chromium_version or cat_def or "")
                if sel_build is not None:
                    sel_caps = sel_build.capabilities
            except Exception:  # noqa: BLE001
                sel_caps = None

            global_defs = profile_defaults.get_profile_defaults()
            existing_hw_sigs = (
                chromium_presets.load_existing_hardware_signatures(
                    conn,
                    include_drafts=True,
                    exclude_draft_id=str(payload.preset_draft_id) if payload.preset_draft_id else None,
                )
                if profile_defaults.hardware_random_os_family(global_defs)
                else None
            )
            effective, global_defs = profile_defaults.apply_defaults_to_new_profile(
                effective,
                global_defs,
                exclude_signatures=existing_hw_sigs or None,
                skip_fields=draft_preset_keys,
                capabilities=sel_caps,
            )

            if effective.startup_page == "custom" and not effective.startup_urls:
                raise HTTPException(422, detail={"code": "INVALID_STARTUP_URLS", "message": "自定义启动页模式请至少填写一个网址"})
            _check_engine_options(effective.engine, effective.local_fonts, effective.fingerprint, effective)
            if effective.proxy_id:
                _check_chromium_proxy(conn, effective.proxy_id)
            bound_email_id = _validate_bound_email_profile(conn, effective.email_profile_id, self_id=profile_id)
            bound_sms_phone = _validate_bound_sms_phone(effective.sms_phone)
            clean_badge_text = re.sub(r"[\r\n\t\x00]+", " ", str(effective.badge_text or "")).strip()[:24]
            clean_badge_color = _validate_badge_color(effective.badge_color)
            clean_external_id = _clean_external_id(effective.external_id)
            if limit > 0 and default_browser.count_user_profiles(conn) >= limit:
                raise HTTPException(409, detail={
                    "code": "PROFILE_LIMIT", "message": f"环境数量已达上限（{limit}），可在设置中调整",
                })
            try:
                raw_sp = effective.social_platforms if effective.social_platforms is not None else effective.social_platform
                norm_plat = social_accounts.normalize_platform(raw_sp)
                clean_totp = ""
                if effective.totp_secret and effective.totp_secret.strip():
                    social_accounts.parse_totp_input(effective.totp_secret)
                    clean_totp = encrypt(effective.totp_secret.strip()) or ""
            except (ValueError, social_accounts.TOTPError) as exc:
                raise HTTPException(422, detail={"code": "INVALID_SOCIAL_ACCOUNT", "message": str(exc)}) from exc
            enc_acc_pwd = encrypt(effective.account_password) or "" if effective.account_password else ""
            can_auto_webrtc_ip = sel_caps is None or chromium_native.WEBRTC_IP_CAPABILITY in sel_caps
            can_auto_geo_ip = profile_defaults.can_auto_geolocation(sel_caps)
            explicit_webrtc = (
                "webrtc_policy" in payload.model_fields_set
                or global_defs.get("webrtc_policy", "standard") != "standard"
            )
            explicit_geo = (
                "geolocation" in payload.model_fields_set
                or global_defs.get("geolocation", "standard") != "standard"
            )
            norm_policies = profile_defaults.normalize_new_profile_policies(
                has_proxy=bool(effective.proxy_id),
                defaults=global_defs,
                webrtc_policy=effective.webrtc_policy,
                explicit_webrtc=explicit_webrtc,
                can_auto_webrtc=can_auto_webrtc_ip,
                geolocation=effective.geolocation,
                explicit_geolocation=explicit_geo,
                can_auto_geo=can_auto_geo_ip,
            )
            effective_webrtc = norm_policies["webrtc_policy"]
            effective_geolocation = norm_policies["geolocation"]
            lang_mode = global_defs.get("language_mode", "auto_ip")
            has_manual_locale = bool((effective.browser_timezone or "").strip() or (effective.browser_language or "").strip())
            locale_auto_val = 0 if (has_manual_locale or lang_mode != "auto_ip") else 1
            eff_lang = effective.browser_language
            eff_tz = effective.browser_timezone
            if effective.proxy_id:
                p_geo = conn.execute("SELECT timezone, country, exit_ip FROM proxies WHERE id=?", (effective.proxy_id,)).fetchone()
                if p_geo is not None:
                    px_lang, px_tz = profile_defaults.resolve_ip_locale(
                        proxy_country=p_geo["country"] or "",
                        proxy_timezone=p_geo["timezone"] or "",
                        proxy_exit_ip=p_geo["exit_ip"] or "",
                        allow_cached_direct_ip=False,
                    )
                    if locale_auto_val == 1:
                        eff_tz = eff_tz or px_tz
                        eff_lang = eff_lang or px_lang
            elif locale_auto_val == 1 and lang_mode == "auto_ip":
                ip_lang, ip_tz = profile_defaults.resolve_ip_locale(allow_cached_direct_ip=True)
                eff_lang = eff_lang or ip_lang
                eff_tz = eff_tz or ip_tz
            try:
                conn.execute(
                    "INSERT INTO profiles(id, name, group_id, proxy_id, tags, remark, os, "
                    "fingerprint, user_data_dir, headless, status, created_at, updated_at, "
                    "engine, chromium_version, local_fonts, media_capture, geolocation, "
                    "geolocation_latitude, geolocation_longitude, geolocation_accuracy, webrtc_policy, webrtc_public_ip, "
                    "startup_page, startup_urls, block_images, "
                    "social_platform, account_username, account_password, totp_secret, email_profile_id, sms_phone, badge_text, badge_color, "
                    "chromium_js_heap_mb, chromium_mute_audio, chromium_renderer_limit, "
                    "chromium_hardware_concurrency, chromium_device_memory, "
                    "browser_language, browser_timezone, locale_auto, browser_window_size, chromium_screen, chromium_platform, chromium_webgl, chromium_canvas_noise, chromium_audio_noise, chromium_speech_factory_only, chromium_do_not_track, chromium_gpu_mode, chromium_user_agent, "
                    "preview_platform, preview_platform_version, preview_architecture, canvas_readback, webgl_debug_info, hardware_reporting, external_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (profile_id, effective.name.strip(), effective.group_id or None, effective.proxy_id or None,
                     json.dumps(effective.tags, ensure_ascii=False), effective.remark,
                     "native",
                     "{}", str(user_data_dir), int(effective.headless),
                     ts, ts, "chromium", effective.chromium_version, effective.local_fonts, effective.media_capture, effective_geolocation,
                     effective.geolocation_latitude, effective.geolocation_longitude, float(effective.geolocation_accuracy or 0), effective_webrtc, effective.webrtc_public_ip,
                     effective.startup_page, json.dumps(effective.startup_urls, ensure_ascii=False), int(effective.block_images),
                     norm_plat, (effective.account_username or "").strip(), enc_acc_pwd, clean_totp, bound_email_id, bound_sms_phone, clean_badge_text, clean_badge_color,
                     effective.chromium_js_heap_mb,
                     int(effective.chromium_mute_audio), effective.chromium_renderer_limit,
                     effective.chromium_hardware_concurrency, effective.chromium_device_memory,
                     eff_lang,
                     eff_tz, locale_auto_val, effective.browser_window_size, effective.chromium_screen, effective.chromium_platform, effective.chromium_webgl, int(effective.chromium_canvas_noise), int(effective.chromium_audio_noise), int(effective.chromium_speech_factory_only), effective.chromium_do_not_track, effective.chromium_gpu_mode, effective.chromium_user_agent,
                     effective.preview_platform, effective.preview_platform_version, effective.preview_architecture,
                     effective.canvas_readback, effective.webgl_debug_info, effective.hardware_reporting, clean_external_id),
                )
            except sqlite3.IntegrityError as exc:
                raise _profile_integrity_error(exc) from exc
            user_data_dir.mkdir(mode=0o700)
            cleanup.callback(user_data_dir.rmdir)
        cleanup.pop_all()
    if effective.platform_credentials:
        try:
            secret_vault.sync_profile_platform_credentials(
                profile_id, effective.name.strip(), effective.platform_credentials
            )
        except (ValueError, social_accounts.TOTPError) as exc:
            raise HTTPException(422, detail={"code": "INVALID_SOCIAL_ACCOUNT", "message": str(exc)}) from exc
    with db.session() as conn:  # always write a row so the one-time inference never overrides this choice
        _set_profile_module(conn, profile_id, _normalize_modules(effective.modules, effective.module))
        db.mount_default_extensions(conn, profile_id)
        next_ord = int(conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM profiles").fetchone()[0])
        conn.execute("UPDATE profiles SET sort_order=? WHERE id=?", (next_ord, profile_id))
    db.log("profile.create", profile_id, {"name": effective.name})
    return {"data": serialize_profile(get_profile_row(profile_id))}


@router.get("/api/v1/profiles/{profile_id}")
def get_profile(profile_id: str):
    return {"data": serialize_profile(get_profile_row(profile_id))}


@router.patch("/api/v1/profiles/{profile_id}")
def update_profile(profile_id: str, payload: ProfileUpdate, request: Request = None):
    row = get_profile_row(profile_id)
    provided = payload.model_dump(exclude_unset=True)
    if "engine" in provided and provided["engine"] != row["engine"]:
        raise HTTPException(409, detail={"code": "ENGINE_IMMUTABLE", "message": "环境创建后不能更换内核"})
    effective_startup_page = provided.get("startup_page", row["startup_page"])
    effective_startup_urls = (
        provided["startup_urls"]
        if "startup_urls" in provided and provided["startup_urls"] is not None
        else json.loads(row["startup_urls"] or "[]")
    )
    if effective_startup_page == "custom" and not effective_startup_urls:
        raise HTTPException(422, detail={"code": "INVALID_STARTUP_URLS", "message": "自定义启动页模式请至少填写一个网址"})
    if "os" in provided and provided["os"] != "native":
        raise HTTPException(422, detail={"code": "ENGINE_OPTIONS", "message": "Chromium 使用本机操作系统"})
    fields: dict[str, Any] = {}
    for key in _RUNTIME_FIELDS:
        if key in provided and provided[key] != row[key]:
            fields[key] = provided[key]
    for key in ("name", "group_id", "proxy_id", "remark", "os", "headless", "startup_page", "block_images"):
        if key in provided:
            value = provided[key]
            if key in ("group_id", "proxy_id") and value == "":
                value = None
            fields[key] = value
    if fields.get("proxy_id") and "webrtc_policy" not in provided and row["webrtc_policy"] == "standard":
        fields["webrtc_policy"] = "proxy"
    elif (
        "proxy_id" in fields
        and not fields["proxy_id"]
        and row["proxy_id"]
        and "webrtc_policy" not in provided
        and row["webrtc_policy"] == "proxy"
    ):
        fields["webrtc_policy"] = "standard"
    if (
        fields.get("proxy_id")
        and "geolocation" not in provided
        and row["geolocation"] == "standard"
        and profile_defaults.can_auto_geolocation(
            chromium_version=str(fields.get("chromium_version", row["chromium_version"]) or "")
        )
    ):
        fields["geolocation"] = "auto"
    elif (
        "proxy_id" in fields
        and not fields["proxy_id"]
        and row["proxy_id"]
        and "geolocation" not in provided
        and row["geolocation"] == "auto"
        and profile_defaults.get_profile_defaults().get("geolocation", "standard") == "standard"
    ):
        fields["geolocation"] = "standard"
    row_locale_auto = int(row["locale_auto"]) if "locale_auto" in row.keys() and row["locale_auto"] is not None else 1
    if "browser_timezone" in fields or "browser_language" in fields:
        next_tz = fields.get("browser_timezone", row["browser_timezone"]) or ""
        next_lang = fields.get("browser_language", row["browser_language"]) or ""
        fields["locale_auto"] = 1 if (not next_tz and not next_lang) else 0
    elif "proxy_id" in fields and fields["proxy_id"] != row["proxy_id"] and row_locale_auto == 1:
        if fields["proxy_id"]:
            with db.session() as conn:
                p_geo = conn.execute("SELECT timezone, country, exit_ip FROM proxies WHERE id=?", (fields["proxy_id"],)).fetchone()
            if p_geo is not None:
                px_lang, px_tz = profile_defaults.resolve_ip_locale(
                    proxy_country=p_geo["country"] or "",
                    proxy_timezone=p_geo["timezone"] or "",
                    proxy_exit_ip=p_geo["exit_ip"] or "",
                    allow_cached_direct_ip=False,
                )
                fields["browser_timezone"] = px_tz
                fields["browser_language"] = px_lang
        else:
            fields["browser_timezone"] = ""
            fields["browser_language"] = ""
    runtime_changed = bool(fields.keys() & _RUNTIME_FIELDS)
    if runtime_changed or payload.fingerprint:
        _check_merged_window(row, fields, payload.fingerprint)
    if ("social_platforms" in provided and provided["social_platforms"] is not None) or (
        "social_platform" in provided and provided["social_platform"] is not None
    ):
        try:
            raw_sp = provided["social_platforms"] if provided.get("social_platforms") is not None else provided["social_platform"]
            fields["social_platform"] = social_accounts.normalize_platform(raw_sp)
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "INVALID_SOCIAL_ACCOUNT", "message": str(exc)}) from exc
    if "account_username" in provided and provided["account_username"] is not None:
        fields["account_username"] = provided["account_username"].strip()
    if "account_password" in provided and provided["account_password"] is not None:
        raw_pwd = provided["account_password"]
        fields["account_password"] = (encrypt(raw_pwd) or "") if raw_pwd else ""
    if "totp_secret" in provided and provided["totp_secret"] is not None:
        raw_totp = provided["totp_secret"].strip()
        if raw_totp:
            try:
                social_accounts.parse_totp_input(raw_totp)
            except social_accounts.TOTPError as exc:
                raise HTTPException(422, detail={"code": "INVALID_TOTP_SECRET", "message": str(exc)}) from exc
            fields["totp_secret"] = encrypt(raw_totp) or ""
        else:
            fields["totp_secret"] = ""
    if "email_profile_id" in provided:
        if provided["email_profile_id"] and request is not None:
            ok_mail_acl, mail_acl_code, mail_acl_msg = security.check_profile_acl(
                getattr(request.state, "auth", None),
                [str(provided["email_profile_id"])],
            )
            if not ok_mail_acl:
                raise HTTPException(403, detail={"code": mail_acl_code, "message": mail_acl_msg})
        with db.session() as conn:
            fields["email_profile_id"] = _validate_bound_email_profile(
                conn, provided["email_profile_id"], self_id=profile_id
            )
    if "sms_phone" in provided:
        fields["sms_phone"] = _validate_bound_sms_phone(provided["sms_phone"])
    if "badge_text" in provided:
        fields["badge_text"] = re.sub(r"[\r\n\t\x00]+", " ", str(provided["badge_text"] or "")).strip()[:24]
    if "badge_color" in provided:
        fields["badge_color"] = _validate_badge_color(provided["badge_color"])
    if "external_id" in provided:
        fields["external_id"] = _clean_external_id(provided["external_id"])
    if "startup_urls" in provided and payload.startup_urls is not None:
        fields["startup_urls"] = json.dumps(payload.startup_urls, ensure_ascii=False)
    if "tags" in provided and payload.tags is not None:
        fields["tags"] = json.dumps(payload.tags, ensure_ascii=False)
    if payload.fingerprint is not None:
        if row["status"] == "running":
            raise HTTPException(
                409, detail={"code": "PROFILE_RUNNING", "message": "运行中的环境不能修改指纹"}
            )
        fields["fingerprint"] = json.dumps(payload.fingerprint, ensure_ascii=False)
    has_plat_creds = "platform_credentials" in provided and payload.platform_credentials is not None
    if has_plat_creds:
        try:
            for item in payload.platform_credentials or []:
                if isinstance(item, dict) and str(item.get("totp_secret") or "").strip():
                    social_accounts.parse_totp_input(str(item["totp_secret"]))
        except (ValueError, social_accounts.TOTPError) as exc:
            raise HTTPException(422, detail={"code": "INVALID_TOTP_SECRET", "message": str(exc)}) from exc

    module_changed = (
        ("modules" in provided and provided["modules"] is not None)
        or ("module" in provided and provided["module"] is not None)
    )
    if not fields and not module_changed and not has_plat_creds:
        return {"data": serialize_profile(get_profile_row(profile_id))}

    if fields or module_changed:
        fields["updated_at"] = db.now()
        assignments = ", ".join(f"{key}=?" for key in fields)
        try:
            with db.session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                needs_stopped_profile = runtime_changed
                if "proxy_id" in fields:
                    if fields["proxy_id"]:
                        _check_chromium_proxy(conn, fields["proxy_id"])
                    current = conn.execute("SELECT proxy_id FROM profiles WHERE id=?", (profile_id,)).fetchone()
                    if current and current["proxy_id"] != fields["proxy_id"]:
                        needs_stopped_profile = True
                if needs_stopped_profile and launcher._active_session(conn, profile_id):
                    raise HTTPException(409, detail={"code": "PROFILE_RUNNING", "message": "请先关闭环境再修改内核设置"})
                where = "id=?"
                expected = [profile_id]
                if runtime_changed or "proxy_id" in fields:
                    # A second PATCH must not invalidate the combination just
                    # checked. IS handles nullable coordinates as well.
                    for key in (*_RUNTIME_FIELDS, "proxy_id", "locale_auto"):
                        where += f" AND {key} IS ?"
                        expected.append(row[key])
                if "startup_page" in fields or "startup_urls" in fields:
                    where += " AND startup_page IS ? AND startup_urls IS ?"
                    expected.extend((row["startup_page"], row["startup_urls"]))
                if conn.execute(f"UPDATE profiles SET {assignments} WHERE {where}",
                                (*fields.values(), *expected)).rowcount == 0:
                    raise HTTPException(409, detail={"code": "PROFILE_CHANGED", "message": "环境设置已变更，请刷新后重试。"})
                if module_changed:
                    _set_profile_module(conn, profile_id, _normalize_modules(provided.get("modules"), provided.get("module")))
        except sqlite3.IntegrityError as exc:
            raise _profile_integrity_error(exc) from exc

    if has_plat_creds:
        eff_name = str(fields.get("name") or row["name"]).strip()
        secret_vault.sync_profile_platform_credentials(
            profile_id, eff_name, payload.platform_credentials or []
        )
    db.log("profile.update", profile_id, {"fields": list(fields) + (["platform_credentials"] if has_plat_creds else []) + (["module"] if module_changed else [])})
    return {"data": serialize_profile(get_profile_row(profile_id))}


@router.delete("/api/v1/profiles/{profile_id}")
def delete_profile(profile_id: str, delete_data: bool = False):
    result = recycle.delete_profiles([profile_id], delete_data)[0]
    if not result["ok"]:
        raise HTTPException(result["status_code"], detail=result["error"])
    db.log("profile.delete", profile_id, {"delete_data": delete_data})
    return {"data": {"id": profile_id, "deleted": True}}

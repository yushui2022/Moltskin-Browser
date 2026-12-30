"""Account CRUD, profile discovery, session reset, cookie export, quota refresh, and custom providers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import time
from typing import Any

from moltskin.services.core import (
    ai_web_ops,
    chromium_presets,
    config,
    cookies as cookie_store,
    db,
    launcher,
    live_view,
    recycle,
    social_accounts,
)

from .. import providers as provider_catalog
from .. import quota_probes
from .schema import (
    _facade,
    _fetch_account_rows,
    _parse_cookie_input,
    _profile_permitted,
    ensure_tables,
)
from .serialization import _effective_probe_auth_state, _serialize_account_row


def create_account(payload: dict[str, Any]) -> dict[str, Any]:
    raw_provider_id = str(payload.get("provider_id") or "chatgpt").strip().lower()
    alias = str(payload.get("alias") or payload.get("name") or "").strip()[:120]
    existing_profile_id = str(payload.get("profile_id") or "").strip()
    proxy_id = str(payload.get("proxy_id") or "").strip() or None
    timezone_str = str(payload.get("timezone") or "").strip()
    fp_mode = "isolated_persona" if payload.get("fp_mode") == "isolated_persona" else "pure_native"
    run_mode = "protocol" if payload.get("run_mode") == "protocol" else "web"
    raw_cookies = payload.get("cookies")
    ts = db.now()

    with db.session() as conn:
        ensure_tables(conn)
        ai_web_ops._ensure_ai_table(conn)
        prov = provider_catalog.resolve_provider(conn, raw_provider_id)
        if prov is None:
            raise ValueError(f"不支持的 AI 平台：{raw_provider_id}")

        parsed_cookies: list[dict[str, Any]] = []
        if raw_cookies not in (None, ""):
            parsed_cookies, _ = _parse_cookie_input(raw_cookies, prov)

        if existing_profile_id:
            prof = conn.execute("SELECT * FROM profiles WHERE id = ?", (existing_profile_id,)).fetchone()
            if prof is None:
                raise ValueError("所选浏览器窗口不存在")
            dup = conn.execute(
                "SELECT id FROM ext_ai_accounts WHERE profile_id = ? AND provider_id = ?",
                (existing_profile_id, prov.id),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"该浏览器窗口已绑定到 {prov.short_name}")
            if parsed_cookies and str(prof["status"] or "") == "running":
                raise ValueError("请先关闭目标浏览器窗口再导入 Cookie")
            profile_id = existing_profile_id
            profile_dir = config.stored_profile_directory(profile_id, str(prof["user_data_dir"]))
            if not alias:
                alias = str(prof["account_username"] or prof["name"] or prov.short_name).strip()
        else:
            px_country = ""
            px_tz = ""
            if proxy_id:
                px_row = conn.execute("SELECT country, timezone FROM proxies WHERE id = ?", (proxy_id,)).fetchone()
                if px_row is None:
                    raise ValueError("所选代理不存在")
                px_country = str(px_row["country"] or "").strip()
                px_tz = str(px_row["timezone"] or "").strip()

            existing_hw = chromium_presets.load_existing_hardware_signatures(conn)
            preset = chromium_presets.generate_chromium_preset(
                "auto",
                proxy_country=px_country,
                proxy_timezone=timezone_str or px_tz,
                exclude_signatures=existing_hw or None,
            )
            from moltskin.services.core import profile_defaults

            eff_lang = str(preset.get("browser_language") or "").strip()
            eff_tz = timezone_str or str(preset.get("browser_timezone") or "").strip()
            if timezone_str:
                eff_locale_auto = 0
                eff_lang = eff_lang or ("zh-CN" if not prov.overseas else "en-US")
            elif proxy_id:
                if not px_country:
                    eff_lang = ""
                    eff_tz = ""
                eff_locale_auto = 1
            else:
                ip_lang, ip_tz = profile_defaults.resolve_ip_locale(allow_cached_direct_ip=True)
                if ip_lang and ip_tz:
                    eff_lang = ip_lang
                    eff_tz = ip_tz
                else:
                    eff_lang = ""
                    eff_tz = ""
                eff_locale_auto = 1

            use_noise = 1 if fp_mode == "isolated_persona" else 0
            profile_id = f"pf_{os.urandom(6).hex()}"
            desired_name = alias or f"{prov.short_name}"
            prof_name = db.available_profile_name(conn, desired_name)
            profile_dir = config.PROFILES_DIR / profile_id
            profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            next_ord = int(conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM profiles").fetchone()[0])

            grp = conn.execute(
                "SELECT id FROM groups WHERE id = ? OR name = ?",
                (ai_web_ops.AI_WEB_GROUP_ID, ai_web_ops.AI_WEB_GROUP_NAME),
            ).fetchone()
            if grp is None:
                conn.execute(
                    "INSERT OR IGNORE INTO groups(id, name, parent_id, sort_order, created_at, updated_at) "
                    "VALUES (?, ?, NULL, 28, ?, ?)",
                    (ai_web_ops.AI_WEB_GROUP_ID, ai_web_ops.AI_WEB_GROUP_NAME, ts, ts),
                )
                grp = conn.execute("SELECT id FROM groups WHERE id = ?", (ai_web_ops.AI_WEB_GROUP_ID,)).fetchone()
            gid = str(grp["id"]) if grp else None

            policies = profile_defaults.normalize_new_profile_policies(
                has_proxy=bool(proxy_id),
                chromium_user_agent=str(preset.get("chromium_user_agent") or ""),
                cross_os_simulated=bool(preset.get("cross_os_simulated")),
            )
            eff_local_fonts = policies["local_fonts"]
            eff_webrtc = policies["webrtc_policy"]
            eff_ua = policies["chromium_user_agent"]

            social_plat = prov.id if prov.id in social_accounts.SOCIAL_PLATFORMS else "custom"
            conn.execute(
                """
                INSERT INTO profiles (
                  id, name, group_id, proxy_id, tags, remark, os, engine,
                  chromium_platform, chromium_user_agent, chromium_webgl,
                  chromium_screen, browser_window_size,
                  browser_language, browser_timezone, locale_auto,
                  local_fonts, geolocation, webrtc_policy,
                  chromium_hardware_concurrency, chromium_device_memory,
                  chromium_canvas_noise, chromium_audio_noise,
                  startup_page, startup_urls, social_platform,
                  sort_order, user_data_dir, status, created_at, updated_at
                ) VALUES (
                  ?, ?, ?, ?, ?, ?, 'native', 'chromium',
                  ?, ?, ?,
                  ?, ?,
                  ?, ?, ?,
                  ?, 'auto', ?,
                  ?, ?,
                  ?, ?,
                  'custom', ?, ?,
                  ?, ?, 'ready', ?, ?
                )
                """,
                (
                    profile_id,
                    prof_name,
                    gid,
                    proxy_id,
                    json.dumps([prov.short_name, "AI多账号"], ensure_ascii=False),
                    f"{prov.name} 隔离账号（AI 多账号与额度插件）",
                    preset["chromium_platform"],
                    eff_ua,
                    preset["chromium_webgl"],
                    preset["chromium_screen"],
                    preset["browser_window_size"],
                    eff_lang,
                    eff_tz,
                    eff_locale_auto,
                    eff_local_fonts,
                    eff_webrtc,
                    preset["chromium_hardware_concurrency"],
                    preset["chromium_device_memory"],
                    use_noise,
                    use_noise,
                    json.dumps([prov.entry_url], ensure_ascii=False),
                    social_plat,
                    next_ord,
                    str(profile_dir),
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO profile_modules(profile_id, module) VALUES (?, 'ai_web')",
                (profile_id,),
            )
            if prov.id in ai_web_ops.AI_WEB_CATALOG:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, updated_at)
                    VALUES (?, ?, ?, 0, '', ?, ?)
                    """,
                    (profile_id, prov.id, fp_mode, preset["template_label"], ts),
                )
            if not alias:
                alias = prof_name

        if parsed_cookies:
            with cookie_store.pending_lock(profile_dir):
                cookie_store.write_cookies(profile_dir, parsed_cookies, mode="merge", engine="chromium")

        # Analyze stored cookies immediately for initial auth & expiry metadata
        prof_row_dict = dict(conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone())
        init_probe = quota_probes.probe_account(prof_row_dict, None, prov, allow_network=False)

        account_id = f"aia_{os.urandom(6).hex()}"
        next_sort = int(
            conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM ext_ai_accounts WHERE provider_id = ?",
                (prov.id,),
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO ext_ai_accounts (
              id, profile_id, provider_id, alias, email, run_mode, pinned, sort_order,
              auth_state, cookie_expires_at, cookie_session_only, cookie_count,
              created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                profile_id,
                prov.id,
                alias,
                alias if "@" in alias else "",
                run_mode,
                next_sort,
                _effective_probe_auth_state(init_probe, None),
                init_probe.cookie_expires_at,
                1 if init_probe.cookie_session_only else 0,
                init_probe.cookie_count,
                ts,
                ts,
            ),
        )
        prov_map = {p.id: p for p in provider_catalog.list_all_providers(conn)}
        row = _fetch_account_rows(conn, account_id=account_id)[0]
        result = _serialize_account_row(row, prov_map)

    db.log("ai_accounts.create", profile_id, {"account_id": account_id, "provider_id": raw_provider_id})
    return result


def discover_existing_profiles(
    *,
    allowed_profile_ids: frozenset[str] | None = None,
    excluded_profile_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Scan existing Moltskin profiles tagged with AI platforms/URLs and link unlinked ones."""
    ts = db.now()
    linked: list[dict[str, Any]] = []
    with db.session() as conn:
        ensure_tables(conn)
        provs = provider_catalog.list_all_providers(conn)
        prov_map = {p.id: p for p in provs}
        existing_pairs = {
            (str(r["profile_id"]), str(r["provider_id"]))
            for r in conn.execute("SELECT profile_id, provider_id FROM ext_ai_accounts").fetchall()
        }
        profiles = conn.execute("SELECT * FROM profiles ORDER BY sort_order ASC, created_at ASC").fetchall()
        for prof in profiles:
            pid = str(prof["id"])
            if not _profile_permitted(pid, allowed_profile_ids, excluded_profile_ids):
                continue
            urls: list[str] = []
            try:
                raw_urls = json.loads(prof["startup_urls"] or "[]")
                if isinstance(raw_urls, list):
                    urls = [str(u) for u in raw_urls]
            except ValueError:
                pass
            inferred = provider_catalog.infer_provider_from_url_or_platform(str(prof["social_platform"] or ""), urls)
            if not inferred or inferred not in prov_map:
                continue
            if (pid, inferred) in existing_pairs:
                continue
            prov = prov_map[inferred]
            init_probe = quota_probes.probe_account(dict(prof), None, prov, allow_network=False)
            acc_id = f"aia_{os.urandom(6).hex()}"
            next_sort = int(
                conn.execute(
                    "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM ext_ai_accounts WHERE provider_id = ?",
                    (inferred,),
                ).fetchone()[0]
            )
            alias = str(prof["account_username"] or prof["name"] or prov.short_name).strip()
            conn.execute(
                """
                INSERT INTO ext_ai_accounts (
                  id, profile_id, provider_id, alias, email, run_mode, pinned, sort_order,
                  auth_state, cookie_expires_at, cookie_session_only, cookie_count,
                  created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'web', 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acc_id,
                    pid,
                    inferred,
                    alias,
                    alias if "@" in alias else "",
                    next_sort,
                    _effective_probe_auth_state(init_probe, None),
                    init_probe.cookie_expires_at,
                    1 if init_probe.cookie_session_only else 0,
                    init_probe.cookie_count,
                    ts,
                    ts,
                ),
            )
            existing_pairs.add((pid, inferred))
            linked.append({"id": acc_id, "profile_id": pid, "provider_id": inferred, "alias": alias})

    return {"discovered": len(linked), "items": linked}


def update_account(account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    ts = db.now()
    with db.session() as conn:
        ensure_tables(conn)
        rows = _fetch_account_rows(conn, account_id=account_id)
        if not rows:
            raise KeyError("AI 账号不存在")
        cur = rows[0]
        profile_id = str(cur["profile_id"])
        prov = provider_catalog.resolve_provider(conn, str(cur["provider_id"]))
        if prov is None:
            raise KeyError("关联平台不存在")

        new_alias = str(payload["alias"]).strip()[:120] if "alias" in payload else str(cur["alias"] or "")
        new_run_mode = str(payload["run_mode"]) if payload.get("run_mode") in ("web", "protocol") else str(cur["run_mode"] or "web")
        new_pinned = (1 if payload["pinned"] else 0) if "pinned" in payload else int(cur["pinned"] or 0)

        # Optional proxy / timezone update on underlying Moltskin profile
        prof_updates: list[str] = []
        prof_params: list[Any] = []
        if "proxy_id" in payload:
            px_val = str(payload.get("proxy_id") or "").strip() or None
            if px_val:
                if conn.execute("SELECT 1 FROM proxies WHERE id = ?", (px_val,)).fetchone() is None:
                    raise ValueError("所选代理不存在")
            prof_updates.append("proxy_id = ?")
            prof_params.append(px_val)
        if "timezone" in payload:
            tz_val = str(payload.get("timezone") or "").strip()
            prof_updates.append("browser_timezone = ?")
            prof_params.append(tz_val)
            prof_updates.append("locale_auto = ?")
            prof_params.append(0 if tz_val else 1)
        if prof_updates:
            prof_updates.append("updated_at = ?")
            prof_params.append(ts)
            prof_params.append(profile_id)
            conn.execute(f"UPDATE profiles SET {', '.join(prof_updates)} WHERE id = ?", tuple(prof_params))

        # Optional Cookie import
        cookie_updated = False
        raw_cookies = payload.get("cookies")
        if raw_cookies not in (None, ""):
            if str(cur["profile_status"] or "") == "running":
                raise ValueError("请先关闭该账号对应的浏览器窗口再导入 Cookie")
            parsed_cookies, _ = _parse_cookie_input(raw_cookies, prov)
            if not parsed_cookies:
                raise ValueError("未解析到有效 Cookie")
            pdir = config.stored_profile_directory(profile_id, str(cur["user_data_dir"]))
            mode = "replace" if payload.get("cookie_mode") == "replace" else "merge"
            with cookie_store.pending_lock(pdir):
                cookie_store.write_cookies(pdir, parsed_cookies, mode=mode, engine="chromium")
            cookie_updated = True

        # Optional manual quota / auth update (also handy for platforms without public quota APIs)
        auth_state = str(cur["auth_state"] or "unknown")
        cookie_exp = cur["cookie_expires_at"]
        cookie_sess = int(cur["cookie_session_only"] or 0)
        cookie_cnt = int(cur["cookie_count"] or 0)
        if cookie_updated:
            prof_dict = dict(conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone())
            probe = quota_probes.probe_account(prof_dict, None, prov, allow_network=False)
            auth_state = _effective_probe_auth_state(probe, auth_state)
            cookie_exp = probe.cookie_expires_at
            cookie_sess = 1 if probe.cookie_session_only else 0
            cookie_cnt = probe.cookie_count

        conn.execute(
            """
            UPDATE ext_ai_accounts
               SET alias = ?, run_mode = ?, pinned = ?, auth_state = ?,
                   cookie_expires_at = ?, cookie_session_only = ?, cookie_count = ?, updated_at = ?
             WHERE id = ?
            """,
            (new_alias, new_run_mode, new_pinned, auth_state, cookie_exp, cookie_sess, cookie_cnt, ts, account_id),
        )
        prov_map = {p.id: p for p in provider_catalog.list_all_providers(conn)}
        updated_row = _fetch_account_rows(conn, account_id=account_id)[0]
        return _serialize_account_row(updated_row, prov_map)


def set_pinned(account_id: str, pinned: bool) -> dict[str, Any]:
    return update_account(account_id, {"pinned": bool(pinned)})


def set_cooldown(account_id: str, minutes: int = 15) -> dict[str, Any]:
    ts = db.now()
    cd_until = (time.time() + max(0, int(minutes)) * 60.0) if int(minutes) > 0 else None
    with db.session() as conn:
        ensure_tables(conn)
        cur = conn.execute(
            "UPDATE ext_ai_accounts SET cooldown_until = ?, updated_at = ? WHERE id = ?",
            (cd_until, ts, account_id),
        )
        if cur.rowcount == 0:
            raise KeyError("AI 账号不存在")
        prov_map = {p.id: p for p in provider_catalog.list_all_providers(conn)}
        row = _fetch_account_rows(conn, account_id=account_id)[0]
        return _serialize_account_row(row, prov_map)


def remove_account(account_id: str, *, trash_profile: bool = False) -> dict[str, Any]:
    with db.session() as conn:
        ensure_tables(conn)
        row = conn.execute("SELECT id, profile_id FROM ext_ai_accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise KeyError("AI 账号不存在")
        profile_id = str(row["profile_id"])
        conn.execute("DELETE FROM ext_ai_accounts WHERE id = ?", (account_id,))

    trashed = False
    if trash_profile:
        try:
            recycle.archive(profile_id)
            trashed = True
        except Exception:  # noqa: BLE001
            trashed = False

    db.log("ai_accounts.remove", profile_id, {"account_id": account_id, "trashed_profile": trashed})
    return {"id": account_id, "profile_id": profile_id, "deleted": True, "trashed_profile": trashed}


def clear_session_and_relogin(account_id: str, *, relaunch: bool = True) -> dict[str, Any]:
    with db.session() as conn:
        ensure_tables(conn)
        rows = _fetch_account_rows(conn, account_id=account_id)
        if not rows:
            raise KeyError("AI 账号不存在")
        cur = rows[0]
        profile_id = str(cur["profile_id"])
        profile_dir = config.stored_profile_directory(profile_id, str(cur["user_data_dir"]))
        sess_row = conn.execute(
            "SELECT id FROM sessions WHERE profile_id=? AND state IN ('starting','running','stopping') "
            "ORDER BY started_at DESC LIMIT 1",
            (profile_id,),
        ).fetchone()

    if sess_row is not None:
        live_view.live_manager.stop(profile_id)
        try:
            launcher.stop(str(sess_row["id"]))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法停止正在运行的窗口，已中止清除会话：{exc}") from exc

    with db.session() as conn:
        still_active = conn.execute(
            "SELECT id FROM sessions WHERE profile_id=? AND state IN ('starting','running','stopping') LIMIT 1",
            (profile_id,),
        ).fetchone()
    if still_active is not None or launcher.chromium.chromium_owns_directory(profile_dir):
        raise RuntimeError("窗口仍在运行或仍被浏览器进程占用，已中止清除会话，请先关闭窗口后重试")

    with cookie_store.pending_lock(profile_dir):
        cookie_store.write_cookies(profile_dir, [], mode="replace", engine="chromium")

    ts = db.now()
    with db.session() as conn:
        conn.execute(
            """
            UPDATE ext_ai_accounts
               SET auth_state = 'logged_out',
                   quota_text = '',
                   quota_used_percent = NULL,
                   quota_remaining_percent = NULL,
                   quota_detail_json = '{}',
                   reset_text = '',
                   cookie_expires_at = NULL,
                   cookie_session_only = 0,
                   cookie_count = 0,
                   cooldown_until = NULL,
                   last_error = '',
                   updated_at = ?
             WHERE id = ?
            """,
            (ts, account_id),
        )
        prov_map = {p.id: p for p in provider_catalog.list_all_providers(conn)}
        row = _fetch_account_rows(conn, account_id=account_id)[0]
        account_data = _serialize_account_row(row, prov_map)

    launched = False
    launch_error = ""
    if relaunch:
        try:
            launcher.launch(profile_id, background=False)
            launched = True
        except Exception as exc:  # noqa: BLE001
            launch_error = str(exc)

    db.log("ai_accounts.clear_session", profile_id, {"account_id": account_id, "relaunched": launched})
    return {"account": account_data, "relaunched": launched, "launch_error": launch_error}


def export_account_cookies(account_id: str, fmt: str = "header") -> dict[str, Any]:
    with db.session() as conn:
        ensure_tables(conn)
        rows = _fetch_account_rows(conn, account_id=account_id)
        if not rows:
            raise KeyError("AI 账号不存在")
        cur = rows[0]
        prov = provider_catalog.resolve_provider(conn, str(cur["provider_id"]))
        if prov is None:
            raise KeyError("关联平台不存在")
        prof_row = dict(conn.execute("SELECT * FROM profiles WHERE id = ?", (cur["profile_id"],)).fetchone())

    all_cookies = quota_probes.read_profile_cookies_for_provider(prof_row, prov)
    cinfo = quota_probes.analyze_provider_cookies(all_cookies, prov)
    matched = cinfo["cookies"]
    if fmt == "json":
        text = json.dumps({"cookies": matched}, ensure_ascii=False, indent=2)
    elif fmt == "netscape":
        text = cookie_store.to_netscape(matched)
    else:
        text = str(cinfo["header"] or "")
    return {"count": len(matched), "format": fmt, "text": text}


def refresh_account_quota(account_id: str, *, allow_network: bool = True) -> dict[str, Any]:
    with db.session() as conn:
        ensure_tables(conn)
        rows = _fetch_account_rows(conn, account_id=account_id)
        if not rows:
            raise KeyError("AI 账号不存在")
        cur = rows[0]
        prov = provider_catalog.resolve_provider(conn, str(cur["provider_id"]))
        if prov is None:
            raise KeyError("关联平台不存在")
        prof_row = dict(conn.execute("SELECT * FROM profiles WHERE id = ?", (cur["profile_id"],)).fetchone())
        px_row = None
        if prof_row.get("proxy_id"):
            fetched_px = conn.execute("SELECT * FROM proxies WHERE id = ?", (prof_row["proxy_id"],)).fetchone()
            px_row = dict(fetched_px) if fetched_px else None

    probe = quota_probes.probe_account(prof_row, px_row, prov, allow_network=allow_network)
    ts = db.now()

    with db.session() as conn:
        cur_row = conn.execute("SELECT * FROM ext_ai_accounts WHERE id = ?", (account_id,)).fetchone()
        if cur_row is None:
            raise KeyError("AI 账号不存在")
        email = probe.email or str(cur_row["email"] or "")
        alias = str(cur_row["alias"] or "")
        if probe.email and (not alias or alias == str(prof_row.get("name") or "") or alias == prov.short_name):
            alias = probe.email
        avatar = probe.avatar_url or str(cur_row["avatar_url"] or "")
        eff_auth_state = _effective_probe_auth_state(probe, str(cur_row["auth_state"] or "unknown"))
        detail_json = (
            json.dumps(probe.quota_detail.to_dict(), ensure_ascii=False)
            if probe.quota_detail is not None
            else (str(cur_row["quota_detail_json"] or "{}") if eff_auth_state != "logged_out" else "{}")
        )
        quota_text = probe.quota_text if probe.quota_text else ("" if eff_auth_state == "logged_out" else str(cur_row["quota_text"] or ""))
        used_pct = probe.quota_used_percent if probe.quota_detail is not None else (None if eff_auth_state == "logged_out" else cur_row["quota_used_percent"])
        rem_pct = probe.quota_remaining_percent if probe.quota_detail is not None else (None if eff_auth_state == "logged_out" else cur_row["quota_remaining_percent"])
        reset_text = probe.reset_text if probe.quota_detail is not None else ("" if eff_auth_state == "logged_out" else str(cur_row["reset_text"] or ""))

        conn.execute(
            """
            UPDATE ext_ai_accounts
               SET alias = ?,
                   email = ?,
                   avatar_url = ?,
                   auth_state = ?,
                   quota_text = ?,
                   quota_used_percent = ?,
                   quota_remaining_percent = ?,
                   quota_detail_json = ?,
                   reset_text = ?,
                   cookie_expires_at = ?,
                   cookie_session_only = ?,
                   cookie_count = ?,
                   last_sync_at = ?,
                   last_error = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (
                alias,
                email,
                avatar,
                eff_auth_state,
                quota_text,
                used_pct,
                rem_pct,
                detail_json,
                reset_text,
                probe.cookie_expires_at,
                1 if probe.cookie_session_only else 0,
                probe.cookie_count,
                ts,
                probe.error[:240],
                ts,
                account_id,
            ),
        )
        prov_map = {p.id: p for p in provider_catalog.list_all_providers(conn)}
        updated = _fetch_account_rows(conn, account_id=account_id)[0]
        return _serialize_account_row(updated, prov_map)


def refresh_all_quotas(
    provider_id: str = "all",
    *,
    allow_network: bool = True,
    allowed_profile_ids: frozenset[str] | None = None,
    excluded_profile_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    refresh_one = _facade("refresh_account_quota", refresh_account_quota)
    with db.session() as conn:
        rows = _fetch_account_rows(conn, provider_id=provider_id)
    if allowed_profile_ids is not None or excluded_profile_ids:
        rows = [
            r
            for r in rows
            if _profile_permitted(str(r["profile_id"]), allowed_profile_ids, excluded_profile_ids)
        ]
    ids = [str(r["id"]) for r in rows]
    if not ids:
        return {"refreshed": 0, "failed": 0, "accounts": []}

    results: list[dict[str, Any]] = []
    failed = 0
    max_workers = min(4, len(ids))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(refresh_one, aid, allow_network=allow_network): aid for aid in ids}
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:  # noqa: BLE001
                failed += 1
    return {"refreshed": len(results), "failed": failed, "accounts": results}


def create_custom_provider(payload: dict[str, Any]) -> dict[str, Any]:
    pid, name, short_name, entry_url, hosts, color = provider_catalog.validate_custom_provider_input(payload)
    ts = db.now()
    with db.session() as conn:
        ensure_tables(conn)
        if conn.execute("SELECT 1 FROM ext_ai_custom_providers WHERE id = ?", (pid,)).fetchone() is not None:
            pid = f"{pid[:32]}-{os.urandom(2).hex()}"
        conn.execute(
            """
            INSERT INTO ext_ai_custom_providers(id, name, short_name, entry_url, allowed_hosts_json, color, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, name, short_name, entry_url, json.dumps(hosts, ensure_ascii=False), color, ts),
        )
        row = conn.execute("SELECT * FROM ext_ai_custom_providers WHERE id = ?", (pid,)).fetchone()
        spec = provider_catalog.row_to_custom_spec(row)
    return spec.to_dict(count=0)


def delete_custom_provider(provider_id: str) -> dict[str, Any]:
    clean = str(provider_id or "").strip().lower()
    if not clean.startswith("custom-"):
        raise ValueError("内置平台不可删除")
    with db.session() as conn:
        ensure_tables(conn)
        cur = conn.execute("DELETE FROM ext_ai_custom_providers WHERE id = ?", (clean,))
        if cur.rowcount == 0:
            raise KeyError("自定义站点不存在")
        conn.execute("DELETE FROM ext_ai_accounts WHERE provider_id = ?", (clean,))
    return {"id": clean, "deleted": True}

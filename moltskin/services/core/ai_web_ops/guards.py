"""AI anti-ban window creation, hardening, IP-lock pre-launch guard, and 5-gate health checks."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from typing import Any

from .. import config, db, proxy_checker, secret_store, social_accounts, vault as secret_vault
from .catalog import (
    AI_WEB_CATALOG,
    AI_WEB_GROUP_ID,
    AI_WEB_GROUP_NAME,
    _OVERSEAS_AI_BLOCKED_REGIONS,
    _build_hardened_bundle,
    _ensure_ai_table,
    _primary_ai_platform,
)
from .scoring import _audit_row, _compute_ip_score, _score_tier_meta, list_dashboard


def _facade(name: str, default: Any) -> Any:
    pkg = sys.modules.get("moltskin.services.core.ai_web_ops")
    return getattr(pkg, name, default) if pkg is not None else default


def create_stable_window(payload: dict[str, Any]) -> dict[str, Any]:
    raw_plat = str(payload.get("platform") or "claude").strip().lower()
    if raw_plat not in AI_WEB_CATALOG:
        raise ValueError(f"不支持的 AI 网页平台：{raw_plat}")
    cat = AI_WEB_CATALOG[raw_plat]
    fp_mode = str(payload.get("fp_mode") or "pure_native").strip()
    if fp_mode not in ("pure_native", "isolated_persona"):
        fp_mode = "pure_native"

    proxy_id = str(payload.get("proxy_id") or "").strip() or None
    ip_lock = 1 if bool(payload.get("ip_lock", bool(proxy_id))) else 0
    existing_pid = str(payload.get("profile_id") or "").strip()
    uname = str(payload.get("account_username") or "").strip()[:160]
    raw_pw = str(payload.get("account_password") or "")
    ts = db.now()

    with db.session() as conn:
        _ensure_ai_table(conn)
        grp = conn.execute("SELECT id FROM groups WHERE id = ? OR name = ?", (AI_WEB_GROUP_ID, AI_WEB_GROUP_NAME)).fetchone()
        if grp is None:
            conn.execute(
                "INSERT OR IGNORE INTO groups(id, name, parent_id, sort_order, created_at, updated_at) "
                "VALUES (?, ?, NULL, 28, ?, ?)",
                (AI_WEB_GROUP_ID, AI_WEB_GROUP_NAME, ts, ts),
            )
            grp = conn.execute("SELECT id FROM groups WHERE id = ? OR name = ?", (AI_WEB_GROUP_ID, AI_WEB_GROUP_NAME)).fetchone()
        gid = str(grp["id"]) if grp else None

        if existing_pid:
            prof = conn.execute("SELECT * FROM profiles WHERE id = ?", (existing_pid,)).fetchone()
            if prof is None:
                raise ValueError("所选浏览器窗口不存在")
            eff_proxy_id = proxy_id or (str(prof["proxy_id"]) if prof["proxy_id"] else None)
            preset, px_exit_ip = _build_hardened_bundle(conn, raw_plat, fp_mode=fp_mode, proxy_id=eff_proxy_id)
            cur_plats = social_accounts.parse_platforms(prof["social_platform"] or "")
            if raw_plat not in cur_plats:
                cur_plats.append(raw_plat)
            conn.execute(
                """
                UPDATE profiles SET
                  proxy_id = COALESCE(?, proxy_id),
                  social_platform = ?,
                  chromium_platform = ?,
                  chromium_user_agent = ?,
                  chromium_webgl = ?,
                  chromium_screen = ?,
                  browser_window_size = ?,
                  browser_language = ?,
                  browser_timezone = ?,
                  locale_auto = ?,
                  local_fonts = ?,
                  geolocation = 'auto',
                  webrtc_policy = ?,
                  chromium_hardware_concurrency = ?,
                  chromium_device_memory = ?,
                  chromium_canvas_noise = ?,
                  chromium_audio_noise = ?,
                  updated_at = ?
                WHERE id = ?
                """,
                (
                    proxy_id,
                    ",".join(cur_plats),
                    preset["chromium_platform"],
                    preset["chromium_user_agent"],
                    preset["chromium_webgl"],
                    preset["chromium_screen"],
                    preset["browser_window_size"],
                    preset["browser_language"],
                    preset["browser_timezone"],
                    int(preset.get("locale_auto", 1)),
                    preset["local_fonts"],
                    preset["webrtc_policy"],
                    preset["chromium_hardware_concurrency"],
                    preset["chromium_device_memory"],
                    preset["chromium_canvas_noise"],
                    preset["chromium_audio_noise"],
                    ts,
                    existing_pid,
                ),
            )
            pid = existing_pid
            prof_name = str(prof["name"])
        else:
            preset, px_exit_ip = _build_hardened_bundle(conn, raw_plat, fp_mode=fp_mode, proxy_id=proxy_id)
            pid = f"pf_{os.urandom(6).hex()}"
            req_name = str(payload.get("name") or "").strip()
            prof_name = (
                db.available_profile_name(conn, req_name)
                if req_name
                else db.available_profile_name(conn, cat["label"])
            )
            pw_enc = (secret_store.encrypt(raw_pw) or "") if raw_pw else ""
            udd = config.PROFILES_DIR / pid
            udd.mkdir(mode=0o700, parents=True, exist_ok=True)
            mode_tag = "纯净真机" if fp_mode == "pure_native" else "微噪隔离"
            next_ord = int(conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM profiles").fetchone()[0])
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
                  account_username, account_password,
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
                  ?, ?,
                  ?, ?, 'ready', ?, ?
                )
                """,
                (
                    pid,
                    prof_name,
                    gid,
                    proxy_id,
                    json.dumps([cat["label"], "防封稳态", mode_tag], ensure_ascii=False),
                    f"{cat['label']} 防封稳定环境（同宿主真机画像）",
                    preset["chromium_platform"],
                    preset["chromium_user_agent"],
                    preset["chromium_webgl"],
                    preset["chromium_screen"],
                    preset["browser_window_size"],
                    preset["browser_language"],
                    preset["browser_timezone"],
                    int(preset.get("locale_auto", 1)),
                    preset["local_fonts"],
                    preset["webrtc_policy"],
                    preset["chromium_hardware_concurrency"],
                    preset["chromium_device_memory"],
                    preset["chromium_canvas_noise"],
                    preset["chromium_audio_noise"],
                    json.dumps([cat["url"]], ensure_ascii=False),
                    raw_plat,
                    uname,
                    pw_enc,
                    next_ord,
                    str(udd),
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO profile_modules(profile_id, module) VALUES (?, 'ai_web')",
                (pid,),
            )

        conn.execute(
            """
            INSERT INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              platform = excluded.platform,
              fp_mode = excluded.fp_mode,
              ip_lock = excluded.ip_lock,
              locked_exit_ip = CASE WHEN excluded.locked_exit_ip != '' THEN excluded.locked_exit_ip ELSE ai_web_guards.locked_exit_ip END,
              hardware_label = excluded.hardware_label,
              updated_at = excluded.updated_at
            """,
            (pid, raw_plat, fp_mode, ip_lock, px_exit_ip if ip_lock else "", preset["template_label"], ts),
        )

    if uname or raw_pw:
        secret_vault.sync_profile_platform_credentials(
            pid,
            prof_name,
            [{"platform": raw_plat, "username": uname, "password": raw_pw}],
        )

    db.log("ai_web.create", pid, {"platform": raw_plat, "fp_mode": fp_mode, "ip_lock": bool(ip_lock)})
    dash = _facade("list_dashboard", list_dashboard)()
    created_item = next((x for x in dash["windows"] if x["profile_id"] == pid), None)
    return created_item or {"profile_id": pid, "platform": raw_plat, "fp_mode": fp_mode}


def harden_window(profile_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    with db.session() as conn:
        _ensure_ai_table(conn)
        prof = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if prof is None:
            raise KeyError("浏览器窗口不存在")
        cur = conn.execute("SELECT * FROM ai_web_guards WHERE profile_id = ?", (profile_id,)).fetchone()
        plat = _primary_ai_platform(prof["social_platform"] or "", cur["platform"] if cur else "")
        fp_mode = str(body.get("fp_mode") or (cur["fp_mode"] if cur else "pure_native")).strip()
        if fp_mode not in ("pure_native", "isolated_persona"):
            fp_mode = "pure_native"
        preset, px_exit_ip = _build_hardened_bundle(
            conn,
            plat,
            fp_mode=fp_mode,
            proxy_id=str(prof["proxy_id"]) if prof["proxy_id"] else None,
        )
        ts = db.now()
        conn.execute(
            """
            UPDATE profiles SET
              chromium_platform = ?,
              chromium_user_agent = ?,
              chromium_webgl = ?,
              chromium_screen = ?,
              browser_window_size = ?,
              browser_language = ?,
              browser_timezone = ?,
              locale_auto = ?,
              local_fonts = ?,
              geolocation = 'auto',
              webrtc_policy = ?,
              chromium_hardware_concurrency = ?,
              chromium_device_memory = ?,
              chromium_canvas_noise = ?,
              chromium_audio_noise = ?,
              updated_at = ?
            WHERE id = ?
            """,
            (
                preset["chromium_platform"],
                preset["chromium_user_agent"],
                preset["chromium_webgl"],
                preset["chromium_screen"],
                preset["browser_window_size"],
                preset["browser_language"],
                preset["browser_timezone"],
                int(preset.get("locale_auto", 1)),
                preset["local_fonts"],
                preset["webrtc_policy"],
                preset["chromium_hardware_concurrency"],
                preset["chromium_device_memory"],
                preset["chromium_canvas_noise"],
                preset["chromium_audio_noise"],
                ts,
                profile_id,
            ),
        )
        ip_lock = int(cur["ip_lock"]) if cur else 0
        locked_ip = str(cur["locked_exit_ip"] or px_exit_ip) if (cur and ip_lock) else ""
        conn.execute(
            """
            INSERT INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              fp_mode = excluded.fp_mode,
              hardware_label = excluded.hardware_label,
              updated_at = excluded.updated_at
            """,
            (profile_id, plat, fp_mode, ip_lock, locked_ip, preset["template_label"], ts),
        )
    dash = _facade("list_dashboard", list_dashboard)()
    item = next((x for x in dash["windows"] if x["profile_id"] == profile_id), None)
    return item or {"profile_id": profile_id, "fp_mode": fp_mode}


def update_guard_settings(profile_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    with db.session() as conn:
        _ensure_ai_table(conn)
        prof = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if prof is None:
            raise KeyError("浏览器窗口不存在")
        cur = conn.execute("SELECT * FROM ai_web_guards WHERE profile_id = ?", (profile_id,)).fetchone()
        plat = _primary_ai_platform(prof["social_platform"] or "", cur["platform"] if cur else "")
        fp_mode = str(payload.get("fp_mode") if "fp_mode" in payload else (cur["fp_mode"] if cur else "pure_native")).strip()
        if fp_mode not in ("pure_native", "isolated_persona"):
            fp_mode = "pure_native"

        ip_lock = int(bool(payload["ip_lock"])) if "ip_lock" in payload else (int(cur["ip_lock"]) if cur else 0)
        px_exit_ip = ""
        if prof["proxy_id"]:
            px = conn.execute("SELECT exit_ip FROM proxies WHERE id = ?", (prof["proxy_id"],)).fetchone()
            if px is not None:
                px_exit_ip = str(px["exit_ip"] or "").strip()

        if ip_lock:
            locked_ip = str(payload.get("locked_exit_ip") or px_exit_ip or (cur["locked_exit_ip"] if cur else "")).strip()
        else:
            locked_ip = ""

        ts = db.now()
        if "fp_mode" in payload:
            use_noise = 1 if fp_mode == "isolated_persona" else 0
            conn.execute(
                "UPDATE profiles SET chromium_canvas_noise = ?, chromium_audio_noise = ?, updated_at = ? WHERE id = ?",
                (use_noise, use_noise, ts, profile_id),
            )

        hw_label = str(cur["hardware_label"]) if cur else ""
        conn.execute(
            """
            INSERT INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              fp_mode = excluded.fp_mode,
              ip_lock = excluded.ip_lock,
              locked_exit_ip = excluded.locked_exit_ip,
              updated_at = excluded.updated_at
            """,
            (profile_id, plat, fp_mode, ip_lock, locked_ip, hw_label, ts),
        )
    dash = _facade("list_dashboard", list_dashboard)()
    item = next((x for x in dash["windows"] if x["profile_id"] == profile_id), None)
    return item or {"profile_id": profile_id, "fp_mode": fp_mode, "ip_lock": bool(ip_lock)}


def check_pre_launch_ai_guard(
    conn: sqlite3.Connection,
    profile_row: sqlite3.Row | dict[str, Any],
    proxy_row: sqlite3.Row | dict[str, Any] | None,
) -> None:
    """Block accidental bare-IP or drifted-IP launches when AI `ip_lock == 1`."""
    from .. import launcher

    _ensure_ai_table(conn)
    pid = str(profile_row["id"])
    guard = conn.execute("SELECT * FROM ai_web_guards WHERE profile_id = ?", (pid,)).fetchone()
    if guard is None or int(guard["ip_lock"] or 0) != 1:
        return

    if proxy_row is None:
        raise launcher.LaunchError(
            "AI_GUARD_NO_PROXY",
            "AI 防封保护拦截：该窗口已开启「固定 IP 保护」，当前未绑定代理，已阻止本机直连启动以防秒封",
            409,
        )

    cur_ip = str(proxy_row.get("exit_ip") or "").strip()
    locked_ip = str(guard["locked_exit_ip"] or "").strip()
    if locked_ip and not cur_ip:
        raise launcher.LaunchError(
            "AI_GUARD_IP_UNCHECKED",
            f"AI 防封保护拦截：该窗口已锁定固定 IP ({locked_ip})，但当前代理尚未完成出口 IP 检测，请先测速确认出口 IP 一致后再启动",
            409,
        )
    if locked_ip and cur_ip and cur_ip != locked_ip:
        raise launcher.LaunchError(
            "AI_GUARD_IP_DRIFT",
            f"AI 防封保护拦截：当前代理出口 IP ({cur_ip}) 与锁定固定 IP ({locked_ip}) 不一致，已阻止跳 IP 启动",
            409,
        )
    if not locked_ip and cur_ip:
        conn.execute(
            "UPDATE ai_web_guards SET locked_exit_ip = ?, updated_at = ? WHERE profile_id = ?",
            (cur_ip, db.now(), pid),
        )


def remove_from_ai_guard(profile_id: str) -> bool:
    with db.session() as conn:
        _ensure_ai_table(conn)
        prof = conn.execute("SELECT id, social_platform FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if prof is None:
            return False
        conn.execute("DELETE FROM ai_web_guards WHERE profile_id = ?", (profile_id,))
        remaining = [
            k for k in social_accounts.parse_platforms(prof["social_platform"] or "")
            if k not in AI_WEB_CATALOG
        ]
        conn.execute(
            "UPDATE profiles SET social_platform = ?, updated_at = ? WHERE id = ?",
            (",".join(remaining), db.now(), profile_id),
        )
    return True


def check_ai_window(profile_id: str, *, probe_direct: bool = True) -> dict[str, Any]:
    """Run a live 5-gate anti-ban & anti-degradation check on an AI browser window."""
    with db.session() as conn:
        _ensure_ai_table(conn)
        prof = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if prof is None:
            raise KeyError("浏览器窗口不存在")
        proxy = (
            conn.execute("SELECT * FROM proxies WHERE id = ?", (prof["proxy_id"],)).fetchone()
            if prof["proxy_id"]
            else None
        )

    probe: dict[str, Any] = {}
    if proxy is not None:
        probe = proxy_checker.check_and_save(dict(proxy))
    elif probe_direct and bool(db.get_setting("direct_ip_probe_enabled", True)):
        try:
            probe = proxy_checker.check_direct_ip(force_refresh=False)
        except Exception as exc:  # noqa: BLE001
            probe = {"status": "failed", "error": str(exc)}

    now_iso = db.now()
    dash = _facade("list_dashboard", list_dashboard)()
    win = next((x for x in dash["windows"] if x["profile_id"] == profile_id), None)
    if win is None:
        # Ensure any generic profile checked via this endpoint still gets evaluated cleanly
        with db.session() as conn:
            row = conn.execute(
                """
                SELECT p.*, '' AS group_name, px.name AS proxy_name, px.protocol AS proxy_protocol,
                       px.host AS proxy_host, px.port AS proxy_port, px.exit_ip AS proxy_exit_ip,
                       px.country AS proxy_country, px.status AS proxy_status, px.latency_ms AS proxy_latency,
                       aw.platform AS ai_platform, aw.fp_mode AS ai_fp_mode, aw.ip_lock AS ai_ip_lock,
                       aw.locked_exit_ip AS ai_locked_exit_ip, aw.hardware_label AS ai_hardware_label
                  FROM profiles p
                  LEFT JOIN proxies px ON px.id = p.proxy_id
                  LEFT JOIN ai_web_guards aw ON aw.profile_id = p.id
                 WHERE p.id = ?
                """,
                (profile_id,),
            ).fetchone()
            plat_key = _primary_ai_platform(row["social_platform"] or "", row["ai_platform"] or "")
            audit = _audit_row(row, plat_key, [])
            cat = AI_WEB_CATALOG[plat_key]
            win = {
                "profile_id": profile_id,
                "name": row["name"],
                "platform": plat_key,
                "platform_label": cat["label"],
                "browser_language": row["browser_language"] or "en-US",
                "browser_timezone": row["browser_timezone"] or "跟随代理",
                "proxy_id": row["proxy_id"] or "",
                "proxy_name": row["proxy_name"] or "",
                "proxy_exit_ip": row["proxy_exit_ip"] or "",
                "proxy_country": row["proxy_country"] or "",
                "proxy_latency": row["proxy_latency"],
                **audit,
            }

    plat_key = str(win.get("platform") or "chatgpt")
    plat_label = str(win.get("platform_label") or AI_WEB_CATALOG.get(plat_key, {}).get("label") or "AI")
    has_proxy = bool(win.get("proxy_id"))
    ip_lock = bool(win.get("ip_lock"))
    locked_ip = str(win.get("locked_exit_ip") or "").strip()

    exit_ip = str(probe.get("exit_ip") or win.get("proxy_exit_ip") or "").strip()
    country = str(probe.get("country") or win.get("proxy_country") or "").strip().upper()
    tz = str(probe.get("timezone") or win.get("browser_timezone") or "").strip()
    latency_ms = probe.get("latency_ms") if probe.get("latency_ms") is not None else win.get("proxy_latency")
    isp_org = str(probe.get("isp_org") or "").strip()
    ip_type = str(probe.get("ip_type") or "unknown")
    ip_type_label = str(probe.get("ip_type_label") or ("系统直连网络" if not has_proxy else "待识别网络"))

    is_overseas_ai = plat_key != "deepseek"
    region_blocked = bool(is_overseas_ai and country in _OVERSEAS_AI_BLOCKED_REGIONS)

    # Lock initial IP automatically if `ip_lock` is on and proxy just resolved an IP
    if has_proxy and ip_lock and not locked_ip and exit_ip and probe.get("status") in ("ok", "slow"):
        with db.session() as conn:
            conn.execute(
                "UPDATE ai_web_guards SET locked_exit_ip = ?, updated_at = ? WHERE profile_id = ?",
                (exit_ip, now_iso, profile_id),
            )
        locked_ip = exit_ip

    ip_drifted = bool(has_proxy and ip_lock and locked_ip and exit_ip and locked_ip != exit_ip)

    checks: list[dict[str, str]] = []

    # 1. Proxy & Exit Region
    if has_proxy:
        if probe.get("status") == "failed":
            checks.append({
                "key": "proxy",
                "status": "block",
                "label": "代理连通与出口地区",
                "detail": f"代理连接失败：{probe.get('error') or '超时或无法连接代理服务器'}",
            })
        elif region_blocked:
            checks.append({
                "key": "proxy",
                "status": "block",
                "label": "代理与出口地区",
                "detail": f"出口 {exit_ip} 位于受限地区 ({country})，访问 {plat_label} 极易触发拦截或封号",
            })
        else:
            ms_txt = f"{latency_ms} ms" if latency_ms is not None else "连通正常"
            checks.append({
                "key": "proxy",
                "status": "pass",
                "label": "代理连通与出口地区",
                "detail": f"独立代理出口 {exit_ip}（{country or '海外地区'} · {ms_txt}）",
            })
    else:
        if ip_lock:
            checks.append({
                "key": "proxy",
                "status": "block",
                "label": "代理连通与出口地区",
                "detail": "已开启「未绑代理禁开」，当前尚未绑定独立代理，已阻止直连启动",
            })
        elif region_blocked:
            checks.append({
                "key": "proxy",
                "status": "warn",
                "label": "代理连通与出口地区",
                "detail": f"当前使用系统网络（{exit_ip or '直连'} · {country}），访问 {plat_label} 建议绑定美/日/新/英独立代理",
            })
        else:
            net_desc = f"{exit_ip} · {country}" if exit_ip else "本机系统网络"
            checks.append({
                "key": "proxy",
                "status": "warn" if is_overseas_ai else "pass",
                "label": "代理连通与出口地区",
                "detail": (
                    f"当前使用系统网络（{net_desc}），建议绑定独立静态代理防止出口 IP 变动"
                    if is_overseas_ai
                    else f"当前出口（{net_desc}）可直接访问 {plat_label}"
                ),
            })

    # 2. ISP / Network Type (Residential vs Datacenter PoW Degradation)
    if probe.get("status") == "failed" and has_proxy:
        checks.append({
            "key": "isp",
            "status": "warn",
            "label": "网络类型（防降智 / 防秒封）",
            "detail": "代理恢复连通后自动识别家庭宽带 ISP 或机房云服务器 IP",
        })
    elif ip_type == "datacenter":
        checks.append({
            "key": "isp",
            "status": "warn",
            "label": "网络类型（防降智 / 防秒封）",
            "detail": f"{ip_type_label}（{isp_org}）· 机房 IP 易触发 {plat_label} 算力降智或循环验证，建议换住宅/ISP 宽带",
        })
    elif isp_org:
        checks.append({
            "key": "isp",
            "status": "pass",
            "label": "网络类型（防降智 / 防秒封）",
            "detail": f"{ip_type_label}（{isp_org}）· 原生宽带信誉良好",
        })
    else:
        checks.append({
            "key": "isp",
            "status": "pass" if has_proxy else "warn",
            "label": "网络类型（防降智 / 防秒封）",
            "detail": "网络通信正常（绑定住宅/ISP 代理可降低人机验证与降智概率）" if not has_proxy else "代理通信正常",
        })

    # 3. Fixed IP Drift Lock & Multi-Account Shared IP Isolation
    if ip_drifted:
        checks.append({
            "key": "ip_lock",
            "status": "block",
            "label": "固定 IP 防跳变与多号隔离",
            "detail": f"出口 IP 已偏离锁定值（原锁定 {locked_ip} ≠ 当前 {exit_ip}），已触发防跳锁拦截",
        })
    elif win.get("shared_ip_conflict"):
        peer_issue = next((x for x in (win.get("issues") or []) if "共用" in x), "与同平台其他窗口共用同一代理 IP")
        checks.append({
            "key": "ip_lock",
            "status": "warn",
            "label": "固定 IP 防跳变与多号隔离",
            "detail": f"{peer_issue}，多账号高频并发易关联风控",
        })
    elif has_proxy and ip_lock:
        checks.append({
            "key": "ip_lock",
            "status": "pass",
            "label": "固定 IP 防跳变与多号隔离",
            "detail": f"已锁定固定出口 IP {locked_ip or exit_ip}，且无同平台撞 IP",
        })
    elif has_proxy:
        checks.append({
            "key": "ip_lock",
            "status": "pass",
            "label": "固定 IP 防跳变与多号隔离",
            "detail": "当前无同平台撞 IP（可在行内开启「锁定 IP」防止节点意外切换）",
        })
    else:
        checks.append({
            "key": "ip_lock",
            "status": "warn",
            "label": "固定 IP 防跳变与多号隔离",
            "detail": "绑定独立代理后可开启「锁定 IP」，防止代理掉线直连裸奔",
        })

    # 4. Same-Host Hardware Persona (Anti-Turnstile / Anti-PoW Degradation)
    if win.get("persona_ok"):
        checks.append({
            "key": "persona",
            "status": "pass",
            "label": "真机硬件指纹（防人机循环）",
            "detail": f"{win.get('hardware_short')} · {win.get('fp_mode_label')}，与宿主机系统一致无伪装破绽",
        })
    else:
        checks.append({
            "key": "persona",
            "status": "warn",
            "label": "真机硬件指纹（防人机循环）",
            "detail": "指纹尚未对齐宿主机原生 GPU 画像，点击下方「一键加固指纹」即可修复",
        })

    # 5. WebRTC Leak Protection & Locale/Timezone Alignment
    eff_tz_show = (tz or win.get("browser_timezone")) if has_proxy else (win.get("browser_timezone") or tz)
    if win.get("webrtc_ok") and win.get("locale_ok"):
        checks.append({
            "key": "webrtc",
            "status": "pass",
            "label": "WebRTC 防泄露与语言时区",
            "detail": f"WebRTC 已强制走代理 · 语言 {win.get('browser_language')} · 时区 {eff_tz_show}",
        })
    else:
        checks.append({
            "key": "webrtc",
            "status": "warn",
            "label": "WebRTC 防泄露与语言时区",
            "detail": "WebRTC 未锁代理或浏览器语言未对齐海外区域，存在真实地区暴露风险",
        })

    hard_blocked = bool(
        (not has_proxy and ip_lock)
        or (has_proxy and probe.get("status") == "failed")
        or ip_drifted
        or (has_proxy and region_blocked)
    )
    if any(c["status"] == "block" for c in checks):
        verdict = "block"
    elif any(c["status"] == "warn" for c in checks):
        verdict = "warn"
    else:
        verdict = "pass"

    live_ip_score = _compute_ip_score(
        plat_key=plat_key,
        has_proxy=has_proxy,
        proxy_status=str(probe.get("status") or ("ok" if exit_ip else "unchecked")),
        country=country,
        ip_type=ip_type,
        ip_lock=ip_lock,
        ip_drifted=ip_drifted,
        has_conflict=bool(win.get("shared_ip_conflict")),
        latency_ms=latency_ms,
    )
    live_fp_score = int(win.get("fp_score") or 0)
    live_total_score = round(live_ip_score * 0.55 + live_fp_score * 0.45)
    live_tier, live_score_label = _score_tier_meta(live_total_score)

    # Persist live probed ASN / IP type so table scores stay accurate across page refreshes
    if ip_type and ip_type != "unknown":
        with db.session() as conn:
            conn.execute(
                """
                INSERT INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, last_ip_type, last_isp_org, last_checked_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                  last_ip_type = excluded.last_ip_type,
                  last_isp_org = excluded.last_isp_org,
                  last_checked_at = excluded.last_checked_at,
                  updated_at = excluded.updated_at
                """,
                (
                    profile_id,
                    plat_key,
                    str(win.get("fp_mode") or "pure_native"),
                    1 if ip_lock else 0,
                    locked_ip,
                    str(win.get("hardware_short") or ""),
                    ip_type,
                    isp_org[:160],
                    now_iso,
                    now_iso,
                ),
            )

    clean_ip_for_link = exit_ip if (exit_ip and "." in exit_ip or ":" in exit_ip) else ""
    verify_links = [
        {
            "label": "Scamalytics 欺诈分",
            "url": f"https://scamalytics.com/ip/{clean_ip_for_link}" if clean_ip_for_link else "https://scamalytics.com/ip",
        },
        {
            "label": "Ping0 IP 纯净度",
            "url": f"https://ping0.cc/ip/{clean_ip_for_link}" if clean_ip_for_link else "https://ping0.cc/",
        },
        {"label": "BrowserScan 指纹", "url": "https://www.browserscan.net/"},
        {"label": "PixelScan 一致性", "url": "https://pixelscan.net/"},
    ]

    return {
        "profile_id": profile_id,
        "name": win.get("name") or "",
        "platform": plat_key,
        "platform_label": plat_label,
        "checked_at": now_iso,
        "verdict": verdict,
        "can_open": not hard_blocked,
        "has_proxy": has_proxy,
        "needs_harden": bool(win.get("needs_harden")),
        "stability_score": int(win.get("stability_score") or 0),
        "ip_score": live_ip_score,
        "fp_score": live_fp_score,
        "total_score": live_total_score,
        "score_tier": live_tier,
        "score_label": live_score_label,
        "external_verify_links": verify_links,
        "exit_ip": exit_ip or ("未绑代理" if not has_proxy else "连接失败"),
        "connection_mode": "独立代理" if has_proxy else "系统直连",
        "country": country,
        "timezone": tz,
        "latency_ms": latency_ms,
        "ip_type": ip_type,
        "ip_type_label": ip_type_label,
        "isp_org": isp_org,
        "checks": checks,
    }


def check_all_ai_windows(platform: str = "all") -> dict[str, Any]:
    """Batch-check all AI windows (reusing cached direct IP probe once so unpaid/unbound rows return fast)."""
    dash = _facade("list_dashboard", list_dashboard)(platform=platform)
    check_fn = _facade("check_ai_window", check_ai_window)
    reports: list[dict[str, Any]] = []
    pass_cnt = 0
    warn_cnt = 0
    block_cnt = 0
    for w in dash["windows"]:
        rep = check_fn(w["profile_id"], probe_direct=True)
        reports.append(rep)
        if rep["verdict"] == "pass":
            pass_cnt += 1
        elif rep["verdict"] == "warn":
            warn_cnt += 1
        else:
            block_cnt += 1
    return {
        "checked_count": len(reports),
        "pass_count": pass_cnt,
        "warn_count": warn_cnt,
        "block_count": block_cnt,
        "reports": reports,
    }

"""AI Anti-Ban catalog metadata, schema setup, and hardened fingerprint bundle builder."""

from __future__ import annotations

import os
import sqlite3
from typing import Any

from .. import chromium_presets, social_accounts

AI_WEB_GROUP_ID = "grp_preset_ai_web"
AI_WEB_GROUP_NAME = "AI · 防封稳定环境"

AI_WEB_CATALOG: dict[str, dict[str, str]] = {
    "claude": {
        "key": "claude",
        "label": "Claude",
        "icon": "claude",
        "url": "https://claude.ai/new",
        "risk_tag": "严防秒封 · 禁泄真实 IP",
        "summary": "强制 WebRTC 仅走代理阻断真实/局域网 IP 泄露，配合固定住宅 IP 防跳锁与原生真机硬件画像",
    },
    "chatgpt": {
        "key": "chatgpt",
        "label": "ChatGPT",
        "icon": "chatgpt",
        "url": "https://chatgpt.com/",
        "risk_tag": "防 PoW 降智 · 纯净真机",
        "summary": "采用零噪点原生同宿主 GPU 画像避免触发 Sentinel 算力降智，自动对齐出口国家时区与语言",
    },
    "gemini": {
        "key": "gemini",
        "label": "Gemini",
        "icon": "gemini",
        "url": "https://gemini.google.com/app",
        "risk_tag": "防异地二审 · 长效会话",
        "summary": "独立沙箱持久化 Google 登录 Cookie，严格同步代理地区语言与时区避免频繁手机验证码拦截",
    },
    "grok": {
        "key": "grok",
        "label": "Grok",
        "icon": "grok",
        "url": "https://grok.com/",
        "risk_tag": "过人机验证 · 同宿主画像",
        "summary": "消除跨系统字体与着色器伪装破绽，提升 Cloudflare Turnstile 真机信誉度减少循环验证",
    },
    "perplexity": {
        "key": "perplexity",
        "label": "Perplexity",
        "icon": "perplexity",
        "url": "https://www.perplexity.ai/",
        "risk_tag": "低熵稳态 · 独立检索域",
        "summary": "纯净无篡改硬件指纹配合代理出口隔离，保障深度检索长周期在线免重登",
    },
    "deepseek": {
        "key": "deepseek",
        "label": "DeepSeek",
        "icon": "deepseek",
        "url": "https://chat.deepseek.com/",
        "risk_tag": "独立沙箱 · 免频繁重登",
        "summary": "独立存储域与原生硬件环境隔离对话上下文，避免多端混用触发风控验证",
    },
}

AI_WEB_KEYS = tuple(AI_WEB_CATALOG.keys())
_OVERSEAS_AI_BLOCKED_REGIONS = {"CN", "HK", "MO", "RU", "BY", "KP", "IR"}


def _ensure_ai_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_web_guards (
          profile_id     TEXT PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
          platform       TEXT NOT NULL DEFAULT 'chatgpt',
          fp_mode        TEXT NOT NULL DEFAULT 'pure_native' CHECK (fp_mode IN ('pure_native','isolated_persona')),
          ip_lock        INTEGER NOT NULL DEFAULT 0 CHECK (ip_lock IN (0,1)),
          locked_exit_ip TEXT NOT NULL DEFAULT '',
          hardware_label TEXT NOT NULL DEFAULT '',
          updated_at     TEXT NOT NULL
        )
        """
    )
    # Migrate any rows created under the earlier `ai_web_accounts` table smoothly
    old_tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='ai_web_accounts'"
    ).fetchone()
    if old_tbl is not None:
        conn.execute(
            """
            INSERT OR IGNORE INTO ai_web_guards (profile_id, platform, fp_mode, ip_lock, locked_exit_ip, hardware_label, updated_at)
            SELECT profile_id, platform, 'pure_native', 0, '', '', updated_at FROM ai_web_accounts
            """
        )
        conn.execute("DROP TABLE IF EXISTS ai_web_accounts")
    # Ensure live IP check telemetry columns exist on ai_web_guards
    aw_cols = {row["name"] for row in conn.execute("PRAGMA table_info(ai_web_guards)")}
    for col, ddl in (
        ("last_ip_type", "TEXT NOT NULL DEFAULT ''"),
        ("last_isp_org", "TEXT NOT NULL DEFAULT ''"),
        ("last_checked_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if aw_cols and col not in aw_cols:
            conn.execute(f"ALTER TABLE ai_web_guards ADD COLUMN {col} {ddl}")
    # Upgrade legacy group name if present
    conn.execute(
        "UPDATE groups SET name = ? WHERE id = ? AND name = 'AI · 网页账号池'",
        (AI_WEB_GROUP_NAME, AI_WEB_GROUP_ID),
    )
    if "PYTEST_CURRENT_TEST" not in os.environ:
        fixed_flag = conn.execute("SELECT value FROM settings WHERE key='ai_starter_locale_fix_v1'").fetchone()
        if not fixed_flag:
            # Repair un-proxied starter AI windows that previously received random fr-FR / ja-JP locales
            conn.execute(
                "UPDATE profiles SET browser_language='zh-CN', browser_timezone='Asia/Shanghai', locale_auto=1 "
                "WHERE proxy_id IS NULL AND social_platform='deepseek' AND browser_language NOT LIKE 'zh%'"
            )
            conn.execute(
                "UPDATE profiles SET browser_language='en-US', browser_timezone='America/Los_Angeles', locale_auto=1 "
                "WHERE proxy_id IS NULL AND social_platform IN ('chatgpt','claude','gemini','grok','perplexity') "
                "AND browser_language NOT LIKE 'en%'"
            )
            # If a platform has only 1 window and was left in noisy mode without multi-account need, normalize to pure_native
            for pk in AI_WEB_KEYS:
                cnt = conn.execute("SELECT COUNT(*) FROM profiles WHERE social_platform=?", (pk,)).fetchone()[0]
                if cnt == 1:
                    conn.execute(
                        "UPDATE profiles SET chromium_canvas_noise=0, chromium_audio_noise=0 WHERE social_platform=?",
                        (pk,),
                    )
                    conn.execute(
                        "UPDATE ai_web_guards SET fp_mode='pure_native' "
                        "WHERE profile_id IN (SELECT id FROM profiles WHERE social_platform=?)",
                        (pk,),
                    )
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES ('ai_starter_locale_fix_v1', 'true')"
            )


def _primary_ai_platform(raw_sp: str, meta_plat: str = "") -> str:
    if meta_plat and meta_plat in AI_WEB_CATALOG:
        return meta_plat
    for k in social_accounts.parse_platforms(raw_sp):
        if k in AI_WEB_CATALOG:
            return k
    return "chatgpt"


def _build_hardened_bundle(
    conn: sqlite3.Connection,
    platform: str,
    fp_mode: str = "pure_native",
    proxy_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    px_country = ""
    px_timezone = ""
    px_exit_ip = ""
    if proxy_id:
        px_row = conn.execute(
            "SELECT country, timezone, exit_ip FROM proxies WHERE id = ?",
            (proxy_id,),
        ).fetchone()
        if px_row is not None:
            px_country = str(px_row["country"] or "").strip()
            px_timezone = str(px_row["timezone"] or "").strip()
            px_exit_ip = str(px_row["exit_ip"] or "").strip()

    existing_hw = chromium_presets.load_existing_hardware_signatures(conn)
    preset = chromium_presets.generate_chromium_preset(
        "auto",
        proxy_country=px_country,
        proxy_timezone=px_timezone,
        exclude_signatures=existing_hw or None,
    )
    from .. import profile_defaults

    defs = profile_defaults.get_profile_defaults()
    # Align locale & timezone honestly with `locale_auto`:
    # - Bound proxy with known geo: preset already matched proxy geo -> locale_auto=1.
    # - Bound proxy without probed geo yet: leave empty with locale_auto=1 so probe/launch auto-syncs.
    # - Direct (no proxy): try real host exit IP geo first (locale_auto=1 if resolved);
    #   if unavailable and falling back to a static default, explicitly mark locale_auto=0.
    lang = str(preset.get("browser_language") or "").strip()
    tz = str(preset.get("browser_timezone") or "").strip()
    locale_auto = 1
    if proxy_id:
        if not px_country:
            lang = ""
            tz = ""
            locale_auto = 1
    else:
        ip_lang, ip_tz = profile_defaults.resolve_ip_locale(allow_cached_direct_ip=True)
        if ip_lang and ip_tz:
            lang = ip_lang
            tz = ip_tz
            locale_auto = 1
        elif platform == "deepseek":
            lang = "zh-CN"
            tz = "Asia/Shanghai"
            locale_auto = 0
        else:
            lang = "en-US"
            tz = "America/Los_Angeles"
            locale_auto = 0

    policies = profile_defaults.normalize_new_profile_policies(
        has_proxy=bool(proxy_id),
        defaults=defs,
        chromium_user_agent=str(preset.get("chromium_user_agent") or ""),
        cross_os_simulated=bool(preset.get("cross_os_simulated")),
    )
    use_noise = 1 if fp_mode == "isolated_persona" else 0
    preset["browser_language"] = lang
    preset["browser_timezone"] = tz
    preset["chromium_user_agent"] = policies["chromium_user_agent"]
    preset["chromium_canvas_noise"] = use_noise
    preset["chromium_audio_noise"] = use_noise
    preset["local_fonts"] = policies["local_fonts"]
    preset["webrtc_policy"] = policies["webrtc_policy"]
    preset["geolocation"] = "auto"
    preset["locale_auto"] = locale_auto
    return preset, px_exit_ip


def _short_hw_label(raw_label: str, raw_webgl: str, raw_plat: str) -> str:
    if raw_label:
        # e.g. 'MacBook Pro 14"/16" (Apple M3 Pro · 11/12核 / 18GB+)' -> 'Apple M3 Pro'
        if "(" in raw_label and "·" in raw_label:
            return raw_label.split("(", 1)[1].split("·", 1)[0].strip()
        return raw_label[:28]
    if raw_webgl and "|" in raw_webgl:
        return raw_webgl.split("|", 1)[0].strip()[:28]
    if raw_plat.startswith("macos"):
        return "macOS 原生真机"
    if raw_plat.startswith("windows"):
        return "Windows 原生真机"
    return "未固定硬件画像"

"""定制化定时任务与细粒度权限执行引擎。

支持动作：
- `ai_agent`: AI 智能体自然语言指令自动化（按任务权限自动映射只读 / 交互审批 / Solo 全权模式）
- `custom_flow`: 自定义网页多步动作流（打开网址列表、停留、滑动、拟人输入、点击元素、提取结果并推送 Webhook）
- `social_warmup`: 推进社媒预置或自定义阶梯养号模版
- `warmup`: 静默 Cookie Robot 轨迹预热
- `launch`: 批量错峰打开环境
- `hibernate`: 智能休眠换出释放内存（保留打开标签页）
- `stop`: 批量关闭环境
- `proxy_check`: 批量代理测速与出口 IP 巡检

支持触发方式：
- `daily`: 每天指定时间（支持星期筛选与防风控随机分钟抖动 `jitter_minutes`）
- `multi_time`: 每天多时段触发（`run_times`）
- `interval`: 固定分钟循环间隔
- `once`: 指定日期时间单次执行（跑完自动停用）
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from . import bookmarks_warmup, cdp, config, db, flow_engine, geoip, launcher, memory_governor, task_state

_log = logging.getLogger(__name__)

CHECK_INTERVAL = 20  # 秒
GRACE_MINUTES = 10  # 服务重启后，错过不久的任务仍然补跑
ONCE_GRACE_MINUTES = 30  # A one-off gets a single chance, so its catch-up window is wider
MAX_RETRY_ATTEMPTS = 10
DEFAULT_RETRY_DELAY_MINUTES = 5
MAX_RETRY_DELAY_MINUTES = 1440

SCHEDULE_ACTIONS = (
    "launch",
    "stop",
    "hibernate",
    "warmup",
    "custom_flow",
    "ai_agent",
    "proxy_check",
)
SCHEDULE_MODES = ("daily", "multi_time", "interval", "once", "manual")
SCHEDULE_TIMEZONE_MODES = ("local", "proxy", "custom")

_PLUGIN_ACTIONS_LOCK = threading.Lock()
_PLUGIN_ACTIONS: dict[str, Callable[..., str | None]] = {}


def register_action(name: str, handler: Callable[..., str | None]) -> None:
    """Register a plugin-provided schedule action handler (e.g. ``social_warmup``)."""
    clean = str(name or "").strip()
    if clean and callable(handler):
        with _PLUGIN_ACTIONS_LOCK:
            _PLUGIN_ACTIONS[clean] = handler


def unregister_action(name: str) -> None:
    """Unregister a plugin-provided schedule action handler."""
    clean = str(name or "").strip()
    if clean:
        with _PLUGIN_ACTIONS_LOCK:
            _PLUGIN_ACTIONS.pop(clean, None)


def valid_schedule_actions() -> tuple[str, ...]:
    """Return built-in schedule actions plus any active plugin-registered actions."""
    with _PLUGIN_ACTIONS_LOCK:
        extras = [k for k in _PLUGIN_ACTIONS if k not in SCHEDULE_ACTIONS]
    return SCHEDULE_ACTIONS + tuple(extras)


def default_permissions(action: str = "launch") -> dict[str, bool]:
    return {
        "window_lifecycle": True,
        "page_read": True,
        "interact": action in ("ai_agent", "custom_flow"),
        "publish": False,
        "respect_ip_guard": True,
    }


def normalize_permissions(raw: Any, action: str = "launch") -> dict[str, bool]:
    base = default_permissions(action)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = {}
    if isinstance(raw, dict):
        for k in base:
            if k in raw:
                base[k] = bool(raw[k])
    return base


def _safe_int(val: Any, default: int) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def normalize_task_config(raw: Any, action: str = "launch") -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = {}
    d = dict(raw) if isinstance(raw, dict) else {}
    raw_urls = d.get("custom_urls")
    if isinstance(raw_urls, str):
        urls = [u.strip() for u in raw_urls.replace(",", "\n").splitlines() if u.strip()]
    elif isinstance(raw_urls, list):
        urls = [str(u).strip() for u in raw_urls if str(u).strip()]
    else:
        urls = []

    raw_times = d.get("run_times")
    if isinstance(raw_times, str):
        run_times = [t.strip() for t in raw_times.replace("，", ",").split(",") if t.strip()]
    elif isinstance(raw_times, list):
        run_times = [str(t).strip() for t in raw_times if str(t).strip()]
    else:
        run_times = []

    default_post = "keep" if action in ("launch", "stop", "hibernate", "proxy_check") else "hibernate"
    post_act = str(d.get("post_action") or default_post).strip()
    if post_act not in ("keep", "hibernate", "stop"):
        post_act = default_post

    tz_mode = str(d.get("timezone_mode") or "local").strip().lower()
    if tz_mode not in SCHEDULE_TIMEZONE_MODES:
        tz_mode = "local"
    tz_name = str(d.get("timezone") or "").strip()[:64]

    return {
        "run_at": str(d.get("run_at") or "").strip(),
        "run_times": run_times[:8],
        "timezone_mode": tz_mode,
        "timezone": tz_name,
        "jitter_minutes": max(0, min(_safe_int(d.get("jitter_minutes"), 0), 60)),
        "retry_max_attempts": max(0, min(_safe_int(d.get("retry_max_attempts"), 0), MAX_RETRY_ATTEMPTS)),
        "retry_delay_minutes": max(1, min(_safe_int(d.get("retry_delay_minutes"), DEFAULT_RETRY_DELAY_MINUTES), MAX_RETRY_DELAY_MINUTES)),
        "headless_run": bool(d.get("headless_run", action not in ("launch",))),
        "stagger_seconds": max(0, min(_safe_int(d.get("stagger_seconds"), 0), 120)),
        "post_action": post_act,
        "webhook_url": str(d.get("webhook_url") or "").strip()[:512],
        "agent_prompt": str(d.get("agent_prompt") or "").strip()[:2000],
        "warmup_template_key": str(d.get("warmup_template_key") or "").strip()[:64],
        "custom_urls": urls[:10],
        "dwell_seconds": max(0.5, min(float(d.get("dwell_seconds") or 2.5), 30.0)),
        "scroll_rounds": max(0, min(_safe_int(d.get("scroll_rounds"), 2), 15)),
        "click_selector": str(d.get("click_selector") or "").strip()[:240],
        "fill_selector": str(d.get("fill_selector") or "").strip()[:240],
        "fill_text": str(d.get("fill_text") or "")[:1000],
        "extract_selector": str(d.get("extract_selector") or "").strip()[:240],
        "steps": flow_engine.normalize_flow_steps(d.get("steps")),
        "ai_fallback": bool(d.get("ai_fallback", False)),
    }


def normalize_retry_state(raw: Any) -> dict[str, Any]:
    """Normalize persisted runtime retry state into either `{}` or a validated dict."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = {}
    if not isinstance(raw, dict):
        return {}
    attempts = _safe_int(raw.get("attempts"), 0)
    next_at = str(raw.get("next_at") or "").strip()
    if attempts <= 0 or not next_at:
        return {}
    try:
        dt = datetime.fromisoformat(next_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        norm_next = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return {}
    raw_pids = raw.get("failed_profile_ids")
    failed_pids = (
        [str(x).strip() for x in raw_pids if str(x).strip()]
        if isinstance(raw_pids, list)
        else []
    )
    return {
        "attempts": max(1, min(attempts, MAX_RETRY_ATTEMPTS)),
        "max_attempts": max(1, min(_safe_int(raw.get("max_attempts"), attempts), MAX_RETRY_ATTEMPTS)),
        "next_at": norm_next,
        "failed_profile_ids": list(dict.fromkeys(failed_pids)),
        "last_error": str(raw.get("last_error") or "").strip()[:300],
    }


def _parse_retry_next_at(retry_state: dict[str, Any] | None) -> datetime | None:
    if not isinstance(retry_state, dict):
        return None
    raw = str(retry_state.get("next_at") or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _retry_is_due(schedule: dict[str, Any], *, now: datetime | None = None) -> bool:
    if not schedule.get("enabled"):
        return False
    rstate = normalize_retry_state(schedule.get("retry_state"))
    next_dt = _parse_retry_next_at(rstate)
    if next_dt is None:
        return False
    cur_utc = (
        (now if now.tzinfo is not None else now.astimezone()).astimezone(timezone.utc)
        if now is not None
        else datetime.now(timezone.utc)
    )
    return cur_utc >= next_dt


def parse_run_at(raw: Any) -> datetime | None:
    """Parse a `once` trigger (`YYYY-MM-DDTHH:MM`, optional seconds / offset); None when missing or malformed."""
    text = str(raw or "").strip()
    # A bare date would silently mean midnight, so the time part is mandatory.
    if not re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", text):
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _daily_jitter_offset_minutes(schedule_id: str, date_str: str, jitter_minutes: int) -> int:
    if jitter_minutes <= 0:
        return 0
    digest = hashlib.sha256(f"{schedule_id}:{date_str}".encode("utf-8")).digest()
    return int.from_bytes(digest[:2], "big") % (jitter_minutes + 1)


def timezone_from(dt: datetime) -> Any:
    return dt.tzinfo or datetime.now().astimezone().tzinfo


def resolve_tzinfo(tz_name: str | None) -> Any:
    """Resolve an IANA timezone name into ZoneInfo, falling back to host local tzinfo."""
    clean = str(tz_name or "").strip()
    if clean:
        try:
            return ZoneInfo(clean)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    return datetime.now().astimezone().tzinfo


def profile_timezone_name(profile: dict[str, Any]) -> str:
    """Resolve the effective IANA timezone of a profile from its bound proxy or browser settings."""
    px_tz = str(profile.get("proxy_timezone") or "").strip()
    if px_tz:
        try:
            ZoneInfo(px_tz)
            return px_tz
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    px_country = str(profile.get("proxy_country") or "").strip()
    if px_country:
        mapped = geoip.timezone_for_country(px_country)
        if mapped:
            return mapped
    br_tz = str(profile.get("browser_timezone") or "").strip()
    if br_tz:
        try:
            ZoneInfo(br_tz)
            return br_tz
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    return ""


def _now_in_tz(now: datetime | None, tz: Any | None) -> tuple[datetime, Any]:
    target_tz = tz
    if now is None:
        if target_tz is not None:
            cur = datetime.now(target_tz)
        else:
            cur = datetime.now().astimezone()
            target_tz = timezone_from(cur)
    else:
        base = now if now.tzinfo is not None else now.astimezone()
        if target_tz is not None:
            cur = base.astimezone(target_tz)
        else:
            cur = base
            target_tz = timezone_from(cur)
    return cur, target_tz


def _parse_last_run_local(raw: Any, tz: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _due_daily(
    schedule: dict[str, Any],
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    tz: Any | None = None,
    last_run_at: Any = None,
    jitter_salt: str = "",
) -> bool:
    try:
        hour, minute = (int(part) for part in str(schedule["time_of_day"]).split(":"))
    except (ValueError, AttributeError):
        return False
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return False
    cur, eff_tz = _now_in_tz(now, tz)
    weekdays = schedule.get("weekdays") or [1, 2, 3, 4, 5, 6, 7]
    jitter_max = max(0, int(cfg.get("jitter_minutes") or 0))
    sched_id = str(schedule.get("id") or "")
    seed_key = f"{sched_id}:{jitter_salt}" if jitter_salt else sched_id
    eff_last = schedule.get("last_run_at") if last_run_at is None else last_run_at
    last_local = _parse_last_run_local(eff_last, eff_tz)

    # Evaluate both yesterday (for post-midnight jitter rollover / grace window) and today
    # without modulo-1440 wraparound so 23:55 + jitter rolls cleanly onto the next day.
    for day_offset in (-1, 0):
        base_date = cur.date() + timedelta(days=day_offset)
        if base_date.isoweekday() not in weekdays:
            continue
        jitter = _daily_jitter_offset_minutes(seed_key, base_date.strftime("%Y-%m-%d"), jitter_max)
        base_dt = datetime(base_date.year, base_date.month, base_date.day, hour, minute, tzinfo=eff_tz)
        scheduled_dt = base_dt + timedelta(minutes=jitter)
        delta_sec = (cur - scheduled_dt).total_seconds()
        if 0 <= delta_sec <= GRACE_MINUTES * 60:
            if last_local is not None and last_local >= scheduled_dt:
                continue
            return True
    return False


def _due_multi_time(
    schedule: dict[str, Any],
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    tz: Any | None = None,
    last_run_at: Any = None,
    jitter_salt: str = "",
) -> bool:
    times = cfg.get("run_times") or []
    if not times:
        return _due_daily(schedule, cfg, now=now, tz=tz, last_run_at=last_run_at, jitter_salt=jitter_salt)
    cur, eff_tz = _now_in_tz(now, tz)
    weekdays = schedule.get("weekdays") or [1, 2, 3, 4, 5, 6, 7]
    if cur.isoweekday() not in weekdays:
        return False
    eff_last = schedule.get("last_run_at") if last_run_at is None else last_run_at
    last_local = _parse_last_run_local(eff_last, eff_tz)

    current = cur.hour * 60 + cur.minute
    for hm in times:
        try:
            h, m = (int(p) for p in hm.split(":"))
        except ValueError:
            continue
        slot_min = h * 60 + m
        if 0 <= current - slot_min <= GRACE_MINUTES:
            if last_local and last_local.date() == cur.date():
                last_min = last_local.hour * 60 + last_local.minute
                if last_min >= slot_min:
                    continue
            return True
    return False


def _due_once(
    schedule: dict[str, Any],
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    tz: Any | None = None,
    last_run_at: Any = None,
) -> bool:
    eff_last = schedule.get("last_run_at") if last_run_at is None else last_run_at
    if eff_last:
        return False
    run_at = str(cfg.get("run_at") or "").strip()
    if not run_at:
        return False
    try:
        dt = datetime.fromisoformat(run_at)
        cur, eff_tz = _now_in_tz(now, tz)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=eff_tz)
        else:
            dt = dt.astimezone(eff_tz)
        diff_min = (cur - dt).total_seconds() / 60.0
        return 0.0 <= diff_min <= ONCE_GRACE_MINUTES
    except ValueError:
        return False


def _due_interval(schedule: dict[str, Any]) -> bool:
    try:
        minutes = int(schedule.get("interval_minutes") or 0)
    except (TypeError, ValueError):
        return False
    if minutes <= 0:
        return False
    last = schedule.get("last_run_at") or schedule.get("created_at")
    if not last:
        return False
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:
        return False
    return datetime.now(timezone_from(last_dt)) - last_dt >= timedelta(minutes=minutes)


def _uses_proxy_timezone(schedule: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return (
        str(cfg.get("timezone_mode") or "local") == "proxy"
        and str(schedule.get("mode") or "daily") not in ("interval", "manual")
        and str(schedule.get("action") or "") != "proxy_check"
    )


def _load_profile_last_runs(schedule_id: str) -> dict[str, str]:
    if not schedule_id:
        return {}
    try:
        with db.session() as conn:
            rows = conn.execute(
                "SELECT profile_id, last_run_at FROM schedule_profile_runs WHERE schedule_id=?",
                (schedule_id,),
            ).fetchall()
        return {str(r["profile_id"]): str(r["last_run_at"]) for r in rows}
    except Exception:  # noqa: BLE001
        return {}


def _due_for_tz(
    schedule: dict[str, Any],
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    tz: Any | None = None,
    last_run_at: Any = None,
    jitter_salt: str = "",
) -> bool:
    mode = str(schedule.get("mode") or "daily")
    if mode == "multi_time":
        return _due_multi_time(schedule, cfg, now=now, tz=tz, last_run_at=last_run_at, jitter_salt=jitter_salt)
    if mode == "once":
        return _due_once(schedule, cfg, now=now, tz=tz, last_run_at=last_run_at)
    return _due_daily(schedule, cfg, now=now, tz=tz, last_run_at=last_run_at, jitter_salt=jitter_salt)


def _due_profiles_for_proxy_tz(
    schedule: dict[str, Any],
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    profiles: list[dict[str, Any]] | None = None,
    profile_last_runs: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    targets = resolve_profiles(schedule) if profiles is None else profiles
    if not targets:
        return []
    run_map = _load_profile_last_runs(str(schedule.get("id") or "")) if profile_last_runs is None else profile_last_runs
    due_list: list[dict[str, Any]] = []
    for prof in targets:
        pid = str(prof["id"])
        tz_info = resolve_tzinfo(profile_timezone_name(prof))
        # Pass "" (not None) when this profile has never run so _due_* does not fall back to schedule.last_run_at
        prof_last = run_map.get(pid, "")
        if _due_for_tz(schedule, cfg, now=now, tz=tz_info, last_run_at=prof_last, jitter_salt=pid):
            due_list.append(prof)
    return due_list


def _due_normal(schedule: dict[str, Any], *, now: datetime | None = None) -> bool:
    if not schedule["enabled"]:
        return False
    mode = str(schedule.get("mode") or "daily")
    if mode == "manual":
        return False
    cfg = normalize_task_config(schedule.get("task_config"), str(schedule.get("action") or "launch"))
    if mode == "interval":
        return _due_interval(schedule)
    if _uses_proxy_timezone(schedule, cfg):
        return bool(_due_profiles_for_proxy_tz(schedule, cfg, now=now))
    tz_info = resolve_tzinfo(cfg.get("timezone")) if cfg.get("timezone_mode") == "custom" else None
    return _due_for_tz(schedule, cfg, now=now, tz=tz_info)


def _due(schedule: dict[str, Any], *, now: datetime | None = None) -> bool:
    if not schedule["enabled"]:
        return False
    if _retry_is_due(schedule, now=now):
        return True
    return _due_normal(schedule, now=now)


def resolve_profiles(schedule: dict[str, Any]) -> list[dict[str, Any]]:
    base_select = (
        "SELECT p.id, p.name, p.status, p.headless, p.pinned_resident, p.user_data_dir, "
        "p.browser_timezone, px.timezone AS proxy_timezone, px.country AS proxy_country "
        "FROM profiles p LEFT JOIN proxies px ON px.id = p.proxy_id"
    )
    with db.session() as conn:
        if schedule["target_type"] == "ids":
            ids = schedule.get("target_ids") or []
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(f"{base_select} WHERE p.id IN ({placeholders})", ids).fetchall()
        elif schedule["target_type"] == "group":
            ids = schedule.get("target_ids") or []
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(f"{base_select} WHERE p.group_id IN ({placeholders})", ids).fetchall()
        else:
            rows = conn.execute(base_select).fetchall()
    return [dict(row) for row in rows]


def _apply_post_action(lease: memory_governor.WindowLease, post_action: str, launched_temp: bool) -> None:
    if not launched_temp:
        return
    if post_action == "hibernate":
        lease.hibernate_after = "schedule_post_hibernate"
    elif post_action != "keep":
        launcher.stop_profile(lease.profile_id)


def _warmup_scheduled_profile(profile: dict[str, Any], urls: list[str]) -> None:
    pid = profile["id"]
    directory = (config.stored_profile_directory(pid, profile["user_data_dir"])
                 if profile.get("status") == "running" else None)
    bookmarks_warmup.warmup_window(pid, urls, directory=directory, dwell_seconds=1.8, scroll_rounds=2, source="schedule")


def _run_custom_flow_on_profile(
    schedule: dict[str, Any],
    profile: dict[str, Any],
    cfg: dict[str, Any],
    perms: dict[str, bool],
    lease: memory_governor.WindowLease,
) -> tuple[str, str]:
    steps = cfg.get("steps") or []
    if not perms["page_read"]:
        raise PermissionError("当前任务未开启「网页访问与内容读取」权限")
    if steps:
        needs_interact = any(s.get("type") in ("click", "fill", "press") for s in steps)
        if needs_interact and not perms["interact"]:
            raise PermissionError("当前动作流包含点击/输入/按键步骤，请开启「页面点击与拟人输入」权限")
    elif (cfg["click_selector"] or (cfg["fill_selector"] and cfg["fill_text"])) and not perms["interact"]:
        raise PermissionError("当前任务包含点击/输入步骤，请开启「页面点击与拟人输入」权限")

    pid = profile["id"]
    was_running = profile.get("status") == "running"
    launched_temp = False

    if not was_running:
        if not perms["window_lifecycle"]:
            raise PermissionError("窗口未打开，且任务未开启「窗口自动唤醒与回收」权限")
        launcher.launch(pid, background=True, temporary_headless=cfg["headless_run"])
        launched_temp = True
        time.sleep(0.6)

    paused = False
    extracted = ""
    try:
        with db.session() as conn:
            row = conn.execute("SELECT user_data_dir FROM profiles WHERE id=?", (pid,)).fetchone()
        raw_dir = row["user_data_dir"] if row else profile.get("user_data_dir")
        directory = config.stored_profile_directory(pid, raw_dir)

        if steps:
            report = flow_engine.execute_flow_steps(
                directory,
                profile,
                steps,
                perms,
                ai_fallback=bool(cfg.get("ai_fallback", False)),
                stop_on_error=False,
                session_prefix=f"schflow_{schedule.get('id') or 'ad'}",
            )
            if report.get("status") == "awaiting_approval":
                paused = True
                return "awaiting_approval", str(report.get("summary") or "已暂停等待高敏操作人工审批")
            return "ok", str(report.get("summary") or f"已完成 {len(steps)} 步动作流")

        urls = cfg["custom_urls"]
        for u in urls:
            cdp.navigate(directory, u, wait_until="domcontentloaded", timeout=20.0)
            if cfg["dwell_seconds"] > 0:
                time.sleep(min(cfg["dwell_seconds"], 10.0))
            for _ in range(cfg["scroll_rounds"]):
                cdp.scroll(directory, delta_y=520.0, humanize_input=True)
                time.sleep(0.25)

        if cfg["fill_selector"] and cfg["fill_text"]:
            cdp.fill(directory, selector=cfg["fill_selector"], value=cfg["fill_text"], humanize_input=True)
        if cfg["click_selector"]:
            cdp.click(directory, selector=cfg["click_selector"], humanize_input=True)
        if cfg["extract_selector"]:
            snap = cdp.snapshot(directory)
            extracted = str(snap.get("title") or snap.get("text") or "")[:180]
    finally:
        if not paused and perms["window_lifecycle"]:
            _apply_post_action(lease, cfg["post_action"], launched_temp)
    return "ok", (extracted or f"已完成 {len(cfg['custom_urls'])} 个网址动作流")


def _run_ai_agent_on_profile(
    schedule: dict[str, Any],
    profile: dict[str, Any],
    cfg: dict[str, Any],
    perms: dict[str, bool],
    lease: memory_governor.WindowLease,
) -> tuple[str, str]:
    """Run the side agent for one scheduled profile.

    Returns ``(status, detail)`` where status is ``"ok"`` after a completed turn or
    ``"awaiting_approval"`` when the agent paused for manual confirmation. A paused
    window is kept open for the human reviewer instead of applying ``post_action``.
    """
    from . import agent as side_agent

    prompt = cfg["agent_prompt"]
    if not prompt:
        raise ValueError("AI 智能体任务未填写指令内容")
    if not perms["page_read"] and not perms["interact"] and not perms["publish"]:
        raise PermissionError("定时 AI 任务未授予页面读取或交互权限，已拒绝执行")

    pid = profile["id"]
    was_running = profile.get("status") == "running"
    launched_temp = False

    if not was_running:
        if not perms["window_lifecycle"]:
            raise PermissionError("窗口未打开，且任务未开启「窗口自动唤醒与回收」权限")
        launcher.launch(pid, background=True, temporary_headless=cfg["headless_run"])
        launched_temp = True
        time.sleep(0.6)

    agent_mode = "auto" if perms["publish"] else ("confirm_publish" if perms["interact"] else "safe")
    perm_guard_note = ""
    if not perms["interact"]:
        perm_guard_note = "【定时任务权限约束：仅授予只读浏览权限，禁止点击修改页面状态或输入提交内容】\n"
    elif not perms["publish"]:
        perm_guard_note = "【定时任务权限约束：允许浏览与普通交互，高敏发布/提交动作需暂停待人工确认】\n"

    retry_note = ""
    if schedule.get("_is_retry"):
        retry_attempt = max(1, _safe_int(schedule.get("_retry_attempt"), 1))
        retry_note = (
            f"【自动重试提示：当前为第 {retry_attempt} 次失败重试，"
            "执行写入/提交/发帖动作前请先检查页面当前状态是否已在上一轮完成，避免重复操作】\n"
        )

    sess_id = f"sch_{schedule['id']}_{schedule['version']}_{pid}"
    last_err = ""
    reply_chunks: list[str] = []
    paused = False
    try:
        for chunk in side_agent.orchestrator.stream_user_turn(
            session_id=sess_id,
            user_message=f"{retry_note}{perm_guard_note}针对窗口「{profile['name']}」执行定时任务：{prompt}",
            mode=agent_mode,
            pinned_profile_ids=[pid],
        ):
            if not chunk.startswith("data: "):
                continue
            try:
                ev = json.loads(chunk[6:].strip())
            except Exception:  # noqa: BLE001
                continue
            if ev.get("type") == "error":
                last_err = str(ev.get("message") or "AI 执行失败")
            elif ev.get("type") in ("delta", "content_delta", "text"):
                txt = ev.get("content") or ev.get("text") or ev.get("delta") or ""
                if txt:
                    reply_chunks.append(str(txt))
            elif ev.get("type") == "confirm_required" or ev.get("awaiting_confirm") is True:
                paused = True
        if last_err:
            raise RuntimeError(last_err)
    finally:
        # Keep window open if paused awaiting human publish approval
        if not paused and perms["window_lifecycle"]:
            _apply_post_action(lease, cfg["post_action"], launched_temp)

    if paused:
        return "awaiting_approval", "已暂停等待高敏操作人工审批（可在右侧 AI 中控查看）"
    summary = "".join(reply_chunks).strip().replace("\n", " ")[:140]
    return "ok", summary or "AI 智能体已完成定时指令"


def _run_proxy_check_schedule(schedule: dict[str, Any]) -> dict[str, Any]:
    from . import proxy_checker

    with db.session() as conn:
        if schedule["target_type"] == "all":
            px_rows = conn.execute("SELECT * FROM proxies").fetchall()
        else:
            profs = resolve_profiles(schedule)
            pids = [p["id"] for p in profs]
            if not pids:
                px_rows = []
            else:
                ph = ",".join("?" for _ in pids)
                px_rows = conn.execute(
                    f"SELECT DISTINCT px.* FROM proxies px JOIN profiles p ON p.proxy_id = px.id WHERE p.id IN ({ph})",
                    pids,
                ).fetchall()

    ok, failed = 0, 0
    errors: list[str] = []
    for row in px_rows:
        try:
            checked = proxy_checker.check_and_save(dict(row))
            if checked.get("status") in ("ok", "slow"):
                ok += 1
            else:
                failed += 1
                errors.append(f"{row['name']}: {checked.get('error') or checked.get('status')}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append(f"{row['name']}: {exc}"[:140])
    return {"ok": ok, "failed": failed, "skipped": 0, "errors": errors[:5], "summary": f"检测代理 {ok + failed} 条"}


def _post_webhook_if_configured(schedule: dict[str, Any], cfg: dict[str, Any], result: dict[str, Any]) -> None:
    from . import webhooks

    url = (cfg.get("webhook_url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return
    try:
        clean_url = webhooks.validate_webhook_url(url)
    except ValueError:
        return
    if webhooks.is_im_bot_url(clean_url):
        awaiting = _safe_int(result.get("awaiting_approval"), 0)
        failed = _safe_int(result.get("failed"), 0)
        if awaiting > 0 and failed == 0:
            title = f"定时任务待人工审批 · {schedule.get('name') or schedule['id']}"
        else:
            title = f"定时任务执行完毕 · {schedule.get('name') or schedule['id']}"
        summary = str(result.get("summary") or json.dumps(result, ensure_ascii=False)[:220])
        webhooks.send_webhook(clean_url, title, summary, tag="Moltskin 定时任务", event="moltskin.schedule", extra=result)
        return
    try:
        httpx.post(
            clean_url,
            json={
                "schedule_id": schedule["id"],
                "name": schedule.get("name"),
                "action": schedule.get("action"),
                "ran_at": db.now(),
                "result": result,
            },
            timeout=6.0,
            follow_redirects=False,
            trust_env=False,
        )
    except Exception:  # noqa: BLE001
        pass


BUSY_RETRY_ROUNDS = 2
BUSY_RETRY_DELAY_SECONDS = 3.0


def _execute_profile_in_schedule(
    schedule: dict[str, Any],
    profile: dict[str, Any],
    action: str,
    cfg: dict[str, Any],
    perms: dict[str, Any],
    warmup_urls: list[str],
) -> tuple[str, str]:
    """Execute one profile inside a schedule wave.

    Returns ``(status, detail)`` where status is one of ``"ok"``, ``"awaiting_approval"``,
    ``"skipped"``, ``"busy"``, or ``"failed"``. Already-completed profiles are never re-attempted.
    """
    try:
        with memory_governor.WindowLease(profile["id"], f"schedule:{action}") as lease:
            # A preceding profile can take minutes. Refresh runtime state after acquiring the window.
            with db.session() as conn:
                fresh = conn.execute(
                    "SELECT id, name, status, headless, pinned_resident, user_data_dir FROM profiles WHERE id=?",
                    (profile["id"],),
                ).fetchone()
            if fresh is None:
                return "skipped", ""
            profile = dict(fresh)
            note = ""
            if action == "launch":
                if profile["status"] == "running":
                    return "skipped", ""
                launcher.launch(profile["id"], background=True)
            elif action == "stop":
                if profile["status"] != "running":
                    return "skipped", ""
                launcher.stop_profile(profile["id"])
            elif action == "hibernate":
                if profile["status"] != "running":
                    return "skipped", ""
                memory_governor.hibernate_profile(profile["id"], reason="scheduled_hibernate", force=True)
            elif action == "warmup":
                _warmup_scheduled_profile(profile, warmup_urls)
            elif action == "custom_flow":
                status, note = _run_custom_flow_on_profile(schedule, profile, cfg, perms, lease)
                return status, (f"{profile['name']}: {note}" if note else "")
            elif action == "ai_agent":
                status, note = _run_ai_agent_on_profile(schedule, profile, cfg, perms, lease)
                return status, (f"{profile['name']}: {note}" if note else "")
            else:
                with _PLUGIN_ACTIONS_LOCK:
                    plugin_handler = _PLUGIN_ACTIONS.get(action)
                if plugin_handler is not None:
                    note = plugin_handler(schedule, profile, cfg, perms, lease) or ""
                else:
                    return "skipped", ""
            return "ok", (f"{profile['name']}: {note}" if note else "")
    except memory_governor.ProfileBusy:
        return "busy", ""
    except Exception as exc:  # noqa: BLE001
        return "failed", f"{profile['name']}: {exc}"[:400]


def _execute_schedule(schedule: dict[str, Any]) -> dict[str, Any]:
    action = str(schedule["action"])
    cfg = schedule["task_config"]
    perms = schedule["permissions"]
    target_profile_ids = schedule.get("_due_profile_ids")
    succeeded_pids: list[str] = []
    awaiting_pids: list[str] = []
    awaiting_profiles_raw: list[dict[str, Any]] = []
    failed_pids: list[str] = []

    if action == "proxy_check":
        result = _run_proxy_check_schedule(schedule)
    else:
        override_ids = schedule.get("_override_profile_ids")
        if override_ids is not None:
            profiles = resolve_profiles({"target_type": "ids", "target_ids": list(override_ids)})
        else:
            profiles = resolve_profiles(schedule)
        if target_profile_ids is not None:
            allow_set = set(target_profile_ids)
            profiles = [p for p in profiles if str(p["id"]) in allow_set]
        preset_key = str(schedule.get("warmup_preset") or "social_global")
        if preset_key == "custom" and cfg["custom_urls"]:
            warmup_urls = list(cfg["custom_urls"])
        else:
            warmup_urls = list(
                bookmarks_warmup.WARMUP_PRESETS.get(preset_key, bookmarks_warmup.WARMUP_PRESETS["social_global"])
            )

        ok, failed, skipped, awaiting_approval = 0, 0, 0, 0
        errors: list[str] = []
        notes: list[str] = []
        pending_busy: list[dict[str, Any]] = []

        for idx, profile in enumerate(profiles):
            if idx > 0 and cfg["stagger_seconds"] > 0 and action not in ("stop", "hibernate", "proxy_check"):
                time.sleep(min(cfg["stagger_seconds"], 30))
            status, detail = _execute_profile_in_schedule(schedule, profile, action, cfg, perms, warmup_urls)
            if status == "ok":
                ok += 1
                succeeded_pids.append(str(profile["id"]))
                if detail:
                    notes.append(detail)
            elif status == "awaiting_approval":
                awaiting_approval += 1
                awaiting_pids.append(str(profile["id"]))
                awaiting_profiles_raw.append(profile)
            elif status == "skipped":
                skipped += 1
                succeeded_pids.append(str(profile["id"]))
            elif status == "busy":
                pending_busy.append(profile)
            else:
                failed += 1
                failed_pids.append(str(profile["id"]))
                if detail:
                    errors.append(detail)

        # Retry transiently busy profiles after the rest of the wave completes without ever
        # re-running profiles that already succeeded, paused for approval, or failed.
        retried_ok = 0
        for retry_round in range(BUSY_RETRY_ROUNDS):
            if not pending_busy:
                break
            # Sleep before retrying unless other profiles already ran between pass 1 and round 0.
            if retry_round > 0 or len(pending_busy) == len(profiles):
                time.sleep(BUSY_RETRY_DELAY_SECONDS)
            still_busy: list[dict[str, Any]] = []
            for profile in pending_busy:
                status, detail = _execute_profile_in_schedule(schedule, profile, action, cfg, perms, warmup_urls)
                if status == "ok":
                    ok += 1
                    retried_ok += 1
                    succeeded_pids.append(str(profile["id"]))
                    if detail:
                        notes.append(detail)
                elif status == "awaiting_approval":
                    awaiting_approval += 1
                    awaiting_pids.append(str(profile["id"]))
                    awaiting_profiles_raw.append(profile)
                elif status == "skipped":
                    skipped += 1
                    succeeded_pids.append(str(profile["id"]))
                elif status == "busy":
                    still_busy.append(profile)
                else:
                    failed += 1
                    failed_pids.append(str(profile["id"]))
                    if detail:
                        errors.append(detail)
            pending_busy = still_busy

        awaiting_note = ""
        if awaiting_approval:
            awaiting_names = [str(p.get("name") or p.get("id") or "") for p in awaiting_profiles_raw[:5]]
            awaiting_hint = (
                f"（{'、'.join(n for n in awaiting_names if n)}{' 等' if awaiting_approval > 5 else ''}）"
                if any(awaiting_names)
                else ""
            )
            awaiting_note = (
                f"{awaiting_approval} 个窗口已暂停待人工审批{awaiting_hint}"
                "（高敏操作需在右侧 AI 中控人工确认）"
            )

        busy = len(pending_busy)
        skipped += busy
        base_summary = notes[0] if notes else (errors[0][:140] if errors else "")
        if awaiting_note:
            summary = f"{base_summary}；{awaiting_note}" if base_summary else awaiting_note
        else:
            summary = base_summary
        result = {
            "ok": ok,
            "failed": failed,
            "awaiting_approval": awaiting_approval,
            "skipped": skipped,
            "errors": errors[:10],
            "summary": summary,
        }
        if failed_pids:
            result["failed_profile_ids"] = list(dict.fromkeys(failed_pids))
        if awaiting_pids:
            result["awaiting_approval_profiles"] = [
                {"id": str(p.get("id") or ""), "name": str(p.get("name") or "")}
                for p in awaiting_profiles_raw[:20]
            ]
        if retried_ok:
            result["retried_busy_ok"] = retried_ok

        if busy:
            busy_names = [str(p.get("name") or p.get("id") or "") for p in pending_busy[:5]]
            name_hint = f"（{'、'.join(n for n in busy_names if n)}{' 等' if busy > 5 else ''}）" if any(busy_names) else ""
            result["busy"] = busy
            result["busy_profiles"] = [
                {"id": str(p.get("id") or ""), "name": str(p.get("name") or "")}
                for p in pending_busy[:20]
            ]
            busy_summary = f"{busy} 个窗口仍被其他任务占用，重试后已跳过{name_hint}"
            result["summary"] = f"{busy_summary}；{awaiting_note}" if awaiting_note else busy_summary
            if busy == len(profiles):
                result["reason"] = "profile_busy"
    if schedule.get("_is_retry"):
        result["is_retry"] = True
        result["retry_attempt"] = int(schedule.get("_retry_attempt") or 1)
    schedule["_succeeded_profile_ids"] = list(dict.fromkeys(succeeded_pids))
    schedule["_awaiting_approval_profile_ids"] = list(dict.fromkeys(awaiting_pids))
    schedule["_failed_profile_ids"] = list(dict.fromkeys(failed_pids))
    schedule["_executed_profile_ids"] = list(dict.fromkeys([*succeeded_pids, *awaiting_pids, *failed_pids]))
    return result


def load_schedule(row: Any) -> dict[str, Any]:
    schedule = dict(row)
    for field in ("weekdays", "target_ids"):
        schedule[field] = json.loads(schedule.get(field) or "[]")
    schedule["task_config"] = normalize_task_config(schedule.get("task_config"), schedule["action"])
    schedule["permissions"] = normalize_permissions(schedule.get("permissions"), schedule["action"])
    schedule["retry_state"] = normalize_retry_state(schedule.get("retry_state"))
    return schedule


def _claim_schedule(
    candidate: dict[str, Any], scheduled_only: bool, *, now: datetime | None = None
) -> tuple[dict[str, Any], list[str] | None]:
    """Read, verify and claim one revision before any browser or network action."""
    due_profile_ids: list[str] | None = None
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (candidate["id"],)).fetchone()
        if row is None or row["version"] != candidate["version"]:
            raise task_state.TaskConflict("定时任务已变更或删除，请刷新后重试")
        if row["run_owner"]:
            raise task_state.TaskConflict("定时任务正在执行中")
        schedule = load_schedule(row)
        cfg = schedule["task_config"]
        rstate = schedule["retry_state"]
        if scheduled_only:
            normal_due = _due_normal(schedule, now=now)
            retry_due = _retry_is_due(schedule, now=now)
            if normal_due:
                if _uses_proxy_timezone(schedule, cfg):
                    due_profs = _due_profiles_for_proxy_tz(schedule, cfg, now=now)
                    if not due_profs:
                        raise task_state.TaskConflict("定时任务已暂停或未到执行时间")
                    due_profile_ids = [str(p["id"]) for p in due_profs]
            elif retry_due:
                schedule["_is_retry"] = True
                schedule["_retry_attempt"] = int(rstate.get("attempts") or 1)
                if schedule["action"] != "proxy_check" and rstate.get("failed_profile_ids"):
                    due_profile_ids = list(rstate["failed_profile_ids"])
            else:
                raise task_state.TaskConflict("定时任务已暂停或未到执行时间")
        claimed = conn.execute(
            "UPDATE schedules SET run_owner=?, version=version+1 "
            "WHERE id=? AND version=? AND run_owner=0",
            (os.getpid(), schedule["id"], schedule["version"]),
        )
        if claimed.rowcount != 1:
            raise task_state.TaskConflict("定时任务领取失败")
        schedule["version"] += 1
    return schedule, due_profile_ids


def _finish_schedule(
    schedule: dict[str, Any],
    result: dict[str, Any],
    *,
    interrupted: bool = False,
    executed_profile_ids: list[str] | None = None,
    succeeded_profile_ids: list[str] | None = None,
    awaiting_approval_profile_ids: list[str] | None = None,
    failed_profile_ids: list[str] | None = None,
    run_ts: str | None = None,
) -> None:
    # An entirely busy wave must not consume a once-only schedule. Never repeat a partially executed wave.
    consumed = result.get("reason") != "profile_busy"
    cfg = schedule.get("task_config") or {}
    uses_proxy_tz = _uses_proxy_timezone(schedule, cfg)
    ts = run_ts or db.now()
    retry_max = max(0, _safe_int(cfg.get("retry_max_attempts"), 0))
    retry_delay = max(1, _safe_int(cfg.get("retry_delay_minutes"), DEFAULT_RETRY_DELAY_MINUTES))
    current_attempt = int(schedule.get("_retry_attempt") or 0) if schedule.get("_is_retry") else 0
    has_failure = int(result.get("failed") or 0) > 0
    should_retry = (
        (not interrupted)
        and consumed
        and has_failure
        and retry_max > 0
        and current_attempt < retry_max
    )

    try:
        ts_dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if ts_dt.tzinfo is None:
            ts_dt = ts_dt.replace(tzinfo=timezone.utc)
        else:
            ts_dt = ts_dt.astimezone(timezone.utc)
    except ValueError:
        ts_dt = datetime.now(timezone.utc)

    next_retry_state: dict[str, Any] = {}
    if not consumed and schedule.get("_is_retry"):
        # Busy retry wave: keep the same retry count and back off gently without consuming an attempt.
        prev_rstate = normalize_retry_state(schedule.get("retry_state"))
        if prev_rstate:
            backoff_min = max(1, min(retry_delay, 2))
            next_retry_state = {
                **prev_rstate,
                "next_at": (ts_dt + timedelta(minutes=backoff_min)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
    elif should_retry:
        next_attempt = current_attempt + 1
        next_retry_iso = (ts_dt + timedelta(minutes=retry_delay)).strftime("%Y-%m-%dT%H:%M:%SZ")
        retry_pids = list(dict.fromkeys(failed_profile_ids or []))
        if not retry_pids and isinstance(result.get("failed_profile_ids"), list):
            retry_pids = [str(x).strip() for x in result["failed_profile_ids"] if str(x).strip()]
        first_err = ""
        if isinstance(result.get("errors"), list) and result["errors"]:
            first_err = str(result["errors"][0])[:300]
        elif result.get("summary"):
            first_err = str(result["summary"])[:300]
        next_retry_state = {
            "attempts": next_attempt,
            "max_attempts": retry_max,
            "next_at": next_retry_iso,
            "failed_profile_ids": retry_pids,
            "last_error": first_err,
        }
        result["retry_scheduled"] = True
        result["retry_attempt"] = next_attempt
        result["retry_max_attempts"] = retry_max
        result["retry_delay_minutes"] = retry_delay
        result["retry_next_at"] = next_retry_iso
        retry_note = f"将在 {retry_delay} 分钟后自动重试（第 {next_attempt}/{retry_max} 次）"
        base_summary = str(result.get("summary") or "").strip()
        result["summary"] = f"{base_summary}；{retry_note}" if base_summary else retry_note
    elif has_failure and retry_max > 0 and current_attempt >= retry_max:
        result["retry_exhausted"] = True
        result["retry_attempts_used"] = current_attempt
        result["retry_max_attempts"] = retry_max

    # During a failure retry wave, paused-awaiting-approval profiles are done for this trigger:
    # record them alongside successes so they are never re-run or picked up as due again.
    done_profile_ids = [
        *(succeeded_profile_ids or []),
        *(awaiting_approval_profile_ids or []),
    ]
    pids_to_record = done_profile_ids if should_retry else executed_profile_ids
    with db.session() as conn:
        if consumed and pids_to_record:
            for pid in dict.fromkeys(pids_to_record):
                conn.execute(
                    "INSERT INTO schedule_profile_runs(schedule_id, profile_id, last_run_at) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(schedule_id, profile_id) DO UPDATE SET last_run_at=excluded.last_run_at",
                    (schedule["id"], pid, ts),
                )
        if interrupted:
            disable = True
        elif should_retry:
            disable = False
        elif consumed and schedule["mode"] == "once":
            if uses_proxy_tz:
                all_targets = {str(p["id"]) for p in resolve_profiles(schedule)}
                done_rows = conn.execute(
                    "SELECT profile_id FROM schedule_profile_runs WHERE schedule_id=?",
                    (schedule["id"],),
                ).fetchall()
                done_pids = {str(r["profile_id"]) for r in done_rows}
                disable = all_targets.issubset(done_pids)
            else:
                disable = True
        else:
            disable = False
        updated = conn.execute(
            "UPDATE schedules SET last_run_at=COALESCE(?,last_run_at), last_result=?, retry_state=?, "
            "enabled=CASE WHEN ? THEN 0 ELSE enabled END, updated_at=?, run_owner=0, version=version+1 "
            "WHERE id=? AND version=? AND run_owner=?",
            (
                ts if consumed else None,
                json.dumps(result, ensure_ascii=False),
                json.dumps(next_retry_state, ensure_ascii=False),
                disable,
                ts,
                schedule["id"],
                schedule["version"],
                os.getpid(),
            ),
        )
        if updated.rowcount != 1:
            raise task_state.TaskConflict("定时任务结果写入失败，请核对后再运行")


def run_schedule(
    schedule: dict[str, Any],
    *,
    scheduled_only: bool = False,
    now: datetime | None = None,
    override_profile_ids: list[str] | None = None,
) -> dict[str, Any]:
    schedule, due_profile_ids = _claim_schedule(schedule, scheduled_only, now=now)
    run_ts = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if now is not None else None
    if due_profile_ids is not None:
        schedule["_due_profile_ids"] = due_profile_ids
    if override_profile_ids:
        schedule["_override_profile_ids"] = list(dict.fromkeys(str(x).strip() for x in override_profile_ids if str(x).strip()))
    try:
        result = _execute_schedule(schedule)
    except Exception:
        # Some actions may already have taken effect. Pause rather than re-running them.
        try:
            _finish_schedule(
                schedule,
                {"ok": 0, "failed": 1, "summary": "执行中断，请核对后再启用"},
                interrupted=True,
                run_ts=run_ts,
            )
        except Exception:
            _log.exception("Failed to record interrupted state for schedule %s", schedule["id"])
        raise
    executed_pids = schedule.pop("_executed_profile_ids", None)
    succeeded_pids = schedule.pop("_succeeded_profile_ids", None)
    awaiting_pids = schedule.pop("_awaiting_approval_profile_ids", None)
    failed_pids = schedule.pop("_failed_profile_ids", None)
    schedule.pop("_due_profile_ids", None)
    schedule.pop("_override_profile_ids", None)
    try:
        _finish_schedule(
            schedule,
            result,
            executed_profile_ids=executed_pids,
            succeeded_profile_ids=succeeded_pids,
            awaiting_approval_profile_ids=awaiting_pids,
            failed_profile_ids=failed_pids,
            run_ts=run_ts,
        )
    except task_state.TaskConflict:
        raise
    except Exception:
        _log.exception("Failed to persist result for schedule %s; clearing run_owner", schedule["id"])
        try:
            with db.session() as conn:
                conn.execute(
                    "UPDATE schedules SET enabled=0, run_owner=0, version=version+1, updated_at=? "
                    "WHERE id=? AND version=? AND run_owner=?",
                    (db.now(), schedule["id"], schedule["version"], os.getpid()),
                )
        except Exception:
            _log.exception("Failed to clear run_owner for schedule %s", schedule["id"])
        raise
    finally:
        schedule.pop("_is_retry", None)
        schedule.pop("_retry_attempt", None)
    try:
        db.log(
            "schedule.run",
            schedule["id"],
            {
                "schedule_name": schedule.get("name") or "",
                "mode": schedule.get("mode") or "daily",
                "action": schedule["action"],
                **result,
            },
        )
        if result.get("reason") != "profile_busy":
            _post_webhook_if_configured(schedule, schedule["task_config"], result)
    except Exception:
        _log.exception("Failed to report the result of schedule %s", schedule["id"])
    return result


def _tick() -> None:
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM schedules WHERE enabled=1 AND run_owner=0 ORDER BY rowid").fetchall()
    for row in rows:
        try:
            schedule = load_schedule(row)
            if _due(schedule):
                run_schedule(schedule, scheduled_only=True)
        except task_state.TaskConflict:
            # Another run, pause, edit or deletion won after this tick read the queue.
            continue
        except Exception as exc:  # noqa: BLE001
            db.log("schedule.error", row["id"], {"error": str(exc)[:300]})


def loop(stop_event: threading.Event) -> None:
    stop_event.wait(5)
    while not stop_event.is_set():
        try:
            _tick()
        except Exception:  # noqa: BLE001
            pass
        stop_event.wait(CHECK_INTERVAL)


def _next_run_in_tz(
    schedule: dict[str, Any],
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    tz: Any | None = None,
    last_run_at: Any = None,
    jitter_salt: str = "",
) -> datetime | None:
    mode = str(schedule.get("mode") or "daily")
    cur, eff_tz = _now_in_tz(now, tz)

    if mode == "once":
        eff_last = schedule.get("last_run_at") if last_run_at is None else last_run_at
        run_at = str(cfg.get("run_at") or "").strip()
        if not run_at or eff_last:
            return None
        try:
            dt = datetime.fromisoformat(run_at)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=eff_tz)
            else:
                dt = dt.astimezone(eff_tz)
            return dt
        except ValueError:
            return None

    weekdays = schedule.get("weekdays") or [1, 2, 3, 4, 5, 6, 7]
    if mode == "multi_time":
        slots = cfg.get("run_times") or [str(schedule.get("time_of_day") or "09:00")]
        parsed_slots: list[tuple[int, int]] = []
        for hm in slots:
            try:
                h, m = (int(p) for p in hm.split(":"))
                parsed_slots.append((h, m))
            except ValueError:
                continue
        parsed_slots.sort()
        if not parsed_slots:
            return None
        for offset in range(0, 8):
            day_date = cur.date() + timedelta(days=offset)
            if day_date.isoweekday() not in weekdays:
                continue
            for h, m in parsed_slots:
                cand = datetime(day_date.year, day_date.month, day_date.day, h, m, tzinfo=eff_tz)
                if cand > cur:
                    return cand
        return None

    try:
        hour, minute = (int(part) for part in str(schedule["time_of_day"]).split(":"))
    except (ValueError, AttributeError):
        return None
    jitter = int(cfg.get("jitter_minutes") or 0)
    sched_id = str(schedule.get("id") or "")
    seed_key = f"{sched_id}:{jitter_salt}" if jitter_salt else sched_id
    for offset in range(0, 8):
        day_date = cur.date() + timedelta(days=offset)
        if day_date.isoweekday() not in weekdays:
            continue
        add_m = _daily_jitter_offset_minutes(seed_key, day_date.strftime("%Y-%m-%d"), jitter)
        candidate = datetime(day_date.year, day_date.month, day_date.day, hour, minute, tzinfo=eff_tz) + timedelta(minutes=add_m)
        if candidate <= cur:
            continue
        return candidate
    return None


def next_run(schedule: dict[str, Any], *, now: datetime | None = None) -> str | None:
    """算出下一次触发时间（供前端展示，支持本机 / 跟随代理 / 指定固定时区，以及失败自动重试时间）。"""
    mode = str(schedule.get("mode") or "daily")
    cfg = normalize_task_config(schedule.get("task_config"), str(schedule.get("action") or "launch"))
    cur_local, _ = _now_in_tz(now, None)

    retry_dt_utc = _parse_retry_next_at(normalize_retry_state(schedule.get("retry_state")))
    retry_cand = retry_dt_utc.astimezone(cur_local.tzinfo) if retry_dt_utc is not None else None

    normal_cand: datetime | None = None
    if mode == "manual":
        normal_cand = None
    elif mode == "interval":
        minutes = int(schedule.get("interval_minutes") or 0)
        if minutes > 0:
            last = schedule.get("last_run_at") or schedule.get("created_at")
            base = cur_local
            if last:
                try:
                    base = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                    if base.tzinfo is None:
                        base = base.replace(tzinfo=cur_local.tzinfo)
                    else:
                        base = base.astimezone(cur_local.tzinfo)
                except ValueError:
                    base = cur_local
            candidate = base + timedelta(minutes=minutes)
            normal_cand = cur_local if candidate <= cur_local else candidate
    elif _uses_proxy_timezone(schedule, cfg):
        targets = resolve_profiles(schedule)
        if targets:
            run_map = _load_profile_last_runs(str(schedule.get("id") or ""))
            earliest: datetime | None = None
            for prof in targets:
                pid = str(prof["id"])
                tz_info = resolve_tzinfo(profile_timezone_name(prof))
                cand = _next_run_in_tz(
                    schedule, cfg, now=cur_local, tz=tz_info, last_run_at=run_map.get(pid, ""), jitter_salt=pid
                )
                if cand is not None and (earliest is None or cand < earliest):
                    earliest = cand
            normal_cand = earliest
        else:
            tz_info = resolve_tzinfo(cfg.get("timezone")) if cfg.get("timezone_mode") == "custom" else None
            normal_cand = _next_run_in_tz(schedule, cfg, now=cur_local, tz=tz_info)
    else:
        tz_info = resolve_tzinfo(cfg.get("timezone")) if cfg.get("timezone_mode") == "custom" else None
        normal_cand = _next_run_in_tz(schedule, cfg, now=cur_local, tz=tz_info)

    if retry_cand is not None and (normal_cand is None or retry_cand <= normal_cand):
        return retry_cand.isoformat()
    return normal_cand.isoformat() if normal_cand is not None else None


def once_is_pending(schedule: dict[str, Any], *, now: datetime | None = None, fresh: bool = False) -> bool:
    """Whether a `once` schedule can still fire: it has a window that has not run and is not past the grace period.

    ``fresh`` ignores the run history (new schedule, or one whose trigger was just changed).
    """
    if not fresh and normalize_retry_state(schedule.get("retry_state")).get("next_at"):
        return True
    cfg = normalize_task_config(schedule.get("task_config"), str(schedule.get("action") or "launch"))
    cur, _ = _now_in_tz(now, None)
    # (tz, last_run_at) per independent trigger; None falls back to schedule["last_run_at"].
    triggers: list[tuple[Any, Any]] = []
    if _uses_proxy_timezone(schedule, cfg):
        run_map = {} if fresh else _load_profile_last_runs(str(schedule.get("id") or ""))
        triggers = [
            (resolve_tzinfo(profile_timezone_name(prof)), run_map.get(str(prof["id"]), ""))
            for prof in resolve_profiles(schedule)
        ]
    if not triggers:
        tz_info = resolve_tzinfo(cfg.get("timezone")) if cfg.get("timezone_mode") == "custom" else None
        triggers = [(tz_info, "" if fresh else None)]
    for tz_info, last_run in triggers:
        slot = _next_run_in_tz(schedule, cfg, now=cur, tz=tz_info, last_run_at=last_run)
        if slot is not None and cur - slot <= timedelta(minutes=ONCE_GRACE_MINUTES):
            return True
    return False


def start(stop_event: threading.Event) -> threading.Thread:
    thread = threading.Thread(target=loop, args=(stop_event,), name="moltskin-scheduler", daemon=True)
    thread.start()
    return thread


__all__ = [
    "DEFAULT_RETRY_DELAY_MINUTES",
    "MAX_RETRY_ATTEMPTS",
    "MAX_RETRY_DELAY_MINUTES",
    "SCHEDULE_ACTIONS",
    "SCHEDULE_MODES",
    "default_permissions",
    "normalize_permissions",
    "normalize_retry_state",
    "normalize_task_config",
    "once_is_pending",
    "parse_run_at",
    "register_action",
    "unregister_action",
    "valid_schedule_actions",
    "start",
    "run_schedule",
    "resolve_profiles",
    "next_run",
]

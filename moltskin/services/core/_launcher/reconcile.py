"""Orphan cleanup, stale session reaping, macOS window-close watcher, and supervisor resume."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

from moltskin._platforms import current as host_platform

from .. import cdp, chromium, config, db, proxy_settings
from ..proxy_bridge import ProxyBridge
from ..secret_store import decrypt
from .lifecycle import (
    LaunchError,
    SESSION_QUERY,
    _active_bridges,
    _active_session,
    _close_bridge,
    _facade,
    _headless_sessions,
    _native_quit_sessions,
    _proxy_hash,
    _recover_exit,
    _session_alive,
    _window_watch_lock,
    _window_watch_state,
    stop,
)


def cleanup_browser_orphans() -> int:
    """Stop orphaned Moltskin Chromium main processes whose profile has no active session."""
    try:
        processes = host_platform.process_list()
    except OSError:
        return 0

    root_prefix = str(config.PROFILES_DIR.resolve())
    re_flags = re.IGNORECASE if host_platform.family == "windows" else 0
    owned_profile = re.compile(
        r'(?:^| )"?--user-data-dir="?(?P<dir>' + re.escape(root_prefix) + r'[\\/][^\\/\s"]+)"? '
        r"--no-first-run --no-default-browser-check(?: |$)",
        re_flags,
    )
    cleaned = 0
    for pid, command_line in processes:
        if " --type=" in command_line:
            continue
        match = owned_profile.search(command_line)
        if not match:
            continue
        profile_dir = Path(match.group("dir"))
        profile_id = profile_dir.name
        with db.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            profile = conn.execute("SELECT id, user_data_dir FROM profiles WHERE id=?", (profile_id,)).fetchone()
            if not profile or _active_session(conn, profile["id"]):
                continue
            try:
                if not chromium.owns_lock(profile_dir, pid):
                    continue
                current = host_platform.process_command(pid)
                if current != command_line:
                    continue
                host_platform.send_stop(pid, "chromium")
                cleaned += 1
            except (OSError, NotImplementedError):
                continue
    return cleaned


def _reap_missing(code: str, message: str, profile_ids: list[str] | None = None) -> int:
    session_alive = _facade("_session_alive", _session_alive)
    recover_exit = _facade("_recover_exit", _recover_exit)
    query = SESSION_QUERY + "WHERE s.state IN ('starting','running','stopping')"
    params = ()
    if profile_ids is not None:
        if not profile_ids:
            return 0
        query += " AND s.profile_id IN (SELECT value FROM json_each(?))"
        params = (json.dumps(profile_ids),)
    with db.session() as conn:
        rows = conn.execute(query, params).fetchall()
    cleaned = 0
    for row in rows:
        if not session_alive(row):
            recover_exit(row, code, message)
            cleaned += 1
    return cleaned


def check_closed_macos_windows(*, force_platform: bool = False) -> list[str]:
    """Auto-quit macOS windowed Chromium sessions whose last window was closed via red X.

    On macOS, clicking the red close button (or closing the last tab via Cmd+W) destroys
    every page target while leaving the Chromium process idle in the Dock. We probe
    ``Target.getTargets`` (zero ``Runtime.enable``, zero page attachment) and require
    sustained zero-page readings (2 consecutive ticks after seeing a page, or 4 ticks
    otherwise) before gracefully calling ``stop()`` to flush cookies and release locks.
    """
    if not force_platform and sys.platform != "darwin":
        return []
    if config.FORCE_HEADLESS or not bool(db.get_setting("quit_on_last_window_close", True)):
        with _window_watch_lock:
            _window_watch_state.clear()
        return []

    session_alive = _facade("_session_alive", _session_alive)
    reap_fn = _facade("reap_stale", reap_stale)
    stop_fn = _facade("stop", stop)

    with db.session() as conn:
        rows = conn.execute(
            "SELECT s.id, s.profile_id, s.pid, p.engine, p.user_data_dir, p.headless "
            "FROM sessions s JOIN profiles p ON p.id=s.profile_id "
            "WHERE s.state='running' AND p.engine='chromium' AND COALESCE(p.headless, 0)=0"
        ).fetchall()

    active_ids = {row["id"] for row in rows}
    with _window_watch_lock:
        for stale_sid in list(_window_watch_state):
            if stale_sid not in active_ids:
                _window_watch_state.pop(stale_sid, None)
        for stale_sid in list(_native_quit_sessions):
            if stale_sid not in active_ids:
                _native_quit_sessions.discard(stale_sid)
        headless_snapshot = set(_headless_sessions)
        native_quit_snapshot = set(_native_quit_sessions)

    if not rows:
        return []

    to_close: list[str] = []
    exited_profile_ids: list[str] = []
    for row in rows:
        sid = row["id"]
        if sid in headless_snapshot or bool(row["headless"]):
            continue
        try:
            alive = session_alive(row)
        except LaunchError:
            continue
        if not alive:
            if sid in native_quit_snapshot:
                exited_profile_ids.append(str(row["profile_id"]))
            continue
        # Kernels launched with `--moltskin-quit-on-last-window-close` (Patch 0002) exit
        # natively on last window close; skip serial CDP polling on every 1.2s tick (Issue #80).
        if sid in native_quit_snapshot:
            continue
        page_count = cdp.count_open_pages(Path(row["user_data_dir"]), timeout=1.2)
        if page_count is None:
            continue
        with _window_watch_lock:
            entry = _window_watch_state.setdefault(sid, {"saw_page": False, "zero_streak": 0})
            if page_count > 0:
                entry["saw_page"] = True
                entry["zero_streak"] = 0
            else:
                entry["zero_streak"] += 1
                threshold = 2 if entry["saw_page"] else 4
                if entry["zero_streak"] >= threshold:
                    _window_watch_state.pop(sid, None)
                    to_close.append(sid)

    if exited_profile_ids:
        try:
            reap_fn(profile_ids=exited_profile_ids)
        except Exception:  # noqa: BLE001 - best-effort quick reap
            pass

    closed_ids: list[str] = []
    for sid in to_close:
        try:
            stop_fn(sid, actor="window-close")
            closed_ids.append(sid)
        except Exception:  # noqa: BLE001 - best-effort auto-quit must never crash watcher
            pass
    return closed_ids


def macos_window_watch_interval() -> float:
    """Return adaptive poll interval for macOS window-close watcher to minimize idle CPU/SQLite wakeups."""
    if sys.platform != "darwin" or config.FORCE_HEADLESS:
        return 4.0
    try:
        with db.session() as conn:
            rows = conn.execute(
                "SELECT s.id FROM sessions s JOIN profiles p ON p.id=s.profile_id "
                "WHERE s.state='running' AND p.engine='chromium' AND COALESCE(p.headless, 0)=0"
            ).fetchall()
    except Exception:  # noqa: BLE001
        return 3.0
    if not rows:
        return 4.0
    with _window_watch_lock:
        native_snap = set(_native_quit_sessions)
        headless_snap = set(_headless_sessions)
    active_windowed = [r["id"] for r in rows if r["id"] not in headless_snap]
    if not active_windowed:
        return 4.0
    # Native Patch 0002 kernels exit cleanly on last window close without needing 1.2s CDP polling.
    if all(sid in native_snap for sid in active_windowed):
        return 3.0
    return 1.2


def reap_stale(*, profile_ids: list[str] | None = None) -> int:
    """Check only the requested windows on targeted reads. Lifecycle sweeps still check all."""
    return _reap_missing("PROCESS_GONE", "进程已退出", profile_ids)


def _resume_session(row) -> None:
    """Recover only this desktop's original lease and original loopback endpoint."""
    from .. import task_state, team_sync

    close_bridge = _facade("_close_bridge", _close_bridge)
    proxy_bridge_cls = _facade("ProxyBridge", ProxyBridge)

    sid, profile_id = row["id"], row["profile_id"]
    if row["owner_pid"] and task_state.is_moltskin_owner_alive(row["owner_pid"]):
        return
    message = "无法确认原窗口的管理权，已暂停自动推送。请检查团队占用状态并重新打开窗口。"
    try:
        if not chromium.owns_lock(Path(row["user_data_dir"]), row["pid"]):
            raise LaunchError("PROCESS_CHANGED", message)
        if row["lease_hash"]:
            team_sync.resume_session_lease(profile_id, sid, row["lease_hash"])
        else:
            cfg = team_sync.get_public_config()
            if cfg["enabled"] and cfg["auto_lock_pull"]:
                raise LaunchError("TEAM_LEASE_LOST", message)
        port = row["bridge_port"]
        if port:
            message = "原代理桥无法恢复，已暂停自动推送。请关闭后重新打开窗口。"
            command = host_platform.process_command(row["pid"]) or ""
            if not 1024 <= port <= 65535 or f"--proxy-server=http://127.0.0.1:{port}" not in command.split():
                raise LaunchError("PROXY_CHANGED", message)
            with db.session() as conn:
                proxy = conn.execute(
                    "SELECT px.* FROM proxies px JOIN profiles p ON p.proxy_id=px.id "
                    "WHERE p.id=? AND p.last_session_id=?", (profile_id, sid),
                ).fetchone()
            if not proxy or _proxy_hash(proxy) != row["proxy_hash"] or proxy["status"] in ("failed", "mismatch"):
                raise LaunchError("PROXY_CHANGED", message)
            upstream = dict(proxy)
            upstream["password"] = decrypt(proxy["password"])
            if "ssh_private_key" in upstream and upstream["ssh_private_key"]:
                upstream["ssh_private_key"] = decrypt(upstream["ssh_private_key"]) or ""
            if "ssh_passphrase" in upstream and upstream["ssh_passphrase"]:
                upstream["ssh_passphrase"] = decrypt(upstream["ssh_passphrase"]) or ""
            resume_relay_mode, resume_relay_cfg, resume_relay_src = proxy_settings.resolve_proxy_relay_config(upstream)
            resume_relay_url = proxy_settings.relay_config_to_url(resume_relay_cfg)
            resume_per_mode = proxy_settings.normalize_per_proxy_relay_mode(upstream.get("relay_mode"), default="inherit")
            if resume_per_mode == "inherit" and proxy_settings.is_local_or_non_global_host(str(upstream.get("host") or "")):
                resume_relay_mode, resume_relay_cfg, resume_relay_url, resume_relay_src = "off", None, None, "none"
            bridge_kwargs: dict = {"bind_port": port, "relay_mode": resume_relay_mode}
            if resume_relay_src in ("proxy_custom", "proxy_node") and resume_relay_url:
                bridge_kwargs["relay_url"] = resume_relay_url
                if resume_relay_cfg and resume_relay_cfg.get("protocol") == "ssh":
                    bridge_kwargs["relay_config"] = resume_relay_cfg
            elif resume_relay_src in ("proxy_node_missing", "proxy_custom_invalid"):
                bridge_kwargs["relay_url"] = ""
            bridge = proxy_bridge_cls(upstream, **bridge_kwargs)
            bridge.bind_browser(row["pid"])
            _active_bridges[sid] = bridge.start()
        with db.session() as conn:
            conn.execute("UPDATE session_runtime SET owner_pid=? WHERE session_id=?", (os.getpid(), sid))
        db.log("session.resumed", profile_id, {"session_id": sid, "bridge": bool(port), "lease": bool(row["lease_hash"])})
    except Exception:  # One unavailable endpoint must not prevent panel startup.
        close_bridge(sid)
        with db.session() as conn:
            conn.execute(
                "UPDATE sessions SET error_code='RECOVERY_UNCONFIRMED', error_message=? "
                "WHERE id=? AND state IN ('starting','running','stopping')", (message, sid),
            )
        team_sync._record_sync_error(profile_id, message, needs_review=True)
        db.log("session.recovery_failed", profile_id, {"session_id": sid, "message": message})


def cleanup_orphans() -> int:
    """Reconcile a previous supervisor's sessions before accepting launches."""
    cleaned = _reap_missing("ORPHAN", "服务重启时发现进程已不存在")
    with db.session() as conn:
        rows = conn.execute(
            "SELECT s.id,s.pid,s.profile_id,p.user_data_dir,r.owner_pid,r.lease_hash,r.proxy_hash,r.bridge_port "
            "FROM sessions s JOIN profiles p ON p.id=s.profile_id AND p.last_session_id=s.id "
            "LEFT JOIN session_runtime r ON r.session_id=s.id "
            "WHERE s.state IN ('starting','running','stopping') AND p.status='running'"
        ).fetchall()
    for row in rows:
        _resume_session(row)
    return cleaned

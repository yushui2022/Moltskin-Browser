"""Session state, badges, process monitoring, cookie snapshots, stop & status APIs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import sys
from threading import Lock
import time
from typing import Any

from moltskin._platforms import current as host_platform

from .. import cdp, chromium, config, cookies as cookie_store, db, proxy_settings
from ..proxy_bridge import ProxyBridge

ACTIVE_STATES = ("starting", "running", "stopping")
_active_bridges: dict[str, ProxyBridge] = {}
_window_watch_lock = Lock()
_window_watch_state: dict[str, dict[str, Any]] = {}
_headless_sessions: set[str] = set()
_native_quit_sessions: set[str] = set()
_REAL_EXPORT_LIVE_COOKIES = cdp.export_live_cookies
_REAL_CLOSE_BROWSER = cdp.close_browser

SESSION_QUERY = (
    "SELECT s.*, p.engine, p.user_data_dir, p.startup_page FROM sessions s "
    "JOIN profiles p ON p.id=s.profile_id "
)

_AUTO_BADGE_PALETTE = (
    "1e6f63",  # Deep Teal (Multilogin/AdsPower signature capsule)
    "2563eb",  # Royal Cobalt Blue
    "6d28d9",  # Indigo Violet
    "b45309",  # Warm Amber
    "be123c",  # Crimson Rose
    "0f766e",  # Ocean Teal
)


def _facade(name: str, default: Any) -> Any:
    mod = sys.modules.get("moltskin.services.core.launcher")
    return getattr(mod, name, default) if mod is not None else default


def _close_bridge(session_id: str) -> None:
    bridge = _active_bridges.pop(session_id, None)
    if bridge is not None:
        bridge.close()


def _proxy_hash(proxy) -> str:
    # Hash the stored ciphertext, never persist a second copy of a secret.
    fields = [proxy[k] for k in ("id", "protocol", "host", "port", "username", "password")]
    relay_port = proxy_settings.socks5_preproxy_port(proxy["protocol"], proxy["host"])
    if relay_port is not None:
        fields.append(relay_port)
    keys = set(proxy.keys()) if hasattr(proxy, "keys") else set()
    p_rmode = str(proxy["relay_mode"] or "inherit") if "relay_mode" in keys else "inherit"
    p_rurl = str(proxy["relay_url"] or "") if "relay_url" in keys else ""
    p_rpid = str(proxy["relay_proxy_id"] or "") if "relay_proxy_id" in keys else ""
    if p_rmode != "inherit" or p_rurl or p_rpid:
        fields.extend([p_rmode, p_rurl, p_rpid])
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


class LaunchError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _pid_alive(pid: int | None) -> bool:
    return host_platform.pid_alive(pid)


def _truncate_visual_width(text: str, max_units: float) -> str:
    """Truncate string by visual width (CJK char = 1.85 units, ASCII = 1.0 unit)."""
    acc = 0.0
    out: list[str] = []
    for ch in text:
        w = 1.85 if ord(ch) > 0x2E7F else 1.0
        if acc + w > max_units and out:
            break
        out.append(ch)
        acc += w
    return "".join(out).strip()


def derive_profile_badges(profile, window_seq: int) -> tuple[str, str, str]:
    """Return `(dock_badge, toolbar_label, badge_color)` for native Chromium UI chrome."""
    keys = profile.keys() if hasattr(profile, "keys") else ()
    raw_color = str((profile["badge_color"] if "badge_color" in keys else "") or "").strip().lstrip("#").lower()
    if raw_color == "none":
        return ("", "", "")

    raw_custom = str((profile["badge_text"] if "badge_text" in keys else "") or "").strip()
    raw_name = str((profile["name"] if "name" in keys else "") or "").strip()

    if raw_custom:
        toolbar_label = _truncate_visual_width(raw_custom, 18.0)
        dock_badge = _truncate_visual_width(raw_custom, 8.5).rstrip(" ·-|/") or _truncate_visual_width(raw_custom, 8.5)
    elif raw_name:
        toolbar_label = _truncate_visual_width(raw_name, 18.0)
        dock_badge = _truncate_visual_width(raw_name, 8.5).rstrip(" ·-|/") or _truncate_visual_width(raw_name, 8.5)
    else:
        toolbar_label = f"#{window_seq}"
        dock_badge = str(window_seq)

    if raw_color in ("plain", "text"):
        eff_color = "plain"
    elif len(raw_color) == 6 and all(c in "0123456789abcdef" for c in raw_color):
        eff_color = raw_color
    else:
        idx = max(0, int(window_seq or 1) - 1) % len(_AUTO_BADGE_PALETTE)
        eff_color = _AUTO_BADGE_PALETTE[idx]

    return (dock_badge, toolbar_label, eff_color)


def _session_alive(session) -> bool:
    if not _facade("_pid_alive", _pid_alive)(session["pid"]):
        return False
    try:
        return chromium.matches_process(Path(session["user_data_dir"]), session["pid"])
    except OSError as exc:
        raise LaunchError("PROCESS_CHECK_FAILED", "无法确认浏览器进程归属，请稍后重试", 503) from exc


def _active_session(conn, profile_id: str):
    placeholders = ",".join("?" for _ in ACTIVE_STATES)
    return conn.execute(
        SESSION_QUERY + f"WHERE s.profile_id=? AND s.state IN ({placeholders}) "
        "ORDER BY started_at DESC LIMIT 1",
        (profile_id, *ACTIVE_STATES),
    ).fetchone()


def _finish_session(
    session_id: str,
    profile_id: str,
    state: str,
    code: str | None = None,
    message: str | None = None,
    *,
    observed_exit: bool = False,
    clean_exit: bool = False,
) -> None:
    _facade("_close_bridge", _close_bridge)(session_id)
    with _window_watch_lock:
        _window_watch_state.pop(session_id, None)
        _headless_sessions.discard(session_id)
        _native_quit_sessions.discard(session_id)
    blocked = ""
    reconciled_on_exit = False
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        entry = conn.execute(
            "SELECT s.state,s.error_code,s.error_message,s.started_at,r.lease_hash,r.snapshot_pending,"
            "p.user_data_dir,p.last_session_id FROM sessions s JOIN profiles p ON p.id=s.profile_id "
            "LEFT JOIN session_runtime r ON r.session_id=s.id WHERE s.id=?",
            (session_id,),
        ).fetchone()
        if not entry:
            return
        if entry["error_code"] == "RECOVERY_UNCONFIRMED":
            code, message = entry["error_code"], entry["error_message"]
            blocked = message
        elif entry["snapshot_pending"]:
            code = "SNAPSHOT_UNCONFIRMED"
            message = blocked = "关窗快照未能确认，已保留上一版本。请重新打开窗口并从面板关闭后再同步。"
        elif (state in ("crashed", "killed") or code == "EXIT_UNCONFIRMED"
              or (observed_exit and not clean_exit and entry["state"] != "stopping")):
            blocked = "窗口退出状态未确认，已暂停自动推送，请检查后再同步。"
        elif clean_exit and entry["state"] == "running" and entry["last_session_id"] == session_id:
            try:
                directory = config.stored_profile_directory(profile_id, entry["user_data_dir"])
                started_ts = (
                    datetime.fromisoformat(str(entry["started_at"])).timestamp()
                    if entry["started_at"]
                    else None
                )
                reconciled_on_exit = cookie_store.reconcile_portable_snapshot_from_sqlite(
                    directory, allow_empty_after=started_ts
                )
                if not reconciled_on_exit:
                    cookie_store.confirm_empty_after_exit(directory, entry["started_at"])
            except Exception:
                code = "SNAPSHOT_UNCONFIRMED"
                message = blocked = "无法确认窗口的最后一次保存，已保留上一版本。请从面板重新打开并关闭窗口。"
        changed = conn.execute(
            "UPDATE sessions SET state=?, error_code=?, error_message=?, ended_at=COALESCE(ended_at, ?) "
            "WHERE id=? AND (state IN ('starting','running','stopping') OR (? AND error_code='EXIT_UNCONFIRMED'))",
            (state, code, message, db.now(), session_id, observed_exit),
        )
        if not changed.rowcount:
            return
        conn.execute("DELETE FROM session_runtime WHERE session_id=?", (session_id,))
        profile_status = "ready" if state in ("stopped", "killed") else "crashed"
        latest = conn.execute(
            "UPDATE profiles SET status=?, updated_at=? WHERE id=? AND last_session_id=?",
            (profile_status, db.now(), profile_id, session_id),
        )
    # A failed startup has no browser state to publish. The pending launch
    # releases its own lease only after it has reaped the child.
    if not latest.rowcount or state == "failed" or entry["state"] not in ACTIVE_STATES:
        return
    try:
        from .. import team_sync
        team_sync.on_after_close(
            profile_id, session_id, lease_hash=entry["lease_hash"], blocked_reason=blocked,
            confirmed=(entry["state"] == "stopping" and entry["snapshot_pending"] == 0) or reconciled_on_exit,
        )
    except Exception:  # noqa: BLE001
        pass


def _recover_exit(session, code: str, message: str) -> None:
    sid, profile_id = session["id"], session["profile_id"]
    finish = _facade("_finish_session", _finish_session)
    if session["state"] == "stopping":
        finish(sid, profile_id, "stopped")
    else:
        # A restarted service cannot wait() on a browser started by its predecessor.
        finish(sid, profile_id, "stopped", "EXIT_UNCONFIRMED", "浏览器进程已退出，未取得退出码")


def _monitor(
    session_id: str,
    profile_id: str,
    proc: subprocess.Popen,
    _unused: Path | None = None,
) -> None:
    code = proc.wait()
    state = "stopped" if code in (0, -signal.SIGTERM) else "crashed"
    if code in (-getattr(signal, "SIGKILL", 9), -signal.SIGINT):
        with db.session() as conn:
            session = conn.execute("SELECT state FROM sessions WHERE id=?", (session_id,)).fetchone()
        if session and session["state"] == "stopping":
            state = "killed" if code == -getattr(signal, "SIGKILL", 9) else "stopped"
    elif sys.platform == "win32" and state == "crashed":
        # Windows reports TerminateProcess as a positive exit code. A browser
        # that only exits after stop() asked it to is a killed session, not a
        # crash; sessions that died while starting/running keep "crashed".
        with db.session() as conn:
            session = conn.execute("SELECT state FROM sessions WHERE id=?", (session_id,)).fetchone()
        if session and session["state"] == "stopping":
            state = "killed"
    _facade("_finish_session", _finish_session)(
        session_id,
        profile_id,
        state,
        None,
        f"进程退出码 {code}" if state == "crashed" else None,
        observed_exit=True,
        clean_exit=code == 0,
    )


def _enabled_extension_ids(conn, profile_id: str) -> list[str]:
    return [
        row["ext_id"]
        for row in conn.execute(
            "SELECT pe.ext_id FROM profile_extensions pe "
            "JOIN extensions e ON e.id = pe.ext_id "
            "WHERE pe.profile_id=? AND e.enabled=1 ORDER BY e.created_at ASC, pe.ext_id ASC",
            (profile_id,),
        ).fetchall()
    ]


def _chromium_directory(profile) -> Path:
    try:
        return config.stored_profile_directory(profile["id"], profile["user_data_dir"])
    except (ValueError, OSError, RuntimeError) as exc:
        raise LaunchError("INVALID_PROFILE_DIRECTORY", "环境目录异常，请检查数据目录。") from exc


@dataclass
class _PendingLaunch:
    """Own the lease and pre-spawn proxy bridge until a running monitor can observe the child's exit."""

    token: str | None = None
    child: tuple[str, subprocess.Popen] | None = None
    bridge_sid: str | None = None

    def abort(self, profile_id: str) -> None:
        from .. import team_sync

        try:
            if self.child is not None:
                sid, proc = self.child
                if proc.poll() is None:
                    # An exception between Popen and monitor.start() must not
                    # leave an unmonitored browser using a released profile.
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        if proc.poll() is None:
                            try:
                                proc.kill()
                                proc.wait(timeout=3)
                            except (OSError, subprocess.TimeoutExpired):
                                pass
                try:
                    _facade("_finish_session", _finish_session)(
                        sid, profile_id, "failed", "LAUNCH_FAILED", "浏览器启动未完成"
                    )
                finally:
                    team_sync.on_launch_aborted(profile_id, self.token)
                return
            team_sync.on_launch_aborted(profile_id, self.token)
        finally:
            if self.bridge_sid is not None:
                _facade("_close_bridge", _close_bridge)(self.bridge_sid)
                self.bridge_sid = None


def stop_profile(profile_id: str, actor: str = "local") -> dict:
    """按环境关闭：找到该环境当前活跃的会话再停。"""
    with db.session() as conn:
        row = conn.execute(
            "SELECT id FROM sessions WHERE profile_id=? AND state IN ('starting','running','stopping') "
            "ORDER BY started_at DESC LIMIT 1",
            (profile_id,),
        ).fetchone()
    if row is None:
        raise LaunchError("NOT_RUNNING", "该环境未在运行", 409)
    return _facade("stop", stop)(row["id"], actor=actor)


def _save_portable_snapshot(
    profile_dir: Path,
    *,
    retry: bool,
    cdp_deadline: float | None = None,
    endpoint_timeout: float | None = None,
    cdp_state: dict[str, bool] | None = None,
    flush_unloads: bool = False,
) -> bool:
    # Never overwrite the portable snapshot or drop pending cookies while an earlier
    # launch's cookie injection failed or only partially succeeded (Issue #32).
    if cookie_store.has_pending_session_cookies(profile_dir):
        return False
    is_real_export = cdp.export_live_cookies is _REAL_EXPORT_LIVE_COOKIES
    last_cdp_code = ""
    # Hibernation gets a second chance on failure, never two successful writes.
    for _ in range(2 if retry else 1):
        if is_real_export and cdp_deadline is not None and time.monotonic() >= cdp_deadline:
            last_cdp_code = last_cdp_code or "CDP_TIMEOUT"
            break
        try:
            if is_real_export:
                attempt_timeout = 5.0 if cdp_deadline is None else max(0.2, min(5.0, cdp_deadline - time.monotonic()))
                ep_t = None if endpoint_timeout is None else min(attempt_timeout, endpoint_timeout)
                live = cdp.export_live_cookies(
                    profile_dir,
                    timeout=attempt_timeout,
                    endpoint_timeout=ep_t,
                    flush_unloads=flush_unloads,
                )
            else:
                live = cdp.export_live_cookies(profile_dir)
            persistent = [item for item in live if item["expires"] != -1]
            # A pending import could arrive during the CDP round trip.
            with cookie_store.pending_lock(profile_dir):
                if cookie_store.has_pending_session_cookies(profile_dir):
                    return False
                cookie_store.save_portable_chromium_cookies(profile_dir, persistent)
            return True
        except cdp.CDPError as exc:
            last_cdp_code = exc.code
            if exc.code == "CDP_UNAVAILABLE":
                break
            continue
        except Exception:  # noqa: BLE001 - shutdown must still work when CDP is gone
            continue
    if cdp_state is not None and last_cdp_code in ("CDP_UNAVAILABLE", "CDP_CONNECT_FAILED"):
        cdp_state["available"] = False
    return False


def stop(session_id: str, actor: str = "local", *, retry_snapshot: bool = False) -> dict:
    session_alive = _facade("_session_alive", _session_alive)
    recover_exit = _facade("_recover_exit", _recover_exit)
    finish_session = _facade("_finish_session", _finish_session)
    save_snapshot = _facade("_save_portable_snapshot", _save_portable_snapshot)
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        session = conn.execute(
            SESSION_QUERY + "WHERE s.id=?", (session_id,),
        ).fetchone()
        if session is None:
            raise LaunchError("SESSION_NOT_FOUND", "会话不存在", 404)
        if session["state"] not in ACTIVE_STATES:
            return {"session_id": session_id, "state": session["state"]}
        was_starting = session["state"] == "starting"
        pid = session["pid"]
        alive = session_alive(session)
        if alive:
            if not chromium.owns_lock(Path(session["user_data_dir"]), pid):
                if session["state"] == "starting":
                    raise LaunchError("PROFILE_STARTING", "浏览器正在初始化，请稍后再关闭")
                if session["state"] == "stopping":
                    return {"session_id": session_id, "state": "stopping"}
                raise LaunchError("PROCESS_CHANGED", "进程与当前环境不匹配，未发送关闭信号")
            conn.execute("UPDATE sessions SET state='stopping' WHERE id=?", (session_id,))
            conn.execute("UPDATE session_runtime SET snapshot_pending=1 WHERE session_id=?", (session_id,))

    forced = False
    snapshot_saved = False
    stop_started_ts = time.time()
    stop_started_utc = cookie_store._chromium_now_utc()
    if not alive:
        recover_exit(session, "PROCESS_GONE", "进程已退出")
    elif session_alive(session):
        profile_dir = Path(session["user_data_dir"])
        try:
            from .. import cdp_common, cdp_dialogs

            cdp_dialogs.stop_watcher(profile_dir)
            cdp_common.forget_active_target(profile_dir)
        except Exception:
            pass
        cdp_deadline = time.monotonic() + (6.0 if retry_snapshot else 3.5)
        ep_timeout = 2.0 if was_starting else 0.25
        cdp_state = {"available": True}
        snap_kwargs: dict[str, Any] = {
            "retry": retry_snapshot,
            "cdp_deadline": cdp_deadline,
            "endpoint_timeout": ep_timeout,
            "cdp_state": cdp_state,
        }
        if save_snapshot is _save_portable_snapshot:
            snap_kwargs["flush_unloads"] = True
        if save_snapshot(profile_dir, **snap_kwargs):
            snapshot_saved = True
            with db.session() as conn:
                conn.execute("UPDATE session_runtime SET snapshot_pending=0 WHERE session_id=?", (session_id,))
        elif cookie_store.has_pending_session_cookies(profile_dir):
            db.log(
                "profile.cookie_snapshot_skipped",
                session["profile_id"],
                {"session_id": session_id, "reason": "pending_cookies_present"},
                actor=actor,
            )
        # CDP Browser.close is graceful on every platform and is the only
        # graceful option for headless profiles, which have no window to close.
        cdp_closed = False
        if cdp_state["available"]:
            if cdp.close_browser is _REAL_CLOSE_BROWSER:
                close_timeout = max(0.25, min(2.0, cdp_deadline - time.monotonic()))
                cdp_closed = bool(
                    cdp.close_browser(profile_dir, timeout=close_timeout, endpoint_timeout=min(close_timeout, ep_timeout))
                )
            else:
                cdp_closed = bool(cdp.close_browser(profile_dir))
        if cdp_closed:
            graceful_deadline = time.monotonic() + 2.0
            while session_alive(session) and time.monotonic() < graceful_deadline:
                time.sleep(0.1)
        if session_alive(session):
            host_platform.send_stop(pid, "chromium")
        timeout = float(db.get_setting("stop_timeout_sec", 8))
        deadline = time.monotonic() + timeout
        while session_alive(session) and time.monotonic() < deadline:
            time.sleep(0.1)
        if session_alive(session) and chromium.owns_lock(profile_dir, pid):
            host_platform.send_kill(pid)
            forced = True
            kill_deadline = time.monotonic() + 0.5
            while session_alive(session) and time.monotonic() < kill_deadline:
                time.sleep(0.05)

    if alive and not session_alive(session):
        stopped_dir = Path(session["user_data_dir"])
        if forced:
            chromium.cleanup_stale_chromium_lock(stopped_dir)
        else:
            try:
                reconciled = cookie_store.reconcile_portable_snapshot_from_sqlite(
                    stopped_dir, allow_empty_after=stop_started_ts
                )
                if reconciled and not snapshot_saved:
                    with db.session() as conn:
                        conn.execute("UPDATE session_runtime SET snapshot_pending=0 WHERE session_id=?", (session_id,))
                elif not reconciled and snapshot_saved:
                    cookie_store.align_portable_mtime_after_confirmed_stop(
                        stopped_dir, stop_started_utc=stop_started_utc
                    )
                if (
                    cdp.export_live_cookies is _REAL_EXPORT_LIVE_COOKIES
                    and not cookie_store.has_pending_session_cookies(stopped_dir)
                    and (stopped_dir / cookie_store.CHROMIUM_PORTABLE_FILENAME).is_file()
                    and not cookie_store._native_storage_occupied(stopped_dir)
                ):
                    now_ts = time.time()
                    unexpired = [
                        item
                        for item in cookie_store._read_portable_chromium_cookies(stopped_dir)
                        if item.get("expires", -1) != -1 and float(item.get("expires") or 0) > now_ts
                    ]
                    if unexpired:
                        host_platform.repair_profile_sandbox_acls(stopped_dir)
                        cookie_store.save_pending_session_cookies(stopped_dir, unexpired)
                        db.log(
                            "profile.cookie_sqlite_persist_failed",
                            session["profile_id"],
                            {"session_id": session_id, "requeued": len(unexpired)},
                            actor=actor,
                        )
            except Exception:  # noqa: BLE001
                pass
        finish_session(session_id, session["profile_id"], "killed" if forced else "stopped")
    db.log("session.stop", session["profile_id"], {"session_id": session_id}, actor=actor)
    with db.session() as conn:
        result = conn.execute("SELECT state FROM sessions WHERE id=?", (session_id,)).fetchone()
    return {"session_id": session_id, "state": result["state"] if result else "stopped"}


def stop_all_active(actor: str = "shutdown") -> dict:
    """Gracefully stop all running browser environments and checkpoint SQLite."""
    stop_fn = _facade("stop", stop)
    with db.session() as conn:
        rows = conn.execute(
            "SELECT id, profile_id FROM sessions WHERE state IN ('starting', 'running', 'stopping') ORDER BY started_at DESC"
        ).fetchall()
    stopped_ids: list[str] = []
    errors: list[dict[str, str]] = []
    for row in rows:
        sid = row["id"]
        try:
            stop_fn(sid, actor=actor)
            stopped_ids.append(sid)
        except Exception as exc:  # noqa: BLE001
            errors.append({"session_id": sid, "error": str(exc)})
    try:
        from .. import team_sync
        team_sync.release_all_my_locks()
    except Exception:  # noqa: BLE001
        pass
    try:
        with db.session() as conn:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception:  # noqa: BLE001
        pass
    return {"stopped_count": len(stopped_ids), "stopped_sessions": stopped_ids, "errors": errors}


def status(profile_id: str) -> dict:
    session_alive = _facade("_session_alive", _session_alive)
    recover_exit = _facade("_recover_exit", _recover_exit)
    with db.session() as conn:
        profile = conn.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if profile is None:
            raise LaunchError("PROFILE_NOT_FOUND", "环境不存在", 404)
        session = _active_session(conn, profile_id)
        if session and not session_alive(session):
            recover_exit(session, "PROCESS_GONE", "进程已退出")
            profile = conn.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
            session = None
    return {
        "profile_id": profile_id,
        "status": profile["status"],
        "session_id": session["id"] if session else None,
        "pid": session["pid"] if session else None,
        "browser_version": session["browser_version"] if session else None,
        "state": session["state"] if session else None,
    }

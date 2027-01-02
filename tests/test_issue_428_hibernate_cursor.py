"""Issue #428: decouple CDP/automation preview cursor from human hibernate protection."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from moltskin.services.core import config, db, launcher, live_view, memory_governor, scheduler
from moltskin.services.core.live_view import manager as manager_module
from moltskin.services.core.live_view import relay as relay_module

pytestmark = pytest.mark.usefixtures("data_dir")

_PIDS = (
    "pf_428_cdp_cursor",
    "pf_428_human_input",
    "pf_428_expiry",
    "pf_428_replay",
    "pf_428_schedule",
)


def _clear_governor_state(pid: str) -> None:
    with memory_governor._lock:
        memory_governor._last_activity.pop(pid, None)
        memory_governor._automation_activity.pop(pid, None)
        memory_governor._probe_failures.pop(pid, None)
        memory_governor._probe_backoff_until.pop(pid, None)
        memory_governor._agent_controls.pop(pid, None)
        memory_governor._active_leases.pop(pid, None)
        memory_governor._last_tab_signatures.pop(pid, None)


@pytest.fixture(autouse=True)
def _clean_governor_state():
    for pid in _PIDS:
        _clear_governor_state(pid)
    yield
    for pid in _PIDS:
        _clear_governor_state(pid)


def _seed_profile(
    pid: str,
    *,
    name: str = "Cursor Hibernate",
    running: bool = False,
    session_id: str | None = None,
) -> str | None:
    db.init_db()
    now = db.now()
    sess_id = session_id or f"ss_{pid}"
    user_data_dir = str(config.profile_directory(pid))
    with db.session() as conn:
        conn.execute(
            "INSERT INTO profiles(id, name, status, engine, user_data_dir, created_at, updated_at) "
            "VALUES (?, ?, ?, 'chromium', ?, ?, ?)",
            (pid, name, "running" if running else "stopped", user_data_dir, now, now),
        )
        if running:
            conn.execute(
                "INSERT INTO sessions(id, profile_id, pid, state, started_at) VALUES (?, ?, 0, 'running', ?)",
                (sess_id, pid, now),
            )
            conn.execute("UPDATE profiles SET last_session_id=? WHERE id=?", (sess_id, pid))
    return sess_id if running else None


def _make_relay(pid: str, profile_dir: Path):
    profile_dir.mkdir(parents=True, exist_ok=True)
    relay = live_view.LiveViewportRelay.__new__(live_view.LiveViewportRelay)
    relay.profile_id = pid
    relay.profile_dir = profile_dir
    relay._closed = False
    relay._cdp_session_id = "sid_issue_428"
    relay._target_id = "tab_issue_428"
    relay._latest_frame = None
    relay._latest_jpeg = b""
    relay._last_cursor = None
    relay._last_human_input_ts = 0.0
    relay._last_activity_event = None
    relay._last_activity = time.monotonic()
    relay._last_user_click_ts = 0.0
    relay._viewport_w = 1280
    relay._viewport_h = 800
    relay._current_url = "https://example.com"
    relay._current_title = "Example"
    relay._clients_lock = threading.Lock()
    relay._ws_clients = set()
    relay._frame_cond = threading.Condition()
    relay._wake_event = threading.Event()
    relay._needs_screencast_refresh_at = 0.0
    relay._reader_thread = SimpleNamespace(is_alive=lambda: True)
    relay.snapshot_state = lambda: {
        "target_id": relay._target_id,
        "url": relay._current_url,
        "title": relay._current_title,
        "viewport": {"width": relay._viewport_w, "height": relay._viewport_h},
        "tabs": [],
    }
    sent: list[tuple[str, dict]] = []

    def fake_send_async(method, params=None, *, session_id=None, await_reply=False):
        sent.append((method, dict(params or {})))
        return len(sent)

    relay._send_async = fake_send_async
    relay._sent_cdp = sent
    return relay


def _make_manager(pid: str, relay):
    mgr = live_view.LiveViewportManager()
    mgr._relays[pid] = relay
    return mgr


def _mock_hibernate_io(monkeypatch):
    stopped: list[dict] = []
    tabs = [{"url": "https://example.com/", "title": "Example"}]
    monkeypatch.setattr(memory_governor, "capture_open_tabs", lambda _dir: list(tabs))

    def fake_stop(session_id, actor="local", *, retry_snapshot=False):
        with db.session() as conn:
            row = conn.execute("SELECT profile_id FROM sessions WHERE id=?", (session_id,)).fetchone()
            pid = row["profile_id"] if row else ""
            conn.execute(
                "UPDATE sessions SET state='stopped', ended_at=? WHERE id=?",
                (db.now(), session_id),
            )
            conn.execute("UPDATE profiles SET status='ready' WHERE last_session_id=?", (session_id,))
        stopped.append({"session_id": session_id, "actor": actor, "profile_id": pid})
        return {"profile_id": pid, "state": "stopped"}

    monkeypatch.setattr(launcher, "stop", fake_stop)
    return stopped


def test_cdp_cursor_is_visual_only_and_does_not_block_hibernate(monkeypatch, tmp_path):
    pid = "pf_428_cdp_cursor"
    _seed_profile(pid, running=True)
    profile_dir = tmp_path / pid
    relay = _make_relay(pid, profile_dir)
    mgr = _make_manager(pid, relay)
    monkeypatch.setattr(live_view, "live_manager", mgr)
    stopped = _mock_hibernate_io(monkeypatch)

    # Side Agent / CDP automation broadcasts a preview cursor during a task.
    mgr.on_cdp_cursor(str(profile_dir), 420.4, 315.8, 1280, 800, pressed=True)

    # Visual cursor is recorded for preview/replay, but no human activity is claimed.
    assert relay._last_cursor is not None
    cursor = mgr.get_last_cursor(pid, max_age_s=30.0)
    assert cursor is not None
    assert (cursor["x"], cursor["y"], cursor["pressed"]) == (420.4, 315.8, True)
    assert mgr.get_last_human_input(pid, max_age_s=30.0) is None
    assert mgr.human_active_within(pid, 30.0) is False
    assert relay.human_active_within(30.0) is False

    reason = memory_governor.protection_reason(
        {"id": pid, "pinned_resident": 0, "pid": 0}, front_pid=None
    )
    assert reason is None
    assert "近期光标交互" not in (reason or "")

    # Scheduled post_action="hibernate" (force=False) passes protection and stops the window.
    result = memory_governor.hibernate_profile(pid, reason="schedule_post_hibernate", force=False)
    assert result["hibernated"] is True
    assert result["saved_tabs"] == [{"url": "https://example.com/", "title": "Example"}]
    assert stopped == [{"session_id": f"ss_{pid}", "actor": "memory_governor", "profile_id": pid}]
    with db.session() as conn:
        row = conn.execute("SELECT hibernated_at FROM profiles WHERE id=?", (pid,)).fetchone()
    assert row["hibernated_at"] is not None


@pytest.mark.parametrize(
    "event",
    [
        {"kind": "mouse", "type": "mouseMoved", "x": 40, "y": 50, "button": "none", "buttons": 0},
        {"kind": "mouse", "type": "mousePressed", "x": 40, "y": 50, "button": "left", "buttons": 1},
        {"kind": "mouse", "type": "mouseReleased", "x": 40, "y": 50, "button": "left", "buttons": 0},
        {"kind": "wheel", "x": 40, "y": 50, "deltaX": 0, "deltaY": 120},
        {"kind": "key", "type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
        {"kind": "key", "type": "char", "key": "a", "text": "a"},
        {"kind": "insertText", "text": "你好"},
        {"kind": "text", "text": "hello"},
    ],
    ids=["mouseMoved", "mousePressed", "mouseReleased", "wheel", "keyDown", "keyChar", "insertText", "text"],
)
def test_human_ws_input_marks_activity_and_protects(event, monkeypatch, tmp_path):
    pid = "pf_428_human_input"
    _seed_profile(pid, running=True)
    profile_dir = tmp_path / pid
    relay = _make_relay(pid, profile_dir)
    mgr = _make_manager(pid, relay)
    monkeypatch.setattr(live_view, "live_manager", mgr)

    assert relay.dispatch_events([event]) == 1
    assert len(relay._sent_cdp) == 1
    assert mgr.get_last_human_input(pid, max_age_s=30.0) is not None
    assert mgr.human_active_within(pid, 30.0) is True
    assert relay.human_active_within(30.0) is True
    assert (
        memory_governor.protection_reason({"id": pid, "pinned_resident": 0}, front_pid=None)
        == "近期光标交互"
    )
    with pytest.raises(launcher.LaunchError) as exc_info:
        memory_governor.hibernate_profile(pid, reason="schedule_post_hibernate", force=False)
    assert exc_info.value.code == "WINDOW_PROTECTED"
    assert "近期光标交互" in exc_info.value.message


def test_invalid_ws_events_do_not_mark_human_activity(monkeypatch, tmp_path):
    pid = "pf_428_human_input"
    profile_dir = tmp_path / pid
    relay = _make_relay(pid, profile_dir)
    mgr = _make_manager(pid, relay)
    monkeypatch.setattr(live_view, "live_manager", mgr)

    assert relay.dispatch_events([]) == 0
    assert relay.dispatch_events([{"kind": "mouse", "type": "notARealType"}]) == 0
    assert relay.dispatch_events([{"kind": "key", "type": "bogusKey"}]) == 0
    assert relay.dispatch_events([{"kind": "insertText", "text": ""}]) == 0
    assert mgr.get_last_human_input(pid, max_age_s=30.0) is None
    assert mgr.human_active_within(pid, 30.0) is False


def test_human_protection_expires_after_30s_window(monkeypatch, tmp_path):
    pid = "pf_428_expiry"
    profile_dir = tmp_path / pid
    relay = _make_relay(pid, profile_dir)
    mgr = _make_manager(pid, relay)
    monkeypatch.setattr(live_view, "live_manager", mgr)

    now = [1000.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(relay_module, "time", fake_time)
    monkeypatch.setattr(manager_module, "time", fake_time)

    assert relay.dispatch_events([{"kind": "mouse", "type": "mouseMoved", "x": 10, "y": 20}]) == 1
    assert mgr.human_active_within(pid, 30.0) is True
    assert (
        memory_governor.protection_reason({"id": pid, "pinned_resident": 0}, front_pid=None)
        == "近期光标交互"
    )

    now[0] = 1030.0
    assert mgr.human_active_within(pid, 30.0) is True
    now[0] = 1030.1
    assert mgr.human_active_within(pid, 30.0) is False
    assert mgr.get_last_human_input(pid, max_age_s=30.0) is None
    assert memory_governor.protection_reason({"id": pid, "pinned_resident": 0}, front_pid=None) is None


def test_cdp_cursor_replay_still_records_visual_position(monkeypatch, tmp_path):
    pid = "pf_428_replay"
    profile_dir = tmp_path / pid
    relay = _make_relay(pid, profile_dir)
    mgr = _make_manager(pid, relay)
    monkeypatch.setattr(live_view, "live_manager", mgr)

    class _Client:
        def __init__(self):
            self.messages: list[dict] = []

        def send_json(self, payload):
            self.messages.append(dict(payload))

        def close(self):
            pass

    first = _Client()
    relay.add_ws_client(first)
    mgr.on_cdp_cursor(str(profile_dir), 222.2, 111.1, 1280, 800, pressed=False)

    sent_cursor = [m for m in first.messages if m.get("type") == "cursor"]
    assert sent_cursor and sent_cursor[-1]["x"] == 222.2 and sent_cursor[-1]["y"] == 111.1
    assert relay._last_cursor is not None
    assert mgr.get_last_cursor(pid, max_age_s=30.0)["x"] == 222.2
    assert mgr.human_active_within(pid, 30.0) is False

    # A newly attached viewer still receives the recent CDP cursor replay.
    second = _Client()
    relay.add_ws_client(second)
    replayed = [m for m in second.messages if m.get("type") == "cursor"]
    assert replayed
    assert replayed[-1]["replay"] is True
    assert (replayed[-1]["x"], replayed[-1]["y"]) == (222.2, 111.1)


def test_scheduled_ai_agent_post_hibernate_ignores_its_cdp_cursor(monkeypatch, tmp_path):
    from moltskin.services.core import agent as side_agent

    pid = "pf_428_schedule"
    _seed_profile(pid, name="428 Schedule", running=False)
    profile_dir = tmp_path / pid
    relay = _make_relay(pid, profile_dir)
    mgr = _make_manager(pid, relay)
    monkeypatch.setattr(live_view, "live_manager", mgr)

    launches: list[str] = []

    def fake_launch(target_pid, *args, **kwargs):
        launches.append(target_pid)
        with db.session() as conn:
            conn.execute(
                "INSERT INTO sessions(id, profile_id, pid, state, started_at) VALUES (?, ?, 0, 'running', ?)",
                ("ss_428_schedule_run", target_pid, db.now()),
            )
            conn.execute(
                "UPDATE profiles SET status='running', last_session_id=? WHERE id=?",
                ("ss_428_schedule_run", target_pid),
            )
        return {"session_id": "ss_428_schedule_run"}

    monkeypatch.setattr(launcher, "launch", fake_launch)
    _mock_hibernate_io(monkeypatch)
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=time.time, sleep=lambda _s: None))

    def fake_stream(*, session_id, user_message, mode, pinned_profile_ids, **_kwargs):
        # The side agent's CDP click/scroll broadcasts its visual preview cursor mid-task.
        mgr.on_cdp_cursor(str(profile_dir), 500.0, 300.0, 1280, 800, pressed=True)
        yield 'data: {"type": "delta", "content": "done"}\n\n'
        yield 'data: {"type": "done", "awaiting_confirm": false}\n\n'

    monkeypatch.setattr(side_agent.orchestrator, "stream_user_turn", fake_stream)

    schedule = {"id": "sch_issue_428", "version": 1}
    cfg = scheduler.normalize_task_config(
        {"agent_prompt": "click and finish", "post_action": "hibernate"}, "ai_agent"
    )
    perms = scheduler.normalize_permissions(
        {"window_lifecycle": True, "page_read": True, "interact": True, "publish": False}, "ai_agent"
    )
    profile = {"id": pid, "name": "428 Schedule", "status": "stopped"}

    with memory_governor.WindowLease(pid, "schedule:ai_agent") as lease:
        status, _note = scheduler._run_ai_agent_on_profile(schedule, profile, cfg, perms, lease)

    assert status == "ok"
    assert launches == [pid]
    assert mgr.get_last_cursor(pid, max_age_s=30.0) is not None
    assert mgr.human_active_within(pid, 30.0) is False
    with db.session() as conn:
        row = conn.execute("SELECT hibernated_at FROM profiles WHERE id=?", (pid,)).fetchone()
        sess = conn.execute("SELECT state FROM sessions WHERE id='ss_428_schedule_run'").fetchone()
    assert row["hibernated_at"] is not None
    assert sess["state"] == "stopped"

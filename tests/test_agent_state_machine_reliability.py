"""Regression tests for PR 3: confirmation, concurrency, disconnect, rewind & ephemeral autofill state machine."""

from __future__ import annotations

import json
import threading

from fastapi.testclient import TestClient

from moltskin.services.core import agent, agent_tool_context, db, security
from moltskin.services.core.agent_session import PendingConfirmation
from moltskin.services.core.agent_tools import _apply_autofill_overrides, pop_ephemeral_autofill
from moltskin.services.core.main import app


def test_confirmation_local_only_preserves_pending_and_never_auto_approves_takeover(data_dir, monkeypatch):
    db.init_db()
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)
    agent.update_agent_config({"provider": "openai", "model": "gpt-4.1", "api_key": "sk-test"})

    orch = agent.AgentOrchestrator()
    sess = orch.get_or_create_session("sess_cfm_sm")
    calls = [
        {"id": "c_pub", "type": "function", "function": {"name": "click_element", "arguments": json.dumps({"profile_id": "pf_1", "selector": "#post", "purpose": "publish_or_submit"})}},
        {"id": "c_tk", "type": "function", "function": {"name": "request_human_takeover", "arguments": json.dumps({"profile_id": "pf_1", "reason": "captcha"})}},
    ]
    sess.messages.append({"role": "user", "content": "post"})
    sess.messages.append({"role": "assistant", "content": "", "tool_calls": calls})
    sess.pending = PendingConfirmation(
        confirm_id="cfm_1",
        confirm_kind="publish",
        mode="confirm_publish",
        model="openai::gpt-4.1",
        remaining_calls=calls,
        profile={"id": "pf_1", "name": "W1", "seq": 1},
        profiles=[{"id": "pf_1", "name": "W1", "seq": 1}],
        actions=[],
        round_num=5,
        max_rounds=10,
    )

    # 1. local_only blocks confirmation WITHOUT wiping sess.pending
    db.set_setting("agent_local_only", True)
    evts = [
        json.loads(f.removeprefix("data:"))
        for f in orch.stream_confirmation(session_id="sess_cfm_sm", confirm_id="cfm_1", approved=True)
    ]
    assert any(e["type"] == "error" and e["code"] == "LOCAL_ONLY_BLOCKED" for e in evts)
    assert sess.pending is not None and sess.pending.confirm_id == "cfm_1"

    # 2. Once local_only is turned off, approving publish runs c_pub and PAUSES on c_tk (never auto-approving takeover!),
    #    preserving round_num=5 and max_rounds=10!
    db.set_setting("agent_local_only", False)
    executed = []
    monkeypatch.setattr(agent, "execute_agent_tool", lambda name, args: (executed.append(name) or {"result": {"ok": True}, "summary": "ok"}))
    monkeypatch.setattr(agent, "_profile_brief", lambda pid: {"id": pid, "seq": 1, "name": "W1", "status": "stopped", "user_data_dir": "", "headless": False, "social_platform": "", "account_username": ""})

    evts2 = [
        json.loads(f.removeprefix("data:"))
        for f in orch.stream_confirmation(
            session_id="sess_cfm_sm",
            confirm_id="cfm_1",
            approved=True,
            completion_fn=lambda *a, **kw: iter([{"type": "_assistant_done", "message": {"role": "assistant", "content": "done"}}]),
        )
    ]
    assert executed == ["click_element"]
    step_starts = [e for e in evts2 if e["type"] == "step_start"]
    assert step_starts and step_starts[0]["round"] == 5 and step_starts[0]["max_rounds"] == 10
    confirm_ev = next(e for e in evts2 if e["type"] == "confirm_required")
    assert confirm_ev["confirm_kind"] == "takeover"
    assert sess.pending is not None and sess.pending.round_num == 5 and sess.pending.max_rounds == 10


def test_disconnect_on_step_done_preserves_completed_tool_result(data_dir, monkeypatch):
    db.init_db()
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)
    monkeypatch.setattr(agent, "resolve_model_target", lambda *a, **kw: {"provider": "openai", "provider_name": "OpenAI", "protocol": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-4.1", "api_key": "k"})
    monkeypatch.setattr(agent, "execute_agent_tool", lambda name, args: {"result": {"real_side_effect": True}, "summary": "done"})

    orch = agent.AgentOrchestrator()
    sess = orch.get_or_create_session("sess_disconnect")
    tc = {"id": "call_real_1", "type": "function", "function": {"name": "click_element", "arguments": json.dumps({"profile_id": "pf_1", "selector": "#go"})}}
    sess.messages.append({"role": "user", "content": "click"})
    sess.messages.append({"role": "assistant", "content": "", "tool_calls": [tc]})

    gen = orch._execute_tool_batch(sess, [tc], mode="auto", model="openai::gpt-4.1", round_num=1, max_rounds=10)
    first = json.loads(next(gen).removeprefix("data:"))
    assert first["type"] == "step_start"
    second = json.loads(next(gen).removeprefix("data:"))
    assert second["type"] == "step_done" and second["ok"] is True
    # Simulate SSE client disconnecting right after step_done (triggers GeneratorExit in finally)
    gen.close()

    tool_msgs = [m for m in sess.messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_real_1"]
    assert len(tool_msgs) == 1
    assert json.loads(tool_msgs[0]["content"]) == {"real_side_effect": True}


def test_pause_for_takeover_isolation_busy_rewind_409_and_synthetic_resume_alignment(data_dir, monkeypatch):
    db.init_db()
    orch = agent.AgentOrchestrator()

    # 1. pause_for_takeover must NOT pause an unrelated busy session
    busy_sess = orch.get_or_create_session("sess_busy_other")
    busy_sess.touched_profile_ids.add("pf_other")
    busy_sess.turn_lock.acquire()
    try:
        res = orch.pause_for_takeover("", profile_id="pf_unrelated")
        assert res["paused"] is False
        assert not busy_sess.pause_event.is_set()

        # Matching profile DOES pause
        res_hit = orch.pause_for_takeover("", profile_id="pf_other")
        assert res_hit["paused"] is True and res_hit["session_id"] == "sess_busy_other"
    finally:
        busy_sess.turn_lock.release()

    # 2. /api/v1/agent/rewind returns HTTP 409 when session is busy
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer " + security.get_token()}
        monkeypatch.setattr(
            agent.orchestrator,
            "rewind_session",
            lambda sid, idx: (_ for _ in ()).throw(agent.AgentError("当前任务仍在收尾退出")),
        )
        r = client.post("/api/v1/agent/rewind", headers=headers, json={"session_id": "s1", "turn_index": 0})
        assert r.status_code == 409
        body = r.json()
        assert (body.get("error") or body.get("detail"))["code"] == "SESSION_BUSY"

    # 3. Synthetic takeover resume message does not shift rewind turn_index and is stripped from wire
    sess = orch.get_or_create_session("sess_rewind_sync")
    sess.messages = [
        {"role": "user", "content": "turn 0"},
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": "我已完成手动接管操作", "_synthetic_resume": True},
        {"role": "assistant", "content": "finished turn 0"},
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "finished turn 1"},
    ]
    sess.ui_events = [
        {"type": "user", "text": "turn 0"},
        {"type": "bot_text", "text": "finished turn 0"},
        {"type": "user", "text": "turn 1"},
        {"type": "bot_text", "text": "finished turn 1"},
    ]
    wire = agent_tool_context.chat_messages(
        sess.messages, {"provider": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-4.1"}
    )
    assert all("_synthetic_resume" not in m for m in wire)

    rw = orch.rewind_session("sess_rewind_sync", 1)
    assert rw["dropped_turns"] == 1 and rw["remaining_turns"] == 1
    assert [m["content"] for m in sess.messages if m.get("role") == "user"] == ["turn 0", "我已完成手动接管操作"]


def test_ephemeral_autofill_scoped_by_session_and_call_id():
    calls_a = [{"id": "call_a", "function": {"name": "autofill_login", "arguments": json.dumps({"profile_id": "pf_shared"})}}]
    calls_b = [{"id": "call_b", "function": {"name": "autofill_login", "arguments": json.dumps({"profile_id": "pf_shared"})}}]
    _apply_autofill_overrides(calls_a, {"pf_shared": {"username": "alice", "password": "pwA", "save": False}}, session_id="sess_A")
    _apply_autofill_overrides(calls_b, {"pf_shared": {"username": "bob", "password": "pwB", "save": False}}, session_id="sess_B")

    got_b = pop_ephemeral_autofill("pf_shared", session_id="sess_B", call_id="call_b")
    got_a = pop_ephemeral_autofill("pf_shared", session_id="sess_A", call_id="call_a")
    assert got_b == {"username": "bob", "password": "pwB"}
    assert got_a == {"username": "alice", "password": "pwA"}


def test_bounded_turn_lock_returns_session_busy(data_dir, monkeypatch):
    db.init_db()
    orch = agent.AgentOrchestrator()
    sess = orch.get_or_create_session("sess_busy_lock")
    orig_acquire = sess.turn_lock.acquire

    class _FakeLock:
        def acquire(self, *a, **kw):
            return False

        def release(self):
            pass

        def locked(self):
            return True

    sess.turn_lock = _FakeLock()  # type: ignore[assignment]
    try:
        evts = [
            json.loads(f.removeprefix("data:"))
            for f in orch.stream_user_turn(session_id="sess_busy_lock", user_message="hello")
        ]
        assert any(e["type"] == "error" and e["code"] == "SESSION_BUSY" for e in evts)
        assert evts[-1] == {"type": "done", "awaiting_confirm": False}
    finally:
        sess.turn_lock = threading.Lock()
        _ = orig_acquire

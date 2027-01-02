"""Regression tests for PR 3: confirmation, concurrency, disconnect, rewind & ephemeral autofill state machine."""

from __future__ import annotations

import json
import socket
import threading
import time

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


def test_stalled_llm_stream_aborts_promptly_so_next_turn_never_hits_session_busy(data_dir, monkeypatch):
    """Issue #467: a turn blocked in httpx waiting on slow reasoning must abort promptly on a new turn."""
    db.init_db()
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    req1_arrived = threading.Event()
    stop_srv = threading.Event()

    def _serve_conn(conn: socket.socket, idx: int) -> None:
        try:
            conn.settimeout(2.0)
            try:
                conn.recv(8192)
            except OSError:
                pass
            if idx == 0:
                req1_arrived.set()
                # Stall before sending headers (simulates high-reasoning thinking stall).
                stop_srv.wait(15.0)
            else:
                body = (
                    b'data: {"choices":[{"delta":{"content":"\xe7\xaa\x97\xe5\x8f\xa3\xe5\xb7\xb2\xe6\x89\x93\xe5\xbc\x80"}}]}\n\n'
                    b"data: [DONE]\n\n"
                )
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Connection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                conn.sendall(resp)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop() -> None:
        idx = 0
        srv.settimeout(0.2)
        while not stop_srv.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=_serve_conn, args=(conn, idx), daemon=True).start()
            idx += 1

    threading.Thread(target=_accept_loop, daemon=True).start()

    try:
        agent.update_agent_config({
            "provider": "custom",
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "mock-reasoner",
            "api_key": "sk-local-test",
            "protocol": "openai",
        })
        orch = agent.AgentOrchestrator()

        turn1_evts: list[dict] = []
        turn1_done = threading.Event()

        def _run_turn1() -> None:
            try:
                for frame in orch.stream_user_turn(session_id="sess_stall_467", user_message="first turn"):
                    if frame.startswith("data:"):
                        turn1_evts.append(json.loads(frame.removeprefix("data:")))
            finally:
                turn1_done.set()

        t1 = threading.Thread(target=_run_turn1, daemon=True)
        t1.start()
        assert req1_arrived.wait(5.0), "turn 1 never reached mock LLM server"

        t0 = time.monotonic()
        turn2_evts = [
            json.loads(frame.removeprefix("data:"))
            for frame in orch.stream_user_turn(session_id="sess_stall_467", user_message="你开好几个窗口我看看")
            if frame.startswith("data:")
        ]
        elapsed = time.monotonic() - t0

        assert elapsed < 2.5, f"turn 2 took too long ({elapsed:.2f}s); old LLM stream did not abort promptly"
        assert not any(e.get("code") == "SESSION_BUSY" for e in turn2_evts), turn2_evts
        assert "".join(e.get("delta", "") for e in turn2_evts if e.get("type") == "text") == "窗口已打开"
        assert turn2_evts[-1]["type"] == "done"
        assert turn1_done.wait(2.0), "turn 1 thread did not exit promptly after cancellation"
    finally:
        stop_srv.set()
        try:
            srv.close()
        except OSError:
            pass


def test_stalled_mid_stream_openai_and_anthropic_cancel_promptly(data_dir, monkeypatch):
    """Issue #467: mid-stream SSE stalls on both OpenAI and Anthropic protocols abort cleanly on cancel_event."""
    from moltskin.services.core import agent_stream

    db.init_db()
    for proto, sse_chunk in (
        ("openai", b'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n\n'),
        ("anthropic", b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"thinking..."}}\n\n'),
    ):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]
        stop_srv = threading.Event()

        def _server(s=srv, chunk=sse_chunk, ev=stop_srv) -> None:
            conn = None
            try:
                conn, _ = s.accept()
                conn.recv(8192)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                    + f"{len(chunk):x}\r\n".encode()
                    + chunk
                    + b"\r\n"
                )
                ev.wait(15.0)
            except OSError:
                pass
            finally:
                if conn:
                    try:
                        conn.close()
                    except OSError:
                        pass
                try:
                    s.close()
                except OSError:
                    pass

        threading.Thread(target=_server, daemon=True).start()
        try:
            monkeypatch.setattr(
                agent_stream,
                "resolve_model_target",
                lambda *a, p=proto, pt=port, **kw: {
                    "provider": "custom",
                    "provider_name": "Mock",
                    "protocol": p,
                    "base_url": f"http://127.0.0.1:{pt}/v1",
                    "model": "mock-m",
                    "api_key": "sk-test",
                },
            )
            cancel_ev = threading.Event()
            seen = []
            t0 = time.monotonic()
            raised = None
            try:
                for ev in agent_stream.stream_deepseek_completion(
                    [{"role": "user", "content": "hi"}],
                    model="mock-m",
                    api_key="sk-test",
                    cancel_event=cancel_ev,
                ):
                    seen.append(ev)
                    # Trigger cancel as soon as first reasoning delta arrives; server now stalls for 15s
                    threading.Timer(0.05, cancel_ev.set).start()
            except agent.AgentError as exc:
                raised = str(exc)
            elapsed = time.monotonic() - t0
            assert seen and seen[0]["type"] == "reasoning"
            assert raised == "已手动停止当前 Agent 任务", f"[{proto}] unexpected error: {raised}"
            assert elapsed < 1.5, f"[{proto}] mid-stream cancel took {elapsed:.2f}s"
        finally:
            stop_srv.set()


def test_browser_cli_sleep_step_honors_cancel_event_immediately():
    """Issue #467: batch sleep step must wake up immediately when cancel_event is set."""
    from moltskin._browser_cli.runner import execute_steps

    class _DummySession:
        active_target_id = "tab_1"

    cancel_ev = threading.Event()
    threading.Timer(0.12, cancel_ev.set).start()
    t0 = time.monotonic()
    res = execute_steps(
        _DummySession(),  # type: ignore[arg-type]
        [{"action": "sleep", "seconds": 5.0}],
        cancel_event=cancel_ev,
        return_on_error=True,
    )
    elapsed = time.monotonic() - t0
    assert res["ok"] is False and res["cancelled"] is True
    assert elapsed < 1.0, f"sleep step did not honor cancel_event ({elapsed:.2f}s)"

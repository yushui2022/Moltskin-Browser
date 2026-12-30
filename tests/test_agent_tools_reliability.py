"""Regression tests for PR 1: Side Agent browser tools, refs, multi-tab memory, and arg normalization."""

from __future__ import annotations

import json
import threading

import pytest

from moltskin._browser_cli import runner as cli_runner
from moltskin.input_mode import parse_request_input_mode
from moltskin.services.core import agent, agent_executor, cdp, cdp_common, db, launcher, live_view
from moltskin.services.core.agent_tools import (
    _is_high_impact_or_publish,
    _needs_confirmation,
    bind_active_tool_context,
    coerce_bool,
    describe_tool_call,
    resolve_profile_ref,
)
from moltskin.services.core.agent_tools_schema import AGENT_TOOLS


def test_snapshot_js_nodeguard_history_and_caps():
    js = cdp_common._SNAPSHOT_JS
    assert "el.isContentEditable" in js
    assert "role === 'textbox'" in js
    assert "prevHistory.size > 8" in js
    assert "rawHref.length > 240" in js
    assert "fullSel.length > 240 ? ref" in js
    # nodeGuard must not include disabled state transitions (e.g. Post button enabling after typing)
    guard_section = js.split("const nodeGuard = (el) => {", 1)[1].split("const resolveOffsets", 1)[0]
    assert "disabled" not in guard_section


def test_coerce_bool_and_input_mode_string_booleans():
    assert coerce_bool("false", True) is False
    assert coerce_bool("0", True) is False
    assert coerce_bool("no", True) is False
    assert coerce_bool("true", False) is True
    assert coerce_bool("1", False) is True
    assert coerce_bool(None, True) is True

    assert parse_request_input_mode({"fast": "false"}) == "human"
    assert parse_request_input_mode({"fast": "0"}) == "human"
    assert parse_request_input_mode({"fast": "true"}) == "fast"

    # String "false" must NOT trigger high-impact publish confirmation gates!
    assert _is_high_impact_or_publish("autofill_login", {"profile_id": "pf_1", "submit": "false"}) is False
    assert _is_high_impact_or_publish("press_key", {"profile_id": "pf_1", "key": "Tab", "is_submit": "false"}) is False
    assert _is_high_impact_or_publish(
        "run_browser_steps",
        {"profile_id": "pf_1", "steps": [{"action": "fill", "target": "@1", "value": "hi", "submit": "false"}]},
    ) is False
    assert _needs_confirmation(
        "confirm_publish", "autofill_login", {"profile_id": "pf_1", "submit": "false"}, {"pf_1"}
    ) is None


def test_parse_tool_args_and_resolve_profile_ref(data_dir):
    db.init_db()
    with db.session() as conn:
        now = db.now()
        conn.execute(
            "INSERT INTO profiles(id, name, status, engine, user_data_dir, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("pf_alpha01", "TikTok US Main", "running", "chromium", str(data_dir / "pf_alpha01"), now, now),
        )
        conn.execute(
            "INSERT INTO profiles(id, name, status, engine, user_data_dir, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("pf_beta02", "X Growth", "stopped", "chromium", str(data_dir / "pf_beta02"), now, now),
        )

    assert resolve_profile_ref("`pf_alpha01`") == "pf_alpha01"
    assert resolve_profile_ref("#1") == "pf_alpha01"
    assert resolve_profile_ref("2") == "pf_beta02"
    assert resolve_profile_ref("#1 TikTok US Main") == "pf_alpha01"
    assert resolve_profile_ref("tiktok us main") == "pf_alpha01"
    assert resolve_profile_ref("", pinned_profile_ids=["pf_beta02"], allow_pinned_fallback=True) == "pf_beta02"
    assert resolve_profile_ref("", pinned_profile_ids=["pf_beta02"], allow_pinned_fallback=False) == ""

    # Double-encoded JSON & fenced JSON unwrapping
    fenced, err1 = agent_executor._parse_tool_args_object('```json\n{"profile_id": "#1", "delta_y": "500px"}\n```')
    assert err1 == "" and fenced == {"profile_id": "#1", "delta_y": "500px"}
    double_enc, err2 = agent_executor._parse_tool_args_object(json.dumps('{"profile_id": "pf_alpha01"}'))
    assert err2 == "" and double_enc == {"profile_id": "pf_alpha01"}

    # Bad numeric args must never crash describe_tool_call
    title, detail, _ = describe_tool_call("scroll_page", {"profile_id": "pf_alpha01", "delta_y": "down"})
    assert "滚动" in title or "滚轮" in title
    assert "520" in detail


def test_multitab_target_memory_and_no_focus_steal_on_reuse(data_dir, monkeypatch, tmp_path):
    db.init_db()
    pdir = tmp_path / "pf_tab1"
    pdir.mkdir()
    monkeypatch.setattr(agent, "_running_profile_dir", lambda pid: pdir)
    monkeypatch.setattr(agent, "_profile_brief", lambda pid: {"id": pid, "seq": 1, "name": "TabWin", "status": "running", "user_data_dir": str(pdir), "headless": False, "social_platform": "", "account_username": ""})
    monkeypatch.setattr(agent, "_capture_preview_jpeg", lambda pid, target_id="": None)
    monkeypatch.setattr(agent, "upsert_window_memory", lambda *a, **kw: None)

    recorded: list[tuple[str, dict]] = []
    monkeypatch.setattr(cdp, "new_page", lambda _pdir, url="about:blank": {"target_id": "tab_new_9", "url": url})
    monkeypatch.setattr(
        cdp,
        "snapshot",
        lambda _pdir, **kw: (recorded.append(("snapshot", kw)) or {"target_id": kw.get("target_id") or "tab_0", "url": "https://example.com", "title": "Ex", "elements": [], "text": ""}),
    )
    monkeypatch.setattr(
        cdp,
        "click",
        lambda _pdir, **kw: (recorded.append(("click", kw)) or {"target_id": kw.get("target_id") or "tab_0", "humanized": False}),
    )
    monkeypatch.setattr(cdp, "wait_settle", lambda *a, **kw: None)
    monkeypatch.setattr(cdp, "close_page", lambda _pdir, tid: {"closed": tid})
    monkeypatch.setattr(cdp, "list_pages", lambda _pdir, timeout=1.2: [{"target_id": "tab_existing", "url": "https://example.com/app", "title": "App"}])

    activate_called = []
    monkeypatch.setattr(cdp, "activate_page", lambda _pdir, target_id="": activate_called.append(target_id))

    active_targets: dict[str, str] = {}
    with bind_active_tool_context(session_id="sess_tab_iso", active_target_by_profile=active_targets):
        agent.execute_agent_tool("manage_tab", {"profile_id": "pf_tab1", "action": "new", "url": "https://example.com/new"})
        assert active_targets["pf_tab1"] == "tab_new_9"

        agent.execute_agent_tool("snapshot_page", {"profile_id": "pf_tab1"})
        assert recorded[-1] == ("snapshot", {**recorded[-1][1], "target_id": "tab_new_9"})

        agent.execute_agent_tool("click_element", {"profile_id": "pf_tab1", "selector": "#ok"})
        assert recorded[-1][1]["target_id"] == "tab_new_9"

        agent.execute_agent_tool("manage_tab", {"profile_id": "pf_tab1", "action": "close", "target_id": "tab_new_9"})
        assert "pf_tab1" not in active_targets

        # Reusing exact existing tab must NOT call cdp.activate_page (focus steal)
        nav_out = agent.execute_agent_tool("navigate_page", {"profile_id": "pf_tab1", "url": "https://example.com/app"})
        assert nav_out["result"]["target_id"] == "tab_existing"
        assert activate_called == []
        assert active_targets["pf_tab1"] == "tab_existing"


def test_screenshot_page_uses_6s_timeout_and_propagates_cdp_error(data_dir, monkeypatch, tmp_path):
    db.init_db()
    pdir = tmp_path / "pf_shot"
    pdir.mkdir()
    monkeypatch.setattr(agent, "_running_profile_dir", lambda pid: pdir)
    monkeypatch.setattr(agent, "_profile_brief", lambda pid: {"id": pid, "seq": 1, "name": "ShotWin", "status": "running", "user_data_dir": str(pdir), "headless": False, "social_platform": "", "account_username": ""})

    seen_timeouts = []

    def fail_shot(_pdir, *, target_id="", image_format="jpeg", timeout=1.8):
        seen_timeouts.append(timeout)
        raise cdp.CDPError("CDP_TIMEOUT", "page compositor busy", 504)

    monkeypatch.setattr(cdp, "screenshot", fail_shot)
    with pytest.raises(agent.AgentError, match="CDP_TIMEOUT"):
        agent.execute_agent_tool("screenshot_page", {"profile_id": "pf_shot"})
    assert seen_timeouts == [6.0]


def test_batch_dispatch_isolates_per_window_launch_failure(data_dir, monkeypatch, tmp_path):
    db.init_db()
    pdir_ok = tmp_path / "pf_ok"
    pdir_ok.mkdir()
    briefs = {
        "pf_bad": {"id": "pf_bad", "seq": 1, "name": "BadWin", "status": "stopped", "user_data_dir": str(tmp_path / "bad"), "headless": False, "social_platform": "", "account_username": ""},
        "pf_ok": {"id": "pf_ok", "seq": 2, "name": "OkWin", "status": "running", "user_data_dir": str(pdir_ok), "headless": False, "social_platform": "", "account_username": ""},
    }
    monkeypatch.setattr(agent, "_profile_brief", lambda pid: briefs.get(pid))
    monkeypatch.setattr(agent, "_running_profile_dir", lambda pid: pdir_ok)
    monkeypatch.setattr(agent, "_capture_preview_jpeg", lambda pid, target_id="": None)
    monkeypatch.setattr(agent, "upsert_window_memory", lambda *a, **kw: None)
    monkeypatch.setattr(launcher, "activate_panel_window_fast", lambda: None)

    def fake_launch(pid, background=True):
        if pid == "pf_bad":
            raise RuntimeError("proxy tunnel unreachable")

    monkeypatch.setattr(launcher, "launch", fake_launch)
    monkeypatch.setattr(live_view.live_manager, "ensure_passive_ready", lambda *a, **kw: None)
    monkeypatch.setattr(live_view.live_manager, "sync_active_target", lambda *a, **kw: None)
    monkeypatch.setattr(cdp, "navigate", lambda _pdir, u, **kw: {"url": u, "target_id": "t_ok"})

    out = agent.execute_agent_tool(
        "batch_dispatch_windows",
        {
            "tasks": [
                {"profile_id": "pf_bad", "url": "https://example.com"},
                {"profile_id": "pf_ok", "url": "https://example.org"},
            ]
        },
    )
    assert out["result"]["ok"] == 1
    assert out["result"]["total"] == 2
    by_id = {r["profile_id"]: r for r in out["result"]["results"]}
    assert by_id["pf_bad"]["ok"] is False and "proxy tunnel" in by_id["pf_bad"]["error"]
    assert by_id["pf_ok"]["ok"] is True


def test_run_browser_steps_schema_parity_and_press_dialog(monkeypatch):
    schema = next(t["function"] for t in AGENT_TOOLS if t["function"]["name"] == "run_browser_steps")
    step_props = schema["parameters"]["properties"]["steps"]["items"]["properties"]
    assert set(step_props["action"]["enum"]) == set(cli_runner.ALLOWED_BATCH_ACTIONS)
    for key in ("selector", "x", "y", "button", "click_count", "dialog", "prompt_text", "accept", "switch_to_popup", "source", "target_id"):
        assert key in step_props

    # Verify runner forwards dialog/prompt_text in press step and coerces string booleans
    seen = []

    class _FakeSession:
        input_mode = "auto"
        active_target_id = "t1"

        def press(self, key, **kw):
            seen.append(("press", key, kw))
            return {"dialogs": [{"handled": "accept"}]}

        def handle_dialog(self, *, accept=True, prompt_text=""):
            seen.append(("handle_dialog", accept, prompt_text))
            return {"ok": True}

    rep = cli_runner.execute_steps(
        _FakeSession(),  # type: ignore[arg-type]
        [
            {"action": "press", "key": "Enter", "dialog": "accept", "prompt_text": "yes"},
            {"action": "handle_dialog", "accept": "false"},
        ],
    )
    assert rep["ok"] is True
    assert seen[0][0] == "press" and seen[0][2]["dialog"] == "accept" and seen[0][2]["prompt_text"] == "yes"
    assert seen[1] == ("handle_dialog", False, "")


def test_honest_step_done_ok_and_sliding_repeat_failure_guard(data_dir, monkeypatch):
    db.init_db()
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)
    monkeypatch.setattr(agent, "resolve_model_target", lambda *a, **kw: {"provider": "openai", "provider_name": "OpenAI", "protocol": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-4.1", "api_key": "k"})

    # Sequence: fail click -> read-only snapshot (must NOT reset counter!) -> fail click -> fail click -> halt!
    long_prefix = "x" * 170
    turn_calls = [
        [{"id": "c1", "type": "function", "function": {"name": "click_element", "arguments": json.dumps({"profile_id": "pf_1", "selector": long_prefix + "_A"})}}],
        [{"id": "c2", "type": "function", "function": {"name": "snapshot_page", "arguments": json.dumps({"profile_id": "pf_1"})}}],
        [{"id": "c3", "type": "function", "function": {"name": "click_element", "arguments": json.dumps({"profile_id": "pf_1", "selector": long_prefix + "_A"})}}],
        [{"id": "c4", "type": "function", "function": {"name": "click_element", "arguments": json.dumps({"profile_id": "pf_1", "selector": long_prefix + "_A"})}}],
    ]
    round_num = {"i": 0}

    def fake_completion(messages, **kw):
        idx = round_num["i"]
        round_num["i"] += 1
        if idx < len(turn_calls):
            yield {"type": "_assistant_done", "message": {"role": "assistant", "content": "", "tool_calls": turn_calls[idx]}}
        else:
            yield {"type": "_assistant_done", "message": {"role": "assistant", "content": "should not reach"}}

    def fake_exec(name, args):
        if name == "snapshot_page":
            return {"result": {"url": "https://example.com", "elements": []}, "summary": "ok"}
        return {"result": {"ok": False, "error": "ELEMENT_NOT_FOUND"}, "summary": "未找到元素"}

    monkeypatch.setattr(agent, "execute_agent_tool", fake_exec)
    orch = agent.AgentOrchestrator()
    sess = orch.get_or_create_session("sess_loop_guard")
    frames = list(
        orch._drive_loop(
            sess,
            mode="auto",
            model="openai::gpt-4.1",
            api_key="k",
            completion_fn=fake_completion,
            cancel_ev=threading.Event(),
            max_rounds=10,
        )
    )
    events = [json.loads(f.removeprefix("data:")) for f in frames]
    step_dones = [e for e in events if e["type"] == "step_done"]
    # Structured {"ok": False} must emit step_done.ok == False!
    assert [s["ok"] for s in step_dones] == [False, True, False, False]
    # Loop halted automatically after 3rd identical failure despite intervening snapshot_page!
    assert round_num["i"] == 4
    assert any(e["type"] == "text" and "自动中止循环" in e["delta"] for e in events)

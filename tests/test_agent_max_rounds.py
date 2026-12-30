"""Tests for Side Agent unlimited tool rounds (default 0), OOM rolling compaction, stall breaker, and reasoning effort slider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from moltskin.services.core import agent as side_agent
from moltskin.services.core import agent_context, agent_responses, agent_stream, db, main
from moltskin.services.core.agent_providers import (
    AGENT_REASONING_EFFORTS,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_REASONING_EFFORT,
    MAX_MAX_TOOL_ROUNDS,
    MIN_MAX_TOOL_ROUNDS,
    normalize_max_tool_rounds,
    normalize_reasoning_effort,
)
from moltskin.services.core.agent_tool_context import LIVE_FIELDS
from moltskin.services.core.security import get_token

ROOT = Path(__file__).resolve().parents[1]


def _parse_sse(chunks) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for raw in chunks:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        for block in text.split("\n\n"):
            line = block.strip()
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_token()}"}


def test_normalize_max_tool_rounds_and_reasoning_effort_bounds():
    assert DEFAULT_MAX_TOOL_ROUNDS == 0
    assert MIN_MAX_TOOL_ROUNDS == 5
    assert MAX_MAX_TOOL_ROUNDS == 500
    assert DEFAULT_REASONING_EFFORT == "auto"
    assert AGENT_REASONING_EFFORTS == ("auto", "off", "low", "medium", "high", "xhigh")

    assert normalize_max_tool_rounds(None) == 0
    assert normalize_max_tool_rounds(0) == 0
    assert normalize_max_tool_rounds("0") == 0
    assert normalize_max_tool_rounds("unlimited") == 0
    assert normalize_max_tool_rounds("无限") == 0
    assert normalize_max_tool_rounds("20") == 20
    assert normalize_max_tool_rounds(1) == 5
    assert normalize_max_tool_rounds(999) == 500
    assert normalize_max_tool_rounds("bad") == 0

    assert normalize_max_tool_rounds(0, strict=True) == 0
    assert normalize_max_tool_rounds("0", strict=True) == 0
    assert normalize_max_tool_rounds(5, strict=True) == 5
    assert normalize_max_tool_rounds("60", strict=True) == 60
    assert normalize_max_tool_rounds(500, strict=True) == 500

    for bad in (None, "", "abc", 4, 501, -5, True, False, 12.5, "12.5"):
        with pytest.raises(ValueError):
            normalize_max_tool_rounds(bad, strict=True)

    assert normalize_reasoning_effort(None) == "auto"
    assert normalize_reasoning_effort("auto", strict=True) == "auto"
    assert normalize_reasoning_effort("off", strict=True) == "off"
    assert normalize_reasoning_effort("none", strict=True) == "off"
    assert normalize_reasoning_effort("low", strict=True) == "low"
    assert normalize_reasoning_effort("medium", strict=True) == "medium"
    assert normalize_reasoning_effort("high", strict=True) == "high"
    assert normalize_reasoning_effort("xhigh", strict=True) == "xhigh"
    assert normalize_reasoning_effort("max", strict=True) == "xhigh"
    assert normalize_reasoning_effort("高", strict=True) == "high"
    assert normalize_reasoning_effort("极高", strict=True) == "xhigh"
    for bad_eff in (None, True, False, "ultra_turbo", "999"):
        with pytest.raises(ValueError):
            normalize_reasoning_effort(bad_eff, strict=True)


def test_agent_config_api_persists_unlimited_rounds_and_reasoning_effort(data_dir):
    db.init_db()

    with TestClient(main.app) as client:
        r0 = client.get("/api/v1/agent/config", headers=_auth_headers())
        assert r0.status_code == 200
        assert r0.json()["data"]["max_tool_rounds"] == 0
        assert r0.json()["data"]["reasoning_effort"] == "auto"

        r1 = client.put(
            "/api/v1/agent/config",
            headers=_auth_headers(),
            json={"max_tool_rounds": 100, "reasoning_effort": "high"},
        )
        assert r1.status_code == 200
        assert r1.json()["data"]["max_tool_rounds"] == 100
        assert r1.json()["data"]["reasoning_effort"] == "high"

        r2 = client.put(
            "/api/v1/agent/config",
            headers=_auth_headers(),
            json={"max_tool_rounds": 0, "reasoning_effort": "xhigh"},
        )
        assert r2.status_code == 200
        assert r2.json()["data"]["max_tool_rounds"] == 0
        assert r2.json()["data"]["reasoning_effort"] == "xhigh"

        r_check = client.get("/api/v1/agent/config", headers=_auth_headers())
        assert r_check.status_code == 200
        assert r_check.json()["data"]["max_tool_rounds"] == 0
        assert r_check.json()["data"]["reasoning_effort"] == "xhigh"

        for bad_val in (4, 501, "abc", True, 20.5):
            r_bad = client.put(
                "/api/v1/agent/config",
                headers=_auth_headers(),
                json={"max_tool_rounds": bad_val},
            )
            assert r_bad.status_code == 422, f"Expected 422 for {bad_val!r}, got {r_bad.status_code}"

        r_bad_eff = client.put(
            "/api/v1/agent/config",
            headers=_auth_headers(),
            json={"reasoning_effort": "bogus_level"},
        )
        assert r_bad_eff.status_code == 422


def test_drive_loop_honors_configured_finite_max_tool_rounds_and_emits_notice(data_dir, monkeypatch):
    db.init_db()
    side_agent.update_agent_config({"max_tool_rounds": 6})

    orch = side_agent.AgentOrchestrator()
    sess = orch.get_or_create_session()
    sess.messages.append({"role": "user", "content": "连续查询 10 次窗口状态"})

    monkeypatch.setattr(
        side_agent,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "deepseek",
            "provider_name": "DeepSeek",
            "model": "deepseek-chat",
            "api_key": "sk-test",
            "base_url": "http://127.0.0.1:9999/v1",
        },
    )
    monkeypatch.setattr(orch, "_persist_session", lambda *a, **kw: None)

    call_count = 0

    def _fake_tool(name, args, **kw):
        nonlocal call_count
        call_count += 1
        return {
            "summary": f"第 {call_count} 次查询完成",
            "result": {"step": call_count},
            "profiles": [],
            "card": None,
        }

    monkeypatch.setattr(side_agent, "execute_agent_tool", _fake_tool)

    round_i = 0

    def _always_tool_completion(messages, *, model, api_key, cancel_event=None):
        nonlocal round_i
        round_i += 1
        yield {
            "type": "_assistant_done",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{round_i}",
                        "type": "function",
                        "function": {"name": "list_profiles", "arguments": json.dumps({"seq": round_i})},
                    }
                ],
            },
        }

    with sess.turn_lock:
        events = _parse_sse(
            orch._drive_loop(
                sess,
                mode="auto",
                model="deepseek-chat",
                api_key="sk-test",
                completion_fn=_always_tool_completion,
            )
        )

    starts = [e for e in events if e.get("type") == "step_start"]
    assert len(starts) == 6
    assert [s["round"] for s in starts] == [1, 2, 3, 4, 5, 6]
    assert all(s["max_rounds"] == 6 for s in starts)

    texts = "".join(e.get("delta", "") for e in events if e.get("type") == "text")
    assert "6 轮" in texts

    notices = [e for e in events if e.get("type") == "notice" and e.get("code") == "MAX_ROUNDS_REACHED"]
    assert len(notices) == 1
    assert notices[0]["level"] == "warn"
    assert notices[0]["max_rounds"] == 6


def test_unlimited_rounds_runs_120_steps_without_oom_and_keeps_context_and_ram_bounded(data_dir, monkeypatch):
    """Default unlimited rounds (0) runs 120 tool steps smoothly with strictly bounded wire payload & RAM."""
    db.init_db()
    # Default setting is 0 (unlimited)
    assert side_agent.get_agent_config()["max_tool_rounds"] == 0

    orch = side_agent.AgentOrchestrator()
    sess = orch.get_or_create_session()
    sess.messages.append({"role": "user", "content": "执行 120 步长任务采集与处理"})

    monkeypatch.setattr(
        side_agent,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "openai",
            "provider_name": "OpenAI",
            "model": "gpt-5",
            "api_key": "sk-test",
            "base_url": "http://127.0.0.1:9999/v1",
        },
    )
    monkeypatch.setattr(orch, "_persist_session", lambda *a, **kw: None)

    def _fake_tool(name, args, **kw):
        seq = int(args.get("seq", 0))
        return {
            "summary": f"步骤 {seq} 完成",
            "result": {"ok": True, "seq": seq, "payload": f"step-{seq}-" + ("x" * 2400)},
            "profiles": [],
            "card": {
                "kind": "scrape",
                "screenshot": "data:image/jpeg;base64," + ("B" * 20000),
                "raw": {"huge": "R" * 20000},
                "rows": [{"i": i} for i in range(60)],
            },
        }

    monkeypatch.setattr(side_agent, "execute_agent_tool", _fake_tool)

    max_wire_msgs = 0
    max_wire_chars = 0
    seen_efforts: list[str] = []
    round_i = 0

    def _120_step_completion(messages, *, model, api_key, cancel_event=None, reasoning_effort="auto"):
        nonlocal round_i, max_wire_msgs, max_wire_chars
        seen_efforts.append(reasoning_effort)
        max_wire_msgs = max(max_wire_msgs, len(messages))
        max_wire_chars = max(max_wire_chars, sum(agent_context._estimate_message_chars(m) for m in messages))
        # Verify strict assistant.tool_calls <-> tool pairing at EVERY round even after rolling compaction
        for idx, msg in enumerate(messages):
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                tc_ids = [tc["id"] for tc in msg["tool_calls"]]
                replies = messages[idx + 1 : idx + 1 + len(tc_ids)]
                assert [r.get("role") for r in replies] == ["tool"] * len(tc_ids)
                assert [r.get("tool_call_id") for r in replies] == tc_ids
        round_i += 1
        if round_i <= 120:
            yield {
                "type": "_assistant_done",
                "message": {
                    "role": "assistant",
                    "content": "",
                    # Simulate heavy encrypted reasoning replay blob that previously caused OOM
                    "_responses": {"source": ("openai", "http://127.0.0.1:9999/v1", "gpt-5"), "output": [{"encrypted": "E" * 16000}]},
                    "tool_calls": [
                        {
                            "id": f"call_step_{round_i}",
                            "type": "function",
                            "function": {"name": "list_profiles", "arguments": json.dumps({"seq": round_i})},
                        }
                    ],
                },
            }
        else:
            yield {
                "type": "_assistant_done",
                "message": {"role": "assistant", "content": "全部 120 步执行完毕。"},
            }

    sess.reasoning_effort = "high"
    with sess.turn_lock:
        events = _parse_sse(
            orch._drive_loop(
                sess,
                mode="auto",
                model="openai::gpt-5",
                api_key="sk-test",
                completion_fn=_120_step_completion,
            )
        )

    starts = [e for e in events if e.get("type") == "step_start"]
    assert len(starts) == 120
    assert starts[0]["round"] == 1 and starts[0]["max_rounds"] == 0
    assert starts[-1]["round"] == 120 and starts[-1]["max_rounds"] == 0
    assert not any(e.get("code") == "MAX_ROUNDS_REACHED" for e in events)
    assert all(eff == "high" for eff in seen_efforts)

    # Rolling compaction guarantees bounded outgoing payload (zero OOM / context overflow)
    assert max_wire_msgs <= 58, f"wire messages grew unbounded: {max_wire_msgs}"
    assert max_wire_chars <= 135_000, f"wire payload grew unbounded: {max_wire_chars}"

    # In-RAM ui_events stay bounded and stripped of heavy screenshots/raw blobs during the turn
    assert len(sess.ui_events) <= 120
    for ev in sess.ui_events:
        card = ev.get("card")
        if isinstance(card, dict):
            assert "screenshot" not in card
            assert "raw" not in card
            assert len(card.get("rows") or []) <= 25

    # Older messages in sess.messages have multi-MB LIVE_FIELDS pruned in RAM
    for old_msg in sess.messages[:-16]:
        for lk in LIVE_FIELDS:
            assert lk not in old_msg


def test_unlimited_rounds_auto_halts_on_identical_no_progress_stall_loop(data_dir, monkeypatch):
    """Even in unlimited mode (0), repeating the exact same succeeding no-progress call auto-halts at repeat #6."""
    db.init_db()
    orch = side_agent.AgentOrchestrator()
    sess = orch.get_or_create_session()
    sess.messages.append({"role": "user", "content": "反复读取同一页"})

    monkeypatch.setattr(
        side_agent,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "deepseek",
            "provider_name": "DeepSeek",
            "model": "deepseek-chat",
            "api_key": "sk-test",
            "base_url": "http://127.0.0.1:9999/v1",
        },
    )
    monkeypatch.setattr(orch, "_persist_session", lambda *a, **kw: None)
    monkeypatch.setattr(
        side_agent,
        "execute_agent_tool",
        lambda name, args, **kw: {"summary": "快照完成", "result": {"url": "https://same.example", "title": "Same"}, "card": None},
    )

    round_i = 0

    def _stuck_completion(messages, *, model, api_key, cancel_event=None):
        nonlocal round_i
        round_i += 1
        yield {
            "type": "_assistant_done",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_stuck_{round_i}",
                        "type": "function",
                        "function": {"name": "snapshot_page", "arguments": '{"profile_id":"pf_1"}'},
                    }
                ],
            },
        }

    with sess.turn_lock:
        events = _parse_sse(
            orch._drive_loop(
                sess,
                mode="auto",
                model="deepseek-chat",
                api_key="sk-test",
                completion_fn=_stuck_completion,
            )
        )

    starts = [e for e in events if e.get("type") == "step_start"]
    assert len(starts) == 6
    text_out = "".join(e.get("delta", "") for e in events if e.get("type") == "text")
    assert "自动中止死循环保护" in text_out


def test_reasoning_effort_wire_mapping_and_http_400_graceful_fallback(data_dir, monkeypatch):
    """Verify reasoning_effort maps cleanly across providers and auto-downgrades/strips on HTTP 400."""
    # 1. OpenAI Responses payload mapping
    target_resp = {"provider": "openai", "protocol": "responses", "base_url": "https://api.openai.com/v1", "model": "gpt-6"}
    p_auto = agent_responses.build_payload(target_resp, [{"role": "user", "content": "hi"}], [], reasoning_effort="auto")
    assert "reasoning" not in p_auto
    p_off = agent_responses.build_payload(target_resp, [{"role": "user", "content": "hi"}], [], reasoning_effort="off")
    assert p_off["reasoning"] == {"effort": "none"}
    p_xh = agent_responses.build_payload(target_resp, [{"role": "user", "content": "hi"}], [], reasoning_effort="xhigh")
    assert p_xh["reasoning"] == {"effort": "xhigh", "summary": "auto"}
    p_hi = agent_responses.build_payload(target_resp, [{"role": "user", "content": "hi"}], [], reasoning_effort="high")
    assert p_hi["reasoning"] == {"effort": "high", "summary": "auto"}

    # 2. Anthropic payload mapping (budget_tokens + bumped max_tokens + disabled)
    anth_auto = agent_stream._build_anthropic_request_payload([{"role": "user", "content": "hi"}], "claude-sonnet-4", reasoning_effort="auto")
    assert "thinking" not in anth_auto
    anth_off = agent_stream._build_anthropic_request_payload([{"role": "user", "content": "hi"}], "claude-sonnet-4", reasoning_effort="off")
    assert anth_off["thinking"] == {"type": "disabled"}
    anth_xh = agent_stream._build_anthropic_request_payload([{"role": "user", "content": "hi"}], "claude-sonnet-4", reasoning_effort="xhigh")
    assert anth_xh["thinking"] == {"type": "enabled", "budget_tokens": 24576}
    assert anth_xh["max_tokens"] >= 24576 + 4096

    # 3. OpenAI-compatible provider mappings (Qwen, Volcengine, Zhipu, DeepSeek, Gemini/OpenAI)
    p_qwen: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_qwen, "high", provider="qwen", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", model="qwen3-235b")
    assert p_qwen == {"enable_thinking": True, "thinking_budget": 12288}
    p_qwen_off: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_qwen_off, "off", provider="qwen", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", model="qwen3-235b")
    assert p_qwen_off == {"enable_thinking": False}

    p_volc: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_volc, "xhigh", provider="volcengine", base_url="https://ark.cn-beijing.volces.com/api/v3", model="doubao-seed-1-6")
    assert p_volc == {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}

    p_ds: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_ds, "medium", provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-chat")
    assert p_ds == {"thinking": {"type": "enabled"}, "reasoning_effort": "medium"}
    p_ds_xh: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_ds_xh, "xhigh", provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-chat")
    assert p_ds_xh == {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}
    p_ds_off: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_ds_off, "off", provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-chat")
    assert p_ds_off == {"thinking": {"type": "disabled"}}
    p_ds_reasoner_off: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_ds_reasoner_off, "off", provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-reasoner")
    assert p_ds_reasoner_off == {}

    p_gem: dict[str, Any] = {}
    agent_stream._apply_openai_reasoning_effort(p_gem, "xhigh", provider="gemini", base_url="https://generativelanguage.googleapis.com/v1beta/openai", model="gemini-2.5-pro")
    assert p_gem == {"reasoning_effort": "xhigh"}

    # 4. End-to-end HTTP 400 downgrade (xhigh -> high) and strip fallback on non-reasoning models
    db.init_db()
    sent_payloads: list[dict[str, Any]] = []

    class _FakeStreamResp:
        def __init__(self, status_code: int, body: str, ctype: str = "application/json"):
            self.status_code = status_code
            self._body = body.encode("utf-8")
            self.headers = {"content-type": ctype}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._body

        def json(self):
            return json.loads(self._body.decode("utf-8"))

        def iter_lines(self):
            return iter(self._body.decode("utf-8").splitlines())

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url, headers=None, json=None):
            sent_payloads.append(dict(json or {}))
            if len(sent_payloads) == 1:
                return _FakeStreamResp(400, '{"error":{"message":"Invalid reasoning_effort: xhigh is not supported"}}')
            if len(sent_payloads) == 2:
                return _FakeStreamResp(400, '{"error":{"message":"Unsupported parameter: reasoning_effort"}}')
            return _FakeStreamResp(
                200,
                '{"choices":[{"message":{"content":"降级成功"},"finish_reason":"stop"}]}',
            )

    monkeypatch.setattr(
        agent_stream,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "openai",
            "provider_name": "OpenAI",
            "protocol": "openai",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o",
            "api_key": "sk-test",
        },
    )
    monkeypatch.setattr(agent_stream, "get_active_agent_tools", lambda: [])
    monkeypatch.setattr(httpx, "Client", _FakeClient)

    import threading

    evs = list(
        agent_stream.stream_deepseek_completion(
            [{"role": "user", "content": "hi"}],
            model="openai::gpt-4o",
            api_key="sk-test",
            cancel_event=threading.Event(),
            reasoning_effort="xhigh",
        )
    )
    assert len(sent_payloads) == 3
    assert sent_payloads[0].get("reasoning_effort") == "xhigh"
    assert sent_payloads[1].get("reasoning_effort") == "high"
    assert "reasoning_effort" not in sent_payloads[2]
    assert any(e.get("type") == "text" and "降级成功" in e.get("delta", "") for e in evs)


def test_agent_chat_accepts_and_validates_per_turn_max_tool_rounds_and_reasoning_effort(data_dir, monkeypatch):
    db.init_db()
    captured: dict[str, Any] = {}

    def _fake_stream_user_turn(self, **kwargs):
        captured.update(kwargs)
        yield 'data: {"type":"done","session_id":"s1","awaiting_confirm":false}\n\n'

    monkeypatch.setattr(side_agent.AgentOrchestrator, "stream_user_turn", _fake_stream_user_turn)

    with TestClient(main.app) as client:
        r_bad = client.post(
            "/api/v1/agent/chat",
            headers=_auth_headers(),
            json={"message": "hello", "max_tool_rounds": 501},
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["error"]["code"] == "INVALID_MAX_TOOL_ROUNDS"

        r_bad_eff = client.post(
            "/api/v1/agent/chat",
            headers=_auth_headers(),
            json={"message": "hello", "reasoning_effort": "invalid_effort"},
        )
        assert r_bad_eff.status_code == 422
        assert r_bad_eff.json()["error"]["code"] == "INVALID_REASONING_EFFORT"

        r_ok = client.post(
            "/api/v1/agent/chat",
            headers=_auth_headers(),
            json={"message": "hello", "max_tool_rounds": 0, "reasoning_effort": "high"},
        )
        assert r_ok.status_code == 200
        assert captured.get("max_tool_rounds") == 0
        assert captured.get("reasoning_effort") == "high"


def test_frontend_unlimited_rounds_settings_and_reasoning_slider_contracts():
    dock_html = (ROOT / "web/partials/agent-dock.html").read_text("utf-8")
    settings_html = (ROOT / "web/partials/pages/settings.html").read_text("utf-8")
    state_js = (ROOT / "web/js/agent-state.js").read_text("utf-8")
    history_js = (ROOT / "web/js/agent-history.js").read_text("utf-8")
    settings_js = (ROOT / "web/js/settings.js").read_text("utf-8")
    agent_js = (ROOT / "web/js/agent.js").read_text("utf-8")
    agent_css = (ROOT / "web/styles/agent.css").read_text("utf-8")

    # Max tool rounds moved out of composer bar into Settings (default 0 = unlimited)
    assert 'id="agentRoundsBtn"' not in dock_html
    assert 'id="agentReasoningBtn"' in dock_html
    assert 'data-cpop="reasoning"' in dock_html
    assert 'id="sAgentRoundsChips"' in settings_html
    assert 'data-ai-rounds="0"' in settings_html
    assert 'id="sAgentMaxRoundsInput"' in settings_html
    assert 'id="sAgentMaxRoundsApply"' in settings_html
    assert 'id="sAgentReasoningChips"' in settings_html
    assert "MAX_ROUNDS_REACHED" in state_js
    assert "saveAgentMaxToolRounds" in state_js
    assert "saveAgentReasoningEffort" in state_js
    assert "buildReasoningSliderHtml" in history_js
    assert "agentRsRange" in history_js
    assert "data-rs-reset" in history_js
    assert "#sAgentRoundsChips" in settings_js
    assert "#sAgentReasoningChips" in settings_js
    assert "max_tool_rounds: agentState.maxToolRounds" in agent_js
    assert "reasoning_effort: agentState.reasoningEffort" in agent_js
    assert "sealReasoningTimer({ collapse: true, reset: true })" in agent_js
    assert ".ag-rs-rail" in agent_css
    assert ".ag-rs-thumb" in agent_css


def test_responses_summary_unverified_org_and_deepseek_combo_http_400_fallbacks(data_dir, monkeypatch):
    """Verify staged 400 fallback preserves reasoning.effort when summary is rejected and keeps DeepSeek thinking when reasoning_effort is rejected."""
    import threading
    from moltskin.services.core.agent_tool_context import chat_messages

    db.init_db()

    class _FakeStreamResp:
        def __init__(self, status_code: int, body: str, ctype: str = "application/json", url: str = "https://api.openai.com/v1/responses"):
            self.status_code = status_code
            self._body = body.encode("utf-8")
            self.headers = {"content-type": ctype}
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._body

        def json(self):
            return json.loads(self._body.decode("utf-8"))

        def iter_lines(self):
            return iter(self._body.decode("utf-8").splitlines())

    # 1. OpenAI Responses: unverified org rejects reasoning.summary -> strips ONLY summary, keeps effort="xhigh"!
    resp_payloads: list[dict[str, Any]] = []

    class _FakeResponsesClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url, headers=None, json=None):
            resp_payloads.append(dict(json or {}))
            if len(resp_payloads) == 1:
                return _FakeStreamResp(
                    400,
                    '{"error":{"message":"Invalid reasoning.effort: xhigh is not supported"}}',
                    url=url,
                )
            if len(resp_payloads) == 2:
                return _FakeStreamResp(
                    400,
                    '{"error":{"message":"Your organization must be verified to generate reasoning summaries."}}',
                    url=url,
                )
            return _FakeStreamResp(
                200,
                '{"status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"摘要降级后成功"}]}]}',
                url=url,
            )

    monkeypatch.setattr(
        agent_stream,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "openai",
            "provider_name": "OpenAI",
            "protocol": "responses",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-6.3-astra",
            "api_key": "sk-test",
        },
    )
    monkeypatch.setattr(agent_stream, "get_active_agent_tools", lambda: [])
    monkeypatch.setattr(httpx, "Client", _FakeResponsesClient)

    evs = list(
        agent_stream.stream_deepseek_completion(
            [{"role": "user", "content": "hi"}],
            model="openai::gpt-6.3-astra",
            api_key="sk-test",
            cancel_event=threading.Event(),
            reasoning_effort="xhigh",
        )
    )
    assert len(resp_payloads) == 3
    assert resp_payloads[0]["reasoning"] == {"effort": "xhigh", "summary": "auto"}
    assert resp_payloads[1]["reasoning"] == {"effort": "high", "summary": "auto"}
    assert resp_payloads[2]["reasoning"] == {"effort": "high"}
    assert any(e.get("type") == "text" and "摘要降级后成功" in e.get("delta", "") for e in evs)

    # 2. DeepSeek: combo thinking + reasoning_effort -> if upstream rejects reasoning_effort, keep thinking: enabled!
    ds_payloads: list[dict[str, Any]] = []

    class _FakeDeepSeekClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url, headers=None, json=None):
            ds_payloads.append(dict(json or {}))
            if len(ds_payloads) == 1:
                return _FakeStreamResp(
                    400,
                    '{"error":{"message":"Unknown parameter: reasoning_effort"}}',
                    url=url,
                )
            return _FakeStreamResp(
                200,
                '{"choices":[{"message":{"reasoning_content":"先分析再作答","content":"深度思考完成"},"finish_reason":"stop"}]}',
                url=url,
            )

    monkeypatch.setattr(
        agent_stream,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "deepseek",
            "provider_name": "DeepSeek",
            "protocol": "openai",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "api_key": "sk-test",
        },
    )
    monkeypatch.setattr(httpx, "Client", _FakeDeepSeekClient)

    ds_evs = list(
        agent_stream.stream_deepseek_completion(
            [{"role": "user", "content": "hi"}],
            model="deepseek::deepseek-chat",
            api_key="sk-test",
            cancel_event=threading.Event(),
            reasoning_effort="high",
        )
    )
    assert len(ds_payloads) == 2
    assert ds_payloads[0]["thinking"] == {"type": "enabled"}
    assert ds_payloads[0]["reasoning_effort"] == "high"
    assert ds_payloads[1]["thinking"] == {"type": "enabled"}
    assert "reasoning_effort" not in ds_payloads[1]
    assert any(e.get("type") == "reasoning" and "先分析再作答" in e.get("delta", "") for e in ds_evs)
    assert any(e.get("type") == "text" and "深度思考完成" in e.get("delta", "") for e in ds_evs)

    # 3. Reloaded DeepSeek tool-call history gets reasoning_content="" when thinking_enabled=True
    reloaded_history = [
        {"role": "user", "content": "查一下"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_profiles", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "[]"},
    ]
    ds_target = {"provider": "deepseek", "base_url": "https://api.deepseek.com", "model": "deepseek-chat"}
    wire_off = chat_messages(reloaded_history, ds_target, thinking_enabled=False)
    assert "reasoning_content" not in wire_off[1]
    wire_on = chat_messages(reloaded_history, ds_target, thinking_enabled=True)
    assert wire_on[1]["reasoning_content"] == ""

    # 4. OpenRouter reasoning_details streams text/summary without leaking encrypted payloads
    assert agent_stream._extract_reasoning_delta(
        {
            "reasoning_details": [
                {"type": "reasoning.encrypted", "data": "secret-opaque"},
                {"type": "reasoning.summary", "summary": "步骤一"},
                {"type": "reasoning.text", "text": "：检查参数"},
            ]
        }
    ) == "步骤一：检查参数"

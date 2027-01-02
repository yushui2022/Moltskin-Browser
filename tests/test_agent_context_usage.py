"""Regression tests for Issue #469: Side Agent context usage accounting, SSE telemetry, and manual compaction."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from moltskin.services.core import agent, agent_context, db, security
from moltskin.services.core.main import app


def test_model_context_window_lookup():
    assert agent_context.resolve_model_context_window("deepseek", "deepseek-chat") == 128_000
    assert agent_context.resolve_model_context_window("anthropic", "claude-sonnet-4-20250514") == 200_000
    assert agent_context.resolve_model_context_window("openai", "gpt-4.1") == 1_000_000
    assert agent_context.resolve_model_context_window("openai", "gpt-5.2") == 400_000
    assert agent_context.resolve_model_context_window("gemini", "gemini-2.5-flash") == 1_000_000
    assert agent_context.resolve_model_context_window("custom", "unknown-local") == 128_000


def test_context_usage_snapshot_categories_calibration_and_cache_rate():
    scoped = [
        {"role": "system", "content": "S" * 3000 + "M" * 1500},
        {"role": "user", "content": "打开 1 号窗口并截图"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "snapshot_page", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"url": "https://example.com", "text": "X" * 6000})},
        {"role": "user", "content": [{"type": "text", "text": "看图"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
    ]
    tools = [{"type": "function", "function": {"name": f"t_{i}", "description": "desc " * 20}} for i in range(10)]

    snap = agent_context.compute_context_usage_snapshot(
        scoped,
        tools=tools,
        provider="deepseek",
        model="deepseek-chat",
        provider_usage={"input_tokens": 12000, "output_tokens": 300, "cache_read_tokens": 9600, "cache_write_tokens": 0},
        compaction_meta={"system_base_chars": 3000, "memory_chars": 1500, "folded_tool_outputs": 2, "rolled_up_groups": 0, "auto_compacted": True},
        manual_compact_count=1,
        last_compact_saved_tokens=4500,
    )
    assert snap["used_tokens"] == 12000
    assert snap["max_tokens"] == 128_000
    assert snap["source"] == "provider"
    assert snap["cache_read_tokens"] == 9600
    assert snap["cache_hit_rate"] == 0.8
    assert snap["compaction"]["auto_compacted"] is True
    assert snap["compaction"]["folded_tool_outputs"] == 2
    assert snap["compaction"]["manual_compact_count"] == 1

    keys = {s["key"] for s in snap["sections"]}
    assert {"system_prompt", "tools", "memory_skills", "tool_results", "conversation", "attachments"}.issubset(keys)
    assert sum(s["tokens"] for s in snap["sections"]) == 12000
    assert sum(s["percent"] for s in snap["sections"]) == 100


def test_stream_emits_context_usage_sse_and_api_context_and_manual_compact(data_dir, monkeypatch):
    db.init_db()
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)
    agent.update_agent_config({"provider": "deepseek", "model": "deepseek-chat", "api_key": "sk-test"})

    orch = agent.AgentOrchestrator()
    # Turn 1 emits _assistant_done with real provider usage + cache hits -> SSE must emit context_usage.
    evts = [
        json.loads(frame.removeprefix("data:"))
        for frame in orch.stream_user_turn(
            session_id="sess_ctx_469",
            user_message="帮我检查几个窗口状态",
            completion_fn=lambda *a, **kw: iter([
                {"type": "text", "delta": "已完成检查。"},
                {
                    "type": "_assistant_done",
                    "message": {"role": "assistant", "content": "已完成检查。"},
                    "usage": {"input_tokens": 18500, "output_tokens": 42, "cache_read_tokens": 14800, "cache_write_tokens": 0},
                },
            ]),
        )
        if frame.startswith("data:")
    ]
    ctx_evs = [e for e in evts if e.get("type") == "context_usage"]
    assert len(ctx_evs) == 1
    ctx = ctx_evs[0]["context_usage"]
    assert ctx["used_tokens"] == 18500
    assert ctx["max_tokens"] == 128_000
    assert ctx["cache_read_tokens"] == 14800
    assert ctx["cache_hit_rate"] == 0.8

    # Seed extra older turns with bulky tool outputs so manual compaction frees substantial tokens.
    sess = orch.get_or_create_session("sess_ctx_469")
    for idx in range(5):
        cid = f"call_bulk_{idx}"
        sess.messages.append({"role": "user", "content": f"第 {idx} 步巡检页面内容"})
        sess.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "type": "function", "function": {"name": "snapshot_page", "arguments": "{}"}}]})
        sess.messages.append({"role": "tool", "tool_call_id": cid, "content": json.dumps({"url": f"https://site-{idx}.test", "text": "B" * 3500})})
        sess.messages.append({"role": "assistant", "content": f"已完成第 {idx} 步巡检。"})

    res = orch.compact_session("sess_ctx_469", instructions="保留第 4 步状态", use_llm=False)
    assert res["compacted"] is True
    assert res["saved_tokens"] > 1000
    assert res["after_tokens"] < res["before_tokens"]
    assert res["context_usage"]["compaction"]["manual_compact_count"] == 1
    assert any("保留第 4 步状态" in str(m.get("content") or "") for m in sess.messages)

    # HTTP routes /api/v1/agent/context and /api/v1/agent/compact
    monkeypatch.setattr(agent, "orchestrator", orch)
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer " + security.get_token()}
        r_ctx = client.get("/api/v1/agent/context", params={"session_id": "sess_ctx_469", "model": "deepseek::deepseek-chat"}, headers=headers)
        assert r_ctx.status_code == 200
        data = r_ctx.json()["data"]
        assert data["max_tokens"] == 128_000
        assert data["used_tokens"] > 0
        assert sum(s["percent"] for s in data["sections"]) == 100

        # Busy session returns 409 SESSION_BUSY on /api/v1/agent/compact
        sess.turn_lock.acquire()
        try:
            r_busy = client.post("/api/v1/agent/compact", json={"session_id": "sess_ctx_469"}, headers=headers)
            assert r_busy.status_code == 409
            body = r_busy.json()
            assert (body.get("error") or body.get("detail"))["code"] == "SESSION_BUSY"
        finally:
            sess.turn_lock.release()

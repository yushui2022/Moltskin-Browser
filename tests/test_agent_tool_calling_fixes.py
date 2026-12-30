"""Regression tests for Issue #299 Side Agent chat tool-calling reliability fixes."""

from __future__ import annotations

from functools import partial
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from moltskin.services.core import agent, agent_mcp, db
from moltskin.services.core.agent_tool_context import chat_messages
from moltskin.services.core.agent_tools_schema import AGENT_TOOLS

pytestmark = pytest.mark.usefixtures("data_dir")


def _sse(*events):
    data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=data)


def _chunk(**delta):
    return {"choices": [{"index": 0, "delta": delta}]}


def _parse_sse(chunks) -> list[dict]:
    out = []
    for raw in chunks:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        for block in text.split("\n\n"):
            line = block.strip()
            if line.startswith("data:"):
                out.append(json.loads(line[5:].strip()))
    return out


def test_parallel_tool_calls_with_colliding_zero_index_keep_separate_slots_and_signatures(monkeypatch):
    db.init_db()
    model = "gemini-3-pro-preview"
    agent.update_agent_config({"provider": "gemini", "model": model, "api_key": "local"})

    # Gemini OpenAI-compat / Ollama / relays frequently emit parallel calls all with index=0.
    first = _sse(
        _chunk(
            tool_calls=[
                {
                    "index": 0,
                    "id": "call_a",
                    "extra_content": {"google": {"thought_signature": "sig-a"}},
                    "function": {"name": "snapshot_page", "arguments": '{"profile_id":"p1"}'},
                }
            ]
        ),
        _chunk(
            tool_calls=[
                {
                    "index": 0,
                    "id": "call_b",
                    "extra_content": {"google": {"thought_signature": "sig-b"}},
                    "function": {"name": "snapshot_page", "arguments": '{"profile_id":'},
                }
            ]
        ),
        _chunk(
            tool_calls=[
                {
                    "index": 0,
                    "function": {"arguments": '"p2"}'},
                }
            ]
        ),
    )
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(lambda req: first)))
    events = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "compare both"}],
            model=f"gemini::{model}",
            api_key="",
            cancel_event=threading.Event(),
        )
    )
    msg = events[-1]["message"]
    assert [c["id"] for c in msg["tool_calls"]] == ["call_a", "call_b"]
    assert [c["function"]["name"] for c in msg["tool_calls"]] == ["snapshot_page", "snapshot_page"]
    assert [json.loads(c["function"]["arguments"]) for c in msg["tool_calls"]] == [
        {"profile_id": "p1"},
        {"profile_id": "p2"},
    ]

    target = {"provider": "gemini", "base_url": agent.AGENT_PROVIDERS["gemini"]["default_base_url"], "model": model}
    wired = chat_messages([msg], target)[0]["tool_calls"]
    assert wired[0]["extra_content"] == {"google": {"thought_signature": "sig-a"}}
    assert wired[1]["extra_content"] == {"google": {"thought_signature": "sig-b"}}


def test_repeated_tool_name_and_missing_index_continuation_and_duplicate_json_dedup(monkeypatch):
    db.init_db()
    agent.update_agent_config({"provider": "qwen", "model": "qwen-plus", "api_key": "local"})

    # 1. Split name ("list_" + "profiles") followed by repeated full name ("list_profiles")
    #    and duplicated complete "{}" JSON echo.
    # 2. Second call without index, followed by continuation chunk with neither index nor id.
    stream = _sse(
        _chunk(tool_calls=[{"id": "call_1", "function": {"name": "list_", "arguments": ""}}]),
        _chunk(tool_calls=[{"id": "call_1", "function": {"name": "profiles", "arguments": "{}"}}]),
        _chunk(tool_calls=[{"id": "call_1", "function": {"name": "list_profiles", "arguments": "{}"}}]),
        _chunk(tool_calls=[{"id": "call_2", "function": {"name": "navigate_page", "arguments": '{"profile_id":"p1",'}}]),
        _chunk(tool_calls=[{"function": {"name": "navigate_page", "arguments": '"url":"https://example.com"}'}}]),
    )
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(lambda req: stream)))
    events = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "go"}],
            model="qwen::qwen-plus",
            api_key="",
            cancel_event=threading.Event(),
        )
    )
    tcs = events[-1]["message"]["tool_calls"]
    assert [c["id"] for c in tcs] == ["call_1", "call_2"]
    assert [c["function"]["name"] for c in tcs] == ["list_profiles", "navigate_page"]
    assert json.loads(tcs[0]["function"]["arguments"]) == {}
    assert json.loads(tcs[1]["function"]["arguments"]) == {"profile_id": "p1", "url": "https://example.com"}


@pytest.mark.parametrize(
    "provider,model,delta_key",
    [
        ("openrouter", "deepseek/deepseek-reasoner", "reasoning"),
        ("moonshot", "kimi-k2.5", "thinking"),
        ("deepseek", "deepseek-reasoner", ""),  # empty reasoning on a tool turn still needs field
    ],
)
def test_reasoning_models_preserve_reasoning_content_from_relay_fields_and_empty_turns(
    monkeypatch, provider, model, delta_key
):
    db.init_db()
    agent.update_agent_config({"provider": provider, "model": model, "api_key": "local"})
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)

    chunks = []
    if delta_key:
        chunks.append(_chunk(**{delta_key: "plan step"}))
    chunks.append(
        _chunk(
            tool_calls=[
                {"index": 0, "id": "call_r1", "type": "function", "function": {"name": "load_skill", "arguments": '{"name":"base-env"}'}}
            ]
        )
    )
    requests = []
    replies = iter([_sse(*chunks), _sse(_chunk(content="ok"))])

    def serve(req):
        requests.append(json.loads(req.content))
        return next(replies)

    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(serve)))
    orch = agent.AgentOrchestrator()
    frames = list(orch.stream_user_turn(user_message="run skill", model=f"{provider}::{model}"))
    events = _parse_sse(frames)
    assert not [ev for ev in events if ev["type"] == "error"]
    assert len(requests) == 2
    assistant_sent = requests[1]["messages"][-2]
    assert assistant_sent["role"] == "assistant"
    assert "reasoning_content" in assistant_sent
    assert assistant_sent["reasoning_content"] == ("plan step" if delta_key else "")


def test_anthropic_seeded_input_and_empty_text_block_replay(monkeypatch):
    db.init_db()
    agent.update_agent_config({"provider": "anthropic", "model": "claude-sonnet-4-20250514", "api_key": "local"})
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)

    # Relay emits thinking block, empty text block (never receives text_delta),
    # and tool_use seeded with input in start AND streamed again via input_json_delta.
    first = _sse(
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-1"}},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "load_skill", "input": {"name": "base-env"}},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"name":"base-env"}'},
        },
        {"type": "message_stop"},
    )
    second = httpx.Response(200, json={"content": [{"type": "text", "text": "done"}]})
    requests = []
    replies = iter([first, second])

    def serve(req):
        requests.append(json.loads(req.content))
        return next(replies)

    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(serve)))
    orch = agent.AgentOrchestrator()
    frames = list(orch.stream_user_turn(user_message="run skill", model="anthropic::claude-sonnet-4-20250514"))
    events = _parse_sse(frames)
    assert not [ev for ev in events if ev["type"] == "error"]
    assert [(ev["tool"], ev["ok"]) for ev in events if ev["type"] == "step_done"] == [("load_skill", True)]

    replayed_blocks = requests[1]["messages"][-2]["content"]
    # Empty text block must be stripped so Anthropic does not return HTTP 400.
    assert [b["type"] for b in replayed_blocks] == ["thinking", "tool_use"]
    assert replayed_blocks[1]["input"] == {"name": "base-env"}


def test_export_data_table_schema_declares_additional_properties():
    tool = next(t for t in AGENT_TOOLS if t["function"]["name"] == "export_data_table")
    item_schema = tool["function"]["parameters"]["properties"]["rows"]["items"]
    assert item_schema["type"] == "object"
    assert item_schema.get("additionalProperties") is True


def test_batch_account_approval_executes_parallel_mcp_calls_without_reprompt(monkeypatch):
    db.init_db()
    db.set_setting("agent_mcp_servers", [{"name": "srv", "type": "http", "url": "https://h/mcp"}])
    agent_mcp.clear_schema_cache()

    called = []

    def fake_run(server, factory, timeout=agent_mcp._CALL_TIMEOUT_S):
        class _Sess:
            async def call_tool(self, name, arguments):
                called.append((name, arguments))
                return SimpleNamespace(
                    content=[SimpleNamespace(type="text", text=f"ok:{name}")],
                    is_error=False,
                    structured_content=None,
                )

        import asyncio

        return asyncio.run(factory(_Sess()))

    monkeypatch.setattr(agent_mcp, "_run_async", fake_run)
    monkeypatch.setattr(
        agent,
        "resolve_model_target",
        lambda model, fallback_api_key="": {
            "provider": "deepseek",
            "provider_name": "DeepSeek",
            "model": "deepseek-chat",
            "api_key": "sk-test",
            "base_url": "http://127.0.0.1:9999/v1",
        },
    )

    orch = agent.AgentOrchestrator()
    monkeypatch.setattr(orch, "_persist_session", lambda *a, **kw: None)
    round_i = 0

    def fake_completion(messages, *, model, api_key, cancel_event=None):
        nonlocal round_i
        round_i += 1
        if round_i == 1:
            yield {
                "type": "_assistant_done",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "mcp__srv__a", "arguments": "{}"}},
                        {"id": "c2", "type": "function", "function": {"name": "mcp__srv__b", "arguments": "{}"}},
                    ],
                },
            }
        else:
            yield {"type": "text", "delta": "all done"}
            yield {"type": "_assistant_done", "message": {"role": "assistant", "content": "all done"}}

    first_events = _parse_sse(
        orch.stream_user_turn(user_message="run two mcp tools", mode="confirm_account", completion_fn=fake_completion)
    )
    cfm = next(e for e in first_events if e.get("type") == "confirm_required")
    assert len(cfm["actions"]) == 2
    sid = first_events[0]["session_id"]

    resumed_events = _parse_sse(
        orch.stream_confirmation(
            session_id=sid,
            confirm_id=cfm["confirm_id"],
            approved=True,
            completion_fn=fake_completion,
        )
    )
    # Approving the batch card must execute BOTH previewed account-level MCP calls without re-prompting.
    assert not [e for e in resumed_events if e.get("type") == "confirm_required"]
    dones = [e for e in resumed_events if e.get("type") == "step_done"]
    assert [(d["tool"], d["ok"]) for d in dones] == [("mcp__srv__a", True), ("mcp__srv__b", True)]
    assert [name for name, _ in called] == ["a", "b"]

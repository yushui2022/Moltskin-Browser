"""Drive a real load_skill round through each built-in provider adapter, with offline HTTP fixtures."""

from functools import partial
import json
import threading

import httpx
import pytest

from moltskin.services.core import agent, agent_stream, db
from moltskin.services.core.agent_tool_context import chat_messages


def _sse(*events):
    data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=data)


def _call():
    return {"type": "function", "id": "call_s", "function": {"name": "load_skill", "arguments": '{"name":"base-env"}'}}


def _chunk(**delta):
    return {"choices": [{"index": 0, "delta": delta}]}


def _skill_turn(data_dir, monkeypatch, provider, model, first, last):
    db.init_db()
    agent.update_agent_config({"provider": provider, "model": model, "api_key": "local"})
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)
    requests = []
    responses = iter([first, last, _sse(_chunk(content="ok"))])

    def serve(req):
        requests.append((req.url, json.loads(req.content)))
        return next(responses)

    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(serve)))
    runner = agent.AgentOrchestrator()
    frames = list(runner.stream_user_turn(user_message="读取 base-env", model=f"{provider}::{model}"))
    events = [json.loads(frame.removeprefix("data:")) for frame in frames]
    assert not [ev for ev in events if ev["type"] == "error"]
    assert [(ev["tool"], ev["ok"]) for ev in events if ev["type"] == "step_done"] == [("load_skill", True)]
    assert events[-1] == {"type": "done", "awaiting_confirm": False}
    assert "".join(ev["delta"] for ev in events if ev["type"] == "text") == "skill ok"
    assert len(requests) == 2 and requests[0][0] == requests[1][0]
    assert requests[0][0].host == httpx.URL(agent.AGENT_PROVIDERS[provider]["default_base_url"]).host
    assert all(body["model"] == model and body["stream"] for _, body in requests)
    with db.session() as conn:
        stored = conn.execute("SELECT messages_json FROM agent_threads").fetchone()[0]
    assert "opaque-" not in stored and "opaque-" not in "".join(frames)
    return requests, runner, events[0]["session_id"]


def _check_skill(raw):
    result = json.loads(raw)
    assert result["found"] and result["name"] == "base-env"
    assert "list_profiles" in result["tools"] and result["playbook"]


@pytest.mark.parametrize(
    "provider,model,fields,extra",
    [
        ("deepseek", "deepseek-v4-pro", {"reasoning_content": "step"}, {}),
        ("qwen", "qwen-plus", {"reasoning_content": "step"}, {}),
        ("moonshot", "kimi-k3.1-pro", {"reasoning_content": "step"}, {}),
        ("volcengine", "doubao-seed-2-0-pro", {"reasoning_content": "summary", "encrypted_content": "opaque-seed"}, {}),
        ("gemini", "gemini-3-pro-preview", {}, {"google": {"thought_signature": "opaque-gemini"}}),
        (
            "openrouter",
            "google/gemini-3-pro",
            {
                "reasoning_details": [
                    {"type": "reasoning.encrypted", "data": "opaque-router", "index": 0},
                ]
            },
            {},
        ),
        ("openai", "gpt-4.1", {}, {}),
        ("custom", "custom-chat", {}, {}),
    ],
)
def test_chat_skill_round_keeps_provider_fields(data_dir, monkeypatch, provider, model, fields, extra):
    call = _call()
    if extra:
        call["extra_content"] = extra
    first = _sse(_chunk(**fields), _chunk(tool_calls=[{**call, "index": 0}]))
    requests, runner, session_id = _skill_turn(
        data_dir, monkeypatch, provider, model, first, _sse(_chunk(content="skill ok"))
    )
    (url, before), (_, after) = requests
    assert url.path.endswith("/chat/completions")
    assert any(t["function"]["name"] == "load_skill" for t in before["tools"])
    assistant, result = after["messages"][-2:]
    assert assistant["tool_calls"] == [call]
    for key, value in fields.items():
        assert assistant.get(key) == value
    if provider == "moonshot":
        assert "temperature" not in before
    assert result["role"] == "tool" and result["tool_call_id"] == call["id"]
    _check_skill(result["content"])
    history = runner.get_or_create_session(session_id).messages
    target = {"provider": provider, "model": model, "base_url": agent.AGENT_PROVIDERS[provider]["default_base_url"]}
    for switch in ({"base_url": "https://other.example/v1"}, {"model": "another"}, {"provider": "another"}):
        other = chat_messages(history, {**target, **switch})
        assert other[-3] == {"role": "assistant", "content": "", "tool_calls": [_call()]}


def test_deepseek_replays_all_returned_fields_across_live_turns(data_dir, monkeypatch):
    model = "deepseek-v4-pro"
    first = _sse(_chunk(reasoning_content="ab"), _chunk(reasoning_content="cd"), _chunk(tool_calls=[_call()]))
    last = _sse(_chunk(reasoning_content="ef"), _chunk(content="skill ok"))
    requests, runner, sid = _skill_turn(data_dir, monkeypatch, "deepseek", model, first, last)
    list(runner.stream_user_turn(session_id=sid, user_message="继续", model=f"deepseek::{model}"))
    assert len(requests) == 3
    history = requests[-1][1]["messages"]
    assert [m["reasoning_content"] for m in history if m["role"] == "assistant"] == ["abcd", "ef"]


def test_router_combines_fragments_by_index(data_dir, monkeypatch):
    first = _sse(
        _chunk(reasoning_details=[{"type": "reasoning.encrypted", "index": 0, "data": "opaque-"}]),
        _chunk(
            reasoning_details=[{"index": 0, "data": "data"}, {"index": 1, "type": "reasoning.summary", "summary": "s"}]
        ),
        _chunk(tool_calls=[_call()]),
    )
    requests, _, _ = _skill_turn(
        data_dir, monkeypatch, "openrouter", "google/gemini-3-pro", first, _sse(_chunk(content="skill ok"))
    )
    assert requests[-1][1]["messages"][-2]["reasoning_details"] == [
        {"type": "reasoning.encrypted", "index": 0, "data": "opaque-data"},
        {"type": "reasoning.summary", "index": 1, "summary": "s"},
    ]


def test_gemini_signature_follows_only_the_signed_call_in_a_parallel_batch(data_dir, monkeypatch):
    db.init_db()
    model = "gemini-3-pro-preview"
    agent.update_agent_config({"provider": "gemini", "model": model, "api_key": "local"})
    signed = {**_call(), "extra_content": {"google": {"thought_signature": "opaque-gemini"}}}
    other = {**_call(), "id": "call_other"}
    first = _sse(
        _chunk(tool_calls=[{**other, "index": 1}]),
        _chunk(tool_calls=[{"index": 0, "id": signed["id"], "extra_content": signed["extra_content"]}]),
        _chunk(tool_calls=[{"index": 0, "function": signed["function"]}]),
    )
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(lambda req: first)))
    events = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "test"}], model=f"gemini::{model}", api_key="", cancel_event=threading.Event()
        )
    )
    target = {"provider": "gemini", "base_url": agent.AGENT_PROVIDERS["gemini"]["default_base_url"], "model": model}
    message = events[-1]["message"]
    assert chat_messages([message], target)[0]["tool_calls"] == [signed, other]
    assert chat_messages([message], {**target, "model": "other"})[0]["tool_calls"] == [_call(), other]


def test_responses_skill_round(data_dir, monkeypatch):
    def response(item):
        return _sse({"type": "response.completed", "response": {"status": "completed", "output": [item]}})

    call = {"type": "function_call", "call_id": "call_s", "id": "fc_1", **_call()["function"]}
    done = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "skill ok"}]}
    requests, _, _ = _skill_turn(data_dir, monkeypatch, "openai", "gpt-6.3-astra", response(call), response(done))
    (url, before), (_, after) = requests
    assert url.path == "/v1/responses"
    assert any(t["name"] == "load_skill" for t in before["tools"])
    assert after["input"][-2] == call
    result = after["input"][-1]
    assert result["type"] == "function_call_output" and result["call_id"] == "call_s"
    _check_skill(result["output"])


def test_claude_skill_round(data_dir, monkeypatch):
    call = {"type": "tool_use", "id": "toolu_s", "name": "load_skill", "input": {"name": "base-env"}}
    first = _sse(
        {"type": "content_block_start", "index": 0, "content_block": {**call, "input": {}}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"name":"base-env"}'},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_stop"},
    )
    last = httpx.Response(200, json={"content": [{"type": "text", "text": "skill ok"}]})
    requests, _, _ = _skill_turn(data_dir, monkeypatch, "anthropic", "claude-sonnet-4-20250514", first, last)
    (url, before), (_, after) = requests
    assert url.path == "/v1/messages"
    assert any(t["name"] == "load_skill" and "input_schema" in t for t in before["tools"])
    assistant, result = after["messages"][-2:]
    assert assistant["content"] == [call]
    block = result["content"][0]
    assert result["role"] == "user" and block["type"] == "tool_result" and block["tool_use_id"] == "toolu_s"
    _check_skill(block["content"])


@pytest.mark.parametrize("stream", [True, False])
def test_claude_preserves_signed_blocks_with_their_tool_use(data_dir, monkeypatch, stream):
    thinking = {"type": "thinking", "thinking": "", "signature": "opaque-signature"}
    redacted = {"type": "redacted_thinking", "data": "opaque-block"}
    call = {"type": "tool_use", "id": "toolu_s", "name": "load_skill", "input": {"name": "base-env"}}
    original = [thinking, redacted, call]
    if stream:
        first = _sse(
            {"type": "content_block_start", "index": 0, "content_block": {**thinking, "signature": ""}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "opaque-signature"},
            },
            {"type": "content_block_start", "index": 1, "content_block": redacted},
            {"type": "content_block_start", "index": 2, "content_block": {**call, "input": {}}},
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '{"name":"base-env"}'},
            },
            {"type": "message_stop"},
        )
    else:
        first = httpx.Response(200, json={"content": original})
    last = httpx.Response(200, json={"content": [{"type": "text", "text": "skill ok"}]})
    requests, runner, sid = _skill_turn(data_dir, monkeypatch, "anthropic", "claude-sonnet-4-20250514", first, last)
    assert requests[-1][1]["messages"][-2]["content"] == original
    history = runner.get_or_create_session(sid).messages
    other = chat_messages(
        history, {"provider": "custom", "model": "claude-sonnet-4-20250514", "base_url": "https://other.example/v1"}
    )
    assert "opaque-" not in json.dumps(other)
    switched = agent_stream._build_anthropic_request_payload(
        history,
        "claude-sonnet-4-20250514",
        source=("anthropic", "https://other.example/v1", "claude-sonnet-4-20250514"),
    )
    assert "opaque-" not in json.dumps(switched)

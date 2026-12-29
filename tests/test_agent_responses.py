"""Side Agent tool turns with OpenAI's Responses API."""

import json
import threading

import httpx
import pytest

from moltskin.services.core import agent, agent_stream, db


MODEL = "gpt-6.3-astra"
CONFLICT = (
    "On this model, function tools conflict with the default 'reasoning_effort' in Chat Completions. "
    "For reasoning across tool turns, check whether /v1/responses supports your model and settings."
)


def _sse(*events):
    data = "".join(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n" for ev in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=data)


def _completed(*items):
    return {
        "type": "response.completed",
        "response": {
            "status": "completed",
            "output": list(items),
            "usage": {"input_tokens": 100, "output_tokens": 15},
        },
    }


def _message(text, phase="final_answer"):
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "phase": phase,
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _call(call_id="call_one"):
    return {
        "type": "function_call",
        "id": "fc_" + call_id,
        "call_id": call_id,
        "name": "list_profiles",
        "arguments": '{"query":"test"}',
    }


@pytest.fixture
def endpoint(data_dir, monkeypatch):
    db.init_db()
    agent.update_agent_config({"provider": "openai", "model": MODEL, "api_key": "local"})
    monkeypatch.setattr(agent, "_TRANSIENT_RETRY_DELAYS", ())
    monkeypatch.setattr(agent, "maybe_schedule_post_turn_sop_distill", lambda *a, **kw: None)
    original = httpx.Client
    requests = []
    replies = []

    def handle(request):
        body = json.loads(request.content)
        requests.append((str(request.url), body))
        if request.url.path == "/team/chat/completions":
            return httpx.Response(404)
        if request.url.path.endswith("/chat/completions") and body["model"] == MODEL and body.get("tools"):
            return httpx.Response(400, json={"error": {"message": CONFLICT}})
        return replies.pop(0)

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    return requests, replies


def _run(messages, model=MODEL):
    return list(
        agent.stream_deepseek_completion(messages, model=f"openai::{model}", api_key="", cancel_event=threading.Event())
    )


def test_astra_tool_turn_replays_encrypted_reasoning_and_streams_once(endpoint, monkeypatch):
    requests, replies = endpoint
    calls = []

    def execute(name, args):
        calls.append((name, args))
        return {"result": {"count": 5}, "summary": "ok"}

    monkeypatch.setattr(agent, "execute_agent_tool", execute)
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque-test-data"}
    progress = _message("查询中", "commentary")
    call = _call()
    replies.extend(
        [
            _sse(
                {"type": "response.output_text.delta", "delta": "查询中"},
                {"type": "response.output_item.added", "output_index": 2, "item": {**call, "arguments": ""}},
                {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '{"query":'},
                {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '"test"}'},
                {"type": "response.output_item.done", "output_index": 2, "item": call},
                _completed(reasoning, progress, call),
            ),
            _sse(
                {"type": "response.output_text.delta", "delta": "共"},
                {"type": "response.output_text.delta", "delta": "5个"},
                _completed(_message("共5个")),
            ),
        ]
    )
    runner = agent.AgentOrchestrator()
    frames = list(runner.stream_user_turn(user_message="查询 test", model=f"openai::{MODEL}"))
    events = [json.loads(frame.removeprefix("data:")) for frame in frames]
    assert not [ev for ev in events if ev["type"] == "error"]
    assert [ev["delta"] for ev in events if ev["type"] == "text"] == ["查询中", "共", "5个"]
    assert events[-1] == {"type": "done", "awaiting_confirm": False}
    assert calls == [("list_profiles", {"query": "test"})]
    assert [url for url, _ in requests] == ["https://api.openai.com/v1/responses"] * 2
    first, second = [body for _, body in requests]
    assert first["model"] == MODEL and first["stream"] and first["store"] is False
    assert not {"messages", "temperature", "reasoning_effort", "stream_options", "max_tokens"} & first.keys()
    assert first["input"][0]["role"] == "system"
    assert first["input"][1] == {"role": "user", "content": "查询 test"}
    tool = next(t for t in first["tools"] if t["name"] == "list_profiles")
    assert tool["type"] == "function" and "function" not in tool and tool["strict"] is False
    assert "query" in tool["parameters"]["properties"]
    assert second["input"][:-1] == [*first["input"], reasoning, progress, call]
    result = second["input"][-1]
    assert result["type"] == "function_call_output" and result["call_id"] == call["call_id"]
    assert json.loads(result["output"]) == {"count": 5}
    assert "opaque-test-data" not in "".join(frames)
    with db.session() as conn:
        history = conn.execute("SELECT messages_json FROM agent_threads").fetchone()[0]
        usage = conn.execute("SELECT SUM(total_tokens) FROM agent_token_usage").fetchone()[0]
    assert "opaque-test-data" not in history
    assert "call_one" in history and usage == 230


def test_relay_only_switches_after_specific_conflict_and_keeps_origin(endpoint):
    requests, replies = endpoint
    base = "https://relay.example:8443/tenant/v1"
    agent.update_agent_config({"provider": "openai", "model": MODEL, "base_url": base, "api_key": "local"})
    replies.append(httpx.Response(200, json=_completed(_message("OK"))["response"]))
    events = _run([{"role": "user", "content": "hello"}])
    assert events[-1]["message"]["content"] == "OK"
    assert [url for url, _ in requests] == [f"{base}/chat/completions", f"{base}/responses"]


def test_relay_keeps_discovered_version_prefix_for_the_next_tool_round(endpoint):
    requests, replies = endpoint
    base = "https://relay.example/team"
    agent.update_agent_config({"provider": "openai", "model": MODEL, "base_url": base, "api_key": "local"})
    replies.extend([_sse(_completed(_call())), _sse(_completed(_message("ok")))])
    messages = [{"role": "user", "content": "hello"}]
    messages.append(_run(messages)[-1]["message"])
    messages.append({"role": "tool", "tool_call_id": "call_one", "content": "[]"})
    _run(messages)
    assert [url for url, _ in requests] == [
        f"{base}/chat/completions",
        f"{base}/v1/chat/completions",
        f"{base}/v1/responses",
        f"{base}/v1/responses",
    ]


def test_relay_does_not_retry_a_second_conflict(endpoint):
    requests, replies = endpoint
    base = "https://relay.example/v1"
    agent.update_agent_config({"provider": "openai", "model": MODEL, "base_url": base, "api_key": "local"})
    replies.append(httpx.Response(400, json={"error": {"message": CONFLICT}}))
    with pytest.raises(agent.AgentError, match="HTTP 400"):
        _run([{"role": "user", "content": "hello"}])
    assert [url for url, _ in requests] == [f"{base}/chat/completions", f"{base}/responses"]


def test_other_chat_bad_requests_do_not_switch_protocols(endpoint):
    requests, replies = endpoint
    replies.append(httpx.Response(400, json={"error": {"message": "invalid tool parameters"}}))
    with pytest.raises(agent.AgentError, match="invalid tool parameters"):
        _run([{"role": "user", "content": "hello"}], "gpt-4.1")
    assert [url for url, _ in requests] == ["https://api.openai.com/v1/chat/completions"]


def test_history_images_and_parallel_calls_preserve_ids_without_leaking_replay(endpoint):
    requests, replies = endpoint
    image_url = "data:image/jpeg;base64,AA=="
    msgs = [
        {"role": "user", "content": "check"},
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "private",
            "tool_calls": [
                {"id": "prev", "type": "function", "function": {"name": "list_profiles", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "prev", "content": "[]"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "image"},
                {"type": "image_url", "image_url": {"url": image_url, "detail": "low"}},
            ],
            "attachments": [{"url": "file:///private"}],
        },
    ]
    reasoning = {"type": "reasoning", "id": "rs_2", "summary": [], "encrypted_content": "secret-metadata"}
    replies.append(_sse(_completed(reasoning, _call("first"), _call("second"))))
    answer = _run(msgs)[-1]["message"]
    assert [c["id"] for c in answer["tool_calls"]] == ["first", "second"]
    body = requests[0][1]
    assert body["input"][1:] == [
        {"type": "function_call", "call_id": "prev", "name": "list_profiles", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "prev", "output": "[]"},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "image"},
                {"type": "input_image", "image_url": image_url, "detail": "low"},
            ],
        },
    ]
    assert "private" not in json.dumps(body)
    msgs.append(answer)
    msgs.extend({"role": "tool", "tool_call_id": cid, "content": "[]"} for cid in ("first", "second"))
    replies.append(httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
    _run(msgs, "gpt-4.1")
    assert requests[-1][0].endswith("/chat/completions")
    assert "secret-metadata" not in json.dumps(requests[-1][1])
    assert "_responses" not in json.dumps(requests[-1][1])
    # The same model name at a new gateway cannot inherit another endpoint's encrypted state.
    agent.update_agent_config(
        {"provider": "openai", "model": MODEL, "base_url": "https://other.example/v1", "api_key": "local"}
    )
    replies.append(_sse(_completed(_message("ok"))))
    _run(msgs)
    assert "secret-metadata" not in json.dumps(requests[-2:])
    assert [item["call_id"] for item in requests[-1][1]["input"][-4:]] == ["first", "second", "first", "second"]


def test_retry_is_limited_to_before_visible_output(endpoint, monkeypatch):
    requests, replies = endpoint
    monkeypatch.setattr(agent, "_TRANSIENT_RETRY_DELAYS", (0,))
    replies.extend(
        [
            httpx.Response(503, json={"error": {"message": "overloaded"}}),
            _sse(
                {"type": "response.output_text.delta", "delta": "partial"},
                {"type": "response.failed", "response": {"error": {"message": "overloaded"}}},
            ),
        ]
    )
    with pytest.raises(agent.AgentError, match="overloaded"):
        _run([{"role": "user", "content": "hello"}])
    assert len(requests) == 2
    assert requests[0] == requests[1]


def test_cancel_and_no_tools(endpoint, monkeypatch):
    requests, replies = endpoint
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(agent.AgentError, match="停止"):
        list(
            agent.stream_deepseek_completion(
                [{"role": "user", "content": "hello"}],
                model=MODEL,
                api_key="",
                cancel_event=cancelled,
            )
        )
    assert not requests

    monkeypatch.setattr(agent_stream, "get_active_agent_tools", lambda: [])
    replies.append(httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
    assert _run([{"role": "user", "content": "hello"}])[-1]["message"]["content"] == "ok"
    assert requests[-1][0] == "https://api.openai.com/v1/chat/completions"


@pytest.mark.parametrize(
    "failure,reason",
    [
        ({"type": "response.failed", "response": {"error": {"message": "invalid input"}}}, "invalid input"),
        (
            {"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}},
            "max_output_tokens",
        ),
        ({"type": "error", "message": "invalid schema"}, "invalid schema"),
        (None, "中断"),
    ],
)
def test_unfinished_response_never_dispatches_tool_calls(endpoint, failure, reason):
    requests, replies = endpoint
    events = [{"type": "response.output_item.done", "output_index": 0, "item": _call()}]
    if failure:
        events.append(failure)
    replies.append(_sse(*events))
    with pytest.raises(agent.AgentError, match=reason):
        _run([{"role": "user", "content": "hello"}])
    assert len(requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        _completed({**_call(), "status": "incomplete"}),
        _completed({**_call(), "arguments": ""}),
        _completed({**_call(), "call_id": ""}),
        _completed(_call(), _call()),
        _completed("unexpected"),
    ],
)
def test_malformed_responses_do_not_dispatch_tools(endpoint, response):
    _, replies = endpoint
    replies.append(_sse(response))
    with pytest.raises(agent.AgentError, match="Responses"):
        _run([{"role": "user", "content": "hello"}])

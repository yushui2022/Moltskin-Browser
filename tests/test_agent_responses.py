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


def test_custom_responses_protocol_crud_and_paste_detection(data_dir):
    db.init_db()
    created = agent.create_custom_provider(
        {
            "preset_id": "openai_responses_relay",
            "name": "My Responses Relay",
            "base_url": "https://codex.relay.example/v1",
            "api_key": "sk-test-responses-1234567890",
            "model": "gpt-5.4",
            "activate": True,
        }
    )
    pid = created["id"]
    assert created["provider"]["protocol"] == "responses"
    assert created["provider"]["badge"] == "RS"
    target = agent.resolve_model_target("", provider_override=pid)
    assert target["protocol"] == "responses"
    assert target["model"] == "gpt-5.4"

    # Protocol can also be switched on existing custom provider.
    updated = agent.update_agent_config({"provider": pid, "protocol": "openai"})
    assert next(p for p in updated["providers"] if p["id"] == pid)["protocol"] == "openai"
    updated = agent.update_agent_config({"provider": pid, "protocol": "responses"})
    assert next(p for p in updated["providers"] if p["id"] == pid)["protocol"] == "responses"

    # Smart paste auto-detects /v1/responses URLs.
    parsed = agent.parse_provider_paste(
        "Base URL: https://relay.codex.example/v1/responses\nAPI Key: sk-resp1234567890abcdef"
    )
    assert parsed["protocol"] == "responses"
    assert parsed["preset_id"] == "openai_responses_relay"
    assert parsed["base_url"] == "https://relay.codex.example/v1"
    assert parsed["is_generic_relay"] is True


def test_responses_protocol_probe_models_stream_and_sop(data_dir, monkeypatch):
    db.init_db()
    monkeypatch.setattr(agent, "_TRANSIENT_RETRY_DELAYS", ())
    created = agent.create_custom_provider(
        {
            "name": "Relay RS",
            "protocol": "responses",
            "base_url": "https://rs.relay.example/gw",
            "api_key": "sk-rs-key-1234567890",
            "model": "gpt-5.4",
            "activate": True,
        }
    )
    pid = created["id"]
    seen = []
    original = httpx.Client

    def handle(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, str(request.url), body))
        if request.url.path == "/gw/models":
            return httpx.Response(200, json={"data": [{"id": "gpt-5.4"}, {"id": "gpt-5"}]})
        if request.url.path == "/gw/responses":
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if request.url.path == "/gw/v1/responses":
            if body.get("stream"):
                return _sse(
                    {"type": "response.output_text.delta", "delta": "hello from responses"},
                    _completed(_message("hello from responses")),
                )
            if body.get("instructions"):
                return httpx.Response(
                    200,
                    json={
                        "status": "completed",
                        "output_text": "常用入口：https://example.com\n标准步骤：1. 打开 -> 2. 点击",
                    },
                )
            return httpx.Response(
                200,
                json={"id": "resp_1", "model": "gpt-5.4", "status": "completed", "output": [_message("pong")]},
            )
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))

    # 1. Connection test falls back /gw/responses -> /gw/v1/responses with max_output_tokens=16
    probe = agent.test_deepseek_connection(provider_override=pid)
    assert probe["ok"] is True
    assert [u for _, u, _ in seen] == [
        "https://rs.relay.example/gw/responses",
        "https://rs.relay.example/gw/v1/responses",
    ]
    assert seen[-1][2]["input"] == "ping"
    assert seen[-1][2]["max_output_tokens"] == 16
    assert seen[-1][2]["store"] is False

    # 2. Fetch models strips /responses suffix cleanly
    assert agent._candidate_models_urls("https://rs.relay.example/gw/responses")[0] == "https://rs.relay.example/gw/models"
    fetched = agent.fetch_provider_models(provider_override=pid)
    assert fetched["count"] == 2

    # 3. Streaming with protocol='responses' works even with no active tools and falls back /v1/responses
    seen.clear()
    monkeypatch.setattr(agent_stream, "get_active_agent_tools", lambda: [])
    evts = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "hi"}],
            model=f"{pid}::gpt-5.4",
            api_key="",
            cancel_event=threading.Event(),
        )
    )
    assert evts[-1]["message"]["content"] == "hello from responses"
    assert [u for _, u, _ in seen] == [
        "https://rs.relay.example/gw/responses",
        "https://rs.relay.example/gw/v1/responses",
    ]
    assert "tools" not in seen[-1][2]

    # 4. SOP distillation supports protocol='responses'
    seen.clear()
    sop = agent.distill_window_sop_via_llm(
        profile={"seq": 1, "name": "Demo", "social_platform": "x"},
        user_goal="测试发帖",
        step_lines=["打开页面", "点击发布"],
        existing_sop="",
        api_key="sk-rs-key-1234567890",
    )
    assert "常用入口" in sop
    assert seen[-1][1] == "https://rs.relay.example/gw/v1/responses"


def test_builtin_openai_protocol_survives_save_probe_and_chat_without_tools(endpoint, monkeypatch):
    requests, replies = endpoint
    monkeypatch.setattr(agent_stream, "get_active_agent_tools", lambda: [])
    base = "https://relay.example/tenant/v1"
    assert agent.get_agent_config()["protocol"] == "openai"
    agent.update_agent_config({"provider": "openai", "base_url": base, "protocol": "responses"})
    assert agent.resolve_model_target("openai::gpt-4.1")["protocol"] == "responses"
    replies.extend([
        httpx.Response(200, json=_completed(_message("pong"))["response"]),
        _sse(_completed(_message("hi"))),
    ])
    assert agent.test_deepseek_connection(provider_override="openai")["ok"]
    assert _run([{"role": "user", "content": "hello"}], "gpt-4.1")[-1]["message"]["content"] == "hi"
    assert [url for url, _ in requests] == [f"{base}/responses"] * 2
    assert requests[1][1]["input"] == [{"role": "user", "content": "hello"}]

    cfg = agent.update_agent_config({"provider": "openai", "protocol": "openai"})
    line = next(p for p in cfg["providers"] if p["id"] == "openai")
    assert line["protocol"] == "openai" and line["last_test_ok"] is None
    assert line["has_api_key"] and not line["is_custom"] and not line["deletable"]
    replies.append(httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
    assert _run([{"role": "user", "content": "hello"}], "gpt-4.1")[-1]["message"]["content"] == "ok"
    assert requests[-1][0] == f"{base}/chat/completions"


def test_builtin_openai_discovery_keeps_selected_protocol(data_dir, monkeypatch):
    db.init_db()
    original = httpx.Client

    def handle(request):
        assert request.method == "GET" and request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "example/model"}]})

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    agent.fetch_provider_models(
        provider_override="openai", base_url_override="http://127.0.0.1:8080/v1", protocol_override="responses"
    )
    with pytest.raises(ValueError, match="anthropic"):
        agent.update_agent_config({"provider": "openai", "protocol": "anthropic"})
    assert agent.get_agent_config()["provider"] == "deepseek"
    target = agent.resolve_model_target("", provider_override="openai")
    assert target["protocol"] == "responses" and target["model"] == "example/model"
    assert agent.duplicate_provider("openai")["provider"]["protocol"] == "responses"
    agent.clear_provider_config("openai")
    assert agent.resolve_model_target("", provider_override="openai")["protocol"] == "openai"


def test_quick_import_openai_responses_preserves_detected_protocol(data_dir):
    db.init_db()
    agent.update_agent_config({"provider": "openai", "base_url": "https://relay.example/v1", "activate": False})
    result = agent.quick_import_provider(
        "https://api.openai.com/v1/responses sk-proj-sample00000000000000", fetch_models=False
    )
    assert result["id"] == "openai" and not result["created"]
    assert result["provider"]["base_url"] == "https://api.openai.com/v1"
    assert result["provider"]["protocol"] == result["detected"]["protocol"] == "responses"


def test_openai_line_with_explicit_responses_url_probes_responses(data_dir, monkeypatch):
    db.init_db()
    agent.update_agent_config(
        {
            "provider": "openai",
            "base_url": "https://relay.example/v1/responses",
            "api_key": "sk-direct-rs-1234567890",
            "model": "gpt-5.4",
        }
    )
    seen = []
    original = httpx.Client

    def handle(request):
        seen.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"status": "completed", "output": [_message("ok")]})

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    res = agent.test_deepseek_connection(provider_override="openai")
    assert res["ok"] is True
    assert seen[0][0] == "https://relay.example/v1/responses"
    assert seen[0][1]["input"] == "ping"


def test_responses_streams_reasoning_summary_and_reasoning_text_and_non_stream_fallback(endpoint):
    requests, replies = endpoint
    # 1. Streaming: summary parts with paragraph separator + reasoning_text delta
    replies.append(
        _sse(
            {"type": "response.reasoning_summary_part.added", "part": {"type": "summary_text", "text": ""}},
            {"type": "response.reasoning_summary_text.delta", "delta": "分析步骤一"},
            {"type": "response.reasoning_summary_part.added", "part": {"type": "summary_text", "text": ""}},
            {"type": "response.reasoning_summary_text.delta", "delta": "分析步骤二"},
            {"type": "response.reasoning_text.delta", "delta": "（补充推演）"},
            {"type": "response.output_text.delta", "delta": "最终结论"},
            _completed(_message("最终结论")),
        )
    )
    evs = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "test"}],
            model=f"openai::{MODEL}",
            api_key="",
            cancel_event=threading.Event(),
            reasoning_effort="high",
        )
    )
    assert requests[0][1]["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "".join(e["delta"] for e in evs if e["type"] == "reasoning") == "分析步骤一\n\n分析步骤二（补充推演）"
    assert "".join(e["delta"] for e in evs if e["type"] == "text") == "最终结论"

    # 2. Non-streaming JSON fallback emits reasoning summary before assistant text
    replies.append(
        httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "reasoning",
                        "id": "rs_ns",
                        "summary": [
                            {"type": "summary_text", "text": "第一段思考"},
                            {"type": "summary_text", "text": "第二段思考"},
                        ],
                    },
                    _message("非流式结果"),
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )
    )
    ns_evs = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "test2"}],
            model=f"openai::{MODEL}",
            api_key="",
            cancel_event=threading.Event(),
            reasoning_effort="medium",
        )
    )
    types_in_order = [e["type"] for e in ns_evs if e["type"] in ("reasoning", "text")]
    assert types_in_order[0] == "reasoning" and types_in_order[-1] == "text"
    assert "".join(e["delta"] for e in ns_evs if e["type"] == "reasoning") == "第一段思考\n\n第二段思考"
    assert "".join(e["delta"] for e in ns_evs if e["type"] == "text") == "非流式结果"


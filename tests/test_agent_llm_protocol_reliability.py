"""Regression tests for PR 2: LLM protocol stability, schema sanitization, anti-bricking, Ollama & vision."""

from __future__ import annotations

import json
import threading

import httpx

from moltskin.services.core import (
    agent,
    agent_context,
    agent_providers,
    agent_stream,
    agent_tool_context,
    agent_vision,
    db,
)


def test_provider_schema_sanitizer_gemini_and_openai_mcp():
    mcp_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "SearchParams",
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "query": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            "tags": {"type": "array"},
            "limit": {"type": ["integer", "null"], "examples": [10]},
        },
        "required": ["query", "nonexistent_field"],
    }
    gem = agent_stream._sanitize_json_schema_for_provider(mcp_schema, is_gemini=True)
    assert "$schema" not in gem and "additionalProperties" not in gem and "title" not in gem
    assert gem["properties"]["query"]["type"] == "string" and "anyOf" not in gem["properties"]["query"]
    assert gem["properties"]["tags"]["items"] == {"type": "string"}
    assert gem["properties"]["limit"]["type"] == "integer" and "examples" not in gem["properties"]["limit"]
    assert gem["required"] == ["query"]

    oai = agent_stream._sanitize_json_schema_for_provider(mcp_schema, is_gemini=False)
    assert oai["additionalProperties"] is True
    assert oai["required"] == ["query"]


def test_anthropic_payload_max_tokens_prompt_cache_and_multiline_sse(data_dir, monkeypatch):
    db.init_db()
    agent.update_agent_config({"provider": "anthropic", "model": "claude-sonnet-4-20250514", "api_key": "sk-ant-test"})
    payload = agent_stream._build_anthropic_request_payload(
        [{"role": "system", "content": "S" * 1800}, {"role": "user", "content": "hi"}],
        "claude-sonnet-4-20250514",
    )
    assert payload["max_tokens"] == 16384
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    haiku_payload = agent_stream._build_anthropic_request_payload(
        [{"role": "user", "content": "hi"}], "claude-3-5-haiku-latest"
    )
    assert haiku_payload["max_tokens"] == 8192

    # HTTP 529 transient retry + multi-line SSE data frame assembly
    monkeypatch.setattr(agent, "_TRANSIENT_RETRY_DELAYS", (0,))
    calls = {"n": 0}
    original = httpx.Client

    def handle(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(529, headers={"Retry-After": "0.01"}, json={"error": {"message": "overloaded"}})
        multiline_sse = (
            "event: content_block_delta\n"
            'data: {"type": "content_block_delta",\n'
            'data:  "index": 0,\n'
            'data:  "delta": {"type": "text_delta", "text": "ok multiline"}}\n\n'
            "event: message_stop\n"
            'data: {"type": "message_stop"}\n\n'
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=multiline_sse)

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    evts = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "hi"}],
            model="anthropic::claude-sonnet-4-20250514",
            api_key="",
            cancel_event=threading.Event(),
        )
    )
    assert calls["n"] == 2
    assert evts[-1]["message"]["content"] == "ok multiline"


def test_openai_400_compat_strip_empty_retry_ndjson_and_gemini_list_error(data_dir, monkeypatch):
    db.init_db()
    agent.update_agent_config({"provider": "openai", "model": "gpt-4.1", "api_key": "sk-test"})
    monkeypatch.setattr(agent, "_TRANSIENT_RETRY_DELAYS", (0,))

    assert agent_stream._omits_sampling_temperature("kimi-k2-5") is True
    assert agent_stream._omits_sampling_temperature("deepseek-r1-0528") is True
    assert agent_stream._omits_sampling_temperature("claude-3-7-sonnet-thinking") is True
    assert agent_stream._omits_sampling_temperature("gpt-4o-search-preview") is True
    assert agent_stream._extract_api_error_message([{"error": {"message": "gemini quota exceeded"}}]) == "gemini quota exceeded"

    # 400 rejecting stream_options -> stripped once -> 200 empty stream -> retried -> 200 NDJSON succeeds
    seen_payloads = []
    original = httpx.Client

    def handle(request):
        body = json.loads(request.content)
        seen_payloads.append(body)
        if len(seen_payloads) == 1:
            return httpx.Response(400, json={"error": {"message": "Unsupported field: stream_options"}})
        if len(seen_payloads) == 2:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="data: [DONE]\n\n")
        ndjson = (
            json.dumps({"choices": [{"delta": {"content": "hello "}}]}) + "\n"
            + json.dumps({"choices": [{"delta": {"content": "ndjson"}}]}) + "\n"
        )
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, text=ndjson)

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    evts = list(
        agent.stream_deepseek_completion(
            [{"role": "user", "content": "hi"}],
            model="openai::gpt-4.1",
            api_key="",
            cancel_event=threading.Event(),
        )
    )
    assert len(seen_payloads) == 3
    assert "stream_options" in seen_payloads[0]
    assert "stream_options" not in seen_payloads[1]
    assert evts[-1]["message"]["content"] == "hello ndjson"


def test_history_anti_bricking_duplicate_call0_reload_and_skill_preservation(data_dir):
    # 1. Duplicate call_0 across turns paired positionally & rewritten uniquely; consecutive user merged
    raw_hist = [
        {"role": "user", "content": "part 1"},
        {"role": "user", "content": "part 2"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "type": "function", "function": {"name": "list_profiles", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": '{"turn": 1}'},
        {
            "role": "assistant",
            "content": "",
            "_anthropic_context": {"source": ("anthropic", "u", "m"), "blocks": []},
            "tool_calls": [{"id": "call_0", "type": "function", "function": {"name": "snapshot_page", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": '{"turn": 2}'},
    ]
    clean = agent_context._sanitize_tool_call_history(raw_hist)
    assert clean[0] == {"role": "user", "content": "part 1\n\npart 2"}
    id1 = clean[1]["tool_calls"][0]["id"]
    id2 = clean[3]["tool_calls"][0]["id"]
    assert id1 == "call_0" and id2 != id1 and id2.startswith("call_0_")
    assert clean[2]["tool_call_id"] == id1 and '"turn": 1' in clean[2]["content"]
    assert clean[4]["tool_call_id"] == id2 and '"turn": 2' in clean[4]["content"]
    assert "_anthropic_context" not in clean[3]

    # 2. Reloaded messages without _chat_context get reasoning_content / Gemini thought_signature fallback
    reloaded = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_profiles", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    gem_wire = agent_tool_context.chat_messages(
        reloaded,
        {"provider": "gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "gemini-3-pro-preview"},
    )
    assert gem_wire[1]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "skip_thought_signature_validator"}}

    glm_wire = agent_tool_context.chat_messages(
        reloaded,
        {"provider": "zhipu", "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4.6"},
    )
    assert glm_wire[1]["reasoning_content"] == ""

    # 3. Current-turn load_skill result is exempt from stale_tool_set truncation
    db.init_db()
    big_playbook = "A" * 6000
    skill_content = json.dumps({"found": True, "name": "test-skill", "playbook": big_playbook})
    msgs = [
        {"role": "user", "content": "run skill"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "s0", "type": "function", "function": {"name": "load_skill", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "s0", "content": skill_content},
    ]
    for i in range(1, 7):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "list_profiles", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": json.dumps({"ok": True, "i": i})})
    scoped = agent_context.build_scoped_llm_messages(msgs, pinned_profile_ids=[], touched_profile_ids=set(), cached_system_msg={"role": "system", "content": "sys"})
    skill_wire = next(m for m in scoped if m.get("tool_call_id") == "s0")
    assert big_playbook in skill_wire["content"]


def test_ollama_keyless_lan_noproxy_urlsplit_and_round0_rollback(data_dir, monkeypatch):
    db.init_db()
    # LAN no-proxy and urlsplit preserving query params
    assert agent_providers._should_trust_env("http://192.168.1.50:11434/v1") is False
    assert agent_providers._should_trust_env("http://host.docker.internal:11434/v1") is False
    assert agent_providers._should_trust_env("https://api.openai.com/v1") is True
    assert agent_providers._openai_chat_url("https://my.azure.example/openai/deployments/d1?api-version=2024-10-01") == (
        "https://my.azure.example/openai/deployments/d1/chat/completions?api-version=2024-10-01"
    )
    assert agent_providers._anthropic_messages_url("https://relay.example/api/v3") == "https://relay.example/api/v3/messages"

    # Keyless local Ollama chat works without NO_API_KEY error
    created = agent.create_custom_provider(
        {"name": "Local Ollama", "protocol": "openai", "base_url": "http://127.0.0.1:11434/v1", "api_key": "", "model": "qwen2.5:14b", "activate": True}
    )
    pid = created["id"]
    original = httpx.Client

    def handle_ollama(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"choices":[{"delta":{"content":"ollama ok"}}]}\n\ndata: [DONE]\n\n',
        )

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle_ollama), **kw))
    orch = agent.AgentOrchestrator()
    frames = list(orch.stream_user_turn(user_message="ping", model=f"{pid}::qwen2.5:14b"))
    evts = [json.loads(f.removeprefix("data:")) for f in frames]
    assert not any(e["type"] == "error" for e in evts)
    assert "".join(e.get("delta", "") for e in evts if e["type"] == "text") == "ollama ok"

    # Round-0 failure rolls back unanswered user_msg so sess.messages has no orphan [user, user]
    def failing_completion(*a, **kw):
        raise agent.AgentError("upstream 500")
        yield  # pragma: no cover

    sess = orch.get_or_create_session("sess_rb")
    list(orch.stream_user_turn(session_id="sess_rb", user_message="will fail", completion_fn=failing_completion))
    assert sess.messages == []


def test_vision_zhipu_text_only_and_active_turn_screenshot_scope():
    assert agent_vision.model_vision_support("zhipu", "glm-4.5") == "no"
    assert agent_vision.model_vision_support("zhipu", "glm-4.5-air") == "no"
    assert agent_vision.model_vision_support("zhipu", "glm-4v-plus") == "yes"
    assert agent_vision.model_vision_support("zhipu", "glm-4.5v") == "yes"
    assert agent_vision.is_vision_unsupported_error("API 错误：model does not support image input") is True
    assert agent_vision.is_vision_unsupported_error("HTTP 500: unsupported content type image_url") is True

    # Stale tool screenshot from an earlier user turn must NOT be re-hydrated into the new turn
    dummy_img = agent_vision.VisionImage(
        url="screenshot://c1", asset_id="c1", filename="W1", media_type="image/jpeg", data_base64="AA==", width=10, height=10, byte_size=2
    )
    msgs = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "screenshot_page", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": '{"captured": true}'},
        {"role": "assistant", "content": "done turn 1"},
        {"role": "user", "content": "turn 2"},
    ]
    wire, meta = agent_vision.hydrate_messages_for_wire(msgs, vision_enabled=True, tool_images={"c1": dummy_img})
    assert meta["hydrated_tool_images"] == 0
    assert [m["role"] for m in wire] == ["user", "assistant", "tool", "assistant", "user"]

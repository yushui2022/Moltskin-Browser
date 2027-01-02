"""Translate Side Agent tool turns to and from the stateless OpenAI Responses API."""

from __future__ import annotations

import json
import re
import threading
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx

from .agent_providers import AgentError
from .agent_tool_context import source_key
from .agent_usage import _estimate_tokens, record_token_usage


def responses_url(base_url: str) -> str:
    """Preserve the configured origin and any gateway path prefix."""
    url = urlsplit(base_url.strip())
    path = url.path.rstrip("/").removesuffix("/chat/completions").removesuffix("/responses")
    return url._replace(path=(path or "/v1") + "/responses").geturl()


def preferred_url(target: dict[str, str], messages: list[dict[str, Any]], chat_urls: list[str]) -> str:
    if target.get("protocol") == "responses":
        return responses_url(target["base_url"])
    url = urlsplit(target["base_url"])
    # GPT-6 tool turns need Responses to retain reasoning. Many third-party
    # relays also expose GPT-6 model names but only implement Chat Completions.
    if url.path.rstrip("/").endswith("/responses") or (
        url.hostname == "api.openai.com" and re.match(r"^gpt-6(?:[.-]|$)", target["model"], re.I)
    ):
        return responses_url(target["base_url"])
    # A relay may have needed the /v1 fallback. Only reuse a URL derived
    # from the current configuration, never a URL supplied by the model.
    for msg in reversed(messages):
        replay = msg.get("_responses")
        if replay and replay["source"] == source_key(target):
            for candidate in map(responses_url, chat_urls):
                if candidate == replay["url"]:
                    return candidate
    return ""


def extract_response_text(body: Any) -> str:
    """Extract plain assistant text from a non-streaming /v1/responses JSON payload."""
    if not isinstance(body, dict):
        return ""
    direct = body.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    parts: list[str] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if not isinstance(block, dict):
                continue
            txt = block.get("text") or block.get("refusal")
            if isinstance(txt, str) and txt:
                parts.append(txt)
    return "".join(parts).strip()


def is_tool_reasoning_conflict(message: str) -> bool:
    text = str(message).lower()
    return all(s in text for s in ("function tools conflict", "reasoning_effort", "chat completions", "/responses"))


def _input_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content or ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append({"type": "input_text", "text": block})
        elif block.get("type") == "text":
            parts.append({"type": "input_text", "text": block["text"]})
        elif block.get("type") == "image_url":
            image = block["image_url"]
            parts.append({"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")})
    return parts


def build_payload(
    target: dict[str, str],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    reasoning_effort: str = "auto",
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        role = msg["role"]
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": msg["tool_call_id"], "output": msg["content"]})
            continue
        replay = msg.get("_responses")
        if replay and replay["source"] == source_key(target):
            # Replay the original sequence, including encrypted reasoning and
            # assistant message phases, exactly once before the tool results.
            items.extend(replay["output"])
            continue
        if msg.get("content") or role != "assistant":
            items.append({"role": role, "content": _input_content(msg.get("content"))})
        for call in msg.get("tool_calls") or []:
            fn = call["function"]
            args = fn.get("arguments") or "{}"
            items.append(
                {
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": fn["name"],
                    "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                }
            )

    payload: dict[str, Any] = {
        "model": target["model"],
        "input": items,
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
    }
    eff = (reasoning_effort or "auto").strip().lower()
    if eff == "off":
        payload["reasoning"] = {"effort": "none"}
    elif eff in ("low", "medium", "high", "xhigh"):
        payload["reasoning"] = {"effort": eff, "summary": "auto"}
    if tools:
        # Chat schemas have optional properties. Keep their non-strict default.
        payload["tools"] = [{"type": "function", "strict": False, **tool["function"]} for tool in tools]
    return payload


def _events(resp: httpx.Response, cancel_event: threading.Event) -> Iterator[dict[str, Any]]:
    if "text/event-stream" not in resp.headers.get("content-type", "").lower():
        resp.read()
        try:
            yield {"type": "response.completed", "response": resp.json()}
        except ValueError as exc:
            raise AgentError("Responses 接口返回了无法解析的 JSON 响应") from exc
        return
    for line in resp.iter_lines():
        if cancel_event.is_set():
            raise AgentError("已手动停止当前 Agent 任务")
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        if data:
            try:
                yield json.loads(data)
            except ValueError as exc:
                raise AgentError("Responses 接口返回了无法解析的流式事件") from exc


def _completed_calls(output: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # A final response must have unambiguous call IDs before we dispatch
    # anything. The executor handles invalid JSON through its normal gate.
    calls = []
    ids = set()
    for item in output:
        if not isinstance(item, dict):
            raise AgentError("Responses 返回了无效的输出项")
        if item.get("type") != "function_call":
            continue
        call_id = item.get("call_id")
        name = item.get("name")
        args = item.get("arguments")
        if (
            item.get("status", "completed") != "completed"
            or not isinstance(call_id, str)
            or not call_id.strip()
            or call_id in ids
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(args, str)
            or not args.strip()
        ):
            raise AgentError("Responses 工具调用不完整或 call_id 重复，已停止执行")
        ids.add(call_id)
        calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": args}})
    return calls


def stream_response(
    resp: httpx.Response,
    target: dict[str, str],
    messages: list[dict[str, Any]],
    cancel_event: threading.Event,
) -> Iterator[dict[str, Any]]:
    provider = target["provider_name"]
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    for event in _events(resp, cancel_event):
        if not isinstance(event, dict):
            raise AgentError(f"{provider} Responses 返回了无效事件")
        kind = event.get("type")
        if kind in ("response.output_text.delta", "response.refusal.delta") and event.get("delta"):
            text_parts.append(event["delta"])
            yield {"type": "text", "delta": event["delta"]}
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta") and event.get("delta"):
            reasoning_parts.append(event["delta"])
            yield {"type": "reasoning", "delta": event["delta"]}
        elif kind == "response.reasoning_summary_part.added":
            if reasoning_parts and not reasoning_parts[-1].endswith("\n"):
                reasoning_parts.append("\n\n")
                yield {"type": "reasoning", "delta": "\n\n"}
        elif kind in (
            "response.completed",
            "response.failed",
            "response.incomplete",
            "response.cancelled",
            "error",
        ) or event.get("error"):
            result = event.get("response", event)
            if not isinstance(result, dict):
                raise AgentError(f"{provider} Responses 返回了非对象响应")
            error = result.get("error") or result
            status = result.get("status") or str(kind).removeprefix("response.")
            if kind != "response.completed" or status != "completed" or result.get("error"):
                reason = (result.get("incomplete_details") or {}).get("reason")
                detail = error.get("message") if isinstance(error, dict) else str(error)
                raise AgentError(f"{provider} Responses 接口返回错误：{detail or reason or status}")
            break
    else:
        raise AgentError(f"{provider} Responses 流中断，未收到完成事件")

    if cancel_event.is_set():
        raise AgentError("已手动停止当前 Agent 任务")
    # Only the completed response authorizes dispatch. Argument deltas and
    # output_item.done can still be followed by an incomplete or failed event.
    output = result.get("output") or []
    if not isinstance(output, list):
        raise AgentError(f"{provider} Responses 返回了无效的 output")
    calls = _completed_calls(output)
    if not reasoning_parts:
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "reasoning":
                continue
            blocks = [b for b in (item.get("summary") or []) if isinstance(b, dict)]
            if not blocks:
                blocks = [b for b in (item.get("content") or []) if isinstance(b, dict)]
            for part in blocks:
                r_text = part.get("text")
                if isinstance(r_text, str) and r_text:
                    if reasoning_parts and not reasoning_parts[-1].endswith("\n"):
                        reasoning_parts.append("\n\n")
                        yield {"type": "reasoning", "delta": "\n\n"}
                    reasoning_parts.append(r_text)
                    yield {"type": "reasoning", "delta": r_text}
    if not text_parts:
        for item in output:
            if item.get("type") == "message":
                for part in item.get("content") or []:
                    text = part.get("text") or part.get("refusal")
                    if text:
                        text_parts.append(text)
                        yield {"type": "text", "delta": text}
    if not text_parts and not calls:
        raise AgentError(f"{provider} Responses 未返回任何有效内容")

    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if calls:
        message["tool_calls"] = calls
    usage = result.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0) if isinstance(usage, dict) else 0
    out_tok = int(usage.get("output_tokens") or 0) if isinstance(usage, dict) else 0
    in_det = usage.get("input_tokens_details") if isinstance(usage, dict) else None
    cached_tok = int(in_det.get("cached_tokens") or 0) if isinstance(in_det, dict) else 0
    record_token_usage(
        provider,
        target["model"],
        in_tok or _estimate_tokens(messages),
        out_tok or _estimate_tokens(message),
    )
    if calls:
        message["_responses"] = {"source": source_key(target), "url": str(resp.url), "output": output}
    yield {
        "type": "_assistant_done",
        "message": message,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_read_tokens": cached_tok,
            "cache_write_tokens": 0,
        },
    }

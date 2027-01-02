"""OpenAI-compatible and Anthropic Messages streaming clients with transient overload retry."""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Iterator
import uuid

import httpcore
import httpx

from . import agent_responses
from .agent_providers import (
    AgentError,
    _anthropic_messages_url,
    _candidate_openai_chat_urls,
    _candidate_responses_urls,
    _should_trust_env,
    resolve_model_target,
)
from .agent_tool_context import AnthropicToolContext, ChatToolContext, chat_messages
from .agent_tools.common import _hook
from .agent_tools_schema import get_active_agent_tools
from .agent_usage import _estimate_tokens, record_token_usage

_CANCEL_READ_SLICE_SEC = 0.2


class _CancelableNetworkStream(httpcore.NetworkStream):
    """Wraps an httpcore NetworkStream so blocking reads wake up promptly on cancel_event."""

    def __init__(
        self,
        inner: httpcore.NetworkStream,
        cancel_event: threading.Event,
        slice_sec: float = _CANCEL_READ_SLICE_SEC,
    ) -> None:
        self._inner = inner
        self._cancel = cancel_event
        self._slice = max(0.05, float(slice_sec))

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._cancel.is_set():
            self.close()
            raise httpcore.ReadError("cancelled")
        if timeout == 0:
            return self._inner.read(max_bytes, timeout=0)
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        while True:
            if self._cancel.is_set():
                self.close()
                raise httpcore.ReadError("cancelled")
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise httpcore.ReadTimeout("read timed out")
                step = min(self._slice, rem)
            else:
                step = self._slice
            try:
                return self._inner.read(max_bytes, timeout=step)
            except httpcore.ReadTimeout:
                if self._cancel.is_set():
                    self.close()
                    raise httpcore.ReadError("cancelled")
                if deadline is not None and time.monotonic() >= deadline:
                    raise

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self._cancel.is_set():
            self.close()
            raise httpcore.WriteError("cancelled")
        return self._inner.write(buffer, timeout=timeout)

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        if self._cancel.is_set():
            self.close()
            raise httpcore.ConnectError("cancelled")
        tls_stream = self._inner.start_tls(
            ssl_context,
            server_hostname=server_hostname,
            timeout=timeout,
        )
        return _CancelableNetworkStream(tls_stream, self._cancel, self._slice)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _CancelableSyncBackend(httpcore.SyncBackend):
    """SyncBackend whose TCP/Unix/TLS streams check cancel_event every slice_sec."""

    def __init__(self, cancel_event: threading.Event, slice_sec: float = _CANCEL_READ_SLICE_SEC) -> None:
        self._cancel = cancel_event
        self._slice = slice_sec

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        if self._cancel.is_set():
            raise httpcore.ConnectError("cancelled")
        stream = super().connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _CancelableNetworkStream(stream, self._cancel, self._slice)

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        if self._cancel.is_set():
            raise httpcore.ConnectError("cancelled")
        stream = super().connect_unix_socket(path, timeout=timeout, socket_options=socket_options)
        return _CancelableNetworkStream(stream, self._cancel, self._slice)

    def sleep(self, seconds: float) -> None:
        if self._cancel.wait(seconds):
            raise httpcore.ReadError("cancelled")


def _attach_cancelable_backend(client: Any, cancel_event: threading.Event) -> None:
    """Install _CancelableSyncBackend on real httpcore sync pools (direct + proxy mounts)."""
    backend = _CancelableSyncBackend(cancel_event)
    seen: set[int] = set()
    transports = [getattr(client, "_transport", None)]
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, dict):
        transports.extend(mounts.values())
    for tr in transports:
        pool = getattr(tr, "_pool", None)
        if pool is None or id(pool) in seen:
            continue
        seen.add(id(pool))
        cur_backend = getattr(pool, "_network_backend", None)
        if isinstance(cur_backend, httpcore.SyncBackend):
            pool._network_backend = backend


def _to_anthropic_user_blocks(raw_content: Any) -> list[dict[str, Any]]:
    if isinstance(raw_content, list):
        blocks: list[dict[str, Any]] = []
        for item in raw_content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text":
                txt = str(item.get("text") or "")
                if txt:
                    blocks.append({"type": "text", "text": txt})
            elif itype == "image" and isinstance(item.get("source"), dict):
                blocks.append({"type": "image", "source": dict(item["source"])})
            elif itype == "image_url" and isinstance(item.get("image_url"), dict):
                url = str(item["image_url"].get("url") or "")
                if url.startswith("data:") and ";base64," in url:
                    header, b64_data = url.split(";base64,", 1)
                    media_type = header[5:].strip() or "image/jpeg"
                    if b64_data:
                        blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": b64_data,
                                },
                            }
                        )
        if blocks:
            return blocks
        return [{"type": "text", "text": " "}]
    return [{"type": "text", "text": str(raw_content or " ")}]


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_retry_after(resp: httpx.Response) -> float:
    raw = (resp.headers.get("retry-after") or "").strip()
    if not raw:
        return 0.0
    try:
        secs = float(raw)
        if secs > 0:
            return min(15.0, max(0.5, secs))
    except ValueError:
        pass
    return 0.0


def _sanitize_json_schema_for_provider(schema: Any, *, is_gemini: bool) -> dict[str, Any]:
    """Recursively normalize tool parameter JSON schemas so Gemini & strict relays accept MCP/plugin tools."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    node = dict(schema)

    for drop_key in ("$schema", "$id", "$defs", "definitions", "examples"):
        node.pop(drop_key, None)
    if is_gemini:
        for drop_key in ("additionalProperties", "title", "default", "const"):
            node.pop(drop_key, None)

    # Flatten nullable `anyOf` / `oneOf` (e.g. [{"type": "string"}, {"type": "null"}])
    for union_key in ("anyOf", "oneOf"):
        variants = node.get(union_key)
        if isinstance(variants, list):
            non_null = [v for v in variants if isinstance(v, dict) and v.get("type") != "null"]
            if len(non_null) == 1:
                merged = {k: v for k, v in node.items() if k != union_key}
                merged.update(non_null[0])
                node = merged
            elif is_gemini:
                node.pop(union_key, None)
                if non_null and "type" not in node:
                    node.update(non_null[0])

    # Flatten JSON Schema type arrays like ["string", "null"]
    raw_type = node.get("type")
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if t != "null"]
        node["type"] = non_null_types[0] if non_null_types else "string"

    if "type" not in node:
        if "properties" in node:
            node["type"] = "object"
        elif "items" in node:
            node["type"] = "array"
        else:
            node["type"] = "string"

    if node.get("type") == "object":
        raw_props = node.get("properties")
        clean_props: dict[str, Any] = {}
        if isinstance(raw_props, dict):
            for pk, pv in raw_props.items():
                clean_props[str(pk)] = _sanitize_json_schema_for_provider(pv, is_gemini=is_gemini)
        node["properties"] = clean_props
        if isinstance(node.get("required"), list):
            valid_req = [r for r in node["required"] if isinstance(r, str) and r in clean_props]
            if valid_req:
                node["required"] = valid_req
            else:
                node.pop("required", None)
    elif node.get("type") == "array":
        raw_items = node.get("items")
        if isinstance(raw_items, dict):
            node["items"] = _sanitize_json_schema_for_provider(raw_items, is_gemini=is_gemini)
        else:
            node["items"] = {"type": "string"}

    return node


def _prepare_openai_tools(
    tools: list[dict[str, Any]], *, provider: str, base_url: str
) -> list[dict[str, Any]]:
    is_gemini = provider == "gemini" or "generativelanguage.googleapis.com" in (base_url or "").lower()
    prepared: list[dict[str, Any]] = []
    for t in tools:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict):
            continue
        params = _sanitize_json_schema_for_provider(fn.get("parameters"), is_gemini=is_gemini)
        prepared.append({**t, "function": {**fn, "parameters": params}})
    return prepared


def _iter_sse_data_frames(lines: Iterator[str], *, cancel_event: threading.Event, non_sse_lines: list[str]) -> Iterator[str]:
    """Yield complete SSE `data:` payloads per WHATWG spec (buffering multi-line `data:` blocks until blank line)."""
    data_buf: list[str] = []
    for raw_line in lines:
        if cancel_event.is_set():
            raise AgentError("已手动停止当前 Agent 任务")
        line = raw_line.rstrip("\r")
        if not line:
            if data_buf:
                payload = "\n".join(data_buf).strip()
                data_buf.clear()
                if payload:
                    yield payload
            continue
        if line.startswith("data:"):
            part = line[5:]
            if part.startswith(" "):
                part = part[1:]
            # Single-line fast-path: flush immediately when payload is already complete JSON or [DONE]
            # while still buffering genuine multi-line JSON fragments across consecutive `data:` lines.
            if not data_buf:
                stripped = part.strip()
                if stripped == "[DONE]":
                    yield "[DONE]"
                    return
                if stripped.startswith("{") and stripped.endswith("}"):
                    yield stripped
                    continue
            data_buf.append(part)
            continue
        if not line.startswith(("event:", "id:", "retry:", ":")) and len(non_sse_lines) < 16:
            non_sse_lines.append(line.strip())
    if data_buf:
        payload = "\n".join(data_buf).strip()
        if payload:
            yield payload


def _anthropic_max_tokens_for(model: str) -> int:
    low = (model or "").strip().lower()
    if "3-5-haiku" in low or "3.5-haiku" in low or "3-haiku" in low:
        return 8192
    return 16384


_THINKING_BUDGET_BY_EFFORT: dict[str, int] = {
    "low": 2048,
    "medium": 6144,
    "high": 12288,
    "xhigh": 24576,
}
_REASONING_PAYLOAD_KEYS = ("reasoning_effort", "reasoning", "thinking", "enable_thinking", "thinking_budget")
_REASONING_SUMMARY_ERR_TOKENS = ("summary", "summaries", "verified")
_REASONING_ERR_TOKENS = (
    "reasoning",
    "thinking",
    "effort",
    "budget",
    "summary",
    "summaries",
    "xhigh",
    "unknown",
    "unrecognized",
    "extra",
    "unsupported",
    "not allowed",
    "not supported",
    "invalid",
)


def _apply_anthropic_reasoning_effort(payload: dict[str, Any], reasoning_effort: str) -> None:
    eff = (reasoning_effort or "auto").strip().lower()
    if eff == "auto":
        return
    if eff == "off":
        payload["thinking"] = {"type": "disabled"}
        return
    budget = _THINKING_BUDGET_BY_EFFORT.get(eff)
    if budget:
        payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        cur_max = int(payload.get("max_tokens") or 16384)
        if cur_max <= budget:
            payload["max_tokens"] = budget + 4096
        payload.pop("temperature", None)


def _apply_openai_reasoning_effort(
    payload: dict[str, Any],
    reasoning_effort: str,
    *,
    provider: str,
    base_url: str,
    model: str,
) -> None:
    eff = (reasoning_effort or "auto").strip().lower()
    if eff == "auto":
        return
    prov = (provider or "").strip().lower()
    low_url = (base_url or "").strip().lower()
    low_model = (model or "").strip().lower()

    if prov == "qwen" or "dashscope.aliyuncs.com" in low_url:
        if eff == "off":
            payload["enable_thinking"] = False
        else:
            payload["enable_thinking"] = True
            if eff in _THINKING_BUDGET_BY_EFFORT:
                payload["thinking_budget"] = _THINKING_BUDGET_BY_EFFORT[eff]
        return

    if prov == "volcengine" or "volces.com" in low_url:
        if eff == "off":
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = "high" if eff == "xhigh" else eff
        return

    if prov == "zhipu" or "bigmodel.cn" in low_url:
        payload["thinking"] = {"type": "disabled" if eff == "off" else "enabled"}
        return

    if prov == "deepseek" or "api.deepseek.com" in low_url:
        if eff == "off":
            if "reasoner" not in low_model:
                payload["thinking"] = {"type": "disabled"}
        else:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = "high" if eff == "xhigh" else eff
        return

    # OpenAI / Gemini OpenAI-compat / OpenRouter / Moonshot / Ollama / Custom
    if eff == "off":
        payload["reasoning_effort"] = "none"
    elif eff in ("low", "medium", "high", "xhigh"):
        payload["reasoning_effort"] = eff


def _build_anthropic_request_payload(
    messages: list[dict[str, Any]],
    model: str,
    *,
    source: tuple[str, str, str] | None = None,
    reasoning_effort: str = "auto",
) -> dict[str, Any]:
    sys_parts: list[str] = []
    conv: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "system":
            if msg.get("content"):
                sys_parts.append(str(msg["content"]))
            continue
        if role == "user":
            blocks = _to_anthropic_user_blocks(msg.get("content"))
            if conv and conv[-1]["role"] == "user":
                conv[-1]["content"].extend(blocks)
            else:
                conv.append({"role": "user", "content": blocks})
            continue
        if role == "assistant":
            replay = msg.get("_anthropic_context")
            if replay and replay["source"] == source:
                replay_blocks = list(replay["blocks"])
                if conv and conv[-1]["role"] == "assistant":
                    conv[-1]["content"].extend(replay_blocks)
                else:
                    conv.append({"role": "assistant", "content": replay_blocks})
                continue
            blocks: list[dict[str, Any]] = []
            if msg.get("content"):
                blocks.append({"type": "text", "text": str(msg["content"])})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_in = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:  # noqa: BLE001
                    parsed_in = {}
                if not isinstance(parsed_in, dict):
                    parsed_in = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_in,
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": " "})
            if conv and conv[-1]["role"] == "assistant":
                conv[-1]["content"].extend(blocks)
            else:
                conv.append({"role": "assistant", "content": blocks})
            continue
        if role == "tool":
            tr_block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": str(msg.get("content") or "{}"),
            }
            if conv and conv[-1]["role"] == "user":
                conv[-1]["content"].append(tr_block)
            else:
                conv.append({"role": "user", "content": [tr_block]})

    anth_tools = []
    for t in get_active_agent_tools():
        fn = t.get("function") or {}
        anth_tools.append(
            {
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "input_schema": _sanitize_json_schema_for_provider(
                    fn.get("parameters") or {"type": "object", "properties": {}},
                    is_gemini=False,
                ),
            }
        )
    if anth_tools:
        anth_tools[-1] = {**anth_tools[-1], "cache_control": {"type": "ephemeral"}}

    out: dict[str, Any] = {
        "model": model,
        "max_tokens": _anthropic_max_tokens_for(model),
        "messages": conv or [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        "tools": anth_tools,
        "stream": True,
    }
    if sys_parts:
        joined_sys = "\n\n".join(sys_parts)
        # Anthropic prompt caching requires >= 1024 tokens (~1500+ CJK chars / ~4000 ASCII chars);
        # use the cache_control block form for substantial system prompts and keep plain string for short ones.
        if len(joined_sys) >= 1500:
            out["system"] = [
                {
                    "type": "text",
                    "text": joined_sys,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        else:
            out["system"] = joined_sys
    _apply_anthropic_reasoning_effort(out, reasoning_effort)
    return out



_TRANSIENT_RETRY_DELAYS = (0.8, 1.8)
_PERMANENT_ERR_TOKENS = (
    "invalid_api_key",
    "incorrect api key",
    "unauthorized",
    "authentication",
    "insufficient_quota",
    "insufficient balance",
    "quota exceeded",
    "余额不足",
    "额度不足",
    "无效的令牌",
    "model_not_found",
    "does not exist",
)
_TRANSIENT_ERR_TOKENS = (
    "temporarily overloaded",
    "overloaded",
    "please retry",
    "try again",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "too many requests",
    "rate limit",
    "rate_limit",
    "upstream connect error",
    "server_error",
    "internal server error",
    "繁忙",
    "稍后重试",
)


def _is_transient_upstream_error(message: str, status_code: int = 0) -> bool:
    low = (message or "").lower()
    if any(tok in low for tok in _PERMANENT_ERR_TOKENS):
        return False
    if status_code in (408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 529):
        return True
    return any(tok in low for tok in _TRANSIENT_ERR_TOKENS)


def _omits_sampling_temperature(model_name: str) -> bool:
    leaf = (model_name or "").strip().lower().rsplit("/", 1)[-1]
    if "reasoner" in leaf or leaf.endswith("-search-preview") or (leaf.startswith("claude-") and "thinking" in leaf):
        return True
    if leaf.startswith(("o1", "o3", "o4", "codex", "deepseek-r1")):
        return True
    if re.match(r"^kimi-k(?:2[.-][5-9]|2-thinking|3)(?:[.-]|$)", leaf):
        return True
    return bool(re.match(r"^gpt-[5-9](?:\b|[-.])", leaf))


def _extract_api_error_message(obj: Any) -> str:
    """Extract an upstream error message embedded inside an HTTP 200 JSON or SSE payload (including Gemini JSON lists)."""
    if isinstance(obj, list):
        for item in obj:
            msg = _extract_api_error_message(item)
            if msg:
                return msg
        return ""
    if not isinstance(obj, dict):
        return ""
    err = obj.get("error")
    if err:
        if isinstance(err, dict):
            return str(err.get("message") or err.get("msg") or err.get("detail") or err.get("type") or err).strip()
        return str(err).strip()
    if obj.get("type") == "error":
        return str(obj.get("message") or obj.get("msg") or obj.get("detail") or "上游返回错误事件").strip()
    # Common Chinese relay / gateway HTTP 200 error envelopes without `choices` / `content`
    if "choices" not in obj and "content" not in obj and "output" not in obj:
        code = obj.get("code")
        if code not in (None, 0, 200, "0", "200"):
            msg = str(obj.get("msg") or obj.get("message") or obj.get("detail") or "").strip()
            if msg:
                return f"[{code}] {msg}"
    return ""


def _parse_http_error_detail(raw_err: str) -> str:
    try:
        parsed = json.loads(raw_err)
        extracted = _extract_api_error_message(parsed)
        if extracted:
            return extracted
    except Exception:  # noqa: BLE001
        pass
    return raw_err[:240]


def _coerce_text_content(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") if isinstance(item.get("text"), str) else item.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return ""


def _extract_reasoning_delta(delta: dict[str, Any]) -> str:
    direct = _coerce_text_content(
        delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
    )
    if direct:
        return direct
    details = delta.get("reasoning_details")
    if isinstance(details, list):
        parts: list[str] = []
        for item in details:
            if not isinstance(item, dict):
                continue
            dtype = str(item.get("type") or "").lower()
            if "encrypted" in dtype:
                continue
            txt = item.get("text") if isinstance(item.get("text"), str) else item.get("summary")
            if isinstance(txt, str) and txt:
                parts.append(txt)
        return "".join(parts)
    return ""


def _stream_anthropic_messages(
    messages: list[dict[str, Any]],
    *,
    base_url: str,
    provider_name: str,
    model: str,
    api_key: str,
    cancel_event: threading.Event,
    provider_id: str = "anthropic",
    reasoning_effort: str = "auto",
) -> Iterator[dict[str, Any]]:
    source = (provider_id, base_url, model)
    payload = _build_anthropic_request_payload(
        messages, model, source=source, reasoning_effort=reasoning_effort
    )
    stripped_anthropic_thinking = False
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_map: dict[int, dict[str, str]] = {}
    seeded_tool_args: set[int] = set()
    usage_in = 0
    usage_out = 0
    cache_read = 0
    cache_write = 0
    non_sse_lines: list[str] = []

    def _consume_anthropic_json(body_obj: Any) -> Iterator[dict[str, Any]]:
        nonlocal usage_in, usage_out, cache_read, cache_write
        err_msg = _extract_api_error_message(body_obj)
        if err_msg:
            raise AgentError(f"{provider_name} API 错误：{err_msg}")
        if not isinstance(body_obj, dict) or not isinstance(body_obj.get("content"), list):
            raise AgentError(f"{provider_name} 返回了非标准 Anthropic JSON 响应，请检查接口地址与模型名")
        u = body_obj.get("usage") or {}
        if isinstance(u, dict):
            if u.get("input_tokens"):
                usage_in = int(u["input_tokens"])
            if u.get("output_tokens"):
                usage_out = int(u["output_tokens"])
            if u.get("cache_read_input_tokens"):
                cache_read = _safe_int(u["cache_read_input_tokens"], cache_read)
            if u.get("cache_creation_input_tokens"):
                cache_write = _safe_int(u["cache_creation_input_tokens"], cache_write)
        for idx, cb in enumerate(body_obj.get("content") or []):
            if not isinstance(cb, dict):
                continue
            context.blocks[idx] = dict(cb)
            ctype_b = cb.get("type")
            if ctype_b == "thinking" and cb.get("thinking"):
                t_val = str(cb["thinking"])
                reasoning_parts.append(t_val)
                yield {"type": "reasoning", "delta": t_val}
            elif ctype_b == "text" and cb.get("text"):
                txt_val = str(cb["text"])
                content_parts.append(txt_val)
                yield {"type": "text", "delta": txt_val}
            elif ctype_b == "tool_use":
                raw_in = cb.get("input")
                args_str = json.dumps(raw_in, ensure_ascii=False) if isinstance(raw_in, dict) else str(raw_in or "{}")
                tool_map[idx] = {
                    "id": str(cb.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                    "name": str(cb.get("name") or ""),
                    "arguments": args_str,
                }

    for attempt in range(len(_hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)) + 1):
        context = AnthropicToolContext()
        content_parts.clear()
        reasoning_parts.clear()
        tool_map.clear()
        seeded_tool_args.clear()
        usage_in = 0
        usage_out = 0
        cache_read = 0
        cache_write = 0
        non_sse_lines.clear()
        last_status = 0
        retry_after_sec = 0.0
        stop_reason = ""
        try:
            while True:
                retry_stripped_thinking = False
                with httpx.Client(
                    timeout=httpx.Timeout(240.0, connect=15.0, write=30.0, pool=15.0),
                    trust_env=_should_trust_env(base_url),
                ) as client:
                    _attach_cancelable_backend(client, cancel_event)
                    with client.stream(
                        "POST",
                        _anthropic_messages_url(base_url),
                        headers={
                            "x-api-key": api_key,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json=payload,
                    ) as resp:
                        last_status = resp.status_code
                        retry_after_sec = _parse_retry_after(resp)
                        if 300 <= resp.status_code < 400:
                            loc = resp.headers.get("location") or ""
                            raise AgentError(f"{provider_name} 接口发生重定向 (HTTP {resp.status_code})，请更新 Base URL 为：{loc or '目标地址'}")
                        if resp.status_code >= 400:
                            raw_err = resp.read().decode("utf-8", errors="replace")
                            msg = _parse_http_error_detail(raw_err)
                            low_msg = msg.lower()
                            if (
                                resp.status_code == 400
                                and "thinking" in payload
                                and not stripped_anthropic_thinking
                                and any(tok in low_msg for tok in ("thinking", "budget", "max_tokens", "unsupported", "invalid"))
                            ):
                                stripped_anthropic_thinking = True
                                payload.pop("thinking", None)
                                payload["max_tokens"] = _anthropic_max_tokens_for(model)
                                retry_stripped_thinking = True
                            else:
                                raise AgentError(f"{provider_name} API 错误 (HTTP {resp.status_code})：{msg}")

                        if not retry_stripped_thinking:
                            ctype = (resp.headers.get("content-type") or "").lower()
                            if "application/json" in ctype:
                                raw_body = resp.read().decode("utf-8", errors="replace").strip()
                                try:
                                    parsed_body = json.loads(raw_body)
                                except ValueError as exc:
                                    raise AgentError(f"{provider_name} 返回了非 JSON 响应：{raw_body[:180]}") from exc
                                if isinstance(parsed_body, dict):
                                    stop_reason = str(parsed_body.get("stop_reason") or "")
                                yield from _consume_anthropic_json(parsed_body)
                            else:
                                for data_str in _iter_sse_data_frames(resp.iter_lines(), cancel_event=cancel_event, non_sse_lines=non_sse_lines):
                                    if data_str == "[DONE]":
                                        break
                                    try:
                                        chunk = json.loads(data_str)
                                    except json.JSONDecodeError:
                                        continue
                                    err_msg = _extract_api_error_message(chunk)
                                    if err_msg:
                                        raise AgentError(f"{provider_name} 接口流式错误：{err_msg}")
                                    ev_type = chunk.get("type")
                                    if ev_type == "message_start":
                                        u = (chunk.get("message") or {}).get("usage") or {}
                                        if u.get("input_tokens"):
                                            usage_in = _safe_int(u["input_tokens"], usage_in)
                                        if u.get("cache_read_input_tokens"):
                                            cache_read = _safe_int(u["cache_read_input_tokens"], cache_read)
                                        if u.get("cache_creation_input_tokens"):
                                            cache_write = _safe_int(u["cache_creation_input_tokens"], cache_write)
                                    elif ev_type == "message_delta":
                                        u = chunk.get("usage") or {}
                                        if u.get("output_tokens"):
                                            usage_out = _safe_int(u["output_tokens"], usage_out)
                                        d_sr = (chunk.get("delta") or {}).get("stop_reason")
                                        if d_sr:
                                            stop_reason = str(d_sr)
                                    elif ev_type == "content_block_start":
                                        idx = _safe_int(chunk.get("index"), len(context.blocks))
                                        cb = chunk.get("content_block") or {}
                                        context.blocks[idx] = dict(cb)
                                        if cb.get("type") == "tool_use":
                                            has_seed = bool(cb.get("input"))
                                            tool_map[idx] = {
                                                "id": str(cb.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                                                "name": str(cb.get("name") or ""),
                                                "arguments": json.dumps(cb["input"], ensure_ascii=False) if has_seed else "",
                                            }
                                            if has_seed:
                                                seeded_tool_args.add(idx)
                                    elif ev_type == "content_block_delta":
                                        idx = _safe_int(chunk.get("index"), 0)
                                        delta = chunk.get("delta") or {}
                                        context.add_delta(idx, delta)
                                        dtype = delta.get("type")
                                        if dtype == "text_delta" and delta.get("text"):
                                            content_parts.append(delta["text"])
                                            yield {"type": "text", "delta": delta["text"]}
                                        elif dtype == "thinking_delta" and delta.get("thinking"):
                                            reasoning_parts.append(delta["thinking"])
                                            yield {"type": "reasoning", "delta": delta["thinking"]}
                                        elif dtype == "input_json_delta" and delta.get("partial_json") and idx in tool_map:
                                            if idx in seeded_tool_args:
                                                tool_map[idx]["arguments"] = ""
                                                seeded_tool_args.discard(idx)
                                            tool_map[idx]["arguments"] += delta["partial_json"]
                                    elif ev_type == "message_stop":
                                        break
                if retry_stripped_thinking:
                    continue
                break
            if not content_parts and not reasoning_parts and not tool_map and non_sse_lines:
                raw_fallback = "\n".join(non_sse_lines).strip()
                try:
                    yield from _consume_anthropic_json(json.loads(raw_fallback))
                except AgentError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            if not content_parts and not reasoning_parts and not any(v.get("name", "").strip() for v in tool_map.values()):
                delays = _hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)
                if attempt < len(delays) and not cancel_event.is_set() and not non_sse_lines:
                    if cancel_event.wait(max(delays[attempt], retry_after_sec)):
                        raise AgentError("已手动停止当前 Agent 任务")
                    continue
            break
        except httpx.HTTPError as exc:
            if cancel_event.is_set():
                raise AgentError("已手动停止当前 Agent 任务") from exc
            delays = _hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)
            can_retry = (
                attempt < len(delays)
                and not content_parts
                and not reasoning_parts
                and not tool_map
                and not cancel_event.is_set()
            )
            if can_retry:
                if cancel_event.wait(max(delays[attempt], retry_after_sec)):
                    raise AgentError("已手动停止当前 Agent 任务") from exc
                continue
            raise AgentError(f"网络请求 {provider_name} 失败：{exc}") from exc
        except AgentError as exc:
            delays = _hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)
            can_retry = (
                attempt < len(delays)
                and not content_parts
                and not reasoning_parts
                and not tool_map
                and not cancel_event.is_set()
                and _is_transient_upstream_error(str(exc), last_status)
            )
            if can_retry:
                if cancel_event.wait(max(delays[attempt], retry_after_sec)):
                    raise AgentError("已手动停止当前 Agent 任务") from exc
                continue
            raise

    tool_calls_out: list[dict[str, Any]] = []
    for idx in sorted(tool_map):
        item = tool_map[idx]
        if not str(item.get("name") or "").strip():
            continue
        raw_arg_s = item["arguments"] or "{}"
        if stop_reason == "max_tokens":
            try:
                json.loads(raw_arg_s)
            except ValueError as exc:
                raise AgentError(f"{provider_name}（{model}）输出达到 max_tokens 上限导致工具参数截断，请缩短输入或重试") from exc
        tool_calls_out.append(
            {
                "id": item["id"],
                "type": "function",
                "function": {"name": item["name"], "arguments": raw_arg_s},
            }
        )

    if not content_parts and not reasoning_parts and not tool_calls_out:
        sample = " ".join(non_sse_lines)[:200].strip()
        extra = f"；响应片段：{sample}" if sample else "（请检查接口地址、模型兼容性或上游状态）"
        raise AgentError(f"{provider_name}（{model}）未返回任何有效内容{extra}")

    assistant_msg: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts) if content_parts else "",
    }
    if tool_calls_out:
        assistant_msg["tool_calls"] = tool_calls_out
    anth_total_in = usage_in + cache_read + cache_write
    record_token_usage(
        provider_name,
        model,
        anth_total_in or _estimate_tokens(payload["messages"]),
        usage_out or _estimate_tokens(assistant_msg),
    )
    if tool_calls_out:
        context.attach(assistant_msg, source, tool_map)
    yield {
        "type": "_assistant_done",
        "message": assistant_msg,
        "usage": {
            "input_tokens": anth_total_in,
            "output_tokens": usage_out,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
        },
    }


def stream_deepseek_completion(
    messages: list[dict[str, Any]],
    *,
    model: str,
    api_key: str,
    cancel_event: threading.Event,
    reasoning_effort: str = "auto",
) -> Iterator[dict[str, Any]]:
    """Unified streaming completion client supporting DeepSeek, OpenAI, Claude, Gemini, Qwen, Doubao, Kimi, OpenRouter & Custom endpoints."""
    target = resolve_model_target(model, fallback_api_key=api_key)
    eff_model = target["model"]
    eff_key = target["api_key"] or api_key
    prov_name = target["provider_name"]

    if target["protocol"] == "anthropic":
        yield from _stream_anthropic_messages(
            messages,
            base_url=target["base_url"],
            provider_id=target["provider"],
            provider_name=prov_name,
            model=eff_model,
            api_key=eff_key,
            cancel_event=cancel_event,
            reasoning_effort=reasoning_effort,
        )
        return

    raw_tools = get_active_agent_tools()
    tools = _prepare_openai_tools(raw_tools, provider=target["provider"], base_url=target["base_url"]) if raw_tools else []
    eff_reasoning = (reasoning_effort or "auto").strip().lower()
    deepseek_thinking_enabled = (
        (target["provider"] == "deepseek" or "api.deepseek.com" in (target["base_url"] or "").lower())
        and eff_reasoning in ("low", "medium", "high", "xhigh")
    )
    clean_messages = chat_messages(messages, target, thinking_enabled=deepseek_thinking_enabled)
    chat_urls = _candidate_openai_chat_urls(target["base_url"])
    is_responses_proto = target["protocol"] == "responses"
    responses_url = agent_responses.preferred_url(target, messages, chat_urls) if (tools or is_responses_proto) else ""
    responses_urls = _candidate_responses_urls(target["base_url"]) if is_responses_proto else ([responses_url] if responses_url else [])
    if responses_urls:
        payload = agent_responses.build_payload(
            target, messages, tools, reasoning_effort=reasoning_effort
        )
    else:
        payload = {"model": eff_model, "messages": clean_messages, "tools": tools, "stream": True}
        if target["provider"] in ("deepseek", "openai", "openrouter", "qwen", "moonshot", "gemini"):
            payload["stream_options"] = {"include_usage": True}
        if not _omits_sampling_temperature(eff_model):
            payload["temperature"] = 0.2
        _apply_openai_reasoning_effort(
            payload,
            reasoning_effort,
            provider=target["provider"],
            base_url=target["base_url"],
            model=eff_model,
        )

    headers = {"Authorization": f"Bearer {eff_key or 'local'}", "Content-Type": "application/json"}
    if target["provider"] == "openrouter":
        headers["X-Title"] = "Moltskin Studio"

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_map: dict[int, dict[str, str]] = {}
    slot_by_raw_idx: dict[int, int] = {}
    slot_order: dict[int, tuple[int, int]] = {}
    collision_seq_by_raw: dict[int, int] = {}
    last_tool_slot: int | None = None
    usage_in = 0
    usage_out = 0
    cache_read = 0
    cache_write = 0
    finish_reason = ""
    non_sse_lines: list[str] = []

    def _consume_openai_chunk(chunk: Any) -> Iterator[dict[str, Any]]:
        nonlocal usage_in, usage_out, cache_read, cache_write, last_tool_slot, finish_reason
        err_msg = _extract_api_error_message(chunk)
        if err_msg:
            raise AgentError(f"{prov_name} 接口返回错误：{err_msg}")
        if not isinstance(chunk, dict):
            return
        u = chunk.get("usage")
        if isinstance(u, dict):
            if u.get("prompt_tokens") is not None:
                usage_in = _safe_int(u["prompt_tokens"], usage_in)
            if u.get("completion_tokens") is not None:
                usage_out = _safe_int(u["completion_tokens"], usage_out)
            if u.get("prompt_cache_hit_tokens") is not None:
                cache_read = _safe_int(u["prompt_cache_hit_tokens"], cache_read)
            pdet = u.get("prompt_tokens_details")
            if isinstance(pdet, dict):
                if pdet.get("cached_tokens") is not None:
                    cache_read = _safe_int(pdet["cached_tokens"], cache_read)
                if pdet.get("cache_creation_tokens") is not None:
                    cache_write = _safe_int(pdet["cache_creation_tokens"], cache_write)
            if u.get("cache_creation_input_tokens") is not None:
                cache_write = _safe_int(u["cache_creation_input_tokens"], cache_write)
        choices = chunk.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return
        if choices[0].get("finish_reason"):
            finish_reason = str(choices[0]["finish_reason"])
        delta = choices[0].get("delta") or choices[0].get("message") or {}
        if not isinstance(delta, dict):
            return
        chat_context.add_delta(delta)

        r_delta = _extract_reasoning_delta(delta)
        if r_delta:
            reasoning_parts.append(r_delta)
            yield {"type": "reasoning", "delta": r_delta}

        c_delta = _coerce_text_content(delta.get("content"))
        if c_delta:
            content_parts.append(c_delta)
            yield {"type": "text", "delta": c_delta}

        delta_tcs = [tc for tc in (delta.get("tool_calls") or []) if isinstance(tc, dict)]
        for tc_pos, tc in enumerate(delta_tcs):
            raw_idx = tc.get("index")
            raw_i = _safe_int(raw_idx, -1) if raw_idx is not None else None
            if raw_i == -1:
                raw_i = None
            tc_id = str(tc.get("id") or "").strip()

            if tc_id:
                existing_slot = next((k for k, v in tool_map.items() if v.get("id") == tc_id), None)
                if existing_slot is not None:
                    idx = existing_slot
                elif raw_i is not None:
                    mapped = slot_by_raw_idx.get(raw_i)
                    if mapped is not None and not tool_map[mapped].get("id"):
                        idx = mapped
                    else:
                        # Gemini / Ollama / relays may emit parallel tool calls all with index=0
                        # and distinct IDs; allocate a fresh slot instead of merging them.
                        idx = len(tool_map)
                        seq = collision_seq_by_raw.get(raw_i, 0)
                        collision_seq_by_raw[raw_i] = seq + 1
                        slot_by_raw_idx[raw_i] = idx
                        slot_order[idx] = (raw_i, seq)
                else:
                    idx = len(tool_map)
                    slot_order[idx] = (idx, 0)
            elif raw_i is not None:
                if raw_i in slot_by_raw_idx:
                    idx = slot_by_raw_idx[raw_i]
                else:
                    idx = len(tool_map)
                    seq = collision_seq_by_raw.get(raw_i, 0)
                    collision_seq_by_raw[raw_i] = seq + 1
                    slot_by_raw_idx[raw_i] = idx
                    slot_order[idx] = (raw_i, seq)
            elif len(delta_tcs) == 1 and last_tool_slot is not None:
                idx = last_tool_slot
            else:
                idx = tc_pos
                slot_order.setdefault(idx, (idx, 0))

            last_tool_slot = idx
            chat_context.add_tool_delta(idx, tc)
            entry = tool_map.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            if tc_id:
                entry["id"] = tc_id
            fn = tc.get("function") or {}
            if isinstance(fn, dict):
                incoming_name = fn.get("name")
                if isinstance(incoming_name, str) and incoming_name:
                    if not entry["name"]:
                        entry["name"] = incoming_name
                    elif incoming_name == entry["name"] or entry["arguments"]:
                        # Gateways like DashScope/GLM/Ollama often repeat the full tool name
                        # on subsequent chunks; avoid concatenating it into `foo` + `foo`.
                        pass
                    else:
                        entry["name"] += incoming_name
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    entry["arguments"] = json.dumps(raw_args, ensure_ascii=False)
                elif isinstance(raw_args, str) and raw_args:
                    if (
                        entry["arguments"]
                        and raw_args == entry["arguments"]
                        and entry["arguments"].lstrip().startswith("{")
                    ):
                        try:
                            json.loads(entry["arguments"])
                        except ValueError:
                            entry["arguments"] += raw_args
                    else:
                        entry["arguments"] += raw_args

    def _consume_sse_lines(lines: Iterator[str]) -> Iterator[dict[str, Any]]:
        for data_str in _iter_sse_data_frames(lines, cancel_event=cancel_event, non_sse_lines=non_sse_lines):
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            yield from _consume_openai_chunk(chunk)

    def _consume_ndjson_lines(lines: Iterator[str]) -> Iterator[dict[str, Any]]:
        for raw_line in lines:
            if cancel_event.is_set():
                raise AgentError("已手动停止当前 Agent 任务")
            s = raw_line.strip()
            if not s:
                continue
            if s.startswith("data:"):
                s = s[5:].strip()
            if not s or s == "[DONE]":
                continue
            try:
                chunk = json.loads(s)
            except json.JSONDecodeError:
                if len(non_sse_lines) < 16:
                    non_sse_lines.append(s)
                continue
            yield from _consume_openai_chunk(chunk)

    stripped_compat_keys: set[str] = set()
    for attempt in range(len(_hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)) + 1):
        chat_context = ChatToolContext()
        content_parts.clear()
        reasoning_parts.clear()
        tool_map.clear()
        slot_by_raw_idx.clear()
        slot_order.clear()
        collision_seq_by_raw.clear()
        last_tool_slot = None
        usage_in = 0
        usage_out = 0
        cache_read = 0
        cache_write = 0
        finish_reason = ""
        non_sse_lines.clear()
        last_status = 0
        retry_after_sec = 0.0
        try:
            with httpx.Client(
                timeout=httpx.Timeout(240.0, connect=15.0, write=30.0, pool=15.0),
                trust_env=_should_trust_env(target["base_url"]),
            ) as client:
                _attach_cancelable_backend(client, cancel_event)
                urls = list(responses_urls) if responses_urls else list(chat_urls)
                while urls:
                    if cancel_event.is_set():
                        raise AgentError("已手动停止当前 Agent 任务")
                    url = urls.pop(0)
                    has_fallback_url = bool(urls)
                    non_sse_lines.clear()
                    with client.stream(
                        "POST",
                        url,
                        headers=headers,
                        json=payload,
                    ) as resp:
                        last_status = resp.status_code
                        retry_after_sec = _parse_retry_after(resp)
                        if 300 <= resp.status_code < 400:
                            loc = resp.headers.get("location") or ""
                            raise AgentError(
                                f"{prov_name} 接口发生重定向 (HTTP {resp.status_code})，请更新 Base URL 为：{loc or '目标地址'}"
                            )
                        if resp.status_code >= 400:
                            if has_fallback_url and resp.status_code in (404, 405):
                                resp.read()
                                continue
                            raw_err = resp.read().decode("utf-8", errors="replace")
                            msg = _parse_http_error_detail(raw_err)
                            low_msg = msg.lower()
                            if (
                                resp.status_code == 400
                                and not responses_urls
                                and "stream_options" in payload
                                and "stream_options" not in stripped_compat_keys
                                and "stream_options" in low_msg
                            ):
                                stripped_compat_keys.add("stream_options")
                                payload.pop("stream_options", None)
                                urls.insert(0, url)
                                continue
                            if (
                                resp.status_code == 400
                                and not responses_urls
                                and "temperature" in payload
                                and "temperature" not in stripped_compat_keys
                                and "temperature" in low_msg
                            ):
                                stripped_compat_keys.add("temperature")
                                payload.pop("temperature", None)
                                urls.insert(0, url)
                                continue
                            if (
                                resp.status_code == 400 and tools and not responses_urls
                                and agent_responses.is_tool_reasoning_conflict(msg)
                            ):
                                responses_url = agent_responses.responses_url(url)
                                responses_urls = [responses_url]
                                urls = [responses_url]
                                payload = agent_responses.build_payload(
                                    target, messages, tools, reasoning_effort=reasoning_effort
                                )
                                continue
                            # Graceful strip (1): unverified OpenAI orgs or relays rejecting reasoning.summary
                            if (
                                resp.status_code == 400
                                and "_stripped_reasoning_summary" not in stripped_compat_keys
                                and isinstance(payload.get("reasoning"), dict)
                                and "summary" in payload["reasoning"]
                                and any(tok in low_msg for tok in _REASONING_SUMMARY_ERR_TOKENS)
                            ):
                                stripped_compat_keys.add("_stripped_reasoning_summary")
                                new_reasoning = {k: v for k, v in payload["reasoning"].items() if k != "summary"}
                                if new_reasoning:
                                    payload["reasoning"] = new_reasoning
                                else:
                                    payload.pop("reasoning", None)
                                urls.insert(0, url)
                                continue
                            # Graceful downgrade (2): xhigh -> high when upstream only accepts up to high
                            if (
                                resp.status_code == 400
                                and "_downgraded_xhigh" not in stripped_compat_keys
                                and (
                                    payload.get("reasoning_effort") == "xhigh"
                                    or (isinstance(payload.get("reasoning"), dict) and payload["reasoning"].get("effort") == "xhigh")
                                )
                                and any(tok in low_msg for tok in _REASONING_ERR_TOKENS)
                            ):
                                stripped_compat_keys.add("_downgraded_xhigh")
                                if payload.get("reasoning_effort") == "xhigh":
                                    payload["reasoning_effort"] = "high"
                                if isinstance(payload.get("reasoning"), dict) and payload["reasoning"].get("effort") == "xhigh":
                                    payload["reasoning"] = {**payload["reasoning"], "effort": "high"}
                                urls.insert(0, url)
                                continue
                            # Graceful strip (3): generic reasoning error on Responses -> drop summary first, keep effort
                            if (
                                resp.status_code == 400
                                and "_stripped_reasoning_summary" not in stripped_compat_keys
                                and isinstance(payload.get("reasoning"), dict)
                                and "summary" in payload["reasoning"]
                                and any(tok in low_msg for tok in _REASONING_ERR_TOKENS)
                            ):
                                stripped_compat_keys.add("_stripped_reasoning_summary")
                                new_reasoning = {k: v for k, v in payload["reasoning"].items() if k != "summary"}
                                if new_reasoning:
                                    payload["reasoning"] = new_reasoning
                                else:
                                    payload.pop("reasoning", None)
                                urls.insert(0, url)
                                continue
                            # Graceful strip (4): DeepSeek / Volcengine combo thinking + reasoning_effort -> keep one before stripping both
                            if (
                                resp.status_code == 400
                                and "_stripped_combo_reasoning_effort" not in stripped_compat_keys
                                and "thinking" in payload
                                and "reasoning_effort" in payload
                                and any(tok in low_msg for tok in _REASONING_ERR_TOKENS)
                            ):
                                stripped_compat_keys.add("_stripped_combo_reasoning_effort")
                                if "thinking" in low_msg and "reasoning_effort" not in low_msg:
                                    payload.pop("thinking", None)
                                else:
                                    payload.pop("reasoning_effort", None)
                                urls.insert(0, url)
                                continue
                            # Graceful strip (5): non-reasoning models/relays reject reasoning params with HTTP 400
                            if (
                                resp.status_code == 400
                                and "_reasoning" not in stripped_compat_keys
                                and any(k in payload for k in _REASONING_PAYLOAD_KEYS)
                                and any(tok in low_msg for tok in _REASONING_ERR_TOKENS)
                            ):
                                stripped_compat_keys.add("_reasoning")
                                for rk in _REASONING_PAYLOAD_KEYS:
                                    payload.pop(rk, None)
                                urls.insert(0, url)
                                continue
                            raise AgentError(f"{prov_name} API 错误 (HTTP {resp.status_code})：{msg}")

                        if responses_urls:
                            r_ctype = (resp.headers.get("content-type") or "").lower()
                            if has_fallback_url and "text/html" in r_ctype:
                                resp.read()
                                continue
                            for event in agent_responses.stream_response(resp, target, clean_messages, cancel_event):
                                if event["type"] == "text":
                                    content_parts.append(event["delta"])
                                elif event["type"] == "reasoning":
                                    reasoning_parts.append(event["delta"])
                                yield event
                            return

                        ctype = (resp.headers.get("content-type") or "").lower()
                        if "text/event-stream" in ctype:
                            yield from _consume_sse_lines(resp.iter_lines())
                            break
                        if "ndjson" in ctype:
                            yield from _consume_ndjson_lines(resp.iter_lines())
                            break

                        raw_body = resp.read().decode("utf-8", errors="replace").strip()
                        low_head = raw_body[:64].lower()
                        if "text/html" in ctype or low_head.startswith(("<!doctype", "<html")):
                            if has_fallback_url:
                                continue
                            raise AgentError(
                                f"{prov_name} 接口返回了 HTML 网页而非 OpenAI 对话格式（请检查 Base URL 是否缺少 /v1）：{raw_body[:160]}"
                            )
                        if raw_body.startswith(("{", "[")):
                            try:
                                parsed_obj = json.loads(raw_body)
                            except ValueError:
                                # Could be NDJSON returned with text/plain or application/json
                                if "\n{" in raw_body:
                                    yield from _consume_ndjson_lines(iter(raw_body.splitlines()))
                                    break
                                raise AgentError(f"{prov_name} 返回了无法解析的 JSON 响应：{raw_body[:180]}")
                            err_msg = _extract_api_error_message(parsed_obj)
                            if err_msg:
                                raise AgentError(f"{prov_name} API 错误：{err_msg}")
                            if isinstance(parsed_obj, dict) and isinstance(parsed_obj.get("choices"), list) and parsed_obj["choices"]:
                                yield from _consume_openai_chunk(parsed_obj)
                                break
                            raise AgentError(f"{prov_name} 返回了非标准 JSON 响应（缺少 choices 字段）：{raw_body[:200]}")
                        if "data:" in raw_body:
                            yield from _consume_sse_lines(iter(raw_body.splitlines()))
                            break
                        if has_fallback_url:
                            continue
                        raise AgentError(
                            f"{prov_name} 接口返回了非 OpenAI 对话格式（HTTP {resp.status_code}，{ctype or 'unknown'}）：{raw_body[:180]}"
                        )
            if not content_parts and not reasoning_parts and not tool_map and non_sse_lines:
                raw_fallback = "\n".join(non_sse_lines).strip()
                if raw_fallback.startswith(("{", "[")):
                    try:
                        parsed_fb = json.loads(raw_fallback)
                    except ValueError:
                        parsed_fb = None
                    if parsed_fb is not None:
                        yield from _consume_openai_chunk(parsed_fb)
            if not content_parts and not reasoning_parts and not any(v.get("name", "").strip() for v in tool_map.values()):
                delays = _hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)
                if attempt < len(delays) and not cancel_event.is_set() and not non_sse_lines:
                    if cancel_event.wait(max(delays[attempt], retry_after_sec)):
                        raise AgentError("已手动停止当前 Agent 任务")
                    continue
            break
        except httpx.HTTPError as exc:
            if cancel_event.is_set():
                raise AgentError("已手动停止当前 Agent 任务") from exc
            delays = _hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)
            can_retry = (
                attempt < len(delays)
                and not content_parts
                and not tool_map
                and not cancel_event.is_set()
            )
            if can_retry:
                if cancel_event.wait(max(delays[attempt], retry_after_sec)):
                    raise AgentError("已手动停止当前 Agent 任务") from exc
                continue
            raise AgentError(f"网络请求 {prov_name} 失败：{exc}") from exc
        except AgentError as exc:
            delays = _hook("_TRANSIENT_RETRY_DELAYS", _TRANSIENT_RETRY_DELAYS)
            can_retry = (
                attempt < len(delays)
                and not content_parts
                and not tool_map
                and not cancel_event.is_set()
                and _is_transient_upstream_error(str(exc), last_status)
            )
            if can_retry:
                if cancel_event.wait(max(delays[attempt], retry_after_sec)):
                    raise AgentError("已手动停止当前 Agent 任务") from exc
                continue
            raise

    ordered_slots = sorted(tool_map, key=lambda s: slot_order.get(s, (s, 0)))
    tool_calls_out: list[dict[str, Any]] = []
    valid_slots: list[int] = []
    for idx in ordered_slots:
        item = tool_map[idx]
        if not str(item.get("name") or "").strip():
            continue
        raw_arg_s = item["arguments"] or "{}"
        if finish_reason == "length":
            try:
                json.loads(raw_arg_s)
            except ValueError as exc:
                raise AgentError(f"{prov_name}（{eff_model}）输出达到长度上限导致工具参数截断，请缩短输入或重试") from exc
        valid_slots.append(idx)
        tool_calls_out.append(
            {
                "id": item["id"] or f"call_{uuid.uuid4().hex[:10]}",
                "type": "function",
                "function": {"name": item["name"], "arguments": raw_arg_s},
            }
        )

    if not content_parts and not reasoning_parts and not tool_calls_out:
        sample = " ".join(non_sse_lines)[:200].strip()
        extra = (
            f"；响应片段：{sample}"
            if sample
            else "（上游返回了空内容；常见原因：Base URL 路径有误、该模型不支持工具调用 tools 或上游流中断）"
        )
        raise AgentError(f"{prov_name}（{eff_model}）未返回任何有效内容{extra}")

    assistant_msg: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts) if content_parts else "",
    }
    if tool_calls_out:
        assistant_msg["tool_calls"] = tool_calls_out

    record_token_usage(
        prov_name,
        eff_model,
        usage_in or _estimate_tokens(clean_messages),
        usage_out or _estimate_tokens(assistant_msg),
    )
    chat_context.attach(
        assistant_msg,
        target,
        valid_slots,
        reasoning_parts,
        thinking_enabled=deepseek_thinking_enabled,
    )
    yield {
        "type": "_assistant_done",
        "message": assistant_msg,
        "usage": {
            "input_tokens": usage_in,
            "output_tokens": usage_out,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
        },
    }


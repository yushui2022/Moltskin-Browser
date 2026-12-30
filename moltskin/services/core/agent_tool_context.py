"""Provider-specific state needed to continue a tool call in a live session."""

from __future__ import annotations

import json
import re
from typing import Any


LIVE_FIELDS = frozenset({"_responses", "_chat_context", "_anthropic_context"})


def _requires_reasoning_content(model_name: str) -> bool:
    leaf = (model_name or "").strip().lower().rsplit("/", 1)[-1]
    return (
        "reasoner" in leaf
        or leaf.startswith(("deepseek-r1", "deepseek-v3.2", "deepseek-v3-2", "deepseek-v4", "qwq"))
        or bool(re.match(r"^kimi-k(?:2[.-][5-9]|2-thinking|3)(?:[.-]|$)", leaf))
        or bool(re.match(r"^glm-(?:4\.[5-9]|5)(?:[.-]|$)", leaf))
    )


def _is_gemini_thought_sig_target(target: dict[str, str]) -> bool:
    prov = (target.get("provider") or "").strip().lower()
    base = (target.get("base_url") or "").strip().lower()
    leaf = (target.get("model") or "").strip().lower().rsplit("/", 1)[-1]
    is_gemini_host = prov == "gemini" or "generativelanguage.googleapis.com" in base
    return is_gemini_host and bool(re.match(r"^gemini-(?:2\.5|3)(?:[.-]|$)", leaf))


def source_key(target: dict[str, str]) -> tuple[str, str, str]:
    return target["provider"], target["base_url"], target["model"]


def chat_messages(
    messages: list[dict[str, Any]],
    target: dict[str, str],
    *,
    thinking_enabled: bool = False,
) -> list[dict[str, Any]]:
    """Attach opaque state only to the original provider's own wire messages.

    For historical tool-call turns reloaded from SQLite (where ``_chat_context`` was
    stripped on persistence), synthesize minimal reload-safe compatibility markers
    so thinking models (DeepSeek/Kimi/GLM/QwQ) and Gemini 2.5/3 do not reject the
    continued conversation with HTTP 400.
    """
    source = source_key(target)
    needs_reasoning_reload = thinking_enabled or _requires_reasoning_content(target.get("model", ""))
    needs_gemini_sig_reload = _is_gemini_thought_sig_target(target)
    wire = []
    for msg in messages:
        clean = {
            k: v
            for k, v in msg.items()
            if k not in LIVE_FIELDS and k not in ("attachments", "reasoning_content", "_synthetic_resume")
        }
        has_live_ctx = "_chat_context" in msg
        context = msg.get("_chat_context")
        if context and context["source"] == source:
            clean.update(context["fields"])
            signatures = context["signatures"]
            if signatures and clean.get("tool_calls"):
                clean["tool_calls"] = [
                    {**call, "extra_content": {"google": {"thought_signature": signatures[call["id"]]}}}
                    if call["id"] in signatures
                    else call
                    for call in clean["tool_calls"]
                ]
        elif not has_live_ctx and clean.get("role") == "assistant" and clean.get("tool_calls"):
            # Reloaded from persistent DB without live provider state:
            if needs_reasoning_reload:
                clean.setdefault("reasoning_content", "")
            if needs_gemini_sig_reload:
                tcs = list(clean["tool_calls"])
                if tcs and isinstance(tcs[0], dict):
                    first_extra = tcs[0].get("extra_content")
                    has_sig = isinstance(first_extra, dict) and isinstance(first_extra.get("google"), dict) and bool(
                        first_extra["google"].get("thought_signature")
                    )
                    if not has_sig:
                        tcs[0] = {
                            **tcs[0],
                            "extra_content": {"google": {"thought_signature": "skip_thought_signature_validator"}},
                        }
                        clean["tool_calls"] = tcs
        wire.append(clean)
    return wire


class ChatToolContext:
    """Accumulate only the Chat Completions extensions required for replay."""

    def __init__(self) -> None:
        self._parts: dict[str, list[str]] = {}
        self._details: list[dict[str, Any]] = []
        self._signatures: dict[int, str] = {}

    def add_delta(self, delta: dict[str, Any]) -> None:
        for key in ("reasoning_content", "encrypted_content"):
            if isinstance(delta.get(key), str):
                self._parts.setdefault(key, []).append(delta[key])
        # OpenRouter can fragment one indexed block across several SSE events.
        for part in delta.get("reasoning_details") or []:
            if not isinstance(part, dict):
                continue
            index = part.get("index")
            previous = next((p for p in self._details if p.get("index") == index), None) if index is not None else None
            if previous is None:
                self._details.append(dict(part))
                continue
            for key, value in part.items():
                if key in ("text", "summary", "data", "signature") and isinstance(value, str):
                    previous[key] = (previous.get(key) or "") + value
                elif value is not None:
                    previous[key] = value

    def add_tool_delta(self, index: int, call: dict[str, Any]) -> None:
        extra = call.get("extra_content")
        google = extra.get("google") if isinstance(extra, dict) else None
        signature = google.get("thought_signature") if isinstance(google, dict) else None
        if isinstance(signature, str) and signature:
            self._signatures[index] = signature

    def attach(
        self,
        message: dict[str, Any],
        target: dict[str, str],
        call_indices: list[int],
        reasoning_parts: list[str],
        *,
        thinking_enabled: bool = False,
    ) -> None:
        fields: dict[str, Any] = {key: "".join(parts) for key, parts in self._parts.items()}
        if self._details:
            fields["reasoning_details"] = self._details
        if thinking_enabled or _requires_reasoning_content(target["model"]):
            if reasoning_parts:
                fields.setdefault("reasoning_content", "".join(reasoning_parts))
            elif message.get("tool_calls"):
                fields.setdefault("reasoning_content", "")
        signatures = {
            call["id"]: self._signatures[idx]
            for idx, call in zip(call_indices, message.get("tool_calls", []))
            if idx in self._signatures
        }
        if fields or signatures:
            message["_chat_context"] = {"source": source_key(target), "fields": fields, "signatures": signatures}


class AnthropicToolContext:
    """Keep signed blocks alongside their original interleaved text and tool uses."""

    def __init__(self) -> None:
        self.blocks: dict[int, dict[str, Any]] = {}

    def add_delta(self, index: int, delta: dict[str, Any]) -> None:
        kind = delta.get("type")
        if index not in self.blocks or kind not in ("thinking_delta", "signature_delta", "text_delta"):
            return
        field = kind.removesuffix("_delta")
        value = delta.get(field)
        if isinstance(value, str):
            block = self.blocks[index]
            block[field] = (block.get(field) or "") + value

    def attach(self, message: dict[str, Any], source: tuple[str, str, str], calls: dict[int, dict[str, str]]) -> None:
        if not any(block.get("type") in ("thinking", "redacted_thinking") for block in self.blocks.values()):
            return
        for index, call in calls.items():
            try:
                self.blocks[index]["input"] = json.loads(call["arguments"] or "{}")
            except ValueError:
                return
            self.blocks[index]["id"] = call["id"]
        blocks = [
            self.blocks[i]
            for i in sorted(self.blocks)
            if not (self.blocks[i].get("type") == "text" and not str(self.blocks[i].get("text") or ""))
        ]
        message["_anthropic_context"] = {"source": source, "blocks": blocks}

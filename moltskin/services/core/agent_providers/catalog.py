"""LLM provider catalog, preset registry, shared vault lock, and URL/secret helpers."""

from __future__ import annotations

import functools
import ipaddress
import re
import sys
import threading
from typing import Any
from urllib.parse import urlparse

# Serializes read-modify-write cycles on the single encrypted provider vault setting so
# concurrent speed tests / saves never clobber each other's telemetry or credentials.
_VAULT_LOCK = threading.RLock()
_TELEMETRY_KEYS = ("last_latency_ms", "last_test_ok", "last_test_at", "last_test_error")


def _vault_locked(fn):
    @functools.wraps(fn)
    def _wrapper(*args, **kwargs):
        with _VAULT_LOCK:
            return fn(*args, **kwargs)

    return _wrapper


def _facade(name: str, default: Any) -> Any:
    pkg = sys.modules.get("moltskin.services.core.agent_providers")
    return getattr(pkg, name, default) if pkg is not None else default


DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_MODELS = ("deepseek-chat", "deepseek-flash", "deepseek-reasoner", "deepseek-v4-pro")
AGENT_MODES = ("confirm_account", "confirm_publish", "auto")
AGENT_INPUT_MODES = ("auto", "fast", "human")
AGENT_REASONING_EFFORTS = ("auto", "off", "low", "medium", "high", "xhigh")
DEFAULT_REASONING_EFFORT = "auto"
VALID_PROTOCOLS = ("openai", "responses", "anthropic")
# 0 means unlimited tool rounds per turn (protected by loop/stall circuit breakers & rolling compaction).
DEFAULT_MAX_TOOL_ROUNDS = 0
MIN_MAX_TOOL_ROUNDS = 5
MAX_MAX_TOOL_ROUNDS = 500
_CUSTOM_PROVIDER_ID_RE = re.compile(r"^custom_[a-z0-9]{6,16}$")
_MAX_CUSTOM_PROVIDERS = 30

SETTING_API_KEY = "agent_deepseek_key"
SETTING_MODEL = "agent_deepseek_model"
SETTING_MODE = "agent_default_mode"
SETTING_INPUT_MODE = "agent_default_input_mode"
SETTING_MAX_TOOL_ROUNDS = "agent_max_tool_rounds"
SETTING_REASONING_EFFORT = "agent_reasoning_effort"
SETTING_PROVIDER = "agent_active_provider"
SETTING_PROVIDER_VAULT = "agent_provider_profiles"

_UNLIMITED_ROUND_ALIASES = frozenset({"0", "unlimited", "infinite", "inf", "none", "off", "无限", "不限"})
_REASONING_EFFORT_ALIASES: dict[str, str] = {
    "": "auto",
    "auto": "auto",
    "default": "auto",
    "自动": "auto",
    "默认": "auto",
    "off": "off",
    "none": "off",
    "disabled": "off",
    "disable": "off",
    "关闭": "off",
    "low": "low",
    "minimal": "low",
    "低": "low",
    "medium": "medium",
    "med": "medium",
    "mid": "medium",
    "normal": "medium",
    "中": "medium",
    "high": "high",
    "高": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
    "very_high": "xhigh",
    "very-high": "xhigh",
    "extreme": "xhigh",
    "极高": "xhigh",
}


def normalize_max_tool_rounds(
    raw: Any,
    *,
    default: int = DEFAULT_MAX_TOOL_ROUNDS,
    strict: bool = False,
) -> int:
    """Validate or clamp Side Agent max tool rounds per turn (0 = unlimited, or 5..500; default 0)."""
    err_msg = f"单轮最大工具执行轮次需为 0（无限轮）或 {MIN_MAX_TOOL_ROUNDS}–{MAX_MAX_TOOL_ROUNDS} 之间的整数"
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if strict:
            raise ValueError(err_msg)
        return default
    if isinstance(raw, bool):
        if strict:
            raise ValueError(err_msg)
        return default
    if isinstance(raw, str) and raw.strip().lower() in _UNLIMITED_ROUND_ALIASES:
        return 0
    try:
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError("non-integer")
        val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError(err_msg) from exc
        return default
    if val == 0:
        return 0
    if val < MIN_MAX_TOOL_ROUNDS or val > MAX_MAX_TOOL_ROUNDS:
        if strict:
            raise ValueError(f"单轮最大工具执行轮次需为 0（无限轮）或 {MIN_MAX_TOOL_ROUNDS}–{MAX_MAX_TOOL_ROUNDS} 轮之间")
        if val < 0:
            return default
        return max(MIN_MAX_TOOL_ROUNDS, min(MAX_MAX_TOOL_ROUNDS, val))
    return val


def normalize_reasoning_effort(
    raw: Any,
    *,
    default: str = DEFAULT_REASONING_EFFORT,
    strict: bool = False,
) -> str:
    """Validate or normalize Side Agent reasoning effort (`auto` | `off` | `low` | `medium` | `high` | `xhigh`)."""
    if raw is None:
        if strict:
            raise ValueError("不支持的推理强度档位，可选：auto / off / low / medium / high / xhigh")
        return default
    if isinstance(raw, bool):
        if strict:
            raise ValueError("不支持的推理强度档位，可选：auto / off / low / medium / high / xhigh")
        return default
    key = str(raw).strip().lower()
    mapped = _REASONING_EFFORT_ALIASES.get(key)
    if mapped in AGENT_REASONING_EFFORTS:
        return mapped
    if strict:
        raise ValueError(f"不支持的推理强度档位：{raw!r}（可选：auto / off / low / medium / high / xhigh）")
    return default

AGENT_PROVIDERS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "protocol": "openai",
        "default_base_url": "https://api.deepseek.com",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "deepseek-chat", "label": "DeepSeek Chat (V4.1 Flash)"},
            {"id": "deepseek-flash", "label": "DeepSeek Flash (视觉)"},
            {"id": "deepseek-reasoner", "label": "DeepSeek Reasoner (思考)"},
            {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro"},
        ],
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "protocol": "openai",
        "default_base_url": "https://api.openai.com/v1",
        "key_placeholder": "sk-proj-…",
        "models": [
            {"id": "gpt-4.1", "label": "GPT-4.1"},
            {"id": "gpt-4.1-mini", "label": "GPT-4.1 Mini"},
            {"id": "gpt-4o", "label": "GPT-4o"},
            {"id": "o4-mini", "label": "o4-mini"},
        ],
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "protocol": "anthropic",
        "default_base_url": "https://api.anthropic.com/v1",
        "key_placeholder": "sk-ant-…",
        "models": [
            {"id": "claude-sonnet-4-20250514", "label": "Claude Sonnet 4"},
            {"id": "claude-3-7-sonnet-latest", "label": "Claude 3.7 Sonnet"},
            {"id": "claude-3-5-haiku-latest", "label": "Claude 3.5 Haiku"},
        ],
    },
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini",
        "protocol": "openai",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_placeholder": "AIzaSy…",
        "models": [
            {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
            {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
        ],
    },
    "qwen": {
        "id": "qwen",
        "name": "通义千问 (百炼)",
        "protocol": "openai",
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "qwen-plus", "label": "Qwen-Plus"},
            {"id": "qwen-max", "label": "Qwen-Max"},
            {"id": "qwen-vl-max", "label": "Qwen-VL-Max (视觉)"},
            {"id": "qwen3-235b-a22b", "label": "Qwen3-235B"},
        ],
    },
    "volcengine": {
        "id": "volcengine",
        "name": "火山方舟 (豆包)",
        "protocol": "openai",
        "default_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "key_placeholder": "API Key…",
        "models": [
            {"id": "doubao-seed-1-6-250615", "label": "Doubao Seed 1.6"},
            {"id": "doubao-1-5-pro-32k-250115", "label": "Doubao 1.5 Pro"},
        ],
    },
    "moonshot": {
        "id": "moonshot",
        "name": "Moonshot (Kimi)",
        "protocol": "openai",
        "default_base_url": "https://api.moonshot.cn/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "kimi-k2-0711-preview", "label": "Kimi K2"},
            {"id": "kimi-latest", "label": "Kimi Latest (视觉)"},
            {"id": "moonshot-v1-128k", "label": "Moonshot v1 128K"},
        ],
    },
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "protocol": "openai",
        "default_base_url": "https://openrouter.ai/api/v1",
        "key_placeholder": "sk-or-v1-…",
        "models": [
            {"id": "anthropic/claude-sonnet-4", "label": "Claude Sonnet 4 · OR"},
            {"id": "openai/gpt-4.1", "label": "GPT-4.1 · OR"},
            {"id": "google/gemini-2.5-pro", "label": "Gemini 2.5 Pro · OR"},
            {"id": "deepseek/deepseek-chat-v3-0324", "label": "DeepSeek V3 · OR"},
        ],
    },
    "custom": {
        "id": "custom",
        "name": "自定义兼容接口",
        "badge": "API",
        "category": "custom",
        "protocol": "openai",
        "default_base_url": "https://api.openai.com/v1",
        "key_placeholder": "sk-…（本地 Ollama 可填 local）",
        "models": [
            {"id": "gpt-4o-mini", "label": "gpt-4o-mini (示例)"},
        ],
    },
}

_BUILTIN_BADGES: dict[str, tuple[str, str]] = {
    "deepseek": ("DS", "official"),
    "openai": ("OA", "official"),
    "anthropic": ("AN", "official"),
    "gemini": ("GM", "official"),
    "qwen": ("QW", "official"),
    "volcengine": ("VB", "official"),
    "moonshot": ("KM", "official"),
    "openrouter": ("OR", "relay"),
    "custom": ("API", "custom"),
}

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "deepseek",
        "builtin_id": "deepseek",
        "category": "official",
        "badge": "DS",
        "name": "DeepSeek",
        "desc": "官方直连 · Chat / Flash 视觉 / Reasoner",
        "protocol": "openai",
        "default_base_url": "https://api.deepseek.com",
        "key_placeholder": "sk-…",
        "models": AGENT_PROVIDERS["deepseek"]["models"],
    },
    {
        "id": "openai",
        "builtin_id": "openai",
        "category": "official",
        "badge": "OA",
        "name": "OpenAI",
        "desc": "官方直连 · GPT-4.1 / GPT-4o / o4-mini",
        "protocol": "openai",
        "default_base_url": "https://api.openai.com/v1",
        "key_placeholder": "sk-proj-…",
        "models": AGENT_PROVIDERS["openai"]["models"],
    },
    {
        "id": "anthropic",
        "builtin_id": "anthropic",
        "category": "official",
        "badge": "AN",
        "name": "Anthropic Claude",
        "desc": "官方 Messages 原生协议 · Claude Sonnet 4",
        "protocol": "anthropic",
        "default_base_url": "https://api.anthropic.com/v1",
        "key_placeholder": "sk-ant-…",
        "models": AGENT_PROVIDERS["anthropic"]["models"],
    },
    {
        "id": "gemini",
        "builtin_id": "gemini",
        "category": "official",
        "badge": "GM",
        "name": "Google Gemini",
        "desc": "官方兼容接口 · Gemini 2.5 Flash / Pro",
        "protocol": "openai",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_placeholder": "AIzaSy…",
        "models": AGENT_PROVIDERS["gemini"]["models"],
    },
    {
        "id": "qwen",
        "builtin_id": "qwen",
        "category": "official",
        "badge": "QW",
        "name": "通义千问 (百炼)",
        "desc": "阿里云百炼 · Qwen-Max / VL-Max / Qwen3",
        "protocol": "openai",
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "key_placeholder": "sk-…",
        "models": AGENT_PROVIDERS["qwen"]["models"],
    },
    {
        "id": "volcengine",
        "builtin_id": "volcengine",
        "category": "official",
        "badge": "VB",
        "name": "火山方舟 (豆包)",
        "desc": "字节火山引擎 · Doubao Seed 1.6 / Pro",
        "protocol": "openai",
        "default_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "key_placeholder": "API Key…",
        "models": AGENT_PROVIDERS["volcengine"]["models"],
    },
    {
        "id": "moonshot",
        "builtin_id": "moonshot",
        "category": "official",
        "badge": "KM",
        "name": "Moonshot (Kimi)",
        "desc": "月之暗面官方 · Kimi K2 / Kimi 视觉",
        "protocol": "openai",
        "default_base_url": "https://api.moonshot.cn/v1",
        "key_placeholder": "sk-…",
        "models": AGENT_PROVIDERS["moonshot"]["models"],
    },
    {
        "id": "zhipu",
        "builtin_id": "",
        "category": "official",
        "badge": "ZP",
        "name": "智谱 GLM",
        "desc": "BigModel 官方 · GLM-4.5 / GLM-4V-Plus",
        "protocol": "openai",
        "default_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "key_placeholder": "智谱 API Key…",
        "models": [
            {"id": "glm-4.5", "label": "GLM-4.5"},
            {"id": "glm-4.5-air", "label": "GLM-4.5 Air"},
            {"id": "glm-4v-plus", "label": "GLM-4V Plus (视觉)"},
        ],
    },
    {
        "id": "xai",
        "builtin_id": "",
        "category": "official",
        "badge": "XA",
        "name": "xAI Grok",
        "desc": "xAI 官方直连 · Grok-3 / Grok-3 Mini",
        "protocol": "openai",
        "default_base_url": "https://api.x.ai/v1",
        "key_placeholder": "xai-…",
        "models": [
            {"id": "grok-3", "label": "Grok 3"},
            {"id": "grok-3-mini", "label": "Grok 3 Mini"},
            {"id": "grok-2-vision-1212", "label": "Grok 2 Vision (视觉)"},
        ],
    },
    {
        "id": "openrouter",
        "builtin_id": "openrouter",
        "category": "relay",
        "badge": "OR",
        "name": "OpenRouter",
        "desc": "全球多模型统一路由 · Claude / GPT / Gemini",
        "protocol": "openai",
        "default_base_url": "https://openrouter.ai/api/v1",
        "key_placeholder": "sk-or-v1-…",
        "models": AGENT_PROVIDERS["openrouter"]["models"],
    },
    {
        "id": "siliconflow",
        "builtin_id": "",
        "category": "relay",
        "badge": "SF",
        "name": "SiliconFlow (硅基流动)",
        "desc": "国内高速聚合 · DeepSeek V3/R1 / Qwen-VL",
        "protocol": "openai",
        "default_base_url": "https://api.siliconflow.cn/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "deepseek-ai/DeepSeek-V3", "label": "DeepSeek-V3 · SF"},
            {"id": "deepseek-ai/DeepSeek-R1", "label": "DeepSeek-R1 · SF"},
            {"id": "Qwen/Qwen2.5-VL-72B-Instruct", "label": "Qwen2.5-VL-72B (视觉)"},
        ],
    },
    {
        "id": "aihubmix",
        "builtin_id": "",
        "category": "relay",
        "badge": "AH",
        "name": "AIHubMix",
        "desc": "全模型企业级聚合中转 · 支持一键拉取列表",
        "protocol": "openai",
        "default_base_url": "https://aihubmix.com/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "claude-sonnet-4-20250514", "label": "Claude Sonnet 4"},
            {"id": "gpt-4.1", "label": "GPT-4.1"},
            {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
            {"id": "deepseek-v3", "label": "DeepSeek V3"},
        ],
    },
    {
        "id": "302ai",
        "builtin_id": "",
        "category": "relay",
        "badge": "302",
        "name": "302.AI",
        "desc": "按量聚合网关 · GPT / Claude / 视觉模型",
        "protocol": "openai",
        "default_base_url": "https://api.302.ai/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "claude-sonnet-4-20250514", "label": "Claude Sonnet 4"},
            {"id": "gpt-4.1", "label": "GPT-4.1"},
            {"id": "deepseek-chat", "label": "DeepSeek Chat"},
            {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
        ],
    },
    {
        "id": "openai_relay",
        "builtin_id": "",
        "category": "relay",
        "badge": "API",
        "name": "NewAPI / RightCode 中转",
        "desc": "任意 OpenAI 兼容中转站（OneAPI / NewAPI / 自建网关）",
        "protocol": "openai",
        "default_base_url": "",
        "base_url_placeholder": "https://your-relay.example.com/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "gpt-4.1", "label": "GPT-4.1"},
            {"id": "gpt-4.1-mini", "label": "GPT-4.1 Mini"},
            {"id": "claude-sonnet-4-20250514", "label": "Claude Sonnet 4"},
            {"id": "deepseek-chat", "label": "DeepSeek Chat"},
        ],
    },
    {
        "id": "anthropic_relay",
        "builtin_id": "",
        "category": "relay",
        "badge": "CC",
        "name": "Claude Code 原生中转",
        "desc": "Anthropic /v1/messages 原生协议镜像与专属线路",
        "protocol": "anthropic",
        "default_base_url": "",
        "base_url_placeholder": "https://your-claude-relay.example.com/v1",
        "key_placeholder": "sk-ant-…",
        "models": [
            {"id": "claude-sonnet-4-20250514", "label": "Claude Sonnet 4"},
            {"id": "claude-3-7-sonnet-latest", "label": "Claude 3.7 Sonnet"},
            {"id": "claude-3-5-haiku-latest", "label": "Claude 3.5 Haiku"},
        ],
    },
    {
        "id": "openai_responses_relay",
        "builtin_id": "",
        "category": "relay",
        "badge": "RS",
        "name": "OpenAI Responses 中转",
        "desc": "OpenAI /v1/responses 原生协议中转与 GPT-5/6 专属线路",
        "protocol": "responses",
        "default_base_url": "",
        "base_url_placeholder": "https://your-relay.example.com/v1",
        "key_placeholder": "sk-…",
        "models": [
            {"id": "gpt-5.4", "label": "GPT-5.4"},
            {"id": "gpt-5", "label": "GPT-5"},
            {"id": "gpt-4.1", "label": "GPT-4.1"},
            {"id": "o4-mini", "label": "o4-mini"},
        ],
    },
    {
        "id": "ollama",
        "builtin_id": "",
        "category": "local",
        "badge": "OL",
        "name": "Ollama 本地模型",
        "desc": "本机 11434 端口 · 支持免密钥拉取已装模型",
        "protocol": "openai",
        "default_base_url": "http://127.0.0.1:11434/v1",
        "key_placeholder": "ollama（本地默认免密）",
        "default_api_key": "ollama",
        "models": [
            {"id": "qwen2.5:14b", "label": "Qwen 2.5 14B"},
            {"id": "deepseek-r1:14b", "label": "DeepSeek R1 14B"},
            {"id": "llama3.3:latest", "label": "Llama 3.3"},
        ],
    },
    {
        "id": "lmstudio",
        "builtin_id": "",
        "category": "local",
        "badge": "LM",
        "name": "LM Studio 本地服务",
        "desc": "本机 1234 端口 · OpenAI 兼容推理服务",
        "protocol": "openai",
        "default_base_url": "http://127.0.0.1:1234/v1",
        "key_placeholder": "lm-studio（本地默认免密）",
        "default_api_key": "lm-studio",
        "models": [
            {"id": "local-model", "label": "Local Loaded Model"},
        ],
    },
    {
        "id": "vllm",
        "builtin_id": "",
        "category": "local",
        "badge": "VL",
        "name": "vLLM / SGLang 私有推理",
        "desc": "私有 GPU 推理节点（默认 8000 端口）",
        "protocol": "openai",
        "default_base_url": "http://127.0.0.1:8000/v1",
        "key_placeholder": "EMPTY（或填写网关密钥）",
        "default_api_key": "EMPTY",
        "models": [
            {"id": "Qwen/Qwen2.5-72B-Instruct", "label": "Qwen2.5-72B-Instruct"},
        ],
    },
]
_PRESET_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in PROVIDER_PRESETS}

_NON_CHAT_MODEL_TOKENS = (
    "embed", "whisper", "tts", "dall-e", "dalle", "moderation", "rerank", "audio",
    "transcribe", "image-gen", "gpt-image", "codex", "realtime", "babbage", "davinci", "search-preview",
)


class AgentError(RuntimeError):
    """User-facing Side Agent configuration or runtime error."""


def _mask_secret(raw_key: str) -> str:
    if not raw_key:
        return ""
    return f"{raw_key[:4]}••••{raw_key[-4:]}" if len(raw_key) > 8 else "••••"


def _is_user_custom_provider_id(provider_id: str) -> bool:
    return bool(_CUSTOM_PROVIDER_ID_RE.fullmatch(str(provider_id or "").strip()))


def _is_custom_provider_id(provider_id: str) -> bool:
    pid = str(provider_id or "").strip()
    return pid == "custom" or _is_user_custom_provider_id(pid)


def _editable_protocols(provider_id: str) -> tuple[str, ...]:
    if provider_id == "openai":
        return ("openai", "responses")
    return VALID_PROTOCOLS if _is_custom_provider_id(provider_id) else ()


def _derive_badge(name: str, protocol: str = "openai") -> str:
    clean = (name or "").strip()
    ascii_alnum = "".join(ch for ch in clean if ch.isascii() and ch.isalnum())
    if len(ascii_alnum) >= 2:
        return ascii_alnum[:2].upper()
    if clean:
        return clean[:1].upper()
    if protocol == "anthropic":
        return "CC"
    if protocol == "responses":
        return "RS"
    return "AI"


def _is_local_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _is_private_or_lan_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1", "host.docker.internal"):
        return True
    if host.endswith((".local", ".lan", ".internal", ".home.arpa", ".localhost")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _should_trust_env(base_url: str) -> bool:
    return not _is_private_or_lan_url(base_url)

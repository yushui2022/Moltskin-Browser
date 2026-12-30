"""Smart paste detection and one-click provider import from free-form text."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from .catalog import AGENT_PROVIDERS, _PRESET_BY_ID, _is_local_url, _mask_secret
from .probes import fetch_provider_models
from .vault import create_custom_provider, get_agent_config, update_agent_config

_PASTE_URL_RE = re.compile(r"https?://[^\s'\"<>，。；、）)\]`]+", re.I)
_PASTE_KEY_RES = (
    re.compile(r"(?<![A-Za-z0-9])(sk-ant-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"(?<![A-Za-z0-9])(sk-or-v1-[A-Za-z0-9]{16,})"),
    re.compile(r"(?<![A-Za-z0-9])(sk-proj-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"(?<![A-Za-z0-9])(sk-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"(?<![A-Za-z0-9])(AIza[0-9A-Za-z_\-]{30,})"),
    re.compile(r"(?<![A-Za-z0-9])(xai-[A-Za-z0-9]{16,})"),
)
_PASTE_LABELED_KEY_RE = re.compile(
    r"(?:api[_\s-]?key|apikey|auth[_\s-]?token|token|secret|密钥|令牌|key)\s*[:=：]\s*[\"']?([A-Za-z0-9_\-.]{16,})",
    re.I,
)
_HOST_PRESET_MAP: tuple[tuple[str, str], ...] = (
    ("api.deepseek.com", "deepseek"),
    ("api.openai.com", "openai"),
    ("api.anthropic.com", "anthropic"),
    ("generativelanguage.googleapis.com", "gemini"),
    ("dashscope.aliyuncs.com", "qwen"),
    ("volces.com", "volcengine"),
    ("api.moonshot.cn", "moonshot"),
    ("openrouter.ai", "openrouter"),
    ("bigmodel.cn", "zhipu"),
    ("api.x.ai", "xai"),
    ("siliconflow.cn", "siliconflow"),
    ("aihubmix.com", "aihubmix"),
    ("302.ai", "302ai"),
)
_LOCAL_PORT_PRESETS = {11434: "ollama", 1234: "lmstudio", 8000: "vllm"}
_KEY_PREFIX_PRESETS = (
    ("sk-ant-", "anthropic"),
    ("sk-or-v1-", "openrouter"),
    ("AIza", "gemini"),
    ("xai-", "xai"),
    ("sk-proj-", "openai"),
)


def _normalize_pasted_base_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/.,;")
    for suffix in ("/chat/completions", "/responses", "/completions", "/messages", "/models"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url[:300]


def _mask_for_preview(key: str) -> str:
    return _mask_secret(key) if key else ""


def parse_provider_paste(text: str) -> dict[str, Any]:
    """Detect API key, Base URL, protocol and the best matching preset from pasted free-form text."""
    raw = str(text or "")[:8000]
    raw_urls = [u.strip().rstrip("/.,;") for u in _PASTE_URL_RE.findall(raw)]
    urls = [_normalize_pasted_base_url(u) for u in raw_urls]
    base_url = next((u for u in urls if u), "")
    raw_primary_url = next((u for u in raw_urls if u), "")
    is_responses_url = False
    if raw_primary_url:
        try:
            is_responses_url = urlsplit(raw_primary_url).path.rstrip("/").lower().endswith("/responses")
        except ValueError:
            is_responses_url = False
    scrubbed = _PASTE_URL_RE.sub(" ", raw)

    api_key = ""
    for rx in _PASTE_KEY_RES:
        m = rx.search(scrubbed)
        if m:
            api_key = m.group(1)
            break
    if not api_key:
        m = _PASTE_LABELED_KEY_RE.search(scrubbed)
        if m:
            api_key = m.group(1)

    host = ""
    port: int | None = None
    path = ""
    if base_url:
        try:
            parts = urlsplit(base_url)
            host = (parts.hostname or "").lower()
            port = parts.port
            path = (parts.path or "").lower()
        except ValueError:
            host = ""
    is_local = _is_local_url(base_url) if base_url else False

    preset_id = ""
    if host:
        for suffix, pid in _HOST_PRESET_MAP:
            if host == suffix or host.endswith("." + suffix):
                preset_id = pid
                break
        if not preset_id and is_local and port in _LOCAL_PORT_PRESETS:
            preset_id = _LOCAL_PORT_PRESETS[port]
    if not preset_id and not base_url and api_key:
        for prefix, pid in _KEY_PREFIX_PRESETS:
            if api_key.startswith(prefix):
                preset_id = pid
                break

    preset = _PRESET_BY_ID.get(preset_id)
    low = raw.lower()
    if preset:
        protocol = "responses" if (is_responses_url and preset["protocol"] == "openai") else preset["protocol"]
    elif is_responses_url:
        protocol = "responses"
    elif api_key.startswith("sk-ant-") or "/anthropic" in path or "claude" in host or "/messages" in path or (
        "anthropic" in low and "/chat/completions" not in low and "/responses" not in low
    ):
        protocol = "anthropic"
    elif "/v1/responses" in low or re.search(r"\bresponses\s*(?:api|协议)\b", low):
        protocol = "responses"
    else:
        protocol = "openai"
    if not preset_id and (base_url or api_key):
        if protocol == "anthropic":
            preset_id = "anthropic_relay"
        elif protocol == "responses":
            preset_id = "openai_responses_relay"
        else:
            preset_id = "openai_relay"
        preset = _PRESET_BY_ID.get(preset_id)

    builtin_id = str((preset or {}).get("builtin_id") or "")
    return {
        "api_key": api_key,
        "masked_key": _mask_for_preview(api_key),
        "base_url": base_url,
        "host": host,
        "protocol": protocol,
        "preset_id": preset_id,
        "preset_name": (preset or {}).get("name", ""),
        "builtin_id": builtin_id,
        "is_local": is_local,
        "is_generic_relay": preset_id in ("openai_relay", "openai_responses_relay", "anthropic_relay"),
    }


def quick_import_provider(text: str, *, activate: bool | None = None, fetch_models: bool = True) -> dict[str, Any]:
    """Create (or fill) a provider line from pasted text, then best-effort pull its model list."""
    info = parse_provider_paste(text)
    if not info["api_key"] and not info["is_local"]:
        raise ValueError("未识别到 API Key，请粘贴形如 sk-xxxx 的密钥（本地 Ollama / LM Studio 可只填接口地址）")
    if info["is_generic_relay"] and not info["base_url"]:
        raise ValueError("仅凭该密钥无法判断服务商，请同时粘贴接口地址（Base URL，如 https://api.example.com/v1）")

    cfg = get_agent_config()
    usable = [p for p in cfg["providers"] if p.get("has_api_key") or p.get("is_local")]
    should_activate = bool(activate) if activate is not None else not usable

    pid = ""
    created = False
    builtin = info["builtin_id"]
    if builtin and builtin in AGENT_PROVIDERS:
        bp = next((p for p in cfg["providers"] if p["id"] == builtin), None)
        if bp is not None and not bp.get("has_api_key"):
            payload: dict[str, Any] = {"provider": builtin, "activate": should_activate}
            if info["api_key"]:
                payload["api_key"] = info["api_key"]
            if info["base_url"]:
                # An explicit endpoint also replaces a previously edited base URL.
                payload["base_url"] = info["base_url"]
                if builtin == "openai":
                    payload["protocol"] = info["protocol"]
            update_agent_config(payload)
            pid = builtin

    if not pid:
        preset = _PRESET_BY_ID.get(info["preset_id"]) or {}
        name = info["host"] if info["is_generic_relay"] and info["host"] else ""
        res = create_custom_provider(
            {
                "preset_id": info["preset_id"],
                "name": name,
                "protocol": info["protocol"],
                "base_url": info["base_url"] or str(preset.get("default_base_url") or ""),
                "api_key": info["api_key"],
                "activate": should_activate,
            }
        )
        pid = res["id"]
        created = True

    fetched_count = 0
    fetch_error = ""
    if fetch_models:
        try:
            fetched_count = int(fetch_provider_models(provider_override=pid)["count"])
        except Exception as exc:  # noqa: BLE001
            fetch_error = str(exc)[:200]

    final_cfg = get_agent_config()
    prov_info = next(p for p in final_cfg["providers"] if p["id"] == pid)
    detected = {k: v for k, v in info.items() if k != "api_key"}
    return {
        "id": pid,
        "created": created,
        "activated": final_cfg["provider"] == pid,
        "detected": detected,
        "fetched_count": fetched_count,
        "fetch_error": fetch_error,
        "provider": prov_info,
        "config": final_cfg,
    }

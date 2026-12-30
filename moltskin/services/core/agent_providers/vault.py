"""Encrypted LLM provider vault, model target resolution, and CRUD operations."""

from __future__ import annotations

import time
from typing import Any
import uuid

from .. import db
from ..secret_store import decrypt, encrypt
from .catalog import (
    AGENT_INPUT_MODES,
    AGENT_MODES,
    AGENT_PROVIDERS,
    DEEPSEEK_MODELS,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_REASONING_EFFORT,
    PROVIDER_PRESETS,
    SETTING_API_KEY,
    SETTING_INPUT_MODE,
    SETTING_MAX_TOOL_ROUNDS,
    SETTING_MODE,
    SETTING_MODEL,
    SETTING_PROVIDER,
    SETTING_PROVIDER_VAULT,
    SETTING_REASONING_EFFORT,
    VALID_PROTOCOLS,
    _BUILTIN_BADGES,
    _MAX_CUSTOM_PROVIDERS,
    _PRESET_BY_ID,
    _TELEMETRY_KEYS,
    _derive_badge,
    _editable_protocols,
    _facade,
    _is_custom_provider_id,
    _is_local_url,
    _is_user_custom_provider_id,
    _mask_secret,
    _vault_locked,
    normalize_max_tool_rounds,
    normalize_reasoning_effort,
)


def _decrypt_safe(enc_val: str) -> str:
    if not enc_val:
        return ""
    try:
        dec_fn = _facade("decrypt", decrypt)
        return (dec_fn(str(enc_val)) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _load_provider_vault() -> dict[str, dict[str, str]]:
    raw = db.get_setting(SETTING_PROVIDER_VAULT, {})
    return dict(raw) if isinstance(raw, dict) else {}


def _provider_key(provider_id: str, entry: dict[str, Any], legacy_key: str) -> str:
    key = _decrypt_safe(str(entry.get("api_key") or ""))
    if not key and provider_id == "deepseek":
        return _decrypt_safe(legacy_key)
    return key


def _load_provider_api_key(provider_id: str) -> str:
    settings = db.get_settings({SETTING_PROVIDER_VAULT: {}, SETTING_API_KEY: ""})
    vault = settings[SETTING_PROVIDER_VAULT]
    entry = vault.get(provider_id) if isinstance(vault, dict) else None
    return _provider_key(provider_id, entry or {}, str(settings[SETTING_API_KEY] or ""))


def _all_provider_metas(vault: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Return built-in providers merged with all user-created custom compatible providers."""
    v = vault if isinstance(vault, dict) else _load_provider_vault()
    metas: dict[str, dict[str, Any]] = {}
    for pid, base_meta in AGENT_PROVIDERS.items():
        m = dict(base_meta)
        b_code, b_cat = _BUILTIN_BADGES.get(pid, ("AI", "official"))
        m["badge"] = m.get("badge") or b_code
        m["category"] = m.get("category") or b_cat
        m["preset_id"] = pid if pid in _PRESET_BY_ID else ""
        m["is_custom"] = pid == "custom"
        m["deletable"] = False
        entry = v.get(pid)
        if isinstance(entry, dict):
            proto = str(entry.get("protocol") or "").strip().lower()
            if proto in _editable_protocols(pid):
                m["protocol"] = proto
            if pid == "custom":
                custom_name = str(entry.get("name") or "").strip()[:48]
                if custom_name:
                    m["name"] = custom_name
                    m["badge"] = _derive_badge(custom_name, m["protocol"])
                if m["protocol"] == "anthropic":
                    m["default_base_url"] = "https://api.anthropic.com/v1"
                    m["key_placeholder"] = "sk-ant-…"
        metas[pid] = m

    dynamic_entries: list[tuple[float, str, dict[str, Any]]] = []
    for pid, entry in v.items():
        if not _is_user_custom_provider_id(pid) or not isinstance(entry, dict):
            continue
        try:
            ts = float(entry.get("created_at") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        dynamic_entries.append((ts, pid, entry))
    dynamic_entries.sort(key=lambda item: (item[0], item[1]))

    for _, pid, entry in dynamic_entries:
        preset_id = str(entry.get("preset_id") or "").strip()
        preset = _PRESET_BY_ID.get(preset_id)
        proto = str(entry.get("protocol") or (preset["protocol"] if preset else "openai")).strip().lower()
        if proto not in VALID_PROTOCOLS:
            proto = "openai"
        is_anth = proto == "anthropic"
        is_resp = proto == "responses"
        p_name = str(entry.get("name") or "").strip()[:48] or (preset["name"] if preset else "自定义兼容接口")
        raw_preset_models = entry.get("preset_models")
        if isinstance(raw_preset_models, list) and raw_preset_models:
            default_models = [
                {"id": str(m.get("id") or "").strip(), "label": str(m.get("label") or m.get("id") or "").strip()}
                for m in raw_preset_models
                if isinstance(m, dict) and str(m.get("id") or "").strip()
            ]
        elif preset and preset.get("models"):
            default_models = [dict(m) for m in preset["models"]]
        else:
            default_models = (
                [{"id": "claude-sonnet-4-20250514", "label": "Claude Sonnet 4 (示例)"}]
                if is_anth
                else (
                    [{"id": "gpt-5", "label": "GPT-5 (示例)"}]
                    if is_resp
                    else [{"id": "gpt-4o-mini", "label": "gpt-4o-mini (示例)"}]
                )
            )
        if preset and "default_base_url" in preset:
            default_url = str(preset.get("default_base_url") or "")
        else:
            default_url = "https://api.anthropic.com/v1" if is_anth else "https://api.openai.com/v1"
        cat = str(entry.get("category") or (preset["category"] if preset else "custom")).strip() or "custom"
        badge = str(entry.get("badge") or (preset["badge"] if preset else "")).strip() or _derive_badge(p_name, proto)
        metas[pid] = {
            "id": pid,
            "name": p_name,
            "badge": badge[:4],
            "category": cat,
            "preset_id": preset_id,
            "protocol": proto,
            "default_base_url": default_url,
            "base_url_placeholder": (preset.get("base_url_placeholder") if preset else "") or default_url,
            "key_placeholder": (
                (preset.get("key_placeholder") if preset else "")
                or ("sk-ant-…" if is_anth else "sk-…（本地 Ollama 可填 local）")
            ),
            "models": default_models,
            "is_custom": True,
            "deletable": True,
        }
    return metas


def _load_decrypted_api_key() -> str:
    vault = _load_provider_vault()
    all_metas = _all_provider_metas(vault)
    prov = str(db.get_setting(SETTING_PROVIDER, "deepseek") or "deepseek")
    if prov not in all_metas:
        prov = "deepseek"
    return _load_provider_api_key(prov)


def _provider_models_with_custom(
    provider_id: str,
    active_model: str,
    fetched_models: list[dict[str, str]] | None = None,
    *,
    meta: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    resolved_meta = meta or _all_provider_metas().get(provider_id) or AGENT_PROVIDERS["deepseek"]
    preset_map = {m["id"]: m["label"] for m in resolved_meta["models"]}
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for fm in fetched_models or []:
        mid = str((fm or {}).get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        lbl = preset_map.get(mid) or str(fm.get("label") or mid).strip() or mid
        models.append({"id": mid, "label": lbl})
    if not models:
        for m in resolved_meta["models"]:
            if m["id"] not in seen:
                seen.add(m["id"])
                models.append(dict(m))
    elif not _is_custom_provider_id(provider_id):
        for m in resolved_meta["models"]:
            if m["id"] not in seen:
                seen.add(m["id"])
                models.append(dict(m))
    if active_model and active_model not in seen:
        models.insert(0, {"id": active_model, "label": active_model})
    return models


def _active_provider(settings: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    raw_vault = settings[SETTING_PROVIDER_VAULT]
    vault = raw_vault if isinstance(raw_vault, dict) else {}
    all_metas = _all_provider_metas(vault)
    provider_id = str(settings[SETTING_PROVIDER] or "deepseek")
    if provider_id not in all_metas:
        provider_id = "deepseek"
    return provider_id, vault


def active_provider_base_url() -> str:
    """Resolve the redaction boundary without decrypting unrelated model credentials."""
    provider_id, vault = _active_provider(db.get_settings({SETTING_PROVIDER: "deepseek", SETTING_PROVIDER_VAULT: {}}))
    all_metas = _all_provider_metas(vault)
    entry = vault.get(provider_id) or {}
    return str(entry.get("base_url") or "").strip() or all_metas[provider_id]["default_base_url"]


def _read_agent_config() -> tuple[dict[str, Any], dict[str, str]]:
    settings = db.get_settings({
        SETTING_PROVIDER_VAULT: {}, SETTING_PROVIDER: "deepseek", SETTING_MODE: "confirm_account",
        SETTING_INPUT_MODE: "auto", SETTING_MAX_TOOL_ROUNDS: DEFAULT_MAX_TOOL_ROUNDS,
        SETTING_REASONING_EFFORT: DEFAULT_REASONING_EFFORT,
        SETTING_MODEL: "deepseek-chat", SETTING_API_KEY: "",
    })
    provider_id, vault = _active_provider(settings)
    all_metas = _all_provider_metas(vault)
    mode = str(settings[SETTING_MODE] or "confirm_account")
    if mode not in AGENT_MODES:
        mode = "confirm_account"
    input_mode = str(settings[SETTING_INPUT_MODE] or "auto")
    if input_mode not in AGENT_INPUT_MODES:
        input_mode = "auto"
    max_tool_rounds = normalize_max_tool_rounds(settings.get(SETTING_MAX_TOOL_ROUNDS), default=DEFAULT_MAX_TOOL_ROUNDS)
    reasoning_effort = normalize_reasoning_effort(settings.get(SETTING_REASONING_EFFORT), default=DEFAULT_REASONING_EFFORT)

    providers_out: list[dict[str, Any]] = []
    keys: dict[str, str] = {}
    for pid, meta in all_metas.items():
        v_entry = vault.get(pid) or {}
        p_key = _provider_key(pid, v_entry, str(settings[SETTING_API_KEY] or ""))
        keys[pid] = p_key
        custom_url = str(v_entry.get("base_url") or "").strip()
        eff_url = custom_url or meta["default_base_url"]
        raw_fetched = v_entry.get("fetched_models")
        fetched_list = raw_fetched if isinstance(raw_fetched, list) else []
        default_m = (
            str(fetched_list[0].get("id") or "")
            if fetched_list and isinstance(fetched_list[0], dict)
            else (meta["models"][0]["id"] if meta["models"] else "")
        )
        saved_m = str(v_entry.get("model") or "").strip()
        if pid == "deepseek" and not saved_m:
            legacy_m = str(settings[SETTING_MODEL] or "deepseek-chat")
            saved_m = legacy_m if legacy_m in DEEPSEEK_MODELS else "deepseek-chat"
        sel_m = saved_m or default_m
        merged_models = _provider_models_with_custom(pid, sel_m, fetched_list, meta=meta)
        from ..agent_vision import model_vision_support

        for m_item in merged_models:
            m_item["supports_vision"] = model_vision_support(pid, m_item["id"])
        raw_lat = v_entry.get("last_latency_ms")
        last_latency_ms = int(raw_lat) if isinstance(raw_lat, (int, float)) and raw_lat >= 0 else None
        raw_ok = v_entry.get("last_test_ok")
        last_test_ok = bool(raw_ok) if isinstance(raw_ok, bool) else None
        raw_at = v_entry.get("last_test_at")
        last_test_at = float(raw_at) if isinstance(raw_at, (int, float)) and raw_at > 0 else None
        last_test_error = str(v_entry.get("last_test_error") or "").strip()[:200]
        is_local = _is_local_url(eff_url)
        is_configured = bool(p_key) or bool(custom_url) or bool(meta.get("deletable")) or is_local
        providers_out.append(
            {
                "id": pid,
                "name": meta["name"],
                "badge": meta.get("badge") or _derive_badge(meta["name"], meta["protocol"]),
                "category": meta.get("category") or ("local" if is_local else "official"),
                "preset_id": meta.get("preset_id") or "",
                "protocol": meta["protocol"],
                "is_custom": bool(meta.get("is_custom")),
                "deletable": bool(meta.get("deletable")),
                "is_local": is_local,
                "configured": is_configured,
                "default_base_url": meta["default_base_url"],
                "base_url_placeholder": meta.get("base_url_placeholder") or meta["default_base_url"],
                "custom_base_url": custom_url,
                "base_url": eff_url,
                "key_placeholder": meta["key_placeholder"],
                "has_api_key": bool(p_key),
                "masked_key": _mask_secret(p_key),
                "selected_model": sel_m,
                "fetched_count": len(fetched_list),
                "last_latency_ms": last_latency_ms,
                "last_test_ok": last_test_ok,
                "last_test_at": last_test_at,
                "last_test_error": last_test_error,
                "models": merged_models,
            }
        )

    active_entry = next(p for p in providers_out if p["id"] == provider_id)
    active_model = active_entry["selected_model"]
    active_label = next(
        (m["label"] for m in active_entry["models"] if m["id"] == active_model),
        active_model,
    )
    from ..agent_vision import model_vision_support

    return {
        "provider": provider_id,
        "provider_name": active_entry["name"],
        "protocol": active_entry["protocol"],
        "is_custom": active_entry["is_custom"],
        "deletable": active_entry["deletable"],
        "base_url": active_entry["base_url"],
        "default_base_url": active_entry["default_base_url"],
        "custom_base_url": active_entry["custom_base_url"],
        "models": active_entry["models"],
        "has_api_key": active_entry["has_api_key"],
        "masked_key": active_entry["masked_key"],
        "model": active_model,
        "model_label": active_label,
        "supports_vision": model_vision_support(provider_id, active_model),
        "mode": mode,
        "input_mode": input_mode,
        "max_tool_rounds": max_tool_rounds,
        "reasoning_effort": reasoning_effort,
        "providers": providers_out,
        "presets": PROVIDER_PRESETS,
    }, keys


def get_agent_config() -> dict[str, Any]:
    public_config, _ = _read_agent_config()
    return public_config


def resolve_model_target(
    model_spec: str = "",
    *,
    provider_override: str = "",
    base_url_override: str = "",
    fallback_api_key: str = "",
) -> dict[str, str]:
    """Resolve `(provider, protocol, base_url, model, api_key, provider_name)` from spec or active config."""
    cfg, keys = _read_agent_config()
    known_ids = {p["id"] for p in cfg["providers"]}
    raw_spec = (model_spec or "").strip()
    prov_id = (provider_override or "").strip()
    mod_id = raw_spec

    if "::" in raw_spec and not prov_id:
        prefix, rest = raw_spec.split("::", 1)
        if prefix in known_ids and rest.strip():
            prov_id = prefix
            mod_id = rest.strip()

    if not prov_id:
        if mod_id:
            # Check if mod_id belongs to active provider first, otherwise match any configured provider
            active_ids = {m["id"] for m in cfg["models"]}
            if mod_id in active_ids:
                prov_id = cfg["provider"]
            else:
                matched_prov = ""
                for p in cfg["providers"]:
                    if any(m["id"] == mod_id for m in p["models"]):
                        if p["has_api_key"]:
                            matched_prov = p["id"]
                            break
                        if not matched_prov:
                            matched_prov = p["id"]
                prov_id = matched_prov or cfg["provider"]
        else:
            prov_id = cfg["provider"]

    if prov_id not in known_ids:
        prov_id = "deepseek"

    p_info = next(p for p in cfg["providers"] if p["id"] == prov_id)
    final_model = mod_id or p_info["selected_model"] or (p_info["models"][0]["id"] if p_info["models"] else "")
    final_base = (base_url_override or "").strip() or p_info["base_url"]
    final_key = (fallback_api_key or "").strip() if prov_id == cfg["provider"] and fallback_api_key else ""
    if not final_key:
        final_key = keys[prov_id]

    return {
        "provider": prov_id,
        "provider_name": p_info["name"],
        "protocol": p_info["protocol"],
        "base_url": final_base,
        "model": final_model,
        "api_key": final_key,
    }


def _disambiguate_provider_name(base_name: str, vault: dict[str, Any]) -> str:
    used_names = {
        str(m.get("name") or "").strip()
        for m in _all_provider_metas(vault).values()
    }
    clean = (base_name or "").strip()[:44] or "自定义兼容接口"
    if clean not in used_names:
        return clean
    seq = 2
    while f"{clean} {seq}" in used_names:
        seq += 1
    return f"{clean} {seq}"


@_vault_locked
def create_custom_provider(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create an additional user-defined OpenAI/Anthropic-compatible provider profile (Issue #71 & CC-Switch presets)."""
    body = payload if isinstance(payload, dict) else {}
    vault = _load_provider_vault()
    existing_customs = [pid for pid in vault if _is_user_custom_provider_id(pid) and isinstance(vault[pid], dict)]
    if len(existing_customs) >= _MAX_CUSTOM_PROVIDERS:
        raise ValueError(f"最多支持添加 {_MAX_CUSTOM_PROVIDERS} 个自定义兼容接口")

    preset_id = str(body.get("preset_id") or "").strip()
    preset = _PRESET_BY_ID.get(preset_id) if preset_id else None

    raw_name = str(body.get("name") or "").strip()[:48]
    if not raw_name:
        if preset:
            raw_name = _disambiguate_provider_name(preset["name"], vault)
        else:
            used_names = {
                str(m.get("name") or "").strip()
                for m in _all_provider_metas(vault).values()
            }
            seq = len(existing_customs) + 2
            while f"自定义兼容接口 {seq}" in used_names:
                seq += 1
            raw_name = f"自定义兼容接口 {seq}"

    proto = str(body.get("protocol") or (preset["protocol"] if preset else "openai")).strip().lower()
    if proto not in VALID_PROTOCOLS:
        raise ValueError(f"不支持的兼容协议：{proto}（仅支持 openai / responses / anthropic）")

    if "base_url" in body and body["base_url"] is not None:
        b_url = str(body.get("base_url") or "").strip()
    elif preset:
        b_url = str(preset.get("default_base_url") or "").strip()
    else:
        b_url = ""
    if b_url and not b_url.startswith(("http://", "https://")):
        raise ValueError("接口地址 Base URL 必须以 http:// 或 https:// 开头")

    raw_model = str(body.get("model") or "").strip()
    if not raw_model and preset and preset.get("models"):
        raw_model = str(preset["models"][0].get("id") or "").strip()
    if len(raw_model) > 160:
        raise ValueError("模型名称过长")

    pid = f"custom_{uuid.uuid4().hex[:8]}"
    while pid in vault:
        pid = f"custom_{uuid.uuid4().hex[:8]}"

    entry: dict[str, Any] = {
        "is_custom": True,
        "name": raw_name,
        "protocol": proto,
        "base_url": b_url[:300],
        "api_key": "",
        "model": raw_model,
        "created_at": time.time(),
    }
    if preset:
        entry["preset_id"] = preset["id"]
        entry["category"] = preset["category"]
        entry["badge"] = preset["badge"]
        if preset.get("models"):
            entry["preset_models"] = [dict(m) for m in preset["models"]]

    raw_key = str(body.get("api_key") or "").strip()
    if not raw_key and preset and preset.get("default_api_key"):
        raw_key = str(preset["default_api_key"]).strip()
    if raw_key:
        entry["api_key"] = _facade("encrypt", encrypt)(raw_key) or ""

    vault[pid] = entry
    db.set_setting(SETTING_PROVIDER_VAULT, vault)
    if body.get("activate", True):
        db.set_setting(SETTING_PROVIDER, pid)

    cfg = get_agent_config()
    created_info = next(p for p in cfg["providers"] if p["id"] == pid)
    return {"id": pid, "provider": created_info, "config": cfg}


@_vault_locked
def duplicate_provider(provider_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Clone an existing built-in or custom provider channel into a new switchable entry."""
    body = payload if isinstance(payload, dict) else {}
    src_id = str(provider_id or "").strip()
    vault = _load_provider_vault()
    all_metas = _all_provider_metas(vault)
    if src_id not in all_metas:
        raise KeyError(f"模型服务商不存在：{src_id}")
    existing_customs = [pid for pid in vault if _is_user_custom_provider_id(pid) and isinstance(vault[pid], dict)]
    if len(existing_customs) >= _MAX_CUSTOM_PROVIDERS:
        raise ValueError(f"最多支持添加 {_MAX_CUSTOM_PROVIDERS} 个自定义兼容接口")

    src_meta = all_metas[src_id]
    src_entry = dict(vault.get(src_id) or {})
    raw_name = str(body.get("name") or "").strip()[:48] or _disambiguate_provider_name(f"{src_meta['name']} 副本", vault)

    pid = f"custom_{uuid.uuid4().hex[:8]}"
    while pid in vault:
        pid = f"custom_{uuid.uuid4().hex[:8]}"

    eff_url = str(src_entry.get("base_url") or "").strip() or src_meta["default_base_url"]
    copy_key = bool(body.get("copy_key", True))
    enc_key = ""
    if copy_key:
        raw_src_key = _load_provider_api_key(src_id)
        if raw_src_key:
            enc_key = _facade("encrypt", encrypt)(raw_src_key) or ""

    new_entry: dict[str, Any] = {
        "is_custom": True,
        "name": raw_name,
        "protocol": src_meta["protocol"],
        "base_url": eff_url[:300],
        "api_key": enc_key,
        "model": str(src_entry.get("model") or (src_meta["models"][0]["id"] if src_meta.get("models") else "")),
        "preset_id": str(src_meta.get("preset_id") or ""),
        "category": str(src_meta.get("category") or "custom"),
        "badge": str(src_meta.get("badge") or ""),
        "preset_models": [dict(m) for m in (src_meta.get("models") or [])],
        "created_at": time.time(),
    }
    if isinstance(src_entry.get("fetched_models"), list) and src_entry["fetched_models"]:
        new_entry["fetched_models"] = list(src_entry["fetched_models"])

    vault[pid] = new_entry
    db.set_setting(SETTING_PROVIDER_VAULT, vault)
    if body.get("activate", False):
        db.set_setting(SETTING_PROVIDER, pid)

    cfg = get_agent_config()
    created_info = next(p for p in cfg["providers"] if p["id"] == pid)
    return {"id": pid, "provider": created_info, "config": cfg}


@_vault_locked
def clear_provider_config(provider_id: str) -> dict[str, Any]:
    """Clear stored credentials, custom base_url, and telemetry on a built-in provider."""
    pid = str(provider_id or "").strip()
    vault = _load_provider_vault()
    all_metas = _all_provider_metas(vault)
    if pid not in all_metas:
        raise KeyError(f"模型服务商不存在：{pid}")
    if _is_user_custom_provider_id(pid):
        return delete_custom_provider(pid)

    vault.pop(pid, None)
    db.set_setting(SETTING_PROVIDER_VAULT, vault)
    if pid == "deepseek":
        db.set_setting(SETTING_API_KEY, "")

    active_pid = str(db.get_setting(SETTING_PROVIDER, "deepseek") or "deepseek")
    if active_pid == pid:
        cfg_next = get_agent_config()
        fallback_pid = next((p["id"] for p in cfg_next["providers"] if p["has_api_key"]), "deepseek")
        db.set_setting(SETTING_PROVIDER, fallback_pid)

    return {"cleared": pid, "config": get_agent_config()}


@_vault_locked
def delete_custom_provider(provider_id: str) -> dict[str, Any]:
    """Delete a user-created custom compatible provider profile."""
    pid = str(provider_id or "").strip()
    if not _is_user_custom_provider_id(pid):
        raise ValueError("内置模型服务商不支持删除，仅支持删除新增的自定义兼容接口")
    vault = _load_provider_vault()
    if pid not in vault:
        raise KeyError(f"自定义接口不存在：{pid}")

    vault.pop(pid, None)
    db.set_setting(SETTING_PROVIDER_VAULT, vault)

    active_pid = str(db.get_setting(SETTING_PROVIDER, "deepseek") or "deepseek")
    if active_pid == pid:
        cfg_next = get_agent_config()
        fallback_pid = next((p["id"] for p in cfg_next["providers"] if p["has_api_key"]), "deepseek")
        db.set_setting(SETTING_PROVIDER, fallback_pid)

    return {"deleted": pid, "config": get_agent_config()}


def _set_provider_protocol(entry: dict[str, Any], meta: dict[str, Any], protocol: str) -> None:
    if protocol != meta["protocol"]:
        for key in _TELEMETRY_KEYS:
            entry.pop(key, None)
    entry["protocol"] = protocol


@_vault_locked
def update_agent_config(payload: dict[str, Any]) -> dict[str, Any]:
    vault = _load_provider_vault()
    all_metas = _all_provider_metas(vault)
    current_prov = str(db.get_setting(SETTING_PROVIDER, "deepseek") or "deepseek")
    if current_prov not in all_metas:
        current_prov = "deepseek"

    raw_model_in = str(payload.get("model") or "").strip()
    target_prov = str(payload.get("provider") or "").strip()
    if "::" in raw_model_in and not target_prov:
        pfx, rest = raw_model_in.split("::", 1)
        if pfx in all_metas and rest.strip():
            target_prov = pfx
            raw_model_in = rest.strip()

    if target_prov:
        if target_prov not in all_metas:
            raise ValueError(f"不支持的模型服务商：{target_prov}")
        current_prov = target_prov

    entry = dict(vault.get(current_prov) or {})

    if _is_custom_provider_id(current_prov):
        if "name" in payload and payload["name"] is not None:
            clean_name = str(payload["name"]).strip()[:48]
            if clean_name:
                entry["name"] = clean_name
    proto = str(payload.get("protocol") or "").strip().lower()
    allowed = _editable_protocols(current_prov)
    if proto and allowed:
        if proto not in allowed:
            raise ValueError(f"不支持的兼容协议：{proto}（仅支持 {' / '.join(allowed)}）")
        _set_provider_protocol(entry, all_metas[current_prov], proto)

    if "base_url" in payload and payload["base_url"] is not None:
        b_url = str(payload["base_url"]).strip()
        default_u = all_metas[current_prov]["default_base_url"]
        if b_url and not b_url.startswith(("http://", "https://")):
            raise ValueError("接口地址 Base URL 必须以 http:// 或 https:// 开头")
        prev_url = str(entry.get("base_url") or "")
        if _is_user_custom_provider_id(current_prov):
            entry["base_url"] = b_url[:300]
        else:
            entry["base_url"] = "" if b_url == default_u else b_url[:300]
        if entry["base_url"] != prev_url:
            for k in ("last_latency_ms", "last_test_ok", "last_test_at", "last_test_error"):
                entry.pop(k, None)

    if "api_key" in payload and payload["api_key"] is not None:
        key_val = str(payload["api_key"]).strip()
        if key_val == "__CLEAR__":
            entry["api_key"] = ""
            if current_prov == "deepseek":
                db.set_setting(SETTING_API_KEY, "")
        elif key_val:
            if key_val != _provider_key(current_prov, entry, ""):
                for k in _TELEMETRY_KEYS:
                    entry.pop(k, None)
            enc_key = _facade("encrypt", encrypt)(key_val) or ""
            entry["api_key"] = enc_key
            if current_prov == "deepseek":
                db.set_setting(SETTING_API_KEY, enc_key)

    if raw_model_in:
        if len(raw_model_in) > 160:
            raise ValueError("模型名称过长")
        entry["model"] = raw_model_in
        if current_prov == "deepseek" and raw_model_in in DEEPSEEK_MODELS:
            db.set_setting(SETTING_MODEL, raw_model_in)

    vault[current_prov] = entry
    db.set_setting(SETTING_PROVIDER_VAULT, vault)
    if target_prov and payload.get("activate", True):
        db.set_setting(SETTING_PROVIDER, current_prov)

    if "mode" in payload and payload["mode"]:
        mode = str(payload["mode"]).strip()
        if mode not in AGENT_MODES:
            raise ValueError(f"不支持的执行确认模式：{mode}")
        db.set_setting(SETTING_MODE, mode)
    if "input_mode" in payload and payload["input_mode"]:
        input_mode = str(payload["input_mode"]).strip().lower()
        if input_mode not in AGENT_INPUT_MODES:
            raise ValueError(f"不支持的操控模式：{input_mode}")
        db.set_setting(SETTING_INPUT_MODE, input_mode)
    if "max_tool_rounds" in payload and payload["max_tool_rounds"] is not None:
        rounds = normalize_max_tool_rounds(payload["max_tool_rounds"], strict=True)
        db.set_setting(SETTING_MAX_TOOL_ROUNDS, rounds)
    if "reasoning_effort" in payload and payload["reasoning_effort"] is not None:
        effort = normalize_reasoning_effort(payload["reasoning_effort"], strict=True)
        db.set_setting(SETTING_REASONING_EFFORT, effort)
    return get_agent_config()

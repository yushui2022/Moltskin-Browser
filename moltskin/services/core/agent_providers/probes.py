"""Provider endpoint URL builders, model discovery, connection checks, speedtest & voice STT."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .. import db
from ..secret_store import encrypt
from .catalog import (
    DEEPSEEK_BASE_URL,
    SETTING_API_KEY,
    SETTING_PROVIDER_VAULT,
    VALID_PROTOCOLS,
    AgentError,
    _NON_CHAT_MODEL_TOKENS,
    _VAULT_LOCK,
    _editable_protocols,
    _facade,
    _is_local_url,
    _is_user_custom_provider_id,
    _should_trust_env,
)
from .vault import (
    _all_provider_metas,
    _load_provider_api_key,
    _load_provider_vault,
    _set_provider_protocol,
    get_agent_config,
    resolve_model_target,
)


def _openai_chat_url(base_url: str) -> str:
    raw = (base_url or DEEPSEEK_BASE_URL).strip()
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if path.lower().endswith("/chat/completions"):
        return parts._replace(path=path).geturl()
    return parts._replace(path=f"{path}/chat/completions").geturl()


def _post_limited_openai_chat(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    token_limit: int,
) -> httpx.Response:
    # Some compatible endpoints only accept max_tokens. Switch once when a relay
    # explicitly requests the new parameter, even if it uses a model alias.
    if urlsplit(url).hostname != "api.openai.com":
        resp = client.post(url, headers=headers, json={**payload, "max_tokens": token_limit})
        if not (
            resp.status_code == 400
            and "max_tokens" in resp.text
            and re.search(r"\buse\W+max_completion_tokens\b", resp.text, re.I)
        ):
            return resp
    return client.post(url, headers=headers, json={**payload, "max_completion_tokens": token_limit})


def _candidate_openai_chat_urls(base_url: str) -> list[str]:
    raw = (base_url or DEEPSEEK_BASE_URL).strip()
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    primary = _openai_chat_url(raw)
    urls = [primary]
    if not path.lower().endswith(("/chat/completions", "/v1", "/v2", "/v3", "/v4", "/openai", "/v1beta")):
        fallback = parts._replace(path=f"{path}/v1/chat/completions").geturl()
        if fallback not in urls:
            urls.append(fallback)
    return urls


def _candidate_responses_urls(base_url: str) -> list[str]:
    raw = (base_url or "https://api.openai.com/v1").strip()
    parts = urlsplit(raw)
    orig_path = parts.path.rstrip("/")
    explicit_responses = orig_path.lower().endswith("/responses")
    clean_path = orig_path
    for suffix in ("/chat/completions", "/completions", "/responses"):
        if clean_path.lower().endswith(suffix):
            clean_path = clean_path[: -len(suffix)].rstrip("/")
            break
    if not clean_path:
        urls = [
            parts._replace(path="/v1/responses").geturl(),
            parts._replace(path="/responses").geturl(),
        ]
        return urls
    primary = parts._replace(path=f"{clean_path}/responses").geturl()
    urls = [primary]
    if not explicit_responses and not clean_path.lower().endswith(
        ("/v1", "/v2", "/v3", "/v4", "/openai", "/v1beta")
    ):
        fallback = parts._replace(path=f"{clean_path}/v1/responses").geturl()
        if fallback not in urls:
            urls.append(fallback)
    return urls


def _anthropic_messages_url(base_url: str) -> str:
    raw = (base_url or "https://api.anthropic.com/v1").strip()
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if path.lower().endswith("/messages"):
        return parts._replace(path=path).geturl()
    if path.lower().endswith(("/v1", "/v2", "/v3", "/v4")):
        return parts._replace(path=f"{path}/messages").geturl()
    return parts._replace(path=f"{path}/v1/messages").geturl()


def _candidate_models_urls(base_url: str) -> list[str]:
    raw = (base_url or "").strip()
    if not raw:
        return []
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages", "/completions"):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    if path.lower().endswith("/models"):
        return [parts._replace(path=path).geturl()]
    urls = [parts._replace(path=f"{path}/models").geturl()]
    if not path.lower().endswith(("/v1", "/v2", "/v3", "/v4", "/openai", "/v1beta")):
        urls.append(parts._replace(path=f"{path}/v1/models").geturl())
    host = (parts.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        origin_path = re.sub(r"/v1$", "", path, flags=re.I)
        tag_url = parts._replace(path=f"{origin_path}/api/tags", query="").geturl()
        if tag_url not in urls:
            urls.append(tag_url)
    return urls


def _extract_models_from_payload(payload: Any, *, strip_models_prefix: bool = False) -> list[dict[str, str]]:
    raw_items: list[Any] = []
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_items = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_items = payload["models"]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items:
        if isinstance(item, str):
            mid = item.strip()
            label = mid
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
            label = str(item.get("display_name") or item.get("displayName") or item.get("name") or mid).strip()
        else:
            continue
        if strip_models_prefix and mid.startswith("models/"):
            mid = mid[len("models/") :]
        if not mid or mid in seen or len(mid) > 160:
            continue
        seen.add(mid)
        if label == f"models/{mid}":
            label = mid
        out.append({"id": mid, "label": label or mid})
        if len(out) >= 300:
            break
    return out


def _url_origin_key(raw_url: str) -> tuple[str, str, int] | None:
    parsed = urlsplit((raw_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, int(port))


def _guard_stored_key_origin(
    *,
    provider_id: str,
    base_url_override: str,
    api_key_override: str,
    stored_key: str,
) -> None:
    """Never send a stored provider API key to a caller-supplied base_url on a different origin."""
    override_url = (base_url_override or "").strip()
    if not override_url or (api_key_override or "").strip() or not stored_key:
        return
    saved_base = resolve_model_target("", provider_override=provider_id)["base_url"]
    ov_origin = _url_origin_key(override_url)
    saved_origin = _url_origin_key(saved_base)
    if ov_origin is None or saved_origin is None or ov_origin != saved_origin:
        raise AgentError(
            "修改接口地址（Base URL）时必须同时显式填写 API Key，已拒绝将已保存的密钥发送到其他域名"
        )


def _pick_default_chat_model(model_ids: list[str]) -> str:
    """Choose the first general chat model, skipping embedding / audio / image / code-review helpers."""
    for mid in model_ids:
        low = str(mid or "").lower()
        if low and not any(tok in low for tok in _NON_CHAT_MODEL_TOKENS):
            return str(mid)
    return str(model_ids[0]) if model_ids else ""


def _persist_fetched_models(
    prov_id: str,
    models: list[dict[str, str]],
    *,
    matched_url: str,
    effective_proto: str,
    proto_override: str,
    base_url_override: str,
    api_key_override: str,
) -> None:
    proto = proto_override
    vault = _load_provider_vault()
    all_metas = _all_provider_metas(vault)
    if prov_id not in all_metas:
        return
    entry = dict(vault.get(prov_id) or {})
    if proto in _editable_protocols(prov_id):
        _set_provider_protocol(entry, all_metas[prov_id], proto)
    default_u = all_metas[prov_id]["default_base_url"]
    effective_base = (base_url_override or "").strip() or str(entry.get("base_url") or "").strip()
    if effective_base and effective_proto in ("openai", "responses"):
        stripped = effective_base.rstrip("/")
        if matched_url.endswith("/v1/models") and not stripped.endswith(
            ("/v1", "/v2", "/v3", "/v4", "/openai", "/chat/completions", "/responses")
        ):
            effective_base = f"{stripped}/v1"
        elif matched_url.endswith("/api/tags") and not stripped.endswith(("/v1", "/chat/completions", "/responses")):
            effective_base = f"{re.sub(r'/api/tags$', '', stripped)}/v1"
    if effective_base:
        if _is_user_custom_provider_id(prov_id):
            entry["base_url"] = effective_base[:300]
        else:
            entry["base_url"] = "" if effective_base == default_u else effective_base[:300]
    if api_key_override and api_key_override.strip():
        enc_key = _facade("encrypt", encrypt)(api_key_override.strip()) or ""
        entry["api_key"] = enc_key
        if prov_id == "deepseek":
            db.set_setting(SETTING_API_KEY, enc_key)
    entry["fetched_models"] = models
    cur_model = str(entry.get("model") or "").strip()
    fetched_ids = [m["id"] for m in models]
    if not cur_model or cur_model not in fetched_ids:
        entry["model"] = _pick_default_chat_model(fetched_ids)
    vault[prov_id] = entry
    db.set_setting(SETTING_PROVIDER_VAULT, vault)


def fetch_provider_models(
    *,
    provider_override: str = "",
    base_url_override: str = "",
    api_key_override: str = "",
    protocol_override: str = "",
) -> dict[str, Any]:
    target = resolve_model_target(
        "",
        provider_override=provider_override,
        base_url_override=base_url_override,
    )
    prov_id = target["provider"]
    prov_name = target["provider_name"]
    proto = str(protocol_override or "").strip().lower()
    effective_proto = proto if proto in VALID_PROTOCOLS else target["protocol"]
    base_url = (base_url_override or "").strip() or target["base_url"]
    if not base_url or not base_url.startswith(("http://", "https://")):
        raise AgentError("请先填写以 http:// 或 https:// 开头的接口地址（Base URL）")

    _guard_stored_key_origin(
        provider_id=prov_id,
        base_url_override=base_url_override,
        api_key_override=api_key_override,
        stored_key=str(target["api_key"] or ""),
    )
    key = (api_key_override or "").strip() or target["api_key"]
    headers: dict[str, str] = {"Accept": "application/json"}
    if key:
        if effective_proto == "anthropic":
            headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {key}"
    if prov_id == "openrouter":
        headers["X-Title"] = "Moltskin Studio"

    candidates = _candidate_models_urls(base_url)
    last_err = ""
    models: list[dict[str, str]] = []
    matched_url = ""

    try:
        with httpx.Client(timeout=15.0, follow_redirects=False, trust_env=_should_trust_env(base_url)) as client:
            for url in candidates:
                resp = client.get(url, headers=headers)
                if resp.status_code in (401, 403):
                    if not key:
                        raise AgentError(f"该接口需要填写有效的 {prov_name} API Key 后才能拉取模型列表")
                    raise AgentError(f"{prov_name} 鉴权失败（HTTP {resp.status_code}），请检查 API Key 是否正确")
                if resp.status_code >= 400:
                    last_err = f"HTTP {resp.status_code} ({url})"
                    continue
                try:
                    data = resp.json()
                except ValueError:
                    last_err = f"返回内容非 JSON ({url})"
                    continue
                models = _extract_models_from_payload(
                    data,
                    strip_models_prefix=(effective_proto == "openai"),
                )
                if models:
                    matched_url = url
                    break
    except httpx.HTTPError as exc:
        raise AgentError(f"连接接口地址失败：{exc}") from exc

    if not models:
        detail = f"（{last_err}）" if last_err else ""
        raise AgentError(f"未从该接口地址获取到可用模型列表{detail}")

    # Persist fetched models (and base_url / api_key if supplied) into provider vault.
    # If a bare host URL succeeded via `/v1/models` or Ollama `/api/tags`, normalize to `<origin>/v1`
    # so subsequent OpenAI-compatible `/chat/completions` calls hit the working endpoint directly.
    with _VAULT_LOCK:
        _persist_fetched_models(
            prov_id,
            models,
            matched_url=matched_url,
            effective_proto=effective_proto,
            proto_override=proto,
            base_url_override=base_url_override,
            api_key_override=api_key_override,
        )

    return {
        "provider": prov_id,
        "provider_name": prov_name,
        "count": len(models),
        "models": models,
        "config": get_agent_config(),
    }


def transcribe_audio_base64(
    audio_b64: str,
    *,
    mime_type: str = "audio/webm",
    lang: str = "zh",
) -> dict[str, Any]:
    import base64

    raw_b64 = (audio_b64 or "").strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    if not raw_b64:
        raise AgentError("未接收到录音数据")
    try:
        audio_bytes = base64.b64decode(raw_b64)
    except Exception as exc:  # noqa: BLE001
        raise AgentError("录音数据解码失败") from exc
    if len(audio_bytes) < 200:
        raise AgentError("录音时间太短，请按住或点击麦克风说话后再停止")

    cfg = get_agent_config()
    local_only = bool(db.get_setting("agent_local_only", False))
    candidates: list[dict[str, Any]] = []
    # Prefer openai / custom / openrouter / active provider if key exists
    order = ["openai", "custom", cfg["provider"]]
    seen_p: set[str] = set()
    for pid in order + [p["id"] for p in cfg["providers"]]:
        if pid in seen_p:
            continue
        seen_p.add(pid)
        p_info = next((p for p in cfg["providers"] if p["id"] == pid), None)
        if not p_info or p_info.get("protocol") == "anthropic":
            continue
        if local_only and not _is_local_url(str(p_info.get("base_url") or "")):
            continue
        if not local_only and not p_info.get("has_api_key"):
            continue
        key = _load_provider_api_key(pid)
        if key or (local_only and _is_local_url(str(p_info.get("base_url") or ""))):
            candidates.append({"id": pid, "name": p_info["name"], "base_url": p_info["base_url"], "key": key or "local"})
    if local_only and not candidates:
        raise AgentError("已开启「仅本地模型（禁止上云）」模式，当前未配置本地 Whisper 语音转写服务")

    ext = "mp4" if "mp4" in mime_type else ("ogg" if "ogg" in mime_type else ("wav" if "wav" in mime_type else "webm"))
    short_lang = (lang or "zh").split("-")[0].lower()

    last_err = ""
    for cand in candidates:
        b = cand["base_url"].strip().rstrip("/")
        for sfx in ("/chat/completions", "/responses", "/completions"):
            if b.endswith(sfx):
                b = b[: -len(sfx)].rstrip("/")
        url = f"{b}/audio/transcriptions" if b.endswith(("/v1", "/v3", "/openai")) else f"{b}/v1/audio/transcriptions"
        try:
            with httpx.Client(timeout=25.0, trust_env=_should_trust_env(url)) as client:
                resp = client.post(
                    url,
                    headers={"Authorization": f"Bearer {cand['key']}"},
                    data={"model": "whisper-1", "language": short_lang},
                    files={"file": (f"voice.{ext}", audio_bytes, mime_type or "audio/webm")},
                )
            if resp.status_code < 400:
                body = resp.json()
                txt = str(body.get("text") or "").strip()
                if txt:
                    return {"text": txt, "provider": cand["id"]}
            else:
                last_err = f"{cand['name']} HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)

    raise AgentError(
        "当前浏览器内核未启用系统语音识别，且已配置的模型接口不支持 Whisper 语音转写"
        + (f"（{last_err}）" if last_err else "（可在 OpenAI 或兼容中转接口中配置支持 whisper-1 的密钥，或使用 Chrome / Safari 打开控制台进行免密钥实时听写）")
    )


def _persist_provider_test_telemetry(
    provider_id: str,
    *,
    ok: bool,
    latency_ms: int | None = None,
    error: str = "",
) -> None:
    pid = str(provider_id or "").strip()
    if not pid:
        return
    with _VAULT_LOCK:
        vault = _load_provider_vault()
        all_metas = _all_provider_metas(vault)
        if pid not in all_metas:
            return
        entry = dict(vault.get(pid) or {})
        entry["last_test_ok"] = bool(ok)
        entry["last_test_at"] = time.time()
        entry["last_test_error"] = (error or "").strip()[:200] if not ok else ""
        if latency_ms is not None:
            entry["last_latency_ms"] = max(0, int(latency_ms))
        elif not ok:
            entry.pop("last_latency_ms", None)
        vault[pid] = entry
        db.set_setting(SETTING_PROVIDER_VAULT, vault)


def test_deepseek_connection(
    api_key_override: str = "",
    model_override: str = "",
    provider_override: str = "",
    base_url_override: str = "",
    protocol_override: str = "",
    *,
    include_config: bool = True,
) -> dict[str, Any]:
    target = resolve_model_target(
        model_override,
        provider_override=provider_override,
        base_url_override=base_url_override,
    )
    prov_id = target["provider"]
    proto = str(protocol_override or "").strip().lower()
    effective_proto = proto if proto in VALID_PROTOCOLS else target["protocol"]
    if effective_proto == "openai" and urlsplit(target["base_url"]).path.rstrip("/").lower().endswith("/responses"):
        effective_proto = "responses"

    # Only record card telemetry when testing the *saved* line (not unsaved editor overrides).
    base_ov = (base_url_override or "").strip().rstrip("/")
    saved_base = (
        resolve_model_target("", provider_override=prov_id)["base_url"].strip().rstrip("/")
        if base_ov
        else base_ov
    )
    pristine = (
        not (api_key_override or "").strip()
        and (not base_ov or base_ov == saved_base)
        and (not proto or proto == target["protocol"])
    )

    def _record(pid: str, **kw: Any) -> None:
        if pristine:
            _persist_provider_test_telemetry(pid, **kw)

    _guard_stored_key_origin(
        provider_id=prov_id,
        base_url_override=base_url_override,
        api_key_override=api_key_override,
        stored_key=str(target["api_key"] or ""),
    )
    key = api_key_override.strip() or target["api_key"]
    if not key and _is_local_url(target["base_url"]):
        key = "local"
    prov_name = target["provider_name"]
    if not key:
        raise AgentError(f"请先填写 {prov_name} API Key")
    model = target["model"]
    if not model:
        raise AgentError("请先选择或填写模型名称")
    if not target["base_url"] or not target["base_url"].startswith(("http://", "https://")):
        raise AgentError("请先填写以 http:// 或 https:// 开头的接口地址（Base URL）")

    t0 = time.monotonic()
    resp = None
    try:
        with httpx.Client(timeout=20.0, trust_env=_should_trust_env(target["base_url"])) as client:
            if effective_proto == "anthropic":
                resp = client.post(
                    _anthropic_messages_url(target["base_url"]),
                    headers={
                        "x-api-key": key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json={
                        "model": model,
                        "max_tokens": 8,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                )
            elif effective_proto == "responses":
                hdrs = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
                if target["provider"] == "openrouter":
                    hdrs["X-Title"] = "Moltskin Studio"
                resp_urls = _candidate_responses_urls(target["base_url"])
                for idx, resp_url in enumerate(resp_urls):
                    resp = client.post(
                        resp_url,
                        headers=hdrs,
                        json={
                            "model": model,
                            "input": "ping",
                            "max_output_tokens": 16,
                            "stream": False,
                            "store": False,
                        },
                    )
                    has_next = idx + 1 < len(resp_urls)
                    ctype = (resp.headers.get("content-type") or "").lower()
                    is_html = "text/html" in ctype or resp.text.lstrip().lower().startswith(("<!doctype", "<html"))
                    if has_next and (resp.status_code in (404, 405) or is_html):
                        continue
                    break
            else:
                hdrs = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
                if target["provider"] == "openrouter":
                    hdrs["X-Title"] = "Moltskin Studio"
                chat_urls = _candidate_openai_chat_urls(target["base_url"])
                for idx, chat_url in enumerate(chat_urls):
                    resp = _post_limited_openai_chat(
                        client,
                        chat_url,
                        headers=hdrs,
                        token_limit=8,
                        payload={
                            "model": model,
                            "messages": [{"role": "user", "content": "ping"}],
                            "stream": False,
                        },
                    )
                    has_next = idx + 1 < len(chat_urls)
                    ctype = (resp.headers.get("content-type") or "").lower()
                    is_html = "text/html" in ctype or resp.text.lstrip().lower().startswith(("<!doctype", "<html"))
                    if has_next and (resp.status_code in (404, 405) or is_html):
                        continue
                    break
    except httpx.HTTPError as exc:
        msg = f"连接 {prov_name} 接口失败：{exc}"
        _record(prov_id, ok=False, error=msg)
        raise AgentError(msg) from exc

    assert resp is not None
    latency_ms = round((time.monotonic() - t0) * 1000)
    if resp.status_code >= 400:
        try:
            body_err = resp.json()
            err_obj = body_err.get("error")
            detail = err_obj.get("message") if isinstance(err_obj, dict) else (str(err_obj) if err_obj else resp.text[:200])
        except Exception:  # noqa: BLE001
            detail = resp.text[:200]
        msg = f"{prov_name} 接口返回 HTTP {resp.status_code}：{detail}"
        _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
        raise AgentError(msg)

    try:
        body = resp.json()
    except Exception as exc:  # noqa: BLE001
        snippet = resp.text.strip()[:160]
        msg = f"{prov_name} 接口返回了非 JSON 响应（请检查 Base URL 是否缺少 /v1）：{snippet}"
        _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
        raise AgentError(msg) from exc

    if not isinstance(body, dict):
        msg = f"{prov_name} 接口返回了非对象 JSON 响应，请检查 Base URL 是否正确"
        _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
        raise AgentError(msg)

    err_obj = body.get("error")
    if err_obj:
        detail = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
        msg = f"{prov_name} 接口返回错误：{detail}"
        _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
        raise AgentError(msg)
    if effective_proto == "anthropic":
        if not isinstance(body.get("content"), list):
            msg = f"{prov_name} 接口响应缺少 content 字段，请检查 Anthropic 接口地址与模型名"
            _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
            raise AgentError(msg)
    elif effective_proto == "responses":
        has_valid_output = (
            isinstance(body.get("output"), list)
            or isinstance(body.get("output_text"), str)
            or body.get("status") in ("completed", "incomplete")
        )
        if not has_valid_output:
            msg_hint = str(body.get("msg") or body.get("message") or "").strip()
            extra = f"（{msg_hint}）" if msg_hint else "（响应缺少 output 字段，请检查 Responses 接口地址与模型名）"
            msg = f"{prov_name} 接口未返回标准 Responses 结果{extra}"
            _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
            raise AgentError(msg)
    else:
        if not isinstance(body.get("choices"), list) or not body["choices"]:
            msg_hint = str(body.get("msg") or body.get("message") or "").strip()
            extra = f"（{msg_hint}）" if msg_hint else "（响应缺少 choices 字段，请检查 Base URL 是否正确）"
            msg = f"{prov_name} 接口未返回标准对话结果{extra}"
            _record(prov_id, ok=False, latency_ms=latency_ms, error=msg)
            raise AgentError(msg)

    _record(prov_id, ok=True, latency_ms=latency_ms)
    res: dict[str, Any] = {
        "ok": True,
        "provider": prov_id,
        "provider_name": prov_name,
        "model": body.get("model", model),
        "latency_ms": latency_ms,
        "telemetry_saved": pristine,
    }
    if include_config:
        res["config"] = get_agent_config()
    return res


def speedtest_providers(provider_ids: list[str] | None = None, *, max_workers: int = 6) -> dict[str, Any]:
    """Concurrently ping every usable provider line and persist latency telemetry for each card."""
    wanted = {str(x).strip() for x in (provider_ids or []) if str(x).strip()}
    cfg = get_agent_config()
    targets = [
        p for p in cfg["providers"]
        if (p.get("has_api_key") or p.get("is_local")) and (not wanted or p["id"] in wanted)
    ]

    def _one(p: dict[str, Any]) -> dict[str, Any]:
        try:
            r = test_deepseek_connection(provider_override=p["id"], include_config=False)
            return {"provider": p["id"], "name": p["name"], "ok": True, "latency_ms": r["latency_ms"], "error": ""}
        except Exception as exc:  # noqa: BLE001
            return {"provider": p["id"], "name": p["name"], "ok": False, "latency_ms": None, "error": str(exc)[:200]}

    results: list[dict[str, Any]] = []
    if targets:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(targets)))) as pool:
            results = list(pool.map(_one, targets))
    return {
        "results": results,
        "total": len(results),
        "ok_count": sum(1 for r in results if r["ok"]),
        "config": get_agent_config(),
    }

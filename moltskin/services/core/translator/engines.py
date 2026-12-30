"""Upstream translation engines (Bing Direct -> Google -> MyMemory -> LLM) and batch dispatcher."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config_cache import (
    SUPPORTED_TARGET_LANGS,
    VALID_ENGINES,
    _BING_LANG_MAP,
    _BROWSER_UA,
    _GOOGLE_LANG_MAP,
    _SKIP_TEXT_RE,
    _cache_get_many,
    _cache_key,
    _cache_put_many,
    _facade,
    get_translate_config,
    normalize_target_lang,
)

_BING_LOCK = threading.Lock()
_BING_SESSION: dict[str, Any] = {}
_BING_PROXY_SESSIONS: dict[str, dict[str, Any]] = {}


def _bing_lang(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "auto-detect"
    low = raw.lower()
    if low in _BING_LANG_MAP:
        return _BING_LANG_MAP[low]
    return raw


def _google_lang(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "auto"
    low = raw.lower()
    if low in _GOOGLE_LANG_MAP:
        return _GOOGLE_LANG_MAP[low]
    return raw


def _get_bing_session(force_refresh: bool = False, *, proxy_url: str | None = None) -> dict[str, Any]:
    httpx_mod = _facade("httpx", httpx)
    now = time.monotonic()
    with _BING_LOCK:
        if proxy_url:
            cached_px = _BING_PROXY_SESSIONS.get(proxy_url)
            if not force_refresh and cached_px and cached_px.get("expires_at", 0) > now:
                return dict(cached_px)
        elif not force_refresh and _BING_SESSION.get("expires_at", 0) > now:
            return dict(_BING_SESSION)

    if proxy_url:
        # Strict profile-proxy isolation: NEVER fall back to direct network (`trust_env=False`).
        candidates: list[tuple[str, bool]] = [
            ("https://www.bing.com/translator", False),
            ("https://cn.bing.com/translator", False),
        ]
    else:
        # Try CN Bing direct first (works fast in Mainland China without VPN), then global Bing via system env proxy.
        candidates = [
            ("https://cn.bing.com/translator", False),
            ("https://www.bing.com/translator", True),
        ]
    last_err: Exception | None = None
    for url, trust_env in candidates:
        try:
            client_kw: dict[str, Any] = {
                "timeout": 6.0,
                "follow_redirects": True,
                "headers": {"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
                "trust_env": False if proxy_url else trust_env,
            }
            if proxy_url:
                client_kw["proxy"] = proxy_url
            with httpx_mod.Client(**client_kw) as cli:
                resp = cli.get(url)
                if resp.status_code != 200 or not resp.text:
                    continue
                m_ig = re.search(r'IG:"([^"]+)"', resp.text)
                m_params = re.search(r'params_AbusePreventionHelper\s*=\s*\[(\d+),"([^"]+)"', resp.text)
                if not m_ig or not m_params:
                    continue
                m_iid = re.search(r'data-iid="([^"]+)"', resp.text)
                final_parts = urlsplit(str(resp.url))
                base = f"{final_parts.scheme}://{final_parts.netloc}"
                sess = {
                    "base": base,
                    "ig": m_ig.group(1),
                    "iid": (m_iid.group(1) if m_iid else "translator.5028"),
                    "key": m_params.group(1),
                    "token": m_params.group(2),
                    "cookies": dict(resp.cookies),
                    "trust_env": False if proxy_url else trust_env,
                    "proxy_url": proxy_url,
                    "seq": 1,
                    "expires_at": time.monotonic() + 540.0,
                }
                with _BING_LOCK:
                    if proxy_url:
                        if len(_BING_PROXY_SESSIONS) > 64:
                            _BING_PROXY_SESSIONS.clear()
                        _BING_PROXY_SESSIONS[proxy_url] = dict(sess)
                    else:
                        _BING_SESSION.clear()
                        _BING_SESSION.update(sess)
                return sess
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"Bing 翻译会话初始化失败：{last_err or '无法获取令牌'}")


def _bing_post_chunk(
    sess: dict[str, Any],
    text: str,
    src_lang: str,
    dst_lang: str,
    *,
    client: httpx.Client | None = None,
) -> tuple[str, str]:
    httpx_mod = _facade("httpx", httpx)
    with _BING_LOCK:
        px_key = sess.get("proxy_url")
        if px_key and px_key in _BING_PROXY_SESSIONS:
            seq = int(_BING_PROXY_SESSIONS[px_key].get("seq", 1))
            _BING_PROXY_SESSIONS[px_key]["seq"] = seq + 1
        else:
            seq = int(_BING_SESSION.get("seq", 1))
            _BING_SESSION["seq"] = seq + 1

    def _do(cli: httpx.Client) -> tuple[str, str]:
        resp = cli.post(
            f"{sess['base']}/ttranslatev3",
            params={"isVertical": "1", "IG": sess["ig"], "IID": f"{sess['iid']}.{seq}"},
            data={
                "fromLang": "auto-detect",
                "text": text,
                "to": _bing_lang(dst_lang),
                "token": sess["token"],
                "key": sess["key"],
            },
        )
        if resp.status_code != 200 or not resp.text.strip():
            raise RuntimeError(f"Bing HTTP {resp.status_code}")
        data = resp.json()
        if isinstance(data, dict) and data.get("statusCode"):
            raise RuntimeError(f"Bing status {data.get('statusCode')}")
        if not isinstance(data, list) or not data:
            raise RuntimeError("Bing 返回格式异常")
        first = data[0]
        translations = first.get("translations") or []
        if not translations:
            raise RuntimeError("Bing 未返回译文")
        detected = str((first.get("detectedLanguage") or {}).get("language") or "")
        return str(translations[0].get("text") or ""), detected

    if client is not None:
        return _do(client)
    cli_kw: dict[str, Any] = {
        "timeout": 8.0,
        "follow_redirects": True,
        "headers": {
            "User-Agent": _BROWSER_UA,
            "Referer": f"{sess['base']}/translator",
            "Origin": sess["base"],
        },
        "cookies": sess.get("cookies") or {},
        "trust_env": False if sess.get("proxy_url") else bool(sess.get("trust_env", False)),
    }
    if sess.get("proxy_url"):
        cli_kw["proxy"] = sess["proxy_url"]
    with httpx_mod.Client(**cli_kw) as cli:
        return _do(cli)


def _translate_bing(
    texts: list[str],
    target_lang: str,
    source_lang: str = "auto",
    *,
    proxy_url: str | None = None,
) -> tuple[list[str], str]:
    httpx_mod = _facade("httpx", httpx)
    get_sess = _facade("_get_bing_session", _get_bing_session)
    post_chunk = _facade("_bing_post_chunk", _bing_post_chunk)

    sess = get_sess(force_refresh=False, proxy_url=proxy_url)
    chunks: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    cur_len = 0
    for idx, raw in enumerate(texts):
        clean = re.sub(r"\r?\n+", " ", raw).strip()
        if len(clean) > 900:
            clean = clean[:900]
        if cur and (cur_len + len(clean) + 2 > 850 or len(cur) >= 18):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append((idx, clean))
        cur_len += len(clean) + 2
    if cur:
        chunks.append(cur)

    results = list(texts)
    detected_lang = ""

    def _new_client(s: dict[str, Any]) -> httpx.Client:
        kw: dict[str, Any] = {
            "timeout": 8.0,
            "follow_redirects": True,
            "headers": {
                "User-Agent": _BROWSER_UA,
                "Referer": f"{s['base']}/translator",
                "Origin": s["base"],
            },
            "cookies": s.get("cookies") or {},
            "trust_env": False if proxy_url else bool(s.get("trust_env", False)),
        }
        if proxy_url:
            kw["proxy"] = proxy_url
        return httpx_mod.Client(**kw)

    def _run_chunk(chunk: list[tuple[int, str]]) -> tuple[list[tuple[int, str]], str]:
        nonlocal sess
        joined = "\n\n".join(item[1] for item in chunk)
        with _new_client(sess) as cli:
            try:
                out_txt, det = post_chunk(sess, joined, source_lang, target_lang, client=cli)
            except Exception:  # noqa: BLE001
                sess = get_sess(force_refresh=True, proxy_url=proxy_url)
                with _new_client(sess) as cli2:
                    out_txt, det = post_chunk(sess, joined, source_lang, target_lang, client=cli2)
            parts = [p.strip() for p in re.split(r"\n{2,}", out_txt.strip())]
            if len(parts) == len(chunk):
                return [(chunk[i][0], parts[i]) for i in range(len(chunk))], det

            # Concurrent fallback when Bing merges/splits paragraph breaks
            def _one(pair: tuple[int, str]) -> tuple[int, str, str]:
                st, sdet = post_chunk(sess, pair[1], source_lang, target_lang)
                return pair[0], st.strip(), sdet

            single_out: list[tuple[int, str]] = []
            with ThreadPoolExecutor(max_workers=min(4, len(chunk))) as sub_pool:
                for c_idx, st, sdet in sub_pool.map(_one, chunk):
                    if not det and sdet:
                        det = sdet
                    single_out.append((c_idx, st))
            return single_out, det

    if len(chunks) == 1:
        mapped, det = _run_chunk(chunks[0])
        for i, val in mapped:
            results[i] = val
        detected_lang = det
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
            for mapped, det in pool.map(_run_chunk, chunks):
                if not detected_lang and det:
                    detected_lang = det
                for i, val in mapped:
                    results[i] = val

    return results, detected_lang


def _translate_google(
    texts: list[str],
    target_lang: str,
    source_lang: str = "auto",
    *,
    proxy_url: str | None = None,
) -> tuple[list[str], str]:
    httpx_mod = _facade("httpx", httpx)
    sl = _google_lang(source_lang)
    tl = _google_lang(target_lang)
    chunks: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    cur_len = 0
    for idx, raw in enumerate(texts):
        clean = re.sub(r"\r?\n+", " ", raw).strip()
        if cur and (cur_len + len(clean) + 2 > 1400 or len(cur) >= 20):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append((idx, clean))
        cur_len += len(clean) + 2
    if cur:
        chunks.append(cur)

    results = list(texts)
    detected_lang = ""
    cli_kw: dict[str, Any] = {
        "timeout": 7.0,
        "follow_redirects": True,
        "headers": {"User-Agent": _BROWSER_UA},
        "trust_env": False if proxy_url else True,
    }
    if proxy_url:
        cli_kw["proxy"] = proxy_url
    with httpx_mod.Client(**cli_kw) as cli:
        for chunk in chunks:
            joined = "\n\n".join(item[1] for item in chunk)
            resp = cli.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": sl, "tl": tl, "dt": "t", "q": joined},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Google HTTP {resp.status_code}")
            payload = resp.json()
            segs = payload[0] if isinstance(payload, list) and payload else []
            if not detected_lang and isinstance(payload, list) and len(payload) > 2 and isinstance(payload[2], str):
                detected_lang = payload[2]
            merged = "".join(str(seg[0] or "") for seg in segs if isinstance(seg, list) and seg)
            parts = [p.strip() for p in re.split(r"\n{2,}", merged.strip())]
            if len(parts) == len(chunk):
                for i, (orig_idx, _) in enumerate(chunk):
                    results[orig_idx] = parts[i]
            else:
                for orig_idx, single_txt in chunk:
                    r2 = cli.get(
                        "https://translate.googleapis.com/translate_a/single",
                        params={"client": "gtx", "sl": sl, "tl": tl, "dt": "t", "q": single_txt},
                    )
                    if r2.status_code != 200:
                        raise RuntimeError(f"Google HTTP {r2.status_code}")
                    p2 = r2.json()
                    s2 = p2[0] if isinstance(p2, list) and p2 else []
                    results[orig_idx] = "".join(
                        str(seg[0] or "") for seg in s2 if isinstance(seg, list) and seg
                    ).strip()
    return results, detected_lang


def _translate_mymemory(
    texts: list[str],
    target_lang: str,
    source_lang: str = "auto",
    *,
    proxy_url: str | None = None,
) -> tuple[list[str], str]:
    httpx_mod = _facade("httpx", httpx)
    sl = "en" if source_lang in ("", "auto", "und") else source_lang
    tl = normalize_target_lang(target_lang)
    if sl.lower() == tl.lower():
        return list(texts), sl
    results = list(texts)
    cli_kw: dict[str, Any] = {
        "timeout": 6.0,
        "follow_redirects": True,
        "headers": {"User-Agent": _BROWSER_UA},
        "trust_env": False,
    }
    if proxy_url:
        cli_kw["proxy"] = proxy_url
    with httpx_mod.Client(**cli_kw) as cli:
        for idx, raw in enumerate(texts):
            clean = re.sub(r"\r?\n+", " ", raw).strip()[:480]
            resp = cli.get(
                "https://api.mymemory.translated.net/get",
                params={"q": clean, "langpair": f"{sl}|{tl}"},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"MyMemory HTTP {resp.status_code}")
            data = resp.json()
            if data.get("quotaFinished"):
                raise RuntimeError("MyMemory quota exhausted")
            tr = str((data.get("responseData") or {}).get("translatedText") or "").strip()
            if not tr or "MYMEMORY WARNING:" in tr.upper():
                raise RuntimeError("MyMemory returned warning")
            results[idx] = tr
    return results, sl


def _translate_llm(
    texts: list[str],
    target_lang: str,
    source_lang: str = "auto",
    *,
    proxy_url: str | None = None,
) -> tuple[list[str], str]:
    from .. import agent_providers

    httpx_mod = _facade("httpx", httpx)
    cfg = agent_providers.get_agent_config()
    if not cfg.get("has_api_key"):
        raise RuntimeError("尚未配置 AI 模型 API Key，请先在「设置 → AI 模型接口」填写")
    target = agent_providers.resolve_model_target(f"{cfg['provider']}::{cfg['model']}")
    api_key = str(target.get("api_key") or "")
    base_url = str(target.get("base_url") or "").rstrip("/")
    model = str(target.get("model") or "")
    protocol = str(target.get("protocol") or "openai").lower()
    if not api_key or not base_url or not model:
        raise RuntimeError("AI 模型配置不完整")

    lang_label = dict(SUPPORTED_TARGET_LANGS).get(normalize_target_lang(target_lang), target_lang)
    results = list(texts)
    llm_cli_kw: dict[str, Any] = {"timeout": 25.0, "trust_env": False if proxy_url else True}
    if proxy_url:
        llm_cli_kw["proxy"] = proxy_url

    for start in range(0, len(texts), 25):
        batch = texts[start : start + 25]
        sys_prompt = (
            f"You are a fast web page translator. Translate every string in the input JSON array "
            f"into natural, idiomatic {lang_label} ({target_lang}). "
            f"Preserve brand names, URLs, numbers, and code. "
            f"Return ONLY a valid JSON array of strings with the EXACT same length ({len(batch)}), no markdown fences."
        )
        user_payload = json.dumps(batch, ensure_ascii=False)
        if protocol == "anthropic":
            url = f"{base_url}/messages"
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            body = {
                "model": model,
                "max_tokens": 4096,
                "temperature": 0.1,
                "system": sys_prompt,
                "messages": [{"role": "user", "content": user_payload}],
            }
            with httpx_mod.Client(**llm_cli_kw) as cli:
                resp = cli.post(url, headers=headers, json=body)
                if resp.status_code != 200:
                    raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:160]}")
                payload = resp.json()
                blocks = payload.get("content") or []
                content = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))
        elif protocol == "responses":
            from .. import agent_responses
            from ..agent_providers import _candidate_responses_urls

            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            body = {
                "model": model,
                "instructions": sys_prompt,
                "input": user_payload,
                "stream": False,
                "store": False,
            }
            with httpx_mod.Client(**llm_cli_kw) as cli:
                resp = None
                for cand_url in _candidate_responses_urls(base_url):
                    resp = cli.post(cand_url, headers=headers, json=body)
                    if resp.status_code not in (404, 405):
                        break
                assert resp is not None
                if resp.status_code != 200:
                    raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:160]}")
                content = agent_responses.extract_response_text(resp.json())
        else:
            url = f"{base_url}/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            body = {
                "model": model,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_payload},
                ],
            }
            with httpx_mod.Client(**llm_cli_kw) as cli:
                resp = cli.post(url, headers=headers, json=body)
                if resp.status_code != 200:
                    raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:160]}")
                payload = resp.json()
                choices = payload.get("choices") or []
                content = str(((choices[0] or {}).get("message") or {}).get("content") or "") if choices else ""

        cleaned = content.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list) or len(parsed) != len(batch):
            raise RuntimeError("AI 翻译返回的条目数与原文不匹配")
        for i, item in enumerate(parsed):
            results[start + i] = str(item)
    return results, source_lang


def translate_batch(
    texts: list[str],
    *,
    target_lang: str = "",
    source_lang: str = "auto",
    engine: str = "",
    proxy_url: str | None = None,
    strict_proxy: bool = False,
) -> dict[str, Any]:
    """Translate a list of text segments with SQLite caching and multi-engine fallback."""
    from .. import proxy_checker

    if strict_proxy and not proxy_url:
        raise RuntimeError("当前窗口代理不可用，已阻止翻译直连外发")
    cfg = _facade("get_translate_config", get_translate_config)()
    eff_target = normalize_target_lang(target_lang or cfg["target_lang"])
    eff_engine = str(engine or cfg["engine"] or "auto").strip().lower()
    if eff_engine not in VALID_ENGINES:
        eff_engine = "auto"
    engine_scope = "llm" if eff_engine == "llm" else "mt"

    if not texts:
        return {"translations": [], "engine": eff_engine, "detected_lang": "", "cached": 0, "translated": 0}

    cleaned_in = [str(t or "") for t in texts[:120]]
    out = list(cleaned_in)

    # Deduplicate translatable strings
    unique_texts: list[str] = []
    text_to_indices: dict[str, list[int]] = {}
    for idx, raw in enumerate(cleaned_in):
        stripped = raw.strip()
        if not stripped or len(stripped) < 2 or _SKIP_TEXT_RE.match(stripped):
            continue
        if stripped not in text_to_indices:
            text_to_indices[stripped] = []
            unique_texts.append(stripped)
        text_to_indices[stripped].append(idx)

    if not unique_texts:
        return {"translations": out, "engine": eff_engine, "detected_lang": "", "cached": 0, "translated": 0}

    # Check persistent SQLite cache
    key_map = {t: _cache_key(engine_scope, eff_target, t) for t in unique_texts}
    cached_hits = _cache_get_many(list(key_map.values()))
    misses: list[str] = []
    cached_cnt = 0
    for txt in unique_texts:
        k = key_map[txt]
        if k in cached_hits:
            cached_cnt += 1
            for idx in text_to_indices[txt]:
                out[idx] = cached_hits[k]
        else:
            misses.append(txt)

    used_engine = "cache"
    detected_lang = ""
    if misses:
        bing_fn = _facade("_translate_bing", _translate_bing)
        google_fn = _facade("_translate_google", _translate_google)
        mymemory_fn = _facade("_translate_mymemory", _translate_mymemory)
        llm_fn = _facade("_translate_llm", _translate_llm)
        if eff_engine == "bing":
            chain = [("bing", bing_fn)]
        elif eff_engine == "google":
            chain = [("google", google_fn)]
        elif eff_engine == "llm":
            chain = [("llm", llm_fn)]
        else:
            chain = [
                ("bing", bing_fn),
                ("google", google_fn),
                ("mymemory", mymemory_fn),
                ("llm", llm_fn),
            ]
        translated_misses: list[str] | None = None
        errors: list[str] = []
        with proxy_checker.routed_proxy_url(proxy_url) as eff_proxy:
            if strict_proxy and not eff_proxy:
                raise RuntimeError("当前窗口代理通道建立失败，已阻止翻译直连外发")
            for eng_name, fn in chain:
                try:
                    if eff_proxy:
                        translated_misses, detected_lang = fn(misses, eff_target, source_lang, proxy_url=eff_proxy)
                    else:
                        translated_misses, detected_lang = fn(misses, eff_target, source_lang)
                    used_engine = eng_name
                    break
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{eng_name}: {exc}")
                    continue
        if translated_misses is None:
            raise RuntimeError("所有翻译通道均暂不可用（" + "；".join(errors[:3]) + "）")

        to_cache: list[tuple[str, str, str, str, str]] = []
        for src_txt, dst_txt in zip(misses, translated_misses):
            final_tr = dst_txt if dst_txt else src_txt
            for idx in text_to_indices[src_txt]:
                out[idx] = final_tr
            if final_tr and final_tr != src_txt:
                to_cache.append((key_map[src_txt], used_engine, detected_lang or source_lang, eff_target, final_tr))
        _cache_put_many(to_cache)

    return {
        "translations": out,
        "engine": used_engine,
        "target_lang": eff_target,
        "detected_lang": detected_lang,
        "cached": cached_cnt,
        "translated": len(misses),
    }

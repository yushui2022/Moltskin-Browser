"""Window chat launcher, humanized reply fill (human-in-the-loop), and AI high-value sales copy generator."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .. import agent_providers, cdp, config, db, launcher, window_manager
from . import store

REPLY_SCENARIOS = {
    "icebreaker": "初次破冰（自然建立连接，不显推销味）",
    "inquiry_reply": "高意向询盘回复（快速解答痛点并推进下一步）",
    "quote_offer": "专业报价与合作方案（强调价值与交付保障）",
    "followup_warmup": "跟进回温（礼貌提醒不打扰，重新激活对话）",
    "book_call": "约语音/转 WhatsApp 深度沟通",
}

REPLY_LANGUAGES = {
    "en": "English",
    "zh": "简体中文",
    "ja": "日本語",
    "es": "Español",
    "de": "Deutsch",
    "fr": "Français",
    "ar": "العربية",
}

_CHANNEL_DEFAULT_URLS = {
    "linkedin": "https://www.linkedin.com/messaging/",
    "x": "https://x.com/messages",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "tiktok": "https://www.tiktok.com/messages",
    "whatsapp": "https://web.whatsapp.com/",
    "email": "https://mail.google.com/",
    "xiaohongshu": "https://www.xiaohongshu.com/notification",
}


def _safe_http_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return clean


def open_lead_chat(lead_id: str, *, override_profile_id: str = "") -> dict[str, Any]:
    """Open or focus the lead's bound fingerprint browser window and navigate directly to the chat URL."""
    lead = store.get_lead(lead_id)
    pid = (override_profile_id or lead.get("profile_id") or "").strip()
    if not pid:
        raise ValueError("该线索尚未绑定指纹窗口，请先在详情中绑定对应社媒/邮箱窗口")

    with db.session() as conn:
        row = conn.execute("SELECT id, name, status, user_data_dir FROM profiles WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise KeyError("绑定的指纹窗口不存在")

    target_url = (
        _safe_http_url(lead.get("conversation_url", ""))
        or _safe_http_url(lead.get("profile_url", ""))
        or _CHANNEL_DEFAULT_URLS.get(lead.get("channel", ""), "")
    )
    launched_now = False
    if row["status"] != "running":
        launcher.launch(pid)
        launched_now = True

    profile_dir = Path(config.stored_profile_directory(str(row["id"]), str(row["user_data_dir"])))
    nav_result: dict[str, Any] = {}
    if target_url:
        try:
            pages = cdp.list_pages(profile_dir)
            existing = next(
                (p for p in pages if p.get("url") and target_url.rstrip("/") in str(p["url"]).rstrip("/")),
                None,
            )
            existing_tid = str(existing.get("target_id") or existing.get("id") or "") if existing else ""
            if existing and existing_tid:
                cdp.activate_page(profile_dir, existing_tid)
                nav_result = {"reused_tab": True, "url": existing.get("url"), "target_id": existing_tid}
            else:
                tab = cdp.new_page(profile_dir, target_url, background=False)
                nav_result = {
                    "reused_tab": False,
                    "url": target_url,
                    "target_id": str(tab.get("target_id") or tab.get("id") or ""),
                }
        except Exception as exc:  # noqa: BLE001
            nav_result = {"warning": str(exc), "url": target_url}

    try:
        window_manager.bring_profile_to_front(profile_dir)
    except Exception:  # noqa: BLE001
        pass

    store.add_activity(
        lead_id,
        kind="window_open",
        direction="internal",
        content=f"已通过指纹窗口「{row['name']}」打开会话：{target_url or '当前窗口页'}",
        profile_id=pid,
        meta={"launched_now": launched_now, "url": target_url},
    )
    return {
        "lead_id": lead_id,
        "profile_id": pid,
        "profile_name": str(row["name"]),
        "launched_now": launched_now,
        "url": target_url,
        "navigation": nav_result,
    }


def _fallback_template_reply(lead: dict[str, Any], scenario: str, language: str, offer_context: str) -> str:
    name = lead.get("name") or "there"
    company_bit = f" at {lead['company']}" if lead.get("company") else ""
    ctx = (offer_context or "").strip()
    if language == "zh":
        ctx_line = f"\n\n结合您这边的情况，我们正好可以提供：{ctx}" if ctx else ""
        templates = {
            "icebreaker": f"{name} 您好，关注到您近期在行业里的分享非常扎实，冒昧打个招呼。我们长期服务同类出海品牌与采购团队，平时也在整理一线案例，方便的话保持联系，有需要随时交流。{ctx_line}",
            "inquiry_reply": f"{name} 您好，感谢您的咨询！我们已经看了您提到的需求，可以按您的规格和起订量做针对性方案。{ctx_line}\n\n方便补充一下预计采购量或目标交付时间吗？我这边立刻给您整理详细报价单。",
            "quote_offer": f"{name} 您好，根据咱们沟通的需求，为您整理了初步报价与交付周期说明（含质检与售后保障）。{ctx_line}\n\n您看这份方案里价格或交期哪部分需要微调，我们都可以按首批试单灵活配合。",
            "followup_warmup": f"{name} 您好，前几天给您发的资料不知道是否方便抽空看了？完全不着急，只是同步一下我们这边最新排期和样品名额，您有任何问题直接回复这里就好。",
            "book_call": f"{name} 您好，文字沟通细节比较多，为了节省您的时间，您看这周方便约一个 10 分钟简短沟通，或者直接加 WhatsApp 同步样品实拍与报价表吗？",
        }
        return templates.get(scenario, templates["icebreaker"])

    ctx_en = f" Specifically for your case: {ctx}" if ctx else ""
    templates_en = {
        "icebreaker": f"Hi {name}, really enjoyed seeing your work{company_bit}. No hard pitch here—we partner with teams in a similar space and would love to stay connected.{ctx_en} Open to a quick hello?",
        "inquiry_reply": f"Hi {name}, thanks for reaching out! We reviewed your message and can tailor an option around your exact specs and timeline.{ctx_en} Could you share your target quantity or timeline so I can send an exact breakdown?",
        "quote_offer": f"Hi {name}, here is a clear proposal based on what we discussed, covering unit pricing, lead time, and sample support.{ctx_en} Happy to adjust terms for an initial pilot order—let me know what works best for you.",
        "followup_warmup": f"Hi {name}, just floating this back to the top in case it got buried. No rush at all—let me know if you'd like updated availability or sample photos anytime.{ctx_en}",
        "book_call": f"Hi {name}, to save back-and-forth over messages, would a quick 10-minute call or moving to WhatsApp work better so I can share live samples and a tailored quote?{ctx_en}",
    }
    return templates_en.get(scenario, templates_en["icebreaker"])


def generate_reply_draft(
    lead_id: str,
    *,
    scenario: str = "icebreaker",
    language: str = "en",
    offer_context: str = "",
    tone: str = "professional_warm",
) -> dict[str, Any]:
    """Generate a tailored high-value outreach/follow-up draft using the active LLM (or clean offline fallback)."""
    lead = store.get_lead(lead_id)
    sc = scenario if scenario in REPLY_SCENARIOS else "icebreaker"
    lang = language if language in REPLY_LANGUAGES else "en"
    lang_label = REPLY_LANGUAGES[lang]

    recent_acts = "\n".join(
        f"- [{a['created_at'][:16]}] ({a['direction']}/{a['kind']}): {a['content'][:200]}"
        for a in (lead.get("activities") or [])[:6]
    )

    target = agent_providers.resolve_model_target()
    api_key = target.get("api_key", "")
    model = target.get("model", "")
    base_url = target.get("base_url", "")
    protocol = target.get("protocol", "openai")

    draft = ""
    used_llm = False
    provider_label = target.get("provider_name", "")

    if api_key and base_url and model:
        system_prompt = (
            "You are a senior B2B & high-net-worth social client relationship advisor. "
            "Write ONE concise, natural, human-sounding direct message or email reply with zero spammy buzzwords, "
            "no emojis overload, and a clear low-friction next step. Output ONLY the message body ready to send."
        )
        user_prompt = (
            f"Target Language: {lang_label}\n"
            f"Scenario: {REPLY_SCENARIOS[sc]}\n"
            f"Tone: {tone}\n"
            f"Prospect: {lead['name']} | Role: {lead['role_title'] or 'N/A'} | Company: {lead['company'] or 'N/A'} | "
            f"Channel: {lead['channel']} | Tier: {lead['intent_tier']} | Stage: {lead['stage']}\n"
            f"Latest message / context: {lead['last_message_snippet'] or 'N/A'}\n"
            f"Our product / offer context: {offer_context or 'N/A'}\n"
            f"Recent history:\n{recent_acts or '(none)'}\n\n"
            "Write the message now."
        )
        try:
            trust_env = agent_providers._should_trust_env(base_url)
            with httpx.Client(timeout=20.0, trust_env=trust_env) as client:
                if protocol == "anthropic":
                    resp = client.post(
                        agent_providers._anthropic_messages_url(base_url),
                        headers={
                            "x-api-key": api_key,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json={
                            "model": model,
                            "max_tokens": 500,
                            "system": system_prompt,
                            "messages": [{"role": "user", "content": user_prompt}],
                        },
                    )
                    if resp.status_code == 200:
                        blocks = resp.json().get("content") or []
                        draft = "".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
                        used_llm = bool(draft)
                else:
                    resp = client.post(
                        agent_providers._openai_chat_url(base_url),
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": model,
                            "temperature": 0.6,
                            "max_tokens": 500,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_prompt},
                            ],
                        },
                    )
                    if resp.status_code == 200:
                        choices = resp.json().get("choices") or []
                        if choices:
                            draft = str((choices[0].get("message") or {}).get("content") or "").strip()
                            used_llm = bool(draft)
        except Exception:  # noqa: BLE001
            draft = ""
            used_llm = False

    if not draft:
        draft = _fallback_template_reply(lead, sc, lang, offer_context)

    return {
        "lead_id": lead_id,
        "scenario": sc,
        "language": lang,
        "draft": draft,
        "used_llm": used_llm,
        "provider": provider_label if used_llm else "内置高净值话术模板",
    }


def fill_reply_to_window(lead_id: str, text: str, *, override_profile_id: str = "") -> dict[str, Any]:
    """Fill an approved reply draft into the bound running fingerprint window's active chat input (NEVER auto-sends)."""
    clean = (text or "").strip()
    if not clean:
        raise ValueError("回复内容不能为空")
    lead = store.get_lead(lead_id)
    pid = (override_profile_id or lead.get("profile_id") or "").strip()
    if not pid:
        raise ValueError("该线索尚未绑定指纹窗口")

    with db.session() as conn:
        row = conn.execute("SELECT id, name, status, user_data_dir FROM profiles WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise KeyError("绑定的指纹窗口不存在")
    if row["status"] != "running":
        raise ValueError(f"窗口「{row['name']}」未运行，请先点「原窗聊天」打开会话页后再填入")

    profile_dir = Path(config.stored_profile_directory(str(row["id"]), str(row["user_data_dir"])))
    snap = cdp.snapshot(profile_dir, max_elements=80, include_text=False)
    elements = snap.get("elements") or []
    # Find the most likely chat composer input / textarea / contenteditable textbox
    composer_selector = ""
    non_text_input_types = {"checkbox", "radio", "button", "submit", "reset", "file", "image", "range", "color"}
    for el in reversed(elements):
        sel = str(el.get("selector") or "").strip()
        if not sel or el.get("disabled"):
            continue
        role = str(el.get("role") or "").lower()
        tag = str(el.get("tag") or "").lower()
        inp_type = str(el.get("type") or "").lower()
        label = str(el.get("label") or "").lower()
        is_text_input = tag == "input" and inp_type not in non_text_input_types
        is_editable = tag == "textarea" or role in ("textbox", "combobox") or is_text_input or (
            tag not in ("a", "button", "select") and "value" in el
        )
        if not is_editable:
            continue
        if inp_type == "search" or any(k in label for k in ("search", "搜索", "filter", "筛选")):
            continue
        composer_selector = sel
        if any(
            k in label
            for k in (
                "message", "reply", "comment", "write", "type", "chat", "post", "send",
                "消息", "私信", "回复", "评论", "发送", "输入", "说点什么",
            )
        ):
            break

    if not composer_selector:
        raise ValueError("当前页面未检测到聊天输入框，请先在目标指纹窗口中点进具体对话页（草稿已保留，可直接复制粘贴）")

    cdp.fill(profile_dir, composer_selector, clean, clear=False)
    try:
        window_manager.bring_profile_to_front(profile_dir)
    except Exception:  # noqa: BLE001
        pass

    return {
        "filled": True,
        "profile_id": pid,
        "profile_name": str(row["name"]),
        "selector": composer_selector,
        "auto_sent": False,
        "hint": "已填入聊天输入框（未自动发送），请人工核对后按回车发送。",
    }

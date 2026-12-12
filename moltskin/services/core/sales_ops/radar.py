"""Active Social Prospecting Radar: keyword posts, competitor comments & decision-maker profile discovery."""

from __future__ import annotations

from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote_plus, urlparse

from .. import cdp, config, db, launcher, window_manager
from . import intake, store

RADAR_MODES = ("keyword_comments", "role_profiles", "current_page")

RADAR_PRESETS: list[dict[str, Any]] = [
    {
        "id": "b2b_oem_posts",
        "label": "出海 OEM / 工厂求购帖",
        "channel": "x",
        "mode": "keyword_comments",
        "keywords": "looking for OEM supplier OR manufacturer MOQ",
        "desc": "抓取发帖或评论区明确找供应链/工厂/报价的海外买家",
    },
    {
        "id": "li_founders",
        "label": "LinkedIn 品牌创始人 / 采购总监",
        "channel": "linkedin",
        "mode": "role_profiles",
        "role": "Founder OR Head of Procurement",
        "industry": "DTC consumer brand",
        "desc": "按决策人职位与行业搜目标主页，优先筛高净值品牌方",
    },
    {
        "id": "ig_dtc_brands",
        "label": "Instagram DTC 品牌与高粉红人",
        "channel": "instagram",
        "mode": "keyword_comments",
        "keywords": "skincare brand founder wholesale",
        "desc": "挖掘挂独立站/商务邮箱的海外品牌与垂类达人",
    },
    {
        "id": "tt_creators",
        "label": "TikTok 高粉带货博主与询盘评论区",
        "channel": "tiktok",
        "mode": "role_profiles",
        "role": "reviewer OR studio",
        "industry": "desk setup tech",
        "desc": "找高粉丝量垂类带货达人或扒竞品爆款视频下问价评论",
    },
    {
        "id": "yt_reviewers",
        "label": "YouTube 垂类测评频道（含商务邮箱）",
        "channel": "youtube",
        "mode": "role_profiles",
        "role": "review channel",
        "industry": "smart home gadgets",
        "desc": "筛选高客单垂类测评频道，沉淀合作线索",
    },
]

_PROFILE_URL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("linkedin", re.compile(r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_%-]{2,80})", re.I)),
    ("x", re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/([a-zA-Z0-9_]{2,30})(?:/?$|\?)", re.I)),
    ("instagram", re.compile(r"https?://(?:www\.)?instagram\.com/([a-zA-Z0-9_.]{2,32})(?:/?$|\?)", re.I)),
    ("tiktok", re.compile(r"https?://(?:www\.)?tiktok\.com/@([a-zA-Z0-9_.]{2,32})(?:/?$|\?)", re.I)),
    ("youtube", re.compile(r"https?://(?:www\.)?youtube\.com/@([a-zA-Z0-9_.-]{2,40})(?:/?$|\?)", re.I)),
]

_IGNORED_SLUGS = frozenset({
    "home", "explore", "search", "notifications", "messages", "settings", "login", "signup",
    "i", "compose", "hashtag", "intent", "share", "privacy", "tos", "about", "help",
    "reels", "direct", "accounts", "stories", "p", "reel", "tv", "watch", "feed", "shorts",
    "results", "channel", "playlist", "live", "following", "foryou", "upload", "discover",
    "company", "jobs", "mynetwork", "messaging", "in",
})

_BUYER_INTENT_RE = re.compile(
    r"(looking for|need a|seeking|recommend|anyone know|supplier|manufacturer|wholesale|"
    r"moq|oem|odm|quote|quotation|pricing|how much|dm me|interested|bulk|private label|"
    r"求推荐|找工厂|找供应商|多少钱|怎么买|合作|询价|报价|起订量|代工|批发)",
    re.I,
)
_DECISION_ROLE_RE = re.compile(
    r"(ceo|founder|co-founder|owner|president|partner|vp|vice president|director|"
    r"head of|procurement|buyer|sourcing|purchasing|brand manager|merchandising|"
    r"创始人|联合创始人|合伙人|总监|采购|品牌主理人|老板)",
    re.I,
)


def build_platform_radar_url(
    channel: str,
    mode: str,
    *,
    keywords: str = "",
    role: str = "",
    industry: str = "",
    target_url: str = "",
) -> str:
    """Build a real native platform search URL (or return validated competitor post/profile URL)."""
    clean_url = (target_url or "").strip()
    if clean_url:
        if not re.match(r"^https?://", clean_url, re.I):
            clean_url = "https://" + clean_url
        parsed = urlparse(clean_url)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return clean_url

    ch = store.normalize_channel(channel)
    if mode == "role_profiles":
        q_raw = " ".join(x.strip() for x in (role, industry, keywords) if x and x.strip()).strip()
    else:
        q_raw = " ".join(x.strip() for x in (keywords, industry, role) if x and x.strip()).strip()
    if not q_raw:
        return ""
    q = quote_plus(q_raw)

    if ch == "linkedin":
        if mode == "role_profiles":
            return f"https://www.linkedin.com/search/results/people/?keywords={q}"
        return f"https://www.linkedin.com/search/results/content/?keywords={q}"
    if ch == "x":
        tab = "user" if mode == "role_profiles" else "live"
        return f"https://x.com/search?q={q}&src=typed_query&f={tab}"
    if ch == "instagram":
        return f"https://www.instagram.com/explore/search/keyword/?q={q}"
    if ch == "tiktok":
        kind = "user" if mode == "role_profiles" else "video"
        return f"https://www.tiktok.com/search/{kind}?q={q}"
    if ch == "youtube":
        sp = "EgIQAg%253D%253D" if mode == "role_profiles" else "CAI%253D"
        return f"https://www.youtube.com/results?search_query={q}&sp={sp}"
    return f"https://www.google.com/search?q={q}"


def _build_suggested_opener(
    *,
    name: str,
    role_title: str,
    company: str,
    post_context: str,
    channel: str,
    mode: str,
) -> str:
    first = (name or "there").split()[0][:30]
    ctx_short = re.sub(r"\s+", " ", (post_context or "").strip())[:90]
    if channel == "xiaohongshu":
        if ctx_short:
            return f"{first} 您好，刚看到您提到「{ctx_short}」，我们正好长期服务同类需求，可以给您发一份透明报价和实拍参考，方便看看吗？"
        return f"{first} 您好，关注到您近期分享非常专业，冒昧打个招呼，方便交流一下合作可能性吗？"
    if mode == "keyword_comments" and ctx_short:
        return (
            f"Hi {first}, saw your note about \"{ctx_short}\". "
            "No hard pitch—we help similar teams with flexible MOQ & fast sampling. "
            "Happy to share a quick breakdown if you're still comparing options?"
        )
    role_bit = f" ({role_title})" if role_title else ""
    comp_bit = f" at {company}" if company else ""
    return (
        f"Hi {first}, noticed your work{role_bit}{comp_bit} and really liked what your team is building. "
        "We partner with similar brands on sourcing & growth—open to a quick hello?"
    )


def _derive_signal_reasons(
    *,
    role_title: str,
    followers: int,
    est_value: float,
    email: str,
    whatsapp: str,
    context_text: str,
    mode: str,
) -> tuple[str, list[str], list[str]]:
    """Return (intent_tier, tags, human_readable_signal_reasons)."""
    reasons: list[str] = []
    role_m = _DECISION_ROLE_RE.search(f"{role_title} {context_text[:200]}")
    if role_m:
        reasons.append(f"决策人身份：{role_m.group(0)}")
    intent_m = _BUYER_INTENT_RE.search(context_text)
    if intent_m:
        reasons.append(f"明确需求词：{intent_m.group(0)}")
    if followers >= 100_000:
        reasons.append(f"高粉垂类账号：{followers // 1000}K 粉")
    elif followers >= 10_000:
        reasons.append(f"中腰部垂类：{followers // 1000}K 粉")
    if est_value >= 5_000:
        reasons.append(f"高客单信号：${int(est_value):,}")
    if email:
        dom = email.split("@")[-1].lower() if "@" in email else ""
        if dom and dom not in ("gmail.com", "outlook.com", "yahoo.com", "qq.com", "163.com"):
            reasons.append(f"企业邮箱：{dom}")
        else:
            reasons.append("含直连邮箱")
    if whatsapp:
        reasons.append("含 WhatsApp/电话")
    if not reasons:
        reasons.append("竞品/关键词页命中" if mode == "keyword_comments" else "行业主页搜索命中")

    tier, tags = intake.score_high_value_tier(
        role_title=role_title or (role_m.group(0) if role_m else ""),
        followers_count=followers,
        estimated_value=est_value,
        text=context_text,
        has_direct_contact=bool(email or whatsapp),
    )
    if role_m and intent_m and tier == "A":
        tier = "S"
    return tier, tags, reasons[:5]


def extract_radar_candidates_from_snapshot(
    snap: dict[str, Any],
    *,
    channel: str,
    mode: str,
    source_query: str = "",
    profile_id: str = "",
    min_followers: int = 0,
    only_high_value: bool = False,
) -> list[dict[str, Any]]:
    """Parse real interactive links & page text from a zero-Runtime.enable CDP snapshot into high-value candidates."""
    page_url = str(snap.get("url") or "")
    page_title = str(snap.get("title") or "")
    page_text = str(snap.get("text") or "")
    elements = snap.get("elements") or []
    eff_channel = intake._infer_channel_from_url(page_url)
    if eff_channel == "other":
        eff_channel = store.normalize_channel(channel)

    lines = [ln.strip() for ln in page_text.splitlines() if ln.strip()]
    candidates: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()

    def _find_context_around(needle: str) -> str:
        low = needle.lower()
        for idx, ln in enumerate(lines):
            if low in ln.lower():
                # Read forward from the author's line so we don't bleed into the previous post/email
                window = lines[idx : min(len(lines), idx + 3)]
                return " · ".join(window)[:360]
        return ""

    # 1) Extract prospect profiles directly from interactive profile links (LinkedIn /in/, X /user, IG /user, TT /@user, YT /@user)
    for el in elements:
        if not isinstance(el, dict):
            continue
        href = str(el.get("href") or "").strip()
        label = str(el.get("label") or "").strip()
        if not href:
            continue
        if href.startswith("/"):
            parsed_page = urlparse(page_url)
            if parsed_page.scheme and parsed_page.netloc:
                href = f"{parsed_page.scheme}://{parsed_page.netloc}{href}"
        matched_ch = ""
        slug = ""
        for pat_ch, pat in _PROFILE_URL_PATTERNS:
            m = pat.match(href)
            if m:
                matched_ch = pat_ch
                slug = m.group(1).strip()
                break
        if not slug or slug.lower() in _IGNORED_SLUGS:
            continue
        sig = f"{matched_ch}:{slug.lower()}"
        if sig in seen_slugs:
            continue
        seen_slugs.add(sig)

        clean_label = re.sub(r"\s+", " ", label).strip()
        display_name = clean_label[:60] if (clean_label and len(clean_label) >= 2 and not clean_label.startswith("http")) else slug
        ctx = _find_context_around(display_name) or _find_context_around(slug) or clean_label
        parsed_ctx = intake.parse_lead_text(f"{display_name}\n{ctx}\n{href}") if ctx else {}

        followers = int(parsed_ctx.get("followers_count") or 0)
        if min_followers > 0 and followers < min_followers:
            continue
        est_val = float(parsed_ctx.get("estimated_value") or 0.0)
        email = str(parsed_ctx.get("email") or "")
        wa = str(parsed_ctx.get("whatsapp") or "")
        role_title = str(parsed_ctx.get("role_title") or "")
        company = str(parsed_ctx.get("company") or "")
        tier, tags, reasons = _derive_signal_reasons(
            role_title=role_title,
            followers=followers,
            est_value=est_val,
            email=email,
            whatsapp=wa,
            context_text=ctx or display_name,
            mode=mode,
        )
        if only_high_value and tier not in ("S", "A"):
            continue
        handle = f"@{slug}" if matched_ch in ("x", "instagram", "tiktok", "youtube") else slug
        opener = _build_suggested_opener(
            name=display_name,
            role_title=role_title,
            company=company,
            post_context=ctx,
            channel=matched_ch,
            mode=mode,
        )
        candidates.append({
            "name": display_name,
            "company": company,
            "role_title": role_title,
            "channel": matched_ch,
            "social_handle": handle,
            "profile_url": href.split("?")[0],
            "conversation_url": href.split("?")[0],
            "email": email,
            "whatsapp": wa,
            "followers_count": followers,
            "estimated_value": est_val,
            "intent_tier": tier,
            "tags": tags,
            "signal_reasons": reasons,
            "post_context": ctx or f"发现于 {page_title[:80]}",
            "source_mode": mode,
            "source_query": source_query or page_title[:100],
            "source_url": page_url,
            "profile_id": profile_id,
            "suggested_opener": opener,
        })
        if len(candidates) >= 24:
            break

    # 2) Extract direct high-intent comment/post lines containing emails or @handles
    for em in intake._EMAIL_RE.findall(page_text)[:12]:
        sig = f"email:{em.lower()}"
        if sig in seen_slugs:
            continue
        seen_slugs.add(sig)
        ctx = _find_context_around(em)
        parsed_ctx = intake.parse_lead_text(f"{em}\n{ctx}")
        followers = int(parsed_ctx.get("followers_count") or 0)
        if min_followers > 0 and followers < min_followers:
            continue
        tier, tags, reasons = _derive_signal_reasons(
            role_title=str(parsed_ctx.get("role_title") or ""),
            followers=followers,
            est_value=float(parsed_ctx.get("estimated_value") or 0.0),
            email=em,
            whatsapp=str(parsed_ctx.get("whatsapp") or ""),
            context_text=ctx or em,
            mode=mode,
        )
        if only_high_value and tier not in ("S", "A"):
            continue
        name = em.split("@")[0][:60]
        comp = em.split("@")[1].split(".")[0] if "@" in em else ""
        candidates.append({
            "name": name,
            "company": comp,
            "role_title": str(parsed_ctx.get("role_title") or ""),
            "channel": eff_channel if eff_channel != "other" else "email",
            "social_handle": "",
            "profile_url": page_url,
            "conversation_url": page_url,
            "email": em,
            "whatsapp": str(parsed_ctx.get("whatsapp") or ""),
            "followers_count": followers,
            "estimated_value": float(parsed_ctx.get("estimated_value") or 0.0),
            "intent_tier": tier,
            "tags": tags,
            "signal_reasons": reasons,
            "post_context": ctx or f"页面提取邮箱 ({page_title[:60]})",
            "source_mode": mode,
            "source_query": source_query or page_title[:100],
            "source_url": page_url,
            "profile_id": profile_id,
            "suggested_opener": _build_suggested_opener(
                name=name,
                role_title=str(parsed_ctx.get("role_title") or ""),
                company=comp,
                post_context=ctx,
                channel=eff_channel,
                mode=mode,
            ),
        })

    # 3) Fallback: if viewing a single prospect profile page directly, parse the profile header cleanly
    if not candidates and (page_title or page_text):
        parsed = intake.parse_lead_text(f"{page_title}\n{page_url}\n{page_text[:2000]}")
        clean_name = re.sub(
            r"\s*[-|·]\s*(LinkedIn|X|Twitter|Instagram|TikTok|YouTube|Gmail|Outlook|WhatsApp).*$",
            "",
            page_title,
            flags=re.I,
        ).strip()
        if clean_name:
            parsed["name"] = clean_name[:80]
        tier, tags, reasons = _derive_signal_reasons(
            role_title=parsed["role_title"],
            followers=parsed["followers_count"],
            est_value=parsed["estimated_value"],
            email=parsed["email"],
            whatsapp=parsed["whatsapp"],
            context_text=page_text[:500],
            mode=mode,
        )
        if not only_high_value or tier in ("S", "A"):
            candidates.append({
                "name": parsed["name"],
                "company": parsed["company"],
                "role_title": parsed["role_title"],
                "channel": eff_channel if eff_channel != "other" else parsed["channel"],
                "social_handle": parsed["social_handle"],
                "profile_url": page_url or parsed["profile_url"],
                "conversation_url": page_url or parsed["conversation_url"],
                "email": parsed["email"],
                "whatsapp": parsed["whatsapp"],
                "followers_count": parsed["followers_count"],
                "estimated_value": parsed["estimated_value"],
                "intent_tier": tier,
                "tags": tags,
                "signal_reasons": reasons,
                "post_context": parsed["last_message_snippet"] or page_text[:220],
                "source_mode": mode,
                "source_query": source_query or page_title[:100],
                "source_url": page_url,
                "profile_id": profile_id,
                "suggested_opener": _build_suggested_opener(
                    name=parsed["name"],
                    role_title=parsed["role_title"],
                    company=parsed["company"],
                    post_context=parsed["last_message_snippet"],
                    channel=eff_channel,
                    mode=mode,
                ),
            })

    tier_rank = {"S": 0, "A": 1, "B": 2, "C": 3}
    candidates.sort(key=lambda c: (tier_rank.get(c["intent_tier"], 9), -int(c.get("followers_count") or 0)))
    return candidates[:25]


def run_social_radar(
    *,
    profile_id: str,
    channel: str = "linkedin",
    mode: str = "keyword_comments",
    keywords: str = "",
    role: str = "",
    industry: str = "",
    target_url: str = "",
    scan_current_page: bool = False,
    min_followers: int = 0,
    only_high_value: bool = False,
) -> dict[str, Any]:
    """Launch/focus a bound social fingerprint window, open the radar target (or current page), and discover high-value candidates."""
    pid = (profile_id or "").strip()
    if not pid:
        raise ValueError("请先选择一个用于找客的社媒指纹窗口")

    with db.session() as conn:
        row = conn.execute(
            "SELECT id, name, status, user_data_dir FROM profiles WHERE id = ?",
            (pid,),
        ).fetchone()
    if row is None:
        raise KeyError("未找到所选的指纹窗口")

    eff_mode = mode if mode in RADAR_MODES else "keyword_comments"
    radar_url = "" if (scan_current_page or eff_mode == "current_page") else build_platform_radar_url(
        channel, eff_mode, keywords=keywords, role=role, industry=industry, target_url=target_url,
    )
    if not scan_current_page and eff_mode != "current_page" and not radar_url:
        raise ValueError("请输入意向关键词、目标职位/行业，或粘贴竞品/大V帖子链接")

    launched_now = False
    if row["status"] != "running":
        if scan_current_page or eff_mode == "current_page":
            raise ValueError(f"窗口「{row['name']}」当前未运行，请先打开窗口停留在目标页面，或关闭「仅抓当前页」让雷达自动打开搜索页")
        launcher.launch(pid)
        launched_now = True

    profile_dir = Path(config.stored_profile_directory(str(row["id"]), str(row["user_data_dir"])))
    if radar_url:
        tab = cdp.new_page(profile_dir, radar_url, background=False)
        tid = str(tab.get("target_id") or tab.get("id") or "")
        # Give dynamic SPA social feeds a brief moment to paint before snapshot
        time.sleep(1.6)
        snap = cdp.snapshot(profile_dir, target_id=tid, max_elements=150, include_text=True)
        try:
            window_manager.bring_profile_to_front(profile_dir)
        except Exception:  # noqa: BLE001
            pass
    else:
        snap = cdp.snapshot(profile_dir, max_elements=150, include_text=True)

    query_label = " / ".join(x.strip() for x in (keywords, role, industry, target_url) if x and x.strip()) or str(snap.get("title") or "")
    candidates = extract_radar_candidates_from_snapshot(
        snap,
        channel=channel,
        mode=eff_mode,
        source_query=query_label,
        profile_id=pid,
        min_followers=max(0, int(min_followers or 0)),
        only_high_value=bool(only_high_value),
    )
    save_res = store.save_radar_candidates(candidates)
    return {
        "profile_id": pid,
        "profile_name": str(row["name"]),
        "launched_now": launched_now,
        "radar_url": radar_url or str(snap.get("url") or ""),
        "page_title": str(snap.get("title") or ""),
        "found": len(candidates),
        "saved": save_res["saved"],
        "skipped_duplicate": save_res["skipped_duplicate"],
        "candidates": store.list_radar_candidates(status="pending"),
    }

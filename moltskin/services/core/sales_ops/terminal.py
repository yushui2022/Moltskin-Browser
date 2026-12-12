"""Interactive Window Terminal engine for Sales & Inquiry Hub.

Runs safe, structured browser-control & prospecting commands bound strictly to the
selected fingerprint window (never executes arbitrary host OS shell commands).
Supports `@N` element refs cached from the latest `snap` on each profile.
"""

from __future__ import annotations

from pathlib import Path
import shlex
import threading
from typing import Any
from urllib.parse import urlparse

from .. import cdp, config, db, launcher, window_manager
from . import assist, intake, radar, store

_INBOX_URLS: dict[str, str] = {
    "linkedin": "https://www.linkedin.com/messaging/",
    "x": "https://x.com/messages",
    "twitter": "https://x.com/messages",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "ig": "https://www.instagram.com/direct/inbox/",
    "tiktok": "https://www.tiktok.com/messages",
    "whatsapp": "https://web.whatsapp.com/",
    "wa": "https://web.whatsapp.com/",
    "email": "https://mail.google.com/mail/u/0/#inbox",
    "gmail": "https://mail.google.com/mail/u/0/#inbox",
    "xiaohongshu": "https://creator.xiaohongshu.com/message/index",
    "xhs": "https://creator.xiaohongshu.com/message/index",
    "youtube": "https://studio.youtube.com/",
}

_REF_CACHE_LOCK = threading.Lock()
_LAST_REFS: dict[str, dict[str, str]] = {}

HELP_TEXT = """Moltskin 窗口终端 · 可用命令（直接操控当前绑定的指纹浏览器窗口）：
  status                         查看绑定指纹窗口运行状态与当前标签页
  launch                         启动绑定指纹窗口（并自动定位到客户会话页）
  inbox [平台]                   直达当前社媒平台私信收件箱（如 inbox linkedin / x / ig / wa）
  open <url> | goto <url>        当前标签页跳转到指定链接（省略 url 则跳客户主页）
  newtab <url>                   在绑定窗口新建标签页打开链接
  back | forward | reload        浏览器后退 / 前进 / 刷新
  tabs                           列出全部打开的标签页（带编号）
  tab <序号>                     切换到指定编号的标签页
  snap [筛选词]                  抓取当前页安全只读快照并生成 @1..@N 元素编号
  click <@N 或 CSS选择器>        仿真点击元素（例如：click @3）
  fill <@N 或 CSS选择器> <文本>  仿真输入文本（不自动回车发送，防误发）
  press <Enter|Escape|Tab>       向当前焦点发送按键
  scroll [down|up|top|bottom]    滚动当前页面（用于翻看评论区/聊天记录）
  capture                        一键抓取当前页客户并直接建档绑定此指纹窗口
  grab [--save]                  提取当前页高净值线索（加 --save 存入找客雷达）
  sync                           预览当前标签页文字，不写入客户记录
  ai [破冰|接话|报价|回温|约聊]  结合当前客户上下文生成 3 版高情商话术
  note <跟进内容>                将一条跟进记录写入当前客户档案
  focus                          将外部桌面指纹窗口置顶到前台
  help                           显示帮助
"""


def _safe_http_url(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if not clean.startswith(("http://", "https://")):
        clean = "https://" + clean
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"无效的网页链接：{raw}")
    return clean


def _resolve_ref(profile_id: str, target: str) -> str:
    tok = (target or "").strip()
    if tok.startswith("@") and tok[1:].isdigit():
        with _REF_CACHE_LOCK:
            sel = (_LAST_REFS.get(profile_id) or {}).get(tok)
        if not sel:
            raise ValueError(f"未找到元素编号 {tok}，请先执行 snap 刷新当前页元素编号")
        return sel
    return tok


def _load_profile(profile_id: str) -> tuple[dict[str, Any], Path]:
    with db.session() as conn:
        row = conn.execute(
            "SELECT id, name, status, user_data_dir, social_platform FROM profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
    if row is None:
        raise KeyError("绑定的指纹窗口不存在")
    info = dict(row)
    pdir = Path(config.stored_profile_directory(str(info["id"]), str(info["user_data_dir"])))
    return info, pdir


def _require_running(info: dict[str, Any]) -> None:
    if info.get("status") != "running":
        raise ValueError(f"窗口「{info.get('name')}」未运行，可先输入 launch 启动该指纹窗口")


def exec_window_terminal(
    command: str,
    *,
    profile_id: str = "",
    lead_id: str = "",
    target_id: str = "",
) -> dict[str, Any]:
    """Execute one structured browser-control / sales command against the bound fingerprint window."""
    raw = (command or "").strip()
    if not raw:
        return {"ok": True, "command": "", "output": HELP_TEXT.strip(), "refresh_lead": False, "refresh_live": False}

    lead: dict[str, Any] | None = None
    if lead_id:
        lead = store.get_lead(lead_id)
    pid = (profile_id or (lead.get("profile_id") if lead else "") or "").strip()

    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    cmd = tokens[0].lower().lstrip("/")
    args = tokens[1:]

    if cmd in ("help", "?", "h"):
        return {"ok": True, "command": raw, "output": HELP_TEXT.strip(), "refresh_lead": False, "refresh_live": False}

    if cmd == "note":
        if not lead:
            raise ValueError("请先在左侧选择一位客户，再使用 note 记录跟进内容")
        text = raw.split(None, 1)[1].strip() if " " in raw else ""
        if not text:
            raise ValueError("用法：note <要记录的跟进内容>")
        updated = store.add_activity(lead["id"], kind="note", direction="outbound", content=text, profile_id=pid)
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 已记入「{updated['name']}」的跟进记录（共 {len(updated.get('activities') or [])} 条）",
            "refresh_lead": True,
            "refresh_live": False,
        }

    if cmd == "ai":
        if not lead:
            raise ValueError("请先在左侧选择一位客户，再使用 ai 生成话术")
        hint = " ".join(args).strip().lower()
        sc = "inquiry_reply"
        if any(k in hint for k in ("破冰", "ice", "first")):
            sc = "icebreaker"
        elif any(k in hint for k in ("报价", "quote", "price")):
            sc = "quote_offer"
        elif any(k in hint for k in ("回温", "48", "warm", "follow")):
            sc = "followup_warmup"
        elif any(k in hint for k in ("约", "call", "wa", "whatsapp")):
            sc = "book_call"
        lang = "zh" if any(k in hint for k in ("zh", "中文")) else "en"
        res = assist.generate_reply_options(lead["id"], scenario=sc, language=lang)
        lines = [f"[AI 话术 · {res['provider']} · 场景={sc} · 语言={lang}]"]
        for i, opt in enumerate(res.get("options") or [], 1):
            lines.append(f"\n({i}) 【{opt['style']}】\n{opt['text']}")
        return {
            "ok": True,
            "command": raw,
            "output": "\n".join(lines),
            "ai_options": res.get("options") or [],
            "refresh_lead": False,
            "refresh_live": False,
        }

    # All commands below require a bound fingerprint window
    if not pid:
        raise ValueError("当前客户尚未绑定指纹窗口，请先在右侧选择一个绑定指纹窗口")
    info, pdir = _load_profile(pid)

    if cmd == "status":
        status = str(info.get("status") or "stopped")
        lines = [f"窗口：{info['name']} ({pid})", f"状态：{status}"]
        if status == "running":
            try:
                pages = cdp.list_pages(pdir)
                lines.append(f"标签页：{len(pages)} 个")
                for idx, p in enumerate(pages, 1):
                    lines.append(f"  [{idx}] {p.get('title') or '(无标题)'} — {p.get('url') or ''}")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"读取标签页提示：{exc}")
        return {"ok": True, "command": raw, "output": "\n".join(lines), "refresh_lead": False, "refresh_live": False}

    if cmd == "launch":
        if lead:
            res = assist.open_lead_chat(lead["id"], override_profile_id=pid)
            return {
                "ok": True,
                "command": raw,
                "output": f"✓ 窗口「{res['profile_name']}」已就绪 -> {res.get('url') or '当前页'}",
                "refresh_lead": True,
                "refresh_live": True,
            }
        if info["status"] != "running":
            launcher.launch(pid)
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 指纹窗口「{info['name']}」已启动",
            "refresh_lead": False,
            "refresh_live": True,
        }

    if cmd == "inbox":
        plat = (args[0] if args else "").strip().lower()
        if not plat:
            plat = str((lead.get("channel") if lead else "") or info.get("social_platform") or "").strip().lower()
        if not plat:
            low_name = str(info.get("name") or "").lower()
            for key in ("linkedin", "whatsapp", "instagram", "tiktok", "youtube", "gmail", "xiaohongshu", "twitter"):
                if key in low_name:
                    plat = key
                    break
        url = _INBOX_URLS.get(plat) or _INBOX_URLS["linkedin"]
        if info["status"] != "running":
            launcher.launch(pid)
        cdp.navigate(pdir, url, wait_until="domcontentloaded")
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 已在「{info['name']}」打开收件箱 -> {url}",
            "refresh_lead": False,
            "refresh_live": True,
        }

    if cmd in ("capture", "save-lead"):
        _require_running(info)
        scanned = intake.scan_window_for_leads(pid)
        cands = scanned.get("candidates") or []
        if not cands:
            raise ValueError("当前页面未能识别出有效客户信息，请先打开客户主页或私信对话页再执行 capture")
        top = cands[0]
        conflicts = top.get("conflicts") or []
        if conflicts:
            ex = conflicts[0]
            return {
                "ok": True,
                "command": raw,
                "output": f"ℹ 客户已存在于档案中：「{ex.get('name')}」（绑定窗口：{ex.get('profile_name') or '未绑窗'}），已定位到该客户避免重复建档",
                "created_lead_id": ex.get("lead_id") or "",
                "refresh_lead": True,
                "refresh_live": False,
            }
        created = store.create_lead(
            {
                "name": top.get("name") or scanned.get("page_title") or "新社媒客户",
                "company": top.get("company") or "",
                "role_title": top.get("role_title") or "",
                "channel": top.get("channel") or "other",
                "social_handle": top.get("social_handle") or "",
                "email": top.get("email") or "",
                "whatsapp": top.get("whatsapp") or "",
                "phone": top.get("phone") or "",
                "profile_id": pid,
                "intent_tier": top.get("intent_tier") or "A",
                "stage": "chatting" if "/messag" in str(top.get("conversation_url") or "").lower() or "/direct/" in str(top.get("conversation_url") or "").lower() else "to_contact",
                "estimated_value": float(top.get("estimated_value") or 0),
                "followers_count": int(top.get("followers_count") or 0),
                "profile_url": top.get("profile_url") or scanned.get("page_url") or "",
                "conversation_url": top.get("conversation_url") or scanned.get("page_url") or "",
                "last_message_snippet": top.get("last_message_snippet") or "",
                "notes": top.get("notes") or top.get("last_message_snippet") or "",
                "tags": top.get("tags") or [],
                "source_type": "window_capture",
            }
        )
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 已从当前页建档并绑定「{info['name']}」：[{created['intent_tier']}级] {created['name']} ({created['id']})",
            "created_lead_id": created["id"],
            "refresh_lead": True,
            "refresh_live": False,
        }

    if cmd in ("open", "goto", "nav", "navigate"):
        target_raw = args[0] if args else ((lead.get("conversation_url") or lead.get("profile_url")) if lead else "")
        if not target_raw:
            raise ValueError("用法：goto <https://...>（或先为当前客户填写主页链接）")
        url = _safe_http_url(target_raw)
        if info["status"] != "running":
            launcher.launch(pid)
        cdp.navigate(pdir, url, wait_until="domcontentloaded")
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 已在「{info['name']}」跳转到 {url}",
            "refresh_lead": False,
            "refresh_live": True,
        }

    if cmd == "newtab":
        target_raw = args[0] if args else ((lead.get("conversation_url") or lead.get("profile_url")) if lead else "about:blank")
        url = "about:blank" if target_raw == "about:blank" else _safe_http_url(target_raw)
        _require_running(info)
        tab = cdp.new_page(pdir, url, background=False)
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 已新建标签页 ({tab.get('target_id') or ''}) -> {url}",
            "refresh_lead": False,
            "refresh_live": True,
        }

    if cmd in ("back", "forward", "reload"):
        _require_running(info)
        cdp.navigate_history(pdir, action=cmd)
        return {"ok": True, "command": raw, "output": f"✓ 已执行浏览器 {cmd}", "refresh_lead": False, "refresh_live": True}

    if cmd == "tabs":
        _require_running(info)
        pages = cdp.list_pages(pdir)
        lines = [f"共 {len(pages)} 个标签页："]
        for idx, p in enumerate(pages, 1):
            lines.append(f"  [{idx}] {str(p.get('title') or '(无标题)')[:50]} | {p.get('url') or ''}")
        return {"ok": True, "command": raw, "output": "\n".join(lines), "refresh_lead": False, "refresh_live": False}

    if cmd == "tab":
        _require_running(info)
        if not args:
            raise ValueError("用法：tab <编号>（先用 tabs 查看编号）")
        pages = cdp.list_pages(pdir)
        sel = args[0]
        if sel.isdigit():
            idx = int(sel) - 1
            if idx < 0 or idx >= len(pages):
                raise ValueError(f"标签页编号超出范围（1..{len(pages)}）")
            tid = str(pages[idx].get("target_id") or pages[idx].get("id") or "")
        else:
            tid = sel
        cdp.activate_page(pdir, tid)
        return {"ok": True, "command": raw, "output": f"✓ 已切换到标签页 {sel}", "refresh_lead": False, "refresh_live": True}

    if cmd in ("snap", "snapshot"):
        _require_running(info)
        snap = cdp.snapshot(pdir, max_elements=60, include_text=True)
        kw = " ".join(args).strip().lower()
        elements = snap.get("elements") or []
        ref_map: dict[str, str] = {}
        lines = [
            f"页面：{snap.get('title') or '(无标题)'}",
            f"URL ：{snap.get('url') or ''}",
            "--- 可交互元素（可用 click @N / fill @N <内容> 操作）---",
        ]
        shown = 0
        for idx, el in enumerate(elements, 1):
            sel = str(el.get("selector") or "").strip()
            if not sel:
                continue
            ref = f"@{idx}"
            ref_map[ref] = sel
            label = str(el.get("label") or el.get("href") or "").strip().replace("\n", " ")[:60]
            tag = str(el.get("tag") or el.get("role") or "")
            if kw and kw not in f"{label} {sel} {tag}".lower():
                continue
            lines.append(f"  {ref:<4} <{tag:<9}> {label or sel}")
            shown += 1
            if shown >= 24:
                break
        with _REF_CACHE_LOCK:
            _LAST_REFS[pid] = ref_map
        excerpt = " ".join(str(snap.get("text") or "").split())[:260]
        if excerpt:
            lines.append("--- 正文摘录 ---")
            lines.append(excerpt)
        return {"ok": True, "command": raw, "output": "\n".join(lines), "refresh_lead": False, "refresh_live": False}

    if cmd == "click":
        _require_running(info)
        if not args:
            raise ValueError("用法：click <@N 或 CSS选择器>")
        selector = _resolve_ref(pid, args[0])
        cdp.click(pdir, selector)
        return {"ok": True, "command": raw, "output": f"✓ 已点击 {args[0]} ({selector})", "refresh_lead": False, "refresh_live": False}

    if cmd in ("fill", "type"):
        _require_running(info)
        if len(args) < 2:
            raise ValueError("用法：fill <@N 或 CSS选择器> <要输入的文本>")
        selector = _resolve_ref(pid, args[0])
        # Preserve original spacing in the value portion
        after_cmd = raw.split(None, 2)
        value = after_cmd[2].strip() if len(after_cmd) >= 3 else " ".join(args[1:])
        cdp.fill(pdir, selector, value, clear=False, submit=False)
        return {
            "ok": True,
            "command": raw,
            "output": f"✓ 已向 {args[0]} 仿真输入 {len(value)} 字（未自动发送，如需回车可执行 press Enter）",
            "refresh_lead": False,
            "refresh_live": False,
        }

    if cmd == "press":
        _require_running(info)
        key = args[0] if args else "Enter"
        cdp.press_key(pdir, key)
        return {"ok": True, "command": raw, "output": f"✓ 已发送按键 {key}", "refresh_lead": False, "refresh_live": False}

    if cmd == "scroll":
        _require_running(info)
        direction = (args[0] if args else "down").lower()
        delta_map = {"down": 650.0, "up": -650.0, "bottom": 2400.0, "top": -2400.0}
        dy = delta_map.get(direction, 650.0)
        cdp.scroll(pdir, delta_y=dy)
        return {"ok": True, "command": raw, "output": f"✓ 页面已向 {direction} 滚动 ({int(dy)}px)", "refresh_lead": False, "refresh_live": False}

    if cmd in ("grab", "extract"):
        _require_running(info)
        save_flag = "--save" in args or "-s" in args
        snap = cdp.snapshot(pdir, max_elements=150, include_text=True)
        cands = radar.extract_radar_candidates_from_snapshot(
            snap,
            channel=(lead.get("channel") if lead else "linkedin") or "linkedin",
            mode="current_page",
            source_query=str(snap.get("title") or ""),
            profile_id=pid,
        )
        lines = [f"从「{snap.get('title') or snap.get('url')}」提取到 {len(cands)} 位潜在客户："]
        for i, c in enumerate(cands[:10], 1):
            sigs = " / ".join((c.get("signal_reasons") or [])[:3])
            contact = c.get("email") or c.get("social_handle") or c.get("profile_url") or ""
            lines.append(f"  {i}. [{c['intent_tier']}级] {c['name']} ({contact}) — {sigs}")
        if save_flag and cands:
            sv = store.save_radar_candidates(cands)
            lines.append(f"\n✓ 已存入「社媒找客雷达」候选流：新增 {sv['saved']} 位（去重跳过 {sv['skipped_duplicate']} 位）")
        elif cands:
            lines.append("\n提示：运行 grab --save 可一键存入「社媒找客雷达」候选流")
        return {
            "ok": True,
            "command": raw,
            "output": "\n".join(lines),
            "refresh_lead": False,
            "refresh_radar": bool(save_flag and cands),
            "refresh_live": False,
        }

    if cmd == "sync":
        if not lead:
            raise ValueError("请先选择客户")
        res = assist.sync_window_messages(lead["id"], override_profile_id=pid, target_id=target_id)
        return {
            "ok": True,
            "command": raw,
            "output": f"{res['hint']}\n{res['url']}\n{res['preview']}",
            "refresh_lead": False,
            "refresh_live": False,
        }

    if cmd == "focus":
        _require_running(info)
        window_manager.bring_profile_to_front(pdir)
        return {"ok": True, "command": raw, "output": f"✓ 已将外部桌面窗口「{info['name']}」置顶到前台", "refresh_lead": False, "refresh_live": False}

    raise ValueError(f"未知命令：{cmd}（输入 help 查看支持的窗口控制命令）")

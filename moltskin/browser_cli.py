"""Code-driven CLI & batch runtime for external AI agents (Claude Code, Codex, Antigravity, Cursor).

Design inspired by ego(lite)'s token-efficient heredoc + snapshot/@ref workflow,
extended with Moltskin's multi-profile isolation, per-profile proxy, and multi-version
open-source Chromium kernels (159 / 158 / 156). Completely decoupled from Moltskin's
built-in AI Agent (`/api/v1/agent/*`) so external and built-in agents never conflict.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import base64
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
import unicodedata
from urllib.parse import urlparse

import httpx
from moltskin.client import MoltskinClient, MoltskinError, detect_caller_agent
from moltskin.input_mode import InputMode, normalize_input_mode, parse_request_input_mode, resolve_input_mode

ROOT = Path(__file__).resolve().parents[1]
_PACKAGED_SKILL_DIR = Path(__file__).resolve().parent / "_skills" / "moltskin-browser"
SKILL_SOURCE_DIR = (
    ROOT / "skills" / "moltskin-browser"
    if (ROOT / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    else _PACKAGED_SKILL_DIR
)

_REF_RE = re.compile(r"^@e?(\d+)$")

_TRANSIENT_CODES = {
    "ELEMENT_NOT_FOUND",
    "ELEMENT_DETACHED",
    "ELEMENT_NOT_VISIBLE",
    "NODE_NOT_FOUND",
    "EXECUTION_CONTEXT_DESTROYED",
    "TARGET_BUSY",
    "TIMEOUT",
    "SNAPSHOT_UNAVAILABLE",
}

_TRANSIENT_HTTP_STATUSES = {408, 429, 502, 503, 504}


class BrowserCLIError(RuntimeError):
    """Structured error with transient vs. permanent classification."""

    def __init__(self, code: str, message: str, *, transient: bool = False):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.transient = transient


API_SCHEMA: dict[str, dict[str, str]] = {
    "profiles": {
        "use_default_browser(focus=False)": (
            "Select and launch the personal Default Main Browser ('个人浏览器'). Called automatically when --profile is omitted."
        ),
        "list_profiles(group='', tag='', running_only=False)": (
            "List isolated Moltskin panel profiles (id, serial_number, name, running, is_default_browser, group_id, group_name, tags, proxy_id, proxy_summary, kernel_version)."
        ),
        "create_profile(name, os_family='auto', kernel='', proxy='', proxy_id=None, group_id=None, tags=None, remark='', startup_urls=None, launch=True)": (
            "Explicitly create a new fingerprint profile in the control panel (and optionally launch & select it)."
        ),
        "use_profile(name_or_id, create=True, kernel='', proxy='', os_family='auto')": (
            "Select an existing panel profile (or auto-create if create=True) and launch it. Never touches built-in Agent state."
        ),
        "stop_profile(profile_id=None)": "Stop the active or specified profile.",
    },
    "tabs": {
        "list_tabs()": "List open tabs in the active profile.",
        "open_or_reuse_tab(url, wait=True, timeout=20.0)": (
            "Reuse an existing tab matching url/origin (or about:blank), or open a new tab, activate it, and navigate."
        ),
        "new_tab(url='about:blank')": "Open a new tab and make it active.",
        "use_tab(target_id)": "Switch active tab handle by target_id and restore its cached @N refs.",
        "activate_tab(target_id=None)": "Bring the tab active inside Chromium (without stealing OS window focus).",
        "close_tab(target_id=None)": "Close the active or specified tab.",
        "go_back(timeout=15.0) / go_forward(timeout=15.0) / reload(timeout=15.0)": "Navigate browser history or reload the active tab.",
    },
    "inspect": {
        "snapshot_text(max_elements=80, include_text=True, text_limit=2400, scope='all')": (
            "Compact page digest with persistent @1/@2/... refs (pierces open Shadow DOM & same-origin iframes; scope='all'|'viewport')."
        ),
        "js(expression, isolated=True, await_promise=True)": (
            "Evaluate JavaScript in the active tab (defaults to isolated world to avoid main-world probes)."
        ),
        "screenshot(path=None, full_page=False)": "Save PNG screenshot to disk and return the file path.",
        "capture_network_json(url, url_patterns, timeout=8.0, min_captures=1, max_captures=6)": (
            "Navigate and passively capture matching JSON XHR/Fetch responses without Runtime.enable."
        ),
        "cdp(method, params=None, browser_level=False)": (
            "Raw safe CDP escape hatch (enforces stealth policy: blocks Runtime/Debugger/Console.enable)."
        ),
    },
    "interact": {
        "click(target=None, x=None, y=None, button='left', click_count=1, humanize=None, speed=1.0, dialog=None, prompt_text='', retries=3)": (
            "Click @N, a locator, selector, or (x, y). Follows session input_mode (default 'auto': biometric on social/high-risk sites, fast on normal tasks) unless humanize=True/False/'fast'/'human'. "
            "Returns new tabs in popups. Pass dialog='accept'|'dismiss' for an expected dialog."
        ),
        "fill(target, value, clear=True, submit=False, humanize=None, speed=1.0, retries=3)": (
            "Fill input/textarea/select resolved via @N, loc=..., or selector (with post-fill verification & recovery)."
        ),
        "select_option(target, value, humanize=None, retries=3)": "Select a <select> option by value or visible label.",
        "upload(target, files)": "Upload one or more local file paths into an <input type='file'>.",
        "hover(target=None, x=None, y=None, humanize=None, speed=1.0, retries=2)": "Hover over element or (x, y) coordinates.",
        "move_mouse(x, y, humanize=None, speed=1.0)": "Move mouse cursor to viewport (x, y) coordinates.",
        "drag(source=None, target=None, source_x=None, source_y=None, target_x=None, target_y=None, humanize=None, speed=1.0)": (
            "Drag and drop between two selectors/@N refs or (x, y) coordinate pairs."
        ),
        "press(key, humanize=None, speed=1.0)": "Press keyboard key (e.g. 'Enter', 'Escape', 'Tab', 'Backspace').",
        "scroll(delta_y=600, delta_x=0, target=None, x=None, y=None, humanize=None, speed=1.0)": "Scroll the active page or a specific container.",
        "handle_dialog(accept=True, prompt_text='')": "Accept or dismiss an already-open JS alert/confirm/prompt dialog.",
        "wait_for_download(action, save_dir=None, timeout=30.0, humanize=None)": (
            "Configure download directory, invoke action (callable or target to click), wait for completion, and return {path, name, size}."
        ),
        "wait_for(selector=None, text=None, url_contains=None, state='visible', timeout=15.0)": (
            "Wait for a selector (visible, attached or hidden), page text or URL substring."
        ),
        "wait_for_human(reason='请完成人工验证', url_contains=None, selector=None, text=None, timeout=180.0)": (
            "Notify user to handle 2FA/login/CAPTCHA in the visible window and auto-resume once condition is met."
        ),
    },
    "social": {
        "get_totp(platform='')": "Generate the current 6-digit RFC 6238 2FA TOTP code for the active profile.",
        "autofill(submit=False, platform='', speed=1.15)": "Detect visible login/2FA inputs on the active page and human-type saved credentials.",
        "autofill_email_otp(submit=False, timeout_sec=12.0)": "Fetch and fill the latest email verification code bound to the active profile.",
        "autofill_sms_otp(submit=False, timeout_sec=10.0)": "Fetch and fill the latest SMS verification code bound to the active profile.",
        "paste_human(text, target=None, clear=False, submit=False, speed=1.2)": "Type text character-by-character with biometric cadence (no Ctrl+V paste event).",
        "warmup(preset='social_global', urls=None, dwell_seconds=2.0, scroll_rounds=2)": "Run Cookie Robot warm-up ('social_global', 'ecommerce_us', 'tech_creator', or custom urls).",
        "broadcast(action='navigate', profiles=None, url='', text='', texts_per_window=None, selector='', delta_y=500.0, clear=False, submit=False, speed=1.3)": "Synchronize an action ('navigate', 'paste_same', 'paste_unique', 'scroll') across multiple open windows.",
        "arrange_windows(layout='grid', profiles=None, columns=0)": "Tile or cascade open browser windows ('grid', 'horizontal', or 'cascade').",
        "stage_social_media(file_path)": "Ingest a local video/image into Moltskin's media vault and return its /api/v1/social-ops/media/... URL.",
        "schedule_social_post(title, content_body='', media_paths=None, media_urls=None, profile='', platform='TikTok', scheduled_at='', target_url='', jitter_minutes=12, slice_duration_min=10, swap_out_after=True, publish_mode='auto', run_now=False)": "Push a video/image post into the Social Calendar (optional run_now=True to execute immediately).",
        "fanout_social_post(title, profiles, content_body='', media_paths=None, media_urls=None, platform='', scheduled_at='', target_url='', stagger_minutes=15, jitter_minutes=12, auto_match_platform=True, slice_duration_min=10, swap_out_after=True, publish_mode='auto')": "Fan out one post across multiple windows with automatic staggered scheduling.",
        "batch_schedule_social_posts(items, profile='', platform='TikTok', start_at='', interval_minutes=720, jitter_minutes=12, swap_out_after=True, publish_mode='auto')": "Batch-schedule multiple posts with staggered intervals (auto-stages media_paths).",
        "list_social_calendar(month='', profile='', status='all')": "List scheduled or completed Social Calendar tasks.",
        "run_social_calendar_task(task_id)": "Immediately execute a scheduled Social Calendar task inside a managed time-slice.",
    },
    "util": {
        "log(*args)": "Print structured message to stdout.",
        "help(topic='')": "Print API reference (topics: profiles, tabs, inspect, interact, social, util).",
        "sleep(seconds)": "Pause briefly between steps.",
        "set_input_mode(mode)": "Set input mode: 'auto' (social/high-risk biometric, normal fast), 'fast', or 'human'.",
        "set_pace(enabled)": "Override randomized inter-action human pacing on/off.",
        "set_draft_only(enabled=True)": "Enable/disable hard publish safety lock (blocks clicking publish/send/checkout targets while allowing draft saves).",
    },
}


def format_api_help(topic: str = "") -> str:
    topic_norm = (topic or "").strip().lower()
    if topic_norm and topic_norm in API_SCHEMA:
        sections = {topic_norm: API_SCHEMA[topic_norm]}
    else:
        sections = API_SCHEMA
    lines = ["Moltskin Browser Batch API (stdin heredoc helpers):"]
    for sec, entries in sections.items():
        lines.append(f"\n[{sec}]")
        for sig, desc in entries.items():
            lines.append(f"  {sig}")
            lines.append(f"    {desc}")
    lines.append(
        "\nTarget locators: @1 (from snapshot_text), loc=css:..., loc=text:..., "
        "loc=role:button:Submit, loc=href:..., or raw CSS selector."
    )
    return "\n".join(lines)


_SERIAL_REF_RE = re.compile(r"^#(\d+)$")

_PERSONAL_BROWSER_ALIASES = frozenset(
    {
        "个人浏览器",
        "个人主浏览器",
        "主浏览器",
        "默认浏览器",
        "我的主浏览器",
        "personal browser",
        "default browser",
    }
)

_CLI_PUBLISH_HINT_RE = re.compile(
    r"(post|tweet|publish|submit|reply|send|share|confirm|delete|remove|"
    r"checkout|place\s*order|pay\s*now|"
    r"发布|发帖|推文|发送|提交|确认发布|删除|群发|投稿|立即投稿|发布笔记|发表|上架|下架|改价|支付|付款|确认支付|立即购买)",
    re.IGNORECASE,
)

_CLI_DRAFT_SAFE_RE = re.compile(
    r"(save\s*(?:as\s*|to\s*)?drafts?|draft\s*only|保存.{0,6}草稿|存.{0,4}草稿|提交草稿|暂存草稿|草稿箱)",
    re.IGNORECASE,
)


def _is_cli_publish_hint(text: str) -> bool:
    raw = (text or "").strip()
    if not raw or _CLI_DRAFT_SAFE_RE.search(raw):
        return False
    return bool(_CLI_PUBLISH_HINT_RE.search(raw))


def _fetch_profiles_page(
    client: Any,
    *,
    identity_only: bool = False,
    include_personal: bool = False,
    page: int = 1,
    page_size: int = 200,
) -> list[dict[str, Any]]:
    """Call client.list_profiles while staying compatible with minimal test doubles."""
    if include_personal and not identity_only:
        try:
            return list(client.list_profiles(include_personal=True, page=page, page_size=page_size))
        except TypeError:
            pass
    try:
        return list(client.list_profiles(identity_only=identity_only, page=page, page_size=page_size))
    except TypeError:
        return list(client.list_profiles())


def _list_all_full_profiles(client: Any, *, include_personal: bool = True) -> list[dict[str, Any]]:
    page = 1
    page_size = 200
    out: list[dict[str, Any]] = []
    last_id = None
    while True:
        batch = _fetch_profiles_page(
            client,
            identity_only=False,
            include_personal=include_personal,
            page=page,
            page_size=page_size,
        )
        out.extend(batch)
        if len(batch) < page_size:
            return out
        tail_id = batch[-1].get("id")
        if tail_id == last_id:
            return out
        last_id = tail_id
        page += 1


def _compute_serial_map(profiles: list[dict[str, Any]]) -> dict[str, int]:
    """Compute stable 1-based #serial_number matching the UI table (excluding Personal Browser)."""
    eligible = [
        p
        for p in profiles
        if isinstance(p, dict)
        and not p.get("is_default_browser")
        and str(p.get("id") or "") != "pf_default_personal"
    ]
    ordered = sorted(
        eligible,
        key=lambda p: (
            0 if int(p.get("sort_order") or 0) > 0 else 1,
            int(p.get("sort_order") or 0),
            str(p.get("created_at") or ""),
            str(p.get("id") or ""),
        ),
    )
    return {str(p.get("id") or ""): idx for idx, p in enumerate(ordered, start=1)}


def _format_profile_summary(p: dict[str, Any], serial_map: dict[str, int]) -> dict[str, Any]:
    pid = str(p.get("id") or "")
    is_def = bool(p.get("is_default_browser", False)) or pid == "pf_default_personal"
    grp = p.get("group") if isinstance(p.get("group"), dict) else {}
    group_id = str(p.get("group_id") or grp.get("id") or "")
    group_name = str(p.get("group_name") or grp.get("name") or "")
    px = p.get("proxy") if isinstance(p.get("proxy"), dict) else {}
    proxy_id = str(p.get("proxy_id") or px.get("id") or "")
    if px:
        px_bits = [str(px.get("exit_ip") or px.get("host") or px.get("name") or "").strip()]
        if px.get("country"):
            px_bits.append(str(px["country"]).strip())
        proxy_summary = " ".join(b for b in px_bits if b) or proxy_id or "proxy"
    elif proxy_id:
        proxy_summary = proxy_id
    else:
        proxy_summary = "direct"
    tags_raw = p.get("tags")
    tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
    kernel_ver = (
        (p.get("fingerprint") or {}).get("chromium_kernel_version", "")
        if isinstance(p.get("fingerprint"), dict)
        else ""
    ) or str(p.get("chromium_kernel_version") or p.get("chromium_version") or "")
    serial = 0 if is_def else int(serial_map.get(pid, p.get("serial_number") or p.get("sequence") or 0))
    return {
        "id": pid,
        "serial_number": serial,
        "name": p.get("name", ""),
        "running": bool(p.get("running") or p.get("status") == "running"),
        "is_default_browser": is_def,
        "group_id": group_id,
        "group_name": group_name,
        "tags": tags,
        "proxy_id": proxy_id,
        "proxy_summary": proxy_summary,
        "kernel_version": kernel_ver,
    }


def _filter_profile_summaries(
    items: list[dict[str, Any]],
    *,
    group: str = "",
    tag: str = "",
    running_only: bool = False,
) -> list[dict[str, Any]]:
    out = items
    if running_only:
        out = [item for item in out if item.get("running")]
    g_clean = (group or "").strip().lower()
    if g_clean:
        out = [
            item
            for item in out
            if str(item.get("group_id") or "").lower() == g_clean
            or g_clean in str(item.get("group_name") or "").lower()
        ]
    t_clean = (tag or "").strip().lower()
    if t_clean:
        out = [
            item
            for item in out
            if any(t_clean == str(t).lower() or t_clean in str(t).lower() for t in (item.get("tags") or []))
        ]
    return out


def _available_profiles_hint(client: Any, *, limit: int = 8) -> str:
    try:
        full = _list_all_full_profiles(client, include_personal=True)
        smap = _compute_serial_map(full)
        summaries = [_format_profile_summary(p, smap) for p in full]
        summaries.sort(
            key=lambda x: (
                0 if x.get("is_default_browser") else (1 if x["serial_number"] > 0 else 2),
                x["serial_number"],
                str(x["name"]),
            )
        )
    except Exception:  # noqa: BLE001
        return ""
    if not summaries:
        return ""
    chips: list[str] = []
    for item in summaries[:limit]:
        prefix = f"#{item['serial_number']} " if item["serial_number"] > 0 else ""
        grp = f" [{item['group_name']}]" if item.get("group_name") else ""
        chips.append(f"{prefix}{item['name']}{grp}")
    extra = f" (+{len(summaries) - limit} more)" if len(summaries) > limit else ""
    return f" Available profiles: {', '.join(chips)}{extra}."


def _find_profile_by_ref(
    client: MoltskinClient,
    needle: str,
    *,
    allow_substring: bool = False,
) -> dict[str, Any] | None:
    """Paginated lookup by exact ID, #serial_number, exact/case-insensitive name, or unique substring."""
    clean = (needle or "").strip()
    if not clean:
        return None
    m_serial = _SERIAL_REF_RE.match(clean)
    if m_serial:
        target_seq = int(m_serial.group(1))
        if target_seq <= 0:
            return None
        full_profiles = _list_all_full_profiles(client, include_personal=False)
        smap = _compute_serial_map(full_profiles)
        for prof in full_profiles:
            if smap.get(str(prof.get("id") or "")) == target_seq:
                return prof
        return None

    page = 1
    page_size = 200
    folded = clean.lower()
    fallback = None
    substring_matches: list[dict[str, Any]] = []
    last_id = None
    while True:
        profiles = _fetch_profiles_page(client, identity_only=True, page=page, page_size=page_size)
        for profile in profiles:
            pname = str(profile.get("name") or "")
            if profile.get("id") == clean or pname == clean:
                return profile
            pname_l = pname.lower()
            if fallback is None and pname_l == folded:
                fallback = profile
            elif allow_substring:
                if len(folded) >= 2 and (folded in pname_l):
                    substring_matches.append(profile)
                elif len(folded) == 1 and re.search(rf"(?:^|[\s\-_/]){re.escape(folded)}(?:$|[\s\-_/])", pname_l):
                    substring_matches.append(profile)
        if len(profiles) < page_size:
            if fallback is not None:
                return fallback
            if hasattr(client, "get_default_browser"):
                if clean == "pf_default_personal" or folded in _PERSONAL_BROWSER_ALIASES:
                    try:
                        db_state = client.get_default_browser()
                        db_prof = db_state.get("profile") if isinstance(db_state, dict) else None
                        if isinstance(db_prof, dict) and db_prof.get("id"):
                            return db_prof
                    except Exception:  # noqa: BLE001
                        pass
            if allow_substring and substring_matches:
                if len(substring_matches) == 1:
                    return substring_matches[0]
                names = ", ".join(f"'{p.get('name')}' ({p.get('id')})" for p in substring_matches[:6])
                raise BrowserCLIError(
                    "AMBIGUOUS_PROFILE",
                    f"Profile '{clean}' matched {len(substring_matches)} windows ({names}). "
                    "Pass the exact profile name, ID, or #serial_number.",
                    transient=False,
                )
            return None
        if profiles[-1]["id"] == last_id:
            raise BrowserCLIError("PROFILE_LIST_CHANGED", "Unable to finish paging profiles.", transient=True)
        last_id = profiles[-1]["id"]
        page += 1


def _resolve_profile_id(client: MoltskinClient, name_or_id: str) -> str:
    clean = (name_or_id or "").strip()
    if not clean:
        raise BrowserCLIError("INVALID_PROFILE", "Profile name or ID must not be empty.", transient=False)
    matched = _find_profile_by_ref(client, clean, allow_substring=True)
    if matched is None:
        hint = _available_profiles_hint(client)
        raise BrowserCLIError("PROFILE_NOT_FOUND", f"Profile '{clean}' not found.{hint}", transient=False)
    return str(matched["id"])


def _split_csv_args(raw_values: list[str] | None) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for raw in raw_values or []:
        for part in str(raw or "").split(","):
            val = part.strip()
            if val and val not in seen:
                seen.add(val)
                items.append(val)
    return items


def _resolve_profile_ids(client: MoltskinClient, refs: list[str] | None) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for ref in _split_csv_args(refs):
        pid = _resolve_profile_id(client, ref)
        if pid not in seen:
            seen.add(pid)
            resolved.append(pid)
    return resolved


def _call_social_calendar(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except MoltskinError as exc:
        if exc.status == 404 and (exc.code in ("HTTP_404", "PLUGIN_DISABLED") or exc.message == "Not Found"):
            raise BrowserCLIError(
                "SOCIAL_PLUGIN_DISABLED",
                "Social Operations workbench plugin ('social') is not enabled. "
                "Enable '社媒运营工作台' in Extensions Center (or POST /api/v1/plugins/social/enable).",
                transient=False,
            ) from exc
        raise


def _read_text_arg(inline: str | None, file_path: str | None, *, allow_stdin: bool = False) -> str:
    if inline is not None:
        return inline
    if file_path:
        return Path(file_path).expanduser().read_text(encoding="utf-8")
    if allow_stdin and not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad_cell(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _format_social_calendar_table(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return "(no scheduled social tasks)"
    headers = ("ID", "STATUS", "PLATFORM", "SCHEDULED", "PROFILE", "TITLE")
    rows = [
        (
            str(t.get("id") or ""),
            str(t.get("status") or ""),
            str(t.get("platform") or ""),
            str(t.get("scheduled_at") or "")[:16],
            str(t.get("profile_name") or t.get("profile_id") or "")[:20],
            str(t.get("title") or "")[:40],
        )
        for t in tasks
    ]
    widths = [max(_display_width(h), *(_display_width(r[i]) for r in rows)) for i, h in enumerate(headers)]
    sep = "  ".join("-" * w for w in widths)
    out = ["  ".join(_pad_cell(h, widths[i]) for i, h in enumerate(headers)), sep]
    for r in rows:
        out.append("  ".join(_pad_cell(r[i], widths[i]) for i in range(len(headers))))
    return "\n".join(out)


_PERMANENT_CODES = {
    "UNEXPECTED_DIALOG",
    "PROFILE_NOT_FOUND",
    "TARGET_NOT_FOUND",
    "NOT_RUNNING",
    "STALE_ELEMENT_REF",
    "STALE_FRAME_REF",
    "ELEMENT_DISABLED",
    "NOT_EDITABLE",
    "SCOPE_DENIED",
    "PROFILE_ACL_DENIED",
    "INVALID_URL",
    "URL_SCHEME_BLOCKED",
}


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, BrowserCLIError):
        return exc.transient
    if isinstance(exc, MoltskinError):
        code = (exc.code or "").upper()
        if code in _PERMANENT_CODES:
            return False
        if exc.status in _TRANSIENT_HTTP_STATUSES:
            return True
        if code in _TRANSIENT_CODES:
            return True
        msg = (exc.message or "").lower()
        return any(
            kw in msg
            for kw in (
                "detached",
                "not visible",
                "timed out",
                "timeout",
                "context was destroyed",
                "temporarily unavailable",
            )
        )
    return False


def _same_tab_url(url_a: str, url_b: str) -> bool:
    if url_a == url_b:
        return True
    a, b = urlparse(url_a), urlparse(url_b)
    if a.scheme.lower() in ("http", "https") and a.scheme.lower() == b.scheme.lower():
        if a.netloc.lower() != b.netloc.lower():
            return False
        if not any(c in url_a or c in url_b for c in "?#"):
            return (a.path.rstrip("/") or "/") == (b.path.rstrip("/") or "/")
        # Chromium inserts "/" before a query or fragment on a bare origin.
        # Never strip a slash from the query or fragment itself.
        return (
            (a.path or "/") == (b.path or "/")
            and a.params == b.params
            and a.query == b.query
            and a.fragment == b.fragment
        )
    if not any(c in url_a or c in url_b for c in "?#"):
        return url_a.rstrip("/") == url_b.rstrip("/")
    return False


def _normalize_url_match(url_a: str, url_b: str) -> bool:
    if not url_a or not url_b:
        return False
    if _same_tab_url(url_a, url_b):
        return True
    pa, pb = urlparse(url_a), urlparse(url_b)
    if pa.scheme and pa.scheme.lower() == pb.scheme.lower() and pa.netloc and pa.netloc.lower() == pb.netloc.lower():
        if (pa.path or "/").rstrip("/") == (pb.path or "/").rstrip("/"):
            return True
    return False


def _choose_tab(tabs: list[dict[str, Any]], url: str) -> tuple[dict[str, Any] | None, bool]:
    """Prefer an exact URL, then a trailing-slash normalized match, then same route, then a blank tab."""
    same = related = blank = None
    for tab in tabs:
        current = str(tab.get("url") or "")
        if current == url:
            return tab, True
        if same is None and current and _same_tab_url(current, url):
            same = tab
        if related is None and _normalize_url_match(current, url):
            related = tab
        if blank is None and current in ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/"):
            blank = tab
    chosen = same or related or blank
    return chosen, (same is not None or related is not None)


_REF_CACHE_TTL_SEC = 1800.0


def _default_ref_store_path() -> Path:
    try:
        cache_dir = Path.home() / ".cache" / "moltskin"
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir / "cli_refs.json"
    except OSError:
        return Path(tempfile.gettempdir()) / "moltskin-cli-refs.json"


class _RefCacheStore:
    """Lightweight JSON store persisting @N element refs and active tab across CLI invocations."""

    def __init__(self, path: Path | None = None):
        self.path = path or _default_ref_store_path()

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _update(self, change: Callable[[dict[str, Any]], bool]) -> bool:
        # Lock the whole read/modify/replace, including updates for unrelated profiles.
        from moltskin._platforms import locks as file_locks

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.with_name(self.path.name + ".lock").open("a+b") as handle, file_locks.exclusive(handle):
                data = self._read()
                if change(data):
                    fd, path = tempfile.mkstemp(dir=self.path.parent)
                    try:
                        if os.name != "nt":
                            try:
                                os.fchmod(fd, 0o600)
                            except OSError:
                                pass
                        with os.fdopen(fd, "w", encoding="utf-8") as stream:
                            stream.write(json.dumps(data, ensure_ascii=False))
                        os.replace(path, self.path)
                    finally:
                        Path(path).unlink(missing_ok=True)
        except OSError:
            return False
        return True

    @staticmethod
    def document_key(url: str) -> str:
        # URLs can contain private query parameters; only equality matters for refs.
        return hashlib.sha256(url.encode()).hexdigest() if url else ""

    @staticmethod
    def _fresh(target: Any, now: float) -> bool:
        if not isinstance(target, dict):
            return False
        try:
            return now - float(target.get("ts") or 0) <= _REF_CACHE_TTL_SEC
        except (OverflowError, TypeError, ValueError):
            return False

    @classmethod
    def _fresh_refs(cls, target: dict[str, Any]) -> dict[str, dict[str, Any]]:
        if not cls._fresh(target, time.time()):
            return {}
        refs = target.get("refs")
        return refs if isinstance(refs, dict) else {}

    def load_profile_state(
        self, profile_id: str, *, session_key: str = ""
    ) -> tuple[str, dict[str, dict[str, Any]], str]:
        try:
            entry = self._read().get(profile_id)
        except OSError:
            return "", {}, ""
        if not isinstance(entry, dict):
            return "", {}, ""
        tid = ""
        if session_key:
            sess_map = entry.get("sessions")
            if isinstance(sess_map, dict):
                tid = str(sess_map.get(session_key) or "")
        if not tid:
            tid = str(entry.get("last_target_id") or "")
        targets = entry.get("targets")
        target = targets.get(tid) if isinstance(targets, dict) else None
        if not isinstance(target, dict):
            return tid, {}, ""
        return tid, self._fresh_refs(target), str(target.get("document_key") or "")

    def select_target(
        self,
        profile_id: str,
        target_id: str,
        *,
        url: str = "",
        refs: dict[str, dict[str, Any]] | None = None,
        session_key: str = "",
    ) -> dict[str, dict[str, Any]] | None:
        """Keep the selected tab separately from its optional document snapshot.

        Omitted refs restore a fresh snapshot. An empty dict invalidates it while
        retaining the tab, including when a requested navigation times out.
        """
        selected: dict[str, dict[str, Any]] = {}
        if not profile_id or not target_id:
            return selected

        def select(data: dict[str, Any]) -> bool:
            nonlocal selected
            entry = data.get(profile_id)
            if not isinstance(entry, dict):
                data[profile_id] = entry = {}
            targets = entry.get("targets")
            if not isinstance(targets, dict):
                entry["targets"] = targets = {}
            previous = targets.get(target_id)
            if not isinstance(previous, dict):
                previous = {}
            changed = entry.get("last_target_id") != target_id
            entry["last_target_id"] = target_id
            if session_key:
                sess_map = entry.get("sessions")
                if not isinstance(sess_map, dict):
                    entry["sessions"] = sess_map = {}
                if sess_map.get(session_key) != target_id:
                    sess_map[session_key] = target_id
                    changed = True
                while len(sess_map) > 16:
                    sess_map.pop(next(iter(sess_map)))
            if refs:
                now = time.time()
                for key in list(targets):
                    if not self._fresh(targets[key], now):
                        del targets[key]
                targets[target_id] = {"ts": now, "refs": refs, "document_key": self.document_key(url)}
                # Prune completely stale unrelated profile entries to keep cli_refs.json bounded.
                for pid_k in list(data):
                    if pid_k == profile_id:
                        continue
                    ent = data.get(pid_k)
                    if isinstance(ent, dict):
                        tmap = ent.get("targets")
                        if isinstance(tmap, dict) and tmap and not any(self._fresh(v, now) for v in tmap.values()):
                            del data[pid_k]
                return True
            if refs is None and (not previous.get("document_key") or not url or self.document_key(url) == previous["document_key"]):
                selected = self._fresh_refs(previous)
                return changed
            removed = targets.pop(target_id, None)
            return changed or removed is not None

        if self._update(select):
            return selected
        return None

    def discard_ref(self, profile_id: str, target_id: str, ref: str, expected: dict[str, Any]) -> None:
        def discard(data: dict[str, Any]) -> bool:
            entry = data.get(profile_id)
            targets = entry.get("targets") if isinstance(entry, dict) else None
            target = targets.get(target_id) if isinstance(targets, dict) else None
            refs = target.get("refs") if isinstance(target, dict) else None
            if not isinstance(refs, dict) or refs.get(ref) != expected:
                return False
            del refs[ref]
            return True

        self._update(discard)

    def clear_target(self, profile_id: str, target_id: str = "") -> None:
        def clear(data: dict[str, Any]) -> bool:
            if not target_id:
                return data.pop(profile_id, None) is not None
            entry = data.get(profile_id)
            if not isinstance(entry, dict):
                return False
            targets = entry.get("targets")
            removed = targets.pop(target_id, None) if isinstance(targets, dict) else None
            if entry.get("last_target_id") == target_id:
                entry["last_target_id"] = ""
                return True
            return removed is not None

        self._update(clear)


class MoltskinBrowserSession:
    """Stateful helper exposed to heredoc scripts, backed by MoltskinClient."""

    def __init__(
        self,
        client: MoltskinClient,
        *,
        profile_id: str = "",
        target_id: str = "",
        pace: bool | None = None,
        input_mode: str | None = None,
        output_stream: Any = None,
        persist_refs: bool = False,
        refs_store_path: Path | None = None,
        session_key: str = "",
        draft_only: bool | None = None,
    ):
        self.client = client
        self.active_profile_id = profile_id
        self.active_target_id = target_id
        self.active_url: str = ""
        if draft_only is not None:
            self.draft_only: bool = bool(draft_only)
        else:
            self.draft_only = os.environ.get("MOLTSKIN_DRAFT_ONLY", "").strip().lower() in ("1", "true", "yes", "on")
        self._session_key: str = str(
            session_key or os.environ.get("MOLTSKIN_SESSION_ID", "") or detect_caller_agent() or ""
        ).strip()
        if input_mode is not None and str(input_mode).strip():
            self.input_mode: InputMode = normalize_input_mode(input_mode, default="auto")
            self._pace_override: bool | None = bool(pace) if pace is not None else None
        elif pace is not None:
            self.input_mode = "human" if pace else "fast"
            self._pace_override = bool(pace)
        else:
            self.input_mode = "auto"
            self._pace_override = None
        self._last_action_humanized: bool | None = None
        self._last_action_at: float = 0.0
        self._refs: dict[str, dict[str, Any]] = {}
        self._last_snapshot: dict[str, Any] | None = None
        self._out = output_stream if output_stream is not None else sys.stdout
        self._ref_store: _RefCacheStore | None = _RefCacheStore(refs_store_path) if (persist_refs or refs_store_path) else None
        if self._ref_store is not None and self.active_profile_id:
            self._restore_persisted_state()

    @property
    def pace(self) -> bool:
        if self._pace_override is not None:
            return self._pace_override
        return self._should_pace_for_mode(self.input_mode)

    @pace.setter
    def pace(self, enabled: bool) -> None:
        self._pace_override = bool(enabled)

    def _should_pace_for_mode(self, mode: InputMode) -> bool:
        if mode == "fast":
            return False
        if mode == "human":
            return True
        if self.active_url:
            return resolve_input_mode(self.active_url, mode="auto").humanized
        return bool(self._last_action_humanized)

    def _resolve_action_input(
        self,
        humanize: bool | str | None = None,
        *,
        input_mode: str | None = None,
    ) -> tuple[bool | str, bool]:
        """Return (client_humanize_arg, should_pace) respecting per-call override and session input_mode."""
        if input_mode is not None and str(input_mode).strip():
            req_mode: InputMode = normalize_input_mode(input_mode, default=self.input_mode)
        elif humanize is not None:
            req_mode = normalize_input_mode(humanize, default=self.input_mode)
        else:
            req_mode = self.input_mode

        if self._pace_override is not None:
            should_pace = self._pace_override
        else:
            should_pace = self._should_pace_for_mode(req_mode)

        if req_mode == "human":
            return True, should_pace
        if req_mode == "fast":
            return False, should_pace
        return "auto", should_pace

    def _record_action_outcome(self, res: Any) -> None:
        if isinstance(res, dict) and isinstance(res.get("humanized"), bool):
            self._last_action_humanized = res["humanized"]
        self._last_action_at = time.monotonic()

    def _restore_persisted_state(self) -> None:
        if self._ref_store is None or not self.active_profile_id:
            return
        if self.active_target_id:
            self._select_tab(self.active_target_id)
            return
        last_tid, refs, saved_document = self._ref_store.load_profile_state(
            self.active_profile_id, session_key=self._session_key
        )
        if not last_tid:
            return
        try:
            pages = self.client.list_pages(self.active_profile_id)
        except Exception:  # noqa: BLE001
            return
        for page in pages:
            if str(page.get("target_id") or page.get("id") or "") == last_tid:
                self.active_target_id = last_tid
                current_url = str(page.get("url") or "")
                if current_url:
                    self.active_url = current_url
                if saved_document and current_url and self._ref_store.document_key(current_url) != saved_document:
                    self._select_tab(last_tid, url=current_url)
                else:
                    self._refs = refs
                return

    def _select_tab(self, target_id: str, *, invalidate: bool = False, url: str = "") -> None:
        if invalidate or target_id != self.active_target_id:
            self._refs.clear()
        if url:
            self.active_url = url
        elif target_id != self.active_target_id:
            self.active_url = ""
        if self._ref_store is not None and target_id:
            saved = self._ref_store.select_target(
                self.active_profile_id,
                target_id,
                refs={} if invalidate else None,
                url=url,
                session_key=self._session_key,
            )
            if saved is not None:
                self._refs = saved
        self.active_target_id = target_id

    def _pace_before_action(self, *, enabled: bool | None = None) -> None:
        should_pace = self.pace if enabled is None else enabled
        if not should_pace:
            return
        now = time.monotonic()
        if self._last_action_at > 0:
            target_gap = random.uniform(0.25, 0.72)
            elapsed = now - self._last_action_at
            if elapsed < target_gap:
                time.sleep(target_gap - elapsed)
        self._last_action_at = time.monotonic()

    def set_pace(self, enabled: bool) -> bool:
        self._pace_override = bool(enabled)
        return self._pace_override

    def set_input_mode(self, mode: str) -> str:
        self.input_mode = normalize_input_mode(mode, default="auto")
        self._pace_override = None
        return self.input_mode

    def set_draft_only(self, enabled: bool = True) -> bool:
        self.draft_only = bool(enabled)
        return self.draft_only

    def _require_profile(self) -> str:
        if not self.active_profile_id and hasattr(self.client, "launch_default_browser"):
            self.use_default_browser(focus=False)
        if not self.active_profile_id:
            raise BrowserCLIError(
                "NO_ACTIVE_PROFILE",
                "No active profile selected. Call use_profile('name-or-id'), use_default_browser(), or pass --profile.",
                transient=False,
            )
        return self.active_profile_id

    def use_default_browser(self, *, focus: bool = False) -> dict[str, Any]:
        """Attach to (and launch if stopped) the personal Default Main Browser."""
        res = self.client.launch_default_browser(focus=focus, actor="cli")
        prof = res.get("profile") if isinstance(res, dict) else None
        pid = str((prof or {}).get("id") or res.get("profile_id") or "")
        if not pid:
            raise BrowserCLIError("DEFAULT_BROWSER_UNAVAILABLE", "Unable to resolve Default Main Browser.", transient=True)
        self.active_profile_id = pid
        self.active_target_id = ""
        self.active_url = ""
        self._refs.clear()
        if self._ref_store is not None:
            self._restore_persisted_state()
        return {
            "id": pid,
            "name": (prof or {}).get("name", "个人浏览器"),
            "running": True,
            "is_default_browser": True,
        }

    # ---- Profiles -----------------------------------------------------------

    def list_profiles(
        self,
        *,
        group: str = "",
        tag: str = "",
        running_only: bool = False,
    ) -> list[dict[str, Any]]:
        profiles = _list_all_full_profiles(self.client, include_personal=True)
        serial_map = _compute_serial_map(profiles)
        items = [_format_profile_summary(p, serial_map) for p in profiles]
        return _filter_profile_summaries(items, group=group, tag=tag, running_only=running_only)

    def create_profile(
        self,
        name: str,
        *,
        os_family: str = "auto",
        kernel: str = "",
        proxy: str = "",
        proxy_id: str | None = None,
        group_id: str | None = None,
        tags: list[str] | None = None,
        remark: str = "",
        startup_urls: list[str] | None = None,
        launch: bool = True,
        background: bool = True,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise BrowserCLIError("INVALID_PROFILE", "Profile name must not be empty.", transient=False)
        create_kwargs: dict[str, Any] = {"name": clean_name}
        if os_family and os_family != "auto":
            create_kwargs["os_family"] = os_family
        if kernel:
            create_kwargs["chromium_kernel_version"] = kernel
        clean_proxy = (proxy or "").strip()
        if proxy_id:
            create_kwargs["proxy_id"] = proxy_id
        elif clean_proxy:
            if clean_proxy.startswith("px_"):
                create_kwargs["proxy_id"] = clean_proxy
            else:
                create_kwargs["proxy_text"] = clean_proxy
        if group_id:
            create_kwargs["group_id"] = group_id
        if tags:
            create_kwargs["tags"] = list(tags)
        if remark:
            create_kwargs["remark"] = remark
        if startup_urls:
            create_kwargs["startup_urls"] = list(startup_urls)
        created = self.client.create_profile(**create_kwargs)
        pid = str(created["id"])
        running = False
        if launch:
            self._launch_or_join(pid, background=background)
            running = True
            self.active_profile_id = pid
            self.active_target_id = ""
            self.active_url = ""
            self._refs.clear()
        return {
            "id": pid,
            "name": created.get("name", clean_name),
            "running": running,
            "proxy_id": created.get("proxy_id") or "",
        }

    def _profile_running(self, pid: str) -> bool:
        # A concurrent launch can own the lock before its CDP endpoints are usable.
        deadline = time.monotonic() + 5.0
        while True:
            status = self.client.status(pid)
            state = str(status.get("state") or status.get("status") or "").lower()
            if state != "starting":
                return state == "running" or (not state and bool(status.get("running")))
            if time.monotonic() >= deadline:
                raise BrowserCLIError("PROFILE_START_TIMEOUT", "The profile is still starting.", transient=True)
            time.sleep(0.05)

    def _launch_or_join(self, pid: str, *, background: bool) -> None:
        try:
            self.client.launch(pid, background=background)
        except (MoltskinError, BrowserCLIError) as exc:
            if exc.code != "PROFILE_LOCKED":
                raise
            # A second agent may have just launched it. A lock by itself is
            # not evidence that our service owns a usable browser.
            if not self._profile_running(pid):
                raise

    def _find_profile(self, needle: str, *, allow_substring: bool = False) -> dict[str, Any] | None:
        return _find_profile_by_ref(self.client, needle, allow_substring=allow_substring)

    def use_profile(
        self,
        name_or_id: str,
        *,
        create: bool = True,
        kernel: str = "",
        proxy: str = "",
        os_family: str = "auto",
        background: bool = True,
    ) -> dict[str, Any]:
        needle = (name_or_id or "").strip()
        if not needle:
            raise BrowserCLIError("INVALID_PROFILE", "Profile name or id must not be empty.", transient=False)

        matched = self._find_profile(needle, allow_substring=not create)

        if matched is None:
            if not create:
                hint = _available_profiles_hint(self.client)
                raise BrowserCLIError(
                    "PROFILE_NOT_FOUND",
                    f"Profile '{needle}' not found (pass --create or create=True to create a new profile).{hint}",
                    transient=False,
                )
            create_kwargs: dict[str, Any] = {"name": needle}
            if os_family and os_family != "auto":
                create_kwargs["os_family"] = os_family
            if kernel:
                create_kwargs["chromium_kernel_version"] = kernel
            clean_proxy = (proxy or "").strip()
            if clean_proxy:
                if clean_proxy.startswith("px_"):
                    create_kwargs["proxy_id"] = clean_proxy
                else:
                    create_kwargs["proxy_text"] = clean_proxy
            matched = self.client.create_profile(**create_kwargs)

        pid = str(matched["id"])
        if not self._profile_running(pid):
            self._launch_or_join(pid, background=background)
        self.active_profile_id = pid
        self.active_target_id = ""
        self.active_url = ""
        self._refs.clear()
        if self._ref_store is not None:
            self._restore_persisted_state()
        return {"id": pid, "name": matched.get("name", needle), "running": True}

    def stop_profile(self, profile_id: str | None = None) -> dict[str, Any]:
        pid = profile_id or self._require_profile()
        res = self.client.stop(pid)
        if self._ref_store is not None:
            self._ref_store.clear_target(pid, "")
        if pid == self.active_profile_id:
            self.active_target_id = ""
            self.active_url = ""
            self._refs.clear()
        return res

    # ---- Tabs ---------------------------------------------------------------

    def list_tabs(self) -> list[dict[str, Any]]:
        pid = self._require_profile()
        return self.client.list_pages(pid)

    def use_tab(self, target_id: str) -> str:
        self._select_tab(target_id)
        return target_id

    def activate_tab(self, target_id: str | None = None) -> dict[str, Any]:
        pid = self._require_profile()
        tid = target_id or self.active_target_id
        if hasattr(self.client, "activate_page"):
            res = self.client.activate_page(pid, tid)
            if isinstance(res, dict) and res.get("target_id"):
                self._select_tab(str(res["target_id"]))
            return res
        return {"target_id": tid, "activated": False}

    def new_tab(self, url: str = "about:blank") -> dict[str, Any]:
        pid = self._require_profile()
        tab = self.client.new_page(pid, url=url)
        self._select_tab(str(tab.get("target_id") or tab.get("id") or ""), invalidate=True, url=str(tab.get("url") or url))
        if self.active_target_id and hasattr(self.client, "activate_page"):
            try:
                self.client.activate_page(pid, self.active_target_id)
            except Exception:  # noqa: BLE001
                pass
        return tab

    def close_tab(self, target_id: str | None = None) -> dict[str, Any]:
        pid = self._require_profile()
        tid = target_id or self.active_target_id
        if not tid:
            raise BrowserCLIError("NO_ACTIVE_TAB", "No target_id specified or active.", transient=False)
        res = self.client.close_page(pid, tid)
        if self._ref_store is not None:
            self._ref_store.clear_target(pid, tid)
        if tid == self.active_target_id:
            self.active_target_id = ""
            self.active_url = ""
            self._refs.clear()
        return res

    def _navigate_history(self, direction: str, timeout: float) -> dict[str, Any]:
        pid = self._require_profile()
        self._select_tab(self.active_target_id, invalidate=True)
        result = self.client.navigate_history(pid, direction, target_id=self.active_target_id, timeout=timeout)
        tid = result.get("target_id")
        final_url = str(result.get("url") or "") if isinstance(result, dict) else ""
        if tid and tid != self.active_target_id:
            self._select_tab(str(tid), invalidate=True, url=final_url)
        elif final_url:
            self.active_url = final_url
        return result

    def go_back(self, *, timeout: float = 15.0) -> dict[str, Any]:
        return self._navigate_history("back", timeout)

    def go_forward(self, *, timeout: float = 15.0) -> dict[str, Any]:
        return self._navigate_history("forward", timeout)

    def reload(self, *, timeout: float = 15.0) -> dict[str, Any]:
        return self._navigate_history("reload", timeout)

    def open_or_reuse_tab(self, url: str, *, wait: bool = True, timeout: float = 20.0) -> dict[str, Any]:
        pid = self._require_profile()
        tab, reused = _choose_tab(self.client.list_pages(pid), url)
        tab = tab or self.client.new_page(pid, url="about:blank")
        tid = str(tab.get("target_id") or tab.get("id") or "")
        previous_url = str(tab.get("url") or "")
        if reused and _same_tab_url(previous_url, url):
            self._select_tab(tid, url=previous_url)
            if hasattr(self.client, "activate_page"):
                try:
                    self.client.activate_page(pid, tid)
                except Exception:  # noqa: BLE001
                    pass
            return {
                "target_id": tid,
                "url": previous_url or url,
                "title": tab.get("title", ""),
                "reused": True,
                "navigated": False,
                "previous_url": "",
            }

        self._select_tab(tid, invalidate=True, url=url)
        nav = self.client.navigate(pid, url, target_id=tid, wait_until="load" if wait else "none", timeout=timeout)
        final_url = str(nav.get("url") or url) if isinstance(nav, dict) else url
        if isinstance(nav, dict) and nav.get("target_id") and nav["target_id"] != tid:
            self._select_tab(str(nav["target_id"]), invalidate=True, url=final_url)
        else:
            self.active_url = final_url
        if reused:
            details = nav if isinstance(nav, dict) else {"target_id": tid, "url": url}
            return {**details, "reused": True, "navigated": True, "previous_url": previous_url}
        return nav

    def capture_network_json(
        self,
        url: str,
        url_patterns: list[str] | tuple[str, ...] | str,
        *,
        timeout: float = 8.0,
        min_captures: int = 1,
        max_captures: int = 6,
        settle_seconds: float = 0.35,
    ) -> dict[str, Any]:
        pats = [url_patterns] if isinstance(url_patterns, str) else list(url_patterns)
        pid = self._require_profile()
        tab, _ = _choose_tab(self.client.list_pages(pid), url)
        tab = tab or self.client.new_page(pid, url="about:blank")
        chosen_tid = str(tab.get("target_id") or tab.get("id") or "")
        self._select_tab(chosen_tid, invalidate=True, url=url)
        return self.client.capture_network_json(
            pid,
            url,
            pats,
            target_id=chosen_tid,
            timeout=timeout,
            min_captures=min_captures,
            max_captures=max_captures,
            settle_seconds=settle_seconds,
        )

    # ---- Snapshot & Element Resolver ---------------------------------------

    def snapshot_text(
        self,
        *,
        max_elements: int = 80,
        include_text: bool = True,
        text_limit: int = 2400,
        scope: str = "all",
    ) -> str:
        pid = self._require_profile()
        viewport_only = str(scope or "all").strip().lower() == "viewport"
        data = self.client.snapshot(
            pid,
            target_id=self.active_target_id,
            max_elements=max_elements,
            include_text=include_text,
            scope="viewport" if viewport_only else "all",
        )
        if data.get("target_id"):
            self.active_target_id = str(data["target_id"])
        self._last_snapshot = data
        self._refs.clear()

        url = str(data.get("url") or "")
        if url:
            self.active_url = url
        title = str(data.get("title") or "")
        vp = data.get("viewport") or {}
        vp_h = float(vp.get("height") or 800)
        elements = list(data.get("elements") or [])
        if viewport_only and data.get("scope") != "viewport":
            # Older managers ignore scope and always return the full document.
            filtered: list[dict[str, Any]] = []
            for el in elements:
                r = el.get("rect") or {}
                top = float(r.get("y") or 0)
                h = float(r.get("height") or 0)
                if (top + h) >= 0 and top <= vp_h:
                    filtered.append(el)
            elements = filtered

        lines = [f"URL: {url}", f"Title: {title}", f"Tab: {self.active_target_id}"]

        if elements:
            lines.append("\nInteractive elements:")
            for idx, el in enumerate(elements, start=1):
                ref = f"@{idx}"
                self._refs[ref] = el
                tag = str(el.get("tag") or "el")
                role = str(el.get("role") or "")
                kind = f"{tag}[{role}]" if role and role != tag else tag
                if el.get("type"):
                    kind += f"({el['type']})"
                label = str(el.get("label") or "").replace("\n", " ").strip()
                parts = [f"  {ref} {kind}"]
                if label:
                    parts.append(f'"{label[:90]}"')
                if el.get("value"):
                    parts.append(f'val="{str(el["value"])[:40]}"')
                if el.get("checked") is True:
                    parts.append("[checked]")
                if el.get("options"):
                    opts_preview = ", ".join(str(o) for o in el["options"][:6])
                    parts.append(f"opts=[{opts_preview[:100]}]")
                if el.get("href"):
                    parts.append(f'href="{str(el["href"])[:80]}"')
                if el.get("in_shadow"):
                    parts.append("[shadow]")
                if el.get("in_iframe"):
                    origin = el.get("frame_origin")
                    parts.append(f"[iframe {origin}]" if origin else "[iframe]")
                if el.get("hidden"):
                    parts.append("[hidden]")
                if el.get("disabled"):
                    parts.append("[disabled]")
                lines.append(" ".join(parts))

        if self._ref_store is not None and self.active_target_id:
            self._ref_store.select_target(pid, self.active_target_id, refs=self._refs, url=url)

        if include_text and data.get("text"):
            body = str(data["text"]).strip()
            if len(body) > text_limit:
                body = body[:text_limit].rstrip() + "\n... [truncated]"
            lines.append("\nPage text:\n" + body)

        hints: list[str] = []
        if vp.get("more_above"):
            hints.append("more content above")
        if vp.get("more_below"):
            hints.append("more content below")
        if hints:
            sy = int(vp.get("scroll_y") or 0)
            sh = int(vp.get("scroll_height") or 0)
            lines.append(
                f"\n[Viewport: y={sy}..{sy + int(vp_h)} of {sh}px — {'; '.join(hints)}; call scroll() to inspect]"
            )

        return "\n".join(lines)

    def resolve_target(self, target: str) -> str:
        raw = (target or "").strip()
        if not raw:
            raise BrowserCLIError("INVALID_LOCATOR", "Target locator must not be empty.", transient=False)

        m = _REF_RE.match(raw)
        if m:
            norm_ref = f"@{m.group(1)}"
            el = self._refs.get(norm_ref)
            if not el:
                raise BrowserCLIError(
                    "INVALID_REF",
                    f"Unknown ref '{raw}'. Call snapshot_text() first to refresh @N refs.",
                    transient=False,
                )
            sel = str(el.get("ref") or el.get("selector") or "")
            if not sel:
                raise BrowserCLIError("INVALID_REF", f"Ref '{raw}' has no CSS selector.", transient=False)
            return sel

        if raw.startswith("loc=css:"):
            return raw[len("loc=css:") :].strip()

        if raw.startswith("loc=href:"):
            needle = raw[len("loc=href:") :].strip()
            for el in self._refs.values():
                if needle and needle in str(el.get("href") or ""):
                    sel_v = str(el.get("ref") or el.get("selector") or "")
                    if sel_v:
                        return sel_v
            escaped = needle.replace("\\", "\\\\").replace('"', '\\"')
            return f'a[href*="{escaped}"]'

        if raw.startswith("loc=text:"):
            needle = raw[len("loc=text:") :].strip().lower()
            for el in self._refs.values():
                if needle and needle in str(el.get("label") or "").lower():
                    sel_v = str(el.get("ref") or el.get("selector") or "")
                    if sel_v:
                        return sel_v
            raise BrowserCLIError(
                "ELEMENT_NOT_FOUND",
                f"No element matching '{raw}' in latest snapshot. Refresh with snapshot_text().",
                transient=True,
            )

        if raw.startswith("loc=role:"):
            rest = raw[len("loc=role:") :].strip()
            role_part, _, label_part = rest.partition(":")
            role_l = role_part.strip().lower()
            label_l = label_part.strip().lower()
            for el in self._refs.values():
                el_role = str(el.get("role") or el.get("tag") or "").lower()
                el_label = str(el.get("label") or "").lower()
                if el_role == role_l and (not label_l or label_l in el_label):
                    sel_v = str(el.get("ref") or el.get("selector") or "")
                    if sel_v:
                        return sel_v
            raise BrowserCLIError(
                "ELEMENT_NOT_FOUND",
                f"No element matching '{raw}' in latest snapshot.",
                transient=True,
            )

        return raw

    def _check_missing_ref(self, ref: str) -> None:
        expected = self._refs.get(ref)
        if not expected:
            return
        # Only re-inspect after a miss. A new snapshot must never silently
        # renumber a script's existing @N handles or redirect a retry.
        current = self.client.snapshot(
            self.active_profile_id, target_id=self.active_target_id, max_elements=500, include_text=False,
        )
        keys = ("selector", "tag", "type", "role", "label", "href")
        if current.get("target_id") == self.active_target_id and any(
            all(item.get(key) == expected.get(key) for key in keys) for item in current.get("elements", [])
        ):
            return
        del self._refs[ref]
        if self._ref_store:
            self._ref_store.discard_ref(self.active_profile_id, self.active_target_id, ref, expected)
        raise BrowserCLIError(
            "ELEMENT_NOT_FOUND", f"{ref} disappeared or changed. Call snapshot_text() to refresh refs.", transient=False
        )

    def _with_retry(
        self, fn: Any, *, retries: int = 3, retry_cdp_timeout: bool = True, target: str | None = None,
    ) -> Any:
        attempts = max(1, int(retries))
        last_err: Exception | None = None
        for attempt in range(attempts):
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if not retry_cdp_timeout and isinstance(exc, MoltskinError) and (
                    exc.code in ("CDP_TIMEOUT", "TIMEOUT") or exc.status in (408, 504)
                ):
                    raise
                match = _REF_RE.fullmatch(target.strip()) if target else None
                if match and isinstance(exc, MoltskinError) and exc.code in ("STALE_ELEMENT_REF", "STALE_FRAME_REF"):
                    norm_ref = f"@{match.group(1)}"
                    expected = self._refs.pop(norm_ref, None)
                    if expected and self._ref_store:
                        self._ref_store.discard_ref(self.active_profile_id, self.active_target_id, norm_ref, expected)
                    raise BrowserCLIError(
                        exc.code,
                        f"{norm_ref} is stale because the page or element changed. Call snapshot_text() to refresh refs.",
                        transient=False,
                    ) from exc
                if match and isinstance(exc, MoltskinError) and exc.code in ("ELEMENT_NOT_FOUND", "ELEMENT_DETACHED"):
                    self._check_missing_ref(f"@{match.group(1)}")
                    if attempt + 1 < attempts:
                        continue
                if attempt + 1 >= attempts or not _is_transient_error(exc):
                    raise
                time.sleep(0.35 * (attempt + 1))
        if last_err is not None:
            raise last_err
        return None

    # ---- Interactions -------------------------------------------------------

    def _check_click_guards(self, target: str | None, sel: str | None) -> None:
        raw = (target or "").strip()
        ref_el: dict[str, Any] | None = None
        m = _REF_RE.match(raw) if raw else None
        if m:
            norm_ref = f"@{m.group(1)}"
            ref_el = self._refs.get(norm_ref)
            if isinstance(ref_el, dict) and ref_el.get("hidden") and str(ref_el.get("type") or "").lower() == "file":
                raise BrowserCLIError(
                    "HIDDEN_FILE_INPUT",
                    f"{norm_ref} is a hidden <input type='file'> control. "
                    f"Call upload('{norm_ref}', '/path/to/file') directly instead of click().",
                    transient=False,
                )

        if not self.draft_only:
            return

        probe_texts: list[str] = []
        if raw:
            probe_texts.append(raw)
        if sel and not sel.startswith("snap-ref:"):
            probe_texts.append(sel)
        if isinstance(ref_el, dict):
            probe_texts.append(f"{ref_el.get('label') or ''} {ref_el.get('selector') or ''}")
        elif sel:
            for cached in self._refs.values():
                if isinstance(cached, dict) and (cached.get("ref") == sel or cached.get("selector") == sel):
                    probe_texts.append(f"{cached.get('label') or ''} {cached.get('selector') or ''}")
                    break

        combined = " ".join(t for t in probe_texts if t).strip()
        if combined and _is_cli_publish_hint(combined):
            label_disp = (ref_el or {}).get("label") or raw or sel or "publish"
            raise BrowserCLIError(
                "PUBLISH_BLOCKED_DRAFT_ONLY",
                f"Draft-only safety lock blocked clicking publish/high-impact target '{label_disp}'. "
                "Save as draft instead, or remove --draft-only after human review.",
                transient=False,
            )

        # If a raw CSS selector was passed without a cached @N label, inspect its DOM text/aria-label before clicking.
        if sel and not sel.startswith(("snap-ref:", "frame-ref:")) and " >>> " not in sel and not isinstance(ref_el, dict):
            try:
                dom_hint = self.client.evaluate(
                    self.active_profile_id,
                    f"""(() => {{
                      const el = document.querySelector({json.dumps(sel)});
                      if (!el) return '';
                      return [
                        el.innerText || el.textContent || '',
                        el.getAttribute('aria-label') || '',
                        el.getAttribute('value') || '',
                        el.getAttribute('title') || '',
                        el.getAttribute('data-testid') || ''
                      ].join(' ').replace(/\\s+/g, ' ').trim().slice(0, 160);
                    }})()""",
                    target_id=self.active_target_id,
                    isolated=True,
                )
                if isinstance(dom_hint, str) and dom_hint and _is_cli_publish_hint(dom_hint):
                    raise BrowserCLIError(
                        "PUBLISH_BLOCKED_DRAFT_ONLY",
                        f"Draft-only safety lock blocked clicking publish/high-impact button ({dom_hint!r}). "
                        "Save as draft instead, or remove --draft-only after human review.",
                        transient=False,
                    )
            except BrowserCLIError:
                raise
            except Exception:  # noqa: BLE001
                pass

    def click(
        self,
        target: str | None = None,
        *,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        click_count: int = 1,
        humanize: bool | str | None = None,
        speed: float = 1.0,
        dialog: str | None = None,
        prompt_text: str = "",
        retries: int = 3,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        sel = self.resolve_target(target) if target is not None else None
        self._check_click_guards(target, sel)
        self._pace_before_action(enabled=should_pace)

        def _do() -> dict[str, Any]:
            kw: dict[str, Any] = {
                "target_id": self.active_target_id,
                "button": button,
                "click_count": click_count,
                "humanize": hum_arg,
            }
            if x is not None and y is not None:
                kw["x"] = x
                kw["y"] = y
            if speed != 1.0:
                kw["speed"] = speed
            if dialog is not None:
                kw["dialog"] = dialog
                kw["prompt_text"] = prompt_text
            return self.client.click(pid, selector=sel, **kw)

        # A lost acknowledgement can follow the mouse release. Replaying the click could submit twice.
        res = self._with_retry(_do, retries=retries, retry_cdp_timeout=False, target=target)
        self._record_action_outcome(res)
        return res

    def fill(
        self,
        target: str,
        value: str,
        *,
        clear: bool = True,
        submit: bool = False,
        humanize: bool | str | None = None,
        speed: float = 1.0,
        retries: int = 3,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        self._pace_before_action(enabled=should_pace)
        sel = self.resolve_target(target)

        def _do() -> dict[str, Any]:
            kw: dict[str, Any] = {
                "target_id": self.active_target_id,
                "clear": clear,
                "submit": submit,
                "humanize": hum_arg,
            }
            if speed != 1.0:
                kw["speed"] = speed
            return self.client.fill(pid, selector=sel, value=value, **kw)

        # Short idempotent clear+fill can safely retry a dropped CDP ack when submit=False;
        # never replay long-form bodies (>240 chars), append mode (clear=False), or submit=True.
        can_retry_timeout = (not submit) and bool(clear) and len(str(value or "")) <= 240
        res = self._with_retry(_do, retries=retries, retry_cdp_timeout=can_retry_timeout, target=target)
        self._record_action_outcome(res)
        return res

    def select_option(
        self,
        target: str,
        value: str,
        *,
        humanize: bool | str | None = None,
        retries: int = 3,
    ) -> dict[str, Any]:
        return self.fill(target, str(value), clear=False, submit=False, humanize=humanize, retries=retries)

    def upload(self, target: str, files: str | Path | list[str | Path]) -> dict[str, Any]:
        pid = self._require_profile()
        self._pace_before_action()
        sel = self.resolve_target(target)
        file_list = [str(Path(files).expanduser())] if isinstance(files, (str, Path)) else [str(Path(f).expanduser()) for f in files]
        res = self.client.upload_files(pid, file_list, selector=sel, target_id=self.active_target_id)
        self._last_action_at = time.monotonic()
        return res

    def hover(
        self,
        target: str | None = None,
        *,
        x: float | None = None,
        y: float | None = None,
        humanize: bool | str | None = None,
        speed: float = 1.0,
        retries: int = 2,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        self._pace_before_action(enabled=should_pace)
        sel = self.resolve_target(target) if target is not None else None

        def _do() -> dict[str, Any]:
            kw: dict[str, Any] = {"target_id": self.active_target_id, "humanize": hum_arg}
            if x is not None and y is not None:
                kw["x"] = x
                kw["y"] = y
            if speed != 1.0:
                kw["speed"] = speed
            return self.client.hover(pid, selector=sel, **kw)

        res = self._with_retry(_do, retries=retries, target=target)
        self._record_action_outcome(res)
        return res

    def move_mouse(self, x: float, y: float, *, humanize: bool | str | None = None, speed: float = 1.0) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        self._pace_before_action(enabled=should_pace)
        res = self.client.move_mouse(pid, float(x), float(y), target_id=self.active_target_id, humanize=hum_arg, speed=speed)
        self._record_action_outcome(res)
        return res

    def drag(
        self,
        source: str | None = None,
        target: str | None = None,
        *,
        source_x: float | None = None,
        source_y: float | None = None,
        target_x: float | None = None,
        target_y: float | None = None,
        humanize: bool | str | None = None,
        speed: float = 1.0,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        self._pace_before_action(enabled=should_pace)
        src_sel = self.resolve_target(source) if source is not None else None
        tgt_sel = self.resolve_target(target) if target is not None else None
        res = self.client.drag(
            pid,
            source_selector=src_sel,
            target_selector=tgt_sel,
            source_x=source_x,
            source_y=source_y,
            target_x=target_x,
            target_y=target_y,
            target_id=self.active_target_id,
            humanize=hum_arg,
            speed=speed,
        )
        self._record_action_outcome(res)
        return res

    def press(self, key: str, *, humanize: bool | str | None = None, speed: float = 1.0) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        self._pace_before_action(enabled=should_pace)
        kw: dict[str, Any] = {"target_id": self.active_target_id, "humanize": hum_arg}
        if speed != 1.0:
            kw["speed"] = speed
        res = self.client.press_key(pid, key, **kw)
        self._record_action_outcome(res)
        return res

    def scroll(
        self,
        delta_y: float = 600,
        *,
        delta_x: float = 0,
        target: str | None = None,
        x: float | None = None,
        y: float | None = None,
        humanize: bool | str | None = None,
        speed: float = 1.0,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        self._pace_before_action(enabled=should_pace)
        sel = self.resolve_target(target) if target is not None else None
        kw: dict[str, Any] = {
            "delta_y": delta_y,
            "delta_x": delta_x,
            "target_id": self.active_target_id,
            "humanize": hum_arg,
        }
        if sel is not None:
            kw["selector"] = sel
        if x is not None and y is not None:
            kw["x"] = x
            kw["y"] = y
        if speed != 1.0:
            kw["speed"] = speed
        res = self.client.scroll(pid, **kw)
        self._record_action_outcome(res)
        return res

    def handle_dialog(self, *, accept: bool = True, prompt_text: str = "") -> dict[str, Any]:
        pid = self._require_profile()
        return self.client.handle_dialog(pid, accept=accept, prompt_text=prompt_text, target_id=self.active_target_id)

    def wait_for_download(
        self,
        action: Any,
        *,
        save_dir: str | Path | None = None,
        timeout: float = 30.0,
        humanize: bool | str | None = None,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        hum_arg, should_pace = self._resolve_action_input(humanize)
        dl_dir = Path(save_dir).expanduser().resolve() if save_dir else Path(tempfile.mkdtemp(prefix="moltskin-dl-"))
        dl_dir.mkdir(parents=True, exist_ok=True)
        if isinstance(action, str) and action.strip() and hasattr(self.client, "download_click"):
            sel = self.resolve_target(action)
            self._pace_before_action(enabled=should_pace)
            res = self.client.download_click(
                pid,
                selector=sel,
                download_dir=str(dl_dir),
                target_id=self.active_target_id,
                humanize=hum_arg,
                timeout=timeout,
            )
            self._record_action_outcome(res)
            return res
        if not (callable(action) or isinstance(action, str) and action.strip()):
            raise BrowserCLIError("INVALID_ACTION", "wait_for_download expects a callable or click target.", transient=False)
        with self.client.download_scope(pid, str(dl_dir)) as held_scope:
            before = {p.name: (p.stat().st_mtime_ns, p.stat().st_size) for p in dl_dir.iterdir() if p.is_file()}
            if callable(action):
                action()
            else:
                self.click(action, humanize=hum_arg)

            deadline = time.monotonic() + max(1.0, float(timeout))
            stable_candidate: tuple[Path, int, float] | None = None
            while time.monotonic() < deadline:
                candidates = [
                    p
                    for p in dl_dir.iterdir()
                    if p.is_file()
                    and not p.name.endswith((".crdownload", ".tmp", ".part"))
                    and (p.name not in before or (p.stat().st_mtime_ns, p.stat().st_size) != before[p.name])
                ]
                in_progress = any(p.name.endswith((".crdownload", ".part")) for p in dl_dir.iterdir() if p.is_file())
                if candidates and not in_progress:
                    newest = max(candidates, key=lambda p: p.stat().st_mtime_ns)
                    sz = newest.stat().st_size
                    if stable_candidate and stable_candidate[0] == newest and stable_candidate[1] == sz:
                        if (time.monotonic() - stable_candidate[2]) >= 0.2:
                            return {"path": str(newest), "name": newest.name, "size": sz, "dir": str(dl_dir)}
                    else:
                        stable_candidate = (newest, sz, time.monotonic())
                time.sleep(0.1)
            message = f"Timed out after {timeout:.1f}s waiting for download in {dl_dir}"
            if held_scope is False:
                message += ". This service cannot hold a callback download directory. Pass a click target or update the service."
            raise BrowserCLIError("DOWNLOAD_TIMEOUT", message, transient=True)

    def cdp(self, method: str, params: dict[str, Any] | None = None, *, browser_level: bool = False) -> Any:
        pid = self._require_profile()
        return self.client.raw_cdp(
            pid,
            method,
            params=params,
            target_id=self.active_target_id,
            browser_level=browser_level,
        )

    def wait_for(
        self,
        selector: str | None = None,
        *,
        text: str | None = None,
        url_contains: str | None = None,
        state: str = "visible",
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        resolved = self.resolve_target(selector) if selector else None
        return self.client.wait_for(
            pid,
            selector=resolved,
            text=text,
            url_contains=url_contains,
            state=state,
            target_id=self.active_target_id,
            timeout=timeout,
        )

    def wait_for_human(
        self,
        reason: str = "请完成人工验证后继续",
        *,
        url_contains: str | None = None,
        selector: str | None = None,
        text: str | None = None,
        timeout: float = 180.0,
        poll_interval: float = 1.5,
    ) -> dict[str, Any]:
        """Pause for human handoff (2FA / login / CAPTCHA) and auto-resume when condition is satisfied."""
        pid = self._require_profile()
        if hasattr(self.client, "focus_profile"):
            try:
                self.client.focus_profile(pid)
            except Exception:  # noqa: BLE001 - best-effort foreground focus
                pass
        _notify_desktop("Moltskin 需要人工接管", reason)
        self.log(f"[HANDOFF] profile={pid} reason={reason}")

        has_condition = bool(url_contains or selector or text)
        if has_condition:
            deadline = time.monotonic() + max(1.0, float(timeout))
            while time.monotonic() < deadline:
                try:
                    snap = self.client.snapshot(
                        pid,
                        target_id=self.active_target_id,
                        max_elements=80,
                        include_text=bool(text),
                    )
                    cur_url = str(snap.get("url") or "")
                    if snap.get("target_id") and snap["target_id"] != self.active_target_id:
                        self._select_tab(str(snap["target_id"]), invalidate=True, url=cur_url)
                    cur_text = str(snap.get("text") or "")
                    cur_els = snap.get("elements") or []
                    url_ok = (not url_contains) or (url_contains in cur_url)
                    text_ok = (not text) or (text in cur_text)
                    sel_ok = True
                    if selector:
                        sel_ok = any(
                            str(el.get("selector") or "") == selector
                            or selector.lower() in str(el.get("label") or "").lower()
                            for el in cur_els
                        )
                        if not sel_ok and hasattr(self.client, "wait_for"):
                            try:
                                self.client.wait_for(
                                    pid,
                                    selector=selector,
                                    state="visible",
                                    target_id=self.active_target_id,
                                    timeout=0.35,
                                )
                                sel_ok = True
                            except Exception:  # noqa: BLE001
                                sel_ok = False
                    if url_ok and text_ok and sel_ok:
                        if cur_url and cur_url != self.active_url:
                            self._select_tab(self.active_target_id, invalidate=True, url=cur_url)
                        else:
                            self._refs.clear()
                        self.log(f"[HANDOFF_RESUMED] url={cur_url}")
                        return {"resumed": True, "url": cur_url, "target_id": self.active_target_id}
                except MoltskinError as exc:
                    if exc.code in ("NOT_RUNNING", "PROFILE_NOT_FOUND", "TARGET_NOT_FOUND", "UNAUTHORIZED"):
                        raise BrowserCLIError(exc.code, f"Handoff aborted: {exc.message}", transient=False) from exc
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(max(0.1, float(poll_interval)))
            raise BrowserCLIError(
                "HANDOFF_TIMEOUT",
                f"Timed out after {timeout:.0f}s waiting for human handoff: {reason}",
                transient=True,
            )

        if sys.stdin.isatty():
            print(f"[HANDOFF] {reason} — 完成后按 Enter 继续…", file=sys.stderr, flush=True)
            input()
            self._refs.clear()
            return {"resumed": True, "target_id": self.active_target_id}

        raise BrowserCLIError(
            "HANDOFF_REQUIRED",
            f"Human action required in Moltskin window: {reason}. "
            "Pass url_contains/text/selector to wait_for_human() for auto-resume.",
            transient=False,
        )

    def js(self, expression: str, *, isolated: bool = True, await_promise: bool = True) -> Any:
        pid = self._require_profile()
        return self.client.evaluate(
            pid, expression, target_id=self.active_target_id, isolated=isolated, await_promise=await_promise
        )

    def screenshot(self, path: str | None = None, *, full_page: bool = False, format: str = "png") -> str:
        pid = self._require_profile()
        fmt = "jpeg" if str(format or "").lower() in ("jpg", "jpeg") else "png"
        ext = "jpg" if fmt == "jpeg" else "png"
        res = self.client.screenshot(pid, target_id=self.active_target_id, full_page=full_page, format=fmt)
        b64 = res.get("data_base64") or res.get("data") or ""
        if not b64:
            raise BrowserCLIError("SCREENSHOT_EMPTY", "Screenshot response contained no image data.", transient=True)
        raw = base64.b64decode(b64)
        if path:
            out_path = Path(path).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(raw)
            return str(out_path)
        shot_dir = Path.home() / ".cache" / "moltskin" / "shots"
        try:
            shot_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(shot_dir, 0o700)
        except OSError:
            shot_dir = Path(tempfile.gettempdir())
        fd, tmp_name = tempfile.mkstemp(prefix=f"moltskin-shot-{int(time.time() * 1000)}-", suffix=f".{ext}", dir=shot_dir)
        try:
            if os.name != "nt":
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return tmp_name

    def log(self, *args: Any) -> None:
        text = " ".join(
            json.dumps(a, ensure_ascii=False) if isinstance(a, (dict, list)) else str(a) for a in args
        )
        print(text, file=self._out, flush=True)

    def site(self, platform: str, action: str, query: str = "", *, profile: str = "", limit: int = 8) -> dict[str, Any]:
        from moltskin import site_cli
        return site_cli.run_site_action(self, platform, action, query=query, profile=profile, limit=limit)

    # ---- Social media operations, autofill, warmup & multi-window sync ------

    def get_totp(self, *, platform: str = "") -> dict[str, Any]:
        pid = self._require_profile()
        return self.client.get_totp(pid, platform=platform)

    def autofill(self, *, submit: bool = False, platform: str = "", speed: float = 1.15) -> dict[str, Any]:
        pid = self._require_profile()
        return self.client.autofill(pid, submit=submit, target_id=self.active_target_id, platform=platform, speed=speed)

    def autofill_email_otp(self, *, submit: bool = False, timeout_sec: float = 12.0) -> dict[str, Any]:
        pid = self._require_profile()
        return self.client.autofill_email_otp(pid, target_id=self.active_target_id, submit=submit, timeout_sec=timeout_sec)

    def autofill_sms_otp(self, *, submit: bool = False, timeout_sec: float = 10.0) -> dict[str, Any]:
        pid = self._require_profile()
        return self.client.autofill_sms_otp(pid, target_id=self.active_target_id, submit=submit, timeout_sec=timeout_sec)

    def paste_human(
        self,
        text: str,
        *,
        target: str | None = None,
        clear: bool = False,
        submit: bool = False,
        speed: float = 1.2,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        sel = self.resolve_target(target) if target else ""
        return self.client.paste_human(
            pid,
            text,
            selector=sel,
            clear=clear,
            submit=submit,
            target_id=self.active_target_id,
            speed=speed,
        )

    def warmup(
        self,
        *,
        preset: str = "social_global",
        urls: list[str] | None = None,
        dwell_seconds: float = 2.0,
        scroll_rounds: int = 2,
    ) -> dict[str, Any]:
        pid = self._require_profile()
        return self.client.warmup_profile(
            pid,
            preset=preset,
            urls=urls,
            dwell_seconds=dwell_seconds,
            scroll_rounds=scroll_rounds,
        )

    def broadcast(
        self,
        action: str = "navigate",
        *,
        profiles: list[str] | None = None,
        url: str = "",
        text: str = "",
        texts_per_window: list[str] | None = None,
        selector: str = "",
        delta_y: float = 500.0,
        clear: bool = False,
        submit: bool = False,
        speed: float = 1.3,
    ) -> dict[str, Any]:
        pids = _resolve_profile_ids(self.client, profiles) if profiles else None
        return self.client.broadcast_windows(
            action,
            profile_ids=pids,
            url=url,
            text=text,
            texts_per_window=texts_per_window,
            selector=selector,
            delta_y=delta_y,
            clear=clear,
            submit=submit,
            speed=speed,
        )

    def arrange_windows(
        self,
        *,
        layout: str = "grid",
        profiles: list[str] | None = None,
        screen_width: int = 1728,
        screen_height: int = 1040,
        columns: int = 0,
    ) -> dict[str, Any]:
        pids = _resolve_profile_ids(self.client, profiles) if profiles else None
        return self.client.arrange_windows(
            layout=layout,
            profile_ids=pids,
            screen_width=screen_width,
            screen_height=screen_height,
            columns=columns,
        )

    def stage_social_media(self, file_path: str) -> dict[str, Any]:
        return self.client.stage_social_media(file_path)

    def schedule_social_post(
        self,
        title: str,
        *,
        content_body: str = "",
        media_paths: list[str] | None = None,
        media_urls: list[str] | None = None,
        profile: str = "",
        platform: str = "TikTok",
        scheduled_at: str = "",
        target_url: str = "",
        jitter_minutes: int = 12,
        slice_duration_min: int = 10,
        swap_out_after: bool = True,
        publish_mode: str = "auto",
        run_now: bool = False,
    ) -> dict[str, Any]:
        pid = _resolve_profile_id(self.client, profile) if profile else (self.active_profile_id or None)
        return _call_social_calendar(
            lambda: self.client.schedule_social_post(
                title,
                content_body=content_body,
                media_paths=media_paths,
                media_urls=media_urls,
                profile_id=pid,
                platform=platform,
                scheduled_at=scheduled_at,
                target_url=target_url,
                jitter_minutes=jitter_minutes,
                slice_duration_min=slice_duration_min,
                swap_out_after=swap_out_after,
                publish_mode=publish_mode,
                run_now=run_now,
            )
        )

    def fanout_social_post(
        self,
        title: str,
        profiles: list[str],
        *,
        content_body: str = "",
        media_paths: list[str] | None = None,
        media_urls: list[str] | None = None,
        platform: str = "",
        scheduled_at: str = "",
        target_url: str = "",
        stagger_minutes: int = 15,
        jitter_minutes: int = 12,
        auto_match_platform: bool = True,
        slice_duration_min: int = 10,
        swap_out_after: bool = True,
        publish_mode: str = "auto",
    ) -> dict[str, Any]:
        pids = _resolve_profile_ids(self.client, profiles)
        if not pids:
            raise BrowserCLIError("INVALID_PROFILES", "fanout_social_post requires at least one profile.", transient=False)
        return _call_social_calendar(
            lambda: self.client.fanout_social_post(
                title,
                pids,
                content_body=content_body,
                media_paths=media_paths,
                media_urls=media_urls,
                platform=platform,
                scheduled_at=scheduled_at,
                target_url=target_url,
                stagger_minutes=stagger_minutes,
                jitter_minutes=jitter_minutes,
                auto_match_platform=auto_match_platform,
                slice_duration_min=slice_duration_min,
                swap_out_after=swap_out_after,
                publish_mode=publish_mode,
            )
        )

    def batch_schedule_social_posts(
        self,
        items: list[dict[str, Any]],
        *,
        profile: str = "",
        platform: str = "TikTok",
        start_at: str = "",
        interval_minutes: int = 720,
        jitter_minutes: int = 12,
        swap_out_after: bool = True,
        publish_mode: str = "auto",
    ) -> dict[str, Any]:
        default_pid = _resolve_profile_id(self.client, profile) if profile else (self.active_profile_id or None)
        resolved_items: list[dict[str, Any]] = []
        for raw in items:
            entry = dict(raw)
            prof_ref = str(entry.pop("profile", "") or "").strip()
            if prof_ref and not entry.get("profile_id"):
                entry["profile_id"] = _resolve_profile_id(self.client, prof_ref)
            resolved_items.append(entry)
        return _call_social_calendar(
            lambda: self.client.batch_schedule_social_posts(
                resolved_items,
                profile_id=default_pid,
                platform=platform,
                start_at=start_at,
                interval_minutes=interval_minutes,
                jitter_minutes=jitter_minutes,
                swap_out_after=swap_out_after,
                publish_mode=publish_mode,
            )
        )

    def list_social_calendar(self, *, month: str = "", profile: str = "", status: str = "all") -> list[dict[str, Any]]:
        pid = _resolve_profile_id(self.client, profile) if profile else ""
        return _call_social_calendar(lambda: self.client.list_social_calendar(month=month, profile_id=pid, status=status))

    def run_social_calendar_task(self, task_id: str) -> dict[str, Any]:
        return _call_social_calendar(lambda: self.client.run_social_calendar_task(task_id))

    def api_help(self, topic: str = "") -> str:
        text = format_api_help(topic)
        self.log(text)
        return text

    def build_namespace(self) -> dict[str, Any]:
        return {
            "session": self,
            "client": self.client,
            "list_profiles": self.list_profiles,
            "use_default_browser": self.use_default_browser,
            "create_profile": self.create_profile,
            "use_profile": self.use_profile,
            "stop_profile": self.stop_profile,
            "list_tabs": self.list_tabs,
            "use_tab": self.use_tab,
            "activate_tab": self.activate_tab,
            "new_tab": self.new_tab,
            "close_tab": self.close_tab,
            "open_or_reuse_tab": self.open_or_reuse_tab,
            "go_back": self.go_back,
            "go_forward": self.go_forward,
            "reload": self.reload,
            "snapshot_text": self.snapshot_text,
            "resolve_target": self.resolve_target,
            "capture_network_json": self.capture_network_json,
            "click": self.click,
            "fill": self.fill,
            "select_option": self.select_option,
            "upload": self.upload,
            "hover": self.hover,
            "move_mouse": self.move_mouse,
            "drag": self.drag,
            "press": self.press,
            "scroll": self.scroll,
            "handle_dialog": self.handle_dialog,
            "wait_for_download": self.wait_for_download,
            "wait_for": self.wait_for,
            "wait_for_human": self.wait_for_human,
            "js": self.js,
            "cdp": self.cdp,
            "screenshot": self.screenshot,
            "set_input_mode": self.set_input_mode,
            "set_pace": self.set_pace,
            "set_draft_only": self.set_draft_only,
            "site": self.site,
            "get_totp": self.get_totp,
            "autofill": self.autofill,
            "autofill_email_otp": self.autofill_email_otp,
            "autofill_sms_otp": self.autofill_sms_otp,
            "paste_human": self.paste_human,
            "warmup": self.warmup,
            "broadcast": self.broadcast,
            "arrange_windows": self.arrange_windows,
            "stage_social_media": self.stage_social_media,
            "schedule_social_post": self.schedule_social_post,
            "fanout_social_post": self.fanout_social_post,
            "batch_schedule_social_posts": self.batch_schedule_social_posts,
            "list_social_calendar": self.list_social_calendar,
            "run_social_calendar_task": self.run_social_calendar_task,
            "log": self.log,
            "help": self.api_help,
            "sleep": time.sleep,
            "json": json,
        }


def run_script(code: str, session: MoltskinBrowserSession) -> dict[str, Any]:
    ns = session.build_namespace()
    compiled = compile(code, "<moltskin-browser>", "exec")
    exec(compiled, ns, ns)  # noqa: S102
    return ns


ALLOWED_BATCH_ACTIONS = frozenset(
    {
        "open_or_reuse_tab",
        "snapshot_text",
        "click",
        "fill",
        "select_option",
        "hover",
        "drag",
        "press",
        "scroll",
        "wait_for",
        "handle_dialog",
        "go_back",
        "go_forward",
        "reload",
        "use_tab",
        "sleep",
    }
)


def _step_input_override(step: dict[str, Any], default: InputMode) -> InputMode | None:
    if any(key in step and step[key] is not None for key in ("input_mode", "fast", "humanize")):
        return parse_request_input_mode(step, default=default)
    return None


def execute_steps(
    session: MoltskinBrowserSession,
    steps: list[dict[str, Any]],
    *,
    max_steps: int = 20,
    cancel_event: Any = None,
    return_on_error: bool = False,
) -> dict[str, Any]:
    """Execute a whitelisted list of structured browser steps (no exec/shell, safe for built-in Agent)."""
    if not isinstance(steps, list) or not steps:
        raise BrowserCLIError("INVALID_STEPS", "steps must be a non-empty list.", transient=False)
    if len(steps) > max_steps:
        raise BrowserCLIError("TOO_MANY_STEPS", f"At most {max_steps} steps per batch.", transient=False)

    results: list[dict[str, Any]] = []
    last_snapshot = ""

    for idx, step in enumerate(steps, start=1):
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            if return_on_error:
                return {
                    "ok": False,
                    "cancelled": True,
                    "failed_step": idx,
                    "steps_executed": len(results),
                    "active_target_id": session.active_target_id,
                    "results": results,
                    "last_snapshot": last_snapshot,
                    "error": "Batch cancelled by user.",
                }
            raise BrowserCLIError("CANCELLED", "Batch cancelled by user.", transient=False)
        if not isinstance(step, dict):
            raise BrowserCLIError("INVALID_STEP", f"Step #{idx} must be an object.", transient=False)
        action = str(step.get("action") or "").strip().lower()
        if action not in ALLOWED_BATCH_ACTIONS:
            raise BrowserCLIError(
                "DISALLOWED_ACTION",
                f"Step #{idx} action '{action}' is not allowed. Allowed: {sorted(ALLOWED_BATCH_ACTIONS)}",
                transient=False,
            )

        try:
            if action == "open_or_reuse_tab":
                url = str(step.get("url") or "").strip()
                res = session.open_or_reuse_tab(
                    url,
                    wait=bool(step.get("wait", True)),
                    timeout=float(step.get("timeout", 20.0)),
                )
                results.append({"step": idx, "action": action, "url": res.get("url", url), "reused": bool(res.get("reused"))})
            elif action == "snapshot_text":
                snap = session.snapshot_text(
                    max_elements=int(step.get("max_elements", 80)),
                    include_text=bool(step.get("include_text", True)),
                    text_limit=int(step.get("text_limit", 2400)),
                    scope=str(step.get("scope") or "all"),
                )
                last_snapshot = snap
                results.append({"step": idx, "action": action, "chars": len(snap)})
            elif action == "click":
                target = str(step.get("target") or step.get("selector") or "").strip()
                step_mode = _step_input_override(step, session.input_mode)
                res = session.click(
                    target or None,
                    x=float(step["x"]) if step.get("x") is not None else None,
                    y=float(step["y"]) if step.get("y") is not None else None,
                    button=str(step.get("button") or "left"),
                    click_count=int(step.get("click_count", 1)),
                    humanize=step_mode,
                    speed=float(step.get("speed") or 1.0),
                    dialog=str(step["dialog"]) if step.get("dialog") else None,
                    prompt_text=str(step.get("prompt_text") or ""),
                )
                rec: dict[str, Any] = {
                    "step": idx,
                    "action": action,
                    "target": target,
                    "ok": True,
                    "selector": res.get("selector", ""),
                }
                if res.get("popups"):
                    rec["popups"] = res["popups"]
                    if step.get("switch_to_popup") and isinstance(res["popups"], list) and res["popups"][0].get("target_id"):
                        session.use_tab(str(res["popups"][0]["target_id"]))
                if res.get("dialogs"):
                    rec["dialogs"] = res["dialogs"]
                results.append(rec)
            elif action == "fill":
                target = str(step.get("target") or step.get("selector") or "").strip()
                val = str(step.get("value") if step.get("value") is not None else step.get("text") or "")
                step_mode = _step_input_override(step, session.input_mode)
                res = session.fill(
                    target,
                    val,
                    clear=bool(step.get("clear", True)),
                    submit=bool(step.get("submit", False)),
                    humanize=step_mode,
                    speed=float(step.get("speed") or 1.0),
                )
                results.append({"step": idx, "action": action, "target": target, "chars": len(val), "ok": True})
            elif action == "select_option":
                target = str(step.get("target") or step.get("selector") or "").strip()
                val = str(step.get("value") if step.get("value") is not None else step.get("text") or "")
                step_mode = _step_input_override(step, session.input_mode)
                session.select_option(target, val, humanize=step_mode)
                results.append({"step": idx, "action": action, "target": target, "value": val, "ok": True})
            elif action == "hover":
                target = str(step.get("target") or step.get("selector") or "").strip()
                step_mode = _step_input_override(step, session.input_mode)
                session.hover(
                    target or None,
                    x=float(step["x"]) if step.get("x") is not None else None,
                    y=float(step["y"]) if step.get("y") is not None else None,
                    humanize=step_mode,
                    speed=float(step.get("speed") or 1.0),
                )
                results.append({"step": idx, "action": action, "target": target, "ok": True})
            elif action == "drag":
                src = str(step.get("source") or step.get("source_selector") or "").strip()
                tgt = str(step.get("target") or step.get("target_selector") or "").strip()
                step_mode = _step_input_override(step, session.input_mode)
                session.drag(
                    src or None,
                    tgt or None,
                    source_x=float(step["source_x"]) if step.get("source_x") is not None else None,
                    source_y=float(step["source_y"]) if step.get("source_y") is not None else None,
                    target_x=float(step["target_x"]) if step.get("target_x") is not None else None,
                    target_y=float(step["target_y"]) if step.get("target_y") is not None else None,
                    humanize=step_mode,
                    speed=float(step.get("speed") or 1.0),
                )
                results.append({"step": idx, "action": action, "source": src, "target": tgt, "ok": True})
            elif action == "press":
                key = str(step.get("key") or "Enter")
                step_mode = _step_input_override(step, session.input_mode)
                session.press(key, humanize=step_mode, speed=float(step.get("speed") or 1.0))
                results.append({"step": idx, "action": action, "key": key, "ok": True})
            elif action == "scroll":
                dy = float(step.get("delta_y", 600))
                dx = float(step.get("delta_x", 0))
                target = str(step.get("target") or step.get("selector") or "").strip()
                step_mode = _step_input_override(step, session.input_mode)
                session.scroll(
                    delta_y=dy,
                    delta_x=dx,
                    selector=target or None,
                    x=float(step["x"]) if step.get("x") is not None else None,
                    y=float(step["y"]) if step.get("y") is not None else None,
                    humanize=step_mode,
                    speed=float(step.get("speed") or 1.0),
                )
                results.append({"step": idx, "action": action, "delta_y": dy, "ok": True})
            elif action == "wait_for":
                res = session.wait_for(
                    selector=step.get("selector") or step.get("target"),
                    text=step.get("text"),
                    url_contains=step.get("url_contains"),
                    state=str(step.get("state") or "visible"),
                    timeout=float(step.get("timeout", 15.0)),
                )
                results.append({"step": idx, "action": action, "ok": True, "matched": res})
            elif action == "handle_dialog":
                res = session.handle_dialog(
                    accept=bool(step.get("accept", True)),
                    prompt_text=str(step.get("prompt_text") or ""),
                )
                results.append({"step": idx, "action": action, "ok": True, **res})
            elif action == "go_back":
                res = session.go_back()
                results.append({"step": idx, "action": action, "ok": True, "url": res.get("url", "")})
            elif action == "go_forward":
                res = session.go_forward()
                results.append({"step": idx, "action": action, "ok": True, "url": res.get("url", "")})
            elif action == "reload":
                res = session.reload()
                results.append({"step": idx, "action": action, "ok": True, "url": res.get("url", "")})
            elif action == "use_tab":
                tid = str(step.get("target_id") or "").strip()
                if tid:
                    session.use_tab(tid)
                results.append({"step": idx, "action": action, "ok": True, "target_id": session.active_target_id})
            elif action == "sleep":
                secs = max(0.0, min(5.0, float(step.get("seconds", 0.5))))
                time.sleep(secs)
                results.append({"step": idx, "action": action, "seconds": secs})
        except Exception as exc:  # noqa: BLE001
            if return_on_error:
                return {
                    "ok": False,
                    "failed_step": idx,
                    "failed_action": action,
                    "steps_executed": len(results),
                    "active_target_id": session.active_target_id,
                    "results": results,
                    "last_snapshot": last_snapshot,
                    "error": str(exc),
                }
            raise

    return {
        "ok": True,
        "steps_executed": len(results),
        "active_target_id": session.active_target_id,
        "results": results,
        "last_snapshot": last_snapshot,
    }


def _notify_desktop(title: str, message: str) -> None:
    try:
        if sys.platform == "darwin":
            # Pass title & message via argv so quotes/backslashes/newlines can never inject AppleScript.
            script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
            subprocess.run(
                ["osascript", "-e", script, "--", str(title), str(message)],
                check=False,
                capture_output=True,
                timeout=2.0,
            )
        elif sys.platform.startswith("linux") and shutil.which("notify-send"):
            subprocess.run(
                ["notify-send", str(title), str(message)],
                check=False,
                capture_output=True,
                timeout=2.0,
            )
    except Exception:  # noqa: BLE001
        pass


# ---- Skill & MCP installer --------------------------------------------------

AGENT_META: tuple[dict[str, Any], ...] = (
    {"id": "claude", "name": "Claude Code", "home_dir": ".claude", "mcp_format": "json"},
    {"id": "codex", "name": "Codex CLI", "home_dir": ".codex", "alt_home_dirs": (".agents",), "mcp_format": "toml"},
    {"id": "antigravity", "name": "Antigravity", "home_dir": ".gemini", "mcp_format": "json"},
    {"id": "cursor", "name": "Cursor", "home_dir": ".cursor", "mcp_format": "json"},
    {"id": "windsurf", "name": "Windsurf", "home_dir": ".codeium/windsurf", "mcp_format": "json"},
    {"id": "openclaw", "name": "OpenClaw", "home_dir": ".openclaw", "mcp_format": ""},
)


def _resolve_skill_source_dir() -> Path:
    if (SKILL_SOURCE_DIR / "SKILL.md").is_file():
        return SKILL_SOURCE_DIR
    if (_PACKAGED_SKILL_DIR / "SKILL.md").is_file():
        return _PACKAGED_SKILL_DIR
    return SKILL_SOURCE_DIR


def default_skill_targets(home: Path | None = None) -> dict[str, Path]:
    h = home or Path.home()
    return {
        "claude": h / ".claude" / "skills" / "moltskin-browser",
        "codex": h / ".codex" / "skills" / "moltskin-browser",
        "antigravity": h / ".gemini" / "config" / "skills" / "moltskin-browser",
        "cursor": h / ".cursor" / "skills" / "moltskin-browser",
        "windsurf": h / ".codeium" / "windsurf" / "skills" / "moltskin-browser",
        "openclaw": h / ".openclaw" / "skills" / "moltskin-browser",
    }


def _extra_skill_targets(home: Path | None = None) -> dict[str, list[Path]]:
    """Additional modern Agent Skills paths mirrored on install (e.g. Codex ~/.agents/skills)."""
    h = home or Path.home()
    return {
        "codex": [h / ".agents" / "skills" / "moltskin-browser"],
    }


def default_mcp_config_paths(home: Path | None = None) -> dict[str, Path]:
    h = home or Path.home()
    return {
        "claude": h / ".claude.json",
        "codex": h / ".codex" / "config.toml",
        "antigravity": h / ".gemini" / "antigravity" / "mcp_config.json",
        "cursor": h / ".cursor" / "mcp.json",
        "windsurf": h / ".codeium" / "windsurf" / "mcp_config.json",
    }


def _skill_bin_path(home: Path) -> Path:
    name = "moltskin-browser.cmd" if sys.platform == "win32" else "moltskin-browser"
    return home / ".local" / "bin" / name


def _mcp_bin_path(home: Path) -> Path:
    name = "moltskin-mcp.cmd" if sys.platform == "win32" else "moltskin-mcp"
    return home / ".local" / "bin" / name


def _write_cli_wrapper(bin_path: Path, module_name: str) -> None:
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    py_exec = _find_python_executable()
    py_home = os.environ.get("PYTHONHOME", "")
    ld_lib = os.environ.get("LD_LIBRARY_PATH", "")
    if sys.platform == "win32":
        wrapper = (
            "@echo off\r\n"
            f'set "PYTHONPATH={ROOT};%PYTHONPATH%"\r\n'
            f'"{py_exec}" -m {module_name} %*\r\n'
        )
        bin_path.write_text(wrapper, encoding="utf-8", newline="")
    else:
        lines = ["#!/usr/bin/env bash", "set -euo pipefail", f'export PYTHONPATH="{ROOT}:${{PYTHONPATH:-}}"']
        if py_home:
            lines.append(f'export PYTHONHOME="{py_home}"')
        if ld_lib:
            lines.append(f'export LD_LIBRARY_PATH="{ld_lib}:${{LD_LIBRARY_PATH:-}}"')
        lines.append(f'exec "{py_exec}" -m {module_name} "$@"')
        bin_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _normalize_mcp_toolset(toolset: str | None, *, default: str = "safe") -> str:
    val = str(toolset or "").strip().lower()
    if val in ("safe", "core", "full"):
        return val
    return default


def _inspect_mcp_config(agent_id: str, cfg_path: Path) -> dict[str, Any]:
    empty = {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
    if not cfg_path.is_file():
        return empty
    try:
        raw = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return empty
    if agent_id == "codex":
        m_sec = re.search(r"(?ms)^\[mcp_servers\.moltskin\]\s*\n(.*?)(?=^\[|\Z)", raw)
        if not m_sec:
            return empty
        body = m_sec.group(1)
        m_ts = re.search(r'"--toolset"\s*,\s*"(safe|core|full)"', body)
        toolset = m_ts.group(1) if m_ts else "full"
        m_env = re.search(r"(?ms)^\[mcp_servers\.moltskin\.env\]\s*\n(.*?)(?=^\[|\Z)", raw)
        tok = ""
        if m_env:
            m_tok = re.search(r'^\s*MOLTSKIN_TOKEN\s*=\s*"([^"]+)"', m_env.group(1), re.MULTILINE)
            if m_tok:
                tok = m_tok.group(1).strip()
        scoped = tok.startswith("msk_")
        return {
            "installed": True,
            "toolset": toolset,
            "scoped": scoped,
            "token_prefix": tok[:12] if scoped else "",
        }
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return empty
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get("moltskin") if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return empty
    args_list = entry.get("args") if isinstance(entry.get("args"), list) else []
    toolset = "full"
    for i, item in enumerate(args_list):
        if item == "--toolset" and i + 1 < len(args_list):
            cand = str(args_list[i + 1]).strip().lower()
            if cand in ("safe", "core", "full"):
                toolset = cand
            break
    env_dict = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    tok = str(env_dict.get("MOLTSKIN_TOKEN") or "").strip()
    scoped = tok.startswith("msk_")
    return {
        "installed": True,
        "toolset": toolset,
        "scoped": scoped,
        "token_prefix": tok[:12] if scoped else "",
    }


def _is_mcp_configured(agent_id: str, cfg_path: Path) -> bool:
    return bool(_inspect_mcp_config(agent_id, cfg_path)["installed"])


def _build_mcp_server_entry(
    home: Path,
    *,
    toolset: str = "safe",
    auto_start: bool = True,
    token: str | None = None,
) -> dict[str, Any]:
    mcp_bin = _mcp_bin_path(home)
    if not mcp_bin.exists():
        _write_cli_wrapper(mcp_bin, "moltskin.services.core.mcp_server")
    eff_toolset = _normalize_mcp_toolset(toolset, default="safe")
    args = ["--toolset", eff_toolset]
    if auto_start:
        args.append("--auto-start")
    entry: dict[str, Any] = {"command": str(mcp_bin), "args": args}
    clean_tok = str(token or "").strip()
    if clean_tok:
        entry["env"] = {"MOLTSKIN_TOKEN": clean_tok}
    return entry


def _mcp_command_preview(home: Path, *, toolset: str = "safe") -> str:
    mcp_bin = _mcp_bin_path(home)
    eff_toolset = _normalize_mcp_toolset(toolset, default="safe")
    if mcp_bin.exists():
        return f'claude mcp add moltskin -- "{mcp_bin}" --toolset {eff_toolset} --auto-start'
    py_exec = _find_python_executable()
    mcp_script = ROOT / "moltskin" / "services" / "core" / "mcp_server.py"
    return f'claude mcp add moltskin -- "{py_exec}" "{mcp_script}" --toolset {eff_toolset} --auto-start'


def detect_agent_skills(home: Path | None = None) -> dict[str, Any]:
    h = home or Path.home()
    src_dir = _resolve_skill_source_dir()
    src_skill = src_dir / "SKILL.md"
    src_bytes = src_skill.read_bytes() if src_skill.is_file() else b""
    targets = default_skill_targets(h)
    extras = _extra_skill_targets(h)
    mcp_paths = default_mcp_config_paths(h)
    bin_path = _skill_bin_path(h)
    mcp_bin = _mcp_bin_path(h)
    agents: list[dict[str, Any]] = []
    for meta in AGENT_META:
        aid = meta["id"]
        dest = targets[aid]
        extra_list = extras.get(aid, [])
        detected = (h / meta["home_dir"]).exists() or any((h / d).exists() for d in meta.get("alt_home_dirs", ()))
        symlink_broken = dest.is_symlink() and not dest.exists()
        dest_skill = dest / "SKILL.md"
        installed = dest_skill.is_file()
        outdated = False
        if installed and src_bytes and not dest.is_symlink():
            try:
                outdated = dest_skill.read_bytes() != src_bytes
            except OSError:
                outdated = False
        mcp_cfg = mcp_paths.get(aid)
        mcp_supported = bool(meta.get("mcp_format")) and mcp_cfg is not None
        mcp_info = (
            _inspect_mcp_config(aid, mcp_cfg)
            if (mcp_supported and mcp_cfg is not None)
            else {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
        )
        agents.append(
            {
                "id": aid,
                "name": meta["name"],
                "detected": detected,
                "installed": installed,
                "skill_outdated": outdated,
                "symlink_broken": symlink_broken,
                "skill_path": str(dest),
                "extra_skill_paths": [str(p) for p in extra_list],
                "mcp_supported": mcp_supported,
                "mcp_installed": bool(mcp_info["installed"]),
                "mcp_toolset": str(mcp_info["toolset"]),
                "mcp_scoped": bool(mcp_info["scoped"]),
                "mcp_token_prefix": str(mcp_info["token_prefix"]),
                "mcp_config_path": str(mcp_cfg) if mcp_cfg is not None else "",
            }
        )
    return {
        "skill_source": str(src_dir),
        "bin_path": str(bin_path),
        "bin_installed": bin_path.exists(),
        "bin_in_path": bool(shutil.which("moltskin-browser")),
        "mcp_bin_path": str(mcp_bin),
        "mcp_bin_installed": mcp_bin.exists(),
        "mcp_command": _mcp_command_preview(h),
        "agents": agents,
    }


def _find_python_executable() -> str:
    for rel in ((".venv", "bin", "python"), (".venv", "Scripts", "python.exe")):
        venv_py = ROOT.joinpath(*rel)
        if venv_py.exists():
            return str(venv_py)
    return sys.executable


def _link_or_copy_skill(src_dir: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.exists():
        if dest.is_symlink():
            dest.unlink()
        elif dest.is_dir():
            shutil.copytree(src_dir, dest, dirs_exist_ok=True)
            return
        else:
            dest.unlink()
    if sys.platform == "win32":
        shutil.copytree(src_dir, dest, dirs_exist_ok=True)
    else:
        try:
            dest.symlink_to(src_dir)
        except OSError:
            shutil.copytree(src_dir, dest, dirs_exist_ok=True)


def _ensure_bin_dir_on_user_path(bin_dir: Path) -> bool:
    """Best-effort user-level PATH registration for ~/.local/bin (real installs only, zero sudo)."""
    bin_str = str(bin_dir)
    path_entries = [p.strip() for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip()]
    norm_target = os.path.normcase(os.path.normpath(bin_str))
    already_in_env = any(os.path.normcase(os.path.normpath(p)) == norm_target for p in path_entries)
    if not already_in_env:
        os.environ["PATH"] = f"{bin_str}{os.pathsep}{os.environ.get('PATH', '')}".rstrip(os.pathsep)

    if sys.platform == "win32":
        try:
            import ctypes
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
                try:
                    cur_val, val_type = winreg.QueryValueEx(key, "Path")
                except FileNotFoundError:
                    cur_val, val_type = "", winreg.REG_EXPAND_SZ
                parts = [p.strip() for p in str(cur_val or "").split(";") if p.strip()]
                has_entry = any(
                    os.path.normcase(os.path.normpath(os.path.expandvars(p))) == norm_target for p in parts
                )
                if not has_entry:
                    parts.append(bin_str)
                    winreg.SetValueEx(key, "Path", 0, val_type or winreg.REG_EXPAND_SZ, ";".join(parts))
                    try:
                        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1000, None)
                    except Exception:  # noqa: BLE001
                        pass
            return True
        except Exception:  # noqa: BLE001
            return already_in_env

    if already_in_env:
        return True

    export_line = 'export PATH="$HOME/.local/bin:$PATH"'
    user_home = Path.home()
    shell_name = Path(os.environ.get("SHELL", "")).name
    rc_candidates: list[Path] = []
    if sys.platform == "darwin" or shell_name == "zsh":
        rc_candidates.append(user_home / ".zshrc")
    if shell_name == "bash" or (user_home / ".bashrc").is_file():
        rc_candidates.append(user_home / ".bashrc")
    updated = False
    for rc in rc_candidates:
        try:
            existing = rc.read_text(encoding="utf-8") if rc.is_file() else ""
            if ".local/bin" not in existing:
                prefix = "\n" if existing and not existing.endswith("\n") else ""
                rc.write_text(f"{existing}{prefix}# Added by Moltskin Browser CLI\n{export_line}\n", encoding="utf-8")
            updated = True
        except OSError:
            continue
    return updated


def install_skills(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
    install_bin: bool = True,
) -> dict[str, Any]:
    src_dir = _resolve_skill_source_dir()
    if not (src_dir / "SKILL.md").exists():
        raise FileNotFoundError(f"Skill source not found: {src_dir / 'SKILL.md'}")

    all_targets = default_skill_targets(home)
    extras = _extra_skill_targets(home)
    h = home or Path.home()
    meta_by_id = {m["id"]: m for m in AGENT_META}
    if targets:
        selected = {k: all_targets[k] for k in targets if k in all_targets}
    else:
        # Always install for claude, codex, antigravity; include others when their home config dir exists.
        selected = {
            k: v
            for k, v in all_targets.items()
            if k in ("claude", "codex", "antigravity")
            or (h / meta_by_id[k]["home_dir"]).exists()
            or any((h / d).exists() for d in meta_by_id[k].get("alt_home_dirs", ()))
        }

    installed: dict[str, str] = {}
    for name, dest in selected.items():
        _link_or_copy_skill(src_dir, dest)
        installed[name] = str(dest)
        for extra_dest in extras.get(name, []):
            _link_or_copy_skill(src_dir, extra_dest)

    bin_path_str = ""
    mcp_bin_str = ""
    path_configured = False
    if install_bin:
        bin_path = _skill_bin_path(h)
        _write_cli_wrapper(bin_path, "moltskin.browser_cli")
        bin_path_str = str(bin_path)
        mcp_bin = _mcp_bin_path(h)
        _write_cli_wrapper(mcp_bin, "moltskin.services.core.mcp_server")
        mcp_bin_str = str(mcp_bin)
        if home is None:
            path_configured = _ensure_bin_dir_on_user_path(bin_path.parent)

    return {
        "skill_source": str(src_dir),
        "installed": installed,
        "bin": bin_path_str,
        "mcp_bin": mcp_bin_str,
        "path_configured": path_configured,
    }


def resolve_mcp_target_agents(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """Return the exact agent IDs that ``install_mcp_configs`` will configure."""
    h = home or Path.home()
    mcp_paths = default_mcp_config_paths(h)
    meta_by_id = {m["id"]: m for m in AGENT_META}
    if targets:
        return [k for k in mcp_paths if k in targets]
    return [
        k
        for k in mcp_paths
        if (h / meta_by_id[k]["home_dir"]).exists()
        or any((h / d).exists() for d in meta_by_id[k].get("alt_home_dirs", ()))
        or k in ("claude", "codex", "antigravity")
    ]


def install_mcp_configs(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
    toolset: str = "core",
    auto_start: bool = True,
    tokens_by_agent: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Safely register Moltskin MCP server into Antigravity, Codex, Claude Code, Cursor & Windsurf configs."""
    h = home or Path.home()
    mcp_paths = default_mcp_config_paths(h)
    selected_ids = resolve_mcp_target_agents(targets=targets, home=h)
    selected = {k: mcp_paths[k] for k in selected_ids if k in mcp_paths}
    eff_toolset = _normalize_mcp_toolset(toolset, default="core")
    tok_map = tokens_by_agent or {}

    base_entry = _build_mcp_server_entry(h, toolset=eff_toolset, auto_start=auto_start)
    configured: dict[str, str] = {}
    for aid, cfg_path in selected.items():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        agent_tok = str(tok_map.get(aid) or tok_map.get("*") or "").strip()
        agent_entry = _build_mcp_server_entry(
            h, toolset=eff_toolset, auto_start=auto_start, token=agent_tok or None
        )
        if aid == "codex":
            existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            args_toml = ", ".join(json.dumps(a) for a in agent_entry["args"])
            block = (
                "[mcp_servers.moltskin]\n"
                f"command = {json.dumps(agent_entry['command'])}\n"
                f"args = [{args_toml}]\n"
            )
            if agent_tok:
                block += (
                    "\n[mcp_servers.moltskin.env]\n"
                    f"MOLTSKIN_TOKEN = {json.dumps(agent_tok)}\n"
                )
            # Strip any prior [mcp_servers.moltskin] and [mcp_servers.moltskin.env] blocks idempotently
            cleaned = re.sub(r"(?ms)^\[mcp_servers\.moltskin\.env\]\s*\n.*?(?=^\[|\Z)", "", existing)
            section_re = re.compile(r"(?ms)^\[mcp_servers\.moltskin\]\s*\n.*?(?=^\[|\Z)")
            if section_re.search(cleaned):
                updated = section_re.sub(block + "\n", cleaned, count=1)
            else:
                updated = cleaned.rstrip() + ("\n\n" if cleaned.strip() else "") + block
            cfg_path.write_text(updated, encoding="utf-8")
        else:
            data: dict[str, Any] = {}
            if cfg_path.is_file():
                raw = cfg_path.read_text(encoding="utf-8").strip()
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        data = parsed
            servers = data.get("mcpServers")
            if not isinstance(servers, dict):
                servers = {}
                data["mcpServers"] = servers
            servers["moltskin"] = dict(agent_entry)
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if agent_tok and sys.platform != "win32":
            try:
                cfg_path.chmod(0o600)
            except OSError:
                pass
        configured[aid] = str(cfg_path)
    return {
        "configured": configured,
        "entry": base_entry,
        "toolset": eff_toolset,
        "scoped_agents": sorted(aid for aid in configured if str(tok_map.get(aid) or tok_map.get("*") or "").startswith("msk_")),
    }


def uninstall_skills(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
    remove_mcp: bool = False,
) -> dict[str, Any]:
    h = home or Path.home()
    all_targets = default_skill_targets(h)
    extras = _extra_skill_targets(h)
    mcp_paths = default_mcp_config_paths(h)
    names = [t for t in (targets or list(all_targets.keys())) if t in all_targets]
    removed: list[str] = []
    removed_mcp: list[str] = []
    for name in names:
        for dest in [all_targets[name], *extras.get(name, [])]:
            if dest.is_symlink():
                dest.unlink(missing_ok=True)
                removed.append(str(dest))
            elif dest.is_dir():
                shutil.rmtree(dest, ignore_errors=True)
                removed.append(str(dest))
        if remove_mcp and name in mcp_paths and mcp_paths[name].is_file():
            cfg_path = mcp_paths[name]
            try:
                if name == "codex":
                    raw = cfg_path.read_text(encoding="utf-8")
                    updated = re.sub(r"(?ms)^\[mcp_servers\.moltskin\.env\]\s*\n.*?(?=^\[|\Z)", "", raw)
                    updated = re.sub(r"(?ms)^\[mcp_servers\.moltskin\]\s*\n.*?(?=^\[|\Z)", "", updated)
                    if updated != raw:
                        cfg_path.write_text(updated.rstrip() + "\n", encoding="utf-8")
                        removed_mcp.append(str(cfg_path))
                else:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and "moltskin" in data["mcpServers"]:
                        del data["mcpServers"]["moltskin"]
                        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        removed_mcp.append(str(cfg_path))
            except Exception:  # noqa: BLE001
                pass
    return {"removed": removed, "removed_mcp": removed_mcp}


def sync_installed_skills_on_startup(*, home: Path | None = None) -> dict[str, Any]:
    """Refresh already-installed skill links/copies and CLI wrappers after app upgrades.

    Strictly non-invasive: only repairs or updates agent skill directories that the
    user previously opted into (installed or broken-symlinked). Never touches unopted
    agent directories or any MCP config / token files.
    """
    src_dir = _resolve_skill_source_dir()
    src_skill = src_dir / "SKILL.md"
    if not src_skill.is_file():
        return {"refreshed": [], "bin_refreshed": False}
    src_bytes = src_skill.read_bytes()
    h = home or Path.home()
    all_targets = default_skill_targets(h)
    extras = _extra_skill_targets(h)
    refreshed: list[str] = []
    for name, dest in all_targets.items():
        paths = [dest, *extras.get(name, [])]
        any_present = any(p.is_symlink() or (p / "SKILL.md").is_file() for p in paths)
        if not any_present:
            continue
        for p in paths:
            needs_refresh = (
                (p.is_symlink() and not p.exists())
                or (p.is_symlink() and p.resolve() != src_dir.resolve())
                or (not p.is_symlink() and (not (p / "SKILL.md").is_file() or (p / "SKILL.md").read_bytes() != src_bytes))
            )
            if needs_refresh:
                _link_or_copy_skill(src_dir, p)
                refreshed.append(str(p))

    bin_refreshed = False
    bin_path = _skill_bin_path(h)
    if bin_path.exists() or bin_path.is_symlink() or refreshed:
        _write_cli_wrapper(bin_path, "moltskin.browser_cli")
        bin_refreshed = True
    mcp_bin = _mcp_bin_path(h)
    if mcp_bin.exists() or mcp_bin.is_symlink():
        _write_cli_wrapper(mcp_bin, "moltskin.services.core.mcp_server")
    return {"refreshed": refreshed, "bin_refreshed": bin_refreshed}


def render_skill_guide() -> str:
    """Render the live version-matched Moltskin Browser guide for external AI agents."""
    from moltskin import __version__
    from moltskin._chromium import native as chromium_native

    src_dir = _resolve_skill_source_dir()
    src_skill = src_dir / "SKILL.md"
    raw = src_skill.read_text(encoding="utf-8") if src_skill.is_file() else "# Moltskin Browser (`moltskin-browser`)\n"
    if raw.startswith("---\n"):
        parts = raw.split("---\n", 2)
        body = parts[2].lstrip("\n") if len(parts) == 3 else raw
    else:
        body = raw

    installed_versions: list[str] = []
    default_ver = ""
    try:
        builds, def_ver, _ = chromium_native.build_catalog()
        installed_versions = sorted(builds.keys(), reverse=True)
        default_ver = str(def_ver or "")
    except Exception:  # noqa: BLE001
        pass

    kernels_line = ", ".join(installed_versions) if installed_versions else "(none detected — run `moltskin install`)"
    header = "\n".join(
        [
            f"[moltskin-browser:skill] Moltskin v{__version__}",
            f"Installed Chromium kernels: {kernels_line}" + (f" (default: {default_ver})" if default_ver else ""),
            f"CLI binary: {_skill_bin_path(Path.home())}",
            "",
        ]
    )
    return header + body.rstrip() + "\n\n[moltskin-browser:skill] end of guide\n"


def _cmd_skill(_args: argparse.Namespace) -> int:
    print(render_skill_guide(), end="")
    return 0


# ---- CLI entrypoint ---------------------------------------------------------

def _cmd_status(args: argparse.Namespace) -> int:
    with MoltskinClient(base_url=args.base_url, token=args.token) as client:
        engine = client.engine_info()
        profiles = client.list_profiles()
        kernels_info: list[dict[str, Any]] = []
        try:
            kdata = client._request("GET", "/kernels")
            kernels_info = [
                {
                    "version": k.get("version"),
                    "channel": k.get("channel"),
                    "installed": bool(k.get("installed")),
                    "is_default": bool(k.get("is_default")),
                }
                for k in (kdata.get("kernels") or [])
            ]
        except Exception:  # noqa: BLE001
            pass
        default_browser_info = None
        try:
            db_state = client.get_default_browser()
            db_prof = db_state.get("profile") if isinstance(db_state, dict) else None
            if isinstance(db_prof, dict):
                default_browser_info = {
                    "id": db_prof.get("id"),
                    "name": db_prof.get("name"),
                    "running": bool(db_prof.get("status") == "running" or db_prof.get("running")),
                }
        except Exception:  # noqa: BLE001
            pass
        payload = {
            "service_url": client.base_url,
            "engine": engine.get("mode") or engine.get("version") or "ready",
            "caller_agent": detect_caller_agent(getattr(args, "agent", None)) or "cli",
            "default_browser": default_browser_info,
            "profiles_total": len(profiles),
            "running_profiles": [
                {
                    "id": p.get("id"),
                    "name": p.get("name"),
                    "agent_control": p.get("agent_control"),
                }
                for p in profiles
                if p.get("running") or p.get("status") == "running"
            ],
            "kernels": kernels_info,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_profiles(args: argparse.Namespace) -> int:
    with MoltskinClient(base_url=args.base_url, token=args.token) as client:
        profiles = _list_all_full_profiles(client, include_personal=True)
        serial_map = _compute_serial_map(profiles)
        items = [_format_profile_summary(p, serial_map) for p in profiles]
        items = _filter_profile_summaries(
            items,
            group=str(getattr(args, "group", "") or ""),
            tag=str(getattr(args, "tag", "") or ""),
            running_only=bool(getattr(args, "running", False)),
        )
        print(json.dumps(items, ensure_ascii=False, indent=2))
    return 0


def _resolve_cli_input_mode(args: argparse.Namespace) -> InputMode:
    if getattr(args, "fast", False) and getattr(args, "human", False):
        raise ValueError("Cannot pass both --fast and --human.")
    if getattr(args, "fast", False):
        return "fast"
    if getattr(args, "human", False):
        return "human"
    return normalize_input_mode(getattr(args, "mode", "auto"), default="auto")


def _cmd_run(args: argparse.Namespace) -> int:
    if args.code is not None:
        code = args.code
    elif args.file:
        code = Path(args.file).read_text(encoding="utf-8")
    else:
        if sys.stdin.isatty():
            print("Reading script from stdin (or pass -c CODE / -f FILE). Use Ctrl-D to run.", file=sys.stderr)
        code = sys.stdin.read()

    if not code.strip():
        print("No script provided on stdin.", file=sys.stderr)
        return 2

    input_mode = _resolve_cli_input_mode(args)
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    session_key = str(getattr(args, "session", "") or os.environ.get("MOLTSKIN_SESSION_ID", "") or agent_src).strip()
    draft_only = True if getattr(args, "draft_only", False) else None
    has_creation_opts = bool(
        getattr(args, "create", False)
        or getattr(args, "proxy", "")
        or getattr(args, "kernel", "")
        or (getattr(args, "os_family", "auto") not in ("", "auto"))
    )
    allow_create = has_creation_opts and not getattr(args, "no_create", False)
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        session = MoltskinBrowserSession(
            client,
            input_mode=input_mode,
            persist_refs=True,
            session_key=session_key,
            draft_only=draft_only,
        )
        if args.profile:
            session.use_profile(
                args.profile,
                create=allow_create,
                kernel=args.kernel or "",
                proxy=args.proxy or "",
                os_family=getattr(args, "os_family", "auto") or "auto",
            )
        run_script(code, session)
    return 0


def _cmd_site(args: argparse.Namespace) -> int:
    from moltskin import site_cli

    fmt = getattr(args, "format", "json") or "json"
    if args.platform == "list" or not args.action:
        print(site_cli.format_site_output(site_cli.list_site_directory(), fmt))
        return 0

    query = " ".join(args.query or []).strip()
    # Try sub-second Tier-1 public API fast path before connecting to local daemon
    if not args.profile and not args.proxy:
        fast = site_cli._try_direct_fast_path(
            (args.platform or "").strip().lower(),
            (args.action or "").strip().lower(),
            query,
            args.limit,
            t0=time.monotonic(),
        )
        if fast is not None:
            print(site_cli.format_site_output(fast, fmt))
            return 0

    input_mode = _resolve_cli_input_mode(args)
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        session = MoltskinBrowserSession(client, input_mode=input_mode)
        res = site_cli.run_site_action(
            session,
            args.platform,
            args.action,
            query=query,
            profile=args.profile or "",
            limit=args.limit,
            kernel=args.kernel or "",
            proxy=args.proxy or "",
            wait_seconds=args.timeout,
        )
    print(site_cli.format_site_output(res, fmt))
    return 0


def _cmd_open(args: argparse.Namespace) -> int:
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        res = client.launch_default_browser(url=args.url or "", focus=not args.background, actor=agent_src)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_autofill(args: argparse.Namespace) -> int:
    if args.email_otp and args.sms_otp:
        raise ValueError("Cannot pass both --email-otp and --sms-otp.")
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        pid = _resolve_profile_id(client, args.profile)
        if args.email_otp:
            res = client.autofill_email_otp(
                pid,
                target_id=args.target_id or "",
                submit=args.submit,
                timeout_sec=args.timeout,
            )
        elif args.sms_otp:
            res = client.autofill_sms_otp(
                pid,
                target_id=args.target_id or "",
                submit=args.submit,
                timeout_sec=args.timeout,
            )
        else:
            res = client.autofill(
                pid,
                submit=args.submit,
                target_id=args.target_id or "",
                platform=args.platform or "",
                speed=args.speed,
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_totp(args: argparse.Namespace) -> int:
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        pid = _resolve_profile_id(client, args.profile)
        res = client.get_totp(pid, platform=args.platform or "")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_paste_human(args: argparse.Namespace) -> int:
    text = _read_text_arg(args.text, args.text_file, allow_stdin=True)
    if not text:
        raise ValueError("Provide text via --text, --text-file, or stdin.")
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        pid = _resolve_profile_id(client, args.profile)
        res = client.paste_human(
            pid,
            text,
            selector=args.selector or "",
            clear=args.clear,
            submit=args.submit,
            target_id=args.target_id or "",
            speed=args.speed,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_warmup(args: argparse.Namespace) -> int:
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        pids = _resolve_profile_ids(client, args.profiles)
        if not pids:
            raise ValueError("Provide at least one profile via --profile / --profiles.")
        urls = [u.strip() for u in (args.urls or []) if u and u.strip()] or None
        if len(pids) == 1:
            res = client.warmup_profile(
                pids[0],
                preset=args.preset,
                urls=urls,
                dwell_seconds=args.dwell,
                scroll_rounds=args.scroll_rounds,
            )
        else:
            res = client.warmup_batch(
                pids,
                preset=args.preset,
                urls=urls,
                dwell_seconds=args.dwell,
                scroll_rounds=args.scroll_rounds,
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_broadcast(args: argparse.Namespace) -> int:
    texts: list[str] = list(args.window_text or [])
    if args.texts_file:
        raw_txt = Path(args.texts_file).expanduser().read_text(encoding="utf-8").strip()
        if raw_txt.startswith("["):
            parsed = json.loads(raw_txt)
            if not isinstance(parsed, list):
                raise ValueError("--texts-file JSON must be an array of strings.")
            texts.extend(str(item) for item in parsed if str(item).strip())
        else:
            texts.extend(line.strip() for line in raw_txt.splitlines() if line.strip())
    text = _read_text_arg(args.text, args.text_file, allow_stdin=False)
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        pids = _resolve_profile_ids(client, args.profiles) if args.profiles else None
        res = client.broadcast_windows(
            args.action,
            profile_ids=pids,
            url=args.url or "",
            text=text,
            texts_per_window=texts or None,
            selector=args.selector or "",
            delta_y=args.delta_y,
            clear=args.clear,
            submit=args.submit,
            speed=args.speed,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_arrange(args: argparse.Namespace) -> int:
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        pids = _resolve_profile_ids(client, args.profiles) if args.profiles else None
        res = client.arrange_windows(
            layout=args.layout,
            profile_ids=pids,
            screen_width=args.screen_width,
            screen_height=args.screen_height,
            columns=args.columns,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_social(args: argparse.Namespace) -> int:
    agent_src = detect_caller_agent(getattr(args, "agent", None)) or "cli"
    action = args.social_action
    with MoltskinClient(base_url=args.base_url, token=args.token, agent_source=agent_src) as client:
        if action == "stage":
            res = client.stage_social_media(args.file_path)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "schedule":
            body = _read_text_arg(args.body, args.body_file, allow_stdin=False)
            pid = _resolve_profile_id(client, args.profile) if args.profile else None
            res = _call_social_calendar(
                lambda: client.schedule_social_post(
                    args.title,
                    content_body=body,
                    media_paths=args.media or None,
                    media_urls=args.media_url or None,
                    profile_id=pid,
                    platform=args.platform,
                    scheduled_at=args.at or "",
                    target_url=args.target_url or "",
                    jitter_minutes=args.jitter,
                    slice_duration_min=args.slice_min,
                    swap_out_after=not args.no_swap_out,
                    publish_mode="draft" if args.draft else "auto",
                    run_now=args.run_now,
                )
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "fanout":
            body = _read_text_arg(args.body, args.body_file, allow_stdin=False)
            pids = _resolve_profile_ids(client, args.profiles)
            if not pids:
                raise ValueError("Provide at least one profile via --profiles.")
            res = _call_social_calendar(
                lambda: client.fanout_social_post(
                    args.title,
                    pids,
                    content_body=body,
                    media_paths=args.media or None,
                    media_urls=args.media_url or None,
                    platform=args.platform or "",
                    scheduled_at=args.at or "",
                    target_url=args.target_url or "",
                    stagger_minutes=args.stagger,
                    jitter_minutes=args.jitter,
                    auto_match_platform=not args.no_auto_match,
                    slice_duration_min=args.slice_min,
                    swap_out_after=not args.no_swap_out,
                    publish_mode="draft" if args.draft else "auto",
                )
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "batch":
            raw_json = (
                Path(args.file).expanduser().read_text(encoding="utf-8")
                if args.file and args.file != "-"
                else sys.stdin.read()
            )
            if not raw_json.strip():
                raise ValueError("Provide a JSON array of items via --file or stdin.")
            parsed = json.loads(raw_json)
            raw_items = parsed.get("items") if isinstance(parsed, dict) else parsed
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError("Batch input must be a non-empty JSON array (or {\"items\": [...]}).")
            resolved_items: list[dict[str, Any]] = []
            for raw in raw_items:
                if not isinstance(raw, dict):
                    raise ValueError("Each batch item must be a JSON object.")
                entry = dict(raw)
                prof_ref = str(entry.pop("profile", "") or "").strip()
                if prof_ref and not entry.get("profile_id"):
                    entry["profile_id"] = _resolve_profile_id(client, prof_ref)
                resolved_items.append(entry)
            default_pid = _resolve_profile_id(client, args.profile) if args.profile else None
            res = _call_social_calendar(
                lambda: client.batch_schedule_social_posts(
                    resolved_items,
                    profile_id=default_pid,
                    platform=args.platform,
                    start_at=args.start_at or "",
                    interval_minutes=args.interval,
                    jitter_minutes=args.jitter,
                    swap_out_after=not args.no_swap_out,
                    publish_mode="draft" if args.draft else "auto",
                )
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "list":
            pid = _resolve_profile_id(client, args.profile) if args.profile else ""
            tasks = _call_social_calendar(
                lambda: client.list_social_calendar(month=args.month or "", profile_id=pid, status=args.status)
            )
            if args.format == "table":
                print(_format_social_calendar_table(tasks))
            else:
                print(json.dumps(tasks, ensure_ascii=False, indent=2))
            return 0

        if action == "run":
            res = _call_social_calendar(lambda: client.run_social_calendar_task(args.task_id))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "delete":
            res = _call_social_calendar(lambda: client.delete_social_calendar_task(args.task_id))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "pause":
            pid = _resolve_profile_id(client, args.profile) if args.profile else None
            res = _call_social_calendar(lambda: client.emergency_pause_social_calendar(profile_id=pid))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if action == "resume":
            res = _call_social_calendar(lambda: client.resume_paused_social_calendar())
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        raise ValueError(f"Unsupported social subcommand: {action}")


def _scopes_for_mcp_toolset(toolset: str) -> list[str]:
    mode = _normalize_mcp_toolset(toolset, default="safe")
    if mode == "full":
        return ["browser-control", "evaluate", "cookies"]
    if mode == "core":
        return ["browser-control", "evaluate"]
    return ["browser-control"]


def _mint_cli_mcp_tokens(
    targets: list[str] | None,
    *,
    toolset: str,
    base_url: str | None = None,
    token: str | None = None,
) -> dict[str, str]:
    """Mint revocable least-privilege ``msk_`` tokens from the local daemon during CLI install.

    Raises ``BrowserCLIError`` when the daemon is offline or does not return a
    scoped token: callers must never silently write an unscoped MCP config,
    because the MCP server would then fall back to the master ``api.token``.
    """
    agent_ids = resolve_mcp_target_agents(targets=targets)
    if not agent_ids:
        return {}
    scopes = _scopes_for_mcp_toolset(toolset)
    minted: dict[str, str] = {}
    try:
        with MoltskinClient(base_url=base_url, token=token, timeout=3.0) as client:
            for aid in agent_ids:
                res = client._request(
                    "POST",
                    "/auth/tokens",
                    json={"name": f"MCP · {aid}", "scopes": scopes},
                )
                tok = str((res or {}).get("token") or "").strip()
                if not tok.startswith("msk_"):
                    raise BrowserCLIError(
                        "MCP_TOKEN_MINT_FAILED",
                        f"daemon did not return a scoped msk_ token for agent '{aid}'",
                    )
                minted[aid] = tok
    except BrowserCLIError:
        raise
    except Exception as exc:  # noqa: BLE001 - daemon offline or request rejected
        raise BrowserCLIError(
            "MCP_TOKEN_MINT_FAILED",
            "Cannot mint a least-privilege MCP token because the Moltskin daemon is unreachable "
            f"or rejected the request ({exc}). Start Moltskin / run `moltskin serve` and retry; "
            "pass --no-scoped-token only if you explicitly accept an MCP config that falls back "
            "to the master token."
        ) from exc
    return minted


def _cmd_install_skills(args: argparse.Namespace) -> int:
    targets = [t.strip().lower() for t in args.targets.split(",") if t.strip()] if args.targets else None
    with_mcp = bool(getattr(args, "with_mcp", False))
    toolset = str(getattr(args, "toolset", "safe") or "safe")
    tokens_map: dict[str, str] = {}
    if with_mcp and not getattr(args, "no_scoped_token", False):
        # Mint before installing anything so an offline daemon aborts cleanly.
        tokens_map = _mint_cli_mcp_tokens(
            targets, toolset=toolset, base_url=args.base_url, token=args.token
        )
    result = install_skills(targets=targets, install_bin=not args.no_bin)
    if with_mcp:
        result["mcp"] = install_mcp_configs(
            targets=targets,
            toolset=toolset,
            tokens_by_agent=tokens_map,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_install_mcp(args: argparse.Namespace) -> int:
    targets = [t.strip().lower() for t in args.targets.split(",") if t.strip()] if args.targets else None
    toolset = str(getattr(args, "toolset", "safe") or "safe")
    tokens_map = (
        {}
        if getattr(args, "no_scoped_token", False)
        else _mint_cli_mcp_tokens(
            targets, toolset=toolset, base_url=args.base_url, token=args.token
        )
    )
    result = install_mcp_configs(
        targets=targets,
        toolset=toolset,
        auto_start=not getattr(args, "no_auto_start", False),
        tokens_by_agent=tokens_map,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="moltskin-browser",
        description="Code-driven batch browser CLI for Claude Code, Codex, Antigravity, Cursor & Windsurf.",
    )
    parser.add_argument("--base-url", default=None, help="Override Moltskin Core API URL")
    parser.add_argument("--token", default=None, help="Override Moltskin API token (prefer MOLTSKIN_TOKEN env var)")
    parser.add_argument("--agent", default=None, help="Override caller agent badge (antigravity|claude|codex|cursor|windsurf|openclaw|cli)")
    parser.add_argument("--session", default="", help="Session ID to isolate active-tab state across concurrent agents")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Check Moltskin daemon, default browser, kernels and running profiles")
    p_status.set_defaults(func=_cmd_status)

    p_open = sub.add_parser("open", help="Launch or focus the Default Main Browser (optionally opening a URL)")
    p_open.add_argument("url", nargs="?", default="", help="Optional http(s) URL to open in a new tab")
    p_open.add_argument("--background", action="store_true", help="Do not steal foreground focus")
    p_open.set_defaults(func=_cmd_open)

    p_profiles = sub.add_parser("profiles", help="List existing fingerprint profiles in the control panel")
    p_profiles.add_argument("--running", action="store_true", help="Only show currently running profiles")
    p_profiles.add_argument("--group", "-g", default="", help="Filter by group name or group_id (e.g. '跨境品牌店铺')")
    p_profiles.add_argument("--tag", "-t", default="", help="Filter by profile tag")
    p_profiles.set_defaults(func=_cmd_profiles)

    p_help = sub.add_parser("help", help="Print the compact batch helper API reference")
    p_help.add_argument("topic", nargs="?", default="", help="Optional topic (profiles|tabs|inspect|interact|social|util)")
    p_help.set_defaults(func=lambda a: (print(format_api_help(a.topic)), 0)[1])

    p_run = sub.add_parser("run", help="Execute a batch browser script from stdin, -c, or -f")
    p_run.add_argument("--profile", "-p", default="", help="Profile name, ID, or #serial_number (e.g. '#2') to select/launch")
    p_run.add_argument("--create", action="store_true", help="Auto-create --profile if it does not exist (also implied by --proxy/--kernel/--os)")
    p_run.add_argument("--no-create", action="store_true", help="Fail if --profile does not already exist in the control panel")
    p_run.add_argument("--draft-only", action="store_true", help="Hard safety lock: block clicking publish/send/checkout buttons while allowing draft saves")
    p_run.add_argument("--session", default=argparse.SUPPRESS, help="Session ID to isolate active-tab state across concurrent agents")
    p_run.add_argument("--os", dest="os_family", default="auto", choices=("auto", "macos", "windows", "linux"), help="OS fingerprint preset when auto-creating a profile")
    p_run.add_argument("--kernel", default="", help="Chromium kernel version when auto-creating a profile (e.g. 159.0.8154.113)")
    p_run.add_argument("--proxy", default="", help="Proxy URI or pool ID (px_...) when auto-creating a profile")
    p_run.add_argument(
        "--mode",
        default="auto",
        choices=("auto", "fast", "human"),
        help="Input mode: auto (biometric on social/high-risk sites, fast on normal tasks), fast, or human",
    )
    p_run.add_argument("--fast", action="store_true", help="Shorthand for --mode fast (direct CDP input + no inter-action pause)")
    p_run.add_argument("--human", action="store_true", help="Shorthand for --mode human (always use biometric trajectories, typing & pacing)")
    p_run.add_argument("-c", "--code", default=None, help="Inline Python snippet")
    p_run.add_argument("-f", "--file", default="", help="Path to Python script file")
    p_run.set_defaults(func=_cmd_run)

    p_site = sub.add_parser(
        "site",
        help="11-platform structured CLI (youtube|x|tiktok|instagram|linkedin|amazon|reddit|threads|facebook|github|hn|list)",
    )
    p_site.add_argument("platform", help="Platform key/alias (youtube|x|tiktok|ig|linkedin|amazon|reddit|th|fb|github|hn) or 'list'")
    p_site.add_argument("action", nargs="?", default="", help="Platform action (e.g. search|trending|transcript|comments|product|thread|profile|hot|video|jobs|repo|top)")
    p_site.add_argument("query", nargs="*", help="Optional search query, URL, handle, or ASIN")
    p_site.add_argument("--profile", "-p", default="", help="Profile name or ID (auto-selects matching profile if omitted)")
    p_site.add_argument("--limit", "-n", type=int, default=8, help="Max structured items to return (default 8)")
    p_site.add_argument("--format", "-f", choices=("json", "md", "table"), default="json", help="Output format: json (default), md, or table")
    p_site.add_argument("--timeout", type=float, default=10.0, help="Max seconds to wait for results (default 10)")
    p_site.add_argument("--kernel", default="", help="Chromium kernel version when auto-creating a profile")
    p_site.add_argument("--proxy", default="", help="Proxy URL when auto-creating a profile")
    p_site.add_argument(
        "--mode",
        default="auto",
        choices=("auto", "fast", "human"),
        help="Input mode: auto (biometric on social/high-risk sites, fast on normal tasks), fast, or human",
    )
    p_site.add_argument("--fast", action="store_true", help="Shorthand for --mode fast (direct CDP input + no inter-action pause)")
    p_site.add_argument("--human", action="store_true", help="Shorthand for --mode human (always use biometric trajectories, typing & pacing)")
    p_site.set_defaults(func=_cmd_site)

    p_autofill = sub.add_parser("autofill", help="Human-type saved login credentials / 2FA / email or SMS OTP into the active page")
    p_autofill.add_argument("--profile", "-p", required=True, help="Profile name or ID (must be running on the target page)")
    p_autofill.add_argument("--submit", action="store_true", help="Press Enter / submit after filling")
    p_autofill.add_argument("--platform", default="", help="Optional platform key when a profile binds multiple accounts")
    p_autofill.add_argument("--target-id", default="", help="Optional specific tab target_id")
    p_autofill.add_argument("--speed", type=float, default=1.15, help="Typing speed multiplier (default 1.15)")
    p_autofill.add_argument("--email-otp", action="store_true", help="Fetch and fill the latest bound email OTP instead of password login")
    p_autofill.add_argument("--sms-otp", action="store_true", help="Fetch and fill the latest bound SMS OTP instead of password login")
    p_autofill.add_argument("--timeout", type=float, default=12.0, help="Seconds to wait for email/SMS OTP (default 12)")
    p_autofill.set_defaults(func=_cmd_autofill)

    p_totp = sub.add_parser("totp", help="Generate the current 6-digit RFC 6238 2FA TOTP code for a profile")
    p_totp.add_argument("--profile", "-p", required=True, help="Profile name or ID")
    p_totp.add_argument("--platform", default="", help="Optional platform key")
    p_totp.set_defaults(func=_cmd_totp)

    p_paste = sub.add_parser("paste-human", help="Type text character-by-character with biometric cadence (avoids Ctrl+V paste events)")
    p_paste.add_argument("--profile", "-p", required=True, help="Profile name or ID")
    p_paste.add_argument("--text", "-t", default=None, help="Text to type (or use --text-file / stdin)")
    p_paste.add_argument("--text-file", default="", help="Read text to type from a UTF-8 file")
    p_paste.add_argument("--selector", "-s", default="", help="Optional CSS selector to focus before typing")
    p_paste.add_argument("--clear", action="store_true", help="Clear existing field value before typing")
    p_paste.add_argument("--submit", action="store_true", help="Submit after typing")
    p_paste.add_argument("--target-id", default="", help="Optional specific tab target_id")
    p_paste.add_argument("--speed", type=float, default=1.2, help="Typing speed multiplier (default 1.2)")
    p_paste.set_defaults(func=_cmd_paste_human)

    p_warmup = sub.add_parser("warmup", help="Run Cookie Robot warm-up on one or more profiles to build organic browsing history")
    p_warmup.add_argument(
        "--profile",
        "--profiles",
        "-p",
        dest="profiles",
        action="append",
        required=True,
        help="Profile name(s) or ID(s) (repeatable or comma-separated)",
    )
    p_warmup.add_argument("--preset", default="social_global", help="Warm-up preset: social_global, ecommerce_us, tech_creator")
    p_warmup.add_argument("--url", dest="urls", action="append", default=[], help="Custom http(s) URL to visit (repeatable; overrides preset)")
    p_warmup.add_argument("--dwell", type=float, default=2.0, help="Seconds to dwell per URL (default 2.0)")
    p_warmup.add_argument("--scroll-rounds", type=int, default=2, help="Scroll rounds per URL (default 2)")
    p_warmup.set_defaults(func=_cmd_warmup)

    p_broadcast = sub.add_parser("broadcast", help="Synchronize an action across multiple open windows")
    p_broadcast.add_argument("action", choices=("navigate", "paste_same", "paste_unique", "scroll"), help="Synchronized action")
    p_broadcast.add_argument(
        "--profiles",
        "--profile",
        "-p",
        dest="profiles",
        action="append",
        default=[],
        help="Target profile name(s) or ID(s) (repeatable or comma-separated; defaults to all running windows)",
    )
    p_broadcast.add_argument("--url", default="", help="URL for action=navigate")
    p_broadcast.add_argument("--text", "-t", default=None, help="Shared text for action=paste_same")
    p_broadcast.add_argument("--text-file", default="", help="Read shared text from UTF-8 file for action=paste_same")
    p_broadcast.add_argument("--window-text", action="append", default=[], help="Per-window text for action=paste_unique (repeatable)")
    p_broadcast.add_argument("--texts-file", default="", help="JSON array or line-separated file of per-window texts for action=paste_unique")
    p_broadcast.add_argument("--selector", "-s", default="", help="Optional CSS selector to focus before typing/scrolling")
    p_broadcast.add_argument("--delta-y", type=float, default=500.0, help="Vertical scroll delta for action=scroll (default 500)")
    p_broadcast.add_argument("--clear", action="store_true", help="Clear existing field before typing")
    p_broadcast.add_argument("--submit", action="store_true", help="Submit after typing")
    p_broadcast.add_argument("--speed", type=float, default=1.3, help="Typing speed multiplier (default 1.3)")
    p_broadcast.set_defaults(func=_cmd_broadcast)

    p_arrange = sub.add_parser("arrange", help="Tile or cascade open browser windows on screen")
    p_arrange.add_argument("--layout", default="grid", choices=("grid", "horizontal", "cascade"), help="Window layout (default grid)")
    p_arrange.add_argument(
        "--profiles",
        "--profile",
        "-p",
        dest="profiles",
        action="append",
        default=[],
        help="Target profile name(s) or ID(s) (defaults to all running windows)",
    )
    p_arrange.add_argument("--screen-width", type=int, default=1728, help="Available screen width in px (default 1728)")
    p_arrange.add_argument("--screen-height", type=int, default=1040, help="Available screen height in px (default 1040)")
    p_arrange.add_argument("--columns", type=int, default=0, help="Grid column count (0 = auto)")
    p_arrange.set_defaults(func=_cmd_arrange)

    p_social = sub.add_parser("social", help="Social Operations Calendar: stage media, schedule, multi-window fanout, batch, list & run")
    social_sub = p_social.add_subparsers(dest="social_action", required=True)

    p_s_stage = social_sub.add_parser("stage", help="Ingest a local video/image into Moltskin's media vault")
    p_s_stage.add_argument("file_path", help="Local path to .mp4/.mov/.webm/.png/.jpg/.webp/.gif")
    p_s_stage.set_defaults(func=_cmd_social)

    p_s_sched = social_sub.add_parser("schedule", help="Schedule a single social post in the Social Calendar")
    p_s_sched.add_argument("--title", required=True, help="Post title / task summary")
    p_s_sched.add_argument("--body", default=None, help="Post caption / hashtags")
    p_s_sched.add_argument("--body-file", default="", help="Read caption / hashtags from UTF-8 file")
    p_s_sched.add_argument("--media", action="append", default=[], help="Local media path to auto-stage (repeatable)")
    p_s_sched.add_argument("--media-url", action="append", default=[], help="Already-staged /api/v1/social-ops/media/... URL (repeatable)")
    p_s_sched.add_argument("--profile", "-p", default="", help="Target profile name or ID")
    p_s_sched.add_argument("--platform", default="TikTok", help="Platform name (e.g. TikTok, Xiaohongshu, X, Instagram, YouTube, Douyin)")
    p_s_sched.add_argument("--at", default="", help="Scheduled local time YYYY-MM-DDTHH:MM (defaults to now)")
    p_s_sched.add_argument("--target-url", default="", help="Optional custom creator upload URL")
    p_s_sched.add_argument("--jitter", type=int, default=12, help="Random schedule jitter in minutes (default 12)")
    p_s_sched.add_argument("--slice-min", type=int, default=10, help="Time-slice duration in minutes (default 10)")
    p_s_sched.add_argument("--draft", action="store_true", help="Save as draft instead of auto-publishing")
    p_s_sched.add_argument("--no-swap-out", action="store_true", help="Keep window running after execution instead of swapping out")
    p_s_sched.add_argument("--run-now", action="store_true", help="Immediately execute the scheduled post after creating it")
    p_s_sched.set_defaults(func=_cmd_social)

    p_s_fanout = social_sub.add_parser("fanout", help="Fan out one post across multiple windows with staggered timing")
    p_s_fanout.add_argument("--title", required=True, help="Post title / task summary")
    p_s_fanout.add_argument(
        "--profiles",
        "--profile",
        "-p",
        dest="profiles",
        action="append",
        required=True,
        help="Target profile names or IDs (repeatable or comma-separated, max 30)",
    )
    p_s_fanout.add_argument("--body", default=None, help="Post caption / hashtags")
    p_s_fanout.add_argument("--body-file", default="", help="Read caption / hashtags from UTF-8 file")
    p_s_fanout.add_argument("--media", action="append", default=[], help="Local media path to auto-stage (repeatable)")
    p_s_fanout.add_argument("--media-url", action="append", default=[], help="Already-staged media URL (repeatable)")
    p_s_fanout.add_argument("--platform", default="", help="Fallback platform when a profile has no bound social_platform")
    p_s_fanout.add_argument("--at", default="", help="First window start time YYYY-MM-DDTHH:MM (defaults to now)")
    p_s_fanout.add_argument("--target-url", default="", help="Optional custom creator upload URL")
    p_s_fanout.add_argument("--stagger", type=int, default=15, help="Minutes between consecutive windows (default 15)")
    p_s_fanout.add_argument("--jitter", type=int, default=12, help="Random jitter in minutes (default 12)")
    p_s_fanout.add_argument("--no-auto-match", action="store_true", help="Do not auto-match each window's bound social platform")
    p_s_fanout.add_argument("--slice-min", type=int, default=10, help="Time-slice duration in minutes (default 10)")
    p_s_fanout.add_argument("--draft", action="store_true", help="Save as draft instead of auto-publishing")
    p_s_fanout.add_argument("--no-swap-out", action="store_true", help="Keep windows running after execution")
    p_s_fanout.set_defaults(func=_cmd_social)

    p_s_batch = social_sub.add_parser("batch", help="Batch-schedule up to 60 posts from a JSON file or stdin")
    p_s_batch.add_argument("--file", "-f", default="-", help="JSON file path (array or {items:[...]}); '-' reads stdin")
    p_s_batch.add_argument("--profile", "-p", default="", help="Default profile name or ID for items without profile/profile_id")
    p_s_batch.add_argument("--platform", default="TikTok", help="Default platform (default TikTok)")
    p_s_batch.add_argument("--start-at", default="", help="First slot time YYYY-MM-DDTHH:MM")
    p_s_batch.add_argument("--interval", type=int, default=720, help="Minutes between items without scheduled_at (default 720)")
    p_s_batch.add_argument("--jitter", type=int, default=12, help="Random jitter in minutes (default 12)")
    p_s_batch.add_argument("--draft", action="store_true", help="Save as draft instead of auto-publishing")
    p_s_batch.add_argument("--no-swap-out", action="store_true", help="Keep windows running after execution")
    p_s_batch.set_defaults(func=_cmd_social)

    p_s_list = social_sub.add_parser("list", help="List scheduled or completed Social Calendar tasks")
    p_s_list.add_argument("--month", default="", help="Filter by month YYYY-MM")
    p_s_list.add_argument("--profile", "-p", default="", help="Filter by profile name or ID")
    p_s_list.add_argument("--status", default="all", help="Filter by status (all|scheduled|completed|failed|paused|draft)")
    p_s_list.add_argument("--format", "-f", choices=("json", "table"), default="json", help="Output format (default json)")
    p_s_list.set_defaults(func=_cmd_social)

    p_s_run = social_sub.add_parser("run", help="Immediately execute a scheduled Social Calendar task")
    p_s_run.add_argument("task_id", help="Calendar task ID")
    p_s_run.set_defaults(func=_cmd_social)

    p_s_del = social_sub.add_parser("delete", help="Delete a Social Calendar task")
    p_s_del.add_argument("task_id", help="Calendar task ID")
    p_s_del.set_defaults(func=_cmd_social)

    p_s_pause = social_sub.add_parser("pause", help="Emergency-pause all scheduled posts (optionally for one profile)")
    p_s_pause.add_argument("--profile", "-p", default="", help="Optional profile name or ID to pause")
    p_s_pause.set_defaults(func=_cmd_social)

    p_s_resume = social_sub.add_parser("resume", help="Resume emergency-paused Social Calendar tasks")
    p_s_resume.set_defaults(func=_cmd_social)

    p_skill = sub.add_parser("skill", help="Print the live version-matched AI agent usage guide")
    p_skill.set_defaults(func=_cmd_skill)

    p_inst = sub.add_parser("install-skills", help="Install moltskin-browser skill for Claude Code, Codex, Antigravity, Cursor, Windsurf & OpenClaw")
    p_inst.add_argument("--targets", default="", help="Comma-separated subset: claude,codex,antigravity,cursor,windsurf,openclaw")
    p_inst.add_argument("--no-bin", action="store_true", help="Skip installing ~/.local/bin/moltskin-browser wrapper")
    p_inst.add_argument("--with-mcp", action="store_true", help="Also configure Moltskin MCP server for selected agents")
    p_inst.add_argument("--toolset", default="safe", choices=("safe", "core", "full"), help="MCP toolset when --with-mcp is set (default: safe)")
    p_inst.add_argument("--no-scoped-token", action="store_true", help="Skip auto-minting a least-privilege msk_ token (MCP then falls back to the local master token)")
    p_inst.set_defaults(func=_cmd_install_skills)

    p_mcp_inst = sub.add_parser("install-mcp", help="Configure Moltskin MCP server for Antigravity, Codex, Claude Code, Cursor & Windsurf")
    p_mcp_inst.add_argument("--targets", default="", help="Comma-separated subset: claude,codex,antigravity,cursor,windsurf")
    p_mcp_inst.add_argument("--toolset", default="safe", choices=("safe", "core", "full"), help="Expose 'safe' (least-privilege, default), 'core' (~32 tools), or 'full'")
    p_mcp_inst.add_argument("--no-auto-start", action="store_true", help="Do not pass --auto-start to MCP server")
    p_mcp_inst.add_argument("--no-scoped-token", action="store_true", help="Skip auto-minting a least-privilege msk_ token (MCP then falls back to the local master token)")
    p_mcp_inst.set_defaults(func=_cmd_install_mcp)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except httpx.ConnectError as exc:
        print(
            f"ERROR: DAEMON_OFFLINE: Cannot connect to Moltskin daemon ({exc}). Start Moltskin Desktop or run `moltskin serve`.",
            file=sys.stderr,
        )
        return 4
    except httpx.TimeoutException as exc:
        print(f"ERROR: REQUEST_TIMEOUT: {exc}", file=sys.stderr)
        return 3
    except (BrowserCLIError, MoltskinError, ValueError, FileNotFoundError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

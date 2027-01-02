"""Agent confirmation gates, human-readable tool descriptions, and draft/autofill overrides."""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from .. import config, db
from ..agent_memory import _profile_brief, _strip_dir
from ..agent_tools_schema import _MAX_SNAPSHOT_WINDOWS, READ_ONLY_TOOLS, STRICT_SAFE_READ_ONLY_TOOLS
from ..secret_store import encrypt
from .common import (
    _extract_target_profile_ids,
    _hook,
    coerce_bool,
    coerce_float,
    get_active_session_id,
    is_publish_or_irreversible_hint,
    parse_tool_args_object,
)

_AT_REF_RE = re.compile(r"^@e?(\d+)$")
_SCHEDULE_OP_LABELS = {"update": "修改", "run_now": "立即执行", "pause": "暂停", "resume": "恢复", "delete": "删除"}


def _lookup_agent_at_ref_hint(profile_id: str, ref_str: str) -> str:
    """Resolve `@N` ref stored by run_browser_steps into its element selector + label for publish-gate checking."""
    m = _AT_REF_RE.match(str(ref_str or "").strip())
    if not m or not profile_id:
        return ""
    norm = f"@{m.group(1)}"
    safe_pid = re.sub(r"[^A-Za-z0-9_-]", "_", str(profile_id)) or "default"
    active_sid = get_active_session_id()
    safe_sid = re.sub(r"[^A-Za-z0-9_-]", "_", active_sid) if active_sid else ""
    candidates = []
    if safe_sid:
        candidates.append(config.DATA_DIR / "agent-refs" / f"{safe_sid}_{safe_pid}.json")
    candidates.append(config.DATA_DIR / "agent-refs" / f"{safe_pid}.json")
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entry = raw.get(profile_id) if isinstance(raw, dict) else None
        if not isinstance(entry, dict):
            return ""
        tid = str(entry.get("last_target_id") or "")
        targets = entry.get("targets") if isinstance(entry.get("targets"), dict) else {}
        t_obj = targets.get(tid) if tid else None
        refs = t_obj.get("refs") if isinstance(t_obj, dict) else None
        if not isinstance(refs, dict) or norm not in refs:
            for cand in targets.values():
                if isinstance(cand, dict) and isinstance(cand.get("refs"), dict) and norm in cand["refs"]:
                    refs = cand["refs"]
                    break
        item = refs.get(norm) if isinstance(refs, dict) else None
        if isinstance(item, dict):
            return f"{item.get('selector') or ''} {item.get('label') or ''}".strip()[:200]
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _is_enter_submit_key(raw_key: Any) -> bool:
    key = str(raw_key or "").strip().lower()
    if not key:
        return False
    parts = [p.strip() for p in key.split("+") if p.strip()]
    return "enter" in parts or key == "return"


def _is_high_impact_or_publish(tool_name: str, args: dict[str, Any]) -> bool:
    if tool_name in (
        "assign_profile_proxy",
        "stop_profile",
        "upload_file",
        "schedule_calendar_post",
        "create_recurring_schedule",
    ):
        return True
    if tool_name == "manage_calendar_post" and str(args.get("action") or "").strip().lower() in (
        "run_now",
        "delete",
        "retry",
    ):
        return True
    if tool_name == "manage_schedule" and str(args.get("action") or "").strip().lower() != "pause":
        return True
    if tool_name == "autofill_login" and coerce_bool(args.get("submit"), False):
        return True
    if tool_name == "press_key" and (
        coerce_bool(args.get("is_submit"), False) or _is_enter_submit_key(args.get("key") or "Enter")
    ):
        return True
    if tool_name == "click_element":
        if str(args.get("purpose") or "") == "publish_or_submit":
            return True
        sel = str(args.get("selector") or "")
        click_pid = str(args.get("profile_id") or "").strip()
        from ..cdp_common import lookup_snapshot_ref_hint

        hint = lookup_snapshot_ref_hint(sel) or _lookup_agent_at_ref_hint(click_pid, sel)
        if hint and is_publish_or_irreversible_hint(f"{sel} {hint}"):
            return True
        if not hint and is_publish_or_irreversible_hint(sel):
            return True
    if tool_name == "run_browser_steps" and isinstance(args.get("steps"), list):
        batch_pid = str(args.get("profile_id") or "").strip()
        for st in args["steps"]:
            if not isinstance(st, dict):
                continue
            act = str(st.get("action") or "").lower()
            if str(st.get("purpose") or "") == "publish_or_submit":
                return True
            if act == "fill" and coerce_bool(st.get("submit"), False):
                return True
            if act == "press" and _is_enter_submit_key(st.get("key") or "Enter"):
                return True
            if act == "click":
                tgt = str(st.get("target") or st.get("selector") or "")
                from ..cdp_common import lookup_snapshot_ref_hint

                hint = lookup_snapshot_ref_hint(tgt) or _lookup_agent_at_ref_hint(batch_pid, tgt)
                if hint and is_publish_or_irreversible_hint(f"{tgt} {hint}"):
                    return True
                if not hint and tgt and is_publish_or_irreversible_hint(tgt):
                    return True
    if tool_name == "dry_run_flow":
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        if not steps and args.get("schedule_id"):
            with db.session() as conn:
                row = conn.execute("SELECT task_config FROM schedules WHERE id=?", (str(args["schedule_id"]),)).fetchone()
            if row and row["task_config"]:
                try:
                    tcfg = json.loads(row["task_config"])
                    if isinstance(tcfg, dict) and isinstance(tcfg.get("steps"), list):
                        steps = tcfg["steps"]
                except Exception:  # noqa: BLE001
                    pass
        for st in steps:
            if not isinstance(st, dict):
                continue
            st_type = str(st.get("type") or "").strip().lower()
            if st_type == "press" and _is_enter_submit_key(st.get("key") or "Enter"):
                return True
            if st_type == "click":
                hint_str = f"{st.get('selector') or ''} {st.get('text') or ''} {st.get('label') or ''}".strip()
                if hint_str and is_publish_or_irreversible_hint(hint_str):
                    return True
    if tool_name == "batch_dispatch_windows" and isinstance(args.get("tasks"), list):
        from ..cdp_common import lookup_snapshot_ref_hint

        for t in args["tasks"]:
            if not isinstance(t, dict):
                continue
            if str(t.get("purpose") or "") == "publish_or_submit":
                return True
            if coerce_bool(t.get("autofill"), False) or _is_enter_submit_key(t.get("key")):
                return True
            csel = str(t.get("click_selector") or "")
            t_pid = str(t.get("profile_id") or "").strip()
            hint = lookup_snapshot_ref_hint(csel) or _lookup_agent_at_ref_hint(t_pid, csel)
            if hint and is_publish_or_irreversible_hint(f"{csel} {hint}"):
                return True
            if not hint and csel and is_publish_or_irreversible_hint(csel):
                return True
    return False


def _summarize_gate_chip(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name == "click_element":
        sel = str(args.get("selector") or "").strip()
        short_sel = sel[:22] + ("…" if len(sel) > 22 else "")
        if _is_high_impact_or_publish(tool_name, args):
            return f"点击发布 · {short_sel}" if short_sel else "点击发布提交"
        return f"拟人点击 · {short_sel}" if short_sel else "拟人点击元素"
    if tool_name == "type_text_human":
        txt = str(args.get("text") or "").strip()
        return f"拟人输入 ({len(txt)} 字)"
    if tool_name == "navigate_page":
        u = str(args.get("url") or "").strip()
        host = re.sub(r"^https?://", "", u).split("/")[0][:24]
        return f"访问 {host}" if host else "打开网页"
    if tool_name == "launch_profile":
        return "后台启动窗口"
    if tool_name == "batch_launch_profiles":
        return "批量后台启动"
    if tool_name == "batch_dispatch_windows":
        return "多窗口并发编排"
    if tool_name == "press_key":
        return f"按键 · {args.get('key') or 'Enter'}"
    if tool_name == "scroll_page":
        dy = int(coerce_float(args.get("delta_y"), 520.0))
        return f"{'向下' if dy >= 0 else '向上'}滚动 {abs(dy)}px"
    if tool_name == "autofill_login":
        return "拟人填入账密 / 2FA"
    if tool_name == "assign_profile_proxy":
        return "变更窗口代理"
    if tool_name == "stop_profile":
        return "关闭窗口环境"
    if tool_name == "warmup_profile":
        return "Cookie 预热养号"
    if tool_name == "run_browser_steps":
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        return f"网页动作（{len(steps)} 步）" if steps else "执行网页动作"
    if tool_name == "handle_dialog":
        return "处理页面弹窗"
    if tool_name == "upload_file":
        return "上传本地文件"
    if tool_name == "manage_tab":
        return f"标签页 · {args.get('action') or 'list'}"
    if tool_name == "schedule_calendar_post":
        return "写入发帖排期"
    if tool_name == "manage_calendar_post":
        return "调整发帖排期"
    if tool_name == "create_recurring_schedule":
        return "创建定时任务"
    if tool_name == "manage_schedule":
        act_key = str(args.get("action") or "").strip().lower()
        return f"{_SCHEDULE_OP_LABELS.get(act_key, '管理')}定时任务"
    if tool_name == "dry_run_flow":
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        return f"试跑动作流（{len(steps)} 步）" if steps else "试跑网页动作流"
    if tool_name == "read_verification_code":
        return "读取验证码"
    if tool_name == "get_profile_totp":
        return "生成 2FA 动态码"
    return "执行窗口操作"


def describe_tool_call(tool_name: str, args: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None]:
    """Return `(step_title, step_detail, primary_profile_brief)`."""
    pids = _extract_target_profile_ids(tool_name, args)
    prof = _hook("_profile_brief", _profile_brief)(pids[0]) if pids else None
    p_tag = f"#{prof['seq']} {prof['name']}" if prof else (pids[0] if pids else "")

    if tool_name == "list_profiles":
        q = args.get("query") or args.get("platform") or "全部"
        return ("检索浏览器环境列表", f"筛选条件：{q}", None)
    if tool_name == "ask_account_choice":
        return ("请求用户选择目标账号窗口", str(args.get("question") or ""), prof)
    if tool_name == "request_human_takeover":
        return (f"请求人工接管 · {p_tag}" if p_tag else "请求人工接管窗口", str(args.get("reason") or "")[:96], prof)
    if tool_name == "load_skill":
        if args.get("reference"):
            return ("读取技能参考资料", f"{args.get('name')} · {args['reference']}"[:160], None)
        return ("加载技能手册", str(args.get("name") or ""), None)
    if tool_name == "export_data_table":
        rows = args.get("rows") if isinstance(args.get("rows"), list) else []
        return (f"生成数据表 · {args.get('title', '数据导出')}", f"共 {len(rows)} 条 · 支持 Excel / CSV / JSON / MD", None)
    if tool_name == "create_profile":
        return (f"新建独立指纹窗口 · {args.get('name', '新窗口')}", f"模块：{args.get('module') or 'social'}", None)
    if tool_name == "read_window_memory":
        return (f"读取窗口独立记忆 · {p_tag}", "", prof)
    if tool_name == "save_window_memory":
        detail = args.get("persona") or f"{args.get('key', '')}: {args.get('value', '')}"
        return (f"写入窗口独立记忆 · {p_tag}", str(detail)[:72], prof)
    if tool_name == "launch_profile":
        return (f"启动浏览器窗口 · {p_tag}", prof["account_username"] if prof else "", prof)
    if tool_name == "batch_launch_profiles":
        names = []
        for pid in pids[:6]:
            b = _hook("_profile_brief", _profile_brief)(pid)
            names.append(f"#{b['seq']} {b['name']}" if b else pid)
        has_tile = str(args.get("arrange_layout") or "none") in ("grid", "horizontal", "cascade")
        verb = f"批量启动并排列 {len(pids)} 个浏览器窗口" if has_tile else f"批量启动 {len(pids)} 个浏览器窗口"
        return (verb, "、".join(names), prof)
    if tool_name == "batch_dispatch_windows":
        tasks = args.get("tasks") or []
        return (f"多窗口并发编排执行（{len(tasks)} 个窗口）", "并发跳转 / 自动填表 / 逐窗口差异化拟人输入", prof)
    if tool_name == "compare_windows_snapshots":
        return (f"多窗口并发巡检页面状态（{len(pids)} 个窗口）", f"按窗口读取页面和截图，每批最多 {_MAX_SNAPSHOT_WINDOWS} 个窗口", prof)
    if tool_name == "stop_profile":
        return (f"关闭浏览器窗口 · {p_tag}", "", prof)
    if tool_name == "arrange_windows":
        return ("排列桌面浏览器窗口", f"布局：{args.get('layout') or 'grid'}", None)
    if tool_name == "navigate_page":
        return (f"打开网页 · {p_tag}", str(args.get("url") or ""), prof)
    if tool_name == "snapshot_page":
        return (f"无痕读取页面结构 · {p_tag}", "Page.createIsolatedWorld", prof)
    if tool_name == "screenshot_page":
        return (f"捕获窗口实时画面 · {p_tag}", "", prof)
    if tool_name == "wait_for_page":
        cond = args.get("selector") or args.get("text") or "页面就绪"
        return (f"等待页面元素 · {p_tag}", str(cond), prof)
    if tool_name == "autofill_login":
        return (f"拟人填入托管账密/2FA · {p_tag}", prof["account_username"] if prof else "", prof)
    if tool_name == "get_profile_totp":
        return (f"生成 6 位 2FA 动态码 · {p_tag}", "", prof)
    if tool_name == "type_text_human":
        preview = str(args.get("text") or "")
        short = preview[:48] + ("…" if len(preview) > 48 else "")
        return (f"仿真真人逐字输入 · {p_tag}", f"「{short}」", prof)
    if tool_name == "click_element":
        is_pub = _is_high_impact_or_publish(tool_name, args)
        prefix = "点击发布/提交按钮" if is_pub else "拟人轨迹点击元素"
        return (f"{prefix} · {p_tag}", str(args.get("selector") or ""), prof)
    if tool_name == "scroll_page":
        dy = coerce_float(args.get("delta_y"), 520.0)
        return (f"惯性滚轮浏览页面 · {p_tag}", f"{'向下' if dy >= 0 else '向上'} {abs(int(dy))}px", prof)
    if tool_name == "press_key":
        return (f"按下键盘按键 · {p_tag}", str(args.get("key") or ""), prof)
    if tool_name == "assign_profile_proxy":
        return (f"修改窗口代理设置 · {p_tag}", str(args.get("mode") or ""), prof)
    if tool_name == "warmup_profile":
        return (f"运行 Cookie Robot 养号 · {p_tag}", str(args.get("preset") or "social_global"), prof)
    if tool_name == "list_calendar_posts":
        return ("查询定时发帖日历", str(args.get("month") or "全部月份"), prof)
    if tool_name == "schedule_calendar_post":
        title = str(args.get("title") or "定时发帖")[:42]
        at_str = str(args.get("scheduled_at") or "").replace("T", " ")[:16]
        cnt = len(pids)
        target_lbl = f"{cnt} 个窗口错峰" if cnt > 1 else (p_tag or "未指定窗口")
        return (f"写入定时发帖日历 · {title}", f"{target_lbl}{f' · {at_str}' if at_str else ''}", prof)
    if tool_name == "manage_calendar_post":
        return (f"管理发帖排期 · {args.get('action', '')}", str(args.get("task_id") or ""), prof)
    if tool_name == "read_verification_code":
        return (f"读取验证码 · {p_tag}", f"渠道：{args.get('channel') or 'auto'}", prof)
    if tool_name == "check_proxy_purity":
        return ("检测代理 IP 类型与纯净度", p_tag or str(args.get("proxy_id") or "系统网络"), prof)
    if tool_name == "ai_window_manage":
        return (f"AI 防封窗口 · {args.get('action', '')}", str(args.get("platform") or p_tag or "all"), prof)
    if tool_name == "create_recurring_schedule":
        when = next((args[k] for k in ("run_at", "run_times", "time_of_day", "interval_minutes") if args.get(k)), "")
        when = "、".join(map(str, when)) if isinstance(when, list) else str(when).replace("T", " ")
        return (f"创建定时任务 · {args.get('name', '')}", f"{args.get('action', '')} · {args.get('mode') or ('once' if args.get('run_at') else 'daily')} {when}".strip(), prof)
    if tool_name == "list_schedules":
        return ("查询定时任务", "", prof)
    if tool_name == "read_activity_logs":
        parts = [
            f"动作：{args['action']}" if args.get("action") else "",
            f"目标：{args['target_id']}" if args.get("target_id") else "",
            f"关键词：{args['keyword']}" if args.get("keyword") else "",
            "仅失败" if coerce_bool(args.get("only_errors"), False) else "",
        ]
        detail = " · ".join(p for p in parts if p) or "最近操作记录（自动脱敏）"
        return ("读取操作日志", detail, prof)
    if tool_name == "manage_schedule":
        sid = str(args.get("schedule_id") or "")
        act_key = str(args.get("action") or "").strip().lower()
        with db.session() as conn:
            row = conn.execute("SELECT name FROM schedules WHERE id=?", (sid,)).fetchone()
        return (f"{_SCHEDULE_OP_LABELS.get(act_key, '管理')}定时任务", row["name"] if row else sid, prof)
    if tool_name == "dry_run_flow":
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        sid = str(args.get("schedule_id") or "").strip()
        detail = f"共 {len(steps)} 步" if steps else (f"动作流 {sid}" if sid else "单窗试跑")
        return (f"试跑网页动作流 · {p_tag}", detail, prof)
    if tool_name == "handle_dialog":
        return (f"处理页面弹窗 · {p_tag}", "确认" if coerce_bool(args.get("accept"), True) else "取消", prof)
    if tool_name == "upload_file":
        files = args.get("file_paths") or args.get("files") or []
        cnt = len(files) if isinstance(files, list) else (1 if files else 0)
        return (f"向网页上传文件 · {p_tag}", f"共 {cnt} 个文件", prof)
    if tool_name == "manage_tab":
        return (f"标签页管理 ({args.get('action', 'list')}) · {p_tag}", str(args.get("url") or args.get("target_id") or ""), prof)
    if tool_name == "run_browser_steps":
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        _act_names = {
            "open_or_reuse_tab": "打开/复用标签",
            "snapshot_text": "读取快照",
            "goto": "跳转",
            "navigate": "跳转",
            "click": "点击",
            "fill": "输入",
            "select_option": "选择下拉项",
            "hover": "悬停",
            "drag": "拖拽",
            "type": "输入",
            "press": "按键",
            "sleep": "等待",
            "wait_for": "等待条件",
            "wait": "等待",
            "scroll": "滚动",
            "handle_dialog": "处理弹窗",
            "go_back": "后退",
            "go_forward": "前进",
            "reload": "刷新",
            "use_tab": "切换标签",
        }
        acts = " → ".join(
            _act_names.get(str(s.get("action") or "").lower(), str(s.get("action") or ""))
            for s in steps[:4]
            if isinstance(s, dict) and s.get("action")
        )
        suffix = f" 等 {len(steps)} 步" if len(steps) > 4 else (f"（{len(steps)} 步）" if steps else "")
        return (f"执行网页动作 · {p_tag}", f"{acts}{suffix}", prof)
    if tool_name.startswith("mcp__"):
        from .. import agent_mcp

        parts = agent_mcp.resolve_tool_target(tool_name)
        if parts is not None:
            srv, remote_tool = parts
            return (f"外部 MCP · {srv} / {remote_tool}", json.dumps(args, ensure_ascii=False)[:80], prof)
    return (tool_name, json.dumps(args, ensure_ascii=False)[:80], prof)


_CONFIRM_ARGS_MAX_CHARS = 8192


def _format_confirm_args(args: dict[str, Any], *, max_chars: int = _CONFIRM_ARGS_MAX_CHARS) -> tuple[str, bool, int]:
    """Serialize tool call arguments for full human review on confirmation cards."""
    if not isinstance(args, dict) or not args:
        return "", False, 0
    full = json.dumps(args, ensure_ascii=False, indent=2)
    total = len(full)
    if total <= max_chars:
        return full, False, total
    return full[:max_chars], True, total


def _describe_tool_call_extra_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Return full formatted argument preview fields for external MCP and generic tools."""
    if not isinstance(args, dict) or not args:
        return {}
    if not (tool_name.startswith("mcp__") or tool_name not in _CURATED_DESCRIBE_TOOLS):
        return {}
    args_json, truncated, total = _format_confirm_args(args)
    if not args_json:
        return {}
    return {
        "args_json": args_json,
        "args_truncated": truncated,
        "args_total_chars": total,
    }


_CURATED_DESCRIBE_TOOLS = frozenset(
    {
        "list_profiles",
        "create_profile",
        "launch_profile",
        "batch_launch_profiles",
        "batch_dispatch_windows",
        "stop_profile",
        "arrange_windows",
        "navigate_page",
        "snapshot_page",
        "screenshot_page",
        "wait_for_page",
        "autofill_login",
        "get_profile_totp",
        "type_text_human",
        "click_element",
        "scroll_page",
        "press_key",
        "assign_profile_proxy",
        "warmup_profile",
        "list_calendar_posts",
        "schedule_calendar_post",
        "manage_calendar_post",
        "read_verification_code",
        "check_proxy_purity",
        "ai_window_manage",
        "create_recurring_schedule",
        "list_schedules",
        "manage_schedule",
        "dry_run_flow",
        "read_activity_logs",
        "handle_dialog",
        "upload_file",
        "manage_tab",
        "run_browser_steps",
    }
)


_CREDENTIAL_TOOLS = frozenset({"autofill_login", "get_profile_totp", "read_verification_code"})


def is_safe_mode_permitted_tool(tool_name: str, args: dict[str, Any]) -> bool:
    if tool_name in STRICT_SAFE_READ_ONLY_TOOLS:
        return True
    if tool_name == "manage_tab" and str(args.get("action") or "list").strip().lower() == "list":
        return True
    return False


def _needs_confirmation(
    mode: str,
    tool_name: str,
    args: dict[str, Any],
    approved_profiles_in_turn: set[str],
) -> str | None:
    """Return `'picker'`, `'takeover'`, `'publish'`, or `'account'` if interactive confirmation is required."""
    if mode == "safe":
        # Non-interactive scheduled read-only mode rejects write tools directly in _exec_member.
        return None
    if tool_name == "ask_account_choice":
        return "picker"
    if tool_name == "request_human_takeover":
        return "takeover"
    if tool_name == "manage_tab" and str(args.get("action") or "list").lower() == "list":
        return None
    if tool_name in READ_ONLY_TOOLS or mode == "auto":
        return None
    high_impact = _is_high_impact_or_publish(tool_name, args)
    if high_impact:
        return "publish"
    # Credential & 2FA tools require explicit human approval for the target profile
    # unless the user explicitly selected full `auto` mode or already approved this profile in-turn.
    if tool_name in _CREDENTIAL_TOOLS:
        pids = _extract_target_profile_ids(tool_name, args)
        if pids and all(pid in approved_profiles_in_turn for pid in pids):
            return None
        return "account"
    # External MCP tools can perform arbitrary remote/local side effects; require human
    # confirmation in both `confirm_account` and `confirm_publish` modes (only `auto` bypasses).
    if tool_name.startswith("mcp__"):
        return "account"
    if mode == "confirm_publish":
        return None
    pids = _extract_target_profile_ids(tool_name, args)
    if pids and all(pid in approved_profiles_in_turn for pid in pids):
        return None
    return "account"


def _extract_editable_drafts(remaining_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract editable draft text fields from pending `type_text_human` or `batch_dispatch_windows` calls."""
    drafts: list[dict[str, Any]] = []
    for tc in remaining_calls:
        call_id = str(tc.get("id") or "")
        fn = tc.get("function") or {}
        t_name = str(fn.get("name") or "")
        args, parse_err = parse_tool_args_object(fn.get("arguments") or "{}")
        if parse_err:
            continue
        if t_name == "type_text_human" and str(args.get("text") or "").strip():
            prof = _strip_dir(_hook("_profile_brief", _profile_brief)(str(args.get("profile_id") or "")))
            drafts.append(
                {
                    "key": call_id,
                    "profile": prof,
                    "text": str(args.get("text") or ""),
                }
            )
        elif t_name == "run_browser_steps" and isinstance(args.get("steps"), list):
            prof = _strip_dir(_hook("_profile_brief", _profile_brief)(str(args.get("profile_id") or "")))
            for s_idx, step in enumerate(args["steps"]):
                if not isinstance(step, dict) or str(step.get("action") or "").lower() != "fill":
                    continue
                val = str(step.get("value") if step.get("value") is not None else step.get("text") or "")
                if val.strip():
                    drafts.append({"key": f"{call_id}:step:{s_idx}", "profile": prof, "text": val})
        elif t_name == "batch_dispatch_windows" and isinstance(args.get("tasks"), list):
            for t_idx, task in enumerate(args["tasks"]):
                if isinstance(task, dict) and str(task.get("text") or "").strip():
                    prof = _strip_dir(_hook("_profile_brief", _profile_brief)(str(task.get("profile_id") or "")))
                    drafts.append(
                        {
                            "key": f"{call_id}:{t_idx}",
                            "profile": prof,
                            "text": str(task.get("text") or ""),
                        }
                    )
    return drafts


def _apply_draft_overrides(remaining_calls: list[dict[str, Any]], overrides: dict[str, str]) -> None:
    if not overrides:
        return
    for tc in remaining_calls:
        call_id = str(tc.get("id") or "")
        fn = tc.get("function") or {}
        t_name = str(fn.get("name") or "")
        args, parse_err = parse_tool_args_object(fn.get("arguments") or "{}")
        if parse_err:
            continue
        changed = False
        if t_name == "type_text_human" and call_id in overrides:
            args["text"] = str(overrides[call_id])
            changed = True
        elif t_name == "run_browser_steps" and isinstance(args.get("steps"), list):
            for s_idx, step in enumerate(args["steps"]):
                key = f"{call_id}:step:{s_idx}"
                if isinstance(step, dict) and key in overrides:
                    if "value" in step or "text" not in step:
                        step["value"] = str(overrides[key])
                    else:
                        step["text"] = str(overrides[key])
                    changed = True
        elif t_name == "batch_dispatch_windows" and isinstance(args.get("tasks"), list):
            for t_idx, task in enumerate(args["tasks"]):
                key = f"{call_id}:{t_idx}"
                if isinstance(task, dict) and key in overrides:
                    task["text"] = str(overrides[key])
                    changed = True
        if changed:
            fn["arguments"] = json.dumps(args, ensure_ascii=False)


_EPHEMERAL_AUTOFILL_LOCK = threading.Lock()
_EPHEMERAL_AUTOFILL_TTL_SECONDS = 300.0
# Keyed by (session_id, call_id) or (session_id, profile_id) -> (expires_at, creds)
_EPHEMERAL_AUTOFILL: dict[Any, Any] = {}


def _prune_ephemeral_autofill_locked(now_ts: float | None = None) -> None:
    now_v = time.monotonic() if now_ts is None else now_ts
    stale = [
        k for k, v in _EPHEMERAL_AUTOFILL.items()
        if isinstance(v, tuple) and len(v) == 2 and float(v[0]) <= now_v
    ]
    for k in stale:
        _EPHEMERAL_AUTOFILL.pop(k, None)


def pop_ephemeral_autofill(profile_id: str, *, session_id: str = "", call_id: str = "") -> dict[str, str] | None:
    """Pop session/call-scoped ephemeral autofill credentials (falls back to legacy profile_id key)."""
    now_v = time.monotonic()
    with _EPHEMERAL_AUTOFILL_LOCK:
        _prune_ephemeral_autofill_locked(now_v)
        keys_to_try: list[Any] = []
        if session_id and call_id:
            keys_to_try.append((session_id, f"call:{call_id}"))
        if session_id and profile_id:
            keys_to_try.append((session_id, f"profile:{profile_id}"))
        if profile_id:
            keys_to_try.append(profile_id)
        for k in keys_to_try:
            if k in _EPHEMERAL_AUTOFILL:
                val = _EPHEMERAL_AUTOFILL.pop(k)
                if isinstance(val, tuple) and len(val) == 2:
                    return val[1] if float(val[0]) > now_v else None
                return val if isinstance(val, dict) else None
    return None


def clear_ephemeral_autofill(session_id: str) -> None:
    """Drop all ephemeral autofill credentials owned by *session_id*."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _EPHEMERAL_AUTOFILL_LOCK:
        _prune_ephemeral_autofill_locked()
        for k in [key for key in _EPHEMERAL_AUTOFILL if isinstance(key, tuple) and len(key) == 2 and key[0] == sid]:
            _EPHEMERAL_AUTOFILL.pop(k, None)


def _apply_autofill_overrides(
    remaining_calls: list[dict[str, Any]],
    autofill_overrides: dict[str, dict[str, Any]],
    *,
    session_id: str = "",
) -> None:
    """Apply human-supplied local credentials & submit flags from the approval card (never exposed to LLM)."""
    if not autofill_overrides:
        return
    ephemeral_by_pid: dict[str, dict[str, str]] = {}
    for raw_pid, ov in autofill_overrides.items():
        pid = str(raw_pid or "").strip()
        if not pid or not isinstance(ov, dict):
            continue
        has_user_key = "username" in ov
        username = str(ov.get("username") or "").strip()
        password = str(ov.get("password") or "")
        save_to_profile = coerce_bool(ov.get("save"), True)
        if save_to_profile and (has_user_key or password):
            with db.session() as conn:
                row = conn.execute("SELECT id FROM profiles WHERE id=?", (pid,)).fetchone()
                if row:
                    if has_user_key and username:
                        conn.execute(
                            "UPDATE profiles SET account_username=?, updated_at=? WHERE id=?",
                            (username, db.now(), pid),
                        )
                    if password:
                        conn.execute(
                            "UPDATE profiles SET account_password=?, updated_at=? WHERE id=?",
                            (encrypt(password), db.now(), pid),
                        )
        elif not save_to_profile and (username or password):
            ephemeral_by_pid[pid] = {"username": username, "password": password}

    expires_at = time.monotonic() + _EPHEMERAL_AUTOFILL_TTL_SECONDS
    matched_pids: set[str] = set()
    for tc in remaining_calls:
        fn = tc.get("function") or {}
        t_name = str(fn.get("name") or "")
        cid = str(tc.get("id") or "").strip()
        args, parse_err = parse_tool_args_object(fn.get("arguments") or "{}")
        if parse_err:
            continue
        changed = False
        if t_name == "autofill_login":
            pid = str(args.get("profile_id") or "").strip()
            if pid in ephemeral_by_pid:
                matched_pids.add(pid)
                with _EPHEMERAL_AUTOFILL_LOCK:
                    _prune_ephemeral_autofill_locked()
                    key = (session_id, f"call:{cid}") if (session_id and cid) else (
                        (session_id, f"profile:{pid}") if session_id else pid
                    )
                    _EPHEMERAL_AUTOFILL[key] = (expires_at, dict(ephemeral_by_pid[pid]))
            ov = autofill_overrides.get(pid)
            if isinstance(ov, dict) and "submit" in ov:
                args["submit"] = coerce_bool(ov["submit"], False)
                changed = True
        if changed:
            fn["arguments"] = json.dumps(args, ensure_ascii=False)

    # Store any unmatched ephemeral overrides by (session_id, profile_id) or legacy pid
    for pid, creds in ephemeral_by_pid.items():
        if pid not in matched_pids:
            with _EPHEMERAL_AUTOFILL_LOCK:
                _prune_ephemeral_autofill_locked()
                key = (session_id, f"profile:{pid}") if session_id else pid
                _EPHEMERAL_AUTOFILL[key] = (expires_at, dict(creds))


def _filter_calls_by_selected_profiles(
    remaining_calls: list[dict[str, Any]],
    allowed_pids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter queued tool calls when a user unchecks specific windows in a multi-window approval card."""
    kept: list[dict[str, Any]] = []
    skipped_msgs: list[dict[str, Any]] = []
    for tc in remaining_calls:
        fn = tc.get("function") or {}
        t_name = str(fn.get("name") or "")
        args, parse_err = parse_tool_args_object(fn.get("arguments") or "{}")
        if parse_err:
            skipped_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(
                        {"approved": False, "skipped": True, "error": parse_err},
                        ensure_ascii=False,
                    ),
                }
            )
            continue
        pids = _extract_target_profile_ids(t_name, args)
        if not pids:
            kept.append(tc)
            continue
        if t_name == "batch_dispatch_windows" and isinstance(args.get("tasks"), list):
            filtered_tasks = [
                t for t in args["tasks"]
                if isinstance(t, dict) and str(t.get("profile_id") or "").strip() in allowed_pids
            ]
            if filtered_tasks:
                args["tasks"] = filtered_tasks
                fn["arguments"] = json.dumps(args, ensure_ascii=False)
                kept.append(tc)
                continue
        elif t_name == "batch_launch_profiles" and isinstance(args.get("profile_ids"), list):
            filtered_ids = [str(x) for x in args["profile_ids"] if str(x).strip() in allowed_pids]
            if filtered_ids:
                args["profile_ids"] = filtered_ids
                fn["arguments"] = json.dumps(args, ensure_ascii=False)
                kept.append(tc)
                continue
        elif all(pid in allowed_pids for pid in pids):
            kept.append(tc)
            continue

        skipped_msgs.append(
            {
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": json.dumps(
                    {"approved": False, "skipped": True, "message": "用户在审批卡中取消勾选了该窗口，已跳过执行"},
                    ensure_ascii=False,
                ),
            }
        )
    return kept, skipped_msgs

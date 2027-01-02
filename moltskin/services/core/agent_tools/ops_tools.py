"""Operational Agent tools: social calendar, OTP verification, proxy purity, AI web windows & schedules."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .. import db, flow_engine, proxy_checker, scheduler
from ..agent_providers import AgentError
from .common import _is_cloud_llm_active, coerce_bool, coerce_int, resolve_profile_ref

def _tool_list_calendar_posts(args: dict[str, Any]) -> dict[str, Any]:
    from .. import social_ops

    tasks = social_ops.list_calendar_tasks(
        domain="social",
        month=str(args.get("month") or "").strip() or None,
        profile_id=str(args.get("profile_id") or "").strip() or None,
        status=str(args.get("status") or "").strip() or None,
    )
    post_tasks = [t for t in tasks if t.get("task_type") == "post"]
    compact = [
        {
            "id": t["id"],
            "title": t["title"],
            "platform": t["platform"],
            "profile_id": t.get("profile_id"),
            "profile_name": t.get("profile_name") or "",
            "scheduled_at": t["scheduled_at"],
            "status": t["status"],
            "publish_mode": t.get("publish_mode") or "auto",
            "media_count": len(t.get("media_urls") or []),
        }
        for t in post_tasks[:40]
    ]
    return {
        "result": {"count": len(post_tasks), "tasks": compact},
        "summary": f"当前查询到 {len(post_tasks)} 条定时发帖排期",
        "preview_image": None,
        "card": None,
    }



def _tool_schedule_calendar_post(args: dict[str, Any]) -> dict[str, Any]:
    from .. import social_ops

    raw_pids = args.get("profile_ids")
    pids_list: list[str] = []
    if isinstance(raw_pids, list):
        for x in raw_pids:
            s = str(x or "").strip()
            if s and s not in pids_list:
                pids_list.append(s)
    single_pid = str(args.get("profile_id") or "").strip()
    if single_pid and single_pid not in pids_list:
        pids_list.insert(0, single_pid)

    base_payload: dict[str, Any] = {
        "domain": "social",
        "task_type": "post",
        "title": str(args.get("title") or "").strip(),
        "content_body": str(args.get("content_body") or ""),
        "platform": str(args.get("platform") or "").strip(),
        "scheduled_at": str(args.get("scheduled_at") or "").strip(),
        "publish_mode": str(args.get("publish_mode") or "auto").strip(),
        "jitter_minutes": coerce_int(args.get("jitter_minutes"), 10, min_val=0, max_val=180),
        "swap_out_after": coerce_bool(args.get("swap_out_after"), True),
    }
    if isinstance(args.get("media_urls"), list):
        base_payload["media_urls"] = [str(u).strip() for u in args["media_urls"] if str(u).strip()]

    try:
        if len(pids_list) > 1:
            fan_res = social_ops.fanout_calendar_tasks(
                {
                    **base_payload,
                    "profile_ids": pids_list,
                    "stagger_minutes": coerce_int(args.get("stagger_minutes"), 15, min_val=0, max_val=1440),
                    "auto_match_platform": not bool(base_payload["platform"]),
                }
            )
            created = fan_res["tasks"]
            summary = f"已一稿多发排入定时发帖日历（{fan_res['created_count']} 个窗口错峰）"
            if fan_res.get("skipped_count"):
                summary += f"，跳过 {fan_res['skipped_count']} 个受限窗口"
            result_obj = {
                "created_count": fan_res["created_count"],
                "skipped_count": fan_res.get("skipped_count", 0),
                "calendar_updated": True,
                "tasks": [
                    {
                        "id": t["id"],
                        "profile_name": t.get("profile_name") or "",
                        "platform": t["platform"],
                        "scheduled_at": t["scheduled_at"],
                        "title": t["title"],
                        "media_count": len(t.get("media_urls") or []),
                    }
                    for t in created
                ],
            }
        else:
            if pids_list:
                base_payload["profile_id"] = pids_list[0]
            t = social_ops.create_calendar_task(base_payload)
            summary = f"已排入定时发帖日历：{t['platform']} · {t['title']}（{str(t['scheduled_at']).replace('T', ' ')[:16]}）"
            result_obj = {
                "created_count": 1,
                "calendar_updated": True,
                "task": {
                    "id": t["id"],
                    "profile_name": t.get("profile_name") or "",
                    "platform": t["platform"],
                    "scheduled_at": t["scheduled_at"],
                    "title": t["title"],
                    "media_count": len(t.get("media_urls") or []),
                },
            }
    except ValueError as exc:
        raise AgentError(str(exc)) from exc

    return {
        "result": result_obj,
        "summary": summary,
        "preview_image": None,
        "card": None,
    }



def _tool_manage_calendar_post(args: dict[str, Any]) -> dict[str, Any]:
    from .. import social_ops

    act = str(args.get("action") or "").strip().lower()
    tid = str(args.get("task_id") or "").strip()
    try:
        if act == "emergency_pause":
            res = social_ops.emergency_pause_scheduled_tasks(domain="social")
            return {"result": {**res, "calendar_updated": True}, "summary": f"已紧急暂停 {res['paused_count']} 条待发排期", "preview_image": None, "card": None}
        if act == "resume_paused":
            res = social_ops.resume_paused_tasks(domain="social")
            return {"result": {**res, "calendar_updated": True}, "summary": f"已恢复 {res['resumed_count']} 条暂停排期", "preview_image": None, "card": None}
        if not tid:
            raise AgentError("该操作需要提供 task_id（可先调用 list_calendar_posts 查询）")
        if act == "delete":
            ok = social_ops.delete_calendar_task(tid)
            return {"result": {"deleted": ok, "task_id": tid, "calendar_updated": True}, "summary": "已删除该条发帖排期" if ok else "排期不存在", "preview_image": None, "card": None}
        if act == "run_now":
            res = social_ops.execute_calendar_task(tid)
            return {"result": {**res, "calendar_updated": True}, "summary": str(res.get("summary") or "排期执行完成"), "preview_image": None, "card": None}
        if act == "update":
            patch = {k: args[k] for k in ("scheduled_at", "title", "content_body", "publish_mode", "status") if k in args and args[k] is not None}
            row = social_ops.update_calendar_task(tid, patch)
            return {"result": {"task": row, "calendar_updated": True}, "summary": f"已更新排期：{row['title']}（{str(row['scheduled_at']).replace('T', ' ')[:16]}）", "preview_image": None, "card": None}
        raise AgentError(f"不支持的排期操作：{act}")
    except (KeyError, ValueError) as exc:
        raise AgentError(str(exc)) from exc



def _sanitize_otp_result_for_llm(res: dict[str, Any], channel_label: str) -> tuple[dict[str, Any], str]:
    if not _is_cloud_llm_active():
        code = res.get("code") or ""
        msg = f"已从绑定{channel_label}读取验证码：{code}" if code else str(res.get("message") or f"未在绑定{channel_label}中找到最新验证码")
        return res, msg
    filled = bool(res.get("filled"))
    has_code = bool(res.get("code"))
    safe_res = {
        "found": has_code,
        "filled": filled,
        "channel": channel_label,
        "otp_redacted_for_cloud_llm": True,
    }
    if filled:
        msg = f"已从绑定{channel_label}获取验证码并直接填入页面（已脱敏，未向云端模型回传明文）"
    elif has_code:
        msg = f"已从绑定{channel_label}检测到验证码，但未自动填入页面（云端模型模式下已拦截明文回传）"
    else:
        msg = str(res.get("message") or f"未在绑定{channel_label}中找到最新验证码")
    return safe_res, msg


def _tool_read_verification_code(args: dict[str, Any]) -> dict[str, Any]:
    from .. import email_oauth, email_otp, sms_otp

    pid = str(args.get("profile_id") or "").strip()
    if not pid:
        raise AgentError("请提供目标窗口 profile_id")
    channel = str(args.get("channel") or "auto").strip().lower()
    auto_fill = coerce_bool(args.get("auto_fill"), True)
    if not auto_fill and _is_cloud_llm_active():
        raise AgentError(
            "安全拦截：当前连接的是云端 LLM 接口，已禁止在不自动填表时向模型返回明文验证码。请使用 auto_fill=True 在本地直接填入页面。"
        )
    with db.session() as conn:
        prof_row = conn.execute(
            "SELECT id, name, email_profile_id, email_oauth_enc, sms_phone FROM profiles WHERE id=?",
            (pid,),
        ).fetchone()
    if prof_row is None:
        raise AgentError("目标浏览器窗口不存在")

    tried: list[str] = []
    has_email = bool(prof_row["email_profile_id"] or prof_row["email_oauth_enc"])
    if channel == "email" or (channel == "auto" and has_email):
        tried.append("email")
        try:
            res = email_otp.autofill_email_otp_for_profile(pid, timeout_sec=8.0, fill_if_possible=auto_fill)
        except (ValueError, LookupError, email_oauth.EmailOAuthError) as exc:
            if channel == "email" or not prof_row["sms_phone"]:
                raise AgentError(str(exc)) from exc
        else:
            if res.get("code") or channel == "email":
                safe_res, msg = _sanitize_otp_result_for_llm(res, "邮箱")
                return {"result": safe_res, "summary": msg, "preview_image": None, "card": None}
    if channel == "sms" or (channel == "auto" and prof_row["sms_phone"]):
        tried.append("sms")
        res = sms_otp.autofill_sms_otp_for_profile(pid, wait_sec=8.0, fill_target=auto_fill)
        safe_res, msg = _sanitize_otp_result_for_llm(res, "手机号")
        return {"result": safe_res, "summary": msg, "preview_image": None, "card": None}
    raise AgentError(f"窗口「{prof_row['name']}」尚未绑定接码邮箱窗口或自有短信手机号（已检查：{', '.join(tried) or '无'}）")



def _tool_check_proxy_purity(args: dict[str, Any]) -> dict[str, Any]:
    target = str(args.get("target") or "").strip().lower()
    proxy_id = str(args.get("proxy_id") or "").strip()
    profile_id = str(args.get("profile_id") or "").strip()
    channel = str(args.get("channel") or "").strip().lower() or None
    if not proxy_id and profile_id:
        with db.session() as conn:
            row = conn.execute("SELECT proxy_id FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if row and row["proxy_id"]:
            proxy_id = str(row["proxy_id"])

    if target == "direct" or not proxy_id:
        res = (
            proxy_checker.check_direct_ip(channel=channel, force_refresh=True)
            if channel
            else proxy_checker.check_direct_ip(force_refresh=True)
        )
        lbl = res.get("ip_type_label") or "未知"
        sc = res.get("purity_score")
        usage = res.get("usage_label") or ""
        g_lbl = res.get("google_label") or ""
        summary = (
            f"系统网络出口 {res.get('exit_ip') or '—'}（{res.get('country') or '—'}）· {lbl}"
            + (f" · {sc}分（{usage}）" if sc is not None else "")
            + (f" · {g_lbl}" if g_lbl else "")
        )
        return {"result": res, "summary": summary, "preview_image": None, "card": None}

    with db.session() as conn:
        px = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
    if px is None:
        raise AgentError("指定的代理节点不存在")
    res = (
        proxy_checker.check_and_save(dict(px), channel=channel)
        if channel
        else proxy_checker.check_and_save(dict(px))
    )
    lbl = res.get("ip_type_label") or "未知"
    sc = res.get("purity_score")
    usage = res.get("usage_label") or ""
    g_lbl = res.get("google_label") or ""
    summary = (
        f"代理「{px['name']}」出口 {res.get('exit_ip') or '—'}（{res.get('country') or '—'}）· {lbl}"
        + (f" · {sc}分（{usage}）" if sc is not None else "")
        + (f" · {g_lbl}" if g_lbl else "")
    )
    return {"result": res, "summary": summary, "preview_image": None, "card": None}



def _tool_ai_window_manage(args: dict[str, Any]) -> dict[str, Any]:
    from .. import ai_web_ops

    act = str(args.get("action") or "").strip().lower()
    plat = str(args.get("platform") or "claude").strip().lower()
    try:
        if act == "create":
            created = ai_web_ops.create_stable_window(
                {
                    "platform": "claude" if plat == "all" else plat,
                    "name": str(args.get("name") or "").strip(),
                    "fp_mode": str(args.get("fp_mode") or "pure_native").strip(),
                }
            )
            return {"result": created, "summary": f"已新建 AI 防封稳定窗口：{created.get('name', '')}（{created.get('platform', plat)}）", "preview_image": None, "card": None}
        if act == "audit":
            pid = str(args.get("profile_id") or "").strip()
            if not pid:
                raise AgentError("audit 操作需要提供 profile_id")
            rep = ai_web_ops.check_ai_window(pid)
            return {"result": rep, "summary": f"体检完成：综合 {rep.get('total_score', 0)}分（IP {rep.get('ip_score', 0)} / 指纹 {rep.get('fp_score', 0)}）", "preview_image": None, "card": None}
        if act == "audit_all":
            rep = ai_web_ops.check_all_ai_windows(platform=plat or "all")
            cnt = rep.get("checked_count", rep.get("checked", 0))
            return {"result": rep, "summary": f"已完成 {cnt} 个 AI 窗口体检", "preview_image": None, "card": None}
        raise AgentError(f"不支持的 AI 窗口操作：{act}")
    except (KeyError, ValueError) as exc:
        raise AgentError(str(exc)) from exc



# Names earlier versions of the tool schema advertised but the scheduler never accepted.
_SCHEDULE_ACTION_ALIASES = {"check_proxies": "proxy_check"}
_POST_ACTION_ALIASES = {"keep_open": "keep", "close": "stop"}
_POST_ACTIONS = ("hibernate", "keep", "stop")
_MODE_BY_TRIGGER_FIELD = {
    "run_at": "once",
    "run_times": "multi_time",
    "interval_minutes": "interval",
    "time_of_day": "daily",
}


def _local_now_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M")


def _schedule_error(exc: Exception) -> AgentError:
    detail = getattr(exc, "detail", None)
    msg = str(detail.get("message") or detail) if isinstance(detail, dict) else str(exc)
    if isinstance(detail, dict) and detail.get("code") in ("INVALID_RUN_AT", "RUN_AT_EXPIRED"):
        msg += f"；当前本机时间 {_local_now_text()}"
    return AgentError(msg)


def _schedule_fields_from_args(args: dict[str, Any], *, current_mode: str = "") -> dict[str, Any]:
    """Translate create/update tool arguments into API fields, keeping only what the model supplied."""
    given = {k: v for k, v in args.items() if v is not None and v != "" and v != []}
    fields: dict[str, Any] = {}
    tcfg: dict[str, Any] = {}

    triggers = [f for f in _MODE_BY_TRIGGER_FIELD if f in given]
    mode = str(given.get("mode") or "").strip()
    if not mode and triggers:
        implied = [_MODE_BY_TRIGGER_FIELD[f] for f in triggers]
        if len(implied) > 1:
            raise AgentError(f"同时传入了 {'、'.join(triggers)}，请用 mode 指明触发方式")
        mode = implied[0]
        if current_mode and mode != current_mode:
            # Never turn a one-off into a recurring task (or back) just because the wrong time field was used.
            raise AgentError(f"该任务的触发方式是 {current_mode}，{triggers[0]} 对它不生效；如需改变触发方式，请同时传 mode={mode}")
    if "run_at" in given and mode != "once":
        raise AgentError("run_at 只用于单次任务，请设置 mode=once；重复任务请改用 time_of_day / run_times / interval_minutes")
    if "run_times" in given and mode != "multi_time":
        raise AgentError("run_times 只用于每日多时段任务，请设置 mode=multi_time")
    if mode and mode != current_mode:
        if mode == "multi_time" and "run_times" not in given:
            raise AgentError("mode=multi_time 需要同时传入 run_times，如 [\"09:00\", \"21:00\"]")
        fields["mode"] = mode

    if "name" in given:
        fields["name"] = str(given["name"]).strip()[:80]
    if "run_at" in given:
        run_at = scheduler.parse_run_at(given["run_at"])
        # Minute precision matches the panel's date picker; a malformed value is left for the API to reject.
        tcfg["run_at"] = run_at.strftime("%Y-%m-%dT%H:%M") if run_at and run_at.tzinfo is None else str(given["run_at"])
    if "run_times" in given:
        tcfg["run_times"] = given["run_times"]
    if "time_of_day" in given:
        fields["time_of_day"] = str(given["time_of_day"]).strip()
    if "interval_minutes" in given:
        fields["interval_minutes"] = coerce_int(given["interval_minutes"], 60, min_val=5, max_val=1440)
    if "weekdays" in given:
        raw_days = given["weekdays"] if isinstance(given["weekdays"], list) else [given["weekdays"]]
        days = [coerce_int(d, 0) for d in raw_days]
        if any(not 1 <= d <= 7 for d in days):
            raise AgentError("weekdays 只能是 1–7（1=周一，7=周日）")
        fields["weekdays"] = days
    if "post_action" in given:
        post = str(given["post_action"]).strip()
        post = _POST_ACTION_ALIASES.get(post, post)
        if post not in _POST_ACTIONS:
            raise AgentError(f"不支持的 post_action：{post}（可选 {' / '.join(_POST_ACTIONS)}）")
        tcfg["post_action"] = post
    if "agent_prompt" in given:
        tcfg["agent_prompt"] = str(given["agent_prompt"])
    if "steps" in given:
        raw_steps = given["steps"]
        if not isinstance(raw_steps, list):
            raise AgentError("steps 必须是非空动作步骤列表")
        try:
            tcfg["steps"] = flow_engine.validate_flow_steps(raw_steps)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
    if "ai_fallback" in args and args.get("ai_fallback") is not None:
        tcfg["ai_fallback"] = coerce_bool(args["ai_fallback"], False)
    if "retry_max_attempts" in given:
        tcfg["retry_max_attempts"] = coerce_int(
            given["retry_max_attempts"], 0, min_val=0, max_val=scheduler.MAX_RETRY_ATTEMPTS
        )
    if "retry_delay_minutes" in given:
        tcfg["retry_delay_minutes"] = coerce_int(
            given["retry_delay_minutes"],
            scheduler.DEFAULT_RETRY_DELAY_MINUTES,
            min_val=1,
            max_val=scheduler.MAX_RETRY_DELAY_MINUTES,
        )
    if "target_ids" in given:
        raw_ids = given["target_ids"] if isinstance(given["target_ids"], list) else [given["target_ids"]]
        ids = list(dict.fromkeys(resolve_profile_ref(x) for x in raw_ids))
        with db.session() as conn:
            marks = ",".join("?" for _ in ids)
            known = {str(r["id"]) for r in conn.execute(f"SELECT id FROM profiles WHERE id IN ({marks})", ids)}
        missing = [x for x in ids if x not in known]
        if missing:
            raise AgentError(f"找不到目标窗口：{'、'.join(missing)}（可先调用 list_profiles 查询）")
        fields["target_type"] = "ids"
        fields["target_ids"] = ids
    if tcfg:
        fields["task_config"] = tcfg
    return fields


def _schedule_trigger_text(sch: dict[str, Any]) -> str:
    cfg = sch["task_config"]
    if sch["mode"] == "manual":
        return "手动按需运行（不自动定时）"
    if sch["mode"] == "once":
        return f"单次 {cfg['run_at'].replace('T', ' ')}" if cfg["run_at"] else "单次，未设置时间，不会执行"
    if sch["mode"] == "interval":
        return f"每 {sch['interval_minutes']} 分钟"
    times = "、".join(cfg["run_times"]) if sch["mode"] == "multi_time" and cfg["run_times"] else sch["time_of_day"]
    days = sch["weekdays"]
    return f"每天 {times}" if len(days) == 7 else f"每周{'、'.join('一二三四五六日'[d - 1 : d] for d in days)} {times}"


def _schedule_brief(sch: dict[str, Any]) -> dict[str, Any]:
    """Model-facing view: enough to pick and edit a schedule, without webhook URLs or form text."""
    from .. import log_redaction

    cfg = sch["task_config"]
    last_res = sch.get("last_result") or {}
    raw_errs = last_res.get("errors") if isinstance(last_res.get("errors"), list) else []
    rstate = sch.get("retry_state") or None
    out: dict[str, Any] = {
        "schedule_id": sch["id"],
        "name": sch["name"],
        "action": sch["action"],
        "mode": sch["mode"],
        "trigger": _schedule_trigger_text(sch),
        "target_type": sch["target_type"],
        "target_ids": sch["target_ids"],
        "agent_prompt": cfg["agent_prompt"],
        "post_action": cfg["post_action"],
        "retry_max_attempts": int(cfg.get("retry_max_attempts") or 0),
        "retry_delay_minutes": int(cfg.get("retry_delay_minutes") or scheduler.DEFAULT_RETRY_DELAY_MINUTES),
        "enabled": sch["enabled"],
        "running": sch["running"],
        "next_run_at": sch["next_run_at"],
        "last_run_at": sch["last_run_at"],
        "last_result": log_redaction.redact_log_text(str(last_res.get("summary") or "")),
    }
    if sch["action"] == "custom_flow":
        steps = cfg.get("steps") if isinstance(cfg.get("steps"), list) else []
        out["steps_count"] = len(steps)
        out["ai_fallback"] = bool(cfg.get("ai_fallback", False))
        out["steps"] = log_redaction.redact_log_value(steps)
    if raw_errs:
        out["last_errors"] = [log_redaction.redact_log_text(str(e)) for e in raw_errs[:5]]
    if isinstance(rstate, dict) and rstate.get("next_at"):
        out["retry_state"] = log_redaction.redact_log_value(rstate)
    return out


def _tool_create_recurring_schedule(args: dict[str, Any]) -> dict[str, Any]:
    from ...routers import schedules as sch_router

    act = str(args.get("action") or "warmup").strip()
    act = _SCHEDULE_ACTION_ALIASES.get(act, act)
    fields = _schedule_fields_from_args(args)
    if act == "ai_agent":
        fields.setdefault("task_config", {}).setdefault("agent_prompt", fields.get("name", ""))
    try:
        created = sch_router.create_schedule_record(sch_router.ScheduleCreate(**{"name": "", **fields, "action": act}))
    except Exception as exc:  # noqa: BLE001
        raise _schedule_error(exc) from exc
    return {
        "result": created,
        "summary": f"已创建定时任务「{created['name']}」（{_schedule_trigger_text(created)} · {created['action']}）",
        "preview_image": None,
        "card": None,
    }


def _tool_list_schedules(args: dict[str, Any]) -> dict[str, Any]:
    from ...routers import schedules as sch_router

    status = str(args.get("status") or "all").strip().lower()
    rows = sch_router.list_schedule_records()
    if status in ("enabled", "paused"):
        rows = [r for r in rows if r["enabled"] == (status == "enabled")]
    return {
        "result": {"now": _local_now_text(), "count": len(rows), "schedules": [_schedule_brief(r) for r in rows]},
        "summary": f"查询到 {len(rows)} 个定时任务",
        "preview_image": None,
        "card": None,
    }


def _tool_manage_schedule(args: dict[str, Any]) -> dict[str, Any]:
    from ...routers import schedules as sch_router

    act = str(args.get("action") or "").strip().lower()
    sid = str(args.get("schedule_id") or "").strip()
    if act not in ("update", "run_now", "pause", "resume", "delete"):
        raise AgentError(f"不支持的定时任务操作：{act}")
    if not sid:
        raise AgentError("该操作需要提供 schedule_id（可先调用 list_schedules 查询）")
    current = next((r for r in sch_router.list_schedule_records() if r["id"] == sid), None)
    if current is None:
        raise AgentError("定时任务不存在（可先调用 list_schedules 查询）")

    if act == "run_now":
        override_ids: list[str] | None = None
        if args.get("target_ids"):
            raw_ids = args["target_ids"] if isinstance(args["target_ids"], list) else [args["target_ids"]]
            override_ids = list(dict.fromkeys(resolve_profile_ref(x) for x in raw_ids if str(x or "").strip()))
            if override_ids:
                with db.session() as conn:
                    marks = ",".join("?" for _ in override_ids)
                    known = {str(r["id"]) for r in conn.execute(f"SELECT id FROM profiles WHERE id IN ({marks})", override_ids)}
                missing = [x for x in override_ids if x not in known]
                if missing:
                    raise AgentError(f"找不到目标窗口：{'、'.join(missing)}（可先调用 list_profiles 查询）")
        try:
            res = scheduler.run_schedule(
                {"id": sid, "version": current["version"]},
                override_profile_ids=override_ids,
            )
        except Exception as exc:  # noqa: BLE001
            raise _schedule_error(exc) from exc
        summary = str((res or {}).get("summary") or f"已执行定时任务「{current['name']}」")
        return {"result": res, "summary": summary, "preview_image": None, "card": None}

    if act == "update":
        fields = _schedule_fields_from_args(
            {k: v for k, v in args.items() if k not in ("action", "schedule_id")}, current_mode=current["mode"]
        )
        if not fields:
            raise AgentError("没有要修改的内容，请至少传入一个新值")
    else:
        fields = {"enabled": act == "resume"}
    try:
        if act == "delete":
            deleted = sch_router.delete_schedule_record(sid, version=current["version"])
            return {"result": deleted, "summary": f"已删除定时任务「{current['name']}」", "preview_image": None, "card": None}
        row = sch_router.update_schedule_record(
            sid, sch_router.ScheduleUpdate(**fields, version=current["version"])
        )
    except Exception as exc:  # noqa: BLE001
        raise _schedule_error(exc) from exc
    if act == "update":
        summary = f"已更新定时任务「{row['name']}」（{_schedule_trigger_text(row)}）"
        if not row["enabled"]:
            summary += "；任务目前是暂停状态，恢复后才会执行"
    else:
        summary = f"已{'恢复' if act == 'resume' else '暂停'}定时任务「{row['name']}」"
    return {"result": _schedule_brief(row), "summary": summary, "preview_image": None, "card": None}


def _tool_read_activity_logs(args: dict[str, Any]) -> dict[str, Any]:
    from ...routers import sessions_logs

    action = str(args.get("action") or "").strip()
    raw_target = str(args.get("target_id") or "").strip()
    target_id = raw_target
    if raw_target and not raw_target.startswith(("sch_", "px_", "grp_", "vt_", "ext_", "sess_")):
        resolved = resolve_profile_ref(raw_target)
        if resolved:
            target_id = resolved
    keyword = str(args.get("keyword") or "").strip()
    only_errors = coerce_bool(args.get("only_errors"), False)
    limit = coerce_int(args.get("limit"), 30, min_val=1, max_val=100)
    offset = coerce_int(args.get("offset"), 0, min_val=0, max_val=10000)

    total, rows = sessions_logs.query_activity_logs(
        limit=limit,
        offset=offset,
        action=action,
        target_id=target_id,
        keyword=keyword,
        only_errors=only_errors,
        redact=True,
        parse_detail=True,
        include_target_name=True,
        max_detail_chars=4000,
    )
    filters = [
        f"action={action}" if action else "",
        f"target={target_id}" if target_id else "",
        f"keyword={keyword}" if keyword else "",
        "仅失败/报错" if only_errors else "",
    ]
    filter_hint = " · ".join(f for f in filters if f)
    summary = f"读取到 {len(rows)}/{total} 条操作日志（敏感信息已脱敏）" + (f" [{filter_hint}]" if filter_hint else "")
    return {
        "result": {
            "total": total,
            "count": len(rows),
            "offset": offset,
            "has_more": (offset + len(rows)) < total,
            "redacted": True,
            "logs": rows,
        },
        "summary": summary,
        "preview_image": None,
        "card": None,
    }


def _tool_export_data_table(args: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or "Moltskin 数据表").strip()[:80]
    raw_rows = args.get("rows") if isinstance(args.get("rows"), list) else []
    rows = [r if isinstance(r, dict) else {"value": r} for r in raw_rows[:500]]
    summary_txt = str(args.get("summary") or "").strip()
    if not rows:
        return {
            "result": {"ok": False, "error": "rows 不能为空，请传入至少 1 条结构化数据行"},
            "summary": "生成表格失败：数据为空",
            "preview_image": None,
            "window_frames": [],
            "card": None,
        }
    card = {
        "card_type": "scrape_data",
        "title": title,
        "endpoint": title,
        "query": summary_txt,
        "profile": "",
        "mode": "agent_table",
        "elapsed_ms": 0,
        "count": len(rows),
        "blocked": False,
        "rows": rows,
        "raw": rows,
    }
    return {
        "result": {"ok": True, "title": title, "count": len(rows), "formats": ["xlsx", "csv", "json", "md"]},
        "summary": f"已生成可导出数据表：{len(rows)} 条（支持 Excel / CSV / JSON / MD）",
        "preview_image": None,
        "window_frames": [],
        "card": card,
    }


def _tool_dry_run_flow(args: dict[str, Any]) -> dict[str, Any]:
    from ...routers import schedules as sch_router

    raw_pid = str(args.get("profile_id") or "").strip()
    if not raw_pid:
        raise AgentError("请提供用于试跑的浏览器窗口 profile_id（可先调用 list_profiles 查询）")
    pid = resolve_profile_ref(raw_pid)
    steps = args.get("steps") if isinstance(args.get("steps"), list) else None
    eff_ai_fallback = coerce_bool(args.get("ai_fallback"), False)
    sid = str(args.get("schedule_id") or "").strip()
    if not steps and sid:
        current = next((r for r in sch_router.list_schedule_records() if r["id"] == sid), None)
        if current is None:
            raise AgentError(f"找不到定时任务 {sid}（可先调用 list_schedules 查询）")
        tcfg = current.get("task_config") if isinstance(current.get("task_config"), dict) else {}
        steps = tcfg.get("steps") if isinstance(tcfg.get("steps"), list) else None
        if args.get("ai_fallback") is None and "ai_fallback" in tcfg:
            eff_ai_fallback = bool(tcfg.get("ai_fallback"))
    if not steps:
        raise AgentError("请传入非空的 steps 步骤列表，或提供已保存的 custom_flow schedule_id")
    try:
        report = flow_engine.dry_run_flow(
            pid,
            steps,
            permissions=scheduler.normalize_permissions(None, "custom_flow"),
            ai_fallback=eff_ai_fallback,
        )
    except Exception as exc:  # noqa: BLE001
        raise _schedule_error(exc) from exc
    ok_label = "通过" if report.get("ok") else "存在失败步骤"
    summary = f"动作流单窗试跑{ok_label}：{report.get('summary') or ''}".strip("：")
    return {"result": report, "summary": summary, "preview_image": None, "card": None}


HANDLERS = {
    "list_calendar_posts": _tool_list_calendar_posts,
    "schedule_calendar_post": _tool_schedule_calendar_post,
    "manage_calendar_post": _tool_manage_calendar_post,
    "read_verification_code": _tool_read_verification_code,
    "check_proxy_purity": _tool_check_proxy_purity,
    "ai_window_manage": _tool_ai_window_manage,
    "create_recurring_schedule": _tool_create_recurring_schedule,
    "list_schedules": _tool_list_schedules,
    "manage_schedule": _tool_manage_schedule,
    "dry_run_flow": _tool_dry_run_flow,
    "read_activity_logs": _tool_read_activity_logs,
    "export_data_table": _tool_export_data_table,
}

"""定时任务与自动化调度 API 路由。"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Body, HTTPException, Request

from ..core import bookmarks_warmup, config, db, flow_engine, flow_recorder, memory_governor, scheduler, security, task_state
from .common import ScheduleCreate, ScheduleUpdate, new_id

router = APIRouter(tags=["schedules"])


def _serialize_schedule(row: sqlite3.Row) -> dict[str, Any]:
    data = scheduler.load_schedule(row)
    data["running"] = bool(data.pop("run_owner", 0))
    data.setdefault("mode", "daily")
    data.setdefault("interval_minutes", 60)
    data["warmup_preset"] = data.get("warmup_preset") or "social_global"
    data["enabled"] = bool(data["enabled"])
    try:
        data["last_result"] = json.loads(data["last_result"]) if data.get("last_result") else None
    except json.JSONDecodeError:
        data["last_result"] = None
    data["retry_state"] = data.get("retry_state") or None
    data["next_run_at"] = scheduler.next_run(data) if data["enabled"] else None
    return data


def _validate_schedule(fields: dict[str, Any]) -> None:
    act = fields.get("action")
    if act is not None and act not in scheduler.valid_schedule_actions():
        raise HTTPException(
            422,
            detail={"code": "INVALID_ACTION", "message": f"不支持的任务动作：{act}"},
        )
    if "warmup_preset" in fields and fields["warmup_preset"] not in (*bookmarks_warmup.WARMUP_PRESETS.keys(), "custom"):
        raise HTTPException(422, detail={"code": "INVALID_WARMUP_PRESET", "message": "无效的养号预设"})
    if "time_of_day" in fields:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(fields["time_of_day"])):
            raise HTTPException(422, detail={"code": "INVALID_TIME", "message": "时间格式应为 HH:MM"})
    if "target_type" in fields and fields["target_type"] not in ("all", "group", "ids"):
        raise HTTPException(422, detail={"code": "INVALID_TARGET", "message": "目标类型无效"})
    if "mode" in fields and fields["mode"] not in scheduler.SCHEDULE_MODES:
        raise HTTPException(422, detail={"code": "INVALID_MODE", "message": "触发方式无效"})
    if "interval_minutes" in fields:
        try:
            minutes = int(fields["interval_minutes"])
        except (TypeError, ValueError):
            raise HTTPException(422, detail={"code": "INVALID_INTERVAL", "message": "间隔必须是数字"})
        if not 1 <= minutes <= 1440:
            raise HTTPException(422, detail={"code": "INVALID_INTERVAL", "message": "间隔范围 1–1440 分钟"})

    cfg = fields.get("task_config")
    if isinstance(cfg, dict):
        if cfg.get("custom_urls"):
            raw_u = cfg["custom_urls"]
            u_list = (
                [x.strip() for x in raw_u.replace(",", "\n").splitlines() if x.strip()]
                if isinstance(raw_u, str)
                else [str(x).strip() for x in raw_u if str(x).strip()]
            )
            try:
                config.validate_startup_urls(u_list[:10])
            except ValueError as exc:
                raise HTTPException(422, detail={"code": "INVALID_CUSTOM_URLS", "message": str(exc)}) from exc
        if cfg.get("run_times"):
            rt_raw = cfg["run_times"]
            rt_list = (
                [t.strip() for t in rt_raw.replace("，", ",").split(",") if t.strip()]
                if isinstance(rt_raw, str)
                else [str(t).strip() for t in rt_raw if str(t).strip()]
            )
            for hm in rt_list:
                if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hm):
                    raise HTTPException(422, detail={"code": "INVALID_RUN_TIMES", "message": f"多时段格式错误：{hm}（应为 HH:MM）"})
        if cfg.get("timezone_mode") is not None:
            tz_mode = str(cfg.get("timezone_mode") or "local").strip().lower()
            if tz_mode not in scheduler.SCHEDULE_TIMEZONE_MODES:
                raise HTTPException(422, detail={"code": "INVALID_TIMEZONE_MODE", "message": "无效的触发时区模式"})
            if tz_mode == "custom":
                tz_name = str(cfg.get("timezone") or "").strip()
                if not tz_name:
                    raise HTTPException(422, detail={"code": "MISSING_TIMEZONE", "message": "请选择目标时区"})
                try:
                    ZoneInfo(tz_name)
                except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
                    raise HTTPException(422, detail={"code": "INVALID_TIMEZONE", "message": f"无效的 IANA 时区：{tz_name}"}) from exc
        if cfg.get("retry_max_attempts") is not None and cfg.get("retry_max_attempts") != "":
            if isinstance(cfg["retry_max_attempts"], bool):
                raise HTTPException(422, detail={"code": "INVALID_RETRY_CONFIG", "message": "失败重试次数必须为整数"})
            try:
                rmax = int(cfg["retry_max_attempts"])
            except (TypeError, ValueError) as exc:
                raise HTTPException(422, detail={"code": "INVALID_RETRY_CONFIG", "message": "失败重试次数必须为整数"}) from exc
            if not 0 <= rmax <= scheduler.MAX_RETRY_ATTEMPTS:
                raise HTTPException(
                    422,
                    detail={
                        "code": "INVALID_RETRY_CONFIG",
                        "message": f"失败重试次数范围 0–{scheduler.MAX_RETRY_ATTEMPTS}",
                    },
                )
        if cfg.get("retry_delay_minutes") is not None and cfg.get("retry_delay_minutes") != "":
            if isinstance(cfg["retry_delay_minutes"], bool):
                raise HTTPException(422, detail={"code": "INVALID_RETRY_CONFIG", "message": "重试间隔必须为整数分钟"})
            try:
                rdelay = int(cfg["retry_delay_minutes"])
            except (TypeError, ValueError) as exc:
                raise HTTPException(422, detail={"code": "INVALID_RETRY_CONFIG", "message": "重试间隔必须为整数分钟"}) from exc
            if not 1 <= rdelay <= scheduler.MAX_RETRY_DELAY_MINUTES:
                raise HTTPException(
                    422,
                    detail={
                        "code": "INVALID_RETRY_CONFIG",
                        "message": f"重试间隔范围 1–{scheduler.MAX_RETRY_DELAY_MINUTES} 分钟",
                    },
                )
        if act == "ai_agent" and not str(cfg.get("agent_prompt") or "").strip():
            raise HTTPException(422, detail={"code": "MISSING_AGENT_PROMPT", "message": "请填写 AI 智能体定时指令内容"})
        if act == "custom_flow":
            raw_steps = cfg.get("steps")
            has_steps = isinstance(raw_steps, list) and len(raw_steps) > 0
            raw_u = cfg.get("custom_urls") or []
            has_u = bool(raw_u.strip()) if isinstance(raw_u, str) else bool(len(raw_u))
            if has_steps:
                try:
                    flow_engine.validate_flow_steps(raw_steps)
                except ValueError as exc:
                    raise HTTPException(422, detail={"code": "INVALID_FLOW_STEPS", "message": str(exc)}) from exc
            elif not has_u:
                raise HTTPException(422, detail={"code": "MISSING_CUSTOM_URLS", "message": "请添加至少 1 个动作步骤或填写目标网址"})
    elif act in ("ai_agent", "custom_flow"):
        raise HTTPException(422, detail={"code": "MISSING_TASK_CONFIG", "message": "请完善定制任务参数"})


def _validate_once_trigger(schedule: dict[str, Any], *, fresh: bool) -> None:
    """Reject a `once` schedule that would be saved successfully but never fire."""
    if scheduler.parse_run_at(schedule["task_config"].get("run_at")) is None:
        raise HTTPException(
            422,
            detail={"code": "INVALID_RUN_AT", "message": "请填写单次任务的执行日期和时间（格式 YYYY-MM-DDTHH:MM）"},
        )
    if schedule["enabled"] and not scheduler.once_is_pending(schedule, fresh=fresh):
        raise HTTPException(
            422,
            detail={"code": "RUN_AT_EXPIRED", "message": "单次任务已执行过或时间已过，请设置新的执行时间"},
        )


def _trigger_key(mode: str, cfg: dict[str, Any]) -> tuple[Any, ...]:
    return (mode, cfg.get("run_at"), cfg.get("timezone_mode"), cfg.get("timezone"))


def list_schedule_records() -> list[dict[str, Any]]:
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM schedules ORDER BY time_of_day, created_at").fetchall()
    return [_serialize_schedule(row) for row in rows]


@router.get("/api/v1/schedules")
def list_schedules():
    return {"data": list_schedule_records()}


def _enforce_schedule_auth(
    request: Request | None,
    *,
    action: str,
    target_type: str,
    target_ids: list[str] | None,
    task_config: dict[str, Any] | None = None,
) -> None:
    if request is None:
        return
    auth_ctx = getattr(request.state, "auth", None)
    agent_hdr = request.headers.get("x-moltskin-agent", "").strip()
    is_admin = bool(auth_ctx is None or auth_ctx.is_master or "admin" in auth_ctx.scopes)
    is_ext_ai = security.is_external_ai_caller(auth_ctx, agent_hdr)

    cfg = task_config if isinstance(task_config, dict) else {}
    has_webhook = bool(str(cfg.get("webhook_url") or "").strip())
    if (action in ("ai_agent", "custom_flow") or has_webhook) and not is_admin:
        raise HTTPException(
            403,
            detail={
                "code": "SCOPE_DENIED",
                "message": "创建或执行 AI 智能体 / 自定义流程 / Webhook 定时任务需要 admin 权限",
                "required_scope": "admin",
            },
        )
    if is_ext_ai and target_type in ("all", "group"):
        raise HTTPException(
            403,
            detail={
                "code": "SCOPE_DENIED",
                "message": "外部 AI 或受限 token 不允许创建/执行全量或分组定时任务，请显式指定允许的环境 ID",
                "required_scope": "profile-acl",
            },
        )
    pids = [str(x).strip() for x in (target_ids or []) if str(x).strip()]
    if pids:
        ok_acl, acl_code, acl_msg = security.check_profile_acl(auth_ctx, pids)
        if not ok_acl:
            raise HTTPException(403, detail={"code": acl_code, "message": acl_msg, "required_scope": "profile-acl"})
        if is_ext_ai:
            blocked = security.blocked_ai_profile_ids()
            for pid in pids:
                if pid in blocked:
                    raise HTTPException(
                        403,
                        detail={
                            "code": "AI_PROFILE_PROTECTED",
                            "message": f"窗口 {pid} 已开启「禁止外部 AI 操控」保护锁，已拦截外部 AI 访问",
                        },
                    )


def create_schedule_record(payload: ScheduleCreate, *, request: Request | None = None) -> dict[str, Any]:
    fields = payload.model_dump()
    _validate_schedule(fields)
    act = fields["action"]
    norm_cfg = scheduler.normalize_task_config(fields.get("task_config"), act)
    norm_perms = scheduler.normalize_permissions(fields.get("permissions"), act)
    if request is not None:
        _enforce_schedule_auth(
            request,
            action=act,
            target_type=str(fields.get("target_type") or "all"),
            target_ids=fields.get("target_ids") or [],
            task_config=norm_cfg,
        )
    if fields["mode"] == "once":
        _validate_once_trigger({**fields, "id": "", "task_config": norm_cfg}, fresh=True)
    schedule_id = new_id("sch")
    ts = db.now()
    with db.session() as conn:
        conn.execute(
            "INSERT INTO schedules(id, name, action, mode, interval_minutes, warmup_preset, time_of_day, weekdays, "
            "target_type, target_ids, task_config, permissions, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                schedule_id,
                fields["name"],
                act,
                fields.get("mode", "daily"),
                int(fields.get("interval_minutes", 60)),
                fields.get("warmup_preset") or "social_global",
                fields["time_of_day"],
                json.dumps(sorted(set(fields["weekdays"] or [1, 2, 3, 4, 5, 6, 7]))),
                fields["target_type"],
                json.dumps(fields["target_ids"] or []),
                json.dumps(norm_cfg, ensure_ascii=False),
                json.dumps(norm_perms, ensure_ascii=False),
                1 if fields["enabled"] else 0,
                ts,
                ts,
            ),
        )
    db.log("schedule.create", schedule_id, {"name": fields["name"], "action": act})
    with db.session() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
    return _serialize_schedule(row)


@router.post("/api/v1/schedules", status_code=201)
def create_schedule(payload: ScheduleCreate, request: Request):
    return {"data": create_schedule_record(payload, request=request)}


def update_schedule_record(
    schedule_id: str, payload: ScheduleUpdate, *, request: Request | None = None
) -> dict[str, Any]:
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    version = fields.pop("version", None)
    _validate_schedule(fields)
    if not fields:
        raise HTTPException(422, detail={"code": "EMPTY_PAYLOAD", "message": "没有要更新的字段"})
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        if cur is None:
            raise HTTPException(404, detail={"code": "SCHEDULE_NOT_FOUND", "message": "定时任务不存在"})
        eff_action = str(fields.get("action") or cur["action"])
        eff_target_type = str(fields.get("target_type") or cur["target_type"])
        cur_target_ids = json.loads(cur["target_ids"] or "[]") if cur["target_ids"] else []
        eff_target_ids = fields.get("target_ids", cur_target_ids)
        cur_cfg = scheduler.normalize_task_config(cur["task_config"], str(cur["action"]))
        # PATCH merges: callers may send only the task_config keys they want to change.
        eff_cfg = (
            scheduler.normalize_task_config({**cur_cfg, **fields["task_config"]}, eff_action)
            if "task_config" in fields
            else cur_cfg
        )
        # Check auth before version/run_owner conflict so unauthorized callers cannot probe schedule state.
        _enforce_schedule_auth(
            request,
            action=str(cur["action"]),
            target_type=str(cur["target_type"]),
            target_ids=cur_target_ids,
            task_config=cur_cfg,
        )
        _enforce_schedule_auth(
            request,
            action=eff_action,
            target_type=eff_target_type,
            target_ids=eff_target_ids if isinstance(eff_target_ids, list) else [],
            task_config=eff_cfg,
        )
        if cur["run_owner"] or (version is not None and cur["version"] != version):
            raise task_state.TaskConflict("定时任务正在执行或已发生变化，请刷新后重试")
        eff_mode = str(fields.get("mode") or cur["mode"])
        eff_enabled = bool(fields.get("enabled", cur["enabled"]))
        trigger_changed = _trigger_key(eff_mode, eff_cfg) != _trigger_key(str(cur["mode"]), cur_cfg)
        if eff_mode == "once" and (trigger_changed or (eff_enabled and not cur["enabled"])):
            _validate_once_trigger(
                {
                    "id": schedule_id,
                    "action": eff_action,
                    "mode": eff_mode,
                    "target_type": eff_target_type,
                    "target_ids": eff_target_ids,
                    "task_config": eff_cfg,
                    "last_run_at": cur["last_run_at"],
                    "enabled": eff_enabled,
                },
                fresh=trigger_changed,
            )
            if trigger_changed:
                # A one-off fires only while it has no run history, so a new time must start clean.
                fields["last_run_at"] = None
                fields["retry_state"] = "{}"
                conn.execute("DELETE FROM schedule_profile_runs WHERE schedule_id=?", (schedule_id,))
        if (
            not eff_enabled
            or trigger_changed
            or eff_action != str(cur["action"])
            or eff_target_type != str(cur["target_type"])
            or eff_target_ids != cur_target_ids
            or eff_cfg.get("retry_max_attempts", 0) == 0
        ):
            fields["retry_state"] = "{}"
        if "weekdays" in fields:
            fields["weekdays"] = json.dumps(sorted(set(fields["weekdays"])))
        if "target_ids" in fields:
            fields["target_ids"] = json.dumps(fields["target_ids"])
        if "task_config" in fields:
            fields["task_config"] = json.dumps(eff_cfg, ensure_ascii=False)
        if "permissions" in fields:
            fields["permissions"] = json.dumps(
                scheduler.normalize_permissions(fields["permissions"], eff_action),
                ensure_ascii=False,
            )
        if "enabled" in fields:
            fields["enabled"] = 1 if fields["enabled"] else 0
        fields["updated_at"] = db.now()
        assignments = ", ".join(f"{key}=?" for key in fields)
        updated = conn.execute(
            f"UPDATE schedules SET {assignments}, version=version+1 WHERE id=?", (*fields.values(), schedule_id)
        )
        if updated.rowcount != 1:
            raise task_state.TaskConflict("定时任务更新失败，请刷新后重试")
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
    return _serialize_schedule(row)


@router.patch("/api/v1/schedules/{schedule_id}")
def update_schedule(schedule_id: str, payload: ScheduleUpdate, request: Request):
    return {"data": update_schedule_record(schedule_id, payload, request=request)}


def delete_schedule_record(
    schedule_id: str, *, version: int | None = None, request: Request | None = None
) -> dict[str, Any]:
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        if cur is None:
            raise HTTPException(404, detail={"code": "SCHEDULE_NOT_FOUND", "message": "定时任务不存在"})
        _enforce_schedule_auth(
            request,
            action=str(cur["action"]),
            target_type=str(cur["target_type"]),
            target_ids=json.loads(cur["target_ids"] or "[]"),
            task_config=scheduler.normalize_task_config(cur["task_config"], str(cur["action"])),
        )
        if cur["run_owner"] or (version is not None and cur["version"] != version):
            raise task_state.TaskConflict("定时任务正在执行或已发生变化，请刷新后重试")
        conn.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
    db.log("schedule.delete", schedule_id, {})
    return {"id": schedule_id, "deleted": True}


@router.delete("/api/v1/schedules/{schedule_id}")
def delete_schedule(schedule_id: str, request: Request, version: int | None = None):
    return {"data": delete_schedule_record(schedule_id, version=version, request=request)}


@router.post("/api/v1/schedules/{schedule_id}/run")
def run_schedule_now(
    schedule_id: str,
    request: Request,
    version: int | None = None,
    payload: dict[str, Any] | None = Body(default=None),
):
    with db.session() as conn:
        row = conn.execute(
            "SELECT version, action, target_type, target_ids, task_config FROM schedules WHERE id=?",
            (schedule_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, detail={"code": "SCHEDULE_NOT_FOUND", "message": "定时任务不存在"})
    parsed_ids = json.loads(row["target_ids"] or "[]") if row["target_ids"] else []
    parsed_cfg = scheduler.normalize_task_config(row["task_config"], str(row["action"]))
    override_ids: list[str] | None = None
    if isinstance(payload, dict) and payload.get("profile_ids"):
        raw_ov = payload.get("profile_ids")
        if isinstance(raw_ov, list):
            override_ids = [str(x).strip() for x in raw_ov if str(x).strip()]
    eff_target_type = "ids" if override_ids else str(row["target_type"] or "all")
    eff_target_ids = override_ids if override_ids else (parsed_ids if isinstance(parsed_ids, list) else [])
    _enforce_schedule_auth(
        request,
        action=str(row["action"] or ""),
        target_type=eff_target_type,
        target_ids=eff_target_ids,
        task_config=parsed_cfg,
    )
    result = scheduler.run_schedule(
        {"id": schedule_id, "version": row["version"] if version is None else version},
        override_profile_ids=override_ids,
    )
    return {"data": result}


def _require_flow_tool_auth(request: Request, profile_id: str = "") -> None:
    eff_pid = str(profile_id or "").strip()
    _enforce_schedule_auth(
        request,
        action="custom_flow",
        target_type="ids",
        target_ids=[eff_pid] if eff_pid else [],
        task_config={},
    )


@router.post("/api/v1/schedules/flow/dry-run")
def dry_run_custom_flow(request: Request, payload: dict[str, Any]):
    profile_id = str(payload.get("profile_id") or "").strip()
    if not profile_id:
        raise HTTPException(422, detail={"code": "MISSING_PROFILE_ID", "message": "请选择用于试跑的浏览器窗口"})
    _require_flow_tool_auth(request, profile_id)
    steps = payload.get("steps")
    perms = scheduler.normalize_permissions(payload.get("permissions"), "custom_flow")
    ai_fallback = bool(payload.get("ai_fallback", False))
    try:
        report = flow_engine.dry_run_flow(
            profile_id,
            steps if isinstance(steps, list) else [],
            permissions=perms,
            ai_fallback=ai_fallback,
        )
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "PROFILE_NOT_FOUND", "message": str(exc.args[0])}) from exc
    except memory_governor.ProfileBusy as exc:
        raise HTTPException(409, detail={"code": "PROFILE_BUSY", "message": "该窗口正被其他任务占用，请稍后再试"}) from exc
    except PermissionError as exc:
        raise HTTPException(403, detail={"code": "PERMISSION_DENIED", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(422, detail={"code": "INVALID_FLOW_STEPS", "message": str(exc)}) from exc
    return {"data": report}


@router.post("/api/v1/schedules/flow/pick-element")
def pick_flow_element(request: Request, payload: dict[str, Any]):
    profile_id = str(payload.get("profile_id") or "").strip()
    if not profile_id:
        raise HTTPException(422, detail={"code": "MISSING_PROFILE_ID", "message": "请先选择一个已打开的浏览器窗口"})
    _require_flow_tool_auth(request, profile_id)
    timeout = float(payload.get("timeout") or 30.0)
    try:
        picked = flow_recorder.pick_element_in_profile(profile_id, timeout=timeout)
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "PROFILE_NOT_FOUND", "message": str(exc.args[0])}) from exc
    except RuntimeError as exc:
        raise HTTPException(409, detail={"code": "PROFILE_NOT_RUNNING", "message": str(exc)}) from exc
    return {"data": picked}


@router.post("/api/v1/schedules/flow/record/start")
def start_flow_recording(request: Request, payload: dict[str, Any]):
    profile_id = str(payload.get("profile_id") or "").strip()
    if not profile_id:
        raise HTTPException(422, detail={"code": "MISSING_PROFILE_ID", "message": "请先选择一个已打开的浏览器窗口"})
    _require_flow_tool_auth(request, profile_id)
    try:
        state_obj = flow_recorder.flow_recorder.start(profile_id)
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "PROFILE_NOT_FOUND", "message": str(exc.args[0])}) from exc
    except RuntimeError as exc:
        raise HTTPException(409, detail={"code": "PROFILE_NOT_RUNNING", "message": str(exc)}) from exc
    return {"data": state_obj}


@router.get("/api/v1/schedules/flow/record/status")
def get_flow_recording_status(request: Request):
    st = flow_recorder.flow_recorder.status()
    _require_flow_tool_auth(request, str(st.get("profile_id") or ""))
    return {"data": st}


@router.post("/api/v1/schedules/flow/record/stop")
def stop_flow_recording(request: Request):
    st = flow_recorder.flow_recorder.status()
    _require_flow_tool_auth(request, str(st.get("profile_id") or ""))
    return {"data": flow_recorder.flow_recorder.stop()}

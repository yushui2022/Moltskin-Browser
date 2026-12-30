"""Tool execution waves, confirmation gates, publish cursor pre-positioning, and orchestration loop."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import json
import queue
import re
import threading
from typing import Any, Callable, Iterator
import uuid

from . import agent_vision, cdp, db, live_view
from .agent_context import _sanitize_tool_call_history, build_scoped_llm_messages
from .agent_memory import _ordered_profiles_with_seq, _profile_brief, _strip_dir
from .agent_providers import (
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_REASONING_EFFORT,
    SETTING_MAX_TOOL_ROUNDS,
    SETTING_REASONING_EFFORT,
    AgentError,
    normalize_max_tool_rounds,
    normalize_reasoning_effort,
    resolve_model_target,
)
from .agent_session import AgentSession, PendingConfirmation, _sse
from .agent_sop import maybe_schedule_post_turn_sop_distill
from .agent_stream import stream_deepseek_completion
from .agent_tool_context import LIVE_FIELDS
from .agent_tools import (
    _capture_preview_jpeg,
    _describe_tool_call_extra_args,
    _extract_editable_drafts,
    _extract_target_profile_ids,
    _needs_confirmation,
    _running_profile_dir,
    _scrape_allowed_window,
    _scrape_gate_cards,
    _scrape_needs_window_choice,
    _summarize_gate_chip,
    bind_active_tool_context,
    coerce_bool,
    describe_tool_call,
    execute_agent_tool,
    is_local_llm_url,
    resolve_profile_ref,
)
from .agent_tools.common import _hook
from .agent_tools_schema import READ_ONLY_TOOLS

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.S | re.I)

_PROFILE_ID_REQUIRED_TOOLS = frozenset({
    "launch_profile",
    "stop_profile",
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
    "handle_dialog",
    "upload_file",
    "manage_tab",
    "run_browser_steps",
    "read_window_memory",
    "save_window_memory",
    "assign_profile_proxy",
    "warmup_profile",
    "read_verification_code",
    "request_human_takeover",
})

_NON_RESETTING_OBSERVE_TOOLS = frozenset({
    "snapshot_page",
    "screenshot_page",
    "list_profiles",
    "read_window_memory",
    "compare_windows_snapshots",
})


def _parse_tool_args_object(raw_args: Any) -> tuple[dict[str, Any], str]:
    """Parse tool arguments JSON, unwrapping markdown code fences and double-encoded JSON strings."""
    if isinstance(raw_args, dict):
        return dict(raw_args), ""
    if raw_args is None:
        return {}, ""
    if not isinstance(raw_args, str):
        return {}, f"工具参数必须为 JSON 对象，实际收到 {type(raw_args).__name__}"
    text = raw_args.strip()
    if not text:
        return {}, ""
    m_fence = _CODE_FENCE_RE.match(text)
    if m_fence:
        text = m_fence.group(1).strip()
    try:
        parsed: Any = json.loads(text)
        if isinstance(parsed, str):
            inner = parsed.strip()
            if inner.startswith("{") and inner.endswith("}"):
                parsed = json.loads(inner)
        if not isinstance(parsed, dict):
            return {}, f"工具参数必须为 JSON 对象，实际收到 {type(parsed).__name__}"
        return parsed, ""
    except Exception as exc:  # noqa: BLE001
        return {}, f"工具参数 JSON 解析失败：{exc}（请重新输出合法完整的 JSON 参数）"


def _normalize_tool_profile_args(
    tool_name: str,
    p_args: dict[str, Any],
    *,
    pinned_profile_ids: list[str],
) -> bool:
    """Resolve `#seq` / `seq` / exact profile names (and single pinned fallback when required) into canonical IDs.

    Returns True only when an argument value actually changed (preserving exact raw JSON strings for KV cache stability).
    """
    changed = False
    req_pid = tool_name in _PROFILE_ID_REQUIRED_TOOLS
    if "profile_id" in p_args or (req_pid and len(pinned_profile_ids) == 1):
        orig = p_args.get("profile_id")
        resolved = resolve_profile_ref(
            orig,
            pinned_profile_ids=pinned_profile_ids,
            allow_pinned_fallback=req_pid,
        )
        if resolved and resolved != orig:
            p_args["profile_id"] = resolved
            changed = True
    for list_key in ("profile_ids", "candidate_profile_ids"):
        raw_list = p_args.get(list_key)
        if isinstance(raw_list, list):
            new_list = [
                resolve_profile_ref(x, pinned_profile_ids=pinned_profile_ids)
                if isinstance(x, (str, int))
                else x
                for x in raw_list
            ]
            if new_list != raw_list:
                p_args[list_key] = new_list
                changed = True
    if tool_name == "batch_dispatch_windows" and isinstance(p_args.get("tasks"), list):
        for tk in p_args["tasks"]:
            if isinstance(tk, dict) and tk.get("profile_id") is not None:
                orig_t = tk.get("profile_id")
                res_t = resolve_profile_ref(orig_t, pinned_profile_ids=pinned_profile_ids)
                if res_t != orig_t:
                    tk["profile_id"] = res_t
                    changed = True
    return changed


def _result_indicates_failure(tool_name: str, result: Any) -> tuple[bool, str]:
    """Check structured tool payloads honestly so silent failures never show green checkmarks."""
    if not isinstance(result, dict):
        return False, ""
    if result.get("ok") is False:
        return True, str(result.get("error") or result.get("message") or "")
    if result.get("error"):
        return True, str(result.get("error"))
    if tool_name == "batch_dispatch_windows":
        total = int(result.get("total") or 0)
        ok_cnt = int(result.get("ok") or 0)
        if total > 0 and ok_cnt == 0:
            return True, "所有窗口并发任务均失败"
    elif tool_name == "batch_launch_profiles":
        total = int(result.get("total") or 0)
        launched = int(result.get("launched") or 0)
        if total > 0 and launched == 0:
            return True, "所有窗口启动均失败"
    elif tool_name == "compare_windows_snapshots":
        wins = result.get("windows")
        if isinstance(wins, list) and wins and int(result.get("pages_read") or 0) == 0:
            return True, "未能读取任何窗口页面"
    return False, ""


def _safe_describe_tool_call(tool_name: str, args: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None]:
    try:
        return describe_tool_call(tool_name, args)
    except Exception:  # noqa: BLE001
        return (tool_name or "工具调用", "", None)


def _safe_gate_chip(tool_name: str, args: dict[str, Any]) -> str:
    try:
        return _summarize_gate_chip(tool_name, args)
    except Exception:  # noqa: BLE001
        return "执行窗口操作"


def _failure_signature(tool_name: str, raw_args: Any) -> str:
    try:
        parsed, _ = _parse_tool_args_object(raw_args)
        norm = json.dumps(parsed, ensure_ascii=False, sort_keys=True) if parsed else str(raw_args or "")
    except Exception:  # noqa: BLE001
        norm = str(raw_args or "")
    digest = hashlib.sha1(norm.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{tool_name}:{digest}"


def _ensure_unique_tool_call_ids(
    assistant_msg: dict[str, Any], existing_messages: list[dict[str, Any]]
) -> None:
    """Guarantee every `tool_calls[i].id` is unique across the session (rewriting colliding `call_0` from Ollama/relays)."""
    tcs = assistant_msg.get("tool_calls")
    if not isinstance(tcs, list) or not tcs:
        return
    used_ids: set[str] = set()
    for m in existing_messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool" and m.get("tool_call_id"):
            used_ids.add(str(m["tool_call_id"]))
        elif m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            for prev_tc in m["tool_calls"]:
                if isinstance(prev_tc, dict) and prev_tc.get("id"):
                    used_ids.add(str(prev_tc["id"]))
    renamed: dict[str, str] = {}
    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        orig_id = str(tc.get("id") or "").strip() or f"call_{uuid.uuid4().hex[:8]}"
        new_id = orig_id
        while new_id in used_ids:
            new_id = f"{orig_id}_{uuid.uuid4().hex[:6]}"
        used_ids.add(new_id)
        if new_id != orig_id:
            tc["id"] = new_id
            renamed[orig_id] = new_id
    if not renamed:
        return
    ctx = assistant_msg.get("_chat_context")
    if isinstance(ctx, dict) and isinstance(ctx.get("signatures"), dict):
        ctx["signatures"] = {renamed.get(k, k): v for k, v in ctx["signatures"].items()}
    anth = assistant_msg.get("_anthropic_context")
    if isinstance(anth, dict) and isinstance(anth.get("blocks"), list):
        for blk in anth["blocks"]:
            if isinstance(blk, dict) and blk.get("type") == "tool_use" and blk.get("id") in renamed:
                blk["id"] = renamed[blk["id"]]
    resp_ctx = assistant_msg.get("_responses")
    if isinstance(resp_ctx, dict) and isinstance(resp_ctx.get("output"), list):
        for item in resp_ctx["output"]:
            if isinstance(item, dict) and item.get("type") == "function_call" and item.get("call_id") in renamed:
                item["call_id"] = renamed[item["call_id"]]


_MAX_IN_TURN_UI_EVENTS = 120
_LIVE_REPLAY_KEEP_TAIL = 16


def _slim_ui_event_for_ram(ev: dict[str, Any]) -> dict[str, Any]:
    """Strip heavy base64 screenshots/raw scrape blobs from in-memory ui_events during long runs."""
    copy_ev = {k: v for k, v in ev.items() if k not in ("preview_image", "window_frames")}
    if isinstance(copy_ev.get("card"), dict):
        card_copy = {ck: cv for ck, cv in copy_ev["card"].items() if ck not in ("screenshot", "raw")}
        if "items" in card_copy and isinstance(card_copy["items"], list):
            card_copy["items"] = [
                {ik: iv for ik, iv in it.items() if ik != "preview_image"}
                if isinstance(it, dict)
                else it
                for it in card_copy["items"]
            ]
        if "rows" in card_copy and isinstance(card_copy["rows"], list) and len(card_copy["rows"]) > 25:
            card_copy["rows"] = card_copy["rows"][:25]
            card_copy["rows_truncated_in_history"] = True
        copy_ev["card"] = card_copy
    return copy_ev


def _append_bounded_ui_event(sess: AgentSession, ev: dict[str, Any]) -> None:
    sess.ui_events.append(_slim_ui_event_for_ram(ev))
    if len(sess.ui_events) > _MAX_IN_TURN_UI_EVENTS:
        del sess.ui_events[: len(sess.ui_events) - _MAX_IN_TURN_UI_EVENTS]


def _prune_old_live_fields(messages: list[dict[str, Any]]) -> None:
    """Drop multi-MB provider replay blobs from older messages in RAM during long runs."""
    cutoff = len(messages) - _LIVE_REPLAY_KEEP_TAIL
    if cutoff <= 0:
        return
    for msg in messages[:cutoff]:
        if isinstance(msg, dict):
            for k in LIVE_FIELDS:
                msg.pop(k, None)


def _invoke_completion_fn(
    completion_fn: Callable[..., Iterator[dict[str, Any]]],
    messages: list[dict[str, Any]],
    *,
    model: str,
    api_key: str,
    cancel_event: threading.Event,
    reasoning_effort: str,
) -> Iterator[dict[str, Any]]:
    """Invoke completion_fn passing reasoning_effort only when its signature accepts it."""
    kwargs: dict[str, Any] = {"model": model, "api_key": api_key, "cancel_event": cancel_event}
    try:
        sig = inspect.signature(completion_fn)
        accepts_effort = "reasoning_effort" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_effort = False
    if accepts_effort:
        kwargs["reasoning_effort"] = reasoning_effort
    return completion_fn(messages, **kwargs)


_PROFILE_STATE_MUTATING_TOOLS = frozenset({
    "launch_profile",
    "batch_launch_profiles",
    "stop_profile",
    "create_profile",
    "save_window_memory",
    "assign_profile_proxy",
})


class _AgentExecutorMixin:
    """Orchestration loop and concurrent tool-batch execution mixin."""

    def _drive_loop(
        self,
        sess: AgentSession,
        *,
        mode: str,
        model: str,
        api_key: str,
        completion_fn: Callable[..., Iterator[dict[str, Any]]],
        cancel_ev: threading.Event | None = None,
        max_rounds: int | None = None,
        start_round: int = 0,
    ) -> Iterator[str]:
        ev_flag = cancel_ev or sess.cancel_event
        raw_rounds = (
            max_rounds
            if max_rounds is not None
            else (
                sess.max_tool_rounds
                if sess.max_tool_rounds is not None
                else db.get_setting(SETTING_MAX_TOOL_ROUNDS, DEFAULT_MAX_TOOL_ROUNDS)
            )
        )
        max_rounds = normalize_max_tool_rounds(raw_rounds, default=DEFAULT_MAX_TOOL_ROUNDS)
        raw_effort = (
            sess.reasoning_effort
            if sess.reasoning_effort is not None
            else db.get_setting(SETTING_REASONING_EFFORT, DEFAULT_REASONING_EFFORT)
        )
        reasoning_effort = normalize_reasoning_effort(raw_effort, default=DEFAULT_REASONING_EFFORT)
        eff_start_round = max(0, int(start_round or 0))
        target_info = resolve_model_target(model, fallback_api_key=api_key)
        vision_support = agent_vision.model_vision_support(target_info["provider"], target_info["model"])
        vision_model_label = f"{target_info['provider_name']} / {target_info['model']}"
        vision_cache_key = (target_info["provider"], target_info["model"])
        vision_fallback_disabled = vision_cache_key in sess.vision_disabled_models
        vision_notice_sent = False
        # Cache system_msg for the duration of this turn (rebuilding only if touched_profile_ids grows
        # or a profile-state tool mutates running/stopped/created windows).
        cached_sys_msg: dict[str, Any] | None = None
        cached_touched_snapshot: frozenset[str] = frozenset(sess.touched_profile_ids)
        recent_fail_window: deque[tuple[str, str]] = deque(maxlen=12)
        last_stall_sig = ""
        stall_streak = 0
        exhausted_rounds = max_rounds > 0
        is_cloud_turn = not is_local_llm_url(target_info["base_url"])
        started_msg_count = len(sess.messages)
        appended_assistant_in_turn = False
        try:
            round_idx = eff_start_round
            while max_rounds == 0 or round_idx < max_rounds:
                if sess.pause_event.is_set():
                    sess.pause_event.clear()
                    tk_ev = self._build_takeover_confirm_event(
                        sess, mode=mode, model=model, round_num=round_idx, max_rounds=max_rounds
                    )
                    self._persist_session(sess)
                    yield _sse(tk_ev)
                    yield _sse({"type": "done", "awaiting_confirm": True})
                    return
                if ev_flag.is_set():
                    raise AgentError("已停止当前任务")

                if len(sess.messages) > 24:
                    _prune_old_live_fields(sess.messages)

                cur_touched = frozenset(sess.touched_profile_ids)
                if cur_touched != cached_touched_snapshot:
                    cached_sys_msg = None
                    cached_touched_snapshot = cur_touched

                scoped_msgs = _hook("build_scoped_llm_messages", build_scoped_llm_messages)(
                    sess.messages_for_model(),
                    pinned_profile_ids=sess.pinned_profile_ids,
                    touched_profile_ids=sess.touched_profile_ids,
                    workspace=sess.workspace,
                    attached_endpoints=sess.attached_endpoints,
                    cached_system_msg=cached_sys_msg,
                )
                if cached_sys_msg is None and scoped_msgs and scoped_msgs[0].get("role") == "system":
                    cached_sys_msg = scoped_msgs[0]

                vision_enabled = (vision_support != "no") and (not vision_fallback_disabled)
                wire_msgs, vision_meta = agent_vision.hydrate_messages_for_wire(
                    scoped_msgs,
                    vision_enabled=vision_enabled,
                    model_label=vision_model_label,
                    tool_images=sess.tool_vision_images,
                )

                if (
                    (vision_meta["latest_has_images"] or vision_meta["latest_has_tool_images"])
                    and not vision_enabled
                    and not vision_notice_sent
                ):
                    notice_source = "attachment" if vision_meta["latest_has_images"] else "screenshot"
                    notice_ev = {
                        "type": "notice",
                        "code": "VISION_UNSUPPORTED",
                        "level": "warn",
                        "message": agent_vision.build_vision_unsupported_notice(
                            target_info["model"], target_info["provider_name"], source=notice_source
                        ),
                    }
                    sess.ui_events.append(notice_ev)
                    yield _sse(notice_ev)
                    vision_notice_sent = True
                elif (
                    vision_enabled
                    and vision_meta["latest_has_images"]
                    and vision_meta["failed_images"] > 0
                    and vision_meta["hydrated_images"] == 0
                    and not vision_notice_sent
                ):
                    notice_ev = {
                        "type": "notice",
                        "code": "VISION_IMAGE_UNREADABLE",
                        "level": "warn",
                        "message": "附带的图片文件无法读取或格式已损坏，本次将以纯文本方式继续对话。",
                    }
                    sess.ui_events.append(notice_ev)
                    yield _sse(notice_ev)
                    vision_notice_sent = True

                assistant_msg: dict[str, Any] | None = None
                emitted_committed = False
                round_reasoning: list[str] = []
                try:
                    for ev in _invoke_completion_fn(
                        completion_fn,
                        wire_msgs,
                        model=model,
                        api_key=api_key,
                        cancel_event=ev_flag,
                        reasoning_effort=reasoning_effort,
                    ):
                        if ev["type"] == "_assistant_done":
                            assistant_msg = ev["message"]
                            emitted_committed = True
                        else:
                            if ev["type"] == "reasoning":
                                if ev.get("delta"):
                                    round_reasoning.append(str(ev["delta"]))
                            else:
                                emitted_committed = True
                            yield _sse(ev)
                except AgentError as exc:
                    if (
                        not emitted_committed
                        and vision_enabled
                        and vision_meta["hydrated_images"] > 0
                        and agent_vision.is_vision_unsupported_error(str(exc))
                    ):
                        vision_fallback_disabled = True
                        sess.vision_disabled_models.add(vision_cache_key)
                        round_reasoning.clear()
                        if not vision_notice_sent:
                            notice_source = (
                                "screenshot"
                                if (not vision_meta["latest_has_images"] and vision_meta["hydrated_tool_images"] > 0)
                                else "attachment"
                            )
                            notice_ev = {
                                "type": "notice",
                                "code": "VISION_UNSUPPORTED",
                                "level": "warn",
                                "message": agent_vision.build_vision_unsupported_notice(
                                    target_info["model"], target_info["provider_name"], source=notice_source
                                ),
                            }
                            _append_bounded_ui_event(sess, notice_ev)
                            yield _sse(notice_ev)
                            vision_notice_sent = True
                        fallback_msgs, _ = agent_vision.hydrate_messages_for_wire(
                            scoped_msgs,
                            vision_enabled=False,
                            model_label=vision_model_label,
                            tool_images=sess.tool_vision_images,
                        )
                        for ev in _invoke_completion_fn(
                            completion_fn,
                            fallback_msgs,
                            model=model,
                            api_key=api_key,
                            cancel_event=ev_flag,
                            reasoning_effort=reasoning_effort,
                        ):
                            if ev["type"] == "_assistant_done":
                                assistant_msg = ev["message"]
                            else:
                                if ev["type"] == "reasoning" and ev.get("delta"):
                                    round_reasoning.append(str(ev["delta"]))
                                yield _sse(ev)
                    else:
                        if sess.pause_event.is_set():
                            sess.pause_event.clear()
                            tk_ev = self._build_takeover_confirm_event(
                                sess, mode=mode, model=model, round_num=round_idx, max_rounds=max_rounds
                            )
                            self._persist_session(sess)
                            yield _sse(tk_ev)
                            yield _sse({"type": "done", "awaiting_confirm": True})
                            return
                        raise

                if sess.pause_event.is_set():
                    sess.pause_event.clear()
                    tk_ev = self._build_takeover_confirm_event(
                        sess, mode=mode, model=model, round_num=round_idx, max_rounds=max_rounds
                    )
                    self._persist_session(sess)
                    yield _sse(tk_ev)
                    yield _sse({"type": "done", "awaiting_confirm": True})
                    return

                if assistant_msg is None:
                    exhausted_rounds = False
                    break
                _ensure_unique_tool_call_ids(assistant_msg, sess.messages)
                sess.messages.append(assistant_msg)
                appended_assistant_in_turn = True
                if round_reasoning:
                    r_txt = "".join(round_reasoning).strip()
                    if r_txt:
                        _append_bounded_ui_event(sess, {"type": "reasoning", "text": r_txt[:6000]})
                if assistant_msg.get("content"):
                    _append_bounded_ui_event(sess, {
                        "type": "bot_text",
                        "text": assistant_msg["content"],
                        "ts": db.now(),
                        "model": model,
                    })

                tool_calls = assistant_msg.get("tool_calls") or []
                if not tool_calls:
                    exhausted_rounds = False
                    break

                prev_msg_count = len(sess.messages)
                paused = yield from self._execute_tool_batch(
                    sess,
                    tool_calls,
                    mode=mode,
                    model=model,
                    approved_call_ids=set(),
                    cancel_ev=ev_flag,
                    round_num=round_idx + 1,
                    max_rounds=max_rounds,
                    is_cloud_llm=is_cloud_turn,
                )
                if paused:
                    self._persist_session(sess)
                    yield _sse({"type": "done", "awaiting_confirm": True})
                    return

                if any(str((tc.get("function") or {}).get("name") or "") in _PROFILE_STATE_MUTATING_TOOLS for tc in tool_calls):
                    cached_sys_msg = None

                # Sliding-window repeated identical failure detector (not reset by read-only observe steps)
                new_tool_msgs = sess.messages[prev_msg_count:]
                batch_sig_parts: list[str] = []
                batch_tools: list[str] = []
                all_failed = bool(new_tool_msgs)
                any_action_succeeded = False
                for tc, tm in zip(tool_calls, new_tool_msgs):
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    batch_tools.append(fn_name)
                    try:
                        parsed_res = json.loads(str(tm.get("content") or "{}"))
                    except Exception:  # noqa: BLE001
                        parsed_res = {}
                    is_err, _ = _result_indicates_failure(fn_name, parsed_res)
                    if not is_err:
                        all_failed = False
                        if fn_name not in _NON_RESETTING_OBSERVE_TOOLS and fn_name not in READ_ONLY_TOOLS:
                            any_action_succeeded = True
                    else:
                        batch_sig_parts.append(_failure_signature(fn_name, fn.get("arguments")))
                if all_failed and batch_sig_parts:
                    cur_sig = "|".join(batch_sig_parts)
                    is_wait_only = all(t == "wait_for_page" for t in batch_tools)
                    recent_fail_window.append((cur_sig, "wait" if is_wait_only else "other"))
                    repeat_fail_count = sum(1 for sig, _ in recent_fail_window if sig == cur_sig)
                    halt_threshold = 4 if is_wait_only else 3
                    if repeat_fail_count == 2 and new_tool_msgs:
                        # Inject recovery hint into the latest tool message so the model tries a new approach.
                        try:
                            last_obj = json.loads(str(sess.messages[-1]["content"]))
                            if isinstance(last_obj, dict):
                                last_obj["_loop_hint"] = (
                                    "检测到连续重复执行相同失败操作，请勿原样重试；请先调用 snapshot_page 检查当前页面状态，或换一种操作方式并向用户说明原因。"
                                )
                                sess.messages[-1]["content"] = json.dumps(last_obj, ensure_ascii=False)
                        except Exception:  # noqa: BLE001
                            pass
                    elif repeat_fail_count >= halt_threshold:
                        exhausted_rounds = False
                        stop_txt = "检测到连续多次重复执行相同失败操作，已自动中止循环。请查看上方失败步骤，或补充说明后继续。"
                        sess.messages.append({"role": "assistant", "content": stop_txt})
                        sess.ui_events.append({"type": "bot_text", "text": stop_txt})
                        yield _sse({"type": "text", "delta": stop_txt})
                        break
                elif any_action_succeeded:
                    recent_fail_window.clear()

                # Consecutive identical no-progress stall guard (protects unlimited-rounds mode from
                # spinning forever when a model repeatedly calls the exact same tool with unchanged output).
                if not all_failed and new_tool_msgs:
                    stall_parts: list[str] = []
                    for tc, tm in zip(tool_calls, new_tool_msgs):
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "")
                        res_raw = str(tm.get("content") or "")
                        res_hash = hashlib.sha1(res_raw.encode("utf-8", errors="replace")).hexdigest()[:12]
                        stall_parts.append(f"{_failure_signature(fn_name, fn.get('arguments'))}={res_hash}")
                    stall_sig = "|".join(stall_parts)
                    if stall_sig and stall_sig == last_stall_sig:
                        stall_streak += 1
                    else:
                        last_stall_sig = stall_sig
                        stall_streak = 1
                    if stall_streak == 4:
                        try:
                            last_obj = json.loads(str(sess.messages[-1]["content"]))
                            if isinstance(last_obj, dict):
                                last_obj["_loop_hint"] = (
                                    "检测到连续 4 次执行完全相同的工具调用且返回结果没有任何变化，请勿原地重复，请更换操作策略或总结当前结果回复用户。"
                                )
                                sess.messages[-1]["content"] = json.dumps(last_obj, ensure_ascii=False)
                        except Exception:  # noqa: BLE001
                            pass
                    elif stall_streak >= 6:
                        exhausted_rounds = False
                        stop_txt = "检测到连续多次重复执行完全相同的操作且页面/结果无任何变化，已自动中止死循环保护。请查看上方步骤或补充指令后继续。"
                        sess.messages.append({"role": "assistant", "content": stop_txt})
                        _append_bounded_ui_event(sess, {"type": "bot_text", "text": stop_txt})
                        yield _sse({"type": "text", "delta": stop_txt})
                        break
                else:
                    last_stall_sig = ""
                    stall_streak = 0

                round_idx += 1

            if exhausted_rounds and max_rounds > 0:
                cap_txt = f"本轮已达到最大工具执行轮次（{max_rounds} 轮），已暂停继续自动执行。如需接着完成剩余步骤，请点击下方「继续执行」或回复「继续」。"
                sess.messages.append({"role": "assistant", "content": cap_txt})
                _append_bounded_ui_event(sess, {"type": "bot_text", "text": cap_txt})
                yield _sse({"type": "text", "delta": cap_txt})
                limit_notice = {
                    "type": "notice",
                    "code": "MAX_ROUNDS_REACHED",
                    "level": "warn",
                    "max_rounds": max_rounds,
                    "message": f"已达单轮工具上限（{max_rounds} 轮），可直接一键继续或在设置中调高/改为无限轮。",
                }
                _append_bounded_ui_event(sess, limit_notice)
                yield _sse(limit_notice)

            if len(sess.messages) > 24:
                _prune_old_live_fields(sess.messages)
            self._persist_session(sess)
            yield _sse({"type": "done", "awaiting_confirm": False})
            if completion_fn is stream_deepseek_completion and api_key:
                _hook("maybe_schedule_post_turn_sop_distill", maybe_schedule_post_turn_sop_distill)(
                    list(sess.messages),
                    api_key=api_key,
                    model=model,
                    run_async=True,
                )
        except GeneratorExit:
            if not appended_assistant_in_turn and len(sess.messages) == started_msg_count and sess.messages and sess.messages[-1].get("role") == "user":
                sess.messages.pop()
            if sess.pending is None:
                sess.messages = _sanitize_tool_call_history(sess.messages)
            self._persist_session(sess)
            raise
        except AgentError as exc:
            if not appended_assistant_in_turn and len(sess.messages) == started_msg_count and sess.messages and sess.messages[-1].get("role") == "user":
                sess.messages.pop()
            if sess.pending is None:
                sess.messages = _sanitize_tool_call_history(sess.messages)
            self._persist_session(sess)
            yield _sse({"type": "error", "code": "AGENT_ERROR", "message": str(exc)})
            yield _sse({"type": "done", "awaiting_confirm": False})
        except Exception as exc:  # noqa: BLE001
            if not appended_assistant_in_turn and len(sess.messages) == started_msg_count and sess.messages and sess.messages[-1].get("role") == "user":
                sess.messages.pop()
            if sess.pending is None:
                sess.messages = _sanitize_tool_call_history(sess.messages)
            self._persist_session(sess)
            yield _sse({"type": "error", "code": "INTERNAL_ERROR", "message": f"执行异常：{exc}"})
            yield _sse({"type": "done", "awaiting_confirm": False})
        finally:
            if sess.pending is None:
                sess.skill_documents.clear()
                sess.requested_skill = None

    def _preposition_publish_cursors(
        self,
        remaining_calls: list[dict[str, Any]],
        *,
        input_mode: str = "auto",
        active_targets: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Concurrently glide real CDP cursors onto target buttons before pausing at a publish gate."""
        hover_targets: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        t_map = active_targets or {}
        for tc in remaining_calls:
            fn = tc.get("function") or {}
            t_name = str(fn.get("name") or "")
            args, _ = _parse_tool_args_object(fn.get("arguments"))
            if t_name == "click_element":
                pid = str(args.get("profile_id") or "").strip()
                sel = str(args.get("selector") or "").strip()
                tid = str(args.get("target_id") or "").strip() or str(t_map.get(pid) or "")
                if pid and sel and pid not in seen:
                    seen.add(pid)
                    hover_targets.append((pid, sel, tid))
            elif t_name == "batch_dispatch_windows" and isinstance(args.get("tasks"), list):
                for task in args["tasks"]:
                    if isinstance(task, dict):
                        pid = str(task.get("profile_id") or "").strip()
                        sel = str(task.get("click_selector") or "").strip()
                        tid = str(task.get("target_id") or "").strip() or str(t_map.get(pid) or "")
                        if pid and sel and pid not in seen:
                            seen.add(pid)
                            hover_targets.append((pid, sel, tid))
        if not hover_targets:
            return ([], {})

        def _hover_one(item: tuple[str, str, str]) -> tuple[dict[str, Any] | None, tuple[str, dict[str, Any]] | None]:
            pid, sel, tid = item
            try:
                pdir = _hook("_running_profile_dir", _running_profile_dir)(pid)
                live_view.live_manager.ensure_passive_ready(pid, pdir, wait_client_ms=80)
                hover_kw: dict[str, Any] = {"selector": sel, "humanize_input": input_mode, "speed": 1.25}
                if tid:
                    hover_kw["target_id"] = tid
                cdp.hover(pdir, **hover_kw)
                cap_fn = _hook("_capture_preview_jpeg", _capture_preview_jpeg)
                snap = cap_fn(pid, target_id=tid) if tid else cap_fn(pid)
                prof_pub = _strip_dir(_hook("_profile_brief", _profile_brief)(pid))
                cur = live_view.live_manager.get_last_cursor(pid)
                fr = {"profile": prof_pub, "preview_image": snap} if (snap and prof_pub) else None
                return (fr, (pid, cur) if cur else None)
            except Exception:  # noqa: BLE001
                return (None, None)

        with ThreadPoolExecutor(max_workers=min(4, len(hover_targets))) as pool:
            out = list(pool.map(_hover_one, hover_targets))

        frames = [f for f, _ in out if f is not None]
        cursors = {c[0]: c[1] for _, c in out if c is not None}
        return (frames, cursors)

    @staticmethod
    def _safe_args_preview(args: dict[str, Any]) -> dict[str, Any]:
        """Sanitize tool call arguments for collapsible UI inspection (redacts secrets & truncates bulk text)."""
        secret_keys = {"password", "pass", "api_key", "token", "secret", "totp_secret", "_cancel_event"}
        out: dict[str, Any] = {}
        for k, v in (args or {}).items():
            kl = str(k).lower()
            if kl in secret_keys or kl.startswith("_"):
                continue
            if any(s in kl for s in ("password", "secret", "token", "api_key")):
                out[str(k)] = "***"
            elif isinstance(v, str):
                out[str(k)] = v if len(v) <= 220 else (v[:217] + "…")
            elif isinstance(v, list):
                out[str(k)] = f"[{len(v)} items]" if len(v) > 8 else v
            elif isinstance(v, dict):
                out[str(k)] = {dk: ("***" if "pass" in str(dk).lower() else dv) for dk, dv in list(v.items())[:10]}
            else:
                out[str(k)] = v
        return out

    def _execute_tool_batch(
        self,
        sess: AgentSession,
        tool_calls: list[dict[str, Any]],
        *,
        mode: str,
        model: str,
        approved_call_ids: set[str] | None = None,
        cancel_ev: threading.Event | None = None,
        round_num: int = 0,
        max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        is_cloud_llm: bool | None = None,
    ) -> Iterator[str]:
        ev_flag = cancel_ev or sess.cancel_event
        approved_set = approved_call_ids or set()
        answered_ids: set[str] = set()
        paused_for_confirm = False
        completed_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

        def _record_member_outcome(m: dict[str, Any], out_i: dict[str, Any]) -> None:
            cid = m["call_id"]
            if cid in answered_ids:
                return
            if (
                (m["tool"] == "screenshot_page" and out_i["ok"] and out_i.get("preview_image"))
                or (
                    m["tool"] == "run_scrape"
                    and isinstance(out_i.get("card"), dict)
                    and out_i["card"].get("screenshot")
                    and isinstance(out_i.get("result"), dict)
                    and out_i["result"].get("diagnosis_required")
                )
            ):
                raw_img = str(
                    out_i.get("preview_image")
                    or (out_i["card"].get("screenshot") if isinstance(out_i.get("card"), dict) else "")
                    or ""
                )
                prof_meta = out_i.get("profile") or m["public_prof"] or {}
                prof_label = str(
                    (prof_meta.get("name") if isinstance(prof_meta, dict) else "")
                    or m["args"].get("profile_id")
                    or ""
                ).strip()
                prepared = agent_vision.prepare_data_url_for_vision(
                    raw_img,
                    label=prof_label or "screenshot",
                    asset_id=cid,
                )
                if prepared is not None:
                    sess.tool_vision_images[cid] = prepared
                    while len(sess.tool_vision_images) > 6:
                        oldest_key = next(iter(sess.tool_vision_images))
                        sess.tool_vision_images.pop(oldest_key, None)
            result = out_i["result"]
            if m["tool"] == "load_skill" and isinstance(result, dict) and result.get("source") == "local":
                sess.skill_documents[cid] = json.dumps(result, ensure_ascii=False)
                result = {"name": result["name"], "source": "local", "reload_required": True}
            sess.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": cid,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
            answered_ids.add(cid)
            _append_bounded_ui_event(
                sess,
                {
                    "type": "step",
                    "tool": m["tool"],
                    "ok": out_i["ok"],
                    "title": m["title"],
                    "summary": out_i["summary"],
                    "card": out_i["card"],
                },
            )
            db.log("agent.tool", m["prof"]["id"] if m["prof"] else None, {"tool": m["tool"], "ok": out_i["ok"]})

        # Pre-parse tool call specs once
        _forced_input_tools = {
            "type_text_human", "click_element", "scroll_page",
            "press_key", "run_browser_steps", "batch_dispatch_windows",
        }
        forced_input = sess.input_mode if sess.input_mode in ("fast", "human") else ""
        parsed_specs: list[dict[str, Any]] = []
        for idx, tc in enumerate(tool_calls):
            fn = tc.get("function") or {}
            t_name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            p_args, parse_error = _parse_tool_args_object(raw_args)
            if not parse_error:
                norm_changed = _normalize_tool_profile_args(t_name, p_args, pinned_profile_ids=sess.pinned_profile_ids)
                # Only update tc.function.arguments when a profile ref actually changed,
                # keeping exact original wire JSON intact for provider KV-prefix cache hits.
                if norm_changed and isinstance(fn, dict) and p_args:
                    fn["arguments"] = json.dumps(p_args, ensure_ascii=False)
            if forced_input and t_name in _forced_input_tools:
                p_args.pop("humanize", None)
                p_args["input_mode"] = forced_input
                if t_name == "run_browser_steps" and isinstance(p_args.get("steps"), list):
                    p_args["steps"] = [
                        {**{k: v for k, v in st.items() if k != "humanize"}, "input_mode": forced_input}
                        if isinstance(st, dict) else st
                        for st in p_args["steps"]
                    ]
                elif t_name == "batch_dispatch_windows" and isinstance(p_args.get("tasks"), list):
                    p_args["tasks"] = [
                        {**{k: v for k, v in tk.items() if k != "humanize"}, "input_mode": forced_input}
                        if isinstance(tk, dict) else tk
                        for tk in p_args["tasks"]
                    ]
            call_id = str(tc.get("id") or f"call_{idx}")
            if t_name == "run_scrape" and not p_args.get("profile") and not p_args.get("new_window"):
                if sess.scrape_window:
                    p_args["profile"] = sess.scrape_window  # reuse this conversation's chosen collection window
                    if sess.scrape_allow_ops:
                        p_args["allow_account_window"] = True
                else:
                    allowed = _scrape_allowed_window()
                    if allowed:
                        p_args["profile"] = allowed["name"]  # 允许完全使用: no card, no question
                        p_args["allow_account_window"] = True
            target_pids = _extract_target_profile_ids(t_name, p_args)
            parsed_specs.append(
                {
                    "idx": idx,
                    "tc": tc,
                    "call_id": call_id,
                    "parse_error": parse_error,
                    "tool": t_name,
                    "args": p_args,
                    "pids": target_pids,
                }
            )

        try:
            pos = 0
            n_total = len(parsed_specs)
            while pos < n_total:
                if sess.pause_event.is_set():
                    sess.pause_event.clear()
                    for rem_spec in parsed_specs[pos:]:
                        cid = rem_spec["call_id"]
                        if cid not in answered_ids:
                            sess.messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": cid,
                                    "content": json.dumps(
                                        {
                                            "paused_for_human_takeover": True,
                                            "message": "用户主动接管了浏览器窗口，AI 已暂停。待用户交还控制权后请先调用 snapshot_page 确认最新页面状态。",
                                        },
                                        ensure_ascii=False,
                                    ),
                                }
                            )
                            answered_ids.add(cid)
                    paused_for_confirm = True
                    yield _sse(
                        self._build_takeover_confirm_event(
                            sess, mode=mode, model=model, round_num=round_num, max_rounds=max_rounds
                        )
                    )
                    return True
                if ev_flag.is_set():
                    raise AgentError("已手动停止当前任务")

                spec = parsed_specs[pos]
                t_name = spec["tool"]
                parsed_args = spec["args"]
                call_id = spec["call_id"]
                target_pids = spec["pids"]
                sess.touched_profile_ids.update(target_pids)

                if t_name == "run_scrape" and call_id not in approved_set and _scrape_needs_window_choice(parsed_args, sess):
                    cards, default_id = _scrape_gate_cards()
                    remaining = [s_["tc"] for s_ in parsed_specs[pos:]]
                    confirm_id = f"cfm_{uuid.uuid4().hex[:10]}"
                    question = "采集前请选择要使用的窗口（选定后本次对话内不再询问）："
                    sess.pending = PendingConfirmation(
                        confirm_id=confirm_id,
                        confirm_kind="scrape_window",
                        mode=mode,
                        model=model,
                        remaining_calls=remaining,
                        profile=cards[0] if cards else None,
                        profiles=cards,
                        actions=[],
                        question=question,
                        allow_multiple=False,
                        default_id=default_id,
                        round_num=round_num,
                        max_rounds=max_rounds,
                    )
                    paused_for_confirm = True
                    yield _sse(
                        {
                            "type": "confirm_required",
                            "confirm_id": confirm_id,
                            "confirm_kind": "scrape_window",
                            "question": question,
                            "allow_multiple": False,
                            "default_id": default_id,
                            "profile": cards[0] if cards else None,
                            "profiles": cards,
                            "actions": [],
                            "editable_drafts": [],
                        }
                    )
                    return True

                trusted_pids = sess.approved_profiles_in_turn | sess.approved_profiles_in_session
                with bind_active_tool_context(
                    session_id=sess.session_id,
                    active_target_by_profile=sess.active_target_by_profile,
                    is_cloud_llm=is_cloud_llm,
                ):
                    gate_kind = (
                        None
                        if (call_id in approved_set or spec.get("parse_error"))
                        else _needs_confirmation(mode, t_name, parsed_args, trusted_pids)
                    )
                if gate_kind is not None:
                    remaining = [s["tc"] for s in parsed_specs[pos:]]
                    confirm_id = f"cfm_{uuid.uuid4().hex[:10]}"

                    if gate_kind == "takeover":
                        tk_pid = str(parsed_args.get("profile_id") or (target_pids[0] if target_pids else "")).strip()
                        tk_reason = str(parsed_args.get("reason") or "页面需要人工操作（如验证码、扫码登录或二次验证）").strip()
                        tk_instr = str(parsed_args.get("instructions") or "").strip()
                        paused_for_confirm = True
                        yield _sse(
                            self._build_takeover_confirm_event(
                                sess,
                                mode=mode,
                                model=model,
                                profile_id=tk_pid,
                                reason=tk_reason,
                                instructions=tk_instr,
                                remaining_calls=remaining,
                                round_num=round_num,
                                max_rounds=max_rounds,
                            )
                        )
                        return True

                    if gate_kind == "picker":
                        cand_ids = target_pids
                        cand_profs = [p for pid in cand_ids if (p := _strip_dir(_hook("_profile_brief", _profile_brief)(pid))) is not None]
                        if not cand_profs:
                            cand_profs = [_strip_dir(x) for x in _ordered_profiles_with_seq()[:12]]
                        question = str(parsed_args.get("question") or "请勾选本次要操作的浏览器账号窗口：")
                        allow_multi = coerce_bool(parsed_args.get("allow_multiple"), True)
                        sess.pending = PendingConfirmation(
                            confirm_id=confirm_id,
                            confirm_kind="picker",
                            mode=mode,
                            model=model,
                            remaining_calls=remaining,
                            profile=cand_profs[0] if cand_profs else None,
                            profiles=cand_profs,
                            actions=[],
                            question=question,
                            allow_multiple=allow_multi,
                            round_num=round_num,
                            max_rounds=max_rounds,
                        )
                        paused_for_confirm = True
                        yield _sse(
                            {
                                "type": "confirm_required",
                                "confirm_id": confirm_id,
                                "confirm_kind": "picker",
                                "question": question,
                                "allow_multiple": allow_multi,
                                "profile": cand_profs[0] if cand_profs else None,
                                "profiles": cand_profs,
                                "actions": [],
                                "editable_drafts": [],
                            }
                        )
                        return True

                    actions_preview: list[dict[str, Any]] = []
                    collected_profs: list[dict[str, Any]] = []
                    seen_pids: set[str] = set()
                    for rem_spec in parsed_specs[pos:]:
                        r_name = rem_spec["tool"]
                        r_args = rem_spec["args"]
                        r_pids = rem_spec["pids"]
                        for pid in r_pids:
                            if pid not in seen_pids:
                                seen_pids.add(pid)
                                pb = _strip_dir(_hook("_profile_brief", _profile_brief)(pid))
                                if pb:
                                    collected_profs.append(pb)
                        title, detail, r_prof = _safe_describe_tool_call(r_name, r_args)
                        act_entry: dict[str, Any] = {
                            "call_id": rem_spec["call_id"],
                            "tool": r_name,
                            "title": title,
                            "detail": detail,
                            "chip": _safe_gate_chip(r_name, r_args),
                            "profile": _strip_dir(r_prof),
                        }
                        if r_name == "autofill_login":
                            act_entry["submit"] = coerce_bool(r_args.get("submit"), False)
                        elif r_name == "navigate_page" and r_args.get("url"):
                            act_entry["url"] = str(r_args.get("url"))[:140]
                        elif r_name == "click_element" and r_args.get("selector"):
                            act_entry["selector"] = str(r_args.get("selector"))[:96]
                        extra_args_meta = _describe_tool_call_extra_args(r_name, r_args)
                        if extra_args_meta:
                            act_entry.update(extra_args_meta)
                        actions_preview.append(act_entry)

                    editable_drafts = _extract_editable_drafts(remaining)
                    primary_prof = collected_profs[0] if collected_profs else None
                    gate_frames: list[dict[str, Any]] = []
                    gate_cursors: dict[str, Any] = {}
                    if gate_kind == "publish":
                        gate_frames, gate_cursors = self._preposition_publish_cursors(
                            remaining,
                            input_mode=sess.input_mode,
                            active_targets=sess.active_target_by_profile,
                        )
                        if sess.pause_event.is_set():
                            sess.pause_event.clear()
                            paused_for_confirm = True
                            yield _sse(
                                self._build_takeover_confirm_event(
                                    sess,
                                    mode=mode,
                                    model=model,
                                    remaining_calls=remaining,
                                    round_num=round_num,
                                    max_rounds=max_rounds,
                                )
                            )
                            return True
                        if ev_flag.is_set():
                            raise AgentError("已手动停止当前任务")

                    sess.pending = PendingConfirmation(
                        confirm_id=confirm_id,
                        confirm_kind=gate_kind,
                        mode=mode,
                        model=model,
                        remaining_calls=remaining,
                        profile=primary_prof,
                        profiles=collected_profs,
                        actions=actions_preview,
                        editable_drafts=editable_drafts,
                        round_num=round_num,
                        max_rounds=max_rounds,
                    )
                    paused_for_confirm = True
                    yield _sse(
                        {
                            "type": "confirm_required",
                            "confirm_id": confirm_id,
                            "confirm_kind": gate_kind,
                            "profile": primary_prof,
                            "profiles": collected_profs,
                            "actions": actions_preview,
                            "editable_drafts": editable_drafts,
                            "window_frames": gate_frames,
                            "cursors": gate_cursors,
                        }
                    )
                    return True

                # Group consecutive ready-to-run tool calls targeting DISTINCT profiles into one concurrent wave!
                wave = [spec]
                wave_pids: set[str] = set(target_pids)
                j = pos + 1
                if target_pids:
                    while j < n_total:
                        nxt = parsed_specs[j]
                        nxt_pids = nxt["pids"]
                        if not nxt_pids or not wave_pids.isdisjoint(nxt_pids):
                            break
                        with bind_active_tool_context(
                            session_id=sess.session_id,
                            active_target_by_profile=sess.active_target_by_profile,
                            is_cloud_llm=is_cloud_llm,
                        ):
                            nxt_gate = (
                                None
                                if (nxt["call_id"] in approved_set or nxt.get("parse_error"))
                                else _needs_confirmation(mode, nxt["tool"], nxt["args"], trusted_pids)
                            )
                        if nxt_gate is not None:
                            break
                        wave.append(nxt)
                        wave_pids.update(nxt_pids)
                        sess.touched_profile_ids.update(nxt_pids)
                        j += 1

                # 1) Emit `step_start` for EVERY call in the concurrent wave upfront so all target windows
                #    light up their AI rainbow borders and attach live WebSocket streams simultaneously!
                wave_meta: list[dict[str, Any]] = []
                for w_spec in wave:
                    w_title, w_detail, w_prof = _safe_describe_tool_call(w_spec["tool"], w_spec["args"])
                    w_pub_prof = _strip_dir(w_prof)
                    w_target_profs = [
                        p for pid in w_spec["pids"]
                        if (p := _strip_dir(_hook("_profile_brief", _profile_brief)(pid))) is not None
                    ]
                    meta = {
                        **w_spec,
                        "title": w_title,
                        "detail": w_detail,
                        "prof": w_prof,
                        "public_prof": w_pub_prof,
                    }
                    wave_meta.append(meta)
                    yield _sse(
                        {
                            "type": "step_start",
                            "call_id": w_spec["call_id"],
                            "tool": w_spec["tool"],
                            "title": w_title,
                            "detail": w_detail,
                            "args_preview": self._safe_args_preview(w_spec["args"]),
                            "round": round_num,
                            "max_rounds": max_rounds,
                            "profile": w_pub_prof,
                            "profiles": w_target_profs,
                        }
                    )

                # 2) Execute single call directly or multi-window wave truly concurrently in ThreadPoolExecutor!
                ordered_outcomes: list[dict[str, Any] | None] = [None] * len(wave_meta)

                def _exec_member(w_idx: int, m: dict[str, Any]) -> dict[str, Any]:
                    parse_err = m.get("parse_error")
                    if parse_err:
                        return {
                            "w_idx": w_idx,
                            "ok": False,
                            "result": {"error": parse_err, "code": "JSON_PARSE_ERROR"},
                            "summary": f"参数错误：{parse_err[:80]}",
                            "preview_image": None,
                            "window_frames": [],
                            "cursors": {},
                            "card": None,
                        }
                    try:
                        run_args = (
                            {**m["args"], "_cancel_event": ev_flag}
                            if m["tool"] in ("run_browser_steps", "batch_dispatch_windows")
                            else m["args"]
                        )
                        if m["tool"] == "load_skill":
                            # Ignore any model-supplied opt-in. Only the current user message can grant it.
                            run_args = {**run_args, "_requested_skill": (sess.requested_skill or {}).get("name", "")}
                        with bind_active_tool_context(
                            session_id=sess.session_id,
                            call_id=m["call_id"],
                            active_target_by_profile=sess.active_target_by_profile,
                            is_cloud_llm=is_cloud_llm,
                        ):
                            out = _hook("execute_agent_tool", execute_agent_tool)(m["tool"], run_args)
                        failed, fail_msg = _result_indicates_failure(m["tool"], out.get("result"))
                        return {
                            "w_idx": w_idx,
                            "ok": not failed,
                            "error_detail": fail_msg,
                            "result": out["result"],
                            "summary": out["summary"],
                            "profile": out.get("profile"),
                            "preview_image": out.get("preview_image"),
                            "window_frames": out.get("window_frames") or [],
                            "cursors": out.get("cursors") or {},
                            "card": out.get("card"),
                        }
                    except Exception as exc:  # noqa: BLE001
                        return {
                            "w_idx": w_idx,
                            "ok": False,
                            "result": {"error": str(exc)},
                            "summary": f"失败：{exc}",
                            "preview_image": None,
                            "window_frames": [],
                            "cursors": {},
                            "card": None,
                        }

                if len(wave_meta) == 1:
                    single_out = _exec_member(0, wave_meta[0])
                    ordered_outcomes[0] = single_out
                    m0 = wave_meta[0]
                    completed_outcomes[m0["call_id"]] = (m0, single_out)
                    # Record outcome BEFORE yielding step_done so a client disconnect (GeneratorExit)
                    # never rewrites an already-completed action as cancelled.
                    _record_member_outcome(m0, single_out)
                    yield _sse(
                        {
                            "type": "step_done",
                            "call_id": m0["call_id"],
                            "tool": m0["tool"],
                            "ok": single_out["ok"],
                            "title": m0["title"],
                            "summary": single_out["summary"],
                            "error_detail": (
                                single_out.get("error_detail")
                                or (
                                    str(single_out["result"].get("error") or "")
                                    if (not single_out["ok"] and isinstance(single_out.get("result"), dict))
                                    else ""
                                )
                            ),
                            "profile": single_out.get("profile") or m0["public_prof"],
                            "preview_image": single_out["preview_image"],
                            "window_frames": single_out["window_frames"],
                            "cursors": single_out["cursors"],
                            "card": single_out["card"],
                        }
                    )
                else:
                    done_q: queue.Queue[dict[str, Any]] = queue.Queue()

                    def _worker(w_idx: int, m: dict[str, Any]) -> None:
                        done_q.put(_exec_member(w_idx, m))

                    with ThreadPoolExecutor(max_workers=min(6, len(wave_meta))) as pool:
                        for w_idx, m in enumerate(wave_meta):
                            pool.submit(_worker, w_idx, m)
                        for _ in range(len(wave_meta)):
                            item_out = done_q.get()
                            w_i = item_out["w_idx"]
                            ordered_outcomes[w_i] = item_out
                            mw = wave_meta[w_i]
                            completed_outcomes[mw["call_id"]] = (mw, item_out)
                            yield _sse(
                                {
                                    "type": "step_done",
                                    "call_id": mw["call_id"],
                                    "tool": mw["tool"],
                                    "ok": item_out["ok"],
                                    "title": mw["title"],
                                    "summary": item_out["summary"],
                                    "error_detail": (
                                        item_out.get("error_detail")
                                        or (
                                            str(item_out["result"].get("error") or "")
                                            if (not item_out["ok"] and isinstance(item_out.get("result"), dict))
                                            else ""
                                        )
                                    ),
                                    "profile": item_out.get("profile") or mw["public_prof"],
                                    "preview_image": item_out["preview_image"],
                                    "window_frames": item_out["window_frames"],
                                    "cursors": item_out["cursors"],
                                    "card": item_out["card"],
                                }
                            )

                # 3) Record remaining multi-wave tool results in strict `tool_calls` order
                for w_idx, m in enumerate(wave_meta):
                    out_i = ordered_outcomes[w_idx]
                    if out_i is None:
                        continue
                    _record_member_outcome(m, out_i)

                pos += len(wave_meta)

                if sess.pause_event.is_set():
                    sess.pause_event.clear()
                    for rem_spec in parsed_specs[pos:]:
                        cid = rem_spec["call_id"]
                        if cid not in answered_ids:
                            sess.messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": cid,
                                    "content": json.dumps(
                                        {
                                            "paused_for_human_takeover": True,
                                            "message": "用户主动接管了浏览器窗口，AI 已暂停。待用户交还控制权后请先调用 snapshot_page 确认最新页面状态。",
                                        },
                                        ensure_ascii=False,
                                    ),
                                }
                            )
                            answered_ids.add(cid)
                    paused_for_confirm = True
                    yield _sse(
                        self._build_takeover_confirm_event(
                            sess, mode=mode, model=model, round_num=round_num, max_rounds=max_rounds
                        )
                    )
                    return True

            return False
        finally:
            if not paused_for_confirm:
                for spec in parsed_specs:
                    cid = spec["call_id"]
                    if cid not in answered_ids:
                        if cid in completed_outcomes:
                            m_done, out_done = completed_outcomes[cid]
                            _record_member_outcome(m_done, out_done)
                        else:
                            sess.messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": cid,
                                    "content": json.dumps(
                                        {"cancelled": True, "reason": "当前工具批次已中断"},
                                        ensure_ascii=False,
                                    ),
                                }
                            )


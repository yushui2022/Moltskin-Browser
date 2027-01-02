"""Post-turn non-blocking low-frequency per-window SOP auto-distiller."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import threading
from typing import Any, Callable

import httpx

from . import agent_responses, db
from .agent_memory import _advance_window_sop, get_window_memory
from .agent_providers import (
    _anthropic_messages_url,
    _candidate_openai_chat_urls,
    _candidate_responses_urls,
    _is_local_url,
    _post_limited_openai_chat,
    _should_trust_env,
    resolve_model_target,
)
from .agent_stream import _omits_sampling_temperature
from .agent_tools.common import _hook

SOP_MIN_RPA_STEPS = 3
SOP_COOLDOWN_SECONDS = 6 * 3600  # 6 hours between automatic SOP refreshes per window
SOP_COOLDOWN_RUNS = 5            # or 5 completed multi-step RPA turns since last refresh

_SOP_DISTILL_LOCK = threading.Lock()
_ACTIVE_SOP_DISTILL_PIDS: set[str] = set()
_OBSERVE_ONLY_TRACE_KINDS = frozenset({"snapshot", "scroll", "wait"})


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "on", "y")
    return False


def _batch_step_target_label(
    step: dict[str, Any],
    res_item: dict[str, Any],
    *,
    target_keys: tuple[str, ...] = ("target", "selector"),
    xy_keys: tuple[str, str] = ("x", "y"),
) -> str:
    raw_sel = ""
    for key in target_keys:
        val = str(step.get(key) or "").strip()
        if val:
            raw_sel = val
            break
    res_sel = str(res_item.get("selector") or "").strip()
    if res_sel and not res_sel.startswith(("snap-ref:", "frame-ref:")) and (not raw_sel or raw_sel.startswith("@")):
        sel = res_sel
    else:
        sel = raw_sel
    if not sel and res_sel and not res_sel.startswith(("snap-ref:", "frame-ref:")):
        sel = res_sel
    xk, yk = xy_keys
    if not sel and step.get(xk) is not None and step.get(yk) is not None:
        sel = f"({step.get(xk)}, {step.get(yk)})"
    return sel

SOP_DISTILL_SYSTEM_PROMPT = """你是浏览器自动化标准作业流程（SOP）提炼器。
请根据该指纹浏览器窗口刚刚成功执行的操作轨迹（以及已有旧 SOP，若有），提炼一份供后续 AI 复用的精简「标准操作流程 SOP」。

严格要求：
1. 纯中文纯文本输出，控制在 3～5 行以内（总长不超过 380 字），禁止任何 Emoji、禁止 Markdown 标题（#）与代码块（```）。
2. 只保留可复用的流程骨架，按如下结构组织：
常用入口：<核心后台/功能页 URL>
标准步骤：1. <动作与目标> -> 2. <动作与目标> -> 3. <动作与目标>
元素与注意：<有效选择器特征、前置点击要求或避坑提示>
3. 严禁记录账号密码、验证码、Token，也不要抄录某一次具体的贴文正文；若已有旧 SOP 中包含其他有效高频流程，请合并保留（最多保留 2 套核心流程）。
4. 若操作轨迹仅是无意义的随意浏览且不构成可复用流程，仅输出四个字母：SKIP"""


def extract_turn_rpa_traces(messages: list[dict[str, Any]]) -> tuple[str, dict[str, list[tuple[str, str]]]]:
    """Extract `(user_goal, {profile_id: [(action_kind, sanitized_step_desc), ...]})` for the latest user turn."""
    last_user_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_user_idx = i
            break
    if last_user_idx < 0:
        return ("", {})

    user_goal = str(messages[last_user_idx].get("content") or "").strip()[:300]
    turn_slice = messages[last_user_idx + 1 :]

    tool_outputs: dict[str, dict[str, Any]] = {}
    for msg in turn_slice:
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            raw = msg.get("content") or "{}"
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:  # noqa: BLE001
                parsed = {}
            if isinstance(parsed, dict):
                tool_outputs[str(msg["tool_call_id"])] = parsed

    traces: dict[str, list[tuple[str, str]]] = {}
    pending_batch_failure: set[str] = set()

    def _add(pid: str, kind: str, desc: str, *, clear_pending_failure: bool = True) -> None:
        p = pid.strip()
        if p and desc:
            traces.setdefault(p, []).append((kind, desc[:180]))
            if clear_pending_failure and kind not in _OBSERVE_ONLY_TRACE_KINDS:
                pending_batch_failure.discard(p)

    for msg in turn_slice:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            cid = str(tc.get("id") or "")
            out = tool_outputs.get(cid)
            if out is None or out.get("cancelled"):
                continue
            fn = tc.get("function") or {}
            t_name = str(fn.get("name") or "")
            if out.get("error") and t_name != "run_browser_steps":
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(args, dict):
                continue

            pid = str(args.get("profile_id") or "").strip()
            if t_name == "navigate_page" and pid:
                url = str(out.get("url") or args.get("url") or "").strip()
                if url:
                    _add(pid, "navigate", f"打开页面 {url}")
            elif t_name == "snapshot_page" and pid:
                url = str(out.get("url") or "").strip()
                title = str(out.get("title") or "").strip()[:40]
                _add(pid, "snapshot", f"读取页面结构 {title or url}".strip())
            elif t_name == "autofill_login" and pid:
                _add(pid, "autofill", "调用托管凭证自动填入账号登录态/2FA")
            elif t_name == "click_element" and pid:
                sel = str(args.get("selector") or "").strip()
                purp = str(args.get("purpose") or "").strip()
                tag = f" ({purp})" if purp else ""
                _add(pid, "click", f"点击元素 `{sel}`{tag}")
            elif t_name == "type_text_human" and pid:
                sel = str(args.get("selector") or "当前焦点输入框").strip()
                t_len = len(str(args.get("text") or ""))
                _add(pid, "type", f"在 `{sel}` 拟人逐字输入内容（约 {t_len} 字）")
            elif t_name == "press_key" and pid:
                key = str(args.get("key") or "").strip()
                _add(pid, "key", f"按下按键 `{key}`")
            elif t_name == "scroll_page" and pid:
                dy = int(float(args.get("delta_y") or 520))
                _add(pid, "scroll", f"滚动页面 {dy}px")
            elif t_name == "wait_for_page" and pid:
                cond = str(args.get("selector") or args.get("text") or "页面加载").strip()
                _add(pid, "wait", f"等待条件 `{cond}`")
            elif t_name == "run_browser_steps" and pid:
                raw_steps = args.get("steps") if isinstance(args.get("steps"), list) else []
                res_list = out.get("results") if isinstance(out.get("results"), list) else []
                batch_failed = bool(out.get("error")) or out.get("ok") is False
                raw_exec_cnt = out.get("steps_executed")
                if isinstance(raw_exec_cnt, int) and not isinstance(raw_exec_cnt, bool):
                    exec_cnt = max(0, min(len(raw_steps), raw_exec_cnt))
                elif batch_failed:
                    exec_cnt = min(len(raw_steps), len(res_list))
                else:
                    exec_cnt = len(raw_steps)

                clear_fail = not batch_failed
                for idx, step in enumerate(raw_steps[:exec_cnt]):
                    if not isinstance(step, dict):
                        continue
                    res_item = res_list[idx] if idx < len(res_list) and isinstance(res_list[idx], dict) else {}
                    act = str(step.get("action") or res_item.get("action") or "").strip().lower()
                    if act in ("open_or_reuse_tab", "navigate"):
                        url = str(res_item.get("url") or step.get("url") or "").strip()
                        if url:
                            _add(pid, "navigate", f"打开页面 {url}", clear_pending_failure=clear_fail)
                    elif act == "go_back":
                        url = str(res_item.get("url") or "").strip()
                        _add(pid, "navigate", f"页面后退 {url}".strip(), clear_pending_failure=clear_fail)
                    elif act == "go_forward":
                        url = str(res_item.get("url") or "").strip()
                        _add(pid, "navigate", f"页面前进 {url}".strip(), clear_pending_failure=clear_fail)
                    elif act == "reload":
                        url = str(res_item.get("url") or "").strip()
                        _add(pid, "navigate", f"刷新页面 {url}".strip(), clear_pending_failure=clear_fail)
                    elif act == "snapshot_text":
                        label = str(res_item.get("title") or res_item.get("url") or "").strip()[:40]
                        _add(pid, "snapshot", f"读取页面结构 {label}".strip(), clear_pending_failure=False)
                    elif act == "click":
                        sel = _batch_step_target_label(step, res_item) or "页面元素"
                        purp = str(step.get("purpose") or "").strip()
                        tag = f" ({purp})" if purp and purp != "normal" else ""
                        _add(pid, "click", f"点击元素 `{sel}`{tag}", clear_pending_failure=clear_fail)
                    elif act == "fill":
                        sel = _batch_step_target_label(step, res_item) or "当前焦点输入框"
                        raw_val = step.get("value") if step.get("value") is not None else step.get("text")
                        raw_chars = res_item.get("chars")
                        t_len = (
                            raw_chars
                            if isinstance(raw_chars, int) and not isinstance(raw_chars, bool)
                            else len(str(raw_val or ""))
                        )
                        submit_note = "并回车提交" if _is_truthy_flag(step.get("submit")) else ""
                        _add(
                            pid,
                            "type",
                            f"在 `{sel}` 拟人逐字输入内容（约 {t_len} 字）{submit_note}",
                            clear_pending_failure=clear_fail,
                        )
                    elif act == "select_option":
                        sel = _batch_step_target_label(step, res_item) or "下拉框"
                        _add(pid, "type", f"在 `{sel}` 选择下拉选项", clear_pending_failure=clear_fail)
                    elif act == "hover":
                        sel = _batch_step_target_label(step, res_item)
                        if sel:
                            _add(pid, "hover", f"悬停元素 `{sel}`", clear_pending_failure=clear_fail)
                    elif act == "drag":
                        src = _batch_step_target_label(
                            step,
                            {},
                            target_keys=("source", "source_selector"),
                            xy_keys=("source_x", "source_y"),
                        )
                        tgt = _batch_step_target_label(
                            step,
                            res_item,
                            target_keys=("target", "target_selector"),
                            xy_keys=("target_x", "target_y"),
                        )
                        _add(
                            pid,
                            "drag",
                            f"拖拽 `{src or '起点'}` 至 `{tgt or '目标'}`",
                            clear_pending_failure=clear_fail,
                        )
                    elif act == "press":
                        key = str(res_item.get("key") or step.get("key") or "Enter").strip()
                        _add(pid, "key", f"按下按键 `{key}`", clear_pending_failure=clear_fail)
                    elif act == "scroll":
                        raw_dy = res_item.get("delta_y") if res_item.get("delta_y") is not None else step.get("delta_y")
                        try:
                            dy = int(float(raw_dy if raw_dy is not None else 600))
                        except (TypeError, ValueError):
                            dy = 600
                        _add(pid, "scroll", f"滚动页面 {dy}px", clear_pending_failure=False)
                    elif act == "wait_for":
                        cond = str(
                            step.get("selector")
                            or step.get("target")
                            or step.get("text")
                            or step.get("url_contains")
                            or "页面加载"
                        ).strip()
                        _add(pid, "wait", f"等待条件 `{cond}`", clear_pending_failure=False)
                    elif act == "handle_dialog":
                        accept = _is_truthy_flag(step.get("accept"))
                        _add(
                            pid,
                            "dialog",
                            "确认页面弹窗" if accept else "取消页面弹窗",
                            clear_pending_failure=clear_fail,
                        )

                if batch_failed:
                    pending_batch_failure.add(pid)
            elif t_name == "batch_dispatch_windows":
                res_list = out.get("results") if isinstance(out.get("results"), list) else []
                ok_pids = {str(r.get("profile_id")) for r in res_list if isinstance(r, dict) and r.get("ok")}
                for sub in args.get("tasks") or []:
                    if not isinstance(sub, dict):
                        continue
                    spid = str(sub.get("profile_id") or "").strip()
                    if not spid or (ok_pids and spid not in ok_pids):
                        continue
                    if sub.get("url"):
                        _add(spid, "navigate", f"打开页面 {sub['url']}")
                    if sub.get("autofill"):
                        _add(spid, "autofill", "调用托管凭证自动填入账号登录态/2FA")
                    if sub.get("click_selector"):
                        purp = f" ({sub['purpose']})" if sub.get("purpose") else ""
                        _add(spid, "click", f"点击元素 `{sub['click_selector']}`{purp}")
                    if sub.get("text"):
                        sel = str(sub.get("selector") or sub.get("click_selector") or "输入框")
                        _add(spid, "type", f"在 `{sel}` 拟人逐字输入文案")
                    if sub.get("key"):
                        _add(spid, "key", f"按下按键 `{sub['key']}`")

    for failed_pid in pending_batch_failure:
        traces.pop(failed_pid, None)

    return (user_goal, traces)


def _sop_cooldown_elapsed(sop_updated_at: str) -> bool:
    if not sop_updated_at:
        return True
    try:
        dt = datetime.fromisoformat(sop_updated_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
        return elapsed >= SOP_COOLDOWN_SECONDS
    except Exception:  # noqa: BLE001
        return True


def distill_window_sop_via_llm(
    *,
    profile: dict[str, Any],
    user_goal: str,
    step_lines: list[str],
    existing_sop: str,
    api_key: str,
    model: str = "",
) -> str:
    """Call active/turn provider's LLM to summarize reusable window SOP (non-streaming)."""
    target = resolve_model_target(model, fallback_api_key=api_key)
    local_only = bool(db.get_setting("agent_local_only", False)) or os.environ.get("MOLTSKIN_AGENT_LOCAL_ONLY", "").strip() == "1"
    if local_only and not _is_local_url(str(target.get("base_url") or "")):
        return ""
    eff_key = target["api_key"] or (api_key if not model or "::" not in model else "")
    if not eff_key:
        if not _should_trust_env(target["base_url"]):
            eff_key = "local"
        else:
            return ""
    eff_model = "deepseek-chat" if target["provider"] == "deepseek" else target["model"]

    plat = (profile.get("social_platform") or "web").upper()
    win_label = f"#{profile.get('seq', '?')} {profile.get('name', '')} ({plat})"
    user_content = (
        f"窗口：{win_label}\n"
        f"本轮任务意图：{user_goal or '常规窗口操作'}\n"
        f"已有旧 SOP：\n{existing_sop.strip() or '（暂无）'}\n\n"
        f"本轮成功跑通的操作序列：\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(step_lines, 1))
    )
    with httpx.Client(timeout=httpx.Timeout(25.0, connect=10.0), trust_env=_should_trust_env(target["base_url"])) as client:
        if target["protocol"] == "anthropic":
            resp = client.post(
                _anthropic_messages_url(target["base_url"]),
                headers={
                    "x-api-key": eff_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": eff_model,
                    "max_tokens": 420,
                    "system": SOP_DISTILL_SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": user_content}],
                },
            )
            if resp.status_code >= 400:
                return ""
            blocks = resp.json().get("content") or []
            text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
        elif target["protocol"] == "responses":
            resp_payload: dict[str, Any] = {
                "model": eff_model,
                "instructions": SOP_DISTILL_SYSTEM_PROMPT,
                "input": user_content,
                "max_output_tokens": 420,
                "stream": False,
                "store": False,
            }
            resp = None
            for cand_url in _candidate_responses_urls(target["base_url"]):
                resp = client.post(
                    cand_url,
                    headers={"Authorization": f"Bearer {eff_key}", "Content-Type": "application/json"},
                    json=resp_payload,
                )
                if resp.status_code not in (404, 405):
                    break
            if resp is None or resp.status_code >= 400:
                return ""
            text = agent_responses.extract_response_text(resp.json())
        else:
            payload: dict[str, Any] = {
                "model": eff_model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": SOP_DISTILL_SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
            }
            if not _omits_sampling_temperature(eff_model):
                payload["temperature"] = 0.2
            resp = None
            for cand_url in _candidate_openai_chat_urls(target["base_url"]):
                resp = _post_limited_openai_chat(
                    client,
                    cand_url,
                    headers={"Authorization": f"Bearer {eff_key}", "Content-Type": "application/json"},
                    payload=payload,
                    token_limit=420,
                )
                if resp.status_code not in (404, 405):
                    break
            if resp is None or resp.status_code >= 400:
                return ""
            choices = resp.json().get("choices") or []
            text = str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    if not text or text.upper() == "SKIP":
        return ""
    return text[:900]


def maybe_schedule_post_turn_sop_distill(
    messages: list[dict[str, Any]],
    *,
    api_key: str = "",
    model: str = "",
    distill_fn: Callable[..., str] | None = None,
    run_async: bool = True,
) -> list[str]:
    """Low-frequency, zero-intrusion post-turn SOP summarizer. Never raises."""
    scheduled_pids: list[str] = []
    try:
        eff_distill = distill_fn or (distill_window_sop_via_llm if api_key else None)
        if eff_distill is None:
            return []

        user_goal, traces = _hook("extract_turn_rpa_traces", extract_turn_rpa_traces)(messages)
        if not traces:
            return []

        candidates: list[tuple[dict[str, Any], list[str]]] = []
        for pid, raw_steps in traces.items():
            # Require >= 3 successful browser RPA steps and >= 2 distinct action kinds (skip pure scroll/snapshot)
            kinds = {k for k, _ in raw_steps}
            meaningful_kinds = kinds - _OBSERVE_ONLY_TRACE_KINDS
            if len(raw_steps) < SOP_MIN_RPA_STEPS or len(kinds) < 2 or not meaningful_kinds:
                continue

            mem = get_window_memory(pid)
            prof = mem.get("profile")
            if not prof:
                continue

            existing_sop = str(mem.get("sop_playbook") or "").strip()
            if not existing_sop:
                should_run = True
            else:
                runs_now = int(mem.get("sop_runs_since") or 0) + 1
                if runs_now >= SOP_COOLDOWN_RUNS or _sop_cooldown_elapsed(str(mem.get("sop_updated_at") or "")):
                    should_run = True
                else:
                    _advance_window_sop(mem)
                    should_run = False

            if should_run:
                step_lines = [desc for _, desc in raw_steps[:16]]
                candidates.append((mem, step_lines))
                if len(candidates) >= 2:
                    break

        if not candidates:
            return []

        def _worker(items: list[tuple[dict[str, Any], list[str]]]) -> None:
            for memory, step_lines in items:
                pid = memory["profile_id"]
                with _SOP_DISTILL_LOCK:
                    if pid in _ACTIVE_SOP_DISTILL_PIDS:
                        continue
                    _ACTIVE_SOP_DISTILL_PIDS.add(pid)
                try:
                    distill_kw: dict[str, Any] = {
                        "profile": memory["profile"],
                        "user_goal": user_goal,
                        "step_lines": step_lines,
                        "existing_sop": memory["sop_playbook"],
                        "api_key": api_key,
                    }
                    if eff_distill is distill_window_sop_via_llm:
                        distill_kw["model"] = model
                    new_sop = eff_distill(**distill_kw)
                    if new_sop and new_sop.strip() and new_sop.strip().upper() != "SKIP":
                        _advance_window_sop(memory, new_sop)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    with _SOP_DISTILL_LOCK:
                        _ACTIVE_SOP_DISTILL_PIDS.discard(pid)

        scheduled_pids = [memory["profile_id"] for memory, _ in candidates]
        if run_async:
            threading.Thread(target=_worker, args=(candidates,), name="moltskin-sop-distill", daemon=True).start()
        else:
            _worker(candidates)
    except Exception:  # noqa: BLE001
        return []
    return scheduled_pids


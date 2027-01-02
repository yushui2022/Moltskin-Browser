"""Unified multi-step browser automation (lightweight RPA) engine.

Powers scheduled & on-demand `custom_flow` tasks, interactive single-window
dry-runs, optional AI self-healing fallback when a deterministic locator breaks,
and one-click compilation of successful Side Agent turns into zero-token flows.
"""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from . import cdp, config, db, launcher, memory_governor

MAX_FLOW_STEPS = 30
FLOW_STEP_TYPES = (
    "navigate",
    "click",
    "fill",
    "press",
    "wait",
    "scroll",
    "extract",
)

_AT_REF_RE = re.compile(r"^@e?(\d+)$")
_RETRYABLE_CDP_CODES = frozenset({
    "ELEMENT_NOT_FOUND",
    "ELEMENT_HIDDEN",
    "ELEMENT_OCCLUDED",
    "NO_TARGET",
    "CDP_EVAL_FAILED",
})


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(num, hi))


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return max(lo, min(int(val), hi))
    except (TypeError, ValueError):
        return default


def _optional_ratio(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(max(0.0, min(num, 1.0)), 4)


def _clean_text_token(raw: Any) -> str:
    txt = str(raw or "").strip()
    if txt.lower().startswith("text="):
        txt = txt[5:].strip()
    return txt[:120]


def normalize_flow_step(raw: Any) -> dict[str, Any] | None:
    """Normalize a single step dict into canonical storage format, or None if invalid."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or raw.get("action") or "").strip().lower()
    if kind == "open_or_reuse_tab":
        kind = "navigate"
    elif kind == "wait_for":
        kind = "wait"
    elif kind == "select_option":
        kind = "fill"
    if kind not in FLOW_STEP_TYPES:
        return None

    optional = bool(raw.get("optional", False))
    label = str(raw.get("label") or "").strip()[:80]
    step: dict[str, Any] = {"type": kind}
    if optional:
        step["optional"] = True
    if label:
        step["label"] = label

    if kind == "navigate":
        step["url"] = str(raw.get("url") or "").strip()[:1024]
        wait_s = _clamp_float(raw.get("wait_seconds"), 0.0, 0.0, 30.0)
        if wait_s > 0:
            step["wait_seconds"] = round(wait_s, 2)
    elif kind == "click":
        sel = str(raw.get("selector") or raw.get("target") or "").strip()[:320]
        txt = _clean_text_token(raw.get("text"))
        if sel.lower().startswith("text=") and not txt:
            txt = _clean_text_token(sel)
            sel = ""
        step["selector"] = sel
        step["text"] = txt
        rx = _optional_ratio(raw.get("rx"))
        ry = _optional_ratio(raw.get("ry"))
        if rx is not None and ry is not None:
            step["rx"] = rx
            step["ry"] = ry
        if raw.get("use_coord_fallback"):
            step["use_coord_fallback"] = True
        step["wait_timeout"] = round(_clamp_float(raw.get("wait_timeout"), 8.0, 0.5, 30.0), 1)
    elif kind == "fill":
        sel = str(raw.get("selector") or raw.get("target") or "").strip()[:320]
        txt = _clean_text_token(raw.get("text"))
        if sel.lower().startswith("text=") and not txt:
            txt = _clean_text_token(sel)
            sel = ""
        step["selector"] = sel
        step["text"] = txt
        val = raw.get("value")
        if val is None:
            val = raw.get("fill_text")
        step["value"] = str(val if val is not None else "")[:2000]
        step["clear"] = bool(raw.get("clear", True))
        if raw.get("submit"):
            step["submit"] = True
        rx = _optional_ratio(raw.get("rx"))
        ry = _optional_ratio(raw.get("ry"))
        if rx is not None and ry is not None:
            step["rx"] = rx
            step["ry"] = ry
        step["wait_timeout"] = round(_clamp_float(raw.get("wait_timeout"), 8.0, 0.5, 30.0), 1)
    elif kind == "press":
        step["key"] = str(raw.get("key") or "Enter").strip()[:40] or "Enter"
    elif kind == "wait":
        sel = str(raw.get("selector") or "").strip()[:320]
        txt = _clean_text_token(raw.get("text"))
        if sel.lower().startswith("text=") and not txt:
            txt = _clean_text_token(sel)
            sel = ""
        step["selector"] = sel
        step["text"] = txt
        if sel or txt:
            step["timeout"] = round(_clamp_float(raw.get("timeout", raw.get("seconds")), 10.0, 0.5, 60.0), 1)
        else:
            step["seconds"] = round(_clamp_float(raw.get("seconds"), 2.0, 0.1, 60.0), 2)
    elif kind == "scroll":
        step["rounds"] = _clamp_int(raw.get("rounds"), 2, 1, 15)
        step["delta_y"] = _clamp_int(raw.get("delta_y"), 520, -3000, 3000)
    elif kind == "extract":
        step["selector"] = str(raw.get("selector") or "").strip()[:320]
    return step


def normalize_flow_steps(raw_steps: Any) -> list[dict[str, Any]]:
    """Normalize a list (or JSON string) of step dicts."""
    if isinstance(raw_steps, str):
        try:
            raw_steps = json.loads(raw_steps)
        except Exception:  # noqa: BLE001
            return []
    if not isinstance(raw_steps, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_steps:
        if len(out) >= MAX_FLOW_STEPS:
            break
        norm = normalize_flow_step(item)
        if norm is not None:
            out.append(norm)
    return out


def validate_flow_steps(raw_steps: Any) -> list[dict[str, Any]]:
    """Validate step list strictly for API writes and dry-runs."""
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("动作流至少需要包含 1 个步骤")
    if len(raw_steps) > MAX_FLOW_STEPS:
        raise ValueError(f"动作流最多支持 {MAX_FLOW_STEPS} 个步骤")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps, start=1):
        norm = normalize_flow_step(item)
        if norm is None:
            raise ValueError(f"第 {idx} 步动作类型无效")
        kind = norm["type"]
        if kind == "navigate":
            url = norm.get("url") or ""
            if not url:
                raise ValueError(f"第 {idx} 步（打开网址）未填写目标网址")
            config.validate_startup_urls([url])
        elif kind == "click":
            has_target = bool(norm.get("selector") or norm.get("text") or (norm.get("rx") is not None and norm.get("ry") is not None))
            if not has_target:
                raise ValueError(f"第 {idx} 步（点击）请填写按钮文字、选择器或拾取目标位置")
        elif kind == "fill":
            has_target = bool(norm.get("selector") or norm.get("text"))
            if not has_target:
                raise ValueError(f"第 {idx} 步（输入）请填写输入框提示词或选择器")
        elif kind == "press":
            if not norm.get("key"):
                raise ValueError(f"第 {idx} 步（按键）请填写按键名称（如 Enter）")
        out.append(norm)
    return out


def legacy_config_to_steps(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate legacy flat custom_flow fields into canonical steps."""
    steps: list[dict[str, Any]] = []
    urls = cfg.get("custom_urls") or []
    dwell = _clamp_float(cfg.get("dwell_seconds"), 2.5, 0.0, 30.0)
    rounds = _clamp_int(cfg.get("scroll_rounds"), 2, 0, 15)
    for u in urls:
        clean = str(u or "").strip()
        if not clean:
            continue
        nav: dict[str, Any] = {"type": "navigate", "url": clean}
        if dwell > 0:
            nav["wait_seconds"] = round(min(dwell, 10.0), 2)
        steps.append(nav)
        if rounds > 0:
            steps.append({"type": "scroll", "rounds": rounds, "delta_y": 520})
    fill_sel = str(cfg.get("fill_selector") or "").strip()
    fill_txt = str(cfg.get("fill_text") or "")
    if fill_sel and fill_txt:
        steps.append({"type": "fill", "selector": fill_sel, "text": "", "value": fill_txt, "clear": True, "wait_timeout": 8.0})
    click_sel = str(cfg.get("click_selector") or "").strip()
    if click_sel:
        steps.append({"type": "click", "selector": click_sel, "text": "", "wait_timeout": 8.0})
    ext_sel = str(cfg.get("extract_selector") or "").strip()
    if ext_sel:
        steps.append({"type": "extract", "selector": ext_sel})
    return normalize_flow_steps(steps)


def step_human_description(step: dict[str, Any]) -> str:
    kind = step.get("type") or ""
    if kind == "navigate":
        return f"打开网址 {step.get('url') or ''}"
    if kind == "click":
        target = step.get("label") or step.get("text") or step.get("selector") or (
            f"坐标({step['rx']:.2f}, {step['ry']:.2f})" if step.get("rx") is not None else "元素"
        )
        return f"点击「{target}」"
    if kind == "fill":
        target = step.get("label") or step.get("text") or step.get("selector") or "输入框"
        return f"在「{target}」输入内容"
    if kind == "press":
        return f"按下按键 {step.get('key') or 'Enter'}"
    if kind == "wait":
        if step.get("selector") or step.get("text"):
            return f"等待「{step.get('text') or step.get('selector')}」出现"
        return f"等待 {step.get('seconds', 2)} 秒"
    if kind == "scroll":
        return f"拟人滑动 {step.get('rounds', 2)} 轮"
    if kind == "extract":
        return f"提取页面内容（{step.get('selector') or '摘要'}）"
    return kind


def _candidate_locators(step: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ordered `(tier_name, cdp_selector)` candidates for a click/fill step."""
    cands: list[tuple[str, str]] = []
    sel = str(step.get("selector") or "").strip()
    txt = str(step.get("text") or "").strip()
    if sel:
        cands.append(("selector", sel))
    if txt:
        text_sel = f"text={txt}"
        if text_sel != sel:
            cands.append(("text", text_sel))
    return cands


def _run_click_with_fallback(directory: Any, step: dict[str, Any]) -> str:
    cands = _candidate_locators(step)
    timeout = _clamp_float(step.get("wait_timeout"), 8.0, 0.5, 30.0)
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None

    if cands:
        while True:
            for tier, cand_sel in cands:
                try:
                    cdp.click(directory, selector=cand_sel, humanize_input=True)
                    return f"通过{('选择器' if tier == 'selector' else '按钮文字')}点击成功"
                except cdp.CDPError as exc:
                    last_err = exc
                    if exc.code not in _RETRYABLE_CDP_CODES:
                        raise
            if time.monotonic() >= deadline:
                break
            time.sleep(0.3)

    # Tier 3: relative coordinate fallback (when explicitly enabled or no DOM selector/text exists)
    rx = step.get("rx")
    ry = step.get("ry")
    allow_coord = bool(step.get("use_coord_fallback")) or not cands
    if allow_coord and rx is not None and ry is not None:
        with cdp.CDPBrowserSession(directory, timeout=6.0) as sess:
            sid, _ = sess.attach_page()
            vp = sess.eval_isolated(
                sid, "({w: window.innerWidth || 1280, h: window.innerHeight || 800})"
            ) or {"w": 1280, "h": 800}
        px = max(2.0, min(float(vp["w"]) - 2.0, float(rx) * float(vp["w"])))
        py = max(2.0, min(float(vp["h"]) - 2.0, float(ry) * float(vp["h"])))
        cdp.click(directory, x=px, y=py, humanize_input=True)
        return f"通过相对位置 ({int(px)}, {int(py)}) 点击成功"

    raise RuntimeError(str(last_err or "未找到可点击目标元素"))


def _run_fill_with_fallback(directory: Any, step: dict[str, Any]) -> str:
    cands = _candidate_locators(step)
    timeout = _clamp_float(step.get("wait_timeout"), 8.0, 0.5, 30.0)
    deadline = time.monotonic() + timeout
    val = str(step.get("value") or "")
    clear = bool(step.get("clear", True))
    submit = bool(step.get("submit", False))
    last_err: Exception | None = None

    while True:
        for tier, cand_sel in cands:
            try:
                cdp.fill(
                    directory,
                    selector=cand_sel,
                    value=val,
                    clear=clear,
                    submit=submit,
                    humanize_input=True,
                )
                return f"通过{('选择器' if tier == 'selector' else '文字匹配')}填入 {len(val)} 字"
            except cdp.CDPError as exc:
                last_err = exc
                if exc.code not in _RETRYABLE_CDP_CODES:
                    raise
        if time.monotonic() >= deadline:
            break
        time.sleep(0.3)

    raise RuntimeError(str(last_err or "未找到目标输入框"))


def _ai_heal_failed_step(
    profile: dict[str, Any],
    step_idx: int,
    step: dict[str, Any],
    error_reason: str,
    perms: dict[str, bool],
    *,
    session_prefix: str = "flow_heal",
) -> tuple[str, str]:
    """Invoke Side Agent once to recover a broken step while obeying task permissions.

    Returns ``(status, detail)`` where status is ``"ok"``, ``"awaiting_approval"``, or ``"failed"``.
    """
    from . import agent as side_agent

    pid = str(profile["id"])
    agent_mode = "auto" if perms.get("publish") else ("confirm_publish" if perms.get("interact") else "safe")
    desc = step_human_description(step)
    extra_hint = ""
    if step.get("type") == "fill" and step.get("value"):
        extra_hint = f"\n需要填入的内容：{step['value'][:500]}"
    if step.get("selector"):
        extra_hint += f"\n原选择器（可能因网页改版失效）：{step['selector']}"
    if step.get("text"):
        extra_hint += f"\n原目标文字：{step['text']}"

    prompt = (
        f"【自动化动作流 AI 救场模式】当前窗口「{profile.get('name') or pid}」正在执行固定多步动作流，"
        f"第 {step_idx} 步（{desc}）因确定性定位失败而中断（原因：{error_reason[:220]}）。"
        f"{extra_hint}\n"
        "请先对当前页面执行一次 snapshot_page 查看最新界面结构，找到对应目标元素并仅完成这一步操作。"
        "如果页面已经完成该操作或该弹窗不存在，请直接简短说明即可，不要执行无关的多余步骤。"
    )
    sess_id = f"{session_prefix}_{pid}_{int(time.time())}_{step_idx}"
    last_err = ""
    chunks: list[str] = []
    paused = False
    try:
        for chunk in side_agent.orchestrator.stream_user_turn(
            session_id=sess_id,
            user_message=prompt,
            mode=agent_mode,
            pinned_profile_ids=[pid],
            max_tool_rounds=6,
        ):
            if not chunk.startswith("data: "):
                continue
            try:
                ev = json.loads(chunk[6:].strip())
            except Exception:  # noqa: BLE001
                continue
            if ev.get("type") == "error":
                last_err = str(ev.get("message") or "AI 救场调用失败")
            elif ev.get("type") in ("delta", "content_delta", "text"):
                txt = ev.get("content") or ev.get("text") or ev.get("delta") or ""
                if txt:
                    chunks.append(str(txt))
            elif ev.get("type") == "confirm_required" or ev.get("awaiting_confirm") is True:
                paused = True
    except Exception as exc:  # noqa: BLE001
        return "failed", f"AI 救场异常：{exc}"[:220]

    if paused:
        return "awaiting_approval", "AI 救场触发高敏操作，已暂停等待人工确认（可在右侧 AI 中控审批）"
    if last_err:
        return "failed", last_err[:220]
    summary = "".join(chunks).strip().replace("\n", " ")[:140]
    return "ok", summary or "AI 已识别并补全该步骤"


def execute_flow_steps(
    directory: Any,
    profile: dict[str, Any],
    steps: list[dict[str, Any]],
    perms: dict[str, bool],
    *,
    ai_fallback: bool = False,
    stop_on_error: bool = False,
    session_prefix: str = "flow_heal",
) -> dict[str, Any]:
    """Execute normalized multi-step flow on a running Chromium profile directory."""
    if not perms.get("page_read", True):
        raise PermissionError("当前任务未开启「网页访问与内容读取」权限")
    needs_interact = any(s.get("type") in ("click", "fill", "press") for s in steps)
    if needs_interact and not perms.get("interact", False):
        raise PermissionError("当前动作流包含点击/输入/按键步骤，请开启「页面点击与拟人输入」权限")

    trace: list[dict[str, Any]] = []
    extracted_parts: list[str] = []
    ok_count = 0
    skipped_count = 0
    healed_count = 0

    for idx, step in enumerate(steps, start=1):
        kind = step["type"]
        desc = step_human_description(step)
        t0 = time.monotonic()
        try:
            detail = ""
            if kind == "navigate":
                url = step["url"]
                cdp.navigate(directory, url, wait_until="domcontentloaded", timeout=25.0)
                wait_s = _clamp_float(step.get("wait_seconds"), 0.0, 0.0, 30.0)
                if wait_s > 0:
                    time.sleep(wait_s)
                detail = f"已打开 {url}"
            elif kind == "click":
                detail = _run_click_with_fallback(directory, step)
            elif kind == "fill":
                detail = _run_fill_with_fallback(directory, step)
            elif kind == "press":
                key = str(step.get("key") or "Enter")
                cdp.press_key(directory, key, humanize_input=True)
                detail = f"已按下 {key}"
            elif kind == "wait":
                sel = str(step.get("selector") or "").strip()
                txt = str(step.get("text") or "").strip()
                if sel or txt:
                    w_timeout = _clamp_float(step.get("timeout"), 10.0, 0.5, 60.0)
                    cdp.wait_for(directory, selector=sel, text=txt, state="visible", timeout=w_timeout)
                    detail = f"元素已出现（{txt or sel}）"
                else:
                    secs = _clamp_float(step.get("seconds"), 2.0, 0.1, 60.0)
                    time.sleep(secs)
                    detail = f"已等待 {secs} 秒"
            elif kind == "scroll":
                rounds = _clamp_int(step.get("rounds"), 2, 1, 15)
                dy = float(_clamp_int(step.get("delta_y"), 520, -3000, 3000))
                for _ in range(rounds):
                    cdp.scroll(directory, delta_y=dy, humanize_input=True)
                    time.sleep(0.25)
                detail = f"已拟人滑动 {rounds} 轮"
            elif kind == "extract":
                sel = str(step.get("selector") or "").strip()
                if sel:
                    with cdp.CDPBrowserSession(directory, timeout=8.0) as sess:
                        sid, _ = sess.attach_page()
                        val = sess.eval_isolated(
                            sid,
                            f"(() => {{ const el = {cdp._find_element_iife(sel)}; return el ? (el.innerText || el.textContent || el.value || '').trim() : ''; }})()",
                        )
                    text_out = str(val or "").strip()[:180]
                else:
                    snap = cdp.snapshot(directory)
                    text_out = str(snap.get("title") or snap.get("text") or "").strip()[:180]
                if text_out:
                    extracted_parts.append(text_out)
                detail = text_out or "已提取页面摘要"
            else:
                raise ValueError(f"未知步骤类型：{kind}")

            ok_count += 1
            trace.append({
                "step": idx,
                "type": kind,
                "label": desc,
                "status": "ok",
                "detail": detail,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)
            if step.get("optional"):
                skipped_count += 1
                trace.append({
                    "step": idx,
                    "type": kind,
                    "label": desc,
                    "status": "skipped",
                    "detail": f"可选步骤未命中已跳过：{err_msg[:120]}",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                })
                continue
            if ai_fallback and kind in ("click", "fill", "wait", "extract"):
                heal_status, heal_detail = _ai_heal_failed_step(
                    profile, idx, step, err_msg, perms, session_prefix=session_prefix
                )
                elapsed = int((time.monotonic() - t0) * 1000)
                if heal_status == "ok":
                    healed_count += 1
                    trace.append({
                        "step": idx,
                        "type": kind,
                        "label": desc,
                        "status": "ai_healed",
                        "detail": f"AI 救场成功：{heal_detail}",
                        "elapsed_ms": elapsed,
                    })
                    continue
                if heal_status == "awaiting_approval":
                    trace.append({
                        "step": idx,
                        "type": kind,
                        "label": desc,
                        "status": "awaiting_approval",
                        "detail": heal_detail,
                        "elapsed_ms": elapsed,
                    })
                    return {
                        "status": "awaiting_approval",
                        "steps_total": len(steps),
                        "steps_ok": ok_count,
                        "steps_skipped": skipped_count,
                        "steps_ai_healed": healed_count,
                        "extracted": extracted_parts,
                        "summary": heal_detail,
                        "trace": trace,
                    }
                err_msg = f"{err_msg}；AI 救场未恢复：{heal_detail}"

            trace.append({
                "step": idx,
                "type": kind,
                "label": desc,
                "status": "failed",
                "detail": err_msg[:260],
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })
            if stop_on_error:
                return {
                    "status": "failed",
                    "failed_step": idx,
                    "error": f"第 {idx} 步（{desc}）失败：{err_msg[:200]}",
                    "steps_total": len(steps),
                    "steps_ok": ok_count,
                    "steps_skipped": skipped_count,
                    "steps_ai_healed": healed_count,
                    "extracted": extracted_parts,
                    "summary": f"卡在第 {idx}/{len(steps)} 步（{desc}）：{err_msg[:120]}",
                    "trace": trace,
                }
            raise RuntimeError(f"第 {idx} 步（{desc}）失败：{err_msg[:240]}") from exc

    summary_bits = [f"完成 {ok_count + healed_count}/{len(steps)} 步"]
    if healed_count:
        summary_bits.append(f"AI 救场 {healed_count} 步")
    if skipped_count:
        summary_bits.append(f"跳过 {skipped_count} 步")
    if extracted_parts:
        summary_bits.append(extracted_parts[-1][:80])
    return {
        "status": "ok",
        "steps_total": len(steps),
        "steps_ok": ok_count,
        "steps_skipped": skipped_count,
        "steps_ai_healed": healed_count,
        "extracted": extracted_parts,
        "summary": " · ".join(summary_bits),
        "trace": trace,
    }


def dry_run_flow(
    profile_id: str,
    raw_steps: list[dict[str, Any]],
    *,
    permissions: dict[str, bool] | None = None,
    ai_fallback: bool = False,
) -> dict[str, Any]:
    """Run a draft flow on a single window immediately without mutating schedule state."""
    steps = validate_flow_steps(raw_steps)
    perms = {
        "window_lifecycle": True,
        "page_read": True,
        "interact": True,
        "publish": False,
        "respect_ip_guard": True,
        **(permissions or {}),
    }
    with memory_governor.WindowLease(profile_id, "schedule:flow_dry_run"):
        with db.session() as conn:
            row = conn.execute(
                "SELECT id, name, status, user_data_dir FROM profiles WHERE id=?",
                (profile_id,),
            ).fetchone()
        if row is None:
            raise KeyError("目标浏览器窗口不存在")
        profile = dict(row)
        if profile.get("status") != "running":
            if not perms.get("window_lifecycle", True):
                raise PermissionError("窗口未打开，且未授予「窗口自动唤醒与回收」权限")
            launcher.launch(profile_id, background=True, temporary_headless=False)
            time.sleep(0.8)
            with db.session() as conn:
                fresh = conn.execute(
                    "SELECT id, name, status, user_data_dir FROM profiles WHERE id=?",
                    (profile_id,),
                ).fetchone()
            if fresh:
                profile = dict(fresh)
        directory = config.stored_profile_directory(profile_id, profile.get("user_data_dir"))
        report = execute_flow_steps(
            directory,
            profile,
            steps,
            perms,
            ai_fallback=bool(ai_fallback),
            stop_on_error=True,
            session_prefix="flow_dry_heal",
        )
        return {
            "profile_id": profile_id,
            "profile_name": profile.get("name") or profile_id,
            **report,
        }


def _lookup_agent_ref_target(session_id: str, profile_id: str, ref_str: str) -> tuple[str, str]:
    """Resolve an ephemeral `@N` snapshot ref into `(selector, visible_label)` from disk cache."""
    m = _AT_REF_RE.match(str(ref_str or "").strip())
    if not m or not profile_id:
        return "", ""
    norm = f"@{m.group(1)}"
    safe_pid = re.sub(r"[^A-Za-z0-9_-]", "_", str(profile_id)) or "default"
    safe_sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(session_id or ""))
    candidates = []
    if safe_sid:
        candidates.append(config.DATA_DIR / "agent-refs" / f"{safe_sid}_{safe_pid}.json")
    candidates.append(config.DATA_DIR / "agent-refs" / f"{safe_pid}.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            entry = raw.get(profile_id) if isinstance(raw, dict) else None
            if not isinstance(entry, dict):
                continue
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
                sel = str(item.get("selector") or "").strip()[:320]
                lbl = str(item.get("label") or "").strip()[:120]
                return sel, lbl
        except Exception:  # noqa: BLE001
            continue
    return "", ""


def _resolve_step_locator(session_id: str, profile_id: str, raw_sel: str, hint: str = "") -> tuple[str, str]:
    clean = str(raw_sel or "").strip()
    if _AT_REF_RE.match(clean):
        sel, lbl = _lookup_agent_ref_target(session_id, profile_id, clean)
        return sel, (lbl or _clean_text_token(hint))
    if clean.lower().startswith("text="):
        return "", _clean_text_token(clean)
    return clean[:320], _clean_text_token(hint)


def _extract_steps_from_message_slice(
    session_id: str,
    msg_slice: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    tool_outputs: dict[str, dict[str, Any]] = {}
    for msg in msg_slice:
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            raw = msg.get("content") or "{}"
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:  # noqa: BLE001
                parsed = {}
            if isinstance(parsed, dict):
                tool_outputs[str(msg["tool_call_id"])] = parsed

    steps: list[dict[str, Any]] = []
    profile_ids: list[str] = []

    def _add_pid(pid: str) -> None:
        clean = str(pid or "").strip()
        if clean and clean not in profile_ids:
            profile_ids.append(clean)

    def _append_step(step: dict[str, Any]) -> None:
        if len(steps) >= MAX_FLOW_STEPS:
            return
        # Merge consecutive scrolls into one tidy step.
        if step.get("type") == "scroll" and steps and steps[-1].get("type") == "scroll":
            steps[-1]["rounds"] = min(15, int(steps[-1].get("rounds", 1)) + int(step.get("rounds", 1)))
            return
        # Deduplicate identical back-to-back navigations.
        if step.get("type") == "navigate" and steps and steps[-1].get("type") == "navigate":
            if steps[-1].get("url") == step.get("url"):
                return
        norm = normalize_flow_step(step)
        if norm is not None:
            steps.append(norm)

    for msg in msg_slice:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            cid = str(tc.get("id") or "")
            out = tool_outputs.get(cid)
            if out is None or out.get("cancelled") or out.get("error"):
                continue
            fn = tc.get("function") or {}
            t_name = str(fn.get("name") or "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(args, dict):
                continue

            pid = str(args.get("profile_id") or "").strip()
            if pid:
                _add_pid(pid)

            if t_name in ("navigate_page", "open_or_reuse_tab"):
                url = str(out.get("url") or args.get("url") or "").strip()
                if url.startswith(("http://", "https://")):
                    _append_step({"type": "navigate", "url": url})
            elif t_name == "click_element":
                sel, txt = _resolve_step_locator(
                    session_id, pid, str(args.get("selector") or ""), str(args.get("purpose") or "")
                )
                if sel or txt:
                    _append_step({"type": "click", "selector": sel, "text": txt, "label": str(args.get("purpose") or txt)[:80]})
            elif t_name == "type_text_human":
                sel, txt = _resolve_step_locator(session_id, pid, str(args.get("selector") or ""))
                val = str(args.get("text") or "")
                if (sel or txt) and val:
                    _append_step({"type": "fill", "selector": sel, "text": txt, "value": val, "clear": bool(args.get("clear", True))})
            elif t_name == "press_key":
                key = str(args.get("key") or "").strip()
                if key:
                    _append_step({"type": "press", "key": key})
            elif t_name == "scroll_page":
                dy = _clamp_int(args.get("delta_y"), 520, -3000, 3000)
                _append_step({"type": "scroll", "rounds": 1, "delta_y": dy})
            elif t_name == "wait_for_page":
                sel, txt = _resolve_step_locator(
                    session_id, pid, str(args.get("selector") or ""), str(args.get("text") or "")
                )
                if sel or txt:
                    _append_step({"type": "wait", "selector": sel, "text": txt, "timeout": _clamp_float(args.get("timeout"), 10.0, 1.0, 60.0)})
            elif t_name == "run_browser_steps":
                for sub in args.get("steps") or []:
                    if not isinstance(sub, dict):
                        continue
                    act = str(sub.get("action") or "").strip().lower()
                    if act in ("navigate", "open_or_reuse_tab"):
                        u = str(sub.get("url") or "").strip()
                        if u.startswith(("http://", "https://")):
                            _append_step({"type": "navigate", "url": u})
                    elif act == "click":
                        sel, txt = _resolve_step_locator(
                            session_id, pid, str(sub.get("target") or sub.get("selector") or ""), str(sub.get("purpose") or "")
                        )
                        if sel or txt:
                            _append_step({"type": "click", "selector": sel, "text": txt})
                    elif act in ("fill", "select_option"):
                        sel, txt = _resolve_step_locator(
                            session_id, pid, str(sub.get("target") or sub.get("selector") or "")
                        )
                        val = str(sub.get("value") if sub.get("value") is not None else sub.get("option") or "")
                        if sel or txt:
                            _append_step({
                                "type": "fill",
                                "selector": sel,
                                "text": txt,
                                "value": val,
                                "clear": bool(sub.get("clear", True)),
                                "submit": bool(sub.get("submit", False)),
                            })
                    elif act == "press":
                        k = str(sub.get("key") or "").strip()
                        if k:
                            _append_step({"type": "press", "key": k})
                    elif act == "scroll":
                        _append_step({"type": "scroll", "rounds": 1, "delta_y": _clamp_int(sub.get("delta_y"), 520, -3000, 3000)})
                    elif act == "wait_for":
                        sel, txt = _resolve_step_locator(
                            session_id, pid, str(sub.get("target") or sub.get("selector") or ""), str(sub.get("text") or "")
                        )
                        if sel or txt:
                            _append_step({"type": "wait", "selector": sel, "text": txt})
                    elif act == "sleep":
                        _append_step({"type": "wait", "seconds": _clamp_float(sub.get("seconds"), 2.0, 0.2, 30.0)})
    return steps, profile_ids


def extract_flow_from_agent_session(session_id: str) -> dict[str, Any]:
    """Compile the latest successful browser workflow in a Side Agent session into zero-token steps."""
    from . import agent as side_agent

    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        raise ValueError("缺少对话会话 ID")

    messages: list[dict[str, Any]] = []
    title = ""
    with side_agent.orchestrator._lock:
        live = side_agent.orchestrator._sessions.get(clean_sid)
        if live is not None:
            messages = list(live.messages)
            title = str(live.title or "")

    if not messages:
        with db.session() as conn:
            row = conn.execute(
                "SELECT title, messages_json FROM agent_threads WHERE id=?",
                (clean_sid,),
            ).fetchone()
        if row is not None:
            title = str(row["title"] or "")
            try:
                parsed = json.loads(row["messages_json"] or "[]")
                if isinstance(parsed, list):
                    messages = parsed
            except Exception:  # noqa: BLE001
                messages = []

    if not messages:
        raise ValueError("未找到该对话的操作记录")

    # Prefer the most recent user turn that actually performed browser steps; otherwise scan whole thread.
    user_indices = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    chosen_steps: list[dict[str, Any]] = []
    chosen_pids: list[str] = []
    chosen_goal = ""
    for pos in range(len(user_indices) - 1, -1, -1):
        start_i = user_indices[pos]
        end_i = user_indices[pos + 1] if pos + 1 < len(user_indices) else len(messages)
        cand_steps, cand_pids = _extract_steps_from_message_slice(clean_sid, messages[start_i:end_i])
        if cand_steps:
            chosen_steps = cand_steps
            chosen_pids = cand_pids
            chosen_goal = str(messages[start_i].get("content") or "").strip()[:60]
            break

    if not chosen_steps:
        chosen_steps, chosen_pids = _extract_steps_from_message_slice(clean_sid, messages)
    if not chosen_steps:
        raise ValueError("当前对话中没有可固化的网页点击/输入/打开页面操作轨迹")

    suggested_name = (chosen_goal or title or "AI 固化多步动作流").replace("\n", " ").strip()[:48]
    return {
        "name": suggested_name,
        "steps": chosen_steps,
        "profile_ids": chosen_pids,
        "step_count": len(chosen_steps),
    }

"""Stealth isolated-world Element Picker & Live Multi-Step Flow Recorder.

Strict anti-detection discipline:
- Never calls ``Runtime.enable``, ``Debugger.enable``, or ``Console.enable``.
- Injects strictly inside a dedicated CDP Isolated World (``moltskin_picker`` /
  ``moltskin_rec``) via ``Page.createIsolatedWorld`` and
  ``Page.addScriptToEvaluateOnNewDocument(worldName=...)`` so page main-world JS
  and fingerprint probes see zero globals or hooks.
- Removes all scripts, overlays, and listeners immediately on stop/cancel.
"""

from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

from . import cdp, config, db, window_manager
from .flow_engine import MAX_FLOW_STEPS, normalize_flow_step

# Shared isolated-world element inspector: produces stable CSS selector + visible text + viewport ratio.
_SELECTOR_HELPERS_JS = r"""
  const interactiveOf = (raw) => {
    if (!raw || raw.nodeType !== 1) return null;
    if (raw.closest) {
      const hit = raw.closest(
        'button,a,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="checkbox"],[role="radio"],label'
      );
      if (hit) return hit;
    }
    return raw;
  };
  const isStableId = (id) => {
    if (!id || id.length > 64) return false;
    if (!/^[A-Za-z_][A-Za-z0-9_\-:.]*$/.test(id)) return false;
    if (/^:r[0-9a-z]+:$/i.test(id)) return false;
    if (/[0-9a-f]{8}-[0-9a-f]{4}/i.test(id)) return false;
    if (/^\d+$/.test(id) || /\d{6,}/.test(id)) return false;
    return true;
  };
  const uniqueMatch = (sel) => {
    try { return document.querySelectorAll(sel).length === 1; } catch (_) { return false; }
  };
  const buildSelector = (el) => {
    if (!el || el.nodeType !== 1) return '';
    const tag = el.tagName.toLowerCase();
    if (isStableId(el.id)) {
      const s = '#' + CSS.escape(el.id);
      if (uniqueMatch(s)) return s;
    }
    for (const attr of ['data-testid', 'data-test', 'data-qa', 'name', 'aria-label', 'placeholder', 'title']) {
      const v = (el.getAttribute(attr) || '').trim();
      if (v && v.length <= 72) {
        const s = `${tag}[${attr}="${CSS.escape(v)}"]`;
        if (uniqueMatch(s)) return s;
      }
    }
    if (tag === 'a') {
      const href = (el.getAttribute('href') || '').trim();
      if (href && href.length <= 120 && !href.startsWith('javascript:')) {
        const s = `a[href="${CSS.escape(href)}"]`;
        if (uniqueMatch(s)) return s;
      }
    }
    const parts = [];
    let cur = el;
    for (let depth = 0; cur && cur.nodeType === 1 && depth < 4; depth++) {
      const ctag = cur.tagName.toLowerCase();
      if (ctag === 'body' || ctag === 'html') break;
      if (isStableId(cur.id)) {
        parts.unshift('#' + CSS.escape(cur.id));
        break;
      }
      const tid = (cur.getAttribute('data-testid') || '').trim();
      if (tid && tid.length <= 64) {
        parts.unshift(`${ctag}[data-testid="${CSS.escape(tid)}"]`);
        break;
      }
      const parent = cur.parentElement;
      if (!parent) {
        parts.unshift(ctag);
        break;
      }
      const sameTag = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
      if (sameTag.length === 1) {
        parts.unshift(ctag);
      } else {
        const idx = sameTag.indexOf(cur) + 1;
        parts.unshift(`${ctag}:nth-of-type(${idx})`);
      }
      const cand = parts.join(' > ');
      if (uniqueMatch(cand)) return cand;
      cur = parent;
    }
    const finalSel = parts.join(' > ');
    return uniqueMatch(finalSel) ? finalSel : '';
  };
  const visibleTextOf = (el) => {
    if (!el || el.nodeType !== 1) return '';
    const tag = el.tagName.toLowerCase();
    let txt = '';
    if (tag === 'input' || tag === 'textarea') {
      txt = ((el.getAttribute('aria-label') || '').trim() || (el.getAttribute('placeholder') || '').trim() || (el.getAttribute('name') || '').trim());
      if (!txt && el.labels && el.labels.length) {
        txt = ((el.labels[0].innerText || '').trim() || (el.labels[0].textContent || '').trim());
      }
    } else {
      txt = ((el.innerText || '').trim() || (el.textContent || '').trim() || (el.getAttribute('aria-label') || '').trim() || (el.getAttribute('title') || '').trim());
    }
    return txt.replace(/\s+/g, ' ').trim().slice(0, 48);
  };
"""

_PICKER_INSTALL_JS = f"""
(() => {{
  if (globalThis.__moltskinPickerCleanup) {{
    try {{ globalThis.__moltskinPickerCleanup(); }} catch (_) {{}}
  }}
  {_SELECTOR_HELPERS_JS}
  globalThis.__moltskinPickResult = null;

  const host = document.createElement('div');
  host.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
  const shadow = host.attachShadow({{ mode: 'closed' }});
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;display:none;pointer-events:none;border:2px solid #2563eb;background:rgba(37,99,235,0.14);border-radius:4px;box-sizing:border-box;transition:all 40ms ease;';
  const tip = document.createElement('div');
  tip.style.cssText = 'position:fixed;top:12px;left:50%;transform:translateX(-50%);background:rgba(15,23,42,0.92);color:#fff;font:500 12px/1.4 system-ui,-apple-system,sans-serif;padding:6px 12px;border-radius:999px;box-shadow:0 6px 20px rgba(0,0,0,.28);pointer-events:none;white-space:nowrap;';
  tip.textContent = 'Moltskin 元素拾取：移动鼠标瞄准，左键点击拾取目标（按 Esc 取消）';
  shadow.appendChild(box);
  shadow.appendChild(tip);
  (document.documentElement || document.body).appendChild(host);

  let lastEl = null;
  const onMove = (e) => {{
    const el = interactiveOf(e.target);
    lastEl = el;
    if (!el || el === host) {{ box.style.display = 'none'; return; }}
    const r = el.getBoundingClientRect();
    box.style.display = 'block';
    box.style.left = r.left + 'px';
    box.style.top = r.top + 'px';
    box.style.width = Math.max(4, r.width) + 'px';
    box.style.height = Math.max(4, r.height) + 'px';
    const lbl = visibleTextOf(el) || buildSelector(el) || el.tagName.toLowerCase();
    tip.textContent = '点击拾取：' + lbl.slice(0, 40) + '（Esc 取消）';
  }};
  let blockClickTimer = null;
  const onBlockClick = (e) => {{
    e.preventDefault();
    e.stopImmediatePropagation();
    document.removeEventListener('click', onBlockClick, true);
    if (blockClickTimer) {{ clearTimeout(blockClickTimer); blockClickTimer = null; }}
  }};
  const cleanup = (keepClickBlocker = false) => {{
    document.removeEventListener('mousemove', onMove, true);
    document.removeEventListener('pointerdown', onPick, true);
    document.removeEventListener('keydown', onKey, true);
    if (!keepClickBlocker) {{
      document.removeEventListener('click', onBlockClick, true);
      if (blockClickTimer) {{ clearTimeout(blockClickTimer); blockClickTimer = null; }}
    }} else {{
      blockClickTimer = setTimeout(() => {{
        document.removeEventListener('click', onBlockClick, true);
        blockClickTimer = null;
      }}, 500);
    }}
    try {{ host.remove(); }} catch (_) {{}}
    globalThis.__moltskinPickerCleanup = null;
  }};
  const onPick = (e) => {{
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    const el = interactiveOf(e.target) || lastEl;
    const rect = el && el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const cx = rect && rect.width > 0 ? (rect.left + rect.width * 0.5) : e.clientX;
    const cy = rect && rect.height > 0 ? (rect.top + rect.height * 0.5) : e.clientY;
    const sel = buildSelector(el);
    const txt = visibleTextOf(el);
    const tag = el ? el.tagName.toLowerCase() : '';
    const inputType = el && tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    globalThis.__moltskinPickResult = {{
      picked: true,
      selector: sel,
      text: txt,
      label: txt || sel || tag,
      tag,
      input_type: inputType,
      rx: Math.max(0, Math.min(1, cx / Math.max(1, window.innerWidth))),
      ry: Math.max(0, Math.min(1, cy / Math.max(1, window.innerHeight))),
      url: location.href,
    }};
    // Keep click blocker armed until the paired mouseup/click fires so picking never submits forms.
    cleanup(true);
  }};
  const onKey = (e) => {{
    if (e.key === 'Escape') {{
      e.preventDefault();
      e.stopImmediatePropagation();
      globalThis.__moltskinPickResult = {{ picked: false, cancelled: true }};
      cleanup();
    }}
  }};
  document.addEventListener('mousemove', onMove, true);
  document.addEventListener('pointerdown', onPick, true);
  document.addEventListener('click', onBlockClick, true);
  document.addEventListener('keydown', onKey, true);
  globalThis.__moltskinPickerCleanup = cleanup;
  return true;
}})()
"""

_RECORDER_JS = f"""
(() => {{
  if (globalThis.__moltskinRecInstalled) return true;
  globalThis.__moltskinRecInstalled = true;
  globalThis.__moltskinRecQueue = [];
  {_SELECTOR_HELPERS_JS}
  const push = (ev) => {{
    if (globalThis.__moltskinRecQueue.length > 80) globalThis.__moltskinRecQueue.shift();
    globalThis.__moltskinRecQueue.push(ev);
  }};

  let lastDownTs = 0;
  let lastDownKey = '';
  const onPointerDown = (e) => {{
    if (!e.isTrusted || e.button !== 0) return;
    const el = interactiveOf(e.target);
    if (!el) return;
    const tag = el.tagName.toLowerCase();
    const itype = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    const isTextEntry = tag === 'textarea' || (tag === 'input' && !['button','submit','reset','checkbox','radio','file','image'].includes(itype));
    const sel = buildSelector(el);
    const txt = visibleTextOf(el);
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const cx = rect && rect.width > 0 ? (rect.left + rect.width * 0.5) : e.clientX;
    const cy = rect && rect.height > 0 ? (rect.top + rect.height * 0.5) : e.clientY;
    const rx = Math.max(0, Math.min(1, cx / Math.max(1, window.innerWidth)));
    const ry = Math.max(0, Math.min(1, cy / Math.max(1, window.innerHeight)));
    if (isTextEntry) return; // typing emits a fill step; clicking into a text box is noise
    const dedupKey = `${{sel}}|${{txt}}|${{Math.round(rx*20)}}|${{Math.round(ry*20)}}`;
    const now = Date.now();
    if (dedupKey === lastDownKey && now - lastDownTs < 350) return;
    lastDownTs = now;
    lastDownKey = dedupKey;
    push({{
      type: 'click',
      selector: sel,
      text: txt,
      label: txt || sel || tag,
      rx,
      ry,
      ts: now,
    }});
  }};

  let inputTimer = null;
  let pendingInputEl = null;
  const flushInput = () => {{
    const el = pendingInputEl;
    pendingInputEl = null;
    if (!el || !('value' in el)) return;
    const tag = el.tagName.toLowerCase();
    const itype = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    if (itype === 'password') return; // Never record raw passwords into plain schedule configs
    if (['checkbox','radio','button','submit','file'].includes(itype)) return;
    const sel = buildSelector(el);
    const txt = visibleTextOf(el);
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const rx = rect ? Math.max(0, Math.min(1, (rect.left + rect.width * 0.5) / Math.max(1, window.innerWidth))) : null;
    const ry = rect ? Math.max(0, Math.min(1, (rect.top + rect.height * 0.5) / Math.max(1, window.innerHeight))) : null;
    push({{
      type: 'fill',
      selector: sel,
      text: txt,
      label: txt || sel || tag,
      value: String(el.value || ''),
      rx,
      ry,
      ts: Date.now(),
    }});
  }};
  const onInput = (e) => {{
    if (!e.isTrusted || !e.target) return;
    pendingInputEl = e.target;
    clearTimeout(inputTimer);
    inputTimer = setTimeout(flushInput, 260);
  }};
  const onChange = (e) => {{
    if (!e.isTrusted || !e.target) return;
    if (e.target.tagName && e.target.tagName.toLowerCase() === 'select') {{
      pendingInputEl = e.target;
      clearTimeout(inputTimer);
      flushInput();
    }}
  }};
  const onKeyDown = (e) => {{
    if (!e.isTrusted) return;
    if (['Enter', 'Escape', 'Tab'].includes(e.key)) {{
      if (pendingInputEl) {{
        clearTimeout(inputTimer);
        flushInput();
      }}
      push({{ type: 'press', key: e.key, ts: Date.now() }});
    }}
  }};

  let scrollTimer = null;
  let lastScrollY = window.scrollY || 0;
  const onScroll = () => {{
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(() => {{
      const curY = window.scrollY || 0;
      const dy = Math.round(curY - lastScrollY);
      lastScrollY = curY;
      if (Math.abs(dy) >= 140) {{
        push({{ type: 'scroll', delta_y: Math.max(-3000, Math.min(3000, dy)), rounds: 1, ts: Date.now() }});
      }}
    }}, 260);
  }};

  document.addEventListener('pointerdown', onPointerDown, true);
  document.addEventListener('input', onInput, true);
  document.addEventListener('change', onChange, true);
  document.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('scroll', onScroll, {{ capture: true, passive: true }});

  globalThis.__moltskinRecCleanup = () => {{
    clearTimeout(inputTimer);
    clearTimeout(scrollTimer);
    document.removeEventListener('pointerdown', onPointerDown, true);
    document.removeEventListener('input', onInput, true);
    document.removeEventListener('change', onChange, true);
    document.removeEventListener('keydown', onKeyDown, true);
    window.removeEventListener('scroll', onScroll, {{ capture: true }});
    globalThis.__moltskinRecInstalled = false;
    globalThis.__moltskinRecQueue = [];
    globalThis.__moltskinRecCleanup = null;
  }};
  return true;
}})()
"""

_RECORDER_DRAIN_JS = """
(() => {
  const q = Array.isArray(globalThis.__moltskinRecQueue)
    ? globalThis.__moltskinRecQueue.splice(0, 40)
    : [];
  return {
    installed: Boolean(globalThis.__moltskinRecInstalled),
    url: location.href,
    events: q,
  };
})()
"""


def _running_profile_info(profile_id: str) -> tuple[dict[str, Any], Path]:
    with db.session() as conn:
        row = conn.execute(
            "SELECT id, name, status, user_data_dir FROM profiles WHERE id=?",
            (profile_id,),
        ).fetchone()
    if row is None:
        raise KeyError("目标浏览器窗口不存在")
    prof = dict(row)
    if prof.get("status") != "running":
        raise RuntimeError("请先打开该浏览器窗口后再执行拾取或录制")
    return prof, config.stored_profile_directory(profile_id, prof.get("user_data_dir"))


def _eval_world(session: cdp.CDPBrowserSession, sid: str, world_name: str, expr: str) -> Any:
    tree = session.call("Page.getFrameTree", session_id=sid)
    frame_id = tree["frameTree"]["frame"]["id"]
    world = session.call(
        "Page.createIsolatedWorld",
        {"frameId": frame_id, "worldName": world_name, "grantUniveralAccess": True},
        session_id=sid,
    )
    return session._evaluate_in_context(
        sid, expr, context_id=world["executionContextId"], await_promise=False
    )


def _bring_window_front_best_effort(session: cdp.CDPBrowserSession, sid: str, profile_dir: Path) -> None:
    try:
        session.call("Page.bringToFront", {}, session_id=sid)
    except Exception:  # noqa: BLE001
        pass
    try:
        pid = window_manager._read_profile_pid(profile_dir)
        if pid:
            window_manager._raise_macos_browser_pids([pid])
            window_manager._raise_windows_browser_pids([pid])
    except Exception:  # noqa: BLE001
        pass


def pick_element_in_profile(profile_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """Interactively pick a single DOM element from a running Chromium window via isolated world."""
    _, profile_dir = _running_profile_info(profile_id)
    cap_timeout = max(5.0, min(float(timeout or 30.0), 60.0))
    with cdp.CDPBrowserSession(profile_dir, timeout=10.0) as session:
        sid, _ = session.attach_page(activate=True)
        _bring_window_front_best_effort(session, sid, profile_dir)
        _eval_world(session, sid, "moltskin_picker", _PICKER_INSTALL_JS)
        deadline = time.monotonic() + cap_timeout
        try:
            while time.monotonic() < deadline:
                res = _eval_world(
                    session,
                    sid,
                    "moltskin_picker",
                    "globalThis.__moltskinPickResult || null",
                )
                if isinstance(res, dict):
                    return res
                time.sleep(0.12)
            return {"picked": False, "timeout": True}
        finally:
            try:
                _eval_world(
                    session,
                    sid,
                    "moltskin_picker",
                    "if (globalThis.__moltskinPickerCleanup) globalThis.__moltskinPickerCleanup(); true;",
                )
            except Exception:  # noqa: BLE001
                pass


def _target_id_of(target_obj: Any) -> str:
    if isinstance(target_obj, dict):
        return str(target_obj.get("target_id") or target_obj.get("targetId") or "")
    return str(target_obj or "")


class FlowRecorderManager:
    """Singleton manager for stealth isolated-world multi-step recording."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._profile_id = ""
        self._profile_name = ""
        self._profile_dir: Path | None = None
        self._steps: list[dict[str, Any]] = []
        self._last_url = ""
        self._last_interaction_ts = 0.0
        self._last_error = ""
        self._installed_targets: dict[str, str] = {}  # target_id -> addScriptToEvaluateOnNewDocument id
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self._active,
                "profile_id": self._profile_id,
                "profile_name": self._profile_name,
                "step_count": len(self._steps),
                "steps": list(self._steps),
                "last_url": self._last_url,
                "last_error": self._last_error,
            }

    def _register_on_target(self, session: cdp.CDPBrowserSession, sid: str, tid: str) -> None:
        if tid in self._installed_targets:
            return
        try:
            session.call("Page.enable", {}, session_id=sid)
            reg = session.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": _RECORDER_JS, "worldName": "moltskin_rec"},
                session_id=sid,
            )
            ident = str((reg or {}).get("identifier") or "")
            self._installed_targets[tid] = ident
        except Exception:  # noqa: BLE001
            self._installed_targets[tid] = ""
        try:
            _eval_world(session, sid, "moltskin_rec", _RECORDER_JS)
        except Exception:  # noqa: BLE001
            pass

    def _cleanup_on_session(self, session: cdp.CDPBrowserSession, targets: dict[str, str]) -> None:
        for tid, ident in targets.items():
            try:
                sid, _ = session.attach_page(tid)
                if ident:
                    session.call(
                        "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": ident},
                        session_id=sid,
                    )
                _eval_world(
                    session,
                    sid,
                    "moltskin_rec",
                    "if (globalThis.__moltskinRecCleanup) globalThis.__moltskinRecCleanup(); true;",
                )
            except Exception:  # noqa: BLE001
                continue

    def _append_recorded_event(self, ev: dict[str, Any]) -> None:
        kind = str(ev.get("type") or "")
        with self._lock:
            if len(self._steps) >= MAX_FLOW_STEPS:
                return
            if kind == "fill" and self._steps and self._steps[-1].get("type") == "fill":
                prev = self._steps[-1]
                same_target = (
                    (ev.get("selector") and prev.get("selector") == ev.get("selector"))
                    or (ev.get("text") and prev.get("text") == ev.get("text"))
                )
                if same_target:
                    prev["value"] = str(ev.get("value") or "")[:2000]
                    self._last_interaction_ts = time.monotonic()
                    return
            if kind == "scroll" and self._steps and self._steps[-1].get("type") == "scroll":
                prev = self._steps[-1]
                prev_dy = int(prev.get("delta_y") or 520)
                cur_dy = int(ev.get("delta_y") or 520)
                if (prev_dy >= 0) == (cur_dy >= 0):
                    prev["rounds"] = min(15, int(prev.get("rounds") or 1) + 1)
                    self._last_interaction_ts = time.monotonic()
                    return
            if kind == "click":
                # Keep relative coordinate fallback enabled automatically if no DOM selector & no text.
                if not ev.get("selector") and not ev.get("text"):
                    ev = {**ev, "use_coord_fallback": True}
            norm = normalize_flow_step(ev)
            if norm is not None:
                self._steps.append(norm)
                if kind in ("click", "fill", "press"):
                    self._last_interaction_ts = time.monotonic()

    def start(self, profile_id: str) -> dict[str, Any]:
        self.stop()
        prof, profile_dir = _running_profile_info(profile_id)
        session = cdp.CDPBrowserSession(profile_dir, timeout=6.0)
        initial_url = ""
        installed: dict[str, str] = {}
        try:
            sid, target_info = session.attach_page(activate=True)
            tid = _target_id_of(target_info)
            _bring_window_front_best_effort(session, sid, profile_dir)
            self._installed_targets = {}
            self._register_on_target(session, sid, tid)
            installed = dict(self._installed_targets)
            polled = _eval_world(session, sid, "moltskin_rec", _RECORDER_DRAIN_JS) or {}
            initial_url = str(polled.get("url") or "")
        except Exception:
            session.close()
            raise

        init_steps: list[dict[str, Any]] = []
        if initial_url.startswith(("http://", "https://")) and "/workbench/" not in initial_url:
            nav = normalize_flow_step({"type": "navigate", "url": initial_url})
            if nav is not None:
                init_steps.append(nav)

        with self._lock:
            self._active = True
            self._profile_id = profile_id
            self._profile_name = str(prof.get("name") or profile_id)
            self._profile_dir = profile_dir
            self._steps = init_steps
            self._last_url = initial_url
            self._last_interaction_ts = time.monotonic()
            self._last_error = ""
            self._installed_targets = installed
            self._stop_event = threading.Event()
            self._thread = threading.Thread(
                target=self._loop,
                args=(session,),
                daemon=True,
                name="moltskin-flow-recorder",
            )
            self._thread.start()
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._active = False
            ev = self._stop_event
            th = self._thread
            self._thread = None
        ev.set()
        if th is not None and th.is_alive():
            th.join(timeout=2.5)
        return self.status()

    def _loop(self, session: cdp.CDPBrowserSession | None) -> None:
        cur_session = session
        try:
            while not self._stop_event.wait(0.14):
                with self._lock:
                    if not self._active or self._profile_dir is None:
                        break
                    pdir = self._profile_dir
                try:
                    if cur_session is None:
                        cur_session = cdp.CDPBrowserSession(pdir, timeout=4.0)
                        self._installed_targets = {}
                    sid, target_info = cur_session.attach_page()
                    tid = _target_id_of(target_info)
                    if tid not in self._installed_targets:
                        self._register_on_target(cur_session, sid, tid)
                    polled = _eval_world(cur_session, sid, "moltskin_rec", _RECORDER_DRAIN_JS)
                    if not isinstance(polled, dict):
                        continue
                    if not polled.get("installed"):
                        _eval_world(cur_session, sid, "moltskin_rec", _RECORDER_JS)
                        polled = _eval_world(cur_session, sid, "moltskin_rec", _RECORDER_DRAIN_JS) or {}
                except cdp.CDPError as exc:
                    if cur_session is not None:
                        try:
                            cur_session.close()
                        except Exception:  # noqa: BLE001
                            pass
                        cur_session = None
                        self._installed_targets = {}
                    if exc.code in ("CDP_UNAVAILABLE", "CDP_CONNECT_FAILED"):
                        with self._lock:
                            self._last_error = "目标浏览器窗口已关闭，录制自动结束"
                            self._active = False
                        break
                    continue
                except Exception as exc:  # noqa: BLE001
                    with self._lock:
                        self._last_error = str(exc)[:200]
                    continue

                events = polled.get("events") or []
                for ev in events:
                    if isinstance(ev, dict):
                        self._append_recorded_event(ev)

                cur_url = str(polled.get("url") or "")
                if cur_url.startswith(("http://", "https://")) and "/workbench/" not in cur_url:
                    with self._lock:
                        prev_url = self._last_url
                        since_interact = time.monotonic() - self._last_interaction_ts
                        if cur_url != prev_url:
                            self._last_url = cur_url
                            # Only synthesize a standalone navigate step when user typed/jumped URL manually,
                            # not when a recorded click/Enter just triggered navigation naturally.
                            if not self._steps or (since_interact > 2.5 and not events):
                                nav = normalize_flow_step({"type": "navigate", "url": cur_url})
                                if nav is not None and len(self._steps) < MAX_FLOW_STEPS:
                                    self._steps.append(nav)
        finally:
            targets = dict(self._installed_targets)
            self._installed_targets = {}
            if cur_session is not None:
                try:
                    self._cleanup_on_session(cur_session, targets)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    cur_session.close()
                except Exception:  # noqa: BLE001
                    pass


flow_recorder = FlowRecorderManager()

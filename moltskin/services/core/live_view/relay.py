"""Persistent loopback CDP viewport relay: target attachment, viewport fitting, input, and control."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
from typing import Any

from .. import cdp, launcher
from .relay_transport import _RelayTransportMixin
from .ws_server import _ServerWebSocketConn, _normalize_url

_ALLOWED_MOUSE_TYPES = {"mouseMoved", "mousePressed", "mouseReleased"}
_ALLOWED_MOUSE_BUTTONS = {"none", "left", "right", "middle", "back", "forward"}
_ALLOWED_KEY_TYPES = {"keyDown", "keyUp", "rawKeyDown", "char"}


class LiveViewportRelay(_RelayTransportMixin):
    """Persistent loopback CDP screencast & input session for a single profile."""

    _IDLE_PAUSE_SEC = 15.0
    _IDLE_CLOSE_SEC = 60.0
    _META_SYNC_SEC = 3.0

    def __init__(
        self,
        profile_id: str,
        profile_dir: Path,
        target_id: str = "",
        *,
        max_width: int = 1600,
        max_height: int = 1080,
        quality: int = 78,
        stage_width: int = 0,
        stage_height: int = 0,
        dpr: float = 1.0,
        passive: bool = False,
        on_idle_close: Any = None,
    ) -> None:
        self.profile_id = profile_id
        self.profile_dir = Path(profile_dir)
        self._passive = bool(passive)
        self._on_idle_close = on_idle_close
        self.dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        if self._passive:
            # Passive sidebar/monitor previews only occupy ~320-480px; capping decode/encode
            # resolution and FPS cuts Chromium JPEG + GPU readback CPU by >75% per window.
            self.max_width = max(320, min(960, int(max_width)))
            self.max_height = max(240, min(640, int(max_height)))
            self.quality = max(35, min(64, int(quality)))
            self._every_nth_frame = 3
        else:
            self.max_width = max(320, min(2880, int(max_width)))
            self.max_height = max(240, min(1800, int(max_height)))
            self.quality = max(35, min(92, int(quality)))
            self._every_nth_frame = 2

        port, ws_path = cdp.read_devtools_endpoint(self.profile_dir, timeout=5.0)
        self._ws = cdp._LoopbackWebSocket(port, ws_path, timeout=1.5)
        self._send_lock = threading.Lock()
        self._op_lock = threading.RLock()
        self._frame_cond = threading.Condition()
        self._reply_cond = threading.Condition()
        self._wake_event = threading.Event()

        self._next_id = 0
        self._awaiting_ids: set[int] = set()
        self._pending_replies: dict[int, dict[str, Any]] = {}
        self._closed = False
        self._cleanup_done = False
        self._last_error = ""

        self._frame_seq = 0
        self._latest_frame: dict[str, Any] | None = None
        self._latest_jpeg: bytes = b""
        self._last_cursor: tuple[dict[str, Any], float] | None = None
        self._last_human_input_ts = 0.0
        self._last_activity_event: tuple[dict[str, Any], float] | None = None

        self._cdp_session_id = ""
        self._target_id = target_id
        self._current_url = ""
        self._current_title = ""
        self._viewport_w = 1280
        self._viewport_h = 800
        self._last_fit_request: tuple[int, int] = (int(stage_width or 0), int(stage_height or 0))
        self._last_activity = time.monotonic()
        self._last_user_click_ts = 0.0
        self._pending_switch_target = ""
        self._needs_screencast_refresh_at = 0.0
        self._closing_targets: set[str] = set()
        self._host_minimized = not passive
        self._screencast_running = False
        self._no_client_since: float | None = time.monotonic()
        self._ws_attach_grace_until = time.monotonic() + 8.0

        self._clients_lock = threading.Lock()
        self._ws_clients: set[_ServerWebSocketConn] = set()
        # Owned by LiveViewportManager under its lock. Allow one grace period
        # for the first viewer and another whenever the UI requests a session.
        self._ws_attach_pending = True

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name=f"live-cdp-{profile_id[:8]}",
            daemon=True,
        )
        self._reader_thread.start()
        try:
            self._call("Target.setDiscoverTargets", {"discover": True}, timeout=3.0)
            self._attach_and_start(target_id)
            if not passive:
                if stage_width >= 400 and stage_height >= 300:
                    try:
                        self._fit_stage_locked(stage_width, stage_height, keep_minimized=False)
                    except Exception:
                        pass
                launcher.activate_panel_window_fast()
        except Exception:
            self.close()
            raise

        self._housekeep_thread = threading.Thread(
            target=self._housekeep_loop,
            name=f"live-hk-{profile_id[:8]}",
            daemon=True,
        )
        self._housekeep_thread.start()

    def _page_targets(self) -> list[dict[str, Any]]:
        infos = self._call("Target.getTargets", timeout=3.0).get("targetInfos") or []
        pages: list[dict[str, Any]] = []
        for info in infos:
            if info.get("type") != "page":
                continue
            url = str(info.get("url") or "")
            if url.startswith("devtools://") or url.startswith("chrome-extension://"):
                continue
            pages.append(
                {
                    "target_id": info["targetId"],
                    "title": info.get("title") or "",
                    "url": url,
                    "active": info["targetId"] == self._target_id,
                }
            )
        return pages

    def _pick_target(self, target_id: str = "") -> dict[str, Any]:
        pages = self._page_targets()
        if target_id:
            for p in pages:
                if p["target_id"] == target_id:
                    return p
        if pages:
            for p in pages:
                if (
                    "/workbench/" not in p["url"]
                    and p["url"] != "about:blank"
                    and not p["url"].startswith("chrome://")
                ):
                    return p
            return pages[0]
        fallback_url = "https://www.google.com"
        try:
            from .. import chromium as _chromium, db as _db
            with _db.session() as conn:
                row = conn.execute(
                    "SELECT id FROM sessions WHERE profile_id=? AND state IN ('starting','running') ORDER BY started_at DESC LIMIT 1",
                    (self.profile_id,),
                ).fetchone()
            if row and row["id"]:
                fallback_url = _chromium.workbench_url(row["id"])
        except Exception:
            pass
        created = self._call("Target.createTarget", {"url": fallback_url, "background": True})
        return {"target_id": created["targetId"], "title": "", "url": fallback_url, "active": True}

    def _attach_and_start(self, target_id: str = "") -> None:
        with self._op_lock:
            if self._cdp_session_id:
                self._screencast_running = False
                try:
                    self._call("Emulation.setFocusEmulationEnabled", {"enabled": False}, session_id=self._cdp_session_id, timeout=1.0)
                except Exception:
                    pass
                try:
                    self._call("Page.stopScreencast", session_id=self._cdp_session_id, timeout=1.0)
                except Exception:
                    pass
                try:
                    self._call("Target.detachFromTarget", {"sessionId": self._cdp_session_id}, timeout=1.0)
                except Exception:
                    pass
                self._cdp_session_id = ""

            target = self._pick_target(target_id)
            attached = self._call(
                "Target.attachToTarget",
                {"targetId": target["target_id"], "flatten": True},
            )
            sid = attached["sessionId"]
            self._cdp_session_id = sid
            self._target_id = target["target_id"]
            self._current_url = str(target.get("url") or "")
            self._current_title = str(target.get("title") or "")

            # On macOS Cocoa, Dock-miniaturized NSWindows stop ui::Compositor frame generation.
            # If a window was previously minimized, restore it to hidden-normal behind Moltskin so
            # 60fps screencast & screenshots render immediately without jumping to the foreground.
            try:
                win_chk = self._call("Browser.getWindowForTarget", {"targetId": target["target_id"]}, timeout=1.5)
                if (win_chk.get("bounds") or {}).get("windowState") == "minimized":
                    self._call(
                        "Browser.setWindowBounds",
                        {"windowId": win_chk["windowId"], "bounds": {"windowState": "normal"}},
                        timeout=1.5,
                    )
                    launcher.hide_profile_window_fast(self.profile_dir)
                    launcher.activate_panel_window_fast()
                    time.sleep(0.06)
            except Exception:
                pass

            self._call("Page.enable", session_id=sid)
            # IncrementCapturerCount(stay_hidden=false) in Chromium C++: keeps WebContents actively
            # compositing 60fps frames even on background tabs & minimized windows WITHOUT calling
            # Target.activateTarget (zero macOS window z-order jump!).
            try:
                self._call("Emulation.setFocusEmulationEnabled", {"enabled": True}, session_id=sid, timeout=1.5)
            except Exception:
                pass

            # Query exact CSS layout viewport BEFORE capturing initial frame so click coordinates
            # match 1:1 from millisecond zero regardless of window aspect ratio!
            try:
                metrics = self._call("Page.getLayoutMetrics", session_id=sid, timeout=2.0)
                vp = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
                cw = int(vp.get("clientWidth") or 0)
                ch = int(vp.get("clientHeight") or 0)
                if cw > 0 and ch > 0:
                    self._viewport_w = cw
                    self._viewport_h = ch
            except Exception:
                pass

            self._ensure_screencast_locked(restart=False, capture_frame=True)

    def wait_frame(self, last_seq: int, timeout: float = 0.8) -> dict[str, Any] | None:
        with self._frame_cond:
            if self._frame_seq <= last_seq and not self._closed:
                self._frame_cond.wait(timeout=timeout)
            if self._latest_frame and self._latest_frame["seq"] > last_seq:
                return dict(self._latest_frame)
            return None

    def _fit_stage_locked(self, target_vp_w: int, target_vp_h: int, *, keep_minimized: bool = True) -> None:
        sid = self._cdp_session_id
        if not sid or not self._target_id:
            return
        vp_w = max(500, min(1920, int(target_vp_w)))
        vp_h = max(360, min(1300, int(target_vp_h)))
        win = self._call("Browser.getWindowForTarget", {"targetId": self._target_id}, timeout=1.5)
        wid = win["windowId"]
        bounds = win.get("bounds") or {}
        if bounds.get("windowState") in ("minimized", "maximized", "fullscreen"):
            self._call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}}, timeout=1.5)
            bounds = (self._call("Browser.getWindowBounds", {"windowId": wid}, timeout=1.5).get("bounds") or {})
        try:
            metrics = self._call("Page.getLayoutMetrics", session_id=sid, timeout=1.5)
            vp = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
            cur_vw = int(vp.get("clientWidth") or self._viewport_w)
            cur_vh = int(vp.get("clientHeight") or self._viewport_h)
        except Exception:
            cur_vw, cur_vh = self._viewport_w, self._viewport_h
        cur_ww = int(bounds.get("width") or cur_vw)
        cur_wh = int(bounds.get("height") or (cur_vh + 87))
        chrome_dx = max(0, min(40, cur_ww - cur_vw))
        chrome_dy = max(60, min(150, cur_wh - cur_vh)) if cur_wh > cur_vh else 87

        self._last_fit_request = (vp_w, vp_h)
        self.max_width = max(self.max_width, min(2880, int(round(vp_w * self.dpr))))
        self.max_height = max(self.max_height, min(1800, int(round(vp_h * self.dpr))))
        self._call(
            "Browser.setWindowBounds",
            {"windowId": wid, "bounds": {"windowState": "normal", "width": vp_w + chrome_dx, "height": vp_h + chrome_dy}},
            timeout=1.5,
        )
        time.sleep(0.06)
        try:
            metrics2 = self._call("Page.getLayoutMetrics", session_id=sid, timeout=1.5)
            vp2 = metrics2.get("cssLayoutViewport") or metrics2.get("layoutViewport") or {}
            if int(vp2.get("clientWidth") or 0) > 0 and int(vp2.get("clientHeight") or 0) > 0:
                self._viewport_w = int(vp2["clientWidth"])
                self._viewport_h = int(vp2["clientHeight"])
        except Exception:
            self._viewport_w, self._viewport_h = vp_w, vp_h
        self._ensure_screencast_locked(restart=True, capture_frame=True)
        if keep_minimized and self._host_minimized:
            if sys.platform == "darwin":
                launcher.hide_profile_window_fast(self.profile_dir)
            launcher.activate_panel_window_fast()

    def snapshot_state(self) -> dict[str, Any]:
        return {
            "target_id": self._target_id,
            "url": self._current_url,
            "title": self._current_title,
            "viewport": {"width": self._viewport_w, "height": self._viewport_h},
            "tabs": self._page_targets(),
        }

    def mark_human_input(self) -> None:
        """Record genuine human live-view input (never called for CDP automation broadcasts)."""
        self._last_human_input_ts = time.monotonic()

    def last_human_input_ts(self) -> float:
        """Monotonic timestamp of the last genuine human live-view input, or 0.0 if none."""
        return float(getattr(self, "_last_human_input_ts", 0.0) or 0.0)

    def human_active_within(self, seconds: float, *, now: float | None = None) -> bool:
        """Return True if genuine human live-view input occurred within ``seconds``."""
        ts = self.last_human_input_ts()
        if ts <= 0.0:
            return False
        cur = time.monotonic() if now is None else float(now)
        return (cur - ts) <= max(0.0, float(seconds))

    def dispatch_events(self, events: list[dict[str, Any]]) -> int:
        self.touch()
        sid = self._cdp_session_id
        if not sid or self._closed:
            raise cdp.CDPError("CDP_CLOSED", "实时投屏连接已断开", 409)
        sent = 0
        for ev in events:
            kind = str(ev.get("kind") or "")
            if kind == "mouse":
                mtype = str(ev.get("type") or "")
                if mtype not in _ALLOWED_MOUSE_TYPES:
                    continue
                if mtype == "mousePressed":
                    self._last_user_click_ts = time.monotonic()
                button = str(ev.get("button") or "none")
                if button not in _ALLOWED_MOUSE_BUTTONS:
                    button = "left"
                buttons_mask = int(ev.get("buttons") or (1 if (mtype == "mousePressed" and button == "left") else 0))
                params: dict[str, Any] = {
                    "type": mtype,
                    "x": float(ev.get("x") or 0),
                    "y": float(ev.get("y") or 0),
                    "button": button,
                    "buttons": buttons_mask,
                    "modifiers": int(ev.get("modifiers") or 0),
                }
                if mtype in ("mousePressed", "mouseReleased"):
                    params["clickCount"] = max(1, int(ev.get("clickCount") or 1))
                if mtype == "mousePressed" or (mtype == "mouseMoved" and buttons_mask != 0):
                    params["force"] = 0.5
                self._send_async("Input.dispatchMouseEvent", params, session_id=sid)
                sent += 1
            elif kind == "wheel":
                self._send_async(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseWheel",
                        "x": float(ev.get("x") or 0),
                        "y": float(ev.get("y") or 0),
                        "deltaX": float(ev.get("deltaX") or 0),
                        "deltaY": float(ev.get("deltaY") or 0),
                        "modifiers": int(ev.get("modifiers") or 0),
                    },
                    session_id=sid,
                )
                sent += 1
            elif kind == "key":
                ktype = str(ev.get("type") or "")
                if ktype not in _ALLOWED_KEY_TYPES:
                    continue
                params = {
                    "type": ktype,
                    "modifiers": int(ev.get("modifiers") or 0),
                }
                if ev.get("key"):
                    params["key"] = str(ev["key"])
                if ev.get("code"):
                    params["code"] = str(ev["code"])
                if ev.get("text"):
                    params["text"] = str(ev["text"])
                if ev.get("unmodifiedText"):
                    params["unmodifiedText"] = str(ev["unmodifiedText"])
                if ev.get("windowsVirtualKeyCode") is not None:
                    vk = int(ev["windowsVirtualKeyCode"])
                    params["windowsVirtualKeyCode"] = vk
                    params["nativeVirtualKeyCode"] = vk
                if isinstance(ev.get("commands"), list) and ev["commands"]:
                    params["commands"] = [str(c) for c in ev["commands"][:4]]
                self._send_async("Input.dispatchKeyEvent", params, session_id=sid)
                sent += 1
            elif kind in ("insertText", "text"):
                text = str(ev.get("text") or "")
                if text:
                    self._send_async("Input.insertText", {"text": text}, session_id=sid)
                    sent += 1
        if sent:
            # Only accepted WebSocket/REST live input counts as human activity; automation
            # cursor broadcasts update the visual preview only.
            self.mark_human_input()
        return sent

    def control(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        self.touch()
        body = payload or {}
        if self._closed:
            raise cdp.CDPError("CDP_CLOSED", "实时投屏连接已断开", 409)

        with self._op_lock:
            sid = self._cdp_session_id
            if not sid:
                raise cdp.CDPError("CDP_CLOSED", "实时投屏会话未就绪", 409)

            if action == "navigate":
                url = _normalize_url(str(body.get("url") or ""))
                if not url:
                    raise cdp.CDPError("INVALID_URL", "请输入有效的网址", 422)
                self._call("Page.navigate", {"url": url}, session_id=sid)
                self._current_url = url
            elif action == "reload":
                self._call("Page.reload", session_id=sid)
            elif action in ("back", "forward"):
                hist = self._call("Page.getNavigationHistory", session_id=sid)
                idx = int(hist.get("currentIndex") or 0)
                entries = hist.get("entries") or []
                next_idx = idx - 1 if action == "back" else idx + 1
                if 0 <= next_idx < len(entries):
                    entry = entries[next_idx]
                    self._call("Page.navigateToHistoryEntry", {"entryId": entry["id"]}, session_id=sid)
                    self._current_url = str(entry.get("url") or self._current_url)
            elif action == "switch_tab":
                tid = str(body.get("target_id") or "")
                if not tid:
                    raise cdp.CDPError("MISSING_TARGET", "缺少标签页 ID", 422)
                if tid != self._target_id:
                    self._attach_and_start(tid)
            elif action == "new_tab":
                url = _normalize_url(str(body.get("url") or "https://www.google.com")) or "about:blank"
                created = self._call("Target.createTarget", {"url": url, "background": True})
                self._attach_and_start(created["targetId"])
            elif action == "close_tab":
                tid = str(body.get("target_id") or self._target_id)
                pages = self._page_targets()
                if len(pages) <= 1:
                    self._call("Page.navigate", {"url": "https://www.google.com"}, session_id=sid)
                else:
                    self._closing_targets.add(tid)
                    remaining = [p for p in pages if p["target_id"] != tid]
                    if tid == self._target_id and remaining:
                        next_tid = remaining[-1]["target_id"]
                        self._attach_and_start(next_tid)
                    try:
                        self._call("Target.closeTarget", {"targetId": tid}, timeout=2.0)
                    except Exception:
                        self._closing_targets.discard(tid)
            elif action in ("minimize_window", "restore_window"):
                self._host_minimized = action == "minimize_window"
                if self._host_minimized and sys.platform == "darwin":
                    launcher.hide_profile_window_fast(self.profile_dir)
                    launcher.activate_panel_window_fast()
                else:
                    win = self._call("Browser.getWindowForTarget", {"targetId": self._target_id})
                    state = "minimized" if self._host_minimized else "normal"
                    self._call(
                        "Browser.setWindowBounds",
                        {"windowId": win["windowId"], "bounds": {"windowState": state}},
                    )
                    if not self._host_minimized:
                        try:
                            self._call("Target.activateTarget", {"targetId": self._target_id}, timeout=1.5)
                        except Exception:
                            pass
                        try:
                            from .. import window_manager as _wm
                            _wm.bring_profile_to_front(self.profile_dir)
                        except Exception:
                            pass
            elif action == "fit_viewport":
                w = int(body.get("width") or 1280)
                h = int(body.get("height") or 800)
                if body.get("dpr") is not None:
                    self.dpr = max(1.0, min(2.0, float(body["dpr"] or 1.0)))
                if body.get("quality") is not None:
                    self.quality = max(35, min(92, int(body["quality"] or self.quality)))
                self._fit_stage_locked(w, h, keep_minimized=True)
            else:
                raise cdp.CDPError("UNSUPPORTED_ACTION", f"不支持的控制动作：{action}", 422)

            state = self.snapshot_state()
        self._broadcast_meta()
        return state

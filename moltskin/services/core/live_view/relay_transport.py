"""CDP RPC transport, screencast fanout, reader loop, and housekeeping mixin for LiveViewportRelay."""

from __future__ import annotations

import base64
import socket
import time
from typing import Any

from .. import cdp, launcher
from .ws_server import _ServerWebSocketConn


class _RelayTransportMixin:
    """Screencast lifecycle, WebSocket client fanout, CDP messaging, and background loops."""

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def is_alive(self) -> bool:
        return not self._closed and self._reader_thread.is_alive()

    @property
    def has_ws_clients(self) -> bool:
        with self._clients_lock:
            return bool(self._ws_clients)

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    def _signal_housekeep(self) -> None:
        ev = getattr(self, "_wake_event", None)
        if ev is not None:
            ev.set()

    def _screencast_params(self) -> dict[str, Any]:
        return {
            "format": "jpeg",
            "quality": int(getattr(self, "quality", 78)),
            "maxWidth": int(getattr(self, "max_width", 1600)),
            "maxHeight": int(getattr(self, "max_height", 1080)),
            "everyNthFrame": int(getattr(self, "_every_nth_frame", 2)),
            "sendLastFrame": True,
        }

    def _pause_screencast_locked(self) -> None:
        sid = getattr(self, "_cdp_session_id", "")
        if not sid or self._closed or not getattr(self, "_screencast_running", False):
            return
        self._screencast_running = False
        try:
            self._call("Page.stopScreencast", session_id=sid, timeout=1.0)
        except Exception:
            pass
        try:
            self._call("Emulation.setFocusEmulationEnabled", {"enabled": False}, session_id=sid, timeout=1.0)
        except Exception:
            pass

    def _ensure_screencast_locked(
        self,
        *,
        restart: bool = False,
        capture_frame: bool = True,
    ) -> None:
        sid = getattr(self, "_cdp_session_id", "")
        if not sid or self._closed:
            return
        try:
            self._call("Emulation.setFocusEmulationEnabled", {"enabled": True}, session_id=sid, timeout=1.5)
        except Exception:
            pass
        if restart and getattr(self, "_screencast_running", False):
            self._screencast_running = False
            try:
                self._call("Page.stopScreencast", session_id=sid, timeout=1.0)
            except Exception:
                pass
        if not getattr(self, "_screencast_running", False):
            try:
                self._call("Page.startScreencast", self._screencast_params(), session_id=sid, timeout=2.0)
                self._screencast_running = True
            except Exception as exc:
                # Chromium 159 returns ServerError("Screencast is already active") if a
                # previous stop raced; recover cleanly instead of skipping captureScreenshot.
                if "already active" in str(exc).lower():
                    self._screencast_running = True
                    if restart:
                        try:
                            self._call("Page.stopScreencast", session_id=sid, timeout=1.0)
                            self._call("Page.startScreencast", self._screencast_params(), session_id=sid, timeout=2.0)
                        except Exception:
                            pass
        if capture_frame:
            try:
                shot = self._call(
                    "Page.captureScreenshot",
                    {"format": "jpeg", "quality": self.quality},
                    session_id=sid,
                    timeout=2.5,
                )
                b64 = shot.get("data") or ""
                if b64:
                    self._store_and_emit_frame(b64, self._viewport_w, self._viewport_h)
            except Exception:
                pass

    def _resume_screencast_locked(self) -> None:
        self._ensure_screencast_locked(restart=False, capture_frame=True)

    def prepare_for_client(self, grace_sec: float = 8.0) -> None:
        """Guard relay from idle pause/reap while a newly issued WS session connects."""
        now = time.monotonic()
        self._no_client_since = None
        self._ws_attach_grace_until = max(getattr(self, "_ws_attach_grace_until", 0.0), now + max(1.0, float(grace_sec)))
        self.touch()
        if hasattr(self, "_op_lock") and getattr(self, "_cdp_session_id", "") and not getattr(self, "_screencast_running", True):
            self._needs_screencast_refresh_at = now
            self._signal_housekeep()

    def add_ws_client(self, client: _ServerWebSocketConn) -> None:
        with self._clients_lock:
            self._ws_clients.add(client)
        self._no_client_since = None
        self._ws_attach_grace_until = 0.0
        self.touch()
        if hasattr(self, "_op_lock") and getattr(self, "_cdp_session_id", ""):
            # Always schedule a fresh snapshot/resume on client attach so switching back
            # to a static page never stays stuck on a stale cached bitmap.
            self._needs_screencast_refresh_at = time.monotonic()
            self._signal_housekeep()
        try:
            client.send_json({"type": "meta", **self.snapshot_state()})
            with self._frame_cond:
                lf = dict(self._latest_frame) if self._latest_frame else None
                jb = self._latest_jpeg
                lc = self._last_cursor
                la = getattr(self, "_last_activity_event", None)
            if lf and jb:
                client.send_binary_frame(
                    {
                        "seq": lf["seq"],
                        "w": lf["metadata"]["deviceWidth"],
                        "h": lf["metadata"]["deviceHeight"],
                        "url": lf.get("url") or self._current_url,
                        "title": lf.get("title") or self._current_title,
                    },
                    jb,
                )
            now_mono = time.monotonic()
            if lc is not None and (now_mono - lc[1]) < 15.0:
                client.send_json({**lc[0], "replay": True})
            if la is not None and (now_mono - la[1]) < 4.0:
                rem_ms = max(500, int((4.0 - (now_mono - la[1])) * 1000))
                client.send_json({**la[0], "hold_ms": rem_ms})
        except Exception:
            self.remove_ws_client(client)

    def remove_ws_client(self, client: _ServerWebSocketConn) -> None:
        with self._clients_lock:
            self._ws_clients.discard(client)
            empty = not self._ws_clients
        if empty:
            self._no_client_since = time.monotonic()
            self._signal_housekeep()
        client.close()

    def _broadcast_meta(self) -> None:
        try:
            state = self.snapshot_state()
        except Exception:
            return
        msg = {"type": "meta", **state}
        with self._clients_lock:
            clients = list(self._ws_clients)
        for c in clients:
            try:
                c.send_json(msg)
            except Exception:
                self.remove_ws_client(c)

    def broadcast_cursor(self, x: float, y: float, vw: float, vh: float, pressed: bool) -> None:
        """Record/broadcast the visual CDP automation cursor for preview and replay only.

        Does not update human-input activity timestamps; hibernate protection must only
        consider genuine human live-view input (see LiveViewportRelay.dispatch_events).
        """
        if self._closed:
            return
        if pressed and self.has_ws_clients:
            self._needs_screencast_refresh_at = time.monotonic() + 0.18
            self._signal_housekeep()
        msg = {
            "type": "cursor",
            "x": round(x, 1),
            "y": round(y, 1),
            "vw": int(round(vw or self._viewport_w)),
            "vh": int(round(vh or self._viewport_h)),
            "pressed": bool(pressed),
        }
        with self._frame_cond:
            self._last_cursor = (msg, time.monotonic())
        with self._clients_lock:
            clients = list(self._ws_clients)
        if not clients:
            return
        for c in clients:
            try:
                c.send_json(msg)
            except Exception:
                self.remove_ws_client(c)

    def broadcast_activity(self, op: str = "") -> None:
        if self._closed:
            return
        now_mono = time.monotonic()
        msg = {"type": "activity", "op": str(op or "")}
        with self._frame_cond:
            prev = getattr(self, "_last_activity_event", None)
            if prev is not None and (now_mono - prev[1]) < 0.6 and prev[0].get("op") == msg["op"]:
                return
            self._last_activity_event = (msg, now_mono)
        with self._clients_lock:
            clients = list(self._ws_clients)
        if not clients:
            return
        for c in clients:
            try:
                c.send_json(msg)
            except Exception:
                self.remove_ws_client(c)

    def _broadcast_frame(self, frame_meta: dict[str, Any], jpeg_bytes: bytes) -> None:
        with self._clients_lock:
            clients = list(self._ws_clients)
        if not clients:
            return
        header = {
            "seq": frame_meta["seq"],
            "w": frame_meta["metadata"]["deviceWidth"],
            "h": frame_meta["metadata"]["deviceHeight"],
            "url": frame_meta.get("url") or self._current_url,
            "title": frame_meta.get("title") or self._current_title,
        }
        for c in clients:
            try:
                c.send_binary_frame(header, jpeg_bytes)
            except Exception:
                self.remove_ws_client(c)

    def _send_async(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        await_reply: bool = False,
    ) -> int:
        if method in ("Runtime.enable", "Debugger.enable", "Console.enable"):
            raise cdp.CDPError("CDP_FORBIDDEN_METHOD", f"反检测安全策略禁止调用 {method}", 422)
        with self._send_lock:
            if self._closed:
                raise cdp.CDPError("CDP_CLOSED", "实时投屏连接已关闭", 409)
            self._next_id += 1
            call_id = self._next_id
            if await_reply:
                with self._reply_cond:
                    self._awaiting_ids.add(call_id)
            msg: dict[str, Any] = {"id": call_id, "method": method}
            if params:
                msg["params"] = params
            if session_id:
                msg["sessionId"] = session_id
            try:
                self._ws.send_json(msg)
            except BaseException:
                if await_reply:
                    with self._reply_cond:
                        self._awaiting_ids.discard(call_id)
                raise
            return call_id

    def _call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        call_id = self._send_async(method, params, session_id=session_id, await_reply=True)
        deadline = time.monotonic() + timeout
        try:
            with self._reply_cond:
                while call_id not in self._pending_replies:
                    if self._closed:
                        raise cdp.CDPError("CDP_CLOSED", self._last_error or "实时投屏连接已关闭", 409)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise cdp.CDPError("CDP_TIMEOUT", f"{method} 响应超时", 504)
                    self._reply_cond.wait(timeout=min(remaining, 0.4))
                incoming = self._pending_replies.pop(call_id)
        finally:
            with self._reply_cond:
                self._awaiting_ids.discard(call_id)
                self._pending_replies.pop(call_id, None)
        if "error" in incoming:
            err = incoming["error"] or {}
            raise cdp.CDPError(
                "CDP_COMMAND_ERROR",
                f"{method} 调用失败：{err.get('message', err)}",
                422,
            )
        return incoming.get("result") or {}

    def _store_and_emit_frame(self, b64_data: str, dev_w: float, dev_h: float) -> None:
        if not b64_data:
            return
        try:
            jpeg_bytes = base64.b64decode(b64_data)
        except Exception:
            return
        w = int(round(dev_w)) if dev_w and dev_w > 0 else self._viewport_w
        h = int(round(dev_h)) if dev_h and dev_h > 0 else self._viewport_h
        self._viewport_w = w
        self._viewport_h = h
        with self._frame_cond:
            self._frame_seq += 1
            frame_obj = {
                "seq": self._frame_seq,
                "data": b64_data,
                "metadata": {
                    "deviceWidth": w,
                    "deviceHeight": h,
                    "scrollOffsetX": 0,
                    "scrollOffsetY": 0,
                    "pageScaleFactor": 1,
                },
                "url": self._current_url,
                "title": self._current_title,
            }
            self._latest_frame = frame_obj
            self._latest_jpeg = jpeg_bytes
            self._frame_cond.notify_all()
        self._broadcast_frame(frame_obj, jpeg_bytes)

    def _reader_loop(self) -> None:
        try:
            while not self._closed:
                try:
                    msg = self._ws.recv_json()
                except socket.timeout:
                    continue
                except cdp.CDPError as exc:
                    if exc.code == "CDP_TIMEOUT":
                        continue
                    raise
                if "id" in msg:
                    msg_id = int(msg["id"])
                    with self._reply_cond:
                        if msg_id in self._awaiting_ids:
                            self._pending_replies[msg_id] = msg
                            self._reply_cond.notify_all()
                    continue

                method = msg.get("method")
                params = msg.get("params") or {}

                if method == "Page.screencastFrame" and msg.get("sessionId") == self._cdp_session_id:
                    frame_sid = params.get("sessionId")
                    if frame_sid is not None:
                        try:
                            self._send_async(
                                "Page.screencastFrameAck",
                                {"sessionId": frame_sid},
                                session_id=self._cdp_session_id,
                            )
                        except Exception:
                            pass
                    meta = params.get("metadata") or {}
                    self._store_and_emit_frame(
                        params.get("data") or "",
                        float(meta.get("deviceWidth") or self._viewport_w),
                        float(meta.get("deviceHeight") or self._viewport_h),
                    )
                elif method == "Page.frameNavigated" and msg.get("sessionId") == self._cdp_session_id:
                    frame = params.get("frame") or {}
                    if not frame.get("parentId"):
                        self._current_url = str(frame.get("url") or self._current_url)
                        if self.has_ws_clients:
                            self._needs_screencast_refresh_at = time.monotonic() + 0.15
                            self._signal_housekeep()
                elif method == "Page.loadEventFired" and msg.get("sessionId") == self._cdp_session_id:
                    if self.has_ws_clients:
                        self._needs_screencast_refresh_at = time.monotonic() + 0.05
                        self._signal_housekeep()
                elif method == "Target.targetInfoChanged":
                    info = params.get("targetInfo") or {}
                    if info.get("targetId") == self._target_id:
                        self._current_url = str(info.get("url") or self._current_url)
                        self._current_title = str(info.get("title") or self._current_title)
                elif method == "Target.targetCreated":
                    info = params.get("targetInfo") or {}
                    if info.get("type") == "page":
                        url = str(info.get("url") or "")
                        if not url.startswith("devtools://") and not url.startswith("chrome-extension://"):
                            opener = info.get("openerId")
                            if opener == self._target_id or (time.monotonic() - self._last_user_click_ts) < 2.0:
                                self._pending_switch_target = str(info.get("targetId") or "")
                                self._signal_housekeep()
                elif method == "Target.targetDestroyed":
                    dead_id = str(params.get("targetId") or "")
                    if dead_id in self._closing_targets:
                        self._closing_targets.discard(dead_id)
                    elif dead_id and dead_id == self._target_id:
                        self._pending_switch_target = "__FALLBACK__"
                        self._signal_housekeep()
        except Exception as exc:
            self._last_error = str(exc)
        finally:
            self._closed = True
            self._cleanup_sockets(send_cdp_stop=False)
            cb = self._on_idle_close
            if callable(cb):
                try:
                    cb(self.profile_id, self)
                except Exception:
                    pass

    def _housekeep_loop(self) -> None:
        """Handles async popup switches, idle screencast pause/reap, and periodic tab-bar sync."""
        last_meta = 0.0
        while not self._closed:
            now = time.monotonic()
            wait_s = 1.0
            if self._pending_switch_target:
                wait_s = 0.0
            elif self._needs_screencast_refresh_at:
                wait_s = max(0.0, min(1.0, self._needs_screencast_refresh_at - now))
            if wait_s > 0:
                self._wake_event.wait(timeout=wait_s)
            self._wake_event.clear()
            if self._closed:
                break

            pending = self._pending_switch_target
            if pending:
                self._pending_switch_target = ""
                try:
                    with self._op_lock:
                        tid = "" if pending == "__FALLBACK__" else pending
                        self._attach_and_start(tid)
                        if self._host_minimized and self._target_id:
                            launcher.activate_panel_window_fast()
                    if self.has_ws_clients:
                        self._broadcast_meta()
                except Exception:
                    pass
                continue

            now = time.monotonic()
            with self._clients_lock:
                has_clients = bool(self._ws_clients)

            in_attach_grace = now < getattr(self, "_ws_attach_grace_until", 0.0)
            if self._needs_screencast_refresh_at and now >= self._needs_screencast_refresh_at:
                self._needs_screencast_refresh_at = 0.0
                if has_clients or in_attach_grace:
                    try:
                        with self._op_lock:
                            self._ensure_screencast_locked(restart=False, capture_frame=True)
                        if has_clients:
                            self._broadcast_meta()
                    except Exception:
                        pass

            if not has_clients:
                if in_attach_grace:
                    continue
                no_client_since = self._no_client_since
                if no_client_since is None:
                    self._no_client_since = now
                    no_client_since = now
                idle_without_clients = now - no_client_since
                if self._screencast_running and idle_without_clients >= self._IDLE_PAUSE_SEC:
                    try:
                        with self._op_lock:
                            self._pause_screencast_locked()
                    except Exception:
                        pass
                idle_since_activity = now - max(self._last_activity, no_client_since)
                if idle_without_clients >= self._IDLE_CLOSE_SEC and idle_since_activity >= 30.0:
                    cb = self._on_idle_close
                    self.close()
                    if callable(cb):
                        try:
                            cb(self.profile_id, self)
                        except Exception:
                            pass
                    break
                continue

            if (now - last_meta) >= self._META_SYNC_SEC:
                last_meta = now
                self._broadcast_meta()

    def _cleanup_sockets(self, *, send_cdp_stop: bool) -> None:
        if self._cleanup_done:
            return
        self._cleanup_done = True
        self._closed = True
        self._screencast_running = False
        self._signal_housekeep()
        with self._clients_lock:
            clients = list(self._ws_clients)
            self._ws_clients.clear()
        for c in clients:
            c.close()
        if send_cdp_stop:
            try:
                if self._cdp_session_id:
                    with self._send_lock:
                        self._next_id += 1
                        self._ws.send_json(
                            {
                                "id": self._next_id,
                                "method": "Emulation.setFocusEmulationEnabled",
                                "params": {"enabled": False},
                                "sessionId": self._cdp_session_id,
                            }
                        )
                        self._next_id += 1
                        self._ws.send_json(
                            {
                                "id": self._next_id,
                                "method": "Page.stopScreencast",
                                "sessionId": self._cdp_session_id,
                            }
                        )
            except Exception:
                pass
        try:
            self._ws.close()
        except Exception:
            pass
        with self._reply_cond:
            self._awaiting_ids.clear()
            self._pending_replies.clear()
            self._reply_cond.notify_all()
        with self._frame_cond:
            self._frame_cond.notify_all()

    def close(self) -> None:
        self._cleanup_sockets(send_cdp_stop=not self._closed)

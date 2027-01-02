"""Persistent per-profile CDP dialog watcher for asynchronous JS modals (Issue #386).

Chromium's ``PageHandler::HandleJavaScriptDialog`` only knows about a modal if
that specific ``PageHandler`` instance had ``Page.enable`` active *before* the
dialog opened. Because Moltskin's per-command CDP sessions are short-lived, an
asynchronous ``alert``/``confirm``/``prompt`` fired after a ``click`` returns
used to leave no CDP session able to dismiss it.

This module lazily maintains one lightweight background CDP connection per
automation-driven profile (zero footprint for manual browsing, never enabling
``Runtime``, ``Debugger``, or ``Console`` domains) that keeps ``Page.enable``
attached on interacted page targets so:
  1. Async dialogs are captured in ``Page.javascriptDialogOpening`` and tracked
     until ``Page.javascriptDialogClosed``.
  2. Subsequent page actions fail fast with ``UNEXPECTED_DIALOG`` instead of
     blocking for 30s on a frozen renderer.
  3. ``handle_dialog`` dispatches ``Page.handleJavaScriptDialog`` over the same
     persistent session that owns ``pending_dialog_``, recovering immediately.
"""

from __future__ import annotations

from pathlib import Path
import socket
import threading
import time
from typing import Any

from .cdp_common import CDPError


def unexpected_dialog_error(dialog: dict[str, Any]) -> CDPError:
    dtype = str(dialog.get("type") or "dialog")
    msg = str(dialog.get("message") or "")[:300]
    detail = f"：{msg}" if msg else ""
    return CDPError(
        "UNEXPECTED_DIALOG",
        f"当前页面存在未处理的 {dtype} 弹窗（阻塞主线程）{detail}。请先调用 handle_dialog(accept=True/False) 处理该弹窗。",
        409,
    )


def _profile_key(profile_dir: str | Path) -> str:
    try:
        return str(Path(profile_dir).resolve())
    except OSError:
        return str(profile_dir)


def _read_endpoint_fast(profile_dir: str | Path) -> tuple[int, str] | None:
    port_file = Path(profile_dir) / "DevToolsActivePort"
    if not port_file.is_file() or port_file.is_symlink():
        return None
    try:
        lines = port_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if len(lines) >= 2 and lines[0].strip().isdigit():
        port = int(lines[0].strip())
        ws_path = lines[1].strip()
        if 1 <= port <= 65535 and ws_path.startswith("/"):
            return port, ws_path
    return None


WATCHER_IDLE_TTL_SEC = 600.0


class _ProfileDialogWatcher:
    """Single background loopback CDP socket watching JS dialogs for one profile."""

    def __init__(self, key: str, endpoint: tuple[int, str], ws: Any) -> None:
        self.key = key
        self.endpoint = endpoint
        self._ws = ws
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._closed = False
        self._next_id = 0
        self._last_activity = time.monotonic()
        self._target_to_session: dict[str, str] = {}
        self._session_to_target: dict[str, str] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._next_pending_token = 0
        self._waiters: dict[int, tuple[threading.Event, list[Any]]] = {}
        self._thread = threading.Thread(
            target=self._reader_loop,
            name="cdp-dialog-watcher",
            daemon=True,
        )
        self._thread.start()

    @property
    def is_dead(self) -> bool:
        return self._closed

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            waiters = list(self._waiters.values())
            self._waiters.clear()
            self._pending.clear()
        for ev, box in waiters:
            box.append(CDPError("CDP_CLOSED", "浏览器调试连接已关闭", 409))
            ev.set()
        send_frame = getattr(self._ws, "_send_frame", None)
        if callable(send_frame):
            try:
                with self._send_lock:
                    send_frame(0x8, b"")
            except Exception:
                pass
        sock = getattr(self._ws, "_sock", None)
        if isinstance(sock, socket.socket):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            self._ws.close()
        except Exception:
            pass

    def _reader_loop(self) -> None:
        try:
            while not self._closed:
                try:
                    msg = self._ws.recv_json()
                except CDPError as exc:
                    if exc.code == "CDP_TIMEOUT":
                        with self._lock:
                            has_pending = bool(self._pending)
                        if not has_pending and (time.monotonic() - self._last_activity) >= WATCHER_IDLE_TTL_SEC:
                            break
                        continue
                    break
                except (OSError, EOFError, ValueError):
                    break
                if not isinstance(msg, dict):
                    continue
                self._dispatch_incoming(msg)
        finally:
            self.close()
            with _REGISTRY_LOCK:
                if _WATCHERS.get(self.key) is self:
                    _WATCHERS.pop(self.key, None)

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        if "id" in msg:
            call_id = msg.get("id")
            with self._lock:
                waiter = self._waiters.pop(call_id, None)
            if waiter is not None:
                ev, box = waiter
                box.append(msg)
                ev.set()
            return

        method = msg.get("method")
        params = msg.get("params") or {}
        sid = msg.get("sessionId")
        if method == "Page.javascriptDialogOpening" and sid:
            with self._lock:
                tid = self._session_to_target.get(sid)
                if tid:
                    self._next_pending_token += 1
                    self._pending[tid] = {
                        "type": str(params.get("type") or ""),
                        "message": str(params.get("message") or ""),
                        "default_prompt": str(params.get("defaultPrompt") or ""),
                        "url": str(params.get("url") or ""),
                        "session_id": sid,
                        "opened_at": time.monotonic(),
                        "token": self._next_pending_token,
                    }
        elif method == "Page.javascriptDialogClosed" and sid:
            with self._lock:
                tid = self._session_to_target.get(sid)
                if tid:
                    self._pending.pop(tid, None)
        elif method == "Target.detachedFromTarget":
            det_sid = str(params.get("sessionId") or "")
            if det_sid:
                with self._lock:
                    tid = self._session_to_target.pop(det_sid, None)
                    if tid and self._target_to_session.get(tid) == det_sid:
                        self._target_to_session.pop(tid, None)
                        self._pending.pop(tid, None)
        elif method == "Target.targetDestroyed":
            tid = str(params.get("targetId") or "")
            if tid:
                with self._lock:
                    old_sid = self._target_to_session.pop(tid, None)
                    if old_sid:
                        self._session_to_target.pop(old_sid, None)
                    self._pending.pop(tid, None)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 2.0,
    ) -> dict[str, Any]:
        if method in ("Runtime.enable", "Debugger.enable", "Console.enable"):
            raise CDPError("CDP_FORBIDDEN_METHOD", f"反检测安全策略禁止调用 {method}", 422)
        ev = threading.Event()
        box: list[Any] = []
        with self._lock:
            if self._closed:
                raise CDPError("CDP_CLOSED", "浏览器调试连接已关闭", 409)
            self._next_id += 1
            call_id = self._next_id
            self._waiters[call_id] = (ev, box)
        payload: dict[str, Any] = {"id": call_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        try:
            with self._send_lock:
                self._ws.send_json(payload)
        except Exception as exc:
            with self._lock:
                self._waiters.pop(call_id, None)
            self.close()
            raise CDPError("CDP_CLOSED", "浏览器调试连接已关闭", 409) from exc
        if not ev.wait(timeout=max(0.05, float(timeout))):
            with self._lock:
                self._waiters.pop(call_id, None)
            raise CDPError("CDP_TIMEOUT", "等待浏览器调试响应超时", 504)
        resp = box[0] if box else None
        if isinstance(resp, BaseException):
            raise resp
        if not isinstance(resp, dict):
            raise CDPError("CDP_CLOSED", "浏览器调试连接已关闭", 409)
        if "error" in resp:
            err = resp["error"] or {}
            raise CDPError("CDP_COMMAND_ERROR", f"{method} 调用失败：{err.get('message', err)}", 422)
        return resp.get("result") or {}

    def ensure_target(self, target_id: str) -> bool:
        if not target_id or self._closed:
            return False
        self.touch()
        with self._lock:
            if target_id in self._target_to_session:
                return True
        try:
            attached = self.call(
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
                timeout=2.0,
            )
            sid = str(attached.get("sessionId") or "")
            if not sid:
                return False
        except CDPError:
            return False
        with self._lock:
            if target_id in self._target_to_session:
                # Another thread attached first; detach our duplicate session.
                dup_sid = sid
                sid = ""
            else:
                self._target_to_session[target_id] = sid
                self._session_to_target[sid] = target_id
                dup_sid = ""
        if dup_sid:
            try:
                self.call("Target.detachFromTarget", {"sessionId": dup_sid}, timeout=1.0)
            except CDPError:
                pass
            return True
        try:
            self.call("Page.enable", {}, session_id=sid, timeout=2.0)
            return True
        except CDPError:
            with self._lock:
                if self._target_to_session.get(target_id) == sid:
                    self._target_to_session.pop(target_id, None)
                self._session_to_target.pop(sid, None)
                self._pending.pop(target_id, None)
            try:
                self.call("Target.detachFromTarget", {"sessionId": sid}, timeout=1.0)
            except CDPError:
                pass
            return False

    def session_for_target(self, target_id: str) -> str:
        with self._lock:
            return self._target_to_session.get(target_id, "")

    def get_pending(self, target_id: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._pending.get(target_id)
            return dict(item) if item else None

    def pending_targets(self) -> list[str]:
        with self._lock:
            return list(self._pending)

    def first_pending_target(self) -> str:
        with self._lock:
            for tid in self._pending:
                return tid
            return ""

    def mark_closed(self, target_id: str) -> None:
        with self._lock:
            self._pending.pop(target_id, None)

    def mark_closed_if_same(self, target_id: str, expected: dict[str, Any] | None) -> bool:
        """Clear a pending dialog only if it is still the exact entry identified by ``expected``.

        A page may synchronously open a second dialog while the first one is being handled;
        that new entry carries a fresh token and must survive the post-handle cleanup.
        """
        if not expected:
            return False
        with self._lock:
            current = self._pending.get(target_id)
            if current is None:
                return False
            expected_token = expected.get("token")
            if expected_token is not None:
                same = current.get("token") == expected_token
            else:
                same = (
                    current.get("opened_at") == expected.get("opened_at")
                    and current.get("message") == expected.get("message")
                    and current.get("type") == expected.get("type")
                    and current.get("session_id") == expected.get("session_id")
                )
            if not same:
                return False
            self._pending.pop(target_id, None)
            return True

    def sync_session(self, session_id: str, timeout: float = 1.0) -> None:
        """Issue a browser-process FIFO roundtrip so queued dialogClosed events arrive first."""
        if not session_id or self._closed:
            return
        try:
            self.call("Page.getNavigationHistory", {}, session_id=session_id, timeout=timeout)
        except CDPError:
            pass


_REGISTRY_LOCK = threading.Lock()
_WATCHERS: dict[str, _ProfileDialogWatcher] = {}


def _get_live_watcher(profile_dir: str | Path, *, create: bool = False) -> _ProfileDialogWatcher | None:
    endpoint = _read_endpoint_fast(profile_dir)
    key = _profile_key(profile_dir)
    stale: _ProfileDialogWatcher | None = None
    with _REGISTRY_LOCK:
        existing = _WATCHERS.get(key)
        if existing is not None:
            if not existing.is_dead and endpoint is not None and existing.endpoint == endpoint:
                return existing
            stale = _WATCHERS.pop(key, None)
    if stale is not None:
        stale.close()
    if not create or endpoint is None:
        return None
    from .cdp import _LoopbackWebSocket

    port, ws_path = endpoint
    try:
        ws = _LoopbackWebSocket(port, ws_path, timeout=1.0)
    except (OSError, CDPError):
        return None
    watcher = _ProfileDialogWatcher(key, endpoint, ws)
    try:
        ver = watcher.call("Browser.getVersion", timeout=1.0)
        if not isinstance(ver, dict) or not str(ver.get("product") or "").strip():
            watcher.close()
            return None
        watcher.call("Target.setDiscoverTargets", {"discover": True}, timeout=1.0)
    except CDPError:
        watcher.close()
        return None
    duplicate: _ProfileDialogWatcher | None = None
    with _REGISTRY_LOCK:
        cur = _WATCHERS.get(key)
        if cur is not None and not cur.is_dead and cur.endpoint == endpoint:
            duplicate = watcher
            watcher = cur
        else:
            _WATCHERS[key] = watcher
    if duplicate is not None:
        duplicate.close()
    return watcher


def has_watcher(profile_dir: str | Path) -> bool:
    key = _profile_key(profile_dir)
    with _REGISTRY_LOCK:
        w = _WATCHERS.get(key)
        return bool(w is not None and not w.is_dead)


def ensure_watching(profile_dir: str | Path, target_id: str) -> bool:
    """Lazily attach persistent Page.enable dialog watcher to (profile_dir, target_id)."""
    if not target_id:
        return False
    watcher = _get_live_watcher(profile_dir, create=True)
    if watcher is None:
        return False
    return watcher.ensure_target(target_id)


def pending_dialog(
    profile_dir: str | Path,
    target_id: str,
    *,
    sync: bool = True,
) -> dict[str, Any] | None:
    """Return active unhandled JS dialog metadata for target_id, or None."""
    if not target_id:
        return None
    watcher = _get_live_watcher(profile_dir, create=False)
    if watcher is None:
        return None
    info = watcher.get_pending(target_id)
    if info is None:
        return None
    if sync:
        watcher.sync_session(info.get("session_id", ""), timeout=1.0)
        info = watcher.get_pending(target_id)
        if info is None:
            return None
    return {
        "type": info["type"],
        "message": info["message"],
        "default_prompt": info["default_prompt"],
        "url": info["url"],
    }


def _clear_if_same_pending(watcher: Any, target_id: str, expected: dict[str, Any] | None) -> None:
    """Drop a tracked dialog only when the same pending entry is still registered."""
    if not expected:
        return
    clear_same = getattr(watcher, "mark_closed_if_same", None)
    if callable(clear_same):
        clear_same(target_id, expected)
        return
    current = watcher.get_pending(target_id)
    if current is None:
        return
    expected_token = expected.get("token")
    if expected_token is not None or current.get("token") is not None:
        same = expected_token is not None and current.get("token") == expected_token
    else:
        same = (
            current.get("opened_at") == expected.get("opened_at")
            and current.get("message") == expected.get("message")
            and current.get("type") == expected.get("type")
            and current.get("session_id") == expected.get("session_id")
        )
    if same:
        watcher.mark_closed(target_id)


def first_pending_target(profile_dir: str | Path) -> str:
    """Return target_id of the first genuinely open tracked dialog for profile_dir, if any."""
    watcher = _get_live_watcher(profile_dir, create=False)
    if watcher is None:
        return ""
    lister = getattr(watcher, "pending_targets", None)
    if callable(lister):
        candidates = list(lister())
    else:
        pending_map = getattr(watcher, "_pending", None)
        if isinstance(pending_map, dict):
            candidates = list(pending_map.keys())
        else:
            first = watcher.first_pending_target() if callable(getattr(watcher, "first_pending_target", None)) else ""
            candidates = [first] if first else []
    for tid in candidates:
        info = watcher.get_pending(tid)
        if info is None:
            continue
        # Confirm this candidate wasn't just closed by the user or a synchronous handler;
        # stale entries are dropped and later blocked tabs are still considered.
        watcher.sync_session(info.get("session_id", ""), timeout=1.0)
        current = watcher.get_pending(tid)
        if current is None:
            _clear_if_same_pending(watcher, tid, info)
            continue
        return tid
    return ""


def handle_pending(
    profile_dir: str | Path,
    target_id: str,
    *,
    accept: bool = True,
    prompt_text: str = "",
) -> dict[str, Any] | None:
    """Dismiss/accept a pending JS dialog over the persistent watcher session."""
    if not target_id:
        return None
    watcher = _get_live_watcher(profile_dir, create=False)
    if watcher is None:
        return None
    sid = watcher.session_for_target(target_id)
    if not sid:
        return None
    prev = watcher.get_pending(target_id)
    try:
        watcher.call(
            "Page.handleJavaScriptDialog",
            {"accept": bool(accept), "promptText": str(prompt_text or "")},
            session_id=sid,
            timeout=3.0,
        )
    except CDPError as exc:
        if "No dialog is showing" in exc.message:
            _clear_if_same_pending(watcher, target_id, prev)
            return None
        raise
    _clear_if_same_pending(watcher, target_id, prev)
    out: dict[str, Any] = {
        "target_id": target_id,
        "handled": True,
        "accept": bool(accept),
    }
    if prev:
        out["dialog"] = {
            "type": prev["type"],
            "message": prev["message"],
            "default_prompt": prev["default_prompt"],
        }
    return out


def mark_closed(profile_dir: str | Path, target_id: str) -> None:
    if not target_id:
        return
    watcher = _get_live_watcher(profile_dir, create=False)
    if watcher is not None:
        watcher.mark_closed(target_id)


def stop_watcher(profile_dir: str | Path) -> None:
    key = _profile_key(profile_dir)
    with _REGISTRY_LOCK:
        watcher = _WATCHERS.pop(key, None)
    if watcher is not None:
        watcher.close()

"""Focused regression tests for Issue #429 item 1 (CDP/runtime determinism leftovers).

Covers:
- Dialog watcher: chained synchronous second alert survives ``handle_pending`` cleanup,
  and ``first_pending_target`` skips stale first-tab entries to find a live dialog.
- File upload: plain CSS fast path validates ``INPUT[type=file]`` via ``DOM.describeNode``
  and falls back to container descent when matching an outer wrapper (e.g. ``.dropzone``).
- Persona-clear shortcut: ``trusted_clear_focused_op(..., humanized=False)`` follows the
  target tab persona instead of the host ``sys.platform``.
- Async CDP handshake: ``CancelledError``/failure closes and awaits the underlying writer
  before re-raising the original exception.
- MCP ``run_browser_steps``: omitted/empty ``profile_id`` stays empty for sub-tools so the
  Default Main Browser ``NOT_RUNNING`` auto-relaunch recovery path still works.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import threading
from typing import Any

import pytest

from moltskin.services.core import cdp_async, cdp_dialogs, mcp_server
from moltskin.services.core._mcp import transport
from moltskin.services.core._mcp.transport import ToolError
from moltskin.services.core.cdp_common import CDPError
from moltskin.services.core.cdp_ops import forms_files, input_ops, runner


# ---------------------------------------------------------------------------
# (a) Dialog watcher: chained dialogs & stale-first pending target lookup
# ---------------------------------------------------------------------------


class _BlockingWatcherWS:
    def __init__(self) -> None:
        self._closed = threading.Event()
        self.sent: list[dict[str, Any]] = []

    def recv_json(self) -> dict[str, Any]:
        self._closed.wait(timeout=5.0)
        raise EOFError("closed")

    def send_json(self, msg: dict[str, Any]) -> None:
        self.sent.append(msg)

    def close(self) -> None:
        self._closed.set()


def _new_watcher() -> cdp_dialogs._ProfileDialogWatcher:
    ws = _BlockingWatcherWS()
    return cdp_dialogs._ProfileDialogWatcher("issue429-test", (1, "/devtools/browser/test"), ws)


def _bind_target(watcher: cdp_dialogs._ProfileDialogWatcher, target_id: str, session_id: str) -> None:
    with watcher._lock:
        watcher._target_to_session[target_id] = session_id
        watcher._session_to_target[session_id] = target_id


def _open_dialog(watcher: cdp_dialogs._ProfileDialogWatcher, session_id: str, message: str) -> None:
    watcher._dispatch_incoming(
        {
            "method": "Page.javascriptDialogOpening",
            "sessionId": session_id,
            "params": {"type": "alert", "message": message},
        }
    )


def test_handle_pending_preserves_chained_second_dialog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = _new_watcher()
    _bind_target(watcher, "tab_chain", "sid_chain")
    _open_dialog(watcher, "sid_chain", "first alert")
    first = watcher.get_pending("tab_chain")
    assert first is not None and first["message"] == "first alert"

    def _fake_call(method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float = 2.0):
        assert method == "Page.handleJavaScriptDialog"
        assert session_id == "sid_chain"
        # Page JS synchronously opens a second alert while the first one is handled.
        _open_dialog(watcher, "sid_chain", "second alert")
        return {}

    monkeypatch.setattr(watcher, "call", _fake_call)
    monkeypatch.setattr(cdp_dialogs, "_get_live_watcher", lambda _pdir, *, create=False: watcher)
    try:
        out = cdp_dialogs.handle_pending(tmp_path, "tab_chain", accept=True)
        assert out is not None and out["handled"] is True
        assert out["dialog"]["message"] == "first alert"
        second = watcher.get_pending("tab_chain")
        assert second is not None, "chained second alert must not be wiped by post-handle cleanup"
        assert second["message"] == "second alert"
        assert second["token"] != first["token"]

        # Handling the second dialog with no replacement clears it normally.
        monkeypatch.setattr(watcher, "call", lambda *_a, **_kw: {})
        out2 = cdp_dialogs.handle_pending(tmp_path, "tab_chain", accept=False)
        assert out2 is not None and out2["dialog"]["message"] == "second alert"
        assert watcher.get_pending("tab_chain") is None
    finally:
        watcher.close()
        watcher._thread.join(timeout=2.0)


def test_handle_pending_no_dialog_error_preserves_chained_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = _new_watcher()
    _bind_target(watcher, "tab_chain_err", "sid_chain_err")
    _open_dialog(watcher, "sid_chain_err", "original alert")

    def _fake_call(method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float = 2.0):
        _open_dialog(watcher, "sid_chain_err", "newer alert")
        raise CDPError("CDP_COMMAND_ERROR", "Page.handleJavaScriptDialog 调用失败：No dialog is showing", 422)

    monkeypatch.setattr(watcher, "call", _fake_call)
    monkeypatch.setattr(cdp_dialogs, "_get_live_watcher", lambda _pdir, *, create=False: watcher)
    try:
        assert cdp_dialogs.handle_pending(tmp_path, "tab_chain_err", accept=False) is None
        current = watcher.get_pending("tab_chain_err")
        assert current is not None and current["message"] == "newer alert"
    finally:
        watcher.close()
        watcher._thread.join(timeout=2.0)


def test_first_pending_target_skips_stale_first_tab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = _new_watcher()
    _bind_target(watcher, "tab_stale", "sid_stale")
    _bind_target(watcher, "tab_live", "sid_live")
    _open_dialog(watcher, "sid_stale", "already closed")
    _open_dialog(watcher, "sid_live", "still open")
    assert watcher.pending_targets() == ["tab_stale", "tab_live"]

    def _fake_call(method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float = 2.0):
        if method == "Page.getNavigationHistory" and session_id == "sid_stale":
            # FIFO roundtrip delivers the queued dialogClosed event for the stale tab.
            watcher._dispatch_incoming({"method": "Page.javascriptDialogClosed", "sessionId": "sid_stale"})
        return {}

    monkeypatch.setattr(watcher, "call", _fake_call)
    monkeypatch.setattr(cdp_dialogs, "_get_live_watcher", lambda _pdir, *, create=False: watcher)
    try:
        assert cdp_dialogs.first_pending_target(tmp_path) == "tab_live"
        assert watcher.get_pending("tab_stale") is None
        live = watcher.get_pending("tab_live")
        assert live is not None and live["message"] == "still open"

        def _fake_call_live(method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float = 2.0):
            if method == "Page.getNavigationHistory" and session_id == "sid_live":
                watcher._dispatch_incoming({"method": "Page.javascriptDialogClosed", "sessionId": "sid_live"})
            return {}

        monkeypatch.setattr(watcher, "call", _fake_call_live)
        assert cdp_dialogs.first_pending_target(tmp_path) == ""
        assert watcher.get_pending("tab_live") is None
    finally:
        watcher.close()
        watcher._thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# (b) File input fast path validates INPUT[type=file] and falls back
# ---------------------------------------------------------------------------


class _FakeUploadSession:
    def __init__(self, profile_dir: Path, mode: str) -> None:
        self.profile_dir = profile_dir
        self.mode = mode  # "file" | "container" | "text"
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.eval_expressions: list[str] = []
        self.marker_token = ""

    def attach_page(self, target_id: str = "", *, activate: bool = False):
        return "sid_upload", {"target_id": target_id or "tab_upload"}

    def call(self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None):
        params = dict(params or {})
        self.calls.append((method, params, session_id))
        if method == "DOM.getDocument":
            if params.get("depth") == 0:
                return {"root": {"nodeId": 1}}
            return {
                "root": {
                    "nodeId": 1,
                    "children": [
                        {
                            "nodeName": "DIV",
                            "attributes": ["class", "dropzone"],
                            "children": [
                                {
                                    "nodeName": "INPUT",
                                    "backendNodeId": 77,
                                    "attributes": [
                                        "type",
                                        "file",
                                        "data-moltskin-upload-target",
                                        self.marker_token,
                                    ],
                                }
                            ],
                        }
                    ],
                }
            }
        if method == "DOM.querySelector":
            return {"nodeId": 10}
        if method == "DOM.describeNode":
            if self.mode == "file":
                return {"node": {"nodeName": "INPUT", "attributes": ["type", "file"]}}
            if self.mode == "container":
                return {"node": {"nodeName": "DIV", "attributes": ["class", "dropzone"]}}
            return {"node": {"nodeName": "INPUT", "attributes": ["type", "text"]}}
        if method == "DOM.setFileInputFiles":
            return {}
        return {}

    def eval_isolated(self, sid: str, expression: str, **kwargs: Any):
        self.eval_expressions.append(expression)
        if "data-moltskin-upload-target', '" in expression:
            match = re.search(r"data-moltskin-upload-target', '([^']+)'", expression)
            if match:
                self.marker_token = match.group(1)
            if self.mode == "text":
                return {"found": True, "is_file": False}
            return {"found": True, "is_file": True}
        return None


def test_set_file_input_direct_file_input_uses_validated_fast_path(tmp_path: Path) -> None:
    files = [str(tmp_path / "clip.png")]
    sess = _FakeUploadSession(tmp_path, "file")
    res = runner.run_sync(
        sess,
        forms_files.set_file_input_op(files, has_video=False, selector="#upload", target_id="tab_upload"),
    )
    assert res["uploaded_count"] == 1
    assert res["files"] == ["clip.png"]
    methods = [m for m, _p, _s in sess.calls]
    assert methods == ["DOM.getDocument", "DOM.querySelector", "DOM.describeNode", "DOM.setFileInputFiles"]
    assert not any(m == "DOM.getDocument" and p.get("depth") == -1 for m, p, _s in sess.calls)
    describe = next(p for m, p, _s in sess.calls if m == "DOM.describeNode")
    assert describe == {"nodeId": 10}
    set_call = next(p for m, p, _s in sess.calls if m == "DOM.setFileInputFiles")
    assert set_call == {"files": files, "nodeId": 10}
    assert sess.eval_expressions == []


def test_set_file_input_container_selector_falls_back_to_inner_file_input(tmp_path: Path) -> None:
    files = [str(tmp_path / "clip.png")]
    sess = _FakeUploadSession(tmp_path, "container")
    res = runner.run_sync(
        sess,
        forms_files.set_file_input_op(files, has_video=False, selector=".dropzone", target_id="tab_upload"),
    )
    assert res["uploaded_count"] == 1
    assert res["files"] == ["clip.png"]
    methods = [m for m, _p, _s in sess.calls]
    assert methods[0:3] == ["DOM.getDocument", "DOM.querySelector", "DOM.describeNode"]
    assert any(m == "DOM.getDocument" and p.get("depth") == -1 for m, p, _s in sess.calls)
    set_call = next(p for m, p, _s in sess.calls if m == "DOM.setFileInputFiles")
    assert set_call == {"files": files, "backendNodeId": 77}
    assert any("data-moltskin-upload-target" in expr for expr in sess.eval_expressions)
    # Tag attribute is always cleaned up.
    assert any("removeAttribute" in expr or "clean(document)" in expr for expr in sess.eval_expressions)


def test_set_file_input_rejects_non_file_fast_path_hit(tmp_path: Path) -> None:
    files = [str(tmp_path / "clip.png")]
    sess = _FakeUploadSession(tmp_path, "text")
    with pytest.raises(CDPError) as exc:
        runner.run_sync(
            sess,
            forms_files.set_file_input_op(files, has_video=False, selector="#name", target_id="tab_upload"),
        )
    assert exc.value.code == "FILE_INPUT_NOT_FOUND"
    assert not any(m == "DOM.setFileInputFiles" for m, _p, _s in sess.calls)


# ---------------------------------------------------------------------------
# (c) trusted_clear_focused_op persona shortcut selection (humanized=False)
# ---------------------------------------------------------------------------


class _FakePersonaSession:
    def __init__(self, apple: bool) -> None:
        self.apple = apple
        self.eval_expressions: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def eval_isolated(self, sid: str, expression: str, **kwargs: Any):
        self.eval_expressions.append(expression)
        return self.apple

    def call(self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None):
        self.calls.append((method, dict(params or {})))
        return {}


@pytest.mark.parametrize(
    ("host_platform", "apple_persona", "expect_meta"),
    [
        ("win32", True, True),   # spoofed macOS persona on Windows host -> Meta+A
        ("linux", True, True),   # spoofed macOS persona on Linux host -> Meta+A
        ("darwin", False, False),  # spoofed Windows persona on macOS host -> Ctrl+A
        ("win32", False, False),
    ],
)
def test_trusted_clear_focused_non_humanized_uses_target_persona_shortcut(
    monkeypatch: pytest.MonkeyPatch,
    host_platform: str,
    apple_persona: bool,
    expect_meta: bool,
) -> None:
    monkeypatch.setattr(input_ops.sys, "platform", host_platform)
    sid = f"sid_issue429_clear_{host_platform}_{'apple' if apple_persona else 'win'}"
    input_ops._PERSONA_APPLE_BY_SID.pop(sid, None)
    sess = _FakePersonaSession(apple_persona)
    try:
        runner.run_sync(sess, input_ops.trusted_clear_focused_op(sid, humanized=False))
    finally:
        input_ops._PERSONA_APPLE_BY_SID.pop(sid, None)

    assert sess.eval_expressions, "persona probe must run even when humanized=False"
    key_events = [p for m, p in sess.calls if m == "Input.dispatchKeyEvent"]
    select_all = next(
        p for p in key_events if p.get("key") == "a" and p.get("type") in ("rawKeyDown", "keyDown")
    )
    modifier_down = next(
        p
        for p in key_events
        if p.get("type") == "rawKeyDown" and p.get("key") in ("Meta", "Control")
    )
    if expect_meta:
        assert select_all["modifiers"] == 4
        assert modifier_down["key"] == "Meta"
        assert modifier_down["code"] == "MetaLeft"
    else:
        assert select_all["modifiers"] == 2
        assert modifier_down["key"] == "Control"
        assert modifier_down["code"] == "ControlLeft"
    assert select_all["commands"] == ["selectAll"]
    # Backspace still runs as the final clear keystroke.
    assert any(p.get("key") == "Backspace" for p in key_events)


# ---------------------------------------------------------------------------
# (d) cdp_async connect handshake cleanup on CancelledError / BaseException
# ---------------------------------------------------------------------------


class _FakeAsyncWriter:
    def __init__(self) -> None:
        self.closed = False
        self.waited_closed = False
        self.writes: list[bytes] = []

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return default

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.waited_closed = True


def test_async_connect_cancelled_handshake_closes_writer_and_reraises(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = _FakeAsyncWriter()

    class _BlockingHandshakeReader:
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def readuntil(self, separator: bytes = b"\r\n\r\n") -> bytes:
            self.started.set()
            await asyncio.Event().wait()
            return b""  # pragma: no cover

    reader = _BlockingHandshakeReader()

    async def _fake_open_connection(host: str, port: int, limit: int = 0):
        return reader, writer

    monkeypatch.setattr(cdp_async.asyncio, "open_connection", _fake_open_connection)

    async def _run() -> None:
        task = asyncio.create_task(
            cdp_async._AsyncLoopbackWebSocket.connect(9222, "/devtools/browser/cancel", timeout=5.0)
        )
        await asyncio.wait_for(reader.started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert writer.closed is True
        assert writer.waited_closed is True

    asyncio.run(_run())


def test_async_connect_failed_handshake_closes_writer_and_keeps_cdperror(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = _FakeAsyncWriter()

    class _RejectingReader:
        async def readuntil(self, separator: bytes = b"\r\n\r\n") -> bytes:
            return b"HTTP/1.1 403 Forbidden\r\n\r\n"

    reader = _RejectingReader()

    async def _fake_open_connection(host: str, port: int, limit: int = 0):
        return reader, writer

    monkeypatch.setattr(cdp_async.asyncio, "open_connection", _fake_open_connection)

    async def _run() -> None:
        with pytest.raises(CDPError) as exc:
            await cdp_async._AsyncLoopbackWebSocket.connect(9222, "/devtools/browser/reject", timeout=5.0)
        assert exc.value.code == "CDP_HANDSHAKE_FAILED"
        assert writer.closed is True
        assert writer.waited_closed is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# (e) run_browser_steps keeps empty profile_id for default-browser auto-relaunch
# ---------------------------------------------------------------------------


def test_run_browser_steps_preserves_empty_profile_id_for_default_autorelaunch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = transport._DEFAULT_PROFILE_CACHE
    saved_cache = dict(cache)
    cache.clear()
    # Simulate a stale cached default profile id whose Default Main Browser was stopped.
    cache["default"] = "pf_default_personal"
    running = {"value": False}
    launches: list[str] = []
    requests: list[tuple[str, str]] = []

    def _fake_request(method: str, path: str, **kwargs: Any) -> Any:
        requests.append((method, path))
        if method == "POST" and path == "/default-browser/launch":
            launches.append(path)
            running["value"] = True
            return {"profile": {"id": "pf_default_personal"}}
        if method == "POST" and path == "/profiles/pf_default_personal/pages/navigate":
            if not running["value"]:
                raise ToolError("[NOT_RUNNING] Profile is not running. Call launch_profile(profile_id) first.")
            return {
                "target_id": "tab_default",
                "url": kwargs["json"]["url"],
                "title": "",
                "ready_state": "complete",
            }
        if method == "POST" and path == "/profiles/pf_explicit/pages/navigate":
            return {
                "target_id": "tab_explicit",
                "url": kwargs["json"]["url"],
                "title": "",
                "ready_state": "complete",
            }
        raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(mcp_server, "_request", _fake_request)
    try:
        res = mcp_server.run_browser_steps(
            [{"action": "navigate", "url": "https://example.com/"}]
        )
        assert res["ok"] is True, res
        assert res["profile_id"] == "pf_default_personal"
        assert res["target_id"] == "tab_default"
        assert launches == ["/default-browser/launch"]
        # First attempt got NOT_RUNNING, then relaunch happened and the step retried.
        assert requests.count(("POST", "/profiles/pf_default_personal/pages/navigate")) == 2

        # Explicit profile IDs keep their existing behavior (no default-browser relaunch).
        cache.clear()
        cache["default"] = "pf_default_personal"
        running["value"] = False
        launches.clear()
        requests.clear()
        res2 = mcp_server.run_browser_steps(
            [{"action": "navigate", "url": "https://example.org/"}],
            profile_id="pf_explicit",
        )
        assert res2["ok"] is True, res2
        assert res2["profile_id"] == "pf_explicit"
        assert res2["target_id"] == "tab_explicit"
        assert launches == []
        assert requests == [("POST", "/profiles/pf_explicit/pages/navigate")]
    finally:
        cache.clear()
        cache.update(saved_cache)

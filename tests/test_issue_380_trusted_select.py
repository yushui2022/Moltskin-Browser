"""Regression tests for Issue #380: trusted keyboard interaction for <select>."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from typing import Any

import pytest

from chromium.native import default_binary
from moltskin._platforms import current
from moltskin.services.core import cdp, cdp_async, cdp_dialogs
from moltskin.services.core.cdp_common import CDPError
from moltskin.services.core.cdp_ops import forms_files, runner


def test_plan_select_keys_cross_os_and_onchange_safety():
    # 1. Unique single-char jump works identically on macOS, Windows, and Linux (even with onchange)
    info_single = {
        "single_char": "d",
        "multi_prefix": "",
        "is_multiple": False,
        "is_listbox": False,
        "cur_enabled_idx": 0,
        "target_enabled_idx": 3,
        "enabled_count": 5,
        "has_onchange_attr": True,
    }
    for plat in ("darwin", "win32", "linux"):
        assert forms_files._plan_select_keys(info_single, platform=plat) == ["d"]

    # 2. Emoji-prefixed option (no TypeAhead) uses arrows on Win/Linux and macOS listbox, fallback on macOS closed menu
    info_emoji = {
        "single_char": "",
        "multi_prefix": "",
        "is_multiple": False,
        "is_listbox": False,
        "cur_enabled_idx": 0,
        "target_enabled_idx": 2,
        "enabled_count": 5,
        "has_onchange_attr": False,
    }
    assert forms_files._plan_select_keys(info_emoji, platform="win32") == ["ArrowDown", "ArrowDown"]
    assert forms_files._plan_select_keys(info_emoji, platform="linux") == ["ArrowDown", "ArrowDown"]
    assert forms_files._plan_select_keys(info_emoji, platform="darwin") == []
    assert forms_files._plan_select_keys({**info_emoji, "is_listbox": True}, platform="darwin") == [
        "ArrowDown",
        "ArrowDown",
    ]

    # 3. Single-jump Home / End / adjacent arrow work even with onchange on Win/Linux
    info_end = {**info_emoji, "target_enabled_idx": 4, "has_onchange_attr": True}
    assert forms_files._plan_select_keys(info_end, platform="win32") == ["End"]
    info_home = {**info_emoji, "cur_enabled_idx": 3, "target_enabled_idx": 0, "has_onchange_attr": True}
    assert forms_files._plan_select_keys(info_home, platform="linux") == ["Home"]
    info_adj = {**info_emoji, "cur_enabled_idx": 1, "target_enabled_idx": 2, "has_onchange_attr": True}
    assert forms_files._plan_select_keys(info_adj, platform="win32") == ["ArrowDown"]

    # 4. Multi-step paths are suppressed when inline onchange is present to avoid premature navigation
    info_multi_nav = {
        "single_char": "",
        "multi_prefix": "new y",
        "is_multiple": False,
        "is_listbox": False,
        "cur_enabled_idx": 0,
        "target_enabled_idx": 3,
        "enabled_count": 6,
        "has_onchange_attr": True,
    }
    assert forms_files._plan_select_keys(info_multi_nav, platform="darwin") == []
    assert forms_files._plan_select_keys(info_multi_nav, platform="win32") == []
    assert forms_files._plan_select_keys({**info_multi_nav, "has_onchange_attr": False}, platform="darwin") == [
        "n",
        "e",
        "w",
        "Space",
        "y",
    ]

    # 5. Multiple select safely defers to fallback
    assert forms_files._plan_select_keys({**info_single, "is_multiple": True}, platform="win32") == []


def test_select_option_trusted_op_handles_onchange_navigation_context_loss():
    class _NavLossSession:
        def __init__(self):
            self.eval_count = 0
            self.keys: list[str] = []

        def eval_isolated(self, sid, expr, await_promise=True):
            self.eval_count += 1
            if self.eval_count == 1:
                return {
                    "inspected": True,
                    "matched": True,
                    "already_selected": False,
                    "target_value": "next",
                    "target_index": 1,
                    "cur_enabled_idx": 0,
                    "target_enabled_idx": 1,
                    "enabled_count": 2,
                    "is_multiple": False,
                    "is_listbox": False,
                    "has_onchange_attr": True,
                    "page_url": "https://example.test/start",
                    "single_char": "n",
                    "multi_prefix": "",
                    "multi_changes": 0,
                }
            if self.eval_count == 2:
                return None  # focus
            raise CDPError("CDP_COMMAND_ERROR", "Runtime.evaluate 调用失败：Execution context was destroyed.")

        def call(self, method, params=None, *, session_id=None):
            if method == "Input.dispatchKeyEvent" and (params or {}).get("type") == "keyDown":
                self.keys.append(str((params or {}).get("key") or ""))
            return {}

    sess = _NavLossSession()
    verified, keystrokes, recovered = runner.run_sync(
        sess,
        forms_files._select_option_trusted_op("sid_1", "#nav", "next", find_expr="document.querySelector('#nav')", speed=4.0),
    )
    assert verified is True
    assert keystrokes == 1
    assert recovered is False
    assert sess.keys == ["n"]


@contextmanager
def _serve_select_page():
    html = """<!doctype html><html><head><meta charset="utf-8"></head><body>
      <select id="s1">
        <option value="a">Alpha</option>
        <option value="b">Bravo</option>
        <option value="x" disabled>Disabled</option>
        <option value="c">\U0001f1fa\U0001f1f8 United States</option>
        <option value="d">Delta</option>
        <option value="e">Denmark</option>
        <option value="ny1">New Jersey</option>
        <option value="ny2">New York</option>
        <option value="nb1">Foo&#160;Bar</option>
        <option value="nb2">Foo&#160;Baz</option>
        <option value="cn">中国</option>
      </select>
      <select id="lb" size="4">
        <option value="1">One</option>
        <option value="2">\U0001f1fa\U0001f1f8 Two</option>
        <option value="3">Three</option>
      </select>
      <select id="navSel" onchange="location.hash='#picked-' + this.value">
        <option value="stay">Stay</option>
        <option value="go">GoNow</option>
      </select>
      <script>
        window.__ev = {};
        for (const id of ['s1', 'lb', 'navSel']) {
          window.__ev[id] = [];
          const el = document.getElementById(id);
          for (const t of ['input', 'change']) {
            el.addEventListener(t, (e) => {
              window.__ev[id].push({ t, trusted: Boolean(e.isTrusted), val: el.value });
            });
          }
        }
      </script>
    </body></html>""".encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as srv:
        t = Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield srv.server_port
        finally:
            srv.shutdown()
            t.join()


@pytest.mark.skipif(os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1", reason="requires native Chromium")
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_native_trusted_select_interaction(tmp_path: Path, use_async: bool):
    binary = current.resolve_chromium_binary(Path(os.getenv("MOLTSKIN_CHROMIUM_BINARY") or default_binary()))
    with _serve_select_page() as port:
        url = f"http://127.0.0.1:{port}/"
        proc = subprocess.Popen(
            [
                str(binary),
                f"--user-data-dir={tmp_path}",
                "--remote-debugging-port=0",
                "--headless=new",
                "--window-size=1280,800",
                "--no-first-run",
                "--no-default-browser-check",
                *current.disposable_keychain_args(),
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            def inv(name: str, *args: Any, **kw: Any) -> Any:
                fn = getattr(cdp_async if use_async else cdp, name)
                return asyncio.run(fn(tmp_path, *args, **kw)) if use_async else fn(tmp_path, *args, **kw)

            tab = inv("navigate", url, wait_until="load")["target_id"]

            # 1. Single-char unique TypeAhead -> 1 trusted keystroke, isTrusted === true
            r1 = inv("fill", "#s1", "b", target_id=tab, humanize_input=True, speed=4.0)
            assert r1["verified"] is True
            assert not r1.get("recovered")
            assert r1["keystrokes"] == 1
            ev1 = inv("evaluate", "window.__ev.s1.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "b" for e in ev1)

            # 2. Immediate consecutive fill (<1s) resets TypeAhead cleanly via blur+focus
            inv("evaluate", "window.__ev.s1 = []", target_id=tab)
            r2 = inv("fill", "#s1", "Delta", target_id=tab, humanize_input=True, speed=4.0)
            assert r2["verified"] is True
            assert not r2.get("recovered")
            ev2 = inv("evaluate", "window.__ev.s1.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "d" for e in ev2)

            # 3. Multi-char TypeAhead ("Denmark" after "Delta")
            inv("evaluate", "window.__ev.s1 = []", target_id=tab)
            r3 = inv("fill", "#s1", "Denmark", target_id=tab, humanize_input=True, speed=4.0)
            assert r3["verified"] is True
            assert not r3.get("recovered")
            ev3 = inv("evaluate", "window.__ev.s1.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "e" for e in ev3)

            # 3b. Multi-char TypeAhead containing ASCII space ("New York" after "New Jersey")
            inv("evaluate", "window.__ev.s1 = []", target_id=tab)
            r3b = inv("fill", "#s1", "New York", target_id=tab, humanize_input=True, speed=4.0)
            assert r3b["verified"] is True
            assert not r3b.get("recovered")
            ev3b = inv("evaluate", "window.__ev.s1.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "ny2" for e in ev3b)

            # 3c. Non-breaking space option never crashes dispatch_key_op
            r3c = inv("fill", "#s1", "nb2", target_id=tab, humanize_input=True, speed=4.0)
            assert r3c["verified"] is True
            assert inv("evaluate", "document.getElementById('s1').value", target_id=tab)["result"] == "nb2"

            # 4. CJK BMP label ("中国")
            inv("evaluate", "window.__ev.s1 = []", target_id=tab)
            r4 = inv("fill", "#s1", "中国", target_id=tab, humanize_input=True, speed=4.0)
            assert r4["verified"] is True
            assert not r4.get("recovered")
            ev4 = inv("evaluate", "window.__ev.s1.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "cn" for e in ev4)

            # 5. Emoji-prefixed option: trusted arrows on Win/Linux, clean verified fallback on macOS
            inv("evaluate", "window.__ev.s1 = []", target_id=tab)
            r5 = inv("fill", "#s1", "c", target_id=tab, humanize_input=True, speed=4.0)
            assert r5["verified"] is True
            assert inv("evaluate", "document.getElementById('s1').value", target_id=tab)["result"] == "c"
            if sys.platform != "darwin":
                assert not r5.get("recovered")
                ev5 = inv("evaluate", "window.__ev.s1.slice()", target_id=tab)["result"]
                assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "c" for e in ev5)

            # 6. Listbox (size=4) selects emoji-prefixed option via trusted ArrowDown on ALL OSes incl. macOS
            r6 = inv("fill", "#lb", "2", target_id=tab, humanize_input=True, speed=4.0)
            assert r6["verified"] is True
            assert not r6.get("recovered")
            ev6 = inv("evaluate", "window.__ev.lb.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "2" for e in ev6)

            # 7. Inline onchange triggering hash/URL navigation succeeds with trusted change event
            r7 = inv("fill", "#navSel", "go", target_id=tab, humanize_input=True, speed=4.0)
            assert r7["verified"] is True
            assert not r7.get("recovered")
            assert inv("evaluate", "location.hash", target_id=tab)["result"] == "#picked-go"
            ev7 = inv("evaluate", "window.__ev.navSel.slice()", target_id=tab)["result"]
            assert any(e["t"] == "change" and e["trusted"] is True and e["val"] == "go" for e in ev7)

            # 8. Already-selected option emits zero spurious change events
            inv("evaluate", "window.__ev.lb = []", target_id=tab)
            r8 = inv("fill", "#lb", "2", target_id=tab, humanize_input=True, speed=4.0)
            assert r8["verified"] is True
            assert r8["keystrokes"] == 0
            assert inv("evaluate", "window.__ev.lb", target_id=tab)["result"] == []

            # 9. Disabled option is rejected cleanly
            r9 = inv("fill", "#s1", "x", target_id=tab, humanize_input=True, speed=4.0)
            assert r9["verified"] is False

            # 10. Fast mode (humanize_input=False) preserves direct JS fast path
            r10 = inv("fill", "#s1", "a", target_id=tab, humanize_input=False)
            assert r10["verified"] is True
            assert r10["keystrokes"] == 0
            assert inv("evaluate", "document.getElementById('s1').value", target_id=tab)["result"] == "a"
        finally:
            cdp_dialogs.stop_watcher(tmp_path)
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

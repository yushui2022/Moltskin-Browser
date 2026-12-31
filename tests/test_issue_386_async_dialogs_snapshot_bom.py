"""Regression tests for Issue #386:
1. Async JS confirm/alert/prompt captured by persistent dialog watcher and recovered via handle_dialog.
2. handle_dialog_op uses activate=False (no 30s Emulation.setFocusEmulationEnabled stall).
3. snapshot & locate support styled opacity:0 checkboxes/radios (while excluding hidden containers)
   and Shadow DOM <slot> buttons (e.g. <he-button>) in document order without max_elements starvation.
4. CLI run / batch / _read_text_arg strip leading UTF-8 BOM (PowerShell 5.1 stdin pipe).
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import subprocess
from threading import Thread
import time
from typing import Any

import pytest

from chromium.native import default_binary
from moltskin._browser_cli import commands as cli_commands
from moltskin._browser_cli import profiles as cli_profiles
from moltskin._platforms import current
from moltskin.services.core import cdp, cdp_async, cdp_dialogs, cdp_ops
from moltskin.services.core.cdp_ops import runner


def test_handle_dialog_op_uses_activate_false_by_default(tmp_path: Path):
    seen_attach: list[tuple[str, bool]] = []
    seen_calls: list[tuple[str, dict[str, Any], str | None]] = []

    class _FakeSess:
        profile_dir = tmp_path

        def attach_page(self, target_id: str = "", *, activate: bool = False):
            seen_attach.append((target_id, activate))
            return ("sid_dlg", {"target_id": target_id or "tab_1", "url": "https://example.com"})

        def call(self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None):
            seen_calls.append((method, dict(params or {}), session_id))
            return {}

    res = runner.run_sync(
        _FakeSess(),
        cdp_ops.handle_dialog_op(accept=False, prompt_text="", target_id="tab_1"),
    )
    assert seen_attach == [("tab_1", False)]
    assert seen_calls == [("Page.handleJavaScriptDialog", {"accept": False, "promptText": ""}, "sid_dlg")]
    assert res == {"target_id": "tab_1", "handled": True, "accept": False}


def test_handle_dialog_op_routes_through_persistent_watcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    handled_calls: list[tuple[Path, str, bool, str]] = []

    monkeypatch.setattr(cdp_dialogs, "has_watcher", lambda pdir: True)
    monkeypatch.setattr(cdp_dialogs, "first_pending_target", lambda pdir: "tab_async")

    def _fake_handle_pending(pdir, tid, *, accept=True, prompt_text=""):
        handled_calls.append((Path(pdir), tid, accept, prompt_text))
        return {
            "target_id": tid,
            "handled": True,
            "accept": accept,
            "dialog": {"type": "confirm", "message": "Leave?", "default_prompt": ""},
        }

    monkeypatch.setattr(cdp_dialogs, "handle_pending", _fake_handle_pending)

    class _FailIfAttachedSess:
        profile_dir = tmp_path

        def attach_page(self, *_a, **_kw):
            raise AssertionError("should not open a new page session when persistent watcher handled dialog")

    res = runner.run_sync(
        _FailIfAttachedSess(),
        cdp_ops.handle_dialog_op(accept=False, prompt_text=""),
    )
    assert handled_calls == [(tmp_path, "tab_async", False, "")]
    assert res["handled"] is True
    assert res["target_id"] == "tab_async"
    assert res["dialog"]["message"] == "Leave?"


def test_cli_run_and_read_text_arg_strip_utf8_bom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import argparse
    import moltskin.browser_cli as browser_cli_facade

    # 1. _read_text_arg strips BOM from stdin and files
    stdin_text = io.StringIO("\ufeffhello")
    stdin_text.isatty = lambda: False  # type: ignore[method-assign]
    monkeypatch.setattr(cli_profiles.sys, "stdin", stdin_text)
    assert cli_profiles._read_text_arg(None, None, allow_stdin=True) == "hello"

    bom_file = tmp_path / "bom.txt"
    bom_file.write_bytes(b"\xef\xbb\xbfhello_file")
    assert cli_profiles._read_text_arg(None, str(bom_file)) == "hello_file"

    # 2. PowerShell 5.1 piping prefixes UTF-8 stdin with \ufeff in `moltskin-browser run`
    fake_stdin = io.StringIO('\ufeffrecord("bom_ok")\n')
    fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
    monkeypatch.setattr(cli_commands.sys, "stdin", fake_stdin)

    executed: list[str] = []

    class _DummyClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

    class _DummySession:
        def __init__(self, *_a, **_kw):
            pass

        def build_namespace(self):
            return {"record": executed.append}

    monkeypatch.setattr(cli_commands, "MoltskinClient", _DummyClient)
    monkeypatch.setattr(browser_cli_facade, "MoltskinClient", _DummyClient)
    monkeypatch.setattr(cli_commands, "MoltskinBrowserSession", _DummySession)

    args = argparse.Namespace(
        code=None,
        file=None,
        base_url="http://127.0.0.1:8765",
        token="tok",
        profile=None,
        mode="auto",
        fast=False,
        human=False,
        agent=None,
        session="",
        draft_only=False,
        create=False,
        no_create=False,
        proxy="",
        kernel="",
        os_family="auto",
    )
    rc = cli_commands._cmd_run(args)
    assert rc == 0
    assert executed == ["bom_ok"]

    # Also test -f file with UTF-8 BOM
    executed.clear()
    bom_py = tmp_path / "script_bom.py"
    bom_py.write_bytes(b'\xef\xbb\xbfrecord("file_bom_ok")\n')
    args.file = str(bom_py)
    assert cli_commands._cmd_run(args) == 0
    assert executed == ["file_bom_ok"]


@contextmanager
def _serve_issue_386_page():
    links = "".join(f'<a href="#item-{i}" style="display:inline-block;margin:2px">Nav {i}</a>' for i in range(95))
    html = f"""<!doctype html><html><head><meta charset="utf-8"><style>
      .overlay-radio {{ position: relative; display: inline-flex; align-items: center; gap: 6px; padding: 4px 8px; }}
      .overlay-radio input {{ opacity: 0; width: 20px; height: 20px; cursor: pointer; }}
      .sr-only-chk {{ opacity: 0; width: 1px; height: 1px; position: absolute; pointer-events: none; }}
      .hidden-wrap {{ opacity: 0; width: 80px; height: 30px; }}
    </style></head><body>
      <div id="toolbar">
        <he-button id="saveBtn">Save draft</he-button>
        <he-button id="nextBtn">Next</he-button>
      </div>
      <div id="form">
        <label class="overlay-radio">
          <input id="arch-x64" name="arch" type="radio" value="x64">
          <span>x64</span>
        </label>
        <div>
          <input id="lang-en" class="sr-only-chk" type="checkbox" value="en">
          <label for="lang-en" style="display:inline-block;padding:6px 12px;border:1px solid #888">English</label>
        </div>
        <div class="hidden-wrap">
          <label><input id="ghost-chk" type="checkbox"><span>Hidden Option</span></label>
        </div>
      </div>
      <div id="nav">{links}</div>
      <script>
        class HeButton extends HTMLElement {{
          constructor() {{
            super();
            const root = this.attachShadow({{ mode: 'open' }});
            root.innerHTML = '<button part="control" style="padding:6px 14px"><span class="content"><slot></slot></span></button>';
          }}
        }}
        customElements.define('he-button', HeButton);
        window.__clicks = {{ save: 0, next: 0 }};
        document.getElementById('saveBtn').addEventListener('click', () => {{
          window.__clicks.save++;
          document.body.dataset.syncConfirm = String(window.confirm('Save draft now?'));
        }});
        document.getElementById('nextBtn').addEventListener('click', () => {{
          window.__clicks.next++;
          setTimeout(() => {{
            document.body.dataset.asyncConfirm = String(
              window.confirm('Changes you made are not saved. Do you want to leave the page?')
            );
          }}, 200);
        }});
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
def test_native_issue_386_async_dialog_recovery_and_snapshot_controls(tmp_path: Path, use_async: bool):
    binary = current.resolve_chromium_binary(Path(os.getenv("MOLTSKIN_CHROMIUM_BINARY") or default_binary()))
    with _serve_issue_386_page() as port:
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

            # 1. Snapshot with max_elements=80 must include Shadow DOM <he-button> <slot> buttons
            #    (not starved by 95 light-DOM links) AND styled opacity:0 checkbox/radio controls,
            #    while still excluding inputs inside an opacity:0 parent container.
            snap = inv("snapshot", target_id=tab, max_elements=80)
            elems = snap["elements"]
            labels = [e["label"] for e in elems]
            assert "Save draft" in labels
            assert "Next" in labels
            assert "x64" in labels
            assert "English" in labels
            assert "Hidden Option" not in labels

            save_el = next(e for e in elems if e["label"] == "Save draft")
            next_el = next(e for e in elems if e["label"] == "Next")
            radio_el = next(e for e in elems if e["label"] == "x64")
            chk_el = next(e for e in elems if e["label"] == "English")
            assert save_el.get("in_shadow") is True
            assert next_el.get("in_shadow") is True
            assert radio_el["tag"] == "input" and radio_el["type"] == "radio"
            assert chk_el["tag"] == "input" and chk_el["type"] == "checkbox"

            # 2. Clicking styled opacity:0 radio & sr-only checkbox toggles them natively
            inv("click", radio_el["ref"], target_id=tab, humanize_input="fast")
            inv("click", chk_el["ref"], target_id=tab, humanize_input="fast")
            checked = inv(
                "evaluate",
                "({radio: document.getElementById('arch-x64').checked, chk: document.getElementById('lang-en').checked})",
                target_id=tab,
            )["result"]
            assert checked == {"radio": True, "chk": True}

            # 3. Synchronous confirm() with dialog='accept' still works cleanly while watcher is active
            sync_res = inv("click", save_el["ref"], target_id=tab, humanize_input="fast", dialog="accept")
            assert sync_res["dialogs"][0]["message"] == "Save draft now?"
            assert inv("evaluate", "document.body.dataset.syncConfirm", target_id=tab)["result"] == "true"

            # 4. Async confirm() fired AFTER click() returns is caught by persistent watcher,
            #    subsequent snapshot fails fast (<2s) with UNEXPECTED_DIALOG,
            #    and handle_dialog(accept=False) recovers immediately (<2s) without 30s stall!
            inv("click", next_el["ref"], target_id=tab, humanize_input="fast")
            time.sleep(0.45)

            t0 = time.monotonic()
            with pytest.raises(cdp.CDPError) as exc_info:
                inv("snapshot", target_id=tab)
            elapsed_fail = time.monotonic() - t0
            assert exc_info.value.code == "UNEXPECTED_DIALOG"
            assert "Changes you made are not saved" in exc_info.value.message
            assert elapsed_fail < 2.0, f"expected fail-fast UNEXPECTED_DIALOG, took {elapsed_fail:.2f}s"

            t1 = time.monotonic()
            dlg_res = inv("handle_dialog", accept=False, target_id=tab)
            elapsed_handle = time.monotonic() - t1
            assert dlg_res["handled"] is True
            assert dlg_res["accept"] is False
            assert elapsed_handle < 2.0, f"expected fast handle_dialog recovery, took {elapsed_handle:.2f}s"

            # 5. Renderer is immediately responsive again and received confirm() === false
            t2 = time.monotonic()
            async_val = inv("evaluate", "document.body.dataset.asyncConfirm", target_id=tab)["result"]
            assert async_val == "false"
            assert time.monotonic() - t2 < 1.5
        finally:
            cdp_dialogs.stop_watcher(tmp_path)
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

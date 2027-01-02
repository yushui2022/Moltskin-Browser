"""Real native Chromium 159 E2E verification for PRs #439 and #441:
- Container (.dropzone) vs direct INPUT[type=file] vs non-file INPUT upload via DOM.setFileInputFiles
- Cross-OS persona fast-mode (humanized=False) input clear (Win32 on macOS & MacIntel on Windows)
- Synchronously chained JS dialogs (alert('Dialog-1'); confirm('Dialog-2')) via dialog watcher
- Atomic Default/Preferences updates across prepare_launch + bookmarks_warmup + real Chromium startup
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import subprocess
import sys
import threading
import time

import pytest

from moltskin.services.core import bookmarks_warmup, cdp, cdp_dialogs, chromium, config, db
from moltskin.services.core._launcher.autofill import _clear_crash_exit_type
from moltskin.services.core.cdp_common import CDPError


@pytest.fixture()
def local_fixture_server():
    html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>PR441 Native E2E</title></head>
<body>
  <div class="dropzone" id="dz">
    <span>Drop files here</span>
    <input type="file" id="hidden-file" style="display:none">
  </div>
  <input type="file" id="direct-file">
  <input type="text" id="username" value="STALE_OLD_VALUE">
  <button id="chain-btn" onclick="setTimeout(() => { window.d1 = true; alert('Dialog-1'); window.d2 = confirm('Dialog-2'); }, 25);">Chain</button>
  <script>
    window.__chordLog = [];
    document.getElementById('username').addEventListener('keydown', (e) => {
      if ((e.key || '').toLowerCase() === 'a' && (e.ctrlKey || e.metaKey)) {
        window.__chordLog.push({ ctrl: !!e.ctrlKey, meta: !!e.metaKey });
      }
    });
  </script>
</body>
</html>
""".encode("utf-8")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, fmt, *args):
            pass

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    srv = _Server(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(
    os.environ.get("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1",
    reason="Requires native Moltskin Chromium binary (MOLTSKIN_TEST_NATIVE_BROWSERS=1)",
)
def test_native_dropzone_upload_cross_os_fast_clear_chained_dialogs_and_atomic_prefs(
    data_dir, tmp_path, monkeypatch, local_fixture_server
):
    monkeypatch.setenv("MOLTSKIN_KEY_BACKEND", "file")
    db.init_db()

    # Deliberately choose the OPPOSITE OS persona from the host OS to prove cross-OS
    # fast-mode (humanized=False) input clearing works in real Blink!
    cross_platform = "windows:19.0.0:x86_64" if sys.platform == "darwin" else "macos:15.5.0:arm64"
    expect_meta = cross_platform.startswith("macos:")

    pdir = config.profile_directory("pf_native_439_441")
    pdir.mkdir(mode=0o700, parents=True)

    # Seed crashed exit_type + bookmarks + prepare_launch Preferences writers (PR #439)
    default_dir = pdir / "Default"
    default_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (default_dir / "Preferences").write_text(
        json.dumps({"profile": {"exit_type": "Crashed"}, "custom_seed": 42}),
        encoding="utf-8",
    )
    _clear_crash_exit_type(pdir)
    bookmarks_warmup.sync_bookmarks_to_chromium_profile(
        pdir, [{"id": "bm_1", "title": "Test", "url": local_fixture_server}]
    )

    cmd, _ = chromium.prepare_launch(
        pdir,
        local_fonts="standard",
        headless=sys.platform != "win32",
        open_dashboard=False,
        chromium_platform=cross_platform,
        do_not_track="on",
        show_bookmark_bar=True,
        port_scan_protection=False,
        startup_urls=(local_fixture_server,),
    )
    assert list(default_dir.glob(".Preferences.*.tmp")) == []
    saved_prefs = json.loads((default_dir / "Preferences").read_text(encoding="utf-8"))
    assert saved_prefs["custom_seed"] == 42
    assert saved_prefs["profile"]["exit_type"] == "Normal"
    assert saved_prefs["enable_do_not_track"] is True

    sample_file = tmp_path / "avatar_upload.txt"
    sample_file.write_text("hello-upload-441", encoding="utf-8")

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 15.0
        while time.time() < deadline:
            if (pdir / "DevToolsActivePort").is_file():
                break
            time.sleep(0.1)
        cdp.wait_for(pdir, selector="#username", timeout=10.0)

        # 1. Container (.dropzone) upload must descend into hidden <input type="file">!
        up1 = cdp.set_file_input(pdir, [str(sample_file)], selector=".dropzone")
        assert isinstance(up1, dict) and up1
        # Direct INPUT[type=file] fast-path via DOM.describeNode must also succeed!
        up2 = cdp.set_file_input(pdir, [str(sample_file)], selector="#direct-file")
        assert isinstance(up2, dict) and up2
        # Non-file INPUT[type=text] must fail cleanly with 422 FILE_INPUT_NOT_FOUND!
        with pytest.raises(CDPError) as exc_info:
            cdp.set_file_input(pdir, [str(sample_file)], selector="#username")
        assert exc_info.value.code == "FILE_INPUT_NOT_FOUND"

        # 2. Cross-OS persona fast-mode (humanize_input=False) fill with clear=True must clear old value
        #    and emit the persona-matching shortcut modifier (Ctrl on Win32, Meta on MacIntel)!
        cdp.fill(pdir, "#username", "FRESH_ACCOUNT", clear=True, humanize_input=False)
        state = cdp.evaluate(
            pdir,
            """(() => ({
                hiddenFile: (document.getElementById('hidden-file').files[0] || {}).name || '',
                directFile: (document.getElementById('direct-file').files[0] || {}).name || '',
                username: document.getElementById('username').value,
                chords: window.__chordLog
            }))()""",
            isolated=False,
        )["result"]
        assert state["hiddenFile"] == "avatar_upload.txt"
        assert state["directFile"] == "avatar_upload.txt"
        assert state["username"] == "FRESH_ACCOUNT"
        assert state["chords"] and state["chords"][-1] == {"ctrl": not expect_meta, "meta": expect_meta}

        # 3. Async-triggered synchronously chained dialogs: alert('Dialog-1') immediately followed by confirm('Dialog-2')
        click_res = cdp.click(pdir, "#chain-btn", humanize_input=False)
        tid = str(click_res.get("target_id") or "")
        d1_pending = None
        t_end = time.time() + 2.0
        while time.time() < t_end:
            tid = tid or cdp_dialogs.first_pending_target(pdir)
            if tid:
                d1_pending = cdp_dialogs.pending_dialog(pdir, tid, sync=False)
                if d1_pending is not None:
                    break
            time.sleep(0.03)
        assert d1_pending is not None and d1_pending["message"] == "Dialog-1"
        d1 = cdp.handle_dialog(pdir, accept=True, target_id=tid)
        assert d1["handled"] is True
        assert d1["dialog"]["message"] == "Dialog-1"

        # Wait up to 1.5s for synchronous second confirm('Dialog-2') event to arrive in watcher
        d2_pending = None
        t_end = time.time() + 1.5
        while time.time() < t_end:
            d2_pending = cdp_dialogs.pending_dialog(pdir, tid, sync=False)
            if d2_pending is not None:
                break
            time.sleep(0.05)
        assert d2_pending is not None and d2_pending["message"] == "Dialog-2"
        assert cdp_dialogs.first_pending_target(pdir) == tid

        d2 = cdp.handle_dialog(pdir, accept=True, target_id=tid)
        assert d2["handled"] is True
        assert d2["dialog"]["message"] == "Dialog-2"
        assert cdp.evaluate(pdir, "window.d2", isolated=False)["result"] is True

        cdp.close_browser(pdir, timeout=5.0)
        proc.wait(timeout=10.0)
    finally:
        cdp_dialogs.stop_watcher(pdir)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        (pdir / "DevToolsActivePort").unlink(missing_ok=True)

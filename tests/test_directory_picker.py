"""Desktop directory selection without opening dialogs in the offline suite."""

import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from moltskin.services.routers import backup_sync


def emulate_picker(monkeypatch, platform, result):
    monkeypatch.setattr(backup_sync, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(backup_sync, "os", SimpleNamespace(
        name="nt" if platform == "win32" else "posix", environ=os.environ,
    ))
    run = Mock(side_effect=[result])
    monkeypatch.setattr(backup_sync, "subprocess", SimpleNamespace(
        run=run, CREATE_NO_WINDOW=0x08000000, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    return run


def test_windows_picker_keeps_the_dialog_without_a_console(monkeypatch):
    path = r"C:\运营 资料\skills"
    run = emulate_picker(monkeypatch, "win32", subprocess.CompletedProcess([], 0, path + "\r\n", ""))
    prompt = """Choose "Sam's" 目录"""
    result = backup_sync.pick_local_directory({"prompt": prompt})
    assert result["data"] == {"path": path, "cancelled": False, "supported": True}
    cmd = run.call_args.args[0]
    opts = run.call_args.kwargs
    assert cmd[0] == "powershell" and "-STA" in cmd
    assert "FolderBrowserDialog" in cmd[-1] and "ShowDialog" in cmd[-1]
    assert opts["creationflags"] == 0x08000000
    assert opts["encoding"] == "utf-8" and "UTF8Encoding" in cmd[-1]
    assert opts["env"]["MOLTSKIN_PICKER_PROMPT"] == prompt
    assert prompt not in cmd[-1]


@pytest.mark.parametrize("path", ["/Users/共享/运营 资料", "/"])
def test_mac_picker_keeps_native_paths(monkeypatch, path):
    output = path.rstrip("/") + "/\n"
    run = emulate_picker(monkeypatch, "darwin", subprocess.CompletedProcess([], 0, output, ""))
    result = backup_sync.pick_local_directory({"prompt": "仓库或技能目录"})
    assert result["data"] == {"path": path, "cancelled": False, "supported": True}
    cmd = run.call_args.args[0]
    assert cmd[:2] == ["osascript", "-e"] and "choose folder" in cmd[2]
    assert "creationflags" not in run.call_args.kwargs
    assert run.call_args.kwargs["env"]["MOLTSKIN_PICKER_PROMPT"] == "仓库或技能目录"


@pytest.mark.skipif(
    sys.platform != "darwin" or os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1",
    reason="requires the macOS native test environment",
)
def test_mac_picker_applescript_compiles_without_showing_a_dialog(monkeypatch, tmp_path):
    run = emulate_picker(monkeypatch, "darwin", subprocess.CompletedProcess([], 0, "/tmp/\n", ""))
    backup_sync.pick_local_directory()
    script = run.call_args.args[0][2]
    subprocess.run(
        ["osacompile", "-o", str(tmp_path / "picker.scpt"), "-e", script], check=True, timeout=15,
    )


@pytest.mark.parametrize(("platform", "result", "cancelled"), [
    ("win32", subprocess.CompletedProcess([], 0, "", ""), True),
    ("darwin", subprocess.CompletedProcess([], 1, "", "User canceled. (-128)"), True),
    ("win32", subprocess.TimeoutExpired("powershell", 120), True),
    ("win32", subprocess.CompletedProcess([], 1, "", "unavailable"), False),
    ("darwin", subprocess.CompletedProcess([], 1, "", "unavailable"), False),
    ("win32", FileNotFoundError(), False),
    ("darwin", FileNotFoundError(), False),
])
def test_picker_cancellation_and_manual_fallback(monkeypatch, platform, result, cancelled):
    emulate_picker(monkeypatch, platform, result)
    assert backup_sync.pick_local_directory()["data"] == {
        "path": "", "cancelled": cancelled, "supported": cancelled,
    }

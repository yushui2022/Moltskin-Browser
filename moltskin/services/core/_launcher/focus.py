"""Fast in-process macOS AppKit / Windows foreground focus & window visibility helpers."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from threading import Lock
import time
from typing import Any

from .. import config

_objc_appkit_lock = Lock()
_objc_appkit_fns: tuple[Any, Any, Any] | None = None


def capture_frontmost_pid() -> int:
    """Capture the frontmost process PID (distinguishes the panel from profile windows)."""
    if sys.platform == "win32":
        from moltskin._platforms.windows import foreground_pid

        return foreground_pid()
    if sys.platform != "darwin":
        return 0
    try:
        out = subprocess.check_output(
            [
                "osascript",
                "-l",
                "JavaScript",
                "-e",
                'ObjC.import("AppKit"); $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier',
            ],
            text=True,
            errors="replace",
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        ).strip()
        return int(out) if out.isdigit() else 0
    except Exception:
        return 0


def _macos_appkit_fns():
    """Return cached (activate_pid_fn, hide_pid_fn, is_hidden_pid_fn) via in-process AppKit (<5ms)."""
    global _objc_appkit_fns
    if sys.platform != "darwin":
        return None
    if _objc_appkit_fns is not None:
        return _objc_appkit_fns
    with _objc_appkit_lock:
        if _objc_appkit_fns is not None:
            return _objc_appkit_fns
        import ctypes

        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        cls = objc.objc_getClass(b"NSRunningApplication")
        sel_pid = objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
        sel_act = objc.sel_registerName(b"activateWithOptions:")
        sel_hide = objc.sel_registerName(b"hide")
        sel_unhide = objc.sel_registerName(b"unhide")
        sel_is_hidden = objc.sel_registerName(b"isHidden")
        msg_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(("objc_msgSend", objc))
        msg_act = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
        msg_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

        def _do_activate(pid: int) -> bool:
            if pid <= 0:
                return False
            app = msg_pid(cls, sel_pid, int(pid))
            if not app:
                return False
            msg_bool(app, sel_unhide)
            return bool(msg_act(app, sel_act, 3))

        def _do_hide(pid: int) -> bool:
            if pid <= 0:
                return False
            app = msg_pid(cls, sel_pid, int(pid))
            if not app:
                return False
            msg_bool(app, sel_hide)
            return bool(msg_bool(app, sel_is_hidden))

        def _do_is_hidden(pid: int) -> bool:
            if pid <= 0:
                return False
            app = msg_pid(cls, sel_pid, int(pid))
            return bool(msg_bool(app, sel_is_hidden)) if app else False

        _objc_appkit_fns = (_do_activate, _do_hide, _do_is_hidden)
        return _objc_appkit_fns


def activate_pid_fast(pid: int) -> bool:
    """Activate a macOS PID in-process via AppKit (<5ms, zero subprocess)."""
    if sys.platform != "darwin" or pid <= 0:
        return False
    try:
        fns = _macos_appkit_fns()
        return bool(fns and fns[0](pid))
    except Exception:
        return False


def hide_pid_fast(pid: int) -> bool:
    """Hide a macOS GUI app (AppKit hide) so Chromium stays normal-compositing in background without popping up."""
    if sys.platform != "darwin" or pid <= 0:
        return False
    try:
        fns = _macos_appkit_fns()
        return bool(fns and fns[1](pid))
    except Exception:
        return False


def is_pid_hidden_fast(pid: int) -> bool:
    """Return True if a macOS GUI app is currently hidden via AppKit."""
    if sys.platform != "darwin" or pid <= 0:
        return False
    try:
        fns = _macos_appkit_fns()
        return bool(fns and fns[2](pid))
    except Exception:
        return False


def hide_profile_window_fast(profile_dir: Path) -> bool:
    """Hide a running Chromium profile app on macOS without Dock miniaturization."""
    if sys.platform != "darwin":
        return False
    try:
        lock = Path(profile_dir) / "SingletonLock"
        if not lock.is_symlink():
            return False
        pid_str = os.readlink(lock).rsplit("-", 1)[-1]
        if not pid_str.isdigit():
            return False
        return hide_pid_fast(int(pid_str))
    except Exception:
        return False


def _activate_windows_panel() -> bool:
    """Raise the Windows control panel window for its manager profile."""
    from moltskin._platforms.windows import WindowsPlatform

    try:
        pid = WindowsPlatform().find_profile_process(config.DATA_DIR / "manager-desktop")
        if pid is None:
            return False
        from moltskin._platforms.windows import bring_process_to_front

        return bring_process_to_front(pid, timeout=0.4)
    except OSError:
        return False


def activate_panel_window_fast() -> bool:
    """Activate the Moltskin desktop panel in-process (<45ms, zero subprocess)."""
    if sys.platform == "win32":
        return _activate_windows_panel()
    if sys.platform != "darwin":
        return False
    try:
        lock = config.DATA_DIR / "manager-desktop" / "SingletonLock"
        if not lock.is_symlink():
            return False
        pid_str = os.readlink(lock).rsplit("-", 1)[-1]
        if not pid_str.isdigit():
            return False
        return activate_pid_fast(int(pid_str))
    except Exception:
        return False


def restore_frontmost_pid(pid: int, delay: float = 0.0) -> None:
    """Re-activate the exact frontmost PID without Accessibility permissions."""
    if sys.platform == "win32":
        if pid <= 0:
            return
        try:
            if delay > 0:
                time.sleep(delay)
            from moltskin._platforms.windows import bring_process_to_front

            bring_process_to_front(pid, timeout=0.4)
        except OSError:
            pass
        return
    if sys.platform != "darwin" or pid <= 0:
        return
    try:
        if delay > 0:
            time.sleep(delay)
        if activate_pid_fast(pid):
            return
        subprocess.run(
            [
                "osascript",
                "-l",
                "JavaScript",
                "-e",
                f'ObjC.import("AppKit"); const a = $.NSRunningApplication.runningApplicationWithProcessIdentifier({int(pid)}); if (a) a.activateWithOptions(3);',
            ],
            timeout=1.8,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        pass

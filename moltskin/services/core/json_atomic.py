"""Atomic read-modify-write helpers for small JSON files (Chromium Preferences, etc.).

Writes go to a unique temporary file in the same directory, are flushed/fsynced,
then swapped in with ``os.replace`` so readers never observe a truncated file.
An in-process per-path lock serializes concurrent read-modify-write cycles so
two threads updating different keys cannot lose each other's changes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from typing import Any, Callable

# Stale staging files matching ``.<name>.*.tmp`` older than this are leftovers
# from a crashed process and are safe to remove on the next write.
STALE_TEMP_AGE_SECONDS = 300.0

_PATH_LOCKS = tuple(threading.Lock() for _ in range(64))


def _lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    return _PATH_LOCKS[hash(key) % len(_PATH_LOCKS)]


def _cleanup_stale_temps(path: Path) -> None:
    """Remove crashed-writer temp files for ``path`` without touching fresh or unrelated files."""
    cutoff = time.time() - STALE_TEMP_AGE_SECONDS
    try:
        candidates = list(path.parent.glob(f".{path.name}.*.tmp"))
        if path.name == "Preferences":
            # Legacy open_panel.py used a fixed ``Preferences.tmp`` staging name.
            candidates.append(path.with_name("Preferences.tmp"))
    except OSError:
        return
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_mtime <= cutoff:
                candidate.unlink(missing_ok=True)
        except OSError:
            continue


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        existing_mode: int | None = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        existing_mode = None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _cleanup_stale_temps(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if existing_mode is not None:
            try:
                os.chmod(tmp_path, existing_mode)
            except OSError:
                pass
        for attempt in range(4):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt >= 3:
                    raise
                time.sleep(0.015 * (attempt + 1))
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def update_json_object_atomic(
    path: Path,
    mutator: Callable[[dict[str, Any]], bool],
    *,
    create_missing: bool = True,
    reset_invalid: bool = False,
    reset_non_dict: bool = True,
) -> bool:
    """Atomically read, mutate and write a JSON object file.

    ``mutator`` mutates the loaded dict in place and returns ``True`` when the
    file should be rewritten (or any truthy value); returning falsy skips the write.

    - Missing file: starts from ``{}`` when ``create_missing`` is true, otherwise
      returns ``False`` without calling ``mutator`` or creating directories.
    - Invalid JSON (or an unreadable file): raises ``ValueError``/``OSError`` by
      default so callers can preserve the existing file; with ``reset_invalid``
      it starts from ``{}`` instead.
    - Valid JSON whose top level is not an object: starts from ``{}`` by default
      (legacy Preferences behavior); with ``reset_non_dict=False`` returns
      ``False`` and leaves the file untouched.

    Returns ``True`` only when the file was replaced. Any failure during write
    or ``os.replace`` leaves the original file untouched, removes the temp file
    and propagates the error. The per-path lock covers read through replace.
    """
    target = Path(path)
    with _lock_for(target):
        if target.is_file():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                if not reset_invalid:
                    raise
                data: dict[str, Any] = {}
            else:
                if isinstance(loaded, dict):
                    data = loaded
                elif reset_non_dict:
                    data = {}
                else:
                    return False
        else:
            if not create_missing:
                return False
            data = {}
        if not mutator(data):
            return False
        _write_atomic(target, data)
        return True


def update_chromium_preferences_atomic(
    profile_dir: str | os.PathLike[str],
    mutator: Callable[[dict[str, Any]], bool],
    *,
    create_missing: bool = True,
    reset_invalid: bool = False,
    reset_non_dict: bool = True,
) -> bool:
    """Atomically read-modify-write ``<profile_dir>/Default/Preferences``."""
    prefs_path = Path(profile_dir) / "Default" / "Preferences"
    return update_json_object_atomic(
        prefs_path,
        mutator,
        create_missing=create_missing,
        reset_invalid=reset_invalid,
        reset_non_dict=reset_non_dict,
    )

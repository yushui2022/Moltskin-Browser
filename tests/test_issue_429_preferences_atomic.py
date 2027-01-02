"""Regression tests for issue #429 item 2: atomic Chromium Preferences updates."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import threading
import time

import pytest

from chromium import open_panel
from moltskin.services.core import bookmarks_warmup, chromium, json_atomic
from moltskin.services.core._launcher.autofill import _clear_crash_exit_type


def _prefs_path(profile_dir: Path) -> Path:
    return profile_dir / "Default" / "Preferences"


def _write_prefs(profile_dir: Path, payload: object) -> Path:
    path = _prefs_path(profile_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _tmp_entries(profile_dir: Path) -> list[str]:
    default_dir = profile_dir / "Default"
    if not default_dir.is_dir():
        return []
    return sorted(p.name for p in default_dir.iterdir() if p.name.endswith(".tmp"))


def _load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_bookmark_bar_preference_writes_atomically_and_preserves_keys(tmp_path: Path):
    profile = tmp_path / "p_bm"
    path = _write_prefs(
        profile,
        {"browser": {"window_placement": {"x": 1}}, "bookmark_bar": {"other": "keep"}},
    )
    assert chromium.ensure_bookmark_bar_preference(profile, enabled=True, overwrite_existing=False) is True
    saved = _load(path)
    assert saved["browser"] == {"window_placement": {"x": 1}}
    assert saved["bookmark_bar"] == {"other": "keep", "show_on_all_tabs": True}
    assert _tmp_entries(profile) == []

    # No-op calls must not rewrite the file.
    before = path.stat().st_mtime_ns
    time.sleep(0.01)
    assert chromium.ensure_bookmark_bar_preference(profile, enabled=True, overwrite_existing=False) is False
    assert path.stat().st_mtime_ns == before
    assert _load(path) == saved
    assert _tmp_entries(profile) == []


def test_native_translate_preferences_writes_atomically_and_preserves_locale(tmp_path: Path):
    profile = tmp_path / "p_tr"
    path = _write_prefs(
        profile,
        {"intl": {"accept_languages": "en-US,en"}, "translate": {"custom": 7}, "keep": [1, 2]},
    )
    assert chromium.ensure_native_translate_preferences(profile, enabled=True, target_lang="zh-CN") is True
    saved = _load(path)
    assert saved["intl"] == {"accept_languages": "en-US,en"}
    assert saved["keep"] == [1, 2]
    assert saved["translate"] == {"custom": 7, "enabled": True}
    assert saved["translate_recent_target"] == "zh-CN"
    assert saved["translate_blocked_languages"] == ["zh-CN", "zh"]
    assert _tmp_entries(profile) == []

    before = path.stat().st_mtime_ns
    time.sleep(0.01)
    assert chromium.ensure_native_translate_preferences(profile, enabled=True, target_lang="zh-CN") is False
    assert path.stat().st_mtime_ns == before
    assert _tmp_entries(profile) == []

    assert chromium.ensure_native_translate_preferences(profile, enabled=False) is True
    disabled = _load(path)
    assert disabled["translate"]["enabled"] is False
    assert disabled["translate"]["custom"] == 7
    assert _tmp_entries(profile) == []


def test_do_not_track_preference_writes_atomically_and_preserves_keys(tmp_path: Path):
    profile = tmp_path / "p_dnt"
    path = _write_prefs(profile, {"browser": {"theme": "dark"}, "profile": {"name": "Work"}})
    assert chromium.ensure_do_not_track_preference(profile, mode="default") is False
    assert _load(path) == {"browser": {"theme": "dark"}, "profile": {"name": "Work"}}

    assert chromium.ensure_do_not_track_preference(profile, mode="on") is True
    saved = _load(path)
    assert saved == {"browser": {"theme": "dark"}, "profile": {"name": "Work"}, "enable_do_not_track": True}
    assert _tmp_entries(profile) == []

    before = path.stat().st_mtime_ns
    time.sleep(0.01)
    assert chromium.ensure_do_not_track_preference(profile, mode="on") is False
    assert path.stat().st_mtime_ns == before
    assert _tmp_entries(profile) == []

    assert chromium.ensure_do_not_track_preference(profile, mode="off") is True
    assert _load(path)["enable_do_not_track"] is False
    assert _tmp_entries(profile) == []


def test_clear_crash_exit_type_writes_atomically_and_preserves_keys(tmp_path: Path):
    profile = tmp_path / "p_crash"
    path = _write_prefs(
        profile,
        {"profile": {"exit_type": "Crashed", "name": "Main"}, "other": {"nested": True}},
    )
    assert _clear_crash_exit_type(profile) is None
    saved = _load(path)
    assert saved == {"profile": {"exit_type": "Normal", "name": "Main"}, "other": {"nested": True}}
    assert _tmp_entries(profile) == []

    before = path.stat().st_mtime_ns
    time.sleep(0.01)
    _clear_crash_exit_type(profile)
    assert path.stat().st_mtime_ns == before
    assert _load(path) == saved
    assert _tmp_entries(profile) == []

    # Non-Crashed preferences are left byte-for-byte alone.
    clean_profile = tmp_path / "p_clean"
    clean_path = _write_prefs(clean_profile, {"profile": {"exit_type": "Normal"}, "keep": 1})
    raw_before = clean_path.read_bytes()
    _clear_crash_exit_type(clean_profile)
    assert clean_path.read_bytes() == raw_before
    assert _tmp_entries(clean_profile) == []


def test_open_panel_preferences_writes_atomically_and_preserves_keys(tmp_path: Path):
    profile = tmp_path / "p_panel"
    data = tmp_path / "data"
    data.mkdir()
    (data / "panel_ui_mode").write_text("dark", encoding="utf-8")
    path = _write_prefs(
        profile,
        {"keep": "yes", "credentials_enable_service": True, "profile": {"name": "Panel"}},
    )
    assert open_panel._ensure_panel_preferences(profile, data) is None
    saved = _load(path)
    assert saved["keep"] == "yes"
    assert saved["credentials_enable_service"] is False
    assert saved["profile"]["name"] == "Panel"
    assert saved["profile"]["password_manager_enabled"] is False
    assert saved["profile"]["password_manager_leak_detection"] is False
    assert saved["autofill"]["profile_enabled"] is False
    assert saved["browser"]["theme"]["color_scheme2"] == 2
    assert _tmp_entries(profile) == []
    assert not (profile / "Default" / "Preferences.tmp").exists()


def test_bookmarks_sync_preferences_writes_atomically_and_preserves_keys(tmp_path: Path):
    profile = tmp_path / "p_bookmarks"
    path = _write_prefs(profile, {"profile": {"name": "Keep"}, "bookmark_bar": {"other": 1}})
    count = bookmarks_warmup.sync_bookmarks_to_chromium_profile(
        profile, [{"id": "bm1", "title": "Example", "url": "https://example.com/"}]
    )
    assert count == 1
    saved = _load(path)
    assert saved["profile"] == {"name": "Keep"}
    assert saved["bookmark_bar"] == {"other": 1, "show_on_all_tabs": True}
    assert _tmp_entries(profile) == []


def test_missing_preferences_creation_semantics(tmp_path: Path):
    _clear_crash_exit_type(tmp_path / "missing_autofill")
    assert not _prefs_path(tmp_path / "missing_autofill").exists()
    assert not (tmp_path / "missing_autofill").exists()

    noop = tmp_path / "missing_dnt"
    assert chromium.ensure_do_not_track_preference(noop, mode="default") is False
    assert not noop.exists()

    for name, call in (
        ("new_bm", lambda p: chromium.ensure_bookmark_bar_preference(p, enabled=True)),
        ("new_tr", lambda p: chromium.ensure_native_translate_preferences(p, enabled=True)),
        ("new_dnt", lambda p: chromium.ensure_do_not_track_preference(p, mode="on")),
        ("new_panel", lambda p: open_panel._ensure_panel_preferences(p) or True),
    ):
        profile = tmp_path / name
        assert call(profile) is True
        saved = _load(_prefs_path(profile))
        assert isinstance(saved, dict) and saved
        assert _tmp_entries(profile) == []


def test_replace_failure_leaves_original_untouched_and_cleans_temp(tmp_path: Path, monkeypatch):
    profile = tmp_path / "p_replace_fail"
    path = _write_prefs(profile, {"profile": {"exit_type": "Crashed"}, "keep": 1})
    original = path.read_bytes()

    def locked_replace(_src, _dst):
        raise PermissionError("Preferences locked by antivirus")

    monkeypatch.setattr(json_atomic.os, "replace", locked_replace)

    # Direct helper call propagates the error.
    with pytest.raises(PermissionError):
        json_atomic.update_chromium_preferences_atomic(
            profile,
            lambda prefs: prefs.__setitem__("new", True) or True,
        )
    assert path.read_bytes() == original
    assert _tmp_entries(profile) == []

    # Existing preference writers keep their old False/None swallowing behavior.
    assert chromium.ensure_bookmark_bar_preference(profile, enabled=True) is False
    assert chromium.ensure_native_translate_preferences(profile, enabled=True) is False
    assert chromium.ensure_do_not_track_preference(profile, mode="on") is False
    assert _clear_crash_exit_type(profile) is None
    assert open_panel._ensure_panel_preferences(profile) is None
    assert path.read_bytes() == original
    assert _tmp_entries(profile) == []


def test_write_failure_leaves_original_untouched_and_cleans_temp(tmp_path: Path, monkeypatch):
    profile = tmp_path / "p_write_fail"
    path = _write_prefs(profile, {"keep": "original"})
    original = path.read_bytes()

    def full_disk(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(json_atomic.os, "fsync", full_disk)

    with pytest.raises(OSError):
        json_atomic.update_chromium_preferences_atomic(
            profile,
            lambda prefs: prefs.__setitem__("added", 1) or True,
        )
    assert path.read_bytes() == original
    assert _tmp_entries(profile) == []

    assert chromium.ensure_do_not_track_preference(profile, mode="on") is False
    assert path.read_bytes() == original
    assert _tmp_entries(profile) == []

    # Serialization failures happen before any temp file is created.
    with pytest.raises(TypeError):
        json_atomic.update_chromium_preferences_atomic(
            profile,
            lambda prefs: prefs.__setitem__("bad", object()) or True,
        )
    assert path.read_bytes() == original
    assert _tmp_entries(profile) == []


def test_concurrent_thread_updates_do_not_lose_keys_and_use_unique_temps(tmp_path: Path, monkeypatch):
    profile = tmp_path / "p_threads"
    path = _write_prefs(profile, {"counter": 0, "seed": True})
    created_temps: list[str] = []
    real_mkstemp = json_atomic.tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        created_temps.append(name)
        return fd, name

    monkeypatch.setattr(json_atomic.tempfile, "mkstemp", recording_mkstemp)

    workers = 24
    barrier = threading.Barrier(workers)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        barrier.wait(timeout=10)

        def mutate(prefs: dict) -> bool:
            prefs["counter"] = int(prefs.get("counter", 0)) + 1
            prefs[f"worker_{index}"] = index
            return True

        try:
            assert json_atomic.update_chromium_preferences_atomic(profile, mutate) is True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    saved = _load(path)
    assert saved["seed"] is True
    assert saved["counter"] == workers
    for i in range(workers):
        assert saved[f"worker_{i}"] == i
    assert len(created_temps) == workers
    assert len(set(created_temps)) == workers
    assert all(Path(name).name.startswith(".Preferences.") and name.endswith(".tmp") for name in created_temps)
    assert _tmp_entries(profile) == []

    # Real preference writers can interleave on the same file without losing each other's keys.
    profile2 = tmp_path / "p_threads_writers"
    profile2.mkdir()
    start = threading.Barrier(5)

    def run_writer(fn) -> None:
        start.wait(timeout=10)
        fn()

    writer_calls = [
        lambda: chromium.ensure_bookmark_bar_preference(profile2, enabled=True),
        lambda: chromium.ensure_native_translate_preferences(profile2, enabled=True, target_lang="zh-CN"),
        lambda: chromium.ensure_do_not_track_preference(profile2, mode="on"),
        lambda: _clear_crash_exit_type(profile2),
        lambda: open_panel._ensure_panel_preferences(profile2),
    ]
    writer_threads = [threading.Thread(target=run_writer, args=(fn,)) for fn in writer_calls]
    for thread in writer_threads:
        thread.start()
    for thread in writer_threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in writer_threads)
    assert _tmp_entries(profile2) == []
    combined = _load(_prefs_path(profile2))
    assert combined["bookmark_bar"]["show_on_all_tabs"] is True
    assert combined["translate"]["enabled"] is True
    assert combined["enable_do_not_track"] is True
    assert combined["credentials_enable_service"] is False


@pytest.mark.parametrize("corrupt", ['{"profile": {', "", "not json"])
def test_corrupt_or_empty_preferences_fallback_semantics(tmp_path: Path, corrupt: str):
    # chromium.* helpers refuse to overwrite corrupt/empty JSON.
    for helper_name, call in (
        ("bm", lambda p: chromium.ensure_bookmark_bar_preference(p, enabled=True)),
        ("tr", lambda p: chromium.ensure_native_translate_preferences(p, enabled=True)),
        ("dnt", lambda p: chromium.ensure_do_not_track_preference(p, mode="on")),
    ):
        profile = tmp_path / f"{helper_name}_{abs(hash(corrupt))}"
        path = _write_prefs(profile, corrupt)
        assert call(profile) is False
        assert path.read_text(encoding="utf-8") == corrupt
        assert _tmp_entries(profile) == []

    # _clear_crash_exit_type silently ignores corrupt JSON.
    crash_profile = tmp_path / f"crash_{abs(hash(corrupt))}"
    crash_path = _write_prefs(crash_profile, corrupt)
    assert _clear_crash_exit_type(crash_profile) is None
    assert crash_path.read_text(encoding="utf-8") == corrupt
    assert _tmp_entries(crash_profile) == []

    # open_panel resets corrupt JSON to its defaults (legacy behavior).
    panel_profile = tmp_path / f"panel_{abs(hash(corrupt))}"
    panel_path = _write_prefs(panel_profile, corrupt)
    assert open_panel._ensure_panel_preferences(panel_profile) is None
    panel_saved = _load(panel_path)
    assert panel_saved["credentials_enable_service"] is False
    assert _tmp_entries(panel_profile) == []

    # bookmarks warmup resets corrupt JSON to its defaults (legacy behavior).
    bm_profile = tmp_path / f"bmsync_{abs(hash(corrupt))}"
    bm_path = _write_prefs(bm_profile, corrupt)
    bookmarks_warmup.sync_bookmarks_to_chromium_profile(
        bm_profile, [{"id": "bm1", "title": "Example", "url": "https://example.com/"}]
    )
    bm_saved = _load(bm_path)
    assert bm_saved["bookmark_bar"]["show_on_all_tabs"] is True
    assert _tmp_entries(bm_profile) == []


def test_valid_non_object_json_fallback_semantics(tmp_path: Path):
    # chromium.* helpers treat valid non-dict JSON as empty and write a fresh object.
    for helper_name, call, check in (
        (
            "bm",
            lambda p: chromium.ensure_bookmark_bar_preference(p, enabled=False),
            lambda saved: saved["bookmark_bar"]["show_on_all_tabs"] is False,
        ),
        (
            "tr",
            lambda p: chromium.ensure_native_translate_preferences(p, enabled=True),
            lambda saved: saved["translate"]["enabled"] is True,
        ),
        (
            "dnt",
            lambda p: chromium.ensure_do_not_track_preference(p, mode="on"),
            lambda saved: saved["enable_do_not_track"] is True,
        ),
    ):
        profile = tmp_path / f"nondict_{helper_name}"
        path = _write_prefs(profile, ["not", "an", "object"])
        assert call(profile) is True
        assert check(_load(path))
        assert _tmp_entries(profile) == []

    # _clear_crash_exit_type leaves non-dict JSON untouched.
    crash_profile = tmp_path / "nondict_crash"
    crash_path = _write_prefs(crash_profile, ["still", "list"])
    _clear_crash_exit_type(crash_profile)
    assert json.loads(crash_path.read_text(encoding="utf-8")) == ["still", "list"]
    assert _tmp_entries(crash_profile) == []

    # open_panel resets non-dict JSON; bookmarks warmup leaves it untouched.
    panel_profile = tmp_path / "nondict_panel"
    panel_path = _write_prefs(panel_profile, ["list"])
    open_panel._ensure_panel_preferences(panel_profile)
    assert _load(panel_path)["credentials_enable_service"] is False

    bm_profile = tmp_path / "nondict_bmsync"
    bm_path = _write_prefs(bm_profile, ["list"])
    bookmarks_warmup.sync_bookmarks_to_chromium_profile(
        bm_profile, [{"id": "bm1", "title": "Example", "url": "https://example.com/"}]
    )
    assert json.loads(bm_path.read_text(encoding="utf-8")) == ["list"]


def test_helper_missing_file_policy_and_corrupt_errors(tmp_path: Path):
    target = tmp_path / "missing_dir" / "state.json"
    called = []
    assert (
        json_atomic.update_json_object_atomic(
            target,
            lambda _data: called.append(True) or True,
            create_missing=False,
        )
        is False
    )
    assert called == []
    assert not target.parent.exists()

    with pytest.raises(ValueError):
        json_atomic.update_json_object_atomic(
            _write_prefs(tmp_path / "bad", "{oops"),
            lambda data: data.__setitem__("x", 1) or True,
        )
    assert (_prefs_path(tmp_path / "bad")).read_text(encoding="utf-8") == "{oops"

    assert (
        json_atomic.update_json_object_atomic(
            _write_prefs(tmp_path / "nondict_strict", "[]"),
            lambda data: data.__setitem__("x", 1) or True,
            reset_non_dict=False,
        )
        is False
    )
    assert (_prefs_path(tmp_path / "nondict_strict")).read_text(encoding="utf-8") == "[]"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not meaningful on Windows")
def test_existing_preferences_permissions_are_preserved(tmp_path: Path):
    profile = tmp_path / "p_mode"
    path = _write_prefs(profile, {"keep": 1})
    path.chmod(0o640)
    assert chromium.ensure_do_not_track_preference(profile, mode="on") is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert _tmp_entries(profile) == []


def test_stale_temp_cleanup_is_bounded_and_only_targets_preferences_temps(tmp_path: Path):
    profile = tmp_path / "p_stale"
    path = _write_prefs(profile, {"keep": 1})
    default_dir = path.parent
    stale = default_dir / f".Preferences.bm.{os.getpid()}.tmp"
    stale.write_text("stale", encoding="utf-8")
    old = time.time() - json_atomic.STALE_TEMP_AGE_SECONDS - 60
    os.utime(stale, (old, old))
    fresh = default_dir / ".Preferences.fresh.tmp"
    fresh.write_text("fresh", encoding="utf-8")
    legacy_panel = default_dir / "Preferences.tmp"
    legacy_panel.write_text("unrelated", encoding="utf-8")
    unrelated = default_dir / "notes.tmp"
    unrelated.write_text("unrelated", encoding="utf-8")

    assert chromium.ensure_do_not_track_preference(profile, mode="on") is True
    assert not stale.exists()
    assert fresh.exists()
    # Fresh legacy-name files are left alone, stale ones are reclaimed on the next write.
    assert legacy_panel.exists()
    assert unrelated.exists()
    assert _load(path)["enable_do_not_track"] is True

    os.utime(legacy_panel, (old, old))
    assert chromium.ensure_do_not_track_preference(profile, mode="off") is True
    assert not legacy_panel.exists()
    assert unrelated.exists()

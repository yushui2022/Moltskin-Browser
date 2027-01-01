"""Regression tests for Issue #400: disable OmniboxEverywhere across all Chromium launch points."""

from __future__ import annotations

from pathlib import Path

from chromium import launch_preview, open_panel
from moltskin import standalone
from moltskin.services.core import chromium


def _extract_disable_features(args: list[str]) -> list[str]:
    return [a for a in args if a.startswith("--disable-features=")]


def test_prepare_launch_merges_omnibox_everywhere_with_and_without_native_translate(
    tmp_path: Path,
    monkeypatch,
):
    fake_bin = tmp_path / "Chromium"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(chromium, "resolve_build", lambda _v="": (fake_bin, "159.0.8154.113", frozenset()))
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda _p: False)
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: "windows")

    # 1. Native translate off: single --disable-features combining OmniboxEverywhere + Translate + TranslateUI
    pdir_off = tmp_path / "pf_off"
    args_off, _ = chromium.prepare_launch(
        pdir_off,
        "standard",
        True,
        native_translate_enabled=False,
    )
    assert args_off[1:4] == [
        f"--user-data-dir={pdir_off.absolute()}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    assert _extract_disable_features(args_off) == [
        "--disable-features=OmniboxEverywhere,Translate,TranslateUI"
    ]

    # 2. Native translate on: still emits single --disable-features=OmniboxEverywhere alongside translate URLs
    pdir_on = tmp_path / "pf_on"
    args_on, _ = chromium.prepare_launch(
        pdir_on,
        "standard",
        True,
        native_translate_enabled=True,
        native_translate_script_url="http://127.0.0.1:18765/api/v1/native-translate/element.js?tk=abc",
        native_translate_security_origin="http://127.0.0.1:18765/",
    )
    assert _extract_disable_features(args_on) == ["--disable-features=OmniboxEverywhere"]
    assert any(a.startswith("--translate-script-url=") for a in args_on)
    assert any(a.startswith("--translate-security-origin=") for a in args_on)


def test_open_panel_standalone_preview_and_dock_shim_disable_omnibox_everywhere(
    tmp_path: Path,
    monkeypatch,
):
    # 1. standalone.build_kernel_args
    res = standalone.build_kernel_args(os_family="windows", profile_dir=tmp_path / "standalone_pf", seed=42)
    assert _extract_disable_features(res["args"]) == ["--disable-features=OmniboxEverywhere"]

    # 2. open_panel.open_manager
    fake_bin = tmp_path / "chrome.exe"
    fake_bin.write_text("", encoding="utf-8")
    captured: list[list[str]] = []

    class _DummyProc:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(open_panel.sys, "platform", "win32")
    monkeypatch.setattr(open_panel, "ensure_service", lambda port, d, log: None)
    monkeypatch.setattr(open_panel, "manager_pid", lambda *a, **kw: None)
    monkeypatch.setattr(open_panel, "_ensure_panel_preferences", lambda *a, **kw: None)
    monkeypatch.setattr(open_panel, "_current_app_version", lambda: "1.0.22")
    monkeypatch.setattr(open_panel, "_read_background_resident_flag", lambda d: False)
    monkeypatch.setattr(open_panel, "_ensure_panel_dock_shim", lambda d: None)
    monkeypatch.setattr(open_panel.native, "default_binary", lambda: fake_bin)
    monkeypatch.setattr(open_panel.native, "probe", lambda p, capability="": (fake_bin, "159.0.8154.113"))
    monkeypatch.setattr(
        open_panel.native,
        "probe_capabilities",
        lambda p: (fake_bin, "159.0.8154.113", frozenset({"moltskin-panel"})),
    )
    monkeypatch.setattr(open_panel.native, "chromium_owns_directory", lambda p: True)
    monkeypatch.setattr(
        open_panel.subprocess,
        "Popen",
        lambda cmd, *a, **kw: (captured.append(list(cmd)) or _DummyProc()),
    )
    open_panel.open_manager(18765, tmp_path / "panel_data")
    assert len(captured) == 1
    assert _extract_disable_features(captured[0]) == ["--disable-features=OmniboxEverywhere"]

    # 3. launch_preview.run_browser
    preview_captured: list[list[str]] = []

    class _PreviewProc:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wait(self):
            return 0

    monkeypatch.setattr(
        launch_preview.subprocess,
        "Popen",
        lambda cmd, *a, **kw: (preview_captured.append(list(cmd)) or _PreviewProc()),
    )
    assert launch_preview.run_browser(fake_bin, tmp_path / "prev_udd", ["--moltskin-block-media-capture"]) == 0
    assert _extract_disable_features(preview_captured[0]) == ["--disable-features=OmniboxEverywhere"]

    # 4. macOS Dock reopen shim
    shim_src = (Path(__file__).resolve().parents[1] / "chromium" / "panel_dock_shim.m").read_text(encoding="utf-8")
    assert '"--disable-features=OmniboxEverywhere"' in shim_src

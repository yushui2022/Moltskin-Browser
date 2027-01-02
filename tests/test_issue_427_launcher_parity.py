"""Regression tests for Issue #427 item 4: launcher argument/UA parity drift."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from moltskin import standalone
from moltskin._chromium import native as chromium_native
from moltskin._platforms import current as host_platform
from moltskin.services.core import chromium


def _all_capabilities() -> frozenset[str]:
    caps = {
        chromium_native.CAPABILITY,
        "moltskin-panel",
        "moltskin-toolbar",
        "moltskin-workbench-button",
    }
    for name in dir(chromium_native):
        if name.endswith("_CAPABILITY") or name == "CAPABILITY":
            value = getattr(chromium_native, name)
            if isinstance(value, str) and value.startswith("moltskin-"):
                caps.add(value)
    return frozenset(caps)


ALL_CAPS = _all_capabilities()

MACOS_M1 = (
    "Apple M1|Google Inc. (Apple)|ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"
)
UHD_630 = (
    "Intel UHD 630|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 630 "
    "(0x00003E9B) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RTX_3060 = (
    "NVIDIA GeForce RTX 3060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 "
    "(0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
ANDROID_MALI = "ARM Mali-G715|ARM|Mali-G715"
ANDROID_ADRENO = "Qualcomm Adreno 740|Qualcomm|Adreno (TM) 740"
IOS_GPU = "Apple GPU (iOS)|Apple Inc.|Apple GPU"

WIN_UA_156 = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
WIN_UA_158 = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)
MAC_UA_159 = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
IOS_UA_158 = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) CriOS/158.0.0.0 Mobile/15E148 Safari/604.1"
)
ANDROID_UA_159 = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
)
LINUX_UA_156 = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
LINUX_UA_159 = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)


def _stub_prepare(tmp_path: Path, monkeypatch, *, version: str = "159.0.8154.59"):
    monkeypatch.setattr(chromium, "resolve_build", lambda _v="": (tmp_path / "Chromium", version, ALL_CAPS))
    monkeypatch.setattr(chromium, "check_access_policies", lambda *a: None)
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda _p: False)
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: "windows")
    monkeypatch.setattr(host_platform, "family", "windows")


# ---------------------------------------------------------------------------
# 1. Generalized auto-follow kernel UA sync (future majors 160/161)
# ---------------------------------------------------------------------------


def test_auto_kernel_ua_sync_generalizes_to_future_majors():
    assert "Chrome/159.0.0.0" in chromium.sync_auto_kernel_user_agent(WIN_UA_158, "159.0.8154.59")
    assert "Chrome/161.0.0.0" in chromium.sync_auto_kernel_user_agent(WIN_UA_158, "161.0.9000.1")
    assert "Chrome/160.0.0.0" in chromium.sync_auto_kernel_user_agent(WIN_UA_156, "160.0.8154.10")

    assert "CriOS/162.0.0.0" in chromium.sync_auto_kernel_user_agent(IOS_UA_158, "162.0.9000.2")
    # OS token is preserved while only the Chrome/CriOS major is rebased.
    synced_ios = chromium.sync_auto_kernel_user_agent(IOS_UA_158, "160.0.9000.1")
    assert "CPU iPhone OS 17_6 like Mac OS X" in synced_ios
    assert "CriOS/160.0.0.0" in synced_ios

    # Manually pinned legacy reduced (< 156), full versions, and non-Chrome tokens stay untouched.
    legacy_reduced = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    assert chromium.sync_auto_kernel_user_agent(legacy_reduced, "160.0.9000.1") == legacy_reduced
    pinned_full = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.6478.126 Safari/537.36"
    )
    assert chromium.sync_auto_kernel_user_agent(pinned_full, "160.0.9000.1") == pinned_full
    custom = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) CustomAgent/1.0"
    assert chromium.sync_auto_kernel_user_agent(custom, "160.0.9000.1") == custom
    assert chromium.sync_auto_kernel_user_agent("", "160.0.9000.1") == ""


def test_prepare_launch_syncs_auto_follow_ua_but_not_explicit_kernel_pin(tmp_path, monkeypatch):
    _stub_prepare(tmp_path, monkeypatch, version="160.0.9000.1")

    auto_args, version = chromium.prepare_launch(
        tmp_path / "auto_follow",
        "standard",
        True,
        chromium_version="",
        chromium_platform="windows:15.0.0:x86_64",
        chromium_user_agent=WIN_UA_158,
    )
    assert version == "160.0.9000.1"
    assert any(a == f"--user-agent={WIN_UA_158.replace('158.0.0.0', '160.0.0.0')}" for a in auto_args)
    assert "--moltskin-brand-version=160.0.0.0" in auto_args
    assert "--moltskin-brand-full-version=160.0.9000.1" in auto_args

    # Explicit chromium_version pins the profile to that kernel; the UA is not auto-rebased.
    pinned_args, _ = chromium.prepare_launch(
        tmp_path / "pinned_kernel",
        "standard",
        True,
        chromium_version="160.0.9000.1",
        chromium_platform="windows:15.0.0:x86_64",
        chromium_user_agent=WIN_UA_158,
    )
    assert f"--user-agent={WIN_UA_158}" in pinned_args
    assert "--moltskin-brand-version=158.0.0.0" in pinned_args


# ---------------------------------------------------------------------------
# 2. iOS reduced UA derives OS version from chromium_platform
# ---------------------------------------------------------------------------


def test_ios_default_reduced_ua_derives_platform_version_and_keeps_fallback():
    ua_176 = chromium._default_target_reduced_ua("ios", "159.0.0.0", "ios:17.6:arm64")
    assert ua_176 is not None
    assert "CPU iPhone OS 17_6 like Mac OS X" in ua_176
    assert "CriOS/159.0.0.0" in ua_176

    ua_182 = chromium._default_target_reduced_ua("ios", "159.0.0.0", "ios:18.2:arm64")
    assert ua_182 is not None and "CPU iPhone OS 18_2 like Mac OS X" in ua_182

    # Absent, non-iOS or malformed platform presets keep the historical 18_2 fallback.
    for platform_spec in ("", "windows:15.0.0:x86_64", "ios:bad:arm64", "ios::arm64"):
        fallback = chromium._default_target_reduced_ua("ios", "159.0.0.0", platform_spec)
        assert fallback is not None and "CPU iPhone OS 18_2 like Mac OS X" in fallback


@pytest.mark.parametrize(
    ("platform_spec", "expected_os"),
    [
        ("ios:17.6:arm64", "CPU iPhone OS 17_6 like Mac OS X"),
        ("ios:18.2:arm64", "CPU iPhone OS 18_2 like Mac OS X"),
    ],
)
def test_prepare_launch_default_ios_ua_uses_platform_version(
    tmp_path, monkeypatch, platform_spec, expected_os
):
    _stub_prepare(tmp_path, monkeypatch, version="159.0.8154.59")
    args, _ = chromium.prepare_launch(
        tmp_path / "ios_default_ua",
        "standard",
        True,
        chromium_version="",
        chromium_platform=platform_spec,
        chromium_user_agent="",
    )
    ua_args = [a for a in args if a.startswith("--user-agent=")]
    assert len(ua_args) == 1
    assert expected_os in ua_args[0]
    assert "CriOS/159.0.0.0" in ua_args[0]


# ---------------------------------------------------------------------------
# 3. Standalone build_kernel_args / launch_browser UA sync, GPU fallback, clamp
# ---------------------------------------------------------------------------


def _linux_fp(seed: int = 42701) -> dict:
    return {
        "os_family": "linux",
        "cross_os_simulated": True,
        "chromium_platform": "linux:6.8.0:x86_64",
        "chromium_user_agent": "",
        "chromium_webgl": "",
        "chromium_screen": "1366x768x24@1",
        "browser_window_size": "1920x1080",
        "browser_language": "en-US",
        "browser_timezone": "UTC",
        "chromium_hardware_concurrency": 8,
        "chromium_device_memory": 8,
        "hardware_seed": standalone._deterministic_u32(str(seed), "hardware"),
    }


def test_standalone_build_kernel_args_syncs_stale_ua_and_masks_cross_os_gpu(tmp_path, monkeypatch):
    monkeypatch.setattr(host_platform, "family", "windows")
    monkeypatch.setattr(host_platform, "supports_chromium", True, raising=False)
    monkeypatch.setattr(
        standalone.chromium_native,
        "resolve_build",
        lambda _v="": (_ for _ in ()).throw(FileNotFoundError("no kernel")),
    )
    monkeypatch.setattr(
        standalone.chromium_native,
        "resolve_cross_os_fonts_dir",
        lambda _binary=None: Path(__file__).resolve().parents[1] / "chromium" / "cross_os_fonts",
    )
    fp = _linux_fp(seed=42701)
    fp["chromium_user_agent"] = WIN_UA_158.replace("Windows NT 10.0; Win64; x64", "X11; Linux x86_64")
    fp["cross_os_simulated"] = True
    monkeypatch.setattr(
        standalone.chromium_presets, "generate_chromium_preset", lambda **_kw: copy.deepcopy(fp)
    )

    res = standalone.build_kernel_args(
        os_family="linux",
        seed=42701,
        kernel_version="160.0.9000.1",
        local_fonts="standard",
        geolocation="blocked",
        webrtc_policy="standard",
        headless=True,
    )
    args = res["args"]
    assert any(a == "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36" for a in args)
    assert "--moltskin-brand-version=160.0.0.0" in args
    assert "--moltskin-brand-full-version=160.0.9000.1" in args
    # Cross-OS profile with empty chromium_webgl still masks the host GPU.
    assert "--moltskin-webgl-vendor=Google Inc. (Intel)" in args
    assert any(a.startswith("--moltskin-webgl-renderer=ANGLE (Intel, Mesa Intel(R) UHD Graphics 630") for a in args)
    assert "--moltskin-webgl-profile=linux-mesa" in args
    assert "--moltskin-webgpu-vendor=intel" in args
    assert "--moltskin-webgpu-architecture=gen-9" in args
    # Window size is clamped to screen work area using target-OS avail metrics.
    assert "--moltskin-screen-metrics=1366x768x24@1|1366x728" in args
    assert "--window-size=1366,728" in args


def test_standalone_launch_browser_syncs_persisted_cross_os_ua_on_kernel_upgrade(tmp_path, monkeypatch):
    profile_dir = tmp_path / "standalone-persisted"
    profile_dir.mkdir()
    fp = {
        "os_family": "macos",
        "cross_os_simulated": True,
        "chromium_platform": "macos:15.5.0:arm64",
        "chromium_user_agent": MAC_UA_159,
        "chromium_webgl": MACOS_M1,
        "chromium_screen": "1440x900x24@2",
        "browser_window_size": "1280x800",
        "browser_language": "en-US",
        "browser_timezone": "UTC",
        "chromium_hardware_concurrency": 8,
        "chromium_device_memory": 8,
        "hardware_seed": 12345,
        "local_fonts": "restricted",
        "chromium_canvas_noise": False,
        "chromium_audio_noise": False,
    }
    (profile_dir / standalone._FINGERPRINT_FILE).write_text(json.dumps(fp), encoding="utf-8")

    monkeypatch.setattr(host_platform, "family", "windows")
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: "windows")
    fake_build = chromium_native.InstalledBuild(
        tmp_path / "chromium-bin", "160.0.9000.1", ALL_CAPS
    )
    monkeypatch.setattr(standalone, "ensure_kernel", lambda **_kw: fake_build)
    monkeypatch.setattr(chromium, "resolve_build", lambda _v="": (fake_build.binary, fake_build.version, ALL_CAPS))
    monkeypatch.setattr(chromium, "check_access_policies", lambda *a: None)
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda _p: False)
    monkeypatch.setattr(standalone.chromium.macos_bundle, "ensure_browser_app_branded", lambda _b: None)

    captured: list[str] = []
    fake_proc = MagicMock()
    fake_proc.pid = 42424
    fake_proc.poll.return_value = None

    def _fake_popen(args, **_kw):
        captured.extend(args)
        return fake_proc

    monkeypatch.setattr(standalone.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(standalone.cdp, "read_devtools_endpoint", lambda *_a, **_kw: (54321, "/devtools/browser/test"))
    monkeypatch.setattr(standalone.host_platform, "cleanup_stale_chromium_lock", lambda _p: False)

    browser = standalone.launch_browser(
        profile=profile_dir,
        os_family="macos",
        auto_install=False,
        headless=True,
    )
    try:
        assert any(
            a == f"--user-agent={MAC_UA_159.replace('159.0.0.0', '160.0.0.0')}" for a in captured
        ), "persisted cross-OS UA must be rebased to the launched kernel major"
        assert "--moltskin-brand-version=160.0.0.0" in captured
        assert "--moltskin-brand-full-version=160.0.9000.1" in captured
        assert "--moltskin-webgl-profile=macos-apple" in captured
    finally:
        fake_proc.poll.return_value = 0
        browser.close()


# ---------------------------------------------------------------------------
# 4. Python <-> JS launch-arg parity matrix
# ---------------------------------------------------------------------------

_COMPARE_SWITCHES = frozenset({
    "user-agent",
    "moltskin-brand",
    "moltskin-brand-version",
    "moltskin-brand-full-version",
    "moltskin-platform",
    "moltskin-webgl-vendor",
    "moltskin-webgl-renderer",
    "moltskin-webgl-profile",
    "moltskin-webgpu-vendor",
    "moltskin-webgpu-architecture",
    "moltskin-screen-metrics",
    "force-device-scale-factor",
    "window-size",
    "accept-lang",
    "moltskin-locale",
    "moltskin-speech-voices",
    "moltskin-speech-factory-only",
    "moltskin-font-filter",
    "moltskin-disable-local-font-access",
    "moltskin-cross-os-fonts-dir",
    "touch-events",
    "enable-viewport",
    "blink-settings",
    "moltskin-hardware-concurrency",
    "moltskin-device-memory",
    "moltskin-hardware-seed",
    "moltskin-media-devices",
    "moltskin-port-scan-protection",
    "proxy-server",
    "force-webrtc-ip-handling-policy",
    "webrtc-ip-handling-policy",
    "moltskin-webrtc-public-ip",
    "moltskin-block-geolocation",
    "moltskin-geolocation",
    "moltskin-hide-webdriver",
})


def _extract_launch_flags(args: list[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for arg in args:
        if not arg.startswith("--"):
            continue
        body = arg[2:]
        key, _, value = body.partition("=")
        if key in _COMPARE_SWITCHES:
            found.setdefault(key, []).append(value)
    return {key: sorted(values) for key, values in sorted(found.items())}


def _case_profile(
    *,
    os_family: str,
    platform: str,
    webgl: str,
    screen: str,
    window: str,
    ua: str,
    language: str = "en-US",
    cores: int = 8,
    memory: int = 8,
    seed: int = 42701,
) -> dict:
    return {
        "os_family": os_family,
        "cross_os_simulated": os_family != "windows",
        "chromium_platform": platform,
        "chromium_user_agent": ua,
        "chromium_webgl": webgl,
        "chromium_screen": screen,
        "browser_window_size": window,
        "browser_language": language,
        "browser_timezone": "UTC",
        "chromium_hardware_concurrency": cores,
        "chromium_device_memory": memory,
        "hardware_seed": standalone._deterministic_u32(str(seed), "hardware"),
    }


def _matrix_cases() -> list[dict]:
    return [
        {
            "name": "auto_follow_chrome_desktop_ua",
            "version": "159.0.8154.113",
            "seed": 42701,
            "restrict_local_fonts": True,
            "fp": _case_profile(
                os_family="linux",
                platform="linux:6.8.0:x86_64",
                webgl="",
                screen="1920x1080x24@1.25",
                window="1440x900",
                ua=LINUX_UA_156,
                cores=8,
                memory=8,
                seed=42701,
            ),
        },
        {
            "name": "cross_os_future_kernel_major_160",
            "version": "160.0.9000.1",
            "seed": 42702,
            "restrict_local_fonts": True,
            "fp": _case_profile(
                os_family="macos",
                platform="macos:15.5.0:arm64",
                webgl=MACOS_M1,
                screen="1440x900x24@2",
                window="1280x800",
                ua=MAC_UA_159,
                cores=8,
                memory=8,
                seed=42702,
            ),
        },
        {
            "name": "ios_reduced_ua_with_platform_version_160",
            "version": "160.0.9000.1",
            "seed": 42703,
            "restrict_local_fonts": True,
            "fp": _case_profile(
                os_family="ios",
                platform="ios:17.6:arm64",
                webgl=IOS_GPU,
                screen="390x844x24@3",
                window="390x844",
                ua=IOS_UA_158,
                cores=6,
                memory=4,
                seed=42703,
            ),
        },
        {
            "name": "android_explicit_webgl_mali",
            "version": "159.0.8154.113",
            "seed": 42704,
            "restrict_local_fonts": True,
            "fp": _case_profile(
                os_family="android",
                platform="android:15.0.0:arm64:Pixel 9",
                webgl=ANDROID_MALI,
                screen="412x915x24@2.625",
                window="412x915",
                ua=ANDROID_UA_159,
                cores=8,
                memory=8,
                seed=42704,
            ),
        },
        {
            "name": "android_explicit_webgl_adreno_standard_fonts",
            "version": "159.0.8154.113",
            "seed": 42705,
            "restrict_local_fonts": False,
            "fp": _case_profile(
                os_family="android",
                platform="android:14.0.0:arm64:SM-S921B",
                webgl=ANDROID_ADRENO,
                screen="360x780x24@3",
                window="360x780",
                ua=ANDROID_UA_159,
                cores=8,
                memory=8,
                seed=42705,
            ),
        },
        {
            "name": "ios_explicit_webgl_apple_18_2",
            "version": "159.0.8154.113",
            "seed": 42706,
            "restrict_local_fonts": True,
            "fp": _case_profile(
                os_family="ios",
                platform="ios:18.2:arm64",
                webgl=IOS_GPU,
                screen="393x852x24@3",
                window="393x852",
                ua=IOS_UA_158.replace("17_6", "18_2").replace("158.0.0.0", "159.0.0.0"),
                cores=6,
                memory=4,
                seed=42706,
            ),
        },
        {
            "name": "restrict_local_fonts_same_os_windows",
            "version": "159.0.8154.113",
            "seed": 42707,
            "restrict_local_fonts": True,
            "fp": _case_profile(
                os_family="windows",
                platform="windows:15.0.0:x86_64",
                webgl=RTX_3060,
                screen="1920x1080x24@1",
                window="1920x1080",
                ua="",
                seed=42707,
            ),
        },
        {
            "name": "basic_windows_window_clamped_to_avail",
            "version": "159.0.8154.113",
            "seed": 42708,
            "restrict_local_fonts": False,
            "fp": _case_profile(
                os_family="windows",
                platform="windows:15.0.0:x86_64",
                webgl=UHD_630,
                screen="1366x768x24@1",
                window="1920x1080",
                ua="",
                language="",
                cores=8,
                memory=8,
                seed=42708,
            ),
        },
        {
            "name": "basic_linux_cross_os_empty_webgl",
            "version": "159.0.8154.113",
            "seed": 42709,
            "restrict_local_fonts": False,
            "fp": _case_profile(
                os_family="linux",
                platform="linux:6.8.0:x86_64",
                webgl="",
                screen="1366x768x24@1",
                window="1280x720",
                ua=LINUX_UA_159,
                seed=42709,
            ),
        },
    ]


def _run_js_build_args(repo_root: Path, payload: dict) -> dict:
    js_script = """
import fs from "node:fs";
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
Object.defineProperty(process, "platform", { value: "win32", configurable: true });
const { _buildChromiumArgs } = await import("./packages/js/src/launcher.mjs");
const caps = new Set(payload.caps);
const out = {};
for (const c of payload.cases) {
  out[c.name] = _buildChromiumArgs(
    { binary: "/fake/chrome", version: c.version, capabilities: caps },
    c.profileDir,
    c.fp,
    c.options,
    "",
  );
}
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        [shutil.which("node") or "node", "--input-type=module", "-e", js_script],
        cwd=repo_root,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(proc.stdout)


def test_python_js_launcher_flag_matrix_parity(tmp_path: Path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    repo_root = Path(__file__).resolve().parents[1]

    # Deterministic Windows host for all three launchers regardless of the CI runner OS.
    monkeypatch.setattr(host_platform, "family", "windows")
    monkeypatch.setattr(host_platform, "supports_chromium", True, raising=False)
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: "windows")
    monkeypatch.setattr(chromium, "check_access_policies", lambda *a: None)
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda _p: False)
    monkeypatch.setattr(chromium, "resolve_cross_os_fonts_dir", lambda _binary=None: repo_root / "chromium" / "cross_os_fonts")
    monkeypatch.setattr(
        chromium_native, "resolve_cross_os_fonts_dir", lambda _binary=None: repo_root / "chromium" / "cross_os_fonts"
    )

    state: dict = {"version": "159.0.8154.113", "fp": None}
    monkeypatch.setattr(chromium, "resolve_build", lambda _v="": (tmp_path / "Chromium", state["version"], ALL_CAPS))
    monkeypatch.setattr(
        chromium_native,
        "resolve_build",
        lambda _v="": chromium_native.InstalledBuild(tmp_path / "Chromium", state["version"], ALL_CAPS),
    )
    monkeypatch.setattr(
        standalone.chromium_presets,
        "generate_chromium_preset",
        lambda **_kw: copy.deepcopy(state["fp"]),
    )

    cases = _matrix_cases()
    js_cases = []
    for case in cases:
        js_dir = tmp_path / case["name"] / "js_profile"
        js_dir.mkdir(parents=True)
        js_cases.append({
            "name": case["name"],
            "version": case["version"],
            "profileDir": str(js_dir),
            "fp": case["fp"],
            "options": {
                "headless": True,
                "restrictLocalFonts": case["restrict_local_fonts"],
                "geolocation": "blocked",
            },
        })
    js_args = _run_js_build_args(
        repo_root,
        {"caps": sorted(ALL_CAPS), "cases": js_cases},
    )

    for case in cases:
        name = case["name"]
        version = case["version"]
        fp = case["fp"]
        restrict = case["restrict_local_fonts"]
        local_fonts = "restricted" if restrict else "standard"
        state["version"] = version
        state["fp"] = copy.deepcopy(fp)

        prep_dir = tmp_path / name / "prepare_profile"
        prep_dir.mkdir(parents=True)
        prepare_args, _ = chromium.prepare_launch(
            prep_dir,
            local_fonts,
            True,
            chromium_version="",
            chromium_user_agent=fp["chromium_user_agent"],
            chromium_platform=fp["chromium_platform"],
            chromium_webgl=fp["chromium_webgl"],
            chromium_screen=fp["chromium_screen"],
            browser_window_size=fp["browser_window_size"],
            browser_language=fp["browser_language"],
            hardware_concurrency=fp["chromium_hardware_concurrency"],
            device_memory=fp["chromium_device_memory"],
            hardware_seed=fp["hardware_seed"],
            geolocation="blocked",
            webrtc_policy="standard",
        )
        standalone_result = standalone.build_kernel_args(
            os_family=fp["os_family"],
            seed=case["seed"],
            language=fp["browser_language"],
            timezone=fp.get("browser_timezone", ""),
            local_fonts=local_fonts,
            geolocation="blocked",
            webrtc_policy="standard",
            headless=True,
            kernel_version=version,
        )
        standalone_args = standalone_result["args"]

        flags_prepare = _extract_launch_flags(prepare_args)
        flags_standalone = _extract_launch_flags(standalone_args)
        flags_js = _extract_launch_flags(js_args[name])

        assert flags_prepare == flags_standalone, (
            f"{name}: prepare_launch vs build_kernel_args drift\n"
            f"prepare={json.dumps(flags_prepare, indent=2)}\nstandalone={json.dumps(flags_standalone, indent=2)}"
        )
        assert flags_prepare == flags_js, (
            f"{name}: Python vs JS drift\n"
            f"python={json.dumps(flags_prepare, indent=2)}\njs={json.dumps(flags_js, indent=2)}"
        )

    # Spot-check critical values covered by the matrix.
    by_name = {case["name"]: _extract_launch_flags(js_args[case["name"]]) for case in cases}
    assert by_name["auto_follow_chrome_desktop_ua"]["user-agent"] == [
        LINUX_UA_156.replace("156.0.0.0", "159.0.0.0")
    ]
    assert by_name["cross_os_future_kernel_major_160"]["user-agent"] == [
        MAC_UA_159.replace("159.0.0.0", "160.0.0.0")
    ]
    ios_ua = by_name["ios_reduced_ua_with_platform_version_160"]["user-agent"][0]
    assert "CPU iPhone OS 17_6 like Mac OS X" in ios_ua
    assert "CriOS/160.0.0.0" in ios_ua
    assert by_name["android_explicit_webgl_mali"]["moltskin-webgl-profile"] == ["android-mali"]
    assert by_name["android_explicit_webgl_mali"]["moltskin-webgpu-vendor"] == ["arm"]
    assert by_name["android_explicit_webgl_mali"]["moltskin-webgpu-architecture"] == ["valhall"]
    assert by_name["android_explicit_webgl_adreno_standard_fonts"]["moltskin-webgl-profile"] == ["android-adreno"]
    assert by_name["android_explicit_webgl_adreno_standard_fonts"]["moltskin-webgpu-vendor"] == ["qualcomm"]
    assert by_name["ios_explicit_webgl_apple_18_2"]["moltskin-webgl-profile"] == ["ios-apple"]
    assert by_name["ios_explicit_webgl_apple_18_2"]["moltskin-webgpu-vendor"] == ["apple"]
    assert by_name["restrict_local_fonts_same_os_windows"]["moltskin-disable-local-font-access"] == [""]
    assert by_name["restrict_local_fonts_same_os_windows"]["moltskin-font-filter"] == ["windows"]
    assert "moltskin-disable-local-font-access" not in by_name["basic_windows_window_clamped_to_avail"]
    assert by_name["basic_windows_window_clamped_to_avail"]["window-size"] == ["1366,728"]
    assert by_name["basic_windows_window_clamped_to_avail"]["moltskin-screen-metrics"] == [
        "1366x768x24@1|1366x728"
    ]
    assert by_name["basic_linux_cross_os_empty_webgl"]["moltskin-webgl-profile"] == ["linux-mesa"]
    assert by_name["basic_linux_cross_os_empty_webgl"]["moltskin-webgpu-vendor"] == ["intel"]


def test_js_screen_avail_table_and_empty_cross_os_ua_parity(tmp_path: Path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    repo_root = Path(__file__).resolve().parents[1]
    from moltskin.services.core import config

    js_probe = """
import { _SCREEN_AVAIL_BY_OS, _buildChromiumArgs } from "./packages/js/src/launcher.mjs";
Object.defineProperty(process, "platform", { value: "win32", configurable: true });
const caps = new Set(["moltskin-brand", "moltskin-platform", "moltskin-webgl-info", "moltskin-webgl-params", "moltskin-webgl-gpu-families", "moltskin-webgpu"]);
const iosEmptyUaArgs = _buildChromiumArgs(
  { binary: "/fake/chrome", version: "159.0.8154.113", capabilities: caps },
  "/tmp/pf_ios_empty_ua",
  { os_family: "ios", chromium_platform: "ios:17.6:arm64", chromium_webgl: "", chromium_user_agent: "" },
  { headless: true },
  "",
);
process.stdout.write(JSON.stringify({ screenAvail: _SCREEN_AVAIL_BY_OS, iosEmptyUaArgs }));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", js_probe],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    out = json.loads(proc.stdout)
    assert out["screenAvail"] == config.CHROMIUM_SCREEN_AVAIL

    _stub_prepare(tmp_path, monkeypatch, version="159.0.8154.113")
    monkeypatch.setattr(
        chromium_native,
        "resolve_build",
        lambda _v="": chromium_native.InstalledBuild(tmp_path / "Chromium", "159.0.8154.113", ALL_CAPS),
    )
    empty_ios_fp = _case_profile(
        os_family="ios",
        platform="ios:17.6:arm64",
        webgl="",
        screen="390x844x24@3",
        window="390x844",
        ua="",
        cores=6,
        memory=4,
        seed=42799,
    )
    monkeypatch.setattr(
        standalone.chromium_presets,
        "generate_chromium_preset",
        lambda **_kw: copy.deepcopy(empty_ios_fp),
    )
    prep_args, _ = chromium.prepare_launch(
        tmp_path / "ios_empty_ua",
        "standard",
        True,
        chromium_version="",
        chromium_platform="ios:17.6:arm64",
        chromium_user_agent="",
    )
    st_args = standalone.build_kernel_args(
        os_family="ios",
        seed=42799,
        local_fonts="standard",
        geolocation="blocked",
        webrtc_policy="standard",
        headless=True,
        kernel_version="159.0.8154.113",
    )["args"]
    expected_ua = (
        "--user-agent=Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) CriOS/159.0.0.0 Mobile/15E148 Safari/604.1"
    )
    assert expected_ua in prep_args
    assert expected_ua in st_args
    assert expected_ua in out["iosEmptyUaArgs"]

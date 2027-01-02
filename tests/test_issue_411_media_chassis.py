"""Regression tests for Issue #411: desktop GPU presets at 1080p@1 must classify as desktop chassis."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from moltskin import standalone
from moltskin._chromium import native as chromium_native
from moltskin.services.core import chromium


RTX_3060 = (
    "NVIDIA GeForce RTX 3060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 "
    "(0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RTX_4060 = (
    "NVIDIA GeForce RTX 4060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 "
    "(0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RTX_3060_LAPTOP = (
    "NVIDIA GeForce RTX 3060 Laptop GPU|Google Inc. (NVIDIA)|ANGLE (NVIDIA, "
    "NVIDIA GeForce RTX 3060 Laptop GPU (0x00002520) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RTX_3070_MOBILE = (
    "NVIDIA GeForce RTX 3070 Mobile|Google Inc. (NVIDIA)|ANGLE (NVIDIA, "
    "NVIDIA GeForce RTX 3070 Mobile (0x0000249D) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RTX_3060_MAX_Q = (
    "NVIDIA GeForce RTX 3060 Max-Q|Google Inc. (NVIDIA)|ANGLE (NVIDIA, "
    "NVIDIA GeForce RTX 3060 with Max-Q Design (0x00002520) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
GTX_1660_SUPER = (
    "NVIDIA GeForce GTX 1660 SUPER|Google Inc. (NVIDIA)|ANGLE (NVIDIA, "
    "NVIDIA GeForce GTX 1660 SUPER (0x000021C4) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
GTX_1650_LAPTOP = (
    "NVIDIA GeForce GTX 1650 Laptop GPU|Google Inc. (NVIDIA)|ANGLE (NVIDIA, "
    "NVIDIA GeForce GTX 1650 Laptop GPU (0x00001F9D) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
UHD_630 = (
    "Intel UHD 630|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 630 "
    "(0x00003E9B) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
UHD_730 = (
    "Intel UHD 730|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 730 "
    "(0x00004692) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
UHD_770 = (
    "Intel UHD 770|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 770 "
    "(0x00004680) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
IRIS_XE = (
    "Intel Iris Xe|Google Inc. (Intel)|ANGLE (Intel, Intel(R) Iris(R) Xe Graphics "
    "(0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
UHD_620 = (
    "Intel UHD Graphics 620|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 620 "
    "(0x00003EA0) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RADEON_RX_6700_XT = (
    "AMD Radeon RX 6700 XT|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6700 XT "
    "(0x000073DF) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RADEON_RX_6800M = (
    "AMD Radeon RX 6800M|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6800M "
    "(0x000073D5) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RADEON_RX_6700M = (
    "AMD Radeon RX 6700M|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6700M "
    "(0x000073DF) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RADEON_RX_6600 = (
    "AMD Radeon RX 6600|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6600 "
    "(0x00000073) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RADEON_GRAPHICS = (
    "AMD Radeon(TM) Graphics|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon(TM) Graphics "
    "(0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
RADEON_780M = (
    "AMD Radeon 780M|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon 780M Graphics "
    "(0x000015BF) Direct3D11 vs_5_0 ps_5_0, D3D11)"
)


@pytest.mark.parametrize("target_family", ["windows", "linux"])
@pytest.mark.parametrize(
    "webgl",
    [RTX_3060, RTX_4060, GTX_1660_SUPER, UHD_630, UHD_730, UHD_770, RADEON_RX_6700_XT, RADEON_RX_6600],
)
@pytest.mark.parametrize(
    "screen",
    ["1920x1080x24@1", "1920x1080x24@1|1920x1040", "1920x1080x24@1.25", "2048x1152x24@1.25"],
)
def test_desktop_gpu_traits_at_desktop_1080p_screens_classify_desktop(target_family, webgl, screen):
    assert (
        chromium._infer_media_devices_chassis(
            target_family,
            screen,
            cross_os=True,
            chromium_webgl=webgl,
        )
        == "desktop"
    )


@pytest.mark.parametrize(
    "webgl",
    [
        RTX_3060_LAPTOP,
        RTX_3070_MOBILE,
        RTX_3060_MAX_Q,
        GTX_1650_LAPTOP,
        IRIS_XE,
        UHD_620,
        RADEON_GRAPHICS,
        RADEON_780M,
        RADEON_RX_6800M,
        RADEON_RX_6700M,
    ],
)
@pytest.mark.parametrize("screen", ["1920x1080x24@1|1920x1040", "1920x1080x24@1.25"])
def test_laptop_gpu_traits_win_over_desktop_tokens_at_1080p(webgl, screen):
    assert (
        chromium._infer_media_devices_chassis(
            "windows",
            screen,
            cross_os=True,
            chromium_webgl=webgl,
        )
        == "laptop"
    )


def test_laptop_gpu_tokens_take_priority_over_desktop_gpu_matching():
    assert chromium._desktop_gpu_chassis_trait(RTX_3060_LAPTOP) == "laptop"
    assert chromium._desktop_gpu_chassis_trait(RTX_3060_MAX_Q) == "laptop"
    assert chromium._desktop_gpu_chassis_trait("NVIDIA GeForce RTX 3060 Mobile") == "laptop"
    assert chromium._desktop_gpu_chassis_trait(RTX_3060) == "desktop"
    assert chromium._desktop_gpu_chassis_trait(RADEON_RX_6700_XT) == "desktop"
    assert chromium._desktop_gpu_chassis_trait(RADEON_RX_6800M) == "laptop"
    assert chromium._desktop_gpu_chassis_trait(RADEON_RX_6700M) == "laptop"
    assert chromium._desktop_gpu_chassis_trait(RADEON_GRAPHICS) == "laptop"
    assert chromium._desktop_gpu_chassis_trait("") == ""


def test_radeon_rx_mobile_gpu_wins_over_desktop_rx_token_at_1080p():
    assert (
        chromium._infer_media_devices_chassis(
            "windows",
            "1920x1080x24@1",
            cross_os=True,
            chromium_webgl=RADEON_RX_6800M,
        )
        == "laptop"
    )
    assert (
        chromium._infer_media_devices_chassis(
            "windows",
            "1920x1080x24@1",
            cross_os=True,
            chromium_webgl=RADEON_RX_6700_XT,
        )
        == "desktop"
    )


@pytest.mark.parametrize(
    "screen",
    [
        "",
        "1366x768x24@1",
        "1600x900x24@1",
        "1920x1080",
        "1920x1080x24@2",
        "1920x1080x24@1.5",
        "1920x1080x24@abc",
        "2560x1600x24@1.5",
    ],
)
def test_desktop_gpu_falls_back_to_laptop_without_desktop_realistic_screen(screen):
    assert (
        chromium._infer_media_devices_chassis(
            "windows",
            screen,
            cross_os=True,
            chromium_webgl=RTX_3060,
        )
        == "laptop"
    )


def test_existing_desktop_only_dims_macos_and_mobile_behavior_preserved():
    # Desktop-only resolutions keep existing desktop classification regardless of GPU.
    for webgl in ("", RTX_3060, RTX_3060_LAPTOP, IRIS_XE):
        assert (
            chromium._infer_media_devices_chassis(
                "windows",
                "2560x1440x24@2",
                cross_os=True,
                chromium_webgl=webgl,
            )
            == "desktop"
        )
        assert (
            chromium._infer_media_devices_chassis(
                "linux",
                "3840x2160x24@1.5",
                cross_os=True,
                chromium_webgl=webgl,
            )
            == "desktop"
        )

    # macOS chassis inference ignores GPU tokens and keeps existing screen-table behavior.
    assert (
        chromium._infer_media_devices_chassis(
            "macos",
            "1440x900x24@2",
            cross_os=True,
            chromium_webgl=RTX_3060,
        )
        == "laptop"
    )
    assert (
        chromium._infer_media_devices_chassis(
            "macos",
            "1920x1080x24@1",
            cross_os=True,
            chromium_webgl=RTX_3060,
        )
        == "desktop"
    )
    assert (
        chromium._infer_media_devices_chassis(
            "macos",
            "1280x800x24@2",
            cross_os=True,
            chromium_webgl=RTX_3060,
        )
        == "laptop"
    )

    # Mobile targets remain mobile even when a desktop GPU string is supplied.
    for target in ("android", "ios"):
        assert (
            chromium._infer_media_devices_chassis(
                target,
                "390x844x24@3",
                cross_os=True,
                chromium_webgl=RTX_3060,
            )
            == "mobile"
        )


def test_resolve_media_devices_arg_passes_chromium_webgl_and_preserves_native_gate():
    assert (
        chromium.resolve_media_devices_arg(
            target_family="windows",
            cross_os=False,
            chromium_screen="1920x1080x24@1",
            chromium_webgl=RTX_3060,
        )
        == "native"
    )
    assert (
        chromium.resolve_media_devices_arg(
            target_family="windows",
            cross_os=True,
            chromium_screen="1920x1080x24@1",
            chromium_webgl=RTX_3060,
        )
        == "virtual:desktop"
    )
    assert (
        chromium.resolve_media_devices_arg(
            target_family="windows",
            cross_os=False,
            chromium_screen="1920x1080x24@1",
            chromium_webgl=RTX_3060,
            canvas_noise_seed=123,
        )
        == "virtual:desktop"
    )
    assert (
        chromium.resolve_media_devices_arg(
            target_family="windows",
            cross_os=True,
            chromium_screen="1920x1080x24@1",
            chromium_webgl=RTX_3060_LAPTOP,
        )
        == "virtual:laptop"
    )
    # Backward-compatible default: no GPU hint falls back to the legacy screen set.
    assert (
        chromium.resolve_media_devices_arg(
            target_family="windows",
            cross_os=True,
            chromium_screen="1920x1080x24@1",
        )
        == "virtual:laptop"
    )
    assert (
        chromium.resolve_media_devices_arg(
            target_family="windows",
            cross_os=True,
            chromium_screen="2560x1440x24@2",
        )
        == "virtual:desktop"
    )


def _mock_prepare_launch(tmp_path: Path, monkeypatch, *, caps: frozenset[str], host_os: str = "macos"):
    monkeypatch.setattr(
        chromium,
        "resolve_build",
        lambda _ver: chromium_native.InstalledBuild(tmp_path / "Chromium", "159.0.8154.113", caps),
    )
    monkeypatch.setattr(chromium, "check_access_policies", lambda *args: None)
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda _p: False)
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: host_os)
    monkeypatch.setattr(chromium, "_host_macos_is_desktop", lambda: False)
    monkeypatch.setattr(chromium.macos_bundle, "ensure_browser_app_branded", lambda _b: None)


def test_prepare_launch_passes_chromium_webgl_to_media_devices_chassis(tmp_path: Path, monkeypatch):
    caps = frozenset({
        chromium_native.HARDWARE_PROFILE_CAPABILITY,
        chromium_native.MEDIA_DEVICES_CAPABILITY,
        chromium_native.PLATFORM_CAPABILITY,
        chromium_native.SCREEN_METRICS_CAPABILITY,
        chromium_native.WEBGL_INFO_CAPABILITY,
    })
    _mock_prepare_launch(tmp_path, monkeypatch, caps=caps)

    args_desktop, _ = chromium.prepare_launch(
        tmp_path / "pf_desktop",
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=RTX_3060,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:desktop" in args_desktop

    args_laptop, _ = chromium.prepare_launch(
        tmp_path / "pf_laptop",
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=IRIS_XE,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_laptop

    args_retina, _ = chromium.prepare_launch(
        tmp_path / "pf_retina",
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@2",
        chromium_webgl=RTX_3060,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_retina


def test_standalone_build_kernel_args_uses_webgl_for_media_devices_chassis(tmp_path: Path, monkeypatch):
    def _fake_generate(**_kwargs):
        return {
            "os_family": "windows",
            "chromium_platform": "windows:15.0.0:x86_64",
            "chromium_webgl": _fake_generate.webgl,
            "chromium_screen": _fake_generate.screen,
            "browser_window_size": "1440x900",
            "browser_language": "en-US",
            "browser_timezone": "UTC",
            "chromium_hardware_concurrency": 12,
            "chromium_device_memory": 8,
            "cross_os_simulated": False,
            "chromium_user_agent": "",
        }

    monkeypatch.setattr(
        standalone.chromium_native,
        "resolve_build",
        lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("no kernel")),
    )
    monkeypatch.setattr(standalone.chromium_presets, "generate_chromium_preset", _fake_generate)

    _fake_generate.webgl = RTX_3060
    _fake_generate.screen = "1920x1080x24@1|1920x1040"
    desktop = standalone.build_kernel_args(os_family="windows", seed=42, canvas_noise=True)
    assert "--moltskin-media-devices=virtual:desktop" in desktop["args"]

    _fake_generate.webgl = RTX_3060_LAPTOP
    laptop = standalone.build_kernel_args(os_family="windows", seed=42, canvas_noise=True)
    assert "--moltskin-media-devices=virtual:laptop" in laptop["args"]

    _fake_generate.webgl = RTX_3060
    _fake_generate.screen = "1366x768x24@1"
    small = standalone.build_kernel_args(os_family="windows", seed=42, canvas_noise=True)
    assert "--moltskin-media-devices=virtual:laptop" in small["args"]


def test_python_and_js_media_chassis_resolution_parity():
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available for JS parity check")
    cases = [
        ("windows", True, "1920x1080x24@1|1920x1040", RTX_3060, False, "virtual:desktop"),
        ("windows", True, "1920x1080x24@1.25", RTX_4060, False, "virtual:desktop"),
        ("windows", True, "1920x1080x24@1", RTX_3060_LAPTOP, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", RTX_3070_MOBILE, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", RTX_3060_MAX_Q, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", IRIS_XE, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", UHD_620, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", RADEON_GRAPHICS, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", RADEON_RX_6800M, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", RADEON_RX_6700M, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@1", UHD_630, False, "virtual:desktop"),
        ("windows", True, "1920x1080x24@1", RADEON_RX_6700_XT, False, "virtual:desktop"),
        ("linux", True, "1920x1080x24@1", UHD_770, False, "virtual:desktop"),
        ("windows", True, "1366x768x24@1", RTX_3060, False, "virtual:laptop"),
        ("windows", True, "1920x1080x24@2", RTX_3060, False, "virtual:laptop"),
        ("windows", True, "1920x1080", RTX_3060, False, "virtual:laptop"),
        ("windows", True, "2560x1440x24@2", RTX_3060, False, "virtual:desktop"),
        ("windows", True, "1920x1080x24@1", "", False, "virtual:laptop"),
        ("windows", False, "1920x1080x24@1", RTX_3060, False, "native"),
        ("windows", False, "1920x1080x24@1", RTX_3060, True, "virtual:desktop"),
        ("macos", True, "1440x900x24@2", RTX_3060, False, "virtual:laptop"),
        ("macos", True, "1920x1080x24@1", RTX_3060, False, "virtual:desktop"),
        ("android", True, "412x915x24@2.625", "", False, "virtual:mobile"),
        ("ios", True, "393x852x24@3", "", False, "virtual:mobile"),
    ]
    js_script = """
import { _resolveMediaDevicesArg } from "./packages/js/src/launcher.mjs";
const cases = JSON.parse(process.argv[1]);
const out = cases.map(([targetOs, crossOs, screen, webgl, noise]) =>
  _resolveMediaDevicesArg(targetOs, crossOs, screen, {
    chromium_webgl: webgl,
    canvas_noise_seed: noise ? 123 : 0,
  }),
);
process.stdout.write(JSON.stringify(out));
"""
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [node, "--input-type=module", "-e", js_script, json.dumps(cases)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    js_results = json.loads(proc.stdout)
    py_results = [
        chromium.resolve_media_devices_arg(
            target_family=target_os,
            cross_os=cross_os,
            chromium_screen=screen,
            chromium_webgl=webgl,
            canvas_noise_seed=123 if noise else 0,
        )
        for target_os, cross_os, screen, webgl, noise, _expected in cases
    ]
    expected = [case[-1] for case in cases]
    assert py_results == expected
    assert js_results == py_results


def test_preexisting_profiles_freeze_legacy_laptop_chassis_until_explicitly_regenerated(
    data_dir: Path, monkeypatch
):
    """Existing logged-in 1080p desktop-GPU profiles must not mutate enumerateDevices() on upgrade."""
    from moltskin.services.core import config, db

    caps = frozenset({
        chromium_native.HARDWARE_PROFILE_CAPABILITY,
        chromium_native.MEDIA_DEVICES_CAPABILITY,
        chromium_native.PLATFORM_CAPABILITY,
        chromium_native.SCREEN_METRICS_CAPABILITY,
        chromium_native.WEBGL_INFO_CAPABILITY,
    })
    _mock_prepare_launch(data_dir, monkeypatch, caps=caps)

    # 1. Disk-state freeze: an existing profile dir with Default/Preferences and no pin keeps virtual:laptop.
    legacy_dir = data_dir / "pf_preexisting_disk"
    (legacy_dir / "Default").mkdir(parents=True)
    (legacy_dir / "Default" / "Preferences").write_text("{}", encoding="utf-8")

    args_legacy, _ = chromium.prepare_launch(
        legacy_dir,
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=RTX_3060,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_legacy

    # Pinning the legacy launch preserves virtual:laptop on repeat launches, while an explicit GPU edit re-evaluates.
    chromium.persist_profile_media_chassis_pin(
        legacy_dir,
        target_family="windows",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=RTX_3060,
        resolved_mode="virtual:laptop",
    )
    args_repeat, _ = chromium.prepare_launch(
        legacy_dir,
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=RTX_3060,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_repeat

    args_after_gpu_edit, _ = chromium.prepare_launch(
        legacy_dir,
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=RTX_4060,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:desktop" in args_after_gpu_edit

    # 2. DB init_db() migration freeze: pre-upgrade profile with open_count > 0 pins virtual:laptop even before Preferences check.
    db.init_db()
    now = db.now()
    db_legacy_dir = str(config.profile_directory("pf_db_legacy"))
    with db.session() as conn:
        conn.execute("DELETE FROM settings WHERE key = '_migrated_media_chassis_v1'")
        conn.execute(
            "INSERT INTO profiles(id, name, status, engine, user_data_dir, chromium_platform, chromium_screen, "
            "chromium_webgl, open_count, last_opened_at, created_at, updated_at) "
            "VALUES (?, ?, 'ready', 'chromium', ?, ?, ?, ?, 3, ?, ?, ?)",
            (
                "pf_db_legacy",
                "已登录TikTok老窗",
                db_legacy_dir,
                "windows:15.0.0:x86_64",
                "1920x1080x24@1",
                RTX_3060,
                now,
                now,
                now,
            ),
        )
    db.init_db()
    migrated_dir = config.stored_profile_directory("pf_db_legacy", db_legacy_dir)
    assert (migrated_dir / chromium.MEDIA_CHASSIS_PIN_FILENAME).is_file()
    args_db_migrated, _ = chromium.prepare_launch(
        migrated_dir,
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        chromium_webgl=RTX_3060,
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_db_migrated

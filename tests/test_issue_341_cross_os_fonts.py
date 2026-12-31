"""Regression tests for Issue #341 Step 2 (Route C):
Cross-OS SIL OFL 1.1 metric-compatible substitute font pack & private Blink alias layer.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys

import pytest
from playwright.sync_api import sync_playwright

from moltskin._chromium import native
from moltskin.services.core import chromium

ROOT = Path(__file__).resolve().parents[1]
FONTS_ROOT = ROOT / "chromium" / "cross_os_fonts"
WIN_FONTS_DIR = FONTS_ROOT / "windows"
PATCH_0001 = ROOT / "chromium" / "patches" / "0001-moltskin-switches-and-flags.patch"
PATCH_0006 = ROOT / "chromium" / "patches" / "0006-fonts-filter.patch"

EXPECTED_BUNDLED_TTFS = (
    "barlow-regular.ttf",
    "cabin-regular.ttf",
    "caladea-regular.ttf",
    "carlito-regular.ttf",
    "cascadiamono-regular.ttf",
    "gelasio-regular.ttf",
    "inconsolata-regular.ttf",
    "lato-regular.ttf",
    "librefranklin-regular.ttf",
    "selawik-bold.ttf",
    "selawik-light.ttf",
    "selawik-regular.ttf",
    "selawik-semibold.ttf",
    "selawik-semilight.ttf",
)

PIXELSCAN_WIN_55 = (
    "Arial", "Calibri", "Cambria Math", "Cambria", "Candara", "Comic Sans MS", "Consolas",
    "Constantia", "Corbel", "Courier New", "Ebrima", "Franklin Gothic", "Gabriola", "Georgia",
    "Impact", "Lucida Console", "Lucida Sans Unicode", "MS Gothic", "MS PGothic", "MV Boli",
    "Malgun Gothic", "Marlett", "Microsoft Himalaya", "Microsoft JhengHei",
    "Microsoft New Tai Lue", "Microsoft PhagsPa", "Microsoft Sans Serif", "Microsoft YaHei",
    "Microsoft Yi Baiti", "MingLiU-ExtB", "Mongolian Baiti", "PMingLiU-ExtB",
    "Palatino Linotype", "Segoe Print", "Segoe Script", "Segoe UI Symbol", "Segoe UI",
    "SimSun", "SimSun-ExtB", "Sylfaen", "Trebuchet MS", "Verdana", "Webdings", "Gadugi",
    "Javanese Text", "Microsoft JhengHei UI", "Myanmar Text", "Sitka Small", "Yu Gothic",
    "MS UI Gothic", "Microsoft Tai Le", "MingLiU_HKSCS-ExtB", "Symbol", "Segoe UI Emoji",
    "Bahnschrift",
)

IPHEY_WIN_10 = (
    "Segoe UI", "Consolas", "Cambria", "Calibri", "Tahoma",
    "Franklin Gothic Medium", "Marlett", "Segoe UI Emoji",
    "Segoe UI Variable Display", "Segoe Fluent Icons",
)


def test_cross_os_font_pack_assets_and_licenses():
    licenses = (FONTS_ROOT / "THIRD_PARTY_LICENSES.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in licenses
    for family in ("Selawik", "Carlito", "Caladea", "Cascadia Mono", "Inconsolata", "Libre Franklin", "Barlow", "Cabin", "Lato", "Gelasio"):
        assert family in licenses, f"Missing license attribution for {family}"

    actual = sorted(p.name for p in WIN_FONTS_DIR.glob("*.ttf"))
    assert actual == list(EXPECTED_BUNDLED_TTFS)
    total_bytes = 0
    for name in EXPECTED_BUNDLED_TTFS:
        data = (WIN_FONTS_DIR / name).read_bytes()
        assert data[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true"), f"Invalid TTF header: {name}"
        total_bytes += len(data)
    # Keep the entire cross-OS substitute font pack lean (< 4 MB)
    assert total_bytes < 4 * 1024 * 1024, f"Font pack unexpectedly large: {total_bytes} bytes"


def test_patches_0001_and_0006_cross_os_fonts_integrity():
    p0001 = PATCH_0001.read_text(encoding="utf-8")
    assert 'puts("moltskin-cross-os-fonts")' in p0001
    assert 'kMoltskinCrossOsFontsDir[] =' in p0001
    assert "blink::switches::kMoltskinCrossOsFontsDir" in p0001

    p0006 = PATCH_0006.read_text(encoding="utf-8")
    assert "third_party/blink/renderer/platform/fonts/moltskin_cross_os_fonts.h" in p0006
    assert "third_party/blink/renderer/platform/fonts/skia/font_cache_skia.cc" in p0006
    assert "CreateMoltskinCrossOsBundledFontPlatformData" in p0006
    assert "ResolveMoltskinCrossOsHostAlias" in p0006

    # Verify kWindowsCoreAllowed covers every Pixelscan 55 + iphey 10 Windows font
    m_wcore = re.search(
        r"std::array<std::string_view,\s*(\d+)>\s*kWindowsCoreAllowed\s*=\s*\{\{(.*?)\}\};",
        p0006,
        re.S,
    )
    assert m_wcore is not None
    wcore_fonts = re.findall(r'"([^"]+)"', m_wcore.group(2))
    assert len(wcore_fonts) == int(m_wcore.group(1))
    assert wcore_fonts == sorted(wcore_fonts) and len(set(wcore_fonts)) == len(wcore_fonts)
    wcore_set = set(wcore_fonts)
    for fam in (*PIXELSCAN_WIN_55, *IPHEY_WIN_10):
        assert fam.lower() in wcore_set, f"Windows target font {fam!r} missing from kWindowsCoreAllowed"

    # Verify every bundled filename referenced in moltskin_cross_os_fonts.h exists on disk
    m_hdr = re.search(
        r"\+\+\+ b/third_party/blink/renderer/platform/fonts/moltskin_cross_os_fonts\.h\n(.*?)(?=\ndiff --git )",
        p0006,
        re.S,
    )
    assert m_hdr is not None
    hdr = re.sub(r"^\+", "", m_hdr.group(1), flags=re.M)
    refs = set(re.findall(r'"(windows/[^"]+\.ttf)"', hdr))
    assert len(refs) >= 14
    for rel in refs:
        assert (FONTS_ROOT / rel).is_file(), f"Header references missing font asset: {rel}"

    # Verify sorted alias arrays in moltskin_cross_os_fonts.h
    for arr_name in ("kMacWinAliases", "kLinuxWinAliases"):
        m_arr = re.search(
            rf"std::array<MoltskinCrossOsAliasEntry,\s*(\d+)>\s*{arr_name}\s*=\s*\{{\{{(.*?)\}}\}};",
            hdr,
            re.S,
        )
        assert m_arr is not None, f"Missing {arr_name}"
        keys = re.findall(r'\{"([^"]+)",\s*"[^"]+"\}', m_arr.group(2))
        assert len(keys) == int(m_arr.group(1))
        assert keys == sorted(keys) and len(set(keys)) == len(keys), f"{arr_name} not strictly sorted"


def test_launcher_and_packaging_wire_cross_os_fonts(tmp_path, monkeypatch):
    # Packaging scripts must stage chromium/cross_os_fonts into runtime bundles
    dmg_sh = (ROOT / "release" / "macos" / "build_dmg.sh").read_text(encoding="utf-8")
    deb_sh = (ROOT / "release" / "linux" / "build_deb.sh").read_text(encoding="utf-8")
    linux_py = (ROOT / "chromium" / "build_linux.py").read_text(encoding="utf-8")
    assert "cross_os_fonts" in dmg_sh
    assert "cross_os_fonts" in deb_sh
    assert "cross_os_fonts" in linux_py

    # Fake macOS bundle with Contents/Resources/cross_os_fonts/windows/selawik-regular.ttf
    app_bin = tmp_path / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    app_bin.parent.mkdir(parents=True)
    app_bin.write_text("", encoding="utf-8")
    fonts_dir = tmp_path / "Chromium.app" / "Contents" / "Resources" / "cross_os_fonts"
    (fonts_dir / "windows").mkdir(parents=True)
    (fonts_dir / "windows" / "selawik-regular.ttf").write_bytes(b"\x00\x01\x00\x00")

    caps = frozenset({
        native.CAPABILITY,
        native.PLATFORM_CAPABILITY,
        native.FONT_FILTER_CAPABILITY,
        native.FONT_FILTER_PROFILES_CAPABILITY,
        native.CROSS_OS_FONTS_CAPABILITY,
    })
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: "macos")
    monkeypatch.setattr(chromium, "resolve_build", lambda version: (app_bin, "159.0.8154.113", caps))
    monkeypatch.setattr(chromium, "check_access_policies", lambda *args: None)
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda path: False)

    prof_dir = tmp_path / "prof"
    prof_dir.mkdir()

    # Cross-OS Windows profile on macOS emits --moltskin-cross-os-fonts-dir pointing inside the bundle
    win_args, _ = chromium.prepare_launch(prof_dir, "restricted", True, chromium_platform="windows:15.0.0:x86_64")
    assert f"--{native.CROSS_OS_FONTS_DIR_SWITCH}={fonts_dir}" in win_args

    # Same-OS macOS profile does NOT emit --moltskin-cross-os-fonts-dir
    mac_args, _ = chromium.prepare_launch(prof_dir, "restricted", True, chromium_platform="macos:15.4.1:arm64")
    assert not any(a.startswith(f"--{native.CROSS_OS_FONTS_DIR_SWITCH}=") for a in mac_args)


@pytest.mark.skipif(
    os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1" or sys.platform != "darwin",
    reason="needs a macOS Chromium binary compiled with moltskin-cross-os-fonts",
)
def test_native_cross_os_windows_on_macos_55_of_55_and_zero_mac_leaks():
    binary, _, caps = native.probe_capabilities(native.default_binary())
    if native.CROSS_OS_FONTS_CAPABILITY not in caps:
        pytest.skip("installed Chromium binary predates moltskin-cross-os-fonts")
    if native.resolve_cross_os_fonts_dir(binary) is None:
        pytest.skip("cross_os_fonts directory not staged in test Chromium bundle")

    probe_js = """async ([ps55, iphey10]) => {
      const ctx = document.createElement('canvas').getContext('2d');
      const s = 'mmmmmmmmmmlliWM01';
      const sMulti = 'mmmmmmmmmmlliWM01∑中文😀';
      const cw = (f) => { ctx.font = '72px ' + f; return Math.round(ctx.measureText(s).width * 100) / 100; };
      const sysUiW = cw('system-ui');
      const segoeW = cw('"Segoe UI"');
      const arialW = cw('"Arial"');

      const box = document.createElement('div');
      box.style.cssText = 'position:absolute;left:-9999px;font-size:72px;line-height:normal;';
      document.body.appendChild(box);
      const dm = (f, fb, txt = s) => {
        const sp = document.createElement('span');
        sp.style.fontFamily = JSON.stringify(f) + ', ' + fb;
        sp.textContent = txt;
        box.appendChild(sp);
        const r = [sp.offsetWidth, sp.offsetHeight];
        sp.remove();
        return r;
      };
      const baseM = dm('__nope__', 'monospace', s), baseS = dm('__nope__', 'serif', s), baseSS = dm('__nope__', 'sans-serif', s);
      const baseMm = dm('__nope__', 'monospace', sMulti), baseSm = dm('__nope__', 'serif', sMulti), baseSSm = dm('__nope__', 'sans-serif', sMulti);
      const psSigs = {};
      for (const f of ps55) {
        const r1 = dm(f, 'monospace', s), r2 = dm(f, 'serif', s), r3 = dm(f, 'sans-serif', s);
        const m1 = dm(f, 'monospace', sMulti), m2 = dm(f, 'serif', sMulti), m3 = dm(f, 'sans-serif', sMulti);
        const hit = (r1[0]!==baseM[0]||r1[1]!==baseM[1]) || (r2[0]!==baseS[0]||r2[1]!==baseS[1]) || (r3[0]!==baseSS[0]||r3[1]!==baseSS[1])
                 || (m1[0]!==baseMm[0]||m1[1]!==baseMm[1]) || (m2[0]!==baseSm[0]||m2[1]!==baseSm[1]) || (m3[0]!==baseSSm[0]||m3[1]!==baseSSm[1]);
        psSigs[f] = { hit, sig: `${r1[0]}x${r1[1]}|${r2[0]}x${r2[1]}|${r3[0]}x${r3[1]}//${m1[0]}x${m1[1]}|${m2[0]}x${m2[1]}|${m3[0]}x${m3[1]}` };
      }

      const macBlocked = [
        'PingFang SC', 'Helvetica Neue', 'Helvetica', 'Menlo', 'Monaco', 'Apple Color Emoji',
        'Apple SD Gothic Neo', 'Avenir', 'Geneva', 'Lucida Grande', 'Palatino', 'Songti SC',
        'Hiragino Sans', 'Chalkduster', 'Zapfino', 'Charter', 'Bradley Hand', 'Apple Symbols',
      ];
      const macLeaks = [];
      for (const f of macBlocked) {
        const r1 = dm(f, 'monospace'), r2 = dm(f, 'serif'), r3 = dm(f, 'sans-serif');
        if ((r1[0]!==baseM[0]||r1[1]!==baseM[1]) || (r2[0]!==baseS[0]||r2[1]!==baseS[1]) || (r3[0]!==baseSS[0]||r3[1]!==baseSS[1])) {
          macLeaks.push(f);
        }
      }

      const loads = {};
      for (const name of ['Segoe UI', 'Calibri', 'Cambria', 'Consolas', 'Microsoft YaHei', 'PingFang SC', 'Helvetica Neue', 'Menlo']) {
        try {
          const face = new FontFace(name, `local("${name}")`);
          await face.load();
          loads[name] = face.status;
        } catch {
          loads[name] = 'error';
        }
      }
      return { sysUiW, segoeW, arialW, psSigs, macLeaks, loads };
    }"""

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=str(binary),
            headless=True,
            args=["--moltskin-font-filter=windows"],
        )
        try:
            page = browser.new_page()
            page.set_content("<html><body>cross-os fonts test</body></html>")
            res = page.evaluate(probe_js, [list(PIXELSCAN_WIN_55), list(IPHEY_WIN_10)])
        finally:
            browser.close()

    # system-ui resolves to Segoe UI (Selawik) rather than collapsing onto Arial
    assert res["sysUiW"] == res["segoeW"]
    assert res["segoeW"] != res["arialW"]

    # All 55 Pixelscan Windows core fonts resolve AND have pairwise distinct (width, height) signatures
    missing = [f for f, v in res["psSigs"].items() if not v["hit"]]
    assert not missing, f"Missing Pixelscan Windows core fonts: {missing}"
    sigs = [v["sig"] for v in res["psSigs"].values()]
    assert len(set(sigs)) == len(PIXELSCAN_WIN_55), "Duplicate (w, h) signatures detected among Pixelscan 55 fonts"

    # Zero macOS-exclusive fonts leak directly
    assert res["macLeaks"] == [], f"macOS fonts leaked under Windows filter: {res['macLeaks']}"

    # Local FontFace agrees with Canvas/DOM
    for win_fam in ("Segoe UI", "Calibri", "Cambria", "Consolas", "Microsoft YaHei"):
        assert res["loads"][win_fam] == "loaded", (win_fam, res["loads"])
    for mac_fam in ("PingFang SC", "Helvetica Neue", "Menlo"):
        assert res["loads"][mac_fam] == "error", (mac_fam, res["loads"])

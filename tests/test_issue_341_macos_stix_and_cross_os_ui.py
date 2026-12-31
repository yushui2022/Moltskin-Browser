"""Regression tests for Issue #341 Step 1:
1) Stock macOS Supplemental STIX* fonts promoted from kMacosOptionalPool to kMacosCoreAllowed
   (eliminating ~70% random Pixelscan Masking detected on same-OS macOS restricted profiles),
   plus #189 leftover localized Windows JP font cleanup and unified-diff hunk integrity.
2) Explicit cross-OS compatibility warning banners in Profile Editor, Batch Create, and Settings
   with complete 20-language i18n coverage.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
PATCH_0006 = ROOT / "chromium" / "patches" / "0006-fonts-filter.patch"
WEB_DIR = ROOT / "web"

STIX_13 = (
    "stixgeneral",
    "stixintegralsd",
    "stixintegralssm",
    "stixintegralsup",
    "stixintegralsupd",
    "stixintegralsupsm",
    "stixnonunicode",
    "stixsizefivesym",
    "stixsizefoursym",
    "stixsizeonesym",
    "stixsizethreesym",
    "stixsizetwosym",
    "stixvariants",
)

MACOS_OPT_KEPT = (
    "athelas",
    "iowan old style",
    "marion",
    "rockwell",
    "seravek",
    "superclarendon",
)


def test_issue_341_0006_macos_stix_in_core_and_patch_integrity():
    text = PATCH_0006.read_text(encoding="utf-8")

    # 1. Exact unified-diff hunk line count for newly added moltskin_font_filter.h
    m_hunk = re.search(
        r"\+\+\+ b/third_party/blink/renderer/platform/fonts/moltskin_font_filter\.h\n"
        r"@@ -0,0 \+1,(\d+) @@\n(.*?)(?=\ndiff --git )",
        text,
        re.S,
    )
    assert m_hunk is not None
    declared_lines = int(m_hunk.group(1))
    body_lines = m_hunk.group(2).splitlines()
    assert all(line.startswith("+") for line in body_lines)
    assert len(body_lines) == declared_lines, (
        f"moltskin_font_filter.h hunk declares {declared_lines} lines but has {len(body_lines)}"
    )

    # 2. kMacosCoreAllowed exact size, strict ASCII sort, and all 13 stock STIX* fonts present
    m_core = re.search(
        r"std::array<std::string_view,\s*(\d+)>\s*kMacosCoreAllowed\s*=\s*\{\{(.*?)\}\};",
        text,
        re.S,
    )
    assert m_core is not None
    core_declared = int(m_core.group(1))
    core_fonts = re.findall(r'"([^"]+)"', m_core.group(2))
    assert len(core_fonts) == core_declared
    assert core_fonts == sorted(core_fonts) and len(set(core_fonts)) == len(core_fonts)
    for stix in STIX_13:
        assert stix in core_fonts, f"Expected stock macOS font {stix!r} in kMacosCoreAllowed"

    # 3. kMacosOptionalPool exact size, strict ASCII sort, no STIX* / pkg 36U, keeps pkg 30..35
    m_opt = re.search(
        r"std::array<MoltskinOptionalFont,\s*(\d+)>\s*kMacosOptionalPool\s*=\s*\{\{(.*?)\}\};",
        text,
        re.S,
    )
    assert m_opt is not None
    opt_declared = int(m_opt.group(1))
    opt_entries = re.findall(r'\{"([^"]+)",\s*(\d+)U\}', m_opt.group(2))
    assert len(opt_entries) == opt_declared
    opt_names = [name for name, _ in opt_entries]
    assert opt_names == sorted(opt_names) and len(set(opt_names)) == len(opt_names)
    for stix in STIX_13:
        assert stix not in opt_names, f"Stock macOS font {stix!r} must not be gated in kMacosOptionalPool"
    assert all(int(pkg) != 36 for _, pkg in opt_entries)
    for kept in MACOS_OPT_KEPT:
        assert kept in opt_names, f"Expected {kept!r} to remain in kMacosOptionalPool for stock-Mac seed variance"

    # 4. Leftover #189 Windows Japanese localized names removed from kMacos localized allowlist
    macos_loc_section = text.split("if (profile == MoltskinFontProfile::kMacos) {", 1)[1].split(
        "if (profile == MoltskinFontProfile::kWindows) {", 1
    )[0]
    for win_jp in ("メイリオ", "ｍｓ ゴシック", "ｍｓ ｐゴシック", "ｍｓ 明朝", "ｍｓ ｐ明朝", "56U"):
        assert win_jp not in macos_loc_section, f"Leftover Windows font {win_jp!r} in kMacos localized list"


def test_issue_341_cross_os_warning_banner_html_and_i18n():
    from moltskin.services.core.web_templates import render_index_html

    rendered = render_index_html(WEB_DIR)
    for elem_id in ("fCrossOsWarn", "fCrossOsRoute", "bCrossOsWarn", "bCrossOsRoute", "pdCrossOsWarn", "pdCrossOsRoute"):
        assert f'id="{elem_id}"' in rendered, f"Missing #{elem_id} in rendered index.html"

    title_zh = "跨系统环境提示"
    body_zh = (
        "当前窗口目标系统与本机宿主机不一致，宿主机缺少目标系统的原生专有字体与图形渲染栈，"
        "Pixelscan、iphey 等严格风控检测可能识别出跨系统差异；高风控账号建议优先选择与本机一致的原生系统画像。"
    )
    assert title_zh in rendered
    assert body_zh in rendered

    i18n_files = sorted((WEB_DIR / "i18n").glob("*.json"))
    assert len(i18n_files) == 19
    for fp in i18n_files:
        static_map = json.loads(fp.read_text(encoding="utf-8")).get("static") or {}
        assert title_zh in static_map and static_map[title_zh].strip(), f"Missing title in {fp.name}"
        assert body_zh in static_map and static_map[body_zh].strip(), f"Missing body in {fp.name}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for JS syntax and behavior checks")
def test_issue_341_cross_os_warning_js_logic():
    for js_file in ("web/js/profiles.js", "web/js/settings.js"):
        subprocess.run(["node", "--check", str(ROOT / js_file)], check=True)

    profiles_js = (WEB_DIR / "js" / "profiles.js").read_text(encoding="utf-8")
    settings_js = (WEB_DIR / "js" / "settings.js").read_text(encoding="utf-8")

    # Extract and evaluate the exact cross-OS helper functions in Node
    m_prof = re.search(
        r"(function hostOsFamily\(\)[\s\S]*?function renderCrossOsWarning\(prefix\)[\s\S]*?\n\})",
        profiles_js,
    )
    m_set = re.search(
        r"(function syncProfileDefaultsCrossOsWarn\(\)[\s\S]*?\n\})",
        settings_js,
    )
    assert m_prof is not None and m_set is not None

    harness = (
        "const assert = require('assert');\n"
        "const elems = {};\n"
        "const $ = (id) => elems[id] || null;\n"
        "let state = { engine: { chromium: { host_os_family: 'macos', host_os: 'macOS 15.4.1' } } };\n"
        "let batchTemplateHardwareOs = 'auto';\n"
        + m_prof.group(1) + "\n"
        + m_set.group(1) + "\n"
        + r"""
function resetElems() {
  for (const k of Object.keys(elems)) delete elems[k];
  elems.fEngine = { value: 'chromium' };
  elems.fChromiumPlatform = { value: '' };
  elems.fPresetOsFamily = { value: 'auto' };
  elems.fCrossOsWarn = { hidden: true };
  elems.fCrossOsRoute = { textContent: '' };
  elems.bEngine = { value: 'chromium' };
  elems.bChromiumPlatform = { value: '' };
  elems.bAutoChromiumPreset = { checked: true };
  elems.bCrossOsWarn = { hidden: true };
  elems.bCrossOsRoute = { textContent: '' };
  elems.pdHardwareMode = { value: 'random_auto' };
  elems.pdPlatform = { value: '' };
  elems.pdCrossOsWarn = { hidden: true };
  elems.pdCrossOsRoute = { textContent: '' };
}

// 1. macOS host + Windows profile -> banner visible
resetElems();
elems.fChromiumPlatform.value = 'windows:15.0.0:x86_64';
renderCrossOsWarning('f');
assert.strictEqual(elems.fCrossOsWarn.hidden, false);
assert.strictEqual(elems.fCrossOsRoute.textContent, 'macOS → Windows');

// 2. macOS host + same-OS macOS platform -> hidden
elems.fChromiumPlatform.value = 'macos:15.4.1:arm64';
renderCrossOsWarning('f');
assert.strictEqual(elems.fCrossOsWarn.hidden, true);

// 3. macOS host + macOS platform currently set, user switches preset selector to Windows -> visible immediately
elems.fPresetOsFamily.value = 'windows';
renderCrossOsWarning('f');
assert.strictEqual(elems.fCrossOsWarn.hidden, false);
assert.strictEqual(elems.fCrossOsRoute.textContent, 'macOS → Windows');

// 4. macOS host + mobile preset (android / ios) -> hidden (mobile touch simulation handled separately)
elems.fChromiumPlatform.value = 'android:15.0.0:arm64';
elems.fPresetOsFamily.value = 'android';
renderCrossOsWarning('f');
assert.strictEqual(elems.fCrossOsWarn.hidden, true);

// 5. Batch modal with Windows platform on macOS host -> visible
elems.bChromiumPlatform.value = 'windows:15.0.0:x86_64';
renderCrossOsWarning('b');
assert.strictEqual(elems.bCrossOsWarn.hidden, false);
assert.strictEqual(elems.bCrossOsRoute.textContent, 'macOS → Windows');

// 6. Batch modal with auto-preset random_windows template -> visible
elems.bChromiumPlatform.value = '';
batchTemplateHardwareOs = 'windows';
renderCrossOsWarning('b');
assert.strictEqual(elems.bCrossOsWarn.hidden, false);
assert.strictEqual(elems.bCrossOsRoute.textContent, 'macOS → Windows');

// 7. Settings profile defaults: random_windows on macOS -> visible; random_auto -> hidden; manual Windows -> visible
elems.pdHardwareMode.value = 'random_windows';
syncProfileDefaultsCrossOsWarn();
assert.strictEqual(elems.pdCrossOsWarn.hidden, false);
assert.strictEqual(elems.pdCrossOsRoute.textContent, 'macOS → Windows');

elems.pdHardwareMode.value = 'random_auto';
syncProfileDefaultsCrossOsWarn();
assert.strictEqual(elems.pdCrossOsWarn.hidden, true);

elems.pdHardwareMode.value = 'manual';
elems.pdPlatform.value = 'windows:15.0.0:x86_64';
syncProfileDefaultsCrossOsWarn();
assert.strictEqual(elems.pdCrossOsWarn.hidden, false);

// 8. Windows host + macOS profile -> visible with reversed route
state.engine.chromium = { host_os_family: 'windows', host_os: 'Windows 11' };
resetElems();
elems.fChromiumPlatform.value = 'macos:15.4.1:arm64';
renderCrossOsWarning('f');
assert.strictEqual(elems.fCrossOsWarn.hidden, false);
assert.strictEqual(elems.fCrossOsRoute.textContent, 'Windows → macOS');

elems.fChromiumPlatform.value = 'windows:15.0.0:x86_64';
renderCrossOsWarning('f');
assert.strictEqual(elems.fCrossOsWarn.hidden, true);
"""
    )
    subprocess.run(["node", "-e", harness], check=True)

"""Offline doc-drift guard: keeps key metrics across README, AGENTS, SLA, coverage & API docs synced with code."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def _patch_stats() -> tuple[int, int, int, int, int, tuple[int, int]]:
    patches = sorted((ROOT / "chromium" / "patches").glob("*.patch"))
    unique_files: set[str] = set()
    ins = dels = total_lines = 0
    p0010_lines = p0010_files = 0
    for p in patches:
        lines = p.read_text(encoding="utf-8").splitlines()
        total_lines += len(lines)
        pfiles: set[str] = set()
        for ln in lines:
            if ln.startswith("+++ b/"):
                f = ln[6:].strip()
                pfiles.add(f)
                unique_files.add(f)
            elif ln.startswith("+") and not ln.startswith("+++ "):
                ins += 1
            elif ln.startswith("-") and not ln.startswith("--- "):
                dels += 1
        if p.name.startswith("0010-"):
            p0010_lines = len(lines)
            p0010_files = len(pfiles)
    return len(patches), len(unique_files), ins, dels, total_lines, (p0010_lines, p0010_files)


def _declared_capabilities() -> list[str]:
    p0001 = (ROOT / "chromium" / "patches" / "0001-moltskin-switches-and-flags.patch").read_text(encoding="utf-8")
    return re.findall(r'^\+\s*puts\("(moltskin-[a-z0-9-]+)"\);', p0001, re.M)


_PLATFORMS = ("macos", "windows", "linux")
_PLATFORM_FLAGS = {
    "BUILDFLAG(IS_MAC)": "macos",
    "BUILDFLAG(IS_LINUX)": "linux",
    "BUILDFLAG(IS_WIN)": "windows",
}


def _pinned_chromium_version() -> str:
    upstream = json.loads((ROOT / "chromium" / "upstream.json").read_text(encoding="utf-8"))
    return str(upstream["version"])


def _eval_platform_condition(expr: str, platform: str) -> bool:
    """Evaluate a #if condition for one platform; fail loudly on unknown macros/syntax."""
    compact = re.sub(r"\s+", "", expr.split("//", 1)[0])
    tokens = re.findall(r"&&|\|\||!|\(|\)|BUILDFLAG\([A-Za-z0-9_]+\)|[A-Za-z0-9_]+", compact)
    if not tokens or "".join(tokens) != compact:
        raise AssertionError(f"Unsupported preprocessor condition syntax in 0001: {expr!r}")
    pos = 0

    def parse_or() -> bool:
        nonlocal pos
        value = parse_and()
        while pos < len(tokens) and tokens[pos] == "||":
            pos += 1
            rhs = parse_and()
            value = value or rhs
        return value

    def parse_and() -> bool:
        nonlocal pos
        value = parse_unary()
        while pos < len(tokens) and tokens[pos] == "&&":
            pos += 1
            rhs = parse_unary()
            value = value and rhs
        return value

    def parse_unary() -> bool:
        nonlocal pos
        if pos >= len(tokens):
            raise AssertionError(f"Truncated preprocessor condition in 0001: {expr!r}")
        token = tokens[pos]
        if token == "!":
            pos += 1
            return not parse_unary()
        if token == "(":
            pos += 1
            value = parse_or()
            if pos >= len(tokens) or tokens[pos] != ")":
                raise AssertionError(f"Unbalanced parentheses in 0001 condition: {expr!r}")
            pos += 1
            return value
        pos += 1
        if token in _PLATFORM_FLAGS:
            return _PLATFORM_FLAGS[token] == platform
        raise AssertionError(f"Unsupported preprocessor token {token!r} in 0001 condition: {expr!r}")

    result = parse_or()
    if pos != len(tokens):
        raise AssertionError(f"Trailing tokens in 0001 condition: {expr!r}")
    return result


def _capability_platform_probes() -> dict[str, set[str]]:
    """Map each desktop platform to the probes emitted by 0001's preprocessor branches."""
    p0001 = (ROOT / "chromium" / "patches" / "0001-moltskin-switches-and-flags.patch").read_text(encoding="utf-8")
    lines = p0001.splitlines()
    start = next(i for i, ln in enumerate(lines) if 'HasSwitch("moltskin-capabilities")' in ln)
    end = next(i for i in range(start, len(lines)) if "fflush(stdout);" in lines[i])
    active = set(_PLATFORMS)
    # Each stack entry stores (parent active platforms, platforms already matched by an earlier branch).
    stack: list[tuple[set[str], set[str]]] = []
    probes = {platform: set() for platform in _PLATFORMS}
    for raw in lines[start:end]:
        line = raw[1:] if raw[:1] in {"+", "-", " "} else raw
        stripped = line.strip()
        directive = re.match(r"#\s*([a-z]+)\b(.*)", stripped)
        if directive:
            keyword, rest = directive.group(1), directive.group(2).strip()
            if keyword == "if":
                cond_platforms = {p for p in _PLATFORMS if _eval_platform_condition(rest, p)}
                taken = active & cond_platforms
                stack.append((set(active), set(taken)))
                active = taken
            elif keyword == "elif":
                if not stack:
                    raise AssertionError("#elif without #if in 0001 capability block")
                parent_active, taken = stack[-1]
                cond_platforms = {p for p in _PLATFORMS if _eval_platform_condition(rest, p)}
                active = (parent_active - taken) & cond_platforms
                stack[-1] = (parent_active, taken | active)
            elif keyword == "else":
                if not stack:
                    raise AssertionError("#else without #if in 0001 capability block")
                parent_active, taken = stack[-1]
                active = parent_active - taken
                stack[-1] = (parent_active, set(parent_active))
            elif keyword == "endif":
                if not stack:
                    raise AssertionError("#endif without #if in 0001 capability block")
                active = stack.pop()[0]
            else:
                raise AssertionError(f"Unsupported preprocessor directive in 0001 capability block: {stripped!r}")
        else:
            match = re.match(r'puts\("(moltskin-[a-z0-9-]+)"\);', stripped)
            if match:
                for platform in active:
                    probes[platform].add(match.group(1))
    if stack:
        raise AssertionError("Unclosed preprocessor conditional in 0001 capability block")
    return probes


def _mcp_tool_count() -> int:
    core_dir = ROOT / "moltskin" / "services" / "core"
    files = [core_dir / "mcp_server.py", *sorted((core_dir / "_mcp").glob("*.py"))]
    return sum(
        len(re.findall(r"@mcp\.tool\b", p.read_text(encoding="utf-8")))
        for p in files
        if p.is_file()
    )


def _router_count() -> int:
    routers_dir = ROOT / "moltskin" / "services" / "routers"
    candidates = [
        p
        for p in routers_dir.glob("*.py")
        if p.name not in ("__init__.py", "common.py")
    ]
    candidates.extend(
        sub / "__init__.py"
        for sub in routers_dir.iterdir()
        if sub.is_dir() and not sub.name.startswith(("_", ".")) and (sub / "__init__.py").is_file()
    )
    return sum(1 for p in candidates if "APIRouter(" in p.read_text(encoding="utf-8"))


def test_patch_and_capability_metrics_stay_synced_across_docs():
    patch_count, file_count, ins, dels, total_lines, (p0010_lines, p0010_files) = _patch_stats()
    pinned_version = _pinned_chromium_version()
    caps = _declared_capabilities()
    cap_count = len(caps)
    platform_probes = _capability_platform_probes()
    assert patch_count == 10
    assert cap_count >= 35
    assert len(set(caps)) == cap_count
    declared = set(caps)
    for platform in _PLATFORMS:
        assert platform_probes[platform], f"0001 declares no probes for {platform}"
        assert platform_probes[platform] <= declared, f"0001 maps unknown probes to {platform}"
    counted = set().union(*platform_probes.values())
    assert counted == declared, f"Probes missing from all platform branches: {sorted(declared - counted)}"

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_zh = (ROOT / "docs" / "i18n" / "README.zh-CN.md").read_text(encoding="utf-8")
    readme_fr = (ROOT / "docs" / "i18n" / "README.fr.md").read_text(encoding="utf-8")
    cov_en = (ROOT / "chromium" / "fingerprint-coverage.md").read_text(encoding="utf-8")
    cov_zh = (ROOT / "docs" / "i18n" / "fingerprint-coverage.zh-CN.md").read_text(encoding="utf-8")
    sla = (ROOT / "chromium" / "UPSTREAM_SLA.md").read_text(encoding="utf-8")
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    verification = (ROOT / "docs" / "VERIFICATION.md").read_text(encoding="utf-8")
    verification_zh = (ROOT / "docs" / "i18n" / "VERIFICATION.zh-CN.md").read_text(encoding="utf-8")
    chromium_readme = (ROOT / "chromium" / "README.md").read_text(encoding="utf-8")
    chromium_readme_zh = (ROOT / "docs" / "i18n" / "chromium-README.zh-CN.md").read_text(encoding="utf-8")
    llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
    ai_quickstart = (ROOT / "docs" / "AI_QUICKSTART.md").read_text(encoding="utf-8")
    ai_quickstart_zh = (ROOT / "docs" / "i18n" / "AI_QUICKSTART.zh-CN.md").read_text(encoding="utf-8")
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")

    # Capability wording matches 0001 per platform: declared total plus each platform's effective count
    counts = {platform: len(names) for platform, names in platform_probes.items()}
    ratios = {platform: f"{count}/{count}" for platform, count in counts.items()}
    mac_ratio, win_ratio, linux_ratio = ratios["macos"], ratios["windows"], ratios["linux"]
    en_counts = f"`{mac_ratio}` on macOS, `{win_ratio}` on Windows, `{linux_ratio}` on Linux"
    zh_counts = f"macOS 实装 `{mac_ratio}`、Windows 实装 `{win_ratio}`、Linux 实装 `{linux_ratio}`"
    assert f"{cap_count} declared native capability probes" in readme
    assert en_counts in readme
    assert f"声明 {cap_count} 项原生能力探针" in readme_zh
    assert zh_counts in readme_zh
    assert f"{cap_count} sondes de capacités natives déclarées" in readme_fr
    assert f"`{mac_ratio}` sur macOS, `{win_ratio}` sur Windows, `{linux_ratio}` sur Linux" in readme_fr
    assert f"**{cap_count} native capability probes**" in cov_en
    assert f"**{mac_ratio}** on macOS, **{win_ratio}** on Windows, and **{linux_ratio}** on Linux" in cov_en
    assert f"**{cap_count} 项**" in cov_zh
    assert f"macOS 实装 **{mac_ratio}**、Windows 实装 **{win_ratio}**、Linux 实装 **{linux_ratio}**" in cov_zh
    assert f"**{cap_count} declared native capability probes**" in sla
    assert en_counts in sla
    assert f"**{cap_count} 项**" in agents
    assert f"macOS 实装 {mac_ratio}、Windows 实装 {win_ratio}、Linux 实装 {linux_ratio}" in agents
    assert f"macOS 实装 {counts['macos']} 项、Windows 实装 {counts['windows']} 项、Linux 实装 {counts['linux']} 项" in agents
    assert f"{cap_count} declared native capability probes" in verification
    assert en_counts in verification
    assert (
        f"声明 {cap_count} 项原生探针（macOS 实装 `{mac_ratio}`、Windows 实装 `{win_ratio}`、Linux 实装 `{linux_ratio}`）"
        in verification_zh
    )
    assert pinned_version in llms
    assert f"{cap_count} declared native capability probes" in llms
    assert en_counts in llms
    assert f"{cap_count} declared native capability probes" in ai_quickstart
    assert en_counts in ai_quickstart
    assert f"声明 {cap_count} 项原生能力探针" in ai_quickstart_zh
    assert zh_counts in ai_quickstart_zh
    assert f"{cap_count} declared native capability probes" in claude
    assert en_counts in claude
    assert f"{cap_count} declared native capability probes" in security
    assert en_counts in security
    for cap in caps:
        assert cap in agents, f"Capability {cap!r} missing from AGENTS.md"

    # Never present the declared total (or older totals) as a uniform effective probe count
    scanned_docs = (
        ("README.md", readme),
        ("docs/i18n/README.zh-CN.md", readme_zh),
        ("docs/i18n/README.fr.md", readme_fr),
        ("chromium/fingerprint-coverage.md", cov_en),
        ("docs/i18n/fingerprint-coverage.zh-CN.md", cov_zh),
        ("chromium/UPSTREAM_SLA.md", sla),
        ("AGENTS.md", agents),
        ("docs/VERIFICATION.md", verification),
        ("docs/i18n/VERIFICATION.zh-CN.md", verification_zh),
        ("llms.txt", llms),
        ("docs/AI_QUICKSTART.md", ai_quickstart),
        ("docs/i18n/AI_QUICKSTART.zh-CN.md", ai_quickstart_zh),
        ("CLAUDE.md", claude),
        ("SECURITY.md", security),
    )
    for doc_name, text in scanned_docs:
        for stale in ("41/41", f"{cap_count}/{cap_count}"):
            assert stale not in text, f"{doc_name} still claims stale probe ratio {stale!r}"
    for doc_name, text in (("CLAUDE.md", claude), ("docs/AI_QUICKSTART.md", ai_quickstart)):
        assert "`v118`" not in text, f"{doc_name} still references stale v118 kernel"
        assert "`40/40` native" not in text, f"{doc_name} still claims generic 40/40 native probes"
        assert "`40/40` C++ capabilities" not in text, f"{doc_name} still claims generic 40/40 C++ capabilities"
    assert "`40/40` C++ capabilities" not in security, "SECURITY.md still claims generic 40/40 C++ capabilities"
    assert "`v118`" not in ai_quickstart_zh, "docs/i18n/AI_QUICKSTART.zh-CN.md still references stale v118 kernel"
    assert "`40/40` 原生防关联" not in ai_quickstart_zh, "docs/i18n/AI_QUICKSTART.zh-CN.md still claims generic 40/40 probes"

    # Coverage matrix must match the pinned upstream version and never regress to stale markers
    for doc_name, text in (
        ("chromium/fingerprint-coverage.md", cov_en),
        ("docs/i18n/fingerprint-coverage.zh-CN.md", cov_zh),
    ):
        assert pinned_version in text, f"{doc_name} missing pinned Chromium version {pinned_version}"
        for stale in ("v121", "38/38"):
            assert stale not in text, f"{doc_name} still contains stale matrix marker {stale!r}"
    assert "`v1.0.21` / `v120` kernel with `40` macOS" not in cov_en
    assert "`v1.0.21` / `v120` 内核实装 `40` 项" not in cov_zh

    # AGENTS support table must follow the pinned version and per-platform probe counts, never old rows
    support_row = next(
        (ln for ln in agents.splitlines() if ln.startswith(f"| Chromium `{pinned_version}` 内核 |")),
        None,
    )
    assert support_row is not None, f"AGENTS.md missing Chromium `{pinned_version}` support row"
    cells = [cell.strip() for cell in support_row.strip("|").split("|")]
    assert len(cells) >= 4, "AGENTS.md Chromium support row must have macOS, Linux, and Windows columns"
    assert mac_ratio in cells[1], f"AGENTS.md macOS support cell missing {mac_ratio}"
    assert linux_ratio in cells[2], f"AGENTS.md Linux support cell missing {linux_ratio}"
    assert win_ratio in cells[3], f"AGENTS.md Windows support cell missing {win_ratio}"
    for stale in ("v1.0.19", "v1.0.20", "v1.0.8", "159.0.8154.59", "v118", "37/37", "39/39"):
        assert stale not in support_row, f"Stale support-row marker {stale!r} found in AGENTS.md"

    # Chromium developer guides must reference the pinned baseline, not the previous patch
    for doc_name, text in (
        ("chromium/README.md", chromium_readme),
        ("docs/i18n/chromium-README.zh-CN.md", chromium_readme_zh),
    ):
        assert pinned_version in text, f"{doc_name} missing pinned Chromium baseline {pinned_version}"
        assert "159.0.8154.59" not in text, f"{doc_name} still references previous-patch baseline"

    # Patch file count & diff line stats match actual chromium/patches/*.patch
    ins_fmt = f"+{ins:,}"
    for doc_name, text in (
        ("chromium/UPSTREAM_SLA.md", sla),
        ("chromium/fingerprint-coverage.md", cov_en),
        ("docs/i18n/fingerprint-coverage.zh-CN.md", cov_zh),
        ("AGENTS.md", agents),
    ):
        assert str(file_count) in text, f"{doc_name} missing current patched file count {file_count}"
        assert ins_fmt in text, f"{doc_name} missing current diff insertions {ins_fmt}"
        assert f"{total_lines:,}" in text, f"{doc_name} missing current total patch lines {total_lines:,}"

    # 0010 line/file counts match across coverage & chromium README
    assert f"{p0010_lines} lines, {p0010_files} files" in cov_en
    assert f"{p0010_lines} 行，{p0010_files} 个文件" in cov_zh
    assert f"{p0010_lines} lines, {p0010_files} files" in chromium_readme

    # Legacy patch ranges & stale counts must never creep back in
    for stale in ("0001..0031", "0001..0022", "0031-geolocation", "0040-windows-support"):
        assert stale not in agents, f"Stale patch reference {stale!r} found in AGENTS.md"
    assert "5,786" not in sla and "93 Chromium files" not in sla


def test_windows_launcher_metadata_matches_pinned_chromium():
    pinned_version = _pinned_chromium_version()
    rc = (ROOT / "release" / "windows" / "launcher.rc").read_text(encoding="utf-8")
    numeric = pinned_version.replace(".", ",")
    assert f"FILEVERSION {numeric}" in rc
    assert f"PRODUCTVERSION {numeric}" in rc
    assert f'VALUE "FileVersion", "{pinned_version}"' in rc
    assert f'VALUE "ProductVersion", "{pinned_version}"' in rc


def test_mcp_tool_router_version_and_catalog_parity():
    mcp_count = _mcp_tool_count()
    router_count = _router_count()

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_zh = (ROOT / "docs" / "i18n" / "README.zh-CN.md").read_text(encoding="utf-8")
    api_doc = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")

    assert f"({mcp_count})" in readme
    assert f"{mcp_count} 个内置 MCP 工具" in readme_zh
    assert f"{mcp_count} tools exposed:" in api_doc

    assert f"{router_count} Modular APIRouters" in readme
    assert f"{router_count} modular FastAPI domain APIRouters" in readme
    assert f"{router_count} 个模块化 APIRouter" in readme_zh
    assert f"{router_count} 个模块化业务域 FastAPI APIRouter" in readme_zh

    # Package versions match across Python & JS
    init_py = (ROOT / "moltskin" / "__init__.py").read_text(encoding="utf-8")
    m_ver = re.search(r'__version__\s*=\s*"([^"]+)"', init_py)
    assert m_ver is not None
    py_ver = m_ver.group(1)
    pyproject_ver = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    js_ver = json.loads((ROOT / "packages" / "js" / "package.json").read_text(encoding="utf-8"))["version"]
    assert py_ver == pyproject_ver == js_ver

    # All three kernels_catalog.json copies stay byte-identical
    cat_main = (ROOT / "chromium" / "kernels_catalog.json").read_text(encoding="utf-8")
    cat_pkg = (ROOT / "moltskin" / "_chromium" / "kernels_catalog.json").read_text(encoding="utf-8")
    cat_js = (ROOT / "packages" / "js" / "kernels_catalog.json").read_text(encoding="utf-8")
    assert cat_main == cat_pkg == cat_js


def test_architecture_module_links():
    architecture = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    paths = re.findall(r"`((?:moltskin|web|scripts)/[A-Za-z0-9_./-]+)`", architecture)
    assert {"moltskin/services/core/extensions_loader.py", "moltskin/services/core/web_templates.py", "web/js/workspaces.js"} <= set(paths)
    assert not [path for path in paths if not (ROOT / path).exists()]


def test_ai_quickstart_routing_links_and_heredoc_syntax():
    required_files = (
        ROOT / "llms.txt",
        ROOT / "CLAUDE.md",
        ROOT / "AGENTS.md",
        ROOT / "README.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "docs" / "AI_QUICKSTART.md",
        ROOT / "docs" / "i18n" / "AI_QUICKSTART.zh-CN.md",
        ROOT / "docs" / "i18n" / "CONTRIBUTING.zh-CN.md",
        ROOT / "docs" / "i18n" / "README.fr.md",
        ROOT / "docs" / "i18n" / "README.zh-CN.md",
        ROOT / "docs" / "cli-reference.md",
        ROOT / "docs" / "i18n" / "cli-reference.zh-CN.md",
    )
    for f in required_files:
        assert f.is_file(), f"Missing AI onboarding doc: {f}"

    # 1. Verify every relative markdown link resolves to an existing file
    md_link_re = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
    for doc in required_files:
        content = doc.read_text(encoding="utf-8")
        for target in md_link_re.findall(content):
            t = target.strip()
            if not t or t.startswith(("http://", "https://", "mailto:")):
                continue
            resolved = (doc.parent / t).resolve()
            assert resolved.exists(), f"Broken relative link {t!r} in {doc.relative_to(ROOT)} -> {resolved}"

    # 2. Verify every `moltskin-browser run ... <<'EOF' ... EOF` block compiles cleanly as Python
    heredoc_re = re.compile(r"moltskin-browser\s+run[^\n]*<<'EOF'\n(.*?)\nEOF", re.DOTALL)
    for play in (ROOT / "docs" / "AI_QUICKSTART.md", ROOT / "docs" / "i18n" / "AI_QUICKSTART.zh-CN.md"):
        txt = play.read_text(encoding="utf-8")
        blocks = heredoc_re.findall(txt)
        assert len(blocks) >= 3, f"Expected >= 3 executable heredoc blocks in {play}"
        for idx, code in enumerate(blocks, start=1):
            compile(code, f"{play.name}#heredoc-{idx}", "exec")

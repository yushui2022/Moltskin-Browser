"""Agent skill & MCP configuration installer and live skill guide renderer."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import stat
import sys
from typing import Any

from . import _facade_attr
from .mcp_formats import (
    inspect_mcp_config as _inspect_mcp_config,
    remove_mcp_config_entry as _remove_mcp_config_entry,
    write_mcp_config_entry as _write_mcp_config_entry,
)
from .schema import ROOT, SKILL_SOURCE_DIR, _PACKAGED_SKILL_DIR

# ---- Skill & MCP installer --------------------------------------------------

AGENT_META: tuple[dict[str, Any], ...] = (
    {
        "id": "claude",
        "name": "Claude Code",
        "home_dir": ".claude",
        "alt_home_dirs": (".claude.json",),
        "cli_bins": ("claude",),
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "codex",
        "name": "Codex CLI",
        "home_dir": ".codex",
        "cli_bins": ("codex",),
        "skill_supported": True,
        "mcp_format": "toml",
        "featured": True,
    },
    {
        "id": "antigravity",
        "name": "Antigravity",
        "home_dir": ".gemini/antigravity",
        "alt_home_dirs": (".gemini/config",),
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "dsh",
        "name": "DeepSeek Harness (dsh)",
        "home_dir": ".dsh",
        "cli_bins": ("dsh",),
        "skill_supported": True,
        "mcp_format": "cordis_yaml",
        "featured": True,
    },
    {
        "id": "pi",
        "name": "Pi (pi-coding-agent)",
        "home_dir": ".pi/agent",
        "alt_home_dirs": (".pi",),
        "cli_bins": ("pi",),
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "omp",
        "name": "Oh My Pi (omp)",
        "home_dir": ".omp/agent",
        "alt_home_dirs": (".omp",),
        "cli_bins": ("omp",),
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        "home_dir": ".config/opencode",
        "cli_bins": ("opencode",),
        "skill_supported": True,
        "mcp_format": "opencode_json",
        "featured": True,
    },
    {
        "id": "gemini",
        "name": "Gemini CLI",
        "home_dir": ".gemini/settings.json",
        "alt_home_dirs": (".gemini/skills", ".gemini/oauth_creds.json", ".gemini/google_accounts.json"),
        "cli_bins": ("gemini",),
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "home_dir": ".cursor",
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "windsurf",
        "name": "Windsurf",
        "home_dir": ".codeium/windsurf",
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "amp",
        "name": "Amp (Sourcegraph)",
        "home_dir": ".config/amp",
        "cli_bins": ("amp",),
        "skill_supported": True,
        "mcp_format": "amp_json",
    },
    {
        "id": "copilot",
        "name": "GitHub Copilot CLI",
        "home_dir": ".copilot",
        "cli_bins": ("copilot",),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "cline",
        "name": "Cline",
        "home_dir": ".cline",
        "cli_bins": ("cline",),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "roo",
        "name": "Roo Code",
        "home_dir": ".roo",
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "kilo",
        "name": "Kilo Code",
        "home_dir": ".config/kilo",
        "alt_home_dirs": (".kilocode",),
        "cli_bins": ("kilo",),
        "skill_supported": True,
        "mcp_format": "kilo_json",
    },
    {
        "id": "kiro",
        "name": "Kiro",
        "home_dir": ".kiro",
        "cli_bins": ("kiro", "kiro-cli"),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "droid",
        "name": "Factory Droid",
        "home_dir": ".factory",
        "cli_bins": ("droid",),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "kimi",
        "name": "Kimi Code CLI",
        "home_dir": ".kimi",
        "alt_home_dirs": (".kimi-code",),
        "cli_bins": ("kimi",),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "goose",
        "name": "Goose",
        "home_dir": ".config/goose",
        "cli_bins": ("goose",),
        "skill_supported": True,
        "mcp_format": "goose_yaml",
    },
    {
        "id": "claude-desktop",
        "name": "Claude Desktop",
        "home_dir": "",
        "skill_supported": False,
        "mcp_format": "json",
    },
    {
        "id": "openclaw",
        "name": "OpenClaw",
        "home_dir": ".openclaw",
        "cli_bins": ("openclaw",),
        "skill_supported": True,
        "mcp_format": "nested_mcp_json",
        "featured": True,
    },
    {
        "id": "workbuddy",
        "name": "WorkBuddy",
        "home_dir": ".workbuddy",
        "alt_home_dirs": (".workbuddy-ai",),
        "cli_bins": ("workbuddy",),
        "skill_supported": True,
        "mcp_format": "json",
        "featured": True,
    },
    {
        "id": "codebuddy",
        "name": "CodeBuddy CLI",
        "home_dir": ".codebuddy",
        "cli_bins": ("codebuddy",),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "grok",
        "name": "Grok Build",
        "home_dir": ".grok",
        "cli_bins": ("grok", "grok-build"),
        "skill_supported": True,
        "mcp_format": "toml",
    },
    {
        "id": "hermes",
        "name": "Hermes",
        "home_dir": ".hermes",
        "cli_bins": ("hermes",),
        "skill_supported": True,
        "mcp_format": "hermes_yaml",
    },
    {
        "id": "minimax",
        "name": "MiniMax Code",
        "home_dir": ".minimax",
        "cli_bins": ("mcode", "minimax-code"),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "zcode",
        "name": "ZCode",
        "home_dir": ".zcode",
        "cli_bins": ("zcode",),
        "skill_supported": True,
        "mcp_format": "nested_mcp_json",
    },
    {
        "id": "qoder",
        "name": "Qoder CLI",
        "home_dir": ".qoder",
        "cli_bins": ("qodercli", "qoder"),
        "skill_supported": True,
        "mcp_format": "json",
    },
    {
        "id": "cc-switch",
        "name": "CC Switch",
        "home_dir": ".cc-switch",
        "skill_supported": True,
        "mcp_format": "",
        "mcp_copy_supported": True,
    },
    {
        "id": "cherry-studio",
        "name": "Cherry Studio",
        "home_dir": "",
        "skill_supported": False,
        "mcp_format": "",
        "mcp_copy_supported": True,
    },
    {
        "id": "agents",
        "name": "Agent Skills 通用目录",
        "home_dir": ".agents",
        "skill_supported": True,
        "is_universal": True,
        "mcp_format": "",
        "featured": True,
    },
)

AGENT_TARGET_ALIASES: dict[str, str] = {
    "claude-code": "claude",
    "claude_code": "claude",
    "claudecode": "claude",
    "codex-cli": "codex",
    "codex_cli": "codex",
    "agy": "antigravity",
    "dsh-harness": "dsh",
    "dsh_harness": "dsh",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "deepseek_harness": "dsh",
    "pi-agent": "pi",
    "pi_agent": "pi",
    "pi-coding-agent": "pi",
    "pi_coding_agent": "pi",
    "pi-mono": "pi",
    "oh-my-pi": "omp",
    "oh_my_pi": "omp",
    "ohmypi": "omp",
    "open-code": "opencode",
    "open_code": "opencode",
    "gemini-cli": "gemini",
    "gemini_cli": "gemini",
    "ampcode": "amp",
    "sourcegraph-amp": "amp",
    "github-copilot": "copilot",
    "copilot-cli": "copilot",
    "copilot_cli": "copilot",
    "roo-code": "roo",
    "roo_code": "roo",
    "roo-cline": "roo",
    "kilo-code": "kilo",
    "kilo_code": "kilo",
    "kilocode": "kilo",
    "kiro-cli": "kiro",
    "amazon-kiro": "kiro",
    "factory": "droid",
    "factory-droid": "droid",
    "factory_droid": "droid",
    "kimi-cli": "kimi",
    "kimi-code": "kimi",
    "kimi_code": "kimi",
    "goose-cli": "goose",
    "block-goose": "goose",
    "claude_desktop": "claude-desktop",
    "claudedesktop": "claude-desktop",
    "work-buddy": "workbuddy",
    "work_buddy": "workbuddy",
    "code-buddy": "codebuddy",
    "code_buddy": "codebuddy",
    "codebuddy-cli": "codebuddy",
    "codebuddy_cli": "codebuddy",
    "codebuddy-code": "codebuddy",
    "grok-build": "grok",
    "grok_build": "grok",
    "grok-cli": "grok",
    "hermes-agent": "hermes",
    "hermes_agent": "hermes",
    "minimax-code": "minimax",
    "minimax_code": "minimax",
    "mcode": "minimax",
    "z-code": "zcode",
    "z_code": "zcode",
    "qoder-cli": "qoder",
    "qoder_cli": "qoder",
    "qodercli": "qoder",
    "ccswitch": "cc-switch",
    "cc_switch": "cc-switch",
    "cherrystudio": "cherry-studio",
    "cherry_studio": "cherry-studio",
    "cherry": "cherry-studio",
    "universal": "agents",
    "agent-skills": "agents",
    "agent_skills": "agents",
}


def normalize_agent_targets(targets: list[str] | None) -> list[str] | None:
    """Normalize and deduplicate agent target IDs, expanding friendly aliases."""
    if targets is None:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        key = str(raw or "").strip().lower()
        if not key:
            continue
        canonical = AGENT_TARGET_ALIASES.get(key, key)
        if canonical not in seen:
            seen.add(canonical)
            out.append(canonical)
    return out


def _resolve_skill_source_dir() -> Path:
    src = _facade_attr("SKILL_SOURCE_DIR", SKILL_SOURCE_DIR)
    if (src / "SKILL.md").is_file():
        return src
    if (_PACKAGED_SKILL_DIR / "SKILL.md").is_file():
        return _PACKAGED_SKILL_DIR
    return _facade_attr("SKILL_SOURCE_DIR", SKILL_SOURCE_DIR)


def _dsh_home_dir(home: Path | None = None) -> Path:
    if home is None:
        env_home = os.environ.get("DSH_HOME", "").strip()
        if env_home:
            return Path(env_home).expanduser()
        return Path.home() / ".dsh"
    return home / ".dsh"


def _pi_agent_dir(home: Path | None = None) -> Path:
    if home is None:
        env_dir = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
        if env_dir:
            return Path(env_dir).expanduser()
        return Path.home() / ".pi" / "agent"
    return home / ".pi" / "agent"


def _omp_agent_dir(home: Path | None = None) -> Path:
    if home is None:
        env_dir = os.environ.get("OMP_AGENT_DIR", "").strip()
        if env_dir:
            return Path(env_dir).expanduser()
        return Path.home() / ".omp" / "agent"
    return home / ".omp" / "agent"


def _vscode_global_storage_root(h: Path, *, use_env: bool = False) -> Path:
    if sys.platform == "darwin":
        return h / "Library" / "Application Support" / "Code" / "User" / "globalStorage"
    if sys.platform == "win32":
        appdata = Path(os.environ["APPDATA"]) if (use_env and os.environ.get("APPDATA")) else (h / "AppData" / "Roaming")
        return appdata / "Code" / "User" / "globalStorage"
    return h / ".config" / "Code" / "User" / "globalStorage"


def _opencode_mcp_config_path(h: Path) -> Path:
    base = h / ".config" / "opencode"
    if (base / "opencode.json").is_file():
        return base / "opencode.json"
    if (base / "opencode.jsonc").is_file():
        return base / "opencode.jsonc"
    return base / "opencode.json"


def _amp_mcp_config_path(h: Path) -> Path:
    base = h / ".config" / "amp"
    if (base / "settings.json").is_file():
        return base / "settings.json"
    if (base / "settings.jsonc").is_file():
        return base / "settings.jsonc"
    return base / "settings.json"


def _kilo_mcp_config_path(h: Path) -> Path:
    base = h / ".config" / "kilo"
    if (base / "kilo.json").is_file():
        return base / "kilo.json"
    return base / "kilo.jsonc"


def _cline_vscode_storage_dir(h: Path, *, use_env: bool = False) -> Path:
    return _vscode_global_storage_root(h, use_env=use_env) / "saoudrizwan.claude-dev"


def _cline_mcp_config_path(h: Path, *, use_env: bool = False) -> Path:
    cli_path = h / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
    if cli_path.is_file():
        return cli_path
    vs_dir = _cline_vscode_storage_dir(h, use_env=use_env)
    if vs_dir.exists():
        return vs_dir / "settings" / "cline_mcp_settings.json"
    return cli_path


def _roo_vscode_storage_dir(h: Path, *, use_env: bool = False) -> Path:
    return _vscode_global_storage_root(h, use_env=use_env) / "rooveterinaryinc.roo-cline"


def _roo_mcp_config_path(h: Path, *, use_env: bool = False) -> Path:
    vs_dir = _roo_vscode_storage_dir(h, use_env=use_env)
    if vs_dir.exists():
        return vs_dir / "settings" / "mcp_settings.json"
    roo_json = h / ".roo" / "mcp.json"
    if roo_json.is_file():
        return roo_json
    return vs_dir / "settings" / "mcp_settings.json"


def _kimi_home_dir(h: Path) -> Path:
    if (h / ".kimi-code").exists() and not (h / ".kimi").exists():
        return h / ".kimi-code"
    return h / ".kimi"


def _kimi_mcp_config_path(h: Path) -> Path:
    kc = h / ".kimi-code" / "mcp.json"
    km = h / ".kimi" / "mcp.json"
    if kc.is_file():
        return kc
    if km.is_file():
        return km
    if (h / ".kimi-code").exists():
        return kc
    return km


def _claude_desktop_dir(h: Path, *, use_env: bool = False) -> Path:
    if sys.platform == "darwin":
        return h / "Library" / "Application Support" / "Claude"
    if sys.platform == "win32":
        appdata = Path(os.environ["APPDATA"]) if (use_env and os.environ.get("APPDATA")) else (h / "AppData" / "Roaming")
        return appdata / "Claude"
    return h / ".config" / "Claude"


def _desktop_app_data_dir(h: Path, folder: str, *, use_env: bool = False) -> Path:
    if sys.platform == "darwin":
        return h / "Library" / "Application Support" / folder
    if sys.platform == "win32":
        appdata = Path(os.environ["APPDATA"]) if (use_env and os.environ.get("APPDATA")) else (h / "AppData" / "Roaming")
        return appdata / folder
    return h / ".config" / folder


def _workbuddy_home_dir(home: Path | None = None) -> Path:
    h = home or Path.home()
    if (h / ".workbuddy-ai").exists() and not (h / ".workbuddy").exists():
        return h / ".workbuddy-ai"
    return h / ".workbuddy"


def _workbuddy_mcp_config_path(home: Path | None = None) -> Path:
    base = _workbuddy_home_dir(home)
    if (base / ".mcp.json").is_file():
        return base / ".mcp.json"
    if (base / "mcp.json").is_file():
        return base / "mcp.json"
    return base / ".mcp.json"


def _codebuddy_home_dir(home: Path | None = None) -> Path:
    if home is None:
        env_dir = os.environ.get("CODEBUDDY_CONFIG_DIR", "").strip()
        if env_dir:
            return Path(env_dir).expanduser()
        return Path.home() / ".codebuddy"
    return home / ".codebuddy"


def _codebuddy_mcp_config_path(home: Path | None = None) -> Path:
    base = _codebuddy_home_dir(home)
    if (base / ".mcp.json").is_file():
        return base / ".mcp.json"
    if (base / "mcp.json").is_file():
        return base / "mcp.json"
    return base / ".mcp.json"


def _grok_home_dir(home: Path | None = None) -> Path:
    if home is None:
        env_home = os.environ.get("GROK_HOME", "").strip()
        if env_home:
            return Path(env_home).expanduser()
        return Path.home() / ".grok"
    return home / ".grok"


def _hermes_home_dir(home: Path | None = None) -> Path:
    if home is None:
        env_home = os.environ.get("HERMES_HOME", "").strip()
        if env_home:
            return Path(env_home).expanduser()
        return Path.home() / ".hermes"
    return home / ".hermes"


def _minimax_home_dir(home: Path | None = None) -> Path:
    if home is None:
        for var in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
            env_dir = os.environ.get(var, "").strip()
            if env_dir:
                return Path(env_dir).expanduser()
        return Path.home() / ".minimax"
    return home / ".minimax"


def default_skill_targets(home: Path | None = None) -> dict[str, Path]:
    h = home or Path.home()
    dsh_home = _dsh_home_dir(home)
    pi_dir = _pi_agent_dir(home)
    omp_dir = _omp_agent_dir(home)
    return {
        "claude": h / ".claude" / "skills" / "moltskin-browser",
        "codex": h / ".codex" / "skills" / "moltskin-browser",
        "antigravity": h / ".gemini" / "config" / "skills" / "moltskin-browser",
        "dsh": dsh_home / "skills" / "moltskin-browser",
        "pi": pi_dir / "skills" / "moltskin-browser",
        "omp": omp_dir / "skills" / "moltskin-browser",
        "opencode": h / ".config" / "opencode" / "skills" / "moltskin-browser",
        "gemini": h / ".gemini" / "skills" / "moltskin-browser",
        "cursor": h / ".cursor" / "skills" / "moltskin-browser",
        "windsurf": h / ".codeium" / "windsurf" / "skills" / "moltskin-browser",
        "amp": h / ".config" / "agents" / "skills" / "moltskin-browser",
        "copilot": h / ".copilot" / "skills" / "moltskin-browser",
        "cline": h / ".cline" / "skills" / "moltskin-browser",
        "roo": h / ".roo" / "skills" / "moltskin-browser",
        "kilo": h / ".config" / "kilo" / "skills" / "moltskin-browser",
        "kiro": h / ".kiro" / "skills" / "moltskin-browser",
        "droid": h / ".factory" / "skills" / "moltskin-browser",
        "kimi": _kimi_home_dir(h) / "skills" / "moltskin-browser",
        "goose": h / ".config" / "goose" / "skills" / "moltskin-browser",
        "openclaw": h / ".openclaw" / "skills" / "moltskin-browser",
        "workbuddy": _workbuddy_home_dir(home) / "skills" / "moltskin-browser",
        "codebuddy": _codebuddy_home_dir(home) / "skills" / "moltskin-browser",
        "grok": _grok_home_dir(home) / "skills" / "moltskin-browser",
        "hermes": _hermes_home_dir(home) / "skills" / "moltskin-browser",
        "minimax": _minimax_home_dir(home) / "skills" / "moltskin-browser",
        "zcode": h / ".zcode" / "skills" / "moltskin-browser",
        "qoder": h / ".qoder" / "skills" / "moltskin-browser",
        "cc-switch": h / ".cc-switch" / "skills" / "moltskin-browser",
        "agents": h / ".agents" / "skills" / "moltskin-browser",
    }


def _extra_skill_targets(home: Path | None = None) -> dict[str, list[Path]]:
    """Additional shared Agent Skills paths mirrored on install (~/.agents/skills)."""
    h = home or Path.home()
    shared = h / ".agents" / "skills" / "moltskin-browser"
    return {
        aid: [shared]
        for aid in (
            "codex", "dsh", "pi", "omp", "opencode", "amp", "copilot", "kilo", "kimi", "goose",
            "workbuddy", "codebuddy", "grok", "hermes", "minimax", "zcode", "qoder",
        )
    }


def default_mcp_config_paths(home: Path | None = None) -> dict[str, Path]:
    h = home or Path.home()
    use_env = home is None
    return {
        "claude": h / ".claude.json",
        "codex": h / ".codex" / "config.toml",
        "antigravity": h / ".gemini" / "antigravity" / "mcp_config.json",
        "dsh": _dsh_home_dir(home) / "cordis.patch.yml",
        "pi": _pi_agent_dir(home) / "mcp.json",
        "omp": _omp_agent_dir(home) / "mcp.json",
        "opencode": _opencode_mcp_config_path(h),
        "gemini": h / ".gemini" / "settings.json",
        "cursor": h / ".cursor" / "mcp.json",
        "windsurf": h / ".codeium" / "windsurf" / "mcp_config.json",
        "amp": _amp_mcp_config_path(h),
        "copilot": h / ".copilot" / "mcp-config.json",
        "cline": _cline_mcp_config_path(h, use_env=use_env),
        "roo": _roo_mcp_config_path(h, use_env=use_env),
        "kilo": _kilo_mcp_config_path(h),
        "kiro": h / ".kiro" / "settings" / "mcp.json",
        "droid": h / ".factory" / "mcp.json",
        "kimi": _kimi_mcp_config_path(h),
        "goose": h / ".config" / "goose" / "config.yaml",
        "claude-desktop": _claude_desktop_dir(h, use_env=use_env) / "claude_desktop_config.json",
        "openclaw": h / ".openclaw" / "openclaw.json",
        "workbuddy": _workbuddy_mcp_config_path(home),
        "codebuddy": _codebuddy_mcp_config_path(home),
        "grok": _grok_home_dir(home) / "config.toml",
        "hermes": _hermes_home_dir(home) / "config.yaml",
        "minimax": _minimax_home_dir(home) / "mcp.json",
        "zcode": h / ".zcode" / "cli" / "config.json",
        "qoder": h / ".qoder" / "settings.json",
    }


def _is_agent_detected(meta: dict[str, Any], h: Path, *, home_is_default: bool) -> bool:
    aid = meta["id"]
    if aid == "dsh":
        if _dsh_home_dir(None if home_is_default else h).exists():
            return True
    elif aid == "pi":
        if _pi_agent_dir(None if home_is_default else h).exists() or (h / ".pi").exists():
            return True
    elif aid == "omp":
        if _omp_agent_dir(None if home_is_default else h).exists() or (h / ".omp").exists():
            return True
    elif aid == "claude-desktop":
        return _claude_desktop_dir(h, use_env=home_is_default).exists()
    elif aid == "cherry-studio":
        return _desktop_app_data_dir(h, "CherryStudio", use_env=home_is_default).exists()
    elif aid == "workbuddy":
        if (
            _workbuddy_home_dir(None if home_is_default else h).exists()
            or _desktop_app_data_dir(h, "WorkBuddy", use_env=home_is_default).exists()
        ):
            return True
    elif aid == "codebuddy":
        if _codebuddy_home_dir(None if home_is_default else h).exists():
            return True
    elif aid == "grok":
        if _grok_home_dir(None if home_is_default else h).exists():
            return True
    elif aid == "hermes":
        if _hermes_home_dir(None if home_is_default else h).exists():
            return True
    elif aid == "minimax":
        if _minimax_home_dir(None if home_is_default else h).exists():
            return True
    elif aid == "cc-switch":
        if (
            (h / ".cc-switch").exists()
            or _desktop_app_data_dir(h, "cc-switch", use_env=home_is_default).exists()
        ):
            return True
    elif aid == "cline":
        if (h / ".cline").exists() or _cline_vscode_storage_dir(h, use_env=home_is_default).exists():
            return True
    elif aid == "roo":
        if (h / ".roo").exists() or _roo_vscode_storage_dir(h, use_env=home_is_default).exists():
            return True
    else:
        home_dir = str(meta.get("home_dir") or "")
        if home_dir and (h / home_dir).exists():
            return True
        if any((h / d).exists() for d in meta.get("alt_home_dirs", ())):
            return True
    if home_is_default:
        for cmd in meta.get("cli_bins", ()):
            if shutil.which(cmd):
                return True
    return False


def _skill_bin_path(home: Path) -> Path:
    name = "moltskin-browser.cmd" if sys.platform == "win32" else "moltskin-browser"
    return home / ".local" / "bin" / name


def _mcp_bin_path(home: Path) -> Path:
    name = "moltskin-mcp.cmd" if sys.platform == "win32" else "moltskin-mcp"
    return home / ".local" / "bin" / name


def _write_cli_wrapper(bin_path: Path, module_name: str) -> None:
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    py_exec = _facade_attr("_find_python_executable", _find_python_executable)()
    root_dir = _facade_attr("ROOT", ROOT)
    py_home = os.environ.get("PYTHONHOME", "")
    ld_lib = os.environ.get("LD_LIBRARY_PATH", "")
    if sys.platform == "win32":
        wrapper = (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            f'set "PYTHONPATH={root_dir};%PYTHONPATH%"\r\n'
            f'"{py_exec}" -m {module_name} %*\r\n'
        )
        bin_path.write_text(wrapper, encoding="utf-8", newline="")
    else:
        lines = ["#!/usr/bin/env bash", "set -euo pipefail", f'export PYTHONPATH="{root_dir}:${{PYTHONPATH:-}}"']
        if py_home:
            lines.append(f'export PYTHONHOME="{py_home}"')
        if ld_lib:
            lines.append(f'export LD_LIBRARY_PATH="{ld_lib}:${{LD_LIBRARY_PATH:-}}"')
        lines.append(f'exec "{py_exec}" -m {module_name} "$@"')
        bin_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _normalize_mcp_toolset(toolset: str | None, *, default: str = "safe") -> str:
    val = str(toolset or "").strip().lower()
    if val in ("safe", "core", "full"):
        return val
    return default


def _is_mcp_configured(agent_id: str, cfg_path: Path) -> bool:
    return bool(_inspect_mcp_config(agent_id, cfg_path)["installed"])


def _build_mcp_server_entry(
    home: Path,
    *,
    toolset: str = "safe",
    auto_start: bool = True,
    token: str | None = None,
) -> dict[str, Any]:
    mcp_bin = _mcp_bin_path(home)
    if not mcp_bin.exists():
        _write_cli_wrapper(mcp_bin, "moltskin.services.core.mcp_server")
    eff_toolset = _normalize_mcp_toolset(toolset, default="safe")
    args = ["--toolset", eff_toolset]
    if auto_start:
        args.append("--auto-start")
    entry: dict[str, Any] = {"command": str(mcp_bin), "args": args}
    clean_tok = str(token or "").strip()
    if clean_tok:
        entry["env"] = {"MOLTSKIN_TOKEN": clean_tok}
    return entry


def build_mcp_json_snippet(
    home: Path | None = None,
    *,
    toolset: str = "safe",
    auto_start: bool = True,
    token: str | None = None,
) -> dict[str, Any]:
    """Return a standard ``{"mcpServers": {"moltskin": ...}}`` payload for GUI JSON import (Cherry Studio / CC Switch)."""
    h = home or Path.home()
    entry = _facade_attr("_build_mcp_server_entry", _build_mcp_server_entry)(
        h, toolset=toolset, auto_start=auto_start, token=token
    )
    return {"mcpServers": {"moltskin": entry}}


def _mcp_command_preview(home: Path, *, toolset: str = "safe") -> str:
    mcp_bin = _mcp_bin_path(home)
    eff_toolset = _normalize_mcp_toolset(toolset, default="safe")
    if mcp_bin.exists():
        return f'claude mcp add moltskin -- "{mcp_bin}" --toolset {eff_toolset} --auto-start'
    py_exec = _facade_attr("_find_python_executable", _find_python_executable)()
    mcp_script = _facade_attr("ROOT", ROOT) / "moltskin" / "services" / "core" / "mcp_server.py"
    return f'claude mcp add moltskin -- "{py_exec}" "{mcp_script}" --toolset {eff_toolset} --auto-start'


def _mcp_commands_by_agent(home: Path, *, toolset: str = "safe") -> dict[str, str]:
    eff_toolset = _normalize_mcp_toolset(toolset, default="safe")
    return {
        "all": f"moltskin-browser install-skills --with-mcp --toolset {eff_toolset}",
        "claude": _mcp_command_preview(home, toolset=eff_toolset),
        "codex": f"moltskin-browser install-skills --targets codex --with-mcp --toolset {eff_toolset}",
        "dsh": f"moltskin-browser install-skills --targets dsh --with-mcp --toolset {eff_toolset}",
        "pi": f"moltskin-browser install-skills --targets pi --with-mcp --toolset {eff_toolset}",
        "omp": f"moltskin-browser install-skills --targets omp --with-mcp --toolset {eff_toolset}",
        "opencode": f"moltskin-browser install-skills --targets opencode --with-mcp --toolset {eff_toolset}",
        "gemini": f"moltskin-browser install-skills --targets gemini --with-mcp --toolset {eff_toolset}",
        "amp": f"moltskin-browser install-skills --targets amp --with-mcp --toolset {eff_toolset}",
        "copilot": f"moltskin-browser install-skills --targets copilot --with-mcp --toolset {eff_toolset}",
        "cline": f"moltskin-browser install-skills --targets cline --with-mcp --toolset {eff_toolset}",
        "roo": f"moltskin-browser install-skills --targets roo --with-mcp --toolset {eff_toolset}",
        "kilo": f"moltskin-browser install-skills --targets kilo --with-mcp --toolset {eff_toolset}",
        "kiro": f"moltskin-browser install-skills --targets kiro --with-mcp --toolset {eff_toolset}",
        "droid": f"moltskin-browser install-skills --targets droid --with-mcp --toolset {eff_toolset}",
        "kimi": f"moltskin-browser install-skills --targets kimi --with-mcp --toolset {eff_toolset}",
        "goose": f"moltskin-browser install-skills --targets goose --with-mcp --toolset {eff_toolset}",
        "claude-desktop": f"moltskin-browser install-mcp --targets claude-desktop --toolset {eff_toolset}",
        "openclaw": f"moltskin-browser install-skills --targets openclaw --with-mcp --toolset {eff_toolset}",
        "workbuddy": f"moltskin-browser install-skills --targets workbuddy --with-mcp --toolset {eff_toolset}",
        "codebuddy": f"moltskin-browser install-skills --targets codebuddy --with-mcp --toolset {eff_toolset}",
        "grok": f"moltskin-browser install-skills --targets grok --with-mcp --toolset {eff_toolset}",
        "hermes": f"moltskin-browser install-skills --targets hermes --with-mcp --toolset {eff_toolset}",
        "minimax": f"moltskin-browser install-skills --targets minimax --with-mcp --toolset {eff_toolset}",
        "zcode": f"moltskin-browser install-skills --targets zcode --with-mcp --toolset {eff_toolset}",
        "qoder": f"moltskin-browser install-skills --targets qoder --with-mcp --toolset {eff_toolset}",
    }


def detect_agent_skills(home: Path | None = None) -> dict[str, Any]:
    h = home or Path.home()
    home_is_default = home is None
    src_dir = _resolve_skill_source_dir()
    src_skill = src_dir / "SKILL.md"
    src_bytes = src_skill.read_bytes() if src_skill.is_file() else b""
    targets = default_skill_targets(home)
    extras = _extra_skill_targets(home)
    mcp_paths = _facade_attr("default_mcp_config_paths", default_mcp_config_paths)(home)
    bin_path = _skill_bin_path(h)
    mcp_bin = _mcp_bin_path(h)
    agents: list[dict[str, Any]] = []
    for meta in AGENT_META:
        aid = meta["id"]
        skill_supported = bool(meta.get("skill_supported", True))
        dest = targets.get(aid) if skill_supported else None
        extra_list = extras.get(aid, [])
        detected = _is_agent_detected(meta, h, home_is_default=home_is_default)
        symlink_broken = bool(dest is not None and dest.is_symlink() and not dest.exists())
        dest_skill = (dest / "SKILL.md") if dest is not None else None
        installed = bool(dest_skill is not None and dest_skill.is_file())
        outdated = False
        if installed and dest is not None and dest_skill is not None and src_bytes and not dest.is_symlink():
            try:
                outdated = dest_skill.read_bytes() != src_bytes
            except OSError:
                outdated = False
        mcp_cfg = mcp_paths.get(aid)
        mcp_format = str(meta.get("mcp_format") or "")
        mcp_supported = bool(mcp_format) and mcp_cfg is not None
        mcp_info = (
            _inspect_mcp_config(aid, mcp_cfg)
            if (mcp_supported and mcp_cfg is not None)
            else {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
        )
        agents.append(
            {
                "id": aid,
                "name": meta["name"],
                "detected": detected,
                "featured": bool(meta.get("featured", False)),
                "skill_supported": skill_supported,
                "is_universal": bool(meta.get("is_universal", False)),
                "installed": installed,
                "skill_outdated": outdated,
                "symlink_broken": symlink_broken,
                "skill_path": str(dest) if dest is not None else "",
                "extra_skill_paths": [str(p) for p in extra_list],
                "mcp_supported": mcp_supported,
                "mcp_copy_supported": bool(meta.get("mcp_copy_supported", False)),
                "mcp_format": mcp_format,
                "mcp_installed": bool(mcp_info["installed"]),
                "mcp_toolset": str(mcp_info["toolset"]),
                "mcp_scoped": bool(mcp_info["scoped"]),
                "mcp_token_prefix": str(mcp_info["token_prefix"]),
                "mcp_config_path": str(mcp_cfg) if mcp_cfg is not None else "",
            }
        )
    return {
        "skill_source": str(src_dir),
        "bin_path": str(bin_path),
        "bin_installed": bin_path.exists(),
        "bin_in_path": bool(shutil.which("moltskin-browser")),
        "mcp_bin_path": str(mcp_bin),
        "mcp_bin_installed": mcp_bin.exists(),
        "mcp_command": _mcp_command_preview(h),
        "mcp_commands": _mcp_commands_by_agent(h),
        "agents": agents,
    }


def _find_python_executable() -> str:
    root_dir = _facade_attr("ROOT", ROOT)
    for rel in ((".venv", "bin", "python"), (".venv", "Scripts", "python.exe")):
        venv_py = root_dir.joinpath(*rel)
        if venv_py.exists():
            return str(venv_py)
    return sys.executable


def _link_or_copy_skill(src_dir: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.exists():
        if dest.is_symlink():
            dest.unlink()
        elif dest.is_dir():
            shutil.copytree(src_dir, dest, dirs_exist_ok=True)
            return
        else:
            dest.unlink()
    if sys.platform == "win32":
        shutil.copytree(src_dir, dest, dirs_exist_ok=True)
    else:
        try:
            dest.symlink_to(src_dir)
        except OSError:
            shutil.copytree(src_dir, dest, dirs_exist_ok=True)


def _ensure_bin_dir_on_user_path(bin_dir: Path) -> bool:
    """Best-effort user-level PATH registration for ~/.local/bin (real installs only, zero sudo)."""
    bin_str = str(bin_dir)
    path_entries = [p.strip() for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip()]
    norm_target = os.path.normcase(os.path.normpath(bin_str))
    already_in_env = any(os.path.normcase(os.path.normpath(p)) == norm_target for p in path_entries)
    if not already_in_env:
        os.environ["PATH"] = f"{bin_str}{os.pathsep}{os.environ.get('PATH', '')}".rstrip(os.pathsep)

    if sys.platform == "win32":
        try:
            import ctypes
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
                try:
                    cur_val, val_type = winreg.QueryValueEx(key, "Path")
                except FileNotFoundError:
                    cur_val, val_type = "", winreg.REG_EXPAND_SZ
                parts = [p.strip() for p in str(cur_val or "").split(";") if p.strip()]
                has_entry = any(
                    os.path.normcase(os.path.normpath(os.path.expandvars(p))) == norm_target for p in parts
                )
                if not has_entry:
                    parts.append(bin_str)
                    winreg.SetValueEx(key, "Path", 0, val_type or winreg.REG_EXPAND_SZ, ";".join(parts))
                    try:
                        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1000, None)
                    except Exception:  # noqa: BLE001
                        pass
            return True
        except Exception:  # noqa: BLE001
            return already_in_env

    if already_in_env:
        return True

    export_line = 'export PATH="$HOME/.local/bin:$PATH"'
    user_home = Path.home()
    shell_name = Path(os.environ.get("SHELL", "")).name
    rc_candidates: list[Path] = []
    if sys.platform == "darwin" or shell_name == "zsh":
        rc_candidates.append(user_home / ".zshrc")
    if shell_name == "bash" or (user_home / ".bashrc").is_file():
        rc_candidates.append(user_home / ".bashrc")
    updated = False
    for rc in rc_candidates:
        try:
            existing = rc.read_text(encoding="utf-8") if rc.is_file() else ""
            if ".local/bin" not in existing:
                prefix = "\n" if existing and not existing.endswith("\n") else ""
                rc.write_text(f"{existing}{prefix}# Added by Moltskin Browser CLI\n{export_line}\n", encoding="utf-8")
            updated = True
        except OSError:
            continue
    return updated


def install_skills(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
    install_bin: bool = True,
) -> dict[str, Any]:
    src_dir = _resolve_skill_source_dir()
    if not (src_dir / "SKILL.md").exists():
        raise FileNotFoundError(f"Skill source not found: {src_dir / 'SKILL.md'}")

    all_targets = default_skill_targets(home)
    extras = _extra_skill_targets(home)
    h = home or Path.home()
    home_is_default = home is None
    meta_by_id = {m["id"]: m for m in AGENT_META}
    norm_targets = normalize_agent_targets(targets)
    if norm_targets is not None:
        selected = {k: all_targets[k] for k in norm_targets if k in all_targets}
    else:
        # Always install core defaults (claude, codex, antigravity) plus any detected local coding agent.
        selected = {
            k: v
            for k, v in all_targets.items()
            if k in ("claude", "codex", "antigravity")
            or _is_agent_detected(meta_by_id[k], h, home_is_default=home_is_default)
        }

    installed: dict[str, str] = {}
    for name, dest in selected.items():
        _link_or_copy_skill(src_dir, dest)
        installed[name] = str(dest)
        for extra_dest in extras.get(name, []):
            _link_or_copy_skill(src_dir, extra_dest)

    bin_path_str = ""
    mcp_bin_str = ""
    path_configured = False
    if install_bin:
        bin_path = _skill_bin_path(h)
        _write_cli_wrapper(bin_path, "moltskin.browser_cli")
        bin_path_str = str(bin_path)
        mcp_bin = _mcp_bin_path(h)
        _write_cli_wrapper(mcp_bin, "moltskin.services.core.mcp_server")
        mcp_bin_str = str(mcp_bin)
        if home is None:
            path_configured = _ensure_bin_dir_on_user_path(bin_path.parent)

    return {
        "skill_source": str(src_dir),
        "installed": installed,
        "bin": bin_path_str,
        "mcp_bin": mcp_bin_str,
        "path_configured": path_configured,
    }


def resolve_mcp_target_agents(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """Return the exact agent IDs that ``install_mcp_configs`` will configure."""
    h = home or Path.home()
    home_is_default = home is None
    mcp_paths = _facade_attr("default_mcp_config_paths", default_mcp_config_paths)(home)
    meta_by_id = {m["id"]: m for m in AGENT_META}
    norm_targets = normalize_agent_targets(targets)
    if norm_targets is not None:
        return [k for k in mcp_paths if k in norm_targets]
    return [
        k
        for k in mcp_paths
        if k in ("claude", "codex", "antigravity")
        or (k in meta_by_id and _is_agent_detected(meta_by_id[k], h, home_is_default=home_is_default))
    ]


def install_mcp_configs(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
    toolset: str = "safe",
    auto_start: bool = True,
    tokens_by_agent: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Safely register Moltskin MCP server into supported Coding Agent configs."""
    h = home or Path.home()
    mcp_paths = _facade_attr("default_mcp_config_paths", default_mcp_config_paths)(home)
    norm_targets = normalize_agent_targets(targets)
    selected_ids = _facade_attr("resolve_mcp_target_agents", resolve_mcp_target_agents)(
        targets=norm_targets, home=home
    )
    selected = {k: mcp_paths[k] for k in selected_ids if k in mcp_paths}
    eff_toolset = _normalize_mcp_toolset(toolset, default="safe")
    raw_tok_map = tokens_by_agent or {}
    tok_map: dict[str, str] = {}
    for k, v in raw_tok_map.items():
        if k == "*":
            tok_map["*"] = v
        else:
            canon = AGENT_TARGET_ALIASES.get(str(k).strip().lower(), str(k).strip().lower())
            tok_map[canon] = v

    base_entry = _facade_attr("_build_mcp_server_entry", _build_mcp_server_entry)(
        h, toolset=eff_toolset, auto_start=auto_start
    )
    configured: dict[str, str] = {}
    for aid, cfg_path in selected.items():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        agent_tok = str(tok_map.get(aid) or tok_map.get("*") or "").strip()
        agent_entry = _facade_attr("_build_mcp_server_entry", _build_mcp_server_entry)(
            h, toolset=eff_toolset, auto_start=auto_start, token=agent_tok or None
        )
        _write_mcp_config_entry(aid, cfg_path, agent_entry, agent_tok)
        if agent_tok and sys.platform != "win32":
            try:
                cfg_path.chmod(0o600)
            except OSError:
                pass
        configured[aid] = str(cfg_path)
    return {
        "configured": configured,
        "entry": base_entry,
        "toolset": eff_toolset,
        "scoped_agents": sorted(
            aid for aid in configured if str(tok_map.get(aid) or tok_map.get("*") or "").startswith("msk_")
        ),
    }


def _unlink_or_rmtree(dest: Path) -> bool:
    if dest.is_symlink():
        dest.unlink(missing_ok=True)
        return True
    if dest.is_dir():
        shutil.rmtree(dest, ignore_errors=True)
        return True
    return False


def uninstall_skills(
    *,
    targets: list[str] | None = None,
    home: Path | None = None,
    remove_mcp: bool = False,
) -> dict[str, Any]:
    all_targets = default_skill_targets(home)
    extras = _extra_skill_targets(home)
    mcp_paths = _facade_attr("default_mcp_config_paths", default_mcp_config_paths)(home)
    norm_targets = normalize_agent_targets(targets)
    all_known = list(dict.fromkeys([*all_targets.keys(), *mcp_paths.keys()]))
    names = [t for t in (norm_targets if norm_targets is not None else all_known) if t in all_targets or t in mcp_paths]
    name_set = set(names)
    removed: list[str] = []
    removed_mcp: list[str] = []

    # 1. Remove each target's primary skill directory first.
    for name in names:
        dest = all_targets.get(name)
        if dest is not None and _unlink_or_rmtree(dest):
            removed.append(str(dest))

    # 2. Remove mirrored shared skill paths (e.g. ~/.agents/skills) only when no
    #    remaining installed agent still relies on that mirror.
    extra_candidates: list[Path] = []
    for name in names:
        for extra_dest in extras.get(name, []):
            if extra_dest not in extra_candidates:
                extra_candidates.append(extra_dest)
    for extra_dest in extra_candidates:
        still_needed = any(
            other not in name_set
            and extra_dest in extras.get(other, [])
            and (all_targets[other] / "SKILL.md").is_file()
            for other in all_targets
        )
        if not still_needed and _unlink_or_rmtree(extra_dest):
            removed.append(str(extra_dest))

    # 3. Optionally strip MCP server config entries.
    if remove_mcp:
        for name in names:
            cfg_path = mcp_paths.get(name)
            if cfg_path is None or not cfg_path.is_file():
                continue
            try:
                if _remove_mcp_config_entry(name, cfg_path):
                    removed_mcp.append(str(cfg_path))
            except Exception:  # noqa: BLE001
                pass
    return {"removed": removed, "removed_mcp": removed_mcp}


def sync_installed_skills_on_startup(*, home: Path | None = None) -> dict[str, Any]:
    """Refresh already-installed skill links/copies and CLI wrappers after app upgrades.

    Strictly non-invasive: only repairs or updates agent skill directories that the
    user previously opted into (installed or broken-symlinked). Never touches unopted
    agent directories or any MCP config / token files.
    """
    src_dir = _resolve_skill_source_dir()
    src_skill = src_dir / "SKILL.md"
    if not src_skill.is_file():
        return {"refreshed": [], "bin_refreshed": False}
    src_bytes = src_skill.read_bytes()
    h = home or Path.home()
    all_targets = default_skill_targets(home)
    extras = _extra_skill_targets(home)
    refreshed: list[str] = []
    seen_refreshed: set[str] = set()
    for name, dest in all_targets.items():
        # Only consider an agent opted-in when its own primary skill path exists (or is a broken symlink),
        # so a shared mirror like ~/.agents/skills never auto-installs unopted agents.
        primary_present = dest.is_symlink() or (dest / "SKILL.md").is_file()
        if not primary_present:
            continue
        paths = [dest, *extras.get(name, [])]
        for p in paths:
            needs_refresh = (
                (p.is_symlink() and not p.exists())
                or (p.is_symlink() and p.resolve() != src_dir.resolve())
                or (not p.is_symlink() and (not (p / "SKILL.md").is_file() or (p / "SKILL.md").read_bytes() != src_bytes))
            )
            if needs_refresh:
                _link_or_copy_skill(src_dir, p)
                p_str = str(p)
                if p_str not in seen_refreshed:
                    seen_refreshed.add(p_str)
                    refreshed.append(p_str)

    bin_refreshed = False
    bin_path = _skill_bin_path(h)
    if bin_path.exists() or bin_path.is_symlink() or refreshed:
        _write_cli_wrapper(bin_path, "moltskin.browser_cli")
        bin_refreshed = True
    mcp_bin = _mcp_bin_path(h)
    if mcp_bin.exists() or mcp_bin.is_symlink():
        _write_cli_wrapper(mcp_bin, "moltskin.services.core.mcp_server")
    return {"refreshed": refreshed, "bin_refreshed": bin_refreshed}


def render_skill_guide() -> str:
    """Render the live version-matched Moltskin Browser guide for external AI agents."""
    from moltskin import __version__
    from moltskin._chromium import native as chromium_native

    src_dir = _resolve_skill_source_dir()
    src_skill = src_dir / "SKILL.md"
    raw = src_skill.read_text(encoding="utf-8") if src_skill.is_file() else "# Moltskin Browser (`moltskin-browser`)\n"
    if raw.startswith("---\n"):
        parts = raw.split("---\n", 2)
        body = parts[2].lstrip("\n") if len(parts) == 3 else raw
    else:
        body = raw

    installed_versions: list[str] = []
    default_ver = ""
    try:
        builds, def_ver, _ = chromium_native.build_catalog()
        installed_versions = sorted(builds.keys(), reverse=True)
        default_ver = str(def_ver or "")
    except Exception:  # noqa: BLE001
        pass

    kernels_line = ", ".join(installed_versions) if installed_versions else "(none detected — run `moltskin install`)"
    header = "\n".join(
        [
            f"[moltskin-browser:skill] Moltskin v{__version__}",
            f"Installed Chromium kernels: {kernels_line}" + (f" (default: {default_ver})" if default_ver else ""),
            f"CLI binary: {_skill_bin_path(Path.home())}",
            "",
        ]
    )
    return header + body.rstrip() + "\n\n[moltskin-browser:skill] end of guide\n"


def _cmd_skill(_args: argparse.Namespace) -> int:
    print(render_skill_guide(), end="")
    return 0

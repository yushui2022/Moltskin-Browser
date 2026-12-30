"""Per-agent MCP configuration format adapters:
- Standard JSON/JSONC (`mcpServers`: Claude Code, Antigravity, Gemini CLI, Cursor, Windsurf, Cline, Claude Desktop, Pi, OMP, Roo Code, Kiro, Kimi, WorkBuddy, CodeBuddy CLI, MiniMax Code, Qoder CLI)
- Standard JSON/JSONC with `type: "stdio"` (`mcpServers`: GitHub Copilot CLI, Factory Droid)
- Nested JSON/JSONC (`mcp.servers.moltskin`: OpenClaw, ZCode)
- Codex / Grok Build TOML (`[mcp_servers.moltskin]`)
- DeepSeek Harness Cordis YAML (`@deepseek-ai/dsh-mcp-client`)
- OpenCode JSON/JSONC (`mcp.servers.moltskin` with `type: "local"` command list)
- Amp JSON/JSONC (`amp.mcpServers.moltskin`)
- Kilo Code JSON/JSONC (`mcp.moltskin`)
- Goose YAML (`extensions.moltskin`)
- Hermes YAML (`mcp_servers.moltskin`)
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

_DSH_BEGIN_MARKER = "# BEGIN MOLTSKIN MCP (managed by Moltskin)"
_DSH_END_MARKER = "# END MOLTSKIN MCP"
_DSH_BLOCK_RE = re.compile(
    r"(?ms)^# BEGIN MOLTSKIN MCP[^\n]*\n.*?^# END MOLTSKIN MCP[^\n]*\n?"
)

_GOOSE_BEGIN_MARKER = "  # BEGIN MOLTSKIN MCP (managed by Moltskin)"
_GOOSE_END_MARKER = "  # END MOLTSKIN MCP"
_GOOSE_BLOCK_RE = re.compile(
    r"(?ms)^  # BEGIN MOLTSKIN MCP[^\n]*\n.*?^  # END MOLTSKIN MCP[^\n]*\n?"
)

_HERMES_BEGIN_MARKER = "  # BEGIN MOLTSKIN MCP (managed by Moltskin)"
_HERMES_END_MARKER = "  # END MOLTSKIN MCP"
_HERMES_BLOCK_RE = _GOOSE_BLOCK_RE

_STDIO_TYPED_JSON_AGENTS = frozenset({"copilot", "droid"})
_TOML_MCP_AGENTS = frozenset({"codex", "grok"})
_NESTED_MCP_SERVERS_JSON_AGENTS = frozenset({"openclaw", "zcode"})


def strip_jsonc_comments(raw: str) -> str:
    """Strip // and /* */ comments outside JSON string literals plus trailing commas."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    escaped = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            continue
        out.append(ch)
        i += 1
    no_comments = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", no_comments)


def loads_json_or_jsonc(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(strip_jsonc_comments(text))


def extract_toolset_from_args(args_list: list[Any]) -> str:
    toolset = "full"
    for i, item in enumerate(args_list):
        if item == "--toolset" and i + 1 < len(args_list):
            cand = str(args_list[i + 1]).strip().lower()
            if cand in ("safe", "core", "full"):
                toolset = cand
            break
    return toolset


def render_dsh_cordis_block(command: str, args: list[str], token: str = "") -> str:
    """Render an idempotent DeepSeek Harness Cordis YAML insert patch for moltskin-mcp."""
    args_yaml = ", ".join(json.dumps(a) for a in args)
    lines = [
        _DSH_BEGIN_MARKER,
        "- insert:",
        "    - id: mcp-moltskin",
        "      name: '@deepseek-ai/dsh-mcp-client'",
        "      config:",
        "        serverName: moltskin",
        "        transport: stdio",
        f"        command: {json.dumps(command)}",
        f"        args: [{args_yaml}]",
    ]
    if token:
        lines.append("        env:")
        lines.append(f"          MOLTSKIN_TOKEN: {json.dumps(token)}")
    lines.append(_DSH_END_MARKER)
    return "\n".join(lines) + "\n"


def upsert_dsh_cordis_patch(existing: str, block: str) -> str:
    """Insert or replace Moltskin's managed Cordis YAML patch while preserving all other patches/!!js tags."""
    if _DSH_BLOCK_RE.search(existing):
        updated = _DSH_BLOCK_RE.sub(lambda _m: block, existing, count=1)
        return updated if updated.endswith("\n") else updated + "\n"
    cleaned = existing.rstrip()
    if not cleaned:
        return block
    return cleaned + "\n\n" + block


def remove_dsh_cordis_patch(raw: str) -> str:
    if not _DSH_BLOCK_RE.search(raw):
        return raw
    updated = _DSH_BLOCK_RE.sub("", raw)
    stripped = updated.strip()
    return (stripped + "\n") if stripped else ""


def inspect_dsh_cordis_mcp(raw: str) -> dict[str, Any]:
    empty = {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
    m_block = _DSH_BLOCK_RE.search(raw)
    body = m_block.group(0) if m_block else ""
    if not body:
        has_client = bool(re.search(r"""name\s*:\s*['"]?@deepseek-ai/dsh-mcp-client['"]?""", raw))
        has_moltskin = bool(
            re.search(r"""(?:id\s*:\s*['"]?mcp-moltskin['"]?|serverName\s*:\s*['"]?moltskin['"]?)""", raw)
        )
        if not (has_client and has_moltskin):
            return empty
        body = raw
    m_ts = re.search(r"""['"]?--toolset['"]?\s*(?:,|\n\s*-\s*)\s*['"]?(safe|core|full)['"]?""", body)
    toolset = m_ts.group(1) if m_ts else "full"
    m_tok = re.search(r"""^\s*MOLTSKIN_TOKEN\s*:\s*['"]?([^\s'"#]+)['"]?""", body, re.MULTILINE)
    tok = m_tok.group(1).strip() if m_tok else ""
    scoped = tok.startswith("msk_")
    return {
        "installed": True,
        "toolset": toolset,
        "scoped": scoped,
        "token_prefix": tok[:12] if scoped else "",
    }


def render_goose_extension_block(command: str, args: list[str], token: str = "") -> str:
    """Render an indented Goose `extensions:` YAML entry for moltskin-mcp."""
    args_yaml = ", ".join(json.dumps(a) for a in args)
    lines = [
        _GOOSE_BEGIN_MARKER,
        "  moltskin:",
        "    name: moltskin",
        "    type: stdio",
        f"    cmd: {json.dumps(command)}",
        f"    args: [{args_yaml}]",
        "    enabled: true",
        "    timeout: 60",
    ]
    if token:
        lines.append("    envs:")
        lines.append(f"      MOLTSKIN_TOKEN: {json.dumps(token)}")
    lines.append(_GOOSE_END_MARKER)
    return "\n".join(lines) + "\n"


def upsert_goose_yaml_mcp(existing: str, block: str) -> str:
    """Insert or replace Moltskin under Goose's top-level `extensions:` mapping."""
    if _GOOSE_BLOCK_RE.search(existing):
        updated = _GOOSE_BLOCK_RE.sub(lambda _m: block, existing, count=1)
        return updated if updated.endswith("\n") else updated + "\n"
    m_empty = re.search(r"(?m)^extensions\s*:\s*\{\s*\}\s*(?:#.*)?$", existing)
    if m_empty:
        updated = existing[: m_empty.start()] + "extensions:\n" + block + existing[m_empty.end() :].lstrip("\n")
        return updated if updated.endswith("\n") else updated + "\n"
    m_ext = re.search(r"(?m)^extensions\s*:\s*(?:#.*)?\r?\n", existing)
    if m_ext:
        updated = existing[: m_ext.end()] + block + existing[m_ext.end() :]
        return updated if updated.endswith("\n") else updated + "\n"
    cleaned = existing.rstrip()
    if not cleaned:
        return "extensions:\n" + block
    return cleaned + "\n\nextensions:\n" + block


def remove_goose_yaml_mcp(raw: str) -> str:
    if not _GOOSE_BLOCK_RE.search(raw):
        return raw
    updated = _GOOSE_BLOCK_RE.sub("", raw)
    stripped = updated.strip()
    return (stripped + "\n") if stripped else ""


def inspect_goose_yaml_mcp(raw: str) -> dict[str, Any]:
    empty = {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
    m_block = _GOOSE_BLOCK_RE.search(raw)
    body = m_block.group(0) if m_block else ""
    if not body:
        m_ext = re.search(r"(?ms)^extensions\s*:\s*\n(.*?)(?=^\S|\Z)", raw)
        if not m_ext:
            return empty
        m_entry = re.search(r"(?ms)^  moltskin\s*:\s*\n(.*?)(?=^  \S|\Z)", m_ext.group(1))
        if not m_entry:
            return empty
        body = m_entry.group(0)
    m_ts = re.search(r"""['"]?--toolset['"]?\s*(?:,|\n\s*-\s*)\s*['"]?(safe|core|full)['"]?""", body)
    toolset = m_ts.group(1) if m_ts else "full"
    m_tok = re.search(r"""^\s*MOLTSKIN_TOKEN\s*:\s*['"]?([^\s'"#]+)['"]?""", body, re.MULTILINE)
    tok = m_tok.group(1).strip() if m_tok else ""
    scoped = tok.startswith("msk_")
    return {
        "installed": True,
        "toolset": toolset,
        "scoped": scoped,
        "token_prefix": tok[:12] if scoped else "",
    }


def render_hermes_mcp_block(command: str, args: list[str], token: str = "") -> str:
    """Render an indented Hermes `mcp_servers:` YAML entry for moltskin-mcp."""
    args_yaml = ", ".join(json.dumps(a) for a in args)
    lines = [
        _HERMES_BEGIN_MARKER,
        "  moltskin:",
        f"    command: {json.dumps(command)}",
        f"    args: [{args_yaml}]",
    ]
    if token:
        lines.append("    env:")
        lines.append(f"      MOLTSKIN_TOKEN: {json.dumps(token)}")
    lines.append(_HERMES_END_MARKER)
    return "\n".join(lines) + "\n"


def upsert_hermes_yaml_mcp(existing: str, block: str) -> str:
    """Insert or replace Moltskin under Hermes's top-level `mcp_servers:` mapping."""
    if _HERMES_BLOCK_RE.search(existing):
        updated = _HERMES_BLOCK_RE.sub(lambda _m: block, existing, count=1)
        return updated if updated.endswith("\n") else updated + "\n"
    m_empty = re.search(r"(?m)^mcp_servers\s*:\s*\{\s*\}\s*(?:#.*)?$", existing)
    if m_empty:
        updated = existing[: m_empty.start()] + "mcp_servers:\n" + block + existing[m_empty.end() :].lstrip("\n")
        return updated if updated.endswith("\n") else updated + "\n"
    m_sec = re.search(r"(?m)^mcp_servers\s*:\s*(?:#.*)?\r?\n", existing)
    if m_sec:
        updated = existing[: m_sec.end()] + block + existing[m_sec.end() :]
        return updated if updated.endswith("\n") else updated + "\n"
    cleaned = existing.rstrip()
    if not cleaned:
        return "mcp_servers:\n" + block
    return cleaned + "\n\nmcp_servers:\n" + block


def remove_hermes_yaml_mcp(raw: str) -> str:
    if not _HERMES_BLOCK_RE.search(raw):
        return raw
    updated = _HERMES_BLOCK_RE.sub("", raw)
    stripped = updated.strip()
    return (stripped + "\n") if stripped else ""


def inspect_hermes_yaml_mcp(raw: str) -> dict[str, Any]:
    empty = {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
    m_block = _HERMES_BLOCK_RE.search(raw)
    body = m_block.group(0) if m_block else ""
    if not body:
        m_sec = re.search(r"(?ms)^mcp_servers\s*:\s*\n(.*?)(?=^\S|\Z)", raw)
        if not m_sec:
            return empty
        m_entry = re.search(r"(?ms)^  moltskin\s*:\s*\n(.*?)(?=^  \S|\Z)", m_sec.group(1))
        if not m_entry:
            return empty
        body = m_entry.group(0)
    m_ts = re.search(r"""['"]?--toolset['"]?\s*(?:,|\n\s*-\s*)\s*['"]?(safe|core|full)['"]?""", body)
    toolset = m_ts.group(1) if m_ts else "full"
    m_tok = re.search(r"""^\s*MOLTSKIN_TOKEN\s*:\s*['"]?([^\s'"#]+)['"]?""", body, re.MULTILINE)
    tok = m_tok.group(1).strip() if m_tok else ""
    scoped = tok.startswith("msk_")
    return {
        "installed": True,
        "toolset": toolset,
        "scoped": scoped,
        "token_prefix": tok[:12] if scoped else "",
    }


def _inspect_standard_entry(entry: dict[str, Any]) -> dict[str, Any]:
    args_list = entry.get("args") if isinstance(entry.get("args"), list) else []
    toolset = extract_toolset_from_args(args_list)
    env_dict = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    tok = str(env_dict.get("MOLTSKIN_TOKEN") or "").strip()
    scoped = tok.startswith("msk_")
    return {
        "installed": True,
        "toolset": toolset,
        "scoped": scoped,
        "token_prefix": tok[:12] if scoped else "",
    }


def _inspect_command_list_entry(entry: dict[str, Any]) -> dict[str, Any]:
    cmd_list = entry.get("command") if isinstance(entry.get("command"), list) else []
    toolset = extract_toolset_from_args(cmd_list)
    env_dict = entry.get("environment") if isinstance(entry.get("environment"), dict) else {}
    if not env_dict and isinstance(entry.get("env"), dict):
        env_dict = entry["env"]
    tok = str(env_dict.get("MOLTSKIN_TOKEN") or "").strip()
    scoped = tok.startswith("msk_")
    return {
        "installed": True,
        "toolset": toolset,
        "scoped": scoped,
        "token_prefix": tok[:12] if scoped else "",
    }


def inspect_mcp_config(agent_id: str, cfg_path: Path) -> dict[str, Any]:
    empty = {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
    if not cfg_path.is_file():
        return empty
    try:
        raw = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return empty
    if agent_id in _TOML_MCP_AGENTS:
        m_sec = re.search(r"(?ms)^\[mcp_servers\.moltskin\]\s*\n(.*?)(?=^\[|\Z)", raw)
        if not m_sec:
            return empty
        body = m_sec.group(1)
        m_ts = re.search(r'"--toolset"\s*,\s*"(safe|core|full)"', body)
        toolset = m_ts.group(1) if m_ts else "full"
        m_env = re.search(r"(?ms)^\[mcp_servers\.moltskin\.env\]\s*\n(.*?)(?=^\[|\Z)", raw)
        tok = ""
        if m_env:
            m_tok = re.search(r'^\s*MOLTSKIN_TOKEN\s*=\s*"([^"]+)"', m_env.group(1), re.MULTILINE)
            if m_tok:
                tok = m_tok.group(1).strip()
        scoped = tok.startswith("msk_")
        return {
            "installed": True,
            "toolset": toolset,
            "scoped": scoped,
            "token_prefix": tok[:12] if scoped else "",
        }
    if agent_id == "dsh":
        return inspect_dsh_cordis_mcp(raw)
    if agent_id == "goose":
        return inspect_goose_yaml_mcp(raw)
    if agent_id == "hermes":
        return inspect_hermes_yaml_mcp(raw)
    try:
        data = loads_json_or_jsonc(raw)
    except ValueError:
        return empty
    if not isinstance(data, dict):
        return empty
    if agent_id in _NESTED_MCP_SERVERS_JSON_AGENTS:
        mcp_root = data.get("mcp")
        servers_map = mcp_root.get("servers") if isinstance(mcp_root, dict) else None
        entry = servers_map.get("moltskin") if isinstance(servers_map, dict) else None
        return _inspect_standard_entry(entry) if isinstance(entry, dict) else empty
    if agent_id == "opencode":
        mcp_root = data.get("mcp")
        if not isinstance(mcp_root, dict):
            return empty
        entry = None
        servers_map = mcp_root.get("servers")
        if isinstance(servers_map, dict) and isinstance(servers_map.get("moltskin"), dict):
            entry = servers_map["moltskin"]
        elif isinstance(mcp_root.get("moltskin"), dict):
            entry = mcp_root["moltskin"]
        return _inspect_command_list_entry(entry) if isinstance(entry, dict) else empty
    if agent_id == "kilo":
        mcp_root = data.get("mcp")
        entry = mcp_root.get("moltskin") if isinstance(mcp_root, dict) else None
        return _inspect_command_list_entry(entry) if isinstance(entry, dict) else empty
    if agent_id == "amp":
        servers = data.get("amp.mcpServers")
        entry = servers.get("moltskin") if isinstance(servers, dict) else None
        return _inspect_standard_entry(entry) if isinstance(entry, dict) else empty
    servers = data.get("mcpServers")
    entry = servers.get("moltskin") if isinstance(servers, dict) else None
    return _inspect_standard_entry(entry) if isinstance(entry, dict) else empty


def _load_json_dict(cfg_path: Path) -> dict[str, Any]:
    if not cfg_path.is_file():
        return {}
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = loads_json_or_jsonc(raw)
    return parsed if isinstance(parsed, dict) else {}


def write_mcp_config_entry(agent_id: str, cfg_path: Path, agent_entry: dict[str, Any], agent_tok: str) -> None:
    """Write or update Moltskin's MCP entry in the agent's native config format."""
    if agent_id in _TOML_MCP_AGENTS:
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        args_toml = ", ".join(json.dumps(a) for a in agent_entry["args"])
        block = (
            "[mcp_servers.moltskin]\n"
            f"command = {json.dumps(agent_entry['command'])}\n"
            f"args = [{args_toml}]\n"
        )
        if agent_tok:
            block += (
                "\n[mcp_servers.moltskin.env]\n"
                f"MOLTSKIN_TOKEN = {json.dumps(agent_tok)}\n"
            )
        cleaned = re.sub(r"(?ms)^\[mcp_servers\.moltskin\.env\]\s*\n.*?(?=^\[|\Z)", "", existing)
        section_re = re.compile(r"(?ms)^\[mcp_servers\.moltskin\]\s*\n.*?(?=^\[|\Z)")
        if section_re.search(cleaned):
            updated = section_re.sub(lambda _m: block + "\n", cleaned, count=1)
        else:
            updated = cleaned.rstrip() + ("\n\n" if cleaned.strip() else "") + block
        cfg_path.write_text(updated, encoding="utf-8")
        return

    if agent_id == "dsh":
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        block = render_dsh_cordis_block(
            str(agent_entry["command"]),
            list(agent_entry["args"]),
            token=agent_tok,
        )
        cfg_path.write_text(upsert_dsh_cordis_patch(existing, block), encoding="utf-8")
        return

    if agent_id == "goose":
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        block = render_goose_extension_block(
            str(agent_entry["command"]),
            list(agent_entry["args"]),
            token=agent_tok,
        )
        cfg_path.write_text(upsert_goose_yaml_mcp(existing, block), encoding="utf-8")
        return

    if agent_id == "hermes":
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        block = render_hermes_mcp_block(
            str(agent_entry["command"]),
            list(agent_entry["args"]),
            token=agent_tok,
        )
        cfg_path.write_text(upsert_hermes_yaml_mcp(existing, block), encoding="utf-8")
        return

    if agent_id in _NESTED_MCP_SERVERS_JSON_AGENTS:
        data = _load_json_dict(cfg_path)
        mcp_root = data.get("mcp")
        if not isinstance(mcp_root, dict):
            mcp_root = {}
            data["mcp"] = mcp_root
        servers = mcp_root.get("servers")
        if not isinstance(servers, dict):
            servers = {}
            mcp_root["servers"] = servers
        servers["moltskin"] = dict(agent_entry)
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return

    if agent_id == "opencode":
        data = _load_json_dict(cfg_path)
        if "$schema" not in data:
            data["$schema"] = "https://opencode.ai/config.json"
        mcp_root = data.get("mcp")
        if not isinstance(mcp_root, dict):
            mcp_root = {}
            data["mcp"] = mcp_root
        if "moltskin" in mcp_root and isinstance(mcp_root["moltskin"], dict):
            del mcp_root["moltskin"]
        servers = mcp_root.get("servers")
        if not isinstance(servers, dict):
            servers = {}
            mcp_root["servers"] = servers
        oc_entry: dict[str, Any] = {
            "type": "local",
            "command": [str(agent_entry["command"]), *[str(a) for a in agent_entry["args"]]],
        }
        if agent_tok:
            oc_entry["environment"] = {"MOLTSKIN_TOKEN": agent_tok}
        servers["moltskin"] = oc_entry
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return

    if agent_id == "kilo":
        data = _load_json_dict(cfg_path)
        mcp_root = data.get("mcp")
        if not isinstance(mcp_root, dict):
            mcp_root = {}
            data["mcp"] = mcp_root
        kilo_entry: dict[str, Any] = {
            "type": "local",
            "command": [str(agent_entry["command"]), *[str(a) for a in agent_entry["args"]]],
            "enabled": True,
        }
        if agent_tok:
            kilo_entry["environment"] = {"MOLTSKIN_TOKEN": agent_tok}
        mcp_root["moltskin"] = kilo_entry
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return

    if agent_id == "amp":
        data = _load_json_dict(cfg_path)
        if "$schema" not in data:
            data["$schema"] = "https://ampcode.com/cli-settings.schema.json"
        servers = data.get("amp.mcpServers")
        if not isinstance(servers, dict):
            servers = {}
            data["amp.mcpServers"] = servers
        servers["moltskin"] = dict(agent_entry)
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return

    data = _load_json_dict(cfg_path)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    entry_payload = dict(agent_entry)
    if agent_id in _STDIO_TYPED_JSON_AGENTS:
        entry_payload = {"type": "stdio", **entry_payload}
    servers["moltskin"] = entry_payload
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def remove_mcp_config_entry(agent_id: str, cfg_path: Path) -> bool:
    """Remove Moltskin's MCP entry from the agent's config file. Returns True if modified."""
    if not cfg_path.is_file():
        return False
    if agent_id in _TOML_MCP_AGENTS:
        raw = cfg_path.read_text(encoding="utf-8")
        updated = re.sub(r"(?ms)^\[mcp_servers\.moltskin\.env\]\s*\n.*?(?=^\[|\Z)", "", raw)
        updated = re.sub(r"(?ms)^\[mcp_servers\.moltskin\]\s*\n.*?(?=^\[|\Z)", "", updated)
        if updated != raw:
            cfg_path.write_text(updated.rstrip() + "\n", encoding="utf-8")
            return True
        return False
    if agent_id == "dsh":
        raw = cfg_path.read_text(encoding="utf-8")
        updated = remove_dsh_cordis_patch(raw)
        if updated != raw:
            cfg_path.write_text(updated, encoding="utf-8")
            return True
        return False
    if agent_id == "goose":
        raw = cfg_path.read_text(encoding="utf-8")
        updated = remove_goose_yaml_mcp(raw)
        if updated != raw:
            cfg_path.write_text(updated, encoding="utf-8")
            return True
        return False
    if agent_id == "hermes":
        raw = cfg_path.read_text(encoding="utf-8")
        updated = remove_hermes_yaml_mcp(raw)
        if updated != raw:
            cfg_path.write_text(updated, encoding="utf-8")
            return True
        return False
    if agent_id in _NESTED_MCP_SERVERS_JSON_AGENTS:
        data = loads_json_or_jsonc(cfg_path.read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and isinstance(data.get("mcp"), dict)
            and isinstance(data["mcp"].get("servers"), dict)
            and "moltskin" in data["mcp"]["servers"]
        ):
            del data["mcp"]["servers"]["moltskin"]
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return True
        return False
    if agent_id == "opencode":
        data = loads_json_or_jsonc(cfg_path.read_text(encoding="utf-8"))
        changed = False
        if isinstance(data, dict) and isinstance(data.get("mcp"), dict):
            mcp_root = data["mcp"]
            if isinstance(mcp_root.get("servers"), dict) and "moltskin" in mcp_root["servers"]:
                del mcp_root["servers"]["moltskin"]
                changed = True
            if "moltskin" in mcp_root:
                del mcp_root["moltskin"]
                changed = True
        if changed:
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return changed
    if agent_id == "kilo":
        data = loads_json_or_jsonc(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("mcp"), dict) and "moltskin" in data["mcp"]:
            del data["mcp"]["moltskin"]
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return True
        return False
    if agent_id == "amp":
        data = loads_json_or_jsonc(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("amp.mcpServers"), dict) and "moltskin" in data["amp.mcpServers"]:
            del data["amp.mcpServers"]["moltskin"]
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return True
        return False
    data = loads_json_or_jsonc(cfg_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and "moltskin" in data["mcpServers"]:
        del data["mcpServers"]["moltskin"]
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return True
    return False

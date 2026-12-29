"""Per-agent MCP configuration format adapters (JSON/JSONC, Codex TOML, DeepSeek Harness Cordis YAML, OpenCode JSON)."""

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


def inspect_mcp_config(agent_id: str, cfg_path: Path) -> dict[str, Any]:
    empty = {"installed": False, "toolset": "", "scoped": False, "token_prefix": ""}
    if not cfg_path.is_file():
        return empty
    try:
        raw = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return empty
    if agent_id == "codex":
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
    try:
        data = loads_json_or_jsonc(raw)
    except ValueError:
        return empty
    if not isinstance(data, dict):
        return empty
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
        if not isinstance(entry, dict):
            return empty
        cmd_list = entry.get("command") if isinstance(entry.get("command"), list) else []
        toolset = extract_toolset_from_args(cmd_list)
        env_dict = entry.get("environment") if isinstance(entry.get("environment"), dict) else {}
        tok = str(env_dict.get("MOLTSKIN_TOKEN") or "").strip()
        scoped = tok.startswith("msk_")
        return {
            "installed": True,
            "toolset": toolset,
            "scoped": scoped,
            "token_prefix": tok[:12] if scoped else "",
        }
    servers = data.get("mcpServers")
    entry = servers.get("moltskin") if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return empty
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


def write_mcp_config_entry(agent_id: str, cfg_path: Path, agent_entry: dict[str, Any], agent_tok: str) -> None:
    """Write or update Moltskin's MCP entry in the agent's native config format."""
    if agent_id == "codex":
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

    if agent_id == "opencode":
        data: dict[str, Any] = {}
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8").strip()
            if raw:
                parsed = loads_json_or_jsonc(raw)
                if isinstance(parsed, dict):
                    data = parsed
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

    data = {}
    if cfg_path.is_file():
        raw = cfg_path.read_text(encoding="utf-8").strip()
        if raw:
            parsed = loads_json_or_jsonc(raw)
            if isinstance(parsed, dict):
                data = parsed
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers["moltskin"] = dict(agent_entry)
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def remove_mcp_config_entry(agent_id: str, cfg_path: Path) -> bool:
    """Remove Moltskin's MCP entry from the agent's config file. Returns True if modified."""
    if not cfg_path.is_file():
        return False
    if agent_id == "codex":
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
    data = loads_json_or_jsonc(cfg_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and "moltskin" in data["mcpServers"]:
        del data["mcpServers"]["moltskin"]
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return True
    return False

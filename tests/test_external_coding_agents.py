"""Comprehensive tests for external Coding Agent integration:
DeepSeek Harness (dsh), OpenCode, Gemini CLI, Cline, Claude Desktop, and universal ~/.agents/skills.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys

from fastapi.testclient import TestClient

from moltskin import browser_cli, client as client_mod
from moltskin.services.core import db, main, memory_governor, security

ROOT = Path(__file__).resolve().parents[1]


def test_dsh_harness_skill_and_cordis_yaml_mcp_lifecycle(tmp_path: Path):
    dsh_dir = tmp_path / ".dsh"
    dsh_dir.mkdir(parents=True)
    patch_file = dsh_dir / "cordis.patch.yml"
    existing_yaml = (
        "# Existing user patch with Cordis !!js expression\n"
        "- insert:\n"
        "    - id: mcp-github\n"
        "      name: '@deepseek-ai/dsh-mcp-client'\n"
        "      config:\n"
        "        serverName: github\n"
        "        transport: stdio\n"
        "        command: npx\n"
        "        args: ['-y', '@modelcontextprotocol/server-github']\n"
        "        env:\n"
        "          GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN\n"
    )
    patch_file.write_text(existing_yaml, encoding="utf-8")

    # Alias normalization works for dsh-harness / deepseek
    assert browser_cli.normalize_agent_targets(["dsh-harness", "deepseek", "dsh"]) == ["dsh"]

    sk = browser_cli.install_skills(targets=["dsh-harness"], home=tmp_path, install_bin=True)
    assert "dsh" in sk["installed"]
    assert (dsh_dir / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    mcp_res = browser_cli.install_mcp_configs(
        targets=["dsh-harness"],
        home=tmp_path,
        toolset="safe",
        tokens_by_agent={"dsh-harness": "msk_dsh_token_12345"},
    )
    assert mcp_res["configured"]["dsh"] == str(patch_file)
    assert mcp_res["scoped_agents"] == ["dsh"]

    content = patch_file.read_text(encoding="utf-8")
    assert "GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN" in content
    assert "id: mcp-moltskin" in content
    assert "name: '@deepseek-ai/dsh-mcp-client'" in content
    assert "serverName: moltskin" in content
    assert "transport: stdio" in content
    assert '"--toolset", "safe", "--auto-start"' in content
    assert 'MOLTSKIN_TOKEN: "msk_dsh_token_12345"' in content
    if os.name != "nt":
        assert stat.S_IMODE(patch_file.stat().st_mode) == 0o600

    # Re-install with full toolset is idempotent (replaces block in-place)
    browser_cli.install_mcp_configs(
        targets=["dsh"],
        home=tmp_path,
        toolset="full",
        tokens_by_agent={"dsh": "msk_dsh_token_99999"},
    )
    updated = patch_file.read_text(encoding="utf-8")
    assert updated.count("id: mcp-moltskin") == 1
    assert '"--toolset", "full", "--auto-start"' in updated
    assert "msk_dsh_token_12345" not in updated
    assert "msk_dsh_token_99999" in updated
    assert "GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN" in updated

    det = browser_cli.detect_agent_skills(home=tmp_path)
    dsh_item = next(a for a in det["agents"] if a["id"] == "dsh")
    assert dsh_item["detected"] is True
    assert dsh_item["installed"] is True
    assert dsh_item["mcp_supported"] is True
    assert dsh_item["mcp_format"] == "cordis_yaml"
    assert dsh_item["mcp_installed"] is True
    assert dsh_item["mcp_toolset"] == "full"
    assert dsh_item["mcp_scoped"] is True
    assert dsh_item["mcp_token_prefix"] == "msk_dsh_toke"

    # Uninstall removes skill + Moltskin YAML block while preserving user's github patch
    un = browser_cli.uninstall_skills(targets=["dsh"], home=tmp_path, remove_mcp=True)
    assert str(patch_file) in un["removed_mcp"]
    after_un = patch_file.read_text(encoding="utf-8")
    assert "id: mcp-moltskin" not in after_un
    assert "GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN" in after_un
    assert not (dsh_dir / "skills" / "moltskin-browser").exists()
    assert not (tmp_path / ".agents" / "skills" / "moltskin-browser").exists()


def test_opencode_skill_and_jsonc_mcp_schema_and_legacy_migration(tmp_path: Path):
    oc_dir = tmp_path / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    oc_cfg = oc_dir / "opencode.jsonc"
    oc_cfg.write_text(
        """{
  // OpenCode global config with JSONC comments & deprecated mcp.moltskin entry
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "moltskin": { "type": "local", "command": ["old-bin"] },
    "servers": {
      "existing": {
        "type": "local",
        "command": ["npx", "-y", "demo-server"],
      }, /* trailing comma + block comment */
    },
  },
}
""",
        encoding="utf-8",
    )

    browser_cli.install_skills(targets=["opencode"], home=tmp_path, install_bin=True)
    assert (oc_dir / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    mcp_res = browser_cli.install_mcp_configs(
        targets=["opencode"],
        home=tmp_path,
        toolset="safe",
        tokens_by_agent={"opencode": "msk_oc_secret_001"},
    )
    assert mcp_res["configured"]["opencode"] == str(oc_cfg)

    parsed = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert "moltskin" not in parsed["mcp"]  # deprecated top-level key cleaned up
    assert "existing" in parsed["mcp"]["servers"]
    entry = parsed["mcp"]["servers"]["moltskin"]
    # Strictly matches https://opencode.ai/config.json #/$defs/Mcp.LocalConfigEncoded
    assert set(entry.keys()) == {"type", "command", "environment"}
    assert entry["type"] == "local"
    assert isinstance(entry["command"], list) and "--toolset" in entry["command"]
    assert entry["command"][entry["command"].index("--toolset") + 1] == "safe"
    assert entry["environment"] == {"MOLTSKIN_TOKEN": "msk_oc_secret_001"}

    det = browser_cli.detect_agent_skills(home=tmp_path)
    oc_item = next(a for a in det["agents"] if a["id"] == "opencode")
    assert oc_item["detected"] is True
    assert oc_item["installed"] is True
    assert oc_item["mcp_installed"] is True
    assert oc_item["mcp_toolset"] == "safe"
    assert oc_item["mcp_scoped"] is True
    assert oc_item["mcp_format"] == "opencode_json"

    browser_cli.uninstall_skills(targets=["opencode"], home=tmp_path, remove_mcp=True)
    after = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert "moltskin" not in after["mcp"]["servers"]
    assert "existing" in after["mcp"]["servers"]


def test_gemini_cli_and_antigravity_disambiguation(tmp_path: Path):
    # Case 1: Only Antigravity directory exists
    agy_home = tmp_path / "agy_only"
    (agy_home / ".gemini" / "antigravity").mkdir(parents=True)
    det_agy = {a["id"]: a for a in browser_cli.detect_agent_skills(home=agy_home)["agents"]}
    assert det_agy["antigravity"]["detected"] is True
    assert det_agy["gemini"]["detected"] is False

    # Case 2: Only Gemini CLI settings.json exists
    gem_home = tmp_path / "gem_only"
    (gem_home / ".gemini").mkdir(parents=True)
    (gem_home / ".gemini" / "settings.json").write_text('{"theme": "Default"}\n', encoding="utf-8")
    det_gem = {a["id"]: a for a in browser_cli.detect_agent_skills(home=gem_home)["agents"]}
    assert det_gem["gemini"]["detected"] is True
    assert det_gem["antigravity"]["detected"] is False

    browser_cli.install_skills(targets=["gemini-cli"], home=gem_home, install_bin=True)
    browser_cli.install_mcp_configs(
        targets=["gemini-cli"],
        home=gem_home,
        toolset="core",
        tokens_by_agent={"gemini": "msk_gem_tok_1234"},
    )
    assert (gem_home / ".gemini" / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert not (gem_home / ".gemini" / "config" / "skills" / "moltskin-browser").exists()
    settings = json.loads((gem_home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert settings["theme"] == "Default"
    assert settings["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_gem_tok_1234"
    assert not (gem_home / ".gemini" / "antigravity" / "mcp_config.json").exists()


def test_cline_and_claude_desktop_support(tmp_path: Path):
    # Cline VS Code extension storage path detection
    if sys.platform == "darwin":
        vs_dir = tmp_path / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev"
        cd_dir = tmp_path / "Library" / "Application Support" / "Claude"
    elif sys.platform == "win32":
        vs_dir = tmp_path / "AppData" / "Roaming" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev"
        cd_dir = tmp_path / "AppData" / "Roaming" / "Claude"
    else:
        vs_dir = tmp_path / ".config" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev"
        cd_dir = tmp_path / ".config" / "Claude"

    vs_dir.mkdir(parents=True)
    cd_dir.mkdir(parents=True)
    cd_cfg = cd_dir / "claude_desktop_config.json"
    cd_cfg.write_text('{"mcpServers": {"keepme": {"command": "echo"}}}\n', encoding="utf-8")

    det_before = {a["id"]: a for a in browser_cli.detect_agent_skills(home=tmp_path)["agents"]}
    assert det_before["cline"]["detected"] is True
    assert det_before["claude-desktop"]["detected"] is True
    assert det_before["claude-desktop"]["skill_supported"] is False

    browser_cli.install_skills(targets=["cline", "claude-desktop"], home=tmp_path, install_bin=True)
    assert (tmp_path / ".cline" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    browser_cli.install_mcp_configs(
        targets=["cline", "claude-desktop"],
        home=tmp_path,
        toolset="safe",
        tokens_by_agent={"cline": "msk_cline_11111", "claude-desktop": "msk_cd_22222"},
    )
    cline_cfg = vs_dir / "settings" / "cline_mcp_settings.json"
    assert cline_cfg.is_file()
    assert json.loads(cline_cfg.read_text(encoding="utf-8"))["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_cline_11111"

    cd_parsed = json.loads(cd_cfg.read_text(encoding="utf-8"))
    assert "keepme" in cd_parsed["mcpServers"]
    assert cd_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_cd_22222"

    det_after = {a["id"]: a for a in browser_cli.detect_agent_skills(home=tmp_path)["agents"]}
    assert det_after["cline"]["mcp_installed"] is True
    assert det_after["claude-desktop"]["mcp_installed"] is True
    assert det_after["claude-desktop"]["mcp_scoped"] is True

    # Uninstall claude-desktop MCP-only cleanly
    browser_cli.uninstall_skills(targets=["claude-desktop"], home=tmp_path, remove_mcp=True)
    cd_after = json.loads(cd_cfg.read_text(encoding="utf-8"))
    assert "moltskin" not in cd_after["mcpServers"]
    assert "keepme" in cd_after["mcpServers"]


def test_shared_agents_mirror_safety_and_non_invasive_startup_sync(tmp_path: Path):
    # 1. Installing universal "agents" alone never creates codex/dsh/opencode dirs
    browser_cli.install_skills(targets=["agents"], home=tmp_path, install_bin=False)
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".dsh").exists()
    assert not (tmp_path / ".config" / "opencode").exists()

    # Startup sync when only ~/.agents/skills is present must NOT auto-install codex/dsh/opencode
    browser_cli.sync_installed_skills_on_startup(home=tmp_path)
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".dsh").exists()
    assert not (tmp_path / ".config" / "opencode").exists()

    # 2. When both codex and dsh are installed, uninstalling codex preserves ~/.agents/skills for dsh
    browser_cli.install_skills(targets=["codex", "dsh"], home=tmp_path, install_bin=False)
    browser_cli.uninstall_skills(targets=["codex"], home=tmp_path)
    assert not (tmp_path / ".codex" / "skills" / "moltskin-browser").exists()
    assert (tmp_path / ".dsh" / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    # Uninstalling the last mirror consumer (dsh) cleans up ~/.agents/skills too
    browser_cli.uninstall_skills(targets=["dsh"], home=tmp_path)
    assert not (tmp_path / ".dsh" / "skills" / "moltskin-browser").exists()
    assert not (tmp_path / ".agents" / "skills" / "moltskin-browser").exists()


def test_caller_agent_detection_and_memory_governor_new_agents(monkeypatch):
    for var in (
        "MOLTSKIN_AGENT", "MOLTSKIN_AGENT_CLIENT", "ANTIGRAVITY_AGENT", "GEMINI_CLI",
        "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_CI", "CODEX_SANDBOX", "OPENAI_CODEX",
        "DSH_SESSION_ID", "DSH_AGENT", "DEEPSEEK_HARNESS", "OPENCODE", "OPENCODE_SESSION_ID",
        "CURSOR_AGENT", "CURSOR_TRACE_ID", "WINDSURF_AGENT", "CODEIUM_AGENT",
        "CLINE_TASK_ID", "CLINE_ACTIVE", "OPENCLAW_AGENT", "OPENCLAW_SESSION",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("GEMINI_CLI", "1")
    assert client_mod.detect_caller_agent() == "gemini"
    monkeypatch.delenv("GEMINI_CLI")

    monkeypatch.setenv("DSH_SESSION_ID", "sess-1")
    assert client_mod.detect_caller_agent() == "dsh"
    monkeypatch.delenv("DSH_SESSION_ID")

    monkeypatch.setenv("OPENCODE", "1")
    assert client_mod.detect_caller_agent() == "opencode"
    monkeypatch.delenv("OPENCODE")

    monkeypatch.setenv("CLINE_TASK_ID", "task-1")
    assert client_mod.detect_caller_agent() == "cline"
    monkeypatch.delenv("CLINE_TASK_ID")

    assert memory_governor.normalize_agent_name("dsh-harness") == "dsh"
    assert memory_governor.normalize_agent_name("DeepSeek-Harness") == "dsh"
    assert memory_governor.normalize_agent_name("opencode") == "opencode"
    assert memory_governor.normalize_agent_name("gemini-cli") == "gemini"
    assert memory_governor.normalize_agent_name("antigravity") == "antigravity"
    assert memory_governor.normalize_agent_name("cline") == "cline"


def test_api_install_new_agents_and_svg_assets(data_dir: Path, tmp_path: Path, monkeypatch):
    db.init_db()
    fake_home = tmp_path / "home"
    (fake_home / ".dsh").mkdir(parents=True)
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    (fake_home / ".gemini").mkdir(parents=True)
    (fake_home / ".gemini" / "settings.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(browser_cli.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("DSH_HOME", raising=False)

    api = TestClient(
        main.app,
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {security.get_token()}"},
        raise_server_exceptions=True,
    )

    resp = api.post(
        "/api/v1/agent-skills/install",
        json={"targets": ["dsh-harness", "opencode", "gemini-cli"], "toolset": "safe"},
    ).raise_for_status().json()["data"]
    minted_agents = {m["agent"] for m in resp["mcp_result"]["minted_tokens"]}
    assert minted_agents == {"dsh", "opencode", "gemini"}

    by_id = {a["id"]: a for a in resp["agents"]}
    for aid in ("dsh", "opencode", "gemini"):
        assert by_id[aid]["installed"] is True
        assert by_id[aid]["mcp_installed"] is True
        assert by_id[aid]["mcp_scoped"] is True

    # New SVG icons are served cleanly by static_web
    for icon in (
        "deepseek", "opencode", "gemini", "cline", "agents",
        "pi", "omp", "amp", "copilot", "roo", "kilo", "kiro", "droid", "kimi", "goose",
    ):
        r = api.get(f"/assets/ai-providers/{icon}.svg")
        assert r.status_code == 200
        assert "svg" in r.headers.get("content-type", "")


def test_pi_and_oh_my_pi_skills_mcp_and_env_override(tmp_path: Path, monkeypatch):
    pi_dir = tmp_path / ".pi" / "agent"
    omp_dir = tmp_path / ".omp" / "agent"
    pi_dir.mkdir(parents=True)
    omp_dir.mkdir(parents=True)

    # Pre-existing Pi mcp.json must be preserved
    pi_mcp = pi_dir / "mcp.json"
    pi_mcp.write_text('{"mcpServers": {"other": {"command": "echo"}}}\n', encoding="utf-8")

    assert browser_cli.normalize_agent_targets(["pi-coding-agent", "oh-my-pi", "pi-mono"]) == ["pi", "omp"]

    sk = browser_cli.install_skills(targets=["pi-coding-agent", "oh-my-pi"], home=tmp_path, install_bin=True)
    assert set(sk["installed"].keys()) == {"pi", "omp"}
    assert (pi_dir / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert (omp_dir / "skills" / "moltskin-browser" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    mcp_res = browser_cli.install_mcp_configs(
        targets=["pi", "omp"],
        home=tmp_path,
        toolset="safe",
        tokens_by_agent={"pi": "msk_pi_token_1111", "omp": "msk_omp_token_2222"},
    )
    assert mcp_res["configured"]["pi"] == str(pi_mcp)
    assert mcp_res["configured"]["omp"] == str(omp_dir / "mcp.json")

    pi_parsed = json.loads(pi_mcp.read_text(encoding="utf-8"))
    assert "other" in pi_parsed["mcpServers"]
    assert pi_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_pi_token_1111"

    omp_parsed = json.loads((omp_dir / "mcp.json").read_text(encoding="utf-8"))
    assert omp_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_omp_token_2222"

    det = {a["id"]: a for a in browser_cli.detect_agent_skills(home=tmp_path)["agents"]}
    assert det["pi"]["detected"] is True and det["pi"]["installed"] is True and det["pi"]["mcp_scoped"] is True
    assert det["omp"]["detected"] is True and det["omp"]["installed"] is True and det["omp"]["mcp_scoped"] is True

    # Uninstalling pi keeps ~/.agents/skills because omp still needs it; uninstalling omp cleans both
    browser_cli.uninstall_skills(targets=["pi"], home=tmp_path, remove_mcp=True)
    assert "moltskin" not in json.loads(pi_mcp.read_text(encoding="utf-8"))["mcpServers"]
    assert "other" in json.loads(pi_mcp.read_text(encoding="utf-8"))["mcpServers"]
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    browser_cli.uninstall_skills(targets=["omp"], home=tmp_path, remove_mcp=True)
    assert not (tmp_path / ".agents" / "skills" / "moltskin-browser").exists()


def test_amp_kilo_goose_copilot_roo_kiro_droid_kimi_formats(tmp_path: Path):
    # Pre-seed native config directories & existing user settings
    (tmp_path / ".config" / "amp").mkdir(parents=True)
    amp_cfg = tmp_path / ".config" / "amp" / "settings.json"
    amp_cfg.write_text('{"amp.mcpServers": {"linear": {"url": "https://mcp.linear.app/sse"}}}\n', encoding="utf-8")

    (tmp_path / ".config" / "kilo").mkdir(parents=True)
    kilo_cfg = tmp_path / ".config" / "kilo" / "kilo.jsonc"
    kilo_cfg.write_text('// Kilo comment\n{"mcp": {"other": {"type": "local", "command": ["echo"],},}}\n', encoding="utf-8")

    (tmp_path / ".config" / "goose").mkdir(parents=True)
    goose_cfg = tmp_path / ".config" / "goose" / "config.yaml"
    goose_cfg.write_text(
        "GOOSE_PROVIDER: openai\n"
        "extensions:\n"
        "  developer:\n"
        "    name: developer\n"
        "    type: builtin\n"
        "    enabled: true\n",
        encoding="utf-8",
    )

    (tmp_path / ".copilot").mkdir(parents=True)
    (tmp_path / ".kiro").mkdir(parents=True)
    (tmp_path / ".factory").mkdir(parents=True)
    (tmp_path / ".kimi-code").mkdir(parents=True)

    if sys.platform == "darwin":
        roo_vs = tmp_path / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline"
    elif sys.platform == "win32":
        roo_vs = tmp_path / "AppData" / "Roaming" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline"
    else:
        roo_vs = tmp_path / ".config" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline"
    roo_vs.mkdir(parents=True)

    targets = ["amp", "kilo-code", "goose", "github-copilot", "roo-code", "kiro", "factory-droid", "kimi-code"]
    browser_cli.install_skills(targets=targets, home=tmp_path, install_bin=True)
    browser_cli.install_mcp_configs(
        targets=targets,
        home=tmp_path,
        toolset="safe",
        tokens_by_agent={"*": "msk_eco_token_98765"},
    )

    # Amp uses amp.mcpServers and preserves existing servers
    amp_data = json.loads(amp_cfg.read_text(encoding="utf-8"))
    assert "linear" in amp_data["amp.mcpServers"]
    assert amp_data["amp.mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_eco_token_98765"

    # Kilo uses mcp.moltskin with type=local, command=[...], enabled=True, environment={...}
    kilo_data = json.loads(kilo_cfg.read_text(encoding="utf-8"))
    assert "other" in kilo_data["mcp"]
    assert kilo_data["mcp"]["moltskin"]["type"] == "local"
    assert kilo_data["mcp"]["moltskin"]["enabled"] is True
    assert kilo_data["mcp"]["moltskin"]["environment"] == {"MOLTSKIN_TOKEN": "msk_eco_token_98765"}

    # Goose merges under top-level extensions: without clobbering developer: or GOOSE_PROVIDER
    goose_raw = goose_cfg.read_text(encoding="utf-8")
    assert goose_raw.count("extensions:") == 1
    assert "GOOSE_PROVIDER: openai" in goose_raw
    assert "  developer:" in goose_raw
    assert "  moltskin:" in goose_raw
    assert 'MOLTSKIN_TOKEN: "msk_eco_token_98765"' in goose_raw
    # Re-installing Goose is idempotent
    browser_cli.install_mcp_configs(targets=["goose"], home=tmp_path, toolset="core", tokens_by_agent={"goose": "msk_goose_new1"})
    goose_raw2 = goose_cfg.read_text(encoding="utf-8")
    assert goose_raw2.count("  moltskin:") == 1
    assert "msk_goose_new1" in goose_raw2 and "msk_eco_token_98765" not in goose_raw2
    assert "  developer:" in goose_raw2

    # Copilot & Factory Droid include explicit "type": "stdio"
    cop_data = json.loads((tmp_path / ".copilot" / "mcp-config.json").read_text(encoding="utf-8"))
    assert cop_data["mcpServers"]["moltskin"]["type"] == "stdio"
    droid_data = json.loads((tmp_path / ".factory" / "mcp.json").read_text(encoding="utf-8"))
    assert droid_data["mcpServers"]["moltskin"]["type"] == "stdio"

    # Roo Code uses VS Code globalStorage/rooveterinaryinc.roo-cline/settings/mcp_settings.json
    assert (roo_vs / "settings" / "mcp_settings.json").is_file()
    # Kiro uses ~/.kiro/settings/mcp.json; Kimi uses ~/.kimi-code/mcp.json when .kimi-code exists
    assert (tmp_path / ".kiro" / "settings" / "mcp.json").is_file()
    assert (tmp_path / ".kimi-code" / "mcp.json").is_file()

    # Detection reports all 8 accurately
    det = {a["id"]: a for a in browser_cli.detect_agent_skills(home=tmp_path)["agents"]}
    for aid in ("amp", "kilo", "goose", "copilot", "roo", "kiro", "droid", "kimi"):
        assert det[aid]["detected"] is True, aid
        assert det[aid]["installed"] is True, aid
        assert det[aid]["mcp_installed"] is True, aid
        assert det[aid]["mcp_scoped"] is True, aid
    assert det["goose"]["mcp_toolset"] == "core"

    # Uninstall cleanly strips MCP entries while preserving user config
    browser_cli.uninstall_skills(targets=["amp", "kilo", "goose"], home=tmp_path, remove_mcp=True)
    assert "moltskin" not in json.loads(amp_cfg.read_text(encoding="utf-8"))["amp.mcpServers"]
    assert "linear" in json.loads(amp_cfg.read_text(encoding="utf-8"))["amp.mcpServers"]
    assert "moltskin" not in json.loads(kilo_cfg.read_text(encoding="utf-8"))["mcp"]
    assert "other" in json.loads(kilo_cfg.read_text(encoding="utf-8"))["mcp"]
    goose_after = goose_cfg.read_text(encoding="utf-8")
    assert "  moltskin:" not in goose_after
    assert "  developer:" in goose_after


def test_normalize_agent_name_no_substring_collisions():
    # Ensure short IDs like pi / amp / roo never hijack unrelated names
    assert memory_governor.normalize_agent_name("pi") == "pi"
    assert memory_governor.normalize_agent_name("pi-coding-agent") == "pi"
    assert memory_governor.normalize_agent_name("oh-my-pi") == "omp"
    assert memory_governor.normalize_agent_name("github-copilot") == "copilot"
    assert memory_governor.normalize_agent_name("amp") == "amp"
    assert memory_governor.normalize_agent_name("example-tool") == "cli"
    assert memory_governor.normalize_agent_name("roo-code") == "roo"
    assert memory_governor.normalize_agent_name("root-bot") == "cli"
    assert memory_governor.normalize_agent_name("kilo-code") == "kilo"
    assert memory_governor.normalize_agent_name("kiro-cli") == "kiro"
    assert memory_governor.normalize_agent_name("factory-droid") == "droid"
    assert memory_governor.normalize_agent_name("kimi-cli") == "kimi"
    assert memory_governor.normalize_agent_name("goose") == "goose"
    assert memory_governor.normalize_agent_name("workbuddy") == "workbuddy"
    assert memory_governor.normalize_agent_name("codebuddy-cli") == "codebuddy"
    assert memory_governor.normalize_agent_name("grok-build") == "grok"
    assert memory_governor.normalize_agent_name("hermes-agent") == "hermes"
    assert memory_governor.normalize_agent_name("mcode") == "minimax"
    assert memory_governor.normalize_agent_name("minimax-code") == "minimax"
    assert memory_governor.normalize_agent_name("z-code") == "zcode"
    assert memory_governor.normalize_agent_name("qodercli") == "qoder"
    assert memory_governor.normalize_agent_name("cc-switch") == "cc-switch"
    assert memory_governor.normalize_agent_name("cherry-studio") == "cherry-studio"


def test_openclaw_workbuddy_codebuddy_grok_hermes_minimax_zcode_qoder_lifecycle(tmp_path: Path, monkeypatch):
    # Pre-seed native config dirs and existing user settings to verify non-destructive merging
    (tmp_path / ".openclaw").mkdir(parents=True)
    oc_cfg = tmp_path / ".openclaw" / "openclaw.json"
    oc_cfg.write_text(
        '// OpenClaw JSON5-compatible config\n{"gateway": {"port": 18789}, "mcp": {"servers": {"keep": {"command": "echo"}}},}\n',
        encoding="utf-8",
    )

    (tmp_path / ".workbuddy").mkdir(parents=True)
    (tmp_path / ".codebuddy").mkdir(parents=True)
    cb_cfg = tmp_path / ".codebuddy" / ".mcp.json"
    cb_cfg.write_text('{"mcpServers": {"keep_cb": {"command": "echo"}}}\n', encoding="utf-8")

    (tmp_path / ".grok").mkdir(parents=True)
    grok_cfg = tmp_path / ".grok" / "config.toml"
    grok_cfg.write_text('model = "grok-4"\n\n[mcp_servers.existing]\ncommand = "npx"\n', encoding="utf-8")

    (tmp_path / ".hermes").mkdir(parents=True)
    hermes_cfg = tmp_path / ".hermes" / "config.yaml"
    hermes_cfg.write_text(
        "model: nous/hermes\n"
        "mcp_servers:\n"
        "  time:\n"
        '    command: "uvx"\n'
        '    args: ["mcp-server-time"]\n',
        encoding="utf-8",
    )

    (tmp_path / ".minimax").mkdir(parents=True)
    (tmp_path / ".zcode" / "cli").mkdir(parents=True)
    zcode_cfg = tmp_path / ".zcode" / "cli" / "config.json"
    zcode_cfg.write_text('{"theme": "dark", "mcp": {"servers": {"existing_z": {"command": "node"}}}}\n', encoding="utf-8")

    (tmp_path / ".qoder").mkdir(parents=True)
    qoder_cfg = tmp_path / ".qoder" / "settings.json"
    qoder_cfg.write_text('{"language": "zh", "mcpServers": {"existing_q": {"command": "echo"}}}\n', encoding="utf-8")

    assert browser_cli.normalize_agent_targets(
        ["work-buddy", "codebuddy-cli", "grok-build", "hermes-agent", "mcode", "z-code", "qodercli", "openclaw"]
    ) == ["workbuddy", "codebuddy", "grok", "hermes", "minimax", "zcode", "qoder", "openclaw"]

    targets = ["openclaw", "workbuddy", "codebuddy", "grok", "hermes", "minimax", "zcode", "qoder"]
    sk = browser_cli.install_skills(targets=targets, home=tmp_path, install_bin=True)
    assert set(sk["installed"].keys()) == set(targets)
    assert (tmp_path / ".agents" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    mcp_res = browser_cli.install_mcp_configs(
        targets=targets,
        home=tmp_path,
        toolset="safe",
        tokens_by_agent={"*": "msk_new_harness_12345"},
    )
    assert set(mcp_res["configured"].keys()) == set(targets)

    # 1. OpenClaw: nested mcp.servers.moltskin preserves gateway + keep
    oc_parsed = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert oc_parsed["gateway"]["port"] == 18789
    assert "keep" in oc_parsed["mcp"]["servers"]
    assert oc_parsed["mcp"]["servers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_new_harness_12345"

    # 2. WorkBuddy & CodeBuddy CLI: .mcp.json preserves existing entries
    wb_parsed = json.loads((tmp_path / ".workbuddy" / ".mcp.json").read_text(encoding="utf-8"))
    assert wb_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_new_harness_12345"
    cb_parsed = json.loads(cb_cfg.read_text(encoding="utf-8"))
    assert "keep_cb" in cb_parsed["mcpServers"]
    assert cb_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_new_harness_12345"

    # 3. Grok Build: TOML [mcp_servers.moltskin] preserves model + existing
    grok_raw = grok_cfg.read_text(encoding="utf-8")
    assert 'model = "grok-4"' in grok_raw
    assert "[mcp_servers.existing]" in grok_raw
    assert "[mcp_servers.moltskin]" in grok_raw
    assert 'MOLTSKIN_TOKEN = "msk_new_harness_12345"' in grok_raw

    # 4. Hermes: YAML mcp_servers preserves time server & idempotently replaces on re-install
    hermes_raw = hermes_cfg.read_text(encoding="utf-8")
    assert hermes_raw.count("mcp_servers:") == 1
    assert "  time:" in hermes_raw
    assert "  moltskin:" in hermes_raw
    assert 'MOLTSKIN_TOKEN: "msk_new_harness_12345"' in hermes_raw
    browser_cli.install_mcp_configs(targets=["hermes"], home=tmp_path, toolset="core", tokens_by_agent={"hermes": "msk_hermes_v2"})
    hermes_raw2 = hermes_cfg.read_text(encoding="utf-8")
    assert hermes_raw2.count("  moltskin:") == 1
    assert "msk_hermes_v2" in hermes_raw2 and "msk_new_harness_12345" not in hermes_raw2
    assert "  time:" in hermes_raw2

    # 5. MiniMax Code, ZCode, Qoder CLI
    mm_parsed = json.loads((tmp_path / ".minimax" / "mcp.json").read_text(encoding="utf-8"))
    assert mm_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_new_harness_12345"
    zc_parsed = json.loads(zcode_cfg.read_text(encoding="utf-8"))
    assert zc_parsed["theme"] == "dark" and "existing_z" in zc_parsed["mcp"]["servers"]
    assert zc_parsed["mcp"]["servers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_new_harness_12345"
    qd_parsed = json.loads(qoder_cfg.read_text(encoding="utf-8"))
    assert qd_parsed["language"] == "zh" and "existing_q" in qd_parsed["mcpServers"]
    assert qd_parsed["mcpServers"]["moltskin"]["env"]["MOLTSKIN_TOKEN"] == "msk_new_harness_12345"

    # Detection reports every harness accurately
    det = {a["id"]: a for a in browser_cli.detect_agent_skills(home=tmp_path)["agents"]}
    for aid in targets:
        assert det[aid]["detected"] is True, aid
        assert det[aid]["installed"] is True, aid
        assert det[aid]["mcp_supported"] is True, aid
        assert det[aid]["mcp_installed"] is True, aid
        assert det[aid]["mcp_scoped"] is True, aid
    assert det["hermes"]["mcp_toolset"] == "core"

    # Clean uninstall removes Moltskin while keeping user configs intact
    browser_cli.uninstall_skills(targets=["openclaw", "grok", "hermes", "zcode", "qoder"], home=tmp_path, remove_mcp=True)
    assert "moltskin" not in json.loads(oc_cfg.read_text(encoding="utf-8"))["mcp"]["servers"]
    assert "keep" in json.loads(oc_cfg.read_text(encoding="utf-8"))["mcp"]["servers"]
    assert "[mcp_servers.moltskin]" not in grok_cfg.read_text(encoding="utf-8")
    assert "[mcp_servers.existing]" in grok_cfg.read_text(encoding="utf-8")
    assert "  moltskin:" not in hermes_cfg.read_text(encoding="utf-8")
    assert "  time:" in hermes_cfg.read_text(encoding="utf-8")
    assert "moltskin" not in json.loads(zcode_cfg.read_text(encoding="utf-8"))["mcp"]["servers"]
    assert "existing_z" in json.loads(zcode_cfg.read_text(encoding="utf-8"))["mcp"]["servers"]
    assert "moltskin" not in json.loads(qoder_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "existing_q" in json.loads(qoder_cfg.read_text(encoding="utf-8"))["mcpServers"]

    # Caller env detection for new harnesses
    for var in (
        "MOLTSKIN_AGENT", "MOLTSKIN_AGENT_CLIENT", "ANTIGRAVITY_AGENT", "GEMINI_CLI",
        "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_CI", "CODEX_SANDBOX", "OPENAI_CODEX",
        "DSH_SESSION_ID", "DSH_AGENT", "DEEPSEEK_HARNESS", "OMP_SESSION_ID", "OMP_AGENT",
        "PI_SESSION_ID", "PI_AGENT", "PI_CODING_AGENT", "OPENCODE", "OPENCODE_SESSION_ID",
        "AMP_THREAD_ID", "AMP_CLI", "GITHUB_COPILOT_CLI", "COPILOT_CLI",
        "CURSOR_AGENT", "CURSOR_TRACE_ID", "WINDSURF_AGENT", "CODEIUM_AGENT",
        "CLINE_TASK_ID", "CLINE_ACTIVE", "ROO_CODE", "ROO_TASK_ID",
        "KILO_CODE", "KILO_SESSION_ID", "KIRO_AGENT", "KIRO_CLI",
        "FACTORY_DROID", "DROID_SESSION_ID", "KIMI_CLI", "KIMI_CODE",
        "GOOSE_SESSION_ID", "GOOSE_CLI", "OPENCLAW_AGENT", "OPENCLAW_SESSION",
    ):
        monkeypatch.delenv(var, raising=False)
    for env_key, expected in (
        ("WORKBUDDY_AGENT", "workbuddy"),
        ("CODEBUDDY_CLI", "codebuddy"),
        ("GROK_BUILD", "grok"),
        ("HERMES_SESSION_ID", "hermes"),
        ("MINIMAX_CODE", "minimax"),
        ("ZCODE_CLI", "zcode"),
        ("QODER_CLI", "qoder"),
    ):
        monkeypatch.setenv(env_key, "1")
        assert client_mod.detect_caller_agent() == expected
        monkeypatch.delenv(env_key)


def test_cc_switch_and_cherry_studio_detection_mcp_snippet_and_new_svgs(data_dir: Path, tmp_path: Path, monkeypatch):
    db.init_db()
    fake_home = tmp_path / "home"
    (fake_home / ".cc-switch").mkdir(parents=True)
    if sys.platform == "darwin":
        cs_dir = fake_home / "Library" / "Application Support" / "CherryStudio"
    elif sys.platform == "win32":
        cs_dir = fake_home / "AppData" / "Roaming" / "CherryStudio"
    else:
        cs_dir = fake_home / ".config" / "CherryStudio"
    cs_dir.mkdir(parents=True)
    monkeypatch.setattr(browser_cli.Path, "home", classmethod(lambda cls: fake_home))

    api = TestClient(
        main.app,
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {security.get_token()}"},
        raise_server_exceptions=True,
    )

    det_data = api.get("/api/v1/agent-skills").raise_for_status().json()["data"]
    by_id = {a["id"]: a for a in det_data["agents"]}
    assert by_id["cc-switch"]["detected"] is True
    assert by_id["cc-switch"]["skill_supported"] is True
    assert by_id["cc-switch"]["mcp_copy_supported"] is True
    assert by_id["cherry-studio"]["detected"] is True
    assert by_id["cherry-studio"]["skill_supported"] is False
    assert by_id["cherry-studio"]["mcp_copy_supported"] is True

    # CC Switch skill installation works cleanly
    inst = api.post(
        "/api/v1/agent-skills/install",
        json={"targets": ["ccswitch"], "install_mcp": False},
    ).raise_for_status().json()["data"]
    assert next(a for a in inst["agents"] if a["id"] == "cc-switch")["installed"] is True
    assert (fake_home / ".cc-switch" / "skills" / "moltskin-browser" / "SKILL.md").is_file()

    # Cherry Studio & CC Switch scoped MCP JSON snippet minting
    for alias, canon in (("cherry", "cherry-studio"), ("ccswitch", "cc-switch")):
        snip = api.post(
            "/api/v1/agent-skills/mcp-snippet",
            json={"agent": alias, "toolset": "safe", "use_scoped_token": True},
        ).raise_for_status().json()["data"]
        assert snip["agent"] == canon
        assert snip["toolset"] == "safe"
        assert snip["minted_token"]["agent"] == canon
        parsed_json = json.loads(snip["json_text"])
        entry = parsed_json["mcpServers"]["moltskin"]
        assert "--toolset" in entry["args"] and "safe" in entry["args"]
        assert entry["env"]["MOLTSKIN_TOKEN"].startswith("msk_")

    # All 8 new SVG assets + grok.svg are served cleanly
    for icon in ("workbuddy", "codebuddy", "grok", "hermes", "minimax", "zcode", "qoder", "cc-switch", "cherry-studio"):
        r = api.get(f"/assets/ai-providers/{icon}.svg")
        assert r.status_code == 200, icon
        assert "svg" in r.headers.get("content-type", "")


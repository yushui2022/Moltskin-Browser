"""Agent skill catalog: index, load_skill tool, and tool-name integrity."""

from __future__ import annotations

from moltskin.services.core import agent as side_agent
from moltskin.services.core import agent_skills, db


def _tool_names() -> set[str]:
    return {t["function"]["name"] for t in side_agent.AGENT_TOOLS}


def test_every_skill_is_well_formed_and_references_real_tools():
    skills = agent_skills.load_all()
    assert {"base-env", "social-ops", "ai-web", "ecommerce", "memory"} <= set(skills)
    assert "data-scrape" not in skills
    names = _tool_names()
    for s in skills.values():
        assert s.title and s.summary and s.body, s.name
        unknown = set(s.tools) - names
        assert not unknown, f"{s.name} references unknown tools: {unknown}"


def test_index_prompt_is_compact_and_lists_all_skills():
    text = agent_skills.index_prompt()
    for name in agent_skills.load_all():
        assert f"`{name}`" in text
    # index must stay small: it ships in every request
    assert len(text) < 1800


def test_load_skill_tool_returns_playbook_and_handles_unknown():
    res = side_agent.execute_agent_tool("load_skill", {"name": "social-ops"})
    assert res["result"]["found"] is True
    assert "list_profiles" in res["result"]["tools"]
    assert res["result"]["playbook"]
    miss = side_agent.execute_agent_tool("load_skill", {"name": "nope"})
    assert miss["result"]["found"] is False and "social-ops" in miss["result"]["error"]


def test_new_tools_are_registered_read_only_and_described():
    assert "search_scrape_endpoints" not in _tool_names()
    assert "run_scrape" not in _tool_names()
    for name in ("load_skill",):
        assert name in _tool_names()
        assert name in side_agent.READ_ONLY_TOOLS
        title, _detail, _prof = side_agent.describe_tool_call(name, {"name": "social-ops"})
        assert title and title != name


def test_system_prompt_contains_skill_index(data_dir):
    db.init_db()
    msgs = side_agent.build_scoped_llm_messages(
        [{"role": "user", "content": "hi"}], pinned_profile_ids=[], touched_profile_ids=set()
    )
    assert msgs[0]["role"] == "system"
    assert "可用技能目录" in msgs[0]["content"] and "load_skill" in msgs[0]["content"]


def test_skill_files_hot_reload(tmp_path, monkeypatch):
    d = tmp_path / "skills"
    d.mkdir()
    (d / "demo.md").write_text("---\nname: demo\ntitle: D\nsummary: s\ntools: list_profiles\n---\nbody\n", encoding="utf-8")
    monkeypatch.setattr(agent_skills, "SKILLS_DIR", d)
    monkeypatch.setattr(agent_skills, "_CACHE", None)
    assert set(agent_skills.load_all()) == {"demo"}
    (d / "second.md").write_text("---\nname: second\ntitle: S\nsummary: s2\n---\nb2\n", encoding="utf-8")
    assert set(agent_skills.load_all()) == {"demo", "second"}


def test_workspace_hint_names_workspace_and_skill():
    hint = agent_skills.workspace_hint("social")
    assert "社媒运营" in hint and "`social-ops`" in hint
    assert agent_skills.workspace_hint("scraper") == ""
    assert agent_skills.workspace_hint("") == "" and agent_skills.workspace_hint("bogus") == ""


def test_system_prompt_includes_current_workspace(data_dir):
    db.init_db()
    msgs = side_agent.build_scoped_llm_messages(
        [{"role": "user", "content": "hi"}], pinned_profile_ids=[], touched_profile_ids=set(), workspace="social"
    )
    assert "当前所在工作台：社媒运营" in msgs[0]["content"]

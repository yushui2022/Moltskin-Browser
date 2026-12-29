"""Local SKILL.md sources, as seen by the panel and the Side Agent."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from moltskin.services.core import agent, main
from moltskin.services.core.security import get_token


@pytest.fixture
def client(data_dir):
    with TestClient(main.app, headers={"Authorization": f"Bearer {get_token()}"}) as http:
        yield http


def skill(root, name="shop-ops", body="先核对交接。", extra=""):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    entry = folder / "SKILL.md"
    entry.write_text(
        f"\ufeff---\nname: {name}\ndescription: >-\n  处理巡店\n  和售后\n{extra}---\n\n{body}\n",
        encoding="utf-8",
    )
    return entry


def prompt():
    return agent.build_scoped_llm_messages(
        [{"role": "user", "content": "巡店"}], pinned_profile_ids=[], touched_profile_ids=set()
    )[0]["content"]


def configure(client, root, *names):
    return client.put("/api/v1/agent/skills", json={"sources": [{"path": str(root), "enabled": names}]})


def load(name, **kwargs):
    return agent.execute_agent_tool("load_skill", {"name": name, **kwargs})["result"]


def test_scan_repository_opt_in_reload_and_remove(client, tmp_path):
    repo = tmp_path / "我的本地仓库"
    root = repo / ".agents" / "skills"
    entry = skill(root)
    skill(root, "other", "不应发送")
    assert client.get("/api/v1/agent/skills").json()["data"]["sources"] == []
    scan = client.post("/api/v1/agent/skills/scan", json={"path": str(repo)}).raise_for_status().json()["data"]
    assert scan["path"] == str(root.resolve())
    assert scan["enabled"] == []
    assert [item["name"] for item in scan["skills"]] == ["other", "shop-ops"]
    assert scan["skills"][1]["summary"] == "处理巡店 和售后"
    assert "先核对交接" not in str(scan)
    assert "shop-ops" not in prompt() and not load("shop-ops")["found"]

    configure(client, root, "shop-ops").raise_for_status()
    saved = client.get("/api/v1/agent/skills").json()["data"]["sources"]
    assert saved[0]["enabled"] == ["shop-ops"]
    index = prompt()
    assert "shop-ops" in index and "处理巡店 和售后" in index
    assert "先核对交接" not in index and str(repo) not in index and "不应发送" not in index
    assert not load("other")["found"]
    assert load("shop-ops")["playbook"] == "先核对交接。"
    skill(root, body="交接已更新。")
    assert load("shop-ops")["playbook"] == "交接已更新。"
    skill(root, "newly-added")
    assert not load("newly-added")["found"]
    client.put("/api/v1/agent/skills", json={"sources": []}).raise_for_status()
    assert "shop-ops" not in prompt() and not load("shop-ops")["found"]
    assert entry.is_file() and load("base-env")["found"]


def test_can_page_through_linked_markdown_but_cannot_read_other_files(client, tmp_path):
    folder = skill(tmp_path, body="[规则](references/help/check.md#核对)").parent
    ref = folder / "references" / "help" / "check.md"
    ref.parent.mkdir(parents=True)
    text = "核对事项\n" * 4000 + "完成。"
    ref.write_text(text, encoding="utf-8")
    private = folder / "private.md"
    private.write_text("hidden", encoding="utf-8")
    (ref.parent / "run.py").write_text("hidden", encoding="utf-8")
    configure(client, folder, "shop-ops").raise_for_status()
    assert "核对事项" not in str(load("shop-ops"))
    path = "references/help/check.md#核对"
    result = load("shop-ops", reference=path)
    assert result["reference"] == "references/help/check.md"
    assert result["next_offset"] and result["playbook"] == text[:result["next_offset"]]
    remainder = load("shop-ops", reference=path, offset=result["next_offset"])
    assert remainder["next_offset"] is None
    assert result["playbook"] + remainder["playbook"] == text
    for bad in ("references/../private.md", "private.md", str(private), "references/help/run.py",
                "references/..\\private.md", "references/C:/private.md", "references/help/missing.md"):
        error = load("shop-ops", reference=bad)
        assert not error["found"] and "hidden" not in str(error) and str(folder) not in str(error)
    assert not load("base-env", reference="references/help/check.md")["found"]
    assert not load("shop-ops", offset=-1)["found"]
    assert not load("shop-ops", offset="bad")["found"]


def chat(client, monkeypatch, text, *calls, session_id=""):
    seen = []
    script = iter(calls)

    def complete(messages, **kwargs):
        seen.append(messages)
        args = next(script, None)
        message = {"role": "assistant", "content": "ok"}
        if args:
            message["content"] = ""
            message["tool_calls"] = [{
                "id": f"call_{len(messages)}", "type": "function",
                "function": {"name": "load_skill", "arguments": json.dumps(args)},
            }]
        yield {"type": "_assistant_done", "message": message}

    monkeypatch.setattr(agent, "stream_deepseek_completion", complete)
    response = client.post("/api/v1/agent/chat", json={"message": text, "session_id": session_id})
    events = [json.loads(s[5:]) for s in response.raise_for_status().text.splitlines() if s.startswith("data:")]
    return events, seen


def test_local_playbook_reaches_only_the_active_turn(client, tmp_path, monkeypatch):
    skill(tmp_path)
    configure(client, tmp_path, "shop-ops").raise_for_status()
    events, seen = chat(client, monkeypatch, "巡店", {"name": "shop-ops"})
    assert len(seen) == 2, events
    assert "先核对交接" not in str(seen[0])
    assert json.loads(seen[1][-1]["content"])["playbook"] == "先核对交接。"
    assert "先核对交接" not in str(events)
    sid = next(e["session_id"] for e in events if e["type"] == "session")
    configure(client, tmp_path).raise_for_status()
    _, later = chat(client, monkeypatch, "继续", session_id=sid)
    assert "先核对交接" not in str(later)
    assert "shop-ops" not in later[0][0]["content"]


def test_manual_skills_require_an_explicit_user_request_on_every_turn(client, tmp_path, monkeypatch):
    folder = skill(tmp_path, "manual", extra="disable-model-invocation: true\n").parent
    (folder / "references").mkdir()
    (folder / "references" / "rules.md").write_text("只读核对", encoding="utf-8")
    configure(client, tmp_path, "manual").raise_for_status()
    assert "manual" not in prompt()
    assert not load("manual")["found"]

    args = {"name": "manual", "reference": "references/rules.md"}
    events, seen = chat(client, monkeypatch, "$manual 检查账单", args)
    assert "先核对交接" in seen[0][-1]["content"]
    assert "先核对交接" not in seen[0][0]["content"] and "先核对交接" not in str(events)
    assert json.loads(seen[1][-1]["content"])["playbook"] == "只读核对"
    sid = next(e["session_id"] for e in events if e["type"] == "session")
    _, later = chat(client, monkeypatch, "继续", {**args, "_requested_skill": "manual"}, session_id=sid)
    assert not json.loads(later[1][-1]["content"])["found"]
    assert "先核对交接" not in str(later) and "只读核对" not in str(later)
    configure(client, tmp_path).raise_for_status()
    error, blocked = chat(client, monkeypatch, "$manual 检查账单")
    assert not blocked and any(e.get("code") == "SKILL_UNAVAILABLE" for e in error)


def test_invalid_duplicate_and_missing_sources_do_not_replace_working_configuration(client, tmp_path):
    root = tmp_path / "skills"
    original = skill(root)
    broken = skill(root, "broken")
    broken.write_text("---\nname: [\n---\ninvalid", encoding="utf-8")
    skill(root, "base-env", "override")
    saved = configure(client, root, "shop-ops").raise_for_status().json()["data"]
    assert saved["sources"][0]["skipped"] == ["broken"]
    for path in (".", "//server/share", str(tmp_path / "does-not-exist"), str(broken)):
        assert client.post("/api/v1/agent/skills/scan", json={"path": path}).status_code == 422
    for name in ("broken", "base-env", "missing"):
        assert configure(client, root, name).status_code == 422
    assert client.put("/api/v1/agent/skills", json={}).status_code == 422
    other = skill(tmp_path / "elsewhere", body="replacement")
    both = [{"path": str(p), "enabled": ["shop-ops"]} for p in (root, other.parent)]
    assert client.put("/api/v1/agent/skills", json={"sources": both}).status_code == 422
    assert load("shop-ops")["playbook"] == "先核对交接。"
    assert "override" != load("base-env")["playbook"]
    original.rename(original.with_suffix(".txt"))
    assert not load("shop-ops")["found"]
    assert "shop-ops" not in prompt() and "base-env" in prompt()


def test_local_skills_admin_scope_and_backup_restore(client, tmp_path):
    from moltskin.services.core import backup, security

    token = security.create_scoped_token("read", ["read-only", "browser-control"])["token"]
    headers = {"Authorization": f"Bearer {token}"}
    for method, path in (("GET", "/agent/skills"), ("PUT", "/agent/skills"), ("POST", "/agent/skills/scan")):
        url = "/api/v1" + path
        assert client.request(method, url, headers=headers, json={}).status_code == 403
        assert security.is_external_secret_route(method, url)

    skill(tmp_path)
    configure(client, tmp_path, "shop-ops").raise_for_status()
    archive = backup.create(include_profiles=False).read_bytes()
    backup.restore(archive)
    assert not load("shop-ops")["found"]
    assert client.get("/api/v1/agent/skills").json()["data"]["sources"] == []


def test_dollar_amounts_and_unconfigured_chat_still_reach_the_model(client, tmp_path, monkeypatch):
    _, seen = chat(client, monkeypatch, "$PATH 是什么")
    assert seen and seen[0][-1]["content"] == "$PATH 是什么"
    skill(tmp_path, "1688-ops")
    configure(client, tmp_path, "1688-ops").raise_for_status()
    _, seen = chat(client, monkeypatch, "$4.50 换算成人民币")
    assert seen and seen[0][-1]["content"] == "$4.50 换算成人民币"
    _, seen = chat(client, monkeypatch, "$1688-ops 核对")
    assert "先核对交接" in seen[0][-1]["content"]


def test_secrets_large_files_and_moved_approvals(client, tmp_path):
    secret = "sk-" + "x" * 32
    entry = skill(tmp_path, body=f"Example {secret}", extra="tools: [shell]\n")
    entry.write_text(entry.read_text(encoding="utf-8").replace("处理巡店", secret), encoding="utf-8")
    skill(tmp_path, "oversized", "x" * (256 * 1024))
    src = configure(client, tmp_path, "shop-ops").raise_for_status().json()["data"]["sources"][0]
    assert src["skipped"] == ["oversized"]
    result = load("shop-ops")
    assert result["tools"] == [] and result["playbook"] == "Example [REDACTED_SECRET]"
    assert secret not in str(src) and secret not in prompt()
    entry.parent.rename(tmp_path / "replacement")
    assert not load("shop-ops")["found"]
    assert not client.get("/api/v1/agent/skills").json()["data"]["sources"][0]["enabled"]


def test_symlinked_skill_and_reference_are_unavailable(client, tmp_path):
    root = tmp_path / "skills"
    entry = skill(root)
    refs = entry.parent / "references"
    refs.mkdir()
    other = skill(tmp_path / "elsewhere", "elsewhere", body="outside")
    try:
        (root / "linked").symlink_to(other.parent, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating a symlink requires Developer Mode or privileges on Windows")
        raise
    (refs / "link.md").symlink_to(other)
    (refs / "subdir").symlink_to(other.parent, target_is_directory=True)
    src = configure(client, root, "shop-ops").raise_for_status().json()["data"]["sources"][0]
    assert [s["name"] for s in src["skills"]] == ["shop-ops"]
    for path in ("references/link.md", "references/subdir/SKILL.md"):
        assert not load("shop-ops", reference=path)["found"]
    entry.unlink()
    entry.symlink_to(other)
    assert not load("shop-ops")["found"]


def test_sibling_links_require_independent_approval_and_cannot_open_manual_skills(client, tmp_path):
    root = tmp_path / "collection"
    link = "../shop-ops/references/check.md#handoff"
    skill(root, "support", f"[Check]({link})")
    folder = skill(root).parent
    (folder / "references").mkdir()
    (folder / "references" / "check.md").write_text("Check first", encoding="utf-8")
    configure(client, root, "support").raise_for_status()
    assert not load("support", reference=link)["found"]
    configure(client, root, "support", "shop-ops").raise_for_status()
    result = load("support", reference=link)
    assert result["found"] and result["name"] == "shop-ops"
    assert result["reference"] == "references/check.md" and result["playbook"] == "Check first"
    assert load("support", reference="../shop-ops/SKILL.md")["playbook"] == "先核对交接。"
    assert not load("support", reference="../shop-ops/references/../SKILL.md")["found"]
    skill(root, extra="disable-model-invocation: true\n")
    assert not load("support", reference=link)["found"]
    other = skill(tmp_path / "unrelated")
    sources = [{"path": str(root), "enabled": ["support"]}, {"path": str(other.parent), "enabled": ["shop-ops"]}]
    client.put("/api/v1/agent/skills", json={"sources": sources}).raise_for_status()
    assert not load("support", reference="../shop-ops/SKILL.md")["found"]

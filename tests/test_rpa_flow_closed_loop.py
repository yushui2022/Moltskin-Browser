"""Closed-loop tests for unified RPA + AI + Recording + Scheduling (Issue #395)."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moltskin.services.core import cdp, config, db, flow_engine, flow_recorder, main, scheduler, security


@pytest.fixture
def api(data_dir):
    db.init_db()
    token = security.get_token()
    with TestClient(main.app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


# ---------------------------------------------------------------------------
# 1. Step normalization, validation & legacy compatibility
# ---------------------------------------------------------------------------


def test_flow_step_validation_and_legacy_conversion():
    steps = flow_engine.validate_flow_steps([
        {"type": "navigate", "url": "https://example.com/checkin", "wait_seconds": 1.5},
        {"type": "click", "text": "text=立即签到", "optional": True},
        {"type": "fill", "selector": "#note", "value": "ok", "submit": True},
        {"type": "press", "key": "Enter"},
        {"type": "wait", "seconds": 2},
        {"type": "scroll", "rounds": 3, "delta_y": 600},
        {"type": "extract", "selector": "#result"},
    ])
    assert len(steps) == 7
    assert steps[1]["text"] == "立即签到"
    assert steps[1]["selector"] == ""
    assert steps[1]["optional"] is True

    # Reject dangerous URL schemes
    with pytest.raises(ValueError):
        flow_engine.validate_flow_steps([{"type": "navigate", "url": "javascript:alert(1)"}])
    with pytest.raises(ValueError):
        flow_engine.validate_flow_steps([{"type": "click"}])
    with pytest.raises(ValueError):
        flow_engine.validate_flow_steps([{"type": "navigate", "url": "https://example.com"}] * 31)

    legacy_steps = flow_engine.legacy_config_to_steps({
        "custom_urls": ["https://example.com/a"],
        "dwell_seconds": 2,
        "scroll_rounds": 2,
        "fill_selector": "#q",
        "fill_text": "hello",
        "click_selector": "#go",
        "extract_selector": "#out",
    })
    assert [s["type"] for s in legacy_steps] == ["navigate", "scroll", "fill", "click", "extract"]


# ---------------------------------------------------------------------------
# 2. Manual mode, 3-tier fallback, optional skip & AI self-healing
# ---------------------------------------------------------------------------


def test_manual_schedule_mode_never_auto_fires_and_runs_on_demand(api: TestClient, monkeypatch):
    p1 = api.post("/api/v1/profiles", json={"name": "FlowWin1"}).json()["data"]
    p2 = api.post("/api/v1/profiles", json={"name": "FlowWin2"}).json()["data"]

    created = api.post(
        "/api/v1/schedules",
        json={
            "name": "手动批量签到流",
            "action": "custom_flow",
            "mode": "manual",
            "time_of_day": "09:00",
            "target_type": "ids",
            "target_ids": [p1["id"]],
            "task_config": {
                "steps": [
                    {"type": "navigate", "url": "https://example.com/checkin"},
                    {"type": "click", "text": "立即签到"},
                ],
                "ai_fallback": True,
                "post_action": "keep",
            },
            "permissions": {"window_lifecycle": True, "page_read": True, "interact": True, "publish": False},
        },
    )
    assert created.status_code == 201, created.text
    sch = created.json()["data"]
    assert sch["mode"] == "manual"
    assert sch["next_run_at"] is None
    assert scheduler._due_normal(sch) is False

    executed_pids: list[str] = []

    def _fake_run(schedule, profile, cfg, perms, lease):
        executed_pids.append(profile["id"])
        return "ok", f"完成 {len(cfg['steps'])} 步"

    monkeypatch.setattr(scheduler, "_run_custom_flow_on_profile", _fake_run)

    # Ad-hoc batch override targets p2 instead of saved p1
    run_resp = api.post(
        f"/api/v1/schedules/{sch['id']}/run?version={sch['version']}",
        json={"profile_ids": [p2["id"]]},
    )
    assert run_resp.status_code == 200, run_resp.text
    assert run_resp.json()["data"]["ok"] == 1
    assert executed_pids == [p2["id"]]


def test_flow_engine_three_tier_fallback_optional_skip_and_ai_heal(monkeypatch):
    calls: list[tuple[str, str]] = []

    def _fake_click(directory, selector=None, x=None, y=None, **kw):
        calls.append(("click", str(selector or f"{x},{y}")))
        if selector == "#broken-old-selector":
            raise cdp.CDPError("ELEMENT_NOT_FOUND", "not found")
        if selector == "#missing-popup":
            raise cdp.CDPError("ELEMENT_NOT_FOUND", "missing popup")
        if selector == "#needs-ai":
            raise cdp.CDPError("ELEMENT_NOT_FOUND", "site redesigned")
        return {"ok": True}

    monkeypatch.setattr(cdp, "navigate", lambda *a, **kw: calls.append(("navigate", a[1])))
    monkeypatch.setattr(cdp, "click", _fake_click)
    monkeypatch.setattr(flow_engine.time, "sleep", lambda _s: None)

    ai_heals: list[int] = []

    def _fake_ai_heal(profile, step_idx, step, err_msg, perms, **kw):
        ai_heals.append(step_idx)
        return "ok", "已定位新版按钮并点击"

    monkeypatch.setattr(flow_engine, "_ai_heal_failed_step", _fake_ai_heal)

    report = flow_engine.execute_flow_steps(
        Path("/tmp/fake"),
        {"id": "pf_1", "name": "TestWin"},
        flow_engine.validate_flow_steps([
            {"type": "navigate", "url": "https://example.com/"},
            {"type": "click", "selector": "#missing-popup", "optional": True, "wait_timeout": 0.5},
            {"type": "click", "selector": "#broken-old-selector", "text": "立即签到", "wait_timeout": 0.5},
            {"type": "click", "selector": "#needs-ai", "wait_timeout": 0.5},
        ]),
        {"page_read": True, "interact": True, "publish": False},
        ai_fallback=True,
        stop_on_error=True,
    )
    assert report["status"] == "ok"
    assert [t["status"] for t in report["trace"]] == ["ok", "skipped", "ok", "ai_healed"]
    assert ("click", "text=立即签到") in calls
    assert ai_heals == [4]


def test_flow_engine_ai_heal_respects_publish_approval_gate(monkeypatch):
    monkeypatch.setattr(
        cdp, "click", lambda *a, **kw: (_ for _ in ()).throw(cdp.CDPError("ELEMENT_NOT_FOUND", "missing"))
    )
    monkeypatch.setattr(flow_engine.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        flow_engine,
        "_ai_heal_failed_step",
        lambda *a, **kw: ("awaiting_approval", "触发高敏发布审批"),
    )

    report = flow_engine.execute_flow_steps(
        Path("/tmp/fake"),
        {"id": "pf_2", "name": "GateWin"},
        flow_engine.validate_flow_steps([{"type": "click", "selector": "#publish-btn", "wait_timeout": 0.5}]),
        {"page_read": True, "interact": True, "publish": False},
        ai_fallback=True,
        stop_on_error=False,
    )
    assert report["status"] == "awaiting_approval"
    assert report["trace"][0]["status"] == "awaiting_approval"


def test_extract_flow_from_agent_session_resolves_at_refs(api: TestClient, tmp_path, monkeypatch):
    sid = "ag_test_extract_395"
    pid = "pf_extract_1"
    refs_dir = config.DATA_DIR / "agent-refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    ref_file = refs_dir / f"{sid}_{pid}.json"
    ref_file.write_text(
        json.dumps({
            pid: {
                "last_target_id": "tab_1",
                "targets": {
                    "tab_1": {
                        "refs": {
                            "@1": {"selector": "#btn-checkin", "label": "立即签到"},
                            "@2": {"selector": "input[name='memo']", "label": "备注"},
                        }
                    }
                },
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    messages = [
        {"role": "user", "content": "帮我去 example.com 完成每日签到"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {
                        "name": "navigate_page",
                        "arguments": json.dumps({"profile_id": pid, "url": "https://example.com/checkin"}),
                    },
                },
                {
                    "id": "tc2",
                    "type": "function",
                    "function": {
                        "name": "click_element",
                        "arguments": json.dumps({"profile_id": pid, "selector": "@1", "purpose": "点击签到"}),
                    },
                },
                {
                    "id": "tc3",
                    "type": "function",
                    "function": {
                        "name": "type_text_human",
                        "arguments": json.dumps({"profile_id": pid, "selector": "@2", "text": "done"}),
                    },
                },
            ],
        },
        {"role": "tool", "tool_call_id": "tc1", "content": json.dumps({"url": "https://example.com/checkin"})},
        {"role": "tool", "tool_call_id": "tc2", "content": json.dumps({"ok": True})},
        {"role": "tool", "tool_call_id": "tc3", "content": json.dumps({"ok": True})},
    ]
    ts = db.now()
    with db.session() as conn:
        conn.execute(
            "INSERT INTO agent_threads(id, title, title_custom, scope_profiles, messages_json, ui_events_json, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?, '[]', ?, ?)",
            (sid, "每日签到", json.dumps([pid]), json.dumps(messages, ensure_ascii=False), ts, ts),
        )
    try:
        resp = api.post(f"/api/v1/agent/sessions/{sid}/extract-flow")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["profile_ids"] == [pid]
        assert [s["type"] for s in data["steps"]] == ["navigate", "click", "fill"]
        assert data["steps"][1]["selector"] == "#btn-checkin"
        assert data["steps"][1]["text"] == "立即签到"
        assert data["steps"][2]["selector"] == "input[name='memo']"
        assert data["steps"][2]["value"] == "done"
    finally:
        ref_file.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 3. Native Chromium 159 E2E: Stealth Recorder, Element Picker & 3-Tier Replay
# ---------------------------------------------------------------------------


_CHECKIN_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>RPA Check-in E2E</title></head>
<body style="font-family:sans-serif;padding:24px;">
  <h1>Daily Check-in</h1>
  <button id="icon-only-btn" aria-label="Close Banner" onclick="window.__iconClicks=(window.__iconClicks||0)+1" style="width:40px;height:40px;">
    <svg width="16" height="16" viewBox="0 0 16 16"><path d="M2 2L14 14M14 2L2 14" stroke="black"/></svg>
  </button>
  <button id="checkin-real" onclick="document.getElementById('step1-state').textContent='CLICKED'">立即签到</button>
  <input id="note-input" name="note" placeholder="输入备注" />
  <button id="confirm-btn" onclick="document.getElementById('status-badge').textContent='SIGNED_IN:' + document.getElementById('note-input').value">确认领取</button>
  <div id="step1-state">IDLE</div>
  <div id="status-badge">PENDING</div>
</body>
</html>
"""


class _FlowTestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = _CHECKIN_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.mark.skipif(
    os.environ.get("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1",
    reason="Set MOLTSKIN_TEST_NATIVE_BROWSERS=1 to run real Chromium 159 RPA closed-loop E2E",
)
def test_native_chromium_rpa_record_pick_and_replay_zero_fingerprint_leak(tmp_path, monkeypatch):
    import subprocess
    from moltskin.services.core import chromium

    class _ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    server = _ReusableTCPServer(("127.0.0.1", 0), _FlowTestHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    profile_dir = tmp_path / "rpa_native_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd, _ = chromium.prepare_launch(
        profile_dir,
        "standard",
        headless=True,
        chromium_version="",
        open_dashboard=False,
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        cdp.read_devtools_endpoint(profile_dir, timeout=15.0)
        url = f"http://127.0.0.1:{port}/"
        cdp.navigate(profile_dir, url, wait_until="load", timeout=15.0)

        # Stub DB lookup for recorder/picker to point directly at our live profile_dir
        monkeypatch.setattr(
            flow_recorder,
            "_running_profile_info",
            lambda pid: ({"id": pid, "name": "NativeE2E", "status": "running"}, profile_dir),
        )
        monkeypatch.setattr(flow_recorder, "_bring_window_front_best_effort", lambda *a, **kw: None)

        # A. Live stealth isolated-world recorder captures real trusted clicks + typing
        st_start = flow_recorder.flow_recorder.start("pf_native")
        assert st_start["active"] is True
        cdp.click(profile_dir, selector="#checkin-real", humanize_input=False)
        cdp.fill(profile_dir, selector="#note-input", value="rec-val", clear=True, humanize_input=False)
        time.sleep(0.55)
        cdp.click(profile_dir, selector="#confirm-btn", humanize_input=False)
        time.sleep(0.45)

        # Verify ZERO main-world fingerprint pollution while recorder is active!
        with cdp.CDPBrowserSession(profile_dir, timeout=6.0) as sess:
            sid, _ = sess.attach_page()
            leaked = sess.eval_main(
                sid,
                "Object.getOwnPropertyNames(window).filter(k => /moltskinRec|moltskinPicker/i.test(k))",
            )
            assert leaked == [], f"Main-world leak detected during recording: {leaked}"

        stopped = flow_recorder.flow_recorder.stop()
        assert stopped["active"] is False
        rec_types = [s["type"] for s in stopped["steps"]]
        assert "navigate" in rec_types
        assert "click" in rec_types
        assert "fill" in rec_types
        assert any(s.get("selector") == "#checkin-real" and s.get("text") == "立即签到" for s in stopped["steps"])
        assert any(s.get("type") == "fill" and s.get("selector") == "#note-input" and s.get("value") == "rec-val" for s in stopped["steps"])

        # B. One-shot isolated-world element picker captures icon-only button without triggering onclick!
        picked_box: dict = {}

        def _do_pick():
            picked_box["res"] = flow_recorder.pick_element_in_profile("pf_native", timeout=10.0)

        t_pick = threading.Thread(target=_do_pick, daemon=True)
        t_pick.start()
        time.sleep(0.45)
        cdp.click(profile_dir, selector="#icon-only-btn", humanize_input=False)
        t_pick.join(timeout=8.0)
        picked = picked_box.get("res") or {}
        assert picked.get("picked") is True
        assert picked.get("selector") == "#icon-only-btn"
        assert picked.get("text") == "Close Banner"
        # Picking must NOT trigger underlying button onclick or leave overlay in main world
        with cdp.CDPBrowserSession(profile_dir, timeout=6.0) as sess:
            sid, _ = sess.attach_page()
            assert sess.eval_main(sid, "window.__iconClicks || 0") == 0

        # C. Deterministic multi-step replay with optional skip + Tier-2 text fallback + extract
        replay_steps = flow_engine.validate_flow_steps([
            {"type": "navigate", "url": url},
            {"type": "click", "selector": "#nonexistent-ad-popup", "optional": True, "wait_timeout": 0.5},
            {"type": "click", "selector": "#obsolete-broken-id", "text": "立即签到", "wait_timeout": 2.0},
            {"type": "fill", "selector": "#note-input", "value": "hello-rpa"},
            {"type": "click", "text": "确认领取"},
            {"type": "extract", "selector": "#status-badge"},
        ])
        report = flow_engine.execute_flow_steps(
            profile_dir,
            {"id": "pf_native", "name": "NativeE2E"},
            replay_steps,
            {"page_read": True, "interact": True, "publish": False},
            ai_fallback=False,
            stop_on_error=True,
        )
        assert report["status"] == "ok", report
        assert [t["status"] for t in report["trace"]] == ["ok", "skipped", "ok", "ok", "ok", "ok"]
        assert report["extracted"] == ["SIGNED_IN:hello-rpa"]
    finally:
        flow_recorder.flow_recorder.stop()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        server.shutdown()
        server.server_close()


def test_rpa_mcp_tools_create_update_dry_run_and_run_override(monkeypatch):
    """MCP server exposes full RPA flow lifecycle: create/update steps, dry_run_flow, run_schedule(profile_ids)."""
    from moltskin.services.core import mcp_server

    calls: list[tuple[str, str, dict]] = []
    saved_schedule = {
        "id": "sch_mcp_rpa",
        "name": "MCP Flow",
        "action": "custom_flow",
        "mode": "manual",
        "task_config": {
            "steps": [{"type": "navigate", "url": "https://example.com"}, {"type": "click", "text": "Go"}],
            "ai_fallback": True,
        },
    }

    def fake_request(method: str, path: str, **kwargs):
        calls.append((method, path, kwargs))
        if method == "POST" and path == "/schedules":
            return saved_schedule
        if method == "PATCH" and path == "/schedules/sch_mcp_rpa":
            return {**saved_schedule, "name": kwargs["json"].get("name", "MCP Flow")}
        if method == "GET" and path == "/schedules":
            return [saved_schedule]
        if method == "POST" and path == "/schedules/flow/dry-run":
            return {"ok": True, "summary": "2/2 通过", "steps": []}
        if method == "POST" and path == "/schedules/sch_mcp_rpa/run":
            return {"ok": True, "summary": "执行完成", "profile_ids": (kwargs.get("json") or {}).get("profile_ids")}
        return {}

    monkeypatch.setattr(mcp_server, "_request", fake_request)
    monkeypatch.setattr(mcp_server, "_resolve_profile_id", lambda pid, auto_launch=True: pid or "pf_default")

    created = mcp_server.create_schedule(
        name="MCP Flow",
        action="custom_flow",
        mode="manual",
        target_type="ids",
        target_ids=["pf_1"],
        steps=saved_schedule["task_config"]["steps"],
        ai_fallback=True,
    )
    assert created["id"] == "sch_mcp_rpa"
    post_body = calls[0][2]["json"]
    assert post_body["action"] == "custom_flow"
    assert post_body["mode"] == "manual"
    assert post_body["task_config"]["steps"] == saved_schedule["task_config"]["steps"]
    assert post_body["task_config"]["ai_fallback"] is True

    mcp_server.update_schedule(
        "sch_mcp_rpa",
        steps=[{"type": "navigate", "url": "https://example.org"}],
        ai_fallback=False,
    )
    patch_body = calls[1][2]["json"]
    assert patch_body["task_config"]["steps"] == [{"type": "navigate", "url": "https://example.org"}]
    assert patch_body["task_config"]["ai_fallback"] is False

    dry = mcp_server.dry_run_flow(schedule_id="sch_mcp_rpa")
    assert dry["ok"] is True
    dry_body = calls[-1][2]["json"]
    assert dry_body["profile_id"] == "pf_default"
    assert dry_body["ai_fallback"] is True
    assert len(dry_body["steps"]) == 2

    run_res = mcp_server.run_schedule("sch_mcp_rpa", profile_ids=["pf_1", "pf_2"])
    assert run_res["profile_ids"] == ["pf_1", "pf_2"]


def test_rpa_browser_cli_flow_subcommands_and_external_agent_auth(api, monkeypatch, capsys):
    """`moltskin-browser flow` CLI works end-to-end with external AI caller header (X-Moltskin-Agent)."""
    from moltskin import browser_cli
    from moltskin.client import MoltskinClient

    token = security.get_token()
    p1 = api.post("/api/v1/profiles", json={"name": "CliFlow1"}).json()["data"]
    p2 = api.post("/api/v1/profiles", json={"name": "CliFlow2"}).json()["data"]

    monkeypatch.setattr(
        flow_engine,
        "dry_run_flow",
        lambda pid, steps, **kw: {
            "ok": True,
            "profile_id": pid,
            "ai_fallback": kw.get("ai_fallback", False),
            "steps": [{"step": 1, "type": steps[0]["type"], "status": "ok"}],
            "summary": f"{len(steps)}/{len(steps)} 通过",
        },
    )
    ran_overrides: list[list[str] | None] = []
    monkeypatch.setattr(
        scheduler,
        "run_schedule",
        lambda sch, *, override_profile_ids=None, **kw: (
            ran_overrides.append(override_profile_ids)
            or {"ok": True, "summary": f"ok {override_profile_ids}", "schedule_id": sch["id"]}
        ),
    )
    rec_steps = [{"type": "navigate", "url": "https://example.com"}, {"type": "click", "text": "Go"}]
    monkeypatch.setattr(flow_recorder.flow_recorder, "start", lambda pid: {"active": True, "profile_id": pid, "steps": []})
    monkeypatch.setattr(flow_recorder.flow_recorder, "status", lambda: {"active": True, "profile_id": p1["id"], "steps": rec_steps})
    monkeypatch.setattr(flow_recorder.flow_recorder, "stop", lambda: {"active": False, "profile_id": p1["id"], "steps": rec_steps})

    # Route MoltskinClient requests synchronously through FastAPI TestClient with real auth + X-Moltskin-Agent headers
    orig_init = MoltskinClient.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client.close()
        headers = {"Authorization": f"Bearer {token}"}
        if kwargs.get("agent_source"):
            headers["X-Moltskin-Agent"] = str(kwargs["agent_source"])
        self._client = TestClient(main.app, base_url="http://testserver/api/v1", headers=headers)

    monkeypatch.setattr(MoltskinClient, "__init__", patched_init)

    steps_json = json.dumps([{"type": "navigate", "url": "https://example.com"}, {"type": "click", "text": "Sign in"}])

    # 1. flow create (manual reusable flow via external AI agent)
    assert browser_cli.main(["--agent", "antigravity", "flow", "create", "--name", "AGY Checkin", "--profiles", "CliFlow1", "--ai-fallback", "--steps", steps_json]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["action"] == "custom_flow"
    assert created["mode"] == "manual"
    assert created["task_config"]["ai_fallback"] is True
    sid = created["id"]

    # 2. flow list --format table
    assert browser_cli.main(["--agent", "antigravity", "flow", "list", "--format", "table"]) == 0
    tbl = capsys.readouterr().out
    assert sid in tbl and "AGY Checkin" in tbl and "manual" in tbl

    # 3. flow dry-run by saved schedule ID
    assert browser_cli.main(["--agent", "antigravity", "flow", "dry-run", "--profile", "CliFlow1", "--id", sid]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["ok"] is True
    assert dry_out["profile_id"] == p1["id"]
    assert dry_out["ai_fallback"] is True

    # 4. flow run with explicit multi-profile override
    assert browser_cli.main(["--agent", "antigravity", "flow", "run", sid, "--profiles", "CliFlow1,CliFlow2"]) == 0
    _ = json.loads(capsys.readouterr().out)
    assert ran_overrides[-1] == [p1["id"], p2["id"]]

    # 5. flow record start / status / stop --save-name (all under X-Moltskin-Agent!)
    assert browser_cli.main(["--agent", "antigravity", "flow", "record", "start", "--profile", "CliFlow1"]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is True
    assert browser_cli.main(["--agent", "antigravity", "flow", "record", "status"]) == 0
    assert len(json.loads(capsys.readouterr().out)["steps"]) == 2
    assert browser_cli.main(["--agent", "antigravity", "flow", "record", "stop", "--save-name", "Saved Rec", "--profiles", "CliFlow2"]) == 0
    stop_out = json.loads(capsys.readouterr().out)
    assert stop_out["schedule"]["name"] == "Saved Rec"
    assert stop_out["schedule"]["target_ids"] == [p2["id"]]

    # 6. `moltskin-browser help flow` + `run` heredoc flow helpers
    assert browser_cli.main(["help", "flow"]) == 0
    assert "dry_run_flow" in capsys.readouterr().out
    from moltskin._browser_cli.runner import run_script
    from moltskin._browser_cli.session_social import MoltskinBrowserSession

    with MoltskinClient(agent_source="antigravity") as c:
        sess = MoltskinBrowserSession(c, profile_id=p1["id"])
        run_script(
            """
f = create_flow("HeredocFlow", [{"type": "navigate", "url": "https://example.com"}], profiles=["CliFlow1"])
assert any(x["id"] == f["id"] for x in list_flows())
dr = dry_run_flow(schedule_id=f["id"], profile="CliFlow1")
assert dr["ok"] is True
run_flow(f["id"], profiles=["CliFlow2"])
""",
            sess,
        )
    assert ran_overrides[-1] == [p2["id"]]

    # 7. flow delete
    assert browser_cli.main(["--agent", "antigravity", "flow", "delete", sid]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True


def test_rpa_side_agent_tools_and_confirmation_gates(api, monkeypatch):
    """Built-in Side Agent can create, list, dry-run, and run_now custom_flow schedules with proper safety gates."""
    from moltskin.services.core import agent_tools
    from moltskin.services.core.agent_tools.gates import (
        _is_high_impact_or_publish,
        describe_tool_call,
        is_safe_mode_permitted_tool,
    )

    p_created = api.post("/api/v1/profiles", json={"name": "SideRPAWin"}).json()["data"]
    pid = p_created["id"]

    # 1. create_recurring_schedule with custom_flow + manual + steps + ai_fallback
    created_res = agent_tools.execute_agent_tool(
        "create_recurring_schedule",
        {
            "name": "内置助手签到流",
            "action": "custom_flow",
            "mode": "manual",
            "target_ids": [pid],
            "steps": [{"type": "navigate", "url": "https://example.com"}, {"type": "click", "text": "签到"}],
            "ai_fallback": True,
        },
    )
    sid = created_res["result"]["id"]
    assert created_res["result"]["action"] == "custom_flow"
    assert created_res["result"]["mode"] == "manual"
    assert created_res["result"]["task_config"]["ai_fallback"] is True

    # 2. list_schedules returns steps_count and steps summary
    listed = agent_tools.execute_agent_tool("list_schedules", {})
    found = next(s for s in listed["result"]["schedules"] if s["schedule_id"] == sid)
    assert found["steps_count"] == 2
    assert found["ai_fallback"] is True
    assert len(found["steps"]) == 2

    # 3. dry_run_flow via schedule_id + gate verification
    monkeypatch.setattr(
        flow_engine,
        "dry_run_flow",
        lambda profile_id, steps, **kw: {"ok": True, "profile_id": profile_id, "steps": steps, "summary": "2/2 通过"},
    )
    dry_res = agent_tools.execute_agent_tool("dry_run_flow", {"profile_id": pid, "schedule_id": sid})
    assert dry_res["result"]["ok"] is True
    assert "通过" in dry_res["summary"]

    # Confirmation gates: safe read-only blocks dry_run_flow; publish click triggers high-impact gate
    assert is_safe_mode_permitted_tool("dry_run_flow", {"profile_id": pid}) is False
    assert _is_high_impact_or_publish("dry_run_flow", {"profile_id": pid, "steps": [{"type": "click", "text": "确认发布"}]}) is True
    assert _is_high_impact_or_publish("dry_run_flow", {"profile_id": pid, "steps": [{"type": "click", "text": "展开详情"}]}) is False
    assert _is_high_impact_or_publish("manage_schedule", {"action": "run_now", "schedule_id": sid}) is True
    title, detail, _ = describe_tool_call("dry_run_flow", {"profile_id": pid, "schedule_id": sid})
    assert "试跑网页动作流" in title and sid in detail

    # 4. manage_schedule(action='run_now', target_ids=[pid])
    seen: list[list[str] | None] = []
    monkeypatch.setattr(
        scheduler,
        "run_schedule",
        lambda sch, *, override_profile_ids=None, **kw: (
            seen.append(override_profile_ids) or {"ok": True, "summary": "单窗完成"}
        ),
    )
    run_out = agent_tools.execute_agent_tool(
        "manage_schedule",
        {"action": "run_now", "schedule_id": sid, "target_ids": [pid]},
    )
    assert run_out["result"]["ok"] is True
    assert seen == [[pid]]


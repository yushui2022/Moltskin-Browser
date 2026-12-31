"""Tests for Issue #365: configurable scheduler retries & redacted activity log reader for AI agents."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from moltskin.services.core import (
    agent as side_agent,
    agent_tools_schema,
    db,
    log_redaction,
    main,
    mcp_server,
    scheduler,
    security,
)
from moltskin.services.core.agent_tools import _needs_confirmation, describe_tool_call, execute_agent_tool


@pytest.fixture
def env(data_dir: Path):
    db.init_db()
    now = db.now()
    with db.session() as conn:
        for pid, name in (("pf_a", "美区主号A"), ("pf_b", "美区副号B")):
            conn.execute(
                "INSERT INTO profiles(id, name, status, engine, user_data_dir, created_at, updated_at) "
                "VALUES (?, ?, 'running', 'chromium', ?, ?, ?)",
                (pid, name, pid, now, now),
            )
    client = TestClient(main.app, headers={"Authorization": f"Bearer {security.get_token()}"})
    return client


def _future_local(minutes: int = 30) -> datetime:
    return (datetime.now().astimezone() + timedelta(minutes=minutes)).replace(second=0, microsecond=0)


def _fmt_local(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M")


def _load_schedule(sid: str) -> dict:
    with db.session() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
    return scheduler.load_schedule(row)


# ---------------------------------------------------------------------------
# 1. Scheduler retry engine (model failure, once mode, per-profile isolation)
# ---------------------------------------------------------------------------


def test_once_ai_agent_retries_on_model_failure_and_eventually_succeeds(env, monkeypatch):
    when = _future_local(10)
    created = env.post(
        "/api/v1/schedules",
        json={
            "name": "单次 AI 巡检",
            "action": "ai_agent",
            "mode": "once",
            "target_type": "ids",
            "target_ids": ["pf_a"],
            "task_config": {
                "run_at": _fmt_local(when),
                "agent_prompt": "检查通知页",
                "retry_max_attempts": 2,
                "retry_delay_minutes": 5,
            },
        },
    ).raise_for_status().json()["data"]
    sid = created["id"]
    assert created["task_config"]["retry_max_attempts"] == 2
    assert created["task_config"]["retry_delay_minutes"] == 5

    call_sessions: list[str] = []

    def fake_stream(session_id, user_message, mode, pinned_profile_ids):
        call_sessions.append(session_id)
        if len(call_sessions) == 1:
            yield 'data: {"type": "error", "code": "AGENT_ERROR", "message": "HTTP 502 Bad Gateway: model api timeout"}\n\n'
        elif len(call_sessions) == 2:
            raise RuntimeError("HTTP 429 rate_limit_exceeded from upstream LLM")
        else:
            yield 'data: {"type": "text", "delta": "巡检完成，未发现异常"}\n\n'

    monkeypatch.setattr(side_agent.orchestrator, "stream_user_turn", fake_stream)

    # Attempt 0 (initial trigger) fails due to model error -> MUST stay enabled and schedule retry #1 in +5m.
    t0 = when + timedelta(seconds=10)
    res0 = scheduler.run_schedule(_load_schedule(sid), scheduled_only=True, now=t0)
    assert res0["failed"] == 1
    assert res0["retry_scheduled"] is True
    assert res0["retry_attempt"] == 1
    assert res0["retry_max_attempts"] == 2
    assert "自动重试" in res0["summary"]

    sch1 = _load_schedule(sid)
    assert sch1["enabled"] == 1
    assert sch1["retry_state"]["attempts"] == 1
    assert sch1["retry_state"]["failed_profile_ids"] == ["pf_a"]
    expected_r1 = (t0.astimezone(timezone.utc) + timedelta(minutes=5)).replace(microsecond=0)
    assert datetime.fromisoformat(sch1["retry_state"]["next_at"].replace("Z", "+00:00")) == expected_r1
    # next_run exposes the retry timestamp while enabled
    assert datetime.fromisoformat(scheduler.next_run(sch1, now=t0)).astimezone(timezone.utc) == expected_r1
    assert not scheduler._due(sch1, now=t0 + timedelta(minutes=4))
    assert scheduler._due(sch1, now=t0 + timedelta(minutes=5))

    # Retry #1 fails with direct exception -> schedules retry #2 in +5m
    t1 = t0 + timedelta(minutes=5)
    res1 = scheduler.run_schedule(sch1, scheduled_only=True, now=t1)
    assert res1["failed"] == 1
    assert res1["is_retry"] is True
    assert res1["retry_scheduled"] is True
    assert res1["retry_attempt"] == 2

    sch2 = _load_schedule(sid)
    assert sch2["enabled"] == 1
    assert sch2["retry_state"]["attempts"] == 2

    # Retry #2 succeeds -> clears retry_state and disables completed once schedule
    t2 = t1 + timedelta(minutes=5)
    res2 = scheduler.run_schedule(sch2, scheduled_only=True, now=t2)
    assert res2["ok"] == 1
    assert res2["failed"] == 0
    assert res2["is_retry"] is True
    assert res2["retry_attempt"] == 2
    assert "巡检完成，未发现异常" in res2["summary"]

    sch_done = _load_schedule(sid)
    assert sch_done["enabled"] == 0
    assert sch_done["retry_state"] == {}
    # Each attempt used a unique session_id (version incremented each claim)
    assert len(set(call_sessions)) == 3


def test_once_schedule_exhausts_retries_and_disables(env, monkeypatch):
    when = _future_local(10)
    sid = env.post(
        "/api/v1/schedules",
        json={
            "name": "必然失败的单次任务",
            "action": "ai_agent",
            "mode": "once",
            "target_type": "ids",
            "target_ids": ["pf_a"],
            "task_config": {
                "run_at": _fmt_local(when),
                "agent_prompt": "测试失败",
                "retry_max_attempts": 1,
                "retry_delay_minutes": 3,
            },
        },
    ).raise_for_status().json()["data"]["id"]

    monkeypatch.setattr(
        side_agent.orchestrator,
        "stream_user_turn",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("model provider offline")),
    )

    t0 = when + timedelta(seconds=5)
    res0 = scheduler.run_schedule(_load_schedule(sid), scheduled_only=True, now=t0)
    assert res0["retry_scheduled"] is True
    assert _load_schedule(sid)["enabled"] == 1

    t1 = t0 + timedelta(minutes=3)
    res1 = scheduler.run_schedule(_load_schedule(sid), scheduled_only=True, now=t1)
    assert res1["failed"] == 1
    assert res1.get("retry_scheduled") is None
    assert res1["retry_exhausted"] is True
    assert res1["retry_attempts_used"] == 1

    sch_end = _load_schedule(sid)
    assert sch_end["enabled"] == 0
    assert sch_end["retry_state"] == {}


def test_partial_wave_failure_only_retries_failed_profiles(env, monkeypatch):
    when = _future_local(10)
    sid = env.post(
        "/api/v1/schedules",
        json={
            "name": "双窗部分失败重试",
            "action": "ai_agent",
            "mode": "once",
            "target_type": "ids",
            "target_ids": ["pf_a", "pf_b"],
            "task_config": {
                "run_at": _fmt_local(when),
                "agent_prompt": "巡检",
                "retry_max_attempts": 2,
                "retry_delay_minutes": 4,
            },
        },
    ).raise_for_status().json()["data"]["id"]

    calls: list[str] = []

    def fake_stream(session_id, user_message, mode, pinned_profile_ids):
        pid = pinned_profile_ids[0]
        calls.append(pid)
        if pid == "pf_b" and calls.count("pf_b") == 1:
            yield 'data: {"type": "error", "message": "upstream 503"}\n\n'
            return
        yield 'data: {"type": "text", "delta": "ok"}\n\n'

    monkeypatch.setattr(side_agent.orchestrator, "stream_user_turn", fake_stream)

    t0 = when + timedelta(seconds=5)
    res0 = scheduler.run_schedule(_load_schedule(sid), scheduled_only=True, now=t0)
    assert (res0["ok"], res0["failed"]) == (1, 1)
    assert _load_schedule(sid)["retry_state"]["failed_profile_ids"] == ["pf_b"]

    t1 = t0 + timedelta(minutes=4)
    res1 = scheduler.run_schedule(_load_schedule(sid), scheduled_only=True, now=t1)
    assert (res1["ok"], res1["failed"]) == (1, 0)
    # pf_a ran ONCE (never duplicated); pf_b ran TWICE (initial + retry)
    assert calls.count("pf_a") == 1
    assert calls.count("pf_b") == 2
    assert _load_schedule(sid)["enabled"] == 0
    assert _load_schedule(sid)["retry_state"] == {}


def test_pausing_or_disabling_retry_clears_pending_retry_state(env, monkeypatch):
    sid = env.post(
        "/api/v1/schedules",
        json={
            "name": "每日任务重试清理",
            "action": "ai_agent",
            "mode": "daily",
            "time_of_day": "09:00",
            "target_type": "ids",
            "target_ids": ["pf_a"],
            "task_config": {
                "agent_prompt": "检查",
                "retry_max_attempts": 3,
                "retry_delay_minutes": 10,
            },
        },
    ).raise_for_status().json()["data"]["id"]

    monkeypatch.setattr(
        side_agent.orchestrator,
        "stream_user_turn",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    scheduler.run_schedule(_load_schedule(sid), scheduled_only=False)
    assert _load_schedule(sid)["retry_state"]["attempts"] == 1

    env.patch(f"/api/v1/schedules/{sid}", json={"enabled": False}).raise_for_status()
    assert _load_schedule(sid)["retry_state"] == {}


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"retry_max_attempts": -1},
        {"retry_max_attempts": 11},
        {"retry_max_attempts": True},
        {"retry_max_attempts": "abc"},
        {"retry_delay_minutes": 0},
        {"retry_delay_minutes": 1441},
        {"retry_delay_minutes": False},
    ],
)
def test_api_validates_retry_config_bounds(env, bad_cfg):
    resp = env.post(
        "/api/v1/schedules",
        json={"name": "bad", "action": "launch", "target_type": "ids", "target_ids": ["pf_a"], "task_config": bad_cfg},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_RETRY_CONFIG"


# ---------------------------------------------------------------------------
# 2. AI Agent & MCP permissions to configure schedule retries
# ---------------------------------------------------------------------------


def test_agent_and_mcp_can_configure_schedule_retries(env, monkeypatch):
    when = _fmt_local(_future_local(60))
    created = execute_agent_tool(
        "create_recurring_schedule",
        {
            "name": "AI 创建带重试任务",
            "action": "ai_agent",
            "mode": "once",
            "run_at": when,
            "target_ids": ["pf_a"],
            "agent_prompt": "检查数据",
            "retry_max_attempts": 3,
            "retry_delay_minutes": 7,
        },
    )["result"]
    sid = created["id"]
    assert created["task_config"]["retry_max_attempts"] == 3
    assert created["task_config"]["retry_delay_minutes"] == 7

    listed = execute_agent_tool("list_schedules", {})["result"]["schedules"]
    item = next(s for s in listed if s["schedule_id"] == sid)
    assert item["retry_max_attempts"] == 3
    assert item["retry_delay_minutes"] == 7

    updated = execute_agent_tool(
        "manage_schedule",
        {"action": "update", "schedule_id": sid, "retry_max_attempts": 5, "retry_delay_minutes": 15},
    )["result"]
    assert updated["retry_max_attempts"] == 5
    assert updated["retry_delay_minutes"] == 15

    # MCP create_schedule & update_schedule also forward retry fields
    def fake_mcp_req(method, path, **kwargs):
        resp = env.request(method, f"/api/v1{path}", headers={"X-Moltskin-Agent": "codex"}, **kwargs)
        resp.raise_for_status()
        return resp.json()["data"]

    monkeypatch.setattr(mcp_server, "_request", fake_mcp_req)
    mcp_sch = mcp_server.create_schedule(
        "MCP 重试任务",
        action="launch",
        target_type="ids",
        target_ids=["pf_a"],
        run_at=when,
        retry_max_attempts=4,
        retry_delay_minutes=12,
    )
    assert mcp_sch["task_config"]["retry_max_attempts"] == 4
    assert mcp_sch["task_config"]["retry_delay_minutes"] == 12
    mcp_upd = mcp_server.update_schedule(mcp_sch["id"], retry_max_attempts=2, retry_delay_minutes=6)
    assert mcp_upd["task_config"]["retry_max_attempts"] == 2
    assert mcp_upd["task_config"]["retry_delay_minutes"] == 6


# ---------------------------------------------------------------------------
# 3. Sensitive-data redaction (passwords, keys, cookies, OTPs, URL accounts/tokens)
# ---------------------------------------------------------------------------


def test_log_redaction_masks_all_sensitive_formats_while_preserving_diagnostics():
    raw_detail = {
        "action": "ai_agent",
        "ok": 0,
        "failed": 1,
        "session_id": "sess_9a8b7c6d",
        "cookies": 14,
        "password": "MySuperPassword!99",
        "api_key": "sk-proj-1234567890abcdef123456",
        "cookie_header": "sessionid=abc123secret; auth_token=tok_xyz987",
        "otp_code": "482910",
        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/9f8e7d6c-1234-5678-9abc-def012345678",
        "errors": [
            (
                "HTTP 429 on https://alice:PassWord88@api.provider.com/v1/chat"
                "?access_token=tok_live_secret_999&user=alice_acc&model=deepseek-chat"
                "#id_token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signaturePart12345"
            ),
            "Authorization: Bearer msk_secret_token_abcdef1234567890; Cookie: JSESSIONID=RAWCOOKIE999",
            "短信验证码：654321；Your verification code is 778899；密码：Hunter2Strong",
            'curl -U "proxyuser:proxypass123" -x "198.51.100.10:8080" https://example.com',
            "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE=\n-----END OPENSSH PRIVATE KEY-----",
            "Discord https://discord.com/api/webhooks/123456789/SuperSecretDiscordTokenXYZ failed for bob@example.com",
        ],
    }
    redacted = log_redaction.redact_log_value(raw_detail)
    dumped = json.dumps(redacted, ensure_ascii=False)

    # Zero secret leaks
    for secret in (
        "MySuperPassword!99",
        "sk-proj-1234567890abcdef123456",
        "abc123secret",
        "tok_xyz987",
        "482910",
        "9f8e7d6c-1234-5678-9abc-def012345678",
        "alice:PassWord88",
        "PassWord88",
        "tok_live_secret_999",
        "alice_acc",
        "signaturePart12345",
        "msk_secret_token_abcdef1234567890",
        "RAWCOOKIE999",
        "654321",
        "778899",
        "Hunter2Strong",
        "proxyuser:proxypass123",
        "b3BlbnNzaC1rZXktdjE=",
        "SuperSecretDiscordTokenXYZ",
        "bob@example.com",
    ):
        assert secret not in dumped, f"Secret leaked after redaction: {secret!r}"

    # Useful diagnostic metadata is preserved intact!
    assert redacted["session_id"] == "sess_9a8b7c6d"
    assert redacted["cookies"] == 14
    assert "HTTP 429" in dumped
    assert "api.provider.com/v1/chat" in dumped
    assert "model=deepseek-chat" in dumped
    assert "open.feishu.cn/open-apis/bot/v2/hook/[REDACTED_TOKEN]" in redacted["webhook_url"]
    assert "198.51.100.10:8080" in dumped
    assert "discord.com/api/webhooks/123456789/[REDACTED_TOKEN]" in dumped


# ---------------------------------------------------------------------------
# 4. Side Agent `read_activity_logs`, REST `/api/v1/logs`, and MCP `list_activity_logs`
# ---------------------------------------------------------------------------


def test_side_agent_read_activity_logs_tool_is_read_only_and_redacts_details(env):
    assert "read_activity_logs" in agent_tools_schema.READ_ONLY_TOOLS
    assert _needs_confirmation("confirm_publish", "read_activity_logs", {}, set()) is None
    assert _needs_confirmation("confirm_account", "read_activity_logs", {}, set()) is None
    assert describe_tool_call("read_activity_logs", {"action": "schedule", "only_errors": True})[0] == "读取操作日志"

    when = _fmt_local(_future_local(30))
    sid = env.post(
        "/api/v1/schedules",
        json={
            "name": "高敏测试任务",
            "action": "launch",
            "mode": "once",
            "target_type": "ids",
            "target_ids": ["pf_a"],
            "task_config": {"run_at": when},
        },
    ).raise_for_status().json()["data"]["id"]

    db.log(
        "schedule.run",
        sid,
        {
            "schedule_name": "高敏测试任务",
            "action": "ai_agent",
            "ok": 0,
            "failed": 1,
            "errors": [
                "模型请求失败 401: Authorization: Bearer sk-ant-secretkey123456789 "
                "url=https://admin:SecretPass99@llm.example.com/v1?api_key=RAWKEY999 验证码：135790"
            ],
        },
    )
    db.log("profile.launch", "pf_a", {"session_id": "sess_ok_01", "ok": True})

    out = execute_agent_tool(
        "read_activity_logs",
        {"action": "schedule.run", "target_id": sid, "only_errors": True, "limit": 10},
    )
    res = out["result"]
    assert res["redacted"] is True
    assert res["count"] == 1
    entry = res["logs"][0]
    assert entry["target_id"] == sid
    assert entry["target_name"] == "高敏测试任务"
    assert entry["detail"]["failed"] == 1
    err_str = entry["detail"]["errors"][0]
    assert "401" in err_str
    assert "llm.example.com/v1" in err_str
    for leaked in ("sk-ant-secretkey123456789", "SecretPass99", "RAWKEY999", "135790"):
        assert leaked not in err_str


def test_rest_logs_enforces_redaction_and_protected_profile_filtering_for_external_ai(env, monkeypatch):
    db.log(
        "profile.error",
        "pf_a",
        {"error": "cookie failed Cookie: sessionid=raw_cookie_val; token=tok_abc123456"},
    )
    db.log(
        "profile.error",
        "pf_b",
        {"error": "protected window error password=ProtectedPass123"},
    )
    # Mark pf_b as AI-protected
    db.set_setting("ai_blocked_profile_ids", ["pf_b"])

    # External AI caller tries to disable redaction (`redact=false`) -> server MUST force redaction & hide pf_b
    ext_resp = env.get(
        "/api/v1/logs",
        params={"redact": "false", "only_errors": "true"},
        headers={"X-Moltskin-Agent": "codex"},
    )
    ext_resp.raise_for_status()
    assert ext_resp.headers.get("X-Logs-Redacted") == "1"
    rows = ext_resp.json()["data"]
    assert [r["target_id"] for r in rows] == ["pf_a"]
    assert "raw_cookie_val" not in rows[0]["detail"]
    assert "tok_abc123456" not in rows[0]["detail"]
    assert "ProtectedPass123" not in json.dumps(rows)

    # MCP wrapper returns redacted logs cleanly
    def fake_mcp_req(method, path, **kwargs):
        resp = env.request(method, f"/api/v1{path}", headers={"X-Moltskin-Agent": "codex"}, **kwargs)
        resp.raise_for_status()
        return resp.json()["data"]

    monkeypatch.setattr(mcp_server, "_request", fake_mcp_req)
    mcp_rows = mcp_server.list_activity_logs(action="profile.error", only_errors=True)
    assert len(mcp_rows) == 1
    assert "raw_cookie_val" not in mcp_rows[0]["detail"]


def test_db_migration_adds_retry_state_column_idempotently(data_dir: Path):
    db.init_db()
    with db.session() as conn:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(schedules)")}
        assert "retry_state" in cols
        # Simulate pre-upgrade DB by recreating schedules without retry_state and resetting schema signature
        conn.execute("DROP TABLE schedules")
        conn.execute(
            """
            CREATE TABLE schedules (
              id               TEXT PRIMARY KEY,
              name             TEXT NOT NULL,
              action           TEXT NOT NULL CHECK (action IN ('launch','stop','hibernate','warmup','social_warmup','custom_flow','ai_agent','proxy_check')),
              mode             TEXT NOT NULL DEFAULT 'daily',
              interval_minutes INTEGER NOT NULL DEFAULT 60,
              warmup_preset    TEXT NOT NULL DEFAULT 'social_global',
              time_of_day      TEXT NOT NULL,
              weekdays         TEXT NOT NULL DEFAULT '[1,2,3,4,5,6,7]',
              target_type      TEXT NOT NULL DEFAULT 'all',
              target_ids       TEXT NOT NULL DEFAULT '[]',
              task_config      TEXT NOT NULL DEFAULT '{}',
              permissions      TEXT NOT NULL DEFAULT '{}',
              enabled          INTEGER NOT NULL DEFAULT 1,
              last_run_at      TEXT,
              last_result      TEXT,
              version          INTEGER NOT NULL DEFAULT 1,
              run_owner        INTEGER NOT NULL DEFAULT 0,
              created_at       TEXT NOT NULL,
              updated_at       TEXT NOT NULL
            )
            """
        )
        conn.execute("DELETE FROM settings WHERE key='schema_signature'")
    db.init_db()
    with db.session() as conn:
        cols_after = {row["name"] for row in conn.execute("PRAGMA table_info(schedules)")}
        assert "retry_state" in cols_after

"""Tests for Issue #408: awaiting-approval schedule outcomes and retry duplicate-check hint."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import time as _time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from moltskin.services.core import (
    agent as side_agent,
    db,
    launcher,
    main,
    memory_governor,
    scheduler,
    security,
    webhooks,
)

PROFILES = (("pf_a", "美区主号A"), ("pf_b", "美区副号B"), ("pf_c", "美区副号C"))
PROMPT = "检查收件箱并回复"


@pytest.fixture
def env(data_dir: Path, monkeypatch):
    db.init_db()
    now = db.now()
    with db.session() as conn:
        for pid, name in PROFILES:
            conn.execute(
                "INSERT INTO profiles(id, name, status, engine, user_data_dir, created_at, updated_at) "
                "VALUES (?, ?, 'running', 'chromium', ?, ?, ?)",
                (pid, name, pid, now, now),
            )
    clock = SimpleNamespace(time=_time.time, sleep=lambda _s: None)
    monkeypatch.setattr(scheduler, "time", clock)
    client = TestClient(main.app, headers={"Authorization": f"Bearer {security.get_token()}"})
    yield client
    client.close()


def _future_local(minutes: int = 30) -> datetime:
    return (datetime.now().astimezone() + timedelta(minutes=minutes)).replace(second=0, microsecond=0)


def _fmt_local(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M")


def _load(sid: str) -> dict:
    with db.session() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
    schedule = scheduler.load_schedule(row)
    if isinstance(schedule.get("last_result"), str):
        schedule["last_result"] = json.loads(schedule["last_result"])
    return schedule


def _create(
    client: TestClient,
    *,
    target_ids: list[str],
    mode: str = "daily",
    run_at: str | None = None,
    retry_max: int = 2,
    retry_delay: int = 5,
    prompt: str = PROMPT,
    post_action: str = "stop",
    publish: bool = False,
    webhook_url: str | None = None,
) -> dict:
    cfg: dict = {
        "agent_prompt": prompt,
        "retry_max_attempts": retry_max,
        "retry_delay_minutes": retry_delay,
        "post_action": post_action,
    }
    if run_at is not None:
        cfg["run_at"] = run_at
    if webhook_url is not None:
        cfg["webhook_url"] = webhook_url
    resp = client.post(
        "/api/v1/schedules",
        json={
            "name": "定时 AI 任务",
            "action": "ai_agent",
            "mode": mode,
            "time_of_day": "09:00",
            "target_type": "ids",
            "target_ids": target_ids,
            "task_config": cfg,
            "permissions": {
                "window_lifecycle": True,
                "page_read": True,
                "interact": True,
                "publish": publish,
                "respect_ip_guard": True,
            },
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


def _install_stream(monkeypatch, handler):
    """Mock orchestrator.stream_user_turn and record every call's arguments."""
    calls: list[dict] = []
    counts: dict[str, int] = {}

    def fake_stream(*, session_id, user_message, mode, pinned_profile_ids, **_kwargs):
        pid = pinned_profile_ids[0]
        idx = counts.get(pid, 0) + 1
        counts[pid] = idx
        calls.append(
            {
                "session_id": session_id,
                "pid": pid,
                "user_message": user_message,
                "mode": mode,
                "index": idx,
            }
        )
        for ev in handler(pid, user_message, mode, idx):
            yield ev if isinstance(ev, str) else f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

    monkeypatch.setattr(side_agent.orchestrator, "stream_user_turn", fake_stream)
    return calls


def _log_rows(sid: str, action: str = "schedule.run") -> list[dict]:
    with db.session() as conn:
        rows = conn.execute(
            "SELECT detail FROM logs WHERE action=? AND target_id=? ORDER BY id",
            (action, sid),
        ).fetchall()
    return [json.loads(r["detail"]) for r in rows]


def _recorded_profile_ids(sid: str) -> list[str]:
    with db.session() as conn:
        rows = conn.execute(
            "SELECT profile_id FROM schedule_profile_runs WHERE schedule_id=? ORDER BY profile_id",
            (sid,),
        ).fetchall()
    return [str(r["profile_id"]) for r in rows]


@pytest.mark.parametrize(
    "paused_event",
    [
        {"type": "confirm_required", "confirm_id": "cf_1", "confirm_kind": "publish", "actions": []},
        {"type": "done", "awaiting_confirm": True},
    ],
)
def test_ai_agent_pause_is_awaiting_approval_not_ok_or_failed(env, monkeypatch, paused_event):
    when = _future_local(10)
    created = _create(
        env,
        target_ids=["pf_a"],
        mode="once",
        run_at=_fmt_local(when),
        retry_max=2,
        retry_delay=5,
    )
    with db.session() as conn:
        conn.execute("UPDATE profiles SET status='stopped' WHERE id='pf_a'")
    launches: list[tuple] = []
    stops: list[str] = []
    monkeypatch.setattr(launcher, "launch", lambda *a, **kw: (launches.append((a, kw)) or {"session_id": "tmp"}))
    monkeypatch.setattr(launcher, "stop_profile", lambda pid, *a, **kw: stops.append(pid))

    def handler(pid, _msg, _mode, _idx):
        events = [{"type": "delta", "content": "准备发布"}, paused_event]
        if paused_event.get("type") == "confirm_required":
            events.append({"type": "done", "awaiting_confirm": False})
        return events

    calls = _install_stream(monkeypatch, handler)

    t0 = when + timedelta(seconds=5)
    res = scheduler.run_schedule(_load(created["id"]), scheduled_only=True, now=t0)

    assert (res["ok"], res["failed"], res["skipped"]) == (0, 0, 0)
    assert res["awaiting_approval"] == 1
    assert res["awaiting_approval_profiles"] == [{"id": "pf_a", "name": "美区主号A"}]
    assert "暂停待人工审批" in res["summary"]
    assert "美区主号A" in res["summary"]
    assert res["errors"] == []
    assert "failed_profile_ids" not in res
    assert res.get("retry_scheduled") is None
    assert res.get("retry_next_at") is None

    # Paused window is launched but never post-action closed/hibernated, and the lease is released.
    assert len(launches) == 1 and launches[0][1]["temporary_headless"] is True
    assert stops == []
    assert not memory_governor.has_active_lease("pf_a")

    assert len(calls) == 1
    assert calls[0]["mode"] == "confirm_publish"
    assert "自动重试提示" not in calls[0]["user_message"]
    assert "针对窗口「美区主号A」执行定时任务：检查收件箱并回复" in calls[0]["user_message"]

    sch = _load(created["id"])
    assert sch["retry_state"] == {}
    assert sch["enabled"] == 0  # once consumed: awaiting approval is not retried
    assert sch["last_result"]["awaiting_approval"] == 1
    assert _recorded_profile_ids(created["id"]) == ["pf_a"]
    log_detail = _log_rows(created["id"])[-1]
    assert log_detail["awaiting_approval"] == 1
    assert log_detail["ok"] == 0 and log_detail["failed"] == 0
    assert "暂停待人工审批" in log_detail["summary"]


def test_ai_agent_normal_completion_stays_ok_and_closes_temporary_window(env, monkeypatch):
    created = _create(env, target_ids=["pf_a"], mode="daily", post_action="stop")
    with db.session() as conn:
        conn.execute("UPDATE profiles SET status='stopped' WHERE id='pf_a'")
    launches: list[str] = []
    stops: list[str] = []
    monkeypatch.setattr(launcher, "launch", lambda pid, *a, **kw: (launches.append(pid) or {"session_id": "tmp"}))
    monkeypatch.setattr(launcher, "stop_profile", lambda pid, *a, **kw: stops.append(pid))
    calls = _install_stream(
        monkeypatch,
        lambda *_a: [
            {"type": "delta", "content": "巡检完成，无未读异常"},
            {"type": "done", "awaiting_confirm": False},
        ],
    )

    res = env.post(f"/api/v1/schedules/{created['id']}/run").raise_for_status().json()["data"]

    assert (res["ok"], res["failed"], res["awaiting_approval"]) == (1, 0, 0)
    assert "awaiting_approval_profiles" not in res
    assert "巡检完成，无未读异常" in res["summary"]
    assert res.get("retry_scheduled") is None
    assert launches == ["pf_a"]
    assert stops == ["pf_a"]
    assert len(calls) == 1 and "自动重试提示" not in calls[0]["user_message"]
    sch = _load(created["id"])
    assert sch["enabled"] == 1 and sch["retry_state"] == {}
    assert sch["last_result"]["ok"] == 1 and sch["last_result"]["awaiting_approval"] == 0


def test_daily_awaiting_approval_only_stays_enabled_without_retry_state(env, monkeypatch):
    created = _create(env, target_ids=["pf_a"], mode="daily", retry_max=3, retry_delay=5)
    calls = _install_stream(monkeypatch, lambda *_a: [{"type": "confirm_required", "confirm_kind": "publish"}])

    res = env.post(f"/api/v1/schedules/{created['id']}/run").raise_for_status().json()["data"]

    assert (res["ok"], res["failed"], res["awaiting_approval"]) == (0, 0, 1)
    assert res.get("retry_scheduled") is None
    assert res.get("retry_next_at") is None
    assert res["awaiting_approval_profiles"] == [{"id": "pf_a", "name": "美区主号A"}]
    assert len(calls) == 1
    sch = _load(created["id"])
    assert sch["enabled"] == 1
    assert sch["retry_state"] == {}
    assert sch["last_result"]["awaiting_approval"] == 1
    assert scheduler.next_run(sch, now=datetime.now().astimezone()) is not None


def test_mixed_outcomes_count_separately_and_only_failed_profiles_retry_with_hint(env, monkeypatch):
    when = _future_local(10)
    created = _create(
        env,
        target_ids=["pf_a", "pf_b", "pf_c"],
        mode="once",
        run_at=_fmt_local(when),
        retry_max=2,
        retry_delay=4,
    )

    def handler(pid, _msg, _mode, idx):
        if pid == "pf_c":
            if idx <= 2:
                return [{"type": "error", "message": f"upstream 503 attempt {idx}"}]
            return [{"type": "delta", "content": "重试完成"}]
        if pid == "pf_b":
            return [{"type": "confirm_required", "confirm_kind": "publish"}]
        return [{"type": "delta", "content": "主号完成"}]

    calls = _install_stream(monkeypatch, handler)

    t0 = when + timedelta(seconds=5)
    res0 = scheduler.run_schedule(_load(created["id"]), scheduled_only=True, now=t0)

    assert (res0["ok"], res0["failed"], res0["awaiting_approval"], res0["skipped"]) == (1, 1, 1, 0)
    assert res0["awaiting_approval_profiles"] == [{"id": "pf_b", "name": "美区副号B"}]
    assert res0["failed_profile_ids"] == ["pf_c"]
    assert len(res0["errors"]) == 1 and "upstream 503 attempt 1" in res0["errors"][0]
    assert "主号完成" in res0["summary"]
    assert "暂停待人工审批" in res0["summary"]
    assert "美区副号B" in res0["summary"]
    assert "自动重试" in res0["summary"]
    assert res0["retry_scheduled"] is True
    assert res0["retry_attempt"] == 1
    assert res0["retry_max_attempts"] == 2

    sch0 = _load(created["id"])
    assert sch0["enabled"] == 1
    assert sch0["retry_state"]["attempts"] == 1
    assert sch0["retry_state"]["failed_profile_ids"] == ["pf_c"]
    assert _recorded_profile_ids(created["id"]) == ["pf_a", "pf_b"]

    first_messages = {c["pid"]: c["user_message"] for c in calls}
    assert set(first_messages) == {"pf_a", "pf_b", "pf_c"}
    for msg in first_messages.values():
        assert "自动重试提示" not in msg
        assert f"执行定时任务：{PROMPT}" in msg

    # Retry #1: only pf_c is re-run; pf_a (ok) and pf_b (awaiting approval) are never re-run.
    t1 = t0 + timedelta(minutes=4)
    res1 = scheduler.run_schedule(_load(created["id"]), scheduled_only=True, now=t1)
    assert (res1["ok"], res1["failed"], res1["awaiting_approval"]) == (0, 1, 0)
    assert "awaiting_approval_profiles" not in res1
    assert res1["failed_profile_ids"] == ["pf_c"]
    assert res1["is_retry"] is True
    assert res1["retry_scheduled"] is True
    assert res1["retry_attempt"] == 2
    pf_c_calls = [c for c in calls if c["pid"] == "pf_c"]
    assert [c["index"] for c in pf_c_calls] == [1, 2]
    retry1_msg = pf_c_calls[1]["user_message"]
    assert retry1_msg.startswith("【自动重试提示：当前为第 1 次失败重试，")
    assert "执行写入/提交/发帖动作前请先检查页面当前状态是否已在上一轮完成，避免重复操作】" in retry1_msg
    assert f"针对窗口「美区副号C」执行定时任务：{PROMPT}" in retry1_msg
    assert [c["pid"] for c in calls].count("pf_a") == 1
    assert [c["pid"] for c in calls].count("pf_b") == 1
    assert _load(created["id"])["retry_state"]["attempts"] == 2

    # Retry #2: pf_c succeeds with attempt 2 hint and finishes the once schedule.
    t2 = t1 + timedelta(minutes=4)
    res2 = scheduler.run_schedule(_load(created["id"]), scheduled_only=True, now=t2)
    assert (res2["ok"], res2["failed"], res2["awaiting_approval"]) == (1, 0, 0)
    assert "awaiting_approval_profiles" not in res2
    assert "重试完成" in res2["summary"]
    assert res2["is_retry"] is True
    assert res2["retry_attempt"] == 2
    assert res2.get("retry_scheduled") is None
    pf_c_calls = [c for c in calls if c["pid"] == "pf_c"]
    assert [c["index"] for c in pf_c_calls] == [1, 2, 3]
    assert pf_c_calls[2]["user_message"].startswith("【自动重试提示：当前为第 2 次失败重试，")
    assert [c["pid"] for c in calls].count("pf_a") == 1
    assert [c["pid"] for c in calls].count("pf_b") == 1
    assert [c["pid"] for c in calls].count("pf_c") == 3
    sch_done = _load(created["id"])
    assert sch_done["enabled"] == 0
    assert sch_done["retry_state"] == {}
    assert _recorded_profile_ids(created["id"]) == ["pf_a", "pf_b", "pf_c"]


def test_awaiting_approval_on_failure_retry_wave_ends_retries_without_rerun(env, monkeypatch):
    when = _future_local(10)
    created = _create(
        env,
        target_ids=["pf_a"],
        mode="once",
        run_at=_fmt_local(when),
        retry_max=3,
        retry_delay=4,
    )

    def handler(_pid, _msg, _mode, idx):
        if idx == 1:
            return [{"type": "error", "message": "upstream timeout"}]
        return [{"type": "confirm_required", "confirm_kind": "publish"}]

    calls = _install_stream(monkeypatch, handler)

    t0 = when + timedelta(seconds=5)
    res0 = scheduler.run_schedule(_load(created["id"]), scheduled_only=True, now=t0)
    assert (res0["ok"], res0["failed"], res0["awaiting_approval"]) == (0, 1, 0)
    assert res0["retry_scheduled"] is True
    assert _load(created["id"])["retry_state"]["failed_profile_ids"] == ["pf_a"]

    t1 = t0 + timedelta(minutes=4)
    res1 = scheduler.run_schedule(_load(created["id"]), scheduled_only=True, now=t1)
    assert (res1["ok"], res1["failed"], res1["awaiting_approval"]) == (0, 0, 1)
    assert res1["awaiting_approval_profiles"] == [{"id": "pf_a", "name": "美区主号A"}]
    assert res1["is_retry"] is True
    assert res1.get("retry_scheduled") is None
    assert res1.get("retry_exhausted") is None
    assert "暂停待人工审批" in res1["summary"]
    assert len(calls) == 2
    assert calls[1]["user_message"].startswith("【自动重试提示：当前为第 1 次失败重试，")
    sch = _load(created["id"])
    assert sch["enabled"] == 0
    assert sch["retry_state"] == {}
    assert _recorded_profile_ids(created["id"]) == ["pf_a"]


def test_busy_retry_round_awaiting_approval_is_not_counted_as_failure(env, monkeypatch):
    created = _create(env, target_ids=["pf_a", "pf_b"], mode="daily", retry_max=2, retry_delay=5)
    ordered = scheduler.resolve_profiles(created)
    assert [p["id"] for p in ordered] == ["pf_a", "pf_b"]

    lease = memory_governor.acquire_lease("pf_a", "foreign-holder")

    def handler(pid, _msg, _mode, _idx):
        if pid == "pf_b":
            alive = memory_governor.release_lease("pf_a", owner=lease)
            assert alive is True
            return [{"type": "delta", "content": "副号完成"}]
        return [{"type": "confirm_required", "confirm_kind": "publish"}]

    calls = _install_stream(monkeypatch, handler)
    try:
        res = env.post(f"/api/v1/schedules/{created['id']}/run").raise_for_status().json()["data"]
    finally:
        memory_governor.release_lease("pf_a", owner=lease)

    assert (res["ok"], res["failed"], res["awaiting_approval"]) == (1, 0, 1)
    assert "retried_busy_ok" not in res  # pf_a was busy first, then paused awaiting approval
    assert res["awaiting_approval_profiles"] == [{"id": "pf_a", "name": "美区主号A"}]
    assert "busy" not in res
    assert "failed_profile_ids" not in res
    assert res.get("retry_scheduled") is None
    assert [c["pid"] for c in calls] == ["pf_b", "pf_a"]
    assert all("自动重试提示" not in c["user_message"] for c in calls)
    sch = _load(created["id"])
    assert sch["retry_state"] == {}
    assert _recorded_profile_ids(created["id"]) == ["pf_a", "pf_b"]


def test_awaiting_approval_summary_reaches_generic_and_im_webhooks(env, monkeypatch):
    posted: list[tuple] = []
    im_sent: list[dict] = []
    monkeypatch.setattr(webhooks, "validate_webhook_url", lambda url, **_kw: url)
    monkeypatch.setattr(
        scheduler.httpx,
        "post",
        lambda url, **kw: (posted.append((url, kw)) or SimpleNamespace(status_code=200)),
    )
    monkeypatch.setattr(
        webhooks,
        "send_webhook",
        lambda url, title, message, **kw: (
            im_sent.append({"url": url, "title": title, "message": message, **kw}) or (True, "HTTP 200")
        ),
    )
    _install_stream(monkeypatch, lambda *_a: [{"type": "confirm_required", "confirm_kind": "publish"}])

    generic = _create(
        env,
        target_ids=["pf_a"],
        mode="daily",
        webhook_url="https://hooks.example.test/generic",
    )
    res = env.post(f"/api/v1/schedules/{generic['id']}/run").raise_for_status().json()["data"]
    assert res["awaiting_approval"] == 1
    assert len(posted) == 1
    payload = posted[0][1]["json"]
    assert payload["schedule_id"] == generic["id"]
    result = payload["result"]
    assert (result["ok"], result["failed"], result["awaiting_approval"]) == (0, 0, 1)
    assert result["awaiting_approval_profiles"] == [{"id": "pf_a", "name": "美区主号A"}]
    assert "暂停待人工审批" in result["summary"]
    assert result.get("retry_scheduled") is None

    im = _create(
        env,
        target_ids=["pf_b"],
        mode="daily",
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/demo",
    )
    res_im = env.post(f"/api/v1/schedules/{im['id']}/run").raise_for_status().json()["data"]
    assert res_im["awaiting_approval"] == 1
    assert len(im_sent) == 1
    sent = im_sent[0]
    assert sent["event"] == "moltskin.schedule"
    assert "待人工审批" in sent["title"]
    assert "暂停待人工审批" in sent["message"]
    assert sent["extra"]["awaiting_approval"] == 1
    assert sent["extra"]["awaiting_approval_profiles"] == [{"id": "pf_b", "name": "美区副号B"}]
    assert sent["extra"]["ok"] == 0 and sent["extra"]["failed"] == 0

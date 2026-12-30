"""Regression tests for Issue #309: proxy/environment timezone-aware scheduled tasks."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from moltskin.services.core import db, scheduler, security
from moltskin.services.core.main import app


def _seed_profile_with_proxy(
    pid: str,
    name: str,
    *,
    proxy_id: str | None = None,
    proxy_tz: str | None = None,
    proxy_country: str | None = None,
    browser_tz: str = "",
) -> None:
    now = db.now()
    with db.session() as conn:
        if proxy_id:
            conn.execute(
                "INSERT INTO proxies(id, name, protocol, host, port, country, timezone, status, created_at, updated_at) "
                "VALUES (?, ?, 'http', '198.51.100.1', 8080, ?, ?, 'ok', ?, ?)",
                (proxy_id, f"px-{pid}", proxy_country, proxy_tz, now, now),
            )
        conn.execute(
            "INSERT INTO profiles(id, name, proxy_id, os, engine, browser_timezone, user_data_dir, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'native', 'chromium', ?, ?, 'ready', ?, ?)",
            (pid, name, proxy_id, browser_tz, f"/tmp/{pid}", now, now),
        )


def test_profile_timezone_resolution_priority(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    _seed_profile_with_proxy("pf_uk", "UK Win", proxy_id="px_uk", proxy_tz="Europe/London", proxy_country="GB", browser_tz="Asia/Shanghai")
    _seed_profile_with_proxy("pf_jp", "JP Win", proxy_id="px_jp", proxy_tz=None, proxy_country="JP", browser_tz="America/New_York")
    _seed_profile_with_proxy("pf_br", "BrowserTZ Win", browser_tz="America/Los_Angeles")
    _seed_profile_with_proxy("pf_none", "NoTZ Win")

    profs = {p["id"]: p for p in scheduler.resolve_profiles({"target_type": "all", "target_ids": []})}
    assert scheduler.profile_timezone_name(profs["pf_uk"]) == "Europe/London"
    assert scheduler.profile_timezone_name(profs["pf_jp"]) == "Asia/Tokyo"
    assert scheduler.profile_timezone_name(profs["pf_br"]) == "America/Los_Angeles"
    assert scheduler.profile_timezone_name(profs["pf_none"]) == ""


def test_proxy_timezone_mode_triggers_each_window_at_its_own_local_time(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    _seed_profile_with_proxy("pf_uk", "London Win", proxy_id="px_uk", proxy_tz="Europe/London", proxy_country="GB")
    _seed_profile_with_proxy("pf_la", "LA Win", proxy_id="px_la", proxy_tz="America/Los_Angeles", proxy_country="US")

    ran_profiles: list[str] = []

    def _fake_action(schedule, profile, cfg, perms, lease):
        ran_profiles.append(profile["id"])
        return "ok"

    prev_handler = scheduler._PLUGIN_ACTIONS.get("social_warmup")
    scheduler.register_action("social_warmup", _fake_action)
    try:
        tok = security.get_token()
        with TestClient(app, headers={"Authorization": f"Bearer {tok}"}) as client:
            r = client.post(
                "/api/v1/schedules",
                json={
                    "name": "Morning Warmup by Proxy TZ",
                    "action": "social_warmup",
                    "mode": "daily",
                    "time_of_day": "09:00",
                    "weekdays": [1, 2, 3, 4, 5, 6, 7],
                    "target_type": "ids",
                    "target_ids": ["pf_uk", "pf_la"],
                    "task_config": {
                        "timezone_mode": "proxy",
                        "jitter_minutes": 0,
                        "stagger_seconds": 0,
                    },
                },
            )
            assert r.status_code == 201, r.text
            sched_id = r.json()["data"]["id"]

        def _load():
            with db.session() as conn:
                return scheduler.load_schedule(conn.execute("SELECT * FROM schedules WHERE id=?", (sched_id,)).fetchone())

        # 1) 2026-07-01 08:02 UTC == 09:02 Europe/London (BST, UTC+1!) == 01:02 America/Los_Angeles (PDT, UTC-7)
        # Only London window is due!
        t_london = datetime(2026, 7, 1, 8, 2, tzinfo=timezone.utc)
        assert scheduler._due(_load(), now=t_london) is True
        res1 = scheduler.run_schedule(_load(), scheduled_only=True, now=t_london)
        assert res1["ok"] == 1
        assert ran_profiles == ["pf_uk"]

        # 2) Same minute tick again -> London already ran, LA not due yet -> _due is False!
        assert scheduler._due(_load(), now=datetime(2026, 7, 1, 8, 4, tzinfo=timezone.utc)) is False

        # 3) 2026-07-01 16:02 UTC == 17:02 Europe/London == 09:02 America/Los_Angeles (PDT, UTC-7!)
        # Now LA window is due and runs cleanly even though London already ran earlier today!
        t_la = datetime(2026, 7, 1, 16, 2, tzinfo=timezone.utc)
        assert scheduler._due(_load(), now=t_la) is True
        res2 = scheduler.run_schedule(_load(), scheduled_only=True, now=t_la)
        assert res2["ok"] == 1
        assert ran_profiles == ["pf_uk", "pf_la"]

        # 4) Same minute again -> both ran today -> False!
        assert scheduler._due(_load(), now=datetime(2026, 7, 1, 16, 4, tzinfo=timezone.utc)) is False
    finally:
        if prev_handler is not None:
            scheduler.register_action("social_warmup", prev_handler)
        else:
            scheduler.unregister_action("social_warmup")


def test_custom_timezone_mode_and_next_run_and_validation(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    tok = security.get_token()
    with TestClient(app, headers={"Authorization": f"Bearer {tok}"}) as client:
        # Invalid timezone rejected with 422
        r_bad = client.post(
            "/api/v1/schedules",
            json={
                "name": "Bad TZ",
                "action": "launch",
                "mode": "daily",
                "time_of_day": "09:00",
                "target_type": "all",
                "target_ids": [],
                "task_config": {"timezone_mode": "custom", "timezone": "Not/A_Real_Zone"},
            },
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["error"]["code"] == "INVALID_TIMEZONE"

        # Valid custom timezone America/New_York
        r_ok = client.post(
            "/api/v1/schedules",
            json={
                "name": "NY Morning",
                "action": "launch",
                "mode": "daily",
                "time_of_day": "09:00",
                "target_type": "all",
                "target_ids": [],
                "task_config": {"timezone_mode": "custom", "timezone": "America/New_York"},
            },
        )
        assert r_ok.status_code == 201, r_ok.text
        sched = r_ok.json()["data"]
        assert sched["task_config"]["timezone_mode"] == "custom"
        assert sched["task_config"]["timezone"] == "America/New_York"

    # In winter (EST = UTC-5), 2026-12-30 14:03 UTC == 09:03 America/New_York -> due!
    t_ny_winter = datetime(2026, 12, 30, 14, 3, tzinfo=timezone.utc)
    assert scheduler._due(sched, now=t_ny_winter) is True

    # Before 09:00 NY (13:00 UTC == 08:00 EST), next_run returns 09:00-05:00
    nxt = scheduler.next_run(sched, now=datetime(2026, 12, 30, 13, 0, tzinfo=timezone.utc))
    assert nxt is not None
    nxt_dt = datetime.fromisoformat(nxt)
    assert nxt_dt == datetime(2026, 12, 30, 9, 0, tzinfo=ZoneInfo("America/New_York"))


def test_proxy_timezone_once_schedule_waits_for_all_timezones_before_disabling(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    _seed_profile_with_proxy("pf_jp", "Tokyo Win", proxy_id="px_jp", proxy_tz="Asia/Tokyo")
    _seed_profile_with_proxy("pf_uk", "London Win", proxy_id="px_uk", proxy_tz="Europe/London")

    ran: list[str] = []
    prev_handler = scheduler._PLUGIN_ACTIONS.get("social_warmup")
    scheduler.register_action("social_warmup", lambda s, p, c, pe, l: (ran.append(p["id"]) or "ok"))
    try:
        tok = security.get_token()
        with TestClient(app, headers={"Authorization": f"Bearer {tok}"}) as client:
            r = client.post(
                "/api/v1/schedules",
                json={
                    "name": "One-shot local 10:00",
                    "action": "social_warmup",
                    "mode": "once",
                    "time_of_day": "10:00",
                    "target_type": "ids",
                    "target_ids": ["pf_jp", "pf_uk"],
                    "task_config": {
                        "run_at": "2026-12-30T10:00",
                        "timezone_mode": "proxy",
                        "stagger_seconds": 0,
                    },
                },
            )
            assert r.status_code == 201
            sid = r.json()["data"]["id"]

        def _load():
            with db.session() as conn:
                return scheduler.load_schedule(conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone())

        # 2026-12-30 01:05 UTC == 10:05 Asia/Tokyo -> Tokyo runs, schedule MUST stay enabled for London!
        scheduler.run_schedule(_load(), scheduled_only=True, now=datetime(2026, 12, 30, 1, 5, tzinfo=timezone.utc))
        assert ran == ["pf_jp"]
        assert _load()["enabled"] == 1

        # 2026-12-30 10:05 UTC == 10:05 Europe/London -> London runs, NOW all targets done -> auto-disabled!
        scheduler.run_schedule(_load(), scheduled_only=True, now=datetime(2026, 12, 30, 10, 5, tzinfo=timezone.utc))
        assert ran == ["pf_jp", "pf_uk"]
        assert _load()["enabled"] == 0
    finally:
        if prev_handler is not None:
            scheduler.register_action("social_warmup", prev_handler)
        else:
            scheduler.unregister_action("social_warmup")

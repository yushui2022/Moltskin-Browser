"""Regression tests for Issue #308: multi-platform warmup plans per profile without overwriting."""

from __future__ import annotations

import sqlite3

import pytest

from moltskin.plugins.social import moltskin_extension
from moltskin.services.core import db, social_ops


def _create_profile(pid: str = "pf_multi_1", name: str = "Multi Social Win") -> None:
    now = db.now()
    with db.session() as conn:
        conn.execute(
            "INSERT INTO profiles(id, name, os, engine, social_platform, user_data_dir, status, created_at, updated_at) "
            "VALUES (?, ?, 'native', 'chromium', 'tiktok,instagram,x', ?, 'ready', ?, ?)",
            (pid, name, f"/tmp/{pid}", now, now),
        )


def test_single_profile_supports_multiple_warmup_templates_without_overwrite(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    _create_profile("pf_m1", "MultiWin")

    # 1) Enroll TikTok 7d
    tk_res = social_ops.enroll_warmup_plan({"profile_ids": ["pf_m1"], "template_key": "tiktok_7d", "current_day": 3})
    assert tk_res["enrolled_count"] == 1
    tk_plan = tk_res["plans"][0]
    assert tk_plan["template_key"] == "tiktok_7d"
    assert tk_plan["current_day"] == 3

    # 2) Enroll Instagram 7d on the SAME profile — MUST NOT overwrite TikTok!
    ig_res = social_ops.enroll_warmup_plan({"profile_ids": ["pf_m1"], "template_key": "instagram_7d", "current_day": 1})
    assert ig_res["enrolled_count"] == 1
    ig_plan = ig_res["plans"][0]
    assert ig_plan["template_key"] == "instagram_7d"
    assert ig_plan["id"] != tk_plan["id"]

    # Both plans coexist independently
    dash = social_ops.list_warmup_plans()
    by_tpl = {p["template_key"]: p for p in dash["plans"]}
    assert set(by_tpl.keys()) == {"tiktok_7d", "instagram_7d"}
    assert by_tpl["tiktok_7d"]["id"] == tk_plan["id"]
    assert by_tpl["tiktok_7d"]["current_day"] == 3
    assert by_tpl["instagram_7d"]["id"] == ig_plan["id"]
    assert by_tpl["instagram_7d"]["current_day"] == 1

    # 3) Advancing Instagram leaves TikTok untouched
    adv_ig = social_ops.advance_warmup_day(ig_plan["id"], auto_launch_slice=False)
    assert adv_ig["current_day"] == 2
    dash2 = social_ops.list_warmup_plans()
    by_tpl2 = {p["template_key"]: p for p in dash2["plans"]}
    assert by_tpl2["tiktok_7d"]["current_day"] == 3
    assert by_tpl2["instagram_7d"]["current_day"] == 2

    # 4) Re-enrolling SAME template updates in place without touching the other template
    tk_upd = social_ops.enroll_warmup_plan({"profile_ids": ["pf_m1"], "template_key": "tiktok_7d", "current_day": 5})
    assert tk_upd["plans"][0]["id"] == tk_plan["id"]
    assert tk_upd["plans"][0]["current_day"] == 5
    dash3 = social_ops.list_warmup_plans()
    assert len(dash3["plans"]) == 2

    # 5) Deleting TikTok leaves Instagram intact
    assert social_ops.delete_warmup_plan(tk_plan["id"]) is True
    remaining = social_ops.list_warmup_plans()["plans"]
    assert [p["template_key"] for p in remaining] == ["instagram_7d"]


def test_calendar_post_lock_is_scoped_per_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    _create_profile("pf_lock1", "LockWin")

    # TikTok is Day 1 (post_lock=1), Instagram is Day 6 (post_lock=0)
    social_ops.enroll_warmup_plan({"profile_ids": ["pf_lock1"], "template_key": "tiktok_7d", "current_day": 1})
    social_ops.enroll_warmup_plan({"profile_ids": ["pf_lock1"], "template_key": "instagram_7d", "current_day": 6})

    # Posting to TikTok is blocked by TikTok's cold-start lock
    with pytest.raises(ValueError, match="冷启动防呆锁"):
        social_ops.create_calendar_task({
            "profile_id": "pf_lock1",
            "platform": "TikTok",
            "task_type": "post",
            "title": "TK post",
            "scheduled_at": "2026-12-31T10:00",
        })

    # Posting to Instagram succeeds because Instagram plan is post-ready!
    ig_task = social_ops.create_calendar_task({
        "profile_id": "pf_lock1",
        "platform": "Instagram",
        "task_type": "post",
        "title": "IG post",
        "scheduled_at": "2026-12-31T10:00",
    })
    assert ig_task["platform"] == "Instagram"


def test_scheduled_social_warmup_respects_specific_template_or_advances_all_active(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    _create_profile("pf_sch1", "SchedWin")

    # Enroll TikTok first
    social_ops.enroll_warmup_plan({"profile_ids": ["pf_sch1"], "template_key": "tiktok_7d", "current_day": 2})

    advanced_calls: list[str] = []
    orig_advance = social_ops.advance_warmup_day

    def _mock_advance(plan_id: str, *, auto_launch_slice: bool = False, window_lease=None):
        advanced_calls.append(plan_id)
        return orig_advance(plan_id, auto_launch_slice=False, window_lease=None)

    monkeypatch.setattr(social_ops, "advance_warmup_day", _mock_advance)

    # 1) Schedule explicitly targeting instagram_7d auto-enrolls & advances Instagram WITHOUT overwriting TikTok!
    res_ig = moltskin_extension._run_social_warmup_action(
        {}, {"id": "pf_sch1"}, {"warmup_template_key": "instagram_7d"}, {}, None
    )
    assert "Day 2/7" in res_ig
    plans = {p["template_key"]: p for p in social_ops.list_warmup_plans()["plans"]}
    assert set(plans.keys()) == {"tiktok_7d", "instagram_7d"}
    assert plans["tiktok_7d"]["current_day"] == 2  # untouched
    assert plans["instagram_7d"]["current_day"] == 2  # newly enrolled at 1 -> advanced to 2

    # 2) Schedule with empty template_key ("follow existing plans") advances BOTH active plans on the profile!
    advanced_calls.clear()
    res_all = moltskin_extension._run_social_warmup_action(
        {}, {"id": "pf_sch1"}, {"warmup_template_key": ""}, {}, None
    )
    assert len(advanced_calls) == 2
    assert "TikTok Day 3/7" in res_all and "Instagram Day 3/7" in res_all


def test_legacy_db_migration_upgrades_social_warmup_unique_constraint(monkeypatch, tmp_path):
    legacy_db = tmp_path / "legacy_wmp.db"
    monkeypatch.setattr(db.config, "DB_PATH", legacy_db)
    db.init_db()
    _create_profile("pf_old", "OldWin")

    # Downgrade social_warmup_plans back to legacy single-column UNIQUE(profile_id) + clear schema signature
    conn = sqlite3.connect(legacy_db)
    conn.execute("DROP TABLE social_warmup_plans")
    conn.execute(
        """
        CREATE TABLE social_warmup_plans (
          id TEXT PRIMARY KEY,
          profile_id TEXT NOT NULL UNIQUE REFERENCES profiles(id) ON DELETE CASCADE,
          platform TEXT NOT NULL DEFAULT 'TikTok',
          template_key TEXT NOT NULL DEFAULT 'tiktok_7d',
          total_days INTEGER NOT NULL DEFAULT 7,
          current_day INTEGER NOT NULL DEFAULT 4,
          stage TEXT NOT NULL DEFAULT 'engagement_build',
          post_lock INTEGER NOT NULL DEFAULT 0,
          niche_keywords TEXT NOT NULL DEFAULT 'ai',
          daily_minutes INTEGER NOT NULL DEFAULT 10,
          trust_score INTEGER NOT NULL DEFAULT 60,
          progress_note TEXT NOT NULL DEFAULT 'ok',
          runs_completed INTEGER NOT NULL DEFAULT 3,
          last_run_at TEXT,
          status TEXT NOT NULL DEFAULT 'active',
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO social_warmup_plans(id, profile_id, platform, template_key, current_day, created_at, updated_at) "
        "VALUES ('wmp_legacy', 'pf_old', 'TikTok', 'tiktok_7d', 4, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.execute("DELETE FROM settings WHERE key='_db_schema_signature'")
    conn.commit()
    conn.close()

    # Re-run init_db() — must migrate social_warmup_plans losslessly to UNIQUE(profile_id, template_key)
    db.init_db()

    # Existing row preserved AND second template now allowed on the same profile!
    social_ops.enroll_warmup_plan({"profile_ids": ["pf_old"], "template_key": "instagram_7d"})
    plans = {p["template_key"]: p for p in social_ops.list_warmup_plans()["plans"]}
    assert plans["tiktok_7d"]["id"] == "wmp_legacy"
    assert plans["tiktok_7d"]["current_day"] == 4
    assert "instagram_7d" in plans

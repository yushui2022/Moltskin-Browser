"""Regression tests for Issue #307: social_warmup schedule validation & modal top-layer toast."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from moltskin.services.core import db, scheduler, security
from moltskin.services.core.main import app

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE_BIN = shutil.which("node")


def test_create_and_update_social_warmup_schedule_accepted_when_plugin_registered(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    scheduler.register_action("social_warmup", lambda *a, **kw: "Day 1/7")
    try:
        tok = security.get_token()
        with TestClient(app, headers={"Authorization": f"Bearer {tok}"}) as client:
            r = client.post(
                "/api/v1/schedules",
                json={
                    "name": "Instagram 自动养号",
                    "action": "social_warmup",
                    "mode": "daily",
                    "time_of_day": "04:30",
                    "weekdays": [1, 2, 3, 4, 5, 6, 7],
                    "target_type": "all",
                    "target_ids": [],
                    "task_config": {
                        "warmup_template_key": "instagram_7d",
                        "jitter_minutes": 30,
                        "stagger_seconds": 5,
                        "post_action": "hibernate",
                    },
                },
            )
            assert r.status_code == 201, r.text
            created = r.json()["data"]
            assert created["action"] == "social_warmup"
            assert created["task_config"]["warmup_template_key"] == "instagram_7d"

            r_patch = client.patch(
                f"/api/v1/schedules/{created['id']}",
                json={
                    "action": "social_warmup",
                    "time_of_day": "09:00",
                    "version": created["version"],
                },
            )
            assert r_patch.status_code == 200, r_patch.text
            assert r_patch.json()["data"]["time_of_day"] == "09:00"
    finally:
        pass


def test_unknown_schedule_action_still_rejected_with_422(monkeypatch, tmp_path):
    monkeypatch.setattr(db.config, "DB_PATH", tmp_path / "moltskin.db")
    db.init_db()
    tok = security.get_token()
    with TestClient(app, headers={"Authorization": f"Bearer {tok}"}) as client:
        r = client.post(
            "/api/v1/schedules",
            json={
                "name": "Bad Action",
                "action": "nonexistent_action_xyz",
                "mode": "daily",
                "time_of_day": "09:00",
                "weekdays": [1, 2, 3, 4, 5, 6, 7],
                "target_type": "all",
                "target_ids": [],
            },
        )
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "INVALID_ACTION"


@pytest.mark.skipif(not NODE_BIN, reason="node not installed")
def test_toast_mounts_into_topmost_open_dialog_even_when_active_element_blurred():
    """Verify toast() mounts into dialog[open] when submit button was disabled and activeElement reset to body."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync("web/js/core.js", "utf8");
const start = src.indexOf("let toastTimer;");
const end = src.indexOf("/* ---------------- api ---------------- */");
const snippet = src.slice(start, end);

const appendedTo = [];
const makeHost = (name) => ({ name, append(el) { appendedTo.push({ host: name, el }); } });
const body = makeHost("body");
const dlg1 = makeHost("dlg1");
const dlg2 = makeHost("dlg2");
const toastEl = { textContent: "", className: "" };

const ctx = {
  $: (id) => (id === "toast" ? toastEl : null),
  setTimeout: () => 1,
  clearTimeout: () => {},
  document: {
    body,
    // Simulate disabled submit button -> browser blurs focus back to document.body
    activeElement: { closest: () => null },
    querySelectorAll: (sel) => (sel === "dialog[open]" ? [dlg1, dlg2] : []),
  },
};
vm.runInNewContext(snippet, ctx);

ctx.toast("保存失败：不支持的任务动作", true);
console.log(JSON.stringify({
  host: appendedTo[0]?.host,
  text: toastEl.textContent,
  cls: toastEl.className,
}));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], cwd=str(REPO_ROOT), capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["host"] == "dlg2"
    assert out["text"] == "保存失败：不支持的任务动作"
    assert "err" in out["cls"] and "show" in out["cls"]

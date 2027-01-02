"""Regression tests for Issue #428 item 5: external AI protection-lock route filters.

Covers the four all-profile routes that previously leaked or acted on AI-locked profiles
(including the protected Default Main Browser):
- GET /api/v1/profiles (with include_personal=true)
- POST /api/v1/memory-pool/reclaim
- POST /api/v1/synchronizer/broadcast and POST /api/v1/windows/arrange
- recycle-bin empty / batch purge (plus single restore/purge guards)
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from moltskin.services.core import (
    db,
    default_browser,
    launcher,
    main,
    memory_governor,
    security,
    window_manager,
)


def _master_headers(*, agent: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {security.get_token()}"}
    if agent:
        headers["X-Moltskin-Agent"] = agent
    return headers


def _scoped_headers(scopes: list[str], *, agent: str | None = None) -> dict[str, str]:
    minted = security.create_scoped_token(f"issue428-{'-'.join(scopes)}", scopes)
    headers = {"Authorization": f"Bearer {minted['token']}"}
    if agent:
        headers["X-Moltskin-Agent"] = agent
    return headers


def _create_profile(api: TestClient, name: str, **extra: object) -> dict:
    res = api.post("/api/v1/profiles", headers=_master_headers(), json={"name": name, **extra})
    assert res.status_code == 201, res.text
    return res.json()["data"]


def _set_running(profile_id: str, session_id: str) -> None:
    with db.session() as conn:
        conn.execute(
            "INSERT INTO sessions(id, profile_id, pid, state, started_at) VALUES (?, ?, 0, 'running', ?)",
            (session_id, profile_id, db.now()),
        )
        conn.execute(
            "UPDATE profiles SET status='running', last_session_id=? WHERE id=?",
            (session_id, profile_id),
        )


def _lock_settings(api: TestClient, blocked_ids: list[str], *, protect_default: bool = True) -> None:
    res = api.put(
        "/api/v1/settings",
        headers=_master_headers(),
        json={
            "ai_blocked_profile_ids": blocked_ids,
            "ai_protect_default_browser": protect_default,
        },
    )
    assert res.status_code == 200, res.text


def test_issue428_list_profiles_hides_locked_and_protected_personal_from_external_ai(data_dir):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    open_a = _create_profile(api, "Open-A", social_platform="x", account_username="open_a")
    open_b = _create_profile(api, "Open-B")
    locked = _create_profile(
        api,
        "Locked-Bank",
        social_platform="x",
        account_username="bank_secret_account",
    )
    personal = default_browser.ensure_default_browser(create_if_missing=True)
    assert personal is not None
    _lock_settings(api, [locked["id"]], protect_default=True)

    ext_master = _master_headers(agent="codex")
    ext_scoped = _scoped_headers(["browser-control"], agent="claude")
    ext_scoped_no_header = _scoped_headers(["browser-control"])
    for headers in (ext_master, ext_scoped, ext_scoped_no_header):
        res = api.get("/api/v1/profiles", headers=headers)
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        ids = {item["id"] for item in data["items"]}
        assert ids == {open_a["id"], open_b["id"]}
        assert data["total"] == 2
        assert "bank_secret_account" not in res.text
        assert locked["id"] not in res.text
        assert personal["id"] not in res.text

        # include_personal=true must not leak the protected personal browser or break pagination totals.
        page1 = api.get(
            "/api/v1/profiles",
            params={
                "include_personal": "true",
                "page": 1,
                "page_size": 1,
                "sort": "name",
                "order": "asc",
            },
            headers=headers,
        )
        page2 = api.get(
            "/api/v1/profiles",
            params={
                "include_personal": "true",
                "page": 2,
                "page_size": 1,
                "sort": "name",
                "order": "asc",
            },
            headers=headers,
        )
        for page_resp in (page1, page2):
            assert page_resp.status_code == 200, page_resp.text
            assert page_resp.json()["data"]["total"] == 2
            assert locked["id"] not in page_resp.text
            assert personal["id"] not in page_resp.text
        paged_ids = {
            item["id"]
            for page_resp in (page1, page2)
            for item in page_resp.json()["data"]["items"]
        }
        assert paged_ids == {open_a["id"], open_b["id"]}

    # Desktop panel / local master keeps seeing every profile, including the protected personal browser.
    local = api.get(
        "/api/v1/profiles",
        params={"include_personal": "true", "page_size": 100},
        headers=_master_headers(),
    )
    assert local.status_code == 200, local.text
    local_ids = {item["id"] for item in local.json()["data"]["items"]}
    assert {open_a["id"], open_b["id"], locked["id"], personal["id"]} <= local_ids
    assert local.json()["data"]["total"] == 4

    # Without the default-browser protection flag, only explicitly locked profiles stay hidden.
    _lock_settings(api, [locked["id"]], protect_default=False)
    unprotected = api.get(
        "/api/v1/profiles",
        params={"include_personal": "true", "page_size": 100},
        headers=ext_scoped_no_header,
    )
    assert unprotected.status_code == 200, unprotected.text
    unprotected_ids = {item["id"] for item in unprotected.json()["data"]["items"]}
    assert personal["id"] in unprotected_ids
    assert locked["id"] not in unprotected_ids


def test_issue428_memory_pool_reclaim_skips_locked_and_protected_profiles_for_external_ai(
    data_dir, monkeypatch
):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    allowed = _create_profile(api, "Pool-Allowed")
    locked = _create_profile(api, "Pool-Locked")
    personal = default_browser.ensure_default_browser(create_if_missing=True)
    assert personal is not None
    _lock_settings(api, [locked["id"]], protect_default=True)
    _set_running(allowed["id"], "sess_pool_allowed")
    _set_running(locked["id"], "sess_pool_locked")
    _set_running(personal["id"], "sess_pool_personal")
    with db.session() as conn:
        conn.execute("UPDATE profiles SET pinned_resident=0 WHERE id=?", (personal["id"],))

    hibernated: list[str] = []

    def fake_hibernate(profile_id: str, **kwargs: object) -> dict:
        hibernated.append(profile_id)
        return {"profile_id": profile_id, "hibernated": True}

    monkeypatch.setattr(memory_governor, "hibernate_profile", fake_hibernate)
    monkeypatch.setattr(memory_governor, "protection_reason", lambda *a, **k: None)

    ext_scoped = _scoped_headers(["browser-control"], agent="codex")
    res = api.post(
        "/api/v1/memory-pool/reclaim",
        headers=ext_scoped,
        json={"min_idle_sec": 0},
    )
    assert res.status_code == 200, res.text
    assert hibernated == [allowed["id"]]
    data = res.json()["data"]
    assert data["reclaimed_count"] == 1
    assert data["reclaimed_profile_ids"] == [allowed["id"]]
    assert all(entry["profile_id"] == allowed["id"] for entry in data["skipped"])
    assert locked["id"] not in res.text
    assert personal["id"] not in res.text

    # Scoped browser-control token without X-Moltskin-Agent is also treated as external AI.
    hibernated.clear()
    no_header_res = api.post(
        "/api/v1/memory-pool/reclaim",
        headers=_scoped_headers(["browser-control"]),
        json={"min_idle_sec": 0},
    )
    assert no_header_res.status_code == 200, no_header_res.text
    assert hibernated == [allowed["id"]]
    assert locked["id"] not in no_header_res.text
    assert personal["id"] not in no_header_res.text

    # When every running profile is locked/protected, external AI gets the existing empty shape.
    _lock_settings(api, [allowed["id"], locked["id"]], protect_default=True)
    hibernated.clear()
    empty_res = api.post(
        "/api/v1/memory-pool/reclaim",
        headers=ext_scoped,
        json={"min_idle_sec": 0},
    )
    assert empty_res.status_code == 200, empty_res.text
    assert hibernated == []
    empty_data = empty_res.json()["data"]
    assert empty_data == {
        "reclaimed_count": 0,
        "reclaimed_profile_ids": [],
        "reclaimed_mb": 0,
        "skipped": [],
    }

    # Local master remains unaffected even when protection locks are enabled.
    _lock_settings(api, [], protect_default=False)
    hibernated.clear()
    master_res = api.post(
        "/api/v1/memory-pool/reclaim",
        headers=_master_headers(),
        json={"min_idle_sec": 0},
    )
    assert master_res.status_code == 200, master_res.text
    assert set(hibernated) == {allowed["id"], locked["id"], personal["id"]}
    assert master_res.json()["data"]["reclaimed_count"] == 3


def test_issue428_windows_arrange_filters_locked_and_protected_profiles_for_external_ai(
    data_dir, monkeypatch
):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    allowed = _create_profile(api, "Arrange-Allowed")
    locked = _create_profile(api, "Arrange-Locked")
    personal = default_browser.ensure_default_browser(create_if_missing=True)
    assert personal is not None
    _lock_settings(api, [locked["id"]], protect_default=True)
    for pid in (allowed["id"], locked["id"], personal["id"]):
        with db.session() as conn:
            conn.execute("UPDATE profiles SET status='running', headless=0 WHERE id=?", (pid,))
    monkeypatch.setattr(launcher, "reap_stale", lambda *a, **kw: 0)

    calls: list[list[str]] = []

    def fake_arrange(targets, **kwargs):
        ids = [pid for pid, _ in targets]
        calls.append(ids)
        return [{"profile_id": pid, "ok": True} for pid in ids]

    monkeypatch.setattr(window_manager, "arrange_browser_windows", fake_arrange)

    ext = _master_headers(agent="codex")
    res = api.post("/api/v1/windows/arrange", headers=ext, json={"layout": "grid"})
    assert res.status_code == 200, res.text
    assert calls == [[allowed["id"]]]
    data = res.json()["data"]
    assert data["count"] == 1
    assert [item["profile_id"] for item in data["items"]] == [allowed["id"]]
    assert locked["id"] not in res.text
    assert personal["id"] not in res.text

    # Explicit blocked target IDs are rejected consistently.
    calls.clear()
    denied = api.post(
        "/api/v1/windows/arrange",
        headers=ext,
        json={"profile_ids": [allowed["id"], locked["id"]]},
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "AI_PROFILE_PROTECTED"
    assert calls == []

    # Local master still arranges every running window, including locked/personal.
    calls.clear()
    local_res = api.post("/api/v1/windows/arrange", headers=_master_headers(), json={})
    assert local_res.status_code == 200, local_res.text
    assert set(calls[0]) == {allowed["id"], locked["id"], personal["id"]}
    assert local_res.json()["data"]["count"] == 3


def test_issue428_synchronizer_broadcast_filters_locked_and_protected_profiles_for_external_ai(
    data_dir, monkeypatch
):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    allowed = _create_profile(api, "Broadcast-Allowed")
    locked = _create_profile(api, "Broadcast-Locked")
    personal = default_browser.ensure_default_browser(create_if_missing=True)
    assert personal is not None
    _lock_settings(api, [locked["id"]], protect_default=True)
    for pid in (allowed["id"], locked["id"], personal["id"]):
        with db.session() as conn:
            conn.execute("UPDATE profiles SET status='running', headless=0 WHERE id=?", (pid,))
    monkeypatch.setattr(launcher, "reap_stale", lambda *a, **kw: 0)

    calls: list[list[str]] = []

    def fake_broadcast(targets, **kwargs):
        ids = [pid for pid, _ in targets]
        calls.append(ids)
        return [{"profile_id": pid, "ok": True} for pid in ids]

    monkeypatch.setattr(window_manager, "broadcast_action", fake_broadcast)

    ext = _master_headers(agent="codex")
    res = api.post(
        "/api/v1/synchronizer/broadcast",
        headers=ext,
        json={"action": "navigate", "url": "https://example.com/"},
    )
    assert res.status_code == 200, res.text
    assert calls == [[allowed["id"]]]
    data = res.json()["data"]
    assert (data["ok"], data["failed"]) == (1, 0)
    assert [item["profile_id"] for item in data["results"]] == [allowed["id"]]
    assert locked["id"] not in res.text
    assert personal["id"] not in res.text

    # Explicit blocked target IDs are rejected consistently.
    calls.clear()
    denied = api.post(
        "/api/v1/synchronizer/broadcast",
        headers=ext,
        json={
            "action": "navigate",
            "url": "https://example.com/",
            "profile_ids": [allowed["id"], locked["id"]],
        },
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "AI_PROFILE_PROTECTED"
    assert calls == []

    # With only locked/protected windows running, external AI gets the existing no-target error.
    with db.session() as conn:
        conn.execute("UPDATE profiles SET status='ready' WHERE id=?", (allowed["id"],))
    no_target = api.post(
        "/api/v1/synchronizer/broadcast",
        headers=ext,
        json={"action": "navigate", "url": "https://example.com/"},
    )
    assert no_target.status_code == 409, no_target.text
    assert no_target.json()["error"]["code"] == "NO_RUNNING_WINDOWS"
    assert calls == []

    # Local master still broadcasts to every running window, including locked/personal.
    local_res = api.post(
        "/api/v1/synchronizer/broadcast",
        headers=_master_headers(),
        json={"action": "navigate", "url": "https://example.com/"},
    )
    assert local_res.status_code == 200, local_res.text
    assert set(calls[-1]) == {locked["id"], personal["id"]}
    assert local_res.json()["data"]["ok"] == 2


def test_issue428_trash_purge_filters_locked_profiles_for_external_ai(data_dir):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    open_1 = _create_profile(api, "Trash-Open-1")
    locked = _create_profile(api, "Trash-Locked")
    open_2 = _create_profile(api, "Trash-Open-2")
    for prof in (open_1, locked, open_2):
        marker = Path(prof["user_data_dir"]) / "marker.txt"
        marker.write_text("trash-marker", encoding="utf-8")
        api.post(
            f"/api/v1/profiles/{prof['id']}/trash",
            headers=_master_headers(),
        ).raise_for_status()
    _lock_settings(api, [locked["id"]], protect_default=False)

    ext = _master_headers(agent="codex")
    ext_list = api.get("/api/v1/trash/profiles", headers=ext)
    assert ext_list.status_code == 200, ext_list.text
    assert {item["id"] for item in ext_list.json()["data"]} == {open_1["id"], open_2["id"]}
    local_list = api.get("/api/v1/trash/profiles", headers=_master_headers())
    assert {item["id"] for item in local_list.json()["data"]} == {
        open_1["id"],
        locked["id"],
        open_2["id"],
    }

    # External AI one-click empty must purge unlocked profiles only and leave the locked one intact.
    emptied = api.delete("/api/v1/trash/profiles", headers=ext)
    assert emptied.status_code == 200, emptied.text
    empty_data = emptied.json()["data"]
    assert set(empty_data["purged"]) == {open_1["id"], open_2["id"]}
    assert empty_data["count"] == 2
    assert empty_data["failed"] == []
    assert not Path(open_1["user_data_dir"]).exists()
    assert not Path(open_2["user_data_dir"]).exists()
    assert (Path(locked["user_data_dir"]) / "marker.txt").is_file()
    assert [item["id"] for item in api.get(
        "/api/v1/trash/profiles", headers=_master_headers()
    ).json()["data"]] == [locked["id"]]

    # Single purge / restore / explicit batch purge of a locked profile stay rejected.
    single_purge = api.delete(f"/api/v1/trash/profiles/{locked['id']}", headers=ext)
    assert single_purge.status_code == 403, single_purge.text
    assert single_purge.json()["error"]["code"] == "AI_PROFILE_PROTECTED"
    restore = api.post(f"/api/v1/trash/profiles/{locked['id']}/restore", headers=ext)
    assert restore.status_code == 403, restore.text
    assert restore.json()["error"]["code"] == "AI_PROFILE_PROTECTED"
    batch_purge = api.post(
        "/api/v1/trash/profiles/purge",
        headers=ext,
        json={"ids": [locked["id"]]},
    )
    assert batch_purge.status_code == 403, batch_purge.text
    assert batch_purge.json()["error"]["code"] == "AI_PROFILE_PROTECTED"

    # Batch purge with omitted ids filters locked entries too.
    open_3 = _create_profile(api, "Trash-Open-3")
    (Path(open_3["user_data_dir"]) / "marker.txt").write_text("trash-marker", encoding="utf-8")
    api.post(f"/api/v1/profiles/{open_3['id']}/trash", headers=_master_headers()).raise_for_status()
    batch_res = api.post("/api/v1/trash/profiles/purge", headers=ext, json={})
    assert batch_res.status_code == 200, batch_res.text
    batch_data = batch_res.json()["data"]
    assert batch_data["purged"] == [open_3["id"]]
    assert batch_data["count"] == 1
    assert (Path(locked["user_data_dir"]) / "marker.txt").is_file()

    # Local master can still purge the remaining locked profile.
    final = api.delete("/api/v1/trash/profiles", headers=_master_headers())
    assert final.status_code == 200, final.text
    assert final.json()["data"]["purged"] == [locked["id"]]
    assert not Path(locked["user_data_dir"]).exists()


def test_issue428_blank_profile_ids_never_widen_to_all_running_windows(data_dir, monkeypatch):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    allowed = _create_profile(api, "Blank-Allowed")
    locked = _create_profile(api, "Blank-Locked")
    _lock_settings(api, [locked["id"]], protect_default=False)
    for pid in (allowed["id"], locked["id"]):
        with db.session() as conn:
            conn.execute("UPDATE profiles SET status='running', headless=0 WHERE id=?", (pid,))
    monkeypatch.setattr(launcher, "reap_stale", lambda *a, **kw: 0)

    calls: list[tuple[str, list[str]]] = []

    def fake_arrange(targets, **kwargs):
        calls.append(("arrange", [pid for pid, _ in targets]))
        return [{"profile_id": pid, "ok": True} for pid, _ in targets]

    def fake_broadcast(targets, **kwargs):
        calls.append(("broadcast", [pid for pid, _ in targets]))
        return [{"profile_id": pid, "ok": True} for pid, _ in targets]

    monkeypatch.setattr(window_manager, "arrange_browser_windows", fake_arrange)
    monkeypatch.setattr(window_manager, "broadcast_action", fake_broadcast)

    callers = (
        ("local", _master_headers()),
        ("external", _master_headers(agent="codex")),
    )
    blank_payloads = ([""], [" "], ["", "  "])
    for caller_name, headers in callers:
        for blank_ids in blank_payloads:
            arrange = api.post(
                "/api/v1/windows/arrange",
                headers=headers,
                json={"profile_ids": blank_ids},
            )
            assert arrange.status_code == 409, (
                f"{caller_name} arrange widened blank IDs {blank_ids!r}: {arrange.status_code} {arrange.text}"
            )
            assert arrange.json()["error"]["code"] == "NO_RUNNING_WINDOWS"

            broadcast = api.post(
                "/api/v1/synchronizer/broadcast",
                headers=headers,
                json={
                    "action": "navigate",
                    "url": "https://example.com/",
                    "profile_ids": blank_ids,
                },
            )
            assert broadcast.status_code == 409, (
                f"{caller_name} broadcast widened blank IDs {blank_ids!r}: "
                f"{broadcast.status_code} {broadcast.text}"
            )
            assert broadcast.json()["error"]["code"] == "NO_RUNNING_WINDOWS"
    assert calls == []


def test_issue428_memory_pool_status_hides_locked_profiles_for_external_ai(data_dir, monkeypatch):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")
    allowed = _create_profile(api, "Status-Allowed", social_platform="x", account_username="status_open")
    locked = _create_profile(
        api,
        "Status-Locked-Secret",
        social_platform="x",
        account_username="status_locked_secret",
    )
    locked_hib = _create_profile(
        api,
        "Status-Locked-Hibernated",
        social_platform="x",
        account_username="status_hib_secret",
    )
    _lock_settings(api, [locked["id"], locked_hib["id"]], protect_default=False)
    _set_running(allowed["id"], "sess_status_allowed")
    _set_running(locked["id"], "sess_status_locked")
    with db.session() as conn:
        conn.execute(
            "UPDATE profiles SET status='ready', hibernated_at=?, hibernated_tabs=? WHERE id=?",
            (
                db.now(),
                '[{"url": "https://locked.example/", "title": "Locked Secret Tab"}]',
                locked_hib["id"],
            ),
        )
    monkeypatch.setattr(launcher, "reap_stale", lambda *a, **kw: 0)

    locked_event = {
        "seq": 987654321,
        "profile_id": locked["id"],
        "profile_name": locked["name"],
        "reason": "idle_timeout",
        "tabs_saved": 3,
        "hibernated_at": db.now(),
    }
    with memory_governor._lock:
        memory_governor._recent_events.append(locked_event)
    try:
        ext_scoped_no_header = _scoped_headers(["browser-control"])
        ext_res = api.get("/api/v1/memory-pool", headers=ext_scoped_no_header)
        assert ext_res.status_code == 200, ext_res.text
        ext_data = ext_res.json()["data"]
        assert ext_data["resident_count"] == 1
        assert [item["profile_id"] for item in ext_data["resident_windows"]] == [allowed["id"]]
        assert ext_data["hibernated_count"] == 0
        assert ext_data["hibernated_windows"] == []
        assert ext_data["estimated_saved_mb"] == 0
        assert all(ev.get("profile_id") != locked["id"] for ev in ext_data["recent_events"])
        assert locked["id"] not in ext_res.text
        assert locked_hib["id"] not in ext_res.text
        assert locked["name"] not in ext_res.text
        assert locked_hib["name"] not in ext_res.text
        assert "status_locked_secret" not in ext_res.text
        assert "status_hib_secret" not in ext_res.text

        local_res = api.get("/api/v1/memory-pool", headers=_master_headers())
        assert local_res.status_code == 200, local_res.text
        local_data = local_res.json()["data"]
        assert {item["profile_id"] for item in local_data["resident_windows"]} == {
            allowed["id"],
            locked["id"],
        }
        assert [item["profile_id"] for item in local_data["hibernated_windows"]] == [locked_hib["id"]]
        assert any(ev.get("profile_id") == locked["id"] for ev in local_data["recent_events"])
    finally:
        with memory_governor._lock:
            try:
                memory_governor._recent_events.remove(locked_event)
            except ValueError:
                pass

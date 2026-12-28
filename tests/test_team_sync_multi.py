"""Multi-team support: team CRUD, per-profile binding, isolated sync state and locks."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from moltskin.services.core import db, main, secret_store, security, team_sync


@pytest.fixture
def api(data_dir):
    with TestClient(main.app, headers={"Authorization": f"Bearer {security.get_token()}"}) as client:
        yield client


def _seed_profile(api, name: str) -> str:
    return api.post("/api/v1/profiles", json={"name": name}).raise_for_status().json()["data"]["id"]


def _configure_team(api, team_id: str | None, shared_dir, prefix: str, passphrase: str, member: str = "Dev-A"):
    query = f"?team_id={team_id}" if team_id else ""
    return api.put(
        f"/api/v1/sync/config{query}",
        json={
            "enabled": True,
            "provider": "local",
            "member_name": member,
            "prefix": prefix,
            "local_dir": str(shared_dir),
            "passphrase": passphrase,
        },
    ).raise_for_status().json()["data"]



def test_legacy_single_team_config_migrates_to_default_team(data_dir):
    db.init_db()
    legacy = {
        "enabled": True,
        "provider": "local",
        "member_name": "Old-Mac",
        "prefix": "legacy-acme",
        "local_dir": str(data_dir / "legacy-share"),
        "passphrase_enc": secret_store.encrypt("LegacyPass!"),
    }
    db.set_setting(team_sync._SYNC_CFG_KEY, legacy)

    pub = team_sync.get_public_config()
    assert pub["team_id"] == "default"
    assert pub["team_name"] == "legacy-acme"
    assert pub["is_default"] is True
    assert pub["enabled"] is True
    assert pub["prefix"] == "legacy-acme"
    assert pub["has_passphrase"] is True
    assert [t["team_id"] for t in pub["teams"]] == ["default"]

    cfg = team_sync.get_decrypted_config()
    assert cfg["passphrase"] == "LegacyPass!"
    assert cfg["team_id"] == "default"


def test_legacy_sync_state_table_migrates_to_composite_key(data_dir):
    db.init_db()
    with db.session() as conn:
        conn.execute(
            """
            CREATE TABLE profile_sync_state (
                profile_id TEXT PRIMARY KEY,
                remote_rev INTEGER NOT NULL DEFAULT 0,
                origin_os TEXT NOT NULL DEFAULT '',
                last_synced_at TEXT,
                last_synced_by TEXT NOT NULL DEFAULT '',
                synced_hash TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                needs_review INTEGER NOT NULL DEFAULT 0,
                had_cookie_db INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT INTO profile_sync_state(profile_id, remote_rev, origin_os, synced_hash) VALUES ('pf_old', 3, 'macos', 'abc')"
        )
    with db.session() as conn:
        team_sync._ensure_sync_table(conn)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(profile_sync_state)").fetchall()}
        assert "team_id" in cols
        row = conn.execute(
            "SELECT * FROM profile_sync_state WHERE team_id='default' AND profile_id='pf_old'"
        ).fetchone()
        assert row["remote_rev"] == 3
        assert row["origin_os"] == "macos"
        assert row["synced_hash"] == "abc"
        assert conn.execute("PRAGMA table_info(profile_sync_team)").fetchone() is not None


def test_team_crud_binding_and_delete_guards(api, tmp_path):
    pid = _seed_profile(api, "Multi-CRUD")

    default_team = team_sync.get_default_team_id()
    created = api.post("/api/v1/sync/teams", json={"name": "Team B"}).raise_for_status().json()["data"]
    team_b = created["team_id"]
    assert team_b != default_team
    assert created["team_name"] == "Team B"
    assert len(created["teams"]) == 2

    # Duplicate name is rejected, blank-free explicit names only.
    dup = api.post("/api/v1/sync/teams", json={"name": "Team B"})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "TEAM_NAME_EXISTS"
    auto = api.post("/api/v1/sync/teams", json={}).raise_for_status().json()["data"]
    assert auto["team_name"]

    renamed = api.put(f"/api/v1/sync/teams/{team_b}", json={"name": "Team B2"}).raise_for_status().json()["data"]
    assert renamed["team_name"] == "Team B2"

    # Bind window to team B; delete must refuse while a window is bound.
    bound = api.put(
        f"/api/v1/sync/profiles/{pid}/team", json={"team_id": team_b}
    ).raise_for_status().json()["data"]
    assert bound["team_id"] == team_b and bound["bound"] is True
    refused = api.delete(f"/api/v1/sync/teams/{team_b}")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "TEAM_HAS_PROFILES"

    # Default team cannot be deleted; unbinding restores the default team.
    default_del = api.delete(f"/api/v1/sync/teams/{default_team}")
    assert default_del.status_code == 409 and default_del.json()["error"]["code"] == "TEAM_DEFAULT"
    unbound = api.delete(f"/api/v1/sync/profiles/{pid}/team").raise_for_status().json()["data"]
    assert unbound["bound"] is False and unbound["team_id"] == default_team

    # Default cannot be switched to an unknown team; switching works.
    assert api.post("/api/v1/sync/teams/tm_missing/default").status_code == 404
    switched = api.post(f"/api/v1/sync/teams/{team_b}/default").raise_for_status().json()["data"]
    assert switched["default_team_id"] == team_b
    # After switching, the old default team can be deleted once nothing is bound to it.
    gone = api.delete(f"/api/v1/sync/teams/{default_team}").raise_for_status().json()["data"]
    remaining = {t["team_id"] for t in gone["teams"]}
    assert default_team not in remaining and team_b in remaining
    auto_id = auto["team_id"]
    auto_del = api.delete(f"/api/v1/sync/teams/{auto_id}").raise_for_status().json()["data"]
    assert [t["team_id"] for t in auto_del["teams"]] == [team_b]
    last = api.delete(f"/api/v1/sync/teams/{team_b}")
    assert last.status_code == 409 and last.json()["error"]["code"] == "TEAM_LAST"


def test_two_teams_sync_disjoint_profiles_and_isolated_locks(api, tmp_path):
    share_a = tmp_path / "share-a"
    share_b = tmp_path / "share-b"
    pid_a = _seed_profile(api, "TeamA-Window")
    pid_b = _seed_profile(api, "TeamB-Window")

    default_team = team_sync.get_default_team_id()
    _configure_team(api, None, share_a, "acme-a", "TeamA-Secret!", member="Alice-A")

    created = api.post("/api/v1/sync/teams", json={"name": "Beta Team"}).raise_for_status().json()["data"]
    team_b = created["team_id"]
    _configure_team(api, team_b, share_b, "acme-b", "TeamB-Secret!", member="Bob-B")
    api.put(f"/api/v1/sync/profiles/{pid_b}/team", json={"team_id": team_b}).raise_for_status()

    # Default team sync only touches the unbound window A.
    res_a = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert res_a["team_id"] == default_team
    assert res_a["pushed"] == 1 and res_a["pulled"] == 0
    assert (share_a / "acme-a" / "profiles" / pid_a / "manifest.enc").is_file()
    assert not (share_a / "acme-a" / "profiles" / pid_b).exists()
    assert not (share_b / "acme-b" / "profiles").exists()

    # Team B sync only pushes window B into its own storage namespace.
    res_b = api.post("/api/v1/sync/now", json={"team_id": team_b}).raise_for_status().json()["data"]
    assert res_b["team_id"] == team_b
    assert res_b["pushed"] == 1 and res_b["pulled"] == 0
    assert (share_b / "acme-b" / "profiles" / pid_b / "manifest.enc").is_file()
    assert not (share_b / "acme-b" / "profiles" / pid_a).exists()

    # Status and sync state are scoped per team.
    st_a = api.get("/api/v1/sync/status").raise_for_status().json()["data"]
    st_b = api.get(f"/api/v1/sync/status?team_id={team_b}").raise_for_status().json()["data"]
    assert set(st_a["profiles"]) == {pid_a}
    assert set(st_b["profiles"]) == {pid_b}
    assert st_a["bindings"].get(pid_b) == team_b and pid_a not in st_a["bindings"]
    assert st_b["team_id"] == team_b

    # Launch hook acquires the lease in the window's own team storage only.
    token = team_sync.on_before_launch(pid_b)
    assert token
    assert (share_b / "acme-b" / "locks" / f"{pid_b}.lock").is_file()
    assert not (share_a / "acme-a" / "locks" / f"{pid_b}.lock").exists()
    team_sync.on_launch_aborted(pid_b, token)
    assert not (share_b / "acme-b" / "locks" / f"{pid_b}.lock").exists()

    # A foreign remote profile id in team A's storage must never overwrite team B's local window.
    foreign_manifest = (share_b / "acme-b" / "profiles" / pid_b / "manifest.enc").read_bytes()
    foreign_path = share_a / "acme-a" / "profiles" / pid_b / "manifest.enc"
    foreign_path.parent.mkdir(parents=True, exist_ok=True)
    foreign_path.write_bytes(foreign_manifest)
    res_a2 = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert any(e["profile_id"] == pid_b for e in res_a2["errors"])
    with db.session() as conn:
        row = conn.execute("SELECT team_id FROM profile_sync_team WHERE profile_id=?", (pid_b,)).fetchone()
        assert row["team_id"] == team_b

    # Rebinding restores follow-default and isolates the new team's baseline.
    api.delete(f"/api/v1/sync/profiles/{pid_b}/team").raise_for_status()
    reb = api.put(
        f"/api/v1/sync/profiles/{pid_b}/team", json={"team_id": default_team}
    ).raise_for_status().json()["data"]
    assert reb["team_id"] == default_team

    # Disabled team blocks push with a clear error.
    created2 = api.post("/api/v1/sync/teams", json={"name": "Empty Team"}).raise_for_status().json()["data"]
    team_c = created2["team_id"]
    api.put(f"/api/v1/sync/profiles/{pid_a}/team", json={"team_id": team_c}).raise_for_status()
    with pytest.raises(team_sync.TeamSyncError) as exc_info:
        team_sync.push_profile(pid_a)
    assert exc_info.value.code == "SYNC_DISABLED"


def test_rebind_refused_while_running_and_invite_creates_second_team(api, tmp_path, monkeypatch):
    share_a = tmp_path / "inv-share-a"
    share_b = tmp_path / "inv-share-b"
    pid = _seed_profile(api, "Invite-Window")
    _configure_team(api, None, share_a, "inv-a", "InvitePassA!")
    invite_a = api.post("/api/v1/sync/invite/export").raise_for_status().json()["data"]
    assert invite_a["team_id"] == "default" and invite_a["team_name"]

    created = api.post("/api/v1/sync/teams", json={"name": "Invite B"}).raise_for_status().json()["data"]
    team_b = created["team_id"]
    _configure_team(api, team_b, share_b, "inv-b", "InvitePassB!")
    invite_b = api.post(f"/api/v1/sync/invite/export?team_id={team_b}").raise_for_status().json()["data"]
    assert invite_b["team_id"] == team_b

    # Joining invite B on a fresh peer creates a second team with its name.
    api.delete(f"/api/v1/sync/teams/{team_b}").raise_for_status().json()["data"]
    joined = api.post(
        "/api/v1/sync/invite/import",
        json={"invite_code": invite_b["invite_code"], "passphrase": "InvitePassB!", "member_name": "Carl"},
    ).raise_for_status().json()["data"]
    new_team = joined["team_id"]
    assert new_team not in ("default", team_b)
    assert joined["team_name"] == "Invite B"
    assert joined["enabled"] is True and joined["member_name"] == "Carl"
    assert len(joined["teams"]) == 2
    # Importing the same invite again updates the existing team instead of duplicating it.
    again = api.post(
        "/api/v1/sync/invite/import",
        json={"invite_code": invite_b["invite_code"], "passphrase": "InvitePassB!", "member_name": "Carl-2"},
    ).raise_for_status().json()["data"]
    assert again["team_id"] == new_team and len(again["teams"]) == 2

    # Binding a running window is rejected.
    monkeypatch.setattr(team_sync, "resolve_profile_team_id", lambda _pid: "default")
    with db.session() as conn:
        conn.execute("UPDATE profiles SET status='running' WHERE id=?", (pid,))
    try:
        refused = api.put(f"/api/v1/sync/profiles/{pid}/team", json={"team_id": new_team})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "PROFILE_RUNNING"
    finally:
        with db.session() as conn:
            conn.execute("UPDATE profiles SET status='ready' WHERE id=?", (pid,))


def test_sync_all_works_on_fresh_db_before_binding_table_exists(api, tmp_path):
    _seed_profile(api, "Fresh-Before-Sync")
    _configure_team(api, None, tmp_path / "fresh-share", "fresh", "FreshPass!")
    res = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert res["pushed"] == 1 and res["errors"] == [] and res["team_id"] == "default"


def test_enabled_teams_cannot_share_storage_namespace(api, tmp_path):
    shared = tmp_path / "shared-ns"
    _configure_team(api, None, shared, "same-prefix", "TeamA-Pass!")
    team_b = api.post("/api/v1/sync/teams", json={"name": "Namespace B"}).raise_for_status().json()["data"]["team_id"]

    # Disabled team may retain the same namespace; enabling it must fail closed.
    saved = api.put(
        f"/api/v1/sync/config?team_id={team_b}",
        json={
            "enabled": False,
            "provider": "local",
            "prefix": "same-prefix",
            "local_dir": str(shared),
            "passphrase": "TeamB-Pass!",
        },
    ).raise_for_status().json()["data"]
    assert saved["enabled"] is False
    conflict = api.put(f"/api/v1/sync/config?team_id={team_b}", json={"enabled": True})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "TEAM_STORAGE_CONFLICT"

    # A different prefix under the same shared directory is a separate namespace.
    ok = api.put(
        f"/api/v1/sync/config?team_id={team_b}",
        json={"enabled": True, "provider": "local", "prefix": "other-prefix", "local_dir": str(shared)},
    ).raise_for_status().json()["data"]
    assert ok["enabled"] is True

    # Invite matching uses storage namespace (not credentials) and never creates a duplicate.
    invite = api.post("/api/v1/sync/invite/export").raise_for_status().json()["data"]
    before = len(team_sync.list_teams()["teams"])
    joined = api.post(
        "/api/v1/sync/invite/import",
        json={
            "invite_code": invite["invite_code"],
            "passphrase": "TeamA-Pass!",
            "member_name": "Invitee",
            "team_name": "Renamed via Invite",
        },
    ).raise_for_status().json()["data"]
    assert joined["team_id"] == "default"
    assert len(team_sync.list_teams()["teams"]) == before
    assert joined["team_name"] == "Renamed via Invite"


def test_invite_new_team_uses_unique_name_when_invited_name_taken(api, tmp_path):
    share_a, share_b = tmp_path / "alpha-share", tmp_path / "beta-share"
    _configure_team(api, None, share_a, "alpha-prefix", "AlphaPass!")
    renamed = api.put("/api/v1/sync/teams/default", json={"name": "Alpha"}).raise_for_status().json()["data"]
    assert renamed["team_name"] == "Alpha"
    invite_alpha = api.post("/api/v1/sync/invite/export").raise_for_status().json()["data"]
    assert invite_alpha["team_name"] == "Alpha"

    # Move the default team to a different namespace while keeping the name "Alpha".
    _configure_team(api, None, share_b, "beta-prefix", "BetaPass!")
    imported = api.post(
        "/api/v1/sync/invite/import",
        json={"invite_code": invite_alpha["invite_code"], "passphrase": "AlphaPass!", "member_name": "New-Mac"},
    ).raise_for_status().json()["data"]
    assert imported["team_id"] != "default"
    assert imported["team_name"] == "Alpha (2)"
    names = [t["name"] for t in imported["teams"]]
    assert len(names) == len(set(names))

    # Importing an invite whose team name collides with another team must not rename/fail an existing match.
    invite_beta = api.post("/api/v1/sync/invite/export").raise_for_status().json()["data"]
    joined = api.post(
        "/api/v1/sync/invite/import",
        json={
            "invite_code": invite_beta["invite_code"],
            "passphrase": "BetaPass!",
            "team_name": "Alpha (2)",
            "member_name": "Beta-Mac",
        },
    ).raise_for_status().json()["data"]
    assert joined["team_id"] == "default"
    assert joined["team_name"] == "Alpha"


def test_concurrent_team_creations_do_not_lose_updates(data_dir):
    from concurrent.futures import ThreadPoolExecutor

    db.init_db()
    names = [f"并发团队-{i}" for i in range(5)]

    def _create(name):
        return team_sync.create_team(name)

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_create, names))
    team_names = {t["name"] for t in team_sync.list_teams()["teams"]}
    assert {r["team_name"] for r in results} <= team_names
    assert set(names) <= team_names
    assert len(team_sync.list_teams()["teams"]) == 6


def test_deleting_profile_clears_team_binding_and_sync_records(api, tmp_path):
    pid = _seed_profile(api, "Cleanup-Window")
    team_b = api.post("/api/v1/sync/teams", json={"name": "Cleanup Team"}).raise_for_status().json()["data"]["team_id"]
    _configure_team(api, team_b, tmp_path / "cleanup-share", "cleanup", "CleanupPass!")
    api.put(f"/api/v1/sync/profiles/{pid}/team", json={"team_id": team_b}).raise_for_status()
    team_sync.push_profile(pid)

    def _state_rows():
        with db.session() as conn:
            team_sync._ensure_sync_table(conn)
            binding = conn.execute("SELECT COUNT(*) FROM profile_sync_team WHERE profile_id=?", (pid,)).fetchone()[0]
            state = conn.execute("SELECT COUNT(*) FROM profile_sync_state WHERE profile_id=?", (pid,)).fetchone()[0]
        return binding, state

    assert _state_rows() == (1, 1)
    # Trash + restore keeps the team binding and baseline for the restored window.
    api.post(f"/api/v1/profiles/{pid}/trash").raise_for_status()
    api.post(f"/api/v1/trash/profiles/{pid}/restore").raise_for_status()
    assert _state_rows() == (1, 1)
    # Permanent purge from the recycle bin removes both.
    api.post(f"/api/v1/profiles/{pid}/trash").raise_for_status()
    api.delete(f"/api/v1/trash/profiles/{pid}").raise_for_status()
    assert _state_rows() == (0, 0)


def test_list_teams_reports_unbound_profile_count(api):
    pid = _seed_profile(api, "Unbound-Count")
    listing = api.get("/api/v1/sync/teams").raise_for_status().json()["data"]
    assert listing["unbound_profile_count"] == 1
    status = api.get("/api/v1/sync/status").raise_for_status().json()["data"]
    assert status["unbound_profile_count"] == 1
    default_team = team_sync.get_default_team_id()
    api.put(f"/api/v1/sync/profiles/{pid}/team", json={"team_id": default_team}).raise_for_status()
    listing2 = api.get("/api/v1/sync/teams").raise_for_status().json()["data"]
    assert listing2["unbound_profile_count"] == 0
    status2 = api.get("/api/v1/sync/status").raise_for_status().json()["data"]
    assert status2["unbound_profile_count"] == 0


def test_sync_config_and_status_require_valid_team(api, tmp_path):
    assert api.get("/api/v1/sync/config?team_id=tm_missing").status_code == 404
    assert api.get("/api/v1/sync/status?team_id=tm_missing").status_code == 404
    assert api.put("/api/v1/sync/config?team_id=tm_missing", json={"enabled": False}).status_code == 404

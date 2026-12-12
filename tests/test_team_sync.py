"""End-to-end tests for Stage 1 Team Collaboration (E2EE .mskin bundles, BYOS sync & lease locks)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from platforms import current as host_platform
from moltskin.services.core import cookies as cookie_store, db, main, secret_store, security, sync_storage, team_sync


@pytest.fixture
def api(data_dir):
    with TestClient(main.app, headers={"Authorization": f"Bearer {security.get_token()}"}) as client:
        yield client


def _seed_profile_with_proxy_and_cookie(api, name: str = "Team-US-01"):
    px = api.post(
        "/api/v1/proxies",
        json={
            "name": "us-isp",
            "protocol": "socks5",
            "host": "198.51.100.77",
            "port": 10001,
            "username": "team_px_u",
            "password": "TeamProxySecret99!",
        },
    ).raise_for_status().json()["data"]
    prof = api.post(
        "/api/v1/profiles",
        json={
            "name": name,
            "social_platform": "tiktok",
            "account_username": "ops01@team.example",
            "account_password": "TeamAccountSecret88!",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "proxy_id": px["id"],
            "remark": "shared team account",
        },
    ).raise_for_status().json()["data"]
    cookie_store.write_cookies(
        prof["user_data_dir"],
        [{"name": "sessionid", "value": "tok_team_cookie_777", "domain": ".tiktok.com", "path": "/", "secure": True}],
        mode="replace",
        engine="chromium",
    )
    return prof, px


def test_mskin_bundle_e2ee_export_import_and_cross_os_guard(api, monkeypatch):
    prof, _ = _seed_profile_with_proxy_and_cookie(api, "Bundle-Source")

    # Export E2EE .mskin bundle
    exp = api.post(
        f"/api/v1/sync/profiles/{prof['id']}/export-bundle",
        json={"passphrase": "TeamPass2026!", "include_state": True},
    )
    assert exp.status_code == 200
    bundle = exp.content
    assert bundle.startswith(team_sync.BUNDLE_MAGIC)
    # Zero plaintext leakage inside encrypted bundle
    for secret in (b"TeamAccountSecret88!", b"TeamProxySecret99!", b"JBSWY3DPEHPK3PXP", b"tok_team_cookie_777"):
        assert secret not in bundle

    # Wrong passphrase rejected
    bad = api.post(
        "/api/v1/sync/import-bundle",
        files={"file": ("src.mskin", bundle, "application/octet-stream")},
        data={"passphrase": "WrongPassword", "mode": "new"},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "WRONG_PASSPHRASE"

    # Cross-OS import triggers 409 warning unless allow_cross_os=true
    fake_other_os = "windows" if host_platform.family != "windows" else "macos"
    monkeypatch.setattr(team_sync.host_platform, "family", fake_other_os)
    blocked = api.post(
        "/api/v1/sync/import-bundle",
        files={"file": ("src.mskin", bundle, "application/octet-stream")},
        data={"passphrase": "TeamPass2026!", "mode": "new", "allow_cross_os": "false"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "CROSS_OS_MISMATCH"

    # Allowing cross-OS restores full profile, credentials, proxy, and portable cookies
    restored = api.post(
        "/api/v1/sync/import-bundle",
        files={"file": ("src.mskin", bundle, "application/octet-stream")},
        data={"passphrase": "TeamPass2026!", "mode": "new", "allow_cross_os": "true"},
    ).raise_for_status().json()["data"]
    assert restored["profile_id"] != prof["id"]
    assert restored["cookies_applied"] == 1
    assert restored["proxy_bound"] is True
    assert restored["cross_os"] is True

    with db.session() as conn:
        row = conn.execute("SELECT * FROM profiles WHERE id=?", (restored["profile_id"],)).fetchone()
        assert secret_store.decrypt(row["account_password"]) == "TeamAccountSecret88!"
        assert secret_store.decrypt(row["totp_secret"]) == "JBSWY3DPEHPK3PXP"
    restored_cookies = cookie_store.read_cookies(row["user_data_dir"], engine="chromium")
    assert any(c["name"] == "sessionid" and c["value"] == "tok_team_cookie_777" for c in restored_cookies)


def test_byos_local_folder_team_sync_invite_locks_and_two_way_sync(api, tmp_path):
    shared_dir = tmp_path / "team-nas-share"
    prof, _ = _seed_profile_with_proxy_and_cookie(api, "Shared-Store-01")

    # Configure local shared folder sync backend
    saved = api.put(
        "/api/v1/sync/config",
        json={
            "enabled": True,
            "provider": "local",
            "member_name": "Alice-Mac",
            "prefix": "acme-ops",
            "local_dir": str(shared_dir),
            "passphrase": "AcmeTeamSecret!",
            "auto_lock_pull": True,
            "auto_push_on_close": True,
        },
    ).raise_for_status().json()["data"]
    assert saved["enabled"] is True
    assert saved["has_passphrase"] is True
    assert "AcmeTeamSecret!" not in json.dumps(saved)

    # Connection probe succeeds
    probe = api.post("/api/v1/sync/test", json={}).raise_for_status().json()["data"]
    assert probe["ok"] is True

    # Invite code export & import roundtrip
    invite = api.post("/api/v1/sync/invite/export").raise_for_status().json()["data"]
    assert invite["invite_code"].startswith(team_sync.INVITE_PREFIX)
    joined = api.post(
        "/api/v1/sync/invite/import",
        json={"invite_code": invite["invite_code"], "passphrase": "AcmeTeamSecret!", "member_name": "Bob-Win"},
    ).raise_for_status().json()["data"]
    assert joined["enabled"] is True
    assert joined["member_name"] == "Bob-Win"

    # Push profile to shared folder -> stored files must be ciphertext only
    pushed = api.post(f"/api/v1/sync/profiles/{prof['id']}/push", json={}).raise_for_status().json()["data"]
    assert pushed["revision"] == 1
    manifest_disk = (shared_dir / "acme-ops" / "profiles" / prof["id"] / "manifest.enc").read_bytes()
    state_disk = (shared_dir / "acme-ops" / "profiles" / prof["id"] / "state.enc").read_bytes()
    assert b"TeamAccountSecret88!" not in manifest_disk
    assert b"tok_team_cookie_777" not in state_disk

    # Simulate another teammate holding an active lease lock
    lock_file = shared_dir / "acme-ops" / "locks" / f"{prof['id']}.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(
        json.dumps({
            "profile_id": prof["id"],
            "holder": "张三-Win",
            "device_id": "dev_other_teammate",
            "host_os": "windows",
            "acquired_at": db.now(),
            "heartbeat_at": db.now(),
            "lease_ttl": 120,
        }),
        encoding="utf-8",
    )

    st = api.get("/api/v1/sync/status").raise_for_status().json()["data"]
    assert prof["id"] in st["locks"]
    assert st["locks"][prof["id"]]["holder"] == "张三-Win"
    assert st["locks"][prof["id"]]["held_by_me"] is False

    # Launching / acquiring lock must fail closed with 409 TEAM_PROFILE_LOCKED
    with pytest.raises(team_sync.TeamSyncError) as exc_info:
        team_sync.on_before_launch(prof["id"])
    assert exc_info.value.code == "TEAM_PROFILE_LOCKED"
    assert "张三-Win" in exc_info.value.message

    # Force unlock clears the teammate lock
    unlocked = api.post(f"/api/v1/sync/profiles/{prof['id']}/unlock", json={"force": True}).raise_for_status().json()["data"]
    assert unlocked["released"] is True
    assert not lock_file.exists()

    # Delete local profile then run two-way sync_now -> pulls it right back from team storage!
    api.delete(f"/api/v1/profiles/{prof['id']}?delete_data=true").raise_for_status()
    assert api.get("/api/v1/profiles").json()["data"]["items"] == []

    synced = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert synced["pulled"] == 1
    items = api.get("/api/v1/profiles").json()["data"]["items"]
    assert len(items) == 1 and items[0]["id"] == prof["id"]


def test_s3_sigv4_signing_and_webdav_storage_against_local_server():
    # 1) Verify S3 SigV4 produces canonical AWS4-HMAC-SHA256 headers
    s3 = sync_storage.S3SigV4Storage(
        endpoint="https://example.r2.cloudflarestorage.com",
        bucket="team-bucket",
        access_key="AKIA_TEST",
        secret_key="SECRET_TEST",
        region="auto",
        prefix="ws",
    )
    hdrs = s3._signed_headers("PUT", "/team-bucket/ws/a.enc", "example.r2.cloudflarestorage.com", payload=b"hello")
    assert hdrs["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA_TEST/")
    assert "Signature=" in hdrs["Authorization"]
    assert len(hdrs["x-amz-content-sha256"]) == 64

    # 2) Verify WebDAV backend end-to-end against an in-process mock WebDAV server
    store: dict[str, bytes] = {}

    class _MockDAV(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_MKCOL(self):
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_PUT(self):
            length = int(self.headers.get("Content-Length") or 0)
            path = unquote(self.path).strip("/")
            store[path] = self.rfile.read(length)
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            path = unquote(self.path).strip("/")
            if path not in store:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = store[path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_DELETE(self):
            path = unquote(self.path).strip("/")
            store.pop(path, None)
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_PROPFIND(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            req_dir = unquote(self.path).strip("/")
            items_xml = []
            seen_dirs = set()
            prefix = req_dir + "/" if req_dir else ""
            for k in sorted(store.keys()):
                if not k.startswith(prefix):
                    continue
                rest = k[len(prefix) :]
                if "/" in rest:
                    sub = rest.split("/", 1)[0]
                    full_d = f"/{prefix}{sub}/"
                    if full_d not in seen_dirs:
                        seen_dirs.add(full_d)
                        items_xml.append(f"<d:response><d:href>{full_d}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>")
                else:
                    items_xml.append(f"<d:response><d:href>/{k}</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>")
            body = f'<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:">{"".join(items_xml)}</d:multistatus>'.encode("utf-8")
            self.send_response(207)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockDAV)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        dav = sync_storage.WebDAVStorage(f"http://127.0.0.1:{srv.server_port}/dav", username="u", password="p", prefix="team1")
        assert dav.test_connection()["ok"] is True
        dav.put_bytes("profiles/pf_1/manifest.enc", b"cipher-1")
        assert dav.get_bytes("profiles/pf_1/manifest.enc") == b"cipher-1"
        assert dav.list_keys("profiles") == ["profiles/pf_1/manifest.enc"]
        dav.delete("profiles/pf_1/manifest.enc")
        assert dav.get_bytes("profiles/pf_1/manifest.enc") is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_team_sync_security_scope_and_ui_rendered(api):
    # Auth required
    denied = {"Authorization": "Bearer invalid"}
    assert api.get("/api/v1/sync/config", headers=denied).status_code == 401
    assert api.post("/api/v1/sync/now", headers=denied).status_code == 401

    # Read-only & browser-control tokens cannot access team sync endpoints (requires update/admin)
    ro = security.create_scoped_token(name="ro", scopes=["read-only", "browser-control"])
    ro_hdr = {"Authorization": f"Bearer {ro['token']}"}
    assert api.get("/api/v1/sync/config", headers=ro_hdr).status_code == 403
    assert api.post("/api/v1/sync/now", headers=ro_hdr).status_code == 403

    # Settings panel + modals + team-sync.js served cleanly (200)
    from moltskin.services.core.web_templates import render_index_html

    html = render_index_html(Path(__file__).resolve().parents[1] / "web")
    assert 'id="teamSyncPanelCard"' in html
    assert 'id="teamInviteMask"' in html
    assert 'id="bundleExportMask"' in html
    assert 'id="bundleImportMask"' in html
    assert 'id="tsConflictsBox"' in html
    assert 'id="winTeamSyncBtn"' in html
    assert '/js/team-sync.js' in html
    assert api.get("/js/team-sync.js").status_code == 200


def test_three_way_hash_sync_conflict_detection_and_vault_refresh(api, tmp_path):
    shared_dir = tmp_path / "team-3way"
    prof, _ = _seed_profile_with_proxy_and_cookie(api, "ThreeWay-01")
    api.put(
        "/api/v1/sync/config",
        json={
            "enabled": True,
            "provider": "local",
            "member_name": "Device-A",
            "prefix": "ws3",
            "local_dir": str(shared_dir),
            "passphrase": "StrongTeamKey!",
        },
    ).raise_for_status()

    # 1) Initial sync pushes v1; immediate re-sync reports unchanged (zero redundant push)
    s1 = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert s1["pushed"] == 1 and s1["pulled"] == 0
    s2 = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert s2["pushed"] == 0 and s2["pulled"] == 0 and s2["unchanged"] == 1

    # 2) Edit profile locally -> 3-way hash detects local_dirty and automatically pushes v2!
    api.patch(
        f"/api/v1/profiles/{prof['id']}",
        json={"remark": "edited locally", "account_password": "UpdatedLocalPwd!"},
    ).raise_for_status()
    s3 = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert s3["pushed"] == 1 and s3["conflicts"] == []
    assert s3["pushed_items"][0]["revision"] == 2

    # 3) True divergence: remote advances to v3 while local ALSO changes -> conflict recorded, zero overwrite!
    storage = sync_storage.LocalFolderStorage(shared_dir, prefix="ws3")
    raw_mf = storage.get_bytes(f"profiles/{prof['id']}/manifest.enc")
    remote_mf = json.loads(team_sync.decrypt_envelope(raw_mf, "StrongTeamKey!").decode("utf-8"))
    remote_mf["revision"] = 3
    remote_mf["updated_by"] = "Teammate-B"
    remote_mf["profile"]["remark"] = "teammate remote edit"
    remote_mf["profile"]["account_password"] = "TeammateNewPwd!"
    storage.put_bytes(
        f"profiles/{prof['id']}/manifest.enc",
        team_sync.encrypt_envelope(json.dumps(remote_mf, ensure_ascii=False).encode("utf-8"), "StrongTeamKey!"),
    )
    api.patch(f"/api/v1/profiles/{prof['id']}", json={"remark": "conflicting local edit"}).raise_for_status()

    s4 = api.post("/api/v1/sync/now", json={}).raise_for_status().json()["data"]
    assert len(s4["conflicts"]) == 1
    assert s4["pushed"] == 0 and s4["pulled"] == 0
    st = api.get("/api/v1/sync/status").raise_for_status().json()["data"]
    assert len(st["conflicts"]) == 1

    # 4) Resolving via pull updates local profile + refreshes Vault password + clears conflict
    api.post(f"/api/v1/sync/profiles/{prof['id']}/pull", json={"allow_cross_os": True}).raise_for_status()
    with db.session() as conn:
        prow = conn.execute("SELECT remark, account_password FROM profiles WHERE id=?", (prof["id"],)).fetchone()
        vrow = conn.execute("SELECT password_enc FROM vault_items WHERE profile_id=?", (prof["id"],)).fetchone()
        assert prow["remark"] == "teammate remote edit"
        assert secret_store.decrypt(prow["account_password"]) == "TeammateNewPwd!"
        assert secret_store.decrypt(vrow["password_enc"]) == "TeammateNewPwd!"
    st_after = api.get("/api/v1/sync/status").raise_for_status().json()["data"]
    assert st_after["conflicts"] == []


def test_lock_token_guard_launch_abort_and_storage_security(api, tmp_path):
    shared_dir = tmp_path / "team-locks"
    prof, _ = _seed_profile_with_proxy_and_cookie(api, "Lock-Test-01")
    api.put(
        "/api/v1/sync/config",
        json={
            "enabled": True,
            "provider": "local",
            "member_name": "Device-A",
            "prefix": "lk",
            "local_dir": str(shared_dir),
            "passphrase": "LockSecret!",
        },
    ).raise_for_status()

    # Stale lock token cannot delete a newer session's lock
    doc1 = team_sync.acquire_lock(prof["id"])
    doc2 = team_sync.acquire_lock(prof["id"], force=True)
    assert doc1["lock_token"] != doc2["lock_token"]

    stale_rel = team_sync.release_lock(prof["id"], expected_token=doc1["lock_token"])
    assert stale_rel["released"] is False
    assert (shared_dir / "lk" / "locks" / f"{prof['id']}.lock").is_file()

    # Launch abort immediately releases matching token
    team_sync.on_launch_aborted(prof["id"], doc2["lock_token"])
    assert not (shared_dir / "lk" / "locks" / f"{prof['id']}.lock").exists()

    # release_all_my_locks cleans up every held lock on graceful quit
    team_sync.acquire_lock(prof["id"])
    assert team_sync.release_all_my_locks() == 1
    assert not (shared_dir / "lk" / "locks" / f"{prof['id']}.lock").exists()

    # LocalFolderStorage rejects symlinks escaping sync root
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    storage = sync_storage.LocalFolderStorage(shared_dir, prefix="lk")
    (storage.root / "escape.txt").symlink_to(outside)
    with pytest.raises(sync_storage.SyncStorageError):
        storage.get_bytes("escape.txt")

    # S3 XML error parser returns human-readable Chinese guidance and rejects XXE
    import httpx

    fake_resp = httpx.Response(
        403,
        content=b'<?xml version="1.0"?><Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>',
    )
    msg = sync_storage._parse_s3_error(fake_resp, "写入")
    assert "AccessDenied" in msg and "权限" in msg
    with pytest.raises(sync_storage.SyncStorageError):
        sync_storage._safe_xml_parse(b'<!DOCTYPE foo [<!ENTITY xxe "boom">]><r/>', "test")

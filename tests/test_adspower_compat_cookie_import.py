"""Regression tests for AdsPower-compatible cookie import (``user/create`` & ``user/update``).

The compat layer used to call ``cookie_store.parse_cookies``, which does not exist on
``moltskin.services.core.cookies`` — the real entry point is ``parse_payload``. Any
AdsPower request carrying a ``cookie`` field therefore raised ``AttributeError``
(HTTP 500) instead of importing the cookies.

The same tests pin Issue #182: an invalid ``cookie`` payload must be rejected *before* the
profile row is updated, so a failed ``user/update`` leaves the stored profile untouched.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from moltskin.services.core import (
    adspower_compat,
    cookies as cookie_store,
    db,
    main,
    security,
)

COOKIES = [
    {"name": "sid", "value": "ap_cookie_1", "domain": ".example.com", "path": "/"},
    {"name": "token", "value": "ap_cookie_2", "domain": ".example.com", "path": "/"},
]
NETSCAPE_COOKIE = "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\tsid\tap_netscape_1\n"


def _profile_row(pid: str):
    with db.session() as conn:
        return conn.execute("SELECT * FROM profiles WHERE id=?", (pid,)).fetchone()


def _cookies_on_disk(pid: str) -> list[dict]:
    return cookie_store.read_cookies(Path(_profile_row(pid)["user_data_dir"]), engine="chromium")


def _master_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {security.get_token()}"}


def test_adspower_user_create_imports_cookie_list(data_dir):
    db.init_db()
    created = adspower_compat.op_user_create({"name": "AP-Cookie-01", "cookie": COOKIES})
    assert created["code"] == 0, created
    loaded = _cookies_on_disk(created["data"]["id"])
    assert {(c["name"], c["value"]) for c in loaded} == {
        ("sid", "ap_cookie_1"),
        ("token", "ap_cookie_2"),
    }


def test_adspower_user_create_imports_netscape_cookie_string(data_dir):
    db.init_db()
    created = adspower_compat.op_user_create({"name": "AP-Cookie-02", "cookie": NETSCAPE_COOKIE})
    assert created["code"] == 0, created
    loaded = _cookies_on_disk(created["data"]["id"])
    assert [(c["name"], c["value"]) for c in loaded] == [("sid", "ap_netscape_1")]


def test_adspower_user_create_rejects_invalid_cookie_without_creating_profile(data_dir):
    db.init_db()
    created = adspower_compat.op_user_create({"name": "AP-Cookie-Bad", "cookie": "{not valid json"})
    assert created["code"] != 0
    assert "Invalid cookie format" in created["msg"]
    with db.session() as conn:
        count = conn.execute("SELECT COUNT(*) FROM profiles WHERE name LIKE 'AP-Cookie-Bad%'").fetchone()[0]
    assert count == 0


def test_adspower_user_update_replaces_cookies(data_dir):
    db.init_db()
    created = adspower_compat.op_user_create({"name": "AP-Cookie-Upd"})
    pid = created["data"]["id"]

    updated = adspower_compat.op_user_update(
        {
            "user_id": pid,
            "cookie": [{"name": "sid", "value": "ap_cookie_v2", "domain": ".example.com", "path": "/"}],
        }
    )
    assert updated["code"] == 0, updated
    loaded = _cookies_on_disk(pid)
    assert [(c["name"], c["value"]) for c in loaded] == [("sid", "ap_cookie_v2")]


def test_adspower_user_update_invalid_cookie_leaves_profile_unchanged(data_dir):
    db.init_db()
    created = adspower_compat.op_user_create({"name": "AP-Cookie-Atomic", "remark": "before"})
    pid = created["data"]["id"]

    updated = adspower_compat.op_user_update(
        {
            "user_id": pid,
            "name": "AP-Cookie-Atomic-Renamed",
            "remark": "after",
            "cookie": "not-a-cookie-payload",
        }
    )
    assert updated["code"] != 0
    assert "Invalid cookie format" in updated["msg"]

    row = _profile_row(pid)
    assert row["name"] == "AP-Cookie-Atomic"
    assert row["remark"] == "before"
    assert _cookies_on_disk(pid) == []


def test_adspower_http_routes_accept_cookie_payload(data_dir):
    db.init_db()
    api = TestClient(main.app, base_url="http://127.0.0.1:8765")

    created = api.post(
        "/api/v1/compat/adspower/api/v1/user/create",
        headers=_master_headers(),
        json={"name": "AP-Cookie-HTTP", "cookie": COOKIES},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["code"] == 0, body
    pid = body["data"]["id"]
    assert len(_cookies_on_disk(pid)) == 2

    updated = api.post(
        "/api/v1/compat/adspower/api/v1/user/update",
        headers=_master_headers(),
        json={"user_id": pid, "cookie": NETSCAPE_COOKIE},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["code"] == 0, updated.text
    assert [(c["name"], c["value"]) for c in _cookies_on_disk(pid)] == [("sid", "ap_netscape_1")]

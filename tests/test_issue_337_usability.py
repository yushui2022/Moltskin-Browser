"""Regression tests for Issue #337 usability enhancements:
1. Custom browser groups + tags first-class filtering, columns, and quick editors
2. Proxy grouping & naming (DB migration, CRUD, batch-group, group rename, edit modal)
3. Browser window list right-click context menu (single + multi-select batch)
4. One-click inline proxy switcher on browser window list
"""

from __future__ import annotations

import os
from pathlib import Path
import socket
import sqlite3
import threading
import time

from fastapi.testclient import TestClient
import pytest
import uvicorn

from moltskin.services.core import config, db, main, security


@pytest.fixture
def api_client(data_dir):
    with TestClient(main.app, base_url="http://127.0.0.1:7878") as client:
        client.headers["Authorization"] = f"Bearer {security.get_token()}"
        yield client


def test_proxy_group_and_rename_api_preserves_status(api_client):
    # 1. Create proxies with and without group_name
    p1 = api_client.post(
        "/api/v1/proxies",
        json={
            "name": "US-Res-01",
            "group_name": "美区住宅",
            "protocol": "http",
            "host": "198.51.100.11",
            "port": 8080,
        },
    ).raise_for_status().json()["data"]
    assert p1["group_name"] == "美区住宅"

    p2 = api_client.post(
        "/api/v1/proxies",
        json={
            "name": "JP-ISP-01",
            "group_name": "日本ISP",
            "protocol": "socks5",
            "host": "198.51.100.12",
            "port": 1080,
        },
    ).raise_for_status().json()["data"]
    assert p2["group_name"] == "日本ISP"

    # Mark p1 as ok in DB to ensure rename/regroup preserves check status
    with db.session() as conn:
        conn.execute("UPDATE proxies SET status='ok', exit_ip='198.51.100.11', latency_ms=42 WHERE id=?", (p1["id"],))

    # 2. Rename & regroup via PATCH must NOT reset status to unchecked
    api_client.patch(
        f"/api/v1/proxies/{p1['id']}",
        json={"name": "US-TikTok-主号", "group_name": "美区精品"},
    ).raise_for_status()
    listed = {x["id"]: x for x in api_client.get("/api/v1/proxies").raise_for_status().json()["data"]}
    assert listed[p1["id"]]["name"] == "US-TikTok-主号"
    assert listed[p1["id"]]["group_name"] == "美区精品"
    assert listed[p1["id"]]["status"] == "ok"

    # 3. Bulk import with default_group_name and per-item override
    bulk_res = api_client.post(
        "/api/v1/proxies/bulk",
        json={
            "default_group_name": "批量导入组",
            "proxies": [
                {"name": "Bulk-A", "protocol": "http", "host": "198.51.100.21", "port": 8081},
                {"name": "Bulk-B", "group_name": "自定义组", "protocol": "http", "host": "198.51.100.22", "port": 8082},
            ],
        },
    ).raise_for_status().json()["data"]
    assert bulk_res["created"] == 2
    by_name = {x["name"]: x for x in api_client.get("/api/v1/proxies").raise_for_status().json()["data"]}
    assert by_name["Bulk-A"]["group_name"] == "批量导入组"
    assert by_name["Bulk-B"]["group_name"] == "自定义组"

    # 4. Batch-group update moves selected proxies cleanly while preserving status
    batch_res = api_client.post(
        "/api/v1/proxies/batch-group",
        json={"ids": [p1["id"], p2["id"]], "group_name": "统一出海组"},
    ).raise_for_status().json()["data"]
    assert batch_res["updated"] == 2
    listed2 = {x["id"]: x for x in api_client.get("/api/v1/proxies").raise_for_status().json()["data"]}
    assert listed2[p1["id"]]["group_name"] == "统一出海组"
    assert listed2[p1["id"]]["status"] == "ok"
    assert listed2[p2["id"]]["group_name"] == "统一出海组"

    # 5. Group rename renames across all proxies; empty new_name clears group cleanly
    ren_res = api_client.post(
        "/api/v1/proxies/groups/rename",
        json={"old_name": "统一出海组", "new_name": "核心静态IP"},
    ).raise_for_status().json()["data"]
    assert ren_res["updated"] == 2
    listed3 = {x["id"]: x for x in api_client.get("/api/v1/proxies").raise_for_status().json()["data"]}
    assert listed3[p1["id"]]["group_name"] == "核心静态IP"
    assert listed3[p2["id"]]["group_name"] == "核心静态IP"

    # 6. Profile serialization exposes nested proxy.group_name
    prof = api_client.post("/api/v1/profiles", json={"name": "Win-Proxy-Grp", "proxy_id": p1["id"]}).raise_for_status().json()["data"]
    fetched = api_client.get(f"/api/v1/profiles/{prof['id']}").raise_for_status().json()["data"]
    assert fetched["proxy"]["id"] == p1["id"]
    assert fetched["proxy"]["group_name"] == "核心静态IP"

    # Clear group via rename to empty string
    clr_res = api_client.post(
        "/api/v1/proxies/groups/rename",
        json={"old_name": "核心静态IP", "new_name": ""},
    ).raise_for_status().json()["data"]
    assert clr_res["updated"] == 2
    listed4 = {x["id"]: x for x in api_client.get("/api/v1/proxies").raise_for_status().json()["data"]}
    assert listed4[p1["id"]]["group_name"] == ""


def test_legacy_proxies_table_migrates_group_name_column(data_dir):
    # Pre-create a legacy proxies table lacking group_name, then run db.init_db() (real upgrade path)
    db_path = config.DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE proxies (
          id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          protocol TEXT NOT NULL CHECK (protocol IN ('http','https','socks5','socks5-tls','ssh')),
          host TEXT NOT NULL,
          port INTEGER NOT NULL,
          username TEXT,
          password TEXT,
          ssh_private_key TEXT NOT NULL DEFAULT '',
          ssh_passphrase TEXT NOT NULL DEFAULT '',
          exit_ip TEXT,
          country TEXT,
          timezone TEXT,
          latitude REAL,
          longitude REAL,
          latency_ms INTEGER,
          isp_org TEXT,
          ip_type TEXT,
          purity_score INTEGER,
          usage_label TEXT,
          google_country TEXT,
          google_status TEXT,
          google_captcha INTEGER,
          relay_mode TEXT NOT NULL DEFAULT 'inherit',
          relay_url TEXT NOT NULL DEFAULT '',
          relay_proxy_id TEXT,
          refresh_url TEXT NOT NULL DEFAULT '',
          auto_refresh INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'unchecked',
          last_checked_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        INSERT INTO proxies (id, name, protocol, host, port, status, created_at, updated_at)
        VALUES ('px_old', 'Legacy Node', 'http', '198.51.100.5', 8080, 'ok', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    db.init_db()
    with db.session() as upgraded:
        cols = {r["name"] for r in upgraded.execute("PRAGMA table_info(proxies)")}
        assert "group_name" in cols
        row = upgraded.execute("SELECT name, group_name, status FROM proxies WHERE id='px_old'").fetchone()
        assert (row["name"], row["group_name"], row["status"]) == ("Legacy Node", "", "ok")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(
    os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1",
    reason="requires installed Chromium + Playwright for live panel UI test",
)
def test_live_ui_issue_337_groups_tags_contextmenu_and_quick_proxy(data_dir):
    from playwright.sync_api import sync_playwright
    from moltskin._chromium import native as chromium_native

    db.init_db()
    with TestClient(main.app, base_url="http://127.0.0.1:7878") as seed_client:
        seed_client.headers["Authorization"] = f"Bearer {security.get_token()}"
        g1 = seed_client.post("/api/v1/groups", json={"name": "TikTok美区"}).raise_for_status().json()["data"]
        g2 = seed_client.post("/api/v1/groups", json={"name": "亚马逊主店"}).raise_for_status().json()["data"]
        px1 = seed_client.post(
            "/api/v1/proxies",
            json={"name": "LA住宅-01", "group_name": "美区住宅", "protocol": "http", "host": "198.51.100.31", "port": 8080},
        ).raise_for_status().json()["data"]
        px2 = seed_client.post(
            "/api/v1/proxies",
            json={"name": "东京ISP-02", "group_name": "日本ISP", "protocol": "socks5", "host": "198.51.100.32", "port": 1080},
        ).raise_for_status().json()["data"]
        with db.session() as conn:
            conn.execute("UPDATE proxies SET status='ok', country='US', exit_ip='198.51.100.31', latency_ms=55 WHERE id=?", (px1["id"],))
            conn.execute("UPDATE proxies SET status='ok', country='JP', exit_ip='198.51.100.32', latency_ms=38 WHERE id=?", (px2["id"],))
        pf1 = seed_client.post(
            "/api/v1/profiles",
            json={"name": "TikTok-US-01", "group_id": g1["id"], "tags": ["高权", "美区"], "proxy_id": px1["id"]},
        ).raise_for_status().json()["data"]
        seed_client.post(
            "/api/v1/profiles",
            json={"name": "AMZ-Shop-02", "group_id": g2["id"], "tags": ["店铺"]},
        ).raise_for_status()

    port = _free_port()
    config = uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    binary, _, _ = chromium_native.probe_capabilities(chromium_native.default_binary())
    capture_dir = Path(os.environ["MOLTSKIN_CAPTURE_337_DIR"]) if os.getenv("MOLTSKIN_CAPTURE_337_DIR") else None
    if capture_dir:
        capture_dir.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(binary), headless=True)
            try:
                page = browser.new_page(viewport={"width": 1380, "height": 860})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
                page.wait_for_selector(f'tr[data-profile-id="{pf1["id"]}"]', timeout=10000)

                # 1. Verify custom group & tag columns + filter buttons are visible and work
                assert page.locator("#customGroupFilterBtn").is_visible()
                assert page.locator("#tagFilterBtn").is_visible()
                row = page.locator(f'tr[data-profile-id="{pf1["id"]}"]')
                assert "TikTok美区" in row.inner_text()
                assert "高权" in row.inner_text()
                if capture_dir:
                    page.screenshot(path=str(capture_dir / "337_windows_groups_tags.png"))

                page.click("#customGroupFilterBtn")
                page.wait_for_selector('#pop [data-group-pick]', timeout=3000)
                page.click(f'#pop [data-group-pick="{g1["id"]}"]')
                page.wait_for_timeout(150)
                assert page.locator("#rows tr[data-profile-id]").count() == 1
                page.click('#filterChips [data-clear="all"]')
                page.wait_for_timeout(150)
                assert page.locator("#rows tr[data-profile-id]").count() == 2

                # Tag filter
                page.click("#tagFilterBtn")
                page.wait_for_selector('#pop [data-tag-pick="高权"]', timeout=3000)
                page.click('#pop [data-tag-pick="高权"]')
                page.wait_for_timeout(150)
                assert page.locator("#rows tr[data-profile-id]").count() == 1
                page.click('#filterChips [data-clear="all"]')
                page.wait_for_timeout(150)

                # 2. Right-click context menu on browser profile row
                row.click(button="right")
                page.wait_for_selector("#pop.show.is-ctx-menu", timeout=3000)
                ctx_text = page.locator("#pop").inner_text()
                for expected in ("快速切换代理", "移动自定义分组", "编辑自定义标签", "打开窗口", "移入回收站"):
                    assert expected in ctx_text
                assert "is-ctx-active" in (row.get_attribute("class") or "")
                if capture_dir:
                    page.screenshot(path=str(capture_dir / "337_context_menu.png"))
                page.keyboard.press("Escape")
                page.wait_for_timeout(100)
                assert not page.locator("#pop.show").is_visible()
                assert "is-ctx-active" not in (row.get_attribute("class") or "")

                # 3. One-click inline proxy switcher directly on profile row
                row.locator('[data-action="inline-proxy-pop"]').click()
                page.wait_for_selector("#pop.show.is-proxy-pop", timeout=3000)
                assert page.locator('#pop [data-inline-px-grp="日本ISP"]').is_visible()
                if capture_dir:
                    page.screenshot(path=str(capture_dir / "337_inline_proxy_switcher.png"))
                page.click('#pop [data-inline-px-grp="日本ISP"]')
                page.wait_for_timeout(100)
                page.click(f'#pop [data-inline-px-apply="{px2["id"]}"]')
                page.wait_for_timeout(400)
                assert "198.51.100.32" in row.inner_text()

                # 4. Proxies page: proxy group pills, group badge, and inline edit modal
                page.goto(f"http://127.0.0.1:{port}/#/proxies", wait_until="networkidle")
                page.wait_for_selector("#proxyGroupPills", timeout=5000)
                if capture_dir:
                    page.screenshot(path=str(capture_dir / "337_proxies_groups.png"))
                assert page.locator('#proxyGroupPills [data-proxy-grp-pick="美区住宅"]').is_visible()
                page.click('#proxyGroupPills [data-proxy-grp-pick="美区住宅"]')
                page.wait_for_timeout(150)
                assert page.locator("#proxyRows tr[data-proxy-id]").count() == 1

                # Edit proxy name + group via modal
                page.click(f'#proxyRows [data-proxy-edit="{px1["id"]}"]')
                page.wait_for_selector("#proxyEditMask[open]", timeout=3000)
                page.fill("#peName", "LA住宅-改名")
                page.fill("#peGroupName", "北美主力")
                page.click("#peSaveBtn")
                page.wait_for_timeout(400)
                page.click('#proxyGroupPills [data-proxy-grp-pick="all"]')
                page.wait_for_timeout(150)
                assert "LA住宅-改名" in page.locator("#proxyRows").inner_text()
                assert "北美主力" in page.locator("#proxyRows").inner_text()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)

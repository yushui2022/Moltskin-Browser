"""Tests for E-Commerce Ops (Store Guard, Patrol, Profit, VOC, Affiliates) and Email Windows."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from moltskin.services.core import db, ecommerce_ops, main
from moltskin.services.core.security import get_token


@pytest.fixture
def api(builtin_plugins):
    with TestClient(
        main.app,
        headers={"Authorization": f"Bearer {get_token()}"},
        raise_server_exceptions=True,
    ) as client:
        yield client


def _insert_proxy(px_id: str, name: str, host: str, port: int, exit_ip: str, country: str = "US") -> str:
    now_iso = db.now()
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO proxies (
              id, name, protocol, host, port, exit_ip, country, timezone, latency_ms, status, created_at, updated_at
            ) VALUES (?, ?, 'http', ?, ?, ?, ?, 'America/New_York', 42, 'ok', ?, ?)
            """,
            (px_id, name, host, port, exit_ip, country, now_iso, now_iso),
        )
    return px_id


def test_store_guard_pre_launch_iron_gate(api):
    s1 = api.post("/api/v1/profiles", json={"name": "Amazon-US-Flagship", "social_platform": "amazon"}).json()["data"]
    s2 = api.post("/api/v1/profiles", json={"name": "Amazon-US-SubStore", "social_platform": "amazon"}).json()["data"]

    # 1. Enable Store Guard on s1 with NO proxy bound -> must block launch with STORE_GUARD_NO_PROXY
    g1 = api.post(f"/api/v1/ecommerce-ops/profiles/{s1['id']}/store-guard", json={"store_guard_enabled": True}).json()["data"]
    assert g1["store_guard_enabled"] is True
    assert g1["isolation_ok"] is False

    res_no_px = api.post(f"/api/v1/profiles/{s1['id']}/launch")
    assert res_no_px.status_code == 409
    assert res_no_px.json()["error"]["code"] == "STORE_GUARD_NO_PROXY"

    # 2. Bind dedicated static ISP proxy and lock its exit IP -> isolation check passes
    px1 = _insert_proxy("px_shop_1", "US Static ISP #1", "198.51.100.10", 8001, "48.45.79.140")
    with db.session() as conn:
        conn.execute("UPDATE profiles SET proxy_id=? WHERE id=?", (px1, s1["id"]))
    g_locked = api.post(
        f"/api/v1/ecommerce-ops/profiles/{s1['id']}/store-guard",
        json={"store_guard_enabled": True, "lock_current_ip": True},
    ).json()["data"]
    assert g_locked["bound_exit_ip"] == "48.45.79.140"
    assert g_locked["isolation_ok"] is True

    with db.session() as conn:
        prof_row = conn.execute("SELECT * FROM profiles WHERE id=?", (s1["id"],)).fetchone()
        px_row = conn.execute("SELECT * FROM proxies WHERE id=?", (px1,)).fetchone()
        ecommerce_ops.check_pre_launch_store_guard(conn, prof_row, px_row)

    # 3. Assign another proxy with the SAME exit_ip to s2 -> must block launch with STORE_GUARD_IP_CONFLICT
    px_dup = _insert_proxy("px_shop_dup", "Accidental Shared IP", "198.51.100.99", 8002, "48.45.79.140")
    with db.session() as conn:
        conn.execute("UPDATE profiles SET proxy_id=? WHERE id=?", (px_dup, s2["id"]))

    res_conflict = api.post(f"/api/v1/profiles/{s1['id']}/launch")
    assert res_conflict.status_code == 409
    assert res_conflict.json()["error"]["code"] == "STORE_GUARD_IP_CONFLICT"

    # 4. Fix s2 onto a distinct IP, then simulate IP drift on px1 -> must block with STORE_GUARD_IP_DRIFT
    px2 = _insert_proxy("px_shop_2", "US Static ISP #2", "203.0.113.20", 8003, "203.0.113.55")
    with db.session() as conn:
        conn.execute("UPDATE profiles SET proxy_id=? WHERE id=?", (px2, s2["id"]))
        conn.execute("UPDATE proxies SET exit_ip='203.0.113.88' WHERE id=?", (px1,))

    res_drift = api.post(f"/api/v1/profiles/{s1['id']}/launch")
    assert res_drift.status_code == 409
    assert res_drift.json()["error"]["code"] == "STORE_GUARD_IP_DRIFT"


def test_ecommerce_dashboard_patrol_and_anti_hijack_monitor(api):
    px = _insert_proxy("px_tk_1", "US TikTok Shop IP", "192.0.2.15", 9000, "192.0.2.15")
    shop_win = api.post(
        "/api/v1/profiles",
        json={"name": "TikTokShop-US-Beauty", "social_platform": "tiktok", "proxy_id": px},
    ).json()["data"]
    buyer_win = api.post(
        "/api/v1/profiles",
        json={"name": "US-Buyer-Scout-01", "social_platform": "reddit"},
    ).json()["data"]

    store = api.post(
        "/api/v1/ecommerce-ops/stores",
        json={
            "profile_id": shop_win["id"],
            "platform": "TikTok Shop",
            "store_name": "GlowBeauty US Shop",
            "region": "US",
            "store_guard_enabled": True,
            "account_health_score": 96.5,
            "orders_today": 38,
            "gmv_today": 2890.40,
            "unshipped_urgent": 4,
            "low_stock_skus": 1,
        },
    )
    assert store.status_code == 201
    st_data = store.json()["data"]
    assert st_data["store_guard_enabled"] is True
    assert st_data["bound_exit_ip"] == "192.0.2.15"
    assert st_data["health_status"] == "urgent_action"

    # Guarded store window must NOT be allowed as a buyer scout for competitor/hijack scraping
    bad_listing = api.post(
        "/api/v1/ecommerce-ops/listings",
        json={
            "platform": "Amazon",
            "sku_or_asin": "B0CX92M8LP",
            "product_title": "Thunderbolt 4 Dock",
            "scout_profile_id": shop_win["id"],
            "our_price": 129.99,
            "buybox_price": 129.99,
            "seller_count": 1,
        },
    )
    assert bad_listing.status_code == 422

    # Valid buyer scout window + co-seller hijack (`seller_count=3`, `buybox_price=109.99`) -> hijack_alert=True
    ok_listing = api.post(
        "/api/v1/ecommerce-ops/listings",
        json={
            "platform": "Amazon",
            "sku_or_asin": "B0CX92M8LP",
            "product_title": "Thunderbolt 4 Dock",
            "scout_profile_id": buyer_win["id"],
            "our_price": 129.99,
            "buybox_price": 109.99,
            "seller_count": 3,
            "bsr_rank": 312,
            "rating": 4.8,
        },
    )
    assert ok_listing.status_code == 201
    lst = ok_listing.json()["data"]
    assert lst["hijack_alert"] is True
    assert lst["product_url"] == "https://www.amazon.com/dp/B0CX92M8LP"

    dash = api.get("/api/v1/ecommerce-ops/dashboard").json()["data"]
    assert dash["summary"]["total_stores"] >= 1
    assert dash["summary"]["guarded_stores"] >= 1
    assert dash["summary"]["hijack_alerts"] == 1
    assert dash["summary"]["total_orders_today"] == 38

    patrol_res = api.post("/api/v1/ecommerce-ops/stores/patrol-all", json={"auto_launch_slice": False}).json()["data"]
    assert patrol_res["patrolled_count"] >= 1

    csv_res = api.get("/api/v1/ecommerce-ops/stores/export.csv")
    assert csv_res.status_code == 200
    assert "GlowBeauty US Shop" in csv_res.text


def test_ecommerce_profit_calculator_cease_desist_voc_compliance_and_affiliates(api):
    # 1. Live unit-economics & break-even ROAS calculator + saved SKU pipeline
    calc = api.post(
        "/api/v1/ecommerce-ops/profit/calculate",
        json={
            "fx_rate": 7.20,
            "sale_price": 49.99,
            "cogs_cny": 54.0,
            "first_leg_cny": 18.0,
            "fulfillment_fee": 5.60,
            "platform_fee_pct": 15.0,
            "affiliate_or_ad_pct": 12.0,
            "return_rate_pct": 4.0,
            "other_cost": 0.50,
        },
    ).json()["data"]
    assert calc["landed_cogs_usd"] == 10.0
    assert calc["net_profit_usd"] > 15.0
    assert calc["margin_pct"] > 30.0
    assert calc["breakeven_roas"] > 1.0

    saved_sku = api.post(
        "/api/v1/ecommerce-ops/profit-models",
        json={
            "sku_name": "MagSafe Aluminum Charging Stand",
            "platform": "Amazon",
            "fx_rate": 7.20,
            "sale_price": 49.99,
            "cogs_cny": 54.0,
            "first_leg_cny": 18.0,
            "fulfillment_fee": 5.60,
            "platform_fee_pct": 15.0,
            "affiliate_or_ad_pct": 12.0,
            "return_rate_pct": 4.0,
            "stage": "evaluating",
        },
    )
    assert saved_sku.status_code == 201
    sku_id = saved_sku.json()["data"]["id"]
    moved = api.patch(f"/api/v1/ecommerce-ops/profit-models/{sku_id}", json={"stage": "sampling"}).json()["data"]
    assert moved["stage"] == "sampling"

    # 2. Hijack Cease & Desist warning letter + 1-click dispatch to Scraper Hub review job
    lst = api.post(
        "/api/v1/ecommerce-ops/listings",
        json={
            "platform": "Amazon",
            "sku_or_asin": "B0DK99X123",
            "product_title": "GaN 140W Desktop Charger",
            "our_price": 89.99,
            "buybox_price": 76.00,
            "seller_count": 4,
            "hijacker_names": "FastDealZ Store",
        },
    ).json()["data"]
    letter_res = api.post(
        f"/api/v1/ecommerce-ops/listings/{lst['id']}/warning-letter",
        json={"brand_name": "VoltCraft"},
    ).json()["data"]
    assert "FastDealZ Store" in letter_res["letter"]
    assert "VoltCraft" in letter_res["letter"]
    assert len(letter_res["checklist"]) == 3

    # 3. VOC After-Sales SLA + Platform Compliance Red-Line Blocker (no review manipulation!)
    voc = api.post(
        "/api/v1/ecommerce-ops/voc",
        json={
            "platform": "Amazon",
            "store_name": "VoltCraft US",
            "ticket_type": "return_dispute",
            "order_or_asin": "114-8829100-1234567",
            "buyer_handle": "Jordan K.",
            "rating": 1,
            "content": "One USB-C port arrived broken out of the box.",
        },
    )
    assert voc.status_code == 201
    voc_data = voc.json()["data"]
    assert voc_data["severity"] == "urgent_sla"
    assert "replacement" in voc_data["compliant_reply"].lower()

    # Attempting to save a ToS-violating "change your review / 5-star review" bribe MUST be rejected!
    illegal = api.patch(
        f"/api/v1/ecommerce-ops/voc/{voc_data['id']}",
        json={"compliant_reply": "We will send $20 if you change your review to a 5-star review."},
    )
    assert illegal.status_code == 422

    resolved = api.patch(
        f"/api/v1/ecommerce-ops/voc/{voc_data['id']}",
        json={"status": "resolved"},
    ).json()["data"]
    assert resolved["status"] == "resolved"

    # 4. TikTok Shop Affiliate Sample Seeding Tracker
    aff = api.post(
        "/api/v1/ecommerce-ops/affiliates",
        json={
            "platform": "TikTok Shop",
            "creator_handle": "desk_guru_us",
            "product_sku": "GaN 140W Charger",
            "commission_pct": 18.0,
            "sample_tracking_no": "940011189922001",
            "stage": "shipped",
            "orders_driven": 64,
            "gmv_driven": 5120.0,
        },
    )
    assert aff.status_code == 201
    aff_data = aff.json()["data"]
    assert aff_data["creator_handle"] == "@desk_guru_us"

    dash = api.get("/api/v1/ecommerce-ops/dashboard").json()["data"]
    assert dash["summary"]["saved_profit_skus"] == 1
    assert dash["summary"]["active_affiliates"] == 1
    assert dash["summary"]["affiliate_gmv_total"] == 5120.0


def test_ecommerce_quick_create_store_and_prune_false_positive_social_windows(api):
    # Social profile whose secondary tag mentions walmart must NOT be auto-discovered as a store
    social_win = api.post(
        "/api/v1/profiles",
        json={"name": "X · 推文运营号", "social_platform": "x,walmart"},
    ).json()["data"]

    # 1-click quick-create store without passing an existing profile_id
    px = _insert_proxy("px_amz_uk", "UK Amazon Dedicated", "198.51.100.77", 8080, "198.51.100.77", country="GB")
    created = api.post(
        "/api/v1/ecommerce-ops/stores",
        json={"platform": "Amazon", "region": "UK", "proxy_id": px},
    )
    assert created.status_code == 201
    st = created.json()["data"]
    assert st["platform"] == "Amazon"
    assert st["region"] == "UK"
    assert st["store_guard_enabled"] is True
    assert st["bound_exit_ip"] == "198.51.100.77"
    assert st["profile_id"] != social_win["id"]

    dash = api.get("/api/v1/ecommerce-ops/dashboard").json()["data"]
    store_pids = {s["profile_id"] for s in dash["stores"]}
    assert st["profile_id"] in store_pids
    assert social_win["id"] not in store_pids
    my_store = next(s for s in dash["stores"] if s["profile_id"] == st["profile_id"])
    assert my_store["isolation_state"] == "locked_safe"
    assert my_store["platform_slug"] == "amazon"
    assert any(c["key"] == "amazon" and c["count"] >= 1 for c in dash["catalog"])

    # Dismissing a store removes it permanently from auto-discovery while keeping the profile
    rm = api.delete(f"/api/v1/ecommerce-ops/stores/{st['id']}")
    assert rm.status_code == 200
    dash_after = api.get("/api/v1/ecommerce-ops/dashboard").json()["data"]
    assert st["profile_id"] not in {s["profile_id"] for s in dash_after["stores"]}


def test_ecommerce_preflight_isp_purity_live_2fa_and_workbench_gate(api, monkeypatch):
    from moltskin.services.core import proxy_checker
    from moltskin.services.core.security import workbench_signature

    px = _insert_proxy("px_amz_isp", "US Comcast Static", "198.51.100.88", 8080, "198.51.100.88", country="US")
    store_res = api.post(
        "/api/v1/ecommerce-ops/stores",
        json={
            "platform": "Amazon",
            "store_name": "PrimeGear 北美主店",
            "region": "US",
            "account_role": "master",
            "proxy_id": px,
            "store_guard_enabled": True,
            "preflight_gate": True,
        },
    )
    assert store_res.status_code == 201
    st = store_res.json()["data"]
    pid = st["profile_id"]
    assert st["account_role"] == "master"
    assert st["preflight_gate"] is True

    # Attach seller credentials + RFC 6238 TOTP secret
    upd = api.patch(
        f"/api/v1/profiles/{pid}",
        json={"account_username": "seller@primegear.us", "totp_secret": "JBSWY3DPEHPK3PXP"},
    )
    assert upd.status_code == 200

    dash = api.get("/api/v1/ecommerce-ops/dashboard").json()["data"]
    row = next(s for s in dash["stores"] if s["profile_id"] == pid)
    assert row["has_totp"] is True
    assert len(row["totp_code"]) == 6 and row["totp_code"].isdigit()
    assert 1 <= row["totp_remaining"] <= 30
    assert len(row["seller_bookmarks"]) >= 3

    # 1) Residential ISP preflight -> pass
    monkeypatch.setattr(
        proxy_checker,
        "check_proxy",
        lambda *_a, **_k: {
            "status": "ok",
            "exit_ip": "198.51.100.88",
            "country": "US",
            "region": "Virginia",
            "city": "Ashburn",
            "timezone": "America/New_York",
            "locale": "en-US",
            "latitude": 39.04,
            "longitude": -77.49,
            "latency_ms": 132,
            "isp_org": "AS7922 Comcast Cable Communications, LLC",
            "ip_type": "residential_isp",
            "ip_type_label": "本土宽带 / ISP",
            "error": None,
        },
    )
    pf_ok = api.post(f"/api/v1/ecommerce-ops/stores/{pid}/preflight", json={}).json()["data"]
    assert pf_ok["verdict"] == "pass"
    assert pf_ok["can_open"] is True
    assert pf_ok["ip_type"] == "residential_isp"
    assert len(pf_ok["checks"]) == 5

    # 2) Datacenter ASN preflight -> warn on ISP purity
    dc_type, dc_label = proxy_checker.classify_ip_org("AS20473 The Constant Company / Vultr")
    assert dc_type == "datacenter"
    monkeypatch.setattr(
        proxy_checker,
        "check_proxy",
        lambda *_a, **_k: {
            "status": "ok",
            "exit_ip": "198.51.100.88",
            "country": "US",
            "region": "New Jersey",
            "city": "Newark",
            "timezone": "America/New_York",
            "locale": "en-US",
            "latitude": 40.73,
            "longitude": -74.17,
            "latency_ms": 95,
            "isp_org": "AS20473 The Constant Company / Vultr",
            "ip_type": dc_type,
            "ip_type_label": dc_label,
            "error": None,
        },
    )
    pf_dc = api.post(f"/api/v1/ecommerce-ops/stores/{pid}/preflight", json={}).json()["data"]
    assert pf_dc["verdict"] == "warn"
    assert pf_dc["ip_type"] == "datacenter"

    # 3) Workbench Store Security Gate page + live session TOTP endpoint
    sid = "ss_a1b2c3d4e5f6"
    with db.session() as conn:
        conn.execute(
            "INSERT INTO sessions(id, profile_id, pid, state, started_at, browser_version) VALUES (?, ?, 999991, 'running', ?, '158.0')",
            (sid, pid, db.now()),
        )
        conn.execute("UPDATE profiles SET status='running', last_session_id=? WHERE id=?", (sid, pid))
    sig = workbench_signature(sid)
    wb_html = api.get(f"/workbench/{sid}/{sig}")
    assert wb_html.status_code == 200
    assert "storeGateCard" in wb_html.text
    assert "PrimeGear" in wb_html.text or "\\u5317\\u7f8e" in wb_html.text
    wb_totp = api.get(f"/workbench/{sid}/{sig}/totp")
    assert wb_totp.status_code == 200
    assert len(wb_totp.json()["data"]["code"]) == 6

    # 4) Paste proxy string -> live purity & collision probe -> 1-click bind to store
    probe_res = api.post(
        "/api/v1/ecommerce-ops/proxy-probe",
        json={"text": "socks5://user1:pass1@198.51.100.88:1080"},
    )
    assert probe_res.status_code == 200
    pr_data = probe_res.json()["data"]
    assert pr_data["has_collision"] is True  # collides with PrimeGear's 198.51.100.88!

    new_store = api.post(
        "/api/v1/ecommerce-ops/stores",
        json={"platform": "Shopify", "region": "US"},
    ).json()["data"]
    monkeypatch.setattr(
        proxy_checker,
        "check_proxy",
        lambda *_a, **_k: {
            "status": "ok",
            "exit_ip": "203.0.113.55",
            "country": "US",
            "region": "California",
            "city": "Los Angeles",
            "timezone": "America/Los_Angeles",
            "locale": "en-US",
            "latitude": 34.05,
            "longitude": -118.24,
            "latency_ms": 118,
            "isp_org": "AS7018 AT&T Services, Inc.",
            "ip_type": "residential_isp",
            "ip_type_label": "本土宽带 / ISP",
            "error": None,
        },
    )
    bound_rep = api.post(
        f"/api/v1/ecommerce-ops/stores/{new_store['profile_id']}/bind-proxy",
        json={"text": "socks5://att_u:att_p@203.0.113.55:1080"},
    )
    assert bound_rep.status_code == 200
    assert bound_rep.json()["data"]["verdict"] == "pass"
    assert bound_rep.json()["data"]["exit_ip"] == "203.0.113.55"


def test_email_window_platforms_credentials_and_isolation(api):
    from moltskin.services.core import social_accounts

    # 1. Domain matching & alias normalization for email providers
    assert social_accounts.parse_platforms("gmail,hotmail,proton,yahoo,webmail") == [
        "gmail",
        "outlook",
        "protonmail",
        "yahoo",
        "email",
    ]
    assert social_accounts.match_platform_for_url("https://mail.google.com/mail/u/0/#inbox") == "gmail"
    assert social_accounts.match_platform_for_url("https://outlook.live.com/mail/0/") == "outlook"
    assert social_accounts.match_platform_for_url("https://login.microsoftonline.com/common/oauth2") == "outlook"
    assert social_accounts.match_platform_for_url("https://mail.proton.me/u/0/inbox") == "protonmail"
    assert social_accounts.match_platform_for_url("https://mail.yahoo.com/d/folders/1") == "yahoo"
    assert social_accounts.match_platform_for_url("https://exmail.qq.com/login") == "email"

    # 2. Dedicated Gmail window + multi-platform window (TikTok + Outlook)
    gmail_win = api.post(
        "/api/v1/profiles",
        json={
            "name": "Gmail · 商务主邮箱",
            "social_platform": "gmail",
            "account_username": "ops@brand.io",
            "account_password": "SecretMailPassword!1",
        },
    )
    assert gmail_win.status_code == 201
    gp = gmail_win.json()["data"]
    assert gp["social_platform"] == "gmail"
    assert gp["social_platforms"] == ["gmail"]

    combo_win = api.post(
        "/api/v1/profiles",
        json={
            "name": "TikTok + Outlook 运营窗",
            "social_platform": "tiktok,outlook",
            "social_credentials": {
                "tiktok": {"username": "@desk_creator", "password": "TikTokPass!1"},
                "outlook": {"username": "creator@outlook.com", "password": "OutlookPass!2"},
            },
        },
    )
    assert combo_win.status_code == 201
    cp = combo_win.json()["data"]
    assert cp["social_platforms"] == ["tiktok", "outlook"]

    # 3. Dedicated email window is excluded from E-commerce stores
    ec_dash = api.get("/api/v1/ecommerce-ops/dashboard").json()["data"]
    ec_ids = {s["id"] for s in ec_dash["stores"]}
    assert gp["id"] not in ec_ids

    # 4. Both panel shell + modular JS and workbench.html contain all 5 email vector icons & labels
    from pathlib import Path
    html = api.get("/").text
    social_js = api.get("/js/social-suite.js").text
    profiles_js = api.get("/js/profiles.js").text
    wb_html = (Path(__file__).resolve().parents[1] / "web" / "workbench.html").read_text(encoding="utf-8")
    for expected in ('id="b-gmail"', 'id="b-outlook"', 'id="b-protonmail"', 'id="b-yahoo"', 'id="b-email"'):
        assert expected in html
    assert "企业邮箱" in social_js
    assert "创建独立邮箱窗口" in profiles_js
    for wb_expected in ("gmail:", "outlook:", "protonmail:", "yahoo:", "email:", "https://mail.google.com/"):
        assert wb_expected in wb_html
    assert "onclick=" not in html
    assert 'id="page-scraper-hub"' not in html
    assert 'id="page-scraper-cli"' not in html








"""AI/ML API relay preset: registry entry, frontend mirror, host detection and key routing."""

from __future__ import annotations

import re

import httpx
import pytest
from fastapi.testclient import TestClient

from moltskin.services.core import agent as side_agent
from moltskin.services.core import config, db, main
from moltskin.services.core.security import get_token

AIMLAPI_BASE = "https://api.aimlapi.com/v1"


@pytest.fixture
def api(data_dir):
    db.init_db()
    with TestClient(
        main.app,
        headers={"Authorization": f"Bearer {get_token()}"},
        raise_server_exceptions=True,
    ) as client:
        yield client


def test_aimlapi_preset_listed_after_302ai_and_mirrored_in_frontend(api):
    presets = api.get("/api/v1/agent/config").json()["data"]["presets"]
    ids = [p["id"] for p in presets]
    assert "aimlapi" in ids
    assert ids.index("aimlapi") == ids.index("302ai") + 1
    preset = presets[ids.index("aimlapi")]
    assert preset["name"] == "AI/ML API"
    assert preset["category"] == "relay"
    assert preset["protocol"] == "openai"
    assert preset["builtin_id"] == ""
    assert preset["default_base_url"] == AIMLAPI_BASE
    assert preset["models"] and all("/" in m["id"] for m in preset["models"])

    js = (config.WEB_DIR / "js" / "agent-state.js").read_text(encoding="utf-8")
    m = re.search(r'\{ id: "aimlapi",[^\n]*\}', js)
    assert m, "aimlapi preset missing from web/js/agent-state.js"
    assert f'default_base_url: "{AIMLAPI_BASE}"' in m.group(0)
    assert 'category: "relay"' in m.group(0) and 'protocol: "openai"' in m.group(0)


def test_aimlapi_logo_is_served(api):
    r = api.get("/assets/ai-providers/aimlapi.svg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")


def test_paste_detects_aimlapi_only_on_exact_host():
    hit = side_agent.parse_provider_paste("https://api.aimlapi.com/v1/chat/completions key: abcdef0123456789abcdef")
    assert hit["preset_id"] == "aimlapi"
    assert hit["base_url"] == AIMLAPI_BASE
    assert hit["protocol"] == "openai"

    for lookalike in (
        "https://api.aimlapi.com.evil.example/v1",
        "https://evil-api.aimlapi.com.example/v1",
        "https://notapi.aimlapi.com.attacker.net/v1",
        "https://fakeaimlapi.com/v1",
    ):
        info = side_agent.parse_provider_paste(f"{lookalike} key: abcdef0123456789abcdef")
        assert info["preset_id"] != "aimlapi", lookalike


def test_adding_aimlapi_keeps_active_provider_and_key_only_reaches_aimlapi(api, monkeypatch):
    r_ds = api.put(
        "/api/v1/agent/config",
        json={"provider": "deepseek", "api_key": "sk-deepseek-primary-8888abf5", "model": "deepseek-chat"},
    )
    assert r_ds.status_code == 200

    secret = "aiml-test-key-0123456789abcdef"
    r = api.post("/api/v1/agent/providers", json={"preset_id": "aimlapi", "activate": False, "api_key": secret})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    pid = data["id"]
    assert data["provider"]["base_url"] == AIMLAPI_BASE
    assert data["provider"]["name"] == "AI/ML API"
    # Users with a configured provider see no change.
    assert data["config"]["provider"] == "deepseek"
    assert api.get("/api/v1/agent/config").json()["data"]["provider"] == "deepseek"

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization", "")))
        if request.url.host == "api.aimlapi.com":
            # Try to bounce the request (and the key) to a foreign host.
            return httpx.Response(307, headers={"Location": "https://evil.example/v1/chat/completions"})
        return httpx.Response(200, json={"model": "x", "choices": [{"message": {"content": "pong"}}]})

    orig_client = httpx.Client
    monkeypatch.setattr(
        side_agent.httpx,
        "Client",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    api.post("/api/v1/agent/test", json={"provider": pid})
    assert seen, "speed test sent no request"
    assert seen[0] == ("api.aimlapi.com", f"Bearer {secret}")
    for host, auth in seen:
        if host != "api.aimlapi.com":
            assert secret not in auth, f"key leaked to {host}"

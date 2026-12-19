from __future__ import annotations

import httpx
import pytest

from moltskin.services.core import proxy_checker
from moltskin.services.core.proxy_parser import _detect_channel_from_text
from moltskin.services.routers.proxies import ProfileProxyAssignRequest, ProxyTestRequest


def test_ip2location_channel_urls():
    urls = proxy_checker._probe_urls_for_channel("ip2location")
    assert urls[0] == "https://api.ip2location.io/"
    assert "https://ipinfo.io/json" in urls


def test_parse_ip2location_probe_response():
    payload = {
        "ip": "8.8.8.8",
        "country_code": "US",
        "country_name": "United States of America",
        "region_name": "California",
        "city_name": "Mountain View",
        "latitude": 37.38605,
        "longitude": -122.08385,
        "zip_code": "94043",
        "time_zone": "-08:00",
        "asn": "15169",
        "as": "Google LLC",
        "is_proxy": False,
    }
    resp = httpx.Response(200, json=payload)
    parsed = proxy_checker._parse_probe_response(resp)

    assert parsed["exit_ip"] == "8.8.8.8"
    assert parsed["country"] == "US"
    assert parsed["region"] == "California"
    assert parsed["city"] == "Mountain View"
    assert parsed["coords"] == (37.38605, -122.08385)
    assert parsed["isp_org"] == "Google LLC"
    assert parsed["is_proxy"] is False
    # IP2Location.io returns a UTC offset ("-08:00"), not an IANA zone name,
    # so timezone stays None and local GeoIP enrichment supplies the IANA zone.
    assert parsed["timezone"] is None


def test_parse_ip2location_error_response():
    resp = httpx.Response(
        200,
        json={"error": {"error_code": 10000, "error_message": "Invalid API key."}},
    )
    with pytest.raises(ValueError, match="Invalid API key"):
        proxy_checker._parse_probe_response(resp)


def test_probe_headers_for_ip2location_optional_api_key(monkeypatch):
    monkeypatch.delenv("IP2LOCATION_API_KEY", raising=False)
    monkeypatch.setattr(proxy_checker.db, "get_setting", lambda key, default="": "")
    no_key = proxy_checker._probe_headers_for_url("https://api.ip2location.io/")
    assert "Authorization" not in no_key

    monkeypatch.setenv("IP2LOCATION_API_KEY", "test-key-123")
    with_env = proxy_checker._probe_headers_for_url("https://api.ip2location.io/")
    assert with_env["Authorization"] == "Bearer test-key-123"

    # Non-IP2Location URLs never receive the IP2Location API key.
    other = proxy_checker._probe_headers_for_url("https://ipinfo.io/json")
    assert "Authorization" not in other


def test_detect_ip2location_channel_and_request_models():
    assert _detect_channel_from_text('curl "https://api.ip2location.io/"') == "ip2location"
    assert ProxyTestRequest(channel="ip2location").channel == "ip2location"
    assert ProfileProxyAssignRequest(mode="direct", channel="ip2location").channel == "ip2location"

"""Regression tests: malformed space-separated proxy tokens must raise ProxyParseError.

The `/api/v1/proxies/parse`, `/api/v1/proxies/test`, and proxy-assignment routes only catch
``ProxyParseError`` and turn it into a 422 ``INVALID_PROXY_TEXT``. The ``http host port [user pass]``
branch of ``parse_proxy_text`` used to let ``int()`` / ``normalize_host()`` raise a raw
``ValueError``, which escaped as an HTTP 500 instead of a friendly 422.
"""

from __future__ import annotations

import pytest

from moltskin.services.core import proxy_parser


@pytest.mark.parametrize(
    "raw",
    [
        # 3-token protocol-prefixed form (host + port)
        "socks5 host abc",
        "http host abc",
        "https host notaport",
        "socks5 bad|host 1080",
        # 5-token protocol-prefixed form (host + port + user + pass)
        "socks5 host abc u p",
        "http proxy.example.com 80x user pass",
        "https bad|host 1080 u p",
    ],
)
def test_invalid_space_separated_proxy_raises_proxy_parse_error(raw):
    with pytest.raises(proxy_parser.ProxyParseError):
        proxy_parser.parse_proxy_text(raw)


def test_parse_proxy_lines_reports_line_number_for_invalid_token():
    with pytest.raises(proxy_parser.ProxyParseError, match="第 2 行"):
        proxy_parser.parse_proxy_lines("host:1080:u:p\nsocks5 host abc u p")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("socks5 host 1080", ("socks5", "host", 1080)),
        ("socks5 host 1080 u p", ("socks5", "host", 1080, "u", "p")),
        ("http proxy.example.com 8080", ("http", "proxy.example.com", 8080)),
    ],
)
def test_valid_space_separated_proxy_still_parses(raw, expected):
    parsed = proxy_parser.parse_proxy_text(raw)
    got = (parsed["protocol"], parsed["host"], parsed["port"])
    if len(expected) == 5:
        got += (parsed["username"], parsed["password"])
    assert got == expected


def test_parse_proxy_route_supports_default_protocol_with_explicit_prefix_precedence(data_dir):
    from fastapi.testclient import TestClient

    from moltskin.services.core import db, main
    from moltskin.services.core.security import get_token

    db.init_db()
    headers = {"Authorization": f"Bearer {get_token()}"}
    with TestClient(main.app, headers=headers) as client:
        bare = client.post(
            "/api/v1/proxies/parse",
            json={"text": "127.0.0.1:1080:u:p", "default_protocol": "socks5"},
        ).raise_for_status().json()["data"]
        assert (bare["protocol"], bare["host"], bare["port"], bare["username"], bare["password"]) == (
            "socks5",
            "127.0.0.1",
            1080,
            "u",
            "p",
        )
        explicit = client.post(
            "/api/v1/proxies/parse",
            json={"text": "http://u:p@127.0.0.1:8080", "default_protocol": "socks5"},
        ).raise_for_status().json()["data"]
        assert explicit["protocol"] == "http"

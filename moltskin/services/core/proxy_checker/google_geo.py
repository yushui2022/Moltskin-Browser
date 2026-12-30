"""Zero-cost live Google GeoIP & captcha-risk cross-check via target proxy tunnel.

Google does not publish a downloadable global GeoIP database like MaxMind or IPinfo,
yet overseas proxy IPs frequently suffer from Google-specific geo drift ("送中" /
broadcast mismatch) or Google Search `/sorry/index` captcha blocks even when IPinfo
reports a clean residential US/EU address.

This module probes Google's stateless region markers (YouTube InnerTube GL ->
Google Policies Terms Country Version fallback) plus a lightweight Google Search
captcha check strictly through the target proxy tunnel, and cross-checks the result
against conventional GeoIP (IPinfo / local MMDB).
"""

from __future__ import annotations

from collections.abc import Mapping
import re
import time
from typing import Any

import httpx

from .routing import _facade

_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_YOUTUBE_GL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'"INNERTUBE_CONTEXT_GL"\s*:\s*"([A-Z]{2})"'),
    re.compile(r'"GL"\s*:\s*"([A-Z]{2})"'),
    re.compile(r'"countryCode"\s*:\s*"([A-Z]{2})"'),
)

_POLICIES_COUNTRY_RE = re.compile(
    r"Country version:\s*</a>\s*([^\n<>]{2,64}?)\s*<",
    re.IGNORECASE | re.DOTALL,
)

# English country/region names returned by https://policies.google.com/terms?hl=en
_ENGLISH_COUNTRY_TO_ISO: dict[str, str] = {
    "united states": "US",
    "usa": "US",
    "canada": "CA",
    "mexico": "MX",
    "brazil": "BR",
    "argentina": "AR",
    "chile": "CL",
    "colombia": "CO",
    "peru": "PE",
    "united kingdom": "GB",
    "great britain": "GB",
    "ireland": "IE",
    "portugal": "PT",
    "spain": "ES",
    "france": "FR",
    "germany": "DE",
    "italy": "IT",
    "netherlands": "NL",
    "belgium": "BE",
    "luxembourg": "LU",
    "switzerland": "CH",
    "austria": "AT",
    "poland": "PL",
    "sweden": "SE",
    "norway": "NO",
    "denmark": "DK",
    "finland": "FI",
    "czechia": "CZ",
    "czech republic": "CZ",
    "slovakia": "SK",
    "hungary": "HU",
    "romania": "RO",
    "bulgaria": "BG",
    "greece": "GR",
    "croatia": "HR",
    "slovenia": "SI",
    "serbia": "RS",
    "iceland": "IS",
    "lithuania": "LT",
    "latvia": "LV",
    "estonia": "EE",
    "cyprus": "CY",
    "malta": "MT",
    "ukraine": "UA",
    "russia": "RU",
    "belarus": "BY",
    "turkey": "TR",
    "türkiye": "TR",
    "japan": "JP",
    "south korea": "KR",
    "korea": "KR",
    "china": "CN",
    "china mainland": "CN",
    "hong kong": "HK",
    "hong kong sar": "HK",
    "hong kong sar china": "HK",
    "taiwan": "TW",
    "macao": "MO",
    "macau": "MO",
    "singapore": "SG",
    "malaysia": "MY",
    "thailand": "TH",
    "vietnam": "VN",
    "indonesia": "ID",
    "philippines": "PH",
    "india": "IN",
    "pakistan": "PK",
    "bangladesh": "BD",
    "sri lanka": "LK",
    "kazakhstan": "KZ",
    "australia": "AU",
    "new zealand": "NZ",
    "united arab emirates": "AE",
    "saudi arabia": "SA",
    "qatar": "QA",
    "kuwait": "KW",
    "israel": "IL",
    "egypt": "EG",
    "south africa": "ZA",
    "nigeria": "NG",
    "kenya": "KE",
    "puerto rico": "PR",
    "georgia": "GE",
    "armenia": "AM",
    "azerbaijan": "AZ",
    "uzbekistan": "UZ",
}


def normalize_iso_country(code: str | None) -> str | None:
    clean = str(code or "").strip().upper()
    return clean if re.fullmatch(r"[A-Z]{2}", clean) else None


def extract_google_country_from_youtube(html: str) -> str | None:
    """Extract ISO-3166 alpha-2 country code from YouTube InnerTube config HTML."""
    if not html:
        return None
    for pat in _YOUTUBE_GL_PATTERNS:
        m = pat.search(html)
        if m:
            code = normalize_iso_country(m.group(1))
            if code:
                return code
    return None


def extract_google_country_from_policies(html: str) -> str | None:
    """Extract ISO-3166 alpha-2 country code from Google Policies Terms HTML."""
    if not html:
        return None
    m = _POLICIES_COUNTRY_RE.search(html)
    if not m:
        return None
    raw_name = re.sub(r"\s+", " ", m.group(1)).strip().lower()
    if raw_name in _ENGLISH_COUNTRY_TO_ISO:
        return _ENGLISH_COUNTRY_TO_ISO[raw_name]
    # Handle parenthetical variants like "China (Mainland)" or "Hong Kong (SAR)"
    base_name = re.sub(r"\s*\([^)]*\)\s*", " ", raw_name).strip()
    return _ENGLISH_COUNTRY_TO_ISO.get(base_name)


def detect_google_captcha(
    status_code: int,
    final_url: str,
    headers: Mapping[str, str] | None,
    html: str,
) -> bool:
    """Detect real Google Search `/sorry` captcha blocks without false-positiving on normal JS."""
    if int(status_code or 0) == 429:
        return True
    url_low = str(final_url or "").lower()
    if "/sorry/index" in url_low or "/sorry?" in url_low:
        return True
    if headers:
        lowered_hdrs = {str(k).lower(): str(v) for k, v in headers.items()}
        if "x-sorry-redirect" in lowered_hdrs:
            return True
        loc = lowered_hdrs.get("location", "").lower()
        if "/sorry/index" in loc or "/sorry?" in loc:
            return True
    body_low = str(html or "").lower()
    if 'id="captcha-form"' in body_low or "our systems have detected unusual traffic" in body_low:
        return True
    return False


def format_google_geo_label(
    google_status: str | None,
    google_country: str | None,
    geo_country: str | None = None,
) -> str | None:
    st = str(google_status or "").strip().lower()
    gc = normalize_iso_country(google_country)
    rc = normalize_iso_country(geo_country)
    if st == "send_to_cn":
        return "疑似 Google 送中"
    if st == "mismatch":
        if rc and gc:
            return f"Google 漂移 ({rc}→{gc})"
        return f"Google 漂移 ({gc})" if gc else "Google 归属漂移"
    if st == "captcha":
        return f"Google 易弹验证码 ({gc})" if gc else "Google 易弹验证码"
    if st == "match":
        return f"Google 一致 ({gc})" if gc else "Google 一致"
    if st == "unreachable":
        return "Google 不可达"
    return None


def evaluate_google_geo_consistency(
    geo_country: str | None,
    google_info: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Compare conventional GeoIP country against live Google region + captcha probe."""
    if not isinstance(google_info, Mapping):
        return {}
    gc = normalize_iso_country(google_info.get("google_country"))
    rc = normalize_iso_country(geo_country)
    raw_cap = google_info.get("google_captcha")
    captcha = bool(raw_cap) if isinstance(raw_cap, bool) else None

    if gc is None and captcha is None:
        status = "unreachable"
    elif gc == "CN" and rc and rc != "CN":
        status = "send_to_cn"
    elif gc and rc and gc != rc:
        status = "mismatch"
    elif captcha is True:
        status = "captcha"
    elif gc is not None:
        status = "match"
    else:
        status = "unreachable"

    return {
        "google_country": gc,
        "google_status": status,
        "google_captcha": captcha,
        "google_source": google_info.get("google_source"),
        "google_latency_ms": google_info.get("google_latency_ms"),
        "google_label": format_google_geo_label(status, gc, rc),
        "google_error": google_info.get("google_error"),
    }


def _stream_text_prefix(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int,
    stop_fn: Any = None,
) -> tuple[int, str, dict[str, str], str]:
    """Stream up to *max_bytes* of response text, returning early once *stop_fn(buf)* is truthy."""
    with client.stream("GET", url) as resp:
        status_code = int(resp.status_code)
        final_url = str(resp.url)
        headers = dict(resp.headers)
        chunks: list[str] = []
        total = 0
        for piece in resp.iter_text():
            if not piece:
                continue
            chunks.append(piece)
            total += len(piece.encode("utf-8", errors="ignore"))
            joined = "".join(chunks)
            if stop_fn is not None and stop_fn(joined):
                return status_code, final_url, headers, joined
            if total >= max_bytes:
                return status_code, final_url, headers, joined
        return status_code, final_url, headers, "".join(chunks)


def probe_google_geo(
    proxy_url: str | None = None,
    *,
    timeout: float = 6.0,
    check_captcha: bool = True,
) -> dict[str, Any]:
    """Probe Google's live GeoIP country view and Search captcha status via *proxy_url*."""
    httpx_mod = _facade("httpx", httpx)
    started = time.perf_counter()
    google_country: str | None = None
    google_source: str | None = None
    google_captcha: bool | None = None
    last_error: str | None = None

    eff_timeout = max(2.0, float(timeout))
    client_kw: dict[str, Any] = {
        "timeout": httpx_mod.Timeout(eff_timeout, connect=min(5.0, eff_timeout)),
        "trust_env": False,
        "follow_redirects": True,
        "headers": dict(_BROWSER_HEADERS),
    }
    if proxy_url:
        client_kw["proxy"] = proxy_url

    try:
        with httpx_mod.Client(**client_kw) as client:
            # 1) Primary region probe: YouTube InnerTube GL (~68KB, ~280ms)
            for yt_url in (
                "https://www.youtube.com/premium?hl=en",
                "https://www.youtube.com/?hl=en",
            ):
                try:
                    _, _, _, html = _stream_text_prefix(
                        client,
                        yt_url,
                        max_bytes=220_000,
                        stop_fn=extract_google_country_from_youtube,
                    )
                    code = extract_google_country_from_youtube(html)
                    if code:
                        google_country = code
                        google_source = "youtube"
                        break
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)

            # 2) Fallback region probe: Google Policies Terms Country Version
            if not google_country:
                try:
                    _, _, _, html = _stream_text_prefix(
                        client,
                        "https://policies.google.com/terms?hl=en",
                        max_bytes=180_000,
                        stop_fn=extract_google_country_from_policies,
                    )
                    code = extract_google_country_from_policies(html)
                    if code:
                        google_country = code
                        google_source = "policies"
                except Exception as exc:  # noqa: BLE001
                    last_error = last_error or str(exc)

            # 3) Lightweight Google Search /sorry captcha risk check
            if check_captcha:
                try:
                    status_code, final_url, hdrs, html = _stream_text_prefix(
                        client,
                        "https://www.google.com/search?q=1&hl=en",
                        max_bytes=48_000,
                    )
                    google_captcha = detect_google_captcha(status_code, final_url, hdrs, html)
                    if google_source is None:
                        google_source = "google_search"
                except Exception as exc:  # noqa: BLE001
                    last_error = last_error or str(exc)
    except Exception as exc:  # noqa: BLE001
        last_error = str(exc)

    latency_ms = int((time.perf_counter() - started) * 1000)
    return {
        "google_country": google_country,
        "google_captcha": google_captcha,
        "google_source": google_source,
        "google_latency_ms": latency_ms if (google_country or google_captcha is not None) else None,
        "google_error": None if (google_country or google_captcha is not None) else (last_error or "无法连接 Google 地域检测端点"),
    }

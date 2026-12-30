"""IP organization classification, purity scoring, probe payload parsing, and offline geo enrichment."""

from __future__ import annotations

from ipaddress import ip_address
import os
import re
from threading import Lock
import time
from typing import Any
from urllib.parse import quote

import httpx

from .. import db, geoip, workbench_location
from .google_geo import evaluate_google_geo_consistency
from .routing import PROBE_CHANNELS, _facade, _str_field, routed_proxy_url

_DATACENTER_KEYWORDS: tuple[str, ...] = (
    "amazon", "aws", "digitalocean", "vultr", "choopa", "linode", "akamai connected cloud",
    "hetzner", "ovh", "contabo", "google cloud", "google llc", "microsoft", "azure",
    "alibaba", "aliyun", "tencent", "oracle", "datacamp", "m247", "tzulo", "psychz",
    "sharktech", "zenlayer", "cogent", "leaseweb", "hostinger", "kamatera", "upcloud",
    "constant company", "velia.net", "melbicom", "latitude.sh", "equinix",
    "cloudflare", "packethub", "cdn77", "serverius", "frantech", "buyvm", "gcore",
    "racknerd", "hostwinds", "bandwagon", "it7", "hetzner", "scaleway", "vultr",
    "ionos", "choopa", "colocrossing", "quadranet", "multacom", "hosthatch",
)

_RESIDENTIAL_ISP_KEYWORDS: tuple[str, ...] = (
    "comcast", "xfinity", "at&t", "charter", "spectrum", "verizon", "cox communications",
    "frontier", "centurylink", "lumen", "optimum", "altice", "mediacom", "windstream",
    "deutsche telekom", "vodafone", "british telecommunications", "bt ", "virgin media",
    "sky uk", "orange", "free sas", "sfr", "bouygues", "telefonica", "movistar",
    "kpn", "ziggo", "swisscom", "telia", "ntt", "softbank", "kddi", "docomo",
    "korea telecom", "sk broadband", "lg uplus", "singtel", "starhub", "m1 limited",
    "chunghwa", "hinet", "rogers", "bell canada", "telus", "shaw", "telstra", "optus",
    "china telecom", "china unicom", "china mobile", "chinanet", "pccw", "hkbn",
)

_MOBILE_CARRIER_KEYWORDS: tuple[str, ...] = (
    "t-mobile", "verizon wireless", "at&t mobility", "sprint", "docomo",
    "vodafone mobile", "ee limited", "three uk", "o2 uk", "china mobile",
    "cellular", "wireless", "mobile broadband",
)

IP_TYPE_LABELS: dict[str, str] = {
    "mobile": "移动蜂窝 / 4G·5G",
    "residential": "原生家宽 / 住宅",
    "residential_isp": "本土宽带 / ISP",
    "datacenter": "机房 / 云服务器",
    "unknown": "待识别网络类型",
}

_INTEL_CACHE_LOCK = Lock()
_INTEL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def classify_ip_org(org: str | None) -> tuple[str, str]:
    """Classify ASN / ISP organization string into `(ip_type, ip_type_label)`."""
    clean = (org or "").strip()
    if not clean:
        return ("unknown", IP_TYPE_LABELS["unknown"])
    low = clean.lower()
    if any(kw in low for kw in _DATACENTER_KEYWORDS):
        return ("datacenter", IP_TYPE_LABELS["datacenter"])
    if any(kw in low for kw in _MOBILE_CARRIER_KEYWORDS):
        return ("mobile", IP_TYPE_LABELS["mobile"])
    if any(kw in low for kw in _RESIDENTIAL_ISP_KEYWORDS):
        return ("residential", IP_TYPE_LABELS["residential"])
    return ("residential_isp", IP_TYPE_LABELS["residential_isp"])


def _lookup_ip_intel(
    exit_ip: str,
    *,
    proxy_url: str | None = None,
    require_proxy: bool = False,
) -> dict[str, Any]:
    """Optional HTTPS-only ASN/ISP enrichment routed strictly through the target proxy tunnel.

    Disabled by default (``proxy_external_intel_enabled = False``) so proxy purity checks rely
    exclusively on the primary HTTPS probe's in-band ``org``/``isp`` field plus the local offline
    MMDB without making extra third-party queries. When explicitly enabled, never uses plaintext
    HTTP and never falls back to the host's direct IP when checking a proxy (``require_proxy=True``).
    """
    if not exit_ip or os.environ.get("PYTEST_CURRENT_TEST"):
        return {}
    if not bool(db.get_setting("proxy_external_intel_enabled", False)):
        return {}
    if require_proxy and not proxy_url:
        return {}
    now = time.monotonic()
    with _INTEL_CACHE_LOCK:
        cached = _INTEL_CACHE.get(exit_ip)
        if cached and (now - cached[0]) < 1800.0:
            return dict(cached[1])
    httpx_mod = _facade("httpx", httpx)
    routed_fn = _facade("routed_proxy_url", routed_proxy_url)
    try:
        url = f"https://ipinfo.io/{quote(exit_ip)}/json"
        with routed_fn(proxy_url) as eff_proxy:
            if require_proxy and not eff_proxy:
                return {}
            client_kw: dict[str, Any] = {
                "timeout": 2.8,
                "trust_env": False,
                "follow_redirects": True,
                "headers": {"Accept": "application/json", "User-Agent": "curl/8.7.1"},
            }
            if eff_proxy:
                client_kw["proxy"] = eff_proxy
            with httpx_mod.Client(**client_kw) as client:
                resp = client.get(url)
                if resp.status_code != 200:
                    return {}
                data = resp.json()
                if not isinstance(data, dict):
                    return {}
                org_val = _str_field(data.get("org")) or _str_field(data.get("isp")) or _str_field(data.get("as"))
                if not org_val:
                    return {}
                ip_type, _ = classify_ip_org(org_val)
                intel = {
                    "isp_org": org_val,
                    "is_hosting": True if ip_type == "datacenter" else None,
                    "is_proxy": None,
                    "is_mobile": True if ip_type == "mobile" else None,
                }
                with _INTEL_CACHE_LOCK:
                    if len(_INTEL_CACHE) > 256:
                        _INTEL_CACHE.clear()
                    _INTEL_CACHE[exit_ip] = (now, intel)
                return dict(intel)
    except Exception:  # noqa: BLE001
        return {}


def evaluate_ip_purity(
    org: str | None,
    *,
    is_hosting: bool | None = None,
    is_proxy: bool | None = None,
    is_mobile: bool | None = None,
    latency_ms: int | None = None,
) -> dict[str, Any]:
    """Compute IP category (`residential`/`residential_isp`/`mobile`/`datacenter`), 0-100 purity score, and human-vs-bot usage label."""
    ip_type, _ = classify_ip_org(org)
    if is_hosting is True:
        ip_type = "datacenter"
    elif is_mobile is True and ip_type != "datacenter":
        ip_type = "mobile"

    if ip_type == "mobile":
        score = 94
    elif ip_type == "residential":
        score = 92
    elif ip_type == "residential_isp":
        score = 84
    elif ip_type == "datacenter":
        score = 34
    else:
        score = 62

    if is_proxy is True:
        score -= 18 if ip_type != "datacenter" else 12
    if latency_ms is not None and int(latency_ms) > 3000:
        score -= 4

    score = max(5, min(99, int(score)))
    if score >= 80:
        usage_label = "真人使用为主"
    elif score >= 55:
        usage_label = "真人与代理混用"
    else:
        usage_label = "机器 / 爬虫高频段"

    return {
        "ip_type": ip_type,
        "ip_type_label": IP_TYPE_LABELS.get(ip_type, IP_TYPE_LABELS["unknown"]),
        "purity_score": score,
        "usage_label": usage_label,
        "heuristic": True,
        "is_hosting": is_hosting,
        "is_proxy": is_proxy,
        "is_mobile": is_mobile,
    }


def _parse_probe_response(response: httpx.Response) -> dict[str, Any]:
    text = response.text.strip()
    if not text:
        raise ValueError("探测接口返回空内容")
    if text.startswith("{"):
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("探测接口 JSON 响应无效")
        if payload.get("success") is False or payload.get("status") == "fail":
            raise ValueError(str(payload.get("message") or "探测接口返回失败状态"))

        # Support flat IPinfo / ipwhois payloads AND nested Decodo payloads:
        # e.g. {"ip": {"ip": "48.45.79.140"}, "country": {"code": "US"}, "city": {"name": "..."}, "location": {...}}
        ip_field = payload.get("ip")
        if isinstance(ip_field, dict):
            raw_ip = str(ip_field.get("ip") or ip_field.get("address") or "").strip()
        else:
            raw_ip = str(ip_field or payload.get("query") or payload.get("origin") or "").strip()
        if "," in raw_ip:
            raw_ip = raw_ip.split(",", 1)[0].strip()
        exit_ip = str(ip_address(raw_ip))

        country_field = payload.get("country")
        if isinstance(country_field, dict):
            country = _str_field(country_field.get("code") or country_field.get("iso_code"))
        else:
            country = _str_field(payload.get("country_code")) or _str_field(payload.get("countryCode")) or _str_field(country_field)
            if country and len(country) > 2 and isinstance(payload.get("country_code"), str):
                country = _str_field(payload.get("country_code"))

        region_field = payload.get("region")
        if isinstance(region_field, dict):
            region = _str_field(region_field.get("name") or region_field.get("code"))
        else:
            region = _str_field(region_field) or _str_field(payload.get("regionName"))

        city_field = payload.get("city")
        if isinstance(city_field, dict):
            city = _str_field(city_field.get("name"))
        else:
            city = _str_field(city_field)

        location_obj = payload.get("location") if isinstance(payload.get("location"), dict) else {}
        tz_raw = payload.get("timezone")
        tz_obj = tz_raw if isinstance(tz_raw, dict) else {}
        timezone = (
            _str_field(tz_raw)
            or _str_field(tz_obj.get("id"))
            or _str_field(location_obj.get("time_zone"))
            or _str_field(location_obj.get("timezone"))
        )

        coords = geoip.parse_loc_pair(payload.get("loc"))
        if coords is None:
            lat = (
                payload.get("lat")
                if payload.get("lat") is not None
                else (payload.get("latitude") if payload.get("latitude") is not None else location_obj.get("latitude"))
            )
            lon = (
                payload.get("lon")
                if payload.get("lon") is not None
                else (payload.get("longitude") if payload.get("longitude") is not None else location_obj.get("longitude"))
            )
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                coords = geoip.parse_loc_pair(f"{lat},{lon}")

        asn_obj = payload.get("asn") if isinstance(payload.get("asn"), dict) else {}
        conn_obj = payload.get("connection") if isinstance(payload.get("connection"), dict) else {}
        isp_org = (
            _str_field(payload.get("org"))
            or _str_field(payload.get("isp"))
            or _str_field(payload.get("as"))
            or _str_field(asn_obj.get("name"))
            or _str_field(conn_obj.get("org"))
            or _str_field(conn_obj.get("isp"))
        )

        return {
            "exit_ip": exit_ip,
            "country": country.upper() if country and re.fullmatch(r"[A-Za-z]{2}", country) else None,
            "region": region,
            "city": city,
            "timezone": timezone,
            "coords": coords,
            "isp_org": isp_org,
            "is_hosting": payload.get("hosting") if isinstance(payload.get("hosting"), bool) else None,
            "is_proxy": payload.get("proxy") if isinstance(payload.get("proxy"), bool) else None,
            "is_mobile": payload.get("mobile") if isinstance(payload.get("mobile"), bool) else None,
        }
    exit_ip = str(ip_address(text.splitlines()[0].strip()))
    return {"exit_ip": exit_ip, "country": None, "region": None, "city": None, "timezone": None, "coords": None, "isp_org": None}


def _probe_urls_for_channel(channel: str | None) -> list[str]:
    channels = _facade("PROBE_CHANNELS", PROBE_CHANNELS)
    selected = (channel or "").strip().lower()
    if selected and selected in channels:
        return list(channels[selected])
    configured = str(db.get_setting("proxy_check_url", "https://ipinfo.io/json") or "https://ipinfo.io/json").strip()
    defaults = channels["ipinfo"]
    return [configured] + [u for u in defaults if u != configured]


def _enrich_with_local_geo(
    parsed: dict[str, Any],
    latency_ms: int,
    *,
    allow_external_intel: bool = True,
    proxy_url: str | None = None,
    require_proxy: bool = False,
) -> dict[str, Any]:
    exit_ip = parsed["exit_ip"]
    country = parsed.get("country")
    region = parsed.get("region")
    city = parsed.get("city")
    timezone = parsed.get("timezone")
    coords = parsed.get("coords")

    local_geo: dict[str, Any] = {}
    try:
        local_geo = workbench_location.lookup(exit_ip)
    except Exception:  # noqa: BLE001
        local_geo = {}

    if local_geo:
        country = country or local_geo.get("country")
        region = region or local_geo.get("region")
        city = city or local_geo.get("city")
        timezone = timezone or local_geo.get("timezone")
        if coords is None:
            coords = geoip.parse_loc_pair(local_geo.get("loc"))

    geo_country = country
    google_eval = evaluate_google_geo_consistency(geo_country, parsed.get("google_geo"))
    if not country and google_eval.get("google_country"):
        country = google_eval["google_country"]
    if not timezone and country:
        timezone = geoip.timezone_for_country(country) or None

    locale = geoip.locale_for_country(country) or None
    latitude = coords[0] if coords is not None else None
    longitude = coords[1] if coords is not None else None
    isp_org = parsed.get("isp_org")
    is_hosting = parsed.get("is_hosting")
    is_proxy = parsed.get("is_proxy")
    is_mobile = parsed.get("is_mobile")
    if allow_external_intel and not isp_org:
        intel = _facade("_lookup_ip_intel", _lookup_ip_intel)(
            exit_ip, proxy_url=proxy_url, require_proxy=require_proxy
        )
        if intel:
            isp_org = isp_org or intel.get("isp_org")
            if is_hosting is None:
                is_hosting = intel.get("is_hosting")
            if is_proxy is None:
                is_proxy = intel.get("is_proxy")
            if is_mobile is None:
                is_mobile = intel.get("is_mobile")

    purity = evaluate_ip_purity(
        isp_org,
        is_hosting=is_hosting,
        is_proxy=is_proxy,
        is_mobile=is_mobile,
        latency_ms=latency_ms,
    )
    if google_eval:
        g_status = google_eval.get("google_status")
        penalty = 0
        if g_status == "send_to_cn":
            penalty += 20
        elif g_status == "mismatch":
            penalty += 8
        if google_eval.get("google_captcha") is True:
            penalty += 15
        if penalty > 0:
            adj_score = max(5, min(99, int(purity["purity_score"]) - penalty))
            purity["purity_score"] = adj_score
            if adj_score >= 80:
                purity["usage_label"] = "真人使用为主"
            elif adj_score >= 55:
                purity["usage_label"] = "真人与代理混用"
            else:
                purity["usage_label"] = "机器 / 爬虫高频段"

    enriched = {
        "status": "slow" if latency_ms > 3000 else "ok",
        "exit_ip": exit_ip,
        "country": country,
        "region": region,
        "city": city,
        "timezone": timezone,
        "locale": locale,
        "latitude": latitude,
        "longitude": longitude,
        "latency_ms": latency_ms,
        "isp_org": isp_org,
        "ip_type": purity["ip_type"],
        "ip_type_label": purity["ip_type_label"],
        "purity_score": purity["purity_score"],
        "usage_label": purity["usage_label"],
        "heuristic": True,
        "is_hosting": purity["is_hosting"],
        "is_proxy": purity["is_proxy"],
        "is_mobile": purity["is_mobile"],
        "error": None,
    }
    if google_eval:
        enriched["geo_country"] = geo_country
        enriched.update(google_eval)
    return enriched

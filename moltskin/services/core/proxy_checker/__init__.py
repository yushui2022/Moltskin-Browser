"""代理连通性、多渠道出口探测与本机直连 IP 检测（纯自研 HTTP/SOCKS5 探测 + 离线 MMDB 兜底）。"""

from __future__ import annotations

import socket
from urllib.request import getproxies

import httpx

from .. import db, geoip, proxy_settings, workbench_location
from ..proxy_bridge import ProxyBridge
from ..proxy_settings import normalize_host
from ..secret_store import decrypt
from .direct_preproxy import (
    _DIRECT_CACHE_TTL_SEC,
    _DIRECT_FAIL_CACHE_TTL_SEC,
    _direct_cache,
    _direct_cache_lock,
    _direct_warm_inflight,
    _direct_warm_lock,
    _is_loopback_port_open,
    _race_direct_probe_urls,
    cached_direct_ip,
    check_direct_ip,
    check_system_proxy,
    detect_local_preproxies,
    has_fresh_direct_ip_failure,
    probe_preproxy,
    warm_direct_ip_async,
)
from .google_geo import (
    detect_google_captcha,
    evaluate_google_geo_consistency,
    extract_google_country_from_policies,
    extract_google_country_from_youtube,
    format_google_geo_label,
    probe_google_geo,
)
from .intel import (
    IP_TYPE_LABELS,
    _DATACENTER_KEYWORDS,
    _INTEL_CACHE,
    _INTEL_CACHE_LOCK,
    _MOBILE_CARRIER_KEYWORDS,
    _RESIDENTIAL_ISP_KEYWORDS,
    _enrich_with_local_geo,
    _lookup_ip_intel,
    _parse_probe_response,
    _probe_urls_for_channel,
    classify_ip_org,
    evaluate_ip_purity,
)
from .proxy_probe import (
    _friendly_proxy_error,
    _is_proxy_auth_error,
    _is_proxy_connect_error,
    _probe_via_direct_client,
    _probe_via_relay_bridge,
    check_and_save,
    check_proxy,
)
from .refresh import (
    _REFRESH_BLOCKED_HOSTS,
    _REFRESH_BLOCKED_SUFFIXES,
    _REFRESH_CGNAT_NET,
    _is_blocked_refresh_ip,
    decrypt_refresh_url,
    encrypt_refresh_url,
    trigger_proxy_refresh,
    validate_refresh_url,
)
from .routing import (
    PROBE_CHANNELS,
    _proxy_url,
    _str_field,
    _system_proxy_url,
    routed_proxy_url,
)

__all__ = [
    "IP_TYPE_LABELS",
    "PROBE_CHANNELS",
    "ProxyBridge",
    "_DATACENTER_KEYWORDS",
    "_DIRECT_CACHE_TTL_SEC",
    "_DIRECT_FAIL_CACHE_TTL_SEC",
    "_INTEL_CACHE",
    "_INTEL_CACHE_LOCK",
    "_MOBILE_CARRIER_KEYWORDS",
    "_REFRESH_BLOCKED_HOSTS",
    "_REFRESH_BLOCKED_SUFFIXES",
    "_REFRESH_CGNAT_NET",
    "_RESIDENTIAL_ISP_KEYWORDS",
    "_direct_cache",
    "_direct_cache_lock",
    "_direct_warm_inflight",
    "_direct_warm_lock",
    "_enrich_with_local_geo",
    "_friendly_proxy_error",
    "_is_blocked_refresh_ip",
    "_is_loopback_port_open",
    "_is_proxy_auth_error",
    "_is_proxy_connect_error",
    "_lookup_ip_intel",
    "_parse_probe_response",
    "_probe_urls_for_channel",
    "_probe_via_direct_client",
    "_probe_via_relay_bridge",
    "_proxy_url",
    "_race_direct_probe_urls",
    "_str_field",
    "_system_proxy_url",
    "cached_direct_ip",
    "check_and_save",
    "check_direct_ip",
    "check_proxy",
    "check_system_proxy",
    "classify_ip_org",
    "db",
    "decrypt",
    "decrypt_refresh_url",
    "detect_google_captcha",
    "detect_local_preproxies",
    "encrypt_refresh_url",
    "evaluate_google_geo_consistency",
    "evaluate_ip_purity",
    "extract_google_country_from_policies",
    "extract_google_country_from_youtube",
    "format_google_geo_label",
    "geoip",
    "getproxies",
    "has_fresh_direct_ip_failure",
    "httpx",
    "normalize_host",
    "probe_google_geo",
    "probe_preproxy",
    "proxy_settings",
    "routed_proxy_url",
    "socket",
    "trigger_proxy_refresh",
    "validate_refresh_url",
    "warm_direct_ip_async",
    "workbench_location",
]

"""Proxy URL builders, OS system proxy detection, relay routing, and probe channel defaults."""

from __future__ import annotations

from contextlib import contextmanager
import sys
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from urllib.request import getproxies

from .. import db, proxy_settings
from ..proxy_bridge import ProxyBridge
from ..proxy_settings import normalize_host
from ..secret_store import decrypt

PROBE_CHANNELS: dict[str, tuple[str, ...]] = {
    "ipinfo": (
        "https://ipinfo.io/json",
        "https://ip.decodo.com/json?provider=IPinfo",
        "https://api64.ipify.org?format=json",
        "https://checkip.amazonaws.com",
    ),
    "google": (
        "https://ipinfo.io/json",
        "https://ip.decodo.com/json?provider=IPinfo",
        "https://api64.ipify.org?format=json",
        "https://checkip.amazonaws.com",
    ),
    "decodo": (
        "https://ip.decodo.com/json?provider=IPinfo",
        "https://ipinfo.io/json",
        "https://api64.ipify.org?format=json",
        "https://checkip.amazonaws.com",
    ),
    "ipapi": (
        "https://ipwhois.app/json/",
        "https://ip.decodo.com/json?provider=IPinfo",
        "https://ipinfo.io/json",
        "https://api64.ipify.org?format=json",
    ),
    "ipify": (
        "https://api64.ipify.org?format=json",
        "https://checkip.amazonaws.com",
    ),
}


def _facade(name: str, default: Any) -> Any:
    """Resolve *name* on the ``proxy_checker`` package facade for monkeypatch transparency."""
    mod = sys.modules.get("moltskin.services.core.proxy_checker")
    return getattr(mod, name, default) if mod is not None else default


def _system_proxy_url() -> str | None:
    """Return OS-level system proxy URL (macOS scutil / Windows registry / env) matching Chromium's 系统网络."""
    get_px = _facade("getproxies", getproxies)
    try:
        proxies = get_px()
    except Exception:  # noqa: BLE001
        return None
    return proxy_settings.normalize_system_proxy_url(proxies)


def _proxy_url(
    protocol: str,
    host: str,
    port: int,
    username: str | None = None,
    password: str | None = None,
) -> str:
    try:
        scheme = proxy_settings.normalize_proxy_protocol(protocol, "http")
    except ValueError:
        raise ValueError(f"不支持的代理协议：{protocol}") from None
    clean_host = normalize_host(host)
    if ":" in clean_host and not clean_host.startswith("["):
        clean_host = f"[{clean_host}]"
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("代理端口范围无效")
    auth = ""
    if username or password is not None:
        enc_user = quote(username or "", safe="")
        enc_pass = quote(password or "", safe="")
        auth = f"{enc_user}:{enc_pass}@" if password is not None else f"{enc_user}@"
    return f"{scheme}://{auth}{clean_host}:{port}"


@contextmanager
def routed_proxy_url(proxy_url: str | None):
    """Route explicit profile proxy HTTP clients through ProxyBridge when pre-proxy or system relay applies."""
    if not proxy_url:
        yield proxy_url
        return
    endpoint = urlsplit(proxy_settings.normalize_proxy_url_scheme(proxy_url))
    try:
        scheme = proxy_settings.normalize_proxy_protocol(endpoint.scheme, "")
    except ValueError:
        yield proxy_url
        return
    host = endpoint.hostname or ""
    port = endpoint.port
    if scheme not in proxy_settings.SUPPORTED_PROXY_PROTOCOLS or not host or not port:
        yield proxy_url
        return

    bridge_cls = _facade("ProxyBridge", ProxyBridge)
    proxy_cfg = {
        "protocol": scheme,
        "host": host,
        "port": int(port),
        "username": unquote(endpoint.username or "") or None,
        "password": unquote(endpoint.password or "") or None,
    }
    preproxy_port = proxy_settings.socks5_preproxy_port(scheme, host)
    if preproxy_port is not None:
        bridge = bridge_cls(
            proxy_cfg,
            relay_mode="always",
            relay_url=f"http://127.0.0.1:{preproxy_port}",
            allow_local_relay=True,
        ).start()
        try:
            yield bridge.url
        finally:
            bridge.close()
        return

    matched_proxy: dict[str, Any] | None = None
    try:
        with db.session() as conn:
            row = conn.execute(
                "SELECT id, relay_mode, relay_url, relay_proxy_id, ssh_private_key, ssh_passphrase FROM proxies "
                "WHERE protocol=? AND LOWER(host)=? AND port=? AND COALESCE(username,'')=? LIMIT 1",
                (scheme, host.lower(), int(port), proxy_cfg["username"] or ""),
            ).fetchone()
            if row is not None:
                matched_proxy = dict(row)
                if scheme == "ssh":
                    proxy_cfg["ssh_private_key"] = decrypt(matched_proxy.get("ssh_private_key")) or ""
                    proxy_cfg["ssh_passphrase"] = decrypt(matched_proxy.get("ssh_passphrase")) or ""
    except Exception:  # noqa: BLE001 - safe before DB init
        matched_proxy = None

    per_mode = proxy_settings.normalize_per_proxy_relay_mode(
        matched_proxy.get("relay_mode") if matched_proxy else None,
        default="inherit",
    )
    relay_mode, eff_relay_cfg, _ = proxy_settings.resolve_proxy_relay_config(
        matched_proxy,
        system_proxy_override=_facade("_system_proxy_url", _system_proxy_url)(),
    )
    eff_relay = proxy_settings.relay_config_to_url(eff_relay_cfg)
    target_is_local = proxy_settings.is_local_or_non_global_host(host)
    if per_mode == "inherit" and target_is_local:
        relay_mode, eff_relay_cfg, eff_relay = "off", None, None
    if relay_mode == "always":
        if not ((eff_relay_cfg or eff_relay) and proxy_settings.can_relay_target(host, int(port), eff_relay_cfg or eff_relay)):
            from ..proxy_bridge import ProxyBridgeError

            raise ProxyBridgeError(
                "已配置始终经前置代理中转，但当前未解析到可用的前置代理（已拒绝静默直连）"
            )
    if relay_mode != "off" and (eff_relay_cfg or eff_relay) and proxy_settings.can_relay_target(host, int(port), eff_relay_cfg or eff_relay):
        bridge_kw: dict[str, Any] = {"relay_mode": relay_mode, "relay_url": eff_relay}
        if eff_relay_cfg and eff_relay_cfg.get("protocol") == "ssh":
            bridge_kw["relay_config"] = eff_relay_cfg
        bridge = bridge_cls(proxy_cfg, **bridge_kw).start()
        try:
            yield bridge.url
        finally:
            bridge.close()
        return

    # httpx 不原生支持 socks5-tls 与 ssh，需通过本地 ProxyBridge 转发
    if scheme in ("socks5-tls", "ssh"):
        bridge = bridge_cls(proxy_cfg, relay_mode="off").start()
        try:
            yield bridge.url
        finally:
            bridge.close()
        return

    yield proxy_url


def _str_field(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None

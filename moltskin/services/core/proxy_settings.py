"""Validate proxy endpoints and resolve optional system-proxy relay chaining."""

from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, ip_address
import os
import re
from threading import Lock
import time
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies

VALID_PROXY_RELAY_MODES: tuple[str, ...] = ("auto", "always", "off")
VALID_PER_PROXY_RELAY_MODES: tuple[str, ...] = ("inherit", "auto", "always", "off")
LOCAL_PREPROXY_CANDIDATES: tuple[tuple[int, str, str], ...] = (
    (7897, "http", "Clash Verge / Mihomo 混合端口"),
    (7890, "http", "Clash 混合端口"),
    (7891, "socks5", "Clash SOCKS5 端口"),
    (7893, "http", "Clash Meta 混合端口"),
    (10808, "socks5", "v2rayN SOCKS5 端口"),
    (10809, "http", "v2rayN HTTP 端口"),
    (6152, "http", "Surge HTTP 端口"),
    (6153, "socks5", "Surge SOCKS5 端口"),
    (2080, "socks5", "Nekoray / sing-box 端口"),
    (20170, "socks5", "v2rayA SOCKS5 端口"),
    (1087, "http", "Shadowsocks / V2Ray HTTP 端口"),
    (1080, "socks5", "本地 SOCKS5 端口"),
)
_RELAY_HINT_TTL_SEC = 300.0
_relay_hint_lock = Lock()
_relay_hint_cache: dict[tuple[str, int], float] = {}


def normalize_relay_mode(value: Any, *, default: str = "auto") -> str:
    mode = str(value or "").strip().lower()
    if mode in VALID_PROXY_RELAY_MODES:
        return mode
    return default


def normalize_per_proxy_relay_mode(value: Any, *, default: str = "inherit") -> str:
    mode = str(value or "").strip().lower()
    if mode in VALID_PER_PROXY_RELAY_MODES:
        return mode
    return default


def configured_relay_mode() -> str:
    """Return global proxy_relay_mode setting, safe before DB initialization."""
    from . import db

    try:
        raw = db.get_setting("proxy_relay_mode", "auto")
    except Exception:  # noqa: BLE001 - safe before DB init
        raw = "auto"
    return normalize_relay_mode(raw, default="auto")


def normalize_host(value: str) -> str:
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("主机格式无效")
    host = value.strip().lower()
    if ":" in host:
        address = host[1:-1] if host.startswith("[") and host.endswith("]") else host
        if "%" in address:
            raise ValueError("不支持带区域标识的 IPv6 地址")
        try:
            return f"[{IPv6Address(address)}]"
        except ValueError:
            raise ValueError("IPv6 地址无效") from None
    host = host.removesuffix(".")
    labels = host.split(".")
    if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", labels[-1]):
        try:
            return str(IPv4Address(host))
        except ValueError:
            raise ValueError("IPv4 地址无效") from None
    if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        raise ValueError("主机格式无效")
    return host


SUPPORTED_PROXY_PROTOCOLS = ("http", "https", "socks5", "socks5-tls", "ssh")
RELAY_PROXY_PROTOCOLS = ("http", "https", "socks5", "socks5-tls", "ssh")
SOCKS5_PROTOCOLS = ("socks5", "socks5-tls")
_SOCKS5_TLS_ALIASES = frozenset({"socks5-tls", "socks5+tls", "socks5_tls", "socks5s", "socks5hs"})
_SSH_ALIASES = frozenset({"ssh", "ssh-tunnel", "ssh_tunnel", "ssh-socks", "ssh-dynamic"})


def normalize_proxy_protocol(raw: str | None, default: str = "http") -> str:
    """规范化代理协议名（支持 http / https / socks5 / socks5-tls / ssh 及常见别名）。"""
    if not raw:
        return default
    p = str(raw).strip().lower()
    if p in _SOCKS5_TLS_ALIASES:
        return "socks5-tls"
    if p in ("socks5", "socks5h", "socks"):
        return "socks5"
    if p in _SSH_ALIASES:
        return "ssh"
    if p in ("http", "https"):
        return p
    raise ValueError(f"不支持的代理协议：{raw}（仅支持 HTTP、HTTPS、SOCKS5、SOCKS5-TLS、SSH）")


def is_socks5_protocol(protocol: str | None) -> bool:
    return str(protocol or "").strip().lower() in (*SOCKS5_PROTOCOLS, "socks5h", *_SOCKS5_TLS_ALIASES)


def chromium_proxy_server(proxy) -> str:
    # Credentials, TLS-wrapped SOCKS5, and SSH tunnels are consumed by the loopback
    # proxy bridge, never by the Chromium command line. This helper only validates the upstream endpoint.
    protocol = proxy["protocol"]
    port = proxy["port"]
    if protocol not in SUPPORTED_PROXY_PROTOCOLS:
        raise ValueError("Chromium 代理协议须为 HTTP、HTTPS、SOCKS5、SOCKS5-TLS 或 SSH")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("代理端口须在 1 至 65535 之间")
    return f"{protocol}://{normalize_host(proxy['host'])}:{port}"


def normalize_system_proxy_url(proxies: dict[str, Any] | None) -> str | None:
    """Normalize a ``urllib.request.getproxies()`` mapping to a single proxy URL."""
    if not isinstance(proxies, dict) or not proxies:
        return None
    for key in ("https", "http", "socks5", "socks", "all"):
        raw = str(proxies.get(key) or "").strip()
        if not raw:
            continue
        if "://" not in raw:
            scheme = "socks5" if key.startswith("socks") else "http"
            raw = f"{scheme}://{raw}"
        elif raw.startswith("socks://"):
            raw = "socks5://" + raw[len("socks://") :]
        elif raw.startswith("socks5h://"):
            raw = "socks5://" + raw[len("socks5h://") :]
        elif key.startswith("socks") and raw.startswith(("http://", "https://")):
            # macOS urllib.request.getproxies_macosx_sysconf prefixes SOCKS entries with http://
            _, _, rest = raw.partition("://")
            raw = f"socks5://{rest}"
        elif key == "https" and raw.startswith("https://"):
            http_equiv = str(proxies.get("http") or "").strip()
            if http_equiv.startswith("http://") or "127.0.0.1" in raw or "localhost" in raw:
                raw = "http://" + raw[len("https://") :]
        return raw
    return None


def system_proxy_url() -> str | None:
    """Return OS-level system proxy URL (macOS scutil / Windows registry / env)."""
    try:
        return normalize_system_proxy_url(getproxies())
    except Exception:  # noqa: BLE001
        return None


def normalize_proxy_url_scheme(raw_url: str) -> str:
    """Rewrite RFC-invalid underscore proxy schemes (e.g. ``socks5_tls://``) before ``urlsplit``."""
    out = re.sub(r"^socks5_tls://", "socks5-tls://", raw_url, flags=re.IGNORECASE)
    return re.sub(r"^ssh_tunnel://", "ssh://", out, flags=re.IGNORECASE)


def parse_relay_url(raw_url: str | None) -> dict[str, Any] | None:
    """Parse a pre-proxy URL into ``{protocol, host, port, username, password, url}``."""
    text = str(raw_url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = f"http://{text}"
    text = normalize_proxy_url_scheme(text)
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "http").strip().lower()
    if scheme in _SOCKS5_TLS_ALIASES:
        scheme = "socks5-tls"
    elif scheme in ("socks", "socks5h"):
        scheme = "socks5"
    elif scheme in _SSH_ALIASES:
        scheme = "ssh"
    if scheme not in RELAY_PROXY_PROTOCOLS:
        return None
    host = (parsed.hostname or "").strip()
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None and scheme == "ssh":
        port = 22
    if not host or not port or not 1 <= port <= 65535:
        return None
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return {
        "protocol": scheme,
        "host": host,
        "port": int(port),
        "username": username,
        "password": password,
        "url": f"{scheme}://{url_host}:{int(port)}",
    }


def redact_proxy_url(raw_url: str | None) -> str | None:
    parsed = parse_relay_url(raw_url)
    return parsed["url"] if parsed else None


def validate_custom_relay_url(raw_url: str | None) -> str:
    """Validate and canonicalize an explicit custom pre-proxy URL (empty string clears it)."""
    from urllib.parse import quote

    text = str(raw_url or "").strip()
    if not text:
        return ""
    if len(text) > 1024 or re.search(r"[\x00-\x1f\x7f-\x9f\s]", text):
        raise ValueError("前置代理地址格式无效（不能包含空格或控制字符）")
    parsed = parse_relay_url(text)
    if parsed is None:
        raise ValueError(
            "前置代理地址无效，请填写如 http://127.0.0.1:7897、socks5://127.0.0.1:7890 或 ssh://user:pass@host:22"
        )
    try:
        clean_host = normalize_host(parsed["host"])
    except ValueError as exc:
        raise ValueError(f"前置代理主机无效：{exc}") from exc
    username = parsed["username"]
    password = parsed["password"]
    if parsed["protocol"] == "ssh":
        if not username or not password:
            raise ValueError(
                "SSH 前置地址须包含用户名和密码（如 ssh://user:pass@host:22）；使用私钥认证请先在代理池添加 SSH 节点，再通过「代理池前置节点」选择"
            )
    if password and not username:
        raise ValueError("前置代理填写密码时需要同时提供用户名")
    if username and ":" in username and parsed["protocol"] not in (*SOCKS5_PROTOCOLS, "ssh"):
        raise ValueError("HTTP 前置代理用户名不能包含冒号")
    auth = ""
    if username:
        enc_u = quote(username, safe="")
        enc_p = quote(password or "", safe="")
        auth = f"{enc_u}:{enc_p}@" if password is not None else f"{enc_u}@"
    return f"{parsed['protocol']}://{auth}{clean_host}:{int(parsed['port'])}"


def encrypt_relay_url(raw_url: str | None) -> str:
    """Validate and encrypt a custom pre-proxy URL before storing in SQLite."""
    from .secret_store import encrypt

    clean = validate_custom_relay_url(raw_url)
    if not clean:
        return ""
    return encrypt(clean) or ""


def decrypt_relay_url(stored: str | None) -> str:
    """Decrypt a stored custom pre-proxy URL (transparently accepting plaintext values)."""
    from .secret_store import decrypt

    raw = str(stored or "").strip()
    if not raw:
        return ""
    if "://" in raw and raw.split("://", 1)[0].lower() in (
        "http", "https", "socks", "socks5", "socks5h", *_SOCKS5_TLS_ALIASES, *_SSH_ALIASES
    ):
        return raw
    try:
        return (decrypt(raw) or "").strip()
    except ValueError:
        return ""


def configured_relay_url() -> str | None:
    """Return the decrypted user-configured custom pre-proxy URL, or None if not set."""
    from . import db

    try:
        stored = db.get_setting("proxy_relay_url", "")
    except Exception:  # noqa: BLE001 - safe before DB init
        return None
    raw = decrypt_relay_url(stored)
    if not raw:
        return None
    parsed = parse_relay_url(raw)
    return raw if parsed else None


_UNSET: Any = object()


def effective_relay_url(*, system_proxy_override: Any = _UNSET) -> tuple[str | None, str]:
    """Resolve the active pre-proxy URL and its source ('custom' | 'system' | 'none')."""
    custom = configured_relay_url()
    if custom:
        return custom, "custom"
    sys_url = system_proxy_url() if system_proxy_override is _UNSET else system_proxy_override
    if sys_url:
        return sys_url, "system"
    return None, "none"


def proxy_row_to_relay_url(row: Any) -> str | None:
    """Build a decrypted canonical relay URL from a ``proxies`` table row or dict."""
    from urllib.parse import quote

    from .secret_store import decrypt

    if not row:
        return None
    try:
        proto = normalize_proxy_protocol(row["protocol"], "http")
        if proto not in RELAY_PROXY_PROTOCOLS:
            return None
        host = normalize_host(str(row["host"] or ""))
        port = int(row["port"])
    except (KeyError, TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    username = str(row["username"] or "").strip() if "username" in row.keys() else ""
    raw_pass = row["password"] if "password" in row.keys() else None
    try:
        plain_pass = decrypt(raw_pass) if raw_pass else None
    except ValueError:
        plain_pass = None
    auth = ""
    if username or plain_pass is not None:
        enc_u = quote(username, safe="")
        enc_p = quote(plain_pass or "", safe="")
        auth = f"{enc_u}:{enc_p}@" if plain_pass is not None else f"{enc_u}@"
    return f"{proto}://{auth}{host}:{port}"


def proxy_row_to_relay_config(row: Any) -> dict[str, Any] | None:
    """Build a decrypted relay config dict (including SSH private key/passphrase) from a ``proxies`` row."""
    from .secret_store import decrypt

    if not row:
        return None
    row_keys = set(row.keys()) if hasattr(row, "keys") else set()
    try:
        proto = normalize_proxy_protocol(row["protocol"], "http")
        if proto not in RELAY_PROXY_PROTOCOLS:
            return None
        host = normalize_host(str(row["host"] or ""))
        port = int(row["port"])
    except (KeyError, TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    username = str(row["username"] or "").strip() if "username" in row_keys else ""
    raw_pass = row["password"] if "password" in row_keys else None
    raw_ssh_key = row["ssh_private_key"] if "ssh_private_key" in row_keys else None
    raw_ssh_pp = row["ssh_passphrase"] if "ssh_passphrase" in row_keys else None
    try:
        plain_pass = decrypt(raw_pass) if raw_pass else None
        plain_ssh_key = (decrypt(raw_ssh_key) or "") if raw_ssh_key else ""
        plain_ssh_pp = (decrypt(raw_ssh_pp) or "") if raw_ssh_pp else ""
    except ValueError:
        return None
    clean_host = host.strip("[]")
    url_host = f"[{clean_host}]" if ":" in clean_host else clean_host
    cfg: dict[str, Any] = {
        "protocol": proto,
        "host": clean_host,
        "port": port,
        "username": username or None,
        "password": plain_pass,
        "url": f"{proto}://{url_host}:{port}",
    }
    if proto == "ssh":
        cfg["ssh_private_key"] = plain_ssh_key
        cfg["ssh_passphrase"] = plain_ssh_pp
    return cfg


def relay_config_to_url(cfg: dict[str, Any] | None) -> str | None:
    """Format a relay config dict as a URL string (preserving user/pass; SSH keys remain in dict)."""
    from urllib.parse import quote

    if not isinstance(cfg, dict):
        return None
    proto = str(cfg.get("protocol") or "").strip().lower()
    host = str(cfg.get("host") or "").strip().strip("[]")
    port = cfg.get("port")
    if proto not in RELAY_PROXY_PROTOCOLS or not host or not port:
        return None
    url_host = f"[{host}]" if ":" in host else host
    username = str(cfg.get("username") or "").strip()
    password = cfg.get("password")
    auth = ""
    if username or password is not None:
        enc_u = quote(username, safe="")
        enc_p = quote(str(password or ""), safe="")
        auth = f"{enc_u}:{enc_p}@" if password is not None else f"{enc_u}@"
    return f"{proto}://{auth}{url_host}:{int(port)}"


def resolve_proxy_node_relay_config(
    relay_proxy_id: str | None, *, exclude_proxy_id: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Look up another saved proxy node by ID as a full relay config (preserving SSH private keys)."""
    from . import db

    clean_id = str(relay_proxy_id or "").strip()
    if not clean_id:
        return None, None
    if exclude_proxy_id and clean_id == str(exclude_proxy_id).strip():
        return None, None
    try:
        with db.session() as conn:
            row = conn.execute(
                "SELECT id, name, protocol, host, port, username, password, ssh_private_key, ssh_passphrase "
                "FROM proxies WHERE id=?",
                (clean_id,),
            ).fetchone()
    except Exception:  # noqa: BLE001 - safe before DB init
        return None, None
    if row is None:
        return None, None
    return proxy_row_to_relay_config(row), str(row["name"] or "")


def resolve_proxy_node_relay(
    relay_proxy_id: str | None, *, exclude_proxy_id: str | None = None
) -> tuple[str | None, str | None]:
    """Look up another saved proxy node by ID to serve as a pre-proxy.

    Returns ``(decrypted_relay_url, display_name)`` or ``(None, None)``.
    Self-references are rejected to prevent relay loops.
    """
    from . import db

    clean_id = str(relay_proxy_id or "").strip()
    if not clean_id:
        return None, None
    if exclude_proxy_id and clean_id == str(exclude_proxy_id).strip():
        return None, None
    try:
        with db.session() as conn:
            row = conn.execute(
                "SELECT id, name, protocol, host, port, username, password FROM proxies WHERE id=?",
                (clean_id,),
            ).fetchone()
    except Exception:  # noqa: BLE001 - safe before DB init
        return None, None
    if row is None:
        return None, None
    return proxy_row_to_relay_url(row), str(row["name"] or "")


def resolve_proxy_relay_config(
    proxy: dict[str, Any] | None = None,
    *,
    relay_mode_override: str | None = None,
    relay_url_override: str | None = None,
    relay_proxy_id_override: str | None = None,
    system_proxy_override: Any = _UNSET,
) -> tuple[str, dict[str, Any] | None, str]:
    """Resolve effective ``(relay_mode, relay_config_dict, relay_source)`` for a proxy endpoint.

    Preserves full SSH credentials (including in-memory decrypted private key & passphrase) when
    resolved from a saved ``relay_proxy_id`` node.
    """
    px = proxy if isinstance(proxy, dict) else {}
    px_id = str(px.get("id") or "").strip() or None

    if relay_mode_override is not None:
        per_mode = normalize_per_proxy_relay_mode(relay_mode_override, default="inherit")
    else:
        per_mode = normalize_per_proxy_relay_mode(px.get("relay_mode"), default="inherit")

    if per_mode == "off":
        return "off", None, "none"

    node_id = (
        str(relay_proxy_id_override).strip()
        if relay_proxy_id_override is not None
        else str(px.get("relay_proxy_id") or "").strip()
    )
    raw_custom = (
        str(relay_url_override).strip()
        if relay_url_override is not None
        else str(px.get("relay_url") or "").strip()
    )

    if per_mode in ("auto", "always"):
        if node_id:
            node_cfg, _ = resolve_proxy_node_relay_config(node_id, exclude_proxy_id=px_id)
            if node_cfg:
                return per_mode, node_cfg, "proxy_node"
            return per_mode, None, "proxy_node_missing"
        if raw_custom:
            dec = decrypt_relay_url(raw_custom)
            parsed = parse_relay_url(dec) if dec else None
            if parsed:
                return per_mode, parsed, "proxy_custom"
            return per_mode, None, "proxy_custom_invalid"
        g_url, g_src = effective_relay_url(system_proxy_override=system_proxy_override)
        return per_mode, (parse_relay_url(g_url) if g_url else None), g_src

    g_mode = configured_relay_mode()
    if g_mode == "off":
        return "off", None, "none"
    if relay_proxy_id_override is not None and node_id:
        node_cfg, _ = resolve_proxy_node_relay_config(node_id, exclude_proxy_id=px_id)
        if node_cfg:
            return g_mode, node_cfg, "proxy_node"
        return g_mode, None, "proxy_node_missing"
    if relay_url_override is not None and raw_custom:
        dec = decrypt_relay_url(raw_custom)
        parsed = parse_relay_url(dec) if dec else None
        if parsed:
            return g_mode, parsed, "proxy_custom"
        return g_mode, None, "proxy_custom_invalid"
    g_url, g_src = effective_relay_url(system_proxy_override=system_proxy_override)
    return g_mode, (parse_relay_url(g_url) if g_url else None), g_src


def resolve_proxy_relay(
    proxy: dict[str, Any] | None = None,
    *,
    relay_mode_override: str | None = None,
    relay_url_override: str | None = None,
    relay_proxy_id_override: str | None = None,
    system_proxy_override: Any = _UNSET,
) -> tuple[str, str | None, str]:
    """Resolve effective ``(relay_mode, relay_url, relay_source)`` for a proxy endpoint.

    Precedence:
    1. Explicit ``relay_mode_override`` / ``relay_url_override`` / ``relay_proxy_id_override``.
    2. Per-proxy ``proxy['relay_mode']`` (``off`` bypasses global relay; ``auto``/``always``
       prefer ``proxy['relay_proxy_id']`` then ``proxy['relay_url']`` then global relay).
    3. Global ``settings.proxy_relay_mode`` + ``effective_relay_url()`` when mode is ``inherit``.
    """
    px = proxy if isinstance(proxy, dict) else {}
    px_id = str(px.get("id") or "").strip() or None

    if relay_mode_override is not None:
        per_mode = normalize_per_proxy_relay_mode(relay_mode_override, default="inherit")
    else:
        per_mode = normalize_per_proxy_relay_mode(px.get("relay_mode"), default="inherit")

    if per_mode == "off":
        return "off", None, "none"

    node_id = (
        str(relay_proxy_id_override).strip()
        if relay_proxy_id_override is not None
        else str(px.get("relay_proxy_id") or "").strip()
    )
    raw_custom = (
        str(relay_url_override).strip()
        if relay_url_override is not None
        else str(px.get("relay_url") or "").strip()
    )

    if per_mode in ("auto", "always"):
        if node_id:
            node_url, _ = resolve_proxy_node_relay(node_id, exclude_proxy_id=px_id)
            if node_url:
                return per_mode, node_url, "proxy_node"
            return per_mode, None, "proxy_node_missing"
        if raw_custom:
            dec = decrypt_relay_url(raw_custom)
            if dec and parse_relay_url(dec):
                return per_mode, dec, "proxy_custom"
            return per_mode, None, "proxy_custom_invalid"
        g_url, g_src = effective_relay_url(system_proxy_override=system_proxy_override)
        return per_mode, g_url, g_src

    # per_mode == "inherit": follow global settings, unless caller explicitly supplied a relay override
    g_mode = configured_relay_mode()
    if g_mode == "off":
        return "off", None, "none"
    if relay_proxy_id_override is not None and node_id:
        node_url, _ = resolve_proxy_node_relay(node_id, exclude_proxy_id=px_id)
        if node_url:
            return g_mode, node_url, "proxy_node"
        return g_mode, None, "proxy_node_missing"
    if relay_url_override is not None and raw_custom:
        dec = decrypt_relay_url(raw_custom)
        if dec and parse_relay_url(dec):
            return g_mode, dec, "proxy_custom"
        return g_mode, None, "proxy_custom_invalid"
    g_url, g_src = effective_relay_url(system_proxy_override=system_proxy_override)
    return g_mode, g_url, g_src


def clear_all_relay_hints() -> None:
    with _relay_hint_lock:
        _relay_hint_cache.clear()


def is_local_or_non_global_host(host: str) -> bool:
    """Return True for loopback, LAN, link-local, CGNAT, or Fake-IP targets that must never be relayed."""
    clean = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not clean:
        return True
    if clean in ("localhost", "localhost.localdomain") or clean.endswith((".local", ".localhost")):
        return True
    try:
        addr = ip_address(clean)
    except ValueError:
        return False
    eff = getattr(addr, "ipv4_mapped", None) or addr
    return not eff.is_global


def socks5_preproxy_port(protocol: str, host: str) -> int | None:
    """Optional explicit local HTTP CONNECT pre-proxy port for non-loopback SOCKS5 endpoints."""
    raw = os.environ.get("MOLTSKIN_SOCKS5_PREPROXY_PORT", "").strip()
    if not raw or not is_socks5_protocol(protocol):
        return None
    clean = normalize_host(host)
    if clean == "localhost" or clean.endswith(".localhost"):
        return None
    if clean.startswith("["):
        addr = IPv6Address(clean[1:-1])
        if (addr.ipv4_mapped or addr).is_loopback:
            return None
    elif clean.startswith("127.") and clean.replace(".", "").isdigit():
        return None
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 1 <= int(raw) <= 65535:
        raise ValueError("MOLTSKIN_SOCKS5_PREPROXY_PORT must be a local HTTP proxy port (1-65535)")
    return int(raw)


def _is_loopback_host(host: str) -> bool:
    clean = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not clean or clean in ("localhost", "localhost.localdomain") or clean.endswith(".localhost"):
        return True
    try:
        addr = ip_address(clean)
    except ValueError:
        return False
    eff = getattr(addr, "ipv4_mapped", None) or addr
    return eff.is_loopback


def can_relay_target(
    target_host: str,
    target_port: int,
    relay_url: str | dict[str, Any] | None,
    *,
    allow_local: bool = False,
) -> bool:
    """Return True if connecting to ``target_host:target_port`` through ``relay_url`` is safe (no loops)."""
    if isinstance(relay_url, dict):
        relay = relay_url if relay_url.get("protocol") in RELAY_PROXY_PROTOCOLS and relay_url.get("host") and relay_url.get("port") else None
    else:
        relay = parse_relay_url(relay_url)
    if relay is None:
        return False
    clean_target = str(target_host or "").strip().strip("[]").lower().rstrip(".")
    clean_relay = str(relay["host"] or "").strip().strip("[]").lower().rstrip(".")
    if not clean_target:
        return False
    if clean_target == clean_relay and int(target_port) == int(relay["port"]):
        return False
    if not allow_local and is_local_or_non_global_host(clean_target):
        # A non-loopback SSH jump host can safely forward to a proxy on its own loopback or private VPC.
        if not (relay.get("protocol") == "ssh" and not _is_loopback_host(clean_relay)):
            return False
    return True


def mark_relay_hint(host: str, port: int, *, ttl: float = _RELAY_HINT_TTL_SEC) -> None:
    key = (str(host or "").strip().strip("[]").lower(), int(port))
    if not key[0]:
        return
    with _relay_hint_lock:
        _relay_hint_cache[key] = time.monotonic() + max(1.0, float(ttl))


def clear_relay_hint(host: str, port: int) -> None:
    key = (str(host or "").strip().strip("[]").lower(), int(port))
    with _relay_hint_lock:
        _relay_hint_cache.pop(key, None)


def has_relay_hint(host: str, port: int) -> bool:
    key = (str(host or "").strip().strip("[]").lower(), int(port))
    now = time.monotonic()
    with _relay_hint_lock:
        exp = _relay_hint_cache.get(key)
        if exp is None:
            return False
        if now >= exp:
            _relay_hint_cache.pop(key, None)
            return False
        return True

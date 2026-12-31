"""Smart parser for user-pasted proxy credentials and vendor test commands.

Supports real-world formats copied directly from proxy providers (Decodo /
Smartproxy, Oxylabs, Bright Data, IPRoyal, PIA/922, etc.):
  1. Multi-line `curl` snippets with optional region/remark header lines:
       美国
       curl -U "user-region-us-ip-48.45.79.140:YourProxyPass_2026" -x "isp.decodo.com:10001" "https://ip.decodo.com/json?provider=IPinfo"
  2. Standard & extended URIs:
       http://user:pass@host:port
       socks5h://user:pass@host:port
       socks5://host:port:user:pass
  3. Compact vendor strings:
       host:port:user:pass
       user:pass@host:port
       host:port@user:pass
       [ipv6]:port:user:pass
  4. Multi-line key/value blocks (主机/Host, 端口/Port, 账号/Username, 密码/Password).
"""

from __future__ import annotations

import re
import shlex
from typing import Any
from urllib.parse import unquote

from .proxy_settings import normalize_host

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_EMBEDDED_IPV4_RE = re.compile(r"(?:^|[-_])ip[-_](\d{1,3}(?:\.\d{1,3}){3})(?:$|[-_])", re.IGNORECASE)
_EMBEDDED_COUNTRY_RE = re.compile(
    r"(?:^|[-_])(?:country|cc|region|zone)[-_]([a-z]{2})(?:$|[-_])", re.IGNORECASE
)


class ProxyParseError(ValueError):
    """Raised when user-pasted text cannot be parsed into a valid proxy."""


def _clean_quotes(text: str) -> str:
    return (
        text.replace("\ufeff", "")
        .replace("“", '"')
        .replace("”", '"')
        .replace("‘", "'")
        .replace("’", "'")
    )


def _normalize_protocol(raw: str | None, default: str = "http") -> str:
    if not raw:
        return default
    p = raw.strip().lower()
    if p in ("socks5-tls", "socks5+tls", "socks5_tls", "socks5s", "socks5hs"):
        return "socks5-tls"
    if p in ("socks5", "socks5h", "socks"):
        return "socks5"
    if p in ("ssh", "ssh-tunnel", "ssh_tunnel", "ssh-socks", "ssh-dynamic"):
        return "ssh"
    if p in ("http", "https"):
        return p
    raise ProxyParseError(f"不支持的代理协议：{raw}（仅支持 HTTP、HTTPS、SOCKS5、SOCKS5-TLS、SSH）")


def _detect_channel_from_text(text: str) -> str:
    lower = text.lower()
    if "decodo.com" in lower or "smartproxy.com" in lower:
        return "decodo"
    if "ip-api.com" in lower:
        return "ipapi"
    if "ipify.org" in lower:
        return "ipify"
    return "ipinfo"


def _split_port_fragment(host_port: str) -> tuple[str, str]:
    """拆分 `host:port#label` 尾部备注标签，仅在端口后存在 `#label` 时生效。"""
    m = re.match(r"^((?:\[[^\]]+\]|[^:\s]+):\d{1,5})(?:#([^\s]+))?$", host_port)
    if not m:
        return host_port, ""
    return m.group(1), unquote((m.group(2) or "").strip())


def _split_host_only_fragment(host_text: str) -> tuple[str, str]:
    """拆分无端口的 `host#label` 或 `[ipv6]#label`（用于默认端口 22 的 SSH URI）。"""
    m = re.match(r"^(\[[^\]]+\]|[^:\s#]+)(?:#([^\s]+))?$", host_text)
    if not m:
        return host_text, ""
    return m.group(1), unquote((m.group(2) or "").strip())


def _parse_endpoint_token_with_label(
    token: str, default_protocol: str = "http"
) -> tuple[str, str, int, str | None, str | None, str]:
    """Parse an endpoint token like `host:port`, `http://u:p@host:port#us`, `socks5-tls://...`, or `ssh://root@host`."""
    raw = token.strip()
    protocol = default_protocol
    username: str | None = None
    password: str | None = None
    fragment_label = ""

    scheme_match = re.match(r"^([a-z][a-z0-9+._-]*):\/\/(.*)$", raw, re.IGNORECASE)
    if scheme_match:
        protocol = _normalize_protocol(scheme_match.group(1), default_protocol)
        rest = scheme_match.group(2).rstrip("/")
    else:
        rest = raw

    if "@" in rest:
        # Split on the LAST `@` so raw `@` (or `#`) inside a password before `@host:port` is preserved.
        left, right = rest.rsplit("@", 1)
        right_clean, right_label = _split_port_fragment(right)
        # Check whether right is `host:port[#label]` or `user:pass` (`host:port@user:pass`)
        if re.match(r"^(?:\[[^\]]+\]|[^:\s]+):\d{1,5}$", right_clean):
            cred_part, host_port = left, right_clean
            fragment_label = right_label
            host_raw, port_raw = host_port.rsplit(":", 1)
        elif re.match(r"^(?:\[[^\]]+\]|[^:\s]+):\d{1,5}$", left):
            host_port, cred_part = left, right
            host_raw, port_raw = host_port.rsplit(":", 1)
        elif protocol == "ssh":
            host_only, host_label = _split_host_only_fragment(right)
            if not host_only:
                raise ProxyParseError("SSH 代理地址格式无效，请检查主机与端口")
            cred_part = left
            host_raw, port_raw = host_only, "22"
            fragment_label = host_label
        else:
            raise ProxyParseError("代理地址格式无效，请检查主机与端口")
        if ":" in cred_part:
            u_raw, p_raw = cred_part.split(":", 1)
            username = unquote(u_raw)
            password = unquote(p_raw)
        else:
            username = unquote(cred_part)
            password = ""
    else:
        # Could be `[ipv6]:port[#label]`, `[ipv6]:port:user:pass`, `host:port[#label]`, or `host:port:user:pass`
        v6_match = re.match(r"^(\[[^\]]+\]):(\d{1,5})(?:(?::([^:]*):(.*))|(?:#([^\s]+)))?$", rest)
        if v6_match:
            host_raw, port_raw, u_opt, p_opt, frag_opt = v6_match.groups()
            if u_opt is not None:
                username, password = u_opt, p_opt or ""
            elif frag_opt:
                fragment_label = unquote(frag_opt.strip())
        else:
            hp_clean, hp_label = _split_port_fragment(rest)
            if hp_label:
                host_raw, port_raw = hp_clean.rsplit(":", 1)
                fragment_label = hp_label
            else:
                parts = rest.split(":")
                if len(parts) == 2:
                    host_raw, port_raw = parts
                elif len(parts) >= 4:
                    host_raw = parts[0]
                    port_raw = parts[1]
                    username = parts[2]
                    password = ":".join(parts[3:])
                elif protocol == "ssh":
                    host_only, host_label = _split_host_only_fragment(rest)
                    if not host_only:
                        raise ProxyParseError("SSH 代理格式无效，请检查主机地址")
                    host_raw, port_raw = host_only, "22"
                    fragment_label = host_label
                else:
                    raise ProxyParseError("代理格式无效，需要包含主机和端口（如 host:port 或 host:port:user:pass）")

    try:
        port = int(port_raw)
    except ValueError as exc:
        raise ProxyParseError("代理端口必须是 1–65535 的整数") from exc
    if not 1 <= port <= 65535:
        raise ProxyParseError("代理端口必须在 1–65535 之间")

    try:
        host = normalize_host(host_raw)
    except ValueError as exc:
        raise ProxyParseError(str(exc)) from exc

    return protocol, host, port, username, password, fragment_label


def _parse_endpoint_token(
    token: str, default_protocol: str = "http"
) -> tuple[str, str, int, str | None, str | None]:
    """Parse an endpoint token like `host:port`, `http://u:p@host:port`, or `socks5://host:port:u:p`."""
    protocol, host, port, username, password, _ = _parse_endpoint_token_with_label(token, default_protocol)
    return protocol, host, port, username, password


def _parse_curl_tokens(tokens: list[str]) -> tuple[str, str, int, str | None, str | None] | None:
    proxy_arg: str | None = None
    user_arg: str | None = None
    default_proto = "http"

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-x", "--proxy") and i + 1 < len(tokens):
            proxy_arg = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--proxy="):
            proxy_arg = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-x") and len(tok) > 2:
            proxy_arg = tok[2:]
            i += 1
            continue
        if tok in ("--socks5", "--socks5-hostname", "--socks5-basic") and i + 1 < len(tokens):
            proxy_arg = tokens[i + 1]
            default_proto = "socks5"
            i += 2
            continue
        if tok.startswith(("--socks5=", "--socks5-hostname=")):
            proxy_arg = tok.split("=", 1)[1]
            default_proto = "socks5"
            i += 1
            continue
        if tok in ("-U", "--proxy-user") and i + 1 < len(tokens):
            user_arg = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--proxy-user="):
            user_arg = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-U") and len(tok) > 2:
            user_arg = tok[2:]
            i += 1
            continue
        i += 1

    if not proxy_arg:
        return None

    protocol, host, port, username, password = _parse_endpoint_token(proxy_arg, default_proto)
    if user_arg is not None:
        if ":" in user_arg:
            u_part, p_part = user_arg.split(":", 1)
            username = u_part
            password = p_part
        else:
            username = user_arg
            password = ""
    return protocol, host, port, username, password


def _parse_ssh_command_tokens(
    tokens: list[str],
) -> tuple[str, str, int, str | None, str | None, str] | None:
    """Parse an OpenSSH CLI invocation like `ssh -D 1080 -p 2222 ubuntu@vps.example.com`."""
    if not tokens:
        return None
    idx = 0
    if tokens[0].lower() == "sudo":
        idx = 1
    if idx >= len(tokens) or tokens[idx].lower() not in ("ssh", "ssh.exe"):
        return None
    idx += 1

    port = 22
    login_user: str | None = None
    destination: str | None = None
    # Single-letter ssh options that consume a following argument (never reading -i paths from disk)
    opts_with_arg = set("BbcDEeFIiJLlmOopQRSWw")

    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            if idx + 1 < len(tokens) and destination is None:
                destination = tokens[idx + 1]
            break
        if tok.startswith("-") and len(tok) >= 2:
            # Walk short flags left-to-right so combined forms like -ND 1080 or -fCNp 2222 work cleanly.
            consumed_next = False
            pos = 1
            while pos < len(tok):
                flag = tok[pos]
                rest_in_tok = tok[pos + 1 :]
                if flag == "p":
                    val = rest_in_tok if rest_in_tok else (tokens[idx + 1] if idx + 1 < len(tokens) else "")
                    if not rest_in_tok:
                        consumed_next = True
                    try:
                        port = int(val)
                    except ValueError as exc:
                        raise ProxyParseError("SSH 端口必须是 1–65535 的整数") from exc
                    if not 1 <= port <= 65535:
                        raise ProxyParseError("SSH 端口必须在 1–65535 之间")
                    break
                if flag == "l":
                    val = rest_in_tok if rest_in_tok else (tokens[idx + 1] if idx + 1 < len(tokens) else "")
                    if not rest_in_tok:
                        consumed_next = True
                    login_user = val or login_user
                    break
                if flag in opts_with_arg:
                    if not rest_in_tok:
                        consumed_next = True
                    break
                pos += 1
            idx += 2 if consumed_next else 1
            continue
        if destination is None:
            destination = tok
            idx += 1
            continue
        idx += 1

    if not destination:
        return None

    # Handle `ssh://...` or `user@host[:port][#label]` or `host[:port]`
    if destination.lower().startswith("ssh://") or "@" in destination:
        proto, host, parsed_port, user, password, frag = _parse_endpoint_token_with_label(destination, "ssh")
        final_port = port if (port != 22 and parsed_port == 22) else parsed_port
        return proto, host, final_port, user or login_user, password, frag

    host_clean, frag_label = _split_host_only_fragment(destination)
    try:
        host = normalize_host(host_clean)
    except ValueError as exc:
        raise ProxyParseError(str(exc)) from exc
    return "ssh", host, port, login_user, None, frag_label


def _parse_kv_lines(lines: list[str]) -> tuple[str, str, int, str | None, str | None, str] | None:
    kv: dict[str, str] = {}
    for line in lines:
        m = re.match(r"^\s*([^:=：]{1,24})\s*[:=：]\s*(.+?)\s*$", line)
        if not m:
            continue
        key = m.group(1).strip().lower()
        val = m.group(2).strip().strip("\"'")
        kv[key] = val
    host = kv.get("host") or kv.get("ip") or kv.get("server") or kv.get("主机") or kv.get("服务器") or kv.get("地址")
    proto_raw = kv.get("protocol") or kv.get("type") or kv.get("scheme") or kv.get("协议") or kv.get("类型") or "http"
    protocol = _normalize_protocol(proto_raw, "http")
    port_str = kv.get("port") or kv.get("端口") or ("22" if protocol == "ssh" else None)
    if not host or not port_str:
        return None
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ProxyParseError("代理端口必须是整数") from exc
    if not 1 <= port <= 65535:
        raise ProxyParseError("代理端口必须在 1–65535 之间")
    try:
        norm_host = normalize_host(host)
    except ValueError as exc:
        raise ProxyParseError(str(exc)) from exc
    username = kv.get("username") or kv.get("user") or kv.get("login") or kv.get("账号") or kv.get("用户名")
    password = kv.get("password") or kv.get("pass") or kv.get("pwd") or kv.get("密码")
    name_hint = kv.get("name") or kv.get("remark") or kv.get("label") or kv.get("名称") or kv.get("备注") or ""
    return protocol, norm_host, port, username, password, name_hint


def _build_smart_name(label_hint: str, host: str, port: int, username: str | None) -> str:
    clean_label = re.sub(r"\s+", " ", (label_hint or "").strip()).strip("#-·:： ")
    sticky_ip = ""
    country_hint = ""
    if username:
        ip_m = _EMBEDDED_IPV4_RE.search(username)
        if ip_m:
            sticky_ip = ip_m.group(1)
        cc_m = _EMBEDDED_COUNTRY_RE.search(username)
        if cc_m:
            country_hint = cc_m.group(1).upper()

    if clean_label and sticky_ip and sticky_ip not in clean_label:
        return f"{clean_label} · {sticky_ip}"[:80]
    if clean_label:
        return clean_label[:80]
    if country_hint and sticky_ip:
        return f"{country_hint} · {sticky_ip}"[:80]
    if sticky_ip:
        return f"{sticky_ip} ({host}:{port})"[:80]
    if country_hint:
        return f"{country_hint} · {host}:{port}"[:80]
    return f"{host}:{port}"[:80]


def parse_proxy_text(text: str, *, default_protocol: str = "http") -> dict[str, Any]:
    """Parse any user-pasted proxy string or `curl` snippet into normalized proxy fields."""
    if not isinstance(text, str) or not text.strip():
        raise ProxyParseError("请粘贴或输入代理内容")

    norm_default_proto = _normalize_protocol(default_protocol, "http")
    cleaned = _clean_quotes(text)
    # Join shell backslash line continuations
    merged = re.sub(r"\\\s*\r?\n\s*", " ", cleaned).strip()
    raw_lines = [ln.strip() for ln in merged.splitlines() if ln.strip()]
    if not raw_lines:
        raise ProxyParseError("请粘贴或输入代理内容")

    channel = _detect_channel_from_text(merged)

    # 1. Check if any line contains a `curl` or `ssh` command (with optional region/label lines before/after)
    label_lines: list[str] = []
    curl_line: str | None = None
    ssh_cmd_line: str | None = None
    for ln in raw_lines:
        if re.match(r"^(?:sudo\s+)?curl(?:\.exe)?\b", ln, re.IGNORECASE) or (" -x " in f" {ln} " or " --proxy" in f" {ln} "):
            if curl_line is None:
                curl_line = ln
                continue
        if re.match(r"^(?:sudo\s+)?ssh(?:\.exe)?\s+", ln, re.IGNORECASE):
            # Distinguish `ssh -p 2222 user@host` / `ssh root@host` from space-separated `ssh host port user pass`
            if re.search(r"(?:^|\s)-[a-zA-Z]|@|ssh://", ln):
                if ssh_cmd_line is None:
                    ssh_cmd_line = ln
                    continue
        if not ln.startswith("#"):
            label_lines.append(ln)
        elif len(ln.lstrip("#").strip()) <= 32 and not curl_line and not ssh_cmd_line:
            label_lines.append(ln.lstrip("#").strip())

    parsed: tuple[str, str, int, str | None, str | None] | None = None
    label_hint = label_lines[0] if label_lines else ""

    if curl_line is not None:
        try:
            tokens = shlex.split(curl_line, posix=True)
        except ValueError:
            tokens = curl_line.split()
        parsed = _parse_curl_tokens(tokens)
        if parsed is None:
            raise ProxyParseError("未在 curl 命令中识别到 -x / --proxy / --socks5 代理参数")

    if parsed is None and ssh_cmd_line is not None:
        try:
            tokens = shlex.split(ssh_cmd_line, posix=True)
        except ValueError:
            tokens = ssh_cmd_line.split()
        ssh_res = _parse_ssh_command_tokens(tokens)
        if ssh_res is None:
            raise ProxyParseError("未在 ssh 命令中识别到有效的主机与端口")
        parsed = ssh_res[:5]
        if not label_hint and ssh_res[5]:
            label_hint = ssh_res[5]

    # 2. Try multi-line Key: Value blocks
    if parsed is None and len(raw_lines) >= 2:
        kv_res = _parse_kv_lines(raw_lines)
        if kv_res is not None:
            p_proto, p_host, p_port, p_user, p_pass, kv_name = kv_res
            parsed = (p_proto, p_host, p_port, p_user, p_pass)
            if kv_name:
                label_hint = kv_name

    # 3. Try single-line or labeled 2-line (e.g. Line 1 = "美国", Line 2 = "isp.decodo.com:10001:user:pass")
    if parsed is None:
        candidate_lines = [ln for ln in raw_lines if not ln.startswith("#")]
        if not candidate_lines:
            raise ProxyParseError("未找到有效的代理地址")
        if len(candidate_lines) >= 2:
            # Try last line as endpoint and first line as label (e.g. "美国\nisp.decodo.com:10001:u:p")
            try:
                ep = _parse_endpoint_token_with_label(candidate_lines[-1], norm_default_proto)
                parsed = ep[:5]
                label_hint = candidate_lines[0] or ep[5]
            except ProxyParseError:
                parsed = None
        if parsed is None:
            line = candidate_lines[0]
            # Support leading protocol word separated by space/comma/semicolon: `socks5 host port user pass`
            tokens = [t for t in re.split(r"[\s,;]+", line) if t]
            if len(tokens) == 1:
                ep = _parse_endpoint_token_with_label(tokens[0], norm_default_proto)
                parsed = ep[:5]
                if ep[5]:
                    label_hint = ep[5]
            elif len(tokens) >= 2 and tokens[0].lower() in (
                "http", "https", "socks5", "socks5h", "socks5-tls", "socks5+tls", "socks5_tls", "socks5s", "socks5hs",
                "ssh", "ssh-tunnel", "ssh_tunnel", "ssh-socks", "ssh-dynamic",
            ):
                proto = _normalize_protocol(tokens[0])
                if len(tokens) == 2:
                    ep = _parse_endpoint_token_with_label(tokens[1], proto)
                    parsed = ep[:5]
                    if ep[5]:
                        label_hint = ep[5]
                elif len(tokens) in (3, 5):
                    try:
                        h = normalize_host(tokens[1])
                        p = int(tokens[2])
                    except ValueError as exc:
                        raise ProxyParseError("无法识别代理格式，请检查主机与端口") from exc
                    if not 1 <= p <= 65535:
                        raise ProxyParseError("代理端口必须在 1–65535 之间")
                    u = tokens[3] if len(tokens) == 5 else None
                    pw = tokens[4] if len(tokens) == 5 else None
                    parsed = (proto, h, p, u, pw)
            elif len(tokens) in (2, 4):
                # Could be `美国 http://u:p@host:port` OR `host port [user pass]`
                try:
                    ep = _parse_endpoint_token_with_label(tokens[1], norm_default_proto)
                    parsed = ep[:5]
                    label_hint = tokens[0] or ep[5]
                except ProxyParseError:
                    try:
                        h = normalize_host(tokens[0])
                        p = int(tokens[1])
                    except ValueError as exc:
                        raise ProxyParseError("无法识别代理格式，请检查主机与端口") from exc
                    if not 1 <= p <= 65535:
                        raise ProxyParseError("代理端口必须在 1–65535 之间")
                    u = tokens[2] if len(tokens) == 4 else None
                    pw = tokens[3] if len(tokens) == 4 else None
                    parsed = (norm_default_proto, h, p, u, pw)
            else:
                # Try last token as endpoint and preceding text as label: `美国 US isp.decodo.com:10001:u:p`
                ep = _parse_endpoint_token_with_label(tokens[-1], norm_default_proto)
                parsed = ep[:5]
                label_hint = " ".join(tokens[:-1]) or ep[5]

    protocol, host, port, username, password = parsed
    username = username if username else None
    password = password if (password is not None and password != "") else None

    if password and not username:
        raise ProxyParseError("提供代理密码时必须包含用户名")
    for part in (username, password):
        if part is not None and _CONTROL_CHARS_RE.search(part):
            raise ProxyParseError("代理账号或密码包含无效控制字符")
    if username and ":" in username and protocol not in ("socks5", "socks5-tls", "ssh"):
        raise ProxyParseError("HTTP/HTTPS 代理用户名不能包含冒号")

    sticky_ip = None
    if username:
        m = _EMBEDDED_IPV4_RE.search(username)
        if m:
            sticky_ip = m.group(1)

    return {
        "name": _build_smart_name(label_hint, host, port, username),
        "protocol": protocol,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "channel": channel,
        "sticky_ip_hint": sticky_ip,
    }


def parse_proxy_lines(text: str, *, default_protocol: str = "http") -> list[dict[str, Any]]:
    """Parse multi-line pasted proxy list (one proxy or curl command per line)."""
    if not isinstance(text, str) or not text.strip():
        raise ProxyParseError("请粘贴至少一条代理内容")
    cleaned = _clean_quotes(text)
    merged = re.sub(r"\\\s*\r?\n\s*", " ", cleaned)
    items: list[dict[str, Any]] = []
    pending_label = ""
    for line_no, raw in enumerate(merged.splitlines(), start=1):
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        # Allow a standalone short region header line before a curl/proxy line (e.g. "美国\ncurl ...")
        if ":" not in ln and " " not in ln and len(ln) <= 24:
            pending_label = ln
            continue
        chunk = f"{pending_label}\n{ln}" if pending_label else ln
        pending_label = ""
        try:
            items.append(parse_proxy_text(chunk, default_protocol=default_protocol))
        except ProxyParseError as exc:
            raise ProxyParseError(f"第 {line_no} 行代理格式有误：{exc}") from exc
    if pending_label:
        raise ProxyParseError(f"代理文本末尾存在无法识别的行：{pending_label}")
    if not items:
        raise ProxyParseError("未识别到有效的代理行，请检查格式（支持 host:port:user:pass、URI 或 curl 命令）")
    return items

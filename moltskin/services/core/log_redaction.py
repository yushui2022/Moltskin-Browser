"""Sensitive-data redaction for activity/audit logs exposed to AI agents and external callers.

Covers passwords, API keys / private keys / JWTs / bearer tokens, cookies, OTP / verification codes,
URL embedded credentials & sensitive query/path/fragment tokens, plus email/phone/card PII.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .agent_tools.common import redact_pii_text

_URL_RE = re.compile(
    r"(?:https?|wss?|socks5h?|socks4a?|ssh|ftp)://[^\s\"'<>)\]}\u3002\uff0c\uff1b\uff1a\uff08\uff09\u3010\u3011]+",
    re.IGNORECASE,
)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")

_KNOWN_KEY_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}"
    r"|msk_[A-Za-z0-9_-]{12,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}"
    r"|glpat-[A-Za-z0-9_-]{16,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|(?:rk|pk|sk)_(?:live|test)_[A-Za-z0-9]{12,}"
    r"|hf_[A-Za-z0-9]{16,}"
    r"|gsk_[A-Za-z0-9]{16,}"
    r"|pplx-[A-Za-z0-9]{16,}"
    r"|npm_[A-Za-z0-9]{16,}"
    r")\b"
)

_AUTH_HEADER_RE = re.compile(
    r"\b(Authorization\s*:\s*)(?:(Bearer|Basic|Token|ApiKey)\s+)?([^\s\"'`,;]{8,})",
    re.IGNORECASE,
)

_BEARER_BASIC_RE = re.compile(
    r"\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{12,})\b",
    re.IGNORECASE,
)

_X_API_KEY_HEADER_RE = re.compile(
    r"\b((?:X-API-Key|Api-Key|X-Auth-Token|X-Access-Token|X-CSRF-Token)\s*:\s*)([^\s\"'`,;]{6,})",
    re.IGNORECASE,
)

_CURL_CRED_RE = re.compile(
    r"((?:^|\s)(?:-[uU]|--user|--proxy-user)\s+)(['\"]?)([^'\"\s]+:[^'\"\s]+)\2"
)

_COOKIE_HEADER_RE = re.compile(
    r"\b((?:Set-)?Cookie\s*:\s*)([^\r\n]+)",
    re.IGNORECASE,
)

_NAMED_COOKIE_KV_RE = re.compile(
    r"\b(sessionid|JSESSIONID|PHPSESSID|connect\.sid|auth_token|ct0|csrftoken|__Secure-[A-Za-z0-9_.-]+|__Host-[A-Za-z0-9_.-]+)"
    r"(=)([^\s;,'\"&)}\]]+)",
    re.IGNORECASE,
)

_KV_PASSWORD_RE = re.compile(
    r"((?:\b(?:password|passwd|pwd|passphrase|ssh_passphrase|account_password|proxy_password|client_secret|app_password)\b|密码|口令)"
    r"['\"]?\s*(?:[:=：]|为|是)\s*['\"]?)([^\s,'\"&;)}\]]+)(['\"]?)",
    re.IGNORECASE,
)

_KV_SECRET_TOKEN_RE = re.compile(
    r"\b(api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|auth[_-]?token|csrf[_-]?token|session[_-]?token|webhook[_-]?token|token|secret)"
    r"(['\"]?\s*[:=]\s*['\"]?)([A-Za-z0-9._~+/=-]{6,})(['\"]?)",
    re.IGNORECASE,
)

_OTP_ZH_RE = re.compile(
    r"(验证码|校验码|动态码|安全码|登录码|确认码|短信码|邮箱码)"
    r"(\s*(?:为|是|:|：|=)?\s*['\"【\[]?)([A-Za-z0-9]{4,8})(['\"】\]]?)"
)

_OTP_EN_RE = re.compile(
    r"\b((?:verification|verify|security|login|auth|confirmation|one[- ]time|otp|totp|2fa|mfa)(?:\s+(?:code|pin))?)"
    r"(\s*(?:is|:|=)\s*['\"]?)(\d{4,8}|(?=[A-Za-z0-9]{4,8}\b)(?=.*\d)[A-Za-z0-9]{4,8})(['\"]?)",
    re.IGNORECASE,
)

_OTP_KV_RE = re.compile(
    r"\b(otp|totp|otp_code|verify_code|verification_code|sms_code|email_code|auth_code|mfa_code|2fa_code|pin_code)"
    r"(['\"]?\s*[:=]\s*['\"]?)([A-Za-z0-9]{4,8})(['\"]?)",
    re.IGNORECASE,
)

_WEBHOOK_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(/open-apis/bot/v\d+/hook/)([^/?#]+)", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(/services/T[A-Z0-9]+/B[A-Z0-9]+/)([^/?#]+)", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(/api/webhooks/\d+/)([^/?#]+)", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(/bot)(\d+:[A-Za-z0-9_-]{12,})", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
)

_SENSITIVE_URL_PARAMS = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "csrf_token",
    "session_token",
    "webhook_token",
    "private_token",
    "pat",
    "auth",
    "authorization",
    "key",
    "api_key",
    "apikey",
    "appkey",
    "app_key",
    "secret",
    "secret_key",
    "client_secret",
    "sig",
    "signature",
    "sign",
    "password",
    "passwd",
    "pwd",
    "pass",
    "passphrase",
    "code",
    "otp",
    "totp",
    "verify_code",
    "verification_code",
    "ticket",
    "session",
    "sessionid",
    "sid",
    "jwt",
    "cookie",
    "credential",
    "credentials",
    "account",
    "acct",
    "user",
    "username",
    "uname",
    "email",
    "mail",
    "phone",
    "mobile",
    "tel",
    "login",
    "login_hint",
    "uid",
    "userid",
    "user_id",
    "x-amz-signature",
    "x-amz-security-token",
    "x-amz-credential",
    "x-goog-signature",
    "x-goog-credential",
})

_PASSWORD_DICT_KEYS = frozenset({
    "password",
    "passwd",
    "pwd",
    "pass",
    "passphrase",
    "ssh_passphrase",
    "account_password",
    "proxy_password",
    "app_password",
    "client_secret",
    "signing_secret",
    "secret",
    "密码",
    "口令",
})

_KEY_TOKEN_DICT_KEYS = frozenset({
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "ssh_private_key",
    "encryption_key",
    "auth_key",
    "signing_key",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "csrf_token",
    "session_token",
    "webhook_token",
    "bearer",
    "authorization",
    "x-api-key",
    "x_api_key",
    "token_hash",
    "email_oauth_enc",
})

_COOKIE_DICT_KEYS = frozenset({
    "cookie",
    "cookies",
    "set-cookie",
    "set_cookie",
    "cookie_header",
    "session_cookie",
    "storage_state",
})

_OTP_DICT_KEYS = frozenset({
    "otp",
    "totp",
    "totp_secret",
    "otp_code",
    "verification_code",
    "verify_code",
    "sms_code",
    "email_code",
    "auth_code",
    "captcha_code",
    "mfa_code",
    "2fa_code",
    "pin_code",
    "验证码",
})

_ACCOUNT_DICT_KEYS = frozenset({
    "sms_phone",
    "phone",
    "mobile",
    "account_email",
})


def _is_sensitive_url_param(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    if low in _SENSITIVE_URL_PARAMS:
        return True
    return any(
        low.endswith(suffix)
        for suffix in ("_token", "_secret", "_key", "_password", "_passwd", "_pwd", "_sig", "_signature", "_otp")
    )


def _redact_query_string(raw_qs: str) -> str:
    if not raw_qs:
        return raw_qs
    pairs = parse_qsl(raw_qs, keep_blank_values=True)
    if not pairs:
        return redact_log_text(raw_qs)
    redacted_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        if _is_sensitive_url_param(k):
            redacted_pairs.append((k, "[REDACTED]" if v else ""))
        else:
            redacted_pairs.append((k, _redact_non_url_text(v)))
    return urlencode(redacted_pairs, safe="[]")


def redact_url(raw_url: str) -> str:
    """Redact credentials, account identifiers, and tokens inside a URL while keeping host/path readable."""
    if not raw_url:
        return raw_url
    trail = ""
    core = raw_url
    while core and core[-1] in ".,;:!?":
        trail = core[-1] + trail
        core = core[:-1]
    try:
        parts = urlsplit(core)
    except ValueError:
        return _redact_non_url_text(raw_url)
    if not parts.scheme or not parts.netloc:
        return _redact_non_url_text(raw_url)

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if ":" in userinfo:
            netloc = f"[REDACTED_USER]:[REDACTED_PASSWORD]@{hostport}"
        else:
            netloc = f"[REDACTED_USER]@{hostport}"

    path = parts.path
    for pat, repl in _WEBHOOK_PATH_PATTERNS:
        path = pat.sub(repl, path)
    if path:
        path = _JWT_RE.sub("[REDACTED_JWT]", path)
        path = _KNOWN_KEY_RE.sub("[REDACTED_KEY]", path)
        if "@" in path:
            path = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", path)

    query = _redact_query_string(parts.query) if parts.query else ""
    fragment = parts.fragment
    if fragment:
        if "=" in fragment:
            fragment = _redact_query_string(fragment)
        else:
            fragment = _redact_non_url_text(fragment)

    rebuilt = urlunsplit((parts.scheme, netloc, path, query, fragment))
    return rebuilt + trail


def _redact_non_url_text(text: str) -> str:
    if not text:
        return text
    out = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _KNOWN_KEY_RE.sub("[REDACTED_KEY]", out)
    out = _AUTH_HEADER_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2) + ' ' if m.group(2) else ''}[REDACTED_TOKEN]",
        out,
    )
    out = _BEARER_BASIC_RE.sub(lambda m: f"{m.group(1)} [REDACTED_TOKEN]", out)
    out = _X_API_KEY_HEADER_RE.sub(r"\1[REDACTED_KEY]", out)
    out = _CURL_CRED_RE.sub(r"\1\2[REDACTED_USER]:[REDACTED_PASSWORD]\2", out)
    out = _COOKIE_HEADER_RE.sub(r"\1[REDACTED_COOKIE]", out)
    out = _NAMED_COOKIE_KV_RE.sub(r"\1\2[REDACTED_COOKIE]", out)
    out = _KV_PASSWORD_RE.sub(r"\1[REDACTED_PASSWORD]\3", out)
    out = _KV_SECRET_TOKEN_RE.sub(r"\1\2[REDACTED_TOKEN]\4", out)
    out = _OTP_ZH_RE.sub(r"\1\2[REDACTED_OTP]\4", out)
    out = _OTP_EN_RE.sub(r"\1\2[REDACTED_OTP]\4", out)
    out = _OTP_KV_RE.sub(r"\1\2[REDACTED_OTP]\4", out)
    out = redact_pii_text(out)
    return out


def redact_log_text(text: str) -> str:
    """Redact all sensitive patterns in a log string (URLs first, then secrets/cookies/OTPs/PII)."""
    if not text:
        return text
    # Mask URLs first with placeholders so URL query/host formatting isn't mangled before netloc parsing.
    saved_urls: list[str] = []

    def _stash_url(m: re.Match[str]) -> str:
        idx = len(saved_urls)
        saved_urls.append(redact_url(m.group(0)))
        return f"__MOLTSKIN_REDACTED_URL_{idx}__"

    staged = _URL_RE.sub(_stash_url, text)
    redacted = _redact_non_url_text(staged)
    for idx, clean_url in enumerate(saved_urls):
        redacted = redacted.replace(f"__MOLTSKIN_REDACTED_URL_{idx}__", clean_url)
    return redacted


def redact_log_value(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively redact structured log payloads (dicts, lists, strings) safely."""
    if _depth > 12:
        return "[TRUNCATED]"
    if isinstance(obj, str):
        return redact_log_text(obj)
    if isinstance(obj, list):
        return [redact_log_value(item, _depth=_depth + 1) for item in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            low = key_str.strip().lower()
            if low in _PASSWORD_DICT_KEYS:
                out[key_str] = "[REDACTED_PASSWORD]" if (isinstance(v, str) and v) else (
                    "[REDACTED_PASSWORD]" if isinstance(v, (dict, list)) and v else v
                )
            elif low in _KEY_TOKEN_DICT_KEYS:
                out[key_str] = "[REDACTED_KEY]" if (isinstance(v, str) and v) else (
                    "[REDACTED_KEY]" if isinstance(v, (dict, list)) and v else v
                )
            elif low in _COOKIE_DICT_KEYS:
                # Preserve harmless numeric counts like `{"cookies": 12}`; mask actual cookie strings/objects.
                if isinstance(v, bool) or isinstance(v, (int, float)) or v is None:
                    out[key_str] = v
                elif isinstance(v, list):
                    out[key_str] = f"[REDACTED_COOKIES:{len(v)}]" if v else []
                else:
                    out[key_str] = "[REDACTED_COOKIE]" if v else v
            elif low in _OTP_DICT_KEYS:
                if isinstance(v, bool) or v is None:
                    out[key_str] = v
                elif isinstance(v, (str, int, float)) and str(v).strip():
                    out[key_str] = "[REDACTED_OTP]"
                else:
                    out[key_str] = v
            elif low in _ACCOUNT_DICT_KEYS and isinstance(v, str) and v.strip():
                out[key_str] = "[REDACTED_ACCOUNT]"
            elif low == "webhook_url" and isinstance(v, str) and v.strip():
                out[key_str] = redact_url(v)
            else:
                out[key_str] = redact_log_value(v, _depth=_depth + 1)
        return out
    return obj


def redact_log_detail(raw_detail: Any, *, parse_json: bool = True, max_chars: int = 4000) -> Any:
    """Redact a raw `logs.detail` column value (JSON string or plain text)."""
    if raw_detail is None:
        return {} if parse_json else ""
    parsed: Any = raw_detail
    was_json_str = False
    if isinstance(raw_detail, str):
        text = raw_detail.strip()
        if not text:
            return {} if parse_json else ""
        try:
            parsed = json.loads(text)
            was_json_str = True
        except json.JSONDecodeError:
            parsed = text
    redacted = redact_log_value(parsed)
    if not parse_json:
        if was_json_str or not isinstance(redacted, str):
            serialized = json.dumps(redacted, ensure_ascii=False)
        else:
            serialized = redacted
        return serialized[:max_chars] if max_chars and len(serialized) > max_chars else serialized
    if max_chars:
        serialized = json.dumps(redacted, ensure_ascii=False) if not isinstance(redacted, str) else redacted
        if len(serialized) > max_chars:
            return serialized[:max_chars] + "…[truncated]"
    return redacted


def redact_log_row(row: dict[str, Any], *, parse_detail: bool = False, max_detail_chars: int = 4000) -> dict[str, Any]:
    """Return a copy of a `logs` DB row with all sensitive values redacted."""
    out = dict(row)
    if out.get("actor"):
        out["actor"] = redact_log_text(str(out["actor"]))
    if out.get("target_id"):
        out["target_id"] = redact_log_text(str(out["target_id"]))
    if "target_name" in out and out["target_name"]:
        out["target_name"] = redact_log_text(str(out["target_name"]))
    out["detail"] = redact_log_detail(out.get("detail"), parse_json=parse_detail, max_chars=max_detail_chars)
    return out


__all__ = [
    "redact_log_detail",
    "redact_log_row",
    "redact_log_text",
    "redact_log_value",
    "redact_url",
]

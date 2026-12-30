"""Python SDK for the Moltskin local API."""

from __future__ import annotations

from contextlib import ExitStack
import hmac
import os
from pathlib import Path
import secrets
import sys
from typing import Any

import httpx

from moltskin._client import (
    MoltskinError,
    _AutomationMixin,
    _InfraMixin,
    _PagesMixin,
    _ProfilesMixin,
    _SocialAIMixin,
)

ROOT = Path(__file__).resolve().parents[1]


def _candidate_data_dirs() -> list[Path]:
    explicit = os.environ.get("MOLTSKIN_DATA_DIR")
    if explicit:
        return [Path(explicit).expanduser()]
    dirs = [ROOT / "data"]
    try:
        from platformdirs import user_data_dir

        os_dir = Path(user_data_dir("Moltskin", appauthor=False))
        if os_dir not in dirs:
            dirs.append(os_dir)
    except Exception:  # noqa: BLE001
        pass
    if sys.platform == "darwin":
        mac_dir = Path.home() / "Library" / "Application Support" / "Moltskin"
        if mac_dir not in dirs:
            dirs.append(mac_dir)
    return dirs


def _probe_live_service(probe_client: httpx.Client, base_url: str, token: str) -> bool:
    if token.startswith("msk_"):
        probe_client.cookies.clear()
        res = probe_client.get(
            f"{base_url}/api/v1/engine",
            headers={"Authorization": f"Bearer {token}"},
        )
        return res.status_code == 200
    challenge = secrets.token_hex(16)
    # Candidates can point to different installations on the same host.
    probe_client.cookies.clear()
    res = probe_client.get(
        f"{base_url}/api/v1/health",
        params={"panel_challenge": challenge},
    )
    if res.status_code != 200:
        return False
    proof = res.json().get("panel_proof")
    expected = hmac.digest(
        token.encode("utf-8"),
        b"moltskin-panel-v1\0" + challenge.encode("utf-8"),
        "sha256",
    ).hex()
    return isinstance(proof, str) and hmac.compare_digest(proof, expected)


def _resolve_default_connection(
    base_url: str | None = None,
    token: str | None = None,
) -> tuple[str, str]:
    explicit_api = (base_url or os.environ.get("MOLTSKIN_API", "")).strip().rstrip("/")
    explicit_token = (token or os.environ.get("MOLTSKIN_TOKEN", "")).strip()
    if explicit_api and explicit_token:
        return explicit_api, explicit_token

    candidates: list[tuple[str, str]] = []
    for data_dir in _candidate_data_dirs():
        token_file = data_dir / "api.token"
        if not token_file.is_file():
            continue
        tok = explicit_token or token_file.read_text(encoding="utf-8").strip()
        if not tok:
            continue
        if explicit_api:
            url = explicit_api
        else:
            port = "8765"
            port_file = data_dir / "manager-port"
            if port_file.is_file():
                raw_port = port_file.read_text(encoding="utf-8").strip()
                if raw_port.isdigit():
                    port = raw_port
            url = f"http://127.0.0.1:{port}"
        candidates.append((url, tok))
        if not explicit_api and url != "http://127.0.0.1:8765":
            candidates.append(("http://127.0.0.1:8765", tok))

    if explicit_token and not candidates:
        return (explicit_api or "http://127.0.0.1:8765"), explicit_token

    if not candidates:
        token_file = _candidate_data_dirs()[0] / "api.token"
        raise MoltskinError("TOKEN_NOT_FOUND", f"API token not found at {token_file}")

    if len(candidates) == 1:
        return candidates[0]

    with ExitStack() as stack:
        probe_client = None
        for url, tok in candidates:
            try:
                if probe_client is None:
                    probe_client = stack.enter_context(httpx.Client(trust_env=False, timeout=0.8))
                if _probe_live_service(probe_client, url, tok):
                    return url, tok
            except Exception:  # noqa: BLE001
                continue
    return candidates[0]


def detect_caller_agent(explicit: str | None = None) -> str:
    """Auto-detect which external AI agent is driving Moltskin."""
    raw = (explicit or os.environ.get("MOLTSKIN_AGENT") or os.environ.get("MOLTSKIN_AGENT_CLIENT") or "").strip().lower()
    if raw:
        return raw
    if os.environ.get("ANTIGRAVITY_AGENT"):
        return "antigravity"
    if os.environ.get("GEMINI_CLI"):
        return "gemini"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("CODEX_CI") or os.environ.get("CODEX_SANDBOX") or os.environ.get("OPENAI_CODEX"):
        return "codex"
    if os.environ.get("DSH_SESSION_ID") or os.environ.get("DSH_AGENT") or os.environ.get("DEEPSEEK_HARNESS"):
        return "dsh"
    if os.environ.get("OMP_SESSION_ID") or os.environ.get("OMP_AGENT"):
        return "omp"
    if os.environ.get("PI_SESSION_ID") or os.environ.get("PI_AGENT") or os.environ.get("PI_CODING_AGENT"):
        return "pi"
    if os.environ.get("OPENCODE") or os.environ.get("OPENCODE_SESSION_ID"):
        return "opencode"
    if os.environ.get("AMP_THREAD_ID") or os.environ.get("AMP_CLI"):
        return "amp"
    if os.environ.get("GITHUB_COPILOT_CLI") or os.environ.get("COPILOT_CLI"):
        return "copilot"
    if os.environ.get("CURSOR_AGENT") or os.environ.get("CURSOR_TRACE_ID"):
        return "cursor"
    if os.environ.get("WINDSURF_AGENT") or os.environ.get("CODEIUM_AGENT"):
        return "windsurf"
    if os.environ.get("CLINE_TASK_ID") or os.environ.get("CLINE_ACTIVE"):
        return "cline"
    if os.environ.get("ROO_CODE") or os.environ.get("ROO_TASK_ID"):
        return "roo"
    if os.environ.get("KILO_CODE") or os.environ.get("KILO_SESSION_ID"):
        return "kilo"
    if os.environ.get("KIRO_AGENT") or os.environ.get("KIRO_CLI"):
        return "kiro"
    if os.environ.get("FACTORY_DROID") or os.environ.get("DROID_SESSION_ID"):
        return "droid"
    if os.environ.get("KIMI_CLI") or os.environ.get("KIMI_CODE"):
        return "kimi"
    if os.environ.get("GOOSE_SESSION_ID") or os.environ.get("GOOSE_CLI"):
        return "goose"
    if os.environ.get("OPENCLAW_AGENT") or os.environ.get("OPENCLAW_SESSION"):
        return "openclaw"
    if os.environ.get("WORKBUDDY_SESSION_ID") or os.environ.get("WORKBUDDY_AGENT") or os.environ.get("WORKBUDDY_HOME"):
        return "workbuddy"
    if os.environ.get("CODEBUDDY_SESSION_ID") or os.environ.get("CODEBUDDY_CLI") or os.environ.get("CODEBUDDY_AGENT"):
        return "codebuddy"
    if os.environ.get("GROK_BUILD") or os.environ.get("GROK_SESSION_ID") or os.environ.get("GROK_AGENT"):
        return "grok"
    if os.environ.get("HERMES_SESSION_ID") or os.environ.get("HERMES_AGENT"):
        return "hermes"
    if os.environ.get("MINIMAX_CODE") or os.environ.get("MCODE_SESSION_ID") or os.environ.get("MINIMAX_AGENT"):
        return "minimax"
    if os.environ.get("ZCODE_SESSION_ID") or os.environ.get("ZCODE_AGENT") or os.environ.get("ZCODE_CLI"):
        return "zcode"
    if os.environ.get("QODER_CLI") or os.environ.get("QODER_SESSION_ID") or os.environ.get("QODER_AGENT"):
        return "qoder"
    return ""


class MoltskinClient(
    _ProfilesMixin,
    _InfraMixin,
    _PagesMixin,
    _AutomationMixin,
    _SocialAIMixin,
):
    """Synchronous client for a running Moltskin service."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 180.0,
        agent_source: str | None = None,
    ):
        resolved_url, resolved_token = _resolve_default_connection(base_url, token)
        self.base_url = resolved_url
        self._is_scoped_token = str(resolved_token or "").startswith("msk_")
        headers = {"Authorization": f"Bearer {resolved_token}"}
        caller = detect_caller_agent(agent_source)
        if caller:
            headers["X-Moltskin-Agent"] = caller
        endpoint = httpx.URL(self.base_url)
        local_http = endpoint.scheme == "http" and endpoint.host in {"127.0.0.1", "::1", "localhost"}
        self._client = httpx.Client(
            base_url=f"{self.base_url}/api/v1",
            headers=headers,
            timeout=timeout,
            trust_env=not local_http,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "MoltskinClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    @staticmethod
    def _check_api_response(response: httpx.Response) -> None:
        if response.status_code >= 400:
            try:
                error = response.json().get("error") or {}
            except Exception:  # noqa: BLE001
                error = {}
            raise MoltskinError(
                error.get("code", "HTTP_ERROR"),
                error.get("message", response.text),
                response.status_code,
            )

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._client.request(method, path, **kwargs)
        self._check_api_response(response)
        body = response.json()
        return body.get("data", body)


__all__ = [
    "MoltskinClient",
    "MoltskinError",
    "ROOT",
    "_candidate_data_dirs",
    "_probe_live_service",
    "_resolve_default_connection",
    "detect_caller_agent",
]

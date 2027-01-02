"""MCP tools for proxies, cookies, extensions, schedules, groups, tags, and engine metadata."""

from __future__ import annotations

from typing import Any, Literal

from .transport import (
    _DESTRUCTIVE,
    _RO,
    _WRITE_LOCAL,
    ToolError,
    _mcp_facade_attr,
    _request,
    _resolve_profile_id,
    mcp,
)


# Smart proxy parsing, host direct IP, & proxy pool
# ---------------------------------------------------------------------------


@mcp.tool()
def parse_proxy_text(text: str) -> dict[str, Any]:
    """Parse raw proxy text (`curl -U "user:pass" -x "host:port" ...`, `socks5h://...`, `host:port:user:pass`, KV blocks)."""
    return _mcp_facade_attr("_request", _request)("POST", "/proxies/parse", json={"text": text})


@mcp.tool()
def test_proxy(
    proxy_text: str = "",
    protocol: str = "http",
    host: str = "",
    port: int = 0,
    username: str = "",
    password: str = "",
    channel: str = "ipinfo",
) -> dict[str, Any]:
    """Test a proxy's connectivity, exit IP, country, timezone, and latency without saving it.

    channel: ipinfo, google, decodo, ipapi, or ipify.
    """
    payload: dict[str, Any] = {"channel": channel}
    if proxy_text and proxy_text.strip():
        payload["text"] = proxy_text
    else:
        payload.update(
            {
                "protocol": protocol,
                "host": host,
                "port": port,
                "username": username or None,
                "password": password or None,
            }
        )
    return _mcp_facade_attr("_request", _request)("POST", "/proxies/test", json=payload)


@mcp.tool()
def get_direct_ip(refresh: bool = False, channel: str = "ipinfo") -> dict[str, Any]:
    """Detect the host machine's direct (non-proxied) public exit IP, country, and timezone."""
    return _mcp_facade_attr("_request", _request)("GET", "/network/direct-ip", params={"refresh": refresh, "channel": channel})


@mcp.tool()
def assign_profile_proxy(
    profile_id: str,
    mode: str = "custom",
    proxy_text: str = "",
    proxy_id: str = "",
    protocol: str = "http",
    host: str = "",
    port: int = 0,
    username: str = "",
    password: str = "",
    name: str = "",
    channel: str = "ipinfo",
    auto_check: bool = True,
) -> dict[str, Any]:
    """Bind or switch a stopped profile's proxy (`mode`: `direct`, `pool`, or `custom`).

    - `mode="direct"`: Follow host machine IP (unbind proxy).
    - `mode="pool"`: Bind an existing proxy by `proxy_id`.
    - `mode="custom"`: Pass raw `proxy_text` (e.g. `美国\\ncurl -U "user:pass" -x "host:port" ...`)
      or explicit `protocol`/`host`/`port`/`username`/`password` to upsert and bind in one step.
    """
    payload: dict[str, Any] = {
        "mode": mode,
        "channel": channel,
        "auto_check": auto_check,
    }
    if mode == "pool":
        payload["proxy_id"] = proxy_id or None
    elif mode == "custom":
        if proxy_text and proxy_text.strip():
            payload["text"] = proxy_text
            if name:
                payload["name"] = name
        else:
            payload.update(
                {
                    "name": name or None,
                    "protocol": protocol,
                    "host": host,
                    "port": port,
                    "username": username or None,
                    "password": password or None,
                }
            )
    return _mcp_facade_attr("_request", _request)("PUT", f"/profiles/{profile_id}/proxy", json=payload)


@mcp.tool()
def align_profile_proxy(profile_id: str) -> dict[str, Any]:
    """Probe a profile's bound proxy and align its `browser_timezone` and `browser_language` to the exit IP."""
    return _mcp_facade_attr("_request", _request)("POST", f"/profiles/{profile_id}/align-proxy")


@mcp.tool()
def list_proxies() -> list[dict[str, Any]]:
    """List configured proxies in the proxy pool and their last check result."""
    return _mcp_facade_attr("_request", _request)("GET", "/proxies")


@mcp.tool()
def create_proxy(
    name: str,
    host: str,
    port: int,
    protocol: str = "http",
    username: str | None = None,
    password: str | None = None,
) -> dict[str, Any]:
    """Add a proxy (http, https or socks5) to the proxy pool."""
    return _mcp_facade_attr("_request", _request)(
        "POST",
        "/proxies",
        json={
            "name": name,
            "protocol": protocol,
            "host": host,
            "port": port,
            "username": username,
            "password": password,
        },
    )


@mcp.tool()
def check_proxy(proxy_id: str, channel: str = "ipinfo") -> dict[str, Any]:
    """Check a saved proxy's exit IP, country, timezone and latency."""
    return _mcp_facade_attr("_request", _request)("POST", f"/proxies/{proxy_id}/check", params={"channel": channel})


# ---------------------------------------------------------------------------
# Cookies, extensions, groups, schedules & system telemetry
# ---------------------------------------------------------------------------


@mcp.tool(annotations=_RO)
def get_cookies(profile_id: str = "", domain: str = "") -> dict[str, Any]:
    """Read a profile's cookies (live via CDP when running, or from disk when stopped; defaults to Default Main Browser)."""
    pid = _mcp_facade_attr("_resolve_profile_id", _resolve_profile_id)(profile_id, auto_launch=False)
    return _mcp_facade_attr("_request", _request)("GET", f"/profiles/{pid}/cookies", params={"domain": domain})


@mcp.tool(annotations=_WRITE_LOCAL)
def set_cookies(profile_id: str = "", cookies_json: str = "", mode: str = "merge") -> dict[str, Any]:
    """Import cookies into a stopped profile from JSON, Playwright storage_state, Hubstudio, or Netscape text."""
    import json as _json

    pid = _mcp_facade_attr("_resolve_profile_id", _resolve_profile_id)(profile_id, auto_launch=False)
    if not cookies_json:
        raise ToolError("[MISSING_COOKIES] cookies_json cannot be empty.")
    try:
        cookies = _json.loads(cookies_json)
        payload: dict[str, Any] = {"cookies": cookies, "mode": mode}
    except _json.JSONDecodeError:
        payload = {"text": cookies_json, "mode": mode}
    return _mcp_facade_attr("_request", _request)("PUT", f"/profiles/{pid}/cookies", json=payload)


@mcp.tool()
def copy_cookies(target_profile_id: str, source_profile_id: str) -> dict[str, Any]:
    """Copy cookies from one profile to another (merge)."""
    return _mcp_facade_attr("_request", _request)("POST", f"/profiles/{target_profile_id}/cookies/copy-from/{source_profile_id}")


@mcp.tool()
def list_extensions() -> list[dict[str, Any]]:
    """List uploaded browser extensions (.crx / .zip)."""
    return _mcp_facade_attr("_request", _request)("GET", "/extensions")


@mcp.tool()
def set_profile_extensions(profile_id: str, extension_ids: list[str]) -> dict[str, Any]:
    """Choose which extensions a stopped profile loads on next launch."""
    return _mcp_facade_attr("_request", _request)("PUT", f"/profiles/{profile_id}/extensions", json={"ids": extension_ids})


@mcp.tool()
def list_schedules() -> list[dict[str, Any]]:
    """List scheduled tasks with `id`, trigger, targets, `enabled`, `next_run_at` and last result."""
    return _mcp_facade_attr("_request", _request)("GET", "/schedules")


def _schedule_mode(mode: str, run_at: str, run_times: list[str] | None) -> str:
    """`run_at` / `run_times` only work in their own mode, so supplying one selects it."""
    return mode or ("once" if run_at else "multi_time" if run_times else "")


def _schedule_task_config(
    run_at: str,
    run_times: list[str] | None,
    agent_prompt: str,
    post_action: str,
    retry_max_attempts: int | None = None,
    retry_delay_minutes: int | None = None,
    steps: list[dict[str, Any]] | None = None,
    ai_fallback: bool | None = None,
) -> dict[str, Any]:
    supplied: dict[str, Any] = {
        "run_at": run_at,
        "run_times": run_times,
        "agent_prompt": agent_prompt,
        "post_action": post_action,
    }
    cfg = {k: v for k, v in supplied.items() if v}
    if retry_max_attempts is not None:
        cfg["retry_max_attempts"] = int(retry_max_attempts)
    if retry_delay_minutes is not None:
        cfg["retry_delay_minutes"] = int(retry_delay_minutes)
    if steps is not None:
        cfg["steps"] = steps
    if ai_fallback is not None:
        cfg["ai_fallback"] = bool(ai_fallback)
    return cfg


@mcp.tool()
def create_schedule(
    name: str,
    action: str = "launch",
    time_of_day: str = "09:00",
    weekdays: list[int] | None = None,
    target_type: str = "all",
    target_ids: list[str] | None = None,
    mode: Literal["", "daily", "multi_time", "interval", "once", "manual"] = "",
    run_at: str = "",
    run_times: list[str] | None = None,
    interval_minutes: int = 60,
    agent_prompt: str = "",
    post_action: Literal["", "hibernate", "keep", "stop"] = "",
    retry_max_attempts: int | None = None,
    retry_delay_minutes: int | None = None,
    steps: list[dict[str, Any]] | None = None,
    ai_fallback: bool | None = None,
) -> dict[str, Any]:
    """Create a scheduled task or reusable lightweight RPA flow (`action='custom_flow'`).

    - `action`: launch|stop|hibernate|warmup|proxy_check|ai_agent|custom_flow (`ai_agent` needs `agent_prompt`;
      `custom_flow` needs `steps`; both require an admin token).
    - `mode`: `daily` (`time_of_day`), `multi_time` (`run_times`, e.g. `["09:00", "21:00"]`), `interval`
      (`interval_minutes`), `once` (`run_at`, future local time `YYYY-MM-DDTHH:MM`), or `manual` (on-demand RPA template).
    - `steps`: ordered RPA steps for `action='custom_flow'`, each `{type: 'navigate'|'click'|'fill'|'press'|'wait'|'scroll'|'extract', url?, selector?, text?, value?, key?, seconds?, delta_y?, optional?, label?}`.
    - `ai_fallback`: when True on `custom_flow`, runs 0-token deterministic steps first and invokes Side Agent only if a step fails.
    - `retry_max_attempts`: optional automatic retry count on failure (0-10; 0 disables retries).
    - `retry_delay_minutes`: optional retry interval in minutes (1-1440; default 5).
    - `target_type`: all|group|ids. External agents must use `ids`.
    """
    return _mcp_facade_attr("_request", _request)(
        "POST",
        "/schedules",
        json={
            "name": name,
            "action": action,
            "time_of_day": time_of_day,
            "weekdays": weekdays or [1, 2, 3, 4, 5, 6, 7],
            "target_type": target_type,
            "target_ids": target_ids or [],
            "mode": _schedule_mode(mode, run_at, run_times) or "daily",
            "interval_minutes": interval_minutes,
            "task_config": _schedule_task_config(
                run_at,
                run_times,
                agent_prompt,
                post_action,
                retry_max_attempts=retry_max_attempts,
                retry_delay_minutes=retry_delay_minutes,
                steps=steps,
                ai_fallback=ai_fallback,
            ),
        },
    )


@mcp.tool()
def update_schedule(
    schedule_id: str,
    enabled: bool | None = None,
    name: str = "",
    mode: Literal["", "daily", "multi_time", "interval", "once", "manual"] = "",
    run_at: str = "",
    time_of_day: str = "",
    run_times: list[str] | None = None,
    weekdays: list[int] | None = None,
    interval_minutes: int | None = None,
    target_ids: list[str] | None = None,
    agent_prompt: str = "",
    post_action: Literal["", "hibernate", "keep", "stop"] = "",
    retry_max_attempts: int | None = None,
    retry_delay_minutes: int | None = None,
    steps: list[dict[str, Any]] | None = None,
    ai_fallback: bool | None = None,
) -> dict[str, Any]:
    """Edit, pause (`enabled=False`) or resume (`enabled=True`) a scheduled task or RPA flow; omitted fields stay unchanged.

    To run a finished `once` task again, pass a new `run_at` together with `enabled=True`.
    Pass `steps` / `ai_fallback` to update a `custom_flow` RPA task; pass `retry_max_attempts` (0-10) and `retry_delay_minutes` (1-1440) for automatic failure retries.
    """
    fields: dict[str, Any] = {
        "name": name,
        "mode": _schedule_mode(mode, run_at, run_times),
        "time_of_day": time_of_day,
        "weekdays": weekdays,
        "interval_minutes": interval_minutes,
        "task_config": _schedule_task_config(
            run_at,
            run_times,
            agent_prompt,
            post_action,
            retry_max_attempts=retry_max_attempts,
            retry_delay_minutes=retry_delay_minutes,
            steps=steps,
            ai_fallback=ai_fallback,
        ),
    }
    payload = {k: v for k, v in fields.items() if v}
    if target_ids:
        payload.update(target_type="ids", target_ids=target_ids)
    if enabled is not None:
        payload["enabled"] = enabled
    return _mcp_facade_attr("_request", _request)("PATCH", f"/schedules/{schedule_id}", json=payload)


@mcp.tool(annotations=_RO)
def list_activity_logs(
    limit: int = 30,
    page: int = 1,
    action: str = "",
    target_id: str = "",
    keyword: str = "",
    only_errors: bool = False,
) -> list[dict[str, Any]]:
    """Read activity/audit logs with automatic redaction of passwords, keys, cookies, OTP codes, and URL credentials/tokens."""
    params: dict[str, Any] = {
        "page": max(1, int(page)),
        "page_size": max(1, min(int(limit), 100)),
        "redact": True,
    }
    if action.strip():
        params["action"] = action.strip()
    if target_id.strip():
        params["target_id"] = target_id.strip()
    if keyword.strip():
        params["q"] = keyword.strip()
    if only_errors:
        params["only_errors"] = True
    return _mcp_facade_attr("_request", _request)("GET", "/logs", params=params)


@mcp.tool(annotations=_DESTRUCTIVE)
def delete_schedule(schedule_id: str) -> dict[str, Any]:
    """Permanently delete a scheduled task. Use `update_schedule(enabled=False)` to pause it instead."""
    return _mcp_facade_attr("_request", _request)("DELETE", f"/schedules/{schedule_id}")


@mcp.tool()
def run_schedule(schedule_id: str, profile_ids: list[str] | None = None) -> dict[str, Any]:
    """Run a scheduled task or saved RPA flow immediately (optionally overriding target windows via `profile_ids`)."""
    req = _mcp_facade_attr("_request", _request)
    if profile_ids:
        return req("POST", f"/schedules/{schedule_id}/run", json={"profile_ids": list(profile_ids)})
    return req("POST", f"/schedules/{schedule_id}/run")


@mcp.tool()
def dry_run_flow(
    profile_id: str = "",
    steps: list[dict[str, Any]] | None = None,
    schedule_id: str = "",
    ai_fallback: bool = False,
) -> dict[str, Any]:
    """Live-test a lightweight RPA flow on one browser window and return a per-step execution trace.

    Pass either `steps` directly or an existing `schedule_id` (`action='custom_flow'`).
    Omit `profile_id` to target the Default Main Browser. Requires an admin token.
    """
    req = _mcp_facade_attr("_request", _request)
    pid = _mcp_facade_attr("_resolve_profile_id", _resolve_profile_id)(profile_id, auto_launch=True)
    eff_steps = steps
    eff_ai_fallback = bool(ai_fallback)
    if not eff_steps and schedule_id:
        rows = req("GET", "/schedules")
        match = next((r for r in (rows or []) if isinstance(r, dict) and r.get("id") == schedule_id), None)
        if match is None:
            raise ToolError(f"[SCHEDULE_NOT_FOUND] Flow schedule '{schedule_id}' was not found.")
        tcfg = match.get("task_config") if isinstance(match.get("task_config"), dict) else {}
        eff_steps = tcfg.get("steps") if isinstance(tcfg.get("steps"), list) else None
        if not ai_fallback and "ai_fallback" in tcfg:
            eff_ai_fallback = bool(tcfg.get("ai_fallback"))
    if not isinstance(eff_steps, list) or not eff_steps:
        raise ToolError("[INVALID_FLOW_STEPS] Provide non-empty `steps` or a `custom_flow` `schedule_id`.")
    return req(
        "POST",
        "/schedules/flow/dry-run",
        json={"profile_id": pid, "steps": eff_steps, "ai_fallback": eff_ai_fallback},
    )


@mcp.tool()
def list_tags() -> list[dict[str, Any]]:
    """List every tag with the number of profiles using it."""
    return _mcp_facade_attr("_request", _request)("GET", "/tags")


@mcp.tool()
def stats() -> dict[str, Any]:
    """Counts for profiles, running sessions, today's launches and proxy health."""
    return _mcp_facade_attr("_request", _request)("GET", "/stats")


@mcp.tool()
def list_groups() -> list[dict[str, Any]]:
    """List profile groups."""
    return _mcp_facade_attr("_request", _request)("GET", "/groups")


@mcp.tool()
def create_group(name: str) -> dict[str, Any]:
    """Create a profile group."""
    return _mcp_facade_attr("_request", _request)("POST", "/groups", json={"name": name})


@mcp.tool()
def batch_profiles(
    action: str,
    ids: list[str],
    group_id: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Batch action: launch, stop, trash, delete, move or tag."""
    return _mcp_facade_attr("_request", _request)(
        "POST",
        "/profiles/batch",
        json={"action": action, "ids": ids, "group_id": group_id, "tags": tags},
    )


@mcp.tool()
def engine_info() -> dict[str, Any]:
    """Installed Moltskin Chromium builds and C++ kernel capabilities."""
    return _mcp_facade_attr("_request", _request)("GET", "/engine")


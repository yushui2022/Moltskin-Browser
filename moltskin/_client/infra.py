"""Cookies, extensions, backups, schedules, proxies, groups, and telemetry mixins for MoltskinClient."""

from __future__ import annotations

from typing import Any


class _InfraMixin:
    """Infrastructure APIs: cookies, extensions, backup/state sync, schedules, proxies, groups, logs."""

    # Cookies -----------------------------------------------------------------

    def get_cookies(self, profile_id: str, domain: str = "") -> list[dict[str, Any]]:
        data = self._request("GET", f"/profiles/{profile_id}/cookies", params={"domain": domain})
        return data["cookies"]

    def set_cookies(self, profile_id: str, cookies: Any, mode: str = "merge") -> dict[str, Any]:
        payload = {"text": cookies, "mode": mode} if isinstance(cookies, str) else {"cookies": cookies, "mode": mode}
        return self._request("PUT", f"/profiles/{profile_id}/cookies", json=payload)

    def export_cookies(self, profile_id: str, format: str = "json") -> str:
        response = self._client.get(f"/profiles/{profile_id}/cookies/export", params={"format": format})
        self._check_api_response(response)
        return response.text

    def copy_cookies(self, profile_id: str, source_id: str, mode: str = "merge") -> dict[str, Any]:
        return self._request(
            "POST", f"/profiles/{profile_id}/cookies/copy-from/{source_id}", params={"mode": mode}
        )

    def clear_cookies(self, profile_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/profiles/{profile_id}/cookies")

    # Extensions --------------------------------------------------------------

    def list_extensions(self) -> list[dict[str, Any]]:
        return self._request("GET", "/extensions")

    def upload_extension(self, filename: str, content: bytes) -> dict[str, Any]:
        import base64

        return self._request(
            "POST",
            "/extensions",
            json={"filename": filename, "content": base64.b64encode(content).decode()},
        )

    def delete_extension(self, ext_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/extensions/{ext_id}")

    def get_profile_extensions(self, profile_id: str) -> list[str]:
        return self._request("GET", f"/profiles/{profile_id}/extensions")["ids"]

    def set_profile_extensions(self, profile_id: str, ids: list[str]) -> list[str]:
        return self._request("PUT", f"/profiles/{profile_id}/extensions", json={"ids": ids})["ids"]

    # State sync / backup -----------------------------------------------------

    def state_size(self, profile_id: str) -> dict[str, Any]:
        return self._request("GET", f"/profiles/{profile_id}/state-size")

    def sync_state(
        self, profile_id: str, source_id: str, parts: str = "cookies,storage"
    ) -> dict[str, Any]:
        return self._request(
            "POST", f"/profiles/{profile_id}/sync-from/{source_id}", params={"parts": parts}
        )

    def download_backup(self, include_profiles: bool = False) -> bytes:
        response = self._client.get(
            "/backup", params={"include_profiles": "true" if include_profiles else "false"}
        )
        self._check_api_response(response)
        return response.content

    def restore_backup(self, archive: bytes) -> dict[str, Any]:
        response = self._client.post(
            "/backup/restore", files={"file": ("backup.zip", archive, "application/zip")}
        )
        self._check_api_response(response)
        return response.json()["data"]

    # Schedules & Lightweight RPA Flows ---------------------------------------

    def list_schedules(self) -> list[dict[str, Any]]:
        return self._request("GET", "/schedules")

    def create_schedule(
        self,
        name: str,
        action: str = "launch",
        time_of_day: str = "09:00",
        weekdays: list[int] | None = None,
        target_type: str = "all",
        target_ids: list[str] | None = None,
        *,
        mode: str = "daily",
        interval_minutes: int = 60,
        task_config: dict[str, Any] | None = None,
        permissions: dict[str, Any] | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name,
            "action": action,
            "mode": mode or "daily",
            "interval_minutes": interval_minutes,
            "time_of_day": time_of_day,
            "weekdays": weekdays or [1, 2, 3, 4, 5, 6, 7],
            "target_type": target_type,
            "target_ids": target_ids or [],
            "enabled": bool(enabled),
        }
        if task_config:
            payload["task_config"] = task_config
        if permissions is not None:
            payload["permissions"] = permissions
        return self._request("POST", "/schedules", json=payload)

    def update_schedule(self, schedule_id: str, **fields: Any) -> dict[str, Any]:
        return self._request("PATCH", f"/schedules/{schedule_id}", json=fields)

    def run_schedule(self, schedule_id: str, *, profile_ids: list[str] | None = None) -> dict[str, Any]:
        if profile_ids:
            return self._request("POST", f"/schedules/{schedule_id}/run", json={"profile_ids": list(profile_ids)})
        return self._request("POST", f"/schedules/{schedule_id}/run")

    def delete_schedule(self, schedule_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/schedules/{schedule_id}")

    def dry_run_flow(
        self,
        profile_id: str,
        steps: list[dict[str, Any]],
        *,
        ai_fallback: bool = False,
        permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "profile_id": profile_id,
            "steps": list(steps),
            "ai_fallback": bool(ai_fallback),
        }
        if permissions is not None:
            payload["permissions"] = permissions
        return self._request("POST", "/schedules/flow/dry-run", json=payload)

    def pick_flow_element(self, profile_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
        return self._request(
            "POST",
            "/schedules/flow/pick-element",
            json={"profile_id": profile_id, "timeout": float(timeout)},
        )

    def start_flow_recording(self, profile_id: str) -> dict[str, Any]:
        return self._request("POST", "/schedules/flow/record/start", json={"profile_id": profile_id})

    def flow_recording_status(self) -> dict[str, Any]:
        return self._request("GET", "/schedules/flow/record/status")

    def stop_flow_recording(self) -> dict[str, Any]:
        return self._request("POST", "/schedules/flow/record/stop")

    # Proxies & smart proxy parser --------------------------------------------

    def list_proxies(self) -> list[dict[str, Any]]:
        return self._request("GET", "/proxies")

    def create_proxy(
        self,
        name: str,
        host: str,
        port: int,
        protocol: str = "http",
        username: str | None = None,
        password: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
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

    def parse_proxy(self, text: str) -> dict[str, Any]:
        """Parse vendor curl / URI / host:port:user:pass proxy snippet."""
        return self._request("POST", "/proxies/parse", json={"text": text})

    def test_proxy(
        self,
        *,
        text: str = "",
        protocol: str = "http",
        host: str = "",
        port: int = 0,
        username: str | None = None,
        password: str | None = None,
        channel: str = "ipinfo",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"channel": channel}
        if text and text.strip():
            payload["text"] = text
        else:
            payload.update(
                {
                    "protocol": protocol,
                    "host": host,
                    "port": port,
                    "username": username,
                    "password": password,
                }
            )
        return self._request("POST", "/proxies/test", json=payload)

    def direct_ip(self, *, refresh: bool = False, channel: str = "ipinfo") -> dict[str, Any]:
        return self._request("GET", "/network/direct-ip", params={"refresh": refresh, "channel": channel})

    def assign_proxy(
        self,
        profile_id: str,
        *,
        mode: str = "custom",
        text: str = "",
        proxy_id: str | None = None,
        protocol: str = "http",
        host: str = "",
        port: int = 0,
        username: str | None = None,
        password: str | None = None,
        name: str | None = None,
        channel: str = "ipinfo",
        auto_check: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"mode": mode, "channel": channel, "auto_check": auto_check}
        if mode == "pool":
            payload["proxy_id"] = proxy_id
        elif mode == "custom":
            if text and text.strip():
                payload["text"] = text
                if name:
                    payload["name"] = name
            else:
                payload.update(
                    {
                        "name": name,
                        "protocol": protocol,
                        "host": host,
                        "port": port,
                        "username": username,
                        "password": password,
                    }
                )
        return self._request("PUT", f"/profiles/{profile_id}/proxy", json=payload)

    def align_proxy(self, profile_id: str) -> dict[str, Any]:
        return self._request("POST", f"/profiles/{profile_id}/align-proxy")

    def check_proxy(self, proxy_id: str, channel: str = "ipinfo") -> dict[str, Any]:
        return self._request("POST", f"/proxies/{proxy_id}/check", params={"channel": channel})

    def check_all_proxies(self) -> list[dict[str, Any]]:
        ids = [proxy["id"] for proxy in self.list_proxies()]
        return self._request("POST", "/proxies/check-batch", json={"ids": ids})

    # Groups / misc ------------------------------------------------------------

    def list_groups(self) -> list[dict[str, Any]]:
        return self._request("GET", "/groups")

    def create_group(self, name: str) -> dict[str, Any]:
        return self._request("POST", "/groups", json={"name": name})

    def rename_group(self, group_id: str, name: str) -> dict[str, Any]:
        return self._request("PATCH", f"/groups/{group_id}", json={"name": name})

    def delete_group(self, group_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/groups/{group_id}")

    def list_tags(self) -> list[dict[str, Any]]:
        return self._request("GET", "/tags")

    def stats(self) -> dict[str, Any]:
        return self._request("GET", "/stats")

    def logs(self, page: int = 1, page_size: int = 50, action: str = "") -> list[dict[str, Any]]:
        return self._request(
            "GET", "/logs", params={"page": page, "page_size": page_size, "action": action}
        )

    def engine_info(self) -> dict[str, Any]:
        return self._request("GET", "/engine")

    def export_profiles(self) -> dict[str, Any]:
        response = self._client.get("/export/profiles")
        self._check_api_response(response)
        return response.json()

    def import_profiles(self, profiles: list[dict[str, Any]] | dict[str, Any]) -> dict[str, Any]:
        payload = {"profiles": profiles} if isinstance(profiles, list) else profiles
        return self._request("POST", "/import/profiles", json=payload)

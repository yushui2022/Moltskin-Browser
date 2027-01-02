"""Relay pool, WebSocket session token registry, and CDP cursor/activity fanout manager."""

from __future__ import annotations

import hmac
from pathlib import Path
import secrets
import sys
import threading
import time
from typing import Any

from .. import launcher
from .relay import LiveViewportRelay
from .ws_server import _LoopbackWsServer


def _facade(name: str, default: Any) -> Any:
    """Resolve a symbol through the ``live_view`` package facade for monkeypatch compatibility."""
    mod = sys.modules.get("moltskin.services.core.live_view")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


class LiveViewportManager:
    """Manages active LiveViewportRelay instances and the loopback WebSocket server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._relays: dict[str, LiveViewportRelay] = {}
        self._tokens: dict[str, tuple[str, float, bool]] = {}  # token -> (profile_id, expires_monotonic, allow_non_http)
        self._ws_server: _LoopbackWsServer | None = None

    def _ensure_ws_server(self) -> _LoopbackWsServer:
        if self._ws_server is None:
            server_cls = _facade("_LoopbackWsServer", _LoopbackWsServer)
            self._ws_server = server_cls(self)
        return self._ws_server

    def _drop_relay_if_same(self, profile_id: str, relay: LiveViewportRelay) -> None:
        with self._lock:
            if self._relays.get(profile_id) is relay:
                self._relays.pop(profile_id, None)
                dead_tokens = [k for k, entry in self._tokens.items() if entry[0] == profile_id]
                for k in dead_tokens:
                    self._tokens.pop(k, None)

    def get_or_create(
        self,
        profile_id: str,
        profile_dir: Path,
        target_id: str = "",
        *,
        stage_width: int = 0,
        stage_height: int = 0,
        dpr: float = 1.0,
        quality: int = 78,
        passive: bool = False,
    ) -> LiveViewportRelay:
        stale: LiveViewportRelay | None = None
        with self._lock:
            existing = self._relays.get(profile_id)
            if existing is not None:
                if existing.is_alive:
                    existing.touch()
                    if not passive and getattr(existing, "_passive", False):
                        existing._passive = False
                        existing._every_nth_frame = 2
                        existing.max_width = max(existing.max_width, 1600)
                        existing.max_height = max(existing.max_height, 1080)
                        existing.quality = max(existing.quality, quality)
                    return existing
                stale = existing
                self._relays.pop(profile_id, None)
        if stale is not None:
            stale.close()

        # Construct relay OUTSIDE self._lock so slow CDP handshakes never freeze other profiles.
        relay_cls = _facade("LiveViewportRelay", LiveViewportRelay)
        relay = relay_cls(
            profile_id,
            profile_dir,
            target_id=target_id,
            quality=quality,
            stage_width=stage_width,
            stage_height=stage_height,
            dpr=dpr,
            passive=passive,
            on_idle_close=self._drop_relay_if_same,
        )
        duplicate: LiveViewportRelay | None = None
        with self._lock:
            raced = self._relays.get(profile_id)
            if raced is not None and raced.is_alive:
                duplicate = relay
                relay = raced
            else:
                self._relays[profile_id] = relay
        if duplicate is not None:
            duplicate.close()
        return relay

    def create_ws_session(
        self,
        profile_id: str,
        profile_dir: Path,
        target_id: str = "",
        *,
        stage_width: int = 0,
        stage_height: int = 0,
        dpr: float = 1.0,
        quality: int = 78,
        passive: bool = False,
        allow_non_http: bool = True,
    ) -> dict[str, Any]:
        eff_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        eff_quality = max(35, min(92, int(quality or 78)))
        existed = self.get(profile_id) is not None
        relay = self.get_or_create(
            profile_id,
            profile_dir,
            target_id=target_id,
            stage_width=stage_width,
            stage_height=stage_height,
            dpr=eff_dpr,
            quality=eff_quality,
            passive=passive,
        )
        if hasattr(relay, "prepare_for_client"):
            relay.prepare_for_client()
        if existed and not passive and stage_width >= 400 and stage_height >= 300:
            relay._host_minimized = True
            prev_req_w, prev_req_h = getattr(relay, "_last_fit_request", (0, 0))
            same_as_last_req = (
                abs(prev_req_w - stage_width) <= 16 and abs(prev_req_h - stage_height) <= 16
            )
            cur_dpr = float(getattr(relay, "dpr", 1.0))
            cur_quality = int(getattr(relay, "quality", 78))
            dpr_changed = abs(cur_dpr - eff_dpr) > 0.1
            quality_changed = cur_quality != eff_quality
            needs_fit = (
                (not same_as_last_req and (abs(relay._viewport_w - stage_width) > 16 or abs(relay._viewport_h - stage_height) > 16))
                or dpr_changed
                or quality_changed
            )
            if needs_fit:
                fit_payload: dict[str, Any] = {"width": stage_width, "height": stage_height}
                if dpr_changed:
                    fit_payload["dpr"] = eff_dpr
                if quality_changed:
                    fit_payload["quality"] = eff_quality
                try:
                    relay.control("fit_viewport", fit_payload)
                except Exception:
                    pass
            else:
                launcher.activate_panel_window_fast()
        if target_id and target_id != relay.target_id:
            try:
                relay.control("switch_tab", {"target_id": target_id})
            except Exception:
                pass
        with self._lock:
            srv = self._ensure_ws_server()
            now = time.monotonic()
            # Prune expired tokens
            expired = [k for k, entry in self._tokens.items() if entry[1] < now]
            for k in expired:
                self._tokens.pop(k, None)
            tok = secrets.token_urlsafe(32)
            self._tokens[tok] = (profile_id, now + 3600.0, bool(allow_non_http))
            relay._ws_attach_pending = True
        return {
            "ws_url": f"ws://127.0.0.1:{srv.port}/ws/{tok}",
            "profile_id": profile_id,
            **relay.snapshot_state(),
        }

    def resolve_ws_token_with_policy(self, token: str) -> tuple[LiveViewportRelay, bool] | None:
        if not token:
            return None
        with self._lock:
            now = time.monotonic()
            for tok_key, entry in list(self._tokens.items()):
                pid, exp = entry[0], entry[1]
                allow_non_http = bool(entry[2]) if len(entry) >= 3 else True
                if hmac.compare_digest(tok_key, token):
                    if exp < now:
                        self._tokens.pop(tok_key, None)
                        return None
                    relay = self._relays.get(pid)
                    return (relay, allow_non_http) if (relay and relay.is_alive) else None
        return None

    def resolve_ws_token(self, token: str) -> LiveViewportRelay | None:
        resolved = self.resolve_ws_token_with_policy(token)
        return resolved[0] if resolved is not None else None

    def get(self, profile_id: str) -> LiveViewportRelay | None:
        with self._lock:
            relay = self._relays.get(profile_id)
            if relay is not None and not relay.is_alive:
                relay.close()
                self._relays.pop(profile_id, None)
                return None
            return relay

    def stop(self, profile_id: str) -> None:
        with self._lock:
            relay = self._relays.pop(profile_id, None)
            dead_tokens = [k for k, entry in self._tokens.items() if entry[0] == profile_id]
            for k in dead_tokens:
                self._tokens.pop(k, None)
        if relay is not None:
            relay.close()

    def stop_if_idle(self, profile_id: str) -> bool:
        with self._lock:
            relay = self._relays.get(profile_id)
            if relay is None:
                return True
            if relay.is_alive and relay.has_ws_clients:
                return False
            self._relays.pop(profile_id, None)
            dead_tokens = [k for k, entry in self._tokens.items() if entry[0] == profile_id]
            for k in dead_tokens:
                self._tokens.pop(k, None)
        relay.close()
        return True

    def ensure_passive_ready(self, profile_id: str, profile_dir: Path, *, wait_client_ms: int = 160) -> LiveViewportRelay | None:
        """Pre-warm passive screencast relay and briefly wait for a UI WebSocket client if attaching."""
        try:
            relay = self.get_or_create(profile_id, profile_dir, passive=True)
        except Exception:
            return None
        if wait_client_ms <= 0:
            return relay
        with self._lock:
            if not relay._ws_attach_pending:
                return relay
            relay._ws_attach_pending = False
        if not relay.has_ws_clients:
            deadline = time.monotonic() + (wait_client_ms / 1000.0)
            while time.monotonic() < deadline:
                if relay.has_ws_clients or not relay.is_alive:
                    break
                time.sleep(0.015)
        return relay

    def sync_active_target(self, profile_id: str, target_id: str) -> None:
        """Keep an active monitor/live viewport relay following the tab the Agent is operating on."""
        tid = str(target_id or "").strip()
        if not profile_id or not tid:
            return
        relay = self.get(profile_id)
        if relay is None or not getattr(relay, "is_alive", False):
            return
        if not hasattr(relay, "target_id") or not hasattr(relay, "_pending_switch_target"):
            return
        if relay.target_id != tid:
            relay._pending_switch_target = tid
            if hasattr(relay, "_signal_housekeep"):
                relay._signal_housekeep()

    def get_last_cursor(self, profile_id: str, max_age_s: float = 20.0) -> dict[str, Any] | None:
        relay = self.get(profile_id)
        if relay is None:
            return None
        with relay._frame_cond:
            lc = relay._last_cursor
        if lc is not None and (time.monotonic() - lc[1]) <= max_age_s:
            return dict(lc[0])
        return None

    def get_last_human_input(
        self,
        profile_id: str,
        max_age_s: float = 30.0,
        *,
        now: float | None = None,
    ) -> float | None:
        """Return the monotonic timestamp of recent genuine human live-view input, or None."""
        relay = self.get(profile_id)
        if relay is None:
            return None
        ts_fn = getattr(relay, "last_human_input_ts", None)
        if callable(ts_fn):
            ts = float(ts_fn() or 0.0)
        else:
            ts = float(getattr(relay, "_last_human_input_ts", 0.0) or 0.0)
        if ts <= 0.0:
            return None
        cur = time.monotonic() if now is None else float(now)
        if (cur - ts) <= max(0.0, float(max_age_s)):
            return ts
        return None

    def human_active_within(
        self,
        profile_id: str,
        seconds: float = 30.0,
        *,
        now: float | None = None,
    ) -> bool:
        """Whether genuine human live-view input happened within ``seconds`` (ignores CDP cursor)."""
        return self.get_last_human_input(profile_id, max_age_s=seconds, now=now) is not None

    def on_cdp_cursor(self, profile_dir_str: str, x: float, y: float, vw: float, vh: float, pressed: bool) -> None:
        try:
            target_path = Path(profile_dir_str).resolve()
        except Exception:
            return
        with self._lock:
            relays = list(self._relays.values())
        for r in relays:
            if r.is_alive and r.profile_dir.resolve() == target_path:
                r.broadcast_cursor(x, y, vw, vh, pressed)

    def on_cdp_activity(self, profile_dir_str: str, op_name: str = "") -> None:
        try:
            target_path = Path(profile_dir_str).resolve()
        except Exception:
            return
        with self._lock:
            relays = list(self._relays.values())
        for r in relays:
            if r.is_alive and r.profile_dir.resolve() == target_path:
                fn = getattr(r, "broadcast_activity", None)
                if callable(fn):
                    fn(op_name)

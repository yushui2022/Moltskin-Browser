"""Crash-state preference sanitization and background login/OTP autofill watcher."""

from __future__ import annotations

from pathlib import Path
import subprocess
import time

from .. import db, social_accounts
from ..json_atomic import update_json_object_atomic
from ..secret_store import decrypt


def _clear_crash_exit_type(profile_dir: Path) -> None:
    """Prevent Chromium from reopening a duplicate crash-restore window when not restoring session."""
    prefs_path = Path(profile_dir) / "Default" / "Preferences"
    if not prefs_path.is_file():
        return

    def _mutate(data: dict) -> bool:
        prof_cfg = data.get("profile")
        if isinstance(prof_cfg, dict) and prof_cfg.get("exit_type") == "Crashed":
            prof_cfg["exit_type"] = "Normal"
            return True
        return False

    try:
        update_json_object_atomic(prefs_path, _mutate, create_missing=False)
    except Exception:  # noqa: BLE001
        pass


def _resolve_profile_credentials(profile_id: str) -> tuple[str, str, str]:
    """Return `(username, password, totp_secret)` from profile fields or bound Vault item."""
    try:
        with db.session() as conn:
            row = conn.execute(
                "SELECT account_username, account_password, totp_secret FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if row is None:
                return ("", "", "")
            u = str(row["account_username"] or "").strip()
            p = (decrypt(row["account_password"]) or "") if row["account_password"] else ""
            t = (decrypt(row["totp_secret"]) or "") if row["totp_secret"] else ""
            if u or p or t:
                return (u, p, t)
            try:
                vrow = conn.execute(
                    "SELECT username, password_enc, totp_secret_enc FROM vault_items WHERE profile_id = ? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (profile_id,),
                ).fetchone()
            except Exception:  # noqa: BLE001
                vrow = None
            if vrow is not None:
                vu = str(vrow["username"] or "").strip()
                vp = (decrypt(vrow["password_enc"]) or "") if vrow["password_enc"] else ""
                vt = (decrypt(vrow["totp_secret_enc"]) or "") if vrow["totp_secret_enc"] else ""
                return (vu, vp, vt)
    except Exception:  # noqa: BLE001
        pass
    return ("", "", "")


def _auto_autofill_watcher(profile_id: str, profile_dir: Path, proc: subprocess.Popen) -> None:
    """Automatically fill login/password/2FA inputs (and bound Email / SMS OTP codes) whenever a login form appears."""
    from .. import email_otp, sms_otp, vault as secret_vault

    seen_keys: set[str] = set()
    scanned_urls: dict[str, tuple[str, float]] = {}
    email_attempts: dict[str, int] = {}
    sms_attempts: dict[str, int] = {}
    filled_email_codes: set[str] = set()
    filled_sms_codes: set[str] = set()
    startup_delays = [2.0, 3.0, 4.5]
    step = 0
    idle_streak = 0
    cred_cache_at = 0.0
    cred_ttl_sec = 15.0
    u, p, t, plat_map, site_creds = "", "", "", {}, []
    bound_email_pid = ""
    has_bound_email_oauth = False
    bound_sms_phone = ""

    while proc.poll() is None:
        if step < len(startup_delays):
            wait_s = startup_delays[step]
        elif not (u or p or t or plat_map or site_creds or bound_email_pid or has_bound_email_oauth or bound_sms_phone):
            wait_s = 20.0
        else:
            wait_s = min(15.0, 5.0 + idle_streak * 2.5)
        step += 1
        time.sleep(wait_s)
        if proc.poll() is not None:
            break

        now_mono = time.monotonic()
        if cred_cache_at == 0.0 or (now_mono - cred_cache_at) >= cred_ttl_sec:
            cred_cache_at = now_mono
            try:
                (u, p, t), plat_map, site_creds = secret_vault.resolve_profile_autofill(profile_id)
            except Exception:  # noqa: BLE001
                u, p, t, plat_map, site_creds = "", "", "", {}, []
            try:
                with db.session() as conn:
                    erow = conn.execute(
                        "SELECT email_profile_id, email_oauth_enc, sms_phone FROM profiles WHERE id=?", (profile_id,)
                    ).fetchone()
                bound_email_pid = str((erow["email_profile_id"] if erow else "") or "").strip()
                has_bound_email_oauth = bool(erow and erow["email_oauth_enc"])
                bound_sms_phone = str((erow["sms_phone"] if erow else "") or "").strip()
            except Exception:  # noqa: BLE001
                bound_email_pid = ""
                has_bound_email_oauth = False
                bound_sms_phone = ""

        if not (u or p or t or plat_map or site_creds or bound_email_pid or has_bound_email_oauth or bound_sms_phone):
            idle_streak = min(idle_streak + 1, 6)
            continue
        filled: list[str] = []
        if plat_map or site_creds:
            try:
                filled = social_accounts.auto_autofill_open_tabs(
                    str(profile_dir),
                    platform_credentials=plat_map,
                    site_credentials=site_creds,
                    seen_keys=seen_keys,
                    scanned_urls=scanned_urls,
                    rescan_interval_sec=25.0,
                )
                if filled:
                    idle_streak = 0
                    db.log("profile.autofill", profile_id, {"filled": filled, "auto": True})
                else:
                    idle_streak = min(idle_streak + 1, 6)
            except Exception:  # noqa: BLE001
                idle_streak = min(idle_streak + 1, 6)
        else:
            idle_streak = min(idle_streak + 1, 6)

        # Automatic Email / SMS OTP extraction & fill when an empty OTP box is waiting and totp wasn't just filled
        if (bound_email_pid or has_bound_email_oauth or bound_sms_phone) and "totp" not in filled and proc.poll() is None:
            try:
                det = email_otp.detect_target_otp_field(profile_dir)
                if det.get("found") and det.get("is_empty") and not det.get("user_typing"):
                    cur_url = str(det.get("url") or "")
                    matched_plat = social_accounts.match_platform_for_url(cur_url)
                    has_local_totp = bool(
                        (matched_plat and matched_plat in plat_map and plat_map[matched_plat][2])
                        or (not plat_map and t)
                    )
                    att_key = f"{det.get('target_id')}:{cur_url.split('?')[0][:140]}"
                    otp_filled_now = False

                    # 1. If page explicitly hints SMS (or no email window is bound), try SMS OTP first
                    if bound_sms_phone and (det.get("sms_hint") or (not has_local_totp and not bound_email_pid)):
                        s_tries = sms_attempts.get(att_key, 0)
                        if s_tries < 4:
                            sms_attempts[att_key] = s_tries + 1
                            try:
                                s_res = sms_otp.autofill_sms_otp_for_profile(
                                    profile_id,
                                    target_id=str(det.get("target_id") or ""),
                                    timeout_sec=3.0,
                                    fill_if_possible=False,
                                )
                                sc_key = f"{att_key}:{s_res['code']}"
                                if s_res.get("code") and sc_key not in filled_sms_codes:
                                    if email_otp.fill_otp_into_target(profile_dir, det, s_res["code"], submit=False):
                                        filled_sms_codes.add(sc_key)
                                        otp_filled_now = True
                                        db.log(
                                            "profile.sms_otp_autofill",
                                            profile_id,
                                            {"sms_phone": bound_sms_phone, "auto": True},
                                        )
                            except Exception:  # noqa: BLE001
                                pass

                    # 2. Try Bound Email window OTP
                    if not otp_filled_now and (bound_email_pid or has_bound_email_oauth) and (not has_local_totp or det.get("email_hint")):
                        tries = email_attempts.get(att_key, 0)
                        if tries < 3:
                            email_attempts[att_key] = tries + 1
                            try:
                                res = email_otp.autofill_email_otp_for_profile(
                                    profile_id,
                                    target_id=str(det.get("target_id") or ""),
                                    timeout_sec=5.0,
                                    fill_if_possible=False,
                                    max_age_sec=900.0 if has_bound_email_oauth else None,
                                )
                                code_key = f"{att_key}:{res['code']}"
                                if res.get("code") and code_key not in filled_email_codes:
                                    if email_otp.fill_otp_into_target(profile_dir, det, res["code"], submit=False):
                                        filled_email_codes.add(code_key)
                                        otp_filled_now = True
                                        db.log(
                                            "profile.email_otp_autofill",
                                            profile_id,
                                            {
                                                "email_profile_id": bound_email_pid,
                                                "source": res.get("source") or "email_window",
                                                "auto": True,
                                            },
                                        )
                            except Exception:  # noqa: BLE001
                                pass

                    # 3. Fallback: if both Email and SMS are bound and Email didn't find a code yet, also check SMS
                    if not otp_filled_now and bound_sms_phone and not det.get("email_hint") and not has_local_totp:
                        s_tries = sms_attempts.get(att_key, 0)
                        if s_tries < 4:
                            sms_attempts[att_key] = s_tries + 1
                            try:
                                s_res = sms_otp.autofill_sms_otp_for_profile(
                                    profile_id,
                                    target_id=str(det.get("target_id") or ""),
                                    timeout_sec=2.0,
                                    fill_if_possible=False,
                                )
                                sc_key = f"{att_key}:{s_res['code']}"
                                if s_res.get("code") and sc_key not in filled_sms_codes:
                                    if email_otp.fill_otp_into_target(profile_dir, det, s_res["code"], submit=False):
                                        filled_sms_codes.add(sc_key)
                                        db.log(
                                            "profile.sms_otp_autofill",
                                            profile_id,
                                            {"sms_phone": bound_sms_phone, "auto": True},
                                        )
                            except Exception:  # noqa: BLE001
                                pass
            except Exception:  # noqa: BLE001
                pass

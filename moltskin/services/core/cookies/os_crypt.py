"""Read-only, zero-popup local OS decryption for stopped Chromium Cookie SQLite databases.

Used after native window close (e.g. clicking the window's X button on Windows or Linux)
or right after ``Browser.close`` teardown so ``moltskin-portable-cookies.enc`` reflects
final cookies flushed during ``pagehide``/shutdown without weakening cross-machine
``strict=True`` verification:

- Windows: ``Local State`` ``os_crypt.encrypted_key`` (``DPAPI`` prefix -> Win32
  ``CryptUnprotectData`` with ``CRYPTPROTECT_UI_FORBIDDEN``) + ``v10`` AES-256-GCM.
- Linux: Moltskin passes ``--password-store=basic`` (PBKDF2 ``peanuts`` 1 iter -> ``v10``
  AES-128-CBC).
- macOS: Only in-memory ``--use-mock-keychain`` ``v10`` key is attempted (never calls
  macOS Keychain APIs or ``security`` CLI, preventing any Keychain authorization popup).

For Chromium Cookie DB version >= 24 (Chromium 130+), verifies and strips the mandatory
32-byte ``SHA-256(host_key)`` domain-binding prefix inside the decrypted plaintext.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_DPAPI_KEY_PREFIX = b"DPAPI"
_V10_PREFIX = b"v10"
_V11_PREFIX = b"v11"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _derive_pbkdf2_key(password: bytes, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA1(),
        length=16,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(password)


_LINUX_BASIC_V10_KEY = _derive_pbkdf2_key(b"peanuts", b"saltysalt", 1)
# Chromium 159+ macOS custom --user-data-dir uses tag "v11" + salt "pepper" with FakeKeychainV2
# ("mock_password"); default data-dir / legacy builds use tag "v10" + salt "saltysalt".
_MAC_MOCK_KEYS: tuple[tuple[bytes, str, bytes], ...] = (
    (_V11_PREFIX, "aes128cbc", _derive_pbkdf2_key(b"mock_password", b"pepper", 1003)),
    (_V10_PREFIX, "aes128cbc", _derive_pbkdf2_key(b"mock_password", b"saltysalt", 1003)),
    (_V10_PREFIX, "aes128cbc", _derive_pbkdf2_key(b"peanuts", b"saltysalt", 1003)),
)


def _decrypt_dpapi_bytes(ciphertext: bytes) -> bytes | None:
    """Decrypt a user-scoped Win32 DPAPI blob with UI strictly forbidden (Windows only)."""
    if os.name != "nt" or not ciphertext:
        return None
    try:
        import ctypes.wintypes as wt

        class _DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", wt.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
        in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out_blob = _DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                ctypes.windll.kernel32.LocalFree(out_blob.pbData)
    except Exception:  # noqa: BLE001
        return None


def _load_windows_aes_gcm_key(user_data_dir: Path) -> bytes | None:
    """Extract and DPAPI-unprotect the 32-byte AES-256-GCM key from ``Local State``."""
    local_state = user_data_dir / "Local State"
    try:
        if not local_state.is_file() or local_state.is_symlink():
            return None
        raw = json.loads(local_state.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        os_crypt_obj = raw.get("os_crypt")
        if not isinstance(os_crypt_obj, dict):
            return None
        enc_b64 = os_crypt_obj.get("encrypted_key")
        if not isinstance(enc_b64, str) or not enc_b64.strip():
            return None
        decoded = base64.b64decode(enc_b64.strip(), validate=True)
        if not decoded.startswith(_DPAPI_KEY_PREFIX) or len(decoded) <= len(_DPAPI_KEY_PREFIX):
            return None
        key = _decrypt_dpapi_bytes(decoded[len(_DPAPI_KEY_PREFIX) :])
        if key is None or len(key) != 32:
            return None
        return key
    except Exception:  # noqa: BLE001
        return None


def resolve_local_cookie_keys(
    user_data_dir: str | Path,
    *,
    platform_override: str | None = None,
) -> list[tuple[bytes, str, bytes]]:
    """Return candidate ``(tag_prefix, scheme, key_bytes)`` tuples safe to try offline without OS prompts."""
    base = Path(user_data_dir)
    plat = platform_override or ("win32" if os.name == "nt" else sys.platform)
    keys: list[tuple[bytes, str, bytes]] = []
    if plat == "win32" or (base / "Local State").is_file():
        win_key = _load_windows_aes_gcm_key(base)
        if win_key is not None:
            keys.append((_V10_PREFIX, "aes256gcm", win_key))
    if plat.startswith("linux"):
        keys.append((_V10_PREFIX, "aes128cbc", _LINUX_BASIC_V10_KEY))
    elif plat == "darwin":
        keys.extend(_MAC_MOCK_KEYS)
    return keys


def _strip_and_verify_domain_prefix(raw_plain: bytes, *, host_key: str, db_version: int) -> str | None:
    if db_version >= 24:
        expected_prefix = hashlib.sha256(host_key.encode("utf-8")).digest()
        if len(raw_plain) < 32 or raw_plain[:32] != expected_prefix:
            return None
        payload = raw_plain[32:]
    else:
        payload = raw_plain
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def decrypt_cookie_encrypted_value(
    encrypted_value: bytes,
    *,
    host_key: str,
    db_version: int = 24,
    keys: list[tuple[bytes, str, bytes]] | tuple[tuple[bytes, str, bytes], ...] = (),
) -> str | None:
    """Attempt fail-closed decryption of a Chromium ``cookies.encrypted_value`` BLOB."""
    blob = bytes(encrypted_value or b"")
    if len(blob) < 19 or not keys:
        return None
    for tag_prefix, scheme, key in keys:
        if not blob.startswith(tag_prefix):
            continue
        body = blob[len(tag_prefix) :]
        if scheme == "aes256gcm":
            # 12-byte nonce + ciphertext + 16-byte GCM tag
            if len(body) < 28 or len(key) != 32:
                continue
            nonce, ct_and_tag = body[:12], body[12:]
            try:
                raw_plain = AESGCM(key).decrypt(nonce, ct_and_tag, None)
            except Exception:  # noqa: BLE001
                continue
            val = _strip_and_verify_domain_prefix(raw_plain, host_key=host_key, db_version=db_version)
            if val is not None:
                return val
        elif scheme == "aes128cbc":
            if len(body) < 16 or len(body) % 16 != 0 or len(key) != 16:
                continue
            try:
                cipher = Cipher(algorithms.AES(key), modes.CBC(b" " * 16))
                dec = cipher.decryptor()
                padded = dec.update(body) + dec.finalize()
            except Exception:  # noqa: BLE001
                continue
            pad_len = padded[-1]
            if not 1 <= pad_len <= 16 or padded[-pad_len:] != bytes([pad_len]) * pad_len:
                continue
            raw_plain = padded[:-pad_len]
            val = _strip_and_verify_domain_prefix(raw_plain, host_key=host_key, db_version=db_version)
            if val is not None:
                return val
    return None

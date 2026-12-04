import base64
import ctypes
from ctypes import wintypes
import logging
import os
import threading
from typing import Optional

try:
    import keyring
    KEYRING_AVAILABLE = True
except ImportError:
    KEYRING_AVAILABLE = False

SERVICE_NAME = "NexusAutomata"
_DPAPI_PREFIX = "dpapi:"

_VAULT_LOCK = threading.Lock()
# In-memory secret cache (reduces OS keyring LSASS IPC + backs fallback environments)
_FALLBACK_VAULT = {}


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_encrypt(plaintext: str) -> str:
    """Encrypts a fallback secret using the current Windows user's DPAPI key."""
    if os.name != "nt" or not plaintext:
        return plaintext
    raw = plaintext.encode("utf-8")
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    blob_in = _DATA_BLOB(len(raw), buf)
    blob_out = _DATA_BLOB()

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB)
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    if not crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return _DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _dpapi_decrypt(stored: str) -> Optional[str]:
    """Decrypts a DPAPI-protected secret or passes through legacy plaintext."""
    if not stored:
        return stored
    if not stored.startswith(_DPAPI_PREFIX):
        return stored
    if os.name != "nt":
        return None
    raw = base64.b64decode(stored[len(_DPAPI_PREFIX):].encode("ascii"))
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw) if raw else (ctypes.c_ubyte * 1)()
    blob_in = _DATA_BLOB(len(raw), buf)
    blob_out = _DATA_BLOB()

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB)
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        decrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return decrypted.decode("utf-8")
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def store_secret(ref_key: str, secret_val: str) -> bool:
    """Store secret in OS Keyring or DPAPI-encrypted database fallback vault."""
    if not ref_key:
        return False
    keyring_success = False
    if KEYRING_AVAILABLE:
        try:
            keyring.set_password(SERVICE_NAME, ref_key, secret_val)
            keyring_success = True
        except Exception as e:
            logging.warning(f"Keyring set_password failed: {e}. Using DPAPI DB fallback.")
    with _VAULT_LOCK:
        _FALLBACK_VAULT[ref_key] = secret_val
    if not keyring_success:
        try:
            from database import set_setting
            stored_val = _dpapi_encrypt(secret_val) if secret_val else ""
            set_setting(f"vault_{ref_key}", stored_val)
        except Exception:
            pass
    try:
        from ai_key_pool import key_pool
        key_pool.invalidate_cache()
    except Exception:
        pass
    return True


def retrieve_secret(ref_key: str) -> Optional[str]:
    """Retrieve secret from RAM cache, OS Keyring, or DPAPI-encrypted DB fallback."""
    if not ref_key:
        return None
    with _VAULT_LOCK:
        if ref_key in _FALLBACK_VAULT:
            return _FALLBACK_VAULT[ref_key]
    if KEYRING_AVAILABLE:
        try:
            val = keyring.get_password(SERVICE_NAME, ref_key)
            if val is not None and val != "":
                with _VAULT_LOCK:
                    _FALLBACK_VAULT[ref_key] = val
                return val
        except Exception as e:
            logging.warning(f"Keyring get_password failed: {e}. Falling back.")
    try:
        from database import get_setting
        raw_val = get_setting(f"vault_{ref_key}", "")
        if raw_val:
            val = _dpapi_decrypt(raw_val)
            if val:
                with _VAULT_LOCK:
                    _FALLBACK_VAULT[ref_key] = val
                return val
    except Exception:
        pass
    return None


def delete_secret(ref_key: str) -> bool:
    """Delete secret from vault."""
    if not ref_key:
        return False
    if KEYRING_AVAILABLE:
        try:
            keyring.delete_password(SERVICE_NAME, ref_key)
        except Exception:
            pass
    with _VAULT_LOCK:
        _FALLBACK_VAULT.pop(ref_key, None)
    try:
        from database import delete_setting
        delete_setting(f"vault_{ref_key}")
    except Exception:
        pass
    try:
        from ai_key_pool import key_pool
        key_pool.invalidate_cache()
    except Exception:
        pass
    return True

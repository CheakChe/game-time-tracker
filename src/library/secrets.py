"""Шифрование секретов конфигурации (слой library).

На Windows значение лежит в JSON как блоб DPAPI. На macOS в JSON остаётся
ссылка `keychain:<имя>`, а само значение — в связке ключей. Тестовый бэкенд
по-прежнему пишет префикс `dpapi:` и не трогает связку ключей.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from tracker.platform_gate import SUPPORTS_DPAPI

from .keychain_store import KEYCHAIN_PREFIX, delete_secret, keychain_available, load_secret, store_secret
from .network import INTEGRATION_HEALTH

__all__ = [
    "DPAPI_PREFIX",
    "KEYCHAIN_PREFIX",
    "CONFIG_SECRET_KEYS",
    "is_dpapi_available",
    "is_protected_secret",
    "set_secret_backend",
    "reset_secret_backend",
    "protect_secret",
    "unprotect_secret",
    "protect_config_secrets",
    "unprotect_config_secrets",
    "forget_config_secret",
]

DPAPI_PREFIX: str = "dpapi:"
CONFIG_SECRET_KEYS: Tuple[str, ...] = (
    "ra_api_key",
    "cloud_token",
    "access_token",
    "refresh_token",
    "api_key",
)

_DPAPI_ENTROPY: bytes = b"GameTimeTracker.DPAPI.v1"
_CRYPTPROTECT_UI_FORBIDDEN: int = 0x01

_SECRET_BACKEND_LOCK = threading.Lock()
_CUSTOM_PROTECT_FN: Optional[Callable[[bytes], bytes]] = None
_CUSTOM_UNPROTECT_FN: Optional[Callable[[bytes], bytes]] = None


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _make_blob(data: bytes) -> Tuple[_DataBlob, Any]:
    if not data:
        return _DataBlob(0, None), None
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _win32_dpapi_protect(raw: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(raw)
    ent_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "GameTimeTrackerSecret",
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err_code = int(ctypes.GetLastError()) if hasattr(ctypes, "GetLastError") else 0
        raise OSError(f"CryptProtectData failed (code={err_code})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _win32_dpapi_unprotect(raw: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(raw)
    ent_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err_code = int(ctypes.GetLastError()) if hasattr(ctypes, "GetLastError") else 0
        raise OSError(f"CryptUnprotectData failed (code={err_code})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def set_secret_backend(
    protect_fn: Optional[Callable[[bytes], bytes]],
    unprotect_fn: Optional[Callable[[bytes], bytes]],
) -> None:
    """Позволяет подменить крипто-бэкенд в юнит-тестах (аналогично set_health_reporter)."""
    global _CUSTOM_PROTECT_FN, _CUSTOM_UNPROTECT_FN
    with _SECRET_BACKEND_LOCK:
        _CUSTOM_PROTECT_FN = protect_fn
        _CUSTOM_UNPROTECT_FN = unprotect_fn


def reset_secret_backend() -> None:
    """Сбрасывает тестовый бэкенд к стандартному Windows DPAPI."""
    set_secret_backend(None, None)


def _get_backend() -> Tuple[Optional[Callable[[bytes], bytes]], Optional[Callable[[bytes], bytes]]]:
    with _SECRET_BACKEND_LOCK:
        if _CUSTOM_PROTECT_FN is not None and _CUSTOM_UNPROTECT_FN is not None:
            return _CUSTOM_PROTECT_FN, _CUSTOM_UNPROTECT_FN
    if SUPPORTS_DPAPI:
        return _win32_dpapi_protect, _win32_dpapi_unprotect
    return None, None


def is_dpapi_available() -> bool:
    """True, если секрет можно защитить: DPAPI, связка ключей или тестовый бэкенд."""
    p_fn, u_fn = _get_backend()
    if p_fn is not None and u_fn is not None:
        return True
    return keychain_available()


def is_protected_secret(value: Any) -> bool:
    """True, если значение уже в формате `dpapi:` или `keychain:`."""
    if not isinstance(value, str):
        return False
    clean = value.strip()
    return clean.startswith(DPAPI_PREFIX) or clean.startswith(KEYCHAIN_PREFIX)


def _protect_with_keychain(clean: str, account: str) -> Tuple[str, bool]:
    name = account.strip() or "secret"
    try:
        store_secret(name, clean)
        INTEGRATION_HEALTH.record_ok("secrets_dpapi", "protect")
        return f"{KEYCHAIN_PREFIX}{name}", True
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        INTEGRATION_HEALTH.record_error(
            "secrets_dpapi",
            "protect",
            f"Не удалось записать секрет в связку ключей: {type(exc).__name__}",
        )
        return clean, False


def protect_secret(plaintext: str, *, account: str = "") -> Tuple[str, bool]:
    """
    Защищает непустой секрет. Тестовый бэкенд и Windows дают `dpapi:<base64>`.
    macOS без тестового бэкенда даёт `keychain:<имя>`, само значение в файл не пишется.
    """
    clean = str(plaintext or "").strip()
    if not clean:
        return "", False
    if clean.startswith(DPAPI_PREFIX) or clean.startswith(KEYCHAIN_PREFIX):
        return clean, True
    protect_fn, _ = _get_backend()
    if protect_fn is not None:
        try:
            blob = protect_fn(clean.encode("utf-8"))
            encoded = base64.b64encode(blob).decode("ascii")
            INTEGRATION_HEALTH.record_ok("secrets_dpapi", "protect")
            return f"{DPAPI_PREFIX}{encoded}", True
        except (OSError, ValueError, RuntimeError) as exc:
            INTEGRATION_HEALTH.record_error(
                "secrets_dpapi",
                "protect",
                f"Не удалось зашифровать секрет через DPAPI: {type(exc).__name__}",
            )
            return clean, False
    if keychain_available():
        return _protect_with_keychain(clean, account)
    return clean, False


def unprotect_secret(stored: str) -> Tuple[str, bool, bool]:
    """
    Расшифровывает значение из `app_config.json`.
    Возвращает `(plaintext, was_protected, failed)`.
    При ошибке расшифровки НИКОГДА не возвращает сырой префикс `dpapi:...` наружу.
    """
    clean = str(stored or "").strip()
    if not clean:
        return "", False, False
    if clean.startswith(KEYCHAIN_PREFIX):
        account = clean[len(KEYCHAIN_PREFIX):].strip()
        try:
            plain = load_secret(account)
            INTEGRATION_HEALTH.record_ok("secrets_dpapi", "unprotect")
            return plain, True, False
        except (OSError, ValueError, RuntimeError, ImportError, UnicodeDecodeError) as exc:
            INTEGRATION_HEALTH.record_error(
                "secrets_dpapi",
                "unprotect",
                f"Не удалось прочитать секрет из связки ключей: {type(exc).__name__}",
            )
            return "", True, True
    if not clean.startswith(DPAPI_PREFIX):
        return clean, False, False

    payload_b64 = clean[len(DPAPI_PREFIX):].strip()
    if not payload_b64:
        INTEGRATION_HEALTH.record_error("secrets_dpapi", "unprotect", "Пустой DPAPI-блок в конфигурации.")
        return "", True, True

    _, unprotect_fn = _get_backend()
    if unprotect_fn is None:
        INTEGRATION_HEALTH.record_error(
            "secrets_dpapi",
            "unprotect",
            "DPAPI недоступен на текущей платформе — зашифрованный ключ не может быть прочитан.",
        )
        return "", True, True

    try:
        blob = base64.b64decode(payload_b64.encode("ascii"), validate=True)
        raw = unprotect_fn(blob)
        INTEGRATION_HEALTH.record_ok("secrets_dpapi", "unprotect")
        return raw.decode("utf-8").strip(), True, False
    except (OSError, ValueError, RuntimeError, UnicodeDecodeError, binascii.Error) as exc:
        INTEGRATION_HEALTH.record_error(
            "secrets_dpapi",
            "unprotect",
            f"Не удалось расшифровать секрет DPAPI (возможно, профиль перенесён с другого ПК): {type(exc).__name__}",
        )
        return "", True, True


def forget_config_secret(account: str) -> None:
    """Удаляет секрет из связки ключей после явной очистки. На Windows ничего не делает."""
    if account not in CONFIG_SECRET_KEYS or not keychain_available():
        return
    try:
        delete_secret(account)
    except (OSError, ValueError, RuntimeError, ImportError):
        INTEGRATION_HEALTH.record_error(
            "secrets_dpapi",
            "protect",
            "Не удалось удалить секрет из связки ключей",
        )


def protect_config_secrets(network_dict: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Возвращает копию секции `network` с зашифрованными значениями для всех `CONFIG_SECRET_KEYS`."""
    out = dict(network_dict)
    any_encrypted = False
    for key in CONFIG_SECRET_KEYS:
        val = out.get(key)
        if isinstance(val, str) and val.strip():
            protected, enc = protect_secret(val, account=key)
            out[key] = protected
            if enc:
                any_encrypted = True
    return out, any_encrypted


def unprotect_config_secrets(network_dict: Dict[str, Any]) -> Tuple[Dict[str, Any], bool, List[str]]:
    """
    Расшифровывает все `CONFIG_SECRET_KEYS` в секции `network`.
    Возвращает `(decrypted_dict, needs_migration, unreadable_keys)`.
    """
    out = dict(network_dict)
    needs_migration = False
    unreadable_keys: List[str] = []
    dpapi_ready = is_dpapi_available()
    for key in CONFIG_SECRET_KEYS:
        val = out.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        plain, was_protected, failed = unprotect_secret(val)
        if failed:
            out[key] = ""
            unreadable_keys.append(key)
        else:
            out[key] = plain
            if not was_protected and plain and dpapi_ready:
                needs_migration = True
    return out, needs_migration, unreadable_keys

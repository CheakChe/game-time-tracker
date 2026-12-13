"""Секреты конфигурации в связке ключей macOS.

В файл пишется только ссылка `keychain:<имя>`. Само значение лежит в login keychain
и не попадает в аргументы процессов. Windows по-прежнему хранит блоб DPAPI в JSON.
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Callable, Optional

__all__ = [
    "KEYCHAIN_PREFIX",
    "KEYCHAIN_SERVICE",
    "delete_secret",
    "keychain_available",
    "load_secret",
    "reset_keychain_hooks",
    "set_keychain_hooks",
    "store_secret",
]

KEYCHAIN_PREFIX: str = "keychain:"
KEYCHAIN_SERVICE: str = "GameTimeTracker"

_HOOK_LOCK = threading.Lock()
_HOOK_STORE: Optional[Callable[[str, str], None]] = None
_HOOK_LOAD: Optional[Callable[[str], str]] = None
_HOOK_DELETE: Optional[Callable[[str], None]] = None
_SECURITY_OK: Optional[bool] = None

_ERR_NOT_FOUND = -25300


def set_keychain_hooks(
    store_fn: Optional[Callable[[str, str], None]],
    load_fn: Optional[Callable[[str], str]],
    delete_fn: Optional[Callable[[str], None]] = None,
) -> None:
    """Подмена связки ключей в тестах. В приложении хуки не задаются."""
    global _HOOK_STORE, _HOOK_LOAD, _HOOK_DELETE
    with _HOOK_LOCK:
        _HOOK_STORE = store_fn
        _HOOK_LOAD = load_fn
        _HOOK_DELETE = delete_fn


def reset_keychain_hooks() -> None:
    set_keychain_hooks(None, None, None)


def _hooks() -> tuple:
    with _HOOK_LOCK:
        return _HOOK_STORE, _HOOK_LOAD, _HOOK_DELETE


def keychain_available() -> bool:
    """True, если задан тестовый хук или лаунчер включил связку ключей на macOS."""
    store_fn, load_fn, _delete_fn = _hooks()
    if store_fn is not None and load_fn is not None:
        return True
    if os.environ.get("GTT_KEYCHAIN") != "1" or sys.platform != "darwin":
        return False
    global _SECURITY_OK
    if _SECURITY_OK is None:
        try:
            import Security  # noqa: F401

            _SECURITY_OK = True
        except ImportError:
            _SECURITY_OK = False
    return bool(_SECURITY_OK)


def _account(name: str) -> str:
    account = str(name or "").strip()
    if not account or len(account) > 64 or not all(ch.isalnum() or ch == "_" for ch in account):
        raise ValueError("Недопустимое имя секрета для связки ключей")
    return account


def _status(result) -> int:
    if isinstance(result, tuple):
        return int(result[0])
    return int(result)


def _query(security_mod, account: str) -> dict:
    return {
        security_mod.kSecClass: security_mod.kSecClassGenericPassword,
        security_mod.kSecAttrService: KEYCHAIN_SERVICE,
        security_mod.kSecAttrAccount: account,
    }


def _as_bytes(data) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, bytearray):
        return bytes(data)
    raw = bytes(data)
    return raw


def store_secret(account: str, plaintext: str) -> None:
    """Кладёт секрет в связку ключей, заменяя прежнее значение того же имени.

    Сначала обновляет существующую запись. Удаление до успешной записи не делается:
    иначе сбой SecItemAdd стирает прежний ключ, а в конфиг попадает открытый текст.
    """
    name = _account(account)
    store_fn, _load_fn, _delete_fn = _hooks()
    if store_fn is not None:
        store_fn(name, plaintext)
        return
    import Security

    query = _query(Security, name)
    payload = plaintext.encode("utf-8")
    update_status = _status(Security.SecItemUpdate(query, {Security.kSecValueData: payload}))
    if update_status == 0:
        return
    if update_status != _ERR_NOT_FOUND:
        raise OSError(f"SecItemUpdate status {update_status}")
    attrs = dict(query)
    attrs[Security.kSecValueData] = payload
    add_status = _status(Security.SecItemAdd(attrs, None))
    if add_status != 0:
        raise OSError(f"SecItemAdd status {add_status}")


def load_secret(account: str) -> str:
    """Читает секрет. Если записи нет, бросает OSError."""
    name = _account(account)
    _store_fn, load_fn, _delete_fn = _hooks()
    if load_fn is not None:
        return str(load_fn(name))
    import Security

    query = _query(Security, name)
    query[Security.kSecReturnData] = True
    query[Security.kSecMatchLimit] = Security.kSecMatchLimitOne
    result = Security.SecItemCopyMatching(query, None)
    status = _status(result)
    if status == _ERR_NOT_FOUND:
        raise OSError("Секрет не найден в связке ключей")
    if status != 0:
        raise OSError(f"SecItemCopyMatching status {status}")
    data = result[1] if isinstance(result, tuple) and len(result) > 1 else None
    if data is None:
        raise OSError("Связка ключей вернула пустое значение")
    return _as_bytes(data).decode("utf-8").strip()


def delete_secret(account: str) -> None:
    """Удаляет секрет. Отсутствие записи ошибкой не считается."""
    name = _account(account)
    _store_fn, _load_fn, delete_fn = _hooks()
    if delete_fn is not None:
        delete_fn(name)
        return
    if _hooks()[0] is not None:
        return
    import Security

    status = _status(Security.SecItemDelete(_query(Security, name)))
    if status not in (0, _ERR_NOT_FOUND):
        raise OSError(f"SecItemDelete status {status}")

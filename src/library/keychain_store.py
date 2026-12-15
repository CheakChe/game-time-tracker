"""Секреты конфигурации в связке ключей macOS.

В файл пишется только ссылка `keychain:<имя>`. Само значение лежит в login keychain
и не попадает в аргументы процессов. Вызов Security делает только бэкенд из
`secrets.py`, и только после `enable_keychain_backend()`.
"""

from __future__ import annotations

import threading
from typing import Optional

from tracker.platform_gate import IS_MACOS

__all__ = [
    "KEYCHAIN_PREFIX",
    "KEYCHAIN_SERVICE",
    "delete_secret",
    "keychain_available",
    "load_secret",
    "store_secret",
]

KEYCHAIN_PREFIX: str = "keychain:"
KEYCHAIN_SERVICE: str = "GameTimeTracker"

_SECURITY_LOCK = threading.Lock()
_SECURITY_OK: Optional[bool] = None

# errSecUserCanceled, errSecAuthFailed, errSecItemNotFound, errSecInteractionNotAllowed.
# Кроме «записи нет» любой статус — отказ: запись не стираем и открытый текст наружу не отдаём.
_ERR_USER_CANCELED = -128
_ERR_AUTH_FAILED = -25293
_ERR_NOT_FOUND = -25300
_ERR_INTERACTION_NOT_ALLOWED = -25308
_REJECTED_UPDATE = frozenset({_ERR_USER_CANCELED, _ERR_AUTH_FAILED, _ERR_INTERACTION_NOT_ALLOWED})


def keychain_available() -> bool:
    """True, если на macOS импортируется модуль Security. Записи связки не читает."""
    if not IS_MACOS:
        return False
    global _SECURITY_OK
    with _SECURITY_LOCK:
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
    Отмена (-128), отказ (-25293) и запрет UI (-25308) — это не «записи нет»:
    SecItemAdd не вызывается, прежняя запись остаётся.
    Вызывать только из включённого бэкенда `secrets.py`.
    """
    name = _account(account)
    import Security

    query = _query(Security, name)
    payload = plaintext.encode("utf-8")
    update_status = _status(Security.SecItemUpdate(query, {Security.kSecValueData: payload}))
    if update_status == 0:
        return
    if update_status != _ERR_NOT_FOUND:
        if update_status in _REJECTED_UPDATE:
            raise OSError(f"SecItemUpdate rejected status {update_status}")
        raise OSError(f"SecItemUpdate status {update_status}")
    attrs = dict(query)
    attrs[Security.kSecValueData] = payload
    add_status = _status(Security.SecItemAdd(attrs, None))
    if add_status != 0:
        raise OSError(f"SecItemAdd status {add_status}")


def load_secret(account: str) -> str:
    """Читает секрет. Если записи нет, бросает OSError.

    Вызывать только из включённого бэкенда `secrets.py`: сам по себе этот модуль
    не решает, можно ли трогать связку.
    """
    name = _account(account)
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
    import Security

    status = _status(Security.SecItemDelete(_query(Security, name)))
    if status not in (0, _ERR_NOT_FOUND):
        raise OSError(f"SecItemDelete status {status}")

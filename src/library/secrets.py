"""Шифрование секретов конфигурации (слой library).

Один бэкенд с методами protect / unprotect / delete. На Windows это DPAPI
(`dpapi:<base64>` в JSON). На macOS лаунчер включает связку ключей, в JSON
остаётся ссылка `keychain:<имя>`, а само значение лежит в связке. Пока бэкенд
не включён, чтение и удаление не обращаются к Security: `keychain_store`
вызывают только методы активного бэкенда. Тесты подменяют бэкенд целиком
через `set_secret_backend`.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import os
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Protocol, Tuple

from tracker.platform_gate import SUPPORTS_DPAPI

from .keychain_store import KEYCHAIN_PREFIX, delete_secret, keychain_available, load_secret, store_secret
from .network import INTEGRATION_HEALTH

__all__ = [
    "DPAPI_PREFIX",
    "KEYCHAIN_PREFIX",
    "CONFIG_SECRET_KEYS",
    "SecretBackend",
    "is_dpapi_available",
    "is_protected_secret",
    "set_secret_backend",
    "reset_secret_backend",
    "enable_keychain_backend",
    "disable_keychain_backend",
    "SecretProtectError",
    "protect_secret",
    "unprotect_secret",
    "protect_config_secrets",
    "unprotect_config_secrets",
    "secret_store_transaction",
    "secret_transaction_set_disk",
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
_CUSTOM_BACKEND: Optional["SecretBackend"] = None
_KEYCHAIN_ENABLED = False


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


class SecretProtectError(OSError):
    """Бэкенд доступен, но секрет записать не удалось.

    Открытый текст при этом на диск не кладётся: вызывающий сохраняет прежний
    блоб DPAPI или ссылку ``keychain:``.
    """


class SecretBackend(Protocol):
    """Хранилище секрета: блоб в JSON либо ссылка на связку ключей."""

    def protect(self, plaintext: str, *, account: str) -> str:
        """Возвращает значение для JSON. Открытый текст в него не входит."""

    def unprotect(self, stored: str) -> str:
        """Возвращает открытый текст или бросает OSError/ValueError."""

    def delete(self, account: str) -> None:
        """Удаляет секрет. Отсутствие записи ошибкой не считается."""


class _EmptyProtectedBlob(ValueError):
    """В JSON есть префикс dpapi:, но после него нет данных."""


class _BlobBackend:
    """DPAPI и тестовый кодек: в JSON лежит `dpapi:<base64>`."""

    def __init__(
        self,
        protect_fn: Callable[[bytes], bytes],
        unprotect_fn: Callable[[bytes], bytes],
    ) -> None:
        self._protect = protect_fn
        self._unprotect = unprotect_fn

    def protect(self, plaintext: str, *, account: str) -> str:
        _ = account
        blob = self._protect(plaintext.encode("utf-8"))
        if not isinstance(blob, (bytes, bytearray)):
            raise TypeError("protect вернул не bytes")
        return f"{DPAPI_PREFIX}{base64.b64encode(bytes(blob)).decode('ascii')}"

    def unprotect(self, stored: str) -> str:
        if not stored.startswith(DPAPI_PREFIX):
            raise ValueError("Ожидался блок dpapi:")
        payload_b64 = stored[len(DPAPI_PREFIX):].strip()
        if not payload_b64:
            raise _EmptyProtectedBlob("Пустой DPAPI-блок")
        blob = base64.b64decode(payload_b64.encode("ascii"), validate=True)
        raw = self._unprotect(blob)
        if isinstance(raw, str):
            return raw.strip()
        return bytes(raw).decode("utf-8").strip()

    def delete(self, account: str) -> None:
        _ = account


class _KeychainBackend:
    """Ссылка `keychain:<имя>` в JSON, значение в связке ключей macOS."""

    def protect(self, plaintext: str, *, account: str) -> str:
        name = account.strip() or "secret"
        frame = _current_secret_tx()
        # Ссылка в файле уже есть: новое значение — отдельная запись.
        # Прежняя не заменяется, пока JSON не переключит ссылку.
        stage = bool(frame is not None and frame.disk_has_ref.get(name))
        target = _fresh_keychain_account(name) if stage else name
        store_secret(target, plaintext)
        note_keychain_write(target)
        if stage and frame is not None:
            previous = frame.disk_accounts.get(name, "")
            if previous and previous != target and previous not in frame.retire:
                frame.retire.append(previous)
        return f"{KEYCHAIN_PREFIX}{target}"

    def unprotect(self, stored: str) -> str:
        if not stored.startswith(KEYCHAIN_PREFIX):
            raise ValueError("Ожидалась ссылка keychain:")
        return load_secret(stored[len(KEYCHAIN_PREFIX):].strip())

    def delete(self, account: str) -> None:
        delete_secret(account)


_DPAPI_BACKEND = _BlobBackend(_win32_dpapi_protect, _win32_dpapi_unprotect)
_KEYCHAIN_BACKEND = _KeychainBackend()


def _install_backend(backend: Optional[SecretBackend]) -> None:
    global _CUSTOM_BACKEND
    with _SECRET_BACKEND_LOCK:
        _CUSTOM_BACKEND = backend


def _require_backend(obj: Any) -> SecretBackend:
    for name in ("protect", "unprotect", "delete"):
        if not callable(getattr(obj, name, None)):
            raise TypeError("Бэкенд секретов должен реализовать protect, unprotect и delete")
    return obj


def set_secret_backend(
    protect_fn: Any = None,
    unprotect_fn: Optional[Callable[[bytes], bytes]] = None,
) -> None:
    """Единственная подмена бэкенда в тестах.

    Объект с protect/unprotect/delete подменяет хранилище целиком.
    Пара функций ``bytes -> bytes`` — прежний тестовый кодек блоба ``dpapi:``.
    ``None`` возвращает платформенный бэкенд.
    """
    if unprotect_fn is not None:
        if not callable(protect_fn) or not callable(unprotect_fn):
            raise TypeError("Ожидались функции protect/unprotect для блоба DPAPI")
        _install_backend(_BlobBackend(protect_fn, unprotect_fn))
        return
    if protect_fn is None:
        _install_backend(None)
        return
    if callable(protect_fn):
        raise TypeError("Для кодека DPAPI нужны обе функции: protect и unprotect")
    _install_backend(_require_backend(protect_fn))


def reset_secret_backend() -> None:
    """Сбрасывает тестовый бэкенд. Не выключает связку ключей, включённую лаунчером."""
    set_secret_backend(None)


def enable_keychain_backend() -> None:
    """Разрешает лаунчеру на macOS читать и писать связку ключей."""
    global _KEYCHAIN_ENABLED
    with _SECRET_BACKEND_LOCK:
        _KEYCHAIN_ENABLED = True


def disable_keychain_backend() -> None:
    """Запрещает обращение к связке ключей, пока лаунчер не включит её снова."""
    global _KEYCHAIN_ENABLED
    with _SECRET_BACKEND_LOCK:
        _KEYCHAIN_ENABLED = False


def _active_backend() -> Optional[SecretBackend]:
    """Тестовый бэкенд, иначе DPAPI, иначе включённая связка ключей."""
    with _SECRET_BACKEND_LOCK:
        custom = _CUSTOM_BACKEND
        keychain_on = _KEYCHAIN_ENABLED
    if custom is not None:
        return custom
    if SUPPORTS_DPAPI:
        return _DPAPI_BACKEND
    if keychain_on and keychain_available():
        return _KEYCHAIN_BACKEND
    return None


def is_dpapi_available() -> bool:
    """True, если секрет можно защитить: DPAPI, включённая связка ключей или тестовый бэкенд."""
    return _active_backend() is not None


def is_protected_secret(value: Any) -> bool:
    """True, если значение уже в формате `dpapi:` или `keychain:`."""
    if not isinstance(value, str):
        return False
    clean = value.strip()
    return clean.startswith(DPAPI_PREFIX) or clean.startswith(KEYCHAIN_PREFIX)


class _SecretTx:
    """Одна попытка записать секреты вместе с app_config.json."""

    def __init__(self, previous_plain: Dict[str, str]) -> None:
        self.previous = {str(key): str(value or "") for key, value in previous_plain.items()}
        self.disk_has_ref: Dict[str, bool] = {}
        self.disk_accounts: Dict[str, str] = {}
        self.touched: List[str] = []
        self.retire: List[str] = []


_secret_tx_state = threading.local()


def _current_secret_tx() -> Optional[_SecretTx]:
    stack: Optional[List[_SecretTx]] = getattr(_secret_tx_state, "stack", None)
    if not stack:
        return None
    return stack[-1]


def _fresh_keychain_account(name: str) -> str:
    """Имя новой записи. Прежняя учётная запись с тем же ключом не переиспользуется."""
    token = os.urandom(4).hex()
    base = "".join(ch for ch in name if ch.isalnum() or ch == "_") or "secret"
    room = 64 - len(token) - 1
    return f"{base[:room]}_{token}"


def _keychain_account_name(stored: str) -> str:
    text = str(stored or "").strip()
    if not text.startswith(KEYCHAIN_PREFIX):
        return ""
    account = text[len(KEYCHAIN_PREFIX):].strip()
    if not account or len(account) > 64 or not all(ch.isalnum() or ch == "_" for ch in account):
        return ""
    return account


def note_keychain_write(account: str) -> None:
    """Помечает учётную запись, которую нужно откатить, если JSON так и не записался."""
    frame = _current_secret_tx()
    if frame is None:
        return
    name = str(account or "").strip()
    if name and name not in frame.touched:
        frame.touched.append(name)


def secret_transaction_set_disk(
    disk_has_ref: Dict[str, bool],
    disk_stored: Optional[Dict[str, str]] = None,
) -> None:
    """Запоминает, была ли на диске ссылка `keychain:` или блоб `dpapi:` до этой записи.

    `disk_stored` — сырые значения секции `network`. Из `keychain:<имя>` берётся
    учётная запись, которую можно удалить только после успешной записи JSON.
    """
    frame = _current_secret_tx()
    if frame is None:
        return
    frame.disk_has_ref = {str(key): bool(value) for key, value in disk_has_ref.items()}
    stored = disk_stored or {}
    frame.disk_accounts = {
        str(key): _keychain_account_name(value) for key, value in stored.items()
    }


def _rollback_secret_tx(frame: _SecretTx) -> None:
    """Удаляет записи, на которые JSON ещё не ссылается.

    Новое значение при уже существующей ссылке пишется в отдельную учётную запись.
    Сбой JSON удаляет её через ``delete`` активного бэкенда и не трогает прежнюю:
    открытый текст в памяти для отката не нужен. Без бэкенда Security не импортируется.
    Если удалить новую запись не удалось, ссылка в файле по-прежнему читает старое значение.
    Ошибка отката не подменяет исходный сбой записи.
    """
    backend = _active_backend()
    if backend is None:
        return
    for name in reversed(frame.touched):
        old = str(frame.previous.get(name) or "").strip()
        has_ref = bool(frame.disk_has_ref.get(name))
        try:
            if isinstance(backend, _KeychainBackend) and has_ref and old and not is_protected_secret(old):
                store_secret(name, old)
            elif not has_ref:
                backend.delete(name)
        except (OSError, ValueError, ImportError):
            INTEGRATION_HEALTH.record_error(
                "secrets_dpapi",
                "protect",
                "Не удалось откатить секрет в связке ключей после сбоя записи настроек",
            )


def _retire_previous_keychain(frame: _SecretTx) -> None:
    """Удаляет прежнюю запись через активный бэкенд после успешной записи JSON.

    Нет бэкенда — выход, Security не импортируется. Блоб DPAPI вызывает пустой
    ``delete``. ``ImportError`` (нет модуля Security) не выходит наружу: JSON уже записан.
    """
    backend = _active_backend()
    if backend is None:
        return
    for name in frame.retire:
        try:
            backend.delete(name)
        except (OSError, ValueError, ImportError):
            INTEGRATION_HEALTH.record_error(
                "secrets_dpapi",
                "protect",
                "Не удалось удалить прежнюю запись связки после сохранения настроек",
            )


@contextmanager
def secret_store_transaction(previous_plain: Dict[str, str]) -> Iterator[None]:
    """Держит запись в связку до конца атомарной записи JSON.

    Успех снимает откат. Любое исключение возвращает связку назад и пробрасывается дальше.
    """
    stack: Optional[List[_SecretTx]] = getattr(_secret_tx_state, "stack", None)
    if stack is None:
        stack = []
        _secret_tx_state.stack = stack
    frame = _SecretTx(previous_plain)
    stack.append(frame)
    try:
        yield
    except BaseException:
        _rollback_secret_tx(frame)
        raise
    else:
        _retire_previous_keychain(frame)
    finally:
        stack.pop()


def protect_secret(plaintext: str, *, account: str = "") -> Tuple[str, bool]:
    """
    Защищает непустой секрет. Тестовый блоб и Windows дают `dpapi:<base64>`.
    Включённая связка ключей macOS даёт `keychain:<имя>`, само значение в файл не пишется.

    ``(plaintext, False)`` — только когда бэкенда нет. Если бэкенд есть, но запись
    не удалась (отмена связки, отказ, сбой CryptProtectData), бросает
    `SecretProtectError` и открытый текст не возвращает.
    """
    clean = str(plaintext or "").strip()
    if not clean:
        return "", False
    if clean.startswith((DPAPI_PREFIX, KEYCHAIN_PREFIX)):
        return clean, True
    backend = _active_backend()
    if backend is None:
        return clean, False
    try:
        stored = backend.protect(clean, account=account)
    except (OSError, ValueError, RuntimeError, TypeError, ImportError) as exc:
        if isinstance(backend, _KeychainBackend):
            detail = f"Не удалось записать секрет в связку ключей: {type(exc).__name__}"
        else:
            detail = f"Не удалось зашифровать секрет через DPAPI: {type(exc).__name__}"
        INTEGRATION_HEALTH.record_error("secrets_dpapi", "protect", detail)
        raise SecretProtectError(detail) from exc
    if not isinstance(stored, str) or not is_protected_secret(stored):
        detail = "Бэкенд вернул незащищённое значение"
        INTEGRATION_HEALTH.record_error("secrets_dpapi", "protect", detail)
        raise SecretProtectError(detail)
    INTEGRATION_HEALTH.record_ok("secrets_dpapi", "protect")
    return stored, True


def _unprotect_failure_message(stored: str, exc: Optional[BaseException]) -> str:
    if stored.startswith(KEYCHAIN_PREFIX):
        if exc is None:
            return "Связка ключей не включена — ссылка keychain: не читается."
        return f"Не удалось прочитать секрет из связки ключей: {type(exc).__name__}"
    if isinstance(exc, _EmptyProtectedBlob):
        return "Пустой DPAPI-блок в конфигурации."
    if exc is None:
        return "DPAPI недоступен на текущей платформе — зашифрованный ключ не может быть прочитан."
    return (
        "Не удалось расшифровать секрет DPAPI "
        f"(возможно, профиль перенесён с другого ПК): {type(exc).__name__}"
    )


def unprotect_secret(stored: str) -> Tuple[str, bool, bool]:
    """
    Расшифровывает значение из `app_config.json`.
    Возвращает `(plaintext, was_protected, failed)`.

    Ссылку `keychain:` читает только активный бэкенд. Пока связка ключей
    выключена, Security.SecItemCopyMatching не вызывается. Сырой префикс
    `dpapi:` или `keychain:` наружу не возвращается.
    """
    clean = str(stored or "").strip()
    if not clean:
        return "", False, False
    if not clean.startswith((DPAPI_PREFIX, KEYCHAIN_PREFIX)):
        return clean, False, False
    backend = _active_backend()
    if backend is None:
        INTEGRATION_HEALTH.record_error(
            "secrets_dpapi",
            "unprotect",
            _unprotect_failure_message(clean, None),
        )
        return "", True, True
    try:
        plain = backend.unprotect(clean)
    except (OSError, ValueError, RuntimeError, TypeError, ImportError, UnicodeDecodeError, binascii.Error) as exc:
        INTEGRATION_HEALTH.record_error(
            "secrets_dpapi",
            "unprotect",
            _unprotect_failure_message(clean, exc),
        )
        return "", True, True
    INTEGRATION_HEALTH.record_ok("secrets_dpapi", "unprotect")
    return plain, True, False


def protect_config_secrets(network_dict: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Возвращает копию секции `network` с зашифрованными значениями для всех `CONFIG_SECRET_KEYS`.

    Пустая строка не шифруется. Если транзакция уже видит на диске ссылку
    `keychain:<имя>`, это имя ставится в очередь `retire` и удаляется только
    после успешной записи JSON — через ``delete`` активного бэкенда, тем же
    путём, что прежняя запись при смене ключа. Логическое имя поля (`ra_api_key`)
    для этого не используется: после ротации в файле лежит `keychain:ra_api_key_<hex>`.
    """
    out = dict(network_dict)
    any_encrypted = False
    frame = _current_secret_tx()
    for key in CONFIG_SECRET_KEYS:
        val = out.get(key)
        if isinstance(val, str) and val.strip():
            protected, enc = protect_secret(val, account=key)
            out[key] = protected
            if enc:
                any_encrypted = True
            continue
        if frame is None:
            continue
        previous = frame.disk_accounts.get(key, "")
        if previous and previous not in frame.retire:
            frame.retire.append(previous)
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

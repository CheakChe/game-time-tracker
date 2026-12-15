r"""
Автозапуск Game Time Tracker при входе в систему.

На Windows — реестр HKCU (`Software\Microsoft\Windows\CurrentVersion\Run`, значение
`GameTimeTracker`) через `winreg`, без прав администратора. На macOS — пользовательский
LaunchAgent. Команда одна и та же в frozen-режиме (`PyInstaller --onedir`) и из исходников.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from launcher.launch_argv import AUTOSTART_CLI_FLAG, build_autostart_argv
from launcher.runtime import boot_log
from tracker.platform_gate import IS_MACOS, IS_WINDOWS, SUPPORTS_AUTOSTART, SUPPORTS_LOGIN_ITEM

__all__ = [
    "AUTOSTART_CLI_FLAG",
    "AUTOSTART_REG_PATH",
    "AUTOSTART_VALUE_NAME",
    "build_autostart_command",
    "get_autostart_status",
    "is_autostart_supported",
    "set_autostart_enabled",
]

AUTOSTART_REG_PATH: str = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME: str = "GameTimeTracker"


def _resolve_winreg(winreg_mod: Any = None) -> Any:
    """Возвращает модуль `winreg` (или переданный мок), либо `None` вне Windows."""
    if winreg_mod is not None:
        return winreg_mod
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        return winreg
    except ImportError:
        return None


def is_autostart_supported(winreg_mod: Any = None) -> bool:
    """Автозапуск доступен через реестр Windows или агент входа macOS.

    Переданный модуль `winreg` проверяется как раньше. Без него ответ совпадает
    с `SUPPORTS_AUTOSTART or SUPPORTS_LOGIN_ITEM`.
    """
    if winreg_mod is not None:
        return _resolve_winreg(winreg_mod) is not None
    return SUPPORTS_AUTOSTART or SUPPORTS_LOGIN_ITEM


def build_autostart_command(
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
) -> str:
    """
    Формирует безопасную командную строку запуска для `HKCU\\...\\Run`.

    - Frozen (`.exe`): `"<path>/GameTimeTracker.exe" --autostart`
    - Dev (исходники): `"<path>/pythonw.exe" "<app_dir>/launcher.pyw" --autostart`
      (если `pythonw.exe` отсутствует рядом с `sys.executable`, используется сам `sys.executable`).
    """
    parts = build_autostart_argv(frozen=frozen, executable=executable, app_dir=app_dir)
    if len(parts) == 2:
        return f'"{parts[0]}" {parts[1]}'
    return f'"{parts[0]}" "{parts[1]}" {parts[2]}'


def get_autostart_status(
    *,
    winreg_mod: Any = None,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
    agents_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Читает автозапуск: LaunchAgent на macOS, реестр HKCU Run на Windows."""
    if winreg_mod is None and IS_MACOS:
        from launcher.macos_login import get_macos_login_status

        return get_macos_login_status(
            agents_dir=agents_dir,
            frozen=frozen,
            executable=executable,
            app_dir=app_dir,
        )
    reg = _resolve_winreg(winreg_mod)
    if reg is None:
        return {
            "supported": False,
            "enabled": False,
            "command": "",
            "expected_command": "",
            "path_matches": False,
        }

    try:
        expected_cmd = build_autostart_command(frozen=frozen, executable=executable, app_dir=app_dir)
    except ValueError as exc:
        boot_log(f"[AUTOSTART] Не удалось собрать команду автозапуска: {exc}")
        expected_cmd = ""

    current_cmd = ""
    enabled = False
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, reg.KEY_READ) as key:
            val, _val_type = reg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            if isinstance(val, str) and val.strip():
                current_cmd = val.strip()
                enabled = True
    except FileNotFoundError:
        enabled = False
        current_cmd = ""
    except OSError as exc:
        boot_log(f"[AUTOSTART] Не удалось прочитать ключ реестра: {exc}")
        enabled = False
        current_cmd = ""

    path_matches = bool(enabled and expected_cmd and current_cmd.lower() == expected_cmd.lower())
    return {
        "supported": True,
        "enabled": enabled,
        "command": current_cmd,
        "expected_command": expected_cmd,
        "path_matches": path_matches,
    }


def set_autostart_enabled(
    enabled: bool,
    *,
    winreg_mod: Any = None,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
    agents_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Включает автозапуск: LaunchAgent на macOS, HKCU Run на Windows."""
    if winreg_mod is None and IS_MACOS:
        from launcher.macos_login import set_macos_login_enabled

        return set_macos_login_enabled(
            bool(enabled),
            agents_dir=agents_dir,
            frozen=frozen,
            executable=executable,
            app_dir=app_dir,
        )
    reg = _resolve_winreg(winreg_mod)
    want = bool(enabled)
    if reg is None:
        return {
            "ok": False,
            "supported": False,
            "enabled": False,
            "command": "",
            "error": "Автозапуск при старте системы поддерживается только в Windows и macOS.",
        }

    if want:
        try:
            cmd = build_autostart_command(frozen=frozen, executable=executable, app_dir=app_dir)
        except ValueError as exc:
            return {
                "ok": False,
                "supported": True,
                "enabled": False,
                "command": "",
                "error": str(exc),
            }
        try:
            with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, reg.KEY_SET_VALUE) as key:
                reg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, reg.REG_SZ, cmd)
            return {
                "ok": True,
                "supported": True,
                "enabled": True,
                "command": cmd,
            }
        except OSError as exc:
            boot_log(f"[AUTOSTART] Ошибка записи в реестр: {exc}")
            return {
                "ok": False,
                "supported": True,
                "enabled": False,
                "command": "",
                "error": f"Не удалось записать автозапуск в реестр Windows: {exc}",
            }

    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, reg.KEY_SET_VALUE) as key:
            try:
                reg.DeleteValue(key, AUTOSTART_VALUE_NAME)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    except OSError as exc:
        boot_log(f"[AUTOSTART] Ошибка удаления значения из реестра: {exc}")
        return {
            "ok": False,
            "supported": True,
            "enabled": True,
            "command": "",
            "error": f"Не удалось удалить автозапуск из реестра Windows: {exc}",
        }

    return {
        "ok": True,
        "supported": True,
        "enabled": False,
        "command": "",
    }

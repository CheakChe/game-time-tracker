r"""
Управление автозапуском Game Time Tracker при входе в Windows через реестр HKCU.

Использует только стандартную библиотеку `winreg` (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`,
значение `GameTimeTracker`), не требует прав администратора и корректно работает как в frozen-режиме
(`PyInstaller --onedir`), так и при запуске из исходников (`pythonw.exe` + `launcher.pyw`).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

from launcher.runtime import APP_DIR, IS_FROZEN, boot_log
from tracker.capture import IS_WINDOWS
from tracker.io_utils import is_unc_or_control_path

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
AUTOSTART_CLI_FLAG: str = "--autostart"


def _resolve_winreg(winreg_mod: Any = None) -> Any:
    """Возвращает модуль `winreg` (или переданный мок), либо `None` вне Windows."""
    if winreg_mod is not None:
        return winreg_mod
    if not IS_WINDOWS or sys.platform != "win32":
        return None
    try:
        import winreg
        return winreg
    except ImportError:
        return None


def is_autostart_supported(winreg_mod: Any = None) -> bool:
    """Проверяет доступность реестра Windows для управления автозапуском."""
    return _resolve_winreg(winreg_mod) is not None


def _validate_safe_command_path(raw_input: Path | str) -> Path:
    raw_str = str(raw_input)
    if not raw_str or is_unc_or_control_path(raw_str) or '"' in raw_str:
        raise ValueError(f"Небезопасный путь для команды автозапуска: {raw_str!r}")
    resolved = Path(raw_str).resolve()
    res_str = str(resolved)
    if not res_str or is_unc_or_control_path(res_str) or '"' in res_str:
        raise ValueError(f"Небезопасный путь для команды автозапуска: {res_str!r}")
    return resolved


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
    is_frozen = IS_FROZEN if frozen is None else bool(frozen)
    exe_path = _validate_safe_command_path(executable if executable is not None else sys.executable)

    if is_frozen:
        return f'"{exe_path}" {AUTOSTART_CLI_FLAG}'

    target_exe = exe_path
    if exe_path.name.lower() == "python.exe":
        cand_pythonw = exe_path.with_name("pythonw.exe")
        if cand_pythonw.is_file():
            target_exe = _validate_safe_command_path(cand_pythonw)

    root_dir = _validate_safe_command_path(app_dir if app_dir is not None else APP_DIR)
    launcher_script = _validate_safe_command_path(root_dir / "launcher.pyw")
    return f'"{target_exe}" "{launcher_script}" {AUTOSTART_CLI_FLAG}'


def get_autostart_status(
    *,
    winreg_mod: Any = None,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Читает фактическое состояние автозапуска из реестра Windows."""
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
) -> Dict[str, Any]:
    """Включает или отключает запись автозапуска в `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`."""
    reg = _resolve_winreg(winreg_mod)
    want = bool(enabled)
    if reg is None:
        return {
            "ok": False,
            "supported": False,
            "enabled": False,
            "command": "",
            "error": "Автозапуск при старте системы поддерживается только в Windows.",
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

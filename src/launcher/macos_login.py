"""Автозапуск на macOS через пользовательский LaunchAgent.

Аналог записи HKCU Run: файл в ~/Library/LaunchAgents, без прав администратора.
Запись срабатывает при следующем входе. Тесты передают свой каталог и не трогают launchctl.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from launcher.launch_argv import build_autostart_argv
from launcher.runtime import boot_log
from tracker.io_utils import atomic_write_bytes, read_bytes_bounded

__all__ = [
    "LOGIN_AGENT_LABEL",
    "get_macos_login_status",
    "login_program_arguments",
    "set_macos_login_enabled",
]

LOGIN_AGENT_LABEL: str = "com.gametimetracker.launcher"
_PLIST_MAX_BYTES: int = 65_536


def _agents_dir(agents_dir: Optional[Path]) -> Path:
    if agents_dir is not None:
        return Path(agents_dir)
    return Path.home() / "Library" / "LaunchAgents"


def _plist_path(agents_dir: Path) -> Path:
    return agents_dir / f"{LOGIN_AGENT_LABEL}.plist"


def _is_live_agents_dir(agents_dir: Path) -> bool:
    try:
        return agents_dir.resolve() == (Path.home() / "Library" / "LaunchAgents").resolve()
    except OSError:
        return False


def login_program_arguments(
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
) -> List[str]:
    """Аргументы LaunchAgent: frozen-бинарник или интерпретатор и launcher.pyw, плюс --autostart."""
    return build_autostart_argv(frozen=frozen, executable=executable, app_dir=app_dir)


def _read_plist(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        raw = read_bytes_bounded(path, _PLIST_MAX_BYTES)
        data = plistlib.loads(raw)
    except (OSError, ValueError, plistlib.InvalidFileException, TypeError) as exc:
        boot_log(f"[LOGIN] Не удалось прочитать {path.name}: {type(exc).__name__}")
        return None
    if not isinstance(data, dict):
        return None
    return data


def _arguments_of(data: Dict[str, Any]) -> List[str]:
    raw = data.get("ProgramArguments")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def get_macos_login_status(
    *,
    agents_dir: Optional[Path] = None,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Читает LaunchAgent. supported=True на macOS, даже если файла ещё нет."""
    folder = _agents_dir(agents_dir)
    try:
        expected = login_program_arguments(frozen=frozen, executable=executable, app_dir=app_dir)
    except ValueError as exc:
        boot_log(f"[LOGIN] Не удалось собрать команду автозапуска: {exc}")
        expected = []
    data = _read_plist(_plist_path(folder))
    current = _arguments_of(data) if data else []
    enabled = bool(data and data.get("Label") == LOGIN_AGENT_LABEL and current)
    path_matches = bool(enabled and expected and current == expected)
    return {
        "supported": True,
        "enabled": enabled,
        "command": " ".join(current),
        "expected_command": " ".join(expected),
        "path_matches": path_matches,
    }


def _bootout_live_agent(folder: Path) -> None:
    if not _is_live_agents_dir(folder):
        return
    target = f"gui/{os.getuid()}/{LOGIN_AGENT_LABEL}"
    try:
        subprocess.run(
            ["launchctl", "bootout", target],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        boot_log(f"[LOGIN] launchctl bootout не выполнен: {type(exc).__name__}")


def set_macos_login_enabled(
    enabled: bool,
    *,
    agents_dir: Optional[Path] = None,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Кладёт или удаляет plist. launchctl вызывается только для настоящего каталога LaunchAgents."""
    folder = _agents_dir(agents_dir)
    path = _plist_path(folder)
    if not enabled:
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
        except OSError as exc:
            boot_log(f"[LOGIN] Не удалось удалить агент входа: {exc}")
            return {
                "ok": False,
                "supported": True,
                "enabled": True,
                "command": "",
                "error": f"Не удалось удалить автозапуск из реестра Windows: {exc}",
            }
        _bootout_live_agent(folder)
        return {"ok": True, "supported": True, "enabled": False, "command": ""}

    try:
        arguments = login_program_arguments(frozen=frozen, executable=executable, app_dir=app_dir)
    except ValueError as exc:
        return {
            "ok": False,
            "supported": True,
            "enabled": False,
            "command": "",
            "error": str(exc),
        }
    payload = {
        "Label": LOGIN_AGENT_LABEL,
        "ProgramArguments": arguments,
        "RunAtLoad": True,
        "LimitLoadToSessionType": "Aqua",
    }
    try:
        atomic_write_bytes(path, plistlib.dumps(payload, sort_keys=False))
    except (OSError, TypeError, ValueError) as exc:
        boot_log(f"[LOGIN] Не удалось записать агент входа: {exc}")
        return {
            "ok": False,
            "supported": True,
            "enabled": False,
            "command": "",
            "error": f"Не удалось записать автозапуск в реестр Windows: {exc}",
        }
    return {
        "ok": True,
        "supported": True,
        "enabled": True,
        "command": " ".join(arguments),
    }

"""Старт установленной игры по URI или локальному пути (слой library)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from tracker.io_utils import has_symlink_in_path
from tracker.platform_gate import IS_MACOS, IS_WINDOWS

from .models import GameMeta, is_safe_launch_uri, is_safe_local_dir_path, is_safe_local_executable_path
from .scanners.fs_probe import is_macos_app_bundle

__all__ = [
    "format_launch_os_error",
    "launch_exe_elevated",
    "start_game_process",
]


def format_launch_os_error(exc: OSError) -> str:
    """Преобразует системные ошибки запуска (включая WinError 740/1223/5) в понятное русское сообщение."""
    winerr = getattr(exc, "winerror", None)
    if winerr == 740:
        return "Для запуска игры требуются права администратора. Подтвердите запрос UAC или запустите Game Time Tracker от имени администратора."
    if winerr == 1223:
        return "Запуск отменён: игра требует прав администратора (запрос UAC отклонён)."
    if winerr == 5 or isinstance(exc, PermissionError):
        return "Нет доступа к файлу игры. Проверьте права доступа или запустите Game Time Tracker от имени администратора."
    if winerr == 2 or isinstance(exc, FileNotFoundError):
        return "Исполняемый файл или обработчик запуска не найден."
    detail = str(getattr(exc, "strerror", "") or exc).strip()
    detail = re.sub(r"^\[(?:WinError|Errno)\s+\d+\]\s*", "", detail).strip()
    return f"Не удалось запустить игру: {detail}" if detail else "Не удалось запустить игру."


def launch_exe_elevated(exe_path: str, args: List[str], cwd: str) -> Tuple[bool, str]:
    """Запускает локальный .exe через Windows UAC (ShellExecuteW 'runas') при WinError 740."""
    try:
        import ctypes

        params_str = subprocess.list2cmdline(args) if args else ""
        ret = int(ctypes.windll.shell32.ShellExecuteW(None, "runas", exe_path, params_str, cwd, 1))
        if ret > 32:
            return True, ""
        last_err = int(ctypes.windll.kernel32.GetLastError()) if hasattr(ctypes.windll, "kernel32") else 0
        if ret == 5 or last_err == 1223:
            return False, "Запуск отменён: игра требует прав администратора (запрос UAC отклонён)."
        return False, "Для запуска игры требуются права администратора. Подтвердите запрос UAC или запустите Game Time Tracker от имени администратора."
    except OSError as exc:
        return False, format_launch_os_error(exc)


def start_game_process(
    meta: GameMeta,
    *,
    elevated_launcher: Optional[Callable[[str, List[str], str], Tuple[bool, str]]] = None,
) -> Tuple[bool, str]:
    """Запускает URI или файл. last_played не пишет: это делает библиотека после успеха."""
    elevated = False
    if meta.launch_uri:
        if not is_safe_launch_uri(meta.launch_uri):
            return False, f"Недопустимый URI запуска (разрешены только игровые схемы, например steam://): {meta.launch_uri}"
        if IS_WINDOWS:
            os.startfile(meta.launch_uri)  # type: ignore[attr-defined]
        elif IS_MACOS:
            subprocess.Popen(["open", meta.launch_uri])
        else:
            return False, f"URI-запуск ({meta.launch_uri}) на этой системе недоступен."
    elif meta.executable_path:
        if not is_safe_local_executable_path(meta.executable_path):
            return False, (
                "Небезопасный путь к исполняемому файлу "
                f"(UNC, скрипты и системные интерпретаторы запрещены): {meta.executable_path}"
            )
        exe_p = Path(meta.executable_path)
        if has_symlink_in_path(exe_p):
            return False, f"Символическая ссылка в пути к исполняемому файлу запрещена: {meta.executable_path}"
        parsed_args: List[str] = []
        if meta.launch_args.strip():
            try:
                parsed_args = [
                    a[1:-1] if (len(a) >= 2 and a[0] == a[-1] and a[0] in ('"', "'")) else a
                    for a in shlex.split(meta.launch_args.strip(), posix=False)
                ]
            except ValueError:
                parsed_args = meta.launch_args.strip().split()
        if exe_p.is_file():
            cmd = [str(exe_p), *parsed_args]
            safe_idir = (
                meta.install_dir
                if (
                    meta.install_dir
                    and is_safe_local_dir_path(meta.install_dir)
                    and not has_symlink_in_path(Path(meta.install_dir))
                    and Path(meta.install_dir).is_dir()
                )
                else ""
            )
            cwd = safe_idir or str(Path(meta.executable_path).parent)
            try:
                subprocess.Popen(cmd, cwd=cwd)
            except OSError as popen_err:
                if IS_WINDOWS and getattr(popen_err, "winerror", None) == 740:
                    uac_fn = elevated_launcher or launch_exe_elevated
                    ok_el, msg_el = uac_fn(str(exe_p), parsed_args, cwd)
                    if not ok_el:
                        return False, msg_el
                    elevated = True
                else:
                    raise
        elif IS_MACOS and is_macos_app_bundle(exe_p):
            # resolve(): путь с «/», затем --args, затем shlex (posix=False).
            # -g/-n после --args open не забирает себе.
            cmd = ["open", str(exe_p.resolve())]
            if parsed_args:
                cmd.append("--args")
                cmd.extend(parsed_args)
            subprocess.Popen(cmd)
        else:
            return False, f"Исполняемый файл не найден: {meta.executable_path}"
    else:
        return False, (
            "Не указан путь к исполняемому файлу или URI запуска. "
            "Укажите исполняемый файл в настройках игры."
        )
    if elevated:
        return True, f"Запускаю «{meta.title}» (от имени администратора)..."
    return True, f"Запускаю «{meta.title}»..."

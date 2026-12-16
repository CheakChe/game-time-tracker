"""Старт установленной игры по URI или локальному пути (слой library)."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import List, Tuple

from tracker.io_utils import has_symlink_in_path
from tracker.platform_gate import IS_MACOS, IS_WINDOWS

from .models import GameMeta, is_safe_launch_uri, is_safe_local_dir_path, is_safe_local_executable_path
from .scanners.fs_probe import is_macos_app_bundle

__all__ = [
    "start_game_process",
]


def start_game_process(meta: GameMeta) -> Tuple[bool, str]:
    """Запускает URI или файл. last_played не пишет: это делает библиотека после успеха."""
    if meta.launch_uri:
        if not is_safe_launch_uri(meta.launch_uri):
            return False, f"Недопустимый URI запуска (разрешены только игровые схемы, например steam://): {meta.launch_uri}"
        if IS_WINDOWS:
            os.startfile(meta.launch_uri)  # type: ignore[attr-defined]
        elif IS_MACOS:
            subprocess.Popen(["open", meta.launch_uri])
        else:
            return False, f"URI-запуск ({meta.launch_uri}) поддерживается только на Windows и macOS."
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
            subprocess.Popen(cmd, cwd=cwd)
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
    return True, f"Запускаю «{meta.title}»..."

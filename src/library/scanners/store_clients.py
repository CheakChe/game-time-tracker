"""Имена процессов клиентов Minecraft и Horizon (слой library).

Это не общий обход ФС и не чтение PE. Jar в корне папки версии — процесс
Minecraft, отдельный файл с «client» в имени — клиент Horizon. Проверку,
что файл является Mach-O, выполняет вызывающий код.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Tuple

from tracker.io_utils import has_symlink_in_path

__all__ = [
    "_loose_client_names",
    "_version_jar_names",
]


def _version_jar_names(install_dir: Path) -> List[str]:
    """Jar версии Minecraft в корне папки версии, без библиотек из подкаталогов."""
    if not install_dir.is_dir() or install_dir.is_symlink() or has_symlink_in_path(install_dir):
        return []
    folder = install_dir.name.lower()
    found: List[str] = []
    try:
        entries = list(install_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or entry.is_symlink() or entry.suffix.lower() != ".jar":
            continue
        stem = entry.stem.lower()
        if stem in {folder, "client", "minecraft"}:
            found.append(entry.name)
    return found[:4]


def _loose_client_names(
    install_dir: Path,
    helper_tokens: Tuple[str, ...],
    is_macho_file: Callable[[Path], bool],
) -> List[str]:
    """Отдельный Mach-O с «client» в имени рядом с папкой версии (клиент Horizon)."""
    if not install_dir.is_dir() or install_dir.is_symlink() or has_symlink_in_path(install_dir):
        return []
    found: List[str] = []
    try:
        entries = list(install_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        low = entry.name.lower()
        if "client" not in low or any(tok in low for tok in helper_tokens):
            continue
        if not entry.is_file() or entry.is_symlink() or not is_macho_file(entry):
            continue
        found.append(entry.name)
    return found[:2]

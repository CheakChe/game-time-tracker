"""Общий протокол и базовые утилиты локальных сканеров игр (слой library)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import List, Optional, Protocol, runtime_checkable

from tracker.io_utils import has_symlink_in_path, is_unc_or_control_path, read_text_bounded
from tracker.platform_gate import IS_MACOS, IS_WINDOWS
from ..models import ScannedGame

__all__ = [
    "StoreScannerProtocol",
    "IGNORED_EXE_TOKENS",
    "IGNORED_DIRS",
    "_clean_fs_path",
    "_env_dir",
    "_safe_dir",
    "_safe_file",
    "_first_existing_file",
    "_read_text_bounded",
    "_read_reg_str",
    "find_steam_roots",
    "_find_steam_roots",
    "find_gog_galaxy_db",
    "normalize_title_key",
    "_normalize_title_key",
]


@runtime_checkable
class StoreScannerProtocol(Protocol):
    """Единый протокол локального сканера магазина игр."""

    store_id: str

    def scan(self) -> List[ScannedGame]:
        """Возвращает список обнаруженных установленных игр."""
        ...


def _read_text_bounded(path: Path, max_bytes: int = 65536, encoding: str = "utf-8") -> str:
    """Читает текстовый файл с проверкой симлинков и ограничением размера через tracker.io_utils."""
    if has_symlink_in_path(path):
        raise OSError(f"Символическая ссылка запрещена: {path}")
    return read_text_bounded(path, max_bytes=max_bytes, encodings=(encoding,), errors="ignore")


def _safe_dir(path: Path) -> bool:
    """Каталог существует, не является симлинком и не лежит за симлинком."""
    try:
        return path.is_dir() and not path.is_symlink() and not has_symlink_in_path(path)
    except OSError:
        return False


def _safe_file(path: Path) -> bool:
    """Файл существует, не является симлинком и не лежит за симлинком."""
    try:
        return path.is_file() and not path.is_symlink() and not has_symlink_in_path(path)
    except OSError:
        return False


def _first_existing_file(candidates: List[Path]) -> str:
    """Первый безопасный файл из списка кандидатов, иначе пустая строка."""
    for path in candidates:
        if _safe_file(path):
            return str(path)
    return ""


def _env_dir(name: str) -> str:
    """Каталог из переменной окружения. Пустое значение, UNC и управляющие символы отбрасываются."""
    raw = os.environ.get(name, "").strip()
    if is_unc_or_control_path(raw):
        return ""
    return raw


def _clean_fs_path(p_str: str) -> str:
    """Убирает кавычки и отклоняет UNC-пути и управляющие символы."""
    cleaned = str(p_str or "").strip().strip('"').strip("'").strip()
    if not cleaned or is_unc_or_control_path(cleaned):
        return ""
    return cleaned


def _read_reg_str(hive: int, subkey: str, value_name: str) -> Optional[str]:
    """Безопасно читает строковое значение из реестра Windows."""
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        with winreg.OpenKey(hive, subkey) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return str(val) if val else None
    except OSError:
        return None


def find_steam_roots(steam_root_override: Optional[Path] = None) -> List[Path]:
    """Возвращает список найденных корневых папок клиента Steam."""
    roots: List[Path] = []
    if steam_root_override is not None:
        if steam_root_override.exists():
            roots.append(steam_root_override)
        return roots
    if IS_WINDOWS:
        try:
            import winreg
            for hive, subkey, val_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                val = _read_reg_str(hive, subkey, val_name)
                if val:
                    p = Path(val)
                    if p.exists() and p not in roots:
                        roots.append(p)
                    break
        except ImportError:
            pass
        for fallback in (Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")):
            if fallback.exists() and fallback not in roots:
                roots.append(fallback)
    if IS_MACOS:
        mac_root = Path.home() / "Library" / "Application Support" / "Steam"
        if mac_root.is_dir() and mac_root not in roots:
            roots.append(mac_root)
    return roots


_find_steam_roots = find_steam_roots


def find_gog_galaxy_db(db_path_override: Optional[Path] = None) -> List[Path]:
    """Возвращает список кандидатов пути к локальной SQLite-базе GOG Galaxy 2.0 (galaxy-2.0.db)."""
    candidates: List[Path] = []
    if db_path_override is not None:
        candidates.append(db_path_override)
        return candidates
    prog_data = os.environ.get("PROGRAMDATA")
    if prog_data:
        candidates.append(Path(prog_data) / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db")
    default_db = Path(r"C:\ProgramData\GOG.com\Galaxy\storage\galaxy-2.0.db")
    if default_db not in candidates:
        candidates.append(default_db)
    if IS_MACOS:
        home_db = Path.home() / "Library" / "Application Support" / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db"
        shared_variants = (
            Path("/Users/Shared/GOG.com/Galaxy/storage/galaxy-2.0.db"),
            Path("/Users/Shared/GOG.com/Galaxy/Storage/galaxy-2.0.db"),
        )
        for mac_db in (home_db, *shared_variants):
            if mac_db not in candidates:
                candidates.append(mac_db)
    return candidates


IGNORED_EXE_TOKENS = (
    "unins",
    "setup",
    "redist",
    "vcredist",
    "dxsetup",
    "crash",
    "reporter",
    "unitycrashhandler",
    "ue4prereq",
    "ueprereq",
    "easyanticheat",
    "battleye",
    "vc_redist",
    "dotnet",
    "directx",
    "physx",
    "updater",
    "patcher",
    "helper",
    "webhelper",
    "cefprocess",
    "activation",
    "cleanup",
    "configtool",
)

IGNORED_DIRS = {
    "_commonredist",
    "redist",
    "directx",
    "__installer",
    "support",
    "prerequisites",
    "easyanticheat",
    "battleye",
    "crashreportclient",
    "engine",
}



def normalize_title_key(name: str) -> str:
    """Нормализует название игры для нечёткого сопоставления (только буквы и цифры)."""
    return re.sub(r"[^a-zа-я0-9]+", "", (name or "").lower())


_normalize_title_key = normalize_title_key



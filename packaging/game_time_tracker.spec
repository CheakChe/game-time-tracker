# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller спецификация для портативной сборки Game Time Tracker (--onedir).

Запуск через единый скрипт:
    python packaging/build_release.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
UI_DIR = SRC_DIR / "ui"
ENTRY_SCRIPT = ROOT / "packaging" / "pyinstaller_entry.py"


def _find_icon(filename: str) -> Path | None:
    for cand in (ROOT / "assets" / filename, ROOT / filename):
        if cand.is_file():
            return cand
    return None


def _safe_collect_all(pkg_name: str):
    try:
        return collect_all(pkg_name)
    except Exception:
        return [], [], []


def _safe_collect_submodules(pkg_name: str, *, exclude_prefixes: tuple[str, ...] = ()):
    try:
        return collect_submodules(
            pkg_name,
            filter=lambda name: not any(name == p or name.startswith(p + ".") for p in exclude_prefixes),
        )
    except Exception:
        return []


datas: list[tuple[str, str]] = [
    (str(UI_DIR), "src/ui"),
]
binaries: list[tuple[str, str]] = []
hiddenimports: list[str] = [
    "winrt.runtime",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.globalization",
    "winrt.windows.graphics.imaging",
    "winrt.windows.media.ocr",
    "winrt.windows.storage.streams",
]

ico_path = _find_icon("app_icon.ico")
png_path = _find_icon("app_icon.png")
if ico_path is not None:
    datas.append((str(ico_path), "."))
if png_path is not None:
    datas.append((str(png_path), "."))
if (ROOT / "master_prompt.md").is_file():
    datas.append((str(ROOT / "master_prompt.md"), "."))

for pkg in ("webview", "pythonnet", "clr_loader", "dxcam", "winrt"):
    p_datas, p_bins, p_hidden = _safe_collect_all(pkg)
    datas.extend(p_datas)
    binaries.extend(p_bins)
    hiddenimports.extend(p_hidden)

for local_pkg in ("tracker", "library", "launcher"):
    hiddenimports.extend(_safe_collect_submodules(local_pkg))

hiddenimports.extend(_safe_collect_submodules("comtypes", exclude_prefixes=("comtypes.test",)))

# Дедупликация hiddenimports с сохранением порядка
hiddenimports = list(dict.fromkeys(hiddenimports))

excludes = [
    "IPython",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "comtypes.test",
    "matplotlib",
    "pandas",
    "pytest",
    "scipy",
    "test",
    "tkinter",
    "unittest",
]

version_file_env = os.environ.get("GTT_VERSION_FILE", "").strip()
version_file = version_file_env if version_file_env and Path(version_file_env).is_file() else None

a = Analysis(  # noqa: F821
    [str(ENTRY_SCRIPT)],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GameTimeTracker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ico_path) if ico_path is not None else None,
    version=version_file,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GameTimeTracker",
)

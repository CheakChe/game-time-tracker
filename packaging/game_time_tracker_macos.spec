# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller-спецификация macOS .app (Cocoa / pywebview, без WinRT, DXGI и OpenCV).

Запуск:
    python packaging/build_macos_dmg.py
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
from launcher.main import macos_runtime_module_names  # noqa: E402

UI_DIR = SRC_DIR / "ui"
ENTRY_SCRIPT = ROOT / "packaging" / "pyinstaller_entry.py"


def _find_icon(filename: str) -> Path | None:
    for cand in (ROOT / "build" / filename, ROOT / "assets" / filename, ROOT / filename):
        if cand.is_file():
            return cand
    return None


# Тот же набор, что `--self-check`. Без них .app собирается, но окно, связка ключей,
# простой, строка меню и геймпад молча не работают. Сбой collect_all здесь не глотается.
_REQUIRED_COLLECT = frozenset(macos_runtime_module_names())


def _safe_collect_all(pkg_name: str):
    try:
        return collect_all(pkg_name)
    except Exception:
        if pkg_name in _REQUIRED_COLLECT:
            raise
        return [], [], []


def _safe_collect_submodules(pkg_name: str):
    try:
        return collect_submodules(pkg_name)
    except Exception:
        return []


datas: list[tuple[str, str]] = [
    (str(UI_DIR), "src/ui"),
]
binaries: list[tuple[str, str]] = []
hiddenimports: list[str] = []

png_path = _find_icon("app_icon.png")
icns_path = _find_icon("GameTimeTracker.icns")
if png_path is not None:
    datas.append((str(png_path), "."))
if (ROOT / "master_prompt.md").is_file():
    datas.append((str(ROOT / "master_prompt.md"), "."))

for pkg in (
    "webview",
    "numpy",
    "PIL",
    "psutil",
    *macos_runtime_module_names(),
):
    p_datas, p_bins, p_hidden = _safe_collect_all(pkg)
    datas.extend(p_datas)
    binaries.extend(p_bins)
    hiddenimports.extend(p_hidden)

for local_pkg in ("tracker", "library", "launcher"):
    hiddenimports.extend(_safe_collect_submodules(local_pkg))

hiddenimports = list(dict.fromkeys(hiddenimports))

excludes = [
    "cv2",
    "IPython",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "clr",
    "clr_loader",
    "comtypes",
    "dxcam",
    "matplotlib",
    "pandas",
    "pythonnet",
    "pytest",
    "scipy",
    "test",
    "tkinter",
    "unittest",
    "winrt",
]

version = os.environ.get("GTT_MARKETING_VERSION", "1.1.0").strip() or "1.1.0"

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
    icon=str(icns_path) if icns_path is not None else None,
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

app = BUNDLE(  # noqa: F821
    coll,
    name="GameTimeTracker.app",
    icon=str(icns_path) if icns_path is not None else None,
    bundle_identifier="com.gametimetracker.launcher",
    version=version,
    info_plist={
        "CFBundleName": "Game Time Tracker",
        "CFBundleDisplayName": "Game Time Tracker",
        "CFBundleIdentifier": "com.gametimetracker.launcher",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "11.0",
    },
)

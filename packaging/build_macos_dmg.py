"""
Сборка macOS DMG: PyInstaller .app + образ диска, который можно скачать.

    python packaging/build_macos_dmg.py
    python packaging/build_macos_dmg.py --version v1.1.0
    python packaging/build_macos_dmg.py --check-version-only --version v1.1.0

На выходе:
    dist/GameTimeTracker-vX.Y.Z-macos-<arch>.dmg
    dist/SHA256SUMS-macos.txt

Приложение не подписывается сертификатом Apple Developer и не нотаризуется.
Скачанный DMG Gatekeeper откроет через «Открыть» в контекстном меню.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

__all__ = ["build_icns", "create_dmg", "main"]

ROOT_DIR = Path(__file__).resolve().parent.parent
PACKAGING_DIR = Path(__file__).resolve().parent
SPEC_PATH = PACKAGING_DIR / "game_time_tracker_macos.spec"
BUILD_DIR = ROOT_DIR / "build"
DIST_DIR = ROOT_DIR / "dist"
APP_NAME = "GameTimeTracker"
ICON_SIZES = (
    (16, "icon_16x16.png"),
    (32, "icon_16x16@2x.png"),
    (32, "icon_32x32.png"),
    (64, "icon_32x32@2x.png"),
    (128, "icon_128x128.png"),
    (256, "icon_128x128@2x.png"),
    (256, "icon_256x256.png"),
    (512, "icon_256x256@2x.png"),
    (512, "icon_512x512.png"),
    (1024, "icon_512x512@2x.png"),
)


def _load_build_release():
    path = PACKAGING_DIR / "build_release.py"
    spec = importlib.util.spec_from_file_location("_gtt_build_release", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Не удалось загрузить {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_icns(png_path: Path, icns_path: Path) -> Path:
    """Собирает .icns из PNG через sips и iconutil."""
    if not png_path.is_file():
        raise FileNotFoundError(f"Нет исходной иконки: {png_path}")
    iconset = icns_path.with_suffix(".iconset")
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)
    try:
        for size, name in ICON_SIZES:
            subprocess.run(
                ["sips", "-z", str(size), str(size), str(png_path), "--out", str(iconset / name)],
                check=True,
                capture_output=True,
                text=True,
            )
        icns_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    finally:
        if iconset.exists():
            shutil.rmtree(iconset)
    return icns_path


def _codesign_adhoc(app_path: Path) -> None:
    """Ad-hoc подпись, чтобы бандл был цельным. Это не нотаризация Apple.

    Ненулевой код останавливает сборку: иначе DMG уезжает с неподписанным .app.
    """
    proc = subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", str(app_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return
    detail = (proc.stderr or proc.stdout or "").strip()
    if detail:
        print(detail, file=sys.stderr)
    raise RuntimeError(
        f"Ad-hoc подпись не удалась (код {proc.returncode}): {app_path}"
        + (f" — {detail}" if detail else "")
    )


def create_dmg(app_path: Path, dmg_path: Path) -> Path:
    """Кладёт .app и ссылку на /Applications в сжатый UDZO-образ (атомарная замена)."""
    if not app_path.is_dir():
        raise FileNotFoundError(f"Нет собранного приложения: {app_path}")
    dmg_path.parent.mkdir(parents=True, exist_ok=True)
    staging = BUILD_DIR / "dmg-root"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    staged_app = staging / app_path.name
    shutil.copytree(app_path, staged_app, symlinks=True)
    _codesign_adhoc(staged_app)
    applications_link = staging / "Applications"
    if applications_link.exists() or applications_link.is_symlink():
        applications_link.unlink()
    applications_link.symlink_to("/Applications")
    tmp_dmg = dmg_path.with_name(f"{dmg_path.stem}.tmp{dmg_path.suffix}")
    if tmp_dmg.exists():
        tmp_dmg.unlink()
    try:
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                "Game Time Tracker",
                "-srcfolder",
                str(staging),
                "-ov",
                "-format",
                "UDZO",
                str(tmp_dmg),
            ],
            check=True,
        )
        os.replace(tmp_dmg, dmg_path)
    finally:
        if tmp_dmg.exists():
            tmp_dmg.unlink()
    return dmg_path


def _run_self_check(app_path: Path) -> None:
    binary = app_path / "Contents" / "MacOS" / APP_NAME
    if not binary.is_file():
        raise FileNotFoundError(f"Нет исполняемого файла приложения: {binary}")
    with tempfile.TemporaryDirectory(prefix="gtt-macos-selfcheck-") as tmp:
        env = os.environ.copy()
        env["GTT_APP_DIR"] = tmp
        print(f"[build_macos_dmg] Smoke-тест: {binary} --self-check")
        proc = subprocess.run(
            [str(binary), "--self-check"],
            cwd=str(app_path),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"Smoke-тест --self-check завершился с кодом {proc.returncode}")


def _host_is_macos() -> bool:
    """Та же проверка, что в приложении: `IS_MACOS` из `platform_gate`."""
    src = str(ROOT_DIR / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from tracker.platform_gate import IS_MACOS

    return IS_MACOS


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(description="Сборка macOS DMG Game Time Tracker.")
    parser.add_argument("--version", default="", help="Ожидаемая версия или тег (например, v1.1.0).")
    parser.add_argument(
        "--check-version-only",
        action="store_true",
        help="Только проверить согласованность версий и выйти.",
    )
    parser.add_argument("--skip-self-check", action="store_true", help="Не запускать GameTimeTracker.app --self-check.")
    args = parser.parse_args(argv)

    release = _load_build_release()
    version_str, _ver_tuple = release.verify_versions(args.version or None)
    print(f"[build_macos_dmg] Версия проверена: {version_str}")
    if args.check_version_only:
        return 0

    if not _host_is_macos():
        print("[build_macos_dmg] DMG собирается только на macOS.", file=sys.stderr)
        return 2

    arch = platform.machine() or "unknown"
    print(f"[build_macos_dmg] Версия {version_str}, архитектура {arch}")

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    png_path = ROOT_DIR / "app_icon.png"
    icns_path = BUILD_DIR / "GameTimeTracker.icns"
    if png_path.is_file():
        build_icns(png_path, icns_path)
        print(f"[build_macos_dmg] Иконка: {icns_path}")

    env = os.environ.copy()
    env["GTT_MARKETING_VERSION"] = version_str
    src_path = str(ROOT_DIR / "src")
    prev_pypath = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{prev_pypath}" if prev_pypath else src_path

    cmd = [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", str(SPEC_PATH)]
    print(f"[build_macos_dmg] Запуск PyInstaller: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, check=True)

    app_path = DIST_DIR / f"{APP_NAME}.app"
    if not app_path.is_dir():
        raise FileNotFoundError(f"PyInstaller не создал {app_path}")

    _codesign_adhoc(app_path)
    if not args.skip_self_check:
        _run_self_check(app_path)

    dmg_name = f"{APP_NAME}-v{version_str}-macos-{arch}.dmg"
    dmg_path = DIST_DIR / dmg_name
    create_dmg(app_path, dmg_path)
    sha256_hex = release.compute_sha256(dmg_path)
    sums_path = DIST_DIR / "SHA256SUMS-macos.txt"
    sums_path.write_text(f"{sha256_hex}  {dmg_name}\n", encoding="utf-8")
    size_mb = dmg_path.stat().st_size / (1024 * 1024)
    print(f"[build_macos_dmg] Готово: {dmg_path} ({size_mb:.1f} МБ)")
    print(f"[build_macos_dmg] SHA-256: {sha256_hex}")
    print("[build_macos_dmg] Откройте DMG и перетащите Game Time Tracker в Программы.")
    print("[build_macos_dmg] Первый запуск скачанного файла: правый клик по приложению → Открыть.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
Единый скрипт сборки портативного Windows-релиза Game Time Tracker (--onedir -> .zip + SHA256SUMS.txt).

Используется одинаково локально и в GitHub Actions:
    python packaging/build_release.py
    python packaging/build_release.py --version 1.0.0
    python packaging/build_release.py --check-version-only --version v1.0.0
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path
from typing import Tuple

__all__ = [
    "DIST_APP_NAME",
    "FORBIDDEN_RUNTIME_ENTRIES",
    "ROOT_DIR",
    "SPEC_PATH",
    "assert_no_runtime_artifacts",
    "build_portable_zip",
    "compute_sha256",
    "parse_semver",
    "read_pyproject_version",
    "read_runtime_version",
    "render_version_info",
    "verify_versions",
    "main",
]

ROOT_DIR = Path(__file__).resolve().parent.parent
RUNTIME_PATH = ROOT_DIR / "src" / "launcher" / "runtime.py"
PYPROJECT_PATH = ROOT_DIR / "pyproject.toml"
SPEC_PATH = ROOT_DIR / "packaging" / "game_time_tracker.spec"
BUILD_DIR = ROOT_DIR / "build"
DIST_DIR = ROOT_DIR / "dist"
DIST_APP_NAME = "GameTimeTracker"
FORBIDDEN_RUNTIME_ENTRIES = frozenset({"logs", "games", "app_config.json"})

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")


def parse_semver(raw: str) -> Tuple[str, Tuple[int, int, int, int]]:
    """Нормализует SemVer-строку (с опциональным префиксом 'v') и возвращает (clean_ver, (maj, min, pat, 0))."""
    cleaned = str(raw or "").strip()
    match = _SEMVER_RE.match(cleaned)
    if not match:
        raise ValueError(f"Некорректный формат версии SemVer: {raw!r} (ожидается X.Y.Z или vX.Y.Z)")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    norm = cleaned[1:] if cleaned.startswith("v") else cleaned
    return norm, (major, minor, patch, 0)


def read_pyproject_version(pyproject_path: Path = PYPROJECT_PATH) -> str:
    """Читает версию проекта из pyproject.toml."""
    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)
    version = str(((data.get("project") or {}).get("version")) or "").strip()
    if not version:
        raise ValueError(f"Поле [project].version не найдено в {pyproject_path}")
    return version


def read_runtime_version(runtime_path: Path = RUNTIME_PATH) -> str:
    """Читает APP_VERSION из src/launcher/runtime.py через AST (без импорта runtime-зависимостей)."""
    tree = ast.parse(runtime_path.read_text(encoding="utf-8"), filename=str(runtime_path))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "APP_VERSION":
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value.strip()
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "APP_VERSION":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value.strip()
    raise ValueError(f"Константа APP_VERSION не найдена в {runtime_path}")


def verify_versions(expected_tag_or_version: str | None = None) -> Tuple[str, Tuple[int, int, int, int]]:
    """Проверяет согласованность версий между pyproject.toml, launcher.runtime.APP_VERSION и тегом."""
    pyproj_ver, ver_tuple = parse_semver(read_pyproject_version())
    runtime_ver, _ = parse_semver(read_runtime_version())
    if pyproj_ver != runtime_ver:
        raise ValueError(
            f"Рассинхрон версий: pyproject.toml={pyproj_ver!r} != src/launcher/runtime.py APP_VERSION={runtime_ver!r}"
        )
    if expected_tag_or_version:
        expected_ver, _ = parse_semver(expected_tag_or_version)
        if expected_ver != pyproj_ver:
            raise ValueError(
                f"Версия тега/параметра ({expected_ver!r}) не совпадает с версией проекта ({pyproj_ver!r})"
            )
    return pyproj_ver, ver_tuple


def render_version_info(version_str: str, ver_tuple: Tuple[int, int, int, int]) -> str:
    """Генерирует текст PyInstaller VSVersionInfo для PE-ресурсов Windows .exe."""
    v0, v1, v2, v3 = ver_tuple
    return (
        "# UTF-8\n"
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers=({v0}, {v1}, {v2}, {v3}),\n"
        f"    prodvers=({v0}, {v1}, {v2}, {v3}),\n"
        "    mask=0x3F,\n"
        "    flags=0x0,\n"
        "    OS=0x40004,\n"
        "    fileType=0x1,\n"
        "    subtype=0x0,\n"
        "    date=(0, 0),\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([\n"
        "      StringTable(\n"
        "        '040904B0',\n"
        "        [\n"
        "          StringStruct('CompanyName', 'Game Time Tracker'),\n"
        "          StringStruct('FileDescription', 'Game Time Tracker — Portable Desktop Launcher'),\n"
        f"          StringStruct('FileVersion', '{version_str}'),\n"
        "          StringStruct('InternalName', 'GameTimeTracker'),\n"
        "          StringStruct('OriginalFilename', 'GameTimeTracker.exe'),\n"
        "          StringStruct('ProductName', 'Game Time Tracker'),\n"
        f"          StringStruct('ProductVersion', '{version_str}'),\n"
        "        ],\n"
        "      )\n"
        "    ]),\n"
        "    VarFileInfo([VarStruct('Translation', [1033, 1200])]),\n"
        "  ],\n"
        ")\n"
    )


def compute_sha256(file_path: Path) -> str:
    """Вычисляет SHA-256 хэш файла потоково."""
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def assert_no_runtime_artifacts(app_dir: Path) -> None:
    """Проверяет, что в каталоге сборки нет пользовательских/runtime-артефактов (logs, games, app_config.json)."""
    found = sorted(
        entry.name for entry in app_dir.iterdir()
        if entry.name.lower() in FORBIDDEN_RUNTIME_ENTRIES
    )
    if found:
        raise RuntimeError(
            f"В каталоге сборки обнаружены лишние runtime-артефакты ({', '.join(found)}): {app_dir}"
        )


def _run_self_check(exe_path: Path, app_dir: Path) -> None:
    """Запускает headless --self-check с изолированным GTT_APP_DIR, чтобы не писать логи в dist/."""
    with tempfile.TemporaryDirectory(prefix="gtt-win-selfcheck-") as tmp:
        env = os.environ.copy()
        env["GTT_APP_DIR"] = tmp
        print(f"[build_release] Smoke-тест: {exe_path} --self-check")
        proc = subprocess.run(
            [str(exe_path), "--self-check"],
            cwd=str(app_dir),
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


def build_portable_zip(app_dir: Path, zip_path: Path) -> Path:
    """Упаковывает каталог --onedir в портативный .zip с корневой папкой GameTimeTracker/."""
    if not app_dir.is_dir():
        raise FileNotFoundError(f"Каталог сборки не найден: {app_dir}")
    assert_no_runtime_artifacts(app_dir)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = zip_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for item in sorted(app_dir.rglob("*")):
            if item.is_dir():
                continue
            rel = item.relative_to(app_dir.parent).as_posix()
            zf.write(item, arcname=rel)
    os.replace(tmp_zip, zip_path)
    return zip_path


def main(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(description="Сборка портативного релиза Game Time Tracker (--onedir).")
    parser.add_argument("--version", default="", help="Ожидаемая версия или тег (например, v1.0.0) для сверки.")
    parser.add_argument("--check-version-only", action="store_true", help="Только проверить согласованность версий и выйти.")
    parser.add_argument("--skip-self-check", action="store_true", help="Пропустить запуск GameTimeTracker.exe --self-check.")
    args = parser.parse_args(argv)

    version_str, ver_tuple = verify_versions(args.version or None)
    print(f"[build_release] Версия проверена: {version_str}")
    if args.check_version_only:
        return 0

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    version_file = BUILD_DIR / "version_info.txt"
    version_file.write_text(render_version_info(version_str, ver_tuple), encoding="utf-8")

    env = os.environ.copy()
    env["GTT_VERSION_FILE"] = str(version_file)
    src_path = str(ROOT_DIR / "src")
    prev_pypath = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{prev_pypath}" if prev_pypath else src_path

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--clean",
        "--noconfirm",
        str(SPEC_PATH),
    ]
    print(f"[build_release] Запуск PyInstaller: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, check=True)

    app_dir = DIST_DIR / DIST_APP_NAME
    exe_path = app_dir / f"{DIST_APP_NAME}.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Собранный бинарник не найден: {exe_path}")

    if not args.skip_self_check:
        _run_self_check(exe_path, app_dir)

    archive_name = f"{DIST_APP_NAME}-v{version_str}-win64-portable.zip"
    archive_path = DIST_DIR / archive_name
    build_portable_zip(app_dir, archive_path)

    sha256_hex = compute_sha256(archive_path)
    sums_path = DIST_DIR / "SHA256SUMS.txt"
    sums_path.write_text(f"{sha256_hex}  {archive_name}\n", encoding="utf-8")

    size_mb = archive_path.stat().st_size / (1024 * 1024)
    print(f"[build_release] Готово: {archive_path} ({size_mb:.1f} МБ)")
    print(f"[build_release] SHA-256: {sha256_hex}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Общие аргументы автозапуска для реестра Windows и LaunchAgent macOS.

Модуль не импортирует autostart и macos_login, чтобы эти два пути не зацикливались.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Optional

from launcher.runtime import APP_DIR, IS_FROZEN
from tracker.io_utils import is_unc_or_control_path

__all__ = ["AUTOSTART_CLI_FLAG", "build_autostart_argv"]

AUTOSTART_CLI_FLAG: str = "--autostart"


def _validate_safe_command_path(raw_input: Path | str) -> Path:
    raw_str = str(raw_input)
    if not raw_str or is_unc_or_control_path(raw_str) or '"' in raw_str:
        raise ValueError(f"Небезопасный путь для команды автозапуска: {raw_str!r}")
    resolved = Path(raw_str).resolve()
    res_str = str(resolved)
    if not res_str or is_unc_or_control_path(res_str) or '"' in res_str:
        raise ValueError(f"Небезопасный путь для команды автозапуска: {res_str!r}")
    return resolved


def build_autostart_argv(
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    app_dir: Optional[Path | str] = None,
) -> List[str]:
    """Frozen: бинарник и --autostart. Исходники: интерпретатор, launcher.pyw и --autostart."""
    is_frozen = IS_FROZEN if frozen is None else bool(frozen)
    exe_path = _validate_safe_command_path(executable if executable is not None else sys.executable)
    if is_frozen:
        return [str(exe_path), AUTOSTART_CLI_FLAG]

    target_exe = exe_path
    if exe_path.name.lower() == "python.exe":
        cand_pythonw = exe_path.with_name("pythonw.exe")
        if cand_pythonw.is_file():
            target_exe = _validate_safe_command_path(cand_pythonw)
    root_dir = _validate_safe_command_path(app_dir if app_dir is not None else APP_DIR)
    launcher_script = _validate_safe_command_path(root_dir / "launcher.pyw")
    return [str(target_exe), str(launcher_script), AUTOSTART_CLI_FLAG]

"""Оркестратор и реестр локальных сканеров магазинов игр (слой library)."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from ..models import ScannedGame
from ..network import INTEGRATION_HEALTH
from .base import StoreScannerProtocol
from .ea import EaStoreScanner
from .emulators import EmulatorRomScanner
from .epic import EpicStoreScanner
from .gog import GogStoreScanner
from .horizon import HorizonStoreScanner
from .itch import ItchStoreScanner
from .minecraft import MinecraftStoreScanner
from .steam import SteamStoreScanner
from .ubisoft import UbisoftStoreScanner
from .xbox import XboxStoreScanner

__all__ = [
    "STORE_SCANNERS",
    "get_store_scanner",
    "list_store_scanners",
    "scan_all_stores",
]

STORE_SCANNERS: Tuple[StoreScannerProtocol, ...] = (
    SteamStoreScanner(),
    EpicStoreScanner(),
    GogStoreScanner(),
    XboxStoreScanner(),
    UbisoftStoreScanner(),
    EaStoreScanner(),
    ItchStoreScanner(),
    MinecraftStoreScanner(),
    HorizonStoreScanner(),
    EmulatorRomScanner(),
)

_SCANNER_REGISTRY: Dict[str, StoreScannerProtocol] = {
    s.store_id: s for s in STORE_SCANNERS
}


def get_store_scanner(store_id: str) -> Optional[StoreScannerProtocol]:
    """Возвращает зарегистрированный сканер магазина по store_id."""
    key = str(store_id or "").strip().lower()
    return _SCANNER_REGISTRY.get(key)


def list_store_scanners() -> Tuple[StoreScannerProtocol, ...]:
    """Возвращает упорядоченный кортеж всех зарегистрированных сканеров магазинов."""
    return STORE_SCANNERS


def scan_all_stores(
    debug_log: Optional[List[str]] = None,
    *,
    on_scanner_start: Optional[Callable[[int, int, str], None]] = None,
    on_scanner_done: Optional[Callable[[int, int, str, int], None]] = None,
) -> List[ScannedGame]:
    """Сканирует все зарегистрированные локальные магазины и эмуляторы с дедупликацией и изоляцией сбоев."""
    all_games: List[ScannedGame] = []
    seen: set[tuple[str, str]] = set()
    total = len(STORE_SCANNERS)
    had_errors = False
    for idx, scanner in enumerate(STORE_SCANNERS, start=1):
        if on_scanner_start is not None:
            on_scanner_start(idx, total, scanner.store_id)
        try:
            found = list(scanner.scan())
        except Exception as e:
            had_errors = True
            INTEGRATION_HEALTH.record_error(
                "local_scan",
                "runtime",
                f"Сбой сканера {scanner.store_id}: {type(e).__name__}: {e}",
                context=scanner.store_id,
            )
            if debug_log is not None:
                debug_log.append(f"{scanner.store_id}: ошибка ({type(e).__name__}: {e})")
            if on_scanner_done is not None:
                on_scanner_done(idx, total, scanner.store_id, 0)
            continue
        if debug_log is not None:
            debug_log.append(f"{scanner.store_id}: найдено {len(found)}")
        for g in found:
            key = (g.store, g.app_id or g.executable_path or g.title.lower())
            if key in seen:
                continue
            seen.add(key)
            all_games.append(g)
        if on_scanner_done is not None:
            on_scanner_done(idx, total, scanner.store_id, len(found))
    if not had_errors:
        INTEGRATION_HEALTH.record_ok("local_scan", f"stores:{len(all_games)}")
    all_games.sort(key=lambda x: x.title.lower())
    return all_games

"""Общие хелперы и фикстуры для пакета tests/."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = BASE_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import library as glib  # noqa: E402
import tracker as gtt  # noqa: E402

__all__ = [
    "BASE_DIR",
    "SRC_DIR",
    "glib",
    "gtt",
    "load_launcher_module",
    "make_sample_game",
    "NetworkPolicyTestCase",
]


def load_launcher_module():
    """Загружает launcher.pyw как модуль Python (под именем launcher_entry, не затирая пакет launcher)."""
    if "launcher_entry" in sys.modules:
        return sys.modules["launcher_entry"]
    fpath = BASE_DIR / "launcher.pyw"
    if not fpath.is_file():
        raise ImportError(f"Не найдена точка входа {fpath}")
    loader = importlib.machinery.SourceFileLoader("launcher_entry", str(fpath))
    spec = importlib.util.spec_from_loader("launcher_entry", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["launcher_entry"] = mod
    loader.exec_module(mod)
    return mod


def make_sample_game(
    mgr: glib.GameLibraryManager,
    slug: str,
    title: str,
    lines: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """Создаёт минимальную тестовую игру (meta.json + опционально timeline.jsonl) в games/<slug>/."""
    gdir = mgr.game_dir(slug)
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "meta.json").write_text(json.dumps({"slug": slug, "title": title}), encoding="utf-8")
    if lines is not None:
        payload = "\n".join(json.dumps(x) for x in lines) + "\n"
        (gdir / "timeline.jsonl").write_text(payload, encoding="utf-8")
    return gdir


class NetworkPolicyTestCase(unittest.TestCase):
    """Базовый TestCase с автоматическим сохранением и восстановлением сетевой политики и urlopen."""

    def setUp(self):
        self._orig_policy = glib.get_network_policy()
        self._orig_urlopen = urllib.request.urlopen

    def tearDown(self):
        urllib.request.urlopen = self._orig_urlopen
        glib.set_network_policy(
            offline_mode=self._orig_policy["offline_mode"],
            enabled_sources=self._orig_policy["enabled_sources"],
        )

    def _install_blocker(self):
        calls = []

        def _boom(req, *a, **kw):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            calls.append(url)
            raise AssertionError(f"Неожиданный сетевой запрос в офлайне/при отключённом источнике: {url}")

        urllib.request.urlopen = _boom
        return calls

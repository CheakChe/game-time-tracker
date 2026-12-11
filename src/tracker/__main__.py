"""CLI-точка входа для запуска трекера без графического лаунчера: python -m tracker."""

from __future__ import annotations

from .engine import main

__all__ = ["main"]

if __name__ == "__main__":
    main()

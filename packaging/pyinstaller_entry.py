"""
Точка входа для сборки PyInstaller.

Намеренно имеет имя, отличное от `launcher`, и располагается в `packaging/`,
чтобы при упаковке не возникала коллизия с пакетом `src/launcher/`.
"""

from __future__ import annotations

from launcher.main import main

if __name__ == "__main__":
    main()

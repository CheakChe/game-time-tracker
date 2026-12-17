# Game Time Tracker

Настольный лаунчер и трекер игрового времени. Живой трекинг с захватом экрана и OCR работает на Windows. На macOS захват выключен: передний план пишется как GAMEPLAY, простой — как AFK, а запущенный процесс без фокуса — как UNFOCUSED.

## Сборка DMG

Образ собирается только на macOS. Нужны Python 3.10+ и системные `sips`, `iconutil` и `hdiutil` — они уже есть в macOS.

Из корня репозитория, в окружении, где стоят зависимости проекта:

```bash
python -m pip install "pyinstaller>=6.10,<7"
python -m pip install .
python packaging/build_macos_dmg.py --version v1.1.0
```

`--version` сверяет тег с версией в `pyproject.toml` и `src/launcher/runtime.py` (`APP_VERSION`). Эти два значения должны совпадать. Без флага скрипт берёт версию из них. `--skip-self-check` пропускает проверку собранного `.app`.

На выходе:

- `dist/GameTimeTracker-vX.Y.Z-macos-<архитектура>.dmg`
- `dist/SHA256SUMS-macos.txt`
- `dist/GameTimeTracker.app`

Повторный запуск перезаписывает образ с тем же именем. Приложение не подписывается сертификатом Apple Developer и не нотаризуется. Первый запуск скачанного файла: правый клик по приложению, затем «Открыть». Данные этой сборки пишутся в `~/Library/Application Support/GameTimeTracker`, не внутрь `.app`.

Локальный образ берёт архитектуру той машины, на которой запущен скрипт. Релизная джоба `build-macos` идёт на `macos-15-intel` и публикует x86_64: на Apple Silicon он работает через Rosetta. OpenCV в macOS-сборку не входит — захват кадра и OCR есть только на Windows.

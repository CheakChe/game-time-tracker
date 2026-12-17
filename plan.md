# PLAN.md — Текущий статус и очередь задач

## Текущее состояние
- **Версия:** `1.1.0` (портативная Windows-сборка `packaging/`, синхронизирована между `pyproject.toml` и `src/launcher/runtime.py`).
- **Архитектура:** чистый `src/`-layout с четырьмя изолированными слоями (`src/launcher/` → `src/library/` → `src/tracker/` + офлайн-фронтенд `src/ui/`: 6 слоёв CSS `tokens/base/components/views/modals/utilities`, 15 нативных ES-модулей L0→L4, строгий CSP `style-src 'self'; img-src 'self' data:`), единая точка входа `launcher.pyw`. На macOS живой захват выключен (`platform_gate.py`): учёт запуска через `step(presence=...)` пишет `GAMEPLAY` только для метки `front`, `AFK` для `idle` и `UNFOCUSED`, если метка пустая (`presence.py`, `launched_time.py`), строка меню — `macos_status.py` / `StatusController`, секреты — `keychain_store.py`, сканеры Minecraft и Horizon разделены, DMG описан в `README.md`.
- **База проверок:** **345/345** тестов (`python -W error::SyntaxWarning -m unittest discover -s tests -v`), `ruff check`, синтаксис всех 15 ES-модулей (`node --input-type=module --check`).
- **Завершённые вехи:**
  - `v1.0.0`: модульный рефакторинг монолитов, унификация контрактов `LauncherApi` ↔ `callApi()`, потокобезопасный `BoundedStatCache`, производный `timeline_cache.json`, DPAPI-шифрование секретов, Tier 0–2 сигналы и «Красная линия» античитов, 8 сканеров магазинов/эмуляторов, авто-бэкапы и аудит стабилизации.
  - `v1.1.0`: полировка UI и навигации (закрытие модалок по `mousedown`, единое контекстное меню `#gameContextMenu`, быстрый фильтр избранного, скрытие игр), недельный календарь активности Пн–Вс, общий `renderSessionsFeedCard()` со скроллом, сортировка ачивок, CSP-безопасный сервис превью (`media_preview.py`) и раздельная настройка обложки/иконки (`#gameMediaModal`), переносимый экспорт/импорт настроек (`gtt-app-settings` v1) и полная синхронизация профилей/фильтров, системный трей Windows (`tray.py`) + автостарт (`autostart.py`) + `#appSettingsModal`, PR-контур CI (`.github/pull_request_template.md`, `changes` + `build-check`) и диагностический лог текущей сессии (`session_debug.log`).

## Очередь задач

_Очередь пуста — все запланированные задачи релиза `v1.1.0` завершены._

### Технические заметки на следующий цикл

_Нет открытых заметок. Порог декомпозиции разгружен: FS/PE остались в `fs_probe.py` (ветка Windows читает `IS_WINDOWS`), бандлы macOS — в `macos_bundle.py` (резолв `.app` вызывается из `guess_game_executable()`, сканеры ветку не дублируют; `CFBundleExecutable` читает `macos_bundle_executable()`), имена процессов Minecraft/Horizon — в `store_clients.py`, каркас цикла учёта — в `game_loop.py`, тик трекера — в `engine_tick.py`. Опрос фокуса и простоя macOS — в `tracker/macos_probe.py`, кадр Cocoa — в `launcher/macos_window.py`. Детали сессии и метки — в `analytics_detail.py` (реэкспорт из `analytics.py`). Файл ачивок — в `achievement_store.py`, обложка и иконка — в `custom_media.py`, старт процесса — в `game_launch.py`._

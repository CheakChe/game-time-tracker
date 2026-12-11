## description: Архитектура, слои, правила разработки, инварианты и чек-лист проверки для Game Time Tracker.

# Правила разработки проекта Game Time Tracker

Настольный игровой лаунчер и трекер реального игрового времени для Windows 10/11 на Python (`pywebview` / Edge WebView2 + DXGI `dxcam` + WinRT `Windows.Media.Ocr` + локальный HTTP-сервер + единый офлайн-фронтенд).

## 1. Архитектура, слои и зоны ответственности

Проект строится по четырём чётким слоям. Не смешивайте их ответственности:

| Слой | Файл | Ответственность | Запрещено в этом слое | 
| ----- | ----- | ----- | ----- | 
| **Domain / Core & Analytics** | Пакет `src/tracker/` (`state.py`, `io_utils.py`, `models.py`, `classifier.py`, `storage.py`, `capture.py`, `engine.py`, `timeline_crud.py`, `analytics.py`, `__main__.py`) | Состояния (`state.py`), атомарный I/O (`io_utils.py`), `GameProfile` и безопасный импорт JSON (`models.py`), дебаунс и `TextStateClassifier` (`classifier.py`), `JsonlSessionLogger` и `TimeAccumulator` (`storage.py`), `WindowsSystemProbe` и `ScreenAnalyzer` (`capture.py`), `GameTimeTracker` и CLI (`engine.py`), CRUD событий (`timeline_crud.py`), аналитика (`analytics.py`). Инъекция статусов DXGI/OCR через `set_health_reporter()`. | Знать про `pywebview`, HTML/UI, `game_library`, `game_launcher`, структуру `games/`, магазины, HTTP-клиенты (`urllib`/`http`). | 
| **Data / Library & Integrations** | Пакет `src/library/` (`models.py`, `network.py`, `backup.py`, `scanners.py`, `metadata.py`, `achievements_sources.py`, `achievements_import.py`, `manager.py`) | `GameMeta`/`ScannedGame`/`validate_slug`/`make_achievement_item`/`is_safe_launch_uri` (`library/models.py`), HTTP-клиент, санитизация секретов, защита URL иконок, `NetworkMonitor`, `IntegrationHealthTracker` и политика сети (`library/network.py`), `.zip`-бэкапы с SHA-256 и умным `merge` (`library/backup.py`), локальные сканеры Steam/Epic/GOG, PE-версии и FS-эвристики (`library/scanners.py`), онлайн-каскад метаданных, HLTB и кэширование обложек (`library/metadata.py`), источники ачивок и офлайн-кэш иконок (`library/achievements_sources.py`), импорт ачивок JSON/TA HTML/CSV/TSV/текст (`library/achievements_import.py`), `GameLibraryManager` с атомарным хранением (`library/manager.py`). | Знать про `pywebview`, окна Windows UI, HTML-разметку; использовать неатомарные `.write_text()`/`.write_bytes()` или импортировать корневой фасад `game_time_tracker`. | 
| **Application / Bridge** | Пакет `src/launcher/` (`runtime.py`, `config.py`, `http_server.py`, `tracking_loop.py`, `api_helpers.py`, `api_library.py`, `api_timeline.py`, `api_achievements.py`, `api_system.py`, `api.py`, `main.py`) + тонкая точка входа `launcher.pyw` в корне | Точка входа (`.pyw` без консоли и shebang), boot-логирование и Win32-утилиты (`launcher/runtime.py`), потокобезопасная атомарная работа с `app_config.json` (`launcher/config.py`), локальный HTTP-сервер `127.0.0.1:<port>` с allowlist `ui/*` и `games/*` (`launcher/http_server.py`), фоновый цикл трекинга `TrackingController` (`launcher/tracking_loop.py`), общие хелперы (`launcher/api_helpers.py`), `LauncherApi` с единым контрактом `{"ok": bool}` (`launcher/api.py`). | Тяжёлая логика парсинга, OCR, расчётов аналитики или бизнес-правил; неатомарные `.write_text()`/`.write_bytes()`; импорт корневых фасадов `game_time_tracker`/`game_library` из `launcher/`. | 
| **Presentation (UI)** | Папка `src/ui/` (`index.html`, `styles.css`, нативные ES-модули `src/ui/js/`: L0 `api.js`/`utils.js`, L1 `state.js`, L2 `ui_primitives.js`, L3 `sidebar.js`/`session.js`/`timeline.js`/`achievements.js`/`analytics.js`/`settings.js`/`dev_health.js`, L4 `app.js`) | Модульный 100% офлайн-интерфейс без сборщика: оболочка + 15 модалок (`src/ui/index.html`), единая система дизайн-токенов (`ui/styles.css`), делегирование событий (`data-action`/`data-change`/`data-input`/`data-keydown`), сайдбар, карточки игр, Текущая сессия, Хронология и метки, Ачивки, Настройки, общая Аналитика, Dev-монитор (`Alt+F9` / `Ctrl+Shift+D`). | Внешние CDN/шрифты/скрипты; inline `on*=` обработчики; хардкодные hex-цвета вне `:root`; циклы и кросс-импорты между L3-модулями; прямое чтение файлов; `localStorage`/`sessionStorage`; системные `alert`/`confirm`/`prompt`. | 

Вспомогательные файлы:

* Пакет `tests/` — все тесты проекта (`unittest`, без сторонних библиотек, `tests/__init__.py` автоматически добавляет `src/` в `sys.path`): `tests/helpers.py`, архитектурные `tests/test_architecture_python.py` и `tests/test_architecture_frontend.py`, регрессионные `tests/test_regression_checks.py`, а также модульные `tests/test_tracker_core.py`, `tests/test_library_network_backup.py`, `tests/test_library_scanners_metadata.py`, `tests/test_library_achievements.py`, `tests/test_launcher_api_http.py`.

* `tests/test_architecture_python.py` и `tests/test_architecture_frontend.py` — архитектурные проверки Python (`ast`) и фронтенда (`ui/`): направление слоёв (`launcher` → `library` → `tracker`), запрещённые импорты, ацикличность (DFS с учётом относительных и ленивых импортов, игнорируя `if TYPE_CHECKING:`), единообразие модулей пакетов (`from __future__ import annotations` и явный `__all__`), единый запрет неатомарных `.write_text()`/`.write_bytes()` во всех трёх пакетах (`tracker/`, `library/`, `launcher/`), запрет тихих `except Exception: pass/continue` в `library/` и `launcher/`, запрет `eval()`/`exec()`/`shell=True`, запрет `from time import monotonic` в `tracker`, запрет `from urllib.request import urlopen` в `library`, запрет импорта корневых фасадов из `library/` и `launcher/`, проверка контракта публичных методов `LauncherApi`, отсутствие Linux-shebang в `launcher.pyw`, а также для `ui/`: удаление устаревшего `game_launcher_ui.html`, синтаксис всех `src/ui/js/*.js` через `node --input-type=module --check`, строгий DAG слоёв L0→L4 и валидность импортов, отсутствие inline `on*=`/`localStorage`/`alert`/`confirm`/`eval`/`new Function`/CDN, запрет прямых `api()` вне `src/ui/js/api.js` и 100% соответствие `callApi()` методам `LauncherApi`, 0 хардкодных hex-цветов и `z-index` вне `:root`, 100% покрытие делегированных `data-action`/`data-change`/`data-input`/`data-keydown`.

* `master_prompt.md` — мастер-промпт для LLM по генерации JSON-профилей; обновлять при любых изменениях схемы `GameProfile` или логики состояний.

* `packaging/` (`pyinstaller_entry.py`, `game_time_tracker.spec`, `build_release.py`), `pyproject.toml`, `requirements-build.txt`, `.gitignore`, `.gitattributes`, `.github/workflows/` (`ci.yml`, `release.yml`) — единый контур Git, CI и портативной Windows-сборки (`PyInstaller --onedir` → `GameTimeTracker-vX.Y.Z-win64-portable.zip` + `SHA256SUMS.txt`).

## 2. Структура хранения данных

* **`app_config.json`** — геометрия окна (`window`), фильтры/сортировка/ширина сайдбара (`ui`), сетевые настройки (`network`: `offline_mode`, `enabled_sources`, `ra_api_key`).

* **`games/<slug>/`** — изолированный каталог каждой игры:

  * `meta.json` — метаданные, магазин, пути, `launch_uri`/`launch_args`, HLTB, `store_playtime_sec`, `rating`/`review`/`completed`, `custom_cover`, закреплённые `metadata_source_ref`/`hltb_source_ref`.

  * `profile.json` — профиль `GameProfile` (пороги, языки OCR, `keywords`, `custom_states`).

  * `timeline.jsonl` — append-only журнал (`interval`, `event`, `session_summary`).

  * `annotations.json` — пользовательские метки периодов (поддержка вложенности `parent_id`, `segments`, `active`, `is_test`).

  * `achievements.json` — каталог и прогресс ачивок (типы `event`/`cumulative`/`constraint`, `confidence`, `progress_current`/`progress_target`, `user_note`).

  * `session_last.json` — эфемерный кэш последней сессии (не включается в `.zip`-бэкап).

  * `assets/` — кэшированные `hero.*`, `icon.*` и `assets/achievements/*` (иконки ачивок локально для офлайна, в `.zip` не пакуются).

* **`logs/launcher_boot.log`** — пошаговый лог старта и перенаправленный `stdout`/`stderr` под `pythonw.exe`.

* **`logs/integration_errors.log`** — постоянный журнал сбоев внешних и локальных интеграций (ротация 1 МБ).

**Единый файл запуска:** править именно `launcher.pyw`, не создавать дублирующий `launcher.py` рядом.

## 3. Обязательные инварианты по слоям

### 3.1. Ядро трекинга и `timeline.jsonl` (`src/tracker/*`)

* **Атомарная запись:** любая перезапись `timeline.jsonl` и JSON-файлов выполняется через временный файл + `flush()` + `os.fsync()` + `os.replace()`.

* **Безопасность при активном трекинге:** перед любой внешней записью или перезаписью `timeline.jsonl` под `self._lock` обязательно вызывать `tr.jsonl_logger.close_in_place_interval()`, чтобы не повредить смещение открытого in-place интервала. Если изменение касается текущей живой сессии (`session_id == tr.jsonl_logger.session_id`), синхронизировать `tr.accumulator`.

* **События и обратная совместимость:**

  * Имя события смерти в JSONL — `"event": "death"` (в парсерах сравнивать регистронезависимо: `str(rec.get("event") or "").lower() == "death"`).

  * Новые события всегда получают `event_id`; для старых записей без `event_id` использовать детерминированный `death_event_id(rec)`.

* **Точность аналитики:**

  * Интервалы, пересекающие границы часа/полуночи, резать через `_split_interval_by_hour()`.

  * `custom_states_map` сопоставлять регистронезависимо (`.lower()`).

  * При `exclude_tests=True` вычитать только фактическое пересечение с `is_test`-метками (`_merged_overlap_seconds`).

* **Охрана эвристик OCR:**

  * Нечёткий поиск `DEATH` (`_fuzzy_contains_death_phrase`) допускается только для `DEATH.strong` длиной ≥ 8 симв. на коротких экранах (≤ 80 симв.); для коротких фраз (< 10 симв.) обязательно совпадение числа слов (защита от `YOU DID IT`).

  * Досрочная отмена быстрого опроса смерти допустима только при активности игрока (`idle_sec < 1.5`).

  * `ScreenAnalyzer` отправляет ошибки `dxcam`/OCR и причины пропуска OCR в `log_callback`, а не в `print()`.

* **Безопасность импорта профиля и `in_place` JSONL:** `parse_imported_profile_json()` по умолчанию игнорирует `jsonl_log_file`/`output_file` из внешнего JSON и отбрасывает UNC-пути / неразрешённые расширения в `template_paths`; `JsonlSessionLogger.log_interval(in_place=True)` проверяет неизменность размера файла перед `truncate()`.

### 3.2. Библиотека, интеграции и безопасность (`src/library/*`)

* **Защита от Path Traversal:** любая работа с `slug` обязана проходить через `validate_slug()` / `_validate_slug()` (`^[a-z0-9][a-z0-9_-]{0,63}$`) и проверку `resolved.relative_to(games_dir.resolve())`.

* **Политика сети и приватность:**

  * Все внешние HTTP-вызовы проводить через `_monitored_urlopen` (или обёртки поверх него).

  * Перед сетевыми запросами проверять `is_offline_mode()` и `is_source_enabled("<source>")` — в том числе для ачивок и картинок.

  * Никогда не логировать секреты (например, `ra_api_key` в query-параметрах и `Authorization` в заголовках) в `NetworkMonitor` или `logs/integration_errors.log` — использовать `sanitize_url_for_log()` и `sanitize_headers_for_log()` из `library/network.py`.

* **Наблюдаемость («не ломаться тихо»):**

  * Запрещено молча глотать ошибки парсинга/сети/БД пустым `except: pass`.

  * Реальные сбои (HTTP 4xx/5xx, таймаут, смена схемы/HTML при `200 OK`, Cloudflare 403, битый JSON/VDF/SQLite) фиксировать в `INTEGRATION_HEALTH` и возвращать понятную причину в UI.

  * При переборе резервных зеркал/эндпоинтов (обложки, иконки, пути HLTB) не шуметь на промежуточных `404` — писать ошибку в `INTEGRATION_HEALTH`, только если не сработал ни один вариант.

* **Данные игр:**

  * Не удалять игры из библиотеки при их удалении с диска — помечать через `is_game_installed()`.

  * Не перезаписывать ручную обложку (`custom_cover: true`) без явного действия пользователя.

  * Сравнивать версии численно (`_pick_newer_version`) только когда оба кандидата — сопоставимый semver `X.Y[.Z]` с `major < 100` (не ломать Steam `buildid` и не перебивать версией движка `2022.x`).

  * Аргументы запуска разбирать через `shlex.split(..., posix=False)`; `launch_uri` проверять через `is_safe_launch_uri()` (белый список игровых схем, запрет `file://` и UNC); URL и пути иконок ачивок валидировать через `is_safe_remote_image_url()` и `relative_to(ach_dir)`.

* **Бэкапы (`.zip`):** сохранять проверку SHA-256 (`manifest.json`), запрет дублирующихся `arcname`, белый список путей (защита от Zip-Slip), очистку секретов (`ra_api_key` и токены) из `app_config.json` при экспорте (с сохранением локального ключа при `replace`), лимиты размера (512 МБ архив / 64 МБ файл / 1 ГБ распаковка / 10 000 файлов), `os.fsync()` и атомарный `replace` через временную папку с обязательным `backup_before_restore.zip` (при сбое страховочной копии — прерывать операцию).

### 3.3. Лаунчер и Windows / `pywebview` (`launcher.pyw`)

* **Без Linux-shebang:** в первой строке `launcher.pyw` **не должно быть** `#!/usr/bin/env python3` (ломает двойной клик через `pyw.exe` на Windows из-за заглушки MS Store).

* **COM STA/MTA:** не импортировать и не инициализировать WinRT OCR на главном потоке до `webview.start()` — только в фоновом потоке.

* **Интроспекция `js_api`:** все внутренние атрибуты `LauncherApi` обязаны начинаться с `_` (`_window`, `_lib`, `_lock`, `_trackers` и т. д.). Публичные методы без `_` — только API-методы для фронтенда, возвращающие JSON-сериализуемый `dict` с ключом `"ok": bool`.

* **Локальный HTTP-сервер (`launcher/http_server.py`):** строго проверять заголовок `Host` (`127.0.0.1:<port>` / `localhost:<port>`, без пустого `Host`); отдавать только `/` и `/index.html` → `src/ui/index.html` (с заголовком `Content-Security-Policy: default-src 'self'; script-src 'self'; img-src 'self' data:; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`), `ui/*` (`.html`/`.css`/`.js`/`.mjs`/`.svg`/`.png`/`.ico` с явным `Content-Type` и `Cache-Control: no-cache`), `app_icon.*` (`max-age=86400`) и изображения из `games/<slug>/assets/*` (`public, max-age=31536000, immutable`, с проверкой `validate_slug`), плюс `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` и `X-Frame-Options: DENY`. Никакой отдачи `.json` / `.jsonl` по HTTP.

* **Закрытие игры:** сначала мягкий `WM_CLOSE` + ожидание до 5 с, принудительное завершение (`force=True`) — только после явного подтверждения.

* **Иконка и консоль:** для `pywebview` на Windows использовать `.ico`; при `sys.stdout is None` / `sys.stderr is None` (`pythonw.exe`) перенаправлять вывод в `logs/launcher_boot.log`.

* **Портативный frozen-режим (`PyInstaller --onedir`):** строго разделять `APP_DIR` (`BASE_DIR`, каталог `.exe` — только пользовательские данные `games/`, `logs/`, `app_config.json`) и `BUNDLE_DIR` (`sys._MEIPASS`, `_internal/` — read-only `src/ui/` и встроенные `app_icon.*`); не писать файлы внутрь `BUNDLE_DIR`; кэш Edge WebView2 (`storage_path`) выносить в `%LOCALAPPDATA%\GameTimeTracker\WebView2`; поддерживать флаг `--self-check` для headless smoke-проверки собранного `.exe` в CI; версию синхронизировать между `pyproject.toml` и `src/launcher/runtime.py:APP_VERSION`.

### 3.4. Фронтенд и UX (`src/ui/index.html`, `src/ui/styles.css`, `src/ui/js/*.js`)

* **100% офлайн:** никаких внешних `<script>`, `<link>`, шрифтов или CDN.

* **Безопасность шаблонов и делегирование событий:** весь пользовательский/внешний текст пропускать через `esc()` (экранирует `&`, `<`, `>`, `"`, `'`). Inline-обработчики (`onclick=`, `onchange=`, `onerror=` и т. п.) запрещены — все события обрабатываются через единый делегатор (`data-action`, `data-change`, `data-input`, `data-keydown`, `data-img-fallback`) и `createActionRegistry()` в `src/ui/js/ui_primitives.js`.

* **Диалоги и слои (`z-index`):**

  * Не использовать системные `alert()` / `confirm()` — только `showToast()` и `appConfirm()`.

  * Строгая иерархия слоёв: обычные модалки (`100`) < вложенные модалки поверх других (`#deathModal`: `130`) < диалог подтверждения (`#appConfirmModal`: `150`) < тосты (`200`).

  * Клавиша `Escape` закрывает **верхнюю** открытую модалку по `z-index`.

* **Плавность и состояние UI:**

  * Не сбрасывать скролл при фоновых обновлениях и действиях (использовать `withPreservedScroll`, `refreshTimelineOnly`, `invalidateAnalyticsCache`).

  * Не перерисовывать шапку карточки и сайдбар без изменений; персистентные настройки UI сохранять через `set_ui_pref` в `app_config.json`, а не в `localStorage`.

  * Строго соблюдать 5-слойный DAG фронтенда (`L0 api.js/utils.js` ← `L1 state.js` ← `L2 ui_primitives.js` ← `L3 feature-модули` ← `L4 app.js`); кросс-фичевые вызовы проводить через `APP_HOOKS` (`state.js`) или общие делегированные `data-action`.

## 4. Стиль кода и соглашения

* **Python:**

  * Python 3.10+, `from __future__ import annotations`, аннотации типов на публичных функциях и методах, явный `__all__` в новых модулях пакетов (`tracker/`, `library/`, `launcher/`).

  * Строгое направление импортов без циклов: `launcher/*` → `library/*` → `tracker/*`. В `tracker/*` всегда использовать `import time` + `time.monotonic()` (не `from time import monotonic`, чтобы сохранять совместимость с моком времени в `test_regression_checks.py`). Для атомарной записи файлов во всех слоях ориентироваться на `tracker/io_utils.py` (`flush()` + `os.fsync()` + `os.replace()`).

  * Предпочитать стандартную библиотеку (`urllib`, `sqlite3`, `zipfile`, `unittest`, `ctypes`, `pathlib`) — не тянуть тяжёлые зависимости без веской причины.

  * В docstring с Windows-путями (`C:\ProgramData\...`) всегда использовать raw-строки `r"""..."""`, чтобы не было `SyntaxWarning`.

  * Язык пользовательских текстов, сообщений об ошибках и комментариев — русский (с сохранением стандартных технических терминов).

* **HTML / CSS / JS:**

  * Единая тёмная палитра через CSS-переменные (`--bg`, `--surface`, `--border`, `--text`, `--text-dim`, `--text-muted`, `--green`, `--red`, `--amber`); числовые метрики с `tabular-nums`.

  * Чистый vanilla JS (нативные ES-модули без фреймворков и шага сборки); `async/await` поверх `callApi("<method>", [...])`, `isApiReady()` и `hasApiMethod()` из `src/ui/js/api.js` с проверкой `res && res.ok` (прямые вызовы `api()` вне `api.js` запрещены); все `z-index` и повторяющиеся полупрозрачные поверхности — через CSS-переменные `:root`.

## 5. Обязательная проверка после любых правок

Перед тем как считать задачу завершённой:

1. **Python-тесты и предупреждения:**

   ```
   python -W error::SyntaxWarning -m unittest discover -s tests -v
   
   ```

2. **Синтаксис ES-модулей JS** (если менялись файлы в `ui/js/`): проверить каждый модуль через `for f in src/ui/js/*.js; do node --input-type=module --check < "$f"; done` (также выполняется автоматически в `tests/test_architecture_frontend.py`).

3. **Новые тесты:** на каждую новую фичу или исправленный баг добавлять регрессионный тест в профильный модуль пакета `tests/`.

4. **Синхронизация промпта:** если менялись поля `GameProfile` или правила классификации — обновить `master_prompt.md`.

5. **Линтер (если установлен):** прогнать `ruff check` по изменённым `.py`/`.pyw`-файлам (на Linux для импорта `launcher.pyw` в тестах используется копия `.py` и заглушка `webview`).

6. **Актуальность `AGENTS.md` и `PLAN.md`:** если изменились слои, структура файлов, публичные контракты, инварианты или статус задач (что-то завершено / появились новые долги или решения) — сразу обновить `AGENTS.md` и/или `PLAN.md` в том же проходе.

## 6. Взаимодействие, передача контекста и правила рефакторинга

* **Режим «Только анализ»:** если пользователь явно просит «Только анализ» — не изменять файлы и не запускать патчи; отвечать только разбором и рекомендациями.

* **Смена чата:** при старте нового чата ориентироваться на этот `AGENTS.md` и краткий `PLAN.md` (текущий статус и очередь задач).

* **Если планируется модульный рефакторинг (переход от монолитов к пакетам):**

  * Выносить подсистемы **поэтапно по одной** (Strangler Fig), оставляя ре-экспорты в старых точках входа, чтобы все тесты оставались зелёными после каждого шага.

  * Обновлять таблицу слоёв в разделе 1 (карта модулей + строгое направление импортов без циклов).

  * При вынесении фронтенда из `game_launcher_ui.html` в нативные ES-модули (`ui/*.js`, `ui/*.css` без сборщика) расширить белый список локального HTTP-сервера (раздел 3.3) на `ui/*` и проверять все `ui/*.js` через `node --check`.

  * При разбиении тестов на несколько файлов перейти в разделе 5 на `python -W error::SyntaxWarning -m unittest discover -s tests -v`.

### Дополнительные инварианты поддержания целостности
* **Доменные миксины `LauncherApi`:** новые публичные API-методы добавлять строго в профильный миксин (`api_library.py` — библиотека/сканеры/метаданные/запуск, `api_timeline.py` — аналитика/сессии/метки/смерти, `api_achievements.py` — ачивки/импорт, `api_system.py` — настройки/сеть/здоровье/бэкапы/трекинг), а не напрямую в `src/launcher/api.py` (где остаются только `__init__`, базовые свойства/кэши, `get_bootstrap` и `get_live_state`). Хранить mutable-состояние на уровне класса миксинов запрещено — всё состояние инициализируется в `LauncherApi.__init__`.
* **Строгий CSP (`style-src 'self'`) и контракт `data-dyn-*`:** в `src/ui/index.html` и `src/ui/js/*.js` запрещены inline `style="..."`, `<style>`, `setAttribute("style", ...)` и `.cssText`. Статические стили выносить в `src/ui/styles.css` (без хардкодных `#hex` и `z-index` вне `:root`), а динамические значения (размеры баров, цвета состояний, позиции пинов, начальный `display:none`) передавать только через атрибуты `data-dyn-*`, зарегистрированные в `_DYN_STYLE_SELECTOR` в `src/ui/js/ui_primitives.js`.
* **Инвариант кэширования:** любой новый кэш в `src/library/` или `src/launcher/` обязан валидироваться по `(size, mtime_ns)` файлов (либо иметь явную точку инвалидации во всех mutating-методах) и сопровождаться регрессионным тестом на `cache hit` и `invalidation`.
* **Пороги декомпозиции:** избегать разрастания новых функций свыше ~250 строк и модулей свыше ~800–1000 строк без выделения приватных хелперов или доменных подмодулей.

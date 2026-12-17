## description: Архитектура, слои, правила разработки, инварианты и чек-лист проверки для Game Time Tracker.

# Правила разработки проекта Game Time Tracker

Настольный игровой лаунчер и трекер реального игрового времени для Windows 10/11 на Python (`pywebview` / Edge WebView2 + DXGI `dxcam` + WinRT `Windows.Media.Ocr` + локальный HTTP-сервер + единый офлайн-фронтенд).

## 1. Архитектура, слои и зоны ответственности

Проект строится по четырём чётким слоям. Не смешивайте их ответственности:

| Слой | Файл | Ответственность | Запрещено в этом слое | 
| ----- | ----- | ----- | ----- | 
| **Domain / Core & Analytics** | Пакет `src/tracker/` (`state.py`, `platform_gate.py`, `presence.py`, `io_utils.py`, `input_patterns.py`, `signals.py`, `models.py`, `classifier.py`, `storage.py`, `system_probe.py`, `macos_probe.py`, `capture.py`, `debug_log.py`, `engine.py`, `engine_tick.py`, `ocr_sandbox.py`, `timeline_crud.py`, `analytics_segments.py`, `analytics_reports.py`, `analytics_detail.py`, `analytics.py`, `timeline_cache.py`, `__main__.py`) | Состояния (`state.py`), атомарный I/O (`io_utils.py`), паттерны ввода allowlist (`input_patterns.py`), неинвазивные сигналы Tier 0–2 / dHash / спиннер / blur / read-only log tailer (`signals.py`), `GameProfile` и безопасный импорт JSON (`models.py`), дебаунс и `TextStateClassifier` (`classifier.py`), `JsonlSessionLogger` и `TimeAccumulator` (`storage.py`), `WindowsSystemProbe` и `ScreenAnalyzer` (`capture.py`), `GameTimeTracker` и CLI (`engine.py`), тик захвата/OCR и выбор состояния (`engine_tick.py`), возможности ОС (`platform_gate.py`), передний план без захвата как `GAMEPLAY` (`presence.py`), опрос фокуса и простоя macOS — Quartz и IOHID (`macos_probe.py`, лог через `set_presence_log`), CRUD событий и компактификация (`timeline_crud.py`), аналитика (`analytics.py`; детали сессии и метки — `analytics_detail.py`, реэкспорт из `analytics.py`), производный индекс-кэш (`timeline_cache.py`). Инъекция статусов DXGI/OCR через `set_health_reporter()`. | Знать про `pywebview`, HTML/UI, `game_library`, `game_launcher`, структуру `games/`, магазины, HTTP-клиенты (`urllib`/`http`). | 
| **Data / Library & Integrations** | Пакет `src/library/` (`models.py`, `health.py`, `network.py`, `secrets.py`, `keychain_store.py`, `backup_merge.py`, `backup.py`, `auto_backup.py`, `media.py`, `media_preview.py`, подпакеты `scanners/*` (с `orchestrator.py` и 10 сканерами: Steam/Epic/GOG/Xbox/Ubisoft/EA/Itch/Minecraft/Horizon/эмуляторы), `metadata/*`, `achievements/*` (включая `service.py`), `controls/*` (`ControlConfigParserProtocol` — Unreal/Source/Unity JSON/жанровые пресеты), `achievements_import.py`, `storage_maintenance.py`, `achievement_store.py`, `custom_media.py`, `game_launch.py`, `manager.py`) | `GameMeta`/`ScannedGame`/`validate_slug`/`make_achievement_item`/`is_safe_launch_uri` (`library/models.py`), HTTP-клиент с `build_http_headers`/`_http_get_text` (retry/backoff), санитизация секретов, защита URL иконок, `NetworkMonitor`, `IntegrationHealthTracker` и политика сети (`library/network.py`), `.zip`-бэкапы с SHA-256 и умным `merge` (`library/backup.py`), локальные сканеры Steam/Epic/GOG/Xbox/Ubisoft/EA/Itch/Minecraft/Horizon и эмуляторы по `StoreScannerProtocol` (импорт только из `base.py` и `fs_probe.py`; проверки пути `_safe_dir` / `_safe_file` / `_first_existing_file` в `base.py`), PE-версии и FS-эвристики (`library/scanners/fs_probe.py`), бандлы macOS (`macos_bundle.py`; `guess_game_executable()` на macOS резолвит `.app` и без бандла не возвращает `.exe`), имена процессов Minecraft/Horizon (`store_clients.py`), онлайн-каскад метаданных по `MetadataProviderProtocol`, HLTB и кэширование обложек (`library/metadata/*`), источники ачивок по `AchievementSourceProtocol`, `merge_achievement_items` и офлайн-кэш иконок (`library/achievements/*`), импорт ачивок JSON/TA HTML/CSV/TSV/текст (`library/achievements_import.py`), диагностика и оптимизация хранилища (`library/storage_maintenance.py`), файл ачивок (`achievement_store.py`), обложка и иконка (`custom_media.py`), старт процесса (`game_launch.py`), `GameLibraryManager` с атомарным хранением (`library/manager.py`). | Знать про `pywebview`, окна Windows UI, HTML-разметку; использовать неатомарные `.write_text()`/`.write_bytes()`, сырой `sqlite3.connect` (использовать `open_sqlite_readonly`), прямые HTTP-вызовы в `orchestrator.py` или сырой `_monitored_urlopen` в провайдерах. | 
| **Application / Bridge** | Пакет `src/launcher/` (`runtime.py`, `config.py`, `autostart.py`, `launch_argv.py`, `launched_time.py`, `game_loop.py`, `macos_login.py`, `macos_window.py`, `macos_presence.py`, `macos_status.py`, `status_controller.py`, `tray.py`, `http_server.py`, `tracking_loop.py`, `process_match.py`, `api_helpers.py`, `api_library.py`, `api_library_scan.py`, `api_timeline.py`, `api_achievements.py`, `api_system.py`, `api.py`, `main.py`) + тонкая точка входа `launcher.pyw` в корне | Точка входа (`.pyw` без консоли и shebang), boot-логирование и Win32-утилиты (`launcher/runtime.py`), потокобезопасная атомарная работа с `app_config.json` (`launcher/config.py`), локальный HTTP-сервер `127.0.0.1:<port>` с allowlist `ui/*` и `games/*` (`launcher/http_server.py`), фоновый цикл трекинга `TrackingController` (`launcher/tracking_loop.py`, общий каркас в `game_loop.py`), единый резолв имён процессов (`launcher/process_match.py`), автозапуск через реестр Windows и LaunchAgent macOS (`launcher/autostart.py`), системный трей Windows (`launcher/tray.py`) и строка меню macOS (`macos_status.py`) через `StatusController` (`status_controller.py`; подписи пунктов и кнопки трекинга — `tracking_action_label()`, меню — `status_menu_labels()` там же), учёт запуска без захвата (`launched_time.py`; опрос в `tracker/macos_probe.py`, `macos_presence.py` подключает boot-лог и `set_gamepad_unavailable_hook`), кадр окна Cocoa (`macos_window.py`; переход на главный поток AppKit один — `run_on_appkit_main_thread`, ответ без Foundation задаёт `fallback`: подъём окна считает поток главным, снятие иконки меню — нет), вход в систему macOS (`macos_login.py`), разбор argv (`launch_argv.py`), общие хелперы (`launcher/api_helpers.py`), `LauncherApi` с единым контрактом `{"ok": bool}` (`launcher/api.py`). | Тяжёлая логика парсинга, OCR, расчётов аналитики или бизнес-правил; неатомарные `.write_text()`/`.write_bytes()`; прямой обход `LauncherApi` / `BoundedStatCache` без инвалидации кэшей. | 
| **Presentation (UI)** | Папка `src/ui/` (`index.html`, слоистый CSS `src/ui/css/`: `tokens.css`/`base.css`/`components.css`/`views.css`/`modals.css`/`utilities.css`, 15 нативных ES-модулей `src/ui/js/`: L0 `api.js`/`utils.js`, L1 `state.js`, L2 `ui_primitives.js`, L3 `sidebar.js`/`session.js`/`timeline.js`/`timeline_modals.js`/`achievements.js`/`analytics.js`/`settings.js`/`library_modals.js`/`storage_modal.js`/`dev_health.js`, L4 `app.js`) | Модульный 100% офлайн-интерфейс без сборщика: оболочка + 18 a11y-модалок (`src/ui/index.html`), слоистый CSS на дизайн-токенах (`src/ui/css/*.css`), делегирование событий (`data-action`/`data-change`/`data-input`/`data-keydown`/`data-contextmenu`), сайдбар, карточки игр, Текущая сессия, Хронология и метки, Ачивки, Настройки, общая Аналитика, Dev-монитор (`Alt+F9` / `Ctrl+Shift+D`). | Внешние CDN/шрифты/скрипты; inline `on*=` обработчики; хардкодные hex-цвета вне `:root`; циклы и кросс-импорты между L3-модулями; прямое чтение файлов; `localStorage`/`sessionStorage`; системные `alert`/`confirm`/`prompt`. | 

Вспомогательные файлы:

* Пакет `tests/` — все тесты проекта (`unittest`, без сторонних библиотек, `tests/__init__.py` автоматически добавляет `src/` в `sys.path`): `tests/helpers.py`, архитектурные `tests/test_architecture_python.py` и `tests/test_architecture_frontend.py`, регрессионные `tests/test_regression_checks.py`, а также модульные `tests/test_tracker_core.py`, `tests/test_library_network_backup.py`, `tests/test_library_scanners_metadata.py`, `tests/test_library_achievements.py`, `tests/test_library_controls.py`, `tests/test_launcher_api_http.py`, `tests/test_macos_analogs.py`, `tests/test_macos_launcher.py`, `tests/test_macos_secrets.py` (всего 12 профильных тестовых модулей).

* `tests/test_architecture_python.py` и `tests/test_architecture_frontend.py` — архитектурные проверки Python (`ast`) и фронтенда (`ui/`): направление слоёв (`launcher` → `library` → `tracker`), запрещённые импорты, ацикличность (DFS с учётом относительных и ленивых импортов, игнорируя `if TYPE_CHECKING:`), единообразие модулей пакетов (`from __future__ import annotations` и явный `__all__`), единый запрет неатомарных `.write_text()`/`.write_bytes()` и неограниченных `.read_text()`/`.read_bytes()` во всех трёх пакетах (`tracker/`, `library/`, `launcher/`), единый шаблон `orchestrator.py` + `get_*()` во всех 4 подпакетах провайдеров, запрет тихих `except Exception: pass/continue` в `library/` и `launcher/`, запрет `eval()`/`exec()`/`shell=True`, запрет `from time import monotonic` в `tracker`, запрет `from urllib.request import urlopen` в `library`, запрет импорта корневых фасадов из `library/` и `launcher/`, проверка контракта публичных методов `LauncherApi`, AST-контроль порогов размера (модули `src/` ≤ 1000 строк, функции/методы ≤ 250 строк) и отсутствия неопределённых runtime-имён (`test_no_undefined_runtime_names_in_src`), неопределённых имён в аннотациях и неиспользуемых импортов в `src/` и `tests/` (`test_no_undefined_annotation_names_and_no_unused_top_level_imports`, `test_no_unused_or_duplicate_imports_in_tests`), отсутствие Linux-shebang в `launcher.pyw`, а также для `ui/`: удаление устаревших `game_launcher_ui.html` и `src/ui/styles.css`, синтаксис всех 15 `src/ui/js/*.js` через `node --input-type=module --check`, строгий DAG слоёв L0→L4 и валидность импортов, отсутствие inline `on*=`/`localStorage`/`alert`/`confirm`/`eval`/`new Function`/CDN, запрет `.csp-u*` и прямых `.style.* =` вне `ui_primitives.js`, `role="dialog"` + `aria-modal="true"` на всех модалках, запрет прямых `api()` вне `src/ui/js/api.js` и 100% соответствие `callApi()` методам `LauncherApi`, 0 хардкодных hex-цветов и `z-index` вне `tokens.css:root`, 100% определение всех используемых `u-*` классов в CSS (с запретом дублирующих `u-text-*`/`u-hidden` в пользу `u-c-*`/`is-hidden`), 100% покрытие делегированных `data-action`/`data-change`/`data-input`/`data-keydown`/`data-contextmenu`.

* `master_prompt.md` — мастер-промпт для LLM по генерации JSON-профилей; обновлять при любых изменениях схемы `GameProfile` или логики состояний.

* `.cursor/rules/` — короткие always-apply правила Cursor: `master-prompt.mdc` отправляет читать `master_prompt.md` с диска, `windows-canonical-ui.mdc` держит единый интерфейс. Это не копия `agents.md`. Правила разработки Cursor подхватывает из `agents.md` сам, дублировать их в `.cursor/rules` не нужно.

* `packaging/` (`pyinstaller_entry.py`, `game_time_tracker.spec`, `build_release.py`, `game_time_tracker_macos.spec`, `build_macos_dmg.py`), `README.md`, `pyproject.toml`, `requirements-build.txt`, `.gitignore`, `.gitattributes`, `.github/` (`pull_request_template.md`, `workflows/ci.yml`, `workflows/release.yml`) — единый контур Git и CI. Матрица `test` в `ci.yml` — `ubuntu-latest`, `windows-latest` и `macos-15-intel` (один и тот же `unittest`; `macos-latest` — arm64, GitHub часто не выдаёт раннер). Релиз: `verify` на Windows, `verify-macos` на `macos-15-intel`, портативная сборка (`PyInstaller --onedir` → `GameTimeTracker-vX.Y.Z-win64-portable.zip` + `SHA256SUMS.txt`) и DMG на `macos-15-intel` только после обоих прогонов (`README.md`; образ x86_64). `opencv-python` в `pyproject.toml` ограничен `sys_platform == 'win32'`: на macOS захвата кадра нет, `cv2` в `tracker/capture.py` опционален, спецификация DMG его не собирает. Пин Windows-сборки остаётся в `requirements-build.txt`. Сбой ad-hoc `codesign` в `build_macos_dmg.py` печатает stderr и прерывает сборку DMG.

## 2. Структура хранения данных

* **`app_config.json`** — геометрия окна (`window`), фильтры/сортировка/ширина сайдбара (`ui`), сетевые настройки (`network`: `offline_mode`, `enabled_sources`, `ra_api_key`), расписание авто-бэкапа (`auto_backup`) и системные флаги (`app`). Переносимый JSON-экспорт/импорт (`build_portable_app_settings` / `apply_portable_app_settings` в `src/launcher/config.py`) и `merge_portable_app_config_bytes()` (`src/library/backup_merge.py`) никогда не экспортируют и не перезатирают секреты (`CONFIG_SECRET_KEYS`/DPAPI), `window`, локальные пути (`auto_backup.target_dir`/`last_*`) и `app.autostart`.

* **`games/<slug>/`** — изолированный каталог каждой игры:

  * `meta.json` — метаданные, магазин, пути, `launch_uri`/`launch_args`, HLTB, `store_playtime_sec`, `rating`/`review`/`completed`, `custom_cover`, `custom_icon`, `hidden`, закреплённые `metadata_source_ref`/`hltb_source_ref`.

  * `profile.json` — профиль `GameProfile` (пороги, языки OCR, `keywords`, `custom_states`).

  * `timeline.jsonl` — append-only журнал (`interval`, `event`, `session_summary`).

  * `annotations.json` — пользовательские метки периодов (поддержка вложенности `parent_id`, `segments`, `active`, `is_test`).

  * `achievements.json` — каталог и прогресс ачивок (типы `event`/`cumulative`/`constraint`, `confidence`, `progress_current`/`progress_target`, `user_note`).

  * `session_last.json` — эфемерный кэш последней сессии (не включается в `.zip`-бэкап).

  * `session_debug.log` — диагностический лог текущей/последней игровой сессии (Tier 0–3 + решения, без сырых клавиш, лимит 5 МБ, перезаписывается только при новом запуске игры; не включается в `.zip`-бэкап и не отдаётся по HTTP).

  * `timeline_cache.json` — производный state-agnostic индекс-кэш по сессиям поверх `timeline.jsonl` (валидируется по `(size, mtime_ns)`, не включается в `.zip`-бэкап и не отдаётся по HTTP).

  * `assets/` — кэшированные `hero.*`, `icon.*` и `assets/achievements/*` (иконки ачивок локально для офлайна, в `.zip` не пакуются).

* **`logs/launcher_boot.log`** — пошаговый лог старта и перенаправленный `stdout`/`stderr` под `pythonw.exe` (единая ротация 1 МБ через `tracker.io_utils.rotate_log_file`).

* **`logs/integration_errors.log`** — постоянный журнал сбоев внешних и локальных интеграций (ротация 1 МБ).

**Единый файл запуска:** править именно `launcher.pyw`, не создавать дублирующий `launcher.py` рядом.

## 3. Обязательные инварианты по слоям

### 3.0. «Красная линия» безопасности и совместимости с античитами (АБСОЛЮТНЫЕ ЗАПРЕТЫ)

Чтобы приложение никогда не вызывало подозрений у античитов (EAC, BattlEye, Vanguard, Ricochet, VAC) и антивирусов и не могло превратиться в кейлоггер, в кодовой базе (`src/` и `launcher.pyw`) **принципиально запрещено** (закреплено AST-тестом `test_red_line_no_anticheat_invasive_apis_in_src`):

* **Никакого чтения/записи памяти процессов:** запрещены `ReadProcessMemory`, `WriteProcessMemory`, `NtReadVirtualMemory`, `NtWriteVirtualMemory`, `VirtualAllocEx`, `CreateRemoteThread`, `OpenProcess` с флагами `PROCESS_VM_READ`, `PROCESS_VM_WRITE`, `PROCESS_VM_OPERATION`, `PROCESS_ALL_ACCESS` (допустим только read-only `PROCESS_QUERY_LIMITED_INFORMATION`).
* **Никаких инъекций и оверлеев:** запрещены DLL-инъекции, хуки DirectX/Vulkan `Present` и рисование оверлеев поверх чужих процессов.
* **Никаких глобальных хуков ввода:** запрещены `SetWindowsHookEx` / `SetWindowsHookExW` / `SetWindowsHookExA`, `WH_KEYBOARD_LL`, `WH_MOUSE_LL`. Сбор ввода допускается только через безопасный allowlist-опрос ролевых клавиш (`GetAsyncKeyState` по профилю) + XInput + `GetCursorPos`/`GetClipCursor` строго пока окно целевой игры в фокусе.
* **Приватность ввода (Privacy by Design):** анализ паттернов ввода работает только в RAM (кольцевой буфер агрегированных ролей, мгновенный сброс при `UNFOCUSED`/`NOT_RUNNING`). Сырые нажатия клавиш, символы и текст **никогда** не пишутся в `timeline.jsonl`, логи или бэкапы.
* **Никакой блокировки сейвов и конфигов игр:** внешние конфиги управления и текстовые логи игр читаются строго в read-only режиме с ограничением размера (`read_text_bounded`), запретом симлинков и UNC-путей (`\\host\...`).

### 3.1. Ядро трекинга и `timeline.jsonl` (`src/tracker/*`)

* **Проверки ОС:** сравнение `sys.platform` только в `platform_gate.py`. Остальной `src/` и `packaging/` читают `IS_WINDOWS`, `IS_MACOS`, `IS_LINUX` и флаги `SUPPORTS_*` оттуда (реэкспорт `IS_WINDOWS` из `capture` и `library.models` для старых импортов не использовать). Имя `darwin` / `win32` из этих флагов заново не собирается. «Трей или строка меню» — `SUPPORTS_SYSTEM_TRAY or SUPPORTS_MENU_BAR`.

* **Атомарная запись:** любая перезапись `timeline.jsonl` и JSON-файлов выполняется через временный файл + `flush()` + `os.fsync()` + `os.replace()`.

* **Безопасность при активном трекинге:** перед любой внешней записью или перезаписью `timeline.jsonl` под `self._lock` и `tr.jsonl_logger.io_lock` (строгий порядок блокировок: `self._lock` → `tr.jsonl_logger.io_lock`, никогда не захватывать во время DXGI/OCR) обязательно вызывать `tr.jsonl_logger.close_in_place_interval()`, чтобы не повредить смещение открытого in-place интервала. Если изменение касается текущей живой сессии (`session_id == tr.jsonl_logger.session_id`), синхронизировать `tr.accumulator`.

* **Фокус без захвата (`GAMEPLAY`):** на macOS учёт запуска передаёт метку `presence` (`front` / `idle` / пусто) аргументом `GameTimeTracker.step(presence=...)`. Опрос AppKit, Quartz и IOHID живёт в `tracker/macos_probe.py`; `launcher/macos_presence.py` подключает `set_presence_log(boot_log)` и `set_gamepad_unavailable_hook`. `front` пишет `GAMEPLAY`, как чистая игра в Windows, без DXGI и OCR. Простой на macOS — минимум из Quartz (клавиатура и мышь) и геймпада с порогами профиля, теми же, что XInput в `get_idle_seconds`: игра только с контроллера не становится AFK, пока ввод не затихнет дольше `idle_timeout_sec`. Снимок переднего плана (имя и jar/dll) снимается один раз за тик в `_LaunchedTimePlatform.observe()`, как фокус в `_WindowsLivePlatform.observe()`. `_session_idle_seconds()` (Quartz и `IOHIDManagerCopyDevices`) вызывается только если эта игра на переднем плане: пока она свёрнута, HID не обходится, и нажатие геймпада в другом окне не обновляет `_last_gamepad_mono` и не сбрасывает AFK. Нет модуля Quartz — `idle_seconds()` возвращает 0.0, но `main` до учёта вызывает `_abort_if_macos_runtime_missing` и выходит, поэтому сессия с этим нулём не пишется. Сбой вызова уже импортированного Quartz пишется в лог один раз и считается бесконечным простоем: передний план без живого геймпада — AFK, а не GAMEPLAY. Нечисловой простой в `describe_presence` тоже не становится нулём: метка `idle`. Опрос геймпада ставит `IOHIDManager` на run loop текущего потока трекинга (`IOHIDManagerScheduleWithRunLoop`) и прокручивает цикл перед `IOHIDManagerCopyDevices`. Значение из `IOHIDDeviceGetValue` — borrowed-ссылка IOKit: число читается, а `CFRelease` на ней не вызывается, иначе счётчик падает и процесс завершается при опросе контроллера. Если `IOHIDManagerOpen` возвращает ошибку, менеджер снимается с run loop и освобождается через `CFRelease`; флаг недоступности не ставится, следующий опрос создаёт менеджер после паузы. Созданный менеджер освобождается и когда run loop или `kCFRunLoopDefaultMode` пусты — до `Open`. `IOHIDManagerUnscheduleFromRunLoop` возвращает `void`. `OSError` загрузки IOKit или CoreFoundation отключает геймпад до конца процесса без диалога: на обычном Mac эти библиотеки уже в системе, сбой пишется в лог один раз. Диалог висит только на `ImportError` модулей `objc` или `Foundation`: один раз зовётся `set_gamepad_unavailable_hook`, потому что сэмплов геймпада нет и игра только с контроллера пишется как AFK по простою Quartz. Перед выходом поток снимает менеджер (`release_gamepad_monitor`); следующий старт создаёт его на новом потоке. Менеджер с чужого run loop не читается: иначе список устройств пуст, в минимум попадает только Quartz, и сессия пишется как AFK. Старые интервалы `FOCUSED` при чтении считаются `GAMEPLAY`. Имена хостов java, javaw и dotnet — константа `HOST_PROCESS_NAMES` в `system_probe.py`, суффикс jar или dll — `HOST_RUNTIME_SUFFIXES` из той же таблицы. Для этих хостов передним считается только тот процесс, в чьей командной строке есть jar или dll этой игры; маркеры других процессов не используются. Общий basename (`client.jar`, один и тот же `Game.dll`) передний план не даёт обеим играм: в копии профиля для матчинга лежит путь от папки установки (`1.20.1/client.jar`), и совпадение идёт по нему. То же правило у списка запущенных, живого статуса, «Закрыть игру» и `is_running` в `step` (`process_names_match` / `runtime_markers_match`): имя хоста `java`, `javaw` или `dotnet` само по себе совпадением не является и не проверяется раньше хвоста пути; `dotnet` исключается из матчинга так же, как `java` и `javaw`. Если хвост пути есть и у профиля, и у этого java/dotnet, голое имя jar/dll не участвует. Вторая версия не считается запущенной и не пишется как UNFOCUSED; `terminate` получает только процесс со своим хвостом. Если у процесса хвоста нет, остаётся basename. Метка не пишется полем на экземпляр трекера. Копия профиля в `_LaunchedTimePlatform.create_tracker` не переписывает `checkpoint_interval_sec` и не пишет файл профиля: живой цикл Windows это поле тоже не меняет.

* **Канонический `process` в JSONL:** `JsonlSessionLogger` пишет `GameProfile.process_name` как в `profile.json`. `runtime_match_profile()` на macOS это поле не подменяет: Mach-O, jar, dll и усечённый comm дописываются только в `process_names` копии для матчинга. Усечённый comm (15 и 16 символов) считает `macos_comm_aliases()` в `macos_bundle.py`: тот же список у сканера бандла и у копии профиля. Лаунчер, хост java/javaw/dotnet, `.exe`/`.app`/`.bat`/`.cmd`, `.dylib`/`.so` и jar/dll из cmdline не режутся. Усечения добавляются и когда в профиле уже лежит полное имя бинарника. Путь jar/dll от папки установки тоже только в этой копии; basename в копии остаётся, но сравнение не пересекает весь список имён. `.exe` / `.app` / имя лаунчера из матчинга исключаются (`_omit_primary_from_match`, в файл не пишется). `_enabled_games()` оставляет каждую включённую игру по `slug`, даже если рантайм общий (`client.jar`).

* **События и обратная совместимость:**

  * Имя события смерти в JSONL — `"event": "death"` (в парсерах сравнивать регистронезависимо: `str(rec.get("event") or "").lower() == "death"`).

  * Новые события всегда получают `event_id`; для старых записей без `event_id` использовать детерминированный `death_event_id(rec)`.

* **Точность аналитики:**

  * Интервалы, пересекающие границы часа/полуночи, резать через `_split_interval_by_hour()`.

  * `custom_states_map` сопоставлять регистронезависимо (`.lower()`).

  * При `exclude_tests=True` вычитать только фактическое пересечение с `is_test`-метками (`_merged_overlap_seconds`).

  * Календарь активности и рекорд дня красятся по `real_play_sec`, если ОС опрашивает фокус (`SUPPORTS_FOCUS_POLLING`: Windows и macOS, `activity_heatmap_color()`). `heatmap_color="launched"` остаётся только без опроса фокуса (Linux): там чистая игра не отличается от «процесс запущен». `by_game` и самая длинная сессия и там считаются по `real_play_sec`.

* **Охрана эвристик OCR:**

  * Нечёткий поиск `DEATH` (`_fuzzy_contains_death_phrase`) допускается только для `DEATH.strong` длиной ≥ 8 симв. на коротких экранах (≤ 80 симв.); для коротких фраз (< 10 симв.) обязательно совпадение числа слов (защита от `YOU DID IT`).

  * Досрочная отмена быстрого опроса смерти допустима только при активности игрока (`idle_sec < 1.5`).

  * `ScreenAnalyzer` отправляет ошибки `dxcam`/OCR и причины пропуска OCR в `log_callback`, а не в `print()`.

* **Безопасность импорта профиля, лимиты и `in_place` JSONL:** `parse_imported_profile_json()` использует `loads_json_bounded()` и жёсткие лимиты (`PROFILE_JSON_MAX_BYTES=5 МБ`, `PROFILE_JSON_MAX_DEPTH=16`, `PROFILE_MAX_KEYWORDS_PER_LIST=250`, `PROFILE_MAX_KEYWORD_LEN=120`, `PROFILE_MAX_CUSTOM_STATES=32`, `PROFILE_MAX_TEMPLATES=64`, `PROFILE_MAX_OCR_LANGS=16`), по умолчанию игнорирует `jsonl_log_file`/`output_file` и отбрасывает UNC-пути / неразрешённые расширения в `template_paths`; `JsonlSessionLogger.log_interval(in_place=True)` проверяет неизменность размера файла перед `truncate()`. Для ограниченного чтения файлов и JSON во всех слоях использовать `read_bytes_bounded()` (параметр `read_len` читает только начало файла и не снимает лимит размера), `read_text_bounded()`, `loads_json_bounded()` и `read_json_file_bounded()` из `src/tracker/io_utils.py`.

### 3.2. Библиотека, интеграции и безопасность (`src/library/*`)

* **Защита от Path Traversal:** любая работа с `slug` обязана проходить через `validate_slug()` / `_validate_slug()` (`^[a-z0-9][a-z0-9_-]{0,63}$`) и проверку `resolved.relative_to(games_dir.resolve())`. Каталоги Horizon и Minecraft из `APPDATA`, `LOCALAPPDATA`, `PROGRAMFILES`, `ProgramFiles(x86)` и `XDG_DATA_HOME` проходят `is_unc_or_control_path` в той же функции (`_env_dir`). `GTT_APP_DIR` для папки данных `.app` проверяется там же: UNC не становится `app_dir`.

* **Политика сети и приватность:**

  * Все внешние HTTP-вызовы проводить через `_monitored_urlopen` (с лимитом `max_bytes` / `HTTP_MAX_RESPONSE_BYTES` / `HTTP_MAX_IMAGE_BYTES` и `_SafeRedirectHandler` против SSRF-редиректов).

  * Перед сетевыми запросами проверять `is_offline_mode()` и `is_source_enabled("<source>")` — в том числе для ачивок и картинок.

  * Никогда не логировать секреты (например, `ra_api_key` в query-параметрах и `Authorization` в заголовках) в `NetworkMonitor` или `logs/integration_errors.log` — использовать `sanitize_url_for_log()` и `sanitize_headers_for_log()` из `library/network.py`. Секреты в `app_config.json` (`CONFIG_SECRET_KEYS` в `src/library/secrets.py`) шифровать на диске через Windows DPAPI (`dpapi:<base64>`) с прозрачной миграцией, нечитаемый блоб никогда не отдавать как строку `dpapi:...` и не перезатирать без действия пользователя. На macOS значение лежит в связке ключей (`keychain:<имя>`): лаунчер включает бэкенд через `enable_keychain_backend()`. Пока бэкенд недоступен, чтение не вызывает `SecItemCopyMatching`, а очистка и откат не вызывают `SecItemDelete`. Сбой записи (отмена `-128`, отказ `-25293`, запрет UI `-25308`, ошибка `CryptProtectData`) не подменяет блоб или ссылку `keychain:` открытым текстом: `save_network_policy` не переписывает файл и откатывает память, `set_network_policy` возвращает `code="secret_protect_failed"`. Если ссылка `keychain:` уже есть в файле, новое значение пишется в отдельную запись, а ссылка переключается только вместе с JSON. Сбой `write_config_atomic` удаляет эту новую запись и не трогает прежнюю — даже если открытый текст в память не попал или удаление новой записи само получило отмену. Файл по-прежнему читает старое значение, сохранение не считается успехом, API отвечает `code="config_write_failed"`. Прежняя запись удаляется только после успешной записи JSON. Очистка ключа идёт тем же путём: пустая строка не шифруется, а имя из текущей ссылки `keychain:` (в том числе ротированное `ra_api_key_<hex>`) ставится в очередь `retire` и удаляется только после успешного JSON через `delete` активного бэкенда, а не по логическому имени поля и не прямым вызовом `keychain_store`. Выключенная связка и блоб DPAPI к Security не обращаются: перенесённый `keychain:` при очистке не даёт `ModuleNotFoundError`. Сбой `delete` (`OSError`, `ValueError`, `ImportError`) пишется в `INTEGRATION_HEALTH` и не отменяет уже записанный JSON. Подмена в тестах — один `set_secret_backend` (протокол `protect` / `unprotect` / `delete`), без `GTT_KEYCHAIN`. Во фронтенд отдавать только write-only снимок `get_public_network_policy()` без сырого `ra_api_key`.

* **Наблюдаемость («не ломаться тихо»):**

  * Запрещено молча глотать ошибки парсинга/сети/БД пустым `except: pass`.

  * Реальные сбои (HTTP 4xx/5xx, таймаут, смена схемы/HTML при `200 OK`, Cloudflare 403, битый JSON/VDF/SQLite) фиксировать в `INTEGRATION_HEALTH` и возвращать понятную причину в UI.

  * При переборе резервных зеркал/эндпоинтов (обложки, иконки, пути HLTB) не шуметь на промежуточных `404` — писать ошибку в `INTEGRATION_HEALTH`, только если не сработал ни один вариант.

* **Данные игр:**

  * Не удалять игры из библиотеки при их удалении с диска — помечать через `is_game_installed()`.

  * Не перезаписывать ручную обложку (`custom_cover: true`) без явного действия пользователя.

  * Сравнивать версии численно (`_pick_newer_version`) только когда оба кандидата — сопоставимый semver `X.Y[.Z]` с `major < 100` (не ломать Steam `buildid` и не перебивать версией движка `2022.x`).

  * Аргументы запуска разбирать через `shlex.split(..., posix=False)`; `launch_uri` проверять через `is_safe_launch_uri()` (белый список игровых схем, запрет `file://` и UNC), локальные пути запуска/папки — через `is_safe_local_executable_path()` и `is_safe_local_dir_path()`. На Windows `is_safe_local_executable_path()` разрешает только `.exe` и блокирует `FORBIDDEN_WINDOWS_EXECUTABLES`, в том числе имя из этого списка под лишним бинарным суффиксом (`cmd.exe.exe`). Скрытое расширение скрипта снимается до этого разрешения, поэтому `exploit.py.exe` и `evil.bat.exe` на Windows тоже запрещены. На POSIX/macOS дополнительно блокирует системные интерпретаторы и LOLBins по basename (`sh`, `bash`, `zsh`, `dash`, `osascript`, `open`, `curl`, `wget`, `python`/`python2`/`python3`/`pythonw`, включая версии вроде `python3.12`, `python3.13t`, `pythonw3.11`, `perl5.34` и `ruby3.2`, а также `perl`, `ruby`, `sudo`, `launchctl`, `env`) и расширения скриптов (`.command`, `.scpt`, `.scptd`, `.applescript`, `.workflow`, `.pkg`, `.sh`, `.bash`, `.zsh`, `.py`, `.pyw`, `.pl`, `.rb`); бандл `.app` игры и бинарник без расширения остаются допустимыми. Суффиксы `.exe`, `.app`, `.bin` и `.appimage` снимаются по кругу, поэтому `Python.app` и `python.exe.app` запрещены, а расширение скрипта под ними (`exploit.py.exe`, `run.sh.app`) тоже. Запуск бандла и «открыть папку» собирают `open` по-разному. Запуск: `resolve()` (путь с `/`), затем `--args`, затем `shlex.split(..., posix=False)`; `-g`/`-n` остаются после `--args`, `open` их себе не забирает. URI — один аргумент `["open", uri]` после `is_safe_launch_uri`. «Открыть папку»: каталог `.app` или с `Contents/Info.plist` → `["open", "-R", абсолютный путь]`, обычная папка → `["open", абсолютный путь]`. Абсолютный путь с `-` в имени (`/.../-Game.app`) Finder показывает и не запускает; относительное `-Game.app` флагом `open` не передаётся. URL и пути иконок ачивок валидировать через `is_safe_remote_image_url()` и `relative_to(ach_dir)`.

* **Бэкапы (`.zip`):** сохранять проверку SHA-256 (`manifest.json`), запрет дублирующихся `arcname`, белый список путей (защита от Zip-Slip), очистку секретов (`ra_api_key` и токены) из `app_config.json` (разбор до лимита чтения лаунчера `APP_CONFIG_JSON_MAX_BYTES` / `CONFIG_MAX_BYTES`, 2 МиБ, и глубины 16; документ больше этого размера или глубже не записывается, локальный `keychain:`/`dpapi:` остаётся), санитизацию `meta.json` и `profile.json` (`jsonl_log_file`/`output_file`/`template_paths`/`log_watch.path`), защиту от UNC/симлинков на входе при экспорте (с сохранением локального ключа при `replace`), лимиты размера (512 МБ архив / 64 МБ файл / 1 ГБ распаковка / 10 000 файлов), `os.fsync()` и атомарный `replace` через временную папку с обязательным `backup_before_restore.zip` (при сбое страховочной копии — прерывать операцию). В режиме replace прежний `games/` удаляется только после успешной записи `app_config.json`; если запись не удалась, каталог возвращается, и только тогда в ошибке сказано, что текущие данные сохранены. Если вернуть каталог не удалось, ответ называет `backup_before_restore.zip`, ставит `code="restore_rollback_incomplete"` и не сообщает, что откат уже сделан. Пока каталог `.games_rollback_*` ещё на диске, следующая замена не перезаписывает этот zip. Модалка при этом коде закрывается, выбранный архив сбрасывается, библиотека на экране перечитывается. `LauncherApi.restore_backup_zip` до возврата этой ошибки помечает список игр грязным (`_games_dirty` и сброс кэша резолва процессов), вызывает `_invalidate_game_caches`, `_reload_history_totals` и `load_network_policy`: каталог `games/` на диске уже из архива. В режиме merge JSON, который ещё предстоит записать целиком (новая игра или отсутствующий файл), разбирается до записи `app_config.json` и до создания каталогов; ошибка разбора возвращается без изменений на диске. `annotations.json` разбирается тем же потолком, что чтение библиотеки (`GAME_JSON_MAX_BYTES` — 16 МиБ, глубина 32): документ, который читатель не откроет, в каталог не пишется. Слияние `annotations.json` и `achievements.json` читает локальный файл с этими пределами и при ошибке разбора локальную копию не заменяет.

### 3.3. Лаунчер и Windows / `pywebview` (`launcher.pyw`)

* **Без Linux-shebang:** в первой строке `launcher.pyw` **не должно быть** `#!/usr/bin/env python3` (ломает двойной клик через `pyw.exe` на Windows из-за заглушки MS Store).

* **COM STA/MTA:** не импортировать и не инициализировать WinRT OCR на главном потоке до `webview.start()` — только в фоновом потоке.

* **Интроспекция `js_api`:** все внутренние атрибуты `LauncherApi` обязаны начинаться с `_` (`_window`, `_lib`, `_lock`, `_trackers` и т. д.). Публичные методы без `_` — только API-методы для фронтенда, возвращающие JSON-сериализуемый `dict` с ключом `"ok": bool`.

* **Локальный HTTP-сервер (`launcher/http_server.py`):** строго проверять заголовок `Host` (`127.0.0.1:<port>` / `localhost:<port>`, без пустого `Host`); отдавать только `/` и `/index.html` → `src/ui/index.html` (с заголовком `Content-Security-Policy: default-src 'self'; script-src 'self'; img-src 'self' data:; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'` (на macOS в `script-src` добавляется `'unsafe-eval'`: WKWebView применяет CSP к мосту pywebview, который собирается через `new Function`)), `ui/*` (`.html`/`.css`/`.js`/`.mjs`/`.svg`/`.png`/`.ico` с явным `Content-Type` и `Cache-Control: no-cache`), `app_icon.*` (`max-age=86400`) и изображения из `games/<slug>/assets/*` (`public, max-age=31536000, immutable`, с проверкой `validate_slug`), плюс `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` и `X-Frame-Options: DENY`; поддержка `HEAD`, явный `405 Method Not Allowed` (`Allow: GET, HEAD`) для прочих методов и лимит размера файла `MAX_STATIC_FILE_BYTES = 32 МБ` (`413`), запрет симлинков (`403`) и потоковую отдачу чанками по 64 КБ. Никакой отдачи `.json` / `.jsonl` по HTTP.

* **Повторный запуск:** второй экземпляр окно не создаёт. На Windows он шлёт трею `GameTimeTracker_ShowWindow`: трей вызывает `window.show()` и, если окно свёрнуто, `ShowWindow(SW_RESTORE)`. На macOS тот же сигнал — распределённое уведомление: строка меню вызывает тот же показ, что пункт «Открыть Game Time Tracker» (`window.show()` и разворот из Dock через `deminiaturize_` только при `isMiniaturized()`). Если подписка на это уведомление не прошла, `MacStatusController.start` возвращает False и показывает диалог: иконка остаётся, второй экземпляр окно не поднимает, повторный `start` пробует подписаться снова. `window.restore()` и `window.maximize()` на этом пути не вызываются: Cocoa `maximize()` ставит кадр на весь экран с `(0, 0)`, а `deminiaturize_` само шлёт `restored`. Это `restored` сбрасывает `maximized` только когда окно уже вышло из полноэкранного режима или zoom (`is_macos_window_maximized()` вернул False). Пока окно развёрнуто или AppKit не ответил, флаг не меняется и показ на диск не пишет. `is_macos_window_maximized()` считает развёрнутым и кадр pywebview 6.2.1 `maximize()`: `setFrame` на весь экран с `(0, 0)`, в том числе если AppKit ужал его до рабочей области. Этот ответ читают те же точки, что на Windows читают `IsZoomed`: `_on_resized`, `_on_moved` и `_on_closing`. pywebview вызывает `moved`, `resized` и `restored` с фонового потока; до AppKit обработчик переходит на главный поток (`run_on_appkit_main_thread`). Разворот своих окон и снятие иконки меню идут тем же переходом. С чужого потока `probe_macos_window_maximized` возвращает None и окна не трогает: `visibleFrame` оттуда даёт `NSInternalInconsistencyException` и сдвигает иконку строки меню. Полосы меню, иконка строки меню и кадры не больше 500×500 в расчёт maximized не входят. Если кнопка мыши отпущена, а окно лаунчера вылезло за экран после смены режима, `refit_macos_content_window` возвращает его внутрь и промежуточную позицию не записывает. Пока кадр развёрнут, новые ширина, высота и позиция не затирают сохранённые; если пользователь уменьшил окно, флаг становится ложным и в конфиг уходит уже новый размер. `None` ничего не перезаписывает, поэтому стартовый `setFrame` не стирает сохранённое развёрнутое состояние. Учёт игры этот путь не вызывает: в цикл уходит `fg_proc=""`, состояние берётся из `presence_state`.

* **Закрытие игры:** сначала мягкий `WM_CLOSE` + ожидание до 5 с, принудительное завершение (`force=True`) — только после явного подтверждения.

* **Иконка и консоль:** для `pywebview` на Windows использовать `.ico`; при `sys.stdout is None` / `sys.stderr is None` (`pythonw.exe`) перенаправлять вывод в `logs/launcher_boot.log`.

* **Портативный frozen-режим (`PyInstaller --onedir`):** строго разделять `APP_DIR` (`BASE_DIR`, каталог `.exe` — только пользовательские данные `games/`, `logs/`, `app_config.json`) и `BUNDLE_DIR` (`sys._MEIPASS`, `_internal/` — read-only `src/ui/` и встроенные `app_icon.*`); не писать файлы внутрь `BUNDLE_DIR`; кэш Edge WebView2 (`storage_path`) выносить в `%LOCALAPPDATA%\GameTimeTracker\WebView2`; поддерживать флаг `--self-check` для headless smoke-проверки собранного `.exe` в CI и собранного `.app` на macOS (импорт `objc`, `PyObjCTools`, `Cocoa`, `AppKit`, `Foundation`, `WebKit`, `Security` и `Quartz` — тот же набор, что `macos_runtime_module_names()` и сборка DMG (`pyobjc-framework-UniformTypeIdentifiers` не входит: pywebview при `ImportError` не вызывает `setAllowedContentTypes_`, диалоги передают пары расширений): без WebKit (`pyobjc-framework-WebKit`) окно не поднимается, без Security связка ключей пишет секрет открытым текстом, без Quartz `main` выходит до учёта, и сессия с простоем 0.0 не пишется, без pyobjc-core и pyobjc-framework-Cocoa нет строки меню, повторный запуск не поднимает окно, а игра только с контроллера пишется как AFK); версию синхронизировать между `pyproject.toml` и `src/launcher/runtime.py:APP_VERSION`.

### 3.4. Фронтенд и UX (`src/ui/index.html`, `src/ui/css/*.css`, `src/ui/js/*.js`)

* **100% офлайн:** никаких внешних `<script>`, `<link>`, шрифтов или CDN.

* **Безопасность шаблонов и делегирование событий:** весь пользовательский/внешний текст пропускать через `esc()` (экранирует `&`, `<`, `>`, `"`, `'`). Inline-обработчики (`onclick=`, `onchange=`, `onerror=` и т. п.) запрещены — все события обрабатываются через единый делегатор (`data-action`, `data-change`, `data-input`, `data-keydown`, `data-contextmenu`, `data-img-fallback`) и `createActionRegistry()` в `src/ui/js/ui_primitives.js` (там же единое контекстное меню игры `openGameContextMenu()` и закрытие модалок по `mousedown` ЛКМ на backdrop).

* **Диалоги и слои (`z-index`):**

  * Не использовать системные `alert()` / `confirm()` — только `showToast()` и `appConfirm()`.

  * Строгая иерархия слоёв: обычные модалки (`100`) < вложенные модалки поверх других (`#deathModal`: `130`) < диалог подтверждения (`#appConfirmModal`: `150`) < тосты (`200`).

  * Клавиша `Escape` закрывает **верхнюю** открытую модалку по `z-index`; все 18 модалок имеют `role="dialog"`, `aria-modal="true"` и `aria-labelledby`/`aria-label`, а `ui_primitives.js` обеспечивает автофокус первого поля, focus-trap по `Tab`/`Shift+Tab` и возврат фокуса при закрытии.

* **Единый интерфейс и состояния (эталон — Windows):** канон продукта — версия Windows. Тексты, экраны, подписи и состояния сессии одни на всех ОС; отдельный вариант интерфейса или свой набор состояний для macOS не заводить. Ветвление по платформе допустимо только в механизме (трей / строка меню, DPAPI / связка ключей, автозапуск, наличие DXGI/OCR) и обязано отдавать те же экраны, действия и подписи `GameState`, что видит Windows. Подписи механизма не называют реализацию ОС: «Автозапуск при входе в систему», «Системное хранилище ключей», «Исполняемый файл». Диалоги старта и ошибка URI тоже: ни «Windows и macOS», ни PyObjC, AppKit, Foundation, WebKit, ни список имён модулей. Текст исключения пишется в `logs/launcher_boot.log`. Подпись «Запустить трекинг» / «Остановить трекинг» одна: `tracking_action_label()`; кнопка берёт её из `tracking_toggle_label` ответа `get_bootstrap` и `get_live_state`, суффикс «(авто)» только у кнопки. Старый интервал `FOCUSED` в хронологии подписывается и красится как `GAMEPLAY`. Фильтр выбора файла оставляет маску `*.exe` / `*.app`. Правило всегда действует: `.cursor/rules/windows-canonical-ui.mdc`.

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

  * **Именование без префиксов версий и этапов:** запрещено добавлять в имена модулей, классов, функций, методов и тестов префиксы/теги версий и этапов (`v48`, `v43`, `backlog_v2`, `stage_1`, `phase_2` и т. п.) — использовать только смысловые имена (закреплено AST-тестом `test_no_version_or_stage_prefixes_in_identifiers`).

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

### Правило «20% усилий — 80% результата» в разработке

* **Фокус на главном эффекте:** сначала выбирать самое простое и надёжное решение, которое закрывает ~80% пользовательской или архитектурной ценности за ~20% сложности — через переиспользование готовых примитивов (`src/ui/js/ui_primitives.js`, `src/tracker/io_utils.py`, `src/launcher/api_helpers.py`, `BoundedStatCache`, существующие `Protocol` + `orchestrator.py`).
* **Никакого оверинжиниринга:** не создавать лишние абстракции «на вырост», дублирующие обёртки или декоративные микро-улучшения в ущерб ядру (точность трекинга/OCR и аналитики `timeline.jsonl`, атомарность хранения и бэкапов, безопасность внешних границ и «Красная линия» античитов).
* **Оптимизации только по замерам:** не усложнять код преждевременной оптимизацией без подтверждения узкого места через встроенный Dev-монитор (`Alt+F9` / `Ctrl+Shift+D`, `src/ui/js/dev_health.js`), журналы `logs/launcher_boot.log` / `logs/integration_errors.log` или профилирование на реальной библиотеке.

### Политика ревью и критерий остановки

* **Гейт по серьёзности (Severity Gate):**
  * **P0 / P1 (править обязательно):** реальные баги, падения, потеря/порча данных, гонки в обычных пользовательских сценариях, нарушения слоёв/AST-инвариантов, реальные уязвимости на границе внешних данных (сеть, импорт ZIP/JSON/HTML/CSV, запуск внешних процессов).
  * **P2 (править только попутно в уже открытом файле):** косметическая унификация, замена рабочего старого хелпера на новый без влияния на поведение.
  * **P3 (не править):** теоретические edge-cases и микро-hardening с околонулевой вероятностью.
* **Модель угроз (локальный десктоп):** приложение работает локально для одного пользователя. Защищаем границы **внешнего ввода** (HTTP-ответы, бэкапы/импорты, пользовательский UI, локальный HTTP-сервер). Не тратить итерации на сценарии, предполагающие, что злоумышленник уже имеет доступ на запись в локальную ФС пользователя (например, подмена локальных манифестов магазинов).
* **Область проверки по умолчанию:** после стабилизации архитектуры глобальные ревью не запускать — проверять только изменённые файлы (`diff`) и затронутые ими контракты. Глобальный аудит допустим только после крупного архитектурного рефакторинга.
* **Право закрыть ревью без правок:** если P0/P1 не найдено, прямо фиксировать «Критичных проблем нет, правки не требуются», а не добирать список из P2/P3.

### Дополнительные инварианты поддержания целостности
* **Доменные миксины `LauncherApi`:** новые публичные API-методы добавлять строго в профильный миксин (`api_library.py` — библиотека/профили/метаданные/запуск, `api_library_scan.py` — сканирование магазинов и фоновый импорт, `api_timeline.py` — аналитика/сессии/метки/смерти, `api_achievements.py` — ачивки/импорт, `api_system.py` — настройки/сеть/здоровье/бэкапы/трекинг), а не напрямую в `src/launcher/api.py` (где остаются только `__init__`, базовые свойства/кэши, `get_bootstrap` и `get_live_state`). Хранить mutable-состояние на уровне класса миксинов запрещено — всё состояние инициализируется в `LauncherApi.__init__`.
* **Строгий CSP (`style-src 'self'`), слоистый CSS и единые примитивы (`ui_primitives.js`):** в `src/ui/index.html` и `src/ui/js/*.js` запрещены inline `style="..."`, `<style>`, `setAttribute("style", ...)`, `.cssText`, сгенерированные классы `.csp-u*` и прямые присваивания `.style.* =` вне `ui_primitives.js`. Статические стили разложены по `src/ui/css/{tokens,base,components,views,modals,utilities}.css` (утилиты `.u-*` и `.is-hidden` в последнем слое `utilities.css`) (в `views.css` и `modals.css` запрещены `!important` и дублирующиеся базовые селекторы) (без хардкодных `#hex` и `z-index` вне `tokens.css:root`); показ/скрытие выполняется через `setHidden()` / `.is-hidden`, а динамические значения — через `setElStyle()` и `data-dyn-*` (`_DYN_STYLE_SELECTOR`). Для кнопок, пустых состояний, загрузки, ошибок и ленты сессий использовать `withBusyButton()`, `renderEmptyState()`, `renderLoadingState()`, `renderErrorBanner()` и `renderSessionsFeedCard()` (проверяется тестом `test_ui_primitives_adopted_across_l3_modules`).
* **Инвариант кэширования (`BoundedStatCache`):** все файловые кэши в `src/library/` и `src/launcher/` (`_game_cache`, `_achievements_cache`, `_annotations_cache`, `_active_ann_base_cache`, `_analytics_cache`) используют общий потокобезопасный `BoundedStatCache` и `file_stat_sig()` (`(st_size, st_mtime_ns)`) из `src/tracker/io_utils.py` с LRU-ограничением и явной инвалидацией во всех mutating-методах, сопровождаясь регрессионным тестом на `cache hit`, инвалидацию и LRU-вытеснение. Кэш резолва имён процесса (`process_match._RESOLVE_CACHE`) — тот же `BoundedStatCache`: запись живёт 10 с, а `_games_dirty = True` вызывает `clear_resolve_cache()`.
* **Единый контракт ошибок и валидации `slug` в `LauncherApi`:** все публичные методы `LauncherApi` возвращают ответы только через `api_ok()` / `api_err()` / `api_from_result()` / `normalize_api_result()` (при `ok=False` и не `cancelled` гарантированы синхронные `error` и `message` + опциональный `code`; сырые `return {"ok": ...}` в `api*.py` запрещены и проверяются AST-тестом). В `src/ui/js/api.js` `callApi()` нормализует `res.error || res.message` и подавляет `onError` при `cancelled: true`; в L3-модулях запрещены ad-hoc цепочки `res.message || res.error`. Все публичные `slug`-методы `LauncherApi` валидируют `slug` на границе через `@require_valid_slug` / `validate_api_slug` (возвращают `code="invalid_slug"` без `ValueError` и до открытия системных диалогов).
* **Лимиты импорта внешних данных (`achievements_import.py`):** все форматы импорта (JSON/HTML/CSV/TSV/текст) ограничены по размеру (`ACH_IMPORT_MAX_BYTES=10 МБ`), глубине JSON (`ACH_IMPORT_MAX_DEPTH=16`), числу записей (`ACH_IMPORT_MAX_ITEMS=5000`, при превышении — жёсткая ошибка с `code="import_limit_exceeded"`) и длине полей (`name ≤ 200`, `description ≤ 1000`, `user_note ≤ 300`).
* **Пороги декомпозиции и единый шаблон провайдеров:** все модули в `src/` ≤ 1000 строк и все функции/методы ≤ 250 строк (закреплено AST-тестом `test_module_and_function_size_limits`). Новые сканеры, провайдеры метаданных, источники ачивок и парсеры управления добавлять как отдельные модули в подпакеты `src/library/{scanners,metadata,achievements,controls}/` по соответствующему `Protocol` с единым контрактом оркестратора (`Tuple` + `get_*()` + `list_*()`), общими `build_http_headers()` / `_http_get_text()` из `src/library/network.py`, `loads_json_bounded()` и `has_symlink_in_path()` и `is_unc_or_control_path()` из `src/tracker/io_utils.py`; все ключи `INTEGRATION_HEALTH.record_ok/record_error` обязаны быть зарегистрированы в `INTEGRATION_SPECS` (проверяется AST-тестом).

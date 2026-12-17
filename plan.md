# PLAN.md — Текущий статус и очередь задач

## Текущее состояние
- **Версия:** `1.1.0` (портативная Windows-сборка `packaging/`, синхронизирована между `pyproject.toml` и `src/launcher/runtime.py`).
- **Архитектура:** чистый `src/`-layout с четырьмя изолированными слоями (`src/launcher/` → `src/library/` → `src/tracker/` + офлайн-фронтенд `src/ui/`: 6 слоёв CSS `tokens/base/components/views/modals/utilities`, 15 нативных ES-модулей L0→L4, строгий CSP `style-src 'self'; img-src 'self' data:`), единая точка входа `launcher.pyw`.
- **База проверок:** **229/229** тестов (`python -W error::SyntaxWarning -m unittest discover -s tests -v`), `ruff check`, синтаксис всех 15 ES-модулей (`node --input-type=module --check`).
- **Завершённые вехи:**
  - `v1.0.0`: модульный рефакторинг монолитов, унификация контрактов `LauncherApi` ↔ `callApi()`, потокобезопасный `BoundedStatCache`, производный `timeline_cache.json`, DPAPI-шифрование секретов, Tier 0–2 сигналы и «Красная линия» античитов, 8 сканеров магазинов/эмуляторов, авто-бэкапы и аудит стабилизации.
  - `v1.1.0`: полировка UI и навигации (закрытие модалок по `mousedown`, единое контекстное меню `#gameContextMenu`, быстрый фильтр избранного, скрытие игр), недельный календарь активности Пн–Вс, общий `renderSessionsFeedCard()` со скроллом, сортировка ачивок, CSP-безопасный сервис превью (`media_preview.py`) и раздельная настройка обложки/иконки (`#gameMediaModal`), переносимый экспорт/импорт настроек (`gtt-app-settings` v1) и полная синхронизация профилей/фильтров, системный трей Windows (`tray.py`) + автостарт (`autostart.py`) + `#appSettingsModal`, PR-контур CI (`.github/pull_request_template.md`, `changes` + `build-check`) и диагностический лог текущей сессии (`session_debug.log`).

## Очередь задач

_Очередь пуста — все запланированные задачи релиза `v1.1.0` завершены._

### Завершённые улучшения после `v1.1.0`
- Объединение игр (`LauncherApi.merge_games` / `GameLibraryManager.merge_games` / `merge_game_directories` + `#mergeGameModal` с подсказкой целевой игры по `strip_demo_suffix` и перепривязкой `process` в переносимых записях `timeline.jsonl`/`annotations.json`) и защита шага 4 `find_matching_game` от ложной склейки игр одного магазина с разными `app_id`.
- Оптимизация скролла карточки игры при запущенной 3D-игре: удалены `backdrop-filter: blur(8px)` с `.pill` и `will-change: scroll-position`, добавлен точечный `patchOverviewLiveTotals()` без пересборки `innerHTML` каждую секунду, а `withPreservedScroll()` сужен до реальных скроллируемых контейнеров (`_INNER_SCROLL_SELECTOR`).
- Исправлено зависание модалки сканирования ПК (`#scanModal`) на 5%: в `api_library_scan.py` добавлены машинные коды занятости (`scan_in_progress` / `import_in_progress`) и пошаговое логирование сканеров с таймингом; в `library_modals.js` разделены таймеры сканирования и фонового импорта (последовательный `setTimeout` с остановкой при закрытии модалки), добавлены сброс `#scanConfirmBtn`, защита от двойного клика, переподключение к активному скану и вывод ошибок через `renderErrorBanner()`; в `annotate_scanned_games()` / `find_matching_game()` устранён повторный `list_games()`, в `ea.py` ограничен обход по глубине и времени, а в `xbox.py` добавлена фильтрация только локальных дисков (`DRIVE_FIXED`).

- Исправлены 3 регрессии библиотеки и запуска: (1) скрытые позиции (`meta.hidden`) исключены из `live_sessions`/`active_labels` в `get_live_state()` и из селектора/карточек «Текущей сессии» в `session.js`; (2) введены единые проверки `stores_conflict()` и `is_launch_uri_compatible_with_store()` (`models.py`), запрещено кросс-магазинное перезатирание одной игры в `find_matching_game()`/`update_game_from_scan()`/`apply_scanned_games()`/`merge_local_scan_into_meta()`, а несовместимые `launch_uri` (например `steam://` у GOG) автоматически очищаются и помечаются к исправлению в сканере; (3) в `GameLibraryManager.launch_game()` добавлен штатный запуск через Windows UAC (`ShellExecuteW` с `runas`) при `WinError 740` и понятное русское форматирование ошибок запуска (`_format_launch_os_error`) без сырого `[WinError 740]`.

### Технические заметки на следующий цикл
- `src/tracker/engine.py` занимает 995 строк при AST-пороге `≤ 1000` строк: перед добавлением новой логики в трекер вынести часть вспомогательных методов в отдельный модуль `src/tracker/`.
- `src/library/manager.py` занимает 991 строку при AST-пороге `≤ 1000` строк: перед добавлением новых методов вынести логику запуска (`launch_game`) в отдельный модуль `src/library/launcher_exec.py`.

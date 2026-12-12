## Что изменено
- Краткое описание изменений и затронутых модулей.

## Связанный этап / задача
- Этап из `plan.md`:

## Обязательный чек-лист (`agents.md`)
- [ ] Прогнаны все Python-тесты без предупреждений: `python -W error::SyntaxWarning -m unittest discover -s tests -v`
- [ ] Проверена чистота кода линтером: `ruff check src tests launcher.pyw packaging`
- [ ] Проверен синтаксис всех ES-модулей фронтенда (если менялся `src/ui/js/`): `for f in src/ui/js/*.js; do node --input-type=module --check < "$f"; done`
- [ ] Добавлены регрессионные / модульные тесты в профильный модуль `tests/`
- [ ] Соблюдены архитектурные инварианты: направление слоёв (`launcher` → `library` → `tracker`), строгий CSP (`style-src 'self'; img-src 'self' data:`), отсутствие inline-стилей и хардкодных цветов вне `tokens.css:root`, «Красная линия» античитов, лимиты размера файлов/функций и отсутствие префиксов версий/этапов в идентификаторах
- [ ] Обновлены `agents.md` / `plan.md` / `master_prompt.md` (если изменились слои, контракты, статусы задач или схема `GameProfile`)

# План реализации

[Дорожная карта](ROADMAP.md) · [Резерв задач](BACKLOG.md) · [Требования и сценарии](../README.md#поведение-приложения)

## Текущая работа

Следующий функциональный этап пока не выбран. Последняя завершённая работа —
обновление [графа коммитов](../specs/graph.md).

При старте согласованного этапа добавьте сюда пункт «в работе» со ссылкой
на спецификацию и критериями приёмки. При завершении перенесите его
в подходящий чек-лист, отметьте результат и приложите ссылку на проверки.
Предложения для оценки остаются в [резерве](BACKLOG.md).

## Чек-лист этапов

- [x] Этап 0. Структура проекта, [зависимости](../../pyproject.toml) и [CI](../../.github/workflows/ci.yml)
- [x] Этап 1. [Core и работа с Git без GUI](../architecture/ARCHITECTURE.md#1-core)
- [x] Этап 2. Базовая отрисовка [графа](../specs/graph.md)
- [x] Этап 3. [Рабочая директория](../specs/changes.md) и [коммиты](../specs/commits.md)
- [x] Этап 4. [Ветки и переключение](../specs/branches.md)
- [x] Этап 5. Слияние, rebase и [конфликты](../specs/conflicts.md)
- [x] Этап 6. [Удалённые репозитории и синхронизация](../specs/branches.md)
- [x] Этап 7. [Stash](../specs/commits.md) и [дополнительные инструменты](../specs/git-tools.md)
- [x] Этап 8. [Undo/Redo и история действий](../specs/undo-redo.md)
- [x] Этап 9. [Конфигурация и темы](../specs/configuration.md), завершён в F14
- [x] Этап 10. [Тестирование и стабилизация](../testing/TEST_PLAN.md)
- [x] Обновление [графа коммитов «Ветки слева»](../specs/graph.md).
  Адаптивные колонки, подсветка предков, переходы по истории, обновление WIP
  и плавные анимации в обеих темах. [Сценарии проверки](../testing/scenarios/graph.md#tc-graph-ui-01).

## Дополнительные серии

| Серия | Состояние | Где проверить |
|---|---|---|
| F01–F15 | Завершены | [Исходный перечень](../archive/plans/FEATURE_ROADMAP.md#8-учёт-выполнения), [сценарии по темам](../testing/TEST_PLAN.md#сценарии-по-темам) |
| R0–R9, репозитории по SSH | Завершены | [Возможности и ограничения](../specs/remote-repositories.md), [проверки](../testing/scenarios/remote-repositories.md) |
| Исправления по аудиту GitKraken | Чек-лист закрыт | [План и результаты](../archive/plans/GITKRAKEN_IMPLEMENTATION_PLAN.md), [регрессии](../testing/scenarios/regressions.md) |

Даты, старые значения счётчиков и отчёты прогонов сохранены в
[журнале реализации](../archive/plans/IMPLEMENTATION_PLAN.md).
Ранние обозначения R1–R4 из [update1](../archive/updates/update1/PLAN.md)
относятся к ревью и стабилизации, их нумерация независима от этапов SSH.

## Исправления по ревью a1077c8

Завершены 29 декабря 2026 года. В архиве сохранены
[соответствие 12 пунктов тестам](../archive/audits/REVIEW_A1077C8.md#что-исправлено-и-чем-проверять)
и [условия проверки](../archive/audits/REVIEW_A1077C8.md#объём-проверки).

- [x] Защита веток и файлов при [Reset и Merge](../specs/branches.md) · [проверки после Fetch](../../tests/viewmodels/test_fetched_branch.py)
- [x] Завершение операций, [отмена и повтор](../specs/undo-redo.md) · [cherry-pick и Revert](../../tests/viewmodels/test_pick_history.py) · [Ignore](../../tests/viewmodels/test_ignore_command.py)
- [x] Выбор строк и удаление файла в [редакторе конфликтов](../specs/conflicts.md) · [проверки редактора](../../tests/ui/test_conflict_workflow.py)
- [x] Общий снимок панелей и фоновый Merge · [смена HEAD и подгрузка](../../tests/viewmodels/test_snapshot_consistency.py) · [слияние](../../tests/viewmodels/test_main_viewmodel_merge.py)
- [x] Оптимизация графа и истории файлов · [методика](../testing/performance.md) · [результаты](../archive/audits/REVIEW_A1077C8.md#контрольные-замеры)
- [x] Обновлены [оглавление](../README.md) и [карта кода](../architecture/source-map.md). Проверены ссылки и сохранены номера требований.

## Исправления по ревью ccf7597

Завершены 29 декабря 2026 года. [План и критерии приёмки](../archive/plans/REVIEW_FIX_PLAN.md)
и [результаты по группам](../archive/audits/REVIEW_FIX_RESULTS.md) сохранены в архиве.

- [x] 0. Перенос [15 вариантов ревью в тесты](../archive/plans/REVIEW_FIX_PLAN.md#распределение-15-проверок-ревью) и исходные замеры
- [x] A. [Сохранность файлов](../specs/changes.md) и [истории](../specs/undo-redo.md) · [проверки A1–A7](../archive/audits/REVIEW_FIX_RESULTS.md#что-изменилось-и-чем-проверять)
- [x] B. [Фоновые операции](../architecture/background-tasks.md) и [подгрузка истории](../specs/graph.md#graph-001-окно-истории)
- [x] C. [Память графа](../specs/graph.md) · [замеры B и C](../archive/audits/REVIEW_FIX_RESULTS.md#замеры-b-и-c)
- [x] D. [Границы слоёв и исполнение команд](../architecture/decisions/0002-session-commands.md) · [проверка исполнителя](../../tests/viewmodels/test_command_execution.py)
- [x] E. [CI и итоговая приёмка](../testing/TEST_PLAN.md) · [результаты на Ubuntu и Windows](../archive/audits/REVIEW_FIX_RESULTS.md#приёмка-e3)

Для прежних ссылок сохранены переходы со страниц [плана](REVIEW_FIX_PLAN.md)
и [отчёта](REVIEW_FIX_RESULTS.md).

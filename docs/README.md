# Документация git-py

[Функции и проверки](#поведение-приложения) · [Архитектура](#устройство-приложения) · [Планы и отчёты](#планы-и-история) · [Как вести документацию](#как-обновлять-документацию)

| Задача | С чего начать |
|---|---|
| Установить и запустить клиент | [Установка](../README.ru.md#установка) · [Первые шаги](../README.ru.md#первые-шаги) · [English README](../README.md) |
| Проверить, доступна ли операция | [Локальная и SSH-вкладки](specs/remote-repositories.md#что-доступно-в-каждой-вкладке) · [Репозитории SHA-256](../README.ru.md#репозитории-sha-256) |
| Изменить функцию | [Справочник разработчика](PROJECT_GUIDE.md) · [Карта кода](architecture/source-map.md) · [Ближайшие тесты](PROJECT_GUIDE.md#где-менять-и-что-проверять) |
| Проверить изменение | [Запуск тестов](testing/TEST_PLAN.md#запуск) · [Матрица CI](testing/TEST_PLAN.md#что-запускается-в-ci) · [Замеры](testing/performance.md) |
| Разобраться в изменениях после ревью | [Статус работ](planning/IMPLEMENTATION_PLAN.md#текущая-работа) · [Исправления и тесты](archive/audits/REVIEW_A1077C8.md#что-исправлено-и-чем-проверять) · [Открытые вопросы](planning/BACKLOG.md#технические-вопросы) |

## Устройство приложения

- [Архитектура](architecture/ARCHITECTURE.md) описывает слои Core, ViewModel и UI.
  [Карта кода](architecture/source-map.md) помогает найти реализацию.
- [Правила разработки](architecture/DEVELOPMENT_RULES.md) задают требования
  к командам, обработке ошибок, интерфейсу и проверкам.
- [Фоновые задачи](architecture/background-tasks.md) описывают очередь записи,
  мониторинг, потоки и освобождение файлов.
- [ADR-0001](architecture/decisions/0001-reset-to-remote.md) объясняет границы
  отмены при сбросе локальной ветки к удалённой.
- [ADR-0002](architecture/decisions/0002-session-commands.md) описывает проверку
  состояния перед записью и регистрацию результата в истории сессии.

## Поведение приложения

| Тема | Действующая спецификация | Как проверить |
|---|---|---|
| Окно и вкладки | [Меню и сессии](specs/interface.md) | [Окно и клавиши](testing/scenarios/settings.md#главное-меню-и-горячие-клавиши) |
| Фоновые задачи | [Доступность команд](specs/interface.md#фоновые-чтения-и-доступность-команд) | [Очередь и закрытие вкладки](testing/TEST_PLAN.md#фоновые-операции-и-закрытие-сессии) |
| Настройки | [Ключи, темы и диагностика](specs/configuration.md) | [Темы и перенос настроек](testing/scenarios/settings.md#темы-сочетания-клавиш-и-перенос-настроек-f14) |
| Граф | [Связи, цвета, WIP и stash](specs/graph.md) | [Сценарии графа](testing/scenarios/graph.md), [HEAD и подгрузка](testing/scenarios/graph.md#согласованность-снимков-и-страниц) |
| История | [Поиск, сравнение и Reflog](specs/history.md), [история файла](specs/history.md#история-файла-f01) | [История и восстановление](testing/scenarios/history.md), [версии файла и blame](testing/scenarios/history.md#tc-file-history-01) |
| Изменение истории | [Cherry-pick и Revert](specs/history.md#локальный-cherry-pick-и-подготовка-revert), [интерактивный rebase](specs/history.md#интерактивный-rebase-f10) | [Отмена и повтор](testing/scenarios/history.md#проверка-истории-cherry-pick-revert-и-ignore), [Revert commit](testing/scenarios/history.md#tc-revert-01), [rebase](testing/scenarios/history.md#интерактивный-rebase-f10) |
| Ветки | [Ветки, теги и синхронизация](specs/branches.md) | [Ветки](testing/scenarios/branches.md), [теги](testing/scenarios/history.md#создание-тегов-из-контекстного-меню-графа) |
| Удалённая ветка | [Переход и Reset](specs/branches.md#переход-на-удалённую-ветку-и-сброс), [Merge](specs/branches.md#перенос-веток) | [Проверки после Fetch](../tests/viewmodels/test_fetched_branch.py), [границы отмены](specs/undo-redo.md#undo-006-сеть-и-локальные-ссылки) |
| Файлы | [Изменения, diff и staging](specs/changes.md), [Ignore](specs/changes.md#ignore) | [Сценарии файлов](testing/scenarios/changes.md), [правила Ignore](testing/scenarios/changes.md#ignore) |
| Коммиты | [Коммит, Amend, хуки и stash](specs/commits.md) | [Коммит и отмена](testing/scenarios/changes.md#undo-и-redo-обычного-коммита), [Amend](testing/scenarios/changes.md#исправление-последнего-коммита-f07), [хуки](testing/scenarios/changes.md#хуки-git-при-commit-и-amend-f15), [stash](testing/scenarios/branches.md#восстановление-файлов-и-записей-stash) |
| ИИ | [Создание сообщения коммита](specs/ai-commit-messages.md) | [Генерация](testing/scenarios/changes.md#ии-сообщения-коммитов) |
| Конфликты | [Встроенный редактор и ИИ](specs/conflicts.md) | [Конфликты и продолжение](testing/scenarios/conflicts.md) |
| Отмена | [Гарантии Undo и Redo](specs/undo-redo.md) | [История и защита внешних правок](testing/TEST_PLAN.md#undo-и-redo) |
| Рабочие папки | [Управление worktree](specs/worktrees.md) | [Связанные папки](testing/scenarios/worktrees.md) |
| Сервер | [Доступные операции по SSH](specs/remote-repositories.md) | [Проверки R0–R9](testing/scenarios/remote-repositories.md) |
| Инструменты Git | [Подмодули, bisect и патчи](specs/git-tools.md) | [Подмодули](testing/scenarios/branches.md#подмодули-git-f13), [bisect](testing/scenarios/history.md#пошаговый-bisect-f12), [патчи](testing/scenarios/history.md#патчи-и-серии-f11) |

Если изменение затрагивает несколько панелей, проверьте
[сквозные сценарии](testing/scenarios/regressions.md). Для сравнения
скорости и памяти используйте [контрольные замеры](testing/performance.md#контрольные-замеры-ревью)
и [проверку открытия SSH-вкладки](testing/performance.md#граф-и-ssh-вкладка).

## Планы и история

| Вопрос | Документ |
|---|---|
| Какие этапы завершены и что в работе? | [План реализации](planning/IMPLEMENTATION_PLAN.md) |
| Что планируется дальше? | [Дорожная карта](planning/ROADMAP.md) |
| Какие идеи ещё предстоит оценить? | [Резерв задач](planning/BACKLOG.md) |
| Чем завершилось ревью `a1077c8`? | [Чек-лист](planning/IMPLEMENTATION_PLAN.md#исправления-по-ревью-a1077c8) · [12 исправлений и проверки](archive/audits/REVIEW_A1077C8.md) · [Результаты замеров](archive/audits/REVIEW_A1077C8.md#контрольные-замеры) |
| Чем завершилось ревью `ccf7597`? | [План исправлений](archive/plans/REVIEW_FIX_PLAN.md) · [Результаты и CI](archive/audits/REVIEW_FIX_RESULTS.md) |
| Как выглядели прежние решения и результаты проверок? | [Архив](archive/README.md) |

## Как обновлять документацию

Для работы с агентами см. [инструкции проекта](../AGENTS.md).

1. Найдите спецификацию функции и связанный сценарий. Измените их вместе
   с поведением приложения. Пользовательские команды и ограничения отражайте
   также в обоих корневых README.
2. Для новой функции возьмите [шаблон спецификации](specs/TEMPLATE.md).
   Существующие описания уточняйте при изменении функции. Сохраняйте номера
   требований и добавляйте проверку к каждому новому требованию.
3. Значимое архитектурное решение запишите отдельным нумерованным ADR в
   `architecture/decisions/`. Укажите контекст, решение, статус и последствия.
   При замене решения оставьте в прежней записи ссылку на новое.
4. Состояние этапа обновляйте в плане реализации. Перед переносом отчёта
   в архив вынесите действующие ограничения в спецификацию, воспроизводимые
   проверки в сценарии, открытые вопросы в резерв. Числа разовых прогонов
   остаются в отчёте с указанием условий.
5. При перемещении проверьте ссылки из обоих README, AGENTS, документов,
   комментариев и тестов. Используйте относительные пути с точным регистром.

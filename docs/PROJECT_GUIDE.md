# Справочник разработчика

[Оглавление](README.md) · [Карта кода](architecture/source-map.md) · [Текущая работа](planning/IMPLEMENTATION_PLAN.md#текущая-работа)

[Запуск](#стек-импорты-и-сборка) · [Путь команды](#как-проходит-команда) · [Модули и тесты](#где-менять-и-что-проверять) · [Команды проверок](#команды-проверок)

## Начало новой сессии

1. Прочитайте [AGENTS.md](../AGENTS.md). Сверьте `git status --short`, `git diff`
   и `git diff --cached`. Сохраните имеющиеся правки и состояние индекса.
2. Найдите [спецификацию и сценарий](README.md#поведение-приложения) функции.
   Перед изменением структуры изучите [архитектуру](architecture/ARCHITECTURE.md),
   [правила разработки](architecture/DEVELOPMENT_RULES.md),
   [план реализации](planning/IMPLEMENTATION_PLAN.md) и [план тестирования](testing/TEST_PLAN.md).
3. Выберите [модули и ближайшие тесты](#где-менять-и-что-проверять).
   При начале и завершении этапа меняйте чек-лист. Вместе с поведением
   обновляйте [требования и сценарии](README.md#как-обновлять-документацию).
   В [архиве](archive/README.md) сохранены сведения о прежних версиях.

## Стек, импорты и сборка

Установите Git и [окружение разработки](../README.ru.md#установка) с `.[dev]`.
Запускайте команды из корня проекта в активированном окружении.

```sh
python -m src.main
```

- Версии Python, PySide6 и pygit2, параметры pytest и Ruff заданы в
  [pyproject.toml](../pyproject.toml). Системный Git должен быть в `PATH`.
  [Сценарий Windows](../run_windows.cmd) использует найденный там `python`,
  передаёт аргументы и при ошибке оставляет окно открытым.
- Импортируйте от `src`, например `from src.core.models import FileChange`.
  Смешение с `from core...` может создать два экземпляра одного модуля.
  При добавлении подпакета обновите явный список `[tool.setuptools].packages`.
  Отдельной консольной команды пока нет.

## Как проходит команда

[MainWindow](../src/ui/main_window.py) получает сессию из
[RepoSessionRegistry](../src/viewmodels/repo_session.py).
[RepositoryPageWidget](../src/ui/widgets/repository_page.py) связывает панели
с её `MainViewModel`. При смене вкладки очередь записи, история и черновики
остаются в исходной сессии. При замене репозитория внутри модели сбрасываются
состояние, кэши и история.

Для примера проследите подготовку нескольких файлов к коммиту.

1. Панель передаёт выбранные пути в `MainViewModel.stage_files`.
   [ChangeIndexCommand](../src/viewmodels/file_commands.py) фиксирует выбор.
2. [SessionExecutor](../src/viewmodels/command_execution.py) проверяет допуск
   через `CommandProcessor`. В рабочем потоке открывается отдельный дескриптор.
   [Core](../src/core/index_batch.py) готовит и публикует один индекс на группу.
3. Поток GUI принимает только актуальный результат. Для локального Stage
   процессор сохраняет Redo и не создаёт шаг Undo. Панель получает обновлённые
   списки. При ошибке обновления повторно выполнять запись нельзя.

[Порядок фоновой работы](architecture/background-tasks.md) · [Правила истории](specs/undo-redo.md) · [Проверки перед записью](architecture/decisions/0002-session-commands.md)

## Правила изменения поведения

- Держите вызовы Git и обработку ошибок pygit2 в Core без Qt. ViewModel
  сообщает об ошибке через `error_occurred(str)`. Диалоги, подтверждение
  действий и буфер обмена остаются в UI.
- Оформляйте изменение Git как `GitCommand`. Определите, что произойдёт
  с обоими стеками при успехе и отказе. Сверяйте тип HEAD, ref, OID,
  индекс и затронутые файлы перед записью и восстановлением.
- Различайте индикатор чтения и запрет записи. Детали коммита можно читать
  параллельно со Stage. Вторую запись в занятой сессии отклоняйте.
  Для фонового результата проверяйте поколение сессии. Для страниц графа,
  навигации и мониторинга сверяйте также [ревизию снимка](../src/viewmodels/snapshot_coordinator.py).
- Настройки проходят через [config.py](../src/utils/config.py).
  Сохраняйте неизвестные ключи, сверяйтесь с [таблицей параметров](specs/configuration.md#ключи-и-значения).

## Где менять и что проверять

В таблице приведены начальные точки для разбора задачи.
Все модули по слоям перечислены в [карте кода](architecture/source-map.md).

| Задача | Реализация | Ближайшие проверки |
|---|---|---|
| Открытие, Fetch и обновление панелей | [SessionRefresh и SnapshotRequest](../src/viewmodels/session_refresh.py), [ревизия снимка](../src/viewmodels/snapshot_coordinator.py), [SessionSync](../src/viewmodels/session_sync.py) | [Одно чтение статуса](../tests/viewmodels/test_status_performance.py), [смена HEAD и старые ответы](../tests/viewmodels/test_snapshot_consistency.py), [сессии](../tests/ui/test_repo_sessions.py) |
| Выполнение команды, Undo и Redo | [GitCommand](../src/viewmodels/git_command.py), [CommandProcessor](../src/viewmodels/commands.py) | [Регистрация результата](../tests/viewmodels/test_command_execution.py), [границы отмены](testing/TEST_PLAN.md#undo-и-redo) |
| Файлы, staging и коммит | [Индекс](../src/core/index_batch.py), [модель панели](../src/viewmodels/commit_panel_viewmodel.py), [панель](../src/ui/widgets/commit_panel.py) | [Групповые операции](../tests/core/test_index_batch.py), [списки WIP](../tests/viewmodels/test_commit_panel_viewmodel.py), [коммит](../tests/viewmodels/test_commit_command.py), [хуки](../tests/viewmodels/test_commit_hooks.py) |
| Выбор коммита и diff | [MainViewModel](../src/viewmodels/main_viewmodel.py), [текст](../src/core/diff_alignment.py), [изображения](../src/core/image_diff.py) | [Асинхронная загрузка](../tests/viewmodels/test_commit_detail_async.py), [разбор патча](../tests/core/test_diff_parser.py), [виджет](../tests/ui/test_diff_view_widget.py), [просмотр diff](../tests/ui/test_diff_review.py) |
| История и граф | [Вершины истории](../src/core/repository.py), [расчёт общего числа](../src/core/history_count.py), [раскладка](../src/core/graph_v2.py), [таблица](../src/ui/widgets/graph_panel.py) | [Границы обхода](../tests/core/test_history_count.py), [Reflog](../tests/viewmodels/test_reflog.py), [цвета](../tests/core/test_visual_feat_regression.py), [отрисовка](testing/scenarios/graph.md), [замеры](testing/performance.md) |
| Ветки и worktree | [SessionBranches](../src/viewmodels/session_branches.py), [checkout](../src/core/checkout.py), [смена ссылки и HEAD](../src/core/branch_transition.py), [переход после Fetch](../src/core/remote_checkout.py) | [Upstream](../tests/viewmodels/test_branch_tracking_phase3.py), [занятая ветка](../tests/viewmodels/test_branch_worktree_checkout.py), [Reset и Merge](../tests/viewmodels/test_fetched_branch.py) |
| Cherry-pick и Revert | [Команды](../src/viewmodels/pick_commands.py), [состояние операции и индекс](../src/core/pick.py) | [Отмена и повтор](../tests/viewmodels/test_pick_history.py), [Revert commit из графа](../tests/ui/test_revert_commit.py) |
| Конфликты | [SessionConflicts](../src/viewmodels/session_conflicts.py), [модель редактора](../src/viewmodels/conflict_editor_viewmodel.py), [запись результата](../src/core/conflict_resolution.py) | [Выбор строк](../tests/viewmodels/test_conflict_editor.py), [индекс и рабочие файлы](../tests/core/test_conflict_resolution.py), [продолжение операции](../tests/ui/test_conflict_workflow.py) |
| Вкладка SSH | [Транспорт](../src/core/remote/transport.py), [удалённая модель](../src/viewmodels/remote_repository_viewmodel.py) | [Возможности вкладок](specs/remote-repositories.md#что-доступно-в-каждой-вкладке), [сценарии R0–R9](testing/scenarios/remote-repositories.md) |
| Настройки и тема | [Импорт и экспорт](../src/utils/settings_transfer.py), [тема](../src/utils/theme.py) | [Перенос настроек](../tests/utils/test_settings_transfer.py), [состояние окна](../tests/ui/test_window_persistence.py) |

### Особые случаи

- **SHA-256.** При отказе libgit2 чтение выполняет [системный Git](../src/core/sha256_repository.py).
  Передавайте полный OID строкой. Для общего кода используйте `manager.head_info()`
  и `manager.storage`. Свойство `manager.repo` требует нативного репозитория.
  См. [поддерживаемые операции](../README.ru.md#репозитории-sha-256).
- **Merge.** В приложении все слияния идут через очередь записи.
  Для удалённой ветки [проверяйте второго родителя после Fetch](../tests/viewmodels/test_fetched_branch.py).
  Меню и перетаскивание передают `no_ff=True`. При возможном
  fast-forward сначала обновите индекс и рабочие файлы через SAFE checkout,
  затем создайте коммит. Обратный порядок может оставить старые версии
  в индексе. Проверьте [оба варианта](../tests/core/test_merge_no_ff.py)
  и [состояние незавершённого слияния](../tests/core/test_r1_1_merge_mid_state.py).
- **Синхронизация.** У `FetchCommand`, `PushCommand` и `PublishBranchCommand`
  нет шага Undo. Отдельно проверяйте [влияние на Redo](specs/undo-redo.md#undo-006-сеть-и-локальные-ссылки).
- **Сброс к удалённой ветке.** Подтверждение относится к проверенным версиям
  файлов и индекса. Undo возвращает локальные ссылки и upstream. Отброшенные
  правки утрачиваются. См. [ADR-0001](architecture/decisions/0001-reset-to-remote.md).
- **Worktree.** Отдельно проверяйте активную папку, соседнюю папку и другую
  вкладку. Внешнее переключение ветки должно обновлять её метку и при чистом
  рабочем дереве. См. [сценарии worktree](testing/scenarios/worktrees.md).

### Команды проверок

В PowerShell начните с небольшой группы. Каждый раз выбирайте новый путь
для `--basetemp`, поскольку pytest очищает этот каталог.

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
$base = Join-Path ([IO.Path]::GetTempPath()) ('gp-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
python -m pytest -q --basetemp $base tests/core/test_index_batch.py tests/viewmodels/test_command_execution.py
python -m ruff check src/ tests/
git diff --check
Remove-Item Env:QT_QPA_PLATFORM
```

В Bash задайте `QT_QPA_PLATFORM=offscreen` перед командой pytest.
[План тестирования](testing/TEST_PLAN.md#запуск) описывает полный прогон,
короткий временный путь Windows и исключение реального SSH.
Для правок документации сверяйте ссылки, команды, тесты и поведение с кодом.

### Фикстуры и изоляция

[Общие фикстуры](../tests/conftest.py) создают временные репозитории и подменяют
SSH. В UI-тестах передавайте `MainWindow(config_path=tmp_path / "config.json")`.
При `config_path=None` окно не сохраняет состояние. Изолируйте чтение настроек
в отдельных ViewModel. Дожидайтесь сигналов через `qtbot`. На Windows
`conftest.py` задаёт `QT_QPA_FONTDIR`, если переменная ещё не установлена.

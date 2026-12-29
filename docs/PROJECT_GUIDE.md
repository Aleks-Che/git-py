# Справочник разработчика

[Оглавление](README.md) · [Карта исходного кода](architecture/source-map.md) · [Спецификации](README.md#поведение-приложения) · [Сценарии тестирования](testing/TEST_PLAN.md)

## Начало новой сессии

1. Прочитайте [AGENTS.md](../AGENTS.md). Сверьте задачу с рабочей копией
   через `git status --short`, `git diff` и `git diff --cached`. Сохраняйте
   существующие изменения, в том числе частично добавленные в индекс.
2. Перед изменением структуры изучите [архитектуру](architecture/ARCHITECTURE.md),
   [правила разработки](architecture/DEVELOPMENT_RULES.md),
   [план реализации](planning/IMPLEMENTATION_PLAN.md) и [план тестирования](testing/TEST_PLAN.md).
3. Выберите спецификацию и ближайшие тесты в таблице ниже. Сопоставьте поведение
   с кодом. В [архиве](archive/README.md) зафиксированы прежние версии проекта.
4. Проверьте установку `.[dev]` по [русскому README](../README.ru.md).
   Запишите, какие проверки запускались и что осталось непроверенным.
5. При начале и завершении этапа меняйте чек-лист в плане реализации.
   Обновляйте затронутую спецификацию и сценарий проверки в той же задаче.

Основной README ведётся на английском, его русская версия и проектные документы
в `docs/` — на русском.

## Стек, импорты и сборка

При открытии SHA-256 `RepositoryManager.open()` использует системный Git,
если libgit2 отвергает формат. В `core/sha256_repository.py` чтение истории
возвращает те же `CommitInfo`, что и pygit2. Полный OID проходит через модели
как строка (64 шестнадцатеричные цифры для SHA-256). Для общей информации
о HEAD используйте `manager.head_info()`. Доступ к `manager.repo` требует
нативного backend. Поддерживаемые операции перечислены в [README.ru.md](../README.ru.md).
Проверка открытия по `Ctrl+O` использует временный checkout, а при заданной
`GIT_PY_SHA256_TEST_REPO` читает указанный существующий checkout.

- Python **3.10+**, PySide6 **≥ 6.5**, pygit2 **от 1.12 до 1.20 (не включая)**. Версии и настройки
  инструментов определены в [pyproject.toml](../pyproject.toml).
- `src` — имя верхнеуровневого Python-пакета. Импортируйте, например,
  `from src.core.models import FileChange`. Не смешивайте с `from core...`:
  разные пути могут создавать разные экземпляры одного Python-модуля.
- Запуск из корня: `python -m src.main`. В `pyproject.toml` нет console script;
  сборка использует setuptools и **явный список пакетов**. При добавлении
  подпакета обновляйте `[tool.setuptools].packages`.
- В Windows [run_windows.cmd](../run_windows.cmd) запускает `python -m src.main` из папки
  проекта через `python` из `PATH`, передаёт аргументы и сохраняет код завершения.
  При ошибке выполняет `pause`, чтобы сообщение было видно при двойном щелчке.
- Dev-зависимости: pytest, pytest-qt, pytest-asyncio, Ruff. В pytest заданы
  `testpaths = ["tests"]`, `pythonpath = ["src"]`, `qt_api = "pyside6"`.
  Editable-установка и запуск из корня сохраняют доступность пакета `src`.
- Ruff: длина строки 100, целевой Python 3.10; набор правил — в `pyproject.toml`.
- Git CLI необходим для чтения статуса, rebase, SSH clone/fetch/push и вспомогательных операций.
  Обёртки находятся в `core/operations.py`. GitPython сейчас не используется
  и не входит в зависимости.
- [CI](../.github/workflows/ci.yml) запускает Ruff и pytest с Qt offscreen.
  Ubuntu с Python 3.10/3.11/3.12 выполняет полный набор, Windows с Python 3.12
  выполняет выбранные проверки Git и жизненного цикла Qt. Реальный SSH исключён.

## Как проходит команда

```text
Виджет → метод MainViewModel → GitCommand → core.operations → RepositoryManager / Git
                               ↓
                     CommandProcessor: история
                               ↓
               обновление ViewModel → сигналы → виджеты
```

При первом открытии репозитория `MainWindow` получает сессию из
`RepoSessionRegistry`. Каждая сессия владеет своим `MainViewModel`, очередью
записи и историей команд. `RepositoryPageWidget` связывает панели с этой
моделью. При переключении вкладок история и черновики остаются в своей сессии.
При смене репозитория внутри модели сбрасываются состояние, кэши и история.

[Модель сессий](specs/interface.md) · [Фоновые задачи](architecture/background-tasks.md) · [Undo и Redo](specs/undo-redo.md)

| Сценарий | Где искать |
| --- | --- |
| Открытие и обновление репозитория | `MainViewModel.open_repository`, `set_repository`, `SessionRefresh.load_repository_data`, `SnapshotRequest.read` |
| Статус и коммит | `CommitPanelViewModel` → `MainViewModel.commit_changes` → `CommitCommand` |
| Граф | `RepositoryManager.get_history_window` → `GraphViewModel` → `graph_v2.build_graph` → `graph_to_dicts` → `GraphTableWidget` |
| Выбор коммита и diff | `selection_changed`, `request_commit_detail`, `request_commit_file_diff` → `RightPanel` / `DiffViewWidget` |
| Ветки и tracking | `RepositoryManager.branches` → `BranchPanelViewModel` → `LeftPanel`; операции — в `MainViewModel` |
| Конфликт | `MergeConflictError` или `read_conflict_state` → `conflict_state_changed` → `ConflictPanel` / `ConflictEditorWidget` |
| Undo/Redo | `MainViewModel.undo/redo` → `CommandProcessor`; обновление UI через `stack_changed` |

## Правила изменения поведения

- `core/` не импортирует PySide6. Модели и раскладка графа независимы от виджетов.
  Исключения pygit2 оборачиваются в доменные типы из `exceptions.py`.
- ViewModel использует Qt-сигналы, но не знает конкретных виджетов. Публичные
  действия называются глаголами; ошибки передаются через `error_occurred(str)`.
- Виджеты отображают состояние и передают действия. Новые изменяющие Git-операции
  оформляйте как `GitCommand` с регистрацией в `CommandProcessor`.
  Поведение команд без Undo описано [в правилах](architecture/DEVELOPMENT_RULES.md).
  Для фоновой записи см. [SessionExecutor](../src/viewmodels/command_execution.py)
  и [ADR-0002](architecture/decisions/0002-session-commands.md).
- У команды должны быть определены результат и границы отмены.
  `PushCommand`, `PublishBranchCommand` и `FetchCommand` имеют `is_noop=True` для истории Undo,
  выполняют Git-операцию, но не дают пользователю фиктивный откат.
  Ошибка Undo/Redo сохраняет команду для повторной попытки и передаётся через сигнал.
- При переписывании истории сохраняйте проверки HEAD/ref, индекса,
  tracked/untracked/ignored-файлов и дерева назначения. Undo не должен стирать
  изменения, появившиеся после исходной команды. Примеры — в `commands.py`
  и `operations.ensure_safe_tree_update`.
- Merge из меню и drag-and-drop передаёт `no_ff=True`; программный
  `merge_branch` сохраняет возможность fast-forward. Проверяйте оба сценария.
  При fast-forward с `no_ff=True` индекс и рабочие файлы обновляются через SAFE
  checkout **до** создания merge-коммита. После перемещения HEAD старые версии
  иначе воспринимаются как staged-правки и остаются в рабочей папке.
  Регрессии: `tests/core/test_merge_no_ff.py` (изменение/удаление/добавление,
  другая целевая ветка, отказ при пересечении с локальными правками,
  сохранение посторонних staged/unstaged-изменений).
- Пути, горячие клавиши и параметры интерфейса проходят через `utils/config.py`;
  сохраняйте неизвестные ключи при записи настроек.

## Где менять и что проверять

В [карте исходного кода](architecture/source-map.md) указаны полные пути.
Для настроек сверяйтесь с [таблицей ключей](specs/configuration.md#ключи-и-значения).
Для проверки различий между локальной и SSH-вкладками используйте
[матрицу возможностей](specs/remote-repositories.md#что-доступно-в-каждой-вкладке).

Пути тестов в таблице указаны относительно `tests/`.

| Задача | Основные модули | Ближайшие проверки |
| --- | --- | --- |
| [Git-операция и отмена](specs/undo-redo.md) | `core/operations.py`, `viewmodels/commands.py`, `main_viewmodel.py` | `core/test_operations.py`, соответствующие `viewmodels/test_*commands*.py`, `viewmodels/test_review_followup.py` |
| [Статус, staging, diff](specs/changes.md) | `repository.py`, `diff_parser.py`, `commit_panel_viewmodel.py`, `commit_panel.py`, `diff_view_widget.py` | `core/test_diff_parser.py`, `viewmodels/test_commit_panel_viewmodel.py`, `ui/test_commit_panel.py`, `ui/test_diff_view_widget.py` |
| [Сравнение текста и изображений](specs/changes.md) | `diff_alignment.py`, `image_diff.py`, `diff_preferences_viewmodel.py`, `split_diff_widget.py`, `image_diff_widget.py` | `core/test_diff_alignment.py`, `ui/test_split_diff.py`, `ui/test_diff_review.py`, `test_image_diff.py` в каждом слое |
| [Линии и цвета графа](specs/graph.md) | `core/graph_v2.py`, `graph_viewmodel.py`, `ui/widgets/graph_panel.py` | `core/test_graph_v2*.py`, `core/test_visual_feat_regression.py`, `ui/test_graph_widget.py`, `ui/test_graph_corners.py` |
| [Tracking и ветки](specs/branches.md) | `repository.py`, `branch_panel_viewmodel.py`, `main_viewmodel.py`, `left_panel.py` | `viewmodels/test_branch_tracking_phase3.py`, `viewmodels/test_main_viewmodel_remotes.py`, `ui/test_left_panel.py` |
| [Конфликты](specs/conflicts.md) | `operations.py`, `commands.py`, `main_viewmodel.py`, `conflict_panel.py`, встроенный редактор | `core/test_r1_1_merge_mid_state.py`, `viewmodels/test_review_followup.py`, `ui/test_conflict_workflow.py` |
| Async и Qt lifecycle | `async_worker.py`, `main_viewmodel.py`, `main_window.py` | `viewmodels/test_main_viewmodel_async_r2_2.py`, `viewmodels/test_commit_detail_async.py`, `ui/test_qt_lifecycle_r2_6.py` |
| [Хуки Git](specs/commits.md) | `commit_execution.py`, `commit_process.py`, `commit_hooks_viewmodel.py`, `commit_hooks_panel.py` | `test_commit_hooks.py` во всех четырёх каталогах, `core/test_commit_process.py`, `ui/test_commit_hooks_settings.py` |
| [Настройки, тема, вкладки](specs/configuration.md) | `config.py`, `theme.py`, `settings_transfer.py`, `appearance_panel.py`, `settings_dialog.py`, `repo_tabs_viewmodel.py` | `utils/test_config.py`, `utils/test_settings_transfer.py`, `ui/test_settings*.py`, `ui/test_window_persistence.py`, `ui/test_*theme.py`, `viewmodels/test_repo_tabs_viewmodel.py` |

### Особые случаи

- [Сброс до удалённой ветки](architecture/decisions/0001-reset-to-remote.md)
  выполняет `FetchAndCheckoutCommand(force=True)`. Undo восстанавливает ссылки.
  Явно отброшенные изменения рабочей папки восстановить этой командой нельзя.
- [Граф](specs/graph.md) рассчитывается в `core/graph_v2.py`.
  Активная таблица — `ui/widgets/graph_panel.py::GraphTableWidget`.
  Прежний `GraphWidget` сохранён для совместимости. Регрессии цветов, WIP
  и stash собраны в [сценариях графа](testing/scenarios/graph.md).
- При работе с [несколькими рабочими папками](specs/worktrees.md) различайте
  активную папку, соседнюю папку и другую вкладку. Внешнее изменение ветки
  должно обновлять её метку, даже если изменённых файлов нет.
- Для графа на 5000 коммитах измеряйте время раскладки отдельно от получения
  данных и отрисовки. Указывайте топологию и результат по
  [методике измерений](testing/performance.md).

### Команды проверок

Примеры предполагают активированное окружение с `.[dev]` и рабочий каталог
в корне проекта. Без активации заменяйте `python` на `.\.venv\Scripts\python.exe`
в PowerShell или `.venv/bin/python` в Bash.

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest tests/core/ tests/viewmodels/ tests/utils/
python -m pytest tests/ui/test_conflict_workflow.py
python -m pytest tests/core/test_graph_v2.py tests/ui/test_graph_widget.py
python -m ruff check src/ tests/
git diff --check
Remove-Item Env:QT_QPA_PLATFORM
```

Полный набор: `python -m pytest` с тем же offscreen-окружением.
Просмотр сценариев без запуска: `python -m pytest --collect-only -q`.
В Bash: `QT_QPA_PLATFORM=offscreen python -m pytest`.
На Windows для Git CLI выбирайте короткий уникальный `--basetemp` вне репозитория:
длинные пути тестовых папок могут ломать rebase/fetch с `Filename too long`.
Например, в PowerShell можно создать имя через
`Join-Path ([IO.Path]::GetTempPath()) ('gp-' + [guid]::NewGuid().ToString('N').Substring(0, 8))`.
Не указывайте существующий пользовательский каталог: pytest очищает `--basetemp`.
Выбирайте связанные с изменением тесты; полный набор нужен для общей регрессии,
а изменение документации проверяется по ссылкам, командам и соответствию коду.

### Фикстуры и изоляция

В [tests/conftest.py](../tests/conftest.py) определены:

- `tmp_git_repo` — путь к пустому временному репозиторию с веткой `main`;
- `committed_repo` — `RepositoryManager` с двумя коммитами и файлом `hello.txt`;
- `make_commit` — фабрика коммитов для нужной топологии истории.

Фикстуры используют `tmp_path` и pygit2; `core.autocrlf=False` изолирует
байтовые проверки от глобальной настройки разработчика. Сетевые сценарии
строятся на локальном bare-репозитории или моках. Не используйте рабочий
репозиторий пользователя как тестовый.

Qt-тестам нужен event loop даже без видимых окон. Для ожидания сигналов
и фоновых результатов используйте средства `qtbot`. Тесты конфигурации передают
`MainWindow(config_path=tmp_path / "config.json")`; `config_path=None` отключает
сохранение окна. Чтение конфигурации в отдельных ViewModel изолируйте отдельно.
На Windows `conftest.py` задаёт `QT_QPA_FONTDIR`, если он ещё не задан:
геометрические и пиксельные тесты зависят от доступных шрифтов.

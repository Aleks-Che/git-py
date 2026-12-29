# Карта исходного кода

Основные файлы по слоям. [Справочник разработчика](../PROJECT_GUIDE.md) связывает задачи с проверками.

```text
git-py/
├── AGENTS.md                       # краткие инструкции для агентов
├── README.md                       # обзор, установка и запуск на английском
├── README.ru.md                    # русская версия README
├── pyproject.toml                  # зависимости, пакеты, pytest, Ruff
├── LICENSE
├── .github/workflows/ci.yml
├── src/
│   ├── main.py                     # QApplication, тема, MainWindow
│   ├── core/
│   │   ├── repository.py           # RepositoryManager: репозиторий и чтение состояния
│   │   ├── sha256_repository.py     # системный Git для репозиториев SHA-256
│   │   ├── operations.py           # публичные обёртки Git и операции над историей
│   │   ├── git_config.py           # адрес из конфигурации Git
│   │   ├── head_state.py           # полный ref, OID, тип HEAD, проверка незавершённых операций
│   │   ├── checkout.py             # проверка обеих вершин и обновление рабочего дерева
│   │   ├── file_deletion.py        # проверка типа и версии, удаление группы с откатом
│   │   ├── index_batch.py          # буквальные пути, временный индекс, публикация под блокировкой
│   │   ├── merge_context.py        # рабочая копия, цель и родители активного слияния
│   │   ├── stash_changes.py        # сверка и восстановление содержимого и записей stash
│   │   ├── models.py               # CommitInfo, BranchInfo, FileChange и другие данные
│   │   ├── exceptions.py           # GitError и специализированные ошибки
│   │   ├── diff_parser.py          # разбор diff на файлы, блоки и строки
│   │   ├── file_diff.py             # патч и снимок выбранного пути
│   │   ├── name_status.py           # разбор путей и переименований Git
│   │   ├── conflict_resolution.py  # трёхстороннее сравнение, снимки и запись решения
│   │   ├── staged_diff.py          # снимок HEAD → index для ИИ-сообщений
│   │   ├── worktree_status.py      # статус и версия файла для фонового мониторинга
│   │   ├── worktree_inventory.py   # список worktrees и чтение чужого WIP
│   │   ├── worktree_operations.py  # создание, блокировка, удаление и общая синхронизация
│   │   ├── line_stats.py           # счётчики строк по файлам и группам Staged и Unstaged
│   │   ├── file_edit.py            # текстовые снимки и защищённая запись рабочих файлов
│   │   ├── file_history.py         # страницы log --follow, пути ревизий, readonly preview
│   │   ├── reflog.py               # локальные журналы, страницы, доступность объектов
│   │   ├── reflog_recovery.py      # проверка SHA и транзакция Git для новой ветки
│   │   ├── rebase_plan.py          # диапазон, сообщения, проверка рабочей папки
│   │   ├── rebase_editor.py        # изолированный редактор todo и сообщений
│   │   ├── interactive_rebase.py   # запуск, сохранение шага, Continue и Abort
│   │   ├── rebase_snapshot.py      # возврат между двумя проверенными SHA
│   │   ├── patches.py              # экспорт полных diff, чтение и запись файлов
│   │   ├── patch_paths.py          # пути и заголовки Git с обеих сторон патча
│   │   ├── patch_simulation.py     # пробное применение в отдельном репозитории
│   │   ├── patch_apply.py          # запись в индекс или рабочую папку и откат
│   │   ├── patch_series.py         # format-patch, git am и состояние серии
│   │   ├── bisect.py               # границы, журнал шагов, кандидаты и Reset
│   │   ├── bisect_checkout.py      # проверка HEAD, ссылок, индекса и рабочих файлов
│   │   ├── submodules.py           # SubmoduleInfo, чтение и перепроверка выбора
│   │   ├── submodule_inventory.py  # .gitmodules, config, gitlink и дочерний HEAD
│   │   ├── submodule_inventory_git.py # локальные запросы Git и проверка путей
│   │   ├── submodule_operations.py # Init и Update по точному SHA индекса
│   │   ├── revision_diff.py        # деревья, общая база, серии и патч выбранного пути
│   │   ├── diff_alignment.py       # пары строк патча и диапазоны изменённых символов
│   │   ├── partial_patch.py        # сверка патча, выбранные строки и атомарная запись
│   │   ├── amend.py                # предпросмотр, новый коммит и перемещение ссылки
│   │   ├── commit_execution.py     # результат коммита с хуками и без них, Undo и Redo
│   │   ├── commit_process.py       # stdin, вывод, таймаут и отмена дерева процессов
│   │   ├── image_diff.py           # байты двух версий изображения, пути и лимиты
│   │   ├── history_query.py        # фильтры, закреплённые вершины и страницы поиска
│   │   ├── branch_publication.py   # создание одной отсутствующей ветки на сервере
│   │   ├── discard.py              # резервная копия группы и восстановление индекса
│   │   ├── branch_deletion.py      # проверка ссылок, занятости и удалённой вершины
│   │   ├── remote_targets.py       # назначение Fetch, Pull и Push
│   │   ├── pull_strategy.py         # предпросмотр расхождения и выбор стратегии Pull
│   │   ├── reviewed_stash.py        # сохранение WIP и восстановление индекса
│   │   ├── remote/                 # SSH, клон, граф, команды Git и запись файлов
│   │   ├── blame.py                # структурированный blame зафиксированной версии
│   │   ├── tracking.py             # снятие отслеживания ignored-файлов, снимок индекса
│   │   ├── index_repair.py         # исправление ложного статуса без изменения staging
│   │   └── graph_v2.py             # раскладка графа по ячейкам, линии и цвета
│   ├── viewmodels/
│   │   ├── main_viewmodel.py       # состояние сессии, сигналы и координация панелей
│   │   ├── session_refresh.py      # снимок панелей, мониторинг и продолжения
│   │   ├── session_conflicts.py    # редакторы, Resolve, Continue, Abort
│   │   ├── session_branches.py     # ветки, переключение, слияние, rebase
│   │   ├── session_sync.py         # Fetch, Pull, Push, публикация и клонирование
│   │   ├── command_execution.py    # CommandRequest, CommandResult, SessionExecutor
│   │   ├── mutation_guard.py       # проверка доступности записи
│   │   ├── file_commands.py        # удаление файлов и изменение индекса
│   │   ├── merge_commands.py       # завершение и прерывание конкретного merge
│   │   ├── stash_commands.py       # Apply, Pop, Drop и выбор отдельных файлов
│   │   ├── local_clone_command.py  # независимый локальный клон
│   │   ├── clone_viewmodel.py      # фоновое чтение комментария SSH-ключа
│   │   ├── git_command.py          # базовый GitCommand
│   │   ├── remote_clone_command.py # проверка Git и клонирование на SSH-сервере
│   │   ├── remote_repository_viewmodel.py # фоновые запросы одной SSH-вкладки
│   │   ├── remote_search.py         # поиск в снимке графа SSH-вкладки
│   │   ├── remote_file_commands.py  # запись файлов и история изменений по SSH
│   │   ├── remote_index_commands.py # staging и отмена изменений индекса на сервере
│   │   ├── remote_history_commands.py # изменение истории и конфликты по SSH
│   │   ├── remote_reset_command.py  # сброс ссылок и файлов на сервере
│   │   ├── remote_stash_commands.py # команды stash на сервере
│   │   ├── worktree_viewmodel.py    # список рабочих папок и выбор изменений
│   │   ├── worktree_commands.py     # создание, удаление и блокировка рабочих папок
│   │   ├── repo_session.py          # RepoSession, реестр, закрытие с фоновыми задачами
│   │   ├── commands.py             # CommandProcessor и экспорты команд
│   │   ├── selection_commands.py   # Stage, Unstage и Discard части патча
│   │   ├── amend_command.py        # Amend, Undo и Redo по сохранённым SHA
│   │   ├── graph_viewmodel.py      # история, stash, граф, поиск, подгрузка
│   │   ├── commit_panel_viewmodel.py # staged/unstaged, файл, diff, сообщение коммита
│   │   ├── commit_hooks_viewmodel.py # разрешение, активный процесс и результат
│   │   ├── diff_preferences_viewmodel.py # режимы просмотра и блокировка действий в WIP
│   │   ├── image_diff_viewmodel.py # фоновое чтение и декодирование пары изображений
│   │   ├── file_editor_viewmodel.py # черновик, Save/Cancel и автосохранение перед переходом
│   │   ├── file_history_viewmodel.py # SHA-снимок, страницы, preview/blame, stale-result guard
│   │   ├── reflog_viewmodel.py     # журнал, выбор SHA и переход в граф
│   │   ├── reflog_commands.py      # восстановление ветки, Undo и Redo
│   │   ├── interactive_rebase_viewmodel.py  # перестановка, действия и предпросмотр
│   │   ├── interactive_rebase_command.py    # одна команда истории на весь rebase
│   │   ├── patch_viewmodel.py      # выбор источника, проверка и подтверждение
│   │   ├── bisect_viewmodel.py     # черновик границ, проверка, ответы и восстановление
│   │   ├── bisect_commands.py      # Start, Mark и Reset через CommandProcessor
│   │   ├── submodule_viewmodel.py  # каталог, выбор подмодуля и пар коммитов
│   │   ├── submodule_commands.py   # Init и Update через CommandProcessor
│   │   ├── patch_commands.py       # ApplyPatchCommand и PatchSeriesCommand
│   │   ├── revision_compare_viewmodel.py # пара SHA и два независимых фоновых чтения
│   │   ├── ai_settings_viewmodel.py # фоновое получение моделей и тест LLM
│   │   ├── conflict_editor_viewmodel.py # порядок строк, результат, фоновый AI
│   │   ├── branch_panel_viewmodel.py # локальные/удалённые ветки, теги, stash
│   │   └── repo_tabs_viewmodel.py  # RepoTab и RepoTabViewModel, local и remote
│   ├── ui/
│   │   ├── main_window.py          # вкладки, стек страниц и меню, общая раскладка
│   │   ├── diff_preferences.py      # общая компоновка diff и сравнения ревизий
│   │   ├── icons.py                # иконки интерфейса
│   │   ├── widgets/
│   │   │   ├── git_toolbar.py      # команды по центру окна, счётчики Pull/Push, поиск справа
│   │   │   ├── button_motion.py    # наведение и нажатие кнопок Git, diff и WIP
│   │   │   ├── graph_panel.py      # активный GraphTableWidget и BranchStackPopup
│   │   │   ├── graph_actions.py    # действия меню и жесты графа
│   │   │   ├── graph_widget.py     # прежний GraphWidget для совместимости
│   │   │   ├── left_panel.py       # дерево веток, тегов, stash и контекстные действия
│   │   │   ├── branches_bar.py     # заголовок Branches и ввод имени новой ветки
│   │   │   ├── reference_tree.py   # отрисовка строк дерева, счётчиков и звёзд
│   │   │   ├── branch_drag.py      # общий MIME для переноса веток между деревом и графом
│   │   │   ├── right_panel.py      # WIP, детали, соседняя папка, конфликт, bisect
│   │   │   ├── bisect_panel.py     # шаг, журнал и подтверждения запуска и возврата
│   │   │   ├── submodule_panel.py  # диспетчер подмодулей и подтверждения
│   │   │   ├── repository_page.py   # панели, меню и сигналы одной сессии
│   │   │   ├── repository_actions.py # привязки действий страницы
│   │   │   ├── remote_repository_panel.py # ссылки, граф, изменения и diff по SSH
│   │   │   ├── remote_files_widget.py # файлы и блоки изменений SSH-вкладки
│   │   │   ├── commit_panel.py     # интерфейс подготовки коммита
│   │   │   ├── commit_controls.py  # заголовки групп и кнопка коммита
│   │   │   ├── file_list_model.py  # модель и отрисовка строк WIP без виджетов на каждый файл
│   │   │   ├── commit_hooks_panel.py # вывод Git, время выполнения и отмена
│   │   │   ├── commit_hooks_settings_panel.py # доверие к пути и общий таймаут
│   │   │   ├── ai_settings_panel.py # URL, ключ, провайдер и выбор модели
│   │   │   ├── appearance_panel.py  # образец, палитра, размеры текста и клавиши
│   │   │   ├── commit_detail_panel.py # сведения и файлы выбранного коммита
│   │   │   ├── diff_view_widget.py # отображение diff и действия над строками
│   │   │   ├── diff_toolbar.py     # кнопки с иконками, подсказки и перенос групп
│   │   │   ├── diff_selection.py   # видимые строки и полные блоки компактного патча
│   │   │   ├── split_diff_widget.py # две колонки с общей прокруткой
│   │   │   ├── image_diff_widget.py # сравнение изображений, разделитель и наложение
│   │   │   ├── image_view_widget.py # изображения: масштаб, Fit, 100%, перемещение
│   │   │   ├── blame_widget.py     # виртуальная таблица строк и принадлежности коммитам
│   │   │   ├── conflict_panel.py   # файлы конфликтов справа, Continue / Abort
│   │   │   ├── conflict_editor_widget.py # встроенный редактор вместо diff
│   │   │   ├── conflict_text_widget.py # подсветка и +/− из gutter обычного diff
│   │   │   ├── repo_bar_widget.py  # вкладки репозиториев
│   │   │   ├── search_bar.py       # поиск коммитов
│   │   │   ├── terminal_widget.py  # терминал через QProcess
│   │   │   ├── action_history_widget.py # история действий
│   │   │   └── log_widget.py       # журнал сообщений
│   │   └── dialogs/
│   │       ├── open_or_clone_dialog.py
│   │       ├── amend_dialog.py     # целевой SHA, сообщение, публикация и состав индекса
│   │       ├── clone_dialog.py     # Local, Remote и SshKeyDialog
│   │       ├── file_history_dialog.py # история, diff/версия/blame и переход в граф
│   │       ├── reflog_dialog.py    # журнал Before/After и подтверждение новой ветки
│   │       ├── interactive_rebase_dialog.py  # план и подтверждение переписывания
│   │       ├── patch_dialog.py     # экспорт, применение и импорт серии
│   │       ├── revision_compare_dialog.py # сравнение коммитов только для чтения
│   │       ├── branch_compare_dialog.py   # выбор двух веток и режима сравнения
│   │       ├── history_filter_dialog.py   # поля запроса и именованные пресеты
│   │       ├── command_palette_dialog.py  # поиск и выбор действий главного окна
│   │       ├── publish_branch_dialog.py   # выбор назначения и upstream
│   │       ├── ai_conflict_dialog.py # общий промпт и контекст разрешения конфликтов
│   │       ├── remote_manage_dialog.py
│   │       ├── pull_dialog.py       # выбор стратегии Pull
│   │       ├── worktree_dialog.py   # управление связанными рабочими папками
│   │       ├── ssh_repository_dialog.py # общие поля SSH для открытия и клона
│   │       ├── open_remote_dialog.py
│   │       ├── ai_prompts_dialog.py # промпт, язык и пресеты сообщения
│   │       └── settings_dialog.py  # автор, SSH, AI, интерфейс и предпросмотр импорта
│   └── utils/
│       ├── config.py               # JSON, defaults, пути, сохранение состояния
│       ├── ai_config.py            # настройки и пресеты промптов
│       ├── ai_client.py            # OpenAI-совместимый HTTP-клиент
│       ├── ai_conflicts.py         # компактные участки конфликта и проверка ответа
│       ├── theme.py                # Theme, две палитры, QSS и подписка виджетов
│       ├── settings_transfer.py    # формат обмена настройками интерфейса
│       ├── async_worker.py         # вызываемый объект AsyncWorker и сигналы результата
│       ├── latest_worker.py         # замена ожидающего запроса и отсев устаревших ответов
│       ├── image_preview.py         # формат и декодирование изображений
│       ├── signals.py              # общие сигналы; проверяйте фактические подключения VM
│       ├── avatar.py               # генерация аватаров
│       └── debug_mode.py           # диагностические флаги и вывод графа
├── tests/
│   ├── conftest.py                 # Git-фикстуры и настройка шрифтов Qt
│   ├── core/                      # репозитории, операции, diff, граф и регрессии
│   ├── viewmodels/                # состояние, сигналы, команды, async и Undo/Redo
│   ├── ui/                        # интеграция виджетов через pytest-qt
│   └── utils/                     # конфигурация
├── tools/
│   ├── profile_review.py            # пять замеров для ревью, явный запуск через pytest
│   ├── dump_graph_cells.py         # дамп ячеек возле указанных коммитов
│   ├── profile_worktree_status.py   # замеры статуса и задержек в рабочих папках
│   └── reproduce_31b22352_bug.py    # воспроизведение конкретной регрессии цвета
└── docs/                           # оглавление в docs/README.md
```

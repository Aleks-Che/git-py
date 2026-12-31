# Карта исходного кода

[Архитектура](ARCHITECTURE.md) описывает взаимодействие слоёв.
[Справочник разработчика](../PROJECT_GUIDE.md) связывает типовые изменения с проверками.

| Слой | Перейти к модулям |
|---|---|
| [Core](#core) | [Репозиторий и worktree](#репозиторий-и-рабочие-папки) · [Файлы и индекс](#файлы-и-индекс) · [Ветки и история](#ветки-и-история) · [Многошаговые операции и подмодули](#многошаговые-операции-и-подмодули) · [SSH](#ssh) |
| [ViewModel](#viewmodel) | [Сессия и команды](#сессия-и-команды) · [Модели панелей](#модели-панелей) · [История и подмодули](#история-и-подмодули) · [Клонирование и SSH](#клонирование-и-ssh) |
| [UI](#ui) | [Общие элементы](#общие-элементы) · [Страница вкладки](#страница-вкладки) · [Изменения и конфликты](#изменения-и-конфликты) · [Настройки и нижняя панель](#настройки-и-нижняя-панель) · [Диалоги](#диалоги) |
| Сервисные модули | [Инфраструктура](#инфраструктура) · [Проверки и замеры](#проверки) |

Точка входа [src/main.py](../../src/main.py) создаёт приложение Qt,
применяет тему и открывает главное окно. Установка описана в [README](../../README.ru.md).
Список пакетов, зависимости, настройки pytest и Ruff находятся в
[pyproject.toml](../../pyproject.toml). Правила работы с репозиторием приведены
в [AGENTS.md](../../AGENTS.md), условия использования в [LICENSE](../../LICENSE).

## Core

[src/core/](../../src/core/)

### Репозиторий и рабочие папки

| Модуль | Назначение |
|---|---|
| [repository.py](../../src/core/repository.py) | RepositoryManager, выбор способа доступа к Git, общий снимок ссылок ReferenceSnapshot, состояние и история |
| [history_count.py](../../src/core/history_count.py) | кэш точного числа коммитов для неизменных корней обхода |
| [sha256_repository.py](../../src/core/sha256_repository.py) | системный Git для репозиториев SHA-256 |
| [models.py](../../src/core/models.py) | CommitInfo, BranchInfo, FileChange и другие данные |
| [exceptions.py](../../src/core/exceptions.py) | GitError и специализированные ошибки |
| [operations.py](../../src/core/operations.py) | публичные обёртки Git и операции над историей |
| [git_config.py](../../src/core/git_config.py) | чтение user.email для комментария SSH-ключа |
| [status.py](../../src/core/status.py) | статус и чтение diff через Git без обновления индекса, разбор записей с NUL |
| [worktree_status.py](../../src/core/worktree_status.py) | статус, версия файла, обнаружение внешней операции и изменений соседних папок |
| [worktree_inventory.py](../../src/core/worktree_inventory.py) | перечень рабочих папок и их состояние |
| [worktree_operations.py](../../src/core/worktree_operations.py) | создание, блокировка, удаление и общая синхронизация |

### Файлы и индекс

| Модуль | Назначение |
|---|---|
| [file_deletion.py](../../src/core/file_deletion.py) | проверка типа и версии, удаление группы с откатом |
| [index_batch.py](../../src/core/index_batch.py) | Stage и Unstage целых файлов через временный индекс и index.lock |
| [index_repair.py](../../src/core/index_repair.py) | исправление ложного статуса без изменения staging |
| [tracking.py](../../src/core/tracking.py) | снятие отслеживания ignored-файлов, снимок индекса |
| [ignore.py](../../src/core/ignore.py) | изменение и восстановление точной версии .gitignore |
| [discard.py](../../src/core/discard.py) | резервная копия группы и восстановление индекса |
| [file_edit.py](../../src/core/file_edit.py) | текстовые снимки и защищённая запись рабочих файлов |
| [line_stats.py](../../src/core/line_stats.py) | счётчики строк по файлам и группам Staged и Unstaged |
| [diff_parser.py](../../src/core/diff_parser.py) | разбор diff на файлы, блоки и строки |
| [file_diff.py](../../src/core/file_diff.py) | патч и снимок выбранного пути |
| [name_status.py](../../src/core/name_status.py) | разбор путей и переименований Git |
| [diff_alignment.py](../../src/core/diff_alignment.py) | пары строк патча и диапазоны изменённых символов |
| [partial_patch.py](../../src/core/partial_patch.py) | сверка патча, выбранные строки и атомарная запись |
| [staged_diff.py](../../src/core/staged_diff.py) | снимок HEAD → index для ИИ-сообщений |
| [image_diff.py](../../src/core/image_diff.py) | байты двух версий изображения, пути и лимиты |
| [revision_diff.py](../../src/core/revision_diff.py) | деревья, общая база, серии и патч выбранного пути |
| [file_history.py](../../src/core/file_history.py) | страницы log --follow, пути ревизий, просмотр без редактирования |
| [blame.py](../../src/core/blame.py) | структурированный blame зафиксированной версии |

### Ветки и история

| Модуль | Назначение |
|---|---|
| [head_state.py](../../src/core/head_state.py) | проверка HEAD и незавершённых операций, транзакция update-ref для коммита и rebase |
| [checkout.py](../../src/core/checkout.py) | обе вершины перехода и откат частично записанного дерева |
| [branch_transition.py](../../src/core/branch_transition.py) | проверка и смена локальной ссылки, HEAD и upstream при Fetch и Merge, восстановление исходной ветки |
| [remote_checkout.py](../../src/core/remote_checkout.py) | проверка FETCH_HEAD после Fetch и подтверждённых версий файлов при Reset |
| [pick.py](../../src/core/pick.py) | одиночный cherry-pick и Revert, проверка маркера, индекса и ссылки |
| [branch_publication.py](../../src/core/branch_publication.py) | создание одной отсутствующей ветки на сервере |
| [branch_deletion.py](../../src/core/branch_deletion.py) | проверка ссылок, занятости и удалённой вершины |
| [remote_targets.py](../../src/core/remote_targets.py) | назначение Fetch, Pull и Push |
| [pull_strategy.py](../../src/core/pull_strategy.py) | предпросмотр расхождения и выбор стратегии Pull |
| [graph_v2.py](../../src/core/graph_v2.py) | раскладка графа, значимые ячейки, линии и индексы цветов |
| [history_query.py](../../src/core/history_query.py) | фильтры, закреплённые вершины и страницы поиска |
| [reflog.py](../../src/core/reflog.py) | локальные журналы, страницы, доступность объектов |
| [reflog_recovery.py](../../src/core/reflog_recovery.py) | проверка SHA и транзакция Git для новой ветки |
| [commit_execution.py](../../src/core/commit_execution.py) | результат коммита с хуками и без них, Undo и Redo |
| [commit_process.py](../../src/core/commit_process.py) | stdin, вывод, таймаут и отмена дерева процессов |
| [amend.py](../../src/core/amend.py) | предпросмотр, новый коммит и перемещение ссылки |
| [stash_changes.py](../../src/core/stash_changes.py) | сверка и восстановление содержимого и записей stash |
| [reviewed_stash.py](../../src/core/reviewed_stash.py) | сохранение WIP и восстановление индекса |
| [merge_context.py](../../src/core/merge_context.py) | рабочая копия, цель и родители активного слияния |
| [conflict_resolution.py](../../src/core/conflict_resolution.py) | трёхстороннее сравнение, снимки и запись решения |

### Многошаговые операции и подмодули

| Модуль | Назначение |
|---|---|
| [rebase_plan.py](../../src/core/rebase_plan.py) | диапазон, сообщения, проверка рабочей папки |
| [rebase_editor.py](../../src/core/rebase_editor.py) | изолированный редактор todo и сообщений |
| [interactive_rebase.py](../../src/core/interactive_rebase.py) | запуск, сохранение шага, Continue и Abort |
| [rebase_snapshot.py](../../src/core/rebase_snapshot.py) | возврат между двумя проверенными SHA |
| [patches.py](../../src/core/patches.py) | экспорт полных diff, чтение и запись файлов |
| [patch_paths.py](../../src/core/patch_paths.py) | пути и заголовки Git с обеих сторон патча |
| [patch_simulation.py](../../src/core/patch_simulation.py) | пробное применение в отдельном репозитории |
| [patch_apply.py](../../src/core/patch_apply.py) | запись в индекс или рабочую папку и откат |
| [patch_series.py](../../src/core/patch_series.py) | format-patch, git am и состояние серии |
| [bisect.py](../../src/core/bisect.py) | границы, журнал шагов, кандидаты и Reset |
| [bisect_checkout.py](../../src/core/bisect_checkout.py) | проверка HEAD, ссылок, индекса и рабочих файлов |
| [submodules.py](../../src/core/submodules.py) | SubmoduleInfo, чтение и перепроверка выбора |
| [submodule_inventory.py](../../src/core/submodule_inventory.py) | .gitmodules, config, gitlink и дочерний HEAD |
| [submodule_inventory_git.py](../../src/core/submodule_inventory_git.py) | локальные запросы Git и проверка путей |
| [submodule_operations.py](../../src/core/submodule_operations.py) | Init и Update по точному SHA индекса |

## SSH

[src/core/remote/](../../src/core/remote/)

| Модуль | Рабочая папка на сервере |
|---|---|
| [ssh_config.py](../../src/core/remote/ssh_config.py) | псевдонимы из конфигурации OpenSSH |
| [target.py](../../src/core/remote/target.py) | SshTarget, адрес и аргументы подключения |
| [transport.py](../../src/core/remote/transport.py) | SshTransport и LocalTransport, пакетные запросы и передача данных через stdin |
| [clone.py](../../src/core/remote/clone.py) | проверка адреса и версии Git, клонирование на сервере |
| [repository.py](../../src/core/remote/repository.py) | RemoteRepositoryManager, снимок ссылок, статуса и истории |
| [parsers.py](../../src/core/remote/parsers.py) | преобразование ответа Git в модели Core |
| [files.py](../../src/core/remote/files.py) | версии файлов, diff, содержимое stash и новых файлов из третьего родителя |
| [operations.py](../../src/core/remote/operations.py) | единая точка импорта операций для команд SSH-вкладки |
| [mutation.py](../../src/core/remote/mutation.py) | допуск к записи, проверка снимка и выполнение команд |
| [ref_operations.py](../../src/core/remote/ref_operations.py) | ветки, checkout, commit и reset |
| [index_operations.py](../../src/core/remote/index_operations.py) | снимки индекса, Stage, Unstage и восстановление записей |
| [file_operations.py](../../src/core/remote/file_operations.py) | сохранение и удаление файлов, Discard, Ignore и снятие отслеживания |
| [sequences.py](../../src/core/remote/sequences.py) | merge, rebase, cherry-pick, revert и их продолжение или отмена |
| [conflicts.py](../../src/core/remote/conflicts.py) | состояние операции, стадии индекса и сохранение решения |
| [rewrite.py](../../src/core/remote/rewrite.py) | Squash и Drop коммитов |
| [history.py](../../src/core/remote/history.py) | проверка состояния перед Undo и Redo, интеграция upstream при Pull |
| [stash.py](../../src/core/remote/stash.py) | операции с записями stash по полному OID |
| [stash_files.py](../../src/core/remote/stash_files.py) | восстановление выбранных путей из stash |
| [stash_history.py](../../src/core/remote/stash_history.py) | снимки состояния до и после операции со stash |
| [network.py](../../src/core/remote/network.py) | Fetch, Pull и Push через транспорт |
| [progress.py](../../src/core/remote/progress.py) | обработка вывода Git и передача прогресса |
| [remotes.py](../../src/core/remote/remotes.py) | адреса remote, восстановление настроек и ссылок |

## ViewModel

[src/viewmodels/](../../src/viewmodels/)

### Сессия и команды

| Модуль | Назначение |
|---|---|
| [repo_tabs_viewmodel.py](../../src/viewmodels/repo_tabs_viewmodel.py) | локальные и серверные вкладки, их порядок и доступность закрытия |
| [repo_session.py](../../src/viewmodels/repo_session.py) | RepoSession, реестр, закрытие с фоновыми задачами |
| [main_viewmodel.py](../../src/viewmodels/main_viewmodel.py) | MainViewModel, состояние сессии, сигналы и запуск команд |
| [session_refresh.py](../../src/viewmodels/session_refresh.py) | SnapshotRequest, SessionSnapshot, обновление панелей и мониторинг |
| [snapshot_coordinator.py](../../src/viewmodels/snapshot_coordinator.py) | ревизия снимка, запрос страницы, продолжения и кэш числа коммитов |
| [session_branches.py](../../src/viewmodels/session_branches.py) | ветки, checkout, Reset to remote, merge и rebase |
| [session_conflicts.py](../../src/viewmodels/session_conflicts.py) | редакторы, Resolve, Continue, Abort |
| [session_sync.py](../../src/viewmodels/session_sync.py) | Fetch, Pull, Push, публикация и клонирование |
| [git_command.py](../../src/viewmodels/git_command.py) | базовый GitCommand |
| [commands.py](../../src/viewmodels/commands.py) | CommandProcessor, основные команды Git и общие импорты |
| [mutation_guard.py](../../src/viewmodels/mutation_guard.py) | проверка занятости, bisect и активного редактора перед записью |
| [command_execution.py](../../src/viewmodels/command_execution.py) | SessionExecutor, заявка CommandRequest и однократное принятие CommandResult |

### Модели панелей

| Модуль | Назначение |
|---|---|
| [graph_viewmodel.py](../../src/viewmodels/graph_viewmodel.py) | история, stash, граф, поиск, подгрузка |
| [branch_panel_viewmodel.py](../../src/viewmodels/branch_panel_viewmodel.py) | локальные/удалённые ветки, теги, stash |
| [commit_panel_viewmodel.py](../../src/viewmodels/commit_panel_viewmodel.py) | staged/unstaged, файл, diff, сообщение коммита |
| [commit_hooks_viewmodel.py](../../src/viewmodels/commit_hooks_viewmodel.py) | разрешение, активный процесс и результат |
| [amend_command.py](../../src/viewmodels/amend_command.py) | Amend, Undo и Redo по сохранённым SHA |
| [file_commands.py](../../src/viewmodels/file_commands.py) | удаление группы файлов и изменение индекса по целым путям |
| [selection_commands.py](../../src/viewmodels/selection_commands.py) | Stage, Unstage и Discard выделенных строк и блоков патча |
| [stash_commands.py](../../src/viewmodels/stash_commands.py) | Apply, Pop, Drop и выбор отдельных файлов |
| [merge_commands.py](../../src/viewmodels/merge_commands.py) | завершение и прерывание конкретного merge |
| [conflict_editor_viewmodel.py](../../src/viewmodels/conflict_editor_viewmodel.py) | порядок строк, выбор удаления или сохранения файла, ручная правка и фоновый запрос к AI |
| [diff_preferences_viewmodel.py](../../src/viewmodels/diff_preferences_viewmodel.py) | режимы просмотра и блокировка действий в WIP |
| [image_diff_viewmodel.py](../../src/viewmodels/image_diff_viewmodel.py) | фоновое чтение и декодирование пары изображений |
| [file_editor_viewmodel.py](../../src/viewmodels/file_editor_viewmodel.py) | черновик, Save/Cancel и автосохранение перед переходом |
| [file_history_viewmodel.py](../../src/viewmodels/file_history_viewmodel.py) | история файла, постраничное чтение, просмотр версий и blame |
| [revision_compare_viewmodel.py](../../src/viewmodels/revision_compare_viewmodel.py) | пара SHA и два независимых фоновых чтения |
| [ai_settings_viewmodel.py](../../src/viewmodels/ai_settings_viewmodel.py) | фоновое получение моделей и тест LLM |
| [worktree_viewmodel.py](../../src/viewmodels/worktree_viewmodel.py) | список рабочих папок и выбор изменений |
| [worktree_commands.py](../../src/viewmodels/worktree_commands.py) | создание, удаление и блокировка рабочих папок |

### История и подмодули

| Модуль | Назначение |
|---|---|
| [reflog_viewmodel.py](../../src/viewmodels/reflog_viewmodel.py) | журнал, выбор SHA и переход в граф |
| [reflog_commands.py](../../src/viewmodels/reflog_commands.py) | восстановление ветки, Undo и Redo |
| [pick_commands.py](../../src/viewmodels/pick_commands.py) | команды cherry-pick и подготовки Revert, Undo и Redo |
| [interactive_rebase_viewmodel.py](../../src/viewmodels/interactive_rebase_viewmodel.py) | перестановка, действия и предпросмотр |
| [interactive_rebase_command.py](../../src/viewmodels/interactive_rebase_command.py) | одна команда истории на весь rebase |
| [patch_viewmodel.py](../../src/viewmodels/patch_viewmodel.py) | выбор источника, проверка и подтверждение |
| [patch_commands.py](../../src/viewmodels/patch_commands.py) | ApplyPatchCommand и PatchSeriesCommand |
| [bisect_viewmodel.py](../../src/viewmodels/bisect_viewmodel.py) | черновик границ, проверка, ответы и восстановление |
| [bisect_commands.py](../../src/viewmodels/bisect_commands.py) | Start, Mark и Reset через CommandProcessor |
| [submodule_viewmodel.py](../../src/viewmodels/submodule_viewmodel.py) | каталог, выбор подмодуля и пар коммитов |
| [submodule_commands.py](../../src/viewmodels/submodule_commands.py) | Init и Update через CommandProcessor |

### Клонирование и SSH

| Модуль | Назначение |
|---|---|
| [clone_viewmodel.py](../../src/viewmodels/clone_viewmodel.py) | SshCommentViewModel, фоновое чтение комментария SSH-ключа |
| [local_clone_command.py](../../src/viewmodels/local_clone_command.py) | независимый локальный клон |
| [remote_clone_command.py](../../src/viewmodels/remote_clone_command.py) | проверка Git и клонирование на SSH-сервере |
| [remote_repository_viewmodel.py](../../src/viewmodels/remote_repository_viewmodel.py) | фоновые запросы одной SSH-вкладки |
| [remote_search.py](../../src/viewmodels/remote_search.py) | поиск в снимке графа SSH-вкладки |
| [remote_file_commands.py](../../src/viewmodels/remote_file_commands.py) | запись файлов и история изменений по SSH |
| [remote_index_commands.py](../../src/viewmodels/remote_index_commands.py) | staging и отмена изменений индекса на сервере |
| [remote_history_commands.py](../../src/viewmodels/remote_history_commands.py) | изменение истории и конфликты по SSH |
| [remote_reset_command.py](../../src/viewmodels/remote_reset_command.py) | сброс ссылок и файлов на сервере |
| [remote_stash_commands.py](../../src/viewmodels/remote_stash_commands.py) | команды stash на сервере |

## UI

[src/ui/](../../src/ui/)

### Общие элементы

| Модуль | Назначение |
|---|---|
| [main_window.py](../../src/ui/main_window.py) | вкладки, стек страниц и меню, общая раскладка |
| [diff_preferences.py](../../src/ui/diff_preferences.py) | общая компоновка diff и сравнения ревизий |
| [icons.py](../../src/ui/icons.py) | иконки интерфейса |

### Страница вкладки

| Модуль | Назначение |
|---|---|
| [repo_bar_widget.py](../../src/ui/widgets/repo_bar_widget.py) | вкладки репозиториев |
| [repository_page.py](../../src/ui/widgets/repository_page.py) | панели, меню и сигналы одной сессии |
| [repository_actions.py](../../src/ui/widgets/repository_actions.py) | привязки действий страницы |
| [git_toolbar.py](../../src/ui/widgets/git_toolbar.py) | команды по центру окна, счётчики Pull/Push, поиск справа |
| [button_motion.py](../../src/ui/widgets/button_motion.py) | наведение и нажатие кнопок Git, diff и WIP |
| [search_bar.py](../../src/ui/widgets/search_bar.py) | поиск коммитов |
| [remote_repository_panel.py](../../src/ui/widgets/remote_repository_panel.py) | ссылки, граф, изменения и diff по SSH |
| [remote_files_widget.py](../../src/ui/widgets/remote_files_widget.py) | файлы и блоки изменений SSH-вкладки |
| [graph_panel.py](../../src/ui/widgets/graph_panel.py) | отрисовка видимых строк, меток и связей, подсветка предков и список веток |
| [graph_footer.py](../../src/ui/widgets/graph_footer.py) | сведения о выбранной строке, диапазон коммитов, переходы к родителям и HEAD |
| [graph_actions.py](../../src/ui/widgets/graph_actions.py) | действия меню и жесты графа |
| [graph_widget.py](../../src/ui/widgets/graph_widget.py) | прежний GraphWidget для совместимости |
| [left_panel.py](../../src/ui/widgets/left_panel.py) | дерево веток, тегов, stash и контекстные действия |
| [branches_bar.py](../../src/ui/widgets/branches_bar.py) | заголовок Branches и ввод имени новой ветки |
| [reference_tree.py](../../src/ui/widgets/reference_tree.py) | отрисовка строк дерева, счётчиков и звёзд |
| [branch_drag.py](../../src/ui/widgets/branch_drag.py) | общий MIME для переноса веток между деревом и графом |
| [right_panel.py](../../src/ui/widgets/right_panel.py) | WIP, детали, соседняя папка, конфликт, bisect |
| [bisect_panel.py](../../src/ui/widgets/bisect_panel.py) | шаг, журнал и подтверждения запуска и возврата |
| [submodule_panel.py](../../src/ui/widgets/submodule_panel.py) | диспетчер подмодулей и подтверждения |

### Изменения и конфликты

| Модуль | Назначение |
|---|---|
| [commit_panel.py](../../src/ui/widgets/commit_panel.py) | интерфейс подготовки коммита |
| [commit_controls.py](../../src/ui/widgets/commit_controls.py) | заголовки групп, счётчики изменений и кнопка коммита |
| [file_list_model.py](../../src/ui/widgets/file_list_model.py) | модель и отрисовка строк WIP без виджетов на каждый файл |
| [commit_hooks_panel.py](../../src/ui/widgets/commit_hooks_panel.py) | вывод Git, время выполнения и отмена |
| [commit_detail_panel.py](../../src/ui/widgets/commit_detail_panel.py) | сведения и файлы выбранного коммита |
| [diff_view_widget.py](../../src/ui/widgets/diff_view_widget.py) | отображение diff и действия над строками |
| [diff_toolbar.py](../../src/ui/widgets/diff_toolbar.py) | кнопки с иконками, подсказки и перенос групп |
| [diff_selection.py](../../src/ui/widgets/diff_selection.py) | видимые строки и полные блоки компактного патча |
| [split_diff_widget.py](../../src/ui/widgets/split_diff_widget.py) | две колонки с общей прокруткой |
| [image_diff_widget.py](../../src/ui/widgets/image_diff_widget.py) | сравнение изображений, разделитель и наложение |
| [image_view_widget.py](../../src/ui/widgets/image_view_widget.py) | масштабирование, перемещение и режимы Fit и 100% |
| [blame_widget.py](../../src/ui/widgets/blame_widget.py) | виртуальная таблица строк и принадлежности коммитам |
| [conflict_panel.py](../../src/ui/widgets/conflict_panel.py) | файлы конфликтов справа, Continue / Abort |
| [conflict_editor_widget.py](../../src/ui/widgets/conflict_editor_widget.py) | встроенный редактор вместо diff |
| [conflict_text_widget.py](../../src/ui/widgets/conflict_text_widget.py) | подсветка и отметки добавленных и удалённых строк в редакторе конфликтов |

### Настройки и нижняя панель

| Модуль | Назначение |
|---|---|
| [commit_hooks_settings_panel.py](../../src/ui/widgets/commit_hooks_settings_panel.py) | доверие к пути и общий таймаут |
| [ai_settings_panel.py](../../src/ui/widgets/ai_settings_panel.py) | URL, ключ, провайдер и выбор модели |
| [appearance_panel.py](../../src/ui/widgets/appearance_panel.py) | образец, палитра, размеры текста и клавиши |
| [terminal_widget.py](../../src/ui/widgets/terminal_widget.py) | терминал через QProcess |
| [action_history_widget.py](../../src/ui/widgets/action_history_widget.py) | история действий |
| [log_widget.py](../../src/ui/widgets/log_widget.py) | журнал сообщений |

## Диалоги

[src/ui/dialogs/](../../src/ui/dialogs/)

| Модуль | Открытие, управление и подтверждения |
|---|---|
| [open_or_clone_dialog.py](../../src/ui/dialogs/open_or_clone_dialog.py) | выбор между открытием и клонированием |
| [amend_dialog.py](../../src/ui/dialogs/amend_dialog.py) | целевой SHA, сообщение, публикация и состав индекса |
| [clone_dialog.py](../../src/ui/dialogs/clone_dialog.py) | Local, Remote и SshKeyDialog |
| [file_history_dialog.py](../../src/ui/dialogs/file_history_dialog.py) | история, diff/версия/blame и переход в граф |
| [reflog_dialog.py](../../src/ui/dialogs/reflog_dialog.py) | журнал Before/After и подтверждение новой ветки |
| [interactive_rebase_dialog.py](../../src/ui/dialogs/interactive_rebase_dialog.py) | план и подтверждение переписывания |
| [patch_dialog.py](../../src/ui/dialogs/patch_dialog.py) | экспорт, применение и импорт серии |
| [revision_compare_dialog.py](../../src/ui/dialogs/revision_compare_dialog.py) | сравнение коммитов только для чтения |
| [branch_compare_dialog.py](../../src/ui/dialogs/branch_compare_dialog.py) | выбор двух веток и режима сравнения |
| [history_filter_dialog.py](../../src/ui/dialogs/history_filter_dialog.py) | поля запроса и именованные пресеты |
| [command_palette_dialog.py](../../src/ui/dialogs/command_palette_dialog.py) | поиск и выбор действий главного окна |
| [publish_branch_dialog.py](../../src/ui/dialogs/publish_branch_dialog.py) | выбор назначения и upstream |
| [ai_conflict_dialog.py](../../src/ui/dialogs/ai_conflict_dialog.py) | общий промпт и контекст разрешения конфликтов |
| [remote_manage_dialog.py](../../src/ui/dialogs/remote_manage_dialog.py) | настройка адресов удалённых репозиториев |
| [pull_dialog.py](../../src/ui/dialogs/pull_dialog.py) | выбор стратегии Pull |
| [worktree_dialog.py](../../src/ui/dialogs/worktree_dialog.py) | управление связанными рабочими папками |
| [ssh_repository_dialog.py](../../src/ui/dialogs/ssh_repository_dialog.py) | общие поля SSH для открытия и клона |
| [open_remote_dialog.py](../../src/ui/dialogs/open_remote_dialog.py) | открытие рабочей папки на SSH-сервере |
| [ai_prompts_dialog.py](../../src/ui/dialogs/ai_prompts_dialog.py) | промпт, язык и пресеты сообщения |
| [settings_dialog.py](../../src/ui/dialogs/settings_dialog.py) | автор, SSH, AI, интерфейс и предпросмотр импорта |

## Инфраструктура

[src/utils/](../../src/utils/)

| Модуль | Настройки, оформление и фоновые задачи |
|---|---|
| [config.py](../../src/utils/config.py) | JSON, значения по умолчанию, пути и сохранение состояния |
| [ai_config.py](../../src/utils/ai_config.py) | настройки и пресеты промптов |
| [ai_client.py](../../src/utils/ai_client.py) | OpenAI-совместимый HTTP-клиент |
| [ai_conflicts.py](../../src/utils/ai_conflicts.py) | компактные участки конфликта и проверка ответа |
| [theme.py](../../src/utils/theme.py) | Theme, две палитры, QSS и подписка виджетов |
| [settings_transfer.py](../../src/utils/settings_transfer.py) | формат обмена настройками интерфейса |
| [async_worker.py](../../src/utils/async_worker.py) | вызываемый объект AsyncWorker и сигналы результата |
| [latest_worker.py](../../src/utils/latest_worker.py) | замена ожидающего запроса и отсев устаревших ответов |
| [image_preview.py](../../src/utils/image_preview.py) | формат и декодирование изображений |
| [signals.py](../../src/utils/signals.py) | AppSignals для общих событий приложения. У каждой сессии собственные сигналы |
| [avatar.py](../../src/utils/avatar.py) | генерация аватаров |
| [debug_mode.py](../../src/utils/debug_mode.py) | диагностические флаги и вывод графа |

## Проверки

[План тестирования](../testing/TEST_PLAN.md) описывает [CI](../../.github/workflows/ci.yml)
и выбор сценариев. В [tests/conftest.py](../../tests/conftest.py) находятся общие
фикстуры Git и Qt. Тесты разделены по слоям
[Core](../../tests/core/), [ViewModel](../../tests/viewmodels/), [UI](../../tests/ui/)
и [утилитам](../../tests/utils/).

[Методика замеров](../testing/performance.md) определяет входные данные и метрики.

| Модуль | Диагностика и замеры |
|---|---|
| [profile_review.py](../../tools/profile_review.py) | замеры раскладки графа, обновления после Fetch и Unstage All через pytest |
| [dump_graph_cells.py](../../tools/dump_graph_cells.py) | дамп ячеек возле указанных коммитов |
| [profile_worktree_status.py](../../tools/profile_worktree_status.py) | замеры статуса и задержек в рабочих папках |
| [reproduce_31b22352_bug.py](../../tools/reproduce_31b22352_bug.py) | воспроизведение конкретной регрессии цвета |

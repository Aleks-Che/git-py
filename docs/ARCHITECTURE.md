<!-- Файл: ARCHITECTURE.md -->
# Архитектура GitKraken-подобного клиента на Python

## Общие принципы
- **Язык:** Python 3.10+
- **Графический фреймворк:** PySide6 (Qt for Python) для кроссплатформенного нативного интерфейса с богатыми возможностями кастомизации виджетов.
- **Работа с Git:** библиотека pygit2 (обвязка над libgit2) для прямых и быстрых операций с репозиторием без вызова CLI. В качестве fallback/дополнения можно использовать GitPython для отдельных действий.
- **Архитектурный паттерн:** MVVM (Model-View-ViewModel) с активным использованием сигналов и слотов Qt.
- **Отмена действий:** паттерн Command, каждая мутирующая операция с Git инкапсулируется в объект команды с методами execute/undo, все выполняются через центральный CommandProcessor.

## Слои приложения (снизу вверх)

### 1. Core / Git Service (libgit2 wrapper)
Изолирует прямое взаимодействие с pygit2. Не зависит от GUI.
**Модули:**
- `core/remote/` выполняет Git на SSH-сервере. В R0–R1 парсер
  `ssh_config.py` перечисляет псевдонимы, `target.py` формирует аргументы,
  `transport.py` выполняет команды, `clone.py` проверяет версию и клонирует.
  В R2 `RemoteRepositoryManager` читает согласованный набор метаданных
  и историю. `parsers.py` преобразует вывод Git в доменные модели,
  `files.py` читает diff и версии файлов. `LocalTransport` позволяет
  проверить тот же интерфейс на тестовом репозитории.
  В R4 модуль `operations.py` внутри `core/remote/` объединяет операции
  над ссылками, индексом и файлами. `mutation.py` сверяет HEAD, ветку,
  режимы и OID индекса, проверяет маркеры незавершённых операций.
  Запись обычного файла передаёт байты через stdin и проверяет исходную
  версию перед заменой. Путь SSH не передаётся локальной файловой системе.
  В R5 `sequences.py` управляет merge, rebase, cherry-pick, revert и их
  продолжением или отменой. `conflicts.py` проверяет состояние операции,
  читает три стадии индекса и сохраняет решение. `rewrite.py` реализует
  squash и drop. При конфликте слой Core возвращает типизированную ошибку
  с путями и идентификаторами коммитов.
  В R6 `stash.py` управляет записями по полному OID. `files.py` различает
  сохранённые версии рабочей копии, индекса и новых файлов. `stash_files.py`
  восстанавливает выбранные пути, `stash_history.py` хранит снимки до и
  после операции. `history.py` проверяет вершины веток и рабочую копию
  перед возвратом истории и интегрирует проверенную версию upstream.
  В R7 `network.py` запрашивает и отправляет изменения через
  `CommandTransport.run_network()`. Модуль `progress.py` читает оба потока
  процесса Git и передаёт проценты в фоновую задачу. `remotes.py`
  управляет адресами и восстанавливает связанные настройки и ссылки.
  `core/remote_targets.py` разрешает направления Fetch, Pull и Push для
  обоих типов вкладок. Интерфейс читает снимок без обращения к сети.
- `core/repository.py` содержит класс `RepositoryManager` для открытия, создания, клонирования и получения состояния репозитория (HEAD, ветки, теги, stash, статус файлов).
- `core/submodules.py` и `core/submodule_inventory*.py` сопоставляют объявления
  подмодулей, адреса, gitlink и состояние рабочих копий. `core/submodule_operations.py`
  выполняет Init и Update через системный Git с повторной проверкой выбранного
  подмодуля и закреплённого коммита.
- `core/sha256_repository.py` читает репозитории SHA-256 через системный Git, когда pygit2 не может их открыть. Граф и панели получают обычные доменные модели с полными OID. Изменения веток и коммиты используют существующий CommandProcessor.
- `core/operations.py` – функции-обёртки: commit, branch create/delete/rename, checkout, merge, rebase, cherry-pick, revert, reset, stash push/pop/apply, push, pull, fetch, remote management.
- `core/models.py` – структуры данных: CommitInfo, BranchInfo, TagInfo, FileStatus, DiffEntry, StashInfo – сериализуемые объекты без ссылок на Git-объекты.
- `core/diff_parser.py` – получение диффов в удобном виде.

### 2. Application Logic (ViewModel-слой)
Хранит состояние UI, обрабатывает команды пользователя, вызывает Core и управляет undo/redo.
**Модули:**
- `viewmodels/remote_history_commands.py` связывает общие команды истории
  с SSH. `RemoteRepositoryViewModel` хранит исходную ветку, цель и черновики
  текущего шага. При паузе в очередь записи допускается только
  `RemoteConflictCommand`. Решение отдельных файлов, продолжение и отмена
  проходят через очередь вкладки. Завершённая операция даёт одну запись
  в истории команд, если состояние изменилось.
- `viewmodels/main_viewmodel.py` – центральный диспетчер, владеет `RepositoryManager`, `CommandProcessor`, предоставляет свойства/сигналы для всех панелей. verb-методы: `commit_changes`, `checkout_branch`, `merge_branch(no_ff=False)`, `rebase_branch`, `cherry_pick`, `revert`, `reset_local_branch_to_remote(name)` (деструктивный hard-reset, **минует** `CommandProcessor` — диалог в UI компенсирует), `fetch_and_checkout_remote_branch`, `push_changes`, `pull_changes`, `fetch_changes`, `clone_repository`, `stash_push/pop/apply/drop`, `create_branch`/`delete_branch`/`rename_branch`, `add_remote`/`remove_remote`. Helpers: `repository_manager()`, `local_branch_exists(name)`.
- `viewmodels/graph_viewmodel.py` – вычисление структуры графа коммитов (DAG), маппинг веток и тегов, обновление при fetch/изменениях.
- `viewmodels/commit_panel_viewmodel.py` – состояние WIP (изменённые/индексированные файлы), управление staging/unstaging, сообщение коммита.
- `viewmodels/branch_panel_viewmodel.py` – список локальных/удалённых веток, контекстные операции.
- `viewmodels/submodule_viewmodel.py` загружает список по запросу и передаёт
  проверенный путь для открытия вкладки или сравнения. Обе команды из
  `submodule_commands.py` проходят через очередь `MainViewModel` и
  `CommandProcessor` без записи в стек Undo.
- `git_command.py` определяет базовый `GitCommand`. В `commands.py` находятся
  `CommandProcessor`, основные команды и общие импорты. Действия над выделением
  вынесены в `selection_commands.py`, исправление HEAD в `amend_command.py`.
  Для этих операций Core сверяет зафиксированное при просмотре состояние
  с актуальными данными репозитория перед записью.

- `MainViewModel.clone_remote` передаёт `RemoteCloneCommand` через
  `CommandProcessor` в очередь мутаций. Команда не имеет локального
  дескриптора. Успех передаётся сигналом `remote_cloned`. Отмена через
  Undo не может удалить созданную на сервере папку.
- `RepoSessionRegistry` находит сессию по пути рабочей копии или ключу SSH.
  Каждая открытая сессия владеет своим `MainViewModel`, `CommandProcessor`
  и последовательной очередью записи. Чтения используют общий `QThreadPool`.
  При закрытии сессия исчезает из реестра, инвалидирует результаты чтений
  и освобождает объекты после завершения своих задач. Запись защищает
  от закрытия только свою вкладку и окно целиком.
- `MainViewModel.remote` владеет своим `RemoteRepositoryViewModel`.
  Граф и панель ссылок используют общие вычисления над двумя типами
  менеджеров. Чтение по SSH выполняют фоновые задачи. У каждой свой
  транспорт. Результат получает исходная сессия, даже когда она скрыта.
  В SSH-сессии локальный менеджер не привязан к Git.
- `GitCommand.operations` выбирает исполнителя по типу менеджера.
  `RemoteRepositoryViewModel` формирует команду по снимку вкладки.
  `MainViewModel._run_ssh_command` проверяет разрешение `CommandProcessor`
  и запускает копию команды в очереди записи сессии. Рабочий поток открывает
  свой транспорт, проверяет состояние и возвращает данные для отмены и новый
  снимок. Только GUI-поток меняет историю через `record_success`.
  При ошибке обновления после успешной записи история сохраняется.
  При неизвестном результате повторная запись требует явного Refresh.

### 3. UI / View (Qt Widgets)
Полностью пассивные компоненты, только отображают данные из ViewModel и передают пользовательские действия.
**Модули:**
- `ui/main_window.py` управляет вкладками, двумя `QStackedWidget` для страниц
  и меню, общим терминалом и восстановлением окна. `RepositoryPageWidget` в
  `ui/widgets/repository_page.py` связывает панели, действия, журнал и историю
  со своей сессией один раз. Неактивные страницы получают фоновые результаты
  без смены фокуса.
- `RepoBarWidget` выбирает локальную или SSH-вкладку по `RepoTab`.
  Для SSH окно показывает `RemoteRepositoryPanel` с графом, ссылками,
  файлами, построчным diff, редактором, формой коммита и Undo/Redo.
  Для bare и незавершённых операций доступен просмотр.
  Индикатор операции привязан к ключу
  вкладки и следует за ней при перетаскивании.
- `ui/widgets/graph_widget.py` – кастомный виджет на `QGraphicsView/QGraphicsScene`, рендерит коммиты как узлы, ветки как цветные линии, позволяет клик, перетаскивание (drag&drop для merge/rebase).
- `ui/widgets/graph_panel.py` – `GraphTableWidget` (активный рендер графа), `BranchStackPopup` (frameless hover-popup со списком веток на multi-branch чипе). Каждая multi-branch строка сворачивается в один priority-чип + `▼`-индикатор (`_branch_priority_key`, `_suppress_dup_remotes`); popup поднимается через debounce `_HOVER_POPUP_DELAY_MS`; тройная защита закрытия (`leaveEvent` + глобальный event-filter + `ApplicationDeactivate`); eventFilter на родителе ловит `Move` для следования за окном.
- `ui/widgets/commit_panel.py` – панель коммита: список файлов с чекбоксами, просмотр диффа выбранного файла, поле сообщения, кнопка commit.
- `ui/widgets/left_panel.py` – дерево ссылок (QTreeWidget) с группировкой по типам: локальные ветки, удалённые, теги, stash. Группа `Remote` скрывается целиком (`setHidden(True)`) если `BranchPanelViewModel._suppress_same_name_remotes` оставила её пустой.
- `ui/widgets/terminal_widget.py` – встроенный терминал (на основе QTermWidget или эмуляция через QProcess).
- `ui/widgets/submodule_panel.py` содержит диспетчер подмодулей и подтверждения.
  Сравнение двух дочерних коммитов использует отдельный экземпляр
  `RevisionCompareDialog` и сохраняет состояние сравнения родителя.
- `ui/widgets/conflict_panel.py` – список конфликтных файлов в правой панели,
  Continue/Abort. Один клик открывает `conflict_editor_widget.py` в центральном
  стеке вместо diff. Черновики файлов принадлежат `ConflictEditorViewModel`
  и сохраняются в `MainViewModel` до разрешения или смены операции/репозитория.
- `core/worktree_status.py::read_conflict_state` – read-only снимок незавершённой
  операции и конфликтов, в том числе возникших во внешнем Git-клиенте.
  Применяется через MainViewModel при открытии, обновлении и фоновом мониторинге.
- `ui/widgets/branch_drag.py` – общий MIME для drag веток между графом и деревом;
  меню вызывает существующие команды MainViewModel. Прокрутка графа у края
  во время drag использует тот же scrollbar и механизм подгрузки истории.
- `ui/dialogs/` – диалоги: настройки, AI-промпт, клонирование, создание репозитория и т.д.

### 4. Инфраструктура
- `utils/signals.py` – централизованные сигналы приложения (например, `repository_changed`, `operation_finished`).
- `utils/config.py` – работа с конфигурацией (темы, настройки Git, расположение панелей).
- `utils/async_worker.py` – запуск длительных Git-операций в отдельных потоках (QThread) и передача результата через сигналы, чтобы не морозить интерфейс.

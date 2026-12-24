# План: полноценная работа с удалёнными репозиториями по SSH

Статус: согласован с заказчиком 2026-10-12. Стадии R0–R9, подробный чек-лист —
в конце документа; краткие стадии продублированы в `IMPLEMENTATION_PLAN.md`.

Связанные документы: `ARCHITECTURE.md`, `DEVELOPMENT_RULES.md`,
`IMPLEMENTATION_PLAN.md`, `TEST_PLAN.md`.

**Текущая реализация R0–R2.** В `File → Clone… → Remote` указывается
конечная папка на сервере. Пример — `~/projects/orchard`. Кнопка Clone
запускает фоновую проверку версии (Git ≥ 2.11) и клонирование.
Существующий репозиторий открывается через `File → Open Remote…` или «+».
В обоих случаях вкладка с глобусом показывает граф, ссылки, статус,
изменения по файлам и содержимое файлов только для чтения.
До R3 вкладки используют общую очередь мутаций, их изменение на время
клонирования заблокировано, а на диск записываются только локальные пути.
[Клонирование](../../!researches/gitkraken/analysis/after/ssh/index.html)
и [просмотр по SSH](../../!researches/gitkraken/analysis/after/ssh-read/index.html)
в двух темах.

## 1. Цель и рамки

- Удалённый репозиторий (репозиторий на сервере, доступном по SSH) открывается
  во вкладке со значком глобуса и поддерживает **полный** функционал локального:
  статус, граф, ветки, теги, stash, коммиты, checkout, merge/rebase с
  разрешением конфликтов, редактирование файлов, push/pull/fetch, undo/redo.
- Транспорт — **системный `ssh` + git CLI на сервере**. pygit2 для remote-репо
  не используется (он не умеет исполнять команды на удалённой машине).
  Прецедент уже есть: SSH-URL при клоне делегируются системному `git`
  (`src/core/repository.py`, `RepositoryManager.clone` → `_clone_via_cli`).
- **Асинхронная независимость вкладок**: пока на remote-вкладке идёт операция,
  пользователь переключается на локальную и работает с ней как обычно
  (коммитит, переключает ветки). Ни одна операция одного репозитория не блокирует
  другой.
- Вкладка клонирования получает два режима: **Local** (текущее поведение) и
  **Remote** (клон на удалённую машину). При открытии Remote-режима —
  автопарсинг `~/.ssh/config`: файл найден → галочка-индикатор, список серверов;
  снятие галочки — ручный ввод host/user/port.

## 2. Ключевые архитектурные решения

### 2.1. Транспорт: `CommandTransport` поверх системного ssh

```text
┌─ ViewModels (существующие, почти без правок) ─────────────────────┐
│ GitCommand → core.operations | core.remote.operations (R4–R6)     │
├─ Доступ к данным ─────────────────────────────────────────────────┤
│ RepositoryManager (pygit2)        RemoteRepositoryManager (ssh)   │
│              └── общий интерфейс read-API ──┘                     │
├─ Транспорт ───────────────────────────────────────────────────────┤
│ CommandTransport: SshTransport (prod) | LocalTransport (тесты)    │
└───────────────────────────────────────────────────────────────────┘
```

- `SshTransport` запускает `ssh <target> git -C <path> <args…>` через
  `subprocess.run` списком (без `shell=True`), аргументы экранируются
  `shlex.quote`. Параметры: `BatchMode=yes` (никаких интерактивных паролей —
  иначе зависание UI; отказ аутентификации → `AuthError` с подсказкой),
  `ConnectTimeout`, таймаут на команду из конфига.
- `LocalTransport` исполняет `git -C <path> …` локально без ssh — тот же
  парсинг, те же тесты, работает в CI без sshd. Это делает весь remote-слой
  проверяемым: 90% тестов гоняется на `LocalTransport`, 10% — smoke на
  `SshTransport` (пропускаются без сервера).
- Мультиплексирование: на POSIX включаем `ControlMaster=auto` с
  `ControlPath` в temp (одно рукопожатие на сессию). Windows OpenSSH
  ControlMaster не поддерживает — там каждая команда = новое соединение
  (~0.3–1 с), поэтому всё читается **батчами** (см. 2.3).
- Вызов ssh — сетевая операция: всегда в `AsyncWorker` вне UI-потока,
  спиннер и busy-индикатор **на вкладке**, не глобальный.

### 2.2. `RemoteRepositoryManager` — дубль интерфейса `RepositoryManager`

Реализует те же публичные методы, что `src/core/repository.py`:
`path / is_open / is_bare / head_commit / branches / tags / stash_list /
get_status / get_history / get_all_history / count_all_history / get_commit /
get_commit_changes / get_commit_diff_text / get_stash_diff_text /
get_commit_file_diff_text / read_file_content / get_workdir_diff_text` и т.д.
Возвращает те же модели (`CommitInfo`, `BranchInfo`, `TagInfo`, `StashInfo`,
`FileChange`, `RemoteInfo`) — **модели не меняются**.

Выигрыш: граф (`graph_v2.build_graph`), раскраска веток, diff-парсер,
`GraphViewModel`, `CommitPanelViewModel`, `ConflictEditorViewModel` работают на
моделях и не знают о транспорте — их трогаем минимально.

### 2.3. Батчинг чтений (латентность ssh)

Каждый вызов = латентность, поэтому один экран = один вызов:

| Данные | Команда (одна на всё) |
|---|---|
| История для графа | `git log --all --topo-order --date-order --pretty=format:<разделяемый \0-формат> --parents` |
| Статус + текущая ветка + ahead/behind | `git status --porcelain=v2 -z --branch` |
| Ветки + теги + upstream | `git for-each-ref --format=<формат> refs/heads refs/tags refs/remotes` |
| Stash | `git stash list --format=…` + `git rev-parse refs/stash` по надобности |
| Remotes | `git remote -v` + `git config --get remote.<n>.fetch` |
| Diff (коммит/WIP/файл) | `git diff [<tree-ish>] -- <path>` / `git show` |

Формат `--pretty` с `\x00`/`\x01`-разделителями → `Parsers` (чистые функции,
тестируются юнит-тестами без ssh вообще).

### 2.4. Сессии на вкладку — асинхронная независимость

Сейчас: **один** `MainViewModel` на окно, вкладки подменяют репозиторий
(`main_window.py`, `_on_tab_changed` → `set_repository`). Требование
«работать в local, пока remote занят» при такой схеме невозможно: busy-гард
один, панели одни.

Решение — **`RepoSession` на вкладку**:

- `RepoSession` = `MainViewModel` (со своими sub-VM и `CommandProcessor`)
  + выделенный single-thread пул мутаций (существующий паттерн
  `maxThreadCount=1`) + read-воркеры на общем пуле.
- `MainWindow` держит `dict[key → RepoSession]`, где key — `path` для local,
  `user@host:port:path` для remote. Фоновые сессии живут, их воркеры
  завершаются и обновляют **их** состояние; вкладка неактивна — обновления
  оседают в VM сессии и подхватываются при активации.
- Центральная область — `QStackedWidget`: по странице на сессию (граф, левая
  и правая панели, панель коммита сцены привязаны к VM своей сессии один раз).
  Переключение вкладки = переключение страницы — без перепривязки сигналов,
  минимальный риск регрессий. Альтернатива (перепривязка общих панелей к
  активной VM) рассмотрена и отклонена: 15+ панелей × перепривязка сигналов =
  высокая цена ошибок.
- Bottom-панели: Terminal — общий на окно; Log и History (CommandProcessor) —
  на сессию (у каждого репо своя история команд) либо общий с фильтром по
  активной сессии — фиксируется в R3.
- busy-индикатор: спиннер **на ярлыке вкладки** (оверлей глобуса), глобальный
  статус-бар — только для активной сессии.

### 2.5. Мутации и undo/redo

- `commands.py`: 40+ `GitCommand` вызывают функции `core.operations(repo, …)`.
  Вводится `src/core/remote/operations.py` с **теми же именами и
  сигнатурами**, принимающими `RemoteRepositoryManager`. В `GitCommand`
  появляется тонкий диспетчер: локальный менеджер → `core.operations`,
  remote → `core.remote.operations`. Команды, undo/redo, guard'ы
  (`_ensure_head_at`, `_ensure_no_uncommitted_changes`), `CommandProcessor`
  остаются одни на оба мира.
- Сначала (R4) — аудит прямых обращений `commands.py` к pygit2-специфике
  (`repo.repo`, OID-объекты) с выносом в `operations`/`remote.operations`.
- Undo для remote работает: команда — Python-объект, меняется только
  исполнитель под капотом.

### 2.6. Ошибки и надёжность

- Новое исключение `RemoteTransportError` (дочернее от `GitError`):
  unreachable host, timeout, отказ аутентификации маппится в `AuthError`,
  сетевые проблемы — `NetworkError`. Все ssh/git stderr переводятся в
  доменные исключения в `core/remote` — ViewModels через `error_occurred(str)`.
- Реконнект: недоступный сервер → вкладка в состоянии «offline» (серый
  глобус), кнопка Reconnect, авто-опрос с экспоненциальной задержкой
  (по умолчанию выкл, вкл в конфиге).
- Код возврата git и stderr классифицируются: `128` + `CONFLICT` →
  `MergeConflictError`/`RebaseConflictError` (как сейчас по типам исключений
  маршрутизируется UI конфликта).

## 3. Новые модули

```text
src/core/remote/
  __init__.py
  ssh_config.py        # парсер ~/.ssh/config → SshHostInfo[] (чистый Python)
  transport.py         # CommandTransport, SshTransport, LocalTransport
  target.py            # SshTarget(user, host, port, identity_file) + quoting
  repository.py        # RemoteRepositoryManager (дубль read-API)
  parsers.py           # porcelain v2 / log / for-each-ref / stash / remote -v
  operations.py        # мутации: дубль имён core.operations поверх транспорта
src/viewmodels/
  repo_sessions.py     # RepoSessionRegistry, RepoSession
  (main_viewmodel.py   # правки: убрать привязку к «единственному» репо)
src/ui/dialogs/
  clone_dialog.py      # QTabWidget: Local | Remote
src/ui/widgets/
  repo_bar_widget.py   # значок глобуса на вкладке, busy-оверлей, offline
```

Правило «core без PySide6» соблюдено: `src/core/remote/*` — только
`subprocess`, `pathlib`, `shlex`.

## 4. Стадии

### R0 — SSH-инфраструктура (core, без UI)

- `ssh_config.py`: `parse_ssh_config(path) → list[SshHostInfo]`; `SshHostInfo`
  (name/host_name/user/port/identity_file); игнор `Include` на первом этапе —
  фиксируется в ограничениях.
- `target.py`: `SshTarget`, сборка argv для ssh, `git -C` с экранированием.
- `transport.py`: `CommandTransport.run(git_args, *, timeout, stdin_bytes) →
  CompletedRemoteCommand(stdout, stderr, returncode)`; `SshTransport`
  (BatchMode, ConnectTimeout, `AcceptEnv`-нейтральность), `LocalTransport`.
- Конфиг (`utils/config.py`): `remote_call_timeout_s` (по умолчанию 30),
  `remote_op_timeout_s` (300), `remote_control_master` (auto на POSIX).
- Тесты: парсер конфига (готовые текстовые фикстуры); транспорт на
  `LocalTransport` против temp-репо; классификация exit-кодов/stderr →
  доменные исключения; таймаут (подмена `subprocess.run`).

### R1 — Диалог клонирования Local/Remote + вкладка с глобусом

- `CloneDialog` → `QTabWidget`: вкладка **Local** = текущая форма без правок;
  вкладка **Remote**: галочка «использовать ~/.ssh/config» (автовключение при
  наличии файла), список серверов (`SshHostInfo`), при снятии галочки — поля
  host/user/port/path вручную; каталог на сервере; URL источника (ssh/https);
  кнопка **Clone**. Диалог пассивный: сигнал
  `remote_clone_requested(SshTarget, remote_path, url)`.
- `MainViewModel.clone_remote(...)`: `AsyncWorker` →
  `ssh target "git clone <url> <path>"` (с предпроверкой
  `ssh target "git --version"`), спиннер, busy-гард **сессии-источника**,
  ошибки через `error_occurred`.
- Успех → открыть remote-репо как вкладку (см. R2/R3): в `RepoTabViewModel`
  элемент вкладки становится объектом `{kind: local|remote, …}` вместо
  `str path` (обратная совместимость: локальные — те же пути).
- Значок глобуса и подпись `user@host:path` на вкладке (данные в `tabData`).
- Тесты: UI-тесты вкладок диалога (pytest-qt, offscreen); мок транспорта для
  clone (успех/нет git на сервере/недоступен host/отказ аутентификации).

#### Контракты реализации R0 и R1

- `read_ssh_config` дополняет `parse_ssh_config` признаками наличия файла,
  Include и пропущенных записей. Список составляется один раз за открытие
  диалога. Системный SSH получает исходный псевдоним или отдельные
  параметры подключения в ручном режиме. Для подключения нужен проверенный
  ключ сервера в known_hosts. При клонировании используются права самого
  сервера на чтение источника. Пересылка SSH-агента отключена.
- `remote_call_timeout_s` и `remote_op_timeout_s` задаются в секундах
  от 1 до 86400. Значения по умолчанию 30 и 300 соответственно.
  `remote_control_master` — логическое поле, по умолчанию включено на POSIX.
  Один объект транспорта используется для обеих команд. Ответы передаются
  в байтах. Сырой stderr не выводится в интерфейс. После тайм-аута состояние
  на сервере следует проверить перед следующей попыткой.
- `RemoteCloneCommand` работает через очередь мутаций и `CommandProcessor`
  без создания записи Undo. При ошибке исходная вкладка остаётся активной.
  При успехе сигнал `remote_cloned` поступает после снятия busy.
  Метаданные `RepoTab` не содержат URL источника и пути ключа.
  `RepoTabViewModel.entries` даёт все вкладки, `tabs` — только локальные пути.
  Переключение репозитория до R3 сбрасывает Undo/Redo, как у локальных вкладок.

### R2 — Read-API remote (граф и панели для remote-вкладки)

- `parsers.py`: все батчи из 2.3 — чистые функции + юнит-тесты на текстовых
  фикстурах (включая кириллицу, `core.autocrlf`, бинарники, пустой репо,
  detached HEAD).
- `RemoteRepositoryManager`: полный read-API из 2.2 (в т.ч.
  `read_file_content` через `ssh "cat <path>"` / `git show :<path>`).
- `MainViewModel`/`BranchPanelViewModel`/`GraphViewModel` принимают менеджер
  по интерфейсу (duck typing уже почти работает — аудит и точечные правки
  типов). Автопроверка `is_merge_in_progress`/`is_rebase_in_progress` на
  remote через `test -f .git/MERGE_HEAD` батчем со статусом.
- «Открыть существующий remote-репо»: пункт в `OpenOrCloneDialog` (Open local
  / Clone / **Open remote…**) — те же поля, что у Remote-вкладки клона.
- Тесты: `RemoteRepositoryManager` на `LocalTransport` против temp-репо —
  сценарии из `tests/core/test_repository.py`, адаптированные; расхождение
  вывода git vs pygit2 ловится сравнением моделей с эталоном.

#### Контракты реализации R2

- `OpenRemoteDialog` и `CloneDialog` разделяют выбор адреса и проверку
  пути. После выбора существующей папки создаётся вкладка. При отказе
  в доступе `Retry` позволяет повторить запрос без повторного ввода адреса.
- Первый пакет содержит проверку корня, HEAD, статус, ссылки, stash,
  настройки remotes и маркеры операций. Маркеры определяются относительно
  `git rev-parse --git-dir`, в том числе в связанном рабочем дереве.
  В bare-репозитории нет списка изменений рабочей копии.
- Второй пакет строит лог и счётчик по сохранённым SHA. Граф учитывает
  detached HEAD и теги коммитов, исключает служебные вершины stash.
  При более чем 100 разных вершинах запросы лога и счётчика идут отдельно
  через stdin. При отсутствии коммитов достаточно первого пакета.
- Для чтения серверу нужны Git, `sh`, `tr` и `dd`. Транспорт возвращает
  stdout, stderr и код выхода каждой команды отдельно. Запросы чтения
  отключают внешние фильтры, хуки, textconv, fsmonitor, необязательные
  обновления индекса и догрузку объектов partial clone. Файлы рабочей
  копии открываются по проверенным относительным путям без перехода
  через символические ссылки.
- `MainViewModel.remote` передаёт удалённый менеджер в общие вычисления
  графа и ссылок. Локальные команды остаются без репозитория.
  У активной SSH-вкладки раздельные фоновые запросы истории и деталей.
  При уходе с неё старые результаты отбрасываются. Независимые состояния
  нескольких вкладок относятся к R3.

### R3 — Сессии вкладок: асинхронная независимость (крупнейший рефакторинг)

- `RepoSessionRegistry`: `get_or_create(key) → RepoSession`, удаление при
  закрытии вкладки, «вторая вкладка того же репо» = та же сессия.
- Центральная область → `QStackedWidget` по сессиям; `MainWindow._on_tab_changed`
  переключает страницу, **не** создавая менеджер заново (сейчас он создаётся
  на каждое переключение — убрать).
- Пулы: read — общий `QThreadPool`; мутации — per-session `maxThreadCount=1`.
- Busy-спиннер на ярлыке вкладки; переключение вкладок не блокируется
  выполняющимися воркерами; генерационные токены (R2.2 C7) — per-session.
- Персистентность: конфиг хранит вкладки
  `[{kind: "local", path}, {kind: "remote", host, port, user, path}]` —
  без секретов; восстановление remote-вкладок ленивое (первое чтение при
  активации).
- Тесты (ключевой сценарий заказа): запустить медленную remote-операцию
  (транспорт с искусственной задержкой), переключиться на локальную вкладку,
  выполнить локальный коммит — обе завершились, состояния обеих сессий
  консистентны; закрытие вкладки с активным воркером; гонки генераций.

### R4 — Базовые мутации remote

- `core/remote/operations.py`: `commit_changes, stage/unstage (incl.
  StageDiffLineCommand-семантика через `git apply --cached`),
  checkout_branch, checkout_commit, create/delete/rename_branch, reset,
  discard_changes, discard_file, add_to_gitignore, stop_tracking,
  delete_file_from_disk, save_file (запись через stdin `ssh "cat > path"`),
  repair_file_status (перечитывание stat в индексе: `git update-index
  --refresh`)` — имена/сигнатуры как в `core/operations.py`.
- Аудит `commands.py` на pygit2-специфику → вынос в операции; диспетчер
  local/remote в базовом `GitCommand`.
- Undo/redo для перечисленного через существующие команды (guard'ы
  `_ensure_head_at` и `_ensure_no_uncommitted_changes` работают по
  OID/путям — считываются теми же батчами).
- Частичное стейджинг-редактирование диффа: `git apply --cached` с
 генерированным патчем (аналог текущей семантики
  `StageDiffLineCommand`/`UnstageDiffLineCommand`).
- Тесты: сценарии `tests/viewmodels/` для commit/checkout/branch — прогнать
  второй раз на remote-сессии с `LocalTransport`; undo/redo эквивалентность
  local vs remote на одинаковых сценариях.

### R5 — Merge / Rebase / конфликты на remote

- `merge_branch, rebase_branch, cherry_pick, revert, revert_commit, squash,
  drop, abort_merge, abort_rebase, complete_merge, complete_revert,
  complete_rebase_continue, conflicting_paths, resolve_conflict` (запись
  разрешения через stdin).
- Классификация конфликтов: exit-код + `git diff --name-only --diff-filter=U`
  → `MergeConflictError`/`RebaseConflictError` с тем же типизированным
  контекстом (`source_oid`, `target_branch`, `target_oid`) — панель
  конфликтов и `ConflictResolutionDialog` работают без правок.
- Редактирование конфликтного файла — чтение/запись через транспорт
  (3 стадии в индексе читаются `git show :1/:2/:3:<path>`).
- Тесты: сквозные конфликтные сценарии из
  `tests/viewmodels/test_review_2026_09_05.py` на remote-сессии;
  «внешнее разрешение» (правки вне клиента) — через прямой `git` в тесте.

### R6 — Stash и undo/redo для сложных remote-команд

- `stash_push, stash_pop, stash_apply, stash_drop, stash_push_staged,
  stash_single_file (apply_file_from_stash), stash_oid_at` поверх
  `git stash …` + `git rev-parse`.
- Undoguard'ы для remote-версий Merge/Rebase/Drop/Squash/Pull; поведение
  «undo держит команду в стеке при отказе» — то же.
- Тесты: undo/redo связки merge→conflict→resolve→complete→undo→redo на
  remote; stash-циклы; dirty-guard.

### R7 — Push/Pull/Fetch НА сервере + Manage Remots для remote-репо

- `push, pull, fetch` выполняются **на сервере** (`ssh target "git -C …
  push"`) — аутентификация к upstream идёт ключами сервера. Это отличие от
  локального пути (там pygit2/callbacks) — честно отражаем в UI подсказкой.
- `list_remotes, add_remote, remove_remote` поверх
  `git remote -v` / `git remote add/remove` — существующий `RemoteManageDialog`
  работает без правок; `AddRemoteCommand`/`RemoveRemoteCommand` через
  диспетчер.
- Прогресс: `--progress` + парсинг stderr в проценты → существующий
  busy/прогресс UI.
- Тесты: локальный bare-репо как «upstream» на стороне `LocalTransport`
  (два temp-репо: «сервер» и «origin»), мок-транспорт для ssh-варианта.

### R8 — UX, надёжность, персистентность

- Спиннер/busy/offline на вкладке; реконнект (кнопка + опциональный опрос);
  человекочитаемые ошибки транспорта (нет сети / нет git / нет доступа к
  каталогу / таймаут).
- `~/.ssh/config`: галочка-индикатор, список, ручной ввод; кэш списка на
  открытие диалога.
- Меню вкладки: `Close`, `Copy ssh path`, `Reconnect`; глобус в заголовке
  окна (`user@host:path`).
- Настройки: таймауты, ControlMaster, авто-reconnect — в Settings →
  General/SSH.
- Тесты: offscreen-снимки вкладок (глобус/спиннер/offline), рестарт
  приложения с remote-вкладками.

### R9 — Тесты, производительность, документация

- Прогон полного pytest-набора дважды: local-сценарии (регрессия) и те же
  сценарии с `LocalTransport` (эквивалентность).
- Производительность: батчи из 2.3 на синтетике (5000 коммитов): цель —
  полный read-экран remote ≤ 3 ssh-вызовов; замер латентности в README
  remote-раздела.
- `LocalTransport`-smoke на `SshTransport` помечен маркером
  `@pytest.mark.ssh_live` (пропуск без `GIT_PY_SSH_TEST_TARGET`).
- Обновление `PROJECT_GUIDE.md`, `TEST_PLAN.md`, этого файла (снятие
  «черновик»).

## 5. Порядок и зависимости

```text
R0 ─→ R1 ─→ R2 ─→ R4 ─→ R5 ─→ R6 ─→ R7
              │
              └──→ R3 ──→ (R4…R7 требуют R3 для «независимости вкладок»)
R8, R9 — параллельно с R4–R7 по мере готовности стадий
```

Минимальный «счастливый путь» до первой демонстрации: R0 → R1 → R2 → R3
(клон по SSH, вкладка с глобусом, граф/статус, независимая локальная работа).
Мутации — R4+.

## 6. Риски и ограничения

- **Windows без ControlMaster** — латентность на каждый вызов; компенсируется
  батчингом (2.3) и одним соединением на длинные операции (`git clone/push`).
  Оценка: статус+граф+ветки = 3 вызова ≈ 1–3 с на Windows, ~0.3–1 с на POSIX
  с мастером. UI не блокируется — латентность терпима.
- **Парсинг вывода git** хрупок к версиям: фиксированные
  `--porcelain=v2`/`--pretty` с `\0`-разделителями, вычисление версии git на
  сервере в R1; pin минимальной версии в требованиях.
- **Рефакторинг R3** (сессии + QStackedWidget) — самый рискованный: митигируется
  поэтапным переносом панелей на страницы, сохранением текущего поведения
  локальных вкладок, полным регрессионным прогоном.
- **Частичное стейджирование и правка диффа** (`git apply --cached`) семантически
  отличаются от pygit2-пути — только для remote-сессии, с отдельными тестами.
- **Include в ~/.ssh/config** — не разворачивается в R0 (уведомление в UI,
  если конфиг содержит Include).
- **Безопасность**: без `shell=True`, экранирование всех путей, BatchMode
  (нет зависаний на пароль), секретов в конфиге нет (только host/path).

## 7. Что сознательно не делаем

- Не поднимаем собственный SSH-сервер и не тянем paramiko/asyncssh.
- Не делаем зеркальную синхронизацию local↔remote (это другая фича).
- Не редактируем конфиг сервера автоматически (`~/.ssh/config` читаем, не
  пишем).
- Интерактивный SSH-терминал в remote-вкладке — отдельная идея на будущее.

## 8. Чек-лист стадий

- [x] R0 — SSH-инфраструктура (ssh_config/transport/target + таймауты + маппинг ошибок)
- [x] R1 — Диалог клонирования Local/Remote + remote-clone + вкладка с глобусом
- [x] R2 — Read-API remote (парсеры, RemoteRepositoryManager, Open remote…)
- [ ] R3 — Сессии вкладок: QStackedWidget, per-session busy/пулы, независимость
- [ ] R4 — Базовые мутации + диспетчер команд local/remote
- [ ] R5 — Merge/Rebase/конфликты на remote
- [ ] R6 — Stash + undo/redo сложных remote-команд
- [ ] R7 — Push/Pull/Fetch на сервере + Manage Remots remote
- [ ] R8 — UX: спиннеры вкладок, offline/reconnect, персистентность
- [ ] R9 — Эквивалентность тестов local/remote, производительность, доки

## 9. Проверка R0 и R1 на Windows

24 декабря 2026 года в рабочей копии собрано 3614 тестов. По итогам
прогонов Core, ViewModels и утилит прошли 2452 проверки. Пропущены
проверки исполняемого бита и сокета ControlMaster для POSIX.
В первом прогоне интерфейса выявлены проблемы с маскировкой адреса,
переносом сообщения об ошибке и минимальной высотой компактного окна.
После исправлений весь набор UI прошёл повторно, 1160 из 1160.
При масштабе 150% отдельно прошли 218 проверок, один тест пропущен.

Ввод и вывод транспорта проверены на настоящем Git. Для сквозного
сценария команду SSH выполнили через локальную POSIX-оболочку Git
с временным источником. Сверены SHA и файл в клоне. Параметры OpenSSH
проверены через `ssh -G` без подключения. Внешний сервер не использовался.
Проверены Ruff, зависимости Core, состав пакета wheel и галерея
в обеих темах при ширине 400 и 1240 пикселей.

## 10. Проверка R2 на Windows

24 декабря 2026 года проверены открытие и чтение временных репозиториев
через `LocalTransport` и полный текст команд `SshTransport` через локальную
POSIX-оболочку Git for Windows. Для обычной рабочей копии с коммитами
первый экран потребовал двух вызовов. На внешний SSH-сервер не подключались.

Сверены состояния SHA-1 и SHA-256, история и счётчик, ссылки, обе версии
файла при частичной индексации, stash и конфликты. Сравнение обнаружило
ошибку локального обхода графа по тегам на деревья и файлы. Теперь такие
цели исключены из обхода коммитов. Проверены смена вкладки до ответа,
повторный запрос из обработчика занятости, сброс старого списка файлов
при выборе коммита и сохранение diff при закрытии соседней вкладки.

По итогам прогонов по слоям и повторных проверок прошли 3726 тестов
из 3728. Из них 1364 в Core, 854 в ViewModels, 1198 в UI и 310 в utils.
На Windows пропущены две проверки POSIX для бита исполняемого файла
и сокета ControlMaster. При масштабе 150% отдельно прошли 163 проверки
интерфейса. Проверены Ruff,
`git diff --check`, состав wheel и отсутствие Qt-зависимостей в Core.
В [галерее R2](../../!researches/gitkraken/analysis/after/ssh-read/index.html)
проверены восемь снимков на ширине 400 и 1240 пикселей.

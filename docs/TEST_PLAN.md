<!-- Файл: TEST_PLAN.md -->
# План тестирования

## Правая панель Changes

1. Частично подготовить текстовый файл. Проверить отдельно обе пары счётчиков
   и суммы групп. Для бинарных файлов в колонках видны прочерки.
2. Оставить полосу прокрутки только в одном списке. Проверить, что знаки
   и последние цифры колонок совпадают по горизонтали в обеих группах.
   Повторить в обеих темах и в узком окне.
3. Нажать на строку и на кнопку справа. Первое действие открывает diff,
   второе меняет индекс. Отпускание вне кнопки отменяет нажатие.
   При уходе указателя и скрытии панели анимации останавливаются.
4. Свернуть описание, перейти к HEAD и вернуться к изменениям. Черновик
   сохраняется. Проверить меню `⋯`, подтверждение Discard и отбор по выделению.
5. Проверить сочетание коммита в форме и за её пределами, сменить его
   в настройках и проверить локальную и SSH-вкладки.

Автотесты в `tests/core/test_status.py`, `tests/ui/test_file_row_columns.py`,
`tests/ui/test_commit_panel.py`, `tests/ui/test_right_panel.py`,
`tests/ui/test_wip_safety.py`, `tests/ui/test_settings_audit.py` и
`tests/ui/test_remote_actions.py`.

## Правая панель выбранного коммита

1. Выбрать корневой коммит и коммит слияния в репозиториях SHA-1 и SHA-256.
   Сверить числа в колонках и сумму с изменениями относительно пустого дерева
   и первого родителя соответственно. Проверить переименования и бинарные файлы.
2. Скопировать полный SHA кнопкой в шапке. Раскрыть сведения об авторе в узком
   окне. Проверить перенос хеша и доступность файлов при длинном описании.
3. Перетащить разделитель, свернуть и раскрыть список файлов. Убедиться, что
   высота сохранилась, клик открывает diff, а Ctrl и Shift выделяют несколько
   файлов для контекстного меню. Кнопки подготовки файлов отсутствуют.
4. Быстро переключить коммиты. До завершения загрузки файлы предыдущего коммита
   недоступны, запоздалый результат не заменяет выбранный коммит.

Автотесты в `tests/core/test_commit_line_stats.py`,
`tests/viewmodels/test_commit_detail_async.py` и `tests/ui/test_right_panel.py`.

## Репозитории с форматом объектов SHA-256

Core-тесты в `tests/core/test_sha256_repository.py` создают репозиторий командой
`git init --object-format=sha256`. Они проверяют 64-значные OID, родителей,
метки, diff корневого коммита, историю и blame файла, linked worktree и локальный
bare remote. В `tests/viewmodels/test_sha256_commands.py` проверяются индекс,
коммит, checkout и Undo/Redo. В `tests/ui/test_sha256_open.py` открытие через
меню должно загрузить HEAD в граф и сохранить байты индекса. Для проверки на
существующем checkout задайте путь через `GIT_PY_SHA256_TEST_REPO`.

## TC-FILE-HISTORY-01 — история файла и blame (2026-11-26)

1. Add → rename → edit → delete, страницы через rename, пробелы/Unicode/`[]`,
   одинаковые basename в разных каталогах, неизменный SHA между страницами.
2. Root diff и merge diff к первому родителю; blame строк от обоих родителей.
   Удаление, binary, empty, лимиты размера и строк, отсутствие Git/таймаут.
3. Проверить неизменность HEAD, индекса и рабочих байтов. Blame старой версии
   не учитывает незакоммиченные правки; linked worktree использует свой git-dir
   даже при чужих `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` в окружении.
4. Поздние history/preview/blame/reveal не применяются после смены запроса или
   репозитория; Qt-таймер продолжает работать во время занятого воркера.
5. Открыть историю из staged/unstaged, меню файлов коммита и toolbar diff;
   выбрать версию, blame, перейти к коммиту за пределами загруженного графа.
   Повторное открытие из старого коммита закрепляется на его SHA.
6. Ошибка допускает Retry, закрытие очищает модель, размер окна сохраняется.
   Guard несохранённого редактора может запретить переход в граф.

Автотесты: `tests/core/test_file_history.py`,
`tests/viewmodels/test_file_history_viewmodel.py`, `tests/ui/test_file_history.py`.

## TC-INDEX-REPAIR-01 — ложное изменение при устаревшем размере (2026-09-24)

Исходный случай: `math-portal`, файл `StartPracticePage.module.css`; файл, индекс
и HEAD содержат одинаковый blob, но в индексе сохранён размер 2343 вместо 2220.

1. Во временном репозитории задать LF-нормализацию, добавить CRLF-файлы в индекс
   и сохранить их на диске с LF. Убедиться, что статус показывает Modified.
2. ПКМ в Unstaged Files → Repair File Status (также для нескольких файлов):
   ложные изменения исчезают, выбранный diff сбрасывается. HEAD, содержимое
   файлов и staged-версии сохраняются, сообщение коммита остаётся в редакторе.
3. При настоящих правках, удалении, partial staging, intent-to-add пустого файла
   и конфликтах весь выбор отклоняется без записи индекса. Проверить изменение
   файла между открытием меню и выполнением команды, а также внутри операции.
4. Блокировка индекса другой операцией сохраняется. Ошибка/таймаут Git освобождает
   только собственную блокировку и удаляет временную копию индекса.
5. Связанный worktree ремонтирует собственный индекс, включая унаследованные
   переменные окружения Git. Имена с пробелами и `[]` обрабатываются буквально.
6. В синхронном и фоновом режиме проверить меню, сигнал ошибки, busy и отсутствие
   фиктивной команды Undo. Busy и отказ сохранения редактора запрещают запуск.

Автотесты: `tests/{core,viewmodels,ui}/test_index_repair.py`.

## TC-GRAPH-COLOR-02 — общая история main под ответвлением dev (2026-09-21)

Исходный пример: `git-py`, точка `811563a7036c54aacc6063d5f53239d13937296b`,
слияние `3771b2f`. Вниз от точки проходит синяя история `main`, вправо и вверх —
зелёная линия `dev`. Отсутствие метки `main` на самой точке не меняет её цвет.

1. Создать несколько коммитов на `main`, затем ответвить `dev` и сделать
   собственные коммиты. Общая история сохраняет цвет `main`, новые — цвет `dev`.
2. Вернуться на `main` и выполнить merge `dev` с `no_ff=True`, чтобы первый
   родитель merge указывал прямо на точку ответвления. Метка `main` перемещается
   на merge, но цвет точки ответвления и всех более старых коммитов остаётся синим.
3. Проверить вертикаль `main` непосредственно над и под точкой: обе синие.
   Горизонтальный выход к `dev` и её собственные коммиты — зелёные.
4. Повторить с HEAD на `dev`, с WIP и соседними stash/WIP. Цвет общей истории
   не зависит от checkout, маркеров и порядка независимых веток в истории.
5. Защита прежнего поведения: именованные родители merge сохраняют свои цвета,
   включая именованного первого родителя за несколькими коммитами без меток.
   Сценарий `dev`/`redesign` из TC-GRAPH-COLOR-01 также должен проходить.

Автотесты:

- `tests/core/test_branch_color_continuity.py::test_main_fork_keeps_blue_trunk_and_green_dev`:
  до/после merge, HEAD main/dev, соседние stash/WIP; проверка узлов и ячеек линий.
- `tests/core/test_branch_color_continuity.py::test_merge_preserves_named_first_parent_behind_unlabelled_commits`:
  цвет именованного родителя за промежуточным коммитом.
- `tests/ui/test_branch_color_continuity.py::test_merged_dev_leaves_main_trunk_blue_at_fork`:
  настоящий временный репозиторий, создание ветки/checkout/commit/merge через
  `CommandProcessor`, данные ViewModel и пиксели вертикали/ответвления.

Все 12 комбинаций основного Core-кейса падают на прежнем алгоритме: точка
ответвления получает зелёный индекс 0 вместо синего 1. После исправления
проходят вместе с контрольным кейсом именованного родителя и четырьмя UI-сценариями.

## WIP над уже слитой веткой (2026-09-21)

### TC-GRAPH-WIP-02 — пересечение не смещает WIP и не разрывает соседнюю ветку

Автотесты: `tests/{core,viewmodels,ui}/test_wip_graph_regression.py`.
Сокращённая топология взята из worktree `math-portal` с HEAD `79f6fd60`:
новейший merge имеет HEAD вторым родителем; его первый родитель — другой merge,
чьё соединение пересекает колонку HEAD и продолжается справа от неё.

1. Построить чистый граф. Запомнить колонки, цвета и родителей всех узлов,
   пересечение над HEAD и вертикаль соседней ветки в строке HEAD.
2. Изменить tracked-файл в worktree. После `graph_updated` WIP находится сверху
   в **той же колонке, что HEAD**, без горизонтального обхода вправо.
3. Проверить, что пересечение сохранило обе линии и их цвета, верхний поворот
   дополнен вертикалью вверх, а соседняя линия в строке HEAD не заменена углом WIP.
   Колонки и цвета остальных узлов, связи родителей и ширина графа не меняются.
4. Проверить отрисованные пиксели всей вертикали WIP → HEAD и соседней ветки:
   нет прозрачных разрывов и лишних линий в верхней строке.
5. Вернуть исходный файл: граф полностью совпадает с чистым снимком.
   Повторить с detached HEAD; Core/UI также проверяют соседние stash и WIP.

Защита обходного пути: если над HEAD **нет** вертикального продолжения
(`HORIZONTAL`, а не `HORIZONTAL_PIPE`), отдельная колонка остаётся допустимой.
Кейс с octopus merge проверяет, что поиск учитывает все строки, включая HEAD,
не прекращается на короткой первой строке и сохраняет пересекаемые вертикали.
Двухцветный relay-bend имеет дополнительный горизонтальный выход: он не должен
заменяться обычным TEE, поэтому для него сохранён обход.
Все репозитории в интеграционных тестах временные; пользовательские worktree
не изменяются. Новые проверки входят в обычный `python -m pytest`.
Проверена чувствительность всех 14 сценариев: на прежнем `graph_v2`, подставленном
только в память отдельного процесса, все 14 падают; на исправленном коде проходят.

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest tests/core/test_wip_graph_regression.py tests/viewmodels/test_wip_graph_regression.py tests/ui/test_wip_graph_regression.py -v
```

## Цвет ветки на старом tip (2026-09-20)

### TC-GRAPH-COLOR-01 — новая ветка не перекрашивает историю исходной

Автотест: `tests/viewmodels/test_branch_color_workflow.py::test_redesign_creation_preserves_dev_history_through_branch_workflow`.
Включён в обычный запуск pytest и существующий CI. Использует отдельный
временный Git-репозиторий; создание ветки, checkout и commit проходят через
`CommandProcessor`, после каждого шага проверяется сигнал `graph_updated`.

1. Создать 10 последовательных коммитов на `dev`. Все коммиты имеют цвет `dev`.
2. Создать `redesign` на последнем коммите. Обе метки видны на нём,
   цвета всех коммитов остаются прежними.
3. Переключиться на `redesign` и вернуться на `dev`, не создавая коммитов.
   Меняется HEAD, цвета истории сохраняются.
4. Создать новый коммит на `dev`. `redesign` остаётся на прежнем SHA.
   Новый коммит, точка создания `redesign` и все более старые коммиты имеют
   цвет `dev`. Повторить с ещё одним коммитом и проверить тот же результат.
5. Повторно открыть репозиторий через новый `RepositoryManager` и `GraphViewModel`.
   Полное соответствие SHA → цвет совпадает с результатом до переоткрытия.
6. Переключиться на `redesign` и создать её первый коммит. Он получает
   собственный цвет `redesign`, отличный от `dev`; общая история сохраняет
   цвет `dev`. Возврат на `dev` не меняет цвета и указатели веток.

Проверка чувствительности: при подстановке прежнего `build_graph` только в память
процесса тест падает на шаге 4: старые коммиты получают `#B8945C` (`redesign`)
вместо `#1A5924` (`dev`). На исправленном алгоритме проходит весь сценарий.

Отдельный запуск:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest tests/viewmodels/test_branch_color_workflow.py -v
```

Дополнительные проверки цветов и отрисовки:

- `tests/core/test_branch_color_continuity.py`: метка `redesign` на предыдущем
  коммите не перекрашивает продолжающуюся историю `dev` или ветки с обычным
  именем. Проверяются remote refs на текущем/старом tip, порядок refs, checkout,
  stash, WIP соседнего worktree и активной папки. После расхождения веток
  собственные коммиты `redesign` имеют её цвет, общая история — цвет `dev`.
  Отдельно защищены граница основной ветки и цвета именованных родителей merge.
- `tests/ui/test_branch_color_continuity.py`: настоящий Git-репозиторий,
  создание/checkout `redesign`, возврат и новый коммит на `dev`, повторная
  загрузка ViewModel с stash/WIP. История зелёная; пиксели плашек соответствуют
  именам `dev` и `redesign`. HEAD, refs, индекс и рабочие правки сохраняются.

## Значки веток worktree на графе (2026-09-20)

- `tests/ui/test_worktree_branch_icon.py`: дерево рисуется перед именем локальной
  ветки чистого/изменённого worktree (проверка пикселей); ширина учитывается
  в горизонтальной прокрутке. Popup сохраняет значок, путь в подсказке и checkout
  по клику; обычная ветка на том же коммите остаётся без дерева.
- `tests/viewmodels/test_other_worktrees.py`: remote и текущая ветка не получают
  метку, detached HEAD снимает её. Фоновый монитор обновляет чистые worktree,
  включая ветки за лимитом истории, без пересчёта графа на неизменившихся тиках.

## Checkout ветки в другом worktree (2026-09-20)

- `tests/ui/test_branch_worktree_checkout.py`: двойной клик и Checkout из меню
  графа/левой панели для локальной ветки `agents-ide/run/...`; чистая и изменённая
  связанная папка. Первый переход создаёт вкладку, повторный активирует ту же;
  переход на ветку основной папки возвращает исходную вкладку. HEAD, индекс,
  staged/unstaged-файлы не меняются. Обычная локальная ветка со слешами без
  worktree переключается через команду с Undo; remote сохраняет fetch-путь.
- `tests/viewmodels/test_branch_worktree_checkout.py`: busy, ошибка сохранения
  редактора и ошибка поиска worktree запрещают переход и Git-команды.
- `tests/core/test_other_worktrees.py`: поиск ветки не сканирует статус/индекс,
  перечитывает символический HEAD после внешней смены ветки, исключает текущую
  и отсутствующую папку; detached HEAD на том же коммите не считается веткой.

## Незакоммиченные изменения других worktree (2026-09-19)

- `tests/core/test_other_worktrees.py`: настоящие связанные worktree, отдельные
  staged/unstaged/untracked-файлы, удаление файла, ignored/clean, основная папка
  из связанной, detached/unborn HEAD, недоступный индекс и исчезнувшая папка.
  HEAD, индекс и рабочие файлы остаются неизменными после сканирования.
- `tests/viewmodels/test_other_worktrees.py`: уникальные WIP-узлы и родители,
  несколько worktree на одном HEAD, detached-коммит вне refs и ограничение
  истории. Фоновое появление, изменение счётчика/ветки и удаление узлов при
  чистой активной папке; отсутствие перестроения графа на неизменившихся тиках,
  снятие устаревшего выбора, запрет перехода после смены репозитория и при busy.
- `tests/ui/test_other_worktrees.py`: настоящий клик по узлу и кнопке открывает
  вкладку нужного worktree, исходная остаётся; повторный переход через меню
  использует существующую вкладку. Свои изменения видны как обычный WIP;
  меню чужого WIP не предлагает stash/discard и операции над коммитами.
- `tests/ui/test_repo_tab_close.py`: настоящий клик по крестику первой, средней
  и последней вкладки, повторное закрытие после перестроения панели и после
  перетаскивания. Открытие связанного worktree через кнопку и его закрытие
  возвращают исходный репозиторий, сохраняя HEAD и незакоммиченный файл.
- `tests/viewmodels/test_repo_tabs_viewmodel.py`: перестановка вкладок сохраняет
  активный путь и порядок для записи сессии, сигналы содержат согласованное
  состояние; неверные индексы не меняют вкладки.

## 1. Модульные тесты (Core)

Регрессия связности stash на графе (2026-09-19):
- `tests/core/test_graph_v2.py::test_stash_connections_span_intervening_branch_commits`:
  восемь комбинаций named/detached HEAD, одного/двух stash, чистой папки/нового WIP.
  Между stash и основанием три коммита другой ветки; проверяются колонка,
  каждый участок линии и его цвет, отсутствие вертикалей без исходного узла.
- `tests/viewmodels/test_stash_graph_regression.py`: настоящий linked worktree
  с detached HEAD, ветка основной папки впереди на три коммита; через
  `CommandProcessor` выполняется stash. Цикл WIP → stash → новые изменения →
  чистая папка сохраняет связь, исходный HEAD и содержимое архива.
- `tests/ui/test_stash_graph_regression.py`: пиксельные проверки всей вертикали
  от stash до основания и отсутствия лишних линий сверху, с WIP и без него.
  Запуск этих трёх интеграционных сценариев на прежнем алгоритме даёт падения
  по смещению колонки и прозрачным пикселям в разрыве.

Регрессии частичного сбоя stash (2026-09-19):
- `tests/core/test_stash_failures.py`: настоящие Windows-блокировки файла и
  каталога после создания stash; архив содержит исходные данные, HEAD/index
  и оставшийся tracked-файл сохранены. Распознавание локализованной ошибки,
  пути с апострофом, различение блокировки и отказа доступа, отсутствие ложного
  подтверждения сохранения по старому stash.
- `tests/viewmodels/test_stash_failures.py`: общая/staged/пофайловая операция
  обновляет панели после частичного сбоя, сохраняет исходный текст в журнале,
  инвалидирует старое сканирование и не добавляет неудачную команду в Undo.
- `tests/ui/test_stash_errors.py`: кнопка Stash показывает понятное уведомление
  с SHA и точным путём; угловые скобки в имени показываются обычным текстом.

Располагаются в `tests/core/`. Используют `pygit2` для создания временного репозитория в `setUp`.

### Тесты `RepositoryManager`:
- Открытие существующего репозитория (проверка HEAD, существование .git).
- Инициализация нового репозитория (проверка, что появился .git, есть первый коммит если был инициализирован с Initial commit).
- Клонирование удалённого репозитория (можно замокать clone_repository или использовать локальный bare-репозиторий как исходник).
- Получение статуса файлов: создание нового файла, изменение, удаление, проверка корректности статусов (NEW, MODIFIED, DELETED, RENAMED и т.д.).
- Индексация файла (stage) и проверка состояния индекса.

### Тесты операций (operations.py):
- Создание коммита: проверка количества коммитов, сообщения, автора.
- Создание ветки, переключение, удаление.
- Слияние fast-forward и трехстороннее, проверка наличия merge-коммита.
- `tests/core/test_merge_no_ff.py`: fast-forward с `no_ff=False/True` в текущую
  и другую ветку оставляет индекс и файлы согласованными с HEAD, включая
  изменённые, удалённые и добавленные пути. Пересекающиеся staged/unstaged/
  untracked-правки блокируют `no_ff` до создания коммита; посторонние правки
  сохраняются и не попадают в merge-коммит.
- Искусственное создание конфликта: проверить, что выбрасывается ожидаемое исключение.
- Rebase: перемещение линейной истории, проверка порядка коммитов.
- Stash push/pop: пропадание/появление изменений.
- Push/pull/fetch с локальным bare-репозиторием (симуляция remote).

### TC-REVERT-01: отмена коммита из графа

1. Перейти в локальную ветку, выбрать старый коммит через ПКМ → Revert commit.
   Проверить новый коммит поверх прежнего HEAD, обратные изменения файлов,
   сохранение поздних изменений и других веток, подпись из настроек.
2. Выполнить Undo/Redo: HEAD и файлы возвращаются в соответствующее состояние.
   После внешнего коммита, переключения ветки или изменения файла Undo отказывает
   без потери данных. При фоновом выполнении повторный запуск блокируется.
3. Вызвать конфликт отменой коммита, изменённого последующим коммитом. Проверить
   Resolve → автокоммит, внешнее решение + Continue, Abort и переоткрытие
   репозитория. После ручного решения Undo/Redo сохраняют выбранный результат.
4. Для merge-коммита выбрать каждого родителя в подменю; проверить разные
   результирующие деревья. Проверить Continue/Abort при конфликте merge-revert.
5. Проверить root commit, detached HEAD, неверный SHA, незавершённую операцию,
   отсутствие обратных изменений, staged/unstaged-правки, untracked/ignored-коллизию,
   linked worktree и продолжение после ошибки записи коммита.
6. На WIP/stash пункт отсутствует; в detached HEAD недоступен. Нажатие пункта
   передаёт SHA выбранной строки и обновляет граф, staging и доступность Undo.

Дополнительно: ignored-каталог `__pycache__/`, свёрнутый libgit2 в одну запись
статуса, не блокирует восстановление отсутствующего файла рядом с посторонним
кешем. Проверяются revert и Undo/Redo, настоящая коллизия файла, каталога на
месте файла и файла на месте родительского каталога; ошибка называет конкретный путь.

Автоматизация: `tests/{core,viewmodels,ui}/test_revert_commit.py` — 48 сценариев.

## 2. Тесты ViewModel

Регрессии аудита настроек (2026-09-08):
- `tests/viewmodels/test_settings_audit.py`: единый переданный `config_path`,
  применение auto-fetch/merge/graph/Undo, приоритет явных аргументов конструктора;
  Discard в пределах и за пределами лимита, Undo/Redo, отказ чтения и сохранение
  внешнего файла при Undo.
- `tests/utils/test_config.py`: неверные типы и диапазоны, повреждённый UTF-8,
  частичные вложенные настройки с неизвестными ключами, неположительный интервал
  auto-fetch, пересечение двух записей и отказ атомарной замены.
- `tests/ui/test_settings_audit.py`: размеры графа для нескольких вкладок и после
  перезапуска, неудачное открытие репозитория, Cancel/Discard при отказе записи,
  открытие окна и Settings с некорректными полями JSON.
Располагаются в `tests/viewmodels/`. Зависят от Core, но GUI не требуется.

- Проверка сигналов: после вызова `repository_manager.open(...)` ViewModel генерирует сигнал `repository_changed`.
- При наличии незакоммиченных изменений `GraphViewModel` корректно отображает узел WIP.
- `CommitPanelViewModel.stage_file()` меняет состояние индексации, и свойство `staged_files` обновляется.
- `CommandProcessor`: выполнение команды, undo, проверка границ стека (redo невозможно без undo).
- При возникновении конфликта ViewModel выставляет флаг `merge_conflict_in_progress` и заполняет список конфликтующих файлов.

## 3. UI-тесты (интеграционные)

### Снятие отслеживания ignored-файлов (2026-09-23)

- Воспроизвести случай с закоммиченным и затем изменённым
  `wiki-doc/wiki-doc/scripts/__pycache__/artifact_schema.cpython-312.pyc`:
  правило ignore уже есть, файл всё ещё виден в Unstaged.
- ПКМ → `Stop Tracking (Keep Local File)` сохраняет содержимое на диске,
  переносит удаление в Staged и не меняет `.gitignore`. После коммита файл
  исчезает из статуса и продолжает игнорироваться.
- Один файл и множественное выделение; вход из Staged и Unstaged; синхронный
  и фоновый режимы; Undo/Redo через общий `CommandProcessor`.
- Пункт отсутствует для untracked, неигнорируемых, уже снятых с отслеживания
  и смешанных выделений. Новое ignore-правило делает пункт доступным.
- Вложенные правила/`!`/`info/exclude`, отдельный индекс linked worktree,
  unborn HEAD, сохранение последующих правок рабочих файлов и постороннего staging.
- Отказ без частичного изменения индекса при удалении ignore-правила после
  открытия меню, изменении HEAD/ветки/записи индекса, коллизии файл/каталог,
  staged-версии, отличной и от HEAD, и от рабочей копии.
- Неудачный Undo/Redo сохраняет команду в истории; busy-guard запрещает
  повторный запуск; незавершённое редактирование блокирует действие.

Автоматизация: `tests/core/test_tracking.py`, `tests/viewmodels/test_stop_tracking.py`,
`tests/ui/test_stop_tracking.py`.
Располагаются в `tests/ui/`. Требуют `pytest-qt`.

### Сценарии:
- **Открытие репозитория через меню File > Open:** выбираем папку тестового репозитория, проверяем, что граф заполнился коммитами, в левой панели отобразилась ветка main.
- **Создание коммита:** изменяем файл вне программы, в UI видим WIP, ставим галочку на файле, вводим сообщение, нажимаем Commit. Проверяем, что в графе появился новый узел, и узел WIP исчез.
- **Переключение ветки:** двойной клик по ветке в левой панели – проверяем, что метка HEAD переместилась, граф обновился.
- **Слияние через контекстное меню:** создаём ветку, делаем в ней коммит, через контекстное меню сливаем в main. Проверяем появление merge-коммита.
- **Разрешение конфликта:** вызываем слияние, справа появляется список конфликтных
  файлов. Один клик открывает встроенный редактор вместо diff. Выбираем сторону,
  сохраняем; проверяем исчезновение файла из списка и завершение merge после
  последнего решения. Отдельного модального окна нет.
- **Continue при обновлении окна:** внешнее разрешение + медленная фоновая загрузка
  + клик Continue → однократное завершение merge/rebase после загрузки.
  Повторные клики/обновления не дублируют команду. Ошибка загрузки, смена
  репозитория и внешнее завершение отменяют запрос; оставшиеся конфликты
  сохраняются. При выполняемой Git-команде действует busy-guard.
  Регрессии: `tests/ui/test_conflict_workflow.py`.
- **Undo коммита:** после коммита нажимаем Ctrl+Z, убеждаемся, что коммит исчез (через `git log`).
- **Drag-and-drop ветки:** перетаскиваем ветку B на A, появляется меню выбора действия, после выполнения проверяем результат в истории.

### Branch-чипы и popup (`tests/ui/test_graph_widget.py`)
- **Collapse:** 3 ветки на одном коммите → 1 priority-чип + `▼ +N` badge; проверка через `_branch_chip_rects` (cache ровно на N записей, primary — нужного имени) + pixel-level тест `_draw_branch_column` (только один чип закрашен).
- **Приоритеты:** HEAD-ветка побеждает reachable; recently-created уходит в бакет `2` и не перебивает исходную. Проверяется через `MainViewModel.create_branch` + перерисовку графа.
- **Local vs remote-only стиль:** заливка для локальных, outline для remote-only (без локального дубликата) — проверка пикселей внутри `_branch_chip_rects`.
- **Same-name remote подавление:** `origin/main` не появляется в `branch_refs` если локальный `main` есть (проверка `_branch_chip_rects.keys()`).
- **`origin/HEAD` подавление:** `refs/remotes/origin/HEAD` не появляется в cache чипов и не показывается в popup.
- **Hover-popup:** debounce 220 ms → список всех веток; клик → `checkout_branch_requested` с full ref name; double-click — то же самое (autocomplete-style).
- **Skip-when-single:** если после фильтрации дублей в строке осталась <2 веток, popup не открывается (`widget._branch_popup is None`). Тест: `test_branch_popup_skipped_when_only_one_branch_visible` (прямой вызов `_show_branch_popup`) и `test_branch_popup_hover_timer_skipped_for_single_visible` (через `_on_hover_popup_timer` + `chip['hidden_count'] == 0`).
- **Авто-закрытие popup:** `leaveEvent` → таймер 160 ms → `widget._branch_popup is None` + `popup.isVisible() is False`.
- **Popup следует за окном:** `widget.move(+200, 0)` + `QEvent.Move` → popup.x смещается на ту же дельту.
- **Глобальный фильтр мыши:** `QApplication.installEventFilter` ловит `MouseMove` за пределами popup+чипа → закрытие.
- **Drag-and-drop:** `QDrag` с MIME `application/x-git-py-branch-chip` → drop на другой чип → сигнал `branch_dropped_on_branch`; тест проверяет, что эмитятся `merge_branch_requested`/`rebase_branch_requested` (merge с `no_ff=True`). `setAcceptDrops(True)` уже в `__init__` — без него Qt тихо отбрасывает drop, тест ловит эту регрессию.
- **Right-click context menu:** правый клик по чипу открывает то же merge/rebase меню (через `_build_branch_menu_actions`); тесты проверяют, что для local-чипа есть `Merge <X> into <Y>` + `Rebase <X> onto <Y>` + `Create Branch Here` + `Copy branch name` + `Copy commit sha`, а для remote-чипа — то же самое минус `Create Branch Here`.
- **Chip rect cache по `(row_sha, display)`:** ключи не должны сталкиваться между local `main` и remote `origin/main` на одном коммите (раньше был bug: cache брал только display-name, оба записи перезаписывались).
- **Inline «Create Branch Here»:** правый клик на локальном чипе → `QLineEdit` появляется над чипом; Enter → `create_branch_here_requested(sha, name)`; Escape/потеря фокуса → закрытие без действия.

### Reset-to-remote и no-ff merge (`tests/viewmodels/test_main_viewmodel_remotes.py`, `tests/ui/test_left_panel.py`)
- **`reset_local_branch_to_remote` happy path (create case):** нет локальной ветки → пушится branch на origin → вызов → fetch + create + checkout, HEAD оказывается на новом коммите.
- **`reset_local_branch_to_remote` happy path (hard-reset case):** локальная ветка ahead → fetch обновляет origin/branch → вызов → target sha локальной = origin tip, HEAD = merged commit, merge-коммит на origin отсутствует.
- **`reset_local_branch_to_remote` error paths:** без репо / без remote-branch в имени (`"not-a-remote-name"`) / во время `_is_busy` → `error_occurred.emit(str)` без модификации репо.
- **Double-click на remote без локальной ветки:** пушится `feature` на origin → `panel.itemDoubleClicked.emit(origin_feature_node, 0)` → `fetch_and_checkout_remote_branch` вызывается, `reset_local_branch_to_remote` НЕ вызывается.
- **Double-click на remote с локальной веткой + диалог Yes:** `QMessageBox.question` mock возвращает `Yes` → `reset_local_branch_to_remote` вызывается с правильным именем, fetch+checkout НЕ вызываются напрямую.
- **Double-click на remote с локальной веткой + диалог No:** mock возвращает `No` (default button) → ничего не вызывается (ни fetch, ни reset).

### Drag-and-drop и submenu в LeftPanel (`tests/ui/test_left_panel.py`)
- **`_BRANCH_KIND_MIME` payload:** `panel.mimeData([remote_row])` кладёт plain-text имя ветки + UTF-8 encoded `_KIND_REMOTE_BRANCH` в кастомном MIME формате `application/x-git-py-branch-kind`. Используется drop-handler'ом для различения source kind.
- **`ItemIsDragEnabled` на remote rows:** после `_update_drag_state` каждый child группы Remote имеет `flags() & Qt.ItemFlag.ItemIsDragEnabled` — иначе Qt не даёт начать drag для них.
- **Drop с remote source на local target:** drop `origin/feature` на local `topic` → mock `merge_branch` ловит вызов с `source="feature"` (нормализованный), а `fetch_and_checkout_remote_branch("origin/feature")` вызвался первым. Тест: `test_drop_from_remote_branch_fetches_then_merges`.
- **Submenu `Merge <name> into...`:** контекст-меню локальной ветки содержит `QAction` с `setMenu()` (submenu). В submenu — все другие локальные ветки (кроме self). Click по `main` в submenu триггерит `merge_branch(name, target="main", no_ff=True)`.
- **Submenu `Rebase <name> onto...`:** симметрично для rebase, click триггерит `_rebase_drop(source, target, _KIND_LOCAL_BRANCH)`.
- **Submenu от remote source:** `panel._remote_branch_actions("origin/from-upstream")` содержит `Merge origin/from-upstream into...` submenu. Click по `main` в нём → mock `fetch_and_checkout_remote_branch("origin/from-upstream")` первый, потом `merge_branch("from-upstream", "main", True)`. Тест: `test_submenu_pick_for_remote_source_fetches_first`.

### Межпанельный drag и прокрутка (2026-09-30)

`tests/ui/test_branch_drag.py` проверяет Qt drag-enter/drop через viewport:
дерево/граф → дерево/граф, настоящее всплывающее меню и merge с `no_ff=True`.
Дополнительно проверяются включённый native drag, CopyAction без переноса строк
дерева, полное имя remote, отказ от чужого/повреждённого MIME и групп.
Неподвижный курсор у нижнего края прокручивает граф до ещё не загруженной ветки;
drop после подгрузки выбирает правильную цель. Уход от края/из графа, drop
и скрытие графа останавливают таймер; верхний край прокручивает вверх.

### Встроенные конфликты и внешний merge (2026-09-30)

`tests/ui/test_conflict_workflow.py` запускает настоящий внешний `git merge`:
конфликты обнаруживаются при открытии, возврате фокуса, синхронном обновлении
и фоновом мониторинге. Список справа остаётся доступным без выбора WIP;
один клик открывает редактор в центральном стеке без модального окна.
Проверяются сохранение черновиков между файлами, обновление и возврат к графу,
завершение merge, бинарный выбор, сохранение внешних правок при отказе записи,
ошибка загрузки, внешние resolve/abort и смена репозитория. Старые сценарии
Continue, rebase, Undo/Redo, построчного выбора, AI и CRLF остаются обязательными.

### Цвета bridge pipe и fork connector (`tests/ui/test_graph_widget.py`, `tests/core/test_graph_v2.py`)
Эти два правила независимы и тестируются раздельно — иначе одна правка ломает другую (как уже было).

**Fork connector — цвет merging lane.** Тесты пиныруют инвариант: ячейки `TEE_RIGHT` / `HORIZONTAL` / `HORIZONTAL_PIPE` / `MERGE_LEFT` на строке форк-точки используют `stash_color_index` (или color merging lane), а не `root_color_index`.
- `test_stash_fork_connector_uses_merging_branch_colour` (UI): строит репо с root + стэш, проверяет что у всех fork-cells в root row `c == stash_color_index`.
- `test_fork_connector_uses_merging_branch_colour` (core): прямой unit на `_build_fork_connector_cells(main_lane=0, main_color=1, merging_lanes=[(2, 2)])` — `TEE_RIGHT.color_index == 2` (merging), `pipe_color_index == 1` (main), `MERGE_LEFT.color_index == 2`.
- `test_fork_connector_multiple_merges_keeps_tee_in_first_merge_colour` (core): `merging_lanes=[(2, 2), (4, 3)]` — `TEE_RIGHT` в первом merge-color, `TEE_UP` в следующем, правый `MERGE_LEFT` — в своём.
- `test_fork_connector_main_lane_uses_main_colour_when_no_merges` (core): без форков main-lane = PIPE в `main_color`.

**Fork-overlay priority.** При наложении `fork_merging_cells` на строку коммита уже существующие `BRANCH_*`, `MERGE_*` и `CROSS` не должны перезаписываться горизонталью fork-коннектора. Это сохраняет направление вертикали у merge/source-связи.
- Визуальная регрессия: `python simulate_problem.py` на `gpt-researcher` merge `6c75117` должен показывать `BRANCH_LEFT c=11` на lane source-ветки и статус `downward branch is present`.
- Core-инвариант для будущего теста: если `_build_row_cells` уже поставил `BRANCH_LEFT` / `BRANCH_RIGHT` / `MERGE_LEFT` / `MERGE_RIGHT` / `CROSS` в `cells[fci]`, overlay из `fork_merging_cells[fci]` обязан пропустить эту клетку.

**Bridge pipe — цвет предыдущей строки.** Тесты пиныруют что вертикаль между строками наследует цвет ячейки предыдущей строки на том же lane, а не текущей.
- `test_lane_above_root_stays_in_root_branch_colour` (UI, pixel-level): репо root + стэш + WIP. Pixel-проба между bottom-of-stash и top-of-root показывает WIP-grey `(80, 80, 80)`, не main-blue. Внутри stash row lane 0 PIPE — WIP-grey (не main-blue).
- `test_topmost_commit_does_not_draw_line_stub_into_empty_space` (UI, pixel-level): выше topmost коммита нет пиксельных артефактов в его lane.
- `test_no_pipe_between_sibling_stash_and_unrelated_row_above` (UI, pixel-level): sibling-стэш не рисует вертикаль в несвязанную строку выше (после rebalance стэшей).
- `test_no_pipe_from_horizontal_into_stash_below` (UI, pixel-level): горизонтальный сегмент в строке над стэшем не утекает в стэш.
- `test_root_commit_does_not_draw_stub_below_itself` (UI, pixel-level): под корневым коммитом нет stub-а в пустое пространство.

### Приоритеты цветов на merge+fork строке (update2, `tests/core/test_graph_v2.py`)
Синтетические топологии повторяют реальные репозитории (см. `docs/FEATURES.md`, «Матрица приоритетов цветов»):
- `test_fork_connector_pipe_uses_fork_point_own_color`: вертикаль под форк-пойнтом с собственным именем ветки — в цвете самого коммита, а не дочерней ветки (kilocode `22149292`).
- `test_cross_bend_no_stale_half_cell_to_the_right`: полклетки справа от `CROSS(d=-1)` — в цвете следующего fork-сегмента, а не ветки слева (sql-skill `8ee78fc`).
- `test_merge_left_bend_no_foreign_half_cell_into_the_void`: слева от `MERGE_LEFT` не выживает чужая горизонталь родительского коннектора (sql-skill `460f62c`).
- `test_merge_colour_owns_horizontal_up_to_cross`: весь спан коммит→`CROSS` — в цвете merge (второго родителя); цвет ветки — только вертикаль вверх (kilocode `9c0e4f76`).
- `test_no_gap_between_cross_and_next_fork_bend`: между `CROSS` и следующим fork-изгибом нет дыры в колее (kilocode `9c0e4f76`, col 11).
- Ручная верификация: `python tools/dump_graph_cells.py <repo> <sha>...` на `sql-skill` (`8ee78fc7`, `460f62cd`) и `kilocode` (`22149292`, `9c0e4f76`).

### Аватары (`tests/core/test_avatar.py`)
- `test_circle_avatar_edge_cells_fully_visible`: центры всех заполненных ячеек identicon в круглом аватаре (size=19) имеют цвет fg — регрессия update1 (обрезка клипом).
- `test_circle_avatar_grid_fits_inside_clip`: pixel-snapped сетка целиком внутри круглого клипа.
- `test_circle_avatar_no_inner_border_by_default_for_graph`: без белого матового кольца при `inner_border=False`.
- `test_square_badge_keeps_full_bleed_grid_and_border`: квадратный бейдж правой панели не регрессировал.

### Создание тегов из контекстного меню графа

- `tests/core/test_tags.py`: lightweight/annotated на выбранном коммите,
  сохранность HEAD/index/worktree, недопустимые имена и объекты вместо коммита,
  запрет перезаписи существующего тега.
- `tests/viewmodels/test_tag_commands.py`: Undo/Redo и обновление панелей,
  защита тега после внешней замены, удаление извне, конфликт имени при Redo;
  ошибки через `error_occurred`, отказ при busy и без репозитория.
- `tests/ui/test_graph_tags.py`: меню коммита, локальной, удалённой и текущей
  ветки → диалог → тег на SHA клика, независимо от выделения; обновление меток
  графа и левой панели, Undo/Redo через toolbar. Cancel/пустое имя/смена
  репозитория не создают тег; пункта нет в меню WIP/stash.

### Операции над историей из контекстного меню графа (update2)
- Core (`tests/core/test_operations.py`): `cherry_pick(create_commit=True)` двигает HEAD и сохраняет автора; `drop_commit` tip (reset --hard) и середина (rebase --onto) с undo-совместимостью; запреты drop/edit для merge/root/not-ancestor; `edit_commit_message` tip (pygit2 amend без затрагивания index) и середина (interactive rebase reword); `is_commit_pushed` по refs/remotes; `squash_commits` tip-диапазона (reset --soft) и в середине (interactive rebase squash), невалидные диапазоны.
- Команды (`tests/viewmodels/test_merge_commands.py`): `CherryPickCommand(auto_commit)`, `DropCommitCommand`, `EditCommitMessageCommand`, `SquashCommitsCommand` — execute + undo через CommandProcessor; ошибки валидации не пушатся в undo-стек.
- UI-меню (`tests/ui/test_graph_widget.py`): меню коммита содержит «Cherry-pick commit» / «Drop commit» / «Edit commit message…»; «Drop commit» disabled на merge-коммите; trigger испускает сигнал с sha.
- Мультивыделение (`tests/ui/test_graph_widget.py`): Shift+клик выбирает непрерывный диапазон (newest-first), обычный клик сбрасывает; меню «Squash (N) commits» с корректным N испускает `squash_commits_requested(list)`; disabled для диапазона с merge-коммитом.
- Предохранитель «запушено»: `MainWindow._confirm_history_rewrite` — QMessageBox (default No) перед drop/edit/squash, если коммит достижим из remote-refs.

### R0 и R1. Git на SSH-сервере и Clone → Remote

| Тесты | Сценарий |
|---|---|
| `tests/core/test_ssh_config.py` | Явные имена Host, несколько псевдонимов, первый подходящий параметр, маски и исключения, Windows-пути. Не раскрывать Include и не исполнять Match при чтении |
| `tests/core/test_ssh_target.py`, `test_remote_transport.py` | Адреса и порт, IPv6, экранирование для POSIX, бинарные вход и выход, таймауты, отсутствие ключа, недоступность Git, отказ в доступе, проверка ключа хоста, сокет ControlMaster на POSIX |
| `tests/core/test_remote_clone.py` | Проверка URL и пути, Git ≥ 2.11. Git через LocalTransport клонирует локальную фикстуру в путь с кавычками и кириллицей. Второй запуск оставляет занятый каталог целым |
| `tests/utils/test_remote_config.py` | Значения по умолчанию, границы таймаутов и их независимость от SSH push |
| `tests/viewmodels/test_remote_clone_command.py` | Два запроса из одного фонового потока. Учёт через CommandProcessor, сохранность локальной истории, повторный запуск, просроченный результат, ошибки и отсутствие секретов в логах |
| `tests/{viewmodels,ui}/test_remote_tabs.py` | Смешанные вкладки, длинный путь и спецсимволы, тема, индикатор, защита от закрытия во время Clone. В локальное состояние попадают только пути компьютера |
| `tests/ui/test_remote_clone_dialog.py`, `test_remote_clone_workflow.py` | Local и Remote, выбор из конфига и ручной ввод, маскировка и валидация, Enter, меню и кнопка «+», отказ и успех, переключение обратно на локальный граф |

Для проверки без SSH-сервера используйте `QT_QPA_PLATFORM=offscreen`.
В сквозных тестах подменяется запуск `ssh`, а локальный Git разрешает
только файловый протокол для клонирования тестовой фикстуры.
Для визуальной проверки есть [снимки обеих тем](../../!researches/gitkraken/analysis/after/ssh/index.html).

Если настроен выделенный тестовый сервер, вручную убедитесь, что клон
появился в указанной на нём папке, и сравните `git rev-parse HEAD` с
источником. Второй запуск с тем же каталогом должен сообщить, что он занят.
Отдельно проверьте отказ при неизвестном ключе и отсутствии доступа к источнику.

### R2. Просмотр существующей рабочей копии по SSH

| Тесты | Что проверяют |
|---|---|
| `tests/core/test_remote_parsers.py` | Разбор NUL-записей статуса, истории, ссылок, stash и remotes. Кириллица, переносы, повреждённые записи, удаление учётных данных из URL |
| `tests/core/test_remote_repository.py` | Сравнение с локальным менеджером, пустой репозиторий, bare, detached HEAD, SHA-1/256, upstream, теги на файлы и деревья, страницы графа и кэш |
| `tests/core/test_remote_batch.py` | Настоящая команда для SSH через локальную POSIX-оболочку. Число вызовов, байты stdin/stdout, коды возврата, маркеры операций, отсутствие побочных эффектов фильтров и lazy fetch |
| `tests/core/test_remote_files.py` | Индекс и рабочая папка, merge, stash, изменения имён, конфликт, удаление, CRLF, бинарные данные, лимиты чтения, ссылки и специальные символы путей |
| `tests/viewmodels/test_remote_repository_viewmodel.py`, `tests/utils/test_latest_worker.py` | Чтение в фоне, лимит истории, сведения о merge/rebase, запоздалый результат и ошибка, повторный вход при смене busy, прекращение показа старых файлов сразу при смене коммита |
| `tests/ui/test_open_remote_dialog.py`, `test_remote_repository.py`, `test_remote_clone_workflow.py` | Открытие из File и «+», автоматический просмотр клона, навигация, обе версии файла, повтор после ошибки, отсутствие локальных действий, закрытие соседней вкладки |

Общая фикстура `ssh_shell` направляет команду для SSH в локальную
оболочку в каталоге временного репозитория. Подключение к сети не требуется.
Для визуальной проверки используйте [снимки обеих тем](../../!researches/gitkraken/analysis/after/ssh-read/index.html).

### R3. Независимые вкладки

| Тесты | Что проверяют |
|---|---|
| `tests/viewmodels/test_repo_session.py` | Повторное открытие, независимые очереди мутаций, отложенное освобождение ресурсов, защита записи, поздняя ошибка и закрытие из сигнала занятости |
| `tests/utils/test_remote_config.py`, `tests/viewmodels/test_remote_tabs.py`, `test_repo_tabs_viewmodel.py` | Белый список полей, старый конфиг, повреждённые записи, индекс активной вкладки, порядок и групповое закрытие |
| `tests/ui/test_repo_sessions.py` | Реальный локальный коммит при задержанном чтении SSH, раздельные Undo/Redo, закрытие и повторное открытие с тем же ключом, отложенное чтение при запуске |
| `tests/ui/test_session_navigation.py` | Фоновые ответы worktree и подмодуля, фокус поиска, черновик терминала и локальная раскладка после выхода с SSH-вкладки |
| `tests/ui/test_file_editor.py` | Сохранность черновика при переключении и отказ закрывать фоновый редактор при конфликте с внешним изменением файла |
| `tests/ui/test_remote_tabs.py`, `test_remote_clone_workflow.py` | Одновременные индикаторы, перенос и закрытие вкладок, завершение клонирования в фоне без переключения фокуса |

Для ручной проверки откройте локальный репозиторий и SSH-вкладку.
Во время чтения вернитесь к локальному графу и сделайте коммит.
Проверьте карточку, доступность Undo и историю после возврата из SSH.
Закройте окно с активной локальной вкладкой. После запуска запрос к серверу
должен начаться при выборе SSH-вкладки.
[Обе темы и четыре состояния](../../!researches/gitkraken/analysis/after/ssh-sessions/index.html).

### R4. Изменения по SSH

| Тесты | Что проверяют |
|---|---|
| `tests/core/test_remote_refs.py`, `tests/viewmodels/test_remote_refs.py` | Паритет команд, автор, первый коммит, checkout и detached HEAD, ветки с настройками, reset, смена индекса во время записи дерева |
| `tests/core/test_remote_index.py`, `tests/viewmodels/test_remote_index_commands.py` | Stage и Unstage целиком и по строке, CRLF, отсутствие последнего LF, особые пути, intent-to-add, восстановление blob и обновление stat |
| `tests/core/test_remote_file_mutations.py`, `tests/viewmodels/test_remote_file_mutations.py` | Защита пути и исходных байтов, обрыв stdin, откат при index.lock, игнорирование и прекращение отслеживания, отмена и повтор |
| `tests/viewmodels/test_remote_actions.py` | Очередь вкладки, состояние после Stage, внешний индекс с прежними флагами, отказ обновления после успешной записи, защита заменённого файла |
| `tests/ui/test_remote_actions.py` | Поля diff, форма коммита, меню веток и файлов, черновик при ошибке, повторная проверка после подтверждения, другая активная вкладка во время записи |

Для ручной проверки измените один файл в два приёма. Подготовьте только
первую правку и создайте коммит. Проверьте содержимое коммита и остаток
в Unstaged. Выполните Undo и Redo, сравните SHA и рабочий файл.
Откройте редактор, измените файл извне и попробуйте сохранить черновик.
Новая версия на сервере должна сохраниться, а текст черновика остаться
доступным для копирования.
[Снимки окна](../../!researches/gitkraken/analysis/after/ssh-actions/index.html).

### R5. История и разрешение конфликтов по SSH

| Тесты | Что проверяют |
|---|---|
| `tests/core/test_remote_sequences.py` | Слияние в другую ветку, fast-forward и no-ff, повторные остановки Rebase, оба режима Cherry-pick и Revert, выбор родителя, чужие изменения перед Abort |
| `tests/core/test_remote_conflicts.py` | Стадии индекса, двоичные файлы, удаление одной стороны, передача через stdin, внешняя правка, блокировка индекса, обрыв после успешной записи |
| `tests/core/test_remote_rewrite.py` | Squash и Drop в вершине и середине истории, короткие SHA, посторонние изменения, отказ при некорректном диапазоне |
| `tests/viewmodels/test_remote_history.py` | Сценарии истории из `test_review_2026_09_05.py`, проверка веток, внешнее разрешение, смена операции, продолжение и возврат на исходную ветку |
| `tests/ui/test_remote_history.py` | Меню веток и коммитов, редактор и черновики, повторная загрузка, разрешение удалением, Continue, Abort, Undo и состояние панели после записи |

Для ручной проверки в тестовой копии измените одну строку по-разному в
двух ветках. Влейте вторую ветку в первую. Откройте конфликт, сохраните
решение, проверьте родителей нового коммита, выполните Undo и Redo.
Повторите с Rebase и добавьте решение через `git add` вне приложения.
После Continue проверьте следующий шаг или чистый статус и активную ветку.
[Пример слияния](../../!researches/gitkraken/analysis/after/ssh-history/index.html).

### R6. Stash и Undo/Redo по SSH

| Тесты | Покрытие |
|---|---|
| `tests/core/test_remote_stash.py` | Сохранение всего, индекса и одного файла, Apply, Pop, Drop, смена OID, конфликты и потеря ответа SSH |
| `tests/core/test_remote_stash_files.py` | Три дерева, двоичные и удалённые файлы, выбор путей, изменение между проверкой и чтением |
| `tests/viewmodels/test_remote_stash_commands.py`, `test_remote_stash.py` | Отмена и повтор, чужие изменения, отказ Drop, переподключение, сохранность индекса |
| `tests/viewmodels/test_remote_history_guards.py` | Проверка обоих checkout, блокировки, защита от постороннего коммита, повтор после отказа, Pull с полученной вершиной |
| `tests/ui/test_remote_stash.py` | Меню, граф, просмотр новых файлов, групповое восстановление и редактор конфликта |

Для ручной проверки подготовьте один файл, измените его ещё раз и создайте
новый файл. Сохраните всё в stash, выберите две версии и восстановите их.
Первый Undo должен вернуть чистую копию, второй — исходные рабочие и
подготовленные версии. Проверьте два Redo. Затем вызовите конфликт Pop,
проверьте сохранность stash и разрешите конфликт без создания коммита.
[Пример в обеих темах](../../!researches/gitkraken/analysis/after/ssh-stash/index.html).

### R7. Синхронизация и адреса в SSH-вкладке

| Тесты | Покрытие |
|---|---|
| `tests/core/test_remote_network.py` | Обмен с временным bare, SHA-1 и SHA-256, публикация, разные имена веток, форк, выбор стратегии, подмена URL и отказ сервера |
| `tests/core/test_remote_progress.py` | Частичные строки stderr, проценты до выхода процесса, обе трубы, таймаут, завершение дочерних процессов и безопасные ошибки |
| `tests/core/test_remote_management.py` | Добавление, удаление, возврат настроек и ссылок, блокировки Git, чужие изменения и маскирование адресов |
| `tests/viewmodels/test_remote_sync.py` | Реальная очередь SSH-вкладки, запрет повторного запуска, отмена предпросмотра, конфликт Pull, сохранение стека и повтор без сети |
| `tests/ui/test_remote_sync.py` | Меню, панель, состояние прогресса, публикация, Pull, управление адресами и выбор другого сервера в узком окне |

Для ручной проверки подключите серверную рабочую копию к тестовому bare.
Создайте по коммиту с каждой стороны. После Fetch проверьте обе вершины и
счётчики. Откройте Pull, отмените его и проверьте неизменность рабочей ветки.
Повторите Pull с Merge, выполните Undo и Redo, затем Push и сравните OID
на обеих сторонах. Повторите с новой веткой и другой целью отправки.
В Remotes добавьте и удалите тестовый адрес, проверьте результат Undo.
[Пример в двух темах](../../!researches/gitkraken/analysis/after/ssh-sync/index.html).

### R8. Обрыв связи и восстановление SSH-сессий

| Тесты | Что проверяем |
| --- | --- |
| `tests/core/test_remote_transport.py` | Ошибки SSH и вложенного Git, тайм-аут, каталог, отсутствие Git, отсутствие секретов в сообщениях |
| `tests/viewmodels/test_remote_repository_viewmodel.py` | Потеря связи при чтении графа, коммита, файла и перед редактированием. Нарастание и сброс задержки, отмена при отказе в доступе, настройки уже запущенной задачи |
| `tests/viewmodels/test_remote_actions.py` | Потеря ответа при записи и после неё, сохранение подтверждённой команды в Undo, отсутствие повторной записи |
| `tests/ui/test_remote_reconnect.py` | Восстановление после перезапуска, меню фоновой вкладки, заголовок, черновик, таймеры, применение настроек в открытых и новых сессиях |
| `tests/ui/test_remote_tab_state.py` | Глобус и спиннер, обе темы и раскладки, перенос вкладки и закрытие при открытом меню |
| `tests/ui/test_remote_settings.py`, `tests/utils/test_remote_config.py` | Границы, значения по умолчанию, сохранение, отмена, ошибка записи, отключение автоподключения в другом окне |
| `tests/ui/test_open_remote_dialog.py`, `tests/ui/test_remote_clone_dialog.py` | Выбор псевдонима, ручной ввод и повторное чтение изменённого файла при следующем открытии |

Для ручной проверки откройте две вкладки, начните ввод сообщения коммита
и прервите соединение с тестовым сервером. Обновите граф. Сверьте
[состояния вкладки](../../!researches/gitkraken/analysis/after/ssh-reconnect/index.html).
Восстановите сеть, вызовите `Reconnect` для фоновой вкладки и убедитесь,
что активная страница осталась на месте. После перезапуска проверьте
отсутствие запросов к невыбранному серверу до явного обращения к нему.

### R9. Одинаковые сценарии для локальной и SSH-сессии

Из корня проекта в окружении с `QT_QPA_PLATFORM=offscreen` выполните два полных прогона.

```bash
python -m pytest --repo-backend=local
python -m pytest --repo-backend=remote
```

Без параметра pytest собирает оба варианта общих сценариев за один запуск.
Специализированные тесты остаются включёнными в каждом режиме. Для ускорения
при установленном `pytest-xdist` можно добавить `-n 6 --dist=loadfile`.

| Набор | Что должно совпасть |
|---|---|
| `tests/core/test_repository.py`, фикстура `repo_reader` | HEAD, статус, список веток, метки, история, получение коммитов и ошибки чтения |
| `tests/core/test_repository_equivalence.py` | На SHA-1 и SHA-256 проверить upstream и расхождение веток, bare, отдельный worktree с detached HEAD, двоичные и удалённые файлы, имена со спецсимволами, оба пути переименования, содержимое stash и три стадии конфликта. Просмотр корневого коммита не добавляет объекты в Git |
| `tests/viewmodels/test_session_equivalence.py` | Переключение ветки и отмена, detached HEAD, Stash/Pop, разрешение и отмена merge, отмена Pull после Fetch, fast-forward и Push в локальный bare. Проверять также файлы, индекс и ссылки на диске |
| `tests/ui/test_session_equivalence.py` | В видимом окне выбрать WIP, добавить два файла в индекс, создать коммит, отменить и повторить его. Проверить граф, автора, родителя и содержимое. После Undo файлы снова в индексе, после Redo совпадает идентификатор созданного коммита |

В [галерее R9](../../!researches/gitkraken/analysis/after/ssh-equivalence/index.html)
можно сравнить подготовку коммита, Undo и Redo в обеих темах.

`python -m pytest -q -s tests/viewmodels/test_remote_performance.py`
запускайте отдельно от других тестов для замера времени. В истории 5000
коммитов и 50 слияний. В каждом из трёх открытий с лимитом 500 и 5000
проверяются данные графа, HEAD, ветки, тег, remote, stash, индекс и рабочие
изменения. Допускаются до трёх запусков SSH и медиана раскладки меньше
секунды. Подменён только процесс SSH. Задержка сети и отрисовка не измеряются.

В `tests/core/test_remote_live.py` тот же сценарий чтения статуса и истории
выполняется локально и через настоящий SSH. Без `GIT_PY_SSH_TEST_TARGET`
пропускается только параметр с маркером `ssh_live`. Ошибочный адрес и отказ
сервера должны завершать проверку ошибкой без вывода адреса и ответа сервера.
Для прогона без внешних подключений даже при заданном адресе укажите
`-m "not ssh_live"`.

### Регрессии итогового аудита R0–R9

- В Windows `tests/core/test_status.py` открывает индекс без совместного
  доступа. Проверить чтение после снятия блокировки и ограничение числа
  повторов при постоянном отказе. Другие ошибки возвращаются сразу.
- В `tests/core/test_remote_refs.py` и `test_remote_stash.py` проверить
  сохранность HEAD, индекса и файлов при уже занятой ссылке, скрытых
  правках и intent-to-add. В `test_remote_files.py` и
  `test_repository_equivalence.py` проверить замену файла каталогом
  и переименование внутрь него. Патч не должен включать соседние файлы.
- В `tests/viewmodels/test_remote_history.py` и
  `test_remote_repository_viewmodel.py` оборвать чтение после конфликта,
  повторить подключение, сменить или закрыть вкладку из обработчика ошибки.
  Убедиться, что сохраняется правильное действие для Continue и Abort.
- В `tests/ui/test_remote_panel_audit.py` проверить поиск и отмену выдачи,
  меню на невыделенном коммите, значки файлов, настройку Split и разные
  ширины графа после восстановления `~/Repo` и `~/repo`. В
  `test_session_shell_audit.py` проверить History, Ctrl+F и Ctrl+Z, устаревшие
  действия меню и выбор локального stash после изменения списка другим клиентом.
- [Сопоставить результаты](REMOTE_SESSIONS_AUDIT.md) с
  [обеими темами](../../!researches/gitkraken/analysis/after/ssh-audit/index.html)
  на обычной ширине и в узком окне. Повторить UI-проверки при `QT_SCALE_FACTOR=1.5`.

### SSH: первый запуск и смена ключа без перезапуска

- Таймаут SSH push: `tests/core/test_ssh_auth.py` проверяет отправку дольше
  прежних 60 секунд, явный лимит и доменную ошибку с его значением;
  `tests/viewmodels/test_ssh_settings.py` — дефолт старого конфига, применение
  нового лимита без перезапуска и повтор после таймаута (sync/async).
  `tests/utils/test_config.py` проверяет диапазон и некорректные значения,
  `tests/ui/test_settings_dialog.py` — OK/Cancel, восстановление поля и сохранение
  посторонних ключей. Долгая передача моделируется без внешней сети и ожидания.

- `tests/ui/test_ssh_setup.py`: генерация из Clone сохраняет пути и сразу видна в
  Settings; генерация из Settings сохраняет только SSH-поля даже при Cancel;
  настоящий `ssh-keygen` создаёт пару в изолированном `~/.ssh`.
- `tests/ui/test_clone_dialog.py`: отсутствие каталога, `.ssh` как файл,
  недоступный каталог и существующий `.pub`. Нельзя перезаписывать файлы или
  автоматически переносить приватный ключ в `.ssh-py`/temp. Домашний каталог
  этих тестов всегда подменяется на `tmp_path`.
- `tests/core/test_ssh_auth.py`: выбранный ключ передаётся clone/push/fetch с
  сохранением окружения; пути с пробелами и спецсимволами; SSH `push_url` при
  HTTPS fetch URL; отсутствующий приватный ключ даёт `AuthError` до подключения.
- `tests/viewmodels/test_ssh_settings.py`: один ViewModel подхватывает два
  последовательно выбранных ключа для clone/push/pull/fetch и checkout/reset
  удалённой ветки; проверяются sync и async, ошибка сохранения передаётся сигналом.
- Сетевые SSH-вызовы заменяются моками; настоящие сетевые операции в остальных
  Git-тестах используют локальные bare-репозитории.

### ИИ-сообщения коммитов

- `tests/core/test_staged_diff.py`: HEAD → index, частичный staging, первый коммит,
  удаление/rename/binary, конфликты, ограничение размера, отсутствие изменений Git.
  Компактный контекст: 1100 переносов при `diff.renames=false`, крупные удаления,
  перенос с правками, изображения/SVG/RAW и бинарные файлы неизвестного расширения,
  сохранение списка операций при пропуске больших патчей, приоритет небольших
  текстовых правок, режимы файлов и одинаковые blob в разных путях.
- `tests/utils/test_ai_client.py`: локальный HTTP-сервер, `/models`, `/chat/completions`,
  авторизация, язык и промпт, некорректные ответы, HTTP-ошибки и запрет redirect.
  Также: нативные параметры MiniMax только для его API, итоговый JSON после
  пояснений/метки `json`, буквальные теги, отклонение незавершённых ответов и
  промежуточных черновиков, конкретные ошибки полей без эха содержимого.
- `tests/viewmodels/test_ai_generation.py`: фоновые запросы, повторный запуск,
  ошибки/retry, изменение текста/index/ветки/репозитория, обновление настроек.
- `tests/ui/test_ai_workflow.py`: раскрытие моделей по клику, ручной ID, проверка
  модели, OK/Cancel настроек, пресеты/язык, звёздочки → заполнение полей → commit.

Сетевая часть тестируется без обращения к внешним провайдерам и без реальных ключей.

### Выбор строк и блоков (F06)

1. В `tests/core/test_partial_patch.py` проверить разные версии HEAD, индекса
   и рабочей папки, выбор внутри замены и нескольких блоков, повторяющиеся
   строки, заголовки внутри текста, CRLF, отсутствие LF, linked worktree,
   запрет устаревшего снимка и ошибку до публикации индекса.
2. В `tests/core/test_file_diff.py` проверить один полный контекст для
   разнесённых изменений в Unstaged, Staged и коммите. Сравнить координаты
   каждой изменённой строки с компактным патчем.
3. В `tests/viewmodels/test_selection_commands.py` сверить индекс и рабочие
   байты после одной команды, Undo и Redo. Подменить файл и запись индекса,
   проверить сохранность внешней правки и отказ при превышении лимита копии.
4. В `tests/ui/test_diff_selection.py` и `tests/ui/test_partial_staging_workflow.py`
   проверить выделение мышью и блок под курсором в Unified и Split, в том числе
   переход в Full document, отмену подтверждения, смену стороны, блокировку
   повторного запуска и фактические байты оставшихся изменений.

### Исправление последнего коммита (F07)

В `test_amend_commit.py` каждого слоя используются временные репозитории.

1. Core проверяет SHA-1 и SHA-256, первый и merge-коммиты, detached HEAD,
   прежнего автора с датой, нового коммиттера, частичный staging, неизменность
   индекса и рабочей папки. Отдельно проверяются скрытые родители, незавершённые
   операции, конфликты, смена HEAD, ссылки, состава индекса и публикации.
2. ViewModel проверяет запись команды и возврат по точным SHA, отказ в чужом
   контексте, linked worktree, сохранение последующих изменений и отсутствие
   фиктивного Undo при совпадении нового и старого SHA.
3. Интерфейс проверяет вход из WIP и палитры на чистой ветке, восстановление
   черновика, предупреждение о публикации, отмену по умолчанию, фактическое
   содержимое сообщения и индекса, поздний результат и смену выбора при Undo/Redo.

### Stash All и выбор Pull после аудита GitKraken

1. Подготовить два разных содержимых одного файла в индексе и рабочей
   папке, добавить untracked и ignored. Через граф, панель и контекстное
   меню группы проверить Cancel, Discard и Stash All. В stash должны попасть
   обе версии и untracked, ignored должен остаться на диске.
2. Отклонить устаревшее подтверждение. Смоделировать отказ и сбой очистки
   после записи архива. Проверить его SHA, реальный статус, отсутствие
   второго сброса и ложной записи Undo. Повторить Undo с чужим верхним stash.
3. На bare-репозитории с разными именами веток получить новую вершину.
   Сверить ahead/behind, оба SHA, выбранный SSH-ключ и единственный Fetch.
   При отмене проверить HEAD, tracking-ссылку и Redo. Поменять ветку,
   URL, tracking SHA или файлы в открытом диалоге и проверить отказ.
4. Проверить ff-only, Merge и Rebase на линейной истории и при расхождении.
   Проверить родителей, сохранность чужих файлов, конфликт, Continue и Abort
   после открытия заново. Проверить отказ Rebase для опубликованной истории.
   После нового коммита на сервере Redo должен вернуть прежний локальный SHA.
5. Сверить [снимки обеих тем](../../!researches/gitkraken/analysis/after/sync/index.html).
   Регрессии находятся в `core/test_reviewed_stash.py`, `ui/test_wip_safety.py`,
   `core/test_pull_strategies.py`, `viewmodels/test_pull_review.py`,
   `ui/test_pull_dialog.py` и `ui/test_pull_workflow.py` внутри `tests/`.

### Хуки Git при commit и amend (F15)

1. Создать локальные репозитории SHA-1 и SHA-256 с частично подготовленным
   файлом и посторонними правками. Установить тестовые хуки. Без разрешения
   Commit и Amend выполняются без запуска скриптов. Проверить и Undo/Redo.
2. Открыть Hooks off. Проверить путь, отмену, отказ записи, отзыв разрешения,
   независимую связанную рабочую копию и отсутствие разрешений в экспорте
   F14. Проверить таймаут по умолчанию и граничные значения 1 и 3600 секунд.
3. Включить разрешение, указать относительный `core.hooksPath`. Реальными
   pre-commit, prepare-commit-msg и commit-msg проверить порядок, состав
   индекса, изменение текста и добавление файла. Проверить автора, время,
   коммиттера, родителей при amend и отклонение устаревшего подтверждения.
4. Отклонить коммит после изменения индекса. Проверить вывод в Git hooks,
   оба поля формы и отсутствие новой записи Undo. Исправить ошибку,
   повторить один раз. После Undo/Redo сверить SHA, локальные изменения
   и счётчик запусков. Отдельно проверить обычный черновик при amend.
5. Во время медленного pre-commit проверить отзывчивость Qt, вывод до
   завершения, блокировку повторного запуска, смены репозитория и закрытия.
   Повторить с таймаутом и Cancel во время pre-commit и post-commit.
   После записи HEAD нужен SHA и предупреждение. Сдвиг HEAD другим процессом
   не должен попасть в Undo. Чужой index.lock остаётся на месте.
6. Проверить отсутствие консоли Windows, завершение потомков, закрытие
   каналов и ограничение отчёта при большом выводе. Сверить с
   [галереей F15](../../!researches/gitkraken/analysis/after/hooks/index.html).

Регрессии находятся в `test_commit_hooks.py` во всех четырёх каталогах тестов,
`tests/core/test_commit_process.py` и `tests/ui/test_commit_hooks_settings.py`.
Соседние сценарии покрыты тестами Commit, F06, F07 и F14.

### Темы, сочетания клавиш и перенос настроек (F14)

При прямом создании MainWindow проверить, что тема применена и к обычным
контролам Qt, и к графу, заголовку графа, строкам Staged и Unstaged.
В `tests/ui/test_settings_audit.py` сравниваются пиксели снимков виджетов
при старте с каждой из тем и при переключении в обе стороны.

1. Запустить со старым или испорченным JSON, затем с сохранённой светлой
   темой и нестандартными размерами. Проверить тему до создания MainWindow,
   после закрытия и при повторном открытии. Неизвестные локальные поля,
   настройки автора, AI и SSH должны сохраняться.
2. Открыть репозиторий, выделить коммит, настроить ширины колонок и
   прокрутить граф. В Settings → Appearance изменить тему, размеры текста,
   цвет main и режимы сравнения. Проверить образец, Cancel, ошибку записи,
   затем OK. Только успешное сохранение меняет открытые окна. Проверить
   контраст текста и меток на светлых и тёмных фонах и Reset palette.
   На графе сверить пунктир и три полоски stash с цветом его линии.
   При наведении и выборе строк stash и Uncommitted changes горизонтальная
   подсветка видна внутри круга и в разрывах пунктира. Линия графа доходит
   до края круга. В обеих темах контур и полоски stash сохраняют цвет линии.
3. Переключить тему при открытом Split, изображении, ручной правке файла
   и результате конфликта. Сверить выделение, прокрутку, текст, Undo/Redo
   и возможность завершить конфликт. В терминале проверить вывод ANSI,
   сохранение ввода и процесса. Повторить при 100% и 150%.
4. В Shortcuts проверить совпадение Ctrl+K, общий префикс с существующим
   действием, занятые Open/Quit и восстановление исходных назначений.
   Назначить Alt+F3 поиску, применить и вызвать команду в репозитории.
   Проверить подсказки, сохранение файла и перемещение строк rebase.
5. Экспортировать черновик. Проверить восемь полей интерфейса, отсутствие
   путей, авторов, ключей, списка репозиториев и неизвестных действий.
   Попробовать записать поверх активной конфигурации. Импортировать
   полный и частичный JSON версии 1, сравнить строки до и после. Проверить
   отмену на обоих шагах, отказ записи, неверную версию, дубли полей,
   неизвестный ключ, размер свыше 64 КиБ и конфликт клавиш с локальными.
   Сверить с [галереей F14](../../!researches/gitkraken/analysis/after/appearance/index.html).

Автотесты находятся в `tests/utils/test_config.py`, в `test_settings_transfer.py`
из каталогов `tests/utils` и `tests/ui`, а также в `tests/ui/test_settings_audit.py`,
`test_theme.py`, `test_graph_theme.py`, `test_diff_theme.py` и `test_terminal_theme.py`.

### Подмодули Git (F13)

1. В `tests/core/test_submodules.py` проверить SHA-1 и SHA-256, объявление
   без checkout, деинициализацию, detached HEAD, активную ветку, связанный
   worktree, отсутствующий объект и конфликт стадий. При чтении запретить
   сеть, внешние фильтры и переход по подменённым путям. URL в UI скрывает
   данные доступа и параметры запроса.
2. В `tests/core/test_submodule_operations.py` проверить на локальном bare
   Init без клонирования, Update на SHA индекса при другом tip, смену gitlink
   после подтверждения, ошибку первой загрузки и получение одного недостающего
   объекта. Сохранить правки, игнорируемые файлы, вложенные рабочие папки и
   коммиты без ветки. Допуск file ограничить тестовой командой или monkeypatch.
3. В `tests/viewmodels/test_submodules.py` проверить команды без общей отмены,
   отдельный дескриптор в потоке, поздний результат другой вкладки, снятие
   блокировок после ошибок, сравнение разошедшихся историй с одинаковыми
   деревьями и выбор изменения gitlink в серии.
4. В `tests/ui/test_submodules.py` и `tests/ui/test_submodule_workflow.py`
   проверить фильтр, исчезновение пути, отмену подтверждений, список слева,
   палитру, переход в отдельную вкладку, сохранность черновика и повторный
   переход без дубликата. При сравнении из F02 поменять стороны, проверить
   коммиты и патч подмодуля, неизменность обоих HEAD и сравнения родителя.
   Сверить с [галереей F13](../../!researches/gitkraken/analysis/after/submodules/index.html).

### Пошаговый bisect (F12)

1. В `tests/core/test_bisect.py` построить локальные истории SHA-1 и SHA-256,
   в том числе со слиянием. Найти первый bad, проверить соседние границы,
   пропуски с однозначным результатом и несколькими кандидатами. Проверить
   восстановление ветки, detached HEAD и отдельный журнал linked worktree.
2. Отклонить неверные границы, чужую сессию, подмену журнала, маркеров и refs,
   внешний checkout и занятую исходную ветку. Сверить файлы и индекс после
   отказа, включая игнорируемый путь, возникающий только в середине диапазона.
3. В `tests/viewmodels/test_bisect*.py` проверить устаревшие предпросмотры,
   повторные ответы, выделенный Git-дескриптор, смену репозитория и поздний
   результат, отказ при изменении файлов, фоновый опрос, защиту редактора
   и исходные стеки Undo/Redo. Начать поиск извне до очередного опроса.
4. В `tests/ui/test_bisect.py` и `test_bisect_workflow.py` проверить палитру,
   вход из одной и двух строк графа, переход в Worktrees, подтверждение и отмену,
   защиту от двойного клика и закрытия во время записи. Закрыть приложение
   после первого ответа, открыть ту же папку, завершить поиск и сделать Reset.
   В основной папке оставить разные версии файла в индексе и на диске.
   В соседней выполнить Skip, сменить вкладку и вернуться. Проверить журнал,
   переход к пропущенному коммиту в графе без смены HEAD и обе исходные версии.
5. Проверить узкую панель и масштаб 150%, сравнить с
   [снимками приложения](../../!researches/gitkraken/analysis/after/bisect/index.html).
   Прогнать регрессии F08, F10, F11, истории команд, графа и редактора файлов.

### Патчи и серии (F11)

1. `tests/core/test_patches.py` проверяет полный экспорт Staged и Unstaged,
   коммита, пустого дерева и сравнения. Проверить SHA-1 и SHA-256, двоичные
   данные для внешнего Git, режим файла, кириллицу, переименование, длинную
   строку без LF, отказ в перезаписи при смене файла и сохранность индекса.
2. `tests/core/test_patch_apply.py` применяет патчи отдельно к индексу и
   рабочим файлам. Проверить создание, удаление, rename, CRLF, mode, новый
   репозиторий и связанную папку, отказы при выходе за пределы папки,
   ссылках, подмене файла, устаревшем индексе, частичном отказе записи
   и потере актуальности при завершающей проверке. После Undo остаются
   посторонние файлы и правки.
3. `tests/core/test_patch_series.py` передаёт mbox между временными
   репозиториями. Проверить автора, дату и сообщение, границы серии,
   недопустимое второе письмо, два конфликта подряд с переоткрытием,
   внешний git add при отсутствии исходного объекта, испорченные данные
   и пустое решение. Abort возвращает исходный HEAD.
4. `tests/viewmodels/test_patch_commands.py` проверяет занятость, выделенный
   менеджер, единый Undo/Redo, сохранность прежних стеков при Abort и отказ
   устаревшей команды. `tests/viewmodels/test_patch_viewmodel.py` проверяет
   все байты после обрезки превью, изменение файла после подтверждения,
   смену вкладки и запоздалые ответы.
5. `tests/ui/test_patch_dialog.py` и `tests/ui/test_patch_workflow.py`
   проверяют вход из Edit, графа и F02, смену направления, подсказки,
   целевую сторону, сохранение настроек, редактор конфликта и перезапуск.
   Повторить при масштабе 150% с тестами графа, сравнения, истории команд
   и F10. Сверить [снимки приложения](../../!researches/gitkraken/analysis/after/patches/index.html).
6. В регрессии команд `test_processor_pushes_merge_then_three_way_undo`
   повторить Redo со сдвигом времени создания коммита. При неизменных
   родителях, дереве и сообщении SHA слияния должен совпасть.

### Интерактивный rebase (F10)

1. `tests/core/test_rebase_plan.py` проверяет диапазон текущей ветки на
   SHA-1 и SHA-256, границы root и merge, первый squash/fixup, удаление всех
   шагов, подмену содержимого и ветки, чистоту рабочей папки и индекса.
   Для Undo/Redo проверить блокировки, посторонние файлы и отказ при записи.
2. `tests/core/test_interactive_rebase.py` запускает системный Git во временных
   репозиториях. Проверить многострочные сообщения, все пять действий,
   остановку на squash/fixup с ручным или пустым решением, несколько конфликтов,
   отдельный git-dir рабочей папки и подмену шагов в todo и done.
3. `tests/viewmodels/test_rebase_plan.py` и
   `tests/viewmodels/test_interactive_rebase.py` проверяют черновик, задержанные
   ответы, повторный запуск, изоляцию фоновой команды, перезапуск на двух шагах,
   повреждение описания операции и невозможность обхода через обычный rebase.
   Abort восстанавливает прежнюю историю действий. Успех добавляет одну команду.
   Сверить точные SHA и содержимое файлов после Undo и Redo.
4. `tests/ui/test_interactive_rebase.py` и
   `tests/ui/test_interactive_rebase_workflow.py` проверяют вход из графа
   и палитры, перенос строк, клавиатуру, предупреждения, подтверждение,
   видимый текущий шаг, ручное решение и Continue после внешнего `git add`.
   Повторить с `QT_SCALE_FACTOR=1.5` вместе с тестами панели конфликтов и графа.
5. Вместе с F10 прогнать обычный rebase, squash, reword, drop, merge,
   работу внешнего Git, историю команд и конфликтов. Сравнить видимые шаги
   с [примером из приложения](../../!researches/gitkraken/analysis/after/rebase/index.html).

### Reflog и восстановление ветки (F09)

1. В `tests/core/test_reflog.py` проверяются постраничное чтение 25 000
   записей, действительные значения до и после события, изменение файла
   между страницами, пустые и повреждённые записи, доступность объектов
   SHA-1 и SHA-256, отдельный HEAD связанной папки и общие журналы веток.
2. В `tests/core/test_reflog_recovery.py` проверяются внешний reset и rebase,
   detached HEAD, занятые и ещё не созданные ветки в соседних папках,
   конкурирующие изменения и отмена подготовленной транзакции Git.
   После отказа не должны остаться блокировки, созданные приложением.
3. В `tests/viewmodels/test_reflog.py` проверяются поздний ответ после
   закрытия или смены папки, устаревшее подтверждение, отмена перехода
   в граф, удаление просмотренного объекта, Undo при загрузке страницы
   и перезапуск приложения с пустым стеком команд.
4. В `tests/viewmodels/test_reflog_recovery.py` проверяются Undo и Redo
   на исходном SHA, упаковка refs, исчезновение объекта и запрет удаления
   перемещённой, занятой или заново созданной ветки.
5. В `tests/ui/test_reflog.py` и `test_reflog_recovery.py` проверить входы
   из меню, палитры и графа, выбор Before для reset, фильтр, подгрузку,
   подтверждение полного SHA и двойное нажатие. Сравнить HEAD, журнал HEAD,
   индекс и содержимое файлов до и после просмотра, создания, Undo и Redo.
   Проверить черновик сообщения и восстановление размеров. Повторить при 150%.
6. После `reset --soft` показать прежний коммит при лимите истории 1.
   Линия WIP должна идти к текущему HEAD, прежний коммит должен быть виден
   в отдельной полосе. Повторить регрессии из `test_wip_graph_regression.py`.

### Рабочие папки Git (F08)

1. В `tests/core/test_worktree_inventory.py` проверяются основная и связанные
   папки, detached HEAD, блокировки, недоступные записи, занятые ветки,
   SHA-1 и SHA-256, staged и unstaged, бинарные файлы и подмена каталога.
2. В `tests/core/test_worktree_management.py` проверяются занятый путь, смена
   SHA, частично завершённый Add, незарегистрированные файлы, игнорируемые
   данные, нестандартные записи индекса и занятые дескрипторы Windows.
3. В `tests/viewmodels/test_worktree_commands.py` и `test_worktree_management.py`
   проверяются цепочка Add → Lock → Unlock → Remove и обратный порядок,
   сохранение команды при отказе Undo/Redo, отдельные фоновые менеджеры,
   защита открытых вкладок и отмена запоздавших ответов.
4. В `tests/ui/test_worktree_management.py` и `test_worktree_workflow.py`
   проверяются запуск из меню, граф, правая панель, оба индекса до и после
   просмотра, создание ветки отдельной командой, повторное открытие вкладки,
   раздельные черновики для открытых вкладок и очистка после закрытия,
   запуск и остановка оболочки и сохранение размеров. Повторить при 150%.
5. Проверить соседние сценарии `test_other_worktrees.py`,
   `test_branch_worktree_checkout.py`, `test_worktree_refresh.py` и
   `test_repository_handles.py`. После синхронного обновления переименование
   каталога pack должно быть доступно до следующего события Qt.

### Текстовый diff и изображения (F04, F05)

- `tests/core/test_diff_alignment.py` проверяет сопоставление строк, диапазоны
  символов, пробелы, CRLF и отсутствие перевода строки в конце файла.
- `tests/ui/test_split_diff.py` и `tests/ui/test_diff_review.py` проверяют
  синхронизацию колонок, прокрутку длинного документа, четыре сочетания
  компоновки и контекста, фактическое содержимое индекса, Undo и недоступность
  действий при Ignore spaces. В `test_qt_lifecycle_r2_6.py` файл меняется
  до отложенной прокрутки, обе компоновки должны показать новый текст.
- `tests/core/test_revision_diff.py` и `tests/viewmodels/test_revision_compare_viewmodel.py`
  покрывают запрос полного патча, отказ при превышении лимита и смену файла
  во время фоновой загрузки.
- `test_image_diff.py` в `tests/core`, `tests/viewmodels` и `tests/ui` покрывает
  раздельные версии HEAD, индекса и рабочей папки, переименование, удаление,
  ошибки и лимиты каждой стороны, смену выбора и режимы Two up, Swipe, Onion skin.

Проверки одиночного просмотра и совместимости сохраняются.

- `tests/core/test_file_content.py`: независимые байтовые версии worktree/index/commit,
  первый коммит, удаление, переименование, stash, отсутствующий файл и сохранность Git.
- `tests/viewmodels/test_image_preview.py`: чтение и декодирование в рабочем потоке,
  устаревшие результаты при смене стороны/снятии выделения/закрытии репозитория,
  ошибки декодирования и обновление WIP без вычисления текстового diff.
- `tests/ui/test_image_view_widget.py`: PNG/JPEG/BMP/WebP/SVG, прозрачность,
  Fit/100%/масштаб, resize, очистка при ошибке, клик по файлу коммита и переключение
  worktree → staged → commit → текст, новый файл в репозитории без коммитов.

### Построчное и AI-разрешение конфликтов (2026-09-19)

- `tests/ui/test_ai_prompt_settings.py`: две вкладки промптов, языковые шаблоны,
  сохранение черновиков при смене языка, reset/undo, зависимые галочки ветки,
  Cancel на обоих уровнях и путь Settings → сохранение → AI-разрешение с тем же промптом.
- `tests/utils/test_ai_prompt_config.py`: старые конфиги, отсутствующий промпт
  при выбранном языке, сохранность пользовательской инструкции, строгие bool-поля.
- `tests/utils/test_ai_client.py`: все комбинации добавления ветки в summary
  и description, отсутствие дублей метки, detached и unborn HEAD.
- `tests/utils/test_config.py`: одновременная подготовка конфигов с последовательной
  атомарной заменой файла в Windows; ошибка записи сохраняет прежний файл.

- `tests/core/test_conflict_resolution.py`: независимые изменения, соседние
  замены, add/add и modify/delete, сохранность обеих сторон, кодировки и EOF.
- `tests/viewmodels/test_conflict_editor.py`: порядок кликов, повторный выбор,
  частичные/полные чекбоксы, удаление и повторное добавление строк, несколько
  конфликтов, ручное редактирование, фоновые запросы, отмена/смена файла,
  поздние ответы, ошибки и сохранение общих настроек AI.
- `tests/ui/test_conflict_selection.py` и `test_conflict_dialog.py`: реальные
  hover и клики +/−, подсветка символов, пустые ячейки выравнивания, две стороны
  сверху и результат снизу, синхронизация прокрутки, ручной ввод, удержание
  черновика при ошибке записи, редактирование промпта и восстановление layout.
- `tests/utils/test_ai_conflicts.py`: компактный запрос для большого файла,
  все конфликтующие участки, строгая схема JSON, неполные/повторные ID,
  пустое решение, независимость от лимита diff коммита и сохранность окружения.
- `tests/utils/test_ai_client.py`: разрешение через настоящий HTTP-клиент
  с локальным сервером и проверкой выбранной модели/авторизации; полный запрос
  с большими конфликтами и пользовательским контекстом, принятие сервером
  либо отказ HTTP 413 без локального ограничения размера входного запроса.
- `tests/ui/test_conflict_workflow.py`: запись через GitCommand, точные CRLF,
  отказ при внешнем изменении HEAD/индекса/файла, полный merge/rebase и Undo/Redo.

Реальный math-portal проверяется только чтением: снимок редактора, сравнение
ручной сборки обеих сторон с ответом заглушки и хешей файла/HEAD/индекса.
Сеть внешнего провайдера и изменения рабочего репозитория для тестов не нужны.

### Регрессии аудита GitKraken

| Набор | Обязательные наблюдения |
| --- | --- |
| `tests/ui/test_wip_safety.py` | Отказ, Esc, закрытие и смена вкладки отменяют сброс. Один путь на двух сторонах учитывается один раз. Ветка из коммита не переключает HEAD. Сохраняются ширины графа |
| `tests/core/test_discard.py`, `tests/viewmodels/test_discard.py` | Группа восстанавливает рабочие байты и индекс, проверяет лимит и отказывает после внешнего изменения. Проверить откат при отказе записи |
| `tests/core/test_branch_deletion.py`, `tests/{viewmodels,ui}/test_safe_branch_deletion.py` | Текущая и занятая ветки защищены. Локальная ошибка останавливает цепочку. Смена вершины и запрет удаления на bare не теряют удалённую ветку |
| `tests/viewmodels/test_branch_commands.py`, `tests/viewmodels/test_safe_branch_deletion.py` | Undo сохраняет новые коммиты и повторно занятое имя. Проверить восстановление upstream, pushRemote и повторяющихся ключей, смену адреса при одинаковом SHA на двух серверах, ветки SHA-256 |
| `tests/core/test_status.py`, `tests/ui/test_wip_safety.py` | Смена списка не оставляет лишний выбранный путь. Снятие с индекса за время подтверждения, новый untracked или ignored по пути staged-удаления защищены. Отказ переключить репозиторий не теряет Undo |
| `tests/utils/test_async_worker.py`, `tests/utils/test_latest_worker.py` | При успехе и ошибке результат доставляется до завершения, обработчики и задачи освобождаются при живом пуле. Ранний проход DeferredDelete сохраняет sender(). Уничтожение источника сигналов при выходе безопасно |
| `tests/viewmodels/test_worktree_refresh.py`, `tests/ui/test_repo_sessions.py` | Повторные опросы неизменившегося репозитория не удерживают задачи. Скрытие вкладки и сворачивание окна замедляют опрос. При показе проверяются внешние правки, длинный интервал и ручная остановка сохраняются |
| `tests/ui/test_main_window.py`, `tests/ui/test_context_menu_lifetime.py` | Повторные уведомления используют один тип таймера. После закрытия меню графа и дерева освобождаются временные действия и подменю, постоянные действия остаются доступны |
| `tests/{viewmodels,ui}/test_remote_targets.py` | Отдельный адрес Push, разные имена веток, mirror, FETCH_HEAD, смена upstream, отсутствие цели, подписи действий |
| `tests/ui/test_commit_search.py`, `tests/viewmodels/test_graph_viewmodel.py` | Старый коммит виден и выбран, счётчик и переходы работают. Запоздалый результат не заменяет свежий. Большой список строк передаётся подписчикам без преобразования в QVariantList |
| `tests/core/test_revision_diff.py`, `tests/viewmodels/test_revision_compare_viewmodel.py`, `tests/ui/test_revision_compare_dialog.py` | Состояния из разных веток, SHA-1 и SHA-256, swap, фильтр по пути без буквы статуса, rename, binary, закрытие окна, смена пары и сохранность HEAD, индекса и рабочих файлов |
| `tests/core/test_revision_diff.py`, `tests/{viewmodels,ui}/test_revision_compare_*.py` | Пустое дерево, разные родители merge, смена вершины до обновления, отсутствие и неоднозначность базы, разрыв цепочки, добавление и удаление в одной серии. При совпадении SHA сравнение с родителем сохраняет исходного родителя |
| `tests/core/test_history_query.py`, `tests/ui/test_commit_search.py` | Автор, локальные даты, путь, несколько ссылок и пресеты. Проверить пустую страницу в середине, смену вершины между страницами, ошибку и отмену |
| `tests/viewmodels/test_history_search.py` | Первые 5000 коммитов без совпадений, продолжение до корня при начальной выдаче 500. Во время чтения работают таймеры Qt |
| `tests/{core,viewmodels,ui}/test_branch_publication.py` | Один новый ref в bare SHA-1 и SHA-256, настроенные теги не отправляются. Занятое имя при том же и другом SHA, смена репозитория и адреса, отказ сервера, ошибка назначения upstream, сохранение истории Undo |
| `tests/ui/test_history_actions.py` | Палитра и горячие клавиши, потерявшие актуальность действия, публикация → поиск по пресету → сравнение с новой веткой |
| `tests/ui/test_toolbar_icons.py` | Семь команд по центру окна при переносе и возврате поиска. Подписи под иконками, счётчики Pull/Push при смене темы и цели, переключение Publish → Push, индикатор операции |
| `tests/ui/test_toolbar_motion.py` | Плавное наведение в обеих темах, быстрый клик и пробел, отмена за границей кнопки. Проверить неизменность размеров, сброс при блокировке и мгновенный отклик при отключённых анимациях Qt |
| `tests/ui/test_diff_toolbar.py` | Иконки, подсказки, фокус и состояния Edit. Перенос групп при сужении панели и возврат после редактирования. Плавное наведение и нажатие, стабильное положение стрелок при переходе от 9 к 10 |
| `tests/ui/test_diff_selection.py`, `tests/ui/test_partial_staging_workflow.py` | Строки и блоки в Unified и Split, одна команда, UI при задержке, выбор до подтверждения и точные байты после Undo. См. [F06](#выбор-строк-и-блоков-f06) |
| `tests/{core,viewmodels,ui}/test_amend_commit.py` | Состав индекса и SHA до и после подтверждения, предупреждение о публикации, защита чужого staging и отмена. См. [F07](#исправление-последнего-коммита-f07) |

## 4. Производительность
- Статус нескольких worktree: `tests/core/test_status.py` проверяет совместимость
  с pygit2 для частичного staging, переименований, конфликтов, ignored/untracked;
  неизменность байтов индекса, отдельный индекс linked worktree, необычные имена,
  обработку ошибок и timeout. Windows-регрессия: игнорируемый junction
  `node_modules/` не создаёт ложный WIP, целевые файлы остаются нетронутыми.
- `tests/viewmodels/test_status_performance.py`: полный фоновый refresh читает
  каждую рабочую папку ровно один раз; граф использует переданный снимок даже
  при пустом статусе. Оценка размера merge не создаёт текстовые патчи.
- `python -m tools.profile_worktree_status <repo> [<worktree>] --repeat 3`:
  read-only сравнение полного опроса pygit2/CLI и задержек контрольного Python-потока.
  Реальные цифры и ограничения: [PERFORMANCE_WORKTREES.md](PERFORMANCE_WORKTREES.md).
- Дифф файла: `tests/core/test_file_diff.py` проверяет, что создаётся только
  патч выбранной delta (включая оба пути rename), ошибки ленивого чтения
  оборачиваются в GitError, бинарный untracked не декодируется целиком,
  staged-дифф первого коммита читает индекс.
- `tests/viewmodels/test_file_diff_async.py`: Qt-таймер продолжает работать
  во время задержанного чтения; WIP/staged/Full document выполняются вне GUI;
  старые результаты/ошибки отбрасываются, очередь кликов ограничена,
  отмена выбора/смена репозитория/закрытие не ждут поток.
- `tests/ui/test_diff_loading.py`: задержка индикатора, закрытие во время
  загрузки, ошибка Full document и ручной повтор, ограничения длинных строк
  и сохранение номеров последующих строк. UI-тесты WIP ожидают фонового результата.

- Тест R9 на 5000 коммитах отдельно измеряет время до готовности данных SSH-вкладки и время построения графа. Плавность прокрутки проверяется отдельно на экране.
- Мониторинг потребления памяти при открытии крупного репозитория.

## 5. Системные тесты
- Совместная работа с внешним Git в Windows: упакованный временный репозиторий,
  чтение истории клиентом → простой Qt → внешний commit/repack/fsck. Старые
  pack-файлы должны удаляться, история клиента — оставаться доступной; rename
  pack-каталога и всей папки репозитория должен проходить без закрытия клиента.
  Проверяются sync/async загрузка, смена репозитория, закрытие окна, удерживаемая
  ссылка на raw repo и traceback ошибки staged-чтения. Отдельно: терминал не
  запускается до первой команды, команда действительно выполняется, скрытие
  сохраняет запущенную сессию, закрытие останавливает её и освобождает каталог.
  Файлы: `tests/core/test_repository_handles.py`,
  `tests/viewmodels/test_repository_handles.py`, `tests/ui/test_terminal_widget.py`.
- Запуск приложения в разных ОС (Windows, macOS, Linux) через CI-матрицу, проверка, что основные сценарии работают (открытие, commit, push).

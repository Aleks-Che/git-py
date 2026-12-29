# Ветки, синхронизация, stash и подмодули

[План тестирования](../TEST_PLAN.md) · [Правила Undo и Redo](../../specs/undo-redo.md) · [SSH](remote-repositories.md)

## Локальные и удалённые ветки

### Переключение ветки и коммита

Для обычного checkout повторите [сценарии проверки рабочей папки](worktrees.md#безопасный-checkout-ветки-и-коммита).
Проверьте возврат в detached HEAD и отказ при занятой ветке, смене ветки
на том же SHA, изменении целевой вершины или скрытых правках индекса
с флагами `assume-unchanged` и `skip-worktree`. Отдельно проверяйте
[подтверждаемый сброс к удалённой ветке](../../architecture/decisions/0001-reset-to-remote.md).

### Совместное удаление веток

В [проверках с двумя bare-репозиториями](../../../tests/viewmodels/test_safe_branch_deletion.py)
удалить локальную ветку и её upstream синхронно и через фоновое обновление.
Проверить отказ при смене сессии, неизменность ветки на другом сервере
и восстановление локального SHA и настроек через Undo при отказе сервера.

### Виды локальных веток и избранное

- В `tests/ui/test_safe_branch_deletion.py` назначить upstream `refs/remotes/mirror/topic`,
  затем сменить его на `refs/heads/mirror/topic`. До обновления меню соответствует
  старому снимку. После обновления в нём нет пункта совместного удаления веток.
- В `tests/ui/test_left_panel.py` переключить HEAD извне перед запуском rebase.
  Проверить, что повторный checkout уже активной ветки не выполняется.
- `tests/ui/test_branch_folders.py` проверяет вложенные и одноимённые папки,
  восстановление выбора, отрисовку полных путей и перенос веток в обоих режимах.
- `tests/ui/test_branch_view_mode.py` проверяет применение настройки при запуске
  и в нескольких открытых вкладках.
- `tests/ui/test_reference_controls.py` проверяет создание и отмену ветки,
  сворачивание групп, обработку звёзд и остановку анимаций при скрытии.
- `tests/viewmodels/test_branch_favorites.py` проверяет сохранение избранного
  по рабочим каталогам, отсутствие изменений в Git и обработку ошибок записи.

### Drag-and-drop и submenu в LeftPanel (`tests/ui/test_left_panel.py`)

- **`_BRANCH_KIND_MIME` payload:** `panel.mimeData([remote_row])` кладёт plain-text имя ветки + UTF-8 encoded `_KIND_REMOTE_BRANCH` в кастомном MIME формате `application/x-git-py-branch-kind`. Используется drop-handler'ом для различения source kind.
- Флаг `ItemIsDragEnabled` разрешает перенос удалённых веток. Папки и заголовки групп перетаскивать нельзя.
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

### Reset-to-remote и no-ff merge (`tests/viewmodels/test_main_viewmodel_remotes.py`, `tests/ui/test_left_panel.py`)

- **`reset_local_branch_to_remote` happy path (create case):** нет локальной ветки → пушится branch на origin → вызов → fetch + create + checkout, HEAD оказывается на новом коммите.
- Если локальная ветка опережает удалённую, после подтверждения сброса `FetchAndCheckoutCommand(force=True)` через `CommandProcessor` переносит её на актуальную вершину remote. Проверить HEAD, отсутствие дополнительного merge-коммита и восстановление ссылок при Undo. Отброшенные незакоммиченные правки при этом не восстанавливаются.
- **`reset_local_branch_to_remote` error paths:** без репо / без remote-branch в имени (`"not-a-remote-name"`) / во время `_is_busy` → `error_occurred.emit(str)` без модификации репо.
- **Double-click на remote без локальной ветки:** пушится `feature` на origin → `panel.itemDoubleClicked.emit(origin_feature_node, 0)` → `fetch_and_checkout_remote_branch` вызывается, `reset_local_branch_to_remote` НЕ вызывается.
- **Double-click на remote с локальной веткой + диалог Yes:** `QMessageBox.question` mock возвращает `Yes` → `reset_local_branch_to_remote` вызывается с правильным именем, fetch+checkout НЕ вызываются напрямую.
- **Double-click на remote с локальной веткой + диалог No:** mock возвращает `No` (default button) → ничего не вызывается (ни fetch, ни reset).

## Stash All и выбор Pull после аудита GitKraken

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
5. Сверить [снимки обеих тем](../../../../!researches/gitkraken/analysis/after/sync/index.html).
   Регрессии находятся в `core/test_reviewed_stash.py`, `ui/test_wip_safety.py`,
   `core/test_pull_strategies.py`, `viewmodels/test_pull_review.py`,
   `ui/test_pull_dialog.py` и `ui/test_pull_workflow.py` внутри `tests/`.

## Восстановление файлов и записей stash

В `tests/viewmodels/test_stash_commands.py` и `tests/viewmodels/test_main_viewmodel_stash.py`
проверяются следующие сценарии.

1. Выполнить Apply и Pop для нескольких путей. Подготовить новую версию
   одного файла, затем ещё раз изменить его. Undo отклоняется. Сверить индекс,
   рабочие байты, остальные файлы группы, список stash и оба стека.
2. По отдельности изменить индекс, режим, наличие файла, ветку при том же HEAD
   и исходную запись stash. Проверить отказ и сохранность изменений. При
   конфликте применения проверить, что запись осталась и индекс содержит
   конфликтующие версии.
3. Прервать Undo Pop при записи второго файла. Сверить состояние после отказа,
   повторить Undo и проверить единственную восстановленную запись. Вставить
   новый stash и выполнить Redo. Новая запись должна сохраниться.
4. Создать две записи. Выполнить Drop `stash@{1}`, Undo и Redo. Повторить с
   дополнительной записью, исчезнувшим и дублированным OID. При сбое
   `git stash store` убедиться, что шаг остался доступен для Undo.
5. Применить один файл и группу. Сверить индекс и рабочие файлы до и после
   Undo и Redo. Повторить с неизвестным и изменённым файлом в середине
   списка. Первый путь должен сохраниться без изменений.

## Частичный сбой stash (2026-09-19)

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

## Подмодули Git (F13)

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
   Сверить с [галереей F13](../../../../!researches/gitkraken/analysis/after/submodules/index.html).

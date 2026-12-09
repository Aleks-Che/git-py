# План развития по результатам изучения открытых Git-клиентов

Дата исследования: **2026-11-22**. Статус: **F01 завершён 2026-11-26;
F02–F15 — предложенный план**.

Исследована рабочая копия git-py на базе
`2e06d411b51fd7b06eebd8af71df6f22662aac98`, включая незакоммиченный
[SSH-план R0–R9](REMOTE_REPOSITORIES_PLAN.md). Изучены исходники семи клиентов,
перечисленных ниже, соответствующие Core/ViewModel/UI git-py и связанные тесты.
Это статическое сравнение кода: приложения-образцы не собирались и не запускались,
производительность и удобство их интерфейсов экспериментально не оценивались.

Главный результат: **15 полезных направлений**, из них часть — расширения уже
работающих возможностей. Наибольшую практическую отдачу ожидаю от истории файла
и blame, сравнения ревизий, расширенного поиска, staging выделенных блоков,
сравнения изображений и управления worktrees. Это оценка приоритетов для git-py,
а не рейтинг качества исходных клиентов.

## 1. Что уже есть и не требует повторной реализации

| Возможность | Подтверждение в нашем коде | Где действительно остаётся пробел |
| --- | --- | --- |
| Построчный stage/unstage с Undo | [operations.py](../src/core/operations.py): `stage_diff_line`, `unstage_diff_line`; [commands.py](../src/viewmodels/commands.py): `StageDiffLineCommand`, `UnstageDiffLineCommand` | Нет операции над выделением/целым hunk; новые файлы и unborn HEAD запрещены в текущем построчном пути |
| Squash, drop и reword | [operations.py](../src/core/operations.py): `squash_commits`, `drop_commit`, `edit_commit_message`; меню [graph_panel.py](../src/ui/widgets/graph_panel.py) | Нет единого редактора последовательности rebase; изменение сообщения не заменяет amend со staged-содержимым |
| Обычный rebase, Continue/Abort, конфликты | [main_viewmodel.py](../src/viewmodels/main_viewmodel.py): `rebase_branch`, `continue_operation`; CLI `rebase upstream` в Core | Нет reorder/fixup/edit-плана и полноценного восстановления такого плана после перезапуска |
| Соседние worktrees в графе, переход к занятой ветке | [worktree_status.py](../src/core/worktree_status.py): `read_other_worktree_changes`, `read_branch_worktrees`, `find_branch_worktree` | Нет создания, удаления, lock/unlock и управления всеми рабочими папками |
| Просмотр изображений, Fit/100%/zoom | [image_view_widget.py](../src/ui/widgets/image_view_widget.py): `ImageViewWidget`, один canvas | Нет пары версий и режимов side-by-side/swipe/overlay |
| Поиск SHA, сообщения, имени автора | [graph_viewmodel.py](../src/viewmodels/graph_viewmodel.py): `search_commits` | Нет дат, пути, области веток и поиска по изменениям; текущий метод синхронно обходит историю |
| Diff выбранного коммита | [repository.py](../src/core/repository.py): `get_commit_changes`, `get_commit_file_diff_text`, сравнение с первым родителем | Нет сравнения произвольных A/B и выбора родителя merge при просмотре diff |
| Changes only / Full document, цвет строк, номера, minimap | [diff_view_widget.py](../src/ui/widgets/diff_view_widget.py) | Нет двухколоночного обычного diff и режима игнорирования пробелов; два режима контекста не являются unified/split |
| Редактирование файлов и разрешение текстовых конфликтов | [file_edit.py](../src/core/file_edit.py), [conflict_resolution.py](../src/core/conflict_resolution.py), соответствующие VM/виджеты | Rename/gitlink/symlink-конфликты пока передаются внешнему инструменту |
| AI-сообщения и AI-разрешение конфликтов | [ai_client.py](../src/utils/ai_client.py), [ai_conflicts.py](../src/utils/ai_conflicts.py) | Повторная AI-интеграция в этот план не включается |
| Тёмная тема, настройки автора/SSH/AI, сохранение панелей и вкладок | [config.py](../src/utils/config.py), [theme.py](../src/utils/theme.py), [settings_dialog.py](../src/ui/dialogs/settings_dialog.py) | Светлая тема, выбор темы и переносимые настройки остаются незавершённой частью этапа 9 |
| Undo/Redo и история действий | [commands.py](../src/viewmodels/commands.py): `CommandProcessor` | История приложения в памяти не является Git reflog и не позволяет исследовать внешние операции после перезапуска |

Отсутствие заявленных ниже сценариев проверялось по публичным методам Core/VM,
виджетам, пунктам меню, конфигурации и поиску по `src/` и `tests/`, а не только
по старым описаниям проекта. Уже имеющиеся реализации и регрессии сохраняются.

## 2. Исследованные снимки и полезные примеры

| Проект | SHA снимка | Корневая лицензия | Что оказалось полезным |
| --- | --- | --- | --- |
| [git-cola](https://github.com/git-cola/git-cola/tree/1513de210c3da495329a32b13b204fc36ef72b02) | `1513de210c3d` | GPL-2.0 | Выделение строк/hunk, построение частичного патча, экспорт/применение патчей |
| [Gittyup](https://github.com/Murmele/Gittyup/tree/06f13db73dc78a6b72670a5b7966d4272e2da5a7) | `06f13db73dc7` | MIT | Расширенный поиск, Qt-интерфейс blame, доступ к blame через libgit2 |
| [SourceGit](https://github.com/sourcegit-org/sourcegit/tree/2735a8ad80c2443bc736b7e6e501f1052b61d940) | `2735a8ad80c2` | MIT | История файла, сравнение ревизий, worktrees, редактор rebase, настройки, submodules |
| [Git Extensions](https://github.com/gitextensions/gitextensions/tree/bd69886b7207fac950bca08e2e12bac0ccd55dbf) | `bd69886b7207` | GPL-3.0 | Просмотр reflog и создание ветки на найденном коммите; сценарии графа |
| [Gitnuro](https://github.com/JetpackDuba/Gitnuro/tree/4e48dc5a3f3ed6375a8ad04fd26cf9c327f6122a) | `4e48dc5a3f3e` | GPL-3.0 | Unified/split diff и отдельные сценарии stage строки/hunk |
| [GitHub Desktop](https://github.com/desktop/desktop/tree/2970f9ae1ff0fec6d94aff25b7d47165651670c4) | `2970f9ae1ff0` | MIT | Image diff, amend и отображение исполнения commit hooks |
| [TortoiseGit](https://github.com/TortoiseGit/TortoiseGit/tree/09f3b1a44a30d9bf239309ad701eb81c3503b30f) | `09f3b1a44a30` | GPL-2.0 | Пошаговый bisect, отдельное представление конфликта submodule |

Локальные копии лежат в `_references/<имя>/`; полные метаданные —
`_references/manifest.json`. Ссылки на код в этом документе закреплены на SHA,
чтобы план оставался проверяемым без локальных клонов. У отдельных файлов
и зависимостей лицензии могут отличаться от корневой. План описывает поведение
для собственной реализации; перенос исходников требует учёта лицензии
конкретного файла и сохранения происхождения. Массового копирования здесь нет.

## 3. Приоритеты и размер

**P1** — частые пользовательские сценарии и завершение уже начатого этапа 9.
**P2** — полезные расширенные сценарии с более сложным состоянием.
Размер — относительная сложность полного вертикального среза с тестами:
**S** — локальная доработка; **M** — один новый сценарий Core/VM/UI;
**L** — несколько сценариев и сложные граничные случаи;
**XL** — длительная операция с возобновлением или интеграция нескольких репозиториев.
Это не календарная оценка и не обещание числа PR.

| ID | Возможность | Статус в git-py | Приоритет / размер | Зависимости |
| --- | --- | --- | --- | --- |
| F01 | История файла и blame | Реализовано 2026-11-26 | P1 / L | Фоновое чтение и снимки ревизий |
| F02 | Сравнение ревизий/веток, выбор родителя merge | Частично: только commit → parent 1 | P1 / M | Снимки ревизий |
| F03 | Поиск и фильтры истории | Частично: SHA/message/author | P1 / M | Общие модели запросов F01 |
| F04 | Split diff, пробелы, подсветка внутри строки | Частично: unified и подсветка строк | P1 / L | Модель пары версий F02; совместимость F06 |
| F05 | Image diff «до/после» | Частично: одиночный preview | P1 / M | Пара версий F02 |
| F06 | Stage/unstage/discard выделения и hunk | Частично: одна строка | P1 / L | Проверяемый снимок diff; F04 не блокирует MVP |
| F07 | Amend HEAD со staged-содержимым | Нет; reword меняет только сообщение | P1 / M | Снимок HEAD/index и корректный Undo |
| F08 | Менеджер worktrees | Частично: просмотр и переход | P1 / L | Координация общего репозитория; интеграция с R3 |
| F09 | Reflog и восстановление через новую ветку | Нет | P2 / M | Существующий CreateBranchCommand |
| F10 | План интерактивного rebase | Частично: отдельные операции истории | P2 / XL | F07, F09, сохраняемое состояние операции |
| F11 | Экспорт/импорт патчей | Нет пользовательского сценария | P2 / L | F02/F06; для серии коммитов — состояние операции F10 |
| F12 | Пошаговый bisect | Нет | P2 / L | Состояние операции F10, координация worktrees |
| F13 | Submodules | Нет менеджера и gitlink-сценария | P2 / XL | F02, модель связанных репозиториев F08/R3 |
| F14 | Завершение темизации и переносимых настроек | Уже запланировано этапом 9 | P1 / L | Существующий config/theme; независимо от Git-фич |
| F15 | Commit hooks с прогрессом и ошибками | Нет в пути создания коммита через pygit2 | P2 / L | F07, фоновый CLI-процесс; координация с R4 |

## 4. План по возможностям

### F01. История файла и blame

**Сценарий.** Из списка файлов или diff открыть «История файла», увидеть изменения
после переименования, выбрать версию, перейти от строки blame к её коммиту.
Реализовано 2026-11-26: `File History / Blame` в меню файла и `History / Blame`
в toolbar diff; окно `FileHistoryDialog` с историей, Changes, File at revision
и Blame. Подробные контракты и лимиты — в PROJECT_GUIDE.

**Примеры:** [история файла в SourceGit][sg-history],
[blame в Gittyup][gy-blame]. У SourceGit используется `log --follow`;
у Gittyup — hunks libgit2 и отображение принадлежности строк.

**Реализация:** `core/file_history.py`, `core/blame.py`; модели `FileRevision`
с путём на каждой ревизии и `BlameHunk`; `FileHistoryViewModel`,
`FileHistoryDialog`/`BlameWidget`. История читается постранично в фоне;
первая версия следует одному пути от выбранного commit, а не всем веткам сразу.
Blame MVP относится к зафиксированной версии; attribution незакоммиченных строк
добавляется отдельно. Читать структурированный вывод CLI или данные pygit2,
не копировать regex-разбор человекочитаемого вывода из образцов.

**Готовность:** add → rename → edit → delete; одинаковые имена в разных каталогах;
root, merge, бинарный файл, Unicode/пробелы; старый ответ не открывает файл другой
вкладки; переход в граф подгружает отсутствующий коммит. Проверки в новых
`tests/core/test_file_history.py`, `tests/viewmodels/test_file_history_viewmodel.py`
и `tests/ui/test_file_history.py` (включая blame).

### F02. Сравнение произвольных ревизий

**Сценарий.** Выбрать два коммита/ветки и получить список отличий; для merge
выбрать parent 1/2/…; для обзора ветки сравнить её с общим предком целевой ветки.
**Пример:** [CompareRevisions в SourceGit][sg-compare].

**Реализация:** `core/revision_diff.py`, `RevisionCompareViewModel`,
`RevisionComparePanel`; модель `RevisionPair` с разрешёнными SHA, подписями
и отдельными old/new путями. Разделить сравнение деревьев A → B и
merge-base(A, B) → B; не смешивать их в одном неявном режиме. При нескольких
merge-base или отсутствии общего предка показывать явный результат/ограничение.
Читать сначала deltas, патч — только для выбранного файла через существующий
подход `core/file_diff.py`. Сравнение не делает checkout и не меняет индекс.

**Готовность:** rename, delete/add, binary, root/empty tree, merge с несколькими
родителями, сдвиг ветки во время чтения; сохранность HEAD/index/worktree.
Новые `test_revision_diff.py`, `test_revision_compare.py`; регрессии
`tests/core/test_file_diff.py` и загрузки commit detail.

### F03. Расширенный поиск и фильтры

**Сценарий.** Найти коммиты автора за период, изменения конкретной папки,
коммиты только текущей ветки; сохранить часто используемый фильтр.
**Примеры:** [AdvancedSearchWidget в Gittyup][gy-search],
[асинхронный поиск SourceGit][sg-search].

**Реализация:** типизированный `HistoryQuery` (текст, автор/email, даты, путь,
refs), `core/history_query.py`, расширение `GraphViewModel`/существующего `SearchBar`.
Первый PR — фоновые ограниченные запросы, отмена/отбрасывание старых результатов
и ошибки через `error_occurred`; следующий — фильтры и пресеты в config.
Поиск должен охватывать историю за текущим лимитом графа, с явным «загрузить ещё».
Фильтр не должен рисовать ложную прямую связь между несоседними коммитами:
контекстные родители или явно обозначенные пропуски. Поиск по добавленным/
удалённым строкам (`-S`/`-G`) — последующее расширение, не обязательная индексация
всего содержимого, как в Gittyup.

**Готовность:** комбинации полей, отмена, query A → B, смена вкладки, пустой
результат против ошибки, коммит старше видимых 500, отзывчивость Qt на 5000+
коммитах. Новые `test_history_query.py`, `test_history_search.py`.

### F04. Улучшенный обычный текстовый diff

**Сценарий.** Переключать unified/split, видеть заменённые символы и временно
игнорировать пробелы при ревью. Это дополнение к Changes only / Full document.
**Примеры:** [split/unified в Gitnuro][gn-diff],
[текстовый diff SourceGit][sg-text-diff].

**Реализация:** чистая модель выравнивания в `core/diff_alignment.py`,
`SplitDiffWidget`; состояние режима — в VM/config. Сначала readonly split
на F02, затем WIP/staged и действия над строками. Использовать опыт существующего
редактора конфликтов, не переносить его Git-состояние в обычный diff.
Ограничить вычисление посимвольных различий для длинных строк; синтаксическая
подсветка — следующий небольшой слой, а не новая зависимость в Core.
При скрытых whitespace-изменениях действия stage/discard выключены до возврата
к точному diff; визуальные номера строк не становятся идентификаторами патча.

**Готовность:** синхронная прокрутка, неравное число строк, пустой файл,
CRLF/EOF, длинные строки, переключение без потери выбора, одинаковый результат
действий в unified/split. `test_diff_alignment.py`, `test_split_diff.py`
и существующие `test_diff_view_widget.py`, `test_diff_loading.py`.

### F05. Сравнение изображений

**Сценарий.** Видеть старую и новую версии рядом, двигать разделитель,
регулировать прозрачность наложения.
**Пример:** [ModifiedImageDiff в GitHub Desktop][gh-image] с TwoUp, Swipe,
OnionSkin и DifferenceBlend. Для MVP достаточно первых трёх режимов.

**Реализация:** снимок пары байтов через F02/`read_file_content`, декодирование
через существующий `utils/image_preview.py`, `ImageDiffWidget` и состояние VM.
Для staged сравнивать HEAD → index, для unstaged — index → worktree,
для коммита — выбранный parent → commit. Это явная семантика новой пары,
а не изменение существующего текстового WIP-фильтра. Добавление/удаление
представлять отсутствующей стороной; учитывать оба пути rename.

**Готовность:** разные размеры, alpha, SVG, недоступная версия, повреждённые
данные, лимит декодирования, согласованный zoom/pan и отбрасывание старой пары.
`test_image_diff.py` в трёх слоях и существующий `test_image_preview.py`.

### F06. Действия над выделением и hunk

**Сценарий.** Выделить несколько строк или блок и одним действием stage/unstage;
отдельно — отменить только эти незакоммиченные изменения.
**Примеры:** [Patch.extract_subset/extract_hunk в git-cola][gc-patch],
[действия DiffEditor][gc-diff], [StageHunkUseCase в Gitnuro][gn-hunk].

**Реализация:** `core/partial_patch.py`, неизменяемый снимок исходного diff
(репозиторий, HEAD, index blob/mode, версия рабочего файла, диапазон),
`StageSelectionCommand`, `UnstageSelectionCommand`, `DiscardSelectionCommand`.
Один пользовательский выбор — одна команда и атомарная публикация индекса,
а не цикл вызовов существующего stage одной строки. Сохранять посторонний staging.
Undo сравнивает ожидаемую версию затронутого файла/индексной записи и не затирает
внешние изменения. MVP — tracked text; затем new/unborn. Rename, binary и
gitlink оставлять явно неподдерживаемыми до отдельного покрытия.

**Готовность:** несколько hunks, частичная замена add/delete, повторяющиеся
строки, CRLF и отсутствие завершающего LF, внешняя правка до применения/Undo,
ошибка записи без половинного staging. Discard сохраняет снимок байтов с лимитом
из config. `test_partial_patch.py`, `test_selection_commands.py`,
`test_diff_selection.py`; существующие тесты построчного staging обязательны.

### F07. Amend последнего коммита

**Сценарий.** Добавить забытый staged-файл в HEAD или поправить последний коммит
с сохранением автора. Сейчас `edit_commit_message` оставляет дерево неизменным.
**Пример:** [createCommit с amend в GitHub Desktop][gh-commit].

**Реализация:** `amend_commit` в Core, `AmendCommitCommand`, режим в
`CommitPanelViewModel`/`CommitPanel`. Перед применением показывать целевой SHA
и staged-состав. Сохранять parents и автора, отдельно задавать committer;
работать только с текущим индексом. **Не переносить** из GitHub Desktop
автоматический `unstageAll` и повторное staging: это нарушит контракт git-py.
Опубликованный коммит помечать как переписываемую историю; автоматический push
не выполнять. Для MVP отклонять unborn HEAD и незавершённую Git-операцию.

**Готовность:** staged/unstaged версии одного файла, message-only amend,
merge HEAD с сохранением родителей, внешнее перемещение HEAD, Undo/Redo с точными
старым/новым SHA и без потери рабочего файла. `test_amend_commit.py` в трёх слоях.

### F08. Менеджер worktrees

**Сценарий.** Создать рабочую папку для ветки, увидеть все папки, открыть её
вкладку, lock/unlock, удалить чистую ненужную папку.
**Пример:** [Worktree в SourceGit][sg-worktree].

**Реализация:** расширить read-модель из `worktree_status.py` всеми, а не только
изменёнными папками; `core/worktree_operations.py`, `WorktreeViewModel`,
`WorktreeDialog`. Команды Add/Remove/Lock/Unlock проходят CommandProcessor.
Первая версия удаляет только чистую, незаблокированную и неиспользуемую папку;
сначала закрываются связанные вкладки/терминал и освобождаются handles.
Для add существующей ветки не применять принудительный `-B` по образцу SourceGit.
Prune — отдельная поздняя команда с предварительным списком метаданных.

**Undo:** add можно отменить только пока папка не изменена; remove чистой папки
может воссоздать checkout на том же SHA, но лишь если путь свободен; lock/unlock
восстанавливает прежнее состояние. Конфликт состояния оставляет команду в истории.
Общие refs/index разных worktrees требуют координации по common git dir,
особенно после появления отдельных mutation pool в R3.

**Готовность:** текущая/основная/dirty/locked/missing папка, detached HEAD,
ветка уже занята, Windows handles, rollback частичного add, две вкладки одной
общей репы. `test_worktree_management.py` и имеющиеся `test_other_worktrees.py`,
`test_branch_worktree_checkout.py`, `test_repository_handles.py`.

### F09. Reflog и восстановление потерянного tip

**Сценарий.** После внешнего reset/rebase или перезапуска найти прежний commit
и создать на нём новую ветку без перемещения текущей.
**Пример:** [FormReflog в Git Extensions][ge-reflog].

**Реализация:** `core/reflog.py`, `ReflogViewModel`, `ReflogPanel`:
ref, SHA, время и описание, постраничное чтение. Восстановление переиспользует
`CreateBranchCommand`; существующий Undo-стек не заменяется и не восстанавливается
по reflog. Перед действием повторно проверять наличие объекта. Отсутствие/истечение
reflog показывать честно; удалённые серверные журналы не доступны через обычный fetch.

**Готовность:** внешний reset, detached HEAD, reflog linked worktree, истёкший
объект, отмена создания ветки, перезапуск; исходные HEAD/index/worktree сохранены.
`test_reflog.py` и `test_reflog_recovery.py`.

### F10. Редактор интерактивного rebase

**Сценарий.** Подготовить последовательность pick/reword/drop/squash/fixup,
переставить коммиты, посмотреть план и выполнить его одной операцией.
**Примеры:** [модель и перемещение элементов SourceGit][sg-rebase-vm],
[запуск rebase -i][sg-rebase-command].

**Реализация по частям:** сначала `core/rebase_plan.py` с валидацией и
`InteractiveRebaseViewModel/Dialog`, затем `InteractiveRebaseCommand` и адаптер
sequence editor с подготовленным todo; никакой произвольной shell-строки.
MVP только для линейного диапазона текущей ветки, без root и merge-коммитов.
`edit`, split commit, autosquash и `--rebase-merges` — отдельные расширения.
Сначала явно разрешить рабочие правки/stash, не включать скрытый autostash.

**Состояние:** хранить исходную ветку/SHA, план, текущий шаг и итоговый SHA;
при конфликте использовать имеющийся редактор и Continue/Abort. При переоткрытии
восстанавливать состояние по Git и собственному проверяемому описанию операции,
а не только по данным диалога. Пока операция не завершена, обычный Undo заблокирован;
Abort возвращает исходное состояние. После успеха один Undo/Redo восстанавливает
точные снимки, включая ручные разрешения; устаревшая история отклоняется.

**Готовность:** перестановка, squash первого элемента, удаление всех элементов,
конфликт на нескольких шагах, перезапуск, внешний HEAD, Abort и единичный Undo.
`test_rebase_plan.py`, `test_interactive_rebase.py`, совместный прогон текущих
rebase/drop/reword/squash и conflict workflow. Размер XL требует нескольких PR.

### F11. Патчи

**Сценарий.** Сохранить изменения/коммит в файл, просмотреть чужой патч,
применить его в index или worktree.
**Примеры:** [экспорт изменений SourceGit][sg-save-patch],
[format-patch][sg-format-patch], [ApplyPatches в git-cola][gc-diff].

**Реализация:** `core/patches.py`, `PatchViewModel/Dialog`. Сначала readonly
экспорт staged/unstaged/F02 и выбранного коммита. Затем preview/проверка
применимости, явное назначение index/worktree, `ApplyPatchCommand` с backup
затронутых записей/файлов. Отдельный этап — серия `format-patch`/`am` с авторством,
Continue/Abort и состоянием, подобным F10. Текст, обрезанный для UI, никогда
не используется для экспорта или применения.

**Готовность:** round-trip во временный repo, rename/mode/binary либо явный отказ
для неподдержанной версии MVP, Unicode, выход пути за рабочую папку, stale index,
отказ без частичного применения и Undo без потери новых файлов.
`test_patches.py`, `test_patch_commands.py`, `test_patch_dialog.py`.

### F12. Пошаговый bisect

**Сценарий.** Указать рабочий и сломанный коммиты, проверять предложенные ревизии,
нажимать Good/Bad/Skip и получить первый проблемный коммит.
**Пример:** [BisectCommand в TortoiseGit][tg-bisect].

**Реализация:** `core/bisect.py`, `BisectViewModel`, `BisectPanel`; команды
Start/Mark/Reset через общий исполнитель. Снимок состояния хранит исходный HEAD
и ветку, выбранные границы и журнал ответов; состояние перечитывается после
перезапуска. Начинать с чистой папки; dirty-сценарий направлять в отдельный
worktree F08. В первой версии без автоматического `bisect run`.
Обычный Undo не заменяет Good/Bad/Skip: шаги регистрируются как операции без
универсального отката, завершение/отмена возвращает исходную ревизию через Reset.

**Готовность:** найденная регрессия, неоднозначность из-за Skip, неверные границы,
внешний checkout, dirty-файл после проверки, перезапуск и корректный Reset.
`test_bisect.py` в трёх слоях; ожидаемые ответы создаются синтетической историей.

### F13. Submodules

**Сценарий.** Видеть путь, URL, gitlink SHA и состояние submodule, открыть его
отдельной вкладкой, init/update; понимать, какие коммиты изменились в gitlink.
**Примеры:** [Submodule в SourceGit][sg-submodule],
[отдельный конфликт gitlink в TortoiseGit][tg-submodule-conflict].

**Реализация:** `core/submodules.py`, `SubmoduleViewModel/Panel`. Первая поставка
только read/open и сравнение old/new gitlink через F02; вторая — init/update
на зафиксированный commit с фоновым прогрессом. Add/set-url/remove и разрешение
gitlink-конфликтов — следующие части. Обновление на remote tip не является
неявным поведением обычного update. Сохранять dirty nested worktree.

**Undo:** Init/Update MVP проходят GitCommand, но не обещают общий Undo скачанных
объектов и созданных каталогов (`is_noop` для стека по существующему соглашению).
Для будущего Add/Remove отдельно определить снимки `.gitmodules`, config,
gitlink/index и каталогов; до этого опасные действия не предоставляются.

**Готовность:** uninitialized, detached, nested, отсутствующий объект, dirty,
смена URL, staged gitlink, конфликт указателей. Локальные bare-репозитории
и точечный допуск file transport только в тестовых командах.
`test_submodules.py`; проверка независимости дочерней вкладки после R3.

### F14. Завершение этапа 9: темы и настройки

**Сценарий.** Выбирать светлую/тёмную тему, менять читаемость diff/графа,
горячие клавиши, переносить настройки интерфейса.
**Пример:** [Preferences и ThemeOverrides в SourceGit][sg-preferences].

**Реализация:** сначала реально читать `theme` в `main.py`, зарегистрировать
светлую палитру; затем заменить литералы в diff/graph/conflict на токены темы
и обновлять уже открытые виджеты. Следующие PR — редактор сочетаний с проверкой
коллизий, цвета веток, импорт/экспорт версионированного JSON с preview и Cancel.
Экспорт интерфейсных настроек не должен автоматически включать API-ключи,
SSH-пути или список частных репозиториев. Не подменять существующее атомарное
сохранение и слияние неизвестных ключей. Это завершение этапа 9, а не новый
конкурирующий механизм конфигурации.

**Готовность:** тема при старте и без перезапуска; обе темы в diff/conflict/graph;
старый/повреждённый config, неизвестные поля, отказ записи, Cancel импорта,
конфликт hotkeys. Расширить имеющиеся `test_theme.py`, `test_config.py`,
`test_settings_audit.py`; добавить `test_settings_transfer.py`.

### F15. Git hooks при commit/amend

**Сценарий.** Проектный pre-commit/commit-msg выполняется, показывает прогресс
и понятную причину отказа; коммит не появляется после проваленного pre-hook.
Сейчас `core.operations.commit_changes` вызывает `pygit2.create_commit` напрямую;
хуки этого пути не вызываются автоматически.
**Пример:** [createCommit и interceptHooks в GitHub Desktop][gh-commit].

**Реализация:** отдельный совместимый CLI-путь commit/amend в
`core/commit_execution.py` с аргументами списком, сообщением через stdin,
автором/committer из текущих настроек и существующим staged-индексом.
Хуки выполняет Git, приложение не эмулирует порядок вызовов вручную.
`CommitCommand`/`AmendCommitCommand` остаются внешними командами; UI получает
прогресс и структурированный результат. Учесть `core.hooksPath` и доверие
к запуску кода репозитория в продуктовой настройке. Не добавлять автоматический
`--no-verify`. В случае timeout/cancel сначала сверять HEAD и index: hook мог
изменить файлы, а post-hook — выполняться уже после создания коммита.

**Готовность:** успешный/проваленный/зависший hook, правка сообщения/index хуком,
коммит уже создан перед отменой, отсутствие консольного окна Windows,
частичный staging и сохранность остальных файлов; повторная попытка не создаёт
дубль. `test_commit_hooks.py` с локальными временными скриптами и таймаутами;
совместные регрессии F07 и существующего commit workflow.

## 5. Порядок реализации и совместимость с SSH-планом

| Поставка | Состав | Проверяемый результат |
| --- | --- | --- |
| A — исследование истории | F01 → F02 → F03; независимо первый PR F14 | Найти изменение файла, понять автора, сравнить ветки без checkout; выбор светлой/тёмной темы |
| B — подготовка коммита | F04, F05, F06, F07 | Удобно проверить diff, выделить одну задачу из смешанных правок и исправить последний коммит |
| C — несколько рабочих папок и восстановление | F08, F09 | Создать отдельную папку для задачи и найти потерянный tip после внешней операции |
| D — управляемые длительные операции | F10 → F11/F12 | Редактировать цепочку коммитов, обмениваться патчами и искать регрессию с возобновлением |
| E — командные репозитории | F13, F15; завершение F14 | Работать с submodules и проверками проекта, переносить настройки интерфейса |

Практический первый инкремент: **F01 — история одного файла с переходом к commit
diff**, затем blame и F02. Он приносит новую возможность без изменения Git-состояния
и создаёт модели, которые понадобятся фильтрам, сравнению и изображениям.

Общие технические условия вводить по мере потребности, отдельными небольшими PR:

- Для A: стабильный ключ запроса (репозиторий/сессия, SHA, путь, параметры),
  собственный RepositoryManager воркера и освобождение в `finally`;
  `LatestWorker` для отбрасывания устаревшего результата, ограниченные страницы.
- Для B: снимок исходного index/worktree и ожидаемых результатов, атомарное
  изменение только затронутых записей; единая команда для выделения.
- Для C: блокировки операций, затрагивающих общие refs/worktree metadata,
  по common git dir. Разные пулы на вкладках R3 не заменяют эту координацию.
- Для D: сохраняемая модель операции и распознавание её фазы. Git-состояние
  проверять заново при открытии; не обещать сохранение всего Undo-стека приложения.
  GitCommand/CommandProcessor остаётся обязательным маршрутом новых мутаций,
  даже когда действие не поддерживает обычный Undo.

**R0–R9 остаётся самостоятельным согласованным планом.** Для локальных readonly
F01–F05 не нужно ждать его завершения. Новые DTO и методы чтения после R2
потребуют эквивалентных реализаций remote backend; UI не должен сам читать `.git`
или локальный путь. После R3 все новые VM принадлежат RepoSession, а не окну.
Для F06/F07/F10/F11/F15 эквивалентность мутаций согласуется с R4–R6;
при отсутствии remote-реализации действие явно недоступно с объяснением.
Worktree и submodule remote-сессии находятся **на сервере**, не на локальном диске;
это отдельный критерий приёмки F08/F13, без автоматического открытия локального пути.

Если разработка R3 уже началась, изменение привязки новых панелей следует вносить
через него; параллельный альтернативный рефакторинг MainWindow не нужен.

## 6. Общая проверка каждой поставки

1. Core: временные репозитории, реальные индекс/refs/байты, rename/CRLF/Unicode,
   unborn/detached, внешние изменения между preview/execute/undo. Сеть — mocks
   или локальный bare; рабочий репозиторий пользователя не является тестовым.
2. VM: `error_occurred`, busy-guard, worker-owned handles, поздний ответ после
   смены файла/репозитория, Undo/Redo только после подтверждённого результата.
3. UI: действие из реального меню до результата и ошибки; сохранение черновиков,
   фокус, закрытие/переключение вкладки, обе темы после F14.
4. Производительность: для A/F04 — ограниченная выдача/память и живой Qt-таймер
   при задержанном чтении; для графа сохраняется цель 5000 коммитов < 1 с
   раскладки из TEST_PLAN. Это цель будущего измерения, не результат этого анализа.
5. Запускать связанные тесты и `python -m ruff check src/ tests/`; для общего
   рефакторинга сессий/команд — полный `python -m pytest` с
   `QT_QPA_PLATFORM=offscreen` и коротким уникальным basetemp на Windows.
   Новые пакеты добавлять в явный список setuptools в `pyproject.toml`.

Старые ARCHITECTURE/DEVELOPMENT_RULES содержат известные исторические расхождения
(например, обход CommandProcessor для reset). В новых фичах соблюдать актуальные
контракты из AGENTS, PROJECT_GUIDE и кода: Core без Qt, пассивные виджеты,
фоновые длительные чтения/мутации, доменные ошибки и проверяемый Undo.

## 7. Следующий резерв, вне первых поставок

| Направление | Почему полезно / источник | Почему отложено |
| --- | --- | --- |
| Git LFS: распознавание pointer, получение содержимого, tracking/locks | [GitHub Desktop LFS][gh-lfs], SourceGit LFS-команды; специализированного workflow в git-py нет | Нужен согласованный путь clean/smudge и hooks при всех способах staging/commit; одного наличия `git-lfs` недостаточно. Начать после F06/F15 с выявления pointer и явного Fetch |
| Проверка и создание подписанных коммитов/тегов | [QueryCommitSignInfo в SourceGit][sg-sign]; отдельного signed commit workflow в git-py нет | Проверку подписи можно выделить readonly PR; создание зависит от F15, GPG/SSH agent, таймаутов и различия «подпись есть»/«подпись доверенная» |
| Дополнительные режимы конфликтов | TortoiseGit submodule conflict; наши `load_conflict` явно отклоняют rename/symlink/gitlink | Сначала F13 для gitlink; rename/symlink требуют отдельных моделей и сохранности путей, это не косметика текстового редактора |
| Интеграции PR/issue и провайдеров хостинга | SourceGit предлагает ссылки и создание PR | Нужны отдельные продуктовые требования, аккаунты/API и выбранные хостинги; меньше отдача, чем устранение пробелов локального Git |

Полная замена графа, ещё один AI-клиент и повторная реализация stash/Undo
не входят в план. Из Git Extensions можно отдельно брать идеи регрессионных
топологий графа, когда появится конкретная ошибка; наличие другого алгоритма
само по себе не является причиной переписывать `graph_v2.py`.

## 8. Учёт выполнения

- [x] Сопоставить исходники семи клиентов с текущим кодом и существующими планами.
- [x] F01 — История файла и blame (2026-11-26).
- [ ] F02 — Сравнение ревизий и выбор родителя merge.
- [ ] F03 — Асинхронный поиск и фильтры истории.
- [ ] F04 — Split diff, whitespace и подсветка внутри строки.
- [ ] F05 — Сравнение изображений.
- [ ] F06 — Stage/unstage/discard выделения и hunk.
- [ ] F07 — Amend HEAD со staged-содержимым.
- [ ] F08 — Менеджер worktrees.
- [ ] F09 — Reflog и восстановление ветки.
- [ ] F10 — Интерактивный rebase с восстанавливаемым состоянием.
- [ ] F11 — Экспорт и применение патчей.
- [ ] F12 — Пошаговый bisect.
- [ ] F13 — Submodules.
- [ ] F14 — Завершение темизации и настроек этапа 9.
- [ ] F15 — Commit hooks.

Исследование 2026-11-22 было статическим. При реализации F01 2026-11-26
прошли 362 целевых проверки приложения и 41 проверка темы; Ruff — без замечаний.
Полный набор pytest не запускался. Состав проверки и ограничения зафиксированы
в IMPLEMENTATION_PLAN и TEST_PLAN. Для F02–F15 названия модулей/тестов остаются
предлагаемыми; реализация этих пунктов не начата.

[sg-history]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/QueryFileHistory.cs
[gy-blame]: https://github.com/Murmele/Gittyup/blob/06f13db73dc78a6b72670a5b7966d4272e2da5a7/src/git/Blame.cpp
[sg-compare]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/CompareRevisions.cs
[gy-search]: https://github.com/Murmele/Gittyup/blob/06f13db73dc78a6b72670a5b7966d4272e2da5a7/src/ui/AdvancedSearchWidget.cpp
[sg-search]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/ViewModels/SearchCommitContext.cs
[gn-diff]: https://github.com/JetpackDuba/Gitnuro/blob/4e48dc5a3f3ed6375a8ad04fd26cf9c327f6122a/app/src/main/kotlin/com/jetpackduba/gitnuro/ui/diff/DiffPane.kt
[sg-text-diff]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Views/TextDiffView.axaml.cs
[gh-image]: https://github.com/desktop/desktop/blob/2970f9ae1ff0fec6d94aff25b7d47165651670c4/app/src/ui/diff/image-diffs/modified-image-diff.tsx
[gc-patch]: https://github.com/git-cola/git-cola/blob/1513de210c3da495329a32b13b204fc36ef72b02/cola/diffparse.py
[gc-diff]: https://github.com/git-cola/git-cola/blob/1513de210c3da495329a32b13b204fc36ef72b02/cola/widgets/diff.py
[gn-hunk]: https://github.com/JetpackDuba/Gitnuro/blob/4e48dc5a3f3ed6375a8ad04fd26cf9c327f6122a/domain/src/main/kotlin/com/jetpackduba/gitnuro/domain/usecases/StageHunkUseCase.kt
[gh-commit]: https://github.com/desktop/desktop/blob/2970f9ae1ff0fec6d94aff25b7d47165651670c4/app/src/lib/git/commit.ts
[sg-worktree]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/Worktree.cs
[ge-reflog]: https://github.com/gitextensions/gitextensions/blob/bd69886b7207fac950bca08e2e12bac0ccd55dbf/src/app/GitUI/CommandsDialogs/FormReflog.cs
[sg-rebase-vm]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/ViewModels/InteractiveRebase.cs
[sg-rebase-command]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/InteractiveRebase.cs
[sg-save-patch]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/SaveChangesAsPatch.cs
[sg-format-patch]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/FormatPatch.cs
[tg-bisect]: https://github.com/TortoiseGit/TortoiseGit/blob/09f3b1a44a30d9bf239309ad701eb81c3503b30f/src/TortoiseProc/Commands/BisectCommand.cpp
[sg-submodule]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/Submodule.cs
[tg-submodule-conflict]: https://github.com/TortoiseGit/TortoiseGit/blob/09f3b1a44a30d9bf239309ad701eb81c3503b30f/src/TortoiseProc/SubmoduleResolveConflictDlg.cpp
[sg-preferences]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/ViewModels/Preferences.cs
[gh-lfs]: https://github.com/desktop/desktop/blob/2970f9ae1ff0fec6d94aff25b7d47165651670c4/app/src/lib/git/lfs.ts
[sg-sign]: https://github.com/sourcegit-org/sourcegit/blob/2735a8ad80c2443bc736b7e6e501f1052b61d940/src/Commands/QueryCommitSignInfo.cs

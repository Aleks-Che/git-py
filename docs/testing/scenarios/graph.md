# Граф коммитов и метки веток

[План тестирования](../TEST_PLAN.md) · [Спецификация графа](../../specs/graph.md) · [Worktree](worktrees.md) · [Замеры раскладки и памяти](../performance.md#c-время-и-память-графа)

При изменении раскладки проверьте ячейки в Core, данные ViewModel и пиксели виджета.
Для воспроизведения подходят синтетические истории из тестов. Исходные репозитории
и SHA ниже помогают опознать примеры. Для ручной сверки доступен
[вывод ячеек](../../../tools/dump_graph_cells.py). Передайте путь к тестовой
копии и префиксы SHA. Глубину в 6000 коммитов меняет `GIT_PY_DUMP_LIMIT`.

## Согласованность снимков и страниц

- [Внешнее переключение и порядок ответов](../../../tests/viewmodels/test_snapshot_consistency.py).
  На чистом дереве переключить ветку, оставив тот же OID. Один опрос обновляет
  граф и список веток. При полном чтении проверить по одному запросу HEAD,
  веток, тегов и stash. Задержать страницу с WIP до завершения Discard.
  Ни данные, ни ошибка старой страницы не должны изменить новый результат.
- [Общее число коммитов](../../../tests/core/test_history_count.py).
  На повторной странице проверить число прочитанных коммитов и вызовов
  `rev-list --count`. Сменить вершину, добавить отдельную вершину навигации,
  углубить shallow-историю с тем же HEAD. Сверить остаток в каждом случае.
- [Ширина столбцов](../../../tests/ui/test_graph_panel.py). Повторное движение
  разделителя не вызывает измерения текстов. После изменения данных или
  шрифта проверить пересчёт.

## TC-GRAPH-WIDTH-01

1. В [тесте широкой истории](../../../tests/core/test_graph_v2.py)
   `test_wide_fork_preserves_every_drawn_cell_without_padding_the_tail` создать
   цепочку из 4900 коммитов и 100 дочерних вершин. Сверить координаты, типы
   и цвета каждого участка с WIP и без WIP. Максимальная дорожка равна 99.
   Ниже развилки каждая строка имеет одну ячейку. Без WIP их всего 15 098.
2. В [тестах виджета](../../../tests/ui/test_graph_panel.py)
   `test_compact_graph_scroll_and_branch_hit` проверить горизонтальную прокрутку
   до крайней дорожки и двойной щелчок по её метке локально и на снимке SSH.
   Сверить имя ветки в сигнале. Открытие меню читает готовый снимок без Git.

## TC-GRAPH-COLOR-01

**Цвет ветки на старом tip (2026-09-20).** Новая ветка не перекрашивает историю исходной.

Автотест: `tests/viewmodels/test_branch_color_workflow.py::test_redesign_creation_preserves_dev_history_through_branch_workflow`.
Во временном репозитории создание ветки, checkout и commit проходят через
`CommandProcessor`. После каждого шага проверяется сигнал `graph_updated`.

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

При стандартной палитре на шаге 4 прежняя история должна оставаться
зелёной (`#1A5924` для `dev`). Появление `#B8945C` от `redesign` у старых
коммитов указывает на ошибку. Дополнительно проверьте цвета в Core и UI.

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

## TC-GRAPH-COLOR-02

**Общая история main под ответвлением dev (2026-09-21)**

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

Автотесты:

- `tests/core/test_branch_color_continuity.py::test_main_fork_keeps_blue_trunk_and_green_dev`:
  до/после merge, HEAD main/dev, соседние stash/WIP; проверка узлов и ячеек линий.
- `tests/core/test_branch_color_continuity.py::test_merge_preserves_named_first_parent_behind_unlabelled_commits`:
  цвет именованного родителя за промежуточным коммитом.
- `tests/ui/test_branch_color_continuity.py::test_merged_dev_leaves_main_trunk_blue_at_fork`:
  настоящий временный репозиторий, создание ветки/checkout/commit/merge через
  `CommandProcessor`, данные ViewModel и пиксели вертикали/ответвления.

В стандартной палитре индекс цвета точки ответвления равен 1 (`main`).
Проверьте все сочетания параметров вместе с [предыдущим сценарием](#tc-graph-color-01).

## TC-GRAPH-WIP-02

**WIP над уже слитой веткой (2026-09-21).** Пересечение не смещает WIP и не разрывает соседнюю ветку.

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
Для отдельного прогона [настройте окружение](../TEST_PLAN.md#запуск) и выполните команду.

```sh
python -m pytest -v tests/core/test_wip_graph_regression.py tests/viewmodels/test_wip_graph_regression.py tests/ui/test_wip_graph_regression.py
```

## Связность stash на графе (2026-09-19)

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

## Branch-чипы и popup (`tests/ui/test_graph_widget.py`)

1. Разместить три ветки на одном коммите. Сверить снимок и кэш
   `_branch_chip_rects`. Видны одна метка и `▼ +N`, в кэше учтены все
   ветки по паре `(row_sha, display)`. HEAD имеет приоритет, новая ветка
   после `create_branch` не вытесняет исходную. Проверить локальную
   заливку и контур ветки, существующей только на сервере.
2. Добавить `origin/main` при локальной `main` и `origin/HEAD`. Оба имени
   должны отсутствовать в списке меток и всплывающем окне. При единственной
   оставшейся ветке окно не открывается. Проверить прямой вызов и таймер
   наведения (`test_branch_popup_skipped_when_only_one_branch_visible`
   и `test_branch_popup_hover_timer_skipped_for_single_visible`).
3. Навести мышь на группу веток. После задержки 220 мс отображается список.
   При перемещении основного окна список сдвигается на ту же величину.
   Одиночный и двойной щелчок передают полное имя ветки через
   `checkout_branch_requested`. Проверить закрытие при выходе мыши
   за пределы списка и метки, в том числе по таймеру 160 мс.
4. Перетащить метку на другую ветку с MIME `application/x-git-py-branch-chip`.
   Проверить приём drop, сигнал `branch_dropped_on_branch`, выбор Merge
   с `no_ff=True` и Rebase. Повторить [между панелями](branches.md#межпанельный-drag-и-прокрутка-2026-09-30).
5. Открыть [контекстное меню метки](../../../src/ui/widgets/graph_actions.py)
   правой кнопкой. Сверить Checkout, View reflog и копирование полного имени.
   При наличии SHA доступны Create tag here и Copy commit sha. У локальной
   ветки дополнительно есть Merge, Rebase, Create branch here и при наличии SHA
   Add worktree. Merge и Rebase недоступны на текущей ветке и при detached HEAD.
6. Выбрать Create branch here. Поле ввода должно появиться над меткой.
   Enter отправляет `create_branch_here_requested(sha, name)`.
   Escape и потеря фокуса закрывают поле без создания ветки.

## Цвета bridge pipe и fork connector (`tests/ui/test_graph_widget.py`, `tests/core/test_graph_v2.py`)

Цвет горизонтального ответвления и цвет вертикали между строками проверяются раздельно.

**Цвет ответвления.** При одном ответвлении горизонтальная линия в ячейках
`TEE_RIGHT`, `HORIZONTAL`, `HORIZONTAL_PIPE` и `MERGE_LEFT` использует цвет
дочерней ветки, для stash это `stash_color_index`.

- `test_stash_fork_connector_uses_merging_branch_colour` (UI): строит репо с root + стэш, проверяет что у всех fork-cells в root row `c == stash_color_index`.
- `test_fork_connector_single_child_corridor_uses_child_colour` (core): прямой unit на `_build_fork_connector_cells(main_lane=0, main_color=1, merging_lanes=[(2, 2)])` — `TEE_RIGHT.color_index == 2` (merging), `pipe_color_index == 1` (main), `MERGE_LEFT.color_index == 2`.
- `test_fork_connector_multiple_merges_priority_relay` (core): `merging_lanes=[(2, 2), (4, 3)]` — `TEE_RIGHT` использует первый цвет. Вертикаль `TEE_UP` сохраняет его, горизонталь справа и `MERGE_LEFT` получают второй.
- `test_fork_connector_main_lane_uses_main_colour_when_no_merges` (core): без форков main-lane = PIPE в `main_color`.

**Пересечения.** При добавлении горизонтали в `fork_merging_cells`
проверьте сохранение направления вертикали.

- Визуальная регрессия для `gpt-researcher`, merge `6c75117`. В выводе `python -m tools.dump_graph_cells <repo> 6c75117` проверить `BRANCH_LEFT c=11` в колонке исходной ветки и продолжение линии вниз.
- Проверка Core (`test_fork_keeps_horizontal_connector_when_cross_cell_present` и `test_fork_merge_cross_keeps_both_colours`). Если `_build_row_cells` уже поставил `BRANCH_LEFT` / `BRANCH_RIGHT` / `MERGE_LEFT` / `MERGE_RIGHT` / `CROSS` в `cells[fci]`, горизонталь должна пропустить эту ячейку.

**Вертикаль между строками.** Проверьте, что цвет совпадает с цветом ячейки
предыдущей строки на той же дорожке.

- `test_lane_above_root_stays_in_root_branch_colour` (UI, pixel-level): репо root + стэш + WIP. Pixel-проба между bottom-of-stash и top-of-root показывает WIP-grey `(80, 80, 80)`, не main-blue. Внутри stash row lane 0 PIPE — WIP-grey (не main-blue).
- `test_topmost_commit_does_not_draw_line_stub_into_empty_space` (UI, pixel-level): выше topmost коммита нет пиксельных артефактов в его lane.
- `test_no_pipe_between_sibling_stash_and_unrelated_row_above` (UI, pixel-level): sibling-стэш не рисует вертикаль в несвязанную строку выше (включая несколько stash).
- `test_no_pipe_from_horizontal_into_stash_below` (UI, pixel-level): горизонтальный сегмент в строке над стэшем не утекает в стэш.
- `test_root_commit_does_not_draw_stub_below_itself` (UI, pixel-level): под корневым коммитом нет stub-а в пустое пространство.

## Приоритеты цветов при одновременных merge и fork (`tests/core/test_graph_v2.py`)

Синтетические топологии повторяют реальные репозитории (см. [правила выбора цветов](../../specs/graph.md)):
- `test_fork_connector_pipe_uses_fork_point_own_color`: вертикаль под форк-пойнтом с собственным именем ветки — в цвете самого коммита, а не дочерней ветки (kilocode `22149292`).
- `test_cross_bend_no_stale_half_cell_to_the_right`: полклетки справа от `CROSS(d=-1)` — в цвете следующего fork-сегмента, а не ветки слева (sql-skill `8ee78fc`).
- `test_merge_left_bend_no_foreign_half_cell_into_the_void`: слева от `MERGE_LEFT` не выживает чужая горизонталь родительского коннектора (sql-skill `460f62c`).
- `test_merge_colour_owns_horizontal_up_to_cross`: весь спан коммит→`CROSS` — в цвете merge (второго родителя); цвет ветки — только вертикаль вверх (kilocode `9c0e4f76`).
- `test_no_gap_between_cross_and_next_fork_bend`: между `CROSS` и следующим fork-изгибом нет дыры в колее (kilocode `9c0e4f76`, col 11).
- Ручная верификация: `python -m tools.dump_graph_cells <repo> <sha>...` на `sql-skill` (`8ee78fc7`, `460f62cd`) и `kilocode` (`22149292`, `9c0e4f76`).

## Аватары (`tests/core/test_avatar.py`)

- `test_circle_avatar_edge_cells_fully_visible`: центры всех заполненных ячеек identicon в круглом аватаре (size=19) имеют цвет fg — регрессия update1 (обрезка клипом).
- `test_circle_avatar_grid_fits_inside_clip`: pixel-snapped сетка целиком внутри круглого клипа.
- `test_circle_avatar_no_inner_border_by_default_for_graph`: без белого матового кольца при `inner_border=False`.
- `test_square_badge_keeps_full_bleed_grid_and_border`: квадратный бейдж правой панели не регрессировал.

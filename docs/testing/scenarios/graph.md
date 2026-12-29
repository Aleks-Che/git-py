# Граф коммитов и метки веток

[План тестирования](../TEST_PLAN.md) · [Спецификация графа](../../specs/graph.md) · [Worktree](worktrees.md) · [Производительность](../performance.md)

При изменении раскладки проверьте ячейки в Core, данные ViewModel и пиксели виджета.
Для воспроизведения подходят синтетические истории из тестов. Исходные репозитории
и SHA ниже помогают опознать примеры.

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
Все репозитории в интеграционных тестах временные; пользовательские worktree
не изменяются. Новые проверки входят в обычный `python -m pytest`.
Проверена чувствительность всех 14 сценариев: на прежнем `graph_v2`, подставленном
только в память отдельного процесса, все 14 падают; на исправленном коде проходят.

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest tests/core/test_wip_graph_regression.py tests/viewmodels/test_wip_graph_regression.py tests/ui/test_wip_graph_regression.py -v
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
  Запуск этих трёх интеграционных сценариев на прежнем алгоритме даёт падения
  по смещению колонки и прозрачным пикселям в разрыве.

## Branch-чипы и popup (`tests/ui/test_graph_widget.py`)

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

## Цвета bridge pipe и fork connector (`tests/ui/test_graph_widget.py`, `tests/core/test_graph_v2.py`)

Цвет горизонтального ответвления и цвет вертикали между строками проверяются раздельно.

**Fork connector — цвет merging lane.** Проверить, что при одном ответвлении ячейки `TEE_RIGHT` / `HORIZONTAL` / `HORIZONTAL_PIPE` / `MERGE_LEFT` на строке форк-точки используют `stash_color_index` (или color merging lane), а не `root_color_index`.
- `test_stash_fork_connector_uses_merging_branch_colour` (UI): строит репо с root + стэш, проверяет что у всех fork-cells в root row `c == stash_color_index`.
- `test_fork_connector_single_child_corridor_uses_child_colour` (core): прямой unit на `_build_fork_connector_cells(main_lane=0, main_color=1, merging_lanes=[(2, 2)])` — `TEE_RIGHT.color_index == 2` (merging), `pipe_color_index == 1` (main), `MERGE_LEFT.color_index == 2`.
- `test_fork_connector_multiple_merges_priority_relay` (core): `merging_lanes=[(2, 2), (4, 3)]` — `TEE_RIGHT` использует первый цвет. Вертикаль `TEE_UP` сохраняет его, горизонталь справа и `MERGE_LEFT` получают второй.
- `test_fork_connector_main_lane_uses_main_colour_when_no_merges` (core): без форков main-lane = PIPE в `main_color`.

**Fork-overlay priority.** При наложении `fork_merging_cells` на строку коммита уже существующие `BRANCH_*`, `MERGE_*` и `CROSS` не должны перезаписываться горизонталью fork-коннектора. Это сохраняет направление вертикали у merge/source-связи.
- Визуальная регрессия для `gpt-researcher`, merge `6c75117`. В выводе `python tools/dump_graph_cells.py <repo> 6c75117` проверить `BRANCH_LEFT c=11` в колонке исходной ветки и продолжение линии вниз.
- Проверка Core (`test_fork_keeps_horizontal_connector_when_cross_cell_present` и `test_fork_merge_cross_keeps_both_colours`). если `_build_row_cells` уже поставил `BRANCH_LEFT` / `BRANCH_RIGHT` / `MERGE_LEFT` / `MERGE_RIGHT` / `CROSS` в `cells[fci]`, overlay из `fork_merging_cells[fci]` обязан пропустить эту клетку.

**Bridge pipe — цвет предыдущей строки.** Проверить, что вертикаль между строками наследует цвет ячейки предыдущей строки на том же lane, а не текущей.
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
- Ручная верификация: `python tools/dump_graph_cells.py <repo> <sha>...` на `sql-skill` (`8ee78fc7`, `460f62cd`) и `kilocode` (`22149292`, `9c0e4f76`).

## Аватары (`tests/core/test_avatar.py`)

- `test_circle_avatar_edge_cells_fully_visible`: центры всех заполненных ячеек identicon в круглом аватаре (size=19) имеют цвет fg — регрессия update1 (обрезка клипом).
- `test_circle_avatar_grid_fits_inside_clip`: pixel-snapped сетка целиком внутри круглого клипа.
- `test_circle_avatar_no_inner_border_by_default_for_graph`: без белого матового кольца при `inner_border=False`.
- `test_square_badge_keeps_full_bleed_grid_and_border`: квадратный бейдж правой панели не регрессировал.

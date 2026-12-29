# Сквозные регрессии

[План тестирования](../TEST_PLAN.md) · [Undo и Redo](../TEST_PLAN.md#undo-и-redo) · [Фоновые операции](../../architecture/background-tasks.md) · [Граф](graph.md) · [Работа с изменениями](changes.md)

## Очередь и обновление сессии

Для проверки используйте временные репозитории и дождитесь завершения
фоновых задач сессии. Порядок сигналов и состояние Git проверяйте отдельно.

| Сценарий | Наблюдаемый результат | Проверка |
|---|---|---|
| Два запроса деталей, второй задержан | Stage разрешён, повторная запись блокируется, индикатор чтения жив до ответа. После закрытия вкладки поздний ответ игнорируется | [Детали](../../../tests/viewmodels/test_commit_detail_async.py) |
| Открытие, Fetch и auto-fetch с соседним worktree | По одному чтению статуса каждой копии вне GUI. Панели отражают один снимок | [Статус](../../../tests/viewmodels/test_status_performance.py) |
| Явный вызов `fetch_and_checkout_remote_branch(..., on_success=merge)` | Обработчик успеха видит новый HEAD и свободную сессию. После слияния сверить обоих родителей | [Продолжение после checkout](../../../tests/viewmodels/test_main_viewmodel_remotes.py) |
| Перетаскивание удалённой ветки или Merge из её меню | Второй родитель совпадает с полученной при Fetch вершиной даже после Redo. Одноимённая локальная ветка не создаётся и не перемещается | [Меню и перетаскивание](../../../tests/ui/test_left_panel.py), [родители и Redo](../../../tests/viewmodels/test_fetched_branch.py) |
| Ошибка снимка после записи, повторная доставка ответа, смена поколения или стека | Только один шаг успешной записи. Старый ответ не переносит команду другой сессии | [Исполнитель](../../../tests/viewmodels/test_command_execution.py) |
| Задержка страницы во время Discard, несколько запросов страницы при полном чтении | После Discard граф остаётся чистым. Пока читается полный снимок, запросы следующей страницы объединяются | [Порядок публикации](../../../tests/viewmodels/test_snapshot_consistency.py) |
| Клон из открытой вкладки | Исходные HEAD и Redo сохранены, новая вкладка независима | [Сессии](../../../tests/viewmodels/test_repo_session.py) |
| Выбор действия из меню | Читать upstream из модели ветки. Проверить реальные диалоги и запись текста в буфер только в UI | [Действия](../../../tests/ui/test_repository_actions.py) |

Отдельно проверьте [чтение diff](../performance.md#чтение-diff),
[Continue во время обновления](conflicts.md#встроенные-конфликты-и-внешний-merge-2026-09-30)
и [повторное открытие SSH-вкладки](remote-repositories.md#r8-обрыв-связи-и-восстановление-ssh-сессий).
Исторические [варианты из ревью](../../archive/plans/REVIEW_FIX_PLAN.md#распределение-15-проверок-ревью)
и [отчёт о проверках](../../archive/audits/REVIEW_FIX_RESULTS.md#что-изменилось-и-чем-проверять)
связывают исходные случаи с тестами.

## Регрессии аудита GitKraken

| Набор | Обязательные наблюдения |
| --- | --- |
| [`ui/test_wip_safety.py`](../../../tests/ui/test_wip_safety.py) | Отказ, Esc, закрытие и смена вкладки отменяют сброс. Один путь на двух сторонах учитывается один раз. Ветка из коммита не переключает HEAD. Сохраняются ширины графа |
| [`core/test_discard.py`](../../../tests/core/test_discard.py), [`viewmodels/test_discard.py`](../../../tests/viewmodels/test_discard.py) | Группа восстанавливает рабочие байты и индекс, проверяет лимит и отказывает после внешнего изменения. Проверить откат при отказе записи |
| [`core/test_branch_deletion.py`](../../../tests/core/test_branch_deletion.py), [`viewmodels/test_safe_branch_deletion.py`](../../../tests/viewmodels/test_safe_branch_deletion.py), [`ui/test_safe_branch_deletion.py`](../../../tests/ui/test_safe_branch_deletion.py) | Текущая и занятая ветки защищены. Локальная ошибка останавливает цепочку. Смена вершины и запрет удаления на bare не теряют удалённую ветку |
| [`viewmodels/test_branch_commands.py`](../../../tests/viewmodels/test_branch_commands.py), [`viewmodels/test_safe_branch_deletion.py`](../../../tests/viewmodels/test_safe_branch_deletion.py) | Undo сохраняет новые коммиты и повторно занятое имя. Проверить восстановление upstream, pushRemote и повторяющихся ключей, смену адреса при одинаковом SHA на двух серверах, ветки SHA-256 |
| [`core/test_status.py`](../../../tests/core/test_status.py), [`ui/test_wip_safety.py`](../../../tests/ui/test_wip_safety.py) | Смена списка не оставляет лишний выбранный путь. Снятие с индекса за время подтверждения, новый untracked или ignored по пути staged-удаления защищены. Отказ переключить репозиторий не теряет Undo |
| [`utils/test_async_worker.py`](../../../tests/utils/test_async_worker.py), [`utils/test_latest_worker.py`](../../../tests/utils/test_latest_worker.py) | При успехе и ошибке результат доставляется до завершения, обработчики и задачи освобождаются при живом пуле. Ранний проход DeferredDelete сохраняет sender(). Уничтожение источника сигналов при выходе безопасно |
| [`viewmodels/test_worktree_refresh.py`](../../../tests/viewmodels/test_worktree_refresh.py), [`ui/test_repo_sessions.py`](../../../tests/ui/test_repo_sessions.py) | Повторные опросы неизменившегося репозитория не удерживают задачи. Скрытие вкладки и сворачивание окна замедляют опрос. При показе проверяются внешние правки, длинный интервал и ручная остановка сохраняются |
| [`ui/test_main_window.py`](../../../tests/ui/test_main_window.py), [`ui/test_context_menu_lifetime.py`](../../../tests/ui/test_context_menu_lifetime.py) | Повторные уведомления используют один тип таймера. После закрытия меню графа и дерева освобождаются временные действия и подменю, постоянные действия остаются доступны |
| [`viewmodels/test_remote_targets.py`](../../../tests/viewmodels/test_remote_targets.py), [`ui/test_remote_targets.py`](../../../tests/ui/test_remote_targets.py) | Отдельный адрес Push, разные имена веток, mirror, FETCH_HEAD, смена upstream, отсутствие цели, подписи действий |
| [`ui/test_commit_search.py`](../../../tests/ui/test_commit_search.py), [`viewmodels/test_graph_viewmodel.py`](../../../tests/viewmodels/test_graph_viewmodel.py) | Старый коммит виден и выбран, счётчик и переходы работают. Запоздалый результат не заменяет свежий. Большой список строк передаётся подписчикам без преобразования в QVariantList |
| [`core/test_revision_diff.py`](../../../tests/core/test_revision_diff.py), [`viewmodels/test_revision_compare_viewmodel.py`](../../../tests/viewmodels/test_revision_compare_viewmodel.py), [`ui/test_revision_compare_dialog.py`](../../../tests/ui/test_revision_compare_dialog.py) | Состояния из разных веток, SHA-1 и SHA-256, swap, фильтр по пути без буквы статуса, rename, binary, закрытие окна, смена пары и сохранность HEAD, индекса и рабочих файлов. Пустое дерево, разные родители merge, смена вершины до обновления, отсутствие и неоднозначность базы, разрыв цепочки, добавление и удаление в одной серии. При совпадении SHA сравнение с родителем сохраняет исходного родителя |
| [`core/test_history_query.py`](../../../tests/core/test_history_query.py), [`ui/test_commit_search.py`](../../../tests/ui/test_commit_search.py) | Автор, локальные даты, путь, несколько ссылок и пресеты. Проверить пустую страницу в середине, смену вершины между страницами, ошибку и отмену |
| [`viewmodels/test_history_search.py`](../../../tests/viewmodels/test_history_search.py) | Первые 5000 коммитов без совпадений, продолжение до корня при начальной выдаче 500. Во время чтения работают таймеры Qt |
| [`core/test_branch_publication.py`](../../../tests/core/test_branch_publication.py), [`viewmodels/test_branch_publication.py`](../../../tests/viewmodels/test_branch_publication.py), [`ui/test_branch_publication.py`](../../../tests/ui/test_branch_publication.py) | Один новый ref в bare SHA-1 и SHA-256, настроенные теги не отправляются. Занятое имя при том же и другом SHA, смена репозитория и адреса, отказ сервера, ошибка назначения upstream, сохранение истории Undo |
| [`ui/test_history_actions.py`](../../../tests/ui/test_history_actions.py) | Палитра и горячие клавиши, потерявшие актуальность действия, публикация → поиск по пресету → сравнение с новой веткой |
| [`ui/test_toolbar_icons.py`](../../../tests/ui/test_toolbar_icons.py) | Семь команд по центру окна при переносе и возврате поиска. При ширине поля 398 → 266 → 398 и увеличенных отступах текст кнопок помещается, кнопки не перекрываются, для ввода остаётся место. Подписи под иконками, счётчики Pull/Push при смене темы и цели, переключение Publish → Push, индикатор операции |
| [`ui/test_toolbar_motion.py`](../../../tests/ui/test_toolbar_motion.py) | Плавное наведение в обеих темах, быстрый клик и пробел, отмена за границей кнопки. Проверить неизменность размеров, сброс при блокировке и мгновенный отклик при отключённых анимациях Qt |
| [`ui/test_diff_toolbar.py`](../../../tests/ui/test_diff_toolbar.py) | Иконки, подсказки, фокус и состояния Edit. Перенос групп при сужении панели и возврат после редактирования. Плавное наведение и нажатие, стабильное положение стрелок при переходе от 9 к 10 |
| [`ui/test_diff_selection.py`](../../../tests/ui/test_diff_selection.py), [`ui/test_partial_staging_workflow.py`](../../../tests/ui/test_partial_staging_workflow.py) | Строки и блоки в Unified и Split, одна команда, UI при задержке, выбор до подтверждения и точные байты после Undo. См. [F06](changes.md#выбор-строк-и-блоков-f06) |
| [`core/test_amend_commit.py`](../../../tests/core/test_amend_commit.py), [`viewmodels/test_amend_commit.py`](../../../tests/viewmodels/test_amend_commit.py), [`ui/test_amend_commit.py`](../../../tests/ui/test_amend_commit.py) | Состав индекса и SHA до и после подтверждения, предупреждение о публикации, защита чужого staging и отмена. См. [F07](changes.md#исправление-последнего-коммита-f07) |

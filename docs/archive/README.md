# Архив проекта

Здесь сохранены планы, расследования и результаты проверок на дату их
составления. Статусы, незакрытые флажки, пути в цитатах, номера строк и
инструкции старых сессий относятся к той версии. Для работы используйте
[действующие документы](../README.md) и [текущий план](../planning/IMPLEMENTATION_PLAN.md).

Часть отчётов ссылается на локальную галерею в соседнем каталоге
`!researches/gitkraken/`. Снимки хранятся отдельно от этого репозитория.

## Планы

- [Исправления по ревью `ccf7597`](plans/REVIEW_FIX_PLAN.md) · [перенос 15 проверок](plans/REVIEW_FIX_PLAN.md#распределение-15-проверок-ревью)
- [Исходный план и журнал этапов 0–10](plans/IMPLEMENTATION_PLAN.md)
- [Сопоставление семи клиентов и задачи F01–F15](plans/FEATURE_ROADMAP.md)
- [План R0–R9 для репозиториев по SSH](plans/REMOTE_REPOSITORIES_PLAN.md)
- [Переход к отрисовке графа по ячейкам](plans/GRAPH_MIGRATION_PLAN.md)
- [Поставки по итогам сравнения с GitKraken](plans/GITKRAKEN_IMPLEMENTATION_PLAN.md)

## Аудиты и ревью

- [Приёмка исправлений `a1077c8` от 29 декабря 2026 года](audits/REVIEW_A1077C8.md) · [12 пунктов и тесты](audits/REVIEW_A1077C8.md#что-исправлено-и-чем-проверять) · [замеры](audits/REVIEW_A1077C8.md#контрольные-замеры)
- [Приёмка исправлений `ccf7597` от 29 декабря 2026 года](audits/REVIEW_FIX_RESULTS.md) · [CI](audits/REVIEW_FIX_RESULTS.md#приёмка-e3) · [замеры](audits/REVIEW_FIX_RESULTS.md#замеры-b-и-c)
- [Ревью от 5 сентября 2026](audits/REVIEW_2026-09-05.md)
  и [повторная проверка с исправлениями](audits/REVIEW_2026-09-05_VERIFICATION.md)
- [Аудит настроек](audits/SETTINGS_AUDIT_2026-09-08.md)
- [Сравнение с GitKraken до исправлений](audits/GITKRAKEN_AUDIT.md)
- [Аудит локальных и SSH-вкладок](audits/REMOTE_SESSIONS_AUDIT.md)

## Технические исследования

- [Прежняя реализация графа и интерфейса](investigations/FEATURES.md),
  [цвет ветки у 31b22352](investigations/BUG_31b22352_branch_colors.md)
  и [разрыв кривой](investigations/BUGFIX_CURVE_GAP.md).
  Актуальные правила приведены в [спецификации графа](../specs/graph.md).
- [Замеры статуса нескольких рабочих папок](investigations/PERFORMANCE_WORKTREES.md).
  Для повторения см. [методику](../testing/performance.md).
- [Диагностика генерации сообщений коммита](investigations/AI_COMMIT_MESSAGES.md).

## Серии обновлений

Переход по номеру серии открывает её план. Итоги и проверки собраны
в отчётах. Журналы отражают ход работы и могут содержать устаревшие
команды продолжения сессии.

| План | Тема | Материалы |
|---|---|---|
| [update1](updates/update1/PLAN.md) | Целостность данных, архитектура и стабилизация | [По этапам](#этапы-update1) |
| [update2](updates/update2/PLAN.md) | Отрисовка графа и аватаров | [Отчёт](updates/update2/STATUS.md) |
| [update3](updates/update3/PLAN.md) | Граф, ветка коммита и загрузка истории | [Отчёт](updates/update3/STATUS.md) · [Журнал](updates/update3/state.md) |
| [update4](updates/update4/PLAN.md) | Документация и изоляция тестов | [Отчёт](updates/update4/STATUS-stage-1.md) · [Журнал](updates/update4/state.md) |
| [update5](updates/update5/PLAN.md) | Генерация SSH-ключа в настройках | [Отчёт](updates/update5/STATUS-stage-1.md) · [Журнал](updates/update5/state.md) |
| [update6](updates/update6/PLAN.md) | Создание каталога ключей | [Отчёт](updates/update6/STATUS-stage-1.md) · [Журнал](updates/update6/state.md) |
| [update7](updates/update7/PLAN.md) | Конфликт с файлом `.ssh` | [Отчёт](updates/update7/STATUS-stage-1.md) · [Журнал](updates/update7/state.md) |
| [update8](updates/update8/PLAN.md) | Выбор пути при конфликте | [Отчёт](updates/update8/STATUS-stage-1.md) · [Журнал](updates/update8/state.md) |
| [update9](updates/update9/PLAN.md) | Просмотр и копирование публичного ключа | [Отчёт](updates/update9/STATUS-stage-1.md) · [Журнал](updates/update9/state.md) |
| [update10](updates/update10/PLAN.md) | Клонирование по SSH через Git CLI | [Отчёт](updates/update10/STATUS-stage-1.md) · [Журнал](updates/update10/state.md) |
| [update11](updates/update11/PLAN.md) | Выбор ключа и имени каталога при клонировании | [Отчёт](updates/update11/STATUS-stage-1.md) · [Журнал](updates/update11/state.md) |
| [update12](updates/update12/PLAN.md) | Имя репозитория в пути клонирования | [Отчёт](updates/update12/STATUS-stage-1.md) · [Журнал](updates/update12/state.md) |

### Этапы update1

[Исходное ревью](updates/update1/REVIEW.md) · [Первый раунд проверки](updates/update1/VERIFICATION.md) · [Раунды 2 и 3](updates/update1/VERIFICATION_ROUNDS_2_3.md)

Обозначения R1–R4 в этой серии относятся к стабилизации клиента.
Для проверок SSH см. [сценарии R0–R9](../testing/scenarios/remote-repositories.md).

| Тема | Отчёты по этапам |
|---|---|
| Сохранность данных | [R1.1](updates/update1/STATUS-R1.1.md) ([дополнение](updates/update1/STATUS-r1.1-fixup.md)) · [R1.2](updates/update1/STATUS-R1.2.md) · [R1.3](updates/update1/STATUS-R1.3.md) · [R1.4](updates/update1/STATUS-R1.4.md) · [R1.5](updates/update1/STATUS-R1.5.md) · [R1.6](updates/update1/STATUS-R1.6.md) · [R1.7](updates/update1/STATUS-R1.7.md) |
| Стабильность, потоки и история | [R2.1](updates/update1/STATUS-R2.1.md) · [R2.2](updates/update1/STATUS-R2.2.md) · [R2.3](updates/update1/STATUS-R2.3.md) · [R2.4](updates/update1/STATUS-R2.4.md) · [R2.5](updates/update1/STATUS-R2.5.md) · [R2.6](updates/update1/STATUS-R2.6.md) |
| Производительность и интерфейс | [R3.1](updates/update1/STATUS-r3.1.md) · [R3.2](updates/update1/STATUS-R3.2.md) · [R3.3](updates/update1/STATUS-R3.3.md) · [R3.4](updates/update1/STATUS-R3.4.md) |
| Документация | [R4](updates/update1/STATUS-R4.md) |

## Кандидаты на удаление

Журналы `state.md` из update3–update12 частично дублируют отчёты и содержат
временные инструкции для уже завершённых сессий. Файлы сохранены. Перед
удалением стоит сверить с отчётами уникальные наблюдения и сведения о проверках.

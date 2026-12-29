# Архив проекта

Здесь сохранены планы, расследования и результаты проверок на дату их
составления. Статусы, незакрытые флажки, пути в цитатах, номера строк и
инструкции старых сессий относятся к той версии. Для работы используйте
[действующие документы](../README.md) и [текущий план](../planning/IMPLEMENTATION_PLAN.md).

Часть отчётов ссылается на локальную галерею в соседнем каталоге
`!researches/gitkraken/`. Снимки хранятся отдельно от этого репозитория.

## Планы

- [Исходный план и журнал этапов 0–10](plans/IMPLEMENTATION_PLAN.md)
- [Сопоставление семи клиентов и задачи F01–F15](plans/FEATURE_ROADMAP.md)
- [План R0–R9 для репозиториев по SSH](plans/REMOTE_REPOSITORIES_PLAN.md)
- [Переход к отрисовке графа по ячейкам](plans/GRAPH_MIGRATION_PLAN.md)
- [Поставки по итогам сравнения с GitKraken](plans/GITKRAKEN_IMPLEMENTATION_PLAN.md)

## Аудиты и ревью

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

В каталогах каждой серии сохранены план и сопутствующие отчёты.
Для update1 сначала прочитайте [исходное ревью](updates/update1/REVIEW.md),
затем [первый раунд](updates/update1/VERIFICATION.md) и
[раунды 2 и 3](updates/update1/VERIFICATION_ROUNDS_2_3.md).
Последний документ прежде находился в корне проекта.

| Серия | Тема |
|---|---|
| [update1](updates/update1/PLAN.md) | Целостность данных, архитектура и стабилизация |
| [update2](updates/update2/PLAN.md) | Отрисовка графа и аватаров |
| [update3](updates/update3/PLAN.md) | Граф, ветка коммита и загрузка истории |
| [update4](updates/update4/PLAN.md) | Документация и изоляция тестов |
| [update5](updates/update5/PLAN.md) | Генерация SSH-ключа в настройках |
| [update6](updates/update6/PLAN.md) | Создание каталога ключей |
| [update7](updates/update7/PLAN.md) | Конфликт с файлом `.ssh` |
| [update8](updates/update8/PLAN.md) | Выбор пути при конфликте |
| [update9](updates/update9/PLAN.md) | Просмотр и копирование публичного ключа |
| [update10](updates/update10/PLAN.md) | Клонирование по SSH через Git CLI |
| [update11](updates/update11/PLAN.md) | Выбор ключа и имени каталога при клонировании |
| [update12](updates/update12/PLAN.md) | Имя репозитория в пути клонирования |

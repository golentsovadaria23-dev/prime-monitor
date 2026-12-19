# Интерфейсы этапов

Каркас (`cli.py`, `pipeline.py`, `settings.py`, `log.py`, `storage.py`,
`types.py`) вызывает этапы по именам функций. Чтобы подключить свой этап,
достаточно создать модуль и функцию с подписью из таблицы ниже: `pipeline.py`
найдёт её сам. Пока модуля нет, работает заглушка, и `prime report` проходит
целиком.

Все структуры данных описаны в `src/prime/types.py`. Поля в них меняем
только по договорённости, потому что от них зависят все этапы.

## Даты и границы

* `report_date`: дата отчёта. Отчёт за 24.08 описывает сутки 23.08.
* Окно `day`: `[report_date - 1, report_date)`, окно `7d`: `[report_date - 7, report_date)`.
* Все границы полуоткрытые и в UTC. Данные на дату отчёта и позже не используются.
* Факторный анализ: текущая неделя `[report_date - 7, report_date)`,
  предыдущая `[report_date - 14, report_date - 7)`.

## Параметры

`config.toml` читает только `cli.py`. Этап получает свой раздел целиком
аргументом `params` (словарь): `[checks]` идёт в проверки, `[metrics]` в
метрики, `[alerts]` в правила и инциденты, `[report]` в отчёт. Новые ключи
владелец этапа добавляет в свой раздел `config.toml` сам. Внутри функций
конфиг и `.env` не открываются.

## Этапы

| Этап | Модуль и функция | Подпись | Возвращает |
|---|---|---|---|
| Ставка ЦБ | `prime.external.get_key_rate` | `(day, *, store)` | `KeyRate \| None` |
| Тип дня | `prime.external.get_day_type` | `(day, *, store)` | `"рабочий" \| "выходной" \| "праздник" \| None` |
| Проверки | `prime.checks.run_checks` | `(engine, report_date, *, schema, params)` | `list[CheckResult]` |
| Метрики | `prime.analytics.metrics.compute_metrics` | `(engine, report_date, *, schema, params)` | `list[MetricValue]` |
| Факторный анализ | `prime.analytics.factor.factor_analysis` | `(engine, report_date, *, schema, params)` | `FactorResult \| None` |
| Правила | `prime.alerts.rules.evaluate` | `(result, *, history, params)` | `list[Anomaly]` |
| Инциденты | `prime.alerts.incidents.update_incidents` | `(open_incidents, anomalies, report_date, *, params, day_trusted, checked)` | `IncidentUpdate` |
| Сводка | `prime.report.build_report` | `(result, *, params)` | `Report` |
| Telegram | `prime.notify.telegram.send_report` | `(report, *, token, chat_id)`, chat_id: строка или список | `None` |
| Хук алёрта | `prime.notify.hooks.on_alert` | `(incident, result, *, params)` | `None` |
| Хук сбоя данных | `prime.notify.hooks.on_data_failure` | `(checks, result, *, params)` | `None` |

Пояснения:

* `engine`: подключение к ПРАЙМ. Его создаёт `cli.py` через
  `prime.db.get_sources(dsn, clickhouse)`: это `PrimeDB` с PostgreSQL и, если
  в `.env` есть `CH_*`, ClickHouse. Атрибуты `Engine` проксируются в PostgreSQL.
  Запросы и агрегаты считаются в базе, в Python приходят готовые цифры.
* `store`: соединение с `data/prime.db`. Внешние API кэшируют ответы
  через `storage.get_external(store, source, day)` и `storage.put_external(...)`.
  Ставка запрашивается на `report_date`, тип дня на отчётный день `report_date - 1`.
  Если источник недоступен, функция возвращает `None`, а не падает: отчёт без
  контекста лучше, чем отсутствие отчёта.
* Проверки 1-3 возвращаются с `day_level=True`. Если хоть одна не прошла,
  `pipeline` не вызывает правила аномалий, а сводка должна показать
  предупреждение о данных. Для проверок 4-9 в `CheckResult.metrics`
  перечисляются метрики, которым нельзя доверять. Проверка 10 даёт только `warning`
  и называет в `details["blocked_dim"]` разрез, который `quality.py` заменяет на NULL.
* `CheckResult.status`: `fail`, `pass`, `warning` (странность, при которой
  данным верим; в Telegram уходит короткая заметка) или `skipped` (проверить нечем). Только `fail` проваливает проверку.
  Первая проверка кладёт в `details["bad_days"]` недостоверные дни за две недели.
* `quality.block_untrusted` после метрик и факторного анализа заменяет на NULL
  платёжные показатели, в окно которых попал недостоверный день, убирает их
  разрезы и каскад. Подписки и отмены при этом остаются.
* Метрики: итог без разреза имеет пустые `dims`, разрезы пишутся отдельными
  строками, например `MetricValue("cancels", "day", 120, {"channel": "без канала"})`.
* `history(name, before, days, window="day", dims=None)` в правилах: это
  `storage.metric_history`: значения метрики из прошлых отчётов строго до
  `before`, без недостоверных дней. Норма по дню недели берётся отсюда.
* `Anomaly.key`: устойчивый ключ события (`cancels_above_norm`). Пока
  инцидент с этим ключом открыт, новый не открывается и сообщение не уходит.
* `checked` в инцидентах: `result.rules_checked`, ключи правил, которые в этот
  день сравнили метрику с нормой (их записывает `evaluate`). Инцидент закрывается
  только по проверенному правилу. Если правило пропущено (метрика под вопросом
  после проверок 4-9, нет значения, мало истории, правило выключено), инцидент
  остаётся открытым.
* `result.rules_no_history`: метрики, правила по которым `evaluate` пропустил из-за
  короткой истории. Сводка выводит их строкой «Правила алёртов не проверены, мало истории».
* `day_trusted` в инцидентах: в недостоверный день правила не запускаются,
  поэтому открытые инциденты не закрываются, а остаются в `still_open`.
* Имена метрик, на которые опираются правила (окно `day`): `cancels` (итог
  и разрез `channel`), `failed_share`, `revenue`, `new_subs`.
* `on_alert` вызывается один раз на каждый новый инцидент после отправки сводки
  и записи дня (`save_day`), поэтому `incident.id` уже заполнен. Сбой хука пишется
  в журнал и день не роняет.
* `on_data_failure` вызывается там же, если не прошла проверка, которая в прошлом
  отчёте проходила: `checks` это список таких проверок. Серия дней с одной и той же
  проверкой даёт один вызов. WARNING хук не запускает.
* `params` обоих хуков: раздел `[investigator]` из `config.toml` плюс `out`,
  `config_path` и `log_dir`. Хуки запускают `python -m prime.investigator` отдельным
  процессом и не ждут его (docs/agent.md).

## Проверка подписей

Все этапы написаны. `tests/test_interfaces.py` сверяет
подписи настоящих функций этапов с заглушками из `pipeline.STAGES`.

## Порядок внутри дня

`run_day` вызывает этапы в таком порядке: ставка и тип дня, проверки,
метрики, факторный анализ, правила (только для достоверного дня),
инциденты, сводка, отправка, запись, хуки по новым сбоям данных и инцидентам. Запись результатов и отметка
«день обработан» идут одной транзакцией (`storage.save_day`). Если любой
этап упал, день не отмечается, в `runs` остаётся `failed` с текстом ошибки
без секретов, а `prime report --next` возьмёт этот день снова.

## Хранилище

| Таблица | Кто пишет | Ключ |
|---|---|---|
| `external` | внешние API через `put_external` | `(source, day)` |
| `metrics_daily` | `save_day`: метрики и факторный анализ (`factor_base`, `factor_current`, `factor_contribution`, `factor_value`) | `(report_date, name, window, dims)` |
| `check_results` | `save_day` | `(report_date, check_id)` |
| `incidents` | `save_day` по `IncidentUpdate` | `id`; открытый инцидент с ключом один |
| `runs` | `cli.py` | `id` |
| `processed_days` | `save_day` | `report_date` |
| `investigations` | `prime.investigator` | `(subject, report_date)` |

Дашборд читает только эти таблицы.

## Проверка

```bash
uv run pytest
uv run prime report --date 2026-08-24 --out stdout
```

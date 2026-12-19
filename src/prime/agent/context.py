"""Что агент знает с самого начала: база, определения, метрики, проверки.

Текст собирается при запуске из тех же файлов, по которым считает мониторинг:
описание таблиц из prime_schema.md (сверяется с колонками самой базы), метрики
из docs/metrics.md, проверки из checks.NAMES, правила из alerts.rules.RULES,
пороги из config.toml. Полные SQL и методики агент открывает сам
инструментом read_reference, чтобы не забивать контекст.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from prime.agent.tools import DOCS_DIR, PRIME_TABLES, SCHEMA_DOC, references
from prime.alerts.rules import RULES
from prime.checks import NAMES

log = logging.getLogger(__name__)

DEFINITIONS = """\
ОПРЕДЕЛЕНИЯ
- Клиент: любая строка prime.clients, подписки у него может не быть.
- Активная подписка на дату D: started_at < D и (ended_at пусто или ended_at >= D). Пробные входят.
- Платящая подписка: до этой даты была хотя бы одна успешная оплата. Пробная: is_trial и успешных оплат ещё не было. \
Флаг is_trial после оплаты не сбрасывается, сам по себе он не значит, что подписка не платит. \
В metrics_daily это разрез payer у active_subs, cancels, churn_7d.
- Подписчик: владелец (owner_client_id) активной подписки.
- Пользователи подписки: владелец плюс участники из subscription_members (владельца в этой таблице нет).
- Выручка: сумма payments.amount только при status = 'success'.
- Доля неуспешных: failed / (success + failed). refunded это возврат, не попытка списания.
- Новая подписка: по started_at. Отмена: по ended_at. Канал подписки: clients.acquisition_channel владельца, \
пустой канал называется «без канала».
- NULL в метрике значит «день недостоверен, цифру не публикуем», а не ноль.

ВРЕМЯ
- Всё в UTC. Периоды полуоткрытые: paid_at >= '2026-08-23' and paid_at < '2026-08-24' это сутки 23.08.
- Отчёт за дату D описывает сутки D-1 (окно day). Окно 7d: с D-7 по D-1 включительно. \
Метрики за 23.08 лежат в строках с report_date = '2026-08-24'.
- Если пользователь называет день («выручка 23.08»), он имеет в виду сутки данных, а не дату отчёта.

ЛОВУШКИ
- Соединение payments с subscription_members размножает платежи и теряет подписки без участников. Для выручки его не делай.
- tariff_id в prime.tariffs повторяется (история цен): соединяй ещё и по дате valid_from..valid_to \
или бери distinct tariff_id, tariff_name.
- Внешних ключей в базе нет, после соединения сверяй число строк.
- service_usage (8 млн строк), transactions (6 млн) и payments (3 млн) большие: всегда ограничивай период по дате."""

MONITOR = """\
БАЗА МОНИТОРИНГА (query_monitor, SQLite)
- metrics_daily(report_date, name, window 'day'|'7d', dims JSON, value): метрики. Итог без разреза: dims = '{}'. \
Разрез: json_extract(dims, '$.channel').
- check_results(report_date, check_id, name, passed, day_level, message, details JSON, metrics)
- incidents(id, key, metric, opened_on, closed_on, status 'open'|'closed', reason): opened_on это дата отчёта.
- investigations(id, subject, report_date, incident_id, status, started_at, finished_at, summary): прошлые расследования агента.
- runs(id, report_date, mode, started_at, finished_at, status, error): запуски мониторинга, время реальное.
- processed_days(report_date, processed_at, run_id, day_trusted): обработанные дни, 0 значит недостоверный.
- external(source, day, payload): ключевая ставка ЦБ и производственный календарь."""

PIPELINE = """\
КАК СОБИРАЮТСЯ МЕТРИКИ
Раз в день: ставка ЦБ и тип дня, 10 проверок данных, метрики, факторный анализ, правила алёртов, инциденты, \
сводка в Telegram, запись в базу мониторинга. Если не прошла проверка 1, 2 или 3, день недостоверен: \
правила не запускаются, платёжные метрики не публикуются (NULL).
Журнал показывает только работу мониторинга. Журнала загрузок самой базы ПРАЙМ нет, поэтому когда строки \
попали в базу, узнать нельзя: момент сбоя определяется по времени событий в таблицах."""

CHECK_RULES = {
    1: "есть хотя бы одна строка payments за сутки",
    2: "нет {empty_hours} обычно активных часов подряд без платежей; доля последних {tail_hours} часов "
       "не меньше {tail_min_ratio} от обычной",
    3: "число платежей в пределах {volume_tolerance} от медианы того же дня недели за {norm_weeks} недель",
    4: "amount > 0, известный status, отмена не раньше начала",
    5: "одна цена тарифа на дату (только предупреждение)",
    6: "повторных списаний за {duplicate_window_minutes} минут не больше {duplicate_max_share} успешных",
    7: "выручка совпадает с прямой суммой в PostgreSQL",
    8: "payment_id не повторяется",
    9: "у платежа есть подписка, у подписки есть клиент",
    10: "сессий service_usage за сутки не меньше {usage_min_ratio} от медианы того же дня недели "
        "(только предупреждение, отмены по использованию становятся NULL)",
}


def parse_schema(text: str) -> dict[str, list[tuple[str, str, str]]]:
    """Таблица -> [(колонка, тип, описание)] из описания курса."""
    out: dict[str, list[tuple[str, str, str]]] = {}
    for part in re.split(r"^### ", text, flags=re.MULTILINE)[1:]:
        name = re.match(r"`(\w+)`", part)
        if not name:
            continue
        cols = []
        for line in part.splitlines():
            m = re.match(r"\| (`[^|]+) \| `([^`]+)` \| (.+) \|$", line)
            if m:  # в одной строке может быть две колонки: `started_at`, `ended_at`
                cols += [(c, m[2], re.sub(r"[*`]", "", m[3]).strip()) for c in re.findall(r"`(\w+)`", m[1])]
        out[name[1]] = cols
    return out


def live_columns(engine: Any, schema: str) -> dict[str, list[str]]:
    """Колонки в самой базе. Пустой словарь, если база недоступна."""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "select table_name, column_name from information_schema.columns "
                "where table_schema = :schema order by table_name, ordinal_position"), {"schema": schema}).all()
    except Exception as exc:
        log.warning("Агент: не удалось сверить описание базы (%s)", type(exc).__name__)
        return {}
    out: dict[str, list[str]] = {}
    for table, column in rows:
        out.setdefault(table, []).append(column)
    return out


def drift(described: dict[str, list[tuple[str, str, str]]], live: dict[str, list[str]]) -> list[str]:
    """Чем база отличается от описания курса."""
    notes = []
    for table in PRIME_TABLES if live else ():
        if table not in live:
            notes.append(f"таблицы {table} в базе нет")
            continue
        known = {c for c, _, _ in described.get(table, [])}
        notes += [f"в {table} нет колонки {c}" for c in sorted(known - set(live[table]))]
        notes += [f"в {table} появилась колонка {c}" for c in live[table] if c not in known]
    return notes


def schema_text(engine: Any, schema: str) -> str:
    described = parse_schema(SCHEMA_DOC.read_text(encoding="utf-8"))
    lines = [f"ИСХОДНАЯ БАЗА ПРАЙМ (query_prime, PostgreSQL, схема {schema}, пиши {schema}.таблица)"]
    for table in PRIME_TABLES:
        cols = "; ".join(f"{c} {t}: {d}" for c, t, d in described.get(table, [])
                         if (table, c) != ("support_tickets", "text"))  # тексты клиентов агенту закрыты
        lines.append(f"- {table}: {cols}")
    notes = drift(described, live_columns(engine, schema)) if engine is not None else []
    if notes:
        log.warning("Агент: описание базы разошлось с базой: %s", "; ".join(notes))
        lines.append("ВНИМАНИЕ, база отличается от описания: " + "; ".join(notes))
    return "\n".join(lines)


def metrics_text() -> str:
    """Таблица метрик из docs/metrics.md: имя, окно, как считается, запрос."""
    path = DOCS_DIR / "metrics.md"
    if not path.is_file():
        return ""
    rows = re.search(r"^\| Имя \(`MetricValue.*?(?=\n\n)", path.read_text(encoding="utf-8"), re.S | re.M)
    if not rows:
        return ""
    lines = [re.sub(r"`", "", line).strip("| ") for line in rows[0].splitlines()[2:]]
    return ("МЕТРИКИ (metrics_daily.name | окно | как считается | запрос)\n" + "\n".join(f"- {x}" for x in lines)
            + "\nЕсть и агрегаты дашборда с другими разрезами, полный список: read_reference metrics.md")


def checks_text(params: dict[str, dict[str, Any]]) -> str:
    from prime import checks as checks_module

    values = {**checks_module.DEFAULTS, **params.get("checks", {})}
    alerts = params.get("alerts", {})
    by_rule = alerts.get("k_by_rule", {})
    lines = ["ПРОВЕРКИ ДАННЫХ (check_id: что проверяет; 1-3 решают, достоверен ли день)"]
    lines += [f"{i}. {name}: {CHECK_RULES[i].format(**values)}" for i, name in NAMES.items()]
    lines.append(f"ПРАВИЛА АЛЁРТОВ: сравнение с медианой того же дня недели за {alerts.get('weeks', 4)} недели ± k·MAD")
    lines += [f"- {r.key}: {r.metric} {'выше' if r.direction == 'up' else 'ниже'} нормы, "
              f"k = {by_rule.get(r.key, alerts.get('k', 3))}" for r in RULES]
    return "\n".join(lines)


def references_text() -> str:
    lines = ["СПРАВОЧНИКИ (read_reference)"]
    for name, path in references().items():
        if path.suffix == ".sql":
            comment = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.startswith("--"):
                    break
                comment.append(line.lstrip("- "))
            lines.append(f"- {name}: {' '.join(comment).split('. ')[0][:140]}")
        else:
            lines.append(f"- {name}")
    return "\n".join(lines)


def now_text(db_path: Path) -> str:
    """Какой день сейчас «сегодня» для мониторинга: учебная база заканчивается в прошлом."""
    last = None
    if Path(db_path).exists():
        try:
            conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                last = conn.execute("select max(report_date) from processed_days").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error:
            log.warning("Агент: не удалось прочитать %s", db_path)
    text = "СЕЙЧАС\nИстория в базе ПРАЙМ: с 2025-01-06 по 2026-08-30, данные учебные."
    if last:
        d = date.fromisoformat(last)
        text += (f" Последний обработанный отчёт: {d}. «Сегодня» для пользователя это {d}, "
                 f"«вчера» это {d - timedelta(days=1)}. Метрики в базе мониторинга есть только до этого отчёта, "
                 "более поздние дни и любые дни без строк в metrics_daily считай запросом к ПРАЙМ.")
    else:
        text += " Мониторинг ещё не обработал ни одного дня: считай запросами к ПРАЙМ."
    return text


def build_context(*, engine: Any, db_path: Path, schema: str = "prime",
                  params: dict[str, dict[str, Any]] | None = None) -> str:
    """Полный контекст для системного сообщения."""
    parts = [schema_text(engine, schema), DEFINITIONS, MONITOR, PIPELINE, metrics_text(),
             checks_text(params or {}), references_text(), now_text(db_path)]
    return "\n\n".join(p for p in parts if p)

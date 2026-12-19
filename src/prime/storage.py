"""Локальное хранилище data/prime.db (SQLite, WAL).

Сырые данные ПРАЙМ сюда не копируются: только наши результаты по дням.
Главное правило: результаты дня и отметка «день обработан» пишутся в одной
транзакции (save_day). Повторный запуск за ту же дату заменяет результаты
этого дня, а не дописывает дубли.

Даты хранятся строками ГГГГ-ММ-ДД, разрезы метрик (dims): JSON
с отсортированными ключами, чтобы одинаковый разрез давал одинаковую строку.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from prime.types import DayResult, Incident, MetricValue

SCHEMA = """
create table if not exists external (
    source      text not null,          -- 'cbr_key_rate', 'calendar', ...
    day         text not null,
    payload     text not null,          -- JSON ответа (или его нужной части)
    fetched_at  text not null,
    primary key (source, day)
);

create table if not exists metrics_daily (
    report_date text not null,
    name        text not null,
    window      text not null check (window in ('day', '7d')),
    dims        text not null default '{}',
    value       real,
    primary key (report_date, name, window, dims)
);

create table if not exists check_results (
    report_date text not null,
    check_id    integer not null,
    name        text not null,
    passed      integer not null,
    day_level   integer not null,
    message     text not null default '',
    details     text not null default '{}',
    metrics     text not null default '[]',
    primary key (report_date, check_id)
);

create table if not exists incidents (
    id          integer primary key,
    key         text not null,
    metric      text not null,
    opened_on   text not null,
    closed_on   text,
    status      text not null check (status in ('open', 'closed')),
    reason      text not null default ''
);
create unique index if not exists incidents_one_open
    on incidents (key) where status = 'open';

create table if not exists runs (
    id          integer primary key,
    report_date text,
    mode        text not null,          -- date | next | range
    started_at  text not null,
    finished_at text,
    status      text not null default 'running',  -- running | ok | failed | skipped
    error       text
);

create table if not exists processed_days (
    report_date  text primary key,
    processed_at text not null,
    run_id       integer references runs (id),
    day_trusted  integer not null
);

-- Расследования агента. subject: 'data' (сбой проверок данных) или
-- 'incident:<ключ>'. На один предмет и дату отчёта одна строка.
create table if not exists investigations (
    id          integer primary key,
    subject     text not null,
    report_date text not null,
    incident_id integer,
    status      text not null default 'running',  -- running | done | failed
    started_at  text not null,
    finished_at text,
    summary     text not null default '',
    facts       text not null default '',
    unique (subject, report_date)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dims(dims: dict[str, str] | None) -> str:
    return json.dumps(dims or {}, ensure_ascii=False, sort_keys=True)


def connect(path: Path | str = "data/prime.db") -> sqlite3.Connection:
    """Открыть базу (создать папку и таблицы при первом запуске)."""
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # транзакции открываем сами
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode = wal")
    conn.execute("pragma foreign_keys = on")
    conn.execute("pragma busy_timeout = 5000")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Всё внутри либо записывается целиком, либо не записывается совсем."""
    conn.execute("begin immediate")
    try:
        yield conn
    except BaseException:
        conn.execute("rollback")
        raise
    else:
        conn.execute("commit")


# ---------------------------------------------------------------- запуски


def start_run(conn: sqlite3.Connection, report_date: date | None, mode: str) -> int:
    cur = conn.execute(
        "insert into runs (report_date, mode, started_at) values (?, ?, ?)",
        (report_date.isoformat() if report_date else None, mode, _now()),
    )
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, error: str | None = None) -> None:
    conn.execute(
        "update runs set finished_at = ?, status = ?, error = ? where id = ?",
        (_now(), status, error, run_id),
    )


# ---------------------------------------------------------------- результаты дня


def save_day(conn: sqlite3.Connection, result: DayResult, run_id: int | None) -> None:
    """Записать результаты дня и отметку «обработан» одной транзакцией.

    Пересчёт дня: старые метрики и проверки за эту дату удаляются,
    инциденты, открытые в эту дату, удаляются, закрытые в эту дату
    открываются обратно, после чего записывается новое состояние.
    """
    d = result.report_date.isoformat()
    with transaction(conn):
        conn.execute("delete from metrics_daily where report_date = ?", (d,))
        conn.execute("delete from check_results where report_date = ?", (d,))
        conn.execute("delete from incidents where opened_on = ?", (d,))
        conn.execute(
            """update incidents set status = 'open', closed_on = null
               where closed_on = ? and key not in (select key from incidents where status = 'open')""",
            (d,),
        )

        conn.executemany(
            "insert into metrics_daily (report_date, name, window, dims, value) values (?, ?, ?, ?, ?)",
            [(d, m.name, m.window, _dims(m.dims), m.value) for m in _all_metrics(result)],
        )
        conn.executemany(
            """insert into check_results
               (report_date, check_id, name, passed, day_level, message, details, metrics)
               values (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    d, c.check_id, c.name, int(c.passed), int(c.day_level), c.message,
                    json.dumps(c.details, ensure_ascii=False, default=str),
                    json.dumps(list(c.metrics), ensure_ascii=False),
                )
                for c in result.checks
            ],
        )
        for inc in result.incidents.opened:
            # Дату могли пересчитать позже следующих. Если по этому ключу уже открыт
            # более поздний инцидент, новый заканчивается там, где начался поздний:
            # открытый инцидент с ключом может быть только один.
            later = conn.execute(
                "select min(opened_on) from incidents where key = ? and status = 'open'", (inc.key,)
            ).fetchone()[0]
            cur = conn.execute(
                """insert into incidents (key, metric, opened_on, closed_on, status, reason)
                   values (?, ?, ?, ?, ?, ?)""",
                (inc.key, inc.metric, inc.opened_on.isoformat(), later, "closed" if later else "open", inc.reason),
            )
            inc.id = int(cur.lastrowid)
        for inc in result.incidents.closed:
            conn.execute(
                "update incidents set status = 'closed', closed_on = ? where id = ?",
                ((inc.closed_on or result.report_date).isoformat(), inc.id),
            )
        conn.execute(
            """insert into processed_days (report_date, processed_at, run_id, day_trusted)
               values (?, ?, ?, ?)
               on conflict (report_date) do update set
                 processed_at = excluded.processed_at,
                 run_id = excluded.run_id,
                 day_trusted = excluded.day_trusted""",
            (d, _now(), run_id, int(result.day_trusted)),
        )


def _all_metrics(result: DayResult) -> list[MetricValue]:
    """Метрики дня плюс факторный анализ в виде строк metrics_daily."""
    rows = list(result.metrics)
    f = result.factor
    if f is not None:
        rows.append(MetricValue("factor_base", "7d", f.base))
        rows.append(MetricValue("factor_current", "7d", f.current))
        for step in f.steps:
            rows.append(MetricValue("factor_contribution", "7d", step.contribution, {"factor": step.factor}))
        for name, v in f.factors_base.items():
            rows.append(MetricValue("factor_value", "7d", v, {"factor": name, "week": "base"}))
        for name, v in f.factors_current.items():
            rows.append(MetricValue("factor_value", "7d", v, {"factor": name, "week": "current"}))
    return rows


# ---------------------------------------------------------------- чтение


def is_processed(conn: sqlite3.Connection, report_date: date) -> bool:
    row = conn.execute(
        "select 1 from processed_days where report_date = ?", (report_date.isoformat(),)
    ).fetchone()
    return row is not None


def next_unprocessed(conn: sqlite3.Connection, start: date, end: date) -> date | None:
    """Первая дата отчёта в [start, end], которой нет в processed_days.

    Идём по календарю, а не по тому, что есть в таблице, чтобы не пропустить дыру.
    """
    done = {r[0] for r in conn.execute(
        "select report_date from processed_days where report_date between ? and ?",
        (start.isoformat(), end.isoformat()),
    )}
    d = start
    while d <= end:
        if d.isoformat() not in done:
            return d
        d += timedelta(days=1)
    return None


def open_incidents(conn: sqlite3.Connection, before: date | None = None) -> list[Incident]:
    """Открытые инциденты: сейчас или, если задана before, на утро этой даты.

    Второе нужно при пересчёте дня: инцидент, который открылся в эту же дату,
    должен открыться заново, а более поздние не должны влиять на прошлое.
    """
    where, params = "status = 'open'", ()
    if before is not None:
        where, params = "opened_on < ? and (closed_on is null or closed_on >= ?)", (before.isoformat(),) * 2
    rows = conn.execute(
        f"select id, key, metric, opened_on, reason from incidents where {where} order by opened_on", params
    ).fetchall()
    return [
        Incident(key=r["key"], metric=r["metric"], opened_on=date.fromisoformat(r["opened_on"]),
                 reason=r["reason"], id=r["id"])
        for r in rows
    ]


def metric_history(
    conn: sqlite3.Connection,
    name: str,
    before: date,
    days: int,
    window: str = "day",
    dims: dict[str, str] | None = None,
) -> list[tuple[date, float | None]]:
    """Значения метрики за `days` дат отчёта строго до `before` (без будущего).

    Недостоверные дни пропускаются: норма считается только по проверенным."""
    since = before - timedelta(days=days)
    rows = conn.execute(
        """select report_date, value from metrics_daily
           where name = ? and window = ? and dims = ?
             and report_date >= ? and report_date < ?
             and report_date not in (select report_date from processed_days where day_trusted = 0)
           order by report_date""",
        (name, window, _dims(dims), since.isoformat(), before.isoformat()),
    ).fetchall()
    return [(date.fromisoformat(r[0]), r[1]) for r in rows]


def failed_checks(conn: sqlite3.Connection, report_date: date) -> dict[int, str]:
    """Проваленные проверки даты отчёта: номер -> сообщение."""
    rows = conn.execute(
        "select check_id, message from check_results where report_date = ? and passed = 0 order by check_id",
        (report_date.isoformat(),),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


# ---------------------------------------------------------------- расследования


def get_incident(conn: sqlite3.Connection, incident_id: int) -> Incident | None:
    r = conn.execute("select * from incidents where id = ?", (incident_id,)).fetchone()
    if r is None:
        return None
    return Incident(key=r["key"], metric=r["metric"], opened_on=date.fromisoformat(r["opened_on"]),
                    status=r["status"], reason=r["reason"], id=r["id"],
                    closed_on=date.fromisoformat(r["closed_on"]) if r["closed_on"] else None)


def start_investigation(
    conn: sqlite3.Connection, subject: str, report_date: date, incident_id: int | None = None,
    *, force: bool = False, stale_after: timedelta = timedelta(hours=2),
) -> int | None:
    """Занять расследование. None, если по этому предмету за эту дату оно уже есть.

    Пересчёт дня не должен присылать второй вывод. Упавшее или зависшее
    расследование можно начать заново; force начинает заново всегда.
    """
    d = report_date.isoformat()
    with transaction(conn):
        row = conn.execute(
            "select id, status, started_at from investigations where subject = ? and report_date = ?", (subject, d)
        ).fetchone()
        if row and not force:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["started_at"])
            if row["status"] == "done" or (row["status"] == "running" and age < stale_after):
                return None
        if row:
            conn.execute(
                """update investigations set status = 'running', started_at = ?, finished_at = null,
                   incident_id = ?, summary = '', facts = '' where id = ?""", (_now(), incident_id, row["id"]))
            return int(row["id"])
        cur = conn.execute(
            "insert into investigations (subject, report_date, incident_id, started_at) values (?, ?, ?, ?)",
            (subject, d, incident_id, _now()))
        return int(cur.lastrowid)


def finish_investigation(conn: sqlite3.Connection, investigation_id: int, status: str,
                         summary: str = "", facts: str = "") -> None:
    conn.execute("update investigations set status = ?, finished_at = ?, summary = ?, facts = ? where id = ?",
                 (status, _now(), summary, facts, investigation_id))


# ---------------------------------------------------------------- кэш внешних API


def get_external(conn: sqlite3.Connection, source: str, day: date) -> Any | None:
    row = conn.execute(
        "select payload from external where source = ? and day = ?", (source, day.isoformat())
    ).fetchone()
    return json.loads(row[0]) if row else None


def put_external(conn: sqlite3.Connection, source: str, day: date, payload: Any) -> None:
    conn.execute(
        """insert into external (source, day, payload, fetched_at) values (?, ?, ?, ?)
           on conflict (source, day) do update set payload = excluded.payload,
                                                  fetched_at = excluded.fetched_at""",
        (source, day.isoformat(), json.dumps(payload, ensure_ascii=False, default=str), _now()),
    )

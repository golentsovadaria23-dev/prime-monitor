"""Подключение к базе ПРАЙМ и выполнение запросов из папки sql/.

Правила, которые здесь держатся для всех запросов проекта:

* Запросы лежат в файлах sql/*.sql, значения передаются только
  параметрами (:start, :end, ...), строки в текст запроса не склеиваются.
  Единственная подстановка в текст: имя схемы {schema}, и оно сначала
  проверяется на допустимые символы.
* Время в UTC. Сессия открывается с timezone=UTC, а границы периодов
  передаются как datetime с tzinfo=UTC.
* Границы полуоткрытые: [start, end). Полночь отчётной даты уже не
  входит в отчётный день.
* Агрегаты считаются в базе. В Python приходят несколько строк с готовыми
  числами, сырые таблицы не выгружаются.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from functools import cache
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, create_engine, text

SQL_DIR = Path(__file__).parent / "sql"
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def get_engine(dsn: str) -> Engine:
    """Движок SQLAlchemy к ПРАЙМ. Сессия всегда в UTC.

    dsn берётся из .env (settings.load_secrets().require_dsn()), сюда
    передаётся аргументом, чтобы модуль не читал окружение сам.
    """
    return create_engine(
        dsn,
        pool_pre_ping=True,
        connect_args={"options": "-c timezone=UTC"},
    )


def utc_midnight(d: date) -> datetime:
    """Полночь даты в UTC: граница периода для запросов."""
    return datetime.combine(d, time.min, tzinfo=UTC)


@cache
def _read_sql(name: str) -> str:
    path = SQL_DIR / f"{name}.sql"
    if not path.is_file():
        raise FileNotFoundError(f"Нет запроса sql/{name}.sql")
    return path.read_text(encoding="utf-8")


def load_sql(name: str, schema: str = "prime") -> str:
    """Текст запроса sql/<name>.sql с подставленным именем схемы."""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"Недопустимое имя схемы: {schema!r}")
    return _read_sql(name).replace("{schema}", schema)


def fetch_all(
    conn: Engine | Connection,
    name: str,
    params: dict[str, Any] | None = None,
    schema: str = "prime",
) -> list[dict[str, Any]]:
    """Выполнить sql/<name>.sql и вернуть строки списком словарей."""
    if conn is None:
        raise RuntimeError("Нет подключения к ПРАЙМ: задайте PRIME_DSN в .env")
    stmt = text(load_sql(name, schema))
    if isinstance(conn, Engine):
        with conn.connect() as c:
            result = c.execute(stmt, params or {})
            return [dict(r._mapping) for r in result]
    result = conn.execute(stmt, params or {})
    return [dict(r._mapping) for r in result]


def fetch_one(
    conn: Engine | Connection,
    name: str,
    params: dict[str, Any] | None = None,
    schema: str = "prime",
) -> dict[str, Any]:
    """Как fetch_all, но для запроса, который возвращает ровно одну строку."""
    rows = fetch_all(conn, name, params, schema)
    if len(rows) != 1:
        raise RuntimeError(f"sql/{name}.sql вернул {len(rows)} строк вместо одной")
    return rows[0]


def to_float(value: Any) -> float | None:
    """Decimal или int из базы в float для MetricValue; None остаётся None."""
    if value is None:
        return None
    # numeric приходит как Decimal и до этого места не теряет копейки;
    # в float переводим только готовый результат.
    return float(value)

"""Подключение к общей базе ПРАЙМ (PostgreSQL и ClickHouse) и запросы из sql/.

Как устроен поток данных:
    ПРАЙМ (PostgreSQL / ClickHouse) --раз в день, агрегаты--> data/prime.db --> дашборд
Этот модуль отвечает только за левую часть: подключиться к источнику и
получить готовые агрегаты. В локальную базу пишет storage.py, дашборд
читает только data/prime.db и в ПРАЙМ не ходит.

Источники. get_sources() возвращает PrimeDB: PostgreSQL обязателен,
ClickHouse по желанию (переменные CH_* в .env, как в ДЗ-4). Запрос
sql/<name>.sql идёт в PostgreSQL. Если для него есть вариант
sql/ch/<name>.sql и ClickHouse настроен, он идёт в ClickHouse. В
ClickHouse курса таблица prime.payments неполная (есть paid_at, status,
amount, нет subscription_id), поэтому туда вынесен только расчёт
выручки и числа платежей, остальное считается в PostgreSQL.
Сверить оба источника: uv run python -m prime.db --date 2026-08-24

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
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import Connection, Engine, create_engine, text

if TYPE_CHECKING:
    from prime.settings import ClickHouse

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


@dataclass
class PrimeDB:
    """Источники ПРАЙМ для этапов: pg (Engine) и, если настроен, ch (клиент ClickHouse).

    Этапы получают его вместо Engine. Атрибуты Engine (connect, begin, ...)
    проксируются в pg, поэтому код, который ждёт Engine, работает как раньше.
    """

    pg: Engine
    ch: Any | None = None

    def __getattr__(self, item: str) -> Any:
        return getattr(self.pg, item)


def get_clickhouse(ch: ClickHouse) -> Any:
    """Клиент ClickHouse по настройкам CH_* (порт числом, TLS как в ДЗ-4)."""
    import certifi
    import clickhouse_connect

    return clickhouse_connect.get_client(
        host=ch.host,
        port=int(ch.port),
        username=ch.user,
        password=ch.password,
        database=ch.database,
        secure=ch.secure,
        # Сертификат сервера (Let's Encrypt) проверяем по корням из certifi:
        # Python с python.org и из uv на macOS системные корни не видит
        # и падает с CERTIFICATE_VERIFY_FAILED. Так же сделано в ДЗ-4.
        verify=True,
        ca_cert=certifi.where() if ch.secure else None,
        connect_timeout=15,
        send_receive_timeout=120,
    )


def get_sources(dsn: str, ch: ClickHouse | None = None) -> PrimeDB:
    """PostgreSQL ПРАЙМ и, если заданы CH_*, ClickHouse ПРАЙМ."""
    return PrimeDB(pg=get_engine(dsn), ch=get_clickhouse(ch) if ch else None)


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


def has_ch_variant(name: str) -> bool:
    return (SQL_DIR / "ch" / f"{name}.sql").is_file()


def _ch_param(value: Any) -> Any:
    # Границы в ClickHouse передаём строкой в UTC, тип задан в самом запросе:
    # {start:DateTime64(6, 'UTC')}.
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    return value


def fetch_ch(client: Any, name: str, params: dict[str, Any] | None, schema: str = "prime") -> list[dict[str, Any]]:
    """Выполнить sql/ch/<name>.sql в ClickHouse (параметры на стороне сервера)."""
    query = load_sql(f"ch/{name}", schema)
    result = client.query(query, parameters={k: _ch_param(v) for k, v in (params or {}).items()})
    return list(result.named_results())


def fetch_all(
    conn: PrimeDB | Engine | Connection,
    name: str,
    params: dict[str, Any] | None = None,
    schema: str = "prime",
    *,
    source: str = "auto",
) -> list[dict[str, Any]]:
    """Выполнить запрос и вернуть строки списком словарей.

    source: auto (ClickHouse, если есть sql/ch/<name>.sql и он настроен,
    иначе PostgreSQL), pg или ch.
    """
    if conn is None:
        raise RuntimeError("Нет подключения к ПРАЙМ: задайте PRIME_DSN в .env")
    if isinstance(conn, PrimeDB):
        use_ch = source == "ch" or (source == "auto" and conn.ch is not None and has_ch_variant(name))
        if use_ch:
            if conn.ch is None:
                raise RuntimeError("ClickHouse не настроен: задайте CH_* в .env")
            return fetch_ch(conn.ch, name, params, schema)
        conn = conn.pg
    stmt = text(load_sql(name, schema))
    if isinstance(conn, Engine):
        with conn.connect() as c:
            result = c.execute(stmt, params or {})
            return [dict(r._mapping) for r in result]
    result = conn.execute(stmt, params or {})
    return [dict(r._mapping) for r in result]


def fetch_one(
    conn: PrimeDB | Engine | Connection,
    name: str,
    params: dict[str, Any] | None = None,
    schema: str = "prime",
    *,
    source: str = "auto",
) -> dict[str, Any]:
    """Как fetch_all, но для запроса, который возвращает ровно одну строку."""
    rows = fetch_all(conn, name, params, schema, source=source)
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


def _normalize(rows: list[dict[str, Any]]) -> list[tuple]:
    """Строки для сравнения: числа до копейки, остальное строкой, порядок не важен."""

    def cell(v: Any) -> Any:
        if isinstance(v, (int, float, Decimal)):
            return round(float(v), 2)
        return str(v)

    return sorted(tuple(sorted((k, cell(v)) for k, v in r.items())) for r in rows)


def compare_sources(db: PrimeDB, report_date: date, schema: str = "prime") -> list[str]:
    """Сверить запросы, у которых есть вариант для ClickHouse, с PostgreSQL.

    Возвращает строки отчёта; расхождения помечены «РАСХОЖДЕНИЕ».
    """
    from datetime import timedelta
    from time import perf_counter

    params = {"start": utc_midnight(report_date - timedelta(days=7)), "end": utc_midnight(report_date)}
    tables = db.ch.query(
        "select table, groupArray(name) from system.columns where database = {db:String} group by table order by table",
        parameters={"db": schema},
    ).result_rows
    lines = [f"ClickHouse {schema}.{t}: {', '.join(cols)}" for t, cols in tables]
    for path in sorted((SQL_DIR / "ch").glob("*.sql")):
        name = path.stem
        t0 = perf_counter()
        pg = fetch_all(db, name, params, schema, source="pg")
        t1 = perf_counter()
        try:
            ch = fetch_all(db, name, params, schema, source="ch")
        except Exception as exc:  # одна сломанная выборка не прячет остальные
            lines.append(f"{name}: ошибка ClickHouse: {exc}")
            continue
        t2 = perf_counter()
        same = _normalize(pg) == _normalize(ch)
        lines.append(
            f"{name}: PG {1000 * (t1 - t0):.0f} мс, CH {1000 * (t2 - t1):.0f} мс, "
            + ("совпадает" if same else f"РАСХОЖДЕНИЕ\n  PG {pg}\n  CH {ch}")
        )
    return lines


if __name__ == "__main__":
    import argparse

    from prime.settings import load_secrets

    ap = argparse.ArgumentParser(description="Сверка PostgreSQL и ClickHouse ПРАЙМ на неделе перед датой")
    ap.add_argument("--date", type=date.fromisoformat, default=date(2026, 8, 24))
    args = ap.parse_args()
    secrets = load_secrets()
    if secrets.clickhouse is None:
        raise SystemExit("В .env нет CH_HOST: ClickHouse не настроен")
    print("\n".join(compare_sources(get_sources(secrets.require_dsn(), secrets.clickhouse), args.date)))

"""Инструменты агента. Все только читают.

* query_prime: SELECT к исходной базе ПРАЙМ (PostgreSQL);
* query_monitor: SELECT к data/prime.db (метрики, проверки, инциденты, запуски);
* read_reference: готовые SQL мониторинга и методики целиком;
* read_log: журнал мониторинга logs/prime.log;
* make_chart: диаграмма по запросу агента.

Защита не полагается на то, что модель послушается: транзакция PostgreSQL
открыта read only с тайм-аутом, SQLite открыт в режиме ro, число строк
ограничено в самом запросе. Идентификаторы клиентов и подписок в результате
заменяются, тексты обращений закрыты: в чат уходят только агрегаты.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from prime.agent.charts import KINDS, Chart, ChartError, render
from prime.agent.llm import AgentError, parse_args
from prime.db import SQL_DIR
from prime.log import mask_secrets

log = logging.getLogger(__name__)

MAX_ROWS = 200
MAX_CELL = 200
MAX_RESULT = 8000  # символов в одном ответе инструмента: контекст модели ограничен
MAX_CHARTS = 4
PG_TIMEOUT_S = 60
DOCS_DIR = Path(__file__).resolve().parents[3] / "docs"
SCHEMA_DOC = Path(__file__).with_name("prime_schema.md")

PRIME_TABLES = (
    "clients", "subscriptions", "subscription_members", "tariffs", "payments", "partners", "services",
    "service_usage", "transactions", "cashback", "marketing_spend", "support_tickets",
)
# Таблицы курса, не относящиеся к мониторингу: логины студентов и данные других заданий.
_FOREIGN = re.compile(r"\b(assignments|hw\d\w*|pilot_\w+|rollout_\w+|pg_shadow|pg_authid|pg_stat_activity)\b", re.I)
_ALLOWED = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
HIDDEN = "(id скрыт)"
NO_TEXT = "(текст скрыт)"


def _fn(name: str, description: str, required: list[str], /, **props: dict) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


def _s(description: str, **extra: Any) -> dict:
    return {"type": "string", "description": description, **extra}


SPECS = [
    _fn("query_prime", "Один SELECT (PostgreSQL) к исходной базе ПРАЙМ. Таблицы писать со схемой: prime.payments.",
        ["query"], query=_s("один SELECT или WITH ... SELECT")),
    _fn("query_monitor", "Один SELECT (SQLite) к базе мониторинга: готовые метрики, проверки, инциденты, запуски.",
        ["query"], query=_s("один SELECT или WITH ... SELECT")),
    _fn("read_reference", "Прочитать готовый SQL мониторинга или методику целиком.",
        ["name"], name=_s("имя из списка справочников, например subs_active.sql или data_quality.md")),
    _fn("read_log", "Строки журнала мониторинга. Время в журнале это время запуска, а не дата данных.", [],
        contains=_s("подстрока, например дата отчёта 2026-04-15"),
        level=_s("минимальный уровень", enum=["INFO", "WARNING", "ERROR"]),
        since=_s("начиная с времени запуска ГГГГ-ММ-ДД"), until=_s("по дату запуска ГГГГ-ММ-ДД включительно")),
    _fn("make_chart", "Построить диаграмму по результату SELECT. Она уйдёт в чат вместе с ответом.",
        ["source", "query", "kind", "x", "y", "title", "caption"],
        source=_s("к какой базе запрос", enum=["prime", "monitor"]),
        query=_s("SELECT с уже сгруппированными данными, отсортированный по оси x"),
        kind=_s("line: ход во времени, bar: сравнение, barh: сравнение с длинными подписями", enum=list(KINDS)),
        x=_s("колонка с категориями или временем (для barh тоже), не с числами"),
        y={"type": "array", "items": {"type": "string"}, "description": "числовые колонки, каждая отдельным рядом"},
        series=_s("колонка, по значениям которой делить на ряды, если на одну точку x их несколько (тогда y одна)"),
        title=_s("заголовок по-русски: что видно"),
        caption=_s("пояснение по-русски: что по осям, куда смотреть и что это значит"),
        value_label=_s("что показывают числа, с единицей: отмен в сутки, ₽"),
        mark_x=_s("значение x, которое отметить вертикальной линией, например начало сбоя")),
]


def check_select(query: str) -> str | None:
    """Текст ошибки, если это не один SELECT."""
    if not _ALLOWED.match(query) or ";" in query.strip().rstrip(";"):
        return "Ошибка: разрешён один запрос SELECT или WITH, без точки с запятой внутри."
    return None


def check_prime(query: str) -> str | None:
    error = check_select(query)
    if error:
        return error
    found = _FOREIGN.search(query)
    if found:
        return f"Ошибка: таблица {found.group(0)} не относится к мониторингу, доступны: {', '.join(PRIME_TABLES)}."
    return None


def cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, UUID):
        return HIDDEN
    if isinstance(v, datetime):
        text = v.strftime("%Y-%m-%d %H:%M:%S") if v.second else v.strftime("%Y-%m-%d %H:%M")
    elif isinstance(v, Decimal):
        text = f"{v:f}"
        if "." in text:
            text = f"{round(v, 4):f}".rstrip("0").rstrip(".")
    elif isinstance(v, float):
        text = f"{v:.6g}" if abs(v) < 1e5 else f"{v:.2f}"
    else:
        text = _UUID.sub(HIDDEN, str(v)).replace("\n", " ")
    return text if len(text) <= MAX_CELL else text[:MAX_CELL] + "…"


def table_text(cols: list[str], rows: list[tuple]) -> str:
    """Строки через |, не больше MAX_ROWS строк и MAX_RESULT символов."""
    lines = [" | ".join(cols)]
    size = len(lines[0])
    shown = 0
    for row in rows[:MAX_ROWS]:
        line = " | ".join(cell(v) for v in row)
        if size + len(line) > MAX_RESULT:
            break
        lines.append(line)
        size += len(line) + 1
        shown += 1
    if not rows:
        lines.append("(пусто)")
    elif shown < len(rows):
        lines.append(f"(показаны первые {shown} строк, это не весь результат: сгруппируйте или уточните запрос)")
    return "\n".join(lines)


class Toolbox:
    """Инструменты с подключениями. Готовые диаграммы копятся в charts."""

    def __init__(self, *, engine: Any, db_path: Path, log_dir: Path = Path("logs"), timeout_s: int = PG_TIMEOUT_S,
                 focus_day: date | None = None):
        self.engine = engine
        self.db_path = Path(db_path)
        self.log_dir = Path(log_dir)
        self.timeout_s = int(timeout_s)
        self.specs = SPECS
        self.focus_day = focus_day  # сутки сбоя при расследовании: диаграммы по дням доводим до них
        self.charts: list[Chart] = []
        self.queries: list[str] = []

    # ------------------------------------------------------------ чтение баз

    def fetch_prime(self, query: str) -> tuple[list[str], list[tuple]]:
        if self.engine is None:
            raise AgentError("нет подключения к ПРАЙМ: PRIME_DSN не задан в .env")
        inner = query.strip().rstrip(";").rstrip()
        with self.engine.connect() as conn:
            # драйвер напрямую: в запросах модели встречаются % и :, SQLAlchemy принял бы их за параметры
            raw = conn.connection.driver_connection
            raw.rollback()
            raw.read_only = True
            try:
                with raw.cursor() as cur:
                    cur.execute(f"set local statement_timeout = {self.timeout_s * 1000}")
                    cur.execute(f"select * from (\n{inner}\n) as agent_query limit {MAX_ROWS + 1}")
                    return [d.name for d in cur.description], cur.fetchall()
            finally:
                raw.rollback()
                raw.read_only = None

    def fetch_monitor(self, query: str) -> tuple[list[str], list[tuple]]:
        if not self.db_path.exists():
            raise AgentError("база мониторинга ещё не создана: сначала нужен хотя бы один prime report")
        conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            cur = conn.execute(query)
            return [d[0] for d in cur.description or []], cur.fetchmany(MAX_ROWS + 1)
        finally:
            conn.close()

    def _fetch(self, source: str, query: str) -> tuple[list[str], list[tuple]] | str:
        """Результат запроса или текст ошибки для модели."""
        error = check_prime(query) if source == "prime" else check_select(query)
        if error:
            return error
        self.queries.append(query)
        log.info("Агент: запрос к %s: %s", source, " ".join(query.split())[:1000])
        try:
            cols, rows = self.fetch_prime(query) if source == "prime" else self.fetch_monitor(query)
            if source == "prime" and "text" in cols:  # тексты обращений в поддержку
                i = cols.index("text")
                rows = [(*r[:i], NO_TEXT, *r[i + 1:]) for r in rows]
            return cols, rows
        except AgentError as exc:
            return f"Ошибка: {exc}"
        except Exception as exc:  # ошибка базы уходит модели, чтобы она исправила запрос
            if "statement timeout" in str(exc):
                text = f"запрос дольше {self.timeout_s} с отменён: сузьте период по дате или уберите соединения"
            else:
                text = mask_secrets(str(getattr(exc, "orig", exc)))[:500]
            log.info("Агент: запрос не выполнен: %s", text)
            return f"Ошибка базы: {text}"

    # ------------------------------------------------------------ инструменты

    def query_prime(self, query: str = "", **_: Any) -> str:
        res = self._fetch("prime", str(query))
        return res if isinstance(res, str) else table_text(*res)

    def query_monitor(self, query: str = "", **_: Any) -> str:
        res = self._fetch("monitor", str(query))
        return res if isinstance(res, str) else table_text(*res)

    def read_reference(self, name: str = "", **_: Any) -> str:
        path = references().get(Path(str(name)).name)
        if path is None:
            return f"Ошибка: нет справочника {name}. Есть: {', '.join(references())}"
        text = path.read_text(encoding="utf-8")
        limit = MAX_RESULT * 3
        return text if len(text) <= limit else text[:limit] + "\n(показано начало файла)"

    def read_log(self, contains: str = "", level: str = "INFO", since: str = "", until: str = "", **_: Any) -> str:
        levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        floor = levels.index(level) if level in levels else 1
        files = sorted(self.log_dir.glob("prime.log*"), key=lambda p: p.stat().st_mtime)
        found: list[str] = []
        for path in files:
            keep = False
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                head = re.match(r"(\d{4}-\d\d-\d\d) \S+ (\w+) ", line)
                if head:  # строки без даты продолжают запись выше (traceback)
                    day, lvl = head.groups()
                    keep = (
                        (lvl not in levels or levels.index(lvl) >= floor)
                        and (not since or day >= since) and (not until or day <= until)
                        and (not contains or contains.lower() in line.lower())
                        and "prime.agent" not in line  # свои же шаги агенту не нужны
                    )
                if keep:
                    found.append(mask_secrets(line)[:400])
        if not found:
            return "(в журнале таких строк нет)"
        out, size = [], 0
        for line in reversed(found):
            size += len(line) + 1
            if size > MAX_RESULT:
                out.append(f"(показаны последние {len(out)} из {len(found)} строк)")
                break
            out.append(line)
        return "\n".join(reversed(out))

    def make_chart(self, source: str = "prime", query: str = "", **kw: Any) -> str:
        if len(self.charts) >= MAX_CHARTS:
            return f"Ошибка: уже готово {MAX_CHARTS} диаграммы, этого достаточно."
        res = self._fetch("monitor" if source == "monitor" else "prime", str(query))
        if isinstance(res, str):
            return res
        cols, rows = res
        if len(rows) > MAX_ROWS:
            return f"Ошибка: больше {MAX_ROWS} строк, укрупните группировку."
        y = kw.get("y") or []
        try:
            chart = render(
                cols, [tuple(HIDDEN if isinstance(v, UUID) else v for v in r) for r in rows],
                kind=str(kw.get("kind") or "line"), x=str(kw.get("x") or ""),
                y=[y] if isinstance(y, str) else [str(c) for c in y], series=kw.get("series") or None,
                title=str(kw.get("title") or ""), caption=str(kw.get("caption") or ""),
                value_label=str(kw.get("value_label") or ""),
                mark_x=str(kw["mark_x"]) if kw.get("mark_x") else None, until=self.focus_day,
            )
        except ChartError as exc:
            return f"Ошибка: {exc}"
        self.charts.append(chart)
        return (f"Диаграмма {len(self.charts)} «{chart.title}» готова и уйдёт в чат с подписью. "
                + (f"Дней без строк на ней: {', '.join(str(d) for d in chart.missing)}. " if chart.missing else "")
                + f"Данные на ней:\n{shorten_table(cols, rows)}")

    def run(self, name: str, args: Any) -> str:
        parsed = parse_args(args)
        if parsed is None:
            return "Ошибка: аргументы инструмента не в формате JSON"
        if name not in {s["function"]["name"] for s in self.specs}:
            return f"Ошибка: нет инструмента {name}"
        return getattr(self, name)(**parsed)


def shorten_table(cols: list[str], rows: list[tuple], limit: int = 1500) -> str:
    text = table_text(cols, rows)
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n…"


def references() -> dict[str, Path]:
    """Что можно прочитать целиком: имя файла -> путь."""
    files = [*sorted(SQL_DIR.glob("*.sql")), DOCS_DIR / "metrics.md", DOCS_DIR / "monitoring" / "data_quality.md",
             DOCS_DIR / "monitoring" / "methodology.md", SCHEMA_DOC]
    return {p.name: p for p in files if p.is_file()}


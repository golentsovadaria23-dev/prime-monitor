"""Агент для быстрых вопросов из Telegram: Claude + чтение локальной базы.

Вопрос из чата («какая выручка была 24.08?», «какие инциденты открыты?»)
уходит в Claude вместе с двумя инструментами:

* list_tables: какие таблицы и колонки есть в data/prime.db;
* run_sql: один SELECT к data/prime.db, база открыта только на чтение.

Цикл «модель → инструмент → модель» ведёт tool runner из SDK anthropic.
Ключ берётся из ANTHROPIC_API_KEY в .env. Агент ничего не меняет:
база открывается в режиме ro, а запросы, кроме SELECT и WITH, отклоняются.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"
MAX_ROWS = 200
MAX_CELL = 300
TELEGRAM_SAFE = 3500  # ответ агента должен уместиться в одно сообщение

SYSTEM = """Ты помощник сервиса мониторинга ПРАЙМ (подписочный сервис). \
Отвечаешь в Telegram-чате команды на быстрые вопросы о метриках, проверках \
качества данных, инцидентах и запусках.

Данные лежат в локальной SQLite-базе мониторинга. Таблицы:
- metrics_daily(report_date, name, window 'day'|'7d', dims JSON, value): метрики по датам отчёта. \
Отчёт за дату D описывает сутки D-1, неделя отчёта: D-7 ... D-1.
- check_results(report_date, check_id, name, passed, day_level, message, details, metrics): проверки качества данных.
- incidents(id, key, metric, opened_on, closed_on, status 'open'|'closed', reason): инциденты по алёртам.
- runs(report_date, mode, started_at, finished_at, status, error): журнал запусков.
- processed_days(report_date, processed_at, run_id, day_trusted): обработанные дни.
- external(source, day, payload JSON, fetched_at): ключевая ставка ЦБ и производственный календарь.

Как работать:
- Сначала посмотри, какие названия метрик есть (SELECT DISTINCT name FROM metrics_daily), \
не угадывай их.
- Считай цифры запросами, не придумывай. Если данных нет, так и скажи.
- Отвечай по-русски, коротко: 1-6 строк простым текстом без Markdown-разметки. \
Числа с разделителями разрядов, деньги в рублях.
- Если вопрос не про мониторинг ПРАЙМ, вежливо скажи, что ты отвечаешь только на вопросы о мониторинге."""

_ALLOWED = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)


class AgentError(RuntimeError):
    """Агент не смог ответить. Текст безопасен для чата."""


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not Path(db_path).exists():
        raise AgentError(f"База {db_path} ещё не создана: сначала нужен хотя бы один prime report")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def list_tables_text(db_path: Path) -> str:
    with _connect_ro(db_path) as conn:
        names = [r[0] for r in conn.execute("select name from sqlite_master where type='table' order by name")]
        lines = []
        for name in names:
            cols = [r[1] for r in conn.execute(f'pragma table_info("{name}")')]
            count = conn.execute(f'select count(*) from "{name}"').fetchone()[0]
            lines.append(f"{name} ({count} строк): {', '.join(cols)}")
    return "\n".join(lines) or "таблиц нет"


def run_sql_text(db_path: Path, query: str) -> str:
    """Выполнить один SELECT и вернуть результат таблицей с разделителем |."""
    if not _ALLOWED.match(query) or ";" in query.strip().rstrip(";"):
        return "Ошибка: разрешён один запрос SELECT или WITH, без точки с запятой внутри."
    try:
        with _connect_ro(db_path) as conn:
            cur = conn.execute(query)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(MAX_ROWS + 1)
    except sqlite3.Error as exc:
        return f"Ошибка SQLite: {exc}"
    more = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]

    def cell(v: Any) -> str:
        text = "" if v is None else str(v)
        return text if len(text) <= MAX_CELL else text[:MAX_CELL] + "…"

    out = [" | ".join(cols)] + [" | ".join(cell(v) for v in row) for row in rows]
    if more:
        out.append(f"(показаны первые {MAX_ROWS} строк, уточните запрос)")
    if not rows:
        out.append("(пусто)")
    return "\n".join(out)


def answer(question: str, *, db_path: Path, api_key: str | None = None, client: Any = None) -> str:
    """Ответить на вопрос из чата. client можно подменить в тестах."""
    if client is None:
        import anthropic

        if not api_key:
            raise AgentError("Агент не настроен: нет ANTHROPIC_API_KEY в .env")
        client = anthropic.Anthropic(api_key=api_key, timeout=120.0)

    from anthropic import beta_tool

    @beta_tool
    def list_tables() -> str:
        """Показать таблицы локальной базы мониторинга, их колонки и число строк."""
        return list_tables_text(db_path)

    @beta_tool
    def run_sql(query: str) -> str:
        """Выполнить один запрос SELECT (SQLite) к базе мониторинга и вернуть строки.

        Args:
            query: один запрос SELECT или WITH ... SELECT на диалекте SQLite.
        """
        log.info("Агент: SQL %s", query[:200])
        return run_sql_text(db_path, query)

    runner = client.beta.messages.tool_runner(
        model=MODEL,
        max_tokens=8000,
        max_iterations=12,
        system=SYSTEM,
        tools=[list_tables, run_sql],
        output_config={"effort": "low"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        messages=[{"role": "user", "content": question}],
    )
    final = runner.until_done()
    if final.stop_reason == "refusal":
        return "Не могу ответить на этот вопрос."
    text = "\n".join(b.text for b in final.content if b.type == "text").strip()
    if not text:
        return "Не получилось сформулировать ответ, попробуйте переформулировать вопрос."
    return text[:TELEGRAM_SAFE]

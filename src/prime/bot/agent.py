"""Агент для быстрых вопросов из Telegram: локальная модель + чтение локальной базы.

Вопрос из чата («какая выручка была 24.08?», «какие инциденты открыты?»)
уходит в локально развёрнутую модель вместе с двумя инструментами:

* list_tables: какие таблицы и колонки есть в data/prime.db;
* run_sql: один SELECT к data/prime.db, база открыта только на чтение.

Модель вызывается через OpenAI-совместимый API (POST {base_url}/chat/completions
с tools): его отдают Ollama, llama.cpp (llama-server), LM Studio и vLLM, так что
рантайм меняется без правки кода. Настройки в .env:

    LLM_BASE_URL=http://192.168.1.10:11434/v1   # Ollama на Windows-хосте по адресу в домашней сети, если бот в ВМ
    LLM_MODEL=qwen3:8b                      # модель с поддержкой вызова инструментов
    LLM_API_KEY=                            # обычно не нужен локальному рантайму

Данные никуда, кроме этого адреса, не уходят. Агент ничего не меняет:
база открывается в режиме ro, а запросы, кроме SELECT и WITH, отклоняются.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

MAX_ROWS = 200
MAX_CELL = 300
MAX_STEPS = 8  # сколько раз модель может вызвать инструменты за один вопрос
TELEGRAM_SAFE = 3500  # ответ агента должен уместиться в одно сообщение
TIMEOUT = httpx.Timeout(180.0, connect=10.0)  # локальная модель на CPU может думать долго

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
- Считай цифры запросами через инструмент run_sql, не придумывай. Если данных нет, так и скажи.
- Отвечай по-русски, коротко: 1-6 строк простым текстом без Markdown-разметки. \
Числа с разделителями разрядов, деньги в рублях.
- Если вопрос не про мониторинг ПРАЙМ, вежливо скажи, что ты отвечаешь только на вопросы о мониторинге."""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": "Показать таблицы локальной базы мониторинга, их колонки и число строк.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": "Выполнить один запрос SELECT (SQLite) к базе мониторинга и вернуть строки.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "один SELECT или WITH ... SELECT"}},
                "required": ["query"],
            },
        },
    },
]

_ALLOWED = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)  # рассуждения некоторых моделей (qwen3, deepseek-r1)


class AgentError(RuntimeError):
    """Агент не смог ответить. Текст безопасен для чата."""


@dataclass(frozen=True)
class LLMSettings:
    """Где живёт локальная модель. Собирает settings.load_secrets из .env."""

    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None

    def require(self) -> None:
        if not self.base_url or not self.model:
            raise AgentError("Агент не настроен: в .env нужны LLM_BASE_URL и LLM_MODEL")


# ---------------------------------------------------------------- инструменты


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


def _run_tool(name: str, raw_args: Any, db_path: Path) -> str:
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
    except ValueError:
        return "Ошибка: аргументы инструмента не в формате JSON"
    try:
        if name == "list_tables":
            return list_tables_text(db_path)
        if name == "run_sql":
            query = str(args.get("query", ""))
            log.info("Агент: SQL %s", query[:200])
            return run_sql_text(db_path, query)
    except AgentError as exc:
        return f"Ошибка: {exc}"
    return f"Ошибка: нет инструмента {name}"


# ---------------------------------------------------------------- модель


def _chat(client: httpx.Client, llm: LLMSettings, messages: list[dict]) -> dict:
    headers = {"Authorization": f"Bearer {llm.api_key}"} if llm.api_key else {}
    url = llm.base_url.rstrip("/") + "/chat/completions"
    try:
        resp = client.post(url, headers=headers, json={
            "model": llm.model, "messages": messages, "tools": TOOLS, "temperature": 0.1, "stream": False,
        })
    except httpx.HTTPError as exc:
        raise AgentError(f"Локальная модель недоступна ({type(exc).__name__}): проверьте, что рантайм запущен") from exc
    if resp.status_code != 200:
        raise AgentError(f"Локальная модель ответила ошибкой HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        return resp.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError) as exc:
        raise AgentError("Локальная модель вернула ответ в неожиданном формате") from exc


def answer(
    question: str,
    *,
    db_path: Path,
    llm: LLMSettings,
    client: httpx.Client | None = None,
    on_step: Callable[[str], None] | None = None,
) -> str:
    """Ответить на вопрос из чата. client можно подменить в тестах."""
    llm.require()
    messages: list[dict] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question}]
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        for _ in range(MAX_STEPS):
            msg = _chat(client, llm, messages)
            calls = msg.get("tool_calls") or []
            if not calls:
                text = _THINK.sub("", msg.get("content") or "").strip()
                if not text:
                    return "Не получилось сформулировать ответ, попробуйте переформулировать вопрос."
                return text[:TELEGRAM_SAFE]
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                fn = call.get("function") or {}
                if on_step:
                    on_step(fn.get("name", ""))
                result = _run_tool(fn.get("name", ""), fn.get("arguments"), db_path)
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "name": fn.get("name", ""),
                                 "content": result})
        return "Вопрос оказался слишком сложным для быстрого ответа, попробуйте уточнить."
    finally:
        if own:
            client.close()

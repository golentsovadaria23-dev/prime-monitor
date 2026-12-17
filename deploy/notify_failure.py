"""Сообщение в Telegram о том, что запуск по расписанию упал.

Вызывается из deploy/run.sh, когда `prime report --next` вернул ненулевой код.
Пишется только на стандартной библиотеке: сообщение должно уйти, даже если
сломались зависимости проекта.

Что попадает в сообщение: имя сервера, код выхода, дата отчёта и тип ошибки
из таблицы runs. Пароли и токены вырезаются теми же правилами, что в журнале.

Куда отправляется: токен TELEGRAM_BOT_TOKEN из .env, чат TELEGRAM_ALERT_CHAT_ID
из .env (если задан, например личный чат), иначе все чаты сводки:
TELEGRAM_CHAT_IDS из .env и [telegram] chat_id из config.toml.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sqlite3
import sys
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent

_PATTERNS = [
    (re.compile(r"(\w[\w+.-]*://[^:/@\s]+:)[^@\s]+(@)"), r"\1***\2"),
    (re.compile(r"(/bot)\d+:[\w-]+"), r"\1***"),
    (re.compile(r"\b\d{6,}:[\w-]{30,}\b"), "***"),
    (re.compile(r"(?i)\b(password|passwd|token|api_key|apikey|secret)=([^\s&]+)"), r"\1=***"),
]


def mask(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def read_env(path: Path) -> dict[str, str]:
    """Простейший разбор .env: KEY=VALUE, комментарии и пустые строки пропускаем."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def read_config(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def last_failed_run(db: Path, since: str) -> tuple[str | None, str | None]:
    """Дата отчёта и текст ошибки последнего упавшего запуска после since (UTC)."""
    if not db.exists():
        return None, None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(
                "select report_date, error from runs "
                "where status = 'failed' and started_at >= ? order by id desc limit 1",
                (since,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None, None
    return (row[0], row[1]) if row else (None, None)


def build_text(host: str, code: int, report_date: str | None, error: str | None) -> str:
    when = f"за {report_date}" if report_date else "до начала обработки дня"
    lines = [f"❌ ПРАЙМ: запуск {when} упал", f"Сервер: {host}, код выхода {code}"]
    if error:
        # В runs.error лежит «ТипОшибки: текст», уже без секретов; маскируем ещё раз на всякий случай.
        lines.append(f"Ошибка: {mask(error)[:300]}")
    elif code == 2:
        lines.append("Ошибка в настройках или аргументах, см. logs/cron.log")
    else:
        lines.append("Подробности в logs/prime.log и logs/cron.log")
    lines.append("Следующий запуск начнёт с этого же дня.")
    return "\n".join(lines)


def send(token: str, chat_id: str, text: str) -> None:
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode())
    if not body.get("ok"):
        raise RuntimeError(f"Telegram ответил ошибкой: {body.get('description')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--code", type=int, required=True, help="код выхода prime")
    parser.add_argument("--since", required=True, help="время начала запуска, UTC, ISO")
    parser.add_argument("--host", default=platform.node())
    parser.add_argument("--dry-run", action="store_true", help="напечатать сообщение, не отправлять")
    args = parser.parse_args(argv)

    env = read_env(PROJECT / ".env")
    cfg = read_config(PROJECT / "config.toml")
    db = PROJECT / cfg.get("storage", {}).get("path", "data/prime.db")

    report_date, error = last_failed_run(db, args.since)
    text = build_text(args.host, args.code, report_date, error)

    if args.dry_run:
        print(text)
        return 0

    token = env.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chats = alert_chats(env, cfg)
    if not token or not chats:
        print("notify_failure: нет TELEGRAM_BOT_TOKEN или chat_id, сообщение не отправлено", file=sys.stderr)
        return 1
    failed = 0
    for chat_id in chats:
        try:
            send(token, chat_id, text)
        except Exception as exc:  # noqa: BLE001 — любая ошибка сети не должна ронять скрипт с трейсбеком
            print(f"notify_failure: чат {chat_id} не получил: {type(exc).__name__}: {mask(str(exc))}", file=sys.stderr)
            failed += 1
    if failed == len(chats):
        return 1
    print(f"notify_failure: сообщение о сбое отправлено в {len(chats) - failed} из {len(chats)} чатов")
    return 0


def _split(value) -> list[str]:
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def alert_chats(env: dict, cfg: dict) -> list[str]:
    """Куда писать о сбое: TELEGRAM_ALERT_CHAT_ID (можно списком через запятую),
    иначе все чаты сводки: TELEGRAM_CHAT_IDS из .env и [telegram] chat_id из config.toml."""
    alert = _split(env.get("TELEGRAM_ALERT_CHAT_ID") or os.environ.get("TELEGRAM_ALERT_CHAT_ID"))
    if alert:
        return alert
    chats = _split(env.get("TELEGRAM_CHAT_IDS") or os.environ.get("TELEGRAM_CHAT_IDS"))
    for c in _split(cfg.get("telegram", {}).get("chat_id")):
        if c not in chats:
            chats.append(c)
    return chats


if __name__ == "__main__":
    sys.exit(main())

"""Память диалога: цепочки ответов в Telegram.

Telegram присылает только одно сообщение, на которое ответили, а не всю
цепочку, поэтому вопросы и ответы агента сохраняются здесь. Файл отдельный
(data/bot_dialogs.db), а не prime.db: prime.db агент читает запросами, и
переписка одного чата стала бы видна в другом.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_MESSAGES = 10  # сколько последних сообщений цепочки видит модель
MAX_CHARS = 3500
KEEP_DAYS = 30

SCHEMA = """
create table if not exists messages (
    chat_id    text not null,
    message_id integer not null,
    parent_id  integer,
    role       text not null,      -- user | assistant
    text       text not null,
    at         text not null,
    primary key (chat_id, message_id)
)
"""


class Dialogs:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(SCHEMA)
            old = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
            conn.execute("delete from messages where at < ?", (old.isoformat(),))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def add(self, chat_id: str, message_id: int | None, parent_id: int | None, role: str, text: str) -> None:
        if message_id is None:
            return
        with closing(self._connect()) as conn, conn:
            conn.execute("insert or replace into messages values (?, ?, ?, ?, ?, ?)",
                         (chat_id, message_id, parent_id, role, text[:MAX_CHARS],
                          datetime.now(timezone.utc).isoformat()))

    def chain(self, chat_id: str, message_id: int | None, fallback: str = "") -> list[tuple[str, str]]:
        """Цепочка, которая заканчивается сообщением message_id, от старых к новым.

        fallback: текст этого сообщения из Telegram. Нужен, если его отправил не агент,
        а мониторинг: сводка, алёрт или вывод расследования.
        """
        out: list[tuple[str, str]] = []
        with closing(self._connect()) as conn:
            current = message_id
            while current is not None and len(out) < MAX_MESSAGES:
                row = conn.execute("select role, text, parent_id from messages where chat_id = ? and message_id = ?",
                                   (chat_id, current)).fetchone()
                if row is None:
                    break
                out.append((row[0], row[1]))
                current = row[2]
        if not out and fallback:
            return [("assistant", fallback[:MAX_CHARS])]
        return out[::-1]

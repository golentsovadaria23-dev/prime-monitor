"""Очередь к модели: одновременно с ней работает один процесс.

Бот и расследователь живут в разных процессах, а модель занимает почти всю
видеопамять. Замок сделан на SQLite: эксклюзивная транзакция работает
и на Linux, и на Windows и сама снимается, если процесс упал.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from prime.agent.llm import AgentError

WAIT_SECONDS = 1800  # дольше расследования не длятся


@contextmanager
def model_lock(
    path: Path, *, wait: float = WAIT_SECONDS, on_busy: Callable[[], None] | None = None
) -> Iterator[None]:
    """Дождаться своей очереди. on_busy вызывается один раз, если модель занята."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        try:
            conn.execute("begin exclusive")
        except sqlite3.OperationalError:
            if on_busy:
                on_busy()
            conn.execute(f"pragma busy_timeout = {int(wait * 1000)}")
            try:
                conn.execute("begin exclusive")
            except sqlite3.OperationalError as exc:
                raise AgentError("Модель слишком долго занята другой задачей, попробуйте позже.") from exc
        yield
    finally:
        conn.close()  # незавершённая транзакция откатывается, замок снимается

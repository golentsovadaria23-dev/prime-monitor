"""Логика расследования одного инцидента. Заготовка."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Finding:
    """Итог расследования: короткий вывод и на чём он основан."""

    incident_id: int
    summary: str  # одна-две фразы для Telegram
    evidence: list[str] = field(default_factory=list)  # цифры и разрезы, на которых держится вывод


def investigate(incident_id: int, *, engine: Any, db_path: Path, params: dict) -> Finding:
    """Расследовать инцидент: найти разрез, в котором сосредоточено отклонение.

    engine — подключение к ПРАЙМ (только чтение), db_path — data/prime.db,
    params — раздел [investigator] config.toml.
    """
    raise NotImplementedError

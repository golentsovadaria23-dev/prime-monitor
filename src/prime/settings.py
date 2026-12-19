"""Настройки: секреты из .env и параметры из config.toml.

Правило проекта: config.toml читает только cli.py (через load_config) и
передаёт нужные значения в функции аргументами. Внутри этапов конфиг не
открывается, поэтому любую функцию можно вызвать из теста или ноутбука
со своими порогами.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv

DEFAULT_CONFIG = Path("config.toml")
OUT_CHOICES = ("telegram", "stdout", "file")


@dataclass(frozen=True)
class ClickHouse:
    """Подключение к ClickHouse ПРАЙМ: переменные CH_* из .env (бот курса, /db)."""

    host: str
    port: int
    user: str
    password: str = field(repr=False, default="")
    database: str = "default"
    secure: bool = True


@dataclass(frozen=True)
class Secrets:
    """Секреты из .env. В журнал и в исключения не попадают (см. log.py)."""

    prime_dsn: str | None
    telegram_token: str | None
    clickhouse: ClickHouse | None = field(repr=False, default=None)
    # Чаты для сводок из TELEGRAM_CHAT_IDS (через запятую). Секретом не являются,
    # но в .env их удобно дописывать прямо на сервере, не трогая config.toml.
    telegram_chat_ids: tuple[str, ...] = ()
    # Локальная модель для агента в боте (OpenAI-совместимый API: Ollama, llama.cpp, LM Studio)
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = field(repr=False, default=None)
    llm_num_ctx: int | None = None  # размер контекста; задан: запросы идут в родной API Ollama

    agent_enabled: bool = True  # AGENT_ENABLED=0: сервис без агента, то же самое, что --no-agent

    def llm(self) -> Any:
        """Настройки модели для агента (prime.agent.llm.LLMSettings)."""
        from prime.agent.llm import LLMSettings

        return LLMSettings(base_url=self.llm_base_url, model=self.llm_model,
                           api_key=self.llm_api_key, num_ctx=self.llm_num_ctx)

    def require_dsn(self) -> str:
        if not self.prime_dsn:
            raise RuntimeError(
                "Не найдена переменная PRIME_DSN. Скопируйте .env.example в .env "
                "и впишите строку, которую выдал бот курса по команде /db."
            )
        return self.prime_dsn

    def require_telegram(self) -> str:
        if not self.telegram_token:
            raise RuntimeError(
                "Не найдена переменная TELEGRAM_BOT_TOKEN в .env. "
                "Без неё используйте --out stdout или --out file."
            )
        return self.telegram_token


@dataclass(frozen=True)
class Config:
    """Параметры из config.toml.

    stages: разделы с параметрами этапов ([checks], [metrics], [alerts],
    [report], ...) как есть. Этап получает свой раздел словарём через
    stage_params() и сам решает, какие ключи ему нужны.
    """

    start: date
    end: date
    schema: str = "prime"
    db_path: Path = Path("data/prime.db")
    log_dir: Path = Path("logs")
    log_level: str = "INFO"
    out: str = "telegram"
    out_dir: Path = Path("reports")
    telegram_chat_ids: tuple[str, ...] = ()
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)

    def stage_params(self, name: str) -> dict[str, Any]:
        return dict(self.stages.get(name, {}))


def _load_clickhouse() -> ClickHouse | None:
    """CH_* из окружения. Если CH_HOST не задан, ClickHouse не используется."""
    host = os.environ.get("CH_HOST")
    if not host:
        return None
    return ClickHouse(
        host=host,
        port=int(os.environ.get("CH_PORT") or 8443),
        user=os.environ.get("CH_USER") or "default",
        password=os.environ.get("CH_PASSWORD") or "",
        database=os.environ.get("CH_DATABASE") or "default",
        secure=(os.environ.get("CH_SECURE") or "true").strip().lower() in ("1", "true", "yes"),
    )


def parse_chat_ids(value: Any) -> tuple[str, ...]:
    """chat_id из config.toml или .env: строка (можно через запятую) или массив.
    Пустые значения отбрасываются, повторы убираются, порядок сохраняется."""
    if value is None:
        return ()
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def merge_chat_ids(*groups: tuple[str, ...]) -> tuple[str, ...]:
    return parse_chat_ids([c for g in groups for c in g])


def load_secrets() -> Secrets:
    """Прочитать секреты из .env (ищется вверх от текущей папки) и окружения."""
    load_dotenv(find_dotenv(usecwd=True))
    return Secrets(
        prime_dsn=os.environ.get("PRIME_DSN") or None,
        telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
        clickhouse=_load_clickhouse(),
        telegram_chat_ids=parse_chat_ids(os.environ.get("TELEGRAM_CHAT_IDS")),
        llm_base_url=os.environ.get("LLM_BASE_URL") or None,
        llm_model=os.environ.get("LLM_MODEL") or None,
        llm_api_key=os.environ.get("LLM_API_KEY") or None,
        llm_num_ctx=int(os.environ.get("LLM_NUM_CTX") or 0) or None,
        agent_enabled=(os.environ.get("AGENT_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off"),
    )


def _as_date(value: Any, key: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"config.toml: {key} должна быть датой ГГГГ-ММ-ДД") from exc


def load_config(path: Path | str = DEFAULT_CONFIG) -> Config:
    """Прочитать config.toml. Отсутствующие необязательные ключи берутся по умолчанию."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Не найден файл настроек {path}")
    with path.open("rb") as f:
        raw = tomllib.load(f)

    period = raw.get("period", {})
    if "start" not in period or "end" not in period:
        raise ValueError("config.toml: в разделе [period] нужны start и end")
    start = _as_date(period["start"], "period.start")
    end = _as_date(period["end"], "period.end")
    if start > end:
        raise ValueError("config.toml: period.start позже period.end")

    report = raw.get("report", {})
    out = report.get("out", "telegram")
    if out not in OUT_CHOICES:
        raise ValueError(f"config.toml: report.out должен быть одним из {OUT_CHOICES}")

    own = {"period", "prime", "storage", "logging", "telegram"}
    stages = {k: v for k, v in raw.items() if k not in own and isinstance(v, dict)}

    return Config(
        start=start,
        end=end,
        schema=raw.get("prime", {}).get("schema", "prime"),
        db_path=Path(raw.get("storage", {}).get("path", "data/prime.db")),
        log_dir=Path(raw.get("logging", {}).get("dir", "logs")),
        log_level=raw.get("logging", {}).get("level", "INFO"),
        out=out,
        out_dir=Path(report.get("dir", "reports")),
        telegram_chat_ids=parse_chat_ids(raw.get("telegram", {}).get("chat_id")),
        stages=stages,
    )

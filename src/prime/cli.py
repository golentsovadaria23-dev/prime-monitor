"""Командная строка: prime report.

    prime report --date 2026-08-24                    отчёт за дату
    prime report --next                               следующий необработанный день
    prime report --start 2026-03-01 --end 2026-03-31 --no-send   пересчёт периода
    prime report --date 2026-08-24 --out stdout       без Telegram
    prime bot                                         слушать Telegram (работает постоянно)
    prime report --next --no-agent                    то же без агента, есть и у prime bot

Это единственное место, где читается config.toml: отсюда параметры
расходятся по функциям аргументами.

Коды выхода: 0 успех (в том числе «нечего обрабатывать»), 1 ошибка
обработки, 2 ошибка в аргументах или настройках.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from prime import pipeline, storage
from prime.log import mask_secrets, setup_logging
from prime.settings import (
    DEFAULT_CONFIG,
    OUT_CHOICES,
    Config,
    Secrets,
    load_config,
    load_secrets,
    merge_chat_ids,
)

log = logging.getLogger("prime.cli")


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"ожидается дата ГГГГ-ММ-ДД, получено {value!r}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prime", description="Мониторинг подписки ПРАЙМ")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="путь к config.toml")
    sub = parser.add_subparsers(dest="command", required=True)

    rep = sub.add_parser("report", help="обработать день или период и отправить сводку")
    which = rep.add_mutually_exclusive_group(required=True)
    which.add_argument("--date", type=_date, help="дата отчёта ГГГГ-ММ-ДД")
    which.add_argument("--next", action="store_true", help="первая необработанная дата из периода config.toml")
    which.add_argument("--start", type=_date, help="начало периода (вместе с --end)")
    rep.add_argument("--end", type=_date, help="конец периода включительно")
    rep.add_argument("--no-send", action="store_true", help="посчитать и сохранить, ничего не отправлять")
    rep.add_argument("--out", choices=OUT_CHOICES, help="куда отправить сводку (по умолчанию из config.toml)")

    bot = sub.add_parser("bot", help="слушать Telegram: приветствие в новых чатах и ответы агента на упоминания")
    bot.add_argument("--once", action="store_true", help="один опрос Telegram и выход (для проверки)")
    for cmd in (rep, bot):
        cmd.add_argument("--no-agent", action="store_true",
                         help="работать без агента: без расследований и ответов на вопросы (или AGENT_ENABLED=0 в .env)")
    return parser


def _agent_on(args: argparse.Namespace, secrets: Secrets) -> bool:
    return secrets.agent_enabled and not args.no_agent


def _dates(args: argparse.Namespace, cfg: Config, store) -> tuple[str, list[date]]:
    """Какие даты обрабатывать и как называется режим (для журнала runs)."""
    if args.date:
        return "date", [args.date]
    if args.next:
        d = storage.next_unprocessed(store, cfg.start, cfg.end)
        return "next", [d] if d else []
    days = (args.end - args.start).days
    return "range", [args.start + timedelta(days=i) for i in range(days + 1)]


def _engine(secrets: Secrets) -> Any:
    """Подключение к ПРАЙМ. Если строки подключения нет, этапы на заглушках
    всё равно отработают, а настоящие упадут с понятной ошибкой."""
    if not secrets.prime_dsn:
        log.warning("PRIME_DSN не задан: этапы, которым нужна база, не смогут работать")
        return None
    try:
        from prime.db import get_engine  # модуль 3.2, пишется отдельно
    except ModuleNotFoundError as exc:
        if exc.name != "prime.db":
            raise
        from sqlalchemy import create_engine

        return create_engine(secrets.prime_dsn, pool_pre_ping=True)
    from prime.db import get_sources

    return get_sources(secrets.prime_dsn, secrets.clickhouse)


def cmd_report(args: argparse.Namespace, cfg: Config, secrets: Secrets) -> int:
    options = pipeline.RunOptions(
        out=args.out or cfg.out,
        send=not args.no_send,
        out_dir=cfg.out_dir,
        telegram_token=secrets.telegram_token,
        telegram_chat_ids=merge_chat_ids(secrets.telegram_chat_ids, cfg.telegram_chat_ids),
        schema=cfg.schema,
        params=cfg.stages,
        config_path=args.config,
        log_dir=cfg.log_dir,
        agent=_agent_on(args, secrets),
    )
    mode: str | None = None
    current: date | None = None
    remaining = 0
    store = None
    try:
        store = storage.connect(cfg.db_path)
        mode, dates = _dates(args, cfg, store)
        if not dates:
            log.info("Необработанных дней в периоде %s..%s нет", cfg.start, cfg.end)
            return 0
        engine = _engine(secrets)
        for i, d in enumerate(dates):
            current, remaining = d, len(dates) - i - 1
            run_id = storage.start_run(store, d, mode)
            try:
                pipeline.run_day(d, engine=engine, store=store, options=options, run_id=run_id)
            except Exception as exc:
                storage.finish_run(store, run_id, "failed", mask_secrets(f"{type(exc).__name__}: {exc}"))
                log.exception("День %s: сбой, день не отмечен обработанным", d)
                _alert(options, current, exc, stage=pipeline.current_stage, mode=mode, remaining=remaining)
                return 1
            storage.finish_run(store, run_id, "ok")
        current = None
        return 0
    except Exception as exc:  # сбой вне расчёта дня: база data/prime.db, подключение к ПРАЙМ
        log.exception("prime report: сбой до или после расчёта дня")
        _alert(options, current, exc, stage=None, mode=mode or _mode(args), remaining=remaining)
        return 1
    finally:
        if store is not None:
            store.close()


def _mode(args: argparse.Namespace) -> str:
    return "date" if args.date else "next" if args.next else "range"


def _alert(options: pipeline.RunOptions, day: date | None, exc: BaseException, **kw: Any) -> None:
    """Алёрт о сбое во все чаты сводки. Отправляется и при --no-send: молчать о сбое нельзя."""
    from prime.notify.failure import build_failure_text, send_failure_alert

    try:
        text = build_failure_text(day, exc, **kw)
        send_failure_alert(text, token=options.telegram_token, chat_ids=list(options.telegram_chat_ids))
    except Exception:  # алёрт не должен заменять собой исходную ошибку
        log.exception("Не удалось отправить алёрт о сбое")


def _allowed_chats(config_path: Path) -> set[str]:
    """Подключённые чаты: TELEGRAM_CHAT_IDS из .env и [telegram] chat_id из config.toml.
    Читается заново на каждом сообщении, чтобы новый чат заработал без перезапуска бота."""
    from dotenv import dotenv_values, find_dotenv

    from prime.settings import parse_chat_ids

    env_file = find_dotenv(usecwd=True)
    env = dotenv_values(env_file) if env_file else {}
    from_env = parse_chat_ids(env.get("TELEGRAM_CHAT_IDS") or os.environ.get("TELEGRAM_CHAT_IDS"))
    try:
        from_cfg = load_config(config_path).telegram_chat_ids
    except (OSError, ValueError):
        from_cfg = ()
    return set(merge_chat_ids(from_env, from_cfg))


def cmd_bot(args: argparse.Namespace, cfg: Config, secrets: Secrets) -> int:
    from functools import partial

    from prime.bot import agent, listener

    token = secrets.require_telegram()
    if not _agent_on(args, secrets):
        log.info("Агент выключен: бот здоровается в чатах, на вопросы не отвечает")
        ask = agent.disabled
    else:
        llm = secrets.llm()
        if not llm.configured:
            log.warning("LLM_BASE_URL или LLM_MODEL не заданы: бот будет здороваться, но агент отвечать не сможет")
        else:
            log.info("Агент: модель %s на %s", llm.model, llm.base_url)
        ask = partial(agent.answer, db_path=cfg.db_path, llm=llm, engine=_engine(secrets), schema=cfg.schema,
                      params=cfg.stages, log_dir=cfg.log_dir)
    try:
        listener.run(
            token=token,
            allowed_chats=partial(_allowed_chats, args.config),
            ask=ask,
            state_path=cfg.db_path.parent / "bot_state.json",
            once=args.once,
        )
    except KeyboardInterrupt:
        log.info("Бот остановлен")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "report":
        if (args.start is None) != (args.end is None):
            parser.error("--start и --end задаются вместе")
        if args.start and args.end and args.start > args.end:
            parser.error("--start позже --end")

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        print(f"Ошибка настроек: {exc}", file=sys.stderr)
        return 2

    setup_logging(cfg.log_dir, cfg.log_level)
    secrets = load_secrets()

    if args.command == "report":
        return cmd_report(args, cfg, secrets)
    if args.command == "bot":
        return cmd_bot(args, cfg, secrets)
    parser.error(f"неизвестная команда {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())

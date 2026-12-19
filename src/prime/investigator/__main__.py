"""Точка входа отдельного процесса: python -m prime.investigator --date | --incident."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date

from prime import storage
from prime.investigator.agent import Case, Finding, investigate, load_case
from prime.log import setup_logging
from prime.settings import Config, Secrets, load_config, load_secrets, merge_chat_ids

log = logging.getLogger("prime.investigator")


def deliver(finding: Finding, case: Case, *, out: str, cfg: Config, secrets: Secrets, investigation_id: int) -> None:
    """Отправить вывод ответом на сводку этого дня или записать в папку отчётов."""
    if out == "telegram":
        from prime.notify.telegram import TelegramError, send_message, send_photo, summary_message_id

        token = secrets.require_telegram()
        chats = merge_chat_ids(secrets.telegram_chat_ids, cfg.telegram_chat_ids)
        failed = []
        for chat in chats:
            try:
                sent = send_message(token, chat, finding.text(), reply_to=summary_message_id(chat, case.report_date))
                for chart in finding.charts:
                    send_photo(token, chat, chart.png, chart.caption, reply_to=sent)
            except TelegramError as exc:  # один недоступный чат не мешает остальным
                log.error("Расследование: чат %s: %s", chat, exc)
                failed.append(chat)
        if failed or not chats:
            log.error("Расследование доставлено не всем: чатов %d, с ошибкой %d", len(chats), len(failed))
        return
    if out == "stdout":
        sys.stdout.write(finding.text() + "\n")
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"investigation_{investigation_id}_{case.report_date}"
    captions = "".join(f"\n\n[{i}] {c.title}\n{c.caption}" for i, c in enumerate(finding.charts, 1))
    path = cfg.out_dir / f"{stem}.txt"
    path.write_text(finding.text() + captions + "\n", encoding="utf-8")
    for i, chart in enumerate(finding.charts, 1):
        (cfg.out_dir / f"{stem}_{i}.png").write_bytes(chart.png)
    log.info("Расследование записано в %s", path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prime.investigator", description="Агент-расследователь")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--incident", type=int, help="id инцидента в data/prime.db")
    what.add_argument("--date", type=date.fromisoformat, help="дата отчёта, где не прошли проверки данных")
    parser.add_argument("--out", choices=("telegram", "stdout", "file"), default="telegram")
    parser.add_argument("--force", action="store_true", help="расследовать заново, даже если вывод уже есть")
    parser.add_argument("--config", default="config.toml", help="путь к config.toml")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging(cfg.log_dir, cfg.log_level)
    secrets = load_secrets()
    store = storage.connect(cfg.db_path)
    run_id = None
    try:
        case = load_case(store, incident_id=args.incident, report_date=args.date)
        run_id = storage.start_investigation(store, case.subject, case.report_date, args.incident, force=args.force)
        if run_id is None:
            log.info("Расследование %s за %s уже есть, пропускаю", case.subject, case.report_date)
            return 0
        log.info("Расследование %s за %s: старт", case.subject, case.report_date)
        from prime.db import get_sources

        finding, facts = investigate(
            case, engine=get_sources(secrets.require_dsn(), secrets.clickhouse), store=store, db_path=cfg.db_path,
            llm=secrets.llm(), schema=cfg.schema, params=cfg.stages, log_dir=cfg.log_dir)
        # вывод сначала сохраняем: сбой Telegram не должен его потерять.
        # Без вывода модели расследование не закончено, его можно запустить ещё раз.
        storage.finish_investigation(store, run_id, "done" if finding.summary else "failed", finding.text(), facts)
        deliver(finding, case, out=args.out, cfg=cfg, secrets=secrets, investigation_id=run_id)
        log.info("Расследование %s за %s: готово, диаграмм %d", case.subject, case.report_date, len(finding.charts))
        return 0
    except ValueError as exc:
        log.error("Расследование: %s", exc)
        return 2
    except Exception as exc:
        log.exception("Расследование упало")
        if run_id is not None:
            storage.finish_investigation(store, run_id, "failed", f"Сбой: {type(exc).__name__}")
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())

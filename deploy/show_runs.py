"""Журнал автоматических запусков за последние N дней (для защиты).

    uv run python deploy/show_runs.py            # 7 дней
    uv run python deploy/show_runs.py --days 14

Показывает две вещи:
  * таблицу runs из data/prime.db: какая дата отчёта, когда, чем закончилась;
  * строки START / OK / FAIL / SKIP из logs/cron.log: сами срабатывания
    расписания, в том числе те, где обрабатывать было нечего.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Журнал запусков")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)

    try:
        with (PROJECT / "config.toml").open("rb") as f:
            cfg = tomllib.load(f)
    except OSError:
        cfg = {}
    db = PROJECT / cfg.get("storage", {}).get("path", "data/prime.db")
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat(timespec="seconds")

    print(f"Запуски из {db.relative_to(PROJECT)} с {since[:16]} UTC\n")
    if db.exists():
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = con.execute(
            "select started_at, finished_at, mode, report_date, status, coalesce(error, '') "
            "from runs where started_at >= ? order by id",
            (since,),
        ).fetchall()
        con.close()
        print(f"{'начало (UTC)':<20} {'режим':<6} {'дата отчёта':<12} {'итог':<8} ошибка")
        for started, _finished, mode, report_date, status, error in rows:
            print(f"{started[:19]:<20} {mode:<6} {report_date or '-':<12} {status:<8} {error[:60]}")
        print(f"\nВсего: {len(rows)}, успешных: {sum(r[4] == 'ok' for r in rows)}")
    else:
        print("База ещё не создана.")

    cron_log = PROJECT / "logs" / "cron.log"
    print(f"\nСрабатывания расписания из {cron_log.relative_to(PROJECT)}\n")
    if not cron_log.exists():
        print("Файла ещё нет: расписание не запускалось.")
        return 0
    border = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d %H:%M:%S")
    for line in cron_log.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split(" ", 4)
        if len(parts) >= 4 and parts[3] in {"START", "OK", "FAIL", "SKIP", "WARN"}:
            if f"{parts[0]} {parts[1]}" >= border:
                print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

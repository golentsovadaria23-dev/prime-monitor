"""Тестовая база для дашборда, пока настоящий конвейер не наполнил data/prime.db.

Схема берётся из prime.storage, если модуль уже есть, иначе из копии ниже
(она повторяет storage.SCHEMA). Значения выдуманные, но правдоподобные:
недельная сезонность, пара провалов проверок и несколько инцидентов.

    uv run python -m prime.dashboard.demo_db                      # data/prime-demo.db
    uv run python -m prime.dashboard.demo_db --out data/x.db --start 2026-03-01 --end 2026-05-31
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from prime.storage import SCHEMA  # type: ignore[import-not-found]
except ImportError:
    SCHEMA = """
create table if not exists external (
    source text not null, day text not null, payload text not null, fetched_at text not null,
    primary key (source, day)
);
create table if not exists metrics_daily (
    report_date text not null, name text not null,
    window text not null check (window in ('day', '7d')),
    dims text not null default '{}', value real,
    primary key (report_date, name, window, dims)
);
create table if not exists check_results (
    report_date text not null, check_id integer not null, name text not null,
    passed integer not null, day_level integer not null,
    message text not null default '', details text not null default '{}',
    metrics text not null default '[]',
    primary key (report_date, check_id)
);
create table if not exists incidents (
    id integer primary key, key text not null, metric text not null,
    opened_on text not null, closed_on text,
    status text not null check (status in ('open', 'closed')),
    reason text not null default ''
);
create table if not exists runs (
    id integer primary key, report_date text, mode text not null,
    started_at text not null, finished_at text,
    status text not null default 'running', error text
);
create table if not exists processed_days (
    report_date text primary key, processed_at text not null,
    run_id integer references runs (id), day_trusted integer not null
);
"""

CHECKS = [
    (1, "Даты по календарю", True, ()),
    (2, "День целиком", True, ()),
    (3, "Объём в норме", True, ()),
    (4, "Значения в допустимых границах", False, ("avg_payment",)),
    (5, "Цены тарифов", False, ("revenue", "avg_payment")),
    (6, "Повторные списания", False, ("payments", "revenue")),
    (7, "Сверка выручки", False, ("revenue",)),
]


def _dims(d: dict[str, str] | None = None) -> str:
    return json.dumps(d or {}, ensure_ascii=False, sort_keys=True)


def build(out: Path, start: date, end: date, seed: int = 7) -> Path:
    rnd = random.Random(seed)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    conn = sqlite3.connect(out)
    conn.executescript(SCHEMA)

    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    # Пара «плохих» дней: провал проверки уровня дня и провал проверки 6.
    bad_day = days[len(days) // 3]
    dup_day = days[2 * len(days) // 3]
    # Аномалия отмен в последней трети периода.
    spike = set(days[-12:-8])

    active = 52_000.0
    history: list[dict[str, float]] = []
    run_id = 0
    for d in days:
        data_day = d - timedelta(days=1)
        weekday = data_day.weekday()
        season = 1.12 if weekday in (5, 6) else 1.0
        new = rnd.gauss(420, 35) * season
        cancels = rnd.gauss(310, 30) * (2.1 if d in spike else 1.0)
        active += new - cancels
        payments = active / 30 * rnd.gauss(1.0, 0.03) * season
        avg = rnd.gauss(399, 6)
        failed = min(max(rnd.gauss(0.052, 0.006), 0.01), 0.2)
        revenue = payments * avg * (1 - failed)
        m = {
            "revenue": revenue,
            "payments": payments,
            "avg_payment": avg,
            "failed_share": failed,
            "active_subs": active,
            "new_subs": new,
            "cancels": cancels,
            "net_growth": new - cancels,
            "money_at_risk": payments * failed * avg * rnd.gauss(0.55, 0.05),
            "recovered_3d_share": rnd.gauss(0.46, 0.03),
        }
        history.append(m)
        week = history[-7:]
        churn = sum(h["cancels"] for h in week) / week[0]["active_subs"]

        rows = [(d.isoformat(), k, "day", _dims(), v) for k, v in m.items()]
        for k in ("revenue", "payments", "new_subs", "cancels", "money_at_risk"):
            rows.append((d.isoformat(), k, "7d", _dims(), sum(h[k] for h in week)))
        rows.append((d.isoformat(), "churn_7d", "7d", _dims(), churn))
        for method, share in (("card", 0.7), ("sbp", 0.2), ("wallet", 0.1)):
            f = failed * {"card": 1.0, "sbp": 0.6, "wallet": 1.7}[method] * rnd.gauss(1, 0.05)
            rows.append((d.isoformat(), "failed_share_by_method", "day", _dims({"method": method}), f))
        for channel, share in (("site", 0.55), ("app", 0.3), ("partner_telecom", 0.15)):
            rows.append((d.isoformat(), "new_subs", "day", _dims({"channel": channel}), new * share))

        # Факторный анализ: 7 дней против предыдущих 7 (если истории хватает).
        if len(history) >= 14:
            prev, cur = history[-14:-7], history[-7:]

            def factors(w: list[dict[str, float]]) -> dict[str, float]:
                subs = sum(h["active_subs"] for h in w) / len(w)
                pays = sum(h["payments"] * (1 - h["failed_share"]) for h in w)
                rev = sum(h["revenue"] for h in w)
                return {"active_subs": subs, "payments_per_sub": pays / subs, "avg_payment": rev / pays}

            fb, fc = factors(prev), factors(cur)
            base = fb["active_subs"] * fb["payments_per_sub"] * fb["avg_payment"]
            step1 = (fc["active_subs"] - fb["active_subs"]) * fb["payments_per_sub"] * fb["avg_payment"]
            step2 = fc["active_subs"] * (fc["payments_per_sub"] - fb["payments_per_sub"]) * fb["avg_payment"]
            step3 = fc["active_subs"] * fc["payments_per_sub"] * (fc["avg_payment"] - fb["avg_payment"])
            current = base + step1 + step2 + step3
            rows += [
                (d.isoformat(), "factor_base", "7d", _dims(), base),
                (d.isoformat(), "factor_current", "7d", _dims(), current),
            ]
            for name, c in (("active_subs", step1), ("payments_per_sub", step2), ("avg_payment", step3)):
                rows.append((d.isoformat(), "factor_contribution", "7d", _dims({"factor": name}), c))
            for name in fb:
                rows.append((d.isoformat(), "factor_value", "7d", _dims({"factor": name, "week": "base"}), fb[name]))
                rows.append((d.isoformat(), "factor_value", "7d", _dims({"factor": name, "week": "current"}), fc[name]))
        conn.executemany("insert into metrics_daily values (?, ?, ?, ?, ?)", rows)

        for cid, name, day_level, metrics in CHECKS:
            passed = not ((d == bad_day and cid == 2) or (d == dup_day and cid == 6))
            msg = ""
            if not passed:
                msg = "Нет данных за 03:00-05:00 UTC" if cid == 2 else "Найдено 14 повторных списаний"
            conn.execute(
                "insert into check_results values (?, ?, ?, ?, ?, ?, ?, ?)",
                (d.isoformat(), cid, name, int(passed), int(day_level), msg, "{}", json.dumps(list(metrics))),
            )

        run_id += 1
        started = datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=6)
        failed_run = d == days[len(days) // 2]
        conn.execute(
            "insert into runs values (?, ?, ?, ?, ?, ?, ?)",
            (run_id, d.isoformat(), "next", started.isoformat(timespec="seconds"),
             (started + timedelta(seconds=rnd.randint(20, 90))).isoformat(timespec="seconds"),
             "failed" if failed_run else "ok",
             "OperationalError: connection timed out" if failed_run else None),
        )
        if failed_run:  # повторный успешный запуск через час
            run_id += 1
            conn.execute(
                "insert into runs values (?, ?, ?, ?, ?, ?, ?)",
                (run_id, d.isoformat(), "date", (started + timedelta(hours=1)).isoformat(timespec="seconds"),
                 (started + timedelta(hours=1, seconds=50)).isoformat(timespec="seconds"), "ok", None),
            )
        conn.execute(
            "insert into processed_days values (?, ?, ?, ?)",
            (d.isoformat(), started.isoformat(timespec="seconds"), run_id, int(d != bad_day)),
        )

        rate = 21.0 if d < date(2026, 4, 25) else 20.0
        conn.execute(
            "insert into external values (?, ?, ?, ?)",
            ("cbr_key_rate", d.isoformat(), json.dumps({"value": rate}), started.isoformat()),
        )
        dtype = "выходной" if data_day.weekday() >= 5 else "рабочий"
        conn.execute(
            "insert into external values (?, ?, ?, ?)",
            ("calendar", data_day.isoformat(), json.dumps({"day_type": dtype}, ensure_ascii=False), started.isoformat()),
        )

    spike_days = sorted(spike)
    incidents = [
        ("cancels_above_norm", "cancels", spike_days[0], spike_days[-1] + timedelta(days=1),
         "Отмены выше нормы: медиана + 3·MAD по дню недели"),
        ("failed_share_above_norm", "failed_share", days[len(days) // 4], days[len(days) // 4] + timedelta(days=2),
         "Доля неуспешных платежей выше нормы"),
        ("revenue_below_norm", "revenue", days[-3], None, "Выручка ниже нормы для этого дня недели"),
    ]
    for key, metric, opened, closed, reason in incidents:
        conn.execute(
            "insert into incidents (key, metric, opened_on, closed_on, status, reason) values (?, ?, ?, ?, ?, ?)",
            (key, metric, opened.isoformat(), closed.isoformat() if closed else None,
             "closed" if closed else "open", reason),
        )
    conn.commit()
    conn.close()
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=Path("data/prime-demo.db"))
    p.add_argument("--start", type=date.fromisoformat, default=date(2026, 3, 1))
    p.add_argument("--end", type=date.fromisoformat, default=date(2026, 8, 31))
    a = p.parse_args()
    print(f"Тестовая база: {build(a.out, a.start, a.end)}")


if __name__ == "__main__":
    main()

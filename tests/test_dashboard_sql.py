"""Запросы dash_*.sql на маленькой базе SQLite: границы периода и пустые значения."""

import re

import pytest
from sqlalchemy import create_engine, text

from prime.db import fetch_all, fetch_one, load_sql


def at(day: int, hour: int = 0) -> str:
    """Момент августа 2026 строкой: в SQLite даты сравниваются как текст."""
    return f"2026-08-{day:02d} {hour:02d}:00:00"


START, END = at(17), at(24)
WEEK = {"start": START, "end": END}


@pytest.fixture
def conn():
    with create_engine("sqlite://").connect() as c:
        c.execute(text("create table subscriptions (subscription_id, owner_client_id, tariff_id, started_at, ended_at, is_trial)"))
        c.execute(text("create table payments (subscription_id, amount, status, payment_method, paid_at)"))
        c.execute(text("create table clients (client_id, acquisition_channel, registered_at)"))
        yield c


def add_sub(conn, sid, started_at, ended_at=None, trial=False):
    conn.execute(text("insert into subscriptions values (:i, 1, 1, :s, :e, :t)"),
                 {"i": sid, "s": started_at, "e": ended_at, "t": trial})


def add_payment(conn, sid, paid_at, status="success", amount=299):
    conn.execute(text("insert into payments values (:i, :a, :st, 'card', :p)"),
                 {"i": sid, "a": amount, "st": status, "p": paid_at})


def paid_subs(conn) -> int:
    return fetch_one(conn, "dash_paid_subs", WEEK, "main")["paid_subs"]


def test_payer_groups_use_first_success_not_trial_flag(conn):
    add_sub(conn, 1, at(1), trial=True)              # пробная, уже заплатила
    add_payment(conn, 1, at(10))
    add_sub(conn, 2, at(1), trial=True)              # пробная, списание не прошло
    add_payment(conn, 2, at(10), status="failed")
    add_sub(conn, 3, at(1))                          # не пробная, оплатит после END
    add_payment(conn, 3, at(25))
    add_sub(conn, 4, at(1), at(20), trial=True)      # ушла в пробный период
    add_sub(conn, 5, at(1), at(21), trial=True)      # заплатила и ушла
    add_payment(conn, 5, at(20))
    active = {r["payer"]: r["n"] for r in fetch_all(conn, "subs_active_by_payer", {"at": END}, "main")}
    gone = {r["payer"]: r["n"] for r in fetch_all(conn, "subs_cancels_by_payer", WEEK, "main")}
    assert active == {"платящие": 1, "пробные": 1, "без оплаты": 1}
    assert gone == {"платящие": 1, "пробные": 1}


@pytest.mark.parametrize("ended_at, expected", [
    (None, 1),
    (at(21), 0),       # оплатил в понедельник, закончилась в пятницу
    (at(23, 23), 0),
    (END, 1),          # отмена ровно в END относится к следующему периоду
    (at(28), 1),       # на конец периода ещё активна
])
def test_paid_subs_active_at_period_end(conn, ended_at, expected):
    add_sub(conn, 1, at(1), ended_at)
    add_payment(conn, 1, at(17, 12))
    assert paid_subs(conn) == expected
    # Без комментариев: в них есть «:at», SQLite считает его лишним параметром.
    sql = re.sub(r"--.*", "", load_sql("subs_active", "main"))
    active = conn.execute(text(sql), {"at": END}).scalar()
    assert active == expected  # граница активности та же, что у метрики 4


def test_paid_subs_needs_success_in_window_and_counts_once(conn):
    for sid in range(1, 5):
        add_sub(conn, sid, at(1))
    add_payment(conn, 1, at(18))
    add_payment(conn, 1, at(19))            # вторая оплата той же подписки
    add_payment(conn, 2, at(18), "failed")
    add_payment(conn, 3, at(16, 23))        # до окна
    add_payment(conn, 4, END)               # уже следующий период
    assert paid_subs(conn) == 1


def test_dq_null_amount_is_not_counted_as_positive(conn):
    add_sub(conn, 1, at(1))
    for amount in (299, 0, -5, None):
        add_payment(conn, 1, at(18), amount=amount)
    rows = {r["rule"]: (r["checked"], r["failed"])
            for r in fetch_all(conn, "dash_dq", WEEK, "main") if r["field"] == "amount"}
    assert rows == {"not null": (4, 1), "> 0": (3, 2)}

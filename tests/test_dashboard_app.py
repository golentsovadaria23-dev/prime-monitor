"""Дашборд целиком на тестовой базе: праздники на графике и разрез без данных о сессиях.

Нужна группа dashboard (streamlit, plotly), без неё тесты пропускаются.
"""

import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("plotly")
testing = pytest.importorskip("streamlit.testing.v1")

from prime.dashboard import demo_db  # noqa: E402

APP = Path(demo_db.__file__).with_name("app.py")


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "demo.db"
    monkeypatch.setattr(sys, "argv", ["demo_db", "--out", str(path), "--start", "2026-04-20", "--end", "2026-05-12"])
    demo_db.main()
    monkeypatch.setenv("PRIME_DB", str(path))
    monkeypatch.setenv("PRIME_DASHBOARD_PASSWORD", "")
    return path


def run_app():
    app = testing.AppTest.from_file(str(APP), default_timeout=60).run()
    assert not app.exception
    return app


def test_holidays_are_marked_on_report_date(db):
    app = run_app()
    page = " ".join(m.value for m in app.markdown)
    assert "янтарная рамка: праздник" in page and "02.05" in page  # 1 мая описывает отчёт за 2 мая
    shapes = [s for c in app.get("plotly_chart") for s in json.loads(c.proto.spec).get("layout", {}).get("shapes", [])]
    amber = {s["x0"][:10] for s in shapes if s.get("fillcolor") == "#f59e0b"}
    assert "2026-05-01" in amber and "2026-04-30" not in amber  # полоса 02.05 начинается 01.05 в полдень


def test_blocked_usage_split_is_explained(db):
    with sqlite3.connect(db) as conn:
        conn.execute("update metrics_daily set value = null where dims like '%\"usage\"%'")
    conn.close()
    app = run_app()
    assert any("проверка 10" in c.value for c in app.caption)
    assert date(2026, 5, 12).strftime("%d.%m.%Y") in " ".join(c.value for c in app.caption)

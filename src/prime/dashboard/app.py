"""Дашборд мониторинга ПРАЙМ.

Читает только локальную базу data/prime.db (её пишет `prime report`),
в базу ПРАЙМ не ходит и ничего не записывает: база открывается на чтение.

    uv sync --group dashboard
    uv run streamlit run src/prime/dashboard/app.py
    PRIME_DB=data/prime-demo.db uv run streamlit run src/prime/dashboard/app.py   # на тестовой базе
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

DEFAULT_DB = os.environ.get("PRIME_DB", "data/prime.db")

METRICS = {
    "revenue": ("Выручка", "₽"),
    "payments": ("Платежи", "шт."),
    "avg_payment": ("Средний чек", "₽"),
    "failed_share": ("Доля неуспешных платежей", "%"),
    "active_subs": ("Активные подписки", "шт."),
    "new_subs": ("Новые подписки", "шт."),
    "cancels": ("Отмены", "шт."),
    "net_growth": ("Чистый прирост", "шт."),
    "churn_7d": ("Отток за 7 дней", "%"),
    "money_at_risk": ("Деньги под угрозой", "₽"),
    "recovered_3d_share": ("Доля восстановленных за 3 дня", "%"),
    "failed_share_by_method": ("Доля неуспешных по способу оплаты", "%"),
}
SHARE_METRICS = {name for name, (_, unit) in METRICS.items() if unit == "%"}
SERVICE_METRICS = {"factor_base", "factor_current", "factor_contribution", "factor_value"}
FACTORS = {
    "active_subs": "Активные подписки",
    "payments_per_sub": "Платежей на подписку",
    "avg_payment": "Средний чек",
}
RUN_STATUS = {"ok": "✅ ok", "failed": "❌ сбой", "skipped": "⏭ пропущен", "running": "⏳ идёт"}


def label(name: str) -> str:
    return METRICS.get(name, (name, ""))[0]


# ---------------------------------------------------------------- чтение базы


def connect(path: str) -> sqlite3.Connection:
    """Открыть базу только на чтение: дашборд не должен мешать конвейеру."""
    return sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)


@st.cache_data(show_spinner=False)
def query(path: str, mtime: float, sql: str, params: tuple = ()) -> pd.DataFrame:
    """Запрос к базе. mtime в ключе кэша: после нового запуска данные перечитаются."""
    with connect(path) as conn:
        return pd.read_sql_query(sql, conn, params=params)


def db_mtime(path: str) -> float:
    """Время изменения базы с учётом WAL-файла, куда SQLite пишет сначала."""
    p = Path(path)
    wal = p.with_name(p.name + "-wal")
    return max(p.stat().st_mtime, wal.stat().st_mtime if wal.exists() else 0.0)


def parse_dims(s: str) -> str:
    """'{"method": "card"}' -> 'card'; пустой разрез -> 'итог'."""
    d = json.loads(s or "{}")
    return ", ".join(str(v) for v in d.values()) or "итог"


# ---------------------------------------------------------------- страница


st.set_page_config(page_title="Мониторинг ПРАЙМ", page_icon="📈", layout="wide")
st.title("Мониторинг подписки ПРАЙМ")

with st.sidebar:
    st.header("Данные")
    db_path = st.text_input("Файл базы", DEFAULT_DB, help="Локальная база, которую пишет `prime report`.")
    if not Path(db_path).exists():
        st.error(f"Файл `{db_path}` не найден.")
        st.markdown(
            "Запустите обработку дня (`uv run prime report --date ...`) "
            "или соберите тестовую базу:\n\n"
            "```bash\nuv run python -m prime.dashboard.demo_db\n```\n"
            "и укажите здесь `data/prime-demo.db`."
        )
        st.stop()

mtime = db_mtime(db_path)


def q(sql: str, params: tuple = ()) -> pd.DataFrame:
    return query(db_path, mtime, sql, params)


try:
    bounds = q("select min(report_date) as lo, max(report_date) as hi from metrics_daily")
except Exception as e:  # noqa: BLE001 - показываем человеку, а не падаем
    st.error(f"Не получилось прочитать базу: {e}")
    st.stop()

if bounds.empty or bounds.loc[0, "lo"] is None:
    st.info("В базе пока нет посчитанных дней. Запустите `uv run prime report`.")
    st.stop()

first_day = date.fromisoformat(bounds.loc[0, "lo"])
last_day = date.fromisoformat(bounds.loc[0, "hi"])

with st.sidebar:
    st.header("Период")
    st.caption("Даты отчёта. Отчёт за дату описывает предыдущие сутки (UTC).")
    default_start = max(first_day, last_day - timedelta(days=60))
    period = st.date_input(
        "Даты отчёта",
        value=(default_start, last_day),
        min_value=first_day,
        max_value=last_day,
        format="DD.MM.YYYY",
    )
    if not isinstance(period, tuple) or len(period) != 2:
        st.info("Выберите начало и конец периода.")
        st.stop()
    start, end = period
    st.caption(f"В базе: {first_day:%d.%m.%Y} - {last_day:%d.%m.%Y}")
    if st.button("Перечитать базу"):
        st.cache_data.clear()
        st.rerun()

p = (start.isoformat(), end.isoformat())

# ---------------------------------------------------------------- сводка сверху

last_processed = q(
    "select report_date, day_trusted from processed_days order by report_date desc limit 1"
)
open_inc = q("select count(*) as n from incidents where status = 'open'")
last_run = q("select report_date, status, started_at from runs order by id desc limit 1")
failed_checks = q(
    "select count(*) as n from check_results where passed = 0 and report_date between ? and ?", p
)

c1, c2, c3, c4 = st.columns(4)
if not last_processed.empty:
    lp = last_processed.iloc[0]
    c1.metric(
        "Последний обработанный день",
        f"{date.fromisoformat(lp['report_date']):%d.%m.%Y}",
        "данные достоверны" if lp["day_trusted"] else "день недостоверен",
        delta_color="normal" if lp["day_trusted"] else "inverse",
    )
else:
    c1.metric("Последний обработанный день", "нет")
c2.metric("Открытые инциденты", int(open_inc.loc[0, "n"]))
if not last_run.empty:
    lr = last_run.iloc[0]
    c3.metric("Последний запуск", RUN_STATUS.get(lr["status"], lr["status"]), lr["started_at"][:16].replace("T", " "),
              delta_color="off")
c4.metric("Проваленных проверок за период", int(failed_checks.loc[0, "n"]))

tab_metrics, tab_checks, tab_inc, tab_factor, tab_runs, tab_ext = st.tabs(
    ["📈 Метрики", "🧪 Проверки качества", "🚨 Аномалии и инциденты", "🧮 Факторный анализ",
     "🗂 Журнал запусков", "🌐 Внешние данные"]
)

# ---------------------------------------------------------------- метрики

with tab_metrics:
    metrics = q(
        """select report_date, name, "window" as win, dims, value from metrics_daily
           where report_date between ? and ?""",
        p,
    )
    metrics = metrics[~metrics["name"].isin(SERVICE_METRICS)]
    if metrics.empty:
        st.info("За выбранный период метрик нет.")
    else:
        metrics["report_date"] = pd.to_datetime(metrics["report_date"])
        metrics["разрез"] = metrics["dims"].map(parse_dims)

        left, right = st.columns([3, 1])
        available = [m for m in METRICS if m in set(metrics["name"])] + sorted(
            set(metrics["name"]) - set(METRICS)
        )
        chosen = left.multiselect(
            "Метрики",
            available,
            default=[m for m in ("revenue", "failed_share", "active_subs", "cancels") if m in available],
            format_func=label,
        )
        win = right.radio("Окно", ["day", "7d"], format_func={"day": "день", "7d": "7 дней"}.get, horizontal=True)
        show_inc = right.checkbox("Отметить инциденты", value=True)

        incidents_all = q("select metric, opened_on, closed_on, status from incidents")

        cols = st.columns(2)
        for i, name in enumerate(chosen):
            df = metrics[(metrics["name"] == name) & (metrics["win"] == win)].sort_values("report_date")
            if df.empty:
                df = metrics[metrics["name"] == name].sort_values("report_date")
                note = " (есть только окно «" + ("7 дней" if win == "day" else "день") + "»)"
            else:
                note = ""
            if df.empty:
                continue
            title, unit = METRICS.get(name, (name, ""))
            values = df["value"] * (100 if name in SHARE_METRICS else 1)
            fig = px.line(
                df.assign(value=values),
                x="report_date",
                y="value",
                color="разрез" if df["разрез"].nunique() > 1 else None,
                markers=len(df) <= 45,
                labels={"report_date": "дата отчёта", "value": unit, "разрез": "разрез"},
            )
            if show_inc:
                for _, inc in incidents_all[incidents_all["metric"] == name].iterrows():
                    x0 = pd.Timestamp(inc["opened_on"])
                    x1 = pd.Timestamp(end) if pd.isna(inc["closed_on"]) else pd.Timestamp(inc["closed_on"])
                    if x1 < pd.Timestamp(start) or x0 > pd.Timestamp(end):
                        continue
                    fig.add_vrect(x0=x0, x1=x1, fillcolor="red", opacity=0.12, line_width=0)
            fig.update_layout(title=title + note, height=320, margin=dict(l=10, r=10, t=50, b=10),
                              legend=dict(orientation="h", y=-0.25))
            cols[i % 2].plotly_chart(fig, width="stretch")

        with st.expander("Таблица значений"):
            table = metrics[metrics["name"].isin(chosen) & (metrics["win"] == win)].copy()
            table["метрика"] = table["name"].map(label)
            wide = table.pivot_table(index="report_date", columns=["метрика", "разрез"], values="value")
            st.dataframe(wide.sort_index(ascending=False), width="stretch")

# ---------------------------------------------------------------- проверки

with tab_checks:
    checks = q(
        """select report_date, check_id, name, passed, day_level, message, metrics
           from check_results where report_date between ? and ? order by report_date, check_id""",
        p,
    )
    if checks.empty:
        st.info("За выбранный период проверок нет.")
    else:
        trusted = q("select report_date, day_trusted from processed_days where report_date between ? and ?", p)
        n_days = trusted["report_date"].nunique()
        n_bad = int((trusted["day_trusted"] == 0).sum())
        a, b, c = st.columns(3)
        a.metric("Дней в периоде", n_days)
        b.metric("Недостоверных дней", n_bad, help="Провалена хотя бы одна проверка 1-3: бизнес-алёрты за день не запускались.")
        c.metric("Доля проверок пройдено", f"{checks['passed'].mean():.1%}")

        checks["проверка"] = checks["check_id"].astype(str) + ". " + checks["name"]
        grid = checks.pivot_table(index="проверка", columns="report_date", values="passed", aggfunc="min")
        fig = px.imshow(
            grid,
            color_continuous_scale=[[0, "#d64545"], [1, "#3fa96b"]],
            zmin=0,
            zmax=1,
            aspect="auto",
            labels={"x": "дата отчёта", "y": "", "color": "пройдена"},
        )
        fig.update_coloraxes(showscale=False)
        fig.update_layout(height=60 + 40 * len(grid), margin=dict(l=10, r=10, t=10, b=10))
        st.plotly_chart(fig, width="stretch")
        st.caption("Зелёный: пройдена, красный: провалена. Проверки 1-3 уровня дня, 4-7 касаются отдельных метрик.")

        failed = checks[checks["passed"] == 0].copy()
        st.subheader("Проваленные проверки")
        if failed.empty:
            st.success("За период все проверки пройдены.")
        else:
            failed["уровень"] = failed["day_level"].map({1: "день недостоверен", 0: "метрики"})
            failed["под вопросом"] = failed["metrics"].map(lambda s: ", ".join(label(m) for m in json.loads(s or "[]")))
            st.dataframe(
                failed[["report_date", "проверка", "уровень", "message", "под вопросом"]]
                .rename(columns={"report_date": "дата отчёта", "message": "сообщение"})
                .sort_values("дата отчёта", ascending=False),
                width="stretch",
                hide_index=True,
            )

# ---------------------------------------------------------------- инциденты

with tab_inc:
    inc = q(
        """select id, key, metric, opened_on, closed_on, status, reason from incidents
           where opened_on <= ? and (closed_on is null or closed_on >= ?)
           order by opened_on desc""",
        (end.isoformat(), start.isoformat()),
    )
    if inc.empty:
        st.success("За выбранный период инцидентов не было.")
    else:
        only_open = st.toggle("Только открытые", value=False)
        if only_open:
            inc = inc[inc["status"] == "open"]
        inc["метрика"] = inc["metric"].map(label)
        inc["начало"] = pd.to_datetime(inc["opened_on"])
        inc["конец"] = pd.to_datetime(inc["closed_on"]).fillna(pd.Timestamp(last_day) + pd.Timedelta(days=1))
        inc["длительность, дн."] = (inc["конец"] - inc["начало"]).dt.days
        inc["статус"] = inc["status"].map({"open": "🔴 открыт", "closed": "🟢 закрыт"})

        if not inc.empty:
            fig = px.timeline(
                inc, x_start="начало", x_end="конец", y="метрика", color="статус",
                hover_data={"reason": True, "key": True},
                color_discrete_map={"🔴 открыт": "#d64545", "🟢 закрыт": "#3fa96b"},
            )
            fig.update_yaxes(autorange="reversed", title="")
            fig.update_layout(height=120 + 40 * inc["метрика"].nunique(), margin=dict(l=10, r=10, t=10, b=10))
            st.plotly_chart(fig, width="stretch")

            st.dataframe(
                inc[["статус", "метрика", "opened_on", "closed_on", "длительность, дн.", "reason", "key"]].rename(
                    columns={"opened_on": "открыт", "closed_on": "закрыт", "reason": "причина", "key": "ключ"}
                ),
                width="stretch",
                hide_index=True,
            )
        st.caption("Один инцидент = одно сообщение в Telegram: пока он открыт, повторных предупреждений нет.")

# ---------------------------------------------------------------- факторный анализ

with tab_factor:
    st.caption(
        "Выручка за 7 дней против предыдущих 7, метод цепных подстановок: "
        "выручка = активные подписки × платежей на подписку × средний чек."
    )
    factor = q(
        """select report_date, name, dims, value from metrics_daily
           where name in ('factor_base', 'factor_current', 'factor_contribution', 'factor_value')
             and report_date between ? and ?""",
        p,
    )
    if factor.empty:
        st.info("За выбранный период факторного анализа нет (нужно не меньше 14 дней истории).")
    else:
        dates = sorted(factor["report_date"].unique(), reverse=True)
        chosen_date = st.selectbox(
            "Дата отчёта", dates, format_func=lambda d: f"{date.fromisoformat(d):%d.%m.%Y}"
        )
        f = factor[factor["report_date"] == chosen_date].copy()
        f["dims"] = f["dims"].map(lambda s: json.loads(s or "{}"))
        base = f.loc[f["name"] == "factor_base", "value"].iloc[0]
        current = f.loc[f["name"] == "factor_current", "value"].iloc[0]
        steps = f[f["name"] == "factor_contribution"].copy()
        steps["factor"] = steps["dims"].map(lambda d: d.get("factor"))
        order = {k: i for i, k in enumerate(FACTORS)}
        steps = steps.sort_values("factor", key=lambda s: s.map(lambda x: order.get(x, 99)))

        d = date.fromisoformat(chosen_date)
        week_cur = f"{d - timedelta(days=7):%d.%m}-{d - timedelta(days=1):%d.%m}"
        week_base = f"{d - timedelta(days=14):%d.%m}-{d - timedelta(days=8):%d.%m}"

        fig = go.Figure(
            go.Waterfall(
                measure=["absolute"] + ["relative"] * len(steps) + ["total"],
                x=[f"Неделя {week_base}"] + [FACTORS.get(x, x) for x in steps["factor"]] + [f"Неделя {week_cur}"],
                y=[base, *steps["value"], current],
                text=[f"{base:,.0f}"] + [f"{v:+,.0f}" for v in steps["value"]] + [f"{current:,.0f}"],
                textposition="outside",
                increasing={"marker": {"color": "#3fa96b"}},
                decreasing={"marker": {"color": "#d64545"}},
                totals={"marker": {"color": "#4a6fa5"}},
                connector={"line": {"color": "#999"}},
            )
        )
        lo = min(base, current, base + steps["value"].cumsum().min())
        hi = max(base, current, base + steps["value"].cumsum().max())
        pad = (hi - lo) * 0.6 or abs(base) * 0.05
        fig.update_yaxes(range=[lo - pad, hi + pad], title="₽", separatethousands=True)
        fig.update_layout(height=430, margin=dict(l=10, r=10, t=30, b=10), showlegend=False)
        st.plotly_chart(fig, width="stretch")

        delta = current - base
        st.markdown(
            f"Выручка изменилась на **{delta:+,.0f} ₽** ({delta / base:+.1%}). ".replace(",", " ")
            + "Сумма вкладов факторов равна изменению выручки."
        )

        vals = f[f["name"] == "factor_value"].copy()
        if not vals.empty:
            vals["фактор"] = vals["dims"].map(lambda d: FACTORS.get(d.get("factor"), d.get("factor")))
            vals["неделя"] = vals["dims"].map(lambda d: {"base": week_base, "current": week_cur}.get(d.get("week")))
            t = vals.pivot_table(index="фактор", columns="неделя", values="value")[[week_base, week_cur]]
            t["изменение"] = t[week_cur] / t[week_base] - 1
            st.dataframe(
                t.style.format({week_base: "{:,.2f}", week_cur: "{:,.2f}", "изменение": "{:+.1%}"}),
                width="stretch",
            )

# ---------------------------------------------------------------- журнал запусков

with tab_runs:
    runs = q(
        """select id, report_date, mode, started_at, finished_at, status, error from runs
           where date(started_at) between ? and ? or report_date between ? and ?
           order by id desc""",
        p + p,
    )
    if runs.empty:
        st.info("За период запусков не было.")
    else:
        started = pd.to_datetime(runs["started_at"], utc=True, format="ISO8601")
        finished = pd.to_datetime(runs["finished_at"], utc=True, format="ISO8601")
        runs["длительность, с"] = (finished - started).dt.total_seconds().round()
        runs["статус"] = runs["status"].map(lambda s: RUN_STATUS.get(s, s))
        counts = runs["status"].value_counts()
        cols = st.columns(4)
        for col, s in zip(cols, ["ok", "failed", "skipped", "running"]):
            col.metric(RUN_STATUS[s], int(counts.get(s, 0)))
        st.dataframe(
            runs[["id", "статус", "report_date", "mode", "started_at", "длительность, с", "error"]].rename(
                columns={"report_date": "дата отчёта", "mode": "режим", "started_at": "начало (UTC)", "error": "ошибка"}
            ),
            width="stretch",
            hide_index=True,
        )

        processed = q("select report_date from processed_days where report_date between ? and ?", p)
        expected = pd.date_range(start, end).strftime("%Y-%m-%d")
        missing = sorted(set(expected) - set(processed["report_date"]))
        if missing:
            st.warning(
                f"Не обработано дней в периоде: {len(missing)}. Первые: "
                + ", ".join(date.fromisoformat(m).strftime("%d.%m") for m in missing[:10])
            )
        else:
            st.success("Все дни периода обработаны.")

# ---------------------------------------------------------------- внешние данные

with tab_ext:
    ext = q(
        "select source, day, payload from external where day between ? and ? order by day",
        (start.isoformat(), end.isoformat()),
    )
    if ext.empty:
        st.info("За период ответов внешних API нет.")
    else:
        ext["payload"] = ext["payload"].map(json.loads)
        ext["day"] = pd.to_datetime(ext["day"])

        rate = ext[ext["source"] == "cbr_key_rate"].copy()
        if not rate.empty:
            rate["ставка"] = rate["payload"].map(lambda x: x.get("value") if isinstance(x, dict) else x)
            fig = px.line(rate, x="day", y="ставка", line_shape="hv", labels={"day": "дата", "ставка": "%"})
            fig.update_layout(title="Ключевая ставка ЦБ", height=300, margin=dict(l=10, r=10, t=50, b=10))
            st.plotly_chart(fig, width="stretch")

        cal = ext[ext["source"] == "calendar"].copy()
        if not cal.empty:
            cal["тип дня"] = cal["payload"].map(lambda x: x.get("day_type") if isinstance(x, dict) else x)
            st.markdown("**Тип дня по производственному календарю**")
            st.dataframe(
                cal["тип дня"].value_counts().rename_axis("тип дня").reset_index(name="дней"),
                hide_index=True,
            )

        with st.expander("Сырые ответы"):
            st.dataframe(ext, width="stretch", hide_index=True)

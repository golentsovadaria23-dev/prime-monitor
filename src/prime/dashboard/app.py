"""Дашборд мониторинга PRIME.

Читает только локальную базу data/prime.db (её каждое утро пишет `prime report`),
в базу ПРАЙМ не ходит и ничего не записывает: база открывается на чтение.
Какие агрегаты он ждёт в metrics_daily, описано в docs/dashboard.md.

    uv sync --group dashboard
    uv run streamlit run src/prime/dashboard/app.py
    PRIME_DB=data/prime-demo.db uv run streamlit run src/prime/dashboard/app.py   # на тестовой базе

Для доступа из сети задайте пароль в .env: PRIME_DASHBOARD_PASSWORD=...
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import sqlite3
from datetime import date, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True))
DEFAULT_DB = os.environ.get("PRIME_DB", "data/prime.db")
PASSWORD = os.environ.get("PRIME_DASHBOARD_PASSWORD", "")
LOG_PATH = Path(os.environ.get("PRIME_DASHBOARD_LOG", "logs/dashboard.log"))


def _access_log() -> logging.Logger:
    """Журнал входов в logs/dashboard.log: успешные входы и неверные пароли.

    Сам пароль не пишется. Streamlit перезапускает скрипт на каждое действие,
    поэтому обработчик добавляется один раз на процесс.
    """
    logger = logging.getLogger("prime.dashboard.access")
    if not logger.handlers:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def _client() -> str:
    """Адрес посетителя, если Streamlit его знает. За NAT VirtualBox это 10.0.2.2."""
    try:
        return str(st.context.ip_address or "неизвестен")
    except Exception:  # старый Streamlit без st.context.ip_address
        return "неизвестен"

# ---------------------------------------------------------------- справочники

NAMES = {
    "revenue": "Выручка",
    "payments": "Успешные платежи",
    "avg_payment": "Средний платёж",
    "failed_share": "Доля отказов",
    "active_subs": "Активные подписки",
    "new_subs": "Новые подписки",
    "cancels": "Отмены",
    "net_growth": "Чистый прирост",
    "churn_7d": "Отток за 7 дней",
    "money_at_risk": "Деньги под угрозой",
    "recovered_3d_share": "Восстановлено за 3 дня",
    "paid_subs_7d": "Подписки с оплатой за 7 дней",
    "marketing_spend": "Маркетинговый расход",
}
MONEY = {"revenue", "avg_payment", "money_at_risk", "marketing_spend", "lifetime_revenue_avg"}
SHARES = {"failed_share", "churn_7d", "recovered_3d_share"}
LOWER_IS_BETTER = {"failed_share", "money_at_risk", "cancels", "churn_7d"}
CHANNELS = {
    "organic": "Органика",
    "performance": "Перформанс",
    "partner_telecom": "Партнёр-телеком",
    "social": "Соцсети",
    "crm": "CRM",
    "referral": "Рефералы",
    "без канала": "Без канала",
}
FACTORS = {"active_subs": "Активные подписки", "payments_per_sub": "Платежей на подписку", "avg_payment": "Средний платёж"}
STAGES = {"first": "Первая оплата", "repeat": "Последующие оплаты"}
USAGE = ["до 60 мин", "60-300 мин", "от 300 мин"]
LIFETIME = ["до 30 дн.", "30-90 дн.", "от 90 дн."]
CHECK_NAMES = {
    1: "Даты по календарю", 2: "День целиком", 3: "Объём в норме", 4: "Значения в границах",
    5: "Цены тарифов", 6: "Повторные списания", 7: "Сверка выручки",
    8: "Дубли payment_id", 9: "Связи таблиц",
}
DQ_TABLES = {"payments": "Платежи", "subscriptions": "Подписки", "clients": "Клиенты и привлечение",
             "service_usage": "Использование сервисов"}
MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь",
          "Октябрь", "Ноябрь", "Декабрь"]

BLUE, TEAL, AMBER, GREEN, RED, VIOLET = "#2375cc", "#32a89d", "#eea34f", "#13856a", "#c64952", "#7656bf"
TIER_COLORS = [BLUE, TEAL, AMBER, VIOLET]
TABS = ["Динамика", "Качество данных", "Аномалии", "Факторный анализ", "Срок жизни подписки",
        "Внешний контекст", "Журнал запусков"]

# ---------------------------------------------------------------- форматирование


def num(v: float | None, digits: int = 0) -> str:
    if v is None or pd.isna(v):
        return "—"
    s = f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")
    return s


def fmt(v: float | None, name: str) -> str:
    if v is None or pd.isna(v):
        return "—"
    if name in SHARES:
        return num(v * 100, 1) + "%"
    if name in MONEY:
        return num(v) + " ₽"
    return num(v)


def ddmm(d: date | str | pd.Timestamp) -> str:
    return pd.Timestamp(d).strftime("%d.%m")


def esc(s: object) -> str:
    return html.escape(str(s))


def channel(s: str) -> str:
    return CHANNELS.get(s, s)


# ---------------------------------------------------------------- стиль

CSS = """
<style>
:root{--text:#242b3a;--muted:#596478;--line:#e1e6ef;--side:#19253a;--accent:#116bc1}
html,body,[class*="css"],.stApp{font-family:Manrope,"Segoe UI",Arial,sans-serif;color:var(--text)}
.block-container{max-width:1530px;padding-top:2.2rem}
[data-testid="stHeader"]{background:transparent}
[data-testid="stSidebar"]{background:var(--side)}
[data-testid="stSidebar"] *{color:#eff4fd}
[data-testid="stSidebar"] .brand{font-size:21px;font-weight:800;letter-spacing:-.04em;margin:0 0 18px 4px}
[data-testid="stSidebar"] .brand span{margin-left:4px;color:#c3cee0;font-size:11px;letter-spacing:.12em}
[data-testid="stSidebar"] [role="radiogroup"]{gap:2px}
[data-testid="stSidebar"] [role="radiogroup"] label{width:100%;padding:8px 10px;border-radius:8px;margin:0}
[data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:first-child{display:none}
[data-testid="stSidebar"] [data-testid="stRadioOption"][data-selected="true"]{background:#40516b;font-weight:650}
[data-testid="stSidebar"] [role="radiogroup"] label:hover{background:#2c3b52}
[data-testid="stSidebar"] input{background:#2c3b52 !important;color:#eff4fd !important;-webkit-text-fill-color:#eff4fd !important;color-scheme:dark}
[data-testid="stSidebar"] input::-webkit-datetime-edit{color:#eff4fd}
[data-testid="stSidebar"] [data-testid="stDateInputField"]{background:#2c3b52 !important;border-color:#51627a !important}
[data-testid="stSidebar"] [data-baseweb="input"],[data-testid="stSidebar"] [data-baseweb="base-input"]{background:#2c3b52 !important;border-color:#51627a !important}
[data-testid="stSidebar"] button{background:#2c3b52;border:1px solid #51627a}
[data-testid="stSidebar"] hr{border-color:#405069}
h1.title{margin:0;font-size:clamp(34px,4vw,50px);font-weight:760;letter-spacing:-.045em;line-height:1.15}
.head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.muted{color:var(--muted)}.period{color:var(--muted);margin:7px 0 22px;font-size:14px}
.demo{background:#eef3fa;border:1px solid var(--line);border-radius:8px;padding:4px 9px;color:var(--muted);font-size:13px}
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:15px;margin-bottom:26px}
.kpi{border:1px solid #dcdfe6;border-radius:8px;padding:15px 0 0;overflow:hidden;background:#fff}
.kpi .l,.kpi .v,.kpi .c{display:block;margin:0 14px}
.kpi .l{font-size:14px;color:#444d5c}.kpi .v{font-size:clamp(22px,2.4vw,34px);line-height:1.28;letter-spacing:-.035em;margin-top:3px;white-space:nowrap;font-weight:700}
.kpi .c{width:fit-content;margin-top:5px;border-radius:20px;padding:2px 8px;font-size:12px;background:#eef2f8;color:#48576e}
.kpi .c.good{background:#e8f7ef;color:#116349}.kpi .c.bad{background:#fcebed;color:#a42e40}
.kpi svg{display:block;width:100%;height:67px;margin-top:9px}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(172px,1fr));gap:10px;margin-bottom:18px}
.card{border:1px solid var(--line);border-radius:8px;padding:16px;color:var(--muted);font-size:14px;background:#fff}
.card b{display:block;margin-top:8px;color:var(--text);font-size:25px;letter-spacing:-.035em}
.card small{display:block;color:var(--muted);margin-top:5px}
.box{border:1px solid var(--line);border-radius:8px;padding:15px 15px 4px;margin-bottom:14px}
.box h2,.sec{margin:0 0 6px;font-size:19px;font-weight:700;letter-spacing:-.02em}
.legend{display:flex;justify-content:center;flex-wrap:wrap;gap:10px;font-size:12px;color:var(--muted);margin:6px 0 8px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px}
.funnel-step{margin:10px 0}.funnel-step>div:first-child{display:flex;justify-content:space-between;gap:8px;font-size:13px}
.bar{height:13px;background:#edf2f9;border-radius:4px;overflow:hidden}.bar span{display:block;background:#2375cc;height:100%}
table.t{width:100%;border-collapse:collapse;text-align:left;font-size:14px}
table.t td,table.t th{padding:8px 9px;border-bottom:1px solid var(--line)}table.t th{background:#f4f6fa;font-weight:650}
table.heat td{text-align:center}
.rate{display:flex;align-items:center;gap:8px;min-width:140px}.meter{height:8px;border-radius:4px;background:#edf0f5;flex:1;overflow:hidden}.meter i{height:100%;display:block}
details.q{border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:12px 0}details.q summary{cursor:pointer;font-size:15px;padding:4px 0}
.gallery h3{font-size:17px;text-align:center;margin:0 0 12px}
.tiles{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px}
.tiles div{border-radius:4px;padding:6px 2px;font-size:12px;text-align:center;color:#19253a}
.cols{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px;height:200px;border-bottom:1px solid var(--line)}
.col{display:grid;grid-template-rows:1fr auto;gap:5px;font-size:11px;color:var(--muted);text-align:center}
.pair{display:flex;align-items:end;justify-content:center;gap:2px}.pair span{width:37%;border-radius:3px 3px 0 0}
.ranking{display:grid;gap:10px;padding-top:6px}.rank{display:grid;grid-template-columns:42px minmax(12px,1fr) auto;gap:6px;align-items:center;font-size:12px}
.rank span:nth-child(2){height:17px;border-radius:3px;background:#147bcc}
.missing{border:1px dashed #cdd5e1;border-radius:8px;padding:14px;color:var(--muted);font-size:14px;margin-bottom:14px}
@media(max-width:1080px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
"""


def show(markup: str) -> None:
    st.markdown(markup, unsafe_allow_html=True)


def missing(what: str, names: str) -> None:
    show(f'<div class="missing"><b>{esc(what)}</b>: в базе пока нет метрик {esc(names)} (см. docs/dashboard.md).</div>')


def legend(items: list[tuple[str, str]]) -> str:
    return '<p class="legend">' + "".join(f'<span><i style="background:{c}"></i>{esc(n)}</span>' for n, c in items) + "</p>"


def style(fig: go.Figure, height: int = 260) -> go.Figure:
    fig.update_layout(
        template="plotly_white", height=height, margin=dict(l=8, r=8, t=8, b=8), showlegend=False,
        font=dict(family="Manrope, Segoe UI, Arial", size=12, color="#596478"),
        separators=", ", hoverlabel=dict(font_size=12), bargap=0.25,
    )
    fig.update_xaxes(showgrid=False, tickformat="%d.%m")
    fig.update_yaxes(gridcolor="#eef1f6", separatethousands=True)
    return fig


def chart(fig: go.Figure, height: int = 260) -> None:
    st.plotly_chart(style(fig, height), width="stretch", config={"displayModeBar": False})


# ---------------------------------------------------------------- доступ

st.set_page_config(page_title="Мониторинг PRIME", page_icon="📈", layout="wide")
show(CSS)

if PASSWORD and not st.session_state.get("auth"):
    st.markdown("### Мониторинг PRIME")
    pwd = st.text_input("Пароль", type="password")
    if pwd:
        if hmac.compare_digest(pwd.encode(), PASSWORD.encode()):
            st.session_state["auth"] = True
            _access_log().info("вход в дашборд, адрес %s", _client())
            st.rerun()
        if st.session_state.get("last_bad") != pwd:  # одна запись на попытку, не на каждую перерисовку
            st.session_state["last_bad"] = pwd
            _access_log().warning("неверный пароль, адрес %s", _client())
        st.error("Неверный пароль.")
    st.stop()

if not PASSWORD and not st.session_state.get("logged_open"):
    st.session_state["logged_open"] = True
    _access_log().warning("дашборд открыт без пароля (PRIME_DASHBOARD_PASSWORD пуст), адрес %s", _client())

# ---------------------------------------------------------------- чтение базы


def connect(path: str) -> sqlite3.Connection:
    """Открыть базу только на чтение: дашборд не должен мешать конвейеру."""
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


@st.cache_data(show_spinner=False)
def query(path: str, mtime: float, sql: str, params: tuple = ()) -> pd.DataFrame:
    """Запрос к базе. mtime в ключе кэша: после нового запуска данные перечитаются."""
    with connect(path) as conn:
        return pd.read_sql_query(sql, conn, params=params)


@st.cache_data(show_spinner=False)
def load_metrics(path: str, mtime: float) -> pd.DataFrame:
    with connect(path) as conn:
        df = pd.read_sql_query('select report_date, name, "window" as win, dims, value from metrics_daily', conn)
    df["report_date"] = pd.to_datetime(df["report_date"])
    return df


def db_mtime(path: str) -> float:
    p = Path(path)
    wal = p.with_name(p.name + "-wal")
    return max(p.stat().st_mtime, wal.stat().st_mtime if wal.exists() else 0.0)


db_path = DEFAULT_DB
if not Path(db_path).exists():
    st.error(f"Файл базы `{db_path}` не найден.")
    st.markdown("Запустите `uv run prime report --date ...` или соберите тестовую базу: "
                "`uv run python -m prime.dashboard.demo_db` и `PRIME_DB=data/prime-demo.db`.")
    st.stop()

mtime = db_mtime(db_path)


def q(sql: str, params: tuple = ()) -> pd.DataFrame:
    return query(db_path, mtime, sql, params)


M = load_metrics(db_path, mtime)
if M.empty:
    st.info("В базе пока нет посчитанных дней. Запустите `uv run prime report`.")
    st.stop()
M_KEY = M["name"] + "|" + M["win"] + "|" + M["dims"]

HOLIDAY, WEEKEND = "#f59e0b", "#94a3b8"  # праздник янтарный, обычный выходной серый


def days_off() -> dict[pd.Timestamp, str]:
    """Дата отчёта -> «праздник» или «выходной» по производственному календарю.

    Календарь хранится по дням данных, а отчёт за D описывает сутки D-1,
    поэтому дату сдвигаем на день вперёд, как на графиках.
    """
    rows = q("select day, payload from external where source like '%calendar%'")
    out = {}
    for day, payload in zip(rows["day"], rows["payload"]):
        value = json.loads(payload)
        kind = value.get("day_type") if isinstance(value, dict) else value
        if kind in ("праздник", "выходной"):
            out[pd.Timestamp(day) + timedelta(days=1)] = kind
    return out


def series(name: str, win: str = "day", dims: dict | None = None) -> pd.Series:
    """Значения метрики по датам отчёта (весь период в базе)."""
    key = f"{name}|{win}|{json.dumps(dims or {}, ensure_ascii=False, sort_keys=True)}"
    s = M.loc[M_KEY == key, ["report_date", "value"]].set_index("report_date")["value"].sort_index()
    return s


def split(name: str, win: str, dim: str) -> pd.DataFrame:
    """Разрез метрики по одному ключу dims: строки даты, столбцы значения разреза."""
    sub = M[(M["name"] == name) & (M["win"] == win) & (M["dims"] != "{}")].copy()
    if sub.empty:
        return pd.DataFrame(index=pd.DatetimeIndex([]))
    parsed = sub["dims"].map(json.loads)
    sub = sub[parsed.map(lambda d: list(d) == [dim])]
    if sub.empty:
        return pd.DataFrame(index=pd.DatetimeIndex([]))
    sub["seg"] = sub["dims"].map(lambda s: json.loads(s)[dim])
    return sub.pivot_table(index="report_date", columns="seg", values="value", aggfunc="sum").sort_index()


def has(name: str) -> bool:
    return bool((M["name"] == name).any())


# ---------------------------------------------------------------- боковая панель

first_day = M["report_date"].min().date()
last_day = M["report_date"].max().date()
default_start = max(first_day, last_day - timedelta(days=27))

if "start" not in st.session_state:
    st.session_state["start"], st.session_state["end"] = default_start, last_day

with st.sidebar:
    show('<div class="brand">PRIME <span>MONITOR</span></div>')
    tab = st.radio("Разделы", TABS, label_visibility="collapsed")
    st.divider()
    st.markdown("**Период наблюдения**")
    st.caption("Даты отчёта. Отчёт за дату описывает предыдущие сутки (UTC).")
    st.date_input("С", key="start", min_value=first_day, max_value=last_day, format="DD.MM.YYYY")
    st.date_input("По", key="end", min_value=first_day, max_value=last_day, format="DD.MM.YYYY")

    def _reset() -> None:
        st.session_state["start"], st.session_state["end"] = default_start, last_day

    st.button("Сбросить период", on_click=_reset, width="stretch")
    st.caption(f"В базе: {first_day:%d.%m.%Y} - {last_day:%d.%m.%Y}")

start, end = st.session_state["start"], st.session_state["end"]
if start > end:
    start, end = end, start
T0, T1 = pd.Timestamp(start), pd.Timestamp(end)
P = (start.isoformat(), end.isoformat())


def in_period(s: pd.Series | pd.DataFrame) -> pd.Series | pd.DataFrame:
    return s[(s.index >= T0) & (s.index <= T1)]


def at(s: pd.Series, d: pd.Timestamp) -> float | None:
    return float(s[d]) if d in s.index and pd.notna(s[d]) else None


# ---------------------------------------------------------------- шапка и KPI

is_demo = "demo" in Path(db_path).name
show(
    '<div class="head"><div><h1 class="title">Мониторинг PRIME</h1>'
    '<p class="muted" style="margin:7px 0 0">Платежи, подписки и качество данных</p></div>'
    + ('<span class="demo">Демоданные</span>' if is_demo else "") + "</div>"
)
revenue = in_period(series("revenue"))
dates = revenue.index
D = dates.max() if len(dates) else None
show(
    f'<p class="period">Период наблюдения · {start:%d.%m.%Y} - {end:%d.%m.%Y} · '
    f'отчёт за дату описывает предыдущие сутки</p>' if D is not None else
    '<p class="period">За выбранный период данных нет</p>'
)


def sparkline(values: list[float], color: str, bars: bool = False) -> str:
    vals = [v for v in values if v is not None and not pd.isna(v)]
    if not vals:
        return '<svg viewBox="0 0 300 67"></svg>'
    lo, hi = min(vals), max(vals)
    n = len(vals)
    x = lambda i: 3 + i * 294 / max(1, n - 1)  # noqa: E731
    y = lambda v: 33 if hi == lo else 8 + (hi - v) * 46 / (hi - lo)  # noqa: E731
    if bars:
        step = 300 / n
        body = "".join(
            f'<rect x="{step * (i + .33):.1f}" y="{y(v):.1f}" width="{max(2, step / 3):.1f}" '
            f'height="{63 - y(v):.1f}" fill="{color}"/>' for i, v in enumerate(vals)
        )
    elif n == 1:
        body = f'<circle cx="150" cy="33" r="3" fill="{color}"/>'
    else:
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
        body = (f'<polygon points="{x(0):.1f},67 {pts} {x(n - 1):.1f},67" fill="{color}" opacity=".1"/>'
                f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2"/>')
    return f'<svg viewBox="0 0 300 67" preserveAspectRatio="none">{body}</svg>'


KPI = [("revenue", "day", "Выручка", "#19856d"), ("money_at_risk", "7d", "Деньги под угрозой · 7 дней", "#d88135"),
       ("active_subs", "day", "Активные подписки", "#187bc3"), ("failed_share", "day", "Доля отказов", "#d44456")]
cards = []
for name, win, label, color in KPI:
    s = in_period(series(name, win))
    # NULL: день недостоверен, цифра не публикуется
    value = s.iloc[-1] if len(s) and pd.notna(s.iloc[-1]) else None
    prev = s.iloc[-2] if len(s) > 1 and pd.notna(s.iloc[-2]) else None
    change, cls = "—", ""
    if value is not None and prev is not None:
        if name in SHARES:
            diff = (value - prev) * 100
            change = f"{diff:+.1f} п.п.".replace(".", ",")
        elif prev:
            diff = (value / prev - 1) * 100
            change = f"{diff:+.1f}%".replace(".", ",")
        else:
            diff = 0
        if round(diff, 1):
            cls = "good" if (diff > 0) != (name in LOWER_IS_BETTER) else "bad"
    cards.append(
        f'<div class="kpi"><span class="l">{esc(label)}</span><span class="v">{fmt(value, name)}</span>'
        f'<span class="c {cls}" title="К предыдущему дню">{change}</span>'
        f'{sparkline(list(s.values), color, bars=name == "active_subs")}</div>'
    )
show('<div class="kpis">' + "".join(cards) + "</div>")

if D is None:
    st.stop()
d_label = ddmm(D - timedelta(days=1))  # сутки, которые описывает последний отчёт

# ---------------------------------------------------------------- Динамика


def tab_dynamics() -> None:
    new = series("new_subs")
    cancels = series("cancels")
    spend = series("marketing_spend")
    life = series("lifetime_days_avg")
    alt = series("alt_days_hist")
    life_rev = series("lifetime_revenue_avg")
    paid7 = series("paid_subs_7d", "7d")
    rec = series("recovered_3d_share", "7d")
    risk = series("money_at_risk", "7d")
    active = series("active_subs")

    n_new, n_cancel, n_spend = at(new, D), at(cancels, D), at(spend, D)
    info = [("Новые за день", num(n_new),
             f"CAC за день · {num(n_spend / n_new)} ₽" if n_spend and n_new else "CAC: нет marketing_spend")]
    lt, hist = at(life, D), at(alt, D)
    info.append(("Ушли за день", num(n_cancel),
                 f"средний срок жизни {num(lt)} дн. · ALT по истории {num(hist)} дн." if lt and hist else
                 "срок жизни: нет lifetime_days_avg"))
    lr = at(life_rev, D)
    if lr is not None and n_cancel:
        before = life_rev[life_rev.index < D]
        w = cancels.reindex(before.index).fillna(0)
        base = (before * w).sum() / w.sum() if w.sum() else None
        note = f"{num(lr)} ₽ на клиента" + (f" · {(lr / base - 1) * 100:+.1f}% к среднему до этой даты".replace(".", ",") if base else "")
        info.append(("Выручка за жизнь ушедших", num(lr * n_cancel) + " ₽", note))
    else:
        info.append(("Выручка за жизнь ушедших", "—", "нет lifetime_revenue_avg"))
    info.append(("Текущие с оплатой за 7 дней", num(at(paid7, D)), f"активны на {d_label}: {num(at(active, D))}"))
    r = at(rec, D)
    info.append(("Отказы без повторной оплаты", "—" if r is None else num((1 - r) * 100, 1) + "%",
                 f"нет оплаты за 3 дня · под угрозой {fmt(at(risk, D), 'money_at_risk')}"))
    show('<div class="summary">' + "".join(
        f'<div class="card">{esc(a)}<b>{esc(b)}</b><small>{esc(c)}</small></div>' for a, b, c in info) + "</div>")

    left, right = st.columns(2)
    with left:
        with st.container(border=True):
            h, sel = st.columns([3, 2])
            h.markdown('<p class="sec">Платежи по тарифам</p>', unsafe_allow_html=True)
            mode = sel.selectbox("Показатель", ["revenue", "payments"], label_visibility="collapsed",
                                 format_func={"revenue": "Выручка", "payments": "Количество платежей"}.get)
            tiers = in_period(split(mode, "day", "tariff"))
            if tiers.empty:
                missing("Платежи по тарифам", f"{mode} с разрезом tariff")
            else:
                fig = go.Figure()
                for i, t in enumerate(tiers.columns):
                    fig.add_bar(x=tiers.index, y=tiers[t], name=t, marker_color=TIER_COLORS[i % 4],
                                hovertemplate="%{x|%d.%m} · " + esc(t) + " · %{y:,.0f}<extra></extra>")
                fig.update_layout(barmode="stack")
                chart(fig, 220)
                show(legend([(t, TIER_COLORS[i % 4]) for i, t in enumerate(tiers.columns)]))
    with right:
        with st.container(border=True):
            st.markdown('<p class="sec">Приток и отток по дням</p>', unsafe_allow_html=True)
            n, c = in_period(new), in_period(cancels)
            fig = go.Figure()
            fig.add_bar(x=n.index, y=n, name="Новые", marker_color=GREEN, hovertemplate="%{x|%d.%m} · новые %{y:,.0f}<extra></extra>")
            fig.add_bar(x=c.index, y=c, name="Ушли", marker_color=RED, hovertemplate="%{x|%d.%m} · ушли %{y:,.0f}<extra></extra>")
            fig.update_layout(barmode="group")
            chart(fig, 220)
            show(legend([("Новые", GREEN), ("Ушли", RED)]))

    with st.container(border=True):
        st.markdown('<p class="sec">Отток платящих и пробных</p>', unsafe_allow_html=True)
        churn = split("churn_7d", "7d", "payer")
        if churn.empty:
            missing("Отток платящих и пробных", "churn_7d с разрезом payer")
        else:
            cols = [split("active_subs", "day", "payer"), split("cancels", "day", "payer"),
                    split("cancels", "7d", "payer")]
            def cell(frame: pd.DataFrame, payer: str) -> str:
                return num(at(frame[payer], D) if payer in frame else None)
            show('<table class="t"><tr><th>Группа</th><th>Активны</th><th>Ушли за день</th><th>Ушли за 7 дней</th>'
                 '<th>Отток за 7 дней</th></tr>' + "".join(
                     f'<tr><th scope="row">{esc(p)}</th>' + "".join(f"<td>{cell(f, p)}</td>" for f in cols)
                     + f'<td>{fmt(at(churn[p], D) if p in churn else None, "churn_7d")}</td></tr>'
                     for p in ("платящие", "пробные", "без оплаты")) + "</table>")
            st.caption("Платящие: была хотя бы одна успешная оплата. Пробные: начали с пробного периода и ещё "
                       "не платили. Без оплаты: не пробные, первой успешной оплаты ещё не было.")
            fig = go.Figure()
            for p, color in (("платящие", BLUE), ("пробные", VIOLET)):
                if p in churn:
                    c = in_period(churn[p]) * 100
                    fig.add_scatter(x=c.index, y=c, name=p, mode="lines", line=dict(color=color, width=2),
                                    hovertemplate="%{x|%d.%m} · " + p + " %{y:.1f}%<extra></extra>")
            chart(fig, 190)
            show(legend([("Платящие, %", BLUE), ("Пробные, %", VIOLET)]))

    left, right = st.columns(2)
    with left:
        with st.container(border=True):
            st.markdown('<p class="sec">Воронка привлечения</p>', unsafe_allow_html=True)
            steps = [("Зарегистрировались", "funnel_registered"), ("Оформили подписку", "funnel_subscribed"),
                     ("Впервые оплатили", "funnel_first_paid")]
            vals = [at(series(k, "7d"), D) for _, k in steps]
            if any(v is None for v in vals) or not vals[0]:
                missing("Воронка", "funnel_registered, funnel_subscribed, funnel_first_paid")
            else:
                show(f'<p class="muted">Последние 7 дней по {d_label}</p>' + "".join(
                    f'<div class="funnel-step"><div><strong>{label}</strong><span>{num(v)}'
                    + (f" · {num(v / vals[i - 1] * 100, 1)}% от предыдущего" if i else "")
                    + f'</span></div><div class="bar"><span style="width:{100 * v / vals[0]:.1f}%"></span></div></div>'
                    for i, ((label, _), v) in enumerate(zip(steps, vals)))
                    + (f'<p class="muted">Из зарегистрированных начали пробный период: {num(trial)}</p>'
                       if (trial := at(series("funnel_trial", "7d"), D)) is not None else "<br>"))
    with right:
        with st.container(border=True):
            st.markdown('<p class="sec">Стоимость привлечения · CAC</p>', unsafe_allow_html=True)
            week = [D - timedelta(days=i) for i in range(6, -1, -1)]
            sp, nw = spend.reindex(week), new.reindex(week)
            if sp.isna().all():
                missing("CAC", "marketing_spend")
            else:
                cac = sp / nw
                show(f'<p class="muted">Последние 7 дней по {d_label} · средний взвешенный '
                     f'<strong>{num(sp.sum() / nw.sum())} ₽</strong></p>')
                fig = go.Figure(go.Bar(x=cac.index, y=cac, marker_color=VIOLET,
                                       hovertemplate="%{x|%d.%m} · CAC %{y:,.0f} ₽<extra></extra>"))
                chart(fig, 190)
                by_ch = split("marketing_spend", "day", "channel")
                new_ch = split("new_subs", "day", "channel")
                if not by_ch.empty and not new_ch.empty:
                    idx = [d for d in week if d in by_ch.index]
                    cac_ch = (by_ch.loc[idx].sum() / new_ch.reindex(idx).sum()).dropna().sort_values()
                    with st.expander("CAC по каналам за 7 дней"):
                        show('<table class="t"><tr><th>Канал</th><th>CAC</th></tr>' + "".join(
                            f"<tr><td>{esc(channel(k))}</td><td>{num(v)} ₽</td></tr>" for k, v in cac_ch.items()) + "</table>")

    with st.container(border=True):
        st.markdown('<p class="sec">Отток по каналу и использованию</p>', unsafe_allow_html=True)
        sub = M[(M["name"] == "cancels") & (M["win"] == "day") & (M["dims"].str.contains('"usage"'))]
        sub = sub[(sub["report_date"] >= T0) & (sub["report_date"] <= T1)]
        # NULL ставит quality.py, если за день нет сессий (проверка 10)
        hidden = sorted(set(sub.loc[sub["value"].isna(), "report_date"]))
        sub = sub.dropna(subset=["value"])
        if hidden:
            st.caption("Не показаны отчёты за " + ", ".join(f"{pd.Timestamp(d):%d.%m.%Y}" for d in hidden)
                       + ": нет данных об использовании сервисов (проверка 10).")
        if sub.empty and not hidden:
            missing("Отток по каналу и использованию", "cancels с разрезом channel и usage")
        elif not sub.empty:
            d = sub["dims"].map(json.loads)
            sub = sub.assign(ch=d.map(lambda x: x.get("channel")), us=d.map(lambda x: x.get("usage")))
            grid = sub.pivot_table(index="ch", columns="us", values="value", aggfunc="sum").fillna(0)
            grid = grid[[u for u in USAGE if u in grid.columns]]
            mx = max(1.0, grid.values.max())
            show('<p class="muted">Число ушедших за период. Минуты использования сервисов за 30 дней до отмены. '
                 'Сегменты показывают, где сосредоточен отток, и дают гипотезы для проверки.</p>'
                 '<table class="t heat"><tr><th>Канал</th>' + "".join(f"<th>{esc(u)}</th>" for u in grid.columns) + "</tr>"
                 + "".join(f'<tr><th scope="row">{esc(channel(ch))}</th>' + "".join(
                     f'<td style="background:rgba(38,120,199,{v / mx * .32:.3f})">{num(v)}</td>' for v in row)
                     + "</tr>" for ch, row in grid.iterrows()) + "</table><br>")

    with st.container(border=True):
        h, sel = st.columns([3, 2])
        h.markdown('<p class="sec">Детализация по датам</p>', unsafe_allow_html=True)
        options = [k for k in NAMES if not series(k, "day").empty or not series(k, "7d").empty]
        metric = sel.selectbox("Показатель", options, format_func=NAMES.get, label_visibility="collapsed")
        s = series(metric, "day")
        if s.empty:
            s = series(metric, "7d")
        s = in_period(s) * (100 if metric in SHARES else 1)
        fig = go.Figure(go.Scatter(x=s.index, y=s, mode="lines+markers", line=dict(color="#116bc1", width=2),
                                   marker=dict(size=6), hovertemplate="%{x|%d.%m.%Y} · %{y:,.1f}<extra></extra>"))
        for d, kind in days_off().items():
            if T0 <= d <= T1:
                fig.add_vrect(x0=d - timedelta(hours=12), x1=d + timedelta(hours=12), layer="below", line_width=0,
                              fillcolor=HOLIDAY if kind == "праздник" else WEEKEND,
                              opacity=0.45 if kind == "праздник" else 0.18)
        inc = q("select metric, opened_on, closed_on from incidents where metric = ?", (metric,))
        for _, r in inc.iterrows():
            x0 = pd.Timestamp(r["opened_on"])
            x1 = T1 if pd.isna(r["closed_on"]) else pd.Timestamp(r["closed_on"])
            if x1 >= T0 and x0 <= T1:
                fig.add_vrect(x0=x0, x1=x1, fillcolor=RED, opacity=0.1, line_width=0)
        chart(fig, 280)
        show(legend([("Праздник", HOLIDAY), ("Выходной", WEEKEND), ("Открытый инцидент", RED)]))
        st.caption("Тип дня относится к суткам, которые описывает отчёт, то есть к дню перед датой на графике.")
        with st.expander("Значения по датам"):
            st.dataframe(pd.DataFrame({"дата отчёта": s.index.strftime("%d.%m.%Y"),
                                       NAMES[metric]: [fmt(v / (100 if metric in SHARES else 1), metric) for v in s]})
                         .iloc[::-1], hide_index=True, width="stretch")

    # Галерея
    rv = in_period(series("revenue"))
    last7 = rv.index[-7:]
    g1, g2, g3 = st.columns(3)
    palette = ["#a6d9fc", "#96d9d3", "#addb9d", "#f7d27a", "#ffc1a8"]
    lo, hi = rv.min(), rv.max()
    def tile(v: float) -> str:
        return "#e1e6ef" if pd.isna(v) else palette[min(4, int(5 * (v - lo) / max(1, hi - lo)))]

    off = days_off()

    def tile_mark(d: pd.Timestamp) -> str:
        return f";box-shadow:inset 0 0 0 3px {HOLIDAY}" if off.get(d) == "праздник" else ""

    with g1:
        show('<div class="gallery"><h3>Выручка по дням</h3><div class="tiles">' + "".join(
            f'<div style="background:{tile(v)}{tile_mark(i)}" '
            f'title="{ddmm(i)} · {fmt(v, "revenue")}{" · " + off[i] if i in off else ""}">{ddmm(i)}</div>' for i, v in rv.items())
            + '</div><p class="legend">Светлее: меньше выручки, теплее: больше, серый: нет достоверных данных, янтарная рамка: праздник</p></div>')
    with g2:
        nn, cc = new.reindex(last7), cancels.reindex(last7)
        mx = max(1.0, nn.max(), cc.max())
        show('<div class="gallery"><h3>Новые подписки и отмены</h3><div class="cols">' + "".join(
            f'<div class="col" title="{ddmm(i)} · новых {num(nn[i])}, отмен {num(cc[i])}"><div class="pair">'
            f'<span style="height:{(0 if pd.isna(nn[i]) else nn[i]) / mx * 100:.0f}%;background:#1da99d"></span>'
            f'<span style="height:{(0 if pd.isna(cc[i]) else cc[i]) / mx * 100:.0f}%;background:#f39472"></span></div>{ddmm(i)}</div>'
            for i in last7) + "</div>" + legend([("Новые", "#1da99d"), ("Отмены", "#f39472")]) + "</div>")
    with g3:
        top = rv.dropna().sort_values(ascending=False).head(5)
        show('<div class="gallery"><h3>Топ дней по выручке</h3><div class="ranking">' + "".join(
            f'<div class="rank"><span>{ddmm(i)}</span><span style="width:{v / hi * 100:.0f}%"></span>'
            f'<b>{fmt(v, "revenue")}</b></div>' for i, v in top.items()) + "</div></div>")


# ---------------------------------------------------------------- Качество данных


def meter(ok: float, total: float) -> str:
    if not total:
        return "—"
    rate = 100 * ok / total
    color = "#1b9176" if ok == total else "#d28932"
    return (f'<div class="rate"><span class="meter"><i style="width:{rate:.1f}%;background:{color}"></i></span>'
            f'<b>{num(rate, 2)}%</b></div>')


def tab_quality() -> None:
    show('<h2 class="sec" style="font-size:27px">Качество данных по источникам</h2>'
         '<p class="muted">Результаты проверок за выбранный период. Доля = прошли ÷ проверено.</p>')
    checks = q("select report_date, check_id, name, passed, day_level, message, "
               "json_extract(details, '$.status') as status from check_results "
               "where report_date between ? and ?", P)
    if checks.empty:
        missing("Проверки конвейера", "check_results")
    else:
        g = checks.groupby(["check_id", "name", "day_level"])["passed"].agg(["sum", "count"]).reset_index()
        trusted = q("select day_trusted from processed_days where report_date between ? and ?", P)
        bad = int((trusted["day_trusted"] == 0).sum())
        show(f'<details class="q" open><summary><strong>Проверки конвейера</strong> · {len(trusted)} дней · '
             f'{len(g)} проверок · недостоверных дней: {bad}</summary><table class="t"><tr><th>Проверка</th>'
             '<th>Уровень</th><th>Прошли / проверено дней</th><th>Доля прошедших</th></tr>' + "".join(
                 f'<tr><td>{r.check_id}. {esc(r["name"])}</td><td>{"день" if r.day_level else "метрики"}</td>'
                 f'<td>{int(r["sum"])} / {int(r["count"])}</td><td>{meter(r["sum"], r["count"])}</td></tr>'
                 for _, r in g.iterrows()) + "</table></details>")
        failed = checks[checks["passed"] == 0].sort_values("report_date", ascending=False)
        if not failed.empty:
            with st.expander(f"Проваленные проверки: {len(failed)}"):
                st.dataframe(failed[["report_date", "check_id", "name", "message"]].rename(columns={
                    "report_date": "дата отчёта", "check_id": "№", "name": "проверка", "message": "сообщение"}),
                    hide_index=True, width="stretch")

        notes = checks[checks["status"].isin(["warning", "skipped"])].sort_values("report_date", ascending=False)
        if not notes.empty:
            with st.expander(f"Пометки WARNING и SKIPPED: {len(notes)}"):
                st.caption("WARNING: есть странность, но данным верим. SKIPPED: проверить нечем. День они не бракуют.")
                st.dataframe(notes[["report_date", "status", "check_id", "name", "message"]].rename(columns={
                    "report_date": "дата отчёта", "status": "статус", "check_id": "№", "name": "проверка",
                    "message": "сообщение"}), hide_index=True, width="stretch")

    dq = M[M["name"].isin(["dq_checked", "dq_failed"]) & (M["report_date"] >= T0) & (M["report_date"] <= T1)]
    if dq.empty:
        missing("Полнота полей", "dq_checked и dq_failed")
        return
    d = dq["dims"].map(json.loads)
    dq = dq.assign(table=d.map(lambda x: x.get("table")), field=d.map(lambda x: x.get("field")),
                   rule=d.map(lambda x: x.get("rule")))
    agg = dq.pivot_table(index=["table", "field", "rule"], columns="name", values="value", aggfunc="sum").fillna(0)
    for table, part in agg.groupby(level=0, sort=False):
        rows = part.reset_index()
        total = rows["dq_checked"].max()
        show(f'<details class="q" open><summary><strong>{esc(DQ_TABLES.get(table, table))}</strong> · '
             f'{num(total)} строк · {len(rows)} проверок</summary><table class="t"><tr><th>Поле</th><th>Правило</th>'
             '<th>Прошли / проверено</th><th>Доля прошедших</th></tr>' + "".join(
                 f'<tr><td>{esc(r.field)}</td><td>{esc(r.rule)}</td>'
                 f'<td>{num(r.dq_checked - r.dq_failed)} / {num(r.dq_checked)}</td>'
                 f'<td>{meter(r.dq_checked - r.dq_failed, r.dq_checked)}</td></tr>' for r in rows.itertuples())
             + "</table></details>")


# ---------------------------------------------------------------- Аномалии


def tab_anomalies() -> None:
    show('<h2 class="sec" style="font-size:27px">Аномалии</h2>')
    kind = st.selectbox("Тип", ["Все", "Бизнес", "Качество данных"])
    inc = q("""select opened_on, closed_on, status, metric, reason, key from incidents
               where opened_on <= ? and (closed_on is null or closed_on >= ?)""", (P[1], P[0]))
    checks = q("""select report_date, check_id, name, message, day_level from check_results
                  where passed = 0 and report_date between ? and ?""", P)
    rows = [{"Дата": r.opened_on, "Тип": "Бизнес",
             "Событие": f"{NAMES.get(r.metric, r.metric)}: {'открыт' if r.status == 'open' else 'закрыт ' + ddmm(r.closed_on)}",
             "Что проверить": r.reason} for r in inc.itertuples()]
    rows += [{"Дата": r.report_date, "Тип": "Качество данных", "Событие": f"Проверка {r.check_id}. {r.name}",
              "Что проверить": r.message + (" День недостоверен, бизнес-алёрты не запускались." if r.day_level else "")}
             for r in checks.itertuples()]
    df = pd.DataFrame(rows, columns=["Дата", "Тип", "Событие", "Что проверить"])
    if kind != "Все":
        df = df[df["Тип"] == kind]
    if df.empty:
        st.success("За выбранный период аномалий нет.")
        return
    df = df.sort_values("Дата", ascending=False)
    df["Дата"] = pd.to_datetime(df["Дата"]).dt.strftime("%d.%m.%Y")
    st.dataframe(df, hide_index=True, width="stretch")
    if kind != "Качество данных" and not inc.empty:
        st.markdown('<p class="sec">Инциденты на шкале времени</p>', unsafe_allow_html=True)
        fig = go.Figure()
        for r in inc.itertuples():
            x0 = pd.Timestamp(r.opened_on)
            x1 = pd.Timestamp(r.closed_on) if r.closed_on else T1 + timedelta(days=1)
            fig.add_trace(go.Scatter(x=[x0, x1], y=[NAMES.get(r.metric, r.metric)] * 2, mode="lines",
                                     line=dict(color=RED if r.status == "open" else GREEN, width=14),
                                     hovertemplate=esc(r.reason) + "<extra></extra>"))
        chart(fig, 90 + 40 * inc["metric"].nunique())
        st.caption("Красный: инцидент открыт, зелёный: закрыт. Один инцидент = одно сообщение в Telegram.")


# ---------------------------------------------------------------- Факторный анализ


def waterfall(title: str, base_label: str, base: float, steps: list[tuple[str, float]], cur_label: str,
              current: float, money: bool) -> None:
    unit = " ₽" if money else ""
    fig = go.Figure(go.Waterfall(
        measure=["absolute"] + ["relative"] * len(steps) + ["total"],
        x=[base_label] + [s for s, _ in steps] + [cur_label],
        y=[base] + [v for _, v in steps] + [current],
        text=[num(base) + unit] + [("+" if v > 0 else "") + num(v) + unit for _, v in steps] + [num(current) + unit],
        textposition="outside", cliponaxis=False,
        increasing={"marker": {"color": "#19947b"}}, decreasing={"marker": {"color": "#c44953"}},
        totals={"marker": {"color": BLUE}}, connector={"line": {"color": "#c9d1de"}},
    ))
    levels = [base] + list(base + pd.Series([v for _, v in steps]).cumsum()) + [current]
    lo, hi = min(levels), max(levels)
    pad = (hi - lo) * 0.5 or abs(base) * 0.05 or 1
    fig.update_yaxes(range=[max(0, lo - pad * 2), hi + pad])
    fig.update_xaxes(tickformat=None)
    with st.container(border=True):
        st.markdown(f'<p class="sec">{esc(title)}</p>', unsafe_allow_html=True)
        chart(fig, 300)


def week_split(name: str, dim: str, d: pd.Timestamp) -> pd.Series | None:
    """Значения метрики за 7 дней по разрезу на дату отчёта d (из окна 7d или суммой дневных)."""
    w = split(name, "7d", dim)
    if not w.empty and d in w.index:
        return w.loc[d].dropna()
    w = split(name, "day", dim)
    days = [d - timedelta(days=i) for i in range(7)]
    if w.empty or not all(x in w.index for x in days):
        return None
    return w.loc[days].sum()


def tab_factor() -> None:
    show('<h2 class="sec" style="font-size:27px">Факторный анализ</h2>')
    a, b = st.columns(2)
    what = a.selectbox("Показатель", ["revenue", "cancels"],
                       format_func={"revenue": "Выручка", "cancels": "Отток · число ушедших"}.get)
    dates_ = sorted(in_period(series("revenue")).index, reverse=True)
    d = b.selectbox("Дата отчёта", dates_, format_func=lambda x: x.strftime("%d.%m.%Y"))
    prev = d - timedelta(days=7)
    wk_cur = f"{ddmm(d - timedelta(days=7))}-{ddmm(d - timedelta(days=1))}"
    wk_base = f"{ddmm(d - timedelta(days=14))}-{ddmm(d - timedelta(days=8))}"
    st.caption(f"Неделя {wk_cur} к неделе {wk_base}. Каждый разрез раскладывает одно и то же изменение.")

    money = what == "revenue"
    if money:
        f = M[(M["report_date"] == d) & M["name"].str.startswith("factor_")]
        base, cur = series("factor_base", "7d"), series("factor_current", "7d")
        if d in base.index:
            steps = f[f["name"] == "factor_contribution"]
            steps = sorted(((json.loads(r.dims).get("factor"), r.value) for r in steps.itertuples()),
                           key=lambda x: list(FACTORS).index(x[0]) if x[0] in FACTORS else 9)
            waterfall("Цепные подстановки: подписки × платежей на подписку × средний платёж",
                      "Прошлые 7 дней", base[d], [(FACTORS.get(k, k), v) for k, v in steps],
                      "Последние 7 дней", cur[d], True)
        else:
            missing("Цепные подстановки", "factor_* на эту дату (нужно 14 дней истории)")
        dims = [("Тариф", "tariff", str), ("Канал привлечения", "channel", channel),
                ("Этап жизненного цикла", "stage", lambda s: STAGES.get(s, s))]
    else:
        dims = [("Тариф", "tariff", str), ("Канал привлечения", "channel", channel),
                ("Срок жизни подписки", "lifetime", str)]

    for title, dim, label in dims:
        now, before = week_split(what, dim, d), week_split(what, dim, prev)
        if now is None or before is None:
            missing(f"Разрез «{title}»", f"{what} с разрезом {dim} за {wk_cur} и {wk_base}")
            continue
        segs = sorted(set(now.index) | set(before.index), key=lambda s: -abs(now.get(s, 0) - before.get(s, 0)))
        steps = [(label(s), now.get(s, 0) - before.get(s, 0)) for s in segs]
        waterfall(title, "Прошлые 7 дней", before.sum(), steps, "Последние 7 дней", now.sum(), money)


# ---------------------------------------------------------------- Срок жизни


def tab_lifetime() -> None:
    show('<h2 class="sec" style="font-size:27px">Средняя продолжительность жизни · ALT</h2>')
    life, alt, cancels = series("lifetime_days_avg"), series("alt_days_hist"), series("cancels")
    if life.empty or alt.empty:
        missing("Срок жизни подписки", "lifetime_days_avg и alt_days_hist")
        return
    life = life[life.index <= T1]
    df = pd.DataFrame({"life": life, "n": cancels.reindex(life.index).fillna(0)})
    df["month"] = (df.index - timedelta(days=1)).to_period("M")
    g = df.groupby("month").apply(lambda x: pd.Series({
        "alt": (x["life"] * x["n"]).sum() / x["n"].sum() if x["n"].sum() else x["life"].mean(),
        "n": x["n"].sum(), "last": x.index.max()}), include_groups=False).tail(6)
    g["hist"] = [alt.get(d) for d in g["last"]]
    labels = [MONTHS[m.month - 1] + (f" по {ddmm(r['last'] - timedelta(days=1))}" if m == g.index[-1] else "")
              for m, r in g.iterrows()]
    fig = go.Figure()
    fig.add_bar(x=labels, y=g["hist"], name="Среднее по истории", marker_color="#19947b",
                text=[num(v) for v in g["hist"]], textposition="outside")
    fig.add_bar(x=labels, y=g["alt"], name="Среднее месяца", marker_color="#c44953",
                text=[num(v) for v in g["alt"]], textposition="outside",
                customdata=g["n"], hovertemplate="%{x} · %{y:,.0f} дн. · завершили %{customdata:,.0f}<extra></extra>")
    fig.update_layout(barmode="group")
    fig.update_xaxes(tickformat=None)
    show('<p class="muted">По месяцу завершения подписки. Зелёный: среднее по всем завершённым подпискам, '
         'известным к концу месяца. Красный: среднее за сам месяц. Последний месяц показан по дату отчёта.</p>')
    chart(fig, 320)
    show(legend([("Среднее по истории, дни", "#19947b"), ("Среднее месяца, дни", "#c44953")]))
    st.dataframe(pd.DataFrame({"месяц": labels, "завершили": [num(v) for v in g["n"]],
                               "среднее месяца, дн.": [num(v) for v in g["alt"]],
                               "по истории, дн.": [num(v) for v in g["hist"]]}), hide_index=True, width="stretch")


# ---------------------------------------------------------------- Внешний контекст


def tab_external() -> None:
    show('<h2 class="sec" style="font-size:27px">Внешний контекст</h2>'
         '<p class="muted">Ключевая ставка Банка России и тип дня по производственному календарю.</p>')
    ext = q("select source, day, payload from external where day between ? and ? order by day",
            ((start - timedelta(days=1)).isoformat(), end.isoformat()))
    if ext.empty:
        missing("Внешние данные", "таблица external")
        return
    ext["payload"] = ext["payload"].map(json.loads)
    ext["day"] = pd.to_datetime(ext["day"])
    rate = ext[ext["source"].str.contains("rate")].copy()
    if not rate.empty:
        rate["v"] = rate["payload"].map(lambda x: x.get("value") if isinstance(x, dict) else x)
        with st.container(border=True):
            st.markdown('<p class="sec">Ключевая ставка ЦБ, %</p>', unsafe_allow_html=True)
            chart(go.Figure(go.Scatter(x=rate["day"], y=rate["v"], line_shape="hv", line=dict(color=BLUE, width=2),
                                       hovertemplate="%{x|%d.%m.%Y} · %{y}%<extra></extra>")), 240)
    cal = ext[ext["source"].str.contains("calendar")].copy()
    if not cal.empty:
        cal["t"] = cal["payload"].map(lambda x: x.get("day_type") if isinstance(x, dict) else x)
        rv = series("revenue")
        cal["revenue"] = [rv.get(d + timedelta(days=1)) for d in cal["day"]]
        g = cal.groupby("t").agg(дней=("t", "size"), выручка=("revenue", "mean"))
        show('<p class="sec">Выручка по типу дня</p><table class="t"><tr><th>Тип дня</th><th>Дней</th>'
             '<th>Средняя выручка за день</th></tr>' + "".join(
                 f"<tr><td>{esc(t)}</td><td>{int(r['дней'])}</td><td>{fmt(r['выручка'], 'revenue')}</td></tr>"
                 for t, r in g.iterrows()) + "</table>")


# ---------------------------------------------------------------- Журнал запусков


def tab_runs() -> None:
    show('<h2 class="sec" style="font-size:27px">Журнал запусков</h2>')
    runs = q("""select id, report_date, mode, started_at, finished_at, status, error from runs
                where date(started_at) between ? and ? or report_date between ? and ? order by id desc""", P + P)
    status = {"ok": "✅ ok", "failed": "❌ сбой", "skipped": "⏭ пропущен", "running": "⏳ идёт"}
    if runs.empty:
        st.info("За период запусков не было.")
    else:
        dur = (pd.to_datetime(runs["finished_at"], utc=True, format="ISO8601")
               - pd.to_datetime(runs["started_at"], utc=True, format="ISO8601")).dt.total_seconds()
        counts = runs["status"].value_counts()
        show('<div class="summary">' + "".join(
            f'<div class="card">{v}<b>{int(counts.get(k, 0))}</b></div>' for k, v in status.items()) + "</div>")
        st.dataframe(pd.DataFrame({
            "статус": runs["status"].map(lambda s: status.get(s, s)), "дата отчёта": runs["report_date"],
            "режим": runs["mode"], "начало (UTC)": runs["started_at"].str[:16].str.replace("T", " "),
            "длительность, с": dur.round(), "ошибка": runs["error"]}), hide_index=True, width="stretch")
    done = set(q("select report_date from processed_days where report_date between ? and ?", P)["report_date"])
    gaps = [d for d in pd.date_range(start, end).strftime("%Y-%m-%d") if d not in done]
    if gaps:
        st.warning(f"Не обработано дней: {len(gaps)}. Первые: " + ", ".join(ddmm(d) for d in gaps[:10]))
    else:
        st.success("Все дни периода обработаны.")


{
    "Динамика": tab_dynamics, "Качество данных": tab_quality, "Аномалии": tab_anomalies,
    "Факторный анализ": tab_factor, "Срок жизни подписки": tab_lifetime, "Внешний контекст": tab_external,
    "Журнал запусков": tab_runs,
}[tab]()

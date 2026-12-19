"""Диаграмма по запросу агента.

Что показать, агент решает сам: даёт запрос, вид диаграммы, оси и подпись.
Рисует код по строкам, которые вернула база, поэтому цифры на картинке
не могут разойтись с данными.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

KINDS = ("line", "bar", "barh")
MAX_POINTS = 400
MAX_BARS = 40
# порядок цветов фиксирован; после шестого ряда остальные складываются в «прочее»
COLORS = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")
OTHER = "#9a9a9a"
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"


class ChartError(ValueError):
    """Диаграмму построить нельзя. Текст уходит модели, чтобы она исправилась."""


@dataclass(frozen=True)
class Chart:
    png: bytes
    title: str
    caption: str


def _num(v: Any, col: str) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return float(v)
    raise ChartError(f"в колонке {col} не числа")


def _label(v: Any) -> str:
    if isinstance(v, datetime):
        return f"{v:%d.%m %H:%M}" if (v.hour or v.minute) else f"{v:%d.%m}"
    if isinstance(v, date):
        return f"{v:%d.%m}"
    if isinstance(v, str) and len(v) >= 10 and v[4:5] == "-" and v[7:8] == "-":
        try:  # даты из SQLite приходят строками
            return f"{date.fromisoformat(v[:10]):%d.%m}" + (f" {v[11:16]}" if len(v) >= 16 else "")
        except ValueError:
            return v
    if isinstance(v, Decimal) and v == v.to_integral_value():
        return str(int(v))
    return "нет" if v is None else str(v)


def fmt(v: float) -> str:
    a = abs(v)
    if a >= 1e6:
        s = f"{v / 1e6:.1f} млн"
    elif a >= 1e4:
        s = f"{v / 1e3:.0f} тыс."
    elif a >= 100 or v == int(v):
        s = f"{v:,.0f}".replace(",", " ")
    else:
        s = f"{v:.3g}"
    return s.replace(".", ",") if "тыс" not in s else s


def _series(cols: list[str], rows: list[tuple], x: str, y: list[str], series: str | None):
    """Подписи оси X и ряды: имя -> значения в порядке оси."""
    for c in [x, *y, *([series] if series else [])]:
        if c not in cols:
            raise ChartError(f"в результате запроса нет колонки {c}, есть: {', '.join(cols)}")
    ix = cols.index(x)
    keys = list(dict.fromkeys(r[ix] for r in rows))
    pos = {k: i for i, k in enumerate(keys)}
    data: dict[str, list[float | None]] = {}
    if series:
        if len(y) != 1:
            raise ChartError("с series нужна ровно одна колонка y")
        iy, js = cols.index(y[0]), cols.index(series)
        for r in rows:
            line = data.setdefault(_label(r[js]), [None] * len(keys))
            if line[pos[r[ix]]] is not None:
                raise ChartError("на одну точку пришлось несколько строк, сгруппируйте запрос")
            line[pos[r[ix]]] = _num(r[iy], y[0])
    else:
        if len(keys) != len(rows):
            raise ChartError(f"значения {x} повторяются: сгруппируйте запрос или задайте series")
        for c in y:
            iy = cols.index(c)
            data[c] = [_num(r[iy], c) for r in rows]
    return [_label(k) for k in keys], data


def _fold(data: dict[str, list[float | None]]) -> dict[str, list[float | None]]:
    if len(data) <= len(COLORS):
        return data
    ranked = sorted(data, key=lambda k: -sum(abs(v or 0) for v in data[k]))
    keep = set(ranked[: len(COLORS) - 1])
    out = {k: v for k, v in data.items() if k in keep}
    rest = [v for k, v in data.items() if k not in keep]
    out["прочее"] = [sum(v or 0 for v in vals) for vals in zip(*rest)]
    return out


def render(
    cols: list[str], rows: list[tuple], *, kind: str, x: str, y: list[str],
    series: str | None = None, title: str, caption: str, x_label: str = "", y_label: str = "",
    mark_x: str | None = None,
) -> Chart:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    if kind not in KINDS:
        raise ChartError(f"вид диаграммы должен быть одним из: {', '.join(KINDS)}")
    if not title.strip() or not caption.strip():
        raise ChartError("нужны title и caption с пояснением, как читать диаграмму")
    if not rows:
        raise ChartError("запрос вернул пустой результат, рисовать нечего")
    labels, data = _series(cols, rows, x, y, series)
    if len(labels) > (MAX_POINTS if kind == "line" else MAX_BARS):
        raise ChartError(f"слишком много точек ({len(labels)}): укрупните группировку или возьмите line")
    if not any(v is not None for vals in data.values() for v in vals):
        raise ChartError("все значения пустые")
    data = _fold(data)
    colors = {name: OTHER if name == "прочее" else COLORS[i] for i, name in enumerate(data)}
    n, many = len(labels), len(data) > 1

    fig, ax = plt.subplots(figsize=(7.6, max(4.4, 1.6 + 0.34 * n) if kind == "barh" else 4.6), dpi=170)
    pos = range(n)
    if kind == "line":
        for name, vals in data.items():
            ax.plot(pos, [float("nan") if v is None else v for v in vals], color=colors[name], linewidth=2,
                    label=name, marker="o" if n <= 31 else None, markersize=5)
    else:
        width = 0.8 / len(data)
        draw = ax.barh if kind == "barh" else ax.bar
        for i, (name, vals) in enumerate(data.items()):
            at = [p - 0.4 + width * (i + 0.5) for p in pos]
            bars = draw(at, [v or 0 for v in vals], width, color=colors[name], edgecolor="white",
                        linewidth=1.5, label=name)
            if n * len(data) <= 14:
                ax.bar_label(bars, labels=["" if v is None else fmt(v) for v in vals], padding=3, fontsize=9, color=INK)
    if mark_x and kind != "barh" and (_label(mark_x) in labels or mark_x in labels):
        at = labels.index(_label(mark_x)) if _label(mark_x) in labels else labels.index(mark_x)
        ax.axvline(at, color=INK2, linewidth=1, linestyle=(0, (3, 3)), zorder=0)

    value_axis, cat_axis = (ax.xaxis, ax.yaxis) if kind == "barh" else (ax.yaxis, ax.xaxis)
    step = max(1, -(-n // 12)) if kind != "barh" else 1
    ticks = list(range(0, n, step))
    cat_axis.set_ticks(ticks, [labels[i] if len(labels[i]) <= 28 else labels[i][:27] + "…" for i in ticks])
    if kind == "barh":
        ax.invert_yaxis()
    elif max(len(labels[i]) for i in ticks) > 6 and len(ticks) > 6:
        ax.tick_params(axis="x", rotation=35)
    value_axis.set_major_formatter(FuncFormatter(lambda v, _: fmt(v)))
    values = [v for vals in data.values() for v in vals if v is not None]
    if min(values) >= 0:
        (ax.set_xlim if kind == "barh" else ax.set_ylim)(0, (max(values) or 1) * 1.12)
    ax.grid(axis="x" if kind == "barh" else "y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(colors=INK2, labelsize=9, length=0)
    ax.set_xlabel(x_label, fontsize=9, color=INK2)
    ax.set_ylabel(y_label, fontsize=9, color=INK2)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(AXIS)
    if many:
        ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=min(3, len(data)), frameon=False,
                  fontsize=9, labelcolor=INK2, borderaxespad=0.2)
    title = title.strip()[:110]
    ax.set_title(title, loc="left", fontsize=12, color=INK, pad=12 + (18 * (-(-len(data) // 3)) if many else 0), wrap=True)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white", bbox_inches="tight", pad_inches=0.25, metadata={"Software": None})
    plt.close(fig)
    return Chart(buf.getvalue(), title, caption.strip()[:900])

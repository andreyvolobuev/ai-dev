"""Flow dashboards API (Grafana Infinity): «DM. Спринт» and «DM. Люди».

Built on the ``sprint_metrics`` rows; every number lives on one dashboard
only. How to read them: Confluence, DM › Про команду › Соглашения.

* ``/api/flow/kpi`` — the traffic light: metric, value with unit, norm, status.
* ``/api/flow/pipeline`` — promise, scope, volume and time per sprint.
* ``/api/flow/process/trend`` — review, retro and balance per sprint.
* ``/api/flow/list?kind=...`` — the issues/MRs behind a red light.
* ``/api/flow/people/norm`` — what each person usually closes and logs.
* ``/api/flow/people/transparency`` — time each person spent off the board.
* ``/api/flow/people/signals`` — who deviates from their own norm.
"""

from __future__ import annotations

import asyncio
import functools
import re
import statistics
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from virtual_dev.application.services.sprint_metrics import TEAM_LOGIN, UNASSIGNED_LOGIN
from virtual_dev.application.services.sprint_metrics_extra import work_days
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import SprintMetricsRow

HOURS_PER_SP = 6.0
HISTORY = 6  # closed sprints that make a "usual" value
STALE_DATA_HOURS = 2  # «Данные на» warns when the last collection is older
PERCENTILE_MIN_N = 5  # fewer items: a percentile tile is grey
VISIBLE_OK_PCT = 80  # «Время в задачах» norm: below it, hours-based metrics are not trusted


def next_sprint_sp(closed: list[list[dict[str, Any]]], nxt: dict[str, Any] | None) -> dict[str, float]:
    """SP to give each person in the next sprint: pace x available days + a stretch.

    Pace = SP closed (plan and additions) over the closed sprints / the person's
    available days in them (working days minus absences; a sprint where the
    person had no issues counts with the team's working days). The stretch is
    +0.5 SP under 5 SP and +1 SP from 5 SP, rounded to 0.5. Nothing for people
    who closed nothing.
    """
    if not nxt or not closed:
        return {}
    sp: dict[str, float] = {}
    days: dict[str, float] = {}
    team_days: list[int] = []
    for devs in closed:
        team = next((d for d in devs if d.get("assignee") == TEAM_LOGIN), {})
        team_days.append(int(team.get("work_days") or 0))
    logins = {str(d.get("assignee")) for devs in closed for d in devs} - {TEAM_LOGIN, UNASSIGNED_LOGIN}
    for login in logins:
        for devs, tdays in zip(closed, team_days, strict=True):
            d = next((x for x in devs if x.get("assignee") == login), None)
            if d is None:
                days[login] = days.get(login, 0.0) + tdays
                continue
            sp[login] = sp.get(login, 0.0) + (_num(d.get("done_sp")) or 0.0)
            avail = int(d.get("work_days") or tdays) - int(d.get("absent_days") or 0)
            days[login] = days.get(login, 0.0) + max(avail, 0)
    work = int(nxt.get("work_days") or 0)
    absent = nxt.get("absent") or {}
    out: dict[str, float] = {}
    for login in logins:
        if not sp.get(login) or not days.get(login):
            continue
        base = sp[login] / days[login] * max(work - int(absent.get(login) or 0), 0)
        if base <= 0:
            continue
        out[login] = round((base + (0.5 if base < 5 else 1.0)) * 2) / 2
    return out
OK, WATCH, BAD = 0, 1, 2
STATUS_TEXT = {OK: "норма", WATCH: "внимание", BAD: "плохо", None: "нет данных"}


# ------------------------------------------------------------------ helpers
def _short(name: str) -> str:
    return name.split(" (", 1)[0]


def of_total(row: dict[str, Any], total: Any) -> dict[str, Any]:
    """«58 из 120» instead of a bare count: the scale is visible (the number stays in ``num``)."""
    if row["num"] is not None and _num(total):
        row["value"] = f"{row['value']} из {_num(total):g}"
    return row


def _chart_label(row: SprintMetricsRow) -> str:
    """Sprint label on the trend charts: the running sprint is marked, its value is not final."""
    return f"{_short(row.name)} (идёт)" if row.state == "active" else _short(row.name)


def _team(row: SprintMetricsRow) -> dict[str, Any]:
    for d in row.developers_json or []:
        if d.get("assignee") == TEAM_LOGIN:
            return d
    return {}


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _pct(a: Any, b: Any) -> float | None:
    a, b = _num(a), _num(b)
    if a is None or not b:
        return None
    return round(100.0 * a / b, 1)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _q(values: list[float], q: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    pos = q * (len(vs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (pos - lo), 1)


def _fmt(v: Any, unit: str) -> str:
    n = _num(v)
    if n is None:
        return "-"
    if unit == "%":  # percents without tenths
        return f"{round(n):.0f}%"
    text = f"{n:.0f}" if n == int(n) else f"{n:.1f}"
    if unit == "×":
        return f"×{text}"
    if unit == "шт":  # counts go without a unit
        return text
    return f"{text} {unit}".strip()


def _status(value: Any, ok: Callable[[float], bool], watch: Callable[[float], bool]) -> int | None:
    v = _num(value)
    if v is None:
        return None
    if ok(v):
        return OK
    return WATCH if watch(v) else BAD


def _zero(v: Any) -> int | None:
    return _status(v, lambda x: x == 0, lambda x: x <= 2)


def _row(process: str, metric: str, value: Any, unit: str, norm: str, status: int | None,
         hint: str = "") -> dict[str, Any]:
    return {"process": process, "metric": metric, "value": _fmt(value, unit), "norm": norm,
            "status": status, "status_text": STATUS_TEXT.get(status), "hint": hint,
            "num": _num(value), "unit": unit}


BALANCE_NORM = (("bus", 50), ("sup", 30), ("tech", 20))  # the 50/30/20 rule, % of SP


def duty_by_person(proc: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per person on duty: shifts, alerts of their shifts, reaction in time, not taken,
    hanging, alerts they took themselves (any shift), requests answered within 4 hours."""
    al = proc.get("alerts") or {}
    req = (proc.get("requests") or {}).get("by_duty") or {}
    by = al.get("by_duty") or {}
    taken = al.get("taken_by") or {}
    shifts = al.get("shifts") or {}
    out = []
    for login in sorted(set(by) | set(shifts) | set(req)):
        d = by.get(login) or {}
        r = req.get(login) or {}
        out.append({
            "assignee": login,
            "shifts": shifts.get(login, 0),
            "alerts": d.get("alerts", 0),
            "in_time_pct": _pct(d.get("in_time"), d.get("judged")) if d.get("judged") else None,
            "not_taken": d.get("not_taken", 0),
            "hanging": d.get("hanging", 0),
            "taken": taken.get(login, 0),
            "requests_pct": _pct(r.get("in_time"), r.get("total")) if r.get("total") else None,
        })
    return out


def alert_tasks_tile(cur: Any, base: Baseline) -> dict[str, Any]:
    """«Задачи по алертам»: tasks open now (end of the chosen sprint), not above usual: the
    previous quarter's median, else the median of the last 6 closed sprints (one closed
    sprint = the previous one); nothing to compare with - grey."""
    v = _num(((cur.process_json or {}).get("alert_tasks") or {}).get("open")) if cur is not None else None
    key = "alert_tasks_open"
    status = base.status(v, key) if v is not None else None
    text = _fmt(v, "шт") if v is not None else "-"
    return {
        "chart": "Задачи по алертам", "metric": "Открыто сейчас", "name": "Открыто сейчас, шт",
        "value": v, "median": text, "last": text, "last_sprint": _short(cur.name) if cur is not None else "",
        "label": text, "arrow": NBSP, "arrow_status": GREY,
        "norm": (_norm_line(base.norm(key), None) if base.value(key) is not None
                 else (base.note(key) or "\u00a0")),
        "status": GREY if status is None else status,
    }


def balance_row(t: dict[str, Any]) -> dict[str, Any]:
    """«bus / sup / tech» shares of SP in one tile, coloured by the worst gap from 50/30/20."""
    shares = [_num(t.get(f"{k}_pct")) for k, _n in BALANCE_NORM]
    if any(v is None for v in shares):
        return _row("Планирование", "Баланс SP", None, "%", "50/30/20", None)
    gap = max(abs(v - n) for v, (_k, n) in zip(shares, BALANCE_NORM, strict=True))
    row = _row("Планирование", "Баланс SP (bus / sup / tech)", gap, "п.п.", "50/30/20",
               _status(gap, lambda x: x <= 10, lambda x: x <= 20),
               "Доли SP задач спринта с метками dmp-bus / dmp-sup / dmp-tech. Правило 50/30/20, "
               "отклонение каждой доли до 10 п.п. - норма")
    row["value"] = " / ".join(f"{round(v):.0f}" for v in shares)
    row["num_before"] = None  # three numbers: no single trend arrow
    return row


def balance_bars(t: dict[str, Any]) -> list[dict[str, Any]]:
    """«Баланс» as two 100% bars, fact and the 50/30/20 norm, segments in one order."""
    shares = {k: _num(t.get(f"{k}_pct")) for k, _n in BALANCE_NORM}
    if any(v is None for v in shares.values()):
        return []
    other = round(max(0.0, 100 - sum(v or 0 for v in shares.values())), 1)
    return [{"row": "Факт", **{k: v for k, v in shares.items()}, "other": other},
            {"row": "Норма", **{k: float(n) for k, n in BALANCE_NORM}, "other": 0.0}]


def challenge_row(ch: dict[str, Any]) -> dict[str, Any]:
    """Business issues of the quarter's challenge left open, against the burn-down line."""
    label, start, now, exp = ch.get("label"), ch.get("start") or 0, ch.get("open"), ch.get("expected")
    if now is None:
        row = _row("Бэклог", "Бизнес в бэклоге", None, "шт", "-", None,
                   f"Нет задач dmp-bus с меткой {label}: метку челленджа ставят его задачам")
        row["norm_note"] = f"нет метки {label}"
        return row
    status = BAD if now > start else (OK if exp is None or now <= exp else BAD)
    return _row("Бэклог", "Бизнес в бэклоге", now, "шт", f"до {exp:g}", status,
                f"Задачи dmp-bus с меткой {label}: на старте квартала {start}, открыто {now}"
                f", добавлено после старта {ch.get('added', 0)}. Запас должен сгорать к концу квартала: "
                f"сейчас по линии сгорания можно не больше {exp:g}")


# Short tile names for the traffic light as tiles (prefix of the full metric name -> tile name).
TILE_NAMES: list[tuple[str, str]] = [
    ("Выполнение плана спринта", "Выполнение плана"),
    ("Выполнение аналитики", "Выполнение аналитики"),
    ("Разброс выполнения", "Стабильность плана"),
    ("Взято SP", "План к медиане закрытия"),
    ("Цели спринта", "Цели спринта"),
    ("Глубина бэклога", "Запас бэклога"),
    ("Баланс SP", "Баланс, % SP"),
    ("Влёты", "Влёты мимо процесса"),
    ("Задачи в работе без движения", "Простой > 3 дн."),
    ("Закрыто в последние", "Закрыто в конце"),
    ("Задачи в 3-м спринте", "Третий спринт+"),
    ("Время, списанное", "Время в задачах"),
    ("Задачи спринта не по DoR", "Не по DoR"),
    ("Внешние тикеты", "Внешние без задачи"),
    ("Задачи, оценённые точно", "Точность оценки"),
    ("Оценки с большим разбросом", "Разброс оценок"),
    ("Время до первого ответа", "Старт ревью P75"),
    ("MR дольше", "MR дольше 4 дн."),
    ("MR смержены", "Смержено без 2 апрувов"),
    ("Комментируют ревью", "Комментируют ревью"),
    ("Комментарии ревью", "Не по конвенции"),
    ("Нарушения правил blocking", "Blocking нарушен"),
    ("MR без задачи", "MR без задачи"),
    ("Баги на проде", "Новые баги прода"),
    ("Ответ заказчику", "Ответ за 4 ч."),
    ("Алерты с реакцией", "Реакция на алерты"),
    ("Алерты не взяты", "Не взяты"),
    ("Алертов в неделю", "Алертов в неделю"),
    ("Открыто в krusenstern", "Алерты без канала"),
    ("Открытый техдолг", "Техдолг в бэклоге"),
    ("Открытый саппорт", "Саппорт в бэклоге"),
    ("Договорённости ретро", "Перенос задач ретро"),
    ("Темп спринта", "Темп спринта"),
    ("Открытые баги прода", "Открытые баги прода"),
    ("Доля blocking", "Доля blocking"),
    ("Автоапрувы", "Автоапрувы"),
    ("Выполнение QA", "Выполнение QA"),
    ("Бизнес в бэклоге", "Бизнес в бэклоге"),
    ("Алерты взяты и висят", "Висят"),
    ("Алерт 🚧 без задачи", "Алерт 🚧 без задачи"),
    ("Обращения висят", "Висят"),
    ("Дежурный", "Дежурный"),
    ("Мерж MR", "Мерж P75"),
    ("MR ждут первого ответа", "Ждут ревью"),
    ("Брошенные MR", "Брошенные MR"),
    ("Саппорт просрочен", "Саппорт просрочен"),
    ("Задачи без спринта", "Без спринта"),
]
MEDIAN_SPAN_FIELD = "Медиана за"
TILE_COLORS = {OK: "#73BF69", WATCH: "#FF9830", BAD: "#F2495C", None: "#6e6e6e"}


def tile_name(metric: str) -> str:
    return next((short for prefix, short in TILE_NAMES if metric.startswith(prefix)), metric)


def tile_index(metric: str) -> int | None:
    """Tile N of a metric: short names repeat in different blocks («Висят» of alerts and of
    requests), so tiles are matched by the metric's prefix, not by the short name."""
    return next((i for i, (prefix, _short) in enumerate(TILE_NAMES) if metric.startswith(prefix)), None)


# Canvas shows a "set text" placeholder for an empty string: blank fields get a no-break space.
NBSP = "\u00a0"
GREY = 3  # no verdict: no data or no norm

# The trend arrow sits right after the number but has its own colour, so it is a separate
# canvas element laid exactly over the number's text element. Both are centred, so the
# number's text ends with a blank as wide as the arrow, and the arrow's text starts with a
# blank as wide as the number. Widths of Grafana's font (Inter), in em.
_EM = {
    "0": .631, "1": .407, "2": .610, "3": .618, "4": .646, "5": .608, "6": .620, "7": .566,
    "8": .619, "9": .620, ".": .288, ",": .288, "%": .982, " ": .281, "-": .460, "+": .662,
    "±": .662, "×": .662, "S": .642, "P": .639, "з": .494, "а": .562, "д": .628, "ч": .578,
    "н": .591, "ш": .822, "т": .466, "с": .571, "п": .588, "р": .612, NBSP: .281,
}
_BLANKS = [("\u2003", 1.0), ("\u2007", .648), ("\u2002", .5), ("\u2004", .334), ("\u2008", .288),
           ("\u2005", .25), ("\u2009", .182), ("\u2006", .166), ("\u200a", .091)]
_ARROW_EM = .602  # ꜛ / ꜜ (U+A71B / U+A71C): small raised arrows
THIN = "\u2009"


def _blank(width: float) -> str:
    """Spaces as wide as ``width`` em (Unicode spaces do not collapse in HTML)."""
    out = []
    for ch, w in _BLANKS:
        while width >= w - .045:
            out.append(ch)
            width -= w
    return "".join(out)


def with_arrow(text: str, arrow: str) -> tuple[str, str]:
    """(number text, arrow text) for two centred elements laid over each other."""
    if not arrow:
        return text, NBSP
    return text + THIN + _blank(_ARROW_EM), _blank(sum(_EM.get(c, .6) for c in text)) + THIN + arrow


Direction = str | tuple[float, float] | None  # "up" / "down" is better, or the norm range


def toward(direction: Direction, old: Any, new: Any) -> int:
    """Colour of the trend arrow: 0 = towards the norm, 2 = away from it, 3 = neither."""
    a, b = _num(old), _num(new)
    if direction is None or a is None or b is None or a == b:
        return GREY
    if direction == "up":
        return OK if b > a else BAD
    if direction == "down":
        return OK if b < a else BAD
    lo, hi = direction  # type: ignore[misc]

    def dist(x: float) -> float:
        return max(lo - x, 0.0, x - hi)

    if dist(b) == dist(a):
        return GREY
    return OK if dist(b) < dist(a) else BAD


def _arrow(old: Any, new: Any) -> str:
    a, b = _num(old), _num(new)
    if a is None or b is None or a == b:
        return ""
    return "ꜛ" if b > a else "ꜜ"


# Better direction of each traffic-light tile, by its index in TILE_NAMES.
TILE_DIRS: list[Direction] = [
    (80, 100), (80, 100), "down", "down", "up", (1, 3), "down",
    "down", "down", "down", "down", "up",
    "down", "down", "up", "down",
    "down", "down", "down", "up", "down", "down", "down",
    "down", "up", "up", "down", "down", "down", "down", "down", "down",
    "up", "down", "down", "down", (80, 100), "down", "down", "down", "down", "down",
    "down", "down", "down", "down", "down",
]


def kpi_canvas(rows: list[dict[str, Any]], prev: list[dict[str, Any]] | None = None,
               noise: dict[int, float] | None = None) -> dict[str, Any]:
    """Traffic light for Grafana canvas tiles: one flat row, fields ``t<N>_name / _value /
    _arrow / _norm / _status`` per tile N (index in TILE_NAMES). A metric missing this
    sprint gets "-" and status 3 (grey). ``_arrow`` is the trend arrow laid over ``_value``,
    ``_dir`` its colour: 0 = towards the norm, 2 = away from it."""
    before = {tile_index(r["metric"]): r["num"] for r in prev or []}
    by_idx = {tile_index(r["metric"]): r for r in rows}
    out: dict[str, Any] = {}
    for idx, (_prefix, short) in enumerate(TILE_NAMES):
        k = f"t{idx}"
        r = by_idx.get(idx)
        out[f"{k}_name"] = short
        if r is None:
            out.update({f"{k}_value": "-", f"{k}_arrow": NBSP, f"{k}_norm": NBSP, f"{k}_status": 3,
                        f"{k}_dir": GREY})
            continue
        old, new = r["num_before"] if "num_before" in r else before.get(idx), r["num"]
        # A change smaller than the usual sprint-to-sprint change is noise: no arrow.
        if old is not None and new is not None and noise and idx in noise and abs(new - old) < noise[idx]:
            old = None
        # «было N» in the norm line instead of an arrow over the number (audit V10): a small
        # black or white arrow on a coloured tile did not read, and its meaning needed the article.
        out[f"{k}_value"], out[f"{k}_arrow"] = r["value"], NBSP
        out[f"{k}_dir"] = toward(TILE_DIRS[idx], old, new)
        norm = r.get("norm_note") or "норма: " + str(r["norm"]).replace("–", "-")
        out[f"{k}_norm"] = (f"было {_fmt(old, r.get('unit', ''))}, {norm}"
                            if old is not None and new is not None and old != new else norm)
        out[f"{k}_status"] = r["status"] if r["status"] is not None else 3
    return out


def kpi_tiles(rows: list[dict[str, Any]], process: str = "",
              prev: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Traffic light rows as tiles: short name with a small trend arrow and the norm,
    number, Grafana unit, colour of the status. ``prev`` = the previous sprint's rows."""
    before = {tile_name(r["metric"]): r["num"] for r in prev or []}
    out = []
    for r in rows:
        if process and r["process"] != process:
            continue
        short = tile_name(r["metric"])
        old, new = before.get(short), r["num"]
        arrow = "" if old is None or new is None or old == new else (" ↑" if new > old else " ↓")
        norm = str(r["norm"]).replace("–", "-")
        out.append({
            "name": f"{short}{arrow} (норма {norm})",
            "value": new,
            "unit": "percent" if r["unit"] == "%" else f"suffix: {r['unit']}",
            "decimals": 0 if r["unit"] == "шт" else 1,
            "color": TILE_COLORS.get(r["status"], TILE_COLORS[None]),
            "status": r["status_text"],
        })
    return out


def _covered_avail(d: dict[str, Any]) -> float | None:
    """Available hours on days already logged on a daily (actual absences)."""
    if isinstance(d.get("covered_avail_h"), (int, float)) and d.get("covered_days") is not None:
        return float(d["covered_avail_h"])
    return _num(d.get("avail_hours"))


def _invisible(d: dict[str, Any]) -> float | None:
    vis, avail = _num(d.get("visible_pct")), _covered_avail(d)
    if vis is None or not avail:
        return None
    return round(max(avail * (100 - vis) / 100, 0.0), 1)


def _accounted_days(start: date, today: date) -> list[date]:
    """Working days of the sprint already accounted for: a day counts once the next
    working day has come (its results are told on that day's daily). On a weekend the
    Friday is not counted yet; on Monday it is."""
    if today <= start:
        return []
    days = work_days(start, today - timedelta(days=1))
    out = []
    for d in days:
        nxt = d + timedelta(days=1)
        while not work_days(nxt, nxt):
            nxt += timedelta(days=1)
        if nxt <= today:
            out.append(d)
    return out


def expected_by_queue(issues: list[dict[str, Any]], days: float,
                      capacity: dict[str, float] | None = None) -> float:
    """SP of planned tasks that would be closed after ``days`` working days if each person
    did their own tasks one by one, smallest first, 1 SP ≈ 1 working day (6 hours).

    A sprint without small tasks expects nothing in its first days; a person with more
    work than days expects only what fits."""
    queues: dict[str, list[float]] = {}
    for it in issues:
        sp = _num(it.get("sp_initial"))
        if not it.get("planned") or not sp or sp <= 0 or it.get("outcome") == "done_elsewhere":
            continue
        queues.setdefault(str(it.get("assignee") or "-"), []).append(sp)
    total = 0.0
    for who, sizes in queues.items():
        limit = (capacity or {}).get(who, days)  # SP this person could do by now
        spent = 0.0
        for sp in sorted(sizes):
            spent += sp
            if spent > limit + 1e-9:
                break
            total += sp
    return total


def pace_pct(row: SprintMetricsRow, t: dict[str, Any]) -> float | None:
    """Running sprint: SP closed from the plan / SP expected closed by now (expected_by_queue
    over the working days already accounted for, see _accounted_days). None for a closed
    sprint or while nothing is expected yet."""
    if row.state != "active" or row.start_at is None:
        return None
    msk = timezone(timedelta(hours=3))
    start = row.start_at.astimezone(msk).date()
    today = datetime.now(msk).date()
    days = len(_accounted_days(start, today))
    # Each person's own capacity by now, over the same accounted days as the closed SP:
    # available hours a day (absences and personal norms, e.g. 4 h a day) x accounted
    # days / 6 hours per SP. Hours a day come from the days already logged, or from the
    # whole sprint while none is logged yet.
    capacity: dict[str, float] = {}
    for d in row.developers_json or []:
        if d.get("assignee") == TEAM_LOGIN or not d.get("absences_known"):
            continue
        cov_days, cov_h = d.get("covered_days"), d.get("covered_avail_h")
        if isinstance(cov_days, int) and cov_days > 0 and isinstance(cov_h, (int, float)):
            per_day = float(cov_h) / cov_days
        else:
            wd, avail = _num(d.get("work_days")), _num(d.get("avail_hours"))
            if not wd or avail is None:
                continue
            per_day = avail / wd
        capacity[str(d.get("assignee"))] = per_day * days / HOURS_PER_SP
    expected = expected_by_queue(row.issues_json or [], days, capacity)
    if not expected:
        return None
    return round(100.0 * (_num(t.get("done_planned_sp")) or 0) / expected, 1)


def depth_status(v: Any) -> int | None:
    """Backlog depth: 1-3 sprints of ready work; more than 3 is stock that goes stale."""
    return _status(v, lambda x: 1 <= x <= 3, lambda x: x >= 0.5)


def visibility_status(pct: Any, covered_days: Any = None) -> int | None:
    """No verdict until at least 3 days of the sprint are logged."""
    if isinstance(covered_days, int) and covered_days < 3:
        return None
    return _status(pct, lambda x: x >= 80, lambda x: x >= 60)


def _typical_sp(rows: list[SprintMetricsRow], idx: int) -> float | None:
    """Median SP closed in the HISTORY closed sprints before rows[idx]."""
    before = [r for r in rows[:idx] if r.state == "closed"][-HISTORY:]
    vals = [v for v in (_num(_team(r).get("done_sp")) for r in before) if v is not None]
    return _median(vals)


def pipeline_row(row: SprintMetricsRow, typical_sp: float | None = None) -> dict[str, Any]:
    t = _team(row)
    scope = (row.process_json or {}).get("scope") or []
    return {
        "sprint_id": row.sprint_id,
        "sprint": _chart_label(row),
        "state": row.state,
        "planned_count": t.get("planned_count"),
        "done_count": t.get("done_count"),
        "done_planned_count": t.get("done_planned_count"),
        # In SP, not tasks: tasks differ in size, a story point does not.
        "done_planned_sp": t.get("done_planned_sp"),
        # Closed beyond the plan (what came in mid-sprint): stacked over «из плана» on the chart.
        "done_added_sp": (round((t.get("done_sp") or 0) - (t.get("done_planned_sp") or 0), 1)
                          if t.get("done_sp") is not None else None),
        "commitment_pct": _pct(t.get("done_planned_sp"), t.get("planned_sp")),
        "added_count": t.get("added_count"),
        "scope_violations": sum(1 for s in scope if not s.get("ok")),
        "removed_count": t.get("removed_count"),
        "typical_sp": typical_sp,
        "planned_sp": t.get("planned_sp"),
        "done_sp": t.get("done_sp"),
        # One rule with the «Сводка» tile: the plan plus what came in mid-sprint against what we close.
        "load_pct": _pct((t.get("planned_sp") or 0) + (t.get("added_sp") or 0), typical_sp)
        if t.get("planned_sp") is not None else None,
        "added_sp": t.get("added_sp"),
        "logged_hours": t.get("logged_covered_h", t.get("logged_hours")),
        "invisible_hours": _invisible(t),
        "visible_pct": t.get("visible_pct"),
        "covered_days": t.get("covered_days"),
        # Mid-sprint additions in SP: their share of the sprint and how much of them got done.
        "added_sp_pct": _pct(t.get("added_sp"), (t.get("planned_sp") or 0) + (t.get("added_sp") or 0)),
        "added_done_pct": _pct(t.get("done_added_sp"), t.get("added_sp")),
        "unplanned_pct": t.get("unplanned_pct"),  # share of logged hours on work outside the plan
        "active": row.state == "active",
    }


# Hours / 6 vs SP closed: x1.2 is worth a look, x1.5 is a lot.
OVER_WATCH, OVER_BAD = 1.2, 1.5
UNDER = 0.8  # fewer hours than the estimate


def _over_estimate_text(by_hours: float | None, sp_avg: float | None) -> str:
    """Hours / 6 with a marker the dashboard colors: ▲ above x1.2, ▲▲ above x1.5.

    No marker when the person closes almost no estimated work (< 0.5 SP):
    the ratio means nothing there.
    """
    if by_hours is None:
        return ""
    text = f"{by_hours:g}"
    if not sp_avg or sp_avg < 0.5 or not by_hours:
        return text
    ratio = by_hours / sp_avg
    if ratio >= OVER_BAD:
        return f"{text} ▲▲ x{ratio:.1f}"
    if ratio >= OVER_WATCH:
        return f"{text} ▲ x{ratio:.1f}"
    if ratio <= UNDER:
        return f"{text} ▼ x{ratio:.1f}"
    return text


def _nonconv(rv: dict[str, Any]) -> float | None:
    conv = _num(rv.get("convention_pct"))
    return round(100 - conv, 1) if conv is not None else None


def _unestimated(t: dict[str, Any]) -> str:
    n = t.get("planned_unestimated") or 0
    return f". В плане {n} задач разработки без оценки: в SP их не видно" if n else ""


def _goal_pct(t: dict[str, Any]) -> float | None:
    return _pct(t.get("goal_done_count"), t.get("goal_count")) if t.get("goal_count") else None


def _punted_sp(proc: dict[str, Any], group: str) -> float | None:
    p = proc.get("punted") if not proc.get("snapshot_at") else None  # running sprint: no punted yet
    if not p:
        return None
    return next((float(x["sp"]) for x in p.get("by_status") or [] if x.get("status") == group), 0.0)


def process_row(row: SprintMetricsRow) -> dict[str, Any]:
    t = _team(row)
    proc = row.process_json or {}
    rv = proc.get("review") or {}
    retro = proc.get("retro") or {}
    bg = proc.get("bugs") or {}
    debt = proc.get("debt") or {}
    req = proc.get("requests") or {}
    alerts = proc.get("alerts") or {}
    return {
        "goal_pct": _goal_pct(t),
        "punted_sp": (proc.get("punted") or {}).get("sp") if row.state == "closed" else None,
        "punted_todo_sp": _punted_sp(proc, "To Do"),
        "punted_progress_sp": _punted_sp(proc, "In Progress"),
        "punted_review_sp": _punted_sp(proc, "Review"),
        "punted_test_sp": _punted_sp(proc, "Test"),
        "punted_waiting_sp": _punted_sp(proc, "Ожидание"),
        "active": row.state == "active",  # the running sprint is drawn grey on the trends
        "status_ip_p85": ((proc.get("flow") or {}).get("status_p85") or {}).get("In Progress"),
        "status_review_p85": ((proc.get("flow") or {}).get("status_p85") or {}).get("Review"),
        "status_test_p85": ((proc.get("flow") or {}).get("status_p85") or {}).get("Test"),
        "wip_per_person": (proc.get("flow") or {}).get("wip_per_person"),
        "open_age_median": (proc.get("flow") or {}).get("open_age_median"),
        **{k: (proc.get("flow") or {}).get(k) for k in (
            "cycle_p50", "cycle_p85", "cycle_small_p85", "cycle_big_p85", "no_return_pct", "wait_pct")},
        **{k: rv.get(k) for k in ("size_p50", "size_p75", "size_big_pct", "reviewer_side_p75", "author_side_p75",
                                  "reviewer_share_pct", "author_share_pct")},
        "return_pct": (None if (proc.get("flow") or {}).get("no_return_pct") is None
                       else round(100 - (proc.get("flow") or {})["no_return_pct"], 1)),
        **{k: (proc.get("intake") or {}).get(k) for k in (
            "no_sprint", "cave_open", "cave_age_p85", "estimate_lag_p85", "sup_lead_p85")},
        "tail_pct": tail_pct(row),
        "bugs_prod": bg.get("prod"),
        "bugs_prod_urgent": bg.get("prod_urgent"),
        "bugs_qa": bg.get("qa"),
        "bugs_closed": bg.get("closed"),
        "bugs_fix_wd": bg.get("fix_wd_median"),
        "backlog_depth": (proc.get("backlog") or {}).get("depth"),
        "tech_open": debt.get("tech_open"),
        "tech_in": debt.get("tech_in"), "tech_out": debt.get("tech_out"),
        "sup_in": debt.get("sup_in"), "sup_out": debt.get("sup_out"),
        "sup_open": debt.get("sup_open"),
        "sup_in_time_pct": debt.get("sup_in_time_pct"),
        "tech_age": debt.get("tech_age_median"),
        "requests_in_time_pct": req.get("in_time_pct"),
        "requests_wh": req.get("first_answer_wh_median"),
        "requests_total": req.get("total"),
        "estimate_accurate_pct": (proc.get("estimate") or {}).get("accurate_pct"),
        "poker_big_spread": (proc.get("poker") or {}).get("big_spread"),
        "alerts_per_week": alerts.get("per_week"),
        "alerts_in_time_pct": alerts.get("in_time_pct"),
        "alerts_no_status": alerts.get("no_status"),
        "alerts_not_taken": alerts.get("not_taken"),
        "alerts_hanging": alerts.get("hanging"),
        "krus_open": proc.get("krus_open"),
        "alert_tasks_created": (proc.get("alert_tasks") or {}).get("created"),
        "alert_tasks_closed": (proc.get("alert_tasks") or {}).get("closed"),
        "alert_tasks_open": (proc.get("alert_tasks") or {}).get("open"),
        "construction_no_task": alerts.get("construction_no_task"),
        "sprint": _chart_label(row),
        "state": row.state,
        "first_response_p75": rv.get("first_response_p75"),
        "merge_p75": rv.get("merge_p75"),
        "no_review_pct": rv.get("no_review_pct"),
        "top_reviewer_pct": rv.get("top_reviewer_pct"),
        "commenters": rv.get("commenters"),
        "blocking_pct": rv.get("blocking_pct"),
        "empty_approvals_pct": rv.get("empty_approvals_pct"),
        "cycle_p75": rv.get("cycle_p75"),
        "rounds_p75": rv.get("rounds_p75"),
        "over4_pct": rv.get("over4_pct"),
        "nonconv_pct": _nonconv(rv),
        "retro_new": retro.get("new"),
        "retro_carried": retro.get("carried"),
        "retro_closed": retro.get("closed"),
        "retro_prev_closed_pct": retro.get("prev_closed_pct"),
        "retro_prev_closed": retro.get("prev_closed"),
        "retro_prev_new": retro.get("prev_new"),
        "bus_pct": t.get("bus_pct"),
        "tech_pct": t.get("tech_pct"),
        "sup_pct": t.get("sup_pct"),
        "other_pct": (None if t.get("bus_pct") is None else
                      round(max(0.0, 100 - (t.get("bus_pct") or 0) - (t.get("tech_pct") or 0)
                                - (t.get("sup_pct") or 0)), 1)),
    }


_QUARTER_RE = re.compile(r"(\d{2})\s*Q([1-4])")


def _quarter(name: str) -> tuple[int, int] | None:
    m = _QUARTER_RE.search(name or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def moving_range(values: list[float]) -> float | None:
    """Average moving range (XmR): the usual change from one sprint to the next."""
    vs = [v for v in values if v is not None]
    if len(vs) < 2:
        return None
    return statistics.mean(abs(b - a) for a, b in zip(vs, vs[1:], strict=False))


XMR_K = 2.66  # Wheeler: upper natural process limit = mean + 2.66 x average moving range


# Manual overrides of the XmR limits (settings: flow_baseline_overrides, key -> limit), for when
# the process or a metric's definition changed and the history no longer applies.
BASELINE_OVERRIDES: dict[str, float] = {}
# Counters: the limit is shown and applied as a whole number («до 4», not «до 4.7»).
COUNT_KEYS = {"added_count", "bugs_prod", "tech_open", "sup_open"}
MIN_QUARTER_SPRINTS = 4  # a quarter with fewer closed sprints does not set a norm


class Baseline:
    """«Not above usual» norms: the upper natural process limit (XmR) of past quarters'
    closed sprints: above it something has changed, below it is the usual noise.

    The norm cannot grow: the lowest limit over all past quarters with at least
    MIN_QUARTER_SPRINTS closed sprints. Raising it is a decision (BASELINE_OVERRIDES).
    A series no quarter has falls back to the last 6 closed sprints.
    """

    def __init__(self, rows: list[SprintMetricsRow], cur: SprintMetricsRow | None) -> None:
        q = _quarter(cur.name) if cur is not None else None
        closed = [r for r in rows if r.state == "closed" and r is not cur]
        if cur is not None and cur in rows:
            closed = [r for r in closed if rows.index(r) < rows.index(cur)]

        def both(r: SprintMetricsRow) -> dict[str, Any]:
            return {**pipeline_row(r), **process_row(r)}

        by_q: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for r in closed:
            rq = _quarter(r.name)
            if rq is not None and (q is None or rq < q):
                by_q.setdefault(rq, []).append(both(r))
        self.quarters = {k: v for k, v in sorted(by_q.items()) if len(v) >= MIN_QUARTER_SPRINTS}
        self.recent = [both(r) for r in closed[-HISTORY:]]
        # Series whose definition changed: the base starts when the current setup appeared.
        self.since: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        cur_channels = set((((cur.process_json or {}).get("alerts") or {}).get("per_channel") or {})
                           if cur is not None else ())
        if cur_channels:
            # Alerts: only sprints that had every channel of the current one.
            ok = [r for r in closed if cur_channels <= set((((r.process_json or {}).get("alerts") or {})
                                                            .get("per_channel") or {}))]
            first = next((r for r in closed if r in ok), None)
            self.since["alerts_per_week"] = (_short(first.name) if first else _short(cur.name),
                                             [both(r) for r in ok])
        def had_tasks(r: SprintMetricsRow) -> bool:
            at = (r.process_json or {}).get("alert_tasks") or {}
            return any((_num(at.get(k)) or 0) > 0 for k in ("created", "closed", "open"))
        start = next((i for i, r in enumerate(closed) if had_tasks(r)), None)
        tasks = closed[start:] if start is not None else []
        self.since["alert_tasks_open"] = (_short(tasks[0].name) if tasks else (_short(cur.name) if cur else ""),
                                          [both(r) for r in tasks])

    @staticmethod
    def _limit(data: list[dict[str, Any]], key: str) -> float | None:
        vals = [v for v in (_num(x.get(key)) for x in data) if v is not None]
        if not vals:
            return None
        mr = moving_range(vals) or 0.0
        return round(statistics.mean(vals) + XMR_K * mr, 1)

    def note(self, key: str) -> str:
        """Why there is no norm yet for a series with a fresh base: «база с S6, 1 из 4 спр.»."""
        if key in self.since and key not in BASELINE_OVERRIDES:
            first, data = self.since[key]
            if len(data) < MIN_QUARTER_SPRINTS:
                return f"база с {first}, {len(data)} из {MIN_QUARTER_SPRINTS} спр."
        return ""

    def _pick(self, key: str) -> tuple[float | None, str]:
        if key in BASELINE_OVERRIDES:
            return float(BASELINE_OVERRIDES[key]), "вручную"
        if key in self.since:
            first, data = self.since[key]
            if len(data) < MIN_QUARTER_SPRINTS:
                return None, ""
            # Same rule as the others once the base has full quarters: the lowest quarter limit,
            # so a noisy sprint does not raise the norm.
            by_q: dict[tuple[int, int], list[dict[str, Any]]] = {}
            for x in data:
                qq = _quarter(str(x.get("sprint") or ""))
                if qq is not None:
                    by_q.setdefault(qq, []).append(x)
            lims = [(lim, qq) for qq, rows in by_q.items()
                    if len(rows) >= MIN_QUARTER_SPRINTS and (lim := self._limit(rows, key)) is not None]
            if lims:
                lim, qq = min(lims)
                return lim, f"Q{qq[1]} {qq[0]}"
            return self._limit(data, key), f"с {first}"
        lims = [(lim, qq) for qq, data in self.quarters.items()
                if (lim := self._limit(data, key)) is not None]
        if lims:
            lim, qq = min(lims)
            return lim, f"Q{qq[1]} {qq[0]}"
        return self._limit(self.recent, key), "6 спр."

    def value(self, key: str) -> float | None:
        u = self._pick(key)[0]
        if u is not None and key in COUNT_KEYS:
            return float(int(u))
        return u

    def norm(self, key: str, running: bool = False) -> str:
        u = self.value(key)
        if u is None:
            return "не выше обычного"
        return f"до {u:g}" + (" за спринт" if running else "")

    def status(self, v: Any, key: str, running: bool = False) -> int | None:
        """``running``: a whole-sprint counter in a running sprint: red once it is already above
        the whole-sprint limit (it cannot go back), otherwise grey («идёт»)."""
        u = self.value(key)
        if _num(v) is None or u is None:
            return None
        if running:
            return 2 if _num(v) > u * 1.25 else (1 if _num(v) > u else None)
        return _status(v, lambda x: x <= u, lambda x: x <= u * 1.25)


# Tiles that pile up towards the end of the sprint: while it runs, their value is a part
# of the sprint and comparing it with the previous sprint's total is meaningless, so no arrow.
CUMULATIVE_TILES = (
    "Выполнение плана спринта", "Выполнение аналитики", "Выполнение QA", "Цели спринта", "Вылеты",
    "Баги на проде", "Влёты", "Закрыто в последние", "MR без задачи",
)


CARRY_LIMIT_SPRINTS = 3  # «правило двух переносов»: the third sprint is a violation
def dor_reasons(row: SprintMetricsRow) -> str:
    """«Причины: нет заказчика 50, нет DoD 19, ...» from the DoR findings of the sprint."""
    from collections import Counter
    c: Counter[str] = Counter()
    for u in row.unplanned_json or []:
        if u.get("kind") == "dor":
            c.update(x.strip() for x in str(u.get("detail") or "").split(",") if x.strip())
    if not c:
        return ""
    return "Причины: " + ", ".join(f"{k} {v}" for k, v in c.most_common()) + ". "


def carried_untouched(row: SprintMetricsRow) -> list[dict[str, Any]]:
    """The two-carry rule: issues of the sprint, not closed, never started, in team sprints
    CARRY_LIMIT_SPRINTS times in a row or longer (ending with this one). Longest first."""
    out = [i for i in row.issues_json or []
           if (i.get("carry_streak") or 0) >= CARRY_LIMIT_SPRINTS and not i.get("started")
           and i.get("outcome") not in ("done", "removed", "done_elsewhere")]
    return sorted(out, key=lambda x: -(x.get("carry_streak") or 0))


TAIL_DAYS = 2  # last working days of the sprint for «Закрыто в последние 2 дня»
TAIL_NORM_PCT = 30.0  # an even close gives ~20% (2 of 10 days), plus the closing Monday
TAIL_WATCH_PCT = 45.0


def _sprint_days(row: SprintMetricsRow) -> list[date]:
    """Working days of the sprint's Jira window and its closing day: the next working day
    after the window (for a closed sprint - the day it was really closed, from the data)."""
    if row.start_at is None or row.end_at is None:
        return []
    days = work_days(row.start_at.date(), row.end_at.date())
    seen = [date.fromisoformat(d["day"]) for d in ((row.process_json or {}).get("evenness") or {}).get("days") or []]
    after = [d for d in seen if d > row.end_at.date()]
    if after:
        return days + sorted(set(after))
    nxt = row.end_at.date() + timedelta(days=1)
    while not work_days(nxt, nxt):
        nxt += timedelta(days=1)
    return [*days, nxt]


def tail_pct(row: SprintMetricsRow, today: date | None = None) -> float | None:
    """SP closed in the last TAIL_DAYS working days of the sprint window and on its closing
    day, % of all SP closed in the sprint (audit 2: of the plan it looked even when little
    was closed). Empty until the first tail day has come."""
    ev = ((row.process_json or {}).get("evenness") or {}).get("days") or []
    if not ev or row.end_at is None:
        return None
    window = [d for d in _sprint_days(row) if d <= row.end_at.date()]
    if len(window) < TAIL_DAYS:
        return None
    first_tail = window[-TAIL_DAYS]
    if row.state == "active" and (today or date.today()) < first_tail:
        return None
    closed = sum(d.get("sp") or 0.0 for d in ev)
    if not closed:
        return None
    tail = sum(d.get("sp") or 0.0 for d in ev if date.fromisoformat(d["day"]) >= first_tail)
    return round(100.0 * tail / closed, 1)


def elapsed_share(cur: SprintMetricsRow, today: date | None = None) -> float:
    """Share of the running sprint's working days already passed (today included); 1 if closed."""
    if cur.state != "active" or cur.start_at is None or cur.end_at is None:
        return 1.0
    today = today or date.today()
    total = work_days(cur.start_at.date(), cur.end_at.date())
    if not total:
        return 1.0
    passed = [d for d in total if d <= today]
    return max(len(passed), 1) / len(total)


def no_arrows_while_running(out: list[dict[str, Any]], running: bool) -> list[dict[str, Any]]:
    if running:
        for r in out:
            if r["metric"].startswith(CUMULATIVE_TILES):
                r["num_before"] = None
    return out


def sprint_kpi(rows: list[SprintMetricsRow], cur: SprintMetricsRow) -> list[dict[str, Any]]:
    idx = rows.index(cur)
    closed = [r for r in rows[:idx + (1 if cur.state == "closed" else 0)] if r.state == "closed"]
    last = closed[-1] if closed else None
    t = _team(cur)
    proc = cur.process_json or {}
    rv = proc.get("review") or {}
    retro = proc.get("retro") or {}
    p = pipeline_row(cur, _typical_sp(rows, idx))
    out: list[dict[str, Any]] = []
    left = ""
    if cur.state == "active" and cur.end_at is not None:
        days = work_days(date.today() + timedelta(days=1), cur.end_at.date())
        left = f"до конца {len(days)} раб. дн., "

    # -- planning: the sprint promise -----------------------------------
    if cur.state == "active":
        open_plan = round((t.get("planned_sp") or 0) - (t.get("done_planned_sp") or 0), 1)
        row = _row("Планирование", f"Выполнение плана спринта {_short(cur.name)}", p["commitment_pct"],
                   "%", "80–100%", None,
                   f"Спринт идёт: {left}из плана не закрыто {open_plan:g} SP. Итог будет после закрытия"
                   + _unestimated(t))
        row["status_text"] = "идёт"
        out.append(row)
    elif last is not None:
        v = pipeline_row(last)["commitment_pct"]
        out.append(_row("Планирование", f"Выполнение плана спринта {_short(last.name)}", v, "%", "80–100%",
                        _status(v, lambda x: 80 <= x <= 105, lambda x: x >= 65),
                        "Главная метрика: SP закрытых задач из плана на старте / SP плана на старте"
                        + _unestimated(_team(last))))
    zp = proc.get("zero_sp_plan") or {}
    for key, title, what in (("analytics", "Выполнение аналитики", "аналитики (метка analytics)"),
                             ("qa", "Выполнение QA", "QA (метка dm-qa)")):
        part = zp.get(key) or {}
        if not part.get("planned"):
            continue
        v = _pct(part.get("done"), part.get("planned"))
        row = _row("Планирование", title, v, "%", "80–100%",
                   None if cur.state == "active" else _status(v, lambda x: 80 <= x <= 105, lambda x: x >= 65),
                   f"В задачах, не в SP: задачи {what} оцениваются в 0 SP. Закрыто {part.get('done')} "
                   f"из {part.get('planned')} взятых на старте")
        if cur.state == "active":
            row["status_text"] = "идёт"
        out.append(row)
    hist = [pipeline_row(r)["commitment_pct"] for r in closed[-HISTORY:]]
    hist = [h for h in hist if h is not None]
    if len(hist) >= 3:
        v = round(statistics.pstdev(hist), 1)
        typical = statistics.median(hist)
        in_norm = 80 <= typical <= 105
        row = _row("Планирование", "Разброс выполнения плана за 6 спринтов", v, "п.п.", "до 10",
                   _status(v, lambda x: x <= 10, lambda x: x <= 15) if in_norm else None,
                   f"Насколько выполнение скачет между спринтами. Мало = предсказуемо, даже если "
                   f"процент низкий. Было: {', '.join(f'{h:g}%' for h in hist)}")
        # The trend arrow compares with the same 6-sprint window one sprint earlier: the
        # previous sprint's own value is the same window while this sprint is running.
        old = [h for h in (pipeline_row(r)["commitment_pct"] for r in closed[-HISTORY - 1:-1])
               if h is not None]
        row["num_before"] = round(statistics.pstdev(old), 1) if len(old) >= 3 else None
        if not in_norm:  # stable at a wrong level is not good: no colour
            row["norm_note"] = "выполнение вне нормы"
        out.append(row)
    # The plan has to leave room for the usual amount of work that comes in mid-sprint.
    added = _median([v for v in (_num(_team(r).get("added_sp")) for r in closed[-HISTORY:]) if v is not None])
    planned, typical = _num(p["planned_sp"]), _num(p["typical_sp"])
    load = (round((planned + (added or 0)) / typical, 2)
            if planned is not None and typical else None)
    out.append(_row("Планирование", "Взято SP к обычно закрываемым", load, "×", "до ×1.1",
                    _status(load, lambda x: x <= 1.1, lambda x: x <= 1.3),
                    f"(План {p['planned_sp']} SP + обычные влёты {added if added is not None else 0:g} SP) / "
                    f"обычно закрываем {_fmt(p['typical_sp'], 'SP')} (медианы 6 спринтов). "
                    "Больше ×1 = взяли больше, чем успеваем вместе с влётами"))
    gt = t
    running = cur.state == "active"
    if gt.get("goal_count"):
        v = _goal_pct(gt)
        row = _row("Планирование", f"Цели спринта {_short(cur.name)} закрыты", v, "%", "100%",
                   None if running else _status(v, lambda x: x >= 100, lambda x: x >= 50),
                   (f"Спринт идёт: {left}" if running else "")
                   + f"задачи с sprint-goal: закрыто {gt.get('goal_done_count')} из {gt.get('goal_count')}")
    else:
        row = _row("Планирование", f"Цели спринта {_short(cur.name)} закрыты", None, "%", "100%", None,
                   "В спринте нет задач с меткой sprint-goal")
    if running:
        row["status_text"] = "идёт"
    out.append(row)
    bl = proc.get("backlog") or {}
    if bl:
        out.append(_row("Бэклог", "Глубина бэклога", bl.get("depth"), "спр.", "1-3 спр.",
                        depth_status(bl.get("depth")),
                        f"Оценённые задачи вне текущего спринта: {bl.get('ready_sp')} SP "
                        f"({bl.get('ready_count')} задач) / средняя velocity 3 спринтов {bl.get('velocity_avg3')} SP. "
                        f"Оценки старше 3 месяцев не считаются: {bl.get('stale_estimates', 0)} задач"))
    out.append(balance_row(t))
    # -- running the sprint -----------------------------------------------
    out.append(_row("Ведение спринта", "Влёты в спринт не по правилу",
                    p["scope_violations"], "шт", "0", _zero(p["scope_violations"]),
                    "Добавлены после старта без Blocker/Critical или без метки dm-tl-approved "
                    "от тимлида/техлида. Не считаются dm-qa и analytics. Список внизу"))
    # Known only while a sprint runs (kept at its close); older sprints have no data.
    stale_n = len(proc["stale"]) if isinstance(proc.get("stale"), list) else None
    out.append(_row("Ведение спринта", "Задачи в работе без движения > 3 раб. дн.", stale_n,
                    "шт", "0", _status(stale_n, lambda x: x == 0, lambda x: x <= 3),
                    "In Progress / In Review / Testing без смены статуса и списания времени. Список внизу"))
    tail = tail_pct(cur)
    if tail is not None:
        row = _row("Ведение спринта", "Закрыто в последние 2 дня", tail, "%", f"до {TAIL_NORM_PCT:g}%",
                   None if running else _status(tail, lambda x: x <= TAIL_NORM_PCT, lambda x: x <= TAIL_WATCH_PCT),
                   "Доля закрытых в спринте SP, закрытых в последние 2 рабочих дня спринта и в день его "
                   "закрытия. При ровной работе и закрытии на дейли это около 25%; много - закрываем пачкой в конце. "
                   "Пока хвост спринта не наступил, значения нет. График сгорания - на вкладке «Ведение спринта»")
        if running:
            row["status_text"] = "идёт"
        out.append(row)
    third = carried_untouched(cur)
    out.append(_row("Ведение спринта", "Задачи в 3-м спринте и дольше", len(third), "шт", "0", _zero(len(third)),
                    "Не начатые задачи (ни разу не уходили из To Do), которые стоят в спринтах уже третий спринт "
                    "подряд и дольше: правило двух переносов - оценка обнуляется, задача уходит в DM. TODO. "
                    "Начатую и не успевшую задачу правило не трогает: это ошибка оценки. Закрытые не считаются. "
                    "Список внизу"))
    est = proc.get("estimate") or {}
    if est.get("closed"):
        # Fact = hours logged / 6: with time not fully logged the estimate looks too big.
        logged_ok = _num(p["visible_pct"]) is not None and p["visible_pct"] >= VISIBLE_OK_PCT
        row = _row("Груминг", "Задачи, оценённые точно", est.get("accurate_pct"), "%", "от 70%",
                        _status(est.get("accurate_pct"), lambda x: x >= 70, lambda x: x >= 50) if logged_ok else None,
                        f"Закрытые задачи, где факт (часы / 6) в пределах x1.5 от SP: {est.get('accurate')} из "
                        f"{est.get('closed')}. Медиана факт/оценка x{est.get('ratio_median')}. Без списанных часов "
                        f"(не считаются): {est.get('no_hours')}. Пока «Время в задачах» ниже 80%, плитка серая: "
                        "часы списаны не полностью, и факт занижен. Список внизу")
        if not logged_ok:
            row["norm_note"] = "время списано не полностью"
        out.append(row)
    ik = proc.get("intake")
    if isinstance(ik, dict):
        out.append(_row("Груминг", "Задачи без спринта", ik.get("no_sprint"), "шт", "0", _zero(ik.get("no_sprint")),
                        "Открытые задачи DM (не эпики), созданные за 90 дней, у которых спринта не было никогда: "
                        "заведены в обход шаблона, который ставит спринт пещеры. Убранные из пещеры или DM. TODO "
                        f"без спринта не нарушение и не считаются (сейчас {ik.get('no_sprint_removed', '-')}). "
                        f"В пещере сейчас {ik.get('cave_open')}, возраст P85 {ik.get('cave_age_p85')} кал. дн. Список внизу"))
    pk = proc.get("poker") or {}
    if pk.get("rounds"):
        out.append(_row("Груминг", "Оценки с большим разбросом", pk.get("big_spread"), "шт", "0",
                        _zero(pk.get("big_spread")),
                        f"Раунды покера, где максимальная оценка в 3 раза и больше минимальной: задача "
                        f"непонятна команде. Всего раундов {pk.get('rounds')}. Список внизу"))
    # -- daily ------------------------------------------------------------
    known = t.get("absences_known", True)
    row = _row("Дейли", "Время, списанное в Jira, от доступного", p["visible_pct"], "%", "от 80%",
               visibility_status(p["visible_pct"], p["covered_days"]) if known else None,
               f"Остальное - работа мимо доски: {p['invisible_hours']} ч. "
               f"Доступно = рабочие дни минус отпуска и больничные x 6 ч (норма списания в день); "
               f"учтено дней: {p['covered_days']}")
    if not known:  # Planeta did not answer: the available time may be too big
        row["norm_note"] = "нет данных об отпусках"
    out.append(row)
    # -- grooming ---------------------------------------------------------
    sprint_tasks = (t.get("planned_count") or 0) + (t.get("added_count") or 0)
    out.append(of_total(_row("Планирование", "Задачи спринта не по DoR", t.get("dor_violations"), "шт", "0",
                    _status(t.get("dor_violations"), lambda x: x == 0, lambda x: x <= 5),
                    ("Как колонка DoR структуры 925: ровно один dmp-*, оценка до 6 SP, DoD в описании, у ошибки «Что сломалось», "
                     "у dm-data «Источник» и «Данные», у dmp-sup срок (кроме dm-alert); у DM ещё эпик, компонент и заказчик. "
                     "Полный DoR - со спринтов от 14.12.2026, раньше только оценка, dmp-*, эпик и компонент. "
                     + dor_reasons(cur) + "Список внизу")),
                             sprint_tasks))
    prev_row = closed[-1] if closed and closed[-1] is not cur else (closed[-2] if len(closed) > 1 else None)
    if prev_row is not None and bool(proc.get("dor_full")) != bool((prev_row.process_json or {}).get("dor_full")):
        out[-1]["num_before"] = None  # the DoR changed between the sprints: «было N» would compare two rules
    if "external" in proc:
        v = len(proc.get("external") or [])
        out.append(_row("Груминг", "Внешние тикеты без задачи в DM", v, "шт", "0", _zero(v),
                        "Тикеты в чужих проектах на нас без зеркальной задачи в DM (фильтр 58785)"))
    # -- code review ------------------------------------------------------
    def few(status: int | None, n: Any) -> int | None:
        # A percentile of a handful of MRs is noise: grey below PERCENTILE_MIN_N.
        return None if n is not None and n < PERCENTILE_MIN_N else status

    def n_note(n: Any, still: Any, what: str) -> str:
        if n is None:
            return ""
        un = rv.get("merged_unreviewed") or 0
        tail = f" {un} MR смержены без ревью, в расчёт не вошли." if un else ""
        when = "на сейчас" if cur.state == "active" else "на конец спринта"
        return f" По {n} MR, из них {still or 0} {what}: их ожидание {when} входит в расчёт." + tail

    out.append(_row("Код-ревью", "Время до первого ответа ревьюера (P75)", rv.get("first_response_p75"), "дн.",
                    "до 1", few(_status(rv.get("first_response_p75"), lambda x: x <= 1, lambda x: x <= 2),
                                rv.get("first_response_n")),
                    f"75% MR получают первый комментарий или аппрув быстрее. "
                    f"P50 {rv.get('first_response_p50')}, P90 {rv.get('first_response_p90')} раб. дн."
                    + n_note(rv.get("first_response_n"), rv.get("first_response_open"), "без ответа")))
    out.append(_row("Код-ревью", "Мерж MR от готовности (P75)", rv.get("merge_p75"), "дн.",
                    "до 4", few(_status(rv.get("merge_p75"), lambda x: x <= 4, lambda x: x <= 6), rv.get("merge_n")),
                    f"75% MR спринта смержены быстрее или ещё открыты меньше этого (открытые входят со своим "
                    f"возрастом): от выхода из Draft до мержа, в рабочих днях. "
                    f"P50 {rv.get('merge_p50')}, P90 {rv.get('merge_p90')} раб. дн."
                    + n_note(rv.get("merge_n"), rv.get("merge_open"), "открыты")))
    if rv.get("waiting_count") is not None:
        n_open = len(((rv.get("lists") or {}).get("open")) or [])
        out.append(of_total(_row("Код-ревью", "MR ждут первого ответа ревьюера дольше 1 раб. дн.", rv.get("waiting_count"),
                        "шт", "0", _zero(rv.get("waiting_count")),
                        "Открытые MR не в Draft без комментария или апрува ревьюера дольше рабочего дня. "
                        "Список - в таблице «MR ждут ответа» внизу"), n_open))
    out.append(_row("Код-ревью", "MR дольше 4 раб. дн. от создания до мержа", rv.get("over4_count"), "шт", "0",
                    _zero(rv.get("over4_count")), "Включая ещё открытые старше 4 дней. Список внизу"))
    out.append(_row("Код-ревью", "MR смержены меньше чем с 2 апрувами", rv.get("no_review_pct"), "%", "до 10%",
                    _status(rv.get("no_review_pct"), lambda x: x <= 10, lambda x: x <= 20),
                    "Командные соглашения: для мержа 2 апрува людей (AI-бот не считается). "
                    "Срочный фикс иногда мержат раньше, поэтому норма не 0"))
    out.append(_row("Код-ревью", "Комментируют ревью", rv.get("commenters"), "чел.", "от 4",
                    _status(rv.get("commenters"), lambda x: x >= 4, lambda x: x >= 3),
                    "Сколько людей написали 3 и больше комментариев в чужих MR за спринт (AI-бот не считается)"))
    # Style of comments, not a fault: no colour, or it teaches not to use blocking where needed.
    out.append(_row("Код-ревью", "Доля blocking в комментариях", rv.get("blocking_pct"), "%", "без нормы", None,
                    "Blocking держит MR до решения автора комментария; по конвенции его ставят, только когда "
                    "без правки мержить нельзя. Комментарии с 16.11.2026"))
    # A signal, not a goal: with a norm it teaches to write empty «LGTM» comments.
    out.append(_row("Код-ревью", "Автоапрувы", rv.get("empty_approvals_pct"), "%", "без нормы", None,
                    "Апрув без единого комментария апрувера в MR больше 50 изменённых строк. Сигнал без "
                    "нормы: внимательное ревью без замечаний выглядит так же"))
    out.append(_row("Код-ревью", "Комментарии ревью не по конвенции", _nonconv(rv), "%", "до 20%",
                    _status(_nonconv(rv), lambda x: x <= 20, lambda x: x <= 50),
                    f"Без префикса nit / issue / question / suggestion / praise. "
                    f"Всего комментариев ревьюеров: {rv.get('comments')}"))
    out.append(_row("Код-ревью", "Нарушения правил blocking-комментариев", rv.get("blocking_violations"), "шт",
                    "0", _zero(rv.get("blocking_violations")),
                    "Blocking закрыл не его автор или MR смержен с открытым blocking"))
    out.append(_row("Код-ревью", "MR без задачи в названии или ветке", t.get("mr_no_task"), "шт", "0",
                    _zero(t.get("mr_no_task")), "Правило: каждый MR привязан к своей задаче DM/BOTS. Считаются смерженные в спринте и открытые "
                    "не Draft моложе месяца. Открытые старше месяца - в «Брошенных MR» на вкладке Дежурство. Список внизу"))
    # -- production and duty ------------------------------------------------
    base = Baseline(rows, cur)

    def usual(key: str) -> float | None:
        return base.value(key)

    def usual_norm(key: str) -> str:
        return base.norm(key)

    def not_above_usual(v: Any, key: str) -> int | None:
        return base.status(v, key)

    bg = proc.get("bugs") or {}
    if bg:
        running = cur.state == "active"
        out.append(_row("Эксплуатация", "Баги на проде", bg.get("prod"), "шт", base.norm("bugs_prod", running),
                        base.status(bg.get("prod"), "bugs_prod", running),
                        f"Метка dm-prod-bug или тип «Ошибка», созданы в спринте; из них Blocker/Critical "
                        f"{bg.get('prod_urgent')}. Норма - верхняя граница обычного: {usual_norm('bugs_prod')}. "
                        f"Закрыто {bg.get('closed')}"
                        + (f", починенные в спринте баги чинили медианно {bg.get('fix_wd_median')} раб. дн. от создания "
                           f"(по {bg.get('fix_n', '-')}). " if bg.get('fix_wd_median') is not None
                           else ", починенных в спринте багов нет. ")
                        + f"Открыто {bg.get('open')}"
                        + (f", возраст P85 {bg.get('open_age_p85')} раб. дн. " if bg.get('open_age_p85') is not None else ". ")
                        + f"QA нашёл на регрессе (dm-qa-bug): {bg.get('qa')}"))
    req = proc.get("requests") or {}
    if req:
        chans = ", ".join(f"{k} {v['in_time']}/{v['total']}" for k, v in (req.get("per_channel") or {}).items()
                          if v.get("total"))
        out.append(_row("Обращения", "Ответ заказчику за 4 раб. ч", req.get("in_time_pct"), "%",
                        "от 95%", _status(req.get("in_time_pct"), lambda x: x >= 95, lambda x: x >= 80),
                        f"Всего {req.get('total')} от людей вне команды" + (f" (в срок/всего: {chans})" if chans else "")
                        + ". Ответ = сообщение команды в треде обращения. Первый ответ медианно (неотвеченные - с ожиданием на сейчас) "
                        f"{req.get('first_answer_wh_median')} раб. ч; без ответа {req.get('total', 0) - req.get('answered', 0)}; "
                        f"с задачей в Jira {req.get('with_task_pct')}%"))
    dn = proc.get("duty_now")
    if isinstance(dn, dict):
        row = _row("Дежурство", "Дежурный", None, "", "", dn.get("status"),
                   "Исполнитель открытой задачи смены (dm-duty). Зелёная, если с ней совпадают группа dm-duty "
                   "у core-dino и ответ «взял» в треде передачи в data-mining-this")
        row["value"] = dn.get("login") or "-"
        row["norm_note"] = dn.get("reason") or "записи совпадают"
        row["num_before"] = None
        out.append(row)
    rq = proc.get("requests_queue")
    if isinstance(rq, dict):
        out.append(_row("Обращения", "Обращения висят", rq.get("hanging"), "шт", "0", _zero(rq.get("hanging")),
                        "Открытые обращения без открытой задачи в Jira: взяты в работу больше рабочего дня "
                        f"назад или больше рабочего дня никем не взяты. Всего открыто: {rq.get('open')}. Список внизу"))
    al = proc.get("alerts") or {}

    def duty(status: int | None) -> int | None:
        # Graded even before the duty process starts: until then the team ignores the colour.
        return status

    if al:
        miss = al.get("unavailable") or []
        out.append(_row("Дежурство", "Алерты с реакцией в срок", al.get("in_time_pct"), "%",
                        "от 95%", duty(_status(al.get("in_time_pct"), lambda x: x >= 95, lambda x: x >= 80)),
                        f"Статус человека на алерте (👀, ✅ или 🚧) за 4 раб. ч, за 1 в krusenstern-high-sla-alerts и в data-mining-alerts, если сервис DM на проде лёг "
                        f"или остановлен регулярный сбор Rainbow "
                        f"(пришёл ночью или в выходной - до 12:00 следующего рабочего дня, то есть 2 часа от начала рабочего дня дежурного). "
                        f"Отреагировали на {al.get('reacted', '-')} из {al.get('total')}, из них медианно "
                        + (f"за {al.get('reaction_wh_median'):g} раб. ч" if al.get('reaction_wh_median') is not None else "- реакций ещё нет")
                        + (f". Нет доступа к: {', '.join(miss)}" if miss else "")))
        if al.get("not_taken") is not None:
            out.append(_row("Дежурство", "Алерты не взяты", al.get("not_taken"), "шт", "0",
                            duty(_zero(al.get("not_taken"))),
                            "Без 👀, ✅ и 🚧 от человека, срок реакции прошёл. Погасшие (:done:) "
                            f"до того, как их взяли, не считаются. В работе сейчас: {al.get('in_work')}. Список внизу"))
            out.append(_row("Дежурство", "Алерты взяты и висят", al.get("hanging"), "шт", "0",
                            duty(_zero(al.get("hanging"))),
                            "Взяты (👀), но больше рабочего дня без ✅ или 🚧. Список внизу"))
        if al.get("construction_no_task") is not None:
            out.append(_row("Дежурство", "Алерт 🚧 без задачи", al.get("construction_no_task"), "шт", "0",
                            duty(_zero(al.get("construction_no_task"))),
                            "Алерты с 🚧 без ✅, в треде которых нет задачи DM или BOTS или все задачи "
                            "уже закрыты. Список внизу"))
        if proc.get("mr_hygiene") is not None:
            n_mr = len(proc.get("mr_hygiene") or [])
            out.append(_row("Дежурство", "Брошенные MR", n_mr, "шт", "0", duty(_zero(n_mr)),
                            "Открытые MR в группах команды старше месяца или по закрытым задачам. "
                            "Дежурный раз в неделю пишет авторам: закрыть или довести. Список внизу"))
        out.append(_row("Дежурство", "Алертов в неделю", al.get("per_week"), "шт",
                        usual_norm("alerts_per_week") if usual("alerts_per_week") is not None
                        else base.note("alerts_per_week"),
                        duty(not_above_usual(al.get("per_week"), "alerts_per_week")),
                        "Шум в каналах дежурного. База - спринты с тем же набором каналов, что сейчас. По каналам: "
                        + ", ".join(f"{k} {v}" for k, v in (al.get("per_channel") or {}).items())))
    if proc.get("krus_open") is not None:
        out.append(_row("Дежурство", "Открыто в krusenstern-prod-alerts", proc.get("krus_open"), "шт", "0",
                        duty(_zero(proc.get("krus_open"))),
                        "Закреплённые посты канала: Алертилка держит алерт закреплённым, пока он не решён. "
                        "Цель процесса - пустой канал"))
    ch = proc.get("challenge")
    if isinstance(ch, dict):
        out.append(challenge_row(ch))
    debt = proc.get("debt") or {}
    if debt:
        for kind, title in (("tech", "Открытый техдолг (dmp-tech)"), ("sup", "Открытый саппорт (dmp-sup)")):
            came, went = debt.get(f"{kind}_in"), debt.get(f"{kind}_out")
            if came is None:  # computed before the flow was kept
                status, norm = not_above_usual(debt.get(f"{kind}_open"), f"{kind}_open"), usual_norm(f"{kind}_open")
            else:
                # A stock is not managed inside a sprint: what matters is whether it grows.
                status = OK if went >= came else (WATCH if went >= came / 2 else BAD)
                norm = "закрыто не меньше, чем пришло"
            row = _row("Бэклог", title, debt.get(f"{kind}_open"), "шт", norm, status,
                       (f"За спринт пришло {came}, закрыто {went}. " if came is not None else "")
                       + f"Возраст открытых: медиана {debt.get(f'{kind}_age_median')}, "
                       f"P85 {debt.get(f'{kind}_age_p85')} дн.")
            if came is not None:
                row["norm_note"] = f"пришло {came}, закрыто {went}"
            out.append(row)
        if debt.get("sup_overdue") is not None:
            row = _row("Бэклог", "Саппорт просрочен", debt.get("sup_overdue"), "шт", "0", _zero(debt.get("sup_overdue")),
                       "Открытые dmp-sup с Due Date в прошлом: срок - обещание заказчику, как ответ за 4 часа. "
                       + (f"Закрыто в срок за спринт: {debt.get('sup_in_time_pct'):g}%. " if debt.get('sup_in_time_pct') is not None
                          else "За спринт не закрыто ни одной задачи саппорта со сроком. ")
                       + "Список внизу")
            out.append(row)
    # -- pace of the running sprint and open prod bugs -----------------------
    out.append(_row("Ведение спринта", "Темп спринта", pace_pct(cur, t), "%", "от 90%",
                    _status(pace_pct(cur, t), lambda x: x >= 90, lambda x: x >= 70),
                    "Закрыто SP из плана / сколько ожидалось к сегодня: каждый делает свои задачи "
                    "по одной, от мелких к крупным, 1 SP = 1 рабочий день. Только у идущего спринта"))
    if bg:
        opened = bg.get("open_list") or []
        urgent = sum(1 for b in opened if b.get("priority") in ("Blocker", "Critical"))
        row = _row("Эксплуатация", "Открытые баги прода", len(opened), "шт", "0 Blocker/Critical",
                   BAD if urgent else OK,
                   f"Открыто {'сейчас' if running else 'на конец спринта'}: {len(opened)}, из них Blocker/Critical: {urgent}")
        row["norm_note"] = f"Blocker/Critical: {urgent}, норма: 0"
        out.append(row)
    # -- retro --------------------------------------------------------------
    if retro:
        med = retro.get("closed_sprints_median")
        out.append(_row("Ретро", "Договорённости ретро переехали", retro.get("carried"),
                        "шт", "0", _zero(retro.get("carried")),
                        "retro-action-item, не закрытые к концу спринта"
                        + (f". Обычно закрываем за {med:g} спр." if med else "")))
    return mark_failed_sources(no_arrows_while_running(out, running), proc.get("failed_sources") or [])


# Which tiles a source feeds: when it failed in the last run they go grey, not 0 or green.
SOURCE_ROWS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # source: (processes, metric prefixes)
    "gitlab": (("Код-ревью",), ("MR без задачи",)),
    "worklog": (("Дейли",), ("Задачи, оценённые точно", "Задачи в работе без движения")),
    "bugs": ((), ("Баги на проде", "Открытые баги прода")),
    # Working days come from the hardcoded calendar: past its last year every day count is off.
    "calendar": (("Дейли",), ("Задачи в работе без движения", "Темп спринта", "Закрыто в последние")),
}
SOURCE_NAMES = {"gitlab": "GitLab", "worklog": "списаний времени", "bugs": "по багам",
                "calendar": "производственного календаря"}


def mark_failed_sources(rows: list[dict[str, Any]], failed: list[str]) -> list[dict[str, Any]]:
    for src in failed:
        procs, prefixes = SOURCE_ROWS.get(src, ((), ()))
        for r in rows:
            if r["process"] in procs or any(r["metric"].startswith(p) for p in prefixes):
                r["status"] = None
                r["norm_note"] = f"нет данных {SOURCE_NAMES.get(src, src)}"
    return rows


# (chart, series, source: p = pipeline / t = process trend, field, unit)
TREND_SERIES: list[tuple[str, str, str, str, str]] = [
    ("Обещание", "Обычно закрываем", "p", "typical_sp", "SP"),
    ("Обещание", "План на старте", "p", "planned_sp", "SP"),
    ("Обещание", "Закрыто всего", "p", "done_sp", "SP"),
    ("Обещание", "Закрыто из плана", "p", "done_planned_sp", "SP"),
    ("Выполнение", "Выполнение плана", "p", "commitment_pct", "%"),
    ("Влёты", "Влетело", "p", "added_count", "задач"),
    ("Влёты", "В обход правила", "p", "scope_violations", "задач"),
    ("Влёты", "Убрали из спринта", "p", "removed_count", "задач"),
    ("Время", "Списано", "p", "logged_hours", "ч"),
    ("Время", "Мимо доски", "p", "invisible_hours", "ч"),
    ("Время", "Видно времени", "p", "visible_pct", "%"),
    ("Ревью: скорость", "Старт ревью, P75", "t", "first_response_p75", "дн."),
    ("Ревью: скорость", "Мерж, P75", "t", "merge_p75", "дн."),
    ("Ревью: нарушения", "Без ревью", "t", "no_review_pct", "%"),
    # Signals without a norm (М10, М11): the chart is «Ревью: нарушения и сигналы».
    ("Ревью: нарушения", "Доля blocking", "t", "blocking_pct", "%"),
    ("Ревью: нарушения", "Автоапрувы", "t", "empty_approvals_pct", "%"),
    ("Ревью: цикл", "Ответ → мерж, P75", "t", "cycle_p75", "дн."),
    ("Ревью: цикл", "Раундов, P75", "t", "rounds_p75", ""),
    ("Комментируют ревью", "Комментируют", "t", "commenters", "чел."),
    ("Ревью: нарушения", "MR > 4 дн.", "t", "over4_pct", "%"),
    ("Ревью: нарушения", "Не по конвенции", "t", "nonconv_pct", "%"),
    ("Ретро", "Новые договорённости", "t", "retro_new", "шт"),
    ("Ретро", "Переехавшие", "t", "retro_carried", "шт"),
    # Of the previous retro's agreements, closed by this sprint's end (the rule: by the next retro).
    ("Ретро", "Закрытые", "t", "retro_prev_closed_pct", "%"),
    ("Баланс", "bus", "t", "bus_pct", "%"),
    ("Баланс", "без метки", "t", "other_pct", "%"),
    ("Баланс", "tech", "t", "tech_pct", "%"),
    ("Баланс", "sup", "t", "sup_pct", "%"),
    ("Цели спринта", "Закрыто целей", "t", "goal_pct", "%"),
    ("Вылеты", "To Do", "t", "punted_todo_sp", "SP"),
    ("Вылеты", "In Progress", "t", "punted_progress_sp", "SP"),
    ("Вылеты", "Review", "t", "punted_review_sp", "SP"),
    ("Вылеты", "Test", "t", "punted_test_sp", "SP"),
    ("Вылеты", "Ожидание", "t", "punted_waiting_sp", "SP"),
    ("Влёты: SP", "Доля SP на влёты", "p", "added_sp_pct", "%"),
    ("Влёты: SP", "Закрыто из влетевших", "p", "added_done_pct", "%"),
    ("Влёты: SP", "Доля часов на влёты", "p", "unplanned_pct", "%"),
    ("Время в статусах", "In Progress, P85", "t", "status_ip_p85", "дн."),
    ("Время в статусах", "Review, P85", "t", "status_review_p85", "дн."),
    ("Время в статусах", "Test, P85", "t", "status_test_p85", "дн."),
    ("WIP", "В работе на человека", "t", "wip_per_person", "задач"),
    ("Возраст задач", "В работе, медиана", "t", "open_age_median", "дн."),
    # Kanban Guide cycle time: first In Progress -> Done, issues closed in the sprint.
    ("Время цикла", "P50", "t", "cycle_p50", "дн."),
    ("Время цикла", "P85", "t", "cycle_p85", "дн."),
    ("Время цикла", "До 2 SP, P85", "t", "cycle_small_p85", "дн."),
    ("Время цикла", "Больше 2 SP, P85", "t", "cycle_big_p85", "дн."),
    ("Возвраты и ожидание", "С возвратами", "t", "return_pct", "%"),
    ("Возвраты и ожидание", "Ожидание в цикле", "t", "wait_pct", "%"),
    # Shares of the summed time of merged MRs: P75 of the parts do not add up, shares do.
    ("Кто держит MR", "Ждёт ревьюеров", "t", "reviewer_share_pct", "%"),
    ("Кто держит MR", "Ждёт автора", "t", "author_share_pct", "%"),
    ("Концентрация ревью", "У самого активного ревьюера", "t", "top_reviewer_pct", "%"),
    ("Вход в процесс", "Без спринта", "t", "no_sprint", "шт"),
    ("Вход в процесс", "В пещере", "t", "cave_open", "шт"),
    ("Вход в процесс, дн.", "Возраст пещеры, P85", "t", "cave_age_p85", "кал. дн."),
    ("Вход в процесс, дн.", "До оценки, P85", "t", "estimate_lag_p85", "кал. дн."),
    ("Вход в процесс, дн.", "Саппорт до закрытия, P85", "t", "sup_lead_p85", "кал. дн."),
    ("Размер MR", "P50", "t", "size_p50", "строк"),
    ("Размер MR", "P75", "t", "size_p75", "строк"),
    ("Размер MR", "Больше 400 строк", "t", "size_big_pct", "%"),
    ("Равномерность", "Последние 2 дня", "t", "tail_pct", "%"),
    ("Баги", "На проде", "t", "bugs_prod", "шт"),
    ("Баги", "Из них Blocker/Critical", "t", "bugs_prod_urgent", "шт"),
    ("Баги", "Нашёл QA", "t", "bugs_qa", "шт"),
    ("Баги: починка", "Медиана", "t", "bugs_fix_wd", "дн."),
    ("Глубина бэклога", "Глубина", "t", "backlog_depth", "спр."),
    ("Техдолг и саппорт", "Техдолг", "t", "tech_open", "шт"),
    ("Техдолг и саппорт", "Саппорт", "t", "sup_open", "шт"),
    ("Техдолг и саппорт", "Саппорт в срок", "t", "sup_in_time_pct", "%"),
    ("Обращения", "Взяты в срок", "t", "requests_in_time_pct", "%"),
    ("Обращения: ответ", "Медиана", "t", "requests_wh", "ч"),
    ("Оценка", "Точно оценено", "t", "estimate_accurate_pct", "%"),
    ("Оценка: разброс", "Разброс ≥ x3", "t", "poker_big_spread", "шт"),
    ("Алерты", "В неделю", "t", "alerts_per_week", "шт"),
    ("Алерты", "Не взяты", "t", "alerts_not_taken", "шт"),
    ("Алерты", "Висят", "t", "alerts_hanging", "шт"),
    ("Алерты без канала", "Без канала", "t", "krus_open", "шт"),
    ("Задачи по алертам", "Создано", "t", "alert_tasks_created", "шт"),
    ("Задачи по алертам", "Закрыто", "t", "alert_tasks_closed", "шт"),
    ("Задачи по алертам", "Открыто на конец", "t", "alert_tasks_open", "шт"),
    ("Алерты: реакция", "В срок", "t", "alerts_in_time_pct", "%"),
]


# Norms for the median tiles next to the trend charts: (norm text, rule).
# A rule gets the series median ``m``, all medians ``M`` (by field) and the
# trend ``(recent, before)`` = medians of the last 3 and the 3 before them.
Medians = dict[str, float | None]
Trend = tuple[float | None, float | None]
Rule = Callable[[float, Medians, Trend], int | None]


def _ratio(a: str, b: str, ok: float, watch: float, upper: bool = False) -> Rule:
    """Volume against another volume: a / b at least ``ok`` (or at most, if ``upper``)."""
    def rule(m: float, med: Medians, _t: Trend) -> int | None:
        x = _num(med.get(a))
        y = _num(med.get(b))
        if x is None or not y:
            return None
        r = x / y
        if upper:
            return _status(r, lambda v: v <= ok, lambda v: v <= watch)
        return _status(r, lambda v: v >= ok, lambda v: v >= watch)
    return rule


def _share(key: str, total: list[str], ok: float, watch: float) -> Rule:
    """Share of the series in a sum of other medians, in %: at most ``ok``."""
    def rule(m: float, med: Medians, _t: Trend) -> int | None:
        tot = sum(_num(med.get(k)) or 0 for k in total)
        if not tot:
            return None
        return _status(100 * m / tot, lambda v: v <= ok, lambda v: v <= watch)
    return rule


def _range(ok: Callable[[float], bool], watch: Callable[[float], bool]) -> Rule:
    return lambda m, _med, _t: _status(m, ok, watch)


def _div(a: Any, b: Any) -> float | None:
    a, b = _num(a), _num(b)
    return None if a is None or not b else a / b


def _flow_status(med: Medians, kind: str) -> int | None:
    came, went = _num(med.get(f"{kind}_in")), _num(med.get(f"{kind}_out"))
    if came is None or went is None:
        return None
    return OK if went >= came else (WATCH if went >= came / 2 else BAD)


MEDIAN_RULES: dict[str, tuple[str, Rule | None]] = {
    # One rule with «Сводка»: (plan + mid-sprint additions) against what was closed.
    "planned_sp": ("до ×1.1", lambda _m, med, _t: _status(
        _div((_num(med.get("planned_sp")) or 0) + (_num(med.get("added_sp")) or 0), med.get("done_sp")),
        lambda v: v <= 1.1, lambda v: v <= 1.3)),
    "done_sp": ("от 90%", _ratio("done_sp", "planned_sp", 0.9, 0.75)),
    "done_planned_sp": ("от 90%", _ratio("done_planned_sp", "done_sp", 0.9, 0.75)),
    "commitment_pct": ("80-100%", _range(lambda x: 80 <= x <= 105, lambda x: x >= 65)),
    "added_count": ("", None),  # judged by the quarter baseline (QUARTER_KEYS)
    "scope_violations": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "removed_count": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "logged_hours": ("от 80%", lambda _m, med, _t: _status(
        med.get("visible_pct"), lambda x: x >= 80, lambda x: x >= 60)),
    "invisible_hours": ("до 20%",
                        _share("invisible_hours", ["logged_hours", "invisible_hours"], 20, 40)),
    "visible_pct": ("от 80%", _range(lambda x: x >= 80, lambda x: x >= 60)),
    "first_response_p75": ("до 1", _range(lambda x: x <= 1, lambda x: x <= 2)),
    "merge_p75": ("до 4", _range(lambda x: x <= 4, lambda x: x <= 6)),
    "no_review_pct": ("до 10%", _range(lambda x: x <= 10, lambda x: x <= 20)),
    "cycle_p75": ("до 2", _range(lambda x: x <= 2, lambda x: x <= 4)),
    "rounds_p75": ("до 2", _range(lambda x: x <= 2, lambda x: x <= 3)),
    "commenters": ("от 4", _range(lambda x: x >= 4, lambda x: x >= 3)),
    "over4_pct": ("0%", _range(lambda x: x == 0, lambda x: x <= 10)),
    "nonconv_pct": ("до 20%", _range(lambda x: x <= 20, lambda x: x <= 50)),
    "retro_new": ("от 1", _range(lambda x: x >= 1, lambda x: x >= 0.5)),
    "retro_carried": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "retro_prev_closed_pct": ("от 90%", _range(lambda x: x >= 90, lambda x: x >= 60)),
    "bus_pct": ("50% ±10", _range(lambda x: 40 <= x <= 60, lambda x: 30 <= x <= 70)),
    "tech_pct": ("20% ±10", _range(lambda x: 10 <= x <= 30, lambda x: x <= 40)),
    "sup_pct": ("30% ±10", _range(lambda x: 20 <= x <= 40, lambda x: 10 <= x <= 50)),
    "goal_pct": ("100%", _range(lambda x: x >= 100, lambda x: x >= 50)),
    "punted_todo_sp": ("до 5%", _share("punted_todo_sp", ["planned_sp"], 5, 10)),
    "punted_progress_sp": ("до 5%", _share("punted_progress_sp", ["planned_sp"], 5, 10)),
    "punted_review_sp": ("до 5%", _share("punted_review_sp", ["planned_sp"], 5, 10)),
    "punted_test_sp": ("до 5%", _share("punted_test_sp", ["planned_sp"], 5, 10)),
    "punted_waiting_sp": ("до 5%", _share("punted_waiting_sp", ["planned_sp"], 5, 10)),
    "tail_pct": (f"до {TAIL_NORM_PCT:g}%", _range(lambda x: x <= TAIL_NORM_PCT, lambda x: x <= TAIL_WATCH_PCT)),
    "bugs_prod": ("", None),
    "bugs_prod_urgent": ("0", _range(lambda x: x == 0, lambda x: x <= 1)),
    "bugs_fix_wd": ("до 5 дн.", _range(lambda x: x <= 5, lambda x: x <= 10)),
    "backlog_depth": ("1-3", lambda m, _med, _t: depth_status(m)),
    # One rule with «Сводка»: a stock is judged by its flow - closed not less than came in.
    "tech_open": ("закрыто ≥ пришло", lambda _m, med, _t: _flow_status(med, "tech")),
    "sup_open": ("закрыто ≥ пришло", lambda _m, med, _t: _flow_status(med, "sup")),
    "requests_in_time_pct": ("от 95%", _range(lambda x: x >= 95, lambda x: x >= 80)),
    "requests_wh": ("до 4 ч", _range(lambda x: x <= 4, lambda x: x <= 8)),
    # One rule with «Сводка»: while the time is not fully logged the fact is too low - grey.
    "estimate_accurate_pct": ("от 70%", lambda m, med, _t: None if (_num(med.get("visible_pct")) or 0) < VISIBLE_OK_PCT
                              else _status(m, lambda x: x >= 70, lambda x: x >= 50)),
    "poker_big_spread": ("0", _range(lambda x: x == 0, lambda x: x <= 1)),
    "alerts_per_week": ("", None),
    "alerts_no_status": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "alerts_not_taken": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "alerts_hanging": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "krus_open": ("0", _range(lambda x: x == 0, lambda x: x <= 2)),
    "alert_tasks_created": ("", None),
    "alert_tasks_closed": ("", None),
    "alert_tasks_open": ("", None),
    "alerts_in_time_pct": ("от 95%", _range(lambda x: x >= 95, lambda x: x >= 80)),
}
def _part(a: str, b: list[str], what: str, times: bool = False) -> Callable[[Medians], str | None]:
    """«48% плана»: what the colour is about, for tiles judged by a ratio."""
    def text(med: Medians) -> str | None:
        x = _num(med.get(a))
        y = sum(_num(med.get(k)) or 0 for k in b)
        if x is None or not y:
            return None
        return f"×{x / y:.1f} {what}" if times else f"{100 * x / y:.0f}% {what}"
    return text


def _load_text(med: Medians) -> str | None:
    x = _div((_num(med.get("planned_sp")) or 0) + (_num(med.get("added_sp")) or 0), med.get("done_sp"))
    return None if x is None else f"×{x:.1f} с влётами от закрытого"


# The number the colour is based on, when it is not the tile's own number.
MEDIAN_CONTEXT: dict[str, Callable[[Medians], str | None]] = {
    "planned_sp": _load_text,
    "tech_open": lambda med: f"пришло {_fmt(med.get('tech_in'), '')}, закрыто {_fmt(med.get('tech_out'), '')}"
    if med.get("tech_in") is not None else None,
    "sup_open": lambda med: f"пришло {_fmt(med.get('sup_in'), '')}, закрыто {_fmt(med.get('sup_out'), '')}"
    if med.get("sup_in") is not None else None,
    "done_sp": _part("done_sp", ["planned_sp"], "плана"),
    "done_planned_sp": _part("done_planned_sp", ["done_sp"], "закрытого"),
    "logged_hours": lambda med: (None if med.get("visible_pct") is None
                                 else f"{med['visible_pct']:.0f}% доступного"),
    "invisible_hours": _part("invisible_hours", ["logged_hours", "invisible_hours"], "времени"),
    "retro_prev_closed_pct": lambda med: "из договорённостей прошлого ретро",
    **{k: _part(k, ["planned_sp"], "плана")
       for k in ("punted_todo_sp", "punted_progress_sp", "punted_review_sp", "punted_test_sp",
                 "punted_waiting_sp")},
}

MEDIAN_DIRS: dict[str, Direction] = {
    "planned_sp": "down", "done_sp": "up", "done_planned_sp": "up", "commitment_pct": (80, 100),
    "added_count": "down", "scope_violations": "down", "removed_count": "down",
    "logged_hours": "up", "invisible_hours": "down", "visible_pct": "up",
    "first_response_p75": "down", "merge_p75": "down", "no_review_pct": "down",
    "blocking_pct": "down", "empty_approvals_pct": "down", "cycle_p75": "down", "rounds_p75": "down",
    "commenters": "up", "over4_pct": "down", "nonconv_pct": "down",
    "retro_new": "up", "retro_carried": "down", "retro_prev_closed_pct": "up",
    "bus_pct": (40, 60), "tech_pct": (10, 30), "sup_pct": (20, 40), "goal_pct": "up",
    "punted_todo_sp": "down", "punted_progress_sp": "down", "punted_review_sp": "down",
    "punted_test_sp": "down", "punted_waiting_sp": "down", "tail_pct": "down", "bugs_prod": "down",
    "bugs_prod_urgent": "down", "bugs_fix_wd": "down", "backlog_depth": (1, 3),
    "tech_open": "down", "sup_open": "down", "sup_in_time_pct": "up", "requests_in_time_pct": "up", "requests_wh": "down",
    "estimate_accurate_pct": "up", "poker_big_spread": "down",
    "alerts_per_week": "down", "alerts_no_status": "down", "alerts_in_time_pct": "up",
    "alerts_not_taken": "down", "alerts_hanging": "down", "krus_open": "down",
    "alert_tasks_created": "down", "alert_tasks_closed": "up", "alert_tasks_open": "down",
    "added_sp_pct": "down", "added_done_pct": "up", "unplanned_pct": "down", "other_pct": "down", "status_ip_p85": "down",
    "status_review_p85": "down", "status_test_p85": "down", "wip_per_person": "down",
    "open_age_median": "down", "cycle_p50": "down", "cycle_p85": "down", "cycle_small_p85": "down",
    "cycle_big_p85": "down", "no_return_pct": "up", "return_pct": "down", "wait_pct": "down", "size_p50": "down", "size_p75": "down",
    "size_big_pct": "down", "reviewer_side_p75": "down", "author_side_p75": "down", "reviewer_share_pct": "down", "author_share_pct": "down", "top_reviewer_pct": "down", "no_sprint": "down", "cave_open": "down",
    "cave_age_p85": "down", "estimate_lag_p85": "down", "sup_lead_p85": "down",
}


def _norm_line(norm: str, context: str | None) -> str:
    if not norm:
        return "\u00a0"
    return f"{context}, норма: {norm}" if context else f"норма: {norm}"


# Judged against the previous quarter's median (Baseline), like the tiles on top.
QUARTER_KEYS = {"added_count", "bugs_prod", "alerts_per_week"}
MEDIAN_MIN_SPRINTS = 3  # a median of fewer sprints is noise: grey
ARROW_NOISE_K = 2  # the median arrow (3 sprints against 3) shows only a step above 2 usual moving ranges


def median_tiles(pipe: list[dict[str, Any]], proc: list[dict[str, Any]],
                 chart: str = "", base: Baseline | None = None) -> list[dict[str, Any]]:
    """Median of each trend series over the given closed sprints, with a verdict.

    ``status`` 0/1/2/3 (3 = grey), ``norm`` = «норма: ...», ``label`` = the value and
    ``arrow`` the trend arrow laid over it (see ``with_arrow``): the median of the last 3
    sprints against the 3 before them; ``arrow_status`` 0 = towards the norm, 2 = away.
    """
    def series(src: str, key: str) -> list[float]:
        data = pipe if src == "p" else proc
        return [v for v in (_num(d.get(key)) for d in data) if v is not None]

    med = {key: _median(series(src, key)) for _g, _l, src, key, _u in TREND_SERIES}
    for extra in ("added_sp", "tech_in", "tech_out", "sup_in", "sup_out"):
        med.setdefault(extra, _median(series("p" if extra == "added_sp" else "t", extra)))
    out = []
    for group, label, src, key, unit in TREND_SERIES:
        if chart and group != chart:
            continue
        data = pipe if src == "p" else proc
        vals = series(src, key)
        m = _median(vals)
        last = _num(data[-1].get(key)) if data else None
        tail = [_num(d.get(key)) for d in data]
        recent = _median([v for v in tail[-3:] if v is not None]) if len(tail) >= 6 else None
        before = _median([v for v in tail[-6:-3] if v is not None]) if len(tail) >= 6 else None
        mr = moving_range(vals)
        if recent is not None and before is not None and mr is not None and abs(recent - before) < ARROW_NOISE_K * mr:
            recent = before = None  # within the usual spread: no arrow
        norm, rule = MEDIAN_RULES.get(key, ("", None))
        status = rule(m, med, (recent, before)) if rule is not None and m is not None else None
        if key in QUARTER_KEYS and base is not None and base.value(key) is None and base.note(key):
            norm, status = base.note(key), None
        elif key in QUARTER_KEYS and base is not None and base.value(key) is not None:
            # The median is almost never above the upper limit: count the sprints above it.
            lim = base.value(key)
            above = sum(1 for v in tail[-HISTORY:] if v is not None and v > lim)
            norm = f"{above} из {len([v for v in tail[-HISTORY:] if v is not None])} выше {lim:g}"
            status = OK if above == 0 else (WATCH if above == 1 else BAD)
        if 0 < len(vals) < MEDIAN_MIN_SPRINTS:
            status = None
            norm = (norm + ", " if norm else "") + f"по {len(vals)} спр."
        text = _fmt(m, unit) if vals else "-"
        out.append({
            "chart": group, "metric": label, "name": f"{label}, {unit}", "value": m,
            "median": text, "last": _fmt(last, unit) if last is not None else "-",
            "last_sprint": data[-1]["sprint"] if data else "",
            **dict(zip(("label", "arrow"), with_arrow(text, _arrow(before, recent)), strict=True)),
            "arrow_status": toward(MEDIAN_DIRS.get(key), before, recent),
            "norm": _norm_line(norm, MEDIAN_CONTEXT[key](med) if key in MEDIAN_CONTEXT else None),
            "status": GREY if status is None else status,
        })
    return out


def burndown(rows: list[SprintMetricsRow], cur: SprintMetricsRow) -> list[dict[str, Any]]:
    """Burn-up of a sprint by working day: SP closed so far, the plan with what came in,
    and how the HISTORY closed sprints before it usually went (median % of the plan
    closed by the same working day, in this sprint's SP)."""
    def cumulative(row: SprintMetricsRow) -> list[float]:
        acc, out = 0.0, []
        for d in ((row.process_json or {}).get("evenness") or {}).get("days") or []:
            acc += d.get("pct") or 0.0
            out.append(acc)
        return out

    ev = {d["day"]: d for d in ((cur.process_json or {}).get("evenness") or {}).get("days") or []}
    planned = _num(_team(cur).get("planned_sp")) or 0.0
    idx = rows.index(cur)
    past = [cumulative(r) for r in [r for r in rows[:idx] if r.state == "closed"][-HISTORY:]]
    scope = (cur.process_json or {}).get("scope") or []
    today = date.today()
    out, closed = [], 0.0
    # Every day of the sprint (audit 23): closed stays empty after today, the plan and the
    # usual curve go to the end, so it is visible where the line has to come.
    for i, day in enumerate(_sprint_days(cur)):
        iso = day.isoformat()
        future = cur.state == "active" and day > today
        closed += (ev.get(iso) or {}).get("sp") or 0.0
        cut = min(iso, today.isoformat()) if cur.state == "active" else iso
        plan = planned + sum(_num(x.get("sp")) or 0.0 for x in scope if (x.get("added_at") or "")[:10] <= cut)
        usual = _median([c[i] for c in past if len(c) > i])
        out.append({"n": i + 1, "day": f"{iso[8:10]}.{iso[5:7]}", "closed": None if future else round(closed, 1),
                    "plan": round(plan, 1), "usual": round(usual * planned / 100, 1) if usual is not None else None})
    return out


# ------------------------------------------------------------------ router
class AnswerCache:
    """Keeps each endpoint's answer for ``ttl`` seconds, keyed by its query parameters.

    A dashboard fires the same request dozens of times (53 medians panels on «DM. Спринт»);
    the data changes every 30 minutes, so a short TTL costs nothing in freshness.
    Concurrent misses for one key wait for a single computation.
    """

    MAX_KEYS = 500

    def __init__(self, ttl: float) -> None:
        self.ttl = ttl
        self._data: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self._locks: dict[tuple[Any, ...], asyncio.Lock] = {}

    def _fresh(self, key: tuple[Any, ...]) -> tuple[bool, Any]:
        hit = self._data.get(key)
        if hit is not None and time.monotonic() - hit[0] < self.ttl:
            return True, hit[1]
        return False, None

    async def get(self, key: tuple[Any, ...], compute: Callable[[], Awaitable[Any]]) -> Any:
        if self.ttl <= 0:
            return await compute()
        ok, val = self._fresh(key)
        if ok:
            return val
        async with self._locks.setdefault(key, asyncio.Lock()):
            ok, val = self._fresh(key)
            if ok:
                return val
            val = await compute()
            if len(self._data) >= self.MAX_KEYS:
                now = time.monotonic()
                self._data = {k: v for k, v in self._data.items() if now - v[0] < self.ttl}
                self._locks = {k: v for k, v in self._locks.items() if k in self._data or k == key}
            self._data[key] = (time.monotonic(), val)
            return val

    def wrap(self, fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(fn)
        async def inner(**kwargs: Any) -> Any:
            return await self.get((fn.__name__, *sorted(kwargs.items())), lambda: fn(**kwargs))
        return inner


def build_router(factory: async_sessionmaker[AsyncSession], cache_seconds: float = 0,
                 jira_url: str = "", baseline_overrides: dict[str, float] | None = None) -> APIRouter:
    router = APIRouter()
    cached = AnswerCache(cache_seconds).wrap
    BASELINE_OVERRIDES.clear()
    BASELINE_OVERRIDES.update(baseline_overrides or {})
    # One read of the table for all endpoints within the TTL: on a cold cache every list
    # read it on its own (0.75-1.3 s each instead of 0.15 s).
    table = AnswerCache(cache_seconds)

    async def rows_sorted() -> list[SprintMetricsRow]:
        async def read() -> list[SprintMetricsRow]:
            async with session_scope(factory) as session:
                rows = list((await session.execute(select(SprintMetricsRow))).scalars().all())
            rows.sort(key=lambda r: (r.start_at is None, r.start_at))
            return rows
        return list(await table.get(("rows",), read))

    def pick(rows: list[SprintMetricsRow], sprint: str) -> SprintMetricsRow | None:
        if sprint in ("", "current"):
            act = [r for r in rows if r.state == "active"]
            return (act or rows or [None])[-1]
        for r in rows:
            if str(r.sprint_id) == sprint or _short(r.name) == sprint or r.name == sprint:
                return r
        return None

    @router.get("/api/flow/kpi")
    @cached
    async def kpi(sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        return sprint_kpi(rows, cur) if cur is not None else []

    @router.get("/api/flow/kpi/tiles")
    @cached
    async def kpi_tiles_api(sprint: str = "current", process: str = "") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        idx = rows.index(cur)
        prev = next((r for r in reversed(rows[:idx]) if r.state == "closed"), None)
        return kpi_tiles(sprint_kpi(rows, cur), process, sprint_kpi(rows, prev) if prev is not None else None)

    @router.get("/api/flow/kpi/canvas")
    @cached
    async def kpi_canvas_api(sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        idx = rows.index(cur)
        prev = next((r for r in reversed(rows[:idx]) if r.state == "closed"), None)
        history = [r for r in rows[:idx] if r.state == "closed"][-HISTORY - 1:]
        series: dict[int, list[float]] = {}
        for r in history:
            for x in sprint_kpi(rows, r):
                i = tile_index(x["metric"])
                if i is not None and x["num"] is not None:
                    series.setdefault(i, []).append(x["num"])
        noise = {i: m for i, v in series.items() if (m := moving_range(v)) is not None}
        return [kpi_canvas(sprint_kpi(rows, cur), sprint_kpi(rows, prev) if prev is not None else None, noise)]

    @router.get("/api/flow/grid")
    @cached
    async def grid(n: int = 12, by: str = "sprint", skip: str = "") -> list[dict[str, Any]]:
        """Status of every Сводка tile in each of the last n sprints (audit V5): a «tile x
        sprint» grid shows what burns every sprint and what burnt once. 0/1/2 = норма /
        внимание / плохо, 3 = нет данных; ``time`` = sprint start for a status history panel."""
        rows = await rows_sorted()
        out = []
        for r in rows[-n:]:
            tiles = {tile_index(x["metric"]): x for x in sprint_kpi(rows, r)}
            rec: dict[str, Any] = {"time": int(r.start_at.timestamp() * 1000) if r.start_at else None,
                                   "sprint": _chart_label(r)}
            for i, (_p, short) in enumerate(TILE_NAMES):
                x = tiles.get(i)
                rec[short] = GREY if x is None or x["status"] is None else x["status"]
            out.append(rec)
        if by != "tile":
            return out
        # Rows = tiles, columns = sprint names (audit 27); tiles without history go last.
        hidden = {x for x in skip.split(",") if x}
        table = []
        for _p, short in TILE_NAMES:
            if short in hidden:
                continue
            row: dict[str, Any] = {"Плитка": short}
            for rec in out:
                row[rec["sprint"]] = rec.get(short, GREY)
            table.append(row)
        closed_cols = {rec["sprint"] for rec, r in zip(out, rows[-n:], strict=False) if r.state == "closed"}

        def history(row: dict[str, Any]) -> int:
            # History = a verdict in closed sprints: a snapshot only the running sprint has is not one.
            return sum(1 for k, v in row.items() if k in closed_cols and v in (OK, WATCH, BAD))
        return sorted(table, key=lambda r: history(r) == 0)

    @router.get("/api/flow/burndown")
    @cached
    async def burndown_api(sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        return burndown(rows, cur) if cur is not None else []

    @router.get("/api/flow/balance")
    @cached
    async def balance_api(sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        return balance_bars(_team(cur)) if cur is not None else []

    @router.get("/api/flow/updated")
    @cached
    async def updated() -> list[dict[str, Any]]:
        """When the data was last collected, for the dashboard header («Данные на ...»)."""
        rows = await rows_sorted()
        times = [r.computed_at for r in rows if r.computed_at is not None]
        # The duty's queue is refreshed every 30 minutes apart from the full run.
        for r in rows:
            at = (r.process_json or {}).get("alerts_at")
            if at:
                try:
                    times.append(datetime.fromisoformat(at))
                except ValueError:
                    pass
        if not times:
            return [{"text": "нет данных"}]
        last = max(times)
        at = last.astimezone(timezone(timedelta(hours=3)))
        text = at.strftime("%d.%m %H:%M МСК")
        # A header that only shows a time looks fine when the data is stale or a source failed.
        warn = []
        if datetime.now(UTC) - last > timedelta(hours=STALE_DATA_HOURS):
            warn.append("устарели")
        active = next((r for r in rows if r.state == "active"), None)
        failed = ((active.process_json or {}).get("failed_sources") or []) if active else []
        if failed:
            warn.append("нет данных " + ", ".join(SOURCE_NAMES.get(f, f) for f in failed))
        return [{"text": f"⚠ {text}: {'; '.join(warn)}" if warn else text}]

    @router.get("/api/flow/pipeline")
    @cached
    async def pipeline(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        start = max(len(rows) - n, 0)
        return [pipeline_row(rows[i], _typical_sp(rows, i)) for i in range(start, len(rows))]

    @router.get("/api/flow/process/trend")
    @cached
    async def process_trend(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        return [process_row(r) for r in rows[-n:]]

    @router.get("/api/flow/medians")
    @cached
    async def medians(n: int = HISTORY, chart: str = "") -> list[dict[str, Any]]:
        """Every trend series: median of the last n closed sprints (a baseline for goals).

        ``chart`` keeps one group (one stat panel per group on the dashboard);
        ``value`` is numeric for stat panels, ``name`` = «series, unit».
        """
        rows = await rows_sorted()
        idx = [i for i, r in enumerate(rows) if r.state == "closed"][-n:]
        pipe = [pipeline_row(rows[i], _typical_sp(rows, i)) for i in idx]
        proc = [process_row(rows[i]) for i in idx]
        base = Baseline(rows, rows[-1] if rows else None)
        tiles = [t for t in median_tiles(pipe, proc, chart, base) if t["chart"] != "Задачи по алертам"]
        if not chart or chart == "Задачи по алертам":
            tiles.append(alert_tasks_tile(rows[-1] if rows else None, base))
        # Shown in the tiles' tooltip: which sprints the median is taken over.
        span = (f"{_short(rows[idx[0]].name)} - {_short(rows[idx[-1]].name)} ({len(idx)} закрытых)"
                if idx else "нет закрытых спринтов")
        for t in tiles:  # the alert tasks tile is the open ones now, not a median
            t[MEDIAN_SPAN_FIELD] = "не медиана: открыто сейчас" if t["chart"] == "Задачи по алертам" else span
        return tiles

    @router.get("/api/flow/list")
    @cached
    async def lists(kind: str, sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        proc = cur.process_json or {}
        rl = (proc.get("review") or {}).get("lists") or {}
        unplanned = cur.unplanned_json or []
        debt_list = (proc.get("debt") or {}).get("sup_overdue_list") or []
        sources: dict[str, list[dict[str, Any]]] = {
            "scope": [s for s in proc.get("scope") or [] if not s.get("ok")],
            "stale": proc.get("stale") or [],
            "mr_no_task": [
                {"author": u.get("assignee"), "title": u.get("title"), "url": u.get("url")}
                for u in unplanned if u.get("kind") == "mr_no_task"
            ],
            "review_waiting": rl.get("waiting") or [],
            "review_over4": rl.get("over4") or [],
            "review_no_review": rl.get("no_review") or [],
            "review_blocking": rl.get("blocking") or [],
            "review_empty_approvals": rl.get("empty_approvals") or [],
            "review_open": rl.get("open") or [],
            "review_by_reviewer": rl.get("by_reviewer") or [],
            "dor": [
                {"key": u.get("key"), "title": u.get("title"), "assignee": u.get("assignee"),
                 "detail": u.get("detail"), "url": u.get("url")}
                for u in unplanned if u.get("kind") == "dor"
            ],
            "external": proc.get("external") or [],
            "zero_sp_open": (proc.get("zero_sp_plan") or {}).get("open_list") or [],
            "estimate_off": (proc.get("estimate") or {}).get("list") or [],
            "poker_spread": (proc.get("poker") or {}).get("list") or [],
            "bugs": (proc.get("bugs") or {}).get("list") or [],
            "bugs_open": (proc.get("bugs") or {}).get("open_list") or [],
            "punted": (proc.get("punted") or {}).get("list") or [],
            "requests_late": (proc.get("requests") or {}).get("late_list") or [],
            "alerts_late": (proc.get("alerts") or {}).get("late_list") or [],
            "alerts_stale": (proc.get("alerts") or {}).get("stale_list") or [],
            "alerts_no_status": (proc.get("alerts") or {}).get("no_status_list") or [],
            "alert_tasks": (proc.get("alert_tasks") or {}).get("open_list") or [],
            "alerts_noisy": (proc.get("alerts") or {}).get("noisy") or [],
            "duty_shift": (proc.get("duty_now") or {}).get("rows") or [],
            "requests_open": (proc.get("requests_queue") or {}).get("list") or [],
            "construction_no_task": (proc.get("alerts") or {}).get("construction_no_task_list") or [],
            "retro_open": (proc.get("retro") or {}).get("open_list") or [],
            "mr_hygiene": proc.get("mr_hygiene") or [],
            "in_work": [{**x, "url": f"{jira_url}/browse/{x['key']}"}
                        for x in (proc.get("flow") or {}).get("in_work") or []],
            "waiting_tasks": [{**x, "url": f"{jira_url}/browse/{x['key']}"}
                              for x in (proc.get("flow") or {}).get("waiting") or []],
            "sup_overdue": debt_list,
            "no_sprint": (proc.get("intake") or {}).get("no_sprint_list") or [],
            "third_sprint": [
                {"key": i.get("key"), "title": i.get("summary"), "assignee": i.get("assignee"),
                 "status": i.get("status"), "sprints": i.get("carry_streak"), "sp": i.get("sp_initial"),
                 "url": f"{jira_url}/browse/{i.get('key')}"}
                for i in carried_untouched(cur)
            ],
        }
        if kind not in sources:
            raise HTTPException(status_code=400, detail=f"kind: {', '.join(sources)}")
        return sources[kind]

    # ------------------------------------------------------------ people
    @router.get("/api/flow/people/norm")
    @cached
    async def people_norm(n: int = HISTORY) -> list[dict[str, Any]]:
        """Medians over the last n closed sprints: tasks, SP, hours logged."""
        rows = await rows_sorted()
        closed = [r for r in rows if r.state == "closed"][-n:]
        hist: dict[str, list[dict[str, Any]]] = {}
        for r in closed:
            for d in r.developers_json or []:
                if d.get("assignee") == UNASSIGNED_LOGIN:
                    continue
                hist.setdefault(str(d.get("assignee")), []).append(d)

        def med(past: list[dict[str, Any]], name: str) -> float | None:
            return _median([v for v in (_num(p.get(name)) for p in past) if v is not None])

        def avg(past: list[dict[str, Any]], name: str) -> float | None:
            # Over all n sprints (a sprint without the person counts as 0), so the
            # people's averages add up exactly to the team's average.
            if not closed:
                return None
            return round(sum(_num(p.get(name)) or 0.0 for p in past) / len(closed), 1)

        active = next((r for r in rows if r.state == "active"), None)
        nxt = (active.process_json or {}).get("next_sprint") if active else None
        rec = next_sprint_sp([r.developers_json or [] for r in closed], nxt)
        out = [
            {"assignee": login, "next_sp": rec.get(login) if login != TEAM_LOGIN else (round(sum(rec.values()), 1) or None),
             "tasks": med(past, "done_count"), "sp": med(past, "done_sp"),
             "sp_avg": avg(past, "done_sp"), "hours": med(past, "logged_hours"),
             "tasks_avg": avg(past, "done_count"), "hours_avg": avg(past, "logged_hours"), "sprints": len(past)}
            for login, past in hist.items()
        ]
        for r in out:
            # Hours logged converted to SP (1 SP = 6 h): compare with SP closed.
            r["sp_by_hours"] = round(r["hours_avg"] / HOURS_PER_SP, 1) if r["hours_avg"] is not None else None
            r["sp_by_hours_text"] = _over_estimate_text(r["sp_by_hours"], r["sp_avg"])
            if r["assignee"] == TEAM_LOGIN:
                r["assignee"] = "Команда"
        return sorted(out, key=lambda r: (r["assignee"] == "Команда", r["assignee"]))

    @router.get("/api/flow/people/duty")
    @cached
    async def people_duty(sprint: str = "current") -> list[dict[str, Any]]:
        """Duty by person: alerts and requests that came during their shifts in the sprint."""
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        return duty_by_person(cur.process_json or {})

    @router.get("/api/flow/people/transparency")
    @cached
    async def transparency(sprint: str = "current", n: int = HISTORY) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        past = [r for r in rows[:rows.index(cur)] if r.state == "closed"][-n:]
        out = []
        for d in cur.developers_json or []:
            login = d.get("assignee")
            if login == UNASSIGNED_LOGIN or not d.get("avail_hours"):
                continue
            own = [
                v for v in (_num(x.get("visible_pct")) for r in past for x in r.developers_json or []
                            if x.get("assignee") == login) if v is not None
            ]
            vis = _num(d.get("visible_pct"))
            out.append({
                "assignee": "Команда" if login == TEAM_LOGIN else login,
                "days": d.get("covered_days", d.get("work_days")),
                "avail": _covered_avail(d),
                "logged": d.get("logged_covered_h", d.get("logged_hours")),
                "visible": vis,
                "norm": _median(own),
                "status": visibility_status(vis, d.get("covered_days")),
                "_team": login == TEAM_LOGIN,
            })
        out.sort(key=lambda r: (r["_team"], r["visible"] if r["visible"] is not None else 999))
        for r in out:
            r.pop("_team")
        return out

    @router.get("/api/flow/people/signals")
    @cached
    async def signals(n: int = HISTORY, show: str = Query("fired", alias="all")) -> list[dict[str, Any]]:
        """Each person: last 2 closed sprints vs their own n before. Fired only by default."""
        rows = await rows_sorted()
        closed = [r for r in rows if r.state == "closed"]
        if len(closed) < 3:
            return []
        recent, base = closed[-2:], closed[-2 - n:-2]
        reviews = {
            r.sprint_id: ((r.process_json or {}).get("review") or {}).get("reviewers") or {}
            for r in closed
        }

        def series(login: str, rs: list[SprintMetricsRow],
                   fn: Callable[[dict[str, Any], SprintMetricsRow], float | None]) -> list[float]:
            vals = []
            for r in rs:
                d = next((x for x in r.developers_json or [] if x.get("assignee") == login), None)
                if d is None:
                    continue
                wd = d.get("work_days") or 0
                if wd and (d.get("absent_days") or 0) >= wd / 2:
                    continue  # mostly away: not a signal
                v = fn(d, r)
                if v is not None:
                    vals.append(v)
            return vals

        Spec = tuple[str, Callable[[dict[str, Any], SprintMetricsRow], float | None], str, str, str]
        # title, value, direction, unit, what it means
        specs: list[Spec] = [
            ("Закрывает меньше задач", lambda d, r: _num(d.get("done_count")), "low", " задач",
             "Закрыл меньше задач, чем обычно закрывает сам"),
            ("Задачи идут дольше", lambda d, r: _num(d.get("cycle_days_median")), "high", " дн.",
             "Задача дольше идёт от взятия в работу до закрытия (медиана по его задачам)"),
            ("Меньше времени видно на доске", lambda d, r: _num(d.get("visible_pct")), "low", "%",
             "Меньшая доля его рабочего времени списана в Jira: больше работы мимо доски"),
            ("Чаще возвращают задачи", lambda d, r: _num(d.get("returns_count")), "high", " раз",
             "Его задачи чаще возвращают с ревью или теста обратно в работу"),
            ("Меньше ревьюит", lambda d, r: float(reviews.get(r.sprint_id, {}).get(d.get("assignee"), 0)),
             "low", " MR", "Реже комментирует и аппрувит чужие MR"),
            ("Больше работы вне плана", lambda d, r: float((d.get("mr_no_task") or 0) + (d.get("mr_not_in_sprint") or 0))
             + ((_num(d.get("logged_out_h")) or 0) + (_num(d.get("logged_other_h")) or 0)) / HOURS_PER_SP, "high", "",
             "Больше MR без задачи или по задачам не из спринта и времени на такие задачи (в SP)"),
            ("Сильнее выходит за оценку", lambda d, r: _num(d.get("overrun_pct")), "high", "%",
             "Списывает больше часов относительно оценки задач (100% = ровно по оценке)"),
        ]

        def fmt(v: float, unit: str) -> str:
            txt = f"{v:.0f}" if unit == "%" or v == int(v) else f"{v:.1f}"
            return f"{txt}{unit}"

        names = [_short(r.name) for r in recent]
        logins = sorted({
            str(d.get("assignee")) for r in recent for d in r.developers_json or []
            if d.get("assignee") not in (TEAM_LOGIN, UNASSIGNED_LOGIN)
        })
        out = []
        for login in logins:
            for title, fn, direction, unit, meaning in specs:
                hist = series(login, base, fn)
                now = series(login, recent, fn)
                if len(hist) < 3 or len(now) < 2:
                    continue
                lo, hi, med = _q(hist, 0.25), _q(hist, 0.75), _median(hist)
                if direction == "low":
                    fired = (lo or 0) > 0 and all(v < lo for v in now)
                else:
                    fired = any(v > 0 for v in now) and all(v > (hi or 0) for v in now)
                if fired or show == "yes":
                    out.append({
                        "assignee": login,
                        "signal": title,
                        "recent": ", ".join(f"{n}: {fmt(v, unit)}" for n, v in zip(names, now, strict=False)),
                        "usual": fmt(med, unit) if med is not None else "",
                        "meaning": meaning,
                        "fired": fired,
                    })
        return out

    return router

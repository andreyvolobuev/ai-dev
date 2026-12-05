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

import statistics
from collections.abc import Callable
from datetime import date, timedelta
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
OK, WATCH, BAD = 0, 1, 2
STATUS_TEXT = {OK: "норма", WATCH: "внимание", BAD: "плохо", None: "нет данных"}


# ------------------------------------------------------------------ helpers
def _short(name: str) -> str:
    return name.split(" (", 1)[0]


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
    text = f"{n:.0f}" if n == int(n) else f"{n:.1f}"
    return f"{text}%" if unit == "%" else f"{text} {unit}".strip()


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
            "status": status, "status_text": STATUS_TEXT.get(status), "hint": hint}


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
        "sprint": _short(row.name),
        "state": row.state,
        "planned_count": t.get("planned_count"),
        "done_count": t.get("done_count"),
        "done_planned_count": t.get("done_planned_count"),
        "commitment_pct": _pct(t.get("done_planned_count"), t.get("planned_count")),
        "added_count": t.get("added_count"),
        "scope_violations": sum(1 for s in scope if not s.get("ok")),
        "removed_count": t.get("removed_count"),
        "typical_sp": typical_sp,
        "planned_sp": t.get("planned_sp"),
        "done_sp": t.get("done_sp"),
        "load_pct": _pct(t.get("planned_sp"), typical_sp),
        "logged_hours": t.get("logged_covered_h", t.get("logged_hours")),
        "invisible_hours": _invisible(t),
        "visible_pct": t.get("visible_pct"),
        "covered_days": t.get("covered_days"),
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


def process_row(row: SprintMetricsRow) -> dict[str, Any]:
    t = _team(row)
    proc = row.process_json or {}
    rv = proc.get("review") or {}
    retro = proc.get("retro") or {}
    return {
        "sprint": _short(row.name),
        "state": row.state,
        "first_response_p75": rv.get("first_response_p75"),
        "merge_p75": rv.get("merge_p75"),
        "no_review_pct": rv.get("no_review_pct"),
        "top_reviewer_pct": rv.get("top_reviewer_pct"),
        "over4_pct": rv.get("over4_pct"),
        "nonconv_pct": _nonconv(rv),
        "retro_new": retro.get("new"),
        "retro_carried": retro.get("carried"),
        "retro_closed": retro.get("closed"),
        "bus_pct": t.get("bus_pct"),
        "tech_pct": t.get("tech_pct"),
        "sup_pct": t.get("sup_pct"),
    }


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
        open_plan = (t.get("planned_count") or 0) - (t.get("done_planned_count") or 0)
        row = _row("Планирование", f"Выполнение плана спринта {_short(cur.name)}", p["commitment_pct"],
                   "%", "80–100%", None,
                   f"Спринт идёт: {left}из плана открыто {open_plan} задач. Итог будет после закрытия")
        row["status_text"] = "идёт"
        out.append(row)
    elif last is not None:
        v = pipeline_row(last)["commitment_pct"]
        out.append(_row("Планирование", f"Выполнение плана спринта {_short(last.name)}", v, "%", "80–100%",
                        _status(v, lambda x: 80 <= x <= 105, lambda x: x >= 65),
                        "Главная метрика: закрыто задач из плана на старте / задач в плане на старте"))
    hist = [pipeline_row(r)["commitment_pct"] for r in closed[-HISTORY:]]
    hist = [h for h in hist if h is not None]
    if len(hist) >= 3:
        v = round(statistics.pstdev(hist), 1)
        out.append(_row("Планирование", "Разброс выполнения плана за 6 спринтов", v, "п.п.", "до 10",
                        _status(v, lambda x: x <= 10, lambda x: x <= 15),
                        f"Насколько выполнение скачет между спринтами. Мало = предсказуемо, даже если "
                        f"процент низкий. Было: {', '.join(f'{h:g}%' for h in hist)}"))
    out.append(_row("Планирование", "Взято SP к обычно закрываемым", p["load_pct"], "%", "до 110%",
                    _status(p["load_pct"], lambda x: x <= 110, lambda x: x <= 130),
                    f"В плане {p['planned_sp']} SP, обычно закрываем {p['typical_sp']} SP (медиана 6 спринтов). "
                    "Больше 100% = взяли больше, чем успеваем"))
    out.append(_row("Планирование", "Доля SP бизнес-задач (dmp-bus)", t.get("bus_pct"), "%", "50% ±10",
                    _status(t.get("bus_pct"), lambda x: 40 <= x <= 60, lambda x: 30 <= x <= 70),
                    f"Правило 50/30/20: мало bus = квартальные обещания бизнесу отстают. "
                    f"tech {t.get('tech_pct')}%, sup {t.get('sup_pct')}%"))
    # -- running the sprint -----------------------------------------------
    out.append(_row("Ведение спринта", "Влёты в спринт не по правилу ускоренного флоу",
                    p["scope_violations"], "шт", "0", _zero(p["scope_violations"]),
                    "Добавлены после старта без Blocker/Critical, dmp-sup, треда или не руководителем/техлидом"))
    out.append(_row("Ведение спринта", "Задачи в работе без движения > 3 раб. дн.", len(proc.get("stale") or []),
                    "шт", "0", _status(len(proc.get("stale") or []), lambda x: x == 0, lambda x: x <= 3),
                    "In Progress / In Review / Testing без смены статуса и списания времени. Список внизу"))
    # -- daily ------------------------------------------------------------
    out.append(_row("Дейли", "Время, списанное в Jira, от доступного", p["visible_pct"], "%", "от 80%",
                    visibility_status(p["visible_pct"], p["covered_days"]),
                    f"Остальное - работа мимо доски: {p['invisible_hours']} ч. "
                    f"Доступно = рабочие дни минус отпуск x 6 ч (норма списания в день); учтено дней: {p['covered_days']}"))
    # -- grooming ---------------------------------------------------------
    out.append(_row("Груминг", "Задачи спринта не по DoR", t.get("dor_violations"), "шт", "0",
                    _status(t.get("dor_violations"), lambda x: x == 0, lambda x: x <= 5),
                    "Больше 6 SP, нет ровно одного dmp-*, у задач DM нет эпика или компонента. Список внизу"))
    if "external" in proc:
        v = len(proc.get("external") or [])
        out.append(_row("Груминг", "Внешние тикеты без задачи в DM", v, "шт", "0", _zero(v),
                        "Тикеты в чужих проектах на нас без зеркальной задачи в DM (фильтр 58785)"))
    # -- code review ------------------------------------------------------
    out.append(_row("Код-ревью", "Время до первого ответа ревьюера (P75)", rv.get("first_response_p75"), "дн.",
                    "до 1", _status(rv.get("first_response_p75"), lambda x: x <= 1, lambda x: x <= 2),
                    f"75% MR получают первый комментарий или аппрув быстрее. "
                    f"P50 {rv.get('first_response_p50')}, P90 {rv.get('first_response_p90')} раб. дн."))
    out.append(_row("Код-ревью", "MR дольше 4 раб. дн. от создания до мержа", rv.get("over4_count"), "шт", "0",
                    _zero(rv.get("over4_count")), "Включая ещё открытые старше 4 дней. Список внизу"))
    out.append(_row("Код-ревью", "MR смержены без ревью", rv.get("no_review_pct"), "%", "0%",
                    _status(rv.get("no_review_pct"), lambda x: x == 0, lambda x: x <= 10),
                    "Ни одного комментария или аппрува от другого человека"))
    out.append(_row("Код-ревью", "Доля ревью у самого загруженного ревьюера", rv.get("top_reviewer_pct"), "%",
                    "до 25%", _status(rv.get("top_reviewer_pct"), lambda x: x <= 25, lambda x: x <= 35),
                    (f"@{rv['top_reviewer']}. " if rv.get("top_reviewer") else "")
                    + "Больше 25% = ревью держится на одном человеке"))
    out.append(_row("Код-ревью", "Комментарии ревью не по конвенции", _nonconv(rv), "%", "до 20%",
                    _status(_nonconv(rv), lambda x: x <= 20, lambda x: x <= 50),
                    f"Без префикса nit / issue / question / suggestion / praise. "
                    f"Всего комментариев ревьюеров: {rv.get('comments')}"))
    out.append(_row("Код-ревью", "Нарушения правил blocking-комментариев", rv.get("blocking_violations"), "шт",
                    "0", _zero(rv.get("blocking_violations")),
                    "Blocking закрыл не его автор или MR смержен с открытым blocking"))
    out.append(_row("Код-ревью", "MR без задачи в названии или ветке", t.get("mr_no_task"), "шт", "0",
                    _zero(t.get("mr_no_task")), "Правило: каждый MR привязан к своей задаче DM/BOTS. Список внизу"))
    # -- retro --------------------------------------------------------------
    if retro:
        med = retro.get("closed_sprints_median")
        out.append(_row("Ретро", "Договорённости ретро, переехавшие из прошлых спринтов", retro.get("carried"),
                        "шт", "0", _zero(retro.get("carried")),
                        "retro-action-item, не закрытые к концу спринта"
                        + (f". Обычно закрываем за {med:g} спр." if med else "")))
    return out


# (chart, series, source: p = pipeline / t = process trend, field, unit)
TREND_SERIES: list[tuple[str, str, str, str, str]] = [
    ("Обещание", "План на старте", "p", "planned_count", "задач"),
    ("Обещание", "Закрыто всего", "p", "done_count", "задач"),
    ("Обещание", "Закрыто из плана", "p", "done_planned_count", "задач"),
    ("Выполнение", "Выполнение плана", "p", "commitment_pct", "%"),
    ("Влёты", "Влетело", "p", "added_count", "задач"),
    ("Влёты", "В обход правила", "p", "scope_violations", "задач"),
    ("Влёты", "Убрали из спринта", "p", "removed_count", "задач"),
    ("Объём", "План, SP", "p", "planned_sp", "SP"),
    ("Объём", "Закрыто, SP", "p", "done_sp", "SP"),
    ("Время", "Списано", "p", "logged_hours", "ч"),
    ("Время", "Мимо доски", "p", "invisible_hours", "ч"),
    ("Время", "Видно времени", "p", "visible_pct", "%"),
    ("Ревью: скорость", "Первый ответ, P75", "t", "first_response_p75", "дн."),
    ("Ревью: скорость", "Мерж, P75", "t", "merge_p75", "дн."),
    ("Ревью: нарушения", "Без ревью", "t", "no_review_pct", "%"),
    ("Ревью: нарушения", "Ревью у одного", "t", "top_reviewer_pct", "%"),
    ("Ревью: нарушения", "MR > 4 дн.", "t", "over4_pct", "%"),
    ("Ревью: нарушения", "Не по конвенции", "t", "nonconv_pct", "%"),
    ("Ретро", "Новые договорённости", "t", "retro_new", "шт"),
    ("Ретро", "Переехавшие", "t", "retro_carried", "шт"),
    ("Ретро", "Закрытые", "t", "retro_closed", "шт"),
    ("Баланс", "bus", "t", "bus_pct", "%"),
    ("Баланс", "tech", "t", "tech_pct", "%"),
    ("Баланс", "sup", "t", "sup_pct", "%"),
]


# ------------------------------------------------------------------ router
def build_router(factory: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter()

    async def rows_sorted() -> list[SprintMetricsRow]:
        async with session_scope(factory) as session:
            rows = list((await session.execute(select(SprintMetricsRow))).scalars().all())
        rows.sort(key=lambda r: (r.start_at is None, r.start_at))
        return rows

    def pick(rows: list[SprintMetricsRow], sprint: str) -> SprintMetricsRow | None:
        if sprint in ("", "current"):
            act = [r for r in rows if r.state == "active"]
            return (act or rows or [None])[-1]
        for r in rows:
            if str(r.sprint_id) == sprint or _short(r.name) == sprint or r.name == sprint:
                return r
        return None

    @router.get("/api/flow/kpi")
    async def kpi(sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        return sprint_kpi(rows, cur) if cur is not None else []

    @router.get("/api/flow/pipeline")
    async def pipeline(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        start = max(len(rows) - n, 0)
        return [pipeline_row(rows[i], _typical_sp(rows, i)) for i in range(start, len(rows))]

    @router.get("/api/flow/process/trend")
    async def process_trend(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        return [process_row(r) for r in rows[-n:]]

    @router.get("/api/flow/medians")
    async def medians(n: int = HISTORY) -> list[dict[str, Any]]:
        """Every trend series: median of the last n closed sprints (a baseline for goals)."""
        rows = await rows_sorted()
        idx = [i for i, r in enumerate(rows) if r.state == "closed"][-n:]
        pipe = [pipeline_row(rows[i], _typical_sp(rows, i)) for i in idx]
        proc = [process_row(rows[i]) for i in idx]
        out = []
        for chart, label, src, key, unit in TREND_SERIES:
            data = pipe if src == "p" else proc
            vals = [v for v in (_num(d.get(key)) for d in data) if v is not None]
            last = _num(data[-1].get(key)) if data else None
            out.append({
                "chart": chart, "metric": label,
                "median": _fmt(_median(vals), unit) if vals else "-",
                "last": _fmt(last, unit) if last is not None else "-",
                "last_sprint": data[-1]["sprint"] if data else "",
            })
        return out

    @router.get("/api/flow/list")
    async def lists(kind: str, sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        proc = cur.process_json or {}
        rl = (proc.get("review") or {}).get("lists") or {}
        unplanned = cur.unplanned_json or []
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
            "dor": [
                {"key": u.get("key"), "title": u.get("title"), "assignee": u.get("assignee"),
                 "detail": u.get("detail"), "url": u.get("url")}
                for u in unplanned if u.get("kind") == "dor"
            ],
            "external": proc.get("external") or [],
            "retro_open": (proc.get("retro") or {}).get("open_list") or [],
        }
        if kind not in sources:
            raise HTTPException(status_code=400, detail=f"kind: {', '.join(sources)}")
        return sources[kind]

    # ------------------------------------------------------------ people
    @router.get("/api/flow/people/norm")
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

        out = [
            {"assignee": login, "tasks": med(past, "done_count"), "sp": med(past, "done_sp"),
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

    @router.get("/api/flow/people/transparency")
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

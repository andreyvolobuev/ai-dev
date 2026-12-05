"""Flow dashboards API (Grafana Infinity): Pipeline, Processes, Health, People.

Built on the same ``sprint_metrics`` rows as ``/api/sprint-metrics``; all
numbers are derived here, the collector only stores raw-ish facts.

* ``/api/flow/pipeline`` — per sprint: the sprint promise and what broke it.
* ``/api/flow/kpi?board=pipeline|process|health`` — traffic lights:
  metric, value, norm, status (0 ok, 1 watch, 2 bad).
* ``/api/flow/list?kind=...`` — the issues/MRs behind a red light.
* ``/api/flow/process/trend`` — process numbers per sprint.
* ``/api/flow/health/tools`` — who can work on each tool (bus factor).
* ``/api/flow/people/capacity`` — how much to give each person next sprint.
* ``/api/flow/people/signals`` — each person against their own norm.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from virtual_dev.application.services.sprint_metrics import TEAM_LOGIN, UNASSIGNED_LOGIN
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import SprintMetricsRow

HOURS_PER_SP = 6.0
# Available time is counted in 8-hour working days; 1 SP ~ one day (6 ideal hours).
HOURS_PER_DAY = 8.0
OK, WATCH, BAD = 0, 1, 2
STATUS_TEXT = {OK: "норма", WATCH: "внимание", BAD: "плохо", None: "нет данных"}


def _short(name: str) -> str:
    return name.split(" (", 1)[0]


def _team(row: SprintMetricsRow) -> dict[str, Any]:
    for d in row.developers_json or []:
        if d.get("assignee") == TEAM_LOGIN:
            return d
    return {}


def _pct(a: float | None, b: float | None) -> float | None:
    if a is None or not b:
        return None
    return round(100.0 * a / b, 1)


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def _q(values: list[float], q: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    pos = q * (len(vs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (pos - lo), 2)


def pipeline_row(row: SprintMetricsRow) -> dict[str, Any]:
    t = _team(row)
    proc = row.process_json or {}
    scope = proc.get("scope") or []
    capacity_sp = (_num(t.get("sprint_avail_hours")) or 0) / HOURS_PER_DAY or None
    planned_count = t.get("planned_count") or 0
    return {
        "sprint_id": row.sprint_id,
        "sprint": _short(row.name),
        "sprint_name": row.name,
        "state": row.state,
        "planned_count": planned_count,
        "planned_sp": t.get("planned_sp"),
        "planned_new_count": t.get("planned_new_count"),
        "planned_carried_count": t.get("planned_carried_count"),
        "done_planned_count": t.get("done_planned_count"),
        "done_count": t.get("done_count"),
        "done_sp": t.get("done_sp"),
        "added_count": t.get("added_count"),
        "added_sp": t.get("added_sp"),
        "removed_count": t.get("removed_count"),
        "not_done_count": t.get("not_done_count"),
        "commitment_pct": _pct(t.get("done_planned_count"), planned_count),
        "commitment_sp_pct": _pct(t.get("done_planned_sp"), t.get("planned_sp")),
        "capacity_sp": round(capacity_sp, 1) if capacity_sp else None,
        "load_pct": _pct(t.get("planned_sp"), capacity_sp),
        "carried_pct": _pct(t.get("planned_carried_count"), planned_count),
        "scope_total": len(scope),
        "scope_violations": sum(1 for s in scope if not s.get("ok")),
        "unassigned": len(proc.get("unassigned") or []),
        "logged_hours": t.get("logged_covered_h", t.get("logged_hours")),
        "avail_hours": _covered_avail(t),
        "visible_pct": t.get("visible_pct"),
        "invisible_hours": _invisible(t),
        "invisible_pct": _sub100(t.get("visible_pct")),
        "covered_days": t.get("covered_days"),
    }


def _invisible(d: dict[str, Any]) -> float | None:
    """Hours available on logged days that nobody can see on the board."""
    vis = _num(d.get("visible_pct"))
    avail = _covered_avail(d)
    if vis is None or not avail:
        return None
    return round(max(avail * (100 - vis) / 100, 0.0), 1)


def _covered_avail(d: dict[str, Any]) -> float | None:
    avail, wd = _num(d.get("avail_hours")), d.get("work_days") or 0
    cov = d.get("covered_days")
    if avail is None or not wd:
        return None
    if not isinstance(cov, int):
        return avail
    return round(avail * cov / wd, 1)


def _sub100(v: Any) -> float | None:
    v = _num(v)
    return round(max(100.0 - v, 0.0), 1) if v is not None else None


def visibility_status(pct: float | None, covered_days: Any = None) -> int | None:
    """Grey (no verdict) until at least 3 days of the sprint are logged."""
    if isinstance(covered_days, int) and covered_days < 3:
        return None
    return _status(pct, lambda x: x >= 70, lambda x: x >= 50)


def process_row(row: SprintMetricsRow) -> dict[str, Any]:
    t = _team(row)
    proc = row.process_json or {}
    rv = proc.get("review") or {}
    retro = proc.get("retro") or {}
    return {
        "sprint_id": row.sprint_id,
        "sprint": _short(row.name),
        "state": row.state,
        "first_response_p50": rv.get("first_response_p50"),
        "first_response_p75": rv.get("first_response_p75"),
        "first_response_p90": rv.get("first_response_p90"),
        "merge_p50": rv.get("merge_p50"),
        "merge_p75": rv.get("merge_p75"),
        "over4_pct": rv.get("over4_pct"),
        "no_review_pct": rv.get("no_review_pct"),
        "convention_pct": rv.get("convention_pct"),
        "top_reviewer": rv.get("top_reviewer"),
        "top_reviewer_pct": rv.get("top_reviewer_pct"),
        "blocking_violations": rv.get("blocking_violations"),
        "mr_merged": rv.get("mr_merged"),
        "logged_days": t.get("logged_days"),
        "work_days": t.get("work_days"),
        "visible_pct": t.get("visible_pct"),
        "dor_violations": t.get("dor_violations"),
        "retro_created": retro.get("created"),
        "retro_closed": retro.get("closed"),
        "retro_open": retro.get("open"),
        "retro_open_stale": retro.get("open_stale"),
        "bus_pct": t.get("bus_pct"),
        "tech_pct": t.get("tech_pct"),
        "sup_pct": t.get("sup_pct"),
    }


def _status(value: float | None, ok: Callable[[float], bool], watch: Callable[[float], bool]) -> int | None:
    if value is None:
        return None
    if ok(value):
        return OK
    return WATCH if watch(value) else BAD


def _kpi(board: str, group: str, metric: str, value: Any, unit: str, norm: str,
         status: int | None, sprint: str, hint: str = "") -> dict[str, Any]:
    return {
        "board": board, "group": group, "metric": metric, "value": value, "unit": unit,
        "norm": norm, "status": status, "status_text": STATUS_TEXT.get(status), "sprint": sprint,
        "hint": hint,
    }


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
        if sprint == "previous":
            closed = [r for r in rows if r.state == "closed"]
            return closed[-1] if closed else None
        for r in rows:
            if str(r.sprint_id) == sprint or _short(r.name) == sprint or r.name == sprint:
                return r
        return None

    def last_closed(rows: list[SprintMetricsRow], n: int, before: SprintMetricsRow | None = None) -> list[SprintMetricsRow]:
        closed = [r for r in rows if r.state == "closed"]
        if before is not None and before.start_at is not None:
            closed = [r for r in closed if r.start_at and r.start_at < before.start_at]
        return closed[-n:]

    # ---------------------------------------------------------- pipeline
    @router.get("/api/flow/pipeline")
    async def pipeline(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        return [pipeline_row(r) for r in rows[-n:]]

    @router.get("/api/flow/process/trend")
    async def process_trend(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        return [process_row(r) for r in rows[-n:]]

    # --------------------------------------------------------------- kpi
    @router.get("/api/flow/kpi")
    async def kpi(board: str = "pipeline", sprint: str = "current") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        closed = last_closed(rows, 6, before=cur if cur.state != "closed" else None)
        prev = closed[-1] if closed else None
        if board == "pipeline":
            return _pipeline_kpi(cur, prev, closed)
        if board == "process":
            return _process_kpi(cur, prev)
        if board == "health":
            return _health_kpi(cur, rows, closed)
        raise HTTPException(status_code=400, detail="board: pipeline|process|health")

    # -------------------------------------------------------------- lists
    @router.get("/api/flow/list")
    async def lists(kind: str, sprint: str = "current", bad: str = "yes") -> list[dict[str, Any]]:
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        proc = cur.process_json or {}
        review_lists = (proc.get("review") or {}).get("lists") or {}
        sources: dict[str, Any] = {
            "scope": proc.get("scope") or [],
            "unassigned": proc.get("unassigned") or [],
            "stale": proc.get("stale") or [],
            "external": proc.get("external") or [],
            "retro_open": (proc.get("retro") or {}).get("open_list") or [],
            "reserve": proc.get("reserve") or [],
            "review_waiting": review_lists.get("waiting") or [],
            "review_over4": review_lists.get("over4") or [],
            "review_no_review": review_lists.get("no_review") or [],
            "review_blocking": review_lists.get("blocking") or [],
            "dor": [u for u in cur.unplanned_json or [] if u.get("kind") == "dor"],
            "not_done": [
                i for i in cur.issues_json or [] if i.get("planned") and i.get("outcome") != "done"
            ],
        }
        if kind not in sources:
            raise HTTPException(status_code=400, detail=f"kind: {', '.join(sources)}")
        items = list(sources[kind])
        if kind == "scope" and bad == "yes":
            items = [i for i in items if not i.get("ok")]
        if kind == "retro_open" and bad == "yes":
            items = [i for i in items if i.get("stale")]
        return [{"sprint": _short(cur.name), **i} for i in items]

    # ------------------------------------------------------------- health
    @router.get("/api/flow/health/tools")
    async def tools(n: int = 12) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        people: dict[str, dict[str, int]] = {}
        for r in rows[-n:]:
            for i in r.issues_json or []:
                tool = i.get("tool") or ""
                who = i.get("assignee") or UNASSIGNED_LOGIN
                if not tool or i.get("outcome") != "done" or who == UNASSIGNED_LOGIN:
                    continue
                people.setdefault(tool, {})
                people[tool][who] = people[tool].get(who, 0) + 1
        out = []
        for tool, by in sorted(people.items()):
            total = sum(by.values())
            top_who, top_n = max(by.items(), key=lambda kv: kv[1])
            out.append({
                "tool": tool, "people": len(by), "done": total,
                "top": top_who, "top_pct": _pct(top_n, total),
                "who": ", ".join(f"@{k} {v}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])),
                "status": OK if len(by) >= 2 and (top_n / total) <= 0.7 else (WATCH if len(by) >= 2 else BAD),
            })
        return out

    @router.get("/api/flow/health/absences")
    async def absences(n: int = 6) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        recent = [r for r in rows if r.state in ("closed", "active")][-n:]
        agg: dict[str, dict[str, Any]] = {}
        for r in recent:
            for d in r.developers_json or []:
                login = d.get("assignee")
                if login in (TEAM_LOGIN, UNASSIGNED_LOGIN) or not d.get("absences_known"):
                    continue
                a = agg.setdefault(login, {"assignee": login, "absent_days": 0, "work_days": 0})
                a["absent_days"] += d.get("absent_days") or 0
                a["work_days"] += d.get("work_days") or 0
        for a in agg.values():
            a["status"] = OK if a["absent_days"] >= 3 else WATCH
        return sorted(agg.values(), key=lambda a: a["absent_days"])

    # ------------------------------------------------------------- people
    @router.get("/api/flow/people/transparency")
    async def transparency(sprint: str = "current", n: int = 6) -> list[dict[str, Any]]:
        """Where the time went that nobody can see: available vs logged, per person.

        Not a ranking: an invisible hour is work that went past the process
        (a request in DM, help to another team) — the fix is on the board.
        """
        rows = await rows_sorted()
        cur = pick(rows, sprint)
        if cur is None:
            return []
        past = last_closed(rows, n, before=cur)
        out = []
        for d in cur.developers_json or []:
            login = d.get("assignee")
            if login == UNASSIGNED_LOGIN or not d.get("avail_hours"):
                continue
            own = [
                _num(x.get("visible_pct")) for r in past for x in r.developers_json or []
                if x.get("assignee") == login and _num(x.get("visible_pct")) is not None
            ]
            vis = _num(d.get("visible_pct"))
            out.append({
                "assignee": login,
                "is_team": login == TEAM_LOGIN,
                "sprint": _short(cur.name),
                "avail_hours": _covered_avail(d),
                "logged_hours": d.get("logged_covered_h", d.get("logged_hours")),
                "invisible_hours": _invisible(d),
                "visible_pct": vis,
                "invisible_pct": _sub100(vis),
                "own_median_pct": _median([v for v in own if v is not None]),
                "logged_days": d.get("logged_days"),
                "work_days": d.get("covered_days", d.get("work_days")),
                "absent_days": d.get("absent_days"),
                "status": visibility_status(vis, d.get("covered_days")),
            })
        out.sort(key=lambda r: (r["is_team"], r["visible_pct"] if r["visible_pct"] is not None else 999))
        return out

    @router.get("/api/flow/people/transparency/trend")
    async def transparency_trend(n: int = 12) -> list[dict[str, Any]]:
        """Visible % per person per sprint — one column per person for a bar chart."""
        rows = await rows_sorted()
        out = []
        for r in rows[-n:]:
            rec: dict[str, Any] = {"sprint": _short(r.name)}
            for d in r.developers_json or []:
                login = d.get("assignee")
                if login in (UNASSIGNED_LOGIN,) or _num(d.get("visible_pct")) is None:
                    continue
                rec["Команда" if login == TEAM_LOGIN else f"@{login}"] = d.get("visible_pct")
            out.append(rec)
        return out

    @router.get("/api/flow/people/capacity")
    async def capacity(n: int = 6) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        closed = last_closed(rows, n)
        active = [r for r in rows if r.state == "active"]
        nxt = ((active[-1].process_json or {}).get("next_sprint") if active else None) or {}
        hist: dict[str, list[dict[str, Any]]] = {}
        for r in closed:
            for d in r.developers_json or []:
                if d.get("assignee") in (TEAM_LOGIN, UNASSIGNED_LOGIN):
                    continue
                hist.setdefault(str(d.get("assignee")), []).append(d)
        out = []
        for login, past in sorted(hist.items()):
            def col(name: str, past: list[dict[str, Any]] = past) -> list[float]:
                return [float(p.get(name) or 0) for p in past]
            done_c, done_sp, done_pc, done_psp = col("done_count"), col("done_sp"), col("done_planned_count"), col("done_planned_sp")
            avail_frac = []
            for p in past:
                wd = p.get("work_days") or 0
                if wd:
                    avail_frac.append((wd - (p.get("absent_days") or 0)) / wd)
            norm_frac = _median(avail_frac) or 1.0
            wd_next = nxt.get("work_days") or 10
            absent_next = (nxt.get("absent") or {}).get(login, 0)
            frac_next = max(0.0, (wd_next - absent_next) / wd_next) if wd_next else 1.0
            scale = frac_next / norm_frac if norm_frac else frac_next
            planned = (nxt.get("planned") or {}).get(login, {})
            rec_c = round((_median(done_pc) or 0) * scale, 1)
            rec_sp = round((_median(done_psp) or 0) * scale, 1)
            out.append({
                "assignee": login,
                "assignee_name": past[-1].get("assignee_name"),
                "sprints": len(past),
                "done_count_median": _median(done_c),
                "done_count_p25": _q(done_c, 0.25),
                "done_count_p75": _q(done_c, 0.75),
                "done_sp_median": _median(done_sp),
                "done_sp_p25": _q(done_sp, 0.25),
                "done_sp_p75": _q(done_sp, 0.75),
                "done_planned_count_median": _median(done_pc),
                "done_planned_sp_median": _median(done_psp),
                "next_sprint": nxt.get("name"),
                "next_absent_days": absent_next,
                "next_avail_pct": round(100 * frac_next),
                "recommended_count": rec_c,
                "recommended_sp": rec_sp,
                "planned_count": planned.get("count", 0),
                "planned_sp": round(planned.get("sp", 0.0), 1),
                "over": bool(planned) and (planned.get("sp", 0) > rec_sp * 1.1 + 0.5
                                           or planned.get("count", 0) > rec_c + 1),
            })
        return out

    @router.get("/api/flow/people/signals")
    async def signals(n: int = 6) -> list[dict[str, Any]]:
        rows = await rows_sorted()
        closed = [r for r in rows if r.state == "closed"]
        if len(closed) < 3:
            return []
        recent, base = closed[-2:], closed[-2 - n:-2]
        reviews_by_sprint = {
            r.sprint_id: ((r.process_json or {}).get("review") or {}).get("reviewers") or {}
            for r in closed
        }

        def series(login: str, rs: list[SprintMetricsRow], fn: Callable[[dict[str, Any], SprintMetricsRow], float | None]) -> list[float]:
            vals = []
            for r in rs:
                d = next((x for x in r.developers_json or [] if x.get("assignee") == login), None)
                if d is None:
                    continue
                if d.get("absent_days") and d.get("work_days") and d["absent_days"] >= d["work_days"] / 2:
                    continue  # mostly on vacation: not a signal
                v = fn(d, r)
                if v is not None:
                    vals.append(v)
            return vals

        specs: list[tuple[str, str, Callable[[dict[str, Any], SprintMetricsRow], float | None], str]] = [
            ("closes_less", "Закрывает меньше обычного", lambda d, r: _num(d.get("done_count")), "low"),
            ("slower", "Задачи идут дольше", lambda d, r: _num(d.get("cycle_days_median")), "high"),
            ("time_hidden", "Время пропадает из вида", lambda d, r: _num(d.get("visible_pct")), "low"),
            ("daily", "Реже списывает время", lambda d, r: _num(d.get("logged_days")), "low"),
            ("returns", "Чаще возвращают с ревью и теста", lambda d, r: _num(d.get("returns_count")), "high"),
            ("reviews_less", "Меньше ревьюит других", lambda d, r: float(reviews_by_sprint.get(r.sprint_id, {}).get(d.get("assignee"), 0)), "low"),
            ("off_plan", "Больше работы мимо плана", lambda d, r: float((d.get("mr_no_task") or 0) + (d.get("mr_not_in_sprint") or 0)) + (_num(d.get("logged_out_h")) or 0) / HOURS_PER_SP + (_num(d.get("logged_other_h")) or 0) / HOURS_PER_SP, "high"),
            ("overrun", "Чаще выходит за оценку", lambda d, r: _num(d.get("overrun_pct")), "high"),
        ]
        logins = sorted({
            str(d.get("assignee")) for r in recent for d in r.developers_json or []
            if d.get("assignee") not in (TEAM_LOGIN, UNASSIGNED_LOGIN)
        })
        out = []
        for login in logins:
            for code, title, fn, direction in specs:
                hist = series(login, base, fn)
                now = series(login, recent, fn)
                if len(hist) < 3 or len(now) < 2:
                    continue
                lo, hi, med = _q(hist, 0.25), _q(hist, 0.75), _median(hist)
                if direction == "low":
                    fired = all(v < (lo or 0) for v in now) and (lo or 0) > 0
                else:
                    fired = all(v > (hi or 0) for v in now) and any(v > 0 for v in now)
                out.append({
                    "assignee": login, "signal": code, "title": title,
                    "now": ", ".join(f"{v:g}" for v in now), "norm_median": med,
                    "norm_range": f"{lo:g}–{hi:g}" if lo is not None and hi is not None else "",
                    "fired": fired,
                })
        # long without rest: no 3+ absent days over the last 8 sprints (~4 months)
        for login in logins:
            known = [d for r in closed[-8:] for d in r.developers_json or []
                     if d.get("assignee") == login and d.get("absences_known")]
            if len(known) >= 6:
                days = sum(d.get("absent_days") or 0 for d in known)
                out.append({
                    "assignee": login, "signal": "no_rest", "title": "Давно не отдыхал",
                    "now": f"{days} дн. отсутствия за {len(known)} спринтов", "norm_median": None,
                    "norm_range": "от 3 дней", "fired": days < 3,
                })
        return out

    @router.get("/api/flow/people/summary")
    async def people_summary(n: int = 6) -> list[dict[str, Any]]:
        sig = await signals(n)
        by: dict[str, list[str]] = {}
        for s in sig:
            by.setdefault(s["assignee"], [])
            if s["fired"]:
                by[s["assignee"]].append(s["title"])
        return [
            {"assignee": k, "signals": len(v), "what": "; ".join(v),
             "status": OK if not v else (WATCH if len(v) == 1 else BAD)}
            for k, v in sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]

    return router


# ------------------------------------------------------------------ kpis
def _pipeline_kpi(cur: SprintMetricsRow, prev: SprintMetricsRow | None, closed: list[SprintMetricsRow]) -> list[dict[str, Any]]:
    out = []
    c = pipeline_row(cur)
    s = _short(cur.name)
    if prev is not None:
        p = pipeline_row(prev)
        v = p["commitment_pct"]
        out.append(_kpi("pipeline", "Обещание", "Выполнение обещания прошлого спринта (задачи)", v, "%", "80–100%",
                        _status(v, lambda x: 80 <= x <= 105, lambda x: x >= 65), _short(prev.name),
                        "Закрыто из плана на старте / план на старте"))
    vals = [pipeline_row(r)["commitment_pct"] for r in closed]
    vals = [v for v in vals if v is not None]
    if len(vals) >= 3:
        sd = round(statistics.pstdev(vals), 1)
        out.append(_kpi("pipeline", "Обещание", "Разброс выполнения за 6 спринтов", sd, "п.п.", "до 10",
                        _status(sd, lambda x: x <= 10, lambda x: x <= 15), "6 закрытых"))
    out.append(_kpi("pipeline", "Обещание", "Выполнение обещания сейчас", c["commitment_pct"], "%", "растёт к 80%",
                    None, s, "Текущий спринт ещё идёт"))
    v = c["load_pct"]
    out.append(_kpi("pipeline", "План", "План против ёмкости (SP)", v, "%", "до 110%",
                    _status(v, lambda x: x <= 110, lambda x: x <= 130), s,
                    "SP в плане / (доступные часы без дежурства / 6)"))
    v = c["carried_pct"]
    out.append(_kpi("pipeline", "План", "Доля переехавших в плане", v, "%", "до 20%",
                    _status(v, lambda x: x <= 20, lambda x: x <= 35), s))
    v = c["scope_violations"]
    out.append(_kpi("pipeline", "Влёты", "Влёты в обход правила", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 2), s,
                    "Без Blocker/Critical, dmp-sup, треда, или добавил не руководитель/техлид"))
    out.append(_kpi("pipeline", "Влёты", "Влёты всего", c["scope_total"], "шт", "",
                    None, s))
    v = c["unassigned"]
    out.append(_kpi("pipeline", "План", "Задачи спринта без исполнителя", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 2), s))
    v = c["visible_pct"]
    out.append(_kpi("pipeline", "Прозрачность", "Видимое время (списано / доступно)", v, "%", "от 70%",
                    visibility_status(v, c["covered_days"]), s,
                    f"Невидимо {c['invisible_hours']} ч: работа идёт, но мимо доски; "
                    f"учтено дней: {c['covered_days']}"))
    stale = len((cur.process_json or {}).get("stale") or [])
    out.append(_kpi("pipeline", "Поток", "Задачи в работе без движения > 3 раб. дней", stale, "шт", "0",
                    _status(stale, lambda x: x == 0, lambda x: x <= 3), s))
    return out


def _process_kpi(cur: SprintMetricsRow, prev: SprintMetricsRow | None) -> list[dict[str, Any]]:
    out = []
    s = _short(cur.name)
    t = _team(cur)
    proc = cur.process_json or {}
    rv = proc.get("review") or {}
    # Planning
    pr = pipeline_row(cur)
    out.append(_kpi("process", "Планирование", "План против ёмкости", pr["load_pct"], "%", "до 110%",
                    _status(pr["load_pct"], lambda x: x <= 110, lambda x: x <= 130), s))
    v = t.get("dor_violations")
    out.append(_kpi("process", "Планирование", "Задачи спринта не по DoR", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 5), s))
    bus = t.get("bus_pct")
    out.append(_kpi("process", "Планирование", "Доля bus в спринте", bus, "%", "50% ±10",
                    _status(bus, lambda x: 40 <= x <= 60, lambda x: 30 <= x <= 70), s,
                    f"tech {t.get('tech_pct')}%, sup {t.get('sup_pct')}%"))
    # Grooming
    reserve = proc.get("reserve") or []
    for r in reserve:
        if r.get("need_sp"):
            v = r.get("sprints")
            out.append(_kpi("process", "Груминг", f"Запас: {r['tool']}", v, "спринта", "от 1",
                            _status(v, lambda x: x >= 1, lambda x: x >= 0.5), s,
                            f"{r['reserve_sp']} SP, {r['tasks']} задач; нужно {r['need_sp']:g} SP на спринт"))
    if "unestimated" in proc:
        v = proc.get("unestimated")
        out.append(_kpi("process", "Груминг", "Неоценённые задачи старше 2 недель", v, "шт", "0",
                        _status(v, lambda x: x == 0, lambda x: x <= 10), s))
    if "external" in proc:
        v = len(proc.get("external") or [])
        out.append(_kpi("process", "Груминг", "Внешние тикеты без задачи в DM (фильтр 58785)", v, "шт", "0",
                        _status(v, lambda x: x == 0, lambda x: x <= 2), s))
    # Daily
    v = t.get("logged_days")
    wd = t.get("covered_days") or t.get("work_days") or 10
    out.append(_kpi("process", "Дейли", "Дней со списанием времени (в среднем на человека)", v, f"из {wd}",
                    "от 80% дней", _status(_pct(v, wd), lambda x: x >= 80, lambda x: x >= 60), s))
    v = t.get("visible_pct")
    out.append(_kpi("process", "Дейли", "Видимое время (списано / доступно)", v, "%", "от 70%",
                    visibility_status(v, t.get("covered_days")), s,
                    f"Невидимо {_invisible(t)} ч на команду; учтено дней: {t.get('covered_days')}"))
    v = len(proc.get("stale") or [])
    out.append(_kpi("process", "Дейли", "Задачи в работе без движения > 3 раб. дней", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 3), s))
    # Review
    v = rv.get("first_response_p75")
    out.append(_kpi("process", "Код-ревью", "Первый ответ ревьюера, P75", v, "раб. дн.", "до 1",
                    _status(v, lambda x: x <= 1, lambda x: x <= 2), s, f"P50 {rv.get('first_response_p50')}, P90 {rv.get('first_response_p90')}"))
    v = rv.get("over4_count")
    out.append(_kpi("process", "Код-ревью", "MR дольше 4 раб. дней", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 2), s, f"{rv.get('over4_pct')}% смерженных"))
    v = rv.get("no_review_pct")
    out.append(_kpi("process", "Код-ревью", "MR без ревью другого человека", v, "%", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 10), s))
    v = rv.get("top_reviewer_pct")
    out.append(_kpi("process", "Код-ревью", "Доля ревью у одного человека", v, "%", "до 25%",
                    _status(v, lambda x: x <= 25, lambda x: x <= 35), s, f"@{rv.get('top_reviewer')}" if rv.get("top_reviewer") else ""))
    v = rv.get("convention_pct")
    out.append(_kpi("process", "Код-ревью", "Комментарии по конвенции", v, "%", "от 80%",
                    _status(v, lambda x: x >= 80, lambda x: x >= 50), s, f"из {rv.get('comments')} комментариев"))
    v = rv.get("blocking_violations")
    out.append(_kpi("process", "Код-ревью", "Нарушения правил blocking", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 1), s,
                    "Закрыт не автором комментария или MR смержен с открытым blocking"))
    # Retro
    retro = proc.get("retro") or {}
    v = retro.get("open_stale")
    out.append(_kpi("process", "Ретро", "Открытые retro-action-item старше 4 недель", v, "шт", "0",
                    _status(v, lambda x: x == 0, lambda x: x <= 1), s, f"открыто всего {retro.get('open')}"))
    v = retro.get("created")
    out.append(_kpi("process", "Ретро", "Новых договорённостей за спринт", v, "шт", "от 1",
                    _status(v, lambda x: x >= 1, lambda x: True), s))
    return out


def _health_kpi(cur: SprintMetricsRow, rows: list[SprintMetricsRow], closed: list[SprintMetricsRow]) -> list[dict[str, Any]]:
    out = []
    if not closed:
        return out
    last = closed[-1]
    s = _short(last.name)
    done = [(_team(r).get("done_count") or 0) for r in closed]
    med = _median([float(x) for x in done])
    v = _team(last).get("done_count")
    out.append(_kpi("health", "Темп", "Закрыто задач в прошлом спринте", v, "шт", f"не ниже медианы {med}",
                    _status(v, lambda x: x >= (med or 0), lambda x: x >= (med or 0) * 0.8), s))
    t = _team(last)
    total = sum((t.get(k) or 0) for k in ("bus_sp", "tech_sp", "sup_sp", "other_sp"))
    v = _pct(t.get("bus_sp"), total)
    out.append(_kpi("health", "Смысл", "Доля нового (bus) в работе", v, "%", "около 50%",
                    _status(v, lambda x: x >= 40, lambda x: x >= 30), s))
    rv = ((last.process_json or {}).get("review") or {})
    v = rv.get("top_reviewer_pct")
    out.append(_kpi("health", "Концентрация", "Ревью на одном человеке", v, "%", "до 25%",
                    _status(v, lambda x: x <= 25, lambda x: x <= 35), s, f"@{rv.get('top_reviewer')}" if rv.get("top_reviewer") else ""))
    goals: dict[str, int] = {}
    for i in last.issues_json or []:
        if i.get("sprint_goal") and i.get("assignee") not in (None, UNASSIGNED_LOGIN):
            goals[i["assignee"]] = goals.get(i["assignee"], 0) + 1
    if goals:
        who, cnt = max(goals.items(), key=lambda kv: kv[1])
        v = _pct(cnt, sum(goals.values()))
        out.append(_kpi("health", "Концентрация", "Цели спринта на одном человеке", v, "%", "до 25%",
                        _status(v, lambda x: x <= 25, lambda x: x <= 40), s, f"@{who}"))
    return out

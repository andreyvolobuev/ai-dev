"""Sprint metrics: JSON API for Grafana (Infinity datasource) + a page.

All endpoints are read-only and open, like the rest of the dashboard —
the team agreed per-developer numbers are visible to everyone.

* ``GET /api/sprint-metrics/sprints`` — team sprints, newest first.
* ``GET /api/sprint-metrics?sprint=current|all|<id>&team=yes|no|only``
  — one flat row per developer (and a "Вся команда" row).
* ``GET /api/sprint-metrics/issues?sprint=current|<id>&assignee=<login>``
  — drill-down: how every issue of the sprint was classified.
* ``GET /api/sprint-metrics/unplanned?sprint=...&assignee=...&kind=...``
  — findings to talk through: added without urgency, time and MRs
  outside the sprint, MRs without a task, DoR breaks.
* ``GET /api/sprint-metrics/self?sprint=...&n=6`` — every developer
  against their own median of the previous ``n`` closed sprints.
* ``GET|POST /api/sprint-metrics/collect`` — status / run the collector
  now (also the button on the page, ``POST /sprints/collect``).
* ``GET /sprints`` — the same table as an HTML page.
"""

from __future__ import annotations

import statistics
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from virtual_dev.application.services.sprint_metrics import TEAM_LOGIN
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import SprintMetricsRow


def _short(name: str) -> str:
    """«26 Q4 S5 (30.11 - 13.12)» -> «26 Q4 S5» for chart axes."""
    return name.split(" (", 1)[0]


def _sprint_info(row: SprintMetricsRow) -> dict[str, Any]:
    return {
        "sprint_id": row.sprint_id,
        "sprint_name": row.name,
        "sprint_short": _short(row.name),
        "sprint_state": row.state,
        "sprint_start": row.start_at.isoformat() if row.start_at else None,
        "sprint_end": row.end_at.isoformat() if row.end_at else None,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
    }


async def _load(
    factory: async_sessionmaker[AsyncSession], sprint: str,
) -> list[SprintMetricsRow]:
    async with session_scope(factory) as session:
        rows = list((await session.execute(select(SprintMetricsRow))).scalars().all())
    rows.sort(key=lambda r: (r.start_at is None, r.start_at), reverse=False)
    if sprint == "all":
        return rows
    if sprint in ("", "current"):
        active = [r for r in rows if r.state == "active"]
        return active[-1:] or rows[-1:]
    if sprint == "previous":
        closed = [r for r in rows if r.state == "closed"]
        return closed[-1:]
    try:
        sprint_id = int(sprint)
    except ValueError:
        return [r for r in rows if r.name == sprint or _short(r.name) == sprint]
    return [r for r in rows if r.sprint_id == sprint_id]


_KIND_TEXT = {
    "added_unjustified": "Добавлена в спринт без Blocker/Critical",
    "worklog_out_of_sprint": "Время на задачу DM/BOTS не из спринта",
    "worklog_other_project": "Время на задачу другой команды",
    "mr_no_task": "MR без задачи",
    "mr_not_in_sprint": "MR по задаче не из спринта",
    "mr_foreign_repo": "MR в чужом репозитории",
    "dor": "Задача в спринте не по DoR",
}

# What "compare with yourself" looks at.
_SELF_METRICS = (
    "planned_sp", "done_sp", "done_planned_sp", "plan_done_pct", "added_count",
    "not_done_sp", "logged_hours", "visible_pct", "unplanned_pct", "overrun_pct",
    "mr_count", "mr_no_task", "cycle_days_median", "returns_count", "goal_done_count",
)


def build_router(
    factory: async_sessionmaker[AsyncSession],
    templates: Jinja2Templates,
    collector: Any = None,
) -> APIRouter:
    router = APIRouter()

    def _collect_status() -> dict[str, Any]:
        if collector is None:
            return {"configured": False}
        return {"configured": True, **collector.status, "running": collector.is_running}

    @router.get("/api/sprint-metrics/collect")
    async def collect_status() -> dict[str, Any]:
        return _collect_status()

    @router.post("/api/sprint-metrics/collect")
    async def collect_now() -> dict[str, Any]:
        """Run the collector now instead of waiting for the hourly tick."""
        if collector is None:
            raise HTTPException(status_code=503, detail="sprint metrics collector is not configured")
        started = collector.start_now()
        return {"started": started, **_collect_status()}

    @router.post("/sprints/collect")
    async def collect_now_form() -> RedirectResponse:
        if collector is not None:
            collector.start_now()
        return RedirectResponse("/sprints", status_code=303)

    @router.get("/api/sprint-metrics/sprints")
    async def sprints() -> list[dict[str, Any]]:
        rows = await _load(factory, "all")
        return [_sprint_info(r) for r in reversed(rows)]

    @router.get("/api/sprint-metrics")
    async def metrics(
        sprint: str = "current", team: str = "yes", assignee: str = "",
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in await _load(factory, sprint):
            info = _sprint_info(row)
            for dev in row.developers_json or []:
                is_team = dev.get("assignee") == TEAM_LOGIN
                if (team == "no" and is_team) or (team == "only" and not is_team):
                    continue
                # assignee="*" (Grafana's "All") means the whole-team row.
                if assignee and dev.get("assignee") != assignee:
                    continue
                out.append({**info, **dev})
        return out

    @router.get("/api/sprint-metrics/unplanned")
    async def unplanned(
        sprint: str = "current", assignee: str = "", kind: str = "",
    ) -> list[dict[str, Any]]:
        kinds = {k for k in kind.split(",") if k}
        exclude = {k[1:] for k in kinds if k.startswith("-")}
        include = kinds - {f"-{k}" for k in exclude}
        out: list[dict[str, Any]] = []
        for row in await _load(factory, sprint):
            info = _sprint_info(row)
            for item in row.unplanned_json or []:
                if assignee and assignee != TEAM_LOGIN and item.get("assignee") != assignee:
                    continue
                if include and item.get("kind") not in include:
                    continue
                if item.get("kind") in exclude:
                    continue
                out.append({**info, **item, "kind_text": _KIND_TEXT.get(item.get("kind"), item.get("kind"))})
        return out

    @router.get("/api/sprint-metrics/self")
    async def self_compare(sprint: str = "current", n: int = 6) -> list[dict[str, Any]]:
        """Each developer vs their own median of the previous ``n`` closed sprints."""
        rows = await _load(factory, "all")
        target = await _load(factory, sprint)
        if not target:
            return []
        cur = target[0]
        before = [r for r in rows if r.state == "closed" and r.start_at and cur.start_at
                  and r.start_at < cur.start_at][-n:]
        history: dict[str, list[dict[str, Any]]] = {}
        for r in before:
            for dev in r.developers_json or []:
                history.setdefault(str(dev.get("assignee")), []).append(dev)
        out: list[dict[str, Any]] = []
        for dev in cur.developers_json or []:
            login = str(dev.get("assignee"))
            past = history.get(login, [])
            rec: dict[str, Any] = {
                "assignee": login, "assignee_name": dev.get("assignee_name"),
                "sprints_in_history": len(past),
            }
            for metric in _SELF_METRICS:
                now = dev.get(metric)
                values = [p.get(metric) for p in past if isinstance(p.get(metric), (int, float))]
                med = round(statistics.median(values), 2) if values else None
                rec[metric] = now
                rec[f"{metric}_median"] = med
                rec[f"{metric}_delta"] = (
                    round(now - med, 2) if isinstance(now, (int, float)) and med is not None else None
                )
            out.append(rec)
        return out

    @router.get("/api/sprint-metrics/issues")
    async def issues(sprint: str = "current", assignee: str = "") -> list[dict[str, Any]]:
        rows = await _load(factory, sprint)
        if not rows:
            raise HTTPException(status_code=404, detail="sprint not found")
        out: list[dict[str, Any]] = []
        for row in rows:
            info = _sprint_info(row)
            for issue in row.issues_json or []:
                if assignee and assignee != TEAM_LOGIN and issue.get("assignee") != assignee:
                    continue
                out.append({**info, **issue})
        return out

    @router.get("/sprints", response_class=HTMLResponse)
    async def sprints_page(request: Request, sprint: str = "current") -> HTMLResponse:
        all_rows = await _load(factory, "all")
        rows = await _load(factory, sprint)
        current = rows[0] if rows else None
        return templates.TemplateResponse(
            request, "sprints.html",
            {
                "sprints": list(reversed(all_rows)),
                "current": current,
                "developers": (current.developers_json if current else []),
                "collect": _collect_status(),
            },
        )

    return router

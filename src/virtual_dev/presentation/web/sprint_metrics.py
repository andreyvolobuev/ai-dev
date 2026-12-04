"""Sprint metrics: JSON API for Grafana (Infinity datasource) + a page.

All endpoints are read-only and open, like the rest of the dashboard —
the team agreed per-developer numbers are visible to everyone.

* ``GET /api/sprint-metrics/sprints`` — team sprints, newest first.
* ``GET /api/sprint-metrics?sprint=current|all|<id>&team=yes|no|only``
  — one flat row per developer (and a "Вся команда" row).
* ``GET /api/sprint-metrics/issues?sprint=current|<id>&assignee=<login>``
  — drill-down: how every issue of the sprint was classified.
* ``GET /sprints`` — the same table as an HTML page.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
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


def build_router(
    factory: async_sessionmaker[AsyncSession],
    templates: Jinja2Templates,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/sprint-metrics/sprints")
    async def sprints() -> list[dict[str, Any]]:
        rows = await _load(factory, "all")
        return [_sprint_info(r) for r in reversed(rows)]

    @router.get("/api/sprint-metrics")
    async def metrics(sprint: str = "current", team: str = "yes") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in await _load(factory, sprint):
            info = _sprint_info(row)
            for dev in row.developers_json or []:
                is_team = dev.get("assignee") == TEAM_LOGIN
                if (team == "no" and is_team) or (team == "only" and not is_team):
                    continue
                out.append({**info, **dev})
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
            },
        )

    return router

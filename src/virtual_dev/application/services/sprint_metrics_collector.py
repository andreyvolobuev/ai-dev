"""Periodic collector: Jira sprint reports -> ``sprint_metrics`` table.

Runs as a :class:`PollerWorker` tick. Closed sprints never change, so
each is computed once; the active sprint is recomputed on every tick.
Plain code, no LLM — the numbers must be the same on every run.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from virtual_dev.adapters.task_tracker.jira import _parse_jira_datetime
from virtual_dev.adapters.task_tracker.jira_sprint_reports import (
    JiraSprintReportClient,
    to_sprint_ref,
)
from virtual_dev.application.services.sprint_metrics import compute_sprint_metrics
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import SprintMetricsRow

_REPORT_BUCKETS = (
    "completedIssues",
    "issuesNotCompletedInCurrentSprint",
    "puntedIssues",
    "issuesCompletedInAnotherSprint",
)


class SprintMetricsCollector:
    def __init__(
        self,
        *,
        client: JiraSprintReportClient,
        session_factory: async_sessionmaker[AsyncSession],
        board_id: int,
        name_regex: str,
    ) -> None:
        self._client = client
        self._session_factory = session_factory
        self._board_id = board_id
        self._name_re = re.compile(name_regex)

    async def tick(self) -> dict[str, int]:
        raw = await asyncio.to_thread(self._client.board_sprints, self._board_id)
        team_raw = [s for s in raw if self._name_re.search(str(s.get("name") or ""))]
        team = {int(s["id"]): to_sprint_ref(s) for s in team_raw}

        async with session_scope(self._session_factory) as session:
            stored = {
                row.sprint_id: row.state
                for row in (await session.execute(select(SprintMetricsRow))).scalars()
            }

        todo = [
            s for s in team_raw
            if str(s.get("state")).lower() == "active"
            or (
                str(s.get("state")).lower() == "closed"
                and stored.get(int(s["id"])) != "closed"
            )
        ]
        computed = 0
        for sprint_raw in todo:
            try:
                await self._compute_and_store(sprint_raw, team)
                computed += 1
            except Exception:
                # One broken sprint must not block the rest; next tick retries.
                logger.exception("sprint metrics: failed for sprint {}", sprint_raw.get("name"))
        return {"team_sprints": len(team), "computed": computed}

    async def _compute_and_store(self, sprint_raw: dict[str, Any], team: dict) -> None:
        sprint = to_sprint_ref(sprint_raw)
        report = await asyncio.to_thread(self._client.sprint_report, self._board_id, sprint.id)
        keys = sorted({
            e["key"] for bucket in _REPORT_BUCKETS for e in report.get(bucket) or [] if e.get("key")
        })
        details = await asyncio.to_thread(self._client.issue_details, keys) if keys else {}
        metrics = compute_sprint_metrics(sprint, report, details, team)

        row = SprintMetricsRow(
            sprint_id=sprint.id,
            board_id=self._board_id,
            name=sprint.name,
            state=sprint.state,
            start_at=sprint.start,
            end_at=_parse_jira_datetime(sprint_raw.get("endDate")),
            complete_at=_parse_jira_datetime(sprint_raw.get("completeDate")),
            developers_json=[d.to_dict() for d in metrics.developers],
            issues_json=[asdict(i) for i in metrics.issues],
            computed_at=datetime.now(UTC),
        )
        async with session_scope(self._session_factory) as session:
            await session.merge(row)
        logger.info(
            "sprint metrics: {} ({}) — {} developers, {} issues",
            sprint.name, sprint.state, len(metrics.developers) - 1, len(metrics.issues),
        )

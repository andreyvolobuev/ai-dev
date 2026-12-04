"""Periodic collector: Jira + GitLab + Planeta -> ``sprint_metrics`` table.

Runs as a :class:`PollerWorker` tick. Closed sprints never change, so
each is computed once (and again only when ``METRICS_VERSION`` grows);
the active sprint is recomputed on every tick. Plain code, no LLM — the
numbers must be the same on every run. GitLab and Planeta are optional:
if one of them fails the sprint is still stored, without that part.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any, Protocol

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from virtual_dev.adapters.task_tracker.jira import _parse_jira_datetime
from virtual_dev.adapters.task_tracker.jira_sprint_reports import (
    JiraSprintReportClient,
    to_sprint_ref,
)
from virtual_dev.application.services.sprint_metrics import (
    MergeRequestInfo,
    compute_sprint_metrics,
)
from virtual_dev.application.services.sprint_metrics_extra import enrich
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import SprintMetricsRow

# Bump when the computation changes: closed sprints get recomputed once.
METRICS_VERSION = 2

_REPORT_BUCKETS = (
    "completedIssues",
    "issuesNotCompletedInCurrentSprint",
    "puntedIssues",
    "issuesCompletedInAnotherSprint",
)


class _MergeRequestSource(Protocol):
    def merge_requests(self, authors: list[str], start: str, end: str) -> list[MergeRequestInfo]: ...


class _AbsenceSource(Protocol):
    def absences(self, start: date, end: date) -> dict[str, set[date]]: ...


class SprintMetricsCollector:
    def __init__(
        self,
        *,
        client: JiraSprintReportClient,
        session_factory: async_sessionmaker[AsyncSession],
        board_id: int,
        name_regex: str,
        team: list[str] | None = None,
        gitlab: _MergeRequestSource | None = None,
        planeta: _AbsenceSource | None = None,
        own_groups: tuple[str, ...] = ("sd-data-mining", "sd-bots"),
        jira_url: str = "https://jira.2gis.ru",
        today: date | None = None,
    ) -> None:
        self._client = client
        self._session_factory = session_factory
        self._board_id = board_id
        self._name_re = re.compile(name_regex)
        self._team = list(team or [])
        self._gitlab = gitlab
        self._planeta = planeta
        self._own_groups = own_groups
        self._jira_url = jira_url
        self._today = today
        # One run at a time: the hourly poller and the "collect now" button
        # must not compute the same sprint twice in parallel.
        self._lock = asyncio.Lock()
        self._background: asyncio.Task[None] | None = None
        self.status: dict[str, Any] = {
            "running": False, "started_at": None, "finished_at": None,
            "result": None, "error": None,
        }

    @property
    def is_running(self) -> bool:
        pending = self._background is not None and not self._background.done()
        return self._lock.locked() or pending

    def start_now(self) -> bool:
        """Kick off a run in the background (the UI button). False if one is running."""
        if self.is_running:
            return False

        async def _run() -> None:
            try:
                await self.tick()
            except Exception:
                logger.exception("sprint metrics: manual run failed")

        self._background = asyncio.create_task(_run(), name="sprint-metrics-manual")
        return True

    async def tick(self) -> dict[str, int]:
        async with self._lock:
            self.status.update(
                running=True, started_at=datetime.now(UTC).isoformat(), error=None,
            )
            try:
                result = await self._tick()
            except Exception as exc:
                self.status.update(error=f"{type(exc).__name__}: {exc}")
                raise
            else:
                self.status.update(result=result)
                return result
            finally:
                self.status.update(running=False, finished_at=datetime.now(UTC).isoformat())

    async def _tick(self) -> dict[str, int]:
        raw = await asyncio.to_thread(self._client.board_sprints, self._board_id)
        team_raw = [s for s in raw if self._name_re.search(str(s.get("name") or ""))]
        team = {int(s["id"]): to_sprint_ref(s) for s in team_raw}

        async with session_scope(self._session_factory) as session:
            stored = {
                row.sprint_id: (row.state, row.version)
                for row in (await session.execute(select(SprintMetricsRow))).scalars()
            }

        def needs(s: dict[str, Any]) -> bool:
            state = str(s.get("state")).lower()
            if state == "active":
                return True
            if state != "closed":
                return False
            prev = stored.get(int(s["id"]))
            return prev is None or prev[0] != "closed" or (prev[1] or 0) < METRICS_VERSION

        todo = [s for s in team_raw if needs(s)]
        computed = 0
        for sprint_raw in todo:
            try:
                await self._compute_and_store(sprint_raw, team)
                computed += 1
            except Exception:
                # One broken sprint must not block the rest; next tick retries.
                logger.exception("sprint metrics: failed for sprint {}", sprint_raw.get("name"))
        return {"team_sprints": len(team), "computed": computed}

    def _window(self, sprint_raw: dict[str, Any]) -> tuple[date, date] | None:
        start = _parse_jira_datetime(sprint_raw.get("startDate"))
        end = _parse_jira_datetime(sprint_raw.get("completeDate")) or _parse_jira_datetime(
            sprint_raw.get("endDate")
        )
        if not start or not end:
            return None
        end_day = _parse_jira_datetime(sprint_raw.get("endDate")) or end
        last = min(end.date(), end_day.date())
        if str(sprint_raw.get("state")).lower() == "active":
            last = min(end_day.date(), self._today or date.today())
        return start.date(), last

    async def _compute_and_store(self, sprint_raw: dict[str, Any], team: dict) -> None:
        sprint = to_sprint_ref(sprint_raw)
        report = await asyncio.to_thread(self._client.sprint_report, self._board_id, sprint.id)
        keys = sorted({
            e["key"] for bucket in _REPORT_BUCKETS for e in report.get(bucket) or [] if e.get("key")
        })
        details = await asyncio.to_thread(self._client.issue_details, keys) if keys else {}
        metrics = compute_sprint_metrics(sprint, report, details, team)

        unplanned: list[dict[str, Any]] = []
        window = self._window(sprint_raw)
        if window is not None:
            start, end = window
            period: dict = {}
            mrs: list[MergeRequestInfo] = []
            absences: dict[str, set[date]] | None = None
            if self._team:
                try:
                    period = await asyncio.to_thread(
                        self._client.issues_with_worklogs, start.isoformat(), end.isoformat(), self._team,
                    )
                except Exception:
                    logger.exception("sprint metrics: worklogs failed for {}", sprint.name)
            if self._gitlab is not None and self._team:
                try:
                    mrs = await asyncio.to_thread(
                        self._gitlab.merge_requests, self._team, start.isoformat(), end.isoformat(),
                    )
                except Exception:
                    logger.exception("sprint metrics: gitlab failed for {}", sprint.name)
            if self._planeta is not None:
                try:
                    absences = await asyncio.to_thread(self._planeta.absences, start, end)
                except Exception:
                    logger.warning("sprint metrics: planeta unavailable for {}", sprint.name)
            items = enrich(
                metrics, window=window, details=details, period_issues=period,
                merge_requests=mrs, absences=absences, team=self._team,
                own_groups=self._own_groups, jira_url=self._jira_url,
            )
            unplanned = [asdict(i) for i in items]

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
            unplanned_json=unplanned,
            version=METRICS_VERSION,
            computed_at=datetime.now(UTC),
        )
        async with session_scope(self._session_factory) as session:
            await session.merge(row)
        logger.info(
            "sprint metrics: {} ({}) — {} developers, {} issues, {} findings",
            sprint.name, sprint.state, len(metrics.developers) - 1, len(metrics.issues), len(unplanned),
        )

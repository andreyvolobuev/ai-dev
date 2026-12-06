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
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, Protocol

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from virtual_dev.adapters.task_tracker.jira import _parse_jira_datetime
from virtual_dev.adapters.task_tracker.jira_sprint_reports import (
    JiraSprintReportClient,
    to_sprint_ref,
)
from virtual_dev.application.services.process_metrics import (
    RETRO_LABEL,
    ReviewInfo,
    reserve_by_tool,
    retro_items,
    review_from_notes,
    review_stats,
    scope_changes,
    stale_issues,
    unassigned_in_sprint,
)
from virtual_dev.application.services.sprint_metrics import (
    MergeRequestInfo,
    compute_sprint_metrics,
)
from virtual_dev.application.services.sprint_metrics_extra import covered_until, enrich, work_days
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import SprintMetricsRow

_MSK = timezone(timedelta(hours=3))

# Bump when the computation changes: closed sprints get recomputed once.
METRICS_VERSION = 10

_REPORT_BUCKETS = (
    "completedIssues",
    "issuesNotCompletedInCurrentSprint",
    "puntedIssues",
    "issuesCompletedInAnotherSprint",
)


class _MergeRequestSource(Protocol):
    def merge_requests(self, authors: list[str], start: str, end: str) -> list[MergeRequestInfo]: ...

    def discussions(self, project_id: int, iid: int) -> list[dict[str, Any]]: ...


# People per tool whose sprint goes to that tool (for the grooming reserve).
DEFAULT_TOOL_CAPACITY: dict[str, float] = {
    "Krusenstern": 3, "Rainbow": 3, "Alertilka": 1, "Analyst": 1,
    "Greeder": 1, "PTS": 1, "Translater": 1, "Боты": 1,
}
RESERVE_JQL = (
    'project in (DM, BOTS) AND resolution = Unresolved AND "Story Points" > 0 '
    'AND status != "Waiting For Response" AND created >= -270d'
)
UNESTIMATED_JQL = (
    'project in (DM, BOTS) AND resolution = Unresolved AND "Story Points" is EMPTY '
    'AND status != "Waiting For Response" AND created <= -14d AND created >= -270d'
)
EXTERNAL_FILTER_JQL = "filter = 58785"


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
        leads: tuple[str, ...] = ("an.volobuev", "g.golovin"),
        tool_capacity: dict[str, float] | None = None,
        sp_per_person: float = 6.0,
        hours_per_day_by_login: dict[str, float] | None = None,
    ) -> None:
        self._hours_by_login = dict(hours_per_day_by_login or {})
        self._leads = leads
        self._tool_capacity = dict(tool_capacity or DEFAULT_TOOL_CAPACITY)
        self._sp_per_person = sp_per_person
        self._retro: dict[str, Any] = {}
        self._future: list[dict[str, Any]] = []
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
        self._future = [s for s in team_raw if str(s.get("state")).lower() == "future"]
        try:
            self._retro = await asyncio.to_thread(
                self._client.search_details, f'labels = "{RETRO_LABEL}"',
            )
        except Exception:
            logger.exception("sprint metrics: retro items failed")
            self._retro = {}
        computed = 0
        for sprint_raw in todo:
            try:
                await self._compute_and_store(sprint_raw, team)
                computed += 1
            except Exception:
                # One broken sprint must not block the rest; next tick retries.
                logger.exception("sprint metrics: failed for sprint {}", sprint_raw.get("name"))
        return {"team_sprints": len(team), "computed": computed}

    def _now_msk(self) -> datetime:
        if self._today is not None:
            return datetime(self._today.year, self._today.month, self._today.day, 18, tzinfo=_MSK)
        return datetime.now(_MSK)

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
        mrs: list[MergeRequestInfo] = []
        window = self._window(sprint_raw)
        if window is not None:
            start, end = window
            period: dict = {}
            absences: dict[str, set[date]] | None = None
            if self._team:
                try:
                    period = await asyncio.to_thread(
                        # Hours are logged on the next daily: look a few days past the end.
                        self._client.issues_with_worklogs, start.isoformat(),
                        (end + timedelta(days=5)).isoformat(), self._team,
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
            full_end = end
            covered_end = end
            if sprint.state == "active":
                end_raw = _parse_jira_datetime(sprint_raw.get("endDate"))
                full_end = end_raw.date() if end_raw else end
                covered_end = covered_until(self._now_msk())
            if self._planeta is not None:
                try:
                    absences = await asyncio.to_thread(self._planeta.absences, start, full_end)
                except Exception:
                    logger.warning("sprint metrics: planeta unavailable for {}", sprint.name)
            items = enrich(
                metrics, window=window, details=details, period_issues=period,
                merge_requests=mrs, absences=absences, team=self._team,
                own_groups=self._own_groups, jira_url=self._jira_url,
                full_end=full_end, covered_end=covered_end,
                hours_per_day_by_login=self._hours_by_login,
            )
            unplanned = [asdict(i) for i in items]

        process: dict[str, Any] = {}
        try:
            process = await self._process(sprint_raw, sprint, metrics, details, window, mrs if window else [])
        except Exception:
            logger.exception("sprint metrics: process part failed for {}", sprint.name)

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
            process_json=process,
            version=METRICS_VERSION,
            computed_at=datetime.now(UTC),
        )
        async with session_scope(self._session_factory) as session:
            await session.merge(row)
        logger.info(
            "sprint metrics: {} ({}) — {} developers, {} issues, {} findings",
            sprint.name, sprint.state, len(metrics.developers) - 1, len(metrics.issues), len(unplanned),
        )

    # -- process health ---------------------------------------------------
    async def _process(
        self, sprint_raw: dict[str, Any], sprint: Any, metrics: Any,
        details: dict[str, Any], window: tuple[date, date] | None,
        mrs: list[MergeRequestInfo],
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        active = sprint.state == "active"
        out: dict[str, Any] = {
            "scope": scope_changes(
                sprint_id=sprint.id, sprint_start=sprint.start, outcomes=metrics.issues,
                details=details, leads=self._leads, jira_url=self._jira_url,
            ),
            "unassigned": unassigned_in_sprint(metrics.issues, self._jira_url),
        }
        if window is not None:
            out["retro"] = retro_items(self._retro, window=window, now=now, jira_url=self._jira_url)
            if self._gitlab is not None and mrs:
                out["review"] = await self._reviews(mrs, now)
        if not active:
            return out
        out["stale"] = stale_issues(details, now, self._jira_url)
        checks = {
            "reserve": self._reserve,
            "unestimated": lambda: self._client.count(UNESTIMATED_JQL),
            "external": self._external,
            "next_sprint": self._next_sprint,
        }
        for name, fn in checks.items():
            try:
                out[name] = await asyncio.to_thread(fn)
            except Exception:
                logger.exception("sprint metrics: {} failed", name)
        out["snapshot_at"] = now.isoformat()
        return out

    async def _reviews(self, mrs: list[MergeRequestInfo], now: datetime) -> dict[str, Any]:
        own = [m for m in mrs if m.repo.split("/")[0] in self._own_groups]
        reviews: list[ReviewInfo] = []
        for m in own:
            base = ReviewInfo(
                author=m.author, repo=m.repo, iid=m.iid, title=m.title, url=m.url,
                state=m.state, created_at=m.created_at, merged_at=m.merged_at,
            )
            try:
                disc = await asyncio.to_thread(self._gitlab.discussions, m.project_id, m.iid)
            except Exception:
                logger.warning("sprint metrics: discussions failed for {}", m.url)
                disc = []
            reviews.append(review_from_notes(base, disc))
        return review_stats(reviews, now=now, team=self._team)

    def _reserve(self) -> list[dict[str, Any]]:
        found = self._client.search_details(RESERVE_JQL)
        active_ids = {int(s["id"]) for s in self._client.board_sprints(self._board_id)
                      if str(s.get("state")).lower() == "active"}
        return reserve_by_tool(
            found, capacity_people=self._tool_capacity, sp_per_person=self._sp_per_person,
            active_sprint_ids=active_ids,
        )

    def _external(self) -> list[dict[str, Any]]:
        found = self._client.search_details(EXTERNAL_FILTER_JQL)
        return [
            {"key": d.key, "title": d.summary, "url": f"{self._jira_url}/browse/{d.key}",
             "assignee": d.assignee, "created": d.created.date().isoformat() if d.created else ""}
            for d in found.values()
        ]

    def _next_sprint(self) -> dict[str, Any] | None:
        if not self._future:
            return None
        nxt = self._future[0]
        found = self._client.search_details(f"sprint = {int(nxt['id'])}")
        planned: dict[str, dict[str, float]] = {}
        for d in found.values():
            rec = planned.setdefault(d.assignee or "-", {"count": 0, "sp": 0.0})
            rec["count"] += 1
            rec["sp"] += d.story_points or 0.0
        start = _parse_jira_datetime(nxt.get("startDate"))
        end = _parse_jira_datetime(nxt.get("endDate"))
        days: list[date] = []
        absent: dict[str, int] = {}
        if start and end:
            days = work_days(start.date(), end.date())
            if self._planeta is not None:
                try:
                    abs_ = self._planeta.absences(start.date(), end.date())
                    absent = {k: len([d for d in v if d in days]) for k, v in abs_.items()}
                except Exception:
                    logger.warning("sprint metrics: planeta unavailable for next sprint")
        return {
            "sprint_id": int(nxt["id"]), "name": str(nxt.get("name") or ""),
            "work_days": len(days) or 10, "absent": absent, "planned": planned,
        }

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
from virtual_dev.application.services import duty_metrics
from virtual_dev.application.services.delivery_metrics import (
    ALERT_TASK_FIELDS,
    ALERT_TASKS_JQL,
    BACKLOG_READY_JQL,
    BUGS_JQL,
    DEBT_JQL,
    alert_tasks,
    mr_hygiene,
    MR_KEY_RE,
    backlog_depth,
    bugs,
    burndown_evenness,
    challenge_backlog,
    debt_backlog,
    intake,
    estimate_accuracy,
    flow_times,
    punted_by_status,
)
from virtual_dev.application.services.process_metrics import (
    RETRO_LABEL,
    ReviewInfo,
    retro_items,
    review_from_notes,
    review_stats,
    scope_changes,
    stale_issues,
)
from virtual_dev.application.services.sprint_metrics import (
    CONTAINER_LABEL,
    MergeRequestInfo,
    compute_sprint_metrics,
)
from virtual_dev.application.services.sprint_metrics_extra import (
    covered_until,
    enrich,
    is_zero_sp_work,
    work_days,
)
from virtual_dev.application.services.work_calendar import KNOWN_YEARS
from virtual_dev.infrastructure.db.base import session_scope
from virtual_dev.infrastructure.db.models import MergedMrCacheRow, SprintMetricsRow

_MSK = timezone(timedelta(hours=3))

# Bump when the computation changes: closed sprints get recomputed once.
METRICS_VERSION = 35
FINAL_AFTER = timedelta(days=1)  # a closed sprint is recounted for a day, then frozen

_REPORT_BUCKETS = (
    "completedIssues",
    "issuesNotCompletedInCurrentSprint",
    "puntedIssues",
    "issuesCompletedInAnotherSprint",
)


class _MergeRequestSource(Protocol):
    def merge_requests(self, authors: list[str], start: str, end: str,
                       include_open: bool = False) -> list[MergeRequestInfo]: ...

    def discussions(self, project_id: int, iid: int) -> list[dict[str, Any]]: ...


EXTERNAL_FILTER_JQL = "filter = 58785"


class _ChatHistorySource(Protocol):
    base_url: str
    team: str

    def posts_since(self, channel: str, since: datetime) -> dict[str, dict[str, Any]]: ...

    def user_ids(self, usernames: list[str]) -> dict[str, str]: ...

    def users(self, ids: list[str]) -> dict[str, dict[str, Any]]: ...

    def pinned_count(self, channel: str) -> int: ...


# Where the team is asked for help, and the channels the duty watches
# (DM process «Работа с алертами», Dec 2026). The general Krusenstern
# channel is reported apart: it must simply be empty.
# Where customers ask DM; the team owes an answer in 4 working hours in each
# (team-data-mining: everything, feature-parsing-schedules-ppnot: the PTS
# transport source, feature-parser-ui: the Krusenstern UI).
REQUEST_CHANNELS = ("team-data-mining", "feature-parsing-schedules-ppnot", "feature-parser-ui")
CARD_CHANNELS = ("data-mining-help", "data-mining-help-pts")  # core-dino request cards
HANDOVER_CHANNEL = "data-mining-this"  # «Передаю дежурство ...» threads
DUTY_GROUP = "dm-duty"  # core-dino group Alertilka mentions
POKER_CHANNEL = "dm-planning-poker"
# data-mining-help is the team's private discussion of a request, not an
# alert and not an answer to the customer: it is not read here.
DUTY_CHANNELS = tuple(r.name for r in duty_metrics.DUTY_CHANNEL_RULES)  # added in duty_metrics
DUTY_LABEL_JQL = "labels = dm-duty ORDER BY created ASC"
KRUS_CHANNEL = "krusenstern-prod-alerts"
# Keys measured only while the sprint runs: kept when the sprint closes.
REVIEW_FETCH_PARALLEL = 6  # GitLab requests at once when reading MR discussions
SNAPSHOT_KEYS = ("backlog", "krus_open", "stale", "intake")  # known only while running: kept at the close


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
        hours_per_day_by_login: dict[str, float] | None = None,
        mattermost: _ChatHistorySource | None = None,
        duty_channels: tuple[str, ...] = DUTY_CHANNELS,
        duty_start: date | None = None,
        requests_since: date | None = None,
        dor_full_since: date | None = None,
        mr_stale_days: int = 30,
        cave_sprint_id: int = 0,
        dino_token: str = "",
        container_regex: str = "",
    ) -> None:
        # Container tasks opened every sprint (team review, one person's support): the bot
        # puts dm-container on them itself in the running sprint (Andrey, 25.12).
        self._container_re = re.compile(container_regex, re.IGNORECASE) if container_regex else None
        # The duty process starts on this day; before it alerts are shown without a verdict.
        self._duty_start = duty_start
        self._requests_since = requests_since or date(2026, 9, 1)
        self._dor_full_since = dor_full_since
        self._mr_stale_days = mr_stale_days
        self._cave_sprint_id = cave_sprint_id
        # (project_id, iid) -> (discussions, diff lines) of merged MRs: they do not change.
        self._merged_mr_cache: dict[tuple[int, int], tuple[list[dict[str, Any]], int | None]] = {}
        self._dino_token = dino_token
        self._mm = mattermost
        self._duty_channels = duty_channels
        self._chat: dict[str, Any] = {}
        self._debt_raw: list[dict[str, Any]] = []
        self._velocity: list[tuple[datetime | None, float]] = []
        self._prev_process: dict[int, dict[str, Any]] = {}
        self._hours_by_login = dict(hours_per_day_by_login or {})
        self._leads = leads
        self._retro: dict[str, Any] = {}
        self._future: list[dict[str, Any]] = []
        self._team_raw: list[dict[str, Any]] = []
        self._alert_raw: list[dict[str, Any]] = []
        self._alert_in_sprint: set[str] = set()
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
            all_rows = list((await session.execute(select(SprintMetricsRow))).scalars())
            stored = {row.sprint_id: (row.state, row.version) for row in all_rows}
            self._prev_process = {row.sprint_id: dict(row.process_json or {}) for row in all_rows}
            self._velocity = sorted(
                ((row.start_at, _team_done_sp(row.developers_json)) for row in all_rows
                 if row.state == "closed"),
                key=lambda x: (x[0] is None, x[0]),
            )

        def needs(s: dict[str, Any]) -> bool:
            state = str(s.get("state")).lower()
            if state == "active":
                return True
            if state != "closed":
                return False
            prev = stored.get(int(s["id"]))
            if prev is None or prev[0] != "closed" or (prev[1] or 0) < METRICS_VERSION:
                return True
            # Hours of the last days are logged on the next daily: keep counting a closed
            # sprint for a day after its close, then freeze it.
            done = _parse_jira_datetime(s.get("completeDate"))
            return done is not None and datetime.now(UTC) - done < FINAL_AFTER

        todo = [s for s in team_raw if needs(s)]
        self._future = [s for s in team_raw if str(s.get("state")).lower() == "future"]
        self._team_raw = team_raw
        try:
            self._retro = await asyncio.to_thread(
                self._client.search_details, f'labels = "{RETRO_LABEL}"',
            )
        except Exception:
            logger.exception("sprint metrics: retro items failed")
            self._retro = {}
        try:
            self._debt_raw = await asyncio.to_thread(
                self._client.raw_search, DEBT_JQL, ["labels", "created", "resolutiondate", "duedate", "summary", "assignee"],
            )
        except Exception:
            logger.exception("sprint metrics: tech debt backlog failed")
            self._debt_raw = []
        await self._load_alert_tasks()
        await self._load_chat(todo)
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
        if sprint.state == "active":
            details = await self._mark_containers(details)
        metrics = compute_sprint_metrics(sprint, report, details, team)

        unplanned: list[dict[str, Any]] = []
        mrs: list[MergeRequestInfo] = []
        # Sources that failed in this run: their tiles go grey instead of showing 0.
        failed: list[str] = []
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
                    failed.append("worklog")
            if self._gitlab is not None and self._team:
                try:
                    mrs = await asyncio.to_thread(
                        self._gitlab.merge_requests, self._team, start.isoformat(), end.isoformat(),
                        sprint.state == "active",
                    )
                except Exception:
                    logger.exception("sprint metrics: gitlab failed for {}", sprint.name)
                    failed.append("gitlab")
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
                dor_full_since=self._dor_full_since,
                mr_stale_days=self._mr_stale_days,
            )
            unplanned = [asdict(i) for i in items]

        process: dict[str, Any] = {}
        try:
            process = await self._process(sprint_raw, sprint, metrics, details, window, mrs if window else [])
            # The production calendar is hardcoded: a year past it means wrong working days.
            if window is not None and window[1].year > max(KNOWN_YEARS):
                logger.error("sprint metrics: work calendar has no year {}, extend work_calendar.py",
                             window[1].year)
                failed.append("calendar")
            if "bugs" not in process and window is not None:
                failed.append("bugs")
            process["failed_sources"] = failed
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

    async def _load_mr_cache(self, keys: list[tuple[int, int]]) -> None:
        """Merged MRs already fetched once, from the DB (it survives a deploy)."""
        need = [k for k in keys if k not in self._merged_mr_cache]
        if not need:
            return
        try:
            async with session_scope(self._session_factory) as session:
                rows = (await session.execute(select(MergedMrCacheRow).where(
                    MergedMrCacheRow.project_id.in_({k[0] for k in need})))).scalars().all()
            wanted = set(need)
            for r in rows:
                if (r.project_id, r.iid) in wanted:
                    self._merged_mr_cache[(r.project_id, r.iid)] = (list(r.discussions_json or []), r.diff_lines)
        except Exception:
            logger.warning("sprint metrics: merged MR cache not read")

    async def _save_mr_cache(self, fresh: list[tuple[tuple[int, int], tuple[list[dict[str, Any]], int | None]]]) -> None:
        if not fresh:
            return
        try:
            async with session_scope(self._session_factory) as session:
                for (pid, iid), (disc, lines) in fresh:
                    await session.merge(MergedMrCacheRow(project_id=pid, iid=iid, discussions_json=disc,
                                                         diff_lines=lines, cached_at=datetime.now(UTC)))
        except Exception:
            logger.warning("sprint metrics: merged MR cache not saved")

    async def _mark_containers(self, details: dict[str, Any]) -> dict[str, Any]:
        """Put dm-container on container tasks of the running sprint that lack it."""
        if self._container_re is None or not hasattr(self._client, "add_label"):
            return details
        from dataclasses import replace

        out = dict(details)
        for key, d in details.items():
            if CONTAINER_LABEL in d.labels or not self._container_re.search(d.summary or ""):
                continue
            try:
                await asyncio.to_thread(self._client.add_label, key, CONTAINER_LABEL)
            except Exception:
                logger.warning("sprint metrics: could not label container {}", key)
                continue
            logger.info("sprint metrics: {} labelled {}", key, CONTAINER_LABEL)
            out[key] = replace(d, labels=(*d.labels, CONTAINER_LABEL))
        return out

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
        }
        if window is not None:
            out["retro"] = retro_items(self._retro, window=window, now=now, jira_url=self._jira_url)
            if self._gitlab is not None and mrs:
                # A closed sprint is seen as at its end: MRs open then, with their age then.
                at = now if active else min(now, datetime(window[1].year, window[1].month, window[1].day,
                                                          23, 59, 59, tzinfo=_MSK))
                start_at = datetime(window[0].year, window[0].month, window[0].day, tzinfo=_MSK)
                out["review"] = await self._reviews(mrs, at, start_at)
        if window is not None:
            start_dt = datetime(window[0].year, window[0].month, window[0].day, tzinfo=_MSK)
            end_dt = datetime(window[1].year, window[1].month, window[1].day, tzinfo=_MSK) + timedelta(days=1)
            team = next((d for d in metrics.developers if d.assignee == "*"), None)
            planned_sp = float(team.planned_sp) if team is not None else 0.0
            out["evenness"] = burndown_evenness(
                metrics.issues, details, planned_sp=planned_sp, first=window[0], last=window[1],
            )
            try:
                found = await asyncio.to_thread(
                    self._client.search_details,
                    BUGS_JQL.format(start=window[0].isoformat(), end=(window[1] + timedelta(days=1)).isoformat()),
                )
                out["bugs"] = bugs(found, start=start_dt, end=end_dt, now=now, jira_url=self._jira_url,
                                  sprint_id=sprint.id)
            except Exception:
                logger.exception("sprint metrics: bugs failed for {}", sprint.name)
            at_debt = now if active else end_dt
            if self._debt_raw:
                out["debt"] = debt_backlog(self._debt_raw, at_debt, start_dt, self._jira_url)
                ch = challenge_backlog(self._debt_raw, sprint=sprint_raw, sprints=self._team_raw, at=at_debt)
                if ch is not None:
                    out["challenge"] = ch
            # Closed: status at the close. Running: what would fly out if it closed now.
            at_punt = now if active else (_parse_jira_datetime(sprint_raw.get("completeDate")) or end_dt)
            out["punted"] = punted_by_status(metrics.issues, details, at=at_punt, jira_url=self._jira_url)
            out["flow"] = flow_times(metrics.issues, details, start=start_dt, end=end_dt, now=now)
            out.update(self._chat_metrics(start_dt, end_dt, now, active=active))
            if active:
                prev_seen = ((self._prev_process.get(sprint.id) or {}).get("requests_queue") or {}).get("taken_seen")
                queue = await self._requests_queue(prev_seen or self._latest_seen())
                if queue is not None:
                    out["requests_queue"] = queue
            tasks = self._alert_tasks(start_dt, end_dt, now)
            if tasks is not None:
                out["alert_tasks"] = tasks
            await self._poker_titles(out)
        out["zero_sp_plan"] = zero_sp_plan(metrics.issues, details, self._jira_url)
        # Which DoR the sprint was checked by: the dashboard does not compare across the change.
        out["dor_full"] = bool(self._dor_full_since and sprint.start and sprint.start.date() >= self._dor_full_since)
        out["estimate"] = estimate_accuracy(metrics.issues, details, hours_per_sp=6.0, jira_url=self._jira_url)
        if not active:
            prev = self._prev_process.get(sprint.id) or {}
            for key in SNAPSHOT_KEYS:
                if key in prev and key not in out:
                    out[key] = prev[key]
            return out
        try:
            ready = await asyncio.to_thread(self._client.search_details, BACKLOG_READY_JQL)
            before = [v for at, v in self._velocity if sprint.start is None or (at and at < sprint.start)]
            out["backlog"] = backlog_depth(ready, before, now)
        except Exception:
            logger.exception("sprint metrics: backlog depth failed")
        if self._chat.get("krus") is not None:
            out["krus_open"] = self._chat["krus"]
        hygiene = await self._mr_hygiene(now)
        if hygiene is not None:
            out["mr_hygiene"] = hygiene
        out["stale"] = stale_issues(details, now, self._jira_url)
        checks = {
            "external": self._external,
            "intake": lambda: self._intake(details, now, sprint.start),
            "next_sprint": lambda: self._next_sprint(_parse_jira_datetime(sprint_raw.get("endDate"))),
        }
        for name, fn in checks.items():
            try:
                out[name] = await asyncio.to_thread(fn)
            except Exception:
                logger.exception("sprint metrics: {} failed", name)
        out["snapshot_at"] = now.isoformat()
        return out

    def _latest_seen(self) -> dict[str, str]:
        """«В работе» first seen, from the newest stored sprint that has it (survives a new sprint)."""
        for _sid, proc in sorted(self._prev_process.items(), reverse=True):
            seen = (proc.get("requests_queue") or {}).get("taken_seen")
            if seen:
                return dict(seen)
        return {}

    async def _duty_now(self, tasks: list[dict[str, Any]], users: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """Who is on duty now and whether the dm-duty issue, the core-dino group and the
        handover thread agree."""
        mm = self._mm
        if mm is None:
            return None
        now = datetime.now(UTC)
        handover: dict[str, dict[str, Any]] = {}
        try:
            handover = await asyncio.to_thread(mm.posts_since, HANDOVER_CHANNEL, now - timedelta(days=60))
        except Exception as exc:
            logger.warning("sprint metrics: {} unavailable: {}", HANDOVER_CHANNEL, exc)
        group: list[str] | None = None
        error = ""
        # The bot's own token first; a user token from the settings if the app refuses the bot.
        for token in ["", *([self._dino_token] if self._dino_token else [])]:
            try:
                group = await asyncio.to_thread(mm.dino_group, DUTY_GROUP, HANDOVER_CHANNEL, token=token)
                error = ""
                break
            except Exception as exc:
                error = f"нет доступа: {exc}"[:120]
                logger.warning("sprint metrics: core-dino group {}: {}", DUTY_GROUP, exc)
        names = {uid: u.get("username", "") for uid, u in users.items()}
        ids = sorted({str(p.get("user_id")) for p in handover.values()} - set(names))
        if ids:
            try:
                names.update({u: x.get("username", "") for u, x in (await asyncio.to_thread(mm.users, ids)).items()})
            except Exception:
                logger.warning("sprint metrics: handover users failed")
        return duty_metrics.duty_now(tasks, handover, group, now=now, usernames=names, jira_url=self._jira_url,
                                     base_url=mm.base_url, team_name=mm.team, group_error=error)

    async def _load_alert_tasks(self) -> None:
        """Tasks opened for alerts (dm-alert), once per tick, and which are in an open sprint."""
        try:
            self._alert_raw = await asyncio.to_thread(self._client.raw_search, ALERT_TASKS_JQL, ALERT_TASK_FIELDS)
            in_sprint = await asyncio.to_thread(
                self._client.raw_search, "labels = dm-alert AND sprint in openSprints()", ["summary"])
            self._alert_in_sprint = {str(i.get("key")) for i in in_sprint}
        except Exception:
            logger.exception("sprint metrics: alert tasks failed")
            self._alert_raw, self._alert_in_sprint = [], set()

    def _alert_tasks(self, start: datetime, end: datetime, now: datetime) -> dict[str, Any] | None:
        if not self._alert_raw:
            return None
        return alert_tasks(self._alert_raw, start=start, end=end, now=now, jira_url=self._jira_url,
                           in_sprint=self._alert_in_sprint)

    async def _mr_hygiene(self, now: datetime) -> list[dict[str, Any]] | None:
        """Abandoned open MRs in the team's groups (duty checks them, see the duty playbook)."""
        opener = getattr(self._gitlab, "open_in_groups", None)
        if opener is None or not self._own_groups:
            return None
        try:
            mrs = await asyncio.to_thread(opener, self._own_groups)
            keys = sorted({k.upper() for m in mrs for k in MR_KEY_RE.findall(f"{m.title} {m.source_branch}")})
            closed: dict[str, bool] = {}
            for i in range(0, len(keys), 100):
                raw = await asyncio.to_thread(
                    self._client.raw_search, f"key in ({', '.join(keys[i:i + 100])})", ["resolution"])
                closed.update({str(x.get("key")): bool((x.get("fields") or {}).get("resolution")) for x in raw})
        except Exception:
            logger.exception("sprint metrics: MR hygiene failed")
            return None
        return mr_hygiene(mrs, closed, now=now, stale_days=self._mr_stale_days)

    async def _requests_queue(self, taken_seen: dict[str, str]) -> dict[str, Any] | None:
        """Open requests now: core-dino cards and requests without a card (running sprint only)."""
        mm = self._mm
        c = self._chat
        if mm is None or not c:
            return None
        since = datetime(self._requests_since.year, self._requests_since.month, self._requests_since.day, tzinfo=_MSK)
        try:
            cards = {n: await asyncio.to_thread(mm.posts_since, n, since) for n in CARD_CHANNELS}
            requests = {n: await asyncio.to_thread(mm.posts_since, n, since) for n in REQUEST_CHANNELS}
        except Exception:
            logger.exception("sprint metrics: request cards failed")
            return None
        ids = sorted({str(p.get("user_id")) for ps in cards.values() for p in ps.values()} - set(c["usernames"]))
        usernames = dict(c["usernames"])
        if ids:
            usernames.update({u: x.get("username", "") for u, x in (await asyncio.to_thread(mm.users, ids)).items()})
        sources: dict[str, dict[str, Any]] = {}
        open_cards = []
        for posts in cards.values():
            for p in posts.values():
                if p.get("root_id") or usernames.get(str(p.get("user_id"))) != duty_metrics.CARD_BOT:
                    continue
                m = duty_metrics._CARD_RE.match(str(p.get("message") or ""))
                if m and duty_metrics.card_status(p)[0] != "closed":
                    open_cards.append(m.group(4))
        for sid in open_cards:
            try:
                sources[sid] = await asyncio.to_thread(mm.thread, sid)
            except Exception:
                logger.warning("sprint metrics: request {} not readable", sid)
        keys = sorted({k for th in [*sources.values(), *cards.values()] for x in th.values()
                       for k in duty_metrics._TASK_RE.findall(str(x.get("message") or ""))})
        task_closed: dict[str, bool] = {}
        for i in range(0, len(keys), 100):
            try:
                found = await asyncio.to_thread(
                    self._client.raw_search, f"key in ({', '.join(keys[i:i + 100])})", ["resolutiondate"])
                task_closed.update({str(x.get("key")): bool((x.get("fields") or {}).get("resolutiondate"))
                                    for x in found})
            except Exception:
                logger.warning("sprint metrics: task keys of requests failed")
        return duty_metrics.request_queue(
            cards, sources, requests, since=since, now=datetime.now(UTC), team_ids=c["team_ids"],
            bot_ids=c["bot_ids"], usernames=usernames, base_url=mm.base_url, team_name=mm.team,
            schedule=c["schedule"], taken_seen=dict(taken_seen), task_closed=task_closed,
        )

    async def refresh_alerts(self) -> dict[str, int]:
        """Alerts, reactions and alert tasks of the running sprint only: the duty's queue is
        refreshed more often than the rest of the dashboard. Skipped while a full run goes."""
        if self._mm is None or self._lock.locked():
            return {"alerts": 0}
        async with self._lock:
            raw = await asyncio.to_thread(self._client.board_sprints, self._board_id)
            team_raw = [s for s in raw if self._name_re.search(str(s.get("name") or ""))]
            active = [s for s in team_raw if str(s.get("state")).lower() == "active"]
            window = self._window(active[0]) if active else None
            if window is None:
                return {"alerts": 0}
            self._team_raw = team_raw
            await self._load_alert_tasks()
            await self._load_chat(active)
            now = datetime.now(UTC)
            start_dt = datetime(window[0].year, window[0].month, window[0].day, tzinfo=_MSK)
            end_dt = datetime(window[1].year, window[1].month, window[1].day, tzinfo=_MSK) + timedelta(days=1)
            fresh = self._chat_metrics(start_dt, end_dt, now, active=True)
            sid = int(active[0]["id"])
            async with session_scope(self._session_factory) as session:
                cur = await session.get(SprintMetricsRow, sid)
                seen = ((cur.process_json or {}).get("requests_queue") or {}).get("taken_seen") if cur else None
            queue = await self._requests_queue(seen or self._latest_seen())
            if queue is not None:
                fresh["requests_queue"] = queue
            tasks = self._alert_tasks(start_dt, end_dt, now)
            if tasks is not None:
                fresh["alert_tasks"] = tasks
            if not fresh:
                return {"alerts": 0}
            async with session_scope(self._session_factory) as session:
                row = await session.get(SprintMetricsRow, sid)
                if row is None:
                    return {"alerts": 0}
                row.process_json = {**(row.process_json or {}), **fresh, "alerts_at": now.isoformat()}
            return {"alerts": 1}

    # -- Mattermost: requests and alerts ---------------------------------
    async def _load_chat(self, todo: list[dict[str, Any]]) -> None:
        """Channel history once per tick, back to the oldest sprint being computed."""
        self._chat = {}
        if self._mm is None or not todo:
            return
        starts = [d for d in (_parse_jira_datetime(s.get("startDate")) for s in todo) if d is not None]
        if not starts:
            return
        since: datetime = min(starts) - timedelta(days=1)
        # Huge channels are read only for the running sprint and one just closed (its final
        # recount), not for old sprints recounted after a METRICS_VERSION bump.
        now = datetime.now(UTC)
        fresh = [
            d for s in todo
            if (d := _parse_jira_datetime(s.get("startDate"))) is not None and (
                str(s.get("state")).lower() == "active"
                or ((c := _parse_jira_datetime(s.get("completeDate"))) is not None and now - c < 2 * FINAL_AFTER))
        ]
        recent: datetime = min(fresh or [max(starts)]) - timedelta(days=1)
        mm = self._mm
        channels: dict[str, dict[str, dict[str, Any]]] = {}
        loaded_since: dict[str, datetime] = {}
        unavailable: list[str] = []
        for name in (*REQUEST_CHANNELS, POKER_CHANNEL, *self._duty_channels):
            rule = duty_metrics.RULES.get(name)
            frm = recent if rule is not None and rule.recent_only else since
            if rule is not None:  # the weekly noise review looks two weeks back
                frm = min(frm, now - timedelta(days=2 * duty_metrics.NOISE_DAYS + 1))
            try:
                channels[name] = await asyncio.to_thread(mm.posts_since, name, frm)
                loaded_since[name] = frm
            except Exception as exc:
                logger.warning("sprint metrics: channel {} unavailable: {}", name, exc)
                if ": 404" not in str(exc):  # a channel not created yet is not "no access"
                    unavailable.append(name)
        krus: int | None = None
        if any(str(s.get("state")).lower() == "active" for s in todo):
            # Open alerts are pinned until resolved: one cheap call instead of paging
            # a channel that gets thousands of posts a day.
            try:
                krus = await asyncio.to_thread(mm.pinned_count, KRUS_CHANNEL)
            except Exception as exc:
                logger.warning("sprint metrics: {} unavailable: {}", KRUS_CHANNEL, exc)
        try:
            team_ids = await asyncio.to_thread(mm.user_ids, self._team)
            ids = sorted({
                str(x.get("user_id")) for posts in channels.values() for p in posts.values()
                for x in [p, *(((p.get("metadata") or {}).get("reactions")) or [])] if x.get("user_id")
            })
            users = await asyncio.to_thread(mm.users, ids) if ids else {}
        except Exception:
            logger.exception("sprint metrics: mattermost users failed")
            return
        duty_tasks: list[dict[str, Any]] = []
        task_closed: dict[str, bool] = {}
        keys = sorted({
            k for name, posts in channels.items() if name in self._duty_channels
            for root in posts.values()
            if not root.get("root_id") and any(
                rc.get("emoji_name") == duty_metrics.CONSTRUCTION
                for rc in ((root.get("metadata") or {}).get("reactions") or []))
            for x in [root, *(q for q in posts.values() if q.get("root_id") == root.get("id"))]
            for k in duty_metrics._TASK_RE.findall(str(x.get("message") or ""))
        })
        for i in range(0, len(keys), 100):
            try:
                found = await asyncio.to_thread(
                    self._client.raw_search, f"key in ({', '.join(keys[i:i + 100])})", ["resolutiondate"])
                task_closed.update({str(x.get("key")): bool((x.get("fields") or {}).get("resolutiondate"))
                                    for x in found})
            except Exception:
                logger.warning("sprint metrics: task keys of alerts failed")
        schedule = duty_metrics.DutySchedule()
        try:
            raw = await asyncio.to_thread(self._client.raw_search, DUTY_LABEL_JQL,
                                          ["assignee", "reporter", "created", "summary", "resolutiondate"])
            duty_tasks = raw
            for i in raw:
                f = i.get("fields") or {}
                person = (f.get("assignee") or f.get("reporter") or {}).get("name")
                at = _parse_jira_datetime(f.get("created"))
                if person and at:
                    schedule.shifts.append((at, str(person)))
            logins = sorted({p for _a, p in schedule.shifts})
            if logins:
                ids = await asyncio.to_thread(mm.user_ids, logins)
                prof = await asyncio.to_thread(mm.users, list(ids.values()))
                schedule.zones = {u["username"]: u.get("timezone", "") for u in prof.values()}
        except Exception:
            logger.exception("sprint metrics: duty shifts failed, working hours by Moscow")
        duty_now = await self._duty_now(duty_tasks, users)
        self._chat = {
            "duty_now": duty_now,
            "channels": channels,
            "loaded_since": loaded_since,
            "schedule": schedule,
            "task_closed": task_closed,
            "unavailable": unavailable,
            "krus": krus,
            "team_ids": set(team_ids.values()),
            "bot_ids": {uid for uid, u in users.items() if u.get("is_bot")},
            "usernames": {uid: u.get("username", "") for uid, u in users.items()},
        }

    def _chat_metrics(self, start: datetime, end: datetime, now: datetime,
                      active: bool = False) -> dict[str, Any]:
        """``active``: the sprint is still open in Jira, even after its last day (the window from
        Monday midnight to the close): the duty and noisy alerts belong to it, not to a closed one."""
        c = self._chat
        if not c:
            return {}
        mm = self._mm
        assert mm is not None
        out: dict[str, Any] = {}
        common = {"bot_ids": c["bot_ids"], "usernames": c["usernames"],
                  "base_url": mm.base_url, "team_name": mm.team, "schedule": c["schedule"]}
        req = {k: v for k, v in c["channels"].items() if k in REQUEST_CHANNELS}
        if req:
            out["requests"] = duty_metrics.request_stats(
                req, start=start, end=end, now=now, team_ids=c["team_ids"], **common,
            )
        if POKER_CHANNEL in c["channels"]:
            out["poker"] = duty_metrics.poker_stats(
                c["channels"][POKER_CHANNEL], start=start, end=end,
                base_url=mm.base_url, team_name=mm.team, jira_url=self._jira_url,
            )
        # A channel read only for recent sprints (huge) is left out of older ones.
        duty = {k: v for k, v in c["channels"].items()
                if k in self._duty_channels and c["loaded_since"].get(k, end) <= start}
        if duty:
            out["alerts"] = duty_metrics.alert_stats(duty, start=start, end=end, now=now,
                                                     task_closed=c.get("task_closed"), **common)
            out["alerts"]["unavailable"] = [x for x in c["unavailable"] if x in self._duty_channels]
            out["alerts"]["duty_started"] = self._duty_start is not None and end.date() > self._duty_start
            shifts: dict[str, int] = {}
            for at, login in c["schedule"].shifts:
                if start <= at < end:
                    shifts[login] = shifts.get(login, 0) + 1
            out["alerts"]["shifts"] = shifts
            if active and c.get("duty_now") is not None:
                out["duty_now"] = c["duty_now"]
            if active:  # the running sprint: noisy alerts of the last 7 days
                open_tasks = {str(i.get("key")) for i in self._alert_raw
                              if not (i.get("fields") or {}).get("resolutiondate")}
                out["alerts"]["noisy"] = duty_metrics.noisy_alerts(
                    duty, now=now, bot_ids=c["bot_ids"], base_url=mm.base_url, team_name=mm.team,
                    open_alert_tasks=open_tasks)
        return out

    async def _poker_titles(self, out: dict[str, Any]) -> None:
        """Poker rounds know only the issue key: add its title from Jira."""
        rows = (out.get("poker") or {}).get("list") or []
        keys = sorted({r["key"] for r in rows if r.get("key")})
        if not keys:
            return
        try:
            raw = await asyncio.to_thread(self._client.raw_search, f"key in ({', '.join(keys)})", ["summary"])
        except Exception:
            logger.warning("sprint metrics: poker titles failed")
            return
        titles = {i.get("key"): (i.get("fields") or {}).get("summary") or "" for i in raw}
        for r in rows:
            r["title"] = titles.get(r.get("key"), "")

    async def _reviews(self, mrs: list[MergeRequestInfo], now: datetime,
                       start: datetime | None = None) -> dict[str, Any]:
        """Review numbers of the team's MRs. A merged MR does not change any more: its
        discussions and diff size are cached between ticks; the rest is fetched in parallel."""
        own = [m for m in mrs if m.repo.split("/")[0] in self._own_groups]
        limit = asyncio.Semaphore(REVIEW_FETCH_PARALLEL)
        await self._load_mr_cache([(m.project_id, m.iid) for m in own if m.merged_at])
        fresh: list[tuple[tuple[int, int], tuple[list[dict[str, Any]], int | None]]] = []

        async def one(m: MergeRequestInfo) -> ReviewInfo:
            base = ReviewInfo(
                author=m.author, repo=m.repo, iid=m.iid, title=m.title, url=m.url,
                state=m.state, created_at=m.created_at, merged_at=m.merged_at,
                draft=m.draft,
            )
            key = (m.project_id, m.iid)
            cached = self._merged_mr_cache.get(key) if m.merged_at else None
            if cached is not None:
                disc, lines = cached
            else:
                async with limit:
                    try:
                        disc = await asyncio.to_thread(self._gitlab.discussions, m.project_id, m.iid)
                    except Exception:
                        logger.warning("sprint metrics: discussions failed for {}", m.url)
                        disc, lines = None, None
                    else:
                        lines = None
                        if m.merged_at:
                            try:
                                lines = await asyncio.to_thread(self._gitlab.diff_lines, m.project_id, m.iid)
                            except Exception:
                                logger.warning("sprint metrics: diff size failed for {}", m.url)
                if m.merged_at and disc is not None:
                    self._merged_mr_cache[key] = (disc, lines)
                    fresh.append((key, (disc, lines)))
            info = review_from_notes(base, disc or [])
            if m.merged_at:
                info.diff_lines = lines
            return info

        reviews = list(await asyncio.gather(*(one(m) for m in own)))
        await self._save_mr_cache(fresh)
        return review_stats(reviews, now=now, team=self._team, start=start)

    def _intake(self, details: dict[str, Any], now: datetime, start: datetime | None) -> dict[str, Any]:
        fields = ["summary", "reporter", "created"]
        no_sprint = self._client.raw_search(
            "project = DM AND issuetype != Epic AND sprint is EMPTY AND resolution = Unresolved AND created >= -90d",
            fields, changelog=True)
        cave = (self._client.raw_search(f"sprint = {self._cave_sprint_id} AND resolution = Unresolved", fields)
                if self._cave_sprint_id else [])
        return intake(no_sprint, cave, details, self._debt_raw, start=start or now, at=now,
                      jira_url=self._jira_url, cave_sprint_id=self._cave_sprint_id)

    def _external(self) -> list[dict[str, Any]]:
        found = self._client.search_details(EXTERNAL_FILTER_JQL)
        return [
            {"key": d.key, "title": d.summary, "url": f"{self._jira_url}/browse/{d.key}",
             "assignee": d.assignee, "created": d.created.date().isoformat() if d.created else ""}
            for d in found.values()
        ]

    def _next_sprint(self, current_end: datetime | None = None) -> dict[str, Any] | None:
        """Next sprint: the first future one in Jira, else two weeks after the current."""
        nxt = self._future[0] if self._future else {}
        planned: dict[str, dict[str, float]] = {}
        if nxt:
            found = self._client.search_details(f"sprint = {int(nxt['id'])}")
            for d in found.values():
                rec = planned.setdefault(d.assignee or "-", {"count": 0, "sp": 0.0})
                rec["count"] += 1
                rec["sp"] += d.story_points or 0.0
        start = _parse_jira_datetime(nxt.get("startDate"))
        end = _parse_jira_datetime(nxt.get("endDate"))
        assumed = False
        if (start is None or end is None) and current_end is not None:
            start = current_end + timedelta(days=1)
            end = current_end + timedelta(days=14)
            assumed = True
        if not nxt and not assumed:
            return None
        days: list[date] = []
        absent: dict[str, int] = {}
        known = False
        if start and end:
            days = work_days(start.date(), end.date())
            if self._planeta is not None:
                try:
                    abs_ = self._planeta.absences(start.date(), end.date())
                    absent = {k: len([d for d in v if d in days]) for k, v in abs_.items()}
                    known = True
                except Exception:
                    logger.warning("sprint metrics: planeta unavailable for next sprint")
        return {
            "sprint_id": int(nxt["id"]) if nxt else None, "name": str(nxt.get("name") or ""),
            "work_days": len(days) or 10, "absent": absent, "planned": planned, "assumed_dates": assumed,
            "absences_known": known,
        }


def _team_done_sp(developers: list[dict[str, Any]] | None) -> float:
    for d in developers or []:
        if d.get("assignee") == "*":
            return float(d.get("done_sp") or 0.0)
    return 0.0


def zero_sp_plan(outcomes: list[Any], details: dict[str, Any], jira_url: str) -> dict[str, Any]:
    """Analytics and QA (0 SP by agreement) taken at the start: how many closed, in tasks."""
    planned = [o for o in outcomes if o.planned and details.get(o.key) is not None
               and is_zero_sp_work(details[o.key].labels) and "dm-duty" not in details[o.key].labels]
    done = [o for o in planned if o.outcome == "done"]

    def by(label: str) -> dict[str, int]:
        mine = [o for o in planned if label in details[o.key].labels]
        return {"planned": len(mine), "done": len([o for o in mine if o.outcome == "done"])}

    return {
        "planned": len(planned),
        "done": len(done),
        "analytics": by("analytics"),
        "qa": by("dm-qa"),
        "open_list": [{"key": o.key, "title": o.summary, "url": f"{jira_url}/browse/{o.key}",
                       "assignee": o.assignee, "status": o.status}
                      for o in planned if o.outcome != "done"],
    }

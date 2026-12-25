"""Per-developer sprint metrics (plan vs fact) from Jira sprint reports.

Pure computation, no I/O. Input is what Jira's sprint report
(``/rest/greenhopper/1.0/rapid/charts/sprintreport``) returns plus a
little per-issue detail (labels and the list of sprints the issue has
been in). Output is one flat row per assignee — the shape Grafana's
Infinity datasource renders without any transformations.

Definitions (agreed with the team lead, Dec 2026):

* **planned** — the issue was in the sprint when it started (Jira's
  ``issueKeysAddedDuringSprint`` does not list it). SP = estimate at
  sprint start (``estimateStatistic``), same as Jira's velocity chart.
* **added** — the issue entered the sprint after it started. SP =
  estimate at the moment it was added.
* **new / carried** — a planned issue is *carried* if it had been in
  an earlier team sprint (one matching the sprint name pattern) before
  this one; otherwise it is *new*.
* **done** — Jira's ``completedIssues`` for this sprint.
* **not done** — still open when the sprint ended (or right now, for
  the active sprint).
* **removed** — taken out of the sprint while it was running
  (``puntedIssues``).
* **sprint goal** — issue has the ``sprint-goal`` label.
* **duty** — the duty shift task (label ``dm-duty``) is not sprint work and
  is left out of every plan/fact number; its hours are counted separately.

The assignee is the issue's *current* assignee (that is what the sprint
report carries) — a task handed over mid-sprint counts for the last
person.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

UNASSIGNED_LOGIN = "-"
UNASSIGNED_NAME = "Без исполнителя"
TEAM_LOGIN = "*"
TEAM_NAME = "Вся команда"

KIND_LABELS = {"dmp-bus": "bus", "dmp-tech": "tech", "dmp-sup": "sup"}
# Duty shift task (one per shift, hours for small things without their own
# task). Not sprint work: kept out of plan/fact, its hours go to logged_duty_h.
DUTY_LABEL = "dm-duty"
# Container tasks opened every sprint (team review, support of one person): hours go there,
# but they are not sprint work - no intake, DoR, carry, WIP or lead-time rules.
CONTAINER_LABEL = "dm-container"
# A reminder task done every month and never filed again (Andrey, 25.12): not sprint work.
NO_STATS_LABEL = "no-stats"
NOT_SPRINT_WORK = (DUTY_LABEL, CONTAINER_LABEL, NO_STATS_LABEL)


def not_sprint_work(labels) -> bool:
    return any(lb in labels for lb in NOT_SPRINT_WORK)


@dataclass(frozen=True)
class SprintRef:
    id: int
    name: str
    state: str
    start: datetime | None


@dataclass(frozen=True)
class MergeRequestInfo:
    author: str
    repo: str  # full path, e.g. sd-data-mining/rainbow
    iid: int
    title: str
    source_branch: str
    description: str
    created_at: str  # ISO
    state: str
    url: str
    merged_at: str = ""  # ISO, empty if not merged
    project_id: int = 0
    draft: bool = False  # Draft/WIP right now: not ready, nobody owes it a review
    updated_at: str = ""  # ISO, last activity
    closed_at: str = ""  # ISO, closed without merge


@dataclass(frozen=True)
class Worklog:
    day: str  # YYYY-MM-DD, local date the work was done
    hours: float
    author: str = ""  # who typed it in; NOT who did the work (logged on the daily)


@dataclass(frozen=True)
class IssueDetail:
    key: str
    labels: tuple[str, ...] = ()
    # Ids of every sprint the issue has been in (Jira "Sprint" field).
    sprint_ids: tuple[int, ...] = ()
    summary: str = ""
    status: str = ""
    project: str = ""
    assignee: str = ""
    assignee_name: str = ""
    priority: str = ""
    issuetype: str = ""
    components: tuple[str, ...] = ()
    epic: str = ""
    story_points: float | None = None
    resolved: datetime | None = None
    # First move into "In Progress" (changelog) — start of the cycle.
    in_progress_at: datetime | None = None
    # Times the issue went back from review/testing to In Progress.
    returns: int = 0
    worklogs: tuple[Worklog, ...] = ()
    # Names of the sprints the issue is in (same order as sprint_ids).
    sprint_names: tuple[str, ...] = ()
    # Who put the issue into which sprint and when: (sprint_id, login, ISO time).
    sprint_added: tuple[tuple[int, str, str], ...] = ()
    created: datetime | None = None
    creator: str = ""  # who created the issue (created straight into a sprint = added by them)
    # Who put the dm-tl-approved label (approval of a mid-sprint addition) and when.
    approved_by: str = ""
    approved_at: str = ""
    # Last status change or worklog — "is it moving?" (sprint moves and label edits do not count).
    last_activity: datetime | None = None
    # Description links a Mattermost thread (the urgency rule asks for one).
    has_thread_link: bool = False
    # Every status change: (ISO time, from, to), oldest first.
    status_changes: tuple[tuple[str, str, str], ...] = ()
    # When the Story Points were last set (creation if never changed).
    sp_set_at: datetime | None = None
    # DoR: the «Заказчик» field, a Due Date, sections of the description (dod / broken / source_data).
    customer: str = ""
    has_due: bool = False
    resolution: str = ""  # Jira resolution name (Done, Duplicate, Won't Do, ...)
    dor_text: tuple[str, ...] = ()


@dataclass
class IssueOutcome:
    """Classification of one issue inside one sprint (drill-down)."""

    key: str
    summary: str
    status: str
    assignee: str
    assignee_name: str
    sp_initial: float | None
    sp_current: float | None
    planned: bool
    carried: bool
    outcome: str  # done | not_done | removed | done_elsewhere
    sprint_goal: bool
    kind: str  # bus | tech | sup | other
    sprints_count: int
    tool: str = ""  # component-instrument (Krusenstern, Rainbow, ... , Боты)
    priority: str = ""
    # Team sprints in a row the issue has been in, ending with this one (the two-carry rule).
    carry_streak: int = 1
    started: bool = False  # ever left To Do (In Progress, review, test, waiting)


@dataclass
class DevMetrics:
    sprint_id: int
    sprint_name: str
    sprint_state: str
    assignee: str
    assignee_name: str

    planned_count: int = 0
    planned_sp: float = 0.0
    planned_new_count: int = 0
    planned_new_sp: float = 0.0
    planned_carried_count: int = 0
    planned_carried_sp: float = 0.0
    added_count: int = 0
    added_sp: float = 0.0

    done_count: int = 0
    done_sp: float = 0.0
    done_planned_count: int = 0
    done_planned_sp: float = 0.0
    done_added_count: int = 0
    done_added_sp: float = 0.0

    not_done_count: int = 0
    not_done_sp: float = 0.0
    removed_count: int = 0
    removed_sp: float = 0.0

    goal_count: int = 0
    goal_done_count: int = 0
    worked_on_goal: bool = False
    goal_all_done: bool | None = None

    plan_done_pct: float | None = None

    bus_sp: float = 0.0
    tech_sp: float = 0.0
    sup_sp: float = 0.0
    other_sp: float = 0.0

    done_without_estimate: int = 0
    estimate_change_sp: float = 0.0
    chronic_count: int = 0  # issues that have been in 3+ team sprints

    # --- filled by sprint_metrics_extra.enrich -----------------------
    bus_pct: float | None = None
    tech_pct: float | None = None
    sup_pct: float | None = None

    # Availability: working days in the sprint window minus vacation/sick.
    work_days: int = 0
    absent_days: int = 0
    avail_hours: float | None = None
    absences_known: bool = False

    # Time logged on the daily, attributed to the issue's assignee.
    logged_hours: float = 0.0
    logged_plan_h: float = 0.0
    logged_added_h: float = 0.0
    logged_out_h: float = 0.0  # DM/BOTS issue that is not in this sprint
    logged_other_h: float = 0.0  # another team's project
    logged_duty_h: float = 0.0  # duty shift task (label dm-duty)
    logged_days: int = 0  # working days with any time logged (the daily habit)
    visible_pct: float | None = None  # logged (duty included) / available, covered days only
    logged_covered_h: float = 0.0  # logged on covered days (the visibility numerator)
    covered_avail_h: float = 0.0  # available hours on covered days (actual absences)
    covered_days: int = 0  # working days already logged on a daily (= work_days once closed)
    sprint_avail_hours: float | None = None  # available minus duty: left for sprint work
    unplanned_pct: float | None = None  # (added + out + other) / logged

    # Done issues: hours actually logged vs SP x 6.
    done_logged_h: float = 0.0
    done_estimate_h: float = 0.0
    overrun_pct: float | None = None
    overrun_count: int = 0  # done issues that took > 150% of the estimate

    # Merge requests opened during the sprint.
    mr_count: int = 0
    mr_plan: int = 0
    mr_added: int = 0
    mr_not_in_sprint: int = 0
    mr_no_task: int = 0
    mr_foreign_repo: int = 0

    cycle_days_median: float | None = None  # In Progress -> resolved, done issues
    returns_count: int = 0  # review/testing -> In Progress
    added_unjustified: int = 0  # added mid-sprint without Blocker/Critical
    dor_violations: int = 0
    planned_unestimated: int = 0  # planned dev tasks without SP: invisible in the SP plan

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SprintMetrics:
    sprint: SprintRef
    developers: list[DevMetrics] = field(default_factory=list)
    issues: list[IssueOutcome] = field(default_factory=list)


def _sp(stat: Any) -> float | None:
    """Pull the numeric value out of a sprint-report estimate statistic."""
    if not isinstance(stat, dict):
        return None
    value = (stat.get("statFieldValue") or {}).get("value")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# Components that are instruments; bots components and the BOTS project
# fold into one "Боты" group. Anything else (rnd-buh.*, DM-Common) is "".
TOOLS = ("Krusenstern", "Rainbow", "Alertilka", "Greeder", "Analyst", "Translater", "PTS")
BOT_COMPONENTS = ("Charles", "Kerbus", "Pandora", "Santa", "StatSearch", "Tony", "Vitto")
BOTS_TOOL = "Боты"


def tool_of(detail: IssueDetail) -> str:
    if detail.project == "BOTS":
        return BOTS_TOOL
    for comp in detail.components:
        if comp in TOOLS:
            return comp
        if comp == "Translator":
            return "Translater"
        if comp in BOT_COMPONENTS:
            return BOTS_TOOL
    return ""


def _kind(labels: tuple[str, ...]) -> str:
    for label in labels:
        if label in KIND_LABELS:
            return KIND_LABELS[label]
    return "other"


def compute_sprint_metrics(
    sprint: SprintRef,
    report: dict[str, Any],
    details: dict[str, IssueDetail],
    team_sprints: dict[int, SprintRef],
    *,
    goal_label: str = "sprint-goal",
) -> SprintMetrics:
    """Turn one sprint report into per-developer rows plus a team row.

    ``report`` is the ``contents`` object of the sprint report.
    ``team_sprints`` maps id -> SprintRef for every sprint that matches
    the team naming pattern; it decides what "carried" means.
    """
    added_keys = set((report.get("issueKeysAddedDuringSprint") or {}).keys())
    buckets = (
        ("completedIssues", "done"),
        ("issuesNotCompletedInCurrentSprint", "not_done"),
        ("puntedIssues", "removed"),
        ("issuesCompletedInAnotherSprint", "done_elsewhere"),
    )

    issues: list[IssueOutcome] = []
    seen: set[str] = set()
    # Team sprints up to and including this one, oldest first.
    order = [sid for sid, ref in sorted(team_sprints.items(), key=lambda kv: (kv[1].start is None, kv[1].start, kv[0]))
             if sid == sprint.id or _before(ref, sprint)]
    if sprint.id not in order:
        order.append(sprint.id)
    for bucket, outcome in buckets:
        for entry in report.get(bucket) or []:
            key = entry.get("key")
            if not key or key in seen:
                continue
            seen.add(key)
            detail = details.get(key, IssueDetail(key=key))
            if not_sprint_work(detail.labels):
                continue
            earlier_team_sprints = [
                sid for sid in detail.sprint_ids
                if sid != sprint.id and sid in team_sprints
                and _before(team_sprints[sid], sprint)
            ]
            team_sprint_ids = {sid for sid in detail.sprint_ids if sid in team_sprints}
            team_sprint_ids.add(sprint.id)
            streak = 0
            for sid in reversed(order):
                if sid not in team_sprint_ids:
                    break
                streak += 1
            issues.append(IssueOutcome(
                key=key,
                summary=entry.get("summary") or detail.summary,
                status=detail.status,
                assignee=entry.get("assignee") or UNASSIGNED_LOGIN,
                assignee_name=entry.get("assigneeName") or UNASSIGNED_NAME,
                sp_initial=_sp(entry.get("estimateStatistic")),
                sp_current=_sp(entry.get("currentEstimateStatistic")),
                planned=key not in added_keys,
                carried=bool(earlier_team_sprints),
                outcome=outcome,
                sprint_goal=goal_label in detail.labels,
                kind=_kind(detail.labels),
                sprints_count=len(team_sprint_ids),
                tool=tool_of(detail),
                priority=detail.priority,
                carry_streak=max(streak, 1),
                started=_started(detail),
            ))

    by_dev: dict[str, DevMetrics] = {}
    team = DevMetrics(sprint.id, sprint.name, sprint.state, TEAM_LOGIN, TEAM_NAME)
    for issue in issues:
        dev = by_dev.get(issue.assignee)
        if dev is None:
            dev = DevMetrics(
                sprint.id, sprint.name, sprint.state,
                issue.assignee, issue.assignee_name,
            )
            by_dev[issue.assignee] = dev
        _accumulate(dev, issue)
        _accumulate(team, issue)

    developers = sorted(
        by_dev.values(),
        key=lambda d: (d.assignee == UNASSIGNED_LOGIN, d.assignee_name),
    )
    developers.append(team)
    for dev in developers:
        _finalize(dev)
    return SprintMetrics(sprint=sprint, developers=developers, issues=issues)


_NOT_STARTED = {"to do", "open", "backlog", "selected for development", "new", "reopened"}


def _started(d: IssueDetail) -> bool:
    """Has the issue ever left To Do: the two-carry rule is about work nobody started."""
    if d.in_progress_at is not None or (d.status and d.status.strip().lower() not in _NOT_STARTED):
        return True
    return any((to or "").strip().lower() not in _NOT_STARTED for _ts, _from, to in d.status_changes)


def _before(a: SprintRef, b: SprintRef) -> bool:
    if a.start and b.start:
        return a.start < b.start
    return a.id < b.id


def _accumulate(dev: DevMetrics, issue: IssueOutcome) -> None:
    # Closed before the sprint started (Jira: completed in another sprint): not a promise
    # of this sprint, so neither planned nor done nor punted here.
    if issue.outcome == "done_elsewhere":
        return
    sp = issue.sp_initial or 0.0
    # Mid-sprint additions are often estimated only later: their SP is the estimate at
    # the close. The plan keeps the estimate at the start.
    if not issue.planned:
        sp = issue.sp_current if issue.sp_current is not None else sp
    if issue.planned:
        dev.planned_count += 1
        dev.planned_sp += sp
        if issue.carried:
            dev.planned_carried_count += 1
            dev.planned_carried_sp += sp
        else:
            dev.planned_new_count += 1
            dev.planned_new_sp += sp
    else:
        dev.added_count += 1
        dev.added_sp += sp

    if issue.outcome == "done":
        dev.done_count += 1
        dev.done_sp += sp
        if issue.planned:
            dev.done_planned_count += 1
            dev.done_planned_sp += sp
        else:
            dev.done_added_count += 1
            dev.done_added_sp += sp
        if not issue.sp_initial:
            dev.done_without_estimate += 1
    elif issue.outcome == "not_done":
        dev.not_done_count += 1
        dev.not_done_sp += sp
    elif issue.outcome == "removed":
        dev.removed_count += 1
        dev.removed_sp += sp

    if issue.outcome != "removed":
        setattr(dev, f"{issue.kind}_sp", getattr(dev, f"{issue.kind}_sp") + sp)

    if issue.sprint_goal and issue.outcome != "removed":
        dev.goal_count += 1
        if issue.outcome == "done":
            dev.goal_done_count += 1

    if issue.sp_initial is not None and issue.sp_current is not None:
        dev.estimate_change_sp += issue.sp_current - issue.sp_initial

    if issue.sprints_count >= 3:
        dev.chronic_count += 1


def _finalize(dev: DevMetrics) -> None:
    dev.worked_on_goal = dev.goal_count > 0
    dev.goal_all_done = (dev.goal_done_count == dev.goal_count) if dev.goal_count else None
    if dev.planned_sp > 0:
        dev.plan_done_pct = round(100.0 * dev.done_planned_sp / dev.planned_sp, 1)
    for name, value in list(vars(dev).items()):
        if isinstance(value, float) and not name.endswith("_pct") and name != "cycle_days_median":
            setattr(dev, name, round(value, 2))

"""Second pass over a sprint: time, code, availability, process.

``compute_sprint_metrics`` answers "what was planned and what got done".
This module adds "where did the time go":

* **Time** — hours logged on the daily (the lead types them in for
  everyone, so a worklog's author is NOT the person who worked; we
  attribute hours to the issue's assignee). Split into plan / added mid-
  sprint / DM-BOTS issue outside the sprint / another team's project.
* **Duty** — hours on the shift task (label ``dm-duty``) are their own
  bucket: visible work, but neither plan nor "unplanned".
* **Visibility** — logged hours vs available hours (working days minus
  vacation and sick leave, 6 ideal hours a day). The gap is work nobody
  can see: favours done in private messages, untracked requests.
* **Estimate overrun** — on done issues, logged hours vs SP x 6. The
  team estimates together, so this shows who regularly goes over the
  shared estimate, not who estimates badly.
* **Code** — merge requests opened in the sprint, classified by the
  Jira key they mention: planned task, added task, task outside the
  sprint, no task at all, another team's repository.
* **Process** — cycle time, returns from review/testing, tasks added
  without Blocker/Critical, tasks in the sprint that break DoR, actual
  50/30/20 balance.

Every finding that needs a conversation also becomes an
:class:`UnplannedItem` — the list the lead goes through with people.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from virtual_dev.application.services.sprint_metrics import (
    DUTY_LABEL,
    not_sprint_work,
    TEAM_LOGIN,
    UNASSIGNED_LOGIN,
    DevMetrics,
    IssueDetail,
    IssueOutcome,
    MergeRequestInfo,
    SprintMetrics,
)
from virtual_dev.application.services.work_calendar import is_working_day

_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b", re.IGNORECASE)  # branches are lower case: dm-1234
_OWN_PROJECTS = ("DM", "BOTS")
_URGENT = ("Blocker", "Critical")
_KIND_LABELS = ("dmp-bus", "dmp-tech", "dmp-sup")
MAX_SP = 6.0


@dataclass
class UnplannedItem:
    assignee: str
    assignee_name: str
    kind: str
    key: str
    title: str
    hours: float | None
    url: str
    detail: str = ""


DAILY_WEEKDAYS = (0, 1, 2, 4)  # Mon, Tue, Wed, Fri — no daily on Thursday
DAILY_DONE_HOUR_MSK = 13  # after this the day's daily is surely over


def covered_until(now_msk: datetime) -> date:
    """Last working day whose hours are already logged.

    On a daily the team logs the previous working day(s): Monday logs
    Friday, Friday logs Wednesday and Thursday. Before the daily is over
    only the previous daily counts.
    """
    def daily(d: date) -> bool:
        return d.weekday() in DAILY_WEEKDAYS and is_working_day(d)

    today = now_msk.date()
    last = today if (daily(today) and now_msk.hour >= DAILY_DONE_HOUR_MSK) else None
    probe = today
    while last is None:
        probe -= timedelta(days=1)
        if daily(probe):
            last = probe
    prev = last - timedelta(days=1)
    while not is_working_day(prev):
        prev -= timedelta(days=1)
    return prev


def worked_day(logged_on: str) -> str:
    """The day the work was done, for a worklog dated ``logged_on``.

    The team logs time on the daily, dated the day of the daily, for the
    previous working day(s): Monday's entries are Friday's work, Friday's
    are Wednesday and Thursday. So a worklog belongs to the working day
    before its date.
    """
    try:
        d = date.fromisoformat(logged_on[:10])
    except ValueError:
        return logged_on
    d -= timedelta(days=1)
    while not is_working_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


def work_days(start: date, end: date) -> list[date]:
    """Working days in [start, end] by the Russian production calendar."""
    return [
        start + timedelta(days=i)
        for i in range((end - start).days + 1)
        if is_working_day(start + timedelta(days=i))
    ]


def enrich(
    metrics: SprintMetrics,
    *,
    window: tuple[date, date],
    details: dict[str, IssueDetail],
    period_issues: dict[str, IssueDetail],
    merge_requests: list[MergeRequestInfo],
    absences: dict[str, set[date]] | None,
    team: list[str],
    own_groups: tuple[str, ...],
    jira_url: str,
    hours_per_day: float = 6.0,  # hours a developer is expected to log per day (agreed Dec 2026)
    hours_per_day_by_login: dict[str, float] | None = None,  # personal norms (e.g. tech lead: 4)
    hours_per_sp: float = 6.0,
    full_end: date | None = None,
    covered_end: date | None = None,
    dor_full_since: date | None = None,
    mr_stale_days: int = 30,
) -> list[UnplannedItem]:
    """``window`` is what already happened (worklogs, MRs); ``full_end`` is the
    sprint's last day (capacity); ``covered_end`` is the last day whose hours
    have been logged on a daily (visibility). Both default to the window end."""
    start, end = window
    full_end = full_end or end
    covered_end = min(covered_end or end, end)
    by_dev: dict[str, DevMetrics] = {d.assignee: d for d in metrics.developers}
    team_row = by_dev[TEAM_LOGIN]
    names = {d.assignee: d.assignee_name for d in metrics.developers}
    for detail in {**period_issues, **details}.values():
        if detail.assignee and detail.assignee_name:
            names.setdefault(detail.assignee, detail.assignee_name)
    outcome = {i.key: i for i in metrics.issues}
    items: list[UnplannedItem] = []
    browse = jira_url.rstrip("/") + "/browse/"

    def row(login: str) -> DevMetrics:
        login = login or UNASSIGNED_LOGIN
        if login not in by_dev:
            dev = DevMetrics(
                metrics.sprint.id, metrics.sprint.name, metrics.sprint.state,
                login, names.get(login, login),
            )
            by_dev[login] = dev
            metrics.developers.insert(len(metrics.developers) - 1, dev)
        return by_dev[login]

    def both(login: str) -> tuple[DevMetrics, DevMetrics]:
        return row(login), team_row

    # -- availability ---------------------------------------------------
    days = work_days(start, full_end)
    covered = [d for d in days if d <= covered_end]
    covered_avail: dict[str, float] = {}
    for login in team:
        dev = row(login)
        mine = (absences or {}).get(login, set())
        absent = {d for d in mine if d in days}
        dev.work_days = len(days)
        dev.covered_days = len(covered)
        dev.absent_days = len(absent)
        dev.absences_known = absences is not None
        norm = (hours_per_day_by_login or {}).get(login, hours_per_day)
        dev.avail_hours = (len(days) - len(absent)) * norm
        covered_avail[login] = (len(covered) - len({d for d in mine if d in covered})) * norm
        team_row.work_days = len(days)
        team_row.covered_days = len(covered)
        team_row.absent_days += len(absent)
        team_row.avail_hours = (team_row.avail_hours or 0.0) + dev.avail_hours
        team_row.absences_known = absences is not None
    covered_avail[TEAM_LOGIN] = sum(covered_avail.values())
    covered_logged: dict[str, float] = {}

    # -- time -------------------------------------------------------------
    all_issues = {**period_issues, **details}
    out_of_sprint_h: dict[tuple[str, str], float] = {}
    for key, detail in all_issues.items():
        hours = sum(
            w.hours for w in detail.worklogs
            if start.isoformat() <= worked_day(w.day) <= end.isoformat()
        )
        if hours <= 0:
            continue
        issue = outcome.get(key)
        login = (issue.assignee if issue else detail.assignee) or UNASSIGNED_LOGIN
        if DUTY_LABEL in detail.labels:
            field = "logged_duty_h"
        elif issue is not None:
            field = "logged_plan_h" if issue.planned else "logged_added_h"
        elif detail.project in _OWN_PROJECTS:
            field = "logged_out_h"
        else:
            field = "logged_other_h"
        for dev in both(login):
            setattr(dev, field, getattr(dev, field) + hours)
            dev.logged_hours += hours
        cov_h = sum(
            w.hours for w in detail.worklogs
            if start.isoformat() <= worked_day(w.day) <= covered_end.isoformat()
        )
        covered_logged[login] = covered_logged.get(login, 0.0) + cov_h
        # The team's share counts the same people as its available hours (the denominator):
        # people from the team list with a norm, not anyone who logged time on a DM task.
        if covered_avail.get(login, 0.0) > 0:
            covered_logged[TEAM_LOGIN] = covered_logged.get(TEAM_LOGIN, 0.0) + cov_h
        if field in ("logged_out_h", "logged_other_h"):
            out_of_sprint_h[(login, key)] = out_of_sprint_h.get((login, key), 0.0) + hours
            items.append(UnplannedItem(
                assignee=login, assignee_name=names.get(login, login),
                kind="worklog_out_of_sprint" if field == "logged_out_h" else "worklog_other_project",
                key=key, title=detail.summary, hours=round(hours, 2), url=browse + key,
                detail=detail.status,
            ))

    # -- daily habit: working days with any time logged ------------------
    day_set = {d.isoformat() for d in covered}
    logged_on: dict[str, set[str]] = {}
    for key, detail in all_issues.items():
        issue = outcome.get(key)
        login = (issue.assignee if issue else detail.assignee) or UNASSIGNED_LOGIN
        for w in detail.worklogs:
            if w.hours > 0 and worked_day(w.day) in day_set:
                logged_on.setdefault(login, set()).add(worked_day(w.day))
    per_person = []
    for login in team:
        dev = row(login)
        dev.logged_days = len(logged_on.get(login, set()))
        per_person.append(dev.logged_days)
    if per_person:
        team_row.logged_days = round(sum(per_person) / len(per_person))

    # -- estimate overrun, cycle time, returns, process -------------------
    cycles: dict[str, list[float]] = {}
    for issue in metrics.issues:
        detail = details.get(issue.key)
        if detail is None:
            continue
        login = issue.assignee
        if issue.outcome == "done":
            sp = issue.sp_current or issue.sp_initial or 0.0
            if sp > 0:
                logged = sum(w.hours for w in detail.worklogs)
                estimate = sp * hours_per_sp
                for dev in both(login):
                    dev.done_logged_h += logged
                    dev.done_estimate_h += estimate
                    if logged > 1.5 * estimate:
                        dev.overrun_count += 1
            if detail.in_progress_at and detail.resolved and detail.resolved >= detail.in_progress_at:
                days_ = (detail.resolved - detail.in_progress_at).total_seconds() / 86400
                cycles.setdefault(login, []).append(days_)
                cycles.setdefault(TEAM_LOGIN, []).append(days_)
        for dev in both(login):
            dev.returns_count += detail.returns

        # Added without urgency is a violation even if it was taken out later.
        if not issue.planned and detail.priority not in _URGENT:
            for dev in both(login):
                dev.added_unjustified += 1
            items.append(UnplannedItem(
                assignee=login, assignee_name=issue.assignee_name,
                kind="added_unjustified", key=issue.key, title=issue.summary,
                hours=None, url=browse + issue.key,
                detail=f"приоритет {detail.priority or '-'}, {issue.kind}",
            ))

        reasons = _dor_problems(detail, issue, full=dor_full_since is not None and start >= dor_full_since)
        if issue.planned and "нет оценки" in reasons:
            for dev in both(login):
                dev.planned_unestimated += 1
        if reasons and issue.outcome != "removed":
            for dev in both(login):
                dev.dor_violations += 1
            items.append(UnplannedItem(
                assignee=login, assignee_name=issue.assignee_name,
                kind="dor", key=issue.key, title=issue.summary, hours=None,
                url=browse + issue.key, detail=", ".join(reasons),
            ))
    for login, values in cycles.items():
        if login in by_dev and values:
            by_dev[login].cycle_days_median = round(statistics.median(values), 1)

    # -- code -----------------------------------------------------------
    for mr in merge_requests:
        # One rule with the review metrics: a merged MR belongs to the sprint it was merged
        # in, an open one to the running sprint (only the running sprint gets open MRs).
        if mr.merged_at:
            if not (start.isoformat() <= mr.merged_at[:10] <= end.isoformat()):
                continue
        elif mr.state != "opened":
            continue
        # The rule is "one task - one MR": the key belongs in the title or the
        # branch; a ticket merely mentioned in the description does not count.
        keys = sorted({k.upper() for k in _KEY_RE.findall(f"{mr.title} {mr.source_branch}")})
        own = [k for k in keys if k.split("-")[0] in _OWN_PROJECTS]
        in_sprint = [outcome[k] for k in own if k in outcome]
        if any(i.planned for i in in_sprint):
            field, kind = "mr_plan", None
        elif in_sprint:
            field, kind = "mr_added", None
        elif own:
            field, kind = "mr_not_in_sprint", "mr_not_in_sprint"
        else:
            # One place per MR: an open Draft is not finished work yet, and an open MR older
            # than mr_stale_days is in the duty's «Брошенные MR» (marked «без задачи»).
            if not mr.merged_at and (mr.draft
                                     or _age_days(mr.created_at, end) > mr_stale_days):
                continue
            field, kind = "mr_no_task", "mr_no_task"
        foreign_repo = mr.repo.split("/")[0] not in own_groups
        for dev in both(mr.author):
            dev.mr_count += 1
            setattr(dev, field, getattr(dev, field) + 1)
            if foreign_repo:
                dev.mr_foreign_repo += 1
        if kind or foreign_repo:
            items.append(UnplannedItem(
                assignee=mr.author, assignee_name=names.get(mr.author, mr.author),
                kind=kind or "mr_foreign_repo", key=", ".join(keys) or f"!{mr.iid}",
                title=mr.title, hours=None, url=mr.url,
                detail=mr.repo + (" (чужой репозиторий)" if foreign_repo and kind else ""),
            ))

    # -- ratios ---------------------------------------------------------
    for dev in metrics.developers:
        total_kind = dev.bus_sp + dev.tech_sp + dev.sup_sp + dev.other_sp
        if total_kind > 0:
            dev.bus_pct = round(100 * dev.bus_sp / total_kind, 1)
            dev.tech_pct = round(100 * dev.tech_sp / total_kind, 1)
            dev.sup_pct = round(100 * dev.sup_sp / total_kind, 1)
        dev.logged_covered_h = round(covered_logged.get(dev.assignee, 0.0), 2)
        dev.covered_avail_h = round(covered_avail.get(dev.assignee, 0.0), 2)
        cov = covered_avail.get(dev.assignee)
        if cov:
            dev.visible_pct = round(100 * covered_logged.get(dev.assignee, 0.0) / cov, 1)
        if dev.avail_hours:
            dev.sprint_avail_hours = round(max(dev.avail_hours - dev.logged_duty_h, 0.0), 2)
        sprint_work_h = dev.logged_hours - dev.logged_duty_h
        if sprint_work_h > 0:
            unplanned = dev.logged_added_h + dev.logged_out_h + dev.logged_other_h
            dev.unplanned_pct = round(100 * unplanned / sprint_work_h, 1)
        if dev.done_estimate_h > 0:
            dev.overrun_pct = round(100 * dev.done_logged_h / dev.done_estimate_h, 1)
        for name in ("logged_hours", "logged_plan_h", "logged_added_h", "logged_out_h",
                     "logged_other_h", "logged_duty_h", "done_logged_h", "done_estimate_h", "avail_hours"):
            value = getattr(dev, name)
            if isinstance(value, float):
                setattr(dev, name, round(value, 2))

    items.sort(key=lambda i: (i.assignee_name, i.kind, i.key))
    return items


# Work estimated as 0 SP by agreement: analytics, QA, the duty shift.
ZERO_SP_LABELS = ("analytics", "dm-qa", "dm-duty")


def _age_days(created_at: str | None, on: date) -> int:
    try:
        return (on - date.fromisoformat(str(created_at)[:10])).days
    except ValueError:
        return 0


def is_zero_sp_work(labels: tuple[str, ...] | list[str]) -> bool:
    return any(lb in labels for lb in ZERO_SP_LABELS)


def _dor_problems(detail: IssueDetail, issue: IssueOutcome, *, full: bool = False) -> list[str]:
    """DoR of a sprint issue. ``full``: the whole DoR of Jira Structure 925 (column DoR),
    from the sprint set by ``sprint_metrics_dor_full_since``; before - the short one."""
    if not_sprint_work(detail.labels):
        return []  # the duty shift task or a container: no epic, component or estimate by design
    problems: list[str] = []
    sp = issue.sp_initial if issue.sp_initial is not None else detail.story_points
    if not sp and detail.issuetype != "Epic" and not is_zero_sp_work(detail.labels):
        problems.append("нет оценки")
    elif (issue.planned and issue.sp_initial is None and detail.story_points
          and detail.issuetype != "Epic" and not is_zero_sp_work(detail.labels)):
        # Estimated only after the start: its SP are not in the plan, so the plan looks smaller.
        problems.append("нет оценки на старте")
    if sp is not None and sp > MAX_SP:
        problems.append(f"оценка {sp:g} SP больше {MAX_SP:g}")
    kinds = [lb for lb in detail.labels if lb in _KIND_LABELS]
    if len(kinds) != 1:
        problems.append("нет лейбла dmp-*" if not kinds else "несколько лейблов dmp-*")
    if detail.issuetype != "Epic" and not detail.epic and detail.project == "DM":
        problems.append("нет эпика")
    if not detail.components and detail.project == "DM":
        problems.append("нет компонента")
    if not full or detail.issuetype == "Epic":
        return problems
    if detail.project == "DM" and detail.customer in ("", "-"):
        problems.append("нет заказчика")
    if "dod" not in detail.dor_text:
        problems.append("нет DoD")
    if detail.issuetype == "Ошибка" and "broken" not in detail.dor_text:
        problems.append("нет раздела «Что сломалось»")
    if "dm-data" in detail.labels and "source_data" not in detail.dor_text:
        problems.append("нет разделов «Источник» и «Данные»")
    if "dmp-sup" in detail.labels and not detail.has_due and "dm-alert" not in detail.labels:
        problems.append("нет срока (Due Date)")
    return problems

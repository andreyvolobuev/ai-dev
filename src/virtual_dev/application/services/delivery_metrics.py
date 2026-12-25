"""Delivery metrics of a sprint and the backlog behind it (SD process metrics).

Pure computation, no I/O. Definitions follow Confluence «Метрики команд»
(Сервис Данных, процессные метрики) and are agreed with the team lead:

* **bugs** (SD «Количество багов на проде») — DM/BOTS bugs: label
  ``dm-prod-bug`` (leaked to prod, whoever found it) or type «Ошибка» = a bug
  on prod; label ``dm-qa-bug`` = found by our QA on the regression (not on
  prod). How many appeared in the sprint, how many of the prod ones are
  Blocker/Critical, how fast prod bugs are fixed.
* **punted by status** (SD №2 «Вылеты») — issues that were in the sprint at
  its start and did not close in it, by status at the end of the sprint.
* **burndown evenness** (SD №5) — for each working day, SP closed that day
  / SP planned at the start; the metric is the largest day. Norm: ≤ 10%.
* **backlog depth** (SD №6) — estimated, not closed DM/BOTS issues outside
  the running sprint, in SP / average velocity of the last 3 closed sprints.
  Norm: ≥ 1 sprint.
* **tech debt and support backlog** (SD №13) — open ``dmp-tech`` / ``dmp-sup``
  issues on a date and their median age.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from virtual_dev.application.services.sprint_metrics import (
    DUTY_LABEL,
    not_sprint_work,
    UNASSIGNED_LOGIN,
    IssueDetail,
    IssueOutcome,
)
from virtual_dev.application.services.work_calendar import is_working_day

MSK = timezone(timedelta(hours=3))
URGENT_PRIORITIES = ("Blocker", "Critical")
BUG_TYPES = ("Ошибка", "Bug")
SUP_LABEL = "dmp-sup"
BUS_LABEL = "dmp-bus"
TECH_LABEL = "dmp-tech"

PROD_BUG_LABEL = "dm-prod-bug"
# How the team closes a duplicate or "not a bug" (Dec 2026).
# A bug counts as fixed only with one of these; any other resolution (Duplicate, Won't Do,
# Won't Fix, Not A Bug, Cannot Reproduce, ...) means it was not a bug (audit 11).
FIXED_RESOLUTIONS = ("Done", "Fixed", "Resolved")
QA_BUG_LABEL = "dm-qa-bug"
# Bugs of DM/BOTS that touch a window (created or resolved in it) or are open.
BUGS_JQL = (
    'project in (DM, BOTS) AND (issuetype = "Ошибка" OR labels in (dm-prod-bug, dm-qa-bug)) '
    'AND ((created >= "{start}" AND created < "{end}") OR (resolved >= "{start}" AND resolved < "{end}") '
    'OR resolution = Unresolved OR (created < "{end}" AND resolved >= "{end}"))'
)
# Estimated and not closed, outside the running sprint (future sprints count).
BACKLOG_READY_JQL = (
    'project in (DM, BOTS) AND resolution = Unresolved AND "Story Points" > 0 '
    'AND status != "Waiting For Response" AND (sprint is EMPTY OR sprint not in openSprints())'
)
# Tech debt and support, open now or closed in the last ~1.5 years (history).
DEBT_JQL = (
    "project in (DM, BOTS) AND labels in (dmp-tech, dmp-sup, dmp-bus) "
    "AND (resolution = Unresolved OR resolved >= -550d)"
)
EVENNESS_NORM_PCT = 10.0
DEPTH_NORM = 1.0

# Status names -> the groups SD reports punted issues by.
STATUS_GROUP = {
    "open": "To Do", "to do": "To Do", "backlog": "To Do", "reopened": "To Do",
    "selected for development": "To Do", "new": "To Do",
    "in progress": "In Progress", "development": "In Progress",
    "in review": "Review", "review": "Review", "code review": "Review",
    "testing": "Test", "test": "Test", "ready for test": "Test", "in testing": "Test",
    "waiting for response": "Ожидание", "blocked": "Ожидание", "waiting": "Ожидание",
}
STATUS_ORDER = ("To Do", "In Progress", "Review", "Test", "Ожидание")


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(ts, fmt)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _wd_between(a: datetime, b: datetime) -> float:
    """Working days (fractional) between two moments."""
    if b <= a:
        return 0.0
    total = 0.0
    day = datetime(a.year, a.month, a.day, tzinfo=a.tzinfo or UTC)
    while day < b:
        nxt = day + timedelta(days=1)
        if is_working_day(day.date()):
            lo, hi = max(a, day), min(b, nxt)
            if hi > lo:
                total += (hi - lo).total_seconds() / 86400
        day = nxt
    return round(total, 2)


def group_status(name: str) -> str:
    return STATUS_GROUP.get((name or "").strip().lower(), name or "-")


def status_at(d: IssueDetail, at: datetime) -> str:
    """Status the issue had at a moment (from the changelog)."""
    current = d.status
    if not d.status_changes:
        return current
    first_from = d.status_changes[0][1]
    last = first_from or current
    for ts, _from, to in d.status_changes:
        t = _parse(ts)
        if t is None:
            continue
        if t > at:
            break
        last = to
    return last


# ------------------------------------------------------------ bugs
def bug_kind(d: IssueDetail) -> str:
    """"prod", "qa" or "" (not a bug). A QA label wins over the bug type."""
    if QA_BUG_LABEL in d.labels:
        return "qa"
    if PROD_BUG_LABEL in d.labels or d.issuetype in BUG_TYPES:
        return "prod"
    return ""


def _q85(values: list[float]) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    pos = 0.85 * (len(vs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (pos - lo), 1)


def bugs(
    found: dict[str, IssueDetail], *, start: datetime, end: datetime, now: datetime, jira_url: str,
    sprint_id: int | None = None,
) -> dict[str, Any]:
    """Bugs created in [start, end): on prod and from QA; fix time of prod bugs."""
    created: list[dict[str, Any]] = []
    fix_wd: list[float] = []
    prod = qa = urgent = closed = fix_open = 0
    closed_sp = 0.0
    open_now: list[dict[str, Any]] = []
    for d in found.values():
        kind = bug_kind(d)
        if not kind or (d.resolution and d.resolution not in FIXED_RESOLUTIONS):
            continue  # closed as a duplicate or "not a bug": neither a bug nor a fix
        row = {
            "key": d.key, "title": d.summary, "url": f"{jira_url}/browse/{d.key}",
            "where": "прод" if kind == "prod" else "QA",
            "priority": d.priority, "assignee": d.assignee or UNASSIGNED_LOGIN, "status": d.status,
            "created": d.created.astimezone(MSK).strftime("%Y-%m-%d") if d.created else "",
            "sp": d.story_points,
        }
        if d.resolved is not None and d.created is not None:
            row["fix_wd"] = _wd_between(d.created, d.resolved)
        if (kind == "prod" and d.resolved is not None and d.created is not None
                and start <= d.resolved < end):
            # Fix time of prod bugs fixed in the sprint, creation -> fix: final once the
            # sprint closes. Still open ones are in «Открытые баги прода» with their age.
            fix_wd.append(row["fix_wd"])
        if d.created is not None and start <= d.created < end:
            if d.resolved is None and kind == "prod":
                fix_open += 1
            created.append(row)
            if kind == "prod":
                prod += 1
                urgent += d.priority in URGENT_PRIORITIES
            else:
                qa += 1
        if kind != "prod":
            continue
        if d.resolved is not None and start <= d.resolved < end:
            closed += 1
            closed_sp += d.story_points or 0.0
        # Open at the sprint's end (now, while it runs): a bug closed later still counts.
        at = min(now, end)
        if d.created is not None and d.created < at and (d.resolved is None or d.resolved >= at):
            in_sprint = "да" if sprint_id is not None and sprint_id in d.sprint_ids else "нет"
            open_now.append({**row, "age_wd": _wd_between(d.created, at), "in_sprint": in_sprint})
    return {
        "prod": prod,
        "prod_urgent": urgent,
        "qa": qa,
        "closed": closed,
        "closed_sp": round(closed_sp, 1),
        "fix_wd_median": _median(fix_wd),
        "fix_n": len(fix_wd),
        "fix_open": fix_open,
        "open": len(open_now),
        "open_age_p85": _q85([x["age_wd"] for x in open_now]),
        "list": sorted(created, key=lambda x: x["created"], reverse=True),
        "open_list": sorted(open_now, key=lambda x: -x["age_wd"]),
    }


# ------------------------------------------------------------ punted issues
def punted_by_status(
    outcomes: list[IssueOutcome], details: dict[str, IssueDetail], *, at: datetime, jira_url: str,
) -> dict[str, Any]:
    """Planned at the start, not closed in the sprint: status at the end."""
    groups: dict[str, dict[str, float]] = {}
    items: list[dict[str, Any]] = []
    for o in outcomes:
        if not o.planned or o.outcome not in ("not_done", "removed"):
            continue
        d = details.get(o.key)
        status = status_at(d, at) if d is not None else o.status
        g = group_status(status)
        rec = groups.setdefault(g, {"count": 0, "sp": 0.0})
        rec["count"] += 1
        rec["sp"] += o.sp_initial or 0.0
        items.append({
            "key": o.key, "title": o.summary, "url": f"{jira_url}/browse/{o.key}",
            "assignee": o.assignee, "status": g, "sp": o.sp_initial, "sprints": o.sprints_count,
            "how": "убрали из спринта" if o.outcome == "removed" else "не закрыли",
        })
    order = {s: i for i, s in enumerate(STATUS_ORDER)}
    rows: list[dict[str, Any]] = [
        {"status": g, "count": int(v["count"]), "sp": round(v["sp"], 1)}
        for g, v in sorted(groups.items(), key=lambda kv: order.get(kv[0], 99))
    ]
    return {
        "count": int(sum(v["count"] for v in groups.values())),
        "sp": round(sum(v["sp"] for v in groups.values()), 1),
        "by_status": rows,
        "list": sorted(items, key=lambda x: order.get(str(x["status"]), 99)),
    }


# ------------------------------------------------------------ evenness
def burndown_evenness(
    outcomes: list[IssueOutcome], details: dict[str, IssueDetail], *,
    planned_sp: float, first: date, last: date,
) -> dict[str, Any]:
    """Largest share of the planned SP closed on one working day of the sprint.

    An issue closed on a weekend counts for the next working day: nobody
    closes work on a Saturday on purpose, it is the Monday's result.
    """
    days: list[date] = []
    d = first
    while d <= last:
        if is_working_day(d):
            days.append(d)
        d += timedelta(days=1)
    per_day: dict[date, float] = defaultdict(float)
    for o in outcomes:
        if o.outcome != "done" or not_sprint_work((details.get(o.key) or IssueDetail(key=o.key)).labels):
            continue
        det = details.get(o.key)
        if det is None or det.resolved is None:
            continue
        day = det.resolved.astimezone(MSK).date()
        while not is_working_day(day):
            day += timedelta(days=1)
        day = max(day, first)
        if day > last and day not in days:
            days.append(day)  # the sprint is closed on the Monday after its last day, on the daily
        # One SP basis with «План и факт» (_accumulate): the plan at its start estimate,
        # a mid-sprint addition at its estimate at the close.
        if o.planned:
            per_day[day] += o.sp_initial or 0.0
        else:
            per_day[day] += o.sp_current if o.sp_current is not None else (o.sp_initial or 0.0)
    days.sort()
    if not planned_sp or not days:
        return {"max_pct": None, "max_day": "", "days": []}
    pcts = {x: round(100.0 * per_day.get(x, 0.0) / planned_sp, 1) for x in days}
    rows: list[dict[str, Any]] = [
        {"day": x.isoformat(), "sp": round(per_day.get(x, 0.0), 1), "pct": pcts[x]} for x in days
    ]
    top = max(days, key=lambda x: pcts[x])
    closed_any = per_day.get(top, 0.0) > 0
    return {"max_pct": pcts[top] if closed_any else 0.0, "max_day": top.isoformat() if closed_any else "",
            "days": rows, "over_norm_days": sum(1 for x in days if pcts[x] > EVENNESS_NORM_PCT)}


# ------------------------------------------------------------ backlog depth
ESTIMATE_MAX_AGE_DAYS = 90  # an estimate older than ~3 months is not "ready" work any more


def backlog_depth(ready: dict[str, IssueDetail], velocities: list[float],
                  now: datetime | None = None) -> dict[str, Any]:
    """SP of estimated issues outside the running sprint / mean velocity of 3 sprints.

    Issues whose estimate was set more than ``ESTIMATE_MAX_AGE_DAYS`` ago are left out.
    """
    stale = 0
    if now is not None:
        fresh = {}
        for k, d in ready.items():
            if d.sp_set_at is not None and (now - d.sp_set_at).days > ESTIMATE_MAX_AGE_DAYS:
                stale += 1
            else:
                fresh[k] = d
        ready = fresh
    sp = round(sum(d.story_points or 0.0 for d in ready.values() if not not_sprint_work(d.labels)), 1)
    vel = [v for v in velocities[-3:] if v is not None]
    avg = round(sum(vel) / len(vel), 1) if vel else None
    by_tool: dict[str, float] = defaultdict(float)
    for d in ready.values():
        tool = next(iter(d.components), "") or d.project
        by_tool[tool] += d.story_points or 0.0
    return {
        "ready_sp": sp,
        "ready_count": len(ready),
        "stale_estimates": stale,
        "velocity_avg3": avg,
        "depth": round(sp / avg, 2) if avg else None,
        "by_tool": {k: round(v, 1) for k, v in sorted(by_tool.items(), key=lambda kv: -kv[1])},
    }


# ------------------------------------------------------------ tech debt / support
_QUARTER_RE = re.compile(r"(\d\d)\s*Q([1-4])", re.IGNORECASE)


CHALLENGE_LABEL_PREFIX = "plan-"
_LABEL_RE = re.compile(r"(\d{2})q(\d)$")


def quarter_label(sprint_name: str) -> str | None:
    """«26 Q4 S5 (30.11 - 13.12)» -> «plan-26q4», the label of the challenge's issues."""
    m = _QUARTER_RE.search(sprint_name or "")
    return f"{CHALLENGE_LABEL_PREFIX}{m.group(1)}q{m.group(2)}" if m else None


def _quarter_end(label: str) -> datetime:
    m = _LABEL_RE.search(label)
    assert m is not None, label
    year, q = 2000 + int(m.group(1)), int(m.group(2))
    return datetime(year + (q == 4), 1 if q == 4 else 3 * q + 1, 1, tzinfo=MSK)


def challenge_backlog(raw: list[dict[str, Any]], *, sprint: dict[str, Any],
                      sprints: list[dict[str, Any]], at: datetime) -> dict[str, Any] | None:
    """Business issues of the quarter's challenge (labels dmp-bus and «plan-26q4») burning down.

    The quarter starts when its first sprint is started (after the planning); by the
    quarter's end nothing should be left. Expected at ``at`` = issues at the start x
    share of the quarter still ahead.
    """
    label = quarter_label(str(sprint.get("name") or ""))
    if label is None:
        return None
    starts = [_parse(s.get("activatedDate") or s.get("startDate")) for s in sprints
              if quarter_label(str(s.get("name") or "")) == label]
    starts = [s for s in starts if s is not None]
    if not starts:
        return None
    q_start, q_end = min(starts), _quarter_end(label)
    mine = []
    for issue in raw:
        f = issue.get("fields") or {}
        labels = {str(x).lower() for x in f.get("labels") or []}
        if BUS_LABEL in labels and label in labels:
            mine.append((_parse(f.get("created")), _parse(f.get("resolutiondate"))))

    def open_at(moment: datetime) -> int:
        return len([1 for c, r in mine if c is not None and c < moment and (r is None or r >= moment)])

    start_n = open_at(q_start)
    left = max((q_end - at).total_seconds(), 0) / max((q_end - q_start).total_seconds(), 1)
    return {
        "label": label,
        "start": start_n,
        "open": open_at(at) if mine else None,
        "added": len([1 for c, _r in mine if c is not None and q_start <= c < at]),
        "expected": round(start_n * min(left, 1.0), 1),
    }


ALERT_TASK_LABEL = "dm-alert"
# Tasks the person on duty opens for an alert that cannot be closed at once (dmp-sup + dm-alert).
ALERT_TASKS_JQL = (
    "project in (DM, BOTS) AND labels = dm-alert "
    "AND (resolution = Unresolved OR resolved >= -550d)"
)
ALERT_TASK_FIELDS = ["summary", "status", "assignee", "components", "created", "resolutiondate",
                     "description", "labels"]
_THREAD_RE = re.compile(r"https?://mm\.2gis\.one/[^\s|\]]+/pl/[a-z0-9]+")


def alert_tasks(raw: list[dict[str, Any]], *, start: datetime, end: datetime, now: datetime,
                jira_url: str, in_sprint: set[str] | None = None) -> dict[str, Any]:
    """Tasks for alerts (label dm-alert, not the duty shift task): created and closed in the
    sprint, open at its end (now while it runs); the open ones with the alert's thread."""
    at = min(now, end)
    created = closed = 0
    open_rows: list[dict[str, Any]] = []
    for issue in raw:
        f = issue.get("fields") or {}
        labels = [str(x) for x in f.get("labels") or []]
        if ALERT_TASK_LABEL not in labels or DUTY_LABEL in labels:
            continue
        c, r = _parse(f.get("created")), _parse(f.get("resolutiondate"))
        if c is None:
            continue
        created += start <= c < end
        closed += r is not None and start <= r < end
        if c < at and (r is None or r >= at):
            m = _THREAD_RE.search(str(f.get("description") or ""))
            key = str(issue.get("key") or "")
            open_rows.append({
                "key": key, "url": f"{jira_url}/browse/{key}", "title": f.get("summary") or "",
                "component": ", ".join(str(x.get("name")) for x in f.get("components") or []),
                "status": (f.get("status") or {}).get("name") or "",
                "assignee": (f.get("assignee") or {}).get("name") or UNASSIGNED_LOGIN,
                "age_days": round((at - c).total_seconds() / 86400, 1),
                "where": "в спринте" if in_sprint and key in in_sprint else "в бэклоге",
                "thread": m.group(0) if m else "",
            })
    return {"created": created, "closed": closed, "open": len(open_rows),
            "open_list": sorted(open_rows, key=lambda x: -x["age_days"])}


def debt_backlog(raw: list[dict[str, Any]], at: datetime, since: datetime | None = None,
                 jira_url: str = "") -> dict[str, Any]:
    """Open dmp-tech / dmp-sup issues at a moment: count, median and P85 age in days.

    With ``since`` (the sprint start) also the flow over [since, at): created (in) and
    resolved (out), and for support - due dates: overdue now (list) and closed in time.
    """
    out: dict[str, Any] = {}
    for kind, label in (("tech", TECH_LABEL), ("sup", SUP_LABEL)):
        ages: list[float] = []
        came = went = in_time = with_due = 0
        overdue: list[dict[str, Any]] = []
        for issue in raw:
            f = issue.get("fields") or {}
            # Duty shift, containers and reminders are not backlog: the same rule as the sprint.
            if label not in (f.get("labels") or []) or not_sprint_work(f.get("labels") or []):
                continue
            created = _parse(f.get("created"))
            resolved = _parse(f.get("resolutiondate"))
            due = f.get("duedate")
            if since is not None and created is not None and since <= created < at:
                came += 1
            if since is not None and resolved is not None and since <= resolved < at:
                went += 1
                if due:
                    with_due += 1
                    in_time += resolved.astimezone(MSK).date().isoformat() <= due
            if created is None or created > at or (resolved is not None and resolved <= at):
                continue
            ages.append((at - created).total_seconds() / 86400)
            if due and due < at.astimezone(MSK).date().isoformat():
                who = (f.get("assignee") or {}).get("name") or UNASSIGNED_LOGIN
                overdue.append({"key": issue.get("key"), "title": f.get("summary") or "", "assignee": who,
                                "due": due, "url": f"{jira_url}/browse/{issue.get('key')}"})
        out[f"{kind}_open"] = len(ages)
        out[f"{kind}_age_median"] = _median(ages)
        out[f"{kind}_age_p85"] = _p85(ages)
        if since is not None:
            out[f"{kind}_in"] = came
            out[f"{kind}_out"] = went
        if kind == "sup":
            out["sup_overdue"] = len(overdue)
            out["sup_overdue_list"] = sorted(overdue, key=lambda x: x["due"])
            out["sup_in_time_pct"] = round(100.0 * in_time / with_due, 1) if with_due else None
    return out


# ------------------------------------------------------------ intake (N5)
PERCENTILE_MIN_OBJECTS = 5


def _ever_in_sprint(issue: dict[str, Any]) -> bool:
    """Did the Sprint field ever have a value (changelog of the issue)."""
    for h in ((issue.get("changelog") or {}).get("histories") or []):
        for item in h.get("items") or []:
            if str(item.get("field") or "").lower() == "sprint" and (item.get("from") or item.get("fromString")
                                                                     or item.get("to") or item.get("toString")):
                return True
    return False


def intake(
    no_sprint_raw: list[dict[str, Any]], cave_raw: list[dict[str, Any]], details: dict[str, IssueDetail],
    debt_raw: list[dict[str, Any]], *, start: datetime, at: datetime, jira_url: str,
    cave_sprint_id: int = 0,
) -> dict[str, Any]:
    """The way into the process: every task is filed by the template into the cave.

    ``no_sprint``: open DM tasks without a sprint - filed around the template (list).
    ``cave_open`` / ``cave_age_p85``: the cave queue now and how old it is (days).
    ``estimate_lag_p85``: days from creation to the estimate, tasks estimated in the sprint.
    ``sup_lead_p85``: days from creation to close of dmp-sup closed in the sprint.
    """
    no_sprint = []
    removed = 0
    for issue in no_sprint_raw:
        f = issue.get("fields") or {}
        # Taken out of the cave or DM. TODO to be estimated later is fine (Andrey, 25.12):
        # the violation is a task that never had a sprint - filed around the template.
        if _ever_in_sprint(issue):
            removed += 1
            continue
        no_sprint.append({"key": issue.get("key"), "title": f.get("summary") or "",
                          "reporter": (f.get("reporter") or {}).get("name") or "",
                          "created": (f.get("created") or "")[:10],
                          "url": f"{jira_url}/browse/{issue.get('key')}"})
    cave_ages = [(at - c).total_seconds() / 86400 for c in
                 (_parse((i.get("fields") or {}).get("created")) for i in cave_raw) if c is not None]
    def entered(d: IssueDetail) -> datetime | None:
        """When the task last came into the cave before its estimate (it may come back from
        DM. TODO months later); never in the cave - its creation."""
        best = None
        for sid, _who, ts in d.sprint_added:
            t = _parse(ts)
            if sid == cave_sprint_id and t is not None and d.sp_set_at is not None and t <= d.sp_set_at:
                best = t if best is None or t > best else best
        return best or d.created

    lag = [(d.sp_set_at - e).total_seconds() / 86400 for d in details.values()
           if d.sp_set_at is not None and (e := entered(d)) is not None and start <= d.sp_set_at < at]
    lead = []
    for issue in debt_raw:
        f = issue.get("fields") or {}
        if SUP_LABEL not in (f.get("labels") or []):
            continue
        c, r = _parse(f.get("created")), _parse(f.get("resolutiondate"))
        if c is not None and r is not None and start <= r < at:
            lead.append((r - c).total_seconds() / 86400)
    return {
        "no_sprint": len(no_sprint),
        "no_sprint_removed": removed,
        "estimate_lag_n": len(lag),
        "sup_lead_n": len(lead),
        "no_sprint_list": sorted(no_sprint, key=lambda x: x["created"], reverse=True),
        "cave_open": len(cave_ages),
        "cave_age_p85": _p85(cave_ages),
        # A percentile of fewer than PERCENTILE_MIN_OBJECTS objects is noise: no value.
        "estimate_lag_p85": _p85(lag) if len(lag) >= PERCENTILE_MIN_OBJECTS else None,
        "sup_lead_p85": _p85(lead) if len(lead) >= PERCENTILE_MIN_OBJECTS else None,
    }


# ------------------------------------------------------------ estimate accuracy
ESTIMATE_TOLERANCE = 1.5  # fact within x1.5 of the estimate either way is "accurate"
SMALL_SP = 1.0  # up to 1 SP a ratio is too harsh: a miss under SMALL_GAP_H hours is accurate
SMALL_GAP_H = 3.0


def estimate_accuracy(
    outcomes: list[IssueOutcome], details: dict[str, IssueDetail], *, hours_per_sp: float, jira_url: str,
    zero_sp_labels: tuple[str, ...] = ("analytics", "dm-qa", "dm-duty"),
) -> dict[str, Any]:
    """Closed estimated issues: logged hours / 6 vs the SP agreed on the planning poker.

    Issues with no time logged are left out (counted apart): there the gap is
    missing worklogs, not a wrong estimate.
    """
    ratios: list[float] = []
    off: list[dict[str, Any]] = []
    no_hours = 0
    for o in outcomes:
        d = details.get(o.key)
        sp = o.sp_initial
        if o.outcome != "done" or d is None or not sp or any(lb in d.labels for lb in zero_sp_labels):
            continue
        hours = sum(w.hours for w in d.worklogs)
        if hours <= 0:
            no_hours += 1
            continue
        fact = hours / hours_per_sp
        ratio = fact / sp
        ratios.append(ratio)
        small_ok = sp <= SMALL_SP and abs(hours - sp * hours_per_sp) < SMALL_GAP_H
        if not small_ok and (ratio > ESTIMATE_TOLERANCE or ratio < 1 / ESTIMATE_TOLERANCE):
            off.append({"key": o.key, "title": o.summary, "url": f"{jira_url}/browse/{o.key}",
                        "assignee": o.assignee, "sp": sp, "fact_sp": round(fact, 1), "ratio": round(ratio, 1)})
    n = len(ratios)
    return {
        "closed": n,
        "accurate": n - len(off),
        "accurate_pct": round(100.0 * (n - len(off)) / n, 1) if n else None,
        "ratio_median": round(statistics.median(ratios), 2) if ratios else None,
        "no_hours": no_hours,
        "list": sorted(off, key=lambda x: -abs(x["ratio"] - 1)),
    }


# ------------------------------------------------------------ flow: time in status, WIP, age
FLOW_GROUPS = ("In Progress", "Review", "Test")
WAIT_GROUP = "Ожидание"
CYCLE_SMALL_SP = 2.0  # cycle time is split into small (up to 2 SP) and big issues
# 0 SP work that lives as long as the issue it serves (QA of a dev task, analytics, a duty
# shift): it would make «small issues» look slow, so it is not in the cycle time.
CYCLE_SKIP_LABELS = ("dm-qa", "analytics", "dm-duty", "dm-container", "no-stats")


def _quantile_or_none(values: list[float], q: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    pos = q * (len(vs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (pos - lo), 1)


def _p85(values: list[float]) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    pos = 0.85 * (len(vs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (pos - lo), 1)


def flow_times(
    outcomes: list[IssueOutcome], details: dict[str, IssueDetail], *,
    start: datetime, end: datetime, now: datetime,
) -> dict[str, Any]:
    """Flow metrics of the sprint, as in the Kanban Guide.

    ``status_p85``: issues closed in the sprint, full working days spent in In Progress /
    Review / Test over their whole life (not clipped to the sprint), P85 per group.
    ``wip_per_person``: average daily WIP per developer: on each working day of the sprint
    (up to now) issues in those statuses at the day's end / developers with issues.
    ``open_age_median``: issues in work at the end (now, while running): working days
    since they first went to In Progress (Work Item Age).
    """
    upto = min(end, now)
    spent: dict[str, list[float]] = {g: [] for g in FLOW_GROUPS}
    people: set[str] = set()
    ages: list[float] = []
    in_work: list[dict[str, Any]] = []
    cycle: list[float] = []
    cycle_small: list[float] = []
    cycle_big: list[float] = []
    returned = done_n = 0
    wait_days = cycle_days = 0.0
    sprint: list[tuple[str, IssueDetail]] = []
    waits: list[dict[str, Any]] = []
    for o in outcomes:
        d = details.get(o.key)
        if d is None or o.outcome == "removed":
            continue
        # One rule for cycle, age, WIP and returns: 0 SP work that lives as long as the issue
        # it serves (QA, analytics, duty, containers) is not a work item of the flow.
        if any(lb in d.labels for lb in CYCLE_SKIP_LABELS):
            continue
        who = o.assignee or UNASSIGNED_LOGIN
        if who != UNASSIGNED_LOGIN:
            people.add(who)
        sprint.append((who, d))
        began = d.in_progress_at or next(
            (t for t in (_parse(ts) for ts, _f, to in d.status_changes if group_status(to) in FLOW_GROUPS)
             if t is not None), None)
        if o.outcome == "done":
            done_n += 1
            returned += d.returns > 0
            if began is not None and d.resolved is not None and d.resolved >= began:
                # Cycle time (Kanban Guide): first In Progress -> Done, working days.
                c = _wd_between(began, d.resolved)
                cycle.append(c)
                sp = o.sp_current if o.sp_current is not None else o.sp_initial
                (cycle_small if (sp or 0) <= CYCLE_SMALL_SP else cycle_big).append(c)
            born = d.created or start
            done_at = d.resolved or upto
            marks: list[tuple[datetime, str]] = [(born, status_at(d, born))]
            for ts, _from, to in d.status_changes:
                t = _parse(ts)
                if t is not None and born < t < done_at:
                    marks.append((t, to))
            marks.append((done_at, ""))
            per: dict[str, float] = defaultdict(float)
            for (t0, st), (t1, _next) in zip(marks, marks[1:], strict=False):
                g = group_status(st)
                if g in FLOW_GROUPS or g == WAIT_GROUP:
                    per[g] += _wd_between(t0, t1)
            for g, v in per.items():
                if v > 0 and g in FLOW_GROUPS:
                    spent[g].append(v)
            # Waiting (Waiting For Response, Blocked) within the cycle: work vs waits.
            if began is not None:
                w = sum(v for g, v in per.items() if g == WAIT_GROUP)
                wait_days += w
                if w > 0:
                    waits.append({"key": d.key, "title": d.summary, "assignee": who,
                                  "wait_wd": round(w, 1)})
                cycle_days += sum(v for g, v in per.items() if g in FLOW_GROUPS or g == WAIT_GROUP)
        elif group_status(status_at(d, upto)) in FLOW_GROUPS:
            since = began or d.created
            if since is not None:
                age = _wd_between(min(since, upto), upto)
                ages.append(age)
                in_work.append({"key": d.key, "title": d.summary, "assignee": who,
                                "status": group_status(status_at(d, upto)), "age_wd": age,
                                "sp": o.sp_current if o.sp_current is not None else o.sp_initial})
    daily: list[int] = []
    day = start.astimezone(MSK).date()
    while people and day <= upto.astimezone(MSK).date():
        if is_working_day(day):
            at = min(datetime.combine(day, datetime.max.time(), tzinfo=MSK), upto)
            daily.append(sum(1 for who, d in sprint
                             if who != UNASSIGNED_LOGIN and group_status(status_at(d, at)) in FLOW_GROUPS))
        day += timedelta(days=1)
    return {
        "status_p85": {g: _p85(v) for g, v in spent.items()},
        "wip_per_person": round(statistics.mean(daily) / len(people), 1) if daily else None,
        "open_age_median": round(statistics.median(ages), 1) if ages else None,
        "open_age_n": len(ages),
        "in_work": sorted(in_work, key=lambda x: -x["age_wd"]),
        "cycle_p50": _quantile_or_none(cycle, 0.5),
        "cycle_p85": _p85(cycle),
        "cycle_small_p85": _p85(cycle_small),
        "cycle_big_p85": _p85(cycle_big),
        "cycle_n": len(cycle),
        "no_return_pct": round(100.0 * (done_n - returned) / done_n, 1) if done_n else None,
        "wait_pct": round(100.0 * wait_days / cycle_days, 1) if cycle_days else None,
        # The wait is usually made by 1-3 issues: who they are.
        "waiting": sorted(waits, key=lambda x: -x["wait_wd"]),
    }


MR_KEY_RE = re.compile(r"\b((?:DM|BOTS)-\d+)\b", re.IGNORECASE)


def mr_hygiene(mrs: list[Any], closed: dict[str, bool], *, now: datetime, stale_days: int) -> list[dict[str, Any]]:
    """Open MRs the person on duty asks their authors to close or finish: older than
    ``stale_days`` or opened for tasks that are all closed. ``closed``: key -> resolved."""
    out = []
    for m in mrs:
        created = _parse(m.created_at)
        if created is None:
            continue
        age = (now - created).total_seconds() / 86400
        keys = sorted({k.upper() for k in MR_KEY_RE.findall(f"{m.title} {m.source_branch}")})
        known = [k for k in keys if k in closed]
        tasks_closed = bool(known) and all(closed[k] for k in known)
        if age <= stale_days and not tasks_closed:
            continue
        upd = _parse(m.updated_at)
        why = []
        if not keys:
            why.append("без задачи")
        if tasks_closed:
            why.append("задача закрыта")
        if age > stale_days:
            why.append(f"старше {stale_days} дн.")
        out.append({
            "author": m.author, "repo": m.repo, "title": m.title, "url": m.url,
            "tasks": ", ".join(keys), "age_days": round(age), "draft": "да" if m.draft else "нет",
            "idle_days": round((now - upd).total_seconds() / 86400) if upd else None,
            "why": ", ".join(why),
        })
    return sorted(out, key=lambda r: -r["age_days"])

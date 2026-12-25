"""Process health of the DM team: pure computations, no I/O.

Each function turns already-fetched Jira/GitLab data into plain dicts the
dashboards read. Norms are agreed with the team lead (Dec 2026):

* scope change: an issue enters a running sprint only if it is
  Blocker/Critical and the team lead or the tech lead put the
  ``dm-tl-approved`` label on it (dm-qa, analytics and the dm-duty shift task excepted);
* after the sprint starts every sprint issue has an assignee;
* code review: first reviewer response within 1 working day, merge
  within 4 working days, comments follow the team convention
  (nit / issue / question / suggestion / praise, optional ``(blocking)``),
  a blocking comment is resolved by its author;
* an issue in progress moves (status change, worklog) at least every
  3 working days;
* retro action items (label ``retro-action-item``) are closed by the next
  retro.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from virtual_dev.application.services.sprint_metrics import (
    CONTAINER_LABEL,
    DUTY_LABEL,
    NOT_SPRINT_WORK,
    not_sprint_work,
    UNASSIGNED_LOGIN,
    IssueDetail,
    IssueOutcome,
)
from virtual_dev.application.services.work_calendar import is_working_day

URGENT_PRIORITIES = ("Blocker", "Critical")
SUP_LABEL = "dmp-sup"
RETRO_LABEL = "retro-action-item"
# QA tasks enter a running sprint by design (agreed Dec 2026): not a scope violation.
SCOPE_EXEMPT_LABELS = ("dm-qa", "analytics", *NOT_SPRINT_WORK)  # the duty shift task is added on its first day
# A mid-sprint addition is legal only if urgent AND approved on the daily by the
# team lead or the tech lead with this label (rule since Dec 2026).
APPROVED_LABEL = "dm-tl-approved"
# The label rule was published in «Правила работы с бэклогом» on 05.12.2026 21:37 MSK:
# additions before that are judged by priority only.
APPROVED_SINCE = datetime(2026, 12, 5, 18, 37, tzinfo=UTC)
ACTIVE_STATUSES = ("In Progress", "In Review", "Testing")

REVIEW_FIRST_RESPONSE_WD = 1.0
REVIEW_MERGE_WD = 4.0
STALE_WD = 3.0

# Code Review convention (Confluence 644852788, 16.11.2026): «<type> (blocking): <comment>».
# The team also writes short forms («sug:», «ques:», «issue block:»): they count too.
_CONVENTION_RE = re.compile(
    r"^\s*(?:\*\*)?(nitpick|nit|issue|question|quest|ques|suggestion|sug|praise)\s*"
    r"(\(\s*(non-)?block(?:ing)?\s*\)|(?<=\s)(non-)?block(?:ing)?)?\s*(?:\*\*)?\s*:",
    re.IGNORECASE,
)
CONVENTION_SINCE = datetime(2026, 11, 16, tzinfo=UTC)  # comments before the convention are not judged
# Bots that comment on MRs (AI review) are not reviewers.
_BOT_RE = re.compile(r"(?:^|[._-])bot$|aidev", re.IGNORECASE)
MIN_APPROVALS = 2  # team agreement: two approvals to merge
EMPTY_APPROVAL_MIN_LINES = 50  # an approval without a word on a bigger MR is "empty"
COMMENTER_MIN = 3  # comments in others' MRs per sprint to count as a commenting reviewer


def is_bot(login: str) -> bool:
    return bool(_BOT_RE.search(login or ""))


# --------------------------------------------------------------- helpers
_MSK_TZ = timezone(timedelta(hours=3))


def working_days_between(a: datetime, b: datetime) -> float:
    """Working days (Mon-Fri, fractional) between two moments."""
    if b <= a:
        return 0.0
    # Days are cut at Moscow midnight: the team's working days are Moscow calendar days.
    a = a.astimezone(_MSK_TZ)
    b = b.astimezone(_MSK_TZ)
    total = 0.0
    day = datetime(a.year, a.month, a.day, tzinfo=_MSK_TZ)
    while day < b:
        nxt = day + timedelta(days=1)
        if is_working_day(day.date()):
            lo = max(a, day)
            hi = min(b, nxt)
            if hi > lo:
                total += (hi - lo).total_seconds() / 86400
        day = nxt
    return round(total, 2)


def _pct(part: float, whole: float) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 2)
    vs = sorted(values)
    pos = q * (len(vs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (pos - lo), 2)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%f%z")
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def is_convention(body: str) -> bool:
    return bool(_CONVENTION_RE.match(body or ""))


def is_blocking(body: str) -> bool:
    m = _CONVENTION_RE.match(body or "")
    if not m:
        return False
    kind = m.group(1).lower()
    if kind == "issue":
        return True
    return bool(m.group(2)) and not (m.group(3) or m.group(4))


# ------------------------------------------------------------ scope change
def scope_changes(
    *,
    sprint_id: int,
    sprint_start: datetime | None,
    outcomes: list[IssueOutcome],
    details: dict[str, IssueDetail],
    leads: tuple[str, ...],
    jira_url: str,
) -> list[dict[str, Any]]:
    """Every issue that entered the running sprint, and whether the rule held."""
    out: list[dict[str, Any]] = []
    for o in outcomes:
        if o.planned:
            continue
        d = details.get(o.key, IssueDetail(key=o.key))
        added = [a for a in d.sprint_added if a[0] == sprint_id]
        after = [a for a in added if sprint_start is None or (_parse(a[2]) or sprint_start) >= sprint_start]
        if after:
            who, when = after[-1][1], after[-1][2]
        elif added:
            who, when = added[-1][1], added[-1][2]
        else:
            # Created straight into the sprint: Jira keeps no Sprint change for that.
            who = d.creator
            when = d.created.isoformat() if d.created else ""
        reasons: list[str] = []
        exempt = any(lb in d.labels for lb in SCOPE_EXEMPT_LABELS)
        if d.priority not in URGENT_PRIORITIES:
            reasons.append(f"приоритет {d.priority or 'не указан'}")
        label_rule = (_parse(when) or APPROVED_SINCE) >= APPROVED_SINCE
        if not label_rule:
            pass
        elif APPROVED_LABEL not in d.labels:
            reasons.append(f"нет метки {APPROVED_LABEL}")
        elif leads and d.approved_by and d.approved_by not in leads:
            reasons.append(f"метку поставил @{d.approved_by}, а не тимлид/техлид")
        out.append({
            "key": o.key,
            "title": o.summary,
            "url": f"{jira_url}/browse/{o.key}",
            "added_by": who or "?",
            "added_at": when[:16].replace("T", " "),
            "assignee": o.assignee,
            "priority": d.priority,
            "status": d.status,
            "kind": o.kind,
            "sp": o.sp_initial,
            "outcome": o.outcome,
            "ok": exempt or not reasons,
            "reasons": ", ".join(reasons),
        })
    return out


def stale_issues(
    details: dict[str, IssueDetail], now: datetime, jira_url: str, limit_wd: float = STALE_WD,
) -> list[dict[str, Any]]:
    out = []
    for d in details.values():
        if d.status not in ACTIVE_STATUSES or not_sprint_work(d.labels):
            continue
        last = d.last_activity or d.in_progress_at
        if last is None:
            continue
        idle = working_days_between(last, now)
        if idle > limit_wd:
            out.append({
                "key": d.key, "title": d.summary, "url": f"{jira_url}/browse/{d.key}",
                "assignee": d.assignee or UNASSIGNED_LOGIN, "status": d.status,
                "idle_wd": round(idle, 1),
            })
    return sorted(out, key=lambda x: -x["idle_wd"])


# ------------------------------------------------------------------ review
@dataclass
class ReviewInfo:
    author: str
    repo: str
    iid: int
    title: str
    url: str
    state: str
    created_at: str
    merged_at: str = ""
    first_response_at: str = ""
    first_responder: str = ""
    reviewers: tuple[str, ...] = ()
    comments: int = 0  # top-level comments by others
    comments_convention: int = 0
    blocking: int = 0
    blocking_resolved_by_other: int = 0  # resolved by someone else than the comment author
    blocking_open: int = 0
    approvals: int = 0  # distinct people (not the author, not bots) who approved
    approvers: tuple[str, ...] = ()
    noted_by: tuple[str, ...] = ()  # people who wrote anything in the MR (comment or reply)
    comments_by: dict[str, int] = field(default_factory=dict)  # top-level comments per person
    blocking_by: dict[str, int] = field(default_factory=dict)  # since the convention: blocking
    judged_by: dict[str, int] = field(default_factory=dict)  # since the convention: all comments
    rounds: int = 0  # review rounds: comments of reviewers, then the author pushed changes
    diff_lines: int | None = None  # added + removed lines of the MR diff
    resolved_by_other: tuple[str, ...] = field(default_factory=tuple)
    draft: bool = False  # still a Draft: does not wait for a review
    ready_at: str = ""  # last "marked as ready": the wait for a review starts here
    # Merged MRs: working days the MR waited for reviewers vs for its author (who holds it).
    reviewer_wd: float | None = None
    author_wd: float | None = None
    # Dated notes of other people, so a sprint counts only what was written in it (audit 3):
    # {"at", "who", "top" (a thread's first comment), "judged" (with a convention prefix,
    # since CONVENTION_SINCE), "blocking", "approve"}.
    note_log: list[dict[str, Any]] = field(default_factory=list)
    # Blocking threads resolved by someone else: {"at" (resolved), "by"}.
    resolved_log: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_PUSH_RE = re.compile(r"^added \d+ (?:new )?commits?", re.I)
_READY_RE = re.compile(r"marked (?:this merge request )?as \*{0,2}ready", re.I)
_DRAFT_TITLE_RE = re.compile(r"^\s*(?:\[?draft\]?:?|\(draft\)|wip:?)\s", re.I)


def is_draft(title: str, flag: bool = False) -> bool:
    return flag or bool(_DRAFT_TITLE_RE.match(title or ""))


def _who_holds(base: ReviewInfo, events: list[tuple[datetime, str]]) -> None:
    """Split a merged MR's time from readiness to merge between reviewers and its author.

    It waits for reviewers until they comment (then the author owes a change) or enough
    of them approve (then the author owes the merge); an author's push or reply hands it back.
    """
    merged = _parse(base.merged_at)
    start = _parse(base.ready_at) or _parse(base.created_at)
    if merged is None or start is None or merged <= start:
        return
    side, approvals, at = "reviewer", 0, start
    spent = {"reviewer": 0.0, "author": 0.0}
    for t, kind in events:
        if t <= start or t >= merged:
            if kind == "approve" and t <= start:
                approvals += 1
            continue
        new = side
        if kind == "review":
            new = "author"
        elif kind in ("push", "reply"):
            new = "reviewer" if approvals < MIN_APPROVALS else side
        elif kind == "approve":
            approvals += 1
            if approvals >= MIN_APPROVALS:
                new = "author"
        if new != side:
            spent[side] += working_days_between(at, t)
            side, at = new, t
    spent[side] += working_days_between(at, merged)
    base.reviewer_wd = round(spent["reviewer"], 2)
    base.author_wd = round(spent["author"], 2)


def review_from_notes(base: ReviewInfo, discussions: list[dict[str, Any]]) -> ReviewInfo:
    """Fold GitLab MR discussions (with system notes) into ReviewInfo."""
    first_at: datetime | None = None
    first_who = ""
    reviewers: list[str] = []
    approvers: set[str] = set()
    noted: set[str] = set()
    events: list[tuple[datetime, str]] = []  # (time, "review" | "push") for review rounds
    for disc in discussions:
        notes = disc.get("notes") or []
        for idx, note in enumerate(notes):
            who = str((note.get("author") or {}).get("username") or "")
            body = str(note.get("body") or "")
            system = bool(note.get("system"))
            if system and _READY_RE.search(body):
                at_ready = _parse(note.get("created_at"))
                if at_ready is not None and (not base.ready_at or at_ready.isoformat() > base.ready_at):
                    base.ready_at = at_ready.isoformat()
            if system and who == base.author and _PUSH_RE.search(body):
                at_push = _parse(note.get("created_at"))
                if at_push is not None:
                    events.append((at_push, "push"))
            if who == base.author and not system:
                # The author answered a comment without pushing: the MR is back with reviewers.
                at_reply = _parse(note.get("created_at"))
                if at_reply is not None:
                    events.append((at_reply, "reply"))
            if not who or who == base.author or is_bot(who):
                continue
            if system and body.lower().startswith("unapproved"):
                approvers.discard(who)
                continue
            if system and not body.lower().startswith("approved"):
                continue
            if system:
                approvers.add(who)
                at_ok = _parse(note.get("created_at"))
                if at_ok is not None:
                    events.append((at_ok, "approve"))
            at = _parse(note.get("created_at"))
            if at is not None:
                base.note_log.append({
                    "at": at.isoformat(), "who": who, "approve": system,
                    "top": not system and idx == 0,
                    "judged": not system and idx == 0 and at >= CONVENTION_SINCE and is_convention(body),
                    "blocking": not system and idx == 0 and is_blocking(body),
                    "blocking_judged": not system and idx == 0 and at >= CONVENTION_SINCE and is_blocking(body),
                })
            if at is not None and (first_at is None or at < first_at):
                first_at, first_who = at, who
            if who not in reviewers:
                reviewers.append(who)
            if not system:
                noted.add(who)
                if at is not None:
                    events.append((at, "review"))
            if system or idx != 0:
                continue
            base.comments_by[who] = base.comments_by.get(who, 0) + 1
            if at is not None and at >= CONVENTION_SINCE:
                base.comments += 1
                if is_convention(body):  # blocking share is taken from prefixed comments only
                    base.comments_convention += 1
                    base.judged_by[who] = base.judged_by.get(who, 0) + 1
                if is_blocking(body):
                    base.blocking_by[who] = base.blocking_by.get(who, 0) + 1
            if is_blocking(body):
                base.blocking += 1
                if note.get("resolved"):
                    by = str((note.get("resolved_by") or {}).get("username") or "")
                    if by and by != who:
                        base.blocking_resolved_by_other += 1
                        base.resolved_by_other = (*base.resolved_by_other, by)
                        ra = _parse(note.get("resolved_at") or note.get("updated_at"))
                        base.resolved_log.append({"at": ra.isoformat() if ra else "", "by": by})
                elif note.get("resolvable", True):
                    base.blocking_open += 1
    base.reviewers = tuple(reviewers)
    base.approvals = len(approvers)
    base.approvers = tuple(sorted(approvers))
    base.noted_by = tuple(sorted(noted))
    # A round: reviewers commented, then the author pushed changes.
    pending = False
    for _at, kind in sorted(events):
        if kind == "review":
            pending = True
        elif kind == "push" and pending:
            base.rounds += 1
            pending = False
    _who_holds(base, sorted(events))
    if first_at is not None:
        base.first_response_at = first_at.isoformat()
        base.first_responder = first_who
    return base


MR_BIG_LINES = 400  # a MR bigger than this is hard to review well


def review_stats(
    reviews: list[ReviewInfo], *, now: datetime, team: list[str] | None = None,
    start: datetime | None = None,
) -> dict[str, Any]:
    """Sprint-level review numbers and the lists behind them.

    With ``start``, comments, approvals and blocking resolutions count only when made in
    [start, now]: an MR open across sprints brings into each one only what was written in it."""
    team_set = set(team or [])
    first: list[float] = []
    merge: list[float] = []
    # Percentiles also take the MRs still waiting, with their wait so far (a lower bound):
    # otherwise the slowest ones, still open, never pull the P75 up.
    first_all: list[float] = []
    merge_all: list[float] = []
    over4: list[dict[str, Any]] = []
    no_review: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    open_mrs: list[dict[str, Any]] = []
    blocking_viol: list[dict[str, Any]] = []
    reviewer_count: Counter[str] = Counter()
    comments = conv = 0
    cycle: list[float] = []
    rounds: list[float] = []
    reviewer_side: list[float] = []
    author_side: list[float] = []
    sizes: list[float] = []  # changed lines of merged MRs (without lock files and generated code)
    comments_by: Counter[str] = Counter()
    judged_by: Counter[str] = Counter()
    blocking_by: Counter[str] = Counter()
    empty: list[dict[str, Any]] = []
    big_approvals = 0
    merged_unreviewed = 0
    for r in reviews:
        created = _parse(r.created_at)
        if created is None:
            continue
        merged = _parse(r.merged_at)
        resp = _parse(r.first_response_at)
        if resp is not None and resp > now:
            resp = None  # a closed sprint is seen as at its end: a later answer did not exist yet
        # Review speed is about MRs somebody reviewed: one merged by its author with no
        # answer and no approval is counted by «Смержено без 2 апрувов», not by the speed.
        unreviewed = merged is not None and resp is None and r.approvals == 0
        # A Draft is not ready: nobody owes it a review. Review clocks start
        # when the MR left Draft (last "marked as ready"), not when it was opened.
        draft = r.state == "opened" and is_draft(r.title, r.draft)
        ready = _parse(r.ready_at)
        if r.state == "opened" and ready is not None and ready > now:
            draft = True  # left Draft only after the moment we look at: a Draft then
        since = max(created, ready or created)
        in_team = (lambda who: not team_set or who in team_set)
        if start is None:
            for who in r.reviewers:
                if in_team(who):
                    reviewer_count[who] += 1
            comments += r.comments
            conv += r.comments_convention
            comments_by.update({k: v for k, v in r.comments_by.items() if in_team(k)})
            judged_by.update({k: v for k, v in r.judged_by.items() if in_team(k)})
            blocking_by.update({k: v for k, v in r.blocking_by.items() if in_team(k)})
            resolved_other = list(r.resolved_by_other)
        else:
            # Compare moments, not strings: GitLab writes +07:00, the sprint start is MSK, now is UTC.
            def inside(ts: str) -> bool:
                t = _parse(ts)
                return t is not None and start <= t <= now
            notes = [x for x in r.note_log if inside(x["at"])]
            for who in {x["who"] for x in notes}:
                if in_team(who):
                    reviewer_count[who] += 1
            for x in notes:
                if not x["top"]:
                    continue
                t_at = _parse(x["at"])
                if t_at is not None and t_at >= CONVENTION_SINCE:
                    comments += 1
                    conv += x["judged"]
                if in_team(x["who"]):
                    comments_by[x["who"]] += 1
                    judged_by[x["who"]] += x["judged"]
                    blocking_by[x["who"]] += x["blocking_judged"]
            resolved_other = [x["by"] for x in r.resolved_log if x["at"] and inside(x["at"])]
        row = {"author": r.author, "url": r.url, "title": r.title, "repo": r.repo}
        if resp is not None:
            # From readiness, like the merge time: time in Draft is nobody's wait.
            first.append(working_days_between(min(since, resp), resp))
            first_all.append(first[-1])
        elif r.state == "opened" and not draft:
            wait = working_days_between(since, now)
            first_all.append(wait)
            if wait > REVIEW_FIRST_RESPONSE_WD:
                waiting.append({**row, "wait_wd": round(wait, 1)})
        if unreviewed:
            merged_unreviewed += 1
            no_review.append({**row, "approvals": r.approvals})
        elif merged is not None:
            if resp is not None:
                # From the later of readiness and the first response: a comment while the MR
                # was still a Draft must not make the cycle longer than the merge time.
                cycle.append(working_days_between(min(max(since, resp), merged), merged))
            rounds.append(float(r.rounds))
            if r.diff_lines is not None:
                sizes.append(float(r.diff_lines))
            if r.reviewer_wd is not None and r.author_wd is not None:
                reviewer_side.append(r.reviewer_wd)
                author_side.append(r.author_wd)
            if r.diff_lines is not None and r.diff_lines > EMPTY_APPROVAL_MIN_LINES:
                for who in r.approvers:
                    big_approvals += 1
                    if who not in r.noted_by:
                        empty.append({**row, "approver": who, "lines": r.diff_lines})
            wd = working_days_between(min(since, merged), merged)
            merge.append(wd)
            merge_all.append(wd)
            if wd > REVIEW_MERGE_WD:
                over4.append({**row, "merge_wd": round(wd, 1)})
            # «no_review» = merged with fewer than MIN_APPROVALS approvals of people.
            if r.approvals < MIN_APPROVALS:
                no_review.append({**row, "approvals": r.approvals})
            if r.blocking_open:
                blocking_viol.append({**row, "problem": f"смержен с открытыми blocking: {r.blocking_open}"})
        elif r.state == "opened" and not draft:
            age = working_days_between(since, now)
            merge_all.append(age)
            open_mrs.append({**row, "age_wd": round(age, 1),
                             "wait_wd": None if resp is not None else round(age, 1),
                             "first_response": "есть" if resp is not None else "нет"})
            if age > REVIEW_MERGE_WD:
                over4.append({**row, "merge_wd": round(age, 1), "open": True})
        if resolved_other:
            blocking_viol.append({
                **row,
                "problem": f"blocking закрыт не автором комментария: {len(resolved_other)}"
                           f" ({', '.join(sorted(set(resolved_other)))})",
            })
    merged_n = len(merge)
    total_reviews = sum(reviewer_count.values())
    top = reviewer_count.most_common(1)
    return {
        "mr_total": len(reviews),
        "mr_merged": merged_n + merged_unreviewed,
        "merged_unreviewed": merged_unreviewed,
        "first_response_p50": _quantile(first_all, 0.5),
        "first_response_p75": _quantile(first_all, 0.75),
        "first_response_p90": _quantile(first_all, 0.9),
        "first_response_n": len(first_all),
        "first_response_open": len(first_all) - len(first),
        "merge_p50": _quantile(merge_all, 0.5),
        "merge_p75": _quantile(merge_all, 0.75),
        "merge_p90": _quantile(merge_all, 0.9),
        "merge_n": len(merge_all),
        "merge_open": len(merge_all) - len(merge),
        "cycle_p75": _quantile(cycle, 0.75),
        "rounds_p75": _quantile(rounds, 0.75),
        "reviewer_side_p75": _quantile(reviewer_side, 0.75),
        "author_side_p75": _quantile(author_side, 0.75),
        # Shares of the summed time: the P75 of the two parts do not add up to the merge P75.
        "reviewer_share_pct": _pct(sum(reviewer_side), sum(reviewer_side) + sum(author_side)),
        "author_share_pct": _pct(sum(author_side), sum(reviewer_side) + sum(author_side)),
        "size_p50": _quantile(sizes, 0.5),
        "size_p75": _quantile(sizes, 0.75),
        "size_big_pct": _pct(sum(1 for x in sizes if x > MR_BIG_LINES), len(sizes)),
        "blocking_pct": _pct(sum(blocking_by.values()), sum(judged_by.values())),
        "empty_approvals_pct": _pct(len(empty), big_approvals),
        "commenters": sum(1 for v in comments_by.values() if v >= COMMENTER_MIN),
        "over4_count": len(over4),
        "over4_pct": _pct(len([x for x in over4 if not x.get("open")]), merged_n),
        "no_review_count": len(no_review),
        "waiting_count": len(waiting),
        "no_review_pct": _pct(len(no_review), merged_n + merged_unreviewed),
        "convention_pct": _pct(conv, comments),
        "comments": comments,
        "blocking_violations": len(blocking_viol),
        "top_reviewer": top[0][0] if top else "",
        "top_reviewer_pct": _pct(top[0][1], total_reviews) if top else None,
        "reviewers": dict(reviewer_count),
        "lists": {
            "over4": over4,
            "no_review": no_review,
            "waiting": sorted(waiting, key=lambda x: -x["wait_wd"]),
            "blocking": blocking_viol,
            "empty_approvals": empty,
            "open": sorted(open_mrs, key=lambda x: -x["age_wd"]),
            "by_reviewer": sorted(
                ({"reviewer": who, "comments": n, "judged": judged_by.get(who, 0),
                  "blocking": blocking_by.get(who, 0),
                  "blocking_pct": _pct(blocking_by.get(who, 0), judged_by.get(who, 0))}
                 for who, n in comments_by.items()),
                key=lambda x: -x["comments"]),
        },
    }


# --------------------------------------------------------------- grooming
# ----------------------------------------------------------------- retro
SPRINT_DAYS = 14


def _sprints(days: float) -> int:
    """Calendar days -> sprints it spans (at least 1)."""
    return max(1, -(-int(days) // SPRINT_DAYS))


def retro_items(
    items: dict[str, IssueDetail], *, window: tuple[date, date], now: datetime, jira_url: str,
) -> dict[str, Any]:
    """Retro agreements in one sprint: new, carried over from earlier, closed.

    ``carried`` — created before the sprint and still open at its end.
    ``open_list`` — open right now, with how many sprints each has lived.
    ``closed_sprints_median`` — how many sprints a closed agreement took.
    ``prev_new`` / ``prev_closed`` — agreements of the previous sprint (the retro is held
    on its last Friday) and how many of them were closed by this sprint's end: the rule
    is to close an agreement by the next retro.
    """
    start, end = window
    prev_start = start - (end - start) - timedelta(days=1)
    new = carried = closed = prev_new = prev_closed = 0
    closed_ages: list[int] = []
    open_list = []
    for d in items.values():
        c = d.created
        if c is None:
            continue
        r = d.resolved
        if start <= c.date() <= end:
            new += 1
        if prev_start <= c.date() < start:
            prev_new += 1
            prev_closed += r is not None and r.date() <= end
        if c.date() < start and (r is None or r.date() > end):
            carried += 1
        if r is not None and start <= r.date() <= end:
            closed += 1
        if r is not None:
            closed_ages.append(_sprints((r - c).days))
        else:
            open_list.append({
                "key": d.key, "title": d.summary, "url": f"{jira_url}/browse/{d.key}",
                "assignee": d.assignee or UNASSIGNED_LOGIN,
                "sprints": _sprints((now - c).days),
            })
    return {
        "new": new,
        "carried": carried,
        "closed": closed,
        "prev_new": prev_new,
        "prev_closed": prev_closed,
        "prev_closed_pct": _pct(prev_closed, prev_new),
        "closed_sprints_median": statistics.median(closed_ages) if closed_ages else None,
        "open": len(open_list),
        "open_list": sorted(open_list, key=lambda x: -x["sprints"]),
    }

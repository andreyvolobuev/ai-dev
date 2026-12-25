"""Time, code, availability and process signals on top of plan/fact."""

from __future__ import annotations

from datetime import UTC, date, datetime

from virtual_dev.application.services.sprint_metrics import (
    TEAM_LOGIN,
    IssueDetail,
    MergeRequestInfo,
    SprintRef,
    Worklog,
    compute_sprint_metrics,
)
from virtual_dev.application.services.sprint_metrics_extra import enrich, work_days

S = SprintRef(id=4, name="26 Q4 S4 (16.11 - 29.11)", state="closed", start=datetime(2026, 11, 16, tzinfo=UTC))
WINDOW = (date(2026, 11, 16), date(2026, 11, 29))


def _stat(v):
    return {"statFieldValue": {} if v is None else {"value": v}}


def _e(key, who, sp):
    return {"key": key, "assignee": who, "assigneeName": who.title(), "summary": key,
            "estimateStatistic": _stat(sp), "currentEstimateStatistic": _stat(sp)}


REPORT = {
    "completedIssues": [_e("DM-1", "alice", 1), _e("DM-2", "alice", 2)],
    "issuesNotCompletedInCurrentSprint": [_e("DM-3", "bob", 7)],
    "puntedIssues": [],
    "issueKeysAddedDuringSprint": {"DM-2": True},
}


def _d(key, who, **kw):
    base = dict(key=key, labels=("dmp-sup",), sprint_ids=(4,), project="DM", assignee=who,
                assignee_name=who.title(), epic="DM-100", components=("Krus",), priority="Major")
    base.update(kw)
    return IssueDetail(**base)


DETAILS = {
    "DM-1": _d("DM-1", "alice",
               worklogs=(Worklog("2026-11-17", 4, "lead"), Worklog("2026-11-18", 6, "lead")),
               in_progress_at=datetime(2026, 11, 16, tzinfo=UTC),
               resolved=datetime(2026, 11, 20, tzinfo=UTC), returns=1),
    "DM-2": _d("DM-2", "alice", priority="Critical", worklogs=(Worklog("2026-11-19", 3, "lead"),)),
    "DM-3": _d("DM-3", "bob", labels=(), epic="", worklogs=(Worklog("2026-11-20", 5, "lead"),)),
}
PERIOD = {
    "DM-9": _d("DM-9", "bob", sprint_ids=(), worklogs=(Worklog("2026-11-21", 2, "lead"), Worklog("2026-10-01", 9, "lead"))),
    "WML-5": _d("WML-5", "alice", project="WML", worklogs=(Worklog("2026-11-25", 1.5, "lead"),)),
}
MRS = [
    MergeRequestInfo("alice", "sd-data-mining/rainbow", 1, "DM-1 fix", "DM-1", "", "2026-11-17T10:00:00Z", "merged", "u1", merged_at="2026-11-17T10:00:00Z"),
    MergeRequestInfo("alice", "sd-data-mining/rainbow", 2, "DM-2 add", "b", "", "2026-11-18T10:00:00Z", "merged", "u2", merged_at="2026-11-18T10:00:00Z"),
    MergeRequestInfo("bob", "sd-data-mining/rainbow", 3, "quick fix", "hotfix", "", "2026-11-19T10:00:00Z", "merged", "u3", merged_at="2026-11-19T10:00:00Z"),
    MergeRequestInfo("bob", "io/kafka", 4, "DM-9 topic", "x", "", "2026-11-20T10:00:00Z", "opened", "u4"),
    MergeRequestInfo("bob", "sd-data-mining/rainbow", 5, "old", "x", "", "2026-11-01T10:00:00Z", "merged", "u5", merged_at="2026-11-01T10:00:00Z"),
]


def _run(absences=None):
    m = compute_sprint_metrics(S, REPORT, DETAILS, {4: S})
    items = enrich(
        m, window=WINDOW, details=DETAILS, period_issues=PERIOD, merge_requests=MRS,
        absences=absences, team=["alice", "bob"], own_groups=("sd-data-mining", "sd-bots"),
        jira_url="https://jira",
    )
    return {d.assignee: d for d in m.developers}, items


def test_work_days_skip_weekends() -> None:
    assert len(work_days(*WINDOW)) == 10


def test_time_split_by_assignee_not_author() -> None:
    devs, _ = _run()
    alice, bob = devs["alice"], devs["bob"]
    assert (alice.logged_plan_h, alice.logged_added_h, alice.logged_other_h) == (10, 3, 1.5)
    assert (bob.logged_plan_h, bob.logged_out_h) == (5, 2)  # October worklog ignored
    assert alice.unplanned_pct == round(100 * 4.5 / 14.5, 1)
    assert devs[TEAM_LOGIN].logged_hours == 21.5


def test_availability_and_visibility() -> None:
    devs, _ = _run(absences={"alice": {date(2026, 11, 17), date(2026, 11, 22)}})
    alice = devs["alice"]
    assert (alice.work_days, alice.absent_days, alice.avail_hours) == (10, 1, 54)  # Sunday not counted; 6h a day
    assert alice.visible_pct == round(100 * 14.5 / 54, 1)
    assert devs["bob"].avail_hours == 60 and devs[TEAM_LOGIN].avail_hours == 114
    assert alice.absences_known


def test_overrun_cycle_returns() -> None:
    alice = _run()[0]["alice"]
    # DM-1: 10h on 1 SP (6h) -> overrun; DM-2: 3h on 2 SP (12h)
    assert alice.done_logged_h == 13 and alice.done_estimate_h == 18
    assert alice.overrun_count == 1 and alice.overrun_pct == round(100 * 13 / 18, 1)
    assert alice.cycle_days_median == 4.0 and alice.returns_count == 1


def test_merge_requests_classified() -> None:
    devs, _ = _run()
    alice, bob = devs["alice"], devs["bob"]
    assert (alice.mr_count, alice.mr_plan, alice.mr_added) == (2, 1, 1)
    assert (bob.mr_count, bob.mr_no_task, bob.mr_not_in_sprint, bob.mr_foreign_repo) == (2, 1, 1, 1)


def test_findings_list() -> None:
    _, items = _run()
    kinds = sorted((i.assignee, i.kind, i.key) for i in items)
    assert ("bob", "mr_no_task", "!3") in kinds
    assert ("bob", "mr_not_in_sprint", "DM-9") in kinds
    assert ("bob", "worklog_out_of_sprint", "DM-9") in kinds
    assert ("alice", "worklog_other_project", "WML-5") in kinds
    assert ("bob", "dor", "DM-3") in kinds
    dor = next(i for i in items if i.kind == "dor")
    assert "7 SP" in dor.detail and "dmp" in dor.detail and "эпика" in dor.detail
    # DM-2 was added but is Critical: justified, so not a finding.
    assert not any(i.kind == "added_unjustified" for i in items)


def test_balance_pct() -> None:
    team = _run()[0][TEAM_LOGIN]
    assert team.sup_pct == round(100 * 3 / 10, 1)


def test_duty_task_is_its_own_bucket() -> None:
    report = {**REPORT, "issuesNotCompletedInCurrentSprint": [*REPORT["issuesNotCompletedInCurrentSprint"], _e("DM-50", "alice", None)],
              "issueKeysAddedDuringSprint": {"DM-2": True, "DM-50": True}}
    duty = _d("DM-50", "alice", labels=("dmp-sup", "dm-duty"), epic="", components=(),
              worklogs=(Worklog("2026-11-17", 2, "lead"), Worklog("2026-11-18", 1.5, "lead")))
    details = {**DETAILS, "DM-50": duty}
    m = compute_sprint_metrics(S, report, details, {4: S})
    items = enrich(m, window=WINDOW, details=details, period_issues=PERIOD, merge_requests=[],
                   absences=None, team=["alice", "bob"], own_groups=("sd-data-mining",), jira_url="https://jira")
    alice = {d.assignee: d for d in m.developers}["alice"]
    assert "DM-50" not in {i.key for i in m.issues}
    assert alice.added_count == 1 and alice.planned_count == 1  # duty task not counted as work
    assert alice.logged_duty_h == 3.5 and alice.logged_hours == 18
    assert alice.unplanned_pct == round(100 * 4.5 / 14.5, 1)  # duty not "unplanned"
    assert alice.sprint_avail_hours == 60 - 3.5
    assert not any(i.key == "DM-50" for i in items)


def test_covered_until_follows_the_daily() -> None:
    from datetime import datetime

    from virtual_dev.application.services.sprint_metrics_extra import covered_until

    wed = date(2026, 12, 2)
    assert covered_until(datetime(2026, 12, 2, 10)) == date(2026, 11, 30)  # before Wed daily: Mon
    assert covered_until(datetime(2026, 12, 2, 15)) == date(2026, 12, 1)  # after Wed daily: Tue
    assert covered_until(datetime(2026, 12, 3, 15)) == date(2026, 12, 1)  # Thu: no daily
    assert covered_until(datetime(2026, 12, 4, 15)) == date(2026, 12, 3)  # Fri logs Wed + Thu
    assert covered_until(datetime(2026, 12, 7, 15)) == date(2026, 12, 4)  # Mon logs Fri
    assert covered_until(datetime(2026, 12, 7, 9)) == date(2026, 12, 3)  # Mon morning: Fri's daily
    assert wed.weekday() == 2


def test_visibility_counts_only_days_already_logged() -> None:
    m = compute_sprint_metrics(S, REPORT, DETAILS, {4: S})
    enrich(
        m, window=WINDOW, details=DETAILS, period_issues=PERIOD, merge_requests=MRS,
        absences={}, team=["alice", "bob"], own_groups=("sd-data-mining",),
        jira_url="https://jira", covered_end=date(2026, 11, 18),
    )
    alice = next(d for d in m.developers if d.assignee == "alice")
    assert (alice.work_days, alice.covered_days, alice.avail_hours) == (10, 3, 60)  # capacity: whole sprint
    # worklogs dated 17, 18, 19 are the work of 16, 17, 18 (logged on the next daily)
    assert alice.logged_covered_h == 13 and alice.visible_pct == round(100 * 13 / 18, 1)
    assert alice.logged_days == 3  # worked on 16, 17, 18
    assert alice.covered_avail_h == 18


def test_worklog_belongs_to_the_previous_working_day() -> None:
    from virtual_dev.application.services.sprint_metrics_extra import worked_day

    assert worked_day("2026-12-01") == "2026-11-30"  # Tue daily logs Monday
    assert worked_day("2026-12-04") == "2026-12-03"  # Fri daily logs Wed+Thu, counted on Thu
    assert worked_day("2026-11-30") == "2026-11-27"  # Mon daily logs Friday (previous sprint)
    assert worked_day("2027-01-11") == "2026-12-30"  # first daily after the holidays


def test_personal_hours_norm() -> None:
    m = compute_sprint_metrics(S, REPORT, DETAILS, {4: S})
    enrich(
        m, window=WINDOW, details=DETAILS, period_issues=PERIOD, merge_requests=MRS,
        absences={}, team=["alice", "bob"], own_groups=("sd-data-mining",),
        jira_url="https://jira", hours_per_day_by_login={"bob": 4.0},
    )
    devs = {d.assignee: d for d in m.developers}
    assert devs["alice"].avail_hours == 60 and devs["bob"].avail_hours == 40


def test_hours_norms_setting() -> None:
    from virtual_dev.infrastructure.container import _hours_norms

    assert _hours_norms("g.golovin=4, x.y=5.5, broken, =3") == {"g.golovin": 4.0, "x.y": 5.5}


def test_added_without_urgency_counts_even_if_taken_out() -> None:
    report = {**REPORT, "puntedIssues": [_e("DM-4", "bob", 1)],
              "issueKeysAddedDuringSprint": {"DM-2": True, "DM-4": True}}
    details = {**DETAILS, "DM-4": _d("DM-4", "bob")}
    m = compute_sprint_metrics(S, report, details, {4: S})
    items = enrich(
        m, window=WINDOW, details=details, period_issues=PERIOD, merge_requests=MRS,
        absences=None, team=["alice", "bob"], own_groups=("sd-data-mining", "sd-bots"), jira_url="https://jira",
    )
    assert [i.key for i in items if i.kind == "added_unjustified"] == ["DM-4"]
    assert next(d for d in m.developers if d.assignee == "bob").added_unjustified == 1


def test_open_mr_without_task_lives_in_one_place() -> None:
    mrs = [
        MergeRequestInfo("bob", "sd-data-mining/rainbow", 6, "fresh", "x", "", "2026-11-20T10:00:00Z", "opened", "u6"),
        MergeRequestInfo("bob", "sd-data-mining/rainbow", 7, "draft", "x", "", "2026-11-20T10:00:00Z", "opened", "u7", draft=True),
        MergeRequestInfo("bob", "sd-data-mining/rainbow", 8, "old", "x", "", "2026-09-01T10:00:00Z", "opened", "u8"),
    ]
    m = compute_sprint_metrics(S, REPORT, DETAILS, {4: S})
    items = enrich(m, window=WINDOW, details=DETAILS, period_issues=PERIOD, merge_requests=mrs,
                   absences=None, team=["alice", "bob"], own_groups=("sd-data-mining",), jira_url="https://jira")
    assert [i.key for i in items if i.kind == "mr_no_task"] == ["!6"]

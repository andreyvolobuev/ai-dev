"""Plan/fact classification of a sprint report into per-developer rows."""

from __future__ import annotations

from datetime import UTC, datetime

from virtual_dev.application.services.sprint_metrics import (
    TEAM_LOGIN,
    IssueDetail,
    SprintRef,
    compute_sprint_metrics,
)


def _dt(day: int) -> datetime:
    return datetime(2026, 11, day, tzinfo=UTC)


S3 = SprintRef(id=3, name="26 Q4 S3 (02.11 - 15.11)", state="closed", start=_dt(2))
S4 = SprintRef(id=4, name="26 Q4 S4 (16.11 - 29.11)", state="closed", start=_dt(16))
HELPER = SprintRef(id=99, name="Challenge tasks", state="closed", start=_dt(1))
TEAM = {3: S3, 4: S4}


def _entry(key: str, who: str | None, sp: float | None, sp_now: float | None = None) -> dict:
    def stat(v: float | None) -> dict:
        return {"statFieldId": "customfield_10080",
                "statFieldValue": {} if v is None else {"value": v}}
    return {
        "key": key,
        "assignee": who,
        "assigneeName": who.upper() if who else None,
        "estimateStatistic": stat(sp),
        "currentEstimateStatistic": stat(sp if sp_now is None else sp_now),
    }


def _report() -> dict:
    return {
        "completedIssues": [
            _entry("DM-1", "alice", 3),        # planned, new, done, goal
            _entry("DM-2", "alice", 2),        # planned, carried, done
            _entry("DM-5", "alice", None, 1),  # added, done, no estimate at add
        ],
        "issuesNotCompletedInCurrentSprint": [
            _entry("DM-3", "alice", 5),        # planned, carried, not done, goal
            _entry("DM-4", "bob", 1),          # planned, new, not done
        ],
        "puntedIssues": [_entry("DM-6", None, 2)],  # planned, removed, unassigned
        "issuesCompletedInAnotherSprint": [],
        "issueKeysAddedDuringSprint": {"DM-5": True},
    }


def _details() -> dict[str, IssueDetail]:
    return {
        "DM-1": IssueDetail("DM-1", ("sprint-goal", "dmp-bus"), (4,)),
        "DM-2": IssueDetail("DM-2", ("dmp-sup",), (3, 4)),
        "DM-3": IssueDetail("DM-3", ("sprint-goal", "dmp-tech"), (3, 4)),
        # Helper sprint before S4 must NOT make it "carried".
        "DM-4": IssueDetail("DM-4", (), (99, 4)),
        "DM-5": IssueDetail("DM-5", ("dmp-sup",), (4,)),
        "DM-6": IssueDetail("DM-6", (), (4,)),
    }


def _by_login(result) -> dict:
    return {d.assignee: d for d in result.developers}


def test_planned_new_carried_added() -> None:
    devs = _by_login(compute_sprint_metrics(S4, _report(), _details(), TEAM))
    alice = devs["alice"]
    assert (alice.planned_count, alice.planned_sp) == (3, 10.0)
    assert (alice.planned_new_count, alice.planned_new_sp) == (1, 3.0)
    assert (alice.planned_carried_count, alice.planned_carried_sp) == (2, 7.0)
    assert (alice.added_count, alice.added_sp) == (1, 1.0)  # estimated after it came in
    bob = devs["bob"]
    assert bob.planned_new_count == 1 and bob.planned_carried_count == 0


def test_done_split_and_plan_pct() -> None:
    alice = _by_login(compute_sprint_metrics(S4, _report(), _details(), TEAM))["alice"]
    assert (alice.done_count, alice.done_sp) == (3, 6.0)
    assert (alice.done_planned_count, alice.done_planned_sp) == (2, 5.0)
    assert alice.done_added_count == 1
    assert alice.done_without_estimate == 1
    assert (alice.not_done_count, alice.not_done_sp) == (1, 5.0)
    assert alice.plan_done_pct == 50.0
    assert alice.estimate_change_sp == 0.0


def test_sprint_goal() -> None:
    alice = _by_login(compute_sprint_metrics(S4, _report(), _details(), TEAM))["alice"]
    assert alice.worked_on_goal is True
    assert (alice.goal_done_count, alice.goal_count) == (1, 2)
    assert alice.goal_all_done is False
    bob = _by_login(compute_sprint_metrics(S4, _report(), _details(), TEAM))["bob"]
    assert bob.worked_on_goal is False and bob.goal_all_done is None


def test_kind_balance_excludes_removed() -> None:
    alice = _by_login(compute_sprint_metrics(S4, _report(), _details(), TEAM))["alice"]
    assert (alice.bus_sp, alice.tech_sp, alice.sup_sp, alice.other_sp) == (3.0, 5.0, 3.0, 0.0)


def test_removed_unassigned_and_team_row() -> None:
    result = compute_sprint_metrics(S4, _report(), _details(), TEAM)
    devs = _by_login(result)
    assert devs["-"].removed_count == 1 and devs["-"].removed_sp == 2.0
    team = result.developers[-1]
    assert team.assignee == TEAM_LOGIN
    assert (team.planned_count, team.planned_sp) == (5, 13.0)
    assert team.done_sp == 6.0 and team.not_done_sp == 6.0 and team.removed_sp == 2.0
    # Unassigned goes last before the team row.
    assert result.developers[-2].assignee == "-"


def test_issue_outcomes_for_drilldown() -> None:
    issues = {i.key: i for i in compute_sprint_metrics(S4, _report(), _details(), TEAM).issues}
    assert issues["DM-2"].carried and issues["DM-2"].sprints_count == 2
    assert issues["DM-5"].planned is False and issues["DM-5"].outcome == "done"
    assert issues["DM-6"].outcome == "removed"


def test_closed_before_start_is_not_in_the_plan() -> None:
    rep = _report()
    rep["issuesCompletedInAnotherSprint"] = [_entry("DM-7", "alice", 3)]
    det = {**_details(), "DM-7": IssueDetail("DM-7", ("dmp-bus",), (4,))}
    alice = _by_login(compute_sprint_metrics(S4, rep, det, TEAM))["alice"]
    assert (alice.planned_count, alice.planned_sp) == (3, 10.0)  # DM-7 left out


def test_duty_shift_task_crossing_sprints_is_left_out() -> None:
    report = _report()
    # The shift runs Friday to Friday: carried over from S3 and not done at the end of S4.
    report["issuesNotCompletedInCurrentSprint"].append(_entry("DM-4091", "alice", None))
    details = {**_details(), "DM-4091": IssueDetail("DM-4091", ("dm-duty",), (3, 4))}
    result = compute_sprint_metrics(S4, report, details, TEAM)
    assert all(i.key != "DM-4091" for i in result.issues)  # not punted, not carried, not in scope or DoR
    plain = compute_sprint_metrics(S4, _report(), _details(), TEAM)
    assert _by_login(result)["alice"].not_done_count == _by_login(plain)["alice"].not_done_count

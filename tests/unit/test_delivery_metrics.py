from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

from virtual_dev.application.services import duty_metrics
from virtual_dev.application.services.delivery_metrics import (
    backlog_depth,
    bugs,
    burndown_evenness,
    debt_backlog,
    punted_by_status,
    status_at,
)
from virtual_dev.application.services.process_metrics import (
    ReviewInfo,
    review_from_notes,
    review_stats,
)
from virtual_dev.application.services.sprint_metrics import IssueDetail, IssueOutcome

MSK = timezone(timedelta(hours=3))


def _o(key: str, *, planned: bool = True, outcome: str = "done", sp: float = 2.0, status: str = "Done") -> IssueOutcome:
    return IssueOutcome(
        key=key, summary=key, status=status, assignee="x", assignee_name="x", sp_initial=sp,
        sp_current=sp, planned=planned, carried=False, outcome=outcome, sprint_goal=False,
        kind="bus", sprints_count=1,
    )


# ------------------------------------------------------------ status at a moment
def test_status_at_uses_changelog() -> None:
    d = IssueDetail(key="DM-1", status="Done", status_changes=(
        ("2026-12-01T10:00:00.000+0300", "Open", "In Progress"),
        ("2026-12-05T10:00:00.000+0300", "In Progress", "In Review"),
        ("2026-12-20T10:00:00.000+0300", "In Review", "Done"),
    ))
    assert status_at(d, datetime(2026, 11, 30, tzinfo=MSK)) == "Open"
    assert status_at(d, datetime(2026, 12, 13, tzinfo=MSK)) == "In Review"
    assert status_at(d, datetime(2026, 12, 21, tzinfo=MSK)) == "Done"


def test_punted_grouped_by_status_at_sprint_end() -> None:
    details = {
        "DM-1": IssueDetail(key="DM-1", status="Done",
                            status_changes=(("2026-12-02T10:00:00.000+0300", "Open", "In Review"),
                                            ("2026-12-20T10:00:00.000+0300", "In Review", "Done"))),
        "DM-2": IssueDetail(key="DM-2", status="Open"),
    }
    outs = [_o("DM-1", outcome="not_done", sp=3), _o("DM-2", outcome="removed", sp=1),
            _o("DM-3", outcome="done"), _o("DM-4", planned=False, outcome="not_done")]
    r = punted_by_status(outs, details, at=datetime(2026, 12, 13, tzinfo=MSK), jira_url="j")
    assert r["count"] == 2 and r["sp"] == 4
    assert [x["status"] for x in r["by_status"]] == ["To Do", "Review"]


# ------------------------------------------------------------ evenness
def test_evenness_max_day_share_of_plan() -> None:
    first, last = date(2026, 11, 30), date(2026, 12, 11)
    details = {
        "A": IssueDetail(key="A", resolved=datetime(2026, 12, 11, 15, tzinfo=MSK)),
        "B": IssueDetail(key="B", resolved=datetime(2026, 12, 11, 16, tzinfo=MSK)),
        # Saturday -> counts for Monday
        "C": IssueDetail(key="C", resolved=datetime(2026, 12, 5, 12, tzinfo=MSK)),
    }
    outs = [_o("A", sp=4), _o("B", sp=2), _o("C", sp=1), _o("D", outcome="not_done")]
    r = burndown_evenness(outs, details, planned_sp=20, first=first, last=last)
    assert r["max_pct"] == 30.0 and r["max_day"] == "2026-12-11"
    monday = next(d for d in r["days"] if d["day"] == "2026-12-07")
    assert monday["sp"] == 1
    assert r["over_norm_days"] == 1


def test_evenness_without_plan_is_unknown() -> None:
    r = burndown_evenness([], {}, planned_sp=0, first=date(2026, 12, 1), last=date(2026, 12, 2))
    assert r["max_pct"] is None


# ------------------------------------------------------------ bugs
def test_bugs_prod_and_qa() -> None:
    start = datetime(2026, 11, 30, tzinfo=MSK)
    end = datetime(2026, 12, 14, tzinfo=MSK)
    found = {
        "DM-1": IssueDetail(key="DM-1", priority="Critical", labels=("dm-prod-bug",), story_points=1,
                            created=datetime(2026, 12, 1, 10, tzinfo=MSK),
                            resolved=datetime(2026, 12, 2, 10, tzinfo=MSK)),
        "BOTS-1": IssueDetail(key="BOTS-1", priority="Major", issuetype="Ошибка",
                              created=datetime(2026, 12, 3, 10, tzinfo=MSK)),
        "DM-2": IssueDetail(key="DM-2", priority="Major", issuetype="Ошибка", labels=("dm-qa-bug",),
                            created=datetime(2026, 12, 3, 10, tzinfo=MSK)),
        "DM-3": IssueDetail(key="DM-3", priority="Critical", labels=("dmp-sup",),
                            created=datetime(2026, 12, 3, 10, tzinfo=MSK)),
    }
    r = bugs(found, start=start, end=end, now=end, jira_url="j")
    assert r["prod"] == 2 and r["prod_urgent"] == 1 and r["qa"] == 1
    # Fix time counts only bugs fixed in the sprint; BOTS-1 is open and stays out of it.
    assert r["closed"] == 1 and r["fix_wd_median"] == 1.0 and (r["fix_n"], r["fix_open"]) == (1, 1)
    assert r["open"] == 1 and r["open_list"][0]["key"] == "BOTS-1"
    assert {x["key"]: x["where"] for x in r["list"]} == {"DM-1": "прод", "BOTS-1": "прод", "DM-2": "QA"}


# ------------------------------------------------------------ backlog
def test_backlog_depth() -> None:
    ready = {"A": IssueDetail(key="A", story_points=10, components=("Rainbow",)),
             "B": IssueDetail(key="B", story_points=5, labels=("dm-duty",))}
    r = backlog_depth(ready, [100, 10, 20, 30])
    assert r["ready_sp"] == 10 and r["velocity_avg3"] == 20 and r["depth"] == 0.5


def test_debt_backlog_at_date() -> None:
    raw = [
        {"key": "1", "fields": {"labels": ["dmp-tech"], "created": "2026-11-01T00:00:00.000+0000",
                                "resolutiondate": None}},
        {"key": "2", "fields": {"labels": ["dmp-tech"], "created": "2026-11-21T00:00:00.000+0000",
                                "resolutiondate": "2026-11-25T00:00:00.000+0000"}},
        {"key": "3", "fields": {"labels": ["dmp-sup"], "created": "2026-12-05T00:00:00.000+0000",
                                "resolutiondate": None}},
    ]
    r = debt_backlog(raw, datetime(2026, 11, 22, tzinfo=UTC))
    assert r["tech_open"] == 2 and r["sup_open"] == 0
    assert r["tech_age_median"] == 11.0
    # Flow over the sprint and support due dates.
    raw += [
        {"key": "4", "fields": {"labels": ["dmp-sup"], "created": "2026-11-17T00:00:00.000+0000",
                                "resolutiondate": None, "duedate": "2026-11-20", "summary": "s4"}},
        {"key": "5", "fields": {"labels": ["dmp-sup"], "created": "2026-11-17T00:00:00.000+0000",
                                "resolutiondate": "2026-11-19T10:00:00.000+0000", "duedate": "2026-11-20"}},
    ]
    r = debt_backlog(raw, datetime(2026, 11, 22, tzinfo=UTC), datetime(2026, 11, 16, tzinfo=UTC), "j")
    assert (r["tech_in"], r["tech_out"], r["sup_in"], r["sup_out"]) == (1, 0, 2, 1)
    assert r["sup_overdue"] == 1 and r["sup_overdue_list"][0]["url"] == "j/browse/4"
    assert r["sup_in_time_pct"] == 100.0


# ------------------------------------------------------------ review: drafts
def test_draft_mr_does_not_wait_for_review() -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    base = dict(author="a", repo="sd-data-mining/x", url="u", state="opened",
                created_at="2026-12-01T10:00:00Z")
    draft = ReviewInfo(iid=1, title="Draft: wip", **base)
    flag = ReviewInfo(iid=2, title="feature", draft=True, **base)
    ready = review_from_notes(ReviewInfo(iid=3, title="feature", **base), [
        {"notes": [{"system": True, "body": "marked this merge request as **ready**",
                    "author": {"username": "a"}, "created_at": "2026-12-09T12:00:00Z"}]},
    ])
    plain = ReviewInfo(iid=4, title="feature", **base)
    r = review_stats([draft, flag, ready, plain], now=now)
    waiting = r["lists"]["waiting"]
    assert [w["url"] for w in waiting] == ["u"]  # only the plain one
    assert len(waiting) == 1
    assert ready.ready_at.startswith("2026-12-09")


# ------------------------------------------------------------ mattermost
def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def test_work_hours_between() -> None:
    fri = datetime(2026, 12, 4, 18, tzinfo=MSK)
    mon = datetime(2026, 12, 7, 11, tzinfo=MSK)
    assert duty_metrics.work_hours_between(fri, mon) == 2.0


def test_request_stats() -> None:
    t0 = datetime(2026, 12, 1, 11, tzinfo=MSK)
    posts = {
        "r1": {"id": "r1", "user_id": "ext", "create_at": _ms(t0), "message": "help DM"},
        "a1": {"id": "a1", "root_id": "r1", "user_id": "dev", "create_at": _ms(t0 + timedelta(hours=1)),
               "message": "завёл DM-123"},
        "r2": {"id": "r2", "user_id": "ext", "create_at": _ms(t0 + timedelta(minutes=5)), "message": "q2",
               "metadata": {"reactions": [{"user_id": "dev", "emoji_name": "eyes",
                                           "create_at": _ms(t0 + timedelta(hours=7))}]}},
        "r3": {"id": "r3", "user_id": "dev", "create_at": _ms(t0), "message": "ours"},
        "j": {"id": "j", "user_id": "ext", "create_at": _ms(t0), "message": "", "type": "system_join_channel"},
    }
    r = duty_metrics.request_stats(
        {"team-data-mining": posts}, start=t0 - timedelta(days=1), end=t0 + timedelta(days=1), now=t0 + timedelta(days=1),
        team_ids={"dev"}, bot_ids=set(), usernames={"ext": "e.x"}, base_url="https://mm", team_name="t",
    )
    # Emoji is not an answer to the customer: r2 stays unanswered.
    assert r["total"] == 2 and r["in_time"] == 1 and r["answered"] == 1 and r["with_task"] == 1
    assert r["late_list"][0]["url"] == "https://mm/t/pl/r2" and r["late_list"][0]["answer_wh"] is None


def test_alert_stats_reaction_and_status() -> None:
    t0 = datetime(2026, 12, 1, 11, tzinfo=MSK)  # working hours
    night = datetime(2026, 12, 1, 23, tzinfo=MSK)
    posts = {
        "a": {"id": "a", "user_id": "bot", "create_at": _ms(t0), "message": "NEW: x",
              "metadata": {"reactions": [{"user_id": "dev", "emoji_name": "white_check_mark",
                                          "create_at": _ms(t0 + timedelta(hours=1))}]}},
        "b": {"id": "b", "user_id": "bot", "create_at": _ms(night), "message": "NEW: y"},
        "c": {"id": "c", "user_id": "bot", "create_at": _ms(night), "message": "NEW: z",
              "metadata": {"reactions": [{"user_id": "bot", "emoji_name": "white_check_mark",
                                          "create_at": _ms(night)}]}},
    }
    now = datetime(2026, 12, 14, tzinfo=MSK)
    r = duty_metrics.alert_stats(
        {"data-mining-alerts": posts}, start=t0 - timedelta(hours=1), end=now, now=now,
        bot_ids={"bot"}, usernames={}, base_url="https://mm", team_name="t",
    )
    assert r["total"] == 3 and r["in_time"] == 1
    assert r["no_status"] == 2 and r["stale"] == 2
    assert duty_metrics.open_alerts(posts, bot_ids={"bot"}) == 2


# ------------------------------------------------------------ 0 SP work
def test_dor_flags_missing_estimate_except_analytics_and_qa() -> None:
    from virtual_dev.application.services.sprint_metrics_extra import _dor_problems

    dev = IssueDetail(key="DM-1", labels=("dmp-bus",), project="DM", epic="DM-9", components=("Rainbow",))
    qa = IssueDetail(key="DM-2", labels=("dmp-bus", "dm-qa"), project="DM", epic="DM-9", components=("Rainbow",))
    assert _dor_problems(dev, _o("DM-1", sp=0)) == ["нет оценки"]
    assert _dor_problems(qa, _o("DM-2", sp=0)) == []
    assert _dor_problems(dev, _o("DM-1", sp=2)) == []


def test_zero_sp_plan_counts_tasks() -> None:
    from virtual_dev.application.services.sprint_metrics_collector import zero_sp_plan

    details = {k: IssueDetail(key=k, labels=lb) for k, lb in
               {"A": ("analytics",), "Q": ("dm-qa",), "D": ("dmp-bus",), "X": ("dm-duty",)}.items()}
    outs = [_o("A"), _o("Q", outcome="not_done"), _o("D"), _o("X")]
    r = zero_sp_plan(outs, details, "j")
    assert r["planned"] == 2 and r["done"] == 1 and r["open_list"][0]["key"] == "Q"


def test_poker_big_spread_uses_last_result() -> None:
    t0 = datetime(2026, 12, 2, 12, tzinfo=MSK)
    res = "Все оценки получены. Результаты:\n```\n@a.kuchin {} @d.gorbunov 2 @m.stepanov {}\n```"
    posts = {
        "r1": {"id": "r1", "create_at": _ms(t0), "message": "[DM-3933](https://jira/browse/DM-3933) @x"},
        "p1": {"id": "p1", "root_id": "r1", "create_at": _ms(t0 + timedelta(hours=1)), "message": res.format(0.5, 3)},
        "r2": {"id": "r2", "create_at": _ms(t0), "message": "[DM-1](x)"},
        "p2": {"id": "p2", "root_id": "r2", "create_at": _ms(t0 + timedelta(hours=1)), "message": res.format(0, 3)},
        "p3": {"id": "p3", "root_id": "r2", "create_at": _ms(t0 + timedelta(hours=2)), "message": res.format(1, 2)},
    }
    r = duty_metrics.poker_stats(posts, start=t0 - timedelta(days=1), end=t0 + timedelta(days=1),
                                 base_url="https://mm", team_name="t", jira_url="j")
    assert r["rounds"] == 2 and r["big_spread"] == 1
    assert r["list"][0]["key"] == "DM-3933" and r["list"][0]["ratio"] == 6.0


def test_estimate_accuracy() -> None:
    from virtual_dev.application.services.delivery_metrics import estimate_accuracy
    from virtual_dev.application.services.sprint_metrics import Worklog

    det = {
        "A": IssueDetail(key="A", worklogs=(Worklog(day="2026-12-01", hours=12),)),  # 2 SP fact, est 2
        "B": IssueDetail(key="B", worklogs=(Worklog(day="2026-12-01", hours=30),)),  # 5 SP fact, est 2
        "C": IssueDetail(key="C"),  # no hours
        "Q": IssueDetail(key="Q", labels=("dm-qa",), worklogs=(Worklog(day="2026-12-01", hours=6),)),
    }
    r = estimate_accuracy([_o("A"), _o("B"), _o("C"), _o("Q")], det, hours_per_sp=6, jira_url="j")
    assert r["closed"] == 2 and r["accurate"] == 1 and r["no_hours"] == 1
    assert r["list"][0]["key"] == "B" and r["list"][0]["ratio"] == 2.5


def test_backlog_depth_skips_old_estimates() -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    ready = {"A": IssueDetail(key="A", story_points=10, sp_set_at=now - timedelta(days=10)),
             "B": IssueDetail(key="B", story_points=30, sp_set_at=now - timedelta(days=200))}
    r = backlog_depth(ready, [10, 10, 10], now)
    assert r["ready_sp"] == 10 and r["stale_estimates"] == 1 and r["depth"] == 1.0


def test_estimate_accuracy_small_tasks() -> None:
    from virtual_dev.application.services.delivery_metrics import estimate_accuracy
    from virtual_dev.application.services.sprint_metrics import Worklog

    det = {"S": IssueDetail(key="S", worklogs=(Worklog(day="2026-12-01", hours=0.6),)),  # 0.5 SP in 36 min
           "M": IssueDetail(key="M", worklogs=(Worklog(day="2026-12-01", hours=1),))}  # 2 SP in 1 h
    r = estimate_accuracy([_o("S", sp=0.5), _o("M", sp=2)], det, hours_per_sp=6, jira_url="j")
    assert r["accurate"] == 1 and r["list"][0]["key"] == "M"


def test_flow_times() -> None:
    from virtual_dev.application.services.delivery_metrics import flow_times

    start = datetime(2026, 11, 30, 9, tzinfo=UTC)  # Monday
    end = datetime(2026, 12, 12, 9, tzinfo=UTC)
    d = IssueDetail(key="A", status="Done", created=datetime(2026, 11, 20, tzinfo=UTC), status_changes=(
        ("2026-11-30T09:00:00.000+0000", "To Do", "In Progress"),
        ("2026-12-02T09:00:00.000+0000", "In Progress", "In Review"),
        ("2026-12-03T09:00:00.000+0000", "In Review", "Done"),
    ))
    b = IssueDetail(key="B", status="In Progress", created=datetime(2026, 11, 25, tzinfo=UTC),
                    status_changes=(("2026-12-01T09:00:00.000+0000", "To Do", "In Progress"),))
    r = flow_times([_o("A"), _o("B", outcome="not_done")], {"A": d, "B": b},
                   start=start, end=end, now=datetime(2026, 12, 4, 9, tzinfo=UTC))
    # WIP at the end of 30.11 - 04.12: 1, 2, 2, 1, 1 -> 1.4 a day for the one developer.
    assert r["status_p85"]["Review"] == 1.0 and r["wip_per_person"] == 1.4
    # B is in work since 01.12 09:00: 3 working days by 04.12 09:00, from In Progress, not creation.
    assert r["open_age_median"] == 3.0 and r["open_age_n"] == 1
    # A, closed: the whole In Progress time counts even before the sprint started.
    a = IssueDetail(key="A", status="Done", created=datetime(2026, 11, 20, tzinfo=UTC),
                    resolved=datetime(2026, 12, 3, 9, tzinfo=UTC), status_changes=(
        ("2026-11-26T09:00:00.000+0000", "To Do", "In Progress"),
        ("2026-12-03T09:00:00.000+0000", "In Progress", "Done"),
    ))
    r = flow_times([_o("A")], {"A": a}, start=start, end=end, now=datetime(2026, 12, 4, 9, tzinfo=UTC))
    assert r["status_p85"]["In Progress"] == 5.0
    # Cycle time: first In Progress -> Done; 1 SP is a small issue.
    assert (r["cycle_p50"], r["cycle_p85"], r["cycle_small_p85"], r["cycle_big_p85"]) == (5.0, 5.0, 5.0, None)
    assert r["no_return_pct"] == 100.0 and r["wait_pct"] == 0.0
    # A day in Waiting For Response inside the cycle is counted as waiting.
    w = IssueDetail(key="W", status="Done", created=datetime(2026, 11, 20, tzinfo=UTC),
                    resolved=datetime(2026, 12, 3, 9, tzinfo=UTC), status_changes=(
        ("2026-11-30T09:00:00.000+0000", "To Do", "In Progress"),
        ("2026-12-01T09:00:00.000+0000", "In Progress", "Waiting For Response"),
        ("2026-12-02T09:00:00.000+0000", "Waiting For Response", "In Progress"),
        ("2026-12-03T09:00:00.000+0000", "In Progress", "Done"),
    ))
    r = flow_times([_o("W")], {"W": w}, start=start, end=end, now=datetime(2026, 12, 4, 9, tzinfo=UTC))
    assert r["wait_pct"] == 33.3


def test_fmt_wh_and_not_code_files() -> None:
    from virtual_dev.adapters.vcs.gitlab_activity import _NOT_CODE_RE
    from virtual_dev.application.services.duty_metrics import fmt_wh

    assert fmt_wh(4.02) == "4 ч 01 мин" and fmt_wh(0.5) == "0 ч 30 мин" and fmt_wh(None) == ""
    for path in ("poetry.lock", "web/package-lock.json", "go.sum", "uv.lock", "api/x_pb2.py",
                 "svc/x.pb.go", "src/generated/models.py", "app/migrations/0001_init.py",
                 "migrations/versions/abc.py", "alembic/versions/0021.py"):
        assert _NOT_CODE_RE.search(path), path
    assert not _NOT_CODE_RE.search("src/parser/lockout.py")


def test_bugs_open_at_the_sprint_end() -> None:
    start = datetime(2026, 11, 16, tzinfo=UTC)
    end = datetime(2026, 11, 30, tzinfo=UTC)
    found = {"DM-1": IssueDetail(key="DM-1", issuetype="Ошибка", created=datetime(2026, 11, 1, tzinfo=UTC),
                                 resolved=datetime(2026, 12, 3, tzinfo=UTC))}
    r = bugs(found, start=start, end=end, now=datetime(2026, 12, 6, tzinfo=UTC), jira_url="j")
    assert r["open"] == 1  # still open on 30.11, closed later
    assert r["open_list"][0]["in_sprint"] == "нет"
    found["DM-1"] = IssueDetail(key="DM-1", issuetype="Ошибка", created=datetime(2026, 11, 1, tzinfo=UTC),
                                sprint_ids=(7, 8))
    r = bugs(found, start=start, end=end, now=datetime(2026, 11, 20, tzinfo=UTC), jira_url="j", sprint_id=8)
    assert r["open_list"][0]["in_sprint"] == "да"


def test_next_sprint_sp() -> None:
    from virtual_dev.presentation.web.flow_metrics import next_sprint_sp

    def sprint(sp_a: float, absent_a: int = 0, with_b: bool = True) -> list[dict]:
        devs = [{"assignee": "*", "work_days": 10, "done_sp": sp_a + 1},
                {"assignee": "a", "work_days": 10, "absent_days": absent_a, "done_sp": sp_a}]
        if with_b:
            devs.append({"assignee": "b", "work_days": 10, "done_sp": 1.0})
        devs.append({"assignee": "z", "work_days": 10, "done_sp": 0.0})
        return devs

    closed = [sprint(5.0), sprint(2.5, absent_a=5), sprint(5.0, with_b=False)]
    # a: 12.5 SP over 25 days -> 0.5 SP a day; b: 2 SP over 30 days
    rec = next_sprint_sp(closed, {"work_days": 10, "absent": {"a": 2}})
    assert rec == {"a": 4.5, "b": 1.0}  # a: 0.5 x 8 = 4 + 0.5; b: 2/30 x 10 = 0.67 + 0.5 -> 1.0
    assert next_sprint_sp(closed, {"work_days": 10, "absent": {}})["a"] == 6.0  # 5 + 1
    assert next_sprint_sp(closed, None) == {}


def test_challenge_backlog_burns_down() -> None:
    from virtual_dev.application.services.delivery_metrics import challenge_backlog, quarter_label
    from virtual_dev.presentation.web.flow_metrics import balance_row, challenge_row

    assert quarter_label("26 Q4 S5 (30.11 - 13.12)") == "plan-26q4" and quarter_label("Challenge tasks") is None
    sprints = [{"name": "26 Q4 S1", "activatedDate": "2026-10-05T11:50:00.000+03:00"},
               {"name": "26 Q3 S7", "activatedDate": "2026-09-21T11:50:00.000+03:00"}]

    def issue(created: str, resolved: str | None = None, labels: tuple = ("dmp-bus", "plan-26q4")) -> dict:
        return {"fields": {"labels": list(labels), "created": created, "resolutiondate": resolved}}

    raw = [issue("2026-09-30T10:00:00.000+03:00") for _ in range(8)]
    raw += [issue("2026-09-30T10:00:00.000+03:00", "2026-10-20T10:00:00.000+03:00") for _ in range(2)]
    raw += [issue("2026-11-01T10:00:00.000+03:00")]  # added mid-quarter
    raw += [issue("2026-09-30T10:00:00.000+03:00", labels=("dmp-tech", "plan-26q4"))]
    at = datetime(2026, 11, 16, tzinfo=UTC)
    ch = challenge_backlog(raw, sprint={"name": "26 Q4 S4"}, sprints=sprints, at=at)
    assert ch is not None and ch["start"] == 10 and ch["open"] == 9 and ch["added"] == 1
    assert 4 < ch["expected"] < 6  # about half the quarter is left
    assert challenge_row(ch)["status"] == 2  # 9 open, line says about 5
    none = challenge_backlog([], sprint={"name": "26 Q4 S4"}, sprints=sprints, at=at)
    assert none is not None and none["open"] is None and challenge_row(none)["norm_note"] == "нет метки plan-26q4"
    b = balance_row({"bus_pct": 18.0, "sup_pct": 33.9, "tech_pct": 45.1})
    assert b["value"] == "18 / 34 / 45" and b["status"] == 2


def test_full_dor_as_in_structure_925() -> None:
    from virtual_dev.adapters.task_tracker.jira_sprint_reports import dor_text_flags
    from virtual_dev.application.services.sprint_metrics_extra import _dor_problems

    base = dict(project="DM", epic="DM-9", components=("Rainbow",), customer="@g.golovin")
    ok = IssueDetail(key="DM-1", labels=("dmp-bus",), dor_text=dor_text_flags("h3. DoD\n..."), **base)
    assert _dor_problems(ok, _o("DM-1", sp=2), full=True) == []
    bare = IssueDetail(key="DM-2", labels=("dmp-sup", "dm-data"), issuetype="Ошибка",
                       project="DM", epic="DM-9", components=("Rainbow",), customer="-")
    assert _dor_problems(bare, _o("DM-2", sp=2), full=True) == [
        "нет заказчика", "нет DoD", "нет раздела «Что сломалось»",
        "нет разделов «Источник» и «Данные»", "нет срока (Due Date)"]
    assert _dor_problems(bare, _o("DM-2", sp=2)) == []  # the short DoR before the full one starts
    alert = IssueDetail(key="DM-3", labels=("dmp-sup", "dm-alert"), dor_text=("dod",), **base)
    assert _dor_problems(alert, _o("DM-3", sp=1), full=True) == []
    # BOTS: no customer, epic or component - only what does not depend on the project.
    bots = IssueDetail(key="BOTS-1", labels=("dmp-bus",), project="BOTS",
                       dor_text=dor_text_flags("Как поймём, что готово: ..."))
    assert _dor_problems(bots, _o("BOTS-1", sp=2), full=True) == []


def test_mr_hygiene_old_or_closed_task() -> None:
    from virtual_dev.application.services.delivery_metrics import mr_hygiene
    from virtual_dev.application.services.sprint_metrics import MergeRequestInfo

    now = datetime(2026, 12, 15, 12, tzinfo=MSK)

    def mr(iid: int, title: str, days: int, branch: str = "") -> MergeRequestInfo:
        at = (now - timedelta(days=days)).isoformat()
        return MergeRequestInfo(author="a", repo="sd-data-mining/x", iid=iid, title=title, source_branch=branch,
                                description="", created_at=at, state="opened", url=f"u{iid}", updated_at=at)

    mrs = [mr(1, "[DM-1] fresh", 3), mr(2, "[DM-2] done task", 3), mr(3, "old no task", 40),
           mr(4, "fresh", 2, branch="dm-4-x")]
    rows = mr_hygiene(mrs, {"DM-1": False, "DM-2": True, "DM-4": False}, now=now, stale_days=30)
    assert [r["url"] for r in rows] == ["u3", "u2"]
    assert rows[0]["why"] == "без задачи, старше 30 дн." and rows[1]["why"] == "задача закрыта"


def test_evenness_counts_the_closing_monday() -> None:
    # The sprint ends on Sunday 13.12 and is closed on Monday 14.12 after the last daily.
    first, last = date(2026, 11, 30), date(2026, 12, 13)
    details = {"A": IssueDetail(key="A", resolved=datetime(2026, 12, 14, 11, tzinfo=MSK)),
               "B": IssueDetail(key="B", resolved=datetime(2026, 12, 12, 11, tzinfo=MSK))}
    r = burndown_evenness([_o("A", sp=3), _o("B", sp=2)], details, planned_sp=10, first=first, last=last)
    monday = next(d for d in r["days"] if d["day"] == "2026-12-14")
    assert monday["sp"] == 5 and r["max_pct"] == 50.0


def test_not_a_bug_resolutions_are_left_out() -> None:
    from virtual_dev.application.services.delivery_metrics import bugs

    t = datetime(2026, 12, 2, 10, tzinfo=MSK)
    found = {k: IssueDetail(key=k, labels=("dm-prod-bug",), created=t, resolved=t + timedelta(days=1), resolution=r)
             for k, r in (("A", "Done"), ("B", "Duplicate"), ("C", "Won't Do"), ("D", "Cannot Reproduce"),
                          ("E", "Won't Fix"), ("F", "Not A Bug"))}
    r = bugs(found, start=t - timedelta(days=1), end=t + timedelta(days=10), now=t + timedelta(days=5),
             jira_url="https://jira")
    assert r["prod"] == 1 and r["closed"] == 1


def test_estimated_after_the_start_is_not_ready() -> None:
    from virtual_dev.application.services.sprint_metrics_extra import _dor_problems

    d = IssueDetail(key="DM-1", labels=("dmp-bus",), project="DM", epic="DM-9", components=("Rainbow",),
                    story_points=3)
    o = _o("DM-1", sp=3)
    o = IssueOutcome(**{**o.__dict__, "sp_initial": None})
    assert _dor_problems(d, o) == ["нет оценки на старте"]


def test_failed_source_tiles_go_grey() -> None:
    from virtual_dev.presentation.web.flow_metrics import mark_failed_sources

    rows = [{"process": "Код-ревью", "metric": "Мерж MR", "status": 0},
            {"process": "Планирование", "metric": "MR без задачи в названии", "status": 0},
            {"process": "Дейли", "metric": "Время", "status": 2}]
    out = mark_failed_sources(rows, ["gitlab"])
    assert [r["status"] for r in out] == [None, None, 2]
    assert out[0]["norm_note"] == "нет данных GitLab"


def test_intake_way_into_the_process() -> None:
    from virtual_dev.application.services.delivery_metrics import intake

    at = datetime(2026, 12, 16, tzinfo=UTC)
    start = datetime(2026, 12, 14, tzinfo=UTC)
    no_sprint = [{"key": "DM-1", "fields": {"summary": "s", "reporter": {"name": "x"},
                                           "created": "2026-12-10T10:00:00.000+0000"}}]
    cave = [{"key": "DM-2", "fields": {"created": "2026-12-06T00:00:00.000+0000"}}]
    details = {"DM-3": IssueDetail(key="DM-3", created=datetime(2026, 12, 4, tzinfo=UTC),
                                   sp_set_at=datetime(2026, 12, 15, tzinfo=UTC))}
    debt = [{"key": "DM-4", "fields": {"labels": ["dmp-sup"], "created": "2026-12-01T00:00:00.000+0000",
                                       "resolutiondate": "2026-12-15T00:00:00.000+0000"}}]
    r = intake(no_sprint, cave, details, debt, start=start, at=at, jira_url="j")
    assert (r["no_sprint"], r["cave_open"], r["cave_age_p85"]) == (1, 1, 10.0)
    # One object each: a percentile of fewer than 5 is noise, no value; n is kept.
    assert (r["estimate_lag_p85"], r["sup_lead_p85"]) == (None, None)
    assert (r["estimate_lag_n"], r["sup_lead_n"]) == (1, 1)
    assert r["no_sprint_list"][0]["url"] == "j/browse/DM-1"


def test_intake_counts_only_tasks_that_never_had_a_sprint() -> None:
    from virtual_dev.application.services.delivery_metrics import intake
    at = datetime(2026, 12, 20, tzinfo=MSK)
    never = {"key": "DM-1", "fields": {"summary": "a", "created": "2026-12-01T10:00:00.000+0300"}}
    removed = {"key": "DM-2", "fields": {"summary": "b", "created": "2026-12-01T10:00:00.000+0300"},
               "changelog": {"histories": [{"items": [{"field": "Sprint", "fromString": "DM. Пещера",
                                                       "toString": ""}]}]}}
    r = intake([never, removed], [], {}, [], start=at, at=at, jira_url="j")
    assert (r["no_sprint"], r["no_sprint_removed"]) == (1, 1)


def test_open_at_sprint_end() -> None:
    from virtual_dev.adapters.vcs.gitlab_activity import as_of, open_at
    from virtual_dev.application.services.sprint_metrics import MergeRequestInfo
    end = "2026-12-13T23:59:59.999"
    m = MergeRequestInfo("a", "g/r", 1, "t", "b", "", "2026-12-01T10:00:00Z", "merged", "u",
                         merged_at="2026-12-20T10:00:00Z")
    assert open_at(m, end) and as_of(m, end).state == "opened" and not as_of(m, end).merged_at
    early = MergeRequestInfo("a", "g/r", 2, "t", "b", "", "2026-12-01T10:00:00Z", "merged", "u",
                             merged_at="2026-12-05T10:00:00Z")
    closed = MergeRequestInfo("a", "g/r", 3, "t", "b", "", "2026-12-01T10:00:00Z", "closed", "u",
                              closed_at="2026-12-10T10:00:00Z")
    later = MergeRequestInfo("a", "g/r", 4, "t", "b", "", "2026-12-15T10:00:00Z", "opened", "u")
    assert not open_at(early, end) and not open_at(closed, end) and not open_at(later, end)

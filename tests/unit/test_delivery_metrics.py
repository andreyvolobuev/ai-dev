from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

from virtual_dev.application.services import duty_metrics, quarter_metrics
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
    assert r["closed"] == 1 and r["fix_wd_median"] == 1.0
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
        posts, start=t0 - timedelta(days=1), end=t0 + timedelta(days=1), now=t0 + timedelta(days=1),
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


# ------------------------------------------------------------ quarter
def _pln(key: str, *, status: str = "Development", sp: float = 2, sprints: tuple[str, ...] = ("10.26 DM",),
         quarters: tuple[str, ...] = ("2026 Q4",), sd_status: str = "", teams_done: tuple[str, ...] = (),
         title: str = "t") -> dict:
    return {"key": key, "title": title, "status": status, "sp": sp, "sprints": list(sprints),
            "quarters": list(quarters), "sd_status": sd_status, "teams_done": list(teams_done)}


def test_quarter_report_partition_and_rates() -> None:
    q = (2026, 4)
    issues = [
        _pln("PLN-1", status="Done", sp=5),
        _pln("PLN-2", sd_status="done", sp=3),
        _pln("PLN-3", status="Testing", sp=2),
        _pln("PLN-4", sp=4, quarters=("2026 Q4", "2027 Q1")),  # planned multi-quarter
        _pln("PLN-5", status="Backlog", sp=1, sprints=()),  # no work in Q
        _pln("PLN-6", sp=2, sprints=("11.26 Fiji",), quarters=("2026 Q3", "2026 Q4")),  # leftover
        _pln("PLN-7", status="Development", sp=0, title="Капасити команд SD Q4 2026"),
    ]
    r = quarter_metrics.quarter_report(issues, q, today=date(2026, 12, 6), plan={"PLN-1": 5, "PLN-2": 2,
                                                                                  "PLN-9": 3})
    assert r["base"] == {"count": 5, "sp": 16.0}
    assert r["commitment"] == {"count": 4, "sp": 12.0}
    rows = {x["row"]: x for x in r["partition"]}
    assert rows["Выпущено на бой"]["sp"] == 5 and rows["В разработке"]["count"] == 2
    assert r["shipped_dm_pct"] == 50.0
    assert r["throughput_count_pct"] == 50.0 and r["rdr_pct"] == 50.0
    assert r["not_started_q"]["count"] == 1
    p = r["plan"]
    assert p["dropped"]["keys"] == ["PLN-9"] and p["leftover"]["count"] == 1 and p["added"]["count"] == 2
    # 10 plan - 3 dropped + 2 leftover + 6 added = 15; base 16 -> +1 estimate change
    assert p["estimate_change_sp"] == 1.0


def test_quarter_slips_after_close() -> None:
    q = (2026, 3)
    issues = [
        _pln("PLN-1", title="😐 a", status="Done", sprints=("09.26 DM", "10.26 DM"), quarters=("2026 Q3",)),
        _pln("PLN-2", title="😐 b", sprints=("09.26 DM", "10.26 DM", "11.26 DM"), quarters=("2026 Q3",)),
        _pln("PLN-3", title="😐 c", status="Done", sprints=("09.26 DM",), quarters=("2026 Q3",)),
    ]
    r = quarter_metrics.quarter_report(issues, q, today=date(2026, 12, 6))
    assert r["slip_mild"]["count"] == 1 and r["slip_strong"]["count"] == 1
    assert r["plan"] is None


def test_quarter_helpers() -> None:
    assert quarter_metrics.months((2027, 1)) == ["01.27", "02.27", "03.27"]
    assert quarter_metrics.shift((2026, 4), 1) == (2027, 1)
    assert quarter_metrics.parse_label("2026 Q4") == (2026, 4)
    assert '"2027 Q1"' in quarter_metrics.jql((2026, 4))

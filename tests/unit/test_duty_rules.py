"""Duty process rules: status emoji, states of alerts, working day of the person on duty."""

from datetime import datetime, timedelta, timezone

from virtual_dev.application.services import duty_metrics as dm
from virtual_dev.application.services.duty_metrics import ChannelRule, DutySchedule

MSK = timezone(timedelta(hours=3))
BOT, ME, OTHER = "bot", "u-me", "u-other"
NAMES = {BOT: "alertilka", ME: "an.volobuev", OTHER: "k.klimovskikh"}


def ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


def alert(pid: str, at: datetime, msg: str = "NEW: parser failed", reactions=()) -> dict:
    return {"id": pid, "user_id": BOT, "create_at": ms(at), "message": msg,
            "metadata": {"reactions": [{"user_id": u, "emoji_name": e, "create_at": ms(t)}
                                       for u, e, t in reactions]}}


def reply(pid: str, root: str, at: datetime, user: str = OTHER) -> dict:
    return {"id": pid, "root_id": root, "user_id": user, "create_at": ms(at), "message": "смотрю"}


def run(posts: list[dict], now: datetime, schedule: DutySchedule | None = None,
        channel: str = "data-mining-alerts", rules: dict | None = None) -> dict:
    start = datetime(2026, 12, 14, 9, 0, tzinfo=MSK)
    return dm.alert_stats(
        {channel: {p["id"]: p for p in posts}}, start=start, end=start + timedelta(days=14), now=now,
        bot_ids={BOT}, usernames=NAMES, base_url="https://mm", team_name="t", schedule=schedule, rules=rules,
    )


def test_states_and_status_reaction() -> None:
    t = datetime(2026, 12, 15, 11, 0, tzinfo=MSK)  # Tuesday, working time
    posts = [
        alert("eyes", t, reactions=[(ME, "eyes", t + timedelta(minutes=10))]),
        alert("closed", t, reactions=[(ME, "eyes", t + timedelta(minutes=5)),
                                      (ME, "white_check_mark", t + timedelta(hours=1))]),
        alert("task", t, reactions=[(ME, "eyes", t + timedelta(minutes=5)), (ME, "construction", t)]),
        alert("thread", t), reply("r1", "thread", t + timedelta(minutes=3)),
        alert("untouched", t),
        alert("gone", t, msg="~~NEW: parser failed~~ :done:"),
        alert("dog", t, reactions=[(OTHER, "dancing-dog", t + timedelta(minutes=1))]),
    ]
    r = run(posts, now=t + timedelta(hours=6))
    states = {row["url"].rsplit("/", 1)[1]: row for row in r["no_status_list"]}
    assert set(states) == {"eyes", "thread", "untouched", "dog"}  # closed, task and gone are done
    assert states["eyes"]["state"] == "в работе" and states["eyes"]["taken_by"] == "an.volobuev"
    assert states["thread"]["state"] == "не взят" and states["dog"]["state"] == "не взят"
    # A reply in the thread or another emoji is not a reaction
    assert r["in_time"] == 3 and r["reacted"] == 3
    assert r["not_taken"] == 3 and r["hanging"] == 0  # eyes is in work; gone is closed
    assert r["taken_by"] == {"an.volobuev": 3}


def test_before_the_rule_any_reply_counted() -> None:
    t = datetime(2026, 12, 10, 11, 0, tzinfo=MSK)
    posts = [alert("thread", t), reply("r1", "thread", t + timedelta(minutes=3))]
    r = dm.alert_stats({"data-mining-alerts": {p["id"]: p for p in posts}},
                       start=datetime(2026, 11, 30, tzinfo=MSK), end=datetime(2026, 12, 14, tzinfo=MSK),
                       now=t + timedelta(hours=6), bot_ids={BOT}, usernames=NAMES, base_url="m", team_name="t")
    assert r["in_time"] == 1


def test_taken_and_hanging_after_a_working_day() -> None:
    t = datetime(2026, 12, 15, 11, 0, tzinfo=MSK)
    posts = [alert("a", t, reactions=[(ME, "eyes", t)])]
    assert run(posts, now=t + timedelta(hours=8))["no_status_list"][0]["state"] == "в работе"  # 8 of 9 hours
    r = run(posts, now=t + timedelta(days=1, hours=1))  # 9 working hours + 1
    assert r["no_status_list"][0]["state"] == "взят и висит" and r["hanging"] == 1
    assert r["no_status_list"][0]["hang_days"] == 1.1


def test_duty_time_zone() -> None:
    # 08:00 MSK = 12:00 in Novosibirsk: working time for a duty there, not for one in Moscow.
    t = datetime(2026, 12, 15, 8, 0, tzinfo=MSK)
    nsk = DutySchedule(shifts=[(t - timedelta(days=1), "an.volobuev")], zones={"an.volobuev": "Asia/Novosibirsk"})
    msk = DutySchedule(shifts=[(t - timedelta(days=1), "an.volobuev")], zones={"an.volobuev": "Europe/Moscow"})
    assert dm.in_working_hours(t, nsk.tz(t)) and not dm.in_working_hours(t, msk.tz(t))
    # Novosibirsk: working time, 4 hours from 12:00 local. Moscow: off hours, 2 hours from 10:00.
    posts = [alert("a", t, reactions=[(ME, "eyes", t + timedelta(hours=5))])]  # 13:00 MSK
    assert run(posts, now=t + timedelta(hours=8), schedule=nsk)["in_time"] == 0  # 5 h > 4
    assert run(posts, now=t + timedelta(hours=8), schedule=msk)["in_time"] == 0  # 3 h > 2
    posts = [alert("a", t, reactions=[(ME, "eyes", t + timedelta(hours=3))])]  # 11:00 MSK
    assert run(posts, now=t + timedelta(hours=8), schedule=nsk)["in_time"] == 1  # 3 h <= 4
    assert run(posts, now=t + timedelta(hours=8), schedule=msk)["in_time"] == 1  # 1 h of the morning <= 2
    assert run(posts, now=t + timedelta(hours=8), schedule=nsk)["by_duty"]["an.volobuev"]["in_time"] == 1


def test_no_shift_falls_back_to_moscow() -> None:
    t = datetime(2026, 12, 15, 8, 0, tzinfo=MSK)
    later = DutySchedule(shifts=[(t + timedelta(days=1), "an.volobuev")], zones={"an.volobuev": "Asia/Novosibirsk"})
    assert later.who(t) is None and later.tz(t) == dm.MSK
    unknown = DutySchedule(shifts=[(t - timedelta(days=1), "x")], zones={})
    assert unknown.who(t) == "x" and unknown.tz(t) == dm.MSK


def test_channel_rules() -> None:
    t = datetime(2026, 12, 15, 11, 0, tzinfo=MSK)
    late = [alert("a", t, reactions=[(ME, "eyes", t + timedelta(hours=2))])]
    assert run(late, now=t + timedelta(hours=6), channel="krusenstern-high-sla-alerts")["in_time"] == 0
    assert run(late, now=t + timedelta(hours=6), channel="data-mining-alerts")["in_time"] == 1
    posts = [alert("x", t, msg=":x: Задача foo завершилась c ошибкой"), alert("ok", t, msg=":white_check_mark: done")]
    assert run(posts, now=t + timedelta(hours=6), channel="greeder-notifier")["total"] == 1
    assert run(posts, now=t, channel="other", rules={"other": ChannelRule("other")})["total"] == 2


def test_work_hours_setting() -> None:
    t = datetime(2026, 12, 15, 9, 30, tzinfo=MSK)
    try:
        dm.set_work_hours(9, 18)
        assert dm.in_working_hours(t)
    finally:
        dm.set_work_hours(10, 19)
    assert not dm.in_working_hours(t)


def test_duty_by_person() -> None:
    from virtual_dev.presentation.web.flow_metrics import duty_by_person

    proc = {"alerts": {"by_duty": {"a": {"alerts": 4, "judged": 4, "in_time": 3, "not_taken": 1, "hanging": 0}},
                       "taken_by": {"a": 2, "b": 1}, "shifts": {"a": 1}},
            "requests": {"by_duty": {"a": {"total": 2, "in_time": 2}}}}
    rows = duty_by_person(proc)
    assert rows == [{"assignee": "a", "shifts": 1, "alerts": 4, "in_time_pct": 75.0, "not_taken": 1,
                     "hanging": 0, "taken": 2, "requests_pct": 100.0}]

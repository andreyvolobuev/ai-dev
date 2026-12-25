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


def test_due_for_an_alert_outside_working_hours() -> None:
    # Came at 08:00 MSK (off hours of a Moscow duty): 2 working hours from 10:00.
    t = datetime(2026, 12, 15, 8, 0, tzinfo=MSK)
    posts = [alert("a", t)]
    row = run(posts, now=datetime(2026, 12, 15, 9, 30, tzinfo=MSK))["no_status_list"][0]
    assert row["state"] == "не взят" and row["due_wh"] == 2.0 and row["due"] == "осталось 2 ч 00 мин"
    row = run(posts, now=datetime(2026, 12, 15, 11, 15, tzinfo=MSK))["no_status_list"][0]
    assert row["due"] == "осталось 0 ч 45 мин"
    late = run(posts, now=datetime(2026, 12, 15, 12, 30, tzinfo=MSK))
    assert late["no_status_list"][0]["due"] == "просрочен на 0 ч 30 мин" and late["not_taken"] == 1
    # The queue: not taken by time left (late first), then hanging, then in work
    fresh = alert("b", datetime(2026, 12, 15, 12, 0, tzinfo=MSK))
    took = alert("c", t, reactions=[(ME, "eyes", t)])
    order = [r["url"].rsplit("/", 1)[1] for r in run([*posts, fresh, took], now=datetime(
        2026, 12, 15, 12, 30, tzinfo=MSK))["no_status_list"]]
    assert order == ["a", "b", "c"]


def test_construction_without_a_task() -> None:
    t = datetime(2026, 12, 15, 11, 0, tzinfo=MSK)
    built = [(ME, "eyes", t), (ME, "construction", t)]
    posts = [
        alert("open", t, reactions=built), reply("r1", "open", t, user=ME) | {"message": "DM-1"},
        alert("done", t, reactions=built), reply("r2", "done", t, user=ME) | {"message": "BOTS-2"},
        alert("none", t, reactions=built),
        alert("closed", t, reactions=[*built, (ME, "white_check_mark", t)]),
    ]
    r = dm.alert_stats({"data-mining-alerts": {p["id"]: p for p in posts}},
                       start=datetime(2026, 12, 14, tzinfo=MSK), end=datetime(2026, 12, 28, tzinfo=MSK),
                       now=t + timedelta(hours=2), bot_ids={BOT}, usernames=NAMES, base_url="m", team_name="t",
                       task_closed={"DM-1": False, "BOTS-2": True})
    got = {x["url"].rsplit("/", 1)[1]: x["why"] for x in r["construction_no_task_list"]}
    assert got == {"done": "задачи закрыты", "none": "нет задачи в треде"} and r["construction_no_task"] == 2


def test_alert_tasks() -> None:
    from virtual_dev.application.services.delivery_metrics import alert_tasks

    def issue(key: str, created: str, resolved: str | None = None, labels=("dmp-sup", "dm-alert")) -> dict:
        return {"key": key, "fields": {"labels": list(labels), "created": created, "resolutiondate": resolved,
                                       "summary": key, "status": {"name": "To Do"}, "components": [{"name": "krus"}],
                                       "description": "Алерт: https://mm.2gis.one/2gis/pl/abc123 подробности"}}

    raw = [issue("DM-1", "2026-12-01T10:00:00.000+0300"),
           issue("DM-2", "2026-12-15T10:00:00.000+0300", "2026-12-16T10:00:00.000+0300"),
           issue("DM-3", "2026-12-15T10:00:00.000+0300"),
           issue("DM-4", "2026-12-15T10:00:00.000+0300", labels=("dm-duty", "dm-alert"))]
    r = alert_tasks(raw, start=datetime(2026, 12, 14, tzinfo=MSK), end=datetime(2026, 12, 28, tzinfo=MSK),
                    now=datetime(2026, 12, 20, tzinfo=MSK), jira_url="j", in_sprint={"DM-3"})
    assert (r["created"], r["closed"], r["open"]) == (2, 1, 2)
    assert [x["key"] for x in r["open_list"]] == ["DM-1", "DM-3"]  # oldest first
    assert r["open_list"][0]["thread"] == "https://mm.2gis.one/2gis/pl/abc123"
    assert r["open_list"][1]["where"] == "в спринте" and r["open_list"][0]["where"] == "в бэклоге"


def test_alert_tasks_tile_norm_steps() -> None:
    from types import SimpleNamespace

    from virtual_dev.presentation.web import flow_metrics as fm

    def row(name: str, n: int | None, state: str = "closed") -> SimpleNamespace:
        proc = {"alert_tasks": {"open": n}} if n is not None else {}
        return SimpleNamespace(name=name, state=state, process_json=proc,
                               developers_json=[], unplanned_json=[], sprint_id=name)

    orig, orig_p = fm.process_row, fm.pipeline_row
    fm.process_row = lambda r: {"alert_tasks_open": (r.process_json.get("alert_tasks") or {}).get("open")}
    fm.pipeline_row = lambda r, *_: {}
    try:
        def tile(rows: list) -> dict:
            return fm.alert_tasks_tile(rows[-1], fm.Baseline(rows, rows[-1]))
        # 1. previous quarter's natural limit (2 + 2.66 x 1 = 4.7), not the last sprints (9, 11)
        rows = [row("26 Q3 S1", 1), row("26 Q3 S2", 2), row("26 Q3 S3", 3), row("26 Q3 S4", 2),
                row("26 Q4 S1", 9), row("26 Q4 S2", 11), row("26 Q4 S3", 5, "active")]
        t = tile(rows)
        assert t["label"] == "5" and t["norm"] == "норма: до 4.7" and t["status"] == 1
        # 2. no data in the previous quarter: the last 6 closed sprints (5 + 2.66 x 2 = 10.3)
        rows = [row("26 Q3 S1", None), row("26 Q4 S1", 4), row("26 Q4 S2", 6), row("26 Q4 S3", 5, "active")]
        assert tile(rows)["norm"] == "норма: до 10.3" and tile(rows)["status"] == 0
        # 3. one closed sprint: not above what was open at its end
        rows = [row("26 Q4 S1", 3), row("26 Q4 S2", 5, "active")]
        assert tile(rows)["norm"] == "норма: до 3" and tile(rows)["status"] != 0
        # the very first sprint: nothing to compare with, grey
        rows = [row("26 Q4 S1", 5, "active")]
        assert tile(rows)["status"] == 3 and tile(rows)["label"] == "5"
    finally:
        fm.process_row, fm.pipeline_row = orig, orig_p


def test_old_reply_does_not_take_an_alert_into_work() -> None:
    # Before the rule a reply counted as a reaction, but the alert is still not taken: it is late now.
    t = datetime(2026, 12, 7, 11, 0, tzinfo=MSK)
    posts = [alert("a", t), reply("r1", "a", t + timedelta(minutes=2))]
    r = dm.alert_stats({"data-mining-alerts": {p["id"]: p for p in posts}},
                       start=datetime(2026, 11, 30, tzinfo=MSK), end=datetime(2026, 12, 14, tzinfo=MSK),
                       now=datetime(2026, 12, 8, 16, 0, tzinfo=MSK), bot_ids={BOT}, usernames=NAMES,
                       base_url="m", team_name="t")
    row = r["no_status_list"][0]
    assert r["in_time"] == 1 and row["state"] == "не взят" and r["not_taken"] == 1
    assert row["due"].startswith("просрочен на")


def _card(pid: str, at: datetime, src: str, status: list[dict], chan: str = "team-data-mining") -> dict:
    return {"id": pid, "user_id": "dino", "create_at": ms(at),
            "message": f"[{chan} - Иван Петров](https://mm.2gis.one/2gis-rd/pl/{src})\\nпомогите",
            "props": {"attachments": status}}


NEW = [{"text": "", "actions": [{"name": "Взять в работу"}, {"name": "Решено"}]}]
TAKEN = [{"text": "В работе\nИсполнитель: Ксения Зацепина", "actions": [{"name": "Проверить"}]}]


def test_card_status() -> None:
    assert dm.card_status({"props": {"attachments": NEW}}) == ("new", "")
    assert dm.card_status({"props": {"attachments": TAKEN}}) == ("taken", "Ксения Зацепина")
    assert dm.card_status({"props": {"attachments": [{"text": "Приоритет: ASAP   |"},
                                                     {"text": "Решено (Алексей Гульванюк)"}]}})[0] == "closed"
    assert dm.card_status({"props": {"attachments": [{"text": "Закрыто (Крис Климовских)"}]}})[0] == "closed"
    assert dm.card_status({"props": {"attachments": [{"text": "Отложено до 10.12"}]}})[0] == "Отложено до 10.12"


def test_request_queue() -> None:
    names = {**NAMES, "dino": "core-dino", "cust": "customer"}
    team = {ME, OTHER}
    t = datetime(2026, 12, 15, 11, 0, tzinfo=MSK)
    src = lambda sid, at: {sid: {"id": sid, "user_id": "cust", "create_at": ms(at), "message": "вопрос"}}  # noqa: E731
    cards = {"data-mining-help": {
        "c1": _card("c1", t, "s1", NEW),                                    # fresh, not answered
        "c2": _card("c2", t - timedelta(days=3), "s2", NEW),                # old, nobody took it
        "c3": _card("c3", t - timedelta(days=3), "s3", TAKEN),              # taken long ago (seen)
        "c4": _card("c4", t - timedelta(days=3), "s4", TAKEN),              # taken, open task
        "r4": {"id": "r4", "root_id": "c4", "user_id": ME, "create_at": ms(t), "message": "DM-7"},
        "c5": _card("c5", t, "s5", [{"text": "Решено (Иван)"}]),            # closed
    }}
    sources = {"s1": src("s1", t), "s2": src("s2", t - timedelta(days=3)), "s3": src("s3", t - timedelta(days=3)),
               "s4": src("s4", t - timedelta(days=3))}
    sources["s3"]["a3"] = {"id": "a3", "root_id": "s3", "user_id": ME, "create_at": ms(t - timedelta(days=3)) + 60000,
                           "message": "смотрим"}
    requests = {"team-data-mining": {
        "s1": sources["s1"]["s1"],
        "n1": {"id": "n1", "user_id": "cust", "create_at": ms(t - timedelta(hours=1)), "message": "без карточки"},
        "n2": {"id": "n2", "user_id": "cust", "create_at": ms(t), "message": "отвечено"},
        "a2": {"id": "a2", "root_id": "n2", "user_id": OTHER, "create_at": ms(t) + 1000, "message": "да"},
    }}
    seen = {"c3": (t - timedelta(days=2)).isoformat()}
    r = dm.request_queue(cards, sources, requests, since=t - timedelta(days=30), now=t + timedelta(hours=5),
                         team_ids=team, bot_ids={BOT, "dino"}, usernames=names, base_url="https://mm",
                         team_name="2gis-rd", taken_seen=seen, task_closed={"DM-7": False})
    by = {row["url"].rsplit("/", 1)[1]: row for row in r["list"]}
    assert set(by) == {"s1", "s2", "s3", "s4", "n1"}  # c5 closed, n2 answered, s1 not doubled
    assert by["s1"]["state"] == "не взято" and by["s1"]["due"].startswith("просрочен на 1 ч")
    assert by["s2"]["state"] == "висит" and by["s3"]["state"] == "висит" and by["s3"]["taken_by"] == "Ксения Зацепина"
    assert by["s3"]["answer"] == "0 ч 00 мин" and by["s3"]["due"] == ""  # answered on a Saturday
    assert by["s4"]["state"] == "ждёт задачи" and by["s4"]["tasks"] == "DM-7"
    assert by["n1"]["state"] == "без карточки" and by["n1"]["card"] == ""
    assert r["hanging"] == 2 and r["open"] == 5
    assert [x["url"].rsplit("/", 1)[1] for x in r["list"]][0] == "s2"  # the most overdue unanswered first
    assert "c3" in r["taken_seen"] and "c4" in r["taken_seen"]


def test_noisy_alerts() -> None:
    now = datetime(2026, 12, 8, 20, 0, tzinfo=MSK)

    def fire(pid: str, at: datetime, name: str, done: bool = True, reactions=()) -> dict:
        head = f"#### ~~NEW: {name}⁣~~ :done:" if done else f"#### NEW: {name}⁣"
        return alert(pid, at, msg=head + "\n\n‼️ **PROBLEM**: x", reactions=reactions)

    def bot_reply(pid: str, root: str, at: datetime, text: str) -> dict:
        return {"id": pid, "root_id": root, "user_id": BOT, "create_at": ms(at), "message": text}

    d = timedelta(days=1)
    posts = [
        fire("a1", now - 1 * d, "Pod yellow-hole-agent-6d85dd4bb9-9mdf8 was OOMKilled"),
        fire("a2", now - 2 * d, "Pod yellow-hole-agent-6d85dd4bb9-qqqq6 was OOMKilled"),
        fire("a3", now - 9 * d, "Pod yellow-hole-agent-6d85dd4bb9-b5vdx was OOMKilled"),  # the week before
        fire("b1", now - 1 * d, "krasnaya-polyana-lifts (ID 101)"),
        bot_reply("b1r", "b1", now - 1 * d + timedelta(hours=1), "#### NEW: krasnaya-polyana-lifts (ID 101)\n✅ **RESOLVE**: ok"),
        fire("c1", now - 3 * d, "Горпарковки (ID 202)", done=False, reactions=[(ME, "eyes", now - 3 * d)]),
        bot_reply("c1p", "c1", now - 2 * d, "#### NEW: Горпарковки (ID 202)\n‼️ **PROBLEM**: again"),
        bot_reply("c1r", "c1", now - 1 * d, "#### REMINDER: Горпарковки (ID 202)"),
        bot_reply("c1m", "c1", now - 1 * d, "#### NEW: Горпарковки (ID 202)\n**MANUAL_RESOLVE**"),
        fire("e1", now - 4 * d, "CronJob x has ended", reactions=[(ME, "white_check_mark", now - 4 * d)]),
        fire("e2", now - 5 * d, "CronJob x has ended", reactions=[(ME, "white_check_mark", now - 5 * d)]),
        reply("e2r", "e2", now - 5 * d, user=ME) | {"message": "DM-5"},
        {"id": "h1", "user_id": OTHER, "create_at": ms(now - d), "message": "@k.klimovskikh посмотри"},
    ]
    rows = dm.noisy_alerts({"data-mining-alerts": {p["id"]: p for p in posts}}, now=now, bot_ids={BOT},
                           base_url="https://mm", team_name="t", open_alert_tasks={"DM-5"})
    by = {r["title"]: r for r in rows}
    assert set(by) == {"Pod yellow-hole-agent was OOMKilled", "krasnaya-polyana-lifts", "Горпарковки",
                       "CronJob x has ended"}
    pod = by["Pod yellow-hole-agent was OOMKilled"]
    assert (pod["fired"], pod["before"], pod["gone"], pod["status"], pod["idle_streak"]) == (2, 1, 2, 0, 2)
    assert by["krasnaya-polyana-lifts"]["fired"] == 1  # the RESOLVE reply is not a firing
    g = by["Горпарковки"]
    assert (g["fired"], g["status"], g["reminders"], g["idle_streak"]) == (2, 2, 1, 0)  # PROBLEM repeat counts
    cron = by["CronJob x has ended"]
    assert cron["idle_streak"] == 1 and cron["tasks"] == "DM-5"  # ✅ without a task, then ✅ with one
    assert rows[0]["title"] == "Pod yellow-hole-agent was OOMKilled"  # 2 firings, longer idle streak


def test_dino_members() -> None:
    from virtual_dev.adapters.chat.mattermost_activity import parse_dino_members

    text = ("**dm-duty** - Дежурный от Добычи Данных\nОповещения в исходный канал: :white_check_mark: включены\n"
            "Участники:\n - :white_check_mark: an.volobuev (Андрей Волобуев)\n - k.klimovskikh (Крис)")
    assert parse_dino_members(text) == ["an.volobuev", "k.klimovskikh"]
    assert parse_dino_members("**dm-duty**\nУчастники:\n") == []


def test_duty_now() -> None:
    now = datetime(2026, 12, 8, 15, 0, tzinfo=MSK)
    kw = {"now": now, "usernames": {ME: "an.volobuev", OTHER: "k.klimovskikh"}, "jira_url": "j",
          "base_url": "https://mm", "team_name": "t"}

    def task(key: str, who: str, period: str = "04.12.2026 - 11.12.2026", closed: bool = False) -> dict:
        return {"key": key, "fields": {"summary": f"Дежурство DM {period} @{who}", "assignee": {"name": who},
                                       "created": "2026-12-04T12:00:00.000+0300",
                                       "resolutiondate": "2026-12-05T12:00:00.000+0300" if closed else None}}

    root = {"id": "h1", "user_id": OTHER, "create_at": ms(now - timedelta(days=4)),
            "message": "Передаю дежурство с 04.12 по 11.12 @an.volobuev"}
    took = {"id": "h2", "root_id": "h1", "user_id": ME, "create_at": ms(now - timedelta(days=4)), "message": "Взял!"}
    thread = {"h1": root, "h2": took}
    assert dm.duty_now([], thread, ["an.volobuev"], **kw)["reason"] == "дежурство не начато"
    ok = dm.duty_now([task("DM-1", "an.volobuev")], thread, ["an.volobuev"], **kw)
    assert ok["status"] == 0 and ok["login"] == "an.volobuev" and ok["reason"] == ""
    assert [r["place"] for r in ok["rows"]] == ["тред", "группа", "задача"] and ok["rows"][0]["who"] == "an.volobuev"
    assert dm.duty_now([task("DM-1", "an.volobuev")], {"h1": root}, ["an.volobuev"], **kw)["reason"] == "нет ответа взял"
    assert dm.duty_now([task("DM-1", "an.volobuev", closed=True)], thread, ["an.volobuev"], **kw)["reason"] == "нет задачи смены"
    two = [task("DM-1", "an.volobuev"), task("DM-2", "an.volobuev")]
    assert dm.duty_now(two, thread, ["an.volobuev"], **kw)["reason"] == "задач смены две"
    old = [task("DM-1", "an.volobuev", "01.12.2026 - 07.12.2026")]
    assert dm.duty_now(old, thread, ["an.volobuev"], **kw)["reason"] == "смена закончилась 07.12, не передана"
    assert dm.duty_now([task("DM-1", "an.volobuev")], thread, ["k.klimovskikh"], **kw)["reason"] == \
        "в группе k.klimovskikh, задача на an.volobuev"
    assert dm.duty_now([task("DM-1", "an.volobuev")], thread, ["a", "b"], **kw)["reason"] == "в группе 2 человек"
    assert dm.duty_now([task("DM-1", "k.klimovskikh")], thread, ["k.klimovskikh"], **kw)["reason"] == \
        "взял an.volobuev, задача на k.klimovskikh"


def test_posts_since_reads_only_changes_the_second_time() -> None:
    from virtual_dev.adapters.chat.mattermost_activity import MattermostActivityClient

    calls = []

    class Resp:
        def __init__(self, data: dict) -> None:
            self.status_code, self._d = 200, data

        def raise_for_status(self) -> None: ...

        def json(self) -> dict:
            return self._d

    now = datetime.now(MSK)
    old = {"id": "a", "create_at": ms(now - timedelta(days=1)), "message": "x"}

    class Session:
        headers: dict = {}

        def get(self, url: str, params=None, timeout=None) -> Resp:
            calls.append(params)
            if "/channels/name/" in url or "/teams/name/" in url:
                return Resp({"id": "cid"})
            if params and "since" in params:
                return Resp({"order": ["a", "b"], "posts": {
                    "a": old | {"metadata": {"reactions": [{"emoji_name": "eyes"}]}},
                    "b": {"id": "b", "create_at": ms(now), "message": "new"}}})
            return Resp({"order": ["a"], "posts": {"a": old}})

    mm = MattermostActivityClient(url="https://mm", token="t", session=Session())
    first = mm.posts_since("ch", now - timedelta(days=2))
    second = mm.posts_since("ch", now - timedelta(days=2))
    assert set(first) == {"a"} and set(second) == {"a", "b"}
    assert second["a"]["metadata"]["reactions"][0]["emoji_name"] == "eyes"  # the reaction came with the change
    assert "since" in calls[-1]


def test_request_from_a_reply_in_a_thread_and_unreadable_source() -> None:
    names = {**NAMES, "dino": "core-dino", "cust": "customer"}
    t = datetime(2026, 12, 8, 11, 27, tzinfo=MSK)  # working time: the answer counts in working hours
    thread = {
        "root": {"id": "root", "user_id": "cust", "create_at": ms(t - timedelta(minutes=1)), "message": "Ребята, привет"},
        "tag": {"id": "tag", "root_id": "root", "user_id": "cust", "create_at": ms(t), "message": "@dm-help "},
        "ans": {"id": "ans", "root_id": "root", "user_id": OTHER, "create_at": ms(t + timedelta(minutes=23)),
                "message": "Привет) Источники недоступны"},
    }
    cards = {"data-mining-help": {
        "c1": _card("c1", t, "tag", NEW),
        "c2": {**_card("c2", t, "gone", TAKEN), "message": "[team-data-mining - Ольга](https://mm.2gis.one/x/pl/gone)\nОбратился Барнаул"},
    }}
    r = dm.request_queue(cards, {"tag": thread}, {}, since=t - timedelta(days=30), now=t + timedelta(hours=5),
                         team_ids={ME, OTHER}, bot_ids={BOT, "dino"}, usernames=names, base_url="https://mm",
                         team_name="2gis-rd", taken_seen={})
    by = {row["card"].rsplit("/", 1)[1]: row for row in r["list"]}
    assert by["c1"]["answer"] == "0 ч 23 мин" and by["c1"]["due"] == "" and by["c1"]["title"] == "Ребята, привет"
    assert by["c2"]["title"] == "Обратился Барнаул" and by["c2"]["taken_by"] == "Ксения Зацепина"


def test_tiles_with_the_same_short_name() -> None:
    from virtual_dev.presentation.web.flow_metrics import TILE_NAMES, kpi_canvas

    alerts = next(i for i, (p, _s) in enumerate(TILE_NAMES) if p == "Алерты взяты и висят")
    requests = next(i for i, (p, _s) in enumerate(TILE_NAMES) if p == "Обращения висят")
    rows = [{"metric": "Обращения висят", "value": "19", "num": 19.0, "norm": "0", "status": 2},
            {"metric": "Алерты взяты и висят", "value": "0", "num": 0.0, "norm": "0", "status": 0}]
    c = kpi_canvas(rows)
    assert c[f"t{requests}_value"].startswith("19") and c[f"t{alerts}_value"].startswith("0")


def test_duty_task_title_without_login() -> None:
    now = datetime(2026, 12, 12, 15, 0, tzinfo=MSK)
    kw = {"now": now, "usernames": {ME: "an.volobuev"}, "jira_url": "j", "base_url": "https://mm", "team_name": "t"}
    thread = {"h1": {"id": "h1", "user_id": OTHER, "create_at": ms(now), "message": "Передаю дежурство с 11.12 по 18.12"},
              "h2": {"id": "h2", "root_id": "h1", "user_id": ME, "create_at": ms(now), "message": "взял"}}
    for title in ("Дежурство DM 11.12.2026 - 18.12.2026", "Дежурство DM 04.12.2026 - 11.12.2026 @k.klimovskikh"):
        task = {"key": "DM-1", "fields": {"summary": title, "assignee": {"name": "an.volobuev"},
                                          "created": "2026-12-11T12:00:00.000+0300", "resolutiondate": None}}
        r = dm.duty_now([task], thread, ["an.volobuev"], **kw)
        assert r["login"] == "an.volobuev"  # from the assignee, never from @login in the title
        if "18.12" in title:
            assert r["status"] == 0
        else:
            assert r["reason"] == "смена закончилась 11.12, не передана"


def _down(svc: str, env: str = "production") -> str:
    return (f"#### NEW: Web application {svc}.sd-data-mining.svc:80/healthcheck is down\n\n"
            f"```\nsource      : DM infra integration webhook\nenvironment : {env}\n```")


def _schedule(source: str = "Rainbow", text: str = "Финализация не прошла, расписание остановлено") -> str:
    return f"#### NEW: Расписание `DM-2317/russia-30/pskov` (ID 814)\n\n**PROBLEM**: {text}\n\nsource : {source}"


def test_urgent_kinds_in_data_mining_alerts() -> None:
    rule = dm.RULES["data-mining-alerts"]
    norm = lambda msg: rule.norm_for({"message": msg})  # noqa: E731
    assert norm(_down("rapid")) == 1.0 and norm(_down("bellingshausen")) == 1.0
    assert norm(_down("pts-production-api")) == 1.0
    assert norm(_down("rapid", env="staging")) == 4.0
    assert norm(_down("purple-duck")) == 4.0
    for stand in ("dm-3570-bellingshausen", "dm3570-rapid", "ai-dev-dm-2911-back-bellingshausen",
                  "tns-dm3627-bellingshausen", "stats-dm3702-bellingshausen", "colors-bellingshausen"):
        assert norm(_down(stand)) == 4.0, stand
    assert norm(_schedule()) == 1.0
    assert norm(_schedule(source="Rapid")) == 4.0
    assert norm(_schedule(text="Финализация не прошла")) == 4.0
    assert norm("NEW: parser failed") == 4.0
    assert dm.RULES["dm-sources-alerts"].norm_for({"message": _down("rapid")}) == 4.0


def test_urgent_alert_is_late_after_one_working_hour() -> None:
    t = datetime(2026, 12, 15, 11, 0, tzinfo=MSK)  # Tuesday, working time
    posts = [alert("down", t, msg=_down("rapid")), alert("plain", t)]
    r = run(posts, now=t + timedelta(hours=2))
    rows = {row["url"].rsplit("/", 1)[1]: row for row in r["no_status_list"]}
    assert rows["down"]["due"].startswith("просрочен") and rows["plain"]["due"].startswith("осталось")
    assert r["not_taken"] == 1

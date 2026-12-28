"""Process health: review convention, scope-change rule, reserve, retro, flow API."""

from __future__ import annotations

from datetime import UTC, date, datetime

from fastapi import FastAPI
from starlette.testclient import TestClient

from virtual_dev.adapters.task_tracker.jira_sprint_reports import JiraSprintReportClient
from virtual_dev.application.services.process_metrics import (
    ReviewInfo,
    is_blocking,
    is_convention,
    retro_items,
    review_from_notes,
    review_stats,
    scope_changes,
    stale_issues,
    working_days_between,
)
from virtual_dev.application.services.sprint_metrics import IssueDetail, IssueOutcome
from virtual_dev.application.services.sprint_metrics_collector import SprintMetricsCollector
from virtual_dev.presentation.web import flow_metrics
from virtual_dev.presentation.web.flow_metrics import _over_estimate_text

_STAT = {"statFieldId": "sp", "statFieldValue": {"value": 2}}


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def test_working_days_skip_weekend() -> None:
    # Fri 12:00 -> Mon 12:00 = half of Fri + half of Mon
    assert working_days_between(_dt("2026-12-04T12:00:00"), _dt("2026-12-07T12:00:00")) == 1.0


def test_convention() -> None:
    assert is_convention("nit: можно короче")
    assert is_convention("question (blocking): как откатываем?")
    assert is_convention("**suggestion**: вынести")
    assert not is_convention("тут баг")
    assert is_blocking("issue: деление на ноль")
    assert is_blocking("suggestion (blocking): отдельная проверка")
    assert not is_blocking("suggestion (non-blocking): ок")
    assert not is_blocking("question: почему?")


def _note(who: str, body: str, at: str, **kw) -> dict:
    return {"author": {"username": who}, "body": body, "created_at": at, **kw}


def test_review_from_notes_and_stats() -> None:
    base = ReviewInfo(author="a", repo="sd-data-mining/x", iid=1, title="t", url="u",
                      state="merged", created_at="2026-12-01T10:00:00Z",
                      merged_at="2026-12-08T10:00:00Z")
    disc = [
        {"notes": [_note("a", "self note", "2026-12-01T10:05:00Z")]},
        {"notes": [_note("b", "issue: упадём", "2026-12-02T10:00:00Z",
                         resolvable=True, resolved=True, resolved_by={"username": "a"}),
                   _note("a", "поправил", "2026-12-02T11:00:00Z")]},
        {"notes": [_note("c", "просто коммент", "2026-12-03T10:00:00Z")]},
        {"notes": [_note("b", "approved this merge request", "2026-12-04T10:00:00Z", system=True)]},
        {"notes": [_note("c", "approved this merge request", "2026-12-04T11:00:00Z", system=True)]},
        {"notes": [_note("uk.web.ai.bot", "issue: бот", "2026-11-30T10:00:00Z")]},
        {"notes": [_note("b", "added 1 commit", "2026-12-01T11:00:00Z", system=True)]},
    ]
    r = review_from_notes(base, disc)
    assert r.first_responder == "b" and r.reviewers == ("b", "c") and r.approvals == 2
    assert (r.comments, r.comments_convention, r.blocking, r.blocking_resolved_by_other) == (2, 1, 1, 1)

    lonely = ReviewInfo(author="a", repo="r", iid=2, title="t2", url="u2", state="merged",
                        created_at="2026-12-07T10:00:00Z", merged_at="2026-12-07T12:00:00Z")
    waiting = ReviewInfo(author="b", repo="r", iid=3, title="t3", url="u3", state="opened",
                         created_at="2026-12-01T10:00:00Z")
    st = review_stats([r, lonely, waiting], now=_dt("2026-12-04T10:00:00"), team=["a", "b", "c"])
    # The MR still waiting counts with its wait so far.
    assert st["first_response_p50"] == 2.0 and (st["first_response_n"], st["first_response_open"]) == (2, 1)
    assert st["over4_count"] == 1 and st["no_review_count"] == 1
    assert st["convention_pct"] == 50.0
    assert st["blocking_violations"] == 1
    assert st["top_reviewer"] == "b"
    assert [w["url"] for w in st["lists"]["waiting"]] == ["u3"]


def _outcome(key: str, planned: bool) -> IssueOutcome:
    return IssueOutcome(key=key, summary=key, status="Open", assignee="a", assignee_name="A",
                        sp_initial=1, sp_current=1, planned=planned, carried=False,
                        outcome="not_done", sprint_goal=False, kind="sup", sprints_count=1)


def test_scope_rule() -> None:
    start = _dt("2026-12-07T05:00:00")
    details = {
        # urgent and approved on the daily by the team lead: fine
        "DM-1": IssueDetail("DM-1", ("dmp-bus", "dm-tl-approved"), priority="Critical",
                            approved_by="an.volobuev",
                            sprint_added=((7, "d.kozhevnikov", "2026-12-08T10:00:00.000+0300"),)),
        # added by a developer, not urgent, no approval
        "DM-2": IssueDetail("DM-2", ("dmp-sup",), priority="Major", has_thread_link=True,
                            sprint_added=((7, "k.someone", "2026-12-09T10:00:00.000+0300"),)),
        # urgent, but the developer put the label on themselves
        "DM-3": IssueDetail("DM-3", ("dmp-sup", "dm-tl-approved"), priority="Blocker",
                            approved_by="k.someone"),
        # QA and analytics tasks enter the sprint by design
        "DM-5": IssueDetail("DM-5", ("dm-qa",), priority="Major", creator="g.kostyuk",
                            created=_dt("2026-12-10T10:00:00")),
        "DM-6": IssueDetail("DM-6", ("analytics",), priority="Major"),
        # BOTS follows the same rule
        "BOTS-1": IssueDetail("BOTS-1", (), priority="Blocker", project="BOTS"),
    }
    outcomes = [_outcome("DM-0", True)] + [_outcome(k, False) for k in details]
    rows = {r["key"]: r for r in scope_changes(
        sprint_id=7, sprint_start=start, outcomes=outcomes, details=details,
        leads=("an.volobuev", "g.golovin"), jira_url="https://j")}
    assert "DM-0" not in rows
    assert rows["DM-1"]["ok"] and rows["DM-1"]["added_by"] == "d.kozhevnikov"
    assert rows["DM-2"]["reasons"] == "приоритет Major, нет метки dm-tl-approved"
    assert rows["DM-3"]["reasons"] == "метку поставил @k.someone, а не тимлид/техлид"
    assert rows["DM-5"]["ok"] and rows["DM-5"]["added_by"] == "g.kostyuk"
    assert rows["DM-6"]["ok"]
    assert rows["BOTS-1"]["reasons"] == "нет метки dm-tl-approved"


def test_stale_retro() -> None:
    now = _dt("2026-12-10T10:00:00")
    details = {
        "DM-1": IssueDetail("DM-1", status="In Progress", last_activity=_dt("2026-12-03T10:00:00")),
        "DM-2": IssueDetail("DM-2", status="In Progress", last_activity=_dt("2026-12-09T10:00:00")),
    }
    assert [s["key"] for s in stale_issues(details, now, "https://j")] == ["DM-1"]


    items = {
        "DM-7": IssueDetail("DM-7", created=_dt("2026-12-01T10:00:00")),
        "DM-8": IssueDetail("DM-8", created=_dt("2026-09-01T10:00:00"),
                            resolved=_dt("2026-12-02T10:00:00")),
        "DM-9": IssueDetail("DM-9", created=_dt("2026-06-01T10:00:00")),
        "DM-10": IssueDetail("DM-10", created=_dt("2026-11-01T10:00:00"),
                             resolved=_dt("2026-12-20T10:00:00")),
    }
    r = retro_items(items, window=(date(2026, 11, 30), date(2026, 12, 13)), now=now, jira_url="https://j")
    assert (r["new"], r["carried"], r["closed"], r["open"]) == (1, 2, 1, 2)  # DM-9 and DM-10 carried
    assert r["open_list"][0]["key"] == "DM-9" and r["open_list"][0]["sprints"] == 14
    # The previous retro (in 16.11 - 29.11): DM-11 closed in time, DM-12 not, DM-13 later.
    items.update({
        "DM-11": IssueDetail("DM-11", created=_dt("2026-11-27T10:00:00"), resolved=_dt("2026-12-10T10:00:00")),
        "DM-12": IssueDetail("DM-12", created=_dt("2026-11-27T11:00:00")),
        "DM-13": IssueDetail("DM-13", created=_dt("2026-11-27T12:00:00"), resolved=_dt("2026-12-15T10:00:00")),
    })
    r = retro_items(items, window=(date(2026, 11, 30), date(2026, 12, 13)), now=now, jira_url="https://j")
    assert (r["prev_new"], r["prev_closed"], r["prev_closed_pct"]) == (3, 1, 33.3)


class _Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class _Session:
    def __init__(self) -> None:
        self.headers: dict = {}

    def get(self, url, params=None, timeout=None):
        if url.endswith("/field"):
            return _Resp([])
        return _Resp({"issues": [{
            "key": "DM-1",
            "fields": {"labels": [], "description": "см https://mm.2gis.one/x/pl/abc",
                       "created": "2026-11-01T10:00:00.000+0300",
                       "customfield_12142": ["com...Sprint@1[id=7,rapidViewId=803,state=ACTIVE,name=26 Q4 S5 (30.11 - 13.12),startDate=x]"],
                       "worklog": {"total": 0, "worklogs": []}},
            "changelog": {"histories": [{
                "created": "2026-12-01T10:00:00.000+0300", "author": {"name": "g.golovin"},
                "items": [{"field": "Sprint", "from": "5", "to": "5, 7"},
                          {"field": "labels", "fromString": "dmp-bus", "toString": "dm-tl-approved dmp-bus"}],
            }]},
        }], "total": 1})


def test_adapter_parses_who_added_to_sprint() -> None:
    client = JiraSprintReportClient(url="https://j", session=_Session())
    d = client.issue_details(["DM-1"])["DM-1"]
    assert d.sprint_added == ((7, "g.golovin", "2026-12-01T10:00:00.000+0300"),)
    assert d.has_thread_link and d.sprint_names == ("26 Q4 S5 (30.11 - 13.12)",)
    assert d.last_activity is None  # a sprint move and a label edit are not movement
    assert d.approved_by == "g.golovin"


class _FakeClient:
    def board_sprints(self, board_id):
        return [
            {"id": i, "name": f"26 Q4 S{i} (x)", "state": "closed",
             "startDate": f"2026-{7 + i // 3:02d}-{1 + (i % 3) * 9:02d}T12:00:00.000+07:00",
             "endDate": f"2026-{7 + i // 3:02d}-{8 + (i % 3) * 9:02d}T12:00:00.000+07:00"}
            for i in range(1, 6)
        ] + [{"id": 6, "name": "26 Q4 S6 (x)", "state": "active",
              "startDate": "2026-11-30T12:00:00.000+07:00", "endDate": "2026-12-13T12:00:00.000+07:00"}]

    def sprint_report(self, board_id, sprint_id):
        done = [{"key": f"DM-{sprint_id}{n}", "assignee": "alice", "assigneeName": "Alice",
                 "estimateStatistic": _STAT, "currentEstimateStatistic": _STAT} for n in range(sprint_id)]
        return {"completedIssues": done,
                "issuesNotCompletedInCurrentSprint": [
                    {"key": f"DM-{sprint_id}99", "assignee": None, "estimateStatistic": _STAT}],
                "issueKeysAddedDuringSprint": {f"DM-{sprint_id}99": True}}

    def issue_details(self, keys):
        return {k: IssueDetail(k, ("dmp-bus",), project="DM", components=("Rainbow",)) for k in keys}

    def search_details(self, jql, max_issues=2000):
        return {}

    def count(self, jql):
        return 3

    def raw_search(self, jql, fields, max_issues=5000, changelog=False):
        return [{"key": "DM-1", "fields": {"labels": ["dmp-tech"], "created": "2026-06-01T00:00:00.000+0000",
                                           "resolutiondate": None}}]



async def test_flow_api(session_factory) -> None:
    collector = SprintMetricsCollector(client=_FakeClient(), session_factory=session_factory,
                                       board_id=803, name_regex=r"^\d{2} Q\d S\d+ \(")
    await collector.tick()
    app = FastAPI()
    app.include_router(flow_metrics.build_router(session_factory))
    http = TestClient(app)

    pipe = http.get("/api/flow/pipeline").json()
    assert pipe[-1]["sprint"] == "26 Q4 S6 (идёт)"  # the running sprint is marked on charts
    assert pipe[0]["commitment_pct"] == 100.0 and pipe[0]["typical_sp"] is None
    assert pipe[-1]["typical_sp"] == 6.0  # median of 2,4,6,8,10 SP closed
    assert pipe[-1]["scope_violations"] == 1

    kpi = {k["metric"]: k for k in http.get("/api/flow/kpi").json()}
    assert kpi["Выполнение плана спринта 26 Q4 S6"]["status_text"] == "идёт"  # running sprint: its own, no verdict
    closed_kpi = {k["metric"]: k for k in http.get("/api/flow/kpi", params={"sprint": "5"}).json()}
    assert closed_kpi["Выполнение плана спринта 26 Q4 S5"]["value"] == "100%"
    rule = kpi["Влёты в спринт не по правилу"]
    assert rule["value"] == "1" and rule["status_text"] == "внимание" and rule["process"] == "Ведение спринта"
    assert kpi["Взято SP к обычно закрываемым"]["norm"] == "до ×1.1"
    tiles = http.get("/api/flow/kpi/tiles", params={"process": "Ведение спринта"}).json()
    t = next(x for x in tiles if x["name"].startswith("Влёты мимо процесса"))
    assert t["name"].endswith("(норма 0)")
    assert t["value"] == 1 and t["unit"] == "suffix: шт" and t["color"] == "#FF9830"
    assert all(x["name"] != x.get("metric") for x in tiles)
    canvas = http.get("/api/flow/kpi/canvas").json()[0]
    i = next(k for k, v in canvas.items() if v == "Влёты мимо процесса").split("_")[0]
    assert canvas[f"{i}_value"].startswith("1") and canvas[f"{i}_norm"] == "норма: 0" and canvas[f"{i}_status"] == 1

    scope = http.get("/api/flow/list", params={"kind": "scope"}).json()
    assert [s["key"] for s in scope] == ["DM-699"]
    assert http.get("/api/flow/list", params={"kind": "mr_no_task"}).json() == []
    assert http.get("/api/flow/process/trend").status_code == 200
    med = {m["metric"]: m for m in http.get("/api/flow/medians").json()}
    assert med["Закрыто всего"]["median"] == "6 SP" and med["Закрыто всего"]["last"] == "10 SP"
    assert med["Закрыто всего"]["last_sprint"] == "26 Q4 S5"

    grid = http.get("/api/flow/grid", params={"n": 3, "by": "tile", "skip": "Автоапрувы"}).json()
    assert list(grid[0])[0] == "Плитка" and "26 Q4 S6 (идёт)" in grid[0]
    assert "Автоапрувы" not in {r["Плитка"] for r in grid}
    assert "time" in http.get("/api/flow/grid", params={"n": 3}).json()[0]
    groups = http.get("/api/flow/medians", params={"chart": "Обещание"}).json()
    assert {g["chart"] for g in groups} == {"Обещание"} and groups[2]["value"] == 6.0
    assert groups[2]["name"] == "Закрыто всего, SP"
    assert {g["status"] for g in groups} <= {0, 1, 2, 3} and groups[1]["norm"].endswith("норма: до ×1.1")
    assert kpi["Открытый техдолг (dmp-tech)"]["value"] == "1"

    norm = http.get("/api/flow/people/norm").json()
    assert norm[0]["assignee"] == "alice" and norm[0]["tasks"] == 3.0
    assert norm[-1]["assignee"] == "Команда" and norm[-1]["tasks"] == 3.0
    people = [r for r in norm if r["assignee"] != "Команда"]
    assert round(sum(r["sp_avg"] for r in people), 1) == norm[-1]["sp_avg"] == 6.0  # averages add up
    assert norm[-1]["tasks_avg"] == 3.0 and norm[-1]["hours_avg"] == 0.0 and norm[-1]["sp_by_hours"] == 0.0
    sig = {x["signal"]: x for x in http.get("/api/flow/people/signals", params={"all": "yes"}).json()}
    closes = sig["Закрывает меньше задач"]
    assert closes["recent"] == "26 Q4 S4: 4 задач, 26 Q4 S5: 5 задач" and closes["usual"] == "2 задач"
    assert not closes["fired"] and closes["meaning"]
    assert http.get("/api/flow/people/signals").json() == []


async def test_transparency(session_factory) -> None:
    from virtual_dev.infrastructure.db.base import session_scope
    from virtual_dev.infrastructure.db.models import SprintMetricsRow

    async with session_scope(session_factory) as session:
        session.add(SprintMetricsRow(
            sprint_id=1, board_id=803, name="26 Q4 S5 (x)", state="active",
            developers_json=[
                {"assignee": "alice", "avail_hours": 60, "logged_hours": 15, "visible_pct": 25.0,
                 "logged_days": 3, "work_days": 10},
                {"assignee": "*", "avail_hours": 60, "logged_hours": 15, "visible_pct": 25.0},
            ],
            issues_json=[], unplanned_json=[], process_json={}, version=3,
        ))
    app = FastAPI()
    app.include_router(flow_metrics.build_router(session_factory))
    http = TestClient(app)
    rows = http.get("/api/flow/people/transparency").json()
    assert rows[0]["assignee"] == "alice" and rows[0]["avail"] == 60 and rows[0]["status"] == 2
    assert rows[-1]["assignee"] == "Команда"
    kpi = {k["metric"]: k for k in http.get("/api/flow/kpi").json()}
    vis = kpi["Время, списанное в Jira, от доступного"]
    assert vis["value"] == "25%" and vis["status"] == 2


def test_over_estimate_marker() -> None:
    assert _over_estimate_text(5.7, 1.8) == "5.7 ▲▲ x3.2"
    assert _over_estimate_text(4.8, 4.0) == "4.8 ▲ x1.2"
    assert _over_estimate_text(4.0, 4.0) == "4"
    assert _over_estimate_text(2.0, 4.0) == "2 ▼ x0.5"
    assert _over_estimate_text(6.5, 0.0) == "6.5"  # no estimates closed: no verdict
    assert _over_estimate_text(0.0, 0.6) == "0"  # no hours logged: no verdict


def test_median_tiles_colour_volumes_by_ratio_and_show_trend() -> None:
    from virtual_dev.presentation.web.flow_metrics import median_tiles

    pipe = [{"sprint": f"S{i}", "planned_sp": 90.0, "done_sp": 43.0, "done_planned_sp": 40.0,
             "commitment_pct": 44.0} for i in range(6)]
    proc = [{"sprint": f"S{i}", "tech_open": v, "alerts_not_taken": 5.0}
            for i, v in enumerate([10, 10, 10, 12, 13, 14])]
    t = {x["metric"]: x for x in median_tiles(pipe, proc)}
    assert t["План на старте"]["status"] == 2
    assert t["План на старте"]["norm"] == "×2.1 с влётами от закрытого, норма: до ×1.1"
    assert t["Закрыто всего"]["status"] == 2 and t["Закрыто всего"]["norm"] == "48% плана, норма: от 90%"
    assert t["Закрыто из плана"]["status"] == 0  # 40 of 43 closed came from the plan
    assert t["Выполнение плана"]["status"] == 2 and t["Выполнение плана"]["label"] == "44%"
    assert t["Техдолг"]["status"] == 3  # no baseline given: judged by the quarter only
    assert t["Техдолг"]["arrow"].endswith("ꜛ")  # 13 against 10
    assert t["Техдолг"]["arrow_status"] == 2  # debt grows: away from the norm
    assert t["Техдолг"]["label"].startswith(t["Техдолг"]["median"]) and t["Выполнение плана"]["arrow"] == "\u00a0"
    assert t["Не взяты"]["status"] == 2  # graded even before the duty process starts
    assert t["Обычно закрываем"]["status"] == 3 and t["Обычно закрываем"]["norm"] == "\u00a0"


def test_trend_arrow_colour_and_overlay() -> None:
    from virtual_dev.presentation.web.flow_metrics import toward, with_arrow

    assert toward("up", 40, 67) == 0 and toward("up", 67, 40) == 2
    assert toward("down", 3, 1) == 0 and toward((80, 100), 44, 60) == 0
    assert toward((80, 100), 85, 95) == 3 and toward(None, 1, 2) == 3
    value, arrow = with_arrow("67.3%", "ꜛ")
    assert value.startswith("67.3%") and arrow.endswith("ꜛ")
    assert value.strip() == "67.3%" and arrow.strip() == "ꜛ"
    assert with_arrow("0 шт", "") == ("0 шт", "\u00a0")


def test_spread_arrow_compares_with_window_one_sprint_earlier() -> None:
    from virtual_dev.presentation.web.flow_metrics import kpi_canvas

    rows = [{"metric": "Разброс выполнения плана за 6 спринтов", "num": 3.5, "num_before": 5.0,
             "value": "3.5 п.п.", "norm": "до 10", "status": 0, "unit": "п.п."}]
    prev = [{"metric": "Разброс выполнения плана за 6 спринтов", "num": 3.5}]
    c = kpi_canvas(rows, prev)
    i = next(k for k, v in c.items() if v == "Стабильность плана").split("_")[0]
    # «было N» in the norm line instead of an arrow; the direction is still towards the norm.
    assert c[f"{i}_norm"].startswith("было 5") and c[f"{i}_dir"] == 0


def test_convention_short_forms_bots_and_start_date() -> None:
    from virtual_dev.application.services.process_metrics import is_blocking, is_bot, is_convention

    for body in ("sug: так лучше", "ques: зачем?", "quest block: стоп", "issue block: тудушки",
                 "suggestion (blocking): x", "nit: x"):
        assert is_convention(body), body
    assert is_blocking("issue block: x") and is_blocking("quest block: x") and is_blocking("issue: x")
    assert not is_blocking("sug: x") and not is_blocking("suggestion (non-blocking): x")
    assert not is_convention("просто текст") and not is_convention("```suggestion:-1+0 x")
    assert is_bot("uk.web.ai.bot") and is_bot("uk.datamining.aidev") and not is_bot("k.klimovskikh")

    base = ReviewInfo(author="a", repo="r", iid=1, title="t", url="u", state="merged",
                      created_at="2026-11-10T10:00:00Z", merged_at="2026-11-20T10:00:00Z")
    r = review_from_notes(base, [{"notes": [_note("b", "старый коммент", "2026-11-12T10:00:00Z")]},
                                 {"notes": [_note("b", "sug: новый", "2026-11-17T10:00:00Z")]}])
    assert (r.comments, r.comments_convention) == (1, 1)  # before 16.11.2026 not judged


def test_baseline_is_previous_quarter_natural_limit() -> None:
    from types import SimpleNamespace

    from virtual_dev.presentation.web import flow_metrics as fm

    def row(name: str, bugs: int, state: str = "closed") -> SimpleNamespace:
        return SimpleNamespace(name=name, state=state, process_json={"bugs": {"prod": bugs}},
                               developers_json=[], unplanned_json=[], sprint_id=name)

    rows = [row("26 Q3 S1", 1), row("26 Q3 S2", 2), row("26 Q3 S3", 3), row("26 Q3 S4", 2),
            row("26 Q4 S1", 9), row("26 Q4 S2", 11), row("26 Q4 S3", 7, "active")]
    orig, orig_p = fm.process_row, fm.pipeline_row
    fm.process_row = lambda r: {"bugs_prod": r.process_json["bugs"]["prod"]}
    fm.pipeline_row = lambda r, *_: {}
    try:
        b = fm.Baseline(rows, rows[-1])
        # XmR upper limit of Q3: mean 2 + 2.66 x average moving range 1 = 4.7; a counter: «до 4».
        assert b.value("bugs_prod") == 4 and b.norm("bugs_prod") == "до 4"
        assert b.status(7, "bugs_prod") == 2 and b.status(5, "bugs_prod") == 1 and b.status(4, "bugs_prod") == 0
        # Running sprint: no pro-rating; red only once above the whole-sprint limit, else grey.
        assert b.status(3, "bugs_prod", running=True) is None and b.status(6, "bugs_prod", running=True) == 2
        # The limit cannot grow: the lowest over all past quarters with at least 4 sprints.
        rows2 = [row("26 Q2 S1", 1), row("26 Q2 S2", 1), row("26 Q2 S3", 1), row("26 Q2 S4", 1), *rows]
        assert fm.Baseline(rows2, rows2[-1]).value("bugs_prod") == 1
        # A quarter with fewer than 4 sprints does not set the norm.
        rows3 = [row("26 Q2 S1", 0), *rows]
        assert fm.Baseline(rows3, rows3[-1]).value("bugs_prod") == 4
        # A manual override wins.
        fm.BASELINE_OVERRIDES["bugs_prod"] = 6
        assert fm.Baseline(rows, rows[-1]).value("bugs_prod") == 6
    finally:
        fm.BASELINE_OVERRIDES.pop("bugs_prod", None)
        fm.process_row, fm.pipeline_row = orig, orig_p


def test_pace_counts_a_day_once_the_next_working_day_has_come() -> None:
    from datetime import date

    from virtual_dev.presentation.web.flow_metrics import _accounted_days

    start = date(2026, 11, 30)  # Monday
    assert len(_accounted_days(start, date(2026, 12, 6))) == 4  # Sunday: Friday not yet
    assert len(_accounted_days(start, date(2026, 12, 7))) == 5  # Monday: Friday counted
    assert _accounted_days(start, date(2026, 11, 30)) == []


def test_expected_by_queue() -> None:
    from virtual_dev.presentation.web.flow_metrics import expected_by_queue

    issues = [{"assignee": "a", "sp_initial": 3, "planned": True},
              {"assignee": "a", "sp_initial": 5, "planned": True},
              {"assignee": "b", "sp_initial": 1, "planned": True},
              {"assignee": "b", "sp_initial": 2, "planned": True},
              {"assignee": "b", "sp_initial": 8, "planned": False}]  # came mid-sprint
    assert expected_by_queue(issues, 0) == 0
    assert expected_by_queue(issues, 2) == 1  # a's 3 SP not yet, b's 1 SP done
    assert expected_by_queue(issues, 4) == 6  # a: 3, b: 1 + 2
    assert expected_by_queue(issues, 10) == 11


def test_review_rounds_blocking_share_empty_approvals_commenters() -> None:
    base = ReviewInfo(author="a", repo="r", iid=1, title="t", url="u", state="merged",
                      created_at="2026-12-01T10:00:00Z", merged_at="2026-12-04T10:00:00Z")
    disc = [
        {"notes": [_note("k", "issue: раз", "2026-12-01T11:00:00Z")]},
        {"notes": [_note("k", "suggestion (blocking): два", "2026-12-01T11:05:00Z")]},
        {"notes": [_note("a", "added 1 commit", "2026-12-01T12:00:00Z", system=True)]},
        {"notes": [_note("k", "question: три", "2026-12-02T10:00:00Z")]},
        {"notes": [_note("a", "added 2 commits", "2026-12-02T12:00:00Z", system=True)]},
        {"notes": [_note("k", "approved this merge request", "2026-12-03T10:00:00Z", system=True)]},
        {"notes": [_note("m", "approved this merge request", "2026-12-03T10:01:00Z", system=True)]},
    ]
    r = review_from_notes(base, disc)
    assert r.rounds == 2 and r.approvers == ("k", "m") and r.noted_by == ("k",)
    assert r.blocking_by == {"k": 2} and r.judged_by == {"k": 3}
    r.diff_lines = 120
    st = review_stats([r], now=_dt("2026-12-05T10:00:00"), team=["a", "k", "m"])
    assert st["blocking_pct"] == 66.7 and st["empty_approvals_pct"] == 50.0
    assert st["lists"]["empty_approvals"][0]["approver"] == "m"
    assert st["commenters"] == 1 and st["rounds_p75"] == 2.0 and st["cycle_p75"] is not None


def test_scope_rule_label_only_after_it_was_published() -> None:
    d = {"DM-9": IssueDetail("DM-9", ("dmp-sup",), priority="Critical",
                             sprint_added=((7, "k.someone", "2026-12-01T10:00:00.000+0300"),))}
    rows = scope_changes(sprint_id=7, sprint_start=_dt("2026-11-30T05:00:00"),
                         outcomes=[_outcome("DM-9", False)], details=d, leads=(), jira_url="j")
    assert rows[0]["ok"]  # urgent, added before 05.12.2026 21:37 MSK: no label needed


def test_duty_shift_task_is_not_a_violation() -> None:
    from virtual_dev.application.services.sprint_metrics_extra import _dor_problems

    d = {"DM-4091": IssueDetail("DM-4091", ("dm-duty",), priority="Major",
                                sprint_added=((7, "an.volobuev", "2026-12-11T10:00:00.000+0300"),))}
    rows = scope_changes(sprint_id=7, sprint_start=_dt("2026-11-30T05:00:00"),
                         outcomes=[_outcome("DM-4091", False)], details=d, leads=(), jira_url="j")
    assert all(r["ok"] for r in rows)  # Major, no dm-tl-approved: still fine for the shift task
    assert _dor_problems(d["DM-4091"], _outcome("DM-4091", False)) == []


def test_review_cycle_starts_not_before_ready_and_waiting_count() -> None:
    from virtual_dev.application.services.process_metrics import ReviewInfo, review_stats
    # A comment while the MR was a Draft: the cycle starts at readiness, not at that comment.
    mr = ReviewInfo(author="a", repo="r", iid=1, title="t", url="u", state="merged",
                    created_at="2026-12-07T10:00:00+03:00", ready_at="2026-12-09T10:00:00+03:00",
                    first_response_at="2026-12-07T12:00:00+03:00", merged_at="2026-12-10T10:00:00+03:00")
    waiting = ReviewInfo(author="b", repo="r", iid=2, title="t", url="u2", state="opened",
                         created_at="2026-12-01T10:00:00+03:00")
    r = review_stats([mr, waiting], now=datetime(2026, 12, 10, 12, tzinfo=UTC))
    assert r["cycle_p75"] == 1.0 and r["merge_open"] == 1 and r["merge_n"] == 2
    assert r["waiting_count"] == 1


def test_who_holds_the_mr() -> None:
    from virtual_dev.application.services.process_metrics import ReviewInfo, review_from_notes

    def note(who, body, at, system=False):
        return {"notes": [{"author": {"username": who}, "body": body, "system": system,
                           "created_at": at}]}

    base = ReviewInfo(author="a", repo="r", iid=1, title="t", url="u", state="merged",
                      created_at="2026-12-07T10:00:00+03:00", merged_at="2026-12-11T10:00:00+03:00")
    r = review_from_notes(base, [
        note("b", "issue: fix it", "2026-12-08T10:00:00+03:00"),          # reviewers -> author
        note("a", "added 1 commit", "2026-12-09T10:00:00+03:00", True),    # author -> reviewers
        note("b", "approved this merge request", "2026-12-10T10:00:00+03:00", True),
        note("c", "approved this merge request", "2026-12-10T10:00:00+03:00", True),  # -> author merges
    ])
    assert (r.reviewer_wd, r.author_wd, r.rounds) == (2.0, 2.0, 1)


def test_review_speed_skips_mrs_merged_without_review() -> None:
    from datetime import UTC, datetime

    from virtual_dev.application.services.process_metrics import ReviewInfo, review_stats
    now = datetime(2026, 12, 20, tzinfo=UTC)
    self_merged = ReviewInfo(author="a", repo="g/r", iid=1, title="x", url="u1", state="merged",
                             created_at="2026-12-14T10:00:00Z", merged_at="2026-12-14T10:01:00Z")
    reviewed = ReviewInfo(author="a", repo="g/r", iid=2, title="y", url="u2", state="merged",
                          created_at="2026-12-14T10:00:00Z", merged_at="2026-12-16T10:00:00Z",
                          first_response_at="2026-12-15T10:00:00Z")
    reviewed.approvals = 2
    r = review_stats([self_merged, reviewed], now=now)
    assert r["merged_unreviewed"] == 1 and r["merge_n"] == 1 and r["no_review_count"] == 1


def test_review_comments_count_in_the_sprint_they_were_written() -> None:
    from datetime import UTC, datetime

    from virtual_dev.application.services.process_metrics import ReviewInfo, review_from_notes, review_stats
    base = ReviewInfo(author="a", repo="g/r", iid=1, title="x", url="u", state="opened",
                      created_at="2026-11-20T10:00:00Z")
    disc = [{"notes": [{"author": {"username": "b"}, "body": "nit: x", "created_at": "2026-11-25T10:00:00Z"}]},
            {"notes": [{"author": {"username": "b"}, "body": "nit: y", "created_at": "2026-12-02T10:00:00Z"}]},
            {"notes": [{"author": {"username": "c"}, "body": "nit: z", "created_at": "2026-12-20T10:00:00Z"}]}]
    info = review_from_notes(base, disc)
    r = review_stats([info], now=datetime(2026, 12, 13, 23, tzinfo=UTC),
                     start=datetime(2026, 11, 30, tzinfo=UTC))
    assert r["comments"] == 1 and set(r["reviewers"]) == {"b"}
    # Left Draft only after the sprint's end: a Draft then, it waited for nobody.
    late = ReviewInfo(author="a", repo="g/r", iid=2, title="y", url="u2", state="opened",
                      created_at="2026-12-01T10:00:00Z", ready_at="2026-12-15T10:00:00Z")
    r2 = review_stats([late], now=datetime(2026, 12, 13, 23, tzinfo=UTC), start=datetime(2026, 11, 30, tzinfo=UTC))
    assert r2["first_response_n"] == 0 and r2["merge_n"] == 0


def test_author_reply_without_push_returns_mr_to_reviewers() -> None:
    from virtual_dev.application.services.process_metrics import ReviewInfo, review_from_notes
    base = ReviewInfo(author="a", repo="g/r", iid=1, title="x", url="u", state="merged",
                      created_at="2026-12-14T07:00:00Z", merged_at="2026-12-18T07:00:00Z")
    disc = [{"notes": [{"author": {"username": "b"}, "body": "question: why?", "created_at": "2026-12-15T07:00:00Z"},
                       {"author": {"username": "a"}, "body": "because", "created_at": "2026-12-16T07:00:00Z"}]}]
    info = review_from_notes(base, disc)
    # reviewers: 14 -> 15 and 16 -> 18; the author: 15 -> 16
    assert info.author_wd is not None and info.reviewer_wd is not None and info.reviewer_wd > info.author_wd


async def test_containers_get_the_label_in_the_running_sprint(session_factory) -> None:
    from virtual_dev.application.services.sprint_metrics import IssueDetail
    from virtual_dev.application.services.sprint_metrics_collector import SprintMetricsCollector

    class C:
        added: list = []

        def add_label(self, key, label):
            self.added.append((key, label))

    col = SprintMetricsCollector(client=C(), session_factory=session_factory, board_id=1, name_regex=".",
                                 container_regex=r"^Ревью в команде \(")
    out = await col._mark_containers({"DM-1": IssueDetail("DM-1", (), summary="Ревью в команде (Крис, 26 Q4 S6)"),
                                      "DM-2": IssueDetail("DM-2", (), summary="Обычная задача")})
    assert C.added == [("DM-1", "dm-container")] and "dm-container" in out["DM-1"].labels


def test_review_window_compares_moments_not_strings() -> None:
    from datetime import UTC, datetime, timedelta, timezone

    from virtual_dev.application.services.process_metrics import ReviewInfo, review_from_notes, review_stats
    msk = timezone(timedelta(hours=3))
    base = ReviewInfo(author="a", repo="g/r", iid=1, title="x", url="u", state="opened",
                      created_at="2026-12-15T10:00:00+07:00")
    # written 21.12 08:00 +07:00 = 01:00 UTC; collected 04:00 UTC the same day
    disc = [{"notes": [{"author": {"username": "b"}, "body": "nit: x", "created_at": "2026-12-21T08:00:00+07:00"}]}]
    info = review_from_notes(base, disc)
    r = review_stats([info], now=datetime(2026, 12, 21, 4, tzinfo=UTC), start=datetime(2026, 12, 14, tzinfo=msk))
    assert r["comments"] == 1 and set(r["reviewers"]) == {"b"}


def test_fresh_base_takes_the_lowest_quarter_once_it_has_full_quarters() -> None:
    from types import SimpleNamespace

    from virtual_dev.presentation.web import flow_metrics as fm

    def row(name: str, n: int, state: str = "closed") -> SimpleNamespace:
        return SimpleNamespace(name=name, state=state, process_json={"alert_tasks": {"open": n, "created": 1}},
                               developers_json=[], unplanned_json=[], sprint_id=name)

    orig, orig_p = fm.process_row, fm.pipeline_row
    fm.process_row = lambda r: {"alert_tasks_open": r.process_json["alert_tasks"]["open"], "sprint": r.name}
    fm.pipeline_row = lambda r, *_: {}
    try:
        rows = [row("27 Q1 S1", 1), row("27 Q1 S2", 2), row("27 Q1 S3", 3), row("27 Q1 S4", 2),
                row("27 Q2 S1", 30), row("27 Q2 S2", 40), row("27 Q2 S3", 5, "active")]
        # Q1 limit 4.7; all sprints together would give a much higher one.
        assert fm.Baseline(rows, rows[-1]).value("alert_tasks_open") == 4.7
    finally:
        fm.process_row, fm.pipeline_row = orig, orig_p


async def test_open_sprint_after_its_last_day_keeps_duty_and_noisy(session_factory, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from virtual_dev.application.services import duty_metrics
    from virtual_dev.application.services.sprint_metrics_collector import SprintMetricsCollector

    monkeypatch.setattr(duty_metrics, "alert_stats", lambda *a, **k: {})
    monkeypatch.setattr(duty_metrics, "noisy_alerts", lambda *a, **k: [{"alert": "x"}])
    col = SprintMetricsCollector(client=object(), session_factory=session_factory, board_id=1, name_regex=".",
                                 duty_channels=("data-mining-alerts",))
    col._mm = SimpleNamespace(base_url="m", team="t")
    start = datetime(2026, 12, 14, tzinfo=UTC)
    end = datetime(2026, 12, 28, tzinfo=UTC)
    col._chat = {"bot_ids": set(), "usernames": {}, "schedule": SimpleNamespace(shifts=[]), "team_ids": set(),
                 "channels": {"data-mining-alerts": {}}, "loaded_since": {"data-mining-alerts": start},
                 "unavailable": [], "duty_now": {"login": ""}}
    now = end + timedelta(hours=5)  # Monday after the last day, the sprint is not closed yet
    running = col._chat_metrics(start, end, now, active=True)
    assert running["duty_now"] == {"login": ""} and running["alerts"]["noisy"] == [{"alert": "x"}]
    closed = col._chat_metrics(start, end, now, active=False)
    assert "duty_now" not in closed and "noisy" not in closed["alerts"]

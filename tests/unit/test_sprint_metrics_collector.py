"""Collector stores snapshots; closed sprints once, active every tick;
the JSON API serves them flat for Grafana."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from starlette.testclient import TestClient

from virtual_dev.application.services.sprint_metrics import IssueDetail
from virtual_dev.application.services.sprint_metrics_collector import SprintMetricsCollector
from virtual_dev.presentation.web import sprint_metrics as web_sm

_STAT = {"statFieldId": "sp", "statFieldValue": {"value": 2}}


class FakeClient:
    def __init__(self) -> None:
        self.report_calls: list[int] = []

    def board_sprints(self, board_id: int) -> list[dict]:
        return [
            {"id": 1, "name": "26 Q4 S4 (16.11 - 29.11)", "state": "closed",
             "startDate": "2026-11-16T12:00:00.000+07:00", "endDate": "2026-11-29T12:00:00.000+07:00"},
            {"id": 2, "name": "26 Q4 S5 (30.11 - 13.12)", "state": "active",
             "startDate": "2026-11-30T12:00:00.000+07:00", "endDate": "2026-12-13T12:00:00.000+07:00"},
            {"id": 3, "name": "Challenge tasks", "state": "active"},
            {"id": 4, "name": "26 Q4 S6 (14.12 - 27.12)", "state": "future"},
        ]

    def sprint_report(self, board_id: int, sprint_id: int) -> dict:
        self.report_calls.append(sprint_id)
        return {
            "completedIssues": [{"key": f"DM-{sprint_id}", "assignee": "alice",
                                 "assigneeName": "Alice", "estimateStatistic": _STAT,
                                 "currentEstimateStatistic": _STAT}],
            "issueKeysAddedDuringSprint": {},
        }

    def issue_details(self, keys: list[str]) -> dict[str, IssueDetail]:
        return {k: IssueDetail(k, ("sprint-goal",), ()) for k in keys}


async def test_closed_once_active_every_tick(session_factory) -> None:
    client = FakeClient()
    collector = SprintMetricsCollector(
        client=client, session_factory=session_factory,
        board_id=803, name_regex=r"^\d{2} Q\d S\d+ \(",
    )
    assert await collector.tick() == {"team_sprints": 3, "computed": 2}
    assert await collector.tick() == {"team_sprints": 3, "computed": 1}
    assert client.report_calls == [1, 2, 2]


async def test_api_rows(session_factory) -> None:
    collector = SprintMetricsCollector(
        client=FakeClient(), session_factory=session_factory,
        board_id=803, name_regex=r"^\d{2} Q\d S\d+ \(",
    )
    await collector.tick()
    app = FastAPI()
    app.include_router(web_sm.build_router(
        session_factory, Jinja2Templates(directory=str(web_sm.__file__).rsplit("/", 1)[0] + "/templates"),
    ))
    http = TestClient(app)

    sprints = http.get("/api/sprint-metrics/sprints").json()
    assert [s["sprint_short"] for s in sprints] == ["26 Q4 S5", "26 Q4 S4"]

    current = http.get("/api/sprint-metrics").json()
    assert {r["assignee"] for r in current} == {"alice", "*"}
    assert all(r["sprint_short"] == "26 Q4 S5" for r in current)

    devs_all = http.get("/api/sprint-metrics", params={"sprint": "all", "team": "no"}).json()
    assert [r["sprint_id"] for r in devs_all] == [1, 2]
    assert devs_all[0]["goal_all_done"] is True

    issues = http.get("/api/sprint-metrics/issues", params={"sprint": "1", "assignee": "alice"}).json()
    assert [i["key"] for i in issues] == ["DM-1"]

    page = http.get("/sprints")
    assert page.status_code == 200 and "26 Q4 S5" in page.text


async def test_self_compare(session_factory) -> None:
    collector = SprintMetricsCollector(
        client=FakeClient(), session_factory=session_factory,
        board_id=803, name_regex=r"^\d{2} Q\d S\d+ \(",
    )
    await collector.tick()
    app = FastAPI()
    app.include_router(web_sm.build_router(
        session_factory, Jinja2Templates(directory=str(web_sm.__file__).rsplit("/", 1)[0] + "/templates"),
    ))
    http = TestClient(app)
    rows = {r["assignee"]: r for r in http.get("/api/sprint-metrics/self").json()}
    alice = rows["alice"]
    assert alice["sprints_in_history"] == 1
    assert alice["done_sp"] == 2 and alice["done_sp_median"] == 2 and alice["done_sp_delta"] == 0
    assert http.get("/api/sprint-metrics/unplanned", params={"kind": "-dor"}).status_code == 200
    one = http.get("/api/sprint-metrics", params={"sprint": "all", "assignee": "alice"}).json()
    assert {r["assignee"] for r in one} == {"alice"} and len(one) == 2
    team = http.get("/api/sprint-metrics", params={"sprint": "all", "assignee": "*"}).json()
    assert {r["assignee"] for r in team} == {"*"}


async def test_collect_now_button(session_factory) -> None:
    import asyncio
    collector = SprintMetricsCollector(
        client=FakeClient(), session_factory=session_factory,
        board_id=803, name_regex=r"^\d{2} Q\d S\d+ \(",
    )
    assert collector.start_now() is True
    assert collector.start_now() is False  # already running
    await collector._background
    assert collector.status["result"] == {"team_sprints": 3, "computed": 2}
    assert collector.status["running"] is False and collector.status["error"] is None
    await asyncio.sleep(0)

    app = FastAPI()
    app.include_router(web_sm.build_router(
        session_factory, Jinja2Templates(directory=str(web_sm.__file__).rsplit("/", 1)[0] + "/templates"),
        collector,
    ))
    http = TestClient(app)
    assert http.get("/api/sprint-metrics/collect").json()["configured"] is True
    page = http.get("/sprints")
    assert "Собрать сейчас" in page.text and "пересчитано спринтов: 2" in page.text

"""A running sprint: pro-rated norms of whole-sprint counters, no arrows on cumulative tiles."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

from virtual_dev.presentation.web.flow_metrics import _row, elapsed_share, no_arrows_while_running


def _sprint(state: str) -> SimpleNamespace:
    # 26 Q4 S6: Mon 07.12 - Sun 20.12, 10 working days.
    return SimpleNamespace(state=state, start_at=datetime(2026, 12, 7, tzinfo=UTC),
                           end_at=datetime(2026, 12, 20, tzinfo=UTC))


def test_elapsed_share() -> None:
    assert elapsed_share(_sprint("active"), date(2026, 12, 9)) == 0.3
    assert elapsed_share(_sprint("active"), date(2026, 12, 6)) == 0.1  # before the start: one day
    assert elapsed_share(_sprint("closed"), date(2026, 12, 9)) == 1.0


def test_no_arrows_on_cumulative_tiles_while_running() -> None:
    rows = [_row("Планирование", "Выполнение плана спринта S6", 11, "%", "80-100%", None),
            _row("Код-ревью", "Время до первого ответа ревьюера (P75)", 1.2, "дн.", "до 1", 1)]
    out = no_arrows_while_running(rows, running=True)
    assert out[0]["num_before"] is None and "num_before" not in out[1]
    assert "num_before" not in no_arrows_while_running(
        [_row("Планирование", "Выполнение плана спринта S5", 90, "%", "80-100%", 0)], running=False)[0]


def _ev_row(state, days, planned, start, end, scope=None):
    ev = {"days": [{"day": d, "sp": sp, "pct": round(100 * sp / planned, 1)} for d, sp in days]}
    return SimpleNamespace(state=state, process_json={"evenness": ev, "scope": scope or []},
                           developers_json=[{"assignee": "*", "planned_sp": planned}],
                           start_at=datetime(*start, tzinfo=UTC), end_at=datetime(*end, tzinfo=UTC))


def test_burndown_covers_the_whole_sprint() -> None:
    from virtual_dev.presentation.web.flow_metrics import burndown

    old = _ev_row("closed", [("2026-11-30", 5), ("2026-12-01", 5)], 10, (2026, 11, 30), (2026, 12, 13))
    cur = _ev_row("closed", [("2026-12-07", 2), ("2026-12-08", 4)], 20, (2026, 12, 7), (2026, 12, 20),
                  [{"sp": 3, "added_at": "2026-12-08 10:00"}])
    out = burndown([old, cur], cur)
    # 10 working days of the window and the closing Monday.
    assert len(out) == 11 and out[-1]["day"] == "21.12"
    assert out[0] == {"n": 1, "day": "07.12", "closed": 2.0, "plan": 20.0, "usual": 10.0}
    assert out[1] == {"n": 2, "day": "08.12", "closed": 6.0, "plan": 23.0, "usual": 20.0}
    assert out[-1]["closed"] == 6.0 and out[-1]["usual"] is None  # the old sprint has 2 days of data


def test_tail_is_a_share_of_closed_and_empty_before_the_tail() -> None:
    from virtual_dev.presentation.web.flow_metrics import tail_pct

    # Closed 10 SP: 4 on Thu 17.12 / Fri 18.12 (the last 2 days of the window), 2 on the closing Monday.
    row = _ev_row("closed", [("2026-12-08", 4), ("2026-12-17", 2), ("2026-12-18", 2), ("2026-12-21", 2)],
                  100, (2026, 12, 7), (2026, 12, 20))
    assert tail_pct(row) == 60.0  # of closed, not of the plan (that would be 6%)
    running = _ev_row("active", [("2026-12-08", 4)], 100, (2026, 12, 7), (2026, 12, 20))
    assert tail_pct(running, date(2026, 12, 9)) is None


def test_balance_bars_fact_and_norm() -> None:
    from virtual_dev.presentation.web.flow_metrics import balance_bars

    out = balance_bars({"bus_pct": 21, "sup_pct": 20, "tech_pct": 48})
    assert out[0] == {"row": "Факт", "bus": 21, "sup": 20, "tech": 48, "other": 11.0}
    assert out[1] == {"row": "Норма", "bus": 50.0, "sup": 30.0, "tech": 20.0, "other": 0.0}
    assert balance_bars({"bus_pct": None}) == []


def test_two_carry_rule_counts_only_untouched_issues():
    from types import SimpleNamespace
    from virtual_dev.presentation.web.flow_metrics import carried_untouched
    row = SimpleNamespace(issues_json=[
        {"key": "A", "carry_streak": 3, "started": False, "outcome": "not_done"},
        {"key": "B", "carry_streak": 4, "started": True, "outcome": "not_done"},
        {"key": "C", "carry_streak": 3, "started": False, "outcome": "done"},
        {"key": "D", "carry_streak": 2, "started": False, "outcome": "not_done"},
        {"key": "E", "carry_streak": 5, "started": False, "outcome": "not_done"},
    ])
    assert [i["key"] for i in carried_untouched(row)] == ["E", "A"]


def test_container_label_is_not_sprint_work():
    from virtual_dev.application.services.sprint_metrics import not_sprint_work
    assert not_sprint_work(("dm-container",)) and not_sprint_work(["dm-duty"])
    assert not not_sprint_work(("dm-qa",))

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


def test_burndown_closed_plan_and_usual() -> None:
    from virtual_dev.presentation.web.flow_metrics import burndown

    def row(state: str, days: list[tuple[str, float]], planned: float, scope: list | None = None):
        ev = {"days": [{"day": d, "sp": sp, "pct": round(100 * sp / planned, 1)} for d, sp in days]}
        return SimpleNamespace(state=state, process_json={"evenness": ev, "scope": scope or []},
                               developers_json=[{"assignee": "*", "planned_sp": planned}])

    old = row("closed", [("2026-11-30", 5), ("2026-12-01", 5)], 10)
    cur = row("closed", [("2026-12-07", 2), ("2026-12-08", 4)], 20, [{"sp": 3, "added_at": "2026-12-08 10:00"}])
    out = burndown([old, cur], cur)
    assert out == [{"n": 1, "day": "07.12", "closed": 2.0, "plan": 20.0, "usual": 10.0},
                   {"n": 2, "day": "08.12", "closed": 6.0, "plan": 23.0, "usual": 20.0}]


def test_balance_bars_fact_and_norm() -> None:
    from virtual_dev.presentation.web.flow_metrics import balance_bars

    out = balance_bars({"bus_pct": 21, "sup_pct": 20, "tech_pct": 48})
    assert out[0] == {"row": "Факт", "bus": 21, "sup": 20, "tech": 48, "other": 11.0}
    assert out[1] == {"row": "Норма", "bus": 50.0, "sup": 30.0, "tech": 20.0, "other": 0.0}
    assert balance_bars({"bus_pct": None}) == []

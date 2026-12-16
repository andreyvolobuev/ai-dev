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

"""Production calendar matches planeta (holidays, transfers, working Saturdays)."""

from __future__ import annotations

from datetime import date, datetime

from virtual_dev.application.services.sprint_metrics_extra import covered_until, work_days
from virtual_dev.application.services.work_calendar import is_working_day


def test_holidays_and_transfers() -> None:
    assert not any(is_working_day(date(2027, 1, d)) for d in range(1, 11))  # 1-8 + weekend
    assert is_working_day(date(2027, 1, 11))
    assert not is_working_day(date(2027, 2, 22)) and not is_working_day(date(2027, 2, 23))
    assert is_working_day(date(2027, 2, 20))  # working Saturday
    assert not is_working_day(date(2026, 12, 31))
    assert not is_working_day(date(2026, 1, 9))


def test_sprint_over_new_year() -> None:
    # 28.12.2026 - 10.01.2027: Mon-Wed work, Dec 31 and Jan 1-8 off
    assert work_days(date(2026, 12, 28), date(2027, 1, 10)) == [
        date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)]


def test_first_daily_after_holidays_logs_last_working_day() -> None:
    assert covered_until(datetime(2027, 1, 11, 15)) == date(2026, 12, 30)
